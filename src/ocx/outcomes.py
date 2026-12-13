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
