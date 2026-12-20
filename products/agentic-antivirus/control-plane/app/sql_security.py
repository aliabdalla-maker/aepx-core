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
    # Large-object functions. Verified directly against a real PostgreSQL 16 instance's pg_proc
    # (not assumed from memory) which of these actually exist: the server-side large-object
    # read/write primitives are named loread/lowrite -- with NO underscore between "lo" and
    # "read"/"write" -- not lo_read/lo_write. This module previously listed lo_read and lo_write,
    # which are not real PostgreSQL function names and therefore never match anything, while the
    # two functions that actually read and write arbitrary large-object content (loread, lowrite)
    # were completely unblocked. Also added, confirmed present in the same pg_proc query: lo_get
    # and lo_get(oid, offset, length) (read a whole large object, or a byte range of one, as
    # bytea -- newer, higher-level equivalents of lo_open+loread that don't even need an open file
    # descriptor), lo_put (the equivalent write), lo_from_bytea (create a large object directly
    # from a bytea value), and the remaining large-object lifecycle functions (lo_close, lo_lseek,
    # lo_lseek64, lo_tell, lo_tell64, lo_truncate, lo_truncate64) -- lo_truncate in particular is a
    # destructive, in-place write against existing large-object content, not merely descriptor
    # bookkeeping.
    "lo_import", "lo_export", "loread", "lowrite", "lo_creat", "lo_create", "lo_open", "lo_close",
    "lo_unlink", "lo_get", "lo_put", "lo_from_bytea", "lo_lseek", "lo_lseek64", "lo_tell",
    "lo_tell64", "lo_truncate", "lo_truncate64",
    # adminpack extension (confirmed available, though not installed by default, via this same
    # PostgreSQL instance's pg_available_extensions): arbitrary server-side file write, rename and
    # delete. Not reachable unless an operator has installed the extension, but blocking the call
    # here costs nothing and removes any dependency on remembering to check whether it's installed.
    "pg_file_write", "pg_file_rename", "pg_file_unlink",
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


# Behaviorally equivalent to psycopg._queries._re_placeholder (verified against psycopg 3.3.9, the
# version pinned in requirements.txt -- see test_sql_security.py's
# test_psycopg_placeholder_regex_matches_the_pinned_psycopg_version, which asserts the two patterns
# produce identical finditer() matches over a representative set of fixtures, so a future psycopg
# upgrade that changes placeholder-matching behavior is caught immediately rather than silently
# drifting out of sync. The two patterns are not byte-identical text -- only behaviorally
# equivalent -- since psycopg's own source uses different whitespace/comments than this mirror).
#
# This is the actual, empirically-verified truth about how psycopg recognizes a placeholder: a
# single regex scan over the *raw* query text/bytes, with no knowledge whatsoever of SQL string
# literals, comments, dollar-quoted strings, or quoted identifiers. A prior version of this module's
# docstring claimed psycopg's substitution was "context-aware" and "does not touch text inside a
# literal, identifier, or comment" -- that claim was never verified against psycopg's actual source
# and is false. Verified directly against the pinned psycopg: a "%(cursor)s"-shaped sequence placed
# inside a string literal (e.g. "WHERE msg = 'literal %(cursor)s text'") IS matched and textually
# substituted by psycopg before the query reaches PostgreSQL, corrupting the literal's content (the
# substituted text lands *inside* the quotes, where PostgreSQL's own parser does not recognize it as
# a parameter reference at all, so psycopg either raises "could not determine data type of parameter"
# when that was the query's only placeholder, or -- when a genuine placeholder exists elsewhere --
# silently replaces the in-literal text with the raw "$N" PostgreSQL parameter marker instead of any
# bound value). Separately, ANY unescaped, undoubled '%' anywhere in the query text -- a LIKE wildcard
# ('A%'), a modulo operator (id % 2), a to_char/format() conversion -- is treated by this same regex
# as the start of a placeholder attempt and raises a psycopg ProgrammingError at execute() time,
# regardless of where in the query it appears or whether pglast's real-grammar parse considers it
# perfectly ordinary SQL.
#
# Because of this, the only way to guarantee "the query this module validates is the query psycopg
# will actually execute" is to use psycopg's own raw-text notion of a placeholder as the source of
# truth, not pglast's token-level one: every match of this regex must be either "%%" (a literal '%',
# which psycopg collapses) or exactly "%(cursor)s" in a position pglast's lexer also recognizes as a
# genuine, standalone placeholder token (never inside a literal/comment/identifier/dollar-quote) --
# anything else is rejected outright by _stub_named_params below, rather than silently accepted and
# left to fail (or misbehave) only once the integration actually polls.
_PSYCOPG_PLACEHOLDER_RE = re.compile(r"""(?x)
    %
    (?:
        (?: \( ([^)]+) \) . )
        |
        (?: . )
    )
""")


