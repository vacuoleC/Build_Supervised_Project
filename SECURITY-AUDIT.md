# build-supervised-project 0.1.0 漏洞审计清单

- **审计对象**：build-supervised-project skill 0.1.0（含内置 `supervised-project` 运行时 0.1.0）
- **审计方式**：真实安装 + 全流程模拟（访谈 → 冻结 → 五层校验 → 物化 → 控制器执行），结合运行时源码静态审查
- **审计日期**：2026-08-07
- **审计环境**：Linux 沙箱（pipx 安装运行时 0.1.0，资源校验 24/24），anty-ptm 作为目标项目
- **状态说明**：以下漏洞均在模拟中**实际触发**或经源码确认存在；"实证"列标注了触发位置

---

## 严重程度定义

| 级别 | 含义 |
|---|---|
| 🔴 高 | 直接威胁治理完整性 / 授权链路 / 数据可信度，可被利用造成不可信批准或状态损坏 |
| 🟡 中 | 流程可被误导、卡死或静默绕过，通常需要一定条件（如目录可写、PATH 可控） |
| 🟢 低 | 健壮性 / 文档 / 体验问题，不影响核心治理语义 |

---

## 一、漏洞清单

### 🔴 VUL-01 批准记录无密码学签名，时间戳与字段可篡改

- **类型**：授权链路完整性
- **描述**：`approval.json` 的 `issued_at`、`approval_id`、`subject_hash` 均为可写字符串，运行时校验仅比对字段值与当前时间/清单哈希，**无签名、无防篡改绑定**。
- **实证**：物化恢复过程中，直接编辑 `approval.json` 的 `issued_at`（从 2026-08-07T00:00:00Z 改为 2026-08-06T17:25:11Z）即通过 `approval_not_yet_valid` 校验；`subject_hash` 与 `approval_id` 亦可自由改写后通过 `candidate_approval_binding_mismatch` 检查。
- **影响**：能写候选目录（`.supervised-candidates/`）的任何进程可以伪造一份"有效"批准记录，使未获用户批准的设计通过物化。
- **修复建议**：批准记录引入签名（如 Ed25519 由用户密钥签发）；或至少将 `approval.json` 纳入物化事务的不可变证据链（哈希链、WAL 防回写校验），运行时对已写入的批准记录做 hash 一致性强制校验。

### 🔴 VUL-02 决策 `subject_hash` 无内容绑定，可任意构造

- **类型**：数据完整性
- **描述**：`interview` 决策的 `subject_hash` 仅校验正则 `[a-f0-9]{64}`，**不校验是否与决策内容（decision_id/revision/描述）对应**。运行时对每个决策主题的哈希如何生成没有任何要求。
- **实证**：构造 DEC-801 时自行拼接字符串计算哈希即可通过 `decision_subject_hash` 校验；同一决策可配任意哈希，不同决策可共用同一哈希。
- **影响**：决策记录与内容解耦，审计时无法确认"这条决策到底批准了什么"；证据链的不可否认性失效。
- **修复建议**：运行时定义并强制决策主题的规范哈希算法（如 `sha256(canonical(decision_id|revision|source|subject))`），record 时由运行时计算并拒绝不匹配项；或至少要求 evidence 文件内的决策必须与 `questions_and_answers` 内容可交叉验证。

### 🔴 VUL-03 物化恢复死锁：时间戳与哈希互为前提，无自我修复

- **类型**：可用性 / 恢复路径
- **描述**：物化进入 `initialization-incomplete` 后，恢复校验要求磁盘 artifacts 哈希与"生成时写入的字节"一致（`initialization_target_changed`），同时批准时间戳必须不晚于当前时间（`approval_not_yet_valid`）。当批准时间戳与沙箱/主机时钟不一致（时区、时间跳跃）时，两个条件互相矛盾：改时间戳 → 哈希不匹配；不改 → 时间校验失败。**恢复在数学上不可能**，只能手工干预。
- **实证**：第 3 轮物化因沙箱 UTC（8月6日）与批准时间（8月7日）冲突，连续 5 次 materialize 失败；最终通过手工重写 `artifacts/generation/1-approval.json` 字节才恢复。
- **影响**：任何时钟偏差环境（沙箱、Docker、时区切换、系统时间修正）都可能使物化永久卡死，且无 `--force` / `--reset` 逃生口。
- **修复建议**：(a) 恢复校验区分"用户改动"与"运行时自身残留"（如记录写入时的字节指纹，残留匹配则自动重写）；(b) 批准时间校验引入时钟容差；(c) 提供显式恢复命令（如 `supervised candidate materialize --recover --force`）。

