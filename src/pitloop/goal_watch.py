"""Zero-token goal watch: observe one goal and report when somebody has to act.

The watch reads the ledger through short-lived read-only connections, refreshes token
usage with a bounded subset sync, and optionally looks at the planner pane. It never
sends a model request. Its only control action is ``TaskStateMachine.stop_goal`` once
the agents' spend reaches ``agents_cap_usd``; the token sync is its only other write.

Exit codes of ``run_goal_watch``: 0 quiet until ``max_seconds``, 3 action needed (also
after MAX_READ_ERRORS failed reads in a row), 1 configuration or input error.

Once-only alerts (new merges, the 80% and driver-cap warnings, policy violations) live
in ``WatchMemo``. A caller that restarts the watch passes the previous result's memo back,
otherwise those alerts fire again.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
import sqlite3
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from . import herdr
from .insights import _weighted_cost_usd
from .loop_engine import check_goal_executor_policy, check_goal_reviewer_policy
from .state_machine import TaskStateMachine
from .tokens import sync_token_logs
from .workspace_profiles import get_active_workspace_profile

LIVE_STATES = frozenset({"queued", "running", "verifying", "reviewing", "held"})
HOLD_THRESHOLDS = {"failed": 0, "needs_you": 600, "ready_to_merge": 1200}
BLOCKED_S = 120
STUCK_S = 600
IDLE_S = 600
LIVE_S = 5400
MAX_READ_ERRORS = 5
SYNC_MAX_AGE_DAYS = 1.0
EXIT_QUIET, EXIT_ERROR, EXIT_ACTION = 0, 1, 3
ACTOR = "goal-watch"


class WatchConfigError(ValueError):
    """The goal or the arguments cannot be watched; retrying would not help."""


@dataclass(frozen=True)
class WatchConfig:
    interval_sec: float = 30.0
    max_seconds: float | None = None  # None watches until there is something to do
    sync_interval_sec: float = 0.0  # 0 syncs on every poll
    blocked_s: float = BLOCKED_S
    stuck_s: float = STUCK_S
    idle_s: float = IDLE_S
    live_s: float = LIVE_S
    hold_thresholds: Mapping[str, float] = field(default_factory=lambda: dict(HOLD_THRESHOLDS))
    # None keeps the limit stored with the goal.
    agents_cap_usd: float | None = None
    driver_cap_usd: float | None = None
    wall_clock_hours: float | None = None
    agent_session_ids: tuple[str, ...] = ()
    driver_session_ids: tuple[str, ...] = ()
    # None counts spend from the goal's creation and time from its first loop run.
    start: str | float | None = None
    planner_pane: str | None = None
    planner_session: str | None = None
    profile: Any = None  # None means the active workspace profile
    custom_harnesses: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class TaskView:
    task_id: str
    state: str
    age: float = 0.0  # seconds since the last state change
    merged: bool = False
    merged_before: bool = False
    pending_until: float | None = None  # expiry of the latest open question
    project: str = ""

    @property
    def key(self) -> str:
        return f"{self.project}/{self.task_id}"


@dataclass(frozen=True)
class PlannerView:
    status: str = "unavailable"  # working, blocked, idle, done, missing, unavailable or unknown
    status_age: float = 0.0
    screen_age: float = 0.0


@dataclass(frozen=True)
class LaunchRecord:
    """A recorded (harness, model) pair that worked on or reviewed one task."""

    task_id: str
    harness: str
    model: str


@dataclass(frozen=True)
class Snapshot:
    now: float
    goal_status: str = "active"
    tasks: tuple[TaskView, ...] = ()
    planned_sessions: int = 0
    planner: PlannerView = PlannerView()
    reviews: tuple[LaunchRecord, ...] = ()
    workers: tuple[LaunchRecord, ...] = ()
    reviewer_policy: str | None = None
    executor_policy: str | None = None
    agents_cap_usd: float | None = None
    driver_cap_usd: float | None = None
    wall_clock_hours: float | None = None
    agents_usd: float = 0.0
    driver_usd: float = 0.0
    unattributed_workspace_usd: float = 0.0
    hours: float = 0.0
    warned: bool = False
    driver_warned: bool = False
    reported: frozenset[str] = frozenset()  # policy violations already reported


@dataclass(frozen=True)
class PaneObservation:
    status: str = "unavailable"
    screen: str | None = None


@dataclass
class WatchMemo:
    """What one watch remembers between polls (JSON-safe through to_dict/from_dict)."""

    goal_id: str = ""
    baselined: bool = False
    merged: list[str] = field(default_factory=list)
    warned: bool = False
    driver_warned: bool = False
    reported: list[str] = field(default_factory=list)
    planner_pane: str = ""
    planner_status: str = ""
    planner_since: float = 0.0
    screen_hash: str = ""
    screen_since: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> WatchMemo:
        return cls(**{key: value for key, value in raw.items() if key in cls.__dataclass_fields__})


@dataclass(frozen=True)
class WatchResult:
    goal_id: str
    exit_code: int
    reasons: tuple[str, ...] = ()
    agents_usd: float = 0.0
    driver_usd: float = 0.0
    unattributed_workspace_usd: float = 0.0
    hours: float = 0.0
    polls: int = 0
    goal_stopped: bool = False  # this watch stopped the goal, or found it already stopped
    error: str | None = None
    memo: WatchMemo = field(default_factory=WatchMemo)

    @property
    def action(self) -> bool:
        return self.exit_code == EXIT_ACTION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload.update(action=self.action, reasons=list(self.reasons))
        return payload


# --- pure rules ---


def fingerprint(screen: str) -> str:
    """Hash a pane screen so that spinners and ticking counters never look like progress."""
    text = "".join(char for char in screen if not 0x2800 <= ord(char) <= 0x28FF)
    text = re.sub(r"[0-9.]+ *(ms|s|m|h|k|%)?", "", text)
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _limit(snapshot: Snapshot, config: WatchConfig, name: str) -> float | None:
    override = getattr(config, name)
    return getattr(snapshot, name) if override is None else override


def agents_cap_breached(snapshot: Snapshot, config: WatchConfig) -> bool:
    cap = _limit(snapshot, config, "agents_cap_usd")
    return cap is not None and snapshot.agents_usd >= cap


def _minutes(seconds: float) -> int:
    return int(seconds // 60)


def _task_reasons(snapshot: Snapshot, config: WatchConfig) -> list[str]:
    reasons: list[str] = []
    for task in snapshot.tasks:
        if task.merged:
            if not task.merged_before:
                reasons.append(f"merged: {task.task_id}")
            continue
        hold = config.hold_thresholds.get(task.state)
        if hold is not None:
            waiting = (
                task.state == "needs_you"
                and task.pending_until is not None and snapshot.now < task.pending_until
            )
            if task.age >= hold and not waiting:
                reasons.append(f"{task.state} for {_minutes(task.age)} min: {task.task_id}")
        elif task.state in LIVE_STATES and task.age >= config.live_s:
            reasons.append(f"no state change for {_minutes(task.age)} min: {task.task_id} ({task.state})")
    return reasons


def _policy_reasons(snapshot: Snapshot, config: WatchConfig) -> list[str]:
    reasons: list[str] = []
    for label, records, policy, check in (
        ("REVIEW", snapshot.reviews, snapshot.reviewer_policy, check_goal_reviewer_policy),
        ("WORKER", snapshot.workers, snapshot.executor_policy, check_goal_executor_policy),
    ):
        for record in records:
            why = check(policy, record.harness, record.model, custom_harnesses=config.custom_harnesses)
            if why is None:
                continue
            reason = f"WRONG {label} MODEL {record.task_id}: {why}"
            if reason not in snapshot.reported and reason not in reasons:
                reasons.append(reason)
    return reasons


def _planner_reasons(snapshot: Snapshot, config: WatchConfig) -> list[str]:
    planner = snapshot.planner
    if planner.status == "blocked" and planner.status_age >= config.blocked_s:
        return ["planner waits at a prompt"]
    if planner.status == "working" and planner.screen_age >= config.stuck_s:
        return [f"planner screen unchanged for {_minutes(planner.screen_age)} min while working"]
    if planner.status in ("idle", "done") and planner.status_age >= config.idle_s:
        live = any(not task.merged and task.state in LIVE_STATES for task in snapshot.tasks)
        merged = sum(task.merged for task in snapshot.tasks)
        finished = bool(snapshot.tasks) and merged == len(snapshot.tasks) and merged >= snapshot.planned_sessions
        if not live and not finished:
            return [f"planner idle for {_minutes(planner.status_age)} min and no task runs"]
    if planner.status == "missing":
        return ["planner pane not found"]
    return []


def _limit_reasons(snapshot: Snapshot, config: WatchConfig) -> list[str]:
    reasons: list[str] = []
    agents_cap = _limit(snapshot, config, "agents_cap_usd")
    if agents_cap is not None:
        if snapshot.agents_usd >= agents_cap:
            reasons.append(f"CAP agents ${snapshot.agents_usd:.2f} of ${agents_cap:.2f}")
        elif snapshot.agents_usd >= 0.8 * agents_cap and not snapshot.warned:
            reasons.append(f"80% of the agents' cap: ${snapshot.agents_usd:.2f}")
    driver_cap = _limit(snapshot, config, "driver_cap_usd")
    if driver_cap is not None and snapshot.driver_usd >= driver_cap and not snapshot.driver_warned:
        reasons.append(f"CAP driver ${snapshot.driver_usd:.2f} of ${driver_cap:.2f}")
    hours_cap = _limit(snapshot, config, "wall_clock_hours")
    if hours_cap is not None and snapshot.hours >= hours_cap:
        reasons.append(f"time limit: {snapshot.hours:.1f} h")
    return reasons


def decide(snapshot: Snapshot, config: WatchConfig) -> list[str]:
    """Every reason somebody has to act now; an empty list means keep watching."""
    reasons = [
        *_task_reasons(snapshot, config),
        *_policy_reasons(snapshot, config),
        *_planner_reasons(snapshot, config),
        *_limit_reasons(snapshot, config),
    ]
    if snapshot.goal_status != "active":
        reasons.append(f"goal state: {snapshot.goal_status}")
    return reasons


# --- ledger reader ---


def _epoch(value: Any) -> float | None:
    """Finite epoch seconds from a number or an ISO timestamp (no zone means UTC); else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) else None
    if not isinstance(value, str) or not value.strip():
        return None
    with contextlib.suppress(ValueError):
        number = float(value)
        return number if math.isfinite(number) else None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


