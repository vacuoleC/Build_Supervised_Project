"""Codex lifecycle hook for supervised automation projects.

The hook is intentionally conservative: it activates only for a directory whose
nearest AGENTS.md (or .automation-supervisor.json) explicitly declares
``automation_supervisor: active|blocked|complete``.  It never writes project
files.  An active automation project is deliberately continued on every Stop
event; terminal states receive one final reporting pass and then stop.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


STATUS_PATTERN = re.compile(
    r"^\s*automation_supervisor\s*:\s*(active|blocked|complete|paused)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
AUTOMATION_STATE_PATTERN = re.compile(
    r"^\s*automation_state\s*:\s*[\"']?([a-z0-9_]+)[\"']?\s*$",
    re.IGNORECASE | re.MULTILINE,
)
REGISTRY_PATH = Path.home() / ".codex" / "automation-supervisor-projects.json"
AUDIT_LOG_PATH = Path.home() / ".codex" / "automation-supervisor-hook.log"
CURSOR_PATH = Path.home() / ".codex" / "automation-supervisor-continuations.json"
SCRIPT_REVISION = "2026-07-31-progress-guard"


def read_json() -> dict[str, Any]:
    try:
        value = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError):
        return {}
    return value if isinstance(value, dict) else {}


def load_status(directory: Path) -> tuple[str, Path] | None:
    marker = directory / ".automation-supervisor.json"
    if marker.is_file():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            status = str(data.get("status", "")).lower()
            if status in {"active", "blocked", "complete"}:
                return status, directory
        except (json.JSONDecodeError, OSError):
            pass

    agents = directory / "AGENTS.md"
    if agents.is_file():
        try:
            content = agents.read_text(encoding="utf-8")
        except OSError:
            content = ""
        # The task-level runtime state is more specific than the long-lived
        # supervisor setting.  For example, an active project can be blocked
        # awaiting SSH credentials without changing its overall contract.
        state_match = AUTOMATION_STATE_PATTERN.search(content)
        if state_match:
            state = state_match.group(1).lower()
            if state == "active" or state.startswith("blocked") or state.startswith("complete"):
                return ("blocked" if state.startswith("blocked") else state, directory)
        match = STATUS_PATTERN.search(content)
        if match:
            return match.group(1).lower(), directory
    return None


def discover(cwd: str, session_id: str) -> tuple[str, Path] | None:
    try:
        current = Path(cwd).resolve()
    except OSError:
        return None
    for directory in (current, *current.parents):
        status = load_status(directory)
        if status:
            return status
    for entry in registered_projects():
        workspace = entry.get("workspace")
        task_root = entry.get("task_root")
        if not isinstance(workspace, str) or not isinstance(task_root, str):
            continue
        # A workspace may be shared by several Codex threads.  An optional
        # session_id therefore scopes an external task-root mapping to its
        # intended task and prevents this global hook from affecting siblings.
        required_session = entry.get("session_id")
        if required_session is not None and required_session != session_id:
            continue
        try:
            workspace_path = Path(workspace).resolve()
            candidate = Path(task_root).resolve()
            current.relative_to(workspace_path)
        except (OSError, ValueError):
            continue
        status = load_status(candidate)
        if status:
            return status
    return None


def registered_projects() -> list[dict[str, Any]]:
    try:
        payload = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    projects = payload.get("projects", []) if isinstance(payload, dict) else []
    if not isinstance(projects, list):
        return []
    entries = [entry for entry in projects if isinstance(entry, dict)]
    return sorted(entries, key=lambda item: len(str(item.get("workspace", ""))), reverse=True)


def compact_context(root: Path, status: str) -> dict[str, Any]:
    required = ["AGENTS.md", "whatwedo.md", ".log/plan.log", ".log/terminal.log", ".log/git.log"]
    for candidate in (root, *root.parents):
        clinerules = candidate / ".clinerules"
        if clinerules.is_dir():
            required.append(str(clinerules / "*.md"))
            break
    message = (
        f"Automation supervisor ({status}) for {root}. After compaction, read "
        + ", ".join(required)
        + ". Reconstruct the event tree and resume the current authorized event. "
        "A Git commit is an audit boundary, not a reason to end the event or the model turn."
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": message,
        }
    }


def is_remote_monitor_checkpoint(root: Path) -> bool:
    """Recognise an active project deliberately waiting on a known remote job."""
    agents = root / "AGENTS.md"
    try:
        content = agents.read_text(encoding="utf-8")
    except OSError:
        return False
    match = AUTOMATION_STATE_PATTERN.search(content)
    return bool(match and match.group(1).lower().startswith("active_remote_"))


def git_head(root: Path) -> str:
    """Return the committed project revision without mutating the worktree."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "<unavailable>"
    return completed.stdout.strip() if completed.returncode == 0 else "<unavailable>"


