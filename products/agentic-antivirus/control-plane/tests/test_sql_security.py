"""BANDIT-16: structural validation of SQL pull-integration queries (app.sql_security), and the
companion least-privilege-role check used by app.transports.poll_sql.

These tests exercise app.sql_security directly rather than only through transports.poll_sql, so a
failure here points straight at the validator instead of requiring a live database connection to
even observe the rejection. test_transports.py::test_sql_pull_with_cursor still covers the
end-to-end path (a real least-privilege role, a real poll, a real rejected query) against the
disposable PostgreSQL instance.
"""
from __future__ import annotations

import re
import uuid

import pglast
import psycopg
import pytest
from psycopg.rows import dict_row

from app import sql_security
from conftest import ADMIN_DSN

# Every role these tests create and then connect as needs its own real password, set at CREATE ROLE
# time and supplied again on the connection -- never ADMIN_DSN's own password. A server that enforces
# password authentication (CI's postgres:16 service sets POSTGRES_PASSWORD) rejects a role that was
# never given a password of its own regardless of what is supplied, and rejects any password that
# isn't that exact role's (ADMIN_DSN's password only ever authenticates the admin role, "postgres").
# Under local trust auth a supplied password is simply never checked, so this is harmless there --
# the earlier version of these tests only worked locally because trust auth masked the gap.


# ----------------------------------------------------------------------------- accepted queries
@pytest.mark.parametrize("query", [
    "SELECT * FROM alerts",
    "select external_id, category from alerts where external_id > %(cursor)s order by external_id",
    "SeLeCt external_id FROM alerts",                              # mixed case: still a plain SELECT
    "SELECT a.external_id FROM alerts a JOIN devices d ON d.id = a.device_id",
    "WITH recent AS (SELECT * FROM alerts WHERE observed_at > now() - interval '1 day') "
    "SELECT * FROM recent",                                        # a read-only CTE is fine
    "SELECT * FROM alerts WHERE external_id > %(cursor)s UNION SELECT * FROM archived_alerts",
    "  SELECT 1  ",                                                 # surrounding whitespace
    "SELECT 1;",                                                    # a single harmless trailing semicolon
])
def test_accepts_single_read_only_select(query):
    sql_security.validate_read_only_query(query)                   # must not raise


def test_accepts_schema_qualified_table_when_schema_is_allowed():
    sql_security.validate_read_only_query(
        "SELECT * FROM tenant_42.alerts", allowed_schemas=frozenset({"tenant_42"}))


def test_accepts_unqualified_table_even_with_an_allowlist():
    # An allowlist constrains which *qualified* schema references are permitted; it says nothing
    # about tables resolved through the connection's own search_path, which is a separate (and
    # already-addressed) concern -- the role's own grants, not this query-text check.
    sql_security.validate_read_only_query("SELECT * FROM alerts", allowed_schemas=frozenset({"tenant_42"}))


# ----------------------------------------------------------------------------- rejected: shape
@pytest.mark.parametrize("query, expected_match", [
    ("", "must not be empty"),
    ("   ", "must not be empty"),
    ("DELETE FROM alerts", "single SELECT"),
    ("UPDATE alerts SET severity = 'low'", "single SELECT"),
    ("INSERT INTO alerts (external_id) VALUES ('x')", "single SELECT"),
    ("MERGE INTO alerts USING staging ON alerts.external_id = staging.external_id "
     "WHEN MATCHED THEN UPDATE SET severity = staging.severity", "single SELECT"),
    ("CALL do_something()", "single SELECT"),
    ("EXPLAIN SELECT * FROM alerts", "single SELECT"),
    ("SELECT * FROM alerts; DROP TABLE alerts", "single SELECT"),
    ("SELECT * FROM alerts; SELECT * FROM other", "single SELECT"),
    ("SELECT * INTO new_table FROM alerts", "SELECT INTO"),
    ("SELECT * FROM alerts FOR UPDATE", "locking"),
    ("SELECT * FROM alerts FOR SHARE", "locking"),
    ("not even remotely valid sql ((((", "single SELECT"),
])
def test_rejects_non_select_or_malformed(query, expected_match):
    with pytest.raises(sql_security.SqlSecurityError, match=expected_match):
        sql_security.validate_read_only_query(query)


def test_rejects_data_modifying_cte_smuggled_behind_a_select():
    query = "WITH deleted AS (DELETE FROM alerts RETURNING *) SELECT * FROM deleted"
    with pytest.raises(sql_security.SqlSecurityError, match="DeleteStmt"):
        sql_security.validate_read_only_query(query)


def test_rejects_write_cte_even_when_unreferenced_by_outer_select():
    # The nested write still runs even if the outer SELECT never reads from its CTE's output --
    # the validator must not be fooled by "the dangerous part isn't in the SELECT list".
    query = "WITH x AS (UPDATE alerts SET severity = 'low' RETURNING 1) SELECT 1"
    with pytest.raises(sql_security.SqlSecurityError, match="UpdateStmt"):
        sql_security.validate_read_only_query(query)


# ----------------------------------------------------------------------------- rejected: functions
@pytest.mark.parametrize("query", [
    "SELECT pg_sleep(100)",
    "SELECT * FROM alerts WHERE pg_sleep(1) IS NULL",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT lo_import('/etc/shadow')",
    "SELECT dblink_exec('host=evil.example', 'DELETE FROM something')",
    "SELECT pg_terminate_backend(pg_backend_pid())",
    "SELECT set_config('search_path', 'pg_catalog', false)",
    "SELECT pg_advisory_lock(1)",
])
def test_rejects_unsafe_function_calls(query):
    with pytest.raises(sql_security.SqlSecurityError, match="disallowed function"):
        sql_security.validate_read_only_query(query)


