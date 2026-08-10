from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any

import pytest
from conftest import PROJECT_UID, SUBJECT_HASH, approval_record, guard_result

from supervised_project.errors import SupervisedError
from supervised_project.guards import (
    ApprovalEvaluator,
    ApprovalSubject,
    GuardContext,
    GuardEngine,
    GuardFailure,
    RuntimeObservation,
)
from supervised_project.guards.approvals import _parse_timestamp as parse_approval_timestamp
from supervised_project.guards.engine import _parse_timestamp as parse_guard_timestamp

NOW = datetime(2026, 8, 5, 1, tzinfo=timezone.utc)
NOW_TEXT = "2026-08-05T01:00:00Z"


def context(
    *,
    runtime: dict[str, RuntimeObservation] | None = None,
    validators: dict[str, dict[str, Any]] | None = None,
    attestations: dict[str, dict[str, Any]] | None = None,
) -> GuardContext:
    return GuardContext(
        subject_hash=SUBJECT_HASH,
        runtime_observations=runtime or {},
        validator_results=validators or {},
        attestations=attestations or {},
    )


def attestation(claim: str = "review_entry_allowed") -> dict[str, Any]:
    return {
        "schema_version": "0.1.0",
        "attestation_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
        "project_uid": PROJECT_UID,
        "lifecycle_epoch": 1,
        "claim": claim,
        "subject_type": "transition",
        "subject_uid": "55555555-5555-4555-8555-555555555555",
        "subject_hash": SUBJECT_HASH,
        "attestor": {
            "role": "controller",
            "id": "test-controller",
            "implementation": "controller.review_entry",
            "version": "0.1.0",
        },
        "evidence_refs": ["evidence/review.json"],
        "validator_refs": [],
        "issued_at": "2026-08-05T00:00:00Z",
        "expires_at": None,
    }


def test_runtime_guard_supports_expected_parameter_and_fails_closed() -> None:
    engine = GuardEngine()
    guard = (
        {
            "id": "G-RESUME-TARGET",
            "kind": "runtime",
            "on_failure": "deny",
            "parameters": {"expected": "ready"},
        },
    )
    passed = engine.evaluate(
        guard,
        context(
            runtime={
                "G-RESUME-TARGET": RuntimeObservation(
                    True,
                    "resume_target_observed",
                    actual="ready",
                )
            }
        ),
        evaluated_at=NOW_TEXT,
    )
    assert passed[0]["result"] == "pass"
    assert passed[0]["evaluated_at"] == NOW_TEXT

    with pytest.raises(GuardFailure) as mismatch:
        engine.evaluate(
            guard,
            context(
                runtime={
                    "G-RESUME-TARGET": RuntimeObservation(
                        True,
                        "resume_target_observed",
                        actual="paused",
                    )
                }
            ),
            evaluated_at=NOW_TEXT,
        )
    assert mismatch.value.result["result"] == "fail"
    assert mismatch.value.effect == "deny"

    with pytest.raises(GuardFailure) as missing:
        engine.evaluate(guard, context(), evaluated_at=NOW_TEXT)
    assert missing.value.result["result"] == "indeterminate"
    assert missing.value.result["details_code"] == "runtime_fact_missing"


def test_guard_registry_rejects_unknown_kind_and_parameters() -> None:
    engine = GuardEngine()
    with pytest.raises(SupervisedError) as unknown:
        engine.evaluate(({"id": "G-NOT-REGISTERED", "kind": "runtime"},), context())
    assert unknown.value.code == "unknown_guard"
    with pytest.raises(SupervisedError) as kind:
        engine.evaluate(({"id": "G-NO-LIVE-LEASE", "kind": "validator"},), context())
    assert kind.value.code == "guard_kind_mismatch"
    with pytest.raises(SupervisedError) as parameters:
        engine.evaluate(
            (
                {
                    "id": "G-NO-LIVE-LEASE",
                    "kind": "runtime",
                    "parameters": {"unregistered": True},
                },
            ),
            context(),
        )
    assert parameters.value.code == "guard_parameters_invalid"


