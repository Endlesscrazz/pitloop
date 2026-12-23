"""Persist lifecycle events and publish the UI snapshot after each change."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
import contextlib
from dataclasses import dataclass, fields, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from .contracts import build_contract
from .harnesses import HARNESS_NAME_RE, is_canonical_harness
from .reconciler import STATE_PRIORITY, state_snapshot_lock, write_state_atomic
from .admission import FAILED, PUBLISHED, set_evidence_state, supersede_task_evidence
from .schema import (
    ALLOWED_TRANSITIONS, GOAL_CONTRACT_COLUMNS, LEDGER_TABLES_DDL, LIFECYCLE_TO_UI_STATE, STATE_VERSION,
    GoalSummary, LifecycleState, ManagedTask, StateSnapshot, TaskContract,
    TaskEventRecord, TaskSnapshot, admission_schema_is_current, apply_ledger_pragmas, assert_database_not_retired,
    ddl_transaction, ensure_admission_schema, ensure_runtime_bindings_schema, execute_ddl_script,
    schema_is_current,
)
from .workspace_profiles import resolve_telemetry_scope


class InvalidTransitionError(ValueError):
    """The requested lifecycle change is not allowed."""


class TaskNotFoundError(LookupError):
    """No task matches the requested identity."""


class StaleAttemptError(InvalidTransitionError):
    """A completion from a superseded attempt tried to change the active attempt."""


class StaleContractError(StaleAttemptError):
    """A completion bound to an older contract tried to change the current one."""


# Contract terms whose change voids all earlier gate evidence.
MATERIAL_CONTRACT_TERMS = ("tier", "acceptance_cmd", "allowed_paths", "base_sha", "base_ref")


class GoalNotFoundError(LookupError):
    """No goal matches the requested identifier."""


_GOAL_ID_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
VALID_GOAL_STATUSES = ("active", "done", "paused")


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    try:
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,),
        ).fetchone() is not None
    except sqlite3.Error:
        return False


RUNTIME_HEALTH_VALUES = ("live", "unknown", "closed")


def runtime_binding_view(connection: sqlite3.Connection) -> dict[tuple[str, str], dict[str, Any]]:
    """Snapshot fields of each task's latest session-qualified runtime binding (CP03).

    Keyed by (project, task_id); only the task's current attempt counts. A legacy sessionless
    binding, a superseded latest binding, or an active binding the task row no longer points at
    contributes nothing, so those snapshots stay byte-identical. {} on legacy databases.
    """
    if not _table_exists(connection, "task_runtime_bindings"):
        return {}
    try:
        rows = connection.execute(
            "SELECT b.project, b.task_id, b.binding_version, b.herdr_session, b.pane_id, b.status, "
            "b.runtime_health, t.herdr_pane_id AS task_pane "
            "FROM task_runtime_bindings b JOIN tasks t ON t.project = b.project AND t.task_id = b.task_id "
            "AND COALESCE(t.attempt_id, 1) = b.attempt_id "
            "ORDER BY b.project, b.task_id, b.binding_version"
        ).fetchall()
    except sqlite3.Error:
        return {}
    latest: dict[tuple[str, str], Any] = {}
    for row in rows:
        latest[(str(row[0]), str(row[1]))] = row
    view: dict[tuple[str, str], dict[str, Any]] = {}
    for key, row in latest.items():
        session, pane, status = str(row[3] or ""), str(row[4] or ""), str(row[5] or "")
        if not session or status == "superseded":
            continue
        if status == "active" and pane != (row[7] or ""):
            continue
        view[key] = {
            "herdr_session": session,
            "binding_version": int(row[2]),
            "runtime_health": str(row[6] or "live"),
            "pane_id": pane,
            "binding_status": status,
        }
    return view


SNAPSHOT_BINDING_FIELDS = ("herdr_session", "binding_version", "runtime_health")


class RuntimeAddressError(RuntimeError):
    """A task's pane and its active runtime binding disagree (mismatched ownership)."""


def _missing_bindings_table(error: BaseException) -> bool:
    """Only a genuinely absent legacy `task_runtime_bindings` table counts as missing."""
    return isinstance(error, sqlite3.OperationalError) and str(error).strip().lower().startswith(
        "no such table: task_runtime_bindings",
    )


_RUNTIME_ROW_BINDING = (
    ("binding_version", "rb_binding_version"), ("herdr_session", "rb_herdr_session"),
    ("pane_id", "rb_pane_id"), ("status", "rb_status"), ("runtime_health", "rb_runtime_health"),
)


def task_runtime_rows(
    connection: sqlite3.Connection, *, project: str | None = None, task_id: str | None = None,
    include_archived: bool = True,
) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """Each task row with its current attempt's runtime binding, read in ONE SQLite statement (CP03).

    One `tasks LEFT JOIN task_runtime_bindings` query (one consistent statement snapshot), so a
    concurrent rebind can never pair one pane with another binding's session. The binding is
    the attempt's active one, else its latest (None when the task has none). Only a legacy
    database that genuinely lacks `task_runtime_bindings` falls back to the `tasks`-only query;
    every other storage error (lock, busy, I/O, corruption) propagates: fail closed.
    """
    clauses: list[str] = []
    parameters: list[Any] = []
    for column, value in (("project", project), ("task_id", task_id)):
        if value is not None:
            clauses.append(f"t.{column} = ?")
            parameters.append(value)
    if not include_archived:
        clauses.append("t.state != 'archived'")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    order = " ORDER BY t.updated_at DESC, t.project, t.task_id"
    joined = (
        "SELECT t.*, " + ", ".join(f"b.{column} AS {alias}" for column, alias in _RUNTIME_ROW_BINDING)
        + " FROM tasks t LEFT JOIN task_runtime_bindings b ON b.project = t.project AND b.task_id = t.task_id "
        "AND b.attempt_id = COALESCE(t.attempt_id, 1) AND b.binding_version = ("
        "SELECT x.binding_version FROM task_runtime_bindings x WHERE x.project = t.project "
        "AND x.task_id = t.task_id AND x.attempt_id = COALESCE(t.attempt_id, 1) "
        "ORDER BY (x.status = 'active') DESC, x.binding_version DESC LIMIT 1)"
        + where + order
    )
    try:
        rows = connection.execute(joined, parameters).fetchall()
    except sqlite3.Error as error:
        if not _missing_bindings_table(error):
            raise
        rows = connection.execute("SELECT t.* FROM tasks t" + where + order, parameters).fetchall()
        return [(dict(row), None) for row in rows]
    result: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for row in rows:
        payload = dict(row)
        binding = {name: payload.pop(alias, None) for name, alias in _RUNTIME_ROW_BINDING}
        result.append((payload, binding if binding["binding_version"] is not None else None))
    return result


def _binding_snapshot_fields(task_pane: Any, binding: Mapping[str, Any] | None) -> dict[str, Any]:
    """The `runtime_binding_view` entry of one joined (task, binding) row ({} when none).

    A legacy sessionless binding, a superseded latest binding, or an active binding the task
    row no longer points at contributes nothing, so those snapshots stay byte-identical.
    """
    if binding is None:
        return {}
    session, pane, status = str(binding["herdr_session"] or ""), str(binding["pane_id"] or ""), str(binding["status"] or "")
    if not session or status == "superseded":
        return {}
    if status == "active" and pane != (task_pane or ""):
        return {}
    return {
        "herdr_session": session,
        "binding_version": int(binding["binding_version"]),
        "runtime_health": str(binding["runtime_health"] or "live"),
        "pane_id": pane,
        "binding_status": status,
    }


@dataclass(frozen=True)
class TaskRuntimeAddress:
    """Where a task-directed command targets a task, read in one statement (CP03)."""

    project: str
    task_id: str
    pane_id: str | None
    herdr_session: str | None  # None only for a legacy (sessionless) or unbound pane
    binding_version: int | None
    runtime_health: str | None
    # Status of the current attempt's active-else-latest binding (None: never bound). A task
    # without a pane whose binding is `closed`/`superseded` LOST its pane: never a stale target.
    binding_status: str | None = None

    @property
    def ownership_lost(self) -> bool:
        return self.pane_id is None and self.binding_status in ("closed", "superseded")


def task_runtime_address(connection: sqlite3.Connection, project: str, task_id: str) -> TaskRuntimeAddress | None:
    """The task's (pane, session, binding_version, runtime_health) from ONE joined read; None if no task.

    An active binding of the current attempt supplies the session, version and health of that
    same row; one that names a different pane than the task row raises RuntimeAddressError
    (never silently stripped to a bare pane). A task with no active binding is legacy
    (sessionless). Storage errors propagate (fail closed, see `task_runtime_rows`).
    """
    rows = task_runtime_rows(connection, project=project, task_id=task_id)
    if not rows:
        return None
    task, binding = rows[0]
    pane = task.get("herdr_pane_id") or None
    status = str(binding["status"] or "") or None if binding is not None else None
    if pane is None or binding is None or binding["status"] != "active":
        return TaskRuntimeAddress(str(task["project"]), str(task["task_id"]), pane, None, None, None, status)
    if str(binding["pane_id"] or "") != pane:
        raise RuntimeAddressError(
            f"{task['project']}/{task['task_id']}: task pane {pane} disagrees with its active runtime binding "
            f"{binding['herdr_session'] or ''}/{binding['pane_id']} (version {binding['binding_version']})"
        )
    return TaskRuntimeAddress(
        str(task["project"]), str(task["task_id"]), pane, _clean_session(binding["herdr_session"]) or None,
        int(binding["binding_version"]), str(binding["runtime_health"] or "live"), "active",
    )


def snapshot_target_problem(
    connection: sqlite3.Connection, project: str, task_id: str, herdr_session: str | None, pane_id: str,
) -> str | None:
    """Why a `state.json` (session, pane) must NOT be targeted for this task; None when it may (CP03).

    ONE SQLite statement reads this task's current-attempt bindings and every task holding
    `pane_id` (row pane or active binding). Refused when this task lost its pane (no pane, a
    closed/superseded binding of its current attempt) or when ANY other task currently owns
    that pane in the same session (a known, different session on both sides only shares the
    pane ID). Storage errors propagate (fail closed); a legacy database without the bindings
    table checks the `tasks` rows only.
    """
    session = _clean_session(herdr_session)
    joined = (
        "SELECT t.project, t.task_id, t.herdr_pane_id, t.state, b.herdr_session, b.pane_id, b.status "
        "FROM tasks t LEFT JOIN task_runtime_bindings b ON b.project = t.project AND b.task_id = t.task_id "
        "AND b.attempt_id = COALESCE(t.attempt_id, 1) "
        "WHERE t.herdr_pane_id = ? OR (b.status = 'active' AND b.pane_id = ?) OR (t.project = ? AND t.task_id = ?)"
    )
    try:
        rows = connection.execute(joined, (pane_id, pane_id, project, task_id)).fetchall()
    except sqlite3.Error as error:
        if not _missing_bindings_table(error):
            raise
        rows = [tuple(row) + (None, None, None) for row in connection.execute(
            "SELECT t.project, t.task_id, t.herdr_pane_id, t.state FROM tasks t "
            "WHERE t.herdr_pane_id = ? OR (t.project = ? AND t.task_id = ?)", (pane_id, project, task_id),
        ).fetchall()]
    by_task: dict[tuple[str, str], list[Any]] = {}
    for row in rows:
        by_task.setdefault((str(row[0]), str(row[1])), []).append(row)
    own = by_task.pop((project, task_id), [])
    own_pane = next((str(row[2]) for row in own if row[2]), None)
    if own and own_pane is None and any(str(row[6] or "") in ("closed", "superseded") for row in own) and not any(
        str(row[6] or "") == "active" for row in own
    ):
        return f"{project}/{task_id} lost its Herdr pane (binding closed or superseded)"
    if own_pane is not None and own_pane != pane_id:
        return f"{project}/{task_id} is now bound to pane {own_pane}, not {pane_id}"

    def coexist(other_session: str) -> bool:
        return bool(session) and bool(other_session) and session != other_session

    for (other_project, other_task), other_rows in sorted(by_task.items()):
        active = [row for row in other_rows if str(row[6] or "") == "active"]
        for row in active:
            if str(row[5] or "") == pane_id and not coexist(_clean_session(row[4])):
                return f"pane {pane_id} now belongs to {other_project}/{other_task}"
        row_pane = next((str(row[2]) for row in other_rows if row[2]), None)
        if row_pane == pane_id and str(other_rows[0][3] or "") != "archived":
            bound = next((_clean_session(row[4]) for row in active if str(row[5] or "") == pane_id), "")
            if not coexist(bound):
                return f"pane {pane_id} now belongs to {other_project}/{other_task}"
    return None


@dataclass(frozen=True)
class RuntimeObservation:
    """The result of one fenced runtime observation (CP03 `observe_runtime`)."""

    applied: bool
    reason: str | None = None
    changed: bool = False
    task: ManagedTask | None = None


