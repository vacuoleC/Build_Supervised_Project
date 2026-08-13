
# Assets Folder Scan Report — D:\coding\Build_Supervised_Project\assets

## Overview
The folder contains **5 files** (4 skill-template files + 1 bundled Python wheel), in a flat layout with one subfolder `assets\runtime`:
- assets\candidate-approval.yaml.tmpl — 1,025 B
- assets\controller-SKILL.md.tmpl — 1,925 B
- assets\frozen-design.yaml.tmpl — 4,409 B
- assets\interview-evidence.yaml.tmpl — 423 B
- assets\runtime\supervised_project-0.1.13-py3-none-any.whl — 146,081 B (~142.7 KB)

These are the template + runtime assets of the "build-supervised-project" Meta Skill: the .tmpl files are the interview/freeze/approval/controller templates the Meta Skill fills in, and the wheel is the deterministic `supervised` runtime that generated Controller Skills call.

## 1. Template placeholder syntax (common)
- YAML templates use **angle-bracket placeholders**: `"<uuid-v4>"`, `"<candidate-manifest-sha256>"`, `"<utc-timestamp>"`, `"<project-relative-path>"` etc. — quoted YAML strings to be substituted at generation time.
- controller-SKILL.md.tmpl uses **Jinja-style double-brace variables**: `{{project_slug}}`, `{{project_id}}`, `{{project_uid}}`, `{{controller_revision}}`.
- Inline **Chinese comments** give authoring rules (e.g. "boolean literals: true/false without quotes", "only use the 9 formal capability keys, no natural-language descriptions").

## 2. Per-file detail

### assets\frozen-design.yaml.tmpl (4,409 B, 115 lines)
The frozen project design — the core governance artifact the Meta Skill produces after interviewing the user.
Top-level keys (13): `schema_version`, `project_uid`, `project_id`, `project_slug`, `project_design_revision`, `controller_revision`, `root_goal`, `final_acceptance`, `inputs`, `deliverables`, `environments`, `network_permissions`, `permissions`, `budgets`, `governance`, `modules`, `framework_adapters`, `unresolved_non_blocking_items`, `domain_designs`.
Key sections and required fields:
- `inputs[]`: input_id, path_or_reference, format, scale, schema, provenance, license, version, sha256, read_only (bool literal), sensitivity (public|internal|restricted|confidential).
- `deliverables[]`: deliverable_uid (uuid-v4), format, target_path, required (bool), acceptance_criteria[], validators[] (validator-id-and-version), review_policy, evidence_requirements[].
- `environments[]`: environment_id, environment_type (control|persistence|compute|data|publish), os, shell, host_alias, connection_method (local|ssh|slurm|container|wsl|other), project_path, writable_paths[], interpreter, environment_manager (conda|uv|venv|container|wsl|other), resources {cpu,gpu,memory,disk}, responsibility, data_retention_policy, path_mappings[], credential_references[], network_policy_ref (defaults to "network_permissions").
- `network_permissions`: 8 named entries (literature_and_web_search, public_data_download, free_api, paid_api, dependency_installation, private_remote_service, project_data_upload, remote_compute_start), each {allowed_scope[], data_level, approval_rule}.
- `permissions`: filesystem[], commands[], dependency_changes[], external_side_effects[].
- `budgets`: time, attempts, tokens, money, storage, compute, network — each a limit-and-thresholds string.
- `governance`: review_rules[], pause_rules[], cancellation_rules[], recovery_rules[], change_request_rules[].
- `modules[]`: module_id, module_uid, goal, acceptance_criteria[], dependencies[], environment_ids[], deliverable_uids[], permission_scope[], budget_scope[], events[] (event_id, goal, inputs, outputs, acceptance_criteria, dependencies, split_rule, first_wave_subtasks[] with subtask_id/action/acceptance_criteria).
- `framework_adapters[]`: adapter_id restricted to enum `<codex|claude-code|cline-sdk|cline-ide|roo-code>`, required (bool), required_capabilities[] restricted to the **9 formal capability keys**: project_discovery, startup_context, stop_interception, auto_continue, pre_compact_checkpoint, post_compact_recovery, tool_pre_guard, tool_post_observe, session_end_observe.
- `unresolved_non_blocking_items` (empty list) and `domain_designs` (empty map) as extensibility slots.

### assets\interview-evidence.yaml.tmpl (423 B, 14 lines)
Evidence record of the Meta Skill's interview phase. Top-level keys: `questions_and_answers` (list), `sources` (list), `decisions` (list), `assumptions` (list), `pending_questions` (list), `input_file_hashes` (map). The only populated example: `decisions` with fields decision_id ("DEC-001" pattern), revision, status (`proposed`), supersedes (null), source (`user-interview`), subject (the actual decision content/answer), subject_hash (lowercase sha256). Comment B-03: subject participates in the decision subject_hash computation (RFC 8785 canonical binding, per wheel METADATA). pending_questions is append-only per release notes (M2).

### assets\candidate-approval.yaml.tmpl (1,025 B, 31 lines)
A single-use, explicit approval record bound to a candidate manifest. Fields: approval_id (uuid-v4), project_uid, lifecycle_epoch (1), policy_type (`explicit`), action (`freeze_candidate`), subject_type (`candidate`), subject_uid (uuid-v4), subject_hash (candidate-manifest sha256), scope {project_uid, lifecycle_epoch, actions:[freeze_candidate], work_item_uids:[], path_prefixes:[], change_request_id:null, candidate_manifest_hash}, issued_by {actor_type:`user`, actor_id, authenticated_by:`host-session`}, issued_at (utc-timestamp), expires_at (null), max_uses (1), used_count (0), reusable (false), revoked_at (null), evidence_refs[] (a Chinese comment explains these are **post-write references** to artifacts the materialization transaction will create, e.g. artifacts/generation/1-approval.json — do NOT pre-create them or the materialization plan will conflict and trigger candidate_plan_changed).

