# 05 · Unattended Loop

> **Status:** Redline v5, 2026-12-06 · **Principle:** one approval, then the run looks after itself inside hard limits. It never merges to main.

---

## 1. What this is

Pillar 7: **runs unattended, inside limits.** You approve one goal in the evening. Pitloop cuts, runs, checks, repairs and merges the tasks onto a wave branch while you are away. In the morning you read one short brief and do one merge.

It is a native part of the control plane, not a skill or a prompt. A Python process drives the loop, so supervision costs no model tokens. Every limit is enforced in code.

The default shape is still flat. A goal is a task graph, not a hierarchy.

---

## 2. Rulings (closed 2026-12-04)

| # | Question | Ruling |
|---|---|---|
| 1 | Default isolation | A container when a runtime is installed. Otherwise a worktree with a command allowlist; anything outside the allowlist parks that task. |
| 2 | Merge target | A wave branch only. An unattended run never merges to main. |
| 3 | Default limits | Six hours of wall-clock time, two fix rounds per task, and the goal pauses after three failed tasks in a row. A spend cap has no default: you set it at launch. |
| 4 | Release | v1.1, straight after the public launch. |
| 5 | Review rules | The critic loads `REVIEW.md` from the base commit, as a built-in. |
| 6 | Test hygiene | A deleted or skipped test is a hard stop. A high test-to-code ratio is a warning only. |
| 7 | Fix cap | Two rounds, hard. A small follow-up fix gets a delta-only review that still counts as a round. |
| 8 | Entry point | One command, `pitloop loop start`. |

---

## 3. The goal envelope

One record, written to the ledger at approval and never edited during the run.

| Field | Default | Note |
|---|---|---|
| Goal and task graph | none | Each task has a file scope, an acceptance command and its dependencies |
| Wave branch | `wave/<goal>` | Never main or a production branch |
| Wall-clock limit | 6 hours | Time while the machine sleeps does not count |
| Spend cap | **required** | Tokens or API-equivalent cost. No default. |
| Fix rounds per task | 2 | Pinned on the task row at start |
| Failed tasks in a row | 3 | Then the whole goal pauses |
| Isolation | container if present | See section 6 |
| Critic profile | from the profile | Pinned for the run; must be a different vendor from the author |
| Base commit | resolved at approval | Review rules and checks are read from here |
| Hook-set hash | computed at approval | A changed hook set stops the run |

**Limits are pinned.** A config edit during a run changes nothing. An exhausted limit parks the work, and no retry flag clears it.

**The envelope is checked before approval.** Pitloop refuses a goal when a task has no verifiable acceptance command, when a task is too large to describe in a few sentences, when the dependency order is invalid, or when two parallel tasks claim the same files.

---

## 4. The loop

```text
approve envelope
  → pick the next ready task from the graph
  → fresh worker in an isolated worktree or container
  → merge gate: fast checks → critic → at most 2 fix rounds → receipt
  → merge queue onto the wave branch, full checks, rollback on failure
  → clean up the worktree
  → repeat until the graph is done or a goal-level limit trips
```

Rules that hold for every step:

- **A fresh worker per task.** No session is resumed. Memory is the repository, the task record and the ledger.
- **Only the control plane writes task state.** A worker cannot mark its own task done.
- **Done means the gate passed.** A model saying "complete" is never a completion signal.
- **A parked task does not stop the others.** Independent branches of the graph keep going.
- **Every state change names its worker.** A stale worker cannot change a task that was handed to a new one.
- **Results are read from structured output,** not from an exit code. A zero exit can still carry an error.

---

## 5. Circuit breakers

Every breaker is on by default, keeps its state in the ledger under the attempt id, and has one reset path.

| Breaker | Trips when | Default | Effect | Status |
|---|---|---|---|---|
| Fix rounds | The gate still fails after the cap | 2 rounds | Park the task | Built |
| Task budget | A task passes its token or cost limit | Per task | Park the task | Built |
| Goal spend | The run passes the envelope spend cap | Required | Stop the run | New |
| Wall clock | The run passes its hours | 6 hours | Stop the run | New |
| Failed tasks in a row | Consecutive tasks park or fail | 3 | Pause the goal | New |
| No progress | The tree is unchanged against the attempt base, or the finding count did not fall | 1 round | Park the task | New |
| Same error | The normalised error signature repeats across rounds | 1 repeat | Park the task | New |
| Same failure across tasks | One harness, model and error code fails repeatedly; failures within 10 seconds count once | 3 | Pause launches for that key | New |
| Test integrity | The diff deletes or skips a test, or removes assertions | Any | Hard stop for the task; cannot be approved away | New |
| Permission denials | A worker is denied in consecutive rounds | 2 rounds | Park the task | New |
| Crashes and timeouts | A worker crashes or times out | Counts toward the fix cap | Park at the cap | New |
| Mass-failure check | Five or more workers and over half look dead in one pass | n/a | Treat as a failed probe, not as death | New |

Notes:

- **Progress is measured against the attempt's base commit,** using a tree hash. A dirty tree alone is not progress.
- **A crash retries; a quota or sign-in error does not.** Errors are classified before a retry is counted.
- **A timeout that changed files** is treated as a round with progress, and its orphan processes are reaped.

---

## 6. Isolation and prompts