# A schema-qualified call to the same dangerous function must be caught too: checking only the
# fully-joined "schema.function" form against a blocklist of bare names (the original bug) let any
# qualified spelling of a blocked function straight through, since "pg_catalog.pg_sleep" is never
# equal to "pg_sleep".
@pytest.mark.parametrize("query", [
    "SELECT pg_catalog.pg_sleep(100)",
    'SELECT "pg_catalog".pg_sleep(100)',
    "SELECT pg_catalog.pg_read_file('/etc/passwd')",
    "SELECT * FROM alerts WHERE pg_catalog.pg_sleep(1) IS NULL",
    "SELECT pg_catalog.dblink_exec('host=evil.example', 'DELETE FROM something')",
])
def test_rejects_schema_qualified_unsafe_function_calls(query):
    with pytest.raises(sql_security.SqlSecurityError, match="disallowed function"):
        sql_security.validate_read_only_query(query)


def test_allows_ordinary_functions_in_the_same_shape_of_query():
    # A function-name blocklist is only useful if it doesn't also catch everyday SQL -- this
    # guards against an over-broad match (e.g. matching any function whose name contains "lock").
    sql_security.validate_read_only_query(
        "SELECT lower(category), coalesce(severity, 'unknown'), now() FROM alerts")


# UNSAFE_FUNCTIONS previously listed "lo_read" and "lo_write", which are not real PostgreSQL
# function names (confirmed directly against a real PostgreSQL 16 instance's pg_proc catalog: no
# function named lo_read or lo_write exists), so they never matched anything. The real server-side
# large-object read/write primitives are loread and lowrite -- no underscore -- plus the newer
# lo_get/lo_put/lo_from_bytea whole-object functions, none of which were blocked at all.
@pytest.mark.parametrize("query", [
    "SELECT loread(0, 1000000)",
    "SELECT lowrite(0, 'data'::bytea)",
    "SELECT lo_get(12345)",
    "SELECT lo_get(12345, 0, 1000000)",
    "SELECT lo_put(12345, 0, 'data'::bytea)",
    "SELECT lo_from_bytea(0, 'data'::bytea)",
    "SELECT lo_truncate(0, 0)",
    "SELECT pg_file_write('/tmp/x', 'data', false)",
    "SELECT pg_file_rename('/tmp/x', '/tmp/y')",
    "SELECT pg_file_unlink('/tmp/x')",
])
def test_rejects_large_object_and_adminpack_functions_previously_missed(query):
    with pytest.raises(sql_security.SqlSecurityError, match="disallowed function"):
        sql_security.validate_read_only_query(query)


def test_loread_and_lowrite_are_real_functions_lo_read_and_lo_write_are_not(pg_conn):
    """Direct evidence for the gap closed above, not just an assertion about this module's own
    blocklist: confirms against a real, live PostgreSQL 16 instance (not memory or documentation)
    exactly which of these six names are real, callable functions."""
    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT proname FROM pg_proc WHERE proname = ANY(%(names)s)",
            {"names": ["lo_read", "lo_write", "loread", "lowrite", "lo_get", "lo_put"]})
        real_names = {row["proname"] for row in cur.fetchall()}
    assert real_names == {"loread", "lowrite", "lo_get", "lo_put"}, (
        "if this assertion starts failing, PostgreSQL's own large-object function names have "
        "changed and UNSAFE_FUNCTIONS above should be revisited")


# ----------------------------------------------------------------------------- rejected: schemas
@pytest.mark.parametrize("query", [
    "SELECT * FROM pg_catalog.pg_shadow",
    "SELECT rolname FROM pg_catalog.pg_roles",
    "SELECT table_name FROM information_schema.tables",
    "SELECT * FROM pg_toast.pg_toast_12345",
])
def test_rejects_system_catalog_schemas_even_without_an_allowlist(query):
    with pytest.raises(sql_security.SqlSecurityError, match="disallowed schema"):
        sql_security.validate_read_only_query(query)


def test_allowlist_rejects_a_schema_not_on_it():
    with pytest.raises(sql_security.SqlSecurityError, match="disallowed schema"):
        sql_security.validate_read_only_query(
            "SELECT * FROM other_tenant.alerts", allowed_schemas=frozenset({"tenant_42"}))


def test_allowlist_still_rejects_system_catalogs_even_if_named_explicitly():
    with pytest.raises(sql_security.SqlSecurityError, match="disallowed schema"):
        sql_security.validate_read_only_query(
            "SELECT * FROM pg_catalog.pg_shadow", allowed_schemas=frozenset({"pg_catalog"}))


# ----------------------------------------------------------------------------- placeholder stubbing
def test_named_parameter_placeholder_does_not_change_what_is_executed():
    """_stub_named_params only swaps the copy of the text handed to the parser; confirm the
    substitution itself is narrowly scoped (only the %(cursor)s token) and does not, for instance,
    also eat surrounding SQL or get confused by more than one occurrence of it. Only %(cursor)s is
    used here (not a second, differently-named placeholder) because poll_sql (app/transports.py)
    only ever supplies {"cursor": ...} as bound parameters -- see
    test_rejects_an_unsupported_named_placeholder below for why any other name is rejected."""
    stubbed = sql_security._stub_named_params(
        "SELECT * FROM alerts WHERE external_id > %(cursor)s AND external_id < %(cursor)s")
    assert stubbed == "SELECT * FROM alerts WHERE external_id > 'x' AND external_id < 'x'"
    sql_security.validate_read_only_query(
        "SELECT * FROM alerts WHERE external_id > %(cursor)s AND external_id < %(cursor)s")


def test_placeholder_value_cannot_smuggle_sql_past_the_validator():
    # Even a %(cursor)s token containing SQL-looking text is never itself parsed as SQL -- it's
    # data substituted by psycopg at execute() time, never spliced into the query text. Confirm the
    # validator's stub step treats the *token*, not any particular value, so this holds regardless
    # of what value the caller (eventually, a bound parameter) supplies.
    query = "SELECT * FROM alerts WHERE external_id > %(cursor)s"
    sql_security.validate_read_only_query(query)  # the query is validated once, independent of the bound value


def test_stub_named_params_handles_placeholder_with_no_preceding_whitespace():
    # PostgreSQL's lexer merges adjacent operator characters into one token (e.g. "a=%(x)s" lexes
    # the "=%" as a single multi-character operator), so a correct stub implementation must look at
    # whether '%' is the *last character* of a token, not assume '%' is always its own token.
    stubbed = sql_security._stub_named_params("SELECT * FROM alerts WHERE external_id=%(cursor)s")
    assert stubbed == "SELECT * FROM alerts WHERE external_id='x'"
    sql_security.validate_read_only_query("SELECT * FROM alerts WHERE external_id=%(cursor)s")


