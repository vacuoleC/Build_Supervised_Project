from __future__ import annotations

import hashlib
from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_legacy_tool_fixtures_match_the_archived_hash_manifest() -> None:
    manifest = ROOT / "tests" / "fixtures" / "legacy-tools.sha256"

    for line in manifest.read_text(encoding="utf-8").splitlines():
        expected_hash, relative_path = line.split("  ", maxsplit=1)
        payload = (ROOT / relative_path).read_bytes()
        assert hashlib.sha256(payload).hexdigest() == expected_hash


def test_legacy_tools_are_fixtures_not_runtime_modules() -> None:
    runtime_files = {path.name for path in (ROOT / "src" / "supervised_project").rglob("*.py")}

    assert "automation_supervisor.py" not in runtime_files
    assert "register_automation_project.py" not in runtime_files
    assert "bootstrap_automation_project.py" not in runtime_files
