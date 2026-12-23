<div align="center">

# Pitloop

**Your engineering workflow. Any coding agent.**

[![CI](https://github.com/Endlesscrazz/pitloop/actions/workflows/ci.yml/badge.svg)](https://github.com/Endlesscrazz/pitloop/actions/workflows/ci.yml)
[![Release](https://img.shields.io/badge/stable-v1.6.0-blue)](https://github.com/Endlesscrazz/pitloop/releases/tag/v1.6.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab.svg)](pyproject.toml)
[![Zero Dependencies](https://img.shields.io/badge/runtime%20deps-0%20(stdlib%20%2B%20SQLite)-2ea043.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

[Try it](#try-it-offline-in-60-seconds) · [Install](#install-and-the-daily-loop) · [What it enforces](#what-pitloop-enforces-in-code) · [Docs](#documentation-map)

</div>

## What Pitloop is

Pitloop runs coding tasks in separate Git worktrees. Each task has a written contract: its goal, its allowed paths and its acceptance command.
Pitloop checks every candidate commit with deterministic code. A reviewer from a different model provider must then approve that exact commit.
It works with any coding agent you can start from a command line. Support varies by [tool and operation](docs/CAPABILITIES.md).

<p align="center">
  <img src="docs/assets/pitloop-architecture.svg" alt="Pitloop architecture" width="100%" />
</p>

For an interactive offline tour (5 tabs: Overview, Architecture Inspector, Lifecycle Simulator, Capabilities Matrix, and Goal-to-Result Roadmap — zero CDN dependencies), open [`docs/architecture-overview.html`](docs/architecture-overview.html) in any browser.

## Try it offline in 60 seconds

You need Git and Python 3.11 or newer. Get the code, then run one command from the repository root.

```bash
git clone https://github.com/Endlesscrazz/pitloop.git
cd pitloop
```

Run this command. It needs no network, no keys and no live agent.

```bash
PYTHONPATH=src python3 -B examples/cross-harness-demo/demo.py
```

The demo uses temporary files and small stub programs in place of real agents.
Worker A writes the wrong value. Worker B reads the failure report and fixes it.
A critic stub approves the commit. The branch then moves on, and Pitloop refuses that old approval.
Expect `PASS wave/demo=2 main=1` and `PASS clean: zero worker worktrees` at the end.
See [the demo notes](examples/cross-harness-demo/README.md) for each step.

## Install and the daily loop

Install the stable release from its Git tag.

```bash
uv tool install git+https://github.com/Endlesscrazz/pitloop.git@v1.6.0
pitloop --version
pitloop init --dry-run  # shows what setup would write, and writes nothing
pitloop init            # writes your starter models.toml and config.json
```

Run `pitloop init` once per machine. After that, each task follows five commands.

| Step | Command | What happens |
|---|---|---|
| 1 | `pitloop cut <task> --repo . --project <name> --goal "..." --tier 2 --allow <path> --acceptance "<test-command>"` | Makes a worktree, a branch named `pitloop/<task>` and the task contract. |
| 2 | `pitloop run <task> --project <name>` | Starts your coding agent in that worktree. You can also work there by hand. |
| 3 | `pitloop verify <task> --project <name>` | Stage 1. Runs deterministic checks on the committed diff. |
| 4 | `pitloop review <task> --project <name>` | Stage 2. A reviewer from another provider reads the diff. |
| 5 | `pitloop clean <task> --project <name> --into main` | After you merge, removes the worktree and checks that the merge happened. |

Commit your edits before you run `verify`. It checks `base..HEAD` and needs a clean worktree.
Tier 1 skips the reviewer. Tier 2 allows two review rounds. Tier 3 allows three.
`clean --into main` checks ancestry. It does not do the merge for you.
Run `pitloop --help` for all commands. Run `pitloop <command> --help` for flags.

## What Pitloop enforces in code

Parallel coding agents fail in predictable ways. Pitloop blocks these in plain Python, not in prompts.

| Guard | What it does |
|---|---|
| **Scope, secrets and test integrity** | `verify` needs a clean tree and scans the diff only for secrets, matching commands rather than quoted prose. It rejects files outside the allowed paths, clears inherited `PYTHONPATH`, blocks deleted or newly skipped tests, and signs the diff with `git patch-id --stable`. |
| **Opposite-vendor critic** | `review` picks a reviewer from a different provider than the author. It reads `REVIEW.md` from the base commit and falls back to bounded rename-aware diffs on large package moves. A later change to the branch makes an old approval stale. |
| **Bounded loops** | `pitloop loop` runs a wave of tasks behind seven stored circuit breakers: a required spend cap, a 6 hour active wall clock, a two-round fix cap and more. It merges onto `wave/*` only, never `main`. Planned next: the Goal-to-Result loop in [`PLAN.md`](PLAN.md). |
| **Quota failover** | A worker that hits a rate limit gets a cooldown for its provider family. Pitloop then switches to another installed tool. See [quota failover](docs/QUOTA-FAILOVER.md). |
| **Portable profiles & telemetry** | Your tools, model tiers, guardrail rules and workflow settings live in a profile you can adopt, sync and fully undo. Token telemetry and freshness stay isolated per profile. See [profiles](docs/PROFILES.md). |
| **Rollover, shunt & inbox** | Context rollover supports an optional token ceiling (`max_context_tokens`). Shunt guards steer oversized reads to configured low-cost readers. A durable named inbox (`pitloop inbox`) coordinates asynchronous handoffs. |
| **Zero runtime dependencies** | Python 3.11+ standard library and SQLite only. It runs on macOS and Linux, and on Windows through WSL2. |

Pitloop works in any terminal. Terminal multiplexers and workspace managers are optional. Backends include `subprocess` (headless), `inplace`, `tmux` and `container`.

## Honest status and evidence boundary

- The latest stable tag is `v1.6.0`. Active `v1.7.0` development on `main` has moved the engine package into `src/pitloop/` (keeping `src/ocx/` as a temporary shim), isolated per-profile telemetry and freshness, hardened hooks and secret/shunt/rollover guards, and queued the Goal-to-Result autonomous loop next in [`PLAN.md`](PLAN.md).
- Offline tests cover the commands above, including an MCP client over stdio.
- No live model, account, billing plan or live planner trial backs these claims. [`docs/CAPABILITIES.md`](docs/CAPABILITIES.md) lists what each test proves, per tool and operation. A cell marked `unknown` means we have no evidence.
- The `--spend` cap stops a run between operations. It cannot stop one provider call that is already running. Use your provider's billing limits for a hard cap.
- Historical figures from the author's own workspaces are in the [benchmark method](docs/benchmarks/METHODOLOGY.md). They cannot show speedup or effort saved.
- Registry installs (`PyPI`, Homebrew) are not verified live yet. Use the Git tag until [`PLAN.md`](PLAN.md) says otherwise.

Run the hermetic Python suite in a clean temporary home. It never touches your live ledger. The test count changes with each commit, so run it to get the current number.

```bash
TMPD=$(mktemp -d /tmp/pitloop-test.XXXXXX)
mkdir -p "$TMPD/home" "$TMPD/tmp"
env -i PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin \
  HOME="$TMPD/home" TMPDIR="$TMPD/tmp" PYTHONPATH=src PYTHONNOUSERSITE=1 \
  python3 -B -m unittest discover -s tests -p 'test_*.py'
rm -rf "$TMPD"
```

The suite passed in clean-environment runs at the `2026-12-23` `main` snapshot (`v1.7.0` in progress).

## Documentation map

| Page | What it covers |
|---|---|
| [`docs/architecture-overview.html`](docs/architecture-overview.html) | Interactive 5-tab architecture explorer, lifecycle simulator, capabilities matrix and roadmap (offline HTML) |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | System boundaries, shipped layers and evidence limits |
| [`docs/CAPABILITIES.md`](docs/CAPABILITIES.md) | What the offline tests prove per tool and operation |
| [`docs/QUOTA-FAILOVER.md`](docs/QUOTA-FAILOVER.md) | Quota failover settings and cooldown commands |
| [`docs/PROFILES.md`](docs/PROFILES.md) | The core and profile split, and profile files |
| [`docs/MIGRATION.md`](docs/MIGRATION.md) | Upgrading from older command names |
| [`docs/plans/goal-to-result-plan.md`](docs/plans/goal-to-result-plan.md) | Finalized Goal-to-Result autonomous loop design and [`goal-to-result.toml`](docs/plans/goal-to-result.toml) envelope |
| [`SPEC.md`](SPEC.md) | Technical specification and invariants |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Contributor invariants and clean-environment test commands |
| [`docs/moonshot/README.md`](docs/moonshot/README.md) | Early design notes (historical) |
| [`PLAN.md`](PLAN.md) · [`BACKLOG.md`](BACKLOG.md) | Shipped work, next milestones and open items |

## License

[MIT](LICENSE)
