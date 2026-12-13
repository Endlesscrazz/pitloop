<div align="center">

# Pitloop

**Your engineering workflow. Any coding agent.**

Pitloop coordinates coding tasks in Git worktrees. It checks candidate commits, records each reviewer’s model provider and blocks stale approvals.
Support varies by [harness and operation](docs/CAPABILITIES.md).
Our **target** is ten verified changes for one task's attention.

[![CI](https://github.com/Endlesscrazz/pitloop/actions/workflows/ci.yml/badge.svg)](https://github.com/Endlesscrazz/pitloop/actions/workflows/ci.yml)
[![Release](https://img.shields.io/badge/stable-v1.4.0-blue)](https://github.com/Endlesscrazz/pitloop/releases/tag/v1.4.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab.svg)](pyproject.toml)
[![Zero Dependencies](https://img.shields.io/badge/runtime%20deps-0%20(stdlib%20%2B%20SQLite)-2ea043.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

[Measured Impact](#measured-production-impact-s0--v140) · [Compatibility](#works-without-ghostty-or-herdr) · [Quickstart](#quickstart) · [How It Works](#how-it-works) · [Commands](#command-reference) · [Roadmap](PLAN.md)

</div>

## Quickstart

Try the [offline demo](examples/cross-harness-demo/) from a preview checkout with Git and Python 3.11+.
To get the checkout, run `git clone https://github.com/Endlesscrazz/pitloop.git` and `cd pitloop`.
From the repository root, run this command offline.

```bash
PYTHONPATH=src python3 -B examples/cross-harness-demo/demo.py
```

A Gemini stub writes 3. A Claude stub uses the failure report to write 2.
A Codex stub approves the commit. The demo advances the branch and Pitloop refuses that approval.
After fresh checks, expect `PASS wave/demo=2 main=1` and `PASS clean: zero worker worktrees`.
The demo uses temporary files, no keys and no live agents. The demo and `--version` are preview features.
MCP delegation blocks its stream. Unattended loops omit automatic lessons.

---

<p align="center">
  <img src="docs/assets/pitloop-architecture.svg" alt="Pitloop Architecture" width="100%" />
</p>

> **Built on Python 3.11+ standard library and SQLite WAL.** Zero external Python runtime dependencies. Supported on **macOS and Linux** (Windows via WSL2). **Works in any terminal** — Ghostty and Herdr are completely optional.

---

## Measured Production Impact (`S0 → v1.4.0`)

Pitloop measures itself from its own read-only SQLite ledger (`pitloop insights --json`, `pitloop calibrate --routing --json`). All repository and workspace identifiers are anonymized; full raw records and reproduction commands live in [`docs/benchmarks/METHODOLOGY.md`](docs/benchmarks/METHODOLOGY.md).

<p align="center">
  <img src="docs/assets/pitloop-benchmarks.svg" alt="Pitloop Measured Production Impact S0 to v1.4.0" width="100%" />
</p>

| Metric | S0 Baseline | Live `v1.4.0` | Measured Change |
|---|---:|---:|---|
| **Heavy review loops (`R3+` share)** | `33.3%` (`n=63`) | `13.8%` post-S0 (`n=58`) · `18.9%` native (`n=53`) | **`-19.5 pp`** / **`-14.5 pp`** fewer multi-round loops |
| **Turn-1 startup prompt context** | `56,472` tok median | `39,576` tok median (`n=161` sessions) | **`-29.9%`** (`-16,896` tokens leaner) |
| **Human touches / task (North Star)** | `2.60` (mixed legacy) | `1.23` (Pitloop-native lifecycle) | **`-52.7%`** touches · **`-93%`** wait · **`5.4x`** faster |
| **7-day token volume & cache hit** | — | `9.67B` tokens · `96.51%` cache-hit | `$8,085` API-equiv value (`$0` marginal on subscriptions) |
| **Opposite-vendor critic accuracy** | — | `316` reviews · `83` real product bugs fixed | **`0` missed real defects** (`13.8x` lower Codex API-equiv cost) |
| **Deterministic gates & Shunt Guard** | `0` shunt events | `320` Stage-1 runs · `10` shunted reads | `57` pre-review blocks · `18,358` raw lines kept out of context |

---

## Works Without Ghostty or Herdr

Pitloop is **terminal-agnostic**. Every core workflow (`init`, `cut`, `run`, `verify`, `review`, `clean`, `loop`, `learn`, `calibrate`, `lock`, `doctor`, `insights`, `hook`, `mcp`) runs on any macOS or Linux terminal (iTerm2, Terminal.app, VS Code, Kitty, Alacritty, `tmux`, SSH, or CI) with zero terminal-specific dependencies:

| Execution Mode | Requirements | Best For |
|---|---|---|
| **`--backend subprocess`** (default for `loop start --execute`) | Python 3.11+ + a configured worker | Headless unattended waves, CI, SSH, any terminal |
| **`--backend inplace`** | Python 3.11+ + a configured worker | Interactive work in your current terminal or `tmux` pane |
| **`--backend container`** | Docker / OrbStack | Sandboxed builds & isolated dependencies |
| **TOML Harness Manifests** (`harnesses/*.toml`) | Enabled manifest (Aider, OpenCode, Goose, Ollama) | Adding custom/local models with zero Python code |
| **Optional: `--pool` / `jump` / `tell`** | Ghostty + Herdr | Visual multi-pane parallel executor fleets |

Starter presets ship for `tmux`, `headless`, and `herdr` runtimes via `pitloop profile init <dir> --preset solo|team|fleet --runtime headless|tmux|herdr`.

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

## Stable install and manual tutorial

### 1. Install v1.4.0

```bash
uv tool install git+https://github.com/Endlesscrazz/pitloop.git@v1.4.0
pitloop --help
```

### 2. Bootstrap a Profile, Then Cut, Commit, Verify & Review

Create a starter profile from an absent directory. Add `--dry-run` to preview without writing files.

```bash
pitloop profile init ./my-profile --preset solo --home "$HOME" --apply
```

`profile.toml` controls profile adoption. The generated `topology.toml`, `worktree.toml`, and rollover hook JSON are
`template_only`: they are not compiled into runtime configuration. Runtime installation reports models, rules, and skills
separately when the source profile includes them. Existing `profile.toml` is preserved unless you pass `--force`.

This manual example needs a Git identity and a configured critic. Its target test fails until you set `VALUE` to 2.

```bash
mkdir pitloop-demo
cd pitloop-demo
git init -b main
mkdir tests
printf '.claude/\n__pycache__/\n' > .gitignore
printf 'VALUE = 1\n' > app.py
printf 'Check correctness and test coverage.\n' > REVIEW.md
cat > tests/test_app.py <<'PYTEST'
import unittest
from app import VALUE

class ValueTests(unittest.TestCase):
    def test_target(self):
        self.assertEqual(VALUE, 2)
PYTEST
git add .gitignore app.py tests/test_app.py REVIEW.md
git commit -m "Add demo app and test"
REPO_ROOT="$PWD"

pitloop cut add-value --repo . --project demo --goal "Set the demo value to 2" --tier 2 \
  --allow app.py \
  --worktree "$REPO_ROOT/.claude/worktrees/add-value" \
  --acceptance "python3 -B -m unittest discover -s tests"

# Enter the worktree printed by cut (the explicit path above).
cd "$REPO_ROOT/.claude/worktrees/add-value"
printf 'VALUE = 2\n' > app.py
python3 -B -m unittest discover -s tests
git diff
git add app.py
git commit -m "Set demo value to 2"

pitloop verify add-value --project demo
pitloop review add-value --project demo

# After review passes, merge from the main checkout before cleanup.
cd "$REPO_ROOT"
git checkout main
git merge --no-ff ocx/add-value -m "Merge add-value"
pitloop clean add-value --project demo --into main
```

`verify` checks committed `base..HEAD` changes and requires a clean worktree. Commit your edits before verification.
Tier 1 skips the AI critic after deterministic verification. Tier 2 allows two review rounds; Tier 3 allows three.
A lower configured cap still applies. Tier 2/3 review needs a working critic harness; fix blockers and commit before retrying.
`clean --into main` verifies merge ancestry. It does not perform the merge.

### 3. Optional unattended waves (preview)

Prepare your own [wave goal and budget](docs/moonshot/05-unattended-loop.md) before using `loop start`.
Run with `--dry-run` first. Execution requires configured workers and uses subprocesses.

`--spend` is an inter-operation stop threshold, not a hard billing ceiling. Pitloop checks reported or estimated
usage before each next task, retry, critic call, or merge. It cannot cap one provider turn that is already running,
so use provider billing limits for a hard ceiling. A cost is never counted as $0.00 when it is unknown. With a
positive USD `--spend` cap, a worker or critic with an unknown cost stops the run (`stopped_unknown_cost`); a
quota-only run (`--spend 0` with `--max-session-pct`/`--max-weekly-pct`) records `cost_status=unknown` and continues;
`pitloop loop status` shows the stored `cost_status` next to the spend. Only `status=completed` (every task verified and merged)
exits 0. `completed_all_parked` and `completed_with_parked` exit 1.

```bash
# Morning review in 90 seconds (3 buckets: needs you, merged to wave/*, spend)
pitloop catchup
```

---

## How `pitloop learn` Works (End-to-End Lifecycle)

Review blockers repeated across at least two tasks become lesson proposals. Reviews mine them automatically;
`pitloop learn --mine` also runs mining manually.

```bash
pitloop learn --mine
pitloop learn --list --status proposed
# Replace 7 with a proposed lesson ID after checking its scope and wording.
pitloop learn --approve 7
pitloop learn --match --repo demo --paths app.py
pitloop learn --prune --days 60
```

Approval updates the local database. Future matching `cut` commands inject the approved lesson into the worker prompt.
Matching uses the project, paths, and domain. A verbatim `--prompt-file` reports matches but delivers no lessons;
it records no exposure and earns no catch credit. Successfully delivered lessons earn catch credit once a clean review passes,
provided their blocker category did not recur during the task's reviews.

`--prune` previews stale or zero-catch retirement candidates. Use `--prune --days 60 --apply` to retire eligible lessons.
Some prose rules require review rather than automatic retirement. Retired lessons stop matching future tasks.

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
pitloop init --from https://github.com/you/pitloop-profile.git      # dry-run new-machine bootstrap (--apply to write)
pitloop goal create v1-auth --title "Ship OAuth flow" --project app --planned 3
pitloop profile presets                                 # list solo/team/fleet topology presets
pitloop profile init ./my-profile --preset solo --runtime headless --apply
pitloop profile status
pitloop profile eject                                   # byte-exact SHA-256 restore

# Self-learning, calibration, locking & harnesses
pitloop harnesses --include-bundled                     # list built-in + TOML-manifest harnesses
pitloop learn --mine                                    # surface blockers seen >= 2 tasks (auto-mined by default in v1.4)
pitloop learn --match --repo app --paths src/auth.py    # <=3 JIT lessons (<15ms; auto-injected on cut in v1.4)
pitloop learn --prune --days 60                         # dry-run retirement of stale lessons (--apply to retire)
pitloop calibrate --routing                             # empirical per-repo harness ranking (--apply to update config)
pitloop lock --slot test-db --load-threshold 6.0 --load-workers 4 -- pytest -n 8
pitloop rollover status --session-id <id>

# Optional zero-token Claude Code UI strip (Master-planner scope by default; /ocx show in project planners)
claude --plugin-dir ./mod/ocx-mod
```

</details>

<details>
<summary><strong>Running the hermetic test suite (2,264 Python + 359 Mod tests)</strong></summary>

All tests run against isolated temp directories without touching your live SQLite ledger or home config:

```bash
# Python suite (2,264 tests across 80 modules, stdlib unittest)
TMPD=$(mktemp -d)
PYTHONPATH=src XDG_DATA_HOME="$TMPD/xdg" XDG_CONFIG_HOME="$TMPD/cfg" \
  OCX_DB_PATH="$TMPD/ocx.db" OCX_STATE_PATH="$TMPD/state.json" \
  OCX_DIAGNOSTICS_PATH="$TMPD/diag.jsonl" OCX_MODELS_PATH="$TMPD/models.toml" \
  python3 -B -m unittest discover -s tests -p 'test_*.py'
rm -rf "$TMPD"

# Claude Code mod formatter suite (359 tests, Node 22.18+ / 24+)
node --test mod/ocx-mod/hooks/format.test.mjs
```

</details>

---

## Documentation

| Doc | What's Inside |
|---|---|
| [`SPEC.md`](SPEC.md) | Canonical technical specification, CLI surface, and invariants |
| [`PLAN.md`](PLAN.md) | Shipped `v1.0.0` → `v1.4.0` changelog and remaining distribution milestones |
| [`docs/benchmarks/METHODOLOGY.md`](docs/benchmarks/METHODOLOGY.md) | Reproducible `S0 → v1.4.0` anonymized benchmark records & CLI queries |
| [`REVIEW.md`](REVIEW.md) | Base-commit code review contract loaded via `git show <base>:REVIEW.md` |
| [`docs/architecture-overview.html`](docs/architecture-overview.html) | Interactive standalone visual system blueprint |
| [`docs/CONTRACTS.md`](docs/CONTRACTS.md) | Frozen SQLite & `state.json` v1 contracts |
| [`docs/moonshot/`](docs/moonshot/) | Deep design specs (`01` vision through `06` invisible control plane) |

## License

[MIT](LICENSE)
