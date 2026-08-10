from __future__ import annotations

import copy
import hashlib
import json
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import supervised_project.adapters.catalog as adapter_catalog_module
import supervised_project.adapters.planners as adapter_planners_module
from supervised_project.adapters import (
    AdapterAsset,
    AdapterProbeManager,
    BuiltinAdapterPlanner,
    HookProcessor,
    ProbeObservation,
    adapter_contract,
    adapter_contracts,
    builtin_planners,
)
from supervised_project.adapters.local import HookAuditStore, ReentryStore, adapter_log_root
from supervised_project.errors import SupervisedError
from supervised_project.generator import ProjectGenerator, snapshot_sources
from supervised_project.installation import InstallationManager
from supervised_project.ledger import canonical_bytes
from supervised_project.registry import LocalRegistry
from supervised_project.resources import load_yaml, resource_root
from supervised_project.state import MonitorStore, build_initial_monitor
from supervised_project.transactions.wal import stable_json_bytes

PROJECT_UID = "11111111-1111-4111-8111-111111111111"
WORKSPACE_UID = "22222222-2222-4222-8222-222222222222"
TEMPLATE = Path(__file__).parent / "fixtures/templates/controller-SKILL.md.tmpl"
NOW = datetime(2026, 8, 6, tzinfo=timezone.utc)


AdapterSelection = str | dict[str, Any]


