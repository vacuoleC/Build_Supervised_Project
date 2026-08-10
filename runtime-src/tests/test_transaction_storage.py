from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import PROJECT_UID, WORKSPACE_UID

from supervised_project.errors import SupervisedError
from supervised_project.transactions.lease import LeaseRecord, LeaseStore
from supervised_project.transactions.wal import FailsafeStore, WalStore

TX_ID = "22222222-2222-4222-8222-222222222222"
LEASE_ID = "88888888-8888-4888-8888-888888888888"
NOW = datetime(2026, 8, 5, tzinfo=timezone.utc)


def minimal_journal(wal: WalStore) -> dict[str, object]:
    return {
        "schema_version": "0.1.0",
        "transaction_id": TX_ID,
        "project_uid": PROJECT_UID,
        "lifecycle_epoch": 1,
        "workspace_instance_id": WORKSPACE_UID,
        "lease_id": None,
        "idempotency_key": "storage:test:transaction",
        "expected_monitor_revision": None,
        "operation": "initialize_project",
        "intent_hash": "a" * 64,
        "state": "prepared",
        "approval_consumptions": [],
        "monitor_write": {
            "target_path": "monitor.yaml",
            "temporary_path": wal.monitor_pending_relative,
            "before_hash": None,
            "after_hash": "b" * 64,
            "next_revision": 0,
            "applied": False,
        },
        "ledger_append": {
            "target_path": "whatwedo.jsonl",
            "temporary_path": wal.ledger_pending_relative,
            "record_id": "33333333-3333-4333-8333-333333333333",
            "sequence": 1,
            "record_hash": "c" * 64,
            "offset_before": 0,
            "offset_after": 10,
            "applied": False,
        },
        "recovery": {"attempts": 0, "maximum_attempts": 3, "last_attempt_at": None},
        "prepared_at": "2026-08-05T00:00:00Z",
        "updated_at": "2026-08-05T00:00:00Z",
        "committed_at": None,
        "error": None,
    }


def test_lease_lifecycle_conflict_expiry_and_takeover(tmp_path: Path) -> None:
    store = LeaseStore(tmp_path)
    record, written, live_before = store.acquire(
        project_uid=PROJECT_UID,
        workspace_instance_id=WORKSPACE_UID,
        lease_id=LEASE_ID,
        now=NOW,
        takeover_approved=False,
    )
    assert written is True
    assert live_before is False
    assert record.is_active(NOW)
    assert store.read() == record

    repeated, written, live_before = store.acquire(
        project_uid=PROJECT_UID,
        workspace_instance_id=WORKSPACE_UID,
        lease_id=LEASE_ID,
        now=NOW,
        takeover_approved=False,
    )
    assert repeated == record
    assert written is False
    assert live_before is True

    with pytest.raises(SupervisedError) as conflict:
        store.acquire(
            project_uid=PROJECT_UID,
            workspace_instance_id=WORKSPACE_UID,
            lease_id="99999999-9999-4999-8999-999999999999",
            now=NOW,
            takeover_approved=False,
        )
    assert conflict.value.code == "lease_conflict"
    assert (
        store.assert_owner(
            project_uid=PROJECT_UID,
            workspace_instance_id=WORKSPACE_UID,
            lease_id=LEASE_ID,
            now=NOW,
        )
        == record
    )
    with pytest.raises(SupervisedError) as owner:
        store.assert_owner(
            project_uid=PROJECT_UID,
            workspace_instance_id=WORKSPACE_UID,
            lease_id="99999999-9999-4999-8999-999999999999",
            now=NOW,
        )
    assert owner.value.code == "lease_owner_mismatch"
    with pytest.raises(SupervisedError) as release:
        store.release("99999999-9999-4999-8999-999999999999")
    assert release.value.code == "lease_owner_mismatch"

    expired_at = NOW + timedelta(minutes=6)
    with pytest.raises(SupervisedError) as approval:
        store.acquire(
            project_uid=PROJECT_UID,
            workspace_instance_id=WORKSPACE_UID,
            lease_id="99999999-9999-4999-8999-999999999999",
            now=expired_at,
            takeover_approved=False,
        )
    assert approval.value.code == "takeover_approval_required"
    replacement, written, live_before = store.acquire(
        project_uid=PROJECT_UID,
        workspace_instance_id=WORKSPACE_UID,
        lease_id="99999999-9999-4999-8999-999999999999",
        now=expired_at,
        takeover_approved=True,
    )
    assert written is True
    assert live_before is False
    assert replacement.lease_id != record.lease_id
    store.release(replacement.lease_id)
    store.release(replacement.lease_id)
    with pytest.raises(SupervisedError) as missing:
        store.assert_owner(
            project_uid=PROJECT_UID,
            workspace_instance_id=WORKSPACE_UID,
            lease_id=replacement.lease_id,
            now=expired_at,
        )
    assert missing.value.code == "lease_missing_or_expired"


