from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from supervised_project.errors import SupervisedError
from supervised_project.generator import ProjectGenerator

TEMPLATE = Path(__file__).parent / "fixtures/templates/controller-SKILL.md.tmpl"


def design() -> dict[str, Any]:
    return {
        "schema_version": "0.1.0",
        "project_uid": "11111111-1111-4111-8111-111111111111",
        "project_id": "Defensive Project",
        "project_slug": "defensive-project",
        "project_design_revision": 1,
        "controller_revision": 1,
        "root_goal": "Exercise generator contracts.",
        "final_acceptance": ["tests pass"],
        "modules": [
            {
                "module_id": "core",
                "module_uid": "22222222-2222-4222-8222-222222222222",
                "goal": "Build core.",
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
        "framework_adapters": [],
        "inputs": [
            {
                "input_id": "input-1",
                "path_or_reference": "data/input.txt",
                "format": "text",
                "scale": "small",
                "schema": None,
                "provenance": "user",
                "license": "none",
                "version": "1",
                "sha256": "a" * 64,
                "read_only": True,
                "sensitivity": "public",
            }
        ],
        "deliverables": [
            {
                "deliverable_uid": "33333333-3333-4333-8333-333333333333",
                "format": "text",
                "target_path": "data/out/result.txt",
                "required": True,
                "acceptance_criteria": ["non-empty"],
                "validators": ["verify-text-1.0"],
                "review_policy": "final acceptance",
                "evidence_requirements": ["file-hash"],
            }
        ],
        "environments": [
            {
                "environment_id": "env-1",
                "environment_type": "control",
                "os": "linux",
                "shell": "bash",
                "host_alias": "local",
                "connection_method": "local",
                "project_path": ".",
                "writable_paths": [],
                "interpreter": "python3",
                "environment_manager": "venv",
                "resources": {"cpu": "2", "gpu": "0", "memory": "4GB", "disk": "10GB"},
                "responsibility": "local execution",
                "data_retention_policy": "keep",
                "path_mappings": [],
                "credential_references": [],
                "network_policy_ref": "network_permissions",
            }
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
        "budgets": {
            "time": "24h", "attempts": "3", "tokens": "1000000",
            "money": "0", "storage": "50GB", "compute": "local", "network": "10GB",
        },
        "governance": {
            "review_rules": [], "pause_rules": [], "cancellation_rules": [],
            "recovery_rules": [], "change_request_rules": [],
        },
        "unresolved_non_blocking_items": [],
        "domain_designs": {},
    }


def generate(value: dict[str, Any], template: Path = TEMPLATE) -> None:
    ProjectGenerator().generate(
        value,
        controller_template=template,
        generated_at="2026-08-06T00:00:00Z",
    )


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda value: value.pop("root_goal"), "frozen_design_schema_invalid"),
        (lambda value: value.__setitem__("schema_version", "9.9.9"), "frozen_design_schema_invalid"),
        (lambda value: value.__setitem__("project_uid", "bad"), "frozen_design_schema_invalid"),
        (lambda value: value.__setitem__("project_id", ""), "frozen_design_schema_invalid"),
        (lambda value: value.__setitem__("project_slug", "Bad Slug"), "frozen_design_schema_invalid"),
        (lambda value: value.__setitem__("project_design_revision", 0), "frozen_design_schema_invalid"),
        (lambda value: value.__setitem__("controller_revision", 0), "frozen_design_schema_invalid"),
        (lambda value: value.__setitem__("root_goal", []), "frozen_design_schema_invalid"),
        (lambda value: value.__setitem__("final_acceptance", []), "frozen_design_schema_invalid"),
        (lambda value: value.__setitem__("modules", []), "frozen_design_schema_invalid"),
        (lambda value: value.__setitem__("modules", ["bad"]), "frozen_design_schema_invalid"),
        (
            lambda value: value["modules"][0].pop("goal"),
            "frozen_design_schema_invalid",
        ),
        (
            lambda value: value["modules"][0].__setitem__("module_id", "Bad"),
            "frozen_design_invalid",
        ),
        (
            lambda value: value["modules"].append(copy.deepcopy(value["modules"][0])),
            "frozen_design_invalid",
        ),
        (
            lambda value: value["modules"][0].__setitem__("module_uid", "bad"),
            "frozen_design_schema_invalid",
        ),
        (
            lambda value: value["modules"][0].__setitem__("dependencies", "bad"),
            "frozen_design_schema_invalid",
        ),
        (lambda value: value.__setitem__("framework_adapters", "bad"), "frozen_design_schema_invalid"),
    ],
)
def test_frozen_design_validation_is_fail_closed(mutate: Any, code: str) -> None:
    value = design()
    mutate(value)

    with pytest.raises(SupervisedError) as error:
        generate(value)

    assert error.value.code == code


