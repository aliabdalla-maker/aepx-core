"""Regression tests for deploy/preflight.sh against a mocked OCI CLI (no live tenancy needed).

Why this file exists: preflight.sh's only test coverage before this file was `bash -n` (syntax
only) and a manual read of the script. Neither proves the script actually inventories a nested
compartment tree correctly, counts every non-terminated volume state, spans every availability
domain, or -- the single most important property, since this is the exact defect PR #493 fixes --
stops instead of silently reporting "0 resources in use" when a real OCI API call fails. This file
runs the real `preflight.sh` (via `bash`) against a fake `oci` binary
(oci_preflight_fixtures/mock_oci.py) that returns canned, hand-built scenario data, so every
property below is proven against the script's actual control flow, not re-described in English.

Nothing here touches a real OCI tenancy, a real OCI API, or costs anything: the fake `oci` on PATH
never makes a network call. The final guard.py step validates the repository's real Compose files
and needs Docker. Only success-path tests that reach that step are skipped without Docker;
fail-closed tests exit earlier and always run.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
AAV_ROOT = REPO_ROOT / "products" / "agentic-antivirus"
DEPLOY_DIR = AAV_ROOT / "deploy"
PREFLIGHT = DEPLOY_DIR / "preflight.sh"
MOCK_OCI_PY = Path(__file__).resolve().parent / "oci_preflight_fixtures" / "mock_oci.py"

TENANCY = "ocid1.tenancy.oc1..aaaaaaaatenancyroot"
TARGET_COMPARTMENT = "ocid1.compartment.oc1..aaaaaaaatargetcomp"
CHILD_A = "ocid1.compartment.oc1..aaaaaaaachilda"
CHILD_B = "ocid1.compartment.oc1..aaaaaaaachildb"
INACTIVE_CHILD = "ocid1.compartment.oc1..aaaaaaaadeletedchild"
REGION = "uk-london-1"
AD1 = "abcd:UK-LONDON-1-AD-1"
AD2 = "abcd:UK-LONDON-1-AD-2"
OBJECT_STORE_BUCKET = "aav-backups-bucket"
OBJECT_STORE_NAMESPACE = "axquporirqz"


def _docker_available() -> bool:
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=10).returncode == 0
    except Exception:
        return False


# Only tests that reach the final guard.py / docker compose config step need Docker.
# Fail-closed scenarios exit earlier and must always run, even without a Docker daemon.
needs_docker = pytest.mark.skipif(
    not _docker_available(),
    reason="BLOCKED: this success-path scenario reaches preflight.sh's final guard.py step, "
           "which needs a reachable Docker Engine (docker compose config).",
)


def base_scenario() -> dict:
    """A scenario that, on its own, makes preflight.sh pass end to end. Every test below starts
    from a deep copy of this and mutates exactly the one thing it means to test, so a failing
    assertion always points at a single, named change rather than an untracked pile of fixture
    differences."""
    return {
        "iam.compartment.get": {TARGET_COMPARTMENT: {"id": TARGET_COMPARTMENT}},
        "iam.region-subscription.list": {"default": [{"region-name": REGION}]},
        "iam.availability-domain.list": {
            TENANCY: [{"name": AD1}, {"name": AD2}],
        },
        "compute.shape.list": {"default": [{"shape": "VM.Standard.A1.Flex"}, {"shape": "VM.Standard.E2.1.Micro"}]},
        "limits.resource-availability.get": {
            "standard-a1-core-count": {"available": 4},
            "standard-a1-memory-count": {"available": 24},
        },
        "compute.image.list": {"default": [{"display-name": "Canonical-Ubuntu-24.04-aarch64"}]},
        "iam.compartment.list": {
            "default": [
                {"id": CHILD_A, "lifecycle-state": "ACTIVE"},
                {"id": CHILD_B, "lifecycle-state": "ACTIVE"},
                {"id": INACTIVE_CHILD, "lifecycle-state": "DELETED"},
            ]
        },
        "bv.volume.list": {
            TENANCY: [], TARGET_COMPARTMENT: [], CHILD_A: [{"size-in-gbs": 10, "lifecycle-state": "AVAILABLE"}],
            CHILD_B: [{"size-in-gbs": 5, "lifecycle-state": "AVAILABLE"}],
        },
        "bv.boot-volume.list": {
            f"{TENANCY}|{AD1}": [], f"{TENANCY}|{AD2}": [],
            f"{TARGET_COMPARTMENT}|{AD1}": [], f"{TARGET_COMPARTMENT}|{AD2}": [],
            f"{CHILD_A}|{AD1}": [{"size-in-gbs": 20, "lifecycle-state": "AVAILABLE"}],
            f"{CHILD_A}|{AD2}": [],
            f"{CHILD_B}|{AD1}": [],
            f"{CHILD_B}|{AD2}": [{"size-in-gbs": 15, "lifecycle-state": "AVAILABLE"}],
        },
        "lb.load-balancer.list": {TENANCY: [], TARGET_COMPARTMENT: [], CHILD_A: [], CHILD_B: []},
        "compute.instance.list": {TENANCY: [], TARGET_COMPARTMENT: [], CHILD_A: [], CHILD_B: []},
        # Only consulted when AAV_OBJECT_STORE_BUCKET is set in the test's extra_env (see the
        # object-storage tests below) -- preflight.sh skips this check entirely otherwise.
        "os.ns.get": {"default": OBJECT_STORE_NAMESPACE},
        "os.bucket.get": {"default": {"name": OBJECT_STORE_BUCKET, "namespace": OBJECT_STORE_NAMESPACE}},
    }
    # Expected totals with this base scenario: BV = 10 + 5 = 15 GB (tenancy/target empty, inactive
    # child never queried). BOOT = 20 + 15 = 35 GB. TOTAL = 50 GB (<= 150, passes).


@pytest.fixture()
def mock_oci_path(tmp_path: Path) -> Path:
    """A `bin/oci` shim on its own tmp directory, to be prepended to PATH, that execs the fake
    CLI. A real shell shim (not a Python entry point trick) so preflight.sh's `command -v oci`
    check and every subprocess invocation behave exactly as they would against the real CLI."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "oci"
    shim.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" "{MOCK_OCI_PY}" "$@"\n')
    shim.chmod(0o755)
    return bin_dir


