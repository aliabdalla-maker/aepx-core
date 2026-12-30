#!/usr/bin/env bash
# Runs ON the OCI VM, invoked by the approval-gated deploy jobs (or manually by the release owner).
#   deploy.sh VERIFIED_SHA [production|staging]
# Order: staging gate (production only) -> preflight guard -> encrypted backup -> migrate -> build/start ->
# readiness + smoke -> record; on failure roll back to the previous verified SHA (CI-14, CI-15, OCI-13, RA-11,
# RA-12, OCI-16). Works with the plain stack (compose.yml) and the shared-VM layout (AAV_COMPOSE_FILES=
# compose.yml:compose.cohost.yml in /etc/aav/aav.env): readiness is checked inside the web container, so no
# published port is needed.
set -euo pipefail
SHA=${1:?usage: deploy.sh VERIFIED_SHA [production|staging]}
TARGET=${2:-production}
# TOOLS = where these scripts live; the compose files come from AAV_DEPLOY_DIR (default: the same directory).
# rollback-rehearsal.sh runs the current tooling against an older checkout this way.
TOOLS=$(cd "$(dirname "$0")" && pwd)
cd "${AAV_DEPLOY_DIR:-$TOOLS}"
DEPLOY_DIR=$(pwd)
export AAV_COMPOSE_DIR=$DEPLOY_DIR
log() { printf '%s [%s] %s\n' "$(date -u +%H:%M:%S)" "$TARGET" "$*"; }
test "$(git rev-parse HEAD)" = "$SHA" || { echo "checkout is not $SHA" >&2; exit 1; }

case "$TARGET" in
  production)
    ENV_FILE=${AAV_ENV_FILE:-/etc/aav/aav.env}; PROJECT=agentic-antivirus; MARK=.last-verified-sha ;;
  staging)
    ENV_FILE=${AAV_ENV_FILE:-/etc/aav/aav-staging.env}; PROJECT=agentic-antivirus-staging; MARK=.last-verified-sha-staging ;;
  *) echo "unknown target $TARGET (production|staging)" >&2; exit 2 ;;
esac
set -a; . "$ENV_FILE"; set +a        # secrets live on the host (mode 600), never in git

# Staging gate: production only takes a commit that passed staging, unless the release owner overrides it.
if [ "$TARGET" = production ] && ! grep -qx "$SHA" .staged-shas 2>/dev/null; then
  if [ "${AAV_SKIP_STAGING:-}" = "1" ]; then
    log "WARNING: $SHA was not verified in staging; AAV_SKIP_STAGING=1 override recorded"
    echo "$(date -u +%FT%TZ) $SHA skip-staging" >> .staging-overrides
  else
    echo "$SHA has not passed staging: run 'deploy.sh $SHA staging' first (or set AAV_SKIP_STAGING=1)" >&2; exit 3
  fi
fi

export COMPOSE_PROJECT_NAME=$PROJECT
if [ "$TARGET" = staging ]; then
  OVERLAY=compose.staging.yml; [ -f "$OVERLAY" ] || OVERLAY=$TOOLS/compose.staging.yml   # older checkouts
  export COMPOSE_FILE=compose.yml:$OVERLAY
  export AAV_BACKUP_DIR=${AAV_BACKUP_DIR:-/var/backups/aav-staging}
else
  export COMPOSE_FILE=${AAV_COMPOSE_FILES:-compose.yml}
fi
export AAV_BUILD_SHA=${SHA:0:12} AAV_ENVIRONMENT=$TARGET
PREV=$(cat "$MARK" 2>/dev/null || true)
DC="docker compose"

python3 "$TOOLS/guard.py" >/dev/null
log "guard passed ($COMPOSE_FILE)"

