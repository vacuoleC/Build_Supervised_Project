from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

import supervised_project.installation.core as installation_module
from supervised_project.errors import SupervisedError
from supervised_project.installation import InstallationManager, InstallOperation
from supervised_project.registry import LocalRegistry

PROJECT_UID = "11111111-1111-4111-8111-111111111111"
WORKSPACE_UID = "22222222-2222-4222-8222-222222222222"


class Planner:
    adapter_id = "codex"
    adapter_version = "0.1.0"

    def __init__(
        self,
        target: Path,
        *,
        category: str = "user_framework_config",
        source_path: str = "adapter.txt",
        fixed_hash: str | None = None,
    ) -> None:
        self.target = target.resolve()
        self.category = category
        self.source_path = source_path
        self.fixed_hash = fixed_hash

    def plan(self, project_root: Path, declaration: dict[str, Any]) -> tuple[InstallOperation, ...]:
        del declaration
        source = project_root / self.source_path
        digest = self.fixed_hash or hashlib.sha256(source.read_bytes()).hexdigest()
        return (
            InstallOperation(
                adapter_id=self.adapter_id,
                category=self.category,
                source_path=self.source_path,
                target_path=str(self.target),
                source_sha256=digest,
            ),
        )

    def detected_framework_version(self) -> str | None:
        return None


def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir(parents=True)
    (root / "adapter.txt").write_text("managed\n", encoding="utf-8")
    source_hash = hashlib.sha256((root / "adapter.txt").read_bytes()).hexdigest()
    (root / "controller_manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "0.1.0",
                "project_uid": PROJECT_UID,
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
                        "path": "adapter.txt",
                        "sha256": source_hash,
                        "ownership": "generator",
                        "category": "managed_control",
                    }
                ],
                "adapters": [
                    {"adapter_id": "codex", "required": True, "required_capabilities": []}
                ],
                "generated_at": "2026-08-06T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    return root


def manager(tmp_path: Path, target: Path, planner: Planner | None = None) -> InstallationManager:
    root = project(tmp_path)
    return InstallationManager(
        root,
        registry=LocalRegistry(tmp_path / "config/registry.json"),
        planners={"codex": planner or Planner(target)},
    )


def test_install_selection_and_backend_guards(tmp_path: Path) -> None:
    root = project(tmp_path)
    empty = InstallationManager(root, registry=LocalRegistry(tmp_path / "registry.json"))
    missing = empty.plan(workspace_instance_id=WORKSPACE_UID)
    assert missing.can_apply is False
    assert missing.blockers[0]["code"] == "adapter_backend_unavailable"
    with pytest.raises(SupervisedError) as blocked:
        empty.apply(missing, approved_plan_hash=missing.plan_hash, approved=True)
    assert blocked.value.code == "installation_blocked"

    with pytest.raises(SupervisedError) as undeclared:
        empty.plan(workspace_instance_id=WORKSPACE_UID, adapter_ids=["roo-code"])
    assert undeclared.value.code == "adapter_not_declared"
    with pytest.raises(SupervisedError) as duplicate:
        empty.plan(workspace_instance_id=WORKSPACE_UID, adapter_ids=["codex", "codex"])
    assert duplicate.value.code == "adapter_selection_invalid"

    wrong = Planner(tmp_path / "target")
    wrong.adapter_id = "roo-code"
    mismatched = InstallationManager(
        root,
        registry=LocalRegistry(tmp_path / "other-registry.json"),
        planners={"codex": wrong},
    )
    with pytest.raises(SupervisedError) as backend:
        mismatched.plan(workspace_instance_id=WORKSPACE_UID)
    assert backend.value.code == "adapter_backend_mismatch"


