# 01 · Moonshot Vision and USP

> **Status:** Redline v5, 2026-12-06 · **Name:** Pitloop (`pitloop` CLI) · **Built on:** the existing `ocx` core
> **License:** MIT · **Home:** a fresh personal open-source repository

---

## 1. The moonshot

A moonshot needs three things: a huge problem, a radical solution, and a breakthrough that makes the solution possible.

**Huge problem.** A developer who runs coding agents spends the day as a babysitter. They set up each machine and each tool by hand. They read every diff because they cannot trust the agent to check itself. They clean up worktrees, ports and lock files. Their context fills with logs and specs the agent did not need. They give the same correction again next week.

**Radical solution.** One agent setup that travels with you, checks its own work, repairs itself, learns from your corrections, and can run unattended inside hard limits. It adopts the setup you already have. It does not ask you to change tools or adopt someone else's workflow.

**Breakthrough.** A measured loop. A local ledger records every task: cost, checks, review findings, fix rounds and human overrides. The reviewer is scored against real outcomes. Failures that repeat become enforced checks, with your approval. The system improves from evidence, not from prompt tuning.

**The 10x target (proposed).** One developer runs ten verified tasks in parallel with the attention that one unverified task costs today. The measure is *human interventions per merged change*.

---

## 2. One-line pitch

**Your agent setup, on any machine and any harness: it checks its own work, repairs itself, and gets better every week.**

---

## 3. Seven pillars

Status labels: **Built** (on `main`, tested), **Built on branch** (tested on Plans 1–4 branches, awaiting merge), **Part-built**, **New**.

| # | Pillar | What it means | Status |
|---|---|---|---|
| 1 | **Adopt, do not replace** | `pitloop init` reads the rules, hooks, skills and worktrees you already have. It proposes changes and writes only on approval. No hierarchy is assumed. | Built on branch (`a945b77`: `profile init/sync/status/eject`, dry-run default, fenced blocks, ownership manifest, SHA-256 backups, byte-exact eject; `--adopt` on `main`) |
| 2 | **Portable profile** | One Git repo holds your rules, model tiers, optional topology and learned checks. A new machine runs `init --from <git-url>`. | Part-built (profile engine, `models.toml`, `guardrails.toml`, and isolated `contexts/{personal,work}.toml` built on branches `a945b77` and `82c1f58`; `init --from <git-url>` clone bootstrap is next) |
| 3 | **Verified merges** | Deterministic checks first, then a critic from a different model family, then at most two fix rounds, then a receipt pinned to the commit. | Built (on `main`; `clean --into <wave>`, `--dry-run` parity and `pool` mapping fix landed in `368f411`) |
| 4 | **Self-repair** | Environment files, ports, stale locks, dead panes and rate limits heal inside strict bounds. | Part-built (autofix, doctor, container reaper exist) |
| 5 | **Self-learning** | Repeated failures become proposed checks or rules. You approve each one with one key. | New (the ledger that feeds it is built, plus `delegation_events` on `82c1f58`) |
| 6 | **Measured and lean** | Specs and logs stay on disk; the agent gets a short pointer and a summary of at most ten lines. A token and cost ledger, a scored reviewer, and a public method for every number we claim. | Built (pointer prompts, disk-first `exec`, `bulk-read`, ledger, `calibrate`, `route`, S0 anonymized baseline `2b63a4c`; hot-swappable `models.toml`, `<15ms` zero-LLM `skill-match` and cross-harness `delegate-run` built on `82c1f58`; public benchmark is new) |
| 7 | **Runs unattended, inside limits** | You approve one goal. Pitloop runs the tasks on a wave branch with a fresh worker each, behind hard limits on time, spend, retries and stuck states. It never merges to main. You read one brief in the morning. See doc 05. | Part-built (goals, graph, wave merge queue, `clean --into <wave>`, autofix, per-task budgets, decision log and `catchup` on `main`; rollback-safe `goals` rollup + `state.json` + optional two-tier `pitloop-mod` built on `bec7990`; the envelope, loop driver and most breakers are new) |

Your own topology is a profile, not a product default. The author runs a three-level hierarchy (master planner, project planners, executors). It ships as an example profile. The default is flat.

