# Changelog

## 0.1.9+cowork - Unreleased (cowork branch)

- Ed25519 approval signatures (H1): unsigned approvals are rejected at
  materialization by default (approval_signature_required) unless
  --allow-unsigned; signed records are verified against the canonical
  payload and may be pinned to a trusted public key (--trusted-key)
- New approvals module: canonical payload hashing, sign/verify, keypair
  generation; scripts/sign_approval.py is the user-side signing tool
  (private key stays on the user's machine)
- approval-record.schema.json gains an optional signature block
- cryptography dependency added

## 0.1.9 - Unreleased

- VUL-06: wrapper scripts resolve the runtime through a shared
  preflight-verified path (_runtime.py); a PATH change after preflight can no
  longer silently switch the executable, and a preflight rejection does not
  fall back to a fresh PATH lookup
- I-03: SKILL.md states Git as a hard materialization prerequisite with
  explicit --approve-git-init disclosure, matching the runtime gate
- I-04: validate_candidate.py emits a machine-readable dirty marker plus an
  idempotent cleanup command when generation times out or crashes
- I-06: README documents release provenance (wheel sha256 per version)

## 0.1.8 - Unreleased

- P5: probe reports keep a timestamped history plus a probe-audit.jsonl line
  per run, so later probes cannot erase the audit trail
- P6: materialize reports the runtime-managed write surface
  (runtime_written_paths with sha256) so users can verify everything the
  runtime created, not just generator-planned operations
- I-01: SECURITY-AUDIT fix-status table now ties every item to a version,
  commit, regression test, and verification method; VUL-08/VUL-10 marked as
  partial with I-03/I-04 as open follow-ups
- I-07: README version/plugin/Python/requirement statements unified

## 0.1.7 - Unreleased

- P1 security hardening from the independent Codex review:
  - B-01: preflight rejects runtimes below 0.1.6 (older 0.1.x carry known
    vulnerabilities) and pins the recovery command line
  - B-02: frozen designs must satisfy the formal closed
    frozen-design.schema.json before hashing or freezing
  - B-03: decision subject_hash now binds the decision's actual subject
    (content/answer); different answers always produce different hashes
  - B-04: Q&A entries require a substantive answer; hollow question_id-only
    entries cannot close blocking questions
  - B-05: adapter active_verified requires the detected host version to fall
    inside the adapter's declared tested range and host-produced evidence
    references; forged observations fail closed
  - CLI: candidate commands require absolute candidate paths (clear error
    instead of a misleading state error)

## 0.1.6 - Unreleased

- Freeze idempotency fix (P3): re-freezing a byte-identical design no longer
  short-circuits when the state is bound to a previous approval hash; the
  state rebinds to the target hash instead of drifting (disk new, state old).
- The meta-skill now documents the nine formal adapter capability keys and
  requires interview capability descriptions to be mapped to them (P2),
  preventing `controller_manifest_invalid` on generate.

## 0.1.5 - Unreleased

- Make pending interview questions append-only: `record_interview` can no
  longer clear or drop pending questions (M2). A pending question is only
  closed by a matching Q&A evidence entry, and state validation rejects
  non-draft states that still carry unresolved pending questions, so an
  emptied list can no longer smuggle unresolved blocking questions past the
  freeze gate.

## 0.1.4 - Unreleased

- Restore the 0.1.1 audit-fix sources into the repository. The eleven VUL
  fixes (approval-byte transaction binding, canonical decision subject hashes,
  approval clock tolerance, stale-lock self-cleanup, pending-question
  lifecycle, materialization evidence copies, and installer hygiene) shipped
  in the 0.1.1 wheel but were never committed here; the source tree now
  matches the wheel it distributes.

## 0.1.0 - Unreleased

- Freeze the initial controller protocol and adapter assurance model.
- Add the first schema and policy resource set.
- Archive the approved QA decision sources and legacy tool fixtures.
- Add the exclusive state/ledger transaction runtime with leases, WAL recovery,
  approval consumption, registered guards, and clone-local failsafe latching.
- Add candidate-local interview evidence, monotonic frozen revisions,
  deterministic one-Controller generation, conflict classification, five-layer
  validation, and approval-bound materialization.
- Add exact-path Git initialization commits and idempotent commit recovery.
- Add the integrity-checked platform-local clone registry and manifest-bound
  moved-clone repair.
- Add dry-run-first adapter installation orchestration, exact plan approval,
  local install/uninstall reports, and inactive-by-default registration.
- Add the Stage 3 CLI surface and defensive tests for candidate, registry,
  installation, generator, Git, and transaction recovery boundaries.
- Add built-in Codex, Claude Code, Cline SDK, Cline IDE, and Roo Code adapter
  assets with manifest-bound project-local installation planners.
- Add formal capability probes, activation-state updates, redacted lifecycle
  hook auditing, bounded stop re-entry, compact recovery, and manual resume.
- Add the `build-supervised-project` factory Skill, canonical Controller
  template, five thin wrappers, interview/design/approval assets, and an
  end-to-end existing-repository test that emits exactly one Controller Skill.
- Add snapshot/resource synchronization guards and conservative retired-product
  handling for the Roo Code advisory bridge.
- Make source distributions reproducible with an explicit top-level file
  allowlist, independent of untracked review documents or workspace files.
- Let packaged Meta Skill releases advertise an included compatible runtime
  wheel while preserving approval before installation and package-index fallback.

## 0.1.9+cowork 验证记录（2026-08-10 · cowork 分支 anty-ptm 模拟）

- 全流程通过：访谈 3 轮（25 DEC + 4 ASM + 21 Q&A）→ freeze（7567b657）→ validate 五层 pass（manifest 543d3f2a）→ materialize（git 6453f57）→ install（installed-inactive）→ probe（incompatible fail-closed）
- **H1 签名实战验证**：用户本地签名 approval（sign_approval.py，ed25519，公钥 40c9be92）→ 物化 --trusted-key 验证通过（未走 --allow-unsigned）；用户核对 subject_hash 三重一致
- 227 单测全过 + 签名链/物化门/端到端验证全过