def run_preflight(scenario: dict, mock_oci_path: Path, tmp_path: Path, *, extra_env: dict | None = None,
                   unset_tenancy_env: bool = False):
    scenario_file = tmp_path / "scenario.json"
    scenario_file.write_text(json.dumps(scenario))
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()

    env = dict(os.environ)
    env["PATH"] = f"{mock_oci_path}:{env['PATH']}"
    env["MOCK_OCI_SCENARIO"] = str(scenario_file)
    env["AAV_EVIDENCE_DIR"] = str(evidence_dir)
    env["AAV_COMPARTMENT_OCID"] = TARGET_COMPARTMENT
    env["AAV_OCI_REGION"] = REGION
    if not unset_tenancy_env:
        env["OCI_TENANCY_OCID"] = TENANCY
    else:
        env.pop("OCI_TENANCY_OCID", None)
        env.pop("OCI_CLI_TENANCY", None)
    # guard.py (run as preflight.sh's final step) needs these to resolve a Compose config at all;
    # values are throwaway and never used for anything that connects to a real database/network.
    env.setdefault("AAV_SIGNING_KEY_PATH", str(DEPLOY_DIR / "preflight.sh"))  # any readable file
    env.setdefault("AAV_APP_DB_PASSWORD", "x" * 32)
    env.setdefault("AAV_POSTGRES_PASSWORD", "y" * 32)
    env.setdefault("AAV_PROXY_NETWORK", "mock-preflight-test-network")
    if extra_env:
        env.update(extra_env)

    return subprocess.run(["bash", str(PREFLIGHT)], cwd=DEPLOY_DIR, env=env, capture_output=True,
                           text=True, timeout=120)


# --- Happy path + totals (proves no double-counting, every compartment/AD actually reached) -----

