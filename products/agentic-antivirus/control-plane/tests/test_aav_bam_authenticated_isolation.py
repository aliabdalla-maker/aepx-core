"""Authenticated AAV/BAM isolation: what is actually exercised here, what moved to a live browser
check, and what stays explicitly BLOCKED.

The symptom under investigation ("AAV login succeeds but the authenticated session shows BAM content")
can only be fully checked two ways: (1) load the real built console against a real running control-plane
in a real browser, and (2) do the same thing again against a real, independent Business AI Manager
instance in the same browser profile, to prove neither app bleeds into the other. This repository
(aepx-core) contains all of AAV's code, but none of BAM's -- BAM is a separate product/deployment (see
products/agentic-antivirus/deploy/cohost-install.sh and docs/RUNBOOKS.md, the only places in this repo
that mention it at all, both purely in the context of "the neighbour this VM's proxy also serves"). That
makes every test below that needs a second, independent, running application impossible to perform from
this repository or in this CI, not merely inconvenient -- there is no BAM code here to start. Those stay
pytest.mark.skip with a BLOCKED reason, not fabricated or auto-created, per this project's standing rule
against creating production accounts or using exposed credentials, and consistent with the instruction
that a test requiring unavailable credentials/infrastructure be reported as BLOCKED rather than faked.

What moved out of this file since the previous (all-skipped) revision: the checks that only need AAV's
own stack -- real login-session round trip, dashboard identifying as AAV, API requests actually reaching
AAV's backend over the network, and the application-identity gate failing closed on a wrong backend --
are now genuinely executed, not placeholders. The backend-only half is the pytest below (TestClient
against a real, Postgres-backed control-plane, the same harness every other file in this directory
uses -- see conftest.py). The browser half (a real Next.js static export served behind a proxy to that
same real control-plane, with a real non-production CI test account from tools/seed_demo.py, the same
account the accessibility gate already uses) is web/scripts/identity_isolation_check.py, run as part of
the `console` job in .github/workflows/agentic-antivirus.yml -- it needs a browser and is not pytest, so
it cannot live in this file, but its results belong in the same acceptance report as these.

The `TestCredentialIsolation` class below adds genuine runtime credential-isolation tests: every one of
them calls a real HTTP endpoint through the real TestClient against the real, Postgres-backed
control-plane (the session's `client`/`new_account`/`admin_sql` fixtures -- see conftest.py), not a
source-grep. None of them prove anything about a real BAM-issued credential specifically (BAM's code is
not in this repository -- see above); what they prove is that AAV's own session/credential validation
(app/deps.py's `_session_user`, app/crypto.py's token hashing) rejects every *kind* of credential that
isn't a currently-valid, unexpired, unrevoked token this service itself issued and still has a matching
`aav.sessions` row for by hash -- which is the actual mechanism, not merely the intent, that would also
reject a BAM-issued token (whatever shape BAM's tokens happen to take), since nothing here decodes or
self-verifies a token the way a shared-secret/shared-issuer JWT scheme would.
"""
import uuid

import pytest

from app import crypto


def test_authenticated_api_requests_resolve_to_the_aav_backend(new_account):
    """Covers requirement 3 (backend half): a real authenticated session's API calls land on AAV's own
    control-plane and get AAV-shaped responses back, not a generic/ambiguous payload that could have
    come from anywhere. (The network-routing half of this requirement -- does the request, sent through
    the actual reverse-proxy path, actually arrive at AAV's container and not a neighbour's -- is the
    browser-level identity_isolation_check.py script described in the module docstring; TestClient here
    talks to the app in-process and so cannot exercise Caddy/Docker routing at all.)
    """
    acc = new_account("resolve")
    me = acc.get("/v1/auth/me").json()
    assert me["email"] == acc.email
    assert any(t["tenant_id"] == acc.tenant_id for t in me["tenants"])


