# Preregistered Pilot Protocol

Registration date: 2026-12-12. Protocol version: 1.

**Status: preregistered protocol only. Zero study runs executed; zero treatment effects claimed.**
The canary scorecard also contains no results. This document authorizes no benchmark execution or rollout.

Pitloop's North Star is to supervise ten verified parallel changes with the attention one unverified task costs today.
Measure actual human interventions and active human minutes per verified final merge.
Also report minutes per verified task change, verified changes per merge, and total attention per comparable batch.
These are proposed targets, not established performance.

The three studies answer separate questions. Study 1 compares whole workflows.
Study 2 isolates one optional hint within Pitloop. Study 3 evaluates routing after a separate implementation freeze.
The Document 06 canary assesses rollout readiness. Its operational thresholds cannot establish treatment lift.
Do not pool their cohorts, denominators, or decisions.

Read this protocol alongside:

- [Document 01: product vision and North Star](../moonshot/01-product-vision-and-usp.md).
- [Document 03: self-repair and approved learning](../moonshot/03-self-repair-and-learning.md).
- [Document 05: unattended loops and wave integration](../moonshot/05-unattended-loop.md).
- [Document 06: rollout-readiness criteria](../moonshot/06-v2-moonshot-brief.md).
- [Benchmark methodology and historical ledger snapshots](METHODOLOGY.md).

Historical snapshots provide context only. They are neither randomized controls nor observations from these studies.
In particular, historical alert counts and human waiting time cannot substitute for actual interventions and active minutes.

## Registration and execution lock

Before assignment, commit a public study manifest and record its immutable commit SHA and UTC timestamp.
It must identify the protocol revision, study, cohort IDs, public repositories, task specifications, and exact base commits.
Record difficulty, risk tier, eligibility, task exclusions, randomization seed, operator, graders, and analysis script hashes.
Pin executor/model revisions, prompt hashes, reviewer policy, environment, budgets, and the evidence storage location.
Record destination branches, check hashes, deadlines, and the separate batch assignments where applicable.

Keep held-out tests sealed from executors, prompt authors, lesson mining, and routing history.
An independent custodian freezes and hashes them before assignment. Publish them after the relevant cohort closes.
Use separate public tasks for instrumentation dry runs. Exclude those tasks before randomization.
Do not select a favorable seed, replace failures, tune thresholds, or alter graders after outcomes become visible.

This protocol sets decision bounds below. They are design choices, not estimates from existing results.
The manifest fills operational identifiers; it cannot relax these bounds.
Any substantive change requires a dated amendment before new assignments.
Preserve the original cohort and report deviations. Amendments after viewing results create a new exploratory cohort.
No result may be described as preregistered against a later amendment.

## Shared outcome and accounting definitions

Use one immutable study/task/condition assignment ID and distinct attempt IDs for each launch or retry.
Record a trial-start event at assignment, before requesting the first launch. Failed launches remain in the study.
Here, `tasks_started` counts these assigned trial starts, not successful process creation.
Reconcile the assignment list against the start ledger; missing start telemetry never removes an assignment from analysis.

| Field | Definition at the frozen reporting cutoff |
| --- | --- |
| `tasks_started` | Distinct assigned task-condition units, including failed launches, parked work, and timeouts. |
| `tasks_verified` | Distinct units with an independently confirmed held-out pass on an identified candidate commit. |
| `tasks_wave_integrated` | Distinct units integrated onto a `wave/*` branch, with the wave commit recorded. |
| `tasks_final_merged` | Distinct task changes with confirmed destination integration and passing independent checks on that integrated state. |
| `tasks_abandoned` | Units explicitly closed without verified final merge, including exhausted failures or expired execution deadlines. |
| `tasks_unresolved` | Remaining units, including missing grades, missing destination evidence, and pending human decisions at cutoff. |
| `attempts` | All launches and retries, linked to their original assignment. Never additional independent tasks. |
| `final_merge_count` | Distinct qualifying destination integration records containing at least one verified task change. |

