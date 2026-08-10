"""Durable write-ahead files and local failsafe state."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import secrets
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from supervised_project.errors import SupervisedError
from supervised_project.resources.validation import validate_instance


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    """Replace one file atomically using a same-directory temporary file."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def stable_json_bytes(value: Mapping[str, Any]) -> bytes:
    """Serialize local metadata deterministically as UTF-8 JSON."""

    rendered = json.dumps(
        dict(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return (rendered + "\n").encode("utf-8")


class WalStore:
    """Own one transaction's immutable pending bytes and mutable journal."""

    def __init__(self, project_root: Path, transaction_id: str) -> None:
        try:
            parsed = uuid.UUID(transaction_id)
        except ValueError as exc:
            raise SupervisedError(
                "transaction_id_invalid", "transaction_id must be a UUID."
            ) from exc
        if str(parsed) != transaction_id:
            raise SupervisedError(
                "transaction_id_invalid",
                "transaction_id must use canonical UUID text.",
            )
        self.project_root = project_root.resolve()
        self.transaction_id = transaction_id
        self.relative_directory = Path(".logs/wal") / transaction_id
        self.directory = self.project_root / self.relative_directory
        self.journal_path = self.directory / "transaction.json"
        self.monitor_pending_path = self.directory / "monitor.yaml.tmp"
        self.ledger_pending_path = self.directory / "ledger-event.json"
        if not self.directory.resolve().is_relative_to(self.project_root):
            raise SupervisedError(
                "local_path_escape",
                "WAL path resolves outside the project root.",
            )

    @property
    def monitor_pending_relative(self) -> str:
        return self.monitor_pending_path.relative_to(self.project_root).as_posix()

    @property
    def ledger_pending_relative(self) -> str:
        return self.ledger_pending_path.relative_to(self.project_root).as_posix()

    def exists(self) -> bool:
        return self.journal_path.is_file()

    def prepare_pending(self, monitor_bytes: bytes, ledger_line: bytes) -> None:
        """Persist immutable payloads before publishing a prepared journal."""

        self.directory.mkdir(parents=True, exist_ok=True)
        if self.journal_path.exists():
            raise SupervisedError(
                "transaction_already_exists",
                "A WAL journal already exists for this transaction_id.",
            )
        atomic_write_bytes(self.monitor_pending_path, monitor_bytes)
        atomic_write_bytes(self.ledger_pending_path, ledger_line)

    def create(self, journal: Mapping[str, Any]) -> dict[str, Any]:
        """Publish the prepared journal after pending bytes are durable."""

        if self.journal_path.exists():
            raise SupervisedError(
                "transaction_already_exists",
                "A WAL journal already exists for this transaction_id.",
            )
        materialized = copy.deepcopy(dict(journal))
        self._validate(materialized)
        atomic_write_bytes(self.journal_path, stable_json_bytes(materialized))
        return materialized

    def read(self) -> dict[str, Any]:
        """Read a journal fail-closed and validate it against the frozen schema."""

        if not self.journal_path.is_file():
            raise SupervisedError(
                "transaction_not_found",
                f"No WAL journal exists for transaction {self.transaction_id}.",
            )
        try:
            value = json.loads(self.journal_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SupervisedError(
                "transaction_journal_invalid", "WAL journal is unreadable."
            ) from exc
        if not isinstance(value, dict):
            raise SupervisedError("transaction_journal_invalid", "WAL journal must be an object.")
        journal = cast(dict[str, Any], value)
        self._validate(journal)
        if journal["transaction_id"] != self.transaction_id:
            raise SupervisedError(
                "transaction_journal_mismatch",
                "WAL path and journal transaction_id do not match.",
            )
        return journal

    def write(self, journal: Mapping[str, Any]) -> dict[str, Any]:
        """Atomically persist one validated journal phase update."""

        materialized = copy.deepcopy(dict(journal))
        self._validate(materialized)
        if materialized["transaction_id"] != self.transaction_id:
            raise SupervisedError(
                "transaction_journal_mismatch",
                "Refusing to write a journal under another transaction_id.",
            )
        atomic_write_bytes(self.journal_path, stable_json_bytes(materialized))
        return materialized

    def read_pending(self) -> tuple[bytes, bytes]:
        """Return the exact monitor and ledger bytes recorded at prepare time."""

        try:
            return self.monitor_pending_path.read_bytes(), self.ledger_pending_path.read_bytes()
        except OSError as exc:
            raise SupervisedError(
                "transaction_pending_missing",
                "A WAL pending payload is missing or unreadable.",
            ) from exc

    @staticmethod
    def _validate(journal: dict[str, Any]) -> None:
        try:
            validate_instance(journal, "schemas/transaction.schema.json")
        except Exception as exc:
            raise SupervisedError(
                "transaction_journal_invalid",
                "WAL journal does not satisfy transaction.schema.json.",
            ) from exc


class FailsafeStore:
    """Persist clone-local uncertainty without claiming a shared transition."""

    relative_path = Path(".logs/failsafe.json")

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self.path = self.project_root / self.relative_path
        if not self.path.parent.resolve().is_relative_to(self.project_root):
            raise SupervisedError(
                "local_path_escape",
                "Failsafe path resolves outside the project root.",
            )

    def is_latched(self) -> bool:
        return self.path.is_file()

    def read(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SupervisedError(
                "failsafe_invalid", "The local failsafe latch is unreadable."
            ) from exc
        if not isinstance(value, dict):
            raise SupervisedError("failsafe_invalid", "The local failsafe latch must be an object.")
        latch = cast(dict[str, Any], value)
        stored_hash = latch.get("latch_hash")
        materialized = copy.deepcopy(latch)
        materialized.pop("latch_hash", None)
        expected_hash = hashlib.sha256(stable_json_bytes(materialized)).hexdigest()
        required = {
            "schema_version",
            "effective_state",
            "code",
            "message",
            "latched_at",
            "transaction_id",
            "details",
            "latch_hash",
        }
        if (
            set(latch) != required
            or latch.get("schema_version") != "0.1.0"
            or latch.get("effective_state") != "blocked"
            or stored_hash != expected_hash
        ):
            raise SupervisedError(
                "failsafe_invalid",
                "The local failsafe latch failed its integrity check.",
            )
        return latch

    def latch(
        self,
        *,
        code: str,
        message: str,
        latched_at: str,
        transaction_id: str | None,
        details: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        value: dict[str, Any] = {
            "schema_version": "0.1.0",
            "effective_state": "blocked",
            "code": code,
            "message": message,
            "latched_at": latched_at,
            "transaction_id": transaction_id,
            "details": dict(details or {}),
        }
        value["latch_hash"] = hashlib.sha256(stable_json_bytes(value)).hexdigest()
        atomic_write_bytes(self.path, stable_json_bytes(value))
        return value

    def clear_recovered_initialization(self, transaction_id: str) -> bool:
        """Clear only the exact initialization latch after proven WAL recovery."""

        latch = self.read()
        if latch is None:
            return False
        if (
            latch["code"] != "initialization_incomplete"
            or latch["transaction_id"] != transaction_id
        ):
            return False
        self.path.unlink()
        return True
