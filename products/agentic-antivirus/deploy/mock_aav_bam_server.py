#!/usr/bin/env python3
"""Mock of the AAV+BAM shared-origin layout, for testing aav_production_verify.sh and
aav_verify_lib.py without any production access. Scenario is selected via the SCENARIO
env var. Covers both the HTTP-routing isolation surface and the actual OIDC handoff
HTML content (POST /apps/agentic-antivirus/api/v1/auth/oidc/callback), since a mock that
only imitates a login page would miss the real defect, which lives in generated HTML.

Scenarios:
  normal             -- correct isolation throughout; root providers is BAM's own distinct
                        response; the handoff HTML correctly uses the AAV-scoped API URL
                        and redirects back into the AAV mount.
  root_404           -- root providers endpoint is a plain 404 (also correct/acceptable).
  root_500           -- root providers endpoint returns an unexpected server error (must
                        be flagged, never silently treated as "safe").
  leak               -- BUG: root providers endpoint returns AAV's exact payload.
  leak_nested        -- BUG: AAV's client_id is leaked, buried inside a larger, differently
                        shaped BAM response (tests recursive JSON leak detection).
  leak_substring     -- BUG: AAV's client_id leaks as a substring inside an unrelated string
                        value (e.g. a debug/log field), not as its own JSON key.
  leak_reformatted   -- same leak as `leak`, but with different JSON whitespace/key order,
                        to prove detection is JSON-semantic, not a literal body comparison.
  redirect_bug       -- BUG: AAV login page redirects to BAM's root ("/").
  redirect_external  -- BUG: AAV login page redirects to an external host.
  redirect_prefix    -- BUG: AAV login page redirects to a mount-prefix lookalike
                        (/apps/agentic-antivirus-evil/), which a naive prefix check would
                        wrongly accept.
  handoff_bug        -- BUG: the OIDC callback handoff page uses the ORIGINAL root-relative
                        URLs (fetch("/api/v1/auth/me", ...) and location.replace("/")) --
                        this reproduces the actual historical defect in auth.py.
  handoff_ok         -- the OIDC callback handoff page correctly scopes both the API call
                        and the redirect to the AAV mount (reproduces PR #498's fix).
  down               -- the whole host refuses connections (simulates network/DNS failure).
"""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

SCENARIO = os.environ.get("SCENARIO", "normal")
AAV_CLIENT_ID = "AAV-CLIENT-ID.apps.googleusercontent.com"
AAV_GOOGLE_PAYLOAD = {"password": True, "google": {"client_id": AAV_CLIENT_ID}}

# The actual handoff HTML shapes, mirroring auth.py's _HANDOFF_HTML before and after PR #498.
_HANDOFF_BUGGY = """<!doctype html><html><body><script>
(async function(){
  var t = "FAKE_TOKEN";
  try{
    var me = await fetch("/api/v1/auth/me", {headers:{Authorization:"Bearer "+t}}).then(r=>r.json());
  }catch(e){}
  location.replace("/");
})();
</script></body></html>"""

_HANDOFF_FIXED = """<!doctype html><html><body><script>
(async function(){
  var t = "FAKE_TOKEN";
  var appBase = "https://api.softwareequality.com/apps/agentic-antivirus";
  try{
    var me = await fetch(appBase + "/api/v1/auth/me", {headers:{Authorization:"Bearer "+t}}).then(r=>r.json());
  }catch(e){}
  location.replace(appBase + "/");
})();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # keep test output quiet

    def _send(self, status, body, content_type="text/plain", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if isinstance(body, dict):
            body = json.dumps(body)
        self.wfile.write(body.encode())

    def do_GET(self):
        path = self.path

        if path == "/apps/agentic-antivirus/login/":
            if SCENARIO == "redirect_bug":
                self._send(302, "", headers={"Location": "/"})
            elif SCENARIO == "redirect_external":
                self._send(302, "", headers={"Location": "https://evil.example.com/apps/agentic-antivirus/"})
            elif SCENARIO == "redirect_prefix":
                self._send(302, "", headers={"Location": "/apps/agentic-antivirus-evil/"})
            else:
                self._send(200, "<html><title>Agentic Antivirus</title>Sign in</html>", "text/html")
            return

        if path == "/apps/agentic-antivirus/api/v1/auth/providers":
            self._send(200, AAV_GOOGLE_PAYLOAD, "application/json")
            return

        if path == "/apps/agentic-antivirus/api/ready":
            self._send(200, {"ready": True}, "application/json")
            return

        if path == "/":
            self._send(200, "<html>Business AI Manager</html>", "text/html")
            return

        if path == "/api/v1/auth/providers":
            if SCENARIO == "leak":
                self._send(200, AAV_GOOGLE_PAYLOAD, "application/json")
            elif SCENARIO == "leak_reformatted":
                reordered = (
                    '{\n  "google" :  { "client_id" : "%s" },\n "password":true\n}' % AAV_CLIENT_ID
                )
                self._send(200, reordered, "application/json")
            elif SCENARIO == "leak_nested":
                nested = {
                    "apps": {
                        "list": [
                            {"name": "bam"},
                            {"name": "aav", "oauth": {"client_id": AAV_CLIENT_ID}},
                        ]
                    }
                }
                self._send(200, nested, "application/json")
            elif SCENARIO == "leak_substring":
                self._send(
                    200,
                    {"debug": f"upstream config: client_id={AAV_CLIENT_ID} (cached)"},
                    "application/json",
                )
            elif SCENARIO == "root_404":
                self._send(404, {"detail": "Not Found"}, "application/json")
            elif SCENARIO == "root_500":
                self._send(500, {"detail": "Internal Server Error"}, "application/json")
            else:
                # BAM's own legitimate (different) providers-like endpoint.
                self._send(200, {"password": True, "saml": {"entity_id": "bam-saml"}}, "application/json")
            return

        # Simulates the AAV-scoped /api/v1/auth/me the handoff should call.
        if path == "/apps/agentic-antivirus/api/v1/auth/me":
            self._send(200, {"tenants": [{"tenant_id": "t1"}]}, "application/json")
            return

        # Root-relative /api/v1/auth/me: if the handoff ever calls this, it has left AAV
        # and hit whatever (if anything) BAM has mounted there.
        if path == "/api/v1/auth/me":
            self._send(404, {"detail": "Not Found"}, "application/json")
            return

        self._send(404, {"detail": "Not Found"}, "application/json")

    def do_POST(self):
        if self.path == "/apps/agentic-antivirus/api/v1/auth/oidc/callback":
            length = int(self.headers.get("Content-Length", 0))
            self.rfile.read(length)  # drain body; content is irrelevant to this mock
            html = _HANDOFF_BUGGY if SCENARIO == "handoff_bug" else _HANDOFF_FIXED
            self._send(200, html, "text/html")
            return
        self._send(404, {"detail": "Not Found"}, "application/json")


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    if SCENARIO == "down":
        print(f"SCENARIO=down: not starting a server on port {port} (simulates connection refused)")
        return
    server = HTTPServer(("127.0.0.1", port), Handler)
    print(f"mock server up on 127.0.0.1:{port} scenario={SCENARIO}")
    server.serve_forever()


if __name__ == "__main__":
    main()
