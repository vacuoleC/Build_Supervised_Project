from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).parents[1]
RESOURCE_ROOT = ROOT / "src" / "supervised_project" / "resources"


def test_project_and_work_state_catalogs_are_closed() -> None:
    event_catalog = _yaml(RESOURCE_ROOT / "policies" / "event-catalog.yaml")
    state_policy = _yaml(RESOURCE_ROOT / "policies" / "state-transitions.yaml")
    work_policy = _yaml(RESOURCE_ROOT / "policies" / "work-item-lifecycle.yaml")

    assert event_catalog["project_states"] == state_policy["states"]
    assert event_catalog["work_item_base_states"] == work_policy["base_states"]
    assert len(event_catalog["state_reason_groups"]) == 8
    assert len(event_catalog["transition_reason_codes"]) == 16


def test_transition_table_references_only_catalogued_reasons_and_guards() -> None:
    event_catalog = _yaml(RESOURCE_ROOT / "policies" / "event-catalog.yaml")
    state_policy = _yaml(RESOURCE_ROOT / "policies" / "state-transitions.yaml")
    guard_catalog = _yaml(RESOURCE_ROOT / "policies" / "guard-registry.yaml")
    guard_by_id = {entry["id"]: entry for entry in guard_catalog["guards"]}
    reason_codes = set(event_catalog["transition_reason_codes"])

    transition_ids = [entry["id"] for entry in state_policy["transitions"]]
    assert len(transition_ids) == len(set(transition_ids))

    for transition in state_policy["transitions"]:
        assert set(transition["transition_reason_codes"]) <= reason_codes
        assert transition["from"] != "any"
        for guard_ref in transition["guards"]:
            registered = guard_by_id[guard_ref["id"]]
            assert registered["kind"] == guard_ref["kind"]


def test_work_item_policy_references_only_registered_guards() -> None:
    work_policy = _yaml(RESOURCE_ROOT / "policies" / "work-item-lifecycle.yaml")
    guard_catalog = _yaml(RESOURCE_ROOT / "policies" / "guard-registry.yaml")
    known_guard_ids = {entry["id"] for entry in guard_catalog["guards"]}

    for type_policy in work_policy["type_policies"].values():
        for transition in type_policy["transitions"]:
            assert set(transition["guards"]) <= known_guard_ids


def test_terminal_project_states_have_no_outgoing_edges() -> None:
    state_policy = _yaml(RESOURCE_ROOT / "policies" / "state-transitions.yaml")
    outgoing_sources = {entry["from"] for entry in state_policy["transitions"]}

    assert outgoing_sources.isdisjoint(state_policy["terminal_states"])
    assert state_policy["failsafe"]["is_transition"] is False
    assert state_policy["failsafe"]["effective_state"] == "blocked"


def test_cancellation_uses_cancelling_instead_of_direct_terminal_edges() -> None:
    state_policy = _yaml(RESOURCE_ROOT / "policies" / "state-transitions.yaml")
    edges = {(entry["from"], entry["to"]) for entry in state_policy["transitions"]}
    cancellable = {"ready", "active", "active_remote", "review", "paused", "blocked", "failed"}

    assert {(source, "cancelling") for source in cancellable} <= edges
    assert ("cancelling", "cancelled") in edges
    assert not any(target == "cancelled" and source != "cancelling" for source, target in edges)


def test_ledger_event_and_action_schema_matches_event_catalog() -> None:
    catalog = _yaml(RESOURCE_ROOT / "policies" / "event-catalog.yaml")
    ledger_schema = _json(RESOURCE_ROOT / "schemas" / "ledger-event.schema.json")
    event_types = [entry["event_type"] for entry in catalog["event_types"]]

    assert len(event_types) == 21
    assert len(event_types) == len(set(event_types))
    assert event_types == ledger_schema["$defs"]["event_type"]["enum"]
    assert "git_binding_event" not in event_types

    action_definitions = {
        "project_initialized": "action_initialize",
        "project_state_transition": "action_transition",
        "project_state_update": "action_state_update",
        "work_item_event": "action_work_item",
        "blocker_event": "action_blocker",
        "remote_job_event": "action_remote_job",
        "review_event": "action_review",
        "approval_event": "action_approval",
        "directive_record": "action_directive",
        "attestation_event": "action_attestation",
        "guard_evaluation": "action_guard",
        "budget_event": "action_budget",
        "expenditure_event": "action_expenditure",
        "change_request_event": "action_change_request",
        "controller_generation": "action_controller_generation",
        "controller_integrity_event": "action_integrity",
        "installation_event": "action_installation",
        "recovery_event": "action_recovery",
        "cancellation_event": "action_cancellation",
        "evidence_event": "action_evidence",
        "ledger_correction": "action_correction",
    }
    for entry in catalog["event_types"]:
        definition = ledger_schema["$defs"][action_definitions[entry["event_type"]]]["oneOf"][0]
        schema_actions = definition.get(
            "enum", [definition["const"]] if "const" in definition else []
        )
        assert entry["actions"] == schema_actions


def test_adapter_matrix_has_four_families_and_five_logical_adapters() -> None:
    matrix = _yaml(ROOT / "spec" / "adapter-capabilities.yaml")
    adapters = matrix["adapters"]
    assurance = {entry["adapter_id"]: entry["assurance_class"] for entry in adapters}

    assert matrix["scope"] == {
        "host_families": 4,
        "logical_adapters": 5,
        "ship_all_in_v0_1": True,
    }
    assert {entry["host_family"] for entry in adapters} == {"codex", "claude-code", "cline", "roo"}
    assert assurance == {
        "codex": "native_enforced",
        "claude-code": "native_enforced",
        "cline-sdk": "guarded",
        "cline-ide": "advisory",
        "roo-code": "advisory",
    }


