# Source study · eight open-source projects · 2026-12-04

**Method.** Shallow clones read on 2026-12-04 by four reading agents, two projects each. Source and docs were read; nothing was built, installed or run. Agent-instruction files in the clones were renamed first so no session loaded them. Each point below was reported as read in the code or docs at the cited path, unless marked *inferred*. Line numbers refer to the default branch on that day and will drift.

**Licences.** ralph-claude-code, ralph, firstmate, no-mistakes, roborev and rulesync are MIT. worktrunk is MIT or Apache-2.0. agent-orchestrator is Apache-2.0. Pitloop takes ideas only; none of the code is in Python.

---

## 1. Loop tools

### frankbria/ralph-claude-code (9.7k stars)
- **Three-state breaker** with a persisted state file and a cooldown: 3 no-progress loops, 5 same-error loops, 2 permission-denial loops, 30-minute cooldown (`lib/circuit_breaker.sh:10-27, 78-125`). *Adopted in doc 05, section 5.*
- **Progress from the loop's start commit,** counting commits, staged and unstaged files (`ralph_loop.sh:1893, 2380-2410`). Without the start commit, committing every loop looked like no progress (issue 141).
- **Quota detection order:** timeout exit code first, then a structured rate-limit event, then text on the last 30 lines with tool output filtered out (`ralph_loop.sh:2450-2562`). *Adopted in doc 03, section 3.4.*
- **Process-tree kill:** list descendants before signalling, deepest first, then force (`ralph_loop.sh:2628-2729`).
- **Repo config is parsed as data, never sourced** (`lib/ralphrc.sh:1-60`). Committed state files were an injection route (issue 371). *Adopted in doc 02.*
- **To avoid:** the "same error" counter never compares errors; the real comparison function is called only from tests (`ralph_loop.sh:2412-2433`, `lib/response_analyzer.sh:1073`). Hard failures bypass the breaker and retry forever (`ralph_loop.sh:2564, 3184`). A model's "complete" resets the counter. There is no total-loop, wall-clock or spend cap. A leaked Stop hook logged 885 events outside any loop (issue 263). Session resume, on by default, caused endless retries and a hijacked live session (issues 227, 151).

### snarktank/ralph (22.4k stars)
- **A fresh process per iteration;** memory is git plus two files (`ralph.sh:84-96`).
- **A story file** with acceptance criteria and a pass flag; a story must fit one context window (`skills/ralph/SKILL.md:46-63`). *Adopted as the envelope check in doc 05, section 3.*
- **To avoid:** completion is a text match on model output (`ralph.sh:99`). Agent failures are swallowed (`ralph.sh:92-95`). The agent sets its own pass flag. No timeout; orphan processes survive (issue 79).

---

## 2. Supervision and gate

### kunchenguid/firstmate
- **A wake is absorbed only on positive evidence of work;** anything not provably working is surfaced (`bin/fm-watch.sh:420-435`).
- **Stuck-worker ladder** with a count and an optional cap. The cap is off by default, and the authors record 226 and 203 repeated alarms on two finished lanes (`docs/architecture.md:58`). *Pitloop caps every ladder by default.*
- **Evidence before calling a worker stuck:** its own pause line, a hold, a bounded walk for files newer than the quiet window (depth 6, 10 seconds), then a dead-process check reported once per agent incarnation (`bin/fm-classify-lib.sh:3011-3025`). *Adopted in doc 03, section 3.6.*
- **Away record** written at once, one shared counter for the cap and its enforcement, a lock held across the authority read and the action, and irreversible actions never pre-authorised (`bin/fm-afk-contract.sh:44-163`).
- **Blocking hooks have a numeric budget and a loud fail-open** (`docs/turnend-guard.md:434-464`).
- **Workspace trust is written before launch,** because a bypass flag does not skip the trust dialog in an interactive pane (`bin/fm-claude-trust.sh:22-60`). It depends on private config formats.
- **Quota facts are read by one tool and chosen by a separate pure function** (`bin/fm-quota-choose.sh:50-60`).
- **Memory tiers with decay:** pinned, aging at 30 days, perishable at 7 days with a named expiry (`skills/stow/SKILL.md:111-142`). *Adopted in doc 03, section 4.3.*
- **To avoid:** inference from rendered pane text, and a very large surface of default-off switches.

### kunchenguid/no-mistakes
- **Gate config is read from the default branch,** at the commit a fresh fetch resolved; a failed read aborts before any agent starts (`docs/src/content/docs/reference/repo-config.md:26-37`). *Adopted in doc 05, section 8.*
- **Findings carry a severity and an action** (auto-fix, ask-user, no-op); "ask" findings park the step and use no attempt (`internal/types/findings.go:10-25`).
- **The fix-round limit is stored on the step row at start** and exhaustion parks even under auto-approve (`internal/pipeline/review_round_limit.go:27-68`). Its default is unlimited.
- **No progress means the finding count did not fall** (`internal/pipeline/findings.go:271-292`).
- **The reviewer profile is pinned per run and fails closed** when missing (`docs global-config.md:315-380`). The reviewer is **not** forced to differ from the author.
- **Review coverage is checked:** a clean review counts only if the reviewed paths cover the reviewable set; unreadable output is never a pass (`pipeline-steps.md:118-120`).
- **A repair is published without a new review only when the reviewed commit is an ancestor of the new head.** A repair agent once reset the branch and the run reported success while a reviewed commit was lost (`repo-config.md:1012-1044`).
- **An attestation comment** bound to the head commit records each step, with an explicit reason for any override (`pipeline-steps.md:361-391`).
- **Crash retry is narrow:** only a process exit or timeout qualifies; quota and sign-in errors never retry (`internal/pipeline/agent_crash_retry.go:20-60`).
- **Not found:** a code-level guard against deleted or skipped tests. Test integrity is a prompt rule only (`internal/testguidance/guidance.go`; not the whole tree was searched).

