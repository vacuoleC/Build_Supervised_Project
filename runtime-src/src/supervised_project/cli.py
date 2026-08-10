"""Stable argparse command surface for users, agents, hooks, and adapters."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

import yaml

from supervised_project import __version__
from supervised_project.adapters import (
    AdapterProbeManager,
    HookProcessor,
    ProbeObservation,
    builtin_planners,
)
from supervised_project.candidate import CandidateWorkspace
from supervised_project.errors import SupervisedError
from supervised_project.installation import InstallationManager
from supervised_project.registry import LocalRegistry
from supervised_project.resources.validation import validate_resource_set


def _format_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--format", choices=("human", "json"), default="human")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="supervised")
    parser.add_argument("--version", action="version", version=__version__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    resources = subparsers.add_parser("resources", help="Inspect packaged protocol resources")
    resources_subparsers = resources.add_subparsers(dest="resources_command", required=True)
    resources_validate = resources_subparsers.add_parser(
        "validate", help="Validate all frozen catalogs"
    )
    _format_argument(resources_validate)

    candidate = subparsers.add_parser("candidate", help="Manage isolated generator candidates")
    candidate_subparsers = candidate.add_subparsers(dest="candidate_command", required=True)

    candidate_start = candidate_subparsers.add_parser("start", help="Start a draft candidate")
    candidate_start.add_argument("--project", type=Path, required=True)
    candidate_start.add_argument("--candidate-id")
    candidate_start.add_argument("--fallback-root", type=Path)
    _format_argument(candidate_start)

    candidate_show = candidate_subparsers.add_parser("show", help="Show candidate state")
    candidate_show.add_argument("--candidate", type=Path, required=True)
    _format_argument(candidate_show)

    candidate_record = candidate_subparsers.add_parser(
        "record", help="Append one structured interview evidence batch"
    )
    candidate_record.add_argument("--candidate", type=Path, required=True)
    candidate_record.add_argument("--evidence", type=Path, required=True)
    _format_argument(candidate_record)

    candidate_hash = candidate_subparsers.add_parser(
        "hash-design", help="Compute the exact canonical freeze subject hash"
    )
    candidate_hash.add_argument("--design", type=Path, required=True)
    _format_argument(candidate_hash)

    candidate_freeze = candidate_subparsers.add_parser(
        "freeze", help="Freeze an explicitly approved design"
    )
    candidate_freeze.add_argument("--candidate", type=Path, required=True)
    candidate_freeze.add_argument("--design", type=Path, required=True)
    candidate_freeze.add_argument("--approved-design-hash", required=True)
    _format_argument(candidate_freeze)

    candidate_generate = candidate_subparsers.add_parser(
        "generate", help="Generate one Controller candidate"
    )
    candidate_generate.add_argument("--candidate", type=Path, required=True)
    candidate_generate.add_argument("--controller-template", type=Path, required=True)
    _format_argument(candidate_generate)

    candidate_validate = candidate_subparsers.add_parser(
        "validate", help="Run all five candidate validation layers"
    )
    candidate_validate.add_argument("--candidate", type=Path, required=True)
    _format_argument(candidate_validate)

    candidate_materialize = candidate_subparsers.add_parser(
        "materialize", help="Materialize an approved candidate"
    )
    candidate_materialize.add_argument("--candidate", type=Path, required=True)
    candidate_materialize.add_argument("--approval", type=Path, required=True)
    candidate_materialize.add_argument("--workspace-instance-id", required=True)
    candidate_materialize.add_argument("--approve-git-init", action="store_true")
    candidate_materialize.add_argument(
        "--force-recover",
        action="store_true",
        help="Repair runtime-owned artifacts from bound transaction bytes during recovery.",
    )
    candidate_materialize.add_argument(
        "--trusted-key",
        help="Hex-encoded Ed25519 public key the approval signature must match.",
    )
    candidate_materialize.add_argument(
        "--allow-unsigned",
        action="store_true",
        help="Allow materializing with an unsigned approval record.",
    )
    _format_argument(candidate_materialize)

    registry = subparsers.add_parser("registry", help="Inspect clone-local bindings")
    registry.add_argument("--registry-path", type=Path)
    registry_subparsers = registry.add_subparsers(dest="registry_command", required=True)
    registry_list = registry_subparsers.add_parser("list", help="List local clone bindings")
    _format_argument(registry_list)
    registry_find = registry_subparsers.add_parser("find", help="Find a binding by local path")
    registry_find.add_argument("--path", type=Path, required=True)
    _format_argument(registry_find)
    registry_diagnose = registry_subparsers.add_parser(
        "diagnose", help="Integrity-check the local registry"
    )
    _format_argument(registry_diagnose)

    install = subparsers.add_parser("install", help="Dry-run or apply declared local adapters")
    install.add_argument("--project", type=Path, required=True)
    install.add_argument("--workspace-instance-id", required=True)
    install.add_argument("--adapter", action="append", dest="adapter_ids")
    install.add_argument("--repair", action="store_true")
    install.add_argument("--approve-plan-hash")
    install.add_argument("--registry-path", type=Path)
    _format_argument(install)

    uninstall = subparsers.add_parser("uninstall", help="Remove local adapter bindings only")
    uninstall.add_argument("--project", type=Path, required=True)
    uninstall.add_argument("--adapter", action="append", dest="adapter_ids")
    uninstall.add_argument("--approve", action="store_true")
    uninstall.add_argument("--registry-path", type=Path)
    _format_argument(uninstall)

    adapter = subparsers.add_parser("adapter", help="Probe or invoke one logical adapter")
    adapter_subparsers = adapter.add_subparsers(dest="adapter_command", required=True)
    adapter_probe = adapter_subparsers.add_parser(
        "probe", help="Write a formal local capability report"
    )
    adapter_probe.add_argument("--project", type=Path, required=True)
    adapter_probe.add_argument(
        "--adapter",
        dest="adapter_id",
        choices=("codex", "claude-code", "cline-sdk", "cline-ide", "roo-code"),
        required=True,
    )
    adapter_probe.add_argument(
        "--surface",
        choices=("desktop", "cli", "sdk", "kanban", "vscode", "jetbrains"),
        required=True,
    )
    adapter_probe.add_argument("--observation", type=Path)
    adapter_probe.add_argument("--registry-path", type=Path)
    _format_argument(adapter_probe)

    adapter_hook = adapter_subparsers.add_parser(
        "hook", help="Process one JSON host event from stdin"
    )
    adapter_hook.add_argument(
        "--adapter",
        dest="adapter_id",
        choices=("codex", "claude-code", "cline-sdk"),
        required=True,
    )
    adapter_hook.add_argument("--registry-path", type=Path)
    _format_argument(adapter_hook)
    adapter_hook.set_defaults(format="json")

    resume = subparsers.add_parser("resume", help="Build manual Controller recovery context")
    resume.add_argument("--project", type=Path, required=True)
    resume.add_argument(
        "--adapter",
        dest="adapter_id",
        choices=("codex", "claude-code", "cline-sdk", "cline-ide", "roo-code"),
    )
    resume.add_argument("--session-id", default="manual-resume")
    resume.add_argument("--registry-path", type=Path)
    _format_argument(resume)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command, emitting only protocol output on stdout."""

    args = _build_parser().parse_args(argv)
    output_format = cast(str, getattr(args, "format", "human"))
    try:
        report = _dispatch(args)
    except SupervisedError as exc:
        _render_error(exc, output_format)
        return _exit_code(exc.code)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, yaml.YAMLError) as exc:
        error = SupervisedError(
            "input_file_invalid", "An input file is missing, unreadable, or malformed."
        )
        _render_error(error, output_format, diagnostic=str(exc))
        return 3
    _render(report, output_format)
    return 0


