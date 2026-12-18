#!/usr/bin/env bash
# Encrypted logical backup. A successful exit means both the local encrypted backup and
# the OCI Object Storage copy were written and the remote bytes were downloaded and verified.
set -Eeuo pipefail
cd "${AAV_COMPOSE_DIR:-$(dirname "$0")}"
OUT=${AAV_BACKUP_DIR:-/var/backups/aav}
install -d -m 700 "$OUT"

PASS_FILE=${AAV_BACKUP_PASSPHRASE_FILE:-}
if [ -z "$PASS_FILE" ] || [[ "$PASS_FILE" != /* ]] || [ -L "$PASS_FILE" ] || [ ! -f "$PASS_FILE" ] || [ ! -s "$PASS_FILE" ] || [ ! -r "$PASS_FILE" ]; then
  echo "STOP: AAV_BACKUP_PASSPHRASE_FILE must be a non-empty readable regular file, not a symlink." >&2
  exit 4
fi
read -r PASS_UID PASS_MODE < <(stat -c '%u %a' -- "$PASS_FILE")
if [ "$PASS_UID" != "0" ] || (( 8#$PASS_MODE & 077 )); then
  echo "STOP: backup passphrase file must be root-owned and have no group/world permissions (use chmod 600)." >&2
  exit 4
fi

# Off-VM storage is mandatory for a successful backup. A local-only copy is not a
# production recovery point if this VM or its boot volume is lost.
for name in AAV_OBJECT_STORE_ENDPOINT AAV_OBJECT_STORE_REGION AAV_OBJECT_STORE_BUCKET AAV_OBJECT_STORE_ACCESS_KEY AAV_OBJECT_STORE_SECRET_KEY; do
  if [ -z "${!name:-}" ]; then
    echo "STOP: $name is required; refusing to report a local-only backup as successful." >&2
    exit 5
  fi
done

STAMP="$(date -u +%Y%m%dT%H%M%SZ)-$-${RANDOM}"
NAME="aav-$STAMP.dump.enc"
FINAL="$OUT/$NAME"
TMP=$(mktemp "$OUT/.aav-$STAMP.XXXXXX")
REMOTE=$(mktemp "$OUT/.aav-remote-$STAMP.XXXXXX")
cleanup() { rm -f "$TMP" "$REMOTE"; }
trap cleanup EXIT INT TERM

# pipefail ensures pg_dump or encryption failure cannot leave a successful-looking backup.
docker compose exec -T postgres pg_dump -U aav_owner -d aav --format=custom \
  | openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -salt -pass "file:$PASS_FILE" > "$TMP"
[ -s "$TMP" ] || { echo "STOP: encrypted backup is empty." >&2; exit 6; }
sha256sum "$TMP" > "$TMP.sha256"
mv "$TMP" "$FINAL"
mv "$TMP.sha256" "$FINAL.sha256"
chmod 600 "$FINAL" "$FINAL.sha256"

# Upload the encrypted bytes, then fetch the exact object back and compare it byte-for-byte.
# Any upload, retrieval or integrity failure is fatal. Keep the local encrypted copy for
# manual recovery, but do not prune old backups or claim success.
if ! docker compose exec -T control-plane python -m app.admin store-backup "$NAME" < "$FINAL"; then
  echo "STOP: OCI Object Storage upload failed; local encrypted copy retained at $FINAL." >&2
  exit 7
fi
if ! docker compose exec -T control-plane python -m app.admin fetch-backup "$NAME" > "$REMOTE"; then
  echo "STOP: OCI Object Storage verification download failed; local copy retained at $FINAL." >&2
  exit 8
fi
if ! cmp -s "$FINAL" "$REMOTE"; then
  echo "STOP: OCI Object Storage bytes do not match local backup; local copy retained at $FINAL." >&2
  exit 9
fi
LOCAL_SHA=$(sha256sum "$FINAL" | awk '{print $1}')
REMOTE_SHA=$(sha256sum "$REMOTE" | awk '{print $1}')
[ "$LOCAL_SHA" = "$REMOTE_SHA" ] || { echo "STOP: remote checksum mismatch." >&2; exit 10; }

# Retention is applied only after remote verification has succeeded.
ls -1t "$OUT"/aav-*.dump.enc | tail -n +15 | while IFS= read -r old; do
  rm -f -- "$old" "$old.sha256"
done
echo "BACKUP VERIFIED: local=$FINAL bucket=$AAV_OBJECT_STORE_BUCKET sha256=$LOCAL_SHA"
