# Pitloop Roadmap & Delivery Plan

**Current Release:** `v1.4.0` on `main` (MIT, public at `Endlesscrazz/pitloop`; CI matrix is Linux & macOS across Python 3.11–3.13 + Node 24).

This file tracks what is shipped and the ordered milestones ahead. Deep design docs live in [SPEC.md](SPEC.md) and `docs/moonshot/01–05`.

---

## Shipped (`v1.0.0`)

- **Core Control Plane:** SQLite WAL task state machine, atomic `state.json`, isolated git worktrees, Herdr/pool/subprocess/container backends, and zero-token Claude Code `AbovePrompt` mod (`mod/ocx-mod`).
- **Routing & Token Hygiene:** Hot-swappable `models.toml`, `<15ms` `skill-match`, cheap read-only `delegate-run`, `bulk-read`/`exec`/`shunt-guard`, and native Claude/Codex/Gemini JSONL token telemetry.
- **Two-Stage Merge Gate:** Deterministic Stage 1 `verify` (clean tree, diff-only secret scan, path scope, deleted/skipped-test integrity guard, `git patch-id --stable` receipts) + opposite-vendor Stage 2 `review` loading `REVIEW.md` from `base_commit` with diff coverage enforcement and 2-round hard cap.
- **Goals & Portable Profiles:** `goal` rollups in SQLite + `state.json` + Mod UI; dry-run-default `profile init`/`sync`/`eject` with fenced blocks and SHA-256 backups.
- **Unattended Wave Loop & Learning:** Zero-token `loop` supervisor with 7 SQLite-persisted circuit breakers (merging only to `wave/*`), anti-bloat `learn` blocker miner + `<=3` JIT lesson injector, and subagent-aware `rollover` state machine.
- **CI & Verification:** `822` Python tests + `330` Mod formatter tests + `uv build` passing in GitHub Actions at `v1.0.0`.

---

## Shipped (`v1.0.1` – `v1.1.0`)

- **Workspace Profiles:** Named profiles (`-P <name>`) isolate config, ledger, and cache per workspace.
- **Telemetry v2 & Insights:** Richer token/turn telemetry and `pitloop insights` reports.
- **Unified Hooks & Guardrails:** One hook contract across Claude, Codex, and Antigravity, with the rollover inline cap. Codex `exec_command` is detected and matched; Antigravity `PreToolUse` now emits `{"decision": "allow"}`.
- **Cleanup:** `clean --delete-remote` removes merged remote task branches.
- **`worktree.toml` Provisioner:** `.env` linking, cache bootstrap, deterministic `PORT_OFFSET` per worktree, rollback on failed provisioning.
- **Self-Healing `doctor --fix`:** `doctor --check-workspace` (dry run) and `--fix` clear stale `.git/index.lock`, prune orphaned worktrees, and repair drifted hooks.
- **Quota Failover & Watchdog:** `loop start --failover codex,gemini --watchdog-sec 90` fails over to opposite-vendor executors on quota exits and flags stalled workers.
- **S0 → S4 Delta:** Anonymous aggregate record in `docs/benchmarks/s4-delta-2026-12-09.json` (R3+ review share 33.33% → 26.27%; non-Claude task share 12.70% → 18.64%).
- **CI & Verification:** `1,639` Python tests + `330` Mod formatter tests + `uv build`.

---

## Shipped (`v1.1.1` – `v1.1.2`)

- **Overnight Loop Execution:** `loop start --execute` runs headless subprocess argv per task, enforces CodexBar subscription quota caps, and frames the Master-planner Mod with `planner_waits` alerts (Option 4).
- **Wave 1 Verification Control Plane:**
  - `pitloop lock --slot <name> [--timeout SEC] -- <cmd>`: kernel `flock(2)` verify slot, no PID files; exits `124` on slot timeout.
  - Wall-vs-monotonic host sleep guard marks runs `INTERRUPTED_BY_SLEEP`, so a suspended run never certifies.
  - Per-project `port_range` / `port_env_var` / `compose_teardown_cmd`: `cut` and `pitloop_dispatch` lease a loopback port and write `.pitloop-ports.env`; `clean` releases it with a scoped compose teardown.
  - Provisioner adds generated files to `.git/info/exclude`.
- **Gate & Fleet Reliability:**
  - `pitloop accept` feeds `queue`; `queue` stamps `task_goals.merged_at`; `clean --into` deletes the merged branch.
  - `pitloop amend` edits a packet in flight; `tell` returns a task to `running`.
  - Review gets `--max-rounds` and `300s`/`600s` timeouts that do not burn rounds; `pitloop_gate --parallel-review` runs reviewers together.
  - Idle pool slots are reclaimed automatically; stale `status` entries are compacted.

---

## Shipped (`v1.2.0`)

- **60-Day Rule Decay:** `last_triggered_at` is tracked per approved lesson (stamped by `learn --match --record-trigger`). `learn --prune [--days N] [--apply]` lists stale lessons as a dry run and retires them only with `--apply`. Pinned lessons and review-due prose rules are never retired.
- **Empirical Routing Calibration:** `calibrate --routing [--project P] [--tier 1|2|3] [--min-runs N] [--config PATH] [--json]` ranks harnesses per repo from verified pass rates, review rounds, and token cost. It fails closed on thin data. `--apply` writes `projects.<name>.executor` to `config.json` with a SHA-256 backup. Plain `calibrate` keeps the critic Cohen's kappa report.
- **Verify/Clean False-Failure Fixes & Planner Wake-up:** `verify` supports per-project `scope_mode`/`hard_wall_paths` (wired from the loaded config, including `--config-path`), pairs renamed tests, and measures scope from the merged target; `clean` tests ancestry against fetched `origin/<default>`. Tasks persist `planner_pane_id`/`planner_session`, and every review verdict (`review`, `pitloop_gate`) prompts the owning planner pane, including an idle planner whose own background review finishes.