def _connect(db_path: Path | str, mode: str) -> sqlite3.Connection:
    """Open an existing ledger; ``mode`` is ro or rw, so a wrong path never creates a file."""
    uri = f"{Path(db_path).expanduser().resolve().as_uri()}?mode={mode}"
    return sqlite3.connect(uri, uri=True, timeout=5.0)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _number(value: Any, name: str) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        number = math.nan
    if not math.isfinite(number) or number < 0:
        raise WatchConfigError(f"{name} must be a number of at least 0, got {value!r}")
    return number


def _stored_limits(text: str | None) -> dict[str, float | None]:
    try:
        raw = {} if text is None else json.loads(text)
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        raise WatchConfigError("the goal's stored limits are unreadable, so its caps cannot be enforced")
    limits = {name: _number(raw.get(name), name) for name in ("agents_cap_usd", "driver_cap_usd", "wall_clock_hours")}
    seconds = _number(raw.get("wall_clock_sec"), "wall_clock_sec")
    if limits["wall_clock_hours"] is None and seconds is not None:
        limits["wall_clock_hours"] = seconds / 3600.0
    return limits


def _pending_questions(
    conn: sqlite3.Connection, goal_id: str,
) -> dict[tuple[str | None, str], float]:
    """Latest expiry of the open questions per (project, task); empty before that table exists."""
    columns = _columns(conn, "loop_questions")
    if not columns:
        return {}
    project = "project" if "project" in columns else "NULL"
    pending: dict[tuple[str | None, str], float] = {}
    for row in conn.execute(
        f"SELECT {project}, task_id, expires_at FROM loop_questions WHERE goal_id = ? AND status = 'pending'",
        (goal_id,),
    ):
        expires = _epoch(row[2])
        if expires is not None:  # a question without a readable expiry never silences the alarm
            key = (row[0], row[1])
            pending[key] = max(expires, pending.get(key, expires))
    return pending