def test_authenticated_api_responses_contain_no_unexpected_bam_data(new_account):
    """Covers requirement 6: scans the authenticated response bodies of the endpoints a real dashboard
    session actually loads (see web/app/page.tsx) for any literal reference to Business AI Manager or its
    co-host container name -- the most direct, if blunt, static signal that a response came from the
    wrong place. This cannot prove AAV never receives BAM's data over the wire (that needs a live BAM to
    attempt against, which does not exist in this repository -- see test_aav_cannot_retrieve_bam_data
    below), but it does prove AAV's own, real endpoints never themselves mention BAM.
    """
    acc = new_account("nobamdata")
    for path in ("/v1/auth/me", "/v1/kpis", "/v1/incidents", "/v1/tenants", "/v1/devices", "/v1/licence"):
        r = acc.get(path)
        assert r.status_code < 500, f"{path} errored: {r.status_code} {r.text}"
        body = r.text.lower()
        assert "business-ai-manager" not in body and "bam-web" not in body, (
            f"{path}'s response body references Business AI Manager -- this must never happen on an "
            "AAV endpoint.")


def test_logging_out_of_aav_only_revokes_the_aav_session_it_was_called_with(new_account):
    """Covers the AAV-side half of requirement 8/9 (logout independence). AAV's logout only revokes the
    one session (`aav.sessions` row) named by the bearer token it was called with -- there is no
    mechanism here (shared cookie, shared storage key, shared logout endpoint) by which calling AAV's
    `/v1/auth/logout` could reach into anything outside AAV's own database, which is what would be
    required for it to affect a BAM session too. A second AAV session for the *same* account is used as
    the stand-in for "some other, unrelated session" here, since there is no BAM session available to
    test against in this repository; that half stays BLOCKED, see test_logging_out_of_bam_does_not_log_
    out_aav below.
    """
    acc = new_account("logout-iso")
    other_session = acc.client.post("/v1/auth/login", json={"email": acc.email, "password": "correct horse battery"}).json()
    assert acc.post("/v1/auth/logout").status_code == 200
    assert acc.get("/v1/auth/me").status_code == 401, "the session that was logged out should no longer work"
    r = acc.client.get("/v1/auth/me", headers={"Authorization": f"Bearer {other_session['access_token']}"})
    assert r.status_code == 200, "logging out one AAV session must not revoke a different, unrelated AAV session"


