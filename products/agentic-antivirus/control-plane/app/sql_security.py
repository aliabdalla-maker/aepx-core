"""Structural validation for operator-authored SQL pull-integration queries (BANDIT-16).

config.query (see transports.poll_sql) is SQL text written by whoever configures a SQL pull
integration. That makes it operator-trusted, not attacker-controlled in the usual sense -- but a
misconfigured integration, a compromised operator account, or an integration config copied from an
untrusted template is a realistic way for what is supposed to be a single bounded read to turn into
something much broader: multi-statement injection, a data-modifying CTE smuggled in behind a
top-level SELECT, a row lock that starves other queries, a call to a function that reads a local
file or reaches another server, or a query over a system catalog the integration has no business
seeing.

The previous check in transports.py was a regex anchor plus a semicolon scan:

    if not re.match(r"(?is)^select\\s", query) or ";" in query.rstrip(";"):

That rejects the specific bytes its author anticipated, not the equivalent effect reachable other
ways -- it says nothing about a CTE, a locking clause, a dangerous function call, or a query over
pg_catalog, and a semicolon-counting check can't distinguish a real second statement from a
semicolon inside a string literal or comment.

This module instead parses the query with the actual PostgreSQL grammar, via pglast (which embeds
libpg_query -- the same C parser PostgreSQL itself uses to turn SQL text into a parse tree) and
rejects anything structurally outside "exactly one read-only SELECT", independent of how it is
spelled, cased, or commented. This is one layer, not the only one: the dedicated, least-privilege,
read-only database role an operator is expected to create for a SQL pull integration (see the
transports.py module docstring and the operator runbook) is what actually prevents a connection
from mutating data regardless of what any query-text check misses, and
poll_sql._assert_safe_role() below defends against that role not actually being least-privilege.
"""
from __future__ import annotations

import re

import pglast
from pglast import ast, visitors


class SqlSecurityError(ValueError):
    """config.query is not a single, read-only SELECT statement, or the connected role is not
    safely restricted. transports.poll_integration already catches ValueError (and therefore this
    subclass) and records it as a failed poll rather than letting it propagate, so this does not
    need its own handling at the call site -- it exists as a distinct type so callers that do want
    to distinguish "this query was rejected for safety reasons" from other failure modes (a bad
    cursor column, a network error) can catch it specifically."""


# Functions reachable from inside a SELECT's expression list that can read a local file, talk to
# another process or server, hold an advisory lock, or otherwise step outside "read these columns
# from this table" -- including ones a read-only *transaction* does not stop, such as dblink_exec
# reaching an entirely different server, or pg_sleep/pg_terminate_backend affecting this server
# without touching any table. This list is a defense-in-depth backstop, not the primary control:
# the primary control is that poll_sql should only ever be handed a dedicated, least-privilege,
# read-only role (see _assert_safe_role), so a function this list misses can still only do what
# that role's own grants allow. The list is deliberately function-name-based rather than an attempt
# to model every function Postgres ships -- new unsafe functions should be added here as they are
# identified, and _assert_safe_role is the layer that still holds even when this list is wrong.
UNSAFE_FUNCTIONS = frozenset({
    "pg_sleep", "pg_sleep_for", "pg_sleep_until",
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_ls_logdir", "pg_ls_waldir",
    "pg_ls_tmpdir", "pg_stat_file", "pg_read_server_files", "pg_write_server_files",
    "pg_execute_server_program",
    "lo_import", "lo_export", "lo_read", "lo_write", "lo_creat", "lo_create", "lo_open", "lo_unlink",
    "pg_terminate_backend", "pg_cancel_backend", "pg_reload_conf", "pg_rotate_logfile", "pg_promote",
    "dblink", "dblink_connect", "dblink_exec", "dblink_send_query", "dblink_connect_u",
    "set_config", "pg_logdir_ls",
    "pg_advisory_lock", "pg_advisory_lock_shared", "pg_advisory_xact_lock",
    "pg_advisory_xact_lock_shared", "pg_try_advisory_lock", "pg_try_advisory_lock_shared",
    "pg_try_advisory_xact_lock", "pg_try_advisory_xact_lock_shared",
})

# Schemas that hold server/catalog internals rather than a tenant's own data. Blocked unconditionally
# -- introspection isn't part of a SQL pull integration's contract (it exists to read one operator-
# chosen table of events, not to enumerate roles, other tenants' table names, or server settings),
# and both expose far more than any single integration should ever see.
ALWAYS_BLOCKED_SCHEMAS = frozenset({"pg_catalog", "information_schema", "pg_toast"})

# psycopg's %(name)s pyformat placeholders are not valid PostgreSQL syntax -- the real grammar has
# no idea what to do with a bare "%". Swap each for an innocuous string literal *for structural
# validation only*; see _stub_named_params.
_PSYCOPG_NAMED_PARAM_RE = re.compile(r"%\((\w+)\)s")


def _stub_named_params(query: str) -> str:
    """Replace psycopg named-parameter placeholders with a harmless string literal so the real
    PostgreSQL parser can read the rest of the statement. This only affects the copy of the text
    handed to the validator: the actual query text executed against the database (with the real
    %(name)s placeholders) is unchanged, and the parameter is still bound the normal parameterized
    way by psycopg, never interpolated into SQL text -- so this substitution cannot itself change
    what SQL the database runs, and cannot be used to smuggle anything past the validator that the
    bound parameter's own (non-SQL, data-only) value could not already express."""
    return _PSYCOPG_NAMED_PARAM_RE.sub("'x'", query)


