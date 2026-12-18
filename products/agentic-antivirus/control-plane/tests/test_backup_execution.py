"""Failure-injection tests for backup.sh. All Docker/Object Storage calls are mocked."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
BACKUP = REPO_ROOT / "products" / "agentic-antivirus" / "deploy" / "backup.sh"


def _harness(tmp_path: Path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    remote = tmp_path / "remote"
    remote.mkdir()
    docker = bindir / "docker"
    docker.write_text("""#!/usr/bin/env bash
set -e
if [ "$1" != "compose" ] || [ "$2" != "exec" ] || [ "$3" != "-T" ]; then exit 90; fi
if [ "$4" = "postgres" ] && [ "$5" = "pg_dump" ]; then
  printf 'FAKE-POSTGRES-DUMP\\n'
  exit 0
fi
if [ "$4" = "control-plane" ] && [ "$5" = "python" ] && [ "$6" = "-m" ] && [ "$7" = "app.admin" ]; then
  name="$9"
  if [ "$8" = "store-backup" ]; then
    if [ "${MOCK_UPLOAD_FAIL:-0}" = "1" ]; then cat >/dev/null; exit 41; fi
    cat > "${MOCK_OBJECT_STORE_DIR}/$name"
    exit 0
  fi
  if [ "$8" = "fetch-backup" ]; then
    if [ "${MOCK_FETCH_FAIL:-0}" = "1" ]; then exit 42; fi
    cat "${MOCK_OBJECT_STORE_DIR}/$name"
    if [ "${MOCK_CORRUPT_REMOTE:-0}" = "1" ]; then printf 'CORRUPTION'; fi
    exit 0
  fi
fi
exit 91
""")
    docker.chmod(0o755)
    fake_stat = bindir / "stat"
    fake_stat.write_text("""#!/bin/sh
if [ "$1" = "-c" ]; then
  printf '%s %s\\n' "${MOCK_STAT_UID:-0}" "${MOCK_STAT_MODE:-600}"
else
  exec /usr/bin/stat "$@"
fi
""")
    fake_stat.chmod(0o755)
    passfile = tmp_path / "backup.pass"
    passfile.write_text("test-only-random-passphrase")
    passfile.chmod(0o600)
    out = tmp_path / "backups"
    out.mkdir(mode=0o700)
    env = os.environ.copy()
    env.update({
        "PATH": f"{bindir}:{env.get('PATH', '')}",
        "AAV_BACKUP_PASSPHRASE_FILE": str(passfile),
        "AAV_OBJECT_STORE_ENDPOINT": "https://namespace.compat.objectstorage.uk-london-1.oraclecloud.com",
        "AAV_OBJECT_STORE_REGION": "uk-london-1",
        "AAV_OBJECT_STORE_BUCKET": "aav-test-backups",
        "AAV_OBJECT_STORE_ACCESS_KEY": "test-access-key",
        "AAV_OBJECT_STORE_SECRET_KEY": "test-secret-key",
        "AAV_BACKUP_DIR": str(out),
        "AAV_COMPOSE_DIR": str(tmp_path),
        "MOCK_OBJECT_STORE_DIR": str(remote),
    })
    return env, out, remote, passfile


def _run(env):
    return subprocess.run(["bash", str(BACKUP)], env=env, capture_output=True, text=True, timeout=30)


def test_backup_upload_and_remote_readback_are_verified(tmp_path):
    env, out, remote, _ = _harness(tmp_path)
    result = _run(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "BACKUP VERIFIED" in result.stdout
    local = list(out.glob("aav-*.dump.enc"))
    remote_files = list(remote.glob("aav-*.dump.enc"))
    assert len(local) == len(remote_files) == 1
    assert local[0].read_bytes() == remote_files[0].read_bytes()
    assert Path(str(local[0]) + ".sha256").exists()


def test_backup_fails_closed_when_object_storage_upload_fails(tmp_path):
    env, out, remote, _ = _harness(tmp_path)
    env["MOCK_UPLOAD_FAIL"] = "1"
    result = _run(env)
    assert result.returncode == 7
    assert "upload failed" in result.stderr
    assert len(list(out.glob("aav-*.dump.enc"))) == 1
    assert list(remote.iterdir()) == []


def test_backup_fails_closed_when_remote_readback_fails(tmp_path):
    env, out, remote, _ = _harness(tmp_path)
    env["MOCK_FETCH_FAIL"] = "1"
    result = _run(env)
    assert result.returncode == 8
    assert "verification download failed" in result.stderr
    assert len(list(out.glob("aav-*.dump.enc"))) == 1


def test_backup_fails_closed_when_remote_bytes_are_corrupted(tmp_path):
    env, out, remote, _ = _harness(tmp_path)
    env["MOCK_CORRUPT_REMOTE"] = "1"
    result = _run(env)
    assert result.returncode == 9
    assert "bytes do not match" in result.stderr
    assert len(list(out.glob("aav-*.dump.enc"))) == 1


def test_backup_refuses_local_only_success_without_object_storage_config(tmp_path):
    env, out, _, _ = _harness(tmp_path)
    env.pop("AAV_OBJECT_STORE_BUCKET")
    result = _run(env)
    assert result.returncode == 5
    assert "local-only backup" in result.stderr
    assert list(out.iterdir()) == []


def test_backup_rejects_symlinked_passphrase_file(tmp_path):
    env, out, _, passfile = _harness(tmp_path)
    link = tmp_path / "backup-link.pass"
    link.symlink_to(passfile)
    env["AAV_BACKUP_PASSPHRASE_FILE"] = str(link)
    result = _run(env)
    assert result.returncode == 4
    assert "not a symlink" in result.stderr
    assert list(out.iterdir()) == []

def test_backup_rejects_non_root_owned_passphrase_file(tmp_path):
    env, out, _, _ = _harness(tmp_path)
    env["MOCK_STAT_UID"] = "1001"
    result = _run(env)
    assert result.returncode == 4
    assert "root-owned" in result.stderr
    assert list(out.iterdir()) == []


def test_backup_rejects_group_or_world_readable_passphrase_file(tmp_path):
    env, out, _, _ = _harness(tmp_path)
    env["MOCK_STAT_MODE"] = "640"
    result = _run(env)
    assert result.returncode == 4
    assert "group/world permissions" in result.stderr
    assert list(out.iterdir()) == []
