from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from supervised_project import cli
from supervised_project.adapters import ProbeObservation
from supervised_project.errors import SupervisedError
from supervised_project.resources import resource_root


class FakeCandidate:
    def __init__(self, path: Path) -> None:
        self.path = path

    @classmethod
    def start(cls, project: Path, **kwargs: object) -> FakeCandidate:
        del kwargs
        return cls(project / ".supervised-candidates/fake")

    @classmethod
    def open(cls, path: Path) -> FakeCandidate:
        return cls(path)

    @staticmethod
    def design_hash(design: dict[str, Any]) -> str:
        del design
        return "f" * 64

    def show(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "kind": "candidate",
            "candidate_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "candidate_revision": 1,
            "candidate_status": "draft",
        }

    def freeze(self, design: dict[str, Any], **kwargs: object) -> dict[str, Any]:
        del design, kwargs
        return {**self.show(), "candidate_status": "frozen"}

    def record_interview(self, **kwargs: object) -> None:
        assert kwargs["decisions"] == [{"decision_id": "DEC-001"}]

    def generate(self, **kwargs: object) -> dict[str, Any]:
        del kwargs
        return {**self.show(), "candidate_status": "generated"}

    def validate(self) -> dict[str, Any]:
        return {**self.show(), "candidate_status": "validated"}

    def materialize(self, approval: dict[str, Any], **kwargs: object) -> dict[str, Any]:
        del approval, kwargs
        return {"status": "ok", "result": "generated-awaiting-local-installation"}


@pytest.mark.parametrize(
    "argv",
    [
        ["candidate", "start", "--project", ".", "--format", "json"],
        ["candidate", "show", "--candidate", ".", "--format", "json"],
        [
            "candidate",
            "freeze",
            "--candidate",
            ".",
            "--design",
            "INPUT",
            "--approved-design-hash",
            "a" * 64,
            "--format",
            "json",
        ],
        [
            "candidate",
            "generate",
            "--candidate",
            ".",
            "--controller-template",
            "INPUT",
            "--format",
            "json",
        ],
        ["candidate", "validate", "--candidate", ".", "--format", "json"],
        [
            "candidate",
            "materialize",
            "--candidate",
            ".",
            "--approval",
            "INPUT",
            "--workspace-instance-id",
            "11111111-1111-4111-8111-111111111111",
            "--approve-git-init",
            "--format",
            "json",
        ],
    ],
)
def test_candidate_cli_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    input_path = tmp_path / "input.yaml"
    input_path.write_text("value: true\n", encoding="utf-8")
    argv = [str(input_path) if value == "INPUT" else value for value in argv]
    monkeypatch.setattr(cli, "CandidateWorkspace", FakeCandidate)

    assert cli.main(argv) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "ok"


