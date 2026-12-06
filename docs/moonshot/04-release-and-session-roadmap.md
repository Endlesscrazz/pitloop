# 04 · Release Plan, Sessions and Decisions

> **Status:** Redline v5, 2026-12-06 · **Approach:** ship a small, solid v1.0 in public, then build the rest of the moonshot in the open.

---

## 1. Decisions

### Closed on 2026-12-04

| # | Decision | Ruling |
|---|---|---|
| 1 | Ownership and right to publish | Confirmed by the author |
| 2 | Goal order | Resume and interview project first; open-source project with real users long term |
| 3 | Vision scope | Keep the full moonshot. A crowded market is not a reason to narrow it. |
| 4 | Default topology | Flat. The author's hierarchy ships as an example profile. The tool adapts to existing setups. |
| 5 | CLI name change | Keep an `ocx2` alias until the live pilot ends |
| 6 | Repository | A fresh repo from a clean snapshot, not the existing history |
| 7 | Metric baseline | The author's own ledger, published as totals only |
| 8 | License | MIT (already in the repo) |
| 9 | Name "Gimbal" | Rejected: taken on PyPI, npm and crates.io |
| 10 | Final name | **Pitloop**, CLI `pitloop`. Finalized by the author on 2026-12-04. Free on PyPI, npm, crates.io and Homebrew; no GitHub repo, user or org by that name. The US trademark register was read on 2026-12-05: no PITLOOP mark, live or dead. `pitloop.com` is taken; `pitloop.dev` is free. See `research/2026-12-04-name-probe-pitloop.md`. |
| 11 | v1.0 runner | Headless-first with `pitloop status --watch`. The `tmux` runner ships in v1.2. |
| 12 | Early public showcase | A public v0.9 is tagged after S2. |
| 13 | Name "Loopdeck" | Approved, then replaced the same day. It is one letter from LOUPEDECK, a registered US word mark for hardware and software. |
| 14 | Unattended loop | A native seventh pillar, not a separate skill. Design in doc 05. |
| 15 | Unattended isolation | A container when a runtime is installed; otherwise a worktree with a command allowlist. |
| 16 | Unattended merge target | A wave branch only. Never main. |
| 17 | Unattended default limits | Six hours, two fix rounds per task, pause after three failed tasks in a row. The spend cap has no default and is set at launch. |
| 18 | Unattended loop release | v1.1. Topology, self-repair, learning and ecosystem each move one release later. |

### Closed on 2026-12-06

| # | Decision | Ruling |
|---|---|---|
| 19 | Adoption default | Existing rule files stay the source. Pitloop adds a fenced block and copies nothing unless asked. Built and dry-run verified (`a945b77`). |
| 20 | Control plane interface | Headless CLI control plane driven by interactive planners. The human talks to planners, not to Pitloop directly. |
| 21 | Dogfood and CLI cutover | Run personal workflow dogfood against the S0 baseline first. Keep a dual-alias `pitloop` + `ocx2` transition and retire `ocx2` after 1 clean working week. |
| 22 | Core routing primitives | Hot-swappable `models.toml`, universal `<15ms` `skill-match`, and cross-harness `delegate-run` are core control-plane primitives (`82c1f58`). |
| 23 | Isolation and status mod | Multi-context profile isolation (`contexts/{work,personal}.toml`) plus optional two-tier `pitloop-mod` (Master always-on goal progress strip + Project Planner auto-appear/auto-clear alerts; Executor hidden; `bec7990`). |

### Open

| # | Decision | Note |
|---|---|---|
| B | The 10x target wording | Proposed in doc 01; now anchored to the captured anonymized S0 baseline (`2b63a4c`: `63` tasks, `33.3%` R3+ review churn, `5.8%` cheap subagent share, `56.5k` Turn-1 median). Finalize wording after the post-cutover dogfood week. |

---

## 2. Release horizons

