"""Seeds a running control plane through its public API and the real agent with synthetic, sanitised data
(used for screenshots, the CI accessibility gate and the staging environment, OCI-16). Env: AAV_API,
AAV_PSQL (psql connection string to read the verification mail) or AAV_PSQL_CMD (a full psql command, e.g.
"docker compose -p agentic-antivirus-staging exec -T postgres psql -U aav_owner -d aav")."""
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile

import httpx

P = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(P / "agent"), str(P / "detection")]
from aav_agent.agent import Agent  # noqa: E402

B = os.environ.get("AAV_API", "http://127.0.0.1:8000")
c = httpx.Client(base_url=B)


def sql(q):
    cmd = shlex.split(os.environ["AAV_PSQL_CMD"]) if os.environ.get("AAV_PSQL_CMD") else ["psql", os.environ["AAV_PSQL"]]
    return subprocess.run([*cmd, "-tAc", q], capture_output=True, text=True, check=True).stdout.strip()


email = "ops@example.com"
organisation = "Northwind Dental Group"
credentials = {"email": email, "password": "demo password 123"}
registration = c.post("/v1/auth/register", json={**credentials, "organisation": organisation})
existing = registration.status_code == 409 and registration.json().get("detail") == "account exists"
if not existing:
    registration.raise_for_status()
    if registration.status_code != 201 or not registration.json().get("tenant_id"):
        raise RuntimeError("Unexpected demo registration response")
    tok = sql(f"select payload->>'link' from aav.outbound_mail where to_email='{email}'").split("token=")[1]
    c.post("/v1/auth/verify-email", json={"token": tok}).raise_for_status()

login = c.post("/v1/auth/login", json=credentials)
login.raise_for_status()
s = login.json()["access_token"]
auth = {"Authorization": f"Bearer {s}"}
profile = c.get("/v1/auth/me", headers=auth)
profile.raise_for_status()
user = profile.json()
tenants = user["tenants"]
if (user["email"] != email or user["email_verified"] is not True or len(tenants) != 1
        or tenants[0]["name"] != organisation or not tenants[0].get("tenant_id")):
    raise RuntimeError("Expected one verified synthetic tenant")
r = tenants[0]
if not existing and registration.json()["tenant_id"] != r["tenant_id"]:
    raise RuntimeError("Demo registration tenant mismatch")
h = {**auth, "X-Tenant-Id": r["tenant_id"]}
if existing:
    # Never create duplicate devices or modify a partially seeded tenant on retry.
    incidents = c.get("/v1/incidents", headers=h)
    incidents.raise_for_status()
    rows = incidents.json()
    if not rows or not rows[0].get("id"):
        raise RuntimeError("Existing demo account has no incident. Review incomplete seed.")
    if "--staging" not in sys.argv:
        print(json.dumps({"token": s, "tenant": r["tenant_id"], "incident": rows[0]["id"]}))
    sys.exit(0)
data = json.loads((P / "detection/rules/baseline.json").read_text())
c.post("/v1/updates", headers=h, json={"kind": "detections", "version": data["version"], "body": data["body"]}).raise_for_status()
c.post("/v1/policies", headers=h, json={"name": "default", "body": {"on_access": True, "on_execute": True, "auto_quarantine_known": True,
                                                                   "behaviour_rules": True, "isolation_allowed": True}}).raise_for_status()
agents = []
for host in ("reception-pc", "finance-lt"):
    t = c.post("/v1/enrollment-tokens", headers=h, json={}).json()["token"]
    a = Agent(tempfile.mkdtemp(), http=c, base_url=B)
    a.enrol(t, host)
    a.refresh_policy()
    a.refresh_updates()
    a.heartbeat()
    agents.append(a)
a = agents[1]
a.emit("process_start", {"pid": 5188, "process": "rundll32.exe", "parent": "powershell.exe",
                         "cmdline": "rundll32.exe C:\\Windows\\System32\\comsvcs.dll, MiniDump 704 C:\\Users\\Public\\l.dmp full"})
a.flush()
inc = c.get("/v1/incidents", headers=h).json()[0]
c.post(f"/v1/incidents/{inc['id']}/investigate", headers=h, json={}).raise_for_status()
if "--staging" not in sys.argv:
    print(json.dumps({"token": s, "tenant": r["tenant_id"], "incident": inc["id"]}))
