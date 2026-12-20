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
spelled, cased, or commented. This is one layer, not the only one, and this module is explicit about
where the text-level check stops and the database's own permission system has to take over:

  - validate_read_only_query() rejects statement shapes and known-dangerous function calls, and
    (when the operator supplies allowed_schemas) rejects schema-qualified references outside the
    allow-list. It cannot see what the connected role is actually allowed to touch -- that is what
    pin_search_path() and the role's own GRANTs are for.
  - pin_search_path() scopes unqualified table references (the common case: "FROM alerts") to
    exactly the operator's allowed_schemas for the duration of the poll, so "FROM alerts" cannot
    silently resolve against a same-named table in a schema the operator never intended, regardless
    of what the connection's default search_path happens to be.
  - assert_safe_role() rejects a connection whose role is -- directly or by inherited or
    non-inherited membership -- superuser-equivalent or a member of a predefined role that grants
    filesystem, program-execution, or whole-database access. It exists because every check above is
    a text-level or session-level control that a sufficiently privileged role can simply ignore (a
    role that is a member of a superuser role, even NOINHERIT, is one SET ROLE away from undoing
    anything this module checks), so the actual backstop has to be "is this role even capable of
    harm," not "did this one query look dangerous."
  - What none of the above can do from inside the application is guarantee the role's table/schema
    GRANTs are actually least-privilege for a specific tenant or table -- that is an operator
    provisioning responsibility, and it is real database-level enforcement, not a text check: a role
    with no GRANT on a table gets a genuine permission-denied error from PostgreSQL regardless of
    what config.query says, which is exactly the property the operator runbook
    (docs/runbooks/aav-sql-pull-integration.md) and the tests in test_sql_security.py and
    test_transports.py that use real, intentionally-under-granted roles are there to prove.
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
# read-only role (see assert_safe_role), so a function this list misses can still only do what that
# role's own grants allow. The list is deliberately function-name-based rather than an attempt to
# model every function Postgres ships -- new unsafe functions should be added here as they are
# identified, and assert_safe_role is the layer that still holds even when this list is wrong.
# Checked against both the fully schema-qualified call (e.g. "pg_catalog.pg_sleep") and the bare,
# unqualified function name -- see _Collector.visit_FuncCall for why both forms are necessary.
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


def _stub_named_params(query: str) -> str:
    """Replace genuine psycopg %(name)s pyformat placeholders with a harmless string literal so the
    real PostgreSQL parser can read the rest of the statement -- psycopg's pyformat placeholders are
    not valid PostgreSQL syntax, so parsing the query verbatim would fail with a ParseError before
    any structural check ran.

    This only ever affects the copy of the text handed to the validator: the actual query text
    executed against the database (with the real %(name)s placeholders) is unchanged, and the
    parameter is still bound the normal parameterized way by psycopg, never interpolated into SQL
    text -- so this substitution cannot itself change what SQL the database runs.

    Unlike a plain regex substitution, this uses PostgreSQL's own lexer (pglast.scan, which wraps
    the same scanner libpg_query/PostgreSQL itself uses) to find only placeholder occurrences that
    are genuine, separate tokens in the query -- never text that merely looks like "%(name)s" inside
    a string literal, a quoted identifier, a dollar-quoted string, or a comment, each of which the
    lexer already returns as a single opaque token rather than the five separate tokens ('%', '(',
    the name, ')', 's') a real placeholder tokenizes into. That distinction matters because the
    query actually run by psycopg undergoes psycopg's own context-aware placeholder substitution
    (which likewise does not touch text inside a literal, identifier, or comment); using the same
    token-level boundary here, instead of a blind regex, keeps what the validator sees structurally
    aligned with what the database will actually receive, including when a query happens to contain
    "%(name)s"-shaped text as ordinary data rather than as a parameter.
    """
    tokens = pglast.scan(query)
    out: list[str] = []
    last = 0
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        text = query[tok.start:tok.end + 1]
        # A genuine placeholder starts with a '%' that is the *last* character of this token: it is
        # either its own standalone token, or (when there is no whitespace before it, e.g. "a=%(x)s")
        # the tail of a multi-character operator token such as "=%" that PostgreSQL's lexer produces
        # by greedily combining adjacent operator characters. Either way, a '%' immediately followed
        # by a contiguous "(name)s" is what psycopg treats as a pyformat placeholder.
        if text.endswith("%") and i + 4 < n:
            open_paren, name_tok, close_paren, trailing_s = tokens[i + 1:i + 5]
            contiguous = (
                open_paren.start == tok.end + 1
                and name_tok.start == open_paren.end + 1
                and close_paren.start == name_tok.end + 1
                and trailing_s.start == close_paren.end + 1
            )
            shape_ok = (
                open_paren.name == "ASCII_40"
                and close_paren.name == "ASCII_41"
                and trailing_s.name == "IDENT"
                and query[trailing_s.start:trailing_s.end + 1] == "s"
                and name_tok.name not in ("ASCII_40", "ASCII_41")
            )
            if contiguous and shape_ok:
                out.append(query[last:tok.end])  # everything up to (not including) the '%'
                out.append("'x'")
                last = trailing_s.end + 1
                i += 5
                continue
        i += 1
    out.append(query[last:])
    return "".join(out)


