#!/usr/bin/env python3
"""Fake `oci` CLI, used only by test_oci_preflight_mock.py to exercise deploy/preflight.sh
without a live OCI tenancy. Dispatches on the exact subcommand path and the exact --query
strings preflight.sh actually uses, hand-matched from the real script rather than run through a
general JMESPath engine -- so this mock stays an explicit, auditable model of what preflight.sh
asks the real CLI for, not a black box that happens to produce the right numbers. If the real
script's query text ever changes, the matching branch below must be updated to match (a mismatch
fails loudly with "unrecognised query", not silently).

Scenario data is a JSON file named by the MOCK_OCI_SCENARIO environment variable, structured as:

    {
      "iam.compartment.get":          {"<compartment-id>": {...} | "__fail__", "default": {...}},
      "iam.region-subscription.list": {"default": [{"region-name": "..."}]},
      "iam.availability-domain.list": {"<compartment-id>": [{"name": "..."}], "default": [...]},
      "compute.shape.list":           {"default": [{"shape": "..."}]},
      "limits.resource-availability.get": {"<limit-name>": {"available": N}},
      "compute.image.list":           {"default": [{"display-name": "..."}]},
      "iam.compartment.list":         {"default": [{"id": "...", "lifecycle-state": "ACTIVE"}]},
      "bv.volume.list":               {"<compartment-id>": [{"size-in-gbs": N, "lifecycle-state": "..."}]},
      "bv.boot-volume.list":          {"<compartment-id>|<availability-domain>": [...]},
      "lb.load-balancer.list":        {"<compartment-id>": [...]},
      "compute.instance.list":        {"<compartment-id>": [...]},
      "os.ns.get":                    {"default": "<namespace-string>"},
      "os.bucket.get":                {"<bucket-name>": {...} | "__fail__", "default": {...}}
    }

Any leaf value of the literal string "__fail__" makes this mock exit 1 with a message on stderr,
simulating a real OCI API/permission failure for that one call -- this is how the fail-closed
tests below prove preflight.sh stops rather than silently treating the failure as "no resources".
"""
from __future__ import annotations

import json
import os
import re
import sys


def parse_args(argv: list[str]) -> tuple[str, dict[str, object]]:
    cmd_parts: list[str] = []
    i = 0
    while i < len(argv) and not argv[i].startswith("--"):
        cmd_parts.append(argv[i])
        i += 1
    flags: dict[str, object] = {}
    while i < len(argv):
        if argv[i].startswith("--"):
            key = argv[i][2:]
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                flags[key] = argv[i + 1]
                i += 2
            else:
                flags[key] = True
                i += 1
        else:
            i += 1
    return ".".join(cmd_parts), flags


def resolve_data(cmd: str, flags: dict[str, object], table: dict[str, object]):
    if cmd == "limits.resource-availability.get":
        candidates = [flags.get("limit-name")]
    elif cmd == "bv.boot-volume.list":
        candidates = [f'{flags.get("compartment-id")}|{flags.get("availability-domain")}',
                      flags.get("compartment-id")]
    elif cmd == "os.bucket.get":
        candidates = [flags.get("bucket-name")]
    else:
        candidates = [flags.get("compartment-id")]
    for key in candidates:
        if isinstance(key, str) and key in table:
            return table[key]
    return table.get("default")


def emit(value, raw: bool) -> None:
    if raw:
        if value is None:
            print("null")
        elif isinstance(value, bool):
            print("true" if value else "false")
        elif isinstance(value, (dict, list)):
            print(json.dumps(value))
        else:
            print(value)
    else:
        print(json.dumps(value))


def main() -> int:
    scenario_path = os.environ.get("MOCK_OCI_SCENARIO")
    if not scenario_path:
        print("mock-oci: MOCK_OCI_SCENARIO not set", file=sys.stderr)
        return 2
    with open(scenario_path, encoding="utf-8") as f:
        scenario = json.load(f)

    cmd, flags = parse_args(sys.argv[1:])
    table = scenario.get(cmd)
    if table is None:
        print(f"mock-oci: unhandled command {cmd!r} (argv={sys.argv[1:]!r})", file=sys.stderr)
        return 2

    data = resolve_data(cmd, flags, table)
    if data is None:
        print(f"mock-oci: no scenario data for {cmd} (flags={flags!r})", file=sys.stderr)
        return 2
    if data == "__fail__":
        print(f"mock-oci: simulated OCI API failure for {cmd} (flags={flags!r})", file=sys.stderr)
        return 1

    query = flags.get("query")
    raw = "raw-output" in flags

    if query is None:
        emit({"data": data}, raw=False)
        return 0

    query = str(query)
    if cmd == "iam.compartment.get" and query == "data.id":
        emit(data.get("id") if isinstance(data, dict) else None, raw)
    elif cmd == "iam.region-subscription.list" and "length(@)" in query:
        m = re.search(r"=='([^']+)'", query)
        region = m.group(1) if m else None
        emit(sum(1 for r in data if r.get("region-name") == region), raw)
    elif cmd == "iam.availability-domain.list" and query == "data[0].name":
        emit(data[0]["name"] if data else None, raw)
    elif cmd == "compute.shape.list" and "shape==" in query:
        matches = [s["shape"] for s in data if s.get("shape") == "VM.Standard.A1.Flex"]
        emit(matches[0] if matches else None, raw)
    elif cmd == "limits.resource-availability.get" and query == "data.available":
        emit(data.get("available") if isinstance(data, dict) else None, raw)
    elif cmd == "compute.image.list" and query == 'data[0]."display-name"':
        emit(data[0]["display-name"] if data else None, raw)
    elif cmd == "os.ns.get" and query == "data":
        emit(data, raw)
    else:
        print(f"mock-oci: unrecognised query for {cmd}: {query!r}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
