"""Mutation tests for the AAV/BAM co-host routing configuration (deploy/caddy-cohost.caddy,
deploy/compose.cohost.yml).

test_aav_bam_isolation.py's Caddy/Compose tests assert that *today's* checked-in files pass the
validators in _cohost_config_validators.py. That alone cannot distinguish a validator with real teeth
from one that would rubber-stamp anything -- a regex that was silently loosened, or that checks the
wrong capture group, still "passes" against the one file it has ever been run against. The tests below
take the real files, apply a single, deliberate, in-memory edit that should break isolation in one
specific way, and assert the relevant validator function rejects the mutated text. Every mutation is a
plain Python string edit against text already loaded into memory; no file on disk (production
configuration included) is ever written to, and no subprocess or `docker compose` is ever invoked --
these tests only exercise the pure functions in _cohost_config_validators.py.

The seven required negative mutations (from the follow-up hardening brief) are each their own test
function below, plus one sanity check that the real, unmodified files still pass every validator (so a
mutation test can't be satisfied by validators that reject everything, mutated or not).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from _cohost_config_validators import (
    ConfigValidationError,
    validate_caddy_snippet,
    validate_cohost_config,
    validate_proxy_network_declared,
    validate_route_alignment,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
AAV_ROOT = REPO_ROOT / "products" / "agentic-antivirus"
CADDY_SRC = (AAV_ROOT / "deploy" / "caddy-cohost.caddy").read_text()
COMPOSE_SRC = (AAV_ROOT / "deploy" / "compose.cohost.yml").read_text()


def test_the_real_unmutated_configuration_passes_every_validator():
    """Baseline: if this fails, every mutation test below would be meaningless (a validator that
    rejects everything would "pass" every mutation test too). This is the control the mutations are
    compared against."""
    validate_cohost_config(CADDY_SRC, COMPOSE_SRC)  # must not raise


# --- Mutation 1: AAV Caddy route upstream changed to a BAM-like upstream -----------------------------

def test_mutation_caddy_upstream_changed_to_bam_like_target_is_rejected():
    mutated = CADDY_SRC.replace("reverse_proxy aav-web:8080", "reverse_proxy bam-web:8080")
    assert mutated != CADDY_SRC, "setup bug: the mutation did not actually change anything"
    with pytest.raises(ConfigValidationError):
        validate_caddy_snippet(mutated)
    with pytest.raises(ConfigValidationError):
        validate_route_alignment(mutated, COMPOSE_SRC)


# --- Mutation 2: the AAV handle_path route is removed ------------------------------------------------

def test_mutation_handle_path_route_removed_is_rejected():
    mutated = CADDY_SRC.replace(
        'handle_path /apps/agentic-antivirus/* {\n\trequest_body {\n\t\tmax_size 110MB\n\t}\n\treverse_proxy aav-web:8080\n}',
        '# route removed entirely')
    assert "handle_path" not in mutated, "setup bug: the handle_path block was not actually removed"
    with pytest.raises(ConfigValidationError):
        validate_caddy_snippet(mutated)
    with pytest.raises(ConfigValidationError):
        validate_route_alignment(mutated, COMPOSE_SRC)


def test_mutation_handle_path_weakened_to_a_fallthrough_handle_is_rejected():
    """A narrower version of mutation 2: the directive is renamed from `handle_path` (exact,
    non-fallthrough) to a bare `handle` (which still falls through to a later catch-all), without
    removing the block's contents. This should be rejected the same way an outright removal is,
    because the loss of handle_path's non-fallthrough guarantee is the actual security property."""
    mutated = CADDY_SRC.replace("handle_path /apps/agentic-antivirus/*", "handle /apps/agentic-antivirus/*")
    assert "handle_path" not in mutated
    with pytest.raises(ConfigValidationError):
        validate_caddy_snippet(mutated)


# --- Mutation 3: a second reverse-proxy target introduced inside the AAV route -----------------------

