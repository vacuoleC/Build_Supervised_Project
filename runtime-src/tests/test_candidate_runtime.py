from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from supervised_project.approvals import generate_keypair, sign_approval
from supervised_project.candidate import CandidateWorkspace
from supervised_project.ledger import LedgerStore
from supervised_project.resources.validation import validate_instance

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 8, 6, tzinfo=timezone.utc)
TEST_KEYS = generate_keypair()


def frozen_design() -> dict[str, Any]:
    return {
        "schema_version": "0.1.0",
        "project_uid": "11111111-1111-4111-8111-111111111111",
        "project_id": "Example Project",
        "project_slug": "example-project",
        "project_design_revision": 1,
        "controller_revision": 1,
        "root_goal": "Produce one verified output.",
        "final_acceptance": ["The output passes its deterministic validator."],
        "modules": [
            {
                "module_id": "delivery",
                "module_uid": "22222222-2222-4222-8222-222222222222",
                "goal": "Produce and verify the output.",
                "acceptance_criteria": ["validator passes"],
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
        "framework_adapters": [],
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


def approval(manifest: dict[str, Any]) -> dict[str, Any]:
    manifest_hash = manifest["manifest_hash"]
    value = {
        "approval_id": "99999999-9999-4999-8999-999999999999",
        "project_uid": manifest["project_uid"],
        "lifecycle_epoch": 1,
        "policy_type": "explicit",
        "action": "freeze_candidate",
        "subject_type": "candidate",
        "subject_uid": manifest["candidate_id"],
        "subject_hash": manifest_hash,
        "scope": {
            "project_uid": manifest["project_uid"],
            "lifecycle_epoch": 1,
            "actions": ["freeze_candidate"],
            "work_item_uids": [],
            "path_prefixes": ["."],
            "change_request_id": None,
            "candidate_manifest_hash": manifest_hash,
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
    return sign_approval(value, TEST_KEYS["private_key"])


def test_candidate_generation_validation_and_materialization(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    workspace = CandidateWorkspace.start(
        project,
        candidate_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        now=NOW,
    )
    design = frozen_design()
    design_bytes = CandidateWorkspace._yaml_bytes(design)
    workspace.freeze(
        design,
        approved_design_hash=hashlib.sha256(design_bytes).hexdigest(),
        now=NOW,
    )
    generated = workspace.generate(
        controller_template=FIXTURES / "templates/controller-SKILL.md.tmpl",
        now=NOW,
    )
    assert generated["candidate_revision"] == 2
    assert generated["candidate_status"] == "generated"

    validated = workspace.validate(now=NOW)
    assert validated["candidate_revision"] == 3
    assert validated["candidate_status"] == "validated"
    manifest = workspace.read_manifest()
    assert manifest is not None
    validate_instance(manifest, "schemas/candidate-manifest.schema.json")
    report = json.loads(workspace.validation_path.read_text(encoding="utf-8"))
    assert [layer["id"] for layer in report["layers"]] == [
        "json_schema",
        "cross_file_invariants",
        "managed_hashes",
        "runtime_simulation",
        "adapter_simulation",
    ]
    assert all(layer["result"] == "pass" for layer in report["layers"])

    result = workspace.materialize(
        approval(manifest),
        workspace_instance_id="44444444-4444-4444-8444-444444444444",
        trusted_key=TEST_KEYS["public_key"],
        git_init_approved=True,
        now=NOW,
    )
    assert result["result"] == "generated-awaiting-local-installation"
    assert len(result["git_commit"]) == 40
    monitor = yaml.safe_load((project / "monitor.yaml").read_text(encoding="utf-8"))
    assert monitor["state"] == "ready"
    assert monitor["expected_controller_manifest_hash"] == manifest["controller_manifest_hash"]
    assert len(LedgerStore(project).read().records) == 1
    assert (project / "skills/example-project-controller/SKILL.md").is_file()
    assert (project / "artifacts/generation/1.json").is_file()
    assert workspace.receipt_path.is_file()
    assert not workspace.generated_root.exists()
    assert list((project / ".logs/wal").glob("*/transaction.json"))


def test_candidate_conflict_is_validation_failure(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "project_design.yaml").write_text("user: owned\n", encoding="utf-8")
    workspace = CandidateWorkspace.start(project, now=NOW)
    design = frozen_design()
    workspace.freeze(
        design,
        approved_design_hash=hashlib.sha256(CandidateWorkspace._yaml_bytes(design)).hexdigest(),
        now=NOW,
    )
    workspace.generate(
        controller_template=FIXTURES / "templates/controller-SKILL.md.tmpl",
        now=NOW,
    )

    result = workspace.validate(now=NOW)

    assert result["candidate_status"] == "validation-failed"
    report = json.loads(workspace.validation_path.read_text(encoding="utf-8"))
    cross_file = next(layer for layer in report["layers"] if layer["id"] == "cross_file_invariants")
    assert cross_file["result"] == "fail"
    assert cross_file["error_code"] == "candidate_target_conflict"
