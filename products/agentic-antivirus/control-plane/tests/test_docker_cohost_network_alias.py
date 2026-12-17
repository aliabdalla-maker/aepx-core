"""Runtime proof, against a real Docker Engine, that the AAV/BAM co-host network
topology behaves the way `_cohost_config_validators.py` and `test_aav_bam_config_mutations.py`
already prove *statically* about ``deploy/caddy-cohost.caddy`` / ``deploy/compose.cohost.yml``.

Those two files check the *text* of the Caddy/Compose configuration: that exactly one
container network alias matches the Caddy upstream name, that the shared network is the
real external one, and so on. They do not -- cannot -- prove anything about what a real
Docker Engine actually does when containers are wired up that way. This file closes that
gap for the single property that matters most operationally: the co-host's whole
isolation design rests on each application being reachable *only* under its own network
alias on the shared external proxy network (``aav-web`` for this app; see
``deploy/compose.cohost.yml``'s ``networks.proxy.aliases`` and the matching
``reverse_proxy aav-web:8080`` in ``deploy/caddy-cohost.caddy``). If that assumption about
Docker's own network-alias/embedded-DNS behaviour were ever wrong, every static check above
it would be validating the wrong thing.

Concretely, this proves three things end to end, using real containers on a real
user-defined Docker network (the same primitive ``compose.cohost.yml``'s ``proxy`` network
is):

1. A container that holds the ``aav-web`` alias is reachable under that name, and a
   neighbour under its own distinct alias is reachable under its own name -- the intended,
   healthy topology.
2. If the alias is dropped or renamed (the real-world consequence of config drift between
   Caddy's upstream name and Compose's alias), the name fails to resolve at all -- the
   infrastructure fails *closed*, it does not silently serve the wrong container.
3. If a second ("decoy") container claims the *same* alias -- the real-world consequence of
   the "additional alias introduced" mutation covered statically in
   ``test_aav_bam_config_mutations.py`` -- Docker's embedded DNS genuinely round-robins
   between the legitimate container and the decoy. Traffic meant for this app's ``aav-web``
   is demonstrably, nondeterministically served by the wrong container. This is the sharpest
   possible evidence for why that mutation is rejected statically: it is not a theoretical
   config smell, it is a live routing hijack.

No image is pulled from any registry: the throwaway test container is a ~1MB static
binary built ``FROM scratch`` and compiled locally by this file's own fixture, so the test
runs the same way in an environment with no container-registry egress as in one with full
internet access, and never depends on a third-party image staying available.

Skips (rather than fails) if no Docker daemon is reachable or if `gcc` is unavailable, in
the same spirit as the existing ``@pytest.mark.skip(reason=_NO_BAM_INSTANCE)`` tests
elsewhere in this directory: this proves something true about real infrastructure, but it
is not something every environment running this test suite is guaranteed to have.
"""
from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

FIXTURES_DIR = Path(__file__).parent / "docker_fixtures"
TOOL_SRC = FIXTURES_DIR / "nettest_tool.c"
IMAGE_TAG = "aav-cohost-nettest:pytest"


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        subprocess.run(
            ["docker", "info"], capture_output=True, timeout=10, check=True
        )
    except Exception:
        return False
    return True


pytestmark = pytest.mark.skipif(
    not _docker_available() or shutil.which("gcc") is None,
    reason="requires a reachable Docker daemon and a C compiler (gcc) to build the "
    "throwaway, registry-free test container",
)


def _run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30, **kw)