def _genuine_placeholder_spans(query: str) -> list[tuple[int, int, int]]:
    """Return (percent_index, open_paren_index, end_index_exclusive) for every %(cursor)s that
    pglast's own lexer (not a blind regex) recognizes as five separate, contiguous, genuine tokens:
    '%', '(', a name, ')', and a trailing 's' -- i.e. a real placeholder, never text that merely
    *looks* like one inside a string literal, quoted identifier, dollar-quoted string, or comment,
    each of which the lexer returns as a single opaque token rather than five separate ones.

    This is the real-grammar half of the cross-check _stub_named_params performs against psycopg's
    own raw-text placeholder regex (_PSYCOPG_PLACEHOLDER_RE) -- see that function and the module-level
    comment above _PSYCOPG_PLACEHOLDER_RE for why both halves are necessary.
    """
    tokens = pglast.scan(query)
    spans: list[tuple[int, int, int]] = []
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
                spans.append((tok.end, open_paren.start, trailing_s.end + 1))
                i += 5
                continue
        i += 1
    return spans


def _stub_named_params(query: str) -> str:
    """Replace genuine psycopg %(cursor)s pyformat placeholders with a harmless string literal so
    the real PostgreSQL parser can read the rest of the statement -- psycopg's pyformat placeholders
    are not valid PostgreSQL syntax, so parsing the query verbatim would fail with a ParseError
    before any structural check ran.

    This only ever affects the copy of the text handed to the validator: the actual query text
    executed against the database (with the real %(cursor)s placeholder, and any literal "%%" left
    exactly as the operator wrote it) is unchanged, and the parameter is still bound the normal
    parameterized way by psycopg, never interpolated into SQL text -- so this substitution cannot
    itself change what SQL the database runs, *provided* the query passes the cross-check below
    first.

    Before doing any substitution, this scans the raw query text with _PSYCOPG_PLACEHOLDER_RE --
    psycopg's own notion of a placeholder, not pglast's -- and rejects the query outright unless
    every match is either "%%" (a literal percent sign) or exactly "%(cursor)s" in a position
    _genuine_placeholder_spans() also recognizes as a real, standalone token. This is required
    because poll_sql (app/transports.py) only ever supplies {"cursor": ...} as bound parameters, so
    "cursor" is the only name that can ever actually resolve; because psycopg mixes up positional
    (%s/%t/%b) and named placeholders by raising rather than allowing it; because any OTHER
    unescaped '%' (a LIKE wildcard, a modulo operator, a format() conversion) causes psycopg to
    raise a ProgrammingError at execute() time even though pglast's real-grammar parse considers it
    perfectly ordinary SQL; and because a "%(cursor)s"-shaped sequence sitting inside a string
    literal, comment, quoted identifier, or dollar-quoted string is still matched and textually
    substituted by psycopg's raw-text regex at execution time even though it is not a real
    placeholder at the SQL-structural level -- see the comment above _PSYCOPG_PLACEHOLDER_RE for
    exactly what that does to the query. Failing the query closed here, with a specific and
    actionable message, is far preferable to accepting a query that the validator considers fine
    but that then fails (or silently misbehaves) only once the integration actually polls.

    "%%" is itself also collapsed to a single literal "%" in the stubbed text handed to pglast,
    exactly as psycopg collapses it (wherever it appears, including inside a string literal,
    comment, or quoted identifier -- psycopg's regex has no concept of SQL context, so it collapses
    "%%" everywhere, not just where an operator "meant" to escape a wildcard) in the actual text it
    sends to PostgreSQL. An earlier version of this function recognized "%%" as safe but left it
    uncollapsed in the stubbed text, which meant the parse tree this module validated was not
    byte-for-byte what psycopg would actually execute: outside any quoted region, PostgreSQL's
    lexer treats a run of operator characters as a single token, so "id %% 2" parses (structurally,
    though not semantically -- "%%" is not a defined operator) differently from the "id % 2" (a
    defined modulo expression) psycopg actually sends. Collapsing it here closes that gap -- after
    this substitution (and the %(cursor)s -> 'x' substitution below), the text handed to pglast is
    character-for-character identical to what psycopg will execute, except for the bound parameter
    value itself, which is swapped in by the database driver through the extended query protocol
    and is never part of the parsed SQL text to begin with.
    """
    genuine = _genuine_placeholder_spans(query)
    genuine_by_percent_index = {percent_idx: (open_idx, end_idx) for percent_idx, open_idx, end_idx in genuine}
    replacements: list[tuple[int, int, str]] = []
    for m in _PSYCOPG_PLACEHOLDER_RE.finditer(query):
        text = m.group(0)
        if text == "%%":
            replacements.append((m.start(), m.end(), "%"))
            continue
        name = m.group(1)
        percent_idx = m.start()
        if name is None:
            fmt = text[1:2]
            if fmt in ("s", "b", "t"):
                raise SqlSecurityError(
                    f"config.query contains a bare positional placeholder '{text}' -- only the "
                    "named %(cursor)s placeholder is supported (poll_sql never supplies positional "
                    "parameters, and psycopg refuses to mix positional and named placeholders in one "
                    "query)")
            raise SqlSecurityError(
                f"config.query contains an unescaped '%' ('{text}') -- psycopg treats every '%' as "
                "the start of a placeholder unless it is doubled; escape a literal percent sign "
                "(for example in a LIKE pattern or a modulo expression) as '%%', or use exactly "
                "%(cursor)s if a parameter was intended")
        elif name != "cursor" or text[-1] != "s":
            raise SqlSecurityError(
                f"config.query references an unsupported placeholder '{text}' -- poll_sql only ever "
                "supplies a 'cursor' parameter, so %(cursor)s is the only placeholder this query can "
                "use")
        else:
            genuine_span = genuine_by_percent_index.get(percent_idx)
            if genuine_span is None:
                raise SqlSecurityError(
                    "config.query contains '%(cursor)s'-shaped text that is not a genuine parameter "
                    "reference (for example inside a string literal, comment, quoted identifier, or "
                    "dollar-quoted string) -- psycopg still textually substitutes it at execute() "
                    "time regardless, which corrupts the query actually sent to PostgreSQL; rewrite "
                    "the query so %(cursor)s only ever appears as a real parameter, and escape any "
                    "other literal '%' as '%%'")
            _, end_idx = genuine_span
            replacements.append((percent_idx, end_idx, "'x'"))

    replacements.sort(key=lambda r: r[0])
    out: list[str] = []
    last = 0
    for start, end, repl in replacements:
        out.append(query[last:start])
        out.append(repl)
        last = end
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


