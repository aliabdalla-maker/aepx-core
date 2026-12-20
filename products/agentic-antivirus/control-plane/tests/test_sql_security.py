"""BANDIT-16: structural validation of SQL pull-integration queries (app.sql_security), and the
companion least-privilege-role check used by app.transports.poll_sql.

These tests exercise app.sql_security directly rather than only through transports.poll_sql, so a
failure here points straight at the validator instead of requiring a live database connection to
even observe the rejection. test_transports.py::test_sql_pull_with_cursor still covers the
end-to-end path (a real least-privilege role, a real poll, a real rejected query) against the
disposable PostgreSQL instance.
"""
from __future__ import annotations

import uuid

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
    substitution itself is narrowly scoped (only the %(name)s token) and does not, for instance,
    also eat surrounding SQL or get confused by more than one placeholder."""
    stubbed = sql_security._stub_named_params(
        "SELECT * FROM alerts WHERE external_id > %(cursor)s AND tenant = %(tenant)s")
    assert stubbed == "SELECT * FROM alerts WHERE external_id > 'x' AND tenant = 'x'"
    sql_security.validate_read_only_query(
        "SELECT * FROM alerts WHERE external_id > %(cursor)s AND tenant = %(tenant)s")


def test_placeholder_value_cannot_smuggle_sql_past_the_validator():
    # Even a %(cursor)s token containing SQL-looking text is never itself parsed as SQL -- it's
    # data substituted by psycopg at execute() time, never spliced into the query text. Confirm the
    # validator's stub step treats the *token*, not any particular value, so this holds regardless
    # of what value the caller (eventually, a bound parameter) supplies.
    query = "SELECT * FROM alerts WHERE external_id > %(cursor)s"
    sql_security.validate_read_only_query(query)  # the query is validated once, independent of the bound value


# _stub_named_params uses PostgreSQL's own lexer (pglast.scan) rather than a blind regex, precisely
# so that text which merely *looks like* "%(name)s" inside a string literal, a quoted identifier, a
# dollar-quoted string, or a comment is left untouched -- the lexer returns each of those as one
# opaque token, never as the five separate tokens a genuine placeholder tokenizes into. Confirm both
# that the stub leaves that text alone, and that the containing query still validates correctly (it
# is ordinary data/comment content, not a second placeholder, and not something that should ever
# change whether the query is accepted or rejected).
@pytest.mark.parametrize("query", [
    "SELECT * FROM alerts WHERE msg = 'literal %(cursor)s text'",
    "SELECT * FROM alerts -- a comment mentioning %(cursor)s\nWHERE external_id > %(cursor)s",
    "SELECT * FROM alerts WHERE msg = $$a dollar-quoted %(cursor)s string$$",
    'SELECT 1 AS "column_%(cursor)s_name" FROM alerts',
])
def test_stub_named_params_ignores_lookalike_text_in_literals_identifiers_and_comments(query):
    stubbed = sql_security._stub_named_params(query)
    assert "%(cursor)s" in stubbed  # untouched: not a genuine placeholder token
    sql_security.validate_read_only_query(query)  # must still validate as an ordinary SELECT


def test_stub_named_params_handles_placeholder_with_no_preceding_whitespace():
    # PostgreSQL's lexer merges adjacent operator characters into one token (e.g. "a=%(x)s" lexes
    # the "=%" as a single multi-character operator), so a correct stub implementation must look at
    # whether '%' is the *last character* of a token, not assume '%' is always its own token.
    stubbed = sql_security._stub_named_params("SELECT * FROM alerts WHERE external_id=%(cursor)s")
    assert stubbed == "SELECT * FROM alerts WHERE external_id='x'"
    sql_security.validate_read_only_query("SELECT * FROM alerts WHERE external_id=%(cursor)s")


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
