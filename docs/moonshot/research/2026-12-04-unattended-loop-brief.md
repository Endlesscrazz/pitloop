# Design brief · unattended loop · 2026-12-04

A research and architecture brief from a planner session, kept as the starting point for doc 05. Its industry claims were not all verified; the two that doc 05 relies on were checked (see the source study). The closing questions were answered and are recorded as rulings in doc 05, section 2.

---

## 1. Industry Research: Overnight Autonomous Coding Loops

### What Works Across Power Users & Frontier Teams
- **Fresh context per atomic task ("Ralph Wiggum" pattern):** Outer orchestrator spawns a clean headless worker per bounded task using the filesystem, git state, and structured task specs as memory. Single-context overnight chats degrade after compaction ("context rot"), hallucinate, and weaken tests to pass.
- **Evening brief -> Morning triage:** Human spends 10–15 minutes locking an outcome + acceptance criteria + caps, then sleeps. Morning review is one concise, risk-bucketed executive brief — not digging through 12 raw branches.
- **Deterministic circuit breakers (never prompt-only):** Hard ceilings on iterations per task, wall-clock duration, token/USD spend, container/worktree isolation, and branch protection (autonomous loops commit/merge onto a staging/wave branch, **never** directly to `main` or production).
- **Signal-driven queues only:** Feed explicit DAG tasks, failing CI traces, or prioritized bugs — never open-ended "go refactor" loops that burn tokens on low-value churn.

### Failure Modes Pitloop Must Prevent by Design
1. **Infinite retry / token burn:** Flaky test or unsolvable review blocker triggers endless fix loops overnight.
2. **Self-grading / test theater:** Same model writes code and tests, or silently weakens/deletes assertions to get green CI.
3. **Interactive permission stalls:** One unattended tool prompt or untrusted worktree dialog freezes an entire overnight run.
4. **Cascading merge conflicts:** Parallel tasks collide without DAG ordering or rollback-backed merge queuing.
5. **Morning review overload:** Waking up to giant unscreened diffs with no summary of decisions made.

---

## 2. Industry Research: `REVIEW.md` on `main` & Anti-Bloat Test Suites

Benchmarked against **Anthropic** (Claude Code Review + `REVIEW.md`), **Google** (Critique + Tricorder + TAP/Blaze Test Sizes + *Change-Detector Tests Considered Harmful*), **Meta** (Predictive Test Selection + ACH mutation-guided LLM tests), and **Stripe / Codex** instruction budgets:

1. **Separate Execution (`AGENTS.md` / `CLAUDE.md`) from Judging (`REVIEW.md` on `main`):**
   - **`REVIEW.md`** lives on the default **`main` branch** (with optional subdirectory `REVIEW.md` overrides for sensitive modules like auth/billing).
   - Feature branches **cannot** tamper with or weaken `REVIEW.md` on their own PR; the critic harness always loads `git show <base_ref>:REVIEW.md`.
   - Defines blocking hard lines vs non-blocking notes, path exclusions (skip lockfiles, generated fixtures, huge XML/evidence artifacts that blow reviewer diff limits), and test-hygiene rules.
2. **Curbing AI-Generated Test Bloat (3x–4x test-to-code accretion):**
   - Coding agents naturally generate append-only, per-ticket test files and brittle "change-detector" tests (hardcoded global row counts, private-helper assertions, source-text greps, heavy internal mock assertions) while deleting tests ~8x less often than production code.
   - **Industry countermeasures:**
     - **Objective Test Sizes** (Google): `small` (<100ms, pure in-memory, zero DB/sleep/network), `medium` (local DB/HTTP/subprocess), `large` (E2E/browser/live evals) — enforced mechanically, not by honor system.
     - **Domain-first test ownership:** Fold temporary per-task tests into owning domain test suites rather than leaving hundreds of historical ticket files behind.
     - **Selective dev runs + parallelized merge gates:** Test Impact Analysis / changed-module runs during inner loops; parallelized full-suite split runners at merge (splitting mega-files by test, not only by file, and avoiding collection-time random IDs like `uuid4()` that break `pytest-xdist`).
     - **Fault-detection over test count (Meta ACH):** Use differential mutation checks or property/invariant tests to prove high signal while keeping suites lean, and separate deterministic software tests from trace-driven stochastic LLM evals.

