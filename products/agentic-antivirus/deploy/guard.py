#!/usr/bin/env python3
"""Static fail-closed checks for the compose stack (OCI-02/05/09/14, INT-10, DLV-09).
Checks the files in COMPOSE_FILE (colon-separated, as docker compose reads it; default compose.yml), so
deploy.sh validates exactly the overlay it is about to start (production, cohost or staging).
Uses `docker compose config` (no daemon or containers needed)."""
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(os.environ.get("AAV_COMPOSE_DIR") or Path(__file__).resolve().parent)
ALWAYS_FREE = {"ocpu": 4.0, "memory_gb": 24.0}   # tenancy-wide A1 allowance; verify current figures in preflight
FILES = [f for f in os.environ.get("COMPOSE_FILE", "compose.yml").split(":") if f]
env = dict(os.environ, AAV_POSTGRES_PASSWORD="x" * 32, AAV_APP_DB_PASSWORD="y" * 32,
           AAV_SIGNING_KEY_PATH=str(HERE / "guard.py"))
env.setdefault("AAV_PROXY_NETWORK", "guard-check")
env.pop("COMPOSE_FILE", None)
args = [a for f in FILES for a in ("-f", str(HERE / f))]
cfg = json.loads(subprocess.check_output(["docker", "compose", *args, "config", "--format", "json"],
                                         env=env, text=True))
errors, cpu, mem = [], 0.0, 0
for name, s in cfg["services"].items():
    for p in s.get("ports", []):
        if p.get("host_ip") != "127.0.0.1":
            errors.append(f"{name}: port {p} is not loopback-only")
    if s.get("privileged") or s.get("network_mode") == "host":
        errors.append(f"{name}: privileged or host networking")
    for v in s.get("volumes", []):
        if v.get("source") == "/var/run/docker.sock":
            errors.append(f"{name}: docker socket mounted")
    if "mem_limit" not in s or "cpus" not in s:
        errors.append(f"{name}: missing mem_limit/cpus")
    cpu += float(s.get("cpus", 0))
    mem += int(s.get("mem_limit", 0))
    envs = json.dumps(s.get("environment", {})).lower()
    for marker in ("aws_", "azure_", "oci_lb", "loadbalancer"):
        if marker in envs:
            errors.append(f"{name}: references a chargeable service ({marker})")
if "aav_signing_key" not in cfg.get("secrets", {}):
    errors.append("signing key must be a compose secret, not an environment variable")
if cpu > ALWAYS_FREE["ocpu"] or mem / 1024 ** 3 > ALWAYS_FREE["memory_gb"]:
    errors.append(f"resource totals {cpu} OCPU / {mem / 1024 ** 3:.1f} GB exceed the Always Free A1 allowance")

# Non-fatal: surface (never block on) a deploy that is about to run with mail delivery silently off.
# cohost-install.sh's one-time `/etc/aav/aav.env` generator never writes AAV_SMTP_HOST/AAV_MAIL_FROM
# (it only seeds the DB passwords and signing-key path), and nothing in this script or preflight.sh
# checked for them either -- so a host provisioned by that installer and never hand-edited afterward
# runs with mailer.configured() permanently False, and `docker compose up` gives no sign of it: the
# app starts, /api/ready says true, and every registration still returns 201. The only visible trace
# is register()'s own response body (`"email_verification": "delivery_not_configured"`), which nothing
# here was reading. staging's compose.staging.yml intentionally ships no SMTP overlay of its own (mail
# is off there by design, exercised instead by test_mailer.py's fake SMTP), so this only warns when the
# staging overlay is NOT part of COMPOSE_FILE, i.e. a cohost/production-shaped deploy.
warnings = []
if not any("staging" in f for f in FILES):
    cp_env = cfg.get("services", {}).get("control-plane", {}).get("environment", {})
    missing = [k for k in ("AAV_SMTP_HOST", "AAV_MAIL_FROM") if not cp_env.get(k)]
    if missing:
        warnings.append(
            f"control-plane: {' and '.join(missing)} not set -- mailer.configured() will be False, so "
            "every verification/reset/invite email is queued into aav.outbound_mail and NEVER sent. "
            "This does not block the deploy (some environments disable mail on purpose), but if new "
            "accounts are expected to receive a real verification email, set AAV_SMTP_HOST, "
            "AAV_MAIL_FROM and either AAV_SMTP_PASSWORD or AAV_SMTP_PASSWORD_FILE in /etc/aav/aav.env "
            "(or /etc/aav/aav-staging.env) on this host and redeploy.")

report = {"files": FILES, "services": len(cfg["services"]), "cpus_total": round(cpu, 2), "memory_gb_total": round(mem / 1024 ** 3, 2),
          "errors": errors, "warnings": warnings}
print(json.dumps(report, indent=1))
for w in warnings:
    print(f"WARNING: {w}", file=sys.stderr)
sys.exit(1 if errors else 0)
