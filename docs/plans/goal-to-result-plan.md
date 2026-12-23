# Finalized Implementation Plan: Goal-to-Result Autonomous Loop

- **Date:** 2026-12-23
- **Baseline:** `main == origin/main == a36e999028f694c65ee2e337cc1cffebecbe0054` (clean-env local suite `5,029/5,029`)
- **Adversarial review:** Passed Round 1 (`REVISE`, 19 blockers `B1`–`B19`) and Round 2 (`APPROVE_WITH_AMENDMENTS`, 10 surgical amendments — all 10 applied below).
- **Executable per-phase goal files (3 mergeable phases):**
  - **Phase 1 (`2 -> 4`, foundation):** [goal-to-result-phase1.toml](goal-to-result-phase1.toml) (`wave/g2r-phase1-contract`, 2 packets)
  - **Phase 2 (`1 + 5`, async Q&A + watchdog):** [goal-to-result-phase2.toml](goal-to-result-phase2.toml) (`wave/g2r-phase2-qa-watch`, 4 packets)
  - **Phase 3 (`3`, pre-probe + 3-state gate + repair):** [goal-to-result-phase3.toml](goal-to-result-phase3.toml) (`wave/g2r-phase3-goal-gate`, 3 packets)
  - *Reference-only combined DAG:* [goal-to-result.toml](goal-to-result.toml) (reference overview only; do not run alongside the per-phase TOMLs because task IDs are shared)
- **Hard invariants:**
  1. **100% generic & open-source safe:** Zero hardcoded models, vendors, profile names, pane names, or personal identifiers.
  2. **Additive SQLite migrations only:** All new tables and nullable columns keep rollback safe; validate enum columns (`kind`, `status`, `outcome`) in Python rather than rigid SQLite `CHECK` constraints. Older binaries ignore `[[checks]]` and mark `completed` without running the final gate.
  3. **Backwards compatibility:** Existing `pitloop goal create`, `pitloop loop start`, and all `5,029` existing tests remain green.
  4. **Never auto-merge to `main`:** Each phase executes on its own `wave/g2r-phase<N>-*` branch; human approval merges each phase to `main` after full clean-env verification, opposite-vendor reviews, and CI green.
  5. **Strict path isolation & inventory sync:** Zero overlapping `allowed_paths` across potentially parallel packets; every packet adding a CLI command, flag, or module updates `docs/migrations/v16-ocx-inventory.md` and runs `tests.test_v16_m01_inventory`.
  6. **Fail-closed phase boundaries:** In Phase 1, `pitloop loop start --execute` refuses fail-closed when a goal declares `[[checks]]`, `result`, or not-yet-active Phase 2/3 enforcement fields (`owner_planner`, `question_timeout_sec`, `agents_cap_usd`, `driver_cap_usd`) rather than silently ignoring them. Phase 2 lifts the Q&A/watch field guards; Phase 3 lifts the `[[checks]]`/`result` guard.

---

## 1. Finalized 3-Phase Execution Plan & 9-Packet DAG (`2 -> 4 -> [1 || 5] -> 3`)

### Phase 1 — Foundation: Idempotent Restart, Loop Control & Unified Goal Contract (`wave/g2r-phase1-contract`)
```
g2r-c2-idempotent-restart (Change 2 + Loop Control/Lease, Tier 3, M)
  └─> g2r-c4-goal-contract (Change 4 + BL-68, Tier 2, M)
```
*Standalone value merged to `main`:* safe idempotent restarts, real `goal stop` halting live loops, wave leases, append-only author provenance, SHA-256 locked goal contracts (`goal create/update --from-file`), and enforced `allowed_executors`/`allowed_models`/`allowed_reviewers` (`BL-68`).

### Phase 2 — Async Oversight: Non-Blocking Reviewer Q&A & Zero-Token Watchdog (`wave/g2r-phase2-qa-watch`)
```
g2r-c1a-question-store-cli (Change 1A, Tier 3, M)  ──>  g2r-c1b-nonblocking-qa-loop (Change 1B, Tier 3, L)
                                                              │
g2r-c5a-goal-watch-core (Change 5A / BL-62, Tier 2, M) ───────┴──> g2r-c5b-goal-watch-cli (Change 5B, Tier 2, M)
```
*Standalone value merged to `main`:* durable planner Q&A (`loop_questions`, `loop answer`, real Tier 2 critic round accounting, durable scoped rulings) plus native `pitloop goal watch` (`BL-62`, bounded subset sync, cap-breach `goal stop`, `BL-68` worker/reviewer policy watch, exit `0`/`3`/`1`).

