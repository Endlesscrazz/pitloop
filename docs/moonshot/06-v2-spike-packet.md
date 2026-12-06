# Rapid Eval Spike Packet — Invisible Middleware (`#1 Monkey`)

**Parent Brief:** `docs/moonshot/06-v2-moonshot-brief.md`  
**Target Repo:** `pitloop` (public MIT repo)  
**Branch / Worktree:** Disposable throwaway branch `spike/invisible-middleware` (never merge until Graduate Criteria pass)  
**Time & Spend Cap:** `<= 1 day` engineering time · `$0` extra LLM spend (100% deterministic Python middleware)

---

## 1. Goal (Strictly Scoped to `#1 Monkey`)

Prove or falsify whether folding Pitloop's already-built zero-token engines (`route`, `skill-match`, `learn`, `task_routing`) automatically into the existing 5-verb pipeline (`cut -> run -> verify -> review -> clean`) improves real tasks with `< 50ms` overhead and **zero** disruption to existing callers.

---

## 2. Pre-Spike Gate (Run First — 5 Minutes, Read-Only)

Before writing any code, copy the live ledger to `/tmp/ocx-probe.db` and run:
```bash
pitloop --db /tmp/ocx-probe.db learn --mine --json
```
- **Inspect output with the operator.**
- If `< 2` genuinely useful blocker patterns emerge from the 138 real `critic_reviews`, adjust the blocker-clustering key OR kill JIT lessons immediately before building middleware for it.

---

## 3. Spike Scope (ONLY These 4 Surgical Changes)

1. **`PITLOOP_AUTO_MW=1` Opt-In Middleware (Zero Impact When Unset):**
   - Inside `cut`: when `PITLOOP_AUTO_MW=1`, run deterministic `route` (only when `--executor` not explicitly passed), `skill-match` (`<=2` pointers), and `learn --match` (`<=3` approved lessons) under a hard `<50ms` budget; append a compact `## Pitloop Context` block (`<=15` lines) to `<task>.prompt.md` and log wall-clock latency in `diagnostics`.
   - Inside `review`: after saving a `CriticReport` with blockers, auto-record candidate blocker clusters in `lessons` (status `proposed`, never auto-approved without human review).
   - Inside `clean`: auto-record final outcome (executor, tier, review rounds, pass/fail) into `task_routing` so empirical routing actually has live data.
2. **8-Verb Clean `--help` (100% Backward-Compatible):**
   - Fix `prog="pitloop"` and description (`"Pitloop — zero-dependency multi-harness coding agent control plane"`).
   - Group top-level `--help` output into **8 primary commands** (`init`, `cut`, `run`, `verify`, `review`, `clean`, `status`, `loop`) while keeping all 47 existing commands callable identically at top-level (zero breaking changes for any script or `ocx2` alias!).
3. **Single `pitloop init` Command:**
   - One safe, dry-run-friendly command combining `models --init` + `config --init` + environment readiness check (`git`, `python3`, installed harnesses) so a fresh user succeeds in 30 seconds.
4. **Benchmarked Timing & Hermetic Tests:**
   - Assert `<50ms` p95 overhead on `cut` with `PITLOOP_AUTO_MW=1`.
   - Assert `PITLOOP_AUTO_MW` unset produces byte-compatible behavior with `v1.0.0`.
   - Assert every legacy subcommand remains callable and passes all `822+` Python tests.

---

## 4. Explicit Out-of-Scope (Pedestal Ban List)

- Do **NOT** touch `~/.local/bin/`, `~/.claude/hooks/`, `~/.agents/AGENTS.md`, or live `ocx.db`.
- Do **NOT** add `worktree.toml`, `doctor --fix`, quota failover, Windows support, or TOML harness plugins.
- Do **NOT** rename `src/ocx/` directories or refactor `cli.py` into subpackages during the spike.

---

## 5. Acceptance & Verification Commands

```bash
# 1. Hermetic full Python suite (must pass 100%, 0 regressions)
TMPD=$(mktemp -d)
PYTHONPATH=src XDG_DATA_HOME="$TMPD/xdg" XDG_CONFIG_HOME="$TMPD/cfg" \
  OCX_DB_PATH="$TMPD/ocx.db" OCX_STATE_PATH="$TMPD/state.json" \
  OCX_DIAGNOSTICS_PATH="$TMPD/diag.jsonl" OCX_MODELS_PATH="$TMPD/models.toml" \
  python3 -m unittest discover -s tests -p 'test_*.py'
rm -rf "$TMPD"

# 2. Live latency check (<50ms middleware delta on pitloop cut)
# 3. Verify `pitloop --help` shows clean 8-verb surface AND legacy subcommands still work
```

---

## 6. Kill / Graduate Decision Gate (After 10 Canary Tasks)

- **Kill / Prune:** `< 2` useful mined lessons, `>= 40%` noise rating, `> 100ms` cut overhead, `> 70%` routing overrides, or `>= 1` workflow regression → delete throwaway branch and prune unused subsystems instead.
- **Graduate:** `>= 3` approved lessons, `< 50ms` overhead, `0` regressions, `>= 70%` helpfulness rating → merge into `pitloop` `main`, make invisible middleware default-on, and split `cli.py`.