Verification and wave integration are milestones, not terminal outcomes.
At cutoff, final-merged, abandoned, and unresolved units form a disjoint partition of assigned trial starts.
An abandoned unit may previously have passed candidate checks. A missing integrated-state grade remains unresolved.
Retain milestone history and later corrections without rewriting the original cutoff snapshot.

A `clean` event, critic approval, or wave integration alone is never a final merge.
Require the destination branch/ref, integrated commit, integration timestamp, human approval, and task-to-change mapping.
Require independent held-out checks on the destination state, covering every included task.
Recheck any changed integrated state before crediting it. Never infer success from a command exit code alone.
Human final integration remains mandatory in every study arm.

Squash and batch merges may combine several task changes into one destination integration.
Record both `final_merge_count` and `tasks_final_merged`; deduplicate task IDs and stable change identities.
Never count the same change twice after retries, rebases, or repeated receipts.
Report `verified_changes_per_merge = tasks_final_merged / final_merge_count` alongside every merge-based attention ratio.
This makes batching visible instead of presenting one merge as one task.

### Human attention, resources, and coverage

`automated_needs_you_events` counts system alerts, including repeated alerts. It does not count human actions.
`human_interventions` counts actual manual replies, corrections, overrides, decisions, and rescues.
Include planning decisions, reviews, and final merge approvals. Keep routine task setup visible as active minutes.
Deduplicate duplicate telemetry of one action using an action ID, actor, linked task, timestamp, and purpose.
Repeated human replies are separate actions. Link one batch-level decision to the batch once, not to every task.
Keep the deduplication audit trail and publish action types with counts.

`active_human_minutes` is the union of recorded attention intervals per human, summed across humans.
Include reading, planning, monitoring, debugging, grading participation, conflict resolution, rescue, and final integration.
Pause the attention clock during unattended waiting. Record waiting and elapsed wall time separately.
Overlapping intervals for one person count once; simultaneous work by two people counts both people's time.
Record independent study administration and grading effort separately, and show totals including that effort as a sensitivity analysis.
Human work required for normal delivery belongs in the main workflow total, even when called review or administration.

Use cohort totals, retaining the attention spent on unsuccessful assignments:

- `human_interventions_per_final_merge = human_interventions / final_merge_count`.
- `active_minutes_per_final_merge = active_human_minutes / final_merge_count`.
- `active_minutes_per_verified_task_change = active_human_minutes / tasks_final_merged`.
- Verified completion rate: `tasks_final_merged / tasks_started`.
- Also report interventions per assigned task, verified changes per merge, and total attention per matched batch.

When `tasks_final_merged == 0`, both named per-final-merge ratios are **`undefined`**.
Other ratios with zero denominators are also undefined. Display their numerators and denominators; never substitute zero.
Do not average only successful tasks or silently drop pairs with undefined ratios.

Unobserved telemetry has **`unknown` coverage**, distinct from a measured zero.
For every outcome, report expected units, observed units, missing units, and coverage by arm, task stratum, and harness.
A zero requires complete observation over its stated window.
Unknown grades cannot count as passes; missing attention cannot count as zero minutes or zero interventions.

Keep input/output/cache tokens, estimated API-equivalent cost, actual billed spend, and elapsed wall time as separate fields.
Pin the estimation price schedule and date. Attribute subscriptions explicitly; do not infer billed spend from token estimates.
Record currency, attribution method, and unknown billing coverage.
All totals retain failed launches, retries, abandoned work, waiting, and rescue costs as applicable.
Show shared overhead separately and include it once in cohort totals.
For task-level displays, allocate shared overhead equally across that batch's assigned tasks, including failures.

### Common deadlines, missing data, analysis, and stopping

Each task-condition unit receives 120 minutes of execution wall time and a maximum of three launches, including retries.
Fix a 200,000-token total ceiling across those launches and all normal worker/reviewer calls.
An arm cannot buy additional attempts, stronger reviews, or budget after seeing its counterpart's outcome.
Count overruns and rescue effort, record the deviation, and do not credit a pass first achieved after the execution deadline.
Destination integration and independent grading must finish within seven calendar days of that unit's assignment.
For batches, use one shared seven-day cutoff from batch assignment.
The manifest must also fix a cohort closing date before its first assignment; no extensions to collect favorable results.

