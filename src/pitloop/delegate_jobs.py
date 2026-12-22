"""Durable background delegation jobs and the pull/lease planner inbox (16-C, CP05-CP07).

Store and lease primitives only: nothing here starts a process or sends a message. Every write
runs in one `BEGIN IMMEDIATE` transaction and reads the injected clock after it holds the write
lock, so a fence is always checked at write time. Times are epoch seconds.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Iterator, Mapping, Sequence
import uuid

from .config import load_config, setting_disabled
from .schema import OcxConfig, ensure_delegation_jobs_schema, ensure_planner_delivery_schema
from .workspace_profiles import get_active_workspace_profile

JOB_TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "blocked", "refused"})
PRIORITIES = ("decision", "completion", "routine")
LEGACY_RECORD_KINDS = ("acknowledgement", "useful_action", "unanswered", "missing_evidence")

_OWNER_FIELDS = ("owner_session", "owner_generation", "attempt_id", "contract_fingerprint", "input_revision")
_RECIPIENT_FIELDS = ("recipient_endpoint", "recipient_session", "recipient_pane", "recipient_generation")
_FINAL_DELIVERY_REASONS = {
    "acted": "action_recorded", "ambiguous": "outcome_unverified", "expired": "deadline_expired",
    "failed": "attempts_exhausted", "unresolved": "binding_unresolved",
}
# Named-inbox address (Rev 5): a logical recipient name maps to one fixed pull-only address. The
# endpoint "named" is no server address, so a push can never type a named row into a live pane.
NAMED_INBOX_PROJECT = "inbox"
NAMED_INBOX_ENDPOINT = "named"
NAMED_INBOX_SESSION = "named"
NAMED_INBOX_GENERATION = 1
NAMED_INBOX_TTL_SEC = 7 * 24 * 3600.0
# Lifecycle event kinds that prove the recipient held the message, including the kinds that the
# legacy push queue wrote. `legacy_record:*` kinds are self-reported and are not receipt evidence.
_RECEIPT_EVENT_KINDS = ("receipt_confirmed", "acknowledgement", "acknowledged", "proposed_action", "useful_action")


class DeliveryRefused(ValueError):
    """A fenced inbox write was refused; `reason` is a stable machine-readable code."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def named_inbox_recipient(name: str) -> dict[str, Any]:
    """Return the full named-inbox address for one logical recipient name.

    The name must be a non-empty string without leading or trailing whitespace, the same rule as
    `PlannerInbox._binding`; else `ValueError("ambiguous_recipient_binding")`.
    """
    if not (isinstance(name, str) and name and name == name.strip()):
        raise ValueError("ambiguous_recipient_binding")
    return {"project": NAMED_INBOX_PROJECT, "recipient_endpoint": NAMED_INBOX_ENDPOINT,
            "recipient_session": NAMED_INBOX_SESSION, "recipient_pane": name,
            "recipient_generation": NAMED_INBOX_GENERATION}


def _resolve_profile(profile: str | None) -> str:
    """The given profile, or the active workspace profile ("" when none); reserved forms are refused."""
    if profile is None:
        active = get_active_workspace_profile()
        profile = active.name if active is not None else ""
    # ":" and "-" are reserved by the job handle format.
    if not isinstance(profile, str) or profile == "-" or re.search(r"[:\s]", profile):
        raise ValueError("invalid profile name")
    return profile


def job_handle_profile(job_id: str) -> str | None:
    """Return the profile bound to a job handle ("" means no profile), or None for a bare legacy ID."""
    if not isinstance(job_id, str) or not job_id:
        raise ValueError("invalid_job_handle")
    if not job_id.startswith("job:"):
        return None
    match = re.fullmatch(r"job:([^:\s]+):[0-9a-f]{32}", job_id)
    if match is None:
        raise ValueError("invalid_job_handle")
    return "" if match[1] == "-" else match[1]


