from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from conftest import TickingClock, initialization_request
from hypothesis import given, settings
from hypothesis import strategies as st

from supervised_project.errors import SupervisedError
from supervised_project.ledger import (
    LedgerStore,
    calculate_record_hash,
    canonical_bytes,
    finalize_record,
    serialize_record,
)
from supervised_project.ledger import core as ledger_core
from supervised_project.transactions import TransactionManager


def initialized_snapshot(tmp_path: Path, clock: TickingClock):
    TransactionManager(tmp_path, clock=clock).initialize(initialization_request())
    return LedgerStore(tmp_path).read()


def next_event(prior: dict[str, Any]) -> dict[str, Any]:
    event = copy.deepcopy(prior)
    for key in ("record_hash", "sequence", "previous_record_hash"):
        event.pop(key, None)
    event.update(
        {
            "record_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            "transaction_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "idempotency_key": "ledger:test:second-record",
            "timestamp": "2026-08-05T02:00:00Z",
            "state_before": "ready",
            "state_after": "cancelling",
            "state_reason_code": "cancellation_requested",
            "transition_reason_code": "cancellation_requested",
            "approval_ids": [],
            "evidence_refs": ["evidence/cancel.json"],
            "payload": {
                "transition_id": "TR-028",
                "monitor_revision": 1,
                "guard_results": [],
                "approval_consumptions": [],
            },
        }
    )
    return event


def test_canonical_hash_excludes_itself_and_rejects_non_json_numbers() -> None:
    first = canonical_bytes({"z": 1, "a": "é"})
    second = canonical_bytes({"a": "é", "z": 1})
    assert first == second == b'{"a":"\xc3\xa9","z":1}'

    record = {"record_id": "x", "record_hash": "0" * 64, "payload": {"answer": 42}}
    original = calculate_record_hash(record)
    changed_hash_only = {**record, "record_hash": "f" * 64}
    assert calculate_record_hash(changed_hash_only) == original
    with pytest.raises(SupervisedError) as nonfinite:
        canonical_bytes({"bad": float("nan")})
    assert nonfinite.value.code == "canonicalization_failed"
    with pytest.raises(SupervisedError) as invalid_record:
        finalize_record({"schema_version": "0.1.0"})
    assert invalid_record.value.code == "ledger_invalid_record"


@settings(max_examples=50, deadline=None)
@given(
    st.dictionaries(
        keys=st.text(
            alphabet=st.characters(blacklist_categories=("Cs",)),
            min_size=1,
            max_size=12,
        ),
        values=st.integers(min_value=-(2**31), max_value=2**31 - 1),
        max_size=12,
    )
)
def test_canonical_bytes_are_insertion_order_independent(values: dict[str, int]) -> None:
    reversed_values = dict(reversed(tuple(values.items())))
    assert canonical_bytes(values) == canonical_bytes(reversed_values)


def test_build_append_and_read_two_record_chain(tmp_path: Path, clock: TickingClock) -> None:
    store = LedgerStore(tmp_path)
    snapshot = initialized_snapshot(tmp_path, clock)
    assert snapshot.head is not None
    record = store.build_record(next_event(snapshot.head), snapshot)
    after = store.bytes_after_append(snapshot, record)
    store.path.write_bytes(after)

    reread = store.read()

    assert len(reread.records) == 2
    assert reread.head is not None
    assert reread.head["sequence"] == 2
    assert reread.head["previous_record_hash"] == snapshot.head["record_hash"]
    assert reread.idempotency_index["ledger:test:second-record"] == reread.head


def test_ledger_read_rejects_missing_partial_blank_json_and_shape(tmp_path: Path) -> None:
    store = LedgerStore(tmp_path)
    with pytest.raises(SupervisedError) as missing:
        store.read()
    assert missing.value.code == "ledger_missing"
    assert store.read(required=False).records == ()

    cases = [
        (b"{}", "ledger_partial_record"),
        (b"\n", "ledger_blank_line"),
        (b"{\n", "ledger_invalid_json"),
        (b"[]\n", "ledger_invalid_record"),
    ]
    for raw, code in cases:
        store.path.write_bytes(raw)
        with pytest.raises(SupervisedError) as error:
            store.read()
        assert error.value.code == code


