"""Zero-dependency stdio MCP server exposing Pitloop's core workflows as native tools.

Tools: pitloop_delegate, pitloop_dispatch, pitloop_gate, pitloop_status, pitloop_delegate_status,
pitloop_delegate_cancel, pitloop_delegate_reconcile, pitloop_planner_delivery.

`pitloop_delegate` with `background=true` and the `pitloop_delegate_*` tools go through the shared
`DelegationJobs` service; `pitloop_planner_delivery` goes through the shared `PlannerInbox`
service (both in `delegate_jobs.py`), the same services the `pitloop inbox` CLI uses.

Transport: JSON-RPC 2.0 over stdio. Both newline-delimited JSON and
"Content-Length" (LSP-style) framing are accepted. Each reply uses the
framing of the request it answers. Only JSON-RPC frames are written to the
protocol stream; diagnostics go to stderr. When run as a process, the protocol
streams are private duplicates of the original stdin/stdout, and fds 0 and 1
are re-pointed at /dev/null and stderr so child processes cannot read or write
the protocol channel.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
import contextvars
from dataclasses import is_dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, NoReturn

from . import __version__ as PITLOOP_VERSION
from .backends import annotate_reclaimable
from .adapters import ensure_worktree_trusted, prune_worktree_trust
from .admission import contract_fingerprint_for_task, resolve_contract_policy, resolve_review_policy
from .budgets import enforce_task_budget
from .config import default_config_path, load_config, resolve_project_defaults, resolve_project_review_spec
from .failover_cooldown import load_active_cooldowns
from .gate_policy import build_gate_execution_plan
from .contracts import build_contract, save_contract, write_prompt_file
from .critic import (
    DEFAULT_MAX_DIFF_CHARS,
    CriticError,
    CriticFallbackRequested,
    RoundCapError,
    _run_critic_review_validated,
    default_max_rounds_for_tier,
    list_critic_reviews,
    next_governed_round,
    next_state_from_critic,
    normalize_reviewer_choice,
    resolve_primary_critic_target,
    review_identity_payload,
    save_critic_review,
    should_run_critic,
)
from .governance import (
    GovernanceError,
    acquire_review_admission_lock,
    approved_base_round_cap,
    decide_scoped_round_limit,
    goal_stop_problem,
    reconcile_pool_handoff,
    release_review_admission_lock,
    scoped_round_authority_check,
)

# Reconciliation codes for a handoff whose claim is not this task's live worker claim.
_STALE_HANDOFF_CODES = frozenset({"missing_claim", "stale_claim", "task_missing", "claim_unreadable"})

# The critic runs on a worker thread that must not touch the owner's sqlite connection. The
# owner validates the scoped grant live in _review_prepare and re-reads it inside every launch
# claim, so the worker takes the internal post-validation path; the public
# critic.run_critic_review always requires a live database connection.
run_critic_review = _run_critic_review_validated

from .delegate_jobs import (
    DelegationJobs, DeliveryRefused, PlannerInbox, PRIORITIES, LEGACY_RECORD_KINDS, job_handle_profile,
)
from .delegate_runner import (
    SUPPORTED_DELEGATION_HARNESSES,
    background_job_payload,
    format_delegate_banner,
    launch_ready_jobs,
    run_delegation,
    spawn_background_worker,
    submit_background_delegation,
    worker_group_alive,
)
from .active_override import PROBLEM_LOAD_STATES, inspect_active_override, resolve_role_override
from .harnesses import (
    build_registry, enabled_harness_names, infer_harness_from_model, resolve_model_for_harness,
    use_custom_harnesses,
)
from .herdr import inspect_executor_pool, resolve_pool_tab
from .lessons import match_lessons, record_task_lessons, reset_task_lessons
from . import middleware
from .middleware import _auto_mw_enabled, _apply_auto_mw_on_review
from .router import suggest_route
from .schema import REVIEW_ADMISSION_LOCK_DDL, SQLITE_DDL, default_db_path, default_state_path
from .skill_match import match_skills
from .hooks import notify_planner_review_verdict, planner_owner_from_env, resolve_review_planner
from .state_machine import StaleAttemptError, StaleContractError, TaskStateMachine, set_task_planner_owner
from .workspace_profiles import (
    PROFILE_ENV,
    activate_workspace_profile,
    get_active_workspace_profile,
    resolve_workspace_profile,
    worker_profile_env,
)
from .verifier import (
    DEFAULT_REVIEW_EXCLUDES,
    format_excluded_manifest,
    get_changed_files,
    get_review_diff,
    match_excluded_paths,
    run_verification,
    save_verification,
)
from .worktree import (
    create_worktree,
    default_worktree_path,
    remove_worktree,
    resolve_repo_root,
)

SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
CONTEXT_MARKER = "## Pitloop Context (auto)"

MAX_FRAME_BYTES = 16 * 1024 * 1024
MAX_HEADER_LINES = 64
REVIEW_LOCK_TTL_SEC = 1800.0

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_EVIDENCE_TABLES = (
    ("critic_reviews", "review_id"),
    ("verifications", "verification_id"),
    ("token_turns", "turn_key"),
    ("waivers", "waiver_id"),
)
# Shared with CLI `review` (governance.acquire_review_admission_lock): one lock row per task.
_REVIEW_LOCK_DDL = REVIEW_ADMISSION_LOCK_DDL


class ToolFailure(Exception):
    """A tool failed but has structured detail worth returning to the caller."""

    def __init__(self, message: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.payload = payload or {}


class FrameError(Exception):
    """A frame could not be read safely; reply with this error and keep serving."""

    def __init__(self, code: int, message: str, framing: str, *, fatal: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.framing = framing
        self.fatal = fatal  # framing is lost: reply once, then stop reading this stream


class _MethodNotFound(Exception):
    pass


class _InvalidParams(Exception):
    pass


def _log(message: str) -> None:
    try:
        print(f"[pitloop-mcp] {message}", file=sys.stderr, flush=True)
    except Exception:  # logging must never break the protocol loop
        pass


# --------------------------------------------------------------------------- schemas

_STR = {"type": "string"}
_STR_LIST = {"type": "array", "items": {"type": "string"}}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "pitloop_delegate",
        "description": (
            "Offload read-only exploration, bulk file reading (>400 lines), codebase research, "
            "or lens review to the cheapest configured subagent model. Writes full output to disk, "
            "logs token savings to SQLite, and returns a concise summary."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "model": {**_STR, "description": "Explicit model override (passes through verbatim; infers harness when omitted)."},
                "task_class": {
                    "type": "string",
                    "enum": ["bulk-read", "research", "lens-review"],
                    "description": "Kind of read-only work to delegate.",
                },
                "prompt": {**_STR, "description": "Self-contained instruction for the worker."},
                "paths": {**_STR_LIST, "description": "Files or directories the worker should focus on."},
                "project": {**_STR, "description": "Project name recorded with the delegation."},
                "cwd": {**_STR, "description": "Working directory for the worker."},
                "dry_run": {"type": "boolean", "default": False, "description": "Resolve the plan without running a worker."},
                "record": {"type": "boolean", "default": True, "description": "Record a delegation_events row."},
                "parent_harness": {**_STR, "description": "Harness of the calling agent (for example claude, codex, agy)."},
                "background": {
                    "type": "boolean", "default": False,
                    "description": (
                        "Run as a durable background job: return a job_id at once without waiting for the "
                        "worker. Needs defaults.background_delegation_enabled. Poll pitloop_delegate_status."
                    ),
                },
                "request_key": {**_STR, "description": "Background only: idempotency key; a retry returns the stored job."},
                "owner_session": {**_STR, "description": "Background only: owning session (default: this MCP server)."},
                "owner_generation": {"type": "integer", "minimum": 1, "description": "Background only: owner generation."},
                "attempt_id": {"type": "integer", "minimum": 1, "description": "Background only: task attempt."},
                "contract_fingerprint": {**_STR, "description": "Background only: task contract fingerprint."},
                "input_revision": {**_STR, "description": "Background only: input revision (for example a commit)."},
                "task_id": {**_STR, "description": "Background only: task the job belongs to."},
            },
            "required": ["task_class", "prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pitloop_dispatch",
        "description": (
            "Cut an isolated git worktree, auto-route the optimal executor/model/skills/lessons, "
            "record task routing in SQLite, and optionally launch the executor into a free pool pane."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {**_STR, "description": "Unique task id; becomes branch pitloop/<task_id>."},
                "repo": {**_STR, "description": "Path to the git repository."},
                "goal": {**_STR, "description": "What the executor must achieve."},
                "allowed_paths": {**_STR_LIST, "description": "Paths the executor may change."},
                "acceptance_cmd": {**_STR, "description": "Command that must exit 0 when the work is done."},
                "tier": {"type": "integer", "minimum": 1, "maximum": 3, "description": "Risk tier (1 low, 3 high)."},
                "executor": {
                    "type": "string", "default": "auto",
                    "description": (
                        "'auto' or any enabled harness: built-ins (claude, codex, agy, gemini), configured "
                        "custom harnesses, and bundled manifests opted in with harnesses.<name> = "
                        "{\"bundled\": true} (aider, goose, ollama, opencode). Validated against the enabled registry."
                    ),
                },
                "model": {**_STR, "description": "Explicit model override."},
                "launch": {
                    "type": "boolean",
                    "default": False,
                    "description": "When false, cut and route only. When true, also launch into a free pool pane.",
                },
                "dry_run": {"type": "boolean", "default": False, "description": "Plan only; create nothing."},
                "ignore_override": {
                    "type": "boolean", "default": False,
                    "description": "Bypass the active 'pitloop use' override for this dispatch (recorded as an audit event).",
                },
            },
            "required": ["task_id", "repo", "goal"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pitloop_gate",
        "description": (
            "Run deterministic Stage 1 verification (clean worktree, diff-only secret scan, path scope, "
            "test integrity, acceptance command) and optionally Stage 2 opposite-family critic review on a task."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {**_STR, "description": "Task id created by pitloop_dispatch."},
                "project": {**_STR, "description": "Project name when the task id is ambiguous."},
                "run_review": {"type": "boolean", "default": False, "description": "Run Stage 2 critic review if Stage 1 passes."},
                "reviewer": {**_STR, "description": "Critic harness override."},
                "model": {**_STR, "description": "Explicit model override (passes through verbatim; infers harness when omitted)."},
                "ignore_override": {
                    "type": "boolean", "default": False,
                    "description": "Bypass the active 'pitloop use' override for this review.",
                },
                "allow_dirty": {"type": "boolean", "default": False, "description": "Allow uncommitted changes in the worktree."},
                "allow_no_acceptance": {"type": "boolean", "default": False, "description": "Explicitly allow missing acceptance."},
                "allow_zero_tests": {"type": "boolean", "default": False, "description": "Explicitly allow a runner reporting zero tests."},
                "scope_exception": {**_STR, "description": "Path to a SHA-pinned scope-boundary exception JSON outside the worktree; exempts only its exact named paths and fails closed when invalid."},
                "parallel_review": {
                    "type": "boolean", "default": False,
                    "description": (
                        "Tier 2/3 only: run fast Stage 1 checks first, then the acceptance command and the "
                        "Stage 2 critic concurrently. Fails closed if either stage fails; implies a critic review."
                    ),
                },
                "review_auth_id": {
                    **_STR,
                    "description": (
                        "Scoped human review_round_extension authorization id; required for a review round "
                        "(or max_rounds) above the approved base cap min(tier default, configured cap)."
                    ),
                },
                "max_rounds": {
                    "type": "integer", "minimum": 1,
                    "description": "Optional review-round cap; may only tighten the approved base cap unless review_auth_id grants more.",
                },
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pitloop_status",
        "description": "Inspect active Pitloop tasks, free executor pool slots, and active goals in compact JSON.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {**_STR, "description": "Filter to one project."},
                "include_pool": {"type": "boolean", "default": True},
                "include_goals": {"type": "boolean", "default": True},
                "include_stale": {
                    "type": "boolean", "default": True,
                    "description": "Set false to hide ready_to_merge tasks older than stale_hours from the task list.",
                },
                "stale_hours": {
                    "type": "integer", "default": 48, "minimum": 0,
                    "description": "Age in hours after which a ready_to_merge task counts as stale.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "pitloop_delegate_status",
        "description": "Read one background delegation job (state, reason, result) without changing it.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {**_STR, "description": "Job handle returned by pitloop_delegate background=true."}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pitloop_delegate_cancel",
        "description": (
            "Cancel a queued or running background delegation job. A running worker keeps its slot until "
            "it is proven stopped; a repeated cancel returns the final state."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {**_STR, "description": "Job handle to cancel."},
                "reason": {**_STR, "description": "Recorded cancel reason (default: cancelled)."},
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pitloop_delegate_reconcile",
        "description": (
            "Recover background jobs whose worker (and its whole process group) has ended or timed out, "
            "then start workers for ready queued jobs that never got one. Never replays a job; runs while "
            "intake is disabled so accepted work drains."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {**_STR, "description": "Workspace profile to reconcile (default: this call's profile; empty for none)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "pitloop_planner_delivery",
        "description": (
            "Planner pull inbox. operation: enqueue (new intake; refused while background delegation is "
            "disabled), claim (lease the next item for this exact endpoint/session/pane/generation; the only "
            "call that returns a claim_token), confirm_receipt, ack, action (each fenced by the live lease), "
            "record (legacy self-report; never awards credit), status (age and reason; no claim tokens) and "
            "reconcile (settle lapsed leases; never replays). No operation awards credit."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": ["enqueue", "claim", "confirm_receipt", "ack", "action", "record", "status", "reconcile"],
                    "description": "Inbox operation.",
                },
                "project": {**_STR, "description": "Project of the request."},
                "recipient_endpoint": {**_STR, "description": "Exact recipient server endpoint (for example herdr:<socket>)."},
                "recipient_session": {**_STR, "description": "Exact recipient session."},
                "recipient_pane": {**_STR, "description": "Exact recipient pane."},
                "recipient_generation": {"type": "integer", "minimum": 1, "description": "Exact recipient generation."},
                "delivery_id": {"type": "integer", "minimum": 1, "description": "Inbox item id."},
                "claim_token": {**_STR, "description": "Lease token returned by claim."},
                "request_id": {**_STR, "description": "Request id of the item."},
                "task_id": {**_STR, "description": "Task id of the item (fence)."},
                "attempt_id": {"type": "integer", "minimum": 1, "description": "Task attempt of the item (fence)."},
                "contract_fingerprint": {**_STR, "description": "Contract fingerprint of the item (fence)."},
                "event_id": {**_STR, "description": "enqueue: unique event id per recipient."},
                "message": {**_STR, "description": "enqueue: message for the recipient."},
                "logical_request_key": {**_STR, "description": "enqueue: stays the same across re-sends of one request."},
                "role": {**_STR, "description": "enqueue: recipient role (default planner)."},
                "priority": {"type": "string", "enum": list(PRIORITIES), "description": "enqueue: priority."},
                "ttl_sec": {"type": "number", "description": "enqueue: seconds until the request deadline."},
                "max_attempts": {"type": "integer", "minimum": 1, "description": "enqueue: claim attempts allowed."},
                "lease_ttl": {"type": "number", "description": "claim: lease length in seconds (bounded by the deadline)."},
                "action_payload": {"type": "object", "description": "action: the proposed answer (non-empty object)."},
                "kind": {"type": "string", "enum": list(LEGACY_RECORD_KINDS), "description": "record: legacy kind."},
                "evidence": {"type": "object", "description": "record: legacy evidence kept with provenance."},
            },
            "required": ["operation"],
            "additionalProperties": False,
        },
    },
]
_TOOL_SCHEMAS = {t["name"]: t["inputSchema"] for t in TOOL_DEFINITIONS}


def validate_arguments(schema: dict[str, Any], arguments: Any) -> dict[str, Any]:
    """Validate tool arguments against the small JSON Schema subset used above.

    An omitted key is fine for optional fields. An explicit null is never valid.
    """
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    props: dict[str, Any] = schema.get("properties", {})
    required = schema.get("required", [])
    problems: list[str] = []
    for name in required:
        if name not in arguments:
            problems.append(f"missing required argument: {name}")
    for name, value in arguments.items():
        spec = props.get(name)
        if spec is None:
            if schema.get("additionalProperties") is False:
                problems.append(f"unknown argument: {name}")
            continue
        if value is None:
            problems.append(f"{name} must not be null (omit the key to use the default)")
            continue
        kind = spec.get("type")
        if kind == "string" and not isinstance(value, str):
            problems.append(f"{name} must be a string")
        elif kind == "boolean" and not isinstance(value, bool):
            problems.append(f"{name} must be a boolean")
        elif kind == "integer" and (isinstance(value, bool) or not isinstance(value, int)):
            problems.append(f"{name} must be an integer")
        elif kind == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
            problems.append(f"{name} must be a number")
        elif kind == "object" and not isinstance(value, dict):
            problems.append(f"{name} must be an object")
        elif kind == "array" and (
            not isinstance(value, list) or not all(isinstance(i, str) for i in value)
        ):
            problems.append(f"{name} must be an array of strings")
        if kind == "integer" and isinstance(value, int) and not isinstance(value, bool):
            if "minimum" in spec and value < spec["minimum"]:
                problems.append(f"{name} must be >= {spec['minimum']}")
            if "maximum" in spec and value > spec["maximum"]:
                problems.append(f"{name} must be <= {spec['maximum']}")
        if "enum" in spec and value not in spec["enum"]:
            problems.append(f"{name} must be one of {spec['enum']}")
        if kind == "string" and name in required and isinstance(value, str) and not value.strip():
            problems.append(f"{name} must not be empty")
    if problems:
        raise ValueError("; ".join(problems))
    return arguments


# --------------------------------------------------------------------------- framing

def read_message(stream: BinaryIO) -> tuple[bytes | None, str]:
    """Read one frame. Returns (body, framing); body None means end of input.

    Raises FrameError for frames that cannot be read safely. A fatal FrameError means the
    framing is lost and the caller should reply once and stop reading.
    """
    while True:
        line = stream.readline(MAX_FRAME_BYTES + 2)
        if not line:
            return None, "ndjson"
        terminated = line.endswith(b"\n")
        payload = line[:-1] if terminated else line
        if payload.endswith(b"\r"):
            payload = payload[:-1]
        if len(payload) > MAX_FRAME_BYTES:
            if not terminated and len(line) >= MAX_FRAME_BYTES + 2:
                while True:  # discard the rest of the oversized line
                    rest = stream.readline(65536)
                    if not rest or rest.endswith(b"\n"):
                        break
            raise FrameError(INVALID_REQUEST, "Frame exceeds the maximum size", "ndjson")
        stripped = payload.strip()
        if not stripped:
            continue
        if not stripped.lower().startswith(b"content-length:"):
            return stripped, "ndjson"
        raw_length = stripped.split(b":", 1)[1].strip()
        digits_ok = raw_length.isascii() and raw_length.isdigit()
        # Check the digit count before int(): a huge digit string must never reach int().
        if digits_ok and (len(raw_length) > 12 or int(raw_length) > MAX_FRAME_BYTES):
            raise FrameError(
                INVALID_REQUEST, "Content-Length exceeds the maximum frame size", "lsp", fatal=True)
        saw_blank = False
        for _ in range(MAX_HEADER_LINES):  # consume remaining headers up to the blank line
            header = stream.readline(65536)
            if not header:
                raise FrameError(PARSE_ERROR, "Truncated frame headers", "lsp", fatal=True)
            if not header.strip():
                saw_blank = True
                break
        if not saw_blank:
            raise FrameError(
                INVALID_REQUEST, "Too many header lines without a blank separator", "lsp", fatal=True)
        if not digits_ok:
            raise FrameError(INVALID_REQUEST, "Invalid Content-Length header", "lsp")
        length = int(raw_length)
        body = stream.read(length)
        if len(body) != length:
            raise FrameError(
                PARSE_ERROR,
                f"Truncated frame: expected {length} bytes, received {len(body)}",
                "lsp",
                fatal=True,
            )
        return body, "lsp"


def write_message(stream: BinaryIO, payload: Any, framing: str) -> None:
    # ensure_ascii keeps the output pure ASCII, so unpaired surrogates can never break encoding.
    body = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    if framing == "lsp":
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def _reject_constant(name: str) -> Any:
    raise ValueError(f"Non-standard JSON constant: {name}")


def decode_frame(body: bytes) -> Any:
    """Strict JSON decode. Raises ValueError for anything that is not valid JSON."""
    try:
        return json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except RecursionError as exc:
        raise ValueError("JSON nesting too deep") from exc


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _valid_request_id(value: Any) -> bool:
    return value is None or isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def _skill_name(skill: Any) -> str:
    return skill.name if hasattr(skill, "name") else str(skill.get("name", ""))


def _tool_result(payload: dict[str, Any], *, is_error: bool) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=True)}],
        "isError": is_error,
    }


_BACKGROUND_ONLY_ARGS = (
    "request_key", "owner_session", "owner_generation", "attempt_id", "contract_fingerprint", "input_revision",
    "task_id",
)
_DELIVERY_BINDING = ("project", "recipient_endpoint", "recipient_session", "recipient_pane", "recipient_generation")
_DELIVERY_FENCE = ("delivery_id", *_DELIVERY_BINDING, "claim_token", "request_id")
_DELIVERY_IDENTITY = ("task_id", "attempt_id", "contract_fingerprint")
# operation -> (required arguments, optional arguments); anything else is refused.
_DELIVERY_ARGS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "enqueue": ((*_DELIVERY_BINDING, "event_id", "request_id", "message"),
                (*_DELIVERY_IDENTITY, "logical_request_key", "role", "priority", "ttl_sec", "max_attempts")),
    "claim": (_DELIVERY_BINDING, ("lease_ttl",)),
    "confirm_receipt": (_DELIVERY_FENCE, _DELIVERY_IDENTITY),
    "ack": (_DELIVERY_FENCE, _DELIVERY_IDENTITY),
    "action": ((*_DELIVERY_FENCE, "action_payload"), _DELIVERY_IDENTITY),
    "record": (("delivery_id", "kind"), ("evidence",)),
    "status": ((), ("project", "delivery_id")),
    "reconcile": ((), ("project",)),
}


def _redact_claim_tokens(value: Any) -> Any:
    """Drop every claim_token key, at any depth: only a claim response may carry one."""
    if isinstance(value, dict):
        return {key: _redact_claim_tokens(item) for key, item in value.items() if key != "claim_token"}
    if isinstance(value, list):
        return [_redact_claim_tokens(item) for item in value]
    return value


def _insert_row(conn: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    columns = list(row)
    conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [row[c] for c in columns],
    )


# --------------------------------------------------------------------------- server

class PitloopMcpServer:
    def __init__(
        self,
        *,
        db_path: Path | None = None,
        state_path: Path | None = None,
        config_path: Path | None = None,
        runner: Callable[..., Any] | None = None,
        pool_runner: Callable[..., Any] | None = None,
        critic_runner: Callable[..., Any] | None = None,
        critic_available_fn: Callable[[str], bool] | None = None,
        skills_dir: Path | None = None,
        workspace_profile: str | None = None,
        job_launcher: Callable[[str, str], Any] | None = None,
    ) -> None:
        # An explicit workspace profile (pitloop -P ... mcp) beats per-call directory matching.
        self.workspace_profile = (workspace_profile or "").strip() or None
        # Explicit paths pin the server; otherwise each call follows the active workspace profile.
        self._pinned_db_path = Path(db_path) if db_path is not None else None
        self._pinned_state_path = Path(state_path) if state_path is not None else None
        self.config_path = Path(config_path) if config_path is not None else None
        self.runner = runner or subprocess.run
        # Finding D / enforcement report of the gate's reviewer resolution, keyed by (project, task).
        self._override_reports: dict[tuple[str, str], dict[str, Any]] = {}
        self.pool_runner = pool_runner or subprocess.run
        self.critic_runner = critic_runner
        self.critic_available_fn = critic_available_fn
        self.skills_dir = Path(skills_dir) if skills_dir is not None else None
        # Starts the worker for a ready background job: (job_id, profile) -> worker PID.
        self.job_launcher = job_launcher or self._spawn_job_worker
        self._handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "pitloop_delegate": self._tool_delegate,
            "pitloop_dispatch": self._tool_dispatch,
            "pitloop_gate": self._tool_gate,
            "pitloop_status": self._tool_status,
            "pitloop_delegate_status": self._tool_delegate_status,
            "pitloop_delegate_cancel": self._tool_delegate_cancel,
            "pitloop_delegate_reconcile": self._tool_delegate_reconcile,
            "pitloop_planner_delivery": self._tool_planner_delivery,
        }

    @property
    def db_path(self) -> Path:
        return self._pinned_db_path if self._pinned_db_path is not None else default_db_path()

    @db_path.setter
    def db_path(self, value: Path) -> None:
        self._pinned_db_path = Path(value)

    @property
    def state_path(self) -> Path:
        return self._pinned_state_path if self._pinned_state_path is not None else default_state_path()

    @state_path.setter
    def state_path(self, value: Path) -> None:
        self._pinned_state_path = Path(value)

    # ---- JSON-RPC layer

    def handle_message(self, message: Any) -> Any:
        """Handle one decoded message (or batch). Returns a response, a list, or None."""
        if isinstance(message, list):
            if not message:
                return _error(None, INVALID_REQUEST, "Invalid Request: empty batch")
            replies = [r for r in (self._handle_one(item) for item in message) if r is not None]
            return replies or None
        return self._handle_one(message)

    def _handle_one(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return _error(None, INVALID_REQUEST, "Invalid Request")
        has_id = "id" in message
        request_id = message.get("id")
        if has_id and not _valid_request_id(request_id):
            return _error(None, INVALID_REQUEST, "Invalid Request: id must be a string, integer or null")
        reply_id = request_id if has_id else None
        if message.get("jsonrpc") != "2.0":
            return _error(reply_id, INVALID_REQUEST, 'Invalid Request: jsonrpc must be "2.0"')
        method = message.get("method")
        if not isinstance(method, str):
            if has_id and ("result" in message or "error" in message):
                return None  # a response to a server request; we send none
            return _error(reply_id, INVALID_REQUEST, "Invalid Request: missing method")
        params = message.get("params")
        if params is not None and not isinstance(params, dict):
            return _error(request_id, INVALID_PARAMS, "params must be an object") if has_id else None
        try:
            result = self._dispatch(method, params or {})
        except _MethodNotFound:
            return _error(request_id, METHOD_NOT_FOUND, f"Method not found: {method}") if has_id else None
        except _InvalidParams as exc:
            return _error(request_id, INVALID_PARAMS, str(exc)) if has_id else None
        except Exception as exc:  # never crash the loop
            _log(f"internal error in {method}: {traceback.format_exc()}")
            return _error(request_id, INTERNAL_ERROR, f"Internal error: {exc}") if has_id else None
        if not has_id:
            return None  # notification
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "pitloop", "version": PITLOOP_VERSION},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOL_DEFINITIONS}
        if method == "tools/call":
            return self._call_tool(params)
        if method.startswith("notifications/"):
            return {}
        raise _MethodNotFound(method)

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        handler = self._handlers.get(name) if isinstance(name, str) else None
        if handler is None:
            raise _InvalidParams(f"Unknown tool: {name!r}")
        try:
            # Only an omitted "arguments" defaults to {}; an explicit null or non-object is rejected.
            arguments = validate_arguments(
                _TOOL_SCHEMAS[name], params["arguments"] if "arguments" in params else {})
            profile = self._call_profile(name, arguments)
            with activate_workspace_profile(profile), contextlib.redirect_stdout(sys.stderr):
                self._enforce_mcp_enabled(name, profile)
                payload = handler(arguments)
            return _tool_result(payload, is_error=False)
        except ToolFailure as exc:
            return _tool_result({"error": str(exc), **exc.payload}, is_error=True)
        except Exception as exc:
            _log(f"tool {name} failed: {type(exc).__name__}: {exc}")
            return _tool_result({"error": f"{type(exc).__name__}: {exc}"}, is_error=True)

    # ---- stdio loop

    def serve(self, stdin: BinaryIO, stdout: BinaryIO) -> None:
        while True:
            try:
                body, framing = read_message(stdin)
            except FrameError as exc:
                write_message(stdout, _error(None, exc.code, exc.message), exc.framing)
                if exc.fatal:
                    return
                continue
            if body is None:
                return
            try:
                message = decode_frame(body)
            except (ValueError, UnicodeDecodeError):
                write_message(stdout, _error(None, PARSE_ERROR, "Parse error"), framing)
                continue
            try:
                reply = self.handle_message(message)
            except Exception:  # defensive: handle_message already guards each request
                _log(f"unhandled error: {traceback.format_exc()}")
                reply = _error(None, INTERNAL_ERROR, "Internal error")
            if reply is not None:
                write_message(stdout, reply, framing)

    # ---- helpers

    def _call_profile(self, tool: str, arguments: dict[str, Any]) -> Any:
        """Pick the profile before any config check or database choice.

        A job follow-up uses the profile named in its job handle, not the server directory, so a job
        submitted into another profile stays reachable. A pinned server (`-P` or PITLOOP_PROFILE)
        never crosses into a different profile.
        """
        owner = self._owning_profile(tool, arguments)
        if owner is None:
            return resolve_workspace_profile(
                explicit=self.workspace_profile, target_path=self._profile_target(tool, arguments),
            )
        pinned = self.workspace_profile or (os.environ.get(PROFILE_ENV) or "").strip() or None
        if pinned is not None and owner != pinned:
            raise ToolFailure(
                f"{tool} refused: the job belongs to profile {owner or '(none)'!r}, "
                f"but this server is pinned to profile {pinned!r}.",
                {"refused": True, "reason": "profile_mismatch", "job_profile": owner, "server_profile": pinned},
            )
        return resolve_workspace_profile(explicit=owner) if owner else None

    @staticmethod
    def _owning_profile(tool: str, arguments: dict[str, Any]) -> str | None:
        """The profile a job tool must use ("" for none), or None to resolve as usual."""
        if tool in ("pitloop_delegate_status", "pitloop_delegate_cancel"):
            return job_handle_profile(arguments["job_id"])  # None for a bare legacy ID
        if tool == "pitloop_delegate_reconcile" and "profile" in arguments:
            return arguments["profile"].strip()
        return None

    @staticmethod
    def _profile_target(tool: str, arguments: dict[str, Any]) -> str:
        """The directory that selects the workspace profile for one tool call."""
        if tool == "pitloop_dispatch" and arguments.get("repo"):
            return str(Path(str(arguments["repo"])).expanduser())
        if tool == "pitloop_delegate" and arguments.get("cwd"):
            return str(Path(str(arguments["cwd"])).expanduser())
        return os.getcwd()

    def _enforce_mcp_enabled(self, tool: str, profile: Any) -> None:
        try:
            cfg = load_config(self.config_path)
        except (ValueError, OSError):
            if tool == "pitloop_status":  # status stays readable when the config is broken
                return
            raise
        if not cfg.mcp.enabled:
            where = f"profile '{profile.name}'" if profile is not None else "this configuration"
            raise ToolFailure(f"MCP tools are disabled for {where}.")

    def _machine(self) -> TaskStateMachine:
        return TaskStateMachine(self.db_path, self.state_path)

    def _worktree_head(self, task: Any) -> str | None:
        worktree = Path(task.worktree) if task.worktree else default_worktree_path(
            Path(task.repo_root), task.task_id)
        try:
            done = subprocess.run(
                ["git", "-C", str(worktree), "rev-parse", "HEAD"],
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    def _head_drift(self, task: Any, verified_head: str) -> dict[str, str | None] | None:
        """Return drift detail when the worktree HEAD is no longer the verified commit."""
        current = self._worktree_head(task)
        if current and verified_head and (
            current.startswith(verified_head) or verified_head.startswith(current)
        ):
            return None
        return {"verified_head": verified_head, "current_head": current}

    # ---- tool: delegate

    def _tool_delegate(self, a: dict[str, Any]) -> dict[str, Any]:
        cfg = load_config(self.config_path)
        cwd = Path(a["cwd"]).expanduser() if a.get("cwd") else None
        if cwd is not None and not cwd.is_dir():
            raise ValueError(f"cwd is not a directory: {cwd}")
        paths = a.get("paths") or []
        prompt = a["prompt"]
        if paths:
            prompt = prompt.rstrip() + "\n\nFiles in scope:\n" + "\n".join(f"- {p}" for p in paths)
        parent = str(a.get("parent_harness") or "").strip().lower()
        harness = parent if parent in SUPPORTED_DELEGATION_HARNESSES else "claude"
        model = (a.get("model") or "").strip()
        model = model if model.lower() != "auto" else ""
        inferred = infer_harness_from_model(model)
        if inferred is not None:
            from .harnesses import resolve_harness_spec
            if resolve_harness_spec(harness)[0].family != resolve_harness_spec(inferred)[0].family:
                harness = inferred
        background_only = [name for name in _BACKGROUND_ONLY_ARGS if name in a]
        if a.get("background", False):
            if a.get("dry_run", False):
                raise ValueError("background and dry_run cannot be combined")
            return self._delegate_background(a, cfg, prompt=prompt, harness=harness, model=model, cwd=cwd,
                                             files=len(paths) or None)
        if background_only:
            raise ValueError(f"{', '.join(background_only)} requires background=true")
        result = run_delegation(
            a["task_class"],
            prompt,
            model=model or None,
            harness=harness,
            cwd=cwd,
            files=len(paths) or None,
            allowed_families=cfg.allowed_subagent_families,
            custom_harnesses=cfg.harnesses,
            dry_run=bool(a.get("dry_run", False)),
        )
        banner = format_delegate_banner(result)
        _log(banner)
        payload: dict[str, Any] = {
            "banner": banner,
            "task_class": result.plan.task_class,
            "harness": result.plan.harness,
            "model": result.plan.model,
            "dry_run": result.dry_run,
            "summary": result.summary,
            "notes": list(result.notes),
            "output_path": result.output_path,
            "est_tokens_saved": result.est_tokens_saved,
            "duration_ms": result.duration_ms,
        }
        if result.dry_run:
            payload["command"] = list(result.command)
        if a.get("record", True) and not result.dry_run:
            try:
                with self._machine() as machine:
                    payload["delegation_id"] = machine.record_delegation_event(
                        parent_harness=a.get("parent_harness") or "unknown",
                        task_class=result.plan.task_class,
                        worker_harness=result.plan.harness,
                        worker_model=result.plan.model,
                        profile=result.plan.profile,
                        effort=result.plan.effort,
                        project=a.get("project"),
                        raw_est_tokens=result.full_chars // 4,
                        summary_tokens=result.summary_chars // 4,
                        outcome="completed" if result.exit_code == 0 else f"exit:{result.exit_code}",
                    )
            except Exception as exc:
                payload["failed_step"] = "record_delegation_event"
                payload["record_error"] = f"{type(exc).__name__}: {exc}"
                raise ToolFailure(
                    "The worker finished, but recording the delegation_events row failed "
                    f"({type(exc).__name__}: {exc}). The summary and output_path are still valid.",
                    payload,
                ) from exc
        return payload

    # ---- background delegation jobs (DelegationJobs)

    def _jobs(self, cfg: Any | None = None) -> DelegationJobs:
        # An explicit config path pins the policy; otherwise the service rereads the live file per call.
        if cfg is None and self.config_path is not None:
            cfg = load_config(self.config_path)
        return DelegationJobs(self.db_path, config=cfg)

    def _spawn_job_worker(self, job_id: str, profile: str) -> int:
        return spawn_background_worker(
            db_path=self.db_path, profile=profile, job_id=job_id,
            config_path=self.config_path if self.config_path is not None else default_config_path(),
        )

    def _delegate_background(self, a: dict[str, Any], cfg: Any, *, prompt: str, harness: str, model: str,
                             cwd: Path | None, files: int | None) -> dict[str, Any]:
        # Resolve the plan first (runs nothing), so a bad harness or model fails before intake.
        plan = run_delegation(
            a["task_class"], prompt, model=model or None, harness=harness, cwd=cwd, files=files,
            allowed_families=cfg.allowed_subagent_families, custom_harnesses=cfg.harnesses, dry_run=True,
        ).plan
        job_payload = background_job_payload(
            a["task_class"], prompt, harness=harness, model=model or None, cwd=cwd, files=files)
        jobs = self._jobs(cfg)
        try:
            job = self._submit_background(jobs, a, job_payload, cwd)
        except ValueError as exc:  # background_delegation_disabled, stale_binding, request_key_payload_mismatch, ...
            raise ToolFailure(f"background delegation refused: {exc}", {"refused": True, "reason": str(exc)}) from exc
        return _redact_claim_tokens({
            "background": True, **job,
            "task_class": plan.task_class, "harness": plan.harness, "model": plan.model,
        })

    def _submit_background(self, jobs: DelegationJobs, a: dict[str, Any], job_payload: dict[str, Any],
                           cwd: Path | None) -> dict[str, Any]:
        return submit_background_delegation(
            jobs,
            project=a.get("project") or (cwd or Path.cwd()).name,
            request_key=a.get("request_key") or f"mcp-delegate:{uuid.uuid4().hex}",
            payload=job_payload,
            owner_session=a.get("owner_session") or f"mcp-server:{os.getpid()}",
            owner_generation=a.get("owner_generation", 1),
            task_id=a.get("task_id", ""),
            attempt_id=a.get("attempt_id", 1),
            contract_fingerprint=a.get("contract_fingerprint", ""),
            input_revision=a.get("input_revision", ""),
            launcher=lambda job_id: self.job_launcher(job_id, jobs.profile),
        )

    def _tool_delegate_status(self, a: dict[str, Any]) -> dict[str, Any]:
        return _redact_claim_tokens(self._jobs().get_status(a["job_id"]))

    def _tool_delegate_cancel(self, a: dict[str, Any]) -> dict[str, Any]:
        return _redact_claim_tokens(self._jobs().cancel_job(a["job_id"], reason=a.get("reason", "cancelled")))

    def _tool_delegate_reconcile(self, a: dict[str, Any]) -> dict[str, Any]:
        jobs = self._jobs()
        # Group liveness: a dead supervisor whose harness still runs keeps its slot.
        report = jobs.reconcile_jobs(pid_alive=worker_group_alive)
        launched, errors = launch_ready_jobs(jobs, lambda job_id: self.job_launcher(job_id, jobs.profile))
        report["launched"] = launched
        if errors:
            report["launch_errors"] = errors
        return _redact_claim_tokens(report)

    # ---- tool: planner_delivery (PlannerInbox)

    def _tool_planner_delivery(self, a: dict[str, Any]) -> dict[str, Any]:
        operation = a["operation"]
        required, optional = _DELIVERY_ARGS[operation]
        problems = [f"missing required argument for {operation}: {name}" for name in required if name not in a]
        problems += [f"argument not used by {operation}: {name}"
                     for name in a if name != "operation" and name not in required and name not in optional]
        if problems:
            raise ValueError("; ".join(problems))
        inbox = PlannerInbox(
            self.db_path, config=load_config(self.config_path) if self.config_path is not None else None)
        fields = {name: value for name, value in a.items() if name != "operation"}
        try:
            if operation == "enqueue":
                # Never forwards allow_drain_internal: external intake obeys background_delegation_enabled.
                return {"operation": operation, "item": _redact_claim_tokens(inbox.enqueue(**fields))}
            if operation == "claim":
                item = inbox.claim(**fields)  # the one response that carries the claimant's token
                return {"operation": operation, "item": item}
            if operation == "status":
                return {"operation": operation, **_redact_claim_tokens(inbox.status(**fields))}
            if operation == "reconcile":
                return {"operation": operation, **_redact_claim_tokens(inbox.reconcile(**fields))}
            if operation == "record":
                return {"operation": operation, **_redact_claim_tokens(inbox.record(
                    fields["delivery_id"], fields["kind"], evidence=fields.get("evidence")))}
            delivery_id = fields.pop("delivery_id")
            if operation == "confirm_receipt":
                return {"operation": operation, "item": _redact_claim_tokens(inbox.confirm_receipt(delivery_id, **fields))}
            if operation == "ack":
                return {"operation": operation, "action": _redact_claim_tokens(inbox.ack(delivery_id, **fields))}
            action_payload = fields.pop("action_payload")
            return {"operation": operation, "action": _redact_claim_tokens(
                inbox.submit_action(delivery_id, action_payload=action_payload, **fields))}
        except DeliveryRefused as refused:
            raise ToolFailure(f"{operation} refused: {refused.reason}",
                              {"operation": operation, "refused": True, "reason": refused.reason}) from refused
        except ValueError as exc:
            raise ToolFailure(f"{operation} refused: {exc}",
                              {"operation": operation, "refused": True, "reason": str(exc)}) from exc

    # ---- tool: dispatch

    def _routing_connection(self) -> sqlite3.Connection:
        """A connection for read-only routing (dry runs): never creates or writes the live DB."""
        if self.db_path.exists():
            conn = sqlite3.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            except BaseException:
                conn.close()  # a broken existing DB is an error, never silently replaced by an empty one
                raise
            return conn
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(SQLITE_DDL)
        return conn

    def _snapshot_task(self, conn: sqlite3.Connection, project: str, task_id: str) -> dict[str, Any]:
        """Capture every row a dispatch can change for this task id, for exact rollback."""
        key = (project, task_id)

        def rows(table: str) -> list[dict[str, Any]]:
            try:
                return [dict(r) for r in conn.execute(
                    f"SELECT * FROM {table} WHERE project = ? AND task_id = ?", key)]
            except sqlite3.OperationalError:
                return []

        snap: dict[str, Any] = {
            "tasks": rows("tasks"),
            "task_routing": rows("task_routing"),
            "task_goals": rows("task_goals"),
            # CP03: a failed launch=True dispatch must leave zero active bindings behind.
            "task_runtime_bindings": rows("task_runtime_bindings"),
            "max_event": conn.execute(
                "SELECT COALESCE(MAX(event_id), 0) FROM task_events WHERE project = ? AND task_id = ?", key,
            ).fetchone()[0],
            "active": {},
        }
        for table, key_col in _EVIDENCE_TABLES:
            try:
                snap["active"][table] = (key_col, [r[0] for r in conn.execute(
                    f"SELECT {key_col} FROM {table} WHERE project = ? AND task_id = ? "
                    "AND COALESCE(superseded, 0) = 0", key)])
            except sqlite3.OperationalError:
                continue
        try:
            # Live acceptance audit rows are superseded by a recut too; restore them exactly.
            snap["accepted_events"] = [r[0] for r in conn.execute(
                "SELECT event_id FROM task_events WHERE project = ? AND task_id = ? "
                "AND source = 'accepted' AND COALESCE(superseded, 0) = 0", key)]
        except sqlite3.OperationalError:
            snap["accepted_events"] = []
        return snap

    def _restore_task(self, project: str, task_id: str, snap: dict[str, Any],
                      owned_events: list[int], expected_row: dict[str, Any] | None) -> bool:
        """Undo exactly this dispatch's writes in one transaction.

        Only the event rows this dispatch created are deleted. If another writer has changed any
        column of the persisted task row (even within the same second) or appended a newer event,
        nothing is undone and False is returned.
        """
        key = (project, task_id)
        try:
            with self._machine() as machine:
                conn = machine.connection
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    cur = conn.execute(
                        "SELECT * FROM tasks WHERE project = ? AND task_id = ?", key)
                    row = cur.fetchone()
                    if row is not None and expected_row is not None:
                        cols = [c[0] for c in cur.description]
                        if dict(zip(cols, row)) != expected_row:
                            return False
                    if owned_events:
                        conn.execute(
                            f"DELETE FROM task_events WHERE event_id IN ({', '.join('?' for _ in owned_events)})",
                            owned_events,
                        )
                    reset_task_lessons(conn, project=project, task_id=task_id)
                    for table in ("tasks", "task_routing", "task_goals", "task_runtime_bindings"):
                        try:
                            conn.execute(f"DELETE FROM {table} WHERE project = ? AND task_id = ?", key)
                        except sqlite3.OperationalError:
                            continue
                        for row in snap.get(table, []):
                            _insert_row(conn, table, row)
                    for table, (key_col, ids) in snap["active"].items():
                        if ids:
                            conn.execute(
                                f"UPDATE {table} SET superseded = 0 WHERE project = ? AND task_id = ? "
                                f"AND {key_col} IN ({', '.join('?' for _ in ids)})",
                                (*key, *ids),
                            )
                    accepted = snap.get("accepted_events") or []
                    if accepted:
                        conn.execute(
                            "UPDATE task_events SET superseded = 0 WHERE project = ? AND task_id = ? "
                            f"AND event_id IN ({', '.join('?' for _ in accepted)})",
                            (*key, *accepted),
                        )
                try:
                    machine.publish_state()
                except Exception as exc:
                    _log(f"state republish after rollback failed: {exc}")
                return True
        except Exception as exc:
            _log(f"could not roll back task {project}/{task_id}: {exc}")
            return False

    def _tool_dispatch(self, a: dict[str, Any]) -> dict[str, Any]:
        cfg = load_config(self.config_path)
        # Ambient registry for helpers that resolve names without an explicit config
        # (state transitions, adapters): the same enabled registry the CLI uses.
        with use_custom_harnesses(cfg.harnesses):
            return self._tool_dispatch_in_registry(a, cfg)

    def _tool_dispatch_in_registry(self, a: dict[str, Any], cfg: Any) -> dict[str, Any]:
        profile = get_active_workspace_profile()
        where = f" for profile '{profile.name}'" if profile is not None else ""
        # Finding D first: the override file is inspected at entry, before any refusal, dry-run or
        # routing, so every outcome (including a refusal) names a bad file.
        ignore_override = bool(a.get("ignore_override", False))
        repo_root = resolve_repo_root(Path(a["repo"]).expanduser())
        inspection = inspect_active_override(for_path=repo_root, exclude_paths=cfg.override.exclude_paths)
        entry_problem = inspection.problem_text() if (
            inspection.load_state in PROBLEM_LOAD_STATES and not ignore_override
        ) else None
        entry_payload: dict[str, Any] = (
            {"override_status": inspection.load_state, "override_problem": entry_problem, "warnings": [entry_problem]}
            if entry_problem else {}
        )
        if cfg.mcp.require_allowed_paths and not a.get("allowed_paths"):
            raise ToolFailure(
                f"pitloop_dispatch requires allowed_paths{where} (mcp.require_allowed_paths).", dict(entry_payload),
            )
        project = repo_root.name
        task_id = a["task_id"]
        goal = a["goal"].strip()
        allowed_paths = tuple(a.get("allowed_paths") or ())
        plan = build_gate_execution_plan(cfg, project=project, repo_root=repo_root)
        defaults = resolve_project_defaults(cfg, project)
        tier = a.get("tier") if a.get("tier") is not None else int(defaults["tier"])
        acceptance = (a.get("acceptance_cmd") or "").strip() or plan.default_acceptance_cmd
        if plan.require_acceptance and not (acceptance or "").strip():
            raise ToolFailure(
                f"pitloop_dispatch requires acceptance_cmd{where}; pass acceptance_cmd or configure a default acceptance_cmd.",
                dict(entry_payload),
            )
        # Only an omitted executor means "auto"; an explicit empty or blank name is validated
        # against the registry like any other name (and refused), never silently routed.
        raw_executor = a.get("executor")
        requested = "auto" if raw_executor is None else str(raw_executor).strip()
        dry_run = bool(a.get("dry_run", False))
        if requested != "auto":
            # One enabled registry for discovery, MCP, routing, and launch (no hardcoded enum).
            try:
                enabled = enabled_harness_names(cfg)
            except ValueError as exc:
                raise ToolFailure(
                    f"pitloop_dispatch cannot resolve the enabled harness registry: {exc}", dict(entry_payload),
                ) from exc
            if requested not in enabled:
                raise ToolFailure(
                    f"Unknown or disabled executor {requested!r}; enabled: {', '.join(('auto', *enabled))}. "
                    "Enable a bundled manifest with harnesses.<name> = {\"bundled\": true} in config.json.",
                    dict(entry_payload),
                )

        route_rec = None
        decision = resolve_role_override(
            "executor",
            requested_harness=requested,
            requested_model=a.get("model"),
            override=inspection.override,
            override_state=inspection.load_state,
            override_detail=inspection.detail,
            ignore_override=ignore_override,
            registry=build_registry(cfg.harnesses),
        )
        executor = decision.harness or "auto"
        if executor == "auto":
            if dry_run:
                conn = self._routing_connection()
                try:
                    route_rec = suggest_route(conn, project=project, tier=tier, config=cfg,
                                              packet_text=goal, repo_root=repo_root)
                finally:
                    conn.close()
            else:
                with self._machine() as machine:
                    route_rec = suggest_route(machine.connection, project=project, tier=tier,
                                              config=cfg, packet_text=goal, repo_root=repo_root)
            executor = route_rec.recommended
        model = decision.model
        if model:
            model = resolve_model_for_harness(executor, model, custom=cfg.harnesses)
        elif route_rec is not None and route_rec.metrics.get("model"):
            model = str(route_rec.metrics["model"])

        warnings: list[str] = []
        override_fields: dict[str, Any] = {}
        if decision.override_problem:
            warnings.append(decision.override_problem)
            override_fields = {"override_status": decision.override_state, "override_problem": decision.override_problem}
        elif decision.notice:
            warnings.append(decision.notice)
        bypassed_override = bool(
            ignore_override and inspection.load_state == "valid"
            and inspection.override is not None and inspection.override.executor
        )
        matched_skills: list[Any] = []
        domain = route_rec.metrics.get("domain") if route_rec is not None else None
        try:
            matched_skills = match_skills(goal, cwd=repo_root, global_skills_dir=self.skills_dir, top_k=2)
        except Exception as exc:
            warnings.append(f"skill-match failed: {type(exc).__name__}: {exc}")

        route_payload = {
            "executor": executor,
            "model": model,
            "domain": domain,
            "complexity_score": route_rec.metrics.get("complexity_score") if route_rec else None,
            "profile": route_rec.metrics.get("profile") if route_rec else None,
            "effort": route_rec.metrics.get("effort") if route_rec else None,
            "reason": route_rec.reason if route_rec else f"explicit executor {executor} (pitloop_dispatch)",
        }

        if dry_run:
            return {
                "dry_run": True,
                "task_id": task_id,
                "project": project,
                "branch": f"pitloop/{task_id}",
                "worktree": str(default_worktree_path(repo_root, task_id)),
                "tier": tier,
                "route": route_payload,
                "skills": [_skill_name(s) for s in matched_skills],
                "warnings": warnings,
                **override_fields,
            }

        with self._task_lock(project, task_id):
            return self._dispatch_cut(
                a, cfg, repo_root, project, task_id, goal, allowed_paths, tier, acceptance,
                executor, model, route_rec, route_payload, domain, matched_skills, warnings,
                override_fields=override_fields,
                bypassed_override=inspection if bypassed_override else None,
                ignore_override=ignore_override,
            )

    def _dispatch_cut(
        self, a: dict[str, Any], cfg: Any, repo_root: Path, project: str, task_id: str, goal: str,
        allowed_paths: tuple[str, ...], tier: int, acceptance: str | None, executor: str,
        model: str | None, route_rec: Any, route_payload: dict[str, Any], domain: str | None,
        matched_skills: list[Any], warnings: list[str], *,
        override_fields: dict[str, Any] | None = None, bypassed_override: Any = None,
        ignore_override: bool = False,
    ) -> dict[str, Any]:
        matched_lessons: list[dict[str, Any]] = []
        contract = build_contract(
            task_id=task_id,
            project=project,
            repo_root=str(repo_root),
            goal=goal,
            base_ref="HEAD",
            branch=None,
            worktree=None,
            acceptance_cmd=acceptance,
            allowed_paths=allowed_paths,
            tier=tier,
            executor=executor,
            model=model,
            custom_harnesses=cfg.harnesses,
        )
        worktree_path, branch, base_sha = create_worktree(repo_root, task_id, base_ref="HEAD")
        ensure_worktree_trusted(repo_root, worktree_path)
        snapshot: dict[str, Any] | None = None
        port_lease: Any = None
        port_lease_new = False
        port_lease_report: dict[str, Any] = {}
        task_created = False
        owned_events: list[int] = []
        created_row: dict[str, Any] | None = None
        try:
            contract = replace(contract, base_sha=base_sha, branch=branch, worktree=str(worktree_path))
            contract_path = worktree_path.parent / f"{task_id}.ocx.json"
            prompt_path = worktree_path.parent / f"{task_id}.prompt.md"
            save_contract(contract, contract_path)
            write_prompt_file(contract, prompt_path)
            with self._machine() as machine:
                snapshot = self._snapshot_task(machine.connection, project, task_id)
                from . import cli as ocx_cli  # lazy: shared lease helpers
                leased = ocx_cli._allocate_project_port_lease(machine.connection, cfg, project, task_id)
                if leased is not None:
                    port_lease, port_lease_new = leased
                    port_lease_report = ocx_cli._write_port_env_file(worktree_path, port_lease.env_exports)
                task = machine.create_task(contract, publish=False, custom_harnesses=cfg.harnesses)
                task_created = True
                if bypassed_override is not None:
                    ocx_cli._record_override_bypass_event(
                        machine.connection, task, "cut:ignore-override", bypassed_override,
                    )
                try:
                    owner_pane, owner_session = planner_owner_from_env()
                    explicit_planner = bool(os.environ.get("OCX_PLANNER_PANE", "").strip())
                    if owner_pane and (
                        explicit_planner or os.environ.get("OCX_ROLE", "").strip() != "executor"
                    ):
                        set_task_planner_owner(
                            machine.connection, project, task_id,
                            planner_pane_id=owner_pane, planner_session=owner_session,
                        )
                except Exception as exc:
                    _log(f"could not persist planner owner for {project}/{task_id}: {exc}")

                def _capture_row() -> dict[str, Any] | None:
                    cur = machine.connection.execute(
                        "SELECT * FROM tasks WHERE project = ? AND task_id = ?", (project, task_id))
                    raw = cur.fetchone()
                    if raw is None:
                        return None
                    return dict(zip((c[0] for c in cur.description), raw))

                created_row = _capture_row()
                owned_events = [r[0] for r in machine.connection.execute(
                    "SELECT event_id FROM task_events WHERE project = ? AND task_id = ? AND event_id > ?",
                    (project, task_id, snapshot["max_event"]))]
                # Drop any stale route left by a previous (archived) task with this id, then
                # always record the route actually used, including explicit executor choices.
                with machine.connection:
                    machine.connection.execute(
                        "DELETE FROM task_routing WHERE project = ? AND task_id = ?", (project, task_id))
                task = machine.update_task_routing(
                    task.project,
                    task.task_id,
                    domain=domain,
                    complexity_score=route_payload["complexity_score"],
                    profile=route_payload["profile"],
                    effort=route_payload["effort"],
                    routing_reason=route_payload["reason"],
                )
                created_row = _capture_row()
                owned_events = [r[0] for r in machine.connection.execute(
                    "SELECT event_id FROM task_events WHERE project = ? AND task_id = ? AND event_id > ?",
                    (project, task_id, snapshot["max_event"]))]
                reset_task_lessons(machine.connection, project=task.project, task_id=task.task_id)
                try:
                    matched_lessons = match_lessons(
                        machine.connection,
                        repo=project,
                        changed_paths=list(allowed_paths),
                        domain=domain,
                        top_k=3,
                    )
                except Exception as exc:
                    warnings.append(f"lesson-match failed: {type(exc).__name__}: {exc}")
                # PITLOOP_AUTO_MW=0 renders no automatic context and records no delivery rows.
                # Only lessons actually written into the prompt file are recorded as delivered.
                auto_enabled = _auto_mw_enabled()
                render = self._append_context(
                    prompt_path, task, route_rec, matched_skills, matched_lessons, enabled=auto_enabled,
                ) or {}
                rendered_ids = list(render.get("rendered_lessons") or []) if auto_enabled else []
                recorded_ids: list[Any] = []
                if rendered_ids:
                    try:
                        record_task_lessons(
                            machine.connection, project=task.project, task_id=task.task_id,
                            lesson_ids=rendered_ids,
                        )
                        recorded_ids = rendered_ids
                    except Exception as exc:
                        warnings.append(f"lesson-record failed: {type(exc).__name__}: {exc}")
                delivery = middleware.build_delivery_stages(
                    enabled=auto_enabled,
                    matched=[lesson.get("lesson_id") for lesson in matched_lessons],
                    render=render if auto_enabled else None, recorded=recorded_ids,
                    prompt_path=prompt_path, surface="mcp",
                )
                machine.publish_state()
        except BaseException as failure:
            restored = True
            if task_created and snapshot is not None:
                restored = self._restore_task(project, task_id, snapshot, owned_events, created_row)
            if not restored:
                # Another writer changed this task after we created it: leave it and its worktree.
                if isinstance(failure, Exception):
                    raise ToolFailure(
                        f"Dispatch failed ({type(failure).__name__}: {failure}), but {project}/{task_id} "
                        "was modified concurrently, so it was left in place for manual review."
                    ) from failure
                raise
            try:
                remove_worktree(repo_root, worktree_path, branch=branch, base_ref="HEAD",
                                force=True, delete_branch=True)
                prune_worktree_trust(worktree_path)
            except Exception as exc:
                _log(f"cleanup after failed dispatch left worktree {worktree_path}: {exc}")
            if port_lease is not None and port_lease_new:
                try:
                    from .port_lease import release_port_lease
                    with self._machine() as lease_machine:
                        release_port_lease(
                            lease_machine.connection, project, task_id,
                            run_compose_down=False, expected_lease=port_lease)
                except Exception as exc:
                    _log(f"could not release port lease after failed dispatch: {exc}")
            raise

        payload: dict[str, Any] = {
            "dry_run": False,
            "task": task.to_dict(),
            "contract_path": str(contract_path),
            "prompt_path": str(prompt_path),
            "route": route_payload,
            "skills": [_skill_name(s) for s in matched_skills],
            "lessons": [str(entry.get("lesson_id") or "") for entry in matched_lessons],
            "lesson_delivery": delivery,
            "launched": False,
            "warnings": warnings,
            **(override_fields or {}),
        }
        middleware.write_delivery_record(prompt_path, delivery)
        if port_lease is not None:
            from . import cli as ocx_cli
            payload["port_lease"] = ocx_cli._port_lease_payload(port_lease, port_lease_report)
        if a.get("launch", False):
            # CP04 fast pre-check: a task linked to a stopped goal spawns no child run (the child
            # `run` is fenced again by its own launch claim). launch=False cuts stay allowed.
            stopped = self._goal_stop_problem(project, task_id)
            launch = (
                {"ok": False, "error": f"[{stopped[0]}] {stopped[1]}", "goal_stopped": True}
                if stopped is not None else self._launch(
                    project, task_id, executor, model, ignore_override=ignore_override,
                )
            )
            payload["launch"] = launch
            if isinstance(launch.get("failover"), dict):
                payload["failover"] = launch["failover"]  # a pre-launch cooldown skip, surfaced to the caller
            payload["launched"] = bool(launch.get("ok"))
            dispatch_ok = payload["launched"]
            # The launcher ('pitloop run') records the dispatched stage itself, with the prompt
            # fingerprint taken at launch time, and only once a backend accepted the launch.
            # MCP never rewrites that record. Only when a successful launcher left no record
            # does MCP add one, with preserve_existing so a concurrent writer still wins.
            record = middleware.read_delivery_record(prompt_path)
            if launch.get("handoff"):
                # A pool handoff is not a launch: the nested worker claims it and is the only
                # writer of its dispatch record. Handoff success (outer exit 0) and a confirmed
                # worker start are reported separately, from the launch claim's live status.
                handoff_ok = bool(launch.get("ok"))
                # The same reconciliation the CLI pool parent uses (normal and timed-out
                # handoffs alike): the live worker claim for this task's dispatched attempt, its
                # outcome and the live task row decide; a confirmed worker that failed after its
                # confirmation is a launch failure, never `launched`.
                reconciled = self._reconcile_handoff(
                    launch.get("launch_id"), project=project, task_id=task_id,
                    expected_attempt_id=int(getattr(task, "attempt_id", None) or 1),
                ) if handoff_ok else None
                claim_status = (
                    reconciled.claim_status
                    if reconciled is not None and reconciled.code not in _STALE_HANDOFF_CODES else None
                )
                payload["handoff"] = True
                payload["handoff_ok"] = handoff_ok
                payload["launch_id"] = launch.get("launch_id")
                payload["launch_claim_status"] = claim_status
                if reconciled is not None:
                    payload["launch_outcome"] = reconciled.outcome
                    payload["launch_reconcile_code"] = reconciled.code
                if launch.get("handoff_warning"):
                    payload["handoff_warning"] = launch.get("handoff_warning")
                payload["launched"] = bool(handoff_ok and reconciled is not None and reconciled.launched)
                payload["launch_pending"] = bool(handoff_ok and reconciled is not None and reconciled.launch_pending)
                # A pending handoff is a successful dispatch; a refused/expired/failed claim, a
                # worker that failed after confirmation, a missing claim or a failed handoff is not.
                dispatch_ok = payload["launched"] or payload["launch_pending"]
                if handoff_ok and not dispatch_ok and not launch.get("error"):
                    launch["error"] = (
                        "pool handoff launch claim is missing, mismatched or stale (not this task's live worker claim)"
                        if claim_status is None else
                        f"pool handoff launch claim is {claim_status}"
                        + (f" [{reconciled.code}]: {reconciled.reason}" if reconciled is not None else "")
                    )
            elif payload["launched"] and not ((record or {}).get("dispatched") or {}).get("dispatched"):
                middleware.mark_dispatched(
                    prompt_path, dispatched_prompt=prompt_path, launcher="mcp:dispatch:fallback",
                    preserve_existing=True,
                )
                record = middleware.read_delivery_record(prompt_path)
            payload["lesson_delivery"] = record or delivery
            fresh = self._reload_task(project, task_id)
            if fresh is not None:
                payload["task"] = fresh
            elif isinstance(launch.get("task"), dict):
                payload["task"] = launch["task"]
            if not dispatch_ok:
                raise ToolFailure(f"Task was cut but launch failed: {launch.get('error')}", payload)
        return payload

    def _reconcile_handoff(
        self, launch_id: Any, *, project: str, task_id: str, expected_attempt_id: int | None = None,
    ) -> Any:
        """The shared pool-handoff reconciliation (governance.reconcile_pool_handoff) on a fresh read.

        None when the database cannot be read (fail closed: no launch is reported).
        """
        try:
            with self._machine() as machine:
                return reconcile_pool_handoff(
                    machine.connection, launch_id, project=project, task_id=task_id,
                    expected_attempt_id=expected_attempt_id,
                )
        except Exception as exc:  # cannot read the claim: never report a launch
            _log(f"could not reconcile launch claim {launch_id}: {exc}")
            return None

    def _reload_task(self, project: str, task_id: str) -> dict[str, Any] | None:
        try:
            with self._machine() as machine:
                task = machine.get_task(project, task_id)
                return task.to_dict() if task is not None else None
        except Exception as exc:
            _log(f"could not reload task {project}/{task_id}: {exc}")
            return None

    def _append_context(self, prompt_path: Path, task: Any, route_rec: Any,
                        skills: list[Any], lessons: list[dict[str, Any]], *,
                        enabled: bool = True) -> dict[str, Any]:
        """Render the auto-context block through the shared middleware renderer.

        Disabled middleware (PITLOOP_AUTO_MW=0) writes nothing to the prompt file.
        """
        if not enabled:
            return {
                "prompt_injected": False, "rendered_lessons": [], "skip_reason": "auto_mw_disabled",
                "block_sha256": None, "prompt_sha256": middleware.prompt_sha256(prompt_path), "truncated_lines": 0,
            }
        lines: list[str] = []
        lesson_lines: list[tuple[int, Any]] = []
        if route_rec is not None:
            lines.append(
                f"- Route: {task.executor} ({task.model or 'default'}, "
                f"profile={route_rec.metrics.get('profile') or 'standard'}, "
                f"effort={route_rec.metrics.get('effort') or 'high'})"
            )
        lines.append(
            "- Cheap delegation: use \x60pitloop delegate-run --class bulk-read|research\x60 "
            "for large read-only exploration"
        )
        for skill in skills[:2]:
            name = _skill_name(skill)
            if name:
                lines.append(f"- Skill: \x60{name}\x60 ({getattr(skill, 'path', '')})")
        for lesson in lessons[:3]:
            summary = str(lesson.get("summary") or "").strip()[:140]
            if summary:
                lesson_lines.append((len(lines), lesson.get("lesson_id")))
                lines.append(f"- Lesson [{lesson.get('kind') or 'lesson'}]: {summary}")
        return middleware.render_auto_context(prompt_path, lines, lesson_lines)

    def _goal_stop_problem(self, project: str, task_id: str) -> tuple[str, str] | None:
        """The CP04 stop refusal for this task's linked goal, or None (fail closed on read errors)."""
        try:
            with self._machine() as machine:
                return goal_stop_problem(machine.connection, project, task_id)
        except (sqlite3.Error, GovernanceError) as exc:
            return ("goal_control_unreadable", f"{type(exc).__name__}: {exc}")

    def _launch(
        self, project: str, task_id: str, executor: str, model: str | None, *, ignore_override: bool = False,
    ) -> dict[str, Any]:
        """Launch through the existing 'run --pool' path (backends.py / herdr.py)."""
        argv = [
            sys.executable, "-m", "pitloop.cli",
            "--db", str(self.db_path), "--state-out", str(self.state_path),
            "run", task_id, "--project", project, "--pool", "--executor", executor, "--json",
        ]
        if model:
            argv += ["--model", model]
        if ignore_override:
            argv += ["--ignore-override"]
        if self.config_path is not None:
            argv += ["--config-path", str(self.config_path)]
        env = dict(os.environ)
        env.update(worker_profile_env(env))
        package_parent = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = package_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        try:
            proc = self.runner(argv, capture_output=True, text=True, timeout=120, env=env,
                               stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        out: dict[str, Any] = {"ok": proc.returncode == 0, "exit_code": proc.returncode}
        stdout = (proc.stdout or "").strip()
        if stdout:
            try:
                parsed = json.loads(stdout.splitlines()[-1])
                if isinstance(parsed, dict):
                    out["pane_id"] = parsed.get("pane_id")
                    out["backend"] = parsed.get("backend")
                    if isinstance(parsed.get("failover"), dict):
                        out["failover"] = parsed["failover"]
                    if parsed.get("handoff"):
                        # Pool handoff only: the nested run claims this launch and marks it running.
                        out["handoff"] = True
                        out["launch_id"] = parsed.get("launch_id")
                        if parsed.get("reconciled_claim_status"):
                            # The handoff timed out after the nested worker already took the claim.
                            out["reconciled_claim_status"] = parsed.get("reconciled_claim_status")
                            out["handoff_warning"] = parsed.get("handoff_warning")
                    if isinstance(parsed.get("task"), dict):
                        out["task"] = parsed["task"]
            except ValueError:
                pass
        if proc.returncode != 0:
            out["error"] = ((proc.stderr or "").strip() or stdout or f"exit {proc.returncode}")[-500:]
        return out

    # ---- tool: gate

    def _acquire_review_lock(self, conn: sqlite3.Connection, project: str, task_id: str) -> str:
        """Atomically claim the right to run a review round for this task.

        The same lock row CLI `review` takes, so an MCP gate and a CLI review never overlap.
        """
        try:
            return acquire_review_admission_lock(conn, project, task_id, ttl_sec=REVIEW_LOCK_TTL_SEC)
        except GovernanceError as error:
            if error.code == "review_in_progress":
                raise ToolFailure(
                    f"A gate, review or dispatch for {project}/{task_id} is already in progress; "
                    "wait for it to finish."
                ) from None
            raise

    def _release_review_lock(self, conn: sqlite3.Connection, project: str, task_id: str, owner: str) -> None:
        try:
            release_review_admission_lock(conn, project, task_id, owner)
        except sqlite3.Error as exc:
            _log(f"could not release review lock for {project}/{task_id}: {exc}")

    @contextlib.contextmanager
    def _task_lock(self, project: str, task_id: str) -> Any:
        """Hold the per-task lock on a dedicated connection for the whole critical section."""
        with self._machine() as lock_machine:
            owner = self._acquire_review_lock(lock_machine.connection, project, task_id)
            try:
                yield
            finally:
                self._release_review_lock(lock_machine.connection, project, task_id, owner)

    def _tool_gate(self, a: dict[str, Any]) -> dict[str, Any]:
        from . import cli as ocx_cli  # lazy: only the gate needs receipts and transition helpers

        cfg = load_config(self.config_path)
        with self._machine() as probe:  # identity only; task state is read after the lock is held
            identity = probe.find_task(a["task_id"], project=a.get("project"))
        # Verify-only and full gates share one lock, so neither can mutate a task mid-review.
        report_key = (identity.project, identity.task_id)
        self._override_reports.pop(report_key, None)
        try:
            with self._task_lock(identity.project, identity.task_id):
                with self._machine() as machine:
                    task = machine.find_task(identity.task_id, project=identity.project)
                    result = self._gate_locked(machine, task, a, cfg, ocx_cli)
        except ToolFailure as failure:
            fields = self._override_report_fields(report_key)
            if fields.get("warnings"):
                fields["warnings"] = list(dict.fromkeys([*(failure.payload.get("warnings") or []), *fields["warnings"]]))
            failure.payload = {**failure.payload, **fields}
            raise
        finally:
            report_fields = self._override_report_fields(report_key)
            self._override_reports.pop(report_key, None)
        if report_fields:
            merged_warnings = list(dict.fromkeys([*(result.get("warnings") or []), *report_fields.get("warnings", [])]))
            result = {**result, **report_fields}
            if merged_warnings:
                result["warnings"] = merged_warnings
        gate_profile = get_active_workspace_profile()
        if gate_profile is not None:
            result["profile"] = gate_profile.name
        return result

    def _override_report_fields(self, key: tuple[str, str]) -> dict[str, Any]:
        """The recorded override report (Finding D fields plus warnings) for one gate call."""
        return dict(self._override_reports.get(key) or {})

    def _resolve_reviewer(
        self, a: dict[str, Any], task: Any, cfg: Any, inspection: Any = None,
    ) -> tuple[str | None, str | None]:
        if inspection is None:  # direct callers; the gate passes the one it already read
            inspection = inspect_active_override(for_path=task.repo_root, exclude_paths=cfg.override.exclude_paths)
        decision = resolve_role_override(
            "reviewer",
            requested_harness=normalize_reviewer_choice(a.get("reviewer")),
            requested_model=a.get("model"),
            override=inspection.override,
            override_state=inspection.load_state,
            override_detail=inspection.detail,
            ignore_override=bool(a.get("ignore_override", False)),
            registry=build_registry(cfg.harnesses),
        )
        report: dict[str, Any] = dict(self._override_reports.get((task.project, task.task_id)) or {})
        message = decision.override_problem or decision.notice
        if decision.override_problem:
            report.setdefault("override_status", decision.override_state)
            report.setdefault("override_problem", decision.override_problem)
        if message and message not in report.get("warnings", []):
            report["warnings"] = [*report.get("warnings", []), message]
        self._override_reports[(task.project, task.task_id)] = report
        reviewer, review_model = decision.harness, decision.model
        if review_model and review_model != a.get("model") and reviewer:
            review_model = resolve_model_for_harness(reviewer, review_model, custom=cfg.harnesses)
        return reviewer, review_model

    @staticmethod
    def _verify_receipt_section(report: Any, verification_id: int) -> dict[str, Any]:
        section = {
            "verification_id": verification_id,
            "base_sha": report.base_sha,
            "head_sha": report.head_sha,
            "patch_id": report.patch_id,
            "passed": report.passed,
            "secret_count": len(report.secret_findings),
            "scope_violation_count": len(report.scope_violations),
            "checks": [c.to_dict() for c in report.checks],
            "created_at": report.created_at,
            "attempt_id": getattr(report, "attempt_id", None),
            "contract_fingerprint": getattr(report, "contract_fingerprint", None),
            "strict_checks": getattr(report, "strict_checks", None),
            "relaxed_flags": getattr(report, "relaxed_flags", None),
        }
        if getattr(report, "scope_exception", None) is not None:
            section["scope_exception"] = dict(report.scope_exception)
        return section

    @staticmethod
    def _write_verify_receipt(ocx_cli: Any, task: Any, report: Any, verification_id: int) -> Path:
        receipt = ocx_cli._default_receipt_path(task)
        section = {
            "verification_id": verification_id,
            "base_sha": report.base_sha,
            "head_sha": report.head_sha,
            "patch_id": report.patch_id,
            "passed": report.passed,
            "secret_count": len(report.secret_findings),
            "scope_violation_count": len(report.scope_violations),
            "checks": [c.to_dict() for c in report.checks],
            "created_at": report.created_at,
        }
        if getattr(report, "scope_exception", None) is not None:
            section["scope_exception"] = dict(report.scope_exception)
        ocx_cli._write_receipt_atomic(
            receipt, project=task.project, task_id=task.task_id, tier=task.tier, section="verify",
            section_payload=section,
        )
        return receipt

    @staticmethod
    def _scope_exception_arg(a: dict[str, Any]) -> str | None:
        value = a.get("scope_exception")
        if value is None:
            return None
        if not isinstance(value, str):
            raise ToolFailure("scope_exception must be a string path")
        return value

    @staticmethod
    def _stage1_payload(task: Any, report: Any, verification_id: int, receipt: Path) -> dict[str, Any]:
        payload = {
            "task_id": task.task_id,
            "project": task.project,
            "stage1": {
                "passed": report.passed,
                "verification_id": verification_id,
                "base_sha": report.base_sha,
                "head_sha": report.head_sha,
                "checks": [{"name": c.name, "passed": c.passed, "summary": c.summary} for c in report.checks],
            },
            "receipt_path": str(receipt),
            "stage2": None,
        }
        if getattr(report, "scope_exception", None) is not None:
            payload["stage1"]["scope_exception"] = dict(report.scope_exception)
        return payload

    def _gate_locked(self, machine: TaskStateMachine, task: Any, a: dict[str, Any],
                     cfg: Any, ocx_cli: Any) -> dict[str, Any]:
        run_review = bool(a.get("run_review", False))
        # Finding D: the override file is read once at the gate boundary, so a bad file is reported
        # on every gate call (verification-only, Stage 1 failure, or a full review).
        override_inspection = inspect_active_override(
            for_path=task.repo_root, exclude_paths=cfg.override.exclude_paths,
        )
        if override_inspection.load_state in PROBLEM_LOAD_STATES and not bool(a.get("ignore_override", False)):
            problem = override_inspection.problem_text()
            self._override_reports[(task.project, task.task_id)] = {
                "override_status": override_inspection.load_state,
                "override_problem": problem,
                "warnings": [problem],
            }
        # Parallel review applies to critic-gated tiers only and always includes the critic.
        parallel = bool(a.get("parallel_review", False)) and task.tier in (2, 3)
        enforce_task_budget(machine, task.project, task.task_id, spec=cfg.budgets)
        task = ocx_cli._ensure_transition_ready(machine, task, "verifying", source="mcp:gate")
        # Bind the whole gate run to the attempt and contract as they are when it starts.
        policy = resolve_contract_policy(task, cfg)
        contract_fp = policy.fingerprint()
        captured_attempt = int(task.attempt_id or 1)
        if parallel:
            run_review = True
            staged = self._parallel_stage(
                machine, task, a, cfg, ocx_cli, contract_fp=contract_fp, override_inspection=override_inspection,
            )
            if staged.get("payload") is not None:
                return staged["payload"]
            report = staged["report"]
        else:
            plan = build_gate_execution_plan(cfg, task)
            report = run_verification(
                task, allow_dirty=bool(a.get("allow_dirty", False)),
                allow_no_acceptance=bool(a.get("allow_no_acceptance", False)),
                allow_zero_tests=bool(a.get("allow_zero_tests", False)),
                scope_exception=self._scope_exception_arg(a),
                attempt_id=task.attempt_id, contract_fingerprint=contract_fp, contract_policy=policy,
                **plan.verification_kwargs(),
            )
        verification_id = save_verification(machine.connection, report, pending=True)
        machine.connection.commit()
        evidence = ("verifications", "verification_id", verification_id)

        run_critic, _skip_reason = should_run_critic(task.tier, force=run_review)
        # A complete gate (Tier 1, or any gate that also runs the critic) is decided by admission.
        complete_gate = run_review or not should_run_critic(task.tier)[0]
        head_drift: dict[str, str | None] | None = None
        if report.passed:
            if not run_critic:
                head_drift = self._head_drift(task, report.head_sha)
                if head_drift is not None:
                    target = ("needs_you", "mcp:gate:drift", "HEAD moved after Stage 1 verification; re-run the gate")
                else:
                    decision = ocx_cli._prospective_admission(
                        machine, task, cfg, report.head_sha, contract_fp, evidence,
                    )
                    target = (
                        ("ready_to_merge", "mcp:gate:tier1", "Stage 1 checks passed (Tier 1 skips AI critic)")
                        if decision.admitted else
                        ("needs_you", "mcp:gate:inadmissible",
                         f"Stage 1 passed but admission refused [{decision.code}]: {decision.reason}"[:300])
                    )
            else:
                target = ("verifying", "mcp:gate:pass",
                          f"Stage 1 passed ({len(report.checks)} checks) · ready for review")
        else:
            failed = ", ".join(c.name for c in report.checks if not c.passed)
            target = ("failed", "mcp:gate:fail", f"Stage 1 failed: {failed}")

        receipt = ocx_cli._default_receipt_path(task)
        try:
            task = ocx_cli._publish_gate_evidence(
                machine, task, evidence=evidence, receipt_target=receipt, section="verify",
                section_payload=self._verify_receipt_section(report, verification_id),
                to_state=target[0], source=target[1], reason=target[2], command="mcp:gate",
                contract_fp=contract_fp, config_path=self.config_path,
            )
        except StaleAttemptError as exc:
            failure = self._stage1_payload(task, report, verification_id, receipt)
            failure["state"] = None
            failure["passed"] = False
            raise ToolFailure(str(exc), failure) from exc
        except ocx_cli.EvidencePersistenceError as exc:
            failure = self._stage1_payload(task, report, verification_id, receipt)
            failure["state"] = machine.find_task(task.task_id, project=task.project).state
            failure["passed"] = False
            self._mark_held(failure, exc, ocx_cli, candidate_sha=report.head_sha,
                            attempt_id=task.attempt_id, contract_fp=contract_fp)
            raise ToolFailure(str(exc), failure) from exc
        payload = self._stage1_payload(task, report, verification_id, receipt)
        if parallel:
            payload["parallel_review"] = True
        if head_drift is not None:
            payload["head_drift"] = head_drift
        if run_review:
            if not report.passed:
                payload["stage2"] = {"skipped": True, "reason": "Stage 1 failed"}
            else:
                try:
                    reviewer, review_model = self._resolve_reviewer(a, task, cfg, inspection=override_inspection)
                    payload["stage2"] = self._run_review(
                        machine, task, reviewer, report, cfg, ocx_cli, model=review_model,
                        review_auth_id=a.get("review_auth_id"), requested_max_rounds=a.get("max_rounds"),
                    )
                except Exception as exc:
                    # Keep Stage 1 results and the task's current state visible on any review failure.
                    payload["state"] = machine.find_task(task.task_id, project=task.project).state
                    if isinstance(exc, ToolFailure):
                        exc.payload = {**payload, **exc.payload}
                        raise
                    raise ToolFailure(f"{type(exc).__name__}: {exc}", payload) from exc
        current = machine.find_task(task.task_id, project=task.project)
        payload["state"] = current.state
        stage2 = payload["stage2"]
        raw_passed = bool(
            report.passed and head_drift is None
            and (stage2 is None or (stage2.get("verdict") == "approve" and not stage2.get("head_drift")))
        )
        # Raw Stage 1 and critic results stay in "stage1"/"stage2"; admission decides a complete gate.
        payload["admission"] = ocx_cli._admission_snapshot(
            machine, task, cfg, report.head_sha, expected_attempt_id=captured_attempt,
            expected_contract_fingerprint=contract_fp, config_path=self.config_path,
        )
        payload["gate_passed"] = raw_passed
        payload["passed"] = bool(raw_passed and (not complete_gate or payload["admission"].get("admitted")))
        return payload

    def _parallel_stage(self, machine: TaskStateMachine, task: Any, a: dict[str, Any],
                        cfg: Any, ocx_cli: Any, contract_fp: str | None = None,
                        override_inspection: Any = None) -> dict[str, Any]:
        """Run fast Stage 1 checks, then acceptance and the critic concurrently.

        Returns {"payload": ...} when the gate finished here, or {"report": ...} when the
        caller should continue down the sequential path (fast-check failure, or a review
        that cannot start, which the sequential path then reports in its usual way).
        """
        allow_dirty = bool(a.get("allow_dirty", False))
        # Everything except the slow acceptance command; a failure here never reaches the critic.
        plan = build_gate_execution_plan(cfg, task)
        verify_kwargs = {
            **plan.verification_kwargs(),
            "allow_no_acceptance": bool(a.get("allow_no_acceptance", False)),
            "allow_zero_tests": bool(a.get("allow_zero_tests", False)),
            "scope_exception": self._scope_exception_arg(a),
            "attempt_id": task.attempt_id,
            "contract_policy": resolve_contract_policy(task, cfg),
        }
        verify_kwargs["contract_fingerprint"] = (
            contract_fp if contract_fp is not None else verify_kwargs["contract_policy"].fingerprint()
        )
        # Fast checks intentionally omit acceptance; the full plan runs before approval.
        fast_kwargs = {**verify_kwargs, "require_acceptance": False, "default_acceptance_cmd": None}
        fast = run_verification(replace(task, acceptance_cmd=None), allow_dirty=allow_dirty, **fast_kwargs)
        if not fast.passed:
            return {"report": fast}
        try:
            reviewer, review_model = self._resolve_reviewer(a, task, cfg, inspection=override_inspection)
            ctx = self._review_prepare(
                machine, task, reviewer, fast, cfg, model=review_model,
                review_auth_id=a.get("review_auth_id"), requested_max_rounds=a.get("max_rounds"),
            )
        except Exception:
            return {"report": run_verification(task, allow_dirty=allow_dirty, **verify_kwargs)}
        guard = self._contract_guard(verify_kwargs["contract_fingerprint"])
        captured_attempt = int(task.attempt_id or 1)
        # Claimed on this (owning) thread before "reviewing" and before the critic is submitted.
        primary_claim = self._claim_primary_review(machine, task, ctx, ocx_cli)
        try:
            # Live row, under BEGIN IMMEDIATE: attempt, contract and launchability (a planner hold
            # committed after the claim is kept); a refusal settles the claim refused.
            task = ocx_cli._enter_primary_reviewing(
                machine, task, source="mcp:gate:review", attempt_id=captured_attempt, contract_guard=guard,
                claim=primary_claim, actor="mcp:gate",
            )
        except StaleAttemptError as exc:  # recreated, amended or held while the fast checks ran
            raise ToolFailure(str(exc), {"stage1": None, "stage2": None, "passed": False}) from exc
        ctx["task"] = task
        ctx["guard"] = guard
        # The worker thread cannot read the database: re-validate the live grant on this thread
        # after "reviewing" and immediately before submitting, and hand it only that fresh result.
        self._revalidate_review_authority(
            machine, task, ctx, ocx_cli, primary_claim, attempt_id=captured_attempt, guard=guard,
        )
        # CP04: spend the primary reviewer claim on this (owning) thread immediately before the
        # critic is submitted; a goal stop committed after the claim starts zero critic processes.
        try:
            ocx_cli._fence_primary_reviewer_claim(machine, primary_claim, actor="mcp:gate")
        except RoundCapError as refused:
            self._refuse_before_launch(
                machine, task, ctx, ocx_cli, primary_claim, refused, attempt_id=captured_attempt, guard=guard,
            )

        # Workers touch no sqlite connection; all persistence happens below on this thread.
        with ThreadPoolExecutor(max_workers=2) as pool:
            verify_future = pool.submit(
                contextvars.copy_context().run, run_verification, task, allow_dirty=allow_dirty, **verify_kwargs,
            )
            critic_future = pool.submit(
                contextvars.copy_context().run, self._review_call, ctx,
                "Stage 1 fast checks passed; acceptance command ran concurrently with this review",
            )
        verify_error = verify_future.exception()
        critic_error = critic_future.exception()
        deferred = critic_error if isinstance(critic_error, CriticFallbackRequested) else None
        critic_value = critic_future.result() if critic_error is None else None
        if deferred is not None:
            # The primary process ran and its model was rejected; the claim stays consumed.
            ocx_cli._settle_launch_claim(machine, primary_claim, "model_rejected", str(deferred), actor="mcp:gate")
        elif critic_error is not None:
            ocx_cli._settle_launch_claim(
                machine, primary_claim, "error", f"{type(critic_error).__name__}: {critic_error}", actor="mcp:gate",
                confirm=False,
            )
        else:
            ocx_cli._settle_critic_claim(machine, primary_claim, critic_value, actor="mcp:gate")
        if verify_error is not None:
            # Stage 1 could not complete: any deferred fallback is declined (zero secondary processes).
            self._leave_reviewing(
                machine, task, f"Stage 1 could not complete: {type(verify_error).__name__}: {verify_error}",
                guard=guard,
            )
            raise ToolFailure(
                f"Stage 1 verification failed to run: {type(verify_error).__name__}: {verify_error}",
            ) from verify_error
        report = verify_future.result()
        if deferred is not None:
            # Owner phase: decline on a failed Stage 1 or a moved range; otherwise claim a fresh
            # secondary launch durably before exactly one fallback process runs.
            decline = None
            if not report.passed:
                decline = "Stage 1 failed; fallback declined"
            elif (report.base_sha, report.head_sha) != (ctx["base_sha"], ctx["head_sha"]):
                decline = "HEAD moved during the review; fallback declined"
            try:
                critic_value, secondary = ocx_cli._owner_critic_fallback(
                    machine, task, cfg, deferred.request, contract_fp=verify_kwargs["contract_fingerprint"],
                    claimed_by="mcp:gate:fallback", decline_reason=decline,
                    authority_check=ctx.get("authority_check"),
                )
                critic_error = None
                ocx_cli._settle_critic_claim(machine, secondary, critic_value, actor="mcp:gate:fallback")
            except Exception as fallback_error:
                critic_value, critic_error = None, fallback_error

        verification_id = save_verification(machine.connection, report, pending=True)
        machine.connection.commit()
        # Keep the task captured at the start of this gate: every write below is bound to its
        # attempt and contract, so a recreated or amended task is never touched.
        receipt = ocx_cli._default_receipt_path(task)
        try:
            # Publish Stage 1 only once its receipt exists; the state is decided by the review below.
            published = ocx_cli._publish_gate_evidence(
                machine, task, evidence=("verifications", "verification_id", verification_id),
                receipt_target=receipt, section="verify",
                section_payload=self._verify_receipt_section(report, verification_id),
                to_state=task.state, source="mcp:gate:verify", reason=task.reason or "", command="mcp:gate",
                contract_fp=verify_kwargs["contract_fingerprint"], config_path=self.config_path,
            )
        except StaleContractError as stale:
            if critic_error is not None:
                failure = self._stage1_payload(task, report, verification_id, receipt)
                failure.update(state=None, passed=False,
                               stage2={"error": f"{type(critic_error).__name__}: {critic_error}"})
                raise ToolFailure(str(stale), failure) from stale
            # Both workers finished but the contract changed meanwhile: nothing is published
            # and the receipt is untouched; keep the completed critic verdict in the refusal.
            # Bound to the range and identity the critic actually reviewed (ctx), never to a
            # HEAD the acceptance run saw later.
            stale_critic = critic_value
            stage2 = self._stale_review_result(
                machine, task, stale_critic, stale, review_id=None, head_sha=ctx["head_sha"],
                attempt_id=ctx.get("attempt_id", captured_attempt), contract_fp=ctx.get("contract_fingerprint"),
                review_identity=self._review_identity(task, stale_critic, ctx),
            )
            same_range = report.base_sha == ctx["base_sha"] and report.head_sha == ctx["head_sha"]
            payload = self._stage1_payload(task, report, verification_id, receipt)
            payload.update(
                parallel_review=True, stage2=stage2, state=stage2["state"], admission=stage2["admission"],
                gate_passed=bool(report.passed and same_range and stage2["verdict"] == "approve"),
                passed=False, stage1_published=False,
            )
            if not same_range:
                payload["head_drift"] = {"reviewed_head": ctx["head_sha"], "verified_head": report.head_sha}
            return {"payload": payload}
        except StaleAttemptError as exc:
            failure = self._stage1_payload(task, report, verification_id, receipt)
            failure["state"] = None
            failure["passed"] = False
            raise ToolFailure(str(exc), failure) from exc
        except ocx_cli.EvidencePersistenceError as exc:
            failure = self._stage1_payload(task, report, verification_id, receipt)
            failure["state"] = machine.find_task(task.task_id, project=task.project).state
            failure["passed"] = False
            self._mark_held(failure, exc, ocx_cli, candidate_sha=report.head_sha,
                            attempt_id=task.attempt_id, contract_fp=verify_kwargs["contract_fingerprint"])
            raise ToolFailure(str(exc), failure) from exc
        payload = self._stage1_payload(published, report, verification_id, receipt)
        payload["parallel_review"] = True
        failed = ", ".join(c.name for c in report.checks if not c.passed)
        moved = (report.base_sha, report.head_sha) != (fast.base_sha, fast.head_sha)
        try:
            if critic_error is not None:
                if not report.passed:
                    machine.transition_task(
                        task.project, task.task_id, "failed", source="mcp:gate:fail",
                        reason=f"Stage 1 failed: {failed}",
                        expected_attempt_id=captured_attempt, contract_guard=guard,
                        # A planner hold committed after Stage 1 published is kept verbatim.
                        expected_from_states=ocx_cli.NON_HELD_RECOVERY_STATES,
                    )
                    payload["stage2"] = {"error": f"{type(critic_error).__name__}: {critic_error}"}
                else:
                    self._review_error(machine, task, critic_error, guard=guard)
            else:
                critic = critic_value
                override: tuple[str, str] | None = None
                if not report.passed:
                    override = ("failed", f"Stage 1 failed: {failed} (critic verdict {critic.verdict} recorded)")
                elif moved:
                    override = ("needs_you", "HEAD moved between fast checks and acceptance; re-run the gate")
                payload["stage2"] = self._review_commit(machine, ctx, critic, ocx_cli, override=override)
        except Exception as exc:
            payload["state"] = machine.find_task(task.task_id, project=task.project).state
            if isinstance(exc, ToolFailure):
                exc.payload = {**payload, **exc.payload}
                raise
            raise ToolFailure(f"{type(exc).__name__}: {exc}", payload) from exc
        current = machine.find_task(task.task_id, project=task.project)
        stage2 = payload["stage2"]
        payload["state"] = current.state
        raw_passed = bool(
            report.passed and not moved
            and stage2 is not None and stage2.get("verdict") == "approve" and not stage2.get("head_drift")
        )
        # Admission is judged for the captured attempt; a recreated task refuses (attempt_mismatch).
        payload["admission"] = ocx_cli._admission_snapshot(
            machine, task, cfg, report.head_sha, expected_attempt_id=captured_attempt,
            expected_contract_fingerprint=verify_kwargs["contract_fingerprint"], config_path=self.config_path,
        )
        payload["gate_passed"] = raw_passed
        payload["passed"] = bool(raw_passed and payload["admission"].get("admitted"))
        return {"payload": payload}

    @staticmethod
    def _stale_review_result(
        machine: TaskStateMachine, task: Any, critic: Any, stale: BaseException, *,
        review_id: int | None, head_sha: str | None, attempt_id: Any, contract_fp: Any,
        review_identity: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """The one structured refusal for a completed critic whose run went stale.

        Keeps the raw critic verdict and the captured identity; nothing is published.
        """
        current = machine.get_task(task.project, task.task_id)
        return {
            "review_identity": review_identity,
            "review_id": review_id, "round_num": critic.round_num, "reviewer": critic.reviewer,
            "model": critic.model, "verdict": critic.verdict, "summary": critic.summary,
            "blockers": [b.to_dict() for b in critic.blockers],
            "notes": [n.to_dict() for n in critic.notes],
            "state": current.state if current is not None else None,
            "passed": False, "stale": True,
            "attempt_id": attempt_id, "contract_fingerprint": contract_fp,
            "admission": {
                "admitted": False, "code": "contract_changed", "reason": str(stale),
                "candidate_sha": head_sha, "attempt_id": attempt_id, "contract_fingerprint": contract_fp,
            },
        }

    @staticmethod
    def _review_identity(task: Any, critic: Any, ctx: dict[str, Any]) -> dict[str, Any]:
        """The shared identity/policy block for this gate's review (receipt and refusals)."""
        strictness = ctx.get("strictness", (True, True))
        return review_identity_payload(
            critic, author_executor=task.executor, author_model=getattr(task, "model", None) or None,
            custom_harnesses=ctx["cfg"].harnesses, enforce_opposite_vendor=strictness[1],
            require_coverage=strictness[0],
        )

    def _contract_guard(self, contract_fp: str | None) -> Any:
        """A transaction guard: the task's contract, under the current config, is still contract_fp."""
        if not contract_fp:
            return None

        def guard(current: Any) -> bool:
            try:
                return contract_fingerprint_for_task(current, load_config(self.config_path)) == contract_fp
            except Exception:
                return False

        return guard

    @staticmethod
    def _mark_held(failure: dict[str, Any], exc: BaseException, ocx_cli: Any, *, candidate_sha: Any,
                   attempt_id: Any, contract_fp: Any) -> bool:
        """Tag a failure payload as a held refusal (never admitted, never passed); True when held."""
        if not isinstance(exc, ocx_cli.TaskHeldError):
            return False
        failure.update(
            held=True, passed=False,
            admission=ocx_cli._held_refusal(exc, candidate_sha=candidate_sha, attempt_id=attempt_id,
                                            contract_fp=contract_fp),
        )
        return True

    def _leave_reviewing(self, machine: TaskStateMachine, task: Any, reason: str, *, guard: Any = None) -> None:
        try:  # clear any open transaction first so the recovery transition can BEGIN
            machine.connection.rollback()
        except sqlite3.Error as rollback_exc:
            _log(f"rollback after failed review failed: {rollback_exc}")
        from . import cli as ocx_cli

        try:
            # expected_from_states is checked inside the transition's own BEGIN IMMEDIATE: a
            # planner hold (and its original reason) is never overwritten by this recovery.
            machine.transition_task(
                task.project, task.task_id, "needs_you", source="mcp:gate:review-error", reason=reason,
                expected_attempt_id=int(getattr(task, "attempt_id", 1) or 1), contract_guard=guard,
                expected_from_states=ocx_cli.NON_HELD_RECOVERY_STATES,
            )
        except StaleAttemptError:  # includes StaleContractError: the amended/recreated task is not ours
            _log(f"{task.project}/{task.task_id}: attempt or contract changed; recovery skipped")
        except Exception as recover_exc:
            _log(f"could not move {task.project}/{task.task_id} out of reviewing: {recover_exc}")

    def _review_error(self, machine: TaskStateMachine, task: Any, exc: BaseException, *, guard: Any = None) -> None:
        self._leave_reviewing(machine, task, f"Critic could not complete: {type(exc).__name__}: {exc}", guard=guard)
        raise ToolFailure(f"Critic review failed: {type(exc).__name__}: {exc}") from exc

    def _review_prepare(self, machine: TaskStateMachine, task: Any, reviewer: str | None,
                        report: Any, cfg: Any, model: str | None = None,
                        review_auth_id: str | None = None, requested_max_rounds: Any = None) -> dict[str, Any]:
        """Validate everything a review needs, without changing task state.

        CP02: the approved base cap is min(tier default, configured tier cap) (a configured 0
        keeps meaning "no AI review"), fixed before `max_rounds`; a round or a cap above it
        needs a valid scoped grant. Decided here, on the owning connection, before any critic.
        """
        worktree = Path(task.worktree) if task.worktree else default_worktree_path(
            Path(task.repo_root), task.task_id)
        # Review exactly the commit range Stage 1 verified, never a newer HEAD.
        base_sha, head_sha = report.base_sha, report.head_sha
        drift = self._head_drift(task, head_sha)
        if drift is not None:
            raise ToolFailure(
                "Worktree HEAD moved after Stage 1 verification; re-run the gate so the "
                "verified commit and the reviewed commit match.",
                {"head_drift": drift},
            )
        excludes = list(DEFAULT_REVIEW_EXCLUDES)
        all_changed = get_changed_files(worktree, base_sha, head_sha)
        excluded = match_excluded_paths(all_changed, excludes)
        diff_meta: dict[str, Any] = {}
        diff_text = get_review_diff(
            worktree, base_sha, head_sha, context_lines=3, exclude_globs=excludes,
            max_diff_chars=DEFAULT_MAX_DIFF_CHARS, metadata_out=diff_meta,
        )
        if excluded:
            manifest = format_excluded_manifest(worktree, excluded)
            diff_text = manifest + "\n" + diff_text if diff_text.strip() else manifest
        # Validate everything that can be rejected up front, before persisting "reviewing".
        if not diff_text.strip():
            raise CriticError("Empty diff: nothing to review")
        prior = list_critic_reviews(machine.connection, task.project, task.task_id)
        # Same rule as CLI review: a failed critic attempt (verdict "error") never spends a round,
        # so retrying the last authorized round after a startup failure or timeout stays in scope;
        # the persisted round count is a floor, so an amendment plus an error never resets it.
        round_num = next_governed_round(prior, completed_rounds=task.review_rounds)
        review_spec = resolve_project_review_spec(cfg, task.project)
        configured_cap = review_spec.max_rounds_by_tier.get(task.tier)
        # A configured 0 stays 0 ("no AI review"); the same value is passed to the critic.
        approved_base_cap = approved_base_round_cap(default_max_rounds_for_tier(task.tier), configured_cap)
        if requested_max_rounds is not None and (
            isinstance(requested_max_rounds, bool) or not isinstance(requested_max_rounds, int) or requested_max_rounds < 1
        ):
            raise ValueError("max_rounds must be a positive integer")
        auth_key = str(review_auth_id).strip() if review_auth_id is not None and str(review_auth_id).strip() else None
        try:
            round_decision = decide_scoped_round_limit(
                conn=machine.connection, project=task.project, task_id=task.task_id,
                attempt_id=int(task.attempt_id or 1), requested_round=round_num,
                approved_base_cap=approved_base_cap, requested_max_rounds=requested_max_rounds, auth_id=auth_key,
            )
        except GovernanceError as error:
            raise RoundCapError(
                f"Review round {round_num} exceeds the automated cap ({approved_base_cap} for tier {task.tier}); "
                f"a human decision is required [{error.code}]: {error.detail or error.code}"
            ) from error
        max_rounds = round_decision.round_limit
        # Same shared strict policy as CLI review and the loop; MCP offers no opt-out.
        strictness = resolve_review_policy(review_spec)[0]
        # The canonical primary reviewer, resolved once exactly as the critic would; the launch
        # claim is bound to it and the critic executes it verbatim.
        critic_target, critic_target_error = resolve_primary_critic_target(
            task, reviewer=reviewer, model=model, custom_harnesses=cfg.harnesses,
            enforce_opposite_vendor=strictness[1], available_fn=self.critic_available_fn,
            runner=self.critic_runner,
        )
        prompt_sidecar = worktree.parent / f"{task.task_id}.prompt.md"
        frame_text = prompt_sidecar.read_text(encoding="utf-8", errors="replace") if prompt_sidecar.is_file() else ""
        return {
            "task": task, "reviewer": reviewer, "model": model, "base_sha": base_sha, "head_sha": head_sha,
            # Captured before the critic starts; a contract change while it runs voids the review.
            "attempt_id": task.attempt_id, "contract_fingerprint": contract_fingerprint_for_task(task, cfg),
            "all_changed": all_changed, "excluded": excluded, "diff_text": diff_text,
            "diff_rename_mode": diff_meta.get("diff_rename_mode", "no_renames"),
            "diff_renames": list(diff_meta.get("diff_renames", ())),
            "round_num": round_num, "max_rounds": max_rounds, "frame_text": frame_text, "cfg": cfg,
            "chosen_reviewer": critic_target[0] if critic_target is not None else None,
            "critic_target": critic_target, "critic_target_error": critic_target_error,
            "configured_tier_cap": configured_cap, "approved_base_cap": approved_base_cap,
            "requested_max_rounds": requested_max_rounds,
            # Kept even when blank so the critic stays in scoped mode and fails closed.
            "review_auth_id": round_decision.auth_id if round_decision.auth_id is not None else auth_key,
            "requested_auth_id": auth_key,
            "review_authorization": round_decision.authorization,
            "plan": build_gate_execution_plan(cfg, task),
            "strictness": strictness,
        }

    def _review_call(self, ctx: dict[str, Any], verification_summary: str, *,
                     authority_connection: Any = None) -> Any:
        """Run the critic.

        Without `authority_connection` it touches no database connection, so it is safe on a
        worker thread, and it uses the grant the owner re-validated live immediately before
        submitting it. With it (the serial path, on the owning thread) the critic reads the
        live grant row itself right before launching and no snapshot is passed.
        """
        excluded_set = set(ctx["excluded"])
        return run_critic_review(
            ctx["task"],
            base_sha=ctx["base_sha"],
            head_sha=ctx["head_sha"],
            diff_text=ctx["diff_text"],
            diff_rename_mode=ctx.get("diff_rename_mode", "no_renames"),
            diff_renames=ctx.get("diff_renames", ()),
            round_num=ctx["round_num"],
            # The caller's own cap request; the critic decides from the same approved base cap.
            max_rounds=ctx.get("requested_max_rounds"),
            reviewer=ctx["reviewer"],
            model=ctx["model"],
            verification_summary=verification_summary,
            frame_text=ctx["frame_text"],
            custom_harnesses=ctx["cfg"].harnesses,
            changed_files=[p for p in ctx["all_changed"] if p not in excluded_set],
            require_coverage=ctx["strictness"][0],
            enforce_opposite_vendor=ctx["strictness"][1],
            mcp_allowlist=ctx["plan"].mcp_allowlist,
            runner=self.critic_runner,
            available_fn=self.critic_available_fn,
            attempt_id=ctx.get("attempt_id"),
            contract_fingerprint=ctx.get("contract_fingerprint"),
            # Serial: read live on the owning connection. Parallel (no DB on the worker): checked in
            # memory against the grant the owner re-validated immediately before submitting.
            require_scoped_authority=True,
            review_auth_id=ctx.get("review_auth_id"),
            authority_connection=authority_connection,
            review_authorization=None if authority_connection is not None else ctx.get("review_authorization"),
            configured_tier_cap=ctx.get("configured_tier_cap"),
            approved_base_cap=ctx.get("approved_base_cap"),
            critic_target=ctx.get("critic_target"),
            critic_target_error=ctx.get("critic_target_error"),
            # A model-not-found fallback is claimed and launched by the owning thread only.
            defer_fallback=True,
        )

    def _refuse_before_launch(self, machine: TaskStateMachine, task: Any, ctx: dict[str, Any], ocx_cli: Any,
                              primary_claim: Any, error: BaseException, *, attempt_id: int, guard: Any) -> NoReturn:
        """A live authorization refusal after "reviewing" and before any critic process started.

        The unused primary claim is settled `refused` (never confirmed), the task is moved out of
        `reviewing` only while it is still this attempt, contract and `reviewing` (as CLI does),
        and ToolFailure is raised; the caller's review lock is released as the error unwinds.
        """
        ocx_cli._settle_launch_claim(
            machine, primary_claim, "refused", f"{type(error).__name__}: {error}", actor="mcp:gate", confirm=False,
        )
        ocx_cli._recover_from_reviewing(
            machine, task, attempt_id=attempt_id, contract_guard=guard,
            reason=f"Review refused before any critic started: {error}"[:500],
        )
        code = getattr(error, "code", None)
        raise ToolFailure(
            f"Review refused before any critic started: {error}",
            {"stage2": {"error": str(error), **({"code": code} if code else {})}, "passed": False},
        ) from error

    def _revalidate_review_authority(self, machine: TaskStateMachine, task: Any, ctx: dict[str, Any],
                                     ocx_cli: Any, primary_claim: Any, *, attempt_id: int, guard: Any) -> None:
        """Re-read the scoped grant live on the owning connection; store only that fresh result."""
        check = ctx.get("authority_check")
        try:
            if check is None:
                raise GovernanceError("missing_round_authorization", "no live authority check is bound to this review")
            decision = check(datetime.now(timezone.utc))
        except GovernanceError as error:
            refused = RoundCapError(
                f"Review round {ctx.get('round_num')} refused after reviewing started: scoped authorization "
                f"refused [{error.code}]: {error.detail or error.code}"
            )
            refused.code = error.code  # type: ignore[attr-defined]
            self._refuse_before_launch(
                machine, task, ctx, ocx_cli, primary_claim, refused, attempt_id=attempt_id, guard=guard,
            )
        except Exception as error:  # cannot prove the grant: fail closed
            self._refuse_before_launch(
                machine, task, ctx, ocx_cli, primary_claim, error, attempt_id=attempt_id, guard=guard,
            )
        ctx["review_authorization"] = decision.authorization

    def _claim_primary_review(self, machine: TaskStateMachine, task: Any, ctx: dict[str, Any], ocx_cli: Any) -> Any:
        """Durably issue and claim the primary reviewer launch; refusal leaves the task untouched.

        Bound to the canonical reviewer resolved in prepare. The live grant row is re-read inside
        the claim (and again inside any fallback claim). No resolvable reviewer: no claim, and
        the critic refuses without any process.
        """
        ctx["authority_check"] = scoped_round_authority_check(
            machine.connection, project=task.project, task_id=task.task_id,
            attempt_id=int(task.attempt_id or 1), requested_round=ctx["round_num"],
            approved_base_cap=ctx["approved_base_cap"], requested_max_rounds=ctx.get("requested_max_rounds"),
            auth_id=ctx.get("requested_auth_id"),
        )
        if ctx.get("critic_target") is None:
            return None
        try:
            return ocx_cli._claim_reviewer_launch(
                machine, task, ctx["cfg"], contract_fp=ctx.get("contract_fingerprint") or "",
                executor=ctx["critic_target"][0], claimed_by="mcp:gate", authority_check=ctx["authority_check"],
            )
        except GovernanceError as error:
            raise ToolFailure(
                f"Reviewer launch claim refused [{error.code}]: {error.detail or error.code}; no critic was launched",
                {"launch_claim": {"code": error.code, "detail": error.detail}},
            ) from error

    def _review_commit(self, machine: TaskStateMachine, ctx: dict[str, Any], critic: Any, ocx_cli: Any,
                       override: tuple[str, str] | None = None) -> dict[str, Any]:
        """Persist the critic review, move the task, and write the review receipt."""
        task = ctx["task"]
        excluded = ctx["excluded"]
        max_rounds = ctx["max_rounds"]
        head_sha = ctx["head_sha"]
        try:
            if is_dataclass(critic):
                # Persist exactly the range and identity this gate sent to the critic.
                critic = replace(
                    critic, base_sha=ctx["base_sha"], head_sha=head_sha, review_mode="full",
                    prior_head_sha=None, attempt_id=ctx.get("attempt_id"),
                    contract_fingerprint=ctx.get("contract_fingerprint"),
                )
            # MCP reviews always run with coverage and the opposite-vendor rule on.
            strictness = ctx.get("strictness", (True, True))
            review_id = save_critic_review(machine.connection, critic, pending=True, strictness=strictness)
            machine.connection.commit()
        except Exception as exc:
            self._review_error(machine, task, exc, guard=ctx.get("guard"))
        evidence = ("critic_reviews", "review_id", review_id)

        # The governed limit (possibly extended by a grant) is used as-is, never re-clamped.
        target_state, target_reason = next_state_from_critic(
            critic, max_rounds=max_rounds, tier=task.tier, scoped_round_limit=max_rounds,
        )
        drift_after = self._head_drift(task, head_sha)
        if drift_after is not None and target_state == "ready_to_merge":
            target_state = "needs_you"
            target_reason = (
                f"HEAD moved during review (verified {head_sha[:12]}, now "
                f"{(drift_after['current_head'] or 'unknown')[:12]}); re-run the gate"
            )
        if target_state == "ready_to_merge" and ctx.get("contract_fingerprint") is not None:
            fresh = machine.get_task(task.project, task.task_id)
            if fresh is None or fresh.attempt_id != ctx.get("attempt_id") or (
                contract_fingerprint_for_task(fresh, ctx["cfg"]) != ctx["contract_fingerprint"]
            ):
                target_state = "needs_you"
                target_reason = "Task contract or attempt changed during review; re-run the gate"
        if override is not None:
            target_state, target_reason = override  # a failed Stage 1 always wins over the critic
        if target_state == "ready_to_merge":
            decision = ocx_cli._prospective_admission(
                machine, task, ctx["cfg"], head_sha, ctx.get("contract_fingerprint") or "", evidence,
            )
            if not decision.admitted:
                target_state = "needs_you"
                target_reason = f"Critic approved but admission refused [{decision.code}]: {decision.reason}"[:300]
        review_identity = self._review_identity(task, critic, ctx)
        try:
            updated = ocx_cli._publish_gate_evidence(
                machine, task, evidence=evidence, receipt_target=ocx_cli._default_receipt_path(task),
                section="review",
                section_payload={
                    "review_id": review_id,
                    "round_num": critic.round_num,
                    "reviewer": critic.reviewer,
                    "model": critic.model,
                    "base_sha": critic.base_sha,
                    "head_sha": critic.head_sha,
                    "verdict": critic.verdict,
                    "summary": critic.summary,
                    "blocker_count": len(critic.blockers),
                    "note_count": len(critic.notes),
                    "excluded_file_count": len(excluded),
                    "excluded_paths": excluded[:50],
                    "truncated": False,
                    "diff_rename_mode": ctx.get("diff_rename_mode", "no_renames"),
                    "diff_renames": list(ctx.get("diff_renames", ())),
                    "override_reason": critic.override_reason,
                    "created_at": critic.created_at,
                    "attempt_id": getattr(critic, "attempt_id", None),
                    "contract_fingerprint": getattr(critic, "contract_fingerprint", None),
                    **({"review_auth_id": critic.review_auth_id} if getattr(critic, "review_auth_id", None) else {}),
                    **review_identity,
                },
                to_state=target_state, source=f"mcp:gate:review:{critic.reviewer}", reason=target_reason,
                command="mcp:gate",
                contract_fp=ctx.get("contract_fingerprint") or "", config_path=self.config_path,
                # An error verdict spent no round: the task's round count stays unchanged.
                review_rounds=(
                    task.review_rounds if critic.verdict == "error" else max(task.review_rounds, critic.round_num)
                ),
                last_review_lane=critic.reviewer,
            )
        except StaleContractError as stale:
            # Evidence retired, receipt untouched; report the raw verdict and the refusal.
            return self._stale_review_result(
                machine, task, critic, stale, review_id=review_id, head_sha=head_sha,
                attempt_id=ctx.get("attempt_id"), contract_fp=ctx.get("contract_fingerprint"),
                review_identity=review_identity,
            )
        except ocx_cli.EvidencePersistenceError as exc:
            failure = {"verdict": critic.verdict, "review_id": review_id}
            if self._mark_held(failure, exc, ocx_cli, candidate_sha=head_sha, attempt_id=ctx.get("attempt_id"),
                               contract_fp=ctx.get("contract_fingerprint")):
                failure["state"] = machine.find_task(task.task_id, project=task.project).state
            raise ToolFailure(str(exc), failure) from exc
        if _auto_mw_enabled():
            _apply_auto_mw_on_review(machine, task, critic, target_state=updated.state)
        result: dict[str, Any] = {
            "review_id": review_id,
            "round_num": critic.round_num,
            "reviewer": critic.reviewer,
            "model": critic.model,
            "verdict": critic.verdict,
            "summary": critic.summary,
            "blockers": [b.to_dict() for b in critic.blockers],
            "notes": [n.to_dict() for n in critic.notes],
            "state": updated.state,
            "review_identity": review_identity,
            **({"review_auth_id": critic.review_auth_id} if getattr(critic, "review_auth_id", None) else {}),
        }
        if drift_after is not None:
            result["head_drift"] = drift_after
        self._notify_verdict(updated, critic, db_path=self.db_path)
        return result

    @staticmethod
    def _notify_verdict(task: Any, critic: Any, db_path: Path | None = None) -> None:
        """Wake the owning planner with the verdict; fail-open.

        `db_path` is the ledger the server opened; the worker-binding check reads it, not the default.
        """
        try:
            pane, session = resolve_review_planner(task)
            notify_planner_review_verdict(
                project=task.project, task_id=task.task_id, round_num=critic.round_num,
                verdict=critic.verdict, blockers=len(critic.blockers), notes=len(critic.notes),
                to_state=task.state, planner_pane=pane, planner_session=session,
                current_pane=(os.environ.get("HERDR_PANE_ID") or "").strip(), db_path=db_path,
            )
        except Exception as exc:
            _log(f"planner verdict notify failed: {exc}")

    def _run_review(self, machine: TaskStateMachine, task: Any, reviewer: str | None,
                    report: Any, cfg: Any, ocx_cli: Any, model: str | None = None,
                    review_auth_id: str | None = None, requested_max_rounds: Any = None) -> dict[str, Any]:
        ctx = self._review_prepare(
            machine, task, reviewer, report, cfg, model=model,
            review_auth_id=review_auth_id, requested_max_rounds=requested_max_rounds,
        )
        guard = self._contract_guard(ctx.get("contract_fingerprint"))
        captured_attempt = int(task.attempt_id or 1)
        primary_claim = self._claim_primary_review(machine, task, ctx, ocx_cli)
        # Live row, under BEGIN IMMEDIATE: attempt, contract and launchability (a planner hold
        # committed after the claim is kept); a refusal settles the claim refused and re-raises.
        task = ocx_cli._enter_primary_reviewing(
            machine, task, source="mcp:gate:review", attempt_id=captured_attempt, contract_guard=guard,
            claim=primary_claim, actor="mcp:gate",
        )
        ctx["task"] = task
        ctx["guard"] = guard
        try:
            # CP04: the primary reviewer claim is spent immediately before the critic starts.
            ocx_cli._fence_primary_reviewer_claim(machine, primary_claim, actor="mcp:gate")
            # Serial: the critic runs on this (owning) thread, so it reads the live grant itself
            # right before launching; never the preparation snapshot.
            critic = self._review_call(
                ctx, "Stage 1 verification passed=True", authority_connection=machine.connection,
            )
        except RoundCapError as refused:  # incl. ScopedAuthorityError: refused before any critic process
            self._refuse_before_launch(
                machine, task, ctx, ocx_cli, primary_claim, refused, attempt_id=captured_attempt, guard=guard,
            )
        except CriticFallbackRequested as deferred:
            ocx_cli._settle_launch_claim(machine, primary_claim, "model_rejected", str(deferred), actor="mcp:gate")
            try:
                critic, secondary = ocx_cli._owner_critic_fallback(
                    machine, task, cfg, deferred.request, contract_fp=ctx.get("contract_fingerprint") or "",
                    claimed_by="mcp:gate:fallback", authority_check=ctx.get("authority_check"),
                )
            except Exception as exc:
                self._review_error(machine, task, exc, guard=guard)
            ocx_cli._settle_critic_claim(machine, secondary, critic, actor="mcp:gate:fallback")
        except Exception as exc:
            ocx_cli._settle_launch_claim(
                machine, primary_claim, "error", f"{type(exc).__name__}: {exc}", actor="mcp:gate", confirm=False,
            )
            self._review_error(machine, task, exc, guard=guard)
        else:
            ocx_cli._settle_critic_claim(machine, primary_claim, critic, actor="mcp:gate")
        return self._review_commit(machine, ctx, critic, ocx_cli)

    # ---- tool: status

    def _pool_status(
        self, reserved: set[str], pane_task_states: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        missing = {"herdr": False}
        base = self.pool_runner

        def runner(*args: Any, **kwargs: Any) -> Any:
            try:
                return base(*args, **kwargs)
            except FileNotFoundError:
                missing["herdr"] = True
                raise

        try:
            slots = inspect_executor_pool(
                tab_substr=resolve_pool_tab(None), reserved_panes=reserved, runner=runner)
        except Exception as exc:  # Herdr erroring must not fail status
            return {"available": False, "total": 0, "free": 0, "slots": [],
                    "error": f"{type(exc).__name__}: {exc}"}
        if missing["herdr"]:
            return {"available": False, "total": 0, "free": 0, "slots": [],
                    "error": "herdr binary not found on PATH"}
        annotated = annotate_reclaimable(slots, pane_task_states, reserved)
        return {
            "available": True,
            "total": len(slots),
            "free": sum(1 for s in slots if s.get("free")),
            "slots": [
                {"pane_id": s.get("pane_id"), "tab": s.get("tab_label"), "free": bool(s.get("free")),
                 "reclaimable": bool(s["reclaimable"])}
                for s in annotated
            ],
        }

    def _tool_status(self, a: dict[str, Any]) -> dict[str, Any]:
        project = a.get("project")
        include_goals = a.get("include_goals", True)
        payload: dict[str, Any] = {"tasks": [], "counts": {}}
        if include_goals:
            payload["goals"] = []
        include_stale = a.get("include_stale", True)
        stale_hours = a.get("stale_hours", 48)
        stale_cutoff = datetime.now(timezone.utc).timestamp() - stale_hours * 3600
        stale_ready = 0
        stale_hidden = 0
        reserved: set[str] = set()
        pane_states: dict[str, list[str]] | None = None
        if self.db_path.exists():
            pane_states = {}
            with self._machine() as machine:
                # Reservations come from every project; the project filter is display-only.
                for t in machine.list_tasks(include_archived=False):
                    if t.herdr_pane_id:
                        pane_states.setdefault(t.herdr_pane_id, []).append(t.state)
                    if t.herdr_pane_id and t.state in ("running", "verifying", "reviewing"):
                        reserved.add(t.herdr_pane_id)
                    if project is not None and t.project != project:
                        continue
                    is_stale = t.state == "ready_to_merge" and _older_than(t.updated_at, stale_cutoff)
                    if is_stale:
                        stale_ready += 1
                        if not include_stale:
                            stale_hidden += 1
                            payload["counts"][t.state] = payload["counts"].get(t.state, 0) + 1
                            continue
                    payload["tasks"].append({
                        "project": t.project, "task_id": t.task_id, "state": t.state,
                        "executor": t.executor, "model": t.model, "tier": t.tier,
                        "branch": t.branch, "reason": t.reason, "pane_id": t.herdr_pane_id,
                        "updated_at": t.updated_at,
                    })
                    payload["counts"][t.state] = payload["counts"].get(t.state, 0) + 1
                if include_goals:
                    payload["goals"] = [
                        g.to_dict() for g in machine.list_goals()
                        if project is None or g.project in (None, project)
                    ]
        payload["stale_ready_count"] = stale_ready
        if not include_stale:
            payload["stale_ready_hidden"] = stale_hidden
        if a.get("include_pool", True):
            payload["pool"] = self._pool_status(reserved, pane_states)
        try:
            status_excludes = load_config(self.config_path).override.exclude_paths
        except (ValueError, OSError):
            status_excludes = ()
        status_inspection = inspect_active_override(for_path=Path.cwd(), exclude_paths=status_excludes)
        if status_inspection.override is not None:
            payload["active_override"] = status_inspection.override.to_dict()
        status_problem = status_inspection.problem_text()
        if status_inspection.load_state in PROBLEM_LOAD_STATES and status_problem:
            payload["override_status"] = status_inspection.status
            payload["override_problem"] = status_problem
            payload["warnings"] = [status_problem]
        active_cooldowns = load_active_cooldowns()  # fail-open: a bad file reads as no cooldowns
        if active_cooldowns:
            payload["failover_cooldowns"] = {
                family: entry.to_dict() for family, entry in sorted(active_cooldowns.items())
            }
        status_profile = get_active_workspace_profile()
        if status_profile is not None:
            payload["profile"] = status_profile.name
        return payload


def _older_than(stamp: str | None, cutoff_epoch: float) -> bool:
    """True when an ISO timestamp is strictly older than the cutoff; unparseable stamps are never old."""
    if not stamp:
        return False
    try:
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp() < cutoff_epoch


def isolate_stdio() -> tuple[BinaryIO, BinaryIO]:
    """Take private copies of the protocol streams and re-point fds 0 and 1 away from them.

    After this call, child processes inherit /dev/null as stdin and stderr as stdout, so
    they cannot read client requests or write into the protocol stream.
    """
    proto_in = os.fdopen(os.dup(0), "rb")
    proto_out = os.fdopen(os.dup(1), "wb")
    devnull = os.open(os.devnull, os.O_RDWR)
    try:
        os.dup2(devnull, 0)
        try:
            os.dup2(2, 1)
        except OSError:  # stderr closed: fall back to /dev/null
            os.dup2(devnull, 1)
    finally:
        os.close(devnull)
    return proto_in, proto_out


def main(argv: list[str] | None = None) -> int:
    proto_in, proto_out = isolate_stdio()
    server = PitloopMcpServer()
    try:
        server.serve(proto_in, proto_out)
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