### Phase 3 — Verified Goal Completion: Pre-Launch Probe, 3-State Gate & Bounded Repair (`wave/g2r-phase3-goal-gate`)
```
g2r-c3a-goal-verifier (Change 3A, Tier 3, M)
  └─> g2r-c3b1-loop-goal-gate (Change 3B1, Tier 3, M)
        └─> g2r-c3b2-loop-goal-repair (Change 3B2 + BL-68, Tier 3, M)
```
*Standalone value merged to `main`:* pre-launch capability probe, provisioned ref-guarded detached wave checks, zero-test guard (`could_not_check`), exit-code unrun mapping (`124`–`127`), all-author opposite-vendor independence, nonce-bound 3-state verdict (`pass`/`fail`/`could_not_check`), and bounded planner repair (`pitloop loop repair --from-file`, persisted repair spec & counter), followed by the integrated real-model proof.

**Disjointness verified:**
- Within Phase 2, `c5a` (`src/pitloop/goal_watch.py`, `tests/test_goal_watch.py`) has zero overlap with `c1a` (`schema.py`, `loop_questions.py`, `cli.py`, `docs/migrations/v16-ocx-inventory.md`, `test_loop_questions.py`) or `c1b` (`critic.py`, `loop_engine.py`, `cli.py`, `test_loop_cli_e2e.py`, `test_plan6_loop_and_lessons.py`). `c5b` adds the `goal_watch` module & CLI entries to `docs/migrations/v16-ocx-inventory.md` after `c1a`/`c1b`/`c5a`.

---

## 2. Shared Schema & Status Consumers (Verified on `main@a36e999`)

- **`goals` table:** `schema.py` (`L1331-1341`), `state_machine.py` (`L429, L612, L1294, L2007-2116`), `cli.py` (`L9034-9162, L10582-10758`), `mcp_server.py` (`L1081, L1132`).
- **`task_goals` table:** `schema.py` (`L1343-1350`), `state_machine.py` (`L341, L430, L606, L1310, L1411, L2104, L2330`), `cli.py` (`L2691, L8799`), `governance.py` (`L434-466`).
- **`loop_runs` status enum:** `loop_engine.py` (`L2668-2675`), `cli.py` (`L9781, L10733`), `profile_migration.py` (`L443-445` checks `status = 'running'`).
- **`critic_ask_human` legacy assertions (preserved when `owner_planner` is unset):** `tests/test_plan6_loop_and_lessons.py:785`, `tests/test_v11_cli_wiring.py:406`, `tests/test_loop_cli_e2e.py:942`.
- **Inventory guard:** `tests/test_v16_m01_inventory.py:226-260` verifies every CLI command, flag, and `src/pitloop/` module against `docs/migrations/v16-ocx-inventory.md`.

---

## 3. Packet-by-Packet Finalized Design

