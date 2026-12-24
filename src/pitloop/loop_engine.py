"""Unattended wave loop engine with fail-closed envelopes and SQLite circuit breakers."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
import functools
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import posixpath
import re
import sqlite3
import stat
import subprocess
import sys
import time
import tomllib
from typing import Any
import uuid

from .dag import _task_walls_overlap
from .harnesses import build_registry, resolve_harness_spec, resolve_model_for_harness
from .goal_verifier import (
    GOAL_VERIFICATION_OUTCOMES, GoalCheckError, GoalCheckSpec, parse_goal_checks, run_capability_probe,
)
from .failover_cooldown import (
    DEFAULT_FAILOVER_COOLDOWN_SEC,
    cooldown_family_for_harness,
    earliest_cooldown_expiry,
    load_active_cooldowns,
    record_quota_cooldown,
    select_healthy_failover,
)
from .loop_questions import (
    QuestionRefused, cancel_pending_questions, create_question, deliver_question_to_planner, expire_due_questions,
    get_question, list_answered_rulings, parse_goal_repair_spec, question_overdue, question_summary,
)
from .schema import (
    LEDGER_TABLES_DDL, LOOP_GOAL_REPAIRS_DDL, LOOP_RESTART_DDL, apply_ledger_pragmas, assert_database_not_retired,
    ddl_transaction, execute_ddl_script, schema_is_current,
)
from .verifier import redact_secret


def _accepts_candidate(fn: Callable[..., Any]) -> bool:
    """True when a callback takes the verified candidate (legacy callbacks keep their old call)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "candidate" in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def _verified_candidate(verify_result: dict[str, Any]) -> dict[str, Any] | None:
    """The exact commit, attempt, and contract that Stage 1 verified, when the callback says."""
    sha = str(verify_result.get("candidate_sha") or "").strip()
    if not sha:
        return None
    return {
        "candidate_sha": sha,
        "attempt_id": verify_result.get("attempt_id"),
        "contract_fingerprint": verify_result.get("contract_fingerprint"),
    }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

NEVER_AUTONOMOUS_ACTIONS = frozenset({
    "merge_to_main",
    "deploy_prod",
    "new_spend",
    "credentials",
    "external_comms",
    "security_boundary",
})

FORBIDDEN_WAVE_BRANCHES = frozenset({
    "main",
    "master",
    "prod",
    "production",
    "release",
})

DEFAULT_WALL_CLOCK_SEC = 6 * 3600.0
DEFAULT_MAX_FIX_ROUNDS = 2
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3
SLEEP_GAP_THRESHOLD_SEC = 300.0
DEFAULT_QUESTION_TIMEOUT_SEC = 1800.0
# Reviewer questions one task may get answered, over every run of its goal, before a human takes over.
MAX_QA_ROUNDS_PER_TASK = 2
DEFAULT_QUESTION_POLL_SEC = 5.0
# Far below SLEEP_GAP_THRESHOLD_SEC, so waiting for an answer always counts as active wall-clock time.
MAX_QUESTION_POLL_SEC = 60.0
LAUNCH_FAILURE_DEDUP_SEC = 10.0
MAX_TASK_GOAL_CHARS = 600

_QUOTA_RE = re.compile(
    r"(?<!\d)429(?!\d)|rate[\s_-]*limit|quota\s+exceeded|too\s+many\s+requests|usage\s+limit",
    re.IGNORECASE,
)
_AUTH_RE = re.compile(
    r"(?<!\d)(?:401|403)(?!\d)|unauthorized|not\s+logged\s+in|invalid[\s_-]+api[\s_-]+key|"
    r"sign[\s_-]*in|login\s+required|authentication\s+failed|token\s+expired",
    re.IGNORECASE,
)
_PERMISSION_RE = re.compile(
    r"permission\s+denied|approval\s+required|interactive\s+prompt|"
    r"requires\s+approval|awaiting\s+approval",
    re.IGNORECASE,
)
_TIMEOUT_RE = re.compile(r"timed?\s*out|timeout\s+expired", re.IGNORECASE)

_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:z|[+-]\d{2}:?\d{2})?",
    re.IGNORECASE,
)
_HMS_TS_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b")
_TMP_PATH_RE = re.compile(
    r"(?:/private)?/(?:tmp|var/folders)/[^\s'\",;:)\]]+",
    re.IGNORECASE,
)
_HEX_PREFIX_RE = re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE)
_SHA_RE = re.compile(r"\b[0-9a-f]{7,64}\b", re.IGNORECASE)
_LINE_WORD_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_COLON_LINE_RE = re.compile(r":\d+(?::\d+)?\b")
_PID_RE = re.compile(r"\bpid[=:\s]+\d+\b", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


class EnvelopeValidationError(ValueError):
    """Raised when a goal envelope violates unattended safety or graph invariants."""


class LoopBreakerTripped(RuntimeError):
    """Raised when a circuit breaker trips and requires intervention or reset."""

    def __init__(
        self,
        message: str,
        *,
        breaker_kind: str | None = None,
        scope_key: str | None = None,
    ) -> None:
        super().__init__(message)
        self.breaker_kind = breaker_kind
        self.scope_key = scope_key


# --- goal.toml contract keys (strict: an unknown key is a typo that would silently drop a rule) ---

_GOAL_IDENTITY_KEYS = frozenset({
    "goal_id", "id", "title", "project", "repo_root", "repo", "wave_branch", "owner_planner",
})
_GOAL_LIMIT_KEYS = frozenset({
    "spend_cap_usd", "wall_clock_hours", "wall_clock_sec", "max_fix_rounds", "max_consecutive_failures",
    "isolation", "critic_profile", "failover_executors", "worker_watchdog_sec", "max_session_pct",
    "max_weekly_pct", "hook_paths", "question_timeout_sec", "agents_cap_usd", "driver_cap_usd",
    "max_goal_repair_rounds",
})
_GOAL_PICK_KEYS = _GOAL_IDENTITY_KEYS | _GOAL_LIMIT_KEYS
_GOAL_SECTION_KEYS: dict[str, frozenset[str]] = {
    "goal": _GOAL_PICK_KEYS | {"result", "result_summary"},
    "limits": _GOAL_LIMIT_KEYS,
    "executors": frozenset({"allowed", "allowed_executors", "allowed_models", "models", "require_explicit_model"}),
    "reviewers": frozenset({"allowed", "allowed_reviewers", "allowed_models", "models"}),
    "result": frozenset({"summary", "description"}),
}
_GOAL_ARRAY_KEYS: dict[str, frozenset[str]] = {
    "checks": frozenset({
        "id", "name", "cmd", "command", "timeout_sec", "capabilities", "requires", "probe_cmd", "description",
    }),
    "tasks": frozenset({
        "task_id", "id", "goal", "allowed_paths", "allow", "acceptance_cmd", "acceptance", "depends_on",
        "tier", "fast_acceptance_cmd", "fast_acceptance", "executor", "model",
    }),
}
_GOAL_ROOT_KEYS = _GOAL_PICK_KEYS | {"goal", "limits", "tasks", "reviewers", "executors", "checks", "result"}
# Declared but not enforced yet: `loop start --execute` refuses them instead of ignoring them.
# Nothing is deferred now: `goal watch` enforces the spend caps, the goal gate [[checks]] and result.
_DEFERRED_GOAL_KEYS: tuple[str, ...] = ()


@dataclass(frozen=True)
class GoalFile:
    """One read of a goal.toml: the parsed tables and the hash of exactly those bytes."""

    path: Path
    raw: dict[str, Any]
    spec_sha256: str


def _validate_goal_keys(raw: Mapping[str, Any]) -> None:
    problems: list[str] = []

    def _unknown(label: str, table: Mapping[str, Any], allowed: frozenset[str]) -> None:
        extra = sorted(set(table) - allowed)
        if extra:
            problems.append(f"{label}: {', '.join(extra)}")

    _unknown("root", raw, _GOAL_ROOT_KEYS)
    for name, allowed in _GOAL_SECTION_KEYS.items():
        if name not in raw:
            continue
        section = raw[name]
        if isinstance(section, dict):
            _unknown(f"[{name}]", section, allowed)
        elif name != "result":  # a top-level `result` may also be a plain string
            problems.append(f"[{name}] must be a table")
    for name, allowed in _GOAL_ARRAY_KEYS.items():
        if name not in raw:
            continue
        entries = raw[name]
        if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
            problems.append(f"[[{name}]] must be an array of tables")
            continue
        for item in entries:
            _unknown(f"[[{name}]]", item, allowed)
    if problems:
        raise EnvelopeValidationError(f"goal.toml has unknown or invalid keys: {'; '.join(problems)}")


def read_goal_file(path: Path) -> GoalFile:
    """Read a goal.toml ONCE, so the hash and the parsed rules can never come from different bytes."""
    path = Path(path)
    raw_bytes = path.read_bytes()
    try:
        raw = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise EnvelopeValidationError(f"Cannot parse goal file {path}: {error}") from error
    _validate_goal_keys(raw)
    return GoalFile(path=path, raw=raw, spec_sha256=hashlib.sha256(raw_bytes).hexdigest())


def _parse_policy_section(raw: Mapping[str, Any], section: str, list_key: str) -> dict[str, Any] | None:
    """[executors] / [reviewers] as {list_key: [...], "models": [...]}; an undeclared key is left out."""
    table = raw.get(section) or {}
    policy: dict[str, Any] = {}
    for target, aliases in ((list_key, ("allowed", f"allowed_{list_key}")), ("models", ("allowed_models", "models"))):
        declared = [key for key in aliases if key in table]
        if len(declared) > 1:
            raise EnvelopeValidationError(f"[{section}] declares both {' and '.join(declared)}; keep one")
        if not declared:
            continue
        value = table[declared[0]]
        if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
            raise EnvelopeValidationError(
                f"[{section}] {declared[0]} must be a list of non-empty strings, got {value!r}"
            )
        # An empty list is kept: it allows nothing, so every launch under it is refused.
        policy[target] = [item.strip() for item in value]
    if "require_explicit_model" in table:
        flag = table["require_explicit_model"]
        if not isinstance(flag, bool):
            raise EnvelopeValidationError(f"[{section}] require_explicit_model must be true or false, got {flag!r}")
        if flag:
            policy["require_explicit_model"] = True
    return policy or None


def _declared_deferred_fields(raw: Mapping[str, Any]) -> tuple[str, ...]:
    sections = [raw.get("goal") or {}, raw.get("limits") or {}, raw]
    return tuple(
        key for key in _DEFERRED_GOAL_KEYS
        if any(section.get(key) not in (None, "") for section in sections)
    )


def _goal_result_text(raw: Mapping[str, Any]) -> str:
    """The declared result of a goal: a string, or a table with summary or description; "" when absent."""
    goal_section = raw.get("goal") or {}
    for label, value in (
        ("[goal].result_summary", goal_section.get("result_summary")),
        ("[goal].result", goal_section.get("result")), ("result", raw.get("result")),
    ):
        if value in (None, "", {}, []):
            continue
        text = (value.get("summary") or value.get("description")) if isinstance(value, Mapping) else value
        if not isinstance(text, str) or not text.strip():
            # Never dropped in silence: a declared result turns the final goal gate on.
            raise EnvelopeValidationError(
                f"{label} must be a non-empty string or a table with a summary or description, got {value!r}"
            )
        return text.strip()
    return ""


# --- executor / model / reviewer policy (one rule for every spawn path) ---


def _harness_identity(name: str, registry: Mapping[str, Any]) -> tuple[str, str | None]:
    """(canonical harness, pinned alias model) for a name; an unregistered name is itself."""
    try:
        spec, alias_model = resolve_harness_spec(name, registry=registry)
    except ValueError:
        return str(name).strip().lower(), None
    return spec.name, alias_model


def _load_policy(goal_policy: Any) -> Any:
    if isinstance(goal_policy, (str, bytes)):
        try:
            return json.loads(goal_policy)
        except ValueError:
            return False  # unreadable: never "no policy"
    return goal_policy


def _policy_violation(
    goal_policy: Any, list_key: str, label: str, harness: str, resolved_model: str | None,
    *, model_sent: bool, custom: Mapping[str, Any] | None,
) -> str | None:
    """None when the launch is allowed. Absent (None) is unconstrained; anything unclear refuses."""
    if goal_policy is None:
        return None
    policy = _load_policy(goal_policy)
    if not isinstance(policy, Mapping) or not policy or set(policy) - {list_key, "models", "require_explicit_model"}:
        return f"the stored allowed_{list_key} policy is malformed"
    for key, name in ((list_key, f"allowed_{list_key}"), ("models", "allowed_models")):
        if key in policy and not (
            isinstance(policy[key], (list, tuple)) and policy[key]
            and all(isinstance(item, str) and item.strip() for item in policy[key])
        ):
            return f"{name} is empty or malformed, so no {label} is allowed"
    if not isinstance(policy.get("require_explicit_model", False), bool):
        return f"the stored allowed_{list_key} policy is malformed"
    registry = build_registry(custom)
    canonical = _harness_identity(harness, registry)[0]
    model = (resolved_model or "").strip()

    def _expand(value: str) -> str:
        try:
            return resolve_model_for_harness(canonical, value, custom=custom).lower()
        except ValueError:
            return value.strip().lower()

    if list_key in policy:
        permitted = False
        for entry in policy[list_key]:
            name, pinned = _harness_identity(entry, registry)
            if name == canonical and (pinned is None or (model and _expand(pinned) == _expand(model))):
                permitted = True
        if not permitted:
            return f"{label} {canonical!r} is not in allowed_{list_key} ({', '.join(policy[list_key])})"
    if "models" not in policy and not policy.get("require_explicit_model"):
        return None
    if not model or model.lower() in ("auto", "unknown") or not model_sent:
        sent_note = "" if model_sent else ", not sent to the CLI"
        return (
            f"the {label} model of {canonical!r} cannot be proven (resolved={resolved_model!r}{sent_note}) "
            "and the goal restricts models"
        )
    if "models" in policy and _expand(model) not in {_expand(item) for item in policy["models"]}:
        return f"{label} model {model!r} on {canonical!r} is not in allowed_models ({', '.join(policy['models'])})"
    return None


def check_goal_executor_policy(
    goal_policy: Any, executor: str, resolved_model: str | None,
    *, model_sent: bool = True, custom_harnesses: Mapping[str, Any] | None = None,
) -> str | None:
    """Why this (executor, resolved model) may not launch under the goal, or None when it may.

    `goal_policy` is a parsed envelope policy or the stored allowed_executors_json text.
    """
    return _policy_violation(
        goal_policy, "executors", "executor", executor, resolved_model,
        model_sent=model_sent, custom=custom_harnesses,
    )


def check_goal_reviewer_policy(
    goal_policy: Any, reviewer: str, resolved_model: str | None,
    *, model_sent: bool = True, custom_harnesses: Mapping[str, Any] | None = None,
) -> str | None:
    """The same rule for the Stage 2 reviewer, against allowed_reviewers."""
    return _policy_violation(
        goal_policy, "reviewers", "reviewer", reviewer, resolved_model,
        model_sent=model_sent, custom=custom_harnesses,
    )


def combine_goal_policies(policies: Sequence[Any], list_key: str) -> Any:
    """One policy that allows only what every given policy allows; None when there is none.

    A malformed policy is returned as it is, so the policy check refuses everything under it.
    """
    combined: dict[str, Any] = {}
    for raw in policies:
        if raw is None:
            continue
        policy = _load_policy(raw)
        if not isinstance(policy, Mapping) or not policy or not all(
            isinstance(policy[key], (list, tuple)) and policy[key]
            and all(isinstance(item, str) and item.strip() for item in policy[key])
            for key in (list_key, "models") if key in policy
        ):
            return raw
        for key, value in policy.items():
            if key in (list_key, "models") and key in combined:
                combined[key] = [item for item in combined[key] if item in value]
            else:
                combined[key] = value or combined.get(key, value)
    return combined or None


def goal_policy_lanes(goal_policy: Any, *, custom_harnesses: Mapping[str, Any] | None = None) -> list[str] | None:
    """The registered harnesses a policy allows, for routing; None leaves routing unrestricted.

    A broken policy also reads None here: the launch check is what refuses it.
    """
    policy = _load_policy(goal_policy)
    if not isinstance(policy, Mapping) or not isinstance(policy.get("executors"), (list, tuple)):
        return None
    registry = build_registry(custom_harnesses)
    lanes: list[str] = []
    for entry in policy["executors"]:
        name = _harness_identity(str(entry), registry)[0]
        if name in registry and name not in lanes:
            lanes.append(name)
    return lanes or None


def select_policy_permitted(
    chain: Sequence[str],
    select: Callable[[Sequence[str]], str | None],
    problem: Callable[[str], str | None],
    *,
    custom_harnesses: Mapping[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """Run `select` over `chain`, dropping candidates `problem` refuses.

    Returns (executor, None), or (None, why) where why is set only when a candidate the chain
    would have used was refused by the goal policy.
    """
    remaining = list(chain)
    refusals: list[str] = []
    while True:
        candidate = select(remaining)
        if candidate is None:
            return None, "; ".join(refusals) or None
        reason = problem(candidate)
        if reason is None:
            return candidate, None
        refusals.append(reason)
        registry = build_registry(custom_harnesses)
        refused = _harness_identity(candidate, registry)[0]
        pruned = [item for item in remaining if _harness_identity(item, registry)[0] != refused]
        if not pruned or len(pruned) == len(remaining):
            return None, "; ".join(refusals)
        remaining = pruned


def load_task_goal_executor_policy(
    conn: sqlite3.Connection, project: str, task_id: str,
) -> str | None:
    """allowed_executors_json of the goal this task is linked to; None when unlinked or unset."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(goals)").fetchall()}
    if "allowed_executors_json" not in columns:
        return None
    row = conn.execute(
        "SELECT g.allowed_executors_json FROM task_goals AS tg JOIN goals AS g ON g.goal_id = tg.goal_id "
        "WHERE tg.project = ? AND tg.task_id = ?", (project, task_id),
    ).fetchone()
    return None if row is None else row[0]


@dataclass(frozen=True)
class LoopTaskSpec:
    task_id: str
    goal: str
    allowed_paths: tuple[str, ...]
    acceptance_cmd: str
    depends_on: tuple[str, ...] = ()
    tier: int = 2
    fast_acceptance_cmd: str | None = None
    executor: str = "auto"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class GoalEnvelope:
    goal_id: str
    title: str
    project: str
    repo_root: str
    wave_branch: str
    base_sha: str
    spend_cap_usd: float
    wall_clock_sec: float
    max_fix_rounds: int
    max_consecutive_failures: int
    hook_set_hash: str
    tasks: tuple[LoopTaskSpec, ...]
    isolation: str = "auto"
    critic_profile: str | None = None
    failover_executors: tuple[str, ...] = ()
    worker_watchdog_sec: float = 0.0
    max_session_pct: float | None = None
    max_weekly_pct: float | None = None
    # The resolved watched hook files whose hash is hook_set_hash (empty: caller-supplied hash).
    hook_paths: tuple[str, ...] = ()
    # (relative path, digest at base_sha) for hook files every task worktree must keep unchanged.
    worktree_hook_baseline: tuple[tuple[str, str], ...] = ()
    # Goal contract: hash of the goal.toml bytes, declared policies, fields not yet enforced.
    spec_sha256: str = ""
    executor_policy: dict[str, Any] | None = None
    reviewer_policy: dict[str, Any] | None = None
    deferred_fields: tuple[str, ...] = ()
    # Set only by `loop start --allow-override`; stored in loop_runs.override_json.
    override_record: dict[str, Any] | None = None
    # Who answers reviewer questions (None: an "ask" parks its task at once) and for how long to wait.
    owner_planner: str | None = None
    question_timeout_sec: float = DEFAULT_QUESTION_TIMEOUT_SEC
    # What the whole goal must deliver. Either of the first two turns the final goal gate on.
    checks: tuple[GoalCheckSpec, ...] = ()
    result_summary: str = ""
    max_goal_repair_rounds: int = 0

    @property
    def has_goal_gate(self) -> bool:
        return bool(self.checks or self.result_summary.strip())

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["tasks"] = [task.to_dict() for task in self.tasks]
        return payload


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _aware_utc(iso_text: str) -> datetime:
    """An ISO timestamp as an aware UTC datetime; a time without a zone is read as UTC."""
    parsed = datetime.fromisoformat(str(iso_text).strip())
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


@contextlib.contextmanager
def _write_tx(conn: sqlite3.Connection) -> Iterator[None]:
    """Run writes inside BEGIN IMMEDIATE unless caller already holds a transaction."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


_FAILOVER_TABLE_DDL = """CREATE TABLE IF NOT EXISTS loop_failover_checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    round_num INTEGER NOT NULL,
    from_executor TEXT NOT NULL,
    to_executor TEXT NOT NULL,
    reason TEXT NOT NULL,
    last_tree_hash TEXT,
    feedback TEXT,
    created_at TEXT NOT NULL
)"""


def _ensure_failover_table(conn: sqlite3.Connection) -> None:
    if schema_is_current(conn, _FAILOVER_TABLE_DDL):
        assert_database_not_retired(conn)
        return
    with ddl_transaction(conn):
        conn.execute(_FAILOVER_TABLE_DDL)


# Columns added after loop_runs shipped; migrated in place on older databases.
_LOOP_RUN_COLUMNS = (
    ("cost_status", "TEXT"), ("unknown_cost_operations_json", "TEXT"), ("override_json", "TEXT"),
)


def _loop_run_columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(loop_runs)").fetchall()}


def _ensure_loop_run_columns(conn: sqlite3.Connection) -> None:
    present = _loop_run_columns(conn)
    if not present or all(name in present for name, _ in _LOOP_RUN_COLUMNS):
        assert_database_not_retired(conn)
        return
    # Re-check under the write lock: a second connection may have migrated the table
    # between the read above and this point (no "duplicate column name" race).
    with ddl_transaction(conn):
        present = _loop_run_columns(conn)
        for name, kind in _LOOP_RUN_COLUMNS:
            if name not in present:
                conn.execute(f"ALTER TABLE loop_runs ADD COLUMN {name} {kind}")


def _loop_tables_present(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master "
        "WHERE type = 'table' AND name IN ('loop_runs', 'loop_breakers')"
    ).fetchone()
    return row is not None and int(row[0]) >= 2


def _ensure_tables(conn: sqlite3.Connection) -> None:
    nested = conn.in_transaction
    if (_loop_tables_present(conn)
            and schema_is_current(conn, f"{_FAILOVER_TABLE_DDL};{LOOP_RESTART_DDL}")
            and {name for name, _ in _LOOP_RUN_COLUMNS} <= _loop_run_columns(conn)):
        assert_database_not_retired(conn)
        return
    with ddl_transaction(conn):
        _ensure_failover_table(conn)
        execute_ddl_script(conn, LOOP_RESTART_DDL)
        _ensure_loop_run_columns(conn)
        if nested or _loop_tables_present(conn):
            return
        # Without the repair ledger: a direct caller gets it with its first repair, so an absent
        # ledger always means that no repair was ever accepted here.
        execute_ddl_script(conn, LEDGER_TABLES_DDL.replace(LOOP_GOAL_REPAIRS_DDL, ""))
        _ensure_loop_run_columns(conn)
    apply_ledger_pragmas(conn)


def _fetch_dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    columns = [col[0] for col in (cursor.description or ())]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


HOOK_MISSING = "<missing>"


def _hook_file_digest(path_obj: Path) -> str:
    """Content digest of one watched hook file, or a marker that never equals a real digest.

    Only a genuinely absent file is "<missing>". A directory, a special file, or an
    unreadable file gets its own marker; nothing raises and nothing reuses an earlier
    digest, so a hook made unreadable mid-run changes the set hash (fail closed).
    """
    try:
        st = os.stat(path_obj)
    except (FileNotFoundError, NotADirectoryError):
        return HOOK_MISSING
    except OSError as error:
        return f"<unreadable:{type(error).__name__}>"
    if not stat.S_ISREG(st.st_mode):
        return "<non-file:IsADirectoryError>" if stat.S_ISDIR(st.st_mode) else "<non-file>"
    try:
        with open(path_obj, "rb") as stream:
            return hashlib.sha256(stream.read()).hexdigest()
    except OSError as error:
        return f"<unreadable:{type(error).__name__}>"


def _is_hook_marker(digest: str) -> bool:
    return digest.startswith("<")


def compute_hook_set_hash(hook_paths: Sequence[Path | str]) -> str:
    """Compute a deterministic SHA-256 over sorted (path, content-digest-or-marker)."""
    entries: list[tuple[str, Path]] = sorted(
        ((os.path.normpath(str(Path(p))), Path(p)) for p in hook_paths),
        key=lambda item: item[0],
    )
    outer = hashlib.sha256()
    for path_str, path_obj in entries:
        outer.update(f"{path_str}\0{_hook_file_digest(path_obj)}\n".encode("utf-8"))
    return outer.hexdigest()


# Project-level harness hook files a loop always watches (missing files hash as <missing>,
# so a hook file that appears mid-run also stops the loop).
DEFAULT_PROJECT_HOOK_FILES = (
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".codex/hooks.json",
    ".gemini/config/hooks.json",
)


def goal_hook_paths(raw_goal: dict[str, Any]) -> tuple[str, ...]:
    """Read the optional goal.toml `hook_paths` list ([goal], [limits], or top level)."""
    raw_value: Any = None
    for section in (raw_goal.get("goal"), raw_goal.get("limits"), raw_goal):
        if isinstance(section, dict) and "hook_paths" in section:
            raw_value = section["hook_paths"]
            break
    if raw_value is None:
        return ()
    if not isinstance(raw_value, list) or not all(isinstance(p, str) and p.strip() for p in raw_value):
        raise EnvelopeValidationError(f"hook_paths must be a list of non-empty strings, got {raw_value!r}")
    return tuple(p.strip() for p in raw_value)


def resolve_loop_hook_paths(
    repo_root: Path | str,
    *,
    explicit: Sequence[Path | str] = (),
    configured: Sequence[Path | str] = (),
    include_defaults: bool = True,
) -> tuple[str, ...]:
    """Resolve --hook, goal `hook_paths`, and default project hook files into ONE sorted set.

    Explicit paths resolve against the current directory; configured and default paths
    resolve against repo_root. Explicit and configured hooks must exist and be readable at
    startup (an unreadable or missing pinned hook is a typo or a tampered set, not a hook).
    """
    root = Path(repo_root).expanduser()
    required: dict[str, Path] = {}
    for raw_path in explicit:
        candidate = Path(raw_path).expanduser()
        required[os.path.normpath(os.path.abspath(candidate))] = candidate
    for raw_path in configured:
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        required[os.path.normpath(os.path.abspath(candidate))] = candidate
    for key, candidate in required.items():
        digest = _hook_file_digest(candidate)
        if _is_hook_marker(digest):
            raise EnvelopeValidationError(
                f"Pinned hook file {key} is {digest.strip('<>')}: every --hook and goal hook_paths "
                "entry must be a readable file when the loop starts"
            )
    resolved = set(required)
    if include_defaults:
        for rel in DEFAULT_PROJECT_HOOK_FILES:
            key = os.path.normpath(os.path.abspath(root / rel))
            digest = _hook_file_digest(Path(key))
            # An absent optional default is fine; an existing one must be a readable file,
            # so an unreadable placeholder never becomes the approved baseline.
            if _is_hook_marker(digest) and digest != HOOK_MISSING:
                raise EnvelopeValidationError(
                    f"Default hook file {key} exists but is {digest.strip('<>')}: fix or remove it "
                    "before starting the loop"
                )
            resolved.add(key)
    return tuple(sorted(resolved))


def worktree_hook_rel_paths(configured: Sequence[str] = ()) -> tuple[str, ...]:
    """Hook files watched inside every task worktree: the harness defaults plus relative goal hook_paths."""
    rels = set(DEFAULT_PROJECT_HOOK_FILES)
    for raw_path in configured:
        candidate = str(raw_path).strip()
        if candidate and not Path(candidate).expanduser().is_absolute():
            rels.add(posixpath.normpath(candidate))
    return tuple(sorted(rels))


def snapshot_worktree_hook_baseline(
    repo_root: Path | str, base_sha: str, rel_paths: Sequence[str],
) -> tuple[tuple[str, str], ...]:
    """Expected digest of each worktree hook file at the approved base commit ("<missing>" if absent).

    A task worktree is cut from this base, so any other content in a worktree is a hook
    change made during the run.
    """
    baseline: list[tuple[str, str]] = []
    for rel in sorted(set(rel_paths)):
        res = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "blob", f"{base_sha}:{rel}"],
            capture_output=True, timeout=30.0,
        )
        if res.returncode == 0:
            baseline.append((rel, hashlib.sha256(res.stdout).hexdigest()))
            continue
        listed = subprocess.run(
            ["git", "-C", str(repo_root), "ls-tree", "--name-only", base_sha, "--", rel],
            capture_output=True, text=True, timeout=30.0,
        )
        if listed.returncode != 0 or listed.stdout.strip():
            # Present at base but not a readable blob (e.g. a directory or a bad object).
            raise EnvelopeValidationError(
                f"Cannot baseline worktree hook {rel} at {base_sha[:12]}: "
                f"{(res.stderr or b'').decode('utf-8', 'replace').strip() or 'not a file'}"
            )
        baseline.append((rel, HOOK_MISSING))
    return tuple(baseline)


def worktree_hook_drift(worktree: Path | str, baseline: Sequence[tuple[str, str]]) -> list[str]:
    """Relative hook paths in a task worktree whose content differs from the approved baseline."""
    root = Path(worktree)
    return [rel for rel, expected in baseline if _hook_file_digest(root / rel) != expected]


# Unattended loop workers run as supervised local subprocesses; no container backend exists.
SUPPORTED_LOOP_ISOLATION = ("auto", "subprocess")
LOOP_RUNTIME = "subprocess"


def resolve_loop_runtime(isolation: str) -> str:
    """The runtime a loop worker actually uses for an isolation setting (fail closed)."""
    value = str(isolation or "").strip().lower()
    if value not in SUPPORTED_LOOP_ISOLATION:
        raise EnvelopeValidationError(
            f"Unsupported isolation {isolation!r}: unattended loop workers currently run with "
            f"subprocess isolation only (allowed: {', '.join(SUPPORTED_LOOP_ISOLATION)})"
        )
    return LOOP_RUNTIME


# reported: a provider-reported USD figure; estimated: priced from tokens or output size;
# zero_fixture: an explicit genuine $0 (fixture, or no paid call ran); unknown: no usable figure.
COST_STATUSES = ("reported", "estimated", "zero_fixture", "unknown")
_COST_STATUS_RANK = {"zero_fixture": 0, "reported": 1, "estimated": 2, "unknown": 3}


# Model families tokens.estimate_weighted_cost_usd prices; any other model has no rate card.
_PRICED_MODEL_FAMILIES = ("opus", "fable", "sonnet", "haiku", "gpt", "o3", "o4", "codex", "gemini")
_COST_KEYS = ("total_cost_usd", "cost_usd", "costUSD")


def model_is_priced(model: str | None) -> bool:
    name = (model or "").lower()
    return any(family in name for family in _PRICED_MODEL_FAMILIES)


def _json_documents(text: str) -> list[Any]:
    """Every top-level JSON value in harness output (one document, JSONL, or text with objects)."""
    text = (text or "").strip()
    if not text:
        return []
    try:
        return [json.loads(text)]
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    documents: list[Any] = []
    position = 0
    while (start := text.find("{", position)) != -1:
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            position = start + 1
            continue
        documents.append(value)
        position = end
    return documents


def _sum_model_usage(model_usage: dict[str, Any], holder: dict[str, Any]) -> tuple[bool, Any, dict[str, Any]] | None:
    """Total of per-model costUSD entries (Claude `modelUsage`), or None when none carries a cost.

    Every model's figure counts, never only the first. An invalid entry is returned as-is
    (the loop rejects it); a model without a figure beside others that have one makes the
    total unknown (found, value None).
    """
    figures = [entry.get("costUSD") if isinstance(entry, dict) else None for entry in model_usage.values()]
    if all(value is None for value in figures):
        return None
    for value in figures:
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(float(value)) or value < 0
        ):
            return True, value, holder
    if any(value is None for value in figures):
        return True, None, holder
    return True, round(sum(float(value) for value in figures), 8), holder


