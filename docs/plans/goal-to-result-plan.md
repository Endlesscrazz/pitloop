# Finalized Implementation Plan: Goal-to-Result Autonomous Loop

- **Date:** 2026-12-23
- **Baseline:** `main == origin/main == ff146e16fd8a592c3223e6110e31c5549c225fe5` (CI `51247932743` `10/10` green; clean-env local suite `5,029/5,029`)
- **Adversarial review:** Completed independent opposite-vendor frontier architecture audit (read-only codebase inspection). All 19 blockers (`B1`–`B19`) and all minor findings are incorporated below.
- **Executable goal file:** [docs/plans/goal-to-result.toml](goal-to-result.toml) (validated via `pitloop loop start --goal docs/plans/goal-to-result.toml --dry-run --json`)
- **Target wave branch:** `wave/goal-to-result-2026-12-23` (never auto-merges to `main`)
- **Hard invariants:**
  1. **100% generic & open-source safe:** Zero hardcoded models, vendors, profile names, pane names, or personal identifiers.
  2. **Additive SQLite migrations only:** All new tables and nullable columns keep rollback to prior release safe; validate enum columns (`kind`, `status`, `outcome`) in Python rather than rigid SQLite `CHECK` constraints so future values stay additive. Document that older binaries ignore `[[checks]]` and mark `completed` without running the final gate.
  3. **Backwards compatibility:** Existing `pitloop goal create`, `pitloop loop start`, and all `5,029` existing tests remain green.
  4. **Never auto-merge to `main`:** Every completed run lands on `wave/*` only; human approval owns promotion to `main`.
  5. **Strict path isolation in DAG:** Zero overlapping `allowed_paths` across any potentially parallel pair of packets.

---

## 1. Finalized 9-Packet DAG & Build Order (`2 -> 4 -> 1 -> 3 -> 5`)

```
g2r-c2-idempotent-restart (Change 2 + Loop Control/Lease, Tier 3, M)
  └─> g2r-c4-goal-contract (Change 4, Tier 2, M)
        ├─> g2r-c1a-question-store-cli (Change 1A, Tier 3, M)
        │     ├─> g2r-c1b-nonblocking-qa-loop (Change 1B, Tier 3, L)
        │     └─> g2r-c3a-goal-verifier (Change 3A, Tier 3, M)            [parallel with c1b & c5a]
        │           └─> g2r-c3b1-loop-goal-gate (Change 3B1, Tier 3, M)   [depends on c1b, c3a]
        │                 └─> g2r-c3b2-loop-goal-repair (Change 3B2, Tier 3, M)
        │                       └─> g2r-c5b-goal-watch-cli (Change 5B, Tier 2, M) [depends on c5a, c3b2]
        └─> g2r-c5a-goal-watch-core (Change 5A / BL-62, Tier 2, M)        [parallel with c1a..c3b2]
```

**Disjointness verified:**
- `(c1b, c3a)` have zero overlapping `allowed_paths`.
- `c5a` (`src/pitloop/goal_watch.py`, `tests/test_goal_watch.py`) has zero overlap with `c1a`, `c1b`, `c3a`, `c3b1`, and `c3b2`.
- Writers of `schema.py` (`c2 -> c4 -> c1a -> c3a -> c3b2`), `loop_engine.py` (`c2 -> c4 -> c1b -> c3b1 -> c3b2`), and `cli.py` (`c2 -> c4 -> c1a -> c1b -> c3b1 -> c3b2 -> c5b`) are strictly serialized.

---

## 2. Shared Schema & Status Consumers (Verified on `main@ff146e16`)

- **`goals` table:** `schema.py` (`L1331-1341`), `state_machine.py` (`L429, L612, L1294, L2007-2116`), `cli.py` (`L9034-9162, L10582-10758`), `mcp_server.py` (`L1081, L1132`).
- **`task_goals` table:** `schema.py` (`L1343-1350`), `state_machine.py` (`L341, L430, L606, L1310, L1411, L2104, L2330`), `cli.py` (`L2691, L8799`), `governance.py` (`L434-466`).
- **`loop_runs` status enum:** `loop_engine.py` (`L2668-2675`), `cli.py` (`L9781, L10733`), `profile_migration.py` (`L443-445` checks `status = 'running'`).
- **`critic_ask_human` legacy assertions (preserved when `owner_planner` is unset):** `tests/test_plan6_loop_and_lessons.py:785`, `tests/test_v11_cli_wiring.py:406`, `tests/test_loop_cli_e2e.py:942`.
- **Rollback caveat:** Additive tables and nullable columns keep SQLite readable by older releases, but an older binary ignores `[[checks]]` and marks `completed` without running the final goal gate.