def progress_fingerprint(root: Path) -> str:
    """Fingerprint committed progress and the machine-readable event state."""
    digest = hashlib.sha256()
    path = root / "AGENTS.md"
    try:
        content = path.read_bytes()
    except OSError:
        content = b"<unreadable>"
    digest.update(b"AGENTS.md\0")
    digest.update(content)
    digest.update(b"\0git_head\0")
    digest.update(git_head(root).encode("utf-8"))
    digest.update(b"\0")
    return digest.hexdigest()


def load_cursors() -> dict[str, dict[str, str]]:
    try:
        payload = json.loads(CURSOR_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    cursors = payload.get("cursors", {}) if isinstance(payload, dict) else {}
    if not isinstance(cursors, dict):
        return {}
    return {
        key: value
        for key, value in cursors.items()
        if isinstance(key, str) and isinstance(value, dict)
    }


def save_cursors(cursors: dict[str, dict[str, str]]) -> bool:
    try:
        CURSOR_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = CURSOR_PATH.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"schema_version": 1, "cursors": cursors}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        temporary.replace(CURSOR_PATH)
        return True
    except OSError:
        return False


def take_active_continuation(root: Path, event: dict[str, Any]) -> tuple[bool, str]:
    """Allow one Stop continuation per durable event state, then fail closed."""
    session = str(event.get("session_id") or root)
    fingerprint = progress_fingerprint(root)
    cursors = load_cursors()
    previous = cursors.get(session, {})
    if previous.get("root") == str(root) and previous.get("fingerprint") == fingerprint:
        return False, fingerprint
    cursors[session] = {
        "root": str(root),
        "fingerprint": fingerprint,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    # If persistence is unavailable, do not create an unbounded continuation.
    return save_cursors(cursors), fingerprint


def stop_response(root: Path, status: str, event: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    # Terminal or deliberately paused states must never create an extra model
    # turn.  The task itself is responsible for its final report / one explicit
    # request before it writes the state; this prevents Stop-hook ping-pong.
    if status in {"blocked", "complete", "paused"}:
        return {"continue": True}, None

    if status == "active":
        # A known remote long task is supervised by its recurring heartbeat.
        # Injecting another immediate turn after a checkpoint only creates
        # duplicate polls; it must not restart or obscure the remote job.
        if is_remote_monitor_checkpoint(root):
            return {"continue": True}, None
        may_continue, fingerprint = take_active_continuation(root, event)
        if not may_continue:
            return {"continue": True}, fingerprint
        reason = (
            f"Automation is active for {root}. Resume its current event rather than restarting "
            "unknown work. A Git atomic commit is an audit boundary, never a conversational "
            "boundary: keep working through all safe substeps and make as many independently "
            "validated commits as the event needs. Do not send a final response, status-only "
            "report, or wait after a commit. End this turn only when the event is complete, "
            "the machine-readable state has been changed to blocked/complete/paused, or a "
            "real context/time limit requires a checkpoint. In that last case, record the exact "
            "resume command, remaining substeps, ledger/log state, and Git state before ending."
        )
        return {"decision": "block", "reason": reason}, fingerprint

    return {"continue": True}, None


def audit(
    event: dict[str, Any],
    found: tuple[str, Path] | None,
    response: dict[str, Any],
    fingerprint: str | None = None,
) -> None:
    """Record hook routing decisions without making hook failure user-visible."""
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "revision": SCRIPT_REVISION,
        "event": event.get("hook_event_name"),
        "session_id": event.get("session_id"),
        "cwd": event.get("cwd"),
        "stop_hook_active": event.get("stop_hook_active"),
        "project_status": found[0] if found else None,
        "project_root": str(found[1]) if found else None,
        "decision": response.get("decision"),
        "continue": response.get("continue"),
        "progress_fingerprint": fingerprint,
    }
    try:
        with AUDIT_LOG_PATH.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main() -> int:
    event = read_json()
    found = discover(str(event.get("cwd", "")), str(event.get("session_id", "")))
    if not found:
        response = {"continue": True}
        audit(event, None, response)
        print(json.dumps(response, ensure_ascii=False))
        return 0

    status, root = found
    if status == "paused":
        response = {"continue": True}
        fingerprint = None
    elif event.get("hook_event_name") == "SessionStart":
        response = compact_context(root, status)
        fingerprint = None
    elif event.get("hook_event_name") == "Stop":
        response, fingerprint = stop_response(root, status, event)
    else:
        response = {"continue": True}
        fingerprint = None
    audit(event, found, response, fingerprint)
    print(json.dumps(response, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
