"""Five-layer candidate validation and approval-subject finalization."""

from __future__ import annotations

import copy
import hashlib
import json
import tempfile
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import yaml

from supervised_project.candidate.core import CandidateWorkspace
from supervised_project.errors import SupervisedError
from supervised_project.guards import ApprovalSubject, GuardContext, RuntimeObservation
from supervised_project.ledger import LedgerStore, canonical_bytes
from supervised_project.resources import load_yaml
from supervised_project.resources.validation import validate_instance
from supervised_project.transactions import InitializationRequest, TransactionManager
from supervised_project.transactions.wal import atomic_write_bytes, stable_json_bytes


class CandidateValidator:
    """Run every frozen candidate validation layer without touching its target root."""

    def __init__(self, workspace: CandidateWorkspace) -> None:
        self.workspace = workspace

    def validate(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Validate, increment revision on semantic change, and finalize manifest hash."""

        state = self.workspace.read_state()
        if state["status"] not in {"generated", "validation-failed", "validated"}:
            raise SupervisedError(
                "candidate_not_generated", "Generate the candidate before validation."
            )
        generation = cast(dict[str, Any], state["generation"])
        self._assert_generated_hashes(generation)
        operations, blockers, planned_hash = self.workspace.current_plan()
        generated_hashes = cast(dict[str, str], generation["generated_files"])
        content_subject = {
            "frozen_design_hash": hashlib.sha256(
                self.workspace.frozen_design_path.read_bytes()
            ).hexdigest(),
            "generated_files": generated_hashes,
            "planned_file_operations_hash": planned_hash,
        }
        content_hash = hashlib.sha256(canonical_bytes(content_subject)).hexdigest()
        input_fingerprint = hashlib.sha256(
            canonical_bytes(
                {
                    "candidate_content_hash": content_hash,
                    "operations": operations,
                    "blockers": blockers,
                }
            )
        ).hexdigest()
        prior = cast(dict[str, Any] | None, state["validation"])
        if (
            prior is not None
            and prior.get("input_fingerprint") == input_fingerprint
            and self._final_artifacts_verify(state, require_pass=False)
        ):
            return self.workspace.show()

        generation["planned_operations"] = operations
        generation["planned_file_operations_hash"] = planned_hash
        generation["blockers"] = blockers
        generation["candidate_content_hash"] = content_hash
        state["candidate_revision"] = cast(int, state["candidate_revision"]) + 1
        state["updated_at"] = CandidateWorkspace._timestamp(now)

        checks: list[dict[str, Any]] = []
        checks.append(self._run_layer("json_schema", self._schema_checks))
        checks.append(
            self._run_layer("cross_file_invariants", lambda: self._cross_file_checks(blockers))
        )
        checks.append(
            self._run_layer("managed_hashes", lambda: self._managed_hash_checks(generation))
        )
        checks.append(
            self._run_layer("runtime_simulation", lambda: self._runtime_simulation(content_hash))
        )
        checks.append(self._run_layer("adapter_simulation", self._adapter_simulation))
        passed = all(item["result"] == "pass" for item in checks)
        state["status"] = "validated" if passed else "validation-failed"

        validation_base: dict[str, Any] = {
            "schema_version": "0.1.0",
            "candidate_id": state["candidate_id"],
            "candidate_revision": state["candidate_revision"],
            "candidate_content_hash": content_hash,
            "candidate_manifest_hash": None,
            "result": "pass" if passed else "fail",
            "layers": checks,
            "generated_at": state["updated_at"],
        }
        validation_fingerprint = self._report_fingerprint(validation_base)
        generation_base: dict[str, Any] = {
            "schema_version": "0.1.0",
            "candidate_id": state["candidate_id"],
            "candidate_revision": state["candidate_revision"],
            "project_uid": state["project_uid"],
            "candidate_manifest_hash": None,
            "result": (
                "blocked-by-conflict"
                if blockers
                else (
                    "validation-failed" if not passed else "generated-awaiting-local-installation"
                )
            ),
            "generated_operations": operations,
            "unexecuted_operations": [item for item in operations if item["action"] != "noop"],
            "git_commit": "derived",
            "local_installation_status": "not_installed",
            "recovery_command": (
                f"supervised candidate validate --candidate {self.workspace.path}"
                if not passed
                else f"supervised candidate materialize --candidate {self.workspace.path}"
            ),
            "generated_at": state["updated_at"],
        }
        generation_fingerprint = self._report_fingerprint(generation_base)
        validate_instance(validation_base, "schemas/candidate-validation.schema.json")
        validate_instance(generation_base, "schemas/generation-report.schema.json")
        manifest = self.workspace._build_manifest(
            state,
            validation_fingerprint=validation_fingerprint,
            generation_fingerprint=generation_fingerprint,
        )
        manifest_hash = cast(str, manifest["manifest_hash"])
        validation_base["candidate_manifest_hash"] = manifest_hash
        generation_base["candidate_manifest_hash"] = manifest_hash
        validate_instance(validation_base, "schemas/candidate-validation.schema.json")
        validate_instance(generation_base, "schemas/generation-report.schema.json")
        validation_bytes = stable_json_bytes(validation_base)
        generation_bytes = stable_json_bytes(generation_base)
        manifest["validation_report_sha256"] = hashlib.sha256(validation_bytes).hexdigest()
        manifest["generation_report_sha256"] = hashlib.sha256(generation_bytes).hexdigest()
        if self.workspace.calculate_manifest_hash(manifest) != manifest_hash:
            raise SupervisedError(
                "candidate_manifest_hash_unstable",
                "Report metadata changed the approval subject hash.",
            )
        atomic_write_bytes(self.workspace.validation_path, validation_bytes)
        atomic_write_bytes(self.workspace.generation_path, generation_bytes)
        atomic_write_bytes(self.workspace.manifest_path, stable_json_bytes(manifest))
        state["validation"] = {
            "input_fingerprint": input_fingerprint,
            "result": validation_base["result"],
            "candidate_manifest_hash": manifest_hash,
            "validation_fingerprint": validation_fingerprint,
            "generation_fingerprint": generation_fingerprint,
        }
        CandidateWorkspace._write_yaml(self.workspace.state_path, state)
        self.workspace._log(
            "candidate_validated",
            {"result": validation_base["result"], "candidate_manifest_hash": manifest_hash},
            now,
        )
        return self.workspace.show()

    def verify_for_materialization(self) -> dict[str, Any]:
        """Recheck exact approved bytes and target classifications immediately before writes."""

        state = self.workspace.read_state()
        if state["status"] not in {"validated", "initialization-incomplete"}:
            raise SupervisedError(
                "candidate_not_validated", "Only a passing validated candidate may materialize."
            )
        if not self._final_artifacts_verify(state, require_pass=True):
            raise SupervisedError(
                "candidate_integrity_mismatch", "Candidate bytes changed after validation."
            )
        generation = cast(dict[str, Any], state["generation"])
        if state["status"] == "initialization-incomplete":
            manifest = self.workspace.read_manifest()
            assert manifest is not None
            return manifest
        operations, blockers, planned_hash = self.workspace.current_plan()
        if (
            blockers
            or operations != generation["planned_operations"]
            or planned_hash != generation["planned_file_operations_hash"]
        ):
            raise SupervisedError(
                "candidate_plan_changed",
                "Target files changed after candidate validation; regenerate and reapprove.",
                details={"blockers": blockers},
            )
        manifest = self.workspace.read_manifest()
        assert manifest is not None
        return manifest

    @staticmethod
    def _run_layer(identifier: str, check: Callable[[], list[dict[str, Any]]]) -> dict[str, Any]:
        try:
            results = check()
            return {"id": identifier, "result": "pass", "checks": results}
        except SupervisedError as exc:
            return {
                "id": identifier,
                "result": "fail",
                "checks": [],
                "error_code": exc.code,
                "message": str(exc),
                "details": exc.details,
            }
        except Exception as exc:
            return {
                "id": identifier,
                "result": "fail",
                "checks": [],
                "error_code": "validator_internal_error",
                "message": str(exc) or type(exc).__name__,
                "details": {},
            }

    def _schema_checks(self) -> list[dict[str, Any]]:
        design = CandidateWorkspace._read_yaml_mapping(
            self.workspace.frozen_design_path, "frozen_design_invalid"
        )
        ProjectGeneratorProxy.validate_design(design)
        manifest = self.workspace._read_generated_manifest()
        validate_instance(manifest, "schemas/controller-manifest.schema.json")
        required = {
            "schema_version",
            "project_uid",
            "project_slug",
            "project_design_revision",
            "controller_revision",
            "controller_skill",
            "versions",
            "managed_files",
            "adapters",
            "generated_at",
        }
        if set(manifest) != required:
            raise SupervisedError(
                "controller_manifest_invalid", "Controller manifest fields are not closed."
            )
        state_policy = yaml.safe_load(
            (self.workspace.generated_root / "schemas/state-transitions.yaml").read_text(
                encoding="utf-8"
            )
        )
        work_policy = yaml.safe_load(
            (self.workspace.generated_root / "schemas/work-item-lifecycle.yaml").read_text(
                encoding="utf-8"
            )
        )
        validate_instance(state_policy, "schemas/state-transitions.schema.json")
        validate_instance(work_policy, "schemas/work-item-lifecycle.schema.json")
        return [
            {"check": "frozen_design_shape", "result": "pass"},
            {"check": "controller_manifest_schema", "result": "pass"},
            {"check": "controller_manifest_closed_fields", "result": "pass"},
            {"check": "policy_snapshots_schema", "result": "pass"},
        ]

    def _cross_file_checks(self, blockers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if blockers:
            raise SupervisedError(
                "candidate_target_conflict",
                "Target classification contains blocking conflicts.",
                details={"blockers": blockers},
            )
        design = CandidateWorkspace._read_yaml_mapping(
            self.workspace.frozen_design_path, "frozen_design_invalid"
        )
        manifest = self.workspace._read_generated_manifest()
        if design["project_uid"] != manifest["project_uid"]:
            raise SupervisedError("candidate_identity_mismatch", "Design and manifest UID differ.")
        skill_entries = [
            item
            for item in cast(list[dict[str, Any]], manifest["managed_files"])
            if item["category"] == "controller_skill"
        ]
        expected_path = f"skills/{design['project_slug']}-controller/SKILL.md"
        if len(skill_entries) != 1 or skill_entries[0]["path"] != expected_path:
            raise SupervisedError(
                "controller_cardinality_invalid",
                "A project must contain exactly one Controller Skill.",
            )
        modules = cast(list[dict[str, Any]], design["modules"])
        graph = {
            cast(str, module["module_id"]): set(cast(list[str], module.get("dependencies", [])))
            for module in modules
        }
        if any(
            dependency not in graph
            for dependencies in graph.values()
            for dependency in dependencies
        ):
            raise SupervisedError(
                "module_dependency_unknown", "Module DAG references an unknown Module."
            )
        self._assert_acyclic(graph)
        return [
            {"check": "project_identity_consistent", "result": "pass"},
            {"check": "exactly_one_controller_skill", "result": "pass"},
            {"check": "module_dag_acyclic", "result": "pass"},
            {"check": "target_conflicts_absent", "result": "pass"},
        ]

    def _managed_hash_checks(self, generation: Mapping[str, Any]) -> list[dict[str, Any]]:
        self._assert_generated_hashes(generation)
        manifest = self.workspace._read_generated_manifest()
        declared = {
            cast(str, item["path"]): cast(str, item["sha256"])
            for item in cast(list[dict[str, Any]], manifest["managed_files"])
        }
        actual = {
            path: digest
            for path, digest in cast(dict[str, str], generation["generated_files"]).items()
            if path != "controller_manifest.json"
        }
        if declared != actual:
            raise SupervisedError(
                "managed_hash_mismatch",
                "Controller managed hash inventory differs from generated bytes.",
            )
        controller_hash = hashlib.sha256(
            (self.workspace.generated_root / "controller_manifest.json").read_bytes()
        ).hexdigest()
        if controller_hash != generation["controller_manifest_hash"]:
            raise SupervisedError(
                "controller_manifest_hash_mismatch", "Controller manifest hash changed."
            )
        return [
            {"check": "generated_file_inventory", "result": "pass"},
            {"check": "managed_file_hashes", "result": "pass"},
            {"check": "controller_manifest_hash", "result": "pass"},
        ]

    def _runtime_simulation(self, subject_hash: str) -> list[dict[str, Any]]:
        subject = ApprovalSubject("candidate", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", subject_hash)
        request = self._simulation_request(subject)
        with tempfile.TemporaryDirectory(prefix="supervised-validation-") as temporary:
            root = Path(temporary)
            clock = _SimulationClock()
            manager = TransactionManager(root, clock=clock)
            original = manager.initialize(request)
            repeated = manager.initialize(request)
            if not repeated.idempotent or repeated.record_hash != original.record_hash:
                raise SupervisedError(
                    "runtime_simulation_failed", "Initialization is not idempotent."
                )
            monitor = yaml.safe_load((root / "monitor.yaml").read_text(encoding="utf-8"))
            validate_instance(monitor, "schemas/monitor.schema.json")
            ledger = LedgerStore(root).read()
            if len(ledger.records) != 1 or ledger.head is None:
                raise SupervisedError(
                    "runtime_simulation_failed", "Genesis ledger simulation failed."
                )

        with tempfile.TemporaryDirectory(prefix="supervised-recovery-") as temporary:
            root = Path(temporary)
            clock = _SimulationClock()

            def crash(phase: str, _journal: Mapping[str, Any]) -> None:
                if phase == "prepared":
                    raise _SimulatedCrash("prepared")

            try:
                TransactionManager(root, clock=clock, fault_hook=crash).initialize(request)
            except _SimulatedCrash:
                pass
            else:
                raise SupervisedError("runtime_simulation_failed", "Crash injection did not run.")
            recovered = TransactionManager(root, clock=clock).recover(
                request.transaction_id,
                workspace_instance_id=request.workspace_instance_id,
            )
            if recovered.state != "ready":
                raise SupervisedError("runtime_simulation_failed", "Prepared WAL recovery failed.")
        return [
            {"scenario": "genesis_initialize", "result": "pass"},
            {"scenario": "idempotent_replay", "result": "pass"},
            {"scenario": "monitor_schema", "result": "pass"},
            {"scenario": "ledger_genesis_chain", "result": "pass"},
            {"scenario": "prepared_crash", "result": "pass"},
            {"scenario": "wal_recovery", "result": "pass"},
        ]

    def _adapter_simulation(self) -> list[dict[str, Any]]:
        manifest = self.workspace._read_generated_manifest()
        baseline = load_yaml("policies/adapter-baseline.yaml")
        known = {
            cast(str, item["adapter_id"]): item
            for item in cast(list[dict[str, Any]], baseline["adapters"])
        }
        results: list[dict[str, Any]] = []
        for declaration in cast(list[dict[str, Any]], manifest["adapters"]):
            adapter_id = cast(str, declaration["adapter_id"])
            if adapter_id not in known:
                raise SupervisedError(
                    "adapter_simulation_failed", f"No packaged baseline exists for {adapter_id}."
                )
            capabilities = cast(dict[str, str], known[adapter_id]["expected_capabilities"])
            missing = [
                capability
                for capability in cast(list[str], declaration["required_capabilities"])
                if capabilities.get(capability) == "unsupported"
            ]
            if missing:
                raise SupervisedError(
                    "adapter_required_capability_missing",
                    f"Adapter {adapter_id} cannot provide a required capability.",
                    details={"capabilities": missing},
                )
            results.append(
                {
                    "adapter_id": adapter_id,
                    "result": "pass",
                    "activation_before_probe": "incompatible",
                    "probe_required": True,
                }
            )
        return results or [{"check": "no_adapter_declared", "result": "pass"}]

    def _final_artifacts_verify(self, state: Mapping[str, Any], *, require_pass: bool) -> bool:
        try:
            manifest = self.workspace.read_manifest()
            assert manifest is not None
            validation = self._json_mapping(self.workspace.validation_path)
            generation_report = self._json_mapping(self.workspace.generation_path)
            summary = cast(dict[str, Any] | None, state["validation"])
            if summary is None:
                return False
            if require_pass and validation["result"] != "pass":
                return False
            if manifest["manifest_hash"] != self.workspace.calculate_manifest_hash(manifest):
                return False
            if validation["candidate_manifest_hash"] != manifest["manifest_hash"]:
                return False
            if generation_report["candidate_manifest_hash"] != manifest["manifest_hash"]:
                return False
            if self._report_fingerprint(validation) != manifest["validation_fingerprint"]:
                return False
            if self._report_fingerprint(generation_report) != manifest["generation_fingerprint"]:
                return False
            if (
                hashlib.sha256(self.workspace.validation_path.read_bytes()).hexdigest()
                != manifest["validation_report_sha256"]
            ):
                return False
            if (
                hashlib.sha256(self.workspace.generation_path.read_bytes()).hexdigest()
                != manifest["generation_report_sha256"]
            ):
                return False
            self._assert_generated_hashes(cast(dict[str, Any], state["generation"]))
            return True
        except (AssertionError, KeyError, OSError, ValueError, TypeError, SupervisedError):
            return False

    def _assert_generated_hashes(self, generation: Mapping[str, Any]) -> None:
        hashes = cast(dict[str, str], generation["generated_files"])
        if not self.workspace._generated_files_match(hashes):
            raise SupervisedError("candidate_generated_drift", "Generated candidate bytes changed.")

    @staticmethod
    def _assert_acyclic(graph: Mapping[str, set[str]]) -> None:
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(node: str) -> None:
            if node in visiting:
                raise SupervisedError("module_dag_cycle", "Module dependencies contain a cycle.")
            if node in visited:
                return
            visiting.add(node)
            for dependency in graph[node]:
                visit(dependency)
            visiting.remove(node)
            visited.add(node)

        for node in graph:
            visit(node)

    @staticmethod
    def _report_fingerprint(report: Mapping[str, Any]) -> str:
        materialized = copy.deepcopy(dict(report))
        materialized.pop("candidate_manifest_hash", None)
        materialized.pop("generated_at", None)
        return hashlib.sha256(canonical_bytes(materialized)).hexdigest()

    @staticmethod
    def _json_mapping(path: Path) -> dict[str, Any]:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise SupervisedError("candidate_report_invalid", f"{path.name} must be an object.")
        return cast(dict[str, Any], value)

    @staticmethod
    def _simulation_request(subject: ApprovalSubject) -> InitializationRequest:
        project_uid = "11111111-1111-4111-8111-111111111111"
        approval = {
            "approval_id": "99999999-9999-4999-8999-999999999999",
            "project_uid": project_uid,
            "lifecycle_epoch": 1,
            "policy_type": "explicit",
            "action": "freeze_candidate",
            "subject_type": subject.type,
            "subject_uid": subject.uid,
            "subject_hash": subject.sha256,
            "scope": {
                "project_uid": project_uid,
                "lifecycle_epoch": 1,
                "actions": ["freeze_candidate"],
                "work_item_uids": [],
                "path_prefixes": [],
                "change_request_id": None,
                "candidate_manifest_hash": subject.sha256,
            },
            "issued_by": {
                "actor_type": "user",
                "actor_id": "candidate-validator",
                "authenticated_by": "runtime-simulation",
            },
            "issued_at": "2026-08-05T00:00:00Z",
            "expires_at": None,
            "max_uses": 1,
            "used_count": 0,
            "reusable": False,
            "revoked_at": None,
            "evidence_refs": ["evidence/approval.json"],
        }
        guard_result = {
            "guard_id": "G-CANDIDATE-VALID",
            "guard_registry_version": "0.1.0",
            "kind": "validator",
            "result": "pass",
            "evaluated_at": "2026-08-05T00:00:00Z",
            "evaluator": {
                "id": "candidate-validator",
                "implementation": "validator.candidate_bundle",
                "version": "0.1.0",
            },
            "subject_hash": subject.sha256,
            "evidence_refs": ["evidence/validation.json"],
            "details_code": "candidate_validation_passed",
        }
        return InitializationRequest(
            project_uid=project_uid,
            workspace_instance_id="44444444-4444-4444-8444-444444444444",
            transaction_id="22222222-2222-4222-8222-222222222222",
            record_id="33333333-3333-4333-8333-333333333333",
            idempotency_key="validate:candidate:runtime:simulation:1",
            project_design_revision=1,
            controller_revision=1,
            expected_controller_manifest_hash="b" * 64,
            subject=subject,
            approval_record=approval,
            evidence={
                "candidate_manifest": "evidence/candidate-manifest.json",
                "validation_report": "evidence/validation.json",
                "approval_record": "evidence/approval.json",
            },
            guard_context=GuardContext(
                subject_hash=subject.sha256,
                runtime_observations={
                    "G-CANDIDATE-FROZEN": RuntimeObservation(
                        True, "candidate_frozen", ("evidence/candidate-manifest.json",)
                    )
                },
                validator_results={"G-CANDIDATE-VALID": guard_result},
                attestations={},
            ),
        )


class ProjectGeneratorProxy:
    """Avoid exposing a private generator validation helper as public API."""

    @staticmethod
    def validate_design(design: Mapping[str, Any]) -> None:
        from supervised_project.generator.core import ProjectGenerator

        ProjectGenerator._validate_design(design)


class _SimulationClock:
    def __init__(self) -> None:
        self.value = datetime(2026, 8, 5, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        current = self.value
        self.value += timedelta(seconds=1)
        return current


class _SimulatedCrash(RuntimeError):
    pass
