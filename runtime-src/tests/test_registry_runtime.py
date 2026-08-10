from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from supervised_project.errors import SupervisedError
from supervised_project.registry import LocalRegistry


def test_registry_round_trip_discovery_and_integrity(tmp_path: Path) -> None:
    registry = LocalRegistry(tmp_path / "config/registry.json")
    project = tmp_path / "project"
    project.mkdir()
    nested_file = project / "nested/file.txt"
    nested_file.parent.mkdir()
    nested_file.write_text("data", encoding="utf-8")

    entry = registry.register(
        project_uid="11111111-1111-4111-8111-111111111111",
        project_root=project,
        workspace_instance_id="22222222-2222-4222-8222-222222222222",
        controller_manifest_hash="a" * 64,
        now=datetime(2026, 8, 6, tzinfo=timezone.utc),
    )

    assert registry.read() == (entry,)
    assert registry.find(nested_file) == entry
    assert entry.activation_state == "installed_inactive"

    payload = json.loads(registry.path.read_text(encoding="utf-8"))
    payload["entries"][0]["project_uid"] = "33333333-3333-4333-8333-333333333333"
    registry.path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(SupervisedError) as corrupted:
        registry.read()
    assert corrupted.value.code == "registry_invalid"


def test_registry_rejects_overlapping_project_roots(tmp_path: Path) -> None:
    registry = LocalRegistry(tmp_path / "registry.json")
    project = tmp_path / "project"
    nested = project / "nested"
    nested.mkdir(parents=True)
    registry.register(
        project_uid="11111111-1111-4111-8111-111111111111",
        project_root=project,
        workspace_instance_id="22222222-2222-4222-8222-222222222222",
        controller_manifest_hash="a" * 64,
    )

    with pytest.raises(SupervisedError) as overlap:
        registry.register(
            project_uid="33333333-3333-4333-8333-333333333333",
            project_root=nested,
            workspace_instance_id="44444444-4444-4444-8444-444444444444",
            controller_manifest_hash="b" * 64,
        )
    assert overlap.value.code == "nested_project_root_forbidden"