### Packet 1 — `g2r-c2-idempotent-restart` (Phase 1, Change 2 + Loop Control & Lease, Tier 3, M)
- **Depends on:** none
- **Allowed paths:** `src/pitloop/schema.py`, `src/pitloop/loop_engine.py`, `src/pitloop/cli.py`, `tests/test_loop_cli_e2e.py`, `tests/test_plan6_loop_and_lessons.py`
- **Design (closes `B1`–`B6`, `B14`, Round 2 Amendments 1–3):**
  1. **Loop control & linking (`B1`):**
     - Link every loop task to `envelope.goal_id` on BOTH creation AND reuse in `_cut_or_reuse` (`cli.py:9720-9737`). Refuse fail-closed if the task is already linked to a different `goal_id` (never silently steal/relink a task from another goal!).
     - Check `goal_execution_controls` in `_check_goal_guards()`, `_loop_stop_reason()` (keyed by `run_id`), `_supervise()`, and before critic launches so `pitloop goal stop` halts live workers and stops the loop immediately. Refuse `pitloop loop start --execute` on a stopped goal.
  2. **Wave lease (`B5`):**
     - Additive table `loop_wave_leases` keyed by `(repo_root, wave_branch)` storing `run_id`, `goal_id`, `pid`, `pid_started_at`, `started_at`, `heartbeat_at`.
     - Prevents any two runs (even under different `goal_id`s) from driving the same wave branch. Reclaim a lease ONLY when `(pid, pid_started_at)` proves the owning process is dead (never reclaim purely on heartbeat age while a blocking critic call is in flight); expire any open questions owned by the dead `run_id`.
  3. **Scoped merge receipts & append-only author log (`B3`, `B4`, `B14`, Amendment 1):**
     - Additive `loop_task_merges` keyed by `(project, repo_root, goal_id, wave_branch, task_id)` storing `candidate_sha`, `merge_commit_sha`, `base_sha`, `task_spec_sha256`, `is_repair` (`0`/`1`), `run_id`, `merged_at`.
     - Additive append-only `loop_task_authors` table written **BEFORE every worker spawn**: `(id, run_id, project, repo_root, goal_id, wave_branch, task_id, round_num, harness, resolved_model, provider, created_at)` — capturing EVERY author across restarts, failovers, and repairs (`unknown` provider recorded explicitly so Phase 3 fails closed to `could_not_check`).
     - Canonical `compute_task_spec_sha256(task)` hashes `(task_id, goal, allowed_paths, acceptance_cmd, tier)`.
     - Normalize `merge_fn` return values cleanly (2-tuple legacy or 3-tuple with metadata dict).
     - **Crash-window reconciliation (`B3`):** reconcile a missing `loop_task_merges` row from `decisions(category='wave_merge')` ONLY when the full merge SHA parsed from `undo_cmd` is an ancestor of `wave_branch` AND the task's stored contract matches `compute_task_spec_sha256(task)` (never hiding spec drift).
  4. **Stable wave base (`B2`) & repair-safe completion (`Amendment 2`):**
     - Persist original `base_sha` for `(repo_root, wave_branch)` on first start; load and reuse that stored `base_sha` BEFORE `snapshot_worktree_hook_baseline` (`cli.py:10629`) while `wave_branch` exists so moved repo `HEAD` never breaks restart.
     - Pre-flight validates ALL `loop_task_merges` rows (regular rows against `envelope.tasks`; `is_repair=1` rows against `loop_goal_repairs` when present). Completion checks `set(t.task_id for t in envelope.tasks).issubset(merged_tasks)` so merged repair tasks never break completion count.
     - Any bad receipt finalizes `loop_runs` with `status = "failed_wave_integrity"` and `ended_at` set (`0` workers launched), reporting every bad task and actionable recovery steps (create a fresh `wave/*` branch with clean task IDs or reset the wave branch and clear stale receipts via audited reset).
- **Acceptance command:**
  `python3 -B -m unittest tests.test_loop_cli_e2e tests.test_plan6_loop_and_lessons tests.test_loop_quota_failover tests.test_v161_loop_failover_alignment tests.test_v16_cp03_cp04_state_reliability`
- **Named negative tests:** `goal stop` halts active loop + worker; reused task gets linked while cross-goal task relink is refused; moved repo `HEAD` restart succeeds with hook baseline preserved; crash between merge and receipt reconciles only when stored contract matches spec; two repos with identical file stem do not collide; two goals targeting same `(repo_root, wave_branch)` blocked by lease while dead-PID lease is reclaimed; missing commit or drifted spec finalizes `failed_wave_integrity` with `0` launches; append-only `loop_task_authors` captures multi-author failover.

---

