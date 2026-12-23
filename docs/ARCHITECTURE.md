# Pitloop Architecture (`v1.6.0` → `v1.7-dev`)

Pitloop sits between the human architect and replaceable coding harnesses.
This page describes what the `2026-12-23` `main` checkout does, what its offline tests prove, and what is planned next.
It makes no claim about a live model, account, billing plan or live planner trial.

![Pitloop architecture](assets/pitloop-architecture.svg)

For the interactive 5-tab architecture explorer (Overview, Architecture Inspector, Lifecycle Simulator, Capabilities Matrix, and Goal-to-Result Roadmap), open [`architecture-overview.html`](architecture-overview.html) in any browser (offline, zero external dependencies).
For the finalized 9-packet Goal-to-Result implementation plan and validated goal file, see [`plans/goal-to-result-plan.md`](plans/goal-to-result-plan.md) and [`plans/goal-to-result.toml`](plans/goal-to-result.toml).
For what each test proves, read [`CAPABILITIES.md`](CAPABILITIES.md). For the core and profile split, read [`PROFILES.md`](PROFILES.md).

## Four Strict Boundaries
1. **Claude Code Mod (`mod/ocx-mod/`)**: Zero-token TypeScript UI rendered in Claude Code's `AbovePrompt` band. Reads the profile's `state.json`. Never runs agents, never writes SQLite, never injects prompt text.
2. **Pitloop Control Plane (`src/pitloop/`; `src/ocx/` temporary alias shim)**: Python 3.11+ package (standard library and `sqlite3`). Owns profile-isolated log ingestion and freshness, the task state machine, git worktree contracts, layered verification, universal guardrails and hooks, rollover/shunt controls, routing telemetry, durable background jobs and the named planner inbox.
3. **Terminal Runtime (`Ghostty + Herdr`, `tmux`, or `headless`)**: Owns panes, tabs, agent detection (`working`, `blocked`, `done`, `idle`) and pane focus. Optional: Pitloop degrades cleanly when Herdr is absent.
4. **Coding Harnesses (any registered CLI)**: Execute tasks inside isolated git worktrees behind quota failover and perform read-only opposite-family diff reviews.

## Command names, package layout and settings (`v1.6` → `v1.7-dev`)
The full upgrade guide is [`MIGRATION.md`](MIGRATION.md).
- `pitloop` and `python -m pitloop` are the primary command line. `src/pitloop/` now holds the engine package (`M08a` landed on `main`).
- `src/ocx/__init__.py` is a thin compatibility shim, and `ocx`/`ocx2` remain temporary forwarding aliases (warning on stderr, stdout unchanged) until `M11` removes them in `v1.7.0`.
- Settings are `PITLOOP_*`. The `OCX_*` names stay as a compatibility layer until `M11`. A conflicting `PITLOOP_*`/`OCX_*` pair is refused before any store opens.
- New task branches default to `pitloop/<task_id>`. Existing `ocx/*` branches keep being tracked.
- With no profile and no path setting, state still defaults to `~/.local/share/ocx`. A migrated profile uses `~/.local/share/pitloop/profiles/<name>`.

## Core / Profile separation, guardrails and telemetry (`v1.7-dev`)
- **Live profile files:** `models.toml`, `guardrail_rules.toml`, and `workflow.toml` load beside `config.json` without placing private names or vendor preferences in core.
- **Universal hooks & guardrails:** One hook contract enforces command-position secret scanning (commands, redirects, runners, heredocs, standalone captures), launch-environment role/project boundaries, shunt read guards (`cat`/`head`/`tail`/`sed`, cumulative per-file caps, native cheap-reader credit), optional `rollover.max_context_tokens` ceilings, and opt-in read-only git prompt footers (`[git: unpushed=N]`). `harness-sync` recognizes live `pitloop hook --event` registrations.
- **Profile-isolated telemetry & freshness:** Token log discovery, ingestion, watermarks (`token_sync_meta`), budgets, and insights filter strictly by the active profile's `match_paths` and report sync freshness separately from per-task attribution status (`matched`, `missing`, `delayed`, `unknown`).
- **Stage 1 / Stage 2 gate hardening:** `verify` clears inherited `PYTHONPATH`; `review` falls back to bounded rename-aware diffs on large package moves; `clean` stamps proved merges and records insights receipts while refusing final merge credit when `HEAD` sits on a `wave/*` branch.