@needs_docker
def test_happy_path_passes_and_reports_the_hand_computed_tenancy_wide_total(mock_oci_path, tmp_path):
    result = run_preflight(base_scenario(), mock_oci_path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PREFLIGHT PASSED" in result.stdout
    # block 15 GB + boot 35 GB = 50 GB, computed by hand from base_scenario()'s fixture data above.
    assert "tenancy-wide storage in uk-london-1: 50 GB (block: 15 GB, boot: 35 GB" in result.stdout


@needs_docker
def test_inactive_compartment_is_never_queried_for_resources(mock_oci_path, tmp_path):
    """DELETED-state compartments returned by iam.compartment.list must be excluded from every
    resource query, not merely from the final count. Proven here, not just asserted, by making
    the excluded compartment's volume query a simulated failure: if preflight.sh ever queried it
    (a regression reintroducing it), the whole run would abort -- it does not, so it was correctly
    skipped."""
    scenario = base_scenario()
    scenario["bv.volume.list"][INACTIVE_CHILD] = "__fail__"
    scenario["bv.boot-volume.list"][f"{INACTIVE_CHILD}|{AD1}"] = "__fail__"
    scenario["bv.boot-volume.list"][f"{INACTIVE_CHILD}|{AD2}"] = "__fail__"
    scenario["lb.load-balancer.list"][INACTIVE_CHILD] = "__fail__"
    scenario["compute.instance.list"][INACTIVE_CHILD] = "__fail__"
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PREFLIGHT PASSED" in result.stdout


@needs_docker
def test_duplicate_compartment_ids_in_the_tree_are_not_double_counted(mock_oci_path, tmp_path):
    """dict.fromkeys() in preflight.sh's compartment-id parsing is what dedupes a compartment that
    the IAM API happens to list more than once. This proves the storage total does not change
    whether or not CHILD_A appears twice in iam.compartment.list's response."""
    scenario = base_scenario()
    once = run_preflight(scenario, mock_oci_path, tmp_path)
    assert once.returncode == 0, once.stdout + once.stderr

    scenario_dup = base_scenario()
    scenario_dup["iam.compartment.list"]["default"].append({"id": CHILD_A, "lifecycle-state": "ACTIVE"})
    dup_dir = tmp_path / "dup"
    dup_dir.mkdir()
    twice = run_preflight(scenario_dup, mock_oci_path, dup_dir)
    assert twice.returncode == 0, twice.stdout + twice.stderr
    assert "tenancy-wide storage in uk-london-1: 50 GB (block: 15 GB, boot: 35 GB" in twice.stdout, (
        "the duplicate compartment entry changed the reported total -- a compartment is being "
        "queried (and counted) once per *listing*, not once per unique compartment")


@needs_docker
def test_every_non_terminated_block_volume_lifecycle_state_is_counted(mock_oci_path, tmp_path):
    """The exact defect #493 fixes: the old script counted only AVAILABLE volumes. PROVISIONING,
    RESTORING and FAULTY volumes are real, billable storage and must be counted too."""
    scenario = base_scenario()
    scenario["bv.volume.list"][CHILD_A] = [
        {"size-in-gbs": 10, "lifecycle-state": "AVAILABLE"},
        {"size-in-gbs": 7, "lifecycle-state": "PROVISIONING"},
        {"size-in-gbs": 3, "lifecycle-state": "RESTORING"},
        {"size-in-gbs": 2, "lifecycle-state": "FAULTY"},
    ]
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    # block = 10+7+3+2 (CHILD_A) + 5 (CHILD_B, unchanged) = 27; boot unchanged at 35; total 62.
    assert "block: 27 GB, boot: 35 GB" in result.stdout


@needs_docker
def test_terminated_and_terminating_volumes_are_excluded(mock_oci_path, tmp_path):
    scenario = base_scenario()
    scenario["bv.volume.list"][CHILD_A] = [
        {"size-in-gbs": 10, "lifecycle-state": "AVAILABLE"},
        {"size-in-gbs": 999, "lifecycle-state": "TERMINATED"},
        {"size-in-gbs": 999, "lifecycle-state": "TERMINATING"},
    ]
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "block: 15 GB, boot: 35 GB" in result.stdout, (
        "a TERMINATED/TERMINATING volume's size leaked into the total")


@needs_docker
def test_boot_volumes_are_summed_across_every_availability_domain(mock_oci_path, tmp_path):
    """If the script only checked one AD (the original defect), a boot volume parked in the
    *other* AD for the same compartment would silently vanish from the total."""
    scenario = base_scenario()
    scenario["bv.boot-volume.list"][f"{CHILD_A}|{AD2}"] = [{"size-in-gbs": 40, "lifecycle-state": "AVAILABLE"}]
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    # boot = 20 (CHILD_A/AD1) + 40 (CHILD_A/AD2, new) + 15 (CHILD_B/AD2) = 75; block unchanged 15; total 90.
    assert "block: 15 GB, boot: 75 GB" in result.stdout


@needs_docker
def test_an_empty_compartment_tree_still_inventories_the_tenancy_root(mock_oci_path, tmp_path):
    """Pagination/empty-response handling: iam.compartment.list returning zero child compartments
    must not crash the parser or silently skip the tenancy root itself."""
    scenario = base_scenario()
    scenario["iam.compartment.list"]["default"] = []
    scenario["bv.volume.list"][TENANCY] = [{"size-in-gbs": 8, "lifecycle-state": "AVAILABLE"}]
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "block: 8 GB, boot: 0 GB" in result.stdout


# --- Fail-closed: every single resource query that can fail must stop the whole preflight -------

@pytest.mark.parametrize("scenario_key, failing_value_path", [
    ("iam.compartment.list", None),
    ("bv.volume.list", CHILD_A),
    ("bv.boot-volume.list", f"{CHILD_A}|{AD1}"),
    ("lb.load-balancer.list", CHILD_B),
    ("compute.instance.list", CHILD_A),
    # the second availability-domain-list call (line 78, AD_JSON for the boot-volume loop) --
    # NOT the first one (line 37, deriving $AD) -- that one has its own test below, because it
    # behaves differently and asserting "STOP:" against it would be asserting something false.
])
def test_fails_closed_when_an_oci_inventory_call_fails(mock_oci_path, tmp_path, scenario_key, failing_value_path):
    """The headline regression test for this PR: every one of these calls used to be wrapped in
    `|| echo 0`, so a permission error or API outage on any of them silently became '0 resources
    in use' and the preflight reported PASSED anyway. None of them may do that any more."""
    scenario = base_scenario()
    if failing_value_path is None:
        scenario[scenario_key]["default"] = "__fail__"
    else:
        scenario[scenario_key][failing_value_path] = "__fail__"
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    assert result.returncode != 0, (
        f"preflight.sh exited 0 despite a simulated OCI failure in {scenario_key} -- "
        f"it is treating an API failure as an empty/zero inventory instead of failing closed.")
    assert "PREFLIGHT PASSED" not in result.stdout
    combined = result.stdout + result.stderr
    assert "STOP:" in combined, f"expected a 'STOP: ...' fail-closed message; got:\n{combined}"


def test_ad_lookup_failure_stops_with_an_explicit_diagnostic(mock_oci_path, tmp_path):
    """The first availability-domain lookup must fail closed with the same actionable
    diagnostic convention as the other OCI calls. A missing AD must never be treated as
    an empty value or allow shape/quota checks to continue."""
    scenario = base_scenario()
    scenario["iam.availability-domain.list"][TENANCY] = "__fail__"
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    combined = result.stdout + result.stderr
    assert result.returncode != 0, "the script must stop when OCI cannot list availability domains"
    assert "PREFLIGHT PASSED" not in result.stdout
    assert "2/7" not in result.stdout, "the script continued past the failed AD lookup"
    assert f"STOP: cannot list availability domains for {REGION}" in combined


def test_fails_closed_when_region_is_not_subscribed(mock_oci_path, tmp_path):
    scenario = base_scenario()
    scenario["iam.region-subscription.list"]["default"] = []
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    assert result.returncode != 0
    assert "not subscribed to" in (result.stdout + result.stderr)


def test_fails_closed_when_a1_flex_shape_is_not_offered(mock_oci_path, tmp_path):
    scenario = base_scenario()
    scenario["compute.shape.list"]["default"] = [{"shape": "VM.Standard.E2.1.Micro"}]
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    assert result.returncode != 0
    assert "not offered in" in (result.stdout + result.stderr)


def test_fails_closed_when_always_free_quota_is_insufficient(mock_oci_path, tmp_path):
    scenario = base_scenario()
    scenario["limits.resource-availability.get"]["standard-a1-core-count"] = {"available": 1}
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    assert result.returncode != 0
    assert "not enough Always Free A1 capacity" in (result.stdout + result.stderr)


def test_fails_closed_when_no_compatible_ubuntu_image_exists(mock_oci_path, tmp_path):
    scenario = base_scenario()
    scenario["compute.image.list"]["default"] = []
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    assert result.returncode != 0
    assert "no Ubuntu image compatible" in (result.stdout + result.stderr)


def test_fails_when_tenancy_wide_storage_exceeds_the_always_free_ceiling(mock_oci_path, tmp_path):
    scenario = base_scenario()
    scenario["bv.volume.list"][CHILD_A] = [{"size-in-gbs": 140, "lifecycle-state": "AVAILABLE"}]
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    assert result.returncode != 0
    assert "Always Free allows 200 GB total" in (result.stdout + result.stderr)


def test_fails_when_a_non_free_instance_is_running_in_any_compartment_not_only_the_target(mock_oci_path, tmp_path):
    """This is the tenancy-wide equivalent of the storage fix: a paid instance running in a
    *different* compartment than AAV_COMPARTMENT_OCID must still be caught."""
    scenario = base_scenario()
    scenario["compute.instance.list"][CHILD_B] = [
        {"display-name": "someone-elses-vm", "shape": "VM.Standard2.1",
         "lifecycle-state": "RUNNING", "shape-config": {"ocpus": 1, "memory-in-gbs": 15}}
    ]
    result = run_preflight(scenario, mock_oci_path, tmp_path)
    assert result.returncode != 0
    assert "non-Always-Free instance" in (result.stdout + result.stderr)


# --- Tenancy resolution (the other defect #493 fixes) --------------------------------------------

@needs_docker
def test_tenancy_is_resolved_from_the_oci_cli_config_file_when_no_env_var_is_set(mock_oci_path, tmp_path):
    """Covers the awk-based [profile] section parser directly, not just the env-var shortcut every
    other test in this file uses. A wrong resolution would ask the mock for data keyed to the
    wrong tenancy OCID, which has no scenario entry and is NOT the same failure mode as a real OCI
    401 -- asserting the specific success markers below rules out the script having silently
    fallen back to some other, wrong value that happened to also look like an OCID."""
    config_dir = tmp_path / "ociconfig"
    config_dir.mkdir()
    config_file = config_dir / "config"
    config_file.write_text(
        "[NOT-THIS-ONE]\n"
        "tenancy=ocid1.tenancy.oc1..wrongprofile\n"
        "\n"
        f"[DEFAULT]\n"
        f"tenancy = {TENANCY}\n"
        "user=ocid1.user.oc1..whatever\n"
        "\n"
        "[ALSO-NOT-THIS-ONE]\n"
        "tenancy=ocid1.tenancy.oc1..anotherwrongprofile\n"
    )
    result = run_preflight(
        base_scenario(), mock_oci_path, tmp_path, unset_tenancy_env=True,
        extra_env={"OCI_CLI_CONFIG_FILE": str(config_file), "OCI_CLI_PROFILE": "DEFAULT"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PREFLIGHT PASSED" in result.stdout


def test_fails_closed_when_tenancy_cannot_be_resolved_at_all(mock_oci_path, tmp_path):
    config_dir = tmp_path / "ociconfig-empty"
    config_dir.mkdir()
    config_file = config_dir / "config"
    config_file.write_text("[DEFAULT]\nuser=ocid1.user.oc1..whatever\n")  # no tenancy= line at all
    result = run_preflight(
        base_scenario(), mock_oci_path, tmp_path, unset_tenancy_env=True,
        extra_env={"OCI_CLI_CONFIG_FILE": str(config_file), "OCI_CLI_PROFILE": "DEFAULT"},
    )
    assert result.returncode != 0
    assert "cannot resolve tenancy OCID" in (result.stdout + result.stderr)


# --- Object Storage backup-bucket reachability (optional, gated on AAV_OBJECT_STORE_BUCKET) ------

@needs_docker
def test_object_storage_bucket_check_is_skipped_when_not_configured(mock_oci_path, tmp_path):
    """backup.sh only attempts an off-VM copy when AAV_OBJECT_STORE_BUCKET is set, so preflight.sh
    must not require it either -- the base scenario never sets it, and every other test in this
    file relies on that to still pass."""
    result = run_preflight(base_scenario(), mock_oci_path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "optional: skipped Object Storage bucket check" in result.stdout


@needs_docker
def test_object_storage_bucket_is_verified_when_configured(mock_oci_path, tmp_path):
    result = run_preflight(base_scenario(), mock_oci_path, tmp_path,
                            extra_env={"AAV_OBJECT_STORE_BUCKET": OBJECT_STORE_BUCKET})
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"optional: Object Storage bucket {OBJECT_STORE_BUCKET} verified in namespace {OBJECT_STORE_NAMESPACE}" \
        in result.stdout


def test_fails_closed_when_the_configured_object_storage_bucket_is_unreachable(mock_oci_path, tmp_path):
    """The exact gap this check closes: before it existed, a misconfigured or inaccessible backup
    bucket was never noticed until backup.sh's own off-VM copy step failed (logged as a WARNING,
    not a stop) -- possibly long after deployment. preflight.sh must catch this up front instead."""
    scenario = base_scenario()
    scenario["os.bucket.get"]["default"] = "__fail__"
    result = run_preflight(scenario, mock_oci_path, tmp_path,
                            extra_env={"AAV_OBJECT_STORE_BUCKET": OBJECT_STORE_BUCKET})
    assert result.returncode != 0
    assert "PREFLIGHT PASSED" not in result.stdout
    assert f"STOP: cannot access configured Object Storage bucket {OBJECT_STORE_BUCKET}" in (
        result.stdout + result.stderr)


def test_fails_closed_when_the_object_storage_namespace_cannot_be_resolved(mock_oci_path, tmp_path):
    scenario = base_scenario()
    scenario["os.ns.get"]["default"] = "__fail__"
    result = run_preflight(scenario, mock_oci_path, tmp_path,
                            extra_env={"AAV_OBJECT_STORE_BUCKET": OBJECT_STORE_BUCKET})
    assert result.returncode != 0
    assert "STOP: cannot resolve the Object Storage namespace" in (result.stdout + result.stderr)
