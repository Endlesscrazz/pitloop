"""Read-only task outcomes from durable evidence, without consulting a checkout.

Only the active attempt in tasks is scored. Retries and retired evidence remain
audit history, rather than extra completed tasks. Missing A1 columns never imply
strict verification; older rows with explicit strictness can match by head SHA.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import sqlite3
from typing import Any

from .harnesses import BUILTIN_HARNESS_SPECS

RESOLVED = frozenset({"verified_pass", "terminal_failure"})
_RELAXED = (
    "allow_dirty", "allow_test_deletion", "fast_acceptance",
    "allow_no_acceptance", "allow_zero_tests", "base_override",
)


def _rows(connection: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,),
    ).fetchone() is None:
        return []
    cursor = connection.execute(f"SELECT * FROM {table}")
    columns = [col[0] for col in cursor.description]
    return [dict(zip(columns, row)) for row in cursor]


def _timestamp(value: Any) -> float:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, TypeError):
        return float("-inf")


def _object(raw: Any) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else None
    except (ValueError, TypeError):
        return None


def _published(row: dict[str, Any]) -> bool:
    return row.get("pending", 0) == 0


def _same_candidate(row: dict[str, Any], verification: dict[str, Any]) -> bool:
    return bool(verification.get("head_sha")) and (
        row.get("head_sha") == verification["head_sha"]
        and (row.get("contract_fingerprint") or "") == (verification.get("contract_fingerprint") or "")
    )


def _strict(verification: dict[str, Any]) -> bool:
    flags = _object(verification.get("relaxed_flags_json") or "{}")
    return (
        verification.get("strict_checks") == 1 and flags is not None
        and not any(flags.get(key) for key in _RELAXED)
    )


def _independent(task: dict[str, Any], review: dict[str, Any]) -> bool:
    def family(name):
        name = str(name or "").lower()
        for spec in BUILTIN_HARNESS_SPECS.values():
            if name in (spec.name, *spec.aliases) or name.startswith(spec.name + "-"):
                return spec.family
        return None

    author, critic = family(task.get("executor")), family(review.get("reviewer"))
    if author and critic:
        return author != critic
    # A1 records enforcement for custom harness families without requiring the
    # historical custom configuration to remain installed.
    return review.get("enforce_opposite_vendor") == 1


def _classify(task, verifications, reviews, waivers, events, now, had_evidence, prior_rejection):
    state = task.get("state")
    archive = next((e for e in reversed(events) if e.get("to_state") == "archived"), {})
    reviewed = any(_published(r) and r.get("verdict") != "error" for r in reviews)
    failure_grade = False if reviewed and task.get("tier", 2) != 1 else None
    if state == "failed" or (state == "archived" and archive.get("from_state") == "failed"):
        return "terminal_failure", failure_grade
    if state == "archived" and archive.get("from_state") not in ("ready_to_merge", None):
        return "pending_unverified", None

    # A Stop event, open review, or in-flight receipt is never a completed pass.
    if state not in ("ready_to_merge", "archived"):
        return "pending_unverified", None
    if not verifications:
        return ("unknown_legacy" if state == "archived" and not had_evidence else "pending_unverified"), None
    verification = verifications[-1]
    if not _published(verification):
        return "pending_unverified", None
    if verification.get("passed") == 0:
        return "terminal_failure", failure_grade
    if verification.get("passed") != 1 or not _strict(verification) or not verification.get("head_sha"):
        return "pending_unverified", None

    # Tier 1 skips the critic under should_run_critic's policy. Keep this module
    # independent of critic.py, which imports evaluation helpers itself.
    if task.get("tier", 2) == 1:
        return "verified_pass", None
    matching = [r for r in reviews if _same_candidate(r, verification) and r.get("verdict") != "error"]
    latest = matching[-1] if matching else None
    if latest and _published(latest) and latest.get("verdict") == "approve" and _independent(task, latest):
        first = latest.get("round_num") == 1 and not prior_rejection
        return "verified_pass", first

    # Prefer the structured A1 waiver. Its event must not bypass supersession,
    # expiry, or a failed receipt on the paired waiver row.
    candidates = list(waivers)
    paired = {w.get("event_id") for w in waivers}
    for event in events:
        if event.get("source") != "accepted" or event.get("event_id") in paired:
            continue
        detail = _object(event.get("reason"))
        if detail and detail.get("attempt_id", 1) == task.get("attempt_id", 1):
            candidates.append({**detail, "accepted_at": event.get("created_at"), "pending": event.get("pending", 0)})
    candidates.sort(key=lambda w: (_timestamp(w.get("accepted_at")), w.get("waiver_id", 0)))
    candidates = [w for w in candidates if _same_candidate(w, verification)]
    if candidates:
        waiver = candidates[-1]
        expires = waiver.get("expires_at")
        if (_published(waiver) and not waiver.get("superseded")
                and (not expires or _timestamp(expires) > now)
                and str(waiver.get("actor") or "").strip() and str(waiver.get("reason") or "").strip()
                and _timestamp(waiver.get("accepted_at")) >= _timestamp(verification.get("created_at"))):
            return "assisted_waiver", None
    return "pending_unverified", None


def collect_outcomes(connection: sqlite3.Connection, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Classify each current task attempt once, using SELECTs only.

    Evidence IDs define ledger order, including equal timestamps. Creation events
    also fence pre-A1 rows when a task identity was cut more than once.
    """
    grouped = {}
    for table in ("verifications", "critic_reviews", "waivers", "task_events"):
        groups = defaultdict(list)
        id_key = {"verifications": "verification_id", "critic_reviews": "review_id",
                  "waivers": "waiver_id", "task_events": "event_id"}[table]
        for row in sorted(_rows(connection, table), key=lambda r: r.get(id_key, 0)):
            groups[(row["project"], row["task_id"])].append(row)
        grouped[table] = groups
    timestamp = (now or datetime.now(timezone.utc)).timestamp()
    result = []
    for task in _rows(connection, "tasks"):
        key = (task["project"], task["task_id"])
        attempt = task.get("attempt_id") or 1
        task = {**task, "attempt_id": attempt}
        all_events = grouped["task_events"][key]
        cuts = [e for e in all_events if e.get("from_state") is None]
        cut = cuts[-1] if len(cuts) > 1 else None
        events = [e for e in all_events if not e.get("superseded")
                  and (cut is None or e.get("event_id", 0) >= cut["event_id"])]

        def active(table, *, include_superseded=False):
            return [r for r in grouped[table][key]
                    if (include_superseded or not r.get("superseded")) and (r.get("attempt_id") or 1) == attempt
                    and (cut is None or _timestamp(r.get("created_at", r.get("accepted_at"))) >= _timestamp(cut.get("created_at")))]

        # Keep retired waiver rows to fence their paired accepted events.
        waivers = [w for w in grouped["waivers"][key] if (w.get("attempt_id") or 1) == attempt
                   and (cut is None or _timestamp(w.get("accepted_at")) >= _timestamp(cut.get("created_at")))]
        had_evidence = bool(active("verifications", include_superseded=True)
                            or active("critic_reviews", include_superseded=True))
        # Retiring evidence cannot turn a rejected attempt into a first-round
        # approval. Earlier attempts remain excluded by the attempt/cut fence.
        prior_rejection = any(r.get("verdict") == "changes_requested" and _published(r)
                              for r in active("critic_reviews", include_superseded=True))
        disposition, first = _classify(
            task, active("verifications"), active("critic_reviews"), waivers, events,
            timestamp, had_evidence, prior_rejection,
        )
        result.append({**task, "disposition": disposition, "first_round_approval": first,
                       "success": disposition == "verified_pass" if disposition in RESOLVED else None})
    return result


