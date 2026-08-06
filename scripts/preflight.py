#!/usr/bin/env python3
"""Check for the sole deterministic runtime without installing anything."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

SUPPORTED_RUNTIME_LINE = (0, 1)


def _recovery_commands() -> list[str]:
    runtime_root = Path(__file__).resolve().parents[1] / "assets" / "runtime"
    wheels = sorted(runtime_root.glob("supervised_project-0.1.*-py3-none-any.whl"))
    if len(wheels) == 1:
        wheel = str(wheels[0].resolve())
        return [
            f'pipx install --force "{wheel}"',
            f'uv tool install --force "{wheel}"',
        ]
    return [
        'pipx install --force "supervised-project>=0.1,<0.2"',
        'uv tool install --force "supervised-project>=0.1,<0.2"',
    ]


def _failure(error_code: str, message: str) -> int:
    print(
        json.dumps(
            {
                "status": "error",
                "error_code": error_code,
                "message": message,
                "required_distribution": "supervised-project",
                "required_runtime_line": "0.1.x",
                "recovery_commands": _recovery_commands(),
                "approval_required_before_install": True,
            },
            sort_keys=True,
        )
    )
    return 1


def main() -> int:
    executable = shutil.which("supervised")
    if executable is None:
        return _failure(
            "runtime_missing", "The deterministic supervised-project runtime is unavailable."
        )
    runtime_version = ""
    version_returncode = 1
    try:
        version_result = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            check=False,
            text=True,
            timeout=30,
        )
        runtime_version = version_result.stdout.strip()
        version_returncode = version_result.returncode
        runtime_line = tuple(int(item) for item in runtime_version.split(".")[:2])
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        runtime_line = ()
    if version_returncode != 0 or runtime_line != SUPPORTED_RUNTIME_LINE:
        return _failure(
            "runtime_incompatible",
            f"Runtime {runtime_version!r} is outside the supported 0.1.x line.",
        )
    try:
        resource_result = subprocess.run(
            [executable, "resources", "validate", "--format", "json"],
            capture_output=True,
            check=False,
            text=True,
            timeout=30,
        )
        resources = json.loads(resource_result.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return _failure(
            "runtime_incompatible", "The installed runtime resources failed validation."
        )
    if resource_result.returncode != 0 or resources.get("status") != "ok":
        return _failure(
            "runtime_incompatible", "The installed runtime resources failed validation."
        )
    print(
        json.dumps(
            {
                "status": "ok",
                "runtime_version": runtime_version,
                "validated_resources": resources["validated_count"],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