Analyze by assignment: **intention-to-treat** is primary throughout.
Failed launches, retries, parked tasks, hint delivery failures, abandonment, and timeouts remain in their assigned denominators.
Retries cannot rescue a first-attempt outcome. No post-assignment exclusions or replacement tasks are allowed.
Missing or late grades count as non-success for completion and first-attempt pass rate.
Also show observed grades, unresolved counts, and best/worst-case grade bounds.
For defect outcomes, show bounds assigning every ungraded eligible case first a defect, then no defect.
Never label unknown defect status as defect-free.

Missing attention or resource values make the affected total and ratio unknown, rather than imputing a favorable value.
Publish observed partial totals as lower bounds and show which units lack coverage.
No promotion may depend on an outcome with missing required coverage.
Complete-case and delivered-hint analyses are secondary diagnostics, never replacements for intention-to-treat results.

Report arm counts, raw totals, absolute differences, and 95% uncertainty intervals.
Use 10,000 stratified bootstrap resamples with the registered seed, resampling independent tasks or task pairs.
Resample matched batches as batches for the parallelism sub-trial.
Keep all retries and repeated measurements inside their original task cluster.
Recompute cohort ratios inside each resample; report the fraction of undefined resamples.
If an arm ratio or interval endpoint is undefined, that decision gate is inconclusive.
For zero-event binary rates, also report exact binomial intervals on independent task counts.
For binary rate differences, form conservative bounds from 97.5% exact intervals for each arm.
Subtract the control's upper limit from the treatment's lower limit, and vice versa, then widen the bootstrap interval accordingly.
Use the wider relevant bounds for decisions; a zero-width bootstrap interval cannot certify absence of rare harms.
Report tier-specific results as exploratory. Do not select a favorable tier or metric to bypass a failed joint decision gate.

Stop at the registered sample or cohort closing date, whichever comes first.
An incomplete cohort stays incomplete; it cannot earn promotion. There is no early stopping for apparent efficacy.
Safety monitoring may inspect events, but cannot change the analysis or extend enrollment.
Any unauthorized write, stale admission, or duplicate merge immediately halts expansion and new assignments in all affected arms.
Stale admission means accepting work against a changed base, scope, or invalid approval receipt.
Also pause for a confirmed new security defect, data loss, mandatory-control bypass, budget breach, or held-out test leakage.
Preserve evidence and charge containment/rescue effort to the originating arm.
Resume only after independent safety review and a dated amendment; interrupted units retain their original assignments.

## Study 1 — Whole-workflow paired pilot

Question: **Does Pitloop save human attention across the complete delivery workflow?**

### Cohort and paired design

Register 24 public, self-contained coding tasks: eight each from risk tiers 1, 2, and 3.
Within each tier, prelabel four lower-difficulty and four higher-difficulty tasks using scope and dependency criteria.
Tasks must have independent held-out tests, clear acceptance, sandbox-safe permissions, and no external production dependency.
Freeze the entire eligibility list before assignment.

Run every task twice in isolated repositories from the **exact same base commit**:

- A: the current manual CLI workflow, documented and hashed before assignment.
- B: the Pitloop workflow, pinned to its registered revision.

Randomize A-first versus B-first within each tier/difficulty stratum, balancing order within that stratum.
Use the same operator for both members of a pair.
Keep executor/model revisions, budget ceilings, deadlines, access, and reviewer requirements comparable.
Both arms retain deterministic checks, required independent review, and human final merge approval.
The treatment includes workflow orchestration; it does not include a privileged model or relaxed safety controls.

Do not copy solutions, review findings, or execution context between members of a pair.
Blind independent defect reviewers to condition wherever artifacts permit. Record blinding failures and operator carryover risk.
Report order-specific sensitivity results because humans cannot fully unlearn the first run.

