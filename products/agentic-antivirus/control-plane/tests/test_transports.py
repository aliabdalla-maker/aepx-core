"""INT-02 transports beyond REST: gRPC push, SQL and IMAP pull. Each ends in the same canonical ingestion as the
webhook (validation, dedup, attribution, incidents, audit)."""
from __future__ import annotations

import uuid
from email.message import EmailMessage

import grpc
import psycopg
import pytest
from google.protobuf import struct_pb2

from app import transports
from conftest import ADMIN_DSN


def _integration(admin, kind, protocol, name=None, **extra):
    r = admin.post("/v1/integrations", json={"name": name or f"{kind}-{protocol}", "signal_kind": kind,
                                             "protocol": protocol, **extra})
    assert r.status_code == 201, r.text
    body = r.json()
    assert admin.post(f"/v1/integrations/{body['id']}/maturity",
                      json={"maturity": "test_only", "provider": "acme", "evidence": {}}).status_code == 200
    return body


@pytest.fixture(scope="module")
def grpc_port():
    server, port = transports.start_grpc(0)
    yield port
    server.stop(0)


def _submit(port, iid, secret, payload):
    with grpc.insecure_channel(f"127.0.0.1:{port}") as ch:
        call = ch.unary_unary(transports.GRPC_METHOD, request_serializer=struct_pb2.Struct.SerializeToString,
                              response_deserializer=struct_pb2.Struct.FromString)
        req = struct_pb2.Struct()
        req.update(payload)
        return call(req, metadata=[("x-aav-integration-id", iid), ("x-aav-webhook-secret", secret)], timeout=10)


def test_grpc_ingest(new_account, grpc_port):
    admin = new_account("grpc")
    integ = _integration(admin, "identity", "grpc")
    sig = {"external_id": "g-1", "category": "unusual_sign_in", "severity": "high",
           "observed_at": "2026-11-27T03:00:00Z", "user_ref": "bob@corp.example"}
    out = _submit(grpc_port, integ["id"], integ["webhook_secret"], sig)
    assert out["simulation"] is True and out["incident_id"]
    assert _submit(grpc_port, integ["id"], integ["webhook_secret"], sig)["duplicate"] is True
    with pytest.raises(grpc.RpcError) as e:
        _submit(grpc_port, integ["id"], "wrong", sig)
    assert e.value.code() == grpc.StatusCode.UNAUTHENTICATED
    with pytest.raises(grpc.RpcError) as e:
        _submit(grpc_port, integ["id"], integ["webhook_secret"], {**sig, "external_id": "g-2", "category": "nope"})
    assert e.value.code() == grpc.StatusCode.INVALID_ARGUMENT


