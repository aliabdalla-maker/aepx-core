"""Safety regression tests for the co-host production installer."""
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
INSTALLER = REPO_ROOT / "products" / "agentic-antivirus" / "deploy" / "cohost-install.sh"


def test_cohost_installer_requires_a_readable_backup_passphrase_before_migration():
    source = INSTALLER.read_text()
    guard = source.index('if [ -z "${AAV_BACKUP_PASSPHRASE_FILE:-}" ]')
    backup = source.index("./backup.sh", guard)
    migration = source.index("< migrate.sh", backup)

    assert '|| [ -L "${AAV_BACKUP_PASSPHRASE_FILE:-/nonexistent}" ]' in source[guard:backup]
    assert '|| [ ! -s "${AAV_BACKUP_PASSPHRASE_FILE:-/nonexistent}" ]' in source[guard:backup]
    assert '|| [ ! -r "${AAV_BACKUP_PASSPHRASE_FILE:-/nonexistent}" ]' in source[guard:backup]
    assert '8#$PASS_MODE & 077' in source[guard:backup]
    assert 'AAV_OBJECT_STORE_BUCKET' in source[guard:backup]
    assert "refusing to migrate without a verified off-VM backup" in source[guard:backup]
    assert guard < backup < migration
    assert "no pre-migration backup taken" not in source


def test_cohost_installer_stops_when_compose_guard_fails():
    source = INSTALLER.read_text()
    guard = source.index("python3 guard.py >/dev/null")
    postgres_start = source.index("$DC up -d postgres")
    assert guard < postgres_start
    assert "python3 guard.py >/dev/null 2>&1 ||" not in source

def test_backup_requires_root_owned_restrictive_passphrase_and_offsite_storage():
    backup = (REPO_ROOT / "products" / "agentic-antivirus" / "deploy" / "backup.sh").read_text()
    assert '[ -L "$PASS_FILE" ]' in backup
    assert '[ "$PASS_UID" != "0" ]' in backup
    assert '8#$PASS_MODE & 077' in backup
    for name in (
        "AAV_OBJECT_STORE_ENDPOINT", "AAV_OBJECT_STORE_REGION", "AAV_OBJECT_STORE_BUCKET",
        "AAV_OBJECT_STORE_ACCESS_KEY", "AAV_OBJECT_STORE_SECRET_KEY",
    ):
        assert name in backup
    assert 'python -m app.admin store-backup "$NAME"' in backup
    assert 'python -m app.admin fetch-backup "$NAME"' in backup
    assert 'cmp -s "$FINAL" "$REMOTE"' in backup
    assert "off-VM copy failed" not in backup


def test_backup_verification_happens_before_retention_pruning():
    backup = (REPO_ROOT / "products" / "agentic-antivirus" / "deploy" / "backup.sh").read_text()
    verified = backup.index('cmp -s "$FINAL" "$REMOTE"')
    retention = backup.index('ls -1t "$OUT"/aav-*.dump.enc')
    assert verified < retention