---

## Shipped (`v1.3.0`)

- **Declarative TOML Harness Manifests (`harnesses/*.toml`):** Plug in third-party CLIs (Aider, OpenCode, Goose, local Ollama) with a short manifest and zero Python code changes. `pitloop harnesses [--include-bundled] [--manifest-dir PATH] [--json]` lists built-in and manifest harnesses with family, executable, default model, aliases, and source. `pitloop models --include-bundled-manifests` adds the bundled manifests to the model table.
- **Community Topology Presets:** `solo`, `team`, and `fleet` starter profiles for `tmux`, `herdr`, or `headless` runtimes. `pitloop profile presets [--json]` lists them. `pitloop profile init <dir> --preset <name> [--runtime <rt>] [--rollover-hooks|--no-rollover-hooks]` writes `topology.toml`, `worktree.toml`, and starter Claude `SubagentStart` / `SubagentStop` / `Stop` rollover hook templates on `--apply`.
- **Planner-Wait Detection:** The `Stop` hook detects plain-text planner waits, and `user-prompt-submit` clears them.

---

## Shipped (`v1.4.0`)

- **Invisible Middleware Default-On:** Middleware now runs by default. `PITLOOP_AUTO_MW=0` is the kill switch. A daemon-thread deadline keeps the `cut` matcher under 50 ms and drops late results. `review` mines lessons from closed loops, and `clean` records routing outcomes.
- **Portable Profile Bootstrap:** `pitloop init --from <git-url> [--dest PATH] [--apply] [--no-doctor] [--json]` makes a shallow clone and syncs the profile. It is a dry run unless `--apply` is given. A symlink containment guard rejects escaping links, the dry-run preview maps onto the real destination, SHA-256 backups protect replaced files, and a `doctor` check runs after apply.
- **Minimal Codex MCP Allowlist:** `defaults.executor_mcp_allowlist` or `projects.<name>.executor_mcp_allowlist` disables every other Codex MCP server with `-c mcp_servers.<name>.enabled=false` on Codex executors (`pitloop run`) and Codex critics (`pitloop review`, loop review).
- **Load-Aware Heavy-Suite Budget (opt-in):** `pitloop lock --load-threshold <F> [--load-workers <N>]` lowers the pytest-xdist worker count when the 1-minute load average is above the threshold. Per-project `verify_load_threshold` / `verify_load_workers` apply the same rule to `verify` acceptance runs; only the unquoted worker digits change, so shell operators and `"$VAR"` stay intact.
- **Master-Planner-Only Pitloop Mod:** The Pitloop Mod shows in Master-planner scope only by default (`OCX_MOD_PROJECT_STRIP=1`). Project planners opt in with `/ocx show`.

---

## Next Milestones

### `v1.5.0` — Closed Self-Learning Loop, Shared Middleware, Tmux Parity & Public Distribution
1. **Piece 1 + 2 — Closed Self-Learning Loop & Shared Middleware (`v15-p1-self-learning-and-middleware`):**
   - Extract shared `src/ocx/middleware.py` used by both `cli.py` (`cut`) and `mcp_server.py` (`pitloop_dispatch`), eliminating duplicated auto-injection logic.
   - Persist `injected_lesson_ids` on tasks (`tasks` schema migration), stamp `last_triggered_at` on default-on injection (`record_trigger=True`), and attribute `catch_count` when a task passes review cleanly without recurring an injected lesson's canonical blocker category.
   - Add `pitloop learn --list [--status all|proposed|approved|dismissed|retired]` and scope overrides (`--repo`, `--domain`, `--path-glob`, including clearing with `""`) on `pitloop learn --approve`.
   - Fold in 2 review-hardening notes from `session-identity-at-birth`: fail-open `record_session_identity` (never drop SessionStart banner on read-only state dir; skip persisting when `cfg.hooks.enabled` is false) and `.strip()` `workspace.project_dir`.
2. **Piece 3 — First-Class `TmuxBackend` (`v15-p2-tmux-backend`):**
   - Implement `TmuxBackend(RuntimeBackend)` in `src/ocx/backends.py` (wire `--backend tmux` in `select_backend` to match `topology_presets.py` `solo`/`team` presets), forwarding `OCX_*` / `PITLOOP_*` env vars and probing pane liveness.
   - Add tmux planner wake-up in `src/ocx/hooks.py` (`tmux send-keys` when `planner_pane_id` starts with `%`).
3. **Piece 4 — Public Distribution (`v15-p3-release-distribution`):**
   - Add `.github/workflows/release.yml` on `v*` tags using PyPI Trusted Publishing (OIDC, zero long-lived tokens) so users can install via `uv tool install pitloop`.
   - Publish `Endlesscrazz/homebrew-tap` (`Formula/pitloop.rb`) with automated tag bump so users can run `brew install Endlesscrazz/tap/pitloop`.
   - Point local developer launchers (`pitloop`, `ocx2`) exclusively to this repo once active sessions are idle.

### Optional / Future
- [ ] **Native Windows parity (optional):** Escape Windows paths in TOML generation, cross-platform shell runner for Stage 1 checks, Windows file locking, and re-enable `windows-latest` CI.