### 🟡 VUL-04 锁文件残留导致永久卡死（沙箱/fuse 权限）

- **类型**：可用性
- **描述**：运行时在 Git 操作前创建 `.git/index.lock`，失败后未清理；在无删除权限的文件系统（沙箱 fuse 只读挂载、Windows 文件占用）上，物化永久卡在 `initialization-incomplete`，且运行时**没有任何锁清理命令**（`supervised candidate` 子命令无 reset/clean/rollback）。
- **实证**：第 3 轮物化失败后 `.git/index.lock`（0 字节）残留，`rm` 返回 `Operation not permitted`；需通过 Cowork 的删除授权才能移除。
- **影响**：项目被锁死，用户只能手工删锁；在无权限环境（CI、沙箱）下完全无法恢复。
- **修复建议**：WAL/锁文件采用幂等持有（记录 PID+时间戳，检测到陈旧锁自动清理）；物化失败时由运行时主动清理自身创建的锁文件。

### 🟡 VUL-05 `pending_questions` 无"闭合"语义，可被静默清空

- **类型**：流程完整性
- **描述**：冻结闸门只检查"列表非空即拒绝"，但 `record` 允许任意提交 `pending_questions: []` 直接覆盖列表——**不校验问题是否真的被回答**，也没有"问题已闭合"的显式状态（已闭合的问题仍留在列表里，需整表替换才能清空）。
- **实证**：记录"PQ-001 已闭合"（DEC-801）后问题仍留在列表导致 freeze 被拒；必须再提交一轮空列表才通过。闭合轮次与最终状态之间存在证据不一致。
- **影响**：一个失误的执行者（或恶意进程）可以静默清空所有待确认项并冻结；审计时无法区分"用户确实回答了"与"列表被清空"。
- **修复建议**：引入问题生命周期（open → resolved，resolved 需引用回答的 question_id）；freeze 校验"所有 open 问题已 resolve 且每个 resolve 有对应 Q&A 证据"，而非"列表为空"。

### 🟡 VUL-06 脚本依赖 PATH 中的 `supervised`，无来源/版本校验

- **类型**：供应链
- **描述**：全部脚本用 `shutil.which("supervised")` 定位运行时并直接执行，**不校验可执行文件来源、签名或哈希**；PATH 中第一个匹配即生效。
- **实证**：preflight 通过后，若 PATH 被污染，`start_candidate`/`validate_candidate` 等会静默执行恶意程序。
- **影响**：被污染 PATH 下的同名程序可完全接管治理流程（伪造批准、篡改设计、绕过校验）。
- **修复建议**：脚本改为调用固定安装路径（pipx 的 venv 内可执行文件）或校验 `supervised --version` + 已知哈希；至少应在 preflight 中记录并展示实际使用的运行时路径。

### 🟡 VUL-07 信任根位于本地未版本控制的候选目录

- **类型**：治理证据链
- **描述**：全部治理证据（设计哈希、批准记录、candidate manifest、evidence）存放在 `.supervised-candidates/` 下，物化后该目录被 `.git/info/exclude` 排除，**不进入版本控制、无备份、无跨机同步机制**。
- **实证**：物化成功后 `.supervised-candidates/` 目录与项目 Git 完全隔离（exclude 中显式排除）。
- **影响**：本地磁盘损坏 / 误删 / 换机后，治理证据链整体丢失，项目无法证明"当时批准了什么"。
- **修复建议**：物化时将关键证据（批准记录、manifest、校验报告）的副本写入项目内版本控制路径（如 `artifacts/` 已部分实现，但证据目录本身仍被排除）；或提供证据导出/备份命令。

