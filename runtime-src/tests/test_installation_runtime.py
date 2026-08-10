from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from supervised_project.installation import InstallationManager, InstallOperation
from supervised_project.registry import LocalRegistry


class FakePlanner:
    adapter_id = "codex"
    adapter_version = "0.1.0"

    def __init__(self, target: Path) -> None:
        self.target = target.resolve()

    def plan(self, project_root: Path, declaration: dict[str, Any]) -> tuple[InstallOperation, ...]:
        del declaration
        source = project_root / "adapters/codex/hook.json"
        return (
            InstallOperation(
                adapter_id=self.adapter_id,
                category="user_framework_config",
                source_path="adapters/codex/hook.json",
                target_path=str(self.target),
                source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            ),
        )

    def detected_framework_version(self) -> str | None:
        return "1.2.3"


def test_install_is_dry_run_first_and_uninstall_preserves_governance(tmp_path: Path) -> None:
    project = tmp_path / "project"
    source = project / "adapters/codex/hook.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"hook": true}\n', encoding="utf-8")
    manifest = {
        "schema_version": "0.1.0",
        "project_uid": "11111111-1111-4111-8111-111111111111",
        "project_slug": "test-project",
        "project_design_revision": 1,
        "controller_revision": 1,
        "controller_skill": {
            "name": "test-project-controller",
            "path": "skills/test-project-controller/SKILL.md",
        },
        "versions": {
            "generator": "0.1.0",
            "controller_spec": "0.1.0",
            "runtime": "0.1.0",
            "schema": "0.1.0",
            "guard_registry": "0.1.0",
            "adapter": "0.1.0",
        },
        "managed_files": [
            {
                "path": "adapters/codex/hook.json",
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "ownership": "generator",
                "category": "managed_control",
            }
        ],
        "adapters": [{"adapter_id": "codex", "required": True, "required_capabilities": []}],
        "generated_at": "2026-08-06T00:00:00Z",
    }
    (project / "controller_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    target = tmp_path / "host/codex-hook.json"
    registry = LocalRegistry(tmp_path / "config/registry.json")
    manager = InstallationManager(
        project,
        registry=registry,
        planners={"codex": FakePlanner(target)},
    )

    plan = manager.plan(workspace_instance_id="22222222-2222-4222-8222-222222222222")
    assert plan.can_apply is True
    assert plan.operations[0]["classification"] == "absent"
    assert not target.exists()

    installed = manager.apply(
        plan,
        approved_plan_hash=plan.plan_hash,
        approved=True,
    )
    assert installed["activation_state"] == "installed_inactive"
    assert target.read_bytes() == source.read_bytes()
    assert registry.find(project) is not None

    uninstalled = manager.uninstall(approved=True)
    assert uninstalled["project_governance_deleted"] is False
    assert not target.exists()
    assert (project / "controller_manifest.json").exists()
    assert registry.find(project) is None