---

## 3. Review loops and routing

### kenn-io/roborev
- **SQLite writer discipline:** one in-process write gate, `BEGIN IMMEDIATE` on a dedicated connection, a 30-second busy timeout, bounded retry, and a read-only check before a claim (`internal/storage/sqlite_write_gate.go:14-41`, `sqlite_tx.go:9-38`, `jobs.go:647-675`). A connection is discarded after a failed begin or rollback. *Adopted in doc 03, ledger invariants.*
- **Claims are one atomic update,** and every later change is guarded by the worker id (`jobs.go:749-753, 2036-2044`).
- **Retry ladder by error class,** with cooldowns per agent (`internal/daemon/worker.go:2306-2418`). Cooldowns are in memory and lost on restart.
- **Stall detector:** three failing rounds on the same files, or a non-falling count of serious findings. It is advisory by default (`cmd/roborev/refine_stall.go:21-97`). A real 17-round non-converging loop is on record (issue 1002).
- **Review guidelines load from the default branch only,** to stop a branch editing its own rules (`internal/prompt/prompt.go:1316-1327`).
- **Reminders carry ids, not review text,** with a disposition per finding and a suppress switch for its own child agents (`docs/agent-hook.md`).
- **To avoid:** hooks that drop work silently when the daemon is slow (issue 1746); a restart that requeues work without counting the attempt (`internal/storage/db.go:2388-2396`, *inferred*); commit-keyed records going stale after a rebase (issue 1604).

### OrchestratorInc/agent-orchestrator
- **Feedback routing with de-duplication by signature,** stored per pull request and persisted after sending (`backend/internal/lifecycle/reactions.go:70-76, 1203-1234`).
- **Different caps per signal:** review nudges stop at 3; CI and merge-conflict nudges are unlimited (`reactions.go:19, 243, 329`). *Pitloop keeps a hard cap on every signal.*
- **Guarded delivery:** never type into a session that is showing a permission dialog (`sessionguard/guard.go:43-162`).
- **Status is derived, never stored** (`docs/architecture.md:1422-1425`, `backend/pkg/contract/kanban.go:96-295`). *Adopted for the morning brief.*
- **Every active state has a timer,** and time while the machine slept is not counted (`backend/internal/review/run_lifecycle.go:16-50`). Failure reasons are a fixed list with a retryable flag.
- **Breaker against misread mass failure:** five or more dead and over half of probes dead means a failed probe, not death (`observe/reaper/reaper.go:20-34`). **Same-error launch breaker** keyed on the launch configuration, with failures inside 10 seconds counted once (`service/session/auto_spawn_breaker.go:19-56`).
- **Adapter interface:** a small required core plus optional capability interfaces; hook merges keep unknown keys; written files carry an ownership marker and uninstall removes only those (`backend/internal/ports/agent.go:226-252`, `adapters/agent/hookutil/hookutil.go:19-110`).
- **To avoid:** one message per review comment caused 8 review runs in 28 minutes (issue 6830); a de-duplication key that never re-arms lost a second conflict notice (issue 6104); idle sessions that refused all input had to be killed and replaced (issue 9558).

---

## 4. Adoption and worktrees

### dyoshikawa/rulesync
- **Managed text between markers** keeps hand-written text, but only as an option; by default the tool owns the whole root file (`docs/guide/global-mode.md:81-110`). *Pitloop fences by default.*
- **Shared settings files are merged into, never owned,** and an unparsable file is not overwritten (`src/lib/import.ts:319-325`).
- **A delete sweep with no ownership record** removes other installers' files (`docs/guide/global-mode.md:118-125`). *Pitloop records each written path and hash.*
- **The exclude path comes from git itself,** so it works in linked worktrees (`src/lib/gitignore.ts:23-37`).
- **Importing copies rules into a new store and leaves the originals as stale duplicates;** the tool only warns (`src/lib/import.ts:65-79`). *This changed Pitloop's adoption design: existing files stay the source.*

### max-sixty/worktrunk
- **Removal pipeline:** refuse a locked worktree, stop on a dirty one, keep a backup ref on force, then remove (`src/git/remove.rs:1-57`).
- **Hook commands are chosen once at approval and never re-read,** because a merge can rewrite the hook config (`src/commands/hook_plan.rs:1-44`). *Adopted as the hook-set hash in doc 05.*
- **Prune has a one-day age guard,** and merged state is checked cheapest first, ending with a patch comparison for squash merges (`src/cli/step.rs:633-637`, `src/git/mod.rs:160-221`).
- **Ignored files are copied into a new worktree** only when listed, using copy-on-write and keeping file times (`src/commands/step/copy_ignored.rs:40-118`).
- **To avoid:** ports from a bare hash with no lease and no probe (`src/config/expansion.rs:586-590`).

---

## 5. What the study changed in Pitloop's design

1. Adoption no longer copies your rules into the profile by default. Your files stay the source.
2. The landscape claim "no stated round cap or receipt" was wrong in part and is corrected in doc 01.
3. A different-vendor critic is enforced in code, because no project studied enforces it.
4. A deleted-or-skipped-test guard is new work with no prior art found.
5. Every escalation ladder is capped by default.
6. Receipts are checked for ancestry and die on a rebase.
7. Breaker and cooldown state is persisted, because two projects lose it on restart.

## 6. Not verified

- Two firstmate scripts for spend and budget warnings were not read.
- Parts of roborev's prompt trimming and its finding compaction were not read.
- Several issues were seen by title only; those are not cited above as evidence.
