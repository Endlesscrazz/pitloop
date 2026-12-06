# Repository Code Review Rules

These rules govern automated and human code reviews for this repository.
Automated critics must load this file from the trusted base commit, never from the candidate branch.

## Blocking Hard Lines
Request changes only for concrete defects introduced or exposed by the candidate diff:
- **Runtime bugs**: crashes, unhandled edge cases, wrong control flow, or silent corruption.
- **Data loss and concurrency races**: partial writes, lost updates, lock/transaction bugs, or leaked subprocesses.
- **Security defects**: command or SQL injection, path traversal, secret leaks, or sandbox escapes.
- **Broken contracts**: incompatible schema, CLI, API, or state-transition changes.
- **Test integrity violations**: deleted tests, newly added skip/xfail markers, or stripped assertions without replacement.
- **Missing targeted tests**: changed logic without focused tests exercising the new or fixed behavior.

## Non-Blocking Notes (Never Block Approval)
- Naming, formatting, comment phrasing, and optional refactors are non-blocking notes.
- Notes must never block approval or trigger an extra review round.
- **Round 2+ (delta-only)**: suppress style and wording nits completely, drop already-fixed findings, and report only unfixed blockers or regressions introduced in the latest round.

## Prove-Your-Finding Requirement
- Group findings by root cause: one finding per root cause, not per symptom.
- Every blocker must cite the exact `file_path`, positive `line_number`, concrete failure mechanism, and suggested fix.
- Reject speculative or ungrounded findings that cannot be traced to the diff or surrounding callers.

## Anti-Spaghetti Invariant Rule
- Flag band-aid `if` guards scattered across multiple callers when they mask a missing invariant at a boundary, schema, or shared helper.
- Prefer enforcing the invariant once at the owning boundary over duplicating defensive checks downstream.

## Anti-Bloat Test Hygiene (Advisory Note)
Report the following as non-blocking notes unless they hide a broken behavior check:
- Change-detector tests: hardcoded global row/file counts, private-helper mocks, source-text greps, or collection-time random IDs.
- Append-only per-ticket test files: prefer adding new tests to the owning domain test file instead of spawning one-off test modules.

## Excluded Paths
Omit generated and lockfile noise from manual diff review (handled by manifests or tooling):
- Lockfiles (`*.lock`, `package-lock.json`, `uv.lock`, `poetry.lock`, `Cargo.lock`)
- Generated snapshots (`*.snap`)
- Evidence bundles (`evidence/**`, `**/evidence/**`)
- JUnit reports (`*.junit.xml`, `**/*.junit.xml`)
