from __future__ import annotations

import copy
from pathlib import Path

import pytest
from conftest import MANIFEST_HASH, PROJECT_UID, WORKSPACE_UID

from supervised_project.errors import SupervisedError
from supervised_project.state import (
    Actor,
    MonitorStore,
    StatePolicy,
    build_initial_monitor,
    build_next_monitor,
    derive_effective_state,
)

LEDGER_HEAD = {
    "lifecycle_epoch": 1,
    "sequence": 1,
    "record_id": "33333333-3333-4333-8333-333333333333",
    "record_hash": "a" * 64,
}


def initial_monitor() -> dict[str, object]:
    return build_initial_monitor(
        project_uid=PROJECT_UID,
        project_design_revision=1,
        controller_revision=1,
        transaction_id="22222222-2222-4222-8222-222222222222",
        workspace_instance_id=WORKSPACE_UID,
        expected_controller_manifest_hash=MANIFEST_HASH,
        ledger_head=LEDGER_HEAD,
        occurred_at="2026-08-05T00:00:00Z",
    )


def test_state_policy_resolves_exact_actor_reason_and_rejects_ambiguity() -> None:
    policy = StatePolicy()

    assert policy.resolve("ready", "active", Actor("user", "cli"), "user_activation").id == "TR-002"
    with pytest.raises(SupervisedError) as missing_edge:
        policy.resolve("ready", "complete", Actor("user", "cli"), "final_acceptance")
    assert missing_edge.value.code == "transition_not_allowed"
    with pytest.raises(SupervisedError) as bad_reason:
        policy.resolve("ready", "active", Actor("user", "cli"), "resumed")
    assert bad_reason.value.code == "transition_reason_not_allowed"
    with pytest.raises(SupervisedError) as bad_actor:
        policy.resolve("ready", "active", Actor("agent", "controller"), "user_activation")
    assert bad_actor.value.code == "actor_not_allowed"

    policy.validate_state_reason("active", "executing_local_work")
    policy.validate_state_reason("active", "x-acme-custom-active")
    with pytest.raises(SupervisedError) as bad_state_reason:
        policy.validate_state_reason("active", "awaiting_activation")
    assert bad_state_reason.value.code == "state_reason_not_allowed"

    matching = policy.resolve("ready", "active", Actor("user", "cli"), "user_activation")
    policy.transitions = policy.transitions + (matching,)
    with pytest.raises(SupervisedError) as ambiguous:
        policy.resolve("ready", "active", Actor("user", "cli"), "user_activation")
    assert ambiguous.value.code == "ambiguous_transition_policy"


def test_monitor_store_round_trips_exact_bytes_and_rejects_invalid_files(
    tmp_path: Path,
) -> None:
    store = MonitorStore(tmp_path)
    data = initial_monitor()
    raw = store.serialize(data)
    store.path.write_bytes(raw)

    snapshot = store.read()

    assert snapshot is not None
    assert snapshot.raw == raw
    assert snapshot.data == data
    assert b"\r\n" not in raw
    assert store.read(required=False) is not None

    store.path.write_text("- not\n- a\n- mapping\n", encoding="utf-8")
    with pytest.raises(SupervisedError) as wrong_type:
        store.read()
    assert wrong_type.value.code == "monitor_invalid"
    store.path.write_text("{}\n", encoding="utf-8")
    with pytest.raises(SupervisedError) as invalid_schema:
        store.read()
    assert invalid_schema.value.code == "monitor_invalid"
    store.path.write_bytes(b"\xff")
    with pytest.raises(SupervisedError) as invalid_encoding:
        store.read()
    assert invalid_encoding.value.code == "monitor_invalid"
    store.path.unlink()
    assert store.read(required=False) is None
    with pytest.raises(SupervisedError) as missing:
        store.read()
    assert missing.value.code == "monitor_missing"
    with pytest.raises(SupervisedError) as invalid_value:
        store.serialize({})
    assert invalid_value.value.code == "monitor_invalid"