def _pid_alive(pid: int) -> bool:
    """True unless the PID certainly does not exist; a permission error means it exists."""
    if type(pid) is not int or pid < 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _text(value: Any, label: str, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise ValueError(f"{label} must be a {'' if empty else 'non-empty '}string")
    return value


def _positive_int(value: Any, label: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _number(value: Any, label: str, *, positive: bool = False) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or (positive and value == 0):
        raise ValueError(f"{label} must be a finite {'positive' if positive else 'non-negative'} number")
    return float(value)


class _Store:
    """Shared connection, schema, profile and clock handling.

    `db` is a database path (one connection per operation, safe across threads) or an open
    connection that the caller owns and that has no open transaction.
    """

    def __init__(self, db: Path | str | sqlite3.Connection, *, profile: str | None = None,
                 config: OcxConfig | None = None, now_fn: Callable[[], float] = time.time):
        self.profile = _resolve_profile(profile)
        self.now_fn = now_fn
        self._config = config
        self._db = db if isinstance(db, sqlite3.Connection) else Path(db).expanduser()
        if isinstance(self._db, Path):
            self._db.parent.mkdir(parents=True, exist_ok=True)
        with self._write() as cursor:
            ensure_delegation_jobs_schema(cursor.connection)
            ensure_planner_delivery_schema(cursor.connection)

    @property
    def config(self) -> OcxConfig:
        """The injected config, or the current file, so that disabling intake applies at once."""
        return self._config if self._config is not None else load_config()

    @contextmanager
    def _transaction(self, mode: str) -> Iterator[sqlite3.Cursor]:
        connection = self._db if isinstance(self._db, sqlite3.Connection) else sqlite3.connect(self._db, timeout=5)
        try:
            cursor = connection.cursor()
            cursor.row_factory = sqlite3.Row
            cursor.execute(f"BEGIN {mode}")
            try:
                yield cursor
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        finally:
            if connection is not self._db:
                connection.close()

    def _read(self):
        """One consistent snapshot; takes no write lock."""
        return self._transaction("DEFERRED")

    def _write(self):
        return self._transaction("IMMEDIATE")


class DelegationJobs(_Store):
    """Durable job intake, claims and fenced results.

    A job holds a slot from its claim until its worker is proven stopped: a result from its
    current claim, a dead PID, or a changed boot identity. A cancel or a passed execution deadline
    ends the job at once but keeps the slot and reservation, because neither proves that the
    worker stopped (CP06).
    """

    def bind_owner(self, *, project: str, task_id: str, owner_session: str, owner_generation: int = 1,
                   attempt_id: int = 1, contract_fingerprint: str = "", input_revision: str = "") -> dict[str, Any]:
        """Register the current authority for a task; an older generation or attempt never replaces it."""
        row = {"profile": self.profile, "project": _text(project, "project"), "task_id": _text(task_id, "task_id"),
               **self._owner(owner_session, owner_generation, attempt_id, contract_fingerprint, input_revision)}
        with self._write() as cursor:
            previous = self._bound_owner(cursor, row)
            if previous is not None:
                if owner_generation < previous["owner_generation"] or attempt_id < previous["attempt_id"]:
                    raise ValueError("superseded_owner_binding")
                if owner_session != previous["owner_session"] and owner_generation == previous["owner_generation"]:
                    raise ValueError("replacement_owner_requires_new_generation")
            cursor.execute(
                f"INSERT OR REPLACE INTO delegation_job_owners ({', '.join(row)}) "
                f"VALUES ({', '.join('?' for _ in row)})", tuple(row.values()),
            )
        return row

    def submit_job(self, *, project: str, request_key: str, payload: dict[str, Any], owner_session: str,
                   owner_generation: int = 1, task_id: str = "", attempt_id: int = 1,
                   contract_fingerprint: str = "", input_revision: str = "", depends_on: Sequence[str] = (),
                   expires_at: float | None = None, budget_cap: float | None = None,
                   reserved_cost: float | None = None) -> dict[str, Any]:
        """Accept one job idempotently by `request_key` and report why it can or cannot start now.

        A repeated request returns the stored job, also while intake is disabled. A job over a
        slot limit stays queued; a job over budget is stored as refused.
        """
        owner = self._owner(owner_session, owner_generation, attempt_id, contract_fingerprint, input_revision)
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        if isinstance(depends_on, (str, bytes)):
            raise ValueError("depends_on must be a list of distinct job IDs")
        dependencies = [_text(dependency, "depends_on") for dependency in depends_on]
        if len(set(dependencies)) != len(dependencies):
            raise ValueError("depends_on must be a list of distinct job IDs")
        request = {
            "project": _text(project, "project"), "task_id": _text(task_id, "task_id", empty=True), **owner,
            "payload": payload, "depends_on": dependencies,
            "expires_at": None if expires_at is None else _number(expires_at, "expires_at"),
            "budget_cap": None if budget_cap is None else _number(budget_cap, "budget_cap"),
            "reserved_cost": None if reserved_cost is None else _number(reserved_cost, "reserved_cost"),
        }
        fingerprint = hashlib.sha256(_json(request).encode()).hexdigest()
        _text(request_key, "request_key")
        config = self.config
        with self._write() as cursor:
            now = self.now_fn()
            self._expire(cursor, now)
            existing = cursor.execute(
                "SELECT * FROM delegation_jobs WHERE profile=? AND project=? AND request_key=?",
                (self.profile, project, request_key),
            ).fetchone()
            if existing is not None:
                if existing["payload_sha256"] != fingerprint:
                    raise ValueError("request_key_payload_mismatch")
                return self._view(cursor, existing, config, now) | {"created": False}
            if not config.background_delegation_enabled:
                raise ValueError("background_delegation_disabled")
            caps = [cap for cap in (config.background_budget_cap, request["budget_cap"]) if cap is not None]
            row = {
                "job_id": f"job:{self.profile or '-'}:{uuid.uuid4().hex}", "profile": self.profile,
                "project": project, "task_id": task_id, **owner, "request_key": request_key,
                "payload_sha256": fingerprint, "payload_json": _json(payload),
                "policy_json": _json({
                    "global_slots": config.background_global_slots, "owner_slots": config.background_owner_slots,
                    "budget_cap": config.background_budget_cap,
                    "recommendation_mode": config.profile_recommendation_mode,
                }),
                "budget_cap": min(caps) if caps else None, "reserved_cost": request["reserved_cost"] or 0.0,
                "expires_at": request["expires_at"], "state": "queued",
                "depends_on_json": _json(dependencies), "created_at": now,
            }
            if self._binding_stale(cursor, row):
                raise ValueError("stale_binding")
            for dependency in dependencies:
                self._check_dependency(cursor, row, dependency)
            refusal = self._budget_refusal(cursor, request, config)
            if refusal is None and row["expires_at"] is not None and row["expires_at"] <= now:
                refusal = "deadline_expired"
            state, reason = ("refused", refusal) if refusal else self._readiness(cursor, row, config)
            if state in JOB_TERMINAL_STATES:
                row.update(state=state, terminal_state=state, error=reason, finished_at=now, reserved_cost=0.0)
            cursor.execute(
                f"INSERT INTO delegation_jobs ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                tuple(row.values()),
            )
            self._event(cursor, row, "submitted", now, {"state": row["state"], "reason": reason})
            return self._view(cursor, self._job(cursor, row["job_id"]), config, now) | {"created": True}

    def claim_job(self, *, job_id: str | None = None, worker_pid: int | None = None,
                  execution_ttl: float = 3600, boot_identity: str | None = None) -> dict[str, Any] | None:
        """Start the oldest ready job (or only `job_id`) and return it with its claim token, or None.

        The slot, owner and dependency checks share one write transaction with the claim, so
        concurrent workers can never exceed a slot limit. Disabled intake starts no new job.
        """
        _number(execution_ttl, "execution_ttl", positive=True)
        if boot_identity is not None:
            _text(boot_identity, "boot_identity")
        config = self.config
        if not config.background_delegation_enabled:
            return None
        with self._write() as cursor:
            now = self.now_fn()
            self._expire(cursor, now)
            if job_id is not None:
                self._job(cursor, job_id)
            for row in cursor.execute(
                "SELECT * FROM delegation_jobs WHERE profile=? AND state='queued' AND (? IS NULL OR job_id=?) "
                "ORDER BY created_at, rowid", (self.profile, job_id, job_id),
            ).fetchall():
                state, reason = self._readiness(cursor, row, config)
                if state in JOB_TERMINAL_STATES:
                    self._finish(cursor, row, state, now, error=reason, cost=0.0)
                if state != "ready":
                    continue
                token = uuid.uuid4().hex
                deadline = now + execution_ttl
                if row["expires_at"] is not None:
                    deadline = min(deadline, row["expires_at"])
                cursor.execute(
                    "UPDATE delegation_jobs SET state='running', slot_held=1, claim_token=?, worker_pid=?, "
                    "boot_identity=?, started_at=?, execution_deadline=? WHERE job_id=?",
                    (token, worker_pid, boot_identity, now, deadline, row["job_id"]),
                )
                self._event(cursor, row, "started", now, {"execution_deadline": deadline})
                claimed = self._job(cursor, row["job_id"])
                return self._view(cursor, claimed, config, now) | {
                    "claim_token": token, "payload": json.loads(claimed["payload_json"])}
        return None

    def get_status(self, job_id: str) -> dict[str, Any]:
        """Return one job without changing it; the claim token is never included."""
        config = self.config
        with self._read() as cursor:
            return self._view(cursor, self._job(cursor, job_id), config, self.now_fn())

    def cancel_job(self, job_id: str, *, reason: str = "cancelled") -> dict[str, Any]:
        """Cancel a queued or running job; a repeated or late cancel returns the final state unchanged."""
        _text(reason, "reason")
        config = self.config
        with self._write() as cursor:
            now = self.now_fn()
            self._expire(cursor, now)
            row = self._job(cursor, job_id)
            if row["state"] == "queued":
                self._finish(cursor, row, "cancelled", now, error=reason, cost=0.0)
            elif row["state"] == "running":
                # The worker may still run: keep its slot and reservation until it is proven stopped.
                self._finish(cursor, row, "cancelled", now, error=reason, release=False)
            return self._view(cursor, self._job(cursor, job_id), config, now)

    def record_result(self, job_id: str, *, owner_session: str, owner_generation: int, attempt_id: int,
                      contract_fingerprint: str, claim_token: str, state: str,
                      result: Any = None, error: str | None = None,
                      spent_cost: float | None = None) -> dict[str, Any]:
        """Publish a worker result; only the current claim of the current owner is ever accepted.

        Returns `accepted` and `reason`. A stale result is kept as isolated evidence and never
        changes a finished job. When `spent_cost` is unknown, the whole reservation is charged.
        """
        if state not in ("succeeded", "failed"):
            raise ValueError("result state must be succeeded or failed")
        _text(claim_token, "claim_token")
        if error is not None:
            _text(error, "error", empty=True)
        cost = None if spent_cost is None else _number(spent_cost, "spent_cost")
        result_json = None if result is None else _json(result)
        presented = {"owner_session": owner_session, "owner_generation": owner_generation,
                     "attempt_id": attempt_id, "contract_fingerprint": contract_fingerprint}
        with self._write() as cursor:
            now = self.now_fn()
            self._expire(cursor, now)
            row = self._job(cursor, job_id)
            if any(row[name] != value for name, value in presented.items()):
                self._event(cursor, row, "result_refused", now, {"reason": "identity_mismatch"})
                return {"job_id": job_id, "accepted": False, "reason": "identity_mismatch", "state": row["state"]}
            current_claim = row["claim_token"] == claim_token
            if not current_claim:
                refusal = "stale_claim"
            elif row["state"] != "running":
                refusal = "job_not_running"
            else:
                refusal = "stale_binding" if self._binding_stale(cursor, row) else None
            stored = cursor.execute(
                "SELECT * FROM delegation_job_results WHERE job_id=? AND claim_token=?", (job_id, claim_token),
            ).fetchone()
            if stored is not None:
                same = (stored["state"], stored["result_json"], stored["error"]) == (state, result_json, error)
                accepted = bool(stored["accepted"]) and same
                return {"job_id": job_id, "accepted": accepted, "state": row["state"],
                        "reason": "duplicate" if same else "result_already_recorded"}
            cursor.execute(
                "INSERT INTO delegation_job_results (job_id, claim_token, state, result_json, error, accepted, "
                "created_at) VALUES (?,?,?,?,?,?,?)",
                (job_id, claim_token, state, result_json, error, int(refusal is None), now),
            )
            if refusal is None:
                self._finish(cursor, row, state, now, error=error, result_json=result_json, cost=cost)
            elif refusal == "stale_binding":
                self._finish(cursor, row, "failed", now, error=refusal, terminal_state="stale", cost=cost)
            elif current_claim and row["slot_held"]:
                self._release(cursor, row, cost)  # The cancelled worker has now stopped.
            self._event(cursor, row, "result_accepted" if refusal is None else "result_isolated", now,
                        {"state": state, "reason": refusal})
            return {"job_id": job_id, "accepted": refusal is None, "reason": refusal,
                    "state": self._job(cursor, job_id)["state"]}

    def reconcile_jobs(self, *, boot_identity: str | None = None,
                       pid_alive: Callable[[int], bool] | None = None) -> dict[str, Any]:
        """Recover jobs whose worker crashed or was orphaned, after a restart or on a sweep.

        A running job past its execution deadline ends as `failed` with terminal state
        `timed_out` and is reported as `recovered`, but it keeps its slot. A slot is released only
        when the worker is proven dead: its boot identity differs from `boot_identity` (the host
        restarted) or its PID no longer exists. A worker with no PID and no boot evidence stays
        `unverified` and keeps its slot until it reports a result. A crashed running job ends as
        `failed` with terminal state `crashed`; it is never re-queued, so a finished action is
        never replayed. A terminal state or an accepted result is never changed. Runs while
        intake is disabled too, so accepted work drains.
        """
        if boot_identity is not None:
            _text(boot_identity, "boot_identity")
        alive = _pid_alive if pid_alive is None else pid_alive
        report: dict[str, list] = {"recovered": [], "released": [], "alive": [], "unverified": []}
        with self._write() as cursor:
            now = self.now_fn()
            for job_id in self._expire(cursor, now):
                report["recovered"].append({"job_id": job_id, "reason": "execution_deadline_expired"})
            for row in cursor.execute(
                "SELECT * FROM delegation_jobs WHERE profile=? AND slot_held=1 ORDER BY started_at, rowid",
                (self.profile,),
            ).fetchall():
                reason = self._death_reason(row, boot_identity, alive)
                if reason is None:
                    report["unverified" if row["worker_pid"] is None else "alive"].append(row["job_id"])
                    continue
                cursor.execute("UPDATE delegation_jobs SET recovery_reason=? WHERE job_id=?", (reason, row["job_id"]))
                if row["state"] == "running":
                    self._finish(cursor, row, "failed", now, error=reason, terminal_state="crashed")
                    report["recovered"].append({"job_id": row["job_id"], "reason": reason})
                else:  # Already terminal (a cancel while running): keep the outcome, free the slot.
                    self._release(cursor, row, None)
                    self._event(cursor, row, "slot_released", now, {"reason": reason})
                    report["released"].append({"job_id": row["job_id"], "reason": reason})
        counts = {name: len(items) for name, items in report.items()}
        return {"reconciled_at": now, "counts": counts, **report}

    @staticmethod
    def _death_reason(row, boot_identity, alive) -> str | None:
        """Return why the worker is certainly dead, or None when it may still run."""
        if boot_identity is not None and row["boot_identity"] is not None and row["boot_identity"] != boot_identity:
            return "boot_identity_changed"
        if row["worker_pid"] is not None and not alive(row["worker_pid"]):
            return "worker_dead"
        return None

    @staticmethod
    def _owner(owner_session, owner_generation, attempt_id, contract_fingerprint, input_revision):
        return {
            "owner_session": _text(owner_session, "owner_session"),
            "owner_generation": _positive_int(owner_generation, "owner_generation"),
            "attempt_id": _positive_int(attempt_id, "attempt_id"),
            "contract_fingerprint": _text(contract_fingerprint, "contract_fingerprint", empty=True),
            "input_revision": _text(input_revision, "input_revision", empty=True),
        }

    def _job(self, cursor, job_id):
        row = cursor.execute(
            "SELECT * FROM delegation_jobs WHERE job_id=? AND profile=?", (job_id, self.profile),
        ).fetchone()
        if row is None:
            raise ValueError("unknown_job")
        return row

    @staticmethod
    def _bound_owner(cursor, row):
        return cursor.execute(
            "SELECT * FROM delegation_job_owners WHERE profile=? AND project=? AND task_id=?",
            (row["profile"], row["project"], row["task_id"]),
        ).fetchone()

    def _binding_stale(self, cursor, row) -> bool:
        owner = self._bound_owner(cursor, row)
        return owner is not None and any(owner[name] != row[name] for name in _OWNER_FIELDS)

    @staticmethod
    def _check_dependency(cursor, row, dependency):
        # Dependencies exist before their dependents and never change, so a cycle is impossible.
        parent = cursor.execute("SELECT * FROM delegation_jobs WHERE job_id=?", (dependency,)).fetchone()
        if parent is None:
            raise ValueError("unknown_dependency")
        if any(parent[name] != row[name] for name in ("profile", "project", "task_id", *_OWNER_FIELDS)):
            raise ValueError("dependency_binding_mismatch")

    def _budget_refusal(self, cursor, request, config) -> str | None:
        """The config cap covers the whole profile; the request cap covers only this job."""
        config_cap, job_cap, cost = config.background_budget_cap, request["budget_cap"], request["reserved_cost"]
        if config_cap is None and job_cap is None:
            return None
        if cost is None:
            return "unbounded_cost"
        if job_cap is not None and cost > job_cap:
            return "budget_exhausted"
        if config_cap is not None:
            used = cursor.execute(
                "SELECT COALESCE(SUM(spent_cost + reserved_cost), 0) FROM delegation_jobs WHERE profile=?",
                (self.profile,),
            ).fetchone()[0]
            if used + cost > config_cap:
                return "budget_exhausted"
        return None

    def _readiness(self, cursor, row, config) -> tuple[str, str | None]:
        """Return ("ready", None), ("waiting", reason), or a terminal state with its reason."""
        if self._binding_stale(cursor, row):
            return "failed", "stale_binding"
        states = [cursor.execute("SELECT state FROM delegation_jobs WHERE job_id=?", (dependency,)).fetchone()[0]
                  for dependency in json.loads(row["depends_on_json"])]
        if any(state in JOB_TERMINAL_STATES and state != "succeeded" for state in states):
            return "blocked", "dependency_not_succeeded"
        if any(state != "succeeded" for state in states):
            return "waiting", "waiting_dependencies"
        global_used, owner_used = cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(profile=? AND owner_session=?), 0) FROM delegation_jobs WHERE slot_held=1",
            (row["profile"], row["owner_session"]),
        ).fetchone()
        if global_used >= config.background_global_slots:
            return "waiting", "global_capacity"
        if owner_used >= config.background_owner_slots:
            return "waiting", "owner_capacity"
        return "ready", None

    def _expire(self, cursor, now) -> list[str]:
        """Settle deadlines; return the IDs of running jobs that timed out now.

        A queued job past its deadline ends without a slot. A running job past its execution
        deadline ends as `timed_out` but keeps its slot and reservation: a deadline does not prove
        that the worker stopped (CP06). Only `reconcile_jobs` or a late result releases the slot.
        """
        timed_out = []
        for row in cursor.execute(
            "SELECT * FROM delegation_jobs WHERE (state='queued' AND expires_at<=?) "
            "OR (state='running' AND execution_deadline<=?)", (now, now),
        ).fetchall():
            if row["state"] == "queued":
                self._finish(cursor, row, "failed", now, error="deadline_expired", terminal_state="timed_out", cost=0.0)
            else:
                self._finish(cursor, row, "failed", now, error="execution_deadline_expired",
                             terminal_state="timed_out", release=False)
                timed_out.append(row["job_id"])
        return timed_out

    def _finish(self, cursor, row, state, now, *, error=None, result_json=None, terminal_state=None,
                cost=None, release=True):
        cursor.execute(
            "UPDATE delegation_jobs SET state=?, terminal_state=?, error=?, result_json=?, finished_at=? WHERE job_id=?",
            (state, terminal_state or state, error, result_json, now, row["job_id"]),
        )
        if release:
            self._release(cursor, row, cost)
        self._event(cursor, row, "finished", now, {"state": state, "error": error})

    @staticmethod
    def _release(cursor, row, cost):
        """Free the slot and settle the reservation; an unknown cost charges all of it."""
        cursor.execute(
            "UPDATE delegation_jobs SET slot_held=0, reserved_cost=0, spent_cost=? WHERE job_id=?",
            (row["reserved_cost"] if cost is None else cost, row["job_id"]),
        )

    @staticmethod
    def _event(cursor, row, kind, now, payload):
        cursor.execute(
            "INSERT INTO delegation_job_events (job_id, profile, project, kind, created_at, payload_json) "
            "VALUES (?,?,?,?,?,?)", (row["job_id"], row["profile"], row["project"], kind, now, _json(payload)),
        )

    def _view(self, cursor, row, config, now) -> dict[str, Any]:
        view = {name: row[name] for name in (
            "job_id", "profile", "project", "task_id", *_OWNER_FIELDS, "request_key", "state", "terminal_state",
            "error", "budget_cap", "reserved_cost", "spent_cost", "created_at", "started_at", "finished_at",
            "expires_at", "execution_deadline", "worker_pid",
        )}
        view["slot_held"] = bool(row["slot_held"])
        view["depends_on"] = json.loads(row["depends_on_json"])
        view["result"] = None if row["result_json"] is None else json.loads(row["result_json"])
        if row["state"] == "queued":
            if row["expires_at"] is not None and row["expires_at"] <= now:
                view["reason"] = "deadline_expired"
            elif not config.background_delegation_enabled:
                view["reason"] = "background_delegation_disabled"
            else:
                view["reason"] = self._readiness(cursor, row, config)[1]
        elif row["state"] == "running" and row["execution_deadline"] is not None and row["execution_deadline"] <= now:
            view["reason"] = "execution_deadline_expired"
        else:
            view["reason"] = row["error"]
        return view