### 🟡 VUL-08 物化"Git 初始化必须批准"与"无 Git 无法物化"矛盾

- **类型**：流程设计
- **描述**：SKILL.md 与生成计划将 Git 操作标为 `not_applicable`（"仅当用户显式包含时才批准 Git 初始化"），但运行时 `GitRepository.initialize` 在未批准时直接抛错，**不存在"不初始化 Git 也能物化"的路径**——用户的"不初始化"意图无法被满足。
- **实证**：用户明确"不初始化 Git"，materialize 仍返回 `git_init_approval_required`，最终必须 `--approve-git-init` 才能完成。
- **影响**：SKILL.md 指引与运行时行为不一致；用户被强制接受一个他明确拒绝的选项（语义上仍记录为"已批准"，因为用户为完成流程而被迫批准）。
- **修复建议**：要么运行时支持真正的"无 Git 物化"（跳过 init/commit，仅写文件），要么 SKILL.md 明确"Git 初始化为强制步骤、用户仅选择是否提交"。

### 🟢 VUL-09 preflight 恢复路径依赖相对目录假设

- **类型**：健壮性
- **描述**：`preflight.py` 通过 `Path(__file__).resolve().parents[1] / "assets" / "runtime"` 定位内置 wheel，隐含"脚本位于 `scripts/` 一层"的布局假设；以插件形态（`plugin/.../skills/...`）或其他宿主加载时路径可能错位，恢复命令给出的 wheel 路径不存在。
- **实证**：当前发布包 plugin 布局（多一层 `skills/`）下该相对路径仍可用（恰好对齐），但更深的宿主嵌套（如 Claude Code 的 `~/.claude/skills/<name>/scripts/` 额外包裹）会失效。
- **修复建议**：基于 `Path(__file__).resolve()` 向上探测多个候选布局，或要求运行时提供 `supervised resources path` 之类的规范定位命令。

### 🟢 VUL-10 `validate_candidate.py` 超时后无清理

- **类型**：健壮性
- **描述**：generate 调用 `timeout=120`，子进程超时被杀死后**不清理部分输出**；候选目录可能残留不完整生成状态，下一次 validate 基于脏状态继续。
- **实证**：代码审查确认（异常分支仅打印错误并 return 1）。
- **修复建议**：超时分支显式标记候选状态并清理/隔离部分产物；或在重试前做状态一致性检查。

### 🟢 VUL-11 访谈阶段无凭据/权限的实际核验

- **类型**：流程完整性（弱）
- **描述**：阶段 4 的环境权限声明（凭据引用、网络用途）完全依赖用户口头确认，SKILL.md 不要求核验"声明的凭据引用是否真实存在/是否越权"；用户说"无凭据"而项目实际藏有 token 时，运行时无从发现。
- **实证**：访谈中凭据字段全部按用户声明记录，无任何自动核验。
- **影响**：设计中的权限边界可能与真实环境不一致，执行期才发现越权（依赖运行时 hook 拦截兜底，但兜底深度未验证）。
- **修复建议**：SKILL.md 增加"凭据存在性检查"步骤（只读检查引用文件是否存在、是否在批准路径内，不读取内容）。

---

## 二、汇总表

| 编号 | 标题 | 级别 | 类型 | 实证 |
|---|---|---|---|---|
| VUL-01 | 批准记录无签名，字段可篡改 | 🔴 | 授权链路 | ✅ 物化恢复中改时间戳通过校验 |
| VUL-02 | 决策 subject_hash 无内容绑定 | 🔴 | 数据完整性 | ✅ 自造哈希通过 record |
| VUL-03 | 物化恢复死锁（时间↔哈希） | 🔴 | 可用性 | ✅ 连续 5 次 materialize 失败 |
| VUL-04 | 锁文件残留永久卡死 | 🟡 | 可用性 | ✅ index.lock 无法删除 |
| VUL-05 | pending_questions 可静默清空 | 🟡 | 流程完整性 | ✅ 闭合后仍被拒，需整表替换 |
| VUL-06 | PATH 中 supervised 无校验 | 🟡 | 供应链 | 源码确认 |
| VUL-07 | 信任根在未版本控制目录 | 🟡 | 治理证据链 | ✅ exclude 排除候选目录 |
| VUL-08 | Git 初始化强制但文档矛盾 | 🟡 | 流程设计 | ✅ 用户拒绝后仍被迫批准 |
| VUL-09 | preflight 相对路径假设 | 🟢 | 健壮性 | 源码确认 |
| VUL-10 | validate 超时无清理 | 🟢 | 健壮性 | 源码确认 |
| VUL-11 | 访谈无凭据核验 | 🟢 | 流程完整性 | 访谈过程确认 |

