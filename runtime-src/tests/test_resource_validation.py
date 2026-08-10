from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import ValidationError

from supervised_project import __version__, cli
from supervised_project.resources import load_yaml, resource_root
from supervised_project.resources.validation import validate_instance, validate_resource_set

FIXTURES = Path(__file__).parent / "fixtures" / "valid"


@pytest.mark.parametrize(
    ("fixture_name", "schema_name"),
    [
        ("monitor.yaml", "monitor.schema.json"),
        ("ledger-event.yaml", "ledger-event.schema.json"),
        ("transaction.yaml", "transaction.schema.json"),
        ("adapter-capability.yaml", "adapter-capability.schema.json"),
        ("approval-record.yaml", "approval-record.schema.json"),
        ("attestation.yaml", "attestation.schema.json"),
        ("guard-result.yaml", "guard-result.schema.json"),
    ],
)
def test_valid_instance_fixtures(fixture_name: str, schema_name: str) -> None:
    instance = _load_fixture(fixture_name)
    validate_instance(instance, f"schemas/{schema_name}")


def test_complete_resource_set_validates() -> None:
    report = validate_resource_set()

    assert report["status"] == "ok"
    assert report["validated_count"] == 25
    assert len(report["resources"]) == 25


def test_cli_reports_human_and_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["resources", "validate"]) == 0
    assert capsys.readouterr().out == "validated 25 protocol resources\n"

    assert cli.main(["resources", "validate", "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "ok"
    assert report["validated_count"] == 25


def test_cli_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--version"])

    assert exc_info.value.code == 0
    assert capsys.readouterr().out == __version__ + "\n"


def test_active_verified_requires_known_host_and_passed_probe() -> None:
    report = _load_fixture("adapter-capability.yaml")
    report["detected_host_version"] = None
    report["probe"]["result"] = "indeterminate"

    with pytest.raises(ValidationError):
        validate_instance(report, "schemas/adapter-capability.schema.json")


def test_adapter_identity_controls_assurance_mapping() -> None:
    report = _load_fixture("adapter-capability.yaml")
    report["adapter_id"] = "cline-sdk"
    report["host_family"] = "cline"
    report["integration_mode"] = "sdk_plugin"

    with pytest.raises(ValidationError):
        validate_instance(report, "schemas/adapter-capability.schema.json")


def test_no_safe_alternative_cannot_be_attested_by_remote_monitor() -> None:
    attestation = _load_fixture("attestation.yaml")
    attestation["attestor"]["role"] = "remote_monitor"

    with pytest.raises(ValidationError):
        validate_instance(attestation, "schemas/attestation.schema.json")


def test_explicit_approval_is_single_use_and_non_reusable() -> None:
    approval = _load_fixture("approval-record.yaml")
    approval["max_uses"] = 2
    approval["reusable"] = True

    with pytest.raises(ValidationError):
        validate_instance(approval, "schemas/approval-record.schema.json")


def test_committed_transaction_requires_both_writes() -> None:
    transaction = _load_fixture("transaction.yaml")
    transaction["ledger_append"]["applied"] = False

    with pytest.raises(ValidationError):
        validate_instance(transaction, "schemas/transaction.schema.json")


def test_blocked_monitor_requires_context_and_a_blocker() -> None:
    monitor = _load_fixture("monitor.yaml")
    monitor["state"] = "blocked"
    monitor["state_reason_code"] = "missing_information"

    with pytest.raises(ValidationError):
        validate_instance(monitor, "schemas/monitor.schema.json")


def test_event_action_is_scoped_by_event_type() -> None:
    event = _load_fixture("ledger-event.yaml")
    event["event_type"] = "blocker_event"
    event["action"] = "install"

    with pytest.raises(ValidationError):
        validate_instance(event, "schemas/ledger-event.schema.json")


def test_extension_event_action_is_allowed_without_extending_event_type() -> None:
    event = _load_fixture("ledger-event.yaml")
    event["event_type"] = "blocker_event"
    event["action"] = "x-example-escalate"
    event["state_before"] = None
    event["state_after"] = None
    event["transition_reason_code"] = None

    validate_instance(event, "schemas/ledger-event.schema.json")


def test_packaged_resource_root_and_yaml_loader() -> None:
    assert resource_root().is_dir()
    assert load_yaml("policies/event-catalog.yaml")["catalog_version"] == "0.1.0"


def _load_fixture(name: str) -> dict[str, object]:
    value = load_yaml_from_path(FIXTURES / name)
    return copy.deepcopy(value)


def load_yaml_from_path(path: Path) -> dict[str, object]:
    import yaml

    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value
