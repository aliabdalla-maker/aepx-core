"""BANDIT-16: structural validation of SQL pull-integration queries (app.sql_security), and the
companion least-privilege-role check used by app.transports.poll_sql.

These tests exercise app.sql_security directly rather than only through transports.poll_sql, so a
failure here points straight at the validator instead of requiring a live database connection to
even observe the rejection. test_transports.py::test_sql_pull_with_cursor still covers the
end-to-end path (a real least-privilege role, a real poll, a real rejected query) against the
disposable PostgreSQL instance.
"""
from __future__ import annotations

import psycopg
import pytest
from psycopg.rows import dict_row

from app import sql_security
from conftest import ADMIN_DSN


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
    with pg_conn.cursor() as cur:
        cur.execute("DROP ROLE IF EXISTS aav_sql_security_test_ro")
        cur.execute("CREATE ROLE aav_sql_security_test_ro LOGIN "
                    "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS")
    try:
        info = psycopg.conninfo.conninfo_to_dict(ADMIN_DSN)
        info["user"] = "aav_sql_security_test_ro"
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
        with pg_conn.cursor() as cur:
            cur.execute(f"DROP ROLE IF EXISTS {role}")
            cur.execute(f"CREATE ROLE {role} LOGIN {flag_sql}")
        try:
            info = psycopg.conninfo.conninfo_to_dict(ADMIN_DSN)
            info["user"] = role
            with psycopg.connect(**info, row_factory=dict_row, autocommit=True) as conn:
                with conn.cursor() as cur:
                    with pytest.raises(sql_security.SqlSecurityError, match=attr):
                        sql_security.assert_safe_role(cur)
        finally:
            with pg_conn.cursor() as cur:
                cur.execute(f"DROP ROLE IF EXISTS {role}")