---

## 二点五、修复状态总表（按当前代码逐项核实，2026-08-10）

> 每项关联：修复版本、源码提交（SP = supervised-project，BSP = Build_Supervised_Project）、回归测试、验证方式。不再使用笼统的"全部修复"表述。

| 编号 | 当前状态 | 修复版本 | 提交 | 回归测试 | 验证方式 |
|---|---|---|---|---|---|
| VUL-01 | ✅ 已修复（字节绑定 + 防篡改）；密码学签名深度防御经评估有意不采用，由审批流程控制覆盖 | 0.1.1（回填至 0.1.4） | SP `3d11b6a` | `test_materialization_approval_checks_and_git_recovery` | 单测 + 0.1.7 模拟实战（改时间戳 → `materialization_approval_tampered` 被拒） |
| VUL-02 | ✅ 已修复（规范化 subject_hash） | 0.1.1 | SP `3d11b6a` | `test_decision_hash_binds_answer_content_b03`（0.1.7 强化：绑定答案内容） | 单测 + 0.1.7 模拟（31 决策哈希全过） |
| VUL-03 | ✅ 已修复（300s 容差 + 逃生口） | 0.1.1 | SP `3d11b6a` | 既有时钟容差测试 | 0.1.7 模拟实战（未来时间 → `approval_not_yet_valid` → 等窗重试成功） |
| VUL-04 | ✅ 已修复（陈旧锁自清理） | 0.1.1 | SP `3d11b6a` | 既有锁测试 | 单测 |
| VUL-05 | ✅ 已修复（生命周期）→ 0.1.5 强化（追加式防清空） | 0.1.1 / 0.1.5 | SP `3d11b6a` / `6a831aa` | `test_pending_questions_are_append_only_*`、`test_qa_requires_substantive_answer_b04` | 单测 + 攻击者测试（清空/空壳均被拒） |
| VUL-06 | ✅ 已修复（runtime_path 报告） | 0.1.1 | SP `3d11b6a` | preflight 相关测试 | 单测 + 模拟 preflight |
| VUL-07 | ✅ 已修复（evidence 副本）→ 0.1.8 强化（P6 runtime_written_paths） | 0.1.1 / 0.1.8 | SP `3d11b6a` / 0.1.8 | `test_materialization_approval_checks_and_git_recovery`（P6 断言） | 单测 + 模拟物化清单核对 |
| VUL-08 | ✅ 已修复（SKILL.md Git 硬前置契约与运行时门统一） | 0.1.1 / 0.1.9 | SP `3d11b6a` / 0.1.9 | 物化测试（--approve-git-init 门） | 单测 + 0.1.9 模拟 |
| VUL-09 | ✅ 已修复（多布局 wheel 探测） | 0.1.1 | SP `3d11b6a` | preflight 相关测试 | 单测 |
| VUL-10 | ✅ 已修复（超时 dirty 标记 + 幂等清理命令） | 0.1.1 / 0.1.9 | SP `3d11b6a` / 0.1.9 | validate 超时测试 | 单测 + 0.1.9 模拟 |
| VUL-11 | ✅ 已修复（SKILL.md 凭据引用步骤） | 0.1.1 | SP `3d11b6a` | 无专项 | 文档 + 模拟访谈 |

**0.1.7 新增修复（Codex 独立审查发现，B-01~B-05 + CLI）**：见 SP `18a6136` / BSP `b9e0411`，回归测试 `test_minimal_design_rejected_by_formal_schema_b02`、`test_decision_hash_binds_answer_content_b03`、`test_qa_requires_substantive_answer_b04`、`test_probe_rejects_unknown_version_without_evidence_b05`、`test_open_requires_absolute_path_cli_fix`。验证：226 单测 + 0.1.7 多代理模拟 + 攻击者专项（攻击日志 `attack-log-017.jsonl`）。