@pytest.fixture(scope="module")
def nettest_image(tmp_path_factory):
    """Compile the tiny test binary locally and build it into a `FROM scratch` image.
    No registry pull: the build context is just this one static binary plus a one-line
    Dockerfile, so this works identically whether or not the environment can reach
    Docker Hub or any other registry."""
    build_dir = tmp_path_factory.mktemp("aav-nettest-build")
    binary_path = build_dir / "nettest_tool"
    compile_result = subprocess.run(
        ["gcc", "-O2", "-static", "-o", str(binary_path), str(TOOL_SRC)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert compile_result.returncode == 0, (
        f"failed to compile the test fixture binary:\n{compile_result.stderr}"
    )
    shutil.copy(FIXTURES_DIR / "Dockerfile", build_dir / "Dockerfile")

    build = _run(["docker", "build", "-q", "-t", IMAGE_TAG, str(build_dir)])
    assert build.returncode == 0, f"docker build failed:\n{build.stderr}"
    yield IMAGE_TAG
    _run(["docker", "image", "rm", "-f", IMAGE_TAG])


@pytest.fixture
def proxy_network():
    name = f"aav-cohost-test-{uuid.uuid4().hex[:10]}"
    created = _run(["docker", "network", "create", name])
    assert created.returncode == 0, f"docker network create failed:\n{created.stderr}"
    yield name
    _run(["docker", "network", "rm", name])


def _start(image, network, name, alias, content):
    result = _run(
        [
            "docker", "run", "-d", "--rm",
            "--name", name,
            "--network", network,
            "--network-alias", alias,
            "-e", f"CONTENT={content}",
            image, "serve", "8080",
        ]
    )
    assert result.returncode == 0, f"docker run failed for {name}:\n{result.stderr}"


def _stop(*names):
    _run(["docker", "rm", "-f", *names])


def _fetch(image, network, hostname, port=8080):
    """Runs the client mode of the same image on the given network and returns
    (ok, stdout) -- ok is True only for a clean 'FETCH-OK ...' line."""
    result = _run(
        ["docker", "run", "--rm", "--network", network, image, "fetch", hostname, str(port)]
    )
    out = result.stdout.strip()
    return out.startswith("FETCH-OK"), out


def test_container_under_its_own_alias_is_reachable_by_that_name(nettest_image, proxy_network):
    """The healthy topology: this app's container holds the 'aav-web' alias (matching
    compose.cohost.yml) and a neighbour holds its own, distinct alias -- both reachable
    only under their own name, exactly as the static Caddy/Compose validators assume."""
    _start(nettest_image, proxy_network, "aav-web-legit", "aav-web", "AAV-OWN-CONTENT")
    _start(nettest_image, proxy_network, "bam-web-legit", "bam-web", "BAM-OWN-CONTENT")
    try:
        ok, out = _fetch(nettest_image, proxy_network, "aav-web")
        assert ok and "AAV-OWN-CONTENT" in out, out

        ok, out = _fetch(nettest_image, proxy_network, "bam-web")
        assert ok and "BAM-OWN-CONTENT" in out, out
    finally:
        _stop("aav-web-legit", "bam-web-legit")


def test_alias_drift_fails_closed_rather_than_silently_misrouting(nettest_image, proxy_network):
    """Real-infrastructure counterpart to test_mutation_compose_web_alias_renamed_is_rejected:
    if the container never claims 'aav-web' (e.g. the alias was renamed in Compose but
    Caddy's upstream name was not updated to match), the name simply fails to resolve.
    The co-host setup fails loudly/closed here, it does not fall through to some other
    container."""
    _start(nettest_image, proxy_network, "aav-web-misnamed", "aav-web-wrong", "AAV-OWN-CONTENT")
    try:
        ok, out = _fetch(nettest_image, proxy_network, "aav-web")
        assert not ok
        assert "FETCH-FAILED" in out
    finally:
        _stop("aav-web-misnamed")


def test_duplicate_alias_causes_real_nondeterministic_cross_app_routing(nettest_image, proxy_network):
    """Real-infrastructure counterpart to test_mutation_unexpected_additional_alias_is_rejected:
    proves, against the actual Docker Engine, that a second container claiming the same
    'aav-web' alias is not a cosmetic config smell -- traffic addressed to this app's own
    alias is genuinely, nondeterministically served by the decoy container some of the
    time. This is why the static validator insists on exactly one alias."""
    _start(nettest_image, proxy_network, "aav-web-real", "aav-web", "AAV-OWN-CONTENT")
    _start(nettest_image, proxy_network, "aav-web-decoy", "aav-web", "DECOY-CONTENT")
    try:
        seen = set()
        for _ in range(20):
            ok, out = _fetch(nettest_image, proxy_network, "aav-web")
            assert ok, out
            if "AAV-OWN-CONTENT" in out:
                seen.add("legit")
            elif "DECOY-CONTENT" in out:
                seen.add("decoy")
        assert seen == {"legit", "decoy"}, (
            "expected requests for the 'aav-web' alias to be served by both the "
            f"legitimate and the decoy container across repeated attempts; saw only {seen}. "
            "(If this ever shows only {'legit'}, treat it as Docker's embedded DNS "
            "behaviour having changed, not as this being safe -- a second container was "
            "still able to claim the production alias.)"
        )
    finally:
        _stop("aav-web-real", "aav-web-decoy")