def _spend(
    conn: sqlite3.Connection, linked: set[tuple[str, str]], start: float, config: WatchConfig,
) -> tuple[float, float, float]:
    """(agents, driver, unattributed) USD since ``start``; never attributed by directory."""
    task_ids = {task_id for _project, task_id in linked}
    # The same task ID in a project outside this goal is somebody else's spend.
    foreign = {
        (row[0], row[1]) for row in conn.execute("SELECT project, task_id FROM tasks")
        if row[1] in task_ids and (row[0], row[1]) not in linked
    }
    live = "COALESCE(superseded, 0) = 0 AND " if "superseded" in _columns(conn, "token_turns") else ""
    since = datetime.fromtimestamp(start, timezone.utc)
    day_before = datetime.fromtimestamp(max(0.0, start - 86400), timezone.utc)
    rows = conn.execute(
        "SELECT project, task_id, session_id, model, SUM(input_tokens), SUM(cache_create_tokens), "
        "SUM(cache_read_tokens), SUM(output_tokens) FROM token_turns "
        # The plain date bound uses the ts index; julianday() then compares across zone spellings.
        f"WHERE {live}ts >= ? AND julianday(ts) >= julianday(?) GROUP BY project, task_id, session_id, model",
        (day_before.date().isoformat(), since.isoformat()),
    )
    agents = driver = other = 0.0
    for project, task_id, session_id, model, *counts in rows:
        name = str(model or "")
        if name.startswith("<") or "synthetic" in name.lower():
            continue
        cost = _weighted_cost_usd(name, *(int(count or 0) for count in counts))
        if session_id in config.driver_session_ids:
            driver += cost
        elif session_id in config.agent_session_ids or (task_id in task_ids and (project, task_id) not in foreign):
            agents += cost
        else:
            other += cost
    return round(agents, 6), round(driver, 6), round(other, 6)


