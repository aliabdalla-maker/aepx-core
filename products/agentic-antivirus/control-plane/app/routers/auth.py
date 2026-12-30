"""Account management (FN-01, UI-09, BE-07, KPI-05 failed logins, D-12 both account models)."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from uuid import UUID

import httpx
import jwt
from fastapi import APIRouter, Cookie, Depends, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, EmailStr, Field

from app import audit, crypto, db, mailer
from app.config import public_base_url_problem, settings
from app.identity import APPLICATION_IDENTITY
from app.deps import Principal, current_user, need

router = APIRouter(prefix="/v1/auth", tags=["auth"])

MAX_FAILED = 5
LOCK_MINUTES = 15

# --- Guardrail additions: per-IP/per-account rate limiting + a password-strength check beyond length.
# The rate limiter is an in-process sliding window: adequate for AAV's single backend instance; if this
# ever runs behind multiple replicas it needs a shared store (e.g. the existing Postgres) instead.
_rate_buckets: dict[str, deque] = defaultdict(deque)

_COMMON_PASSWORDS = {
    "password123", "password1234", "letmeinletmein", "qwertyuiop12", "123456789012",
    "iloveyouiloveyou", "administrator1", "changeme12345", "welcometotheteam",
}


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _rate_limit(key: str, max_hits: int, window_s: int) -> None:
    now = time.monotonic()
    bucket = _rate_buckets[key]
    while bucket and now - bucket[0] > window_s:
        bucket.popleft()
    if len(bucket) >= max_hits:
        raise HTTPException(429, "too many requests, try again later")
    bucket.append(now)


def _password_strength_problem(password: str, email: str) -> str:
    """Why `password` is too weak to accept, or "" when it is sound. Length is already enforced by the
    Pydantic field (12-256 chars); this adds the checks length alone misses."""
    local = email.split("@", 1)[0].lower()
    lowered = password.lower()
    if lowered in _COMMON_PASSWORDS or lowered.replace(" ", "") in _COMMON_PASSWORDS:
        return "is one of the most common leaked passwords"
    if local and len(local) >= 4 and local in lowered:
        return "must not contain your email address"
    if password.isdigit():
        return "must not be all digits"
    classes = sum([any(c.islower() for c in password), any(c.isupper() for c in password),
                   any(c.isdigit() for c in password), any(not c.isalnum() for c in password)])
    if classes < 2:
        return "must mix at least two of: lowercase, uppercase, digits, symbols"
    if len(set(password)) < 5:
        return "has too few distinct characters"
    return ""


class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=256)
    display_name: str = Field(default="", max_length=200)
    organisation: str = Field(min_length=1, max_length=200)
    locale: str = Field(default="en", max_length=20)
    parent_msp_tenant_id: UUID | None = None


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class TokenIn(BaseModel):
    token: str


class ResetIn(BaseModel):
    token: str
    new_password: str = Field(min_length=12, max_length=256)


class EmailIn(BaseModel):
    email: EmailStr


class ProfilePatch(BaseModel):
    display_name: str | None = Field(default=None, max_length=200)
    locale: str | None = Field(default=None, max_length=20)


class InviteIn(BaseModel):
    email: EmailStr
    role: str


class AcceptInviteIn(BaseModel):
    token: str
    password: str = Field(min_length=12, max_length=256)
    display_name: str = Field(default="", max_length=200)


class OidcIn(BaseModel):
    id_token: str
    nonce: str = Field(min_length=16, max_length=512)
    # Used only when this sign-in creates the account (open registration); defaults to the person's name.
    organisation: str = Field(default="", max_length=200)
    locale: str = Field(default="en", max_length=20)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _issue_token(cur, user_id, kind: str, hours: int) -> str:
    token = crypto.new_token()
    cur.execute("INSERT INTO aav.auth_tokens (user_id, kind, token_hash, expires_at) VALUES (%s, %s, %s, %s)",
                (user_id, kind, crypto.token_hash(token), _now() + timedelta(hours=hours)))
    return token


def _queue_mail(cur, to: str, template: str, token: str) -> None:
    problem = public_base_url_problem(settings.public_base_url)
    if problem:
        raise HTTPException(500, f"cannot send a usable {template} link: AAV_PUBLIC_BASE_URL {problem}")
    cur.execute("INSERT INTO aav.outbound_mail (to_email, template, payload) VALUES (%s, %s, %s)",
                (to, template, json.dumps({"link": f"{settings.public_base_url}/{template}?token={token}"})))


def _consume(cur, token: str, kind: str):
    cur.execute("UPDATE aav.auth_tokens SET used_at = now() WHERE token_hash = %s AND kind = %s AND used_at IS NULL "
                "AND expires_at > now() RETURNING user_id", (crypto.token_hash(token), kind))
    row = cur.fetchone()
    if not row:
        raise HTTPException(400, "invalid or expired token")
    return row["user_id"]


def _new_session(cur, user_id) -> dict:
    token = crypto.new_token()
    expires = _now() + timedelta(hours=settings.session_hours)
    cur.execute("INSERT INTO aav.sessions (user_id, token_hash, expires_at) VALUES (%s, %s, %s)",
                (user_id, crypto.token_hash(token), expires))
    return {"access_token": token, "token_type": "bearer", "expires_at": expires.isoformat()}


@router.post("/register", status_code=201)
def register(body: RegisterIn, request: Request):
    if not settings.allow_open_registration:
        raise HTTPException(403, "registration is by invitation only")
    _rate_limit(f"register:ip:{_client_ip(request)}", settings.rate_limit_max_per_ip, settings.rate_limit_window_s)
    problem = _password_strength_problem(body.password, body.email.lower())
    if problem:
        raise HTTPException(422, f"password {problem}")
    with db.global_tx() as cur:
        cur.execute("SELECT 1 FROM aav.users WHERE email = %s", (body.email.lower(),))
        if cur.fetchone():
            raise HTTPException(409, "account exists")
        cur.execute("INSERT INTO aav.users (email, password_hash, display_name, locale) VALUES (%s, %s, %s, %s) "
                    "RETURNING id", (body.email.lower(), crypto.hash_password(body.password), body.display_name,
                                     body.locale))
        uid = cur.fetchone()["id"]
        if body.parent_msp_tenant_id:
            raise HTTPException(400, "MSP child tenants are created by the MSP via /v1/tenants")
        cur.execute("SELECT aav.bootstrap_tenant(%s, %s, NULL) AS tid", (body.organisation, uid))
        tid = cur.fetchone()["tid"]
        _queue_mail(cur, body.email.lower(), "verify-email", _issue_token(cur, uid, "email_verify", 48))
        audit.record(cur, tenant_id=None, actor=f"user:{uid}", action="account.register", target=str(uid))
    with db.tenant_tx(tid) as cur:
        audit.record(cur, tenant_id=tid, actor=f"user:{uid}", action="tenant.create", target=str(tid))
    return {"user_id": str(uid), "tenant_id": str(tid),
            "email_verification": "queued" if mailer.configured() else "delivery_not_configured"}


@router.post("/verify-email")
def verify_email(body: TokenIn):
    with db.global_tx() as cur:
        uid = _consume(cur, body.token, "email_verify")
        cur.execute("UPDATE aav.users SET email_verified = true WHERE id = %s", (uid,))
        audit.record(cur, tenant_id=None, actor=f"user:{uid}", action="account.email_verified", target=str(uid))
    return {"verified": True}


@router.post("/resend-verification")
def resend_verification(body: EmailIn, request: Request):
    _rate_limit(f"resend-verification:ip:{_client_ip(request)}", settings.rate_limit_max_per_ip, settings.rate_limit_window_s)
    with db.global_tx() as cur:
        cur.execute("SELECT id FROM aav.users WHERE email = %s AND NOT email_verified AND deleted_at IS NULL",
                    (body.email.lower(),))
        row = cur.fetchone()
        if row:
            # One verification email per address every 5 minutes, so this public endpoint cannot be used to
            # flood an inbox or use up the daily sending allowance.
            cur.execute("SELECT 1 FROM aav.outbound_mail WHERE to_email = %s AND template = 'verify-email' "
                        "AND created_at > now() - interval '5 minutes'", (body.email.lower(),))
            if not cur.fetchone():
                _queue_mail(cur, body.email.lower(), "verify-email", _issue_token(cur, row["id"], "email_verify", 48))
    return {"status": "queued_if_account_exists"}


@router.post("/login")
def login(body: LoginIn, request: Request):
    _rate_limit(f"login:ip:{_client_ip(request)}", settings.rate_limit_max_per_ip, settings.rate_limit_window_s)
    _rate_limit(f"login:acct:{body.email.lower()}", settings.rate_limit_max_per_key, settings.rate_limit_window_s)
    with db.global_tx() as cur:
        cur.execute("SELECT id, password_hash, failed_logins, locked_until FROM aav.users "
                    "WHERE email = %s AND deleted_at IS NULL FOR UPDATE", (body.email.lower(),))
        u = cur.fetchone()
        if u and u["locked_until"] and u["locked_until"] > _now():
            audit.record(cur, tenant_id=None, actor="anonymous", action="auth.login_locked", target=str(u["id"]))
            cur.connection.commit()
            raise HTTPException(423, "account temporarily locked")
        if not u or not crypto.verify_password(u["password_hash"], body.password):
            if u:
                failed = u["failed_logins"] + 1
                locked = _now() + timedelta(minutes=LOCK_MINUTES) if failed >= MAX_FAILED else None
                cur.execute("UPDATE aav.users SET failed_logins = %s, locked_until = %s WHERE id = %s",
                            (0 if locked else failed, locked, u["id"]))
            audit.record(cur, tenant_id=None, actor="anonymous", action="auth.login_failed",
                         target=body.email.lower())
            cur.connection.commit()  # keep the failure count and audit entry when returning 401
            raise HTTPException(401, "invalid credentials")
        cur.execute("UPDATE aav.users SET failed_logins = 0, locked_until = NULL WHERE id = %s", (u["id"],))
        sess = _new_session(cur, u["id"])
        audit.record(cur, tenant_id=None, actor=f"user:{u['id']}", action="auth.login", target=str(u["id"]))
    return sess


_JWKS: dict[str, jwt.PyJWKClient] = {}


def _jwks(url: str) -> jwt.PyJWKClient:
    # One client per URL so Google's signing keys are cached between sign-ins instead of fetched every time.
    if url not in _JWKS:
        _JWKS[url] = jwt.PyJWKClient(url, cache_keys=True, lifespan=3600)
    return _JWKS[url]


def _oidc_exchange(id_token: str, organisation: str, locale: str, expected_nonce: str | None = None) -> dict:
    """Verify a Google/OIDC ID token and return a new session. Shared by the JSON endpoint and the
    redirect (login_uri) callback so both verify identically. Raises HTTPException on any failure."""
    if not (settings.oidc_issuer and settings.oidc_client_id and settings.oidc_jwks_url):
        raise HTTPException(503, "OIDC not configured")
    try:
        key = _jwks(settings.oidc_jwks_url).get_signing_key_from_jwt(id_token).key
        claims = jwt.decode(id_token, key, algorithms=["RS256", "ES256"], audience=settings.oidc_client_id,
                            issuer=settings.oidc_issuer)
    except (jwt.PyJWTError, httpx.HTTPError) as exc:
        raise HTTPException(401, f"invalid id token: {type(exc).__name__}")
    if expected_nonce is not None:
        token_nonce = claims.get("nonce")
        if (not isinstance(token_nonce, str) or not token_nonce.isascii()
                or not expected_nonce.isascii() or not hmac.compare_digest(token_nonce, expected_nonce)):
            raise HTTPException(401, "invalid OIDC nonce")
        # Consume in its own committed transaction. A later account-policy denial or session
        # creation failure must not roll the nonce back and make the signed ID token replayable.
        nonce_hash = hashlib.sha256(expected_nonce.encode("utf-8")).hexdigest()
        with db.global_tx() as nonce_cur:
            nonce_cur.execute(
                "UPDATE aav.oidc_nonces SET consumed_at = now() "
                "WHERE nonce_hash = %s AND consumed_at IS NULL AND expires_at > now() "
                "RETURNING nonce_hash",
                (nonce_hash,),
            )
            if not nonce_cur.fetchone():
                raise HTTPException(401, "expired or replayed OIDC nonce")
    if not claims.get("email") or claims.get("email_verified") is not True:
        raise HTTPException(403, "verified email required")
    email = claims["email"].lower()
    with db.global_tx() as cur:
        cur.execute("SELECT id FROM aav.users WHERE (oidc_subject = %s OR email = %s) AND deleted_at IS NULL",
                    (f"{claims['iss']}|{claims['sub']}", email))
        row = cur.fetchone()
        subject = f"{claims['iss']}|{claims['sub']}"
        created_tid = None
        if not row:
            if not settings.allow_open_registration:
                raise HTTPException(404, "no account for this identity; register or accept an invitation first")
            # First sign-in with Google creates the account. The provider has already verified the address.
            name = str(claims.get("name") or "")[:200]
            cur.execute("INSERT INTO aav.users (email, password_hash, display_name, locale, oidc_subject, email_verified) "
                        "VALUES (%s, NULL, %s, %s, %s, true) RETURNING id", (email, name, locale, subject))
            row = cur.fetchone()
            org = organisation.strip() or (f"{name}'s organisation" if name else email.split("@", 1)[1])
            cur.execute("SELECT aav.bootstrap_tenant(%s, %s, NULL) AS tid", (org[:200], row["id"]))
            created_tid = cur.fetchone()["tid"]
            audit.record(cur, tenant_id=None, actor=f"user:{row['id']}", action="account.register_oidc", target=str(row["id"]))
        else:
            cur.execute("UPDATE aav.users SET oidc_subject = %s, email_verified = true WHERE id = %s", (subject, row["id"]))
        sess = _new_session(cur, row["id"])
        audit.record(cur, tenant_id=None, actor=f"user:{row['id']}", action="auth.login_oidc", target=str(row["id"]))
    if created_tid:
        with db.tenant_tx(created_tid) as cur:
            audit.record(cur, tenant_id=created_tid, actor=f"user:{row['id']}", action="tenant.create", target=str(created_tid))
    return {**sess, "created": bool(created_tid)}


@router.get("/oidc/nonce")
def oidc_nonce(request: Request):
    """Issue a short-lived, one-use nonce for Google Identity Services."""
    _rate_limit(f"oidc-nonce:ip:{_client_ip(request)}", settings.rate_limit_max_per_ip, settings.rate_limit_window_s)
    problem = public_base_url_problem(settings.public_base_url)
    if problem:
        raise HTTPException(500, f"AAV public base URL is invalid: {problem}")
    nonce = secrets.token_urlsafe(32)
    nonce_hash = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
    with db.global_tx() as cur:
        cur.execute("DELETE FROM aav.oidc_nonces WHERE expires_at <= now() OR consumed_at < now() - interval '1 day'")
        cur.execute(
            "INSERT INTO aav.oidc_nonces (nonce_hash, expires_at) VALUES (%s, now() + interval '5 minutes')",
            (nonce_hash,),
        )
    parsed = urlparse(settings.public_base_url)
    callback_path = parsed.path.rstrip("/") + "/api/v1/auth/oidc/callback"
    secure = parsed.scheme == "https"
    response = JSONResponse({"nonce": nonce})
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        "aav_oidc_nonce", nonce, max_age=300, httponly=True, secure=secure,
        samesite="none" if secure else "lax", path=callback_path,
    )
    return response


@router.post("/oidc")
def oidc_login(body: OidcIn):
    """Exchange a verified OIDC ID token (e.g. Google) for a session. Requires AAV_OIDC_* config."""
    return _oidc_exchange(body.id_token, body.organisation, body.locale, expected_nonce=body.nonce)


# Minimal page returned after a redirect-mode (ux_mode=redirect) Google sign-in. The app is
# deployed below AAV_PUBLIC_BASE_URL (currently /apps/agentic-antivirus) beside BAM on the same
# origin. Keep BOTH the follow-up API request and the browser return path under that prefix:
# origin-root URLs would hit the neighbour app's routes and can send the AAV bearer token to BAM.
# No token is ever placed in a URL. CSP permits only same-origin fetches and this inline handoff.
_HANDOFF_CSP = "default-src 'self'; script-src 'self' 'unsafe-inline'; connect-src 'self'; base-uri 'none'"
_HANDOFF_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Signing in…</title></head>
<body><p>Signing you in…</p><script>
(async function(){{
  var t = {token};
  var appBase = {app_base};
  try{{
    if (location.href !== appBase + "/api/v1/auth/oidc/callback") throw Error("wrong callback");
    var response = await fetch(appBase + "/api/v1/auth/me", {{
      headers: {{Authorization: "Bearer " + t}}, redirect: "error", cache: "no-store", credentials: "omit"
    }});
    if (!response.ok || response.headers.get("X-Application-Identity") !== {identity}) throw Error("wrong application");
    var me = await response.json();
    if (!me || !me.id || !Array.isArray(me.tenants)) throw Error("invalid account");
    sessionStorage.removeItem("aav.tenant");
    if (me.tenants.length) sessionStorage.setItem("aav.tenant", me.tenants[0].tenant_id);
    sessionStorage.setItem("aav.token", t);
    location.replace(appBase + "/");
  }}catch(e){{
    try{{ sessionStorage.removeItem("aav.token"); sessionStorage.removeItem("aav.tenant"); }}catch(ignore){{}}
    document.body.textContent = "Unable to verify Agentic Antivirus. Please restart sign-in.";
  }}
}})();
</script></body></html>"""


