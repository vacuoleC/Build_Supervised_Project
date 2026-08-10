from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

from supervised_project.adapters import builtin_planners
from supervised_project.candidate import CandidateWorkspace
from supervised_project.installation import InstallationManager
from supervised_project.registry import LocalRegistry

ROOT = Path(__file__).parents[1]
SKILL = ROOT / "skill/build-supervised-project"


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


def frozen_design() -> dict[str, Any]:
    return {
        "schema_version": "0.1.0",
        "project_uid": "11111111-1111-4111-8111-111111111111",
        "project_id": "Meta Skill E2E",
        "project_slug": "meta-skill-e2e",
        "project_design_revision": 1,
        "controller_revision": 1,
        "root_goal": "Create one governed Controller.",
        "final_acceptance": ["The generated candidate passes all validation layers."],
        "modules": [
            {
                "module_id": "delivery",
                "module_uid": "22222222-2222-4222-8222-222222222222",
                "goal": "Deliver the approved result.",
                "acceptance_criteria": ["validated"],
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
        "framework_adapters": [
            {
                "adapter_id": "codex",
                "required": True,
                "required_capabilities": ["project_discovery", "startup_context"],
            }
        ],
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
    digest = manifest["manifest_hash"]
    return {
        "approval_id": "99999999-9999-4999-8999-999999999999",
        "project_uid": manifest["project_uid"],
        "lifecycle_epoch": 1,
        "policy_type": "explicit",
        "action": "freeze_candidate",
        "subject_type": "candidate",
        "subject_uid": manifest["candidate_id"],
        "subject_hash": digest,
        "scope": {
            "project_uid": manifest["project_uid"],
            "lifecycle_epoch": 1,
            "actions": ["freeze_candidate"],
            "work_item_uids": [],
            "path_prefixes": ["."],
            "change_request_id": None,
            "candidate_manifest_hash": digest,
        },
        "issued_by": {
            "actor_type": "user",
            "actor_id": "test-user",
            "authenticated_by": "host-session",
        },
        "issued_at": "2026-08-06T00:00:00Z",
        "expires_at": None,
        "max_uses": 1,
        "used_count": 0,
        "reusable": False,
        "revoked_at": None,
        "evidence_refs": ["evidence/user-directive.txt"],
    }


def run_script(name: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ROOT / "src")
    environment["PYTHONUTF8"] = "1"
    return subprocess.run(
        [sys.executable, str(SKILL / "scripts" / name), *arguments],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        check=False,
        text=True,
        timeout=120,
    )


def git(project: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", *arguments],
        cwd=project,
        capture_output=True,
        check=True,
        text=True,
        timeout=30,
    )


def test_meta_skill_shape_and_thin_wrappers(tmp_path: Path) -> None:
    skill_text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    closing = skill_text.find("\n---\n", 4)
    frontmatter = yaml.safe_load(skill_text[4:closing])
    assert set(frontmatter) == {"name", "description"}
    assert frontmatter["name"] == "build-supervised-project"
    assert "exactly one project-specific Controller Skill" in frontmatter["description"]
    assert "Do not create Module or leaf Skills" in skill_text

    design_template = yaml.safe_load(
        (SKILL / "assets/frozen-design.yaml.tmpl").read_text(encoding="utf-8")
    )
    assert len(design_template["environments"][0]) == 16
    assert len(design_template["deliverables"][0]) == 8
    assert set(design_template["network_permissions"]) == {
        "literature_and_web_search",
        "public_data_download",
        "free_api",
        "paid_api",
        "dependency_installation",
        "private_remote_service",
        "project_data_upload",
        "remote_compute_start",
    }

    scripts = sorted(path.name for path in (SKILL / "scripts").glob("*.py"))
    assert scripts == [
        "_runtime.py",
        "materialize_candidate.py",
        "preflight.py",
        "show_candidate.py",
        "sign_approval.py",
        "start_candidate.py",
        "validate_candidate.py",
    ]
    preflight = run_script("preflight.py")
    assert preflight.returncode == 0, preflight.stderr
    assert json.loads(preflight.stdout)["status"] == "ok"

    project = tmp_path / "start-only"
    project.mkdir()
    started = run_script("start_candidate.py", "--project", str(project))
    assert started.returncode == 0, started.stderr
    candidate = json.loads(started.stdout)
    shown = run_script("show_candidate.py", "--candidate", candidate["candidate_path"])
    assert shown.returncode == 0, shown.stderr
    assert json.loads(shown.stdout)["candidate_status"] == "draft"


def test_preflight_prefers_the_single_bundled_runtime_wheel(tmp_path: Path) -> None:
    packaged_skill = tmp_path / "build-supervised-project"
    scripts = packaged_skill / "scripts"
    runtime = packaged_skill / "assets/runtime"
    scripts.mkdir(parents=True)
    runtime.mkdir(parents=True)
    script = scripts / "preflight.py"
    shutil.copy2(SKILL / "scripts/preflight.py", script)
    wheel = runtime / "supervised_project-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"release-wheel-placeholder")

    environment = os.environ.copy()
    environment["PATH"] = str(tmp_path / "empty-path")
    environment["PYTHONUTF8"] = "1"
    result = subprocess.run(
        [sys.executable, str(script)],
        env=environment,
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )

    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["error_code"] == "runtime_missing"
    assert payload["recovery_commands"] == [
        f'pipx install --force "{wheel.resolve()}"',
        f'uv tool install --force "{wheel.resolve()}"',
    ]


def test_meta_skill_candidate_to_single_controller_and_adapter_install(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    git(project, "init")
    git(project, "config", "user.email", "tests@example.invalid")
    git(project, "config", "user.name", "Tests")
    agents = project / "AGENTS.md"
    agents.write_text("# Existing project instructions\n", encoding="utf-8")
    git(project, "add", "AGENTS.md")
    git(project, "commit", "-m", "initial")

    workspace = CandidateWorkspace.start(
        project,
        candidate_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    )
    workspace.record_interview(
        decisions=[
            {
                "decision_id": "DEC-001",
                "revision": 1,
                "status": "accepted",
                "supersedes": None,
                "source": "user-interview",
                "subject": "use OAS as the primary data source",
                "subject_hash": decision_hash(
                    decision_id="DEC-001",
                    revision=1,
                    status="accepted",
                    source="user-interview",
                    supersedes=None,
                    subject="use OAS as the primary data source",
                ),
            }
        ],
        pending_questions=[],
    )
    design = frozen_design()
    workspace.freeze(design, approved_design_hash=CandidateWorkspace.design_hash(design))

    validated = run_script("validate_candidate.py", "--candidate", str(workspace.path))
    assert validated.returncode == 0, validated.stdout + validated.stderr
    assert json.loads(validated.stdout)["candidate_status"] == "validated"
    manifest = workspace.read_manifest()
    assert manifest is not None
    approval_path = tmp_path / "approval.json"
    approval_path.write_text(json.dumps(approval(manifest)), encoding="utf-8")

    materialized = run_script(
        "materialize_candidate.py",
        "--candidate",
        str(workspace.path),
        "--approval",
        str(approval_path),
        "--workspace-instance-id",
        "44444444-4444-4444-8444-444444444444",
        "--allow-unsigned",
    )
    assert materialized.returncode == 0, materialized.stdout + materialized.stderr
    result = json.loads(materialized.stdout)
    assert result["result"] == "generated-awaiting-local-installation"
    assert agents.read_text(encoding="utf-8") == "# Existing project instructions\n"
    assert [path.relative_to(project).as_posix() for path in project.rglob("SKILL.md")] == [
        "skills/meta-skill-e2e-controller/SKILL.md"
    ]
    assert (project / "modules/delivery/module_design.yaml").is_file()
    assert not (project / "skills/delivery").exists()

    registry = LocalRegistry(tmp_path / "registry.json")
    installation = InstallationManager(
        project,
        registry=registry,
        planners=builtin_planners(version_detector=lambda _contract: "9.9.9"),
    )
    plan = installation.plan(
        workspace_instance_id="44444444-4444-4444-8444-444444444444"
    )
    assert plan.can_apply is True
    installed = installation.apply(
        plan,
        approved_plan_hash=plan.plan_hash,
        approved=True,
    )
    assert installed["activation_state"] == "installed_inactive"
    assert (project / ".codex/hooks.json").is_file()
