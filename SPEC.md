# Pitloop Technical Specification (`v1.6.x` → `v1.7-dev`)

**Status:** Canonical specification for the `pitloop` control plane (`v1.6.0` stable tag, `v1.7.0` development on `main`, snapshot `2026-12-23`). `pitloop` is the primary command and `src/pitloop/` holds the engine package. The old `ocx` and `ocx2` aliases and `src/ocx/` shim are temporary and go away in `v1.7.0` (`M11`, see [docs/MIGRATION.md](docs/MIGRATION.md)).

Pitloop is a zero-dependency local control plane for multi-harness coding agents. Support varies by tool and operation; see [docs/CAPABILITIES.md](docs/CAPABILITIES.md). It enforces task contracts, worktree isolation, deterministic verification, tamper-proof opposite-family code review, portable user profiles, bounded unattended wave loops, anti-bloat JIT lessons, and subagent-aware context rollover.

---

## 1. Runtime Guarantees & Non-Goals

- **Zero external Python runtime dependencies:** Python `3.11+` standard library and SQLite WAL only.
- **Supported platforms:** macOS and Linux (Windows via WSL2). Pitloop uses POSIX process groups, `AF_UNIX` sockets, `fcntl` locks, `/bin/sh` acceptance runners, and symlinks.
- **No hidden LLM calls in the control plane:** Routing, skill matching, verification, wave supervision, lesson retrieval, rollover decisions, and UI rendering execute deterministically in Python or TypeScript at zero token cost.
- **Never merges to `main`:** Unattended waves merge only onto `wave/<name>` branches. Human approval owns promotion to `main`.
- **Honest evidence:** Offline tests prove the behavior in this spec. No live model, account, billing plan or live planner trial backs it. A field the ledger never recorded is reported as `unknown`.
- **Reversible profile adoption:** `pitloop profile init` and `sync` default to dry-run, write only inside fenced markers, store SHA-256 backups, and restore exact pre-apply bytes on `pitloop profile eject`.

---

## 2. Architecture Layers

1. **Private Portable Profile (user-owned repo):**
   - Live runtime files beside `config.json`: `models.toml`, `guardrail_rules.toml`, `workflow.toml`.
   - Profile templates & metadata: `profile.toml`, `topology.toml`, `worktree.toml`, `guardrails.toml`, `contexts/*.toml`, and `skills/`.
   - Path tokens (`${HOME}`, `${WORKSPACE_ROOT}`, `${CACHE_DIR}`) expand strictly against target home, never host home.
2. **Core Control Plane (`src/pitloop/` engine package; `src/ocx/` temporary alias shim):**
   - **Ledger & State Machine (`store.py`, `state_machine.py`, `schema.py`):** SQLite WAL ledger (override via `PITLOOP_DB_PATH`) and atomic UI snapshot (override via `PITLOOP_STATE_PATH`). With no profile and no path setting, state defaults to `~/.local/share/ocx`. A migrated profile uses `~/.local/share/pitloop/profiles/<name>`.
   - **Worktrees & Backends (`worktree.py`, `backends.py`, `containers.py`, `herdr.py`, `process_utils.py`):** Isolated git worktrees, `inplace`, `pool` (Herdr panes), `subprocess`, and opt-in `container` (Docker/OrbStack) backends with process-group cleanup and merge-receipt stamping on `pitloop clean` (refusing final merge credit when `HEAD` sits on a `wave/*` branch).
   - **Routing, Shunt & Delegation (`models_config.py`, `router.py`, `skill_match.py`, `delegate_runner.py`, `shunt.py`):** Hot-swappable `models.toml` tier map, `<15ms` deterministic skill matching with tree isolation, read-only cheap delegation (`delegate-run`), and large-read shunting (`bulk-read`, `exec`, `shunt-guard`) covering `cat`/`head`/`tail`/`sed`, cumulative per-file read caps, and native cheap-reader credit.
   - **Guardrails & Universal Hooks (`guardrails.py`, `universal_hook.py`, `harness_hooks.py`, `harness_sync.py`):** One hook contract across harnesses with command-position secret matching (commands, redirects, runners, heredocs, standalone captures), role-boundary launch checks, opt-in read-only git unpushed footer (`[git: unpushed=N]`), and `harness-sync` recognition of live `pitloop hook --event` entries.
   - **Two-Stage Merge Gate (`verifier.py`, `critic.py`):**
     - *Stage 1 (`verify`):* Clean worktree, diff-only secret scan, allowed-path scope, inherited `PYTHONPATH` clearing, **deleted/skipped-test integrity guard**, fast/full acceptance checks, and `git patch-id --stable` verification receipts.
     - *Stage 2 (`review`):* Opposite-vendor critic loading `REVIEW.md` strictly from `git show <base_commit>:REVIEW.md`, bounded rename-aware diff fallback for oversized diffs, diff coverage check, strict JSON blockers/notes schema, and a hard review-round cap (Tier 2: two rounds, Tier 3: three, unless a lower cap is configured).
   - **Bounded Unattended Wave Loop (`loop_engine.py`, `dag.py`, `autofix.py`):** Zero-token DAG supervisor with 7 SQLite-persisted circuit breakers (next planned evolution: Goal-to-Result autonomous loop in [PLAN.md](PLAN.md) adding idempotent restart, hashed goal contracts, non-blocking reviewer Q&A, pre-launch capability probe, three-state final goal verification with bounded planner repair, and `pitloop goal watch`):
     1. Required `--spend` cap (fail-closed if omitted).
     2. Active wall-clock cap (default `6h`, excluding host sleep gaps `>= 120s`).
     3. Hard 2-round fix cap per task.
     4. 3 consecutive task failures.
     5. No-progress breaker (same failing diff hash).
     6. Same-error breaker (repeated error signature).
     7. Frozen hook-set hash (trips if hook files mutate mid-run).
   - **Anti-Bloat Self-Learning (`lessons.py`):** Mines repeated review blockers (`>= 2` distinct tasks), ranks fixes along a strongest-first ladder (`code_invariant -> check -> review -> repo_rule -> global_rule`), injects at most 3 path/domain-matched JIT lessons per task (`<15ms`), and supports expiry/pruning.
   - **Subagent-Aware Rollover (`rollover.py`):** Tracks active subagent count per planner session under an `fcntl` lock. Defers `/clear` while subagents work (up to configurable leeway, hard context cap, and optional absolute `rollover.max_context_tokens` ceiling) and drains immediately once the last subagent exits.
   - **Durable Delegation & Named Planner Inbox (`delegate_jobs.py`, `PlannerInbox`):** Background delegation jobs persist in the ledger. Named inbox commands (`pitloop inbox send/wait/pull/status`) support pull/lease delivery and receipt-evidence-wins reconciliation. Offline tests cover it, including an MCP stdio client. Live planner delivery (`CP11`) stays unverified.
   - **Quota Failover (`failover_cooldown.py`, `cooldown`, `loop start --failover`):** Per-provider-family cooldowns steer executor choice (including headless waited `pitloop run --backend subprocess --wait`), never reviewer choice. See [docs/QUOTA-FAILOVER.md](docs/QUOTA-FAILOVER.md).
   - **Observability & Governance (`outcomes.py`, `tokens.py`, `budgets.py`, `insights.py`, `otel.py`, `autonomy.py`, `arch_sync.py`, `goals.py`, `doctor.py`, `calibrate.py`, `evals.py`):** Read-only `pitloop outcomes --evidence-report`, profile-isolated JSONL token telemetry with separate sync freshness (`token_sync_meta`) and per-task attribution status, spend budgets, OTLP traces, Tier A/B/C decision ledger + 90s `catchup`, goal rollups, and critic calibration.
