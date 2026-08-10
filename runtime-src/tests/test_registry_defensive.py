from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from filelock import FileLock

from supervised_project.errors import SupervisedError
from supervised_project.registry import LocalRegistry

PROJECT_UID = "11111111-1111-4111-8111-111111111111"
WORKSPACE_UID = "22222222-2222-4222-8222-222222222222"


def register(registry: LocalRegistry, root: Path, **kwargs: object) -> None:
    registry.register(
        project_uid=str(kwargs.get("project_uid", PROJECT_UID)),
        project_root=root,
        workspace_instance_id=str(kwargs.get("workspace_instance_id", WORKSPACE_UID)),
        controller_manifest_hash=str(kwargs.get("controller_manifest_hash", "a" * 64)),
        activation_state=str(kwargs.get("activation_state", "installed_inactive")),
    )


def test_registry_update_unregister_and_root_identity_conflict(tmp_path: Path) -> None:
    registry = LocalRegistry(tmp_path / "registry.json")
    root = tmp_path / "project"
    root.mkdir()
    register(registry, root)
    updated = registry.register(
        project_uid=PROJECT_UID,
        project_root=root,
        workspace_instance_id="33333333-3333-4333-8333-333333333333",
        controller_manifest_hash="b" * 64,
        activation_state="degraded",
    )
    assert updated.activation_state == "degraded"
    assert updated.controller_manifest_hash == "b" * 64

    with pytest.raises(SupervisedError) as conflict:
        register(registry, root, project_uid="44444444-4444-4444-8444-444444444444")
    assert conflict.value.code == "registry_root_conflict"

    assert registry.unregister(root) == updated
    assert registry.unregister(root) is None
    assert registry.find(root) is None


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("project_uid", "bad", "registry_invalid"),
        ("workspace_instance_id", "bad", "registry_invalid"),
        ("controller_manifest_hash", "bad", "registry_invalid"),
        ("activation_state", "unknown", "activation_state_invalid"),
    ],
)
def test_registry_rejects_invalid_registration_fields(
    tmp_path: Path, field: str, value: str, code: str
) -> None:
    registry = LocalRegistry(tmp_path / "registry.json")
    root = tmp_path / "project"
    root.mkdir()

    with pytest.raises(SupervisedError) as error:
        register(registry, root, **{field: value})
    assert error.value.code == code


def test_registry_missing_root_and_lock_timeout(tmp_path: Path) -> None:
    registry = LocalRegistry(tmp_path / "registry.json", lock_timeout=0)
    with pytest.raises(SupervisedError) as missing:
        register(registry, tmp_path / "missing")
    assert missing.value.code == "project_root_missing"

    root = tmp_path / "project"
    root.mkdir()
    registry.lock_path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(registry.lock_path)), pytest.raises(SupervisedError) as timeout:
        register(registry, root)
    assert timeout.value.code == "registry_lock_timeout"


def test_moved_clone_repair_success_and_failures(tmp_path: Path) -> None:
    registry = LocalRegistry(tmp_path / "registry.json")
    manifest_bytes = json.dumps({"project_uid": PROJECT_UID}).encode("utf-8")
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    old = tmp_path / "old"
    old.mkdir()
    register(registry, old, controller_manifest_hash=manifest_hash)
    new = tmp_path / "new"
    new.mkdir()
    (new / "controller_manifest.json").write_bytes(manifest_bytes)

    with pytest.raises(SupervisedError) as still_exists:
        registry.repair_moved_clone(
            project_uid=PROJECT_UID,
            new_project_root=new,
            workspace_instance_id=WORKSPACE_UID,
            controller_manifest_hash=manifest_hash,
        )
    assert still_exists.value.code == "moved_clone_source_still_exists"

    old.rmdir()
    with pytest.raises(SupervisedError) as mismatch:
        registry.repair_moved_clone(
            project_uid=PROJECT_UID,
            new_project_root=new,
            workspace_instance_id=WORKSPACE_UID,
            controller_manifest_hash="b" * 64,
        )
    assert mismatch.value.code == "moved_clone_binding_mismatch"

    repaired = registry.repair_moved_clone(
        project_uid=PROJECT_UID,
        new_project_root=new,
        workspace_instance_id="33333333-3333-4333-8333-333333333333",
        controller_manifest_hash=manifest_hash,
    )
    assert repaired.project_root == str(new.resolve())


def test_moved_clone_repair_rejects_ambiguous_stale_bindings(tmp_path: Path) -> None:
    registry = LocalRegistry(tmp_path / "registry.json")
    manifest_bytes = json.dumps({"project_uid": PROJECT_UID}).encode("utf-8")
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    first = tmp_path / "first"
    second = tmp_path / "second"
    destination = tmp_path / "destination"
    first.mkdir()
    second.mkdir()
    destination.mkdir()
    (destination / "controller_manifest.json").write_bytes(manifest_bytes)
    register(registry, first, controller_manifest_hash=manifest_hash)
    register(
        registry,
        second,
        workspace_instance_id="33333333-3333-4333-8333-333333333333",
        controller_manifest_hash=manifest_hash,
    )
    first.rmdir()
    second.rmdir()

    with pytest.raises(SupervisedError) as ambiguous:
        registry.repair_moved_clone(
            project_uid=PROJECT_UID,
            new_project_root=destination,
            workspace_instance_id=WORKSPACE_UID,
            controller_manifest_hash=manifest_hash,
        )
    assert ambiguous.value.code == "moved_clone_binding_ambiguous"


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        "{bad json",
        json.dumps(
            {
                "schema_version": "9.9.9",
                "revision": 1,
                "entries": [],
                "registry_hash": "a" * 64,
            }
        ),
        json.dumps(
            {
                "schema_version": "0.1.0",
                "revision": 1,
                "entries": [],
                "registry_hash": "a" * 64,
                "extra": True,
            }
        ),
    ],
)
def test_registry_malformed_documents_fail_closed(tmp_path: Path, payload: str) -> None:
    registry = LocalRegistry(tmp_path / "registry.json")
    registry.path.write_text(payload, encoding="utf-8")

    with pytest.raises(SupervisedError) as error:
        registry.read()
    assert error.value.code == "registry_invalid"


@pytest.mark.parametrize(
    "adapter",
    [
        {"adapter_id": "codex"},
        {
            "adapter_id": "codex",
            "adapter_version": "0.1.0",
            "framework_version_detected": None,
            "installed_files": ["x"],
            "installed_hashes": {},
            "installed_at": "2026-08-06T00:00:00Z",
        },
        {
            "adapter_id": "codex",
            "adapter_version": "0.1.0",
            "framework_version_detected": None,
            "installed_files": ["x"],
            "installed_hashes": {"x": "bad"},
            "installed_at": "2026-08-06T00:00:00Z",
        },
    ],
)
def test_registry_rejects_invalid_installed_adapter(
    tmp_path: Path, adapter: dict[str, object]
) -> None:
    registry = LocalRegistry(tmp_path / "registry.json")
    root = tmp_path / "project"
    root.mkdir()

    with pytest.raises(SupervisedError) as error:
        registry.register(
            project_uid=PROJECT_UID,
            project_root=root,
            workspace_instance_id=WORKSPACE_UID,
            controller_manifest_hash="a" * 64,
            installed_adapters=(adapter,),
        )
    assert error.value.code == "registry_invalid"
