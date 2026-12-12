"""AEP-X governance adapter (AX-01, AX-06, AX-07, AI-02).

Two independent checks must both allow an action:
  1. the product policy engine (policy.py) - tenant rules, roles, approvals; and
  2. AEP-X Governance (`POST /policy/evaluate?risk_level=S<n>` in services/governance), the
     platform's independent risk ceiling.
Governance unreachable, misconfigured, or returning anything but allowed=true -> deny.

Retry safety: `/policy/evaluate` is a POST, which is not idempotent by default, so before
`evaluate()` below retries it the endpoint itself (services/governance/app/main.py,
`evaluate_policy`) was read to confirm it is safe to repeat. It is: the handler only reads an
optional on-chain ceiling (`ledger.read_onchain_max_risk_level()`, itself a read-only contract
`.call()`, never a `.transact()`) and an in-process constant, compares two ordinals, and returns a
decision -- no database write, no audit-log insert, no state mutation anywhere on this path (the
`governance.audit_log` INSERT lives in a different endpoint entirely). A retried call cannot
double-apply a side effect because there is no side effect to double-apply; the worst case of
retrying after the server already produced a response neither duplicates nor corrupts anything.
"""
from __future__ import annotations

import logging
import random
import time

import httpx

from app.config import settings

log = logging.getLogger("aav.governance")

_transport: httpx.BaseTransport | None = None

# Staging runs #291 and #296 established, with direct evidence, that governance itself is
# healthy during these failures: its own access log shows 200 OK for every request it actually
# receives, it was never OOM-killed or restarted (OOMKilled=false, RestartCount=0), and it sits
# comfortably under its memory limit. Run #296 also confirmed control-plane and governance are on
# the identical Docker network (same NetworkID) -- not a DNS/network-membership problem either.
# What run #296's exception logging (PR #478) caught instead is httpx.ReadError ("[Errno 104]
# Connection reset by peer") and httpx.RemoteProtocolError ("Server disconnected without sending
# a response"): the TCP connection to a healthy, reachable, correctly-networked governance
# instance is being reset intermittently at the transport layer. That is exactly the "connection
# resets and incomplete responses" case bounded retries are for -- not a substitute for a real
# fix, since governance's own logic is already proven correct; the glitch is in the connection.
# Timeouts are deliberately NOT included: nothing in the evidence points at the 3s timeout ever
# being hit, so retrying on timeout would be guessing beyond what the logs show.
_RETRYABLE_ERRORS = (httpx.ReadError, httpx.RemoteProtocolError, httpx.ConnectError, httpx.WriteError)


def set_transport(transport: httpx.BaseTransport | None) -> None:
    """Test hook: route calls to an in-process AEP-X governance app."""
    global _transport
    _transport = transport


def _call_once(base: str, risk_level: str) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=settings.governance_timeout_s, transport=_transport) as c:
        return c.post("/policy/evaluate", params={"risk_level": risk_level})


def evaluate(risk_level: str) -> dict:
    if not settings.governance_url and _transport is None:
        return {"allowed": False, "source": "aepx-governance", "reason": "governance not configured (fail closed)"}
    base = settings.governance_url or "http://aepx-governance"
    max_attempts = max(1, settings.governance_max_attempts)
    for attempt in range(1, max_attempts + 1):
        try:
            r = _call_once(base, risk_level)
        except _RETRYABLE_ERRORS as exc:
            if attempt < max_attempts:
                delay = min(0.5, 0.05 * (2 ** (attempt - 1))) + random.uniform(0, 0.05)
                log.warning(
                    "transient aepx-governance connection failure for risk_level=%s (base=%s, attempt %s/%s), "
                    "retrying in %.2fs: %r",
                    risk_level, base, attempt, max_attempts, delay, exc,
                )
                time.sleep(delay)
                continue
            # Previously this detail was discarded entirely: only the exception class name (e.g.
            # "ReadError") ever reached /api/ready or anywhere else. Logging the full exception
            # (with traceback, at WARNING so it's visible by default) is what established root
            # cause from evidence in the first place -- see PR #476/#478.
            log.warning(
                "aepx-governance call failed for risk_level=%s (base=%s, timeout=%ss) after %s attempt(s): %r",
                risk_level, base, settings.governance_timeout_s, max_attempts, exc, exc_info=exc,
            )
            return {"allowed": False, "source": "aepx-governance", "reason": f"governance unreachable: {type(exc).__name__}"}
        except (httpx.HTTPError, ValueError) as exc:
            log.warning(
                "aepx-governance call failed for risk_level=%s (base=%s, timeout=%ss): %r",
                risk_level, base, settings.governance_timeout_s, exc, exc_info=exc,
            )
            return {"allowed": False, "source": "aepx-governance", "reason": f"governance unreachable: {type(exc).__name__}"}
        if r.status_code != 200:
            log.warning("aepx-governance returned HTTP %s for risk_level=%s (base=%s)", r.status_code, risk_level, base)
            return {"allowed": False, "source": "aepx-governance", "reason": f"governance HTTP {r.status_code}"}
        try:
            body = r.json()
        except ValueError as exc:
            log.warning("aepx-governance returned invalid JSON for risk_level=%s (base=%s): %r", risk_level, base, exc, exc_info=exc)
            return {"allowed": False, "source": "aepx-governance", "reason": f"governance unreachable: {type(exc).__name__}"}
        return {"allowed": body.get("allowed") is True, "source": "aepx-governance",
                "max_risk_level": body.get("max_risk_level"), "reason": body.get("reason", "")}
    # Defensive only: every branch above returns. Kept so a future refactor that breaks that
    # invariant fails closed instead of silently returning None.
    return {"allowed": False, "source": "aepx-governance", "reason": "governance unreachable: retry loop exited unexpectedly"}
