# C2 feasibility clarification · 2026-12-13

[Protocol v1](PILOT-PROTOCOL.md) remains frozen. Treat its initial cohorts as feasibility pilots.
Expect inconclusive promotion decisions. Keep all original thresholds and stopping rules.

## What zero events can show

With zero observed events in n independent trials, the exact upper limit is
`1 − tail_probability^(1/n)`. Clustering, missing grades or observed harms can require more data.

| Gate | Conditional calculation | Minimum independent observations |
|---|---|---:|
| 5% false activation cap | Two-sided 95% interval, upper tail 0.025 | 72 ON controls |
| +2 percentage point harm bound | Two-sided 97.5% treatment interval, upper tail 0.0125, comparator lower limit zero | 217 treatment observations |

These are conditional zero-event floors under different bounds. Neither calculation establishes statistical power.
A larger confirmatory study requires its own assumptions and prospective design.

## Freeze the comparator before workflows change

“Today's single-task comparator” means the ordinary single-task workflow from intake through the usual human handoff.
Record setup, replies, decisions, interventions and active time through that point. Freeze the handoff artifact.
Grade it separately and never ship unchecked work. Also retain a verified like-for-like single-task reference
using the same eligibility, destination checks and grading criteria as the parallel workflow.
Report the two comparisons separately.

## Prerequisite

Before any Doc 06 canary or study enrollment, complete a $0 disposable post-C1a observer rehearsal.
Use synthetic assignments to reconcile retries, failed starts, partial squashes, changed commits,
shared approval IDs, overlapping intervals and missing coverage against known totals.
Keep the rehearsal outside the study data. This clarification authorizes no launches or enrollment.
