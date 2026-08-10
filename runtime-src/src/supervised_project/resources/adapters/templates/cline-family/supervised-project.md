# Supervised project controller bridge

- Locate this project only through the installed `supervised-project` registry; do not guess a parent directory.
- Load the single generated Controller Skill declared by `controller_manifest.json` before resuming project work.
- Treat Module, Event, and Subtask definitions as project data. Do not create Module or leaf Skills.
- Call the `supervised` runtime for state, approval, ledger, lease, integrity, and recovery operations.
- Never write `monitor.yaml` or append `whatwedo.jsonl` directly.
- Rules are advisory. If the runtime reports missing or incompatible capabilities, stop and ask for `supervised adapter probe` or manual `supervised resume`.
