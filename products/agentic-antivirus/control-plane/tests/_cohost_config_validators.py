"""Pure, dependency-free validation functions for the AAV/BAM co-host Caddy + Docker Compose
configuration (deploy/caddy-cohost.caddy, deploy/compose.cohost.yml).

Why this module exists: test_aav_bam_isolation.py originally asserted directly against the two
real config files on disk. That only proves today's checked-in files are correct -- it says
nothing about whether the *checks themselves* would actually catch a future change that breaks
isolation (a weakened regex, an assertion that was accidentally checking the wrong group, etc).
test_aav_bam_config_mutations.py proves the checks have teeth by feeding each validator here a
deliberately broken in-memory copy of the config and asserting it is rejected, alongside the real
files (which must still pass). Every function below takes config *text* (never a path, never the
real files) and raises ConfigValidationError with a human-readable reason on failure, or returns
None on success -- so both the "does today's file pass" tests and the "does a broken file fail"
tests call the exact same code, instead of one duplicating the other's regexes by hand.
"""
from __future__ import annotations

import re


class ConfigValidationError(AssertionError):
    """Raised by a validator below when the configuration it was given is unsafe. Subclasses
    AssertionError so a validator can be used directly as a pytest assertion helper (assert-raises)
    without needing a separate exception type for callers that already expect AssertionError."""


def handle_path_block(caddy_src: str) -> str:
    """The body of `handle_path /apps/agentic-antivirus/* { ... }`. Raises if that block is missing
    entirely -- either the route was removed, or it was changed to a different (fall-through-prone)
    directive such as a bare `handle` or `route`, which would no longer be Caddy's exact, first-match,
    non-fallthrough directive that makes this route immune to a neighbour app's catch-all."""
    m = re.search(r"handle_path /apps/agentic-antivirus/\*\s*\{(.*?)\n\}", caddy_src, re.DOTALL)
    if not m:
        raise ConfigValidationError(
            "no `handle_path /apps/agentic-antivirus/* { ... }` block found -- either this route no "
            "longer uses handle_path (losing its exact, non-fallthrough match against a neighbour "
            "app's catch-all), or it was removed/renamed entirely.")
    return m.group(1)


def reverse_proxy_targets(block: str) -> list[str]:
    """Every `reverse_proxy <upstream>` target named inside a config fragment, in order."""
    return re.findall(r"reverse_proxy\s+(\S+)", block)


def validate_caddy_snippet(caddy_src: str) -> None:
    """The whole AAV Caddy snippet: a handle_path block exists, it proxies to exactly one upstream,
    that upstream is aav-web:8080, and nothing in the file references BAM by name."""
    block = handle_path_block(caddy_src)

    targets = reverse_proxy_targets(block)
    if targets != ["aav-web:8080"]:
        raise ConfigValidationError(
            f"the /apps/agentic-antivirus/* handle_path block's reverse_proxy target(s) are "
            f"{targets!r}, not exactly ['aav-web:8080'] -- either it now points at a different "
            "upstream, a second reverse_proxy/handle directive was added inside the block (which "
            "could route part of this prefix elsewhere), or the directive was removed.")

    if "bam" in caddy_src.lower():
        raise ConfigValidationError(
            "the AAV Caddy snippet now references something containing 'bam' -- AAV's own proxy "
            "configuration should never need to name its neighbour app.")


def compose_web_proxy_aliases(compose_src: str) -> list[str]:
    """The `web` service's `proxy: aliases: [...]` list in the cohost Compose overlay. Raises if the
    `web` service no longer declares that alias entry at all (e.g. it was dropped so `web` would only
    join the shared proxy network under Compose's auto-generated default name, which the Caddy
    snippet does not and should not reference)."""
    m = re.search(r"^\s*web:\s*\n(?:.*\n)*?^\s*proxy:\s*\n\s*aliases:\s*\[([^\]]*)\]", compose_src, re.MULTILINE)
    if not m:
        raise ConfigValidationError(
            "compose.cohost.yml's `web` service no longer declares a `proxy: aliases: [...]` entry "
            "-- confirm it still joins the shared reverse-proxy network under an explicit alias.")
    return [a.strip() for a in m.group(1).split(",") if a.strip()]


