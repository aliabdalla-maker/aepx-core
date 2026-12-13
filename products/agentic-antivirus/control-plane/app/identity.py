"""Single source of truth for this service's own application identity.

AAV and Business AI Manager (BAM) are co-hosted behind one shared reverse proxy (see
products/agentic-antivirus/deploy/caddy-cohost.caddy). A frontend fetch reaching the expected path
does not prove it reached the expected backend container -- a misrouted proxy entry, a stale cache,
a partially-applied routing change, or a future regression could all serve a request to the wrong
service without the browser's own `fetch()` call failing or even returning a non-2xx status.

This constant is the one thing every response from this service asserts about itself, server-side:

  - `/health`'s `service` field (liveness/monitoring; also the frontend's original identity check).
  - The `X-Application-Identity` response header, added to *every* response -- success, 4xx and 5xx,
    authenticated and unauthenticated alike -- by the `apply_application_identity` middleware in
    app/main.py, which runs after routing/exception handling so it cannot be skipped by a handler
    that doesn't know about it.

The frontend (web/lib/api.ts's `api()`) checks this header on every single API response, not only
on the initial `/health` check, which is what closes the "correct health check, wrong downstream
endpoint" partial-routing gap that a `/health`-only check leaves open. Never derive this value from
a client-supplied request header -- it is asserted by the server about itself, not echoed back.
"""
APPLICATION_IDENTITY = "agentic-antivirus-control-plane"

# Kept distinct from any header a client could plausibly send (e.g. a generic "X-Service-Name") so
# a client-supplied value is never confused with this server-asserted one.
IDENTITY_HEADER = "X-Application-Identity"