---

## 3. Packet-by-Packet Finalized Design (Incorporating Opus `B1`–`B19`)

### Packet 1 — `g2r-c2-idempotent-restart` (Change 2 + Loop Control & Lease, Tier 3, M)
- **Depends on:** none
- **Allowed paths:** `src/pitloop/schema.py`, `src/pitloop/loop_engine.py`, `src/pitloop/cli.py`, `tests/test_loop_cli_e2e.py`, `tests/test_plan6_loop_and_lessons.py`
- **Design (resolves `B1`, `B2`, `B3`, `B4`, `B5`, `B6`, `B14` author receipt):**
  1. **Loop control & active-run lease (`B1`, `B5`):**
     - Link every loop task to `envelope.goal_id` via `link_task_to_goal` at creation (`_cut_or_reuse`) when a `goals` row exists, so `goal_execution_controls` and cost attribution cover all loop tasks.
     - Check `goal_execution_controls` in `_check_goal_guards()`, `_loop_stop_reason()` (keyed by `run_id`, not latest `goal_id`), and `_supervise()` so `pitloop goal stop` halts live workers and stops the loop immediately. Refuse `pitloop loop start --execute` on a stopped goal.
     - Add an active-run lease (`loop_wave_leases` or `pid` + `heartbeat_at` columns on `loop_runs`) preventing two concurrent runs from driving the same `(project, repo_root, goal_id, wave_branch)`; stale/dead PID leases are cleanly reclaimed and any open questions from dead runs are expired.
  2. **Scoped merge receipts & author provenance (`B3`, `B4`, `B14`):**
     - Additive table `loop_task_merges` keyed by `(project, repo_root, goal_id, wave_branch, task_id)` storing `candidate_sha`, `merge_commit_sha`, `base_sha`, `task_spec_sha256`, `author_harness`, `author_model`, `author_provider`, `run_id`, `merged_at`.
     - Canonical `compute_task_spec_sha256(task)` hashes `(task_id, goal, allowed_paths, acceptance_cmd, tier)` (excluding scheduling-only `depends_on` and `fast_acceptance_cmd`).
     - Normalize `merge_fn` return values cleanly (2-tuple legacy or 3-tuple with metadata dict) so older callbacks never break unpacking.
     - **Crash-window reconciliation (`B3`):** if a task has a `wave_merge` decision (`dag.py:620-633`) and its commit is an ancestor of `wave_branch` without a `loop_task_merges` row (crash between merge and receipt, or pre-upgrade merge), reconcile the receipt safely instead of rebuilding merged work.
  3. **Stable wave base on restart (`B2`):**
     - Persist the wave's original `base_sha` on first start; while `wave_branch` exists on restart, reuse that stored `base_sha` so moving repo `HEAD` does not trigger false `_check_contract` mismatches on parked tasks.
  4. **Fail-closed pre-flight & clean run finalization (`B6`):**
     - Check ALL receipts for `(project, repo_root, goal_id, wave_branch)` before launching any worker.
     - Valid receipt + git ancestry (`candidate_sha` and `merge_commit_sha` on `wave_branch`) + spec hash match -> pre-populate `merged_tasks` and `skipped_already_merged` (`0` launches).
     - Any bad receipt (missing ancestry or spec drift) -> report every bad task, print recovery hint (new `wave/*` branch or audited reset), finalize `loop_runs` with `status = "failed_wave_integrity"` and `ended_at` set (never left `running`), and exit `1` with `0` workers launched.
- **Acceptance command:**
  `python3 -B -m unittest tests.test_loop_cli_e2e tests.test_plan6_loop_and_lessons`
- **Named negative tests:** `goal stop` halts active loop + worker; moved repo `HEAD` restart succeeds; crash between merge and receipt reconciles without relaunch; two repos with identical file stem do not collide; concurrent second run on same wave refused; missing commit or drifted spec finalizes `failed_wave_integrity` with `0` launches.

---

