"""Guardrails against AAV ever rendering or calling into Business AI Manager (BAM), its co-host
neighbour on the same OCI VM/Caddy instance/Docker network.

These are config/static checks, not a live authenticated test -- nothing here creates an account,
calls the production host, or proves what a logged-in session actually renders in a browser. They
exist to catch the specific, low-drama way this kind of mix-up tends to actually happen: someone
changes a build-time default, a Caddy snippet, or an OIDC setting months from now, with no test
anywhere noticing until a user reports the wrong app's content. Each check below pins exactly one of
those values and explains, in the assertion failure, what would have to be true in production for
this test to start failing for a real reason.

Already covered elsewhere and not repeated here: OIDC audience rejection for a token minted for a
different client (test_google_signin.py::test_token_for_another_app_is_refused), and the live,
scheduled production route-watch guard that confirms the public login URL serves AAV's own asset
bundle rather than falling through to a neighbour app's catch-all
(.github/workflows/agentic-antivirus-route-watch.yml).
"""
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
AAV_ROOT = REPO_ROOT / "products" / "agentic-antivirus"


def test_web_build_is_pinned_to_the_aav_path_prefix():
    """The console is a static export (`output: "export"` in next.config) served by the reverse
    proxy -- there is no Node server on the VM to rewrite a wrong path at runtime. Its base path and
    API base are therefore whatever was baked in at `docker build` time via these ARGs. If either
    ARG's default were ever changed to something that isn't AAV-prefixed (or dropped so it silently
    falls back to a bare "/api"), the built bundle would call an API path that is not namespaced
    under /apps/agentic-antivirus -- a build-time version of exactly the symptom this suite guards
    against, and nothing short-circuits it at request time the way `handle_path` does for the server
    side.
    """
    dockerfile = (AAV_ROOT / "web" / "Dockerfile").read_text()
    assert "ARG NEXT_PUBLIC_BASE_PATH=/apps/agentic-antivirus" in dockerfile, (
        "web/Dockerfile's NEXT_PUBLIC_BASE_PATH default changed away from /apps/agentic-antivirus -- "
        "the static export would no longer be served under AAV's own path prefix.")
    assert "ARG NEXT_PUBLIC_API_BASE=/apps/agentic-antivirus/api" in dockerfile, (
        "web/Dockerfile's NEXT_PUBLIC_API_BASE default changed away from /apps/agentic-antivirus/api "
        "-- the built frontend would call an API path not namespaced to AAV, which could resolve to "
        "a neighbour app's endpoint depending on how the shared proxy's catch-all is configured.")


def test_caddy_snippet_routes_the_aav_prefix_exclusively_to_aav_and_nothing_else():
    """`handle_path` is Caddy's exact, first-match, non-fallthrough directive -- that is what makes
    this route immune to a catch-all elsewhere in the shared Caddyfile. If this snippet were ever
    rewritten to a bare `reverse_proxy` without `handle_path`, or pointed at any upstream other than
    `aav-web`, or started referencing a BAM container/service name, the one static guarantee this
    repo can make about the shared host's routing would be gone -- and nothing on the BAM side of
    that Caddyfile lives in this repository to catch it.
    """
    snippet = (AAV_ROOT / "deploy" / "caddy-cohost.caddy").read_text()
    assert "handle_path /apps/agentic-antivirus/*" in snippet, (
        "the AAV Caddy snippet is no longer using handle_path for its route -- an exact, "
        "non-fallthrough match is what rules out a neighbour app's catch-all intercepting this path.")
    assert "reverse_proxy aav-web:8080" in snippet, (
        "the AAV Caddy snippet's upstream changed away from aav-web:8080 -- confirm this still "
        "points at AAV's own container, not a neighbour app's.")
    lowered = snippet.lower()
    assert "bam" not in lowered, (
        "the AAV Caddy snippet now references something containing 'bam' -- AAV's own proxy "
        "configuration should never need to name its neighbour app.")


def test_oidc_settings_are_sourced_from_aav_specific_environment_variables():
    """AAV's OIDC audience/issuer validation (routers/auth.py) is only as isolated as the
    environment variables it reads. If `config.py` were ever changed to read a generic/shared
    variable name instead of an AAV_-prefixed one, a host that also runs BAM could end up handing
    both apps the same OIDC client configuration without either app's own code ever changing in a
    way a reviewer would notice.
    """
    config_src = (AAV_ROOT / "control-plane" / "app" / "config.py").read_text()
    for var in ("AAV_OIDC_ISSUER", "AAV_OIDC_CLIENT_ID", "AAV_OIDC_JWKS_URL"):
        assert f'os.getenv("{var}"' in config_src, (
            f"config.py no longer reads {var} -- confirm AAV's OIDC settings still come from an "
            "AAV-specific environment variable rather than one that could be shared with BAM.")
