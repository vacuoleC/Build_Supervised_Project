"""Safely add the project contract required by Codex automation supervision."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys


AGENTS_START = "<!-- automation-project-bootstrap:start -->"
AGENTS_END = "<!-- automation-project-bootstrap:end -->"
WWD_START = "<!-- automation-project-bootstrap:start -->"
WWD_END = "<!-- automation-project-bootstrap:end -->"
GITIGNORE_MARKER = "# automation-project-bootstrap managed ignores"


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    temporary.replace(path)


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def upsert_block(original: str, start: str, end: str, block: str) -> str:
    rendered = f"{start}\n{block.rstrip()}\n{end}\n"
    if start in original or end in original:
        if start not in original or end not in original:
            raise ValueError(f"Malformed managed block: {start}")
        before, _, remainder = original.partition(start)
        _, _, after = remainder.partition(end)
        return before.rstrip() + "\n\n" + rendered + after.lstrip("\n")
    separator = "" if not original.strip() else "\n\n"
    return original.rstrip() + separator + rendered


def append_line(path: Path, line: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line.rstrip() + "\n")
    return True


def relative_or_absolute(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root)) or "."
    except ValueError:
        return str(path)


def agents_block(root: Path, task_dir: Path, title: str, heartbeat: int) -> str:
    return f'''## 自动化监督器状态

```yaml
automation_supervisor: active
canonical_project_root: "{root}"
task_directory: "{task_dir}"
current_root_event: "E0"
current_event: "E0.1"
work_ledger: "whatwedo.md"
local_logs: ".log/"
heartbeat_interval_minutes: {heartbeat}
```

本项目已声明为自动化任务。每轮结束前由全局监督器根据事件树、工作记录、日志、Git 状态和预期产物判定 `active`、`blocked` 或 `complete`。在执行前，将本项目的实际研究/构建计划、预期交付物和条件性分支补充到此文件与 `whatwedo.md`；不得用此通用模板替代项目设计。
'''


def wwd_block(title: str) -> str:
    return f'''## 自动化事件树（待项目计划细化）

```text
E0  治理、数据/代码溯源与设计冻结
├─ E0.1 项目结构、配置、来源 manifest
├─ E0.2 任务边界、预期交付物与推断/验收规则冻结
└─ E0.3 异常、失败或替代路线（按发现追加）
E1  实现与验证
E2  受监督执行与结果核验
E3  最终交付、事件树与同级任务对比报告
```

新增任务必须有父事件、同级比较组（如适用）和“为什么新增”的记录。失败、暂停和否定结果保留在树中。

### E0.1 — 自动化项目引导

- 父事件：E0；状态：已完成
- 为什么做：将项目显式接入全局自动化监督器，使后续行动可根据项目自己的规则、事件树和日志被继续、暂停或关闭。
- 怎么做：创建受管理的 `AGENTS.md` 状态块、版本化工作记录、本地追加式 `.log/` 和 Git 忽略规则；保留已有项目内容。
- 结果怎么样：`{title}` 已具备自动化状态契约，但尚未获得执行具体研究、构建或远程任务的额外授权。
- 证据与决策：关联 `.log/plan.log`、`.log/terminal.log`、`.log/git.log`。下一步是在同一文件中以实际项目计划替换/扩展事件树，再启用实质工作。
'''


def check(root: Path, task_dir: Path) -> int:
    agents = read_text(task_dir / "AGENTS.md")
    wwd = read_text(task_dir / "whatwedo.md")
    gitignore = read_text(task_dir / ".gitignore")
    required_logs = [task_dir / ".log" / name for name in ("plan.log", "terminal.log", "git.log")]
    state = {
        "agents_block": AGENTS_START in agents and AGENTS_END in agents,
        "whatwedo_block": WWD_START in wwd and WWD_END in wwd,
        "logs": all(path.exists() for path in required_logs),
        "logs_ignored": ".log/" in gitignore,
        "task_inside_root": task_dir.is_relative_to(root),
    }
    for key, value in state.items():
        print(f"{key}={str(value).lower()}")
    return 0 if all(state.values()) else 1


def bootstrap(root: Path, task_dir: Path, title: str, heartbeat: int) -> list[Path]:
    changed: list[Path] = []
    agents_path = task_dir / "AGENTS.md"
    agents = upsert_block(read_text(agents_path), AGENTS_START, AGENTS_END, agents_block(root, task_dir, title, heartbeat))
    atomic_write(agents_path, agents)
    changed.append(agents_path)

    wwd_path = task_dir / "whatwedo.md"
    existing_wwd = read_text(wwd_path)
    if not existing_wwd.strip():
        existing_wwd = f"# {title} 工作记录\n\n## 当前阶段\n\n项目已建立自动化监督契约，尚未开始具体任务。\n"
    atomic_write(wwd_path, upsert_block(existing_wwd, WWD_START, WWD_END, wwd_block(title)))
    changed.append(wwd_path)

    gitignore_path = task_dir / ".gitignore"
    gitignore = read_text(gitignore_path)
    if ".log/" not in gitignore:
        suffix = "" if not gitignore.strip() else "\n\n"
        atomic_write(gitignore_path, gitignore.rstrip() + suffix + f"{GITIGNORE_MARKER}\n.log/\n")
        changed.append(gitignore_path)

    timestamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    event = "E0.1"
    append_line(task_dir / ".log" / "plan.log", f"{timestamp} | {event} | 初始化自动化项目契约；下一步是将实际项目计划和交付物写入事件树。")
    append_line(task_dir / ".log" / "terminal.log", f"{timestamp} | {event} | 运行 automation-project-bootstrap，创建或更新项目级 AGENTS、whatwedo、.log 和忽略规则。")
    append_line(task_dir / ".log" / "git.log", f"{timestamp} | {event} | 自动化引导已写入；待项目代理检查 diff 并创建原子提交。")
    changed.extend(task_dir / ".log" / name for name in ("plan.log", "terminal.log", "git.log"))
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, help="Canonical Git project root.")
    parser.add_argument("--task-dir", default=".", help="Task directory relative to project root or absolute.")
    parser.add_argument("--title", required=True, help="Human-readable project title.")
    parser.add_argument("--heartbeat-minutes", type=int, default=30)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    root = Path(args.project_root).expanduser().resolve()
    task_dir = Path(args.task_dir).expanduser()
    task_dir = (root / task_dir).resolve() if not task_dir.is_absolute() else task_dir.resolve()
    if not root.is_dir():
        parser.error(f"Project root does not exist: {root}")
    if not task_dir.is_relative_to(root):
        parser.error("Task directory must stay inside the canonical project root.")
    if args.heartbeat_minutes < 30:
        parser.error("Heartbeat interval must be at least 30 minutes.")
    if args.check:
        return check(root, task_dir)

    for path in bootstrap(root, task_dir, args.title, args.heartbeat_minutes):
        print(f"updated={relative_or_absolute(path, root)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
