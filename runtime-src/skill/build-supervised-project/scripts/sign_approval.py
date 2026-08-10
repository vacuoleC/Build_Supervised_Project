#!/usr/bin/env python3
"""Sign a candidate approval record with an Ed25519 private key.

Usage:
  python sign_approval.py --approval <approval.yaml> --private-key <hex> [--output <path>]

The private key is a 64-hex-char Ed25519 seed. Generate one with:
  python sign_approval.py --generate-keys
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from supervised_project.approvals import generate_keypair, sign_approval
from supervised_project.resources import load_yaml
from supervised_project.transactions.wal import stable_json_bytes


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approval", type=Path, help="Approval record YAML/JSON to sign")
    parser.add_argument("--private-key", help="Hex-encoded Ed25519 private key (64 hex chars)")
    parser.add_argument("--output", type=Path, help="Output path (default: <approval>.signed.json)")
    parser.add_argument("--generate-keys", action="store_true", help="Generate a new keypair and print it")
    return parser


def main() -> int:
    args = _parser().parse_args()
    if args.generate_keys:
        keys = generate_keypair()
        print(json.dumps(keys, indent=2))
        print("# Save the private key securely; never commit it.", file=sys.stderr)
        return 0
    if args.approval is None or not args.private_key:
        _parser().print_usage(sys.stderr)
        return 2
    try:
        approval = load_yaml(str(args.approval))
    except Exception as exc:
        print(f"approval load failed: {exc}", file=sys.stderr)
        return 1
    signed = sign_approval(approval, args.private_key)
    output = args.output or Path(str(args.approval) + ".signed.json")
    output.write_bytes(stable_json_bytes(signed))
    print(json.dumps({"status": "ok", "output": str(output), "public_key": signed["signature"]["public_key"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