class _Collector(visitors.Visitor):
    """A single pass over the whole parse tree, recording everything the validator checks.
    pglast's Visitor walks every node reachable from the one it is called on, including nodes
    nested inside a CTE's ctequery, a subquery, or a locking/INTO clause -- so a disallowed
    statement type or function call cannot hide by being nested rather than top-level."""

    def __init__(self) -> None:
        self.statement_types: list[str] = []
        self.has_locking_clause = False
        self.has_into_clause = False
        self.function_names: set[str] = set()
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
        if not node.funcname:
            return
        parts = [part.sval for part in node.funcname]
        # Record both the fully-qualified form ("pg_catalog.pg_sleep") and the bare, unqualified
        # function name ("pg_sleep") on its own. A schema-qualified call to a dangerous function
        # (pg_catalog.pg_sleep(1), or even "public".pg_sleep(1) if some search_path or alias made
        # that resolve) must still be caught by UNSAFE_FUNCTIONS, which lists bare names -- checking
        # only the joined qualified form let any schema-qualified spelling of a blocked function
        # through unchecked, since "pg_catalog.pg_sleep" never equals "pg_sleep".
        self.function_names.add(".".join(parts).lower())
        self.function_names.add(parts[-1].lower())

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

    This function only ever looks at the text of the query. It says nothing about what the
    connected role can actually read -- pin_search_path() and the role's own GRANTs (verified by
    assert_safe_role() and, for the role's actual table/schema permissions, by PostgreSQL itself at
    execution time) are what make "allowed_schemas" a real boundary rather than a suggestion.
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

    unsafe = sorted(f for f in collector.function_names if f in UNSAFE_FUNCTIONS)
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


# A PostgreSQL identifier is at most 63 bytes and, from this module's side, only ever needs to
# accept operator-configured schema names -- not arbitrary quoted-identifier syntax. Restricting
# allowed_schemas to this shape before interpolating it into "SET LOCAL search_path" means
# pin_search_path() never has to handle (or reject) a schema name containing a quote, backslash, or
# other character that would otherwise need careful escaping.
_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def pin_search_path(cur, allowed_schemas: frozenset[str] | None) -> None:
    """Constrain unqualified table references to exactly `allowed_schemas` for the rest of the
    current transaction.

    validate_read_only_query() can only reject a *qualified* reference to a disallowed schema
    (e.g. "FROM other_tenant.events") -- an unqualified reference ("FROM events") resolves according
    to the connection's search_path, which validate_read_only_query() has no way to inspect or
    constrain from the query text alone. Without this, an operator's allowed_schemas allow-list
    would protect against a qualified escape but not against the connection's default search_path
    happening to resolve an innocent-looking "FROM events" against a schema the operator never
    intended to expose.

    Called with `cur` already inside the poll's transaction, before the actual query executes;
    `SET LOCAL` scopes the change to that transaction only, so it cannot leak into a pooled
    connection's next use. When allowed_schemas is None (the operator did not configure an
    allow-list), this is a no-op -- the connection's own default search_path applies, matching
    validate_read_only_query()'s behaviour of accepting any non-blocked schema in that case. When
    allowed_schemas is an empty frozenset, search_path is pinned to nothing, so no unqualified
    reference can resolve at all and the query must fully qualify every table it reads."""
    if allowed_schemas is None:
        return
    for schema in allowed_schemas:
        if not _SAFE_IDENTIFIER_RE.match(schema):
            raise SqlSecurityError(
                f"config.allowed_schemas contains an invalid schema name: {schema!r}")
    search_path = ", ".join(f'"{schema}"' for schema in sorted(allowed_schemas))
    cur.execute(f"SET LOCAL search_path TO {search_path}" if search_path else "SET LOCAL search_path TO ''")