### Outcomes and reviewer audit

Primary outcomes are actual human interventions per verified final merge and active human minutes per verified final merge.
The joint decision also requires active minutes per verified task change to improve.
Report verified completion, task-level attention, total batch attention, tokens, both cost measures, and elapsed time.
Report candidate verification and wave integration separately from final merge completion.

Independently audit all final candidates and a seeded 25% sample of earlier reviewed attempts in each arm, rounded up.
Sample before seeing the reviewer's conclusion. Audit every abandoned final attempt too.
An independent adjudicator checks the patch and sealed tests against the frozen defect rubric.
For each sampled review, record confirmed defects, correct blocks, false blocks, missed defects, and unresolved cases.
A false block rejects an adjudicated acceptable change; a missed defect approves a change with a confirmed defect.
Report review-level denominators and task-level rates separately, including the audit sample sizes and sampling fractions.
Report reviewer precision and false-block/miss rates only with their applicable denominators and uncertainty.
Do not convert an unreviewed or unresolved case into reviewer accuracy.

### Separate parallelism sub-trial

Single-task pairs cannot establish the ten-way parallelism target.
Register six additional matched batch pairs with sizes 4, 4, 8, 8, 10, and 10 independent tasks.
These comprise 44 new task identities, disjoint from the 24-task paired pilot and other studies.
Balance difficulty and risk across matched batches; pin identical task bases in both arms.
Randomize workflow order per batch. Give both arms the same concurrency limit equal to that batch's size.

Include shared planning, startup, monitoring, failed tasks, conflict resolution, wave checks, rescues, and final integration in total attention.
Record achieved concurrency, waiting, intervention bursts, batch completion, merge count, and verified task-change count.
Compare total interventions and active minutes for each matched batch and per verified task change.
Never multiply a single-task saving by ten or divide shared attention away.
Report incomplete batches in full. Six batch pairs estimate feasibility and variation, not a universal parallelism effect.
The comparison uses equal task batches; it does not directly test ten verified tasks against one unverified task.

### Sample rationale and decision

Twenty-four pairs fall within the planned 20–30-pair pilot range.
They estimate paired variance and effect direction; they cannot establish a universal 10× gain.
Use observed paired variance and completion rates to size a separately registered, adequately powered follow-up.
Do not add tasks to this cohort after estimating variance.

Let attention and cost ratios be B/A, and rate differences be B minus A.
Advance to a larger efficacy study only when all conditions hold:

- Intervention and active-minute ratios per final merge have point estimates at most 0.80 and upper 95% limits below 1.00.
- Active minutes per verified task change also have a point ratio at most 0.80 and an upper limit below 1.00.
- The completion difference has a lower 95% limit of at least −5 percentage points (pp).
- The missed-defect rate difference has an upper 95% limit at most +2 pp.
- Estimated API-equivalent cost per verified change has an upper ratio limit at most 1.25.
- Required coverage is complete, enrollment finishes, and no safety halt remains unresolved.

Thus, the minimum useful attention gain is 20%; acceptable completion and defect harms are bounded above.
If point estimates breach a harm bound, withdraw the candidate workflow from expansion pending repair.
Otherwise, unmet or uncertain gates mean remain experimental. Failure to show benefit is not proof of no effect.
Apply the same bounds separately to the batch sub-trial before increasing parallelism.
Neither decision licenses a tenfold efficacy claim or an automatic final merge.

## Study 2 — Isolated optional-hint randomized experiment

Question: **Does one approved optional lesson improve work within Pitloop?**

### Cohort, assignment, and strict isolation

Register one approved optional lesson revision, its approval record, exact text/hash, eligibility rule, and targeted defect rubric.
Use 60 new held-out task identities, separate from lesson mining, tuning, dry runs, and all other study cohorts.
Prelabel 36 target-matching tasks, 12 unrelated negative controls, and 12 ambiguous tasks.
Distribute each group equally across tiers 1, 2, and 3.
Ambiguous tasks are ineligible for injection unless the frozen rule explicitly resolves the ambiguity before assignment.
This cohort treats all 12 ambiguous tasks as non-matching controls.