@pytest.mark.parametrize(
    "declaration",
    [
        7,
        "unknown",
        {"adapter_id": "codex", "required": "yes"},
        {"adapter_id": "codex", "required_capabilities": "all"},
    ],
)
def test_adapter_declarations_are_closed(declaration: Any) -> None:
    value = design()
    value["framework_adapters"] = [declaration]

    with pytest.raises(SupervisedError) as error:
        generate(value)

    assert error.value.code == "frozen_design_schema_invalid"


def test_duplicate_adapter_and_invalid_domain_design_are_rejected() -> None:
    duplicate = design()
    duplicate["framework_adapters"] = ["codex", "codex"]
    with pytest.raises(SupervisedError) as adapter_error:
        generate(duplicate)
    # B-02: bare strings are not schema-valid adapter objects; the schema
    # rejects them before the hand-written uniqueness check runs.
    assert adapter_error.value.code == "frozen_design_schema_invalid"

    domain = design()
    domain["domain_designs"] = {"secret.yaml": {"value": 1}}
    with pytest.raises(SupervisedError) as domain_error:
        generate(domain)
    assert domain_error.value.code == "domain_design_invalid"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("{{unknown}}", "controller_template_unresolved"),
        ("no frontmatter", "controller_skill_invalid"),
        ("---\nname: wrong\ndescription: x\n---\nbody\n", "controller_skill_invalid"),
        (
            "---\nname: defensive-project-controller\ndescription: x\nextra: y\n---\nbody\n",
            "controller_skill_invalid",
        ),
        (
            "---\nname: defensive-project-controller\ndescription: x\n---\nbody\n",
            "controller_skill_boundary_invalid",
        ),
    ],
)
def test_controller_template_validation(tmp_path: Path, text: str, code: str) -> None:
    template = tmp_path / "SKILL.md.tmpl"
    template.write_text(text, encoding="utf-8")

    with pytest.raises(SupervisedError) as error:
        generate(design(), template)

    assert error.value.code == code


def test_missing_template_and_valid_domain_design(tmp_path: Path) -> None:
    with pytest.raises(SupervisedError) as missing:
        generate(design(), tmp_path / "missing")
    assert missing.value.code == "controller_template_missing"

    value = design()
    value["domain_designs"] = {"software_design.yaml": {"schema_version": "0.1.0"}}
    bundle = ProjectGenerator().generate(
        value,
        controller_template=TEMPLATE,
        generated_at="2026-08-06T00:00:00Z",
    )
    assert "software_design.yaml" in bundle.files
    assert bundle.file_hashes()["controller_manifest.json"] == bundle.controller_manifest_hash


def test_minimal_design_rejected_by_formal_schema_b02() -> None:
    """B-02: a design missing governance fields is rejected by the closed schema."""
    minimal = {
        "schema_version": "0.1.0",
        "project_uid": "11111111-1111-4111-8111-111111111111",
        "project_id": "Minimal",
        "project_slug": "minimal",
        "project_design_revision": 1,
        "root_goal": "Incomplete.",
        "final_acceptance": ["x"],
        "modules": [],
        "framework_adapters": [],
    }
    with pytest.raises(SupervisedError) as error:
        generate(minimal)
    assert error.value.code == "frozen_design_schema_invalid"