# ----------------------------------------------------------------------- psycopg placeholder semantics
#
# The tests above (and this module's _stub_named_params) used to rely on a claim that psycopg's own
# placeholder substitution is "context-aware" -- that it, like pglast's real-grammar lexer, leaves
# text inside a string literal, comment, quoted identifier, or dollar-quoted string alone. That claim
# was never verified against psycopg's actual implementation and is false: psycopg._queries.py
# recognizes a placeholder with a single regex scanned over the *raw* query text, with no knowledge
# of SQL syntax at all. Verified directly against the pinned psycopg (3.3.9) for every case below:
# text that merely *looks like* "%(cursor)s" inside a string literal, comment, quoted identifier, or
# dollar-quoted string is still matched and textually substituted by psycopg before PostgreSQL ever
# sees the query -- which, because the substitution happens *inside* what remains a quoted or
# commented region, is not itself a SQL-injection vector (PostgreSQL's own parser never treats that
# substituted text as a parameter reference there), but it does mean the query psycopg actually sends
# is not the query this module would otherwise have validated: either a runtime
# "could not determine data type of parameter" error (if that was the query's only placeholder) or
# silent corruption of the literal/comment/identifier text (if a genuine placeholder exists
# elsewhere). Separately, ANY unescaped, undoubled '%' -- a LIKE wildcard ('A%'), a modulo operator
# (id % 2), a to_char()/format() conversion -- causes psycopg to raise a ProgrammingError at
# execute() time even though pglast's real-grammar parse accepts it as perfectly ordinary SQL.
#
# _stub_named_params now cross-checks the query against psycopg's own raw-text placeholder regex
# (mirrored here as _PSYCOPG_PLACEHOLDER_RE) before accepting it, so a query this module validates is
# guaranteed to be a query psycopg can actually execute as intended -- rejecting, rather than quietly
# accepting and leaving to fail or misbehave later, anything that diverges.
@pytest.mark.parametrize("text", [
    "no percent here at all",
    "a literal percent %% doubled",
    "a genuine %(cursor)s placeholder",
    "a genuine positional %s placeholder",
    "a genuine %t placeholder",
    "a genuine %b placeholder",
    "an unsupported name %(tenant)s",
    "a malformed %(unterminated placeholder",
    "a trailing percent at the very end %",
    "a dangling open-paren form %(",
    "an invalid format char %(cursor)x",
    "multiple %(cursor)s placeholders %(cursor)s in one string",
    "percent then space % then more text",
])
def test_psycopg_placeholder_regex_matches_the_pinned_psycopg_version(text):
    """This module's cross-check (_PSYCOPG_PLACEHOLDER_RE) only protects anything if it keeps
    matching exactly what the pinned psycopg itself matches. Comparing the compiled patterns'
    *behavior* against a battery of representative inputs (rather than their source text, which can
    legitimately differ in whitespace/comments while matching identically) is what actually proves
    that; a future psycopg upgrade that changes its placeholder recognition will make this fail
    loudly, instead of this module's validator and psycopg's real behavior silently drifting apart
    again the way the original (false) "context-aware" claim did."""
    from psycopg._queries import _re_placeholder
    ours = [(m.start(), m.end(), m.group(0), m.group(1)) for m in sql_security._PSYCOPG_PLACEHOLDER_RE.finditer(text)]
    theirs_raw = list(_re_placeholder.finditer(text.encode()))
    theirs = [(m.start(), m.end(), m.group(0).decode(), m.group(1).decode() if m.group(1) else None)
              for m in theirs_raw]
    assert ours == theirs, (ours, theirs)


@pytest.mark.parametrize("query", [
    "SELECT * FROM alerts WHERE msg = 'literal %(cursor)s text'",
    "SELECT * FROM alerts -- a comment mentioning %(cursor)s\nWHERE external_id > %(cursor)s",
    "SELECT * FROM alerts WHERE msg = $$a dollar-quoted %(cursor)s string$$",
    'SELECT 1 AS "column_%(cursor)s_name" FROM alerts',
])
def test_rejects_cursor_lookalike_inside_literal_identifier_or_comment(query):
    with pytest.raises(sql_security.SqlSecurityError, match="not a genuine parameter reference"):
        sql_security.validate_read_only_query(query)


def test_rejects_an_unsupported_named_placeholder():
    # poll_sql (app/transports.py) only ever supplies {"cursor": ...}; a query naming any other
    # parameter would fail at execute() time with "query parameter missing: tenant" the moment
    # PostgreSQL actually ran it -- reject it at validation instead, with an actionable message.
    with pytest.raises(sql_security.SqlSecurityError, match="unsupported placeholder"):
        sql_security.validate_read_only_query(
            "SELECT * FROM alerts WHERE external_id > %(cursor)s AND tenant = %(tenant)s")


@pytest.mark.parametrize("query", [
    "SELECT * FROM alerts WHERE external_id > %s",
    "SELECT * FROM alerts WHERE external_id > %t",
    "SELECT * FROM alerts WHERE external_id > %b",
])
def test_rejects_bare_positional_placeholders(query):
    # poll_sql only ever binds a named {"cursor": ...} dict; a positional %s/%t/%b would also make
    # psycopg itself raise ("positional and named placeholders cannot be mixed") the moment a real
    # %(cursor)s appears anywhere else in the same query.
    with pytest.raises(sql_security.SqlSecurityError, match="positional placeholder"):
        sql_security.validate_read_only_query(query)


@pytest.mark.parametrize("query", [
    "SELECT * FROM alerts WHERE msg LIKE 'A%'",           # LIKE wildcard
    "SELECT * FROM alerts WHERE external_id::int % 2 = 0",         # modulo operator
])
def test_rejects_an_unescaped_literal_percent_sign(query):
    # Confirmed empirically against the pinned psycopg: either of these queries is perfectly
    # ordinary, safe SQL by PostgreSQL's own grammar, but psycopg's placeholder regex treats the
    # lone '%' as the start of a placeholder attempt and raises a ProgrammingError at execute() time
    # ("incomplete placeholder" / "only '%s', '%b', '%t' are allowed as placeholders"). Rejecting it
    # here, with a message telling the operator to double it as '%%', is far more useful than letting
    # a perfectly reasonable LIKE pattern or modulo expression fail confusingly mid-poll.
    with pytest.raises(sql_security.SqlSecurityError, match="unescaped '%'"):
        sql_security.validate_read_only_query(query)