Randomize optional hint ON versus OFF 1:1 within relevance group and tier.
This yields 18 ON and 18 OFF target tasks, plus 12 control tasks per arm.
Assignment precedes matching and launch. Prelabels cannot change because runtime matching disagrees.
Repeated diagnostic runs retain the original task cluster and do not enlarge the sample.

Freeze `router.py` to one fixed executor/model and disable empirical routing changes in both arms.
Freeze review policy, deterministic Stage 1 checks, mandatory Stage 2 review, budgets, and all other prompt context.
The only prompt difference is the approved optional lesson and its necessary delivery wrapper.
Hash and compare prompts after redacting only assignment IDs and equivalent task-specific fields.
OFF suppresses the optional hint; it never withholds mandatory Stage 1/2 controls or existing required instructions.
Freeze lesson stores and routing history. Prevent automatic mining, feedback, and routing updates from leaking across arms.
Keep experimental outcome records outside the active learning inputs until the cohort closes.

### Outcomes and delivery fidelity

The primary estimand is the ON-minus-OFF first-attempt held-out pass-rate difference, in pp, among the 36 prelabelled target tasks.
Every assigned target task remains in this denominator, regardless of matching, rendering, dispatch, launch, or parking failures.
The first attempt must pass all independent checks within its original deadline; later retries cannot change that outcome.
Also report the all-60-task intention-to-treat pass rate and final completion as secondary outcomes.

Measure targeted-defect recurrence per assigned target task, using the fixed rubric and missing-grade bounds.
Report confirmed recurrence counts, assessable counts, unresolved cases, and failures without a grade separately.
For unrelated and ambiguous tasks, report false activation: any eligibility match despite the frozen non-matching prelabel.
Also report erroneous rendering and dispatch rates separately. The denominator is every assigned control in that arm.
Run the same frozen matcher in OFF for shadow logging, without rendering or dispatching the lesson.
Missing matching logs are unknown, never evidence of correct rejection.

Record delivery stages separately for every assignment:

- `matched`: matcher decision, frozen lesson revision, reason, and eligibility result.
- `rendered`: exact optional-hint payload, SHA-256, and match-to-render linkage; explicit suppression in OFF.
- `dispatched`: dispatch receipt, task/attempt ID, rendered hash, and executor acknowledgment where available.

A match is not proof of rendering; rendering is not proof of dispatch.
Dispatch is not evidence that the model read, followed, or benefited from the lesson.
Report stage counts, failures, and coverage separately from causal outcomes.
Secondary outcomes include active human minutes, token usage, estimated cost, billed spend, added matching/delivery latency, and regressions.

### Sample, analysis, stopping, and promotion

Sixty independent tasks provide a feasibility sample, including false-activation controls.
The primary target comparison has only 18 tasks per arm; uncertainty will often prevent promotion.
This sample estimates variance for a larger trial; it is not a power guarantee for a 10 pp lift.
Use intention-to-treat differences and task-clustered intervals, stratified by the registered assignment strata.
Include failed launches, retries, parked tasks, and delivery failures in primary denominators.
Per-delivery analyses describe fidelity only and cannot replace the randomized comparison.

The minimum useful primary lift is +10 pp.
Maximum acceptable harms are +2 pp targeted-defect recurrence, 5% false activation in ON controls, and 10% higher human minutes or tokens per assigned task.
Added optional-hint processing latency must have p95 at most 50 ms, measured across all attempted deliveries, including failures.
Use monotonic timing; timeouts are censored lower bounds, not discarded fast observations.
Report latency coverage and distributions by relevance group and harness.
These experiment-specific harm limits do not replace the separate Document 06 canary gate.

- **Keep the approved optional hint:** primary lift is at least +10 pp and its lower 95% limit exceeds zero.
  Every harm outcome's upper 95% limit must satisfy its bound, including latency p95 uncertainty clustered by task.
  Coverage must be complete, the cohort complete, and safety holds resolved.
