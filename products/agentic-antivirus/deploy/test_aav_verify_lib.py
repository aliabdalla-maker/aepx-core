#!/usr/bin/env python3
"""Unit tests for AAV verification URL canonicalization and response classification."""
import json
import os
import subprocess
import sys
import tempfile

LIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aav_verify_lib.py")
HOST = "https://api.softwareequality.com"
MOUNT = "/apps/agentic-antivirus"
failures = []


def run(cmd):
    result = subprocess.run([sys.executable, LIB] + cmd, capture_output=True, text=True)
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def expect(description, condition):
    print(f"{'PASS' if condition else 'FAIL'}  {description}")
    if not condition:
        failures.append(description)


def redirect(location):
    return run(["redirect-check", HOST, MOUNT, location])


def write_tmp(content):
    fd, path = tempfile.mkstemp()
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(content)
    return path


valid = [
    ("https://api.softwareequality.com/apps/agentic-antivirus/", 0, "absolute AAV mount"),
    ("https://api.softwareequality.com/apps/agentic-antivirus/dashboard", 0, "absolute AAV subpath"),
    ("/apps/agentic-antivirus/dashboard", 0, "relative AAV subpath"),
    ("/apps/agentic-antivirus", 0, "mount without trailing slash"),
    ("https://api.softwareequality.com:443/apps/agentic-antivirus/", 0, "explicit default HTTPS port"),
]
invalid = [
    ("https://evil.example.com/apps/agentic-antivirus/", "external host"),
    ("http://api.softwareequality.com/apps/agentic-antivirus/", "scheme downgrade"),
    ("https://api.softwareequality.com:444/apps/agentic-antivirus/", "unexpected port"),
    ("https://user@api.softwareequality.com/apps/agentic-antivirus/", "userinfo authority"),
    ("https://api.softwareequality.com@evil.example/apps/agentic-antivirus/", "userinfo host confusion"),
    ("https://api.softwareequality.com/apps/agentic-antivirus-evil/", "mount prefix lookalike"),
    ("https://api.softwareequality.com/apps/agentic-antivirus/%2e%2e/admin", "encoded traversal"),
    ("/apps/agentic-antivirus/%252e%252e/admin", "double-encoded traversal"),
    ("/apps/agentic-antivirus/%2f..%2fadmin", "encoded separators"),
    ("/apps/agentic-antivirus/%5c..%5cadmin", "encoded backslashes"),
    (r"/apps/agentic-antivirus\..\admin", "raw backslashes"),
    ("/apps/agentic-antivirus/%ZZ", "malformed percent encoding"),
    ("//evil.example/apps/agentic-antivirus/", "protocol-relative URL"),
    ("javascript://api.softwareequality.com/apps/agentic-antivirus/", "unexpected scheme"),
    ("not a url at all", "relative URL without leading slash"),
    ("", "empty URL"),
]

for url, expected, description in valid:
    code, out, err = redirect(url)
    expect(f"{description} accepted", code == expected)
for url, description in invalid:
    code, out, err = redirect(url)
    expect(f"{description} rejected", code == 1)

client_id = "AAV-CLIENT-ID.apps.googleusercontent.com"
aav_body = write_tmp(json.dumps({"google": {"client_id": client_id}}))
bam_body = write_tmp(json.dumps({"password": True, "saml": {"entity_id": "bam-saml"}}))
notfound_body = write_tmp(json.dumps({"detail": "Not Found"}))
leak_nested = write_tmp(json.dumps({"apps": [{"oauth": {"client_id": client_id}}]}))
leak_substring = write_tmp(json.dumps({"debug": f"client_id={client_id} cached"}))
reordered = write_tmp('{\n "google": {"client_id": "' + client_id + '"}, "password": true }')

expect("200 distinct BAM response is SAFE", run(["leak-scan", client_id, "200", bam_body])[0] == 0)
expect("404 response is SAFE", run(["leak-scan", client_id, "404", notfound_body])[0] == 0)
expect("AAV client ID in response is LEAK", run(["leak-scan", client_id, "200", aav_body])[0] == 1)
expect("nested client ID is LEAK", run(["leak-scan", client_id, "200", leak_nested])[0] == 1)
expect("client ID substring is LEAK", run(["leak-scan", client_id, "200", leak_substring])[0] == 1)
expect("reformatted JSON leak is detected", run(["leak-scan", client_id, "200", reordered])[0] == 1)
expect("5xx is SERVER_ERROR", run(["leak-scan", client_id, "503", bam_body])[0] == 2)
for status in ("301", "302", "400", "401", "403", "429", "204", "000", "n/a"):
    code, out, err = run(["leak-scan", client_id, status, bam_body])
    expect(f"HTTP status {status} is UNEXPECTED_RESPONSE", code == 3 and "UNEXPECTED_RESPONSE" in out)

print()
if failures:
    print(f"{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("All redirect and leak-scan security tests passed.")