### Packet 2 — `g2r-c4-goal-contract` (Phase 1, Change 4 + `BL-68`, Tier 2, M)
- **Depends on:** `g2r-c2-idempotent-restart`
- **Allowed paths:** `src/pitloop/schema.py`, `src/pitloop/state_machine.py`, `src/pitloop/loop_engine.py`, `src/pitloop/cli.py`, `docs/migrations/v16-ocx-inventory.md`, `tests/test_goals_rollup.py`, `tests/test_loop_cli_e2e.py`, `tests/test_plan6_loop_and_lessons.py`
- **Design (closes `B7`, `BL-68`, Round 2 Amendments 4–7):**
  1. **Additive nullable columns on `goals`:** `spec_path`, `spec_sha256`, `result_summary`, `checks_json`, `limits_json`, `allowed_reviewers_json`, `allowed_executors_json` (idempotent `ALTER TABLE` under `ddl_transaction`).
  2. **Single-read strict TOML parser (`B7`, Amendment 4):**
     - Read goal file bytes ONCE (`raw_bytes = path.read_bytes()`), compute `sha256(raw_bytes)`, and parse `tomllib.loads(raw_bytes.decode("utf-8"))` from those exact bytes.
     - Reject unknown keys at the **TOML root** (preventing `[executor]` or `[[check]]` typos from silently dropping rules!) AND inside `[goal]`, `[limits]`, `[reviewers]`, `[executors]`, `[[checks]]`, and `[[tasks]]`. Keep all existing supported legacy aliases (`id`, `repo`, `allow`, `acceptance`, `fast_acceptance`, `isolation` under `[limits]`, top-level legacy keys) explicitly whitelisted so existing and per-phase TOMLs validate cleanly.
     - Locked-goal CLI override policy: when a registered goal has non-null `spec_sha256`, CLI overrides (`--spend`, `--hours`, `--max-session-pct`, `--max-weekly-pct`, `--failover`, `--watchdog-sec`, `--hook`) may only tighten bounds or are refused fail-closed unless explicit `--allow-override` is recorded in `loop_runs`.
  3. **Shared `BL-68` executor/model/reviewer policy enforcement (Amendment 5):**
     - Distinguish **absent** (unconstrained) vs **empty list `[]` or malformed stored JSON** (fail-closed refuse!).
     - One shared `check_goal_executor_policy(goal_policy, executor, resolved_model)` invoked at **EVERY** worker spawn:
       - `pitloop run` (for tasks linked to a goal),
       - `pitloop loop` `worker_fn`,
       - all 3 loop failover selection points and both `pitloop run` failover points (checking the full `(executor, resolved_model)` pair, not harness name alone!),
       - `_spawn_repair` autofix (`cli.py:8548-8638`).
     - For `--executor auto`: pass `allowed_executors` as `candidate_lanes` to `suggest_route` and remove the hardcoded `"claude"` exception fallback in `_resolve_executor` (`cli.py:9637-9649`).
     - **`BL-45` closure under `allowed_models`:** resolve the role/tier model before launch; if `allowed_models` is set and the resolved model is `"auto"`, empty, unknown, or unsent, refuse fail-closed before spawning!
     - Typed non-retryable refusal in `loop_engine.py`: return `executor_policy_violation` (never classified as retryable `"crash"` and never burning fix rounds) and park the task cleanly.
     - Also enforce `allowed_reviewers` on Stage 2 loop critic resolution when set. Document that unlinked/unregistered `goal.toml` runs enforce policy from the envelope during `loop`, whereas manual `pitloop run` requires the task to be linked to a stored goal.
  4. **Fail-closed Phase 1 boundary (`Amendment 6`):**
     - `pitloop goal create/update --from-file <path>` stores all contract fields cleanly, and `pitloop loop start --dry-run` validates them.
     - Until Phase 2 and Phase 3 land, `pitloop loop start --execute` refuses fail-closed when a goal defines `[[checks]]` or `result` (Phase 3 not yet active) OR Phase 2/3 enforcement fields (`owner_planner`, `question_timeout_sec`, `agents_cap_usd`, `driver_cap_usd`) rather than silently ignoring them!
  5. **Inventory sync (`Amendment 7`):** add `--from-file` / `--allow-override` flags to `docs/migrations/v16-ocx-inventory.md`.
- **Acceptance command:**
  `python3 -B -m unittest tests.test_goals_rollup tests.test_loop_cli_e2e tests.test_plan6_loop_and_lessons tests.test_loop_quota_failover tests.test_v161_loop_failover_alignment tests.test_v16_cp03_cp04_state_reliability tests.test_v16_m01_inventory`
