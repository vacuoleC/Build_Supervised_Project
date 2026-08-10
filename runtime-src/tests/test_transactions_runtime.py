from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
import yaml
from conftest import (
    PROJECT_UID,
    SUBJECT_HASH,
    WORKSPACE_UID,
    TickingClock,
    approval_record,
    initialization_request,
)
from filelock import FileLock

from supervised_project.errors import SupervisedError
from supervised_project.guards import ApprovalSubject, GuardContext, RuntimeObservation
from supervised_project.ledger import LedgerStore, calculate_record_hash
from supervised_project.state import Actor
from supervised_project.transactions import TransactionManager, TransitionRequest
from supervised_project.transactions import manager as manager_module
from supervised_project.transactions.wal import FailsafeStore, WalStore


class SimulatedCrash(BaseException):
    pass


def crash_at(target_phase: str):
    def inject(phase: str, _journal: object) -> None:
        if phase == target_phase:
            raise SimulatedCrash(target_phase)

    return inject


def activation_request() -> TransitionRequest:
    subject = ApprovalSubject(
        "transition",
        "55555555-5555-4555-8555-555555555555",
        SUBJECT_HASH,
    )
    return TransitionRequest(
        target_state="active",
        transition_reason_code="user_activation",
        state_reason_code="executing_local_work",
        actor=Actor("user", "cli"),
        transaction_id="66666666-6666-4666-8666-666666666666",
        record_id="77777777-7777-4777-8777-777777777777",
        project_uid=PROJECT_UID,
        workspace_instance_id=WORKSPACE_UID,
        lease_id="88888888-8888-4888-8888-888888888888",
        idempotency_key="transition:ready:active:one",
        expected_monitor_revision=0,
        subject=subject,
        evidence={
            "approval_record": "evidence/activation-approval.json",
            "capability_report": "evidence/capabilities.json",
            "integrity_report": "evidence/integrity.json",
        },
        guard_context=GuardContext(
            subject_hash=SUBJECT_HASH,
            runtime_observations={
                "G-CONTROLLER-INTEGRITY": RuntimeObservation(
                    True,
                    "controller_integrity_valid",
                    ("evidence/integrity.json",),
                ),
                "G-ADAPTER-CAPABILITIES": RuntimeObservation(
                    True,
                    "adapter_capabilities_valid",
                    ("evidence/capabilities.json",),
                ),
            },
            validator_results={},
            attestations={},
        ),
        approval_record=approval_record(
            approval_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            action="activate_project",
            policy_type="explicit",
            subject=subject,
        ),
    )


def pause_request() -> TransitionRequest:
    subject = ApprovalSubject(
        "directive",
        "aaaaaaaa-1111-4111-8111-111111111111",
        SUBJECT_HASH,
    )
    return TransitionRequest(
        target_state="paused",
        transition_reason_code="pause_requested",
        state_reason_code="user_pause",
        actor=Actor("user", "cli"),
        transaction_id="aaaaaaaa-2222-4222-8222-222222222222",
        record_id="aaaaaaaa-3333-4333-8333-333333333333",
        project_uid=PROJECT_UID,
        workspace_instance_id=WORKSPACE_UID,
        lease_id="88888888-8888-4888-8888-888888888888",
        idempotency_key="transition:active:paused:one",
        expected_monitor_revision=1,
        subject=subject,
        evidence={"directive_record": "evidence/pause-directive.json"},
        guard_context=GuardContext(
            subject_hash=SUBJECT_HASH,
            runtime_observations={
                "G-DIRECTIVE-BOUND": RuntimeObservation(
                    True,
                    "directive_bound",
                    ("evidence/pause-directive.json",),
                )
            },
            validator_results={},
            attestations={},
        ),
        approval_record=approval_record(
            approval_id="aaaaaaaa-4444-4444-8444-444444444444",
            action="pause_project",
            policy_type="user-directive",
            subject=subject,
        ),
    )


