# Pitloop Roadmap & Delivery Plan

**Current Release:** `v1.6.0` is the stable tag. CI covers Linux and macOS with Python 3.11–3.13 and Node 24.

**Baseline (snapshot 2026-12-23):** `v1.6.0` plus `v1.7.0` development landed on `main`: quota failover, core/profile separation, named durable inbox, `src/pitloop/` engine package transfer (`M08a`), profile-isolated token telemetry and freshness (`BL-46`/`BL-47`), universal hook-drift parity (`BL-43`), and the Part 2 bugfix wave (`BL-55`, `BL-56`, `BL-57`, command-position secret guard, clean merge stamping). Next planned feature: the **Goal-to-Result Autonomous Loop**, followed by `v1.7.0` OCX retirement (`M09`–`M12`, [docs/MIGRATION.md](docs/MIGRATION.md)).

This file tracks what is shipped and the ordered milestones ahead. The current specification is [SPEC.md](SPEC.md). Early design notes live in [docs/moonshot/](docs/moonshot/README.md) and are historical. Open items are in [BACKLOG.md](BACKLOG.md).

---

## Shipped (`v1.0.0`)

- **Core Control Plane:** SQLite WAL task state machine, atomic `state.json`, isolated git worktrees, Herdr/pool/subprocess/container backends, and zero-token Claude Code `AbovePrompt` mod (`mod/ocx-mod`).
- **Routing & Token Hygiene:** Hot-swappable `models.toml`, `<15ms` `skill-match`, cheap read-only `delegate-run`, `bulk-read`/`exec`/`shunt-guard`, and native JSONL token telemetry for each supported tool.
- **Two-Stage Merge Gate:** Deterministic Stage 1 `verify` (clean tree, diff-only secret scan, path scope, deleted/skipped-test integrity guard, `git patch-id --stable` receipts) + opposite-vendor Stage 2 `review` loading `REVIEW.md` from `base_commit` with diff coverage enforcement and 2-round hard cap.
- **Goals & Portable Profiles:** `goal` rollups in SQLite + `state.json` + Mod UI; dry-run-default `profile init`/`sync`/`eject` with fenced blocks and SHA-256 backups.
- **Unattended Wave Loop & Learning:** Zero-token `loop` supervisor with 7 SQLite-persisted circuit breakers (merging only to `wave/*`), anti-bloat `learn` blocker miner + `<=3` JIT lesson injector, and subagent-aware `rollover` state machine.
- **CI & Verification:** `822` Python tests + `330` Mod formatter tests + `uv build` passing in GitHub Actions at `v1.0.0`.

---

## Shipped (`v1.0.1` – `v1.1.0`)

- **Workspace Profiles:** Named profiles (`-P <name>`) isolate config, ledger, and cache per workspace.
- **Telemetry v2 & Insights:** Richer token/turn telemetry and `pitloop insights` reports.
- **Unified Hooks & Guardrails:** One hook contract across all supported harnesses, with the rollover inline cap. Shell-command tool calls from every harness are detected and matched, and every harness gets an explicit allow decision.
- **Cleanup:** `clean --delete-remote` removes merged remote task branches.
- **`worktree.toml` Provisioner:** `.env` linking, cache bootstrap, deterministic `PORT_OFFSET` per worktree, rollback on failed provisioning.
- **Self-Healing `doctor --fix`:** `doctor --check-workspace` (dry run) and `--fix` clear stale `.git/index.lock`, prune orphaned worktrees, and repair drifted hooks.
- **Quota Failover & Watchdog:** `loop start --failover <tool-list> --watchdog-sec 90` fails over to other executors on quota exits and flags stalled workers.
- **S0 → S4 Delta:** Anonymous aggregate record in `docs/benchmarks/s4-delta-2026-12-09.json` (R3+ review share 33.33% → 26.27%; non-Claude task share 12.70% → 18.64%).
- **CI & Verification:** `1,639` Python tests + `330` Mod formatter tests + `uv build`.

---

## Shipped (`v1.1.1` – `v1.1.2`)

- **Overnight Loop Execution:** `loop start --execute` runs headless subprocess argv per task, enforces subscription quota caps, and shows `planner_waits` alerts in the planner Mod.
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

## Shipped (`v1.6.0`)

