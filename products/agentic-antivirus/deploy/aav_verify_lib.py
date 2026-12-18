#!/usr/bin/env python3
"""Helper library for aav_production_verify.sh: JSON-aware OAuth-leak detection and
proper URL-based redirect validation. Invoked as a CLI so the bash script stays simple.

Usage:
  aav_verify_lib.py leak-check <aav_providers_body_file>
      Reads AAV's own scoped providers JSON, extracts google.client_id, prints it to
      stdout as CLIENT_ID=<value> (public identifier, not a secret) for the caller to
      search for at the root endpoint. Exits 1 if client_id cannot be found.

  aav_verify_lib.py leak-scan <client_id> <root_status> <root_body_file>
      Exit 0 ("SAFE") if the given client_id is not present anywhere in the root
      response (as JSON, recursively through nested objects/arrays/values, or as a
      raw substring if the body is not valid JSON). Exit 1 ("LEAK") if found.
      Exit 2 ("SERVER_ERROR") if root_status is 5xx -- an unexpected server error is
      never silently treated as "safe", and is reported as a distinct failure mode.
      Never prints the full body (avoids dumping OAuth configuration); only the
      verdict and, on LEAK, which exact value matched.

  aav_verify_lib.py redirect-check <expected_host> <aav_mount> <location>
      Validates a Location header value against the AAV mount, using proper URL
      parsing (scheme/host/path boundary) rather than string-prefix matching. Exits 0
      and prints OK for a valid in-mount destination (absolute or relative). Exits 1
      and prints the specific reason for anything else: external host, root redirect,
      invalid path-prefix (e.g. /apps/agentic-antivirus-evil), malformed URL, or an
      unexpected scheme.
"""
import json
import sys
from urllib.parse import urlparse


def _find_value_recursive(obj, needle):
    """True if `needle` appears as a string value (or substring of one) anywhere in
    a parsed JSON structure, at any nesting depth, in objects, arrays or scalars."""
    if isinstance(obj, dict):
        return any(_find_value_recursive(v, needle) for v in obj.values())
    if isinstance(obj, list):
        return any(_find_value_recursive(v, needle) for v in obj)
    if isinstance(obj, str):
        return needle in obj
    return False


def cmd_leak_check(args):
    if len(args) != 1:
        print("usage: leak-check <aav_providers_body_file>", file=sys.stderr)
        return 2
    try:
        with open(args[0], "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"ERROR: could not parse AAV providers response as JSON: {e}", file=sys.stderr)
        return 2
    client_id = (data.get("google") or {}).get("client_id") if isinstance(data, dict) else None
    if not client_id:
        print("ERROR: AAV providers response did not contain google.client_id", file=sys.stderr)
        return 1
    print(f"CLIENT_ID={client_id}")
    return 0


def cmd_leak_scan(args):
    if len(args) != 3:
        print("usage: leak-scan <client_id> <root_status> <root_body_file>", file=sys.stderr)
        return 2
    client_id, root_status, body_path = args
    try:
        status_int = int(root_status)
    except ValueError:
        status_int = 0
    if 500 <= status_int < 600:
        print(f"SERVER_ERROR root endpoint returned HTTP {root_status} -- not evaluated as safe or leaking")
        return 2
    try:
        with open(body_path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except OSError as e:
        print(f"ERROR: could not read root response body: {e}", file=sys.stderr)
        return 2
    leaked = False
    try:
        parsed = json.loads(raw)
        leaked = _find_value_recursive(parsed, client_id)
    except json.JSONDecodeError:
        # Non-JSON root response (plain HTML, etc.) -- fall back to a raw substring
        # search, since a leak could in principle appear in any response format.
        leaked = client_id in raw
    if leaked:
        print(f"LEAK the AAV client_id ({client_id}) is exposed in the root endpoint's response")
        return 1
    print("SAFE AAV client_id not found in the root endpoint's response")
    return 0


def cmd_redirect_check(args):
    if len(args) != 3:
        print("usage: redirect-check <expected_host> <aav_mount> <location>", file=sys.stderr)
        return 2
    expected_host, aav_mount, location = args
    aav_mount = aav_mount.rstrip("/")
    if not location:
        print("INVALID empty redirect destination")
        return 1

    expected = urlparse(expected_host)
    target = urlparse(location)

    if target.scheme and target.netloc:
        # Absolute URL: scheme and host must match the production host exactly.
        if target.scheme not in ("https", "http"):
            print(f"INVALID unexpected scheme: {target.scheme!r}")
            return 1
        if target.scheme == "https" and expected.scheme == "https" and target.netloc != expected.netloc:
            print(f"INVALID redirect to external host: {target.netloc!r} (expected {expected.netloc!r})")
            return 1
        if target.netloc != expected.netloc:
            print(f"INVALID redirect to external host: {target.netloc!r} (expected {expected.netloc!r})")
            return 1
        path = target.path
    elif location.startswith("//"):
        # Protocol-relative URL -- always treat as external/untrusted.
        print(f"INVALID protocol-relative redirect: {location!r}")
        return 1
    elif location.startswith("/"):
        path = location
    else:
        print(f"INVALID malformed or relative-without-leading-slash redirect: {location!r}")
        return 1

    path = path.split("?", 1)[0].split("#", 1)[0]  # ignore query/fragment for the path check

    if path == "/":
        print("INVALID redirect targets the root application (BAM)")
        return 1
    if path == aav_mount or path == aav_mount + "/":
        print("OK redirect targets the AAV mount root")
        return 0
    if path.startswith(aav_mount + "/"):
        print("OK redirect stays within the AAV mount")
        return 0
    # Catches /apps/agentic-antivirus-evil and similar prefix-but-not-boundary cases.
    print(f"INVALID redirect path is outside the AAV mount boundary: {path!r}")
    return 1


COMMANDS = {
    "leak-check": cmd_leak_check,
    "leak-scan": cmd_leak_scan,
    "redirect-check": cmd_redirect_check,
}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(f"usage: {sys.argv[0]} <{'|'.join(COMMANDS)}> ...", file=sys.stderr)
        return 2
    return COMMANDS[sys.argv[1]](sys.argv[2:])


if __name__ == "__main__":
    sys.exit(main())