ready() { $DC exec -T web wget -qO- http://127.0.0.1:8080/api/ready 2>/dev/null | grep -q '"ready":true'; }
smoke() {
  ready || return 1
  $DC exec -T web wget -qO- http://127.0.0.1:8080/login/ >/dev/null 2>&1 || return 1
  local health; health=$($DC exec -T web wget -qO- http://127.0.0.1:8080/api/health 2>/dev/null)
  if printf '%s' "$health" | grep -q '"build":"'; then
    printf '%s' "$health" | grep -q "\"build\":\"$AAV_BUILD_SHA" || return 1
  else
    log "WARNING: /api/health has no \"build\" field (commit predates build reporting) -- skipping build-string check"
  fi
  return 0
}

$DC up -d --force-recreate postgres
for _ in $(seq 1 30); do $DC exec -T postgres pg_isready -U aav_owner -d aav >/dev/null 2>&1 && break; sleep 2; done
if [ -n "${AAV_BACKUP_PASSPHRASE_FILE:-}" ]; then
  "$TOOLS/backup.sh"
elif [ "$TARGET" = production ]; then
  echo "AAV_BACKUP_PASSPHRASE_FILE not set: production never deploys without a backup" >&2; exit 4
fi
$DC exec -T postgres sh -s < "$TOOLS/migrate.sh"
$DC up -d --build
for _ in $(seq 1 "${AAV_READY_TRIES:-60}"); do ready && break; sleep "${AAV_READY_SLEEP:-5}"; done
$DC exec -T control-plane python -m app.admin publish-baseline >/dev/null 2>&1 || true

if smoke; then
  # Manual staging must verify its synthetic fixture before recording a promotable SHA.
  if [[ "$TARGET" == staging && "${AAV_VERIFY_DEMO:-0}" == 1 ]]; then
    "$TOOLS/staging-seed.sh"
  fi
  echo "$SHA" > "$MARK"
  [ "$TARGET" = staging ] && { grep -qx "$SHA" .staged-shas 2>/dev/null || echo "$SHA" >> .staged-shas; }
  $DC exec -T web wget -qO- http://127.0.0.1:8080/api/health; echo
  log "deployed $SHA"
else
  log "readiness/smoke failed; rolling back to ${PREV:-nothing}" >&2
  log "diagnostic: raw wget against web's nginx proxy (127.0.0.1:8080/api/ready), stderr and HTTP status NOT suppressed this time -- two prior attempts to fetch just the body both silently reported 'unreachable' even after adding --content-on-error, so this round shows everything wget actually says:" >&2
  $DC exec -T web sh -c 'wget -S -O- http://127.0.0.1:8080/api/ready; echo "wget exit=$?"' >&2 2>&1 || true
  echo >&2
  log "diagnostic: same probe sent straight to control-plane (127.0.0.1:8000/ready), bypassing the web container's nginx proxy entirely -- if this one succeeds but the web-side one above fails, the problem is nginx's proxy config/connectivity, not the app. Using python3, not wget: the control-plane image does not have wget installed, so every prior run of this probe silently printed 'wget: not found' and told us nothing:" >&2
  $DC exec -T control-plane python3 -c '
import urllib.request, urllib.error, sys
try:
    with urllib.request.urlopen("http://127.0.0.1:8000/ready", timeout=5) as r:
        print("HTTP", r.status)
        print(r.read().decode(errors="replace"))
except urllib.error.HTTPError as e:
    print("HTTP", e.code)
    print(e.read().decode(errors="replace"))
except Exception as e:
    print("request failed:", type(e).__name__, e, file=sys.stderr)
' >&2 2>&1 || true
  echo >&2
  log "control-plane log (startup/errors only -- the repetitive /ready access-log lines are filtered out below):" >&2
  $DC logs --no-color --tail 300 control-plane 2>&1 | grep -Ev 'GET /ready|GET /health' >&2 || true
  log "web (nginx) log, unfiltered, last 60 lines -- to see whether requests are even reaching nginx and what it does with them:" >&2
  $DC logs --no-color --tail 60 web >&2 2>&1 || true
  log "diagnostic: governance container state -- production's live /api/ready currently reports aepx_governance failing with httpx.ReadError (a connection that dies mid-read, not a DNS/connect failure), and both staging overlay (128m/0.1cpu) and base compose (256m/0.25cpu) cap this container tightly. This reads the container's actual OOM/restart state rather than assuming that's the cause:" >&2
  GOV_CID=$($DC ps -q governance 2>/dev/null || true)
  CP_CID=$($DC ps -q control-plane 2>/dev/null || true)
  if [ -n "$GOV_CID" ]; then
    docker inspect "$GOV_CID" --format 'OOMKilled={{.State.OOMKilled}} Status={{.State.Status}} ExitCode={{.State.ExitCode}} RestartCount={{.RestartCount}} StartedAt={{.State.StartedAt}} FinishedAt={{.State.FinishedAt}}' >&2 2>&1 || true
    docker stats "$GOV_CID" --no-stream --format 'mem_usage={{.MemUsage}} mem_pct={{.MemPerc}} cpu_pct={{.CPUPerc}}' >&2 2>&1 || true
    echo >&2
    log "diagnostic: network membership -- confirms control-plane and governance are actually on the same compose network. A long-running governance container that predates this deploy (see StartedAt above) being on a DIFFERENT or stale network than a freshly recreated control-plane container would itself explain a persistent-but-not-OOM connection failure, independent of governance's own health:" >&2
    if [ -n "$CP_CID" ]; then
      echo "control-plane networks: $(docker inspect "$CP_CID" --format '{{json .NetworkSettings.Networks}}' 2>/dev/null)" >&2
      echo "governance networks:    $(docker inspect "$GOV_CID" --format '{{json .NetworkSettings.Networks}}' 2>/dev/null)" >&2
    fi
    echo >&2
    log "governance container's own log, unfiltered, last 100 lines:" >&2
    $DC logs --no-color --tail 100 governance >&2 2>&1 || true
  else
    echo "  (could not find a running governance container to inspect)" >&2
  fi
  if [ -n "$PREV" ]; then
    git -C ../../.. checkout -q "$PREV"
    (cd "$DEPLOY_DIR" && AAV_BUILD_SHA=${PREV:0:12} $DC up -d --build)
    log "rolled back to $PREV"
  fi
  exit 1
fi
