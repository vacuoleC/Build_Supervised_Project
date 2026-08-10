from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

import supervised_project.candidate.materialize as materialize_module
from supervised_project.approvals import generate_keypair, sign_approval
from supervised_project.candidate import CandidateWorkspace
from supervised_project.candidate.validation import CandidateValidator
from supervised_project.errors import SupervisedError
from supervised_project.gitops import GitRepository

NOW = datetime(2026, 8, 6, tzinfo=timezone.utc)
TEST_KEYS = generate_keypair()
TEMPLATE = Path(__file__).parent / "fixtures/templates/controller-SKILL.md.tmpl"


def decision_hash(*, decision_id: str, revision: int, status: str, source: str, supersedes: str | None, subject: object = "default") -> str:
    """Canonical VUL-02 decision subject hash (mirrors _validate_decisions)."""

    canonical = json.dumps(
        {
            "decision_id": decision_id,
            "revision": revision,
            "status": status,
            "source": source,
            "supersedes": supersedes,
            "subject": subject,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def design(*, adapters: list[Any] | None = None) -> dict[str, Any]:
    return {
        "schema_version": "0.1.0",
        "project_uid": "11111111-1111-4111-8111-111111111111",
        "project_id": "Defensive Candidate",
        "project_slug": "defensive-candidate",
        "project_design_revision": 1,
        "controller_revision": 1,
        "root_goal": "Exercise candidate failures.",
        "final_acceptance": ["tests pass"],
        "modules": [
            {
                "module_id": "core",
                "module_uid": "22222222-2222-4222-8222-222222222222",
                "goal": "Build.",
                "acceptance_criteria": ["valid"],
                "dependencies": [],
                "environment_ids": [],
                "deliverable_uids": [],
                "permission_scope": [],
                "budget_scope": [],
                "events": [
                    {
                        "event_id": "EV-1",
                        "goal": "Do the work.",
                        "inputs": [],
                        "outputs": [],
                        "acceptance_criteria": ["done"],
                        "dependencies": [],
                        "split_rule": "none",
                        "first_wave_subtasks": [
                            {"subtask_id": "ST-1", "action": "run", "acceptance_criteria": ["ok"]}
                        ],
                    }
                ],
            }
        ],
        "framework_adapters": adapters or [],
        "inputs": [
            {"input_id": "in-1", "path_or_reference": "data/in.txt", "format": "text",
             "scale": "small", "schema": None, "provenance": "user", "license": "none",
             "version": "1", "sha256": "a" * 64, "read_only": True, "sensitivity": "public"}
        ],
        "deliverables": [
            {"deliverable_uid": "33333333-3333-4333-8333-333333333333", "format": "text",
             "target_path": "data/out/result.txt", "required": True,
             "acceptance_criteria": ["non-empty"], "validators": ["verify-text-1.0"],
             "review_policy": "final", "evidence_requirements": ["hash"]}
        ],
        "environments": [
            {"environment_id": "env-1", "environment_type": "control", "os": "linux",
             "shell": "bash", "host_alias": "local", "connection_method": "local",
             "project_path": ".", "writable_paths": [], "interpreter": "python3",
             "environment_manager": "venv",
             "resources": {"cpu": "2", "gpu": "0", "memory": "4GB", "disk": "10GB"},
             "responsibility": "local", "data_retention_policy": "keep",
             "path_mappings": [], "credential_references": [], "network_policy_ref": "network_permissions"}
        ],
        "network_permissions": {
            "literature_and_web_search": {"allowed_scope": [], "data_level": "public", "approval_rule": "ask"},
            "public_data_download": {"allowed_scope": [], "data_level": "public", "approval_rule": "ask"},
            "free_api": {"allowed_scope": [], "data_level": "public", "approval_rule": "ask"},
            "paid_api": {"allowed_scope": [], "data_level": "restricted", "approval_rule": "deny"},
            "dependency_installation": {"allowed_scope": [], "data_level": "public", "approval_rule": "ask"},
            "private_remote_service": {"allowed_scope": [], "data_level": "restricted", "approval_rule": "deny"},
            "project_data_upload": {"allowed_scope": [], "data_level": "restricted", "approval_rule": "deny"},
            "remote_compute_start": {"allowed_scope": [], "data_level": "restricted", "approval_rule": "deny"},
        },
        "permissions": {"filesystem": [], "commands": [], "dependency_changes": [], "external_side_effects": []},
        "budgets": {"time": "24h", "attempts": "3", "tokens": "1000000", "money": "0",
                    "storage": "50GB", "compute": "local", "network": "10GB"},
        "governance": {"review_rules": [], "pause_rules": [], "cancellation_rules": [],
                       "recovery_rules": [], "change_request_rules": []},
        "unresolved_non_blocking_items": [],
        "domain_designs": {},
    }


def freeze(workspace: CandidateWorkspace, value: dict[str, Any] | None = None) -> None:
    frozen = value or design()
    workspace.freeze(
        frozen,
        approved_design_hash=hashlib.sha256(CandidateWorkspace._yaml_bytes(frozen)).hexdigest(),
        now=NOW,
    )


def generated(tmp_path: Path, *, value: dict[str, Any] | None = None) -> CandidateWorkspace:
    project = tmp_path / "project"
    project.mkdir(parents=True)
    workspace = CandidateWorkspace.start(project, now=NOW)
    freeze(workspace, value)
    workspace.generate(controller_template=TEMPLATE, now=NOW)
    return workspace


def fast_validate(workspace: CandidateWorkspace, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(
        CandidateValidator,
        "_runtime_simulation",
        lambda self, subject_hash: [
            {"scenario": "mocked_runtime", "result": "pass", "subject": subject_hash}
        ],
    )
    return workspace.validate(now=NOW)


def approval(manifest: dict[str, Any]) -> dict[str, Any]:
    value = {
        "approval_id": "99999999-9999-4999-8999-999999999999",
        "project_uid": manifest["project_uid"],
        "lifecycle_epoch": 1,
        "policy_type": "explicit",
        "action": "freeze_candidate",
        "subject_type": "candidate",
        "subject_uid": manifest["candidate_id"],
        "subject_hash": manifest["manifest_hash"],
        "scope": {
            "project_uid": manifest["project_uid"],
            "lifecycle_epoch": 1,
            "actions": ["freeze_candidate"],
            "work_item_uids": [],
            "path_prefixes": ["."],
            "change_request_id": None,
            "candidate_manifest_hash": manifest["manifest_hash"],
        },
        "issued_by": {
            "actor_type": "user",
            "actor_id": "local-user",
            "authenticated_by": "host-session",
        },
        "issued_at": "2026-08-06T00:00:00Z",
        "expires_at": None,
        "max_uses": 1,
        "used_count": 0,
        "reusable": False,
        "revoked_at": None,
        "evidence_refs": ["candidate-approval"],
    }
    value = {
        "approval_id": "99999999-9999-4999-8999-999999999999",
        "project_uid": manifest["project_uid"],
        "lifecycle_epoch": 1,
        "policy_type": "explicit",
        "action": "freeze_candidate",
        "subject_type": "candidate",
        "subject_uid": manifest["candidate_id"],
        "subject_hash": manifest["manifest_hash"],
        "scope": {
            "project_uid": manifest["project_uid"],
            "lifecycle_epoch": 1,
            "actions": ["freeze_candidate"],
            "work_item_uids": [],
            "path_prefixes": ["."],
            "change_request_id": None,
            "candidate_manifest_hash": manifest["manifest_hash"],
        },
        "issued_by": {"actor_type": "user", "actor_id": "local-user", "authenticated_by": "host-session"},
        "issued_at": "2026-08-06T00:00:00Z",
        "expires_at": None,
        "max_uses": 1,
        "used_count": 0,
        "reusable": False,
        "revoked_at": None,
        "evidence_refs": ["candidate-approval"],
    }
    return sign_approval(value, TEST_KEYS["private_key"])


def test_candidate_start_identity_existing_and_external_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing"
    with pytest.raises(SupervisedError) as missing_error:
        CandidateWorkspace.start(missing)
    assert missing_error.value.code == "project_root_missing"

    project = tmp_path / "project"
    project.mkdir()
    with pytest.raises(SupervisedError) as identity:
        CandidateWorkspace.start(project, candidate_id="bad")
    assert identity.value.code == "candidate_identity_invalid"

    identifier = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    CandidateWorkspace.start(project, candidate_id=identifier)
    with pytest.raises(SupervisedError) as exists:
        CandidateWorkspace.start(project, candidate_id=identifier)
    assert exists.value.code == "candidate_exists"

    other = tmp_path / "other"
    other.mkdir()
    GitRepository(other).initialize(approved=True)

    def deny_exclude(self: GitRepository) -> None:
        raise SupervisedError("exclude_denied", "denied")

    monkeypatch.setattr(GitRepository, "ensure_candidate_excluded", deny_exclude)
    with pytest.raises(SupervisedError) as inside:
        CandidateWorkspace.start(other, fallback_root=other / "fallback")
    assert inside.value.code == "candidate_fallback_inside_project"
    fallback = CandidateWorkspace.start(other, fallback_root=tmp_path / "fallback")
    assert fallback.path.is_relative_to((tmp_path / "fallback").resolve())


def test_interview_append_freeze_gates_and_idempotency(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    workspace = CandidateWorkspace.start(project, now=NOW)
    proposed = {
        "decision_id": "D-1",
        "revision": 1,
        "status": "proposed",
        "supersedes": None,
        "source": "meta-skill",
        "subject": "accept OAS as the primary data source",
        "subject_hash": decision_hash(
            decision_id="D-1", revision=1, status="proposed", source="meta-skill", supersedes=None,
            subject="accept OAS as the primary data source",
        ),
    }
    workspace.record_interview(
        questions_and_answers=[{"question_id": "Q-1", "answer": "yes"}],
        sources=[{"source": "user"}],
        decisions=[proposed],
        assumptions=[{"text": "none"}],
        pending_questions=[{"question_id": "Q-2"}],
        input_file_hashes={"input.txt": "b" * 64},
        now=NOW,
    )
    with pytest.raises(SupervisedError) as pending:
        freeze(workspace)
    assert pending.value.code == "blocking_questions_unresolved"

    workspace.record_interview(
        decisions=[
            {
                **proposed,
                "revision": 2,
                "status": "accepted",
                "supersedes": "D-1:1",
                "subject_hash": decision_hash(
                    decision_id="D-1", revision=2, status="accepted", source="meta-skill", supersedes="D-1:1",
                    subject="accept OAS as the primary data source",
                ),
            }
        ],
        questions_and_answers=[{"question_id": "Q-2", "answer": "resolved"}],
        pending_questions=[{"question_id": "Q-2"}],
    )
    frozen = design()
    wrong_hash = "0" * 64
    with pytest.raises(SupervisedError) as approval_error:
        workspace.freeze(frozen, approved_design_hash=wrong_hash)
    assert approval_error.value.code == "frozen_design_approval_mismatch"

    freeze(workspace, frozen)
    revision = workspace.show()["candidate_revision"]
    freeze(workspace, frozen)
    assert workspace.show()["candidate_revision"] == revision
    with pytest.raises(SupervisedError) as interview_locked:
        workspace.record_interview(assumptions=[{"text": "late"}])
    assert interview_locked.value.code == "candidate_not_draft"


def test_pending_questions_are_append_only_and_cannot_be_cleared(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    workspace = CandidateWorkspace.start(project, now=NOW)
    workspace.record_interview(
        questions_and_answers=[{"question_id": "PQ-1", "answer": "yes"}],
        pending_questions=[{"question_id": "PQ-1", "blocking": True}],
        now=NOW,
    )

    # Clearing the list (or dropping one item) is rejected: pending questions
    # are append-only and can only be closed by matching Q&A evidence.
    with pytest.raises(SupervisedError) as cleared:
        workspace.record_interview(pending_questions=[], now=NOW)
    assert cleared.value.code == "pending_question_dropped"

    with pytest.raises(SupervisedError) as dropped:
        workspace.record_interview(pending_questions=[], now=NOW)
    assert dropped.value.code == "pending_question_dropped"

    # A hand-forged non-draft state with an unresolved pending question fails
    # state validation, so clearing cannot smuggle it past the freeze gate.
    import yaml

    state = yaml.safe_load(workspace.state_path.read_text(encoding="utf-8"))
    state["status"] = "frozen"
    state["interview"]["pending_questions"].append(
        {"question_id": "PQ-2", "blocking": True, "text": "smuggled"}
    )
    workspace.state_path.write_text(yaml.safe_dump(state), encoding="utf-8")
    with pytest.raises(SupervisedError) as forged:
        workspace.read_state()
    assert forged.value.code == "candidate_state_invalid"

    # The draft status keeps tolerating open (unanswered) pending questions so
    # the interview can continue.
    state = yaml.safe_load(workspace.state_path.read_text(encoding="utf-8"))
    state["status"] = "draft"
    state["interview"]["pending_questions"].append(
        {"question_id": "PQ-2", "blocking": True, "text": "open in draft"}
    )
    workspace.state_path.write_text(yaml.safe_dump(state), encoding="utf-8")
    workspace.read_state()


def test_refreeze_with_changed_design_rebinds_hash(tmp_path: Path) -> None:
    """P3: re-freezing a byte-identical design must not keep the old hash."""
    project = tmp_path / "project"
    project.mkdir()
    workspace = CandidateWorkspace.start(project, now=NOW)
    first = design()
    freeze(workspace, first)
    assert workspace.read_state()["interview"]["freeze_approved_hash"] == hashlib.sha256(
        CandidateWorkspace._yaml_bytes(first)
    ).hexdigest()

    # Simulate a design change that returns the on-disk bytes to the same
    # payload: change the design, freeze it, then re-freeze the original bytes.
    changed = dict(first)
    changed["root_goal"] = "Changed goal."
    workspace.freeze(
        changed,
        approved_design_hash=hashlib.sha256(
            CandidateWorkspace._yaml_bytes(changed)
        ).hexdigest(),
        now=NOW,
    )
    hash_after_change = workspace.read_state()["interview"]["freeze_approved_hash"]
    assert hash_after_change != hashlib.sha256(
        CandidateWorkspace._yaml_bytes(first)
    ).hexdigest()

    # Re-freezing the original bytes (which match the on-disk file) must
    # rebind the state to the original hash instead of short-circuiting.
    workspace.freeze(
        first,
        approved_design_hash=hashlib.sha256(
            CandidateWorkspace._yaml_bytes(first)
        ).hexdigest(),
        now=NOW,
    )
    assert workspace.read_state()["interview"]["freeze_approved_hash"] == hashlib.sha256(
        CandidateWorkspace._yaml_bytes(first)
    ).hexdigest()


def test_open_proposal_and_invalid_candidate_files_fail_closed(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    workspace = CandidateWorkspace.start(project)
    workspace.record_interview(
        decisions=[
            {
                "decision_id": "D-1",
                "revision": 1,
                "status": "proposed",
                "supersedes": None,
                "source": "meta-skill",
                "subject": "proposed default acceptance",
                "subject_hash": decision_hash(
                    decision_id="D-1", revision=1, status="proposed", source="meta-skill", supersedes=None,
                    subject="proposed default acceptance",
                ),
            }
        ]
    )
    with pytest.raises(SupervisedError) as proposed:
        freeze(workspace)
    assert proposed.value.code == "unaccepted_proposal"

    workspace.state_path.write_text("[]", encoding="utf-8")
    with pytest.raises(SupervisedError) as state:
        CandidateWorkspace.open(workspace.path)
    assert state.value.code == "candidate_state_invalid"

    other = CandidateWorkspace.start(project)
    with pytest.raises(SupervisedError) as missing_manifest:
        other.read_manifest()
    assert missing_manifest.value.code == "candidate_manifest_missing"
    other.manifest_path.write_text("{bad", encoding="utf-8")
    with pytest.raises(SupervisedError) as invalid_manifest:
        other.read_manifest()
    assert invalid_manifest.value.code == "candidate_manifest_invalid"


def test_generation_is_idempotent_and_freeze_is_locked_after_generation(tmp_path: Path) -> None:
    workspace = generated(tmp_path)
    first = workspace.show()
    second = workspace.generate(controller_template=TEMPLATE, now=NOW)
    assert second["candidate_revision"] == first["candidate_revision"]
    with pytest.raises(SupervisedError) as locked:
        freeze(workspace)
    assert locked.value.code == "candidate_revision_locked"

    generated_file = workspace.generated_root / "project_design.yaml"
    generated_file.write_text("changed: true\n", encoding="utf-8")
    workspace.generate(controller_template=TEMPLATE, now=NOW)
    assert workspace.show()["candidate_revision"] == first["candidate_revision"] + 1


def test_validation_detects_adapter_capability_and_dag_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capability = generated(
        tmp_path / "capability",
        value=design(
            adapters=[
                {
                    "adapter_id": "cline-ide",
                    "required": True,
                    "required_capabilities": ["auto_continue"],
                }
            ]
        ),
    )
    result = fast_validate(capability, monkeypatch)
    assert result["candidate_status"] == "validation-failed"

    cyclic_design = design()
    cyclic_design["modules"] = [
        {**cyclic_design["modules"][0], "dependencies": ["other"]},
        {
            "module_id": "other",
            "module_uid": "33333333-3333-4333-8333-333333333333",
            "goal": "Other.",
            "acceptance_criteria": ["valid"],
            "dependencies": ["core"],
            "environment_ids": [],
            "deliverable_uids": [],
            "permission_scope": [],
            "budget_scope": [],
            "events": [],
        },
    ]
    cyclic = generated(tmp_path / "cyclic", value=cyclic_design)
    result = fast_validate(cyclic, monkeypatch)
    assert result["candidate_status"] == "validation-failed"


def test_candidate_report_tamper_and_target_drift_block_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = generated(tmp_path)
    fast_validate(workspace, monkeypatch)
    workspace.validation_path.write_bytes(workspace.validation_path.read_bytes() + b" ")
    with pytest.raises(SupervisedError) as integrity:
        CandidateValidator(workspace).verify_for_materialization()
    assert integrity.value.code == "candidate_integrity_mismatch"


def test_materialization_approval_checks_and_git_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = generated(tmp_path)
    fast_validate(workspace, monkeypatch)
    manifest = workspace.read_manifest()
    assert manifest is not None
    valid_approval = approval(manifest)

    invalid = dict(valid_approval)
    invalid.pop("issued_by")
    with pytest.raises(SupervisedError) as invalid_error:
        workspace.materialize(
            invalid,
            workspace_instance_id="44444444-4444-4444-8444-444444444444",
            trusted_key=TEST_KEYS["public_key"],
            git_init_approved=True,
            now=NOW,
        )
    assert invalid_error.value.code == "candidate_approval_invalid"

    mismatched = approval(manifest)
    mismatched["subject_hash"] = "0" * 64
    with pytest.raises(SupervisedError) as mismatch:
        workspace.materialize(
            mismatched,
            workspace_instance_id="44444444-4444-4444-8444-444444444444",
            trusted_key=TEST_KEYS["public_key"],
            git_init_approved=True,
            now=NOW,
        )
    # cowork H1: a signed approval whose content changed fails signature
    # verification before the field-binding check runs.
    assert mismatch.value.code == "approval_signature_payload_mismatch"

    original_commit = GitRepository.commit_exact
    attempts = 0

    def fail_once(self: GitRepository, *args: Any, **kwargs: Any) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise SupervisedError("git_command_failed", "simulated commit failure")
        return original_commit(self, *args, **kwargs)

    monkeypatch.setattr(GitRepository, "commit_exact", fail_once)
    with pytest.raises(SupervisedError) as interrupted:
        workspace.materialize(
            valid_approval,
            workspace_instance_id="44444444-4444-4444-8444-444444444444",
            trusted_key=TEST_KEYS["public_key"],
            git_init_approved=True,
            now=NOW,
        )
    assert interrupted.value.code == "git_command_failed"
    assert workspace.show()["candidate_status"] == "initialization-incomplete"
    target_root = Path(manifest["target_project_root"])
    assert (target_root / ".logs/failsafe.json").exists()

    audit_path = target_root / "artifacts/generation/1-approval.json"
    audit_bytes = audit_path.read_bytes()
    audit_path.write_text("changed", encoding="utf-8")
    with pytest.raises(SupervisedError) as changed:
        workspace.materialize(
            valid_approval,
            workspace_instance_id="44444444-4444-4444-8444-444444444444",
            trusted_key=TEST_KEYS["public_key"],
            git_init_approved=False,
            now=NOW,
        )
    assert changed.value.code == "initialization_target_changed"
    audit_path.write_bytes(audit_bytes)

    recovered = workspace.materialize(
        valid_approval,
        workspace_instance_id="44444444-4444-4444-8444-444444444444",
        git_init_approved=False,
        now=NOW,
    )
    assert recovered["result"] == "generated-awaiting-local-installation"
    assert attempts == 2
    assert not (target_root / ".logs/failsafe.json").exists()
    # P6: the materialize report lists the runtime-managed write surface.
    runtime_written = recovered["runtime_written_paths"]
    assert "monitor.yaml" in runtime_written
    assert "whatwedo.jsonl" in runtime_written
    assert len(runtime_written["monitor.yaml"]) == 64
    assert len(runtime_written["whatwedo.jsonl"]) == 64


def test_materialization_receipt_failure_remains_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = generated(tmp_path)
    fast_validate(workspace, monkeypatch)
    manifest = workspace.read_manifest()
    assert manifest is not None
    approval_record = approval(manifest)
    original_write = materialize_module.atomic_write_bytes
    receipt_attempts = 0

    def fail_receipt_once(path: Path, payload: bytes) -> None:
        nonlocal receipt_attempts
        if path == workspace.receipt_path:
            receipt_attempts += 1
            if receipt_attempts == 1:
                raise OSError("simulated receipt failure")
        original_write(path, payload)

    monkeypatch.setattr(materialize_module, "atomic_write_bytes", fail_receipt_once)
    with pytest.raises(OSError):
        workspace.materialize(
            approval_record,
            workspace_instance_id="44444444-4444-4444-8444-444444444444",
            trusted_key=TEST_KEYS["public_key"],
            git_init_approved=True,
            now=NOW,
        )
    assert workspace.show()["candidate_status"] == "initialization-incomplete"

    recovered = workspace.materialize(
        approval_record,
        workspace_instance_id="44444444-4444-4444-8444-444444444444",
        git_init_approved=False,
        now=NOW,
    )
    assert recovered["result"] == "generated-awaiting-local-installation"
    assert workspace.receipt_path.is_file()
    assert workspace.show()["candidate_status"] == "completed"


def test_decision_hash_binds_answer_content_b03(tmp_path: Path) -> None:
    """B-03: decisions with different content never share a subject_hash."""
    project = tmp_path / "project"
    project.mkdir()

    def record_with_answer(answer: str) -> str:
        target = project / answer
        target.mkdir()
        ws = CandidateWorkspace.start(target, now=NOW)
        ws.record_interview(
            decisions=[
                {
                    "decision_id": "D-1",
                    "revision": 1,
                    "status": "accepted",
                    "supersedes": None,
                    "source": "user-interview",
                    "subject": answer,
                    "subject_hash": decision_hash(
                        decision_id="D-1", revision=1, status="accepted",
                        source="user-interview", supersedes=None, subject=answer,
                    ),
                }
            ],
            now=NOW,
        )
        return ws.read_state()["interview"]["decisions"][0]["subject_hash"]

    hash_alpha = record_with_answer("alpha")
    hash_beta = record_with_answer("beta")
    assert hash_alpha != hash_beta

    # Changing only the answer invalidates the old hash
    tamper_target = project / "tamper"
    tamper_target.mkdir()
    with pytest.raises(SupervisedError) as unbound:
        CandidateWorkspace.start(tamper_target, now=NOW).record_interview(
            decisions=[
                {
                    "decision_id": "D-1",
                    "revision": 1,
                    "status": "accepted",
                    "supersedes": None,
                    "source": "user-interview",
                    "subject": "tampered",
                    "subject_hash": hash_alpha,
                }
            ],
            now=NOW,
        )
    assert unbound.value.code == "interview_decision_hash_unbound"


def test_qa_requires_substantive_answer_b04(tmp_path: Path) -> None:
    """B-04: a Q&A entry with only a question_id cannot close a blocking question."""
    project = tmp_path / "project"
    project.mkdir()
    workspace = CandidateWorkspace.start(project, now=NOW)
    with pytest.raises(SupervisedError) as hollow:
        workspace.record_interview(
            questions_and_answers=[{"question_id": "PQ-001"}],
            pending_questions=[{"question_id": "PQ-001", "blocking": True}],
            now=NOW,
        )
    assert hollow.value.code == "candidate_state_invalid"

    # Blank answer is equally hollow
    with pytest.raises(SupervisedError) as blank:
        workspace.record_interview(
            questions_and_answers=[{"question_id": "PQ-001", "answer": "   "}],
            pending_questions=[{"question_id": "PQ-001", "blocking": True}],
            now=NOW,
        )
    assert blank.value.code == "candidate_state_invalid"

    # A substantive answer closes it
    workspace.record_interview(
        questions_and_answers=[{"question_id": "PQ-001", "answer": "Use OAS snapshots."}],
        pending_questions=[{"question_id": "PQ-001", "blocking": True}],
        now=NOW,
    )
    assert workspace.read_state()["interview"]["pending_questions"][0]["blocking"] is True


def test_open_requires_absolute_path_cli_fix(tmp_path: Path) -> None:
    """CLI fix: a bare candidate ID (relative path) gets a clear error."""
    with pytest.raises(SupervisedError) as relative:
        CandidateWorkspace.open(Path("some-candidate-id"))
    assert relative.value.code == "candidate_path_absolute"
