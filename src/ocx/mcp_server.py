"""Zero-dependency stdio MCP server exposing Pitloop's core workflows as native tools.

Tools: pitloop_delegate, pitloop_dispatch, pitloop_gate, pitloop_status.

Transport: JSON-RPC 2.0 over stdio. Both newline-delimited JSON and
"Content-Length" (LSP-style) framing are accepted. Each reply uses the
framing of the request it answers. Only JSON-RPC frames are written to stdout;
diagnostics go to stderr.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import traceback
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO, Callable

from . import __version__ as PITLOOP_VERSION
from .budgets import enforce_task_budget
from .config import load_config, resolve_project_defaults
from .contracts import build_contract, save_contract, write_prompt_file
from .critic import (
    default_max_rounds_for_tier,
    list_critic_reviews,
    next_state_from_critic,
    run_critic_review,
    save_critic_review,
    should_run_critic,
)
from .delegate_runner import run_delegation
from .harnesses import resolve_model_for_harness
from .herdr import inspect_executor_pool, resolve_pool_tab
from .lessons import match_lessons
from .router import suggest_route
from .schema import default_db_path, default_state_path
from .skill_match import match_skills
from .state_machine import TaskStateMachine
from .verifier import (
    DEFAULT_REVIEW_EXCLUDES,
    format_excluded_manifest,
    get_changed_files,
    get_review_diff,
    match_excluded_paths,
    resolve_task_diff_range,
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

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class ToolFailure(Exception):
    """A tool failed but has structured detail worth returning to the caller."""

    def __init__(self, message: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.payload = payload or {}


class _MethodNotFound(Exception):
    pass


class _InvalidParams(Exception):
    pass


def _log(message: str) -> None:
    print(f"[pitloop-mcp] {message}", file=sys.stderr, flush=True)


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
                "task_id": {**_STR, "description": "Unique task id; becomes branch ocx/<task_id>."},
                "repo": {**_STR, "description": "Path to the git repository."},
                "goal": {**_STR, "description": "What the executor must achieve."},
                "allowed_paths": {**_STR_LIST, "description": "Paths the executor may change."},
                "acceptance_cmd": {**_STR, "description": "Command that must exit 0 when the work is done."},
                "tier": {"type": "integer", "minimum": 1, "maximum": 3, "description": "Risk tier (1 low, 3 high)."},
                "executor": {"type": "string", "enum": ["auto", "claude", "codex", "agy"], "default": "auto"},
                "model": {**_STR, "description": "Explicit model override."},
                "launch": {
                    "type": "boolean",
                    "default": False,
                    "description": "When false, cut and route only. When true, also launch into a free pool pane.",
                },
                "dry_run": {"type": "boolean", "default": False, "description": "Plan only; create nothing."},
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
                "allow_dirty": {"type": "boolean", "default": False, "description": "Allow uncommitted changes in the worktree."},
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
            },
            "additionalProperties": False,
        },
    },
]
_TOOL_SCHEMAS = {t["name"]: t["inputSchema"] for t in TOOL_DEFINITIONS}


def validate_arguments(schema: dict[str, Any], arguments: Any) -> dict[str, Any]:
    """Validate tool arguments against the small JSON Schema subset used above."""
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    props: dict[str, Any] = schema.get("properties", {})
    required = schema.get("required", [])
    problems: list[str] = []
    for name in required:
        if name not in arguments or arguments[name] is None:
            problems.append(f"missing required argument: {name}")
    for name, value in arguments.items():
        spec = props.get(name)
        if spec is None:
            if schema.get("additionalProperties") is False:
                problems.append(f"unknown argument: {name}")
            continue
        if value is None:
            continue
        kind = spec.get("type")
        if kind == "string" and not isinstance(value, str):
            problems.append(f"{name} must be a string")
        elif kind == "boolean" and not isinstance(value, bool):
            problems.append(f"{name} must be a boolean")
        elif kind == "integer" and (isinstance(value, bool) or not isinstance(value, int)):
            problems.append(f"{name} must be an integer")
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
    """Read one frame. Returns (body, framing); body None means end of input."""
    while True:
        line = stream.readline()
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            try:
                length = int(stripped.split(b":", 1)[1].strip())
                if length < 0:
                    raise ValueError
            except ValueError:
                length = -1
            while True:  # consume remaining headers up to the blank line
                header = stream.readline()
                if not header or not header.strip():
                    break
            if length < 0:
                return b"", "lsp"
            return stream.read(length), "lsp"
        return stripped, "ndjson"


def write_message(stream: BinaryIO, payload: Any, framing: str) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "lsp":
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _skill_name(skill: Any) -> str:
    return skill.name if hasattr(skill, "name") else str(skill.get("name", ""))


def _tool_result(payload: dict[str, Any], *, is_error: bool) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": is_error,
    }


# --------------------------------------------------------------------------- server

class PitloopMcpServer:
    def __init__(
        self,
        *,
        db_path: Path | None = None,
        state_path: Path | None = None,
        config_path: Path | None = None,
        runner: Callable[..., Any] | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_db_path()
        self.state_path = Path(state_path) if state_path is not None else default_state_path()
        self.config_path = Path(config_path) if config_path is not None else None
        self.runner = runner or subprocess.run
        self._handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "pitloop_delegate": self._tool_delegate,
            "pitloop_dispatch": self._tool_dispatch,
            "pitloop_gate": self._tool_gate,
            "pitloop_status": self._tool_status,
        }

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
        method = message.get("method")
        if not isinstance(method, str):
            if has_id and ("result" in message or "error" in message):
                return None  # a response to a server request; we send none
            return _error(request_id if has_id else None, INVALID_REQUEST, "Invalid Request: missing method")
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
            arguments = validate_arguments(_TOOL_SCHEMAS[name], params.get("arguments"))
            with contextlib.redirect_stdout(sys.stderr):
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
            body, framing = read_message(stdin)
            if body is None:
                return
            try:
                message = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                write_message(stdout, _error(None, PARSE_ERROR, "Parse error"), framing)
                continue
            reply = self.handle_message(message)
            if reply is not None:
                write_message(stdout, reply, framing)

    # ---- helpers

    def _machine(self) -> TaskStateMachine:
        return TaskStateMachine(self.db_path, self.state_path)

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
        result = run_delegation(
            a["task_class"],
            prompt,
            cwd=cwd,
            files=len(paths) or None,
            allowed_families=cfg.allowed_subagent_families,
            custom_harnesses=cfg.harnesses,
            dry_run=bool(a.get("dry_run", False)),
        )
        payload: dict[str, Any] = {
            "task_class": result.plan.task_class,
            "harness": result.plan.harness,
            "model": result.plan.model,
            "dry_run": result.dry_run,
            "summary": result.summary,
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
            except Exception as exc:  # recording must not lose the worker output
                payload["record_error"] = f"{type(exc).__name__}: {exc}"
        return payload

    # ---- tool: dispatch

    def _tool_dispatch(self, a: dict[str, Any]) -> dict[str, Any]:
        cfg = load_config(self.config_path)
        repo_root = resolve_repo_root(Path(a["repo"]).expanduser())
        project = repo_root.name
        task_id = a["task_id"]
        goal = a["goal"].strip()
        allowed_paths = tuple(a.get("allowed_paths") or ())
        defaults = resolve_project_defaults(cfg, project)
        tier = a.get("tier") if a.get("tier") is not None else int(defaults["tier"])
        acceptance = a.get("acceptance_cmd") or defaults.get("acceptance_cmd")
        requested = a.get("executor") or "auto"

        route_rec = None
        executor = requested
        if requested == "auto":
            with self._machine() as machine:
                route_rec = suggest_route(
                    machine.connection,
                    project=project,
                    tier=tier,
                    config=cfg,
                    packet_text=goal,
                    repo_root=repo_root,
                )
            executor = route_rec.recommended
        model = a.get("model")
        if model:
            model = resolve_model_for_harness(executor, model, custom=cfg.harnesses)
        elif route_rec is not None and route_rec.metrics.get("model"):
            model = str(route_rec.metrics["model"])

        warnings: list[str] = []
        matched_skills: list[Any] = []
        matched_lessons: list[dict[str, Any]] = []
        domain = route_rec.metrics.get("domain") if route_rec is not None else None
        try:
            matched_skills = match_skills(goal, cwd=repo_root, top_k=2)
        except Exception as exc:
            warnings.append(f"skill-match failed: {type(exc).__name__}: {exc}")

        route_payload = {
            "executor": executor,
            "model": model,
            "domain": domain,
            "complexity_score": route_rec.metrics.get("complexity_score") if route_rec else None,
            "profile": route_rec.metrics.get("profile") if route_rec else None,
            "effort": route_rec.metrics.get("effort") if route_rec else None,
            "reason": route_rec.reason if route_rec else f"explicit executor {executor}",
        }

        if a.get("dry_run", False):
            return {
                "dry_run": True,
                "task_id": task_id,
                "project": project,
                "branch": f"ocx/{task_id}",
                "worktree": str(default_worktree_path(repo_root, task_id)),
                "tier": tier,
                "route": route_payload,
                "skills": [_skill_name(s) for s in matched_skills],
                "warnings": warnings,
            }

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
        task_created = False
        try:
            contract = replace(contract, base_sha=base_sha, branch=branch, worktree=str(worktree_path))
            contract_path = worktree_path.parent / f"{task_id}.ocx.json"
            prompt_path = worktree_path.parent / f"{task_id}.prompt.md"
            save_contract(contract, contract_path)
            write_prompt_file(contract, prompt_path)
            with self._machine() as machine:
                task = machine.create_task(contract, publish=False, custom_harnesses=cfg.harnesses)
                task_created = True
                if route_rec is not None:
                    task = machine.update_task_routing(
                        task.project,
                        task.task_id,
                        domain=domain,
                        complexity_score=route_rec.metrics.get("complexity_score"),
                        profile=route_rec.metrics.get("profile"),
                        effort=route_rec.metrics.get("effort"),
                        routing_reason=route_rec.reason,
                    )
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
                self._append_context(prompt_path, task, route_rec, matched_skills, matched_lessons)
                machine.publish_state()
        except BaseException:
            if task_created:
                self._forget_task(project, task_id)
            try:
                remove_worktree(repo_root, worktree_path, branch=branch, base_ref="HEAD",
                                force=True, delete_branch=True)
            except Exception as exc:
                _log(f"cleanup after failed dispatch left worktree {worktree_path}: {exc}")
            raise

        payload: dict[str, Any] = {
            "dry_run": False,
            "task": task.to_dict(),
            "contract_path": str(contract_path),
            "prompt_path": str(prompt_path),
            "route": route_payload,
            "skills": [_skill_name(s) for s in matched_skills],
            "lessons": [str(entry.get("lesson_id") or "") for entry in matched_lessons],
            "launched": False,
            "warnings": warnings,
        }
        if a.get("launch", False):
            payload["launch"] = self._launch(project, task_id, executor, model)
            payload["launched"] = bool(payload["launch"].get("ok"))
            if not payload["launched"]:
                raise ToolFailure(
                    f"Task was cut but launch failed: {payload['launch'].get('error')}", payload
                )
        return payload

    def _append_context(self, prompt_path: Path, task: Any, route_rec: Any,
                        skills: list[Any], lessons: list[dict[str, Any]]) -> None:
        lines: list[str] = []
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
                lines.append(f"- Lesson [{lesson.get('kind') or 'lesson'}]: {summary}")
        text = prompt_path.read_text(encoding="utf-8")
        if CONTEXT_MARKER not in text:
            prompt_path.write_text(
                text.rstrip() + f"\n\n{CONTEXT_MARKER}\n" + "\n".join(lines) + "\n", encoding="utf-8"
            )

    def _forget_task(self, project: str, task_id: str) -> None:
        try:
            with self._machine() as machine:
                with machine.connection:
                    for table in ("task_events", "task_routing", "task_goals", "tasks"):
                        machine.connection.execute(
                            f"DELETE FROM {table} WHERE project = ? AND task_id = ?", (project, task_id)
                        )
        except Exception as exc:
            _log(f"could not roll back task {project}/{task_id}: {exc}")

    def _launch(self, project: str, task_id: str, executor: str, model: str | None) -> dict[str, Any]:
        """Launch through the existing 'run --pool' path (backends.py / herdr.py)."""
        argv = [
            sys.executable, "-m", "ocx.cli",
            "--db", str(self.db_path), "--state-out", str(self.state_path),
            "run", task_id, "--project", project, "--pool", "--executor", executor, "--json",
        ]
        if model:
            argv += ["--model", model]
        if self.config_path is not None:
            argv += ["--config-path", str(self.config_path)]
        env = dict(os.environ)
        package_parent = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = package_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        try:
            proc = self.runner(argv, capture_output=True, text=True, timeout=120, env=env)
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
            except ValueError:
                pass
        if proc.returncode != 0:
            out["error"] = ((proc.stderr or "").strip() or stdout or f"exit {proc.returncode}")[-500:]
        return out

    # ---- tool: gate

    def _tool_gate(self, a: dict[str, Any]) -> dict[str, Any]:
        from . import cli as ocx_cli  # lazy: only the gate needs receipts and transition helpers

        cfg = load_config(self.config_path)
        with self._machine() as machine:
            task = machine.find_task(a["task_id"], project=a.get("project"))
            enforce_task_budget(machine, task.project, task.task_id, spec=cfg.budgets)
            task = ocx_cli._ensure_transition_ready(machine, task, "verifying", source="mcp:gate")
            report = run_verification(task, allow_dirty=bool(a.get("allow_dirty", False)))
            verification_id = save_verification(machine.connection, report)
            machine.connection.commit()

            run_critic, _skip_reason = should_run_critic(task.tier, force=bool(a.get("run_review", False)))
            if report.passed:
                if not run_critic:
                    task = machine.transition_task(
                        task.project, task.task_id, "ready_to_merge",
                        source="mcp:gate:tier1", reason="Stage 1 checks passed (Tier 1 skips AI critic)",
                    )
                else:
                    task = machine.transition_task(
                        task.project, task.task_id, "verifying",
                        source="mcp:gate:pass",
                        reason=f"Stage 1 passed ({len(report.checks)} checks) · ready for review",
                    )
            else:
                failed = ", ".join(c.name for c in report.checks if not c.passed)
                task = machine.transition_task(
                    task.project, task.task_id, "failed",
                    source="mcp:gate:fail", reason=f"Stage 1 failed: {failed}",
                )

            receipt = ocx_cli._default_receipt_path(task)
            ocx_cli._write_receipt_atomic(
                receipt, project=task.project, task_id=task.task_id, tier=task.tier, section="verify",
                section_payload={
                    "verification_id": verification_id,
                    "base_sha": report.base_sha,
                    "head_sha": report.head_sha,
                    "patch_id": report.patch_id,
                    "passed": report.passed,
                    "secret_count": len(report.secret_findings),
                    "scope_violation_count": len(report.scope_violations),
                    "checks": [c.to_dict() for c in report.checks],
                    "created_at": report.created_at,
                },
            )
            payload: dict[str, Any] = {
                "task_id": task.task_id,
                "project": task.project,
                "stage1": {
                    "passed": report.passed,
                    "verification_id": verification_id,
                    "head_sha": report.head_sha,
                    "checks": [
                        {"name": c.name, "passed": c.passed, "summary": c.summary} for c in report.checks
                    ],
                },
                "receipt_path": str(receipt),
                "stage2": None,
            }
            if a.get("run_review", False):
                if not report.passed:
                    payload["stage2"] = {"skipped": True, "reason": "Stage 1 failed"}
                else:
                    payload["stage2"] = self._run_review(machine, task, a.get("reviewer"), ocx_cli)
                    task = machine.find_task(task.task_id, project=task.project)
            payload["state"] = task.state
            payload["passed"] = bool(report.passed) and (
                payload["stage2"] is None or payload["stage2"].get("verdict") == "approve"
            )
            return payload

    def _run_review(self, machine: TaskStateMachine, task: Any, reviewer: str | None,
                    ocx_cli: Any) -> dict[str, Any]:
        cfg = load_config(self.config_path)
        worktree = Path(task.worktree) if task.worktree else default_worktree_path(
            Path(task.repo_root), task.task_id)
        base_sha, head_sha = resolve_task_diff_range(
            worktree, base_ref=task.base_ref, base_sha=task.base_sha)
        excludes = list(DEFAULT_REVIEW_EXCLUDES)
        all_changed = get_changed_files(worktree, base_sha, head_sha)
        excluded = match_excluded_paths(all_changed, excludes)
        diff_text = get_review_diff(worktree, base_sha, head_sha, context_lines=3, exclude_globs=excludes)
        if excluded:
            manifest = format_excluded_manifest(worktree, excluded)
            diff_text = manifest + "\n" + diff_text if diff_text.strip() else manifest
        prompt_sidecar = worktree.parent / f"{task.task_id}.prompt.md"
        frame_text = prompt_sidecar.read_text(encoding="utf-8", errors="replace") if prompt_sidecar.is_file() else ""
        prior = list_critic_reviews(machine.connection, task.project, task.task_id)
        round_num = max(task.review_rounds, max((int(r.get("round_num", 0)) for r in prior), default=0)) + 1
        max_rounds = default_max_rounds_for_tier(task.tier)
        task = ocx_cli._ensure_transition_ready(machine, task, "reviewing", source="mcp:gate:review")
        excluded_set = set(excluded)
        report = run_critic_review(
            task,
            base_sha=base_sha,
            head_sha=head_sha,
            diff_text=diff_text,
            round_num=round_num,
            max_rounds=max_rounds,
            reviewer=reviewer,
            verification_summary="Stage 1 verification passed=True",
            frame_text=frame_text,
            custom_harnesses=cfg.harnesses,
            changed_files=[p for p in all_changed if p not in excluded_set],
        )
        review_id = save_critic_review(machine.connection, report)
        machine.connection.commit()
        target_state, target_reason = next_state_from_critic(report, max_rounds=max_rounds, tier=task.tier)
        updated = machine.transition_task(
            task.project, task.task_id, target_state,
            source=f"mcp:gate:review:{report.reviewer}", reason=target_reason,
            review_rounds=max(task.review_rounds, report.round_num),
            last_review_lane=report.reviewer,
        )
        ocx_cli._write_receipt_atomic(
            ocx_cli._default_receipt_path(updated),
            project=updated.project, task_id=updated.task_id, tier=updated.tier, section="review",
            section_payload={
                "review_id": review_id,
                "round_num": report.round_num,
                "reviewer": report.reviewer,
                "model": report.model,
                "base_sha": report.base_sha,
                "head_sha": report.head_sha,
                "verdict": report.verdict,
                "summary": report.summary,
                "blocker_count": len(report.blockers),
                "note_count": len(report.notes),
                "excluded_file_count": len(excluded),
                "excluded_paths": excluded[:50],
                "truncated": False,
                "override_reason": report.override_reason,
                "created_at": report.created_at,
            },
        )
        return {
            "review_id": review_id,
            "round_num": report.round_num,
            "reviewer": report.reviewer,
            "model": report.model,
            "verdict": report.verdict,
            "summary": report.summary,
            "blockers": [b.to_dict() for b in report.blockers],
            "notes": [n.to_dict() for n in report.notes],
            "state": updated.state,
        }

    # ---- tool: status

    def _tool_status(self, a: dict[str, Any]) -> dict[str, Any]:
        project = a.get("project")
        include_goals = a.get("include_goals", True)
        payload: dict[str, Any] = {"tasks": [], "counts": {}}
        if include_goals:
            payload["goals"] = []
        reserved: set[str] = set()
        if self.db_path.exists():
            with self._machine() as machine:
                for t in machine.list_tasks(project=project, include_archived=False):
                    payload["tasks"].append({
                        "project": t.project, "task_id": t.task_id, "state": t.state,
                        "executor": t.executor, "model": t.model, "tier": t.tier,
                        "branch": t.branch, "reason": t.reason, "pane_id": t.herdr_pane_id,
                        "updated_at": t.updated_at,
                    })
                    payload["counts"][t.state] = payload["counts"].get(t.state, 0) + 1
                    if t.herdr_pane_id and t.state in ("running", "verifying", "reviewing"):
                        reserved.add(t.herdr_pane_id)
                if include_goals:
                    payload["goals"] = [
                        g.to_dict() for g in machine.list_goals()
                        if project is None or g.project in (None, project)
                    ]
        if a.get("include_pool", True):
            try:
                slots = inspect_executor_pool(tab_substr=resolve_pool_tab(None), reserved_panes=reserved)
                payload["pool"] = {
                    "available": True,
                    "total": len(slots),
                    "free": sum(1 for s in slots if s.get("free")),
                    "slots": [
                        {"pane_id": s.get("pane_id"), "tab": s.get("tab_label"), "free": bool(s.get("free"))}
                        for s in slots
                    ],
                }
            except Exception as exc:  # Herdr missing or erroring must not fail status
                payload["pool"] = {
                    "available": False, "total": 0, "free": 0, "slots": [],
                    "error": f"{type(exc).__name__}: {exc}",
                }
        return payload


def main(argv: list[str] | None = None) -> int:
    server = PitloopMcpServer()
    try:
        server.serve(sys.stdin.buffer, sys.stdout.buffer)
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
