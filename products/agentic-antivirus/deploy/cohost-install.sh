#!/usr/bin/env bash
# Installs or updates Agentic Antivirus beside an existing product on one VM (compose.cohost.yml).
# Run ON the VM from a checkout of aepx-core:  sudo -E products/agentic-antivirus/deploy/cohost-install.sh
# Env: AAV_PROXY_CONTAINER (default bam-caddy-1), AAV_SITE (default api.softwareequality.com).
# Safe to re-run. Every change to the shared reverse proxy is backed up, validated, and rolled back on failure.
set -euo pipefail
cd "$(dirname "$0")"
PROXY=${AAV_PROXY_CONTAINER:-bam-caddy-1}
SITE=${AAV_SITE:-api.softwareequality.com}
URL="https://$SITE/apps/agentic-antivirus"
say() { printf '\n== %s\n' "$*"; }

# Confirms the public URL is actually reaching THIS app, not falling through to whatever else shares
# the proxy (e.g. Business AI Manager's catch-all). A bare HTTP 200 is not enough: a neighbour app's
# SPA shell can return 200 for any unmatched path, so this checks for Agentic Antivirus's own asset
# path baked into the login page, plus a real /api/ready response, with a few retries for a Caddy
# reload that hasn't fully propagated yet.
verify_route() {
  local attempt code body ready
  body=$(mktemp)
  for attempt in 1 2 3 4 5; do
    code=$(curl -fsS -o "$body" -w '%{http_code}' "$URL/login/" 2>/dev/null) || code="000"
    if [ "$code" = "200" ] && grep -q 'agentic-antivirus/_next/' "$body"; then
      ready=$(curl -fsS "$URL/api/ready" 2>/dev/null) || ready=""
      if printf '%s' "$ready" | grep -q '"ready":true'; then
        rm -f "$body"
        return 0
      fi
    fi
    sleep 3
  done
  echo "  $URL/login/ did not verify as Agentic Antivirus after $attempt attempts (last: HTTP ${code:-?}, ready=${ready:-<unreachable>})." >&2
  echo "  This usually means the shared proxy is routing this path to another app -- check $CF_HOST for a" >&2
  echo "  stale, duplicated or misplaced 'handle_path /apps/agentic-antivirus/*' entry, or a reload that failed." >&2
  echo "  First 300 bytes of what was actually returned:" >&2
  head -c 300 "$body" >&2 2>/dev/null || true
  echo >&2
  rm -f "$body"
  return 1
}

say "1/6 swap (avoids the kernel killing processes when memory is short)"
if [ "$(swapon --noheadings | wc -l)" = "0" ]; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  echo "2 GB swap added"
else echo "swap already present"; fi

say "2/6 secrets in /etc/aav (mode 600, never in git)"
install -d -m 700 /etc/aav
if [ ! -f /etc/aav/aav.env ]; then
  umask 077
  cat > /etc/aav/aav.env <<EOF
AAV_POSTGRES_PASSWORD=$(openssl rand -hex 24)
AAV_APP_DB_PASSWORD=$(openssl rand -hex 24)
AAV_SIGNING_KEY_PATH=/etc/aav/signing_key.pem
# Outbound mail (account verification, password reset, invitations). Left unset on purpose -- this
# installer has no SMTP credentials to put here -- but mail delivery stays off until all of
# AAV_SMTP_HOST and AAV_MAIL_FROM are set and AAV_SMTP_PASSWORD (or AAV_SMTP_PASSWORD_FILE, preferred)
# is set if AAV_SMTP_USER is non-empty; see control-plane/app/mailer.py:configured(). Until then every
# verification/reset/invite email queues in aav.outbound_mail and is never sent (register() still
# returns 201; its "email_verification" field says "delivery_not_configured" when this is the case).
# guard.py warns (does not block) on every deploy while these stay unset.
#AAV_SMTP_HOST=
#AAV_SMTP_PORT=587
#AAV_SMTP_USER=
#AAV_SMTP_PASSWORD_FILE=
#AAV_MAIL_FROM=
# Encrypted pre-migration backup is mandatory. Create this file with a strong random passphrase,
# keep a separate copy outside this VM, chmod 600 /etc/aav/backup.pass, then uncomment:
#AAV_BACKUP_PASSPHRASE_FILE=/etc/aav/backup.pass
EOF
  echo "generated /etc/aav/aav.env (outbound mail left unconfigured -- see the comments in the file)"
