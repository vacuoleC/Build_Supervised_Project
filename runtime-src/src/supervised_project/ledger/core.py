"""Canonical ledger construction, validation, and integrity checks."""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import rfc8785

from supervised_project.errors import SupervisedError
from supervised_project.resources.validation import validate_instance

MAX_INLINE_RECORD_SIZE = 262_144
TERMINAL_PROJECT_STATES = frozenset({"cancelled", "complete"})


def canonical_bytes(value: Mapping[str, Any]) -> bytes:
    """Serialize a mapping with RFC 8785 JCS or raise a stable error."""

    try:
        return rfc8785.dumps(dict(value))
    except (rfc8785.CanonicalizationError, TypeError, ValueError) as exc:
        raise SupervisedError(
            "canonicalization_failed",
            "The value cannot be represented as RFC 8785 canonical JSON.",
        ) from exc


def calculate_record_hash(record: Mapping[str, Any]) -> str:
    """Calculate SHA-256 over the canonical record excluding record_hash."""

    materialized = copy.deepcopy(dict(record))
    materialized.pop("record_hash", None)
    return hashlib.sha256(canonical_bytes(materialized)).hexdigest()


def finalize_record(record_without_hash: Mapping[str, Any]) -> dict[str, Any]:
    """Add record_hash and validate the complete ledger event."""

    record = copy.deepcopy(dict(record_without_hash))
    record.pop("record_hash", None)
    record["record_hash"] = calculate_record_hash(record)
    try:
        validate_instance(record, "schemas/ledger-event.schema.json")
    except Exception as exc:
        raise SupervisedError(
            "ledger_invalid_record",
            "Ledger event does not satisfy ledger-event.schema.json.",
        ) from exc
    line = canonical_bytes(record) + b"\n"
    if len(line) > MAX_INLINE_RECORD_SIZE:
        raise SupervisedError(
            "ledger_record_too_large",
            f"Ledger record exceeds {MAX_INLINE_RECORD_SIZE} bytes.",
        )
    return record


def serialize_record(record: Mapping[str, Any]) -> bytes:
    """Validate record shape, hash, size, and emit one canonical JSONL line."""

    materialized = dict(record)
    try:
        validate_instance(materialized, "schemas/ledger-event.schema.json")
    except Exception as exc:
        raise SupervisedError(
            "ledger_invalid_record",
            "Ledger event does not satisfy ledger-event.schema.json.",
        ) from exc
    expected_hash = calculate_record_hash(materialized)
    if materialized["record_hash"] != expected_hash:
        raise SupervisedError(
            "ledger_record_hash_mismatch",
            "Ledger record_hash does not match its canonical payload.",
        )
    line = canonical_bytes(materialized) + b"\n"
    if len(line) > MAX_INLINE_RECORD_SIZE:
        raise SupervisedError(
            "ledger_record_too_large",
            f"Ledger record exceeds {MAX_INLINE_RECORD_SIZE} bytes.",
        )
    return line


@dataclass(frozen=True)
class LedgerSnapshot:
    """A fully validated ledger and indexes derived from it."""

    records: tuple[dict[str, Any], ...]
    raw: bytes
    idempotency_index: Mapping[str, dict[str, Any]]
    approval_use_counts: Mapping[str, int]

    @property
    def head(self) -> dict[str, Any] | None:
        return self.records[-1] if self.records else None

    def approval_use_count(self, approval_id: str) -> int:
        return self.approval_use_counts.get(approval_id, 0)


