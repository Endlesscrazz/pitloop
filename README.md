# Pitloop

[![CI](https://github.com/Endlesscrazz/pitloop/actions/workflows/ci.yml/badge.svg)](https://github.com/Endlesscrazz/pitloop/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**One local control plane for multi-harness coding agents.**

Pitloop coordinates Claude Code, Codex CLI, Antigravity (`agy`), and Gemini CLI across isolated git worktrees and containers. It enforces deterministic verification, tamper-proof opposite-family code review, portable user profiles, anti-bloat learning, and bounded unattended wave loops — built on **Python 3.11+ standard library and SQLite WAL with zero external runtime dependencies**.

---

## Why Pitloop

Running coding agents in parallel usually fails in four predictable ways:

1. **Silent token burn:** Expensive frontier models get used for routine reads, or failed loops retry forever overnight.
2. **Self-grading & test deletion:** The same model family grades its own work or deletes/skips failing tests to make CI green.
3. **Config drift & context bloat:** Rules and skills get duplicated across harnesses until Turn-1 context swells past 50k+ tokens.
4. **Unsafe automation:** Overnight scripts merge broken code to `main`, stall on permission prompts, or clobber running subagents during context rollover.

Pitloop solves each of these in code, not just prompts.

---

## Architecture

- **Private Portable Profile (your repo):** Holds `profile.toml`, hot-swappable `models.toml`, personal/work context isolation (`contexts/*.toml`), and universal skills (`~/.agents/skills`). Adopted with fenced managed blocks, SHA-256 backups, and byte-exact `pitloop profile eject`.
- **Open-Source Control Plane (`pitloop`, stdlib + SQLite WAL):**
  - **Empirical routing & complexity scoring:** `pitloop route --with-skills` picks executor, model tier, effort, opposite-family critic, and `<15ms` zero-LLM skill pointers.
  - **Cheap read-only delegation:** `pitloop delegate-run` dispatches bulk reads, research, and lens reviews to the cheapest allowed model in read-only mode, compacts verbose output to disk, and logs savings.
  - **Two-stage merge gate (`verify` -> `review`):** Stage 1 runs deterministic checks (clean worktree, diff-only secret scan, allowed-path scope, **deleted/skipped-test integrity guard**, fast/full acceptance tests, and `git patch-id --stable` receipts). Stage 2 runs an **opposite-vendor critic** loading `REVIEW.md` strictly from `base_commit` with diff coverage verification.
  - **Bounded unattended wave loop (`pitloop loop`):** A zero-token Python DAG supervisor with 7 SQLite-persisted circuit breakers (required spend cap, 6-hour active wall-clock limit excluding sleep, 2-round hard fix cap, 3 consecutive failures, no-progress, same-error, and frozen hook-set hash). Merges **only onto `wave/*` — never `main`**.
  - **Anti-bloat self-learning (`pitloop learn`):** Mines repeated review blockers (`>= 2` distinct tasks), proposes fixes along a strongest-first ladder (`code_invariant` -> `check` -> `review` -> `repo_rule` -> `global_rule`), and injects at most 3 path/domain-matched JIT lessons per task.
  - **Subagent-aware rollover (`pitloop rollover`):** Defers context `/clear` while planner subagents are working (up to configurable leeway / hard cap) and drains immediately once the last subagent completes.
- **Surfaces:** 90-second 3-bucket morning brief (`pitloop catchup`), `pitloop status`, goal rollups (`pitloop goal`), and an optional zero-token Claude Code UI strip (`mod/ocx-mod`).

Open `docs/architecture-overview.html` in any browser for the full visual system blueprint.

---

## Quickstart

**Supported platforms:** macOS and Linux (Windows via WSL2).

### Install with `uv` (recommended)

```bash
uv tool install .
pitloop --help
```

Or run directly from source with Python 3.11+:

```bash
PYTHONPATH=src python3 -m pitloop --help
```

### Core Daily Commands

```bash
# Inspect hot-swappable model tiers (or initialize ~/.config/ocx/models.toml)
pitloop models
pitloop models --init

# Route a task with deterministic complexity scoring + <15ms skill pointers
pitloop route --project my-app --tier 2 --packet task.md --repo . --with-skills

# Run a cheap read-only subagent delegation with disk compaction
pitloop delegate-run --class bulk-read --cwd . --prompt "Summarize architecture in 5 bullets"

# Track a multi-task goal across isolated worktrees
pitloop goal create v1-auth --title "Ship OAuth flow" --project my-app --planned 3
pitloop cut add-pkce --repo . --project my-app --goal "Add PKCE verifier" --goal-id v1-auth --tier 2 \
  --allow src/auth/ --allow tests/test_auth.py --acceptance "python3 -m unittest"
pitloop verify add-pkce --project my-app
pitloop review add-pkce --project my-app --enforce-opposite-vendor --require-coverage
pitloop clean add-pkce --project my-app --into wave/v1-auth

# Validate a bounded unattended wave envelope (dry-run)
pitloop loop start --goal goal.toml --spend 15 --hours 6 --dry-run

# Mine repeated review blockers and retrieve <=3 JIT lessons
pitloop learn --mine
pitloop learn --match --repo my-app --paths src/auth/login.py

# Inspect portable profile (dry-run by default; reversible via eject)
pitloop profile init --from /path/to/my-pitloop-profile
pitloop profile status
pitloop profile eject

# Optional zero-token Claude Code UI strip
claude --plugin-dir ./mod/ocx-mod
```

---

## Running Tests (Hermetic)

All tests run cleanly against temporary directories without touching your live SQLite ledger or home config:

```bash
# Python suite (822 tests, stdlib unittest)
TMPD=$(mktemp -d)
PYTHONPATH=src XDG_DATA_HOME="$TMPD/xdg" XDG_CONFIG_HOME="$TMPD/cfg" \
  OCX_DB_PATH="$TMPD/ocx.db" OCX_STATE_PATH="$TMPD/state.json" \
  OCX_DIAGNOSTICS_PATH="$TMPD/diag.jsonl" OCX_MODELS_PATH="$TMPD/models.toml" \
  python3 -m unittest discover -s tests -p 'test_*.py'
rm -rf "$TMPD"

# Claude Code mod formatter suite (330 tests, Node 22.18+ / 24+)
node --test mod/ocx-mod/hooks/format.test.mjs
```

---

## Documentation

- `SPEC.md` — Canonical v1.0.0 technical specification, architecture layers, CLI surface, and contracts
- `PLAN.md` — Shipped v1.0.0 summary and v1.0.1 → v1.3 roadmap
- `docs/architecture-overview.html` — Self-contained visual system blueprint & self-improving loop
- `REVIEW.md` — Base-commit code review contract (loaded via `git show <base>:REVIEW.md`)
- `docs/ARCHITECTURE.md` & `docs/CONTRACTS.md` — Layer boundaries and frozen ledger/state contracts
- `docs/moonshot/01-product-vision-and-usp.md` through `05-unattended-loop.md` — Full design specs
- `docs/benchmarks/s0-baseline.json` — Anonymized S0 pre-Pitloop baseline metrics

## License

MIT — see [LICENSE](LICENSE).