---

## 4. Design principles

1. **Adopt first.** The first run changes nothing. It reports what it found and what it would do.
2. **Flat by default.** One session plus verified tasks. Hierarchy is opt-in data in `topology.toml`.
3. **Propose, never mutate silently.** Learning writes to your rules only after you approve.
4. **Bounded automation.** Every automatic loop has a hard cap and a clear escalation.
5. **Evidence over claims.** Every number has a method. Every vendor fact has a dated probe.
6. **Zero runtime dependencies.** Python standard library and SQLite only.
7. **Local first.** No account, no telemetry without opt-in.

---

## 5. Landscape (verified 2026-12-04)

The space is crowded. We do not claim to be alone in any single row. Star counts come from the GitHub API on 2026-12-04; see `research/2026-12-04-landscape-probe.md`. A source reading of eight of these projects is in `research/2026-12-04-source-study.md`.

| Space | Main projects | What they do well | What they leave open |
|---|---|---|---|
| Orchestration and worktrees | vibe-kanban (28.9k), Agent Orchestrator (15.5k), Trellis (15.2k), worktrunk (12.9k), firstmate (9.3k), claude-squad (8.9k) | Run many agents, isolate work, show a board | Each brings its own workflow. Setup does not travel between tools. |
| Cross-model review | Codex plugin for Claude Code (35.7k), PAL MCP (11.9k) | A second opinion on demand | Advisory. Nothing blocks a merge, and nobody scores the reviewer. |
| Review loops | no-mistakes (9.3k), Agent Orchestrator, roborev (1.8k), Trellis | Feed review findings back to the agent | Caps exist but default to unlimited, advisory or high. One records an attestation per head commit. None forces a different-vendor reviewer or scores the reviewer. |
| Unattended loops | ralph (22.4k), ralph-claude-code (9.7k) | A fresh agent run per iteration; simple to start | Completion rests on the model's own report. No wall-clock or spend cap. The same-error check is not wired in. |
| Rule and config sync | ruler (3.0k), rulesync (1.7k), bridle (443) | Compile rules to many tools | Rules only. No runtime, no verification, no learning. |
| Token ledgers | ccusage, tokscale, codeburn | Report spend | Spend is not tied to outcomes. |

**Where we differ.** Not in one feature. In the loop that joins them: the profile carries the rules, the gate enforces them, the ledger measures them, and learning feeds the profile. Vendors will not build the cross-vendor parts.

**What we borrow.** One AGENTS.md as the shared base. Fenced managed blocks from rulesync. Safe worktree removal from worktrunk. Writer discipline for SQLite from roborev. Gate config from the base branch, and receipt ancestry, from no-mistakes. The three-state breaker from ralph-claude-code.

---

## 6. What exists and what is new

Checked against the code on 2026-12-06: core merges (`c3e2dd3` + `368f411`) and the S0 anonymized baseline (`2b63a4c`) are on `main`, and Plans 1–4 are built and tested on branches (`a945b77`, `82c1f58`, `bec7990`) with zero runtime dependencies.

