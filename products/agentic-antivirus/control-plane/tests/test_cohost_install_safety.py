"""Safety regression tests for the co-host production installer."""
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
INSTALLER = REPO_ROOT / "products" / "agentic-antivirus" / "deploy" / "cohost-install.sh"


def test_cohost_installer_requires_a_readable_backup_passphrase_before_migration():
    source = INSTALLER.read_text()
    guard = source.index('if [ -z "${AAV_BACKUP_PASSPHRASE_FILE:-}" ]')
    backup = source.index("./backup.sh", guard)
    migration = source.index("< migrate.sh", backup)

    assert '|| [ ! -s "${AAV_BACKUP_PASSPHRASE_FILE}" ]' in source[guard:backup]
    assert '|| [ ! -r "${AAV_BACKUP_PASSPHRASE_FILE}" ]' in source[guard:backup]
    assert "refusing to migrate without a pre-migration backup" in source[guard:backup]
    assert guard < backup < migration
    assert "no pre-migration backup taken" not in source


def test_cohost_installer_stops_when_compose_guard_fails():
    source = INSTALLER.read_text()
    guard = source.index("python3 guard.py >/dev/null")
    postgres_start = source.index("$DC up -d postgres")
    assert guard < postgres_start
    assert "python3 guard.py >/dev/null 2>&1 ||" not in source