| Release | Theme | What a user gets |
|---|---|---|
| **v0.9 · Public showcase** | Merged core under the new name, clean README, baseline numbers | A public repo to read and link to. It runs verified tasks headless. Adopt-first `init` is not in yet, and the README says so. |
| **v1.0 · Public launch** | Adopt-first `init`, portable profile, headless-first first run with `pitloop status --watch`, packaging; macOS and Linux | Install, adopt your current setup, run verified tasks across Claude Code, Codex and Gemini CLI, and carry the profile to a second machine |
| **v1.1 · Unattended loop** | Goal envelope, loop driver, circuit breakers, `REVIEW.md` from the base commit, test-integrity guard, morning brief | Approve one goal in the evening; read one brief and do one merge in the morning. Nothing reaches main without you. |
| **v1.2 · Topology and runners** | Topology as data, example profiles, `tmux` runner, worktree provisioner and port slots | Your own hierarchy if you want one; a pane runner for people without Herdr; parallel tasks stop failing on env and ports |
| **v1.3 · Self-repair and Windows** | `doctor --fix`, watchdog, headless failover, lockfile merge, Windows with WSL2 | Tasks recover from locks, stalls and rate limits; same experience on three systems |
| **v1.4 · Self-learning** | `learn` miner, approval queue, check decay, rule review, routing report | The setup gets measurably better each week |
| **v1.5 · Open ecosystem** | TOML harness manifests, profile gallery, optional local dashboard | Any CLI agent plugs in without Python changes |
| **H2 and H3** | Team profiles; opt-in shared learning | See doc 01, section 9 |

---

## 3. Session plan

**Sizing rule.** One theme per session. Phase 7 took 25 review rounds, so the first draft's ten sessions were too large; the plan now has eighteen, S0 to S17. A session that passes five review rounds is split.

### v0.9 · Public showcase, then v1.0 · Public launch

S0 to S2 and the showcase tag make v0.9. S3 to S5 make v1.0.

- **S0 · Baseline capture — Done (`2b63a4c`)**
  - Anonymized baseline captured before the cutover: `63` tasks, `33.3%` R3+ review churn, `5.8%` cheap subagent share, `56.5k` Turn-1 median.
  - **Remaining:** freeze the small public benchmark task set ahead of v1.0.
- **S1 · Merge and freeze — Done on `main` (`c3e2dd3` + `368f411`)**
  - Merged core lines cleanly into `main`; added explicit `PRAGMA busy_timeout=5000` in `schema.py`, `clean --into <wave>`, `--dry-run` parity and the `pool` mapping fix (`368f411`).
  - **Remaining:** multi-writer concurrency stress test and hermetic-home test enforcement ahead of v0.9.
- **S3/S4 core · Adopt-first profile engine, routing primitives and status rollup — Done on branches (`a945b77`, `82c1f58`, `bec7990`)**
  - Adopt-first `profile init/sync/status/eject` (dry-run default, fenced blocks, ownership manifest, SHA-256 backups, byte-exact eject; `a945b77`).
  - Hot-swappable `models.toml` with fail-closed validation, `<15ms` zero-LLM `skill-match` and cross-harness `delegate-run` (`82c1f58`).
  - Rollback-safe `goals` rollup (`state.json` + CLI) and optional two-tier `pitloop-mod` (`bec7990`).
  - **Remaining (Plan 5/6):** harness rule-loading live probe, `init --from <git-url>` clone bootstrap, and `pitloop status --watch`.
- **S2 · De-personalise, rename and dogfood cutover — Next (Plan 5/6)**
  - Merge Plans 1–4 branches, move remaining personal layout names into configuration, and enable the dual-alias `pitloop` + `ocx2` transition.
  - Dogfood on the author's personal workflow for 1 clean working week before retiring `ocx2` (Decision 21).
  - **Exit gate:** a scan finds no personal paths or layout names in the tree; both CLI names pass the suites; `profile eject` restores pre-apply SHA-256 hashes byte-for-byte.
- **v0.9 showcase tag, after S2**
  - Repeat the US trademark query on the day of the tag. Fresh repo from a clean snapshot. README that states plainly what works today and what is planned. Baseline numbers with method.
  - **Exit gate:** a fresh clone of the public repo passes both suites, and a scan finds no personal or employer strings in the tree or its history.
- **S5 · Package, document, launch**
  - PyPI and Homebrew tap on the public repo from v0.9. CI on macOS and Ubuntu. README with a one-screen graphic, quickstart, architecture page (`pitloop-profile-architecture.html`), the vision page as the deep-dive, baseline numbers with method.
  - **Exit gate:** a clean-machine install and `init` complete inside the stated time, harness install and sign-in excluded.

### v1.1 · Unattended loop

Design in doc 05. Much of the base is built, so these sessions add the envelope, the limits and the driver.

