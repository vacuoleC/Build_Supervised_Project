#!/usr/bin/env python3
"""Thin stable entry for approved transactional materialization."""

from __future__ import annotations

import subprocess
import sys

from _runtime import resolve_runtime


def main() -> int:
    arguments = ["candidate", "materialize", *sys.argv[1:]]
    if "--format" not in arguments:
        arguments.extend(("--format", "json"))
    executable, error_code = resolve_runtime()
    if executable is None:
        print(f'{{"status":"error","error_code":"{error_code}"}}')
        return 1
    return subprocess.run([executable, *arguments], check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
