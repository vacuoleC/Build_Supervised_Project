"""Fail-closed, cross-platform local project registry."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from filelock import FileLock, Timeout
from platformdirs import user_config_path

from supervised_project.errors import SupervisedError
from supervised_project.transactions.wal import atomic_write_bytes, stable_json_bytes

_ACTIVATION_STATES = frozenset(
    {
        "not_installed",
        "installed_inactive",
        "active_verified",
        "degraded",
        "incompatible",
        "disabled",
    }
)
_ADAPTER_IDS = frozenset({"codex", "claude-code", "cline-sdk", "cline-ide", "roo-code"})
_SEMVER = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")


def registry_path() -> Path:
    """Return the platform-native per-user registry path."""

    return user_config_path("supervised-project", appauthor=False) / "registry.json"


@dataclass(frozen=True)
class RegistryEntry:
    """One local clone binding for an immutable project identity."""

    project_uid: str
    project_root: str
    workspace_instance_id: str
    controller_manifest_hash: str
    installed_adapters: tuple[dict[str, Any], ...]
    activation_state: str
    registered_at: str
    updated_at: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> RegistryEntry:
        return cls(
            project_uid=cast(str, value["project_uid"]),
            project_root=cast(str, value["project_root"]),
            workspace_instance_id=cast(str, value["workspace_instance_id"]),
            controller_manifest_hash=cast(str, value["controller_manifest_hash"]),
            installed_adapters=tuple(
                copy.deepcopy(cast(list[dict[str, Any]], value["installed_adapters"]))
            ),
            activation_state=cast(str, value["activation_state"]),
            registered_at=cast(str, value["registered_at"]),
            updated_at=cast(str, value["updated_at"]),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_uid": self.project_uid,
            "project_root": self.project_root,
            "workspace_instance_id": self.workspace_instance_id,
            "controller_manifest_hash": self.controller_manifest_hash,
            "installed_adapters": [copy.deepcopy(item) for item in self.installed_adapters],
            "activation_state": self.activation_state,
            "registered_at": self.registered_at,
            "updated_at": self.updated_at,
        }


class LocalRegistry:
    """Maintain canonical project-root and local installation mappings."""

    def __init__(self, path: Path | None = None, *, lock_timeout: float = 10.0) -> None:
        self.path = (path or registry_path()).resolve()
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self.lock_timeout = lock_timeout

    def read(self) -> tuple[RegistryEntry, ...]:
        """Read and integrity-check the registry without attempting repair."""

        if not self.path.exists():
            return ()
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SupervisedError(
                "registry_invalid",
                "The local registry is unreadable; automatic repair is forbidden.",
                recovery_command="supervised registry diagnose",
            ) from exc
        if not isinstance(value, dict):
            raise SupervisedError("registry_invalid", "The local registry must be an object.")
        data = cast(dict[str, Any], value)
        self._validate_document(data)
        return tuple(RegistryEntry.from_mapping(item) for item in data["entries"])

    def register(
        self,
        *,
        project_uid: str,
        project_root: Path,
        workspace_instance_id: str,
        controller_manifest_hash: str,
        installed_adapters: tuple[Mapping[str, Any], ...] = (),
        activation_state: str = "installed_inactive",
        now: datetime | None = None,
    ) -> RegistryEntry:
        """Create or replace the exact clone binding under a file lock."""

        root = self._canonical_root(project_root)
        self._validate_uuid(project_uid, "project_uid")
        self._validate_uuid(workspace_instance_id, "workspace_instance_id")
        self._validate_hash(controller_manifest_hash, "controller_manifest_hash")
        if activation_state not in _ACTIVATION_STATES:
            raise SupervisedError(
                "activation_state_invalid",
                f"Unknown local activation state {activation_state!r}.",
            )
        adapters = tuple(copy.deepcopy(dict(item)) for item in installed_adapters)
        if len({item.get("adapter_id") for item in adapters}) != len(adapters):
            raise SupervisedError(
                "registry_invalid", "Installed adapter identities must be unique."
            )
        for adapter in adapters:
            self._validate_adapter(adapter)
        timestamp = self._timestamp(now)

        with self._lock():
            entries = list(self.read())
            for entry in entries:
                other = Path(entry.project_root)
                if other == root:
                    if entry.project_uid != project_uid:
                        raise SupervisedError(
                            "registry_root_conflict",
                            "The canonical root is already bound to another project_uid.",
                            details={"existing_project_uid": entry.project_uid},
                        )
                    registered_at = entry.registered_at
                    break
                if root.is_relative_to(other) or other.is_relative_to(root):
                    raise SupervisedError(
                        "nested_project_root_forbidden",
                        "Supervised project roots may not overlap.",
                        details={"existing_root": entry.project_root, "requested_root": str(root)},
                    )
            else:
                registered_at = timestamp

            replacement = RegistryEntry(
                project_uid=project_uid,
                project_root=str(root),
                workspace_instance_id=workspace_instance_id,
                controller_manifest_hash=controller_manifest_hash,
                installed_adapters=tuple(adapters),
                activation_state=activation_state,
                registered_at=registered_at,
                updated_at=timestamp,
            )
            entries = [entry for entry in entries if Path(entry.project_root) != root]
            entries.append(replacement)
            entries.sort(key=lambda entry: os.path.normcase(entry.project_root))
            self._write(entries)
            return replacement

    def repair_moved_clone(
        self,
        *,
        project_uid: str,
        new_project_root: Path,
        workspace_instance_id: str,
        controller_manifest_hash: str,
        now: datetime | None = None,
    ) -> RegistryEntry:
        """Move one stale binding only when UID and manifest hash both match."""

        root = self._canonical_root(new_project_root)
        self._validate_uuid(project_uid, "project_uid")
        self._validate_uuid(workspace_instance_id, "workspace_instance_id")
        self._validate_hash(controller_manifest_hash, "controller_manifest_hash")
        with self._lock():
            entries = list(self.read())
            matches = [entry for entry in entries if entry.project_uid == project_uid]
            exact = [
                entry
                for entry in matches
                if entry.controller_manifest_hash == controller_manifest_hash
            ]
            if not exact:
                raise SupervisedError(
                    "moved_clone_binding_mismatch",
                    "Moved-clone repair requires matching project_uid and "
                    "controller manifest hash.",
                )
            if len(exact) != 1:
                raise SupervisedError(
                    "moved_clone_binding_ambiguous",
                    "More than one stale clone has the same project and manifest identity.",
                    details={"matching_roots": sorted(entry.project_root for entry in exact)},
                )
            if any(Path(entry.project_root).exists() for entry in exact):
                raise SupervisedError(
                    "moved_clone_source_still_exists",
                    "The previous clone still exists; repair would guess which binding moved.",
                )
            self._assert_manifest_identity(
                root,
                project_uid=project_uid,
                controller_manifest_hash=controller_manifest_hash,
            )
            source = exact[0]
            entries = [entry for entry in entries if entry is not source]
            for entry in entries:
                other = Path(entry.project_root)
                if root == other or root.is_relative_to(other) or other.is_relative_to(root):
                    raise SupervisedError(
                        "nested_project_root_forbidden",
                        "The repaired project root conflicts with another local binding.",
                    )
            timestamp = self._timestamp(now)
            repaired = RegistryEntry(
                project_uid=source.project_uid,
                project_root=str(root),
                workspace_instance_id=workspace_instance_id,
                controller_manifest_hash=source.controller_manifest_hash,
                installed_adapters=source.installed_adapters,
                activation_state=source.activation_state,
                registered_at=source.registered_at,
                updated_at=timestamp,
            )
            entries.append(repaired)
            entries.sort(key=lambda entry: os.path.normcase(entry.project_root))
            self._write(entries)
            return repaired

    def unregister(self, project_root: Path) -> RegistryEntry | None:
        """Remove only the exact clone binding; project files are untouched."""

        root = self._canonical_root(project_root)
        with self._lock():
            entries = list(self.read())
            removed = next((entry for entry in entries if Path(entry.project_root) == root), None)
            if removed is None:
                return None
            self._write([entry for entry in entries if Path(entry.project_root) != root])
            return removed

    def set_activation_state(
        self,
        project_root: Path,
        activation_state: str,
        *,
        now: datetime | None = None,
    ) -> RegistryEntry:
        """Update only the local activation gate for one exact registered clone."""

        root = self._canonical_root(project_root)
        if activation_state not in _ACTIVATION_STATES:
            raise SupervisedError(
                "activation_state_invalid",
                f"Unknown local activation state {activation_state!r}.",
            )
        timestamp = self._timestamp(now)
        with self._lock():
            entries = list(self.read())
            current = next((entry for entry in entries if Path(entry.project_root) == root), None)
            if current is None:
                raise SupervisedError(
                    "project_not_registered", "No exact local clone binding exists."
                )
            replacement = RegistryEntry(
                project_uid=current.project_uid,
                project_root=current.project_root,
                workspace_instance_id=current.workspace_instance_id,
                controller_manifest_hash=current.controller_manifest_hash,
                installed_adapters=current.installed_adapters,
                activation_state=activation_state,
                registered_at=current.registered_at,
                updated_at=timestamp,
            )
            self._write(
                [replacement if Path(entry.project_root) == root else entry for entry in entries]
            )
            return replacement

    def find(self, path: Path) -> RegistryEntry | None:
        """Find the single registered root containing a local path."""

        target = path.resolve()
        matches = [
            entry for entry in self.read() if target.is_relative_to(Path(entry.project_root))
        ]
        if len(matches) > 1:
            raise SupervisedError(
                "registry_overlap_detected",
                "Local registry corruption produced overlapping project roots.",
            )
        return matches[0] if matches else None

    @classmethod
    def validate_installed_adapter(cls, value: Mapping[str, Any]) -> None:
        """Validate one adapter record before any external installation writes."""

        cls._validate_adapter(value)

    def _write(self, entries: list[RegistryEntry]) -> None:
        data: dict[str, Any] = {
            "schema_version": "0.1.0",
            "revision": 1,
            "entries": [entry.as_dict() for entry in entries],
        }
        data["registry_hash"] = self._document_hash(data)
        self._validate_document(data)
        atomic_write_bytes(self.path, stable_json_bytes(data))

    @staticmethod
    def _canonical_root(path: Path) -> Path:
        root = path.resolve()
        if not root.is_dir():
            raise SupervisedError(
                "project_root_missing", "The project root must be an existing directory."
            )
        return root

    @staticmethod
    def _document_hash(value: Mapping[str, Any]) -> str:
        materialized = copy.deepcopy(dict(value))
        materialized.pop("registry_hash", None)
        return hashlib.sha256(stable_json_bytes(materialized)).hexdigest()

    @staticmethod
    def _assert_manifest_identity(
        project_root: Path,
        *,
        project_uid: str,
        controller_manifest_hash: str,
    ) -> None:
        path = project_root / "controller_manifest.json"
        try:
            if not path.is_file() or path.is_symlink():
                raise OSError("controller manifest is not a regular file")
            raw = path.read_bytes()
            manifest = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SupervisedError(
                "moved_clone_manifest_invalid",
                "The new root has no readable regular Controller manifest.",
            ) from exc
        if (
            not isinstance(manifest, dict)
            or manifest.get("project_uid") != project_uid
            or hashlib.sha256(raw).hexdigest() != controller_manifest_hash
        ):
            raise SupervisedError(
                "moved_clone_manifest_mismatch",
                "The new root does not match the approved project_uid and manifest bytes.",
            )

    @classmethod
    def _validate_document(cls, value: Mapping[str, Any]) -> None:
        if set(value) != {"schema_version", "revision", "entries", "registry_hash"}:
            raise SupervisedError("registry_invalid", "The local registry has unknown fields.")
        if value["schema_version"] != "0.1.0" or value["revision"] != 1:
            raise SupervisedError("registry_invalid", "The local registry version is unsupported.")
        if value["registry_hash"] != cls._document_hash(value):
            raise SupervisedError("registry_invalid", "The local registry integrity hash changed.")
        entries = value["entries"]
        if not isinstance(entries, list):
            raise SupervisedError("registry_invalid", "Registry entries must be an array.")
        roots: list[Path] = []
        for raw in entries:
            if not isinstance(raw, dict):
                raise SupervisedError("registry_invalid", "Each registry entry must be an object.")
            cls._validate_entry(cast(dict[str, Any], raw))
            root = Path(cast(str, raw["project_root"]))
            if not root.is_absolute() or root != root.resolve():
                raise SupervisedError(
                    "registry_invalid", "Registry project roots must be canonical absolute paths."
                )
            if any(
                root == other or root.is_relative_to(other) or other.is_relative_to(root)
                for other in roots
            ):
                raise SupervisedError("registry_invalid", "Registry project roots overlap.")
            roots.append(root)

    @classmethod
    def _validate_entry(cls, value: Mapping[str, Any]) -> None:
        required = {
            "project_uid",
            "project_root",
            "workspace_instance_id",
            "controller_manifest_hash",
            "installed_adapters",
            "activation_state",
            "registered_at",
            "updated_at",
        }
        if set(value) != required:
            raise SupervisedError("registry_invalid", "A registry entry has unknown fields.")
        cls._validate_uuid(value["project_uid"], "project_uid")
        cls._validate_uuid(value["workspace_instance_id"], "workspace_instance_id")
        cls._validate_hash(value["controller_manifest_hash"], "controller_manifest_hash")
        if value["activation_state"] not in _ACTIVATION_STATES:
            raise SupervisedError("registry_invalid", "A registry activation state is invalid.")
        adapters = value["installed_adapters"]
        if not isinstance(adapters, list):
            raise SupervisedError("registry_invalid", "installed_adapters must be an array.")
        adapter_ids: set[str] = set()
        for adapter in adapters:
            if not isinstance(adapter, dict):
                raise SupervisedError("registry_invalid", "Installed adapter data is invalid.")
            cls._validate_adapter(cast(dict[str, Any], adapter))
            adapter_id = cast(str, adapter["adapter_id"])
            if adapter_id in adapter_ids:
                raise SupervisedError(
                    "registry_invalid", "Installed adapter identities must be unique."
                )
            adapter_ids.add(adapter_id)
        for field in ("registered_at", "updated_at"):
            cls._validate_timestamp(value[field], field)

    @classmethod
    def _validate_adapter(cls, value: Mapping[str, Any]) -> None:
        required = {
            "adapter_id",
            "adapter_version",
            "framework_version_detected",
            "installed_files",
            "installed_hashes",
            "installed_at",
        }
        if set(value) != required:
            raise SupervisedError("registry_invalid", "Installed adapter data has unknown fields.")
        if value["adapter_id"] not in _ADAPTER_IDS:
            raise SupervisedError("registry_invalid", "Installed adapter_id is invalid.")
        if (
            not isinstance(value["adapter_version"], str)
            or _SEMVER.fullmatch(value["adapter_version"]) is None
        ):
            raise SupervisedError("registry_invalid", "Installed adapter_version is invalid.")
        framework_version = value["framework_version_detected"]
        if framework_version is not None and (
            not isinstance(framework_version, str) or not framework_version
        ):
            raise SupervisedError(
                "registry_invalid", "Detected framework version must be non-empty or null."
            )
        files = value["installed_files"]
        hashes = value["installed_hashes"]
        if not isinstance(files, list) or not isinstance(hashes, dict):
            raise SupervisedError(
                "registry_invalid", "Installed adapter files or hashes are invalid."
            )
        if not all(isinstance(path, str) for path in files) or len(set(files)) != len(files):
            raise SupervisedError("registry_invalid", "Installed adapter paths are invalid.")
        if not all(isinstance(path, str) for path in hashes):
            raise SupervisedError("registry_invalid", "Installed adapter hash paths are invalid.")
        if set(files) != set(hashes):
            raise SupervisedError("registry_invalid", "Installed adapter file/hash keys differ.")
        for path_text in files:
            path = Path(path_text)
            if not path.is_absolute() or path != path.resolve():
                raise SupervisedError(
                    "registry_invalid", "Installed adapter paths must be canonical absolutes."
                )
        for digest in hashes.values():
            cls._validate_hash(digest, "installed_hash")
        cls._validate_timestamp(value["installed_at"], "installed_at")

    @staticmethod
    def _validate_timestamp(value: object, field: str) -> None:
        try:
            parsed = datetime.fromisoformat(cast(str, value).replace("Z", "+00:00"))
        except (TypeError, ValueError) as exc:
            raise SupervisedError("registry_invalid", f"{field} is not a timestamp.") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise SupervisedError("registry_invalid", f"{field} must include a UTC offset.")

    @staticmethod
    def _validate_uuid(value: object, field: str) -> None:
        try:
            parsed = uuid.UUID(cast(str, value))
        except (TypeError, ValueError) as exc:
            raise SupervisedError("registry_invalid", f"{field} must be a UUID.") from exc
        if str(parsed) != value:
            raise SupervisedError("registry_invalid", f"{field} must use canonical UUID text.")

    @staticmethod
    def _validate_hash(value: object, field: str) -> None:
        if (
            not isinstance(value, str)
            or len(value) != 64
            or any(char not in "0123456789abcdef" for char in value)
        ):
            raise SupervisedError("registry_invalid", f"{field} must be a lowercase SHA-256.")

    @staticmethod
    def _timestamp(now: datetime | None) -> str:
        value = now or datetime.now(timezone.utc)
        if value.tzinfo is None or value.utcoffset() is None:
            raise SupervisedError(
                "clock_timezone_missing", "Registry clock must be timezone-aware."
            )
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    @contextmanager
    def _lock(self) -> Iterator[None]:
        try:
            with FileLock(str(self.lock_path), timeout=self.lock_timeout):
                yield
        except Timeout as exc:
            raise SupervisedError(
                "registry_lock_timeout", "The local registry is busy; retry the same operation."
            ) from exc