- **Named negative tests:** mixed-state old NULL row + new `--from-file` row; 1-byte drift refused; unknown root/section TOML key rejected (`[executor]`, `[[check]]`); widening CLI overrides (incl. `--failover`, `--watchdog-sec`, `--hook`) refused; empty/malformed `allowed_executors`/`allowed_models` refuses fail-closed; `"auto"`/unknown model refused when `allowed_models` set (`BL-45`); disallowed executor/model refused across `run`, `loop`, failover, and autofix (`_spawn_repair`) with typed `executor_policy_violation` park (`0` fix rounds burned); `loop start --execute` refuses unexecuted `[[checks]]`/`result`/Phase-2 fields in Phase 1; `test_v16_m01_inventory` green.

---

### Packet 3 — `g2r-c1a-question-store-cli` (Phase 2, Change 1 Part A, Tier 3, M)
- **Depends on:** Phase 1 merged to `main` (`g2r-c4-goal-contract`)
- **Allowed paths:** `src/pitloop/schema.py`, `src/pitloop/loop_questions.py`, `src/pitloop/cli.py`, `docs/migrations/v16-ocx-inventory.md`, `tests/test_loop_questions.py`
- **Design (closes `B10`, Round 2 Amendment 8):**
  1. Additive table `loop_questions` keyed with full scope `(question_id, run_id, project, repo_root, goal_id, wave_branch, task_id, round_num, kind, recipient_planner, question_json, status, answer_text, answered_by, answer_provenance_json, created_at, expires_at, answered_at)` so rulings and questions never leak across repos or waves (`Amendment 8`). Validate `kind` and `status` in Python.
  2. **Role & identity guard (`B10`):** refuse `executor`, `critic`, or `delegate` launch roles fail-closed; require explicit `--actor` matching `recipient_planner` (actor inference NEVER defaults to `recipient_planner`!) unless `--override-actor` is recorded; persist provenance (`pid`, `role`, `actor`, `ts`). Atomic `BEGIN IMMEDIATE` write verifying `status == "pending"` and clock `< expires_at`.
  3. **Inbox delivery:** `deliver_question_to_planner()` calls `PlannerInbox.enqueue(**named_inbox_recipient(recipient_planner), allow_named_inbox=True, priority="decision", ...)` and catches BOTH `DeliveryRefused` and `ValueError`, returning `(False, reason)` immediately so the loop parks cleanly instead of waiting 30 minutes.
  4. **CLI & inventory:** add `pitloop loop answer` and `pitloop loop questions` to `cli.py` and `docs/migrations/v16-ocx-inventory.md`.
- **Acceptance command:**
  `python3 -B -m unittest tests.test_loop_questions tests.test_v16_m01_inventory`
- **Named negative tests:** executor/critic/delegate role refused; omitted/mismatched actor refused (no default to `recipient_planner`); expired/double-answered/blank refused; `DeliveryRefused` and `ValueError` return `delivered=False`; cross-repo rulings stay isolated; `test_v16_m01_inventory` green.

---

### Packet 4 — `g2r-c1b-nonblocking-qa-loop` (Phase 2, Change 1 Part B, Tier 3, L)
- **Depends on:** `g2r-c1a-question-store-cli`
- **Allowed paths:** `src/pitloop/critic.py`, `src/pitloop/loop_engine.py`, `src/pitloop/cli.py`, `tests/test_loop_cli_e2e.py`, `tests/test_plan6_loop_and_lessons.py`
- **Design (closes `B8`, `B9`):**
  1. Lift Phase 1 fail-closed refusal for `owner_planner` and `question_timeout_sec` now that Change 1 is active.
  2. **Critic round-cap accounting (`B8`):** exclude answered `ask` rounds from BOTH `next_effective_round` (`critic.py:274-283`) and `next_governed_round` (used by `pitloop review` and MCP gate) without raising Tier 2/3 caps.
  3. **Durable scoped rulings (`B9`, Amendment 8):** query answered rulings scoped by `(project, repo_root, goal_id, wave_branch, task_id)` and inject them into BOTH worker prompt AND critic context on every subsequent round (including after restart), preserving any blockers that arrived alongside the ask.
  4. **Non-blocking scheduler:** unset `owner_planner` keeps legacy `"critic_ask_human"` verbatim; with `owner_planner` set, deliver question (fast-park `critic_ask_human_delivery_refused` if delivery fails), move to `awaiting_answer` without burning a fix round (`max_qa_rounds_per_task = 2`), continue scheduling ready tasks, poll in steps `<= 60s` (`< 300s` sleep threshold so wall-clock cap accounts wait honestly), check `_check_goal_guards()` on every poll, cancel pending questions on hard stop, and NEVER increment `consecutive_failures` on `critic_ask_human_timeout`.
