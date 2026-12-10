<div align="center">

# Pitloop

**One zero-dependency control plane for multi-harness coding agents.**

Coordinate **Claude Code**, **Codex CLI**, **Antigravity (`agy`)**, and **Gemini CLI** across isolated git worktrees and containers with deterministic merge gates, opposite-vendor review, hot-swappable models, and bounded unattended wave loops.

[![CI](https://github.com/Endlesscrazz/pitloop/actions/workflows/ci.yml/badge.svg)](https://github.com/Endlesscrazz/pitloop/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Endlesscrazz/pitloop?color=blue)](https://github.com/Endlesscrazz/pitloop/releases/tag/v1.1.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab.svg)](pyproject.toml)
[![Zero Dependencies](https://img.shields.io/badge/runtime%20deps-0%20(stdlib%20%2B%20SQLite)-2ea043.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

[Quickstart](#quickstart) · [How It Works](#how-it-works) · [What It Stops](#what-it-enforces-in-code) · [Commands](#command-reference) · [Spec](SPEC.md) · [Roadmap](PLAN.md)

</div>

---

<p align="center">
  <img src="docs/assets/pitloop-architecture.svg" alt="Pitloop Architecture" width="100%" />
</p>

> **Built on Python 3.11+ standard library and SQLite WAL.** Zero external Python runtime dependencies. Supported on **macOS and Linux** (Windows via WSL2).

---

## What It Enforces in Code

Running parallel coding agents breaks in predictable ways. Pitloop enforces the guardrails in deterministic Python, not wishful prompts:

| Failure Mode | How Pitloop Stops It |
|---|---|
| **Self-grading & deleted tests** | Stage 1 blocks deleted or newly skipped tests and signs diffs with `git patch-id --stable`. Stage 2 invokes an **opposite-vendor critic** reading `REVIEW.md` strictly from `base_commit` with diff-coverage verification. |
| **Silent token burn** | `pitloop route` scores task complexity to pick the right tier; `pitloop delegate-run` and `bulk-read` offload read-only work to cheap models and compact verbose output to disk. |
| **Runaway overnight loops** | `pitloop loop` supervises DAG waves at zero LLM token cost behind **7 SQLite-persisted circuit breakers** (required `--spend` cap, 6h active wall clock excluding sleep, 2-round fix cap, 3 failures, no-progress, same-error, frozen hook hash). Merges **only onto `wave/*`, never `main`**. |
| **Stale workspace debris** | `pitloop doctor --check-workspace` audits stale `.git/index.lock` files, orphaned worktrees, and drifted hooks; `pitloop doctor --fix` repairs them. A `worktree.toml` provisioner links `.env`, bootstraps caches, and assigns a deterministic `PORT_OFFSET` per worktree. |
| **Quota exhaustion mid-loop** | `pitloop loop start --failover codex,gemini --watchdog-sec 90` checkpoints and fails over to an opposite-vendor executor on rate-limit exits, and a watchdog catches stalled workers. |
| **Config drift & context bloat** | Hot-swappable `models.toml`, `<15ms` deterministic `skill-match`, `<=3` JIT lessons mined from repeated blockers (`pitloop learn`), workspace profiles (`-P <name>`), `pitloop insights` telemetry reports, reversible `pitloop profile` (fenced blocks + SHA-256 `eject`), and subagent-aware context rollover (`pitloop rollover`). |

---

## Quickstart

### 1. Install

```bash
uv tool install git+https://github.com/Endlesscrazz/pitloop.git
pitloop --help
```

Or run directly from a local clone:

```bash
git clone https://github.com/Endlesscrazz/pitloop.git
cd pitloop
PYTHONPATH=src python3 -m pitloop --help
```

### 2. Cut, Verify & Review a Task

```bash
# Cut an isolated worktree with strict path scope and acceptance command
pitloop cut add-pkce --repo . --project my-app --goal "Add PKCE verifier" --tier 2 \
  --allow src/auth/ --allow tests/test_auth.py --acceptance "python3 -m unittest"

# Stage 1: deterministic verify (clean tree, diff secret scan, deleted-test guard, tests)
pitloop verify add-pkce --project my-app

# Stage 2: opposite-vendor critic reading REVIEW.md from base_commit (hard 2-round cap)
pitloop review add-pkce --project my-app --enforce-opposite-vendor --require-coverage

# Merge onto a wave branch and remove the worktree cleanly
pitloop clean add-pkce --project my-app --into wave/v1-auth
```

### 3. Run a Bounded Unattended Wave (Dry-Run First)

```bash
# Validate spend cap, active wall clock, and wave DAG without launching workers
pitloop loop start --goal goal.toml --spend 15 --hours 6 --dry-run

# Morning review in 90 seconds (3 buckets: needs you, merged to wave/*, spend)
pitloop catchup
```

---

## How It Works

```text
  $ pitloop route --project my-app --tier 2 --packet task.md --repo . --with-skills
  executor: codex (standard)  |  critic: claude (opposite-vendor)  |  skills: 2 matched (4.2ms)

  $ pitloop verify add-pkce --project my-app
  [PASS] clean worktree · diff-only secrets (0) · path scope · test-integrity guard · acceptance (42/42)
  receipt: patch-id 9f3c1e8a... (survives clean rebases)

  $ pitloop catchup
  NEEDS YOU (0)  ·  READY ON wave/v1-auth (3)  ·  SPEND $4.12 / $15.00 cap  ·  SAVED 61% via shunt
```

| Layer | Responsibility | Cost |
|---|---|---|
| **Private Profile** (`profile.toml`, `models.toml`, `contexts/`) | Hot-swap model tiers, keep personal/work trees isolated, adopt safely with fenced blocks and SHA-256 `eject`. | 0 tokens |
| **Control Plane** (`src/ocx/`, `src/pitloop/`) | SQLite WAL task state machine, atomic `state.json`, worktree/container lifecycle, routing, verification, wave breakers, JIT lessons, rollover. | 0 tokens |
| **Harnesses** (Claude Code, Codex, `agy`, Gemini) | Execute tasks inside isolated worktrees and run read-only opposite-family diff reviews. | Pay only for work |
| **UI Surfaces** (`pitloop catchup`, `mod/ocx-mod`) | 90-second morning brief + optional zero-token Claude Code `AbovePrompt` status strip. | 0 tokens |

---

## Command Reference

<details>
<summary><strong>Click to expand core CLI commands</strong></summary>

```bash
# Models & routing
pitloop models                                          # inspect resolved tier map
pitloop models --init                                   # create ~/.config/ocx/models.toml
pitloop route --project app --tier 2 --packet p.md --repo . --with-skills

# Cheap read-only delegation & noisy command compaction
pitloop delegate-run --class bulk-read --cwd . --prompt "Summarize architecture in 5 bullets"
pitloop exec -- pytest -q

# Goals & portable profiles
pitloop goal create v1-auth --title "Ship OAuth flow" --project app --planned 3
pitloop profile init --from /path/to/my-profile         # dry-run by default
pitloop profile status
pitloop profile eject                                   # byte-exact SHA-256 restore

# Self-learning & subagent-aware rollover
pitloop learn --mine                                    # surface blockers seen >= 2 tasks
pitloop learn --match --repo app --paths src/auth.py    # <=3 JIT lessons (<15ms)
pitloop rollover status --session-id <id>

# Optional zero-token Claude Code UI strip
claude --plugin-dir ./mod/ocx-mod
```

</details>

<details>
<summary><strong>Running the hermetic test suite (1,606 Python + 330 Mod tests)</strong></summary>

All tests run against isolated temp directories without touching your live SQLite ledger or home config:

```bash
# Python suite (1,606 tests, stdlib unittest)
TMPD=$(mktemp -d)
PYTHONPATH=src XDG_DATA_HOME="$TMPD/xdg" XDG_CONFIG_HOME="$TMPD/cfg" \
  OCX_DB_PATH="$TMPD/ocx.db" OCX_STATE_PATH="$TMPD/state.json" \
  OCX_DIAGNOSTICS_PATH="$TMPD/diag.jsonl" OCX_MODELS_PATH="$TMPD/models.toml" \
  python3 -m unittest discover -s tests -p 'test_*.py'
rm -rf "$TMPD"

# Claude Code mod formatter suite (330 tests, Node 22.18+ / 24+)
node --test mod/ocx-mod/hooks/format.test.mjs
```

</details>

---

## Documentation

| Doc | What's Inside |
|---|---|
| [`SPEC.md`](SPEC.md) | Canonical `v1.0.0` technical specification, CLI surface, and invariants |
| [`PLAN.md`](PLAN.md) | Shipped `v1.0.0` summary and `v1.0.1` → `v1.3` roadmap |
| [`REVIEW.md`](REVIEW.md) | Base-commit code review contract loaded via `git show <base>:REVIEW.md` |
| [`docs/architecture-overview.html`](docs/architecture-overview.html) | Interactive standalone visual system blueprint |
| [`docs/CONTRACTS.md`](docs/CONTRACTS.md) | Frozen SQLite & `state.json` v1 contracts |
| [`docs/moonshot/`](docs/moonshot/) | Deep design specs (`01` vision through `05` unattended loop) |

## License

[MIT](LICENSE)
