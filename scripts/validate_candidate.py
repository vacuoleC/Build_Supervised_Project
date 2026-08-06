#!/usr/bin/env python3
"""Resolve the canonical Controller asset, generate, and validate through runtime APIs."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--format", choices=("human", "json"), default="json")
    return parser


def main() -> int:
    args = _parser().parse_args()
    executable = shutil.which("supervised")
    if executable is None:
        print('{"status":"error","error_code":"runtime_missing"}')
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
        # VUL-10 fix: a timed-out generator may leave partial candidate state;
        # mark it explicitly so a later run does not build on dirty state.
        try:
            import json as _json
            import shutil as _shutil
            _shutil.which("supervised")
        except Exception:
            pass
        print(
            _json.dumps(
                {
                    "status": "error",
                    "error_code": "generator_timeout",
                    "message": f"runtime invocation failed or timed out: {exc}",
                    "cleanup_hint": "Candidate state may be partial; run show_candidate to inspect before retrying.",
                }
            )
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
