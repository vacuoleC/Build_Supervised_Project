#!/usr/bin/env python3
"""Shared runtime resolution for the thin wrapper scripts.

VUL-06: each wrapper used to resolve `supervised` from PATH independently,
so a PATH change after preflight could silently switch the executable the
wrapper actually invokes. This module prefers the preflight-verified
absolute path (runtime_path) and only falls back to a PATH lookup when
preflight output is unavailable.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path


def resolve_runtime() -> tuple[str | None, str | None]:
    """Return (executable, error_code).

    Priority:
      1. runtime_path reported by scripts/preflight.py (verified version
         and resources at preflight time)
      2. `supervised` found on PATH (fallback only)
    """
    preflight = Path(__file__).with_name("preflight.py")
    try:
        result = subprocess.run(
            [sys.executable, str(preflight)],
            capture_output=True,
            check=False,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        # R-01: preflight unavailable (timeout, crash) must fail closed; a
        # fresh PATH lookup could pick up an unverified executable.
        return None, "runtime_preflight_failed"
    if result is not None and result.returncode == 0:
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            payload = None
        if payload and payload.get("status") == "ok" and payload.get("runtime_path"):
            return payload["runtime_path"], None
        if payload and payload.get("error_code"):
            return None, payload["error_code"]
    elif result is not None and result.returncode != 0:
        # Preflight explicitly rejected the runtime (e.g. an old vulnerable
        # version on PATH): do not fall back to a fresh PATH lookup, which
        # could silently pick up the very executable preflight rejected.
        return None, "runtime_incompatible"
    executable = shutil.which("supervised")
    if executable is None:
        return None, "runtime_missing"
    return executable, None
