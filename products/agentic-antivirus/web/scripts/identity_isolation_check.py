"""Authenticated, browser-level check of the AAV/BAM application-identity gate (components/Shell.tsx,
lib/api.ts's verifyAppIdentity + api()). Runs against the same live stack the accessibility gate uses in
CI (a11y_check.py): the real built console (web/out) served alongside a real proxy to a real, running
control-plane, with a real session token from a disposable, non-production CI account (tools/seed_demo.py
-- the same account the accessibility gate already uses, never a production account).

This is the part of the AAV/BAM isolation work that genuinely needs a browser and a live backend, so it
cannot be a pytest/vitest unit test. It is still entirely local to this CI job: no production host, no
Business AI Manager instance (BAM's own code is not part of this repository -- see the PR this script
ships with for why cross-application tests against a live BAM remain BLOCKED rather than faked here).
Every "BAM" response below is *simulated* via Playwright route interception against this same AAV stack,
never a live BAM instance.

Two generations of checks live here:

  Generation 1 (health-only gate): proves verifyAppIdentity() -- the pre-render check Shell.tsx makes
  against /health before rendering anything -- works end to end against a real browser and a real stack:
  lets a correct backend through, fails closed on a wrong one, and survives a refresh.

  Generation 2 (per-response gate -- THE CRITICAL TEST): proves the gap a health-only check leaves open
  is actually closed. A misrouted/misconfigured proxy does not have to misroute *every* path uniformly --
  /health can answer correctly while a different, authenticated endpoint is the one that's actually
  misrouted (a stale cache entry, one upstream in a multi-upstream config pointing the wrong way, a
  partially-applied Caddy change). A health-only check cannot see that at all. These checks confirm that
  api()'s own per-response identity-header validation (app/identity.py server-side, lib/api.ts
  client-side) catches it anyway: the dashboard must never render content from a response that didn't
  prove it came from AAV's own backend, even when /health itself checked out fine.

No fixed sleeps are used to decide whether something happened: every presence/absence of dashboard
content, the fail-closed screen, or a particular page is awaited via an explicit JS predicate
(`_wait_settled`), not a blind timeout, so a check cannot pass merely because the real content had not
loaded yet. The one exception is `_assert_no_further_requests`, which asserts an *absence* of future
network activity -- there is no event to wait for an absence of, so it waits a short, explicitly-labelled
window and then inspects everything that did or did not happen during it.

Credential-handling hygiene: the session token and tenant id this script receives are printed nowhere in
its output -- every `check()` call below passes only booleans and messages this script itself authored,
never request/response headers, cookies, or the token/tenant arguments. Non-production CI test token
only; this script never touches a production account.

Usage: python identity_isolation_check.py BASE_URL TOKEN TENANT
"""
import json
import sys

from playwright.sync_api import sync_playwright

FAIL_CLOSED_TEXT = "Can’t confirm this is Agentic Antivirus"
SESSION_ENDED_TEXT = "Your session has ended"
SIMULATED_BAM_MARKER = "simulated-bam-response-marker-should-never-render"

# A JS predicate (not a sleep) for "has the page finished reacting to the current auth/identity state,
# one way or another". Used with page.wait_for_function so every check below waits for a real DOM signal
# instead of a fixed delay -- a check cannot pass merely because content had not rendered yet, since it
# would instead time out and fail loudly.
_SETTLED_JS = f"""() => {{
  const dashboard = document.querySelector("nav a[href='/']");
  const text = document.body ? document.body.innerText : "";
  return Boolean(dashboard) || text.includes({json.dumps(FAIL_CLOSED_TEXT)}) ||
         text.includes({json.dumps(SESSION_ENDED_TEXT)}) || /sign in/i.test(text);
}}"""


def _init_session(ctx, token, tenant):
    ctx.add_init_script(f"sessionStorage.setItem('aav.token',{json.dumps(token)});"
                        f"sessionStorage.setItem('aav.tenant',{json.dumps(tenant)});")


def _wait_settled(pg, timeout=10000):
    """Waits for a real, observable outcome (dashboard rendered, fail-closed shown, or redirected to a
    sign-in state) instead of a fixed sleep. Raises (failing the check loudly) if none of those happens
    within the timeout, rather than silently treating "nothing happened yet" as a pass."""
    pg.wait_for_function(_SETTLED_JS, timeout=timeout)


def _dashboard_rendered(pg) -> bool:
    # The authenticated shell's left nav always renders a link to "/" once identity is confirmed and
    # /v1/auth/me has returned; it renders nothing of the sort while checking or failed closed.
    return pg.locator("nav a[href='/']").count() > 0


def _fail_closed_shown(pg) -> bool:
    return pg.get_by_text(FAIL_CLOSED_TEXT).count() > 0


def _session_cleared(pg) -> bool:
    return pg.evaluate("() => sessionStorage.getItem('aav.token') === null")