- **Control-Plane Governance & State Reliability (`16-A`, `16-B`):** Commit-bound admission (`attempt_id` + `contract_fingerprint`), scoped review-round authorizations (`CP02`), hard round caps, durable launch claims, and runtime bindings (`CP03`, `CP04`).
- **Durable Background Delegation & Pull/Lease `PlannerInbox` (`16-C`, offline-tested):** Persistent `delegation_jobs` and `planner_delivery_*` tables with lease-based claim/ack/reconcile (`pitloop inbox`) and receipt-evidence-wins settlement (`F2`). Offline tests include an MCP stdio client; live planner trials (`CP11`) remain separately gated.
- **Pitloop-First Commands, Settings & Reversible Synthetic Migration (`M01`–`M07`):** Public inventory guard (`docs/migrations/v16-ocx-inventory.md`), `pitloop/<task_id>` default branches, `PITLOOP_*` settings with `OCX_*` compatibility warnings, dual-disable and live recipient checks for planner notifications, WAL-aware `pitloop profile migrate` preview/apply/recovery with retired-ledger DDL guards (verified on synthetic homes), and an offline installed-wheel gate (`M07`).
- **Honest Offline Evidence & Reconciliation (`16-D`):** Read-only `pitloop outcomes --evidence-report --json` (`src/ocx/outcomes.py`) covering request-ID overlap scoring with dependency checks, producer-receipt provider independence, Window 1 diagnosis replay across amendments, and explicit `"unknown"` / `None` reporting for unrecorded metrics.
- **Verification:** Hermetic Python suite in a clean `env -i` environment with no live-DB reads, plus `uv build` and an offline wheel install gate. The count changes with each commit; the run command is in [README.md](README.md).

### C1a benchmark audit & disposable observer hold (`2026-12-13`)

The benchmark draft separates delivery from lesson outcomes and destination integration from independent verification.
See the [measurement method](docs/benchmarks/METHODOLOGY.md) and [C2 feasibility addendum](docs/benchmarks/PILOT-PROTOCOL-ADDENDUM-2026-12-13.md).
**Hold:** Complete the disposable observer rehearsal before any canary or enrollment.

### Status of former `v1.5.0` checklist items

- **Shared learning middleware:** Done (offline-tested; default-on since `v1.4.0` with `PITLOOP_AUTO_MW=0` kill switch; evidence: `tests/test_v2_invisible_middleware.py`, `tests/test_v14_cli_and_release.py`).
- **tmux backend:** Done for baseline worker runs (offline-tested; evidence: `tests/test_backends.py`, `tests/test_v16_m03_pitloop_settings.py`; broader terminal-agnostic portability continues in `v1.7.0`).
- **Release automation:** Done (CI workflow `.github/workflows/release.yml`, `scripts/render_homebrew_formula.py`, `tests/test_release_distribution.py`, and `v1.6.0` tag push).
- **Publication and tap availability before recommending registry installs:** **Not done** — PyPI Trusted Publisher publication and `Endlesscrazz/homebrew-tap` availability are not yet live-verified. Tracked under `v1.7.0` below (and `README.md` keeps git-tag installation until both are confirmed live).

---

## In Progress on `main` (`v1.7.0` Cycle, Snapshot `2026-12-23`)

- **Quota Failover & Override Enforcement:** `pitloop use` override resolver, `pitloop cooldown mark/clear/status`, headless waited-run reactive quota failover (`pitloop run --backend subprocess --wait`), derived vendor-neutral failover chains, and lock-free read-only git status checks.
- **Core / Profile Separation & Role-Boundary Hardening:** Live `guardrail_rules.toml` and `workflow.toml` profile loaders (`examples/profiles/solo`, `examples/profiles/fleet`), launch-environment role/project enforcement (`PITLOOP_ROLE`, `PITLOOP_PROJECT`), and a public coupling guard keeping core vendor-neutral.
- **Named Durable Inbox:** `pitloop inbox send`, read-only `pitloop inbox wait`, `pitloop inbox pull --mark-read`, and `pitloop inbox status` built on the profile ledger.
- **Engine Package Transfer (`M08a`):** Engine modules moved from `src/ocx/` into `src/pitloop/`; `src/ocx/` now holds only a thin compatibility shim (`__init__.py`) until alias retirement (`M11`).
- **Profile-Isolated Token Telemetry & Freshness (`BL-46`, `BL-47`):** Scoped log discovery, ingestion, watermarks (`token_sync_meta`), budgets, and insights strictly to the active profile's `match_paths`, separating sync freshness from per-task attribution status (`matched`, `missing`, `delayed`, `unknown`).
- **Universal Hook-Drift Parity (`BL-43`):** `harness-sync` recognizes live universal `pitloop hook --event` hook registrations and rejects flat or misquoted hook commands (non-dry sync remains held pending explicit approval).
- **Stage 1 / Stage 2 Gate & Token-Hygiene Wave (Part 2 Bugfixes):**
  - `BL-14`: Stage 1 `verify` clears inherited `PYTHONPATH` before running acceptance and lint checks.
  - Bounded rename-aware diff fallback in `get_review_diff` for oversized review diffs such as package moves.
  - Command-position secret matching in `guardrails.py` (matches actual commands, redirects, runners, heredocs, and standalone captures instead of quoted prose).
  - Clean merge stamping in `pitloop clean` with insights receipts, while denying final merge credit when `HEAD` sits on a `wave/*` branch.
  - `BL-55`: Optional `rollover.max_context_tokens` absolute context ceiling (`min(threshold_pct, max_context_tokens)`).
  - `BL-56`: Opt-in read-only git unpushed footer (`[git: unpushed=N]`) in prompt hooks.
  - `BL-57`: Closed shunt read bypasses (`head`, `tail`, `sed`, cumulative per-file read cap) and credited configured native cheap subagents.

