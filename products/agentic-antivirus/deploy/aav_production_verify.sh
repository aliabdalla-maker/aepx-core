#!/usr/bin/env bash
# AAV production routing/identity verification -- read-only, no credentials, no mutations.
#
# Run this from the OCI VM itself, or any operator machine with network access to
# api.softwareequality.com. It performs no writes, no sign-in, no Docker or DB changes.
#
# Requires: curl, python3 (stdlib only -- aav_verify_lib.py, which must sit next to
# this script; used for JSON-aware OAuth-leak detection and real URL-based redirect
# validation, since naive string matching missed exactly the cases that matter --
# nested leaks, differently-formatted-but-equivalent JSON, and mount-prefix lookalikes
# like /apps/agentic-antivirus-evil).
#
# What this checks (the surface of the AAV/BAM cross-routing defect in
# products/agentic-antivirus/control-plane/app/routers/auth.py):
#   - AAV's own pages/API answer correctly under /apps/agentic-antivirus/.
#   - The root-level path does NOT leak AAV's own Google OAuth client_id anywhere in its
#     response (checked recursively through nested JSON, not by exact-body comparison) --
#     it may legitimately be BAM's own distinct response or a 404; only an actual leak
#     of AAV's identifier is a failure, and an unexpected 5xx is flagged, not ignored.
#   - AAV's login page does not redirect anywhere outside its own mount (validated by
#     parsing the URL -- host, scheme and a real path boundary -- not string prefixes).
#   - BAM's root stays independently reachable.
#
# What this CANNOT check (needs a real Google account + an interactive browser session):
#   - That clicking "Continue with Google" actually completes sign-in.
#   - That the post-login handoff page keeps the browser inside /apps/agentic-antivirus/
#     rather than redirecting to BAM's root -- that requires a real credential POST to
#     /oidc/callback, which this script deliberately never attempts.
# Those are marked NEEDS REAL BROWSER TEST at the end and must be run by a person with an
# authorised Google account against the live login page.

set -Eeuo pipefail

HOST="${AAV_VERIFY_HOST:-https://api.softwareequality.com}"
AAV_MOUNT="/apps/agentic-antivirus"
AAV_BASE="${HOST%/}${AAV_MOUNT}"
CONNECT_TIMEOUT="${AAV_VERIFY_CONNECT_TIMEOUT:-5}"
MAX_TIME="${AAV_VERIFY_MAX_TIME:-10}"
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
LIB="$SCRIPT_DIR/aav_verify_lib.py"

PASS=0
FAIL=0

WORKDIR=$(mktemp -d "${TMPDIR:-/tmp}/aav_verify.XXXXXX")
cleanup() { rm -rf "$WORKDIR"; }
trap cleanup EXIT INT TERM

for bin in curl python3; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "FATAL: required tool '$bin' is not available on this host; cannot run checks." >&2
    exit 2
  fi
done
if [ ! -f "$LIB" ]; then
  echo "FATAL: aav_verify_lib.py not found next to this script ($LIB)." >&2
  echo "       Both files must be deployed together." >&2
  exit 2
fi

# fetch URL ; writes body/headers into per-call files under $WORKDIR (unique per run via mktemp -d,
# so concurrent invocations never collide). Sets HTTP_STATUS ("" on connect/DNS/TLS failure),
# CURL_EXIT, CURL_ERR, BODY_FILE, HDR_FILE.
fetch() {
  local url="$1"
  local body_file="$WORKDIR/body.$$.$RANDOM"
  local hdr_file="$WORKDIR/headers.$$.$RANDOM"
  local err_file="$WORKDIR/err.$$.$RANDOM"
  : > "$body_file"; : > "$hdr_file"; : > "$err_file"
  set +e
  HTTP_STATUS=$(curl -sS \
    --connect-timeout "$CONNECT_TIMEOUT" --max-time "$MAX_TIME" \
    -o "$body_file" -D "$hdr_file" \
    -w '%{http_code}' \
    "$url" 2>"$err_file")
  CURL_EXIT=$?
  set -e
  CURL_ERR=$(tr -d '\n' < "$err_file")
  BODY_FILE="$body_file"
  HDR_FILE="$hdr_file"
}

report_pass() { echo "PASS  $1"; PASS=$((PASS + 1)); }
report_fail() { echo "FAIL  $1"; FAIL=$((FAIL + 1)); }

# check_status DESC URL EXPECTED_STATUS [GREP_PATTERN]
# A curl-level failure (DNS/connect/TLS/timeout) is reported distinctly from an
# HTTP-level failure (wrong status code or missing expected content).
check_status() {
  local desc="$1" url="$2" expect="$3" grep_pat="${4:-}"
  fetch "$url"
  if [ "$CURL_EXIT" -ne 0 ]; then
    report_fail "$desc -- NETWORK ERROR (curl exit $CURL_EXIT: ${CURL_ERR:-no detail}) at $url"
    return
  fi
  if [ "$HTTP_STATUS" != "$expect" ]; then
    report_fail "$desc -- expected HTTP $expect, got HTTP $HTTP_STATUS at $url"
    return
  fi
  if [ -n "$grep_pat" ] && ! grep -qiE "$grep_pat" "$BODY_FILE"; then
    report_fail "$desc -- HTTP $HTTP_STATUS but body did not contain expected content ($grep_pat) at $url"
    return
  fi
  report_pass "$desc"
}