def _dispatch(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "resources" and args.resources_command == "validate":
        return cast(dict[str, Any], validate_resource_set())
    if args.command == "candidate":
        return _candidate_command(args)
    if args.command == "registry":
        registry = LocalRegistry(args.registry_path)
        if args.registry_command in {"list", "diagnose"}:
            entries = [entry.as_dict() for entry in registry.read()]
            return {
                "status": "ok",
                "kind": "registry",
                "registry_path": str(registry.path),
                "entry_count": len(entries),
                "entries": entries,
            }
        if args.registry_command == "find":
            entry = registry.find(args.path)
            return {
                "status": "ok",
                "kind": "registry-match",
                "entry": entry.as_dict() if entry else None,
            }
    if args.command == "install":
        registry = LocalRegistry(args.registry_path)
        manager = InstallationManager(
            args.project,
            registry=registry,
            planners=builtin_planners(),
        )
        plan = manager.plan(
            workspace_instance_id=args.workspace_instance_id,
            adapter_ids=args.adapter_ids,
            repair=args.repair,
        )
        if args.approve_plan_hash is None:
            return plan.as_dict()
        return manager.apply(
            plan,
            approved_plan_hash=args.approve_plan_hash,
            approved=True,
        )
    if args.command == "uninstall":
        registry = LocalRegistry(args.registry_path)
        return InstallationManager(args.project, registry=registry).uninstall(
            approved=args.approve,
            adapter_ids=args.adapter_ids,
        )
    if args.command == "adapter":
        registry = LocalRegistry(args.registry_path)
        if args.adapter_command == "probe":
            observation = (
                ProbeObservation.from_mapping(_load_mapping(args.observation))
                if args.observation is not None
                else None
            )
            return AdapterProbeManager(args.project, registry=registry).probe(
                args.adapter_id,
                host_surface=args.surface,
                observation=observation,
            )
        if args.adapter_command == "hook":
            value = json.loads(sys.stdin.read())
            if not isinstance(value, dict):
                raise SupervisedError("hook_event_invalid", "Hook stdin must be a JSON object.")
            return HookProcessor(registry=registry).handle(args.adapter_id, value)
    if args.command == "resume":
        return HookProcessor(registry=LocalRegistry(args.registry_path)).manual_resume(
            args.project,
            adapter_id=args.adapter_id,
            session_id=args.session_id,
        )
    raise SupervisedError("command_not_implemented", "The parsed command is not implemented.")


def _candidate_command(args: argparse.Namespace) -> dict[str, Any]:
    command = cast(str, args.candidate_command)
    if command == "start":
        return CandidateWorkspace.start(
            args.project,
            candidate_id=args.candidate_id,
            fallback_root=args.fallback_root,
        ).show()
    if command == "hash-design":
        return {
            "status": "ok",
            "kind": "frozen-design-hash",
            "design_hash": CandidateWorkspace.design_hash(_load_mapping(args.design)),
        }
    workspace = CandidateWorkspace.open(args.candidate)
    if command == "show":
        return workspace.show()
    if command == "record":
        evidence = _load_mapping(args.evidence)
        allowed = {
            "questions_and_answers",
            "sources",
            "decisions",
            "assumptions",
            "pending_questions",
            "input_file_hashes",
        }
        if not set(evidence) <= allowed:
            raise SupervisedError(
                "interview_evidence_invalid", "Interview evidence has unknown fields."
            )
        workspace.record_interview(
            questions_and_answers=cast(
                list[Mapping[str, Any]] | None, evidence.get("questions_and_answers")
            ),
            sources=cast(list[Mapping[str, Any]] | None, evidence.get("sources")),
            decisions=cast(list[Mapping[str, Any]] | None, evidence.get("decisions")),
            assumptions=cast(list[Mapping[str, Any]] | None, evidence.get("assumptions")),
            pending_questions=cast(
                list[Mapping[str, Any]] | None, evidence.get("pending_questions")
            ),
            input_file_hashes=cast(
                Mapping[str, str] | None, evidence.get("input_file_hashes")
            ),
        )
        return workspace.show()
    if command == "freeze":
        return workspace.freeze(
            _load_mapping(args.design), approved_design_hash=args.approved_design_hash
        )
    if command == "generate":
        return workspace.generate(controller_template=args.controller_template)
    if command == "validate":
        return workspace.validate()
    if command == "materialize":
        return workspace.materialize(
            _load_mapping(args.approval),
            workspace_instance_id=args.workspace_instance_id,
            git_init_approved=args.approve_git_init,
            force_recover=args.force_recover,
            trusted_key=args.trusted_key,
            allow_unsigned=args.allow_unsigned,
        )
    raise SupervisedError("command_not_implemented", "Candidate command is not implemented.")


def _load_mapping(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    value = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
    if not isinstance(value, dict):
        raise SupervisedError("input_file_invalid", f"{path} must contain a mapping/object.")
    return cast(dict[str, Any], value)


def _render(report: Mapping[str, Any], output_format: str) -> None:
    if output_format == "json":
        print(json.dumps(dict(report), ensure_ascii=False, sort_keys=True))
        return
    if report.get("kind") == "candidate":
        print(
            f"candidate {report['candidate_id']} revision {report['candidate_revision']}: "
            f"{report['candidate_status']}"
        )
    elif report.get("kind") == "installation-plan":
        status = "applicable" if report["can_apply"] else "blocked"
        print(f"installation plan {report['plan_hash']}: {status}")
    elif report.get("kind") in {"registry", "registry-match"}:
        if report.get("kind") == "registry":
            print(f"registry valid: {report['entry_count']} local binding(s)")
        else:
            print("registered" if report["entry"] else "not registered")
    elif "validated_count" in report:
        print(f"validated {report['validated_count']} protocol resources")
    elif "capability_digest" in report and "activation_state" in report:
        print(f"adapter {report['adapter_id']}: {report['activation_state']}")
    elif "result" in report:
        print(cast(str, report["result"]))
    else:
        print("ok")


def _render_error(
    error: SupervisedError, output_format: str, *, diagnostic: str | None = None
) -> None:
    if output_format == "json":
        print(json.dumps(error.as_dict(), ensure_ascii=False, sort_keys=True))
    else:
        print(f"error [{error.code}]: {error}", file=sys.stderr)
        if error.recovery_command:
            print(f"recovery: {error.recovery_command}", file=sys.stderr)
    if diagnostic:
        print(diagnostic, file=sys.stderr)


def _exit_code(code: str) -> int:
    if "approval" in code or code.endswith("_required"):
        return 4
    if any(token in code for token in ("invalid", "conflict", "mismatch", "changed")):
        return 3
    if any(token in code for token in ("recovery", "failsafe", "incomplete", "wal")):
        return 5
    return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
