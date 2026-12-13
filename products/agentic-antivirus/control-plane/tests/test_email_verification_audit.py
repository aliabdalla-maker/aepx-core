"""Audit record for the Dec 2026 "new-account email verification is broken" investigation.

Historical reference commit (~76h before the audit, 2026-12-09 16:51 UTC):
    bb026796b4567a36fe61ebb6d4530da552f2980c
Baseline compared against (origin/master at the time of the audit):
    b77ec03c412e9dfb56f64522df96651f93f3bd02  (merge of PR #480; PRs #476, #478, #479 also already merged)

Everything that touched registration/verification between those two commits was inspected commit by
commit: `745174c`/`ebd835a`/`74379d1` (reject an unreachable AAV_PUBLIC_BASE_URL before queuing a mail
link) and `3585f3f`/`53a06fe`/`e07585a`/`18060c7`/`74260ab` (per-IP/per-account rate limiting and a
password-strength check beyond length). None of them touch token generation/storage (`crypto.py`),
mail delivery (`mailer.py`), the `aav.users`/`aav.auth_tokens`/`aav.outbound_mail` schema (no migration
changed in this range), or the registration/verification frontend pages -- all of those are byte-for-byte
identical to the historical baseline.

Running the existing suite (`test_auth_tenancy.py::test_register_verify_login_logout` and all of
`test_mailer.py`, including `test_verification_mail_is_sent_and_link_verifies`, which exercises register
-> queue -> fake-SMTP delivery -> verify -> login end to end) against a real PostgreSQL database finds
the full pipeline intact on current master: no regression was reproduced. This file does not change any
production behaviour; it only closes three gaps the brief explicitly asked to cover that the existing
suite left implicit -- an invalid token, an expired token, and a reused token presented specifically to
/v1/auth/verify-email (the equivalent reuse/expiry guard was previously only exercised for
password-reset tokens in test_auth_tenancy.py::test_password_reset_revokes_sessions) -- so a future
regression in `_consume`'s expiry/single-use guard for this exact endpoint fails a test by name instead
of only showing up as a live symptom.

If a real registration is nonetheless failing to deliver mail in production, the one thing this audit
cannot check from here is the deployed AAV_SMTP_HOST / AAV_MAIL_FROM / AAV_SMTP_PASSWORD(_FILE)
configuration: `mailer.configured()` returning False (nothing set) is the one way this exact code
queues a verification row and never sends it, and that is runtime configuration, not something this
repository can observe or that this change touches.
"""
import uuid


def _register(client, email: str):
    r = client.post("/v1/auth/register", json={"email": email, "password": "a sufficiently long pw",
                                               "organisation": "Verify Audit"})
    assert r.status_code == 201, r.text
    return r.json()


def test_verify_email_rejects_garbage_token(client):
    email = f"va-invalid-{uuid.uuid4().hex[:8]}@example.com"
    _register(client, email)
    r = client.post("/v1/auth/verify-email", json={"token": "not-a-real-token"})
    assert r.status_code == 400
    assert "invalid or expired" in r.json()["detail"]


def test_verify_email_rejects_expired_token(client, admin_sql):
    from app import crypto
    from conftest import _last_token
    email = f"va-expired-{uuid.uuid4().hex[:8]}@example.com"
    _register(client, email)
    token = _last_token(admin_sql, email, "verify-email")
    admin_sql("UPDATE aav.auth_tokens SET expires_at = now() - interval '1 second' WHERE token_hash = %s",
              crypto.token_hash(token))
    r = client.post("/v1/auth/verify-email", json={"token": token})
    assert r.status_code == 400


def test_verify_email_token_is_single_use(client, admin_sql):
    from conftest import _last_token
    email = f"va-reuse-{uuid.uuid4().hex[:8]}@example.com"
    _register(client, email)
    token = _last_token(admin_sql, email, "verify-email")
    assert client.post("/v1/auth/verify-email", json={"token": token}).status_code == 200
    r = client.post("/v1/auth/verify-email", json={"token": token})
    assert r.status_code == 400  # already consumed: same guard protects every token kind


def test_unverified_account_cannot_reach_protected_routes(client, admin_sql):
    """Acceptance-criterion #12: unverified accounts cannot bypass verification. /v1/devices was picked
    as the representative protected route -- it is the same one test_register_verify_login_logout already
    checks, confirmed here explicitly as part of this audit rather than only incidentally."""
    email = f"va-gate-{uuid.uuid4().hex[:8]}@example.com"
    body = _register(client, email)
    tok = client.post("/v1/auth/login", json={"email": email,
                                              "password": "a sufficiently long pw"}).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}", "X-Tenant-Id": body["tenant_id"]}
    assert client.get("/v1/devices", headers=h).status_code == 403