def validate_route_alignment(caddy_src: str, compose_src: str) -> None:
    """The Caddy snippet's reverse_proxy host and the Compose overlay's proxy-network alias for `web`
    are two separately-edited files that must name the exact same DNS name, and `web` must join the
    proxy network under that one name and no other (an unexpected extra alias would not break this
    particular route, but would mean an unreviewed second name is reachable as `web` on the proxy
    network, which is exactly the kind of silent drift this guards against)."""
    caddy_targets = reverse_proxy_targets(handle_path_block(caddy_src))
    if len(caddy_targets) != 1:
        raise ConfigValidationError(
            f"expected exactly one reverse_proxy target in the handle_path block, found {caddy_targets!r}")
    caddy_host = caddy_targets[0].partition(":")[0]

    aliases = compose_web_proxy_aliases(compose_src)
    if aliases != [caddy_host]:
        raise ConfigValidationError(
            f"compose.cohost.yml's `web` service joins the proxy network as {aliases!r}, but the "
            f"Caddy snippet routes /apps/agentic-antivirus/* to {caddy_host!r} -- these two files "
            "have drifted apart (or `web` now has an unexpected additional alias) and the route "
            "would not resolve to exactly the container the Caddy snippet intends.")


def validate_proxy_network_declared(compose_src: str) -> None:
    """The cohost overlay must declare `proxy` as an *external* Docker network, required/sourced from
    the `AAV_PROXY_NETWORK` environment variable with no silent default -- i.e. Compose refuses to
    start rather than quietly creating a new, private `proxy` network that `web` would join alone,
    unreachable from the host's real reverse proxy (a failure mode that looks fine locally but means
    the route silently 404s/502s in production, and would not be caught by validate_route_alignment
    above, which only checks the alias name, not whether the network is the shared external one)."""
    m = re.search(r"^networks:\s*\n\s*proxy:\s*\n((?:^\s+\S.*\n?)*)", compose_src, re.MULTILINE)
    if not m:
        raise ConfigValidationError(
            "compose.cohost.yml no longer declares a top-level `networks: proxy: ...` block at all.")
    block = m.group(1)
    if not re.search(r"^\s*external:\s*true\s*$", block, re.MULTILINE):
        raise ConfigValidationError(
            "compose.cohost.yml's `proxy` network is not declared `external: true` -- without this, "
            "Compose would create its own private network instead of joining the host's existing "
            "reverse-proxy network, and `web` would be unreachable from the real Caddy instance.")
    if not re.search(r"^\s*name:\s*\$\{AAV_PROXY_NETWORK(?::\?[^}]*)?\}\s*$", block, re.MULTILINE):
        raise ConfigValidationError(
            "compose.cohost.yml's `proxy` network no longer names itself from the AAV_PROXY_NETWORK "
            "environment variable -- confirm the shared network name is still externally configured "
            "rather than hardcoded or silently defaulted.")
    if not re.search(r"\$\{AAV_PROXY_NETWORK:\?\S", block):
        raise ConfigValidationError(
            "compose.cohost.yml's `${AAV_PROXY_NETWORK:?...}` no longer has a Compose "
            "required-variable guard (the `:?...` part) -- without it, an unset AAV_PROXY_NETWORK "
            "would silently resolve to an empty/wrong network name instead of refusing to start.")


def validate_cohost_config(caddy_src: str, compose_src: str) -> None:
    """Everything above, run together -- the single entry point a test (or a future CI pre-deploy
    check) should call to confirm the co-host routing configuration is safe as a whole."""
    validate_caddy_snippet(caddy_src)
    validate_route_alignment(caddy_src, compose_src)
    validate_proxy_network_declared(compose_src)
