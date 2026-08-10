"""Register the task directory that a global Codex automation hook should supervise."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


REGISTRY_PATH = Path.home() / ".codex" / "automation-supervisor-projects.json"


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8", newline="\n")
    temporary.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, help="Workspace root used by the Codex thread.")
    parser.add_argument("--task-root", required=True, help="Directory containing the automation AGENTS.md.")
    parser.add_argument(
        "--session-id",
        help="Restrict this registration to one Codex task/session. Required when task-root is outside workspace.",
    )
    parser.add_argument("--remove", action="store_true", help="Remove this workspace registration.")
    args = parser.parse_args()

    workspace = Path(args.workspace).expanduser().resolve()
    task_root = Path(args.task_root).expanduser().resolve()
    if not workspace.is_dir() or not task_root.is_dir():
        parser.error("workspace and task-root must both exist")
    try:
        task_root.relative_to(workspace)
    except ValueError:
        if not args.session_id:
            parser.error("task-root outside workspace requires --session-id")

    try:
        current: dict[str, Any] = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        current = {"schema_version": 1, "projects": []}
    projects = current.get("projects", [])
    if not isinstance(projects, list):
        projects = []

    workspace_text = str(workspace)
    projects = [
        item
        for item in projects
        if not (
            isinstance(item, dict)
            and item.get("workspace") == workspace_text
            and item.get("session_id") == args.session_id
        )
    ]
    if not args.remove:
        entry: dict[str, str] = {"workspace": workspace_text, "task_root": str(task_root)}
        if args.session_id:
            entry["session_id"] = args.session_id
        projects.append(entry)
    current["schema_version"] = 1
    current["projects"] = projects
    atomic_write(REGISTRY_PATH, json.dumps(current, ensure_ascii=False, indent=2) + "\n")
    print(f"registered={workspace_text}" if not args.remove else f"removed={workspace_text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