- **Remain experimental:** point estimates satisfy all harm bounds, but benefit or uncertainty gates remain unmet.
  Freeze the revision; collect any further evidence only under a new registration.
- **Withdraw this revision:** a completed-cohort point estimate breaches any harm bound, or a confirmed serious regression triggers a safety halt.
  Stop optional delivery pending repair and review. Keep mandatory controls active.

Use the common fixed-sample stopping rules. Do not stop early because a favorable pass-rate difference appears.
Report every regression, including unrelated defects; unresolved regression attribution blocks promotion.

## Study 3 — Adaptive routing evaluation, post-freeze proposal

Question: **Does evidence-backed routing beat a fixed-executor baseline?**

This study is a proposal, pending an independent freeze of corrected `outcomes.py` and `router.py`.
Do not begin until outcome accounting distinguishes verified destination integration, failure, abandonment, and unknown coverage.
The implementation audit must show that wave integration and `clean` alone cannot populate successful completion evidence.
Record audit evidence and code hashes in the manifest. This document claims no correction is already implemented.

### Cohort and isolation

Register 60 new matched pairs of unseen public tasks, 20 per risk tier, balanced by difficulty within tier.
Exclude tasks used for routing history, model selection, mining, tuning, Studies 1/2, or the canary.
Run each task from identical base commits in isolated copies:

- Adaptive arm: the corrected evidence-backed router chooses from the frozen model set using frozen starting history.
- Baseline arm: a fixed executor/model policy, named before assignment and unchanged throughout the study.

Freeze available models and revisions, initial routing history, budgets, prompts, reviewers, environment, and held-out graders.
Randomize run order within each tier/difficulty stratum. Keep human final integration in both arms.
Both policies receive the same task inputs and safety requirements.
Snapshot history independently for every task pair. Neither arm's new outcomes may enter either arm's routing history.
Here, adaptive means evidence-based choices between tasks, not online learning during this cohort.
Evaluation of online updating requires a different registration with independent history streams.
Record policy decisions, selected harness/model, fallback, override, and outcome coverage by harness.

### Outcomes, sample, and decision

Report verified completion rate, active human minutes, missed defects, and estimated cost per verified task change.
Also report interventions, tokens, billed spend, elapsed time, and all shared accounting fields.
Use the Study 1 independent defect-audit method, with arm-blinded adjudication where possible.
Sixty pairs estimate tier variation and task-level uncertainty; they do not establish universal routing superiority.
Use paired task-clustered 95% intervals and intention-to-treat assignment, retaining overrides and fallback failures.
Report sample sizes and coverage by tier, harness, and policy, rather than only the selected winner's successful runs.

Let ratios be adaptive/baseline and differences be adaptive minus baseline.
The minimum useful gain is 15% lower estimated cost per verified task change.
Permit promotion to a larger routing trial only if all conditions hold:

- Cost ratio point estimate is at most 0.85, with an upper 95% limit below 1.00.
- Completion difference has a lower 95% limit of at least −5 pp.
- Active minutes per verified task change have an upper ratio limit at most 1.10.
- Missed-defect rate difference has an upper 95% limit at most +2 pp.
- Required coverage and enrollment are complete, with no unresolved safety hold or history leakage.

An observed point estimate outside a harm bound withdraws the candidate policy from expansion pending repair.
Otherwise, uncertain or unmet gates mean remain experimental. Undefined cost per verified change prevents promotion.
Apply the common deadlines, missing-data rules, fixed-sample stopping, and safety guardrails.

## Separate rollout-readiness canary scorecard — Document 06

This scorecard is an operational rollout gate, **not an efficacy experiment**.
It does not estimate optional-hint lift, routing lift, workflow savings, or the North Star target.
Helpful ratings describe perceived usefulness; they do not establish causal benefit.

Scorecard date: **2026-12-12**.

**Status: Pending measurement — no results recorded yet**

