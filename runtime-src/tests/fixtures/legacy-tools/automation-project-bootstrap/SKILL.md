---
name: automation-project-bootstrap
description: Bootstrap a project for supervised, auditable automation. Use when a user declares a repository or project to be an automated task and wants Codex to create or adapt project-level AGENTS.md, a versioned whatwedo.md event ledger, ignored append-only .log files, and an automation status contract that works with the global supervisor hook.
---

# Automation Project Bootstrap

Prepare a project for the global three-state automation supervisor without overwriting its existing conventions or starting its research/build work prematurely.

## Workflow

1. Identify the canonical Git project root and the task directory. Do not assume the current shell directory is the correct worktree; ask if multiple copies exist.
2. Read the nearest existing `AGENTS.md`, `whatwedo.md`, `.gitignore`, and `.log/` files before changing them. Preserve project-specific rules.
3. Run `scripts/bootstrap_automation_project.py` with explicit `--project-root` and `--task-dir`. Use `--check` first if an automated setup may already exist.
4. Register the task directory with the global hook, even when the Codex workspace is the parent repository: `py -3 "$HOME/.codex/hooks/register_automation_project.py" --workspace <canonical-project-root> --task-root <automation-task-directory>` (use the Windows user-profile path when needed).
5. Replace the generic event-tree outline in `whatwedo.md` with the actual project plan before enabling execution. Define expected deliverables and any conditional branches in the project `AGENTS.md`.
6. Verify the generated files and ignore rules. Record the bootstrap as one atomic project change: inspect diff, stage only the generated/updated project files, update the versioned `whatwedo.md`, commit, and push if the project requires it.
7. Only after the project-level state says `automation_supervisor: active`, create or retain a long-interval thread heartbeat. The global supervisor decides whether to continue, block, or close the task.

## Required project contract

The managed block added to `AGENTS.md` declares:

- `automation_supervisor: active|blocked|complete`;
- canonical root, task directory, current event, work ledger and local log paths;
- heartbeat interval (30 minutes by default).

`whatwedo.md` is versioned and updated with each atomic research/code/result event. Each event must state: parent/sibling/status, why, method, result, evidence, and decision. `.log/plan.log`, `.log/terminal.log`, and `.log/git.log` remain local, append-only evidence and must be ignored by Git.

Do not treat a bootstrap as permission to run experiments, install dependencies, access remote systems, or create a heartbeat in an inactive project.

## Script

Use the script from the skill folder:

```powershell
python scripts/bootstrap_automation_project.py `
  --project-root <canonical-project-root> `
  --task-dir <task-directory> `
  --title <project-title>
```

Run `--check` to report whether the status block, ledger, logs, and ignore rule are present. The script only manages blocks delimited by its own markers and reports every changed path.