def summarize_outcomes(outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    """Common denominators for routing, evaluations, and calibration."""
    counts = Counter(row["disposition"] for row in outcomes)
    resolved = counts["verified_pass"] + counts["terminal_failure"]
    reviewed = [row for row in outcomes if row["disposition"] in RESOLVED
                and row.get("first_round_approval") is not None]
    return {
        "verified_passes": counts["verified_pass"], "failures": counts["terminal_failure"],
        "pending_count": counts["pending_unverified"], "unknown_count": counts["unknown_legacy"],
        "assisted_count": counts["assisted_waiver"], "resolved_count": resolved,
        "total_count": len(outcomes), "coverage": resolved / len(outcomes) if outcomes else 0.0,
        "first_pass_rate": sum(row["first_round_approval"] is True for row in reviewed) / len(reviewed) if reviewed else None,
    }


# --------------------------------------------------------------------------- 16-D honest evidence
# Pure, read-only evidence scoring (v1.6 16-D). Nothing below writes, launches, or reaches a
# network. A field that no record carries stays the string "unknown"; it is never defaulted.

UNKNOWN = "unknown"
IDENTITY_FIELDS = ("harness", "model", "provider", "runtime", "role")
TRACE_STAGES = ("choice", "execution", "response", "decision", "outcome")
DIAGNOSIS_THRESHOLD = 2  # distinct consecutive substantive rejections that open one diagnosis


def _known(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != "" and value.strip().lower() != UNKNOWN


def _identity(source: Any) -> dict[str, str]:
    """The five identity fields of one side; anything missing or blank stays "unknown"."""
    data = source if isinstance(source, dict) else {}
    return {name: (str(data[name]).strip() if _known(data.get(name)) else UNKNOWN) for name in IDENTITY_FIELDS}


def _epoch(value: Any) -> float | None:
    """Epoch seconds from a number or ISO timestamp, else None (never a made-up time)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        number = _timestamp(value)
    return number if number == number and number not in (float("inf"), float("-inf")) else None


def build_request_trace(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Link persisted events that share one request_id into one end-to-end trace each.

    Each event carries request_id and a stage: choice, execution, response, decision or outcome.
    choice holds mode ("ordinary" or "forced"), task_id, depends_on, eligible and the selected
    identity; execution holds job_id, started_at, completed_at and the observed identity. A
    stage no event supplies is listed in missing_stages; selected and observed identity fields
    that no event recorded stay "unknown". Events without a request_id are never linked.
    """
    traces: dict[str, dict[str, Any]] = {}
    for event in events:
        request_id = event.get("request_id") if isinstance(event, dict) else None
        stage = event.get("stage") if isinstance(event, dict) else None
        if not _known(request_id) or stage not in TRACE_STAGES:
            continue
        trace = traces.setdefault(str(request_id), {"request_id": str(request_id), "stages": {}})
        trace["stages"].setdefault(stage, {}).update({k: v for k, v in event.items() if k not in ("request_id", "stage")})
    for trace in traces.values():
        stages = trace["stages"]
        choice, execution = stages.get("choice", {}), stages.get("execution", {})
        mode = choice.get("mode")
        depends = choice.get("depends_on")
        started, completed = _epoch(execution.get("started_at")), _epoch(execution.get("completed_at"))
        interval_valid = started is not None and completed is not None and completed >= started
        trace.update(
            mode=mode if mode in ("ordinary", "forced") else UNKNOWN,
            task_id=str(choice["task_id"]) if _known(choice.get("task_id")) else UNKNOWN,
            depends_on=[str(item) for item in depends] if isinstance(depends, (list, tuple)) else [],
            eligible=choice.get("eligible") is True,
            selected=_identity(choice.get("selected")),
            observed=_identity(execution.get("observed")),
            job_id=str(execution["job_id"]) if _known(execution.get("job_id")) else UNKNOWN,
            started_at=started, completed_at=completed, interval_valid=interval_valid,
            missing_stages=[name for name in TRACE_STAGES if name not in stages],
        )
        trace["linked"] = not trace["missing_stages"] and trace["job_id"] != UNKNOWN and interval_valid
    return traces


def _ancestors(task_id: str, deps: dict[str, list[str]]) -> set[str]:
    seen: set[str] = set()
    stack = list(deps.get(task_id, ()))
    while stack:
        current = stack.pop()
        if current not in seen:
            seen.add(current)
            stack.extend(deps.get(current, ()))
    return seen


def score_delegation_overlap(traces: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Score ordinary-choice overlap apart from forced-delegation success, from persisted intervals.

    Credit goes only to independent, eligible, ordinary requests whose persisted
    (started_at, completed_at) intervals overlap. Forced runs are counted in forced_only and
    never earn ordinary credit. An eligible ordinary request with no persisted interval is a
    missed ordinary delegation. A dependent task that starts before a predecessor completes is
    a dependency violation. A request with a violated or unverifiable dependency is excluded
    from the overlap pool (excluded_from_overlap) and earns no credit against any task.
    """
    rows = list(traces.values())
    by_task = {row["task_id"]: row for row in rows if row["task_id"] != UNKNOWN}
    deps = {row["task_id"]: row["depends_on"] for row in rows if row["task_id"] != UNKNOWN}
    # Dependency satisfaction comes first: a request whose predecessor is unmet or cannot be
    # verified never enters the overlap pool, so it earns no credit against any other task.
    violations, satisfied, unverifiable = [], [], []
    unmet: set[str] = set()
    for row in rows:
        for parent_id in row["depends_on"]:
            parent = by_task.get(parent_id)
            pair = {"request_id": row["request_id"], "task_id": row["task_id"], "depends_on": parent_id}
            if parent is None or not (row["interval_valid"] and parent["interval_valid"]):
                unverifiable.append(pair)
                unmet.add(row["request_id"])
            elif row["started_at"] < parent["completed_at"]:
                violations.append(pair)
                unmet.add(row["request_id"])
            else:
                satisfied.append(pair)
    ordinary = [row for row in rows if row["mode"] == "ordinary" and row["eligible"]]
    missed = sorted(row["request_id"] for row in ordinary if not row["interval_valid"])
    pool = [row for row in ordinary if row["interval_valid"] and row["request_id"] not in unmet]
    excluded = sorted(row["request_id"] for row in ordinary if row["interval_valid"] and row["request_id"] in unmet)
    overlaps: list[list[str]] = []
    for index, left in enumerate(pool):
        for right in pool[index + 1:]:
            related = (
                (left["task_id"] != UNKNOWN and left["task_id"] in _ancestors(right["task_id"], deps))
                or (right["task_id"] != UNKNOWN and right["task_id"] in _ancestors(left["task_id"], deps))
            )
            if related:
                continue
            if left["started_at"] < right["completed_at"] and right["started_at"] < left["completed_at"]:
                overlaps.append(sorted((left["request_id"], right["request_id"])))
    forced = [row for row in rows if row["mode"] == "forced"]
    return {
        "ordinary_overlap_credit": len(overlaps),
        "ordinary_overlaps": sorted(overlaps),
        "missed_ordinary_delegations": len(missed),
        "missed_ordinary_request_ids": missed,
        "forced_only": sorted(row["request_id"] for row in forced),
        "forced_success": sum(1 for row in forced if row["interval_valid"]
                              and row["stages"].get("outcome", {}).get("success") is True),
        "dependency_violations": violations,
        "dependency_satisfied": satisfied,
        "dependency_unverifiable": unverifiable,
        "excluded_from_overlap": excluded,
        "unlinked_requests": sorted(row["request_id"] for row in rows if not row["linked"]),
    }


def _load_receipt(receipt: Any) -> dict[str, Any]:
    if isinstance(receipt, dict):
        data: Any = receipt
    else:
        try:
            raw = receipt.read_text(encoding="utf-8") if hasattr(receipt, "read_text") else str(receipt)
            data = json.loads(raw)
        except (OSError, ValueError):
            return {}
    if not isinstance(data, dict):
        return {}
    section = data.get("review")
    return section if isinstance(section, dict) and "reviewer_provider" in section else data


def evaluate_provider_independence(receipt: Any) -> dict[str, Any]:
    """Judge reviewer independence from a producer-written review receipt, never from requests.

    Only the executed identities count: author_provider against reviewer_provider as the
    receipt recorded them after any fallback. The same provider behind two harness names is not
    independent. A missing or "unknown" executed provider or model gives status "unknown" and
    never earns independence. The requested and executed identities are both reported.
    """
    data = _load_receipt(receipt)
    author_provider = str(data.get("author_provider") or UNKNOWN).strip().lower()
    reviewer_provider = str(data.get("reviewer_provider") or UNKNOWN).strip().lower()
    executed_model = data.get("reviewer_executed_model")
    requested_model = data.get("reviewer_requested_model")
    identity = {
        "author_harness": data.get("author_harness") or UNKNOWN,
        "author_model": data.get("author_model") or UNKNOWN,
        "author_provider": author_provider,
        "reviewer_harness": data.get("reviewer_harness") or UNKNOWN,
        "reviewer_requested_model": requested_model or UNKNOWN,
        "reviewer_executed_model": executed_model or UNKNOWN,
        "reviewer_provider": reviewer_provider,
        "fallback_reason": data.get("fallback_reason"),
        "provider_evidence_source": data.get("provider_evidence_source") or UNKNOWN,
    }
    fallback_used = bool(data.get("fallback_reason")) or (
        _known(requested_model) and _known(executed_model) and requested_model != executed_model
    )
    if not (_known(author_provider) and _known(reviewer_provider) and _known(executed_model)):
        status, independent, reason = "unknown", False, "executed provider or model identity is unknown"
    elif author_provider == reviewer_provider:
        status, independent = "same_provider", False
        reason = f"both sides executed on provider {author_provider!r}"
    else:
        status, independent, reason = "independent", True, "executed providers differ"
    return {"independent": independent, "status": status, "reason": reason,
            "fallback_used": fallback_used, **identity}


def _round(event: dict[str, Any]) -> Any:
    return event.get("round_num", event.get("review_id"))


def evaluate_diagnosis_observations(
    events: list[dict[str, Any]], *, observer_enabled: bool = True,
    verdict: Any = None, budget: Any = None, launches: Any = None,
) -> dict[str, Any]:
    """Replay persisted review, queue and override events into diagnosis observations.

    Only a distinct substantive rejection counts: a review event with verdict
    "changes_requested" on its own round, with no override and no infrastructure error.
    Queue rollbacks, overrides and errors are reported separately and never counted. An
    approve ends a streak; DIAGNOSIS_THRESHOLD consecutive distinct rejections open one
    observation. The observer is read-only: verdict, budget and launches come back equal to
    what was passed in, whether the observer is enabled or not.
    """
    seen: set[Any] = set()
    streak = rejections = rollbacks = overrides = errors = 0
    observations: list[dict[str, Any]] = []
    for event in events:
        kind = event.get("kind", "review")
        if kind == "queue_rollback":
            rollbacks += 1
        elif kind == "override" or (kind == "review" and str(event.get("override_reason") or "").strip()):
            overrides += 1
        elif kind in ("infra_error", "error") or (kind == "review" and event.get("verdict") == "error"):
            errors += 1
        elif kind == "review" and event.get("verdict") == "approve":
            streak = 0
        elif kind == "review" and event.get("verdict") == "changes_requested":
            key = _round(event)
            if key is not None and key in seen:
                continue
            seen.add(key)
            rejections += 1
            streak += 1
            if streak == DIAGNOSIS_THRESHOLD:
                observations.append({"after_round": key, "consecutive_rejections": streak})
    return {
        "observer_enabled": bool(observer_enabled),
        "substantive_rejections": rejections,
        "ignored": {"queue_rollbacks": rollbacks, "overrides": overrides, "infra_errors": errors},
        "diagnoses": len(observations) if observer_enabled else 0,
        "observations": observations if observer_enabled else [],
        "verdict": json.loads(json.dumps(verdict)), "budget": json.loads(json.dumps(budget)),
        "launches": json.loads(json.dumps(launches)),
    }


def load_diagnosis_events(
    connection: sqlite3.Connection, project: str, task_id: str, *, attempt_id: int | None = None,
) -> list[dict[str, Any]]:
    """Persisted review rows and queue-rollback task events for one task attempt (SELECT only).

    The attempt defaults to the task's current one. Review rows retired by a contract amendment
    (superseded=1) still count: an amendment changes neither the attempt nor the spent review
    rounds, so a completed rejection stays history. Rows of other attempts, rows from before
    the latest re-cut, and unpublished (pending) rows never count.
    """
    tasks = [t for t in _rows(connection, "tasks") if t["project"] == project and t["task_id"] == task_id]
    attempt = attempt_id if attempt_id is not None else ((tasks[0].get("attempt_id") or 1) if tasks else 1)
    all_events = sorted((e for e in _rows(connection, "task_events")
                         if e["project"] == project and e["task_id"] == task_id), key=lambda e: e["event_id"])
    cuts = [e for e in all_events if e.get("from_state") is None]
    cut = cuts[-1] if len(cuts) > 1 else None
    fence = _timestamp(cut.get("created_at")) if cut else float("-inf")
    events: list[dict[str, Any]] = []
    for row in _rows(connection, "critic_reviews"):
        if (row["project"] == project and row["task_id"] == task_id and _published(row)
                and (row.get("attempt_id") or 1) == attempt and _timestamp(row.get("created_at")) >= fence):
            events.append({"kind": "review", "order": ("r", row["review_id"]), "round_num": row.get("round_num"),
                           "verdict": row.get("verdict"), "override_reason": row.get("override_reason")})
    for row in all_events:
        reason = str(row.get("reason") or "").lower()
        if (not row.get("superseded") and (cut is None or row["event_id"] >= cut["event_id"])
                and str(row.get("source") or "").startswith("queue")
                and "rollback" in reason.replace("_", "").replace(" ", "")):
            events.append({"kind": "queue_rollback", "order": ("e", row["event_id"])})
    # Reviews and events have separate id spaces: reviews keep their own order, rollbacks follow.
    events.sort(key=lambda e: (0 if e["order"][0] == "r" else 1, e["order"][1]))
    return [{k: v for k, v in e.items() if k != "order"} for e in events]


def _count_or_unknown(value: Any) -> Any:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else UNKNOWN


def reconcile_evidence_report(
    outcomes: list[dict[str, Any]], *, organic_live_count: Any = None, organic_verified_count: Any = None,
    verified_destination_merges: Any = None, failed_starts: Any = None,
    migration_evidence: dict[str, Any] | None = None, human_events_recorded: Any = None,
    human_events_expected: Any = None,
) -> dict[str, Any]:
    """One honest report over scorecard outcomes, migration evidence, failed starts and human events.

    Every figure the caller cannot supply is "unknown". effectiveness is "unknown" unless there
    is organic live evidence; merge ratios are None when no destination merge was verified.
    The report never claims a live trial: live_claims is always "none".
    """
    summary = summarize_outcomes(outcomes)
    live, verified = _count_or_unknown(organic_live_count), _count_or_unknown(organic_verified_count)
    effectiveness: Any = UNKNOWN
    if isinstance(live, int) and live > 0 and isinstance(verified, int) and verified <= live:
        effectiveness = verified / live
    merges = _count_or_unknown(verified_destination_merges)
    merge_ratio = None
    if isinstance(merges, int) and merges > 0 and summary["verified_passes"] > 0:
        merge_ratio = merges / summary["verified_passes"]
    recorded, expected = _count_or_unknown(human_events_recorded), _count_or_unknown(human_events_expected)
    coverage: Any = UNKNOWN
    if isinstance(recorded, int) and isinstance(expected, int) and expected > 0 and recorded <= expected:
        coverage = recorded / expected
    migration = {name: (migration_evidence or {}).get(name, UNKNOWN)
                 for name in ("previews", "applied", "rolled_back", "recovered")}
    report = {
        "scorecard": summary,
        "organic_live_count": live,
        "effectiveness": effectiveness,
        "verified_destination_merges": merges,
        "merge_ratio": merge_ratio,
        "verified_merge_ratio": merge_ratio,
        "migration_evidence": migration,
        "failed_starts": _count_or_unknown(failed_starts),
        "human_event_coverage": {"recorded": recorded, "expected": expected, "coverage": coverage},
        "live_claims": "none",
    }
    report["unknown_fields"] = sorted(
        name for name, value in (
            ("organic_live_count", live), ("effectiveness", effectiveness),
            ("verified_destination_merges", merges), ("failed_starts", report["failed_starts"]),
            ("human_event_coverage", coverage), *((f"migration_evidence.{k}", v) for k, v in migration.items()),
        ) if value == UNKNOWN
    )
    return report


def evidence_report_from_ledger(db_path: Any, *, project: str | None = None, **supplied: Any) -> dict[str, Any]:
    """Build the honest evidence report from a ledger file, opened read-only (mode=ro, SELECT only).

    A missing ledger reads as empty and is never created. The ledger holds no organic-live,
    destination-merge or human-event counters, so those stay "unknown" unless the caller
    supplies them as keyword arguments (see reconcile_evidence_report).
    """
    from pathlib import Path

    path = Path(db_path)
    rows: list[dict[str, Any]] = []
    if path.is_file():
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
        try:
            rows = collect_outcomes(connection)
        finally:
            connection.close()
    if project is not None:
        rows = [row for row in rows if row.get("project") == project]
    return reconcile_evidence_report(rows, **supplied)