def test_ledger_read_rejects_noncanonical_schema_and_hash(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    snapshot = initialized_snapshot(tmp_path, clock)
    assert snapshot.head is not None
    store = LedgerStore(tmp_path)
    record = snapshot.head

    noncanonical = json.dumps(record, sort_keys=False).encode("utf-8") + b"\n"
    assert noncanonical != serialize_record(record)
    store.path.write_bytes(noncanonical)
    with pytest.raises(SupervisedError) as canonical_error:
        store.read()
    assert canonical_error.value.code == "ledger_noncanonical_record"

    invalid_hash = copy.deepcopy(record)
    invalid_hash["record_hash"] = "0" * 64
    store.path.write_bytes(canonical_bytes(invalid_hash) + b"\n")
    with pytest.raises(SupervisedError) as hash_error:
        store.read()
    assert hash_error.value.code == "ledger_record_hash_mismatch"

    missing_field = copy.deepcopy(record)
    missing_field.pop("actor")
    missing_field["record_hash"] = calculate_record_hash(missing_field)
    store.path.write_bytes(canonical_bytes(missing_field) + b"\n")
    with pytest.raises(SupervisedError) as schema_error:
        store.read()
    assert schema_error.value.code == "ledger_invalid_record"


def test_ledger_rejects_duplicate_key_sequence_hash_project_and_epoch(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    store = LedgerStore(tmp_path)
    snapshot = initialized_snapshot(tmp_path, clock)
    assert snapshot.head is not None
    valid_second = store.build_record(next_event(snapshot.head), snapshot)

    duplicate = copy.deepcopy(valid_second)
    duplicate["idempotency_key"] = snapshot.head["idempotency_key"]
    duplicate = finalize_record(duplicate)
    store.path.write_bytes(snapshot.raw + serialize_record(duplicate))
    with pytest.raises(SupervisedError) as duplicate_error:
        store.read()
    assert duplicate_error.value.code == "ledger_duplicate_idempotency_key"

    mutations = [
        ({"sequence": 7}, "ledger_sequence_gap"),
        ({"previous_record_hash": "0" * 64}, "ledger_chain_broken"),
        ({"project_uid": "22222222-2222-4222-8222-222222222222"}, "ledger_project_uid_mismatch"),
        ({"lifecycle_epoch": 2, "sequence": 1}, "ledger_epoch_not_terminal"),
        ({"lifecycle_epoch": 4, "sequence": 1}, "ledger_epoch_discontinuity"),
    ]
    for mutation, code in mutations:
        changed = copy.deepcopy(valid_second)
        changed.update(mutation)
        changed = finalize_record(changed)
        store.path.write_bytes(snapshot.raw + serialize_record(changed))
        with pytest.raises(SupervisedError) as error:
            store.read()
        assert error.value.code == code


def test_build_record_rejects_project_and_bad_epoch(tmp_path: Path, clock: TickingClock) -> None:
    store = LedgerStore(tmp_path)
    snapshot = initialized_snapshot(tmp_path, clock)
    assert snapshot.head is not None
    event = next_event(snapshot.head)
    event["project_uid"] = "22222222-2222-4222-8222-222222222222"
    with pytest.raises(SupervisedError) as project:
        store.build_record(event, snapshot)
    assert project.value.code == "ledger_project_uid_mismatch"

    event = next_event(snapshot.head)
    event["lifecycle_epoch"] = 3
    with pytest.raises(SupervisedError) as epoch:
        store.build_record(event, snapshot)
    assert epoch.value.code == "ledger_epoch_discontinuity"

    event["lifecycle_epoch"] = 2
    with pytest.raises(SupervisedError) as terminal:
        store.build_record(event, snapshot)
    assert terminal.value.code == "ledger_epoch_not_terminal"

    empty = store.read(required=False)
    genesis = next_event(snapshot.head)
    genesis["lifecycle_epoch"] = 2
    with pytest.raises(SupervisedError) as genesis_epoch:
        store.build_record(genesis, type(empty)((), b"", {}, {}))
    assert genesis_epoch.value.code == "ledger_genesis_epoch_invalid"


def test_epoch_boundary_links_terminal_hash(tmp_path: Path, clock: TickingClock) -> None:
    store = LedgerStore(tmp_path)
    snapshot = initialized_snapshot(tmp_path, clock)
    assert snapshot.head is not None
    terminal_event = next_event(snapshot.head)
    terminal_event.update(
        {
            "state_before": "review",
            "state_after": "complete",
            "state_reason_code": "accepted_complete",
            "transition_reason_code": "final_acceptance",
            "payload": {"transition_id": "TR-009", "monitor_revision": 1},
        }
    )
    terminal = store.build_record(terminal_event, snapshot)
    terminal_snapshot = type(snapshot)(
        snapshot.records + (terminal,),
        snapshot.raw + serialize_record(terminal),
        {},
        {},
    )
    next_epoch = next_event(terminal)
    next_epoch.update(
        {
            "record_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
            "transaction_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
            "idempotency_key": "ledger:new-epoch:revision:two",
            "lifecycle_epoch": 2,
            "state_before": "draft",
            "state_after": "ready",
            "state_reason_code": "awaiting_activation",
            "transition_reason_code": "candidate_materialized",
            "payload": {"transition_id": "TR-001", "monitor_revision": 0},
        }
    )
    record = store.build_record(next_epoch, terminal_snapshot)
    assert record["sequence"] == 1
    assert record["previous_record_hash"] == terminal["record_hash"]


def test_approval_consumption_index_rejects_malformed_and_gaps(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    snapshot = initialized_snapshot(tmp_path, clock)
    assert snapshot.head is not None
    store = LedgerStore(tmp_path)
    base = next_event(snapshot.head)

    malformed = copy.deepcopy(base)
    malformed["payload"]["approval_consumptions"] = [
        {"approval_id": 42, "next_used_count": "one", "applied": True}
    ]
    malformed_record = store.build_record(malformed, snapshot)
    store.path.write_bytes(snapshot.raw + serialize_record(malformed_record))
    with pytest.raises(SupervisedError) as malformed_error:
        store.read()
    assert malformed_error.value.code == "ledger_approval_consumption_invalid"

    gap = copy.deepcopy(base)
    gap["approval_ids"] = ["aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"]
    gap["payload"]["approval_consumptions"] = [
        {
            "approval_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            "expected_used_count": 0,
            "next_used_count": 2,
            "applied": True,
        }
    ]
    gap_record = store.build_record(gap, snapshot)
    store.path.write_bytes(snapshot.raw + serialize_record(gap_record))
    with pytest.raises(SupervisedError) as gap_error:
        store.read()
    assert gap_error.value.code == "ledger_approval_use_gap"


def test_record_size_limit_applies_at_finalize_serialize_and_read(
    tmp_path: Path,
    clock: TickingClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = initialized_snapshot(tmp_path, clock)
    assert snapshot.head is not None
    record = snapshot.head
    monkeypatch.setattr(ledger_core, "MAX_INLINE_RECORD_SIZE", 32)
    without_hash = copy.deepcopy(record)
    without_hash.pop("record_hash")
    with pytest.raises(SupervisedError) as finalize_error:
        finalize_record(without_hash)
    assert finalize_error.value.code == "ledger_record_too_large"
    with pytest.raises(SupervisedError) as serialize_error:
        serialize_record(record)
    assert serialize_error.value.code == "ledger_record_too_large"
    with pytest.raises(SupervisedError) as read_error:
        LedgerStore(tmp_path).read()
    assert read_error.value.code == "ledger_record_too_large"


def test_position_and_consumption_helpers_cover_defensive_noop_paths(
    tmp_path: Path,
    clock: TickingClock,
) -> None:
    snapshot = initialized_snapshot(tmp_path, clock)
    assert snapshot.head is not None
    record = snapshot.head
    wrong_position = copy.deepcopy(record)
    wrong_position["sequence"] = 2
    with pytest.raises(SupervisedError) as position:
        LedgerStore._validate_position([], wrong_position)
    assert position.value.code == "ledger_genesis_position_invalid"

    wrong_hash = copy.deepcopy(record)
    wrong_hash["previous_record_hash"] = "0" * 64
    with pytest.raises(SupervisedError) as genesis_hash:
        LedgerStore._validate_position([], wrong_hash)
    assert genesis_hash.value.code == "ledger_genesis_hash_invalid"

    counts: dict[str, int] = {}
    LedgerStore._index_approval_consumptions({"payload": "not-an-object"}, counts)
    LedgerStore._index_approval_consumptions(
        {"payload": {"approval_consumptions": "not-a-list"}}, counts
    )
    LedgerStore._index_approval_consumptions(
        {"payload": {"approval_consumptions": [None, {"applied": False}]}}, counts
    )
    assert counts == {}