else echo "keeping existing /etc/aav/aav.env"; fi
if [ ! -f /etc/aav/signing_key.pem ]; then
  openssl genpkey -algorithm ed25519 -out /etc/aav/signing_key.pem
  echo "generated Ed25519 signing key"
fi
chown 10001 /etc/aav/signing_key.pem && chmod 400 /etc/aav/signing_key.pem
set -a; . /etc/aav/aav.env; set +a

say "3/6 reverse proxy network"
docker inspect "$PROXY" >/dev/null || { echo "proxy container $PROXY not found" >&2; exit 1; }
AAV_PROXY_NETWORK=$(docker inspect "$PROXY" -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' | awk '{print $1}')
export AAV_PROXY_NETWORK
echo "proxy $PROXY on network $AAV_PROXY_NETWORK"
# Persist it in aav.env too, so later CI-driven deploy.sh runs (which only source aav.env, they never
# recompute this) still have it. Idempotent: replaces any previous line instead of duplicating it.
if [ -f /etc/aav/aav.env ]; then
  sed -i '/^AAV_PROXY_NETWORK=/d' /etc/aav/aav.env
  echo "AAV_PROXY_NETWORK=$AAV_PROXY_NETWORK" >> /etc/aav/aav.env
fi

say "4/6 back up, migrate, build and start (memory capped at about 1.1 GB, plus the optional local model)"
# guard.py validates the merged Compose stack and resource/security limits. Any failure is a hard stop;
# never turn a missing Compose CLI or a failed policy check into permission to deploy.
python3 guard.py >/dev/null
# Optional self-hosted LLM (AAV_LLM_LOCAL_MODEL, e.g. qwen2.5:1.5b) only when the VM has the memory for it.
FILES="-f compose.yml -f compose.cohost.yml"
if [ -n "${AAV_LLM_LOCAL_MODEL:-}" ]; then
  AVAIL_MB=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)
  if [ "$AVAIL_MB" -ge "${AAV_LLM_LOCAL_MIN_FREE_MB:-2500}" ]; then
    FILES="$FILES -f compose.llm.yml"; export AAV_OLLAMA_URL=http://ollama:11434
    echo "local model ${AAV_LLM_LOCAL_MODEL} enabled (${AVAIL_MB} MB available)"
  else
    echo "local model skipped: ${AVAIL_MB} MB available, need ${AAV_LLM_LOCAL_MIN_FREE_MB:-2500} MB (resize the VM within Always Free or unset AAV_LLM_LOCAL_MODEL)"
  fi