def test_initialization_commits_canonical_shared_truth_and_wal(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    manager = TransactionManager(tmp_path, clock=clock)

    result = manager.initialize(initialization_request())

    assert result.as_dict() == {
        "status": "committed",
        "transaction_id": "22222222-2222-4222-8222-222222222222",
        "record_id": "33333333-3333-4333-8333-333333333333",
        "record_hash": result.record_hash,
        "state": "ready",
        "monitor_revision": 0,
        "idempotent": False,
        "triggered_by_guard": None,
    }
    monitor = yaml.safe_load((tmp_path / "monitor.yaml").read_text(encoding="utf-8"))
    snapshot = LedgerStore(tmp_path).read()
    assert monitor["state"] == "ready"
    assert monitor["ledger_head"]["record_hash"] == result.record_hash
    assert snapshot.head is not None
    assert snapshot.head["record_hash"] == calculate_record_hash(snapshot.head)
    assert snapshot.approval_use_count("99999999-9999-4999-8999-999999999999") == 1
    journal = json.loads(
        (tmp_path / ".logs/wal/22222222-2222-4222-8222-222222222222/transaction.json").read_text(
            encoding="utf-8"
        )
    )
    assert journal["state"] == "committed"
    assert journal["monitor_write"]["target_path"] == "monitor.yaml"
    assert journal["ledger_append"]["target_path"] == "whatwedo.jsonl"
    assert journal["approval_consumptions"][0]["applied"] is True


def test_initialize_and_transition_are_idempotent(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    manager = TransactionManager(tmp_path, clock=clock)
    initialization = initialization_request()
    first = manager.initialize(initialization)
    retry = manager.initialize(initialization)

    assert retry.idempotent is True
    assert retry.record_hash == first.record_hash
    assert len(LedgerStore(tmp_path).read().records) == 1

    activation = activation_request()
    activated = manager.transition(activation)
    repeated = manager.transition(activation)

    assert activated.state == "active"
    assert activated.monitor_revision == 1
    assert repeated.idempotent is True
    assert repeated.record_hash == activated.record_hash
    assert len(LedgerStore(tmp_path).read().records) == 2


def test_idempotency_key_binds_the_complete_request_intent(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    manager = TransactionManager(tmp_path, clock=clock)
    initialization = initialization_request()
    manager.initialize(initialization)
    changed_initialization = replace(initialization, controller_revision=2)
    with pytest.raises(SupervisedError) as initialization_conflict:
        manager.initialize(changed_initialization)
    assert initialization_conflict.value.code == "idempotency_conflict"

    activation = activation_request()
    manager.transition(activation)
    changed_transition = replace(activation, state_reason_code="rework_in_progress")
    with pytest.raises(SupervisedError) as transition_conflict:
        manager.transition(changed_transition)
    assert transition_conflict.value.code == "idempotency_conflict"


def test_compare_and_swap_and_idempotency_conflicts_fail_closed(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    manager = TransactionManager(tmp_path, clock=clock)
    manager.initialize(initialization_request())
    stale = activation_request()
    object.__setattr__(stale, "expected_monitor_revision", 9)

    with pytest.raises(SupervisedError, match="expected_monitor_revision") as stale_error:
        manager.transition(stale)
    assert stale_error.value.code == "monitor_revision_conflict"

    conflict = initialization_request()
    object.__setattr__(conflict, "transaction_id", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    with pytest.raises(SupervisedError) as idempotency_error:
        manager.initialize(conflict)
    assert idempotency_error.value.code == "idempotency_conflict"


def test_guard_deny_writes_neither_shared_state_nor_approval_use(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    manager = TransactionManager(tmp_path, clock=clock)
    manager.initialize(initialization_request())
    request = activation_request()
    context = request.guard_context
    observations = dict(context.runtime_observations)
    observations["G-ADAPTER-CAPABILITIES"] = RuntimeObservation(
        False,
        "adapter_capability_missing",
        ("evidence/capabilities.json",),
    )
    object.__setattr__(
        request,
        "guard_context",
        GuardContext(context.subject_hash, observations, {}, {}),
    )

    with pytest.raises(SupervisedError) as denied:
        manager.transition(request)

    assert denied.value.code == "guard_failed"
    assert (
        yaml.safe_load((tmp_path / "monitor.yaml").read_text(encoding="utf-8"))["monitor_revision"]
        == 0
    )
    assert len(LedgerStore(tmp_path).read().records) == 1
    assert not (
        tmp_path / ".logs/wal/66666666-6666-4666-8666-666666666666/transaction.json"
    ).exists()
    assert not (tmp_path / ".logs/lease.json").exists()


def test_guard_block_is_a_separate_legal_transition(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    manager = TransactionManager(tmp_path, clock=clock)
    manager.initialize(initialization_request())
    request = activation_request()
    observations = dict(request.guard_context.runtime_observations)
    observations["G-CONTROLLER-INTEGRITY"] = RuntimeObservation(
        False,
        "controller_integrity_mismatch",
        ("evidence/integrity.json",),
    )
    object.__setattr__(
        request,
        "guard_context",
        GuardContext(SUBJECT_HASH, observations, {}, {}),
    )

    result = manager.transition(request)

    monitor = yaml.safe_load((tmp_path / "monitor.yaml").read_text(encoding="utf-8"))
    snapshot = LedgerStore(tmp_path).read()
    assert result.status == "committed"
    assert result.state == "blocked"
    assert result.triggered_by_guard == "G-CONTROLLER-INTEGRITY"
    assert result.transaction_id != request.transaction_id
    assert monitor["state"] == "blocked"
    assert monitor["state_reason_code"] == "controller_integrity_mismatch"
    assert monitor["blockers"][0]["status"] == "open"
    assert len(snapshot.records) == 2
    assert (
        snapshot.approval_use_count(
            request.approval_record["approval_id"]  # type: ignore[index]
        )
        == 0
    )
    assert not (tmp_path / f".logs/wal/{request.transaction_id}/transaction.json").exists()
    assert not (tmp_path / ".logs/lease.json").exists()

    repeated = manager.transition(request)
    assert repeated.idempotent is True
    assert repeated.record_hash == result.record_hash
    assert repeated.triggered_by_guard == "G-CONTROLLER-INTEGRITY"
    changed = replace(request, state_reason_code="rework_in_progress")
    with pytest.raises(SupervisedError) as conflict:
        manager.transition(changed)
    assert conflict.value.code == "idempotency_conflict"


@pytest.mark.parametrize("phase", ["prepared", "monitor_applied", "ledger_applied"])
def test_initialization_recovers_every_crash_window(
    tmp_path: Path,
    clock: TickingClock,
    phase: str,
) -> None:
    crashing = TransactionManager(tmp_path, clock=clock, fault_hook=crash_at(phase))
    request = initialization_request()
    with pytest.raises(SimulatedCrash):
        crashing.initialize(request)

    with pytest.raises(SupervisedError) as retry_before_recovery:
        TransactionManager(tmp_path, clock=clock).initialize(request)
    assert retry_before_recovery.value.code == "transaction_requires_recovery"

    recovered = TransactionManager(tmp_path, clock=clock).recover(
        request.transaction_id,
        workspace_instance_id=request.workspace_instance_id,
    )

    assert recovered.state == "ready"
    assert recovered.record_id == request.record_id
    assert len(LedgerStore(tmp_path).read().records) == 1
    monitor = yaml.safe_load((tmp_path / "monitor.yaml").read_text(encoding="utf-8"))
    assert monitor["ledger_head"]["record_hash"] == recovered.record_hash
    assert not (tmp_path / ".logs/failsafe.json").exists()


def test_initialization_finalization_failure_latch_is_cleared_after_recovery(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    def fail_finalization(phase: str, _journal: object) -> None:
        if phase == "ledger_applied":
            raise RuntimeError("simulated finalization failure")

    request = initialization_request()
    with pytest.raises(RuntimeError):
        TransactionManager(tmp_path, clock=clock, phase_hook=fail_finalization).initialize(request)
    assert (tmp_path / ".logs/failsafe.json").exists()

    result = TransactionManager(tmp_path, clock=clock).recover(
        request.transaction_id,
        workspace_instance_id=request.workspace_instance_id,
    )
    assert result.state == "ready"
    assert not (tmp_path / ".logs/failsafe.json").exists()


@pytest.mark.parametrize("phase", ["prepared", "monitor_applied", "ledger_applied"])
def test_transition_recovers_every_crash_window(
    tmp_path: Path,
    clock: TickingClock,
    phase: str,
) -> None:
    TransactionManager(tmp_path, clock=clock).initialize(initialization_request())
    request = activation_request()
    crashing = TransactionManager(tmp_path, clock=clock, fault_hook=crash_at(phase))
    with pytest.raises(SimulatedCrash):
        crashing.transition(request)

    with pytest.raises(SupervisedError) as retry_before_recovery:
        TransactionManager(tmp_path, clock=clock).transition(request)
    assert retry_before_recovery.value.code == "transaction_requires_recovery"

    recovered = TransactionManager(tmp_path, clock=clock).recover(
        request.transaction_id,
        workspace_instance_id=request.workspace_instance_id,
    )

    assert recovered.state == "active"
    assert recovered.monitor_revision == 1
    assert len(LedgerStore(tmp_path).read().records) == 2
    assert (tmp_path / ".logs/lease.json").exists()


def test_recovery_repairs_ledger_applied_before_monitor(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    request = initialization_request()
    crashing = TransactionManager(tmp_path, clock=clock, fault_hook=crash_at("prepared"))
    with pytest.raises(SimulatedCrash):
        crashing.initialize(request)
    wal_root = tmp_path / f".logs/wal/{request.transaction_id}"
    (tmp_path / "whatwedo.jsonl").write_bytes((wal_root / "ledger-event.json").read_bytes())

    recovered = TransactionManager(tmp_path, clock=clock).recover(
        request.transaction_id,
        workspace_instance_id=request.workspace_instance_id,
    )

    assert recovered.state == "ready"
    assert (tmp_path / "monitor.yaml").exists()
    assert len(LedgerStore(tmp_path).read().records) == 1


def test_recovery_rejects_cross_clone_and_latches_byte_mismatch(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    request = initialization_request()
    crashing = TransactionManager(tmp_path, clock=clock, fault_hook=crash_at("prepared"))
    with pytest.raises(SimulatedCrash):
        crashing.initialize(request)

    manager = TransactionManager(tmp_path, clock=clock)
    with pytest.raises(SupervisedError) as cross_clone:
        manager.recover(
            request.transaction_id,
            workspace_instance_id="aaaaaaaa-1111-4111-8111-111111111111",
        )
    assert cross_clone.value.code == "cross_clone_wal_replay_forbidden"

    pending = tmp_path / f".logs/wal/{request.transaction_id}/monitor.yaml.tmp"
    pending.write_bytes(pending.read_bytes() + b"\n")
    with pytest.raises(SupervisedError) as mismatch:
        manager.recover(
            request.transaction_id,
            workspace_instance_id=request.workspace_instance_id,
        )
    assert mismatch.value.code == "transaction_ambiguous"
    assert (tmp_path / ".logs/failsafe.json").exists()
    journal = json.loads(
        (tmp_path / f".logs/wal/{request.transaction_id}/transaction.json").read_text(
            encoding="utf-8"
        )
    )
    assert journal["state"] == "ambiguous"
    with pytest.raises(SupervisedError) as already_ambiguous:
        manager.recover(
            request.transaction_id,
            workspace_instance_id=request.workspace_instance_id,
        )
    assert already_ambiguous.value.code == "transaction_not_recoverable"


def test_constructor_root_and_clock_preconditions(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        TransactionManager(tmp_path, maximum_recovery_attempts=0)
    missing_root = tmp_path / "missing"
    with pytest.raises(SupervisedError) as root_error:
        TransactionManager(missing_root).initialize(initialization_request())
    assert root_error.value.code == "project_root_missing"

    naive = TransactionManager(tmp_path, clock=lambda: datetime(2026, 8, 5))
    with pytest.raises(SupervisedError) as clock_error:
        naive.initialize(initialization_request())
    assert clock_error.value.code == "clock_timezone_missing"
    assert TransactionManager(tmp_path)._now().tzinfo is not None


def test_initialize_rejects_existing_truth_failsafe_and_existing_wal(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    initialized_root = tmp_path / "initialized"
    initialized_root.mkdir()
    manager = TransactionManager(initialized_root, clock=clock)
    manager.initialize(initialization_request())
    different = replace(
        initialization_request(),
        transaction_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        record_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        idempotency_key="initialize:different:revision:1",
    )
    with pytest.raises(SupervisedError) as existing:
        manager.initialize(different)
    assert existing.value.code == "project_already_initialized"

    for name, shared_file in (
        ("monitor-only", "monitor.yaml"),
        ("ledger-only", "whatwedo.jsonl"),
    ):
        partial_root = tmp_path / name
        partial_root.mkdir()
        (partial_root / shared_file).write_bytes((initialized_root / shared_file).read_bytes())
        with pytest.raises(SupervisedError) as partial:
            TransactionManager(partial_root, clock=clock).initialize(initialization_request())
        assert partial.value.code == "initialization_shared_state_incomplete"
        assert (partial_root / ".logs/failsafe.json").exists()

    failsafe_root = tmp_path / "failsafe"
    failsafe_root.mkdir()
    FailsafeStore(failsafe_root).latch(
        code="test",
        message="latched",
        latched_at="2026-08-05T00:00:00Z",
        transaction_id=None,
    )
    with pytest.raises(SupervisedError) as failsafe:
        TransactionManager(failsafe_root, clock=clock).initialize(initialization_request())
    assert failsafe.value.code == "failsafe_latched"

    wal_root = tmp_path / "wal"
    wal_root.mkdir()
    request = initialization_request()
    crashing = TransactionManager(wal_root, clock=clock, fault_hook=crash_at("prepared"))
    with pytest.raises(SimulatedCrash):
        crashing.initialize(request)
    with pytest.raises(SupervisedError) as unfinished:
        TransactionManager(wal_root, clock=clock).initialize(request)
    assert unfinished.value.code == "transaction_requires_recovery"
    different_transaction = replace(
        request,
        transaction_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        record_id="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        idempotency_key="initialize:another:pending:transaction",
    )
    with pytest.raises(SupervisedError) as other_open:
        TransactionManager(wal_root, clock=clock).initialize(different_transaction)
    assert other_open.value.code == "unfinished_transaction_present"
    other_workspace = replace(
        request,
        workspace_instance_id="aaaaaaaa-1111-4111-8111-111111111111",
    )
    with pytest.raises(SupervisedError) as conflict:
        TransactionManager(wal_root, clock=clock).initialize(other_workspace)
    assert conflict.value.code == "transaction_id_conflict"


def test_recover_committed_rejects_terminal_wal_and_attempt_exhaustion(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    committed_root = tmp_path / "committed"
    committed_root.mkdir()
    request = initialization_request()
    manager = TransactionManager(committed_root, clock=clock)
    original = manager.initialize(request)
    repeated = manager.recover(
        request.transaction_id,
        workspace_instance_id=request.workspace_instance_id,
    )
    assert repeated.record_hash == original.record_hash

    wal = WalStore(committed_root, request.transaction_id)
    journal = wal.read()
    journal["state"] = "aborted"
    journal["committed_at"] = None
    journal["error"] = {
        "code": "test_abort",
        "message": "aborted for test",
        "recoverability": "manual_intervention",
    }
    wal.write(journal)
    with pytest.raises(SupervisedError) as terminal:
        manager.recover(
            request.transaction_id,
            workspace_instance_id=request.workspace_instance_id,
        )
    assert terminal.value.code == "transaction_not_recoverable"

    attempts_root = tmp_path / "attempts"
    attempts_root.mkdir()
    crashing = TransactionManager(
        attempts_root,
        clock=clock,
        fault_hook=crash_at("prepared"),
        maximum_recovery_attempts=1,
    )
    with pytest.raises(SimulatedCrash):
        crashing.initialize(request)
    attempts_wal = WalStore(attempts_root, request.transaction_id)
    attempts_journal = attempts_wal.read()
    attempts_journal["recovery"]["attempts"] = 1
    attempts_wal.write(attempts_journal)
    with pytest.raises(SupervisedError) as exhausted:
        TransactionManager(attempts_root, clock=clock).recover(
            request.transaction_id,
            workspace_instance_id=request.workspace_instance_id,
        )
    assert exhausted.value.code == "transaction_ambiguous"
    assert WalStore(attempts_root, request.transaction_id).read()["state"] == "ambiguous"


def test_transition_preparation_errors_release_new_lease_and_failsafe_blocks(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    manager = TransactionManager(tmp_path, clock=clock)
    manager.initialize(initialization_request())
    wrong_project = replace(
        activation_request(),
        project_uid="aaaaaaaa-1111-4111-8111-111111111111",
    )
    with pytest.raises(SupervisedError) as project:
        manager.transition(wrong_project)
    assert project.value.code == "project_uid_mismatch"

    missing_evidence = replace(activation_request(), evidence={})
    with pytest.raises(SupervisedError) as evidence:
        manager.transition(missing_evidence)
    assert evidence.value.code == "transition_evidence_missing"
    assert not (tmp_path / ".logs/lease.json").exists()

    wrong_subject = replace(
        activation_request(),
        guard_context=GuardContext("b" * 64, {}, {}, {}),
    )
    with pytest.raises(SupervisedError) as subject:
        manager.transition(wrong_subject)
    assert subject.value.code == "guard_subject_mismatch"
    assert not (tmp_path / ".logs/lease.json").exists()

    FailsafeStore(tmp_path).latch(
        code="test",
        message="latched",
        latched_at="2026-08-05T00:00:00Z",
        transaction_id=None,
    )
    with pytest.raises(SupervisedError) as failsafe:
        manager.transition(activation_request())
    assert failsafe.value.code == "failsafe_latched"


def test_shared_corruption_latches_failsafe(tmp_path: Path, clock: TickingClock) -> None:
    monitor_root = tmp_path / "monitor"
    monitor_root.mkdir()
    TransactionManager(monitor_root, clock=clock).initialize(initialization_request())
    (monitor_root / "monitor.yaml").write_bytes(b"\xff")
    with pytest.raises(SupervisedError) as monitor_error:
        TransactionManager(monitor_root, clock=clock).transition(activation_request())
    assert monitor_error.value.code == "monitor_invalid"
    assert (monitor_root / ".logs/failsafe.json").exists()

    ledger_root = tmp_path / "ledger"
    ledger_root.mkdir()
    TransactionManager(ledger_root, clock=clock).initialize(initialization_request())
    (ledger_root / "whatwedo.jsonl").write_bytes(b"{}")
    with pytest.raises(SupervisedError) as ledger_error:
        TransactionManager(ledger_root, clock=clock).transition(activation_request())
    assert ledger_error.value.code == "ledger_partial_record"
    assert (ledger_root / ".logs/failsafe.json").exists()


def test_initialization_io_failure_is_marked_incomplete(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    def conflict_after_monitor(phase: str, _journal: object) -> None:
        if phase == "monitor_applied":
            (tmp_path / "whatwedo.jsonl").write_bytes(b"conflict")

    request = initialization_request()
    manager = TransactionManager(tmp_path, clock=clock, fault_hook=conflict_after_monitor)
    with pytest.raises(SupervisedError) as conflict:
        manager.initialize(request)
    assert conflict.value.code == "ledger_compare_and_swap_conflict"
    journal = WalStore(tmp_path, request.transaction_id).read()
    assert journal["state"] == "initialization_incomplete"
    assert journal["error"]["code"] == "ledger_compare_and_swap_conflict"


def test_recovery_physical_mismatch_and_retryable_io_error(
    tmp_path: Path,
    clock: TickingClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mismatch_root = tmp_path / "mismatch"
    mismatch_root.mkdir()
    request = initialization_request()
    with pytest.raises(SimulatedCrash):
        TransactionManager(
            mismatch_root,
            clock=clock,
            fault_hook=crash_at("prepared"),
        ).initialize(request)
    (mismatch_root / "monitor.yaml").write_text("unexpected: true\n", encoding="utf-8")
    with pytest.raises(SupervisedError) as mismatch:
        TransactionManager(mismatch_root, clock=clock).recover(
            request.transaction_id,
            workspace_instance_id=request.workspace_instance_id,
        )
    assert mismatch.value.code == "transaction_ambiguous"

    io_root = tmp_path / "io"
    io_root.mkdir()
    with pytest.raises(SimulatedCrash):
        TransactionManager(
            io_root,
            clock=clock,
            fault_hook=crash_at("prepared"),
        ).initialize(request)

    def fail_write(_path: Path, _payload: bytes) -> None:
        raise OSError("simulated disk failure")

    monkeypatch.setattr(manager_module, "atomic_write_bytes", fail_write)
    with pytest.raises(SupervisedError) as io_error:
        TransactionManager(io_root, clock=clock).recover(
            request.transaction_id,
            workspace_instance_id=request.workspace_instance_id,
        )
    assert io_error.value.code == "recovery_io_failed"


def test_recovered_pause_releases_lease(tmp_path: Path, clock: TickingClock) -> None:
    manager = TransactionManager(tmp_path, clock=clock)
    manager.initialize(initialization_request())
    manager.transition(activation_request())
    request = pause_request()
    with pytest.raises(SimulatedCrash):
        TransactionManager(
            tmp_path,
            clock=clock,
            fault_hook=crash_at("ledger_applied"),
        ).transition(request)
    assert (tmp_path / ".logs/lease.json").exists()

    result = TransactionManager(tmp_path, clock=clock).recover(
        request.transaction_id,
        workspace_instance_id=request.workspace_instance_id,
    )

    assert result.state == "paused"
    assert not (tmp_path / ".logs/lease.json").exists()


def test_runtime_lock_timeout_is_stable_error(tmp_path: Path, clock: TickingClock) -> None:
    lock_path = tmp_path / ".logs/wal/.runtime.lock"
    lock_path.parent.mkdir(parents=True)
    with FileLock(str(lock_path)), pytest.raises(SupervisedError) as timeout:
        TransactionManager(tmp_path, clock=clock, lock_timeout=0).initialize(
            initialization_request()
        )
    assert timeout.value.code == "runtime_lock_timeout"