def test_accepts_a_doubled_percent_sign_as_an_escaped_literal():
    # '%%' is how an operator spells a literal '%' for psycopg -- confirmed it collapses to a plain
    # '%' and executes correctly against a real connection in test_transports.py; here it must at
    # least validate as ordinary SQL, with the genuine %(cursor)s alongside it still recognized.
    query = "SELECT * FROM alerts WHERE msg LIKE 'A%%' AND external_id > %(cursor)s"
    sql_security.validate_read_only_query(query)
    # _stub_named_params must collapse '%%' to a single '%' here too, exactly as psycopg does in
    # the text it actually sends to PostgreSQL -- see test_stub_named_params_collapses_doubled_percent_
    # signs_to_match_what_psycopg_actually_sends below for why leaving it uncollapsed would mean the
    # text this module validates is not byte-for-byte what psycopg executes.
    assert sql_security._stub_named_params(query) == "SELECT * FROM alerts WHERE msg LIKE 'A%' AND external_id > 'x'"


def test_stub_named_params_collapses_doubled_percent_signs_to_match_what_psycopg_actually_sends():
    """psycopg's placeholder regex has no concept of SQL context: it collapses every '%%' it finds
    in the raw query text to a single literal '%', wherever that text appears -- inside a string
    literal, inside a comment, inside a quoted identifier, or in bare, unquoted SQL. If this
    module's stub left '%%' uncollapsed, the text it hands to pglast for structural validation would
    not be byte-for-byte identical to what psycopg actually executes: outside any quoted region,
    PostgreSQL's lexer treats a run of operator characters as one token, so unquoted "id %% 2" would
    parse as a (structurally valid, semantically undefined) "%%" operator expression, not as the
    "id % 2" modulo expression psycopg actually sends. Confirm the collapse happens everywhere the
    doubled sign appears, not merely inside a string literal."""
    stubbed = sql_security._stub_named_params(
        "SELECT * FROM alerts WHERE msg LIKE 'A%%B' -- a comment with %% too\n"
        "AND external_id::int %% 5 = %(cursor)s")
    assert stubbed == (
        "SELECT * FROM alerts WHERE msg LIKE 'A%B' -- a comment with % too\n"
        "AND external_id::int % 5 = 'x'")
    # And the collapsed text is exactly what a real PostgreSQL grammar parse accepts as one
    # ordinary, safe SELECT -- not merely a string this module's own regex happens to produce.
    sql_security.validate_read_only_query(
        "SELECT * FROM alerts WHERE msg LIKE 'A%%B' -- a comment with %% too\n"
        "AND external_id::int %% 5 = %(cursor)s")


# ----------------------------------------------------------------------- true differential testing
#
# The tests above confirm _stub_named_params produces the *string* psycopg is expected to send.
# These go one step further and prove it directly: feed the same query through psycopg's own query-
# rewriting machinery (psycopg._queries.PostgresQuery, the exact code path cur.execute() uses to turn
# "%(cursor)s"/"%%"-bearing text into the $-numbered, extended-protocol statement actually sent over
# the wire) with the same {"cursor": ...} parameter dict poll_sql always supplies, then parse *both*
# that real, psycopg-rewritten text (with its $1 marker canonicalized to the same 'x' literal this
# module's stub uses) and this module's own stubbed text with the real PostgreSQL grammar (pglast),
# and assert the two parse trees -- not just the two strings -- are structurally identical. A parse-
# tree comparison catches anything a plain string comparison could miss (for instance two different
# token sequences that happen to parse to the same AST, or vice versa) and is the strongest evidence
# available, short of a live PostgreSQL connection, that "the query this module validates is the
# query psycopg will actually execute."
def _real_psycopg_rewrite(query: str, params: dict) -> str:
    """Return the exact query text psycopg's own query-rewriting layer produces for `query` and
    `params` -- the same code path app.transports.poll_sql's cur.execute(query, {"cursor": ...})
    uses internally, before the text (with $1/$2/... extended-protocol parameter markers in place of
    each %(name)s) is sent to the server. Exercised directly, with no live connection needed:
    psycopg's Transformer/PostgresQuery pair only need a parameter dict and the raw query text --
    the actual network round trip happens later, inside psycopg's Cursor.execute(), and is not part
    of what this function (or PostgresQuery.convert()) does."""
    from psycopg._queries import PostgresQuery
    from psycopg._transformer import Transformer
    pg_query = PostgresQuery(Transformer())
    pg_query.convert(query.encode("utf-8"), params)
    return pg_query.query.decode("utf-8")


def _canonicalize_param_markers(rewritten: str) -> str:
    """Replace every psycopg extended-protocol parameter marker ($1, $2, ...) with the same harmless
    string literal ('x') this module's _stub_named_params substitutes for %(cursor)s, so the real,
    psycopg-rewritten query text and this module's stubbed text can be compared on equal footing: a
    real PostgreSQL connection would bind an actual value to $1 over the wire, never a literal 'x',
    but structurally (for parse-tree comparison purposes) a bound parameter occupies exactly the
    position an equivalent literal would, and $N is itself valid PostgreSQL parameter-reference
    syntax that pglast can parse on its own -- this substitution exists only to make the comparison
    exact, not to work around any parsing limitation."""
    return re.sub(r"\$\d+", "'x'", rewritten)


