"""Durable planner questions of the unattended loop: store, answer guard and inbox delivery.

Every row carries its full scope (project, repo_root, goal_id, wave_branch, task_id), so a ruling
never leaks into another repository, goal, wave or task. Every write runs in one `BEGIN IMMEDIATE`
transaction and reads the clock after it holds the write lock. Timestamps are stored as UTC with
second precision, so SQLite compares them correctly as text.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import sqlite3
import time
from typing import Any, Callable, Iterator, Mapping
import uuid

from .config import SettingConflictError, resolve_setting
from .delegate_jobs import DeliveryRefused, PlannerInbox, named_inbox_recipient
from .schema import (
    LOOP_QUESTIONS_DDL, OcxConfig, assert_database_not_retired, ddl_transaction, execute_ddl_script,
    schema_is_current,
)

QUESTION_KINDS = ("critic_ask", "goal_repair")
QUESTION_STATUSES = ("pending", "answered", "expired", "cancelled")
# Launch roles that must never rule on a question: they are the parties the ruling governs.
REFUSED_ANSWER_ROLES = frozenset({"executor", "critic", "delegate"})

_COLUMNS = (
    "question_id", "run_id", "project", "repo_root", "goal_id", "wave_branch", "task_id", "round_num",
    "kind", "recipient_planner", "question_json", "status", "answer_text", "answered_by",
    "answer_provenance_json", "created_at", "expires_at", "answered_at",
)
_SUMMARY_KEYS = ("summary", "question", "title", "message")
_SUMMARY_CHARS = 300


class QuestionRefused(ValueError):
    """An answer was refused; `reason` is a stable machine-readable code."""

    def __init__(self, reason: str, detail: str):
        super().__init__(f"{reason}: {detail}")
        self.reason = reason


def ensure_loop_questions_table(conn: sqlite3.Connection) -> None:
    """Create the table and its indexes on a fresh or older database; idempotent, never commits a caller."""
    if schema_is_current(conn, LOOP_QUESTIONS_DDL):
        assert_database_not_retired(conn)
        return
    with ddl_transaction(conn):
        execute_ddl_script(conn, LOOP_QUESTIONS_DDL)


@contextmanager
def _immediate(conn: sqlite3.Connection) -> Iterator[None]:
    """One BEGIN IMMEDIATE transaction; SQLite refuses it inside an open caller transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


@contextmanager
def _write_tx(conn: sqlite3.Connection) -> Iterator[None]:
    """Like `_immediate`, but join a transaction that the caller already holds."""
    if conn.in_transaction:
        yield
        return
    with _immediate(conn):
        yield


def _timestamp(value: str | None = None) -> str:
    """Canonical UTC form of one ISO timestamp (default: now); a time without a zone is refused."""
    if value is None:
        moment = datetime.now(timezone.utc)
    else:
        try:
            moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except (AttributeError, ValueError) as error:
            raise ValueError(f"invalid ISO timestamp: {value!r}") from error
        if moment.tzinfo is None:
            raise ValueError(f"timestamp has no time zone: {value!r}")
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _enum(value: Any, allowed: tuple[str, ...], label: str) -> str:
    if value not in allowed:
        raise ValueError(f"invalid question {label} {value!r}; expected one of {', '.join(allowed)}")
    return value


def _canonical_repo(repo_root: str | Path) -> str:
    _text(str(repo_root), "repo_root")
    return str(Path(repo_root).expanduser().resolve())