def _find_cost_field(node: Any, depth: int = 0) -> tuple[bool, Any, dict[str, Any] | None]:
    """(found, raw value, holder) for the run's cost; invalid values are returned as-is.

    An aggregate field (total_cost_usd, cost_usd, costUSD on the object itself) wins; else
    the sum of every per-model `modelUsage` costUSD. found with value None means a cost was
    reported but its total cannot be established (unknown).
    """
    if depth > 4:
        return False, None, None
    if isinstance(node, dict):
        for key in _COST_KEYS:
            if node.get(key) is not None:
                return True, node[key], node
        model_usage = node.get("modelUsage")
        if isinstance(model_usage, dict) and model_usage:
            summed = _sum_model_usage(model_usage, node)
            if summed is not None:
                return summed
        children: Any = [value for key, value in node.items() if key != "modelUsage"]
    elif isinstance(node, list):
        children = node
    else:
        return False, None, None
    for child in children:
        found = _find_cost_field(child, depth + 1)
        if found[0]:
            return found
    return False, None, None


def _positive_tokens(node: dict[str, Any], *names: str) -> int:
    for name in names:
        value = node.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(value)
    return 0


def _codex_token_cost(documents: list[Any], model: str | None) -> float | None:
    """Price codex exec --json turn.completed usage; input_tokens includes the cached share."""
    totals = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
    for doc in documents:
        usage = doc.get("usage") if isinstance(doc, dict) and doc.get("type") == "turn.completed" else None
        if not isinstance(usage, dict):
            continue
        cached = _positive_tokens(usage, "cached_input_tokens")
        totals["input_tokens"] += max(0, _positive_tokens(usage, "input_tokens") - cached)
        totals["cache_read_tokens"] += cached
        totals["output_tokens"] += _positive_tokens(usage, "output_tokens")
    if not any(totals.values()):
        return None  # absent or empty usage ({} or all zero) is not a measurement
    from .tokens import estimate_weighted_cost_usd

    return estimate_weighted_cost_usd(model, **totals)


def _gemini_token_cost(documents: list[Any], model: str | None) -> tuple[float | None, bool]:
    """Price gemini/agy json stats; returns (cost, every priced model was known)."""
    from .tokens import estimate_weighted_cost_usd

    total, seen, priced = 0.0, False, True
    for doc in documents:
        if not isinstance(doc, dict):
            continue
        stats = doc.get("stats")
        models = stats.get("models") if isinstance(stats, dict) else None
        entries: list[tuple[str | None, int, int, int]] = []
        if isinstance(models, dict):
            for name, entry in models.items():
                tokens = entry.get("tokens") if isinstance(entry, dict) else None
                if isinstance(tokens, dict):
                    cached = _positive_tokens(tokens, "cached")
                    entries.append((
                        str(name) or model, max(0, _positive_tokens(tokens, "prompt", "input") - cached), cached,
                        _positive_tokens(tokens, "candidates", "output") + _positive_tokens(tokens, "thoughts"),
                    ))
        else:
            meta = doc.get("usageMetadata") or doc.get("usage")
            if isinstance(meta, dict) and any(k in meta for k in ("promptTokenCount", "candidatesTokenCount")):
                cached = _positive_tokens(meta, "cachedContentTokenCount")
                entries.append((
                    model, max(0, _positive_tokens(meta, "promptTokenCount") - cached), cached,
                    _positive_tokens(meta, "candidatesTokenCount") + _positive_tokens(meta, "thoughtsTokenCount"),
                ))
        for name, fresh, cached, output in entries:
            if not (fresh or cached or output):
                continue
            seen = True
            priced = priced and model_is_priced(name)
            total += estimate_weighted_cost_usd(
                name, input_tokens=fresh, cache_read_tokens=cached, output_tokens=output,
            )
    return (round(total, 8) if seen else None), priced


def _find_usage_tokens(node: Any, depth: int = 0) -> dict[str, int] | None:
    if depth > 4:
        return None
    if isinstance(node, dict):
        if isinstance(node.get("input_tokens"), int) or isinstance(node.get("output_tokens"), int):
            return {
                "input_tokens": _positive_tokens(node, "input_tokens"),
                "cache_create_tokens": _positive_tokens(node, "cache_creation_input_tokens"),
                "cache_read_tokens": _positive_tokens(node, "cache_read_input_tokens", "cached_input_tokens"),
                "output_tokens": _positive_tokens(node, "output_tokens"),
            }
        children: Any = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_usage_tokens(child, depth + 1)
        if found is not None:
            return found
    return None