- **Acceptance command:**
  `python3 -B -m unittest tests.test_loop_cli_e2e tests.test_plan6_loop_and_lessons tests.test_plan6_gate_review`
- **Named negative tests:** real Tier 2 cap flow (`ask -> answer -> reject -> fix -> approve`) and `next_governed_round`; ruling survives next critic round and restart and does not leak across repos; delivery refusal parks immediately; timeout skips dependents (`completed_with_parked`) with `0` `consecutive_failures` increase; `goal stop`/cost cap preempts wait and cancels open question; QA cap trips cleanly.

---

### Packet 5 — `g2r-c5a-goal-watch-core` (Phase 2, Change 5 Part A / `BL-62` + `BL-68`, Tier 2, M)
- **Depends on:** Phase 1 merged to `main` (`g2r-c4-goal-contract`) *(parallel with `c1a` and `c1b` in Phase 2)*
- **Allowed paths:** `src/pitloop/goal_watch.py`, `tests/test_goal_watch.py` *(disjoint from `c1a`/`c1b`; `c5b` updates inventory)*
- **Design (closes `BL-62`, `BL-68`, Round 2 Amendment 8):**
  1. Pure `decide(snapshot, config)` + `fingerprint(screen)` porting all 15 fire + 7 quiet cases, zero hardcoded names.
  2. **Waiting-aware alerts:** tasks with an active `pending` row in `loop_questions` (checked gracefully if table exists) do not fire the 600s `needs_you` alarm before `expires_at`.
  3. **Policy compliance (`BL-62` + `BL-68`):** inspect recorded reviewer models against `allowed_reviewers_json` and recorded worker `(executor, model)` against `allowed_executors_json`; fire `ACTION` on violation.
  4. **Honest cost scoping & bounded subset sync (`Amendment 8`):** scope `agents_usd` strictly by linked `task_id IN (...)` + explicit session IDs + `start` timestamp; report unattributed workspace spend separately (never raw `cwd`). Call `sync_token_logs(conn, max_age_days=1.0, is_subset_sync=True, profile=active_profile)` with explicit `max_age_days` so the scan window actually shrinks, on a short-lived connection outside sleep.
  5. **Exit codes:** `0` quiet/max-seconds, `3` `ACTION`, `1` error (`"action": bool` in `--json`). Only write action: `StateMachine.stop_goal(...)` on agent cap breach; fail closed on 5 consecutive read errors.
- **Acceptance command:**
  `python3 -B -m unittest tests.test_goal_watch`
- **Named negative tests:** all 15 fire + 7 quiet cases; pending `loop_questions` suppresses `needs_you` until `expires_at`; disallowed reviewer or executor/model fires `ACTION`; unattributed spend stays separate; `sync_token_logs` called with bounded `max_age_days`; 5 read errors fire `ACTION`; cap breach calls `stop_goal`.

---

### Packet 6 — `g2r-c5b-goal-watch-cli` (Phase 2, Change 5 Part B / `BL-62`, Tier 2, M)
- **Depends on:** `g2r-c5a-goal-watch-core`, `g2r-c1b-nonblocking-qa-loop`
- **Allowed paths:** `src/pitloop/cli.py`, `docs/migrations/v16-ocx-inventory.md`, `tests/test_goal_watch.py`
- **Design:**
  - Lift Phase 1 fail-closed refusal for `agents_cap_usd` and `driver_cap_usd`.
  - Wire `pitloop goal watch <goal_id>` in `cli.py` with exit codes `0`/`3`/`1`, reading contract limits + active `-P` profile with CLI overrides.
  - Add `goal_watch` module and `pitloop goal watch` subcommand/flags to `docs/migrations/v16-ocx-inventory.md` (`Amendment 7`).
- **Acceptance command:**
  `python3 -B -m unittest tests.test_goal_watch tests.test_v16_m01_inventory`
- **Named negative tests:** live E2E proving a cap breach in `pitloop goal watch` calls `goal stop`, stops a running loop worker (`B1`), finalizes `loop_runs`, and exits `3`; subset sync detects newly appended JSONL turn; pending `loop_questions` suppresses false alarm; disallowed reviewer/executor triggers exit `3`; `test_v16_m01_inventory` green.

