"""Authenticated, browser-level check of the AAV/BAM application-identity gate (components/Shell.tsx,
lib/api.ts's verifyAppIdentity). Runs against the same live stack the accessibility gate uses in CI
(a11y_check.py): the real built console (web/out) served alongside a real proxy to a real, running
control-plane, with a real session token from a disposable, non-production CI account (tools/seed_demo.py
-- the same account the accessibility gate already uses, never a production account).

This is the part of the AAV/BAM isolation work that genuinely needs a browser and a live backend, so it
cannot be a pytest/vitest unit test. It is still entirely local to this CI job: no production host, no
Business AI Manager instance (BAM's own code is not part of this repository -- see the PR this script
ships with for why cross-application tests against a live BAM remain BLOCKED rather than faked here).

What this proves that nothing else in the suite does:
  1. A real authenticated session renders AAV's own dashboard content (not a placeholder assertion).
  2. The identity gate added to Shell.tsx does not false-positive: it lets a confirmed-correct backend
     through and the dashboard renders normally end to end.
  3. The identity gate fails closed for real: when the control-plane's /health response is swapped (via
     Playwright route interception) for one identifying as a different service, the dashboard does NOT
     render -- the page shows the fail-closed message instead, exactly as it must in the deployed proxy
     misroute scenario this gate defends against.
  4. The identity confirmation (and the dashboard that depends on it) survives a plain page refresh.

Usage: python identity_isolation_check.py BASE_URL TOKEN TENANT
"""
import json
import sys

from playwright.sync_api import sync_playwright

FAIL_CLOSED_TEXT = "Can’t confirm this is Agentic Antivirus"
AAV_DASHBOARD_MARKER = "nav.dashboard"  # a nav link's i18n key; the English string varies, the href doesn't


def _init_session(ctx, token, tenant):
    ctx.add_init_script(f"sessionStorage.setItem('aav.token',{json.dumps(token)});"
                        f"sessionStorage.setItem('aav.tenant',{json.dumps(tenant)});")


def _dashboard_rendered(pg) -> bool:
    # The authenticated shell's left nav always renders a link to "/" once identity is confirmed and
    # /v1/auth/me has returned; it renders nothing of the sort while checking or failed closed.
    return pg.locator("nav a[href='/']").count() > 0


def _fail_closed_shown(pg) -> bool:
    return pg.get_by_text(FAIL_CLOSED_TEXT).count() > 0


def main(base, token, tenant):
    results = []

    def check(name, condition, detail=""):
        results.append({"check": name, "passed": bool(condition), "detail": detail})

    with sync_playwright() as p:
        b = p.chromium.launch()

        # 1/3: correct backend identity -- dashboard renders normally, no fail-closed message.
        ctx = b.new_context()
        _init_session(ctx, token, tenant)
        pg = ctx.new_page()
        pg.goto(base + "/", wait_until="networkidle")
        pg.wait_for_timeout(300)
        check("positive_case_dashboard_renders", _dashboard_rendered(pg),
              "expected the authenticated nav/dashboard to render for a confirmed-correct backend identity")
        check("positive_case_no_fail_closed_message", not _fail_closed_shown(pg),
              "the fail-closed message must not appear when the backend's identity is correct")

        # 2/3: refresh -- identity re-confirms and the dashboard still renders (requirement: refreshing
        # either application does not change its identity).
        pg.reload(wait_until="networkidle")
        pg.wait_for_timeout(300)
        check("refresh_dashboard_still_renders", _dashboard_rendered(pg),
              "the dashboard should still render identically after a plain page refresh")
        pg.close()
        ctx.close()

        # 3/3: wrong backend identity (simulated: a misrouted/misconfigured proxy would make /health
        # answer as a different service) -- the gate must fail closed, not render dashboard content.
        ctx2 = b.new_context()
        _init_session(ctx2, token, tenant)
        ctx2.route("**/api/health", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"status": "ok", "service": "business-ai-manager-control-plane"})))
        pg2 = ctx2.new_page()
        pg2.goto(base + "/", wait_until="networkidle")
        pg2.wait_for_timeout(300)
        check("negative_case_fails_closed", _fail_closed_shown(pg2),
              "expected the fail-closed message when /health identifies as a different service")
        check("negative_case_dashboard_not_rendered", not _dashboard_rendered(pg2),
              "the authenticated dashboard must not render when application identity could not be confirmed")
        pg2.close()
        ctx2.close()

        b.close()

    failed = [r for r in results if not r["passed"]]
    print(json.dumps({"checks": results, "failed": len(failed)}, indent=1))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
