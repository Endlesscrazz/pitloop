"""Translate Claude Code hook events into immediate OCX task transitions."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import shlex
import subprocess
from typing import Any

from ocx.schema import LifecycleState, default_db_path, default_state_path


_TRANSIENT_PROMPT_REASONS = frozenset({
    "waiting for permission", "waiting for answer", "waiting for your answer",
    "executor idle", "executor blocked", "blocked in herdr",
    "executor session ended", "session closed", "",
})


@dataclass(frozen=True)
class HookAction:
    project: str
    task_id: str
    to_state: LifecycleState
    source: str
    reason: str
    herdr_pane_id: str | None
    herdr_state: str | None
    origin_pane_id: str | None = None


def classify_claude_hook(
    payload: dict[str, Any], env: Mapping[str, str]
) -> HookAction | None:
    """Classify only top-level events from managed executor sessions."""
    if env.get("OCX_ROLE", "").lower() != "executor":
        return None
    project = env.get("OCX_PROJECT", "").strip()
    task_id = env.get("OCX_TASK_ID", "").strip()
    if not project or not task_id:
        return None
    if payload.get("agent_id"):
        return None

    event_name = payload.get("hook_event_name")
    herdr_pane_id = env.get("HERDR_PANE_ID") or None
    origin_pane_id = herdr_pane_id
    to_state: LifecycleState
    if event_name == "Notification":
        notification_type = payload.get("notification_type")
        message = payload.get("message")
        message = message.lower() if isinstance(message, str) else ""
        if notification_type == "permission_prompt":
            reason = "waiting for permission"
        elif notification_type == "elicitation_dialog":
            reason = "waiting for answer"
        elif "approval" in message or "permission" in message:
            reason = "waiting for permission"
        elif "question" in message:
            reason = "waiting for answer"
        elif "blocked" in message:
            reason = "executor blocked"
        else:
            return None
        to_state = "needs_you"
        herdr_state = "blocked"
    elif event_name == "Stop":
        if payload.get("stop_hook_active") is True:
            return None
        to_state = "ready_to_merge"
        herdr_state = "done"
        reason = "executor turn finished"
    elif event_name == "SessionEnd":
        end_reason = payload.get("reason")
        end_reason = end_reason.lower() if isinstance(end_reason, str) else ""
        herdr_state = "idle"
        if "crash" in end_reason:
            to_state = "failed"
            reason = "executor session crashed"
        elif "error" in end_reason:
            to_state = "failed"
            reason = "executor session error"
        else:
            to_state = "ready_to_merge"
            reason = "executor session ended"
            herdr_state = "closed"
            herdr_pane_id = None
    else:
        # SubagentStop is intentionally excluded, even without an agent_id.
        return None

    return HookAction(
        project=project,
        task_id=task_id,
        to_state=to_state,
        source="claude_hook",
        reason=reason,
        herdr_pane_id=herdr_pane_id,
        herdr_state=herdr_state,
        origin_pane_id=origin_pane_id,
    )


_NOTIFY_STATES = frozenset({"ready_to_merge", "needs_you", "failed"})


def notify_planner_pane(
    action: HookAction,
    env: Mapping[str, str],
    *,
    runner: Callable[..., Any] | None = None,
    fallback_owner: tuple[str, str] | None = None,
) -> bool:
    """Ping the owning planner pane through herdr; never raises, never self-pings.

    The env address wins; when it is absent, the address persisted on the task
    (`fallback_owner` = pane, session) is used.
    """
    try:
        if action.to_state not in _NOTIFY_STATES:
            return False
        planner_pane = (env.get("OCX_PLANNER_PANE") or "").strip()
        session = (env.get("OCX_PLANNER_SESSION") or "").strip()
        if not planner_pane and fallback_owner:
            planner_pane = (fallback_owner[0] or "").strip()
            session = (fallback_owner[1] or "").strip()
        if not planner_pane or planner_pane == (env.get("HERDR_PANE_ID") or "").strip():
            return False
        if runner is None and (env.get("OCX_DISABLE_PLANNER_NOTIFY") or "").strip() == "1":
            return False
        command = ["herdr"]
        if session:
            command.extend(["--session", session])
        reason = (action.reason or "").strip()
        message = f"[pitloop] {action.project}/{action.task_id} -> {action.to_state}"
        if reason:
            message += f" ({reason})"
        command.extend(["agent", "prompt", planner_pane, message])
        result = (runner or subprocess.run)(
            command, capture_output=True, text=True, timeout=5,
        )
        return getattr(result, "returncode", 1) == 0
    except Exception:
        return False


_IDLE_AGENT_STATUSES = frozenset({"idle", "done"})


def _find_agent_status(node: Any) -> str | None:
    if isinstance(node, Mapping):
        value = node.get("agent_status")
        if isinstance(value, str):
            return value
        for child in node.values():
            found = _find_agent_status(child)
            if found is not None:
                return found
    elif isinstance(node, list):
        for child in node:
            found = _find_agent_status(child)
            if found is not None:
                return found
    return None


def _herdr_pane_is_idle(
    pane_id: str, session: str = "", *, runner: Callable[..., Any] | None = None,
) -> bool:
    """True when `herdr pane get` reports the pane's agent as idle or done; False on any error."""
    try:
        command = ["herdr"]
        if (session or "").strip():
            command.extend(["--session", session.strip()])
        command.extend(["pane", "get", pane_id])
        result = (runner or subprocess.run)(command, capture_output=True, text=True, timeout=5)
        if getattr(result, "returncode", 1) != 0:
            return False
        stdout = getattr(result, "stdout", "")
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if not isinstance(stdout, str) or not stdout.strip():
            return False
        status = _find_agent_status(json.loads(stdout))
        return (status or "").strip().lower() in _IDLE_AGENT_STATUSES
    except Exception:
        return False


