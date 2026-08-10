"""Host hook normalization, recovery payloads, and bounded Stop continuation."""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from supervised_project.adapters.catalog import AdapterContract, adapter_contract
from supervised_project.adapters.local import HookAuditStore, ReentryStore, adapter_log_root
from supervised_project.errors import SupervisedError
from supervised_project.ledger import canonical_bytes
from supervised_project.registry import LocalRegistry
from supervised_project.resources.validation import validate_instance
from supervised_project.state import MonitorStore
from supervised_project.transactions.wal import atomic_write_bytes, stable_json_bytes

_EXECUTING_STATES = frozenset({"active", "active_remote"})


class HookProcessor:
    """Keep host hooks at the routing/recovery boundary, never in domain reasoning."""

    def __init__(self, *, registry: LocalRegistry | None = None) -> None:
        self.registry = registry or LocalRegistry()

    def handle(
        self,
        adapter_id: str,
        event: Mapping[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Normalize one host event and return that host's exact decision shape."""

        contract = adapter_contract(adapter_id)
        timestamp, clock = _timestamp(now)
        event_name = _event_name(event)
        session_id = _session_id(event)
        project_root, entry = self._locate(event)
        installed = next(
            (item for item in entry.installed_adapters if item.get("adapter_id") == adapter_id),
            None,
        )
        if installed is None:
            raise SupervisedError("adapter_not_installed", "The hook adapter is not installed.")
        manifest = self._manifest(project_root, entry)
        receipt = HookAuditStore(project_root, adapter_id).append(
            event,
            event_name=event_name,
            session_id=session_id,
            observed_at=timestamp,
        )
        if contract.integration_mode == "rules_bridge":
            return {"action": "allow", "reason": "advisory_rules_bridge"}

        report = self._report(project_root, adapter_id)
        if report is not None:
            self._validate_report_binding(
                report,
                adapter_id=adapter_id,
                contract=contract,
                entry=entry,
                installed=installed,
            )
            observed_version = receipt.get("host_version")
            if (
                isinstance(observed_version, str)
                and report["detected_host_version"] != observed_version
            ):
                self._invalidate_report_for_host_version(
                    project_root,
                    adapter_id,
                    report,
                    observed_at=timestamp,
                )
                self.registry.set_activation_state(project_root, "incompatible", now=clock)
                return self._inactive_result(
                    adapter_id,
                    event_name,
                    "Host version changed after probe; run supervised adapter probe or repair.",
                )
        if report is None or report["activation_state"] != "active_verified":
            return self._inactive_result(
                adapter_id,
                event_name,
                "Adapter installed but not active_verified; run supervised adapter probe.",
            )
        declaration = next(
            (
                item
                for item in cast(list[dict[str, Any]], manifest["adapters"])
                if item["adapter_id"] == adapter_id
            ),
            None,
        )
        if declaration is None:
            raise SupervisedError("adapter_not_declared", "The Controller dropped this adapter.")
        capabilities = cast(dict[str, bool], report["capabilities"])
        missing = [
            item
            for item in cast(list[str], declaration["required_capabilities"])
            if not capabilities[item]
        ]
        if missing:
            return self._block_result(adapter_id, "required_capability_missing")

        monitor = MonitorStore(project_root).read()
        if monitor is None:
            raise SupervisedError("monitor_missing", "The project monitor is missing.")
        if monitor.data["expected_controller_manifest_hash"] != entry.controller_manifest_hash:
            return self._block_result(adapter_id, "controller_integrity_mismatch")

        reentry_token: str | None = None
        expires = clock + timedelta(minutes=5)
        if event_name == "Stop" and cast(str, monitor.data["state"]) in _EXECUTING_STATES:
            reentry_token = ReentryStore(project_root, adapter_id).issue(
                project_uid=entry.project_uid,
                workspace_instance_id=entry.workspace_instance_id,
                session_id=session_id,
                hook_event=event_name,
                monitor_revision=cast(int, monitor.data["monitor_revision"]),
                expires_at=_format_timestamp(expires),
                now=clock,
            )
            if reentry_token is None or bool(event.get("stop_hook_active", False)):
                return self._allow_result(adapter_id, "reentry_already_used")

        payload = self._payload(
            adapter_id=adapter_id,
            event_name=event_name,
            session_id=session_id,
            project_root=project_root,
            entry=entry,
            manifest=manifest,
            report=report,
            monitor=monitor.data,
            reentry_token=reentry_token,
            expires_at=_format_timestamp(expires),
        )
        if event_name == "PreCompact":
            checkpoint = adapter_log_root(project_root, adapter_id) / "checkpoint.json"
            atomic_write_bytes(checkpoint, stable_json_bytes(payload))
        text = _recovery_text(payload)
        if event_name == "SessionStart":
            if adapter_id in {"codex", "claude-code"}:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": text,
                    }
                }
            return {"action": "allow", "additional_context": text}
        if event_name == "Stop" and reentry_token is not None:
            if adapter_id in {"codex", "claude-code"}:
                return {"decision": "block", "reason": text}
            return {"action": "continue", "reason": text}
        return self._allow_result(adapter_id, "observed")

    def manual_resume(
        self,
        project_root: Path,
        *,
        adapter_id: str | None,
        session_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Build recovery context without pretending that a host hook is active."""

        _, clock = _timestamp(now)
        root = project_root.resolve()
        entry = self.registry.find(root)
        if entry is None or Path(entry.project_root) != root:
            raise SupervisedError("project_not_registered", "No exact local clone binding exists.")
        manifest = self._manifest(root, entry)
        adapter_id = self._manual_adapter_id(manifest, entry, adapter_id)
        monitor = MonitorStore(root).read()
        if monitor is None:
            raise SupervisedError("monitor_missing", "The project monitor is missing.")
        if monitor.data["expected_controller_manifest_hash"] != entry.controller_manifest_hash:
            raise SupervisedError(
                "controller_integrity_mismatch",
                "The monitor and registered Controller manifest identities differ.",
            )
        report = self._report(root, adapter_id)
        if report is not None:
            contract = adapter_contract(adapter_id)
            installed = next(
                (item for item in entry.installed_adapters if item.get("adapter_id") == adapter_id),
                None,
            )
            if installed is not None:
                self._validate_report_binding(
                    report,
                    adapter_id=adapter_id,
                    contract=contract,
                    entry=entry,
                    installed=installed,
                )
        digest = cast(str, report["capability_digest"]) if report else "0" * 64
        expires = _format_timestamp(clock + timedelta(minutes=5))
        payload = {
            "schema_version": "0.1.0",
            "payload_id": str(uuid.uuid4()),
            "project_uid": entry.project_uid,
            "workspace_instance_id": entry.workspace_instance_id,
            "project_root": str(root),
            "controller_skill_path": manifest["controller_skill"]["path"],
            "controller_manifest_hash": entry.controller_manifest_hash,
            "adapter_id": adapter_id,
            "session_id": session_id,
            "hook_event": "manual_resume",
            "monitor_revision": monitor.data["monitor_revision"],
            "project_state": monitor.data["state"],
            "reentry_token": None,
            "expires_at": expires,
            "recovery_command": _resume_command(root, adapter_id, session_id),
            "capability_digest": digest,
        }
        validate_instance(payload, "schemas/hook-recovery.schema.json")
        return payload

    def _locate(self, event: Mapping[str, Any]) -> tuple[Path, Any]:
        cwd = event.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            roots = event.get("workspaceRoots")
            cwd = (
                roots[0]
                if isinstance(roots, list) and roots and isinstance(roots[0], str)
                else None
            )
        if cwd is None:
            raise SupervisedError("hook_project_unknown", "Hook event has no project location.")
        path = Path(cwd).resolve()
        entry = self.registry.find(path)
        if entry is None:
            raise SupervisedError(
                "project_not_registered", "Hook discovery requires an exact registry binding."
            )
        return Path(entry.project_root), entry

    @staticmethod
    def _manifest(project_root: Path, entry: Any) -> dict[str, Any]:
        path = project_root / "controller_manifest.json"
        try:
            raw = path.read_bytes()
            value = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SupervisedError(
                "controller_manifest_invalid", "Controller manifest is unreadable."
            ) from exc
        if (
            not isinstance(value, dict)
            or value.get("project_uid") != entry.project_uid
            or hashlib.sha256(raw).hexdigest() != entry.controller_manifest_hash
        ):
            raise SupervisedError(
                "controller_manifest_mismatch", "Registered Controller identity changed."
            )
        try:
            validate_instance(value, "schemas/controller-manifest.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "controller_manifest_invalid", "Controller manifest validation failed."
            ) from exc
        return cast(dict[str, Any], value)

    @staticmethod
    def _manual_adapter_id(
        manifest: Mapping[str, Any], entry: Any, adapter_id: str | None
    ) -> str:
        declared = {
            cast(str, item["adapter_id"])
            for item in cast(list[dict[str, Any]], manifest["adapters"])
        }
        if adapter_id is not None:
            if adapter_id not in declared:
                raise SupervisedError(
                    "adapter_not_declared", "The Controller does not declare this adapter."
                )
            return adapter_id
        installed = sorted(
            cast(str, item["adapter_id"])
            for item in entry.installed_adapters
            if item.get("adapter_id") in declared
        )
        if len(installed) == 1:
            return installed[0]
        if not installed:
            raise SupervisedError(
                "adapter_not_installed", "No declared logical adapter is installed locally."
            )
        raise SupervisedError(
            "adapter_selection_ambiguous",
            "More than one logical adapter is installed; select the current host explicitly.",
            details={"adapter_ids": installed},
        )

    @staticmethod
    def _validate_report_binding(
        report: Mapping[str, Any],
        *,
        adapter_id: str,
        contract: AdapterContract,
        entry: Any,
        installed: Mapping[str, Any],
    ) -> None:
        capabilities = cast(dict[str, bool], report["capabilities"])
        digest = hashlib.sha256(canonical_bytes(capabilities)).hexdigest()
        report_files = cast(list[dict[str, Any]], report["installed_files"])
        reported_hashes = {
            cast(str, item["path"]): cast(str, item["sha256"]) for item in report_files
        }
        installed_hashes = cast(dict[str, str], installed["installed_hashes"])
        identity_matches = (
            report["project_uid"] == entry.project_uid
            and report["workspace_instance_id"] == entry.workspace_instance_id
            and report["adapter_id"] == adapter_id
            and report["adapter_version"] == installed["adapter_version"]
            and report["contract_version"] == contract.contract_version
            and report["capability_digest"] == digest
            and len(reported_hashes) == len(report_files)
            and reported_hashes == installed_hashes
        )
        if not identity_matches:
            raise SupervisedError(
                "adapter_capability_report_mismatch",
                "The capability report is not bound to this clone and installed adapter.",
            )
        for path_text, expected in installed_hashes.items():
            path = Path(path_text)
            if (
                not path.is_file()
                or path.is_symlink()
                or hashlib.sha256(path.read_bytes()).hexdigest() != expected
            ):
                raise SupervisedError(
                    "adapter_installation_drift",
                    "Installed adapter files changed after the capability probe.",
                    details={"path": path_text},
                )

    @staticmethod
    def _invalidate_report_for_host_version(
        project_root: Path,
        adapter_id: str,
        report: Mapping[str, Any],
        *,
        observed_at: str,
    ) -> None:
        invalidated = copy.deepcopy(dict(report))
        invalidated["activation_state"] = "incompatible"
        invalidated["degradation_reasons"] = sorted(
            {*cast(list[str], invalidated["degradation_reasons"]), "host_version_changed"}
        )
        probe = cast(dict[str, Any], invalidated["probe"])
        probe["result"] = "failed"
        probe["probed_at"] = observed_at
        audit_path = HookAuditStore(project_root, adapter_id).path
        probe["evidence_refs"] = sorted(
            {
                *cast(list[str], probe["evidence_refs"]),
                str(audit_path.relative_to(project_root).as_posix()),
            }
        )
        validate_instance(invalidated, "schemas/adapter-capability.schema.json")
        report_path = adapter_log_root(project_root, adapter_id) / "capability-report.json"
        atomic_write_bytes(report_path, stable_json_bytes(invalidated))

    @staticmethod
    def _report(project_root: Path, adapter_id: str) -> dict[str, Any] | None:
        path = adapter_log_root(project_root, adapter_id) / "capability-report.json"
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            validate_instance(value, "schemas/adapter-capability.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "adapter_capability_report_invalid", "Local capability report is invalid."
            ) from exc
        return cast(dict[str, Any], value)

    @staticmethod
    def _payload(
        *,
        adapter_id: str,
        event_name: str,
        session_id: str,
        project_root: Path,
        entry: Any,
        manifest: Mapping[str, Any],
        report: Mapping[str, Any],
        monitor: Mapping[str, Any],
        reentry_token: str | None,
        expires_at: str,
    ) -> dict[str, Any]:
        payload = {
            "schema_version": "0.1.0",
            "payload_id": str(uuid.uuid4()),
            "project_uid": entry.project_uid,
            "workspace_instance_id": entry.workspace_instance_id,
            "project_root": str(project_root),
            "controller_skill_path": manifest["controller_skill"]["path"],
            "controller_manifest_hash": entry.controller_manifest_hash,
            "adapter_id": adapter_id,
            "session_id": session_id,
            "hook_event": event_name,
            "monitor_revision": monitor["monitor_revision"],
            "project_state": monitor["state"],
            "reentry_token": reentry_token,
            "expires_at": expires_at,
            "recovery_command": _resume_command(project_root, adapter_id, session_id),
            "capability_digest": report["capability_digest"],
        }
        validate_instance(payload, "schemas/hook-recovery.schema.json")
        return payload

    @staticmethod
    def _inactive_result(adapter_id: str, event_name: str, reason: str) -> dict[str, Any]:
        if adapter_id in {"codex", "claude-code"}:
            if event_name == "SessionStart":
                return {"systemMessage": reason}
            return {}
        return {"action": "allow", "reason": reason}

    @staticmethod
    def _allow_result(adapter_id: str, reason: str) -> dict[str, Any]:
        if adapter_id in {"codex", "claude-code"}:
            return {}
        return {"action": "allow", "reason": reason}

    @staticmethod
    def _block_result(adapter_id: str, reason: str) -> dict[str, Any]:
        if adapter_id in {"codex", "claude-code"}:
            return {"decision": "block", "reason": reason}
        return {"action": "block", "reason": reason}


def _event_name(event: Mapping[str, Any]) -> str:
    value = event.get("hook_event_name") or event.get("hookName") or event.get("event_name")
    if not isinstance(value, str) or not value:
        raise SupervisedError("hook_event_invalid", "Hook event name is missing.")
    aliases = {
        "TaskStart": "SessionStart",
        "TaskResume": "SessionStart",
        "TaskComplete": "SessionEnd",
        "TaskCancel": "SessionEnd",
        "run_start": "SessionStart",
        "run_end": "SessionEnd",
        "tool_call_before": "PreToolUse",
        "tool_call_after": "PostToolUse",
    }
    return aliases.get(value, value)


def _session_id(event: Mapping[str, Any]) -> str:
    for key in ("session_id", "taskId", "task_id", "runId", "run_id"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    cwd = event.get("cwd")
    digest = hashlib.sha256(str(cwd).encode("utf-8")).hexdigest()[:16]
    return f"unknown-{digest}"


def _recovery_text(payload: Mapping[str, Any]) -> str:
    rendered = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (
        "Load the single generated Controller Skill and call the supervised runtime before "
        f"continuing. Recovery payload: {rendered}"
    )


def _timestamp(now: datetime | None) -> tuple[str, datetime]:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise SupervisedError("clock_timezone_missing", "Hook clock must be timezone-aware.")
    utc = value.astimezone(timezone.utc)
    return _format_timestamp(utc), utc


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _resume_command(project_root: Path, adapter_id: str, session_id: str) -> str:
    return (
        f'supervised resume --project "{project_root}" --adapter {adapter_id} '
        f'--session-id "{session_id}"'
    )