- **Container first.** With a container runtime installed, each worker runs in a container.
- **Worktree fallback.** Without one, a worker runs in a worktree with a command allowlist. Pitloop never runs a worker with all permissions bypassed in your own checkout.
- **No prompts, ever.** An unattended worker has its input closed. Anything that would need a prompt parks the task.
- **Hooks are scoped.** A hook Pitloop installs does nothing outside a Pitloop run.
- **The hook set is frozen.** Its hash is in the envelope. A task can edit hook files in its worktree; a changed hash stops the run before any changed hook executes.

---

## 7. Decisions while you are away

The decision log already exists.

| Kind | What happens |
|---|---|
| Reversible and not production | Pitloop takes the recommended default on the isolated branch, records the decision and a one-command undo, and continues. |
| Irreversible | That branch parks. The brief shows two options and a recommendation. |

Never decided for you, whatever the envelope says: a merge to main, a deploy, new spend, credentials, a message to anyone outside, and any security boundary.

---

## 8. Gate rules for unattended runs

These harden the existing gate. They apply to attended runs too once built.

- **Review rules come from the base commit.** The critic loads `REVIEW.md`, and any `REVIEW.md` in a touched subfolder, from the envelope's base commit. A task branch cannot weaken the rules that judge it.
- **Checks and protected paths come from the base commit too.** If they cannot be read, the run stops before any worker starts.
- **The critic is pinned and different.** Its profile is fixed for the run. Pitloop compares the vendor of the author and the critic from the launch records and refuses a match. If the critic is unavailable, the task parks; it never falls back to the author's vendor.
- **The critic proves its coverage.** It lists the files it examined. Pitloop compares that list with the diff by machine. Output that cannot be parsed is a failed review, never a pass.
- **Findings are structured.** Each has a severity and an action: fix, ask the human, or no action. An "ask" finding parks the task and uses no round.
- **One message per round.** All open findings go to the worker together. Findings already fixed at the current head are dropped first.
- **Receipts follow the code without rebase thrash.** Each receipt records both `head_sha` and the task diff's `git patch-id --stable`. If the task's `patch-id` changes (any post-review edit or conflicted rebase), the receipt is invalidated and Stage 1 + Stage 2 re-run. If a **clean, zero-conflict rebase** onto `wave/<goal>` keeps the exact same `patch-id` and touches no files overlapping upstream commits since `base_sha`, the Stage 2 critic approval carries forward (0 duplicate critic tokens) and the wave merge queue runs the deterministic test suite once on the integrated wave tree.
- **Anti-spaghetti & anti-bloat review rules.** Base `REVIEW.md` suppresses Round 2 nits, requires concrete `file:line` proof for every blocker, flags band-aid `if` guards masking missing boundary invariants, and warns on brittle change-detector tests (global count pins, private-helper mocks, per-ticket append-only test files).
- **An override is recorded.** Any approval over a failing check carries a written reason in the receipt.
- **Two test tiers.** A fast command runs inside the fix loop. The full suite runs at the wave merge queue.

---

## 9. The morning

`pitloop catchup` already renders a three-bucket brief. The loop feeds it.

1. **Verified and merged on the wave branch.** Ready for one batch merge to main.
2. **Decided while you were away.** Each with its one-command undo.
3. **Needs you.** Irreversible decisions and tripped breakers, each with a reason code.

The brief is computed from the ledger. No status is stored separately, so it cannot drift from the facts.

---

## 10. Commands

```bash
pitloop loop start --goal goal.toml --spend <cap> [--hours 6]
pitloop status --watch        # live view in any terminal
pitloop loop stop             # stop cleanly; park what is in flight
pitloop catchup               # the morning brief
pitloop decision undo --id N  # revert one decision made while away
```

---

## 11. What exists and what is new

| Part | Built in `ocx` | New |
|---|---|---|
| Goals and graph | `goal`, `graph`, file-scope overlap check | Envelope record, envelope checks, pinned limits |
| Execution | Worktree per task, container backend, headless runner | Loop driver, allowlist mode, worker-id guards |
| Gate | Checks, different-vendor critic, 2-round autofix, receipts | `REVIEW.md` from base, coverage check, finding actions, receipt ancestry, test tiers |
| Limits | Per-task token and cost budget, 2-round cap | Goal spend, wall clock, failure streak, no-progress, same-error, test integrity |
| Merging | Wave merge queue with rollback | Nothing new |
| Decisions | Reversible decisions with undo, escalations with options | The never-decided list enforced in code |
| Morning | `catchup` brief | Reason codes, breaker report |

---

## 12. How it is tested

- A **fake agent** binary with queued responses, exit codes and side effects. The real loop runs against it as a subprocess.
- An **injected clock**, so hour limits and cooldowns are tested without waiting.
- **One test per breaker** that trips it, and one that proves it resets.
- A **live end-to-end run** on a small public task set before release.

---

## 13. Limits and trade-offs

- **A fresh worker loses warm context.** It costs some tokens per task. It avoids context rot, session-resume faults and prompt-paste faults.
- **The worktree fallback has no port slots yet.** Tasks that start servers can collide until the provisioner ships in v1.2. Containers do not have this problem.
- **Unattended launch differs per harness.** Trust and permission dialogs change with CLI releases. Each harness needs a dated probe, and the container path is preferred.
- **The test-integrity guard is new work.** The source study found no tool that enforces it in code; the tools studied state it only as a prompt rule.

---

## 14. Sources

- `research/2026-12-04-unattended-loop-brief.md` — the design brief this pillar started from.
- `research/2026-12-04-source-study.md` — a source reading of eight open-source projects, with file references.