class LedgerStore:
    """Read-only ledger verification plus deterministic append preparation."""

    relative_path = Path("whatwedo.jsonl")

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self.path = self.project_root / self.relative_path

    def read(self, *, required: bool = True) -> LedgerSnapshot:
        """Validate every line, hash link, sequence, epoch, and canonical encoding."""

        if not self.path.exists():
            if required:
                raise SupervisedError(
                    "ledger_missing",
                    "The canonical project ledger does not exist.",
                    recovery_command="supervised repair --resume-initialization",
                )
            return LedgerSnapshot((), b"", {}, {})
        raw = self.path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            raise SupervisedError(
                "ledger_partial_record", "Ledger does not end at a JSONL boundary."
            )
        records: list[dict[str, Any]] = []
        idempotency: dict[str, dict[str, Any]] = {}
        triggering_idempotency: dict[str, dict[str, Any]] = {}
        approval_uses: dict[str, int] = {}
        for line_number, line in enumerate(raw.splitlines(), start=1):
            if not line:
                raise SupervisedError(
                    "ledger_blank_line",
                    "Blank lines are forbidden in the canonical ledger.",
                    details={"line": line_number},
                )
            if len(line) + 1 > MAX_INLINE_RECORD_SIZE:
                raise SupervisedError(
                    "ledger_record_too_large",
                    f"Ledger line {line_number} exceeds the inline record limit.",
                )
            try:
                value = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise SupervisedError(
                    "ledger_invalid_json",
                    f"Ledger line {line_number} is not valid UTF-8 JSON.",
                ) from exc
            if not isinstance(value, dict):
                raise SupervisedError(
                    "ledger_invalid_record", "Every ledger line must be an object."
                )
            record = cast(dict[str, Any], value)
            if canonical_bytes(record) != line:
                raise SupervisedError(
                    "ledger_noncanonical_record",
                    f"Ledger line {line_number} is not RFC 8785 canonical JSON.",
                )
            try:
                serialize_record(record)
            except Exception as exc:
                if isinstance(exc, SupervisedError):
                    raise
                raise SupervisedError(
                    "ledger_invalid_record",
                    f"Ledger line {line_number} does not satisfy the event schema.",
                ) from exc
            self._validate_position(records, record)
            key = cast(str, record["idempotency_key"])
            if key in idempotency or key in triggering_idempotency:
                raise SupervisedError(
                    "ledger_duplicate_idempotency_key",
                    f"Ledger repeats idempotency key {key!r}.",
                )
            idempotency[key] = record
            self._index_triggering_request(record, idempotency, triggering_idempotency)
            self._index_approval_consumptions(record, approval_uses)
            records.append(record)
        return LedgerSnapshot(tuple(records), raw, idempotency, approval_uses)

    def build_record(
        self,
        event: Mapping[str, Any],
        snapshot: LedgerSnapshot,
    ) -> dict[str, Any]:
        """Assign the next sequence and hash link to an event payload."""

        record = copy.deepcopy(dict(event))
        head = snapshot.head
        epoch = cast(int, record["lifecycle_epoch"])
        if head is None:
            if epoch != 1:
                raise SupervisedError("ledger_genesis_epoch_invalid", "Genesis epoch must be 1.")
            record["sequence"] = 1
            record["previous_record_hash"] = None
        else:
            head_epoch = cast(int, head["lifecycle_epoch"])
            if epoch == head_epoch:
                record["sequence"] = cast(int, head["sequence"]) + 1
            elif epoch == head_epoch + 1:
                if head.get("state_after") not in TERMINAL_PROJECT_STATES:
                    raise SupervisedError(
                        "ledger_epoch_not_terminal",
                        "A new epoch requires the previous epoch's final record to be terminal.",
                    )
                record["sequence"] = 1
            else:
                raise SupervisedError(
                    "ledger_epoch_discontinuity",
                    "Lifecycle epochs must remain equal or increment by exactly one.",
                )
            record["previous_record_hash"] = cast(str, head["record_hash"])
            if record["project_uid"] != head["project_uid"]:
                raise SupervisedError(
                    "ledger_project_uid_mismatch",
                    "A ledger may contain exactly one immutable project_uid.",
                )
        return finalize_record(record)

    @staticmethod
    def bytes_after_append(snapshot: LedgerSnapshot, record: Mapping[str, Any]) -> bytes:
        """Construct the complete post-append ledger bytes."""

        return snapshot.raw + serialize_record(record)

    @staticmethod
    def _validate_position(
        prior_records: list[dict[str, Any]],
        record: Mapping[str, Any],
    ) -> None:
        if not prior_records:
            if record["lifecycle_epoch"] != 1 or record["sequence"] != 1:
                raise SupervisedError(
                    "ledger_genesis_position_invalid", "Genesis must be epoch 1 sequence 1."
                )
            if record["previous_record_hash"] is not None:
                raise SupervisedError(
                    "ledger_genesis_hash_invalid", "Genesis previous hash must be null."
                )
            return
        previous = prior_records[-1]
        if record["project_uid"] != previous["project_uid"]:
            raise SupervisedError(
                "ledger_project_uid_mismatch", "project_uid changed within ledger."
            )
        if record["previous_record_hash"] != previous["record_hash"]:
            raise SupervisedError(
                "ledger_chain_broken", "previous_record_hash does not match the head."
            )
        epoch = cast(int, record["lifecycle_epoch"])
        previous_epoch = cast(int, previous["lifecycle_epoch"])
        if epoch == previous_epoch:
            if record["sequence"] != cast(int, previous["sequence"]) + 1:
                raise SupervisedError(
                    "ledger_sequence_gap", "Sequence is not strictly consecutive."
                )
            return
        if epoch != previous_epoch + 1 or record["sequence"] != 1:
            raise SupervisedError("ledger_epoch_discontinuity", "Invalid epoch boundary.")
        if previous.get("state_after") not in TERMINAL_PROJECT_STATES:
            raise SupervisedError(
                "ledger_epoch_not_terminal", "Previous epoch did not end terminally."
            )

    @staticmethod
    def _index_approval_consumptions(
        record: Mapping[str, Any],
        counts: dict[str, int],
    ) -> None:
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return
        consumptions = payload.get("approval_consumptions", [])
        if not isinstance(consumptions, list):
            return
        consumed_ids: list[str] = []
        for value in consumptions:
            if not isinstance(value, dict) or value.get("applied") is not True:
                continue
            approval_id = value.get("approval_id")
            expected_count = value.get("expected_used_count")
            next_count = value.get("next_used_count")
            if (
                not isinstance(approval_id, str)
                or not isinstance(expected_count, int)
                or not isinstance(next_count, int)
            ):
                raise SupervisedError(
                    "ledger_approval_consumption_invalid",
                    "Ledger approval consumption is malformed.",
                )
            if approval_id in consumed_ids:
                raise SupervisedError(
                    "ledger_approval_consumption_duplicate",
                    "One ledger record may consume an approval at most once.",
                )
            ledger_count = counts.get(approval_id, 0)
            if expected_count != ledger_count or next_count != ledger_count + 1:
                raise SupervisedError(
                    "ledger_approval_use_gap",
                    "Approval consumption count is not consecutive.",
                )
            counts[approval_id] = next_count
            consumed_ids.append(approval_id)
        if consumed_ids:
            approval_ids = record.get("approval_ids")
            if not isinstance(approval_ids, list) or set(approval_ids) != set(consumed_ids):
                raise SupervisedError(
                    "ledger_approval_binding_mismatch",
                    "approval_ids do not match applied approval consumptions.",
                )

    @staticmethod
    def _index_triggering_request(
        record: Mapping[str, Any],
        primary: Mapping[str, dict[str, Any]],
        aliases: dict[str, dict[str, Any]],
    ) -> None:
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return
        binding = payload.get("triggering_request")
        if binding is None:
            return
        required = {
            "idempotency_key",
            "transaction_id",
            "record_id",
            "request_intent_hash",
        }
        if not isinstance(binding, dict) or set(binding) != required:
            raise SupervisedError(
                "ledger_triggering_request_invalid",
                "Guard-triggering request binding is malformed.",
            )
        key = binding.get("idempotency_key")
        transaction_id = binding.get("transaction_id")
        record_id = binding.get("record_id")
        intent_hash = binding.get("request_intent_hash")
        try:
            identifiers_valid = all(
                isinstance(value, str) and str(uuid.UUID(value)) == value
                for value in (transaction_id, record_id)
            )
        except ValueError:
            identifiers_valid = False
        if (
            not isinstance(key, str)
            or len(key) < 16
            or not identifiers_valid
            or not isinstance(intent_hash, str)
            or len(intent_hash) != 64
            or any(character not in "0123456789abcdef" for character in intent_hash)
        ):
            raise SupervisedError(
                "ledger_triggering_request_invalid",
                "Guard-triggering request idempotency key is invalid.",
            )
        if key in primary or key in aliases:
            raise SupervisedError(
                "ledger_duplicate_idempotency_key",
                f"Ledger repeats idempotency key {key!r} through a triggering request.",
            )
        aliases[key] = cast(dict[str, Any], record)