---

### Packet 7 — `g2r-c3a-goal-verifier` (Phase 3, Change 3 Part A, Tier 3, M)
- **Depends on:** Phase 2 merged to `main`
- **Allowed paths:** `src/pitloop/schema.py`, `src/pitloop/verifier.py`, `src/pitloop/goal_verifier.py`, `docs/migrations/v16-ocx-inventory.md`, `tests/test_goal_verifier.py`
- **Design (closes `B11`–`B14`, Round 2 Amendments 7 & 9):**
  1. Additive `goal_verifications` table (Python enum validation: `pass`, `fail`, `could_not_check`).
  2. **Pre-launch capability probe (`run_capability_probe`, Change B):** checks opposite-vendor final verifier independence against ALL authors (configured executors + all rows in `loop_task_authors`) and `allowed_reviewers`; if any author provider is `unknown` or every allowed vendor wrote code -> `could_not_check`. Probes declared capabilities (`db`, `local_server`, `browser`, `output_dir`, `headless_exec`, `probe_cmd`).
  3. **Deterministic checks (`B12`, `B13`, Amendment 9):** detached worktree at `wave_branch` provisioned via `provision_worktree(..., allocate_ports=False)` with ref-move guard (`merge_fn` pattern), cleaned up in `finally`. Extend zero-test guard (`verifier.py:1128-1137`) to goal checks and map zero-test checks + exit codes `124`–`127` to **`unrun` -> `could_not_check`** (never `fail`, saving repair rounds!). Run all checks; any `unrun` -> `could_not_check` (still listing any failures); all ran & any failed -> immediate `fail`; all passed -> invoke independent opposite-vendor final verifier judging recorded results + diff.
  4. **Nonce-bound 3-state verdict (`B11`, Amendment 9):** per-run random nonce `verify-<hex>`; require exit `0` AND **exactly one** valid verdict matching that exact nonce (ignoring echoed prompt blocks or raw diff text). Anything else -> `could_not_check`.
  5. **Inventory sync:** add `goal_verifier` module to `docs/migrations/v16-ocx-inventory.md`.
- **Acceptance command:**
  `python3 -B -m unittest tests.test_goal_verifier tests.test_v16_m01_inventory`
- **Named negative tests:** echoed full prompt (including nonce!) -> `could_not_check`; bare `VERDICT: pass` without nonce -> `could_not_check`; exit `0` prose without verdict -> `could_not_check`; zero-test check -> `could_not_check`; exit `124`–`127` -> `unrun` -> `could_not_check`; unknown or multi-author exhausting all allowed vendors -> `could_not_check`; 6/9 unrun names all 6; `test_v16_m01_inventory` green.

---

### Packet 8 — `g2r-c3b1-loop-goal-gate` (Phase 3, Change 3 Part B1, Tier 3, M)
- **Depends on:** `g2r-c3a-goal-verifier`
- **Allowed paths:** `src/pitloop/loop_engine.py`, `src/pitloop/cli.py`, `tests/test_loop_cli_e2e.py`, `tests/test_plan6_loop_and_lessons.py`
- **Design:**
  1. Lift Phase 1 fail-closed guard on `[[checks]]` and `result`.
  2. Wire pre-launch `capability_probe_fn` before worker 1 (blocked probe finalizes `loop_runs` with `status = "could_not_check"`, `0` workers, `0` repairs, exit `1`).
  3. Wire final `goal_verify_fn` once all envelope tasks merge onto `wave/*`, checking all rows in `loop_task_authors`, accounting verifier cost, returning `completed` (`exit 0`) on `pass`, `could_not_check` (`0` repairs, `exit 1`) on unrun/missing-nonce, and `failed_goal_check` (`exit 1`, wave preserved, `main` untouched) on `fail` when repair is disabled or exhausted.
- **Acceptance command:**
  `python3 -B -m unittest tests.test_loop_cli_e2e tests.test_plan6_loop_and_lessons`
