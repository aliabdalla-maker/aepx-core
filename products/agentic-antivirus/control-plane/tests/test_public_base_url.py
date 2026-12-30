"""AAV_PUBLIC_BASE_URL has to be a URL the person receiving the email can actually open.

A verification link once went out as https://api.softwareequality.com:8080/verify-email and timed
out for everyone outside the VM, because the console is published on 443 under the proxy at
/apps/agentic-antivirus. The mail queued and delivered normally, so nothing looked wrong until
somebody clicked the link and waited for a page that never came.
"""
import dataclasses
import uuid

import pytest

from app.config import public_base_url_problem
from app.routers import auth


@pytest.mark.parametrize("url", [
    "https://api.softwareequality.com/apps/agentic-antivirus",
    "https://aav.softwareequality.com",
    "https://console.example.com",
    "http://localhost:3000",
    "http://127.0.0.1:8000/apps/agentic-antivirus",
])
def test_a_reachable_base_url_is_accepted(url):
    assert public_base_url_problem(url) == ""


@pytest.mark.parametrize("url", [
    "https://api.softwareequality.com",
    "https://api.softwareequality.com.",
    "https://aav.softwareequality.com/apps/agentic-antivirus",
    "https://api.softwareequality.com/apps/agentic-antivirus;other",
    "https://api.softwareequality.com:8080",
    "https://api.softwareequality.com:8080/apps/agentic-antivirus",
    "http://api.softwareequality.com/apps/agentic-antivirus",
    "https://api.softwareequality.com/apps/agentic-antivirus/",
    "https://aav.softwareequality.com/",
    "https://user@console.example.com",
    "https://console.example.com?next=/",
    "https://console.example.com/#fragment",
    "https://console.example.com/apps/agentic-antivirus/../bam",
    "https://console.example.com/apps%2fagentic-antivirus",
    "https://console.example.com:bad",
    "ftp://localhost:3000",
    "https://console.example.com/another-app",
    r"https://console.example.com\\@evil.example",
    "not-a-url",
    "",
])
def test_a_base_url_nobody_could_open_is_rejected(url):
    assert public_base_url_problem(url) != ""


def test_registration_refuses_to_queue_an_unreachable_link(client, monkeypatch):
    monkeypatch.setattr(auth, "settings", dataclasses.replace(
        auth.settings, public_base_url="https://api.softwareequality.com:8080"))
    r = client.post("/v1/auth/register",
                    json={"email": f"port-{uuid.uuid4().hex[:8]}@example.com",
                          "password": "a sufficiently long pw", "organisation": "Base URL Org"})
    assert r.status_code == 500
    assert "AAV_PUBLIC_BASE_URL" in r.text
