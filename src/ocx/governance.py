"""Pitloop v1.6 control-plane governance (Package 16-A, Rev 4 rescope).

CP02 — scoped review-round authority. A human decision row in
`review_round_authorizations` may extend the review-round cap for one task attempt by a
fixed number of rounds until it expires or is revoked. A time-only extension never extends
the round cap. Under scoped enforcement the approved base cap is
`min(tier default, configured tier cap)` (a configured `0` stays `0`: "no AI review"),
computed before any caller `--max-rounds`; asking for a round or a cap above it needs a valid
grant, checked before any critic starts. An explicit cap request is never raised: the governed
limit is `min(authorized limit, requested cap)`. Whenever the task database is available the
persisted grant row is authoritative (a revoked or expired row wins over any in-memory
snapshot), and the owner re-checks it inside the launch claim's write transaction before the
primary and before any fallback reviewer launch.

Review admission — one shared DB lock row per (project, task) in `mcp_review_locks` serializes
CLI `review` and MCP `pitloop_gate`, so two invocations can never spend the same round. The
owner token records the holder's host and pid: an expired lease is reclaimed only from a holder
that is no longer a live process on this host. A row of this very process is protected while its
request is still running here and reclaimable as soon as that request finished (even when its
release failed), so a long-lived MCP server never blocks itself.

Launch claims — every governed launch (nested pool worker, primary reviewer, fallback
reviewer) is a single-use row in `launch_claims`. A claim is issued `pending`, claimed
atomically inside `BEGIN IMMEDIATE` only when the live task, target, policy and stop/version
fence still match, spent at most once (a `consumed` event, for an owner-issued fallback claim
handed to the public fallback path), confirmed only once a process actually started, and gets
its outcome recorded separately. Every transition and every refusal appends to `launch_claim_events`;
nothing is deleted or replayed. The claim's clock is sampled only after `BEGIN IMMEDIATE` is
held, so a claim that expires while its claimant waits for the write lock is refused.

Deferred with CP01: per-role quota probing (third-party `codexbar` wrapper) is NOT part of 16-A;
CP01 is deferred to a future release. Codex R1 findings
4-8 and Note 9 (attestation normalization) were REMOVED / DEFERRED with CP01 (no third-party
`codexbar` wrapper), NOT fixed. Existing `control_decisions` / `governance_attestations`
tables in older databases are left untouched; this module no longer creates or writes them.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import os
import socket
import sqlite3
import threading
import time
from typing import Any, Union
import uuid

from .schema import REVIEW_ADMISSION_LOCK_DDL, ensure_governance_schema

# A clock value: a timestamp, None (the live UTC clock), or a callable returning either.
Clock = Union[datetime, str, None, Callable[[], Union[datetime, str, None]]]

SCOPE_REVIEW_ROUND_EXTENSION = "review_round_extension"
SCOPE_TIME_EXTENSION = "time_extension"
VALID_SCOPE_KINDS = frozenset({SCOPE_REVIEW_ROUND_EXTENSION, SCOPE_TIME_EXTENSION})
MAX_EXTRA_REVIEW_ROUNDS = 3

# Launch claims.
LAUNCH_POLICY_VERSION = "cp02.launch.v1"
LAUNCH_ROLES = frozenset({"worker", "reviewer"})
CLAIM_STATUSES = frozenset({"pending", "claimed", "confirmed", "failed", "expired", "refused"})
CLAIM_EVENT_KINDS = frozenset({"issued", "claimed", "consumed", "confirmed", "refused", "outcome"})
DEFAULT_LAUNCH_CLAIM_TTL_SEC = 900.0
# A task in one of these states never gets a launch. "failed" is refused only when the task
# failed after the claim was issued (a deliberate retry of a failed task is issued as failed).
NON_LAUNCHABLE_TASK_STATES = frozenset({"archived", "cancelled", "merged", "superseded", "held"})


class GovernanceError(ValueError):
    """A governance gate refused; `code` is the stable machine-readable reason."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


# --------------------------------------------------------------------------- helpers


