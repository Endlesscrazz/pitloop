# Pitloop v1.6 Architecture

Pitloop sits between the human architect and replaceable coding harnesses.
This page describes what the v1.6 checkout does and what its offline tests prove.
It makes no claim about a live model, account, billing plan or live planner trial.

![Pitloop architecture](assets/pitloop-architecture.svg)

For an interactive view, open [`architecture-overview.html`](architecture-overview.html) in a browser.
For what each test proves, read [`CAPABILITIES.md`](CAPABILITIES.md). For the core and profile split, read [`PROFILES.md`](PROFILES.md).

## Four Strict Boundaries
1. **Claude Code Mod (`mod/ocx-mod/`)**: Zero-token TypeScript UI rendered in Claude Code's `AbovePrompt` band. Reads the profile's `state.json`. Never runs agents, never writes SQLite, never injects prompt text.
2. **Pitloop Control Plane (`src/ocx/`, `src/pitloop/`)**: Python 3.11+ package (standard library and `sqlite3`). Owns log and run ingestion, the task state machine, git worktree contracts, layered verification, routing telemetry, durable background jobs and the planner inbox.
3. **Terminal Runtime (`Ghostty + Herdr`)**: Owns panes, tabs, agent detection (`working`, `blocked`, `done`, `idle`) and pane focus. Optional: Pitloop degrades cleanly when Herdr is absent.
4. **Coding Harnesses (`Claude Code`, `Codex`)**: Execute tasks inside isolated git worktrees and perform read-only opposite-family diff reviews.

## Command names and settings (v1.6)
The full upgrade guide is [`MIGRATION.md`](MIGRATION.md).
- `pitloop` and `python -m pitloop` are the primary command line. `src/pitloop/cli.py` forwards to the engine in `src/ocx/cli.py`.
- `ocx` and `ocx2` are temporary forwarding aliases. They warn on stderr, keep stdout unchanged, and are removed in v1.7.
- Settings are `PITLOOP_*`. The `OCX_*` names stay as a v1.6 compatibility layer. A conflicting `PITLOOP_*`/`OCX_*` pair is refused before any store opens.
- New task branches default to `pitloop/<task_id>`. Existing `ocx/*` branches keep being tracked.
- The engine package keeps the name `src/ocx/` in v1.6. Moving the engine into `src/pitloop/` is scheduled for v1.7 (`M08`).
- With no profile and no path setting, state still defaults to `~/.local/share/ocx`. A migrated profile uses `~/.local/share/pitloop/profiles/<name>`.

## Durable background jobs and the planner inbox (16-C)
- Background delegation runs as durable jobs in the profile ledger (`delegation_jobs`). A job records its owner, state, `started_at` and `finished_at`.
- Planner delivery is pull/lease. A planner pulls items from `PlannerInbox`, holds a lease, acknowledges, then acts. An expired lease needs reconciliation.
- The CLI (`pitloop inbox`) and the MCP server share one inbox service.
- The legacy synchronous delegate path still blocks its MCP stream. Live planner delivery has had no live trial.

## Quota failover
- Cooldowns are kept per provider family. They steer executor choice and never pick or block a reviewer. See [`QUOTA-FAILOVER.md`](QUOTA-FAILOVER.md).

## Profile migration and recovery (M04-M06)
- `pitloop profile migrate --preview` is read-only. `--apply` backs up, stages, checks parity and switches one profile. `--resume` and `--rollback` recover from a sealed restore manifest.
- A migrated legacy ledger gets a retirement marker, so the old path cannot silently accept new work.
- Offline tests use synthetic homes only. Profile files are described in [`PROFILES.md`](PROFILES.md).

## Honest evidence boundaries (16-D, M07)
- `src/ocx/outcomes.py` scores read-only. It traces one `request_id` across choice, job, response, decision and outcome. A field nobody recorded stays `unknown`.
- Ordinary-choice overlap and forced-delegation success are scored apart. A forced run never earns ordinary credit.
- Reviewer independence is judged from the executed provider in a producer-written receipt, never from the requested harness or model.
- `pitloop outcomes --evidence-report --json` opens the ledger read-only (`mode=ro`) and never writes it. With no organic live evidence, effectiveness is `unknown`. With no verified destination merge, the merge ratio is `null`.
- The installed-wheel gate builds a wheel from `pyproject.toml`, installs it into a fresh venv, and runs it outside the checkout from clean and synthetically upgraded homes.
- Live planner trials (`CP11`) have not run. No document here claims one.
