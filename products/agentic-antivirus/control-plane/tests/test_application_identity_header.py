"""The `X-Application-Identity` response header (app/identity.py, set by the `trace_and_licence`
middleware's `_tag_response` helper in app/main.py) is the server-side half of the AAV/BAM
application-identity gate. The frontend's `api()` function (web/lib/api.ts) checks this header on
*every* response, not just `/health` -- closing the gap where `/health` is correctly routed to AAV
but a different endpoint is not (a partial, endpoint-specific misroute, cache poisoning, or a future
regression in the shared proxy or Compose network). These tests prove the header actually appears on
every kind of response this service can produce, not only the happy path, since a missing header on
even one response shape would silently reopen exactly that gap for whichever request hits it.
"""
from app.identity import APPLICATION_IDENTITY, IDENTITY_HEADER


def test_identity_header_present_on_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.headers.get(IDENTITY_HEADER) == APPLICATION_IDENTITY
    # /health's own JSON body must keep asserting the same constant, not a separately-maintained literal.
    assert r.json()["service"] == APPLICATION_IDENTITY


def test_identity_header_present_on_ready(client):
    r = client.get("/ready")
    assert r.headers.get(IDENTITY_HEADER) == APPLICATION_IDENTITY


def test_identity_header_present_on_unauthenticated_401(client):
    """No bearer token at all: deps.py raises HTTPException(401, ...). This is the single most
    important case for the frontend's identity gate to be able to rely on -- an auth failure must
    still prove it came from AAV's own backend, not an ambiguous or neighbour-app 401."""
    r = client.get("/v1/auth/me")
    assert r.status_code == 401
    assert r.headers.get(IDENTITY_HEADER) == APPLICATION_IDENTITY


def test_identity_header_present_on_invalid_session_401(client):
    r = client.get("/v1/auth/me", headers={"Authorization": "Bearer not-a-real-token", "X-Tenant-Id": "x"})
    assert r.status_code == 401
    assert r.headers.get(IDENTITY_HEADER) == APPLICATION_IDENTITY


def test_identity_header_present_on_404(client):
    r = client.get("/this-route-does-not-exist")
    assert r.status_code == 404
    assert r.headers.get(IDENTITY_HEADER) == APPLICATION_IDENTITY


def test_identity_header_present_on_422_validation_error(client):
    # Missing required fields on register -> FastAPI's own 422, not a hand-written HTTPException.
    r = client.post("/v1/auth/register", json={})
    assert r.status_code == 422
    assert r.headers.get(IDENTITY_HEADER) == APPLICATION_IDENTITY


def test_identity_header_present_on_authenticated_success(new_account):
    acc = new_account("identityhdr")
    r = acc.get("/v1/auth/me")
    assert r.status_code == 200
    assert r.headers.get(IDENTITY_HEADER) == APPLICATION_IDENTITY


def test_identity_header_present_on_forbidden_tenant_mismatch(new_account):
    """A request for a tenant the caller doesn't belong to (deps.py's tenant_principal rejects it as
    404, "indistinguishable from a non-existent tenant") still has to carry the header, not just the
    success path -- this is exactly the kind of authenticated-but-rejected response the frontend's
    identity gate must be able to trust is really from AAV."""
    acc = new_account("identityhdr403")
    bogus_tenant = "00000000-0000-0000-0000-000000000000"
    r = acc.client.get("/v1/incidents", headers={"Authorization": f"Bearer {acc.token}", "X-Tenant-Id": bogus_tenant})
    assert r.status_code == 404
    assert r.headers.get(IDENTITY_HEADER) == APPLICATION_IDENTITY


def test_identity_header_cannot_be_spoofed_by_a_client_supplied_header(client):
    """The header is asserted by the server about itself; it must never be an echo of whatever the
    client sent. A request that tries to pre-supply a *different* value for the same header name
    must still get back AAV's own value, not the attacker/client-supplied one."""
    r = client.get("/health", headers={IDENTITY_HEADER: "business-ai-manager-control-plane"})
    assert r.headers.get(IDENTITY_HEADER) == APPLICATION_IDENTITY


def test_identity_constant_is_not_duplicated_as_a_bare_string_literal():
    """Guards against a future edit reintroducing a second, independently-maintained copy of the
    identity string instead of importing the one canonical constant (app/identity.py) -- which is
    exactly how the pre-existing /health literal and the OTel service.name default used to drift
    from each other before this PR unified them."""
    import re
    from pathlib import Path

    app_dir = Path(__file__).resolve().parents[1] / "app"
    offenders = []
    for path in app_dir.rglob("*.py"):
        if path.name == "identity.py":
            continue
        src = path.read_text()
        if re.search(r'["\']agentic-antivirus-control-plane["\']', src):
            offenders.append(str(path.relative_to(app_dir)))
    assert not offenders, (
        f"found the application-identity string hardcoded outside app/identity.py in: {offenders} -- "
        "import APPLICATION_IDENTITY from app.identity instead of re-declaring the literal.")
