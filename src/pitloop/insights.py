"""Zero-LLM insights and cleanup engine over the local SQLite telemetry store.

Reporting uses read-only SQL. Only explicit recording writes measurement events. It works on legacy databases and on
Telemetry v2 databases: any missing table or column degrades to empty or null values.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
import json
import re
import sqlite3
from typing import Any

from .evals import _finding_metrics, active_findings_source
from .lessons import (
    _PROSE_LESSON_KINDS,
    LESSON_TTL_DAYS,
    MAX_ACTIVE_LESSONS_PER_REPO,
    MAX_MANAGED_PROFILE_LINES,
    NET_NEGATIVE_MIN_INVOCATIONS,
)
from .tokens import (
    TelemetryReadFilter, describe_telemetry, get_telemetry_freshness, summarize_task_attribution,
)

MAX_RECOMMENDATIONS = 5

EVIDENCE_BLOAT_RATIO = 0.40
EVIDENCE_BLOAT_MIN_REVIEWS = 3
OVER_TIER_DIFF_CHARS = 2000
OVER_TIER_MIN_TASKS = 3
OVER_TIER_SHARE = 0.50
ROUND3_PLUS_RATE = 0.20
FALSE_BLOCK_RATE = 0.30
FALSE_BLOCK_MIN_RESOLVED = 5
HUMAN_WAIT_SHARE = 0.30
ATTENTION_REQUESTS_PER_TASK = 2.0
LOW_CACHE_HIT_RATIO = 0.50
LOW_CACHE_MIN_TOKENS = 100_000
WAIT_POLL_SHARE = 0.25
WAIT_POLL_MIN_CALLS = 20

_SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
_PHASE_BY_STATE = {
    "running": "coding",
    "verifying": "verify",
    "reviewing": "review",
    "ready_to_merge": "fold",
    "needs_you": "human_wait",
    "held": "human_wait",
}
_PHASES = ("coding", "verify", "review", "fold", "human_wait")


# Cache-weighted USD per million tokens by model family: (input, cache_create, cache_read, output).
# A coarse estimate for ranking spend, not a billing figure. Matching is by family substring so
# no versioned model name is needed.
_FAMILY_RATES: tuple[tuple[tuple[str, ...], tuple[float, float, float, float]], ...] = (
    (("opus",), (15.0, 18.75, 1.5, 75.0)),
    (("sonnet",), (3.0, 3.75, 0.3, 15.0)),
    (("haiku",), (1.0, 1.25, 0.1, 5.0)),
    (("gemini",), (1.25, 1.25, 0.31, 10.0)),
    (("gpt", "codex", "openai"), (1.25, 1.25, 0.125, 10.0)),
)
_DEFAULT_RATES = (3.0, 3.75, 0.3, 15.0)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _columns(conn: sqlite3.Connection, name: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({name})")}


def _rows(conn: sqlite3.Connection, query: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    cur = conn.execute(query, params)
    names = [c[0] for c in cur.description or ()]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _where(clauses: list[str]) -> str:
    return (" WHERE " + " AND ".join(clauses)) if clauses else ""


def _median(values: Sequence[float]) -> float | None:
    return round(float(median(values)), 2) if values else None


def _ratio(num: float, den: float) -> float | None:
    return round(num / den, 4) if den else None


def _family_rates(model: str) -> tuple[float, float, float, float]:
    lowered = (model or "").lower()
    for needles, rates in _FAMILY_RATES:
        if any(n in lowered for n in needles):
            return rates
    return _DEFAULT_RATES


def _weighted_cost_usd(model: str, inp: int, create: int, read: int, out: int) -> float:
    r_in, r_create, r_read, r_out = _family_rates(model)
    return (inp * r_in + create * r_create + read * r_read + out * r_out) / 1_000_000.0


# ---------------------------------------------------------------- section 1


_ACTION_TYPES = {"reply", "override", "accept", "decision", "manual_run_start", "approval", "correction", "rescue"}


def record_measurement(conn: sqlite3.Connection, project: str, event: dict[str, Any]) -> None:
    """Append an explicit observation. Replaying the same event cannot reorder history."""
    if not isinstance(event, dict) or not project:
        raise ValueError("Supply a project and a JSON object")

    def require(*fields: str) -> None:
        for field in fields:
            if not isinstance(event.get(field), str) or not event[field].strip():
                raise ValueError(f"Missing {field}")

    def require_commit(field: str) -> None:
        require(field)
        if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", event[field]):
            raise ValueError(f"Expected a full commit SHA for {field}")

    require("event_id", "batch_id", "kind")
    kind = event["kind"]
    if kind in ("assignment", "abandon", "candidate"):
        require("task_id")
        if not conn.execute("SELECT 1 FROM tasks WHERE project=? AND task_id=?", (project, event["task_id"])).fetchone():
            raise ValueError("Unknown task")
        if kind == "candidate":
            require_commit("candidate_sha")
            require("check")
            if type(event.get("attempt_id")) is not int or event["attempt_id"] < 1:
                raise ValueError("Missing candidate attempt")
            if event.get("independent") is not True or type(event.get("passed")) is not bool:
                raise ValueError("Expected an independent candidate result")
    elif kind in ("integration", "verification"):
        require_commit("destination_sha")
        require("destination_ref")
        if event["destination_ref"].strip().removeprefix("refs/heads/").startswith("wave/"):
            raise ValueError("A wave branch cannot be a final destination")
        changes = event.get("changes")
        if not isinstance(changes, dict) or not changes or any(
            not isinstance(task, str) or not task.strip() or not isinstance(change, str) or not change.strip()
            for task, change in changes.items()
        ):
            raise ValueError("changes must map task IDs to stable change IDs")
        for task in changes:
            if not conn.execute("SELECT 1 FROM tasks WHERE project=? AND task_id=?", (project, task)).fetchone():
                raise ValueError(f"Unknown task {task}")
        if kind == "integration":
            require("approval", "action_id")
            if "approved_at" in event and not _parse_iso(event["approved_at"]):
                raise ValueError("Invalid approval timestamp")
        else:
            require("check")
            if event.get("independent") is not True or type(event.get("passed")) is not bool:
                raise ValueError("Record the independent check and its boolean result")
    elif kind == "action":
        require("action_id", "action")
        if event["action"] == "manual_run_start":
            require("run_id")
        if event["action"] not in _ACTION_TYPES:
            raise ValueError("Unsupported human action")
    elif kind == "interval":
        require("actor")
        start, end = _parse_iso(event.get("start")), _parse_iso(event.get("end"))
        if not start or not end or end <= start:
            raise ValueError("Expected an increasing active interval")
    elif kind == "coverage":
        for field in ("action_coverage", "interval_coverage"):
            if event.get(field, "unknown") not in ("complete", "unknown", "incomplete"):
                raise ValueError(f"Invalid {field}")
    elif kind in ("policy_permission", "run_outcome"):
        require("run_id", "permission" if kind == "policy_permission" else "outcome")
    else:
        raise ValueError("Unsupported measurement kind")
    payload = json.dumps(event, sort_keys=True)
    inserted = conn.execute(
        """INSERT INTO measurement_events (project, batch_id, event_id, kind, payload, created_at)
           VALUES (?,?,?,?,?,?) ON CONFLICT(project, event_id) DO NOTHING""",
        (project, event["batch_id"], event["event_id"], kind, payload, _utc_now_iso()),
    )
    if not inserted.rowcount:
        old = conn.execute("SELECT payload FROM measurement_events WHERE project=? AND event_id=?",
                           (project, event["event_id"])).fetchone()
        if old[0] != payload:
            raise ValueError("Conflicting event ID")


def _destination_metrics(
    conn: sqlite3.Connection, keys: set[tuple[str, str]], cutoff: str, until: datetime,
) -> tuple[set[tuple[str, str]], set[tuple[str, str]], set[tuple[str, str, int]], dict[str, Any]]:
    """Fold immutable receipt and observer events for the selected task cohort."""
    integrated, verified = {}, set()
    actions, intervals = defaultdict(set), defaultdict(list)
    coverage = defaultdict(dict)
    assignments = defaultdict(set)
    abandoned, candidates = set(), set()
    destinations = {}
    assignments_by_batch = defaultdict(set)
    if keys and _has_table(conn, "measurement_events"):
        start_of_window = _parse_iso(cutoff)
        projects = {project for project, _ in keys}
        for project, batch, raw, created_at in conn.execute(
            "SELECT project, batch_id, payload, created_at FROM measurement_events ORDER BY sequence"
        ):
            if project not in projects:
                continue
            event = json.loads(raw)
            group = project, batch
            kind = event["kind"]
            if kind in ("assignment", "abandon", "candidate"):
                key = project, event["task_id"]
                if key in keys:
                    assignments[key].add(group)
                    if kind == "abandon":
                        abandoned.add(key)
                    if kind == "candidate" and event["passed"]:
                        candidates.add((*key, event["attempt_id"]))
            if kind in ("action", "integration"):
                timestamp = event.get("approved_at") if kind == "integration" else None
                action_time = _parse_iso(timestamp or created_at)
                if action_time and start_of_window <= action_time <= until:
                    actions[group].add((project, event["action_id"]))
            if kind == "integration":
                destination = event["destination_ref"], event["destination_sha"]
                if destinations.get(group) != destination:
                    for old_key in assignments_by_batch[group]:
                        if old_key in integrated and integrated[old_key][0] == group:
                            verified.discard(old_key)
                            del integrated[old_key]
                    assignments_by_batch[group].clear()
                    destinations[group] = destination
            if kind in ("integration", "verification"):
                for task, change in event["changes"].items():
                    key = project, task
                    if key not in keys:
                        continue
                    receipt = group, event["destination_ref"], event["destination_sha"], change
                    if kind == "integration":
                        if integrated.get(key) != receipt:
                            verified.discard(key)
                        integrated[key] = receipt
                        assignments[key].add(group)
                        assignments_by_batch[group].add(key)
                    elif integrated.get(key) == receipt:
                        if event["passed"]:
                            verified.add(key)
                        else:
                            verified.discard(key)
            elif kind == "coverage":
                for field in ("action_coverage", "interval_coverage"):
                    if field in event:
                        coverage[group][field] = event[field]
            elif kind == "interval":
                start = max(start_of_window, _parse_iso(event["start"]))
                end = min(until, _parse_iso(event["end"]))
                if start < end:
                    intervals[group].append((event["actor"], start, end))

    # Keep failed/ungraded work in the cohort. Unmapped tasks have unknown coverage.
    groups = {group for task in keys for group in assignments[task] or {task}}

    def complete(field):
        return bool(groups) and all(coverage[g].get(field) == "complete" for g in groups)

    batch_coverage = [
        {"project": group[0], "batch_id": group[1],
         "action_coverage": coverage[group].get("action_coverage", "unknown"),
         "interval_coverage": coverage[group].get("interval_coverage", "unknown")}
        for group in sorted(groups)
    ]

    # A stable change may appear in more than one receipt after a retry.
    changes = {(*key, integrated[key][3]): key for key in verified}
    verified = set(changes.values())
    count = len({(key[0], *integrated[key][1:3]) for key in verified})
    interventions = len({action for group in groups for action in actions[group]})
    seconds = 0.0
    ends = {}
    for actor, start, end in sorted(pair for group in groups for pair in intervals[group]):
        last = ends.get(actor, start)
        if end > last:
            seconds += (end - max(start, last)).total_seconds()
            ends[actor] = end

    def per_merge(value, field):
        if not count:
            return None
        return value / count if complete(field) else "unknown"

    return verified, abandoned, candidates, {
        "batch_coverage": batch_coverage,
        "tasks_destination_integrated": len(integrated),
        "tasks_final_merged": len(verified),
        "final_merge_count": count,
        "verified_changes_per_merge": _ratio(len(verified), count),
        "action_coverage": "complete" if complete("action_coverage") else "unknown",
        "interval_coverage": "complete" if complete("interval_coverage") else "unknown",
        "human_interventions": interventions if interventions or complete("action_coverage") else "unknown",
        "observed_active_minutes": seconds / 60,
        "active_human_minutes": seconds / 60 if complete("interval_coverage") else "unknown",
        "human_interventions_per_final_merge": per_merge(interventions, "action_coverage"),
        "active_human_minutes_per_final_merge": per_merge(seconds / 60, "interval_coverage"),
    }


def _time_and_friction(conn: sqlite3.Connection, cutoff: str, project: str | None, until: datetime) -> dict[str, Any]:
    result: dict[str, Any] = {
        "tasks_total": 0,
        "tasks_started": 0, "attempts": 0, "attempts_started": 0, "attempts_verified": 0,
        "tasks_verified": 0, "tasks_wave_integrated": 0, "tasks_abandoned": 0,
        "tasks_unresolved": 0, "automated_needs_you_events": 0,
        **_destination_metrics(conn, set(), cutoff, until)[3],
        "median_wall_sec": None,
        "phase_medians_sec": {p: None for p in _PHASES},
        "attention_requests_per_task": 0.0,
    }
    if not _has_table(conn, "tasks"):
        return result
    clauses = ["created_at >= ?"]
    params: list[Any] = [cutoff]
    if project is not None:
        clauses.append("project = ?")
        params.append(project)
    attempt = "attempt_id" if "attempt_id" in _columns(conn, "tasks") else "1"
    tasks = _rows(
        conn,
        f"SELECT project, task_id, state, tier, started_at, completed_at, created_at, {attempt} AS attempt FROM tasks"
        + _where(clauses),
        params,
    )
    result["tasks_total"] = len(tasks)
    if not tasks:
        return result
    keys = {(t["project"], t["task_id"]) for t in tasks}
    events: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    if _has_table(conn, "task_events"):
        ev_params: list[Any] = []
        ev_clause = ""
        if project is not None:
            ev_clause = " WHERE project = ?"
            ev_params.append(project)
        for ev in _rows(
            conn,
            "SELECT project, task_id, to_state, source, created_at FROM task_events"
            + ev_clause + " ORDER BY event_id",
            ev_params,
        ):
            key = (ev["project"], ev["task_id"])
            if key in keys:
                events[key].append(ev)

    walls: list[float] = []
    phases: dict[str, list[float]] = {p: [] for p in _PHASES}
    touches = 0
    final, abandoned, passed, destination = _destination_metrics(conn, keys, cutoff, until)
    result.update(destination)
    waves = set()
    if {"project", "task_id", "category", "status"} <= _columns(conn, "decisions"):
        waves = set(map(tuple, conn.execute(
            "SELECT project, task_id FROM decisions WHERE category='wave_merge' AND status='active'"
        ))) & keys
    result["tasks_started"] = len(keys)
    result["attempts_started"] = sum(t["attempt"] for t in tasks)
    result["attempts"] = result["attempts_started"]
    result["attempts_verified"] = len(passed)
    result["tasks_verified"] = len({(p, t) for p, t, _ in passed})
    for task in tasks:
        key = (task["project"], task["task_id"])
        evs = events.get(key, [])
        start = _parse_iso(task["started_at"]) or (_parse_iso(evs[0]["created_at"]) if evs else None)
        end = _parse_iso(task["completed_at"]) or (_parse_iso(evs[-1]["created_at"]) if evs else None)
        if start and end and end >= start:
            walls.append((end - start).total_seconds())
        per_phase: dict[str, float] = defaultdict(float)
        for cur_ev, nxt in zip(evs, evs[1:]):
            phase = _PHASE_BY_STATE.get(str(cur_ev["to_state"]))
            t0, t1 = _parse_iso(cur_ev["created_at"]), _parse_iso(nxt["created_at"])
            if phase and t0 and t1 and t1 >= t0:
                per_phase[phase] += (t1 - t0).total_seconds()
        for phase, secs in per_phase.items():
            phases[phase].append(secs)
        touches += sum(1 for ev in evs if ev["to_state"] == "needs_you")
        if any(ev["source"] == "wave_merge" for ev in evs):
            waves.add(key)
        if task["state"] == "abandoned" or any(ev["source"] == "abandon" for ev in evs):
            abandoned.add(key)
    result["tasks_wave_integrated"] = len(waves)
    result["tasks_abandoned"] = len(abandoned - final)
    result["tasks_unresolved"] = len(keys - final - abandoned)
    result["automated_needs_you_events"] = touches
    result["median_wall_sec"] = _median(walls)
    result["phase_medians_sec"] = {p: _median(v) for p, v in phases.items()}
    result["attention_requests_per_task"] = round(touches / len(tasks), 2)
    return result


# ---------------------------------------------------------------- section 2


def _telemetry_trust(
    conn: sqlite3.Connection, cutoff: str, project: str | None, now: datetime,
) -> dict[str, Any]:
    """How far the token section can be trusted: freshness, task coverage and excluded rows."""
    reader = TelemetryReadFilter(conn)
    freshness = get_telemetry_freshness(conn, now=now)
    clauses, params = ["ts >= ?"], [cutoff]
    if project is not None:
        clauses.append("project = ?")
        params.append(project)
    has_turns = _has_table(conn, "token_turns")
    return {
        "telemetry_freshness": freshness,
        "task_attribution_coverage": summarize_task_attribution(
            conn, since=cutoff, project=project, freshness=freshness),
        "excluded_foreign_rows": reader.excluded(clauses, params) if has_turns else 0,
        "excluded_foreign_tool_rows": (
            reader.excluded(clauses, params, tools=True)
            if has_turns and _has_table(conn, "tool_telemetry") else 0),
    }


def _tokens_and_cost(conn: sqlite3.Connection, cutoff: str, project: str | None) -> dict[str, Any]:
    reader = TelemetryReadFilter(conn)
    result: dict[str, Any] = {
        "total_tokens": 0,
        "weighted_cost_usd": 0.0,
        "cache_hit_ratio": 0.0,
        "by_harness": {},
        "by_model": {},
        "by_role": {},
        "tool_buckets": {},
    }
    clauses = ["ts >= ?"]
    params: list[Any] = [cutoff]
    if project is not None:
        clauses.append("project = ?")
        params.append(project)
    if _has_table(conn, "token_turns"):
        tt_clauses = clauses + (
            ["COALESCE(superseded, 0) = 0"] if "superseded" in _columns(conn, "token_turns") else []
        )
        turn_where, turn_params = reader.where(tt_clauses, params)
        turns = _rows(
            conn,
            "SELECT harness, role, model, COALESCE(SUM(input_tokens),0) AS inp, "
            "COALESCE(SUM(cache_create_tokens),0) AS cre, COALESCE(SUM(cache_read_tokens),0) AS rd, "
            "COALESCE(SUM(output_tokens),0) AS outp, COALESCE(SUM(total_tokens),0) AS tot "
            "FROM token_turns" + turn_where
            + " GROUP BY harness, role, model",
            turn_params,
        )
        buckets: dict[str, dict[str, dict[str, Any]]] = {"by_harness": {}, "by_model": {}, "by_role": {}}
        total = cost = inp = cre = rd = 0
        for row in turns:
            row_cost = _weighted_cost_usd(str(row["model"]), row["inp"], row["cre"], row["rd"], row["outp"])
            total += row["tot"]
            cost += row_cost
            inp, cre, rd = inp + row["inp"], cre + row["cre"], rd + row["rd"]
            role = "planner" if "plan" in str(row["role"] or "").lower() else "executor"
            for bucket, name in (
                ("by_harness", str(row["harness"] or "unknown")),
                ("by_model", str(row["model"] or "unknown")),
                ("by_role", role),
            ):
                slot = buckets[bucket].setdefault(name, {"total_tokens": 0, "weighted_cost_usd": 0.0})
                slot["total_tokens"] += row["tot"]
                slot["weighted_cost_usd"] = round(slot["weighted_cost_usd"] + row_cost, 4)
        result.update(buckets)
        result["total_tokens"] = int(total)
        result["weighted_cost_usd"] = round(cost, 4)
        result["cache_hit_ratio"] = _ratio(rd, inp + cre + rd) or 0.0
    if _has_table(conn, "tool_telemetry") and _has_table(conn, "token_turns"):
        tool_where, tool_params = reader.where(clauses, params, tools=True)
        result["tool_buckets"] = {
            str(r["tool_class"] or "other"): {
                "calls": int(r["calls"]), "output_bytes": int(r["bytes"]), "duration_ms": int(r["ms"]),
            }
            for r in _rows(
                conn,
                "SELECT tool_class, COALESCE(SUM(call_count),0) AS calls, "
                "COALESCE(SUM(output_bytes),0) AS bytes, COALESCE(SUM(duration_ms),0) AS ms "
                "FROM tool_telemetry" + tool_where + " GROUP BY tool_class ORDER BY calls DESC",
                tool_params,
            )
        }
    return result


# ---------------------------------------------------------------- section 3


def _review_health(conn: sqlite3.Connection, cutoff: str, project: str | None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "total_reviews": 0,
        "first_pass_approve_rate": None,
        "round3_plus_rate": None,
        "resolution_rate": None,
        "false_block_rate": None,
        "fold_induced_churn": 0,
        "missed_real_defect": 0,
        "downgraded_total": 0,
        "by_critic": {},
        "_tasks_reviewed": 0,
        "_excluded_files": 0,
        "_product_files": 0,
        "_first_pass": {},
    }
    if not _has_table(conn, "critic_reviews"):
        return result
    cols = _columns(conn, "critic_reviews")
    clauses = ["created_at >= ?"]
    params: list[Any] = [cutoff]
    if "superseded" in cols:
        clauses.append("COALESCE(superseded, 0) = 0")
    if project is not None:
        clauses.append("project = ?")
        params.append(project)
    extra = [c for c in ("diff_chars", "product_files", "excluded_files", "downgraded_count") if c in cols]
    reviews = _rows(
        conn,
        "SELECT project, task_id, round_num, reviewer, model, verdict"
        + "".join(f", {c}" for c in extra)
        + " FROM critic_reviews" + _where(clauses) + " ORDER BY round_num, review_id",
        params,
    )
    result["total_reviews"] = len(reviews)
    by_task: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    by_critic: dict[str, dict[str, Any]] = {}
    for rev in reviews:
        by_task[(rev["project"], rev["task_id"])].append(rev)
        result["downgraded_total"] += int(rev.get("downgraded_count") or 0)
        result["_excluded_files"] += int(rev.get("excluded_files") or 0)
        result["_product_files"] += int(rev.get("product_files") or 0)
        name = f"{rev['reviewer'] or 'unknown'}/{rev['model'] or 'unknown'}"
        slot = by_critic.setdefault(name, {"reviews": 0, "approvals": 0})
        slot["reviews"] += 1
        slot["approvals"] += 1 if rev["verdict"] == "approve" else 0
    first_approved = round3 = 0
    first_pass_tasks = 0
    for key, revs in by_task.items():
        round3 += 1 if max(int(r["round_num"] or 0) for r in revs) >= 3 else 0
        # First pass means a real round-1 review inside the window; a round 2+ review whose
        # round 1 fell before the cutoff is never treated as first-pass.
        first = next((r for r in revs if int(r["round_num"] or 0) == 1), None)
        if first is None:
            continue
        first_pass_tasks += 1
        result["_first_pass"][key] = first
        first_approved += 1 if first["verdict"] == "approve" else 0
    n_tasks = len(by_task)
    result["_tasks_reviewed"] = n_tasks
    result["first_pass_approve_rate"] = _ratio(first_approved, first_pass_tasks)
    result["round3_plus_rate"] = _ratio(round3, n_tasks)

    if _has_table(conn, "critic_findings"):
        fcols = _columns(conn, "critic_findings")
        if {"reviewer", "model", "severity", "disposition", "created_at"} <= fcols:
            source, active = active_findings_source(conn)
            fclauses = ["f.created_at >= ?", "COALESCE(f.disposition, 'pending') != 'pending'"]
            fparams: list[Any] = [cutoff]
            if project is not None and "project" in fcols:
                fclauses.append("f.project = ?")
                fparams.append(project)
            frows = _rows(
                conn,
                "SELECT f.reviewer AS reviewer, f.model AS model, f.severity AS severity, "
                f"f.disposition AS disposition FROM {source}" + _where(fclauses) + active,
                fparams,
            )
            triples = [(str(r["severity"] or "").lower(), str(r["disposition"]), "") for r in frows]
            # Retain historical labels as diagnostics, never as evidence of false blocks.
            result["fold_induced_churn"] = sum(t[1] == "fold_induced_churn" for t in triples)
            overall = _finding_metrics([t for t in triples if t[1] != "fold_induced_churn"])
            for key in ("resolution_rate", "false_block_rate", "missed_real_defect"):
                result[key] = overall[key]
            groups: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
            for r, t in zip(frows, triples):
                if t[1] == "fold_induced_churn":
                    continue
                groups[f"{r['reviewer'] or 'unknown'}/{r['model'] or 'unknown'}"].append(t)
            for name, sel in groups.items():
                by_critic.setdefault(name, {"reviews": 0, "approvals": 0}).update(_finding_metrics(sel))
    result["by_critic"] = dict(sorted(by_critic.items()))
    return result


# ---------------------------------------------------------------- section 5


def _bloat_audit(
    conn: sqlite3.Connection, now: datetime, managed_files: Sequence[Path],
) -> dict[str, Any]:
    audit: dict[str, Any] = {
        "active_lessons_by_repo": {},
        "over_cap_repos": [],
        "stale_lesson_candidates": [],
        "net_negative_rules": [],
        "managed_file_budgets": [],
    }
    if _has_table(conn, "lessons"):
        approved = _rows(
            conn, "SELECT * FROM lessons WHERE status = 'approved' ORDER BY lesson_id",
        )
        counts: dict[str, int] = defaultdict(int)
        for lesson in approved:
            counts[str(lesson["repo"] or "(global)")] += 1
            created = _parse_iso(lesson.get("last_triggered_at") or lesson.get("last_hit_at") or lesson["created_at"])
            if (
                lesson["tier"] != "pinned"
                and lesson.get("kind") not in _PROSE_LESSON_KINDS
                and not lesson.get("hit_count")
                and created is not None
                and now - created > timedelta(days=LESSON_TTL_DAYS)
            ):
                audit["stale_lesson_candidates"].append({
                    "lesson_id": lesson["lesson_id"],
                    "repo": lesson["repo"],
                    "summary": lesson["summary"],
                    "age_days": (now - created).days,
                })
        audit["active_lessons_by_repo"] = dict(sorted(counts.items()))
        audit["over_cap_repos"] = sorted(r for r, n in counts.items() if n > MAX_ACTIVE_LESSONS_PER_REPO)
    if _has_table(conn, "rule_metrics"):
        cols = _columns(conn, "rule_metrics")
        if {"rule_key", "invocations", "saves", "friction"} <= cols:
            audit["net_negative_rules"] = _rows(
                conn,
                "SELECT rule_key, "
                + ("repo" if "repo" in cols else "NULL AS repo")
                + ", invocations, saves, friction FROM rule_metrics "
                "WHERE invocations >= ? AND friction > saves ORDER BY (friction - saves) DESC, rule_key",
                (NET_NEGATIVE_MIN_INVOCATIONS,),
            )
    for path in managed_files:
        p = Path(path)
        try:
            lines = len(p.read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeDecodeError):
            lines = None
        audit["managed_file_budgets"].append({
            "path": str(p),
            "lines": lines,
            "budget": MAX_MANAGED_PROFILE_LINES,
            "over_budget": lines is not None and lines > MAX_MANAGED_PROFILE_LINES,
        })
    return audit


# ---------------------------------------------------------------- section 4


def _recommendations(
    conn: sqlite3.Connection,
    cutoff: str,
    project: str | None,
    time_sec: Mapping[str, Any],
    tokens: Mapping[str, Any],
    review: Mapping[str, Any],
) -> list[dict[str, Any]]:
    recs: list[dict[str, Any]] = []

    def add(code: str, severity: str, title: str, evidence: str, action: str) -> None:
        recs.append({"code": code, "severity": severity, "title": title, "evidence": evidence, "action": action})

    excluded, product = review["_excluded_files"], review["_product_files"]
    if (
        review["total_reviews"] >= EVIDENCE_BLOAT_MIN_REVIEWS
        and excluded + product > 0
        and excluded / (excluded + product) > EVIDENCE_BLOAT_RATIO
    ):
        add("evidence_bloat", "medium", "Reviews are padded with excluded files",
            f"{excluded} of {excluded + product} reviewed files were excluded "
            f"({excluded / (excluded + product):.0%}).",
            "Add the generated and evidence paths to the review exclude list.")

    if _has_table(conn, "tasks"):
        clauses = ["created_at >= ?", "tier = 2"]
        params: list[Any] = [cutoff]
        if project is not None:
            clauses.append("project = ?")
            params.append(project)
        tier2 = {(r["project"], r["task_id"]) for r in _rows(
            conn, "SELECT project, task_id FROM tasks" + _where(clauses), params)}
        tiny = sum(
            1 for key, first in review["_first_pass"].items()
            if key in tier2 and first["verdict"] == "approve"
            and first.get("diff_chars") is not None and int(first["diff_chars"]) < OVER_TIER_DIFF_CHARS
        )
        if len(tier2) >= OVER_TIER_MIN_TASKS and tiny / len(tier2) >= OVER_TIER_SHARE:
            add("over_tiering", "medium", "Tier 2 is used for tiny, clean changes",
                f"{tiny} of {len(tier2)} Tier 2 tasks had a diff under {OVER_TIER_DIFF_CHARS} chars "
                "and passed review in round 1.",
                "Cut small tasks as Tier 1 (deterministic checks only).")

    r3 = review["round3_plus_rate"]
    if r3 is not None and r3 > ROUND3_PLUS_RATE and review["_tasks_reviewed"] >= 3:
        add("high_review_churn", "high", "Review loops run too long",
            f"Round 3+ rate {r3:.0%}.",
            "Tighten packet scope and fold fewer changes per review round.")

    for name, stats in review["by_critic"].items():
        resolved = stats.get("resolved_blockers") or 0
        rate = stats.get("false_block_rate")
        if resolved >= FALSE_BLOCK_MIN_RESOLVED and rate is not None and rate > FALSE_BLOCK_RATE:
            add("high_false_block_rate", "high", f"Critic {name} blocks on non-bugs",
                f"{stats['false_block_count']} of {resolved} resolved blockers were noise or churn ({rate:.0%}).",
                "Narrow this critic's prompt or switch the reviewer for this repo.")
            break

    wall = time_sec["median_wall_sec"]
    wait = time_sec["phase_medians_sec"].get("human_wait")
    touches = time_sec["attention_requests_per_task"]
    if (wall and wait is not None and wait / wall > HUMAN_WAIT_SHARE) or touches > ATTENTION_REQUESTS_PER_TASK:
        share = f"{wait / wall:.0%}" if wall and wait is not None else "n/a"
        add("high_human_wait", "high", "Tasks wait on a human too often",
            f"Median human wait is {share} of wall time; {touches} attention requests per task.",
            "Pre-approve routine decisions in the packet and batch questions.")

    total = tokens["total_tokens"]
    if total > LOW_CACHE_MIN_TOKENS and tokens["cache_hit_ratio"] < LOW_CACHE_HIT_RATIO:
        add("low_cache_hit", "medium", "Prompt cache is underused",
            f"Cache hit ratio {tokens['cache_hit_ratio']:.0%} over {total:,} tokens.",
            "Keep prompt prefixes stable and avoid long idle gaps between turns.")

    buckets = tokens["tool_buckets"]
    calls = sum(b["calls"] for b in buckets.values())
    poll = buckets.get("wait_poll", {}).get("calls", 0)
    if calls >= WAIT_POLL_MIN_CALLS and poll / calls > WAIT_POLL_SHARE:
        add("wait_poll_waste", "low", "Polling dominates tool calls",
            f"{poll} of {calls} tool calls ({poll / calls:.0%}) were wait/poll calls.",
            "Use blocking waits or event hooks instead of repeated polling.")

    recs.sort(key=lambda r: (_SEVERITY_RANK[r["severity"]], r["code"]))
    return recs[:MAX_RECOMMENDATIONS]


# ---------------------------------------------------------------- public API


def build_insights_report(
    connection: sqlite3.Connection,
    *,
    since_days: int = 7,
    project: str | None = None,
    now_iso: str | None = None,
    managed_files: Sequence[Path] = (),
) -> dict[str, Any]:
    """Build the five-section insights report from SQLite alone (no LLM calls)."""
    now = _parse_iso(now_iso) if now_iso else datetime.now(timezone.utc)
    if now is None:
        raise ValueError(f"Invalid now_iso {now_iso!r}")
    cutoff = _iso(now - timedelta(days=int(since_days)))
    time_sec = _time_and_friction(connection, cutoff, project, now)
    tokens = _tokens_and_cost(connection, cutoff, project)
    review = _review_health(connection, cutoff, project)
    recs = _recommendations(connection, cutoff, project, time_sec, tokens, review)
    review_public = {k: v for k, v in review.items() if not k.startswith("_")}
    return {
        "generated_at": _iso(now),
        "since_days": int(since_days),
        "project": project,
        "time_and_friction": time_sec,
        "tokens_and_cost": tokens,
        **_telemetry_trust(connection, cutoff, project, now),
        "review_health": review_public,
        "recommendations": recs,
        "bloat_audit": _bloat_audit(connection, now, managed_files),
    }


def _pct(value: Any) -> str:
    return "n/a" if value is None else f"{value * 100:.0f}%"


def _dur(seconds: Any) -> str:
    if seconds is None:
        return "n/a"
    seconds = float(seconds)
    if seconds >= 3600:
        return f"{seconds / 3600:.1f}h"
    if seconds >= 60:
        return f"{seconds / 60:.0f}m"
    return f"{seconds:.0f}s"


def render_insights_text(report: Mapping[str, Any], *, include_prune: bool = False) -> str:
    """Render a compact CLI report; append the bloat audit when `include_prune` is set."""
    t, k, r = report["time_and_friction"], report["tokens_and_cost"], report["review_health"]
    scope = f" · {report['project']}" if report.get("project") else ""
    lines = [f"Pitloop Insights · last {report['since_days']}d{scope}", ""]
    ph = t["phase_medians_sec"]
    lines += [
        "Time & friction",
        f"  tasks {t['tasks_total']} (verified {t['tasks_verified']}, wave {t['tasks_wave_integrated']}, final {t['tasks_final_merged']}) · median wall {_dur(t['median_wall_sec'])}"
        f" · attention requests/task {t['attention_requests_per_task']}",
        f"  attempts {t['attempts']} · destination tasks {t['tasks_destination_integrated']} · "
        f"verified merges {t['final_merge_count']} · abandoned {t['tasks_abandoned']} · unresolved {t['tasks_unresolved']}",
        f"  interventions/final merge {t['human_interventions_per_final_merge']} · "
        f"active minutes/final merge {t['active_human_minutes_per_final_merge']}",
        "  phases: " + " · ".join(f"{p} {_dur(ph.get(p))}" for p in _PHASES),
        "",
        "Tokens & cost",
        f"  {k['total_tokens']:,} tokens · ~${k['weighted_cost_usd']:.2f} weighted · cache hit {_pct(k['cache_hit_ratio'])}",
        "  " + describe_telemetry(
            report["telemetry_freshness"],
            report["excluded_foreign_rows"] + report["excluded_foreign_tool_rows"],
            report["task_attribution_coverage"]),
    ]
    for label in ("by_role", "by_harness"):
        if k[label]:
            lines.append("  " + label[3:] + ": " + ", ".join(
                f"{n} {v['total_tokens']:,}" for n, v in sorted(k[label].items())))
    if k["tool_buckets"]:
        lines.append("  tools: " + ", ".join(f"{n} {v['calls']}" for n, v in list(k["tool_buckets"].items())[:5]))
    lines += [
        "",
        "Review health",
        f"  reviews {r['total_reviews']} · first-pass approve {_pct(r['first_pass_approve_rate'])}"
        f" · round 3+ {_pct(r['round3_plus_rate'])}",
        f"  resolution {_pct(r['resolution_rate'])} · false-block {_pct(r['false_block_rate'])}"
        f" · historical fold labels {r['fold_induced_churn']} · recorded miss labels {r['missed_real_defect']}"
        f" · downgraded {r['downgraded_total']}",
        "",
        "Recommendations",
    ]
    if report["recommendations"]:
        for i, rec in enumerate(report["recommendations"], 1):
            lines += [f"  {i}. [{rec['severity']}] {rec['title']}", f"     {rec['evidence']}", f"     -> {rec['action']}"]
    else:
        lines.append("  none: no threshold crossed")
    if include_prune:
        a = report["bloat_audit"]
        lines += ["", "Bloat & cleanup audit"]
        lines.append("  active lessons: " + (", ".join(
            f"{n} {c}/{MAX_ACTIVE_LESSONS_PER_REPO}" for n, c in a["active_lessons_by_repo"].items()) or "none"))
        if a["over_cap_repos"]:
            lines.append("  over cap: " + ", ".join(a["over_cap_repos"]))
        lines.append(f"  stale lessons (>{LESSON_TTL_DAYS}d idle): {len(a['stale_lesson_candidates'])}")
        for item in a["stale_lesson_candidates"][:5]:
            lines.append(f"    #{item['lesson_id']} {item['summary']} ({item['age_days']}d)")
        lines.append(f"  net-negative rules: {len(a['net_negative_rules'])}")
        for rule in a["net_negative_rules"][:5]:
            lines.append(f"    {rule['rule_key']}: friction {rule['friction']} > saves {rule['saves']}"
                         f" over {rule['invocations']} runs")
        for budget in a["managed_file_budgets"]:
            used = "unreadable" if budget["lines"] is None else f"{budget['lines']}/{budget['budget']} lines"
            lines.append(f"  {budget['path']}: {used}" + (" OVER BUDGET" if budget["over_budget"] else ""))
    return "\n".join(lines) + "\n"