@pytest.mark.parametrize("query", [
    "SELECT * FROM alerts",                                                      # no placeholder at all
    "SELECT * FROM alerts WHERE external_id > %(cursor)s",                       # a genuine placeholder, no %%
    "SELECT * FROM alerts WHERE msg LIKE 'A%%B'",                                # LIKE wildcard, no placeholder
    "SELECT * FROM alerts WHERE msg LIKE 'A%%B' AND external_id > %(cursor)s",   # LIKE wildcard + placeholder
    "SELECT * FROM alerts WHERE external_id::int %% 5 = 0",                     # modulo operator, no placeholder
    "SELECT * FROM alerts WHERE external_id::int %% 5 = %(cursor)s",            # modulo operator + placeholder
    "SELECT * FROM alerts WHERE msg = 'a %%(cursor)s literal' AND external_id > %(cursor)s",
    # ^ an escaped, placeholder-*shaped* literal (a doubled '%' followed by ordinary text that
    # happens to spell "(cursor)s") alongside a genuine placeholder elsewhere in the same query.
    "SELECT * FROM alerts WHERE msg LIKE 'a%%%%b'",                             # consecutive doubled percent signs
    "SELECT * FROM alerts WHERE msg LIKE 'ends in a percent %%'",               # a trailing doubled percent sign
    "SELECT * FROM alerts WHERE msg = 'héllo wörld: 日本語 ünïcode'",             # non-ASCII content, no placeholder
    "SELECT * FROM alerts WHERE msg = 'héllo wörld: 日本語' AND external_id > %(cursor)s",  # non-ASCII + placeholder
])
def test_stub_named_params_structurally_matches_what_psycopg_actually_sends(query):
    """The real differential test: parse *both* texts with the real PostgreSQL grammar (pglast) and
    compare the resulting parse trees, not just the strings, for every representative case called
    out by name in the production-security programme -- escaped percent signs, the modulo operator,
    LIKE wildcards, escaped placeholder-shaped text, consecutive and trailing percent signs, queries
    with and without a bound placeholder, and non-ASCII (Unicode) content."""
    stubbed = sql_security._stub_named_params(query)
    real_rewritten = _real_psycopg_rewrite(query, {"cursor": "sentinel-cursor-value"})
    real_canonical = _canonicalize_param_markers(real_rewritten)
    assert pglast.parse_sql(stubbed) == pglast.parse_sql(real_canonical), (stubbed, real_canonical)
    # And, independently, that the stubbed text is itself accepted as safe, ordinary SQL -- the
    # structural-equivalence proof above is only meaningful for a query this module actually allows.
    sql_security.validate_read_only_query(query)


def test_stub_named_params_structurally_matches_psycopg_for_the_complete_wrapped_poll_sql_statement():
    """app.transports.poll_sql never executes the operator's query text alone -- it always wraps it
    exactly as follows (see poll_sql's own cur.execute call):

        f"SELECT * FROM ({query.rstrip(';')}) q LIMIT {MAX_POLL_ROWS}"

    before handing the wrapped statement to psycopg with the same {"cursor": ...} parameter dict.
    Confirm the equivalence proof above holds for that *complete* wrapped statement, not merely the
    inner, operator-authored query in isolation -- the wrapping syntax itself (the outer SELECT, the
    "q" alias, the LIMIT clause) is also part of what pglast parses and psycopg executes, and must
    itself survive the round trip unchanged alongside the operator's own %%/%(cursor)s handling."""
    from app.transports import MAX_POLL_ROWS
    inner_query = "SELECT * FROM alerts WHERE msg LIKE 'A%%B' AND external_id::int %% 5 = %(cursor)s"
    # Mirrors poll_sql's own wrapping exactly, with static test data (never untrusted input) --
    # nosec: this is the same pattern production's own poll_sql already justifies at its call site.
    wrapped = f"SELECT * FROM ({inner_query.rstrip(';')}) q LIMIT {MAX_POLL_ROWS}"  # nosec B608
    stubbed = sql_security._stub_named_params(wrapped)
    real_rewritten = _real_psycopg_rewrite(wrapped, {"cursor": "sentinel-cursor-value"})
    real_canonical = _canonicalize_param_markers(real_rewritten)
    assert pglast.parse_sql(stubbed) == pglast.parse_sql(real_canonical), (stubbed, real_canonical)


# ----------------------------------------------------------------------------- assert_safe_role
@pytest.fixture
def pg_conn():
    with psycopg.connect(ADMIN_DSN, row_factory=dict_row, autocommit=True) as conn:
        yield conn


def test_assert_safe_role_rejects_a_superuser_connection(pg_conn):
    with pg_conn.cursor() as cur:
        with pytest.raises(sql_security.SqlSecurityError, match="least-privilege"):
            sql_security.assert_safe_role(cur)


def test_assert_safe_role_accepts_a_restricted_role(pg_conn):
    password = uuid.uuid4().hex
    with pg_conn.cursor() as cur:
        cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_ro")
        cur.execute("CREATE ROLE aav_sql_security_test_ro LOGIN "
                    f"NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '{password}'")
    try:
        info = psycopg.conninfo.conninfo_to_dict(ADMIN_DSN)
        info["user"] = "aav_sql_security_test_ro"
        info["password"] = password
        with psycopg.connect(**info, row_factory=dict_row, autocommit=True) as restricted:
            with restricted.cursor() as cur:
                sql_security.assert_safe_role(cur)   # must not raise
    finally:
        with pg_conn.cursor() as cur:
            cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_ro")


def test_assert_safe_role_rejects_each_unsafe_attribute_individually(pg_conn):
    for attr in sql_security._UNSAFE_ROLE_ATTRIBUTES:
        role = f"aav_sql_security_test_{attr}"
        flag_sql = {
            "rolsuper": "SUPERUSER",
            "rolcreatedb": "CREATEDB",
            "rolcreaterole": "CREATEROLE",
            "rolreplication": "REPLICATION",
            "rolbypassrls": "BYPASSRLS",
        }[attr]
        password = uuid.uuid4().hex
        with pg_conn.cursor() as cur:
            cur.execute(f"DROP ROLE IF EXISTS {role}")
            cur.execute(f"CREATE ROLE {role} LOGIN {flag_sql} PASSWORD '{password}'")
        try:
            info = psycopg.conninfo.conninfo_to_dict(ADMIN_DSN)
            info["user"] = role
            info["password"] = password
            with psycopg.connect(**info, row_factory=dict_row, autocommit=True) as conn:
                with conn.cursor() as cur:
                    with pytest.raises(sql_security.SqlSecurityError, match=attr):
                        sql_security.assert_safe_role(cur)
        finally:
            with pg_conn.cursor() as cur:
                cur.execute(f"DROP ROLE IF EXISTS {role}")