def test_mutation_second_reverse_proxy_target_inside_aav_route_is_rejected():
    mutated = CADDY_SRC.replace(
        "reverse_proxy aav-web:8080",
        "reverse_proxy aav-web:8080\n\treverse_proxy bam-web:8080")
    assert mutated.count("reverse_proxy") == CADDY_SRC.count("reverse_proxy") + 1
    with pytest.raises(ConfigValidationError):
        validate_caddy_snippet(mutated)


# --- Mutation 4: Compose `web` network alias changed while the Caddy upstream is left unchanged -------

def test_mutation_compose_web_alias_changed_while_caddy_upstream_unchanged_is_rejected():
    mutated = COMPOSE_SRC.replace("aliases: [aav-web]", "aliases: [aav-web-renamed]")
    assert mutated != COMPOSE_SRC, "setup bug: the mutation did not actually change anything"
    with pytest.raises(ConfigValidationError):
        validate_route_alignment(CADDY_SRC, mutated)
    # The Caddy file itself is untouched and still valid in isolation -- only the cross-file alignment
    # check can catch this drift, which is the point of this mutation.
    validate_caddy_snippet(CADDY_SRC)


# --- Mutation 5: the explicit proxy-network alias is removed -------------------------------------------

def test_mutation_explicit_proxy_network_alias_removed_is_rejected():
    mutated = COMPOSE_SRC.replace(
        "    networks:\n      default: {}\n      proxy:\n        aliases: [aav-web]\n", "    networks:\n      default: {}\n")
    assert "aliases:" not in mutated, "setup bug: the alias line was not actually removed"
    with pytest.raises(ConfigValidationError):
        validate_route_alignment(CADDY_SRC, mutated)


# --- Mutation 6: an unexpected additional proxy-network alias is introduced ----------------------------

def test_mutation_unexpected_additional_proxy_network_alias_is_rejected():
    mutated = COMPOSE_SRC.replace("aliases: [aav-web]", "aliases: [aav-web, legacy-console]")
    assert mutated != COMPOSE_SRC, "setup bug: the mutation did not actually change anything"
    with pytest.raises(ConfigValidationError):
        validate_route_alignment(CADDY_SRC, mutated)


# --- Mutation 7: the external proxy-network declaration (or its required env var) is removed -----------

def test_mutation_proxy_network_external_flag_removed_is_rejected():
    mutated = COMPOSE_SRC.replace("    external: true\n", "")
    assert "external: true" not in mutated, "setup bug: the external flag was not actually removed"
    with pytest.raises(ConfigValidationError):
        validate_proxy_network_declared(mutated)


def test_mutation_proxy_network_required_env_var_guard_removed_is_rejected():
    """The `${AAV_PROXY_NETWORK:?set AAV_PROXY_NETWORK...}` guard is replaced with a plain,
    non-required interpolation -- an unset AAV_PROXY_NETWORK would then silently resolve to an empty
    network name instead of Compose refusing to start."""
    mutated = COMPOSE_SRC.replace(
        "name: ${AAV_PROXY_NETWORK:?set AAV_PROXY_NETWORK to the reverse proxy's Docker network}",
        "name: ${AAV_PROXY_NETWORK}")
    assert ":?" not in mutated, "setup bug: the required-variable guard was not actually removed"
    with pytest.raises(ConfigValidationError):
        validate_proxy_network_declared(mutated)


def test_mutation_proxy_network_declaration_removed_entirely_is_rejected():
    """The whole `networks: proxy: ...` block is dropped (e.g. an edit that forgot Compose overlays
    don't inherit the base file's `networks:` key by default -- this overlay would then silently fall
    back to whatever `networks.proxy` the base compose.yml defines, which is not declared external and
    not the shared host network)."""
    idx = COMPOSE_SRC.index("\nnetworks:\n  proxy:")
    mutated = COMPOSE_SRC[:idx] + "\n"
    assert "\nnetworks:\n  proxy:" not in mutated, "setup bug: the top-level networks: block was not actually removed"
    with pytest.raises(ConfigValidationError):
        validate_proxy_network_declared(mutated)
