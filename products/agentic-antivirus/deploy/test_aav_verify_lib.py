#!/usr/bin/env python3
"""Unit tests for aav_verify_lib.py -- run directly (no pytest dependency required,
though it also works fine under pytest). Exercises exactly the test cases requested:
redirect validation (valid absolute/relative, external host, root redirect, invalid
prefix, unexpected scheme, malformed/protocol-relative) and leak detection (direct
match, nested match, substring-in-larger-response match, whitespace/key-order
differences, safe distinct BAM response, 5xx not silently treated as safe).
"""
import json
import subprocess
import sys
import tempfile
import os

LIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aav_verify_lib.py")
HOST = "https://api.softwareequality.com"
MOUNT = "/apps/agentic-antivirus"

failures = []


def run(cmd):
    r = subprocess.run([sys.executable, LIB] + cmd, capture_output=True, text=True)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def expect(desc, cond):
    status = "PASS" if cond else "FAIL"
    print(f"{status}  {desc}")
    if not cond:
        failures.append(desc)


def redirect(location):
    code, out, err = run(["redirect-check", HOST, MOUNT, location])
    return code, out


# --- Redirect validation test cases -----------------------------------------------

code, out = redirect("https://api.softwareequality.com/apps/agentic-antivirus/")
expect("valid absolute AAV URL (mount root) is accepted", code == 0)

code, out = redirect("https://api.softwareequality.com/apps/agentic-antivirus/dashboard")
expect("valid absolute AAV URL (subpath) is accepted", code == 0)

code, out = redirect("/apps/agentic-antivirus/dashboard")
expect("valid relative AAV URL is accepted", code == 0)

code, out = redirect("https://evil.example.com/apps/agentic-antivirus/")
expect("external host is rejected", code == 1)

code, out = redirect("https://api.softwareequality.com/")
expect("root redirect (BAM) is rejected", code == 1)

code, out = redirect("/apps/agentic-antivirus-evil/")
expect("invalid path-prefix (mount-name-alike) is rejected", code == 1)

code, out = redirect("javascript://api.softwareequality.com/apps/agentic-antivirus/")
expect("unexpected scheme is rejected", code == 1)

code, out = redirect("//evil.example.com/apps/agentic-antivirus/")
expect("protocol-relative URL is rejected", code == 1)

code, out = redirect("not a url at all")
expect("malformed redirect value is rejected", code == 1)

code, out = redirect("")
expect("empty redirect value is rejected", code == 1)

code, out = redirect("/apps/agentic-antivirus")
expect("exact mount path with no trailing slash is accepted", code == 0)


# --- Leak detection test cases ------------------------------------------------------

def write_tmp(content):
    fd, path = tempfile.mkstemp()
    with os.fdopen(fd, "w") as f:
        f.write(content)
    return path

AAV_PAYLOAD = {"password": True, "google": {"client_id": "AAV-CLIENT-ID.apps.googleusercontent.com"}}
aav_body_path = write_tmp(json.dumps(AAV_PAYLOAD))

code, out, err = run(["leak-check", aav_body_path])
expect("leak-check extracts the AAV client_id", code == 0 and "AAV-CLIENT-ID" in out)
CLIENT_ID = "AAV-CLIENT-ID.apps.googleusercontent.com"

# Safe: BAM's own distinct response.
bam_body = write_tmp(json.dumps({"password": True, "saml": {"entity_id": "bam-saml"}}))
code, out, err = run(["leak-scan", CLIENT_ID, "200", bam_body])
expect("distinct BAM response is SAFE", code == 0)

# Safe: 404.
notfound_body = write_tmp(json.dumps({"detail": "Not Found"}))
code, out, err = run(["leak-scan", CLIENT_ID, "404", notfound_body])
expect("404 root response is SAFE", code == 0)

# Leak: exact same payload.
code, out, err = run(["leak-scan", CLIENT_ID, "200", aav_body_path])
expect("exact AAV payload at root is a LEAK", code == 1)

# Leak: client_id nested deep inside a larger, differently-shaped BAM response.
nested = {"apps": {"list": [{"name": "bam"}, {"name": "aav", "oauth": {"client_id": CLIENT_ID}}]}}
nested_body = write_tmp(json.dumps(nested))
code, out, err = run(["leak-scan", CLIENT_ID, "200", nested_body])
expect("client_id nested inside a larger differently-shaped response is a LEAK", code == 1)

# Leak: client_id present as a substring within a larger string value.
substring_body = write_tmp(json.dumps({"debug": f"upstream config: client_id={CLIENT_ID} (cached)"}))
code, out, err = run(["leak-scan", CLIENT_ID, "200", substring_body])
expect("client_id embedded as a substring of a larger string is a LEAK", code == 1)

# Safe: same semantic content, different JSON whitespace/key order -- must not cause
# a false negative NOR a false positive; it's still a leak because client_id matches,
# proving the check is JSON-semantic rather than relying on exact-body string equality.
reordered = '{\n  "google" :  { "client_id" : "AAV-CLIENT-ID.apps.googleusercontent.com" },\n "password":true\n}'
reordered_body = write_tmp(reordered)
code, out, err = run(["leak-scan", CLIENT_ID, "200", reordered_body])
expect("leak is still detected despite JSON whitespace/key-order differences", code == 1)

# Server error: must NOT be silently treated as safe.
code, out, err = run(["leak-scan", CLIENT_ID, "500", bam_body])
expect("HTTP 500 at root is reported distinctly, not auto-passed", code == 2)


print()
if failures:
    print(f"{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
else:
    print("All redirect-validation and leak-detection unit tests passed.")
    sys.exit(0)