@router.post("/oidc/callback")
def oidc_redirect_callback(credential: str = Form(...), g_csrf_token: str = Form(default=""),
                           csrf_cookie: str | None = Cookie(default=None, alias="g_csrf_token"),
                           nonce_cookie: str | None = Cookie(default=None, alias="aav_oidc_nonce")):
    """login_uri target for Google Identity Services ux_mode=redirect. Google POSTs the ID token as
    `credential` plus a double-submit `g_csrf_token` (form field and cookie, which must match). Using a
    full-page redirect instead of a popup avoids the third-party-cookie / blocked-popup hangs on desktop."""
    if not g_csrf_token or not csrf_cookie or g_csrf_token != csrf_cookie:
        raise HTTPException(400, "missing or mismatched CSRF token")
    if not nonce_cookie:
        raise HTTPException(400, "missing OIDC nonce cookie; restart Google sign-in")
    # Validate the public application URL before exchanging the identity token or creating a
    # session. An invalid/empty base URL must never degrade into origin-root (BAM) navigation.
    base_url_problem = public_base_url_problem(settings.public_base_url)
    if base_url_problem:
        raise HTTPException(500, f"AAV public base URL is invalid: {base_url_problem}")
    sess = _oidc_exchange(credential, organisation="", locale="en", expected_nonce=nonce_cookie)
    # AAV_PUBLIC_BASE_URL includes the app mount path (not just the origin). Serialize it as a
    # JavaScript string so the handoff never falls back to the shared host's root/BAM routes.
    app_base = json.dumps(settings.public_base_url.rstrip("/")).replace("<", "\\u003c")
    page = _HANDOFF_HTML.format(
        token=json.dumps(sess["access_token"]).replace("<", "\\u003c"),
        app_base=app_base,
        identity=json.dumps(APPLICATION_IDENTITY),
    )
    response = HTMLResponse(page, headers={"Content-Security-Policy": _HANDOFF_CSP,
                                           "Cache-Control": "no-store", "X-Frame-Options": "DENY"})
    parsed = urlparse(settings.public_base_url)
    callback_path = parsed.path.rstrip("/") + "/api/v1/auth/oidc/callback"
    response.delete_cookie(
        "aav_oidc_nonce", path=callback_path, secure=parsed.scheme == "https",
        httponly=True, samesite="none" if parsed.scheme == "https" else "lax",
    )
    return response


