# Build Supervised Project

[English](#english) | [中文](#chinese)

---

<a name="english"></a>

## English

### Build Supervised Project

A **meta-skill (project factory)** that turns any long-running automation, research, content, or software project into a governed, resumable project — by interviewing you, freezing an approved design, and generating exactly **one** project-specific Controller Skill. It never executes the project's business work itself.

**Version:** 0.1.14 · **License:** MIT

#### What it does

- Runs a fixed 11-stage interview to capture project identity, inputs, deliverables, environments, permissions, budgets, governance, and the Module DAG.
- Freezes the approved design as YAML project data, **hash-bound to your explicit approval** — any change invalidates the approval and requires a new one.
- Generates exactly one Controller Skill (`skills/<project-slug>-controller/SKILL.md`). Modules, events, and subtasks live as YAML project data, not as skill hierarchies.
- Validates candidates across five layers — formal schemas, cross-file invariants, managed hashes, runtime/WAL simulation, and adapter simulation — and **fails closed** on any indeterminacy.
- Materializes the project through the runtime's transactional/WAL path; adapter installation is a separate, independently approved local transaction.

#### The interview: what you'll be asked

The skill walks you through a fixed 11-stage interview. The exact schema lives in `assets/frozen-design.yaml.tmpl`; here is what each stage asks you to provide:

| Stage | You'll be asked to provide | Key fields |
|---|---|---|
| 0–1 · Identity & goal | A project name, one root goal, and final acceptance criteria (how you'll know the whole project is done) | `project_id`, `project_slug`, `root_goal`, `final_acceptance` |
| 2 · Inputs | Every input the project consumes: source, format, scale, provenance, license, version, read-only flag, sensitivity | `inputs[]`: `path_or_reference`, `format`, `scale`, `provenance`, `license`, `sensitivity`, `read_only` |
| 3 · Deliverables | Each deliverable: format, target path, acceptance criteria, validators, review policy, evidence requirements | `deliverables[]`: `format`, `target_path`, `acceptance_criteria`, `validators`, `review_policy`, `evidence_requirements` |
| 4 · Environments & permissions | Each environment (OS, shell, connection, writable paths, interpreter, resources, retention), plus permission rules for 8 network purposes — literature/web search, public-data download, free API, paid API, dependency installation, private remote services, project-data upload, remote compute. Credentials are referenced, never stored. | `environments[]`, `network_permissions` (8 entries), `permissions` |
| 5 · Module DAG | Modules with goals, acceptance criteria, dependencies; plus events and the first execution wave at subtask detail | `modules[]`: `goal`, `acceptance_criteria`, `dependencies`, `events[]`, `first_wave_subtasks` |
| 6 · Risks & budgets | Budget limits (time, attempts, tokens, money, storage, compute, network) and stopping rules | `budgets` (7 entries), stopping rules |
| 7 · Adapters | Which host family — Codex, Claude Code, Cline (SDK or IDE), Roo Code — and required capabilities | `framework_adapters[]`: `adapter_id`, `required`, `required_capabilities` |
| 8 · Governance | Review, pause, cancellation, recovery, and change-request rules | `governance` (5 rule groups) |
| 9–10 · Audit & freeze | Remaining assumptions and unresolved questions — then explicit approval of the frozen design hash | `assumptions`, `pending_questions`, approval hash binding |

Before you start:

- **Defaults are never silent.** Anything proposed on your behalf is recorded as `proposed` until you explicitly accept it.
- **Nothing is written before approval.** All interview work happens in an isolated candidate directory; your project tree is untouched until you approve the exact materialization plan.
- **Approval is a hash.** You approve a specific design hash — any later change invalidates it and you'll be asked again.
- **You don't need perfect answers.** Unresolved questions are tracked explicitly; blocking ones must close before freeze, non-blocking ones just need your accepted proposal.

#### Requirements

- Python >= 3.10 with `pipx` or `uv`
- The `supervised-project` runtime (0.1.x line), installed from the **bundled wheel** in `assets/runtime/` (the runtime is not published to PyPI)

```bash
pipx install --force "assets/runtime/supervised_project-0.1.14-py3-none-any.whl"
```

The exact wheel filename follows the current release; `scripts/preflight.py` checks for the runtime and reports the exact install command (using the bundled wheel) if it is missing or outdated.

#### Usage

Place the skill in your agent's skills directory (e.g. `.claude/skills/build-supervised-project/` for Claude Code, `~/.codex/skills/` for Codex), then ask your agent to run it, e.g.:

> Use build-supervised-project to interview me and create a supervised project controller for my research project.

Workflow: **preflight → isolated candidate → 11-stage interview → freeze design (your hash approval) → generate & validate → materialize (your approval) → install adapters separately (your approval)**. Nothing touches your project before materialization approval.

#### Repository layout

```
skill/build-supervised-project/
├── SKILL.md                          # Meta-skill instructions (entry point)
├── agents/openai.yaml                # Interface metadata for OpenAI-based hosts (Codex)
├── assets/
│   ├── controller-SKILL.md.tmpl      # Template for the generated Controller Skill
│   ├── frozen-design.yaml.tmpl       # Frozen design schema
│   ├── interview-evidence.yaml.tmpl  # Decision/evidence record schema
│   ├── candidate-approval.yaml.tmpl  # User-approval record schema
│   └── runtime/                      # Bundled supervised-project wheel
└── scripts/                          # Thin wrappers over the `supervised` CLI
    ├── preflight.py                  # Runtime presence & version check
    ├── start_candidate.py            # Start an isolated candidate
    ├── validate_candidate.py         # Generate + run 5-layer validation
    ├── show_candidate.py             # Show candidate state
    └── materialize_candidate.py      # Approved transactional materialization
```

#### Design principles

- **One controller per project.** Modules, events, and subtasks are data, not skills — the project graph stays auditable and machine-checkable.
- **Approval = a hash.** Every approval record binds a subject hash; the design hash you approve is exactly what gets materialized.
- **Factory and worker are separated.** This meta-skill builds projects; a generated `<project-slug>-controller` runs them. Neither crosses into the other's job.
- **Installation is not activation.** Adapters are installed inactive and only become `active_verified` after a formal local capability report.

#### Compatibility

Works as a plain skill in Claude Code, Codex, Cline, and Roo Code. The plugin variant lives in the separate `Build_Supervised_Project_Plugin` repository and adds Codex plugin metadata (`.codex-plugin/plugin.json`) for marketplace-style installation; this repository is the canonical skill source.

#### Security

An audit of v0.1.0 found 11 issues (3 high, 5 medium, 3 low); all are fixed across 0.1.1-0.1.14, with per-fix commits, versions, and regression tests recorded in `SECURITY-AUDIT.md`. This repository (Build_Supervised_Project) is the single distribution source for the skill and its bundled runtime wheel. See `SECURITY-AUDIT.md` for the full report, per-fix locations, and verification results.

#### Release provenance

Each release ships a clean, reproducible runtime wheel under `assets/runtime/` (built with hatchling from the supervised-project source tree; no `__pycache__`, reproducible timestamps).

| Version | Wheel sha256 |
|---|---|
| v0.1.14 | `a994b8aeb98408fb7ece741c271db3a5bd3af19e6d0f953c20c9df0cbb8dcea8` |
| v0.1.13 | `78ecb7413c2d7e0f924d94fc73c701248c590c64c49eacab9cce516500665b9f` |
| v0.1.12 | `f4698743639d2d4a3506311b7098c67a875fcbb3ef280f00c9a2a01486792c4d` |
| v0.1.11 | `90b7fd7af48e48412dd0bb4601b08e65d5fa47c19556cd493b3b9018f04f1570` |
| v0.1.10 | `2798e4999fae8bb84b20fadf72a76b8a1b535c1ec728322364c9066845fd1f69` |
| v0.1.9 | `827f5b5b7235b30c0381e8bb12768177c3da3d2085e32c1739ce266f7d32ab68` |
| v0.1.8 | `4edf05084eeb868f165e2e7c27bede7afb32a21d3381a6608e03d0c96feb973e` |

Release lines on GitHub: `v0.1.0`, `v0.1.2`, `v0.1.6`, `v0.1.7`, `v0.1.8`, `v0.1.9`, `v0.1.10`, `v0.1.11`, `v0.1.12`, `v0.1.13`, `v0.1.14`. The runtime source is developed in the supervised-project tree; this repository is the single distribution source for the skill and its bundled wheel.

#### License

MIT

---

<a name="chinese"></a>

## 中文

### Build Supervised Project

一个**元技能（项目工厂）**：通过引导式访谈、设计冻结和批准机制，把任何一个长期运行的自动化 / 研究 / 内容 / 软件项目，转化为一个有治理、可恢复的受监管项目——每个项目只生成**一个**项目控制器 Skill。本技能自身从不执行项目的业务工作。

**版本：** 0.1.14 · **许可证：** MIT

#### 它能帮你做什么

- 用一套固定的 11 步访谈，把项目的目标、输入、交付物、运行环境、权限、预算、治理规则和模块依赖关系逐项问清楚、定下来。
- 设计定稿后与你的批准**绑定一个哈希值**——之后任何改动都会让原批准作废，必须重新走批准流程。
- 每个项目只产出**一个**控制器技能（`skills/<项目slug>-controller/SKILL.md`）。模块、事件、子任务都作为 YAML 数据保存，而非层层嵌套的技能。
- 落地产物前先过**五道校验**（格式规范、跨文件一致性、托管哈希、运行时/WAL 模拟、适配器模拟），任何拿不准的地方一律按"不通过"处理。
- 项目写入采用事务式路径；适配器安装单独走一笔事务，单独批准。

#### 访谈时你会被问到什么

访谈全程引导式，以下是各步大致会问的内容（完整字段见 `assets/frozen-design.yaml.tmpl`）：

| 步骤 | 会问什么 | 对应字段 |
|---|---|---|
| 0–1 · 项目身份与目标 | 项目叫什么、总目标是什么、做到什么程度算完成 | `project_id`、`project_slug`、`root_goal`、`final_acceptance` |
| 2 · 输入 | 每个输入数据：从哪来、什么格式、多大、谁提供、什么许可、哪个版本、是否只读、敏感程度 | `inputs[]`：`path_or_reference`、`format`、`scale`、`provenance`、`license`、`sensitivity`、`read_only` |
| 3 · 交付物 | 每份交付物：格式、放哪、怎么验收、用什么校验、谁来审、要附哪些证据 | `deliverables[]`：`format`、`target_path`、`acceptance_criteria`、`validators`、`review_policy`、`evidence_requirements` |
| 4 · 环境与权限 | 每个运行环境（系统、shell、连接方式、可写目录、解释器、资源上限、数据留存），以及 8 类联网用途的权限——查文献/网页、下载公开数据、免费 API、付费 API、装依赖、连私有远程服务、上传项目数据、启动远程算力。密钥只记引用，不存明文。 | `environments[]`、`network_permissions`（8 项）、`permissions` |
| 5 · 模块划分 | 项目拆成哪些模块，各自目标、验收标准和依赖关系；首批任务具体到子任务 | `modules[]`：`goal`、`acceptance_criteria`、`dependencies`、`events[]`、`first_wave_subtasks` |
| 6 · 风险与预算 | 时间、尝试次数、token、钱、存储、算力、流量各有多少上限；什么情况下停止工作 | `budgets`（7 项）及停止规则 |
| 7 · 运行框架 | 项目跑在哪个框架上——Codex、Claude Code、Cline（SDK 或 IDE）、Roo Code——各需要哪些能力 | `framework_adapters[]`：`adapter_id`、`required`、`required_capabilities` |
| 8 · 治理规则 | 什么情况下需要审查、暂停、取消、恢复；改范围要走什么变更流程 | `governance`（5 组规则） |
| 9–10 · 确认与冻结 | 还有哪些假设和没想清楚的问题——然后批准设计哈希，正式定稿 | `assumptions`、`pending_questions`、批准哈希绑定 |

开始之前，有几点可以放心：

- **不会替你拍板。** 凡是它帮你提的默认方案，都会明确标为"建议"，你点头才算数。
- **批准前不写任何东西。** 访谈都在隔离目录里进行，你的项目文件在最终方案批准前分毫不动。
- **批准认的是哈希。** 你批准的是一串具体内容的指纹，内容一变指纹就变，批准自然失效。
- **答得不全也没关系。** 没想清楚的问题会被单独记下来：影响推进的必须解决，不影响的其他问题只要有你认可的方案即可。

#### 环境要求

- Python >= 3.10，配 `pipx` 或 `uv`
- `supervised-project` 运行时（0.1.x），从 `assets/runtime/` 内的**捆绑 wheel** 安装（运行时未发布到 PyPI）

```bash
pipx install --force "assets/runtime/supervised_project-0.1.14-py3-none-any.whl"
```

wheel 文件名随当前版本变化；`scripts/preflight.py` 会先检查运行时是否就绪，缺失或过旧时直接告诉你确切的安装命令（指向捆绑 wheel）。

#### 怎么用

把技能放进所用 Agent 的技能目录（Claude Code 放 `.claude/skills/build-supervised-project/`，Codex 放 `~/.codex/skills/`），然后让 Agent 执行它，例如：

> 用 build-supervised-project 给我做个访谈，为我的研究项目生成一个受监管的项目控制器。

流程是：**预检 → 建隔离候选 → 11 步访谈 → 冻结设计（你批准哈希）→ 生成并校验 → 落地（你批准）→ 安装适配器（单独批准）**。每一步都有明确的"等你点头"的节点。

#### 目录结构

```
skill/build-supervised-project/
├── SKILL.md                          # 元技能主指令（入口）
├── agents/openai.yaml                # OpenAI 系框架（Codex）的接口说明
├── assets/
│   ├── controller-SKILL.md.tmpl      # 生成控制器技能的模板
│   ├── frozen-design.yaml.tmpl       # 冻结设计的数据结构
│   ├── interview-evidence.yaml.tmpl  # 访谈记录的数据结构
│   ├── candidate-approval.yaml.tmpl  # 批准记录的数据结构
│   └── runtime/                      # 内置的运行时安装包
└── scripts/                          # 对 `supervised` 命令的轻量封装
    ├── preflight.py                  # 检查运行时是否就绪
    ├── start_candidate.py            # 建立隔离候选
    ├── validate_candidate.py         # 生成 + 五道校验
    ├── show_candidate.py             # 查看候选状态
    └── materialize_candidate.py      # 批准后正式落地
```

#### 设计理念

- **一个项目，一个控制器。** 模块、事件、子任务都是数据，不是一层层的技能——结构一目了然，也方便机器核查。
- **批准认哈希，说话算数。** 你批准什么，就落地什么，中间做不了手脚。
- **"建"和"跑"分开。** 这个元技能负责把项目建出来，生成的 `<项目slug>-controller` 负责日常执行，互不越界。
- **装好不等于启用。** 适配器装完只算"待命"，经过正式的本地能力检测后才会转正为"已激活"。

#### 兼容性

在 Claude Code、Codex、Cline、Roo Code 里都能当普通技能用。插件版位于独立仓库 `Build_Supervised_Project_Plugin`，额外带 Codex 插件元数据（`.codex-plugin/plugin.json`），支持按插件市场的方式安装；本仓库是技能规范源。

#### 安全

0.1.0 版审计发现 11 项问题（3 高、5 中、3 低），已在 0.1.1~0.1.14 逐项修复，每项修复关联提交、版本与回归测试（见 `SECURITY-AUDIT.md`）。本仓库（Build_Supervised_Project）是 skill 与其捆绑运行时 wheel 的唯一发布源。完整报告、修复位置与验证结果见 `SECURITY-AUDIT.md`。

#### 许可证

MIT