def _page_mentions_simulated_bam_content(pg) -> bool:
    return SIMULATED_BAM_MARKER in pg.content()


def _route_json(ctx, url_glob, *, status=200, identity, body=None):
    """Fulfils every request matching url_glob with a JSON body and, unless identity is None (meaning:
    omit the header entirely, for the missing-header scenario), an X-Application-Identity header set
    to `identity` -- the caller always states explicitly what identity (if any) the simulated response
    should carry, rather than relying on an implicit default."""
    def handler(route):
        headers = {"content-type": "application/json"}
        if identity is not None:
            headers["X-Application-Identity"] = identity
        route.fulfill(status=status, headers=headers, body=json.dumps(body if body is not None else {}))
    ctx.route(url_glob, handler)


def main(base, token, tenant):
    results = []

    def check(name, condition, detail=""):
        results.append({"check": name, "passed": bool(condition), "detail": detail})

    with sync_playwright() as p:
        b = p.chromium.launch()

        # --- Generation 1: health-only gate -------------------------------------------------------

        # 1: correct backend identity -- dashboard renders normally, no fail-closed message.
        ctx = b.new_context()
        _init_session(ctx, token, tenant)
        pg = ctx.new_page()
        pg.goto(base + "/", wait_until="networkidle")
        _wait_settled(pg)
        check("positive_case_dashboard_renders", _dashboard_rendered(pg),
              "expected the authenticated nav/dashboard to render for a confirmed-correct backend identity")
        check("positive_case_no_fail_closed_message", not _fail_closed_shown(pg),
              "the fail-closed message must not appear when the backend's identity is correct")

        # 2: refresh -- identity re-confirms and the dashboard still renders (requirement: refreshing
        # either application does not change its identity).
        pg.reload(wait_until="networkidle")
        _wait_settled(pg)
        check("refresh_dashboard_still_renders", _dashboard_rendered(pg),
              "the dashboard should still render identically after a plain page refresh")

        # Credential isolation (generation 1 context, still open): every request carrying an
        # Authorization header must stay on this same origin -- the browser-level analogue of
        # lib/api.ts's resolvedApiUrl() same-origin check actually taking effect end to end, not just
        # unit-tested in isolation.
        offsite_auth_requests = []
        pg.on("request", lambda req: offsite_auth_requests.append(req.url)
              if req.headers.get("authorization") and not req.url.startswith(base) else None)
        pg.reload(wait_until="networkidle")
        _wait_settled(pg)
        check("no_authorization_header_sent_to_a_different_origin", not offsite_auth_requests,
              f"found {len(offsite_auth_requests)} request(s) carrying an Authorization header to a "
              "non-AAV origin" if offsite_auth_requests else "")
        pg.close()
        ctx.close()

        # 3: wrong backend identity on /health itself (simulated: a misrouted/misconfigured proxy would
        # make /health answer as a different service) -- the gate must fail closed, not render dashboard
        # content, and must stay failed closed after a refresh (requirement: refreshing does not change
        # identity -- including recovering from a bad one on its own).
        ctx2 = b.new_context()
        _init_session(ctx2, token, tenant)
        _route_json(ctx2, "**/api/health", identity="business-ai-manager-control-plane",
                    body={"status": "ok", "service": "business-ai-manager-control-plane"})
        pg2 = ctx2.new_page()
        pg2.goto(base + "/", wait_until="networkidle")
        _wait_settled(pg2)
        check("negative_case_fails_closed", _fail_closed_shown(pg2),
              "expected the fail-closed message when /health identifies as a different service")
        check("negative_case_dashboard_not_rendered", not _dashboard_rendered(pg2),
              "the authenticated dashboard must not render when application identity could not be confirmed")
        pg2.reload(wait_until="networkidle")
        _wait_settled(pg2)
        check("negative_case_still_fails_closed_after_refresh", _fail_closed_shown(pg2),
              "a plain refresh must not quietly recover from a backend that is still reporting the wrong identity")
        pg2.close()
        ctx2.close()

        # --- Generation 2: per-response gate (the critical test) ----------------------------------
        # /health answers correctly in every case below -- the scenario a health-only check cannot see
        # is a *different* endpoint being the one that's actually misrouted.

        # 4 (THE CRITICAL TEST): health correct, /v1/auth/me answers with a simulated-BAM identity.
        ctx3 = b.new_context()
        _init_session(ctx3, token, tenant)
        _route_json(ctx3, "**/api/v1/auth/me", identity="business-ai-manager-control-plane",
                    body={"email": SIMULATED_BAM_MARKER, "tenants": []})
        licence_requests = []
        pg3 = ctx3.new_page()
        pg3.on("request", lambda req: licence_requests.append(req.url) if "/v1/licence" in req.url else None)
        pg3.goto(base + "/", wait_until="networkidle")
        _wait_settled(pg3)
        check("partial_routing_auth_me_wrong_identity_fails_closed", _fail_closed_shown(pg3),
              "health answered correctly but /v1/auth/me's wrong identity must still trip the fail-closed gate")
        check("partial_routing_auth_me_wrong_identity_dashboard_not_rendered", not _dashboard_rendered(pg3), "")
        check("partial_routing_auth_me_wrong_identity_no_simulated_bam_content_rendered",
              not _page_mentions_simulated_bam_content(pg3),
              "the simulated-BAM response body must never reach the rendered page")
        check("partial_routing_auth_me_wrong_identity_session_cleared", _session_cleared(pg3),
              "the AAV session token must be cleared once a response fails the identity check")
        # The home page ("/") independently calls api("/v1/licence") itself (app/page.tsx's own useApi
        # hook, not only Shell's auth/me-then-licence chain), dispatched in parallel with Shell's own
        # auth/me call rather than strictly after it -- so a licence request that was already in flight
        # before the identity failure was even detected can legitimately land moments after it. What
        # api()'s identityCompromised latch actually guarantees is that no *new* call starts once the
        # failure has been shown; absence-of-new-events has no DOM signal to wait for, so this snapshots
        # the count once the fail-closed screen is up and confirms it does not keep growing afterward.
        count_at_fail = len(licence_requests)
        pg3.wait_for_timeout(500)
        check("partial_routing_auth_me_wrong_identity_no_further_authenticated_calls_after_failure_shown",
              len(licence_requests) == count_at_fail,
              f"licence requests grew from {count_at_fail} to {len(licence_requests)} after the fail-closed "
              "screen was already shown -- no new authenticated call should start once the backend's "
              "identity could not be confirmed")
        pg3.close()
        ctx3.close()

        # 5: health correct, /v1/auth/me correct, /v1/licence answers with a simulated-BAM identity.
        ctx4 = b.new_context()
        _init_session(ctx4, token, tenant)
        _route_json(ctx4, "**/api/v1/licence", identity="business-ai-manager-control-plane",
                    body={"state": "paid", "console_access": True})
        pg4 = ctx4.new_page()
        pg4.goto(base + "/", wait_until="networkidle")
        _wait_settled(pg4)
        check("partial_routing_licence_wrong_identity_fails_closed", _fail_closed_shown(pg4),
              "a wrong identity on /v1/licence specifically (not /health or /v1/auth/me) must still fail closed")
        check("partial_routing_licence_wrong_identity_dashboard_not_rendered", not _dashboard_rendered(pg4), "")
        pg4.close()
        ctx4.close()

        # 6: health correct, auth/me correct, licence correct, but /v1/incidents (fetched by both the
        # dashboard and the dedicated /incidents page) answers with a simulated-BAM identity. The route
        # interception is only installed *after* the initial dashboard load confirms a healthy baseline
        # -- app/page.tsx already calls /v1/incidents itself, so intercepting it from the start would
        # make the precondition load indistinguishable from the scenario under test.
        ctx5 = b.new_context()
        _init_session(ctx5, token, tenant)
        pg5 = ctx5.new_page()
        pg5.goto(base + "/", wait_until="networkidle")
        _wait_settled(pg5)
        check("partial_routing_incidents_precondition_dashboard_renders", _dashboard_rendered(pg5),
              "sanity check: the dashboard must render normally before navigating to the affected page")
        _route_json(ctx5, "**/api/v1/incidents*", identity="business-ai-manager-control-plane",
                    body=[{"id": "1", "title": SIMULATED_BAM_MARKER}])
        pg5.goto(base + "/incidents", wait_until="networkidle")
        _wait_settled(pg5)
        check("partial_routing_incidents_wrong_identity_fails_closed", _fail_closed_shown(pg5),
              "a wrong identity on /v1/incidents (reached only by navigating to that page) must still fail closed")
        check("partial_routing_incidents_wrong_identity_no_simulated_bam_content_rendered",
              not _page_mentions_simulated_bam_content(pg5), "")
        pg5.close()
        ctx5.close()

        # 7: missing identity header entirely on /v1/auth/me (distinct from an explicit wrong value).
        ctx6 = b.new_context()
        _init_session(ctx6, token, tenant)
        _route_json(ctx6, "**/api/v1/auth/me", identity=None, body={"email": "x@example.com", "tenants": []})
        pg6 = ctx6.new_page()
        pg6.goto(base + "/", wait_until="networkidle")
        _wait_settled(pg6)
        check("missing_identity_header_fails_closed", _fail_closed_shown(pg6),
              "a response with no X-Application-Identity header at all must fail closed, not be treated as trusted")
        pg6.close()
        ctx6.close()

        # 8: malformed/garbage identity header value (not simply a plausible-but-wrong service name).
        ctx7 = b.new_context()
        _init_session(ctx7, token, tenant)
        _route_json(ctx7, "**/api/v1/auth/me", identity="agentic-antivirus-control-plane;; <garbage/>&&../",
                    body={"email": "x@example.com", "tenants": []})
        pg7 = ctx7.new_page()
        pg7.goto(base + "/", wait_until="networkidle")
        _wait_settled(pg7)
        check("malformed_identity_header_fails_closed", _fail_closed_shown(pg7),
              "a malformed/garbage identity header value must fail closed exactly like a wrong-but-valid-looking one")
        pg7.close()
        ctx7.close()

        # 9: a network error on /v1/auth/me (the backend is unreachable, not merely misidentified) is a
        # genuinely different failure mode than AppIdentityError: /health already passed, so Shell's nav
        # chrome legitimately renders (it does not depend on auth/me having succeeded), but no real
        # account data is ever shown and the ordinary error banner (not the identity-specific fail-closed
        # screen) must appear -- confirming a plain connectivity failure is handled as itself, not
        # silently treated as either "all clear" or misreported as an identity failure.
        ctx8 = b.new_context()
        _init_session(ctx8, token, tenant)
        ctx8.route("**/api/v1/auth/me", lambda route: route.abort("failed"))
        pg8 = ctx8.new_page()
        pg8.goto(base + "/", wait_until="networkidle")
        pg8.wait_for_selector('[role="alert"]', timeout=10000)
        check("network_error_shows_an_error_banner_not_fabricated_content", pg8.locator('[role="alert"]').count() > 0,
              "a network error reaching /v1/auth/me must surface as a visible error, not silently show nothing wrong")
        check("network_error_does_not_show_the_identity_fail_closed_screen", not _fail_closed_shown(pg8),
              "a plain network/connectivity error is not an identity mismatch and must not be reported as one")
        check("network_error_no_simulated_bam_content_rendered", not _page_mentions_simulated_bam_content(pg8), "")
        pg8.close()
        ctx8.close()

        # 10/11: ordinary HTTP error statuses (401, 500) that still carry the *correct* identity header
        # must be handled as ordinary errors, not misfire the identity gate -- proving the two failure
        # modes (wrong identity vs. an authenticated-but-rejected/broken request) are kept genuinely
        # distinct rather than the identity check being overly broad and tripping on any non-2xx.
        for status, name in ((401, "unauthorized"), (500, "server_error")):
            ctxN = b.new_context()
            _init_session(ctxN, token, tenant)
            _route_json(ctxN, "**/api/v1/auth/me", status=status,
                        identity="agentic-antivirus-control-plane", body={"detail": "simulated error"})
            pgN = ctxN.new_page()
            pgN.goto(base + "/", wait_until="networkidle")
            _wait_settled(pgN)
            check(f"http_{status}_with_correct_identity_does_not_trip_the_identity_gate", not _fail_closed_shown(pgN),
                  f"a {status} response with the *correct* identity header must not show the "
                  "identity-specific fail-closed screen -- it is a different kind of failure")
            pgN.close()
            ctxN.close()

        # 12: redirect to an off-origin destination cannot be used to exfiltrate the Authorization
        # header. The frontend's fetch() is called with redirect: "error" specifically so this throws
        # instead of being followed; this proves that holds against a live browser, not just a unit test
        # of resolvedApiUrl()'s own same-origin check.
        ctx9 = b.new_context()
        _init_session(ctx9, token, tenant)
        redirect_followed_offsite = []
        ctx9.route("**/api/v1/auth/me", lambda route: route.fulfill(
            status=302, headers={"Location": "https://attacker.example.invalid/steal"}, body=""))
        pg9 = ctx9.new_page()
        pg9.on("request", lambda req: redirect_followed_offsite.append(req.url)
               if "attacker.example.invalid" in req.url else None)
        pg9.goto(base + "/", wait_until="networkidle")
        pg9.wait_for_selector('[role="alert"]', timeout=10000)
        check("redirect_to_offsite_destination_is_never_followed", not redirect_followed_offsite,
              "a redirect response must never be followed to an off-origin destination (which would risk "
              "carrying the Authorization header with it)")
        check("redirect_shows_an_error_banner_not_fabricated_content", pg9.locator('[role="alert"]').count() > 0,
              "a refused redirect must surface as a visible error, not silently show nothing wrong")
        check("redirect_does_not_show_the_identity_fail_closed_screen", not _fail_closed_shown(pg9),
              "a refused redirect is not an identity mismatch and must not be reported as one")
        check("redirect_no_simulated_bam_content_rendered", not _page_mentions_simulated_bam_content(pg9), "")
        pg9.close()
        ctx9.close()

        b.close()

    failed = [r for r in results if not r["passed"]]
    print(json.dumps({"checks": results, "failed": len(failed)}, indent=1))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
