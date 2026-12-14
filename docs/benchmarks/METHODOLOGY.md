# Pitloop Benchmark Methodology & Reproducible Ledger Record (`S0 → v1.4.0`)

These anonymized snapshots describe different populations. Historical field names reflect the original instrumentation.
See the [v1 protocol](PILOT-PROTOCOL.md) and its [dated feasibility clarification](PILOT-PROTOCOL-ADDENDUM-2026-12-13.md).

## Data Sources

1. **S0 Baseline (`2026-12-06`):** [`s0-baseline.json`](s0-baseline.json) (`63` tasks, `427,907` token turns, 5-day Turn-1 median `56,472` tokens, `R3+` heavy review share `33.33%`, `0` shunt events).
2. **S4 Delta (`2026-12-10`):** [`s4-delta-2026-12-09.json`](s4-delta-2026-12-09.json) (`118` tasks, `R3+` reduced to `26.27%`, post-S0 cohort `18.18%`).
3. **Live `v1.4.0` Snapshot (`2026-12-11`):** [`v14-results-2026-12-11.json`](v14-results-2026-12-11.json), generated from two active multi-agent workspace ledgers (Workspace A: `121` total tasks / `58` post-S0; Workspace B Pitloop-native: `53` tasks; `316` 7-day opposite-vendor reviews; `9.67B` 7-day tokens).

## Reading the snapshots

- Stage 1 recorded **263 passes and 57 pre-review stops in 320 runs**. Retries count as runs.
- The seven-day reports counted automated attention requests per task. Workspace A averaged 2.60 over 103 mixed-workflow tasks. Workspace B averaged 1.23 over 53 native tasks. Median elapsed times were 150.1 and 27.9 minutes. The cohorts differ in work and approval practices. Neither alerts nor waiting measure active human effort. No causal speedup follows.
- The 316 reviews include 83 findings labeled as fixed product bugs. Without independent follow-up, the number of missed defects remains unknown.
- S4 counted 31/118 tasks reaching round three. Subtracting the original 21/63 gives 10/55. The next snapshot gives 29/121 (23.97%), hence 8/58 after the same subtraction. These totals reflect mutable review histories. Superseding previous attempts can remove earlier rounds. Three additional tasks alone cannot explain two fewer qualifying tasks. The snapshots lack task IDs and attempt histories, so the precise cause remains unresolved. Freeze membership and retain every attempt for future comparisons.
- A match identifies an eligible lesson. Dispatch records text actually included in the prompt. Model reading remains unknown. Outcome improvement remains unknown. Category non-recurrence is descriptive. A catch requires an executed check detecting a violation.

## Reproduce on a disposable copy

From the repository root, replace the path below with a local SQLite ledger. The helper opens the source in read-only mode and uses SQLite backup to include committed WAL data. It directs the CLI to a temporary copy and disables token sync. Current reports use the corrected definitions, so historical totals can differ.

```sh
python3 -B docs/benchmarks/reproduce.py /path/to/ledger.db
```

### State-changing fixture

`pitloop learn --mine --json` creates or updates SQLite proposals. The following command runs mining only on a fresh disposable copy.

```sh
python3 -B docs/benchmarks/reproduce.py /path/to/ledger.db --mine
```

## Recording explicit observations

Use `pitloop insights --project PROJECT --no-sync --record EVENT --json`. Repeat `--record` for multiple JSON objects.
Every event needs a unique `event_id`, a `batch_id` and a `kind`. A single task can use its task ID as the batch ID.
Identical replays are inert. Use new event IDs for corrections. The ledger timestamps each receipt.
These are operator attestations. The recorder does not run checks or authorize integration.

| Kind | Additional fields |
|---|---|
| assignment, abandon | task_id |
| candidate | task_id, attempt_id, candidate_sha, check, independent=true, passed |
| integration | destination_ref, destination_sha, changes (task ID to stable change ID), approval, action_id, optional approved_at |
| verification | same ref and SHA, changes covered by this check, check, independent=true, passed |
| action | action_id, action (reply, correction, rescue, override, accept, decision, approval, manual_run_start). Include run_id for a manual start. |
| policy_permission, run_outcome | run_id and respectively permission or outcome |
| interval | actor, start and end in ISO 8601 |
| coverage | action_coverage and/or interval_coverage (complete, incomplete or unknown) |

A passing independent candidate grade counts toward verified tasks. Active wave decisions count toward wave integration.
A new destination SHA for the batch invalidates prior credit. Partial verification credits only covered changes.
The denominator for attention is distinct verified destination merges. A squash with two verified changes contributes one merge.
Reuse the approval action ID in the observer. Approval time defaults to receipt time. Earlier approvals outside the reporting window stay outside attention totals.
Intervals overlap only once per actor. Include failed assignments. Each coverage dimension defaults to unknown.
Observed actions are lower bounds until coverage is complete. With no qualifying merge both ratios are null.
