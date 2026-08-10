from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import PROJECT_UID, SUBJECT_HASH, WORKSPACE_UID, TickingClock, initialization_request
from test_transactions_runtime import SimulatedCrash, activation_request, crash_at

from supervised_project.errors import SupervisedError
from supervised_project.guards import GuardFailure
from supervised_project.ledger import LedgerSnapshot, canonical_bytes, finalize_record
from supervised_project.state import MonitorSnapshot, MonitorStore
from supervised_project.transactions import TransactionManager
from supervised_project.transactions.wal import WalStore


def prepared_initialization(root: Path) -> tuple[TransactionManager, WalStore, dict[str, Any]]:
    root.mkdir()
    clock = TickingClock()
    request = initialization_request()
    manager = TransactionManager(root, clock=clock, fault_hook=crash_at("prepared"))
    with pytest.raises(SimulatedCrash):
        manager.initialize(request)
    wal = WalStore(root, request.transaction_id)
    return TransactionManager(root, clock=clock), wal, wal.read()


def test_transition_detects_unfinished_and_committed_transaction_ids(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    unfinished_root = tmp_path / "unfinished"
    unfinished_root.mkdir()
    TransactionManager(unfinished_root, clock=clock).initialize(initialization_request())
    request = activation_request()
    with pytest.raises(SimulatedCrash):
        TransactionManager(
            unfinished_root,
            clock=clock,
            fault_hook=crash_at("prepared"),
        ).transition(request)
    with pytest.raises(SupervisedError) as unfinished:
        TransactionManager(unfinished_root, clock=clock).transition(request)
    assert unfinished.value.code == "transaction_requires_recovery"

    committed_root = tmp_path / "committed"
    committed_root.mkdir()
    TransactionManager(committed_root, clock=clock).initialize(initialization_request())
    reused = copy.deepcopy(activation_request())
    object.__setattr__(
        reused,
        "transaction_id",
        initialization_request().transaction_id,
    )
    with pytest.raises(SupervisedError) as committed:
        TransactionManager(committed_root, clock=clock).transition(reused)
    assert committed.value.code == "transaction_already_committed"


def test_guard_failsafe_effect_latches_and_releases_lease(
    tmp_path: Path,
    clock: TickingClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = TransactionManager(tmp_path, clock=clock)
    manager.initialize(initialization_request())
    result = {
        "guard_id": "G-CONTROLLER-INTEGRITY",
        "result": "fail",
    }

    def fail_guard(*_args: object, **_kwargs: object) -> tuple[dict[str, Any], ...]:
        raise GuardFailure("failsafe", result)

    monkeypatch.setattr(manager.guard_engine, "evaluate", fail_guard)
    with pytest.raises(GuardFailure):
        manager.transition(activation_request())
    assert (tmp_path / ".logs/failsafe.json").exists()
    assert not (tmp_path / ".logs/lease.json").exists()


def test_failed_guard_block_transition_latches_uncertainty(
    tmp_path: Path,
    clock: TickingClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = TransactionManager(tmp_path, clock=clock)
    manager.initialize(initialization_request())
    monitor = manager.monitor_store.read()
    assert monitor is not None
    failure = GuardFailure(
        "block",
        {"guard_id": "G-CONTROLLER-INTEGRITY", "result": "fail"},
    )

    def fail_transition(*_args: object, **_kwargs: object) -> None:
        raise SupervisedError("synthetic_failure", "cannot block")

    monkeypatch.setattr(manager, "_transition_locked", fail_transition)
    with pytest.raises(SupervisedError) as error:
        manager._commit_guard_block(activation_request(), monitor, failure)
    assert error.value.code == "synthetic_failure"
    latch = json.loads((tmp_path / ".logs/failsafe.json").read_text(encoding="utf-8"))
    assert latch["code"] == "guard_block_transition_failed"


def test_pending_validation_rejects_all_bound_byte_mismatches(tmp_path: Path) -> None:
    manager, wal, journal = prepared_initialization(tmp_path / "base")
    original_monitor, original_ledger = wal.read_pending()

    ledger_cases: list[tuple[bytes, dict[str, Any], str]] = [
        (b"not-json\n", journal, "wal_ledger_line_invalid"),
        (b"[]\n", journal, "wal_ledger_line_invalid"),
    ]
    record = json.loads(original_ledger)
    noncanonical = json.dumps(record, indent=2).encode("utf-8") + b"\n"
    ledger_cases.append((noncanonical, journal, "wal_ledger_line_invalid"))
    one_line_noncanonical = json.dumps(record, separators=(", ", ": ")).encode("utf-8") + b"\n"
    ledger_cases.append((one_line_noncanonical, journal, "wal_ledger_line_invalid"))
    malformed_record = copy.deepcopy(record)
    malformed_record.pop("actor")
    malformed_record["record_hash"] = hashlib.sha256(
        canonical_bytes(
            {key: value for key, value in malformed_record.items() if key != "record_hash"}
        )
    ).hexdigest()
    ledger_cases.append(
        (canonical_bytes(malformed_record) + b"\n", journal, "wal_ledger_line_invalid")
    )

    for index, (ledger_bytes, case_journal, code) in enumerate(ledger_cases):
        case_root = tmp_path / f"ledger-{index}"
        case_manager, case_wal, actual_journal = prepared_initialization(case_root)
        case_wal.ledger_pending_path.write_bytes(ledger_bytes)
        with pytest.raises(SupervisedError) as error:
            case_manager._validated_pending(case_wal, case_journal or actual_journal)
        assert error.value.code == code

    binding_journal = copy.deepcopy(journal)
    binding_journal["ledger_append"]["record_id"] = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    with pytest.raises(SupervisedError) as binding:
        manager._validated_pending(wal, binding_journal)
    assert binding.value.code == "wal_ledger_binding_mismatch"

    offset_journal = copy.deepcopy(journal)
    offset_journal["ledger_append"]["offset_after"] += 1
    with pytest.raises(SupervisedError) as offset:
        manager._validated_pending(wal, offset_journal)
    assert offset.value.code == "wal_ledger_offset_mismatch"

    for index, monitor_bytes in enumerate((b"\xff", b"[]\n", b"{}\n")):
        case_manager, case_wal, case_journal = prepared_initialization(
            tmp_path / f"monitor-{index}"
        )
        case_wal.monitor_pending_path.write_bytes(monitor_bytes)
        case_journal["monitor_write"]["after_hash"] = hashlib.sha256(monitor_bytes).hexdigest()
        with pytest.raises(SupervisedError) as monitor_error:
            case_manager._validated_pending(case_wal, case_journal)
        assert monitor_error.value.code == "wal_monitor_invalid"

    parsed_monitor = yaml.safe_load(original_monitor.decode("utf-8"))
    monitor_mutations = [
        ("last_transaction_id", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
        ("project_uid", "aaaaaaaa-1111-4111-8111-111111111111"),
    ]
    for key, value in monitor_mutations:
        changed = copy.deepcopy(parsed_monitor)
        changed[key] = value
        changed_bytes = MonitorStore.serialize(changed)
        changed_journal = copy.deepcopy(journal)
        changed_journal["monitor_write"]["after_hash"] = hashlib.sha256(changed_bytes).hexdigest()
        wal.monitor_pending_path.write_bytes(changed_bytes)
        with pytest.raises(SupervisedError) as monitor_binding:
            manager._validated_pending(wal, changed_journal)
        assert monitor_binding.value.code == "wal_monitor_binding_mismatch"

    changed = copy.deepcopy(parsed_monitor)
    changed["ledger_head"]["record_hash"] = "0" * 64
    changed_bytes = MonitorStore.serialize(changed)
    changed_journal = copy.deepcopy(journal)
    changed_journal["monitor_write"]["after_hash"] = hashlib.sha256(changed_bytes).hexdigest()
    wal.monitor_pending_path.write_bytes(changed_bytes)
    with pytest.raises(SupervisedError) as head_binding:
        manager._validated_pending(wal, changed_journal)
    assert head_binding.value.code == "wal_monitor_binding_mismatch"


def test_pending_ledger_transaction_and_project_bindings(tmp_path: Path) -> None:
    manager, wal, journal = prepared_initialization(tmp_path / "binding")
    _, ledger_line = wal.read_pending()
    original = json.loads(ledger_line)
    for key, value in (
        ("transaction_id", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
        ("project_uid", "aaaaaaaa-1111-4111-8111-111111111111"),
    ):
        record = copy.deepcopy(original)
        record[key] = value
        record = finalize_record(record)
        changed_line = canonical_bytes(record) + b"\n"
        wal.ledger_pending_path.write_bytes(changed_line)
        changed_journal = copy.deepcopy(journal)
        changed_journal["ledger_append"].update(
            {
                "record_id": record["record_id"],
                "sequence": record["sequence"],
                "record_hash": record["record_hash"],
                "offset_after": len(changed_line),
            }
        )
        with pytest.raises(SupervisedError) as error:
            manager._validated_pending(wal, changed_journal)
        assert error.value.code == "wal_ledger_binding_mismatch"


def test_ledger_classification_and_predecessor_fail_closed(tmp_path: Path) -> None:
    manager, wal, journal = prepared_initialization(tmp_path / "classify")
    _, ledger_line = wal.read_pending()
    record = json.loads(ledger_line)
    manager.ledger_store.path.write_bytes(b"unexpected")
    position, _ = manager._classify_ledger(journal, ledger_line, record)
    assert position == "unexpected"

    empty = LedgerSnapshot((), b"", {}, {})
    bad_genesis = copy.deepcopy(record)
    bad_genesis["sequence"] = 2
    with pytest.raises(SupervisedError) as genesis:
        manager._validate_record_follows(empty, bad_genesis)
    assert genesis.value.code == "wal_ledger_predecessor_mismatch"

    prior = copy.deepcopy(record)
    snapshot = LedgerSnapshot((prior,), ledger_line, {}, {})
    cases = [
        ({"project_uid": "aaaaaaaa-1111-4111-8111-111111111111"}, "project"),
        ({"previous_record_hash": "0" * 64}, "hash"),
        ({"sequence": 9}, "sequence"),
    ]
    for mutation, _label in cases:
        following = copy.deepcopy(record)
        following.update(
            {
                "sequence": 2,
                "previous_record_hash": prior["record_hash"],
            }
        )
        following.update(mutation)
        with pytest.raises(SupervisedError) as error:
            manager._validate_record_follows(snapshot, following)
        assert error.value.code == "wal_ledger_predecessor_mismatch"

    next_epoch = copy.deepcopy(record)
    next_epoch.update(
        {
            "lifecycle_epoch": 2,
            "sequence": 1,
            "previous_record_hash": prior["record_hash"],
        }
    )
    manager._validate_record_follows(snapshot, next_epoch)


def test_consistency_monitor_cas_and_missing_committed_record(tmp_path: Path) -> None:
    root = tmp_path / "consistent"
    root.mkdir()
    clock = TickingClock()
    manager = TransactionManager(root, clock=clock)
    manager.initialize(initialization_request())
    monitor = manager.monitor_store.read()
    ledger = manager.ledger_store.read()
    assert monitor is not None and ledger.head is not None

    empty = LedgerSnapshot((), b"", {}, {})
    with pytest.raises(SupervisedError):
        manager._assert_consistency(monitor, empty)
    changes = [
        ("ledger_head", {**monitor.data["ledger_head"], "record_hash": "0" * 64}),
        ("project_uid", "aaaaaaaa-1111-4111-8111-111111111111"),
        ("lifecycle_epoch", 2),
    ]
    for key, value in changes:
        data = copy.deepcopy(monitor.data)
        data[key] = value
        changed = MonitorSnapshot(data, monitor.raw, monitor.sha256)
        with pytest.raises(SupervisedError) as consistency:
            manager._assert_consistency(changed, ledger)
        assert consistency.value.code == "shared_state_inconsistent"

    manager.monitor_store.path.unlink()
    with pytest.raises(SupervisedError) as missing_monitor:
        manager._assert_monitor_before("a" * 64)
    assert missing_monitor.value.code == "monitor_compare_and_swap_conflict"
    manager.monitor_store.path.write_bytes(b"changed")
    with pytest.raises(SupervisedError) as changed_monitor:
        manager._assert_monitor_before("a" * 64)
    assert changed_monitor.value.code == "monitor_compare_and_swap_conflict"

    journal = WalStore(root, initialization_request().transaction_id).read()
    journal["idempotency_key"] = "missing:committed:record"
    with pytest.raises(SupervisedError) as missing_record:
        manager._classify_existing_record(journal)
    assert missing_record.value.code == "committed_transaction_missing"


def test_mark_initialization_incomplete_defensive_branches(
    tmp_path: Path,
    clock: TickingClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = TransactionManager(tmp_path, clock=clock)
    absent = WalStore(tmp_path, initialization_request().transaction_id)
    manager._mark_initialization_incomplete(absent, RuntimeError("before WAL"))

    manager.initialize(initialization_request())
    committed = WalStore(tmp_path, initialization_request().transaction_id)
    manager._mark_initialization_incomplete(committed, RuntimeError("already committed"))
    assert committed.read()["state"] == "committed"

    root = tmp_path / "broken-update"
    _, wal, _ = prepared_initialization(root)
    recovery_manager = TransactionManager(root, clock=clock)

    def fail_read() -> dict[str, Any]:
        raise OSError("cannot read journal")

    monkeypatch.setattr(wal, "read", fail_read)
    recovery_manager._mark_initialization_incomplete(wal, RuntimeError("failed"))
    assert (root / ".logs/failsafe.json").exists()


def test_wal_read_detects_path_identity_mismatch(tmp_path: Path) -> None:
    manager, wal, journal = prepared_initialization(tmp_path / "wal-mismatch")
    del manager
    journal["transaction_id"] = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    wal.journal_path.write_text(
        json.dumps(journal, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SupervisedError) as mismatch:
        wal.read()
    assert mismatch.value.code == "transaction_journal_mismatch"


def test_existing_owned_lease_survives_pre_wal_rejection(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    manager = TransactionManager(tmp_path, clock=clock)
    manager.initialize(initialization_request())
    request = activation_request()
    manager.lease_store.acquire(
        project_uid=PROJECT_UID,
        workspace_instance_id=WORKSPACE_UID,
        lease_id=request.lease_id,
        now=datetime(2026, 8, 5, tzinfo=timezone.utc),
        takeover_approved=False,
    )
    denied = copy.deepcopy(request)
    observations = dict(denied.guard_context.runtime_observations)
    observations["G-ADAPTER-CAPABILITIES"] = type(observations["G-ADAPTER-CAPABILITIES"])(
        False, "capability_missing", ("evidence/capabilities.json",)
    )
    object.__setattr__(
        denied,
        "guard_context",
        type(denied.guard_context)(SUBJECT_HASH, observations, {}, {}),
    )
    with pytest.raises(GuardFailure):
        manager.transition(denied)
    assert manager.lease_store.read() is not None

    missing = copy.deepcopy(request)
    object.__setattr__(missing, "evidence", {})
    with pytest.raises(SupervisedError) as regular_error:
        manager.transition(missing)
    assert regular_error.value.code == "transition_evidence_missing"
    assert manager.lease_store.read() is not None


def test_shared_divergence_latches_on_read_and_post_commit_validation(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    read_root = tmp_path / "read"
    read_root.mkdir()
    read_manager = TransactionManager(read_root, clock=clock)
    read_manager.initialize(initialization_request())
    monitor = read_manager.monitor_store.read()
    assert monitor is not None
    divergent = copy.deepcopy(monitor.data)
    divergent["ledger_head"]["record_hash"] = "0" * 64
    read_manager.monitor_store.path.write_bytes(MonitorStore.serialize(divergent))
    with pytest.raises(SupervisedError) as read_error:
        read_manager.transition(activation_request())
    assert read_error.value.code == "shared_state_inconsistent"
    assert (read_root / ".logs/failsafe.json").exists()

    validation_root = tmp_path / "validation"
    validation_root.mkdir()
    validation_manager = TransactionManager(validation_root, clock=clock)
    validation_manager.initialize(initialization_request())
    monitor = validation_manager.monitor_store.read()
    assert monitor is not None
    divergent = copy.deepcopy(monitor.data)
    divergent["ledger_head"]["record_hash"] = "0" * 64
    validation_manager.monitor_store.path.write_bytes(MonitorStore.serialize(divergent))
    with pytest.raises(SupervisedError) as validation_error:
        validation_manager._validate_shared_consistency(
            transaction_id=initialization_request().transaction_id
        )
    assert validation_error.value.code == "shared_state_inconsistent"
    assert (validation_root / ".logs/failsafe.json").exists()