@router.get("/providers")
def providers():
    """Sign-in options the console should offer. Only public values: an OAuth client ID is not a secret."""
    google = settings.oidc_issuer in ("https://accounts.google.com", "accounts.google.com") and settings.oidc_client_id
    return {"password": True, "google": {"client_id": settings.oidc_client_id} if google else None}


@router.post("/logout")
def logout(authorization: str | None = Header(default=None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    with db.global_tx() as cur:
        cur.execute("UPDATE aav.sessions SET revoked_at = now() WHERE token_hash = %s AND revoked_at IS NULL "
                    "RETURNING user_id", (crypto.token_hash(authorization[7:].strip()),))
        row = cur.fetchone()
        if row:
            audit.record(cur, tenant_id=None, actor=f"user:{row['user_id']}", action="auth.logout")
    return {"logged_out": bool(row)}


@router.get("/sessions")
def list_sessions(p: Principal = Depends(current_user)):
    """Active (unrevoked, unexpired) sessions for the signed-in account, newest first."""
    with db.global_tx() as cur:
        cur.execute("SELECT id, created_at, expires_at FROM aav.sessions "
                    "WHERE user_id = %s AND revoked_at IS NULL AND expires_at > now() "
                    "ORDER BY created_at DESC", (p.user_id,))
        rows = cur.fetchall()
    return {"sessions": [{"id": str(r["id"]), "created_at": r["created_at"].isoformat(),
                          "expires_at": r["expires_at"].isoformat()} for r in rows]}


@router.post("/sessions/revoke-all")
def revoke_all_sessions(p: Principal = Depends(current_user)):
    """Sign the account out everywhere -- every active session is revoked, including the one used here."""
    with db.global_tx() as cur:
        cur.execute("UPDATE aav.sessions SET revoked_at = now() WHERE user_id = %s AND revoked_at IS NULL",
                    (p.user_id,))
        n = cur.rowcount
        audit.record(cur, tenant_id=None, actor=p.actor, action="auth.sessions_revoke_all", detail={"count": n})
    return {"revoked": n}


@router.post("/password-reset/request")
def reset_request(body: EmailIn, request: Request):
    _rate_limit(f"reset-request:ip:{_client_ip(request)}", settings.rate_limit_max_per_ip, settings.rate_limit_window_s)
    _rate_limit(f"reset-request:acct:{body.email.lower()}", settings.rate_limit_max_per_key, settings.rate_limit_window_s)
    with db.global_tx() as cur:
        cur.execute("SELECT id FROM aav.users WHERE email = %s AND deleted_at IS NULL", (body.email.lower(),))
        row = cur.fetchone()
        if row:
            _queue_mail(cur, body.email.lower(), "reset-password", _issue_token(cur, row["id"], "password_reset", 1))
            audit.record(cur, tenant_id=None, actor="anonymous", action="auth.reset_requested", target=str(row["id"]))
    return {"status": "queued_if_account_exists"}


@router.post("/password-reset/confirm")
def reset_confirm(body: ResetIn):
    with db.global_tx() as cur:
        uid = _consume(cur, body.token, "password_reset")
        cur.execute("SELECT email FROM aav.users WHERE id = %s", (uid,))
        row = cur.fetchone()
        problem = _password_strength_problem(body.new_password, row["email"] if row else "")
        if problem:
            raise HTTPException(422, f"password {problem}")
        cur.execute("UPDATE aav.users SET password_hash = %s, failed_logins = 0, locked_until = NULL WHERE id = %s",
                    (crypto.hash_password(body.new_password), uid))
        cur.execute("UPDATE aav.sessions SET revoked_at = now() WHERE user_id = %s AND revoked_at IS NULL", (uid,))
        audit.record(cur, tenant_id=None, actor=f"user:{uid}", action="auth.password_reset", target=str(uid))
    return {"reset": True}


@router.get("/me")
def me(p: Principal = Depends(current_user)):
    with db.global_tx() as cur:
        cur.execute("SELECT id, email, email_verified, display_name, locale, created_at FROM aav.users WHERE id = %s",
                    (p.user_id,))
        user = cur.fetchone()
        cur.execute("SELECT tenant_id, tenant_name, role FROM aav.user_tenants(%s)", (p.user_id,))
        tenants: dict = {}
        for r in cur.fetchall():
            tenants.setdefault(str(r["tenant_id"]), {"tenant_id": str(r["tenant_id"]), "name": r["tenant_name"],
                                                     "roles": []})["roles"].append(r["role"])
    return {**user, "tenants": list(tenants.values())}


@router.patch("/me")
def update_profile(body: ProfilePatch, p: Principal = Depends(current_user)):
    from app.i18n import LOCALES
    if body.locale is not None and body.locale not in LOCALES:
        raise HTTPException(422, "unsupported locale")
    with db.global_tx() as cur:
        cur.execute("UPDATE aav.users SET display_name = COALESCE(%s, display_name), locale = COALESCE(%s, locale) "
                    "WHERE id = %s", (body.display_name, body.locale, p.user_id))
        audit.record(cur, tenant_id=None, actor=p.actor, action="account.profile_update",
                     detail=body.model_dump(exclude_none=True))
    return {"updated": True}


@router.delete("/me")
def delete_account(p: Principal = Depends(current_user)):
    """Soft-delete and anonymise; revoke sessions. Memberships are removed through each tenant."""
    with db.global_tx() as cur:
        cur.execute("UPDATE aav.users SET deleted_at = now(), email = 'deleted+' || id || '@invalid', "
                    "password_hash = NULL, oidc_subject = NULL, display_name = '' WHERE id = %s", (p.user_id,))
        cur.execute("UPDATE aav.sessions SET revoked_at = now() WHERE user_id = %s AND revoked_at IS NULL",
                    (p.user_id,))
        cur.execute("SELECT tenant_id FROM aav.user_tenants(%s)", (p.user_id,))
        tids = {r["tenant_id"] for r in cur.fetchall()}
        audit.record(cur, tenant_id=None, actor=p.actor, action="account.delete", target=str(p.user_id))
    for tid in tids:
        with db.tenant_tx(tid) as cur:
            cur.execute("DELETE FROM aav.memberships WHERE user_id = %s", (p.user_id,))
            audit.record(cur, tenant_id=tid, actor=p.actor, action="membership.remove_on_delete",
                         target=str(p.user_id))
    return {"deleted": True}


@router.post("/invitations", status_code=201)
def invite(body: InviteIn, p: Principal = Depends(need("users.manage"))):
    from app.rbac import ROLES
    if body.role not in ROLES:
        raise HTTPException(422, "unknown role")
    email = body.email.lower()
    with db.global_tx() as cur:
        cur.execute("SELECT id FROM aav.users WHERE email = %s AND deleted_at IS NULL", (email,))
        row = cur.fetchone()
        if row:
            uid = row["id"]
        else:
            cur.execute("INSERT INTO aav.users (email) VALUES (%s) RETURNING id", (email,))
            uid = cur.fetchone()["id"]
            _queue_mail(cur, email, "accept-invite", _issue_token(cur, uid, "invite", 72))
    with db.tenant_tx(p.tenant_id) as cur:
        cur.execute("INSERT INTO aav.memberships (tenant_id, user_id, role) VALUES (%s, %s, %s) "
                    "ON CONFLICT DO NOTHING", (p.tenant_id, uid, body.role))
        audit.record(cur, tenant_id=p.tenant_id, actor=p.actor, action="users.invite", target=str(uid),
                     detail={"role": body.role})
    return {"user_id": str(uid), "role": body.role}


@router.post("/invitations/accept")
def accept_invite(body: AcceptInviteIn):
    with db.global_tx() as cur:
        uid = _consume(cur, body.token, "invite")
        cur.execute("SELECT email FROM aav.users WHERE id = %s", (uid,))
        row = cur.fetchone()
        problem = _password_strength_problem(body.password, row["email"] if row else "")
        if problem:
            raise HTTPException(422, f"password {problem}")
        cur.execute("UPDATE aav.users SET password_hash = %s, email_verified = true, display_name = %s WHERE id = %s",
                    (crypto.hash_password(body.password), body.display_name, uid))
        sess = _new_session(cur, uid)
        audit.record(cur, tenant_id=None, actor=f"user:{uid}", action="users.invite_accepted", target=str(uid))
    return sess
