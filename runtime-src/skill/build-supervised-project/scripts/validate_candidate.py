#!/usr/bin/env python3
"""Resolve the canonical Controller asset, generate, and validate through runtime APIs."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

from _runtime import resolve_runtime
from pathlib import Path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--format", choices=("human", "json"), default="json")
    return parser


def main() -> int:
    args = _parser().parse_args()
    executable, error_code = resolve_runtime()
    if executable is None:
        print(f'{{"status":"error","error_code":"{error_code}"}}')
        return 1
    template = Path(__file__).resolve().parents[1] / "assets" / "controller-SKILL.md.tmpl"
    try:
        generated = subprocess.run(
            [
                executable,
                "candidate",
                "generate",
                "--candidate",
                str(args.candidate),
                "--controller-template",
                str(template),
                "--format",
                args.format,
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # I-04: a timed-out or crashed generate may leave partially written
        # generated/ files. Report a machine-readable dirty marker plus an
        # idempotent cleanup command instead of silently returning.
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_code": "candidate_generation_incomplete",
                    "message": f"runtime invocation failed: {exc}",
                    "candidate_dirty": True,
                    "cleanup_command": (
                        f"supervised candidate show --candidate {args.candidate} --format json"
                    ),
                    "retry_advice": (
                        "Re-run this validator; a fresh generate overwrites the "
                        "generated/ tree only when hashes match, otherwise report drift."
                    ),
                }
            ),
            file=sys.stderr,
        )
        return 1
    if generated.returncode != 0:
        sys.stdout.write(generated.stdout)
        sys.stderr.write(generated.stderr)
        return generated.returncode
    return subprocess.run(
        [
            executable,
            "candidate",
            "validate",
            "--candidate",
            str(args.candidate),
            "--format",
            args.format,
        ],
        check=False,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
