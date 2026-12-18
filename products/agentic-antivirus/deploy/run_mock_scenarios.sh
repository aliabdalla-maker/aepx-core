#!/usr/bin/env bash
# Drives aav_production_verify.sh against every mock scenario in mock_aav_bam_server.py
# and asserts the expected overall pass/fail outcome for each. Also directly fetches the
# OIDC handoff HTML (handoff_bug / handoff_ok) and checks its literal content, since that
# is the actual historical defect and the script itself only probes GET routes.
set -euo pipefail
cd "$(dirname "$0")"

PORT=8765
FAILURES=0

run_scenario() {
  local scenario="$1" expect_ok="$2"  # expect_ok: 0 = script should pass (exit 0), 1 = should fail
  SCENARIO="$scenario" python3 mock_aav_bam_server.py "$PORT" >/tmp/mock_${scenario}.log 2>&1 &
  local pid=$!
  sleep 0.4
  set +e
  AAV_VERIFY_HOST="http://127.0.0.1:$PORT" bash ./aav_production_verify.sh > "/tmp/verify_${scenario}.out" 2>&1
  local rc=$?
  set -e
  kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null || true

  if [ "$rc" -eq "$expect_ok" ]; then
    echo "PASS  scenario=$scenario (script exit $rc, expected $expect_ok)"
  else
    echo "FAIL  scenario=$scenario (script exit $rc, expected $expect_ok) -- see /tmp/verify_${scenario}.out"
    FAILURES=$((FAILURES + 1))
  fi
}

echo "== Running aav_production_verify.sh against every mock scenario =="
run_scenario normal            0
run_scenario root_404          0
run_scenario root_500          1
run_scenario leak              1
run_scenario leak_nested       1
run_scenario leak_substring    1
run_scenario leak_reformatted  1
run_scenario redirect_bug      1
run_scenario redirect_external 1
run_scenario redirect_prefix   1

echo
echo "== Running aav_verify_lib.py unit tests (redirect + leak-detection edge cases) =="
set +e
python3 ./test_aav_verify_lib.py
LIBRC=$?
set -e
[ "$LIBRC" -eq 0 ] || FAILURES=$((FAILURES + 1))

echo
echo "== Checking the actual OIDC handoff HTML content (handoff_bug vs handoff_ok) =="
for scenario in handoff_bug handoff_ok; do
  SCENARIO="$scenario" python3 mock_aav_bam_server.py "$PORT" >/tmp/mock_${scenario}.log 2>&1 &
  pid=$!
  sleep 0.4
  body=$(curl -sS -X POST "http://127.0.0.1:$PORT/apps/agentic-antivirus/api/v1/auth/oidc/callback")
  kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null || true

  if [ "$scenario" = "handoff_bug" ]; then
    if echo "$body" | grep -q 'fetch("/api/v1/auth/me"' && echo "$body" | grep -q 'location.replace("/")'; then
      echo "PASS  handoff_bug mock reproduces the original root-relative defect"
    else
      echo "FAIL  handoff_bug mock did not reproduce the expected buggy content"
      FAILURES=$((FAILURES + 1))
    fi
  else
    if echo "$body" | grep -q 'fetch(appBase + "/api/v1/auth/me"' && echo "$body" | grep -q 'location.replace(appBase'; then
      echo "PASS  handoff_ok mock reproduces PR #498's fixed, AAV-scoped content"
    else
      echo "FAIL  handoff_ok mock did not reproduce the expected fixed content"
      FAILURES=$((FAILURES + 1))
    fi
  fi
done

echo
if [ "$FAILURES" -eq 0 ]; then
  echo "ALL SCENARIOS AND UNIT TESTS PASSED ($0)"
  exit 0
else
  echo "$FAILURES scenario(s)/test(s) FAILED"
  exit 1
fi