def test_validator_guard_validates_schema_and_all_bindings() -> None:
    engine = GuardEngine()
    guard = ({"id": "G-CANDIDATE-VALID", "kind": "validator", "on_failure": "deny"},)
    valid = guard_result("G-CANDIDATE-VALID")
    assert (
        engine.evaluate(
            guard,
            context(validators={"G-CANDIDATE-VALID": valid}),
            evaluated_at=NOW_TEXT,
        )[0]
        == valid
    )

    with pytest.raises(GuardFailure) as missing:
        engine.evaluate(guard, context(), evaluated_at=NOW_TEXT)
    assert missing.value.result["details_code"] == "validator_result_missing"
    assert missing.value.result["evaluated_at"] == NOW_TEXT

    mutations = [
        ("guard_id", "G-BLOCK-EVIDENCE-VALID", "guard_result_id_mismatch"),
        ("guard_registry_version", "9.9.9", "guard_registry_version_mismatch"),
        ("kind", "runtime", "guard_result_kind_mismatch"),
        ("subject_hash", "b" * 64, "guard_result_subject_mismatch"),
    ]
    for key, value, code in mutations:
        changed = copy.deepcopy(valid)
        changed[key] = value
        with pytest.raises(SupervisedError) as error:
            engine.evaluate(
                guard,
                context(validators={"G-CANDIDATE-VALID": changed}),
                evaluated_at=NOW_TEXT,
            )
        assert error.value.code == code

    malformed = copy.deepcopy(valid)
    malformed.pop("details_code")
    with pytest.raises(SupervisedError) as invalid:
        engine.evaluate(
            guard,
            context(validators={"G-CANDIDATE-VALID": malformed}),
            evaluated_at=NOW_TEXT,
        )
    assert invalid.value.code == "guard_result_invalid"


def test_attestation_guard_checks_claim_subject_time_and_evidence() -> None:
    engine = GuardEngine()
    guard = ({"id": "G-REVIEW-ENTRY-ALLOWED", "kind": "attestation", "on_failure": "deny"},)
    valid = attestation()
    result = engine.evaluate(
        guard,
        context(attestations={"G-REVIEW-ENTRY-ALLOWED": valid}),
        evaluated_at=NOW_TEXT,
    )[0]
    assert result["result"] == "pass"
    assert result["evaluator"]["id"] == "test-controller"

    with pytest.raises(GuardFailure) as missing:
        engine.evaluate(guard, context(), evaluated_at=NOW_TEXT)
    assert missing.value.result["details_code"] == "attestation_missing"

    wrong_subject = copy.deepcopy(valid)
    wrong_subject["subject_hash"] = "b" * 64
    with pytest.raises(SupervisedError) as subject_error:
        engine.evaluate(
            guard,
            context(attestations={"G-REVIEW-ENTRY-ALLOWED": wrong_subject}),
            evaluated_at=NOW_TEXT,
        )
    assert subject_error.value.code == "attestation_subject_mismatch"

    wrong_claim = copy.deepcopy(valid)
    wrong_claim["claim"] = "local_work_remains"
    with pytest.raises(SupervisedError) as claim_error:
        engine.evaluate(
            guard,
            context(attestations={"G-REVIEW-ENTRY-ALLOWED": wrong_claim}),
            evaluated_at=NOW_TEXT,
        )
    assert claim_error.value.code == "attestation_claim_mismatch"

    future = copy.deepcopy(valid)
    future["issued_at"] = "2026-08-05T02:00:00Z"
    with pytest.raises(SupervisedError) as future_error:
        engine.evaluate(
            guard,
            context(attestations={"G-REVIEW-ENTRY-ALLOWED": future}),
            evaluated_at=NOW_TEXT,
        )
    assert future_error.value.code == "attestation_not_yet_valid"

    expired = copy.deepcopy(valid)
    expired["expires_at"] = NOW_TEXT
    with pytest.raises(SupervisedError) as expiry_error:
        engine.evaluate(
            guard,
            context(attestations={"G-REVIEW-ENTRY-ALLOWED": expired}),
            evaluated_at=NOW_TEXT,
        )
    assert expiry_error.value.code == "attestation_expired"

    malformed = copy.deepcopy(valid)
    malformed["evidence_refs"] = []
    with pytest.raises(SupervisedError) as invalid:
        engine.evaluate(
            guard,
            context(attestations={"G-REVIEW-ENTRY-ALLOWED": malformed}),
            evaluated_at=NOW_TEXT,
        )
    assert invalid.value.code == "attestation_invalid"

    bound_context = context(attestations={"G-REVIEW-ENTRY-ALLOWED": valid})
    bound_context = GuardContext(
        subject_hash=bound_context.subject_hash,
        runtime_observations={},
        validator_results={},
        attestations=bound_context.attestations,
        project_uid="22222222-2222-4222-8222-222222222222",
        lifecycle_epoch=1,
        subject_type="transition",
        subject_uid="55555555-5555-4555-8555-555555555555",
    )
    with pytest.raises(SupervisedError) as binding_error:
        engine.evaluate(guard, bound_context, evaluated_at=NOW_TEXT)
    assert binding_error.value.code == "attestation_binding_mismatch"