def test_assert_safe_role_rejects_noinherit_membership_in_a_superuser_role(pg_conn):
    """A role whose own pg_roles row has rolsuper=false is still unsafe if it is a *member* of a
    superuser-equivalent role -- even with NOINHERIT, which grants no privilege automatically but
    is one SET ROLE away from undoing every check in this module. The original version of
    assert_safe_role only looked at the connecting role's own five boolean attributes and missed
    exactly this case."""
    password = uuid.uuid4().hex
    with pg_conn.cursor() as cur:
        cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_member")
        cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_super_target")
        cur.execute("CREATE ROLE aav_sql_security_test_super_target SUPERUSER")
        cur.execute("CREATE ROLE aav_sql_security_test_member LOGIN NOSUPERUSER NOINHERIT "
                    f"PASSWORD '{password}'")
        cur.execute("GRANT aav_sql_security_test_super_target TO aav_sql_security_test_member")
    try:
        info = psycopg.conninfo.conninfo_to_dict(ADMIN_DSN)
        info["user"] = "aav_sql_security_test_member"
        info["password"] = password
        with psycopg.connect(**info, row_factory=dict_row, autocommit=True) as conn:
            with conn.cursor() as cur:
                with pytest.raises(sql_security.SqlSecurityError, match="superuser-equivalent"):
                    sql_security.assert_safe_role(cur)
    finally:
        with pg_conn.cursor() as cur:
            cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_member")
            cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_super_target")