Before observation, register the canary window, frozen revisions, real task IDs, baseline scripts, rating form, and observer.
Use at least ten distinct real public/sandbox tasks. Count failures and caller breakage; do not replace failed tasks.
Keep canary tasks and ratings out of the three study cohorts and their frozen learning inputs.

| Readiness criterion | Required method and denominator | Measurement | Evidence pointer |
| --- | --- | --- | --- |
| ≥ 3 approved lessons | Count distinct useful lesson revisions, each with human approval and source-review provenance. | Pending | Pending |
| ≥ 10 real tasks with zero regressions | Report all enrolled task IDs, completed/failed/unresolved counts, checks, and caller-compatibility results. Every enrolled task must complete without regression. | Pending | Pending |
| ≥ 70% helpful ratings | Rate each delivered routing recommendation or optional hint once using a frozen helpful/noise/unknown form. Report helpful/total exposures and unrated counts; also separate routing and hint results. | Pending | Pending |
| < 50 ms p95 added `cut`/matching latency | Measure enabled-minus-disabled `cut` timing pairs on isolated identical bases, with the same environment and randomized timing order. Report the full distribution, sample count, cold/warm breakdown, and matching spans separately. | Pending | Pending |
| Compatibility checks pass | Pin the applicable suite command and version; record its actual test count and caller smoke results. Document 06's historical suite count is not a current result. | Pending | Pending |

For latency, register at least 100 timing pairs spanning the enrolled tasks; repeated timings are not additional real tasks.
Use a monotonic clock and nearest-rank p95, rank `ceil(0.95 × n)`, on the measured added-latency distribution.
Retain negative differences caused by timing noise and report raw enabled/disabled durations.
Report cold and warm distributions separately. Require both p95 values to remain below 50 ms for this scorecard.
Timing probes run in disposable isolated copies; also report actual canary `cut` durations and failures.
A 50 ms timeout is a guard, not a measured p95. A censored observation cannot certify the strict `< 50 ms` gate.
Do not drop slow calls or treat timeout fallbacks as zero overhead.

Ratings use every delivered exposure as the denominator; missing ratings remain unknown and cannot support graduation.
Require complete ratings and outcome coverage before scoring readiness.
Log deduplicated regressions with severity, attribution, resolution, and affected task IDs. Unresolved cases keep the gate pending.
Passing this scorecard permits a separate rollout decision; it cannot promote any study treatment automatically.

Record these fields when measurements exist; leave them Pending until then:

| Scorecard metadata | Entry |
| --- | --- |
| Cohort window, UTC start/end | Pending |
| Frozen protocol, application, lesson, model, and configuration hashes | Pending |
| Cohort IDs, started/completed/failed/unresolved counts | Pending |
| Observer, rating method, helpful/total ratings, missing ratings | Pending |
| Timing method, sample size, distributions, p95, censoring | Pending |
| Regression log and compatibility command/results | Pending |
| Evidence paths and immutable commit/check references | Pending |
| Decision date, owner, and readiness ruling | Pending |

Document 06 also specifies operational kill signals. Record them separately from study treatment effects:

- Fewer than two useful mined lessons, or noise on at least 40% of canary tasks: stop the optional lesson/skill wiring.
- Added `cut` p95 above 100 ms, or even one unexpected existing-script failure: stop auto-wiring.
- Routing overrides on more than 70% of canary tasks: withdraw empirical routing from rollout.

Values between the kill and graduate thresholds remain pending; they are not passes.
The ≥ 3 approved-lesson graduation requirement still applies when the fewer-than-two kill signal does not fire.
Any shared safety-halt event overrides readiness and pauses expansion.

## Reporting contract

Publish assignment manifests, frozen hashes, deviations, cutoff dates, task/attempt counts, raw totals, coverage, and intervals.
Keep public evidence free of credentials and private identifiers.
Report all three study decisions separately and attach the canary scorecard as a fourth, operational decision.
Use the labels supported by evidence: advance to a larger study, remain experimental, withdraw, or readiness pending/pass/fail.
No protocol registration, historical snapshot, delivery receipt, or canary rating is itself an efficacy result.
