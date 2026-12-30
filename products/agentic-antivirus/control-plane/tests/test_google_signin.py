"""Sign in with Google: ID tokens are verified against the issuer's keys; first sign-in creates a verified account."""
import dataclasses
import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.routers import auth

ISS, AUD = "https://accounts.google.com", "test-client.apps.googleusercontent.com"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeJWKS:
    def get_signing_key_from_jwt(self, token):
        return type("K", (), {"key": KEY.public_key()})()


@pytest.fixture
def google(monkeypatch):
    monkeypatch.setattr(auth, "settings", dataclasses.replace(
        auth.settings, oidc_issuer=ISS, oidc_client_id=AUD, oidc_jwks_url="https://example.test/certs"))
    monkeypatch.setattr(auth, "_jwks", lambda url: FakeJWKS())


def token(email, verified=True, aud=AUD, sub=None, name="Test Person", nonce=None):
    now = int(time.time())
    claims = {"iss": ISS, "aud": aud, "sub": sub or uuid.uuid4().hex, "email": email,
              "email_verified": verified, "name": name, "iat": now, "exp": now + 600}
    if nonce is not None:
        claims["nonce"] = nonce
    return jwt.encode(claims, KEY, algorithm="RS256")


def issue_nonce(client):
    response = client.get("/v1/auth/oidc/nonce")
    assert response.status_code == 200, response.text
    return response.json()["nonce"]


def test_providers_hidden_until_configured(client):
    assert client.get("/v1/auth/providers").json()["google"] is None


def test_providers_lists_google_client_id(client, google):
    assert client.get("/v1/auth/providers").json()["google"] == {"client_id": AUD}


def test_first_google_signin_creates_verified_account(client, google):
    email = f"g-{uuid.uuid4().hex[:8]}@gmail.com"
    nonce = issue_nonce(client)
    r = client.post("/v1/auth/oidc", json={"id_token": token(email, nonce=nonce), "nonce": nonce})
    assert r.status_code == 200, r.text
    assert r.json()["created"] is True
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    me = client.get("/v1/auth/me", headers=h).json()
    assert me["email"] == email and me["email_verified"] is True and len(me["tenants"]) == 1
    h["X-Tenant-Id"] = me["tenants"][0]["tenant_id"]
    assert client.get("/v1/devices", headers=h).status_code == 200
    # Second sign-in reuses the account
    again_nonce = issue_nonce(client)
    again = client.post("/v1/auth/oidc",
                        json={"id_token": token(email, nonce=again_nonce), "nonce": again_nonce}).json()
    assert again["created"] is False


def test_google_signin_confirms_existing_password_account(client, google, admin_sql):
    email = f"pw-{uuid.uuid4().hex[:8]}@gmail.com"
    client.post("/v1/auth/register", json={"email": email, "password": "a sufficiently long pw", "organisation": "O"})
    nonce = issue_nonce(client)
    r = client.post("/v1/auth/oidc", json={"id_token": token(email.upper(), nonce=nonce), "nonce": nonce})
    assert r.status_code == 200 and r.json()["created"] is False
    assert admin_sql("SELECT email_verified FROM aav.users WHERE email = %s", email)[0]["email_verified"] is True


def test_oidc_redirect_callback_establishes_session(client, google):
    """ux_mode=redirect: Google POSTs the ID token as `credential` with a matching g_csrf_token
    (form field and cookie). The handoff page carries a working bearer token, no token in any URL."""
    import re
    email = f"gr-{uuid.uuid4().hex[:8]}@gmail.com"
    nonce = issue_nonce(client)
    r = client.post("/v1/auth/oidc/callback",
                    data={"credential": token(email, nonce=nonce), "g_csrf_token": "csrf-abc"},
                    headers={"Cookie": f"g_csrf_token=csrf-abc; aav_oidc_nonce={nonce}"})
    assert r.status_code == 200, r.text
    assert "text/html" in r.headers["content-type"]
    assert "Content-Security-Policy" in r.headers and "no-store" in r.headers.get("cache-control", "")
    m = re.search(r'var t = "([^"]+)"', r.text)
    assert m, r.text
    me = client.get("/v1/auth/me", headers={"Authorization": f"Bearer {m.group(1)}"}).json()
    assert me["email"] == email and me["email_verified"] is True


def test_oidc_handoff_keeps_api_and_return_urls_inside_aav_mount(client, google, monkeypatch):
    """AAV is mounted at /apps/agentic-antivirus beside BAM on the same origin.
    The handoff must not fetch /api/... or redirect to /, which are BAM/root routes
    and could receive the freshly-issued AAV bearer token.
    """
    app_base = "https://api.softwareequality.com/apps/agentic-antivirus"
    monkeypatch.setattr(auth, "settings", dataclasses.replace(auth.settings, public_base_url=app_base))
    email = f"mount-{uuid.uuid4().hex[:8]}@gmail.com"
    nonce = issue_nonce(client)
    response = client.post(
        "/v1/auth/oidc/callback",
        data={"credential": token(email, nonce=nonce), "g_csrf_token": "csrf-mount"},
        headers={"Cookie": f"g_csrf_token=csrf-mount; aav_oidc_nonce={nonce}"},
    )
    assert response.status_code == 200, response.text
    assert f'var appBase = "{app_base}";' in response.text
    assert 'fetch(appBase + "/api/v1/auth/me"' in response.text
    assert 'location.replace(appBase + "/")' in response.text
    assert 'fetch("/api/v1/auth/me"' not in response.text
    assert 'location.replace("/")' not in response.text


