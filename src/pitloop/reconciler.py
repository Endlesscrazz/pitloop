"""Build and atomically publish the state.json v1 snapshot."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
from dataclasses import replace
from typing import Any, Callable

from .herdr import agent_sort_key, extract_worktree_identity
from .schema import GoalSummary, HerdrAgent, STATE_VERSION, StateSnapshot, TaskSnapshot, TaskState

_LOCK_STATE = threading.local()


def state_lock_path(state_path: Path) -> Path:
    """Lock file for a state.json, kept out of the state directory so published directories stay clean.

    The name is derived from the absolute state path, so every process locking the same state.json
    agrees on one file; the per-user directory keeps other accounts from blocking each other.
    """
    digest = hashlib.sha256(os.path.abspath(state_path).encode("utf-8")).hexdigest()[:24]
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(tempfile.gettempdir()) / f"pitloop-state-locks-{uid}" / f"{digest}.lock"


@contextmanager
def state_snapshot_lock(
    state_path: Path, *, blocking: bool = True, timeout_sec: float = 0.0,
) -> Iterator[bool]:
    """The one advisory lock (flock on <state_path>.lock) shared by every state.json writer.

    blocking=True waits for the lock and raises when it cannot be taken, so a writer never falls
    back to an unlocked write. blocking=False makes bounded non-blocking attempts (timeout_sec) and
    yields False when the lock stays busy or unavailable, so a fail-open caller can skip its write.
    The lock is re-entrant per thread: nested use on the same path (a snapshot writer that calls
    write_state_atomic) does not deadlock against itself. The lock file lives at state_lock_path().
    """
    import fcntl

    state_path = Path(state_path)
    key = os.path.abspath(state_path)
    held_paths: set[str] = _LOCK_STATE.__dict__.setdefault("held", set())
    if key in held_paths:
        yield True
        return
    handle = None
    acquired = False
    try:
        try:
            lock_path = state_lock_path(state_path)
            lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            handle = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            if blocking:
                fcntl.flock(handle, fcntl.LOCK_EX)
                acquired = True
            else:
                deadline = time.monotonic() + max(timeout_sec, 0.0)
                while True:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.005)
        except OSError:
            if blocking:
                raise
            acquired = False
        if acquired:
            held_paths.add(key)
        yield acquired
    finally:
        if acquired:
            held_paths.discard(key)
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            except OSError:
                pass
        if handle is not None:
            os.close(handle)


STATE_PRIORITY = {"needs_you": 0, "failed": 1, "ready_to_merge": 2, "running": 3}


def _pane_key(agent: HerdrAgent) -> tuple[str, str]:
    """(session, pane_id): pane IDs repeat across Herdr sessions. "" is a legacy sessionless agent."""
    return (agent.session or "", agent.pane_id)


def _normalized_path(value: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.expanduser(value)))


def _timestamp(value: Any) -> float:
    if not isinstance(value, str) or not value:
        return float("-inf")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return float("-inf")


def _clean_attest(record: dict[str, Any]) -> bool:
    if record.get("last_attest_exit_code") != 0:
        return False
    last_review = record.get("last_review_ts")
    return not last_review or _timestamp(record.get("last_attest_ts")) >= _timestamp(
        last_review
    )


def _task_state(
    record: dict[str, Any], live_agent: HerdrAgent | None, worktree_exists: bool
) -> TaskState | None:
    status = live_agent.agent_status if live_agent else None
    dispatch_event = record.get("latest_dispatch_event")
    exit_code = record.get("latest_dispatch_exit_code")
    clean_attest = _clean_attest(record)
    if dispatch_event == "exit" and exit_code not in (None, 0) and status != "working":
        return "failed"
    if status == "blocked" or (
        record.get("review_rounds", 0) >= 3 and not clean_attest
    ):
        return "needs_you"
    if status == "working" or (
        dispatch_event == "start" and status not in ("done", "idle")
    ):
        return "running"
    if (worktree_exists or status in ("done", "idle")) and (
        clean_attest
        or record.get("tier") == 1
        or (dispatch_event == "exit" and exit_code == 0)
        or status == "done"
    ):
        return "ready_to_merge"
    # An unclassified live pane still represents active work. An untouched,
    # unoccupied worktree has no evidence of work and is omitted.
    return "running" if live_agent is not None else None


def _summary(
    state: TaskState, record: dict[str, Any], live_agent: HerdrAgent | None
) -> str:
    rounds = record.get("review_rounds", 0)
    round_label = f"{rounds} round" + ("" if rounds == 1 else "s")
    if state == "failed":
        summary = f"dispatch failed · exit {record.get('latest_dispatch_exit_code')}"
    elif state == "needs_you":
        if live_agent and live_agent.agent_status == "blocked":
            summary = f"blocked in herdr · {live_agent.pane_id}"
        else:
            summary = f"review needs attention · {round_label}"
    elif state == "ready_to_merge":
        if _clean_attest(record):
            summary = f"tests/R4 clean · {round_label}"
        elif record.get("tier") == 1:
            summary = "tier 1 · ready to merge"
        else:
            summary = "work complete · ready to merge"
    else:
        executor = record.get("executor") or (live_agent.agent if live_agent else "unknown")
        review_label = f"{rounds} review" + ("" if rounds == 1 else "s")
        summary = f"running ({executor}) · {review_label}"
    return summary if len(summary) < 60 else summary[:58] + "…"


def _managed_runtime_is_durable(record: dict[str, Any]) -> bool:
    """A managed record whose snapshot is authoritative over live Herdr evidence (CP03).

    True when it carries a durable session-qualified binding (any status) or an outage
    (`runtime_health` unknown); an unbound managed task keeps the live-agent reconciliation.
    """
    if "runtime_durable" in record:  # managed_sync_records: from the public snapshot fields only
        return bool(record["runtime_durable"])
    return bool(
        record.get("herdr_session") or record.get("herdr_binding_status")
        or record.get("binding_version") is not None or record.get("runtime_health") is not None
    )


# Lifecycle states a live `blocked` agent may turn into `needs_you` (legacy `failed_before_blocked`
# precedence: failed, ready_to_merge, held, verifying, reviewing and archived are never overridden).
BLOCKED_OVERRIDABLE_LIFECYCLE = frozenset({"queued", "running"})


def _blocked_may_override(snapshot: TaskSnapshot, record: dict[str, Any]) -> bool:
    lifecycle = record.get("lifecycle_state")
    if lifecycle is not None:
        return str(lifecycle) in BLOCKED_OVERRIDABLE_LIFECYCLE
    return snapshot.state == "running"


def _binding_match_rule(record: dict[str, Any]) -> tuple[str, tuple[str, str] | None]:
    """How a record's durable binding constrains live-agent matching (CP03).

    ("legacy", None): no binding -- worktree/identity matching. ("inactive", None): a closed,
    superseded or otherwise non-owning binding -- matches and reserves no agent at all.
    ("qualified", (session, pane)): exactly that agent. ("pane", ("", pane)): an active
    sessionless (legacy) binding -- exactly an agent with that pane ID, never a worktree match.
    """
    session = str(record.get("herdr_session") or "")
    pane = str(record.get("herdr_binding_pane") or "")
    status = record.get("herdr_binding_status")
    if status is None:
        return ("qualified", (session, pane)) if session and pane else ("legacy", None)
    if (str(status) != "active" or str(record.get("runtime_health") or "") == "closed"
            or record.get("binding_owned") is False):
        return ("inactive", None)
    if not pane:
        return ("legacy", None)
    return ("qualified", (session, pane)) if session else ("pane", ("", pane))


def _overlay_live_agent(snapshot: TaskSnapshot, record: dict[str, Any], live_agent: HerdrAgent) -> TaskSnapshot:
    """An unbound managed task's snapshot with its matched live agent's evidence (legacy rules).

    The pane, agent, agent status and session come from the agent; a `blocked` agent asks for
    attention (`needs_you`, as the legacy reconciliation did) only for a queued or running
    task: a failed, ready_to_merge, held, verifying or reviewing task keeps its state and summary.
    """
    state = snapshot.state
    if live_agent.agent_status == "blocked" and _blocked_may_override(snapshot, record):
        state = "needs_you"
    return replace(
        snapshot, state=state, herdr_pane_id=live_agent.pane_id, herdr_agent=live_agent.agent,
        herdr_state=live_agent.agent_status, herdr_session=live_agent.session or None,
        summary=_summary(state, record, live_agent) if state != snapshot.state else snapshot.summary,
    )


def reconcile_state(
    task_records: list[dict[str, Any]],
    herdr_agents: list[HerdrAgent],
    *,
    now_iso: str | None = None,
    now_epoch: float | None = None,
    path_exists: Callable[[str], bool] = os.path.exists,
    goals: list[GoalSummary] | None = None,
    planner_waits: list[dict[str, Any]] | None = None,
    managed_records: list[dict[str, Any]] | None = None,
) -> StateSnapshot:
    """Merge ledger evidence and live panes without retaining archived tasks.

    `managed_records` (CP03) are the managed SQLite tasks, independent of any telemetry
    ledger: one record per managed task (archived included), carrying its durable binding
    (`herdr_session`, `herdr_binding_pane`, `herdr_binding_status`) and `managed_snapshot`,
    the exact TaskSnapshot `publish_state` emits for it (None when it emits none). A managed
    task replaces any ledger record of the same identity. A managed task with a durable binding
    or an outage is emitted verbatim, so `sync` and `publish_state` agree on its lifecycle
    state and binding fields during a Herdr outage; an unbound managed task keeps the legacy
    live-agent reconciliation (its matched agent's pane, session, agent and a `blocked` ->
    `needs_you` request surface). Managed records still take part in pane matching, so their
    agents are never re-attributed.

    Binding rules: only an `active` session-qualified binding reserves its exact
    (session, pane), and a record with an active qualified binding matches nothing else (never
    another session's agent by worktree or identity). An active sessionless (legacy) binding
    matches only an agent with exactly its pane ID. An inactive binding (`closed`/`superseded`,
    sessionless or not, or runtime health `closed`) matches no agent at all -- not its former
    (session, pane), not by worktree, not by identity -- and reserves nothing. Managed records
    carry the raw binding for matching (`herdr_binding_status` etc.) and `runtime_durable` (the
    public snapshot fields) separately, so stripped public fields never erase ownership.
    """
    if now_epoch is None:
        parsed_now = _timestamp(now_iso)
        now_epoch = parsed_now if math.isfinite(parsed_now) else datetime.now(timezone.utc).timestamp()
    if now_iso is None:
        now_iso = datetime.fromtimestamp(now_epoch, timezone.utc).isoformat(
            timespec="seconds"
        ).replace("+00:00", "Z")

    # (priority, session, pane_id): identical output whatever order Herdr listed the agents in.
    agents = sorted(herdr_agents, key=agent_sort_key)
    managed = list(managed_records or [])
    managed_ids = {(record["project"], record["task_id"]) for record in managed}
    records = [record for record in task_records
               if (record.get("project"), record.get("task_id")) not in managed_ids] + managed
    identities = {(record["project"], record["task_id"]) for record in records}
    assigned_panes: set[tuple[str, str]] = set()
    matches: dict[int, HerdrAgent] = {}
    # A record bound session-qualified (CP03) owns exactly its (session, pane): reserve those
    # first, so an identical pane ID in another session can never satisfy or steal it.
    by_key = {_pane_key(agent): agent for agent in agents if agent.session}
    qualified: set[int] = set()
    inactive: set[int] = set()
    pane_only: list[tuple[int, str]] = []
    for record_index, record in enumerate(records):
        rule, bound = _binding_match_rule(record)
        if rule == "legacy":
            continue
        if rule == "inactive" or bound is None:
            inactive.add(record_index)  # closed/superseded: matches and reserves no agent at all
            continue
        qualified.add(record_index)
        if rule == "pane":
            pane_only.append((record_index, bound[1]))
            continue
        agent = by_key.get(bound)
        if agent is not None and bound not in assigned_panes:
            matches[record_index] = agent
            assigned_panes.add(bound)
    # An active sessionless (legacy) binding owns exactly its pane ID: never a worktree fallback.
    for record_index, pane in pane_only:
        candidates = [agent for agent in agents
                      if agent.pane_id == pane and _pane_key(agent) not in assigned_panes]
        exact = [agent for agent in candidates if not agent.session]
        # The legacy sessionless agent, else the one agent with that pane ID (never a guess).
        chosen = exact[0] if exact else (candidates[0] if len(candidates) == 1 else None)
        if chosen is not None:
            matches[record_index] = chosen
            assigned_panes.add(_pane_key(chosen))
    # Reserve every exact path match before matching identities. This prevents
    # a less-specific record from claiming a pane assigned to another task.
    for exact_only in (True, False):
        for record_index, record in enumerate(records):
            if record_index in matches or record_index in qualified or record_index in inactive:
                continue
            for agent in agents:
                if _pane_key(agent) in assigned_panes:
                    continue
                exact_match = bool(record.get("worktree")) and (
                    _normalized_path(agent.cwd) == _normalized_path(record["worktree"])
                )
                identity_match = extract_worktree_identity(agent.cwd) == (
                    record["project"], record["task_id"]
                )
                candidate_matches = exact_match if exact_only else identity_match
                if candidate_matches:
                    matches[record_index] = agent
                    assigned_panes.add(_pane_key(agent))
                    break

    for agent in agents:
        identity = extract_worktree_identity(agent.cwd)
        if _pane_key(agent) in assigned_panes or identity is None or identity in identities:
            continue
        project, task_id = identity
        records.append({
            "project": project,
            "task_id": task_id,
            "executor": agent.agent,
            "model": "",
            "worktree": agent.cwd,
            "review_rounds": 0,
            "last_event_at": now_iso,
        })
        matches[len(records) - 1] = agent
        identities.add(identity)
        assigned_panes.add(_pane_key(agent))

    tasks = []
    for record_index, record in enumerate(records):
        if "managed_snapshot" in record:
            managed_snapshot = record["managed_snapshot"]
            live_agent = matches.get(record_index)
            if managed_snapshot is not None and live_agent is not None and not _managed_runtime_is_durable(record):
                managed_snapshot = _overlay_live_agent(managed_snapshot, record, live_agent)
            if managed_snapshot is not None:
                tasks.append(managed_snapshot)
            continue
        live_agent = matches.get(record_index)
        worktree = record.get("worktree") or None
        worktree_exists = bool(worktree) and path_exists(worktree)
        if live_agent is None and not worktree_exists:
            continue
        state = _task_state(record, live_agent, worktree_exists)
        if state is None:
            continue
        dispatch_epoch = record.get("latest_dispatch_epoch")
        elapsed_sec = None
        if (
            state == "running"
            and record.get("latest_dispatch_event") == "start"
            and isinstance(dispatch_epoch, (int, float))
            and math.isfinite(dispatch_epoch)
        ):
            elapsed_sec = max(0, int(now_epoch - dispatch_epoch))
        tasks.append(TaskSnapshot(
            task_id=record["task_id"],
            project=record["project"],
            state=state,
            executor=record.get("executor") or (live_agent.agent if live_agent else ""),
            model=record.get("model") or "",
            worktree=worktree,
            herdr_pane_id=live_agent.pane_id if live_agent else None,
            herdr_agent=live_agent.agent if live_agent else None,
            herdr_state=live_agent.agent_status if live_agent else None,
            review_rounds=record.get("review_rounds", 0),
            last_review_lane=record.get("last_review_lane"),
            last_event_at=record.get("last_event_at") or now_iso,
            elapsed_sec=elapsed_sec,
            summary=_summary(state, record, live_agent),
            # Binding fields come only from the durable binding (never from a live agent), so
            # `sync` and `publish_state` emit the same keys and unbound tasks stay byte-identical.
            herdr_session=record.get("herdr_session") or None,
            binding_version=record.get("binding_version"),
            runtime_health=record.get("runtime_health"),
        ))
    tasks.sort(key=lambda task: (
        STATE_PRIORITY[task.state], -_timestamp(task.last_event_at), task.project, task.task_id
    ))
    counts = {state: 0 for state in ("needs_you", "ready_to_merge", "running", "failed")}
    for task in tasks:
        counts[task.state] += 1
    return StateSnapshot(
        version=STATE_VERSION,
        updated_at=now_iso,
        counts=counts,
        tasks=tasks,
        goals=list(goals) if goals else None,
        planner_waits=[dict(wait) for wait in planner_waits] if planner_waits else None,
    )


def reconcile_background_state(
    db: Any, *, profile: str | None = None, config: Any = None, now_fn: Callable[[], float] = time.time,
    boot_identity: str | None = None, pid_alive: Callable[[int], bool] | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    """Run 16-C crash recovery for background jobs and the planner inbox; return the counts.

    Separate from `reconcile_state`, so the state.json snapshot and its contracts stay as they are.
    It never deletes a row: a live lease, a running job with a live worker, and every outstanding
    delivery stay in place. It also runs while background intake is disabled, so in-flight work
    drains. `db`, `profile`, `config` and `now_fn` are passed to both stores.
    """
    from .delegate_jobs import DelegationJobs, PlannerInbox

    options = {"profile": profile, "config": config, "now_fn": now_fn}
    jobs = DelegationJobs(db, **options).reconcile_jobs(boot_identity=boot_identity, pid_alive=pid_alive)
    inbox_store = PlannerInbox(db, **options)
    inbox = inbox_store.reconcile(project=project)
    status = inbox_store.status(project=project)
    return {
        "jobs": jobs["counts"],
        "inbox": inbox["counts"] | {
            "unresolved": len(inbox["unresolved"]), "outstanding": status["outstanding"],
            "needs_reconciliation": sum(item["needs_reconciliation"] for item in status["items"]),
        },
        "job_details": {name: jobs[name] for name in ("recovered", "released", "alive", "unverified")},
        "inbox_changes": inbox["changes"],
    }


def write_state_atomic(snapshot: StateSnapshot, state_path: Path) -> None:
    """Replace state.json only after a complete sibling file reaches disk."""
    state_path = Path(state_path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    # Every state.json writer takes the same blocking lock; a lock failure raises instead of racing.
    with state_snapshot_lock(state_path, blocking=True):
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=state_path.parent,
                prefix=f".{state_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(snapshot.to_dict(), temporary, ensure_ascii=False, indent=2)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, state_path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


def read_state(state_path: Path) -> dict[str, Any] | None:
    """Return the JSON object, or None for an absent or unreadable snapshot."""
    try:
        with Path(state_path).open(encoding="utf-8") as state_file:
            state = json.load(state_file)
        return state if isinstance(state, dict) else None
    except (OSError, ValueError):
        return None