class PlannerInbox(_Store):
    """Pull inbox: a recipient claims a short lease, confirms receipt, acknowledges, then acts.

    Each step is separate evidence and none awards credit; only `record_evaluator_grade` can.
    An item whose lease ends before a confirmed receipt becomes claimable again, until its
    deadline or `max_attempts`. A lease that ends after a confirmed receipt is never re-claimed:
    the item becomes `ambiguous` (CP07). An action is stored once per `logical_request_key`.
    """

    def __init__(self, db: Path | str | sqlite3.Connection, *, profile: str | None = None,
                 config: OcxConfig | None = None, now_fn: Callable[[], float] = time.time,
                 aging_sec: float = 300):
        self.aging_sec = _number(aging_sec, "aging_sec", positive=True)
        super().__init__(db, profile=profile, config=config, now_fn=now_fn)

    def enqueue(self, *, project: str, event_id: str, request_id: str, recipient_endpoint: str,
                recipient_session: str, recipient_pane: str, recipient_generation: int, message: str,
                logical_request_key: str | None = None, task_id: str = "", attempt_id: int = 1,
                contract_fingerprint: str = "", role: str = "planner", priority: str = "routine",
                ttl_sec: float = 3600, max_attempts: int = 3,
                allow_drain_internal: bool = False, allow_named_inbox: bool = False,
                env: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Store one request for one exact recipient; a repeated identical request is a no-op.

        Raises `DeliveryRefused("planner_notify_disabled")` before any database access when either
        PITLOOP_DISABLE_PLANNER_NOTIFY or OCX_DISABLE_PLANNER_NOTIFY is on (`env`, default
        `os.environ`). Nothing is queued, so a caller can never report a queued item.

        `logical_request_key` (default: `request_id`) stays the same across re-sends of one request.
        `allow_drain_internal` is only for internal code that completes an already accepted job
        while intake is disabled; never expose it to an external caller.
        `allow_named_inbox` is only for `pitloop inbox send`: it lifts the disabled-intake refusal
        for a named-inbox address (see `named_inbox_recipient`) and for no other address.
        """
        if setting_disabled("DISABLE_PLANNER_NOTIFY", env):
            raise DeliveryRefused("planner_notify_disabled")
        binding = self._binding(recipient_endpoint, recipient_session, recipient_pane, recipient_generation)
        if priority not in PRIORITIES:
            raise ValueError("invalid delivery priority")
        content = {
            "request_id": _text(request_id, "request_id"),
            "logical_request_key": _text(
                request_id if logical_request_key is None else logical_request_key, "logical_request_key"),
            "task_id": _text(task_id, "task_id", empty=True),
            "attempt_id": _positive_int(attempt_id, "attempt_id"),
            "contract_fingerprint": _text(contract_fingerprint, "contract_fingerprint", empty=True),
            "role": _text(role, "role"), "message": _text(message, "message"), "priority": priority,
        }
        key = {"profile": self.profile, "project": _text(project, "project"),
               "event_id": _text(event_id, "event_id"), **binding}
        _number(ttl_sec, "ttl_sec", positive=True)
        _positive_int(max_attempts, "max_attempts")
        enabled = self.config.background_delegation_enabled
        with self._write() as cursor:
            now = self.now_fn()
            row = cursor.execute(
                f"SELECT * FROM planner_delivery_queue WHERE {' AND '.join(f'{name}=?' for name in key)}",
                tuple(key.values()),
            ).fetchone()
            if row is not None:
                if any(row[name] != value for name, value in content.items()):
                    raise ValueError("delivery_event_payload_mismatch")
                return self._public(row) | {"created": False}
            named = (allow_named_inbox is True and key["project"] == NAMED_INBOX_PROJECT
                     and binding["recipient_endpoint"] == NAMED_INBOX_ENDPOINT
                     and binding["recipient_session"] == NAMED_INBOX_SESSION
                     and binding["recipient_generation"] == NAMED_INBOX_GENERATION)
            if not enabled and allow_drain_internal is not True and not named:
                raise ValueError("background_delegation_disabled")
            values = key | content | {"created_at": now, "expires_at": now + ttl_sec, "max_attempts": max_attempts}
            cursor.execute(
                f"INSERT INTO planner_delivery_queue ({', '.join(values)}) VALUES ({', '.join('?' for _ in values)})",
                tuple(values.values()),
            )
            row = self._delivery(cursor, cursor.lastrowid)
            self._event(cursor, row, "queued", now)
            return self._public(row) | {"created": True}

    def claim(self, *, project: str, recipient_endpoint: str, recipient_session: str, recipient_pane: str,
              recipient_generation: int, lease_ttl: float = 300) -> dict[str, Any] | None:
        """Lease the next item for exactly this recipient, or return None. Awards no credit.

        Order: priority raised by one level per `aging_sec` waited, then age, then deadline. This
        is the only call that returns a claim token. It also works while intake is disabled.
        Every candidate first passes the same recovery as `reconcile` (`_recover`), so a lapsed
        claim after a confirmed receipt is settled as `ambiguous` or `acted` and never replayed.
        """
        binding = self._binding(recipient_endpoint, recipient_session, recipient_pane, recipient_generation)
        _number(lease_ttl, "lease_ttl", positive=True)
        with self._write() as cursor:
            now = self.now_fn()
            eligible = []
            for row in self._rows(
                cursor, "q.profile=? AND q.project=? AND q.recipient_endpoint=? AND q.recipient_session=? "
                "AND q.recipient_pane=? AND q.recipient_generation=?",
                (self.profile, _text(project, "project"), *binding.values()),
            ):
                recovered = self._recover(cursor, row, now)
                status = row["status"] if recovered is None else recovered[0]
                if status == "pending" and not row["binding_unresolved"]:
                    age = max(0, int((now - row["created_at"]) // self.aging_sec))
                    cursor.execute("UPDATE planner_delivery_queue SET age_counter=? WHERE delivery_id=?",
                                   (age, row["delivery_id"]))
                    rank = max(0, PRIORITIES.index(row["priority"]) - age)
                    eligible.append((rank, -age, row["expires_at"], row["delivery_id"]))
            if not eligible:
                return None
            delivery_id = min(eligible)[-1]
            token = uuid.uuid4().hex
            cursor.execute(
                "UPDATE planner_delivery_queue SET status='claimed', claim_token=?, claimed_at=?, "
                "lease_expires_at=MIN(?, expires_at), attempts=attempts+1 WHERE delivery_id=?",
                (token, now, now + lease_ttl, delivery_id),
            )
            row = self._delivery(cursor, delivery_id)
            cursor.execute(
                "INSERT INTO planner_delivery_claim_attempts (delivery_id, claim_token, recipient_endpoint, "
                "recipient_session, recipient_pane, recipient_generation, claimed_at, lease_expires_at, outcome) "
                "VALUES (?,?,?,?,?,?,?,?,'claimed')",
                (delivery_id, token, *binding.values(), now, row["lease_expires_at"]),
            )
            return self._public(row) | {"claim_token": token}

    def confirm_receipt(self, delivery_id: int, **fence: Any) -> dict[str, Any]:
        """Record that the claimant holds the message. Takes the lease fence (see `_leased`)."""
        with self._write() as cursor:
            now = self.now_fn()
            row = self._leased(cursor, delivery_id, now, **fence)
            if row["status"] == "claimed":
                cursor.execute(
                    "UPDATE planner_delivery_queue SET status='receipt_confirmed', "
                    "delivered_at=COALESCE(delivered_at, ?) WHERE delivery_id=?", (now, delivery_id))
                cursor.execute(
                    "UPDATE planner_delivery_claim_attempts SET receipt_confirmed_at=?, outcome='receipt_confirmed' "
                    "WHERE delivery_id=? AND claim_token=?", (now, delivery_id, row["claim_token"]))
                self._event(cursor, row, "receipt_confirmed", now)
            return self._public(self._delivery(cursor, delivery_id))

    def ack(self, delivery_id: int, **fence: Any) -> dict[str, Any]:
        """Record an acknowledgement after a confirmed receipt. Awards no credit."""
        with self._write() as cursor:
            now = self.now_fn()
            row = self._leased(cursor, delivery_id, now, receipt=True, **fence)
            self._action_row(cursor, row)
            cursor.execute(
                "UPDATE planner_delivery_actions SET ack_at=COALESCE(ack_at, ?) "
                "WHERE profile=? AND project=? AND logical_request_key=?", (now, *self._logical(row)))
            if row["status"] == "receipt_confirmed":
                self._advance(cursor, row, "acked")
            self._event(cursor, row, "acknowledgement", now)
            return self._action_view(self._action(cursor, *self._logical(row))) | {"delivery_id": delivery_id}

    def submit_action(self, delivery_id: int, *, action_payload: dict[str, Any], **fence: Any) -> dict[str, Any]:
        """Record the proposed action for a logical request. The first one wins; none earns credit.

        A repeat, also from a later claim or a re-sent event, returns the stored action with
        `duplicate=True` and never changes it or its grade.
        """
        if not isinstance(action_payload, dict) or not action_payload:
            raise ValueError("action_payload must be a non-empty object")
        payload_json = _json(action_payload)
        with self._write() as cursor:
            now = self.now_fn()
            row = self._leased(cursor, delivery_id, now, receipt=True, **fence)
            self._action_row(cursor, row)
            recorded = cursor.execute(
                "UPDATE planner_delivery_actions SET delivery_id=?, action_at=?, action_payload_json=?, claim_token=?, "
                "credit_awarded=0, credit_source='ungraded' WHERE profile=? AND project=? AND logical_request_key=? "
                "AND action_at IS NULL",
                (delivery_id, now, payload_json, row["claim_token"], *self._logical(row)),
            ).rowcount
            if row["status"] != "acted":
                self._advance(cursor, row, "acted")
                self._event(cursor, row, "proposed_action", now, {"duplicate": not recorded})
            action = self._action(cursor, *self._logical(row))
            return self._action_view(action) | {
                "duplicate": not recorded, "payload_matches": action["action_payload_json"] == payload_json}

    def record_evaluator_grade(self, *, project: str, logical_request_key: str, evaluator: str, correct: bool,
                               verdict: dict[str, Any] | None = None) -> dict[str, Any]:
        """Grade a stored action. Evaluator-only: never expose this to a recipient.

        The evidence is read from the database, not from the caller. Credit needs a correct verdict
        that arrives before the request deadline. A grade is final; an identical repeat is a no-op.
        """
        _text(evaluator, "evaluator")
        if type(correct) is not bool:
            raise ValueError("correct must be a boolean")
        if verdict is not None and not isinstance(verdict, dict):
            raise ValueError("verdict must be an object")
        with self._write() as cursor:
            now = self.now_fn()
            action = self._action(cursor, self.profile, project, logical_request_key)
            if action is None or action["action_at"] is None:
                raise DeliveryRefused("no_recorded_action")
            row = self._delivery(cursor, action["delivery_id"])
            if evaluator in (row["recipient_endpoint"], row["recipient_session"], row["recipient_pane"]):
                raise DeliveryRefused("self_grade_refused")
            evidence = cursor.execute(
                "SELECT 1 FROM planner_delivery_claim_attempts WHERE delivery_id=? AND claim_token=? "
                "AND receipt_confirmed_at<=? AND lease_expires_at>?",
                (row["delivery_id"], action["claim_token"], action["action_at"], action["action_at"]),
            ).fetchone()
            if evidence is None:
                raise DeliveryRefused("missing_evidence")
            graded = {"evaluator": evaluator, "correct": correct, "verdict": verdict}
            if action["evaluator_verdict_json"] is not None:
                stored = json.loads(action["evaluator_verdict_json"])
                if _json({name: stored[name] for name in graded}) != _json(graded):
                    raise DeliveryRefused("already_graded")
                return self._action_view(action)
            in_time = now < row["expires_at"]
            cursor.execute(
                "UPDATE planner_delivery_actions SET credit_awarded=?, credit_source='external_evaluator', "
                "evaluator_verdict_json=? WHERE action_id=?",
                (int(correct and in_time), _json(graded | {"graded_at": now, "before_deadline": in_time}),
                 action["action_id"]),
            )
            return self._action_view(self._action(cursor, *self._logical(row)))

    def record(self, delivery_id: int, kind: str, *, evidence: dict[str, Any] | None = None) -> dict[str, Any]:
        """Keep a legacy self-reported observation. It never awards credit or moves the delivery."""
        if kind not in LEGACY_RECORD_KINDS:
            raise ValueError("invalid lifecycle event")
        with self._write() as cursor:
            now = self.now_fn()
            row = self._delivery(cursor, delivery_id)
            self._event(cursor, row, f"legacy_record:{kind}", now, {"evidence": evidence})
            self._action_row(cursor, row, credit_source="legacy_record")
        return {"delivery_id": delivery_id, "kind": kind, "credit_awarded": 0, "credit_source": "legacy_record"}

    def status(self, *, project: str | None = None, delivery_id: int | None = None) -> dict[str, Any]:
        """Return items with age and reason, without changing them or exposing any claim token."""
        with self._read() as cursor:
            now = self.now_fn()
            items = []
            for row in self._rows(
                cursor, "q.profile=? AND (? IS NULL OR q.project=?) AND (? IS NULL OR q.delivery_id=?)",
                (self.profile, project, project, delivery_id, delivery_id),
            ):
                action = self._action(cursor, *self._logical(row))
                status, reason = self._derive(row, now, action is not None and action["action_at"] is not None,
                                              self._receipted(cursor, row))
                final = status in _FINAL_DELIVERY_REASONS
                items.append(self._public(row) | {
                    "status": status, "reason": reason, "outstanding": not final,
                    "needs_reconciliation": bool(row["binding_unresolved"]) or status in ("ambiguous", "unresolved"),
                    "age_sec": max(0.0, now - row["created_at"]),
                    "claim_attempts": [dict(attempt) for attempt in cursor.execute(
                        "SELECT attempt_seq, claimed_at, lease_expires_at, receipt_confirmed_at, outcome, "
                        "reconciled_at, reason FROM planner_delivery_claim_attempts WHERE delivery_id=? "
                        "ORDER BY attempt_seq", (row["delivery_id"],)).fetchall()],
                    "action": None if action is None else self._action_view(action),
                })
        return {
            "items": items,
            "outstanding": sum(item["outstanding"] for item in items),
            "oldest_outstanding_age_sec": max(
                (item["age_sec"] for item in items if item["outstanding"]), default=None),
        }

    def reconcile(self, *, project: str | None = None) -> dict[str, Any]:
        """Settle every lapsed lease and passed deadline after a crash or restart. Awards no credit.

        Runs with intake disabled too, so accepted work always drains. A live lease is never
        touched. Each row passes `_recover`, the boundary that `claim` also uses (see `_derive`).
        A row with an unresolved binding is reported and never changed. A row that is already
        settled and holds no claim is not reported again. Every attempt keeps its history.
        """
        if project is not None:
            _text(project, "project")
        counts = dict.fromkeys(("released", "acted", "ambiguous", "expired", "failed", "closed"), 0)
        changes: list[dict[str, Any]] = []
        unresolved: list[int] = []
        with self._write() as cursor:
            now = self.now_fn()
            for row in self._rows(cursor, "q.profile=? AND (? IS NULL OR q.project=?)",
                                  (self.profile, project, project)):
                if row["binding_unresolved"]:
                    unresolved.append(row["delivery_id"])
                    continue
                outcome = self._recover(cursor, row, now)
                if outcome is None:
                    continue
                status, reason, bucket = outcome
                counts[bucket] += 1
                changes.append({"delivery_id": row["delivery_id"], "from": row["status"], "to": status,
                                "reason": reason})
        return {"reconciled_at": now, "counts": counts, "changes": changes, "unresolved": unresolved}

    def _recover(self, cursor, row, now) -> tuple[str, str, str] | None:
        """The one recovery boundary for `claim` and `reconcile`.

        Persists what `_derive` finds for one row and returns (status, reason, count bucket), or
        None when nothing changes: a live lease, an unresolved binding, a waiting pending item,
        or an item that is already settled and holds no claim.
        """
        if row["binding_unresolved"] or self._lease_live(row, now):
            return None
        current = row["status"]
        if current in _FINAL_DELIVERY_REASONS:
            if row["claim_token"] is None:
                return None
            # A final row still holds its lapsed lease: close the attempt, keep the outcome.
            self._close_claim(cursor, row, current, None, "lease_closed_after_outcome", now)
            return current, _FINAL_DELIVERY_REASONS[current], "closed"
        action = self._action(cursor, *self._logical(row))
        status, reason = self._derive(row, now, action is not None and action["action_at"] is not None,
                                      self._receipted(cursor, row))
        if status == current and row["claim_token"] is None:
            return None
        if current != "pending":
            age = max(row["age_counter"], int((now - row["created_at"]) // self.aging_sec))
            cursor.execute("UPDATE planner_delivery_queue SET age_counter=? WHERE delivery_id=?",
                           (age, row["delivery_id"]))
            if status == "pending":
                reason = "died_before_receipt"
        # A lease that lapsed before receipt stays `lease_expired` in its attempt row, also when
        # it used up the last attempt; any other settlement names the delivery outcome.
        outcome = "lease_expired" if status in ("pending", "failed") else status
        self._close_claim(cursor, row, status, outcome, reason, now)
        return status, reason, "released" if status == "pending" else status

    def _close_claim(self, cursor, row, status, outcome, reason, now):
        """Clear the lease, stamp the claim attempt once, and log a final outcome once.

        A released lease logs no lifecycle event: its attempt row is the per-release record.
        """
        cursor.execute(
            "UPDATE planner_delivery_queue SET status=?, claim_token=NULL, lease_expires_at=NULL WHERE delivery_id=?",
            (status, row["delivery_id"]))
        if row["claim_token"] is not None:
            cursor.execute(
                "UPDATE planner_delivery_claim_attempts SET reconciled_at=?, reason=?, "
                "outcome=COALESCE(?, outcome) WHERE delivery_id=? AND claim_token=? AND reconciled_at IS NULL",
                (now, reason, outcome, row["delivery_id"], row["claim_token"]))
        if status not in ("pending", row["status"]):
            self._event(cursor, row, status, now, {"reason": reason, "source": "reconcile"})

    @staticmethod
    def _binding(endpoint, session, pane, generation) -> dict[str, Any]:
        """Require a complete exact address; never infer a missing part."""
        if (not all(isinstance(part, str) and part and part == part.strip() for part in (endpoint, session, pane))
                or type(generation) is not int or generation < 1):
            raise ValueError("ambiguous_recipient_binding")
        return dict(zip(_RECIPIENT_FIELDS, (endpoint, session, pane, generation)))

    def _leased(self, cursor, delivery_id, now, *, project, claim_token, recipient_endpoint, recipient_session,
                recipient_pane, recipient_generation, request_id, task_id="", attempt_id=1,
                contract_fingerprint="", receipt=False):
        """Return the row only for its exact recipient, identity and live lease; else refuse."""
        row = self._delivery(cursor, delivery_id)
        if row["binding_unresolved"]:
            raise DeliveryRefused("binding_unresolved")
        if (row["project"], *(row[name] for name in _RECIPIENT_FIELDS)) != (
                project, recipient_endpoint, recipient_session, recipient_pane, recipient_generation):
            raise DeliveryRefused("binding_mismatch")
        if (row["request_id"], row["task_id"], row["attempt_id"], row["contract_fingerprint"]) != (
                request_id, task_id, attempt_id, contract_fingerprint):
            raise DeliveryRefused("identity_mismatch")
        if row["claim_token"] is None or row["claim_token"] != claim_token:
            raise DeliveryRefused("stale_claim")
        if row["lease_expires_at"] is None or row["lease_expires_at"] <= now:
            raise DeliveryRefused("lease_expired")
        if receipt and row["status"] not in ("receipt_confirmed", "acked", "acted"):
            raise DeliveryRefused("receipt_not_confirmed")
        return row

    @staticmethod
    def _lease_live(row, now) -> bool:
        return row["lease_expires_at"] is not None and row["lease_expires_at"] > now

    @staticmethod
    def _receipted(cursor, row) -> bool:
        """Return True when any durable record shows a confirmed receipt for this delivery.

        The current status alone is not enough: a row inherited from an older version can be
        `claimed` or `pending` again after an earlier attempt confirmed receipt. Sources: any claim
        attempt with `receipt_confirmed_at`, the queue `delivered_at`, and a kept receipt event.
        """
        if row["delivered_at"] is not None:
            return True
        return cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM planner_delivery_claim_attempts WHERE delivery_id=? "
            "AND receipt_confirmed_at IS NOT NULL) OR EXISTS (SELECT 1 FROM planner_delivery_events "
            f"WHERE delivery_id=? AND kind IN ({', '.join('?' for _ in _RECEIPT_EVENT_KINDS)}))",
            (row["delivery_id"], row["delivery_id"], *_RECEIPT_EVENT_KINDS),
        ).fetchone()[0] == 1

    @classmethod
    def _derive(cls, row, now, acted: bool, receipted: bool = False) -> tuple[str, str]:
        """Return the true (status, reason) of a row at `now`, from the stored facts.

        `acted` means an action is stored for the row's `logical_request_key`. `receipted` means
        some durable record (see `_receipted`) shows an earlier confirmed receipt, whatever the
        current status is. A lease never outlives the deadline. Rules, in order (CP07, amended by
        the rule "receipt evidence wins": a confirmed receipt settles a lapsed claim as
        `ambiguous`, before and after the deadline alike):
        - a final status stays; a live lease belongs to its claimant;
        - a lapsed claim with a stored action: `acted`, and the action is never repeated;
        - a lapsed claim after a confirmed receipt (in this or any earlier attempt), or a pending
          item with an earlier confirmed receipt: `ambiguous` (`died_after_receipt`), before
          and after the deadline alike, never re-claimed, because the recipient may have acted
          without a record and a replay could repeat the effect; the evidence stays;
        - a passed deadline without a confirmed receipt: `expired`;
        - a lapsed claim before receipt: `pending` again (`lease_expired`) while attempts
          remain, else `failed`;
        - a pending item settles only at its deadline or when its attempts are used up.
        """
        status = row["status"]
        if status in _FINAL_DELIVERY_REASONS:
            return status, _FINAL_DELIVERY_REASONS[status]
        if row["binding_unresolved"]:
            return status, "binding_unresolved"
        if status != "pending" and cls._lease_live(row, now):
            return status, "leased"
        expired = row["expires_at"] <= now
        exhausted = row["attempts"] >= row["max_attempts"]
        receipted = receipted or status in ("receipt_confirmed", "acked")
        if status == "pending" and not (expired or exhausted or receipted):
            return "pending", "lease_expired" if row["attempts"] else "awaiting_claim"
        if acted:
            return "acted", "logical_action_recorded"
        if receipted:
            return "ambiguous", "died_after_receipt"
        if expired:
            return "expired", _FINAL_DELIVERY_REASONS["expired"]
        if exhausted:
            return "failed", _FINAL_DELIVERY_REASONS["failed"]
        return "pending", "lease_expired"

    @staticmethod
    def _advance(cursor, row, status):
        cursor.execute("UPDATE planner_delivery_queue SET status=? WHERE delivery_id=?", (status, row["delivery_id"]))
        cursor.execute("UPDATE planner_delivery_claim_attempts SET outcome=? WHERE delivery_id=? AND claim_token=?",
                       (status, row["delivery_id"], row["claim_token"]))

    @staticmethod
    def _rows(cursor, where, parameters):
        return cursor.execute(
            f"SELECT q.* FROM planner_delivery_queue q WHERE {where} ORDER BY q.delivery_id", parameters,
        ).fetchall()

    def _delivery(self, cursor, delivery_id):
        row = cursor.execute("SELECT * FROM planner_delivery_queue WHERE delivery_id=? AND profile=?",
                             (delivery_id, self.profile)).fetchone()
        if row is None:
            raise DeliveryRefused("unknown_delivery")
        return row

    @staticmethod
    def _logical(row) -> tuple[str, str, str]:
        return row["profile"], row["project"], row["logical_request_key"]

    @staticmethod
    def _action(cursor, profile, project, logical_request_key):
        return cursor.execute(
            "SELECT * FROM planner_delivery_actions WHERE profile=? AND project=? AND logical_request_key=?",
            (profile, project, logical_request_key),
        ).fetchone()

    @staticmethod
    def _action_row(cursor, row, *, credit_source="none"):
        cursor.execute(
            "INSERT OR IGNORE INTO planner_delivery_actions "
            "(delivery_id, profile, project, logical_request_key, credit_source) VALUES (?,?,?,?,?)",
            (row["delivery_id"], row["profile"], row["project"], row["logical_request_key"], credit_source))

    @staticmethod
    def _action_view(action) -> dict[str, Any]:
        return {name: action[name] for name in (
            "delivery_id", "logical_request_key", "ack_at", "action_at", "credit_awarded", "credit_source")}

    @staticmethod
    def _public(row) -> dict[str, Any]:
        return {name: row[name] for name in row.keys() if name != "claim_token"}

    @staticmethod
    def _event(cursor, row, kind, now, evidence=None):
        cursor.execute(
            "INSERT OR IGNORE INTO planner_delivery_events (delivery_id, profile, project, event_id, request_id, "
            "recipient_pane, recipient_generation, kind, created_at, evidence_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (row["delivery_id"], row["profile"], row["project"], row["event_id"], row["request_id"],
             row["recipient_pane"], row["recipient_generation"], kind, now,
             None if evidence is None else _json(evidence)),
        )


def _read_only_exists(connection: sqlite3.Connection, sql: str, parameters: tuple) -> bool:
    """Run one EXISTS-style query; a table that does not exist yet means no record."""
    try:
        return connection.execute(sql, parameters).fetchone() is not None
    except sqlite3.OperationalError as error:
        if "no such table" in str(error):
            return False
        raise


def count_pending_named_read_only(db: Path | str, *, recipient_name: str, profile: str | None = None,
                                  now_fn: Callable[[], float] = time.time) -> int:
    """Count named mail that `claim` would hand to `recipient_name` now, without any write.

    Never constructs `PlannerInbox` (no transaction, no DDL). A missing database counts 0 and is
    not created; an existing one is opened with `mode=ro`. A missing queue table counts 0. Each
    row is judged by `PlannerInbox._derive`, so the count matches what `status` calls pending.
    """
    binding = named_inbox_recipient(recipient_name)
    profile = _resolve_profile(profile)
    db_path = Path(db).expanduser()
    if not db_path.exists():
        return 0
    connection = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        connection.row_factory = sqlite3.Row
        try:
            # A final status never derives to pending, so those rows are skipped in SQL.
            rows = connection.execute(
                "SELECT * FROM planner_delivery_queue WHERE profile=? AND project=? AND recipient_endpoint=? "
                "AND recipient_session=? AND recipient_pane=? AND recipient_generation=? AND binding_unresolved=0 "
                f"AND status NOT IN ({', '.join('?' for _ in _FINAL_DELIVERY_REASONS)}) ORDER BY delivery_id",
                (profile, binding["project"], binding["recipient_endpoint"], binding["recipient_session"],
                 binding["recipient_pane"], binding["recipient_generation"], *_FINAL_DELIVERY_REASONS),
            ).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error):
                return 0
            raise
        now = now_fn()
        pending = 0
        for row in rows:
            acted = _read_only_exists(
                connection, "SELECT 1 FROM planner_delivery_actions WHERE profile=? AND project=? "
                "AND logical_request_key=? AND action_at IS NOT NULL", PlannerInbox._logical(row))
            receipted = row["delivered_at"] is not None or _read_only_exists(
                connection, "SELECT 1 FROM planner_delivery_claim_attempts WHERE delivery_id=? "
                "AND receipt_confirmed_at IS NOT NULL", (row["delivery_id"],)) or _read_only_exists(
                connection, "SELECT 1 FROM planner_delivery_events WHERE delivery_id=? "
                f"AND kind IN ({', '.join('?' for _ in _RECEIPT_EVENT_KINDS)})",
                (row["delivery_id"], *_RECEIPT_EVENT_KINDS))
            if PlannerInbox._derive(row, now, acted, receipted)[0] == "pending":
                pending += 1
        return pending
    finally:
        connection.close()


def wait_named_inbox(db: Path | str, *, recipient_name: str, timeout: float = 600.0, poll_interval: float = 1.0,
                     profile: str | None = None, now_fn: Callable[[], float] = time.time,
                     monotonic_fn: Callable[[], float] = time.monotonic,
                     sleep_fn: Callable[[float], None] = time.sleep) -> int:
    """Poll read-only until named mail is pending for `recipient_name`; return the count, or 0 on timeout.

    Claims nothing and writes nothing (see `count_pending_named_read_only`).
    """
    named_inbox_recipient(recipient_name)
    timeout = _number(timeout, "timeout", positive=True)
    poll_interval = _number(poll_interval, "poll_interval", positive=True)
    profile = _resolve_profile(profile)
    deadline = monotonic_fn() + timeout
    while True:
        count = count_pending_named_read_only(db, recipient_name=recipient_name, profile=profile, now_fn=now_fn)
        if count > 0:
            return count
        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            return 0
        sleep_fn(min(poll_interval, remaining))