---

## Next Milestones

### Next Planned Feature — Goal-to-Result Autonomous Loop (Approved `2026-12-22`)

Turns `pitloop loop` from a task-by-task runner into a verified goal-to-result workflow while keeping `main` human-merged and every setting vendor-neutral. Build order: **`2 -> 4 -> 1 -> 3 -> 5`** (with `5` able to run in parallel with `1` and `3` once `4` lands):

1. **Change 2 — Idempotent Restart:** Skip tasks already merged onto `wave/*`, requiring both a recorded merge receipt and git ancestry proof (fail closed on missing commits or drifted task specs).
2. **Change 4 — Unified Goal Contract (`pitloop goal create --from-file`, `BL-68`):** Store one hashed goal file (`spec_sha256`, `result`, `checks`, `limits` including `max_goal_repair_rounds`, generic `allowed_reviewers`, and enforced `allowed_executors`/`allowed_models` across `run`, `loop`, failover, and repair). `pitloop loop start` refuses silent file drift.
3. **Change 1 — Non-Blocking Reviewer Q&A:** Route reviewer `ask` findings to `owner_planner` through the durable inbox (`loop_questions`, `pitloop loop answer`) while unblocked tasks continue running. Timeout parks only the blocked task and its dependents (`completed_with_parked`).
4. **Change 3 — Pre-Launch Capability Probe, Three-State Final Goal Gate & Bounded Planner Repair:**
   - Probe declared checker capabilities (DB, local server, browser, output directory, headless permissions) before launching the first worker.
   - After all tasks merge onto `wave/*`, run deterministic goal checks plus an independent opposite-vendor final verifier requiring an explicit verdict line (`pass`, `fail`, or `could_not_check`; process exit `0` without a verdict is always `could_not_check`).
   - `could_not_check` consumes `0` repair rounds and lists every unrun check and reason. On `fail`, route evidence to `owner_planner` for bounded planned repair (`limits.max_goal_repair_rounds`, default `1`), re-run the entire final gate, and escalate to the user if it fails again.
5. **Change 5 (`BL-62`) — Zero-Token `pitloop goal watch`:** Native read-only watchdog tracking task progress, planner pane health/stalls, usage caps via fast incremental subset token sync, and reviewer policy compliance, triggering `pitloop goal stop` on cap breach.

### `v1.7.0` Completion — Retire OCX and clean the core (`M09`–`M12`)

- `M08a` engine transfer (`src/ocx/` → `src/pitloop/`) is landed on `main`. Remaining retirement milestones: switch all internal consumers (`M09`), verify one clean working week without `ocx`/`ocx2` calls (`M10`), remove `ocx` and `ocx2` aliases (`M11`), and rehearse clean install, upgrade, interruption, and rollback on Pitloop alone (`M12`).
- Strengthen runtime portability so workflows run identically across `herdr`, `tmux`, and headless modes.
- Keep docs vendor-neutral and beginner-first: one front page ([README.md](README.md)), one visual architecture overview ([docs/architecture-overview.html](docs/architecture-overview.html)), and one page per topic ([docs/PROFILES.md](docs/PROFILES.md), [docs/QUOTA-FAILOVER.md](docs/QUOTA-FAILOVER.md), [docs/MIGRATION.md](docs/MIGRATION.md)).
- Work through remaining daily-reliability items in [BACKLOG.md](BACKLOG.md) (`BL-33` fail-closed `PreToolUse`, `BL-36` bounded lock folder, `BL-37` `VIRTUAL_ENV`/`PYTHONHOME` isolation, `BL-38` eager MCP imports, `BL-45` explicit `--executor` model resolution, `BL-48` reversible mixed-history repair, `BL-49`–`BL-54`, `BL-58`–`BL-64`).
- Confirm live PyPI publication and `Endlesscrazz/homebrew-tap` availability after `v1.7.0` closes before recommending registry installs in `README.md`.

### `v1.8.0` & `v1.9.0` — Guardrail Parity, Multi-Provider Gateways & Benchmarks

- **`v1.8.0`:** Opt-in profile-driven guardrail parity (`BL-29`–`BL-31`), gateway model-vendor vs. quota-bucket split (`BL-34`), native same-harness inbox transport metadata (`BL-35`), and shared workflow service expansion.
- **`v1.9.0`:** Declarative multi-provider CLI adapters (`BL-39`) and reproducible offline `pitloop bench` evaluation suite (`BL-40`).

### Optional / Future
- [ ] **Native Windows parity (optional):** Escape Windows paths in TOML generation, cross-platform shell runner for Stage 1 checks, Windows file locking, and re-enable `windows-latest` CI.