**0.1.8 新增（P5/P6）**：probe 报告时间戳轮转 + 审计追加（`test_probe_keeps_timestamped_history_p5`）；物化返回 `runtime_written_paths`（P6 断言并入物化测试）。

**0.1.10 新增（R-01~R-05，Codex 复审批报告，2026-08-10）**：SP `9219e95`，全量 232 测试通过：
- **R-01**：preflight 版本范围统一为 `>=0.1.10,<0.2`（`MINIMUM_RUNTIME_VERSION`），且 wrapper 共享解析 `_runtime.py` 在 preflight 不可用时 fail-closed（`runtime_preflight_failed`），不再回退 PATH 查找未验证可执行文件。
- **R-02**：`frozen-design.schema.json` 语义约束——`inputs`/`deliverables`/`environments`/`framework_adapters`/`events`/`first_wave_subtasks` 至少 1 项（防空壳设计），`root_goal`、`network_permissions` 文本字段拒绝空串，`budgets` 拒绝空值，`unresolved_non_blocking_items` 必须引用 `decision_ref`。回归：`test_minimal_design_rejected_by_formal_schema_b02` 扩展。
- **R-03**：决策与 Q&A 绑定——`record` 时决策须引用真实 `question_id` 且带 `answer_hash`（RFC 8785 canonical 字节计算，Unicode 安全），杜绝"答案内容与决策脱节"。回归：`test_decision_hash_binds_answer_content_b03` 扩展 + 新增绑定测试。
- **R-04**：probe evidence 真实性——`_evidence_is_verifiable` 校验 evidence_refs 指向真实文件（非符号链接、mtime ≥ 安装时间）；receipts（宿主产出）豁免。伪造 URI 的 `active_verified` 被拒。回归：`test_probe_rejects_unknown_version_without_evidence_b05` 扩展。
- **R-05**：Windows 长路径预算——`start()` 最坏情况路径 > 240 字符时自动改到系统外部候选目录，物化可用性不再受 Windows MAX_PATH 限制。回归：新增长路径测试。

## 二点六、0.1.2 修复（2026-08-07，基于 3.1 本机模拟报告）

| 项 | 内容 | 文件 | 验证（3.3 模拟） |
|---|---|---|---|
| F1 | 模板布尔字段（`required`/`read_only` 去引号） | `frozen-design.yaml.tmpl` | ✅ 3.3 冻结一次通过，不再依赖手写布尔 |
| F2 | `evidence_refs` 写后引用语义 | `candidate-approval.yaml.tmpl` + `SKILL.md` | ✅ 3.3 物化一次成功，无 plan_changed |
| F3 | 安装剥离 `.git` 防嵌入式仓库 | `SKILL.md` | ✅ 3.3 无 gitlink |
| F5 | preflight `venv_hint`（pipx/uv 路径提示） | `preflight.py` | ✅ 字段存在，PATH 正常时 null（符合设计） |

> 0.1.2 无运行时改动（wheel 仍 0.1.1）；3.3 全流程零故障、零重试。

## 二点七、0.1.5 修复（2026-08-07，M2 防静默清空 + 运行时源码回迁）

| 项 | 内容 | 文件 | 验证 |
|---|---|---|---|
| M2 | `pending_questions` 追加式语义：不能清空/删除，只能通过 Q&A 证据关闭；非 draft 状态含未解决 pending 即拒绝 | 运行时 `candidate/core.py` | ✅ 全量 220 测试通过（含新增回归用例） |
| 源码回迁 | 0.1.1 审计修复首次进入源码仓库（supervised-project），运行时 wheel 从源码构建（0.1.5），不再手工重打 | `supervised-project` 仓库 | ✅ wheel 干净（无 pyc），可复现构建 |

> 0.1.3/0.1.4 为开发中间号，未发布；BSP 版本序列与运行时统一为 0.1.5。

