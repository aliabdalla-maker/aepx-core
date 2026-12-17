#!/usr/bin/env bash
# Confirms the running AAV control-plane advertises Google sign-in consistently with its own
# AAV_OIDC_* configuration (closes the "does /v1/auth/providers advertise Google sign-in" and
# "is the configured client ID actually live" deployment-verification steps). READ-ONLY: it only
# GETs the already-running service's own /v1/auth/providers endpoint. It never contacts Google,
# OCI, or any other external API, and never touches /etc/aav/aav.env or any secret.
#   verify-google-signin.sh [BASE_URL]      # default BASE_URL: http://127.0.0.1:8080
# Run this on the deployed host, in the same shell/session where AAV_OIDC_CLIENT_ID is exported
# from /etc/aav/aav.env, after (re)starting the stack -- it checks what the running container is
# actually doing, not what the env file on disk says.
set -euo pipefail
BASE=${1:-http://127.0.0.1:8080}
EXPECTED_CLIENT_ID="${AAV_OIDC_CLIENT_ID:-}"

RESP=$(curl -fsS "$BASE/v1/auth/providers") || {
  echo "STOP: cannot reach $BASE/v1/auth/providers -- is the control-plane container running and" \
       "is this host allowed to reach it?" >&2
  exit 1
}
GOOGLE=$(python3 -c 'import json,sys
d = json.loads(sys.argv[1])
g = d.get("google")
print(g.get("client_id") if g else "")' "$RESP")

if [ -z "$EXPECTED_CLIENT_ID" ]; then
  if [ -n "$GOOGLE" ]; then
    echo "STOP: AAV_OIDC_CLIENT_ID is not set in this shell, but the running service already" \
         "advertises Google sign-in with client_id=$GOOGLE -- check /etc/aav/aav.env on the" \
         "host, not just this shell's environment" >&2
    exit 1
  fi
  echo "Google sign-in not configured (AAV_OIDC_CLIENT_ID unset) and /v1/auth/providers correctly reports none."
  exit 0
fi

if [ "$GOOGLE" != "$EXPECTED_CLIENT_ID" ]; then
  echo "STOP: AAV_OIDC_CLIENT_ID=$EXPECTED_CLIENT_ID but /v1/auth/providers reports" \
       "google.client_id=${GOOGLE:-<none>} -- the running container is not using this" \
       "configuration (check compose.yml's env passthrough and that the stack was restarted" \
       "after the last change to /etc/aav/aav.env)" >&2
  exit 1
fi

echo "Google sign-in verified: /v1/auth/providers reports client_id=$GOOGLE, matching AAV_OIDC_CLIENT_ID."
echo "Note: this only confirms the running service's own configuration is self-consistent. It does"
echo "NOT verify the Google Cloud OAuth client's authorised JavaScript origins or redirect URI --"
echo "those must still be checked by hand in Google Cloud Console (see the AAV runbook)."