# Role attributes that have no place on a SQL pull integration's database credential. A role with
# any of these can always find a way around a query-text-level check (superuser and createrole
# trivially so; createdb and the replication/bypassrls flags each open at least one path a pure
# read-only SELECT contract was never meant to allow), so poll_sql refuses to use a role that has
# any of them -- whether the role has the attribute directly, or reaches it only through role
# membership -- rather than relying solely on what config.query says.
_UNSAFE_ROLE_ATTRIBUTES = ("rolsuper", "rolcreatedb", "rolcreaterole", "rolreplication", "rolbypassrls")

# Predefined PostgreSQL roles (available since PG 10) that each grant a specific, powerful
# capability no SQL pull integration should ever need: reading or writing arbitrary files the
# server process can see, running an arbitrary program as the server's OS user, reading or writing
# every table in the database regardless of ordinary GRANTs, or signalling (killing) other backends.
# Membership in any of these is checked the same way as the direct role attributes above: it is a
# capability of the role, not a property of any one query, so no query-text check can rule it out.
_UNSAFE_PREDEFINED_ROLES = (
    "pg_read_server_files", "pg_write_server_files", "pg_execute_server_program",
    "pg_read_all_data", "pg_write_all_data", "pg_signal_backend",
)

_ROLE_CHECK_SQL = """
SELECT
    d.rolsuper, d.rolcreatedb, d.rolcreaterole, d.rolreplication, d.rolbypassrls,
    COALESCE(inh.roles, ARRAY[]::text[]) AS inherited_unsafe_roles,
    COALESCE(pre.roles, ARRAY[]::text[]) AS predefined_unsafe_roles
FROM (SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls
      FROM pg_roles WHERE rolname = current_user) d,
     LATERAL (
        SELECT array_agg(r.rolname ORDER BY r.rolname) AS roles
        FROM pg_roles r
        WHERE (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
          AND r.rolname <> current_user
          AND pg_has_role(current_user, r.oid, 'MEMBER')
     ) inh,
     LATERAL (
        SELECT array_agg(t.rolname ORDER BY t.rolname) AS roles
        FROM unnest(%(predefined)s::text[]) AS t(rolname)
        WHERE EXISTS (SELECT 1 FROM pg_roles pr WHERE pr.rolname = t.rolname)
          AND pg_has_role(current_user, t.rolname, 'MEMBER')
     ) pre
"""


def assert_safe_role(cur) -> None:
    """Verify the role poll_sql just connected as is genuinely least-privilege, not merely free of
    the five direct superuser-equivalent attributes on its own `pg_roles` row.

    `cur` is an open cursor on the connection already made for this poll. This is the backstop for
    "dedicated, least-privilege database credentials": config.query validation and the read-only
    transaction together only matter if the role behind them is actually restricted, and a role
    that is a *member* of a superuser-equivalent role -- even a NOINHERIT membership that grants no
    privileges automatically -- is one `SET ROLE` away from undoing anything this module checks, so
    checking only the role's own five boolean attributes (the original version of this check) missed
    exactly that case. This also checks membership in a short list of predefined roles
    (_UNSAFE_PREDEFINED_ROLES) that each grant a specific dangerous capability independent of the
    five classic attributes.

    This still cannot verify that the role's ordinary table/schema GRANTs are scoped to the right
    tenant or table -- that is real database-level enforcement handled by PostgreSQL itself at query
    execution time (a role with no GRANT on a table gets a genuine permission-denied error there,
    regardless of this check), and is an operator provisioning responsibility documented in
    docs/runbooks/aav-sql-pull-integration.md.

    Raises SqlSecurityError (not caught here) so a misprovisioned integration fails the poll loudly
    instead of running anyway."""
    cur.execute(_ROLE_CHECK_SQL, {"predefined": list(_UNSAFE_PREDEFINED_ROLES)})
    row = cur.fetchone()
    if row is None:
        raise SqlSecurityError("could not verify the connected role's privileges (no matching pg_roles row)")

    problems: list[str] = []
    problems.extend(name for name in _UNSAFE_ROLE_ATTRIBUTES if row[name])
    if row["inherited_unsafe_roles"]:
        problems.append(
            "member of superuser-equivalent role(s): " + ", ".join(row["inherited_unsafe_roles"]))
    if row["predefined_unsafe_roles"]:
        problems.append(
            "member of predefined privileged role(s): " + ", ".join(row["predefined_unsafe_roles"]))

    if problems:
        raise SqlSecurityError(
            "the database role used for this SQL pull integration must be least-privilege, but "
            f"has: {'; '.join(problems)} -- use a dedicated read-only role instead")