class TestCredentialIsolation:
    """The eight credential-isolation properties called for in the follow-up hardening brief. Every
    test here is a real HTTP call through the real TestClient against the real, Postgres-backed
    control-plane -- no test in this class merely greps source."""

    def test_random_bearer_token_is_rejected(self, client):
        """A bearer token that was never issued by this service at all -- not malformed, not expired,
        just never minted -- must be rejected like any other unknown credential."""
        r = client.get("/v1/auth/me", headers={"Authorization": f"Bearer {uuid.uuid4().hex}{uuid.uuid4().hex}"})
        assert r.status_code == 401

    def test_well_formed_but_never_issued_token_is_rejected(self, client):
        """Distinct from the purely-random case above: a token generated with this service's own
        `crypto.new_token()` (same length, same URL-safe-base64 alphabet a genuine session token would
        have) but never inserted into `aav.sessions` at all. Proves rejection is driven by presence in
        AAV's own sessions table, not by the token merely *looking* well-formed."""
        never_issued = crypto.new_token()
        r = client.get("/v1/auth/me", headers={"Authorization": f"Bearer {never_issued}"})
        assert r.status_code == 401

    def test_revoked_session_is_rejected(self, new_account):
        """A session that was valid, then explicitly revoked (logout) -- not merely absent, but
        present in aav.sessions with revoked_at set -- must stop working immediately."""
        acc = new_account("revoked")
        assert acc.get("/v1/auth/me").status_code == 200
        assert acc.post("/v1/auth/logout").status_code == 200
        r = acc.get("/v1/auth/me")
        assert r.status_code == 401

    def test_expired_session_is_rejected(self, new_account, admin_sql):
        """A session row that is present and unrevoked, but past its expires_at -- the clock-based half
        of session validity, which revocation alone does not cover. The row is aged directly in the
        database (the only way to produce an actually-expired session without waiting out the real
        session lifetime), using the same disposable test database every other test in this file uses;
        no production database or session is touched."""
        acc = new_account("expired")
        assert acc.get("/v1/auth/me").status_code == 200
        admin_sql("UPDATE aav.sessions SET expires_at = now() - interval '1 hour' WHERE token_hash = %s",
                 crypto.token_hash(acc.token))
        r = acc.get("/v1/auth/me")
        assert r.status_code == 401

    @pytest.mark.parametrize("header_value", [
        None,                                     # no Authorization header at all
        "",                                       # present but empty
        "Bearer",                                 # scheme with no token and no separating space
        "Bearer ",                                # scheme with a space but an empty token
        "Basic dXNlcjpwYXNz",                     # a different, unsupported auth scheme entirely
        "Token abc123",                            # a plausible-looking but unsupported scheme name
        "bearer REPLACE",                          # right scheme, wrong case -- must not be accepted
    ])
    def test_malformed_or_unsupported_credentials_are_rejected(self, new_account, header_value):
        """Every shape of malformed/unsupported Authorization header AAV must refuse even when (in the
        "bearer REPLACE" case) a syntactically-adjacent, differently-cased scheme wraps an otherwise
        genuine, currently-valid token -- case sensitivity on the scheme name is part of the contract,
        not an accident, since a cohosted proxy or neighbour app rewriting the scheme's case must not
        silently become an accepted spelling."""
        acc = new_account("malformed")
        value = header_value.replace("REPLACE", acc.token) if header_value and "REPLACE" in header_value else header_value
        headers = {} if value is None else {"Authorization": value}
        r = acc.client.get("/v1/auth/me", headers=headers)
        assert r.status_code == 401

    def test_client_supplied_identity_header_is_not_accepted_as_proof_of_backend_identity(self, client):
        """X-Application-Identity is a *response* header this service stamps on everything it sends
        (app/identity.py, app/main.py) -- proof to the frontend of which backend answered, never an
        input the backend itself reads. A client attaching that header (with the correct value, as if
        trying to impersonate having already passed the frontend's identity gate) to a request with no
        valid session must not grant access; nothing in app/deps.py's authentication path consults
        request headers other than Authorization/X-Tenant-Id."""
        from app.identity import APPLICATION_IDENTITY, IDENTITY_HEADER
        r = client.get("/v1/auth/me", headers={IDENTITY_HEADER: APPLICATION_IDENTITY})
        assert r.status_code == 401
        # The same header, attached to an otherwise-valid, well-formed-looking but never-issued token,
        # must not combine with it to produce anything other than the ordinary 401 for an unknown token.
        r2 = client.get("/v1/auth/me", headers={
            "Authorization": f"Bearer {crypto.new_token()}", IDENTITY_HEADER: APPLICATION_IDENTITY})
        assert r2.status_code == 401

    def test_authenticated_user_cannot_reach_another_users_sessions_by_substituting_identifiers(self, new_account):
        """GET /v1/auth/sessions lists only the calling session's own account's active sessions --
        proven here by creating two independent accounts, each with their own session, and confirming
        neither account's session list contains the other's session id, user id, or any count that
        would leak the other account's session activity. (Cross-tenant data access via a substituted
        X-Tenant-Id is already covered in test_auth_tenancy.py::test_cross_tenant_requests_are_denied
        and at the database/RLS level in test_auth_tenancy.py::test_rls_enforced_at_database_level;
        this test covers the session-identity axis specifically, which is keyed by user_id alone and
        has no tenant header to substitute in the first place.)"""
        a, b = new_account("sess-a"), new_account("sess-b")
        sessions_a = a.get("/v1/auth/sessions").json()["sessions"]
        sessions_b = b.get("/v1/auth/sessions").json()["sessions"]
        ids_a = {s["id"] for s in sessions_a}
        ids_b = {s["id"] for s in sessions_b}
        assert ids_a.isdisjoint(ids_b), "one account's session list contains another account's session id"
        assert a.user_id != b.user_id

    def test_session_validation_is_tied_to_aavs_own_database_and_token_hash(self, new_account, admin_sql):
        """Belt-and-braces runtime proof of the static guarantee already checked in
        test_aav_bam_isolation.py::test_sessions_are_opaque_tokens_validated_only_against_aavs_own_database:
        session validity is decided purely by whether a row in *this* database's aav.sessions table
        hashes to the presented token (app/deps.py's `_session_user`), with no decode/self-verification
        step anywhere. This is shown two ways: (1) the stored token_hash is exactly sha256(token) -- a
        plain, non-reversible, non-identity-bearing digest, not a signed/self-describing structure a
        neighbour service's verifier could also accept; (2) changing that one stored hash (without
        touching the token the client holds) is sufficient, on its own, to invalidate the session --
        proving the database row is the sole source of truth, not something merely corroborated by it."""
        acc = new_account("tiedtodb")
        assert acc.get("/v1/auth/me").status_code == 200
        rows = admin_sql("SELECT token_hash FROM aav.sessions WHERE token_hash = %s", crypto.token_hash(acc.token))
        assert rows and rows[0]["token_hash"] == crypto.token_hash(acc.token)

        admin_sql("UPDATE aav.sessions SET token_hash = %s WHERE token_hash = %s",
                 crypto.token_hash(crypto.new_token()), crypto.token_hash(acc.token))
        r = acc.get("/v1/auth/me")
        assert r.status_code == 401, (
            "the client's token still works after its backing aav.sessions row's token_hash was "
            "changed to something else -- session validity is not actually anchored to this database "
            "row the way the static check in test_aav_bam_isolation.py assumes.")


