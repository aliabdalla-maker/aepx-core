"""Run with python -m unittest discover -s tools -p test_seed_demo.py."""
import contextlib
import io
import json
import pathlib
import runpy
import sys
import unittest
from unittest.mock import Mock, patch

import httpx


class SeedTest(unittest.TestCase):
    def execute(self, status=409, tenants=1, verified=True, incident=True, stage=True, detail="account exists"):
        calls = []
        tenant = {"tenant_id": "demo", "name": "Northwind Dental Group"}

        def respond(request):
            path = request.url.path
            calls.append(path)
            if path.endswith("/register"):
                return httpx.Response(status, json={"detail": detail, "tenant_id": "demo"})
            if path.endswith("/login"):
                return httpx.Response(200, json={"access_token": "canary"})
            if path.endswith("/me"):
                return httpx.Response(200, json={"email": "ops@example.com", "email_verified": verified,
                                                "tenants": [tenant] * tenants})
            if path.endswith("/incidents"):
                self.assertEqual(request.headers["X-Tenant-Id"], "demo")
                return httpx.Response(200, json=[{"id": "example"}] if incident else [])
            if path.endswith("/enrollment-tokens"):
                return httpx.Response(200, json={"token": "fixture"})
            return httpx.Response(200, json={})

        script = pathlib.Path(__file__).with_name("seed_demo.py")
        capture = io.StringIO()
        with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(respond)) as client, \
                patch("httpx.Client", return_value=client), patch.dict(sys.modules, {"aav_agent.agent": Mock()}), \
                patch("subprocess.run", return_value=Mock(stdout="link?token=test")), \
                patch.dict("os.environ", {"AAV_PSQL": "dummy"}), patch.object(sys, "path", sys.path.copy()), \
                patch.object(sys, "argv", [str(script)] + (["--staging"] if stage else [])), \
                contextlib.redirect_stdout(capture):
            try:
                runpy.run_path(str(script))
            except SystemExit as exc:
                self.assertEqual(exc.code, 0)
        if stage:
            self.assertEqual(capture.getvalue(), "")
        else:
            self.assertEqual(json.loads(capture.getvalue())["tenant"], "demo")
        return calls

    def test_existing(self):
        self.assertEqual(self.execute(), ["/v1/auth/register", "/v1/auth/login", "/v1/auth/me", "/v1/incidents"])

    def test_new(self):
        self.assertEqual(self.execute(status=201).count("/v1/enrollment-tokens"), 2)

    def test_ci_output(self):
        self.execute(stage=False)
        self.execute(status=201, stage=False)

    def test_fail_closed(self):
        for invalid in (dict(tenants=0), dict(tenants=2), dict(verified=False), dict(incident=False)):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                self.execute(**invalid)
        for invalid in (dict(status=403), dict(status=500), dict(detail="other")):
            with self.subTest(invalid=invalid), self.assertRaises(httpx.HTTPStatusError):
                self.execute(**invalid)