def test_registry_install_and_uninstall_cli_protocols(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = tmp_path / "config/registry.json"
    assert (
        cli.main(
            [
                "registry",
                "--registry-path",
                str(registry),
                "list",
                "--format",
                "json",
            ]
        )
        == 0
    )
    listed = json.loads(capsys.readouterr().out)
    assert listed["entry_count"] == 0
    assert (
        cli.main(
            [
                "registry",
                "--registry-path",
                str(registry),
                "find",
                "--path",
                str(tmp_path),
                "--format",
                "json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["entry"] is None
    assert (
        cli.main(
            [
                "registry",
                "--registry-path",
                str(registry),
                "diagnose",
                "--format",
                "human",
            ]
        )
        == 0
    )
    assert "registry valid" in capsys.readouterr().out

    project = tmp_path / "project"
    project.mkdir()
    source = project / "adapters/codex/hooks.json"
    source.parent.mkdir(parents=True)
    source.write_bytes((resource_root() / "adapters/codex/hooks.json").read_bytes())
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    (project / "controller_manifest.json").write_text(
        json.dumps(
            {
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
                        "path": "project_design.yaml",
                        "sha256": "a" * 64,
                        "ownership": "generator",
                        "category": "frozen_design",
                    },
                    {
                        "path": "adapters/codex/hooks.json",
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
    assert (
        cli.main(
            [
                "install",
                "--project",
                str(project),
                "--workspace-instance-id",
                "22222222-2222-4222-8222-222222222222",
                "--registry-path",
                str(registry),
                "--format",
                "json",
            ]
        )
        == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert plan["can_apply"] is True
    assert plan["blockers"] == []
    assert plan["operations"][0]["source_path"] == "adapters/codex/hooks.json"

    assert (
        cli.main(
            [
                "install",
                "--project",
                str(project),
                "--workspace-instance-id",
                "22222222-2222-4222-8222-222222222222",
                "--registry-path",
                str(registry),
                "--approve-plan-hash",
                plan["plan_hash"],
                "--format",
                "json",
            ]
        )
        == 0
    )
    installed = json.loads(capsys.readouterr().out)
    assert installed["result"] == "installed-inactive"

    exit_code = cli.main(
        [
            "uninstall",
            "--project",
            str(project),
            "--registry-path",
            str(registry),
            "--format",
            "json",
        ]
    )
    error = json.loads(capsys.readouterr().out)
    assert exit_code == 4
    assert error["error_code"] == "uninstall_approval_required"

    assert (
        cli.main(
            [
                "uninstall",
                "--project",
                str(project),
                "--approve",
                "--registry-path",
                str(registry),
                "--format",
                "json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["result"] == "uninstalled"


def test_candidate_record_and_hash_design_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "CandidateWorkspace", FakeCandidate)
    design_path = tmp_path / "design.yaml"
    design_path.write_text("root_goal: test\n", encoding="utf-8")
    assert (
        cli.main(
            [
                "candidate",
                "hash-design",
                "--design",
                str(design_path),
                "--format",
                "json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["design_hash"] == "f" * 64

    evidence_path = tmp_path / "evidence.yaml"
    evidence_path.write_text("decisions:\n  - decision_id: DEC-001\n", encoding="utf-8")
    assert (
        cli.main(
            [
                "candidate",
                "record",
                "--candidate",
                str(tmp_path),
                "--evidence",
                str(evidence_path),
                "--format",
                "json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["candidate_status"] == "draft"

    invalid_path = tmp_path / "invalid-evidence.yaml"
    invalid_path.write_text("unknown: true\n", encoding="utf-8")
    assert (
        cli.main(
            [
                "candidate",
                "record",
                "--candidate",
                str(tmp_path),
                "--evidence",
                str(invalid_path),
                "--format",
                "json",
            ]
        )
        == 3
    )
    assert json.loads(capsys.readouterr().out)["error_code"] == "interview_evidence_invalid"


def test_adapter_probe_hook_and_manual_resume_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeProbeManager:
        def __init__(self, project: Path, **kwargs: object) -> None:
            assert project == tmp_path
            assert "registry" in kwargs

        def probe(self, adapter_id: str, **kwargs: object) -> dict[str, Any]:
            assert adapter_id == "codex"
            assert kwargs["host_surface"] == "cli"
            observation = kwargs["observation"]
            assert isinstance(observation, ProbeObservation)
            assert observation.detected_host_version == "1.2.3"
            return {
                "adapter_id": adapter_id,
                "activation_state": "active_verified",
                "capability_digest": "a" * 64,
            }

    class FakeHookProcessor:
        def __init__(self, **kwargs: object) -> None:
            assert "registry" in kwargs

        def handle(self, adapter_id: str, value: dict[str, Any]) -> dict[str, Any]:
            assert adapter_id == "codex"
            return {"received": value["hook_event_name"]}

        def manual_resume(self, project: Path, **kwargs: object) -> dict[str, Any]:
            assert project == tmp_path
            assert kwargs["adapter_id"] is None
            return {"adapter_id": "codex", "result": "manual-context"}

    monkeypatch.setattr(cli, "AdapterProbeManager", FakeProbeManager)
    monkeypatch.setattr(cli, "HookProcessor", FakeHookProcessor)
    observation = tmp_path / "observation.json"
    observation.write_text(
        json.dumps({"detected_host_version": "1.2.3", "hook_loaded": True}),
        encoding="utf-8",
    )
    assert (
        cli.main(
            [
                "adapter",
                "probe",
                "--project",
                str(tmp_path),
                "--adapter",
                "codex",
                "--surface",
                "cli",
                "--observation",
                str(observation),
            ]
        )
        == 0
    )
    assert "active_verified" in capsys.readouterr().out

    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO('{"hook_event_name":"SessionStart"}'),
    )
    assert cli.main(["adapter", "hook", "--adapter", "codex"]) == 0
    assert json.loads(capsys.readouterr().out)["received"] == "SessionStart"

    assert (
        cli.main(
            [
                "resume",
                "--project",
                str(tmp_path),
                "--format",
                "json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["result"] == "manual-context"

    monkeypatch.setattr(sys, "stdin", io.StringIO("[]"))
    assert cli.main(["adapter", "hook", "--adapter", "codex"]) == 3
    assert json.loads(capsys.readouterr().out)["error_code"] == "hook_event_invalid"


def test_cli_human_and_json_errors_and_input_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FailingCandidate(FakeCandidate):
        def show(self) -> dict[str, Any]:
            raise SupervisedError(
                "candidate_plan_changed",
                "changed",
                recovery_command="supervised candidate generate",
            )

    monkeypatch.setattr(cli, "CandidateWorkspace", FailingCandidate)
    assert cli.main(["candidate", "show", "--candidate", "."]) == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "candidate_plan_changed" in captured.err
    assert "recovery:" in captured.err

    assert (
        cli.main(
            [
                "candidate",
                "show",
                "--candidate",
                ".",
                "--format",
                "json",
            ]
        )
        == 3
    )
    assert json.loads(capsys.readouterr().out)["error_code"] == "candidate_plan_changed"

    monkeypatch.setattr(cli, "CandidateWorkspace", FakeCandidate)
    bad = tmp_path / "bad.yaml"
    bad.write_text("[", encoding="utf-8")
    assert (
        cli.main(
            [
                "candidate",
                "freeze",
                "--candidate",
                ".",
                "--design",
                str(bad),
                "--approved-design-hash",
                "a" * 64,
            ]
        )
        == 3
    )
    assert "input_file_invalid" in capsys.readouterr().err


def test_human_render_fallbacks(capsys: pytest.CaptureFixture[str]) -> None:
    cli._render(
        {"status": "ok", "kind": "registry-match", "entry": {"project_uid": "x"}},
        "human",
    )
    cli._render({"status": "ok", "result": "done"}, "human")
    cli._render({"status": "ok"}, "human")
    assert capsys.readouterr().out.splitlines() == ["registered", "done", "ok"]

    assert cli._exit_code("failsafe_latched") == 5
    assert cli._exit_code("ordinary_error") == 1
