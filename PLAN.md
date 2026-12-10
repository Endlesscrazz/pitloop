# Pitloop Roadmap & Delivery Plan

**Current Release:** `v1.1.0` (MIT, public at `Endlesscrazz/pitloop`; CI matrix is Linux & macOS across Python 3.11–3.13 + Node 24).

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

## Next Milestones

### Release & Distribution
- [ ] Cut GitHub Release `v1.1.0` from green `main` and fill the Homebrew `sha256`.
- [ ] Publish PyPI package (`uv tool install pitloop`) and Homebrew formula tap (`brew install Endlesscrazz/tap/pitloop`).
- [ ] Point local developer launchers (`pitloop`, `ocx2`) exclusively to this repo as the single canonical source once active sessions are idle.
- [ ] Wire optional Claude Code `SubagentStart` / `SubagentStop` / `Stop` rollover hooks into starter profile templates.
- [ ] **Native Windows parity (optional):** Escape Windows paths in TOML generation, cross-platform shell runner for Stage 1 checks, Windows file locking, and re-enable `windows-latest` CI.

### `v1.2` — Calibration & Long-Horizon Learning
- [ ] **60-day rule decay:** Track `last_triggered_at` per approved rule/lesson and flag unused rules via `pitloop learn --prune`.
- [ ] **Empirical routing calibration:** Auto-tune per-repo harness/tier defaults from verified SQLite pass rates, review rounds, and token cost (`pitloop calibrate`).

### `v1.3` — Open Harness Ecosystem
- [ ] **Declarative TOML harness manifests (`harnesses/*.toml`):** Plug in third-party CLIs (Aider, OpenCode, Goose, local Ollama) with a 15-line manifest and zero Python code changes.
- [ ] **Community topology presets:** Ready-to-use `solo`, `team`, and `fleet` starter profiles (`tmux`, Ghostty/Herdr, headless).