def test_passing_runtime_guard_enforces_registry_evidence_minimum() -> None:
    engine = GuardEngine()
    guard = ({"id": "G-CONTROLLER-INTEGRITY", "kind": "runtime", "on_failure": "block"},)
    with pytest.raises(SupervisedError) as error:
        engine.evaluate(
            guard,
            context(
                runtime={
                    "G-CONTROLLER-INTEGRITY": RuntimeObservation(
                        True,
                        "controller_integrity_valid",
                    )
                }
            ),
            evaluated_at=NOW_TEXT,
        )
    assert error.value.code == "guard_evidence_missing"


def test_approval_none_and_valid_consumption() -> None:
    evaluator = ApprovalEvaluator()
    subject = ApprovalSubject(
        "transition",
        "55555555-5555-4555-8555-555555555555",
        SUBJECT_HASH,
    )
    assert (
        evaluator.evaluate(
            {"type": "none", "action": None},
            None,
            project_uid=PROJECT_UID,
            lifecycle_epoch=1,
            subject=subject,
            current_uses=0,
            now=NOW,
        )
        is None
    )
    with pytest.raises(SupervisedError) as unexpected:
        evaluator.evaluate(
            {"type": "none", "action": None},
            approval_record(
                approval_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
                action="activate_project",
                policy_type="explicit",
                subject=subject,
            ),
            project_uid=PROJECT_UID,
            lifecycle_epoch=1,
            subject=subject,
            current_uses=0,
            now=NOW,
        )
    assert unexpected.value.code == "unexpected_approval"

    record = approval_record(
        approval_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        action="activate_project",
        policy_type="explicit",
        subject=subject,
    )
    consumption = evaluator.evaluate(
        {"type": "explicit", "action": "activate_project"},
        record,
        project_uid=PROJECT_UID,
        lifecycle_epoch=1,
        subject=subject,
        current_uses=0,
        now=NOW,
    )
    assert consumption == {
        "approval_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        "expected_used_count": 0,
        "next_used_count": 1,
        "applied": False,
    }


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        ({"policy_type": "user-directive"}, "approval_policy_mismatch"),
        ({"action": "resume_project"}, "approval_action_mismatch"),
        ({"project_uid": "22222222-2222-4222-8222-222222222222"}, "approval_project_mismatch"),
        ({"lifecycle_epoch": 2}, "approval_epoch_mismatch"),
        ({"subject_type": "candidate"}, "approval_subject_type_mismatch"),
        ({"subject_uid": "66666666-6666-4666-8666-666666666666"}, "approval_subject_uid_mismatch"),
        ({"subject_hash": "b" * 64}, "approval_subject_hash_mismatch"),
        ({"revoked_at": "2026-08-05T00:00:00Z"}, "approval_revoked"),
        ({"issued_at": "2026-08-05T02:00:00Z"}, "approval_not_yet_valid"),
        ({"expires_at": "2026-08-05T00:30:00Z"}, "approval_expired"),
        ({"used_count": 1}, "approval_use_count_stale"),
    ],
)
def test_approval_binding_failures(mutation: dict[str, Any], code: str) -> None:
    evaluator = ApprovalEvaluator()
    subject = ApprovalSubject(
        "transition",
        "55555555-5555-4555-8555-555555555555",
        SUBJECT_HASH,
    )
    record = approval_record(
        approval_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        action="activate_project",
        policy_type="explicit",
        subject=subject,
    )
    record.update(mutation)
    with pytest.raises(SupervisedError) as error:
        evaluator.evaluate(
            {"type": "explicit", "action": "activate_project"},
            record,
            project_uid=PROJECT_UID,
            lifecycle_epoch=1,
            subject=subject,
            current_uses=0,
            now=NOW,
        )
    assert error.value.code == code


