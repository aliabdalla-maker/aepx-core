"""Regression tests for the governance.py bounded-retry logic (PR follow-up to #478).

Deliberately NOT built on the conftest.py integration harness: that harness spins up a real
Postgres database and a real `services/governance` subprocess (see the session-scoped, autouse
`database` / `aepx_governance` fixtures), which is the right tool for end-to-end behavior but far
too heavy and slow for unit-testing a retry loop in isolation. These tests exercise
`app.governance.evaluate()` directly via its existing `set_transport()` test hook with
`httpx.MockTransport`, so no network, database, or subprocess is involved. The no-op fixture
overrides below replace the conftest.py autouse fixtures for just this module, so importing this
file does not require a live Postgres server or a running governance service.

Root-cause context (see PR description / commit message for the full evidence): staging runs
#291 and #296 established that governance itself answers every request it receives with 200 OK,
is never OOM-killed, and shares the identical Docker network/NetworkID with control-plane -- the
observed failures are intermittent httpx.ReadError / httpx.RemoteProtocolError connection resets
at the transport layer between two healthy, correctly-networked containers. These tests confirm:
  1. a transient connection reset is retried and the call succeeds once governance responds, and
  2. persistent connection resets exhaust the retry budget and fail closed, and
  3. a real (non-200) HTTP response from governance is never retried -- an application response,
     even an error one, is not a transport glitch, and must not be treated as if it were.
"""
from __future__ import annotations

import dataclasses

import httpx
import pytest

from app import governance
from app.config import settings as _module_settings


@pytest.fixture(autouse=True)
def database():
    """Overrides conftest.py's session-scoped Postgres fixture: not needed for these unit tests."""
    yield


@pytest.fixture(autouse=True)
def aepx_governance():
    """Overrides conftest.py's session-scoped governance-subprocess fixture: not needed here."""
    yield


@pytest.fixture(autouse=True)
def _restore_governance_state():
    """Each test substitutes governance.settings and the MockTransport; put both back afterwards
    so these tests can't leak state into tests that run after them in the same process."""
    original_settings = governance.settings
    yield
    governance.settings = original_settings
    governance.set_transport(None)


def _configured_settings(max_attempts: int) -> object:
    return dataclasses.replace(
        _module_settings,
        governance_url="http://aepx-governance",
        governance_max_attempts=max_attempts,
    )


def test_transient_connection_reset_is_retried_and_recovers():
    governance.settings = _configured_settings(max_attempts=3)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ReadError("[Errno 104] Connection reset by peer", request=request)
        return httpx.Response(200, json={"allowed": True, "max_risk_level": "S1", "reason": "ok"})

    governance.set_transport(httpx.MockTransport(handler))

    result = governance.evaluate("S0")

    assert result == {
        "allowed": True,
        "source": "aepx-governance",
        "max_risk_level": "S1",
        "reason": "ok",
    }
    assert calls["n"] == 3, "expected exactly two failed attempts before the third succeeded"


def test_persistent_remote_protocol_error_exhausts_retries_and_fails_closed():
    governance.settings = _configured_settings(max_attempts=2)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)

    governance.set_transport(httpx.MockTransport(handler))

    result = governance.evaluate("S0")

    assert calls["n"] == 2, "must not retry beyond governance_max_attempts"
    assert result["allowed"] is False
    assert result["source"] == "aepx-governance"
    assert "RemoteProtocolError" in result["reason"], (
        "the real exception type must still surface in the fail-closed reason, as it did in "
        "staging run #296 -- this is what made the root cause diagnosable in the first place"
    )


def test_persistent_connection_reset_exhausts_retries_and_fails_closed():
    governance.settings = _configured_settings(max_attempts=3)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        raise httpx.ReadError("[Errno 104] Connection reset by peer", request=request)

    governance.set_transport(httpx.MockTransport(handler))

    result = governance.evaluate("S0")

    assert calls["n"] == 3
    assert result == {
        "allowed": False,
        "source": "aepx-governance",
        "reason": "governance unreachable: ReadError",
    }


def test_non_200_http_response_is_not_retried():
    """A real response from governance -- even a 503 -- is not a transport glitch and must not
    trigger a retry: retrying it would mask a genuine application-level denial/error as if it
    were a flaky connection, and would contradict run #291/#296's own evidence that governance's
    ASGI layer answers every request it receives (the problem is never in governance's logic)."""
    governance.settings = _configured_settings(max_attempts=3)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(503, json={"detail": "not ready"})

    governance.set_transport(httpx.MockTransport(handler))

    result = governance.evaluate("S0")

    assert calls["n"] == 1, "a real HTTP response must never be retried"
    assert result["allowed"] is False
    assert result["reason"] == "governance HTTP 503"


def test_governance_not_configured_fails_closed_without_any_network_call():
    governance.settings = dataclasses.replace(
        _module_settings, governance_url="", governance_max_attempts=3,
    )
    governance.set_transport(None)

    result = governance.evaluate("S0")

    assert result == {
        "allowed": False,
        "source": "aepx-governance",
        "reason": "governance not configured (fail closed)",
    }


def test_allowed_false_response_from_governance_is_respected_without_retry():
    """A 200 response that itself says allowed=false is governance doing its job correctly
    (denying a risky action) -- this must flow through unchanged, with no retry."""
    governance.settings = _configured_settings(max_attempts=3)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(200, json={"allowed": False, "max_risk_level": "S0", "reason": "risk ceiling exceeded"})

    governance.set_transport(httpx.MockTransport(handler))

    result = governance.evaluate("S2")

    assert calls["n"] == 1
    assert result == {
        "allowed": False,
        "source": "aepx-governance",
        "max_risk_level": "S0",
        "reason": "risk ceiling exceeded",
    }