def _worker_records(
    conn: sqlite3.Connection, goal_id: str, tasks: list[sqlite3.Row],
) -> list[LaunchRecord]:
    """The author log is exact; a task's own row counts only when it launched and has no log."""
    records: list[LaunchRecord] = []
    logged: set[tuple[str, str]] = set()
    if _columns(conn, "loop_task_authors"):
        for row in conn.execute(
            "SELECT DISTINCT project, task_id, harness, resolved_model FROM loop_task_authors "
            "WHERE goal_id = ? ORDER BY task_id, harness, resolved_model", (goal_id,),
        ):
            logged.add((row[0], row[1]))
            records.append(LaunchRecord(row[1], row[2], row[3] or ""))
    records.extend(
        LaunchRecord(row["task_id"], row["executor"] or "", row["model"] or "")
        for row in tasks
        if row["started_at"] and (row["project"], row["task_id"]) not in logged
    )
    return records


def _read_ledger(conn: sqlite3.Connection, goal_id: str, config: WatchConfig, now: float) -> Snapshot:
    row = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
    if row is None:
        raise WatchConfigError(f"unknown goal: {goal_id}")
    goal = dict(row)
    limits = _stored_limits(goal.get("limits_json"))
    status = str(goal.get("status") or "")
    if _columns(conn, "goal_execution_controls"):
        control = conn.execute(
            "SELECT state FROM goal_execution_controls WHERE goal_id = ?", (goal_id,),
        ).fetchone()
        if control is not None and control[0] == "stopped":
            status = "stopped"

    created = _epoch(config.start if config.start is not None else goal.get("created_at"))
    if created is None:
        raise WatchConfigError(f"cannot read the start time of goal {goal_id}")
    first_run = None
    if config.start is None:
        first_run = _epoch(conn.execute(
            "SELECT MIN(started_at) FROM loop_runs WHERE goal_id = ?", (goal_id,),
        ).fetchone()[0])

    merged_column = "t.merged_at" if "merged_at" in _columns(conn, "tasks") else "NULL"
    rows = conn.execute(
        "SELECT tg.project, tg.task_id, tg.merged_at AS link_merged_at, t.state, t.executor, t.model, "
        f"t.started_at, t.updated_at, {merged_column} AS task_merged_at "
        "FROM task_goals AS tg LEFT JOIN tasks AS t ON t.project = tg.project AND t.task_id = tg.task_id "
        "WHERE tg.goal_id = ? ORDER BY tg.project, tg.task_id", (goal_id,),
    ).fetchall()
    pending = _pending_questions(conn, goal_id)
    superseded = "AND COALESCE(superseded, 0) = 0 " if "superseded" in _columns(conn, "critic_reviews") else ""

    tasks: list[TaskView] = []
    reviews: list[LaunchRecord] = []
    for task in rows:
        key = (task["project"], task["task_id"])
        event = conn.execute(
            "SELECT created_at FROM task_events WHERE project = ? AND task_id = ? "
            "AND (from_state IS NULL OR from_state != to_state) ORDER BY event_id DESC LIMIT 1", key,
        ).fetchone()
        changed = _epoch(event[0] if event is not None else task["updated_at"])
        expiries = [pending[scope] for scope in (key, (None, key[1])) if scope in pending]
        tasks.append(TaskView(
            task_id=key[1], project=key[0], state=task["state"] or "",
            age=0.0 if changed is None else max(0.0, now - changed),
            merged=bool(task["link_merged_at"] or task["task_merged_at"]),
            pending_until=max(expiries, default=None),
        ))
        reviews.extend(
            LaunchRecord(key[1], review[0] or "", review[1] or "")
            for review in conn.execute(
                "SELECT DISTINCT reviewer, model FROM critic_reviews WHERE project = ? AND task_id = ? "
                f"{superseded}ORDER BY reviewer, model", key,
            )
        )

    linked = {(task["project"], task["task_id"]) for task in rows}
    agents, driver, other = _spend(conn, linked, created, config)
    return Snapshot(
        now=now,
        goal_status=status,
        tasks=tuple(tasks),
        planned_sessions=int(goal.get("planned_sessions") or 0),
        reviews=tuple(reviews),
        workers=tuple(_worker_records(conn, goal_id, rows)),
        reviewer_policy=goal.get("allowed_reviewers_json"),
        executor_policy=goal.get("allowed_executors_json"),
        agents_usd=agents,
        driver_usd=driver,
        unattributed_workspace_usd=other,
        hours=max(0.0, now - (first_run if first_run is not None else created)) / 3600.0,
        **limits,
    )