def test_lease_parser_rejects_invalid_local_state(tmp_path: Path) -> None:
    store = LeaseStore(tmp_path)
    store.path.parent.mkdir(parents=True)
    store.path.write_text("not-json", encoding="utf-8")
    with pytest.raises(SupervisedError) as invalid_json:
        store.read()
    assert invalid_json.value.code == "lease_invalid"
    store.path.write_text("[]", encoding="utf-8")
    with pytest.raises(SupervisedError) as wrong_shape:
        store.read()
    assert wrong_shape.value.code == "lease_invalid"
    with pytest.raises(SupervisedError) as version:
        LeaseRecord.from_mapping({"schema_version": "9.0.0"})
    assert version.value.code == "lease_invalid"
    with pytest.raises(SupervisedError) as missing:
        LeaseRecord.from_mapping({"schema_version": "0.1.0"})
    assert missing.value.code == "lease_invalid"
    invalid_timestamp = {
        "schema_version": "0.1.0",
        "project_uid": PROJECT_UID,
        "workspace_instance_id": WORKSPACE_UID,
        "lease_id": LEASE_ID,
        "acquired_at": "not-a-time",
        "heartbeat_at": "2026-08-05T00:00:00Z",
        "expires_at": "2026-08-05T00:05:00Z",
        "nonce": "nonce",
    }
    with pytest.raises(SupervisedError) as invalid_fields:
        LeaseRecord.from_mapping(invalid_timestamp)
    assert invalid_fields.value.code == "lease_invalid"
    noncanonical = copy.deepcopy(invalid_timestamp)
    noncanonical.update(
        {
            "project_uid": "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA",
            "acquired_at": "2026-08-05T00:00:00Z",
        }
    )
    with pytest.raises(SupervisedError) as invalid_uuid:
        LeaseRecord.from_mapping(noncanonical)
    assert invalid_uuid.value.code == "lease_invalid"
    invalid_order = copy.deepcopy(invalid_timestamp)
    invalid_order.update(
        {
            "acquired_at": "2026-08-05T00:00:00Z",
            "heartbeat_at": "2026-08-05T00:01:00Z",
            "expires_at": "2026-08-05T00:01:00Z",
            "nonce": "",
        }
    )
    with pytest.raises(SupervisedError) as order:
        LeaseRecord.from_mapping(invalid_order)
    assert order.value.code == "lease_invalid"
    naive = copy.deepcopy(invalid_timestamp)
    naive["acquired_at"] = "2026-08-05T00:00:00"
    with pytest.raises(SupervisedError) as timezone_error:
        LeaseRecord.from_mapping(naive)
    assert timezone_error.value.code == "lease_invalid"


