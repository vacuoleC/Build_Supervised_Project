"""Public immutable request and result objects for runtime transactions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from supervised_project.guards import ApprovalSubject, GuardContext
from supervised_project.state import Actor


@dataclass(frozen=True)
class InitializationRequest:
    """Materialize the first ready monitor and genesis ledger transaction."""

    project_uid: str
    workspace_instance_id: str
    transaction_id: str
    record_id: str
    idempotency_key: str
    project_design_revision: int
    controller_revision: int
    expected_controller_manifest_hash: str
    subject: ApprovalSubject
    approval_record: dict[str, Any]
    evidence: Mapping[str, str]
    guard_context: GuardContext
    session_id: str | None = None
    adapter_id: str | None = None


@dataclass(frozen=True)
class TransitionRequest:
    """Request one policy-authorized project state transition."""

    target_state: str
    transition_reason_code: str
    state_reason_code: str
    actor: Actor
    transaction_id: str
    record_id: str
    project_uid: str
    workspace_instance_id: str
    lease_id: str
    idempotency_key: str
    expected_monitor_revision: int
    subject: ApprovalSubject
    evidence: Mapping[str, str]
    guard_context: GuardContext
    approval_record: dict[str, Any] | None = None
    blockers: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    resume_target: str | None = None
    recovery_target: str | None = None
    session_id: str | None = None
    adapter_id: str | None = None
    takeover_approved: bool = False


@dataclass(frozen=True)
class TransactionResult:
    """Stable result returned to CLI, controller, hook, or adapter callers."""

    status: str
    transaction_id: str
    record_id: str
    record_hash: str
    state: str
    monitor_revision: int
    idempotent: bool = False
    triggered_by_guard: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "transaction_id": self.transaction_id,
            "record_id": self.record_id,
            "record_hash": self.record_hash,
            "state": self.state,
            "monitor_revision": self.monitor_revision,
            "idempotent": self.idempotent,
            "triggered_by_guard": self.triggered_by_guard,
        }