def test_approval_scope_issuer_registration_and_exhaustion_failures() -> None:
    evaluator = ApprovalEvaluator()
    subject = ApprovalSubject(
        "transition",
        "55555555-5555-4555-8555-555555555555",
        SUBJECT_HASH,
    )
    base = approval_record(
        approval_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        action="activate_project",
        policy_type="explicit",
        subject=subject,
    )

    cases: list[tuple[dict[str, Any], dict[str, Any], int, str]] = []
    wrong_scope = copy.deepcopy(base)
    wrong_scope["scope"]["lifecycle_epoch"] = 2
    cases.append(
        (
            wrong_scope,
            {"type": "explicit", "action": "activate_project"},
            0,
            "approval_scope_mismatch",
        )
    )
    wrong_action_scope = copy.deepcopy(base)
    wrong_action_scope["scope"]["actions"] = ["resume_project"]
    cases.append(
        (
            wrong_action_scope,
            {"type": "explicit", "action": "activate_project"},
            0,
            "approval_scope_action_mismatch",
        )
    )
    system_issuer = copy.deepcopy(base)
    system_issuer["issued_by"]["actor_type"] = "system"
    cases.append(
        (
            system_issuer,
            {"type": "explicit", "action": "activate_project"},
            0,
            "approval_issuer_invalid",
        )
    )
    cases.append(
        (base, {"type": "made-up", "action": "activate_project"}, 0, "approval_policy_mismatch")
    )
    exhausted = copy.deepcopy(base)
    exhausted["used_count"] = 1
    cases.append(
        (exhausted, {"type": "explicit", "action": "activate_project"}, 1, "approval_exhausted")
    )

    for record, policy, uses, code in cases:
        with pytest.raises(SupervisedError) as error:
            evaluator.evaluate(
                policy,
                record,
                project_uid=PROJECT_UID,
                lifecycle_epoch=1,
                subject=subject,
                current_uses=uses,
                now=NOW,
            )
        assert error.value.code == code

    malformed = copy.deepcopy(base)
    malformed.pop("scope")
    with pytest.raises(SupervisedError) as invalid:
        evaluator.evaluate(
            {"type": "explicit", "action": "activate_project"},
            malformed,
            project_uid=PROJECT_UID,
            lifecycle_epoch=1,
            subject=subject,
            current_uses=0,
            now=NOW,
        )
    assert invalid.value.code == "approval_record_invalid"

    with pytest.raises(SupervisedError) as required:
        evaluator.evaluate(
            {"type": "explicit", "action": "activate_project"},
            None,
            project_uid=PROJECT_UID,
            lifecycle_epoch=1,
            subject=subject,
            current_uses=0,
            now=NOW,
        )
    assert required.value.code == "approval_required"

    unregistered = copy.deepcopy(base)
    unregistered["action"] = "unregistered_action"
    unregistered["scope"]["actions"] = ["unregistered_action"]
    with pytest.raises(SupervisedError) as action:
        evaluator.evaluate(
            {"type": "explicit", "action": "unregistered_action"},
            unregistered,
            project_uid=PROJECT_UID,
            lifecycle_epoch=1,
            subject=subject,
            current_uses=0,
            now=NOW,
        )
    assert action.value.code == "approval_action_unregistered"

    for parser in (parse_approval_timestamp, parse_guard_timestamp):
        with pytest.raises(SupervisedError) as timezone_error:
            parser("2026-08-05T00:00:00")
        assert timezone_error.value.code == "timestamp_timezone_missing"