def _select(conn: sqlite3.Connection, tail: str = "", parameters: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cursor = conn.cursor()
    cursor.row_factory = None  # plain tuples, whatever the caller's row_factory
    rows = cursor.execute(f"SELECT {', '.join(_COLUMNS)} FROM loop_questions {tail}", parameters).fetchall()
    return [dict(zip(_COLUMNS, row)) for row in rows]


def create_question(
    conn: sqlite3.Connection, *, run_id: str, project: str, repo_root: str | Path, goal_id: str,
    wave_branch: str, task_id: str, round_num: int, kind: str, recipient_planner: str,
    question: Mapping[str, Any], expires_at: str, status: str = "pending",
    question_id: str | None = None, now_iso: str | None = None,
) -> dict[str, Any]:
    """Store one pending question and return its row. An existing `question_id` is never replaced."""
    _enum(kind, QUESTION_KINDS, "kind")
    if status != "pending":
        raise ValueError(f"a new question must be pending, not {status!r}")
    if type(round_num) is not int or round_num < 0:
        raise ValueError("round_num must be a non-negative integer")
    if not isinstance(question, Mapping) or not question:
        raise ValueError("question must be a non-empty object")
    row: dict[str, Any] = {
        "question_id": f"q-{uuid.uuid4().hex[:16]}" if question_id is None else _text(question_id, "question_id"),
        "run_id": _text(run_id, "run_id"),
        "project": _text(project, "project"),
        "repo_root": _canonical_repo(repo_root),
        "goal_id": _text(goal_id, "goal_id"),
        "wave_branch": _text(wave_branch, "wave_branch"),
        "task_id": _text(task_id, "task_id"),
        "round_num": round_num,
        "kind": kind,
        "recipient_planner": _text(recipient_planner, "recipient_planner"),
        "question_json": json.dumps(dict(question), sort_keys=True, ensure_ascii=False, allow_nan=False),
        "status": status,
        "expires_at": _timestamp(_text(expires_at, "expires_at")),
    }
    ensure_loop_questions_table(conn)
    with _write_tx(conn):
        row["created_at"] = _timestamp(now_iso)
        if row["expires_at"] <= row["created_at"]:
            raise ValueError("expires_at must be later than the creation time")
        conn.execute(
            f"INSERT INTO loop_questions ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )
    return {name: row.get(name) for name in _COLUMNS}


def get_question(conn: sqlite3.Connection, question_id: str) -> dict[str, Any] | None:
    ensure_loop_questions_table(conn)
    rows = _select(conn, "WHERE question_id = ?", (question_id,))
    return rows[0] if rows else None


def list_questions(
    conn: sqlite3.Connection, *, goal_id: str | None = None, run_id: str | None = None,
    task_id: str | None = None, status: str | None = None, project: str | None = None,
    repo_root: str | Path | None = None, wave_branch: str | None = None, limit: int | None = 100,
) -> list[dict[str, Any]]:
    """Questions that match every given filter, oldest first; `limit=None` returns all of them."""
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("limit must be a positive integer")
    filters = {
        "goal_id": goal_id, "run_id": run_id, "task_id": task_id,
        "status": None if status is None else _enum(status, QUESTION_STATUSES, "status"),
        "project": project, "repo_root": None if repo_root is None else _canonical_repo(repo_root),
        "wave_branch": wave_branch,
    }
    used = {name: value for name, value in filters.items() if value is not None}
    where = f"WHERE {' AND '.join(f'{name} = ?' for name in used)} " if used else ""
    ensure_loop_questions_table(conn)
    return _select(conn, f"{where}ORDER BY created_at, question_id LIMIT ?",
                   (*used.values(), -1 if limit is None else limit))


def list_answered_rulings(
    conn: sqlite3.Connection, *, project: str, repo_root: str | Path, goal_id: str, wave_branch: str,
    task_id: str,
) -> list[dict[str, Any]]:
    """Every answered question of exactly this scope, in answer order."""
    ensure_loop_questions_table(conn)
    return _select(
        conn,
        "WHERE project = ? AND repo_root = ? AND goal_id = ? AND wave_branch = ? AND task_id = ? "
        "AND status = 'answered' ORDER BY answered_at, question_id",
        (project, _canonical_repo(repo_root), goal_id, wave_branch, task_id),
    )


def question_overdue(question: Mapping[str, Any], *, now_iso: str | None = None) -> bool:
    """True for a pending question whose deadline has passed but that nothing has expired yet."""
    return question["status"] == "pending" and _timestamp(now_iso) >= question["expires_at"]


def _settle(conn: sqlite3.Connection, status: str, where: str, parameters: tuple[Any, ...]) -> list[str]:
    """Move matching pending questions to `status` inside the caller's write transaction."""
    ids = [row["question_id"] for row in _select(
        conn, f"WHERE status = 'pending' AND {where} ORDER BY created_at, question_id", parameters)]
    conn.executemany("UPDATE loop_questions SET status = ? WHERE question_id = ?", [(status, i) for i in ids])
    return ids


def expire_due_questions(conn: sqlite3.Connection, *, now_iso: str | None = None) -> list[str]:
    """Expire every pending question whose deadline has passed; return the IDs this call expired.

    A late `answer_question` also expires its question, so read `status` to learn whether a question
    has expired. Do not infer it from this list alone.
    """
    ensure_loop_questions_table(conn)
    with _write_tx(conn):
        return _settle(conn, "expired", "expires_at <= ?", (_timestamp(now_iso),))


def cancel_pending_questions(conn: sqlite3.Connection, *, run_id: str, now_iso: str | None = None) -> list[str]:
    """Cancel the open questions of one run; return the cancelled IDs. One already past its deadline expires."""
    ensure_loop_questions_table(conn)
    with _write_tx(conn):
        _settle(conn, "expired", "run_id = ? AND expires_at <= ?", (run_id, _timestamp(now_iso)))
        return _settle(conn, "cancelled", "run_id = ?", (run_id,))


def _answer_role(env: Mapping[str, str] | None) -> str:
    """The launch role of this process ("unset" when none); a role that may not answer is refused."""
    try:
        role = resolve_setting("ROLE", env=env, warn=False)
    except SettingConflictError as conflict:
        raise QuestionRefused("role_conflict", str(conflict)) from conflict
    if role and role.lower() in REFUSED_ANSWER_ROLES:
        raise QuestionRefused("role_refused", f"launch role {role.lower()!r} may not answer a planner question")
    return role or "unset"


def answer_question(
    conn: sqlite3.Connection, question_id: str, answer_text: str, *, actor: str | None = None,
    override_actor: bool = False, env: Mapping[str, str] | None = None, now_iso: str | None = None,
) -> dict[str, Any]:
    """Record the planner's answer once, with provenance; every doubt raises `QuestionRefused`.

    `actor` is never inferred. It must equal the question's `recipient_planner` unless
    `override_actor` is True, which is recorded. An answer at or after `expires_at` marks the
    question expired and is refused.
    """
    role = _answer_role(env)
    if not isinstance(actor, str) or not actor.strip():
        raise QuestionRefused("actor_required", "name the answering planner with --actor")
    if not isinstance(answer_text, str) or not answer_text.strip():
        raise QuestionRefused("blank_answer", "the answer has no text")
    ensure_loop_questions_table(conn)
    with _immediate(conn):
        now = _timestamp(now_iso)
        rows = _select(conn, "WHERE question_id = ?", (question_id,))
        if not rows:
            raise QuestionRefused("question_not_found", f"no question {question_id!r}")
        question = rows[0]
        recipient = question["recipient_planner"]
        if actor != recipient and override_actor is not True:
            raise QuestionRefused(
                "actor_mismatch",
                f"question {question_id} is addressed to {recipient!r}, not {actor!r}; "
                "--override-actor records a deliberate override",
            )
        if question["status"] != "pending":
            raise QuestionRefused("question_not_pending", f"question {question_id} is {question['status']}")
        expired = now >= question["expires_at"]
        if expired:
            changes: dict[str, Any] = {"status": "expired"}
        else:
            changes = {
                "status": "answered", "answer_text": answer_text, "answered_by": actor, "answered_at": now,
                "answer_provenance_json": json.dumps({
                    "pid": os.getpid(), "role": role, "actor": actor, "override_actor": bool(override_actor),
                    "recipient_planner": recipient, "ts": now,
                }, sort_keys=True, ensure_ascii=False),
            }
        conn.execute(
            f"UPDATE loop_questions SET {', '.join(f'{name} = ?' for name in changes)} WHERE question_id = ?",
            (*changes.values(), question_id),
        )
    # Raised after the commit, so the expired status is kept.
    if expired:
        raise QuestionRefused("question_expired", f"question {question_id} expired at {question['expires_at']}")
    return question | changes


def question_summary(question: Mapping[str, Any]) -> str:
    """One printable line about a stored question; reviewer text can add no lines or control codes."""
    payload = json.loads(question["question_json"])
    text = next((payload[key] for key in _SUMMARY_KEYS
                 if isinstance(payload.get(key), str) and payload[key].strip()), question["question_json"])
    line = " ".join("".join(char if char.isprintable() else " " for char in text).split())
    return line if len(line) <= _SUMMARY_CHARS else line[: _SUMMARY_CHARS - 3] + "..."


def deliver_question_to_planner(
    conn: sqlite3.Connection, question_id: str, *, profile: str | None = None,
    config: OcxConfig | None = None, env: Mapping[str, str] | None = None,
    now_fn: Callable[[], float] = time.time,
) -> tuple[bool, dict[str, Any] | str]:
    """Queue one pending question in its planner's named inbox: (True, receipt) or (False, reason).

    A refusal returns at once, so the loop can park the task and never waits for a message that was
    not queued. A repeated call for the same question is a no-op that returns the same delivery.
    """
    question = get_question(conn, question_id)
    if question is None:
        return False, "question_not_found"
    if question["status"] != "pending":
        return False, "question_not_pending"
    ttl_sec = datetime.fromisoformat(question["expires_at"].replace("Z", "+00:00")).timestamp() - now_fn()
    if ttl_sec <= 0:
        return False, "question_expired"
    recipient = question["recipient_planner"]
    message = "\n".join((
        f"Loop question {question_id} ({question['kind']}) needs your ruling before {question['expires_at']}.",
        f"Project: {question['project']} | goal: {question['goal_id']} | task: {question['task_id']} "
        f"| round: {question['round_num']}",
        f"Question: {question_summary(question)}",
        f'Answer: pitloop loop answer {shlex.quote(question_id)} --actor {shlex.quote(recipient)} "..."',
    ))
    try:
        # The named address fixes project="inbox"; the real project is in the message.
        receipt = PlannerInbox(conn, profile=profile, config=config, now_fn=now_fn).enqueue(
            **named_inbox_recipient(recipient), allow_named_inbox=True, priority="decision",
            event_id=f"loop-question:{question_id}", request_id=question_id, logical_request_key=question_id,
            task_id=question["task_id"], message=message, ttl_sec=ttl_sec, env=env,
        )
    except DeliveryRefused as refused:
        return False, refused.reason
    except ValueError as error:
        return False, str(error)
    return True, receipt