fi
DC="docker compose $FILES"
AAV_BUILD_SHA=$(git rev-parse --short=12 HEAD 2>/dev/null || echo unknown); export AAV_BUILD_SHA
echo "building $AAV_BUILD_SHA"
$DC up -d postgres
for i in $(seq 1 30); do $DC exec -T postgres pg_isready -U aav_owner -d aav >/dev/null 2>&1 && break; sleep 2; done
# Never migrate a production/co-host database without a verified encrypted off-VM backup.
if [ -z "${AAV_BACKUP_PASSPHRASE_FILE:-}" ] || [[ "${AAV_BACKUP_PASSPHRASE_FILE:-}" != /* ]] || [ -L "${AAV_BACKUP_PASSPHRASE_FILE:-/nonexistent}" ] || [ ! -f "${AAV_BACKUP_PASSPHRASE_FILE:-/nonexistent}" ] || [ ! -s "${AAV_BACKUP_PASSPHRASE_FILE:-/nonexistent}" ] || [ ! -r "${AAV_BACKUP_PASSPHRASE_FILE:-/nonexistent}" ]; then
  echo "AAV_BACKUP_PASSPHRASE_FILE must name a non-empty readable regular file, not a symlink." >&2
  exit 4
fi
read -r PASS_UID PASS_MODE < <(stat -c '%u %a' -- "$AAV_BACKUP_PASSPHRASE_FILE")
if [ "$PASS_UID" != "0" ] || (( 8#$PASS_MODE & 077 )); then
  echo "Backup passphrase file must be root-owned and have no group/world permissions (chmod 600)." >&2
  exit 4
fi
for name in AAV_OBJECT_STORE_ENDPOINT AAV_OBJECT_STORE_REGION AAV_OBJECT_STORE_BUCKET AAV_OBJECT_STORE_ACCESS_KEY AAV_OBJECT_STORE_SECRET_KEY; do
  if [ -z "${!name:-}" ]; then
    echo "$name is required; refusing to migrate without a verified off-VM backup." >&2
    exit 5
  fi
done
./backup.sh || { echo "pre-migration backup or off-VM verification failed; stopping before any schema change" >&2; exit 1; }
$DC exec -T postgres sh -s < migrate.sh
$DC up -d --build
if [ -n "${AAV_OLLAMA_URL:-}" ]; then
  $DC exec -T ollama ollama pull "$AAV_LLM_LOCAL_MODEL" || echo "model pull failed; the control plane falls back to the next provider"
fi
for i in $(seq 1 60); do
  $DC exec -T web wget -qO- http://127.0.0.1:8080/api/ready 2>/dev/null | grep -q '"ready":true' && break
  sleep 5
done
$DC exec -T web wget -qO- http://127.0.0.1:8080/api/ready | grep -q '"ready":true' \
  || { echo "control plane did not become ready; proxy left unchanged" >&2; $DC logs --tail 40 control-plane >&2; exit 1; }
echo "stack ready"
# Ship the baseline detection rules if nothing is published yet, so newly enrolled devices can scan.
$DC exec -T control-plane python -m app.admin publish-baseline || true

say "5/6 route $URL/ through $PROXY (backup, validate, roll back on failure)"
CF_HOST=$(docker inspect "$PROXY" -f '{{range .Mounts}}{{if eq .Destination "/etc/caddy/Caddyfile"}}{{.Source}}{{end}}{{end}}')
[ -n "$CF_HOST" ] && [ -f "$CF_HOST" ] || { echo "cannot find the Caddyfile mounted into $PROXY" >&2; exit 1; }
if grep -q 'handle_path /apps/agentic-antivirus/\*' "$CF_HOST"; then
  echo "route text already present in $CF_HOST; verifying it actually works before trusting it"
  if verify_route; then
    echo "verified: $URL/ is live and serving Agentic Antivirus"
  else
    echo "the route text is present but $URL/ is NOT serving Agentic Antivirus -- refusing to silently" >&2
    echo "report success. This is most likely a stale/misplaced entry left by a previous install, or" >&2
    echo "another app's deploy overwriting the shared Caddyfile after that entry was added. Inspect and" >&2
    echo "fix $CF_HOST by hand (the 'already present' text match above is not a guarantee it still works)," >&2
    echo "then rerun this script." >&2
    exit 1
  fi
else
  BK="$CF_HOST.bak-$(date +%Y%m%d-%H%M%S)"; cp -p "$CF_HOST" "$BK"; echo "backup: $BK"
  python3 - "$CF_HOST" "$SITE" caddy-cohost.caddy <<'PY'
import re, sys
path, site, snip = sys.argv[1], sys.argv[2], open(sys.argv[3]).read()
lines = open(path).read().split("\n")
body = "\n".join("\t" + l if l.strip() else l for l in snip.split("\n") if not l.startswith("#"))
for i, l in enumerate(lines):
    names = re.split(r"[,\s]+", l.strip().rstrip("{").strip())
    if l.rstrip().endswith("{") and site in names:
        lines.insert(i + 1, body.rstrip("\n"))
        open(path, "w").write("\n".join(lines))
        sys.exit(0)
sys.exit(f"site block for {site} not found")
PY
  if docker exec "$PROXY" caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 \
     && docker exec "$PROXY" caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile; then
    echo "route added and proxy reloaded; verifying it actually works before trusting it"
    if verify_route; then
      echo "verified: $URL/ is live and serving Agentic Antivirus"
    else
      cp -p "$BK" "$CF_HOST"; docker exec "$PROXY" caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile || true
      echo "the new route did not verify as working; original Caddyfile restored" >&2; exit 1
    fi
  else
    cp -p "$BK" "$CF_HOST"; docker exec "$PROXY" caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile || true
    echo "proxy rejected the change; original Caddyfile restored" >&2; exit 1
  fi
fi

say "6/6 public checks"
verify_route || { echo "public checks failed after an apparently successful install -- treat this as a failed deploy, do not assume $URL/ is live" >&2; exit 1; }
curl -fsS "$URL/api/ready"; echo
curl -fsS -o /dev/null -w "console login page: HTTP %{http_code}\n" "$URL/login/"
git -C ../../.. rev-parse HEAD > .last-verified-sha
echo "deployed $(cat .last-verified-sha) at $URL/"