class _Collector(visitors.Visitor):
    """A single pass over the whole parse tree, recording everything the validator checks.
    pglast's Visitor walks every node reachable from the one it is called on, including nodes
    nested inside a CTE's ctequery, a subquery, or a locking/INTO clause -- so a disallowed
    statement type or function call cannot hide by being nested rather than top-level."""

    def __init__(self) -> None:
        self.statement_types: list[str] = []
        self.has_locking_clause = False
        self.has_into_clause = False
        self.function_names: list[str] = []
        self.schemas_referenced: set[str] = set()

    def visit_SelectStmt(self, ancestors, node):
        self.statement_types.append("SelectStmt")
        if node.intoClause is not None:
            self.has_into_clause = True

    def visit_InsertStmt(self, ancestors, node):
        self.statement_types.append("InsertStmt")

    def visit_UpdateStmt(self, ancestors, node):
        self.statement_types.append("UpdateStmt")

    def visit_DeleteStmt(self, ancestors, node):
        self.statement_types.append("DeleteStmt")

    def visit_MergeStmt(self, ancestors, node):
        self.statement_types.append("MergeStmt")

    def visit_LockingClause(self, ancestors, node):
        self.has_locking_clause = True

    def visit_FuncCall(self, ancestors, node):
        if node.funcname:
            self.function_names.append(".".join(part.sval for part in node.funcname).lower())

    def visit_RangeVar(self, ancestors, node):
        if node.schemaname:
            self.schemas_referenced.add(node.schemaname)


def validate_read_only_query(query: str, *, allowed_schemas: frozenset[str] | None = None) -> None:
    """Raise SqlSecurityError unless `query` is structurally a single, read-only SELECT.

    allowed_schemas, when given, is the operator-configured allow-list for this integration
    (config.allowed_schemas in transports.poll_sql); a table reference qualified with any other
    schema name is rejected. When allowed_schemas is None, unqualified table references (the
    common case: "FROM alerts") and qualified references to any schema are both accepted except
    for ALWAYS_BLOCKED_SCHEMAS, which are rejected either way.
    """
    raw = (query or "").strip()
    if not raw:
        raise SqlSecurityError("config.query must not be empty")

    try:
        statements = pglast.parse_sql(_stub_named_params(raw))
    except pglast.parser.ParseError as exc:
        raise SqlSecurityError(f"config.query must be a single SELECT statement: not valid SQL ({exc})") from exc

    if len(statements) != 1:
        raise SqlSecurityError(
            f"config.query must be a single SELECT statement: found {len(statements)} statements")

    top = statements[0].stmt
    if not isinstance(top, ast.SelectStmt):
        raise SqlSecurityError(
            f"config.query must be a single SELECT statement: found {type(top).__name__}")

    collector = _Collector()
    collector(statements[0])

    non_select = [t for t in collector.statement_types if t != "SelectStmt"]
    if non_select:
        raise SqlSecurityError(
            f"config.query must be a single SELECT statement: found a nested {non_select[0]} "
            "(for example inside a CTE) -- only plain SELECT is permitted anywhere in the query")

    if collector.has_into_clause:
        raise SqlSecurityError(
            "config.query must be a single SELECT statement: SELECT INTO creates a table, "
            "which is not read-only")

    if collector.has_locking_clause:
        raise SqlSecurityError(
            "config.query must be a single SELECT statement: row locking (FOR UPDATE/SHARE/...) "
            "is not permitted -- this is a read-only poll, not a transaction participant")

    unsafe = sorted(f for f in set(collector.function_names) if f in UNSAFE_FUNCTIONS)
    if unsafe:
        raise SqlSecurityError(
            f"config.query must be a single SELECT statement: calls disallowed function(s) "
            f"{', '.join(unsafe)}")

    disallowed_schemas = {s for s in collector.schemas_referenced if s in ALWAYS_BLOCKED_SCHEMAS}
    if allowed_schemas is not None:
        disallowed_schemas |= {s for s in collector.schemas_referenced if s not in allowed_schemas}
    if disallowed_schemas:
        raise SqlSecurityError(
            f"config.query must be a single SELECT statement: references disallowed schema(s) "
            f"{', '.join(sorted(disallowed_schemas))}")


# Role attributes that have no place on a SQL pull integration's database credential. A role with
# any of these can always find a way around a query-text-level check (superuser and createrole
# trivially so; createdb and the replication/bypassrls flags each open at least one path a pure
# read-only SELECT contract was never meant to allow), so poll_sql refuses to use a role that has
# any of them rather than relying solely on what config.query says.
_UNSAFE_ROLE_ATTRIBUTES = ("rolsuper", "rolcreatedb", "rolcreaterole", "rolreplication", "rolbypassrls")


def assert_safe_role(cur) -> None:
    """Verify the role poll_sql just connected as has none of _UNSAFE_ROLE_ATTRIBUTES. `cur` is an
    open cursor on the connection already made for this poll. This is the backstop for "dedicated,
    least-privilege database credentials": config.query validation and the read-only transaction
    together only matter if the role behind them is actually restricted, and a role with, say,
    rolsuper simply ignores READ ONLY transaction mode for anything it chooses to do outside this
    one statement were it ever reused elsewhere. Raises SqlSecurityError (not caught here) so a
    misprovisioned integration fails the poll loudly instead of running anyway."""
    cur.execute(
        "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
        "FROM pg_roles WHERE rolname = current_user")
    row = cur.fetchone()
    if row is None:
        raise SqlSecurityError("could not verify the connected role's privileges (no matching pg_roles row)")
    unsafe = sorted(name for name in _UNSAFE_ROLE_ATTRIBUTES if row[name])
    if unsafe:
        raise SqlSecurityError(
            "the database role used for this SQL pull integration must be least-privilege, but "
            f"has: {', '.join(unsafe)} -- use a dedicated read-only role instead")
