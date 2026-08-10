# supervised-project

`supervised-project` is the deterministic runtime and source repository for
the `build-supervised-project` Meta Skill. The Meta Skill interviews a user,
freezes a project design, and generates exactly one project-specific
Controller Skill. The generated Controller requests deterministic operations
from the `supervised` runtime; it never implements state, ledger, approval, or
recovery writes itself.

**Version:** 0.1.9-dev · **License:** MIT

## Release history

| Version | Summary |
|---|---|
| **0.1.9-dev** | Runtime path pinned after preflight (VUL-06), Git contract unified (I-03), validate timeout dirty marker (I-04), release provenance (I-06). |
| **0.1.8-dev** | Probe report history (P5), runtime write-surface reporting (P6), audit fix-status rewrite (I-01). |
| **0.1.7-dev** | P1 hardening from the Codex review: preflight version floor, formal frozen-design schema, decision hashes bind answers, Q&A answers required, probe activation trust model. |
| **0.1.6-dev** | Freeze idempotency rebinds the approval hash (P3); meta-skill maps interview capabilities to the nine formal keys (P2). |
| **0.1.5-dev** | Pending interview questions are append-only: they can no longer be cleared or dropped, and non-draft states with unresolved pending questions fail validation (M2). |
| **0.1.4-dev** | Source tree restored to match the fixed 0.1.1 wheel: approval-byte transaction binding, canonical decision subject hashes, approval clock tolerance, stale-lock self-cleanup, pending-question lifecycle, materialization evidence copies, installer hygiene. |
| 0.1.1 (wheel) | The eleven VUL fixes from the first security audit; distributed as a rebuilt wheel in the Meta Skill release, not committed to this repository. |
| 0.1.0 | Initial stage-reviewed release (protocol, runtime, adapters, Meta Skill factory). |

The repository is being delivered in reviewed stages. Stage 1 freezes the
protocol, schemas, policy catalogs, adapter assurance model, and traceability
baseline. Stage 2 implements the exclusive runtime write boundary for project
state, registered guards, approval consumption, the canonical hash-chained
ledger, local writer leases, WAL commits, and fail-closed crash recovery.
Stage 3 implements isolated interview candidates, deterministic generation of
exactly one project Controller Skill, five-layer candidate validation,
approval-bound materialization, exact-path Git finalization, the platform-local
clone registry, and dry-run-first adapter installation orchestration. Stage 4
adds all five logical adapter backends, conservative host/version/activation
probes, lifecycle recovery hooks, and the distributable
`build-supervised-project` Meta Skill with an end-to-end factory workflow. The
four host families remain distinct from the five logical adapters: Cline SDK
and Cline IDE have separate contracts. Roo Code ships only as a retired-product
advisory rules bridge.

The current implementation can be checked with:

```powershell
python -m pip install -e ".[dev]"
supervised resources validate
supervised candidate --help
supervised registry --help
supervised install --help
supervised adapter --help
supervised resume --help
pytest
ruff check .
mypy src
```

The Meta Skill source is in `skill/build-supervised-project/`. It is a factory,
not a project runner: after an approved candidate is materialized it stops, and
later project work is governed by the single generated
`skills/<project-slug>-controller/SKILL.md`. Modules, Events, and Subtasks stay
as YAML data and never become leaf Skills.

The Skill's five thin wrappers resolve the `supervised` executable from `PATH`.
Install the runtime with `pipx` or `uv tool` and ensure that tool environment's
binary directory is on `PATH`. A self-contained Skill release may include one
compatible wheel under `assets/runtime/`; `scripts/preflight.py` prefers that
local wheel when it reports approval-gated recovery commands.

Shared state is written only through
`supervised_project.transactions.TransactionManager`. A project Controller
Skill submits an `InitializationRequest` or `TransitionRequest`; it does not
write `monitor.yaml`, `whatwedo.jsonl`, approval consumption, leases, or WAL
files directly. An interrupted transaction is resumed with
`TransactionManager.recover(transaction_id, workspace_instance_id=...)`,
which rejects cross-clone replay and latches local failsafe state whenever the
physical before/after image is ambiguous.

Terminal WAL directories are intentionally retained as clone-local recovery
and audit evidence. Committed and aborted records do not block new work;
unfinished or ambiguous state does. A candidate is generated under
`.supervised-candidates/` (or an outside-project
fallback), never changes the local registry in generate-only mode, and needs an
exact manifest-bound approval before materialization. Installation is a
separate transaction: its dry-run hash includes concrete adapter targets and
the planned local-registry operation, and a successful install remains
`installed_inactive` until a later capability probe verifies the declared host
surface, observed hooks, installed hashes, and required formal capability
vector. Advisory adapters never claim `active_verified`.