## 二点八、0.1.6 修复（2026-08-07，P2 能力键脱节 + P3 freeze 幂等）

| 项 | 内容 | 文件 | 验证 |
|---|---|---|---|
| P2 | SKILL.md 文档化 9 项正式能力键 + 映射规则（用户自然语言描述必须映射到正式键并记录确认）；模板注释同步。修复访谈直接照抄自然语言导致 `controller_manifest_invalid` | `SKILL.md` + `frozen-design.yaml.tmpl` | ✅ anty-ptm 3.5.1 重跑：能力映射进入证据（Q15 用户确认）、validate 通过、不再触发 |
| P3 | freeze 幂等短路增加 `freeze_approved_hash == 目标哈希` 校验，改设计重冻结不再"磁盘新内容 + state 旧哈希"漂移 | 运行时 `candidate/core.py` | ✅ 221 测试通过（含新增回归测试） |

> 0.1.6 运行时 wheel 从源码构建（无 pyc，可复现）；BSP 版本与运行时统一为 0.1.6。

## 二点九、0.1.10 修复（2026-08-10，Codex 复审批 R-01~R-05）

| 项 | 内容 | 文件 | 验证 |
|---|---|---|---|
| R-01 | preflight 版本范围统一 `>=0.1.10,<0.2`（`MINIMUM_RUNTIME_VERSION` 提升）；wrapper 共享解析 `_runtime.py` 在 preflight 不可用时 fail-closed（`runtime_preflight_failed`），不再回退 PATH 查找未验证可执行文件 | `scripts/preflight.py` + `scripts/_runtime.py` | ✅ 全量 232 测试通过；preflight 缺运行时时返回 `runtime_missing` / 旧版本返回 `runtime_incompatible` |
| R-02 | 冻结设计语义 schema：`inputs`/`deliverables`/`environments`/`framework_adapters`/`events`/`first_wave_subtasks` 至少 1 项（防空壳设计）；`root_goal`、`network_permissions` 文本字段拒绝空串；`budgets` 拒绝空值；`unresolved_non_blocking_items` 必须引用 `decision_ref` | `resources/schemas/frozen-design.schema.json` | ✅ `test_minimal_design_rejected_by_formal_schema_b02` 扩展 |
| R-03 | 决策与 Q&A 绑定：`record` 时决策须引用真实 `question_id` 且带 `answer_hash`（RFC 8785 canonical 字节计算，Unicode 安全），杜绝"答案内容与决策脱节" | 运行时 `candidate/core.py` | ✅ `test_decision_hash_binds_answer_content_b03` 扩展 + 新增绑定回归 |
| R-04 | probe evidence 真实性：`_evidence_is_verifiable` 校验 evidence_refs 指向真实文件（非符号链接、mtime ≥ 安装时间）；receipts（宿主产出）豁免 | 适配器 `adapters/probe.py` | ✅ `test_probe_rejects_unknown_version_without_evidence_b05` 扩展；伪造 URI 被拒 |
| R-05 | Windows 长路径预算：`start()` 最坏情况路径 > 240 字符自动改到系统外部候选目录，不再受 MAX_PATH 限制 | 运行时 `candidate/core.py` | ✅ 新增长路径回归测试 |

> 0.1.10 运行时 wheel 从源码构建（无 pyc，可复现）；BSP 版本与运行时统一为 0.1.10。

## 三点零、0.1.11 修复（2026-08-10，0.1.10 模拟发现 S-01/S-03）

| 项 | 内容 | 文件 | 验证 |
|---|---|---|---|
| S-01 | A-DISCOVERY：draft 状态纯文件级注入（interview-state.yaml 注入无 Q&A 的 pending）会被下一轮正常 record 同步吸收存活一周期。运行时无法区分"合法后补 Q&A"与"为注入伪造的 Q&A"，故修复落在执行者纪律层：SKILL.md 要求每次 record 前 `candidate show` 核验状态，发现非自方写入的 pending 必须报错交用户处置，不得静默重放磁盘状态 | `SKILL.md` | ✅ 0.1.10 模拟攻击日志 A-DISCOVERY 复现 + 纪律落地；232 测试通过 |
| S-03 | 物化哈希时点歧义：generate 输出的 manifest 哈希是 validate 前 revision，validate 推进 revision 后哈希必变。SKILL.md 明确"批准用哈希必须以 validate 后 `candidate show` 为准" | `SKILL.md` | ✅ 0.1.10 模拟教训 v（用户 A 拒绝哈希不一致的物化批准，正面验证） |
| CHANGELOG | 0.1.8/0.1.9/0.1.10 标记 Released（此前全为 Unreleased，与发布事实不符） | `CHANGELOG.md` | ✅ 版本序列与实际发布对齐 |

