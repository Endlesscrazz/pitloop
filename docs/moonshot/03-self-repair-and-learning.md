# 03 · Self-Repair and Self-Learning

> **Status:** Redline v5, 2026-12-06 · **Principle:** infrastructure heals automatically inside bounds; behaviour changes only with your approval.

---

## 1. The safety split

| Mode | Scope | Approval |
|---|---|---|
| **Self-repair** (automatic, bounded) | Mechanical and reversible failures: env files, ports, locks, retries, failover, cleanup | None. Every loop has a hard cap. |
| **Self-learning** (proposed, audited) | Rules, checks, routing defaults, pruning | Yes. One key per proposal. |

This split prevents the two classic failures of self-modifying tools: silent prompt drift and runaway loops.

---

## 2. The measured loop

```text
run task → ledger records cost, checks, findings, fix rounds, overrides
        → miner finds failures that repeat
        → proposal: a check first, a rule second
        → you approve, edit or dismiss
        → sync compiles it to every harness
        → ledger measures whether it helped
```

Each step reads or writes the local SQLite ledger. Nothing leaves the machine.

### Ledger invariants

Parallel worktrees mean parallel writers: hooks, tasks and the status view all touch one database.

| Invariant | State in the code (checked 2026-12-06) |
|---|---|
| Write-ahead logging | **Built.** The schema script sets `PRAGMA journal_mode = WAL` on every open. |
| Busy timeout of at least 5 seconds | **Built.** `PRAGMA busy_timeout = 5000` is set explicitly in `schema.py` on every open. |
| State changes in immediate transactions | **Built** in the task state machine. |
| Bounded retry on a locked write | New. |
| A test with many concurrent writers | New. |
| One in-process write lock, and one connection per write transaction | New. |
| A connection is discarded after a failed begin or rollback | New. |
| A read-only check before a claim, so idle polling takes no write lock | New. |
| Every state change is guarded by the owning worker id | New. |
| Breaker and cooldown state is stored, not held in memory | New. |

Both `journal_mode = WAL` and `busy_timeout = 5000` are now explicit in `schema.py`. The remaining invariants land ahead of the unattended loop.

---

## 3. Self-repair

| # | Capability | Bound | Status |
|---|---|---|---|
| 3.1 | Worktree provisioner | Runs once per worktree | New |
| 3.2 | `doctor --fix` | Repairs only what a dead process owns | Part-built |
| 3.3 | Verify, critic, autofix loop | 2 rounds, then escalate | Built |
| 3.4 | Rate-limit failover | One hop per task per hour | New |
| 3.5 | Lockfile-safe merge queue | Regenerate, never hand-edit | New (queue is built) |
| 3.6 | Stuck-agent watchdog | Pause, never kill | New |

### 3.1 Worktree provisioner (`worktree.toml`)

- **Env files:** links or copies declared local files into each new worktree.
- **Dependencies:** copy-on-write clones on macOS, the `uv` cache for Python, hardlink stores for Node.
- **Port slots:** each active worktree gets a slot. The tool exports `PITLOOP_PORT_OFFSET` and templated ports. Parallel test servers do not collide. The start slot comes from a stable hash of the worktree path. The allocator probes forward to a free port and records a lease in the ledger.
- **Safe removal:** Pitloop refuses a locked worktree, stops on uncommitted work, keeps a backup ref when forced, and never prunes a worktree younger than one day. Merged state is checked cheapest first and covers squash merges.

### 3.2 `doctor --fix`

- Clears a stale `.git/index.lock` only when the owning process is dead.
- Prunes orphaned worktrees and dead pane references.
- Re-syncs drifted harness configs and checks sign-in state.
- Flags large caches and stale unmerged branches. It does not delete them.

### 3.3 Verify, critic, autofix (built)

- Deterministic checks run first: tests, lint, scope, and a secret scan over the branch diff only.
- A critic from a different model family reviews the diff. It fails closed when the diff is truncated.
- Only blockers trigger another round. Notes never do.
- After round 2 the task escalates to the human with the exact logs.
- Each verified task gets a receipt pinned to the commit SHA.
- Stricter rules for review instructions, critic coverage and receipts are in doc 05, section 8.

### 3.4 Rate-limit failover

- **Headless first.** A headless run exits with a status and stderr that we can match. This ships first.
- **Interactive panes later.** An interactive CLI does not exit on a rate limit. Detection needs the runner to read pane text. That is a separate, later step.
- On a match: checkpoint the branch and task state, then resume on the next harness in `[failover].order` with a short handoff note.
- Each vendor signature is a dated probe in the repo. Signatures change.
- **Errors are classified first.** A crash or timeout may retry. A quota or sign-in error never retries; it fails over or parks.
- **Detection order:** a timeout exit code, then a structured rate-limit event, then text on the last lines of output with tool output filtered out.
- **Wait until the stated reset time,** not a fixed interval. Cooldowns are stored in the ledger so a restart keeps them.
- **Quota facts and the choice are separate.** One step reads the facts; a pure function picks the next harness and records why.