def test_oidc_redirect_callback_fails_closed_when_public_base_url_is_invalid(client, google, monkeypatch):
    """An invalid AAV mount must fail before exchanging the Google credential or creating a session."""
    monkeypatch.setattr(auth, "settings", dataclasses.replace(auth.settings, public_base_url=""))
    response = client.post(
        "/v1/auth/oidc/callback",
        data={"credential": token("invalid-base@gmail.com", nonce="nonce-invalid-base"),
              "g_csrf_token": "csrf-invalid-base"},
        headers={"Cookie": "g_csrf_token=csrf-invalid-base; aav_oidc_nonce=nonce-invalid-base"},
    )
    assert response.status_code == 500
    assert "AAV public base URL is invalid" in response.text



def test_oidc_nonce_endpoint_sets_short_lived_http_only_cookie(client):
    response = client.get("/v1/auth/oidc/nonce")
    assert response.status_code == 200
    assert len(response.json()["nonce"]) >= 32
    cookie = response.headers["set-cookie"].lower()
    assert "aav_oidc_nonce=" in cookie
    assert "httponly" in cookie and "secure" in cookie and "samesite=none" in cookie
    assert "max-age=300" in cookie
    assert "path=/apps/agentic-antivirus/api/v1/auth/oidc/callback" in cookie


def test_oidc_nonce_cookie_path_tracks_dedicated_origin(client, monkeypatch):
    monkeypatch.setattr(auth, "settings", dataclasses.replace(
        auth.settings, public_base_url="https://aav.softwareequality.com"))
    response = client.get("/v1/auth/oidc/nonce")
    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert "path=/api/v1/auth/oidc/callback" in cookie
    assert "domain=" not in cookie
    assert "httponly" in cookie and "secure" in cookie and "samesite=none" in cookie


def test_oidc_redirect_callback_rejects_missing_nonce_cookie(client, google):
    response = client.post(
        "/v1/auth/oidc/callback",
        data={"credential": token("missing-nonce@gmail.com", nonce="some-nonce"),
              "g_csrf_token": "csrf-missing-nonce"},
        headers={"Cookie": "g_csrf_token=csrf-missing-nonce"},
    )
    assert response.status_code == 400
    assert "nonce cookie" in response.text


def test_oidc_redirect_callback_rejects_nonce_mismatch(client, google):
    nonce = issue_nonce(client)
    response = client.post(
        "/v1/auth/oidc/callback",
        data={"credential": token("nonce-mismatch@gmail.com", nonce="wrong-nonce"),
              "g_csrf_token": "csrf-nonce-mismatch"},
        headers={"Cookie": f"g_csrf_token=csrf-nonce-mismatch; aav_oidc_nonce={nonce}"},
    )
    assert response.status_code == 401
    assert "invalid OIDC nonce" in response.text


def test_oidc_redirect_callback_rejects_non_ascii_nonce_claim(client, google):
    nonce = issue_nonce(client)
    response = client.post(
        "/v1/auth/oidc/callback",
        data={"credential": token("non-ascii-nonce@gmail.com", nonce="💥"),
              "g_csrf_token": "csrf-non-ascii"},
        headers={"Cookie": f"g_csrf_token=csrf-non-ascii; aav_oidc_nonce={nonce}"},
    )
    assert response.status_code == 401
    assert "invalid OIDC nonce" in response.text


def test_oidc_redirect_callback_nonce_is_one_time_and_replay_is_rejected(client, google):
    nonce = issue_nonce(client)
    credential = token(f"nonce-replay-{uuid.uuid4().hex[:8]}@gmail.com", nonce=nonce)
    cookies = f"g_csrf_token=csrf-nonce-replay; aav_oidc_nonce={nonce}"
    first = client.post(
        "/v1/auth/oidc/callback",
        data={"credential": credential, "g_csrf_token": "csrf-nonce-replay"},
        headers={"Cookie": cookies},
    )
    assert first.status_code == 200, first.text
    second = client.post(
        "/v1/auth/oidc/callback",
        data={"credential": credential, "g_csrf_token": "csrf-nonce-replay"},
        headers={"Cookie": cookies},
    )
    assert second.status_code == 401
    assert "replayed OIDC nonce" in second.text

def test_oidc_redirect_callback_rejects_csrf_mismatch(client, google):
    r = client.post("/v1/auth/oidc/callback",
                    data={"credential": token("c@gmail.com"), "g_csrf_token": "one"},
                    headers={"Cookie": "g_csrf_token=two"})
    assert r.status_code == 400


def test_oidc_redirect_callback_requires_csrf_cookie(client, google):
    r = client.post("/v1/auth/oidc/callback", data={"credential": token("c2@gmail.com"), "g_csrf_token": "one"})
    assert r.status_code == 400


def test_unverified_google_email_is_refused_and_nonce_is_still_consumed(client, google):
    nonce = issue_nonce(client)
    credential = token("u@example.com", verified=False, nonce=nonce)
    r = client.post("/v1/auth/oidc", json={"id_token": credential, "nonce": nonce})
    assert r.status_code == 403
    replay = client.post("/v1/auth/oidc", json={"id_token": credential, "nonce": nonce})
    assert replay.status_code == 401
    assert "replayed OIDC nonce" in replay.text


def test_token_for_another_app_is_refused(client, google):
    nonce = issue_nonce(client)
    r = client.post("/v1/auth/oidc",
                    json={"id_token": token("x@gmail.com", aud="someone-else", nonce=nonce), "nonce": nonce})
    assert r.status_code == 401