## Durable background jobs and the named planner inbox (`16-C`, `v1.7-dev`)
- Background delegation runs as durable jobs in the profile ledger (`delegation_jobs`). A job records its owner, state, `started_at` and `finished_at`.
- Planner delivery is pull/lease (`pitloop inbox send`, read-only `wait`, `pull --mark-read`, `status`). A planner pulls items from `PlannerInbox`, holds a lease, acknowledges, then acts. An expired lease needs reconciliation (receipt evidence wins).
- The CLI (`pitloop inbox`) and the MCP server share one inbox service.
- The legacy synchronous delegate path still blocks its MCP stream. Live planner delivery (`CP11`) has had no live trial.

## Quota failover
- Cooldowns are kept per provider family (`pitloop cooldown mark/clear/status`). Both `pitloop loop start` and headless `pitloop run --backend subprocess --wait` switch executors on classified quota exits; cooldowns never pick or block a reviewer. See [`QUOTA-FAILOVER.md`](QUOTA-FAILOVER.md).

## Profile migration and recovery (M04-M06)
- `pitloop profile migrate --preview` is read-only. `--apply` backs up, stages, checks parity and switches one profile. `--resume` and `--rollback` recover from a sealed restore manifest.
- A migrated legacy ledger gets a retirement marker, so the old path cannot silently accept new work.
- Offline tests use synthetic homes only. Profile files are described in [`PROFILES.md`](PROFILES.md).

## Next planned architecture: Goal-to-Result Autonomous Loop (`PLAN.md`)
Approved build order `2 -> 4 -> 1 -> 3 -> 5` (queued next; zero auto-merge to `main`):
1. **Idempotent restart (Change 2):** Skip tasks already merged onto `wave/*` when both merge receipts and git ancestry agree; fail closed on missing commits or spec drift.
2. **Unified hashed goal contract (Change 4):** `pitloop goal create --from-file` stores canonical `spec_sha256`, `result`, `checks`, `limits` (`max_goal_repair_rounds`), and generic `allowed_reviewers`; `loop start` refuses silent drift.
3. **Non-blocking reviewer Q&A (Change 1):** Route reviewer `ask` findings to `owner_planner` via durable inbox (`loop_questions`, `pitloop loop answer`) while independent tasks continue; timeout parks only the blocked task and dependents.
4. **Pre-launch capability probe, 3-state final gate & bounded repair (Change 3):** Test declared checker capabilities before launching workers; after all tasks merge to `wave/*`, run deterministic checks + independent opposite-vendor final verification returning explicit `pass`, `fail`, or `could_not_check` (`exit 0` without a verdict line = `could_not_check`, `0` repair rounds). On `fail`, route to `owner_planner` for one bounded planned fix (`default = 1`) and re-run the entire final gate before escalating.
5. **Zero-token `pitloop goal watch` (Change 5, `BL-62`):** Monitor task state, planner pane stalls, reviewer compliance, and usage caps via fast incremental subset token sync, invoking `pitloop goal stop` on cap breach.

## Honest evidence boundaries (16-D, M07)
- `src/pitloop/outcomes.py` scores read-only. It traces one `request_id` across choice, job, response, decision and outcome. A field nobody recorded stays `unknown`.
- Ordinary-choice overlap and forced-delegation success are scored apart. A forced run never earns ordinary credit.
- Reviewer independence is judged from the executed provider in a producer-written receipt, never from the requested harness or model.
- `pitloop outcomes --evidence-report --json` opens the ledger read-only (`mode=ro`) and never writes it. With no organic live evidence, effectiveness is `unknown`. With no verified destination merge, the merge ratio is `null`.
- The installed-wheel gate builds a wheel from `pyproject.toml`, installs it into a fresh venv, and runs it outside the checkout from clean and synthetically upgraded homes.
- Live planner trials (`CP11`) have not run. No document here claims one.