def design(adapters: Sequence[AdapterSelection]) -> dict[str, Any]:
    return {
        "schema_version": "0.1.0",
        "project_uid": PROJECT_UID,
        "project_id": "Adapter Project",
        "project_slug": "adapter-project",
        "project_design_revision": 1,
        "controller_revision": 1,
        "root_goal": "Exercise adapter boundaries.",
        "final_acceptance": ["adapter tests pass"],
        "modules": [
            {
                "module_id": "delivery",
                "module_uid": "33333333-3333-4333-8333-333333333333",
                "goal": "Deliver.",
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
        "framework_adapters": list(adapters),
        "inputs": [
            {"input_id": "in-1", "path_or_reference": "data/in.txt", "format": "text",
             "scale": "small", "schema": None, "provenance": "user", "license": "none",
             "version": "1", "sha256": "a" * 64, "read_only": True, "sensitivity": "public"}
        ],
        "deliverables": [
            {"deliverable_uid": "44444444-4444-4444-8444-444444444444", "format": "text",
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


def materialized_project(
    tmp_path: Path, adapters: Sequence[AdapterSelection]
) -> tuple[Path, Any]:
    root = tmp_path / "project"
    root.mkdir(parents=True)
    bundle = ProjectGenerator().generate(
        design(adapters),
        controller_template=TEMPLATE,
        generated_at="2026-08-06T00:00:00Z",
    )
    for relative, payload in bundle.files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    return root, bundle


def install(
    tmp_path: Path,
    adapters: Sequence[AdapterSelection],
    *,
    version: str | None = "0.1.5",
) -> tuple[Path, Any, LocalRegistry]:
    normalized: list[AdapterSelection] = []
    for adapter in adapters:
        if isinstance(adapter, str):
            normalized.append(
                {"adapter_id": adapter, "required": True,
                 "required_capabilities": ["project_discovery", "startup_context"]}
            )
        else:
            normalized.append(adapter)
    root, bundle = materialized_project(tmp_path, normalized)
    registry = LocalRegistry(tmp_path / "config/registry.json")
    manager = InstallationManager(
        root,
        registry=registry,
        planners=builtin_planners(version_detector=lambda _contract: version),
    )
    plan = manager.plan(workspace_instance_id=WORKSPACE_UID)
    assert plan.can_apply is True
    manager.apply(plan, approved_plan_hash=plan.plan_hash, approved=True, now=NOW)
    return root, bundle, registry


def write_monitor(root: Path, manifest_hash: str) -> None:
    monitor = build_initial_monitor(
        project_uid=PROJECT_UID,
        project_design_revision=1,
        controller_revision=1,
        transaction_id="44444444-4444-4444-8444-444444444444",
        workspace_instance_id=WORKSPACE_UID,
        expected_controller_manifest_hash=manifest_hash,
        ledger_head={
            "lifecycle_epoch": 1,
            "sequence": 1,
            "record_id": "55555555-5555-4555-8555-555555555555",
            "record_hash": "a" * 64,
        },
        occurred_at="2026-08-06T00:00:00Z",
    )
    monitor["state"] = "active"
    monitor["state_reason_code"] = "executing_local_work"
    (root / "monitor.yaml").write_bytes(MonitorStore.serialize(monitor))


def test_all_five_adapters_generate_and_install_from_managed_sources(tmp_path: Path) -> None:
    adapter_ids = ["codex", "claude-code", "cline-sdk", "cline-ide", "roo-code"]
    root, bundle, registry = install(tmp_path, adapter_ids)

    assert set(adapter_contracts()) == set(adapter_ids)
    assert (root / ".codex/hooks.json").is_file()
    assert (root / ".claude/settings.json").is_file()
    assert (root / ".cline/plugins/supervised-project/index.js").is_file()
    assert (root / ".clinerules/00-supervised-project.md").is_file()
    assert (root / ".roo/rules/00-supervised-project.md").is_file()
    entry = registry.find(root)
    assert entry is not None
    assert entry.activation_state == "installed_inactive"
    assert {item["adapter_id"] for item in entry.installed_adapters} == set(adapter_ids)
    with pytest.raises(SupervisedError) as ambiguous:
        HookProcessor(registry=registry).manual_resume(
            root, adapter_id=None, session_id="manual", now=NOW
        )
    assert ambiguous.value.code == "adapter_selection_ambiguous"

    contracts = adapter_contracts()
    for adapter_id in adapter_ids:
        for asset in contracts[adapter_id].install_assets:
            expected = (resource_root() / asset.package_source).read_bytes().replace(
                b"\r\n", b"\n"
            )
            assert bundle.files[asset.project_source] == expected


def test_codex_probe_hook_recovery_and_stop_reentry_are_bounded(tmp_path: Path) -> None:
    root, bundle, registry = install(tmp_path, ["codex"])
    write_monitor(root, bundle.controller_manifest_hash)
    processor = HookProcessor(registry=registry)
    event = {
        "cwd": str(root),
        "session_id": "session-1",
        "hook_event_name": "SessionStart",
        "source": "startup",
    }

    inactive = processor.handle("codex", event, now=NOW)
    assert "not active_verified" in inactive["systemMessage"]
    report = AdapterProbeManager(root, registry=registry).probe(
        "codex", host_surface="cli", now=NOW
    )
    assert report["activation_state"] == "active_verified"
    assert all(report["capabilities"].values())

    active = processor.handle("codex", event, now=NOW)
    context = active["hookSpecificOutput"]["additionalContext"]
    assert "skills/adapter-project-controller/SKILL.md" in context
    assert "module_uid" not in context

    stop = {
        "cwd": str(root),
        "session_id": "session-1",
        "hook_event_name": "Stop",
        "stop_hook_active": False,
    }
    first = processor.handle("codex", stop, now=NOW)
    assert first["decision"] == "block"
    second = processor.handle("codex", stop, now=NOW)
    assert second == {}

    compact = {**event, "hook_event_name": "PreCompact", "trigger": "auto"}
    assert processor.handle("codex", compact, now=NOW) == {}
    assert (root / ".logs/adapters/codex/checkpoint.json").is_file()

    manual = processor.manual_resume(
        root, adapter_id="codex", session_id="manual", now=NOW
    )
    assert manual["reentry_token"] is None
    assert manual["project_state"] == "active"
    assert "--adapter codex" in manual["recovery_command"]
    inferred = processor.manual_resume(root, adapter_id=None, session_id="manual", now=NOW)
    assert inferred["adapter_id"] == "codex"


def test_probe_states_are_conservative_and_roo_is_always_advisory(tmp_path: Path) -> None:
    native_root, _bundle, native_registry = install(tmp_path / "native", ["codex"])
    inactive = AdapterProbeManager(native_root, registry=native_registry).probe(
        "codex", host_surface="desktop", now=NOW
    )
    assert inactive["activation_state"] == "installed_inactive"
    assert inactive["degradation_reasons"] == ["trust_pending"]

    unknown_root, _bundle, unknown_registry = install(
        tmp_path / "unknown", ["codex"], version=None
    )
    incompatible = AdapterProbeManager(unknown_root, registry=unknown_registry).probe(
        "codex", host_surface="cli", now=NOW
    )
    assert incompatible["activation_state"] == "incompatible"
    assert incompatible["degradation_reasons"] == ["version_unverified"]

    roo_root, _bundle, roo_registry = install(tmp_path / "roo", ["roo-code"])
    degraded = AdapterProbeManager(roo_root, registry=roo_registry).probe(
        "roo-code",
        host_surface="vscode",
        observation=ProbeObservation(detected_host_version="3.22.0"),
        now=NOW,
    )
    assert degraded["activation_state"] == "degraded"
    assert degraded["degradation_reasons"] == ["advisory_only", "product_retired"]
    assert degraded["capabilities"]["stop_interception"] is False


def test_probe_rejects_overclaims_and_detects_installed_drift(tmp_path: Path) -> None:
    cline_root, _bundle, cline_registry = install(tmp_path / "cline", ["cline-sdk"])
    with pytest.raises(SupervisedError) as overclaim:
        AdapterProbeManager(cline_root, registry=cline_registry).probe(
            "cline-sdk",
            host_surface="sdk",
            observation=ProbeObservation(
                detected_host_version="1.0.0",
                hook_loaded=True,
                verified_capabilities={"stop_interception": True},
            ),
            now=NOW,
        )
    assert overclaim.value.code == "adapter_capability_overclaim"

    codex_root, _bundle, codex_registry = install(tmp_path / "drift", ["codex"])
    (codex_root / ".codex/hooks.json").write_text("drift\n", encoding="utf-8")
    drift = AdapterProbeManager(codex_root, registry=codex_registry).probe(
        "codex",
        host_surface="cli",
        observation=ProbeObservation(detected_host_version="0.1.5", hook_loaded=True, evidence_refs=("evidence/probe.json",)),
        now=NOW,
    )
    assert drift["activation_state"] == "incompatible"
    assert drift["degradation_reasons"] == ["installed_file_drift"]


def test_generator_snapshots_are_byte_identical_to_runtime_resources() -> None:
    bundle = ProjectGenerator().generate(
        design([]),
        controller_template=TEMPLATE,
        generated_at="2026-08-06T00:00:00Z",
    )
    for target, source in snapshot_sources().items():
        expected = (resource_root() / source).read_bytes().replace(b"\r\n", b"\n")
        assert bundle.files[target] == expected


def test_probe_observation_is_strict() -> None:
    with pytest.raises(SupervisedError) as unknown:
        ProbeObservation.from_mapping({"unknown": True})
    assert unknown.value.code == "adapter_probe_observation_invalid"

    value = ProbeObservation.from_mapping(
        {
            "detected_host_version": "1.2.3",
            "hook_loaded": True,
            "verified_capabilities": {"startup_context": True},
            "evidence_refs": ["evidence/probe.json"],
        }
    )
    assert value.detected_host_version == "1.2.3"


@pytest.mark.parametrize(
    "value",
    [
        {"detected_host_version": ""},
        {"hook_loaded": "yes"},
        {"verified_capabilities": {"unknown": True}},
        {"verified_capabilities": {"startup_context": "yes"}},
        {"evidence_refs": [""]},
    ],
)
def test_probe_observation_rejects_invalid_field_values(value: dict[str, Any]) -> None:
    with pytest.raises(SupervisedError) as error:
        ProbeObservation.from_mapping(value)
    assert error.value.code == "adapter_probe_observation_invalid"


def test_adapter_catalog_rejects_runtime_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = load_yaml("policies/adapter-baseline.yaml")

    duplicated = copy.deepcopy(baseline)
    duplicated["adapters"].append(copy.deepcopy(duplicated["adapters"][0]))
    monkeypatch.setattr(adapter_catalog_module, "load_yaml", lambda _path: duplicated)
    with pytest.raises(SupervisedError) as duplicate:
        adapter_contracts()
    assert duplicate.value.code == "adapter_catalog_invalid"

    incomplete = copy.deepcopy(baseline)
    del incomplete["adapters"][0]["expected_capabilities"]["startup_context"]
    monkeypatch.setattr(adapter_catalog_module, "load_yaml", lambda _path: incomplete)
    with pytest.raises(SupervisedError) as capability:
        adapter_contracts()
    assert capability.value.code == "adapter_catalog_invalid"

    missing = copy.deepcopy(baseline)
    missing["adapters"].pop()
    monkeypatch.setattr(adapter_catalog_module, "load_yaml", lambda _path: missing)
    with pytest.raises(SupervisedError) as identities:
        adapter_contracts()
    assert identities.value.code == "adapter_catalog_invalid"

    monkeypatch.setattr(adapter_catalog_module, "load_yaml", lambda _path: baseline)
    with pytest.raises(SupervisedError) as unknown:
        adapter_contract("not-real")
    assert unknown.value.code == "adapter_unknown"


def test_builtin_planner_and_version_detection_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, bundle = materialized_project(
        tmp_path,
        [{"adapter_id": "codex", "required": True,
          "required_capabilities": ["project_discovery", "startup_context"]}],
    )
    contract = adapter_contract("codex")
    planner = BuiltinAdapterPlanner(contract, version_detector=lambda _contract: "1.2.3")

    with pytest.raises(SupervisedError) as mismatch:
        planner.plan(root, {"adapter_id": "claude-code"})
    assert mismatch.value.code == "adapter_declaration_invalid"

    escaped_asset = AdapterAsset(
        package_source=contract.install_assets[0].package_source,
        project_source=contract.install_assets[0].project_source,
        target="../outside.json",
        category=contract.install_assets[0].category,
    )
    escaped = replace(contract, install_assets=(escaped_asset,))
    with pytest.raises(SupervisedError) as target:
        BuiltinAdapterPlanner(escaped).plan(root, {"adapter_id": "codex"})
    assert target.value.code == "adapter_target_invalid"

    source = root / contract.install_assets[0].project_source
    source.unlink()
    with pytest.raises(SupervisedError) as missing:
        planner.plan(root, {"adapter_id": "codex"})
    assert missing.value.code == "adapter_source_missing"
    source.write_bytes(bundle.files[contract.install_assets[0].project_source])

    monkeypatch.setattr(shutil, "which", lambda _command: "codex.exe")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=["codex.exe"], returncode=0, stdout="codex-cli 2.4.1\n", stderr=""
        ),
    )
    assert adapter_planners_module.detect_host_version(contract) == "2.4.1"

    def unavailable(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("unavailable")

    monkeypatch.setattr(subprocess, "run", unavailable)
    assert adapter_planners_module.detect_host_version(contract) is None
    monkeypatch.setattr(shutil, "which", lambda _command: None)
    assert adapter_planners_module.detect_host_version(contract) is None


def test_probe_disabled_conflict_and_required_capability_states(tmp_path: Path) -> None:
    disabled_root, _bundle, disabled_registry = install(tmp_path / "disabled", ["codex"])
    disabled_registry.set_activation_state(disabled_root, "disabled", now=NOW)
    disabled = AdapterProbeManager(disabled_root, registry=disabled_registry).probe(
        "codex",
        host_surface="cli",
        observation=ProbeObservation(detected_host_version="0.1.5", hook_loaded=True, evidence_refs=("evidence/probe.json",)),
        now=NOW,
    )
    assert disabled["activation_state"] == "disabled"
    assert disabled["probe"]["result"] == "not_run"
    disabled_entry = disabled_registry.find(disabled_root)
    assert disabled_entry is not None
    assert disabled_entry.activation_state == "disabled"

    conflict_root, _bundle, conflict_registry = install(tmp_path / "conflict", ["codex"])
    HookAuditStore(conflict_root, "codex").append(
        {"host_version": "1.0.0"},
        event_name="SessionStart",
        session_id="version-conflict",
        observed_at="2026-08-06T00:00:00Z",
    )
    conflict = AdapterProbeManager(conflict_root, registry=conflict_registry).probe(
        "codex",
        host_surface="cli",
        observation=ProbeObservation(detected_host_version="2.0.0", hook_loaded=True),
        now=NOW,
    )
    assert conflict["activation_state"] == "incompatible"
    assert conflict["degradation_reasons"] == ["host_version_changed"]
    assert conflict["probe"]["evidence_refs"] == [".logs/adapters/codex/events.jsonl"]

    declaration = {
        "adapter_id": "codex",
        "required": True,
        "required_capabilities": ["startup_context"],
    }
    required_root, _bundle, required_registry = install(
        tmp_path / "required", [declaration]
    )
    required = AdapterProbeManager(required_root, registry=required_registry).probe(
        "codex",
        host_surface="cli",
        observation=ProbeObservation(
            detected_host_version="0.1.5",
            hook_loaded=True,
            verified_capabilities={"startup_context": False},
        ),
        now=NOW,
    )
    assert required["activation_state"] == "incompatible"
    assert required["degradation_reasons"] == [
        "required_capability_missing_startup_context"
    ]

    scoped_root, _bundle, scoped_registry = install(tmp_path / "scoped", ["codex"])
    HookAuditStore(scoped_root, "codex").append(
        {"host_version": "1.0.0"},
        event_name="SessionStart",
        session_id="before-install",
        observed_at="2026-08-05T00:00:00Z",
    )
    scoped = AdapterProbeManager(scoped_root, registry=scoped_registry).probe(
        "codex", host_surface="cli", now=NOW
    )
    assert scoped["activation_state"] == "installed_inactive"
    assert scoped["degradation_reasons"] == ["trust_pending"]


def test_probe_rejects_bad_binding_inputs_and_aggregates_all_adapters(
    tmp_path: Path,
) -> None:
    root, _bundle, registry = install(tmp_path / "single", ["codex"])
    manager = AdapterProbeManager(root, registry=registry)
    with pytest.raises(SupervisedError) as surface:
        manager.probe("codex", host_surface="sdk", now=NOW)
    assert surface.value.code == "adapter_surface_invalid"
    with pytest.raises(SupervisedError) as missing_adapter:
        manager.probe("claude-code", host_surface="cli", now=NOW)
    assert missing_adapter.value.code == "adapter_not_installed"
    with pytest.raises(SupervisedError) as clock:
        manager.probe("codex", host_surface="cli", now=datetime(2026, 8, 6))
    assert clock.value.code == "clock_timezone_missing"

    unregistered = tmp_path / "unregistered"
    unregistered.mkdir()
    with pytest.raises(SupervisedError) as project:
        AdapterProbeManager(unregistered, registry=registry).probe(
            "codex", host_surface="cli", now=NOW
        )
    assert project.value.code == "project_not_registered"

    (root / ".codex/hooks.json").unlink()
    missing_file = manager.probe(
        "codex",
        host_surface="cli",
        observation=ProbeObservation(detected_host_version="0.1.5", hook_loaded=True, evidence_refs=("evidence/probe.json",)),
        now=NOW,
    )
    assert missing_file["degradation_reasons"] == ["installed_file_drift"]

    audit = HookAuditStore(root, "codex")
    audit.path.write_text("not-json\n", encoding="utf-8")
    with pytest.raises(SupervisedError) as audit_error:
        manager.probe("codex", host_surface="cli", now=NOW)
    assert audit_error.value.code == "adapter_audit_invalid"

    multi_root, _bundle, multi_registry = install(
        tmp_path / "multi", ["codex", "roo-code"]
    )
    multi_manager = AdapterProbeManager(multi_root, registry=multi_registry)
    codex = multi_manager.probe(
        "codex",
        host_surface="cli",
        observation=ProbeObservation(detected_host_version="0.1.5", hook_loaded=True, evidence_refs=("evidence/probe.json",)),
        now=NOW,
    )
    assert codex["activation_state"] == "active_verified"
    multi_entry = multi_registry.find(multi_root)
    assert multi_entry is not None
    assert multi_entry.activation_state == "installed_inactive"

    invalid_report = adapter_log_root(multi_root, "roo-code") / "capability-report.json"
    invalid_report.parent.mkdir(parents=True, exist_ok=True)
    invalid_report.write_text("{}", encoding="utf-8")
    with pytest.raises(SupervisedError) as aggregate:
        multi_manager.probe(
            "codex",
            host_surface="cli",
            observation=ProbeObservation(detected_host_version="0.1.5", hook_loaded=True, evidence_refs=("evidence/probe.json",)),
            now=NOW,
        )
    assert aggregate.value.code == "adapter_capability_report_invalid"


def test_hook_aliases_advisory_routing_and_fail_closed_results(tmp_path: Path) -> None:
    cline_root, cline_bundle, cline_registry = install(tmp_path / "cline", ["cline-sdk"])
    write_monitor(cline_root, cline_bundle.controller_manifest_hash)
    cline = HookProcessor(registry=cline_registry)
    start = {
        "workspaceRoots": [str(cline_root)],
        "taskId": "task-1",
        "hookName": "TaskStart",
        "clineVersion": "0.1.5",
    }
    assert cline.handle("cline-sdk", start, now=NOW)["action"] == "allow"
    report = AdapterProbeManager(cline_root, registry=cline_registry).probe(
        "cline-sdk", host_surface="sdk", now=NOW
    )
    assert report["detected_host_version"] == "0.1.5"
    active_start = cline.handle("cline-sdk", start, now=NOW)
    assert "additional_context" in active_start

    stop = {
        "cwd": str(cline_root),
        "task_id": "task-1",
        "event_name": "Stop",
    }
    assert cline.handle("cline-sdk", stop, now=NOW)["action"] == "continue"
    guarded_stop = {
        **stop,
        "task_id": "task-2",
        "stop_hook_active": True,
    }
    assert cline.handle("cline-sdk", guarded_stop, now=NOW) == {
        "action": "allow",
        "reason": "reentry_already_used",
    }

    upgraded_start = {**start, "clineVersion": "0.1.7"}
    invalidated = cline.handle(
        "cline-sdk", upgraded_start, now=NOW + timedelta(seconds=1)
    )
    assert invalidated["action"] == "allow"
    assert "Host version changed" in invalidated["reason"]
    report_path = adapter_log_root(cline_root, "cline-sdk") / "capability-report.json"
    invalidated_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert invalidated_report["activation_state"] == "incompatible"
    assert invalidated_report["probe"]["result"] == "failed"
    assert "host_version_changed" in invalidated_report["degradation_reasons"]
    registry_entry = cline_registry.find(cline_root)
    assert registry_entry is not None
    assert registry_entry.activation_state == "incompatible"
    no_version = cline.handle(
        "cline-sdk",
        {key: value for key, value in start.items() if key != "clineVersion"},
        now=NOW + timedelta(seconds=2),
    )
    assert no_version["action"] == "allow"
    assert "not active_verified" in no_version["reason"]
    repaired_report = AdapterProbeManager(cline_root, registry=cline_registry).probe(
        "cline-sdk", host_surface="sdk", now=NOW + timedelta(seconds=3)
    )
    assert repaired_report["detected_host_version"] == "0.1.7"
    assert repaired_report["activation_state"] == "active_verified"
    assert "additional_context" in cline.handle(
        "cline-sdk",
        {**start, "clineVersion": "0.1.7"},
        now=NOW + timedelta(seconds=4),
    )

    roo_root, _bundle, roo_registry = install(tmp_path / "roo", ["roo-code"])
    advisory = HookProcessor(registry=roo_registry).handle(
        "roo-code",
        {"cwd": str(roo_root), "runId": "run-1", "event_name": "run_start"},
        now=NOW,
    )
    assert advisory == {"action": "allow", "reason": "advisory_rules_bridge"}

    with pytest.raises(SupervisedError) as not_installed:
        cline.handle(
            "codex",
            {"cwd": str(cline_root), "session_id": "x", "hook_event_name": "SessionStart"},
            now=NOW,
        )
    assert not_installed.value.code == "adapter_not_installed"
    with pytest.raises(SupervisedError) as event:
        cline.handle("cline-sdk", {"cwd": str(cline_root)}, now=NOW)
    assert event.value.code == "hook_event_invalid"
    with pytest.raises(SupervisedError) as location:
        cline.handle(
            "cline-sdk",
            {"session_id": "x", "hook_event_name": "SessionStart"},
            now=NOW,
        )
    assert location.value.code == "hook_project_unknown"
    with pytest.raises(SupervisedError) as clock:
        cline.handle("cline-sdk", start, now=datetime(2026, 8, 6))
    assert clock.value.code == "clock_timezone_missing"


def test_hook_blocks_manifest_monitor_and_capability_drift(tmp_path: Path) -> None:
    mismatch_root, _bundle, mismatch_registry = install(tmp_path / "monitor", ["codex"])
    write_monitor(mismatch_root, "b" * 64)
    AdapterProbeManager(mismatch_root, registry=mismatch_registry).probe(
        "codex",
        host_surface="cli",
        observation=ProbeObservation(detected_host_version="0.1.5", hook_loaded=True, evidence_refs=("evidence/probe.json",)),
        now=NOW,
    )
    mismatch = HookProcessor(registry=mismatch_registry).handle(
        "codex",
        {
            "cwd": str(mismatch_root),
            "session_id": "monitor",
            "hook_event_name": "SessionStart",
        },
        now=NOW,
    )
    assert mismatch == {"decision": "block", "reason": "controller_integrity_mismatch"}
    (mismatch_root / ".codex/hooks.json").write_text("drift", encoding="utf-8")
    with pytest.raises(SupervisedError) as install_drift:
        HookProcessor(registry=mismatch_registry).handle(
            "codex",
            {
                "cwd": str(mismatch_root),
                "session_id": "monitor",
                "hook_event_name": "SessionStart",
            },
            now=NOW,
        )
    assert install_drift.value.code == "adapter_installation_drift"

    declaration = {
        "adapter_id": "codex",
        "required": True,
        "required_capabilities": ["startup_context"],
    }
    cap_root, cap_bundle, cap_registry = install(tmp_path / "capability", [declaration])
    write_monitor(cap_root, cap_bundle.controller_manifest_hash)
    report = AdapterProbeManager(cap_root, registry=cap_registry).probe(
        "codex",
        host_surface="cli",
        observation=ProbeObservation(detected_host_version="0.1.5", hook_loaded=True, evidence_refs=("evidence/probe.json",)),
        now=NOW,
    )
    report["capabilities"]["startup_context"] = False
    report["capability_digest"] = hashlib.sha256(
        canonical_bytes(report["capabilities"])
    ).hexdigest()
    report_path = adapter_log_root(cap_root, "codex") / "capability-report.json"
    report_path.write_bytes(stable_json_bytes(report))
    blocked = HookProcessor(registry=cap_registry).handle(
        "codex",
        {"cwd": str(cap_root), "session_id": "cap", "hook_event_name": "SessionStart"},
        now=NOW,
    )
    assert blocked == {"decision": "block", "reason": "required_capability_missing"}

    report["capability_digest"] = "f" * 64
    report_path.write_bytes(stable_json_bytes(report))
    with pytest.raises(SupervisedError) as report_binding:
        HookProcessor(registry=cap_registry).handle(
            "codex",
            {"cwd": str(cap_root), "session_id": "cap", "hook_event_name": "SessionStart"},
            now=NOW,
        )
    assert report_binding.value.code == "adapter_capability_report_mismatch"

    report_path.write_text("{}", encoding="utf-8")
    with pytest.raises(SupervisedError) as invalid_report:
        HookProcessor(registry=cap_registry).handle(
            "codex",
            {"cwd": str(cap_root), "session_id": "cap", "hook_event_name": "SessionStart"},
            now=NOW,
        )
    assert invalid_report.value.code == "adapter_capability_report_invalid"

    (cap_root / "controller_manifest.json").write_text("not-json", encoding="utf-8")
    with pytest.raises(SupervisedError) as manifest:
        HookProcessor(registry=cap_registry).handle(
            "codex",
            {"cwd": str(cap_root), "session_id": "cap", "hook_event_name": "SessionStart"},
            now=NOW,
        )
    assert manifest.value.code == "controller_manifest_invalid"

    no_monitor_root, _bundle, no_monitor_registry = install(
        tmp_path / "no-monitor", ["codex"]
    )
    AdapterProbeManager(no_monitor_root, registry=no_monitor_registry).probe(
        "codex",
        host_surface="cli",
        observation=ProbeObservation(detected_host_version="0.1.5", hook_loaded=True, evidence_refs=("evidence/probe.json",)),
        now=NOW,
    )
    with pytest.raises(SupervisedError) as monitor:
        HookProcessor(registry=no_monitor_registry).handle(
            "codex",
            {
                "cwd": str(no_monitor_root),
                "session_id": "missing",
                "hook_event_name": "SessionStart",
            },
            now=NOW,
        )
    assert monitor.value.code == "monitor_missing"


def test_local_adapter_stores_reject_corruption_and_expire_reentry(tmp_path: Path) -> None:
    audit = HookAuditStore(tmp_path, "codex")
    audit.append(
        {"hook_event_name": "SessionStart", "secret": "must-not-be-stored"},
        event_name="SessionStart",
        session_id="audit",
        observed_at="2026-08-06T00:00:00Z",
    )
    assert "must-not-be-stored" not in audit.path.read_text(encoding="utf-8")
    assert audit.read()[0]["event_name"] == "SessionStart"
    audit.path.write_text("{}\n", encoding="utf-8")
    with pytest.raises(SupervisedError) as invalid_audit:
        audit.read()
    assert invalid_audit.value.code == "adapter_audit_invalid"

    reentry = ReentryStore(tmp_path, "codex")
    with pytest.raises(SupervisedError) as expiry:
        reentry.issue(
            project_uid=PROJECT_UID,
            workspace_instance_id=WORKSPACE_UID,
            session_id="session",
            hook_event="Stop",
            monitor_revision=1,
            expires_at="invalid",
            now=NOW,
        )
    assert expiry.value.code == "reentry_expiry_invalid"
    with pytest.raises(SupervisedError) as timezone_error:
        reentry.issue(
            project_uid=PROJECT_UID,
            workspace_instance_id=WORKSPACE_UID,
            session_id="session",
            hook_event="Stop",
            monitor_revision=1,
            expires_at="2026-08-06T00:05:00",
            now=NOW,
        )
    assert timezone_error.value.code == "reentry_expiry_invalid"

    first = reentry.issue(
        project_uid=PROJECT_UID,
        workspace_instance_id=WORKSPACE_UID,
        session_id="session",
        hook_event="Stop",
        monitor_revision=1,
        expires_at=(NOW + timedelta(minutes=1)).isoformat(),
        now=NOW,
    )
    second = reentry.issue(
        project_uid=PROJECT_UID,
        workspace_instance_id=WORKSPACE_UID,
        session_id="session",
        hook_event="Stop",
        monitor_revision=1,
        expires_at=(NOW + timedelta(minutes=3)).isoformat(),
        now=NOW + timedelta(minutes=2),
    )
    assert first is not None and second is not None and first != second

    reentry.path.write_text('{"records":"invalid"}', encoding="utf-8")
    with pytest.raises(SupervisedError) as invalid_reentry:
        reentry.issue(
            project_uid=PROJECT_UID,
            workspace_instance_id=WORKSPACE_UID,
            session_id="session",
            hook_event="Stop",
            monitor_revision=1,
            expires_at=(NOW + timedelta(minutes=3)).isoformat(),
            now=NOW,
        )
    assert invalid_reentry.value.code == "adapter_reentry_invalid"


def test_generated_host_configs_are_valid_json() -> None:
    for relative in (
        "adapters/codex/hooks.json",
        "adapters/claude-code/settings.json",
        "adapters/cline-sdk/package.json",
    ):
        value = json.loads((resource_root() / relative).read_text(encoding="utf-8"))
        assert isinstance(value, dict)


def test_probe_rejects_unknown_version_without_evidence_b05(tmp_path: Path) -> None:
    """B-05: forged observations cannot reach active_verified.

    A caller-supplied unknown host version outside the adapter's declared
    tested range fails closed even when every capability boolean is true;
    in-range versions still require host-produced evidence references.
    """
    root, _bundle, registry = install(
        tmp_path / "project",
        [{"adapter_id": "claude-code", "required": True,
          "required_capabilities": ["project_discovery", "startup_context"]}],
    )
    manager = AdapterProbeManager(root, registry=registry)

    # 1. Unknown version 999.0 + no evidence -> incompatible (out of range)
    forged = AdapterProbeManager(root, registry=registry).probe(
        "claude-code",
        host_surface="desktop",
        observation=ProbeObservation(
            detected_host_version="999.0",
            hook_loaded=True,
            verified_capabilities={key: True for key in [
                "project_discovery", "startup_context", "stop_interception",
                "auto_continue", "pre_compact_checkpoint", "post_compact_recovery",
                "tool_pre_guard", "tool_post_observe", "session_end_observe"
            ]},
        ),
        now=NOW,
    )
    assert forged["activation_state"] == "incompatible"
    assert "host_version_out_of_range" in forged["degradation_reasons"]

    # 2. In-range version but no evidence -> installed_inactive (evidence_missing)
    no_evidence = manager.probe(
        "claude-code",
        host_surface="desktop",
        observation=ProbeObservation(
            detected_host_version="0.1.5",
            hook_loaded=True,
            verified_capabilities={key: True for key in [
                "project_discovery", "startup_context", "stop_interception",
                "auto_continue", "pre_compact_checkpoint", "post_compact_recovery",
                "tool_pre_guard", "tool_post_observe", "session_end_observe"
            ]},
        ),
        now=NOW,
    )
    assert no_evidence["activation_state"] == "installed_inactive"
    assert "evidence_missing" in no_evidence["degradation_reasons"]

    # 3. In-range version with evidence -> active_verified
    verified = manager.probe(
        "claude-code",
        host_surface="desktop",
        observation=ProbeObservation(
            detected_host_version="0.1.5",
            hook_loaded=True,
            verified_capabilities={key: True for key in [
                "project_discovery", "startup_context", "stop_interception",
                "auto_continue", "pre_compact_checkpoint", "post_compact_recovery",
                "tool_pre_guard", "tool_post_observe", "session_end_observe"
            ]},
            evidence_refs=("evidence/host-probe.json",),
        ),
        now=NOW,
    )
    assert verified["activation_state"] == "active_verified"


def test_probe_keeps_timestamped_history_p5(tmp_path: Path) -> None:
    """P5: a later probe must not erase the audit trail of earlier ones."""
    root, _bundle, registry = install(tmp_path / "project", ["codex"])
    manager = AdapterProbeManager(root, registry=registry)
    log_root = adapter_log_root(root, "codex")

    first = manager.probe(
        "codex",
        host_surface="cli",
        observation=ProbeObservation(
            detected_host_version="0.1.5",
            hook_loaded=True,
            verified_capabilities={"project_discovery": True, "startup_context": True},
            evidence_refs=("evidence/host-probe.json",),
        ),
        now=NOW,
    )
    assert first["activation_state"] == "active_verified"

    second = manager.probe(
        "codex",
        host_surface="cli",
        observation=ProbeObservation(detected_host_version="999.0", hook_loaded=True),
        now=NOW + timedelta(seconds=1),
    )
    assert second["activation_state"] == "incompatible"

    # Current report reflects the latest probe; history keeps earlier ones.
    current = log_root / "capability-report.json"
    history = sorted(log_root.glob("capability-report-*.json"))
    assert current.is_file()
    assert len(history) >= 2
    assert any("active_verified" in path.read_text(encoding="utf-8") for path in history)
    assert "active_verified" not in current.read_text(encoding="utf-8")

    # Audit log carries every probe line; the last is the out-of-range verdict.
    audit = (log_root / "probe-audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(audit) >= 2
    assert "active_verified" in audit[0]
    assert "host_version_out_of_range" in audit[-1]
