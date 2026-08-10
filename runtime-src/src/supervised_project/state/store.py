"""Deterministic monitor serialization and pure monitor state updates."""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import yaml

from supervised_project.errors import SupervisedError
from supervised_project.resources.validation import validate_instance
from supervised_project.state.policy import TransitionRule


@dataclass(frozen=True)
class MonitorSnapshot:
    """A validated monitor and the exact bytes used by CAS."""

    data: dict[str, Any]
    raw: bytes
    sha256: str


@dataclass(frozen=True)
class EffectiveState:
    """Locally derived state without mutating shared truth."""

    state: str
    reasons: tuple[str, ...]


class MonitorStore:
    """Read and serialize the root-level shared monitor."""

    relative_path = Path("monitor.yaml")

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self.path = self.project_root / self.relative_path

    def read(self, *, required: bool = True) -> MonitorSnapshot | None:
        """Read and validate monitor bytes; never repair malformed content."""

        if not self.path.exists():
            if required:
                raise SupervisedError(
                    "monitor_missing",
                    "The shared monitor does not exist.",
                    recovery_command="supervised repair --resume-initialization",
                )
            return None
        raw = self.path.read_bytes()
        try:
            value = yaml.safe_load(raw.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise SupervisedError(
                "monitor_invalid",
                "The shared monitor cannot be decoded or parsed.",
                recovery_command="supervised repair",
            ) from exc
        if not isinstance(value, dict):
            raise SupervisedError("monitor_invalid", "The shared monitor must be a mapping.")
        data = cast(dict[str, Any], value)
        try:
            validate_instance(data, "schemas/monitor.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "monitor_invalid",
                "The shared monitor does not satisfy monitor.schema.json.",
                recovery_command="supervised repair",
            ) from exc
        return MonitorSnapshot(data=data, raw=raw, sha256=hashlib.sha256(raw).hexdigest())

    @staticmethod
    def serialize(data: Mapping[str, Any]) -> bytes:
        """Validate and emit stable UTF-8 YAML with LF line endings."""

        materialized = copy.deepcopy(dict(data))
        try:
            validate_instance(materialized, "schemas/monitor.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "monitor_invalid",
                "Monitor value does not satisfy monitor.schema.json.",
            ) from exc
        rendered = yaml.safe_dump(
            materialized,
            allow_unicode=True,
            default_flow_style=False,
            sort_keys=True,
        )
        return rendered.replace("\r\n", "\n").encode("utf-8")


def derive_effective_state(
    monitor_state: str,
    *,
    failsafe_latched: bool,
    integrity_status: str,
) -> EffectiveState:
    """Derive the local execution gate from shared and local truth."""

    reasons: list[str] = []
    if failsafe_latched:
        reasons.append("failsafe_latched")
    if integrity_status != "ok":
        reasons.append(f"integrity_{integrity_status}")
    if reasons:
        return EffectiveState(state="blocked", reasons=tuple(reasons))
    return EffectiveState(state=monitor_state, reasons=())


def build_initial_monitor(
    *,
    project_uid: str,
    project_design_revision: int,
    controller_revision: int,
    transaction_id: str,
    workspace_instance_id: str,
    expected_controller_manifest_hash: str,
    ledger_head: Mapping[str, Any],
    occurred_at: str,
) -> dict[str, Any]:
    """Build the first shared monitor; draft remains candidate-local."""

    monitor: dict[str, Any] = {
        "schema_version": "0.1.0",
        "project_uid": project_uid,
        "lifecycle_epoch": 1,
        "project_design_revision": project_design_revision,
        "controller_revision": controller_revision,
        "monitor_revision": 0,
        "state": "ready",
        "state_reason_code": "awaiting_activation",
        "state_context": {
            "blocked_from": None,
            "resume_target": None,
            "failed_from": None,
            "recovery_target": None,
        },
        "last_transition": {
            "transition_id": "TR-001",
            "from": "draft",
            "to": "ready",
            "transition_reason_code": "candidate_materialized",
            "transaction_id": transaction_id,
            "occurred_at": occurred_at,
        },
        "last_transaction_id": transaction_id,
        "last_committed_lease_id": None,
        "ledger_head": dict(ledger_head),
        "focus": {"module_uid": None, "event_uid": None, "subtask_uid": None},
        "in_flight_work_items": [],
        "remote_jobs": [],
        "blockers": [],
        "review_item_uids": [],
        "expected_controller_manifest_hash": expected_controller_manifest_hash,
        "last_writer_workspace_instance_id": workspace_instance_id,
        "budget_status": {
            "enforcement": "disabled",
            "status": "not_configured",
            "limits": {},
            "consumed": {},
            "checked_at": None,
        },
        "updated_at": occurred_at,
        "extensions": {},
    }
    validate_instance(monitor, "schemas/monitor.schema.json")
    return monitor


def build_next_monitor(
    current: Mapping[str, Any],
    *,
    rule: TransitionRule,
    transition_reason_code: str,
    state_reason_code: str,
    transaction_id: str,
    lease_id: str | None,
    workspace_instance_id: str,
    ledger_head: Mapping[str, Any],
    occurred_at: str,
    blockers: Sequence[Mapping[str, Any]] | None = None,
    resume_target: str | None = None,
    recovery_target: str | None = None,
) -> dict[str, Any]:
    """Apply one authorized transition to a copy of the shared monitor."""

    result = copy.deepcopy(dict(current))
    source = cast(str, result["state"])
    if source != rule.source:
        raise SupervisedError(
            "transition_source_changed",
            "The monitor state changed after transition policy resolution.",
            details={"expected": rule.source, "actual": source},
        )
    context = cast(dict[str, Any], result["state_context"])
    if rule.target == "blocked":
        normalized_blockers = [dict(item) for item in blockers or ()]
        if not normalized_blockers:
            raise SupervisedError(
                "blocker_evidence_required",
                "A transition to blocked requires at least one structured blocker.",
            )
        context["blocked_from"] = source
        context["resume_target"] = resume_target or _safe_resume_target(source)
        result["blockers"] = normalized_blockers
    elif source == "blocked":
        context["blocked_from"] = None
        context["resume_target"] = None
        if blockers is not None:
            result["blockers"] = [dict(item) for item in blockers]
    elif blockers is not None:
        result["blockers"] = [dict(item) for item in blockers]

    if rule.target == "failed":
        context["failed_from"] = source
        context["recovery_target"] = recovery_target or "paused"
    elif source == "failed":
        context["failed_from"] = None
        context["recovery_target"] = None

    result["state"] = rule.target
    result["state_reason_code"] = state_reason_code
    result["monitor_revision"] = cast(int, result["monitor_revision"]) + 1
    result["last_transition"] = {
        "transition_id": rule.id,
        "from": source,
        "to": rule.target,
        "transition_reason_code": transition_reason_code,
        "transaction_id": transaction_id,
        "occurred_at": occurred_at,
    }
    result["last_transaction_id"] = transaction_id
    result["last_committed_lease_id"] = lease_id
    result["ledger_head"] = dict(ledger_head)
    result["last_writer_workspace_instance_id"] = workspace_instance_id
    result["updated_at"] = occurred_at
    validate_instance(result, "schemas/monitor.schema.json")
    return result


def _safe_resume_target(source: str) -> str:
    if source in {"ready", "review", "cancelling"}:
        return source
    return "paused"