3. **Zero-Token Claude Code Mod (`mod/ocx-mod/`):**
   - TypeScript `AbovePrompt` plugin reading `state.json`. Never writes SQLite, never runs agents, and stays hidden in executor panes.

---

## 3. Core CLI Surface

| Group | Commands |
|---|---|
| **Task lifecycle** | `cut`, `update`, `run`, `pool`, `status`, `list`, `event`, `hold`, `unhold`, `reopen`, `dismiss`/`clear`, `clean` |
| **Verification & review** | `verify`, `review`, `autofix`, `graph`, `queue` |
| **Routing & token hygiene** | `models`, `route`, `skill-match`, `delegate-route`, `delegate-run`, `bulk-read`, `exec`, `shunt-guard`, `tokens`, `budget-check` |
| **Unattended loop & learning** | `loop` (`start`, `status`, `stop`), `learn` (`--mine`, `--match`, `--approve`, `--dismiss`, `--prune`), `rollover` |
| **Goals & profiles** | `goal` (`create`, `list`, `status`, `update`), `profile` (`presets`, `init`, `status`, `sync`, `eject`, `migrate`), `init`, `harnesses`, `harness-sync`, `doctor` |
| **Quota failover & delegation** | `cooldown` (`mark`, `clear`, `status`), `inbox`, `outcomes` |
| **Governance & telemetry** | `decision`, `catchup`, `arch-check`, `audit-rules`, `calibrate`, `eval`, `trace`, `stats`, `diagnostics`, `container-reap` |

See `pitloop <command> --help` for exact flags and JSON schemas.

---

## 4. Storage & State Contracts

- **SQLite ledger:** `$PITLOOP_DB_PATH`, WAL mode, busy timeout enabled. Without a profile or path setting, the default sits in `~/.local/share/ocx`.
- **Atomic UI snapshot:** `$PITLOOP_STATE_PATH`, written via temp file + atomic `os.replace`. Schema details live in [docs/CONTRACTS.md](docs/CONTRACTS.md).
- **Legal task states:** `queued`, `running`, `verifying`, `reviewing`, `ready_to_merge`, `held`, `needs_you`, `failed`, `archived`.
- **Configuration:**
  - Hot-swappable model map: `$PITLOOP_MODELS_PATH`. See [docs/PROFILES.md](docs/PROFILES.md).
  - General config: `~/.config/ocx/config.json` (holds `defaults.*` keys, including the failover keys).
  - Profile ownership manifest: `~/.config/ocx/profile-ownership.json`.
  - Settings use `PITLOOP_*` names. The matching `OCX_*` names stay accepted during `v1.6.x`. A conflicting pair is refused before any store opens. Details: [docs/MIGRATION.md](docs/MIGRATION.md).

---

## 5. Verification Bar

Every release must pass hermetically without touching live user state. The test count changes with each commit, so this spec names commands, not counts.
- **Python suite:** run `python3 -B -m unittest discover -s tests -p 'test_*.py'` from the repository root with `PYTHONPATH=src` and a clean temporary home. The command is in [README.md](README.md). CI runs it on Ubuntu and macOS with Python `3.11`, `3.12` and `3.13`.
- **Mod formatter suite:** `node --test mod/ocx-mod/hooks/format.test.mjs` on Node `22.18+` / `24+`.
- **Package build:** `uv build` wheel + sdist check, then an offline installed-wheel gate.
- **Leak check:** Zero hardcoded user paths, secrets, or private strings in tracked files. `scripts/commit_msg_hygiene.py` scans text against a private local blocklist.

Snapshot: 2026-12-23 (`v1.6.0` stable tag / `v1.7-dev` on `main`). Re-run the commands to get current results.