def harness_usage_cost(stdout: str, *, model: str | None) -> tuple[Any, str]:
    """Return (cost_usd, cost_status) from a harness's own output; never a silent $0.00.

    1. A non-null cost field (total_cost_usd, cost_usd, costUSD) is used as-is, with its
       declared cost_status when present (so a $0 labelled "unknown" stays unknown), else
       "reported". Negative or non-finite figures pass through for the loop to reject.
    2. Positive token usage (codex turn.completed, gemini/agy stats, claude-style usage) on
       a priced model is "estimated".
    3. Anything else (no output, a null cost, empty or all-zero usage, an unpriced model)
       is (None, "unknown").
    """
    documents = _json_documents(stdout)
    for doc in reversed(documents):
        found, raw, holder = _find_cost_field(doc)
        if not found:
            continue
        declared = (holder or {}).get("cost_status")
        if declared is None and isinstance(doc, dict):
            declared = doc.get("cost_status")
        if raw is None:
            return None, "unknown"
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            raw = float(raw)
        return raw, "reported" if declared is None else declared
    if any(isinstance(doc, dict) and doc.get("cost_status") == "unknown" for doc in documents):
        return None, "unknown"
    if not model_is_priced(model):
        gemini_cost, gemini_priced = _gemini_token_cost(documents, model)
        if gemini_cost is not None and gemini_priced:
            return gemini_cost, "estimated"
        return None, "unknown"
    codex_cost = _codex_token_cost(documents, model)
    if codex_cost is not None:
        return codex_cost, "estimated"
    gemini_cost, gemini_priced = _gemini_token_cost(documents, model)
    if gemini_cost is not None:
        return (gemini_cost, "estimated") if gemini_priced else (None, "unknown")
    totals = {"input_tokens": 0, "cache_create_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
    for doc in documents:
        usage = _find_usage_tokens(doc)
        if usage is not None:
            for key, value in usage.items():
                totals[key] += value
    if any(totals.values()):
        from .tokens import estimate_weighted_cost_usd

        return estimate_weighted_cost_usd(model, **totals), "estimated"
    return None, "unknown"


def attempt_cost_refusal(cost: Any, cost_status: str, *, spend_cap_usd: float) -> str | None:
    """Why one paid attempt must not be followed by another (None: it may).

    The same rules as the loop's cost guard, applied to a single attempt: an invalid
    figure, an over-cap figure, or (under a positive cap) an unknown figure refuses.
    """
    usd, status, invalid = classify_operation_cost({"cost_usd": cost, "cost_status": cost_status})
    if invalid is not None:
        return f"invalid_cost: {invalid}"
    if spend_cap_usd > 0 and usd >= spend_cap_usd:
        return f"spend_cap: {usd:.4f}>={spend_cap_usd:.4f}"
    if spend_cap_usd > 0 and status == "unknown":
        return "unknown_cost: the attempt reported no usable cost"
    return None


def classify_operation_cost(result: Any) -> tuple[float, str, str | None]:
    """Return (usd, cost_status, invalid_reason) for one worker or critic result.

    A missing or None cost_usd is "unknown", never $0.00. Negative, non-finite, or
    non-numeric costs, and unknown cost_status labels, are invalid (fail closed).
    """
    if not isinstance(result, dict):
        return 0.0, "unknown", None
    raw = result.get("cost_usd")
    declared = result.get("cost_status")
    if declared is not None and declared not in COST_STATUSES:
        return 0.0, "unknown", f"invalid cost_status {declared!r}"
    if raw is None:
        return 0.0, "unknown", None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0.0, "unknown", f"non-numeric cost_usd {raw!r}"
    usd = float(raw)
    if not math.isfinite(usd) or usd < 0:
        return 0.0, "unknown", f"invalid cost_usd {raw!r} (must be finite and >= 0)"
    if declared == "zero_fixture" and usd != 0.0:
        return usd, "unknown", f"cost_status zero_fixture with non-zero cost_usd {raw!r}"
    return usd, str(declared or "reported"), None


def is_autonomous_action_allowed(action_kind: str) -> bool:
    """Enforce the never-autonomous action list in code."""
    if not isinstance(action_kind, str):
        return False
    normalized = action_kind.strip().lower()
    if not normalized:
        return False
    return normalized not in NEVER_AUTONOMOUS_ACTIONS


def load_goal_envelope_toml(
    path: Path,
    *,
    spend_cap_usd: float | None = None,
    wall_clock_hours: float | None = None,
    base_sha: str,
    hook_set_hash: str,
    max_session_pct: float | None = None,
    max_weekly_pct: float | None = None,
    goal_file: GoalFile | None = None,
) -> GoalEnvelope:
    """Load a goal.toml file and apply optional CLI spend/hours overrides.

    `goal_file` is a `read_goal_file` result the caller already holds, so the file is not read twice.
    """
    goal_file = goal_file if goal_file is not None else read_goal_file(path)
    raw = goal_file.raw
    goal_section = raw.get("goal") if isinstance(raw.get("goal"), dict) else {}
    limits_section = raw.get("limits") if isinstance(raw.get("limits"), dict) else {}

    def _pick(key: str, default: Any = None) -> Any:
        if key in goal_section:
            return goal_section[key]
        if key in limits_section:
            return limits_section[key]
        return raw.get(key, default)

    goal_id = str(_pick("goal_id") or _pick("id") or Path(path).stem).strip()
    title = str(_pick("title") or goal_id).strip()
    project = str(_pick("project") or "").strip()
    repo_root = str(_pick("repo_root") or _pick("repo") or ".").strip()

    raw_wave = _pick("wave_branch")
    wave_branch = str(raw_wave).strip() if raw_wave is not None else f"wave/{goal_id}"

    def _pct(override: float | None, key: str) -> float | None:
        raw_pct = override if override is not None else _pick(key)
        if raw_pct is None:
            return None
        if isinstance(raw_pct, bool) or not isinstance(raw_pct, (int, float)):
            raise EnvelopeValidationError(f"{key} must be a number in (0, 100], got {raw_pct!r}")
        return float(raw_pct)

    effective_session_pct = _pct(max_session_pct, "max_session_pct")
    effective_weekly_pct = _pct(max_weekly_pct, "max_weekly_pct")
    has_pct_cap = effective_session_pct is not None or effective_weekly_pct is not None

    raw_spend = spend_cap_usd if spend_cap_usd is not None else _pick("spend_cap_usd")
    if raw_spend is None and has_pct_cap:
        # A quota percentage cap bounds the loop, so the USD cap may be omitted.
        raw_spend = 0.0
    if raw_spend is None:
        raise EnvelopeValidationError("spend_cap_usd is required (no default is allowed)")
    if isinstance(raw_spend, bool) or not isinstance(raw_spend, (int, float)):
        raise EnvelopeValidationError(f"spend_cap_usd must be a positive number, got {raw_spend!r}")
    effective_spend = float(raw_spend)

    if wall_clock_hours is not None:
        if isinstance(wall_clock_hours, bool) or not isinstance(wall_clock_hours, (int, float)):
            raise EnvelopeValidationError("wall_clock_hours must be a positive number")
        effective_wall_clock_sec = float(wall_clock_hours) * 3600.0
    elif _pick("wall_clock_hours") is not None:
        raw_hours = _pick("wall_clock_hours")
        if isinstance(raw_hours, bool) or not isinstance(raw_hours, (int, float)):
            raise EnvelopeValidationError(f"wall_clock_hours must be a positive number, got {raw_hours!r}")
        effective_wall_clock_sec = float(raw_hours) * 3600.0
    elif _pick("wall_clock_sec") is not None:
        raw_sec = _pick("wall_clock_sec")
        if isinstance(raw_sec, bool) or not isinstance(raw_sec, (int, float)):
            raise EnvelopeValidationError(f"wall_clock_sec must be a positive number, got {raw_sec!r}")
        effective_wall_clock_sec = float(raw_sec)
    else:
        effective_wall_clock_sec = DEFAULT_WALL_CLOCK_SEC

    max_fix_rounds = _pick("max_fix_rounds", DEFAULT_MAX_FIX_ROUNDS)
    max_consecutive_failures = _pick("max_consecutive_failures", DEFAULT_MAX_CONSECUTIVE_FAILURES)
    raw_isolation = _pick("isolation")
    if raw_isolation is None:
        isolation = "auto"  # only an absent key defaults; "" or "   " is rejected by validation
    elif isinstance(raw_isolation, str):
        isolation = raw_isolation
    else:
        raise EnvelopeValidationError(f"isolation must be a string, got {raw_isolation!r}")
    raw_critic = _pick("critic_profile")
    critic_profile = str(raw_critic).strip() if raw_critic else None

    raw_failover = _pick("failover_executors")
    if raw_failover is None:
        failover_executors: tuple[str, ...] = ()
    else:
        if (
            not isinstance(raw_failover, list)
            or not all(isinstance(item, str) and item.strip() for item in raw_failover)
        ):
            raise EnvelopeValidationError(
                f"failover_executors must be a list of non-empty strings, got {raw_failover!r}"
            )
        failover_executors = tuple(item.strip() for item in raw_failover)

    raw_watchdog = _pick("worker_watchdog_sec", 0.0)
    if isinstance(raw_watchdog, bool) or not isinstance(raw_watchdog, (int, float)):
        raise EnvelopeValidationError(
            f"worker_watchdog_sec must be a non-negative number, got {raw_watchdog!r}"
        )
    worker_watchdog_sec = float(raw_watchdog)

    # `goal watch` reads these from the stored contract; a bad value would leave the cap unenforced.
    for key in ("agents_cap_usd", "driver_cap_usd"):
        cap = _pick(key)
        if cap is not None and (
            isinstance(cap, bool) or not isinstance(cap, (int, float)) or not math.isfinite(cap) or cap < 0
        ):
            raise EnvelopeValidationError(f"{key} must be a finite number of at least 0, got {cap!r}")

    owner_planner = _pick("owner_planner")
    if owner_planner is not None and not isinstance(owner_planner, str):
        raise EnvelopeValidationError(f"owner_planner must be a string, got {owner_planner!r}")

    try:
        checks = parse_goal_checks(raw)
    except GoalCheckError as error:
        raise EnvelopeValidationError(str(error)) from error

    raw_tasks = raw.get("tasks")
    if not isinstance(raw_tasks, list):
        raise EnvelopeValidationError("goal.toml must define a [[tasks]] array")

    tasks: list[LoopTaskSpec] = []
    for item in raw_tasks:
        if not isinstance(item, dict):
            raise EnvelopeValidationError("Each [[tasks]] entry must be a table")
        tid = str(item.get("task_id") or item.get("id") or "").strip()
        goal_text = str(item.get("goal") or "").strip()
        raw_paths = item.get("allowed_paths")
        if raw_paths is None:
            raw_paths = item.get("allow")
        if raw_paths is None:
            raw_paths = []
        if not isinstance(raw_paths, list) or not all(isinstance(p, str) for p in raw_paths):
            raise EnvelopeValidationError(
                f"Task {tid!r} allowed_paths must be a list of strings, got {type(raw_paths).__name__}"
            )
        allowed_paths = tuple(p.strip() for p in raw_paths if p.strip())
        acceptance_cmd = str(item.get("acceptance_cmd") or item.get("acceptance") or "").strip()
        raw_deps = item.get("depends_on")
        if raw_deps is None:
            raw_deps = []
        if not isinstance(raw_deps, list) or not all(isinstance(d, str) for d in raw_deps):
            raise EnvelopeValidationError(
                f"Task {tid!r} depends_on must be a list of strings, got {type(raw_deps).__name__}"
            )
        depends_on = tuple(d.strip() for d in raw_deps if d.strip())
        raw_tier = item.get("tier", 2)
        if type(raw_tier) is not int:
            raise EnvelopeValidationError(
                f"Task {tid!r} tier must be an integer (1, 2, or 3), got {raw_tier!r}"
            )
        tier = raw_tier
        fast_raw = item.get("fast_acceptance_cmd") or item.get("fast_acceptance")
        fast_cmd = str(fast_raw).strip() if fast_raw else None
        executor = str(item.get("executor") or "auto").strip() or "auto"
        tasks.append(LoopTaskSpec(
            task_id=tid,
            goal=goal_text,
            allowed_paths=allowed_paths,
            acceptance_cmd=acceptance_cmd,
            depends_on=depends_on,
            tier=tier,
            fast_acceptance_cmd=fast_cmd,
            executor=executor,
        ))

    return GoalEnvelope(
        goal_id=goal_id,
        title=title,
        project=project,
        repo_root=repo_root,
        wave_branch=wave_branch,
        base_sha=base_sha,
        spend_cap_usd=effective_spend,
        wall_clock_sec=effective_wall_clock_sec,
        max_fix_rounds=max_fix_rounds,
        max_consecutive_failures=max_consecutive_failures,
        hook_set_hash=hook_set_hash,
        tasks=tuple(tasks),
        isolation=isolation,
        critic_profile=critic_profile,
        failover_executors=failover_executors,
        worker_watchdog_sec=worker_watchdog_sec,
        max_session_pct=effective_session_pct,
        max_weekly_pct=effective_weekly_pct,
        spec_sha256=goal_file.spec_sha256,
        executor_policy=_parse_policy_section(raw, "executors", "executors"),
        reviewer_policy=_parse_policy_section(raw, "reviewers", "reviewers"),
        deferred_fields=_declared_deferred_fields(raw),
        owner_planner=(owner_planner or "").strip() or None,
        question_timeout_sec=_question_timeout(_pick("question_timeout_sec", DEFAULT_QUESTION_TIMEOUT_SEC)),
        checks=checks,
        result_summary=_goal_result_text(raw),
        max_goal_repair_rounds=_goal_repair_rounds(_pick("max_goal_repair_rounds", 0)),
    )


def _goal_repair_rounds(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise EnvelopeValidationError(f"max_goal_repair_rounds must be an integer of at least 0, got {value!r}")
    return value


def _validate_goal_checks(checks: Any) -> None:
    """Hold checks built in code to the same rules as [[checks]] tables."""
    if not isinstance(checks, (tuple, list)) or not all(isinstance(item, GoalCheckSpec) for item in checks):
        raise EnvelopeValidationError(f"checks must be a sequence of GoalCheckSpec, got {checks!r}")
    try:
        parse_goal_checks([
            {"id": item.check_id, "cmd": item.command, "timeout_sec": item.timeout_sec,
             "capabilities": item.capabilities,
             **{key: value for key, value in (
                 ("name", item.name), ("probe_cmd", item.probe_cmd), ("description", item.description),
             ) if value not in (None, "")}}
            for item in checks
        ])
    except GoalCheckError as error:
        raise EnvelopeValidationError(str(error)) from error


def _question_timeout(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise EnvelopeValidationError(f"question_timeout_sec must be a finite positive number, got {value!r}")
    return float(value)


def with_stored_question_fields(
    envelope: GoalEnvelope, goal: Mapping[str, Any], raw: Mapping[str, Any],
) -> GoalEnvelope:
    """Fill the question fields from the registered goal row (`raw` is the parsed goal.toml).

    A locked goal's row was written from this same file, so an owner there is at least as recent
    (`goal update --owner`) and wins. On any other goal the file wins and the row fills a gap.
    """
    stored_owner = str(goal.get("owner_planner") or "").strip() or None
    locked = goal.get("spec_sha256") is not None
    owner = (stored_owner or envelope.owner_planner) if locked else (envelope.owner_planner or stored_owner)
    timeout = envelope.question_timeout_sec
    limits = _load_policy(goal["limits_json"]) if goal.get("limits_json") is not None else None
    declared = any("question_timeout_sec" in (section or {}) for section in (raw.get("goal"), raw.get("limits"), raw))
    if not declared and isinstance(limits, Mapping) and "question_timeout_sec" in limits:
        timeout = _question_timeout(limits["question_timeout_sec"])
    return replace(envelope, owner_planner=owner, question_timeout_sec=timeout)


@dataclass(frozen=True)
class GoalContract:
    """What `goal create/update --from-file` stores: goal metadata and the 7 contract columns."""

    goal_id: str
    title: str
    project: str | None
    wave_branch: str
    planned_sessions: int
    owner_planner: str | None
    columns: dict[str, str | None]


def load_goal_contract(path: Path) -> GoalContract:
    """Read a goal.toml once, validate it exactly as the loop would, and build its stored form."""
    goal_file = read_goal_file(path)
    raw = goal_file.raw
    goal_hook_paths(raw)
    envelope = load_goal_envelope_toml(
        goal_file.path, goal_file=goal_file, base_sha="contract", hook_set_hash="contract",
    )
    validate_goal_envelope(envelope)
    goal_section = raw.get("goal") or {}
    limits_section = raw.get("limits") or {}
    limits = {
        key: source[key]
        # Later sources win, matching the loader's [goal] > [limits] > top-level order.
        for source in (raw, limits_section, goal_section)
        for key in _GOAL_LIMIT_KEYS
        if key in source
    }

    def _json(value: Any) -> str | None:
        return None if value is None else json.dumps(value, sort_keys=True, default=str)

    return GoalContract(
        goal_id=envelope.goal_id,
        title=envelope.title,
        project=envelope.project or None,
        wave_branch=envelope.wave_branch,
        planned_sessions=len(envelope.tasks),
        owner_planner=envelope.owner_planner,
        columns={
            "spec_path": str(goal_file.path.resolve()),
            "spec_sha256": goal_file.spec_sha256,
            "result_summary": envelope.result_summary or None,
            "checks_json": _json(raw.get("checks")),
            "limits_json": _json(limits or None),
            "allowed_reviewers_json": _json(envelope.reviewer_policy),
            "allowed_executors_json": _json(envelope.executor_policy),
        },
    )


def stored_deferred_fields(goal: Mapping[str, Any]) -> tuple[str, ...]:
    """Fields of a stored goal contract that cannot be enforced: malformed JSON, or a deferred key."""
    found: list[str] = []
    if goal.get("checks_json") is not None:
        checks = _load_policy(goal["checks_json"])
        try:
            readable = isinstance(checks, list) and parse_goal_checks(checks) is not None
        except GoalCheckError:
            readable = False
        if not readable:
            found.append("checks_json")
    if goal.get("limits_json") is not None:
        limits = _load_policy(goal["limits_json"])
        if not isinstance(limits, Mapping):
            found.append("limits_json")
        else:
            found.extend(key for key in _DEFERRED_GOAL_KEYS if limits.get(key) not in (None, ""))
    return tuple(found)


def locked_goal_widenings(
    contract: GoalEnvelope,
    *,
    spend_cap_usd: float | None = None,
    wall_clock_hours: float | None = None,
    max_session_pct: float | None = None,
    max_weekly_pct: float | None = None,
    failover: Sequence[str] | None = None,
    default_failover: Sequence[str] = (),
    watchdog_sec: float | None = None,
    added_hooks: Sequence[str] = (),
) -> list[str]:
    """CLI overrides that loosen a locked contract (`contract` is loaded without any override)."""
    widened: list[str] = []
    base_spend = contract.spend_cap_usd
    if spend_cap_usd is not None and base_spend > 0 and not (0 < spend_cap_usd <= base_spend):
        widened.append(f"--spend {spend_cap_usd:g} (contract {base_spend:g})")
    if wall_clock_hours is not None and not (wall_clock_hours * 3600.0 <= contract.wall_clock_sec):
        widened.append(f"--hours {wall_clock_hours:g} (contract {contract.wall_clock_sec / 3600.0:g})")
    for flag, value, base in (
        ("--max-session-pct", max_session_pct, contract.max_session_pct),
        ("--max-weekly-pct", max_weekly_pct, contract.max_weekly_pct),
    ):
        if value is not None and base is not None and not (value <= base):
            widened.append(f"{flag} {value:g} (contract {base:g})")
    if failover is not None:
        approved = {name.strip().lower() for name in (contract.failover_executors or default_failover)}
        extra = [name for name in failover if name.strip() and name.strip().lower() not in approved]
        if extra:
            widened.append(f"--failover adds {', '.join(extra)}")
    base_watchdog = contract.worker_watchdog_sec
    if watchdog_sec is not None and base_watchdog > 0 and not (0 < watchdog_sec <= base_watchdog):
        widened.append(f"--watchdog-sec {watchdog_sec:g} (contract {base_watchdog:g})")
    if added_hooks:
        widened.append(f"--hook adds {', '.join(added_hooks)}")
    return widened


def _topological_order(tasks: Sequence[LoopTaskSpec]) -> list[str]:
    by_id: dict[str, LoopTaskSpec] = {}
    for task in tasks:
        tid = task.task_id.strip() if isinstance(task.task_id, str) else ""
        if not tid:
            raise EnvelopeValidationError("Every task must have a non-empty task_id")
        if tid in by_id:
            raise EnvelopeValidationError(f"Duplicate task_id in goal envelope: {tid!r}")
        by_id[tid] = task

    in_degree: dict[str, int] = {tid: 0 for tid in by_id}
    dependents: dict[str, list[str]] = {tid: [] for tid in by_id}

    for tid, task in by_id.items():
        seen_deps: set[str] = set()
        for dep in task.depends_on:
            if dep == tid:
                raise EnvelopeValidationError(f"Task {tid!r} cannot depend on itself")
            if dep not in by_id:
                raise EnvelopeValidationError(
                    f"Task {tid!r} depends on unknown task {dep!r}"
                )
            if dep in seen_deps:
                continue
            seen_deps.add(dep)
            in_degree[tid] += 1
            dependents[dep].append(tid)

    queue: deque[str] = deque(tid for tid in by_id if in_degree[tid] == 0)
    order: list[str] = []
    while queue:
        current = queue.popleft()
        order.append(current)
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(order) != len(by_id):
        cycle_nodes = sorted(tid for tid, deg in in_degree.items() if deg > 0)
        raise EnvelopeValidationError(
            f"Goal task graph contains a dependency cycle involving: {', '.join(cycle_nodes)}"
        )
    return order


def validate_goal_envelope(envelope: GoalEnvelope) -> None:
    """Fail-closed validation of limits, branch target, tasks, DAG, and path isolation."""
    if not isinstance(envelope.goal_id, str) or not envelope.goal_id.strip():
        raise EnvelopeValidationError("goal_id must be a non-empty string")
    if not isinstance(envelope.base_sha, str) or not envelope.base_sha.strip():
        raise EnvelopeValidationError("base_sha must be a non-empty string")
    if not isinstance(envelope.hook_set_hash, str) or not envelope.hook_set_hash.strip():
        raise EnvelopeValidationError("hook_set_hash must be a non-empty string")
    if not isinstance(envelope.hook_paths, (tuple, list)) or not all(
        isinstance(p, str) and p.strip() for p in envelope.hook_paths
    ):
        raise EnvelopeValidationError(
            f"hook_paths must be a sequence of non-empty strings, got {envelope.hook_paths!r}"
        )
    if envelope.hook_paths and compute_hook_set_hash(envelope.hook_paths) != envelope.hook_set_hash:
        raise EnvelopeValidationError("hook_set_hash does not match the watched hook_paths")
    baseline = envelope.worktree_hook_baseline
    if not isinstance(baseline, (tuple, list)) or not all(
        isinstance(item, (tuple, list)) and len(item) == 2
        and all(isinstance(part, str) and part for part in item)
        for item in baseline
    ):
        raise EnvelopeValidationError(
            f"worktree_hook_baseline must be (path, digest) pairs, got {baseline!r}"
        )
    resolve_loop_runtime(envelope.isolation)

    for pct_name in ("max_session_pct", "max_weekly_pct"):
        pct = getattr(envelope, pct_name)
        if pct is None:
            continue
        if (
            isinstance(pct, bool)
            or not isinstance(pct, (int, float))
            or not math.isfinite(pct)
            or not (0 < pct <= 100)
        ):
            raise EnvelopeValidationError(
                f"{pct_name} must be a finite number in (0, 100], got {pct!r}"
            )
    has_pct_cap = envelope.max_session_pct is not None or envelope.max_weekly_pct is not None

    spend = envelope.spend_cap_usd
    if (
        isinstance(spend, bool)
        or not isinstance(spend, (int, float))
        or not math.isfinite(spend)
        or spend < 0
        or (spend == 0 and not has_pct_cap)
    ):
        raise EnvelopeValidationError(
            f"spend_cap_usd must be a finite positive number (no default), got {spend!r}"
        )

    wall = envelope.wall_clock_sec
    if (
        isinstance(wall, bool)
        or not isinstance(wall, (int, float))
        or not math.isfinite(wall)
        or wall <= 0
    ):
        raise EnvelopeValidationError(
            f"wall_clock_sec must be a finite positive number, got {wall!r}"
        )

    if type(envelope.max_fix_rounds) is not int or not (1 <= envelope.max_fix_rounds <= 2):
        raise EnvelopeValidationError(
            f"max_fix_rounds must be an integer in [1, 2], got {envelope.max_fix_rounds!r}"
        )

    if (
        type(envelope.max_consecutive_failures) is not int
        or envelope.max_consecutive_failures < 1
    ):
        raise EnvelopeValidationError(
            "max_consecutive_failures must be an integer >= 1, "
            f"got {envelope.max_consecutive_failures!r}"
        )

    watchdog = envelope.worker_watchdog_sec
    if (
        isinstance(watchdog, bool)
        or not isinstance(watchdog, (int, float))
        or not math.isfinite(watchdog)
        or watchdog < 0
    ):
        raise EnvelopeValidationError(
            f"worker_watchdog_sec must be a finite number >= 0, got {watchdog!r}"
        )
    failover = envelope.failover_executors
    if not isinstance(failover, (tuple, list)) or not all(
        isinstance(item, str) and item.strip() for item in failover
    ):
        raise EnvelopeValidationError(
            f"failover_executors must be a sequence of non-empty strings, got {failover!r}"
        )

    if envelope.owner_planner is not None and not isinstance(envelope.owner_planner, str):
        raise EnvelopeValidationError(f"owner_planner must be a string, got {envelope.owner_planner!r}")
    _question_timeout(envelope.question_timeout_sec)
    _validate_goal_checks(envelope.checks)
    if not isinstance(envelope.result_summary, str):
        raise EnvelopeValidationError(f"result_summary must be a string, got {envelope.result_summary!r}")
    _goal_repair_rounds(envelope.max_goal_repair_rounds)

    wb = envelope.wave_branch
    if not isinstance(wb, str) or not wb:
        raise EnvelopeValidationError("wave_branch must be a non-empty string")
    normalized_ref = wb.removeprefix("refs/heads/").lower()
    if normalized_ref in FORBIDDEN_WAVE_BRANCHES or wb.lower() in FORBIDDEN_WAVE_BRANCHES:
        raise EnvelopeValidationError(
            f"Forbidden wave_branch {wb!r}: unattended runs never target main/prod branches"
        )
    if (
        not wb.startswith("wave/")
        or len(wb) <= len("wave/")
        or wb.endswith("/")
        or "//" in wb
        or ".." in wb
        or any(ch.isspace() for ch in wb)
    ):
        raise EnvelopeValidationError(
            f"wave_branch {wb!r} must start with 'wave/' and contain no spaces or '..'"
        )

    if not envelope.tasks:
        raise EnvelopeValidationError("Goal envelope must contain at least one task")

    for task in envelope.tasks:
        if not isinstance(task.goal, str) or not task.goal.strip():
            raise EnvelopeValidationError(f"Task {task.task_id!r} must have a non-empty goal")
        if len(task.goal.strip()) > MAX_TASK_GOAL_CHARS:
            raise EnvelopeValidationError(
                f"Task {task.task_id!r} goal exceeds {MAX_TASK_GOAL_CHARS} characters; split it"
            )
        if not isinstance(task.acceptance_cmd, str) or not task.acceptance_cmd.strip():
            raise EnvelopeValidationError(
                f"Task {task.task_id!r} must have a non-empty verifiable acceptance_cmd"
            )
        if type(task.tier) is not int or task.tier not in (1, 2, 3):
            raise EnvelopeValidationError(
                f"Task {task.task_id!r} tier must be 1, 2, or 3, got {task.tier!r}"
            )

    topo = _topological_order(envelope.tasks)
    by_id = {task.task_id: task for task in envelope.tasks}

    # Compute transitive ancestors to identify potentially parallel task pairs.
    ancestors: dict[str, set[str]] = {}
    for tid in topo:
        anc: set[str] = set()
        for dep in by_id[tid].depends_on:
            anc.add(dep)
            anc.update(ancestors[dep])
        ancestors[tid] = anc

    task_ids = list(by_id.keys())
    for idx, tid_a in enumerate(task_ids):
        for tid_b in task_ids[idx + 1:]:
            if tid_a in ancestors[tid_b] or tid_b in ancestors[tid_a]:
                continue
            overlaps, detail = _task_walls_overlap(
                by_id[tid_a].allowed_paths,
                by_id[tid_b].allowed_paths,
            )
            if overlaps:
                raise EnvelopeValidationError(
                    f"Potentially parallel tasks {tid_a!r} and {tid_b!r} have overlapping "
                    f"allowed_paths ({detail}); serialize via depends_on or separate paths"
                )


def classify_failure(
    exit_code: int | None,
    stderr: str = "",
    stdout: str = "",
) -> tuple[str, bool]:
    """Classify worker failure into (error_class, retryable) before burning retries."""
    combined = f"{stderr or ''}\n{stdout or ''}"
    if _QUOTA_RE.search(combined):
        return ("quota_exceeded", False)
    if _AUTH_RE.search(combined):
        return ("auth_error", False)
    if _PERMISSION_RE.search(combined):
        return ("permission_denied", False)
    if exit_code == 124 or _TIMEOUT_RE.search(combined):
        return ("timeout", True)
    if exit_code not in (None, 0):
        return ("crash", True)
    return ("unknown", False)


def normalize_error_signature(text: str) -> str:
    """Strip volatile tokens (timestamps, tmp paths, line numbers, SHAs) and hash."""
    cleaned = (text or "").lower()
    cleaned = _ISO_TS_RE.sub("<ts>", cleaned)
    cleaned = _HMS_TS_RE.sub("<ts>", cleaned)
    cleaned = _TMP_PATH_RE.sub("<tmp>", cleaned)
    cleaned = _HEX_PREFIX_RE.sub("<hex>", cleaned)
    cleaned = _SHA_RE.sub("<hex>", cleaned)
    cleaned = _LINE_WORD_RE.sub("line <n>", cleaned)
    cleaned = _COLON_LINE_RE.sub(":<n>", cleaned)
    cleaned = _PID_RE.sub("pid=<n>", cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


def executor_vendor_family(
    executor: str,
    *,
    custom: Mapping[str, Any] | None = None,
    registry: Mapping[str, Any] | None = None,
) -> str:
    """Map an executor name to its provider family, read only from the harness registry.

    The loop holds no vendor table: the cooldown store owns the one key
    (`failover_cooldown.cooldown_family_for_harness`). An unregistered name is its own family.
    """
    return cooldown_family_for_harness(executor, custom=custom, registry=registry)


def select_failover_executor(
    current_executor: str,
    failover_chain: Sequence[str],
    tried_executors: Sequence[str],
    *,
    cooling_down: Sequence[str] = (),
    custom: Mapping[str, Any] | None = None,
    registry: Mapping[str, Any] | None = None,
    available_fn: Callable[[str], bool] | None = None,
) -> str | None:
    """Pick the next untried executor from a provider family not yet tried or cooling down.

    A quota hit throttles the whole provider family, so candidates sharing a family with the
    current or any already-tried executor, or with a cooling-down family, are skipped. Returns
    the canonical lower-cased harness name, or None when the chain holds no such candidate.
    An explicit chain never drops a candidate for a missing binary unless `available_fn` says so.
    """
    return select_healthy_failover(
        current_executor,
        failover_chain,
        tried_executors=tried_executors,
        cooling_down=cooling_down,
        custom=custom,
        registry=registry,
        available_fn=available_fn if available_fn is not None else (lambda _name: True),
    )


def _stdout_tail(stdout: str, *, max_lines: int = 5, max_chars: int = 500) -> str:
    """The last `max_lines` non-empty lines of `stdout`, capped at the last `max_chars` characters."""
    lines = [line for line in str(stdout or "").splitlines() if line.strip()]
    return "\n".join(lines[-max_lines:])[-max_chars:]


def _quota_signal_in_stderr_or_tail(exit_code: int | None, stderr: str, stdout: str) -> bool:
    """True when a quota phrase sits in the final tail of stderr, or in the final tail of a failed run's stdout.

    Both streams are bounded to their last 5 non-empty lines (500 characters). A quota phrase earlier
    in the output (for example a warning about rate limits) followed by an ordinary crash is not a
    quota failure, so it never writes a cooldown or switches tools. A real quota error followed by
    more than five lines of later output also misses the switch and parks as before.
    """
    if _QUOTA_RE.search(_stdout_tail(stderr or "")):
        return True
    return exit_code != 0 and bool(_QUOTA_RE.search(_stdout_tail(stdout or "")))


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    """True when a callback names `name` or takes **kwargs (legacy callbacks keep their old call)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def check_worker_watchdog(
    last_heartbeat_epoch: float,
    now_epoch: float,
    timeout_sec: float,
) -> tuple[bool, float]:
    """Return (stalled, idle_sec). Disabled when timeout_sec <= 0."""
    if timeout_sec <= 0:
        return (False, 0.0)
    idle_sec = float(now_epoch) - float(last_heartbeat_epoch)
    if idle_sec < 0:
        return (False, 0.0)
    return (idle_sec >= timeout_sec, idle_sec)


def record_failover_checkpoint(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    task_id: str,
    round_num: int,
    from_executor: str,
    to_executor: str,
    reason: str,
    last_tree_hash: str | None = None,
    feedback: str | None = None,
    created_at: str | None = None,
) -> int:
    """Persist one failover checkpoint row and return its id."""
    _ensure_failover_table(conn)
    ts = created_at if created_at is not None else _now_iso()
    with _write_tx(conn):
        cur = conn.execute(
            """INSERT INTO loop_failover_checkpoints (
                run_id, task_id, round_num, from_executor, to_executor,
                reason, last_tree_hash, feedback, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                task_id,
                int(round_num),
                from_executor,
                to_executor,
                reason,
                last_tree_hash,
                feedback,
                ts,
            ),
        )
        return int(cur.lastrowid)


def list_failover_checkpoints(
    conn: sqlite3.Connection,
    run_id: str,
    task_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return failover checkpoints for a run (optionally one task), oldest first."""
    _ensure_failover_table(conn)
    sql = (
        "SELECT id, run_id, task_id, round_num, from_executor, to_executor, "
        "reason, last_tree_hash, feedback, created_at "
        "FROM loop_failover_checkpoints WHERE run_id = ?"
    )
    params: list[Any] = [run_id]
    if task_id is not None:
        sql += " AND task_id = ?"
        params.append(task_id)
    sql += " ORDER BY id"
    return _fetch_dicts(conn.execute(sql, params))


class CircuitBreakerTracker:
    """SQLite-persisted circuit breakers scoped by run_id and scope_key."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        _ensure_tables(conn)

    def _get_row(
        self,
        run_id: str,
        scope_key: str,
        breaker_kind: str,
    ) -> dict[str, Any] | None:
        cur = self.conn.execute(
            "SELECT run_id, scope_key, breaker_kind, count, last_signature, "
            "tripped, tripped_reason, cooldown_until, updated_at "
            "FROM loop_breakers WHERE run_id = ? AND scope_key = ? AND breaker_kind = ?",
            (run_id, scope_key, breaker_kind),
        )
        rows = _fetch_dicts(cur)
        return rows[0] if rows else None

    def _upsert_row(
        self,
        *,
        run_id: str,
        scope_key: str,
        breaker_kind: str,
        count: int,
        last_signature: str | None,
        tripped: bool,
        tripped_reason: str | None,
        cooldown_until: str | None,
        now_iso: str,
    ) -> None:
        self.conn.execute(
            """INSERT INTO loop_breakers (
                run_id, scope_key, breaker_kind, count, last_signature,
                tripped, tripped_reason, cooldown_until, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, scope_key, breaker_kind) DO UPDATE SET
                count = excluded.count,
                last_signature = excluded.last_signature,
                tripped = excluded.tripped,
                tripped_reason = excluded.tripped_reason,
                cooldown_until = excluded.cooldown_until,
                updated_at = excluded.updated_at""",
            (
                run_id,
                scope_key,
                breaker_kind,
                count,
                last_signature,
                1 if tripped else 0,
                tripped_reason,
                cooldown_until,
                now_iso,
            ),
        )

    def record_no_progress(
        self,
        run_id: str,
        task_id: str,
        *,
        tree_hash_changed: bool,
        blocker_count: int | None,
        prev_blocker_count: int | None,
        now_iso: str,
    ) -> tuple[bool, str | None]:
        """Trip after 1 round with neither tree-hash progress nor falling blocker count."""
        falling_blockers = (
            blocker_count is not None
            and prev_blocker_count is not None
            and blocker_count < prev_blocker_count
        )
        made_progress = bool(tree_hash_changed) or falling_blockers
        with _write_tx(self.conn):
            existing = self._get_row(run_id, task_id, "no_progress")
            if made_progress:
                self._upsert_row(
                    run_id=run_id,
                    scope_key=task_id,
                    breaker_kind="no_progress",
                    count=0,
                    last_signature=None,
                    tripped=False,
                    tripped_reason=None,
                    cooldown_until=None,
                    now_iso=now_iso,
                )
                return (False, None)
            new_count = (int(existing["count"]) if existing else 0) + 1
            reason = "no_progress: tree unchanged and blocker count did not fall"
            self._upsert_row(
                run_id=run_id,
                scope_key=task_id,
                breaker_kind="no_progress",
                count=new_count,
                last_signature=f"tree_changed={tree_hash_changed};blockers={blocker_count}",
                tripped=True,
                tripped_reason=reason,
                cooldown_until=None,
                now_iso=now_iso,
            )
            return (True, reason)

    def record_error(
        self,
        run_id: str,
        task_id: str,
        error_text: str,
        now_iso: str,
    ) -> tuple[bool, str | None]:
        """Trip on 1 repeat of the same normalized error signature."""
        sig = normalize_error_signature(error_text)
        with _write_tx(self.conn):
            existing = self._get_row(run_id, task_id, "same_error")
            if existing and existing["last_signature"] == sig:
                new_count = int(existing["count"]) + 1
                reason = f"same_error: repeated normalized error signature {sig}"
                self._upsert_row(
                    run_id=run_id,
                    scope_key=task_id,
                    breaker_kind="same_error",
                    count=new_count,
                    last_signature=sig,
                    tripped=True,
                    tripped_reason=reason,
                    cooldown_until=None,
                    now_iso=now_iso,
                )
                return (True, reason)
            self._upsert_row(
                run_id=run_id,
                scope_key=task_id,
                breaker_kind="same_error",
                count=1,
                last_signature=sig,
                tripped=False,
                tripped_reason=None,
                cooldown_until=None,
                now_iso=now_iso,
            )
            return (False, None)

    def record_permission_denial(
        self,
        run_id: str,
        task_id: str,
        now_iso: str,
    ) -> tuple[bool, str | None]:
        """Trip after 2 consecutive permission-denied rounds."""
        with _write_tx(self.conn):
            existing = self._get_row(run_id, task_id, "permission_denial")
            new_count = (int(existing["count"]) if existing else 0) + 1
            tripped = new_count >= 2
            reason = (
                f"permission_denial: denied in {new_count} consecutive rounds"
                if tripped
                else None
            )
            self._upsert_row(
                run_id=run_id,
                scope_key=task_id,
                breaker_kind="permission_denial",
                count=new_count,
                last_signature="permission_denied",
                tripped=tripped,
                tripped_reason=reason,
                cooldown_until=None,
                now_iso=now_iso,
            )
            return (tripped, reason)

    def record_launch_failure(
        self,
        run_id: str,
        launch_key: str,
        error_class: str,
        now_epoch: float,
        now_iso: str,
    ) -> tuple[bool, str | None]:
        """Count failures within 10s once; trip at 3 failures to pause that launch key."""
        with _write_tx(self.conn):
            existing = self._get_row(run_id, launch_key, "same_launch_failure")
            prev_class: str | None = None
            prev_epoch: float | None = None
            if existing and existing["last_signature"]:
                try:
                    parsed = json.loads(existing["last_signature"])
                    prev_class = parsed.get("error_class")
                    raw_epoch = parsed.get("last_epoch")
                    prev_epoch = float(raw_epoch) if raw_epoch is not None else None
                except (ValueError, TypeError):
                    prev_class = None
                    prev_epoch = None

            if existing and bool(existing["tripped"]):
                return (True, existing["tripped_reason"])

            if (
                existing
                and prev_class == error_class
                and prev_epoch is not None
                and 0.0 <= (now_epoch - prev_epoch) <= LAUNCH_FAILURE_DEDUP_SEC
            ):
                # Failures within the 10-second dedup window count as a single incident.
                self._upsert_row(
                    run_id=run_id,
                    scope_key=launch_key,
                    breaker_kind="same_launch_failure",
                    count=int(existing["count"]),
                    last_signature=existing["last_signature"],
                    tripped=bool(existing["tripped"]),
                    tripped_reason=existing["tripped_reason"],
                    cooldown_until=existing["cooldown_until"],
                    now_iso=now_iso,
                )
                return (bool(existing["tripped"]), existing["tripped_reason"])

            if existing and prev_class == error_class:
                new_count = int(existing["count"]) + 1
            else:
                new_count = 1

            tripped = new_count >= 3
            reason = (
                f"same_launch_failure: {launch_key} ({error_class}) failed {new_count} times"
                if tripped
                else None
            )
            sig = json.dumps({"error_class": error_class, "last_epoch": float(now_epoch)})
            self._upsert_row(
                run_id=run_id,
                scope_key=launch_key,
                breaker_kind="same_launch_failure",
                count=new_count,
                last_signature=sig,
                tripped=tripped,
                tripped_reason=reason,
                cooldown_until=now_iso if tripped else None,
                now_iso=now_iso,
            )
            return (tripped, reason)

    def record_hard_trip(
        self,
        run_id: str,
        scope_key: str,
        breaker_kind: str,
        reason: str,
        now_iso: str,
    ) -> None:
        """Persist an immediate trip for single-event breakers (e.g. test_integrity, fix_rounds)."""
        with _write_tx(self.conn):
            existing = self._get_row(run_id, scope_key, breaker_kind)
            new_count = (int(existing["count"]) if existing else 0) + 1
            self._upsert_row(
                run_id=run_id,
                scope_key=scope_key,
                breaker_kind=breaker_kind,
                count=new_count,
                last_signature=reason,
                tripped=True,
                tripped_reason=reason,
                cooldown_until=None,
                now_iso=now_iso,
            )

    @staticmethod
    def check_mass_failure_probe(total_workers: int, dead_workers: int) -> bool:
        """Return True when 5+ workers and >50% appear dead (treat as probe error, not mass death)."""
        return total_workers >= 5 and dead_workers > (total_workers / 2.0)

    def reset_breaker(
        self,
        run_id: str,
        scope_key: str,
        breaker_kind: str,
        now_iso: str,
    ) -> None:
        """Explicit single reset path for any persisted circuit breaker."""
        with _write_tx(self.conn):
            self.conn.execute(
                """UPDATE loop_breakers
                   SET count = 0,
                       last_signature = NULL,
                       tripped = 0,
                       tripped_reason = NULL,
                       cooldown_until = NULL,
                       updated_at = ?
                 WHERE run_id = ? AND scope_key = ? AND breaker_kind = ?""",
                (now_iso, run_id, scope_key, breaker_kind),
            )

    def list_breakers(self, run_id: str) -> list[dict[str, Any]]:
        """List persisted breaker states for a loop run."""
        cur = self.conn.execute(
            "SELECT run_id, scope_key, breaker_kind, count, last_signature, "
            "tripped, tripped_reason, cooldown_until, updated_at "
            "FROM loop_breakers WHERE run_id = ? ORDER BY scope_key, breaker_kind",
            (run_id,),
        )
        rows = _fetch_dicts(cur)
        for row in rows:
            row["tripped"] = bool(row["tripped"])
        return rows


def new_loop_run_id(goal_id: str) -> str:
    return f"loop-{goal_id}-{uuid.uuid4().hex[:8]}"


def create_loop_run(
    conn: sqlite3.Connection,
    envelope: GoalEnvelope,
    *,
    now_iso: str | None = None,
    run_id: str | None = None,
) -> str:
    """Validate envelope fail-closed and persist an immutable loop_runs row."""
    _ensure_tables(conn)
    validate_goal_envelope(envelope)
    ts = now_iso if now_iso is not None else _now_iso()
    run_id = run_id or new_loop_run_id(envelope.goal_id)
    # The resolved runtime is durable before any worker launches, even if one crashes early.
    envelope_json = json.dumps(
        {**envelope.to_dict(), "runtime": resolve_loop_runtime(envelope.isolation)}, sort_keys=True,
    )
    with _write_tx(conn):
        conn.execute(
            """INSERT INTO loop_runs (
                run_id, goal_id, wave_branch, base_sha, spend_cap_usd,
                wall_clock_sec, max_fix_rounds, max_consecutive_failures,
                hook_set_hash, envelope_json, status, spent_usd,
                elapsed_active_sec, consecutive_failures, stop_reason,
                started_at, updated_at, ended_at, override_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', 0.0, 0.0, 0, NULL, ?, ?, NULL, ?)""",
            (
                run_id,
                envelope.goal_id,
                envelope.wave_branch,
                envelope.base_sha,
                float(envelope.spend_cap_usd),
                float(envelope.wall_clock_sec),
                int(envelope.max_fix_rounds),
                int(envelope.max_consecutive_failures),
                envelope.hook_set_hash,
                envelope_json,
                ts,
                ts,
                None if envelope.override_record is None else json.dumps(envelope.override_record, sort_keys=True),
            ),
        )
    return run_id


def get_loop_run(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    """Return a single loop_runs row as a plain dict, or None if not found."""
    _ensure_tables(conn)
    cur = conn.execute("SELECT * FROM loop_runs WHERE run_id = ?", (run_id,))
    rows = _fetch_dicts(cur)
    return rows[0] if rows else None


def list_loop_runs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return all loop_runs rows newest-first."""
    _ensure_tables(conn)
    cur = conn.execute("SELECT * FROM loop_runs ORDER BY started_at DESC, run_id DESC")
    return _fetch_dicts(cur)


def stop_loop_run(
    conn: sqlite3.Connection,
    run_id: str,
    reason: str,
    *,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Request a clean stop for a loop run and persist the reason."""
    _ensure_tables(conn)
    ts = now_iso if now_iso is not None else _now_iso()
    with _write_tx(conn):
        cur = conn.execute(
            """UPDATE loop_runs
               SET status = CASE WHEN status = 'running' THEN 'stopped_manual' ELSE status END,
                   stop_reason = COALESCE(stop_reason, ?),
                   updated_at = ?,
                   ended_at = COALESCE(ended_at, ?)
             WHERE run_id = ?""",
            (reason, ts, ts, run_id),
        )
        if cur.rowcount == 0:
            raise ValueError(f"Unknown loop run: {run_id!r}")
    row = get_loop_run(conn, run_id)
    assert row is not None
    return row


def _update_loop_progress(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    spent_usd: float,
    elapsed_active_sec: float,
    consecutive_failures: int,
    now_iso: str,
    status: str | None = None,
    stop_reason: str | None = None,
    ended: bool = False,
    cost_state: tuple[str | None, Sequence[str]] | None = None,
) -> None:
    """Write run progress in ONE UPDATE; with cost_state, spend and its certainty together.

    A reader on another connection therefore never sees a spent_usd that disagrees with
    the stored cost_status or unknown_cost_operations_json.
    """
    if cost_state is not None:
        cost_sql = "cost_status = ?, unknown_cost_operations_json = ?,"
        cost_args: tuple[Any, ...] = (cost_state[0], json.dumps(list(cost_state[1])))
    else:
        cost_sql, cost_args = "", ()
    with _write_tx(conn):
        if status is not None:
            conn.execute(
                f"""UPDATE loop_runs
                   SET spent_usd = ?,
                       {cost_sql}
                       elapsed_active_sec = ?,
                       consecutive_failures = ?,
                       status = CASE WHEN status = 'running' THEN ? ELSE status END,
                       stop_reason = COALESCE(stop_reason, ?),
                       updated_at = ?,
                       ended_at = CASE WHEN ? THEN COALESCE(ended_at, ?) ELSE ended_at END
                 WHERE run_id = ?""",
                (
                    float(spent_usd),
                    *cost_args,
                    float(elapsed_active_sec),
                    int(consecutive_failures),
                    status,
                    stop_reason,
                    now_iso,
                    1 if ended else 0,
                    now_iso,
                    run_id,
                ),
            )
        else:
            conn.execute(
                f"""UPDATE loop_runs
                   SET spent_usd = ?,
                       {cost_sql}
                       elapsed_active_sec = ?,
                       consecutive_failures = ?,
                       updated_at = ?
                 WHERE run_id = ?""",
                (
                    float(spent_usd),
                    *cost_args,
                    float(elapsed_active_sec),
                    int(consecutive_failures),
                    now_iso,
                    run_id,
                ),
            )


def goal_control_problem(conn: sqlite3.Connection, goal_id: str) -> tuple[str, str] | None:
    """(code, detail) when `pitloop goal stop` holds this goal, or its control is unreadable.

    Read by goal ID, so it also covers a loop whose tasks are not linked yet. Only a database
    without the control table reads as never stopped; any other failure is reported (fail closed).
    """
    try:
        row = conn.execute(
            "SELECT state, control_version FROM goal_execution_controls WHERE goal_id = ?", (goal_id,),
        ).fetchone()
    except sqlite3.Error as error:
        if str(error).startswith("no such table: goal_execution_controls"):
            return None
        return "goal_control_unreadable", f"goal_execution_controls: {type(error).__name__}: {error}"
    if row is None or row[0] != "stopped":
        return None
    return "goal_stopped", (
        f"goal {goal_id} is stopped (control version {row[1]}); run 'pitloop goal resume' first"
    )


def _loop_repo_key(repo_root: Path | str) -> str:
    """The canonical repo_root every loop restart table is keyed by."""
    return str(Path(repo_root).expanduser().resolve())


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,),
    ).fetchone() is not None


def _repo_git(repo_root: str, *args: str) -> str | None:
    """Stripped stdout of a read-only git command, or None when it fails or cannot run."""
    try:
        res = subprocess.run(
            ["git", "-C", repo_root, *args], capture_output=True, text=True, timeout=30.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout.strip() if res.returncode == 0 else None


def _is_ancestor(repo_root: str, sha: str, descendant: str) -> bool:
    return _repo_git(repo_root, "merge-base", "--is-ancestor", sha, descendant) is not None


# --- wave lease: one live run per (repo_root, wave_branch) ---

_PID_LOOKUP_TIMEOUT_SEC = 2.0


def process_started_at(pid: int) -> str | None:
    """A stable start-time token for a live PID, or None when it cannot be read.

    Linux reads /proc/<pid>/stat field 22; other POSIX systems ask `ps`. The `ps` text is pinned
    to the C locale and UTC, so a different shell environment never looks like a different process.
    """
    if sys.platform.startswith("linux"):
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        # comm (field 2) may hold spaces and parentheses: field 3 starts after the LAST ")".
        fields = raw[raw.rfind(")") + 1:].split()
        return f"proc:{fields[19]}" if len(fields) > 19 and fields[19].isdigit() else None
    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True,
            timeout=_PID_LOOKUP_TIMEOUT_SEC, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = " ".join(res.stdout.split())
    return f"ps:{text}" if res.returncode == 0 and text else None


def _process_proven_dead(pid: Any, pid_started_at: Any) -> bool:
    """True only on proof: the PID is gone, or it now belongs to a process with another start time.

    A permission error, an unreadable start time, or a malformed record is never proof.
    """
    if os.name != "posix" or type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        return False
    current = process_started_at(pid)
    return bool(current and pid_started_at and current != pid_started_at)


def acquire_wave_lease(
    conn: sqlite3.Connection, *, run_id: str, goal_id: str, repo_root: str, wave_branch: str, now_iso: str,
) -> str | None:
    """Take the lease on (repo_root, wave_branch); None on success, else why it is refused.

    A lease is reclaimed only when its owner process is proven dead. Heartbeat age never counts:
    a blocking critic call can hold the heartbeat still for a long time.
    """
    pid = os.getpid()
    pid_started_at = process_started_at(pid)
    key = (repo_root, wave_branch)
    for _attempt in range(3):
        with _write_tx(conn):
            conn.execute(
                "INSERT INTO loop_wave_leases (repo_root, wave_branch, run_id, goal_id, pid, "
                "pid_started_at, started_at, heartbeat_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(repo_root, wave_branch) DO NOTHING",
                (*key, run_id, goal_id, pid, pid_started_at, now_iso, now_iso),
            )
            owner = conn.execute(
                "SELECT run_id, goal_id, pid, pid_started_at, heartbeat_at FROM loop_wave_leases "
                "WHERE repo_root = ? AND wave_branch = ?", key,
            ).fetchone()
        if owner[0] == run_id:
            return None
        # Checked outside the write lock: the lookup can wait on `ps`.
        if not _process_proven_dead(owner[2], owner[3]):
            return (
                f"wave_lease_held: {wave_branch} is driven by run {owner[0]} (goal {owner[1]}, "
                f"pid {owner[2]}, last heartbeat {owner[4]}); wait for it or stop it first"
            )
        with _write_tx(conn):
            # Compare-and-delete: another run may have reclaimed the lease in the meantime.
            reclaimed = conn.execute(
                "DELETE FROM loop_wave_leases WHERE repo_root = ? AND wave_branch = ? "
                "AND run_id = ? AND pid = ? AND pid_started_at IS ?",
                (*key, owner[0], owner[2], owner[3]),
            ).rowcount
            if reclaimed and _has_table(conn, "loop_questions"):
                conn.execute(
                    "UPDATE loop_questions SET status = 'expired' WHERE run_id = ? AND status = 'pending'",
                    (owner[0],),
                )
    return f"wave_lease_contended: other runs keep taking {wave_branch}; try again"


def _refresh_wave_lease(conn: sqlite3.Connection, run_id: str, now_iso: str) -> bool:
    """Move the heartbeat; False when this run no longer owns a lease."""
    with _write_tx(conn):
        return conn.execute(
            "UPDATE loop_wave_leases SET heartbeat_at = ? WHERE run_id = ?", (now_iso, run_id),
        ).rowcount > 0


def _releases_wave_lease(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Fix the run ID up front; cancel that run's open questions and drop its lease however the loop ends."""

    @functools.wraps(fn)
    def wrapper(
        conn: sqlite3.Connection, envelope: GoalEnvelope, *, run_id: str | None = None, **options: Any,
    ) -> dict[str, Any]:
        run_id = run_id or new_loop_run_id(envelope.goal_id)
        try:
            return fn(conn, envelope, run_id=run_id, **options)
        finally:
            now_iso_fn = options.get("now_iso_fn") or _utc_now_iso
            try:
                if _has_table(conn, "loop_questions"):
                    cancel_pending_questions(conn, run_id=run_id, now_iso=_aware_utc(now_iso_fn()).isoformat())
            except Exception as error:  # never mask the loop's own result or exception
                print(f"pitloop: could not cancel the open questions of {run_id}: {error}", file=sys.stderr)
            try:
                if _has_table(conn, "loop_wave_leases"):
                    with _write_tx(conn):
                        conn.execute("DELETE FROM loop_wave_leases WHERE run_id = ?", (run_id,))
            except sqlite3.Error as error:  # never mask the loop's own result or exception
                print(f"pitloop: could not release the wave lease of {run_id}: {error}", file=sys.stderr)

    return wrapper


# --- stable wave base ---


def load_wave_base(conn: sqlite3.Connection, repo_root: Path | str, wave_branch: str) -> str | None:
    """The base this wave branch was first cut from, while the branch still contains it."""
    if not _has_table(conn, "loop_wave_bases"):
        return None
    repo_key = _loop_repo_key(repo_root)
    row = conn.execute(
        "SELECT base_sha FROM loop_wave_bases WHERE repo_root = ? AND wave_branch = ?", (repo_key, wave_branch),
    ).fetchone()
    if row is None or not _is_ancestor(repo_key, str(row[0]), f"refs/heads/{wave_branch}"):
        return None  # no such wave branch (yet), or it was recreated from somewhere else
    return str(row[0])


def _record_wave_base(conn: sqlite3.Connection, envelope: GoalEnvelope, repo_key: str, now_iso: str) -> None:
    """Pin the envelope base for a new wave; an existing wave keeps the base it already has."""
    if load_wave_base(conn, repo_key, envelope.wave_branch) is not None:
        return
    wave_ref = f"refs/heads/{envelope.wave_branch}"
    if (
        _repo_git(repo_key, "rev-parse", "--verify", "--quiet", wave_ref) is not None
        and not _is_ancestor(repo_key, envelope.base_sha, wave_ref)
    ):
        return  # an older wave whose real base is unknown: never pin a wrong one
    with _write_tx(conn):
        conn.execute(
            "INSERT INTO loop_wave_bases (repo_root, wave_branch, base_sha, goal_id, created_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(repo_root, wave_branch) DO UPDATE SET "
            "base_sha = excluded.base_sha, goal_id = excluded.goal_id, created_at = excluded.created_at",
            (repo_key, envelope.wave_branch, envelope.base_sha, envelope.goal_id, now_iso),
        )


# --- merge receipts and author log ---

_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def compute_task_spec_sha256(task: Any) -> str:
    """Canonical hash of a task contract: an envelope task and its stored row hash the same.

    Path order and surrounding whitespace never count, matching the loop's contract check.
    """
    payload = [
        str(task.task_id).strip(), (task.goal or "").strip(), sorted(str(p) for p in task.allowed_paths),
        (task.acceptance_cmd or "").strip(), int(task.tier),
    ]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def record_task_author(
    conn: sqlite3.Connection, *, run_id: str, project: str, repo_root: Path | str, goal_id: str,
    wave_branch: str, task_id: str, round_num: int, harness: str, model: str | None,
    custom: Mapping[str, Any] | None = None, now_iso: str | None = None,
) -> None:
    """Append one author row; call it right BEFORE every worker spawn.

    The provider is "unknown" whenever the harness and model prove no vendor.
    """
    from .harnesses import resolve_model_provider

    resolved_model = (model or "").strip() or "auto"
    provider, _evidence = resolve_model_provider(harness, resolved_model, custom=custom, role="worker")
    with _write_tx(conn):
        conn.execute(
            "INSERT INTO loop_task_authors (run_id, project, repo_root, goal_id, wave_branch, task_id, "
            "round_num, harness, resolved_model, provider, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, project, _loop_repo_key(repo_root), goal_id, wave_branch, task_id, int(round_num),
             harness, resolved_model, provider or "unknown", now_iso or _now_iso()),
        )


def _normalize_merge_result(result: Any) -> tuple[bool, str, dict[str, Any]]:
    """Accept a legacy (ok, message) or an (ok, message, metadata) merge_fn result."""
    ok, message, *rest = result
    if len(rest) > 1 or (rest and rest[0] is not None and not isinstance(rest[0], Mapping)):
        raise TypeError("merge_fn must return (ok, message) or (ok, message, metadata mapping)")
    return bool(ok), str(message), dict(rest[0] or {}) if rest else {}


def _record_task_merge(
    conn: sqlite3.Connection, envelope: GoalEnvelope, scope: tuple[str, str, str, str], task: LoopTaskSpec,
    metadata: Mapping[str, Any], *, run_id: str, now_iso: str,
) -> None:
    """Store a merge receipt. A legacy merge_fn names no merge commit, so it leaves no receipt."""
    merge_sha = str(metadata.get("merge_commit_sha") or "").strip().lower()
    if not _FULL_SHA_RE.fullmatch(merge_sha):
        return
    with _write_tx(conn):
        conn.execute(
            "INSERT INTO loop_task_merges (project, repo_root, goal_id, wave_branch, task_id, candidate_sha, "
            "merge_commit_sha, base_sha, task_spec_sha256, is_repair, run_id, merged_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(project, repo_root, goal_id, wave_branch, task_id) DO UPDATE SET "
            "candidate_sha = excluded.candidate_sha, merge_commit_sha = excluded.merge_commit_sha, "
            "base_sha = excluded.base_sha, task_spec_sha256 = excluded.task_spec_sha256, "
            "is_repair = excluded.is_repair, run_id = excluded.run_id, merged_at = excluded.merged_at",
            (*scope, task.task_id, metadata.get("candidate_sha"), merge_sha,
             metadata.get("base_sha") or envelope.base_sha, compute_task_spec_sha256(task),
             1 if metadata.get("is_repair") else 0, run_id, now_iso),
        )


# --- goal repair ledger ---

GOAL_REPAIR_STATUSES = ("accepted", "running", "merged", "failed", "parked", "cancelled")
_OPEN_REPAIR_STATUSES = ("accepted", "running")
# Park reasons that say nobody could finish the repair, not that its work was refused.
_UNFINISHED_PARKS = ("critic_ask_human", "executor_policy_violation", "quota_")
_GOAL_REPAIR_COLUMNS = (
    "project", "repo_root", "goal_id", "wave_branch", "repair_index", "repair_task_id", "spec_json", "spec_sha256",
    "question_id", "run_id", "status", "created_at", "updated_at",
)


def ensure_loop_goal_repairs_table(conn: sqlite3.Connection) -> None:
    """Create the repair ledger on a fresh or older database; idempotent, never commits a caller."""
    if schema_is_current(conn, LOOP_GOAL_REPAIRS_DDL):
        assert_database_not_retired(conn)
        return
    with ddl_transaction(conn):
        execute_ddl_script(conn, LOOP_GOAL_REPAIRS_DDL)


def _goal_repair_status(value: str) -> str:
    if value not in GOAL_REPAIR_STATUSES:
        raise ValueError(f"invalid goal repair status {value!r}; expected one of {', '.join(GOAL_REPAIR_STATUSES)}")
    return value


def list_goal_repairs(
    conn: sqlite3.Connection, *, project: str, repo_root: Path | str, goal_id: str, wave_branch: str,
) -> list[dict[str, Any]]:
    """Every accepted repair of exactly this scope, first to last; none on a database without the ledger."""
    if not _has_table(conn, "loop_goal_repairs"):
        return []
    return _fetch_dicts(conn.execute(
        f"SELECT {', '.join(_GOAL_REPAIR_COLUMNS)} FROM loop_goal_repairs WHERE project = ? AND repo_root = ? "
        "AND goal_id = ? AND wave_branch = ? ORDER BY repair_index",
        (project, _loop_repo_key(repo_root), goal_id, wave_branch),
    ))


def goal_repair_task_id(scope: tuple[str, str, str, str], repair_index: int) -> str:
    """A legal task ID that is unique for (project, repo_root, goal_id, wave_branch) and the repair."""
    return f"goal-repair-{hashlib.sha256(chr(0).join(scope).encode('utf-8')).hexdigest()[:8]}-{repair_index}"


def _goal_repair_task(
    envelope: GoalEnvelope, task_id: str, spec: Mapping[str, Any], merged_tasks: Sequence[str],
) -> LoopTaskSpec:
    """The task of one repair. It depends on all merged work, so it is cut from the wave tip, and its
    tier is never below 2 or below the goal's highest one, so it never skips the critic."""
    return LoopTaskSpec(
        task_id=task_id, goal=spec["goal"], allowed_paths=tuple(spec["allowed_paths"]),
        acceptance_cmd=spec["acceptance_cmd"], depends_on=tuple(merged_tasks),
        tier=max(2, spec.get("tier", 2), *(task.tier for task in envelope.tasks)),
        fast_acceptance_cmd=spec.get("fast_acceptance_cmd"), executor=spec["executor"],
    )


def _stored_goal_repair(
    envelope: GoalEnvelope, row: Mapping[str, Any], merged_tasks: Sequence[str],
) -> tuple[LoopTaskSpec | None, str | None]:
    """(the exact task a ledger row accepted, None), or (None, why it cannot be trusted)."""
    try:
        task = _goal_repair_task(
            envelope, row["repair_task_id"], parse_goal_repair_spec(row["spec_json"]), merged_tasks)
    except QuestionRefused as refused:
        return None, f"stored repair spec is unusable: {refused}"
    if compute_task_spec_sha256(task) != row["spec_sha256"]:
        return None, "repair spec changed after it was accepted"
    return task, None


def _accept_goal_repair(
    conn: sqlite3.Connection, scope: tuple[str, str, str, str], *, repair_index: int, task: LoopTaskSpec,
    question_id: str, run_id: str, now_iso: str,
) -> dict[str, Any]:
    """Count and store one repair. Call it before anything can launch: a crash never gives a round back."""
    spec = {
        "goal": task.goal, "allowed_paths": list(task.allowed_paths), "acceptance_cmd": task.acceptance_cmd,
        "fast_acceptance_cmd": task.fast_acceptance_cmd, "executor": task.executor, "tier": task.tier,
    }
    row = dict(zip(_GOAL_REPAIR_COLUMNS, (
        *scope, repair_index, task.task_id, json.dumps(spec, sort_keys=True, ensure_ascii=False),
        compute_task_spec_sha256(task), question_id, run_id, "accepted", now_iso, now_iso,
    )))
    ensure_loop_goal_repairs_table(conn)
    with _write_tx(conn):
        conn.execute(
            f"INSERT INTO loop_goal_repairs ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )
    return row


def _set_goal_repair_status(
    conn: sqlite3.Connection, scope: tuple[str, str, str, str], repair_task_id: str, status: str, now_iso: str,
) -> None:
    with _write_tx(conn):
        conn.execute(
            "UPDATE loop_goal_repairs SET status = ?, updated_at = ? WHERE project = ? AND repo_root = ? "
            "AND goal_id = ? AND wave_branch = ? AND repair_task_id = ?",
            (_goal_repair_status(status), now_iso, *scope, repair_task_id),
        )


def _repair_receipt_problem(
    conn: sqlite3.Connection, scope: tuple[str, str, str, str], receipt: Mapping[str, Any],
) -> str | None:
    """A repair receipt must match its accepted repair, once the repair ledger exists."""
    if not _has_table(conn, "loop_goal_repairs"):
        return None  # ancestry on the wave branch is the only evidence so far
    known = {row[0] for row in conn.execute(
        "SELECT spec_sha256 FROM loop_goal_repairs WHERE project = ? AND repo_root = ? AND goal_id = ? "
        "AND wave_branch = ? AND repair_task_id = ?", (*scope, receipt["task_id"]),
    )}
    if not known:
        return "repair receipt has no accepted repair in loop_goal_repairs"
    return None if receipt["task_spec_sha256"] in known else "repair spec changed after it merged"


def _stored_spec_sha256(conn: sqlite3.Connection, project: str, task_id: str) -> str | None:
    rows = _fetch_dicts(conn.execute(
        "SELECT goal, allowed_paths_json, acceptance_cmd, tier FROM tasks WHERE project = ? AND task_id = ?",
        (project, task_id),
    ))
    if not rows:
        return None
    try:
        return compute_task_spec_sha256(LoopTaskSpec(
            task_id=task_id, goal=rows[0]["goal"], allowed_paths=tuple(json.loads(rows[0]["allowed_paths_json"])),
            acceptance_cmd=rows[0]["acceptance_cmd"], tier=rows[0]["tier"],
        ))
    except (TypeError, ValueError):
        return None


def _unreceipted_wave_merge(
    conn: sqlite3.Connection, envelope: GoalEnvelope, project: str, repo_key: str, task_id: str,
) -> str | None:
    """The merge commit of a task that reached this wave but lost its receipt to a crash.

    The merge queue's undo command ends with the full merge SHA. A merge that is not on this
    wave branch, or that its base already contained, belongs to other work and is ignored.
    """
    for (undo_cmd,) in conn.execute(
        "SELECT undo_cmd FROM decisions WHERE category = 'wave_merge' AND project = ? AND task_id = ? "
        "AND status <> 'undone' ORDER BY decision_id DESC", (project, task_id),
    ).fetchall():
        sha = (str(undo_cmd or "").split() or [""])[-1].lower()
        if (
            _FULL_SHA_RE.fullmatch(sha)
            and _is_ancestor(repo_key, sha, f"refs/heads/{envelope.wave_branch}")
            and not _is_ancestor(repo_key, sha, envelope.base_sha)
        ):
            return sha
    return None


def _check_wave_receipts(
    conn: sqlite3.Connection, envelope: GoalEnvelope, scope: tuple[str, str, str, str],
    *, run_id: str, now_iso: str,
) -> tuple[list[str], list[str]]:
    """(tasks already merged on this wave, every integrity problem) before any worker launches."""
    project, repo_key, _goal_id, wave_branch = scope
    wave_ref = f"refs/heads/{wave_branch}"
    tasks = {task.task_id: task for task in envelope.tasks}
    receipts = {row["task_id"]: row for row in _fetch_dicts(conn.execute(
        "SELECT * FROM loop_task_merges WHERE project = ? AND repo_root = ? AND goal_id = ? AND wave_branch = ? "
        "ORDER BY merged_at, task_id", scope,
    ))}
    problems: list[str] = []
    for task_id, receipt in receipts.items():
        sha = str(receipt["merge_commit_sha"])
        found: list[str] = []
        if _repo_git(repo_key, "cat-file", "-e", f"{sha}^{{commit}}") is None:
            found.append(f"merge commit {sha[:12]} is missing")
        elif not _is_ancestor(repo_key, sha, wave_ref):
            found.append(f"merge commit {sha[:12]} is not on {wave_branch}")
        if receipt["is_repair"]:
            repair_problem = _repair_receipt_problem(conn, scope, receipt)
            if repair_problem:
                found.append(repair_problem)
        elif task_id not in tasks:
            found.append("merged task is no longer in the goal file")
        elif compute_task_spec_sha256(tasks[task_id]) != receipt["task_spec_sha256"]:
            found.append("task spec changed after it merged")
        if found:
            problems.append(f"{task_id}: {', '.join(found)}")

    reconciled: list[tuple[LoopTaskSpec, str, bool]] = []
    for task_id, task in tasks.items():
        if task_id in receipts:
            continue
        sha = _unreceipted_wave_merge(conn, envelope, project, repo_key, task_id)
        if sha is None:
            continue
        if _stored_spec_sha256(conn, project, task_id) == compute_task_spec_sha256(task):
            reconciled.append((task, sha, False))
        else:
            problems.append(
                f"{task_id}: merge commit {sha[:12]} is on {wave_branch}, but the stored task contract "
                "does not match the goal file"
            )
    # The same crash window for a repair, whose contract is in the ledger and not in the goal file.
    for row in list_goal_repairs(
        conn, project=project, repo_root=repo_key, goal_id=envelope.goal_id, wave_branch=wave_branch,
    ) if envelope.has_goal_gate else ():
        task_id = row["repair_task_id"]
        if task_id in receipts or row["status"] not in _OPEN_REPAIR_STATUSES:
            continue
        sha = _unreceipted_wave_merge(conn, envelope, project, repo_key, task_id)
        if sha is None:
            continue
        repair, problem = _stored_goal_repair(envelope, row, ())
        if repair is not None and _stored_spec_sha256(conn, project, task_id) != row["spec_sha256"]:
            repair, problem = None, "the stored task contract does not match the accepted repair"
        if repair is not None:
            reconciled.append((repair, sha, True))
        else:
            problems.append(f"{task_id}: merge commit {sha[:12]} is on {wave_branch}, but {problem}")
    if problems:
        return [], problems
    for task, sha, is_repair in reconciled:
        _record_task_merge(
            conn, envelope, scope, task,
            {"merge_commit_sha": sha, "candidate_sha": _repo_git(repo_key, "rev-parse", "--verify", f"{sha}^2"),
             "is_repair": is_repair},
            run_id=run_id, now_iso=now_iso,
        )
    done = dict.fromkeys((*receipts, *(task.task_id for task, _sha, _repair in reconciled)))
    return [tid for tid in tasks if tid in done] + [tid for tid in done if tid not in tasks], []


def _format_critic_feedback(
    round_num: int,
    blockers: Sequence[dict[str, Any]],
    summary: str,
) -> str:
    lines = [f"Critic requested changes in round {round_num}: {summary}".strip()]
    for idx, finding in enumerate(blockers, start=1):
        title = finding.get("title") or finding.get("detail") or "blocker"
        location = finding.get("file_path") or ""
        if location and finding.get("line_number"):
            location = f"{location}:{finding['line_number']}"
        detail = finding.get("detail") or ""
        suggested = finding.get("suggested_fix") or ""
        entry = f"{idx}. [{finding.get('category', 'general')}] {title}"
        if location:
            entry += f" ({location})"
        if detail and detail != title:
            entry += f": {detail}"
        if suggested:
            entry += f" | Fix: {suggested}"
        lines.append(entry)
    return "\n".join(lines)


def load_planner_rulings(
    conn: sqlite3.Connection, *, project: str, repo_root: Path | str, goal_id: str, wave_branch: str, task_id: str,
) -> list[dict[str, Any]]:
    """The planner's answers to reviewer questions of exactly this scope, oldest first."""
    if not _has_table(conn, "loop_questions"):
        return []
    return [row for row in list_answered_rulings(
        conn, project=project, repo_root=repo_root, goal_id=goal_id, wave_branch=wave_branch, task_id=task_id,
    ) if row["kind"] == "critic_ask"]


def format_planner_rulings(rulings: Sequence[Mapping[str, Any]]) -> str:
    """The block that gives a worker and its critic the same settled answers ("" without any)."""
    if not rulings:
        return ""
    lines = ["Planner rulings for this task. They settle these reviewer questions: follow them, never ask them again."]
    for idx, ruling in enumerate(rulings, start=1):
        lines.append(f"{idx}. [{ruling['question_id']}] Question: {question_summary(ruling)}")
        lines.append(f"   Ruling by {ruling['answered_by']} at {ruling['answered_at']}:")
        lines.extend(f"   {line}" for line in str(ruling["answer_text"]).strip().splitlines())
    return "\n".join(lines)


def _question_deadline(now: datetime, timeout_sec: float) -> datetime:
    """The deadline rounded UP to a whole second: the store drops fractions, which would cut the wait."""
    deadline = now.astimezone(timezone.utc) + timedelta(seconds=timeout_sec)
    if deadline.microsecond:
        deadline = deadline.replace(microsecond=0) + timedelta(seconds=1)
    return deadline


def _ask_blocker_feedback(question: Mapping[str, Any]) -> str | None:
    """Fix instructions for the ordinary blockers that arrived in the same review as this question."""
    payload = json.loads(question["question_json"])
    blockers = payload.get("blockers") or []
    if not blockers:
        return None
    return _format_critic_feedback(question["round_num"], blockers, str(payload.get("review_summary") or ""))


@dataclass(frozen=True)
class _PausedTask:
    """One task that waits for a planner's answer, with all it needs to repeat the round it asked in."""

    question_id: str
    expires_at: datetime
    round_num: int  # completed fix rounds; the round that asked is not one of them
    prev_tree_hash: str | None
    prev_blocker_count: int | None
    active_task: LoopTaskSpec
    tried_executors: tuple[str, ...]
    failover_reason: str | None
    feedback: str | None = None


def _detect_tree_hash_changed(
    worker_result: dict[str, Any],
    *,
    prev_tree_hash: str | None,
    base_sha: str,
) -> tuple[bool, str | None]:
    raw_tree = worker_result.get("tree_hash")
    tree_hash = str(raw_tree) if raw_tree is not None else None
    if "tree_hash_changed" in worker_result:
        return bool(worker_result["tree_hash_changed"]), tree_hash
    if "base_tree_hash" in worker_result and worker_result["base_tree_hash"] is not None:
        base_tree = str(worker_result["base_tree_hash"])
        return (tree_hash is not None and tree_hash != base_tree), tree_hash
    if prev_tree_hash is not None:
        return (tree_hash is not None and tree_hash != prev_tree_hash), tree_hash
    if tree_hash is None or not tree_hash.strip():
        return False, tree_hash
    return (tree_hash != base_sha), tree_hash


# --- final goal gate ---

_GATE_REASON_CHARS = 4000


def _gate_report(value: Any) -> dict[str, Any]:
    """A probe or verification report as a plain dict; anything else is no report."""
    payload = value.to_dict() if callable(getattr(value, "to_dict", None)) else value
    if not isinstance(payload, Mapping):
        raise TypeError(f"expected a report, got {type(value).__name__}")
    return dict(payload)


def _gate_names(value: Any) -> str:
    return ", ".join(str(item) for item in value) if isinstance(value, (list, tuple)) else ""


def _gate_reason(label: str, *parts: tuple[str, str]) -> str:
    """One bounded, redacted stop reason. The names come first, so a cut only shortens the prose."""
    text = "; ".join(f"{title}: {detail}" if title else detail for title, detail in parts if detail)
    return redact_secret(f"{label}: {text or 'no reason was given'}")[:_GATE_REASON_CHARS]


def _call_goal_verify(goal_verify_fn: Callable[..., Any], run_id: str) -> Any:
    """Call goal_verify_fn(run_id), or goal_verify_fn() when it takes no argument."""
    try:
        inspect.signature(goal_verify_fn).bind(run_id)
    except TypeError:
        return goal_verify_fn()
    except ValueError:  # a builtin without a signature
        pass
    return goal_verify_fn(run_id)


@_releases_wave_lease
def run_unattended_loop(
    conn: sqlite3.Connection,
    envelope: GoalEnvelope,
    *,
    run_id: str | None = None,
    worker_fn: Callable[[LoopTaskSpec, int, str | None], dict[str, Any]],
    verify_fn: Callable[[LoopTaskSpec], dict[str, Any]],
    critic_fn: Callable[[LoopTaskSpec, int], dict[str, Any]] | None = None,
    merge_fn: Callable[[LoopTaskSpec, str], tuple[bool, str] | tuple[bool, str, Mapping[str, Any]]],
    clock: Callable[[], float] = time.monotonic,
    now_iso_fn: Callable[[], str] | None = None,
    hook_hash_fn: Callable[[], str] | None = None,
    wall_clock_fn: Callable[[], float] = time.time,
    quota_check_fn: Callable[[str], tuple[bool, str, str | None]] | None = None,
    cooldown_path: Path | None = None,
    cooldown_ttl_sec: int = DEFAULT_FAILOVER_COOLDOWN_SEC,
    custom_harnesses: Mapping[str, Any] | None = None,
    failover_registry: Mapping[str, Any] | None = None,
    failover_chain_fn: Callable[[str], Sequence[str]] | None = None,
    failover_mode: str | None = None,
    resolve_executor_fn: Callable[[LoopTaskSpec], str] | None = None,
    policy_check_fn: Callable[[LoopTaskSpec, str | None], str | None] | None = None,
    deliver_question_fn: Callable[[sqlite3.Connection, str], tuple[bool, Any]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    poll_interval_sec: float = DEFAULT_QUESTION_POLL_SEC,
    capability_probe_fn: Callable[[], Any] | None = None,
    goal_verify_fn: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Execute a validated goal DAG unattended inside hard limits onto wave_branch.

    Restart: one live run holds the lease on (repo_root, wave_branch). Tasks whose merge receipt
    still proves out are not launched again; a receipt that does not ends the run as
    "failed_wave_integrity" before any worker launches. A `merge_fn` that accepts `with_receipt`
    is asked for (ok, message, metadata), whose `merge_commit_sha` becomes that receipt. A
    `worker_fn` with `records_task_authors = True` writes its own author rows.

    Failover options (all keyword-only; omitting them keeps the legacy behavior and writes no
    cooldown file):

    * `cooldown_path`: when set, an active provider-family cooldown skips a doomed launch, and a
      confirmed quota error records one (`cooldown_ttl_sec`).
    * `failover_chain_fn(current_executor)`: when given it always supplies the chain; otherwise
      `envelope.failover_executors` runs verbatim.
    * `resolve_executor_fn(task)`: the executor each task starts on (for example an active override).
    * `failover_mode`: a label printed in the one-line switch notice on stderr.
    * A `worker_fn` that accepts `failover_reason` receives "quota_exceeded" once the task switched tools.

    `policy_check_fn(task, failover_reason)` says why that task may not launch on `task.executor` under
    the goal policy. Without it the envelope policy is checked with the model unproven. A refusal parks
    the task as "executor_policy_violation" without a retry or a fix round.

    Reviewer questions: without `envelope.owner_planner` an "ask" finding parks its task at once as
    "critic_ask_human". With one, the question goes to that planner (`deliver_question_fn(conn, question_id)`
    returns (delivered, receipt or reason)) and only that task waits; the other tasks keep running.
    An answer repeats the round that asked, so it costs no fix round. With nothing else to run the loop
    polls every `poll_interval_sec` (at most MAX_QUESTION_POLL_SEC) and checks every goal guard each time.

    Goal gate: only a goal that declares [[checks]] or a result has one, and it needs `goal_verify_fn`.

    * `capability_probe_fn()` runs before the first worker and returns a CapabilityProbeResult (or its
      dict). Anything but "ready" ends the run as "could_not_check" with no worker. Without it the loop
      runs `run_capability_probe` on the envelope itself.
    * `goal_verify_fn(run_id)` runs once every task is on the wave and returns a GoalVerificationReport (or
      its dict): "pass" completes the run, "fail" ends it as "failed_goal_check", and everything else,
      also an exception, as "could_not_check". The wave branch stays as it is in all three cases.

    Goal repair: a "fail" first asks `envelope.owner_planner` for a repair while fewer than
    `envelope.max_goal_repair_rounds` repairs are in loop_goal_repairs. The repair is counted and stored
    before it runs, cut from the wave tip at tier 2 or higher, and goes through the same policy, verify,
    critic, and merge steps as a task. Then the whole gate runs again. A repair that does not merge ends
    the run as "failed_goal_check". A run that ended in the middle of a repair resumes that same repair.
    """
    validate_goal_envelope(envelope)
    if is_autonomous_action_allowed("merge_to_main"):
        raise LoopBreakerTripped("Autonomous merge_to_main must never be allowed")
    runtime = resolve_loop_runtime(envelope.isolation)
    if critic_fn is None:
        from .critic import should_run_critic

        needs_critic = [t.task_id for t in envelope.tasks if should_run_critic(t.tier)[0]]
        if needs_critic:
            # Fail closed before any worker or merge: a Tier 2/3 task never merges unreviewed.
            raise EnvelopeValidationError(
                "critic_fn is required for Tier 2/3 tasks: " + ", ".join(needs_critic)
            )
    if envelope.has_goal_gate and goal_verify_fn is None:
        raise EnvelopeValidationError(
            "goal_verify_fn is required for a goal that declares [[checks]] or a result"
        )
    if hook_hash_fn is None and envelope.hook_paths:
        watched = tuple(envelope.hook_paths)

        def hook_hash_fn() -> str:
            return compute_hook_set_hash(watched)

    get_now_iso = now_iso_fn if now_iso_fn is not None else _utc_now_iso
    run_id = create_loop_run(conn, envelope, now_iso=get_now_iso(), run_id=run_id)
    repo_key = _loop_repo_key(envelope.repo_root)
    project = envelope.project or Path(repo_key).name
    receipt_scope = (project, repo_key, envelope.goal_id, envelope.wave_branch)
    effective_mode = failover_mode or ("explicit" if envelope.failover_executors else "derived")

    def _cooldown_now() -> datetime | None:
        """The injected clock as an aware UTC datetime; None lets the store read the real clock."""
        if now_iso_fn is None:
            return None
        return _aware_utc(now_iso_fn())

    def _effective_failover_chain(current_exec: str) -> tuple[str, ...]:
        if failover_chain_fn is not None:
            return tuple(failover_chain_fn(current_exec))
        return tuple(envelope.failover_executors)

    def _announce_switch(from_exec: str, to_exec: str, reason_label: str) -> None:
        print(
            f"pitloop: loop failover (mode={effective_mode}): {from_exec} -> {to_exec} ({reason_label})",
            file=sys.stderr, flush=True,
        )

    def _load_cooldowns() -> dict[str, Any]:
        if cooldown_path is None:
            return {}
        return load_active_cooldowns(path=cooldown_path, now=_cooldown_now())
    breakers = CircuitBreakerTracker(conn)

    def _policy_problem(candidate: LoopTaskSpec, failover_reason: str | None) -> str | None:
        try:
            if policy_check_fn is not None:
                return policy_check_fn(candidate, failover_reason)
            return check_goal_executor_policy(
                envelope.executor_policy, candidate.executor, None, custom_harnesses=custom_harnesses,
            )
        except Exception as error:  # fail closed: an unprovable policy never launches
            return f"the policy check failed: {type(error).__name__}: {error}"

    def _next_executor(
        current: LoopTaskSpec, current_exec: str, chain: Sequence[str], tried: Sequence[str],
        cooling: Sequence[str],
    ) -> tuple[str | None, str | None]:
        return select_policy_permitted(
            chain,
            lambda remaining: select_failover_executor(
                current_exec, remaining, tried, cooling_down=cooling,
                custom=custom_harnesses, registry=failover_registry,
            ),
            lambda name: _policy_problem(replace(current, executor=name), "quota_exceeded"),
            custom_harnesses=custom_harnesses,
        )

    def _policy_park(task_id: str, detail: str) -> str:
        reason = f"executor_policy_violation: {detail}"[:500]
        breakers.record_hard_trip(run_id, task_id, "executor_policy_violation", reason, get_now_iso())
        return reason

    effective_quota_fn = quota_check_fn
    if effective_quota_fn is None and (
        envelope.max_session_pct is not None or envelope.max_weekly_pct is not None
    ):
        from .quota import QuotaEvaluator

        _evaluator = QuotaEvaluator()

        def effective_quota_fn(executor: str) -> tuple[bool, str, str | None]:
            return _evaluator.check_executor(
                executor,
                max_session_pct=envelope.max_session_pct,
                max_weekly_pct=envelope.max_weekly_pct,
            )

    topo_order = _topological_order(envelope.tasks)
    # A goal repair joins tasks_by_id while the loop runs; goal_task_ids stays the goal file's own tasks.
    tasks_by_id = {task.task_id: task for task in envelope.tasks}
    goal_task_ids = frozenset(tasks_by_id)
    pending_ids = list(topo_order)

    merged_tasks: list[str] = []
    parked_tasks: dict[str, str] = {}
    skipped_tasks: dict[str, str] = {}

    spent_usd = 0.0
    elapsed_active_sec = 0.0
    consecutive_failures = 0
    last_tick = float(clock())
    # Worst cost certainty seen so far (None until an operation reports).
    cost_status: str | None = None
    unknown_cost_ops: list[str] = []
    invalid_cost_reason: str | None = None

    def _account_cost(result: Any, operation: str) -> None:
        """Add a worker or critic cost; unknown and invalid costs are tracked, never zeroed."""
        nonlocal spent_usd, cost_status, invalid_cost_reason
        usd, status, invalid = classify_operation_cost(result)
        if invalid is not None:
            invalid_cost_reason = invalid_cost_reason or f"{operation}: {invalid}"
            status = "unknown"
        if status == "unknown":
            unknown_cost_ops.append(operation)
        if usd > 0:
            spent_usd += usd
        if cost_status is None or _COST_STATUS_RANK[status] > _COST_STATUS_RANK[cost_status]:
            cost_status = status
        # Persisted by the caller's next _update_loop_progress, together with spent_usd.

    final_status: str | None = None
    stop_reason: str | None = None

    def _advance_clock() -> float:
        nonlocal last_tick, elapsed_active_sec
        now_t = float(clock())
        delta = now_t - last_tick
        last_tick = now_t
        if 0.0 < delta <= SLEEP_GAP_THRESHOLD_SEC:
            elapsed_active_sec += delta
        return elapsed_active_sec

    def _operator_stop() -> tuple[str, str] | None:
        """A stop recorded on this run (`loop stop`) or on its goal (`goal stop`)."""
        current_row = get_loop_run(conn, run_id)
        if current_row is not None and current_row["status"] != "running":
            return (
                str(current_row["status"]),
                str(current_row["stop_reason"] or "stopped_manual"),
            )
        control = goal_control_problem(conn, envelope.goal_id)
        return ("stopped_goal", f"{control[0]}: {control[1]}") if control is not None else None

    def _cost_guard() -> tuple[str, str] | None:
        """Invalid, over-cap, or (under a positive cap) unknown cost: the stop to record now.

        An operator stop already persisted on the run (e.g. stopped_manual) takes precedence,
        so the returned report and the stored row always agree; the cost state is still saved.
        """
        operator_stop = _operator_stop()
        if operator_stop is not None:
            return operator_stop
        if invalid_cost_reason is not None:
            breakers.record_hard_trip(
                run_id, "goal", "invalid_cost", f"invalid_cost:{invalid_cost_reason}"[:300], get_now_iso(),
            )
            return ("stopped_invalid_cost", f"invalid_cost:{invalid_cost_reason}"[:300])
        if envelope.spend_cap_usd > 0 and spent_usd >= envelope.spend_cap_usd:
            return (
                "stopped_spend_cap",
                f"spend_cap:{spent_usd:.4f}>={envelope.spend_cap_usd:.4f}",
            )
        if envelope.spend_cap_usd > 0 and unknown_cost_ops:
            # The cap cannot be enforced on spend nobody reported: stop before more paid work.
            breakers.record_hard_trip(
                run_id, "goal", "unknown_cost", f"unknown_cost:{unknown_cost_ops[0]}"[:300], get_now_iso(),
            )
            return ("stopped_unknown_cost", f"unknown_cost:{unknown_cost_ops[0]}"[:300])
        return None

    def _check_goal_guards() -> tuple[str, str] | None:
        operator_stop = _operator_stop()
        if operator_stop is not None:
            return operator_stop
        if not _refresh_wave_lease(conn, run_id, get_now_iso()):
            return ("stopped_wave_lease_lost", f"wave_lease_lost: {envelope.wave_branch}")
        _advance_clock()
        if elapsed_active_sec >= envelope.wall_clock_sec:
            return (
                "stopped_wall_clock",
                f"wall_clock_cap:{elapsed_active_sec:.1f}s>={envelope.wall_clock_sec:.1f}s",
            )
        cost_hit = _cost_guard()
        if cost_hit is not None:
            return cost_hit
        if consecutive_failures >= envelope.max_consecutive_failures:
            return (
                "paused_consecutive_failures",
                f"consecutive_failures:{consecutive_failures}>={envelope.max_consecutive_failures}",
            )
        if hook_hash_fn is not None:
            try:
                current_hash = hook_hash_fn()
            except Exception as error:  # fail closed: an unhashable hook set is a changed one
                current_hash = f"<hook_hash_error:{type(error).__name__}>"
            if current_hash != envelope.hook_set_hash:
                breakers.record_hard_trip(
                    run_id,
                    "goal",
                    "hook_set_changed",
                    f"hook_set_changed:{current_hash}!=expected",
                    get_now_iso(),
                )
                return ("stopped_hook_changed", "hook_set_changed")
        return None

    capability_probe: dict[str, Any] | None = None
    goal_verification: dict[str, Any] | None = None

    def _probe_goal_gate() -> tuple[str, str] | None:
        """Prove before the first worker that the finished goal can be verified."""
        nonlocal capability_probe
        ready = False
        try:
            if capability_probe_fn is not None:
                result = capability_probe_fn()
            else:
                result = run_capability_probe(
                    conn, project=project, repo_root=repo_key, goal_id=envelope.goal_id,
                    wave_branch=envelope.wave_branch, checks=envelope.checks,
                    task_executors=[
                        resolve_executor_fn(task) if resolve_executor_fn is not None else task.executor
                        for task in envelope.tasks
                    ],
                    failover_executors=envelope.failover_executors, executor_policy=envelope.executor_policy,
                    reviewer_policy=envelope.reviewer_policy, custom_harnesses=custom_harnesses,
                )
            capability_probe = _gate_report(result)
            ready = capability_probe.get("status") == "ready" and (
                getattr(result, "ok", capability_probe.get("ok", True)) is True
            )
        except Exception as error:  # fail closed: a probe that breaks proves nothing
            capability_probe = {
                "status": "could_not_check", "missing_capabilities": [],
                "reasons": [redact_secret(f"the capability probe failed: {type(error).__name__}: {error}")],
            }
        if ready:
            return None
        return "could_not_check", _gate_reason(
            "capability_probe", ("missing", _gate_names(capability_probe.get("missing_capabilities"))),
            ("", "; ".join(str(item) for item in capability_probe.get("reasons") or ())),
        )

    def _verify_whole_goal() -> tuple[str, str | None]:
        """The final gate: (run status, stop reason) once every task is on the wave."""
        nonlocal goal_verification
        guard_hit = _check_goal_guards()
        if guard_hit is not None:
            return guard_hit
        try:
            goal_verification = _gate_report(_call_goal_verify(goal_verify_fn, run_id))
        except Exception as error:  # fail closed; it may have spent before it broke, so its cost is unknown
            goal_verification = {
                "outcome": "could_not_check",
                "summary": redact_secret(f"the goal verification failed: {type(error).__name__}: {error}"),
            }
        report = goal_verification
        _advance_clock()
        cost = report.get("cost_usd")
        if cost is None and type(report.get("verifier_calls")) is int and report["verifier_calls"] == 0:
            _account_cost({"cost_usd": 0.0, "cost_status": "zero_fixture"}, "goal_verify")  # no model ran
        else:
            _account_cost(
                {"cost_usd": cost, "cost_status": "unknown" if cost is None else "reported"}, "goal_verify",
            )
        outcome = report.get("outcome")
        if outcome not in GOAL_VERIFICATION_OUTCOMES:
            report.update(outcome="could_not_check", summary=f"unknown goal verification outcome {outcome!r}")
        elif invalid_cost_reason is not None:
            report.update(outcome="could_not_check", summary=f"invalid_cost: {invalid_cost_reason}")
        if report["outcome"] == "pass":
            return "completed", None
        if report["outcome"] == "could_not_check":
            operator_stop = _operator_stop()
            if operator_stop is not None:
                return operator_stop
        reason = _gate_reason(
            "goal_verification", ("unrun checks", _gate_names(report.get("unrun_checks"))),
            ("failed checks", _gate_names(report.get("failed_checks"))),
            ("missing", _gate_names(report.get("missing_capabilities"))), ("", str(report.get("summary") or "")),
        )
        return ("failed_goal_check" if report["outcome"] == "fail" else "could_not_check"), reason

    lease_refusal = acquire_wave_lease(
        conn, run_id=run_id, goal_id=envelope.goal_id, repo_root=repo_key,
        wave_branch=envelope.wave_branch, now_iso=get_now_iso(),
    )
    operator_stop = _operator_stop()
    if lease_refusal is not None:
        final_status, stop_reason = "blocked_wave_lease", lease_refusal
    elif operator_stop is not None:
        final_status, stop_reason = operator_stop
    else:
        _record_wave_base(conn, envelope, repo_key, get_now_iso())
        merged_tasks, integrity_problems = _check_wave_receipts(
            conn, envelope, receipt_scope, run_id=run_id, now_iso=get_now_iso(),
        )
        if integrity_problems:
            final_status = "failed_wave_integrity"
            stop_reason = (
                f"wave_integrity: {'; '.join(integrity_problems)}. Recovery: start a fresh wave/* branch with "
                f"new task IDs, or reset {envelope.wave_branch} and clear its stale loop_task_merges rows "
                "through an audited reset"
            )
        elif envelope.has_goal_gate:
            probe_block = _probe_goal_gate()
            if probe_block is not None:
                final_status, stop_reason = probe_block
    pending_ids = [] if final_status is not None else [tid for tid in pending_ids if tid not in merged_tasks]

    owner_planner = (envelope.owner_planner or "").strip()
    awaiting: dict[str, _PausedTask] = {}
    resumed: dict[str, _PausedTask] = {}

    def _question_now() -> datetime:
        return _cooldown_now() or datetime.now(timezone.utc)

    def _rulings(task_id: str) -> list[dict[str, Any]]:
        return load_planner_rulings(
            conn, project=project, repo_root=repo_key, goal_id=envelope.goal_id,
            wave_branch=envelope.wave_branch, task_id=task_id,
        )

    def _with_rulings(task_id: str, text: str | None) -> str | None:
        """Every worker launch carries the task's rulings, also on round 1 after a restart."""
        return "\n\n".join(filter(None, (format_planner_rulings(_rulings(task_id)), text))) or None

    def _post_question(
        task_id: str, round_num: int, kind: str, payload: Callable[[], dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Store and deliver one question: (question, None), or (None, why it did not reach the planner)."""
        question = None
        try:
            now = _question_now()
            question = create_question(
                conn, run_id=run_id, project=project, repo_root=repo_key, goal_id=envelope.goal_id,
                wave_branch=envelope.wave_branch, task_id=task_id, round_num=round_num, kind=kind,
                recipient_planner=owner_planner, now_iso=now.isoformat(),
                expires_at=_question_deadline(now, envelope.question_timeout_sec).isoformat(),
                question=payload(),
            )
            if deliver_question_fn is not None:
                delivered, detail = deliver_question_fn(conn, question["question_id"])
            else:
                delivered, detail = deliver_question_to_planner(
                    conn, question["question_id"], now_fn=lambda: _question_now().timestamp(),
                )
        except Exception as error:  # an undelivered question must never leave the loop waiting
            delivered, detail = False, f"{type(error).__name__}: {error}"
        if delivered:
            return question, None
        if question is not None:
            # Only this question: other tasks of the run may still wait for theirs.
            with _write_tx(conn):
                conn.execute(
                    "UPDATE loop_questions SET status = 'cancelled' WHERE question_id = ? AND status = 'pending'",
                    (question["question_id"],),
                )
        return None, str(detail)

    def _ask_planner(
        task_id: str, round_num: int, critic_result: Mapping[str, Any],
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Ask the planner what the critic asked: (question, None), or (None, why the task parks now)."""
        if len(_rulings(task_id)) >= MAX_QA_ROUNDS_PER_TASK:
            return None, "critic_ask_human_qa_cap"
        asks = [dict(item) for item in critic_result["ask_findings"]]
        question, detail = _post_question(task_id, round_num, "critic_ask", lambda: {
            "summary": "; ".join(
                ": ".join(dict.fromkeys(str(item[key]) for key in ("title", "detail") if item.get(key)))
                for item in asks
            ),
            "ask_findings": asks,
            "blockers": [
                dict(item) for item in critic_result.get("blockers") or []
                if item.get("action") != "ask" and item not in asks
            ],
            "review_summary": str(critic_result.get("summary") or ""),
            # The exact review this question came from; an answer gives that round back.
            "review_id": critic_result.get("review_id"),
        })
        if question is not None:
            return question, None
        return None, f"critic_ask_human_delivery_refused: {detail}"[:500]

    def _question_state(question_id: str) -> tuple[str, dict[str, Any] | None]:
        """(status, question) now; one past its deadline expires here, a missing one counts as cancelled."""
        now_iso = _question_now().isoformat()
        question = get_question(conn, question_id)
        if question is not None and question_overdue(question, now_iso=now_iso):
            expire_due_questions(conn, now_iso=now_iso)
            question = get_question(conn, question_id)  # an answer may have won the race
        return ("cancelled" if question is None else question["status"]), question

    def _wait_for_answer(expires_at: datetime) -> None:
        """Save the progress and sleep one bounded step, never past the deadline."""
        _update_loop_progress(
            conn,
            run_id,
            cost_state=(cost_status, unknown_cost_ops),
            spent_usd=spent_usd,
            elapsed_active_sec=elapsed_active_sec,
            consecutive_failures=consecutive_failures,
            now_iso=get_now_iso(),
        )
        remaining = (expires_at - _question_now()).total_seconds()
        sleep_fn(max(0.0, min(poll_interval_sec, MAX_QUESTION_POLL_SEC, remaining)))

    def _settle_questions() -> None:
        """Queue every answered task to run next; park one whose question expired or was cancelled."""
        answered: list[str] = []
        for task_id, paused in list(awaiting.items()):
            status, question = _question_state(paused.question_id)
            if status == "pending":
                continue
            del awaiting[task_id]
            if status == "answered":
                resumed[task_id] = replace(paused, feedback=_ask_blocker_feedback(question))
                answered.append(task_id)
            else:
                # Nobody answered: not a failure of the work, so consecutive_failures stays as it is.
                parked_tasks[task_id] = (
                    "critic_ask_human_timeout" if status == "expired" else "critic_ask_human_cancelled"
                )
        pending_ids[:0] = answered

    def _next_ready_task() -> str | None:
        """The first open task whose dependencies are all settled (none of them waits or is still to run)."""
        settled = {*merged_tasks, *parked_tasks, *skipped_tasks}
        ready = next((tid for tid in pending_ids if settled.issuperset(tasks_by_id[tid].depends_on)), None)
        if ready is not None:
            pending_ids.remove(ready)
        return ready

    def _goal_repairs() -> list[dict[str, Any]]:
        return list_goal_repairs(
            conn, project=project, repo_root=repo_key, goal_id=envelope.goal_id, wave_branch=envelope.wave_branch,
        )

    def _settle_goal_repairs() -> dict[str, Any] | None:
        """Write what became of each open repair to the ledger; return the one that is still to finish."""
        unfinished = None
        for row in _goal_repairs():
            task_id = row["repair_task_id"]
            if row["status"] not in _OPEN_REPAIR_STATUSES:
                continue
            if task_id in merged_tasks:
                status = "merged"
            elif task_id in parked_tasks and final_status in ("failed_goal_check", "paused_consecutive_failures"):
                status = "parked" if parked_tasks[task_id].startswith(_UNFINISHED_PARKS) else "failed"
            else:  # also a repair that a stop or a cap interrupted: the next run resumes it
                unfinished = row
                continue
            _set_goal_repair_status(conn, receipt_scope, task_id, status, get_now_iso())
        return unfinished

    def _request_goal_repair(failure: str | None) -> tuple[dict[str, Any] | None, tuple[str, str | None]]:
        """Get one repair from the planner: (its new ledger row, _), or (None, how the run ends)."""
        used, allowed = _goal_repairs(), envelope.max_goal_repair_rounds
        if allowed <= 0:
            return None, ("failed_goal_check", failure)

        def refuse(detail: str) -> tuple[None, tuple[str, str]]:
            return None, ("failed_goal_check", _gate_reason("goal_repair", ("", detail), ("", failure or "")))

        if len(used) >= allowed:
            return refuse(f"no repair round is left ({len(used)} of {allowed} used)")
        if not owner_planner:
            return refuse("the goal names no owner_planner to ask")
        if critic_fn is None:
            return refuse("no critic can review a repair")
        guard_hit = _check_goal_guards()  # for example, a verifier cost that already reached the cap
        if guard_hit is not None:
            return None, guard_hit
        repair_index = 1 + max((row["repair_index"] for row in used), default=0)
        task_id = goal_repair_task_id(receipt_scope, repair_index)
        report = goal_verification or {}
        wave_sha = report.get("wave_sha") or _repo_git(repo_key, "rev-parse", f"refs/heads/{envelope.wave_branch}")
        # An earlier run may have ended between the planner's answer and its ledger row: never ask twice.
        question = next((
            row for row in reversed(list_answered_rulings(
                conn, project=project, repo_root=repo_key, goal_id=envelope.goal_id,
                wave_branch=envelope.wave_branch, task_id=task_id,
            ))
            if row["kind"] == "goal_repair" and wave_sha and json.loads(row["question_json"]).get("wave_sha") == wave_sha
        ), None)
        if question is None:
            question, detail = _post_question(task_id, repair_index, "goal_repair", lambda: {
                "summary": f"Goal repair {repair_index} of {allowed} is needed. {failure}",
                "failed_checks": [
                    dict(item) for item in report.get("checks") or () if item.get("status") == "failed"
                ],
                "verification_summary": str(report.get("summary") or ""),
                "wave_sha": wave_sha,
                "repair_index": repair_index,
                "repair_task_id": task_id,
                "existing_task_ids": list(merged_tasks),
            })
            if question is None:
                return refuse(f"the question was not delivered: {detail}")
        question_id, expires_at = question["question_id"], _aware_utc(question["expires_at"])
        while True:
            # Every poll: a stop, a cap, or a changed hook wins; the run's end cancels the question.
            guard_hit = _check_goal_guards()
            if guard_hit is not None:
                return None, guard_hit
            status, question = _question_state(question_id)
            if status == "answered":
                break
            if status != "pending":
                return refuse(f"question {question_id} is {status} without a repair")
            _wait_for_answer(expires_at)
        try:
            spec = parse_goal_repair_spec(question["answer_text"])
        except QuestionRefused as refused:
            return refuse(f"question {question_id}: {refused}")
        return _accept_goal_repair(
            conn, receipt_scope, repair_index=repair_index, question_id=question_id, run_id=run_id,
            task=_goal_repair_task(envelope, task_id, spec, merged_tasks), now_iso=get_now_iso(),
        ), ("running", None)

    def _goal_needs_repair() -> bool:
        """The last step, once nothing is left to run: verify the whole goal and end the run.

        True when a repair was queued instead, so the same loop runs it like any other task and then
        comes back here to verify everything again. An unfinished repair of an earlier run goes first.
        """
        nonlocal final_status, stop_reason
        if final_status is not None or not envelope.has_goal_gate or not goal_task_ids.issubset(merged_tasks):
            return False
        failed_repair = next((task_id for task_id in parked_tasks if task_id not in goal_task_ids), None)
        if failed_repair is not None:
            final_status, stop_reason = _check_goal_guards() or ("failed_goal_check", _gate_reason(
                "goal_repair", ("", f"{failed_repair} did not merge: {parked_tasks[failed_repair]}")))
            return False
        repair = _settle_goal_repairs()
        if repair is None:
            outcome = _verify_whole_goal()
            if outcome[0] == "failed_goal_check":  # never on could_not_check, a stop, or a cap
                repair, outcome = _request_goal_repair(outcome[1])
            if repair is None:
                final_status, stop_reason = outcome
                return False
        task, problem = _stored_goal_repair(envelope, repair, merged_tasks)
        if task is None:
            final_status, stop_reason = "failed_wave_integrity", f"wave_integrity: {repair['repair_task_id']}: {problem}"
            return False
        if critic_fn is None:
            final_status, stop_reason = "failed_goal_check", "goal_repair: no critic can review a repair"
            return False
        tasks_by_id[task.task_id] = task
        pending_ids.append(task.task_id)
        return True

    while pending_ids or awaiting or _goal_needs_repair():
        if awaiting:
            # Every poll: a stop, a cap, or a changed hook wins over the wait and over a new answer.
            guard_hit = _check_goal_guards()
            if guard_hit is not None:
                final_status, stop_reason = guard_hit
                break
            _settle_questions()
        next_task = _next_ready_task()
        if next_task is None:
            if awaiting:
                _wait_for_answer(min(item.expires_at for item in awaiting.values()))
            continue
        task_id = next_task
        task = tasks_by_id[task_id]

        blocked_dep = next(
            (dep for dep in task.depends_on if dep in parked_tasks or dep in skipped_tasks),
            None,
        )
        if blocked_dep is not None:
            skipped_tasks[task_id] = f"blocked_by_dependency:{blocked_dep}"
            continue

        guard_hit = _check_goal_guards()
        if guard_hit is not None:
            final_status, stop_reason = guard_hit
            break

        prev_tree_hash: str | None = None
        prev_blocker_count: int | None = None
        feedback: str | None = None
        task_merged = False
        task_park_reason: str | None = None
        halted_mid_task = False
        paused = resumed.pop(task_id, None)

        # Per-task failover state; envelope.tasks and other tasks are never mutated.
        active_task = task
        if resolve_executor_fn is not None and paused is None:
            active_task = replace(task, executor=resolve_executor_fn(task))
        tried_executors: list[str] = [active_task.executor]
        failover_retry = False
        # Set once any quota failover happens on this task and kept for later rounds, so an
        # active executor override never snaps a fix round back to the cooling-down executor.
        task_failover_reason: str | None = None

        # A while loop (not range) so a failover retry can repeat a round without
        # consuming a fix round; failovers are bounded by len(failover_executors)
        # because every failover adds a new, never-tried executor family.
        round_num = 0
        if paused is not None:
            round_num, feedback = paused.round_num, paused.feedback
            prev_tree_hash, prev_blocker_count = paused.prev_tree_hash, paused.prev_blocker_count
            active_task, tried_executors = paused.active_task, list(paused.tried_executors)
            task_failover_reason = paused.failover_reason
        else:
            earlier_rulings = _rulings(task_id)
            if earlier_rulings:
                # An earlier run ended after this answer: its review's other blockers may still be open.
                feedback = _ask_blocker_feedback(earlier_rulings[-1])
        while round_num < envelope.max_fix_rounds:
            round_num += 1
            if round_num > 1 or failover_retry:
                failover_retry = False
                guard_hit = _check_goal_guards()
                if guard_hit is not None:
                    final_status, stop_reason = guard_hit
                    halted_mid_task = True
                    break

            active_cooldowns = _load_cooldowns()
            if cooldown_path is not None:
                cooling_entry = active_cooldowns.get(cooldown_family_for_harness(
                    active_task.executor, custom=custom_harnesses, registry=failover_registry,
                ))
                if cooling_entry is not None:
                    # Skip a doomed launch: the family is cooling down (automatic or manual).
                    next_exec, policy_blocked = _next_executor(
                        active_task, active_task.executor, _effective_failover_chain(active_task.executor),
                        tried_executors, tuple(active_cooldowns),
                    )
                    now_iso = get_now_iso()
                    if next_exec is None:
                        if policy_blocked is not None:
                            task_park_reason = _policy_park(
                                task.task_id, f"{policy_blocked} (quota_cooldown_active)",
                            )
                            break
                        # Parking on an active cooldown writes no new cooldown and never extends it.
                        earliest = earliest_cooldown_expiry(path=cooldown_path, now=_cooldown_now())
                        reason_text = (
                            f"quota_cooldown_active: no healthy failover executor for {active_task.executor}"
                            + (f" (earliest_expiry={earliest})" if earliest else "")
                        )
                        breakers.record_hard_trip(
                            run_id, task.task_id, "quota_exceeded", reason_text, now_iso
                        )
                        task_park_reason = reason_text
                        break
                    skip_takeover = (
                        f"The harness '{active_task.executor}' is cooling down after a quota error. "
                        f"You are '{next_exec}' taking over: resume cleanly from the existing "
                        "worktree state and do not redo completed work."
                    )
                    if round_num > 1:
                        feedback = f"{skip_takeover}\n\n{feedback}" if feedback else skip_takeover
                    record_failover_checkpoint(
                        conn,
                        run_id=run_id,
                        task_id=task.task_id,
                        round_num=round_num,
                        from_executor=active_task.executor,
                        to_executor=next_exec,
                        reason=(
                            f"quota_cooldown_active: {cooling_entry.family} ({cooling_entry.reason}, "
                            f"source={cooling_entry.source}, expires={cooling_entry.expires_at})"
                        )[:300],
                        last_tree_hash=prev_tree_hash,
                        feedback=skip_takeover,
                        created_at=now_iso,
                    )
                    _announce_switch(active_task.executor, next_exec, "cooldown_active")
                    tried_executors.append(next_exec)
                    active_task = replace(active_task, executor=next_exec)
                    task_failover_reason = "quota_exceeded"

            if effective_quota_fn is not None:
                # Proactive quota gate: switch vendor BEFORE launching a worker.
                gate_reasons: list[str] = []
                gate_resets: list[str] = []
                gate_origin = active_task.executor
                quota_parked = False
                policy_blocked = None
                while True:
                    try:
                        q_allowed, q_reason, q_reset = effective_quota_fn(active_task.executor)
                    except Exception as error:  # fail closed: unreadable quota never launches
                        q_allowed = False
                        q_reason = f"quota_check_error:{type(error).__name__}"
                        q_reset = None
                    if q_allowed:
                        break
                    gate_reasons.append(q_reason)
                    if q_reset:
                        gate_resets.append(q_reset)
                    next_exec, policy_blocked = _next_executor(
                        active_task, active_task.executor, _effective_failover_chain(active_task.executor),
                        tried_executors, tuple(active_cooldowns),
                    )
                    if next_exec is None:
                        quota_parked = True
                        break
                    tried_executors.append(next_exec)
                    active_task = replace(active_task, executor=next_exec)
                # The quota check can block (codexbar timeout): re-run the goal guards
                # so a tripped wall-clock, spend, or hook guard stops the loop before
                # any worker launches or any failover checkpoint is written.
                guard_hit = _check_goal_guards()
                if guard_hit is not None:
                    final_status, stop_reason = guard_hit
                    halted_mid_task = True
                    break
                if quota_parked and policy_blocked is not None:
                    task_park_reason = _policy_park(
                        task.task_id, f"{policy_blocked} (quota_cap_reached: {'; '.join(gate_reasons)[:200]})",
                    )
                    break
                if quota_parked:
                    now_iso = get_now_iso()
                    reset_text = f" resetsAt={min(gate_resets)}" if gate_resets else ""
                    reason_text = f"quota_cap_reached: {'; '.join(gate_reasons)[:300]}{reset_text}"
                    breakers.record_hard_trip(
                        run_id, task.task_id, "quota_cap_reached", reason_text, now_iso
                    )
                    task_park_reason = reason_text
                    break
                if active_task.executor != gate_origin:
                    now_iso = get_now_iso()
                    task_failover_reason = "quota_exceeded"
                    _announce_switch(gate_origin, active_task.executor, "quota_gate")
                    takeover = (
                        f"The previous harness '{gate_origin}' reached its subscription quota "
                        f"cap. You are '{active_task.executor}' taking over: resume cleanly "
                        "from the existing worktree state and do not redo completed work."
                    )
                    if round_num > 1:
                        feedback = f"{takeover}\n\n{feedback}" if feedback else takeover
                    record_failover_checkpoint(
                        conn,
                        run_id=run_id,
                        task_id=task.task_id,
                        round_num=round_num,
                        from_executor=gate_origin,
                        to_executor=active_task.executor,
                        reason="; ".join(gate_reasons)[:300],
                        last_tree_hash=prev_tree_hash,
                        feedback=takeover,
                        created_at=now_iso,
                    )

            policy_problem = _policy_problem(active_task, task_failover_reason)
            if policy_problem is not None:
                task_park_reason = _policy_park(task.task_id, policy_problem)
                break

            if task.task_id not in goal_task_ids:
                _set_goal_repair_status(conn, receipt_scope, task.task_id, "running", get_now_iso())
            watchdog_on = envelope.worker_watchdog_sec > 0
            turn_start = float(clock()) if watchdog_on else 0.0
            if getattr(worker_fn, "records_task_authors", False) is not True:
                # A direct caller names only the executor; the model it runs stays "auto".
                record_task_author(
                    conn, run_id=run_id, project=project, repo_root=repo_key, goal_id=envelope.goal_id,
                    wave_branch=envelope.wave_branch, task_id=task.task_id, round_num=round_num,
                    harness=active_task.executor, model=None, custom=custom_harnesses, now_iso=get_now_iso(),
                )
            # `feedback` itself stays without the rulings, so later rounds never stack copies of them.
            launch_feedback = _with_rulings(task.task_id, feedback)
            if _accepts_kwarg(worker_fn, "failover_reason"):
                worker_result = worker_fn(
                    active_task, round_num, launch_feedback, failover_reason=task_failover_reason,
                )
            else:
                worker_result = worker_fn(active_task, round_num, launch_feedback)
            turn_end = float(clock()) if watchdog_on else 0.0
            turn_end_wall = float(wall_clock_fn()) if watchdog_on else 0.0
            _advance_clock()
            reported_exec = worker_result.get("executor")
            if reported_exec and str(reported_exec) not in tried_executors:
                tried_executors.append(str(reported_exec))
            _account_cost(worker_result, f"worker:{task.task_id}:round_{round_num}")
            now_iso = get_now_iso()
            _update_loop_progress(
                conn,
                run_id,
                cost_state=(cost_status, unknown_cost_ops),
                spent_usd=spent_usd,
                elapsed_active_sec=elapsed_active_sec,
                consecutive_failures=consecutive_failures,
                now_iso=now_iso,
            )
            hook_drift = worker_result.get("hook_set_changed")
            if hook_drift:
                # The worker callback found a changed hook while preparing the worktree and
                # refused to spawn the worker process.
                breakers.record_hard_trip(
                    run_id, "goal", "hook_set_changed", f"hook_set_changed:{hook_drift}"[:300], get_now_iso(),
                )
                final_status, stop_reason = "stopped_hook_changed", "hook_set_changed"
                halted_mid_task = True
                break
            # Enforced at the accounting boundary: a final-round failure or a park below
            # can never end the run as "completed_*" with this cost stop unrecorded.
            cost_hit = _cost_guard()
            if cost_hit is not None:
                final_status, stop_reason = cost_hit
                halted_mid_task = True
                break
            if worker_result.get("executor_policy_violation"):
                task_park_reason = _policy_park(task.task_id, str(worker_result["executor_policy_violation"]))
                break

            exit_code = worker_result.get("exit_code")
            stdout = str(worker_result.get("stdout") or "")
            stderr = str(worker_result.get("stderr") or "")
            tree_hash_changed, tree_hash = _detect_tree_hash_changed(
                worker_result,
                prev_tree_hash=prev_tree_hash,
                base_sha=envelope.base_sha,
            )

            err_class, retryable = classify_failure(
                exit_code,
                stderr,
                "" if exit_code == 0 else stdout,
            )
            worker_failed = (
                exit_code not in (None, 0)
                or err_class in ("quota_exceeded", "auth_error", "permission_denied")
            )

            watchdog_reason: str | None = None
            if watchdog_on and err_class not in (
                "quota_exceeded", "auth_error", "permission_denied",
            ):
                # Never mix clock domains: clock() may be time.monotonic(), while
                # last_heartbeat_epoch is a wall-clock Unix timestamp.
                hb_mono = worker_result.get("last_heartbeat_monotonic")
                hb_epoch = worker_result.get("last_heartbeat_epoch")
                if isinstance(hb_mono, (int, float)) and not isinstance(hb_mono, bool):
                    hb_start, hb_now = float(hb_mono), turn_end
                elif isinstance(hb_epoch, (int, float)) and not isinstance(hb_epoch, bool):
                    hb_start, hb_now = float(hb_epoch), turn_end_wall
                else:
                    hb_start, hb_now = turn_start, turn_end
                timer_stalled, idle_sec = check_worker_watchdog(
                    hb_start, hb_now, envelope.worker_watchdog_sec
                )
                made_progress = (
                    exit_code == 0 and (tree_hash_changed or bool(stdout.strip()))
                )
                if worker_result.get("stalled") is True or (
                    timer_stalled and not made_progress
                ):
                    # Fixed text (no volatile numbers) keeps the same_error signature stable.
                    watchdog_reason = "watchdog_timeout: worker stalled without progress"
                    err_class, retryable = "timeout", True
                    worker_failed = True

            if worker_failed:
                if err_class == "permission_denied":
                    tripped, reason = breakers.record_permission_denial(
                        run_id, task.task_id, now_iso
                    )
                    if tripped:
                        task_park_reason = reason or "permission_denial"
                        break
                    if round_num >= envelope.max_fix_rounds:
                        breakers.record_hard_trip(
                            run_id,
                            task.task_id,
                            "fix_rounds",
                            f"fix_rounds_cap:permission_denied_round_{round_num}",
                            now_iso,
                        )
                        task_park_reason = "fix_rounds_cap:permission_denied"
                        break
                    feedback = (
                        f"Permission denied in round {round_num}; stay inside allowed_paths "
                        "without requesting interactive approval."
                    )
                    if tree_hash is not None:
                        prev_tree_hash = tree_hash
                    continue

                if not retryable:
                    # Condition 3a: only a quota phrase in stderr or the final output tail counts;
                    # one earlier in normal stdout before an ordinary crash parks as before.
                    if err_class == "quota_exceeded" and _quota_signal_in_stderr_or_tail(
                        exit_code, stderr, stdout,
                    ):
                        current_exec = str(worker_result.get("executor") or active_task.executor)
                        quota_text = (stderr or stdout or "quota_exceeded").strip()
                        if cooldown_path is not None:
                            # Recorded before choosing a successor, even if the chain is empty or spent.
                            record_quota_cooldown(
                                current_exec,
                                reason="quota_exceeded",
                                ttl_sec=cooldown_ttl_sec,
                                error_excerpt=quota_text,
                                source="automatic",
                                custom=custom_harnesses,
                                registry=failover_registry,
                                path=cooldown_path,
                                now=_cooldown_now(),
                            )
                            active_cooldowns = _load_cooldowns()
                        chain = _effective_failover_chain(current_exec)
                        if chain:
                            next_exec, policy_blocked = _next_executor(
                                active_task, current_exec, chain, tried_executors, tuple(active_cooldowns),
                            )
                            if next_exec is None and policy_blocked is not None:
                                task_park_reason = _policy_park(
                                    task.task_id, f"{policy_blocked} (quota_exceeded on {current_exec})",
                                )
                                break
                            if next_exec is not None:
                                failover_feedback = (
                                    f"The previous harness '{current_exec}' hit a rate or quota "
                                    f"limit in round {round_num}. You are '{next_exec}' taking over: "
                                    "resume cleanly from the existing worktree state and do not "
                                    "redo completed work."
                                )
                                if feedback:
                                    # Keep unresolved verify/critic repair instructions.
                                    failover_feedback = (
                                        f"{failover_feedback}\n\n"
                                        f"Unresolved feedback carried over:\n{feedback}"
                                    )
                                record_failover_checkpoint(
                                    conn,
                                    run_id=run_id,
                                    task_id=task.task_id,
                                    round_num=round_num,
                                    from_executor=current_exec,
                                    to_executor=next_exec,
                                    reason=f"quota_exceeded: {quota_text[:200]}",
                                    last_tree_hash=tree_hash or prev_tree_hash,
                                    feedback=failover_feedback,
                                    created_at=now_iso,
                                )
                                _announce_switch(current_exec, next_exec, "quota_exceeded")
                                tried_executors.append(next_exec)
                                active_task = replace(active_task, executor=next_exec)
                                task_failover_reason = "quota_exceeded"
                                feedback = failover_feedback
                                if tree_hash is not None:
                                    prev_tree_hash = tree_hash
                                # Retry the same round on the new harness: no fix round
                                # consumed and no hard breaker tripped.
                                round_num -= 1
                                failover_retry = True
                                continue
                            reason_text = (
                                "quota_exceeded: failover chain exhausted "
                                f"(tried {', '.join(tried_executors)})"
                            )
                            if cooldown_path is not None:
                                earliest = earliest_cooldown_expiry(
                                    path=cooldown_path, now=_cooldown_now(),
                                )
                                if earliest:
                                    reason_text += f" (earliest_expiry={earliest})"
                            breakers.record_hard_trip(
                                run_id, task.task_id, err_class, reason_text, now_iso
                            )
                            task_park_reason = reason_text
                            break
                    breakers.record_hard_trip(
                        run_id,
                        task.task_id,
                        err_class,
                        f"{err_class}: non-retryable worker failure",
                        now_iso,
                    )
                    task_park_reason = f"{err_class}: non-retryable worker failure"
                    break

                # Retryable worker failure (crash or timeout)
                err_text = (
                    watchdog_reason
                    or (stderr or stdout or f"{err_class}:exit={exit_code}")
                ).strip()
                se_tripped, se_reason = breakers.record_error(
                    run_id, task.task_id, err_text, now_iso
                )
                if se_tripped:
                    task_park_reason = se_reason or "same_error"
                    if watchdog_reason:
                        task_park_reason = f"watchdog_timeout:{task_park_reason}"
                    break
                if round_num >= envelope.max_fix_rounds:
                    cap_kind = "watchdog_timeout" if watchdog_reason else err_class
                    breakers.record_hard_trip(
                        run_id,
                        task.task_id,
                        "fix_rounds",
                        f"fix_rounds_cap:{cap_kind}",
                        now_iso,
                    )
                    task_park_reason = f"fix_rounds_cap:{cap_kind}"
                    break
                feedback = f"Worker {err_class} in round {round_num}: {err_text[:500]}"
                if tree_hash is not None:
                    prev_tree_hash = tree_hash
                continue

            # Worker exited cleanly without permission denial; clear consecutive permission streak.
            breakers.reset_breaker(run_id, task.task_id, "permission_denial", now_iso)

            # Stage 1: Deterministic verification
            verify_result = verify_fn(active_task)
            # Carried to the critic and the merge so both act on exactly this commit.
            candidate = _verified_candidate(verify_result) if verify_result.get("passed") else None
            _advance_clock()
            now_iso = get_now_iso()

            # Typed checks back up the flag: a missing boolean never downgrades a deleted or
            # skipped test into an ordinary retry.
            integrity_failed = bool(verify_result.get("test_integrity_failed")) or any(
                isinstance(c, dict) and c.get("name") == "test_integrity" and not c.get("passed")
                for c in (verify_result.get("checks") or ())
            )
            if integrity_failed:
                reason = "test_integrity_violation: deleted or skipped test or weakened assertions"
                breakers.record_hard_trip(
                    run_id, task.task_id, "test_integrity", reason, now_iso
                )
                task_park_reason = "test_integrity_violation"
                break

            if not verify_result.get("passed"):
                err_text = str(
                    verify_result.get("error_text")
                    or verify_result.get("summary")
                    or "verification_failed"
                ).strip()
                se_tripped, se_reason = breakers.record_error(
                    run_id, task.task_id, err_text, now_iso
                )
                if se_tripped:
                    task_park_reason = se_reason or "same_error"
                    break
                np_tripped, np_reason = breakers.record_no_progress(
                    run_id,
                    task.task_id,
                    tree_hash_changed=tree_hash_changed,
                    blocker_count=None,
                    prev_blocker_count=prev_blocker_count,
                    now_iso=now_iso,
                )
                if np_tripped:
                    task_park_reason = np_reason or "no_progress"
                    break
                if round_num >= envelope.max_fix_rounds:
                    breakers.record_hard_trip(
                        run_id,
                        task.task_id,
                        "fix_rounds",
                        f"fix_rounds_cap:verification_failed_round_{round_num}",
                        now_iso,
                    )
                    task_park_reason = "fix_rounds_cap:verification_failed"
                    break
                summary = str(verify_result.get("summary") or "").strip()
                feedback = f"Verification failed (round {round_num}): {summary}\n{err_text}".strip()
                if tree_hash is not None:
                    prev_tree_hash = tree_hash
                continue

            # Stage 2: Opposite-family critic (tier >= 2)
            if task.tier >= 2 and critic_fn is not None:
                guard_hit = _check_goal_guards()
                if guard_hit is not None:
                    final_status, stop_reason = guard_hit
                    halted_mid_task = True
                    break
                if candidate is not None and _accepts_candidate(critic_fn):
                    critic_result = critic_fn(active_task, round_num, candidate=candidate)
                else:
                    critic_result = critic_fn(active_task, round_num)
                reviewed_sha = critic_result.get("candidate_sha")
                if (
                    candidate is not None and reviewed_sha
                    and reviewed_sha != candidate["candidate_sha"]
                    and critic_result.get("verdict") == "approve"
                ):
                    critic_result = {
                        **critic_result, "verdict": "error",
                        "summary": (
                            f"critic reviewed {str(reviewed_sha)[:12]}, not the verified "
                            f"{candidate['candidate_sha'][:12]}"
                        ),
                    }
                _advance_clock()
                _account_cost(critic_result, f"critic:{task.task_id}:round_{round_num}")
                now_iso = get_now_iso()
                _update_loop_progress(
                    conn,
                    run_id,
                    cost_state=(cost_status, unknown_cost_ops),
                    spent_usd=spent_usd,
                    elapsed_active_sec=elapsed_active_sec,
                    consecutive_failures=consecutive_failures,
                    now_iso=now_iso,
                )
                # Before an "ask" park or any verdict handling: the cost stop wins.
                cost_hit = _cost_guard()
                if cost_hit is not None:
                    final_status, stop_reason = cost_hit
                    halted_mid_task = True
                    break
                if critic_result.get("executor_policy_violation"):
                    task_park_reason = _policy_park(
                        task.task_id, str(critic_result["executor_policy_violation"]),
                    )
                    break

                ask_findings = critic_result.get("ask_findings") or []
                if ask_findings and not owner_planner:
                    # Parks for human input WITHOUT burning or tripping fix_rounds.
                    task_park_reason = "critic_ask_human"
                    break
                if ask_findings:
                    question, task_park_reason = _ask_planner(task.task_id, round_num, critic_result)
                    if question is not None:
                        awaiting[task.task_id] = _PausedTask(
                            question_id=question["question_id"],
                            expires_at=_aware_utc(question["expires_at"]),
                            round_num=round_num - 1,
                            prev_tree_hash=prev_tree_hash,
                            prev_blocker_count=prev_blocker_count,
                            active_task=active_task,
                            tried_executors=tuple(tried_executors),
                            failover_reason=task_failover_reason,
                        )
                    break

                verdict = str(critic_result.get("verdict") or "error")
                if verdict == "changes_requested":
                    blockers = critic_result.get("blockers") or []
                    blocker_count = len(blockers)
                    np_tripped, np_reason = breakers.record_no_progress(
                        run_id,
                        task.task_id,
                        tree_hash_changed=tree_hash_changed,
                        blocker_count=blocker_count,
                        prev_blocker_count=prev_blocker_count,
                        now_iso=now_iso,
                    )
                    if np_tripped:
                        task_park_reason = np_reason or "no_progress"
                        break
                    if round_num >= envelope.max_fix_rounds:
                        breakers.record_hard_trip(
                            run_id,
                            task.task_id,
                            "fix_rounds",
                            f"fix_rounds_cap:critic_changes_requested_round_{round_num}",
                            now_iso,
                        )
                        task_park_reason = "fix_rounds_cap:critic_changes_requested"
                        break
                    feedback = _format_critic_feedback(
                        round_num,
                        blockers,
                        str(critic_result.get("summary") or ""),
                    )
                    prev_blocker_count = blocker_count
                    if tree_hash is not None:
                        prev_tree_hash = tree_hash
                    continue

                if verdict != "approve":
                    err_text = str(critic_result.get("summary") or f"critic_{verdict}")
                    se_tripped, se_reason = breakers.record_error(
                        run_id, task.task_id, err_text, now_iso
                    )
                    if se_tripped:
                        task_park_reason = se_reason or "same_error"
                        break
                    if round_num >= envelope.max_fix_rounds:
                        breakers.record_hard_trip(
                            run_id,
                            task.task_id,
                            "fix_rounds",
                            f"fix_rounds_cap:critic_{verdict}",
                            now_iso,
                        )
                        task_park_reason = f"fix_rounds_cap:critic_{verdict}"
                        break
                    feedback = f"Critic error in round {round_num}: {err_text}"
                    if tree_hash is not None:
                        prev_tree_hash = tree_hash
                    continue

            # Stage 3: Merge onto wave_branch (NEVER main)
            guard_hit = _check_goal_guards()
            if guard_hit is not None:
                final_status, stop_reason = guard_hit
                halted_mid_task = True
                break
            if (
                not envelope.wave_branch.startswith("wave/")
                or envelope.wave_branch.lower() in FORBIDDEN_WAVE_BRANCHES
            ):
                raise LoopBreakerTripped(
                    f"Refused merge to forbidden target {envelope.wave_branch!r}"
                )
            merge_options: dict[str, Any] = {}
            if candidate is not None and _accepts_candidate(merge_fn):
                merge_options["candidate"] = candidate
            if _accepts_kwarg(merge_fn, "with_receipt"):
                merge_options["with_receipt"] = True
            merged_ok, merge_msg, merge_meta = _normalize_merge_result(
                merge_fn(active_task, envelope.wave_branch, **merge_options)
            )
            if merged_ok:
                # First thing after the merge: a crash before this line is reconciled on restart.
                _record_task_merge(
                    conn, envelope, receipt_scope, task,
                    {**merge_meta, "is_repair": task.task_id not in goal_task_ids},
                    run_id=run_id, now_iso=get_now_iso(),
                )
            _advance_clock()
            if merged_ok:
                task_merged = True
            else:
                task_park_reason = f"merge_failed:{merge_msg}"
            break

        if halted_mid_task:
            break
        if task_id in awaiting:
            continue

        now_iso = get_now_iso()
        if task_merged:
            if task.task_id not in merged_tasks:
                merged_tasks.append(task.task_id)
            consecutive_failures = 0
            _update_loop_progress(
                conn,
                run_id,
                cost_state=(cost_status, unknown_cost_ops),
                spent_usd=spent_usd,
                elapsed_active_sec=elapsed_active_sec,
                consecutive_failures=consecutive_failures,
                now_iso=now_iso,
            )
        else:
            parked_tasks[task.task_id] = task_park_reason or "parked"
            consecutive_failures += 1
            _update_loop_progress(
                conn,
                run_id,
                cost_state=(cost_status, unknown_cost_ops),
                spent_usd=spent_usd,
                elapsed_active_sec=elapsed_active_sec,
                consecutive_failures=consecutive_failures,
                now_iso=now_iso,
            )
            if consecutive_failures >= envelope.max_consecutive_failures:
                breakers.record_hard_trip(
                    run_id,
                    "goal",
                    "consecutive_failures",
                    f"consecutive_failures:{consecutive_failures}>={envelope.max_consecutive_failures}",
                    now_iso,
                )
                final_status = "paused_consecutive_failures"
                stop_reason = (
                    f"consecutive_failures:{consecutive_failures}"
                    f">={envelope.max_consecutive_failures}"
                )
                break

    if final_status is None:
        current_run = get_loop_run(conn, run_id)
        if current_run is not None and current_run["status"] != "running":
            final_status = str(current_run["status"])
            stop_reason = current_run.get("stop_reason")
        elif goal_task_ids.issubset(merged_tasks) and not envelope.has_goal_gate:
            final_status = "completed"  # a gated goal gets its verdict from _goal_needs_repair alone
        elif merged_tasks:
            final_status = "completed_with_parked"
        else:
            # The scheduler finished, but nothing was verified and integrated.
            final_status = "completed_all_parked"
    if envelope.has_goal_gate:
        _settle_goal_repairs()

    _update_loop_progress(
        conn,
        run_id,
        spent_usd=spent_usd,
        elapsed_active_sec=elapsed_active_sec,
        consecutive_failures=consecutive_failures,
        now_iso=get_now_iso(),
        status=final_status,
        stop_reason=stop_reason,
        ended=True,
        cost_state=(cost_status or "zero_fixture", unknown_cost_ops),
    )
    # The stored row is authoritative: an operator stop recorded first wins in the report too.
    stored_row = get_loop_run(conn, run_id)
    if stored_row is not None and stored_row["status"] != "running":
        final_status = str(stored_row["status"])
        stop_reason = stored_row.get("stop_reason")

    return {
        "run_id": run_id,
        "goal_id": envelope.goal_id,
        "status": final_status,
        "wave_branch": envelope.wave_branch,
        "merged_tasks": merged_tasks,
        "parked_tasks": parked_tasks,
        "skipped_tasks": skipped_tasks,
        "verified_merged_count": len(merged_tasks),
        "parked_count": len(parked_tasks),
        "skipped_count": len(skipped_tasks),
        "spent_usd": round(spent_usd, 6),
        # No operation ran: nothing was spent, a genuine $0.
        "cost_status": cost_status or "zero_fixture",
        "unknown_cost_operations": list(unknown_cost_ops),
        "isolation": envelope.isolation,
        "runtime": runtime,
        "elapsed_active_sec": round(elapsed_active_sec, 6),
        "consecutive_failures": consecutive_failures,
        "stop_reason": stop_reason,
        "breakers": breakers.list_breakers(run_id),
        "failovers": list_failover_checkpoints(conn, run_id),
        # Both None for a goal without a gate; the second also when the gate was never reached.
        "capability_probe": capability_probe,
        "goal_verification": goal_verification,
        # Every repair this goal used on this wave, also in earlier runs (empty without a gate).
        "goal_repairs": [
            {key: row[key] for key in ("repair_index", "repair_task_id", "status", "question_id", "run_id")}
            for row in (_goal_repairs() if envelope.has_goal_gate else ())
        ],
    }