### Packet 2 — `g2r-c4-goal-contract` (Change 4 + `BL-68`, Tier 2, M)
- **Depends on:** `g2r-c2-idempotent-restart`
- **Allowed paths:** `src/pitloop/schema.py`, `src/pitloop/state_machine.py`, `src/pitloop/loop_engine.py`, `src/pitloop/cli.py`, `tests/test_goals_rollup.py`, `tests/test_loop_cli_e2e.py`, `tests/test_plan6_loop_and_lessons.py`
- **Design (resolves `B7` and folds `BL-68` executor/model allowlist):**
  1. **Additive nullable columns on `goals`:** `spec_path`, `spec_sha256`, `result_summary`, `checks_json`, `limits_json`, `allowed_reviewers_json`, `allowed_executors_json` (idempotent `ALTER TABLE` under `ddl_transaction`).
  2. **Single-read strict TOML parser (`B7`):**
     - Read goal file bytes ONCE (`raw_bytes = path.read_bytes()`), compute `sha256(raw_bytes)`, and parse `tomllib.loads(raw_bytes.decode("utf-8"))` from the exact same bytes (eliminating TOCTOU drift between hash and parse).
     - Reject unknown keys in `[goal]`, `[limits]`, `[reviewers]`, `[executors]`, `[[checks]]`, and `[[tasks]]` fail-closed (`EnvelopeValidationError`) so typos in limits, allowlists, or checks never fail open.
     - Enforce CLI override policy on locked goals: if a registered goal has a non-null `spec_sha256`, CLI limit overrides (`--spend`, `--hours`, `--max-session-pct`, `--max-weekly-pct`) may only tighten caps (or are refused unless `--allow-override` is recorded in `loop_runs` metadata — never silently widen a locked goal's caps!).
  3. **Additive schema fields:** `[goal]` (`owner_planner`, `result`), `[limits]` (`question_timeout_sec` default `1800.0`, must be `< wall_clock_sec`; `max_goal_repair_rounds` default `1`; `max_qa_rounds_per_task` default `2`; `agents_cap_usd`; `driver_cap_usd`), `[reviewers]` (`policy = "opposite_vendor"`, generic `allowed = [...]`), `[executors]` (`allowed_executors = [...]`, `allowed_models = [...]` — `BL-68`, zero hardcoded defaults), and `[[checks]]` (`id`, `cmd`, `timeout_sec`, `capabilities` in `{"db","local_server","browser","output_dir","headless_exec"}`, `probe_cmd`).
  4. **Fail-closed executor/model enforcement (`BL-68`):**
     - Enforce `allowed_executors` and `allowed_models` in `pitloop run` (for any task linked to a goal), `pitloop loop start`, `loop` `worker_fn`, and quota failover chain filtering so automatic routing or failover NEVER spawns an unapproved harness or model.
     - Refuse fail-closed before worker spawn whenever the resolved `(executor, model)` violates the goal's configured allowlist.
  5. **CLI:** `pitloop goal create [goal_id] --from-file <path>`, `pitloop goal update <goal_id> --from-file <path>`, and fail-closed `spec_sha256` verification in `pitloop loop start --goal <path>`. Preserve legacy `goal create <id> --title ...` and unregistered `goal.toml` runs.
- **Acceptance command:**
  `python3 -B -m unittest tests.test_goals_rollup tests.test_loop_cli_e2e tests.test_plan6_loop_and_lessons`
- **Named negative tests:** mixed-state old NULL row + new `--from-file` row across `list_goals`/`goal status`/`loop start`; 1-byte drift refused; unknown TOML key rejected; widening CLI override on locked goal refused; `question_timeout_sec >= wall_clock_sec` rejected; disallowed executor or disallowed model refused fail-closed in `run`, `loop`, and quota failover (`BL-68`).

---

### Packet 3 — `g2r-c1a-question-store-cli` (Change 1 Part A, Tier 3, M)
- **Depends on:** `g2r-c4-goal-contract`
- **Allowed paths:** `src/pitloop/schema.py`, `src/pitloop/loop_questions.py`, `src/pitloop/cli.py`, `tests/test_loop_questions.py`
- **Design (resolves `B10`, delivery failure fast-park, enum validation in Python):**
  1. **Additive table `loop_questions`:** `(question_id, run_id, goal_id, task_id, round_num, kind, recipient_planner, question_json, status, answer_text, answered_by, answer_provenance_json, created_at, expires_at, answered_at)`. Validate `kind in ("critic_ask", "goal_repair")` and `status in ("pending", "answered", "expired", "cancelled")` in Python (no rigid SQLite `CHECK` list).
  2. **Role & identity guard (`B10`):**
     - `answer_question()` checks launch environment (`PITLOOP_ROLE` / `OCX_ROLE`) and refuses `executor`, `critic`, or `delegate` roles fail-closed!
     - Requires `--actor` (or inferred planner identity) to match `recipient_planner` unless explicit `--override-actor` is recorded; records provenance (`pid`, `role`, `actor`, `ts`) in `answer_provenance_json`. Document clearly that same-OS-user process spoofing remains outside local trust boundary.
     - Atomic `BEGIN IMMEDIATE` write verifying `status == "pending"` and clock `< expires_at` under write lock.
  3. **Durable inbox delivery:** `deliver_question_to_planner()` calls `PlannerInbox.enqueue(**named_inbox_recipient(recipient_planner), allow_named_inbox=True, priority="decision", ...)` and returns `(delivered: bool, reason: str | None)`. If delivery is refused (`DeliveryRefused` / `DISABLE_PLANNER_NOTIFY`), report refusal immediately so the loop parks cleanly instead of waiting 30 minutes!
  4. **CLI:** `pitloop loop answer <question_id> <answer> [--actor <name>] [--json]` and `pitloop loop questions [--goal <id>] [--run <id>] [--status pending|answered|expired|all] [--json]`.
- **Acceptance command:**
  `python3 -B -m unittest tests.test_loop_questions`
- **Named negative tests:** executor/critic/delegate role refused; mismatched actor refused; expired/double-answered refused; refused inbox delivery returns `delivered=False` immediately; blank answer refused.

---

### Packet 4 — `g2r-c1b-nonblocking-qa-loop` (Change 1 Part B, Tier 3, L)
- **Depends on:** `g2r-c1a-question-store-cli`
- **Allowed paths:** `src/pitloop/critic.py`, `src/pitloop/loop_engine.py`, `src/pitloop/cli.py`, `tests/test_loop_cli_e2e.py`, `tests/test_plan6_loop_and_lessons.py`
- **Design (resolves `B8`, `B9`, timeout failure-count rule, poll step `< 300s`):**
  1. **Critic round-cap accounting (`B8`):**
     - Exclude answered `ask` rounds from `next_effective_round` (`critic.py:274-283`) without raising the Tier 2/3 cap, so `ask -> answer -> changes_requested -> fix -> approve` works cleanly under the real Tier 2 cap!
  2. **Durable planner rulings (`B9`):**
     - Persist all answered rulings for `(goal_id, task_id)` in `loop_questions` and inject them into BOTH the worker prompt AND the critic context on every subsequent round (including after a restart), preserving any non-ask blockers that arrived alongside the question.
  3. **Non-blocking scheduler (`loop_engine.py`):**
     - Unset `owner_planner` keeps legacy `parked_tasks[tid] = "critic_ask_human"` verbatim.
     - With `owner_planner` set: create question + deliver via durable inbox; if delivery is refused -> park immediately (`critic_ask_human_delivery_refused`). Otherwise place in `awaiting_answer` (preserving `round_num - 1` so Q&A never burns a fix round, bounded by `max_qa_rounds_per_task = 2`) and immediately schedule ready independent tasks.
     - Idle wait counts toward `wall_clock_sec` (polling in steps `<= 60s`, strictly `< SLEEP_GAP_THRESHOLD_SEC = 300s`, so `_advance_clock` accounts wait time honestly), checks `_check_goal_guards()` on every poll, cancels pending questions on hard stop, and NEVER increments `consecutive_failures` on a question timeout (`critic_ask_human_timeout` parks only that task + skips dependents -> `completed_with_parked`).
- **Acceptance command:**
  `python3 -B -m unittest tests.test_loop_cli_e2e tests.test_plan6_loop_and_lessons tests.test_plan6_gate_review`
- **Named negative tests:** real Tier 2 cap flow (`ask -> answer -> reject -> fix -> approve`); ruling survives next critic round and restart; delivery refused parks immediately; timeout does not increment `consecutive_failures`; cost cap / `goal stop` preempts wait and cancels open question; QA cap trips cleanly.

---

### Packet 5 — `g2r-c5a-goal-watch-core` (Change 5 Part A / `BL-62`, Tier 2, M)
- **Depends on:** `g2r-c4-goal-contract` *(parallel with `c1a`, `c1b`, `c3a`, `c3b1`, `c3b2`)*
- **Allowed paths:** `src/pitloop/goal_watch.py`, `tests/test_goal_watch.py`
- **Design (resolves `BL-62` cost scoping, waiting-task false alarm, exit code `3`):**
  1. Pure `decide(snapshot, config)` + `fingerprint(screen)` porting all 15 fire + 7 quiet cases with zero hardcoded vendor/model/profile/pane names.
  2. **Waiting-aware alerts:** tasks with an active `pending` row in `loop_questions` do NOT trigger the 600s `needs_you` false alarm while within `expires_at`!
  3. **Honest cost scoping (`BL-62`):** scope `agents_usd` strictly by linked `task_id IN (...)` plus explicit configured session IDs and `start` timestamp; scope `driver_usd` by explicit `--driver-session` IDs; report any unattributed workspace spend separately (never guess via raw project `cwd`).
  4. **Fast subset token sync:** call `sync_token_logs(..., is_subset_sync=True, profile=active_profile)` on configurable cadence (`--sync-interval`, default `60s`) with short-lived connection outside sleep; read-only URI snapshot otherwise.
  5. **Exit codes:** `0` = quiet / `--max-seconds` reached, `3` = `ACTION` triggered (avoiding argparse exit code `2`), `1` = usage/fatal error; always include `"action": bool` in `--json`.
  6. Only write action: `StateMachine.stop_goal(goal_id, actor="goal-watch", reason=...)` on agent cap breach; fail closed after 5 consecutive source-read errors.
- **Acceptance command:**
  `python3 -B -m unittest tests.test_goal_watch`
- **Named negative tests:** all 15 fire + 7 quiet cases; task awaiting planner question stays quiet until `expires_at`; disallowed reviewer or executor/model (`BL-68`) fires `ACTION`; unattributed spend stays separate from `agents_usd`; 5 read errors fire `ACTION`; cap breach calls `stop_goal`.

---

### Packet 6 — `g2r-c3a-goal-verifier` (Change 3 Part A, Tier 3, M)
- **Depends on:** `g2r-c1a-question-store-cli` *(parallel with `c1b` and `c5a`)*
- **Allowed paths:** `src/pitloop/schema.py`, `src/pitloop/verifier.py`, `src/pitloop/goal_verifier.py`, `tests/test_goal_verifier.py`
- **Design (resolves `B11`, `B12`, `B13`, `B14`, provisioned worktree + ref-move guard):**
  1. Additive table `goal_verifications` (`verification_id`, `goal_id`, `run_id`, `wave_sha`, `repair_round`, `outcome`, `checks_passed_json`, `checks_failed_json`, `checks_unrun_json`, `verifier_harness`, `verifier_model`, `verifier_provider`, `summary`, `cost_usd`, `cost_status`, `created_at`) with Python enum validation (`pass`, `fail`, `could_not_check`).
  2. **Pre-launch capability probe (`run_capability_probe`, Change B):**
     - Resolves opposite-vendor final verifier against ALL author providers (configured executors + any prior `loop_task_merges` authors) and `allowed_reviewers`. If every allowed vendor wrote code (or none is independent), fail closed with `could_not_check`!
     - Probes declared check capabilities (`local_server` ephemeral loopback bind, `output_dir` sentinel, `browser` binary, `db` path/tool, `headless_exec` shell, or `probe_cmd` via `run_shell_check`).
  3. **Deterministic goal checks (`B12`, `B13`):**
     - Creates detached temporary worktree at `wave_branch`, calls `provision_worktree(..., allocate_ports=False)`, and guards against non-wave ref moves (reusing the ref-snapshot guard pattern from `merge_fn`); always cleans up in `finally`.
     - Extends zero-test guard (`verifier.py:1128-1137`) to goal checks so a check executing 0 tests cannot pass silently.
     - Maps exit codes `124, 125, 126, 127` (timeout / command error / permission denied / not found) to `unrun` by exit code (never text regex).
     - Runs ALL deterministic checks: if ANY check is `unrun` -> immediate `could_not_check` (listing both unrun and any failed checks); if ALL ran and ANY failed -> immediate `fail` (saving model tokens); only when all deterministic checks pass (or only `result_summary` is set) -> launch the independent opposite-vendor final verifier judging recorded check outputs + `base..wave_head` diff (`B12`).
  4. **Nonce-bound 3-state verdict parser (`B11`, Change B):**
     - Every final verifier invocation receives a fresh per-run random nonce (`verify-<hex>`).
     - Requires process exit `0` AND **exactly one** valid verdict carrying that exact nonce (JSON `{"nonce": "...", "verdict": "pass"|"fail"|"could_not_check", ...}` or standalone `VERDICT:<nonce>:pass|fail|could_not_check`).
     - Exit `0` with no nonce-bound verdict, duplicate conflicting verdicts, echoed diff/prompt text without nonce, or non-empty `unrun_checks` -> ALWAYS `could_not_check` (NEVER `pass`).
- **Acceptance command:**
  `python3 -B -m unittest tests.test_goal_verifier`
- **Named negative tests:** echoed `VERDICT: pass` without nonce -> `could_not_check`; exit `0` prose without verdict -> `could_not_check`; exit `126`/`127` -> `unrun` -> `could_not_check`; zero-test check fails closed; multi-author (including failover/repair) exhausting all allowed vendors -> `could_not_check`; partial 6/9 unrun -> `could_not_check` naming all 6; temp worktree always cleaned and `main` untouched.

---

### Packet 7 — `g2r-c3b1-loop-goal-gate` (Change 3 Part B1, Tier 3, M)
- **Depends on:** `g2r-c1b-nonblocking-qa-loop`, `g2r-c3a-goal-verifier`
- **Allowed paths:** `src/pitloop/loop_engine.py`, `src/pitloop/cli.py`, `tests/test_loop_cli_e2e.py`, `tests/test_plan6_loop_and_lessons.py`
- **Design:**
  1. Wire `capability_probe_fn` before task 1 in `run_unattended_loop`: blocked probe finalizes `loop_runs` with `status = "could_not_check"`, `ended_at` set, `0` workers launched, `0` repair rounds consumed, exit `1`.
  2. Wire final goal verification gate after `len(merged_tasks) == len(envelope.tasks)` when `envelope.checks` or `envelope.result_summary` is present (preserving legacy `completed` for envelopes with neither):
     - Re-checks all recorded task authors from `loop_task_merges` (`B14`) before invoking the opposite-vendor final verifier; accounts verifier cost via `_account_cost` + `_cost_guard()`.
     - `pass` -> `status = "completed"` (exit `0`).
     - `could_not_check` -> `status = "could_not_check"`, `0` repair rounds consumed, lists unrun checks (exit `1`).
     - `fail` (when repair is disabled or `max_goal_repair_rounds == 0` or no `owner_planner`) -> `status = "failed_goal_check"`, wave preserved, `main` untouched (exit `1`).
- **Acceptance command:**
  `python3 -B -m unittest tests.test_loop_cli_e2e tests.test_plan6_loop_and_lessons`
- **Named negative tests:** probe block finalizes `could_not_check` with `0` workers; exit `0` without nonce verdict -> `could_not_check` (`0` repairs); 6/9 unrun -> `could_not_check` naming all 6; same-vendor verifier refused fail-closed; deterministic fail with `max_goal_repair_rounds=0` -> `failed_goal_check` leaving `main` untouched.

---

### Packet 8 — `g2r-c3b2-loop-goal-repair` (Change 3 Part B2, Tier 3, M)
- **Depends on:** `g2r-c3b1-loop-goal-gate`
- **Allowed paths:** `src/pitloop/schema.py`, `src/pitloop/loop_questions.py`, `src/pitloop/loop_engine.py`, `src/pitloop/cli.py`, `tests/test_loop_cli_e2e.py`, `tests/test_loop_questions.py`
- **Design (resolves `B15`, `B16`, `B17`, `B18`, `B19`, dedicated `loop repair` verb):**
  1. **Persisted repair counter (`B18`):** track `repair_rounds_used` per `(project, repo_root, goal_id, wave_branch)` in SQLite (additive `loop_goal_repairs` table) so restarts cannot reset `max_goal_repair_rounds` (default `1`).
  2. **Dedicated CLI verb (`pitloop loop repair <question_id> --from-file <spec.json>`):**
     - Reuses `loop_questions` (`kind = "goal_repair"`) as the durable audit record, enforces the same `B10` planner-role/actor guard, validates the repair JSON on submit (rejecting invalid specs while keeping the question open until its deadline), and avoids fragile JSON-in-shell-quotes.
  3. **Safe repair task construction (`B15`, `B16`, `B17`):**
     - Legal, globally unique task ID: `goal-repair-<short-hash>-<n>` (alphanumeric start passing `_TASK_ID`!).
     - Sets `depends_on = tuple(merged_tasks)` so `_cut_or_reuse` (`cli.py:9739-9740`) cuts from the current wave tip (`B16`).
     - Registers the repair worktree in `_task_worktrees()` so hook-drift watching covers the repair session too (`B16`).
     - Enforces repair tier floor: `tier = max(2, max(t.tier for t in envelope.tasks))` so a repair NEVER skips the opposite-vendor critic (`B17`).
     - Enforces the goal's `allowed_executors` / `allowed_models` allowlist (`BL-68`) on repair task submission and execution so repair rounds never fall back to `"auto"` or an unapproved model.
     - Records the repair author in `loop_task_merges` so the re-run final gate checks independence against the repair author too (`B14`).
  4. **Full re-check loop (Change A):** after the repair merges through Stage 1 verify + Stage 2 critic + wave merge, re-run the **entire** final goal check gate (`deterministic checks + opposite-vendor verifier`). A second `fail` (or an accumulated-check conflict, `B19`) stops with `failed_goal_check`, keeps `wave_branch` intact (`main` untouched), and escalates to the user.
- **Acceptance command:**
  `python3 -B -m unittest tests.test_loop_cli_e2e tests.test_loop_questions`
- **Named negative tests:** `t1` (`A = 1`), `t2` (`B = 2`, acceptance checks `B` exists — `B19`), goal check `A == B` fails -> `pitloop loop repair --from-file` submits 1 planned fix -> merges from wave tip through critic (`tier >= 2`) -> full final gate re-runs and passes -> `completed`; second failure -> `failed_goal_check`; restart after 1 repair cannot run a 2nd repair when `max_goal_repair_rounds=1`; invalid repair spec rejected while question stays open; executor role refused on `loop repair`.

---

### Packet 9 — `g2r-c5b-goal-watch-cli` (Change 5 Part B / `BL-62`, Tier 2, M)
- **Depends on:** `g2r-c5a-goal-watch-core`, `g2r-c3b2-loop-goal-repair`
- **Allowed paths:** `src/pitloop/cli.py`, `tests/test_goal_watch.py`
- **Design:**
  - Expose `pitloop goal watch <goal_id> [--interval 30] [--sync-interval 60] [--max-seconds N] [--agents-cap USD] [--driver-cap USD] [--hours H] [--planner-pane PANE] [--herdr-session SESS] [--driver-session ID ...] [--state-file PATH] [--json]`.
  - Reads defaults from stored `goals` contract + active `-P` profile; exits `0` (quiet/max-seconds), `3` (`ACTION`), `1` (error).
- **Acceptance command:**
  `python3 -B -m unittest tests.test_goal_watch`
- **Named negative tests:** live E2E proving a cap breach in `pitloop goal watch` calls `goal stop`, stops a running loop worker (`B1`), finalizes the `loop_runs` row, and exits `3`; subset token sync detects a newly appended JSONL turn; disallowed reviewer/executor model triggers `ACTION` exit `3`.

---

## 4. Integrated Real-Model End-to-End Proof (Post-Wave Gate)

After all 9 packets merge onto `wave/goal-to-result-2026-12-23` and the full clean-env suite passes:
- Run one bounded disposable-repo real-model E2E proof under existing subscriptions (`$0` extra API spend, hard safety cap): register locked goal via `pitloop goal create --from-file`, run 2-task loop with `pitloop goal watch` observing, exercise reviewer `ask` + `pitloop loop answer`, restart to verify `0`-token skip of merged task, and verify pre-launch probe + deterministic checks + opposite-vendor nonce-bound `VERDICT:<nonce>:pass` on `wave/*` (`main` untouched).