> 0.1.11 为文档/纪律层修复（无运行时代码改动）；wheel 从源码构建（无 pyc，可复现）。

## 三点一、0.1.12 修复（2026-08-10，registry 诊断增强 + S-03/S-05）

| 项 | 内容 | 文件 | 验证 |
|---|---|---|---|
| R-06 | registry diagnose 跨校验：从"仅校验 registry 文档自校验"增强为"逐绑定对照磁盘"——project_root 存在性、controller_manifest.json 实际 SHA-256 对照 entry 记录、installed_hashes 对照真实文件。报告哪些绑定健康、哪些需 `install --repair`、哪些需人工处置（VUL-07 信任根恢复辅助） | 运行时 `registry/core.py` + `cli.py` | ✅ 新增 `test_registry_diagnose_crosschecks_ondisk_state`（正常/篡改/缺失/目录消失四态）+ 234 测试通过 |
| S-03 | 回归测试锁定"manifest 哈希随 candidate_revision 变化"语义（generate 后 revision 2 vs validate 后 revision 3，哈希必不同）——防未来重构静默破坏批准绑定 | 测试 `test_candidate_runtime.py` | ✅ 新增 `test_manifest_hash_changes_from_generate_to_validate_s03` |
| S-05 | SKILL.md 明确：沙箱/VM/模拟宿主无法产生真实宿主版本信号时，probe 报 `incompatible`/`version_unverified` 是预期的 fail-closed 行为，非安装失败；不得伪造版本证据 | `SKILL.md` | ✅ 文档（0.1.10 模拟教训：模拟环境无宿主版本 → 永远 incompatible） |

> 0.1.12 含运行时代码改动（registry diagnose）；wheel 从源码构建（无 pyc，可复现），234 测试通过、覆盖率 90%。

## 三点二、0.1.13 修复（2026-08-10，T-01 审批 guard 前置）

| 项 | 内容 | 文件 | 验证 |
|---|---|---|---|
| T-01 | 物化字节绑定死锁（0.1.12 模拟发现）：原字节绑定在事务 guard 求值前烙入 state，guard 拒绝（如非 user 签发者）后修正批准被 tamper 拦 → 死锁需新建候选。修复：`TransactionManager.preflight_approval` 在任何副作用前校验审批策略（只读不消费）；guard 通过后（completion）才烙字节；Git 初始化与生成文件写入移到 preflight 之后。策略拒绝时目标项目与候选零副作用，可直接重试修正批准。VUL-01"已提交字节不可静默改写"由生命周期门（completed 候选不可再物化）保留 | 运行时 `transactions/manager.py` + `candidate/materialize.py` | ✅ 新增 `test_materialize_rejects_then_retries_with_corrected_approval_t01`（拒绝保持 validated + 修正重试成功）与 `test_materialize_completed_candidate_cannot_be_reopened_t01`（completed 后重物化被生命周期拦）；236 测试通过、覆盖率 90% |
| T-03 | SECURITY-AUDIT 状态表过时：VUL-08/VUL-10 仍标"待 I-03/I-04"，但 0.1.9 已交付 I-03/I-04 → 更新为已修复 | `SECURITY-AUDIT.md` | ✅ 文档状态与发布事实对齐 |

> 0.1.13 含运行时代码改动（物化 guard 前置）；wheel 从源码构建（无 pyc，可复现），236 测试通过、覆盖率 90%。

## 三点三、0.1.14 修复（2026-08-10，U-01 物化 hook 锁内化 + S-04 probe 噪音）