### 3.5 Lockfile-safe merge queue

When two tasks change a manifest, the queue merges the manifest and regenerates the lockfile with the package manager. No model edits a lockfile by hand.

### 3.6 Stuck-agent watchdog

Flags a task that repeats the same error or makes no file or tool progress inside a set window. It captures the last 20 log lines and pauses the pane.

- **Evidence before a verdict.** Pitloop checks, in order: a declared wait, a ledger heartbeat, a bounded walk for files newer than the quiet window, then whether the process is alive. A failed check counts as no evidence, so the check cannot hide a real stall.
- **Not provably working means look.** A bare "turn ended" with no proof of work is surfaced.
- **Report and park first.** The watchdog never types into a session that shows a permission prompt. In an unattended run it may stop a worker, and then only the process group Pitloop started.
- **Every ladder is capped.** After the cap it reports once and goes quiet. One function resets it.

---

## 4. Self-learning (`pitloop learn`)

### 4.1 The miner

It reads the ledger and surfaces only patterns seen at least twice:

- **Repeated verify failure:** for example, tests failed three times in one repo because dependency sync was skipped. It drafts a setup hook.
- **Repeated critic blocker:** for example, a missing migration rollback flagged twice. It drafts a project check or rule.
- **Repeated human correction:** from explicit `pitloop note "..."` entries.

### 4.2 Escalation ladder, strongest fix first

1. **Boundary, type, or shared-helper invariant in code.** Fixes the root cause once at the boundary so callers cannot repeat the bug — eliminates scattered defensive `if` statements and costs zero prompt tokens.
2. **Deterministic check, lint rule, or worktree hook.** Enforced every time. Zero prompt tokens.
3. **Scoped `REVIEW.md` checklist item** (critic-only, or in the touched subdirectory's `REVIEW.md`). Costs zero executor Turn-1 context tokens.
4. **One-sentence project rule** (stored in SQLite and retrieved just-in-time).
5. **Global rule,** only when the pattern appears in two or more repos.

### 4.3 The review queue & just-in-time retrieval

`pitloop learn` opens a short queue:

- `[a]` Approve: record as a structured lesson in SQLite (or write to `checks/`, `REVIEW.md`, or `worktree.toml`), run `sync`, and optionally commit to the profile repo.
- `[e]` Edit the wording first.
- `[d]` Dismiss: the pattern does not come back.

Each approved item records a tier (`pinned`, `aging` reviewed at 90 days, or `perishable` with a named expiry) plus its target `repo`, `domain`, and `path_glob`. Learnings stay as ledger rows — never dumped wholesale into `AGENTS.md`. At `pitloop cut` / `pitloop route`, deterministic `<15ms` retrieval injects **at most 2–3 lessons** matching the task's touched paths or domain, so unrelated tasks pay zero tokens and Turn-1 context cannot bloat.

### 4.4 Pruning: checks and rules differ

A check and a prose rule give different evidence, so they are pruned differently.

| Kind | Evidence available | Pruning |
|---|---|---|
| **Deterministic check** | Every run and every catch is logged | No catch in 60 days: offered for one-key archive in `learn --prune` |
| **Prose rule** | None directly. A rule that works leaves no trace. | Never pruned by age alone. Each rule has a review date, 90 days by default. |

At a rule's review, the queue shows what evidence exists: critic findings that match the rule since approval, and the repos where it applied. You then keep it, retire it, or promote it to a check. Promotion is the preferred outcome, because a check can be measured.

### 4.5 Routing

Routing combines deterministic rules, hot-swappable model configuration and ledger evidence:

- **Hot-swappable `models.toml`:** tiers, effort presets, aliases, preferred and adversarial critics, and `allowed_subagent_families` load from `models.toml` with fail-closed validation, so model changes never need code edits.
- **`0..10` deterministic complexity scorer:** scores each task from static signals (scope, file count, risk flags) before picking a starting tier.
- **`route` and `<60%` UCB auto-escalation:** recommends a harness per project and risk tier with an exploration floor so no model is locked out by old data. When a tier's upper confidence bound drops below `60%`, `route` escalates to the next tier automatically.
- **Cross-harness `delegate-run`:** dispatches focused sub-tasks (`bulk-read`, `research`, `lens-review`, `visual-design`, `deep-synthesis`) to the best-fit harness family and logs every run to `delegation_events` in the ledger.
- **`calibrate`:** scores the critic on precision, false-block rate and agreement with real outcomes.

New in this release: a per-repo report that states the numbers and asks before any default changes.

```text
On api-service, codex/standard passed 9 of 10 tasks at 42% lower cost than claude/frontier.
Sample: 10 tasks each, same risk tier. Switch the default tier? [y/N]
```

The tool never switches a model silently, and it shows the sample size with every claim.

---

## 5. What we will measure about learning itself

- First-pass verify rate, before and after each approved check.
- Share of proposals approved, edited and dismissed. A high dismiss rate means the miner is noisy.
- Prompt size of compiled rules over time. Learning must not grow turn-one context without limit.
