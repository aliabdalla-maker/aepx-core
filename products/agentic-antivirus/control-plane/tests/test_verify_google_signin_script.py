"""Exercises deploy/verify-google-signin.sh against a stub HTTP server -- no Google or OCI.
Proves it checks the AAV API mount, server identity, and Google client ID before passing.
"""
from __future__ import annotations

import http.server
import json
import subprocess
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPT = REPO_ROOT / "products" / "agentic-antivirus" / "deploy" / "verify-google-signin.sh"

CLIENT_ID = "test-client-id.apps.googleusercontent.com"


class _ProvidersHandler(http.server.BaseHTTPRequestHandler):
    body = b'{"password": true, "google": null}'
    identity = "agentic-antivirus-control-plane"

    def do_GET(self):
        if self.path != "/api/v1/auth/providers":
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Application-Identity", self.identity)
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *a):  # silence the default stderr request log
        pass


@pytest.fixture()
def stub_server():
    """A real HTTP server on an OS-assigned loopback port, serving whatever JSON body the test
    sets via `handler_cls.body` before calling run()."""
    handler_cls = type("Handler", (_ProvidersHandler,), {})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, handler_cls
    finally:
        server.shutdown()
        thread.join(timeout=5)


def run(base_url: str, client_id: str | None):
    import os
    env = dict(os.environ)
    if client_id is None:
        env.pop("AAV_OIDC_CLIENT_ID", None)
    else:
        env["AAV_OIDC_CLIENT_ID"] = client_id
    return subprocess.run(["bash", str(SCRIPT), base_url], env=env, capture_output=True, text=True, timeout=30)


def test_passes_when_the_running_service_matches_the_configured_client_id(stub_server):
    server, handler_cls = stub_server
    handler_cls.body = json.dumps({"password": True, "google": {"client_id": CLIENT_ID}}).encode()
    result = run(f"http://127.0.0.1:{server.server_port}/api", CLIENT_ID)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Google sign-in verified" in result.stdout


def test_passes_when_google_is_correctly_unconfigured(stub_server):
    server, handler_cls = stub_server
    handler_cls.body = json.dumps({"password": True, "google": None}).encode()
    result = run(f"http://127.0.0.1:{server.server_port}/api", None)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "not configured" in result.stdout


def test_fails_when_the_running_service_advertises_a_different_client_id(stub_server):
    """This is the headline case: the shell's AAV_OIDC_CLIENT_ID is stale, or the container was
    never restarted after /etc/aav/aav.env changed, and the two have silently drifted apart."""
    server, handler_cls = stub_server
    handler_cls.body = json.dumps({"password": True, "google": {"client_id": "a-different-client-id"}}).encode()
    result = run(f"http://127.0.0.1:{server.server_port}/api", CLIENT_ID)
    assert result.returncode != 0
    assert "STOP:" in (result.stdout + result.stderr)
    assert "a-different-client-id" in (result.stdout + result.stderr)


def test_fails_when_configured_locally_but_the_running_service_reports_none(stub_server):
    server, handler_cls = stub_server
    handler_cls.body = json.dumps({"password": True, "google": None}).encode()
    result = run(f"http://127.0.0.1:{server.server_port}/api", CLIENT_ID)
    assert result.returncode != 0
    assert "STOP:" in (result.stdout + result.stderr)


def test_fails_when_configured_but_unknown_to_this_shell(stub_server):
    """The inverse drift: the running container already advertises Google (e.g. another operator
    configured it) but this shell's own environment doesn't know AAV_OIDC_CLIENT_ID."""
    server, handler_cls = stub_server
    handler_cls.body = json.dumps({"password": True, "google": {"client_id": CLIENT_ID}}).encode()
    result = run(f"http://127.0.0.1:{server.server_port}/api", None)
    assert result.returncode != 0
    assert "STOP:" in (result.stdout + result.stderr)


def test_fails_closed_when_endpoint_identifies_as_bam_or_another_service(stub_server):
    """A matching client ID is not enough: a neighbour service must never satisfy AAV's check."""
    server, handler_cls = stub_server
    handler_cls.body = json.dumps({"password": True, "google": {"client_id": CLIENT_ID}}).encode()
    handler_cls.identity = "business-ai-manager-control-plane"
    result = run(f"http://127.0.0.1:{server.server_port}/api", CLIENT_ID)
    assert result.returncode != 0
    assert "STOP:" in (result.stdout + result.stderr)
    assert "business-ai-manager-control-plane" in (result.stdout + result.stderr)


def test_fails_when_the_service_is_unreachable():
    # Port 1 on loopback: nothing listens there, and it needs no root/bind privileges to try.
    result = run("http://127.0.0.1:1/api", CLIENT_ID)
    assert result.returncode != 0
    assert "STOP: cannot reach" in (result.stdout + result.stderr)