def validate_read_only_query(query: str, *, allowed_schemas: tuple[str, ...] | frozenset[str] | None = None) -> None:
    """Raise SqlSecurityError unless `query` is structurally a single, read-only SELECT.

    allowed_schemas, when given, is the operator-configured allow-list for this integration --
    normalize_allowed_schemas()'s return value, in real usage (config.allowed_schemas in
    transports.poll_sql). A table reference qualified with any other schema name is rejected. When
    allowed_schemas is None, unqualified table references (the common case: "FROM alerts") and
    qualified references to any schema are both accepted except for ALWAYS_BLOCKED_SCHEMAS, which
    are rejected either way. Membership is all this function needs, so any ordered or unordered
    container of schema-name strings works here; pin_search_path(), not this function, is where
    the container's order actually matters.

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
#
# This pattern is matched with re.fullmatch(), never re.match(), and deliberately carries no ^/$
# anchors of its own (they would be redundant with fullmatch() and, worse, actively misleading: in
# Python, $ matches not only at the absolute end of a string but also immediately before a single
# trailing newline, so a ^...$ pattern checked with .match() -- what this module used until this
# fix -- would wrongly ACCEPT "public\n" as equal to "public". Confirmed empirically: with the old
# ^...$ + .match() combination, _SAFE_IDENTIFIER_RE.match("public\n") is truthy; .fullmatch() on
# the same anchor-free pattern correctly rejects it, since fullmatch requires the match to cover
# the entire string with no exception for a trailing newline. A schema name a quoted identifier
# would resolve as "public\n" is virtually never a real schema an operator intended -- fail closed
# instead of silently accepting it.
_SAFE_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")


def normalize_allowed_schemas(allowed_schemas: object) -> tuple[str, ...] | None:
    """Validate and normalize the raw, operator-supplied config.allowed_schemas value into the
    ordered tuple of schema names that validate_read_only_query() and pin_search_path() both
    expect. transports.poll_sql previously did `frozenset(allowed_schemas)` twice, independently,
    with no validation at all -- this centralizes that into one place that rejects a malformed
    value outright instead of silently reinterpreting it.

    The single most consequential misconfiguration this closes: in Python, a plain string is
    itself a sequence of its own characters, so an operator who writes a config value of
    "public" where a list was intended -- allowed_schemas: "public" instead of
    allowed_schemas: ["public"] in a YAML/JSON template, an easy mistake -- would otherwise
    silently become frozenset("public") == {'p', 'u', 'b', 'l', 'i', 'c'}: six single-letter
    "schemas," every one of them a syntactically valid identifier, so nothing downstream would
    raise. The practical effect is two silent failures at once: a legitimate qualified reference
    to the real "public" schema is wrongly rejected (the string "public" is not a member of that
    six-character set), while pin_search_path pins the transaction's search_path to six
    nonexistent single-letter schemas instead of failing loudly. Rejecting a bare str/bytes
    outright, rather than iterating it, closes that gap at the one place it can be caught early
    and clearly, before any connection is even opened.

    Order is preserved -- returned as a tuple, not a frozenset -- because it is operator-
    meaningful: when the same table name exists in more than one of the operator's allowed
    schemas, the order pin_search_path writes into search_path is what determines which one an
    unqualified reference resolves against first. Discarding that order here (as the previous
    frozenset(...) conversion did) and letting pin_search_path re-derive its own order via
    sorted() would silently substitute alphabetical precedence for whatever precedence the
    operator actually configured.

    Also rejects any entry in ALWAYS_BLOCKED_SCHEMAS outright (not just at query-validation time):
    an operator cannot re-allow pg_catalog, information_schema, or pg_toast merely by listing one
    of them in allowed_schemas -- that allow-list is supposed to narrow access, never broaden it
    past what is always blocked. Duplicate entries are silently deduplicated, keeping the first
    occurrence's position, since a repeated schema name is redundant but not itself a sign of
    misconfiguration."""
    if allowed_schemas is None:
        return None
    if isinstance(allowed_schemas, (str, bytes)):
        raise SqlSecurityError(
            "config.allowed_schemas must be a list of schema names, not a single string or bytes "
            f"value ({allowed_schemas!r}) -- in Python a bare string is itself a sequence of "
            "characters and would otherwise be silently split into one 'schema' per character")
    try:
        items = list(allowed_schemas)
    except TypeError as exc:
        raise SqlSecurityError(
            "config.allowed_schemas must be a list of schema names, got "
            f"{type(allowed_schemas).__name__}") from exc
    normalized: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise SqlSecurityError(
                f"config.allowed_schemas entries must be strings, got {item!r} "
                f"({type(item).__name__})")
        if not _SAFE_IDENTIFIER_RE.fullmatch(item):
            raise SqlSecurityError(
                f"config.allowed_schemas contains an invalid schema name: {item!r}")
        if item in ALWAYS_BLOCKED_SCHEMAS:
            raise SqlSecurityError(
                f"config.allowed_schemas must not include {item!r}: system catalog schemas are "
                "always blocked and cannot be re-allowed by configuration")
        if item not in seen:
            seen.add(item)
            normalized.append(item)
    return tuple(normalized)


def pin_search_path(cur, allowed_schemas: tuple[str, ...] | frozenset[str] | None) -> None:
    """Constrain unqualified table references to exactly `allowed_schemas`, in the order given,
    for the rest of the current transaction.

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
    allowed_schemas is empty, search_path is pinned to nothing, so no unqualified reference can
    resolve at all and the query must fully qualify every table it reads.

    The schemas are written into search_path in the order `allowed_schemas` is iterated, not
    re-sorted -- real callers pass normalize_allowed_schemas()'s return value, which preserves the
    operator's own configured order, and that order is exactly what determines which schema an
    unqualified reference resolves against first when more than one of the allowed schemas has a
    same-named table. This function still independently validates each schema name's shape itself
    (not just trusting a caller that already went through normalize_allowed_schemas), since it is
    public and interpolates directly into SQL text.

    Note on what SET LOCAL search_path cannot override: PostgreSQL always implicitly searches
    pg_catalog, and the session's own temporary-table schema (pg_temp) if one exists, ahead of
    whatever search_path says, regardless of this function's output -- that is a PostgreSQL
    behaviour, not a configurable search_path entry, so it cannot be "pinned away" from here.
    validate_read_only_query()'s ALWAYS_BLOCKED_SCHEMAS check is what keeps a *qualified*
    pg_catalog reference out of config.query; an *unqualified* reference can only resolve into a
    session's own temporary table if something in that same session created one first, which the
    single-statement, read-only contract this module enforces does not allow config.query itself
    to do. Where the provisioned role is additionally not trusted to never end up on a connection
    that executes other statements first, docs/runbooks/aav-sql-pull-integration.md recommends
    revoking TEMP on the database from that role as a belt-and-suspenders measure this module
    cannot enforce from inside a single query's text."""
    if allowed_schemas is None:
        return
    for schema in allowed_schemas:
        if not isinstance(schema, str) or not _SAFE_IDENTIFIER_RE.fullmatch(schema):
            raise SqlSecurityError(
                f"config.allowed_schemas contains an invalid schema name: {schema!r}")
    search_path = ", ".join(f'"{schema}"' for schema in allowed_schemas)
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
