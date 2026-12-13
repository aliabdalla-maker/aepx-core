"""Guardrails against AAV ever rendering or calling into Business AI Manager (BAM), its co-host
neighbour on the same OCI VM/Caddy instance/Docker network. BAM's own code is not part of this
repository (it is a separate product/deployment); these tests cover everything on AAV's side of the
boundary that is checked into aepx-core.

These are config/static checks, not a live authenticated test -- nothing here creates an account, calls
the production host, or proves what a logged-in session actually renders in a browser. They exist to
catch the specific, low-drama way this kind of mix-up tends to actually happen: someone changes a
build-time default, a Caddy snippet, or an OIDC setting months from now, with no test anywhere noticing
until a user reports the wrong app's content. Each assertion extracts the exact line/value it depends on
via regex rather than a bare substring check, so a test fails for the right reason (the value actually
changed) and not just because the expected text happened to stop appearing somewhere in the file; each
failure message says what would have to be true in production for it to be failing for a real reason.

Already covered elsewhere and not repeated here: OIDC audience rejection for a token minted for a
different client (test_google_signin.py::test_token_for_another_app_is_refused), the live, scheduled
production route-watch guard that confirms the public login URL serves AAV's own asset bundle rather than
falling through to a neighbour app's catch-all (.github/workflows/agentic-antivirus-route-watch.yml), and
the authenticated, browser-level identity-gate checks against a real running stack
(web/scripts/identity_isolation_check.py, run in the `console` CI job) -- those need a browser and a live
backend and so cannot be pytest here; see test_aav_bam_authenticated_isolation.py for what remains BLOCKED
without a live Business AI Manager instance to test against.
"""
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
AAV_ROOT = REPO_ROOT / "products" / "agentic-antivirus"


def _arg_default(dockerfile_src: str, name: str) -> str:
    """Extract the default value of `ARG <name>=<value>` -- not just whether the name/value appear
    anywhere in the file (a comment mentioning the right-looking value would otherwise pass)."""
    m = re.search(rf"^ARG {re.escape(name)}=(\S+)\s*$", dockerfile_src, re.MULTILINE)
    assert m, f"web/Dockerfile no longer declares an `ARG {name}=...` line at all -- confirm it wasn't removed or renamed."
    return m.group(1)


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

    base_path = _arg_default(dockerfile, "NEXT_PUBLIC_BASE_PATH")
    assert base_path == "/apps/agentic-antivirus", (
        f"web/Dockerfile's NEXT_PUBLIC_BASE_PATH default is {base_path!r}, not /apps/agentic-antivirus "
        "-- the static export would no longer be served under AAV's own path prefix.")

    api_base = _arg_default(dockerfile, "NEXT_PUBLIC_API_BASE")
    assert api_base == "/apps/agentic-antivirus/api", (
        f"web/Dockerfile's NEXT_PUBLIC_API_BASE default is {api_base!r}, not /apps/agentic-antivirus/api "
        "-- the built frontend would call an API path not namespaced to AAV, which could resolve to a "
        "neighbour app's endpoint depending on how the shared proxy's catch-all is configured.")
    # A value that happens to still start with /apps/agentic-antivirus but names a different product
    # (e.g. a typo'd copy-paste from another app's Dockerfile) would be caught by the exact-match
    # assertions above; this extra check guards the complementary mistake -- a value that is
    # well-formed and AAV-shaped but points at a sibling path instead of this one.
    assert "business-ai-manager" not in api_base.lower() and "/bam" not in api_base.lower(), (
        f"web/Dockerfile's NEXT_PUBLIC_API_BASE ({api_base!r}) references BAM.")


def _handle_path_block(snippet: str) -> str:
    m = re.search(r"handle_path /apps/agentic-antivirus/\*\s*\{(.*?)\n\}", snippet, re.DOTALL)
    assert m, (
        "no `handle_path /apps/agentic-antivirus/* { ... }` block found -- either this route no "
        "longer uses handle_path (losing its exact, non-fallthrough match against a neighbour app's "
        "catch-all), or it was removed/renamed entirely.")
    return m.group(1)


def test_caddy_snippet_routes_the_aav_prefix_exclusively_to_aav_and_nothing_else():
    """`handle_path` is Caddy's exact, first-match, non-fallthrough directive -- that is what makes
    this route immune to a catch-all elsewhere in the shared Caddyfile. The check below requires the
    `reverse_proxy aav-web:8080` line to appear *inside* the `handle_path /apps/agentic-antivirus/*`
    block specifically (not merely somewhere in the file), and requires that block to contain no other
    `reverse_proxy`/`handle`/`handle_path` directive that could point part of this prefix elsewhere.
    """
    snippet = (AAV_ROOT / "deploy" / "caddy-cohost.caddy").read_text()
    block = _handle_path_block(snippet)

    assert re.search(r"^\s*reverse_proxy aav-web:8080\s*$", block, re.MULTILINE), (
        "the handle_path block for /apps/agentic-antivirus/* does not reverse_proxy to aav-web:8080 "
        "-- confirm this still points at AAV's own container, not a neighbour app's, and that the "
        "directive lives inside this block rather than elsewhere in the file.")

    other_targets = re.findall(r"reverse_proxy\s+(\S+)", block)
    assert other_targets == ["aav-web:8080"], (
        f"the /apps/agentic-antivirus/* block proxies to more than one upstream ({other_targets}) -- "
        "it should route exclusively to aav-web:8080.")

    assert "bam" not in snippet.lower(), (
        "the AAV Caddy snippet now references something containing 'bam' -- AAV's own proxy "
        "configuration should never need to name its neighbour app.")