- **S6 · Envelope and breakers**
  - Goal envelope record with pinned limits and envelope checks. Goal spend cap, wall-clock limit that ignores machine sleep, failure streak, no-progress and same-error breakers. All state in the ledger, keyed by attempt.
  - Built against a fake agent and an injected clock from the first commit.
  - **Exit gate:** one test trips each breaker and one proves each reset; a simulated clock run stops at the hour limit.
- **S7 · Gate rules for unattended runs**
  - `REVIEW.md` and checks read from the base commit. Critic profile pinned, different vendor enforced, coverage list checked by machine. Finding actions. Receipt ancestry check. Fast and full test tiers. The test-integrity guard.
  - **Exit gate:** a task branch that edits `REVIEW.md` is still judged by the base copy; a diff that deletes a test is stopped; a rebased branch loses its receipt.
- **S8 · Loop driver and morning brief**
  - `pitloop loop start` and `loop stop`. Fresh worker per task, container first with the allowlist fallback, worker-id guards, the never-decided list, reason codes in `catchup`.
  - **Exit gate:** a live unattended run on a small public task set finishes on a wave branch, with one parked task that does not stop the others, and the brief matches the ledger. Main is untouched.

### v1.2 · Topology and runners

- **S9 · Topology as data.** `topology.toml`, `flat` and `pair` presets, the author's fleet as an example profile. **Exit gate:** the same task runs under flat and under the example fleet with no code change.
- **S10 · `tmux` runner and headless parity.** **Exit gate:** a two-level run on `tmux` and headless that executes, verifies and cleans up.
- **S11 · Worktree provisioner and port slots.** **Exit gate:** two worktrees run test servers at once with no port collision.

### v1.3 · Self-repair and Windows

- **S12 · `doctor --fix` and watchdog.** **Exit gate:** a simulated stale lock, orphan worktree and looping task each recover inside bounds.
- **S13 · Headless failover and lockfile merge.** **Exit gate:** a simulated rate-limit exit resumes on the next harness; two manifest edits merge with a regenerated lockfile.
- **S14 · Windows.** Process-tree control without POSIX process groups, shell-free hooks, Windows Terminal runner, CI on Windows. **Exit gate:** full suite passes on all three systems.

### v1.4 · Self-learning

- **S15 · Miner and approval queue.** **Exit gate:** two injected matching failures produce one proposal that compiles to every harness on approval.
- **S16 · Check decay, rule review and routing report.** **Exit gate:** with a simulated clock, an idle check is offered for archive, a rule reaches review with its evidence, and the report recommends the cheaper passing harness from a fixture ledger.

### v1.5 · Open ecosystem

- **S17 · TOML harness manifests and profile gallery.** **Exit gate:** a mock CLI added by TOML alone completes cut, run, verify and clean with no Python change.

---

## 4. Pilot safety

- The live pilot runs from the current main line. No session changes that line until the pilot ends.
- All work happens on branches and worktrees. The merge in S1 lands on a release branch first.
- The `ocx2` command keeps working through the rename.

---

## 5. Risks

| Risk | Effect | Response |
|---|---|---|
| Vendors ship native worktrees, background agents and sync | Parts of pillars 1 and 2 become commodity | Lean on the cross-vendor parts: the gate, the ledger and learning |
| Harness formats change often | Sync and failover signatures break | Dated probes per vendor fact; `doctor` reports drift |
| Scope is large for one maintainer | Releases slip | Each release is useful alone; kill signals in doc 01 |
| One user's baseline is weak evidence | Claims are doubted | Publish the method and a rerunnable benchmark |
| The reviewer blocks good changes | Users switch the gate off | Publish reviewer scores; tune or drop per the kill signals |
| An unattended run loops or burns tokens | Lost money and trust | Hard limits in code, each with a test that trips it; a required spend cap; a wave branch only |
| A harness update changes its trust or permission dialogs | Unattended launch stalls | A dated probe per harness; the container path first; a stalled launch parks, it does not wait |
| A name conflict appears late | A forced rename after launch | The US register was read on 2026-12-05 and is clear; repeat the query on the day of the v0.9 tag. Near names: "Pitchloop", a hackathon project; "Pit", an AI startup; FITLOOP and HITLOOP, registered US marks for other goods. `pitloop.com` belongs to an unknown owner. |
