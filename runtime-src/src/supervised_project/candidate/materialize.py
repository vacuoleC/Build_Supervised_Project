"""Approved candidate materialization joined to genesis WAL and exact Git commit."""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import uuid
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from supervised_project.candidate.core import CandidateWorkspace
from supervised_project.candidate.validation import CandidateValidator
from supervised_project.errors import SupervisedError
from supervised_project.gitops import GitRepository
from supervised_project.guards import ApprovalSubject, GuardContext, RuntimeObservation
from supervised_project.approvals import verify_approval_signature, trusted_public_key_matches
from supervised_project.resources.validation import validate_instance
from supervised_project.transactions import InitializationRequest, TransactionManager
from supervised_project.transactions.wal import WalStore, atomic_write_bytes, stable_json_bytes


class CandidateMaterializer:
    """Write only an exact validated plan and initialize shared truth once."""

    def __init__(self, workspace: CandidateWorkspace) -> None:
        self.workspace = workspace

    def materialize(
        self,
        approval_record: Mapping[str, Any],
        *,
        workspace_instance_id: str,
        git_init_approved: bool,
        now: datetime | None = None,
        force_recover: bool = False,
        trusted_key: str | None = None,
        allow_unsigned: bool = False,
    ) -> dict[str, Any]:
        """Materialize, initialize, and commit under one recoverable candidate request."""

        manifest = CandidateValidator(self.workspace).verify_for_materialization()
        state = self.workspace.read_state()
        retrying = state["status"] == "initialization-incomplete"
        approval = copy.deepcopy(dict(approval_record))
        self._validate_approval(
            approval, manifest, trusted_key=trusted_key, allow_unsigned=allow_unsigned
        )
        CandidateWorkspace._validate_uuid(workspace_instance_id, "workspace_instance_id")
        target = Path(cast(str, manifest["target_project_root"])).resolve()
        repository = GitRepository(target)
        repository_preexisted = repository.is_repository()
        repository.initialize(approved=git_init_approved)
        repository.ensure_candidate_excluded()
        if repository_preexisted and not retrying:
            repository.assert_clean()

        generation = cast(dict[str, Any], state["generation"])
        materialization = cast(dict[str, Any] | None, generation.get("materialization"))
        if materialization is None:
            materialization = {
                "transaction_id": str(uuid.uuid4()),
                "record_id": str(uuid.uuid4()),
                "workspace_instance_id": workspace_instance_id,
                "approval_id": approval["approval_id"],
                "git_commit": None,
            }
        # VUL-01 fix: bind the exact approval bytes consumed by this transaction.
        if "approval_byte_hash" not in materialization:
            materialization["approval_byte_hash"] = hashlib.sha256(
                stable_json_bytes(approval)
            ).hexdigest()
            generation["materialization"] = materialization
            state["updated_at"] = CandidateWorkspace._timestamp(now)
            CandidateWorkspace._write_yaml(self.workspace.state_path, state)
        elif materialization["workspace_instance_id"] != workspace_instance_id:
            raise SupervisedError(
                "materialization_workspace_mismatch",
                "Initialization recovery is restricted to its original workspace instance.",
            )
        elif materialization.get("approval_id") != approval["approval_id"]:
            raise SupervisedError(
                "materialization_approval_mismatch",
                "Initialization recovery must reuse the original candidate approval.",
            )
        elif (
            "approval_byte_hash" in materialization
            and materialization["approval_byte_hash"]
            != hashlib.sha256(stable_json_bytes(approval)).hexdigest()
        ):
            raise SupervisedError(
                "materialization_approval_tampered",
                "The approval record bytes differ from the bound transaction bytes.",
            )

        controller_revision = cast(int, generation["controller_revision"])
        paths = self._artifact_paths(controller_revision)
        guard_result = self._guard_result(manifest, paths["validation"])
        target_generation_report = self._target_generation_report(manifest)
        artifacts: dict[str, bytes] = {
            paths["generation"]: stable_json_bytes(target_generation_report),
            paths["manifest"]: self.workspace.manifest_path.read_bytes(),
            paths["validation"]: self.workspace.validation_path.read_bytes(),
            paths["approval"]: stable_json_bytes(approval),
            paths["guard"]: stable_json_bytes(guard_result),
        }
        try:
            if retrying:
                self._assert_partial_targets(target, generation, artifacts, force=force_recover)
            self._write_generated_files(target, generation)
            for relative, payload in artifacts.items():
                atomic_write_bytes(self._target_path(target, relative), payload)
            # VUL-07 fix: keep a version-controlled evidence copy of the approval,
            # manifest, and validation report inside the project tree so the
            # governance chain survives candidate-directory loss.
            evidence_copy = {
                "approval-record.json": artifacts[paths["approval"]],
                "candidate-manifest.json": artifacts[paths["manifest"]],
                "validation-report.json": artifacts[paths["validation"]],
            }
            for name, payload in evidence_copy.items():
                atomic_write_bytes(self._target_path(target, f"artifacts/evidence/{name}"), payload)
        except (OSError, SupervisedError):
            self._mark_incomplete(cast(str, materialization["transaction_id"]), now)
            raise

        generated_hashes = cast(dict[str, str], generation["generated_files"])
        expected_hashes = dict(generated_hashes)
        expected_hashes.update(
            {
                relative: hashlib.sha256(payload).hexdigest()
                for relative, payload in artifacts.items()
            }
        )
        planned_changed_paths = [
            cast(str, operation["path"])
            for operation in cast(list[dict[str, Any]], generation["planned_operations"])
            if operation["action"] in {"create", "update"}
            and operation["path"] not in {"monitor.yaml", "whatwedo.jsonl"}
        ]
        commit_paths = sorted(set(planned_changed_paths + ["monitor.yaml", "whatwedo.jsonl"]))
        record_id = cast(str, materialization["record_id"])
        commit_holder: dict[str, str] = {}

        def finalize_git(phase: str, _journal: Mapping[str, Any]) -> None:
            if phase != "ledger_applied":
                return
            expected = dict(expected_hashes)
            for relative in ("monitor.yaml", "whatwedo.jsonl"):
                expected[relative] = hashlib.sha256(
                    self._target_path(target, relative).read_bytes()
                ).hexdigest()
            commit_holder["hash"] = repository.commit_exact(
                commit_paths,
                message="Initialize supervised project governance",
                record_id=record_id,
                expected_hashes=expected,
            )

        subject = ApprovalSubject(
            "candidate", cast(str, manifest["candidate_id"]), cast(str, manifest["manifest_hash"])
        )
        request = InitializationRequest(
            project_uid=cast(str, manifest["project_uid"]),
            workspace_instance_id=workspace_instance_id,
            transaction_id=cast(str, materialization["transaction_id"]),
            record_id=record_id,
            idempotency_key=(
                f"initialize:{manifest['candidate_id']}:revision:{manifest['candidate_revision']}"
            ),
            project_design_revision=cast(int, generation["project_design_revision"]),
            controller_revision=controller_revision,
            expected_controller_manifest_hash=cast(str, manifest["controller_manifest_hash"]),
            subject=subject,
            approval_record=approval,
            evidence={
                "candidate_manifest": paths["manifest"],
                "validation_report": paths["validation"],
                "approval_record": paths["approval"],
            },
            guard_context=GuardContext(
                subject_hash=subject.sha256,
                runtime_observations={
                    "G-CANDIDATE-FROZEN": RuntimeObservation(
                        True, "candidate_frozen", (paths["manifest"],)
                    )
                },
                validator_results={"G-CANDIDATE-VALID": guard_result},
                attestations={},
            ),
        )
        clock = (lambda: now) if now is not None else None
        manager = TransactionManager(target, clock=clock, phase_hook=finalize_git)
        wal = WalStore(target, request.transaction_id)
        try:
            if wal.exists() and wal.read()["state"] != "committed":
                result = manager.recover(
                    request.transaction_id,
                    workspace_instance_id=workspace_instance_id,
                )
            else:
                result = manager.initialize(request)
        except Exception:
            self._mark_incomplete(request.transaction_id, now)
            raise

        try:
            commit_hash = commit_holder.get("hash")
            if commit_hash is None:
                expected = dict(expected_hashes)
                for relative in ("monitor.yaml", "whatwedo.jsonl"):
                    expected[relative] = hashlib.sha256(
                        self._target_path(target, relative).read_bytes()
                    ).hexdigest()
                commit_hash = repository.find_record_commit(record_id, expected_hashes=expected)
            if commit_hash is None:
                raise SupervisedError(
                    "initialization_commit_missing",
                    "Shared initialization committed without its exact Git binding.",
                    recovery_command="supervised repair --resume-initialization",
                )

            completed = self.workspace.read_state()
            completed_generation = cast(dict[str, Any], completed["generation"])
            completed_materialization = cast(
                dict[str, Any], completed_generation["materialization"]
            )
            completed_materialization["git_commit"] = commit_hash
            completed["status"] = "completed"
            completed["updated_at"] = CandidateWorkspace._timestamp(now)
            receipt = {
                "schema_version": "0.1.0",
                "candidate_id": manifest["candidate_id"],
                "candidate_revision": manifest["candidate_revision"],
                "candidate_manifest_hash": manifest["manifest_hash"],
                "project_uid": manifest["project_uid"],
                "transaction_id": result.transaction_id,
                "record_id": result.record_id,
                "git_commit": commit_hash,
                "result": "generated-awaiting-local-installation",
                "completed_at": completed["updated_at"],
            }
            atomic_write_bytes(self.workspace.receipt_path, stable_json_bytes(receipt))
            CandidateWorkspace._write_yaml(self.workspace.state_path, completed)
            self.workspace._log("candidate_completed", {"git_commit": commit_hash}, now)
        except Exception:
            self._mark_incomplete(request.transaction_id, now)
            raise

        cleanup_warning = self._cleanup_generated(generated_hashes)
        # P6: report the runtime-managed write surface (untracked by design) so
        # the user can verify everything the runtime created, not just the
        # generator-planned operations.
        runtime_written: dict[str, str] = {}
        for relative in (
            ".claude/settings.json",
            ".logs/adapters/claude-code/capability-report.json",
            "monitor.yaml",
            "whatwedo.jsonl",
        ):
            path = self._target_path(target, relative)
            if path.is_file() and not path.is_symlink():
                runtime_written[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
        return {
            "status": "ok",
            "result": "generated-awaiting-local-installation",
            "candidate_id": manifest["candidate_id"],
            "candidate_revision": manifest["candidate_revision"],
            "candidate_manifest_hash": manifest["manifest_hash"],
            "project_uid": manifest["project_uid"],
            "generated_operations": generation["planned_operations"],
            "runtime_written_paths": runtime_written,
            "unexecuted_operations": ["local_adapter_installation"],
            "git_commit": commit_hash,
            "local_installation_status": "not_installed",
            "recovery_command": f"supervised install --project {target}",
            "cleanup_warning": cleanup_warning,
        }

    @staticmethod
    def _validate_approval(
        approval: Mapping[str, Any],
        manifest: Mapping[str, Any],
        *,
        trusted_key: str | None,
        allow_unsigned: bool,
    ) -> None:
        try:
            validate_instance(dict(approval), "schemas/approval-record.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "candidate_approval_invalid",
                "Candidate approval does not satisfy the formal schema.",
            ) from exc
        # cowork H1: approval records must carry a valid Ed25519 signature
        # binding the canonical approval payload. Unverifiable records fail
        # closed unless --allow-unsigned is explicitly given.
        if "signature" not in approval:
            if allow_unsigned:
                pass
            else:
                raise SupervisedError(
                    "approval_signature_required",
                    "The approval record is unsigned; pass --allow-unsigned "
                    "to materialize with an unsigned approval.",
                )
        else:
            verify_approval_signature(approval)
            if trusted_key is not None and not trusted_public_key_matches(approval, trusted_key):
                raise SupervisedError(
                    "approval_signature_untrusted",
                    "The approval signature public key does not match the trusted key.",
                )
        expected = {
            "project_uid": manifest["project_uid"],
            "action": "freeze_candidate",
            "subject_type": "candidate",
            "subject_uid": manifest["candidate_id"],
            "subject_hash": manifest["manifest_hash"],
        }
        mismatches = {
            key: {"expected": value, "actual": approval.get(key)}
            for key, value in expected.items()
            if approval.get(key) != value
        }
        scope = approval.get("scope")
        if (
            not isinstance(scope, dict)
            or scope.get("candidate_manifest_hash") != manifest["manifest_hash"]
        ):
            mismatches["scope.candidate_manifest_hash"] = {
                "expected": manifest["manifest_hash"],
                "actual": scope.get("candidate_manifest_hash") if isinstance(scope, dict) else None,
            }
        if mismatches:
            raise SupervisedError(
                "candidate_approval_binding_mismatch",
                "Approval does not bind the exact candidate subject.",
                details={"mismatches": mismatches},
            )

    def _write_generated_files(self, target: Path, generation: Mapping[str, Any]) -> None:
        hashes = cast(dict[str, str], generation["generated_files"])
        for relative, expected in sorted(hashes.items()):
            source = self.workspace.generated_root / Path(relative)
            payload = source.read_bytes()
            if hashlib.sha256(payload).hexdigest() != expected:
                raise SupervisedError(
                    "candidate_generated_drift", f"Generated candidate path changed: {relative}."
                )
            atomic_write_bytes(self._target_path(target, relative), payload)

    def _assert_partial_targets(
        self,
        target: Path,
        generation: Mapping[str, Any],
        artifacts: Mapping[str, bytes],
        *,
        force: bool = False,
    ) -> None:
        """Never overwrite user changes while retrying an incomplete initialization.

        With force=True, only exact runtime-generated residue is accepted for
        repair: artifact files whose hash differs are rewritten from the
        transaction bytes, while generator-owned files must still match.
        """

        expected_hashes = dict(cast(dict[str, str], generation["generated_files"]))
        expected_hashes.update(
            {
                relative: hashlib.sha256(payload).hexdigest()
                for relative, payload in artifacts.items()
            }
        )
        runtime_artifacts = {cast(str, op["path"]) for op in cast(list[dict[str, Any]], generation.get("planned_operations", [])) if cast(str, op.get("owner", "")) == "supervised-runtime"}
        for relative, expected in expected_hashes.items():
            path = self._target_path(target, relative)
            if not path.exists():
                continue
            if not path.is_file() or path.is_symlink():
                raise SupervisedError(
                    "initialization_target_changed",
                    f"A partially materialized path changed before recovery: {relative}.",
                )
            current = hashlib.sha256(path.read_bytes()).hexdigest()
            if current == expected:
                continue
            # VUL-03 fix: under explicit force-recover, runtime-owned artifacts may be
            # repaired from the bound transaction bytes; user/generator-owned files
            # must still match or the recovery aborts fail-closed.
            if force and relative in runtime_artifacts:
                atomic_write_bytes(path, artifacts[relative])
                continue
            raise SupervisedError(
                "initialization_target_changed",
                f"A partially materialized path changed before recovery: {relative}.",
            )

    def _cleanup_generated(self, hashes: Mapping[str, str]) -> str | None:
        try:
            for relative, expected in hashes.items():
                path = self.workspace.generated_root / Path(relative)
                if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                    raise SupervisedError(
                        "candidate_cleanup_ownership_changed",
                        "Candidate cleanup stopped because a generated hash changed.",
                    )
            resolved = self.workspace.generated_root.resolve()
            if resolved.parent != self.workspace.path or resolved.name != "generated":
                raise SupervisedError(
                    "candidate_cleanup_containment_failed", "Candidate cleanup containment failed."
                )
            shutil.rmtree(resolved)
            return None
        except (OSError, SupervisedError) as exc:
            return str(exc)

    def _mark_incomplete(self, transaction_id: str, now: datetime | None) -> None:
        failed = self.workspace.read_state()
        failed["status"] = "initialization-incomplete"
        failed["updated_at"] = CandidateWorkspace._timestamp(now)
        CandidateWorkspace._write_yaml(self.workspace.state_path, failed)
        self.workspace._log("initialization_incomplete", {"transaction_id": transaction_id}, now)

    def _target_generation_report(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        report = json.loads(self.workspace.generation_path.read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            raise SupervisedError(
                "generation_report_invalid", "Generation report must be an object."
            )
        value = cast(dict[str, Any], report)
        value["recovery_command"] = "supervised install --project ."
        value["candidate_manifest_hash"] = manifest["manifest_hash"]
        return value

    @staticmethod
    def _guard_result(manifest: Mapping[str, Any], evidence_path: str) -> dict[str, Any]:
        return {
            "guard_id": "G-CANDIDATE-VALID",
            "guard_registry_version": "0.1.0",
            "kind": "validator",
            "result": "pass",
            "evaluated_at": manifest["updated_at"],
            "evaluator": {
                "id": "supervised-candidate-validator",
                "implementation": "validator.candidate_bundle",
                "version": "0.1.0",
            },
            "subject_hash": manifest["manifest_hash"],
            "evidence_refs": [evidence_path],
            "details_code": "candidate_validation_passed",
        }

    @staticmethod
    def _artifact_paths(controller_revision: int) -> dict[str, str]:
        prefix = f"artifacts/generation/{controller_revision}"
        return {
            "generation": f"{prefix}.json",
            "manifest": f"{prefix}-candidate-manifest.json",
            "validation": f"{prefix}-validation.json",
            "approval": f"{prefix}-approval.json",
            "guard": f"{prefix}-guard-result.json",
        }

    @staticmethod
    def _target_path(root: Path, relative: str) -> Path:
        CandidateWorkspace._validate_relative(relative)
        path = (root / Path(relative)).resolve()
        if not path.is_relative_to(root):
            raise SupervisedError(
                "materialization_path_escape", "Target path escapes project root."
            )
        return path
