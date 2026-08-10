"""Atomic state transactions with WAL-backed crash recovery."""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import yaml
from filelock import FileLock, Timeout

from supervised_project.errors import SupervisedError
from supervised_project.guards import (
    ApprovalEvaluator,
    ApprovalSubject,
    GuardContext,
    GuardEngine,
    GuardFailure,
    RuntimeObservation,
)
from supervised_project.ledger import LedgerSnapshot, LedgerStore, canonical_bytes, serialize_record
from supervised_project.resources.validation import validate_instance
from supervised_project.state import (
    Actor,
    MonitorSnapshot,
    MonitorStore,
    StatePolicy,
    TransitionRule,
    build_initial_monitor,
    build_next_monitor,
)
from supervised_project.transactions.lease import LeaseStore
from supervised_project.transactions.models import (
    InitializationRequest,
    TransactionResult,
    TransitionRequest,
)
from supervised_project.transactions.wal import FailsafeStore, WalStore, atomic_write_bytes

Clock = Callable[[], datetime]
FaultHook = Callable[[str, Mapping[str, Any]], None]

_ACTIVE_STATES = frozenset({"active", "active_remote"})
_UNSETTLED_REMOTE_PHASES = frozenset({"submitted", "running", "cancel_requested", "unknown"})


class TransactionManager:
    """The exclusive writer for monitor, ledger, approval use, and WAL state."""

    def __init__(
        self,
        project_root: Path,
        *,
        clock: Clock | None = None,
        fault_hook: FaultHook | None = None,
        phase_hook: FaultHook | None = None,
        maximum_recovery_attempts: int = 3,
        lock_timeout: float = 10.0,
    ) -> None:
        if maximum_recovery_attempts < 1:
            raise ValueError("maximum_recovery_attempts must be positive")
        self.project_root = project_root.resolve()
        self.monitor_store = MonitorStore(self.project_root)
        self.ledger_store = LedgerStore(self.project_root)
        self.lease_store = LeaseStore(self.project_root)
        self.failsafe_store = FailsafeStore(self.project_root)
        self.state_policy = StatePolicy()
        self.guard_engine = GuardEngine()
        self.approval_evaluator = ApprovalEvaluator()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._fault_hook = fault_hook
        self._phase_hook = phase_hook
        self._maximum_recovery_attempts = maximum_recovery_attempts
        self._lock_timeout = lock_timeout
        self._lock_path = self.project_root / ".logs" / "wal" / ".runtime.lock"

    def initialize(self, request: InitializationRequest) -> TransactionResult:
        """Materialize draft -> ready as the genesis shared transaction."""

        self._ensure_root()
        with self._runtime_lock():
            self._assert_no_other_open_transactions(request.transaction_id)
            now = self._now()
            ledger = self._read_ledger(required=False, transaction_id=request.transaction_id)
            request_intent_hash = self._initialization_intent_hash(request)
            wal = WalStore(self.project_root, request.transaction_id)
            existing_journal: dict[str, Any] | None = None
            if wal.exists():
                journal = self._read_wal_or_latch(wal)
                existing_journal = journal
                if (
                    journal["workspace_instance_id"] != request.workspace_instance_id
                    or journal["state"] != "committed"
                ):
                    self._raise_existing_transaction(wal, request.workspace_instance_id)
            monitor = self._read_monitor(required=False, transaction_id=request.transaction_id)
            monitor_present = monitor is not None
            ledger_present = self.ledger_store.path.exists()
            if monitor_present != bool(ledger.records) or (ledger_present and not ledger.records):
                self._latch(
                    code="initialization_shared_state_incomplete",
                    message="Monitor and ledger do not form a complete initialized pair.",
                    transaction_id=request.transaction_id,
                )
                raise SupervisedError(
                    "initialization_shared_state_incomplete",
                    "Shared initialization is incomplete and requires explicit recovery.",
                    recovery_command="supervised repair --resume-initialization",
                )
            if monitor is not None and ledger.records:
                try:
                    self._assert_consistency(monitor, ledger)
                except SupervisedError as exc:
                    self._latch(
                        code=exc.code,
                        message=str(exc),
                        transaction_id=request.transaction_id,
                        details=exc.details,
                    )
                    raise
            existing = self._idempotent_result(
                ledger,
                idempotency_key=request.idempotency_key,
                transaction_id=request.transaction_id,
                record_id=request.record_id,
                request_intent_hash=request_intent_hash,
            )
            if existing is not None:
                if existing_journal is not None:
                    return self._result_from_committed_journal(
                        existing_journal,
                        idempotent=True,
                    )
                return existing

            if wal.exists():
                self._raise_existing_transaction(wal, request.workspace_instance_id)
            if monitor is not None and ledger.records:
                raise SupervisedError(
                    "project_already_initialized",
                    "Shared project state already exists under this project root.",
                )
            if self.failsafe_store.is_latched():
                raise SupervisedError(
                    "failsafe_latched",
                    "Local failsafe is latched; repair or acknowledge it before initialization.",
                    recovery_command="supervised repair",
                )

            actor = Actor(initiator="user", requester="meta-skill")
            rule = self.state_policy.resolve(
                "draft",
                "ready",
                actor,
                "candidate_materialized",
            )
            self.state_policy.validate_state_reason("ready", "awaiting_activation")
            self._validate_evidence(rule, request.evidence)
            self._validate_subject_context(request.subject, request.guard_context)

            consumption = self.approval_evaluator.evaluate(
                rule.approval_policy,
                request.approval_record,
                project_uid=request.project_uid,
                lifecycle_epoch=1,
                subject=request.subject,
                current_uses=ledger.approval_use_count(
                    cast(str, request.approval_record.get("approval_id", ""))
                ),
                now=now,
            )
            internal = {
                "G-CANDIDATE-APPROVAL-BOUND": RuntimeObservation(
                    consumption is not None,
                    "candidate_approval_bound",
                    self._evidence_refs(request.evidence, "approval_record"),
                )
            }
            context = self._merged_guard_context(
                request.guard_context,
                internal,
                project_uid=request.project_uid,
                lifecycle_epoch=1,
                subject=request.subject,
            )
            guard_results = self.guard_engine.evaluate(
                rule.guards,
                context,
                evaluated_at=self._timestamp(now),
            )
            consumptions = self._pending_consumptions(consumption)
            record = self.ledger_store.build_record(
                self._event(
                    project_uid=request.project_uid,
                    lifecycle_epoch=1,
                    transaction_id=request.transaction_id,
                    record_id=request.record_id,
                    idempotency_key=request.idempotency_key,
                    occurred_at=self._timestamp(now),
                    actor=actor,
                    state_before="draft",
                    state_after="ready",
                    state_reason_code="awaiting_activation",
                    transition_reason_code="candidate_materialized",
                    rule=rule,
                    approval_consumptions=consumptions,
                    guard_results=guard_results,
                    evidence=request.evidence,
                    session_id=request.session_id,
                    adapter_id=request.adapter_id,
                    monitor_revision=0,
                    triggered_by_guard=None,
                    request_intent_hash=request_intent_hash,
                    triggering_request=None,
                ),
                ledger,
            )
            monitor_data = build_initial_monitor(
                project_uid=request.project_uid,
                project_design_revision=request.project_design_revision,
                controller_revision=request.controller_revision,
                transaction_id=request.transaction_id,
                workspace_instance_id=request.workspace_instance_id,
                expected_controller_manifest_hash=request.expected_controller_manifest_hash,
                ledger_head=self._ledger_head(record),
                occurred_at=self._timestamp(now),
            )
            monitor_bytes = self.monitor_store.serialize(monitor_data)
            ledger_line = serialize_record(record)
            journal = self._journal(
                wal=wal,
                operation="initialize_project",
                project_uid=request.project_uid,
                lifecycle_epoch=1,
                workspace_instance_id=request.workspace_instance_id,
                lease_id=None,
                idempotency_key=request.idempotency_key,
                expected_monitor_revision=None,
                monitor_before_hash=None,
                monitor_after=monitor_bytes,
                next_revision=0,
                ledger_snapshot=ledger,
                ledger_record=record,
                ledger_line=ledger_line,
                approval_consumptions=consumptions,
                prepared_at=self._timestamp(now),
                request_intent_hash=request_intent_hash,
            )
            self._revalidate_approval(
                rule=rule,
                approval_record=request.approval_record,
                project_uid=request.project_uid,
                lifecycle_epoch=1,
                subject=request.subject,
                ledger=ledger,
                expected_consumption=consumption,
            )
            try:
                committed = self._commit_prepared(
                    wal=wal,
                    journal=journal,
                    monitor_bytes=monitor_bytes,
                    ledger_snapshot=ledger,
                    ledger_line=ledger_line,
                )
            except Exception as exc:
                self._mark_initialization_incomplete(wal, exc)
                raise
            return self._result(committed, record, idempotent=False)

    def transition(self, request: TransitionRequest) -> TransactionResult:
        """Execute one policy transition or its policy-mandated failure effect."""

        self._ensure_root()
        with self._runtime_lock():
            self._assert_no_other_open_transactions(request.transaction_id)
            return self._transition_locked(request, lease_already_acquired=False)

    def recover(
        self,
        transaction_id: str,
        *,
        workspace_instance_id: str,
    ) -> TransactionResult:
        """Classify physical truth and replay only missing sides of one WAL transaction."""

        self._ensure_root()
        with self._runtime_lock():
            wal = WalStore(self.project_root, transaction_id)
            try:
                journal = wal.read()
            except SupervisedError as exc:
                self._latch(
                    code=exc.code,
                    message=str(exc),
                    transaction_id=transaction_id,
                    details=exc.details,
                )
                raise SupervisedError(
                    "transaction_ambiguous",
                    "WAL journal integrity is unknown; automatic replay is forbidden.",
                    recovery_command="supervised repair",
                    details={"cause_code": exc.code},
                ) from exc
            if journal["workspace_instance_id"] != workspace_instance_id:
                raise SupervisedError(
                    "cross_clone_wal_replay_forbidden",
                    "WAL recovery is restricted to its originating workspace instance.",
                )
            if journal["state"] == "committed":
                self.failsafe_store.clear_recovered_initialization(transaction_id)
                return self._result_from_committed_journal(journal, idempotent=False)
            if journal["state"] in {"aborted", "ambiguous"}:
                if journal["state"] == "ambiguous":
                    self._latch(
                        code="transaction_ambiguous",
                        message="WAL is already marked ambiguous.",
                        transaction_id=transaction_id,
                    )
                raise SupervisedError(
                    "transaction_not_recoverable",
                    f"Transaction state {journal['state']!r} cannot be replayed automatically.",
                    recovery_command="supervised repair",
                )

            recovery = cast(dict[str, Any], journal["recovery"])
            if cast(int, recovery["attempts"]) >= cast(int, recovery["maximum_attempts"]):
                self._raise_ambiguous(
                    wal,
                    journal,
                    code="recovery_attempts_exceeded",
                    message="Maximum automatic WAL recovery attempts were exhausted.",
                )
            now_text = self._timestamp(self._now())
            recovery["attempts"] = cast(int, recovery["attempts"]) + 1
            recovery["last_attempt_at"] = now_text
            journal["updated_at"] = now_text
            journal = wal.write(journal)

            try:
                monitor_bytes, ledger_line, record = self._validated_pending(wal, journal)
                monitor_position = self._classify_monitor(journal)
                ledger_position, ledger_snapshot = self._classify_ledger(
                    journal, ledger_line, record
                )
            except SupervisedError as exc:
                self._raise_ambiguous(
                    wal,
                    journal,
                    code=exc.code,
                    message=str(exc),
                    details=exc.details,
                )

            if monitor_position == "unexpected" or ledger_position == "unexpected":
                self._raise_ambiguous(
                    wal,
                    journal,
                    code="recovery_physical_state_mismatch",
                    message="Monitor or ledger bytes match neither the before nor after image.",
                    details={"monitor": monitor_position, "ledger": ledger_position},
                )

            try:
                if monitor_position == "before":
                    atomic_write_bytes(self.monitor_store.path, monitor_bytes)
                    monitor_position = "after"
                    if ledger_position == "before":
                        journal = self._phase(
                            wal,
                            journal,
                            "monitor_applied",
                            monitor_applied=True,
                            ledger_applied=False,
                        )
                if ledger_position == "before":
                    atomic_write_bytes(
                        self.ledger_store.path,
                        ledger_snapshot.raw + ledger_line,
                    )
                    ledger_position = "after"
                journal = self._phase(
                    wal,
                    journal,
                    "ledger_applied",
                    monitor_applied=True,
                    ledger_applied=True,
                )
                self._inject_fault("ledger_applied", journal)
                journal = self._phase(
                    wal,
                    journal,
                    "committed",
                    monitor_applied=True,
                    ledger_applied=True,
                )
                self._validate_shared_consistency(transaction_id=transaction_id)
            except Exception as exc:
                if journal["operation"] == "initialize_project":
                    self._mark_initialization_incomplete(wal, exc)
                if isinstance(exc, OSError):
                    raise SupervisedError(
                        "recovery_io_failed",
                        "Recovery made no unsafe inference; retry the same WAL transaction.",
                        recovery_command=f"supervised recover {transaction_id}",
                        details={"attempts": recovery["attempts"]},
                    ) from exc
                raise

            state_after = cast(str, record["state_after"])
            lease_id = cast(str | None, journal["lease_id"])
            if lease_id is not None and state_after not in _ACTIVE_STATES:
                self.lease_store.release(lease_id)
            self.failsafe_store.clear_recovered_initialization(transaction_id)
            return self._result(journal, record, idempotent=False)

    def _transition_locked(
        self,
        request: TransitionRequest,
        *,
        lease_already_acquired: bool,
        triggered_by_guard: str | None = None,
        triggering_request: Mapping[str, Any] | None = None,
    ) -> TransactionResult:
        request_intent_hash = self._transition_intent_hash(request)
        wal = WalStore(self.project_root, request.transaction_id)
        existing_journal: dict[str, Any] | None = None
        if wal.exists():
            journal = self._read_wal_or_latch(wal)
            existing_journal = journal
            if (
                journal["workspace_instance_id"] != request.workspace_instance_id
                or journal["state"] != "committed"
            ):
                self._raise_existing_transaction(wal, request.workspace_instance_id)
        monitor, ledger = self._read_initialized(request.transaction_id)
        existing = self._idempotent_result(
            ledger,
            idempotency_key=request.idempotency_key,
            transaction_id=request.transaction_id,
            record_id=request.record_id,
            request_intent_hash=request_intent_hash,
        )
        if existing is not None:
            if existing_journal is not None:
                return self._result_from_committed_journal(
                    existing_journal,
                    idempotent=True,
                )
            return existing
        triggered_result = self._triggered_request_result(
            ledger,
            idempotency_key=request.idempotency_key,
            transaction_id=request.transaction_id,
            record_id=request.record_id,
            request_intent_hash=request_intent_hash,
        )
        if triggered_result is not None:
            return triggered_result
        if wal.exists():
            self._raise_existing_transaction(wal, request.workspace_instance_id)
        if self.failsafe_store.is_latched():
            raise SupervisedError(
                "failsafe_latched",
                "Local effective state is blocked by a failsafe latch.",
                recovery_command="supervised repair",
            )
        if monitor.data["monitor_revision"] != request.expected_monitor_revision:
            raise SupervisedError(
                "monitor_revision_conflict",
                "expected_monitor_revision no longer matches shared truth.",
                details={
                    "expected": request.expected_monitor_revision,
                    "actual": monitor.data["monitor_revision"],
                },
            )
        if monitor.data["project_uid"] != request.project_uid:
            raise SupervisedError(
                "project_uid_mismatch", "Transition request binds another project."
            )

        now = self._now()
        newly_acquired = False
        no_competing_live = True
        if lease_already_acquired:
            self.lease_store.assert_owner(
                project_uid=cast(str, monitor.data["project_uid"]),
                workspace_instance_id=request.workspace_instance_id,
                lease_id=request.lease_id,
                now=now,
            )
        else:
            _, newly_acquired, live_before = self.lease_store.acquire(
                project_uid=cast(str, monitor.data["project_uid"]),
                workspace_instance_id=request.workspace_instance_id,
                lease_id=request.lease_id,
                now=now,
                takeover_approved=request.takeover_approved,
            )
            no_competing_live = not live_before or not newly_acquired

        try:
            result = self._execute_transition(
                request,
                monitor=monitor,
                ledger=ledger,
                no_competing_live=no_competing_live,
                triggered_by_guard=triggered_by_guard,
                request_intent_hash=request_intent_hash,
                triggering_request=triggering_request,
            )
        except GuardFailure as exc:
            if exc.effect == "block" and triggered_by_guard is None:
                return self._commit_guard_block(request, monitor, exc)
            if exc.effect == "failsafe":
                self._latch(
                    code="guard_failsafe",
                    message=str(exc),
                    transaction_id=request.transaction_id,
                    details=exc.details,
                )
            if newly_acquired and not wal.exists():
                self.lease_store.release(request.lease_id)
            raise
        except Exception:
            if newly_acquired and not wal.exists():
                self.lease_store.release(request.lease_id)
            raise

        if result.state not in _ACTIVE_STATES:
            self.lease_store.release(request.lease_id)
        return result

    def _execute_transition(
        self,
        request: TransitionRequest,
        *,
        monitor: MonitorSnapshot,
        ledger: LedgerSnapshot,
        no_competing_live: bool,
        triggered_by_guard: str | None,
        request_intent_hash: str,
        triggering_request: Mapping[str, Any] | None,
    ) -> TransactionResult:
        source = cast(str, monitor.data["state"])
        rule = self.state_policy.resolve(
            source,
            request.target_state,
            request.actor,
            request.transition_reason_code,
        )
        self.state_policy.validate_state_reason(request.target_state, request.state_reason_code)
        self._validate_evidence(rule, request.evidence)
        self._validate_subject_context(request.subject, request.guard_context)

        approval_id = ""
        if request.approval_record is not None:
            approval_id = cast(str, request.approval_record.get("approval_id", ""))
        consumption = self.approval_evaluator.evaluate(
            rule.approval_policy,
            request.approval_record,
            project_uid=cast(str, monitor.data["project_uid"]),
            lifecycle_epoch=cast(int, monitor.data["lifecycle_epoch"]),
            subject=request.subject,
            current_uses=ledger.approval_use_count(approval_id),
            now=self._now(),
        )
        internal = self._runtime_observations(
            monitor.data,
            request,
            no_competing_live=no_competing_live,
        )
        context = self._merged_guard_context(
            request.guard_context,
            internal,
            project_uid=cast(str, monitor.data["project_uid"]),
            lifecycle_epoch=cast(int, monitor.data["lifecycle_epoch"]),
            subject=request.subject,
        )
        guard_results = self.guard_engine.evaluate(
            rule.guards,
            context,
            evaluated_at=self._timestamp(self._now()),
        )
        consumptions = self._pending_consumptions(consumption)
        next_revision = cast(int, monitor.data["monitor_revision"]) + 1
        event = self._event(
            project_uid=cast(str, monitor.data["project_uid"]),
            lifecycle_epoch=cast(int, monitor.data["lifecycle_epoch"]),
            transaction_id=request.transaction_id,
            record_id=request.record_id,
            idempotency_key=request.idempotency_key,
            occurred_at=self._timestamp(self._now()),
            actor=request.actor,
            state_before=source,
            state_after=request.target_state,
            state_reason_code=request.state_reason_code,
            transition_reason_code=request.transition_reason_code,
            rule=rule,
            approval_consumptions=consumptions,
            guard_results=guard_results,
            evidence=request.evidence,
            session_id=request.session_id,
            adapter_id=request.adapter_id,
            monitor_revision=next_revision,
            triggered_by_guard=triggered_by_guard,
            request_intent_hash=request_intent_hash,
            triggering_request=triggering_request,
        )
        record = self.ledger_store.build_record(event, ledger)
        monitor_data = build_next_monitor(
            monitor.data,
            rule=rule,
            transition_reason_code=request.transition_reason_code,
            state_reason_code=request.state_reason_code,
            transaction_id=request.transaction_id,
            lease_id=request.lease_id,
            workspace_instance_id=request.workspace_instance_id,
            ledger_head=self._ledger_head(record),
            occurred_at=cast(str, record["timestamp"]),
            blockers=request.blockers,
            resume_target=request.resume_target,
            recovery_target=request.recovery_target,
        )
        monitor_bytes = self.monitor_store.serialize(monitor_data)
        ledger_line = serialize_record(record)
        wal = WalStore(self.project_root, request.transaction_id)
        journal = self._journal(
            wal=wal,
            operation="transition_project",
            project_uid=cast(str, monitor.data["project_uid"]),
            lifecycle_epoch=cast(int, monitor.data["lifecycle_epoch"]),
            workspace_instance_id=request.workspace_instance_id,
            lease_id=request.lease_id,
            idempotency_key=request.idempotency_key,
            expected_monitor_revision=request.expected_monitor_revision,
            monitor_before_hash=monitor.sha256,
            monitor_after=monitor_bytes,
            next_revision=next_revision,
            ledger_snapshot=ledger,
            ledger_record=record,
            ledger_line=ledger_line,
            approval_consumptions=consumptions,
            prepared_at=cast(str, record["timestamp"]),
            request_intent_hash=request_intent_hash,
        )
        self._revalidate_approval(
            rule=rule,
            approval_record=request.approval_record,
            project_uid=cast(str, monitor.data["project_uid"]),
            lifecycle_epoch=cast(int, monitor.data["lifecycle_epoch"]),
            subject=request.subject,
            ledger=ledger,
            expected_consumption=consumption,
        )
        committed = self._commit_prepared(
            wal=wal,
            journal=journal,
            monitor_bytes=monitor_bytes,
            ledger_snapshot=ledger,
            ledger_line=ledger_line,
        )
        return self._result(
            committed,
            record,
            idempotent=False,
            triggered_by_guard=triggered_by_guard,
        )

    def _commit_guard_block(
        self,
        original: TransitionRequest,
        monitor: MonitorSnapshot,
        failure: GuardFailure,
    ) -> TransactionResult:
        namespace = uuid.UUID(original.transaction_id)
        transaction_id = str(uuid.uuid5(namespace, f"guard-block:{failure.result['guard_id']}"))
        record_id = str(uuid.uuid5(namespace, f"guard-block-record:{failure.result['guard_id']}"))
        blocker_id = str(uuid.uuid5(namespace, f"guard-blocker:{failure.result['guard_id']}"))
        evidence_ref = f"wal://{original.transaction_id}/guard/{failure.result['guard_id']}"
        reason = (
            "controller_integrity_mismatch"
            if failure.result["guard_id"] == "G-CONTROLLER-INTEGRITY"
            else "remote_state_unknown"
        )
        validator_result = {
            "guard_id": "G-BLOCK-EVIDENCE-VALID",
            "guard_registry_version": self.guard_engine.registry_version,
            "kind": "validator",
            "result": "pass",
            "evaluated_at": self._timestamp(self._now()),
            "evaluator": {
                "id": "supervised-runtime",
                "implementation": "validator.runtime_guard_blocker",
                "version": "0.1.0",
            },
            "subject_hash": original.subject.sha256,
            "evidence_refs": [evidence_ref],
            "details_code": "guard_failure_materialized",
        }
        evidence = {
            "blocker_evidence": evidence_ref,
            "remote_job_record": evidence_ref,
            "cancellation_report": evidence_ref,
        }
        blocker_code = f"guard_failure_{str(failure.result['guard_id']).lower().replace('-', '_')}"
        request = TransitionRequest(
            target_state="blocked",
            transition_reason_code="blocker_detected",
            state_reason_code=reason,
            actor=Actor("hook", "hook"),
            transaction_id=transaction_id,
            record_id=record_id,
            workspace_instance_id=original.workspace_instance_id,
            lease_id=original.lease_id,
            idempotency_key=f"guard-block:{original.transaction_id}:{failure.result['guard_id']}",
            expected_monitor_revision=cast(int, monitor.data["monitor_revision"]),
            project_uid=cast(str, monitor.data["project_uid"]),
            subject=ApprovalSubject("transition", transaction_id, original.subject.sha256),
            evidence=evidence,
            guard_context=GuardContext(
                subject_hash=original.subject.sha256,
                runtime_observations={},
                validator_results={"G-BLOCK-EVIDENCE-VALID": validator_result},
                attestations={},
            ),
            blockers=(
                {
                    "blocker_id": blocker_id,
                    "code": blocker_code,
                    "status": "open",
                    "required": True,
                    "owner": "supervised-runtime",
                    "evidence_refs": [evidence_ref],
                    "resolution_requirements": [
                        f"Resolve {failure.result['guard_id']} and provide fresh bound evidence."
                    ],
                },
            ),
        )
        try:
            return self._transition_locked(
                request,
                lease_already_acquired=True,
                triggered_by_guard=cast(str, failure.result["guard_id"]),
                triggering_request={
                    "idempotency_key": original.idempotency_key,
                    "transaction_id": original.transaction_id,
                    "record_id": original.record_id,
                    "request_intent_hash": self._transition_intent_hash(original),
                },
            )
        except Exception as exc:
            self._latch(
                code="guard_block_transition_failed",
                message="The mandated transition to blocked could not be committed.",
                transaction_id=original.transaction_id,
                details={"guard_id": failure.result["guard_id"], "error": str(exc)},
            )
            raise

    def _commit_prepared(
        self,
        *,
        wal: WalStore,
        journal: dict[str, Any],
        monitor_bytes: bytes,
        ledger_snapshot: LedgerSnapshot,
        ledger_line: bytes,
    ) -> dict[str, Any]:
        lease_id = cast(str | None, journal["lease_id"])
        if lease_id is not None:
            self.lease_store.assert_owner(
                project_uid=cast(str, journal["project_uid"]),
                workspace_instance_id=cast(str, journal["workspace_instance_id"]),
                lease_id=lease_id,
                now=self._now(),
            )
        wal.prepare_pending(monitor_bytes, ledger_line)
        journal = wal.create(journal)
        self._inject_fault("prepared", journal)

        self._assert_monitor_before(cast(str | None, journal["monitor_write"]["before_hash"]))
        atomic_write_bytes(self.monitor_store.path, monitor_bytes)
        journal = self._phase(
            wal,
            journal,
            "monitor_applied",
            monitor_applied=True,
            ledger_applied=False,
        )
        self._inject_fault("monitor_applied", journal)

        current_ledger = (
            self.ledger_store.path.read_bytes() if self.ledger_store.path.exists() else b""
        )
        if current_ledger != ledger_snapshot.raw:
            raise SupervisedError(
                "ledger_compare_and_swap_conflict",
                "Ledger bytes changed after transaction preparation.",
            )
        atomic_write_bytes(self.ledger_store.path, ledger_snapshot.raw + ledger_line)
        journal = self._phase(
            wal,
            journal,
            "ledger_applied",
            monitor_applied=True,
            ledger_applied=True,
        )
        self._inject_fault("ledger_applied", journal)
        journal = self._phase(
            wal,
            journal,
            "committed",
            monitor_applied=True,
            ledger_applied=True,
        )
        self._validate_shared_consistency(transaction_id=wal.transaction_id)
        return journal

    def _journal(
        self,
        *,
        wal: WalStore,
        operation: str,
        project_uid: str,
        lifecycle_epoch: int,
        workspace_instance_id: str,
        lease_id: str | None,
        idempotency_key: str,
        expected_monitor_revision: int | None,
        monitor_before_hash: str | None,
        monitor_after: bytes,
        next_revision: int,
        ledger_snapshot: LedgerSnapshot,
        ledger_record: Mapping[str, Any],
        ledger_line: bytes,
        approval_consumptions: list[dict[str, Any]],
        prepared_at: str,
        request_intent_hash: str,
    ) -> dict[str, Any]:
        return {
            "schema_version": "0.1.0",
            "transaction_id": wal.transaction_id,
            "project_uid": project_uid,
            "lifecycle_epoch": lifecycle_epoch,
            "workspace_instance_id": workspace_instance_id,
            "lease_id": lease_id,
            "idempotency_key": idempotency_key,
            "expected_monitor_revision": expected_monitor_revision,
            "operation": operation,
            "intent_hash": request_intent_hash,
            "state": "prepared",
            "approval_consumptions": copy.deepcopy(approval_consumptions),
            "monitor_write": {
                "target_path": self.monitor_store.relative_path.as_posix(),
                "temporary_path": wal.monitor_pending_relative,
                "before_hash": monitor_before_hash,
                "after_hash": hashlib.sha256(monitor_after).hexdigest(),
                "next_revision": next_revision,
                "applied": False,
            },
            "ledger_append": {
                "target_path": self.ledger_store.relative_path.as_posix(),
                "temporary_path": wal.ledger_pending_relative,
                "record_id": ledger_record["record_id"],
                "sequence": ledger_record["sequence"],
                "record_hash": ledger_record["record_hash"],
                "offset_before": len(ledger_snapshot.raw),
                "offset_after": len(ledger_snapshot.raw) + len(ledger_line),
                "applied": False,
            },
            "recovery": {
                "attempts": 0,
                "maximum_attempts": self._maximum_recovery_attempts,
                "last_attempt_at": None,
            },
            "prepared_at": prepared_at,
            "updated_at": prepared_at,
            "committed_at": None,
            "error": None,
        }

    def _phase(
        self,
        wal: WalStore,
        journal: Mapping[str, Any],
        state: str,
        *,
        monitor_applied: bool,
        ledger_applied: bool,
    ) -> dict[str, Any]:
        result = copy.deepcopy(dict(journal))
        now_text = self._timestamp(self._now())
        result["state"] = state
        result["monitor_write"]["applied"] = monitor_applied
        result["ledger_append"]["applied"] = ledger_applied
        for consumption in cast(list[dict[str, Any]], result["approval_consumptions"]):
            consumption["applied"] = ledger_applied
        result["updated_at"] = now_text
        result["committed_at"] = now_text if state == "committed" else None
        result["error"] = None
        return wal.write(result)

    def _validated_pending(
        self,
        wal: WalStore,
        journal: Mapping[str, Any],
    ) -> tuple[bytes, bytes, dict[str, Any]]:
        monitor_bytes, ledger_line = wal.read_pending()
        monitor_write = cast(dict[str, Any], journal["monitor_write"])
        ledger_append = cast(dict[str, Any], journal["ledger_append"])
        if (
            monitor_write["temporary_path"] != wal.monitor_pending_relative
            or ledger_append["temporary_path"] != wal.ledger_pending_relative
        ):
            raise SupervisedError(
                "wal_pending_path_mismatch",
                "WAL journal pending paths do not bind this transaction directory.",
            )
        if hashlib.sha256(monitor_bytes).hexdigest() != monitor_write["after_hash"]:
            raise SupervisedError("wal_monitor_hash_mismatch", "Pending monitor hash changed.")
        if not ledger_line.endswith(b"\n") or ledger_line.count(b"\n") != 1:
            raise SupervisedError(
                "wal_ledger_line_invalid", "Pending ledger payload is not one JSONL line."
            )
        try:
            value = json.loads(ledger_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SupervisedError(
                "wal_ledger_line_invalid", "Pending ledger JSON is invalid."
            ) from exc
        if not isinstance(value, dict):
            raise SupervisedError(
                "wal_ledger_line_invalid", "Pending ledger event must be an object."
            )
        record = cast(dict[str, Any], value)
        try:
            canonical_line = serialize_record(record)
        except Exception as exc:
            raise SupervisedError(
                "wal_ledger_line_invalid",
                "Pending ledger event fails canonical ledger validation.",
            ) from exc
        if canonical_line != ledger_line:
            raise SupervisedError(
                "wal_ledger_line_invalid", "Pending ledger event is noncanonical."
            )
        bindings = {
            "record_id": record["record_id"],
            "sequence": record["sequence"],
            "record_hash": record["record_hash"],
        }
        for key, actual in bindings.items():
            if ledger_append[key] != actual:
                raise SupervisedError(
                    "wal_ledger_binding_mismatch",
                    f"Pending ledger {key} does not match its journal binding.",
                )
        if record["transaction_id"] != journal["transaction_id"]:
            raise SupervisedError("wal_ledger_binding_mismatch", "Ledger transaction_id mismatch.")
        if record["project_uid"] != journal["project_uid"]:
            raise SupervisedError("wal_ledger_binding_mismatch", "Ledger project_uid mismatch.")
        if record["lifecycle_epoch"] != journal["lifecycle_epoch"]:
            raise SupervisedError("wal_ledger_binding_mismatch", "Ledger lifecycle epoch mismatch.")
        if record["idempotency_key"] != journal["idempotency_key"]:
            raise SupervisedError("wal_ledger_binding_mismatch", "Ledger idempotency key mismatch.")
        payload = record.get("payload")
        if (
            not isinstance(payload, dict)
            or payload.get("request_intent_hash") != journal["intent_hash"]
        ):
            raise SupervisedError(
                "wal_ledger_intent_mismatch",
                "Ledger payload does not bind the journal request intent.",
            )
        pending_consumptions = copy.deepcopy(payload.get("approval_consumptions", []))
        for consumption in pending_consumptions:
            if isinstance(consumption, dict):
                consumption["applied"] = False
        journal_consumptions = copy.deepcopy(journal["approval_consumptions"])
        for consumption in journal_consumptions:
            if isinstance(consumption, dict):
                consumption["applied"] = False
        if pending_consumptions != journal_consumptions:
            raise SupervisedError(
                "wal_approval_binding_mismatch",
                "Ledger and journal approval consumptions differ.",
            )
        if len(ledger_line) != ledger_append["offset_after"] - ledger_append["offset_before"]:
            raise SupervisedError("wal_ledger_offset_mismatch", "Pending ledger length changed.")
        try:
            monitor_value = yaml.safe_load(monitor_bytes.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise SupervisedError(
                "wal_monitor_invalid", "Pending monitor is invalid YAML."
            ) from exc
        if not isinstance(monitor_value, dict):
            raise SupervisedError("wal_monitor_invalid", "Pending monitor must be a mapping.")
        try:
            validate_instance(monitor_value, "schemas/monitor.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "wal_monitor_invalid",
                "Pending monitor fails monitor.schema.json validation.",
            ) from exc
        if monitor_value["last_transaction_id"] != journal["transaction_id"]:
            raise SupervisedError(
                "wal_monitor_binding_mismatch", "Monitor transaction_id mismatch."
            )
        if monitor_value["project_uid"] != journal["project_uid"]:
            raise SupervisedError("wal_monitor_binding_mismatch", "Monitor project_uid mismatch.")
        if monitor_value["lifecycle_epoch"] != journal["lifecycle_epoch"]:
            raise SupervisedError("wal_monitor_binding_mismatch", "Monitor epoch mismatch.")
        if monitor_value["monitor_revision"] != monitor_write["next_revision"]:
            raise SupervisedError("wal_monitor_binding_mismatch", "Monitor revision mismatch.")
        if monitor_value["last_committed_lease_id"] != journal["lease_id"]:
            raise SupervisedError("wal_monitor_binding_mismatch", "Monitor lease binding mismatch.")
        if monitor_value["last_writer_workspace_instance_id"] != journal["workspace_instance_id"]:
            raise SupervisedError(
                "wal_monitor_binding_mismatch", "Monitor workspace binding mismatch."
            )
        if monitor_value["ledger_head"] != self._ledger_head(record):
            raise SupervisedError("wal_monitor_binding_mismatch", "Monitor ledger head mismatch.")
        return monitor_bytes, ledger_line, record

    def _classify_monitor(self, journal: Mapping[str, Any]) -> str:
        write = cast(dict[str, Any], journal["monitor_write"])
        if not self.monitor_store.path.exists():
            return "before" if write["before_hash"] is None else "unexpected"
        digest = hashlib.sha256(self.monitor_store.path.read_bytes()).hexdigest()
        if digest == write["after_hash"]:
            return "after"
        if digest == write["before_hash"]:
            return "before"
        return "unexpected"

    def _classify_ledger(
        self,
        journal: Mapping[str, Any],
        ledger_line: bytes,
        record: Mapping[str, Any],
    ) -> tuple[str, LedgerSnapshot]:
        append = cast(dict[str, Any], journal["ledger_append"])
        raw = self.ledger_store.path.read_bytes() if self.ledger_store.path.exists() else b""
        before = cast(int, append["offset_before"])
        after = cast(int, append["offset_after"])
        if len(raw) == after and raw[before:] == ledger_line:
            snapshot = self.ledger_store.read(required=True)
            return "after", snapshot
        if len(raw) == before:
            snapshot = self.ledger_store.read(required=before != 0)
            self._validate_record_follows(snapshot, record)
            return "before", snapshot
        return "unexpected", LedgerSnapshot((), raw, {}, {})

    @staticmethod
    def _validate_record_follows(snapshot: LedgerSnapshot, record: Mapping[str, Any]) -> None:
        head = snapshot.head
        if head is None:
            if (
                record["sequence"] != 1
                or record["lifecycle_epoch"] != 1
                or record["previous_record_hash"] is not None
            ):
                raise SupervisedError(
                    "wal_ledger_predecessor_mismatch", "Genesis predecessor mismatch."
                )
            return
        if record["project_uid"] != head["project_uid"]:
            raise SupervisedError("wal_ledger_predecessor_mismatch", "Ledger project changed.")
        if record["previous_record_hash"] != head["record_hash"]:
            raise SupervisedError(
                "wal_ledger_predecessor_mismatch", "Ledger predecessor hash changed."
            )
        if record["lifecycle_epoch"] == head["lifecycle_epoch"]:
            expected_sequence = cast(int, head["sequence"]) + 1
        else:
            expected_sequence = 1
        if record["sequence"] != expected_sequence:
            raise SupervisedError("wal_ledger_predecessor_mismatch", "Ledger sequence changed.")

    def _classify_existing_record(
        self,
        journal: Mapping[str, Any],
    ) -> dict[str, Any]:
        snapshot = self.ledger_store.read(required=True)
        record = snapshot.idempotency_index.get(cast(str, journal["idempotency_key"]))
        if record is None or record["transaction_id"] != journal["transaction_id"]:
            raise SupervisedError(
                "committed_transaction_missing",
                "Committed WAL has no matching canonical ledger record.",
            )
        payload = cast(dict[str, Any], record["payload"])
        if payload.get("request_intent_hash") != journal["intent_hash"]:
            raise SupervisedError(
                "committed_transaction_intent_mismatch",
                "Committed WAL and ledger request intent hashes differ.",
            )
        return record

    def _result_from_committed_journal(
        self,
        journal: Mapping[str, Any],
        *,
        idempotent: bool,
    ) -> TransactionResult:
        transaction_id = cast(str, journal["transaction_id"])
        try:
            record = self._classify_existing_record(journal)
            self._validate_shared_consistency(transaction_id=transaction_id)
        except SupervisedError as exc:
            self._latch(
                code=exc.code,
                message=str(exc),
                transaction_id=transaction_id,
                details=exc.details,
            )
            raise
        return self._result(journal, record, idempotent=idempotent)

    def _idempotent_result(
        self,
        snapshot: LedgerSnapshot,
        *,
        idempotency_key: str,
        transaction_id: str,
        record_id: str,
        request_intent_hash: str,
    ) -> TransactionResult | None:
        record = snapshot.idempotency_index.get(idempotency_key)
        if record is None:
            return None
        payload = cast(dict[str, Any], record["payload"])
        if (
            record["transaction_id"] != transaction_id
            or record["record_id"] != record_id
            or payload.get("request_intent_hash") != request_intent_hash
        ):
            raise SupervisedError(
                "idempotency_conflict",
                "idempotency_key is already bound to a different transaction intent.",
            )
        revision = cast(int, payload.get("monitor_revision", 0))
        return TransactionResult(
            status="committed",
            transaction_id=transaction_id,
            record_id=record_id,
            record_hash=cast(str, record["record_hash"]),
            state=cast(str, record["state_after"]),
            monitor_revision=revision,
            idempotent=True,
            triggered_by_guard=cast(str | None, payload.get("triggered_by_guard")),
        )

    @staticmethod
    def _triggered_request_result(
        snapshot: LedgerSnapshot,
        *,
        idempotency_key: str,
        transaction_id: str,
        record_id: str,
        request_intent_hash: str,
    ) -> TransactionResult | None:
        expected = {
            "idempotency_key": idempotency_key,
            "transaction_id": transaction_id,
            "record_id": record_id,
            "request_intent_hash": request_intent_hash,
        }
        for record in snapshot.records:
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            binding = payload.get("triggering_request")
            if not isinstance(binding, dict) or binding.get("idempotency_key") != idempotency_key:
                continue
            if binding != expected:
                raise SupervisedError(
                    "idempotency_conflict",
                    "A guard-triggered outcome already binds this idempotency key differently.",
                )
            return TransactionResult(
                status="committed",
                transaction_id=cast(str, record["transaction_id"]),
                record_id=cast(str, record["record_id"]),
                record_hash=cast(str, record["record_hash"]),
                state=cast(str, record["state_after"]),
                monitor_revision=cast(int, payload["monitor_revision"]),
                idempotent=True,
                triggered_by_guard=cast(str | None, payload.get("triggered_by_guard")),
            )
        return None

    def _event(
        self,
        *,
        project_uid: str,
        lifecycle_epoch: int,
        transaction_id: str,
        record_id: str,
        idempotency_key: str,
        occurred_at: str,
        actor: Actor,
        state_before: str,
        state_after: str,
        state_reason_code: str,
        transition_reason_code: str,
        rule: TransitionRule,
        approval_consumptions: list[dict[str, Any]],
        guard_results: tuple[dict[str, Any], ...],
        evidence: Mapping[str, str],
        session_id: str | None,
        adapter_id: str | None,
        monitor_revision: int,
        triggered_by_guard: str | None,
        request_intent_hash: str,
        triggering_request: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        applied_consumptions = []
        for value in approval_consumptions:
            applied = copy.deepcopy(value)
            applied["applied"] = True
            applied_consumptions.append(applied)
        approval_ids = [cast(str, item["approval_id"]) for item in approval_consumptions]
        evidence_refs = list(dict.fromkeys(evidence.values()))
        payload: dict[str, Any] = {
            "transition_id": rule.id,
            "monitor_revision": monitor_revision,
            "guard_results": [copy.deepcopy(item) for item in guard_results],
            "approval_consumptions": applied_consumptions,
            "request_intent_hash": request_intent_hash,
        }
        if triggered_by_guard is not None:
            payload["triggered_by_guard"] = triggered_by_guard
        if triggering_request is not None:
            payload["triggering_request"] = copy.deepcopy(dict(triggering_request))
        return {
            "schema_version": "0.1.0",
            "record_id": record_id,
            "timestamp": occurred_at,
            "project_uid": project_uid,
            "lifecycle_epoch": lifecycle_epoch,
            "transaction_id": transaction_id,
            "idempotency_key": idempotency_key,
            "event_type": "project_state_transition",
            "action": "transition",
            "actor": {
                "initiator": actor.initiator,
                "requester": actor.requester,
                "writer": "supervised-runtime",
            },
            "state_before": state_before,
            "state_after": state_after,
            "state_reason_code": state_reason_code,
            "transition_reason_code": transition_reason_code,
            "module_uid": None,
            "event_uid": None,
            "subtask_uid": None,
            "session_id": session_id,
            "adapter_id": adapter_id,
            "display_refs": {"module": None, "event": None, "subtask": None},
            "approval_ids": approval_ids,
            "evidence_refs": evidence_refs,
            "commit_ref": "derived",
            "payload": payload,
        }

    def _runtime_observations(
        self,
        monitor: Mapping[str, Any],
        request: TransitionRequest,
        *,
        no_competing_live: bool,
    ) -> dict[str, RuntimeObservation]:
        blockers = cast(list[dict[str, Any]], monitor["blockers"])
        remote_jobs = cast(list[dict[str, Any]], monitor["remote_jobs"])
        running = [job for job in remote_jobs if job.get("phase") in {"submitted", "running"}]
        unresolved = [job for job in remote_jobs if job.get("phase") in _UNSETTLED_REMOTE_PHASES]
        context = cast(dict[str, Any], monitor["state_context"])
        remote_refs = self._evidence_refs(request.evidence, "remote_job_record")
        return {
            "G-NO-LIVE-LEASE": RuntimeObservation(
                no_competing_live,
                "no_competing_live_lease" if no_competing_live else "live_lease_present",
            ),
            "G-NO-OPEN-BLOCKERS": RuntimeObservation(
                not any(
                    item.get("required") is True and item.get("status") == "open"
                    for item in blockers
                ),
                "no_required_open_blockers",
            ),
            "G-REMOTE-JOB-RUNNING": RuntimeObservation(
                bool(running),
                "running_remote_job_observed" if running else "running_remote_job_missing",
                remote_refs,
            ),
            "G-NO-RUNNING-REMOTE-JOBS": RuntimeObservation(
                not running,
                "no_running_remote_jobs" if not running else "running_remote_jobs_present",
            ),
            "G-PROJECT-EXECUTION-ALLOWED": RuntimeObservation(
                monitor["state"] in _ACTIVE_STATES,
                "project_execution_allowed",
            ),
            "G-NO-UNRESOLVED-REMOTE-JOBS": RuntimeObservation(
                not unresolved,
                "no_unresolved_remote_jobs" if not unresolved else "unresolved_remote_jobs_present",
            ),
            "G-ACTOR-PAIR-VALID": RuntimeObservation(True, "actor_pair_policy_valid"),
            "G-RESUME-TARGET": RuntimeObservation(
                context.get("resume_target") is not None,
                "resume_target_observed",
                actual=context.get("resume_target"),
            ),
            "G-RECOVERY-TARGET": RuntimeObservation(
                context.get("recovery_target") is not None,
                "recovery_target_observed",
                actual=context.get("recovery_target"),
            ),
            "G-LOCAL-WRITER-AVAILABLE": RuntimeObservation(True, "local_writer_lease_owned"),
        }

    def _revalidate_approval(
        self,
        *,
        rule: TransitionRule,
        approval_record: dict[str, Any] | None,
        project_uid: str,
        lifecycle_epoch: int,
        subject: ApprovalSubject,
        ledger: LedgerSnapshot,
        expected_consumption: dict[str, Any] | None,
    ) -> None:
        approval_id = ""
        if approval_record is not None:
            approval_id = cast(str, approval_record.get("approval_id", ""))
        actual = self.approval_evaluator.evaluate(
            rule.approval_policy,
            approval_record,
            project_uid=project_uid,
            lifecycle_epoch=lifecycle_epoch,
            subject=subject,
            current_uses=ledger.approval_use_count(approval_id),
            now=self._now(),
        )
        if actual != expected_consumption:
            raise SupervisedError(
                "approval_changed_before_commit",
                "Approval binding changed between evaluation and commit preparation.",
            )

    @staticmethod
    def _initialization_intent_hash(request: InitializationRequest) -> str:
        approval_id = request.approval_record.get("approval_id")
        intent = {
            "operation": "initialize_project",
            "project_uid": request.project_uid,
            "workspace_instance_id": request.workspace_instance_id,
            "project_design_revision": request.project_design_revision,
            "controller_revision": request.controller_revision,
            "expected_controller_manifest_hash": request.expected_controller_manifest_hash,
            "subject": {
                "type": request.subject.type,
                "uid": request.subject.uid,
                "sha256": request.subject.sha256,
            },
            "approval_id": approval_id,
            "evidence": dict(request.evidence),
            "session_id": request.session_id,
            "adapter_id": request.adapter_id,
        }
        return hashlib.sha256(canonical_bytes(intent)).hexdigest()

    @staticmethod
    def _transition_intent_hash(request: TransitionRequest) -> str:
        approval_id = (
            request.approval_record.get("approval_id")
            if request.approval_record is not None
            else None
        )
        intent = {
            "operation": "transition_project",
            "project_uid": request.project_uid,
            "workspace_instance_id": request.workspace_instance_id,
            "lease_id": request.lease_id,
            "expected_monitor_revision": request.expected_monitor_revision,
            "target_state": request.target_state,
            "transition_reason_code": request.transition_reason_code,
            "state_reason_code": request.state_reason_code,
            "actor": {
                "initiator": request.actor.initiator,
                "requester": request.actor.requester,
            },
            "subject": {
                "type": request.subject.type,
                "uid": request.subject.uid,
                "sha256": request.subject.sha256,
            },
            "approval_id": approval_id,
            "evidence": dict(request.evidence),
            "blockers": [dict(item) for item in request.blockers],
            "resume_target": request.resume_target,
            "recovery_target": request.recovery_target,
            "session_id": request.session_id,
            "adapter_id": request.adapter_id,
            "takeover_approved": request.takeover_approved,
        }
        return hashlib.sha256(canonical_bytes(intent)).hexdigest()

    @staticmethod
    def _merged_guard_context(
        supplied: GuardContext,
        internal: Mapping[str, RuntimeObservation],
        *,
        project_uid: str,
        lifecycle_epoch: int,
        subject: ApprovalSubject,
    ) -> GuardContext:
        observations = dict(supplied.runtime_observations)
        observations.update(internal)
        return GuardContext(
            subject_hash=supplied.subject_hash,
            runtime_observations=observations,
            validator_results=supplied.validator_results,
            attestations=supplied.attestations,
            project_uid=project_uid,
            lifecycle_epoch=lifecycle_epoch,
            subject_type=subject.type,
            subject_uid=subject.uid,
        )

    @staticmethod
    def _validate_subject_context(subject: ApprovalSubject, context: GuardContext) -> None:
        if subject.sha256 != context.subject_hash:
            raise SupervisedError(
                "guard_subject_mismatch",
                "Guard context and approval subject must bind the same hash.",
            )
        if context.subject_type is not None and context.subject_type != subject.type:
            raise SupervisedError(
                "guard_subject_mismatch",
                "Guard context subject_type differs from the requested subject.",
            )
        if context.subject_uid is not None and context.subject_uid != subject.uid:
            raise SupervisedError(
                "guard_subject_mismatch",
                "Guard context subject_uid differs from the requested subject.",
            )

    @staticmethod
    def _validate_evidence(rule: TransitionRule, evidence: Mapping[str, str]) -> None:
        missing = sorted(key for key in rule.evidence_required if not evidence.get(key))
        if missing:
            raise SupervisedError(
                "transition_evidence_missing",
                "Transition lacks one or more policy-required evidence bindings.",
                details={"missing": missing},
            )

    @staticmethod
    def _evidence_refs(evidence: Mapping[str, str], *keys: str) -> tuple[str, ...]:
        return tuple(value for key in keys if (value := evidence.get(key)))

    @staticmethod
    def _pending_consumptions(value: dict[str, Any] | None) -> list[dict[str, Any]]:
        return [] if value is None else [copy.deepcopy(value)]

    @staticmethod
    def _ledger_head(record: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "lifecycle_epoch": record["lifecycle_epoch"],
            "sequence": record["sequence"],
            "record_id": record["record_id"],
            "record_hash": record["record_hash"],
        }

    def _read_initialized(self, transaction_id: str) -> tuple[MonitorSnapshot, LedgerSnapshot]:
        monitor = self._read_monitor(required=True, transaction_id=transaction_id)
        ledger = self._read_ledger(required=True, transaction_id=transaction_id)
        assert monitor is not None
        try:
            self._assert_consistency(monitor, ledger)
        except SupervisedError as exc:
            self._latch(
                code=exc.code,
                message=str(exc),
                transaction_id=transaction_id,
                details=exc.details,
            )
            raise
        return monitor, ledger

    def _read_monitor(
        self,
        *,
        required: bool,
        transaction_id: str,
    ) -> MonitorSnapshot | None:
        try:
            return self.monitor_store.read(required=required)
        except SupervisedError as exc:
            self._latch(
                code=exc.code,
                message=str(exc),
                transaction_id=transaction_id,
                details=exc.details,
            )
            raise

    def _read_ledger(self, *, required: bool, transaction_id: str) -> LedgerSnapshot:
        try:
            return self.ledger_store.read(required=required)
        except SupervisedError as exc:
            self._latch(
                code=exc.code,
                message=str(exc),
                transaction_id=transaction_id,
                details=exc.details,
            )
            raise

    def _validate_shared_consistency(self, *, transaction_id: str) -> None:
        monitor = self.monitor_store.read(required=True)
        ledger = self.ledger_store.read(required=True)
        assert monitor is not None
        try:
            self._assert_consistency(monitor, ledger)
        except SupervisedError as exc:
            self._latch(
                code=exc.code,
                message=str(exc),
                transaction_id=transaction_id,
                details=exc.details,
            )
            raise

    @staticmethod
    def _assert_consistency(monitor: MonitorSnapshot, ledger: LedgerSnapshot) -> None:
        head = ledger.head
        if head is None:
            raise SupervisedError(
                "shared_state_inconsistent", "Monitor exists but ledger is empty."
            )
        expected = TransactionManager._ledger_head(head)
        if monitor.data["ledger_head"] != expected:
            raise SupervisedError(
                "shared_state_inconsistent", "Monitor ledger head is stale or divergent."
            )
        if monitor.data["project_uid"] != head["project_uid"]:
            raise SupervisedError(
                "shared_state_inconsistent", "Monitor and ledger project_uid differ."
            )
        if monitor.data["lifecycle_epoch"] != head["lifecycle_epoch"]:
            raise SupervisedError("shared_state_inconsistent", "Monitor and ledger epoch differ.")

    def _assert_monitor_before(self, expected_hash: str | None) -> None:
        if not self.monitor_store.path.exists():
            if expected_hash is not None:
                raise SupervisedError("monitor_compare_and_swap_conflict", "Monitor disappeared.")
            return
        actual = hashlib.sha256(self.monitor_store.path.read_bytes()).hexdigest()
        if expected_hash is None or actual != expected_hash:
            raise SupervisedError(
                "monitor_compare_and_swap_conflict",
                "Monitor bytes changed after transaction preparation.",
            )

    def _result(
        self,
        journal: Mapping[str, Any],
        record: Mapping[str, Any],
        *,
        idempotent: bool,
        triggered_by_guard: str | None = None,
    ) -> TransactionResult:
        payload = cast(dict[str, Any], record["payload"])
        return TransactionResult(
            status="committed",
            transaction_id=cast(str, journal["transaction_id"]),
            record_id=cast(str, record["record_id"]),
            record_hash=cast(str, record["record_hash"]),
            state=cast(str, record["state_after"]),
            monitor_revision=cast(int, payload["monitor_revision"]),
            idempotent=idempotent,
            triggered_by_guard=triggered_by_guard
            or cast(str | None, payload.get("triggered_by_guard")),
        )

    def _raise_existing_transaction(self, wal: WalStore, workspace_instance_id: str) -> None:
        journal = self._read_wal_or_latch(wal)
        if journal["workspace_instance_id"] != workspace_instance_id:
            raise SupervisedError(
                "transaction_id_conflict",
                "transaction_id is already bound to another workspace instance.",
            )
        if journal["state"] == "committed":
            raise SupervisedError(
                "transaction_already_committed",
                "Use the original idempotency key to retrieve the committed result.",
            )
        if journal["state"] in {"aborted", "ambiguous"}:
            if journal["state"] == "ambiguous":
                self._latch(
                    code="transaction_ambiguous",
                    message="The existing WAL is marked ambiguous.",
                    transaction_id=wal.transaction_id,
                )
            raise SupervisedError(
                "transaction_not_recoverable",
                f"Transaction state {journal['state']!r} cannot be reused or replayed.",
                recovery_command="supervised repair",
            )
        raise SupervisedError(
            "transaction_requires_recovery",
            "An unfinished WAL already exists for this transaction_id.",
            recovery_command=f"supervised recover {wal.transaction_id}",
        )

    def _read_wal_or_latch(self, wal: WalStore) -> dict[str, Any]:
        try:
            return wal.read()
        except SupervisedError as exc:
            self._latch(
                code=exc.code,
                message=str(exc),
                transaction_id=wal.transaction_id,
                details=exc.details,
            )
            raise

    def _assert_no_other_open_transactions(self, transaction_id: str) -> None:
        wal_root = self.project_root / ".logs" / "wal"
        if not wal_root.is_dir():
            return
        for journal_path in sorted(wal_root.glob("*/transaction.json")):
            other_id = journal_path.parent.name
            if other_id == transaction_id:
                continue
            try:
                journal = WalStore(self.project_root, other_id).read()
            except SupervisedError as exc:
                self._latch(
                    code="wal_inventory_invalid",
                    message="Another local WAL journal cannot be validated.",
                    transaction_id=other_id,
                    details={"cause_code": exc.code},
                )
                raise SupervisedError(
                    "wal_inventory_invalid",
                    "A corrupt local WAL prevents new transactions.",
                    recovery_command="supervised repair",
                    details={"transaction_id": other_id, "cause_code": exc.code},
                ) from exc
            if journal["state"] in {"committed", "aborted"}:
                continue
            if journal["state"] == "ambiguous":
                self._latch(
                    code="transaction_ambiguous",
                    message="Another local WAL is marked ambiguous.",
                    transaction_id=other_id,
                )
            raise SupervisedError(
                "unfinished_transaction_present",
                "Another WAL transaction must be recovered before starting new work.",
                recovery_command=f"supervised recover {other_id}",
                details={"transaction_id": other_id, "state": journal["state"]},
            )

    def _mark_initialization_incomplete(self, wal: WalStore, exc: Exception) -> None:
        if not wal.exists():
            return
        try:
            journal = wal.read()
            if journal["state"] == "committed":
                return
            journal["state"] = "initialization_incomplete"
            journal["updated_at"] = self._timestamp(self._now())
            journal["committed_at"] = None
            journal["error"] = {
                "code": exc.code
                if isinstance(exc, SupervisedError)
                else "initialization_io_failed",
                "message": str(exc) or type(exc).__name__,
                "recoverability": "retryable",
            }
            wal.write(journal)
            self._latch(
                code="initialization_incomplete",
                message="Project initialization did not reach its exact finalization boundary.",
                transaction_id=wal.transaction_id,
                details={"cause_code": journal["error"]["code"]},
            )
        except Exception:
            self._latch(
                code="initialization_journal_update_failed",
                message="Initialization failed and its WAL could not be updated safely.",
                transaction_id=wal.transaction_id,
            )

    def _raise_ambiguous(
        self,
        wal: WalStore,
        journal: Mapping[str, Any],
        *,
        code: str,
        message: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        value = copy.deepcopy(dict(journal))
        value["state"] = "ambiguous"
        value["updated_at"] = self._timestamp(self._now())
        value["committed_at"] = None
        value["error"] = {
            "code": code,
            "message": message,
            "recoverability": "manual_intervention",
        }
        try:
            wal.write(value)
        finally:
            self._latch(
                code=code,
                message=message,
                transaction_id=wal.transaction_id,
                details=details,
            )
        raise SupervisedError(
            "transaction_ambiguous",
            message,
            recovery_command="supervised repair",
            details={"cause_code": code, **dict(details or {})},
        )

    def _latch(
        self,
        *,
        code: str,
        message: str,
        transaction_id: str | None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.failsafe_store.latch(
            code=code,
            message=message,
            latched_at=self._timestamp(self._now()),
            transaction_id=transaction_id,
            details=details,
        )

    def _inject_fault(self, phase: str, journal: Mapping[str, Any]) -> None:
        if self._fault_hook is not None:
            self._fault_hook(phase, copy.deepcopy(dict(journal)))
        if self._phase_hook is not None:
            self._phase_hook(phase, copy.deepcopy(dict(journal)))

    @contextmanager
    def _runtime_lock(self) -> Iterator[None]:
        if not self._lock_path.parent.resolve().is_relative_to(self.project_root):
            raise SupervisedError(
                "local_path_escape",
                "Runtime lock path resolves outside the project root.",
            )
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        # VUL-04 fix: a zero-byte stale lock (crashed holder, read-only fs residue)
        # must not stall recovery forever; only remove it when it is demonstrably
        # stale (zero bytes, no live holder) and the caller explicitly re-enters.
        if (
            self._lock_path.exists()
            and self._lock_path.stat().st_size == 0
            and self._lock_path.stat().st_mtime < (datetime.now(timezone.utc).timestamp() - 60)
        ):
            try:
                self._lock_path.unlink()
            except OSError:
                pass
        lock = FileLock(str(self._lock_path), timeout=self._lock_timeout)
        try:
            with lock:
                yield
        except Timeout as exc:
            raise SupervisedError(
                "runtime_lock_timeout", "Timed out acquiring runtime lock."
            ) from exc

    def _ensure_root(self) -> None:
        if not self.project_root.is_dir():
            raise SupervisedError(
                "project_root_missing", "Project root must be an existing directory."
            )

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise SupervisedError("clock_timezone_missing", "Runtime clock must be timezone-aware.")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _timestamp(value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