# validate_redirect DESC LOCATION -- uses aav_verify_lib.py's real URL parsing rather
# than bash string-prefix matching, so it correctly rejects things like
# /apps/agentic-antivirus-evil/ that a naive prefix check would wrongly accept.
validate_redirect() {
  local desc="$1" location="$2"
  local out rc
  set +e
  out=$(python3 "$LIB" redirect-check "$HOST" "$AAV_MOUNT" "$location" 2>&1)
  rc=$?
  set -e
  if [ "$rc" -eq 0 ]; then
    report_pass "$desc ($out)"
  else
    report_fail "$desc -- $out"
  fi
}

echo "== AAV production verification against $HOST =="
echo "(read-only; no sign-in attempted; no credentials used; timeouts: connect=${CONNECT_TIMEOUT}s total=${MAX_TIME}s)"
echo

# 1. AAV login page loads under its own mount, and does NOT redirect elsewhere.
fetch "$AAV_BASE/login/"
if [ "$CURL_EXIT" -ne 0 ]; then
  report_fail "AAV login page reachable -- NETWORK ERROR (curl exit $CURL_EXIT: ${CURL_ERR:-no detail})"
elif [ "$HTTP_STATUS" -ge 300 ] && [ "$HTTP_STATUS" -lt 400 ]; then
  location=$(grep -i '^location:' "$HDR_FILE" | tail -1 | tr -d '\r' | cut -d' ' -f2-)
  validate_redirect "AAV login page redirect stays inside AAV mount" "$location"
elif [ "$HTTP_STATUS" = "200" ] && grep -qi "agentic antivirus" "$BODY_FILE"; then
  report_pass "AAV login page reachable and identifies Agentic Antivirus"
else
  report_fail "AAV login page -- unexpected HTTP $HTTP_STATUS or missing AAV identity"
fi

# 2. AAV's own scoped providers endpoint must return ITS google client config.
fetch "$AAV_BASE/api/v1/auth/providers"
AAV_PROVIDERS_OK=0
if [ "$CURL_EXIT" -ne 0 ]; then
  report_fail "AAV scoped providers endpoint -- NETWORK ERROR (curl exit $CURL_EXIT: ${CURL_ERR:-no detail})"
elif [ "$HTTP_STATUS" = "200" ]; then
  CLIENT_ID_LINE=$(python3 "$LIB" leak-check "$BODY_FILE" 2>"$WORKDIR/leak_check_err" || true)
  if [[ "$CLIENT_ID_LINE" == CLIENT_ID=* ]]; then
    report_pass "AAV scoped providers endpoint returns Google provider config (${CLIENT_ID_LINE#CLIENT_ID=})"
    AAV_PROVIDERS_OK=1
    AAV_CLIENT_ID="${CLIENT_ID_LINE#CLIENT_ID=}"
  else
    report_fail "AAV scoped providers endpoint -- HTTP 200 but no google.client_id in response ($(cat "$WORKDIR/leak_check_err" 2>/dev/null))"
  fi
else
  report_fail "AAV scoped providers endpoint -- HTTP $HTTP_STATUS"
fi

# 3. The root-level path must NOT leak AAV's own client_id anywhere in its response
#    (checked recursively through JSON, not by comparing whole response bodies -- a
#    leak nested inside a larger, differently-shaped BAM response, or reformatted with
#    different whitespace/key order, is caught the same as an exact-body match). It MAY
#    legitimately be BAM's own distinct response or a 404; an unexpected 5xx is flagged
#    as a distinct failure mode rather than silently passing.
if [ "$AAV_PROVIDERS_OK" -eq 1 ]; then
  fetch "$HOST/api/v1/auth/providers"
  if [ "$CURL_EXIT" -ne 0 ]; then
    report_fail "Root providers isolation check -- NETWORK ERROR (curl exit $CURL_EXIT: ${CURL_ERR:-no detail})"
  else
    set +e
    SCAN_OUT=$(python3 "$LIB" leak-scan "$AAV_CLIENT_ID" "$HTTP_STATUS" "$BODY_FILE" 2>&1)
    SCAN_RC=$?
    set -e
    case "$SCAN_RC" in
      0) report_pass "Root providers endpoint does not expose AAV's client_id (HTTP $HTTP_STATUS; $SCAN_OUT)" ;;
      1) report_fail "Root providers endpoint LEAKS AAV's Google client_id -- isolation broken ($SCAN_OUT)" ;;
      *) report_fail "Root providers isolation check -- $SCAN_OUT" ;;
    esac
  fi
else
  report_fail "Root providers isolation check skipped -- could not establish AAV's own client_id first"
fi

# 4. AAV readiness endpoint.
check_status "AAV readiness endpoint" "$AAV_BASE/api/ready" 200 '"ready"[[:space:]]*:[[:space:]]*true'

# 5. BAM root remains independently reachable.
check_status "BAM root application still reachable" "$HOST/" 200 ""

echo
echo "-- Checks requiring a real signed-in browser (NOT performed by this script) --"
cat <<'EOF'
NEEDS REAL BROWSER TEST:
  1. Open the AAV login page in a real browser and click "Continue with Google".
  2. Complete sign-in with an authorised Google account.
  3. Immediately after the Google redirect completes, confirm the browser's address bar
     shows a URL under https://api.softwareequality.com/apps/agentic-antivirus/ -- NOT
     https://api.softwareequality.com/ alone.
  4. Open browser devtools -> Network tab, find the request made by the handoff page, and
     confirm it was sent to .../apps/agentic-antivirus/api/v1/auth/me, not /api/v1/auth/me.
  5. Separately open https://api.softwareequality.com/ in another tab and confirm BAM still
     works and is not affected by the AAV session.
This cannot be scripted without a real account and is not attempted here.
EOF

echo
echo "== Summary: $PASS passed, $FAIL failed (automated checks only) =="
[ "$FAIL" -eq 0 ]
