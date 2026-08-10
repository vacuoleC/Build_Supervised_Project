"""Dry-run-first adapter installation with exact local registry truth."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Protocol, cast

from supervised_project.errors import SupervisedError
from supervised_project.ledger import canonical_bytes
from supervised_project.registry import LocalRegistry
from supervised_project.resources.validation import validate_instance
from supervised_project.transactions.wal import atomic_write_bytes, stable_json_bytes

_CATEGORIES = frozenset(
    {"project_file", "user_framework_config", "global_registry", "hook_registration", "path_entry"}
)


@dataclass(frozen=True)
class InstallOperation:
    """One exact file write proposed by a versioned adapter planner."""

    adapter_id: str
    category: str
    source_path: str
    target_path: str
    source_sha256: str

    def as_dict(self) -> dict[str, str]:
        return {
            "adapter_id": self.adapter_id,
            "category": self.category,
            "source_path": self.source_path,
            "target_path": self.target_path,
            "source_sha256": self.source_sha256,
        }


class AdapterPlanner(Protocol):
    """Stage 4 adapters implement this deterministic planning boundary."""

    adapter_id: str
    adapter_version: str

    def plan(
        self, project_root: Path, declaration: Mapping[str, Any]
    ) -> Sequence[InstallOperation]: ...

    def detected_framework_version(self) -> str | None: ...


@dataclass(frozen=True)
class InstallationPlan:
    """Immutable dry-run result that must be approved by its hash."""

    project_uid: str
    project_root: str
    workspace_instance_id: str
    controller_manifest_hash: str
    adapter_ids: tuple[str, ...]
    operations: tuple[dict[str, Any], ...]
    registry_operation: dict[str, Any]
    can_apply: bool
    blockers: tuple[dict[str, Any], ...]
    repair: bool
    plan_hash: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "kind": "installation-plan",
            "project_uid": self.project_uid,
            "project_root": self.project_root,
            "workspace_instance_id": self.workspace_instance_id,
            "controller_manifest_hash": self.controller_manifest_hash,
            "adapter_ids": list(self.adapter_ids),
            "operations": [copy.deepcopy(item) for item in self.operations],
            "registry_operation": copy.deepcopy(self.registry_operation),
            "can_apply": self.can_apply,
            "blockers": [copy.deepcopy(item) for item in self.blockers],
            "repair": self.repair,
            "plan_hash": self.plan_hash,
        }


class InstallationManager:
    """Plan, apply, repair, and uninstall only manifest-declared adapters."""

    def __init__(
        self,
        project_root: Path,
        *,
        registry: LocalRegistry | None = None,
        planners: Mapping[str, AdapterPlanner] | None = None,
    ) -> None:
        self.project_root = project_root.resolve()
        self.registry = registry or LocalRegistry()
        self.planners = dict(planners or {})

    def plan(
        self,
        *,
        workspace_instance_id: str,
        adapter_ids: Sequence[str] | None = None,
        repair: bool = False,
    ) -> InstallationPlan:
        """Produce a no-write plan and classify every concrete target."""

        self._validate_uuid(workspace_instance_id, "workspace_instance_id")
        manifest, manifest_hash = self._load_manifest()
        project_uid = cast(str, manifest["project_uid"])
        managed_sources = {
            cast(str, item["path"]): cast(str, item["sha256"])
            for item in cast(list[dict[str, Any]], manifest["managed_files"])
        }
        declarations = {
            cast(str, item["adapter_id"]): item
            for item in cast(list[dict[str, Any]], manifest["adapters"])
        }
        selected = tuple(sorted(adapter_ids if adapter_ids is not None else declarations))
        if len(selected) != len(set(selected)):
            raise SupervisedError(
                "adapter_selection_invalid", "Adapter selection contains duplicates."
            )
        undeclared = sorted(set(selected) - set(declarations))
        if undeclared:
            raise SupervisedError(
                "adapter_not_declared",
                "Only adapters declared by controller_manifest.json may be installed.",
                details={"adapter_ids": undeclared},
            )

        registry_entries = self.registry.read()
        exact_entry = next(
            (entry for entry in registry_entries if Path(entry.project_root) == self.project_root),
            None,
        )
        overlapping_roots = sorted(
            entry.project_root
            for entry in registry_entries
            if Path(entry.project_root) != self.project_root
            and (
                self.project_root.is_relative_to(Path(entry.project_root))
                or Path(entry.project_root).is_relative_to(self.project_root)
            )
        )
        stale_matches = [
            entry
            for entry in registry_entries
            if entry.project_uid == project_uid
            and entry.controller_manifest_hash == manifest_hash
            and not Path(entry.project_root).exists()
        ]
        registry_operation: dict[str, Any] = {
            "category": "global_registry",
            "action": "update" if exact_entry is not None else "register",
            "registry_path": str(self.registry.path),
            "source_project_root": None,
            "target_project_root": str(self.project_root),
            "project_uid": project_uid,
            "controller_manifest_hash": manifest_hash,
        }
        registry_blockers: list[dict[str, Any]] = []
        ownership_entry = exact_entry
        if exact_entry is not None and exact_entry.project_uid != project_uid:
            registry_blockers.append(
                {
                    "code": "registry_root_conflict",
                    "project_root": str(self.project_root),
                    "existing_project_uid": exact_entry.project_uid,
                }
            )
            ownership_entry = None
        if overlapping_roots:
            registry_blockers.append(
                {
                    "code": "nested_project_root_forbidden",
                    "project_root": str(self.project_root),
                    "overlapping_roots": overlapping_roots,
                }
            )
        if repair and exact_entry is None and stale_matches:
            registry_operation["action"] = "repair_moved_clone"
            registry_operation["source_project_root"] = (
                stale_matches[0].project_root if len(stale_matches) == 1 else None
            )
            if len(stale_matches) == 1:
                ownership_entry = stale_matches[0]
            else:
                registry_blockers.append(
                    {
                        "code": "moved_clone_binding_ambiguous",
                        "matching_roots": sorted(entry.project_root for entry in stale_matches),
                    }
                )

        previous_hashes: dict[str, str] = {}
        previous_owners: dict[str, str] = {}
        if ownership_entry is not None:
            for adapter in ownership_entry.installed_adapters:
                adapter_id = cast(str, adapter["adapter_id"])
                for path, digest in cast(dict[str, str], adapter["installed_hashes"]).items():
                    previous_hashes[path] = digest
                    previous_owners[os.path.normcase(path)] = adapter_id

        operations: list[dict[str, Any]] = []
        blockers: list[dict[str, Any]] = registry_blockers
        target_owners: dict[str, str] = {}
        for adapter_id in selected:
            planner = self.planners.get(adapter_id)
            if planner is None:
                blockers.append({"code": "adapter_backend_unavailable", "adapter_id": adapter_id})
                continue
            if planner.adapter_id != adapter_id:
                raise SupervisedError(
                    "adapter_backend_mismatch", "Adapter planner identity does not match its key."
                )
            for operation in planner.plan(self.project_root, declarations[adapter_id]):
                self._validate_operation(operation, adapter_id, managed_sources)
                target_key = os.path.normcase(str(Path(operation.target_path)))
                existing_owner = previous_owners.get(target_key)
                if existing_owner is not None and existing_owner != adapter_id:
                    raise SupervisedError(
                        "installation_target_ownership_conflict",
                        "An installation target is already managed by another adapter.",
                        details={
                            "target_path": operation.target_path,
                            "existing_adapter_id": existing_owner,
                            "requested_adapter_id": adapter_id,
                        },
                    )
                previous_owner = target_owners.get(target_key)
                if previous_owner is not None:
                    raise SupervisedError(
                        "installation_target_duplicated",
                        "More than one adapter operation declares the same concrete target.",
                        details={
                            "target_path": operation.target_path,
                            "adapter_ids": [previous_owner, adapter_id],
                        },
                    )
                target_owners[target_key] = adapter_id
                classification, target_sha256 = self._classify_target(operation, previous_hashes)
                item: dict[str, Any] = operation.as_dict()
                item["classification"] = classification
                item["target_sha256"] = target_sha256
                operations.append(item)
                if classification in {"path_type_conflict", "user_owned"}:
                    blockers.append(
                        {
                            "code": f"installation_{classification}",
                            "adapter_id": adapter_id,
                            "target_path": operation.target_path,
                        }
                    )
                elif classification == "modified_managed" and not repair:
                    blockers.append(
                        {
                            "code": "installation_repair_required",
                            "adapter_id": adapter_id,
                            "target_path": operation.target_path,
                        }
                    )

        operations.sort(key=lambda item: (item["adapter_id"], item["target_path"]))
        subject = {
            "project_uid": project_uid,
            "project_root": str(self.project_root),
            "workspace_instance_id": workspace_instance_id,
            "controller_manifest_hash": manifest_hash,
            "adapter_ids": list(selected),
            "operations": operations,
            "registry_operation": registry_operation,
            "repair": repair,
        }
        plan_hash = hashlib.sha256(canonical_bytes(subject)).hexdigest()
        return InstallationPlan(
            project_uid=project_uid,
            project_root=str(self.project_root),
            workspace_instance_id=workspace_instance_id,
            controller_manifest_hash=manifest_hash,
            adapter_ids=selected,
            operations=tuple(operations),
            registry_operation=registry_operation,
            can_apply=not blockers,
            blockers=tuple(blockers),
            repair=repair,
            plan_hash=plan_hash,
        )

    def apply(
        self,
        plan: InstallationPlan,
        *,
        approved_plan_hash: str,
        approved: bool,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Apply exactly one unchanged dry-run plan after explicit approval."""

        if not approved or approved_plan_hash != plan.plan_hash:
            raise SupervisedError(
                "installation_approval_mismatch",
                "Installation approval must bind the exact dry-run plan hash.",
            )
        try:
            current = self.plan(
                workspace_instance_id=plan.workspace_instance_id,
                adapter_ids=plan.adapter_ids,
                repair=plan.repair,
            )
        except SupervisedError as exc:
            if exc.code in {"installation_source_not_managed", "adapter_source_missing"}:
                raise SupervisedError(
                    "installation_plan_changed",
                    "Installation sources changed after dry-run; request a new approval.",
                ) from exc
            raise
        if current.plan_hash != plan.plan_hash:
            raise SupervisedError(
                "installation_plan_changed",
                "Installation targets changed after dry-run; request a new approval.",
            )
        if not current.can_apply:
            raise SupervisedError(
                "installation_blocked",
                "The dry-run contains unresolved installation blockers.",
                details={"blockers": list(current.blockers)},
            )

        timestamp = self._timestamp(now)
        prepared_writes: list[tuple[dict[str, Any], Path, bytes, str]] = []
        installed_by_adapter: dict[str, dict[str, str]] = {}
        completed_writes: list[str] = []
        registry_operation_applied = False
        try:
            for raw in current.operations:
                adapter_id = cast(str, raw["adapter_id"])
                target = Path(cast(str, raw["target_path"]))
                self._assert_target_unchanged(raw, target)
                if raw["classification"] == "unchanged_managed":
                    installed_by_adapter.setdefault(adapter_id, {})[str(target)] = cast(
                        str, raw["source_sha256"]
                    )
                    continue
                source = self._source(cast(str, raw["source_path"]))
                payload = source.read_bytes()
                digest = hashlib.sha256(payload).hexdigest()
                if digest != raw["source_sha256"]:
                    raise SupervisedError(
                        "installation_source_changed",
                        "An adapter source changed after the approved dry-run.",
                    )
                if target.exists() and not target.is_file():
                    raise SupervisedError(
                        "installation_target_changed",
                        "An installation target became a non-file path.",
                    )
                prepared_writes.append((raw, target, payload, digest))
                installed_by_adapter.setdefault(adapter_id, {})[str(target)] = digest

            existing = self.registry.find(self.project_root)
            if existing is None and current.registry_operation["action"] == "repair_moved_clone":
                source_root = cast(str, current.registry_operation["source_project_root"])
                existing = next(
                    (entry for entry in self.registry.read() if entry.project_root == source_root),
                    None,
                )
            installed_by_id: dict[str, dict[str, Any]] = {}
            if existing is not None:
                installed_by_id = {
                    cast(str, adapter["adapter_id"]): copy.deepcopy(adapter)
                    for adapter in existing.installed_adapters
                }
            for adapter_id in current.adapter_ids:
                planner = self.planners[adapter_id]
                hashes = installed_by_adapter.get(adapter_id, {})
                installed_by_id[adapter_id] = {
                    "adapter_id": adapter_id,
                    "adapter_version": planner.adapter_version,
                    "framework_version_detected": planner.detected_framework_version(),
                    "installed_files": sorted(hashes),
                    "installed_hashes": dict(sorted(hashes.items())),
                    "installed_at": timestamp,
                }
            installed = [installed_by_id[key] for key in sorted(installed_by_id)]
            for adapter in installed:
                LocalRegistry.validate_installed_adapter(adapter)

            if current.registry_operation["action"] == "repair_moved_clone":
                self.registry.repair_moved_clone(
                    project_uid=current.project_uid,
                    new_project_root=self.project_root,
                    workspace_instance_id=current.workspace_instance_id,
                    controller_manifest_hash=current.controller_manifest_hash,
                    now=now,
                )
                registry_operation_applied = True

            for _raw, target, payload, _digest in prepared_writes:
                atomic_write_bytes(target, payload)
                completed_writes.append(str(target))

            entry = self.registry.register(
                project_uid=current.project_uid,
                project_root=self.project_root,
                workspace_instance_id=current.workspace_instance_id,
                controller_manifest_hash=current.controller_manifest_hash,
                installed_adapters=tuple(installed),
                activation_state="installed_inactive",
                now=now,
            )
            registry_operation_applied = True
        except Exception as exc:
            error = (
                exc
                if isinstance(exc, SupervisedError)
                else SupervisedError(
                    "installation_apply_failed",
                    "Installation stopped after an unexpected local write failure.",
                )
            )
            failure_report = {
                "status": "error",
                "result": "installation-incomplete",
                "project_uid": current.project_uid,
                "workspace_instance_id": current.workspace_instance_id,
                "plan_hash": current.plan_hash,
                "error_code": error.code,
                "completed_writes": sorted(completed_writes),
                "registry_operation": copy.deepcopy(current.registry_operation),
                "registry_operation_applied": registry_operation_applied,
                "activation_state": "installed_inactive",
                "occurred_at": timestamp,
            }
            try:
                error.details["local_report_path"] = str(
                    self._write_report(failure_report, "install-failed")
                )
            except Exception as report_exc:
                error.details["report_write_error"] = str(report_exc) or type(report_exc).__name__
            if error is exc:
                raise
            raise error from exc
        report = {
            "status": "ok",
            "result": "installed-inactive",
            "project_uid": current.project_uid,
            "workspace_instance_id": current.workspace_instance_id,
            "plan_hash": current.plan_hash,
            "registry_operation": copy.deepcopy(current.registry_operation),
            "installed_adapters": installed,
            "activation_state": entry.activation_state,
            "occurred_at": timestamp,
        }
        report["local_report_path"] = str(self._write_report(report, "install"))
        return report

    def uninstall(
        self,
        *,
        approved: bool,
        adapter_ids: Sequence[str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Remove only hash-matching installed files and the exact local binding."""

        if not approved:
            raise SupervisedError(
                "uninstall_approval_required", "Uninstall requires explicit local scope approval."
            )
        entry = self.registry.find(self.project_root)
        if entry is None or Path(entry.project_root) != self.project_root:
            raise SupervisedError("project_not_registered", "No exact local clone binding exists.")
        selected = set(adapter_ids or [item["adapter_id"] for item in entry.installed_adapters])
        unknown = selected - {cast(str, item["adapter_id"]) for item in entry.installed_adapters}
        if unknown:
            raise SupervisedError(
                "adapter_not_installed",
                "An uninstall target is not installed.",
                details={"adapter_ids": sorted(unknown)},
            )
        removed: list[str] = []
        retained: list[dict[str, str]] = []
        remaining: list[dict[str, Any]] = []
        for adapter in entry.installed_adapters:
            adapter_id = cast(str, adapter["adapter_id"])
            if adapter_id not in selected:
                remaining.append(copy.deepcopy(adapter))
                continue
            for path_text, expected in cast(dict[str, str], adapter["installed_hashes"]).items():
                path = Path(path_text)
                if not path.exists():
                    continue
                if not path.is_file():
                    retained.append({"path": path_text, "reason": "path_type_changed"})
                    continue
                actual = hashlib.sha256(path.read_bytes()).hexdigest()
                if actual != expected:
                    retained.append({"path": path_text, "reason": "content_changed"})
                    continue
                path.unlink()
                removed.append(path_text)
        if remaining:
            self.registry.register(
                project_uid=entry.project_uid,
                project_root=self.project_root,
                workspace_instance_id=entry.workspace_instance_id,
                controller_manifest_hash=entry.controller_manifest_hash,
                installed_adapters=tuple(remaining),
                activation_state="installed_inactive",
                now=now,
            )
        else:
            self.registry.unregister(self.project_root)
        timestamp = self._timestamp(now)
        report = {
            "status": "ok",
            "result": "uninstalled",
            "project_uid": entry.project_uid,
            "removed_files": sorted(removed),
            "retained_files": retained,
            "project_governance_deleted": False,
            "occurred_at": timestamp,
        }
        report["local_report_path"] = str(self._write_report(report, "uninstall"))
        return report

    def _load_manifest(self) -> tuple[dict[str, Any], str]:
        path = self.project_root / "controller_manifest.json"
        try:
            raw = path.read_bytes()
            value = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SupervisedError(
                "controller_manifest_invalid", "controller_manifest.json is unreadable."
            ) from exc
        if not isinstance(value, dict):
            raise SupervisedError(
                "controller_manifest_invalid", "controller_manifest.json must be an object."
            )
        manifest = cast(dict[str, Any], value)
        required = {"project_uid", "adapters", "managed_files"}
        if not required <= set(manifest):
            raise SupervisedError(
                "controller_manifest_invalid", "controller_manifest.json is missing core fields."
            )
        self._validate_uuid(manifest["project_uid"], "project_uid")
        if not isinstance(manifest["adapters"], list):
            raise SupervisedError("controller_manifest_invalid", "adapters must be an array.")
        try:
            validate_instance(manifest, "schemas/controller-manifest.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "controller_manifest_invalid",
                "controller_manifest.json does not satisfy the formal Controller schema.",
            ) from exc
        return manifest, hashlib.sha256(raw).hexdigest()

    def _validate_operation(
        self,
        operation: InstallOperation,
        adapter_id: str,
        managed_sources: Mapping[str, str],
    ) -> None:
        if operation.adapter_id != adapter_id or operation.category not in _CATEGORIES:
            raise SupervisedError(
                "installation_operation_invalid", "Adapter operation metadata is invalid."
            )
        self._source(operation.source_path)
        self._validate_hash(operation.source_sha256, "source_sha256")
        if managed_sources.get(operation.source_path) != operation.source_sha256:
            raise SupervisedError(
                "installation_source_not_managed",
                "Adapter sources must match a generated Controller manifest entry.",
                details={"source_path": operation.source_path},
            )
        target = Path(operation.target_path)
        if not target.is_absolute() or target != target.resolve():
            raise SupervisedError(
                "installation_operation_invalid",
                "Installation targets must be canonical absolute paths.",
            )

    def _source(self, relative: str) -> Path:
        path = PurePosixPath(relative)
        if not relative or "\\" in relative or path.is_absolute() or ".." in path.parts:
            raise SupervisedError(
                "installation_source_invalid",
                "Adapter sources must be project-relative POSIX paths.",
            )
        source = (self.project_root / Path(relative)).resolve()
        if not source.is_relative_to(self.project_root) or not source.is_file():
            raise SupervisedError(
                "installation_source_invalid",
                "An adapter source is missing or escapes the project.",
            )
        return source

    @staticmethod
    def _classify_target(
        operation: InstallOperation, previous: Mapping[str, str]
    ) -> tuple[str, str | None]:
        target = Path(operation.target_path)
        if not target.exists():
            return "absent", None
        if not target.is_file() or target.is_symlink():
            return "path_type_conflict", None
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual == operation.source_sha256:
            classification = "unchanged_managed" if str(target) in previous else "user_owned"
        else:
            classification = "modified_managed" if str(target) in previous else "user_owned"
        return classification, actual

    @staticmethod
    def _assert_target_unchanged(raw: Mapping[str, Any], target: Path) -> None:
        expected = cast(str | None, raw["target_sha256"])
        if not target.exists():
            actual = None
        elif not target.is_file() or target.is_symlink():
            raise SupervisedError(
                "installation_target_changed",
                "An installation target changed path type after dry-run.",
            )
        else:
            actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != expected:
            raise SupervisedError(
                "installation_target_changed",
                "An installation target changed after the approved dry-run.",
                details={"target_path": str(target), "expected": expected, "actual": actual},
            )

    def _write_report(self, report: Mapping[str, Any], action: str) -> Path:
        root = self.registry.path.parent / "reports" / cast(str, report["project_uid"])
        path = root / f"{action}-{uuid.uuid4()}.json"
        atomic_write_bytes(path, stable_json_bytes(report))
        return path

    @staticmethod
    def _validate_uuid(value: object, field: str) -> None:
        try:
            parsed = uuid.UUID(cast(str, value))
        except (TypeError, ValueError) as exc:
            raise SupervisedError("identity_invalid", f"{field} must be a UUID.") from exc
        if str(parsed) != value:
            raise SupervisedError("identity_invalid", f"{field} must use canonical UUID text.")

    @staticmethod
    def _validate_hash(value: object, field: str) -> None:
        if (
            not isinstance(value, str)
            or len(value) != 64
            or any(char not in "0123456789abcdef" for char in value)
        ):
            raise SupervisedError("hash_invalid", f"{field} must be a lowercase SHA-256.")

    @staticmethod
    def _timestamp(now: datetime | None) -> str:
        value = now or datetime.now(timezone.utc)
        if value.tzinfo is None or value.utcoffset() is None:
            raise SupervisedError(
                "clock_timezone_missing", "Installation clock must be timezone-aware."
            )
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
