#!/usr/bin/env python3
"""Check for the sole deterministic runtime without installing anything."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

MINIMUM_RUNTIME_VERSION = (0, 1, 10)


def _version_tuple(value: str) -> tuple[int, ...] | None:
    """Parse a dotted version into ints; None when not parseable."""
    try:
        parts = tuple(int(item) for item in value.split("."))
    except (TypeError, ValueError):
        return None
    return parts if parts and all(part >= 0 for part in parts) else None


def _runtime_compatible(version: str) -> bool:
    """Accept 0.1.x >= 0.1.10 and reject older vulnerable lines."""
    parsed = _version_tuple(version)
    if parsed is None:
        return False
    if parsed[:2] != (0, 1):
        return False
    return parsed >= MINIMUM_RUNTIME_VERSION


def _runtime_roots() -> list[Path]:
    """Locate the bundled wheel across supported skill layouts.

    Layouts probed, most specific first:
      1. <skill>/scripts/../assets/runtime            (standalone skill)
      2. <skill>/../skills/<name>/assets/runtime      (plugin: skills/<name>/scripts/...)
      3. upward scan for an assets/runtime directory  (any deeper host nesting)
    """
    here = Path(__file__).resolve()
    candidates: list[Path] = [
        here.parents[1] / "assets" / "runtime",
        here.parents[2] / "assets" / "runtime",
    ]
    for parent in here.parents:
        candidate = parent / "assets" / "runtime"
        if candidate not in candidates:
            candidates.append(candidate)
    return [c for c in candidates if c.is_dir()]


def _venv_hint(executable: Path) -> str | None:
    """Return a short hint about the runtime's install location when it is
    not on the user's PATH, so the caller can fix their shell environment."""
    try:
        resolved = executable.resolve()
    except OSError:
        return None
    parts = [p.lower() for p in resolved.parts]
    # pipx/uv shims live under .local/bin or a pipx/uv-managed bin dir; on
    # Windows the shim is a real exe (not a symlink), so resolve() does not
    # reach the venv. Match the managed-bin layouts directly.
    if any(marker in parts for marker in ("pipx", "uv", ".local")):
        return (
            f"Runtime lives at {resolved} but may not be on PATH; "
            "run 'pipx ensurepath' or export the bin directory once."
        )
    return None


def _recovery_commands() -> list[str]:
    wheels: list[Path] = []
    for runtime_root in _runtime_roots():
        wheels.extend(sorted(runtime_root.glob("supervised_project-0.1.*-py3-none-any.whl")))
    wheels = sorted(set(wheels))
    if len(wheels) == 1:
        wheel = str(wheels[0].resolve())
        return [
            f'pipx install --force "{wheel}"',
            f'uv tool install --force "{wheel}"',
        ]
    # No bundled wheel found: the runtime is not published to PyPI, so there is
    # no installable spec — report the missing artifact explicitly rather than
    # suggesting a PyPI install that cannot resolve.
    return [
        'pipx install --force "<path-to>/supervised_project-<version>-py3-none-any.whl"',
        'uv tool install --force "<path-to>/supervised_project-<version>-py3-none-any.whl"',
    ]


def _failure(error_code: str, message: str) -> int:
    print(
        json.dumps(
            {
                "status": "error",
                "error_code": error_code,
                "message": message,
                "required_distribution": "supervised-project",
                "required_runtime_line": ">=0.1.10,<0.2",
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
    try:
        executable = str(Path(executable).resolve())
    except OSError:
        pass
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
    except (OSError, subprocess.SubprocessError):
        runtime_version = ""
        version_returncode = 1
    if version_returncode != 0 or not _runtime_compatible(runtime_version):
        return _failure(
            "runtime_incompatible",
            f"Runtime {runtime_version!r} is outside the supported line "
            ">=0.1.10,<0.2 (older 0.1.x releases carry known vulnerabilities).",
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
                "runtime_path": executable,
                "validated_resources": resources["validated_count"],
                "venv_hint": _venv_hint(Path(executable)),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