### assets\controller-SKILL.md.tmpl (1,925 B, 30 lines)
Jinja-templated Markdown — the single project-specific Controller Skill generated for a project. Front-matter: name `{{project_slug}}-controller`, description mentioning `{{project_id}}`. Body sections:
- Header states this is the only Controller Skill for project `{{project_uid}}`, Controller revision `{{controller_revision}}`.
- "Reconstruct before acting": use host recovery payload or local supervised registry; verify controller_manifest.json; load only needed context (project_design.yaml, monitor.yaml, current Module design, ledger evidence).
- "Execute within frozen scope": work only inside the frozen Module graph; Module/Event/Subtasks stay project data; change request required for scope/module/policy/capability/Controller changes; continue until blocked/paused/review/complete/cancelled/host limit; preserve evidence + exact recovery point before yielding.
- "Hard boundaries" (7 prohibitions): do not write monitor.yaml; do not append whatwedo.jsonl; do not execute WAL recovery directly; do not modify the Controller Skill or generator-owned files; do not create Module/leaf Skills; do not invoke the Meta Skill implicitly; do not treat adapter installation as activation (require the formal local capability report).

## 3. Bundled wheel — assets\runtime\supervised_project-0.1.13-py3-none-any.whl (146,081 B)
Successfully inspected via python zipfile (python available in the environment). Valid zip/pure wheel:
- **Name**: supervised-project; **Version**: 0.1.13; **Requires-Python**: >=3.10; **Summary**: "Deterministic runtime and Meta Skill resources for supervised long-running projects"; License: MIT (License-File: LICENSE, Copyright 2026 supervised-project contributors); Metadata-Version 2.5; Generator: hatchling 1.32.0; Wheel-Version 1.0; Root-Is-Purelib: true; Tag py3-none-any.
- **Dependencies**: filelock<4,>=3.16; jsonschema<5,>=4.23; platformdirs<5,>=4; pyyaml<7,>=6.0; rfc8785<1,>=0.1. Dev extra: hypothesis, mypy, pytest, pytest-cov, ruff, types-jsonschema, types-pyyaml.
- **Entry point**: `supervised = supervised_project.cli:main` (console script).
- **Contents** (79 files): package modules — `supervised_project` with adapters/ (catalog, hooks, local, planners, probe), candidate/ (core, materialize, validation), generator/core, gitops/core, guards/ (approvals, engine), installation/core, ledger/core, registry/core, resources/ (validation), state/ (policy, store), transactions/ (lease, manager, models, wal), cli.py, errors.py, py.typed; plus `resources/` shipping adapter configs (claude-code settings.json, cline-sdk index.js + package.json, codex hooks.json, cline-family supervised-project.md template), 6 policy catalogs (adapter-baseline, approval-policies, event-catalog, guard-registry, state-transitions, work-item-lifecycle), and 17 JSON schemas (incl. frozen-design.schema.json, candidate-manifest, candidate-validation, controller-manifest, approval-record, ledger-event, transaction, guard-result, etc.). dist-info: METADATA, WHEEL, entry_points.txt, RECORD, licenses/LICENSE.
- Purpose (from its README-in-METADATA): the deterministic runtime behind the Meta Skill — generated Controller Skills submit Initialization/Transition requests through `supervised_project.transactions.TransactionManager` and never write state/ledger/approval/WAL themselves; the Meta Skill factory (skill/build-supervised-project/) stops after an approved candidate is materialized. scripts/preflight.py prefers this local wheel over a PATH-installed runtime for approval-gated recovery commands.

## 4. Quick reference — key fields per template
| Template | Top-level keys | Key required/example fields | Placeholder syntax |
|---|---|---|---|
| frozen-design.yaml.tmpl | 19 keys incl. modules, deliverables, environments, network_permissions, budgets, governance, framework_adapters | adapter enum codex/claude-code/cline-sdk/cline-ide/roo-code; 9 formal capability keys; bool literals unquoted; sha256; uuid-v4s | "<...>" quoted angle-bracket |
| interview-evidence.yaml.tmpl | questions_and_answers, sources, decisions, assumptions, pending_questions, input_file_hashes | decisions: decision_id DEC-001, subject + subject_hash (RFC 8785 binding, B-03) | "<...>" placeholders |
| candidate-approval.yaml.tmpl | approval_id, project_uid, lifecycle_epoch, policy_type, action, subject_*, scope, issued_by, issued_at, expires_at, max_uses, used_count, reusable, revoked_at, evidence_refs | policy_type: explicit; action: freeze_candidate; max_uses:1; post-write evidence_refs (do not pre-create) | "<...>" placeholders |
| controller-SKILL.md.tmpl | front-matter name/description + sections Reconstruct/Execute/Hard boundaries | {{project_slug}}, {{project_id}}, {{project_uid}}, {{controller_revision}}; 7 hard-boundary prohibitions | {{...}} Jinja vars |

## Notes / limitations
- All 5 files read successfully; nothing was blocked by the sandbox. The wheel was fully inspectable (python + zipfile available).
- File sizes are byte-exact from Get-ChildItem (Length column).