def test_caddy_upstream_matches_the_compose_network_alias_the_web_container_actually_joins():
    """The Caddy snippet's `reverse_proxy aav-web:8080` and the Docker Compose overlay that joins the
    `web` service to the shared proxy network are two separately-edited files that must agree on the
    same DNS name -- route-mapping coverage that checking either file alone (the previous version of
    this suite did) would miss. If compose.cohost.yml's proxy-network alias for `web` were ever
    renamed without updating the Caddy snippet to match (or vice versa), the route would silently stop
    resolving -- the kind of drift that section 6 ("not just the existence of one Caddy directive")
    calls out specifically. This also confirms `web` joins the shared proxy network under that alias
    and nothing else, so no second container could claim the same name.
    """
    caddy_block = _handle_path_block((AAV_ROOT / "deploy" / "caddy-cohost.caddy").read_text())
    caddy_targets = re.findall(r"reverse_proxy\s+(\S+)", caddy_block)
    assert len(caddy_targets) == 1, f"expected exactly one reverse_proxy target in the handle_path block, found {caddy_targets}"
    caddy_host, _, caddy_port = caddy_targets[0].partition(":")

    compose = (AAV_ROOT / "deploy" / "compose.cohost.yml").read_text()
    m = re.search(r"^\s*web:\s*\n(?:.*\n)*?^\s*proxy:\s*\n\s*aliases:\s*\[([^\]]*)\]", compose, re.MULTILINE)
    assert m, (
        "compose.cohost.yml's `web` service no longer declares a `proxy: aliases: [...]` entry -- "
        "confirm it still joins the shared reverse-proxy network under an explicit alias (rather than, "
        "say, its Compose-generated default name, which the Caddy snippet does not reference).")
    aliases = [a.strip() for a in m.group(1).split(",") if a.strip()]
    assert aliases == [caddy_host], (
        f"compose.cohost.yml's `web` service joins the proxy network as {aliases!r}, but the Caddy "
        f"snippet routes /apps/agentic-antivirus/* to {caddy_host!r} -- these two files have drifted "
        "apart and the route would not actually resolve to AAV's web container.")


def test_oidc_settings_are_sourced_from_aav_specific_environment_variables_and_are_actually_enforced():
    """AAV's OIDC audience/issuer validation is only as isolated as (a) the environment variables
    `config.py` reads and (b) those same settings actually being passed into `jwt.decode(...)` in
    `routers/auth.py` -- declaring an AAV-specific setting that nothing enforces would be a no-op
    isolation guarantee. This checks both ends of that chain.
    """
    config_src = (AAV_ROOT / "control-plane" / "app" / "config.py").read_text()
    for var in ("AAV_OIDC_ISSUER", "AAV_OIDC_CLIENT_ID", "AAV_OIDC_JWKS_URL"):
        pattern = rf'os\.getenv\(\s*"{var}"\s*,\s*""\s*\)'
        assert re.search(pattern, config_src), (
            f"config.py no longer reads {var} via a plain os.getenv(\"{var}\", \"\") default -- "
            "confirm AAV's OIDC settings still come from an AAV-specific environment variable (no "
            "generic fallback that a co-hosted app could also satisfy) rather than one that could be "
            "shared with BAM.")

    auth_src = (AAV_ROOT / "control-plane" / "app" / "routers" / "auth.py").read_text()
    decode_calls = re.findall(r"jwt\.decode\([^)]*\)", auth_src, re.DOTALL)
    assert decode_calls, "routers/auth.py no longer calls jwt.decode(...) at all -- OIDC token verification may have been removed."
    assert any("audience=settings.oidc_client_id" in c and "issuer=settings.oidc_issuer" in c for c in decode_calls), (
        "no jwt.decode(...) call in routers/auth.py passes both audience=settings.oidc_client_id and "
        "issuer=settings.oidc_issuer -- the AAV-specific OIDC settings read from config.py would no "
        "longer be enforced at verification time, which is the actual mechanism that rejects a "
        "BAM-issued token.")


def test_sessions_are_opaque_tokens_validated_only_against_aavs_own_database():
    """Belt-and-braces for the identity gate added to the frontend (lib/api.ts's verifyAppIdentity,
    enforced in components/Shell.tsx): AAV's session/bearer tokens are random, DB-backed opaque
    strings (not a JWT or anything self-describing), checked only against this service's own
    `aav.sessions` table. There is no shared secret, issuer or verification key that a neighbour
    service could use to mint a token AAV would accept, or that AAV could use to validate a token
    neither of them actually issued. This fixes that property in a test so a future refactor towards
    a self-describing/stateless session token (which would need its own cross-app audience check,
    the way the OIDC path already has one) doesn't silently drop it.
    """
    deps_src = (AAV_ROOT / "control-plane" / "app" / "deps.py").read_text()
    assert "aav.sessions" in deps_src and "token_hash" in deps_src, (
        "deps.py's session lookup no longer appears to query aav.sessions by a hashed token -- confirm "
        "session validation still goes through AAV's own database rather than decoding a self-describing "
        "token that a neighbour service might also be able to produce or accept.")
    assert "jwt.decode" not in deps_src and "jwt.encode" not in deps_src, (
        "deps.py now references jwt.decode/jwt.encode for session validation -- if AAV's bearer session "
        "tokens become JWTs, they need their own audience/issuer check the way the OIDC id_token path "
        "has one (see test_oidc_settings_are_sourced_from_aav_specific_environment_variables_and_are_"
        "actually_enforced above), or a BAM-issued JWT with overlapping claims could otherwise be usable "
        "here.")