def test_wal_persists_pending_before_journal_and_validates_identity(tmp_path: Path) -> None:
    with pytest.raises(SupervisedError) as invalid_uuid:
        WalStore(tmp_path, "not-a-uuid")
    assert invalid_uuid.value.code == "transaction_id_invalid"
    with pytest.raises(SupervisedError) as noncanonical_uuid:
        WalStore(tmp_path, "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA")
    assert noncanonical_uuid.value.code == "transaction_id_invalid"

    wal = WalStore(tmp_path, TX_ID)
    with pytest.raises(SupervisedError) as absent:
        wal.read()
    assert absent.value.code == "transaction_not_found"
    wal.prepare_pending(b"monitor", b"ledger\n")
    assert wal.read_pending() == (b"monitor", b"ledger\n")
    journal = wal.create(minimal_journal(wal))
    assert wal.exists()
    assert wal.read() == journal
    assert wal.write(journal) == journal
    with pytest.raises(SupervisedError) as prepare_again:
        wal.prepare_pending(b"monitor", b"ledger\n")
    assert prepare_again.value.code == "transaction_already_exists"
    with pytest.raises(SupervisedError) as create_again:
        wal.create(journal)
    assert create_again.value.code == "transaction_already_exists"

    other = copy.deepcopy(journal)
    other["transaction_id"] = "33333333-3333-4333-8333-333333333333"
    with pytest.raises(SupervisedError) as mismatch:
        wal.write(other)
    assert mismatch.value.code == "transaction_journal_mismatch"


def test_wal_rejects_invalid_journal_and_missing_pending(tmp_path: Path) -> None:
    wal = WalStore(tmp_path, TX_ID)
    wal.directory.mkdir(parents=True)
    wal.journal_path.write_text("not-json", encoding="utf-8")
    with pytest.raises(SupervisedError) as invalid_json:
        wal.read()
    assert invalid_json.value.code == "transaction_journal_invalid"
    wal.journal_path.write_text("[]", encoding="utf-8")
    with pytest.raises(SupervisedError) as wrong_shape:
        wal.read()
    assert wrong_shape.value.code == "transaction_journal_invalid"
    wal.journal_path.write_text("{}", encoding="utf-8")
    with pytest.raises(SupervisedError) as invalid_schema:
        wal.read()
    assert invalid_schema.value.code == "transaction_journal_invalid"
    wal.journal_path.unlink()
    with pytest.raises(SupervisedError) as pending:
        wal.read_pending()
    assert pending.value.code == "transaction_pending_missing"


def test_failsafe_round_trip_and_invalid_state(tmp_path: Path) -> None:
    store = FailsafeStore(tmp_path)
    assert store.read() is None
    assert store.is_latched() is False
    value = store.latch(
        code="test_uncertainty",
        message="state is uncertain",
        latched_at="2026-08-05T00:00:00Z",
        transaction_id=TX_ID,
        details={"source": "test"},
    )
    assert store.is_latched() is True
    assert store.read() == value
    assert len(value["latch_hash"]) == 64

    store.path.write_text("not-json", encoding="utf-8")
    with pytest.raises(SupervisedError) as invalid_json:
        store.read()
    assert invalid_json.value.code == "failsafe_invalid"
    store.path.write_text("[]", encoding="utf-8")
    with pytest.raises(SupervisedError) as wrong_shape:
        store.read()
    assert wrong_shape.value.code == "failsafe_invalid"
    tampered = dict(value)
    tampered["message"] = "changed after hashing"
    store.path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(SupervisedError) as integrity:
        store.read()
    assert integrity.value.code == "failsafe_invalid"

    store.latch(
        code="test_uncertainty",
        message="different latch",
        latched_at="2026-08-05T00:00:00Z",
        transaction_id=TX_ID,
    )
    assert store.clear_recovered_initialization(TX_ID) is False
    store.latch(
        code="initialization_incomplete",
        message="retryable initialization",
        latched_at="2026-08-05T00:00:00Z",
        transaction_id=TX_ID,
    )
    assert store.clear_recovered_initialization("33333333-3333-4333-8333-333333333333") is False
    assert store.clear_recovered_initialization(TX_ID) is True
    assert store.read() is None
