"""Regression tests for the opt-in AAV dedicated-origin deployment.

These tests deliberately keep the path-based Dockerfile defaults intact for the
existing co-host deployment while checking that the dedicated-origin overlay
overrides the static-export build arguments and backend public URL together.
They are static configuration tests; they do not claim DNS, TLS, OAuth, or
live browser cutover has been verified.
"""
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
AAV_ROOT = REPO_ROOT / "products" / "agentic-antivirus"
DEPLOY = AAV_ROOT / "deploy"


def _service_block(source: str, service: str) -> str:
    match = re.search(
        rf"(?ms)^  {re.escape(service)}:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|^networks:|\Z)",
        source,
    )
    assert match, f"Compose overlay is missing service {service!r}."
    return match.group("body")


def _strip_comments(source: str) -> str:
    """Drop whole-line `#` comments before checking for a hostname/directive. The Caddy file's own
    explanatory comment legitimately names api.softwareequality.com (to say this is a separate site
    block, not nested inside it) -- a bare substring check over the raw file would fail on that
    prose even though no directive here actually routes to or references the old host."""
    return "\n".join(line for line in source.splitlines() if not line.strip().startswith("#"))


def test_dedicated_origin_caddy_site_is_separate_and_routes_only_to_aav():
    source = (DEPLOY / "caddy-dedicated-origin.caddy").read_text()
    assert re.search(r"(?m)^aav\.softwareequality\.com\s*\{", source)
    assert re.search(r"(?m)^\s*reverse_proxy aav-web:8080\s*$", source)
    assert "api.softwareequality.com" not in _strip_comments(source), (
        "a non-comment line in caddy-dedicated-origin.caddy references api.softwareequality.com -- "
        "this file must define a fully separate site block, never route into the existing shared site.")
    assert "business-ai-manager" not in source.lower()
    assert re.search(r"(?m)^\s*max_size 110MB\s*$", source)


def test_dedicated_origin_overlay_overrides_backend_and_static_frontend_together():
    source = (DEPLOY / "compose.dedicated-origin.yml").read_text()
    control_plane = _service_block(source, "control-plane")
    web = _service_block(source, "web")

    assert re.search(
        r"(?m)^\s*AAV_PUBLIC_BASE_URL:\s*https://aav\.softwareequality\.com\s*$",
        control_plane,
    )
    assert re.search(r'(?m)^\s*NEXT_PUBLIC_BASE_PATH:\s*""\s*$', web)
    assert re.search(r'(?m)^\s*NEXT_PUBLIC_API_BASE:\s*"/api"\s*$', web)


def test_dedicated_origin_upstream_matches_cohost_proxy_network_alias():
    caddy = (DEPLOY / "caddy-dedicated-origin.caddy").read_text()
    cohost = (DEPLOY / "compose.cohost.yml").read_text()
    assert re.search(r"(?m)^\s*reverse_proxy aav-web:8080\s*$", caddy)
    assert re.search(r"(?ms)^      proxy:\n        aliases:\s*\[aav-web\]", cohost)


def test_dedicated_origin_keeps_existing_path_based_dockerfile_defaults():
    dockerfile = (AAV_ROOT / "web" / "Dockerfile").read_text()
    assert re.search(r"(?m)^ARG NEXT_PUBLIC_BASE_PATH=/apps/agentic-antivirus\s*$", dockerfile)
    assert re.search(
        r"(?m)^ARG NEXT_PUBLIC_API_BASE=/apps/agentic-antivirus/api\s*$",
        dockerfile,
    )


def test_dedicated_origin_is_documented_as_opt_in_and_requires_dedicated_google_oauth():
    source = (DEPLOY / "compose.dedicated-origin.yml").read_text()
    assert "PRECONDITIONS" in source
    assert "dedicated AAV Google OAuth web client" in source
    assert "https://aav.softwareequality.com/api/v1/auth/oidc/callback" in source
    assert "never BAM's client ID" in source