@pytest.mark.parametrize("predefined_role", list(sql_security._UNSAFE_PREDEFINED_ROLES))
def test_assert_safe_role_rejects_membership_in_predefined_privileged_roles(pg_conn, predefined_role):
    """Membership in a predefined role such as pg_read_server_files or pg_execute_server_program
    grants a specific dangerous capability outright, independent of the five classic superuser-
    adjacent attributes -- a role with none of those five set can still read arbitrary files or
    run an arbitrary server-side program if it belongs to one of these."""
    role = "aav_sql_security_test_predef"
    password = uuid.uuid4().hex
    with pg_conn.cursor() as cur:
        cur.execute(f"DROP ROLE IF EXISTS {role}")
        cur.execute(f"CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    f"NOREPLICATION NOBYPASSRLS PASSWORD '{password}'")
        cur.execute(f"GRANT {predefined_role} TO {role}")
    try:
        info = psycopg.conninfo.conninfo_to_dict(ADMIN_DSN)
        info["user"] = role
        info["password"] = password
        with psycopg.connect(**info, row_factory=dict_row, autocommit=True) as conn:
            with conn.cursor() as cur:
                with pytest.raises(sql_security.SqlSecurityError, match="predefined privileged role"):
                    sql_security.assert_safe_role(cur)
    finally:
        with pg_conn.cursor() as cur:
            cur.execute(f"DROP ROLE IF EXISTS {role}")


def test_assert_safe_role_accepts_a_role_with_only_ordinary_table_grants(pg_conn):
    """Negative control: a role that is restricted in every way this function checks, but has an
    ordinary SELECT grant on a table, must still be accepted -- this function is not supposed to
    reject every non-superuser role, only ones that are superuser-equivalent directly, by
    membership, or by predefined-role membership."""
    password = uuid.uuid4().hex
    with pg_conn.cursor() as cur:
        cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_ordinary")
        cur.execute("CREATE ROLE aav_sql_security_test_ordinary LOGIN "
                    f"NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '{password}'")
    try:
        info = psycopg.conninfo.conninfo_to_dict(ADMIN_DSN)
        info["user"] = "aav_sql_security_test_ordinary"
        info["password"] = password
        with psycopg.connect(**info, row_factory=dict_row, autocommit=True) as conn:
            with conn.cursor() as cur:
                sql_security.assert_safe_role(cur)  # must not raise
    finally:
        with pg_conn.cursor() as cur:
            cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_ordinary")


# ----------------------------------------------------------------------------- pin_search_path /
# real database-level permission enforcement (not just the parser)
#
# These tests use a genuinely multi-schema database and genuinely under-granted roles -- they
# exercise PostgreSQL's own GRANT/REVOKE system, not app.sql_security's text-level checks, to prove
# the database itself, not just the structural validator, is a real and independent backstop.
@pytest.fixture
def two_tenant_db(pg_conn):
    """A scratch database with two schemas (tenant_a, tenant_b), each holding a same-named table
    with a single, distinguishable row, plus two roles: aav_sql_security_test_broad (granted on
    both schemas, with its own default search_path pointed at tenant_b first -- representing a
    broadly-provisioned service account) and aav_sql_security_test_narrow (granted on tenant_a
    only, for a genuine permission-denied check against tenant_b)."""
    name = "aav_sql_security_two_tenant"
    # Both scratch roles below exist only for this fixture and are torn down at the end of it, so
    # sharing one random password between them is fine -- what matters is that it is a *real*
    # password each role actually has (not ADMIN_DSN's own), since a password-authenticated server
    # (CI) rejects a role with none set regardless of what is supplied on the connection.
    password = uuid.uuid4().hex
    with pg_conn.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        cur.execute(f"CREATE DATABASE {name}")
    info = psycopg.conninfo.conninfo_to_dict(ADMIN_DSN)
    info["dbname"] = name
    with psycopg.connect(**info, row_factory=dict_row, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE SCHEMA tenant_a")
            cur.execute("CREATE SCHEMA tenant_b")
            cur.execute("CREATE TABLE tenant_a.events (id int, msg text)")
            cur.execute("CREATE TABLE tenant_b.events (id int, msg text)")
            cur.execute("INSERT INTO tenant_a.events VALUES (1, 'a-event')")
            cur.execute("INSERT INTO tenant_b.events VALUES (2, 'b-event')")
            cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_broad")
            cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_narrow")
            cur.execute("CREATE ROLE aav_sql_security_test_broad LOGIN "
                        f"NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '{password}'")
            cur.execute("CREATE ROLE aav_sql_security_test_narrow LOGIN "
                        f"NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '{password}'")
            cur.execute(f"GRANT CONNECT ON DATABASE {name} TO aav_sql_security_test_broad, "
                        "aav_sql_security_test_narrow")
            cur.execute("GRANT USAGE ON SCHEMA tenant_a, tenant_b TO aav_sql_security_test_broad")
            cur.execute("GRANT SELECT ON tenant_a.events, tenant_b.events "
                        "TO aav_sql_security_test_broad")
            cur.execute("ALTER ROLE aav_sql_security_test_broad SET search_path TO tenant_b, tenant_a")
            cur.execute("GRANT USAGE ON SCHEMA tenant_a TO aav_sql_security_test_narrow")
            cur.execute("GRANT SELECT ON tenant_a.events TO aav_sql_security_test_narrow")
    info["password"] = password  # override ADMIN_DSN's own password: the tests below connect as
    # one of the two roles above, each of which has *this* password, not the admin's.
    yield info
    with pg_conn.cursor() as cur:
        # Drop the database first: it still holds GRANT CONNECT privilege entries referencing these
        # roles, and PostgreSQL refuses to drop a role that owns or is granted privileges on objects
        # that still exist.
        cur.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_broad")
        cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_narrow")


def test_pin_search_path_overrides_the_connections_own_default(two_tenant_db):
    """Without pinning, an unqualified 'FROM events' resolves per the *role's* own default
    search_path (tenant_b first) -- a role that is broadly granted across tenants could easily read
    the wrong one. pin_search_path must force resolution to exactly the operator's configured
    allowed_schemas regardless of what the connection's own default says.

    SET LOCAL (what pin_search_path uses) only lasts for the current transaction, so -- just like
    poll_sql's real usage under "with psycopg.connect(...) as conn:" -- these connections are left
    in psycopg's default (non-autocommit) mode and each check runs inside its own explicit
    transaction, committed or rolled back deliberately, rather than relying on autocommit's
    one-statement-per-transaction behaviour, which would make a SET LOCAL revert before the very
    next statement runs."""
    info = dict(two_tenant_db, user="aav_sql_security_test_broad")
    with psycopg.connect(**info, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM events")
            assert cur.fetchall()[0]["msg"] == "b-event"  # the role's own default, unpinned
        conn.rollback()
        with conn.cursor() as cur:
            sql_security.pin_search_path(cur, frozenset({"tenant_a"}))
            cur.execute("SELECT * FROM events")
            assert cur.fetchall()[0]["msg"] == "a-event"  # pinned, overriding the role's own default
        conn.rollback()


def test_pin_search_path_noop_when_allowed_schemas_is_none(two_tenant_db):
    info = dict(two_tenant_db, user="aav_sql_security_test_broad")
    with psycopg.connect(**info, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            sql_security.pin_search_path(cur, None)  # no allow-list configured: no-op
            cur.execute("SELECT * FROM events")
            assert cur.fetchall()[0]["msg"] == "b-event"  # unchanged: the connection's own default
        conn.rollback()


def test_pin_search_path_empty_allowlist_blocks_all_unqualified_resolution(two_tenant_db):
    info = dict(two_tenant_db, user="aav_sql_security_test_broad")
    with psycopg.connect(**info, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            sql_security.pin_search_path(cur, frozenset())
            with pytest.raises(psycopg.errors.UndefinedTable):
                cur.execute("SELECT * FROM events")
        conn.rollback()


def test_pin_search_path_rejects_an_invalid_schema_name(two_tenant_db):
    info = dict(two_tenant_db, user="aav_sql_security_test_broad")
    with psycopg.connect(**info, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            with pytest.raises(sql_security.SqlSecurityError, match="invalid schema name"):
                sql_security.pin_search_path(cur, frozenset({"tenant_a; DROP SCHEMA tenant_b"}))
        conn.rollback()


def test_database_itself_denies_a_genuinely_under_granted_role(two_tenant_db):
    """The real negative-integration-test gap: prove PostgreSQL's own permission system, not just
    app.sql_security's parser-level checks, denies cross-tenant access. This connects as a role
    that was never granted anything on tenant_b and issues the query directly against psycopg,
    bypassing validate_read_only_query entirely -- demonstrating that even if the structural
    validator had a gap, the database's own GRANTs are a real, independent backstop."""
    info = dict(two_tenant_db, user="aav_sql_security_test_narrow")
    with psycopg.connect(**info, row_factory=dict_row, autocommit=True) as conn:
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="tenant_b"):
                cur.execute("SELECT * FROM tenant_b.events")
        with conn.cursor() as cur:  # the role's own granted schema still works
            cur.execute("SELECT * FROM tenant_a.events")
            assert cur.fetchall()[0]["msg"] == "a-event"


# ----------------------------------------------------------------------------- normalize_allowed_schemas
# Section 3 (schema policy enforcement): config.allowed_schemas previously reached both
# validate_read_only_query and pin_search_path via two independent, unvalidated
# frozenset(allowed_schemas) conversions in transports.poll_sql -- no check that the raw config
# value was even a list, let alone a list of valid schema-name strings. These tests cover
# normalize_allowed_schemas, the single validation point that replaced both conversions.
def test_normalize_allowed_schemas_accepts_none():
    assert sql_security.normalize_allowed_schemas(None) is None


def test_normalize_allowed_schemas_preserves_operator_specified_order():
    # A list, a tuple, and a generator (anything iterable) -- order preserved, not alphabetized.
    assert sql_security.normalize_allowed_schemas(["tenant_b", "tenant_a"]) == ("tenant_b", "tenant_a")
    assert sql_security.normalize_allowed_schemas(("zz", "aa")) == ("zz", "aa")
    assert sql_security.normalize_allowed_schemas(s for s in ["zz", "aa"]) == ("zz", "aa")


def test_normalize_allowed_schemas_deduplicates_keeping_first_occurrence():
    assert sql_security.normalize_allowed_schemas(["tenant_b", "tenant_a", "tenant_b"]) == ("tenant_b", "tenant_a")


def test_normalize_allowed_schemas_rejects_a_bare_string():
    # The core bug this closes: a plain string is itself a sequence of characters in Python, so an
    # operator config value of allowed_schemas: "public" (instead of ["public"]) must be rejected
    # outright, not silently reinterpreted as frozenset("public") == {'p','u','b','l','i','c'}.
    with pytest.raises(sql_security.SqlSecurityError, match="not a single string"):
        sql_security.normalize_allowed_schemas("public")


def test_normalize_allowed_schemas_rejects_bytes():
    with pytest.raises(sql_security.SqlSecurityError, match="not a single string"):
        sql_security.normalize_allowed_schemas(b"public")


@pytest.mark.parametrize("bad", [123, 3.14, True, object()])
def test_normalize_allowed_schemas_rejects_non_iterable_types(bad):
    with pytest.raises(sql_security.SqlSecurityError):
        sql_security.normalize_allowed_schemas(bad)


@pytest.mark.parametrize("entries", [
    [123],                      # non-string entry
    [None],
    [""],                       # empty string: not a valid identifier
    ["tenant-42"],               # hyphen is not a valid unquoted identifier character
    ["tenant 42"],               # whitespace
    ["tenant_42; DROP SCHEMA tenant_43"],
    ["a" * 64],                  # 64 bytes: one over the 63-byte PostgreSQL identifier limit
    ["tenant_42\n"],             # trailing newline: see test_identifier_regex_uses_fullmatch_not_match
    ["tenant_42\ndrop schema tenant_43"],  # embedded newline followed by other text
])
def test_normalize_allowed_schemas_rejects_malformed_entries(entries):
    with pytest.raises(sql_security.SqlSecurityError):
        sql_security.normalize_allowed_schemas(entries)


def test_identifier_regex_uses_fullmatch_not_match():
    """_SAFE_IDENTIFIER_RE is deliberately written with no ^/$ anchors and is matched with
    re.fullmatch(), never re.match(). The two are not interchangeable here: in Python, $ matches
    not only the absolute end of a string but also the position immediately before a single
    trailing newline, so an anchored ^...$ pattern checked with .match() -- this module's original
    implementation -- would wrongly treat "tenant_42\n" as equal to "tenant_42". fullmatch() has no
    such exception: it requires the match to consume the entire string. This test fails against the
    old ^...$ + .match() combination and passes against the current fullmatch()-based one -- a
    concrete demonstration, not just an assertion about which method name is called."""
    # The historical bug, reproduced directly against the exact old pattern shape (anchors + .match()):
    old_style_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
    assert old_style_re.match("tenant_42\n"), (
        "sanity check: this is the bug being guarded against -- if this assertion itself starts "
        "failing, Python's re module semantics have changed and this test should be revisited")
    # This module's actual, current behavior must not reproduce that bug:
    assert sql_security._SAFE_IDENTIFIER_RE.fullmatch("tenant_42\n") is None
    with pytest.raises(sql_security.SqlSecurityError, match="invalid schema name"):
        sql_security.normalize_allowed_schemas(["tenant_42\n"])
    # pin_search_path validates every schema name itself, independent of normalize_allowed_schemas,
    # before it ever touches `cur` -- confirmed here by passing None for cur and seeing the
    # SqlSecurityError raised before any attempt to call a method on it.
    with pytest.raises(sql_security.SqlSecurityError, match="invalid schema name"):
        sql_security.pin_search_path(None, ("tenant_42\n",))


@pytest.mark.parametrize("blocked", sorted(sql_security.ALWAYS_BLOCKED_SCHEMAS))
def test_normalize_allowed_schemas_rejects_always_blocked_schemas(blocked):
    # An operator cannot widen access to a system catalog schema merely by listing it in
    # allowed_schemas -- the allow-list is only ever supposed to narrow access.
    with pytest.raises(sql_security.SqlSecurityError, match="always blocked"):
        sql_security.normalize_allowed_schemas(["tenant_42", blocked])


def test_normalize_allowed_schemas_accepts_a_valid_list():
    assert sql_security.normalize_allowed_schemas(["tenant_42", "shared"]) == ("tenant_42", "shared")


def test_pin_search_path_honours_operator_specified_order_not_alphabetical(two_tenant_db):
    """The previous implementation re-sorted allowed_schemas alphabetically inside pin_search_path
    (sorted(allowed_schemas)), discarding whatever order the operator actually configured. Both
    tenant_a and tenant_b hold a same-named "events" table with a distinguishable row, so which one
    an unqualified "FROM events" resolves against is a direct, observable proof of which schema is
    actually searched first -- this fails if pin_search_path silently alphabetizes again."""
    info = dict(two_tenant_db, user="aav_sql_security_test_broad")
    with psycopg.connect(**info, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            sql_security.pin_search_path(cur, ("tenant_b", "tenant_a"))  # tenant_b first, operator's choice
            cur.execute("SELECT * FROM events")
            assert cur.fetchall()[0]["msg"] == "b-event"
        conn.rollback()
        with conn.cursor() as cur:
            sql_security.pin_search_path(cur, ("tenant_a", "tenant_b"))  # reversed: tenant_a first
            cur.execute("SELECT * FROM events")
            assert cur.fetchall()[0]["msg"] == "a-event"
        conn.rollback()


def test_normalize_allowed_schemas_output_is_accepted_end_to_end_by_both_functions(two_tenant_db):
    """The normalized tuple normalize_allowed_schemas() returns is exactly what both
    validate_read_only_query() and pin_search_path() are meant to be called with in real usage
    (transports.poll_sql) -- proven here by actually calling both with its output, against a real
    database, rather than only asserting on normalize_allowed_schemas()'s return value in
    isolation."""
    allowed = sql_security.normalize_allowed_schemas(["tenant_a"])
    sql_security.validate_read_only_query("SELECT * FROM tenant_a.events", allowed_schemas=allowed)
    with pytest.raises(sql_security.SqlSecurityError, match="disallowed schema"):
        sql_security.validate_read_only_query("SELECT * FROM tenant_b.events", allowed_schemas=allowed)
    info = dict(two_tenant_db, user="aav_sql_security_test_broad")
    with psycopg.connect(**info, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            sql_security.pin_search_path(cur, allowed)
            cur.execute("SELECT * FROM events")
            assert cur.fetchall()[0]["msg"] == "a-event"
        conn.rollback()
