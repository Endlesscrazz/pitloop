# Pitloop Backlog (Observed Edge Cases, Not Yet Scheduled)

Tracked enhancements observed during live multi-planner waves. See [PLAN.md](PLAN.md) for milestones.

Resolved in `v1.2.0` (details in [PLAN.md](PLAN.md)):
- **BL-01:** `verify` supports a denylist mode and recorded scope extensions.
- **BL-02:** `clean` tests merge ancestry against the fetched default branch.
- **BL-03:** `verify` pairs renamed tests so a rename is not read as a deletion.
- **BL-04:** `verify` measures scope from the merge base with the latest merged target branch.

| ID | Area | Issue & Proposed Behavior | Fail-Closed Invariant |
|---|---|---|---|
| **BL-05** | tests (`OCX_AUTO_MW`) | `tests/test_critic_gate_v2_e2e.py` and `tests/test_v12_planner_wakeup_and_wiring.py` set `OCX_AUTO_MW=0`, which no code reads. Now that Invisible Middleware is default-on, switch them to `PITLOOP_AUTO_MW=0` (or drop the line) so the intent matches behavior. | Kill switch `PITLOOP_AUTO_MW=0` must always disable all auto-middleware writes. |
| **BL-06** | `active_override` (multi-provider) | Design question (to take up after the first override packet): **should a multi-provider tool keep a stored model it can run?** Currently the override resolver rule drops a stored model on any cross-tool switch (giving the multi-provider tool its own default). | A tool must never receive a model incompatible with its capabilities or provider metadata. |
| **BL-07** | live-session quota detection | Detect quota errors in a live interactive session through hooks that the installed tools already provide, so launches outside the unattended loop can switch tools without a person marking them first. Before any implementation, capture and commit a probe artefact that records the real limit signal each tool emits. Scraping terminal pane text is refused. | Never guess quota exhaustion from terminal pane text or from output formats nobody has verified. Without a verified signal, take no automatic action. |
| **BL-08** | reviewer failover | Add customizable, profile-scoped automatic reviewer failover that always picks an opposite-vendor reviewer. Keep Pitloop code free of hardcoded reviewer providers, models, or orders. Read optional profile-level settings such as `defaults.failover_reviewers`. Always enforce opposite-vendor independence against the task's actual author. Save the loop's failover author `(executor, model)` into SQLite so a manual `pitloop review` on a parked loop task sees the actual author. | Never allow same-vendor self-review during reviewer failover. |
| **BL-09** (done) | quota failover (headless run) | Headless `pitloop run --backend subprocess --wait` now switches tools on a quota exit, records a cooldown and parks cleanly when every candidate is cooling down. See [docs/QUOTA-FAILOVER.md](docs/QUOTA-FAILOVER.md). | A successful exit or Ctrl-C never switches tools. |
| **BL-10** (done) | quota cooldowns | `pitloop cooldown mark`, `clear` and `status` exist, and `pitloop run` skips cooling-down tools before launch on every backend. | Cooldowns steer executors only. They never pick or block a reviewer. |
| **BL-11** | `pitloop outcomes` | Add a plain-English summary mode that explains each `unknown` field and why the ledger could not fill it, so a first-time reader does not mistake `unknown` for zero. | An unrecorded field must stay `unknown`. Never show it as `0` or as a pass. |
| **BL-12** | release (registry installs) | Publish to the package registry and the Homebrew tap, then confirm both with a live install from a clean machine. Only then add registry install lines to `README.md`. | Do not recommend an install path that no one has verified live. |
| **BL-13** | docs (hermetic test command) | Add one tested script that runs the hermetic suite in a clean temporary home, so the `README.md` test command cannot drift from what CI runs. | The script must never read or write the live ledger or the real home. |
| **BL-14** | `verify` (inherited `PYTHONPATH`) | Make `verify` clear or override an inherited `PYTHONPATH` before it runs the acceptance command, so a check cannot pass by importing code from the caller's environment. | A passing check must come from the task's own worktree code, never from an inherited import path. |
| **BL-15** | commit-message hygiene | Extend `scripts/commit_msg_hygiene.py` so it can refuse commit messages that carry internal version labels or backlog IDs, using patterns from the private local config. | The script stays free of word lists. With no config it passes everything and prints nothing that repeats a blocked word. |
