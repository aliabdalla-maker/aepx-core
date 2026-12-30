#!/usr/bin/env bash
# Confirms the live AAV API endpoint identifies itself as AAV and advertises the same Google
# OAuth client ID configured in this shell. This catches both wrong-upstream routing (including
# BAM on the shared origin) and stale/mismatched OIDC environment in a running container.
# READ-ONLY: GET only; temporary response files are removed on exit. No Google or OCI API calls.
#   verify-google-signin.sh [API_BASE_URL]
# Default: https://api.softwareequality.com/apps/agentic-antivirus/api
# Standard non-cohost Compose can instead use http://127.0.0.1:18480/api.
# In cohost production, use the public AAV path above (the host port is intentionally unpublished).
# Run on the deployed host after exporting AAV_OIDC_CLIENT_ID from /etc/aav/aav.env.
set -euo pipefail
API_BASE=${1:-https://api.softwareequality.com/apps/agentic-antivirus/api}
API_BASE=${API_BASE%/}
EXPECTED_CLIENT_ID="${AAV_OIDC_CLIENT_ID:-}"
TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT

if ! curl -fsS -D "$TMP_DIR/headers" -o "$TMP_DIR/body" "$API_BASE/v1/auth/providers"; then
  echo "STOP: cannot reach $API_BASE/v1/auth/providers -- check the AAV proxy route and control-plane health." >&2
  exit 1
fi

IDENTITY=$(awk 'tolower($1) == "x-application-identity:" { gsub(sprintf("%c", 13), "", $2); identity=$2 } END { print identity }' "$TMP_DIR/headers")
if [ "$IDENTITY" != "agentic-antivirus-control-plane" ]; then
  echo "STOP: $API_BASE identified itself as ${IDENTITY:-<missing>}, not agentic-antivirus-control-plane." >&2
  echo "This may be a wrong upstream or an AAV/BAM reverse-proxy route mix-up; refusing to inspect its sign-in config." >&2
  exit 1
fi

RESP=$(cat "$TMP_DIR/body")
GOOGLE=$(python3 -c 'import json,sys
d = json.loads(sys.argv[1])
g = d.get("google")
print(g.get("client_id") if g else "")' "$RESP")

if [ -z "$EXPECTED_CLIENT_ID" ]; then
  if [ -n "$GOOGLE" ]; then
    echo "STOP: AAV_OIDC_CLIENT_ID is not set in this shell, but the AAV control-plane already" \
         "advertises Google sign-in with client_id=$GOOGLE -- check /etc/aav/aav.env on the" \
         "host, not just this shell's environment." >&2
    exit 1
  fi
  echo "AAV identity verified; Google sign-in is not configured (AAV_OIDC_CLIENT_ID unset)."
  exit 0
fi

if [ "$GOOGLE" != "$EXPECTED_CLIENT_ID" ]; then
  echo "STOP: AAV_OIDC_CLIENT_ID=$EXPECTED_CLIENT_ID but the AAV control-plane reports" \
       "google.client_id=${GOOGLE:-<none>} -- check compose.yml env passthrough and restart the stack" \
       "after changing /etc/aav/aav.env." >&2
  exit 1
fi

echo "AAV backend identity verified: $IDENTITY."
echo "Google sign-in verified: /v1/auth/providers reports client_id=$GOOGLE, matching AAV_OIDC_CLIENT_ID."
echo "Note: this does not verify Google Cloud's authorised JavaScript origin or redirect URI; check the AAV runbook."