def planner_owner_from_env(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Return (pane, session) of the planner from env; an explicit OCX_PLANNER_* address wins."""
    source = os.environ if env is None else env
    pane = (source.get("OCX_PLANNER_PANE") or "").strip()
    if pane:
        return pane, (source.get("OCX_PLANNER_SESSION") or "").strip()
    return (source.get("HERDR_PANE_ID") or "").strip(), (source.get("HERDR_SESSION") or "").strip()


def resolve_review_planner(task: Any, env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Pick the planner to wake: the task's persisted address, then OCX_PLANNER_*, then HERDR_*."""
    pane = (getattr(task, "planner_pane_id", None) or "").strip()
    if pane:
        return pane, (getattr(task, "planner_session", None) or "").strip()
    return planner_owner_from_env(env)


def notify_planner_review_verdict(
    *,
    project: str,
    task_id: str,
    round_num: int,
    verdict: str,
    blockers: int,
    notes: int,
    to_state: str,
    planner_pane: str,
    planner_session: str = "",
    current_pane: str = "",
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    is_pane_idle_fn: Callable[[str, str], bool] | None = None,
) -> bool:
    """Send the review verdict to the owning planner pane; never raises.

    A different pane is always prompted. When the review ran in the planner's own pane
    (for example a background shell that outlived the planner's turn), the prompt is sent
    only if that pane is idle, so a working planner is never interrupted by itself.
    """
    try:
        pane = (planner_pane or "").strip()
        if not pane:
            return False
        environment = os.environ if env is None else env
        if runner is None and (environment.get("OCX_DISABLE_PLANNER_NOTIFY") or "").strip() == "1":
            return False
        session = (planner_session or "").strip()
        if pane == (current_pane or "").strip():
            idle_fn = is_pane_idle_fn or (
                lambda pane_id, session_name: _herdr_pane_is_idle(pane_id, session_name)
            )
            try:
                idle = bool(idle_fn(pane, session))
            except Exception:
                idle = False
            if not idle:
                return False
        command = ["herdr"]
        if session:
            command.extend(["--session", session])
        message = (
            f"[pitloop] {project}/{task_id} R{round_num} {str(verdict).upper()} "
            f"(blockers={blockers} notes={notes}) -> {to_state}"
        )
        command.extend(["agent", "prompt", pane, message])
        result = (runner or subprocess.run)(command, capture_output=True, text=True, timeout=5)
        return getattr(result, "returncode", 1) == 0
    except Exception:
        return False


def _last_event_id(machine: Any, project: str, task_id: str) -> int | None:
    """Return the newest task_events id, or None when the store cannot say."""
    try:
        row = machine.connection.execute(
            "SELECT COALESCE(MAX(event_id), 0) FROM task_events WHERE project = ? AND task_id = ?",
            (project, task_id),
        ).fetchone()
        value = row[0]
        return value if type(value) is int else None
    except Exception:
        return None


def _transition_applied(
    before: Any, after: Any, to_state: str,
    *, events_before: int | None = None, events_after: int | None = None,
) -> bool:
    """True when transition_task really applied the change.

    transition_task returns the old row when it rejects (wrong pane, closed fence,
    no-op) and keeps a held task held, so the result must match the target state and
    the store must have recorded a new event.
    """
    after_state = getattr(after, "state", None)
    if isinstance(after_state, str) and after_state != to_state:
        return False  # held, or otherwise redirected to a different state
    if events_before is not None and events_after is not None:
        return events_after > events_before
    after_stamp = getattr(after, "updated_at", None)
    before_stamp = getattr(before, "updated_at", None)
    if isinstance(after_stamp, str) and isinstance(before_stamp, str):
        return after_stamp != before_stamp
    return True  # custom handlers that return nothing meaningful


def _git_out(worktree: str, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", worktree, *args],
            capture_output=True, text=True, timeout=3.0, check=False,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _worktree_has_no_changes(task: Any) -> bool:
    """True only when the worktree HEAD equals the base SHA and the tree is clean.

    Fails open (returns False) on any missing data, non-git path, error or timeout.
    """
    try:
        if task is None:
            return False
        worktree = getattr(task, "worktree", None)
        if not worktree:
            return False
        root = Path(worktree)
        if not root.is_dir() or not (root / ".git").exists():
            return False
        head = _git_out(str(root), "rev-parse", "HEAD")
        status = _git_out(str(root), "status", "--porcelain")
        if head is None or status is None:
            return False
        head_sha = head.strip()
        base_sha = (getattr(task, "base_sha", None) or "").strip()
        if not base_sha:
            base_ref = (getattr(task, "base_ref", None) or "").strip()
            if base_ref:
                base_sha = (_git_out(str(root), "rev-parse", base_ref) or "").strip()
        return bool(head_sha) and bool(base_sha) and head_sha == base_sha and status.strip() == ""
    except Exception:
        return False


def process_hook_stdin(
    raw_json: str,
    *,
    env: Mapping[str, str],
    db_path: Path | None = None,
    state_path: Path | None = None,
    apply_action: Callable[[HookAction], Any] | None = None,
    transition_fn: Callable[..., Any] | None = None,
    notify_runner: Callable[..., Any] | None = None,
) -> HookAction | None:
    """Apply a hook without letting malformed input or store errors block Claude.

    apply_action receives the classified action. transition_fn instead accepts
    transition_task arguments. Both avoid importing the optional state machine.
    The returned action describes the event, even if its transition was rejected.
    """
    try:
        payload = json.loads(raw_json)
        if not isinstance(payload, dict):
            return None
        action = classify_claude_hook(payload, env)
        if action is None:
            return None
    except Exception:
        return None

    machine = None
    notify_action: HookAction | None = None
    persisted_owner: tuple[str, str] | None = None
    try:
        if apply_action is not None:
            apply_action(action)
            notify_action = action
        else:
            if transition_fn is None:
                from ocx.state_machine import TaskStateMachine

                resolved_db = db_path
                if resolved_db is None:
                    resolved_db = (
                        Path(env["OCX_DB_PATH"]).expanduser()
                        if env.get("OCX_DB_PATH") else default_db_path()
                    )
                resolved_state = state_path
                if resolved_state is None:
                    resolved_state = (
                        Path(env["OCX_STATE_PATH"]).expanduser()
                        if env.get("OCX_STATE_PATH") else default_state_path()
                    )
                machine = TaskStateMachine(db_path=resolved_db, state_path=resolved_state)
                before = machine.get_task(action.project, action.task_id)
                if before is not None:
                    persisted_owner = (
                        (getattr(before, "planner_pane_id", None) or "").strip(),
                        (getattr(before, "planner_session", None) or "").strip(),
                    )
                events_before = _last_event_id(machine, action.project, action.task_id)
                effective_to_state = action.to_state
                effective_reason: str | None = action.reason
                already_at_state = False
                if action.reason == "executor session ended" and action.to_state == "ready_to_merge":
                    current = machine.get_task(action.project, action.task_id)
                    if current is not None:
                        if current.state == "failed":
                            effective_to_state = "failed"
                            effective_reason = current.reason
                        elif current.state == "needs_you" and (
                            (current.review_rounds or 0) >= 3
                            or (current.reason or "").strip().lower() not in _TRANSIENT_PROMPT_REASONS
                        ):
                            effective_to_state = "needs_you"
                            effective_reason = current.reason
                        elif current.state == "ready_to_merge" and (
                            (current.review_rounds or 0) > 0
                            or (current.reason or "").strip().lower() not in (
                                _TRANSIENT_PROMPT_REASONS
                                | {"executor turn finished", "ready to merge", "ready_to_merge"}
                            )
                        ):
                            effective_to_state = "ready_to_merge"
                            effective_reason = current.reason
                        already_at_state = current.state == effective_to_state
                if (
                    effective_to_state == "ready_to_merge"
                    and before is not None
                    and before.state not in (
                        "ready_to_merge", "verifying", "reviewing", "merged", "archived",
                    )
                    and _worktree_has_no_changes(before)
                ):
                    effective_to_state = "needs_you"
                    effective_reason = "executor turn finished with 0 commits and 0 changed files"
                if (
                    action.reason == "executor turn finished"
                    and effective_to_state == "ready_to_merge"
                    and before is not None
                    and before.state == "failed"
                ):
                    # A fix-up turn after a failed verification: failed -> ready_to_merge is not a
                    # legal single hop, so re-enter running first. Held and archived tasks never get here.
                    machine.transition_task(
                        action.project,
                        action.task_id,
                        "running",
                        source=action.source,
                        reason="executor fix-up turn after failed verification",
                        herdr_pane_id=action.herdr_pane_id,
                        origin_pane_id=action.origin_pane_id,
                        preserve_held=True,
                    )
                updated = machine.transition_task(
                    action.project,
                    action.task_id,
                    effective_to_state,
                    source=action.source,
                    reason=effective_reason,
                    herdr_pane_id=action.herdr_pane_id,
                    herdr_state=action.herdr_state,
                    origin_pane_id=action.origin_pane_id,
                    preserve_held=True,
                )
                if not already_at_state and _transition_applied(
                    before, updated, effective_to_state,
                    events_before=events_before,
                    events_after=_last_event_id(machine, action.project, action.task_id),
                ):
                    notify_action = replace(
                        action, to_state=effective_to_state, reason=effective_reason or action.reason,
                    )
            else:
                result = transition_fn(
                    action.project,
                    action.task_id,
                    action.to_state,
                    source=action.source,
                    reason=action.reason,
                    herdr_pane_id=action.herdr_pane_id,
                    herdr_state=action.herdr_state,
                )
                if _transition_applied(None, result, action.to_state):
                    notify_action = action
    except Exception as error:
        # Hooks must never block Claude, but log transition failures for pilot observability.
        if db_path is None and apply_action is None:
            from ocx.schema import record_diagnostic

            record_diagnostic(
                "hook_error",
                f"{type(error).__name__}: {error}",
                command="hook-event",
                project=action.project,
                task_id=action.task_id,
                extra={"to_state": action.to_state, "reason": action.reason},
            )
    finally:
        if machine is not None:
            try:
                machine.close()
            except Exception:
                pass
    if notify_action is not None:
        notify_planner_pane(notify_action, env, runner=notify_runner, fallback_owner=persisted_owner)
    return action


def render_claude_hook_config(
    python_bin: str = "python3",
    *,
    include_rollover: bool = False,
    include_shunt: bool = False,
) -> dict[str, Any]:
    """Return a settings.json snippet for command-only, zero-token hooks."""
    py = shlex.quote(python_bin)
    command = f"{py} -m ocx.cli hook-event"
    hooks: dict[str, Any] = {
        event_name: [
            {"hooks": [{"type": "command", "command": command, "timeout": 5}]}
        ]
        for event_name in ("Notification", "Stop", "SessionEnd")
    }
    if include_rollover:
        hooks["SubagentStart"] = [
            {"hooks": [{"type": "command", "command": f"{py} -m pitloop.cli rollover subagent-start", "timeout": 5}]}
        ]
        hooks["SubagentStop"] = [
            {"hooks": [{"type": "command", "command": f"{py} -m pitloop.cli rollover subagent-stop", "timeout": 5}]}
        ]
        hooks["Stop"].append(
            {"hooks": [{"type": "command", "command": f"{py} -m pitloop.cli rollover stop-check", "timeout": 5}]}
        )
    if include_shunt:
        hooks["PreToolUse"] = [
            {
                "matcher": "Read",
                "hooks": [{"type": "command", "command": f"{py} -m pitloop.cli shunt-guard", "timeout": 5}],
            }
        ]
    return {"hooks": hooks}


def process_codex_notify(
    raw_payload: str,
    *,
    env: Mapping[str, str],
    db_path: Path | None = None,
    state_path: Path | None = None,
    apply_action: Callable[[HookAction], Any] | None = None,
    notify_runner: Callable[..., Any] | None = None,
) -> HookAction | None:
    """Translate a Codex notify JSON payload (e.g. agent-turn-complete) into an OCX transition."""
    if env.get("OCX_ROLE", "").strip().lower() != "executor":
        return None
    project = env.get("OCX_PROJECT", "").strip()
    task_id = env.get("OCX_TASK_ID", "").strip()
    if not project or not task_id:
        return None
    try:
        payload = json.loads(raw_payload) if raw_payload.strip() else {}
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    event_type = str(payload.get("type") or "").strip()
    if event_type and event_type != "agent-turn-complete":
        return None
    synthetic_stop = json.dumps({"hook_event_name": "Stop"})
    return process_hook_stdin(
        synthetic_stop,
        env=env,
        db_path=db_path,
        state_path=state_path,
        apply_action=apply_action,
        notify_runner=notify_runner,
    )