---

## 3. Real Human Bottlenecks Pitloop Should Eliminate Natively

Direct workflow friction observed in high-velocity multi-agent engineering:
1. **Review round-cap micro-approvals:** Humans getting pinged just to decide whether a small 20-line review fix needs another external critic round.
2. **Per-task / per-night launch approvals:** Humans re-approving individual task cuts or overnight launches that are already inside an approved Goal/Plan.
3. **Human as message bus / status poller:** Humans manually relaying messages between planners and checking background worker state across panes.
4. **Interactive permission & worktree trust prompts:** Unattended workers freezing on trivial local commands or new worktree trust checks.
5. **"Hold by default" on reversible ambiguities:** Entire overnight waves stalling on low-risk naming/wiring choices instead of choosing the recommended default on an isolated branch with a logged 1-command undo.
6. **Slow serial merge suites & brittle count-pin cascades:** 45–60 min single-threaded test runs starving overnight throughput to 1–2 tasks instead of 6–10.

---

## 4. Proposed Native Capabilities to Fold into Pitloop Moonshot

Pitloop already has foundational pieces on `feat/phase6-autonomy` + `feat/phase7-universal-harness` (`cut`, `run --pool`, `goal`, `graph`, `autofix`, `queue`, `budget-check`, `decision`, `catchup`, `harness-sync`, `doctor`, `calibrate`, `eval`). Moonshot should unify them into a **first-class autonomous execution engine**:

1. **Goal-Scoped Autonomy Envelopes (Zero Trivial Interruptions):**
   - User approves **one** Goal envelope: target outcome, DAG of tasks, target integration branch (`wave/*`, never `main`/prod), max wall-clock hours, max USD/token ceiling, and max retry budget.
   - Inside that envelope, the engine autonomously cuts, schedules, launches, repairs, merges to `wave/*`, and cleans up workers/worktrees without asking per task.
2. **Bounded Autonomous Loop Engine (Anti-Infinite-Loop & Anti-Burn Guarantees):**
   - **Fresh worker per task** (worktree or container sandbox, zero-prompt guardrailed execution).
   - **Hard multi-axis circuit breakers:** per-task iteration cap (default 2), per-goal token/USD cap, wall-clock cap, **stuck-state / repeated-blocker detector** (trip immediately if consecutive rounds fail with the same error signature or zero diff progress), and **diff-bloat / test-deletion guard** (halt if an agent tries to delete/skip tests to pass).
   - **Non-blocking fault isolation:** A tripped or Tier-C-blocked task moves to `held`/`needs_you` while independent DAG branches keep shipping.
3. **Branch-Tamper-Proof `REVIEW.md` Critic Integration:**
   - Opposite-model Stage 2 critic automatically loads `REVIEW.md` (and touched subdirectory `REVIEW.md` files) from `base_ref` (`main`), honoring path exclusions and blocking-only hard lines.
   - Planner/engine discretion on small non-fence delta folds vs full critic re-runs (no human micro-approval for round caps).
4. **Risk-Tiered Decision Engine (Optimistic Reversible Execution):**
   - **Tier A/B (reversible, non-prod):** Auto-pick recommended default, commit on isolated branch, record structured decision + 1-command `git revert` undo, keep moving.
   - **Tier C (irreversible: `main`/prod deploy, new spend, credentials, external comms, security/compliance boundaries):** Hard stop for that branch only; route to morning triage.
5. **Fast, Anti-Bloat Verification Architecture:**
   - First-class support for tiered acceptance commands (`fast/small` during inner autofix loop, `full/parallel` at wave merge queue) + optional test-to-code ratio / change-detector warnings in `REVIEW.md`.
6. **90-Second Morning Triage (`catchup`):**
   - Three crisp buckets every morning: (1) Verified & merged onto `wave/*` (ready for 1 batch merge to `main`), (2) Autonomous Tier B decisions made (with 1-command undo), (3) Genuine Tier C escalations & tripped circuit breakers.

---
