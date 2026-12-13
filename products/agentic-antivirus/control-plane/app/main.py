"""Agentic Antivirus control plane (FastAPI). OpenAPI at /v1/openapi.json (BE-01, DLV-05)."""
from __future__ import annotations

import threading
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import db, governance, licensing, mailer
from app.identity import APPLICATION_IDENTITY, IDENTITY_HEADER
from app.routers import (actions, agent, ai, auth, billing, endpoints, files, graphql_api, harness, incidents,
                         integrations, investigation, mcp, memory, platform, security, threats)

_retention_stop = threading.Event()


def _retention_loop() -> None:
    """§3C ingestion retention: apply each tenant's telemetry retention every six hours."""
    while not _retention_stop.wait(6 * 3600):
        try:
            with db.global_tx() as cur:
                cur.execute("SELECT aav.apply_telemetry_retention() AS n")
                cur.execute("SELECT aav.apply_memory_retention() AS n")
        except Exception:  # pragma: no cover - retried at the next interval
            pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Start the mail outbox worker and retention loop; stop them on shutdown (replaces on_event, L-3)."""
    mailer.start()
    threading.Thread(target=_retention_loop, name="aav-retention", daemon=True).start()
    import os
    from app import transports
    grpc_server = transports.start_grpc(int(os.environ["AAV_GRPC_PORT"]),
                                                      os.getenv("AAV_GRPC_HOST", "127.0.0.1"))[0] if os.getenv("AAV_GRPC_PORT") else None
    poll_stop = transports.start_poller(int(os.environ["AAV_POLL_SECONDS"])) if os.getenv("AAV_POLL_SECONDS") else None
    try:
        yield
    finally:
        mailer.stop()
        _retention_stop.set()
        if grpc_server:
            grpc_server.stop(grace=5)
        if poll_stop:
            poll_stop.set()


app = FastAPI(title="Agentic Antivirus Control Plane", version="0.1.2", openapi_url="/v1/openapi.json",
              docs_url="/v1/docs", lifespan=lifespan)

from app import telemetry  # noqa: E402

TELEMETRY_ENABLED = telemetry.setup(app)

for r in (auth.router, agent.router, endpoints.router, incidents.router, actions.router, investigation.router,
          integrations.router, threats.router, billing.router, files.router, platform.router, security.router,
          ai.router, harness.router, graphql_api.router, mcp.router, memory.router):
    app.include_router(r)

# Paths that stay reachable when the console is paywalled (post-trial policy) so users can
# sign in, read help/privacy, see their licence, and pay.
_LICENCE_EXEMPT = ("/v1/auth", "/v1/licence", "/v1/billing", "/v1/ads", "/v1/agent", "/v1/ingest", "/v1/i18n",
                   "/v1/tenants", "/health", "/ready", "/v1/openapi.json", "/v1/docs")


@app.middleware("http")
async def trace_and_licence(request: Request, call_next):
    trace_id = request.headers.get("traceparent") or uuid.uuid4().hex
    path = request.url.path
    tenant = request.headers.get("x-tenant-id")
    if tenant and path.startswith("/v1/") and not path.startswith(_LICENCE_EXEMPT):
        try:
            with db.tenant_tx(uuid.UUID(tenant)) as cur:
                cur.execute("SELECT 1 FROM aav.subscriptions")
                if cur.fetchone():
                    ent = licensing.entitlement(cur, tenant_id=tenant)
                    if not ent["console_access"]:
                        response = JSONResponse({"detail": "subscription required", "entitlement": ent}, status_code=402)
                        return _tag_response(response, trace_id)
        except ValueError:
            pass  # malformed tenant id: the route's own dependency returns 400
    # Deliberately NOT a broad try/except here. Every response FastAPI/Starlette actually constructs
    # and returns -- HTTPException-derived 401/403/404/422s, this middleware's own 402 above, and any
    # app.exception_handler-registered response -- comes back through call_next normally and is tagged
    # below, so "error responses ... cannot omit it" already holds for every response a client receives.
    # A bare, truly unhandled exception that reaches here is a different case: in production ASGI
    # servers that is a worker crash with no response sent at all (no header to omit, because there is
    # no response), and test_harness.py's crash-recovery tests (test_crash_after_dispatch_reconciles_
    # before_retry, test_unqueryable_provider_goes_to_manual_reconciliation) depend on exactly that
    # exception propagating undisturbed through this middleware via pytest.raises(WorkerKilled) --
    # catching it here to force a tagged 500 would silently swallow those crashes instead, breaking the
    # very crash-simulation behaviour those tests exist to exercise.
    response = await call_next(request)
    return _tag_response(response, trace_id)


def _tag_response(response, trace_id: str):
    """Headers every control-plane response must carry, success or failure, authenticated or not.
    Centralised here (rather than repeated at each return site) so a new early-return added later
    can't accidentally skip X-Application-Identity -- the one thing the frontend's identity gate
    (web/lib/api.ts's api()) checks on every single response, not just /health."""
    response.headers["X-Trace-Id"] = trace_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers[IDENTITY_HEADER] = APPLICATION_IDENTITY
    return response


@app.get("/health")
def health():
    """Liveness."""
    from app.config import settings
    return {"status": "ok", "service": APPLICATION_IDENTITY, "version": app.version,
            "build": settings.build_sha, "environment": settings.environment}


@app.get("/ready")
def ready():
    """Readiness gate (OCI-13): database, AEP-X governance, signing key, detection bundle."""
    checks = {}
    try:
        with db.global_tx() as cur:
            cur.execute("SELECT 1 AS ok")
            checks["database"] = cur.fetchone()["ok"] == 1
    except Exception as exc:  # pragma: no cover - exercised when DB is down
        checks["database"] = f"error: {type(exc).__name__}"
    gov = governance.evaluate("S0")
    checks["aepx_governance"] = gov["allowed"] or gov["reason"]
    try:
        from app import crypto
        checks["signing_key"] = bool(crypto.key_id())
    except Exception as exc:
        checks["signing_key"] = f"error: {exc}"
    try:
        from app.detections import current_engine
        eng = current_engine()
        checks["detection_bundle"] = eng.version if eng else "none published"
    except Exception as exc:  # pragma: no cover
        checks["detection_bundle"] = f"error: {type(exc).__name__}"
    checks["email_delivery"] = mailer.configured()  # informational: sign-up needs it, readiness does not
    ok = checks["database"] is True and checks["aepx_governance"] is True and checks["signing_key"] is True
    return JSONResponse({"ready": ok, "checks": checks}, status_code=200 if ok else 503)
