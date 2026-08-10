"""Local adapter event evidence and one-turn reentry protection."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from filelock import FileLock, Timeout

from supervised_project.errors import SupervisedError
from supervised_project.ledger import canonical_bytes
from supervised_project.transactions.wal import atomic_write_bytes, stable_json_bytes


def adapter_log_root(project_root: Path, adapter_id: str) -> Path:
    """Return the canonical project-local, untracked adapter log root."""

    return project_root.resolve() / ".logs" / "adapters" / adapter_id


class HookAuditStore:
    """Append redacted hook receipts without persisting host payload contents."""

    def __init__(self, project_root: Path, adapter_id: str) -> None:
        self.path = adapter_log_root(project_root, adapter_id) / "events.jsonl"
        self.lock_path = self.path.with_suffix(".lock")
        self.adapter_id = adapter_id

    def append(
        self,
        event: Mapping[str, Any],
        *,
        event_name: str,
        session_id: str,
        observed_at: str,
    ) -> dict[str, Any]:
        """Persist only routing evidence, stable flags, and a digest of raw input."""

        receipt: dict[str, Any] = {
            "event_id": str(uuid.uuid4()),
            "adapter_id": self.adapter_id,
            "event_name": event_name,
            "session_id": session_id,
            "observed_at": observed_at,
            "event_digest": hashlib.sha256(canonical_bytes(dict(event))).hexdigest(),
            "stop_hook_active": bool(event.get("stop_hook_active", False)),
            "source": event.get("source") if isinstance(event.get("source"), str) else None,
            "trigger": event.get("trigger") if isinstance(event.get("trigger"), str) else None,
            "host_version": _host_version(event),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with FileLock(str(self.lock_path), timeout=10), self.path.open("ab") as stream:
                stream.write(stable_json_bytes(receipt))
                stream.flush()
        except Timeout as exc:
            raise SupervisedError(
                "adapter_audit_lock_timeout", "The local adapter audit is busy."
            ) from exc
        return receipt

    def read(self) -> tuple[dict[str, Any], ...]:
        """Read every valid receipt; corruption is never silently skipped."""

        if not self.path.exists():
            return ()
        records: list[dict[str, Any]] = []
        try:
            for line in self.path.read_text(encoding="utf-8").splitlines():
                value = json.loads(line)
                if not isinstance(value, dict) or value.get("adapter_id") != self.adapter_id:
                    raise ValueError("invalid adapter receipt")
                records.append(cast(dict[str, Any], value))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise SupervisedError(
                "adapter_audit_invalid", "The local adapter event audit is invalid."
            ) from exc
        return tuple(records)


class ReentryStore:
    """Allow at most one automatic continuation per session and monitor revision."""

    def __init__(self, project_root: Path, adapter_id: str) -> None:
        root = adapter_log_root(project_root, adapter_id)
        self.path = root / "reentry.json"
        self.lock_path = root / "reentry.lock"

    def issue(
        self,
        *,
        project_uid: str,
        workspace_instance_id: str,
        session_id: str,
        hook_event: str,
        monitor_revision: int,
        expires_at: str,
        now: datetime,
    ) -> str | None:
        """Issue a token once; return null for a repeated live binding."""

        binding = {
            "project_uid": project_uid,
            "workspace_instance_id": workspace_instance_id,
            "session_id": session_id,
            "hook_event": hook_event,
            "monitor_revision": monitor_revision,
        }
        binding_digest = hashlib.sha256(canonical_bytes(binding)).hexdigest()
        try:
            expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise SupervisedError("reentry_expiry_invalid", "Reentry expiry is invalid.") from exc
        if expiry.tzinfo is None or expiry.utcoffset() is None:
            raise SupervisedError(
                "reentry_expiry_invalid", "Reentry expiry must include a UTC offset."
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with FileLock(str(self.lock_path), timeout=10):
                records = self._read_unlocked()
                live = [
                    item
                    for item in records
                    if _parse_timestamp(cast(str, item["expires_at"])) > now
                ]
                if any(item.get("binding_digest") == binding_digest for item in live):
                    return None
                token = str(uuid.uuid4())
                live.append(
                    {
                        **binding,
                        "binding_digest": binding_digest,
                        "token_digest": hashlib.sha256(token.encode("utf-8")).hexdigest(),
                        "expires_at": expiry.astimezone(timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z"),
                    }
                )
                atomic_write_bytes(self.path, stable_json_bytes({"records": live}))
                return token
        except Timeout as exc:
            raise SupervisedError(
                "adapter_reentry_lock_timeout", "The local reentry guard is busy."
            ) from exc

    def _read_unlocked(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or set(value) != {"records"}:
                raise ValueError("invalid reentry document")
            records = value["records"]
            if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
                raise ValueError("invalid reentry records")
            return cast(list[dict[str, Any]], records)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise SupervisedError(
                "adapter_reentry_invalid", "The local reentry guard is invalid."
            ) from exc


def _host_version(event: Mapping[str, Any]) -> str | None:
    for key in ("codex_version", "claude_version", "clineVersion", "host_version"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _parse_timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SupervisedError(
            "adapter_reentry_invalid", "A stored reentry timestamp is invalid."
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SupervisedError(
            "adapter_reentry_invalid", "A stored reentry timestamp lacks a timezone."
        )
    return parsed