- **Named negative tests:** probe block finalizes `could_not_check` with `0` workers; exit `0` without nonce verdict -> `could_not_check` (`0` repairs); 6/9 unrun -> `could_not_check` naming all 6; same-vendor/multi-author verifier exhaustion -> `could_not_check`; deterministic fail with `max_goal_repair_rounds=0` -> `failed_goal_check` leaving `main` untouched.

---

### Packet 9 — `g2r-c3b2-loop-goal-repair` (Phase 3, Change 3 Part B2 + `BL-68`, Tier 3, M)
- **Depends on:** `g2r-c3b1-loop-goal-gate`
- **Allowed paths:** `src/pitloop/schema.py`, `src/pitloop/loop_questions.py`, `src/pitloop/loop_engine.py`, `src/pitloop/cli.py`, `docs/migrations/v16-ocx-inventory.md`, `tests/test_loop_cli_e2e.py`, `tests/test_loop_questions.py`
- **Design (closes `B15`–`B19`, `BL-68`, Round 2 Amendments 2 & 7):**
  1. **Persisted repair ledger (`B18`, Amendment 2):** additive `loop_goal_repairs` table keyed by `(project, repo_root, goal_id, wave_branch, repair_index)` storing `repair_task_id`, `spec_json`, `spec_sha256`, `question_id`, `status`, `created_at`. Increment count **before** worker spawn, resume an accepted unmerged repair on restart, and let pre-flight validate `is_repair=1` merge receipts against `loop_goal_repairs` so restarts after a repair pass integrity cleanly!
  2. **Dedicated verb (`pitloop loop repair <question_id> --from-file <spec.json>`):** reuses `loop_questions` (`kind = "goal_repair"`), enforces `B10` planner-role/actor guard, validates repair JSON on submit (keeping question open on invalid spec), and updates `docs/migrations/v16-ocx-inventory.md`.
  3. **Safe repair task (`B15`–`B17`, `BL-68`):** legal unique ID `goal-repair-<short-hash>-<n>`; `depends_on = tuple(merged_tasks)` (cuts from wave tip); tracked in `_task_worktrees()` for hook drift; tier `>= max(2, max(t.tier for t in envelope.tasks))`; enforces shared `check_goal_executor_policy()` (`BL-68`); logs repair author in `loop_task_authors` (`B14`).
  4. **Full re-check loop (Change A):** after repair merges through Stage 1 verify + Stage 2 critic + wave merge, re-run the **entire** final gate. Second `fail` (or accumulated-check conflict, `B19`) stops with `failed_goal_check`, preserves `wave/*` (`main` untouched), and escalates to the user.
- **Acceptance command:**
  `python3 -B -m unittest tests.test_loop_cli_e2e tests.test_loop_questions tests.test_v16_m01_inventory`
- **Named negative tests:** `t1` (`A = 1`), `t2` (`B = 2`, acceptance checks `B` exists — `B19`), goal check `A == B` fails -> `pitloop loop repair --from-file` submits 1 fix -> merges from wave tip through critic (`tier >= 2`) -> full final gate re-runs and passes -> `completed`; restart after merged repair passes pre-flight without relaunch; crash after repair accepted resumes repair without bumping counter twice; second failure -> `failed_goal_check`; disallowed repair executor/model refused (`BL-68`); executor role refused on `loop repair`; `test_v16_m01_inventory` green.

---

## 4. Phased Landing & Post-Phase-3 Real-Model Proof

- **Phase 1 merge:** `wave/g2r-phase1-contract` -> full clean-env suite -> human merge `--no-ff` to `main` -> GitHub CI green.
- **Phase 2 merge:** `wave/g2r-phase2-qa-watch` (cut from Phase 1 `main`) -> full clean-env suite -> human merge `--no-ff` to `main` -> GitHub CI green.
- **Phase 3 merge + real-model proof:** `wave/g2r-phase3-goal-gate` (cut from Phase 2 `main`) -> full clean-env suite -> one bounded disposable-repo real-model E2E proof under existing subscriptions (`$0` extra API spend, hard safety cap: `goal create --from-file`, `goal watch` observing, reviewer `ask` + `loop answer`, restart verifying `0`-token skip, pre-launch probe + deterministic checks + opposite-vendor nonce-bound `VERDICT:<nonce>:pass` on `wave/*`, `main` untouched) -> human merge `--no-ff` to `main` -> GitHub CI green.
