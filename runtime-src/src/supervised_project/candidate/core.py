"""Candidate-local interview, generation, revision, and conflict state."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, cast

import yaml
from platformdirs import user_cache_path

from supervised_project.errors import SupervisedError
from supervised_project.generator import GeneratedBundle, ProjectGenerator
from supervised_project.gitops import GitRepository
from supervised_project.ledger import canonical_bytes
from supervised_project.resources.validation import validate_instance
from supervised_project.transactions.wal import atomic_write_bytes, stable_json_bytes

_CANDIDATE_STATUSES = frozenset(
    {
        "draft",
        "frozen",
        "generated",
        "validated",
        "validation-failed",
        "initialization-incomplete",
        "completed",
        "rejected",
    }
)
_DECISION_STATUSES = frozenset({"proposed", "accepted", "superseded", "rejected"})


class CandidateWorkspace:
    """Own one isolated candidate revision lineage and no project runtime truth."""

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.state_path = self.path / "interview-state.yaml"
        self.frozen_design_path = self.path / "frozen-design.yaml"
        self.generated_root = self.path / "generated"
        self.manifest_path = self.path / "candidate-manifest.json"
        self.validation_path = self.path / "validation-report.json"
        self.generation_path = self.path / "generation-report.json"
        self.log_path = self.path / "candidate-log.jsonl"
        self.receipt_path = self.path / "candidate-receipt.json"

    @classmethod
    def start(
        cls,
        target_project_root: Path,
        *,
        candidate_id: str | None = None,
        fallback_root: Path | None = None,
        now: datetime | None = None,
    ) -> CandidateWorkspace:
        """Create an isolated draft and add only the local Git exclude when possible."""

        target = target_project_root.resolve()
        if not target.is_dir():
            raise SupervisedError("project_root_missing", "Candidate target root must exist.")
        identifier = candidate_id or str(uuid.uuid4())
        cls._validate_uuid(identifier, "candidate_id")
        internal = target / ".supervised-candidates" / identifier
        location = internal
        repository = GitRepository(target)
        if repository.is_repository():
            try:
                repository.ensure_candidate_excluded()
            except (OSError, SupervisedError):
                base = fallback_root or user_cache_path("supervised-project") / "candidates"
                location = base.resolve() / identifier
                if location.is_relative_to(target):
                    raise SupervisedError(
                        "candidate_fallback_inside_project",
                        "The fallback candidate directory must be outside the target project.",
                    ) from None
        if location.exists():
            raise SupervisedError("candidate_exists", "The candidate directory already exists.")
        location.mkdir(parents=True)
        timestamp = cls._timestamp(now)
        state: dict[str, Any] = {
            "schema_version": "0.1.0",
            "candidate_id": identifier,
            "candidate_revision": 0,
            "status": "draft",
            "target_project_root": str(target),
            "project_uid": None,
            "created_at": timestamp,
            "updated_at": timestamp,
            "interview": {
                "questions_and_answers": [],
                "sources": [],
                "decisions": [],
                "assumptions": [],
                "pending_questions": [],
                "resolved_questions": [],
                "input_file_hashes": {},
                "freeze_approved_hash": None,
            },
            "generation": None,
            "validation": None,
        }
        workspace = cls(location)
        workspace._write_yaml(workspace.state_path, state)
        workspace._log("candidate_started", {"location": str(location), "target": str(target)}, now)
        return workspace

    @classmethod
    def open(cls, path: Path) -> CandidateWorkspace:
        if not path.is_absolute():
            raise SupervisedError(
                "candidate_path_absolute",
                "The candidate path must be absolute (start_candidate returns an "
                "absolute path; a bare candidate ID is not a path).",
            )
        workspace = cls(path)
        workspace.read_state()
        return workspace

    def read_state(self) -> dict[str, Any]:
        """Read the candidate-local state fail-closed."""

        try:
            value = yaml.safe_load(self.state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            raise SupervisedError(
                "candidate_state_invalid", "interview-state.yaml is unreadable."
            ) from exc
        if not isinstance(value, dict):
            raise SupervisedError("candidate_state_invalid", "Candidate state must be a mapping.")
        state = cast(dict[str, Any], value)
        self._validate_state(state)
        return state

    def record_interview(
        self,
        *,
        questions_and_answers: list[Mapping[str, Any]] | None = None,
        sources: list[Mapping[str, Any]] | None = None,
        decisions: list[Mapping[str, Any]] | None = None,
        assumptions: list[Mapping[str, Any]] | None = None,
        pending_questions: list[Mapping[str, Any]] | None = None,
        input_file_hashes: Mapping[str, str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Append interview evidence without rewriting prior decision records."""

        state = self.read_state()
        if state["status"] != "draft":
            raise SupervisedError(
                "candidate_not_draft", "Interview evidence is frozen for this revision."
            )
        interview = cast(dict[str, Any], state["interview"])
        for key, values in (
            ("questions_and_answers", questions_and_answers),
            ("sources", sources),
            ("decisions", decisions),
            ("assumptions", assumptions),
        ):
            if values:
                cast(list[Any], interview[key]).extend(copy.deepcopy(values))
        if pending_questions is not None:
            # M2 fix: pending questions are append-only; the list can only grow
            # or move items to a resolved state via matching Q&A evidence. It can
            # never be cleared to drop questions, and a blocking question is only
            # closable by an answered Q&A entry, not by omission.
            incoming = copy.deepcopy(pending_questions)
            existing = cast(list[Any], interview["pending_questions"])
            existing_by_id = {
                cast(str, item.get("question_id")): item
                for item in existing
                if isinstance(item.get("question_id"), str) and item.get("question_id")
            }
            if not all(
                isinstance(item.get("question_id"), str) and item.get("question_id")
                for item in incoming
            ):
                raise SupervisedError(
                    "pending_question_invalid", "Pending questions need a question_id."
                )
            incoming_ids = {cast(str, item.get("question_id")) for item in incoming}
            dropped = [qid for qid in existing_by_id if qid not in incoming_ids]
            if dropped:
                raise SupervisedError(
                    "pending_question_dropped",
                    "Pending questions cannot be cleared or dropped; close them "
                    "with an answered Q&A entry instead.",
                    details={"dropped": dropped},
                )
            qa_ids = {cast(str, qa.get("question_id")) for qa in cast(list[Any], interview["questions_and_answers"]) if qa.get("question_id")}
            for item in incoming:
                qid = cast(str, item.get("question_id"))
                if item.get("blocking") is True and qid not in qa_ids:
                    raise SupervisedError(
                        "pending_question_unanswered",
                        f"Blocking question {qid} must have an answered Q&A entry before it can be listed as resolved.",
                    )
            interview["pending_questions"] = incoming
            interview["resolved_questions"] = [
                qid for qid in qa_ids if qid.startswith("PQ-") or qid.startswith("Q")
            ]
        if input_file_hashes is not None:
            for path, digest in input_file_hashes.items():
                self._validate_hash(digest, "input_file_hash")
                cast(dict[str, str], interview["input_file_hashes"])[path] = digest
        # B-04: reject hollow Q&A entries at write time (empty answer or no
        # answer cannot close a blocking question later).
        for qa in cast(list[Any], interview["questions_and_answers"]):
            answer = qa.get("answer")
            if not isinstance(answer, str) or not answer.strip():
                raise SupervisedError(
                    "candidate_state_invalid",
                    "Q&A entry is missing a substantive answer.",
                    details={"question_id": qa.get("question_id")},
                )
        self._validate_decisions(cast(list[Any], interview["decisions"]))
        state["updated_at"] = self._timestamp(now)
        self._write_yaml(self.state_path, state)
        self._log("interview_recorded", {}, now)
        return state

    def freeze(
        self,
        frozen_design: Mapping[str, Any],
        *,
        approved_design_hash: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Freeze only a fully answered design under its explicit approval hash."""

        state = self.read_state()
        if state["status"] not in {"draft", "frozen"}:
            raise SupervisedError(
                "candidate_revision_locked",
                "Create a new candidate revision lineage after generation.",
            )
        interview = cast(dict[str, Any], state["interview"])
        # VUL-05 fix: freeze gate validates question lifecycle instead of a bare
        # empty list: every listed question must be resolved by a Q&A entry, and
        # blocking questions must be answered (not merely dropped).
        # M2 fix: the freeze gate additionally treats a pending question that was
        # answered with a Q&A entry as closed, so an emptied list cannot silently
        # drop unresolved blocking questions (see record_interview append-only).
        pending = cast(list[Any], interview.get("pending_questions", []))
        qa_ids = {
            cast(str, qa.get("question_id"))
            for qa in cast(list[Any], interview["questions_and_answers"])
            if qa.get("question_id")
        }
        resolved_by_evidence = {
            qid
            for qid in qa_ids
            if qid.startswith("PQ-") or qid.startswith("Q")
        }
        unresolved = [
            qid
            for qid in (cast(Any, q.get("question_id")) for q in pending)
            if qid is not None and qid not in qa_ids
        ]
        unresolved_blocking = [
            cast(str, q.get("question_id"))
            for q in pending
            if q.get("blocking") is True
            and cast(Any, q.get("question_id")) not in qa_ids
        ]
        if unresolved or unresolved_blocking:
            raise SupervisedError(
                "blocking_questions_unresolved",
                "Pending interview questions prevent design freeze.",
                details={"unresolved": unresolved, "unresolved_blocking": unresolved_blocking},
            )
        # Every listed pending question is either still open or answered by
        # matching Q&A evidence; there is no way to drop it silently.
        for item in pending:
            qid = cast(Any, item.get("question_id"))
            if qid is None:
                continue
            if qid in resolved_by_evidence:
                continue
            if qid not in qa_ids:
                raise SupervisedError(
                    "blocking_questions_unresolved",
                    "Pending interview questions prevent design freeze.",
                    details={"unresolved": [qid]},
                )
        self._validate_decisions(cast(list[Any], interview["decisions"]))
        current_decisions: dict[str, dict[str, Any]] = {}
        for item in cast(list[dict[str, Any]], interview["decisions"]):
            identifier = cast(str, item["decision_id"])
            current = current_decisions.get(identifier)
            if current is None or cast(int, item["revision"]) > cast(int, current["revision"]):
                current_decisions[identifier] = item
        open_proposals = [
            item for item in current_decisions.values() if item["status"] == "proposed"
        ]
        if open_proposals:
            raise SupervisedError(
                "unaccepted_proposal", "Every proposed default requires explicit acceptance."
            )
        design = copy.deepcopy(dict(frozen_design))
        ProjectGenerator._validate_design(design)
        payload = self._yaml_bytes(design)
        design_hash = hashlib.sha256(payload).hexdigest()
        if approved_design_hash != design_hash:
            raise SupervisedError(
                "frozen_design_approval_mismatch",
                "Freeze approval must bind the exact frozen design hash.",
                details={"expected": design_hash, "provided": approved_design_hash},
            )
        previous = (
            self.frozen_design_path.read_bytes() if self.frozen_design_path.exists() else None
        )
        # P3 fix: idempotent freeze must also require the state to be bound to
        # this exact approval hash. A re-freeze of byte-identical design bytes
        # after a design change could otherwise hit the early return with the
        # state still bound to the previous hash (disk new, state old).
        bound_hash = interview.get("freeze_approved_hash")
        if (
            previous == payload
            and state["status"] == "frozen"
            and bound_hash == design_hash
        ):
            return self.show()
        state["candidate_revision"] = cast(int, state["candidate_revision"]) + 1
        state["status"] = "frozen"
        state["project_uid"] = design["project_uid"]
        state["updated_at"] = self._timestamp(now)
        interview["freeze_approved_hash"] = design_hash
        state["generation"] = None
        state["validation"] = None
        atomic_write_bytes(self.frozen_design_path, payload)
        self._write_yaml(self.state_path, state)
        self._log("design_frozen", {"design_hash": design_hash}, now)
        return self.show()

    @classmethod
    def design_hash(cls, frozen_design: Mapping[str, Any]) -> str:
        """Return the exact canonical design hash that a freeze approval must bind."""

        design = copy.deepcopy(dict(frozen_design))
        ProjectGenerator._validate_design(design)
        return hashlib.sha256(cls._yaml_bytes(design)).hexdigest()

    def generate(
        self,
        *,
        controller_template: Path,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Generate candidate-owned bytes and a conflict-classified operation plan."""

        state = self.read_state()
        if state["status"] not in {"frozen", "generated", "validation-failed", "validated"}:
            raise SupervisedError("candidate_not_frozen", "Freeze the design before generation.")
        design = self._read_yaml_mapping(self.frozen_design_path, "frozen_design_invalid")
        bundle = ProjectGenerator().generate(
            design,
            controller_template=controller_template,
            generated_at=cast(str, state["created_at"]),
        )
        operations, blockers = self._plan(bundle)
        planned_hash = self._planned_operations_hash(operations)
        generated_hashes = bundle.file_hashes()
        content_subject = {
            "frozen_design_hash": hashlib.sha256(self.frozen_design_path.read_bytes()).hexdigest(),
            "generated_files": generated_hashes,
            "planned_file_operations_hash": planned_hash,
        }
        content_hash = hashlib.sha256(canonical_bytes(content_subject)).hexdigest()
        previous_generation = cast(dict[str, Any] | None, state.get("generation"))
        if (
            previous_generation is not None
            and previous_generation.get("candidate_content_hash") == content_hash
            and self._generated_files_match(generated_hashes)
            and state["status"] in {"generated", "validation-failed", "validated"}
        ):
            return self.show()

        self._replace_generated(bundle.files)
        state["candidate_revision"] = cast(int, state["candidate_revision"]) + 1
        state["status"] = "generated"
        state["updated_at"] = self._timestamp(now)
        state["generation"] = {
            "candidate_content_hash": content_hash,
            "controller_manifest_hash": bundle.controller_manifest_hash,
            "generated_files": generated_hashes,
            "planned_operations": operations,
            "planned_file_operations_hash": planned_hash,
            "blockers": blockers,
            "controller_revision": bundle.controller_revision,
            "project_design_revision": bundle.project_design_revision,
        }
        state["validation"] = None
        self._write_yaml(self.state_path, state)
        manifest = self._build_manifest(
            state, validation_fingerprint=None, generation_fingerprint=None
        )
        atomic_write_bytes(self.manifest_path, stable_json_bytes(manifest))
        self.validation_path.unlink(missing_ok=True)
        self.generation_path.unlink(missing_ok=True)
        self._log("candidate_generated", {"candidate_content_hash": content_hash}, now)
        return self.show()

    def show(self) -> dict[str, Any]:
        """Return the reconstructable current candidate view."""

        state = self.read_state()
        manifest = self.read_manifest(required=False)
        return {
            "status": "ok",
            "kind": "candidate",
            "candidate_path": str(self.path),
            "candidate_id": state["candidate_id"],
            "candidate_revision": state["candidate_revision"],
            "candidate_status": state["status"],
            "project_uid": state["project_uid"],
            "target_project_root": state["target_project_root"],
            "candidate_manifest_hash": manifest.get("manifest_hash") if manifest else None,
            "generation": copy.deepcopy(state["generation"]),
            "validation": copy.deepcopy(state["validation"]),
        }

    def validate(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Run the five-layer validator and finalize the approval subject."""

        from supervised_project.candidate.validation import CandidateValidator

        return CandidateValidator(self).validate(now=now)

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
        """Materialize a validated candidate through runtime and exact Git operations."""

        from supervised_project.candidate.materialize import CandidateMaterializer

        return CandidateMaterializer(self).materialize(
            approval_record,
            workspace_instance_id=workspace_instance_id,
            git_init_approved=git_init_approved,
            trusted_key=trusted_key,
            allow_unsigned=allow_unsigned,
            now=now,
            force_recover=force_recover,
        )

    def read_manifest(self, *, required: bool = True) -> dict[str, Any] | None:
        if not self.manifest_path.exists():
            if required:
                raise SupervisedError(
                    "candidate_manifest_missing", "Candidate manifest is missing."
                )
            return None
        try:
            value = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SupervisedError(
                "candidate_manifest_invalid", "Candidate manifest is unreadable."
            ) from exc
        if not isinstance(value, dict):
            raise SupervisedError(
                "candidate_manifest_invalid", "Candidate manifest must be an object."
            )
        manifest = cast(dict[str, Any], value)
        try:
            validate_instance(manifest, "schemas/candidate-manifest.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "candidate_manifest_invalid", "Candidate manifest failed its formal schema."
            ) from exc
        return manifest

    def current_plan(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
        """Reclassify target truth to detect approval-invalidating drift."""

        state = self.read_state()
        generation = cast(dict[str, Any] | None, state["generation"])
        if generation is None:
            raise SupervisedError("candidate_not_generated", "Candidate has no generated bundle.")
        files = {
            path: (self.generated_root / Path(path)).read_bytes()
            for path in cast(dict[str, str], generation["generated_files"])
        }
        bundle = GeneratedBundle(
            project_uid=cast(str, state["project_uid"]),
            project_slug=cast(
                str,
                self._read_yaml_mapping(self.frozen_design_path, "frozen_design_invalid")[
                    "project_slug"
                ],
            ),
            project_design_revision=cast(int, generation["project_design_revision"]),
            controller_revision=cast(int, generation["controller_revision"]),
            files=files,
            controller_manifest=self._read_generated_manifest(),
            controller_manifest_hash=cast(str, generation["controller_manifest_hash"]),
        )
        operations, blockers = self._plan(bundle)
        return operations, blockers, self._planned_operations_hash(operations)

    def _plan(self, bundle: GeneratedBundle) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        target = Path(cast(str, self.read_state()["target_project_root"]))
        previous_manifest = self._target_manifest(target)
        previous_managed: dict[str, str] = {}
        previous_manifest_valid = previous_manifest is not None
        if previous_manifest is not None:
            if previous_manifest.get("project_uid") != bundle.project_uid:
                raise SupervisedError(
                    "project_uid_conflict", "Existing Controller belongs to another project_uid."
                )
            previous_managed = {
                cast(str, item["path"]): cast(str, item["sha256"])
                for item in cast(list[dict[str, Any]], previous_manifest["managed_files"])
            }
        operations: list[dict[str, Any]] = []
        blockers: list[dict[str, Any]] = []
        for path, payload in sorted(bundle.files.items()):
            proposed_hash = hashlib.sha256(payload).hexdigest()
            classification, current_hash = self._classify(
                target,
                path,
                previous_managed,
                manifest_owned=path == "controller_manifest.json" and previous_manifest_valid,
            )
            action = (
                "noop"
                if current_hash == proposed_hash
                else ("create" if classification == "absent" else "update")
            )
            item = {
                "action": action,
                "path": path,
                "classification": classification,
                "current_sha256": current_hash,
                "proposed_sha256": proposed_hash,
                "owner": "generator",
            }
            operations.append(item)
            if classification in {"modified_managed", "user_owned", "path_type_conflict"}:
                blockers.append(
                    {
                        "code": f"candidate_{classification}",
                        "path": path,
                        "current_sha256": current_hash,
                        "proposed_sha256": proposed_hash,
                    }
                )

        controller_revision = bundle.controller_revision
        audit_paths = (
            f"artifacts/generation/{controller_revision}.json",
            f"artifacts/generation/{controller_revision}-candidate-manifest.json",
            f"artifacts/generation/{controller_revision}-validation.json",
            f"artifacts/generation/{controller_revision}-approval.json",
            f"artifacts/generation/{controller_revision}-guard-result.json",
        )
        for path in audit_paths:
            classification, current_hash = self._classify(target, path, previous_managed)
            operations.append(
                {
                    "action": "create" if classification == "absent" else "update",
                    "path": path,
                    "classification": classification,
                    "current_sha256": current_hash,
                    "proposed_sha256": None,
                    "owner": "generator",
                }
            )
            if classification != "absent":
                blockers.append({"code": "candidate_audit_path_conflict", "path": path})
        for path in ("monitor.yaml", "whatwedo.jsonl"):
            classification, current_hash = self._classify(target, path, previous_managed)
            operations.append(
                {
                    "action": "create",
                    "path": path,
                    "classification": classification,
                    "current_sha256": current_hash,
                    "proposed_sha256": None,
                    "owner": "supervised-runtime",
                }
            )
            if classification != "absent":
                blockers.append({"code": "project_already_initialized", "path": path})
        operations.append(
            {
                "action": "git_commit",
                "path": ".",
                "classification": "not_applicable",
                "current_sha256": None,
                "proposed_sha256": None,
                "owner": "supervised-runtime",
            }
        )
        operations.sort(key=lambda item: (item["path"], item["action"]))
        blockers.sort(key=lambda item: (item["path"], item["code"]))
        return operations, blockers

    @staticmethod
    def _classify(
        target_root: Path,
        relative: str,
        previous_managed: Mapping[str, str],
        *,
        manifest_owned: bool = False,
    ) -> tuple[str, str | None]:
        CandidateWorkspace._validate_relative(relative)
        target = target_root / Path(relative)
        if not target.exists():
            return "absent", None
        if not target.is_file() or target.is_symlink():
            return "path_type_conflict", None
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if manifest_owned:
            return "unchanged_managed", actual
        expected = previous_managed.get(relative)
        if expected is None:
            return "user_owned", actual
        return ("unchanged_managed" if actual == expected else "modified_managed"), actual

    @staticmethod
    def _planned_operations_hash(operations: list[dict[str, Any]]) -> str:
        return hashlib.sha256(canonical_bytes({"operations": operations})).hexdigest()

    def _build_manifest(
        self,
        state: Mapping[str, Any],
        *,
        validation_fingerprint: str | None,
        generation_fingerprint: str | None,
    ) -> dict[str, Any]:
        generation = cast(dict[str, Any], state["generation"])
        manifest: dict[str, Any] = {
            "schema_version": "0.1.0",
            "candidate_id": state["candidate_id"],
            "candidate_revision": state["candidate_revision"],
            "status": state["status"],
            "project_uid": state["project_uid"],
            "target_project_root": state["target_project_root"],
            "candidate_content_hash": generation["candidate_content_hash"],
            "controller_manifest_hash": generation["controller_manifest_hash"],
            "generated_files": generation["generated_files"],
            "planned_operations": generation["planned_operations"],
            "planned_file_operations_hash": generation["planned_file_operations_hash"],
            "validation_fingerprint": validation_fingerprint,
            "generation_fingerprint": generation_fingerprint,
            "validation_report_sha256": None,
            "generation_report_sha256": None,
            "created_at": state["created_at"],
            "updated_at": state["updated_at"],
        }
        manifest["manifest_hash"] = self.calculate_manifest_hash(manifest)
        try:
            validate_instance(manifest, "schemas/candidate-manifest.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "candidate_manifest_invalid", "Candidate manifest failed its formal schema."
            ) from exc
        return manifest

    @staticmethod
    def calculate_manifest_hash(manifest: Mapping[str, Any]) -> str:
        """Hash the approval subject, excluding self and byte-level report metadata."""

        keys = (
            "candidate_id",
            "candidate_revision",
            "project_uid",
            "target_project_root",
            "candidate_content_hash",
            "controller_manifest_hash",
            "generated_files",
            "planned_operations",
            "planned_file_operations_hash",
            "validation_fingerprint",
            "generation_fingerprint",
        )
        subject = {key: copy.deepcopy(manifest.get(key)) for key in keys}
        return hashlib.sha256(canonical_bytes(subject)).hexdigest()

    def _replace_generated(self, files: Mapping[str, bytes]) -> None:
        if self.generated_root.exists():
            resolved = self.generated_root.resolve()
            if resolved.parent != self.path or resolved.name != "generated":
                raise SupervisedError("candidate_path_escape", "Generated root containment failed.")
            shutil.rmtree(resolved)
        self.generated_root.mkdir(parents=True)
        for relative, payload in sorted(files.items()):
            self._validate_relative(relative)
            target = (self.generated_root / Path(relative)).resolve()
            if not target.is_relative_to(self.generated_root):
                raise SupervisedError(
                    "candidate_path_escape", "Generated path escapes candidate root."
                )
            atomic_write_bytes(target, payload)

    def _generated_files_match(self, hashes: Mapping[str, str]) -> bool:
        for relative, expected in hashes.items():
            path = self.generated_root / Path(relative)
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                return False
        actual = {
            path.relative_to(self.generated_root).as_posix()
            for path in self.generated_root.rglob("*")
            if path.is_file()
        }
        return actual == set(hashes)

    def _read_generated_manifest(self) -> dict[str, Any]:
        try:
            value = json.loads(
                (self.generated_root / "controller_manifest.json").read_text(encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SupervisedError(
                "controller_manifest_invalid", "Generated Controller manifest is unreadable."
            ) from exc
        if not isinstance(value, dict):
            raise SupervisedError(
                "controller_manifest_invalid", "Generated manifest must be an object."
            )
        return cast(dict[str, Any], value)

    @staticmethod
    def _target_manifest(target: Path) -> dict[str, Any] | None:
        path = target / "controller_manifest.json"
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SupervisedError(
                "controller_manifest_invalid", "Existing Controller manifest is unreadable."
            ) from exc
        if not isinstance(value, dict) or not isinstance(value.get("managed_files"), list):
            raise SupervisedError(
                "controller_manifest_invalid", "Existing Controller manifest is invalid."
            )
        manifest = cast(dict[str, Any], value)
        try:
            validate_instance(manifest, "schemas/controller-manifest.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "controller_manifest_invalid",
                "Existing Controller manifest failed its formal schema.",
            ) from exc
        return manifest

    @staticmethod
    def _read_yaml_mapping(path: Path, code: str) -> dict[str, Any]:
        try:
            value = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            raise SupervisedError(code, f"{path.name} is unreadable.") from exc
        if not isinstance(value, dict):
            raise SupervisedError(code, f"{path.name} must be a mapping.")
        return cast(dict[str, Any], value)

    @classmethod
    def _validate_state(cls, state: Mapping[str, Any]) -> None:
        required = {
            "schema_version",
            "candidate_id",
            "candidate_revision",
            "status",
            "target_project_root",
            "project_uid",
            "created_at",
            "updated_at",
            "interview",
            "generation",
            "validation",
        }
        if set(state) != required or state["schema_version"] != "0.1.0":
            raise SupervisedError("candidate_state_invalid", "Candidate state shape is invalid.")
        cls._validate_uuid(state["candidate_id"], "candidate_id")
        if state["project_uid"] is not None:
            cls._validate_uuid(state["project_uid"], "project_uid")
        if state["status"] not in _CANDIDATE_STATUSES:
            raise SupervisedError("candidate_state_invalid", "Candidate status is invalid.")
        if not isinstance(state["candidate_revision"], int) or state["candidate_revision"] < 0:
            raise SupervisedError("candidate_state_invalid", "Candidate revision is invalid.")
        target = Path(cast(str, state["target_project_root"]))
        if not target.is_absolute() or target != target.resolve():
            raise SupervisedError(
                "candidate_state_invalid", "Candidate target root is not canonical."
            )
        interview = state["interview"]
        if not isinstance(interview, dict) or set(interview) != {
            "questions_and_answers",
            "sources",
            "decisions",
            "assumptions",
            "pending_questions",
            "input_file_hashes",
            "freeze_approved_hash",
            "resolved_questions",
        }:
            raise SupervisedError("candidate_state_invalid", "Interview state shape is invalid.")
        for field in (
            "questions_and_answers",
            "sources",
            "assumptions",
            "pending_questions",
        ):
            values = interview[field]
            if not isinstance(values, list) or not all(isinstance(item, dict) for item in values):
                raise SupervisedError(
                    "candidate_state_invalid", f"Interview field {field} must be a mapping array."
                )
        # B-04: Q&A entries must carry a real answer — a bare question_id is a
        # hollow shell that cannot close a blocking question.
        for qa in cast(list[Any], interview["questions_and_answers"]):
            qid = qa.get("question_id")
            answer = qa.get("answer")
            if not isinstance(qid, str) or not qid:
                raise SupervisedError(
                    "candidate_state_invalid", "Q&A entry is missing a question_id."
                )
            if not isinstance(answer, str) or not answer.strip():
                raise SupervisedError(
                    "candidate_state_invalid",
                    "Q&A entry is missing a substantive answer.",
                    details={"question_id": qid},
                )
        input_hashes = interview["input_file_hashes"]
        if not isinstance(input_hashes, dict) or not all(
            isinstance(path, str) and path and isinstance(digest, str)
            for path, digest in input_hashes.items()
        ):
            raise SupervisedError(
                "candidate_state_invalid", "Interview input file hashes are invalid."
            )
        for digest in input_hashes.values():
            cls._validate_hash(digest, "input_file_hash")
        freeze_hash = interview["freeze_approved_hash"]
        if freeze_hash is not None:
            cls._validate_hash(freeze_hash, "freeze_approved_hash")
        cls._validate_decisions(cast(list[Any], interview["decisions"]))
        # M2 fix: state-level question lifecycle invariant. A pending question
        # that is still listed without matching Q&A evidence is only legal in a
        # draft (the interview can continue); every other status requires the
        # pending set to be fully resolved by Q&A evidence. Hand-edited states
        # cannot smuggle an unresolved blocking question past the freeze gate.
        pending_ids = {
            cast(str, item.get("question_id"))
            for item in cast(list[Any], interview["pending_questions"])
            if isinstance(item.get("question_id"), str) and item.get("question_id")
        }
        qa_ids = {
            cast(str, qa.get("question_id"))
            for qa in cast(list[Any], interview["questions_and_answers"])
            if qa.get("question_id")
        }
        unresolved = sorted(qid for qid in pending_ids if qid not in qa_ids)
        if state["status"] != "draft" and unresolved:
            raise SupervisedError(
                "candidate_state_invalid",
                "Non-draft interview state contains unresolved pending questions.",
                details={"unresolved": unresolved},
            )
        generation = state["generation"]
        if state["status"] in {"draft", "frozen"}:
            if generation is not None:
                raise SupervisedError(
                    "candidate_state_invalid",
                    "Ungenerated candidate state contains generation data.",
                )
        elif not isinstance(generation, dict):
            raise SupervisedError(
                "candidate_state_invalid", "Generated candidate state lacks generation data."
            )
        validation = state["validation"]
        if state["status"] in {"validated", "validation-failed", "initialization-incomplete"}:
            if not isinstance(validation, dict):
                raise SupervisedError(
                    "candidate_state_invalid", "Validated candidate state lacks validation data."
                )
        elif state["status"] in {"draft", "frozen", "generated"} and validation is not None:
            raise SupervisedError(
                "candidate_state_invalid", "Unvalidated candidate state contains validation data."
            )

    @staticmethod
    def _validate_decisions(decisions: list[Any]) -> None:
        seen: set[tuple[str, int]] = set()
        latest_revisions: dict[str, int] = {}
        for raw in decisions:
            if not isinstance(raw, dict):
                raise SupervisedError(
                    "interview_decision_invalid", "Decision record must be a mapping."
                )
            item = cast(dict[str, Any], raw)
            required = {"decision_id", "revision", "status", "supersedes", "source", "subject_hash"}
            decision_id = item.get("decision_id")
            revision = item.get("revision")
            source = item.get("source")
            supersedes = item.get("supersedes")
            if (
                not required <= set(item)
                or item["status"] not in _DECISION_STATUSES
                or not isinstance(decision_id, str)
                or not decision_id
                or not isinstance(revision, int)
                or isinstance(revision, bool)
                or revision < 1
                or not isinstance(source, str)
                or not source
                or (supersedes is not None and not isinstance(supersedes, str))
            ):
                raise SupervisedError(
                    "interview_decision_invalid", "Decision record is incomplete."
                )
            previous_revision = latest_revisions.get(decision_id)
            expected_supersedes = (
                f"{decision_id}:{previous_revision}" if previous_revision is not None else None
            )
            if revision <= (previous_revision or 0) or supersedes != expected_supersedes:
                raise SupervisedError(
                    "interview_decision_invalid",
                    "Decision revisions must append monotonically and identify "
                    "what they supersede.",
                )
            latest_revisions[decision_id] = revision
            key = (decision_id, revision)
            if key in seen:
                raise SupervisedError(
                    "interview_decision_invalid", "Decision revisions must be unique."
                )
            seen.add(key)
            CandidateWorkspace._validate_hash(item["subject_hash"], "decision_subject_hash")
            # VUL-02 fix: subject_hash must bind the canonical decision subject so
            # records prove what was decided, not an arbitrary string.
            # B-03 fix: the canonical subject includes the decision's `subject`
            # payload (the actual approved content/answer), so two decisions that
            # differ in content can never share a hash.
            subject = item.get("subject")
            if subject is None:
                raise SupervisedError(
                    "interview_decision_invalid",
                    "Decision record is missing the subject payload.",
                    details={"decision_id": decision_id, "revision": revision},
                )
            canonical = json.dumps(
                {
                    "decision_id": decision_id,
                    "revision": revision,
                    "status": item["status"],
                    "source": source,
                    "supersedes": supersedes,
                    "subject": subject,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            if item["subject_hash"] != hashlib.sha256(canonical.encode()).hexdigest():
                raise SupervisedError(
                    "interview_decision_hash_unbound",
                    "Decision subject_hash does not bind the canonical decision subject.",
                    details={"decision_id": decision_id, "revision": revision},
                )

    @staticmethod
    def _validate_relative(path: str) -> None:
        posix = PurePosixPath(path)
        if not path or "\\" in path or posix.is_absolute() or ".." in posix.parts:
            raise SupervisedError(
                "candidate_path_invalid", "Candidate paths must be POSIX relatives."
            )

    @staticmethod
    def _validate_uuid(value: object, field: str) -> None:
        try:
            parsed = uuid.UUID(cast(str, value))
        except (TypeError, ValueError) as exc:
            raise SupervisedError("candidate_identity_invalid", f"{field} must be a UUID.") from exc
        if str(parsed) != value:
            raise SupervisedError(
                "candidate_identity_invalid", f"{field} must use canonical UUID text."
            )

    @staticmethod
    def _validate_hash(value: object, field: str) -> None:
        if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None:
            raise SupervisedError("candidate_hash_invalid", f"{field} must be a SHA-256.")

    @staticmethod
    def _timestamp(now: datetime | None) -> str:
        value = now or datetime.now(timezone.utc)
        if value.tzinfo is None or value.utcoffset() is None:
            raise SupervisedError(
                "clock_timezone_missing", "Candidate clock must be timezone-aware."
            )
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _yaml_bytes(value: Mapping[str, Any]) -> bytes:
        rendered = yaml.safe_dump(
            copy.deepcopy(dict(value)), allow_unicode=True, default_flow_style=False, sort_keys=True
        )
        return rendered.replace("\r\n", "\n").encode("utf-8")

    @classmethod
    def _write_yaml(cls, path: Path, value: Mapping[str, Any]) -> None:
        atomic_write_bytes(path, cls._yaml_bytes(value))

    def _log(self, action: str, details: Mapping[str, Any], now: datetime | None = None) -> None:
        record = {
            "occurred_at": self._timestamp(now),
            "action": action,
            "details": copy.deepcopy(dict(details)),
        }
        line = stable_json_bytes(record)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("ab") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