def test_monitor_updates_block_failed_and_resume_contexts() -> None:
    policy = StatePolicy()
    current = initial_monitor()
    block_rule = policy.resolve("ready", "blocked", Actor("hook", "hook"), "blocker_detected")
    blocker = {
        "blocker_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        "code": "missing_permission",
        "status": "open",
        "required": True,
        "owner": "user",
        "evidence_refs": ["evidence/blocker.json"],
        "resolution_requirements": ["Grant permission"],
    }

    blocked = build_next_monitor(
        current,
        rule=block_rule,
        transition_reason_code="blocker_detected",
        state_reason_code="missing_permission",
        transaction_id="55555555-5555-4555-8555-555555555555",
        lease_id="88888888-8888-4888-8888-888888888888",
        workspace_instance_id=WORKSPACE_UID,
        ledger_head={**LEDGER_HEAD, "sequence": 2, "record_hash": "b" * 64},
        occurred_at="2026-08-05T00:00:01Z",
        blockers=[blocker],
    )
    assert blocked["state"] == "blocked"
    assert blocked["state_context"]["blocked_from"] == "ready"
    assert blocked["state_context"]["resume_target"] == "ready"

    resume_rule = policy.resolve("blocked", "ready", Actor("user", "cli"), "blocker_resolved")
    resumed = build_next_monitor(
        blocked,
        rule=resume_rule,
        transition_reason_code="blocker_resolved",
        state_reason_code="awaiting_activation",
        transaction_id="66666666-6666-4666-8666-666666666666",
        lease_id="88888888-8888-4888-8888-888888888888",
        workspace_instance_id=WORKSPACE_UID,
        ledger_head={**LEDGER_HEAD, "sequence": 3, "record_hash": "c" * 64},
        occurred_at="2026-08-05T00:00:02Z",
        blockers=[],
    )
    assert resumed["state_context"]["blocked_from"] is None
    assert resumed["state_context"]["resume_target"] is None
    assert resumed["blockers"] == []

    active = copy.deepcopy(current)
    active["state"] = "active"
    active["state_reason_code"] = "executing_local_work"
    failure_rule = policy.resolve(
        "active", "failed", Actor("agent", "controller"), "failure_declared"
    )
    failed = build_next_monitor(
        active,
        rule=failure_rule,
        transition_reason_code="failure_declared",
        state_reason_code="no_safe_alternative",
        transaction_id="77777777-7777-4777-8777-777777777777",
        lease_id="88888888-8888-4888-8888-888888888888",
        workspace_instance_id=WORKSPACE_UID,
        ledger_head={**LEDGER_HEAD, "sequence": 2, "record_hash": "d" * 64},
        occurred_at="2026-08-05T00:00:03Z",
    )
    assert failed["state_context"]["failed_from"] == "active"
    assert failed["state_context"]["recovery_target"] == "paused"

    repair_rule = policy.resolve(
        "failed", "paused", Actor("agent", "controller"), "repair_validated"
    )
    repaired = build_next_monitor(
        failed,
        rule=repair_rule,
        transition_reason_code="repair_validated",
        state_reason_code="user_pause",
        transaction_id="99999999-9999-4999-8999-999999999999",
        lease_id="88888888-8888-4888-8888-888888888888",
        workspace_instance_id=WORKSPACE_UID,
        ledger_head={**LEDGER_HEAD, "sequence": 3, "record_hash": "e" * 64},
        occurred_at="2026-08-05T00:00:04Z",
        blockers=[blocker],
    )
    assert repaired["state_context"]["failed_from"] is None
    assert repaired["state_context"]["recovery_target"] is None
    assert repaired["blockers"] == [blocker]

    active_block_rule = policy.resolve(
        "active", "blocked", Actor("hook", "hook"), "blocker_detected"
    )
    active_blocked = build_next_monitor(
        active,
        rule=active_block_rule,
        transition_reason_code="blocker_detected",
        state_reason_code="missing_information",
        transaction_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        lease_id="88888888-8888-4888-8888-888888888888",
        workspace_instance_id=WORKSPACE_UID,
        ledger_head={**LEDGER_HEAD, "sequence": 2, "record_hash": "f" * 64},
        occurred_at="2026-08-05T00:00:05Z",
        blockers=[blocker],
    )
    assert active_blocked["state_context"]["resume_target"] == "paused"


def test_monitor_update_rejects_source_change_and_empty_blocker() -> None:
    policy = StatePolicy()
    current = initial_monitor()
    active_rule = policy.resolve("ready", "active", Actor("user", "cli"), "user_activation")
    changed = copy.deepcopy(current)
    changed["state"] = "paused"
    with pytest.raises(SupervisedError) as changed_source:
        build_next_monitor(
            changed,
            rule=active_rule,
            transition_reason_code="user_activation",
            state_reason_code="executing_local_work",
            transaction_id="55555555-5555-4555-8555-555555555555",
            lease_id=None,
            workspace_instance_id=WORKSPACE_UID,
            ledger_head=LEDGER_HEAD,
            occurred_at="2026-08-05T00:00:01Z",
        )
    assert changed_source.value.code == "transition_source_changed"

    block_rule = policy.resolve("ready", "blocked", Actor("hook", "hook"), "blocker_detected")
    with pytest.raises(SupervisedError) as no_blocker:
        build_next_monitor(
            current,
            rule=block_rule,
            transition_reason_code="blocker_detected",
            state_reason_code="missing_information",
            transaction_id="55555555-5555-4555-8555-555555555555",
            lease_id=None,
            workspace_instance_id=WORKSPACE_UID,
            ledger_head=LEDGER_HEAD,
            occurred_at="2026-08-05T00:00:01Z",
        )
    assert no_blocker.value.code == "blocker_evidence_required"


@pytest.mark.parametrize(
    ("monitor_state", "latched", "integrity", "expected", "reasons"),
    [
        ("active", False, "ok", "active", ()),
        ("active", True, "ok", "blocked", ("failsafe_latched",)),
        ("ready", False, "mismatch", "blocked", ("integrity_mismatch",)),
        (
            "paused",
            True,
            "indeterminate",
            "blocked",
            ("failsafe_latched", "integrity_indeterminate"),
        ),
    ],
)
def test_effective_state_is_derived_not_persisted(
    monitor_state: str,
    latched: bool,
    integrity: str,
    expected: str,
    reasons: tuple[str, ...],
) -> None:
    actual = derive_effective_state(
        monitor_state,
        failsafe_latched=latched,
        integrity_status=integrity,
    )
    assert actual.state == expected
    assert actual.reasons == reasons