| Layer | Built (`main` + Plans 1–4 branches) | New |
|---|---|---|
| **Core engine** | SQLite ledger (`WAL` + explicit `busy_timeout=5000`) and state machine, DAG merge queue, verifier, opposite-family critic, 2-round autofix, budgets, OTLP traces, receipts, `clean --into <wave>` + `--dry-run` parity + `pool` mapping fix (`368f411`), S0 anonymized baseline (`2b63a4c`) | The `pitloop` CLI name with a dual-alias `ocx2` transition. The 3,200-line `cli.py` is split only when a change needs it; the split blocks no session. |
| **Token hygiene** | Pointer prompts, disk-first `exec` logs, `bulk-read`, model profiles, `clean --merged` and `clean --into <wave>` (`368f411`), `<15ms` zero-LLM `skill-match` and cross-harness `delegate-run` (`82c1f58`) | Default-on for every harness; savings report |
| **Harnesses** | Registry for Claude Code, Codex, Antigravity and Gemini CLI; `harness-sync`, `doctor`, `eval`, `calibrate`, `route`; hot-swappable `models.toml` with fail-closed validation and cross-harness `delegate-run` (`82c1f58`) | TOML manifests for any CLI; rate-limit failover |
| **Runners** | Herdr panes, plain subprocess, in-place, executor pool (`pool` mapping fix `368f411`), container; optional two-tier `pitloop-mod` (Master always-on goal progress strip, Project Planner auto-appear/auto-clear alerts, Executor hidden; `bec7990`) | `tmux` runner (none exists today); Windows Terminal later |
| **Adoption and portability** | `--adopt` for worktrees; adopt-first `profile init/sync/status/eject` with dry-run default, fenced blocks, ownership manifest, SHA-256 backups and byte-exact eject (`a945b77`); `models.toml` split (`82c1f58`) | `topology.toml`, `init --from <git>` clone bootstrap |
| **Self-repair** | `autofix`, basic `doctor`, container reaper | Worktree provisioner, port slots, `doctor --fix`, watchdog, lockfile merge |
| **Self-learning** | Ledger tables for verifications, critic reviews, decisions, token turns and `delegation_events` (`82c1f58`) | `learn` miner, approval queue, check decay, rule review |
| **Unattended loop** | `goal`, `graph`, wave merge queue with rollback, `clean --into <wave>` (`368f411`), `autofix`, per-task budgets, decision log, `catchup`; rollback-safe `goals` rollup (`state.json` + CLI) and `pitloop-mod` alerts (`bec7990`) | Goal envelope, loop driver, breakers, `REVIEW.md` from the base commit, test-integrity guard |
| **Distribution** | Local editable install | PyPI, Homebrew tap, CI on macOS and Linux, a one-screen README graphic, this vision page as the deep-dive; Windows packages in v1.3 |

Three items in the code are personal today and must become configuration: the executor pool tab labels, the role detection in the Claude Code mod, and the `~/.agents/` rule source path.

---

## 7. Non-goals

- **Not a new coding agent.** We wrap the CLIs developers already pay for.
- **Not a cloud service.** Local SQLite and your own Git repo.
- **Not a workflow to convert to.** We adapt to your setup.
- **Not silent prompt mutation.** Learning proposes; you approve.
- **Not unattended merges to main.** An unattended run stops at a wave branch.
- **Not a dependency stack.** Standard library and SQLite only.

---

## 8. Metrics

**North star:** human interventions per merged change. An intervention is a human override, a manual message to a running task, or an escalation after the fix cap.

| Metric | Source in the ledger | Target |
|---|---|---|
| Interventions per merged change | `task_events`, `decisions` | 10x lower than the baseline (proposed) |
| Tokens per verified merge | `token_turns` joined to `verifications` | Lower than raw CLI use on the same tasks |
| First-pass verify rate | `verifications` | Rising month on month |
| Reviewer precision and false-block rate | `calibrate` | Published, with the sample size |
| Leaked worktrees and stale locks after a merged wave | `doctor` | 0 |
| Verified merges per unattended run, and breaker trips by type | Loop records | Published per run |
| Clean-machine setup time | Timed script | Under 2 minutes, excluding harness install and sign-in |
| Cross-platform test pass rate | CI | 100% on each supported OS |

**Baseline method.** The first baseline is the author's own ledger from real daily use. We publish totals only: no project names, paths or prompts. It is one user's production data, so we label it that way. A small benchmark of public tasks ships beside it so anyone can rerun the numbers.

**Kill signals.** We stop or change course on a pillar when the evidence says so:

- The reviewer's false-block rate stays above its catch rate after two tuning passes.
- Learned checks do not raise the first-pass verify rate after 60 days of use.
- Adoption takes a new user longer than starting from an empty profile.

---

## 9. Horizons

| Horizon | Scope | State |
|---|---|---|
| **H1 · Personal control plane** | One developer, any machine, any harness. Releases v0.9 to v1.5 in doc 04. | Planned |
| **H2 · Team profiles** | A shared base profile that each engineer extends. Learned checks flow up by pull request. | Idea |
| **H3 · Shared learning** | Opt-in, anonymous patterns across users: which checks catch real defects, which model wins on which task type. | Idea, needs a privacy design first |