| 项 | 内容 | 文件 | 验证 |
|---|---|---|---|
| U-01 | T-01 竞态消除：物化副作用 hook（生成文件/artifacts/evidence 副本）移入 TransactionManager 锁内、权威 guard 与批准复核后、WAL 提交前。锁内策略拒绝（竞态：批准被另一进程消费/时钟过期）时目标项目零副作用（本次新建的 .git 回滚），候选保持 validated，修正批准干净重试。恢复路径先重跑 hook 把文件重写为精确期望字节再恢复 commit 失败 | 运行时 `transactions/manager.py`（materialize_hook 参数）+ `candidate/materialize.py` | ✅ 新增 `test_materialize_preflight_passes_but_locked_guard_rejects_u01`（preflight 过/锁内拒绝 → validated + 零副作用 + 修正重试成功）、`test_materialization_tampered_audit_rejected_after_completion`；239 测试通过、覆盖率 90% |
| S-04 | probe receipts 直通分支不再把未验证的 caller evidence_refs 回显进报告审计字段（0.1.10 模拟发现的审计噪音）；无 receipts 分支保留（caller refs 已被 R-04 门验证） | 适配器 `adapters/probe.py` | ✅ 新增 `test_probe_receipts_branch_filters_caller_refs_s04`（有 receipts+伪造 → active_verified 且 evidence_refs 仅含审计路径） |

> 0.1.14 含运行时代码改动（物化 hook 锁内化）；wheel 从源码构建（无 pyc，可复现），239 测试通过、覆盖率 90%。

## 三、优先修复建议（按 2026-08-10 状态更新）

**第一批（高 · 治理完整性）**
1. ✅ **VUL-01 + VUL-02**：已修复（字节绑定 + canonical subject_hash），0.1.7 强化（B-03 绑定答案内容）。批准记录的密码学签名（Ed25519）经评估后**有意不采用**：当前威胁模型由审批流程控制覆盖（显式哈希批准、用户在场、状态机前置门），记为设计决策而非待办。
2. ✅ **VUL-03**：已修复（300s 容差 + --force-recover），0.1.7 实战验证。

**第二批（中 · 可用性与流程）**
3. ✅ **VUL-04**：已修复（陈旧锁自清理）。
4. ✅ **VUL-05**：已修复（生命周期 + 0.1.5 追加式防清空 + 0.1.7 B-04 实质答案）。
5. ✅ **VUL-06**：已修复（0.1.9 预检后固定运行时路径，wrapper 共享 _runtime.resolve_runtime）。
6. ✅ **VUL-07**：已修复（evidence 副本 + 0.1.8 P6 运行时写入面）。
7. ✅ **VUL-08**：已修复（0.1.9 SKILL.md Git 硬前置契约与运行时门统一）。

**第三批（低 · 健壮性）**
8. ✅ VUL-09 / VUL-11 已修复；✅ VUL-10 已修复（0.1.9 超时 dirty 标记 + 幂等清理建议）。

**已关闭项**：H1（批准签名）——经评估有意不采用，由审批流程控制覆盖（见第一批第 1 条）。0.1.9 已交付 I-03/I-04/VUL-06/VUL-10/I-06 全部收尾。0.1.10（R-01~R-05，Codex 复审批）已交付：版本范围统一 + fail-closed 解析、冻结设计语义 schema（防空壳）、决策 Q&A 绑定、evidence 真实性校验、Windows 长路径 fallback（见二点九）。

---

## 四、审计结论

该 skill 的核心治理机制（冻结闸门、五层校验、批准绑定、fail-closed 钩子）在模拟中表现真实可靠——所有流程性错误都被运行时拦截并给出明确恢复指引。**主要薄弱环节集中在"信任根"层**：哈希绑定依赖执行者自觉（VUL-01/VUL-02）、恢复路径在异常环境下无逃生口（VUL-03/VUL-04）、治理证据无版本控制（VUL-07）。这三类问题不修复，治理链路的"不可伪造"属性是名义上的而非密码学保证的。

> 注：本次审计基于 0.1.0 发布版在模拟环境中的行为，未对运行时全部代码做穷举审查；漏洞编号为本文档内部编号，不代表官方 CVE 编号。
