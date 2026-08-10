from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from supervised_project.guards import ApprovalSubject, GuardContext, RuntimeObservation
from supervised_project.transactions import InitializationRequest, TransactionManager

PROJECT_UID = "11111111-1111-4111-8111-111111111111"
WORKSPACE_UID = "44444444-4444-4444-8444-444444444444"
SUBJECT_HASH = "a" * 64
MANIFEST_HASH = "b" * 64


class TickingClock:
    def __init__(self) -> None:
        self.value = datetime(2026, 8, 5, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        current = self.value
        self.value += timedelta(seconds=1)
        return current


@pytest.fixture
def clock() -> TickingClock:
    return TickingClock()


def approval_record(
    *,
    approval_id: str,
    action: str,
    policy_type: str,
    subject: ApprovalSubject,
    used_count: int = 0,
    max_uses: int = 1,
) -> dict[str, Any]:
    return {
        "approval_id": approval_id,
        "project_uid": PROJECT_UID,
        "lifecycle_epoch": 1,
        "policy_type": policy_type,
        "action": action,
        "subject_type": subject.type,
        "subject_uid": subject.uid,
        "subject_hash": subject.sha256,
        "scope": {
            "project_uid": PROJECT_UID,
            "lifecycle_epoch": 1,
            "actions": [action],
            "work_item_uids": [],
            "path_prefixes": [],
            "change_request_id": None,
            "candidate_manifest_hash": None,
        },
        "issued_by": {
            "actor_type": "user",
            "actor_id": "local-user",
            "authenticated_by": "host-session",
        },
        "issued_at": "2026-08-05T00:00:00Z",
        "expires_at": None,
        "max_uses": max_uses,
        "used_count": used_count,
        "reusable": max_uses > 1,
        "revoked_at": None,
        "evidence_refs": ["evidence/approval.txt"],
    }


def guard_result(
    guard_id: str,
    *,
    subject_hash: str = SUBJECT_HASH,
    kind: str = "validator",
    result: str = "pass",
    evidence_refs: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "guard_id": guard_id,
        "guard_registry_version": "0.1.0",
        "kind": kind,
        "result": result,
        "evaluated_at": "2026-08-05T00:00:00Z",
        "evaluator": {
            "id": "test-validator",
            "implementation": "validator.test",
            "version": "0.1.0",
        },
        "subject_hash": subject_hash,
        "evidence_refs": evidence_refs or ["evidence/validator.json"],
        "details_code": "test_validation_passed",
    }


def initialization_request() -> InitializationRequest:
    subject = ApprovalSubject(
        "candidate",
        "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        SUBJECT_HASH,
    )
    return InitializationRequest(
        project_uid=PROJECT_UID,
        workspace_instance_id=WORKSPACE_UID,
        transaction_id="22222222-2222-4222-8222-222222222222",
        record_id="33333333-3333-4333-8333-333333333333",
        idempotency_key="initialize:project:revision:1",
        project_design_revision=1,
        controller_revision=1,
        expected_controller_manifest_hash=MANIFEST_HASH,
        subject=subject,
        approval_record=approval_record(
            approval_id="99999999-9999-4999-8999-999999999999",
            action="freeze_candidate",
            policy_type="explicit",
            subject=subject,
        ),
        evidence={
            "candidate_manifest": "evidence/candidate-manifest.json",
            "validation_report": "evidence/candidate-validation.json",
            "approval_record": "evidence/candidate-approval.json",
        },
        guard_context=GuardContext(
            subject_hash=SUBJECT_HASH,
            runtime_observations={
                "G-CANDIDATE-FROZEN": RuntimeObservation(
                    True,
                    "candidate_frozen",
                    ("evidence/candidate-manifest.json",),
                )
            },
            validator_results={"G-CANDIDATE-VALID": guard_result("G-CANDIDATE-VALID")},
            attestations={},
        ),
    )


def initialized_manager(root: Path, clock: TickingClock) -> TransactionManager:
    manager = TransactionManager(root, clock=clock)
    manager.initialize(initialization_request())
    return manager
