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


def test_successful_first_attempt_makes_exactly_one_request():
    """A healthy call must not be retried "just in case": `evaluate()` has exactly one request
    path (the loop body), reached once per attempt -- there is no separate request issued before
    the loop. This pins that down with an explicit count rather than only checking the result."""
    governance.settings = _configured_settings(max_attempts=3)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(200, json={"allowed": True, "max_risk_level": "S1", "reason": "ok"})

    governance.set_transport(httpx.MockTransport(handler))

    result = governance.evaluate("S0")

    assert calls["n"] == 1, "a successful first attempt must make exactly one HTTP request"
    assert result == {
        "allowed": True,
        "source": "aepx-governance",
        "max_risk_level": "S1",
        "reason": "ok",
    }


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
    # and no fourth, silently-extra request after the loop returned:
    assert calls["n"] <= governance.settings.governance_max_attempts


def test_remote_protocol_error_on_first_attempt_then_success():
    """Mirrors test_transient_connection_reset_is_retried_and_recovers but for the other
    transport exception staging run #296 actually logged (httpx.RemoteProtocolError), and with
    the failure on attempt 1 specifically rather than attempt 1-and-2, to pin down that a single
    first-attempt failure still leads to exactly one retry (not zero, not two)."""
    governance.settings = _configured_settings(max_attempts=3)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)
        return httpx.Response(200, json={"allowed": True, "max_risk_level": "S1", "reason": "ok"})

    governance.set_transport(httpx.MockTransport(handler))

    result = governance.evaluate("S0")

    assert calls["n"] == 2, "one failed attempt should trigger exactly one retry, not more"
    assert result["allowed"] is True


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


@pytest.mark.parametrize("configured_max_attempts", [0, -1, -5])
def test_invalid_max_attempts_configuration_cannot_cause_zero_or_infinite_attempts(configured_max_attempts):
    """A misconfigured AAV_GOVERNANCE_MAX_ATTEMPTS (0 or negative -- e.g. a typo'd env var, or an
    operator setting it to "disable retries" and landing on 0 instead of 1) must not leave
    `evaluate()` making zero requests (silently failing closed without ever trying governance) or
    looping forever. `evaluate()` clamps with `max(1, settings.governance_max_attempts)`, so this
    asserts that clamp actually holds: exactly one request, a normal result, loop terminates."""
    governance.settings = _configured_settings(max_attempts=configured_max_attempts)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(200, json={"allowed": True, "max_risk_level": "S1", "reason": "ok"})

    governance.set_transport(httpx.MockTransport(handler))

    result = governance.evaluate("S0")

    assert calls["n"] == 1, "an invalid (<=0) max-attempts setting must still make at least one request"
    assert result["allowed"] is True


def test_invalid_max_attempts_configuration_still_fails_closed_on_persistent_errors():
    """The same clamp, but on the failure path: a misconfigured max-attempts must not turn into
    an unbounded retry loop against a governance that is actually down."""
    governance.settings = _configured_settings(max_attempts=0)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        raise httpx.ReadError("[Errno 104] Connection reset by peer", request=request)

    governance.set_transport(httpx.MockTransport(handler))

    result = governance.evaluate("S0")

    assert calls["n"] == 1, "must make exactly the one (clamped-to-minimum) attempt, then stop"
    assert result["allowed"] is False
    assert "ReadError" in result["reason"]
