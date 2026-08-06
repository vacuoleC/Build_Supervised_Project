#!/usr/bin/env python3
"""Thin stable entry for reconstructing a candidate view."""

from __future__ import annotations

import shutil
import subprocess
import sys


def main() -> int:
    arguments = ["candidate", "show", *sys.argv[1:]]
    if "--format" not in arguments:
        arguments.extend(("--format", "json"))
    executable = shutil.which("supervised")
    if executable is None:
        print('{"status":"error","error_code":"runtime_missing"}')
        return 1
    return subprocess.run([executable, *arguments], check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