@pytest.fixture(scope="module")
def source_db():
    """A scratch database with one table of 'firewall events' and two roles: the admin connection
    used to set the fixture up, and a dedicated least-privilege role (aav_poll_ro) that only has
    SELECT on fw_events -- a SQL pull integration is meant to be configured with a role like this
    one, never the database's own superuser, and app.sql_security.assert_safe_role (BANDIT-16)
    refuses to poll with a role that is not least-privilege. The tests below connect as
    aav_poll_ro, the same way a real integration would."""
    name = "aav_src_signals"
    # A real password for aav_poll_ro, set at CREATE ROLE time and carried on ro_info below -- a
    # server that enforces password authentication (CI's postgres:16 service) rejects a role that
    # was never given a password of its own regardless of what is supplied, and ADMIN_DSN's own
    # password (which ro_info would otherwise still carry, having been derived from it) only ever
    # authenticates the admin role, never this one. Under local trust auth this is simply unused.
    password = uuid.uuid4().hex
    with psycopg.connect(ADMIN_DSN, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {name}")
        c.execute(f"CREATE DATABASE {name}")
        c.execute("DROP ROLE IF EXISTS aav_poll_ro")
        c.execute("CREATE ROLE aav_poll_ro LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                  f"NOBYPASSRLS PASSWORD '{password}'")
    info = psycopg.conninfo.conninfo_to_dict(ADMIN_DSN)
    info["dbname"] = name
    with psycopg.connect(**info, autocommit=True) as c:
        c.execute("CREATE TABLE fw_events (id serial, kind text, sev text, at timestamptz, src text)")
        c.execute("INSERT INTO fw_events (kind, sev, at, src) VALUES ('port_scan','medium',now(),'10.0.0.5'),"
                  "('lateral_movement','high',now(),'10.0.0.9'),('bogus','high',now(),'x')")
        c.execute("GRANT CONNECT ON DATABASE %s TO aav_poll_ro" % name)
        c.execute("GRANT USAGE ON SCHEMA public TO aav_poll_ro")
        c.execute("GRANT SELECT ON fw_events TO aav_poll_ro")
    ro_info = dict(info, user="aav_poll_ro", password=password)
    yield ro_info
    with psycopg.connect(ADMIN_DSN, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        c.execute("DROP ROLE IF EXISTS aav_poll_ro")


def test_sql_pull_with_cursor(new_account, source_db):
    admin = new_account("sqlpull")
    endpoint = (f"postgresql://{source_db.get('user', 'postgres')}@/{source_db['dbname']}"
                f"?host={source_db.get('host', '/tmp/pg')}&port={source_db.get('port', 5432)}")
    query = ("SELECT lpad(id::text, 8, '0') AS external_id, kind AS category, sev AS severity, at AS observed_at, "
             "src AS device_ip FROM fw_events WHERE lpad(id::text, 8, '0') > %(cursor)s ORDER BY id")
    integ = _integration(admin, "firewall", "sql", endpoint=endpoint, config={"query": query})
    if source_db.get("password"):                  # CI's database uses password auth: store it as the encrypted secret
        assert admin.put(f"/v1/integrations/{integ['id']}/secret",
                         json={"value": source_db["password"]}).status_code == 204
    from app.routers import integrations
    r = transports.poll_integration(uuid.UUID(integ["id"]), uuid.UUID(admin.tenant_id), check_egress=False)
    assert r == {**r, "ok": True, "received": 3, "ingested": 2, "rejected": 1}, r
    again = transports.poll_integration(uuid.UUID(integ["id"]), uuid.UUID(admin.tenant_id), check_egress=False)
    assert again["received"] == 0                                    # cursor advanced
    row = [i for i in admin.get("/v1/integrations").json() if i["id"] == integ["id"]][0]
    assert row["last_health"]["ok"] is True
    bad = _integration(admin, "firewall", "sql", name="bad-sql", endpoint=endpoint,
                       config={"query": "DELETE FROM fw_events"})
    res = transports.poll_integration(uuid.UUID(bad["id"]), uuid.UUID(admin.tenant_id), check_egress=False)
    assert res["ok"] is False and "single SELECT" in res["reason"]
    assert integrations is not None


def test_sql_pull_handles_like_wildcards_and_rejects_unescaped_percent_signs(new_account, source_db):
    """End-to-end confirmation of the psycopg placeholder-semantics fix in app.sql_security: a LIKE
    wildcard is only usable through poll_sql at all if the operator doubles the percent sign
    ('A%%'), because psycopg's own placeholder regex (not just this module's validator) treats a
    lone '%' as the start of a placeholder attempt and raises at execute() time otherwise -- verified
    here against the real pinned psycopg and a real PostgreSQL connection, not a mock."""
    admin = new_account("sqlpull-percent")
    endpoint = (f"postgresql://{source_db.get('user', 'postgres')}@/{source_db['dbname']}"
                f"?host={source_db.get('host', '/tmp/pg')}&port={source_db.get('port', 5432)}")

    # Doubled '%%' -- the correctly-escaped form -- must poll normally.
    good_query = ("SELECT lpad(id::text, 8, '0') AS external_id, kind AS category, sev AS severity, "
                  "at AS observed_at, src AS device_ip FROM fw_events "
                  "WHERE kind LIKE 'port%%' AND lpad(id::text, 8, '0') > %(cursor)s ORDER BY id")
    good = _integration(admin, "firewall", "sql", name="good-like", endpoint=endpoint, config={"query": good_query})
    if source_db.get("password"):
        assert admin.put(f"/v1/integrations/{good['id']}/secret",
                         json={"value": source_db["password"]}).status_code == 204
    r = transports.poll_integration(uuid.UUID(good["id"]), uuid.UUID(admin.tenant_id), check_egress=False)
    assert r["ok"] is True and r["received"] == 1 and r["ingested"] == 1, r  # only the "port_scan" row matches

    # An undoubled, lone '%' -- an easy mistake for an operator to make -- must be rejected by
    # validate_read_only_query *before* the poll ever reaches psycopg/PostgreSQL, with a clear,
    # actionable reason, rather than reaching psycopg and failing there with a confusing
    # ProgrammingError ("incomplete placeholder...").
    bad_query = ("SELECT lpad(id::text, 8, '0') AS external_id, kind AS category, sev AS severity, "
                "at AS observed_at, src AS device_ip FROM fw_events "
                "WHERE kind LIKE 'port%' AND lpad(id::text, 8, '0') > %(cursor)s ORDER BY id")
    bad = _integration(admin, "firewall", "sql", name="bad-like", endpoint=endpoint, config={"query": bad_query})
    if source_db.get("password"):
        assert admin.put(f"/v1/integrations/{bad['id']}/secret",
                         json={"value": source_db["password"]}).status_code == 204
    res = transports.poll_integration(uuid.UUID(bad["id"]), uuid.UUID(admin.tenant_id), check_egress=False)
    assert res["ok"] is False and "unescaped '%'" in res["reason"], res


@pytest.fixture
def multi_schema_source_db():
    """A scratch database with the *same* table name ("events") in two schemas, and a role
    (aav_poll_scoped) that is only granted on the "tenant_a" schema -- but whose own default
    search_path lists both schemas, tenant_b first. This is deliberately adversarial: if
    config.allowed_schemas were not actually enforced on the connection (not just checked against
    the query text), an unqualified "FROM events" could silently resolve against tenant_b's row
    instead of the operator's intended tenant_a, or (if the role were ever broadly granted) leak
    data across tenants through nothing more than an unqualified table name."""
    name = "aav_src_multi_schema"
    # See source_db above: aav_poll_scoped needs its own real password, not ADMIN_DSN's, for a
    # password-authenticated server (CI) to accept a connection as it at all.
    password = uuid.uuid4().hex
    with psycopg.connect(ADMIN_DSN, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        c.execute(f"CREATE DATABASE {name}")
    info = psycopg.conninfo.conninfo_to_dict(ADMIN_DSN)
    info["dbname"] = name
    with psycopg.connect(**info, autocommit=True) as c:
        c.execute("CREATE SCHEMA tenant_a")
        c.execute("CREATE SCHEMA tenant_b")
        c.execute("CREATE TABLE tenant_a.events (id serial, external_id text, category text, "
                  "severity text, observed_at timestamptz)")
        c.execute("CREATE TABLE tenant_b.events (id serial, external_id text, category text, "
                  "severity text, observed_at timestamptz)")
        c.execute("INSERT INTO tenant_a.events (external_id, category, severity, observed_at) "
                  "VALUES ('a-0001', 'port_scan', 'high', now())")
        c.execute("INSERT INTO tenant_b.events (external_id, category, severity, observed_at) "
                  "VALUES ('b-0001', 'port_scan', 'high', now())")
        c.execute("DROP ROLE IF EXISTS aav_poll_scoped")
        c.execute("CREATE ROLE aav_poll_scoped LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                  f"NOREPLICATION NOBYPASSRLS PASSWORD '{password}'")
        c.execute(f"GRANT CONNECT ON DATABASE {name} TO aav_poll_scoped")
        c.execute("GRANT USAGE ON SCHEMA tenant_a, tenant_b TO aav_poll_scoped")
        c.execute("GRANT SELECT ON tenant_a.events, tenant_b.events TO aav_poll_scoped")
        c.execute("ALTER ROLE aav_poll_scoped SET search_path TO tenant_b, tenant_a")
    ro_info = dict(info, user="aav_poll_scoped", password=password)
    yield ro_info
    with psycopg.connect(ADMIN_DSN, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        c.execute("DROP ROLE IF EXISTS aav_poll_scoped")


def test_sql_pull_allowed_schemas_pins_unqualified_table_resolution(new_account, multi_schema_source_db):
    """End-to-end (through transports.poll_integration, not just app.sql_security directly):
    config.allowed_schemas=["tenant_a"] must make an unqualified "FROM events" resolve against
    tenant_a even though the connected role's own default search_path lists tenant_b first. Without
    app.sql_security.pin_search_path actually being wired into poll_sql, this poll would silently
    ingest tenant_b's row instead."""
    admin = new_account("sqlpull-scoped")
    db = multi_schema_source_db
    endpoint = f"postgresql://{db['user']}@/{db['dbname']}?host={db.get('host', '/tmp/pg')}&port={db.get('port', 5432)}"
    query = "SELECT external_id, category, severity, observed_at FROM events WHERE external_id > %(cursor)s ORDER BY external_id"
    integ = _integration(admin, "firewall", "sql", endpoint=endpoint,
                         config={"query": query, "allowed_schemas": ["tenant_a"]})
    if db.get("password"):              # CI's database uses password auth: store it as the encrypted secret
        assert admin.put(f"/v1/integrations/{integ['id']}/secret",
                         json={"value": db["password"]}).status_code == 204
    r = transports.poll_integration(uuid.UUID(integ["id"]), uuid.UUID(admin.tenant_id), check_egress=False)
    # Exactly tenant_a's one row, never tenant_b's -- if pinning had failed open and the unqualified
    # "FROM events" had instead resolved against the role's own default search_path (tenant_b
    # first), this would report received == 1 for the *wrong* tenant's row instead.
    assert r["ok"] is True and r["received"] == 1 and r["ingested"] == 1, r
    # The decisive second check: re-polling with the cursor now advanced past "a-0001" finds
    # nothing further. "b-0001" is lexically greater than "a-0001", so if the first poll had instead
    # (incorrectly) ingested tenant_b's row, or if pinning leaked and a second resolution attempt
    # reached tenant_b, this second poll would find it.
    again = transports.poll_integration(uuid.UUID(integ["id"]), uuid.UUID(admin.tenant_id), check_egress=False)
    assert again["received"] == 0, again


class FakeIMAP:
    """Stands in for imaplib.IMAP4_SSL: the poller's IMAP command sequence and flag handling."""

    def __init__(self, messages):
        self.messages, self.seen, self.log = messages, set(), []

    def login(self, user, pw):
        assert (user, pw) == ("phish@corp.example", "imap-pass")
        self.log.append("LOGIN")

    def select(self, box):
        self.log.append(f"SELECT {box}")

    def uid(self, cmd, *args):
        self.log.append(cmd)
        if cmd == "SEARCH":
            return "OK", [b" ".join(str(i).encode() for i in self.messages if i not in self.seen)]
        if cmd == "FETCH":
            return "OK", [(b"1 (BODY[] {n}", self.messages[int(args[0])]), b")"]
        if cmd == "STORE":
            self.seen.add(int(args[0]))
            return "OK", []

    def logout(self):
        self.log.append("LOGOUT")


def _mail(mid, body):
    m = EmailMessage()
    m["Message-ID"], m["From"], m["Subject"] = mid, "Bob <bob@corp.example>", "Fwd: invoice"
    m["Date"] = "Fri, 27 Nov 2026 03:00:00 +0000"
    m.set_content(body)
    return m.as_bytes()


def test_imap_phishing_mailbox(new_account, baseline_bundle, monkeypatch):
    admin = new_account("imap")
    integ = _integration(admin, "email", "imap", endpoint="imaps://mail.corp.example:993",
                         config={"username": "phish@corp.example"})
    admin.put(f"/v1/integrations/{integ['id']}/secret", json={"value": "imap-pass"})
    import sys
    from aav_detection import Engine
    eng = Engine({"hash_signatures": [], "byte_signatures": [], "behaviour_rules": [],
                  "reputation": {"malicious_domains": ["evil-invoice.example"]}}, "imap-test")
    monkeypatch.setattr(sys.modules["app.detections"], "current_engine", lambda: eng)
    bad_url = "http://evil-invoice.example/pay"
    box = FakeIMAP({1: _mail("<m1@corp>", f"please check {bad_url} now"), 2: _mail("<m2@corp>", "hello, see https://ok.example/")})
    r = transports.poll_integration(uuid.UUID(integ["id"]), uuid.UUID(admin.tenant_id), check_egress=False,
                                    imap_factory=lambda: box)
    assert r["ok"] and r["ingested"] == 2, r
    assert box.seen == {1, 2} and box.log[0] == "LOGIN" and box.log[-1] == "LOGOUT"
    again = transports.poll_integration(uuid.UUID(integ["id"]), uuid.UUID(admin.tenant_id), check_egress=False,
                                        imap_factory=lambda: box)
    assert again["received"] == 0