def _observe(memo: WatchMemo, pane: PaneObservation, config: WatchConfig, now: float) -> PlannerView:
    """Turn one pane reading into ages, using what earlier polls saw."""
    if pane.status == "unavailable":
        return PlannerView()  # no reading: keep the memory, raise nothing
    target = f"{config.planner_session or ''}/{config.planner_pane or ''}"
    if memo.planner_pane != target or memo.planner_status != pane.status:
        memo.planner_pane, memo.planner_status, memo.planner_since = target, pane.status, now
        memo.screen_hash, memo.screen_since = "", now
    screen_age = 0.0
    if pane.status == "working" and pane.screen is not None:
        current = fingerprint(pane.screen)
        if current != memo.screen_hash:
            memo.screen_hash, memo.screen_since = current, now
        screen_age = max(0.0, now - memo.screen_since)
    return PlannerView(pane.status, max(0.0, now - memo.planner_since), screen_age)


def collect_goal_snapshot(
    db_path: Path | str, goal_id: str, config: WatchConfig, *, now: float,
    memo: WatchMemo | None = None, pane: PaneObservation = PaneObservation(),
) -> Snapshot:
    """Read one goal on a connection that is closed before this returns.

    ``memo`` is updated with the pane reading. The first snapshot of a memo takes the already
    merged tasks as known.
    """
    memo = WatchMemo() if memo is None else memo
    with contextlib.closing(_connect(db_path, "ro")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")  # one consistent view across the queries; closing rolls it back
        snapshot = _read_ledger(conn, goal_id, config, now)
    if memo.goal_id != goal_id:
        memo.__dict__.update(WatchMemo(goal_id=goal_id).__dict__)
    if not memo.baselined:
        memo.merged = sorted(task.key for task in snapshot.tasks if task.merged)
        memo.baselined = True
    return replace(
        snapshot,
        tasks=tuple(replace(task, merged_before=task.key in memo.merged) for task in snapshot.tasks),
        planner=_observe(memo, pane, config, now),
        warned=memo.warned,
        driver_warned=memo.driver_warned,
        reported=frozenset(memo.reported),
    )


def _remember(memo: WatchMemo, snapshot: Snapshot, reasons: list[str]) -> None:
    memo.merged = sorted(set(memo.merged) | {task.key for task in snapshot.tasks if task.merged})
    memo.warned = memo.warned or any(reason.startswith("80% ") for reason in reasons)
    memo.driver_warned = memo.driver_warned or any(reason.startswith("CAP driver ") for reason in reasons)
    memo.reported = sorted(set(memo.reported) | {reason for reason in reasons if reason.startswith("WRONG ")})


# --- planner pane ---


def observe_planner_pane(config: WatchConfig) -> PaneObservation:
    """Read the configured planner pane; "missing" only when Herdr proves the pane is gone."""
    pane_id = (config.planner_pane or "").strip()
    if not pane_id:
        return PaneObservation()
    session = (config.planner_session or "").strip()
    for agent in herdr.list_herdr_agents():
        if agent.pane_id == pane_id and (not session or agent.session == session):
            screen = None
            if agent.agent_status == "working":
                ok, text = herdr.read_agent_output(pane_id, session=session or agent.session or None)
                screen = text if ok else None
            return PaneObservation(agent.agent_status, screen)
    # An empty or partial list also means "Herdr did not answer"; probe session by session.
    probe = herdr.observe_herdr_sessions()
    if session:
        proven = probe.session_health(session) == "ok"
        present = (session, pane_id) in probe.live_pane_keys
    else:
        proven = bool(probe.sessions_ok) and not probe.sessions_failed and not probe.discovery_failed
        present = any(pane == pane_id for _session, pane in probe.live_pane_keys)
    return PaneObservation("missing" if proven and not present else "unavailable")


# --- watch loop ---


def _validate(goal_id: str, db_path: Path | str, config: WatchConfig) -> None:
    if not isinstance(goal_id, str) or not goal_id.strip():
        raise WatchConfigError("goal_id is required")
    if not Path(db_path).expanduser().is_file():
        raise WatchConfigError(f"no ledger at {db_path}")
    for name in ("agents_cap_usd", "driver_cap_usd", "wall_clock_hours", "max_seconds", "sync_interval_sec"):
        _number(getattr(config, name), name)
    if not _number(config.interval_sec, "interval_sec"):
        raise WatchConfigError("interval_sec must be greater than 0")
    if config.start is not None and _epoch(config.start) is None:
        raise WatchConfigError(f"start is not a timestamp: {config.start!r}")


def _stop_goal(db_path: Path | str, state_path: Path | str | None, goal_id: str, reason: str) -> None:
    state = None if state_path is None else Path(state_path)
    with TaskStateMachine(Path(db_path).expanduser(), state) as machine:
        machine.stop_goal(goal_id, actor=ACTOR, reason=reason)


def run_goal_watch(
    goal_id: str,
    *,
    db_path: Path | str,
    state_path: Path | str | None = None,
    config: WatchConfig | None = None,
    memo: WatchMemo | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.time,
    sync_fn: Callable[..., Any] | None = None,
    pane_fn: Callable[[WatchConfig], PaneObservation] | None = None,
) -> WatchResult:
    """Poll until something needs action, ``max_seconds`` passes, or reading keeps failing."""
    config = config or WatchConfig()
    memo = WatchMemo() if memo is None else memo
    sync = sync_fn or sync_token_logs
    observe = pane_fn or observe_planner_pane
    snapshot: Snapshot | None = None
    polls = failures = 0

    def result(exit_code: int, reasons: list[str] | None = None, **extra: Any) -> WatchResult:
        if snapshot is not None:
            for name in ("agents_usd", "driver_usd", "unattributed_workspace_usd", "hours"):
                extra[name] = getattr(snapshot, name)
        return WatchResult(goal_id, exit_code, tuple(reasons or ()), polls=polls, memo=memo, **extra)

    try:
        _validate(goal_id, db_path, config)
        profile = config.profile if config.profile is not None else get_active_workspace_profile()
        started = now_fn()
        synced_at: float | None = None
        while True:
            polls += 1
            now = now_fn()
            error: Exception | None = None
            reasons: list[str] = []
            breached = False
            if synced_at is None or now - synced_at >= config.sync_interval_sec:
                try:
                    # Closed before the sleep below: a watch never holds the write lock while idle.
                    with contextlib.closing(_connect(db_path, "rw")) as conn:
                        sync(conn, max_age_days=SYNC_MAX_AGE_DAYS, is_subset_sync=True, profile=profile)
                    synced_at = now
                except Exception as caught:  # stale spend still gets judged below
                    error = caught
            try:
                pane = observe(config)
            except Exception:  # an unreadable pane is unavailable, never a reason by itself
                pane = PaneObservation()
            try:
                snapshot = collect_goal_snapshot(db_path, goal_id, config, now=now, memo=memo, pane=pane)
                # Judged first: a fault in any other rule must not cost the goal its safety stop.
                breached = agents_cap_breached(snapshot, config)
                reasons = decide(snapshot, config)
            except WatchConfigError:
                raise
            except Exception as caught:
                error = caught
            failures = 0 if error is None else failures + 1

            stopped = False
            if breached:
                cap = _limit(snapshot, config, "agents_cap_usd")
                why = f"agents spend ${snapshot.agents_usd:.2f} reached the cap ${cap:.2f}"
                try:
                    _stop_goal(db_path, state_path, goal_id, why)
                    stopped = True
                except Exception as caught:
                    reasons.append(f"goal stop FAILED, check the goal by hand: {type(caught).__name__}: {caught}")
                if not reasons:
                    reasons.append(f"CAP {why}")
            if failures >= MAX_READ_ERRORS:
                reasons.append(f"source read failed {failures} times in a row: {type(error).__name__}: {error}")
            if reasons:
                if snapshot is not None:
                    _remember(memo, snapshot, reasons)
                return result(EXIT_ACTION, reasons, goal_stopped=stopped)

            wait = config.interval_sec
            if config.max_seconds is not None:
                remaining = config.max_seconds - (now_fn() - started)
                # Quiet is only reported from a clean poll; a failing one retries up to the limit.
                if remaining <= 0 and not failures:
                    return result(EXIT_QUIET)
                if remaining > 0:
                    wait = min(wait, remaining)
            sleep_fn(wait)
    except WatchConfigError as error:
        return result(EXIT_ERROR, error=str(error))


__all__ = [
    "BLOCKED_S", "HOLD_THRESHOLDS", "IDLE_S", "LIVE_S", "LIVE_STATES", "STUCK_S",
    "LaunchRecord", "PaneObservation", "PlannerView", "Snapshot", "TaskView",
    "WatchConfig", "WatchConfigError", "WatchMemo", "WatchResult",
    "agents_cap_breached", "collect_goal_snapshot", "decide", "fingerprint",
    "observe_planner_pane", "run_goal_watch",
]
