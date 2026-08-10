"""Execute only versioned, registered guards; never project-provided code."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, cast

from jsonschema import Draft202012Validator, FormatChecker

from supervised_project.errors import SupervisedError
from supervised_project.resources import load_yaml
from supervised_project.resources.validation import validate_instance


@dataclass(frozen=True)
class RuntimeObservation:
    """A deterministic fact produced by trusted runtime code."""

    passed: bool | None
    details_code: str
    evidence_refs: tuple[str, ...] = ()
    actual: Any = None


@dataclass(frozen=True)
class GuardContext:
    """Inputs accepted by the three guard kinds."""

    subject_hash: str
    runtime_observations: Mapping[str, RuntimeObservation]
    validator_results: Mapping[str, Mapping[str, Any]]
    attestations: Mapping[str, Mapping[str, Any]]
    project_uid: str | None = None
    lifecycle_epoch: int | None = None
    subject_type: str | None = None
    subject_uid: str | None = None


class GuardFailure(SupervisedError):
    """A guard failure carrying its policy-mandated effect."""

    def __init__(self, effect: str, result: Mapping[str, Any]) -> None:
        super().__init__(
            "guard_failed",
            f"Guard {result['guard_id']} returned {result['result']}.",
            details={"effect": effect, "guard_result": dict(result)},
        )
        self.effect = effect
        self.result = dict(result)


class GuardEngine:
    """Evaluate runtime, validator, and attestation guards fail-closed."""

    _ATTESTATION_CLAIMS = {
        "G-LOCAL-WORK-REMAINS": "local_work_remains",
        "G-REVIEW-ENTRY-ALLOWED": "review_entry_allowed",
        "G-COMPLETE-ACCEPTANCE": "complete_acceptance_satisfied",
        "G-REWORK-SCOPE-VALID": "rework_scope_valid",
        "G-CANCELLATION-INCOMPLETE": "cancellation_incomplete",
        "G-NO-SAFE-ALTERNATIVE": "no_safe_alternative",
    }

    def __init__(self) -> None:
        catalog = load_yaml("policies/guard-registry.yaml")
        self.registry_version = cast(str, catalog["catalog_version"])
        guards = cast(list[dict[str, Any]], catalog["guards"])
        self._registry = {cast(str, guard["id"]): guard for guard in guards}

    def evaluate(
        self,
        guard_refs: tuple[dict[str, Any], ...],
        context: GuardContext,
        *,
        evaluated_at: str | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Evaluate guards in policy order and stop at the first non-pass."""

        timestamp = evaluated_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        results: list[dict[str, Any]] = []
        for guard_ref in guard_refs:
            guard_id = cast(str, guard_ref["id"])
            registered = self._registry.get(guard_id)
            if registered is None:
                raise SupervisedError(
                    "unknown_guard",
                    f"Guard {guard_id!r} is not registered.",
                    details={"guard_id": guard_id},
                )
            expected_kind = cast(str, registered["kind"])
            if guard_ref.get("kind") != expected_kind:
                raise SupervisedError(
                    "guard_kind_mismatch",
                    f"Guard {guard_id!r} kind does not match the registry.",
                )
            parameters = cast(dict[str, Any], guard_ref.get("parameters", {}))
            parameter_schema = cast(dict[str, Any], registered["parameters_schema"])
            try:
                Draft202012Validator(
                    parameter_schema,
                    format_checker=FormatChecker(),
                ).validate(parameters)
            except Exception as exc:
                raise SupervisedError(
                    "guard_parameters_invalid",
                    f"Guard {guard_id!r} parameters do not satisfy the registry schema.",
                ) from exc

            if expected_kind == "runtime":
                result = self._runtime_result(
                    registered,
                    parameters,
                    context,
                    evaluated_at=timestamp,
                )
            elif expected_kind == "validator":
                result = self._validator_result(
                    registered,
                    context,
                    evaluated_at=timestamp,
                )
            else:
                result = self._attestation_result(
                    registered,
                    context,
                    evaluated_at=timestamp,
                )
            self._validate_evidence_policy(registered, result)
            results.append(result)
            if result["result"] != "pass":
                effect = cast(str, guard_ref.get("on_failure", registered["default_on_failure"]))
                raise GuardFailure(effect, result)
        return tuple(results)

    def _runtime_result(
        self,
        registered: Mapping[str, Any],
        parameters: Mapping[str, Any],
        context: GuardContext,
        *,
        evaluated_at: str,
    ) -> dict[str, Any]:
        guard_id = cast(str, registered["id"])
        observation = context.runtime_observations.get(guard_id)
        if observation is None:
            observation = RuntimeObservation(None, "runtime_fact_missing")
        passed = observation.passed
        if "expected" in parameters and passed is True:
            passed = observation.actual == parameters["expected"]
        result_name = "indeterminate" if passed is None else ("pass" if passed else "fail")
        result = {
            "guard_id": guard_id,
            "guard_registry_version": self.registry_version,
            "kind": "runtime",
            "result": result_name,
            "evaluated_at": evaluated_at,
            "evaluator": {
                "id": "supervised-runtime",
                "implementation": cast(str, registered["evaluator"]),
                "version": "0.1.0",
            },
            "subject_hash": context.subject_hash,
            "evidence_refs": list(observation.evidence_refs),
            "details_code": observation.details_code,
        }
        validate_instance(result, "schemas/guard-result.schema.json")
        return result

    def _validator_result(
        self,
        registered: Mapping[str, Any],
        context: GuardContext,
        *,
        evaluated_at: str,
    ) -> dict[str, Any]:
        guard_id = cast(str, registered["id"])
        supplied = context.validator_results.get(guard_id)
        if supplied is None:
            return self._missing_external_result(
                registered,
                context,
                "validator_result_missing",
                evaluated_at=evaluated_at,
            )
        result = dict(supplied)
        try:
            validate_instance(result, "schemas/guard-result.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "guard_result_invalid",
                f"Validator result for {guard_id} does not satisfy guard-result.schema.json.",
            ) from exc
        self._validate_supplied_binding(result, registered, context)
        return result

    def _attestation_result(
        self,
        registered: Mapping[str, Any],
        context: GuardContext,
        *,
        evaluated_at: str,
    ) -> dict[str, Any]:
        guard_id = cast(str, registered["id"])
        supplied = context.attestations.get(guard_id)
        if supplied is None:
            return self._missing_external_result(
                registered,
                context,
                "attestation_missing",
                evaluated_at=evaluated_at,
            )
        attestation = dict(supplied)
        try:
            validate_instance(attestation, "schemas/attestation.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "attestation_invalid",
                f"Attestation for {guard_id} does not satisfy attestation.schema.json.",
            ) from exc
        if attestation["subject_hash"] != context.subject_hash:
            raise SupervisedError(
                "attestation_subject_mismatch",
                f"Attestation for {guard_id} binds a different subject hash.",
            )
        expected_bindings = {
            "project_uid": context.project_uid,
            "lifecycle_epoch": context.lifecycle_epoch,
            "subject_type": context.subject_type,
            "subject_uid": context.subject_uid,
        }
        mismatched = [
            key
            for key, expected in expected_bindings.items()
            if expected is not None and attestation[key] != expected
        ]
        if mismatched:
            raise SupervisedError(
                "attestation_binding_mismatch",
                f"Attestation for {guard_id} has mismatched project or subject bindings.",
                details={"fields": mismatched},
            )
        expected_claim = self._ATTESTATION_CLAIMS.get(guard_id)
        if expected_claim is None or attestation["claim"] != expected_claim:
            raise SupervisedError(
                "attestation_claim_mismatch",
                f"Attestation claim does not satisfy {guard_id}.",
            )
        evaluation_time = _parse_timestamp(evaluated_at)
        if _parse_timestamp(cast(str, attestation["issued_at"])) > evaluation_time:
            raise SupervisedError(
                "attestation_not_yet_valid",
                f"Attestation for {guard_id} was issued after evaluation time.",
            )
        expires_at = attestation["expires_at"]
        if expires_at is not None and _parse_timestamp(cast(str, expires_at)) <= evaluation_time:
            raise SupervisedError(
                "attestation_expired",
                f"Attestation for {guard_id} has expired.",
            )
        attestor = cast(dict[str, Any], attestation["attestor"])
        result = {
            "guard_id": guard_id,
            "guard_registry_version": self.registry_version,
            "kind": "attestation",
            "result": "pass",
            "evaluated_at": evaluated_at,
            "evaluator": {
                "id": cast(str, attestor["id"]),
                "implementation": cast(str, attestor["implementation"]),
                "version": cast(str, attestor["version"]),
            },
            "subject_hash": context.subject_hash,
            "evidence_refs": list(cast(list[str], attestation["evidence_refs"])),
            "details_code": "attestation_valid",
        }
        validate_instance(result, "schemas/guard-result.schema.json")
        return result

    def _missing_external_result(
        self,
        registered: Mapping[str, Any],
        context: GuardContext,
        details_code: str,
        *,
        evaluated_at: str,
    ) -> dict[str, Any]:
        result = {
            "guard_id": cast(str, registered["id"]),
            "guard_registry_version": self.registry_version,
            "kind": cast(str, registered["kind"]),
            "result": "indeterminate",
            "evaluated_at": evaluated_at,
            "evaluator": {
                "id": "supervised-runtime",
                "implementation": cast(str, registered["evaluator"]),
                "version": "0.1.0",
            },
            "subject_hash": context.subject_hash,
            "evidence_refs": [],
            "details_code": details_code,
        }
        validate_instance(result, "schemas/guard-result.schema.json")
        return result

    def _validate_supplied_binding(
        self,
        result: Mapping[str, Any],
        registered: Mapping[str, Any],
        context: GuardContext,
    ) -> None:
        if result["guard_id"] != registered["id"]:
            raise SupervisedError("guard_result_id_mismatch", "Validator result guard_id mismatch.")
        if result["guard_registry_version"] != self.registry_version:
            raise SupervisedError(
                "guard_registry_version_mismatch",
                "Validator result uses a different guard registry version.",
            )
        if result["kind"] != registered["kind"]:
            raise SupervisedError("guard_result_kind_mismatch", "Validator result kind mismatch.")
        if result["subject_hash"] != context.subject_hash:
            raise SupervisedError(
                "guard_result_subject_mismatch", "Validator subject hash mismatch."
            )

    @staticmethod
    def _validate_evidence_policy(
        registered: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> None:
        evidence_policy = cast(dict[str, Any], registered["evidence_policy"])
        minimum = cast(int, evidence_policy["minimum_refs"])
        if result["result"] == "pass" and len(cast(list[str], result["evidence_refs"])) < minimum:
            raise SupervisedError(
                "guard_evidence_missing",
                f"Guard {registered['id']} lacks required evidence references.",
            )


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise SupervisedError("timestamp_timezone_missing", "Timestamp must include timezone.")
    return parsed.astimezone(timezone.utc)