def _clean_session(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def goal_execution_view(connection: sqlite3.Connection, goal_id: str) -> dict[str, Any] | None:
    """The CP04 execution view of one goal; None unless the goal is stopped.

    A never-stopped (or resumed) goal has no view, so its GoalSummary stays byte-identical.
    Each open linked task is counted at most once, in this order:
    - `open_review`: verifying/reviewing, or holding a review-admission lock;
    - `already_live`: running with positive live runtime evidence -- an active runtime binding
      of the current attempt whose runtime health is `live` (a confirmed live worker wins over
      any extra or stale unresolved claim row);
    - `uncertain`: running without that evidence (no active binding, a superseded one, or
      health `unknown`), or -- whatever its state (even a `queued` task whose blocking direct
      launch confirmed but whose running row is not written yet) -- holding an unresolved
      worker claim of the current attempt (`claimed` or `confirmed`, no outcome).
    """
    if not _table_exists(connection, "goal_execution_controls"):
        return None
    try:
        control = connection.execute(
            "SELECT state, control_version, stopped_at, stopped_by, stopped_reason "
            "FROM goal_execution_controls WHERE goal_id = ?", (goal_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if control is None or control[0] != "stopped":
        return None
    try:
        linked = connection.execute(
            "SELECT t.project, t.task_id, t.state, COALESCE(t.attempt_id, 1), t.herdr_pane_id "
            "FROM task_goals tg JOIN tasks t ON t.project = tg.project AND t.task_id = tg.task_id "
            "WHERE tg.goal_id = ? AND tg.merged_at IS NULL",
            (goal_id,),
        ).fetchall()
    except sqlite3.Error:
        linked = []
    # (project, task_id, attempt) -> (pane_id, runtime_health) of the active binding.
    active: dict[tuple[str, str, int], tuple[str, str]] = {}
    if _table_exists(connection, "task_runtime_bindings"):
        for row in connection.execute(
            "SELECT project, task_id, attempt_id, pane_id, runtime_health FROM task_runtime_bindings "
            "WHERE status = 'active'"
        ):
            active[(str(row[0]), str(row[1]), int(row[2]))] = (str(row[3] or ""), str(row[4] or "live"))
    locks: set[tuple[str, str]] = set()
    if _table_exists(connection, "mcp_review_locks"):
        locks = {(str(r[0]), str(r[1])) for r in connection.execute("SELECT project, task_id FROM mcp_review_locks")}
    stuck: set[tuple[str, str, int]] = set()
    if _table_exists(connection, "launch_claims"):
        stuck = {
            (str(r[0]), str(r[1]), int(r[2])) for r in connection.execute(
                "SELECT project, task_id, attempt_id FROM launch_claims "
                "WHERE role = 'worker' AND claim_status IN ('claimed', 'confirmed') AND outcome IS NULL"
            )
        }
    live = uncertain = review = 0
    for project, task_id, state, attempt, task_pane in linked:
        key = (str(project), str(task_id))
        attempt_key = (*key, int(attempt))
        binding = active.get(attempt_key)
        confirmed_live = (
            state == "running" and binding is not None and binding[1] == "live"
            and bool(binding[0]) and binding[0] == (task_pane or "")
        )
        if state in ("verifying", "reviewing") or key in locks:
            review += 1
        elif confirmed_live:
            live += 1
        elif state == "running" or attempt_key in stuck:
            uncertain += 1
    return {
        "control": "stopped",
        "control_version": int(control[1] or 0),
        "intake": "stopped",
        "already_live": live,
        "uncertain": uncertain,
        "open_review": review,
        "stopped_at": control[2],
        "stopped_by": control[3],
        "stopped_reason": control[4],
    }


def list_goals_from_connection(
    connection: sqlite3.Connection,
    *,
    include_done: bool = False,
) -> list[GoalSummary]:
    """Compute live GoalSummary rollups from goals + task_goals LEFT JOIN tasks."""
    where_clause = "" if include_done else "WHERE g.status != 'done'"
    # Legacy databases predate owner_planner and may be opened read-only or by a
    # sync path that never ran the additive migration: select NULL instead of failing.
    goal_columns = {row[1] for row in connection.execute("PRAGMA table_info(goals)")}
    optional_select = ",\n            ".join(
        f"g.{column}" if column in goal_columns else f"NULL AS {column}"
        for column in ("owner_planner", *GOAL_CONTRACT_COLUMNS)
    )
    query = f"""
        SELECT
            g.goal_id,
            g.title,
            g.project,
            g.wave_branch,
            g.planned_sessions,
            {optional_select},
            COUNT(tg.task_id) AS total_linked,
            COALESCE(SUM(CASE
                WHEN tg.task_id IS NOT NULL AND (tg.merged_at IS NOT NULL OR t.state = 'archived')
                THEN 1 ELSE 0 END), 0) AS merged_count,
            COALESCE(SUM(CASE
                WHEN tg.task_id IS NOT NULL AND tg.merged_at IS NULL AND t.state IN ('running', 'verifying', 'reviewing')
                THEN 1 ELSE 0 END), 0) AS running_count,
            COALESCE(SUM(CASE
                WHEN tg.task_id IS NOT NULL AND tg.merged_at IS NULL AND t.state = 'ready_to_merge'
                THEN 1 ELSE 0 END), 0) AS ready_count,
            COALESCE(SUM(CASE
                WHEN tg.task_id IS NOT NULL AND tg.merged_at IS NULL AND t.state IN ('needs_you', 'held')
                THEN 1 ELSE 0 END), 0) AS needs_you_count,
            COALESCE(SUM(CASE
                WHEN tg.task_id IS NOT NULL AND tg.merged_at IS NULL AND t.state = 'failed'
                THEN 1 ELSE 0 END), 0) AS failed_count
        FROM goals g
        LEFT JOIN task_goals tg ON tg.goal_id = g.goal_id
        LEFT JOIN tasks t ON t.project = tg.project AND t.task_id = tg.task_id
        {where_clause}
        GROUP BY g.goal_id
        ORDER BY g.updated_at DESC, g.goal_id ASC
    """
    rows = connection.execute(query).fetchall()
    summaries: list[GoalSummary] = []
    for row in rows:
        planned_sessions = int(row["planned_sessions"] or 0)
        total_linked = int(row["total_linked"] or 0)
        summaries.append(GoalSummary(
            goal_id=str(row["goal_id"]),
            title=str(row["title"]),
            project=row["project"],
            wave_branch=row["wave_branch"],
            owner_planner=row["owner_planner"],
            **{column: row[column] for column in GOAL_CONTRACT_COLUMNS},
            planned=max(planned_sessions, total_linked),
            running=int(row["running_count"] or 0),
            ready=int(row["ready_count"] or 0),
            merged=int(row["merged_count"] or 0),
            needs_you=int(row["needs_you_count"] or 0),
            failed=int(row["failed_count"] or 0),
        ))
    if summaries and _table_exists(connection, "goal_execution_controls"):
        summaries = [
            replace(summary, execution=goal_execution_view(connection, summary.goal_id))
            for summary in summaries
        ]
    return summaries


_PLANNER_WAIT_COLUMNS = ("pane_id", "session", "planner_name", "project", "harness", "reason", "updated_at")
_PLANNER_WAITS_DDL = """
CREATE TABLE IF NOT EXISTS planner_waits (
    pane_id TEXT PRIMARY KEY,
    session TEXT,
    planner_name TEXT NOT NULL,
    project TEXT,
    harness TEXT,
    reason TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


def _planner_waits_table_exists(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'planner_waits'"
    ).fetchone()
    return row is not None


def set_planner_wait(
    connection: sqlite3.Connection,
    *,
    pane_id: str,
    planner_name: str,
    reason: str,
    session: str | None = None,
    project: str | None = None,
    harness: str | None = None,
    now_iso: str | None = None,
) -> None:
    """Upsert one waiting-planner row keyed by pane; creates the table when missing."""
    with ddl_transaction(connection):
        connection.execute(_PLANNER_WAITS_DDL)
    connection.execute(
        """
        INSERT INTO planner_waits (pane_id, session, planner_name, project, harness, reason, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(pane_id) DO UPDATE SET
            session = excluded.session,
            planner_name = excluded.planner_name,
            project = excluded.project,
            harness = excluded.harness,
            reason = excluded.reason,
            updated_at = excluded.updated_at
        """,
        (pane_id, session, planner_name, project, harness, reason, now_iso or _now_iso()),
    )
    connection.commit()


def clear_planner_wait(connection: sqlite3.Connection, pane_id: str) -> bool:
    """Delete the pane's wait row; True when a row existed (False on legacy databases)."""
    if not _planner_waits_table_exists(connection):
        return False
    existed = connection.execute(
        "SELECT 1 FROM planner_waits WHERE pane_id = ?", (pane_id,)
    ).fetchone() is not None
    if not existed:
        return False
    connection.execute("DELETE FROM planner_waits WHERE pane_id = ?", (pane_id,))
    connection.commit()
    return True


def list_planner_waits_from_connection(
    connection: sqlite3.Connection,
    *,
    max_age_hours: float = 24,
    now_epoch: float | None = None,
) -> list[dict[str, Any]]:
    """Waiting planners, newest first, without rows older than max_age_hours; [] on legacy databases."""
    try:
        if not _planner_waits_table_exists(connection):
            return []
        rows = connection.execute(
            "SELECT " + ", ".join(_PLANNER_WAIT_COLUMNS) + " FROM planner_waits"
        ).fetchall()
    except sqlite3.Error:
        return []
    reference = now_epoch if now_epoch is not None else datetime.now(timezone.utc).timestamp()
    cutoff = reference - max_age_hours * 3600
    waits: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        item = {column: row[index] for index, column in enumerate(_PLANNER_WAIT_COLUMNS)}
        try:
            stamp = _timestamp(str(item["updated_at"]))
        except (ValueError, TypeError):
            continue
        if stamp != stamp or stamp < cutoff:
            continue
        waits.append((stamp, item))
    waits.sort(key=lambda pair: (-pair[0], str(pair[1]["pane_id"])))
    return [item for _, item in waits]


def write_state_snapshot(
    snapshot: StateSnapshot | None,
    state_path: Path,
    *,
    connection: sqlite3.Connection | None = None,
    rebuild: Callable[[], StateSnapshot] | None = None,
    writer: Callable[[StateSnapshot, Path], None] | None = None,
) -> StateSnapshot:
    """Atomically publish state.json under the state lock, always carrying live SQLite state.

    With `rebuild`, the whole snapshot is built inside the lock, right before the rename, from
    a fresh SQLite read (tasks, runtime bindings, goals with their execution controls, launch
    claims, review locks and planner waits): a snapshot read before a `goal stop`, a resume, a
    claim or a review lock committed can never overwrite it (CP04). Otherwise, inside the lock
    the waits and goals are re-queried from `connection` right before the rename. Without
    either the snapshot is written unchanged. The lock is the shared blocking
    state_snapshot_lock: a failure to take it raises and never falls back to an unlocked write.
    """
    with state_snapshot_lock(Path(state_path), blocking=True):
        if rebuild is not None:
            snapshot = rebuild()
        elif connection is not None and snapshot is not None:
            try:
                goals = list_goals_from_connection(connection, include_done=False)
            except sqlite3.Error:
                goals = None
            else:
                snapshot = replace(snapshot, goals=goals or None)
        if snapshot is None:
            raise ValueError("write_state_snapshot needs a snapshot or a rebuild callable")
        if rebuild is None and connection is not None:
            waits = list_planner_waits_from_connection(connection)
            snapshot = replace(snapshot, planner_waits=waits or None)
        (writer or write_state_atomic)(snapshot, Path(state_path))
    return snapshot


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def mark_task_goal_merged(
    conn: sqlite3.Connection, project: str, task_id: str, *, merged_at: str | None = None,
) -> int:
    """Stamp `task_goals.merged_at` once; returns the number of links updated."""
    timestamp = merged_at if merged_at is not None else _now_iso()
    cur = conn.execute(
        "UPDATE task_goals SET merged_at = ? "
        "WHERE project = ? AND task_id = ? AND merged_at IS NULL",
        (timestamp, project, task_id),
    )
    if cur.rowcount:
        conn.execute(
            "UPDATE goals SET updated_at = ? "
            "WHERE goal_id IN (SELECT goal_id FROM task_goals WHERE project = ? AND task_id = ?)",
            (timestamp, project, task_id),
        )
    return int(cur.rowcount)


ACCEPTED_EVENT_SOURCE = "accepted"
AMENDED_EVENT_SOURCE = "amended"


def is_task_accepted_for_head(
    conn: sqlite3.Connection, project: str, task_id: str, head_sha: str,
) -> bool:
    """True when the latest live `accepted` audit event names exactly `head_sha` (fail-closed).

    Audit-only: integration decisions go through `admission.admit_candidate`.
    """
    if not head_sha:
        return False
    columns = {row[1] for row in conn.execute("PRAGMA table_info(task_events)")}
    live = " AND COALESCE(superseded, 0) = 0" if "superseded" in columns else ""
    row = conn.execute(
        "SELECT reason FROM task_events WHERE project = ? AND task_id = ? AND source = ?"
        + live + " ORDER BY event_id DESC LIMIT 1",
        (project, task_id, ACCEPTED_EVENT_SOURCE),
    ).fetchone()
    if row is None or not row[0]:
        return False
    try:
        detail = json.loads(row[0])
    except (TypeError, ValueError):
        return False
    if not (isinstance(detail, dict) and detail.get("head_sha") == head_sha):
        return False
    try:
        waiver = conn.execute(
            "SELECT pending FROM waivers WHERE event_id = (SELECT event_id FROM task_events "
            "WHERE project = ? AND task_id = ? AND source = ?" + live + " ORDER BY event_id DESC LIMIT 1)",
            (project, task_id, ACCEPTED_EVENT_SOURCE),
        ).fetchone()
    except sqlite3.OperationalError:
        waiver = None
    # An acceptance whose receipt is not yet (or never) persisted is not an acceptance.
    return waiver is None or int(waiver[0] or 0) == 0


def _timestamp(value: str) -> float:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


_TASK_TABLE_COLUMNS = (
    "project", "task_id", "repo_root", "branch", "base_ref", "base_sha", "worktree",
    "goal", "acceptance_cmd", "allowed_paths_json", "tier", "executor", "model",
    "state", "herdr_pane_id", "herdr_agent", "herdr_state", "backend", "review_rounds",
    "last_review_lane", "reason", "created_at", "updated_at", "started_at", "completed_at",
    "attempt_id",
)
_ROUTING_FIELDS = ("domain", "complexity_score", "profile", "effort", "routing_reason")
_PLANNER_COLUMNS = ("planner_pane_id", "planner_session")
# Written only by `stamp_task_merged`; never in _TASK_TABLE_COLUMNS, so storing a stale task keeps them.
_MERGE_COLUMNS = ("merged_at", "resolution")
MERGE_RESOLUTIONS = ("merged", "wave_merged")


def _ensure_planner_columns(connection: sqlite3.Connection) -> bool:
    """Add the planner return-address columns to a legacy tasks table; idempotent, never raises.

    Returns True when both columns exist afterwards. A read-only, locked or retired database
    simply reports False so callers can carry on without the persisted address.
    """
    def _missing() -> list[str]:
        present = {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}
        return [column for column in _PLANNER_COLUMNS if column not in present]

    try:
        if _missing():
            with ddl_transaction(connection):
                for column in _missing():  # another writer may have added them first
                    connection.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT")
        return True
    except sqlite3.Error:
        return False


def set_task_planner_owner(
    conn: sqlite3.Connection, project: str, task_id: str, *,
    planner_pane_id: str | None, planner_session: str | None,
) -> bool:
    """Persist the owning planner's return address on a task; True when a row was updated.

    A blank pane is a no-op, so an unknown address never erases a known one. The session is
    stored together with its pane (a blank session clears a stale one for the new pane).
    Never raises: a read-only or legacy database just reports False.
    """
    pane = (planner_pane_id or "").strip()
    if not pane:
        return False
    session = (planner_session or "").strip()
    try:
        if not _ensure_planner_columns(conn):
            return False
        with conn:
            cursor = conn.execute(
                "UPDATE tasks SET planner_pane_id = ?, planner_session = ? "
                "WHERE project = ? AND task_id = ?",
                (pane, session or None, project, task_id),
            )
        return cursor.rowcount > 0
    except sqlite3.Error:
        return False


_MANAGED_TASK_FIELDS = frozenset(f.name for f in fields(ManagedTask))


def _managed_task(row: sqlite3.Row, routing_row: sqlite3.Row | None = None) -> ManagedTask:
    payload = dict(row)
    payload["allowed_paths"] = tuple(json.loads(payload.pop("allowed_paths_json")))
    for rf in _ROUTING_FIELDS:
        if routing_row is not None and rf in routing_row.keys():
            payload[rf] = routing_row[rf]
        else:
            payload.setdefault(rf, None)
    # Ignore any additive columns from newer schemas so long-lived MCP sidecars never crash.
    return ManagedTask(**{k: v for k, v in payload.items() if k in _MANAGED_TASK_FIELDS})


def _summary(task: ManagedTask) -> str:
    if task.state == "held":
        return f"HELD: {task.reason}" if task.reason else "HELD"
    if task.reason:
        return task.reason
    if task.state == "running":
        return f"running ({task.executor})"
    if task.state == "reviewing" and task.review_rounds:
        return f"reviewing (R{task.review_rounds})"
    return task.state.replace("_", " ")


class TaskStateMachine:
    def __init__(self, db_path: Path, state_path: Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.state_path = Path(state_path) if state_path is not None else None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.db_path, timeout=15.0)
        self.connection.row_factory = sqlite3.Row
        try:
            self.connection.execute("PRAGMA busy_timeout = 5000;")
            self._ensure_schema()
        except BaseException:
            self.connection.close()
            raise

    def _ensure_schema(self) -> None:
        def _safe_ts(val: Any) -> float | None:
            try:
                return _timestamp(val) if isinstance(val, str) else None
            except (ValueError, TypeError):
                return None

        from .lessons import ensure_task_lessons_schema
        # Every column migrated below is in LEDGER_TABLES_DDL or is an admission column, so a
        # current ledger needs no DDL and takes no write lock; it is still refused when retired.
        if (schema_is_current(self.connection, LEDGER_TABLES_DDL)
                and admission_schema_is_current(self.connection)):
            assert_database_not_retired(self.connection)
        else:
            with ddl_transaction(self.connection):
                execute_ddl_script(self.connection, LEDGER_TABLES_DDL)
                if not ensure_task_lessons_schema(self.connection):
                    raise sqlite3.OperationalError("Cannot migrate lesson history")
                goal_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(goals)")}
                for column in ("owner_planner", *GOAL_CONTRACT_COLUMNS):
                    if column not in goal_columns:
                        self.connection.execute(f"ALTER TABLE goals ADD COLUMN {column} TEXT")
                # Without this an upgraded ledger never reads as current and every open locks it.
                loop_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(loop_runs)")}
                if "override_json" not in loop_columns:
                    self.connection.execute("ALTER TABLE loop_runs ADD COLUMN override_json TEXT")
                _ensure_planner_columns(self.connection)
                task_columns = {row[1] for row in self.connection.execute("PRAGMA table_info(tasks)")}
                for column in _MERGE_COLUMNS:
                    if column not in task_columns:
                        self.connection.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT")
                ensure_admission_schema(self.connection)
                ensure_runtime_bindings_schema(self.connection)
                for table in ("critic_reviews", "verifications", "token_turns"):
                    columns = {row[1] for row in self.connection.execute(f"PRAGMA table_info({table})")}
                    if "superseded" not in columns:
                        self.connection.execute(
                            f"ALTER TABLE {table} ADD COLUMN superseded INTEGER NOT NULL DEFAULT 0"
                        )
        apply_ledger_pragmas(self.connection)
        with self.connection:
            cuts: dict[tuple[str, str], list[sqlite3.Row]] = {}
            for row in self.connection.execute(
                "SELECT event_id, project, task_id, created_at FROM task_events WHERE from_state IS NULL"
            ):
                cuts.setdefault((str(row[1]), str(row[2])), []).append(row)
            cutoffs: dict[tuple[str, str], float] = {}
            for task, group in cuts.items():
                if len(group) < 2:
                    continue
                cutoff = max(
                    (ts for ts in (_safe_ts(row[3]) for row in group) if ts is not None),
                    default=None,
                )
                if cutoff is not None:
                    cutoffs[task] = cutoff
            owns = None
            if cutoffs:
                # A ledger with no provable owner keeps its token rows as they are.
                with contextlib.suppress(ValueError):
                    owns = resolve_telemetry_scope(self.connection).owns
            for table, key, timestamp in (
                ("critic_reviews", "review_id", "created_at"),
                ("verifications", "verification_id", "created_at"),
                ("token_turns", "turn_key", "ts"),
            ):
                is_turns = table == "token_turns"
                if is_turns and owns is None:
                    continue
                for (project, task_id), cutoff in cutoffs.items():
                    rows = self.connection.execute(
                        f"SELECT {key}, {timestamp}{', cwd' if is_turns else ''} FROM {table} "
                        "WHERE project = ? AND task_id = ? AND COALESCE(superseded, 0) = 0",
                        (project, task_id),
                    ).fetchall()
                    self.connection.executemany(
                        f"UPDATE {table} SET superseded = 1 WHERE {key} = ?",
                        [(row[0],) for row in rows
                         if (row_ts := _safe_ts(row[1])) is not None and row_ts < cutoff
                         and (not is_turns or owns(row[2]))],
                    )

    def __enter__(self) -> TaskStateMachine:
        return self

    def __exit__(self, exception_type: Any, exception: Any, traceback: Any) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()

    def _store_task(self, task: ManagedTask, *, insert: bool = False) -> None:
        raw = task.to_dict()
        raw["allowed_paths_json"] = json.dumps(raw.pop("allowed_paths"))
        payload = {col: raw[col] for col in _TASK_TABLE_COLUMNS}
        if insert:
            columns = ", ".join(payload)
            placeholders = ", ".join(f":{column}" for column in payload)
            self.connection.execute(
                f"INSERT INTO tasks ({columns}) VALUES ({placeholders})", payload,
            )
        else:
            assignments = ", ".join(
                f"{column} = :{column}" for column in payload
                if column not in ("project", "task_id")
            )
            self.connection.execute(
                f"UPDATE tasks SET {assignments} WHERE project = :project AND task_id = :task_id",
                payload,
            )

    def _record_event(
        self, task: ManagedTask, from_state: str | None, source: str,
    ) -> None:
        self.connection.execute(
            "INSERT INTO task_events "
            "(project, task_id, from_state, to_state, source, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task.project, task.task_id, from_state, task.state, source, task.reason, task.updated_at),
        )

    # ------------------------------------------------------------ CP03 runtime bindings

    def _active_binding(
        self, project: str, task_id: str, attempt_id: int | None = None,
    ) -> sqlite3.Row | None:
        """The task's active runtime binding (of `attempt_id` when given); None when unbound."""
        query = ("SELECT * FROM task_runtime_bindings WHERE project = ? AND task_id = ? "
                 "AND status = 'active'")
        params: list[Any] = [project, task_id]
        if attempt_id is not None:
            query += " AND attempt_id = ?"
            params.append(int(attempt_id))
        try:
            return self.connection.execute(
                query + " ORDER BY binding_version DESC LIMIT 1", params,
            ).fetchone()
        except sqlite3.OperationalError:
            return None

    def _bound_session(self, project: str, task_id: str) -> str:
        """The known Herdr session of the task's active binding; "" when legacy or unbound."""
        row = self._active_binding(project, task_id)
        return _clean_session(row["herdr_session"]) if row is not None else ""

    @staticmethod
    def _sessions_coexist(session_a: str, session_b: str) -> bool:
        """Two known, different sessions: the same pane ID names two different panes."""
        return bool(session_a) and bool(session_b) and session_a != session_b

    def _pane_owners(
        self, query: str, params: tuple[Any, ...], session: str,
    ) -> bool:
        """Whether any task row selected by `query` (project, task_id) owns the pane in `session`.

        A task bound in another known session merely shares the pane ID and is never an owner.
        """
        for row in self.connection.execute(query, params).fetchall():
            if not self._sessions_coexist(session, self._bound_session(str(row[0]), str(row[1]))):
                return True
        return False

    def _release_pane_from_others(
        self, project: str, task_id: str, pane_id: str, session: str,
    ) -> None:
        """Take `pane_id` away from every other task bound to the same pane in the same session.

        Pane IDs repeat across Herdr sessions: a task bound to the same pane ID in another known
        session keeps its pane. An empty session on either side is a legacy wildcard and still
        collides. The loser's active binding is superseded (kept as audit history).
        """
        others = self.connection.execute(
            "SELECT project, task_id FROM tasks WHERE herdr_pane_id = ? AND NOT (project = ? AND task_id = ?)",
            (pane_id, project, task_id),
        ).fetchall()
        for other in others:
            other_project, other_task = str(other[0]), str(other[1])
            if self._sessions_coexist(session, self._bound_session(other_project, other_task)):
                continue
            self.connection.execute(
                "UPDATE tasks SET herdr_pane_id = NULL WHERE project = ? AND task_id = ? AND herdr_pane_id = ?",
                (other_project, other_task, pane_id),
            )
            self.connection.execute(
                "UPDATE task_runtime_bindings SET status = 'superseded' "
                "WHERE project = ? AND task_id = ? AND status = 'active' AND pane_id = ?",
                (other_project, other_task, pane_id),
            )
        if session:
            # Any other active binding of exactly (session, pane) loses it too.
            self.connection.execute(
                "UPDATE task_runtime_bindings SET status = 'superseded' WHERE status = 'active' "
                "AND herdr_session = ? AND pane_id = ? AND NOT (project = ? AND task_id = ?)",
                (session, pane_id, project, task_id),
            )

    def _binding_change_needed(
        self, task: ManagedTask, pane_id: str | None, herdr_session: str | None, *, rebind: bool = False,
    ) -> bool:
        """Whether writing `pane_id` starts a new binding version.

        An explicit launch/rebind (`rebind=True`) always does, session-qualified or sessionless,
        even onto the identical (session, pane): a new worker never inherits the previous
        worker's binding version. Otherwise only a known `herdr_session` naming a different
        (session, pane) does.
        """
        if not pane_id:
            return False
        if rebind:
            return True
        if herdr_session is None:
            return False
        active = self._active_binding(task.project, task.task_id, int(task.attempt_id or 1))
        return (active is None or active["pane_id"] != pane_id
                or _clean_session(active["herdr_session"]) != _clean_session(herdr_session))

    def _sync_binding(
        self, previous: ManagedTask | None, task: ManagedTask, *, herdr_session: str | None,
        agent: str | None, source: str, timestamp: str, rebind: bool = False,
        launch_id: str | None = None,
    ) -> None:
        """Keep `task_runtime_bindings` in step with the task row just written (same transaction).

        A new (pane, session) starts a new binding version (MAX + 1 for the attempt, never
        reused); the attempt's previous active binding is superseded. An explicit launch/rebind
        (`rebind=True`, session-qualified or sessionless) does so even for the identical
        (session, pane), so a late observation of the previous worker's version can never touch
        the new worker.
        Clearing the pane closes the active binding and, in this same transaction, settles the
        confirmed worker claim that owned it (`launch_id` recorded on the binding). A new binding
        records `launch_id` (the worker launch claim whose process owns the pane; None for a
        legacy/unlaunched writer). A legacy write (no session given, pane unchanged) and a
        metadata update that keeps ownership touch nothing.
        """
        attempt = int(task.attempt_id or 1)
        active = self._active_binding(task.project, task.task_id, attempt)
        pane = task.herdr_pane_id or None
        if not pane:
            if active is not None:
                self.connection.execute(
                    "UPDATE task_runtime_bindings SET status = 'closed', runtime_health = 'closed', "
                    "last_observed_at = ? WHERE project = ? AND task_id = ? AND attempt_id = ? "
                    "AND binding_version = ?",
                    (timestamp, task.project, task.task_id, attempt, int(active["binding_version"])),
                )
                self._settle_closed_binding_claim(
                    task, attempt, active, allow_unique_fallback=False, timestamp=timestamp, source=source,
                    reason=f"pane {_clean_session(active['herdr_session'])}/{active['pane_id']} released ({source})",
                )
            return
        previous_pane = previous.herdr_pane_id if previous is not None else None
        requested = _clean_session(herdr_session) if herdr_session is not None else None
        if not rebind and active is not None and active["pane_id"] == pane and (
            requested is None or requested == _clean_session(active["herdr_session"])
        ):
            self._release_pane_from_others(task.project, task.task_id, pane, _clean_session(active["herdr_session"]))
            return
        if not rebind and requested is None and active is None and previous_pane == pane:
            # A legacy (sessionless) task keeping its pane: no binding history to start.
            self._release_pane_from_others(task.project, task.task_id, pane, "")
            return
        session = requested if requested is not None else (
            _clean_session(active["herdr_session"]) if active is not None and active["pane_id"] == pane else ""
        )
        if active is not None:
            self.connection.execute(
                "UPDATE task_runtime_bindings SET status = 'superseded' WHERE project = ? AND task_id = ? "
                "AND attempt_id = ? AND binding_version = ?",
                (task.project, task.task_id, attempt, int(active["binding_version"])),
            )
        self._release_pane_from_others(task.project, task.task_id, pane, session)
        version = int(self.connection.execute(
            "SELECT COALESCE(MAX(binding_version), 0) FROM task_runtime_bindings "
            "WHERE project = ? AND task_id = ? AND attempt_id = ?",
            (task.project, task.task_id, attempt),
        ).fetchone()[0]) + 1
        self.connection.execute(
            "INSERT INTO task_runtime_bindings (project, task_id, attempt_id, binding_version, herdr_session, "
            "pane_id, agent, status, runtime_health, bound_at, last_observed_at, source, launch_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 'live', ?, NULL, ?, ?)",
            (task.project, task.task_id, attempt, version, session, pane, agent, timestamp, source,
             (launch_id or "").strip() or None),
        )

    def _settle_closed_binding_claim(
        self, task: ManagedTask, attempt: int, binding: sqlite3.Row, *, allow_unique_fallback: bool,
        timestamp: str, source: str, reason: str,
    ) -> list[str]:
        """Settle the confirmed worker claim of a binding just closed, in the caller's transaction.

        The claim is the binding's own `launch_id`; `allow_unique_fallback` (a proven closure that
        fails the running task) also settles a legacy binding's unique confirmed unresolved
        worker claim. A `claimed`-only launch keeps its unknown outcome (CP04 uncertain).
        """
        from .governance import settle_closed_binding_claims

        keys = binding.keys() if hasattr(binding, "keys") else ()
        launch_id = binding["launch_id"] if "launch_id" in keys else None
        return settle_closed_binding_claims(
            self.connection, project=task.project, task_id=task.task_id, attempt_id=attempt,
            binding_launch_id=launch_id, allow_unique_fallback=allow_unique_fallback,
            reason=reason, actor=source, now_utc=timestamp,
        )

    def get_runtime_binding(
        self, project: str, task_id: str, *, include_inactive: bool = False,
    ) -> dict[str, Any] | None:
        """The task's current-attempt binding (active only, or the latest of any status)."""
        task = self.get_task(project, task_id)
        if task is None:
            return None
        attempt = int(task.attempt_id or 1)
        if not include_inactive:
            row = self._active_binding(project, task_id, attempt)
            return dict(row) if row is not None else None
        try:
            row = self.connection.execute(
                "SELECT * FROM task_runtime_bindings WHERE project = ? AND task_id = ? AND attempt_id = ? "
                "ORDER BY binding_version DESC LIMIT 1",
                (project, task_id, attempt),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        return dict(row) if row is not None else None

    def list_runtime_probes(self, *, include_idle: bool = False) -> list[dict[str, Any]]:
        """Tasks with a session-qualified active binding, captured before a Herdr probe.

        Running tasks only by default; `include_idle` adds every other non-archived state (a
        session-bound task is judged per (session, pane) only, never by a bare pane ID). Each
        entry carries the (attempt_id, binding_version, herdr_session, pane_id) fence the later
        `observe_runtime` call must still match.
        """
        state_clause = "t.state <> 'archived'" if include_idle else "t.state = 'running'"
        try:
            rows = self.connection.execute(
                "SELECT t.project, t.task_id, COALESCE(t.attempt_id, 1) AS attempt_id, t.state, "
                "b.binding_version, b.herdr_session, b.pane_id, b.runtime_health "
                "FROM tasks t JOIN task_runtime_bindings b ON b.project = t.project AND b.task_id = t.task_id "
                "AND b.attempt_id = COALESCE(t.attempt_id, 1) AND b.status = 'active' "
                f"WHERE {state_clause} AND b.herdr_session <> '' AND t.herdr_pane_id = b.pane_id "
                "ORDER BY t.project, t.task_id"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [dict(row) for row in rows]

    def list_legacy_pane_candidates(self) -> list[dict[str, Any]]:
        """Non-archived, non-tmux tasks holding a bare Herdr pane ID with no session-qualified
        active binding, captured BEFORE Herdr is probed.

        Each entry carries the (attempt_id, state, pane_id, binding_version) fence that
        `apply_legacy_pane_observation` must still match (`binding_version` is the legacy
        sessionless active binding's version, or None when the task has none).
        """
        candidates: list[dict[str, Any]] = []
        for task in self.list_tasks(include_archived=False):
            if not task.herdr_pane_id or task.backend == "tmux":
                continue
            attempt = int(task.attempt_id or 1)
            active = self._active_binding(task.project, task.task_id, attempt)
            if active is not None and _clean_session(active["herdr_session"]):
                continue  # session-qualified: judged per (session, pane) only
            candidates.append({
                "project": task.project, "task_id": task.task_id, "attempt_id": attempt,
                "state": task.state, "pane_id": task.herdr_pane_id,
                "binding_version": int(active["binding_version"]) if active is not None else None,
            })
        return candidates

    def apply_legacy_pane_observation(
        self,
        project: str,
        task_id: str,
        *,
        expected_attempt_id: int,
        expected_state: str,
        expected_pane_id: str,
        expected_binding_version: int | None,
        fail_reason: str | None,
        source: str = "reconcile:herdr",
        publish: bool = True,
        now_iso: str | None = None,
    ) -> RuntimeObservation:
        """Apply one bare (sessionless) pane observation captured before the Herdr probe.

        Inside BEGIN IMMEDIATE the live row must still be the captured attempt, state and pane,
        with the captured legacy binding version and NO session-qualified active binding (a
        task bound session-qualified while Herdr was being asked is never touched by a bare
        pane ID). Then the pane is cleared (closing any legacy binding) and, with
        `fail_reason`, a running task fails -- all in one transaction. Otherwise zero writes.
        """
        timestamp = now_iso if now_iso is not None else _now_iso()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.get_task(project, task_id)
            if current is None:
                return RuntimeObservation(False, "task_missing")
            attempt = int(current.attempt_id or 1)
            if attempt != int(expected_attempt_id):
                return RuntimeObservation(False, "stale_attempt", task=current)
            active = self._active_binding(project, task_id, attempt)
            if active is not None and _clean_session(active["herdr_session"]):
                return RuntimeObservation(False, "session_bound", task=current)
            live_version = int(active["binding_version"]) if active is not None else None
            if live_version != expected_binding_version:
                return RuntimeObservation(False, "stale_binding_version", task=current)
            if current.state != expected_state or current.herdr_pane_id != expected_pane_id:
                return RuntimeObservation(False, "binding_mismatch", task=current)
            changes: dict[str, Any] = {"herdr_pane_id": None, "herdr_state": "closed", "updated_at": timestamp}
            if fail_reason is not None and current.state == "running":
                changes.update(state="failed", completed_at=timestamp, reason=fail_reason[:500])
            task = replace(current, **changes)
            self._store_task(task)
            self._sync_binding(current, task, herdr_session=None, agent=task.herdr_agent,
                               source=source, timestamp=timestamp)
            self._record_event(task, current.state, source)
        if publish:
            self.publish_state(now_iso=timestamp)
        return RuntimeObservation(True, None, changed=True, task=task)

    def observe_runtime(
        self,
        project: str,
        task_id: str,
        *,
        expected_attempt_id: int,
        expected_binding_version: int,
        herdr_session: str,
        pane_id: str,
        observed_health: str,
        close_reason: str | None = None,
        source: str = "reconcile:herdr",
        publish: bool = True,
        now_iso: str | None = None,
    ) -> RuntimeObservation:
        """Apply one Herdr observation to one task binding, fenced by attempt and binding version.

        Inside BEGIN IMMEDIATE the live task row and its active binding are re-read. A different
        attempt (`stale_attempt`), a different active binding version (`stale_binding_version`)
        or a different (session, pane) (`binding_mismatch`) refuses with zero writes. `unknown`
        and `live` only update the binding's runtime health, and only when it changed. `closed`
        closes the binding, fails a running task (pane cleared) and settles the binding's
        confirmed worker claim (`closed`; a legacy binding without a launch id settles the
        attempt's unique confirmed unresolved worker claim) in the same transaction.
        """
        if observed_health not in RUNTIME_HEALTH_VALUES:
            raise ValueError(f"observed_health must be one of {RUNTIME_HEALTH_VALUES} (got {observed_health!r})")
        timestamp = now_iso if now_iso is not None else _now_iso()
        session = _clean_session(herdr_session)
        result: RuntimeObservation
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.get_task(project, task_id)
            if current is None:
                return RuntimeObservation(False, "task_missing")
            attempt = int(current.attempt_id or 1)
            if attempt != int(expected_attempt_id):
                return RuntimeObservation(False, "stale_attempt", task=current)
            active = self._active_binding(project, task_id, attempt)
            if active is None or int(active["binding_version"]) != int(expected_binding_version):
                return RuntimeObservation(False, "stale_binding_version", task=current)
            if (_clean_session(active["herdr_session"]), active["pane_id"]) != (session, pane_id) or (
                current.herdr_pane_id != pane_id
            ):
                return RuntimeObservation(False, "binding_mismatch", task=current)
            key = (project, task_id, attempt, int(active["binding_version"]))
            if observed_health != "closed":
                if active["runtime_health"] == observed_health:
                    return RuntimeObservation(True, None, changed=False, task=current)
                self.connection.execute(
                    "UPDATE task_runtime_bindings SET runtime_health = ?, last_observed_at = ? "
                    "WHERE project = ? AND task_id = ? AND attempt_id = ? AND binding_version = ?",
                    (observed_health, timestamp, *key),
                )
                result = RuntimeObservation(True, None, changed=True, task=current)
            else:
                self.connection.execute(
                    "UPDATE task_runtime_bindings SET status = 'closed', runtime_health = 'closed', "
                    "last_observed_at = ? WHERE project = ? AND task_id = ? AND attempt_id = ? "
                    "AND binding_version = ?",
                    (timestamp, *key),
                )
                changes: dict[str, Any] = {
                    "herdr_pane_id": None, "herdr_state": "closed", "updated_at": timestamp,
                }
                if current.state == "running":
                    changes.update(
                        state="failed", completed_at=timestamp,
                        reason=(close_reason or f"no live agent in Herdr pane {session}/{pane_id} (exited or closed)")[:500],
                    )
                task = replace(current, **changes)
                self._store_task(task)
                self._record_event(task, current.state, source)
                # The proven closure also settles the closed pane's confirmed worker claim in this
                # same transaction, so a dead detached worker never stays "uncertain" forever.
                self._settle_closed_binding_claim(
                    current, attempt, active, allow_unique_fallback=current.state == "running",
                    timestamp=timestamp, source=source,
                    reason=f"Herdr pane {session}/{pane_id} proven closed (binding v{int(active['binding_version'])})",
                )
                result = RuntimeObservation(True, None, changed=True, task=task)
        if publish:
            self.publish_state(now_iso=timestamp)
        return result

    # ------------------------------------------------------------ CP04 goal execution control

    def get_goal_control(self, goal_id: str) -> dict[str, Any]:
        """The goal's durable execution control; a never-stopped goal reads `running` at version 0."""
        row = None
        if _table_exists(self.connection, "goal_execution_controls"):
            row = self.connection.execute(
                "SELECT * FROM goal_execution_controls WHERE goal_id = ?", (goal_id,),
            ).fetchone()
        if row is None:
            return {"goal_id": goal_id, "state": "running", "control_version": 0}
        return dict(row)

    def _change_goal_control(
        self, goal_id: str, action: str, *, actor: str | None, reason: str | None,
        publish: bool, now_iso: str | None,
    ) -> dict[str, Any]:
        target = "stopped" if action == "stop" else "running"
        timestamp = now_iso if now_iso is not None else _now_iso()
        who = (actor or "").strip() or None
        why = (reason or "").strip() or None
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            goal = self.connection.execute(
                "SELECT goal_id, status FROM goals WHERE goal_id = ?", (goal_id,),
            ).fetchone()
            if goal is None:
                raise GoalNotFoundError(f"Goal not found: {goal_id}")
            row = self.connection.execute(
                "SELECT * FROM goal_execution_controls WHERE goal_id = ?", (goal_id,),
            ).fetchone()
            state = str(row["state"]) if row is not None else "running"
            prev_version = int(row["control_version"] or 0) if row is not None else 0
            if state == target:
                # Idempotent: no version bump, no event row.
                return {
                    "goal_id": goal_id, "action": action, "changed": False, "state": state,
                    "control_version": prev_version, "prev_version": prev_version,
                }
            linked = [dict(r) for r in self.connection.execute(
                "SELECT t.project, t.task_id, t.state FROM task_goals tg "
                "JOIN tasks t ON t.project = tg.project AND t.task_id = tg.task_id "
                "WHERE tg.goal_id = ? AND tg.merged_at IS NULL ORDER BY t.project, t.task_id",
                (goal_id,),
            )]
            snapshot = json.dumps(
                {"goal_status": goal["status"], "prev_state": state, "linked_tasks": linked},
                ensure_ascii=False, sort_keys=True,
            )
            cursor = self.connection.execute(
                "INSERT INTO goal_control_events (goal_id, action, actor, reason, prev_version, new_version, "
                "snapshot_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (goal_id, action, who, why, prev_version, prev_version, snapshot, timestamp),
            )
            new_version = int(cursor.lastrowid)
            # Globally unique: the version is the event id of this change.
            self.connection.execute(
                "UPDATE goal_control_events SET new_version = ? WHERE event_id = ?", (new_version, new_version),
            )
            if action == "stop":
                self.connection.execute(
                    "INSERT INTO goal_execution_controls (goal_id, state, control_version, stopped_at, stopped_by, "
                    "stopped_reason, updated_at) VALUES (?, 'stopped', ?, ?, ?, ?, ?) "
                    "ON CONFLICT(goal_id) DO UPDATE SET state = 'stopped', control_version = excluded.control_version, "
                    "stopped_at = excluded.stopped_at, stopped_by = excluded.stopped_by, "
                    "stopped_reason = excluded.stopped_reason, updated_at = excluded.updated_at",
                    (goal_id, new_version, timestamp, who, why, timestamp),
                )
            else:
                self.connection.execute(
                    "UPDATE goal_execution_controls SET state = 'running', control_version = ?, resumed_at = ?, "
                    "resumed_by = ?, resumed_reason = ?, updated_at = ? WHERE goal_id = ?",
                    (new_version, timestamp, who, why, timestamp, goal_id),
                )
        if publish:
            self.publish_state(now_iso=timestamp)
        return {
            "goal_id": goal_id, "action": action, "changed": True, "state": target,
            "control_version": new_version, "prev_version": prev_version, "event_id": new_version,
        }

    def stop_goal(
        self, goal_id: str, *, actor: str | None = None, reason: str | None = None,
        publish: bool = True, now_iso: str | None = None,
    ) -> dict[str, Any]:
        """Durably stop new launches for a goal (live workers keep running; goals.status unchanged)."""
        return self._change_goal_control(goal_id, "stop", actor=actor, reason=reason, publish=publish, now_iso=now_iso)

    def resume_goal(
        self, goal_id: str, *, actor: str | None = None, reason: str | None = None,
        publish: bool = True, now_iso: str | None = None,
    ) -> dict[str, Any]:
        """Re-enable future explicit launches for a stopped goal; launches nothing itself."""
        return self._change_goal_control(goal_id, "resume", actor=actor, reason=reason, publish=publish, now_iso=now_iso)

    def create_task(
        self,
        contract: TaskContract,
        *,
        publish: bool = True,
        now_iso: str | None = None,
        custom_harnesses: Mapping[str, Any] | None = None,
    ) -> ManagedTask:
        contract = build_contract(**contract.to_dict(), custom_harnesses=custom_harnesses)
        timestamp = now_iso if now_iso is not None else _now_iso()
        task = ManagedTask(
            project=contract.project, task_id=contract.task_id, repo_root=contract.repo_root,
            branch=contract.branch, base_ref=contract.base_ref, base_sha=contract.base_sha,
            worktree=contract.worktree, goal=contract.goal, acceptance_cmd=contract.acceptance_cmd,
            allowed_paths=contract.allowed_paths, tier=contract.tier, executor=contract.executor,
            model=contract.model or "", state="queued", herdr_pane_id=None,
            herdr_agent=None, herdr_state=None, backend=None, review_rounds=0,
            last_review_lane=None, reason=None, created_at=timestamp, updated_at=timestamp,
            started_at=None, completed_at=None,
        )
        with self.connection:
            # Lock before reading so two writers cannot both accept the same task.
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.get_task(contract.project, contract.task_id)
            max_seen = self._max_seen_attempt(contract.project, contract.task_id)
            if current is not None or max_seen > 0:
                # Never reuse an attempt number, even after the prior row was deleted.
                prior_attempt = int(current.attempt_id or 1) if current is not None else 0
                task = replace(task, attempt_id=max(prior_attempt, max_seen) + 1)
            if current is not None:
                if current.state != "archived":
                    raise ValueError(f"Active task already exists: {contract.project}/{contract.task_id}")
                supersede_task_evidence(
                    self.connection, contract.project, contract.task_id, include_tokens=True,
                )
            if current is not None or max_seen > 0:
                # Bindings stay as audit history; the old attempt's active one is retired, so a
                # late observation of attempt N can never touch attempt N+1.
                self.connection.execute(
                    "UPDATE task_runtime_bindings SET status = 'superseded' "
                    "WHERE project = ? AND task_id = ? AND status = 'active'",
                    (contract.project, contract.task_id),
                )
            if current is not None:
                try:
                    self.connection.execute(
                        "DELETE FROM task_goals WHERE project = ? AND task_id = ?",
                        (contract.project, contract.task_id),
                    )
                except sqlite3.OperationalError:
                    pass
                self.connection.execute(
                    "DELETE FROM tasks WHERE project = ? AND task_id = ?",
                    (contract.project, contract.task_id),
                )
            self._store_task(task, insert=True)
            self._record_event(task, None, "cut")
        if publish:
            self.publish_state(now_iso=timestamp)
        return task

    def _apply_contract_change(
        self, current: ManagedTask, updated: ManagedTask, *, reason: str,
    ) -> tuple[ManagedTask, tuple[str, ...]]:
        """Shared supersession rule for amend and update (call inside their transaction).

        Any change to a material term voids every earlier verification, review, waiver, and
        accepted event, and moves a ready_to_merge task back to running. Changing a term
        away and back again never revives the voided evidence.
        """
        def norm(task: ManagedTask, term: str) -> Any:
            value = getattr(task, term)
            if term == "allowed_paths":
                return tuple(value or ())
            if term == "acceptance_cmd":
                return (value or "").strip()
            return value

        changed = tuple(t for t in MATERIAL_CONTRACT_TERMS if norm(current, t) != norm(updated, t))
        if not changed:
            return updated, ()
        supersede_task_evidence(self.connection, current.project, current.task_id)
        if current.state == "ready_to_merge":
            updated = replace(
                updated, state="running", completed_at=None,
                reason=f"Contract changed ({', '.join(changed)}); re-run verify and review: {reason}"[:300],
            )
        return updated, changed

    def mark_evidence_failed(self, table: str, key: str, row_id: int) -> None:
        """Keep a row whose receipt could not be written as a durable, blocking latest result."""
        with self.connection:
            set_evidence_state(self.connection, table, key, int(row_id), FAILED)

    def supersede_evidence_row(self, table: str, key: str, row_id: int) -> None:
        """Retire one evidence row (for example a completion from a superseded attempt)."""
        from .admission import EVIDENCE_KEYS

        if key not in EVIDENCE_KEYS.get(table, frozenset()):
            raise ValueError(f"not an evidence row: {table}.{key}")
        with self.connection:
            self.connection.execute(f"UPDATE {table} SET superseded = 1 WHERE {key} = ?", (int(row_id),))

    def _max_seen_attempt(self, project: str, task_id: str) -> int:
        """Highest attempt any evidence row has recorded for this task identity (0 when none)."""
        highest = 0
        for table, expression in (
            ("verifications", "COALESCE(attempt_id, 1)"),
            ("critic_reviews", "COALESCE(attempt_id, 1)"),
            ("waivers", "attempt_id"),
            ("task_lessons", "attempt_id"),
            ("task_runtime_bindings", "attempt_id"),
        ):
            try:
                row = self.connection.execute(
                    f"SELECT MAX({expression}) FROM {table} WHERE project = ? AND task_id = ?",
                    (project, task_id),
                ).fetchone()
            except sqlite3.OperationalError:
                continue
            if row is not None and row[0] is not None:
                highest = max(highest, int(row[0]))
        return highest

    def _get_routing_row(self, project: str, task_id: str) -> sqlite3.Row | None:
        try:
            return self.connection.execute(
                "SELECT * FROM task_routing WHERE project = ? AND task_id = ?",
                (project, task_id),
            ).fetchone()
        except sqlite3.OperationalError:
            return None

    def update_task_routing(
        self,
        project: str,
        task_id: str,
        *,
        domain: str | None = None,
        complexity_score: int | None = None,
        profile: str | None = None,
        effort: str | None = None,
        routing_reason: str | None = None,
    ) -> ManagedTask:
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            task = self.get_task(project, task_id)
            if task is None:
                raise TaskNotFoundError(f"Task not found: {project}/{task_id}")
            now = _now_iso()
            new_domain = domain if domain is not None else task.domain
            new_score = complexity_score if complexity_score is not None else task.complexity_score
            new_profile = profile if profile is not None else task.profile
            new_effort = effort if effort is not None else task.effort
            new_reason = routing_reason if routing_reason is not None else task.routing_reason
            self.connection.execute(
                """INSERT INTO task_routing (
                    project, task_id, domain, complexity_score, profile, effort, routing_reason, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project, task_id) DO UPDATE SET
                    domain = excluded.domain,
                    complexity_score = excluded.complexity_score,
                    profile = excluded.profile,
                    effort = excluded.effort,
                    routing_reason = excluded.routing_reason,
                    updated_at = excluded.updated_at""",
                (project, task_id, new_domain, new_score, new_profile, new_effort, new_reason, now),
            )
            return replace(
                task,
                domain=new_domain,
                complexity_score=new_score,
                profile=new_profile,
                effort=new_effort,
                routing_reason=new_reason,
                updated_at=now,
            )

    def record_delegation_event(
        self,
        *,
        parent_harness: str,
        task_class: str,
        worker_harness: str,
        worker_model: str,
        profile: str,
        effort: str,
        project: str | None = None,
        raw_est_tokens: int = 0,
        summary_tokens: int = 0,
        override_reason: str | None = None,
        outcome: str | None = None,
        now_iso: str | None = None,
    ) -> int:
        ts = now_iso if now_iso is not None else _now_iso()
        with self.connection:
            cur = self.connection.execute(
                """INSERT INTO delegation_events (
                    ts, project, parent_harness, task_class, worker_harness,
                    worker_model, profile, effort, raw_est_tokens,
                    summary_tokens, override_reason, outcome
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    ts, project, parent_harness, task_class, worker_harness,
                    worker_model, profile, effort, int(raw_est_tokens),
                    int(summary_tokens), override_reason, outcome,
                ),
            )
            assert cur.lastrowid is not None
            return cur.lastrowid

    def get_task(self, project: str, task_id: str) -> ManagedTask | None:
        row = self.connection.execute(
            "SELECT * FROM tasks WHERE project = ? AND task_id = ?", (project, task_id),
        ).fetchone()
        if row is None:
            return None
        return _managed_task(row, self._get_routing_row(project, task_id))

    def find_task(self, task_id: str, project: str | None = None) -> ManagedTask:
        parameters = [task_id]
        query = "SELECT * FROM tasks WHERE task_id = ?"
        if project is not None:
            query += " AND project = ?"
            parameters.append(project)
        rows = self.connection.execute(query, parameters).fetchall()
        if not rows:
            raise TaskNotFoundError(f"Task not found: {project + '/' if project else ''}{task_id}")
        if len(rows) > 1:
            raise ValueError(f"Task ID is ambiguous across projects: {task_id}; specify project")
        r = rows[0]
        return _managed_task(r, self._get_routing_row(str(r["project"]), str(r["task_id"])))

    def list_tasks(
        self, *, project: str | None = None, include_archived: bool = False,
    ) -> list[ManagedTask]:
        clauses = []
        parameters = []
        if project is not None:
            clauses.append("project = ?")
            parameters.append(project)
        if not include_archived:
            clauses.append("state != 'archived'")
        query = "SELECT * FROM tasks"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY updated_at DESC, project, task_id"
        return [_managed_task(row) for row in self.connection.execute(query, parameters)]

    def update_task_contract(
        self,
        project: str,
        task_id: str,
        *,
        acceptance_cmd: str | None = None,
        clear_acceptance: bool = False,
        allowed_paths: tuple[str, ...] | None = None,
        tier: int | None = None,
        model: str | None = None,
        base_ref: str | None = None,
        base_sha: str | None = None,
        source: str = "update:cli",
        audit_note: str | None = None,
        now_iso: str | None = None,
    ) -> ManagedTask:
        """Update contract boundaries/tests on an existing task without interrupting a live worker."""
        if tier is not None and (type(tier) is not int or tier not in (1, 2, 3)):
            raise ValueError("tier must be 1, 2, or 3")
        timestamp = now_iso if now_iso is not None else _now_iso()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.get_task(project, task_id)
            if current is None:
                raise TaskNotFoundError(f"Task not found: {project}/{task_id}")
            new_acc = None if clear_acceptance else (acceptance_cmd if acceptance_cmd is not None else current.acceptance_cmd)
            new_paths = tuple(allowed_paths) if allowed_paths is not None else current.allowed_paths
            new_tier = tier if tier is not None else current.tier
            new_model = model if model is not None else current.model
            updated = replace(
                current,
                acceptance_cmd=new_acc,
                allowed_paths=new_paths,
                tier=new_tier,
                model=new_model,
                base_ref=base_ref if base_ref is not None else current.base_ref,
                base_sha=base_sha if base_sha is not None else current.base_sha,
                updated_at=timestamp,
            )
            updated, changed = self._apply_contract_change(current, updated, reason=audit_note or source)
            self._store_task(updated)
            note = audit_note or f"allow={list(updated.allowed_paths)}"
            if changed:
                note = f"{note} · superseded evidence ({', '.join(changed)})"
            self.connection.execute(
                "INSERT INTO task_events (project, task_id, from_state, to_state, source, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (updated.project, updated.task_id, current.state, updated.state, source, note, timestamp),
            )
        self.publish_state(now_iso=timestamp)
        return updated

    def reopen_task(
        self,
        project: str,
        task_id: str,
        *,
        to_state: LifecycleState = "running",
        source: str = "reopen",
        reason: str = "reopened unmerged task",
        herdr_pane_id: str | None = None,
        herdr_agent: str | None = None,
        herdr_state: str | None = None,
        herdr_session: str | None = None,
        publish: bool = True,
        now_iso: str | None = None,
    ) -> ManagedTask:
        if to_state not in ("running", "ready_to_merge", "needs_you", "queued"):
            raise InvalidTransitionError(f"Cannot reopen directly into state: {to_state}")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must be a nonempty string")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a nonempty string")
        timestamp = now_iso if now_iso is not None else _now_iso()
        delegate_non_archived = False
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.get_task(project, task_id)
            if current is None:
                raise TaskNotFoundError(f"Task not found: {project}/{task_id}")
            if current.state != "archived":
                delegate_non_archived = True
            else:
                pane_val = (
                    None if herdr_pane_id == ""
                    else (herdr_pane_id if herdr_pane_id is not None else current.herdr_pane_id)
                )
                reopen_session = (
                    _clean_session(herdr_session) if herdr_session is not None
                    else self._bound_session(project, task_id)
                )
                if pane_val:
                    if herdr_pane_id is not None:
                        self._release_pane_from_others(project, task_id, pane_val, reopen_session)
                    elif self._pane_owners(
                        "SELECT project, task_id FROM tasks WHERE herdr_pane_id = ? AND state != 'archived' "
                        "AND NOT (project = ? AND task_id = ?)",
                        (pane_val, project, task_id), reopen_session,
                    ):
                        pane_val = None
                effective_herdr_state = herdr_state if herdr_state is not None else current.herdr_state
                if herdr_state is None and current.herdr_state == "closed":
                    if to_state == "running":
                        effective_herdr_state = "working"
                    elif to_state == "queued":
                        effective_herdr_state = None
                    elif to_state == "needs_you":
                        effective_herdr_state = "waiting" if pane_val else None
                    elif to_state == "ready_to_merge":
                        effective_herdr_state = "done" if pane_val else "closed"
                task = replace(
                    current,
                    state=to_state,
                    reason=reason.strip(),
                    herdr_pane_id=pane_val,
                    herdr_agent=herdr_agent if herdr_agent is not None else current.herdr_agent,
                    herdr_state=effective_herdr_state,
                    started_at=current.started_at if current.started_at is not None else (
                        timestamp if to_state == "running" else None
                    ),
                    completed_at=None if to_state != "ready_to_merge" else timestamp,
                    updated_at=timestamp,
                )
                self._store_task(task)
                self._sync_binding(
                    current, task, herdr_session=herdr_session, agent=task.herdr_agent,
                    source=source.strip(), timestamp=timestamp,
                    # Reopening into running onto any effective pane -- explicitly repeated or
                    # retained from the archived row, session supplied or retained -- is an
                    # explicit rebind: a new binding version, so a pre-archive observation of
                    # the old version can never fail the reopened task.
                    rebind=to_state == "running" and bool(pane_val),
                )
                self._record_event(task, "archived", source.strip())
        if delegate_non_archived:
            return self.transition_task(
                project,
                task_id,
                to_state,
                source=source,
                reason=reason,
                herdr_pane_id=herdr_pane_id,
                herdr_agent=herdr_agent,
                herdr_state=herdr_state,
                herdr_session=herdr_session,
                # transition_task resolves the effective (supplied or retained) pane.
                rebind=True if to_state == "running" and herdr_pane_id != "" else None,
                publish=publish,
                now_iso=timestamp,
            )
        if publish:
            self.publish_state(now_iso=timestamp)
        return task

    def transition_task(
        self, project: str, task_id: str, to_state: LifecycleState, *, source: str,
        reason: str | None = None, herdr_pane_id: str | None = None,
        herdr_agent: str | None = None, herdr_state: str | None = None,
        backend: str | None = None, executor: str | None = None, model: str | None = None,
        review_rounds: int | None = None, last_review_lane: str | None = None,
        expected_from_states: Collection[LifecycleState] | None = None,
        preserve_held: bool = False,
        origin_pane_id: str | None = None,
        herdr_session: str | None = None,
        origin_session: str | None = None,
        rebind: bool | None = None,
        publish: bool = True, now_iso: str | None = None,
        expected_attempt_id: int | None = None,
        publish_evidence: Collection[tuple[str, str, int]] = (),
        contract_guard: Callable[[ManagedTask], bool] | None = None,
        before_commit: Callable[[ManagedTask], None] | None = None,
        launch_id: str | None = None,
    ) -> ManagedTask:
        """Change a task's lifecycle state in one IMMEDIATE transaction.

        `expected_attempt_id` makes the change conditional on the task still being that
        attempt (checked inside the transaction); a mismatch raises StaleAttemptError and
        changes nothing. `contract_guard(current)` must return True (the caller's captured
        contract is still the task's contract) or StaleContractError is raised.
        `before_commit(current)` runs under the same write lock (for example to write the
        receipt), and `publish_evidence` rows (table, key, id) become admissible in the same
        transaction, so readiness, receipt, and evidence appear together or not at all.

        `herdr_session` names the Herdr session that owns `herdr_pane_id` (CP03): the pane is
        then bound session-qualified (a new binding version), and it is taken only from tasks
        bound to the same pane in the same session (an empty session is a legacy wildcard).
        A hook's `origin_session` that differs from the task's known bound session is skipped.
        `rebind` marks an explicit launch/rebind that must start a new binding version even on
        the identical (session, pane), session-qualified or sessionless (owning launch
        boundaries pass `rebind=True`); by default an explicit pane written with a transition
        into `running` from any other state is one. Hooks and metadata-only updates never
        rebind. `launch_id` names the worker launch claim whose process owns the pane bound here
        (recorded on the new binding, so a proven closure settles exactly that claim).
        """
        if to_state not in ALLOWED_TRANSITIONS:
            raise InvalidTransitionError(f"Unknown lifecycle state: {to_state}")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must be a nonempty string")
        if executor is not None and not is_canonical_harness(executor):
            raise ValueError(f"executor must be 'claude', 'codex', 'agy', 'gemini', or a registered harness (got {executor!r})")
        if review_rounds is not None and (type(review_rounds) is not int or review_rounds < 0):
            raise ValueError("review_rounds must be a nonnegative integer")
        metadata = {
            "herdr_pane_id": herdr_pane_id, "herdr_agent": herdr_agent,
            "herdr_state": herdr_state, "backend": backend, "executor": executor,
            "model": model, "review_rounds": review_rounds, "last_review_lane": last_review_lane,
        }
        changes = {
            name: (None if name == "herdr_pane_id" and value == "" else value)
            for name, value in metadata.items()
            if value is not None
        }
        if herdr_state == "closed" and herdr_pane_id is None:
            changes["herdr_pane_id"] = None
        if reason is not None:
            changes["reason"] = reason
        timestamp = now_iso if now_iso is not None else _now_iso()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.get_task(project, task_id)
            if current is None:
                raise TaskNotFoundError(f"Task not found: {project}/{task_id}")
            if expected_attempt_id is not None and int(current.attempt_id or 1) != int(expected_attempt_id):
                raise StaleAttemptError(
                    f"{project}/{task_id}: attempt {expected_attempt_id} is superseded by attempt "
                    f"{current.attempt_id}; its completion is ignored"
                )
            if contract_guard is not None and not contract_guard(current):
                raise StaleContractError(
                    f"{project}/{task_id}: the contract changed while this run was in flight; "
                    "its completion is ignored"
                )
            publishing = before_commit is not None or bool(publish_evidence)

            def skipped() -> ManagedTask:
                # A publication never silently skips: its evidence and receipt would be orphaned.
                if publishing:
                    raise InvalidTransitionError(
                        f"{project}/{task_id}: transition to {to_state} was skipped from {current.state}; "
                        "evidence not published"
                    )
                return current

            if expected_from_states is not None and current.state not in expected_from_states:
                return skipped()
            effective_to_state: LifecycleState = to_state
            if preserve_held and current.state == "held" and to_state != "held":
                effective_to_state = "held"
                changes.pop("reason", None)
            is_hook_source = (source == "claude_hook" or source.startswith("hook") or source.endswith("_hook"))
            hook_session = _clean_session(origin_session) if is_hook_source else ""
            if hook_session:
                # A hook from another Herdr session reports a different pane that merely shares
                # this pane ID: it never touches a task bound in a known session.
                bound_session = self._bound_session(project, task_id)
                if bound_session and bound_session != hook_session:
                    return skipped()
            if is_hook_source and origin_pane_id:
                if current.herdr_pane_id and current.herdr_pane_id != origin_pane_id:
                    return skipped()
                if current.herdr_pane_id is None and current.state == "running" and herdr_state == "closed":
                    if self._pane_owners(
                        "SELECT project, task_id FROM tasks WHERE herdr_pane_id = ? "
                        "AND NOT (project = ? AND task_id = ?) "
                        "AND (state != 'archived' OR (? IS NOT NULL AND updated_at >= ?))",
                        (origin_pane_id, project, task_id, current.started_at, current.started_at),
                        hook_session,
                    ):
                        return skipped()
            if is_hook_source and current.herdr_state == "closed" and current.state != "running":
                if effective_to_state != "failed":
                    return skipped()
                changes["herdr_pane_id"] = None
                changes["herdr_state"] = "closed"
            claimed_pane = changes.get("herdr_pane_id")
            if (claimed_pane and current.herdr_pane_id != claimed_pane
                    and is_hook_source):
                # Archived owners fence delayed hooks only after this task started.
                owner = self._pane_owners(
                    "SELECT project, task_id FROM tasks WHERE herdr_pane_id = ? "
                    "AND NOT (project = ? AND task_id = ?) "
                    "AND (state != 'archived' OR (? IS NOT NULL AND "
                    "CASE WHEN ? IS NULL THEN updated_at ELSE COALESCE(started_at, updated_at) END >= ?))",
                    (claimed_pane, project, task_id, current.started_at,
                     current.herdr_pane_id, current.started_at),
                    hook_session,
                )
                if owner:
                    changes.pop("herdr_pane_id", None)
                    if effective_to_state == "needs_you" and (reason or "").strip().lower() in {
                        "waiting for permission", "waiting for your answer", "waiting for answer", "executor idle",
                    }:
                        return skipped()
                    if changes.get("herdr_state") in {"blocked", "waiting", "idle"}:
                        changes["herdr_state"] = "closed"
            if herdr_state is None and current.herdr_state == "closed":
                next_herdr_state = current.herdr_state
                if effective_to_state == "running":
                    next_herdr_state = "working"
                elif effective_to_state in ("queued", "verifying", "reviewing"):
                    next_herdr_state = None
                elif effective_to_state == "ready_to_merge" and not is_hook_source:
                    next_herdr_state = "done"
                elif effective_to_state == "needs_you" and not is_hook_source:
                    next_herdr_state = "waiting" if (changes.get("herdr_pane_id") or current.herdr_pane_id) else None
                changes["herdr_state"] = next_herdr_state
            state_changed = effective_to_state != current.state
            late_closed_failure = (is_hook_source and current.herdr_state == "closed"
                                   and current.state == "ready_to_merge" and effective_to_state == "failed")
            if state_changed and effective_to_state not in ALLOWED_TRANSITIONS[current.state] and not late_closed_failure:
                raise InvalidTransitionError(f"Illegal transition: {current.state} -> {effective_to_state}")
            # Every legality check and conditional return is above; only now may the caller's
            # receipt be written and its evidence published, in this same transaction.
            if before_commit is not None:
                before_commit(current)
            for table, key, row_id in publish_evidence:
                set_evidence_state(self.connection, table, key, int(row_id), PUBLISHED)
            metadata_changed = any(
                getattr(current, name) != value for name, value in changes.items()
            )
            # The session that owns the pane written here: explicit, or the hook's own session
            # when a hook claims a pane; None keeps the existing binding (legacy writers).
            binding_session = herdr_session
            if binding_session is None and hook_session and changes.get("herdr_pane_id"):
                binding_session = hook_session
            if is_hook_source:
                explicit_rebind = False
            elif rebind is not None:
                # An explicit launch/rebind owns the effective pane: the one written here, else
                # the retained one (a cleared pane has nothing to bind).
                explicit_rebind = bool(rebind) and bool(changes.get("herdr_pane_id", current.herdr_pane_id))
            else:
                # A pane written by a non-hook transition into running is a new launch onto it.
                explicit_rebind = (
                    effective_to_state == "running" and current.state != "running"
                    and bool(changes.get("herdr_pane_id"))
                )
            binding_changed = self._binding_change_needed(
                current, changes.get("herdr_pane_id", current.herdr_pane_id), binding_session,
                rebind=explicit_rebind,
            )
            if not state_changed and not metadata_changed and not binding_changed:
                return current
            if state_changed:
                changes["reason"] = reason
                if effective_to_state == "running" and current.started_at is None:
                    changes["started_at"] = timestamp
                changes["completed_at"] = (
                    timestamp if effective_to_state in ("ready_to_merge", "failed", "archived") else None
                )
            task = replace(current, state=effective_to_state, updated_at=timestamp, **changes)
            self._store_task(task)
            # Session-aware pane ownership: binds (session, pane) and releases it from other tasks
            # bound to the same pane in the same session only (CP03).
            self._sync_binding(
                current, task, herdr_session=binding_session, agent=task.herdr_agent,
                source=source, timestamp=timestamp, rebind=explicit_rebind, launch_id=launch_id,
            )
            self._record_event(task, current.state, source)
            if effective_to_state == "archived" and source in ("clean", "clean:merged"):
                self.mark_task_goal_merged(project, task_id, now_iso=timestamp)
        if publish:
            self.publish_state(now_iso=timestamp)
        return task

    def create_goal(
        self,
        goal_id: str,
        title: str,
        *,
        project: str | None = None,
        wave_branch: str | None = None,
        planned_sessions: int = 0,
        owner_planner: str | None = None,
        contract: Mapping[str, str | None] | None = None,
        publish: bool = True,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(goal_id, str) or not _GOAL_ID_RE.fullmatch(goal_id):
            raise ValueError(
                "goal_id must be a non-empty string matching ^[a-zA-Z0-9._-]+$"
            )
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title must be a non-empty string")
        if type(planned_sessions) is not int or planned_sessions < 0:
            raise ValueError("planned_sessions must be a non-negative integer")
        clean_title = title.strip()
        clean_project = project.strip() or None if isinstance(project, str) else None
        clean_wave = wave_branch.strip() or None if isinstance(wave_branch, str) else None
        clean_owner = owner_planner.strip() or None if isinstance(owner_planner, str) else None
        timestamp = now_iso if now_iso is not None else _now_iso()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            existing = self.connection.execute(
                "SELECT 1 FROM goals WHERE goal_id = ?", (goal_id,),
            ).fetchone()
            if existing is not None:
                raise ValueError(f"Goal already exists: {goal_id}")
            self.connection.execute(
                "INSERT INTO goals "
                "(goal_id, title, project, wave_branch, planned_sessions, status, created_at, updated_at, owner_planner) "
                "VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?)",
                (goal_id, clean_title, clean_project, clean_wave, planned_sessions, timestamp, timestamp, clean_owner),
            )
            if contract is not None:
                self._write_goal_contract(goal_id, contract)
            row = self.connection.execute(
                "SELECT * FROM goals WHERE goal_id = ?", (goal_id,),
            ).fetchone()
        if publish:
            self.publish_state(now_iso=timestamp)
        return dict(row)

    def _write_goal_contract(self, goal_id: str, contract: Mapping[str, str | None]) -> None:
        """Replace all contract columns at once, inside the caller's write transaction."""
        unknown = set(contract) - set(GOAL_CONTRACT_COLUMNS)
        if unknown:
            raise ValueError(f"Unknown goal contract columns: {', '.join(sorted(unknown))}")
        assignments = ", ".join(f"{column} = ?" for column in GOAL_CONTRACT_COLUMNS)
        self.connection.execute(
            f"UPDATE goals SET {assignments} WHERE goal_id = ?",
            (*(contract.get(column) for column in GOAL_CONTRACT_COLUMNS), goal_id),
        )

    def get_goal(self, goal_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM goals WHERE goal_id = ?", (goal_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def update_goal(
        self,
        goal_id: str,
        *,
        title: str | None = None,
        project: str | None = None,
        wave_branch: str | None = None,
        planned_sessions: int | None = None,
        status: str | None = None,
        owner_planner: str | None = None,
        contract: Mapping[str, str | None] | None = None,
        publish: bool = True,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        if title is not None and (not isinstance(title, str) or not title.strip()):
            raise ValueError("title must be a non-empty string")
        if planned_sessions is not None and (type(planned_sessions) is not int or planned_sessions < 0):
            raise ValueError("planned_sessions must be a non-negative integer")
        if status is not None and status not in VALID_GOAL_STATUSES:
            raise ValueError(f"status must be one of {VALID_GOAL_STATUSES} (got {status!r})")
        timestamp = now_iso if now_iso is not None else _now_iso()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.connection.execute(
                "SELECT * FROM goals WHERE goal_id = ?", (goal_id,),
            ).fetchone()
            if current is None:
                raise GoalNotFoundError(f"Goal not found: {goal_id}")
            new_title = title.strip() if title is not None else current["title"]
            new_project = (
                (project.strip() or None) if isinstance(project, str) else current["project"]
            )
            new_wave = (
                (wave_branch.strip() or None) if isinstance(wave_branch, str) else current["wave_branch"]
            )
            new_planned = planned_sessions if planned_sessions is not None else current["planned_sessions"]
            new_status = status if status is not None else current["status"]
            new_owner = (
                (owner_planner.strip() or None) if isinstance(owner_planner, str) else current["owner_planner"]
            )
            self.connection.execute(
                "UPDATE goals SET title = ?, project = ?, wave_branch = ?, "
                "planned_sessions = ?, status = ?, owner_planner = ?, updated_at = ? WHERE goal_id = ?",
                (new_title, new_project, new_wave, new_planned, new_status, new_owner, timestamp, goal_id),
            )
            if contract is not None:
                self._write_goal_contract(goal_id, contract)
            row = self.connection.execute(
                "SELECT * FROM goals WHERE goal_id = ?", (goal_id,),
            ).fetchone()
        if publish:
            self.publish_state(now_iso=timestamp)
        return dict(row)

    def link_task_to_goal(
        self,
        goal_id: str,
        project: str,
        task_id: str,
        *,
        merged: bool = False,
        publish: bool = True,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        timestamp = now_iso if now_iso is not None else _now_iso()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            goal_row = self.connection.execute(
                "SELECT 1 FROM goals WHERE goal_id = ?", (goal_id,),
            ).fetchone()
            if goal_row is None:
                raise GoalNotFoundError(f"Goal not found: {goal_id}")
            task = self.get_task(project, task_id)
            if task is None:
                raise TaskNotFoundError(f"Task not found: {project}/{task_id}")
            merged_at = timestamp if merged else None
            self.connection.execute(
                """INSERT INTO task_goals (project, task_id, goal_id, merged_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(project, task_id) DO UPDATE SET
                    goal_id = excluded.goal_id,
                    merged_at = CASE
                        WHEN excluded.merged_at IS NOT NULL THEN excluded.merged_at
                        WHEN task_goals.goal_id = excluded.goal_id THEN task_goals.merged_at
                        ELSE NULL
                    END""",
                (project, task_id, goal_id, merged_at),
            )
            self.connection.execute(
                "UPDATE goals SET updated_at = ? WHERE goal_id = ?",
                (timestamp, goal_id),
            )
            row = self.connection.execute(
                "SELECT project, task_id, goal_id, merged_at FROM task_goals "
                "WHERE project = ? AND task_id = ?",
                (project, task_id),
            ).fetchone()
        if publish:
            self.publish_state(now_iso=timestamp)
        return dict(row)

    def mark_task_goal_merged(
        self,
        project: str,
        task_id: str,
        *,
        now_iso: str | None = None,
    ) -> None:
        timestamp = now_iso if now_iso is not None else _now_iso()

        def _apply() -> None:
            mark_task_goal_merged(self.connection, project, task_id, merged_at=timestamp)

        if self.connection.in_transaction:
            _apply()
        else:
            with self.connection:
                self.connection.execute("BEGIN IMMEDIATE")
                _apply()

    def stamp_task_merged(
        self, project: str, task_id: str, *, merged_at: str, resolution: str = "merged",
    ) -> None:
        """Stamp proved merge facts on a task; the first `merged_at` is kept.

        `merged` upgrades `wave_merged`; `wave_merged` only fills an unstamped row. Joins the
        caller's open transaction, or commits its own.
        """
        if resolution not in MERGE_RESOLUTIONS:
            raise ValueError(f"resolution must be one of {MERGE_RESOLUTIONS} (got {resolution!r})")
        if not isinstance(merged_at, str) or not merged_at.strip():
            raise ValueError("merged_at must be a nonempty timestamp")
        guard = " AND resolution IS NULL" if resolution == "wave_merged" else ""

        def _apply() -> None:
            self.connection.execute(
                "UPDATE tasks SET resolution = ?, merged_at = COALESCE(merged_at, ?) "
                "WHERE project = ? AND task_id = ?" + guard,
                (resolution, merged_at, project, task_id),
            )

        if self.connection.in_transaction:
            _apply()
        else:
            with self.connection:
                self.connection.execute("BEGIN IMMEDIATE")
                _apply()

    def record_accepted_event(
        self, project: str, task_id: str, *, reason: str, head_sha: str,
        downgraded_blockers: int = 0, now_iso: str | None = None,
        attempt_id: int | None = None, contract_fingerprint: str | None = None,
        actor: str | None = None, expires_at: str | None = None, pending: bool = False,
    ) -> int:
        """Audit `accept` and record a structured waiver bound to one attempt, head, and contract.

        Returns the audit event id; the waiver row carries the same id so admission can name it.
        """
        timestamp = now_iso if now_iso is not None else _now_iso()
        task = self.get_task(project, task_id)
        if task is None:
            raise TaskNotFoundError(f"Task not found: {project}/{task_id}")
        attempt = int(attempt_id if attempt_id is not None else (task.attempt_id or 1))
        who = (actor or "").strip() or "planner"
        detail = json.dumps({
            "reason": reason, "head_sha": head_sha, "downgraded_blockers": downgraded_blockers,
            "attempt_id": attempt, "contract_fingerprint": contract_fingerprint,
            "actor": who, "expires_at": expires_at,
        }, ensure_ascii=False)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            cursor = self.connection.execute(
                "INSERT INTO task_events (project, task_id, from_state, to_state, source, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (project, task_id, task.state, task.state, ACCEPTED_EVENT_SOURCE, detail, timestamp),
            )
            assert cursor.lastrowid is not None
            self.connection.execute(
                "INSERT INTO waivers (project, task_id, attempt_id, head_sha, contract_fingerprint, tier, "
                "actor, reason, downgraded_blockers, accepted_at, expires_at, event_id, pending) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (project, task_id, attempt, head_sha, contract_fingerprint, task.tier, who, reason,
                 int(downgraded_blockers), timestamp, expires_at, cursor.lastrowid, 1 if pending else 0),
            )
        return cursor.lastrowid

    def discard_event(self, event_id: int) -> None:
        """Remove an audit row whose paired step failed, so it can never count as acceptance."""
        with self.connection:
            self.connection.execute("UPDATE waivers SET superseded = 1 WHERE event_id = ?", (event_id,))
            self.connection.execute("DELETE FROM task_events WHERE event_id = ?", (event_id,))

    def amend_task_contract(
        self,
        project: str,
        task_id: str,
        *,
        reason: str,
        allowed_paths: tuple[str, ...] | None = None,
        add_allowed_paths: tuple[str, ...] | None = None,
        acceptance_cmd: str | None = None,
        base_sha: str | None = None,
        base_ref: str | None = None,
        tier: int | None = None,
        contract_path: Path | None = None,
        now_iso: str | None = None,
    ) -> tuple[ManagedTask, dict[str, Any]]:
        """Amend a task's contract in SQLite, its `.ocx.json`, and the audit trail in one step."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("--reason must be non-empty")
        if allowed_paths is not None and add_allowed_paths is not None:
            raise ValueError("Use either --allow (replace in full) or --add-allow (append), not both.")
        if tier is not None and (type(tier) is not int or tier not in (1, 2, 3)):
            raise ValueError("--tier must be 1, 2, or 3")
        if (allowed_paths is None and add_allowed_paths is None and acceptance_cmd is None
                and base_sha is None and base_ref is None and tier is None):
            raise ValueError(
                "Nothing to amend: pass --allow, --add-allow, --acceptance, --base-sha, --base-ref, or --tier."
            )
        if allowed_paths is not None and not allowed_paths:
            raise ValueError("--allow requires at least one path")
        timestamp = now_iso if now_iso is not None else _now_iso()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.get_task(project, task_id)
            if current is None:
                raise TaskNotFoundError(f"Task not found: {project}/{task_id}")
            if allowed_paths is not None:
                new_paths = tuple(dict.fromkeys(allowed_paths))
            elif add_allowed_paths is not None:
                new_paths = tuple(dict.fromkeys([*current.allowed_paths, *add_allowed_paths]))
            else:
                new_paths = current.allowed_paths
            updated = replace(
                current,
                allowed_paths=new_paths,
                acceptance_cmd=acceptance_cmd if acceptance_cmd is not None else current.acceptance_cmd,
                base_sha=base_sha if base_sha is not None else current.base_sha,
                base_ref=base_ref if base_ref is not None else current.base_ref,
                tier=tier if tier is not None else current.tier,
                updated_at=timestamp,
            )
            before = {
                "allowed_paths": list(current.allowed_paths), "acceptance_cmd": current.acceptance_cmd,
                "base_sha": current.base_sha, "base_ref": current.base_ref, "tier": current.tier,
            }
            after = {
                "allowed_paths": list(updated.allowed_paths), "acceptance_cmd": updated.acceptance_cmd,
                "base_sha": updated.base_sha, "base_ref": updated.base_ref, "tier": updated.tier,
            }
            diff: dict[str, Any] = {"reason": reason.strip(), "before": before, "after": after}
            updated, changed = self._apply_contract_change(current, updated, reason=reason.strip())
            if changed:
                diff["superseded_evidence"] = True
                diff["changed_terms"] = list(changed)
                if current.state != updated.state:
                    diff["reopened_from"] = current.state
                # The review in flight was admitted under the old contract and fails closed on
                # publish (StaleContractError). Free its single-flight row so a review of the new
                # contract is admissible; the old holder's release is owner-guarded, so it can
                # never delete the new review's row. A contract-neutral amend keeps the lock.
                if _table_exists(self.connection, "mcp_review_locks"):
                    self.connection.execute(
                        "DELETE FROM mcp_review_locks WHERE project = ? AND task_id = ?",
                        (project, task_id),
                    )
            self._store_task(updated)
            self.connection.execute(
                "INSERT INTO task_events (project, task_id, from_state, to_state, source, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (project, task_id, current.state, updated.state, AMENDED_EVENT_SOURCE,
                 json.dumps(diff, ensure_ascii=False), timestamp),
            )
            if contract_path is not None and contract_path.is_file():
                from .contracts import load_contract, save_contract

                contract = load_contract(contract_path)
                save_contract(replace(
                    contract,
                    allowed_paths=updated.allowed_paths,
                    acceptance_cmd=updated.acceptance_cmd,
                    base_sha=updated.base_sha,
                    base_ref=updated.base_ref,
                    tier=updated.tier,
                ), contract_path)
        self.publish_state(now_iso=timestamp)
        return updated, diff

    def list_goals(self, *, include_done: bool = False) -> list[GoalSummary]:
        return list_goals_from_connection(self.connection, include_done=include_done)

    def list_goal_tasks(self, goal_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """SELECT
                tg.project,
                tg.task_id,
                tg.goal_id,
                tg.merged_at,
                t.state,
                t.executor,
                t.branch,
                t.reason,
                t.updated_at
            FROM task_goals tg
            LEFT JOIN tasks t ON t.project = tg.project AND t.task_id = tg.task_id
            WHERE tg.goal_id = ?
            ORDER BY tg.project, tg.task_id""",
            (goal_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_events(self, project: str, task_id: str) -> list[TaskEventRecord]:
        rows = self.connection.execute(
            "SELECT * FROM task_events WHERE project = ? AND task_id = ? ORDER BY event_id",
            (project, task_id),
        )
        known = {item.name for item in fields(TaskEventRecord)}
        # Additive columns (e.g. superseded) never break older record shapes.
        return [TaskEventRecord(**{k: v for k, v in dict(row).items() if k in known}) for row in rows]

    def build_snapshot(self, *, now_iso: str | None = None) -> StateSnapshot:
        timestamp = now_iso if now_iso is not None else _now_iso()
        tasks = list(self.managed_task_snapshots(now_iso=timestamp).values())
        tasks.sort(key=lambda task: (
            STATE_PRIORITY[task.state], -_timestamp(task.last_event_at), task.project, task.task_id,
        ))
        counts = {state: 0 for state in ("needs_you", "ready_to_merge", "running", "failed")}
        for task in tasks:
            counts[task.state] += 1
        from .tokens import get_today_telemetry, has_telemetry

        today_prefix = timestamp[:10] if len(timestamp) >= 10 else None
        try:
            summary = get_today_telemetry(self.connection, today_prefix=today_prefix, now=timestamp)
        except ValueError:
            # No provable owner: publish the task state without any usage claim.
            summary = None
        telemetry = summary if summary is not None and has_telemetry(summary) else None
        active_goals = self.list_goals(include_done=False)
        return StateSnapshot(
            version=STATE_VERSION,
            updated_at=timestamp,
            counts=counts,
            tasks=tasks,
            telemetry=telemetry,
            goals=active_goals or None,
            planner_waits=list_planner_waits_from_connection(self.connection) or None,
        )

    def publish_state(self, *, now_iso: str | None = None) -> StateSnapshot:
        if self.state_path is None:
            return self.build_snapshot(now_iso=now_iso)
        # Built inside the shared snapshot lock from a fresh read, so a stale build can never
        # overwrite a newer goal stop/resume, claim, review lock or binding (CP04).
        return write_state_snapshot(
            None, self.state_path, rebuild=lambda: self.build_snapshot(now_iso=now_iso),
        )

    def managed_task_snapshots(self, *, now_iso: str | None = None) -> dict[tuple[str, str], TaskSnapshot]:
        """The TaskSnapshot `publish_state` emits for each non-archived managed task."""
        timestamp = now_iso if now_iso is not None else _now_iso()
        return self._snapshots_from_rows(
            task_runtime_rows(self.connection, include_archived=False), now_iso=timestamp,
        )

    @staticmethod
    def _snapshots_from_rows(
        rows: list[tuple[dict[str, Any], dict[str, Any] | None]], *, now_iso: str,
    ) -> dict[tuple[str, str], TaskSnapshot]:
        """TaskSnapshots of joined (task, binding) rows: each pane with its own row's binding."""
        now_epoch = _timestamp(now_iso)
        snapshots: dict[tuple[str, str], TaskSnapshot] = {}
        for row, binding in rows:
            task = _managed_task(row)
            ui_state = LIFECYCLE_TO_UI_STATE[task.state]
            if ui_state is None:
                continue
            view = _binding_snapshot_fields(task.herdr_pane_id, binding)
            elapsed_sec = None
            if ui_state == "running" and task.started_at:
                elapsed_sec = max(0, int(now_epoch - _timestamp(task.started_at)))
            snapshots[(task.project, task.task_id)] = TaskSnapshot(
                task_id=task.task_id, project=task.project, state=ui_state,
                executor=task.executor, model=task.model, worktree=task.worktree,
                herdr_pane_id=task.herdr_pane_id, herdr_agent=task.herdr_agent,
                herdr_state=task.herdr_state, review_rounds=task.review_rounds,
                last_review_lane=task.last_review_lane, last_event_at=task.updated_at,
                elapsed_sec=elapsed_sec, summary=_summary(task),
                **{name: value for name, value in view.items() if name in SNAPSHOT_BINDING_FIELDS},
            )
        return snapshots

    def managed_sync_records(self, *, now_iso: str | None = None) -> list[dict[str, Any]]:
        """Every managed task (archived included) as a `reconcile_state` managed record (CP03).

        Read from SQLite only -- never from telemetry ledgers -- so a managed task without any
        ledger event, and its durable binding, survive a Herdr outage in `sync`.
        """
        timestamp = now_iso if now_iso is not None else _now_iso()
        # One joined read: every snapshot and record pairs a pane with its own binding row.
        rows = task_runtime_rows(self.connection, include_archived=True)
        snapshots = self._snapshots_from_rows(rows, now_iso=timestamp)
        records: list[dict[str, Any]] = []
        for row, raw_binding in rows:
            key = (str(row["project"]), str(row["task_id"]))
            record: dict[str, Any] = {
                "project": key[0], "task_id": key[1], "worktree": row.get("worktree"),
                "managed_snapshot": snapshots.get(key), "lifecycle_state": str(row.get("state") or ""),
                # Durability comes from the public snapshot fields (what publish_state emits)...
                "runtime_durable": bool(_binding_snapshot_fields(row.get("herdr_pane_id"), raw_binding)),
            }
            if raw_binding is not None:
                # ...while live-agent matching uses the raw ownership metadata of the same joined row:
                # a superseded/closed or sessionless binding is never mistaken for "unbound".
                task_pane = str(row.get("herdr_pane_id") or "")
                status = str(raw_binding["status"] or "")
                record.update(
                    herdr_session=_clean_session(raw_binding["herdr_session"]),
                    herdr_binding_pane=str(raw_binding["pane_id"] or ""),
                    herdr_binding_status=status,
                    binding_version=int(raw_binding["binding_version"]),
                    runtime_health=str(raw_binding["runtime_health"] or "live"),
                    # An active binding the task row no longer points at owns nothing (fail closed).
                    binding_owned=status != "active" or str(raw_binding["pane_id"] or "") == task_pane,
                )
            records.append(record)
        return records
