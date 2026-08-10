"""Validate packaged schema and policy resources without side effects."""

from __future__ import annotations

from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from supervised_project.resources import load_json, load_yaml

CATALOG_SCHEMA_PAIRS: tuple[tuple[str, str], ...] = (
    ("policies/state-transitions.yaml", "schemas/state-transitions.schema.json"),
    ("policies/work-item-lifecycle.yaml", "schemas/work-item-lifecycle.schema.json"),
    ("policies/guard-registry.yaml", "schemas/guard-registry.schema.json"),
    ("policies/approval-policies.yaml", "schemas/approval-policies.schema.json"),
    ("policies/event-catalog.yaml", "schemas/event-catalog.schema.json"),
    ("policies/adapter-baseline.yaml", "schemas/adapter-baseline.schema.json"),
)


def validate_instance(instance: Any, schema_relative_path: str) -> None:
    """Validate an instance using a packaged Draft 2020-12 JSON Schema."""

    schema = load_json(schema_relative_path)
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(instance)


def validate_resource_set() -> dict[str, object]:
    """Validate every packaged schema and policy catalog."""

    validated: list[str] = []
    standalone_schemas = (
        "schemas/monitor.schema.json",
        "schemas/ledger-event.schema.json",
        "schemas/transaction.schema.json",
        "schemas/adapter-capability.schema.json",
        "schemas/approval-record.schema.json",
        "schemas/attestation.schema.json",
        "schemas/guard-result.schema.json",
        "schemas/controller-manifest.schema.json",
        "schemas/candidate-manifest.schema.json",
        "schemas/candidate-validation.schema.json",
        "schemas/generation-report.schema.json",
        "schemas/hook-recovery.schema.json",
        "schemas/frozen-design.schema.json",
    )
    for schema_path in standalone_schemas:
        Draft202012Validator.check_schema(load_json(schema_path))
        validated.append(schema_path)

    for catalog_path, schema_path in CATALOG_SCHEMA_PAIRS:
        validate_instance(load_yaml(catalog_path), schema_path)
        validated.extend((schema_path, catalog_path))

    return {"status": "ok", "validated_count": len(validated), "resources": validated}
