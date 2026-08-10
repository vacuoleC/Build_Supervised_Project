"""Local primary-writer lease used by the transaction CAS boundary."""

from __future__ import annotations

import json
import os
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from supervised_project.errors import SupervisedError


@dataclass(frozen=True)
class LeaseRecord:
    project_uid: str
    workspace_instance_id: str
    lease_id: str
    acquired_at: str
    heartbeat_at: str
    expires_at: str
    nonce: str

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> LeaseRecord:
        if value.get("schema_version") != "0.1.0":
            raise SupervisedError("lease_invalid", "Unsupported lease schema version.")
        try:
            record = cls(
                project_uid=cast(str, value["project_uid"]),
                workspace_instance_id=cast(str, value["workspace_instance_id"]),
                lease_id=cast(str, value["lease_id"]),
                acquired_at=cast(str, value["acquired_at"]),
                heartbeat_at=cast(str, value["heartbeat_at"]),
                expires_at=cast(str, value["expires_at"]),
                nonce=cast(str, value["nonce"]),
            )
        except KeyError as exc:
            raise SupervisedError("lease_invalid", "Lease is missing required fields.") from exc
        try:
            for identifier in (record.project_uid, record.workspace_instance_id, record.lease_id):
                if str(uuid.UUID(identifier)) != identifier:
                    raise ValueError("noncanonical UUID")
            acquired = _parse_timestamp(record.acquired_at)
            heartbeat = _parse_timestamp(record.heartbeat_at)
            expires = _parse_timestamp(record.expires_at)
            if not record.nonce or heartbeat < acquired or expires <= heartbeat:
                raise ValueError("invalid lease ordering or nonce")
        except (TypeError, ValueError) as exc:
            raise SupervisedError(
                "lease_invalid",
                "Lease identifiers, timestamps, or ordering are invalid.",
            ) from exc
        return record

    def as_dict(self) -> dict[str, Any]:
        return {"schema_version": "0.1.0", **self.__dict__}

    def is_active(self, now: datetime) -> bool:
        return _parse_timestamp(self.expires_at) > now.astimezone(timezone.utc)


class LeaseStore:
    """Read, acquire, validate, and release the clone-local lease."""

    relative_path = Path(".logs/lease.json")

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self.path = self.project_root / self.relative_path
        if not self.path.parent.resolve().is_relative_to(self.project_root):
            raise SupervisedError(
                "local_path_escape",
                "Lease path resolves outside the project root.",
            )

    def read(self) -> LeaseRecord | None:
        if not self.path.exists():
            return None
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SupervisedError("lease_invalid", "Local lease cannot be parsed.") from exc
        if not isinstance(value, dict):
            raise SupervisedError("lease_invalid", "Local lease must be an object.")
        return LeaseRecord.from_mapping(cast(dict[str, Any], value))

    def acquire(
        self,
        *,
        project_uid: str,
        workspace_instance_id: str,
        lease_id: str,
        now: datetime,
        takeover_approved: bool,
        duration: timedelta = timedelta(minutes=5),
    ) -> tuple[LeaseRecord, bool, bool]:
        """Return lease, whether newly written, and whether one was live beforehand."""

        if now.tzinfo is None or duration <= timedelta(0):
            raise SupervisedError(
                "lease_time_invalid",
                "Lease acquisition requires an aware clock and positive duration.",
            )
        existing = self.read()
        live_before = existing is not None and existing.is_active(now)
        if existing is not None and live_before:
            if (
                existing.project_uid == project_uid
                and existing.workspace_instance_id == workspace_instance_id
                and existing.lease_id == lease_id
            ):
                return existing, False, True
            raise SupervisedError(
                "lease_conflict",
                "Another live local writer lease exists.",
                details={"lease_id": existing.lease_id},
            )
        if existing is not None and not takeover_approved:
            raise SupervisedError(
                "takeover_approval_required",
                "An expired lease requires explicit takeover approval before replacement.",
            )
        timestamp = _timestamp(now)
        record = LeaseRecord(
            project_uid=project_uid,
            workspace_instance_id=workspace_instance_id,
            lease_id=lease_id,
            acquired_at=timestamp,
            heartbeat_at=timestamp,
            expires_at=_timestamp(now + duration),
            nonce=secrets.token_hex(16),
        )
        record = LeaseRecord.from_mapping(record.as_dict())
        self._atomic_write(record.as_dict())
        return record, True, live_before

    def assert_owner(
        self,
        *,
        project_uid: str,
        workspace_instance_id: str,
        lease_id: str,
        now: datetime,
    ) -> LeaseRecord:
        if now.tzinfo is None:
            raise SupervisedError("lease_time_invalid", "Lease checks require an aware clock.")
        record = self.read()
        if record is None or not record.is_active(now):
            raise SupervisedError("lease_missing_or_expired", "No live writer lease is available.")
        if (
            record.project_uid != project_uid
            or record.workspace_instance_id != workspace_instance_id
            or record.lease_id != lease_id
        ):
            raise SupervisedError("lease_owner_mismatch", "Request does not own the local lease.")
        return record

    def release(self, lease_id: str) -> None:
        record = self.read()
        if record is None:
            return
        if record.lease_id != lease_id:
            raise SupervisedError("lease_owner_mismatch", "Refusing to release another lease.")
        self.path.unlink(missing_ok=True)

    def _atomic_write(self, value: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f"{self.path.name}.{secrets.token_hex(8)}.tmp")
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        try:
            with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)


def _timestamp(value: datetime) -> str:
    normalized = value.astimezone(timezone.utc)
    return normalized.isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("lease timestamp is timezone-naive")
    return parsed.astimezone(timezone.utc)