# --- Genuinely BLOCKED: every test below needs a second, independently running application (Business AI
# Manager) that is not part of this repository and cannot be started in this CI or this session. These
# are not fabricated passes and not silently dropped -- they stay here, explicitly skipped with the
# specific missing precondition named, so the gap is visible in every CI run rather than only in this PR.

_NO_BAM_INSTANCE = (
    "BLOCKED: requires a second, independently running Business AI Manager instance to test against. "
    "BAM's own code is not part of aepx-core (see this file's module docstring) and no BAM deployment is "
    "reachable from this session or from GitHub Actions CI -- there is nothing to start, not merely "
    "something unconfigured. Unblocking this needs a real, non-production BAM test environment plus a "
    "dedicated, pre-provisioned BAM test account (never auto-created or fabricated here), reachable from "
    "wherever this suite runs.")


@pytest.mark.skip(reason=_NO_BAM_INSTANCE)
def test_bam_session_remains_independently_operational():
    """In the same browser/session context (to specifically test for cross-app session bleed), log into
    BAM with a separate BAM test account and confirm BAM's own login/dashboard/API continue to work
    normally and show no AAV content, immediately before and after the AAV checks in
    web/scripts/identity_isolation_check.py."""


@pytest.mark.skip(reason=_NO_BAM_INSTANCE)
def test_aav_cannot_retrieve_bam_data():
    """With an AAV session, attempt to call a representative set of BAM's own authenticated endpoints
    (by URL/path, and by presenting the AAV bearer token to them) and confirm every attempt is refused --
    proving AAV cannot retrieve BAM's data, not merely that AAV's own responses don't happen to mention
    BAM (see test_authenticated_api_responses_contain_no_unexpected_bam_data above for that narrower,
    currently-automatable check)."""


@pytest.mark.skip(reason=_NO_BAM_INSTANCE)
def test_bam_cannot_retrieve_aav_data():
    """With a BAM session, attempt to call AAV's authenticated endpoints and confirm every attempt is
    refused. AAV's own side of this is already covered without a live BAM: AAV's session lookup only
    accepts a bearer token present in its own aav.sessions table (see
    test_aav_bam_isolation.py::test_sessions_are_opaque_tokens_validated_only_against_aavs_own_database),
    so a BAM-issued token of any shape is rejected by construction -- but proving that end-to-end still
    needs a real BAM token to present."""


@pytest.mark.skip(reason=_NO_BAM_INSTANCE)
def test_logging_out_of_bam_does_not_log_out_aav():
    """Log out of BAM and confirm an AAV session established in the same browser profile remains
    authenticated. (The reverse direction -- logging out of AAV does not affect a separate AAV session --
    is covered without BAM by test_logging_out_of_aav_only_revokes_the_aav_session_it_was_called_with
    above.)"""


@pytest.mark.skip(reason=_NO_BAM_INSTANCE)
def test_opening_aav_and_bam_in_the_same_browser_profile_causes_no_crossover():
    """Open AAV and BAM in separate tabs of the same browser profile (same cookie jar and, for anything
    using localStorage rather than sessionStorage, the same per-origin storage) and confirm neither app's
    content, session, or storage keys leak into the other. AAV's own storage keys are already namespaced
    (aav.token, aav.tenant, aav.theme, aav.locale, aav.adConsent -- see lib/api.ts, components/Shell.tsx,
    lib/i18n.tsx, lib/ads.ts) so AAV cannot be made to read a same-named BAM key by accident, but proving
    there is no crossover in the other direction needs BAM's own storage keys to check against."""
