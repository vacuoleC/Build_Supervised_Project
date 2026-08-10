"""Deterministic planners for the five project-local adapter installations."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from supervised_project.adapters.catalog import AdapterContract, adapter_contracts
from supervised_project.errors import SupervisedError
from supervised_project.installation.core import InstallOperation

VersionDetector = Callable[[AdapterContract], str | None]
_VERSION = re.compile(r"(?<![0-9])([0-9]+(?:\.[0-9]+){1,3}(?:[-+][0-9A-Za-z.-]+)?)")


class BuiltinAdapterPlanner:
    """Plan exact copies from generated adapter sources to host-discovered paths."""

    adapter_version = "0.1.0"

    def __init__(
        self,
        contract: AdapterContract,
        *,
        version_detector: VersionDetector | None = None,
    ) -> None:
        self.contract = contract
        self.adapter_id = contract.adapter_id
        self._version_detector = version_detector or detect_host_version
        self._detected_version: str | None = None

    def plan(
        self, project_root: Path, declaration: Mapping[str, Any]
    ) -> tuple[InstallOperation, ...]:
        """Return only project-local writes declared by the packaged contract."""

        if declaration.get("adapter_id") != self.adapter_id:
            raise SupervisedError(
                "adapter_declaration_invalid", "Planner and Controller declaration differ."
            )
        root = project_root.resolve()
        self._detected_version = self._version_detector(self.contract)
        operations: list[InstallOperation] = []
        for asset in self.contract.install_assets:
            source = root / Path(asset.project_source)
            try:
                payload = source.read_bytes()
            except OSError as exc:
                raise SupervisedError(
                    "adapter_source_missing",
                    f"Generated source for {self.adapter_id} is missing.",
                    details={"source_path": asset.project_source},
                ) from exc
            target = (root / Path(asset.target)).resolve()
            if not target.is_relative_to(root):
                raise SupervisedError(
                    "adapter_target_invalid", "A packaged adapter target escapes the project."
                )
            operations.append(
                InstallOperation(
                    adapter_id=self.adapter_id,
                    category=asset.category,
                    source_path=asset.project_source,
                    target_path=str(target),
                    source_sha256=hashlib.sha256(payload).hexdigest(),
                )
            )
        return tuple(operations)

    def detected_framework_version(self) -> str | None:
        """Return the version observed during the latest plan."""

        return self._detected_version


def detect_host_version(contract: AdapterContract) -> str | None:
    """Run declared read-only version commands and normalize the first version found."""

    for candidate in contract.version_commands:
        executable = shutil.which(candidate.command)
        if executable is None:
            continue
        try:
            result = subprocess.run(
                [executable, *candidate.args],
                capture_output=True,
                check=False,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        output = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
        match = _VERSION.search(output)
        if match is not None:
            return match.group(1)
    return None


def builtin_planners(
    *, version_detector: VersionDetector | None = None
) -> dict[str, BuiltinAdapterPlanner]:
    """Build planners for all five logical adapters."""

    return {
        adapter_id: BuiltinAdapterPlanner(contract, version_detector=version_detector)
        for adapter_id, contract in adapter_contracts().items()
    }