def test_install_rejects_duplicate_targets_and_preserves_unselected_bindings(
    tmp_path: Path,
) -> None:
    root = project(tmp_path)
    manifest = json.loads((root / "controller_manifest.json").read_text(encoding="utf-8"))
    manifest["adapters"].append(
        {"adapter_id": "roo-code", "required": False, "required_capabilities": []}
    )
    (root / "controller_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    codex = Planner(tmp_path / "host/codex.txt")
    roo = Planner(tmp_path / "host/roo.txt")
    roo.adapter_id = "roo-code"
    registry = LocalRegistry(tmp_path / "registry.json")
    installation = InstallationManager(
        root,
        registry=registry,
        planners={"codex": codex, "roo-code": roo},
    )
    codex_plan = installation.plan(workspace_instance_id=WORKSPACE_UID, adapter_ids=["codex"])
    installation.apply(codex_plan, approved_plan_hash=codex_plan.plan_hash, approved=True)
    roo_plan = installation.plan(workspace_instance_id=WORKSPACE_UID, adapter_ids=["roo-code"])
    installation.apply(roo_plan, approved_plan_hash=roo_plan.plan_hash, approved=True)
    entry = registry.find(root)
    assert entry is not None
    assert {item["adapter_id"] for item in entry.installed_adapters} == {
        "codex",
        "roo-code",
    }

    roo.target = codex.target
    with pytest.raises(SupervisedError) as ownership:
        installation.plan(workspace_instance_id=WORKSPACE_UID, adapter_ids=["roo-code"])
    assert ownership.value.code == "installation_target_ownership_conflict"

    duplicate_registry = LocalRegistry(tmp_path / "duplicate-registry.json")
    duplicate_installation = InstallationManager(
        root,
        registry=duplicate_registry,
        planners={"codex": codex, "roo-code": roo},
    )
    with pytest.raises(SupervisedError) as duplicate:
        duplicate_installation.plan(workspace_instance_id=WORKSPACE_UID)
    assert duplicate.value.code == "installation_target_duplicated"


def test_install_repair_moves_one_stale_registry_binding(tmp_path: Path) -> None:
    root = project(tmp_path)
    manifest_bytes = (root / "controller_manifest.json").read_bytes()
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    old = tmp_path / "old-project-root"
    old.mkdir()
    registry = LocalRegistry(tmp_path / "registry.json")
    registry.register(
        project_uid=PROJECT_UID,
        project_root=old,
        workspace_instance_id="33333333-3333-4333-8333-333333333333",
        controller_manifest_hash=manifest_hash,
    )
    old.rmdir()
    installation = InstallationManager(root, registry=registry)

    plan = installation.plan(
        workspace_instance_id=WORKSPACE_UID,
        adapter_ids=[],
        repair=True,
    )
    assert plan.can_apply is True
    assert plan.registry_operation["action"] == "repair_moved_clone"
    assert plan.registry_operation["source_project_root"] == str(old.resolve())
    installation.apply(plan, approved_plan_hash=plan.plan_hash, approved=True)

    entries = registry.read()
    assert len(entries) == 1
    assert entries[0].project_root == str(root.resolve())
    assert entries[0].workspace_instance_id == WORKSPACE_UID


def test_user_owned_path_type_and_repair_classifications(tmp_path: Path) -> None:
    target = tmp_path / "host/config.txt"
    target.parent.mkdir()
    target.write_text("user\n", encoding="utf-8")
    installation = manager(tmp_path / "user", target)
    user_plan = installation.plan(workspace_instance_id=WORKSPACE_UID)
    assert user_plan.operations[0]["classification"] == "user_owned"
    assert user_plan.can_apply is False

    directory_target = tmp_path / "directory-target"
    directory_target.mkdir()
    directory_install = manager(tmp_path / "directory", directory_target)
    directory_plan = directory_install.plan(workspace_instance_id=WORKSPACE_UID)
    assert directory_plan.operations[0]["classification"] == "path_type_conflict"

    managed_target = tmp_path / "managed/config.txt"
    initial = manager(tmp_path / "managed", managed_target)
    plan = initial.plan(workspace_instance_id=WORKSPACE_UID)
    initial.apply(plan, approved_plan_hash=plan.plan_hash, approved=True)
    managed_target.write_text("drift\n", encoding="utf-8")
    repair_required = initial.plan(workspace_instance_id=WORKSPACE_UID)
    assert repair_required.operations[0]["classification"] == "modified_managed"
    assert repair_required.can_apply is False
    repair = initial.plan(workspace_instance_id=WORKSPACE_UID, repair=True)
    assert repair.can_apply is True
    initial.apply(repair, approved_plan_hash=repair.plan_hash, approved=True)
    assert managed_target.read_text(encoding="utf-8") == "managed\n"


def test_install_approval_plan_and_source_change_guards(tmp_path: Path) -> None:
    target = tmp_path / "host/config.txt"
    installation = manager(tmp_path, target)
    plan = installation.plan(workspace_instance_id=WORKSPACE_UID)
    with pytest.raises(SupervisedError) as approval:
        installation.apply(plan, approved_plan_hash="0" * 64, approved=True)
    assert approval.value.code == "installation_approval_mismatch"
    with pytest.raises(SupervisedError) as explicit:
        installation.apply(plan, approved_plan_hash=plan.plan_hash, approved=False)
    assert explicit.value.code == "installation_approval_mismatch"

    (installation.project_root / "adapter.txt").write_text("changed\n", encoding="utf-8")
    with pytest.raises(SupervisedError) as changed:
        installation.apply(plan, approved_plan_hash=plan.plan_hash, approved=True)
    assert changed.value.code == "installation_plan_changed"

    root = project(tmp_path / "source")
    original_hash = hashlib.sha256((root / "adapter.txt").read_bytes()).hexdigest()
    fixed = Planner(tmp_path / "source-target", fixed_hash=original_hash)
    fixed_manager = InstallationManager(
        root,
        registry=LocalRegistry(tmp_path / "source-registry.json"),
        planners={"codex": fixed},
    )
    fixed_plan = fixed_manager.plan(workspace_instance_id=WORKSPACE_UID)
    (root / "adapter.txt").write_text("changed\n", encoding="utf-8")
    with pytest.raises(SupervisedError) as source_changed:
        fixed_manager.apply(
            fixed_plan,
            approved_plan_hash=fixed_plan.plan_hash,
            approved=True,
        )
    assert source_changed.value.code == "installation_source_changed"


def test_install_write_failure_emits_local_incomplete_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = (tmp_path / "host/config.txt").resolve()
    installation = manager(tmp_path, target)
    plan = installation.plan(workspace_instance_id=WORKSPACE_UID)
    original_write = installation_module.atomic_write_bytes

    def fail_target(path: Path, payload: bytes) -> None:
        if path == target:
            raise OSError("simulated write failure")
        original_write(path, payload)

    monkeypatch.setattr(installation_module, "atomic_write_bytes", fail_target)
    with pytest.raises(SupervisedError) as failure:
        installation.apply(plan, approved_plan_hash=plan.plan_hash, approved=True)
    assert failure.value.code == "installation_apply_failed"
    report_path = Path(failure.value.details["local_report_path"])
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["result"] == "installation-incomplete"
    assert report["completed_writes"] == []


def test_uninstall_retains_drift_and_supports_partial_selection(tmp_path: Path) -> None:
    target = tmp_path / "host/config.txt"
    installation = manager(tmp_path, target)
    plan = installation.plan(workspace_instance_id=WORKSPACE_UID)
    installation.apply(plan, approved_plan_hash=plan.plan_hash, approved=True)

    with pytest.raises(SupervisedError) as approval:
        installation.uninstall(approved=False)
    assert approval.value.code == "uninstall_approval_required"
    with pytest.raises(SupervisedError) as unknown:
        installation.uninstall(approved=True, adapter_ids=["roo-code"])
    assert unknown.value.code == "adapter_not_installed"

    target.write_text("user changed\n", encoding="utf-8")
    report = installation.uninstall(approved=True)
    assert report["retained_files"][0]["reason"] == "content_changed"
    assert target.exists()

    with pytest.raises(SupervisedError) as not_registered:
        installation.uninstall(approved=True)
    assert not_registered.value.code == "project_not_registered"


@pytest.mark.parametrize(
    ("manifest_text", "code"),
    [
        ("{bad", "controller_manifest_invalid"),
        ("[]", "controller_manifest_invalid"),
        (json.dumps({"project_uid": PROJECT_UID}), "controller_manifest_invalid"),
        (
            json.dumps({"project_uid": "bad", "managed_files": [], "adapters": []}),
            "identity_invalid",
        ),
    ],
)
def test_controller_manifest_failures(tmp_path: Path, manifest_text: str, code: str) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "controller_manifest.json").write_text(manifest_text, encoding="utf-8")
    installation = InstallationManager(root, registry=LocalRegistry(tmp_path / "registry.json"))

    with pytest.raises(SupervisedError) as error:
        installation.plan(workspace_instance_id=WORKSPACE_UID)
    assert error.value.code == code


@pytest.mark.parametrize(
    ("category", "source_path", "code"),
    [
        ("unknown", "adapter.txt", "installation_operation_invalid"),
        ("user_framework_config", "../escape", "installation_source_invalid"),
        ("user_framework_config", "missing.txt", "installation_source_invalid"),
    ],
)
def test_planner_operations_are_validated(
    tmp_path: Path, category: str, source_path: str, code: str
) -> None:
    root = project(tmp_path)
    planner = Planner(
        tmp_path / "target",
        category=category,
        source_path=source_path,
        fixed_hash="a" * 64,
    )
    installation = InstallationManager(
        root,
        registry=LocalRegistry(tmp_path / "registry.json"),
        planners={"codex": planner},
    )
    with pytest.raises(SupervisedError) as error:
        installation.plan(workspace_instance_id=WORKSPACE_UID)
    assert error.value.code == code
