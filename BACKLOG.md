# Pitloop Backlog (Observed Edge Cases, Not Yet Scheduled)

Tracked enhancements observed during live multi-planner waves. BL-01..BL-04 are resolved in `v1.2.0`; see [PLAN.md](PLAN.md) for milestones.

| ID | Area | Issue & Proposed Behavior | Fail-Closed Invariant |
|---|---|---|---|
| **BL-01** (resolved in v1.2.0) | `verify` (`scope_boundary`) | Support denylist mode (hard-wall protected paths) and/or reading recorded scope-extension entries alongside `pitloop amend`, so planner-approved extra test files do not force an unverified override. | Hard-wall / protected paths must always fail closed. |
| **BL-02** (resolved in v1.2.0) | `clean` (stale local base) | When checking whether a branch is merged during `clean --keep-branch`, test ancestry against fetched `origin/<default>` (in addition to local `base_ref` and `--into`) so a stale local checkout base does not falsely refuse cleanup. | Uncommitted worktree changes and genuinely unmerged commits must still refuse without `--force`. |
| **BL-03** (resolved in v1.2.0) | `verify` (`test_integrity`) | Pair removed test function names with added test function names in the same file (or honor a recorded rename list) so intentional test renames that preserve test coverage are not misclassified as deletions. | Pure test deletions or net test-count drops must still fail closed. |
| **BL-04** (resolved in v1.2.0) | `verify` (`scope_boundary`) | Measure changed files from the merge base with the latest merged target/wave branch rather than only the initial cut `base_sha`, so commits inherited from merging an updated target branch into the worktree do not trigger false scope violations. | Any file modified outside both the task's allowed scope and the merged target branch must still fail closed. |
| **BL-05** | tests (`OCX_AUTO_MW`) | `tests/test_critic_gate_v2_e2e.py` and `tests/test_v12_planner_wakeup_and_wiring.py` set `OCX_AUTO_MW=0`, which no code reads. Now that Invisible Middleware is default-on, switch them to `PITLOOP_AUTO_MW=0` (or drop the line) so the intent matches behavior. | Kill switch `PITLOOP_AUTO_MW=0` must always disable all auto-middleware writes. |