def parse_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime (naive means UTC)."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _resolve_now(now_utc: Clock) -> datetime:
    if callable(now_utc):
        now_utc = now_utc()
    if now_utc is None:
        return datetime.now(timezone.utc)
    parsed = parse_utc(now_utc)
    if parsed is None:
        raise GovernanceError("invalid_clock", "now_utc is not a valid ISO timestamp")
    return parsed


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _row_dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    names = [column[0] for column in cursor.description or ()]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _strict_int(name: str, value: Any, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise GovernanceError("invalid_argument", f"{name} must be an integer >= {minimum}")
    return value


# --------------------------------------------------------------------------- CP02


@dataclass(frozen=True)
class ReviewRoundAuthorization:
    auth_id: str
    decision_id: str | None
    project: str
    task_id: str
    attempt_id: int
    scope_kind: str
    extra_rounds: int
    base_cap: int
    actor: str
    reason: str
    expires_at: str
    created_at: str
    revoked_at: str | None = None

    def authorized_limit(self, base_cap: int) -> int:
        """Highest round allowed: never above what the human saw when granting it."""
        return min(int(base_cap), int(self.base_cap)) + int(self.extra_rounds)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ScopedRoundDecision:
    """The governed round limit for one review, decided before any critic starts."""

    approved_base_cap: int
    requested_max_rounds: int | None
    round_limit: int
    authorization: ReviewRoundAuthorization | None = None

    @property
    def auth_id(self) -> str | None:
        return self.authorization.auth_id if self.authorization is not None else None


def approved_base_round_cap(default_cap: int, configured_cap: int | None) -> int:
    """`min(tier default, configured tier cap)`; a missing configured cap means the default.

    A configured `0` is a valid cap ("no AI review") and stays `0`: it is never replaced by the
    tier default, so any review round under it needs a recorded grant.
    """
    default = int(default_cap)
    if configured_cap is None or isinstance(configured_cap, bool):
        return default
    configured = int(configured_cap)
    if configured < 0:
        raise GovernanceError("invalid_argument", "a configured review-round cap must not be negative")
    return min(default, configured)


def _authorization_from_row(row: Mapping[str, Any]) -> ReviewRoundAuthorization:
    return ReviewRoundAuthorization(
        auth_id=row["auth_id"], decision_id=row["decision_id"], project=row["project"],
        task_id=row["task_id"], attempt_id=int(row["attempt_id"]), scope_kind=row["scope_kind"],
        extra_rounds=int(row["extra_rounds"]), base_cap=int(row["base_cap"]), actor=row["actor"],
        reason=row["reason"], expires_at=row["expires_at"], created_at=row["created_at"],
        revoked_at=row["revoked_at"],
    )


def record_review_round_authorization(
    conn: sqlite3.Connection,
    *,
    project: str,
    task_id: str,
    attempt_id: int,
    scope_kind: str,
    extra_rounds: int,
    base_cap: int,
    actor: str,
    reason: str,
    expires_at: str,
    decision_id: str | None = None,
    auth_id: str | None = None,
    now_utc: datetime | str | None = None,
) -> ReviewRoundAuthorization:
    """Persist one explicit human authorization row and commit it."""
    now = _resolve_now(now_utc)
    kind = _text(scope_kind)
    if kind not in VALID_SCOPE_KINDS:
        raise GovernanceError("invalid_scope_kind", f"scope_kind must be one of {sorted(VALID_SCOPE_KINDS)}")
    for name, value in (("project", project), ("task_id", task_id), ("actor", actor), ("reason", reason)):
        if not _text(value):
            raise GovernanceError("invalid_authorization", f"{name} is required")
    for name, value in (("attempt_id", attempt_id), ("base_cap", base_cap), ("extra_rounds", extra_rounds)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise GovernanceError("invalid_authorization", f"{name} must be an integer")
    if attempt_id < 1 or base_cap < 0:
        raise GovernanceError("invalid_authorization", "attempt_id must be >= 1 and base_cap >= 0")
    if kind == SCOPE_REVIEW_ROUND_EXTENSION and not 1 <= extra_rounds <= MAX_EXTRA_REVIEW_ROUNDS:
        raise GovernanceError(
            "invalid_authorization", f"extra_rounds must be between 1 and {MAX_EXTRA_REVIEW_ROUNDS}",
        )
    if kind == SCOPE_TIME_EXTENSION and extra_rounds < 0:
        raise GovernanceError("invalid_authorization", "extra_rounds must not be negative")
    expires = parse_utc(expires_at)
    if expires is None:
        raise GovernanceError("invalid_authorization", "expires_at must be an ISO timestamp")
    if expires <= now:
        raise GovernanceError("authorization_expired", "expires_at must be in the future")
    authorization = ReviewRoundAuthorization(
        auth_id=_text(auth_id) or f"rra-{uuid.uuid4().hex[:16]}",
        decision_id=_text(decision_id) or None, project=_text(project), task_id=_text(task_id),
        attempt_id=attempt_id, scope_kind=kind, extra_rounds=extra_rounds, base_cap=base_cap,
        actor=_text(actor), reason=_text(reason), expires_at=_iso(expires), created_at=_iso(now),
    )
    ensure_governance_schema(conn)
    row = authorization.to_dict()
    try:
        conn.execute(
            f"INSERT INTO review_round_authorizations ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )
        conn.commit()
    except sqlite3.IntegrityError as error:
        conn.rollback()
        raise GovernanceError("authorization_exists", authorization.auth_id) from error
    return authorization


def revoke_review_round_authorization(
    conn: sqlite3.Connection, auth_id: str, *, now_utc: datetime | str | None = None,
) -> bool:
    """Revoke an authorization; returns False when it was unknown or already revoked."""
    now = _resolve_now(now_utc)
    ensure_governance_schema(conn)
    cursor = conn.execute(
        "UPDATE review_round_authorizations SET revoked_at = ? WHERE auth_id = ? AND revoked_at IS NULL",
        (_iso(now), _text(auth_id)),
    )
    conn.commit()
    return cursor.rowcount == 1


def load_review_round_authorization(conn: sqlite3.Connection, auth_id: str | None) -> ReviewRoundAuthorization:
    """Read one authorization row; unknown ids fail closed."""
    key = _text(auth_id)
    if not key:
        raise GovernanceError("missing_round_authorization", "no review authorization id was given")
    ensure_governance_schema(conn)
    rows = _row_dicts(conn.execute("SELECT * FROM review_round_authorizations WHERE auth_id = ?", (key,)))
    if not rows:
        raise GovernanceError("missing_round_authorization", f"unknown review authorization {key!r}")
    return _authorization_from_row(rows[0])


def check_review_round_authorization(
    authorization: ReviewRoundAuthorization,
    *,
    project: str,
    task_id: str,
    attempt_id: int,
    requested_round: int,
    base_cap: int,
    now_utc: datetime | str | None = None,
) -> ReviewRoundAuthorization:
    """Check a loaded authorization in memory (no database access); raise GovernanceError on refusal."""
    now = _resolve_now(now_utc)
    key = authorization.auth_id
    if authorization.scope_kind != SCOPE_REVIEW_ROUND_EXTENSION:
        if authorization.scope_kind == SCOPE_TIME_EXTENSION:
            raise GovernanceError(
                "time_extension_cannot_extend_review_cap",
                f"{key} extends time only; a review-round extension needs scope_kind={SCOPE_REVIEW_ROUND_EXTENSION}",
            )
        raise GovernanceError("authorization_scope_mismatch", f"{key} has scope_kind={authorization.scope_kind!r}")
    if authorization.revoked_at:
        raise GovernanceError("authorization_revoked", f"{key} was revoked at {authorization.revoked_at}")
    expires = parse_utc(authorization.expires_at)
    if expires is None or expires <= now:
        raise GovernanceError("authorization_expired", f"{key} expired at {authorization.expires_at}")
    for name, expected in (("project", project), ("task_id", task_id)):
        if getattr(authorization, name) != _text(expected):
            raise GovernanceError("authorization_scope_mismatch", f"{key} is not scoped to this {name}")
    if isinstance(attempt_id, bool) or int(attempt_id) != authorization.attempt_id:
        raise GovernanceError("authorization_scope_mismatch", f"{key} is not scoped to this attempt_id")
    limit = authorization.authorized_limit(base_cap)
    if int(requested_round) > limit:
        raise GovernanceError(
            "round_exceeds_authorized_extension",
            f"round {requested_round} exceeds the authorized limit {limit} "
            f"(base cap {min(int(base_cap), authorization.base_cap)} + {authorization.extra_rounds})",
        )
    return authorization


def validate_review_round_authorization(
    conn: sqlite3.Connection,
    *,
    project: str,
    task_id: str,
    attempt_id: int,
    requested_round: int,
    base_cap: int,
    auth_id: str | None,
    now_utc: datetime | str | None = None,
) -> ReviewRoundAuthorization:
    """Return the authorization that lets `requested_round` run, or raise GovernanceError."""
    authorization = load_review_round_authorization(conn, auth_id)
    return check_review_round_authorization(
        authorization, project=project, task_id=task_id, attempt_id=attempt_id,
        requested_round=requested_round, base_cap=base_cap, now_utc=now_utc,
    )


def decide_scoped_round_limit(
    *,
    project: str,
    task_id: str,
    attempt_id: int,
    requested_round: int,
    approved_base_cap: int,
    requested_max_rounds: int | None,
    auth_id: str | None,
    conn: sqlite3.Connection | None = None,
    authorization: ReviewRoundAuthorization | None = None,
    now_utc: Clock = None,
) -> ScopedRoundDecision:
    """Decide the governed round limit before any critic runs (CP02, scoped enforcement).

    `approved_base_cap` is fixed before the caller's `--max-rounds` is looked at; that value
    may only tighten it. A round above the base, or a requested cap above the approved base,
    needs a valid `review_round_extension` grant for this exact (project, task, attempt).
    The governed limit never exceeds an explicit `requested_max_rounds`.
    Nothing is clamped silently: every refusal raises GovernanceError.

    With `conn` the persisted grant row is always read live and is authoritative: an
    `authorization` snapshot can never bypass that lookup (a revoked or expired row wins).
    The snapshot is used only without `conn`, on an internal execution path (a worker thread)
    after the owner already validated the same grant live and before it re-checks it again
    inside the launch claim.
    """
    approved = _strict_int("approved_base_cap", approved_base_cap, minimum=0)
    round_num = _strict_int("requested_round", requested_round, minimum=1)
    requested = None
    if requested_max_rounds is not None:
        requested = _strict_int("requested_max_rounds", requested_max_rounds, minimum=1)
    base = approved if requested is None else min(approved, requested)
    needs_authority = round_num > base or (requested is not None and requested > approved)
    if not needs_authority:
        return ScopedRoundDecision(approved, requested, base, None)
    key = _text(auth_id)
    if not key:
        raise GovernanceError(
            "missing_round_authorization",
            f"round {round_num} / requested cap {requested} exceeds the approved base cap {approved}; "
            "a recorded review_round_extension grant is required",
        )
    if authorization is not None and authorization.auth_id != key:
        raise GovernanceError("authorization_scope_mismatch", f"validated authorization is {authorization.auth_id!r}, not {key!r}")
    if conn is not None:
        # The persisted row is authoritative; a pre-loaded snapshot never replaces the lookup.
        authorization = load_review_round_authorization(conn, key)
    elif authorization is None:
        raise GovernanceError("missing_round_authorization", "the authorization cannot be checked without the task database")
    check_review_round_authorization(
        authorization, project=project, task_id=task_id, attempt_id=attempt_id,
        requested_round=round_num, base_cap=approved, now_utc=now_utc,
    )
    limit = authorization.authorized_limit(approved)
    if requested is not None and requested > limit:
        raise GovernanceError(
            "round_exceeds_authorized_extension",
            f"requested cap {requested} exceeds the authorized limit {limit}",
        )
    # An explicit cap request is honoured exactly: a grant never raises it.
    effective = limit if requested is None else min(limit, requested)
    if round_num > effective:
        raise GovernanceError(
            "round_exceeds_authorized_extension", f"round {round_num} exceeds the governed limit {effective}",
        )
    return ScopedRoundDecision(approved, requested, effective, authorization)


# --------------------------------------------------------------------------- goal execution control (CP04)


@dataclass(frozen=True)
class GoalControl:
    """The live execution control of the goal a task is linked to."""

    goal_id: str
    state: str  # "running" (also for a never-stopped goal) or "stopped"
    control_version: int  # 0 for a never-stopped goal


def _is_missing_table(error: BaseException, table: str) -> bool:
    """Only a genuinely absent legacy table ("no such table: <table>") counts as missing."""
    return isinstance(error, sqlite3.OperationalError) and str(error).strip().lower().startswith(
        f"no such table: {table}",
    )


def goal_control_for_task(conn: sqlite3.Connection, project: str, task_id: str) -> GoalControl | None:
    """The live control of the goal linked to (project, task_id), or None when unlinked.

    Read on `conn` (inside the caller's write lock when it holds one). Only a legacy database
    that genuinely lacks `task_goals` reads as unlinked, and only one that lacks
    `goal_execution_controls` reads as never stopped. Every other storage failure (a lock,
    busy, I/O or corruption error) raises GovernanceError(`goal_control_unreadable`): a goal
    control that cannot be read never authorizes a launch.
    """
    try:
        link = conn.execute(
            "SELECT goal_id FROM task_goals WHERE project = ? AND task_id = ?", (_text(project), _text(task_id)),
        ).fetchone()
    except sqlite3.Error as error:
        if _is_missing_table(error, "task_goals"):
            return None
        raise GovernanceError("goal_control_unreadable", f"task_goals: {type(error).__name__}: {error}") from error
    if link is None or link[0] is None:
        return None
    goal_id = str(link[0])
    try:
        row = conn.execute(
            "SELECT state, control_version FROM goal_execution_controls WHERE goal_id = ?", (goal_id,),
        ).fetchone()
    except sqlite3.Error as error:
        if not _is_missing_table(error, "goal_execution_controls"):
            raise GovernanceError(
                "goal_control_unreadable", f"goal_execution_controls: {type(error).__name__}: {error}",
            ) from error
        row = None
    if row is None:
        return GoalControl(goal_id=goal_id, state="running", control_version=0)
    return GoalControl(goal_id=goal_id, state=_text(row[0]) or "running", control_version=int(row[1] or 0))


def goal_stop_problem(conn: sqlite3.Connection, project: str, task_id: str) -> tuple[str, str] | None:
    """("goal_stopped", detail) when the task's linked goal is stopped, else None.

    Fail closed: an unreadable goal control returns ("goal_control_unreadable", detail).
    """
    try:
        control = goal_control_for_task(conn, project, task_id)
    except GovernanceError as error:
        return (error.code, error.detail or error.code)
    if control is not None and control.state == "stopped":
        return ("goal_stopped",
                f"goal {control.goal_id} is stopped (control version {control.control_version}); "
                "run 'pitloop goal resume' first")
    return None


def _worker_conflict_problem(
    conn: sqlite3.Connection, claim: "LaunchClaim", now: datetime, *, live_worker_check: bool = True,
    spawn_boundary: bool = True,
) -> tuple[str, str] | None:
    """Why a new worker launch for this claim's attempt would be a second worker, or None.

    Read under the caller's write lock, whatever the live `tasks.state` is (a direct or nested
    worker can hold a spent claim while its task is still `queued`): it refuses
    (`worker_already_live`) when the claim's attempt has an active runtime binding, or any
    other worker claim that is still unresolved -- `confirmed` with no outcome (a live worker)
    or `claimed` with no outcome (a spent launch right whose process may be starting). A `pending` pool handoff is not a launch: it starts nothing until its
    nested worker claims it, and that claim (and its pre-spawn fence) runs this same check.
    At the claim step (`spawn_boundary=False`) a `claimed` peer conflicts once its launch
    right was spent (`consumed`); an unspent `claimed` peer is refused at the spawn boundaries
    (consume, the pre-spawn fence and the pre-handoff fence), which count every unresolved
    `claimed` peer. Both run whatever the task state is.
    The claim being authorized never conflicts with itself. Reviewer claims are unaffected.
    `live_worker_check=False` (only for an owner that already moved its own attempt to
    running, e.g. the autofix repair) skips this test.
    """
    if claim.role != "worker" or not live_worker_check:
        return None
    try:
        task = conn.execute(
            "SELECT COALESCE(attempt_id, 1) FROM tasks WHERE project = ? AND task_id = ?",
            (claim.project, claim.task_id),
        ).fetchone()
        if task is None or int(task[0]) != claim.attempt_id:
            return None  # the live task row check reports a missing task or a changed attempt
        try:
            bound = conn.execute(
                "SELECT herdr_session, pane_id FROM task_runtime_bindings WHERE project = ? AND task_id = ? "
                "AND attempt_id = ? AND status = 'active' LIMIT 1",
                (claim.project, claim.task_id, claim.attempt_id),
            ).fetchone()
        except sqlite3.Error as error:
            if not _is_missing_table(error, "task_runtime_bindings"):
                raise
            bound = None
        others = _row_dicts(conn.execute(
            "SELECT launch_id, claim_status, expires_at FROM launch_claims WHERE project = ? AND task_id = ? "
            "AND attempt_id = ? AND role = 'worker' AND launch_id <> ? AND outcome IS NULL "
            "AND (claim_status = 'confirmed' OR (claim_status = 'claimed' AND (? OR EXISTS ("
            "SELECT 1 FROM launch_claim_events e WHERE e.launch_id = launch_claims.launch_id "
            "AND e.event_kind = 'consumed')))) ORDER BY created_at, rowid",
            (claim.project, claim.task_id, claim.attempt_id, claim.launch_id, 1 if spawn_boundary else 0),
        ))
    except sqlite3.Error as error:
        return ("launch_conflict_unreadable", f"{type(error).__name__}: {error}")
    if bound is not None:
        where = f"{_text(bound[0])}/{_text(bound[1])}" if _text(bound[0]) else _text(bound[1])
        return ("worker_already_live",
                f"{claim.project}/{claim.task_id} attempt {claim.attempt_id} already has a live worker in {where}")
    for other in others:
        return ("worker_already_live",
                f"{claim.project}/{claim.task_id} attempt {claim.attempt_id} already has worker launch "
                f"{other['launch_id']} ({other['claim_status']}, unresolved)")
    return None


def _goal_fence_problem(conn: sqlite3.Connection, claim: "LaunchClaim") -> tuple[str, str] | None:
    """The live goal stop/version fence for one claim (read under the caller's write lock).

    A linked goal that is stopped refuses (`goal_stopped`). A linked goal whose live control
    version differs from the version stamped on the claim refuses
    (`goal_control_version_mismatch`) -- including a claim stamped `None` because the task was
    linked after issuance, and a pre-stop claim presented after stop -> resume. An unlinked
    task has no live fence here (an explicit caller version is checked separately). An
    unreadable goal control refuses (`goal_control_unreadable`).
    """
    try:
        control = goal_control_for_task(conn, claim.project, claim.task_id)
    except GovernanceError as error:
        return (error.code, error.detail or error.code)
    if control is None:
        return None
    if control.state == "stopped":
        return ("goal_stopped",
                f"goal {control.goal_id} is stopped (control version {control.control_version})")
    if claim.goal_control_version != control.control_version:
        return ("goal_control_version_mismatch",
                f"claim stamped goal control version {claim.goal_control_version}, "
                f"goal {control.goal_id} is at {control.control_version}")
    return None


# --------------------------------------------------------------------------- launch claims


@dataclass(frozen=True)
class LaunchClaim:
    launch_id: str
    project: str
    task_id: str
    attempt_id: int
    contract_fingerprint: str
    role: str
    executor: str
    policy_version: str
    fallback_from: str | None
    expires_at: str
    claim_status: str
    claimed_at: str | None
    claimed_by: str | None
    confirmed_at: str | None
    outcome: str | None
    outcome_reason: str | None
    outcome_at: str | None
    goal_control_version: int | None
    created_at: str
    issued_task_state: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_CLAIM_FIELDS = tuple(LaunchClaim.__dataclass_fields__)


@contextmanager
def _immediate(conn: sqlite3.Connection) -> Iterator[None]:
    """One BEGIN IMMEDIATE write transaction; storage failures fail closed as GovernanceError."""
    try:
        ensure_governance_schema(conn)
        if conn.in_transaction:
            raise GovernanceError(
                "claim_storage_failed", "the connection already holds an open transaction; refusing to claim inside it",
            )
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as error:
        raise GovernanceError("claim_storage_failed", f"{type(error).__name__}: {error}") from error
    try:
        yield
        conn.commit()
    except BaseException as error:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        if isinstance(error, sqlite3.Error):
            raise GovernanceError("claim_storage_failed", f"{type(error).__name__}: {error}") from error
        raise


def _claim_from_row(row: Mapping[str, Any]) -> LaunchClaim:
    values = {name: row.get(name) for name in _CLAIM_FIELDS}
    values["attempt_id"] = int(values["attempt_id"])
    if values["goal_control_version"] is not None:
        values["goal_control_version"] = int(values["goal_control_version"])
    return LaunchClaim(**values)


def _read_claim(conn: sqlite3.Connection, launch_id: str) -> LaunchClaim | None:
    rows = _row_dicts(conn.execute("SELECT * FROM launch_claims WHERE launch_id = ?", (launch_id,)))
    return _claim_from_row(rows[0]) if rows else None


def _append_event(
    conn: sqlite3.Connection, launch_id: str, kind: str, *, actor: str | None, reason: str | None, now: datetime,
) -> None:
    if kind not in CLAIM_EVENT_KINDS:
        raise GovernanceError("invalid_argument", f"unknown launch claim event {kind!r}")
    conn.execute(
        "INSERT INTO launch_claim_events (launch_id, event_kind, actor, reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (launch_id, kind, actor, reason, _iso(now)),
    )


def get_launch_claim(conn: sqlite3.Connection, launch_id: str) -> LaunchClaim | None:
    ensure_governance_schema(conn)
    return _read_claim(conn, _text(launch_id))


def list_launch_claims(
    conn: sqlite3.Connection, *, project: str | None = None, task_id: str | None = None,
) -> list[LaunchClaim]:
    ensure_governance_schema(conn)
    clauses, params = [], []
    for column, value in (("project", project), ("task_id", task_id)):
        if value is not None:
            clauses.append(f"{column} = ?")
            params.append(value)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = _row_dicts(conn.execute(f"SELECT * FROM launch_claims{where} ORDER BY created_at, rowid", params))
    return [_claim_from_row(row) for row in rows]


def list_launch_claim_events(conn: sqlite3.Connection, launch_id: str | None = None) -> list[dict[str, Any]]:
    ensure_governance_schema(conn)
    if launch_id is None:
        return _row_dicts(conn.execute("SELECT * FROM launch_claim_events ORDER BY event_id"))
    return _row_dicts(conn.execute(
        "SELECT * FROM launch_claim_events WHERE launch_id = ? ORDER BY event_id", (_text(launch_id),),
    ))


def new_launch_id(role: str) -> str:
    return f"launch-{_text(role) or 'x'}-{uuid.uuid4().hex}"


def issue_launch_claim(
    conn: sqlite3.Connection,
    *,
    project: str,
    task_id: str,
    attempt_id: int,
    contract_fingerprint: str,
    role: str,
    executor: str,
    policy_version: str = LAUNCH_POLICY_VERSION,
    fallback_from: str | None = None,
    expires_at: datetime | str | None = None,
    ttl_sec: float = DEFAULT_LAUNCH_CLAIM_TTL_SEC,
    goal_control_version: int | None = None,
    issued_task_state: str | None = None,
    launch_id: str | None = None,
    actor: str | None = None,
    now_utc: datetime | str | None = None,
) -> LaunchClaim:
    """Insert one `pending` claim plus its `issued` event in one BEGIN IMMEDIATE transaction.

    A duplicate `launch_id` is refused (`duplicate_launch_id`) without touching the existing
    row or its history. Without an explicit `goal_control_version` the claim is stamped, inside
    the same write transaction, with the live control version of the goal the task is linked
    to (`None` when unlinked), so a stop/resume after issuance invalidates it.
    """
    now = _resolve_now(now_utc)
    role_text = _text(role)
    if role_text not in LAUNCH_ROLES:
        raise GovernanceError("invalid_argument", f"role must be one of {sorted(LAUNCH_ROLES)}")
    for name, value in (
        ("project", project), ("task_id", task_id), ("contract_fingerprint", contract_fingerprint),
        ("executor", executor), ("policy_version", policy_version),
    ):
        if not _text(value):
            raise GovernanceError("invalid_argument", f"{name} is required")
    attempt = _strict_int("attempt_id", attempt_id, minimum=1)
    if goal_control_version is not None:
        goal_control_version = _strict_int("goal_control_version", goal_control_version, minimum=0)
    if expires_at is None:
        expires = now + timedelta(seconds=float(ttl_sec))
    else:
        expires = parse_utc(expires_at)
        if expires is None:
            raise GovernanceError("invalid_argument", "expires_at must be an ISO timestamp")
    if expires <= now:
        raise GovernanceError("invalid_argument", "expires_at must be in the future")
    claim = LaunchClaim(
        launch_id=_text(launch_id) or new_launch_id(role_text), project=_text(project), task_id=_text(task_id),
        attempt_id=attempt, contract_fingerprint=_text(contract_fingerprint), role=role_text,
        executor=_text(executor), policy_version=_text(policy_version), fallback_from=_text(fallback_from) or None,
        expires_at=_iso(expires), claim_status="pending", claimed_at=None, claimed_by=None, confirmed_at=None,
        outcome=None, outcome_reason=None, outcome_at=None, goal_control_version=goal_control_version,
        created_at=_iso(now), issued_task_state=_text(issued_task_state) or None,
    )
    stamp_live = goal_control_version is None
    try:
        with _immediate(conn):
            if stamp_live:
                control = goal_control_for_task(conn, claim.project, claim.task_id)
                if control is not None:
                    claim = replace(claim, goal_control_version=control.control_version)
            row = claim.to_dict()
            conn.execute(
                f"INSERT INTO launch_claims ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                tuple(row.values()),
            )
            _append_event(conn, claim.launch_id, "issued", actor=actor,
                          reason=f"{role_text} {claim.executor}" + (f" fallback_from={claim.fallback_from}" if claim.fallback_from else ""),
                          now=now)
    except GovernanceError as error:
        if error.__cause__ is not None and isinstance(error.__cause__, sqlite3.IntegrityError):
            raise GovernanceError("duplicate_launch_id", claim.launch_id) from error.__cause__
        raise
    return claim


def claim_authorized_launch(
    conn: sqlite3.Connection,
    *,
    launch_id: str,
    role: str,
    executor: str,
    claimed_by: str,
    policy_version: str = LAUNCH_POLICY_VERSION,
    project: str | None = None,
    task_id: str | None = None,
    attempt_id: int | None = None,
    live_contract_fingerprint: str | None = None,
    contract_fingerprint_fn: Callable[[], str | None] | None = None,
    current_goal_control_version: int | None = None,
    stop_check: Callable[[LaunchClaim], str | None] | None = None,
    authority_check: Callable[[datetime], Any] | None = None,
    required_live_states: Collection[str] | None = None,
    live_worker_check: bool = True,
    now_utc: Clock = None,
) -> LaunchClaim:
    """Atomically move one claim `pending` -> `claimed`, or refuse fail-closed.

    Runs inside BEGIN IMMEDIATE: the row is pending and unexpired, the live task row still has
    the claim's attempt and contract and is launchable (and, with `required_live_states`, is in
    one of those states -- a fallback reviewer only while the task is still `reviewing`), the
    requested (role, executor) and the active policy version match, the stop/version fence passes, and `authority_check(now)` (a
    live re-check of any scoped review-round grant; it raises GovernanceError to refuse) passes.
    The clock is sampled only once the write lock is held, so a claim (or grant) that expired
    while this claimant waited for the lock is refused; `claimed_at` records that time. Any
    refusal appends a `refused` event (a pending claim becomes `expired`/`refused`, so it can
    never be claimed later), commits that audit record, and raises GovernanceError. No caller
    launches anything unless this returns.
    """
    key = _text(launch_id)
    actor = _text(claimed_by) or None
    refusal: GovernanceError | None = None
    claimed: LaunchClaim | None = None
    with _immediate(conn):
        # Sampled after BEGIN IMMEDIATE: waiting for the write lock never extends a deadline.
        now = _resolve_now(now_utc)
        claim = _read_claim(conn, key) if key else None

        def refuse(code: str, detail: str, *, new_status: str | None = "refused") -> None:
            nonlocal refusal
            refusal = GovernanceError(code, detail)
            if claim is not None and claim.claim_status == "pending" and new_status is not None:
                conn.execute(
                    "UPDATE launch_claims SET claim_status = ? WHERE launch_id = ? AND claim_status = 'pending'",
                    (new_status, key),
                )
            _append_event(conn, key or "<missing>", "refused", actor=actor, reason=f"{code}: {detail}"[:500], now=now)

        if claim is None:
            refuse("unknown_launch_id", f"no launch claim {key!r}", new_status=None)
        elif claim.claim_status != "pending":
            refuse("launch_already_claimed" if claim.claim_status in ("claimed", "confirmed", "failed")
                   else "launch_not_pending",
                   f"{key} is {claim.claim_status}; a claim is single-use", new_status=None)
        elif (parse_utc(claim.expires_at) or now) <= now:
            refuse("launch_claim_expired", f"{key} expired at {claim.expires_at}", new_status="expired")
        else:
            problem = _claim_problem(
                conn, claim, role=role, executor=executor, policy_version=policy_version, project=project,
                task_id=task_id, attempt_id=attempt_id, live_contract_fingerprint=live_contract_fingerprint,
                contract_fingerprint_fn=contract_fingerprint_fn,
                current_goal_control_version=current_goal_control_version, stop_check=stop_check,
                required_live_states=required_live_states,
            )
            if problem is None:
                problem = _worker_conflict_problem(
                    conn, claim, now, live_worker_check=live_worker_check, spawn_boundary=False,
                )
            if problem is None and authority_check is not None:
                problem = _authority_problem(authority_check, now)
            if problem is not None:
                refuse(*problem)
            else:
                cursor = conn.execute(
                    "UPDATE launch_claims SET claim_status = 'claimed', claimed_at = ?, claimed_by = ? "
                    "WHERE launch_id = ? AND claim_status = 'pending'",
                    (_iso(now), actor, key),
                )
                if cursor.rowcount != 1:
                    refuse("launch_already_claimed", f"{key} was claimed concurrently", new_status=None)
                else:
                    _append_event(conn, key, "claimed", actor=actor, reason=f"{claim.role} {claim.executor}", now=now)
                    claimed = _read_claim(conn, key)
    if refusal is not None:
        raise refusal
    assert claimed is not None
    return claimed


def _claim_problem(
    conn: sqlite3.Connection, claim: LaunchClaim, *, role: str, executor: str, policy_version: str,
    project: str | None, task_id: str | None, attempt_id: int | None,
    live_contract_fingerprint: str | None, contract_fingerprint_fn: Callable[[], str | None] | None,
    current_goal_control_version: int | None, stop_check: Callable[[LaunchClaim], str | None] | None,
    required_live_states: Collection[str] | None = None,
) -> tuple[str, str] | None:
    """The first reason this pending, unexpired claim may not be claimed now, or None."""
    for name, expected in (("project", project), ("task_id", task_id)):
        if expected is not None and _text(expected) != getattr(claim, name):
            return "launch_target_changed", f"claim is for {name}={getattr(claim, name)!r}, not {expected!r}"
    if (_text(role), _text(executor)) != (claim.role, claim.executor):
        return ("launch_target_changed",
                f"claim is for {claim.role}/{claim.executor}, requested {_text(role)}/{_text(executor)}")
    if _text(policy_version) != claim.policy_version:
        return "policy_version_changed", f"claim policy {claim.policy_version!r}, active {_text(policy_version)!r}"
    if attempt_id is not None and (isinstance(attempt_id, bool) or int(attempt_id) != claim.attempt_id):
        return "attempt_changed", f"claim is for attempt {claim.attempt_id}, requested {attempt_id}"
    problem = _live_task_row_problem(
        conn, claim, live_contract_fingerprint=live_contract_fingerprint,
        contract_fingerprint_fn=contract_fingerprint_fn, required_live_states=required_live_states,
    )
    if problem is not None:
        return problem
    return _control_fence_problem(
        conn, claim, current_goal_control_version=current_goal_control_version, stop_check=stop_check,
    )


def _control_fence_problem(
    conn: sqlite3.Connection, claim: LaunchClaim, *, current_goal_control_version: int | None,
    stop_check: Callable[[LaunchClaim], str | None] | None,
) -> tuple[str, str] | None:
    """The stop/version fence shared by claim and consume: the live goal control first, then
    any explicit caller version and stop check."""
    problem = _goal_fence_problem(conn, claim)
    if problem is not None:
        return problem
    if claim.goal_control_version is not None and current_goal_control_version != claim.goal_control_version:
        # Only an explicit caller version applies here; an unlinked task has no live version.
        if current_goal_control_version is not None or goal_control_for_task(conn, claim.project, claim.task_id) is None:
            return ("goal_control_version_changed",
                    f"claim fenced at control version {claim.goal_control_version}, current {current_goal_control_version}")
    if stop_check is not None:
        try:
            stop_reason = stop_check(claim)
        except Exception as error:
            return "launch_stopped", f"stop check failed: {type(error).__name__}: {error}"
        if stop_reason:
            return "launch_stopped", _text(stop_reason)
    return None


def _normalized_contract_value(name: str, value: Any) -> Any:
    """A stored task contract term in one comparable form (paths as a tuple, tier as an int)."""
    if name in ("allowed_paths", "allowed_paths_json"):
        if isinstance(value, (str, bytes)):
            try:
                value = json.loads(value or "[]")
            except ValueError:
                return ("<unparseable>", _text(value))
        return tuple(_text(item) for item in (value or ()))
    if name == "tier":
        try:
            return int(value)
        except (TypeError, ValueError):
            return _text(value)
    return _text(value)


def _live_task_row_problem(
    conn: sqlite3.Connection, claim: LaunchClaim, *, live_contract_fingerprint: str | None = None,
    contract_fingerprint_fn: Callable[[], str | None] | None = None,
    required_live_states: Collection[str] | None = None,
    expected_task_fields: Mapping[str, Any] | None = None,
) -> tuple[str, str] | None:
    """Why the live `tasks` row (read on `conn`, under the caller's write lock) refuses this claim.

    The shared claim/task boundary: the row must exist, still be the claim's attempt, be
    launchable (a post-claim `failed` only when the claim was issued from `failed`), be in one
    of `required_live_states` when given, still have every `expected_task_fields` contract term
    (compared with the stored column), and still have the claim's contract fingerprint when one
    is supplied (`live_contract_fingerprint` or `contract_fingerprint_fn`, fail closed).
    """
    task_rows = _row_dicts(conn.execute(
        "SELECT * FROM tasks WHERE project = ? AND task_id = ?", (claim.project, claim.task_id),
    ))
    if not task_rows:
        return "task_missing", f"{claim.project}/{claim.task_id} no longer exists"
    live = task_rows[0]
    live_state = _text(live.get("state"))
    live_attempt = int(live.get("attempt_id") or 1)
    if live_attempt != claim.attempt_id:
        return "attempt_changed", f"live attempt {live_attempt}, claim attempt {claim.attempt_id}"
    if live_state in NON_LAUNCHABLE_TASK_STATES or (live_state == "failed" and claim.issued_task_state != "failed"):
        return "task_not_launchable", f"task is {live_state}"
    if required_live_states is not None:
        required = sorted({_text(state) for state in required_live_states})
        if live_state not in required:
            return "task_state_changed", f"task is {live_state}; this launch needs it {'/'.join(required)}"
    for name, expected_value in (expected_task_fields or {}).items():
        column = "allowed_paths_json" if name == "allowed_paths" else name
        if column not in live:
            return "contract_changed", f"live task has no contract term {name!r}"
        if _normalized_contract_value(column, live.get(column)) != _normalized_contract_value(column, expected_value):
            return "contract_changed", f"the task contract term {name!r} changed after the claim was issued"
    live_fp = live_contract_fingerprint
    if live_fp is None and contract_fingerprint_fn is not None:
        try:
            live_fp = contract_fingerprint_fn()
        except Exception as error:  # cannot prove the contract: fail closed
            return "contract_changed", f"live contract fingerprint unavailable: {type(error).__name__}: {error}"
        if live_fp is None:
            return "contract_changed", "live contract fingerprint unavailable"
    if live_fp is not None and _text(live_fp) != claim.contract_fingerprint:
        return "contract_changed", "the task contract changed after the claim was issued"
    return None


def _authority_problem(authority_check: Callable[[datetime], Any], now: datetime) -> tuple[str, str] | None:
    """Run the live scoped-authority re-check; any failure refuses the claim (fail closed)."""
    try:
        authority_check(now)
    except GovernanceError as error:
        return error.code, error.detail or error.code
    except Exception as error:
        return "authority_check_failed", f"{type(error).__name__}: {error}"
    return None


def confirm_launch_claim(
    conn: sqlite3.Connection, launch_id: str, *, actor: str | None = None, now_utc: datetime | str | None = None,
    live_task: Any = None, live_contract_fingerprint: str | None = None, in_transaction: bool = False,
) -> LaunchClaim:
    """`claimed` -> `confirmed` once a process actually started; anything else is refused.

    With `live_task` (the task row read under the caller's write lock) the claim is confirmed
    only while that row still has the claim's attempt and exact contract fingerprint
    (`live_contract_fingerprint`, required then) and is launchable: a planner hold, a
    cancel/archive or a same-attempt amendment committed after the claim refuses it.
    `in_transaction=True` runs inside the caller's open BEGIN IMMEDIATE transaction (the
    caller commits or rolls back), so the confirmation and the caller's state change are one
    atomic write. Refusals raise GovernanceError.
    """
    now = _resolve_now(now_utc)
    key = _text(launch_id)

    def confirm() -> LaunchClaim:
        current = _read_claim(conn, key)
        if current is None or current.claim_status != "claimed":
            raise GovernanceError(
                "launch_not_claimed", f"{key} is {current.claim_status if current else 'unknown'}; nothing to confirm",
            )
        if live_task is not None:
            problem = _live_task_problem(current, live_task, live_contract_fingerprint)
            if problem is not None:
                raise GovernanceError(*problem)
        cursor = conn.execute(
            "UPDATE launch_claims SET claim_status = 'confirmed', confirmed_at = ? "
            "WHERE launch_id = ? AND claim_status = 'claimed'",
            (_iso(now), key),
        )
        if cursor.rowcount != 1:
            raise GovernanceError("launch_not_claimed", f"{key} was settled concurrently; nothing to confirm")
        _append_event(conn, key, "confirmed", actor=_text(actor) or None, reason=None, now=now)
        confirmed = _read_claim(conn, key)
        assert confirmed is not None
        return confirmed

    if in_transaction:
        if not conn.in_transaction:
            raise GovernanceError("claim_storage_failed", "in_transaction=True needs the caller's open transaction")
        try:
            return confirm()
        except sqlite3.Error as error:
            raise GovernanceError("claim_storage_failed", f"{type(error).__name__}: {error}") from error
    with _immediate(conn):
        confirmed = confirm()
    return confirmed


def consume_launch_claim(
    conn: sqlite3.Connection, launch_id: str, *, expected: Mapping[str, Any], actor: str | None = None,
    authority_check: Callable[[datetime], Any] | None = None,
    contract_fingerprint_fn: Callable[[], str | None] | None = None,
    required_task_states: Collection[str] | None = None,
    expected_task_fields: Mapping[str, Any] | None = None,
    current_goal_control_version: int | None = None,
    stop_check: Callable[[LaunchClaim], str | None] | None = None,
    live_worker_check: bool = True,
    now_utc: Clock = None,
) -> LaunchClaim:
    """Spend a `claimed` claim's single launch right exactly once, or refuse fail-closed.

    The live goal stop/version fence (and an explicit `current_goal_control_version` /
    `stop_check`) is re-checked here too, so a claim taken before a goal stop is never spent
    after it -- not even after a later resume.

    Inside BEGIN IMMEDIATE: the claim is still `claimed` with no outcome, it was never consumed
    before (no `consumed` event), its `expires_at` parses and is still in the future (a malformed,
    equal or past expiry refuses -- judged with the same single post-lock clock reading that is
    passed to `authority_check`, so a claim that expired while waiting for the lock is refused),
    every `expected` field matches, the live `tasks` row (always
    re-read here) still has the claim's attempt, is launchable, is in `required_task_states`
    when given (a fallback reviewer: `reviewing`), still has every `expected_task_fields`
    contract term and, with `contract_fingerprint_fn`, the claim's contract fingerprint; and
    `authority_check(now)` (a live grant re-check; it raises GovernanceError to refuse) passes
    with the post-lock clock. Then a `consumed` event is appended in the same write, so a replay refuses. The
    status stays `claimed`: the owner still confirms it only once a process started, or records
    its outcome. A refusal appends a `refused` event, commits it, and raises GovernanceError.
    """
    key = _text(launch_id)
    refusal: GovernanceError | None = None
    consumed: LaunchClaim | None = None
    with _immediate(conn):
        now = _resolve_now(now_utc)
        claim = _read_claim(conn, key) if key else None
        problem: tuple[str, str] | None = None
        if claim is None:
            problem = ("unknown_launch_id", f"no launch claim {key!r}")
        elif claim.claim_status == "pending":
            problem = ("launch_not_claimed", f"{key} is pending; only a claimed launch can be consumed")
        elif claim.claim_status != "claimed" or claim.outcome is not None:
            problem = ("launch_already_consumed", f"{key} is {claim.claim_status}; a claim is single-use")
        elif conn.execute(
            "SELECT 1 FROM launch_claim_events WHERE launch_id = ? AND event_kind = 'consumed' LIMIT 1", (key,),
        ).fetchone() is not None:
            problem = ("launch_already_consumed", f"{key} was already consumed; a claim is single-use")
        elif parse_utc(claim.expires_at) is None:
            # The one post-lock clock reading below is shared with authority_check(now).
            problem = ("launch_claim_expired", f"{key} has a malformed expires_at {claim.expires_at!r}")
        elif parse_utc(claim.expires_at) <= now:
            problem = ("launch_claim_expired", f"{key} expired at {claim.expires_at}")
        else:
            mismatched = [
                f"{name}={getattr(claim, name, None)!r} (expected {value!r})"
                for name, value in expected.items() if getattr(claim, name, None) != value
            ]
            if mismatched:
                problem = ("launch_target_changed", "; ".join(mismatched))
            else:
                # A planner hold, a recut or an amendment committed after the claim refuses it.
                problem = _live_task_row_problem(
                    conn, claim, contract_fingerprint_fn=contract_fingerprint_fn,
                    required_live_states=required_task_states, expected_task_fields=expected_task_fields,
                )
            if problem is None:
                problem = _control_fence_problem(
                    conn, claim, current_goal_control_version=current_goal_control_version, stop_check=stop_check,
                )
            if problem is None:
                problem = _worker_conflict_problem(conn, claim, now, live_worker_check=live_worker_check)
            if problem is None and authority_check is not None:
                problem = _authority_problem(authority_check, now)
        if problem is not None:
            refusal = GovernanceError(*problem)
            _append_event(conn, key or "<missing>", "refused", actor=_text(actor) or None,
                          reason=f"consume {problem[0]}: {problem[1]}"[:500], now=now)
        else:
            _append_event(conn, key, "consumed", actor=_text(actor) or None, reason=None, now=now)
            consumed = _read_claim(conn, key)
    if refusal is not None:
        raise refusal
    assert consumed is not None
    return consumed


def fence_claimed_launch(
    conn: sqlite3.Connection, launch_id: str, *, expected: Mapping[str, Any], actor: str | None = None,
    contract_fingerprint_fn: Callable[[], str | None] | None = None,
    required_task_states: Collection[str] | None = None,
    live_worker_check: bool = True,
    now_utc: Clock = None,
) -> LaunchClaim:
    """The pre-spawn fence of an already `claimed` launch, immediately before its process starts.

    The final authorization boundary for a nested pool worker and a primary reviewer (whose
    single launch right was spent atomically at `claim_authorized_launch`). Inside BEGIN
    IMMEDIATE, serialized against `goal stop`: the claim is still `claimed` with no outcome and
    unexpired, every `expected` field matches, the live task row still has the claim's
    attempt, contract (`contract_fingerprint_fn`) and launchability (`required_task_states`),
    the live goal stop/version fence passes and (for a worker) no second worker exists. A
    refusal appends a `refused` event, commits it, and raises GovernanceError: zero processes.
    A pass writes nothing, so the claim's audited event sequence is unchanged. A stop
    committed after this fence finds the launch visible as `claimed` (then `confirmed`): the
    started process is live and is never refused or killed afterwards.
    """
    key = _text(launch_id)
    refusal: GovernanceError | None = None
    fenced: LaunchClaim | None = None
    with _immediate(conn):
        now = _resolve_now(now_utc)
        claim = _read_claim(conn, key) if key else None
        problem: tuple[str, str] | None = None
        if claim is None:
            problem = ("unknown_launch_id", f"no launch claim {key!r}")
        elif claim.claim_status != "claimed" or claim.outcome is not None:
            problem = ("launch_not_claimed", f"{key} is {claim.claim_status}; only a claimed launch can start")
        elif parse_utc(claim.expires_at) is None or parse_utc(claim.expires_at) <= now:
            problem = ("launch_claim_expired", f"{key} expired at {claim.expires_at}")
        else:
            mismatched = [
                f"{name}={getattr(claim, name, None)!r} (expected {value!r})"
                for name, value in expected.items() if getattr(claim, name, None) != value
            ]
            if mismatched:
                problem = ("launch_target_changed", "; ".join(mismatched))
            if problem is None:
                problem = _live_task_row_problem(
                    conn, claim, contract_fingerprint_fn=contract_fingerprint_fn,
                    required_live_states=required_task_states,
                )
            if problem is None:
                problem = _control_fence_problem(conn, claim, current_goal_control_version=None, stop_check=None)
            if problem is None:
                problem = _worker_conflict_problem(conn, claim, now, live_worker_check=live_worker_check)
        if problem is not None:
            refusal = GovernanceError(*problem)
            _append_event(conn, key or "<missing>", "refused", actor=_text(actor) or None,
                          reason=f"pre-spawn {problem[0]}: {problem[1]}"[:500], now=now)
        else:
            fenced = claim
    if refusal is not None:
        raise refusal
    assert fenced is not None
    return fenced


def _live_task_problem(claim: LaunchClaim, task: Any, live_fp: str | None) -> tuple[str, str] | None:
    """Why the live task row no longer matches this claimed launch, or None."""
    live_attempt = int(getattr(task, "attempt_id", None) or 1)
    if live_attempt != claim.attempt_id:
        return "attempt_changed", f"live attempt {live_attempt}, claim attempt {claim.attempt_id}"
    if live_fp is None or _text(live_fp) != claim.contract_fingerprint:
        return "contract_changed", "the task contract changed after the launch was claimed"
    state = _text(getattr(task, "state", None))
    if state in NON_LAUNCHABLE_TASK_STATES or (state == "failed" and claim.issued_task_state != "failed"):
        return "task_not_launchable", f"task is {state}"
    return None


def _settle_claim_row(
    conn: sqlite3.Connection, current: LaunchClaim, label: str, reason: str | None, *,
    actor: str | None, now: datetime,
) -> LaunchClaim:
    """Write one unresolved claim's outcome and its `outcome` audit event (caller's transaction)."""
    new_status = "confirmed" if current.claim_status == "confirmed" else "failed"
    conn.execute(
        "UPDATE launch_claims SET claim_status = ?, outcome = ?, outcome_reason = ?, outcome_at = ? "
        "WHERE launch_id = ? AND outcome IS NULL",
        (new_status, label, _text(reason)[:500] or None, _iso(now), current.launch_id),
    )
    _append_event(conn, current.launch_id, "outcome", actor=_text(actor) or None,
                  reason=f"{label}: {_text(reason)}"[:500], now=now)
    updated = _read_claim(conn, current.launch_id)
    assert updated is not None
    return updated


def settle_launch_claim_in_transaction(
    conn: sqlite3.Connection, launch_id: str, outcome: str, reason: str | None = None, *,
    actor: str | None = None, now_utc: datetime | str | None = None,
) -> LaunchClaim | None:
    """`record_launch_outcome` inside the caller's open BEGIN IMMEDIATE transaction.

    The caller commits or rolls back, so the outcome and the caller's own state change (a task
    failure, a binding closure) are one atomic write. An unknown, already-settled or
    never-claimed claim is left untouched (returns None). Storage errors propagate.
    """
    if not conn.in_transaction:
        raise GovernanceError("claim_storage_failed", "settling in a transaction needs the caller's open transaction")
    label = _text(outcome)
    if not label:
        raise GovernanceError("invalid_argument", "outcome is required")
    current = _read_claim(conn, _text(launch_id))
    if current is None or current.outcome is not None or current.claim_status not in ("claimed", "confirmed"):
        return None
    return _settle_claim_row(conn, current, label, reason, actor=actor, now=_resolve_now(now_utc))


def settle_closed_binding_claims(
    conn: sqlite3.Connection, *, project: str, task_id: str, attempt_id: int, binding_launch_id: str | None,
    allow_unique_fallback: bool, reason: str, actor: str | None = None, now_utc: datetime | str | None = None,
) -> list[str]:
    """Settle (`closed`) the confirmed worker claim whose pane a closed binding proved gone (CP03/CP04).

    Runs inside the caller's open BEGIN IMMEDIATE transaction -- the same one that closes the
    binding -- so the closure and the claim outcome commit together. The claim is the binding's
    own `binding_launch_id`; a legacy binding without one (`allow_unique_fallback`, the caller
    also failing the running task) settles the attempt's confirmed unresolved worker claim only
    when it is unique. A `claimed` (never confirmed) claim is never settled here: its outcome
    stays genuinely unknown (uncertain, conflicting). Returns the settled launch ids.
    """
    if not conn.in_transaction:
        raise GovernanceError("claim_storage_failed", "settling in a transaction needs the caller's open transaction")
    try:
        if binding_launch_id:
            rows = _row_dicts(conn.execute(
                "SELECT * FROM launch_claims WHERE launch_id = ? AND project = ? AND task_id = ? AND attempt_id = ? "
                "AND role = 'worker' AND claim_status = 'confirmed' AND outcome IS NULL",
                (_text(binding_launch_id), project, task_id, int(attempt_id)),
            ))
        elif allow_unique_fallback:
            rows = _row_dicts(conn.execute(
                "SELECT * FROM launch_claims WHERE project = ? AND task_id = ? AND attempt_id = ? "
                "AND role = 'worker' AND claim_status = 'confirmed' AND outcome IS NULL",
                (project, task_id, int(attempt_id)),
            ))
            if len(rows) != 1:
                return []  # ambiguous (or none): never guess which worker the pane belonged to
        else:
            return []
    except sqlite3.Error as error:
        if _is_missing_table(error, "launch_claims"):
            return []
        raise
    now = _resolve_now(now_utc)
    settled: list[str] = []
    for row in rows:
        _settle_claim_row(conn, _claim_from_row(row), "closed", reason, actor=actor, now=now)
        settled.append(str(row["launch_id"]))
    return settled


def worker_replacement_problem(
    conn: sqlite3.Connection, *, project: str, task_id: str, attempt_id: int, launch_id: str,
) -> str | None:
    """Whether another worker launch now owns this attempt (read under the caller's write lock).

    A replacement is any OTHER unresolved worker claim (`claimed`/`confirmed`, no outcome) of
    the attempt, or an active runtime binding that belongs to another launch. A failing
    launch's recovery must then never fail the task or touch the replacement's binding.
    """
    other = conn.execute(
        "SELECT launch_id FROM launch_claims WHERE project = ? AND task_id = ? AND attempt_id = ? "
        "AND role = 'worker' AND launch_id <> ? AND outcome IS NULL AND claim_status IN ('claimed', 'confirmed') "
        "ORDER BY created_at, rowid LIMIT 1",
        (project, task_id, int(attempt_id), _text(launch_id)),
    ).fetchone()
    if other is not None:
        return f"worker launch {other[0]} now owns {project}/{task_id} attempt {attempt_id}"
    try:
        bound = conn.execute(
            "SELECT launch_id, herdr_session, pane_id, binding_version FROM task_runtime_bindings "
            "WHERE project = ? AND task_id = ? AND attempt_id = ? AND status = 'active' "
            "AND launch_id IS NOT NULL AND launch_id <> ? LIMIT 1",
            (project, task_id, int(attempt_id), _text(launch_id)),
        ).fetchone()
    except sqlite3.Error as error:
        if _is_missing_table(error, "task_runtime_bindings") or "no such column" in str(error).lower():
            return None
        raise
    if bound is not None:
        return (f"binding {bound[1] or ''}/{bound[2]} v{bound[3]} of launch {bound[0]} now owns "
                f"{project}/{task_id} attempt {attempt_id}")
    return None


def record_launch_outcome(
    conn: sqlite3.Connection, launch_id: str, outcome: str, reason: str | None = None, *,
    actor: str | None = None, now_utc: datetime | str | None = None,
) -> LaunchClaim:
    """Record a claimed/confirmed launch's outcome once; it never re-opens or replays the claim.

    A claim that was never confirmed (no process started) becomes `failed`.
    """
    now = _resolve_now(now_utc)
    key = _text(launch_id)
    label = _text(outcome)
    if not label:
        raise GovernanceError("invalid_argument", "outcome is required")
    with _immediate(conn):
        current = _read_claim(conn, key)
        if current is None:
            raise GovernanceError("unknown_launch_id", f"no launch claim {key!r}")
        if current.outcome is not None:
            raise GovernanceError("launch_outcome_recorded", f"{key} already recorded outcome {current.outcome!r}")
        if current.claim_status not in ("claimed", "confirmed"):
            raise GovernanceError("launch_not_claimed", f"{key} is {current.claim_status}; no launch outcome to record")
        updated = _settle_claim_row(conn, current, label, reason, actor=actor, now=now)
    return updated


def retire_pending_launch_claim(
    conn: sqlite3.Connection, launch_id: str, *, reason: str, actor: str | None = None,
    now_utc: datetime | str | None = None,
) -> tuple[LaunchClaim, bool]:
    """Atomically retire a still-`pending` claim whose handoff failed; returns (claim, retired).

    Inside BEGIN IMMEDIATE: a `pending` claim becomes `failed` (outcome `handoff_failed`) with an
    `outcome` audit event, so a delayed nested command that later presents this launch id is
    refused and launches nothing. A claim that is no longer pending (the nested worker already
    claimed or confirmed it while the handoff was timing out, or it was settled) is returned
    untouched with `retired=False`, so the caller reconciles that live status instead of
    retrying into a second worker.
    """
    key = _text(launch_id)
    text = (_text(reason) or "pool handoff failed")[:500]
    retired = False
    with _immediate(conn):
        now = _resolve_now(now_utc)
        current = _read_claim(conn, key)
        if current is None:
            raise GovernanceError("unknown_launch_id", f"no launch claim {key!r}")
        if current.claim_status == "pending":
            cursor = conn.execute(
                "UPDATE launch_claims SET claim_status = 'failed', outcome = 'handoff_failed', outcome_reason = ?, "
                "outcome_at = ? WHERE launch_id = ? AND claim_status = 'pending'",
                (text, _iso(now), key),
            )
            if cursor.rowcount == 1:
                _append_event(conn, key, "outcome", actor=_text(actor) or None,
                              reason=f"handoff_failed: {text}"[:500], now=now)
                retired = True
        updated = _read_claim(conn, key)
    assert updated is not None
    return updated, retired


# A confirmed worker's recorded outcome that still means "the worker launched and ran".
CLEAN_WORKER_OUTCOMES = frozenset({"exited"})
# A live task in one of these states after a confirmation with no outcome yet was terminated
# (e.g. failed by the post-confirmation recovery before the outcome was written).
_TERMINATED_TASK_STATES = frozenset({"failed", "archived", "cancelled", "superseded"})


@dataclass(frozen=True)
class PoolHandoffStatus:
    """One reconciled view of a pool handoff's worker launch (shared by CLI and MCP)."""

    launched: bool
    launch_pending: bool
    dispatch_ok: bool
    claim_status: str | None
    outcome: str | None
    code: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def reconcile_pool_handoff(
    conn: sqlite3.Connection, launch_id: Any, *, project: str, task_id: str, expected_attempt_id: int | None = None,
) -> PoolHandoffStatus:
    """Reconcile a pool handoff (normal or timed out) against the live claim and task rows.

    Reads, in one snapshot, the matching `worker` claim for (project, task_id) and the live task
    row. Fail closed: a missing, mismatched or stale claim (other task, role or attempt, or an
    attempt other than `expected_attempt_id`) is a launch failure. A confirmed claim counts as
    launched only with no outcome or a clean one (`exited`) while the live task was not failed
    or terminated -- a confirmed claim whose outcome is an error/failure, or whose task was
    already failed by the post-confirmation recovery (before the outcome was written), is a
    launch failure. A `pending`/`claimed` claim on a still-launchable task is pending. Every
    other status (`failed`, `refused`, `expired`) is a launch failure. Never retries anything.
    """

    def failure(code: str, reason: str, claim: LaunchClaim | None = None) -> PoolHandoffStatus:
        return PoolHandoffStatus(
            launched=False, launch_pending=False, dispatch_ok=False,
            claim_status=claim.claim_status if claim is not None else None,
            outcome=claim.outcome if claim is not None else None, code=code, reason=reason,
        )

    key = _text(launch_id)
    if not key:
        return failure("missing_claim", "the pool handoff carries no launch id")
    try:
        ensure_governance_schema(conn)
        # One statement = one SQLite read snapshot: the claim and the live task row can never
        # come from different commits (a separate claim read then task read could interleave
        # with a worker outcome write and a planner state change in between).
        rows = _row_dicts(conn.execute(
            "SELECT lc.*, t.state AS live_task_state, t.attempt_id AS live_task_attempt_id, "
            "t.task_id IS NOT NULL AS live_task_exists "
            "FROM launch_claims lc LEFT JOIN tasks t ON t.project = ? AND t.task_id = ? "
            "WHERE lc.launch_id = ?",
            (_text(project), _text(task_id), key),
        ))
    except sqlite3.Error as error:
        return failure("claim_unreadable", f"{type(error).__name__}: {error}")
    if not rows:
        return failure("missing_claim", f"no launch claim {key!r}")
    row = rows[0]
    claim = _claim_from_row(row)
    if not row.get("live_task_exists"):
        return failure("task_missing", f"{project}/{task_id} no longer exists", claim)
    live_state = _text(row.get("live_task_state"))
    live_attempt = int(row.get("live_task_attempt_id") or 1)
    if (claim.project, claim.task_id, claim.role) != (_text(project), _text(task_id), "worker"):
        return failure("stale_claim", f"{key} is {claim.project}/{claim.task_id} {claim.role}, not this task's worker",
                       claim)
    if claim.attempt_id != live_attempt or (
        expected_attempt_id is not None and int(expected_attempt_id) != claim.attempt_id
    ):
        return failure("stale_claim", f"{key} is for attempt {claim.attempt_id}; live attempt {live_attempt}", claim)
    status = claim.claim_status
    if status == "confirmed":
        if claim.outcome is not None and claim.outcome not in CLEAN_WORKER_OUTCOMES:
            return failure("launch_failed", f"the confirmed worker ended with outcome {claim.outcome!r}", claim)
        if claim.outcome is None and live_state in _TERMINATED_TASK_STATES:
            return failure("launch_failed", f"the confirmed worker's task is already {live_state}", claim)
        return PoolHandoffStatus(True, False, True, status, claim.outcome, "launched", "the worker started")
    if status in ("pending", "claimed") and claim.outcome is None:
        if live_state in NON_LAUNCHABLE_TASK_STATES or (
            live_state == "failed" and claim.issued_task_state != "failed"
        ):
            return failure("launch_failed", f"the task is {live_state}; the pending launch can never start", claim)
        return PoolHandoffStatus(False, True, True, status, None, "launch_pending", f"the worker claim is {status}")
    return failure("launch_failed", f"the worker claim is {status}"
                   + (f" (outcome {claim.outcome!r})" if claim.outcome else ""), claim)


def issue_and_claim_launch(
    conn: sqlite3.Connection,
    *,
    project: str,
    task_id: str,
    attempt_id: int,
    contract_fingerprint: str,
    role: str,
    executor: str,
    claimed_by: str,
    fallback_from: str | None = None,
    live_contract_fingerprint: str | None = None,
    contract_fingerprint_fn: Callable[[], str | None] | None = None,
    issued_task_state: str | None = None,
    policy_version: str = LAUNCH_POLICY_VERSION,
    authority_check: Callable[[datetime], Any] | None = None,
    required_live_states: Collection[str] | None = None,
    goal_control_version: int | None = None,
    current_goal_control_version: int | None = None,
    stop_check: Callable[[LaunchClaim], str | None] | None = None,
    live_worker_check: bool = True,
    now_utc: Clock = None,
) -> LaunchClaim:
    """Issue and immediately claim one launch (owner thread, before any process starts).

    The claim is stamped with the live goal control version at issuance (unless
    `goal_control_version` is given) and the stop/version fence is re-checked inside the
    claim's own BEGIN IMMEDIATE transaction.
    """
    claim = issue_launch_claim(
        conn, project=project, task_id=task_id, attempt_id=attempt_id, contract_fingerprint=contract_fingerprint,
        role=role, executor=executor, policy_version=policy_version, fallback_from=fallback_from,
        issued_task_state=issued_task_state, goal_control_version=goal_control_version,
        actor=claimed_by, now_utc=now_utc,
    )
    return claim_authorized_launch(
        conn, launch_id=claim.launch_id, role=role, executor=executor, claimed_by=claimed_by,
        policy_version=policy_version, project=project, task_id=task_id, attempt_id=attempt_id,
        live_contract_fingerprint=live_contract_fingerprint, contract_fingerprint_fn=contract_fingerprint_fn,
        current_goal_control_version=current_goal_control_version, stop_check=stop_check,
        authority_check=authority_check, required_live_states=required_live_states,
        live_worker_check=live_worker_check, now_utc=now_utc,
    )


def refuse_launch_claim_if_goal_fenced(
    conn: sqlite3.Connection, launch_id: str, *, actor: str | None = None, now_utc: Clock = None,
) -> LaunchClaim:
    """Pre-handoff fence for a still-pending claim (the pool parent, before it types anything).

    Inside BEGIN IMMEDIATE: when the live goal fence refuses, or the claim's attempt already
    has a live worker or another worker launch in flight (`_worker_conflict_problem`), a
    `pending` claim becomes `refused` with a `refused` event, that audit record is committed,
    and GovernanceError is raised (zero processes). Otherwise the claim is returned unchanged.
    """
    key = _text(launch_id)
    refusal: GovernanceError | None = None
    with _immediate(conn):
        now = _resolve_now(now_utc)
        claim = _read_claim(conn, key)
        if claim is None:
            raise GovernanceError("unknown_launch_id", f"no launch claim {key!r}")
        problem = None
        if claim.claim_status == "pending":
            problem = _goal_fence_problem(conn, claim) or _worker_conflict_problem(conn, claim, now)
        if problem is not None:
            refusal = GovernanceError(*problem)
            conn.execute(
                "UPDATE launch_claims SET claim_status = 'refused' WHERE launch_id = ? AND claim_status = 'pending'",
                (key,),
            )
            _append_event(conn, key, "refused", actor=_text(actor) or None, reason=f"{problem[0]}: {problem[1]}"[:500], now=now)
    if refusal is not None:
        raise refusal
    return claim


def authorize_direct_launch(
    conn: sqlite3.Connection,
    *,
    project: str,
    task_id: str,
    attempt_id: int,
    contract_fingerprint: str,
    role: str,
    executor: str,
    claimed_by: str,
    issued_task_state: str | None = None,
    contract_fingerprint_fn: Callable[[], str | None] | None = None,
    stop_check: Callable[[LaunchClaim], str | None] | None = None,
    policy_version: str = LAUNCH_POLICY_VERSION,
    live_worker_check: bool = True,
    now_utc: Clock = None,
) -> LaunchClaim:
    """The final launch authorization of a direct launch, called immediately before it spawns.

    issue -> claim -> consume, each inside its own BEGIN IMMEDIATE transaction, every step
    re-reading the live goal stop/version fence and (for a worker) the second-worker conflict.
    A `goal stop` committed before the consume refuses fail-closed (an audited refused claim,
    zero processes); a stop committed after it finds the launch already visible as `claimed`
    (uncertain) and later `confirmed` (live). Returns the consumed, still `claimed` claim: the
    caller confirms it once the process started, or records its outcome.
    """
    claim = issue_and_claim_launch(
        conn, project=project, task_id=task_id, attempt_id=attempt_id, contract_fingerprint=contract_fingerprint,
        role=role, executor=executor, claimed_by=claimed_by, issued_task_state=issued_task_state,
        contract_fingerprint_fn=contract_fingerprint_fn, stop_check=stop_check, policy_version=policy_version,
        live_worker_check=live_worker_check, now_utc=now_utc,
    )
    try:
        return consume_launch_claim(
            conn, claim.launch_id, expected={"role": _text(role), "executor": _text(executor)}, actor=claimed_by,
            contract_fingerprint_fn=contract_fingerprint_fn, stop_check=stop_check,
            live_worker_check=live_worker_check, now_utc=now_utc,
        )
    except GovernanceError as refused:
        try:
            record_launch_outcome(conn, claim.launch_id, "refused", f"{refused.code}: {refused.detail}", actor=claimed_by)
        except GovernanceError:
            pass
        raise


def scoped_round_authority_check(
    conn: sqlite3.Connection,
    *,
    project: str,
    task_id: str,
    attempt_id: int,
    requested_round: int,
    approved_base_cap: int,
    requested_max_rounds: int | None,
    auth_id: str | None,
) -> Callable[[datetime], ScopedRoundDecision]:
    """A claim-time re-check of one scoped round decision against the live grant row.

    Runs on the owning connection inside the claim's BEGIN IMMEDIATE transaction with the
    post-lock clock, immediately before the primary or a fallback reviewer launch is claimed.
    """

    def check(now: datetime) -> ScopedRoundDecision:
        return decide_scoped_round_limit(
            project=project, task_id=task_id, attempt_id=attempt_id, requested_round=requested_round,
            approved_base_cap=approved_base_cap, requested_max_rounds=requested_max_rounds, auth_id=auth_id,
            conn=conn, now_utc=now,
        )

    return check


# --------------------------------------------------------------------------- review admission

REVIEW_ADMISSION_LOCK_TTL_SEC = 1800.0
_LOCK_OWNER_PREFIX = "rl1"

# Owner tokens of review-admission locks whose request is still running in THIS process.
# A token leaves the set when its request finishes (release), even when the row delete
# failed, so a long-lived process (the MCP server) can reclaim its own abandoned row.
_ACTIVE_LOCK_OWNERS: set[str] = set()
_ACTIVE_LOCK_OWNERS_GUARD = threading.Lock()


def _new_lock_owner() -> str:
    """An owner token that carries the holder's host and pid, so its liveness can be checked."""
    return "|".join((_LOCK_OWNER_PREFIX, socket.gethostname(), str(os.getpid()), uuid.uuid4().hex))


def _activate_lock_owner(owner: str) -> None:
    with _ACTIVE_LOCK_OWNERS_GUARD:
        _ACTIVE_LOCK_OWNERS.add(owner)


def _deactivate_lock_owner(owner: str) -> None:
    with _ACTIVE_LOCK_OWNERS_GUARD:
        _ACTIVE_LOCK_OWNERS.discard(owner)


def lock_owner_is_active_here(owner: str) -> bool:
    """True when `owner` is a lock token of a request still running in this process."""
    with _ACTIVE_LOCK_OWNERS_GUARD:
        return owner in _ACTIVE_LOCK_OWNERS


def _owned_by_this_process(owner: str) -> bool:
    parts = str(owner or "").split("|")
    return (len(parts) == 4 and parts[0] == _LOCK_OWNER_PREFIX and parts[1] == socket.gethostname()
            and parts[2] == str(os.getpid()))


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # e.g. PermissionError: the process exists under another user
        return True
    return True


def lock_owner_is_live(owner: str) -> bool:
    """True when the owner token names a process on this host that is still running.

    Legacy tokens (no host/pid) and tokens from another host cannot be checked here: they are
    treated as abandoned once their lease (the TTL) has expired.
    """
    parts = str(owner or "").split("|")
    if len(parts) != 4 or parts[0] != _LOCK_OWNER_PREFIX or parts[1] != socket.gethostname():
        return False
    try:
        pid = int(parts[2])
    except ValueError:
        return False
    return _pid_alive(pid)


def acquire_review_admission_lock(
    conn: sqlite3.Connection, project: str, task_id: str, *, ttl_sec: float = REVIEW_ADMISSION_LOCK_TTL_SEC,
) -> str:
    """Atomically take the one review-admission lock for (project, task); returns its owner token.

    CLI `review` and MCP `pitloop_gate` share this row (`mcp_review_locks`), taken inside
    BEGIN IMMEDIATE before any round is read, so a second concurrent invocation is refused
    (`review_in_progress`) before it can validate a grant or start a critic. The owner token
    records the holder's host and pid. An existing lock is replaced only when its lease
    (`ttl_sec` since it was taken) expired AND its holder is not a live process on this host:
    a long review (a timeout above the lease, or a primary plus a fallback) keeps its lock for
    as long as its process lives; only a crashed holder's lock is reclaimed. A row owned by
    this process is judged by its request instead: in flight, it is never stolen (whatever its
    age); finished (its release failed), it is reclaimed at once. Use a dedicated connection.
    """
    owner = _new_lock_owner()
    # Active before the row can be seen by anyone: a concurrent acquirer in this process must
    # never mistake the in-flight insert for an abandoned row.
    _activate_lock_owner(owner)

    def in_progress() -> GovernanceError:
        return GovernanceError(
            "review_in_progress",
            f"A gate, review or dispatch for {project}/{task_id} is already in progress; wait for it to finish.",
        )

    try:
        conn.execute(REVIEW_ADMISSION_LOCK_DDL)
        conn.commit()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            existing = conn.execute(
                "SELECT owner, claimed_at FROM mcp_review_locks WHERE project = ? AND task_id = ?",
                (project, task_id),
            ).fetchone()
            if existing is not None:
                holder, claimed_at = existing[0], float(existing[1] or 0.0)
                if _owned_by_this_process(holder):
                    # This process holds it: protected while its request still runs (no lease
                    # limit); once that request finished (its release failed), it is abandoned.
                    if lock_owner_is_active_here(holder):
                        raise in_progress()
                elif claimed_at >= now - float(ttl_sec) or lock_owner_is_live(holder):
                    raise in_progress()
                # An abandoned row: a finished request of this process, or an expired lease
                # whose holder is gone (a crashed owner).
                conn.execute(
                    "DELETE FROM mcp_review_locks WHERE project = ? AND task_id = ? AND owner = ?",
                    (project, task_id, holder),
                )
            conn.execute(
                "INSERT INTO mcp_review_locks (project, task_id, owner, claimed_at) VALUES (?, ?, ?, ?)",
                (project, task_id, owner, now),
            )
    except GovernanceError:
        _deactivate_lock_owner(owner)
        raise
    except sqlite3.IntegrityError:
        _deactivate_lock_owner(owner)
        raise in_progress() from None
    except sqlite3.Error as error:
        _deactivate_lock_owner(owner)
        raise GovernanceError("review_lock_failed", f"{type(error).__name__}: {error}") from error
    except BaseException:
        _deactivate_lock_owner(owner)
        raise
    return owner


def is_review_admission_lock_held(conn: sqlite3.Connection, project: str, task_id: str, owner: str) -> bool:
    """True iff `owner` still holds the admission row for (project, task).

    An amendment revokes the row; a revoked holder must fail closed rather than adopt the
    amended contract. Any read failure is treated as "not held" (fail closed).
    """
    try:
        row = conn.execute(
            "SELECT 1 FROM mcp_review_locks WHERE project = ? AND task_id = ? AND owner = ?",
            (project, task_id, owner),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _delete_review_lock_row(conn: sqlite3.Connection, project: str, task_id: str, owner: str) -> None:
    with conn:
        conn.execute(
            "DELETE FROM mcp_review_locks WHERE project = ? AND task_id = ? AND owner = ?",
            (project, task_id, owner),
        )


def release_review_admission_lock(conn: sqlite3.Connection, project: str, task_id: str, owner: str) -> None:
    """Release a lock this owner holds (never another owner's).

    The request is finished either way: its token stops being active in this process even
    when the row delete fails (for example `database is locked`), so the left-over row is
    reclaimable by the next request without restarting a long-lived process.
    """
    try:
        _delete_review_lock_row(conn, project, task_id, owner)
    finally:
        _deactivate_lock_owner(owner)