def test_packaged_adapter_baseline_tracks_frozen_spec() -> None:
    matrix = _yaml(ROOT / "spec" / "adapter-capabilities.yaml")
    baseline = _yaml(RESOURCE_ROOT / "policies" / "adapter-baseline.yaml")
    expected = {
        entry["adapter_id"]: {
            "assurance_class": entry["assurance_class"],
            "expected_capabilities": entry["expected_capabilities"],
        }
        for entry in matrix["adapters"]
    }
    packaged = {
        entry["adapter_id"]: {
            "assurance_class": entry["assurance_class"],
            "expected_capabilities": entry["expected_capabilities"],
        }
        for entry in baseline["adapters"]
    }

    assert packaged == expected


def test_adapter_capabilities_are_schema_authoritative_without_count_promise() -> None:
    matrix_path = ROOT / "spec" / "adapter-capabilities.yaml"
    matrix = _yaml(matrix_path)
    capability_schema = _json(RESOURCE_ROOT / "schemas" / "adapter-capability.schema.json")
    schema_keys = set(capability_schema["properties"]["capabilities"]["required"])

    assert set(matrix["capability_keys"]) == schema_keys
    assert matrix["runtime_report_rule"]["formal_schema"].endswith("adapter-capability.schema.json")
    assert matrix["runtime_report_rule"]["capability_vector_is_normative_for_compatibility"] is True
    text = matrix_path.read_text(encoding="utf-8")
    assert "fixed_field_count" not in text
    assert "capability_field_count" not in text


def test_monitor_and_guard_result_required_sets_are_frozen() -> None:
    monitor_schema = _json(RESOURCE_ROOT / "schemas" / "monitor.schema.json")
    guard_result_schema = _json(RESOURCE_ROOT / "schemas" / "guard-result.schema.json")
    event_catalog = _yaml(RESOURCE_ROOT / "policies" / "event-catalog.yaml")

    assert len(monitor_schema["required"]) == 23
    assert "draft" in monitor_schema["$defs"]["project_state"]["enum"]
    assert "draft" not in monitor_schema["$defs"]["monitor_state"]["enum"]
    catalogued_state_reasons = {
        reason
        for reason_group in (
            *event_catalog["state_reason_groups"].values(),
            *event_catalog["terminal_state_reasons"].values(),
        )
        for reason in reason_group
    }
    assert set(monitor_schema["$defs"]["standard_state_reason_code"]["enum"]) == (
        catalogued_state_reasons
    )
    assert set(guard_result_schema["required"]) == {
        "guard_id",
        "guard_registry_version",
        "kind",
        "result",
        "evaluated_at",
        "evaluator",
        "subject_hash",
        "evidence_refs",
        "details_code",
    }


def test_transaction_paths_match_frozen_project_file_authorities() -> None:
    protocol = _yaml(ROOT / "spec" / "controller-protocol.yaml")
    transaction_schema = _json(RESOURCE_ROOT / "schemas" / "transaction.schema.json")
    properties = transaction_schema["properties"]

    monitor_path, ledger_path = protocol["project_files"]["shared_runtime_truth"]
    assert monitor_path == "monitor.yaml"
    assert ledger_path == protocol["shared_and_local_truth"]["ledger"]["authority"]
    assert properties["monitor_write"]["properties"]["target_path"]["const"] == monitor_path
    assert properties["ledger_append"]["properties"]["target_path"]["const"] == ledger_path

    wal_roots = {
        path for path in protocol["project_files"]["local_high_frequency"] if path.endswith("/wal/")
    }
    assert wal_roots == {".logs/wal/"}
    temporary_path_pattern = properties["monitor_write"]["properties"]["temporary_path"]["pattern"]
    assert temporary_path_pattern.startswith(r"^\.logs/wal/")
    ledger_temporary_path_pattern = properties["ledger_append"]["properties"]["temporary_path"][
        "pattern"
    ]
    assert ledger_temporary_path_pattern.startswith(r"^\.logs/wal/")


def test_meta_skill_and_generated_controller_are_distinct_roles() -> None:
    protocol = _yaml(ROOT / "spec" / "controller-protocol.yaml")

    assert protocol["roles"]["meta_skill"]["kind"] == "factory"
    assert protocol["roles"]["project_controller"]["kind"] == "generated_skill"
    assert protocol["roles"]["project_controller"]["cardinality_per_project"] == "exactly_one"
    assert protocol["work_items"]["represented_as_skills"] is False
    assert "create_module_or_leaf_skills" in protocol["roles"]["project_controller"]["forbidden"]


def test_archived_qa_sources_exist_and_trace_references_resolve() -> None:
    source_dir = ROOT / "design" / "source-qa"
    trace_path = ROOT / "spec" / "traceability.yaml"
    trace = _yaml(trace_path)

    for index in range(1, 11):
        path = source_dir / f"QA{index}.txt"
        assert path.is_file()
        assert path.stat().st_size > 0

    for source_id, source in trace["sources"].items():
        path = (trace_path.parent / source["path"]).resolve()
        assert path.is_relative_to(source_dir.resolve()), source_id
        assert path.is_file(), source_id
        assert path.stat().st_size > 0, source_id

    source_ids = set(trace["sources"])
    for decision in trace["decisions"]:
        referenced_source_ids = {
            reference.split(":", maxsplit=1)[0] for reference in decision["sources"]
        }
        assert referenced_source_ids <= source_ids


def _yaml(path: Path) -> dict[str, Any]:
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value
