#!/usr/bin/env python3
"""Read-only AAV production verification helpers.

Exit codes for leak-scan: 0 SAFE, 1 LEAK, 2 SERVER_ERROR, 3 UNEXPECTED_RESPONSE.
Redirect validation canonicalizes paths and rejects traversal and authority tricks.
"""
from __future__ import annotations

import json
import re
import sys
from urllib.parse import unquote, urlsplit


SAFE_ROOT_STATUSES = {200, 404}
_BAD_PERCENT = re.compile(r"%(?![0-9a-fA-F]{2})")
_ENCODED_SEPARATOR = re.compile(r"%(?:2f|5c)", re.IGNORECASE)


def _find_value_recursive(obj, needle):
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
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: could not parse AAV providers response as JSON: {exc}", file=sys.stderr)
        return 2
    google = data.get("google") if isinstance(data, dict) else None
    client_id = google.get("client_id") if isinstance(google, dict) else None
    if not isinstance(client_id, str) or not client_id:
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
        status = int(root_status)
    except (TypeError, ValueError):
        print(f"UNEXPECTED_RESPONSE invalid HTTP status {root_status!r}")
        return 3

    if 500 <= status <= 599:
        print(f"SERVER_ERROR root endpoint returned HTTP {status}")
        return 2
    if status not in SAFE_ROOT_STATUSES:
        print(f"UNEXPECTED_RESPONSE root endpoint returned non-allowlisted HTTP {status}")
        return 3
    if not client_id:
        print("UNEXPECTED_RESPONSE empty AAV client_id supplied")
        return 3

    try:
        with open(body_path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except OSError as exc:
        print(f"UNEXPECTED_RESPONSE could not read root response body: {exc}", file=sys.stderr)
        return 3

    try:
        parsed = json.loads(raw)
        leaked = _find_value_recursive(parsed, client_id)
    except json.JSONDecodeError:
        leaked = client_id in raw
    if leaked:
        print(f"LEAK AAV client_id exposed in root endpoint response (HTTP {status})")
        return 1
    print(f"SAFE AAV client_id not found in root endpoint response (HTTP {status})")
    return 0


def _canonical_path(path: str) -> tuple[str | None, str | None]:
    """Return repeatedly-decoded path or a rejection reason.

    Encoded separators are rejected rather than normalized because proxies and app
    servers can disagree about when they decode them.
    """
    if not path.startswith("/"):
        return None, "path is not absolute"
    if "\\\\" in path:
        return None, "backslash in path"
    if _BAD_PERCENT.search(path):
        return None, "malformed percent encoding"
    if _ENCODED_SEPARATOR.search(path):
        return None, "encoded path separator"
    decoded = path
    for _ in range(5):
        next_path = unquote(decoded)
        if next_path == decoded:
            break
        if "\\\\" in next_path:
            return None, "encoded backslash in path"
        if _BAD_PERCENT.search(next_path):
            return None, "malformed nested percent encoding"
        if _ENCODED_SEPARATOR.search(next_path):
            return None, "nested encoded path separator"
        decoded = next_path
    else:
        if re.search(r"%[0-9a-fA-F]{2}", decoded):
            return None, "excessively nested percent encoding"
    if any(segment in (".", "..") for segment in decoded.split("/")):
        return None, "dot segment traversal"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in decoded):
        return None, "control character in path"
    return decoded, None


def _normalized_port(parts) -> int | None:
    try:
        port = parts.port
    except ValueError:
        raise ValueError("invalid port")
    if port is not None:
        return port
    return 443 if parts.scheme.lower() == "https" else 80 if parts.scheme.lower() == "http" else None


def cmd_redirect_check(args):
    if len(args) != 3:
        print("usage: redirect-check <expected_host> <aav_mount> <location>", file=sys.stderr)
        return 2
    expected_host, aav_mount, location = args
    if not location or location != location.strip():
        print("INVALID empty or whitespace-padded redirect destination")
        return 1
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in location) or "\\\\" in location:
        print("INVALID control character or backslash in redirect")
        return 1
    if _BAD_PERCENT.search(location):
        print("INVALID malformed percent encoding")
        return 1

    try:
        expected = urlsplit(expected_host)
        target = urlsplit(location)
        if expected.scheme.lower() not in ("https", "http") or not expected.hostname:
            raise ValueError("invalid expected host")
        if expected.username is not None or expected.password is not None:
            raise ValueError("credentials in expected host")
        expected_port = _normalized_port(expected)
    except ValueError as exc:
        print(f"INVALID malformed URL authority: {exc}")
        return 1

    mount = aav_mount.rstrip("/")
    if not mount.startswith("/") or mount == "/" or any(s in (".", "..") for s in mount.split("/")):
        print("INVALID AAV mount configuration")
        return 1

    if location.startswith("//"):
        print("INVALID protocol-relative redirect")
        return 1
    if target.scheme or target.netloc:
        if not target.scheme or not target.netloc:
            print("INVALID incomplete absolute URL")
            return 1
        try:
            target_port = _normalized_port(target)
        except ValueError as exc:
            print(f"INVALID redirect authority: {exc}")
            return 1
        if target.username is not None or target.password is not None:
            print("INVALID redirect contains user information")
            return 1
        if target.scheme.lower() != expected.scheme.lower():
            print(f"INVALID redirect scheme {target.scheme!r} does not match expected {expected.scheme!r}")
            return 1
        if (target.hostname or "").lower() != expected.hostname.lower() or target_port != expected_port:
            print(f"INVALID redirect authority {target.netloc!r} does not match expected host")
            return 1
        raw_path = target.path or "/"
    else:
        if not location.startswith("/"):
            print("INVALID relative redirect without leading slash")
            return 1
        raw_path = target.path

    path, problem = _canonical_path(raw_path)
    if problem:
        print(f"INVALID redirect path: {problem}")
        return 1
    if path == "/" or path == "":
        print("INVALID redirect targets the root application (BAM)")
        return 1
    if path == mount or path == mount + "/":
        print("OK redirect targets the AAV mount root")
        return 0
    if path.startswith(mount + "/"):
        print("OK redirect stays within the AAV mount")
        return 0
    print(f"INVALID redirect path is outside the AAV mount boundary: {path!r}")
    return 1


COMMANDS = {"leak-check": cmd_leak_check, "leak-scan": cmd_leak_scan, "redirect-check": cmd_redirect_check}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(f"usage: {sys.argv[0]} <{'|'.join(COMMANDS)}> ...", file=sys.stderr)
        return 2
    return COMMANDS[sys.argv[1]](sys.argv[2:])


if __name__ == "__main__":
    sys.exit(main())
