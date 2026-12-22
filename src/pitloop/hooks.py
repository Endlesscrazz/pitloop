"""Translate Claude Code hook events into immediate OCX task transitions."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

from pitloop.backends import make_tmux_address, tmux_command, tmux_socket_from_env
from pitloop.config import SettingConflictError, check_settings, resolve_setting, setting_disabled, worker_setting_env
from pitloop.schema import LifecycleState, default_db_path, default_state_path


_TRANSIENT_PROMPT_REASONS = frozenset({
    "waiting for permission", "waiting for answer", "waiting for your answer",
    "executor idle", "executor blocked", "blocked in herdr",
    "executor session ended", "session closed", "",
})

DEFAULT_EXECUTOR_STOP_GRACE_SEC = 15.0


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
    # The attempt that launched this executor (OCX_ATTEMPT_ID); None for legacy workers.
    attempt_id: int | None = None
    # The Herdr session the hook fired in (HERDR_SESSION); None when unknown (CP03). A task
    # bound in another known session ignores this hook: pane IDs repeat across sessions.
    origin_session: str | None = None


def _setting(env: Mapping[str, str] | None, suffix: str) -> str:
    """Resolved PITLOOP_<suffix> / OCX_<suffix> value ('' when unset).

    Raises SettingConflictError when the two names differ; every entry point calls
    check_settings first, so a conflict never gets this far.
    """
    return (resolve_setting(suffix, os.environ if env is None else env) or "").strip()


def _setting_path(env: Mapping[str, str] | None, suffix: str) -> Path | None:
    value = _setting(env, suffix)
    return Path(value).expanduser() if value else None


def _settings_conflict(env: Mapping[str, str] | None) -> bool:
    """True after printing the conflict to stderr (names only, never values)."""
    try:
        check_settings(os.environ if env is None else env)
    except SettingConflictError as error:
        print(f"pitloop: {error}", file=sys.stderr)
        return True
    return False


def _notify_blocked(env: Mapping[str, str] | None) -> bool:
    """True when nothing may be sent, queued or spawned: conflicting settings, or notify disabled.

    Either PITLOOP_DISABLE_PLANNER_NOTIFY or OCX_DISABLE_PLANNER_NOTIFY disables, with or without
    an injected runner.
    """
    source = os.environ if env is None else env
    return _settings_conflict(source) or setting_disabled("DISABLE_PLANNER_NOTIFY", source)


def _origin_session_kwargs(action: HookAction) -> dict[str, str]:
    """`origin_session` for transition_task, only when the hook's Herdr session is known."""
    return {"origin_session": action.origin_session} if action.origin_session else {}


def _attempt_from_env(env: Mapping[str, str]) -> int | None:
    raw = _setting(env, "ATTEMPT_ID")
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 1 else None


def is_stale_attempt_event(action: HookAction, task: Any) -> bool:
    """True when a Stop/SessionEnd comes from an attempt older than the task's active one.

    Late completions from a superseded attempt must never move the active attempt's
    state, review, or lease, nor schedule planner work.
    """
    if task is None or action.attempt_id is None:
        return False
    if action.reason not in _COMPLETION_REASONS and action.to_state not in ("ready_to_merge", "failed"):
        return False
    current = int(getattr(task, "attempt_id", 1) or 1)
    return action.attempt_id < current


def classify_claude_hook(
    payload: dict[str, Any], env: Mapping[str, str]
) -> HookAction | None:
    """Classify only top-level events from managed executor sessions."""
    if _setting(env, "ROLE").lower() != "executor":
        return None
    project = _setting(env, "PROJECT")
    task_id = _setting(env, "TASK_ID")
    if not project or not task_id:
        return None
    if payload.get("agent_id"):
        return None

    event_name = payload.get("hook_event_name")
    herdr_pane_id = env.get("HERDR_PANE_ID") or None
    origin_pane_id = herdr_pane_id
    # Only a Herdr pane has a Herdr session; a tmux worker's address already names its server.
    origin_session = ((env.get("HERDR_SESSION") or "").strip() or None) if herdr_pane_id else None
    if origin_pane_id is None:
        tmux_pane = (env.get("TMUX_PANE") or "").strip()
        if tmux_pane.startswith("%"):
            socket = tmux_socket_from_env(env)
            if not socket:
                return None  # a bare pane id is ambiguous across tmux servers: ignore the hook
            # The worker's tmux address; the task row stores the same form at launch.
            origin_pane_id = make_tmux_address(tmux_pane, socket)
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
        attempt_id=_attempt_from_env(env),
        origin_session=origin_session,
    )


_COMPLETION_REASONS = frozenset({
    "executor turn finished", "executor session ended",
    "executor session crashed", "executor session error",
})
_NOTIFY_STATES = frozenset({"ready_to_merge", "needs_you", "failed"})


def _is_tmux_pane(pane: str) -> bool:
    """tmux pane ids look like `%12`; Herdr ids look like `w1:p2`."""
    return (pane or "").strip().startswith("%")


def _tmux_socket_of(session: str) -> str:
    """A planner session slot holds a tmux socket path for tmux panes; anything else is ignored."""
    value = (session or "").strip()
    return value if value.startswith("/") else ""


def _is_own_pane(pane: str, session: str, env: Mapping[str, str]) -> bool:
    """True when (pane, session) names the pane this process runs in.

    tmux pane ids repeat across servers, so two known and different sockets mean another pane.
    """
    pane = (pane or "").strip()
    if not pane:
        return False
    if _is_tmux_pane(pane):
        own = (env.get("TMUX_PANE") or "").strip()
        if not own or pane != own:
            return False
        wanted, mine = _tmux_socket_of(session), tmux_socket_from_env(env)
        return not (wanted and mine and wanted != mine)
    return pane == (env.get("HERDR_PANE_ID") or "").strip()


def current_pane_from_env(env: Mapping[str, str] | None = None) -> str:
    """Return the pane this process runs in: HERDR_PANE_ID first, then TMUX_PANE."""
    source = os.environ if env is None else env
    return (source.get("HERDR_PANE_ID") or "").strip() or (source.get("TMUX_PANE") or "").strip()


def _is_executor_env(env: Mapping[str, str]) -> bool:
    return _setting(env, "ROLE").lower() == "executor"


# Only a pane that is running a known coding agent may receive typed text. Anything else
# (a shell, ssh, an editor, an unrelated program) would treat the text as input to run.
# There is deliberately no opt-in marker: the foreground command is checked on every delivery,
# so a pane that once hosted an agent and has since dropped to a shell is refused.
_PLANNER_COMMANDS = frozenset({"claude", "codex", "agy", "gemini"})


def _is_planner_recipient(command: str) -> bool:
    text = (command or "").strip()
    name = os.path.basename(text.split(None, 1)[0] if text else "")
    return name.lower() in _PLANNER_COMMANDS


def _tmux_pane_info(
    pane: str, socket: str = "", *, runner: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """Return (alive, foreground command) from `display-message`; (False, '') on any error."""
    try:
        result = (runner or subprocess.run)(
            tmux_command(socket, "display-message", "-p", "-t", pane,
                         "#{pane_id}\t#{pane_dead}\t#{pane_current_command}"),
            capture_output=True, text=True, timeout=5,
        )
        if getattr(result, "returncode", 1) != 0:
            return False, ""
        fields = str(getattr(result, "stdout", "") or "").rstrip("\r\n").split("\t")
        if len(fields) != 3 or fields[0] != pane or fields[1] != "0":
            return False, ""
        return True, fields[2].strip()
    except Exception:
        return False, ""


def _tmux_may_receive(pane: str, socket: str, runner: Callable[..., Any] | None) -> bool:
    """True only for a live pane on a known server whose program is a recognised planner agent."""
    if not socket:
        return False  # never fall back to whatever tmux server happens to be ambient
    alive, command = _tmux_pane_info(pane, socket, runner=runner)
    return alive and _is_planner_recipient(command)


def _tmux_send_prompt(
    pane: str, message: str, runner: Callable[..., Any] | None = None, socket: str = "",
) -> bool:
    """Type `message` literally into a tmux pane, then press Enter.

    Requires an explicit server socket and a foreground command that is a known coding agent.
    """
    if not _tmux_may_receive(pane, socket, runner):
        return False
    run = runner or subprocess.run
    typed = run(
        tmux_command(socket, "send-keys", "-t", pane, "-l", message),
        capture_output=True, text=True, timeout=5,
    )
    if getattr(typed, "returncode", 1) != 0:
        return False
    submitted = run(
        tmux_command(socket, "send-keys", "-t", pane, "Enter"),
        capture_output=True, text=True, timeout=5,
    )
    return getattr(submitted, "returncode", 1) == 0


def _tmux_pane_is_idle(
    pane: str, socket: str = "", *, runner: Callable[..., Any] | None = None,
) -> bool:
    """tmux reports no agent status, so a live pane running a recognised agent counts as ready."""
    return _tmux_may_receive(pane, socket, runner)


def _send_planner_prompt(
    pane: str, session: str, message: str, runner: Callable[..., Any] | None = None,
) -> bool:
    """Wake a planner pane: tmux `send-keys` for `%N` panes, `herdr agent prompt` otherwise."""
    if _is_tmux_pane(pane):
        return _tmux_send_prompt(
            pane.strip(), message, runner=runner, socket=_tmux_socket_of(session))
    return _send_herdr_prompt(pane, session, message, runner=runner)


def _pane_is_idle(
    pane: str, session: str = "", *, runner: Callable[..., Any] | None = None,
) -> bool:
    if _is_tmux_pane(pane):
        return _tmux_pane_is_idle(pane.strip(), _tmux_socket_of(session), runner=runner)
    return _herdr_pane_is_idle(pane, session, runner=runner)


# Live recipient verification. Typing into a pane is only safe when the pane is still the planner
# that was addressed. Two failure outcomes, never mixed up:
#   "refused": the live report PROVES a different recipient (reused pane, other session, a shell
#     or another agent, a worker). Nothing is sent, queued or recorded; the stale ping is dropped.
#   "unverified": the report is missing or incomplete. Nothing is sent now; the ping may be retried.
_WORKER_ROLES = frozenset({"executor", "worker"})
_EXPECTED_RECIPIENT_FIELDS = ("agent", "session", "terminal_id", "generation", "pane_id")


def _find_pane_report(node: Any) -> Mapping[str, Any] | None:
    """The first object of a `herdr pane get` answer that carries a `pane_id`."""
    if isinstance(node, Mapping):
        if isinstance(node.get("pane_id"), str):
            return node
        children: Any = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_pane_report(child)
        if found is not None:
            return found
    return None


def _active_worker_binding(
    pane: str, session: str, env: Mapping[str, str], *, runner_injected: bool,
    db_path: Path | None = None,
) -> bool:
    """True when an active task runtime binding owns this pane (it is a worker, not a planner).

    Read-only. The ledger is, in order: the explicit `db_path` (always read, even with an injected
    runner), the DB_PATH setting, then the default profile database. With an injected fake runner
    and neither of the first two, the real profile database is never opened.
    """
    try:
        path = db_path if db_path is not None else _setting_path(env, "DB_PATH")
        if path is None:
            if runner_injected:
                return False
            path = default_db_path()
        if not path.is_file():
            return False
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
        try:
            rows = connection.execute(
                "SELECT herdr_session FROM task_runtime_bindings WHERE status = 'active' AND pane_id = ?",
                (pane,),
            ).fetchall()
        finally:
            connection.close()
        return any(not session or not (row[0] or "") or row[0] == session for row in rows)
    except (OSError, sqlite3.Error, ValueError):
        return False


def _sanitize_expected(expected: Mapping[str, Any] | None) -> dict[str, str]:
    """Keep only the known recipient fields that carry a non-empty value, as strings."""
    if not isinstance(expected, Mapping):
        return {}
    return {
        name: str(expected[name]).strip() for name in _EXPECTED_RECIPIENT_FIELDS
        if expected.get(name) is not None and not isinstance(expected[name], (Mapping, list))
        and str(expected[name]).strip()
    }


@dataclass(frozen=True)
class _Probe:
    """One `herdr pane get` answer: the pane report, or why there is none."""

    report: Mapping[str, Any] | None
    reason: str = ""


def _probe_herdr_pane(pane: str, session: str, runner: Callable[..., Any] | None) -> _Probe:
    """Run `herdr [--session s] pane get <pane>` once; never raises."""
    command = ["herdr"]
    if session:
        command.extend(["--session", session])
    command.extend(["pane", "get", pane])
    try:
        result = (runner or subprocess.run)(command, capture_output=True, text=True, timeout=5)
        if getattr(result, "returncode", 1) != 0:
            return _Probe(None, "herdr_pane_get_failed")
        stdout = getattr(result, "stdout", "")
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if not isinstance(stdout, str) or not stdout.strip():
            return _Probe(None, "herdr_pane_get_empty")
        report = _find_pane_report(json.loads(stdout))
    except Exception:
        return _Probe(None, "herdr_pane_get_unreadable")
    return _Probe(report, "") if report is not None else _Probe(None, "herdr_pane_report_invalid")


def _judge_recipient(
    probe: _Probe, pane: str, session: str, env: Mapping[str, str], *, runner_injected: bool,
    expected: Mapping[str, Any] | None = None, db_path: Path | None = None,
) -> tuple[str, str]:
    """Return ("ok" | "refused" | "unverified", reason) for one probe and one expected recipient."""
    report = probe.report
    if report is None:
        return "unverified", probe.reason or "herdr_pane_report_invalid"

    def text(*keys: str) -> str:
        for key in keys:
            value = report.get(key)
            if value is not None and not isinstance(value, (Mapping, list)) and str(value).strip():
                return str(value).strip()
        return ""

    live_pane, live_session, agent = text("pane_id"), text("session", "herdr_session"), text("agent")
    # Proven mismatches first: they need no further evidence.
    if live_pane != pane:
        return "refused", "recipient_pane_mismatch"
    if live_session and session and live_session != session:
        return "refused", "recipient_session_mismatch"
    if text("role").lower() in _WORKER_ROLES:
        return "refused", "recipient_is_worker"
    if agent and not _is_planner_recipient(agent):
        return "refused", "recipient_not_planner_agent"
    missing = False
    wanted_all = _sanitize_expected(expected)
    for name in _EXPECTED_RECIPIENT_FIELDS:
        want = wanted_all.get(name)
        if want is None:
            continue
        have = live_session if name == "session" else text(name)
        if not have:
            missing = missing or name != "session"  # an omitted optional session is never a mismatch
            continue
        same = have.lower() == want.lower() if name == "agent" else have == want
        if not same:
            return "refused", f"recipient_{name}_mismatch"
    if _active_worker_binding(pane, session, env, runner_injected=runner_injected, db_path=db_path):
        return "refused", "recipient_active_worker_binding"
    if not agent:
        return "unverified", "recipient_agent_unknown"
    if missing:
        return "unverified", "recipient_identity_incomplete"
    return "ok", "verified"


def _report_recipient_problem(status: str, reason: str, pane: str, env: Mapping[str, str]) -> None:
    """Say why nothing was sent, on stderr. Only an unverified recipient leaves a diagnostic row."""
    print(f"pitloop: planner notify {status}: {reason} (pane {pane})", file=sys.stderr)
    if status != "unverified":
        return  # a proven mismatch writes nothing anywhere
    try:
        from pitloop.schema import record_diagnostic

        record_diagnostic(
            "planner_recipient_unverified", reason, command="planner-notify",
            extra={"pane_id": pane}, diagnostics_path=_setting_path(env, "DIAGNOSTICS_PATH"),
        )
    except Exception:
        pass


class _RecipientChecker:
    """Live recipient checks for one call or one flush.

    The live report is fetched ONCE per (pane, session). Each entry is judged against that report
    with its own `expected_recipient`, and the same report answers the idle question, so a busy
    pane is still verified (and a failed probe still recorded) before anything is deferred.
    """

    def __init__(
        self, env: Mapping[str, str], runner: Callable[..., Any] | None, db_path: Path | None = None,
    ) -> None:
        self.env, self.runner, self.db_path = env, runner, db_path
        self._probes: dict[tuple[str, str], _Probe] = {}
        self._reported: set[tuple[str, str, str, str]] = set()

    def probe(self, pane: str, session: str) -> _Probe:
        key = (pane, session)
        if key not in self._probes:
            self._probes[key] = _probe_herdr_pane(pane, session, self.runner)
        return self._probes[key]

    def check(
        self, pane: str, session: str, expected: Mapping[str, Any] | None = None,
    ) -> tuple[str, str]:
        status, reason = _judge_recipient(
            self.probe(pane, session), pane, session, self.env,
            runner_injected=self.runner is not None, expected=expected, db_path=self.db_path)
        if status != "ok" and (pane, session, status, reason) not in self._reported:
            self._reported.add((pane, session, status, reason))
            _report_recipient_problem(status, reason, pane, self.env)
        return status, reason

    def idle(self, pane: str, session: str) -> bool:
        """Idle or done, read from the report already fetched (no second `pane get`)."""
        report = self.probe(pane, session).report
        status = _find_agent_status(report) if report is not None else None
        return (status or "").strip().lower() in _IDLE_AGENT_STATUSES


def _send_verified(
    pane: str, session: str, message: str, *, env: Mapping[str, str],
    runner: Callable[..., Any] | None = None, expected_recipient: Mapping[str, Any] | None = None,
    checker: _RecipientChecker | None = None, db_path: Path | None = None,
) -> str:
    """Verify the live recipient, then type `message`. Returns sent | failed | refused | unverified.

    A Herdr pane is checked live on every public call. A tmux pane keeps its own foreground-command
    check (`_tmux_may_receive`).
    """
    if not _is_tmux_pane(pane):
        status, _ = (checker or _RecipientChecker(env, runner, db_path)).check(pane, session, expected_recipient)
        if status != "ok":
            return status
    return "sent" if _send_planner_prompt(pane, session, message, runner=runner) else "failed"


def _queue_for_retry(
    pane: str, session: str, message: str, *, env: Mapping[str, str],
    runner: Callable[..., Any] | None, queue_path: Path | None, project: str = "",
    task_id: str = "", expected_state: str = "", spawn_flusher: bool | None = None,
    expected_recipient: Mapping[str, Any] | None = None,
) -> bool:
    """Keep a ping for bounded retry. With an injected runner, only an explicit queue is written."""
    target = queue_path
    if target is None and (runner is None or _setting(env, "STATE_PATH")):
        target = default_pending_pings_path(env)
    if target is None:
        return False
    enqueued = enqueue_pending_planner_ping(
        pane, session, message, queue_path=target, project=project, task_id=task_id,
        expected_state=expected_state, env=env, expected_recipient=expected_recipient,
    )
    if enqueued and ((runner is None) if spawn_flusher is None else bool(spawn_flusher)):
        _spawn_pending_ping_flusher(pane, session, target, env)
    return enqueued


# Push is an optional wake-up on top of the pull inbox (16-C). It types text into a pane, so it
# runs only with positive proof that the pane is the exact recipient and its input box is empty.
_PUSH_RECIPIENT_FIELDS = ("recipient_endpoint", "recipient_session", "recipient_pane")
_PUSH_STATUSES = frozenset({"pending"})


def can_push_planner_delivery(
    delivery: Mapping[str, Any], *, recipient_endpoint: str, recipient_session: str, recipient_pane: str,
    recipient_generation: int, input_state: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Decide whether a delivery may be pushed into the live pane; else it stays pull-only.

    `recipient_*` describe the live pane now. `input_state` is fresh evidence of its input box:
    `{"draft": <current text>}`, optionally with `agent_status`. Missing or malformed evidence,
    any draft text (whitespace too), a busy agent, a different server or session or pane, or a
    different generation refuses the push. A refusal never sends anything; the item waits for
    `claim`. Returns `{"push": bool, "mode": "push" | "pull_only", "reason": str}`.
    """
    def refuse(reason: str) -> dict[str, Any]:
        return {"push": False, "mode": "pull_only", "reason": reason}

    try:
        if not isinstance(delivery, Mapping):
            return refuse("delivery_unknown")
        if delivery.get("binding_unresolved"):
            return refuse("binding_unresolved")
        if delivery.get("status") not in _PUSH_STATUSES:
            return refuse("delivery_not_pending")
        live = (recipient_endpoint, recipient_session, recipient_pane)
        if not all(isinstance(part, str) and part and part == part.strip() for part in live):
            return refuse("recipient_identity_unknown")
        if tuple(delivery.get(name) for name in _PUSH_RECIPIENT_FIELDS) != live:
            return refuse("recipient_mismatch")
        if type(recipient_generation) is not int or delivery.get("recipient_generation") != recipient_generation:
            return refuse("stale_generation")
        if not isinstance(input_state, Mapping) or "draft" not in input_state:
            return refuse("input_state_unknown")
        draft = input_state["draft"]
        if not isinstance(draft, str):
            return refuse("input_state_unknown")
        if draft:
            return refuse("draft_in_progress")
        status = input_state.get("agent_status")
        if status is not None and (not isinstance(status, str) or status.strip().lower() not in _IDLE_AGENT_STATUSES):
            return refuse("recipient_busy")
        return {"push": True, "mode": "push", "reason": "safe_to_push"}
    except Exception:
        return refuse("push_gate_error")


def _push_route(endpoint: str, pane: str) -> tuple[str, str] | None:
    """Return (transport, server socket) when `endpoint` names exactly one server, else None.

    Only an absolute socket path is an explicit address: `tmux:<path>` for a tmux pane (`%N`),
    `herdr:<path>` for a Herdr pane. Any other endpoint (a label such as `herdr:server-a`) cannot
    be addressed, and the push must not fall back to the ambient server.
    """
    transport, _, socket = (endpoint or "").partition(":")
    if not socket.startswith("/") or socket != socket.strip():
        return None
    if transport == "tmux" and _is_tmux_pane(pane):
        return transport, socket
    if transport == "herdr" and pane and not _is_tmux_pane(pane):
        return transport, socket
    return None


def _send_herdr_prompt_at(
    socket: str, pane: str, message: str, runner: Callable[..., Any] | None = None,
) -> bool:
    """Prompt a Herdr pane on the server at `socket`, never on the inherited one.

    Herdr selects its server from `HERDR_SOCKET_PATH`, and `--session` (or `HERDR_SESSION`)
    overrides that socket, so both are left out (verified live 2026-12-16 against herdr CLI).
    """
    env = {name: value for name, value in os.environ.items() if name != "HERDR_SESSION"}
    env["HERDR_SOCKET_PATH"] = socket
    result = (runner or subprocess.run)(
        ["herdr", "agent", "prompt", pane, message], capture_output=True, text=True, timeout=5, env=env)
    return getattr(result, "returncode", 1) == 0


def push_planner_delivery(
    delivery: Mapping[str, Any], message: str, *, recipient_endpoint: str, recipient_session: str,
    recipient_pane: str, recipient_generation: int, input_state: Mapping[str, Any] | None,
    runner: Callable[..., Any] | None = None, env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Push `message` only when `can_push_planner_delivery` allows it; never raises.

    Conflicting PITLOOP_/OCX_ settings and a disabled planner notification (either name, with or
    without an injected runner) end the call first: no gate, no process, no write.

    The send is addressed through the validated `recipient_endpoint` (the same pane ID can exist
    on two servers). When the endpoint is not an explicit server address (`_push_route`), nothing
    runs and the item stays pull-only with reason `endpoint_routing_unsupported`. Returns the gate
    decision plus `sent`.
    """
    source = os.environ if env is None else env
    try:
        if _settings_conflict(source):
            return {"push": False, "mode": "pull_only", "reason": "setting_conflict", "sent": False}
        if setting_disabled("DISABLE_PLANNER_NOTIFY", source):
            return {"push": False, "mode": "pull_only", "reason": "planner_notify_disabled", "sent": False}
    except Exception:
        return {"push": False, "mode": "pull_only", "reason": "push_gate_error", "sent": False}
    decision = can_push_planner_delivery(
        delivery, recipient_endpoint=recipient_endpoint, recipient_session=recipient_session,
        recipient_pane=recipient_pane, recipient_generation=recipient_generation, input_state=input_state)
    if not decision["push"]:
        return decision | {"sent": False}
    route = _push_route(recipient_endpoint, recipient_pane)
    if route is None:
        return {"push": False, "mode": "pull_only", "reason": "endpoint_routing_unsupported", "sent": False}
    transport, socket = route
    try:
        if transport == "tmux":
            sent = _tmux_send_prompt(recipient_pane, message, runner=runner, socket=socket)
        else:
            sent = _send_herdr_prompt_at(socket, recipient_pane, message, runner=runner)
    except Exception:
        sent = False
    return decision | {"sent": True} if sent else {"push": False, "mode": "pull_only",
                                                   "reason": "push_send_failed", "sent": False}


def notify_planner_message(
    message: str,
    env: Mapping[str, str],
    *,
    runner: Callable[..., Any] | None = None,
    fallback_owner: tuple[str, str] | None = None,
    expected_recipient: Mapping[str, Any] | None = None,
    queue_path: Path | None = None,
    project: str = "",
    task_id: str = "",
    expected_state: str = "",
    db_path: Path | None = None,
) -> bool:
    """Send `message` to the owning planner pane (Herdr or tmux); never raises, never self-pings.

    The env address wins; when it is absent, the address persisted on the task
    (`fallback_owner` = pane, session) is used.

    Nothing happens when PITLOOP_/OCX_ settings conflict or either DISABLE_PLANNER_NOTIFY name is
    on (also with an injected runner). A Herdr pane is verified live first (`expected_recipient`
    may add agent, session, terminal_id, generation, pane_id): a proven mismatch is refused with
    no write at all; an unverifiable recipient is recorded and the ping is kept for bounded retry.
    """
    try:
        if _notify_blocked(env):
            return False
        planner_pane = _setting(env, "PLANNER_PANE")
        session = _setting(env, "PLANNER_SESSION")
        if not planner_pane and fallback_owner:
            planner_pane = (fallback_owner[0] or "").strip()
            session = (fallback_owner[1] or "").strip()
        if (
            fallback_owner and _is_tmux_pane(planner_pane) and not _tmux_socket_of(session)
            and (fallback_owner[0] or "").strip() == planner_pane
        ):
            session = (fallback_owner[1] or "").strip()  # the persisted address names the server
        if not planner_pane or _is_own_pane(planner_pane, session, env):
            return False
        if _is_tmux_pane(planner_pane):
            status = _send_verified(
                planner_pane, session, message, env=env, runner=runner,
                expected_recipient=expected_recipient, db_path=db_path)
        else:
            # One live `pane get` answers both questions: who is it, and is it free to take input.
            checker = _RecipientChecker(env, runner, db_path)
            status, _ = checker.check(planner_pane, session, expected_recipient)
            if status == "ok":
                live = (_find_agent_status(checker.probe(planner_pane, session).report) or "").strip().lower()
                if live and live not in _IDLE_AGENT_STATUSES:
                    status = "busy"  # verified but working: keep the ping for the flusher, never type now
                else:
                    status = "sent" if _send_planner_prompt(
                        planner_pane, session, message, runner=runner) else "failed"
        if status in ("unverified", "busy"):
            _queue_for_retry(
                planner_pane, session, message, env=env, runner=runner, queue_path=queue_path,
                project=project, task_id=task_id, expected_state=expected_state,
                expected_recipient=expected_recipient)
        return status == "sent"
    except Exception:
        return False


def notify_planner_pane(
    action: HookAction,
    env: Mapping[str, str],
    *,
    runner: Callable[..., Any] | None = None,
    fallback_owner: tuple[str, str] | None = None,
    expected_recipient: Mapping[str, Any] | None = None,
    queue_path: Path | None = None,
    db_path: Path | None = None,
) -> bool:
    """Ping the owning planner pane for a lifecycle transition; never raises, never self-pings."""
    try:
        if _notify_blocked(env):
            return False
        if action.to_state not in _NOTIFY_STATES:
            return False
        reason = (action.reason or "").strip()
        message = f"[pitloop] {action.project}/{action.task_id} -> {action.to_state}"
        if reason:
            message += f" ({reason})"
        return notify_planner_message(
            message, env, runner=runner, fallback_owner=fallback_owner,
            expected_recipient=expected_recipient, queue_path=queue_path,
            project=action.project, task_id=action.task_id, expected_state=str(action.to_state),
            db_path=db_path)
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


def _herdr_pane_status(
    pane_id: str, session: str = "", *, runner: Callable[..., Any] | None = None,
) -> str:
    """Read the live agent status; return an empty status on any error."""
    try:
        command = ["herdr"]
        if (session or "").strip():
            command.extend(["--session", session.strip()])
        command.extend(["pane", "get", pane_id])
        result = (runner or subprocess.run)(command, capture_output=True, text=True, timeout=5)
        if getattr(result, "returncode", 1) != 0:
            return ""
        stdout = getattr(result, "stdout", "")
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if not isinstance(stdout, str) or not stdout.strip():
            return ""
        status = _find_agent_status(json.loads(stdout))
        return (status or "").strip().lower()
    except Exception:
        return ""


def _herdr_pane_is_idle(
    pane_id: str, session: str = "", *, runner: Callable[..., Any] | None = None,
) -> bool:
    return _herdr_pane_status(pane_id, session, runner=runner) in _IDLE_AGENT_STATUSES


def planner_owner_from_env(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Return (pane, session) of the planner from env.

    Order: explicit OCX_PLANNER_*, then HERDR_PANE_ID/HERDR_SESSION, then TMUX_PANE.
    """
    source = os.environ if env is None else env
    pane = _setting(source, "PLANNER_PANE")
    if pane:
        session = _setting(source, "PLANNER_SESSION")
        if not session and _is_tmux_pane(pane) and not _is_executor_env(source):
            # Only a planner may say its own server holds the explicit pane; an executor's
            # server is just where it happens to run, so the address stays incomplete.
            session = tmux_socket_from_env(source)
        return pane, session
    herdr_pane = (source.get("HERDR_PANE_ID") or "").strip()
    if herdr_pane:
        return herdr_pane, (source.get("HERDR_SESSION") or "").strip()
    # tmux pane ids repeat across servers: the session slot carries the server's socket path.
    tmux_pane = (source.get("TMUX_PANE") or "").strip()
    return tmux_pane, (tmux_socket_from_env(source) if tmux_pane else "")


def resolve_review_planner(task: Any, env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Pick the planner to wake: the task's persisted address, then OCX_PLANNER_*, then HERDR_*."""
    pane = (getattr(task, "planner_pane_id", None) or "").strip()
    if pane:
        return pane, (getattr(task, "planner_session", None) or "").strip()
    return planner_owner_from_env(env)


_PENDING_PING_TTL_SEC = 1800.0
_PENDING_PING_FILENAME = "pending-planner-pings.json"


def default_pending_pings_path(env: Mapping[str, str] | None = None) -> Path:
    """Return the per-profile pending planner ping queue file alongside state.json."""
    source = os.environ if env is None else env
    state_path = _setting_path(source, "STATE_PATH") or default_state_path()
    return state_path.parent / _PENDING_PING_FILENAME


@contextmanager
def _pending_queue_lock(queue_path: Path):
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = queue_path.with_suffix(".lock")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_pending_entries(queue_path: Path, now_epoch: float) -> list[dict[str, Any]]:
    if not queue_path.is_file():
        return []
    try:
        raw = json.loads(queue_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    fresh: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        pane = str(item.get("pane_id") or "").strip()
        msg = str(item.get("message") or "").strip()
        created = item.get("created_at")
        if not pane or not msg:
            continue
        if isinstance(created, (int, float)) and (now_epoch - float(created)) > _PENDING_PING_TTL_SEC:
            continue
        expected = _sanitize_expected(item.get("expected_recipient"))
        fresh.append({
            "pane_id": pane,
            "session": str(item.get("session") or "").strip(),
            "message": msg,
            "created_at": float(created) if isinstance(created, (int, float)) else now_epoch,
            **{key: str(item[key]).strip() for key in ("project", "task_id", "expected_state")
               if item.get(key)},
            **({"expected_recipient": expected} if expected else {}),
        })
    return fresh


def _write_pending_entries(queue_path: Path, entries: list[dict[str, Any]]) -> None:
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=queue_path.parent,
            prefix=f".{queue_path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(entries, handle, indent=2)
            handle.write("\n")
        os.replace(tmp_path, queue_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def enqueue_pending_planner_ping(
    pane_id: str,
    session: str,
    message: str,
    *,
    queue_path: Path,
    now_epoch: float | None = None,
    project: str = "",
    task_id: str = "",
    expected_state: str = "",
    env: Mapping[str, str] | None = None,
    expected_recipient: Mapping[str, Any] | None = None,
) -> bool:
    """Persist one planner ping to deliver when the pane next reports idle or done.

    `expected_recipient` (agent, session, terminal_id, generation, pane_id) is stored with the
    ping and checked again against the live pane at delivery time.

    When planner notification is disabled (either name) it writes no file and no lock, and
    returns False.
    """
    if setting_disabled("DISABLE_PLANNER_NOTIFY", os.environ if env is None else env):
        return False
    pane = (pane_id or "").strip()
    sess = (session or "").strip()
    msg = (message or "").strip()
    if not pane or not msg:
        return False
    now = time.time() if now_epoch is None else float(now_epoch)
    expected = _sanitize_expected(expected_recipient)
    try:
        with _pending_queue_lock(queue_path):
            entries = _read_pending_entries(queue_path, now)
            if not any(
                e["pane_id"] == pane and e["session"] == sess and e["message"] == msg
                and e.get("expected_recipient", {}) == expected for e in entries
            ):
                entries.append({
                    "pane_id": pane, "session": sess, "message": msg, "created_at": now,
                    **{key: value for key, value in (
                        ("project", project), ("task_id", task_id), ("expected_state", expected_state),
                    ) if value},
                    **({"expected_recipient": expected} if expected else {}),
                })
            _write_pending_entries(queue_path, entries)
        return True
    except Exception:
        return False


def purge_pending_planner_pings(
    project: str, task_id: str, *, queue_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Remove queued verdicts for one task without disturbing other planners."""
    target = queue_path or default_pending_pings_path(env)
    try:
        with _pending_queue_lock(target):
            entries = _read_pending_entries(target, time.time())
            remaining = [entry for entry in entries
                         if (entry.get("project"), entry.get("task_id")) != (project, task_id)]
            if len(remaining) != len(entries):
                _write_pending_entries(target, remaining)
            return len(entries) - len(remaining)
    except Exception:
        return 0


def _pending_ping_is_stale(entry: Mapping[str, Any], env: Mapping[str, str]) -> bool:
    if not entry.get("project") or not entry.get("task_id"):
        return False
    try:
        path = _setting_path(env, "DB_PATH") or default_db_path()
        if not path.is_file():
            return False
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
        try:
            row = connection.execute(
                "SELECT state FROM tasks WHERE project = ? AND task_id = ?",
                (entry["project"], entry["task_id"]),
            ).fetchone()
            return row is None or row[0] in ("merged", "archived")
        finally:
            connection.close()
    except (OSError, sqlite3.Error, ValueError):
        return False


def _send_herdr_prompt(pane: str, session: str, message: str, runner: Callable[..., Any] | None = None) -> bool:
    command = ["herdr"]
    if session:
        command.extend(["--session", session])
    command.extend(["agent", "prompt", pane, message])
    result = (runner or subprocess.run)(command, capture_output=True, text=True, timeout=5)
    return getattr(result, "returncode", 1) == 0


def flush_pending_planner_pings(
    pane_id: str | None = None,
    *,
    session: str = "",
    queue_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    is_pane_idle_fn: Callable[[str, str], bool] | None = None,
    assume_idle: bool = False,
    now_epoch: float | None = None,
) -> int:
    """Deliver queued pings for idle/done planner panes atomically (at-most-once); never raises.

    Conflicting settings or a disabled planner notification (either name, also with a runner) end
    the call before any read, write, send or process. The live `pane get` report is fetched once
    per (pane, session) and each entry is judged against it with its own stored
    `expected_recipient`, BEFORE the idle check (the same report answers both):

    * proven mismatch: the ping is dropped (not re-queued, nothing recorded), even for a busy pane;
    * unverifiable: a diagnostic is recorded and the ping stays queued for bounded retry;
    * verified: an idle or done pane (or `assume_idle`) gets the ping, a busy one keeps it queued.
    """
    try:
        environment = os.environ if env is None else env
        if _notify_blocked(environment):
            return 0
        target_queue = queue_path or default_pending_pings_path(environment)
        if not target_queue.is_file():
            return 0
        now = time.time() if now_epoch is None else float(now_epoch)
        target_pane = (pane_id or "").strip()
        target_session = (session or "").strip()
        checker = _RecipientChecker(environment, runner)
        executor_env = _is_executor_env(environment)
        idle_cache: dict[tuple[str, str], bool] = {}
        to_deliver: list[dict[str, Any]] = []
        with _pending_queue_lock(target_queue):
            entries = _read_pending_entries(target_queue, now)
            if not entries:
                return 0
            remaining: list[dict[str, Any]] = []
            for entry in entries:
                if _pending_ping_is_stale(entry, environment):
                    continue
                e_pane = entry["pane_id"]
                e_sess = entry["session"] or target_session
                if executor_env and _is_tmux_pane(e_pane) and _is_own_pane(e_pane, e_sess, environment):
                    continue  # an executor never types into its own pane
                if target_pane and e_pane != target_pane:
                    remaining.append(entry)
                    continue
                if target_session and e_sess != target_session:
                    remaining.append(entry)
                    continue
                if not _is_tmux_pane(e_pane):
                    status, _ = checker.check(e_pane, e_sess, entry.get("expected_recipient"))
                    if status == "refused":
                        continue  # a stale ping for another recipient: dropped, never re-queued
                    if status != "ok":
                        remaining.append(entry)  # unverified: kept for the next bounded retry
                        continue
                if assume_idle:
                    is_idle = True
                else:
                    key = (e_pane, e_sess)
                    if key not in idle_cache:
                        try:
                            if is_pane_idle_fn is not None:
                                idle_cache[key] = bool(is_pane_idle_fn(e_pane, e_sess))
                            elif _is_tmux_pane(e_pane):
                                idle_cache[key] = _pane_is_idle(e_pane, e_sess, runner=runner)
                            else:
                                idle_cache[key] = checker.idle(e_pane, e_sess)  # same report, no 2nd call
                        except Exception:
                            idle_cache[key] = False
                    is_idle = idle_cache[key]
                if is_idle:
                    to_deliver.append({**entry, "session": e_sess})
                else:
                    remaining.append(entry)
            if to_deliver or len(remaining) != len(entries):
                _write_pending_entries(target_queue, remaining)
        delivered = 0
        failed: list[dict[str, Any]] = []
        for entry in to_deliver:
            if _pending_ping_is_stale(entry, environment):
                continue
            try:
                # Already verified above (a tmux pane keeps its own foreground-command check).
                if _send_planner_prompt(entry["pane_id"], entry["session"], entry["message"], runner=runner):
                    delivered += 1
                else:
                    failed.append(entry)
            except Exception:
                failed.append(entry)
        if failed:
            for entry in failed:
                enqueue_pending_planner_ping(
                    entry["pane_id"], entry["session"], entry["message"],
                    queue_path=target_queue, now_epoch=entry.get("created_at", now),
                    project=entry.get("project", ""), task_id=entry.get("task_id", ""),
                    expected_state=entry.get("expected_state", ""), env=environment,
                    expected_recipient=entry.get("expected_recipient"),
                )
        return delivered
    except Exception:
        return 0


def run_pending_ping_flusher(
    pane_id: str, *, session: str = "", queue_path: Path | None = None,
    max_attempts: int = 15, interval_sec: float = 1.0,
    runner: Callable[..., Any] | None = None,
    is_pane_idle_fn: Callable[[str, str], bool] | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Flush one planner's queued pings, returning nonzero if delivery remains pending."""
    try:
        if not pane_id.strip() or max_attempts < 1 or interval_sec < 0:
            raise ValueError("pane, positive max_attempts, and nonnegative interval_sec are required")
        environment = os.environ if env is None else env
        if _settings_conflict(environment):
            return 1
        if setting_disabled("DISABLE_PLANNER_NOTIFY", environment):
            return 0  # disabled: nothing to flush and nothing to wait for
        target_queue = Path(queue_path) if queue_path is not None else default_pending_pings_path(environment)
        for attempt in range(max_attempts):
            flush_pending_planner_pings(
                pane_id, session=session, queue_path=target_queue, env=environment,
                runner=runner, is_pane_idle_fn=is_pane_idle_fn,
            )
            # Unlike hook callers, this process must report queue read errors.
            if target_queue.exists():
                raw = json.loads(target_queue.read_text(encoding="utf-8"))
                if not isinstance(raw, list):
                    raise ValueError("pending ping queue must contain a JSON list")
            pending = _read_pending_entries(target_queue, time.time())
            if not any(
                e["pane_id"] == pane_id and (not session or not e["session"] or e["session"] == session)
                for e in pending
            ):
                return 0
            if attempt + 1 < max_attempts:
                time.sleep(interval_sec)
        print(f"Pending planner pings remain for {session}:{pane_id} after {max_attempts} attempts", file=sys.stderr)
    except Exception as exc:
        print(f"Pending planner ping flusher failed: {exc}", file=sys.stderr)
    return 1


def _spawn_pending_ping_flusher(
    pane_id: str, session: str, queue_path: Path, env: Mapping[str, str],
) -> subprocess.Popen | None:
    """Spawn a bounded one-shot helper that flushes once Herdr reports idle/done."""
    try:
        if setting_disabled("DISABLE_PLANNER_NOTIFY", env):
            return None
        # Context-local workspace profiles do not survive a new interpreter. The child gets one
        # resolved value under both names, so the two names can never disagree there.
        database = _setting_path(env, "DB_PATH") or default_db_path()
        child_env = {name: value for name, value in env.items() if name != "OCX_DB_PATH"}
        child_env["PITLOOP_DB_PATH"] = str(database.resolve())
        child_env = worker_setting_env(child_env)
        src_dir = str(Path(__file__).resolve().parent.parent)
        existing_pp = child_env.get("PYTHONPATH", "")
        if src_dir not in existing_pp.split(os.pathsep):
            child_env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir
        stderr_path = queue_path.with_suffix(".flusher.stderr.log")
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        with stderr_path.open("w", encoding="utf-8") as stderr_log:
            return subprocess.Popen(
                [sys.executable, "-m", "pitloop.hooks", "--flush-pings", "--pane", pane_id,
                 "--session", session, "--queue-path", str(queue_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr_log,
                start_new_session=True, env=child_env,
            )
    except Exception as exc:
        print(f"Could not spawn pending planner ping flusher: {exc}", file=sys.stderr)
        return None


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
    queue_path: Path | None = None,
    spawn_flusher: bool | None = None,
    expected_recipient: Mapping[str, Any] | None = None,
    db_path: Path | None = None,
) -> bool:
    """Send the review verdict to the owning planner pane; never raises.

    A different pane is always prompted immediately. When the review ran in the planner's
    own pane and Herdr reports the pane is still working (for example while a background
    shell is open), the ping is queued rather than dropped and delivered as soon as the
    pane next reports idle or done (via the Stop hook or a bounded 15s one-shot flusher).
    The Herdr recipient is verified from one live `pane get` BEFORE any busy deferral: a proven
    mismatch queues and spawns nothing; an unverifiable recipient is recorded and kept for retry;
    only a verified busy pane is deferred (with `expected_recipient` stored for the retry).
    Returns True when delivered immediately, False when queued or suppressed.
    """
    try:
        environment = os.environ if env is None else env
        if _notify_blocked(environment):
            return False
        pane = (planner_pane or "").strip()
        if not pane:
            return False
        session = (planner_session or "").strip()
        own_pane = _is_own_pane(pane, session, environment)
        if _is_tmux_pane(pane) and _is_executor_env(environment) and own_pane:
            return False  # an executor never types into its own pane
        message = (
            f"[pitloop] {project}/{task_id} R{round_num} {str(verdict).upper()} "
            f"(blockers={blockers} notes={notes}) -> {to_state}"
        )
        def keep_for_retry() -> None:
            _queue_for_retry(
                pane, session, message, env=environment, runner=runner, queue_path=queue_path,
                project=project, task_id=task_id, expected_state=to_state, spawn_flusher=spawn_flusher,
                expected_recipient=expected_recipient)

        checker = _RecipientChecker(environment, runner, db_path)
        verified = False
        if pane == (current_pane or "").strip() and (own_pane or not _is_tmux_pane(pane)):
            if not _is_tmux_pane(pane):
                recipient, _ = checker.check(pane, session, expected_recipient)
                if recipient == "refused":
                    return False  # busy or not: a proven mismatch queues and spawns nothing
                if recipient != "ok":
                    keep_for_retry()
                    return False
                verified = True
            try:
                if is_pane_idle_fn is not None:
                    idle = bool(is_pane_idle_fn(pane, session))
                elif _is_tmux_pane(pane):
                    idle = _pane_is_idle(pane, session)
                else:
                    idle = checker.idle(pane, session)  # the report fetched for the check above
            except Exception:
                idle = False
            if not idle:
                keep_for_retry()
                return False
        if verified:
            return _send_planner_prompt(pane, session, message, runner=runner)
        status = _send_verified(
            pane, session, message, env=environment, runner=runner,
            expected_recipient=expected_recipient, checker=checker, db_path=db_path)
        if status == "unverified":
            keep_for_retry()
        return status == "sent"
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
        status = _git_out(str(root), "--no-optional-locks", "status", "--porcelain")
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


def _executor_stop_is_premature(
    task: Any, action: HookAction, env: Mapping[str, str], *,
    now_epoch: float | None = None, grace_sec: float | None = None,
    is_pane_working_fn: Callable[[str, str], bool] | None = None,
) -> bool:
    if action.reason != "executor turn finished" or task.state != "running":
        return False
    try:
        started = datetime.fromisoformat(task.started_at)
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False
    try:
        grace = float(grace_sec if grace_sec is not None else env.get(
            "PITLOOP_EXECUTOR_STOP_GRACE_SEC", DEFAULT_EXECUTOR_STOP_GRACE_SEC,
        ))
        if not math.isfinite(grace):
            grace = DEFAULT_EXECUTOR_STOP_GRACE_SEC
    except (TypeError, ValueError):
        grace = DEFAULT_EXECUTOR_STOP_GRACE_SEC
    if grace <= 0:
        return False
    elapsed = (time.time() if now_epoch is None else now_epoch) - started.timestamp()
    if 0 <= elapsed < grace:
        return True
    pane = action.herdr_pane_id or task.herdr_pane_id
    if not pane or _is_tmux_pane(pane):
        return False  # tmux reports no agent status
    try:
        session = env.get("HERDR_SESSION", "")
        if is_pane_working_fn is not None:
            return bool(is_pane_working_fn(pane, session))
        return _herdr_pane_status(pane, session) == "working"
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
    now_epoch: float | None = None,
    grace_sec: float | None = None,
    is_pane_working_fn: Callable[[str, str], bool] | None = None,
) -> HookAction | None:
    """Apply a hook without letting malformed input or store errors block Claude.

    apply_action receives the classified action. transition_fn instead accepts
    transition_task arguments. Both avoid importing the optional state machine.
    The returned action describes the event, even if its transition was rejected.
    Conflicting PITLOOP_/OCX_ settings are reported on stderr and nothing else happens: no
    classification, no store access, no diagnostic, no notification.
    """
    try:
        if _settings_conflict(env):
            return None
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
                from pitloop.state_machine import TaskStateMachine

                resolved_db = db_path
                if resolved_db is None:
                    resolved_db = _setting_path(env, "DB_PATH") or default_db_path()
                resolved_state = state_path
                if resolved_state is None:
                    resolved_state = _setting_path(env, "STATE_PATH") or default_state_path()
                machine = TaskStateMachine(db_path=resolved_db, state_path=resolved_state)
                before = machine.get_task(action.project, action.task_id)
                if is_stale_attempt_event(action, before):
                    # A superseded attempt's late Stop/SessionEnd: no transition, no ping.
                    return None
                if before is not None:
                    persisted_owner = (
                        (getattr(before, "planner_pane_id", None) or "").strip(),
                        (getattr(before, "planner_session", None) or "").strip(),
                    )
                events_before = _last_event_id(machine, action.project, action.task_id)
                effective_to_state = action.to_state
                effective_reason: str | None = action.reason
                already_at_state = False
                if (
                    action.reason in ("executor session ended", "executor turn finished")
                    and action.to_state == "ready_to_merge"
                ):
                    # Stop and SessionEnd share this guard: neither may promote a failed or
                    # review-blocked task. Only the critic or Stage 1 moves those forward.
                    current = machine.get_task(action.project, action.task_id)
                    if current is not None:
                        if current.state == "failed":
                            effective_to_state = "failed"
                            effective_reason = current.reason
                        elif current.state == "needs_you" and (
                            (current.review_rounds or 0) > 0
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
                    if _executor_stop_is_premature(
                        before, action, env, now_epoch=now_epoch, grace_sec=grace_sec,
                        is_pane_working_fn=is_pane_working_fn,
                    ):
                        # A startup Stop is a no-op. The finally block still closes the store.
                        return None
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
                        **_origin_session_kwargs(action),
                        preserve_held=True,
                        expected_attempt_id=action.attempt_id,
                    )
                # N1: a Stop on a task that stays failed/needs_you pings the planner once with the
                # unchanged state. The ping is armed only by `before_commit`, which the state machine
                # runs after every legality, stale-attempt, foreign-session, foreign-pane, closed-pane
                # and held guard has passed; a skipped hook never reaches it and so never pings.
                unchanged_candidate = (
                    action.reason == "executor turn finished"
                    and already_at_state
                    and effective_to_state in ("failed", "needs_you")
                    and (before is None or before.herdr_state != "closed")
                    and not (effective_reason or "").strip().upper().startswith("HELD:")
                )
                transition_accepted = False

                def _accept_unchanged_stop(_current: Any) -> None:
                    nonlocal transition_accepted
                    transition_accepted = True

                try:
                    updated = machine.transition_task(
                        action.project,
                        action.task_id,
                        effective_to_state,
                        source=action.source,
                        reason=effective_reason,
                        herdr_pane_id=action.herdr_pane_id,
                        herdr_state=action.herdr_state,
                        origin_pane_id=action.origin_pane_id,
                        **_origin_session_kwargs(action),
                        preserve_held=True,
                        expected_attempt_id=action.attempt_id,
                        **({"before_commit": _accept_unchanged_stop} if unchanged_candidate else {}),
                    )
                except Exception as error:
                    # With `before_commit` the state machine raises (instead of returning the
                    # untouched task) when it skips a hook. That stays a silent no-op as before.
                    if (
                        not unchanged_candidate
                        or type(error).__name__ != "InvalidTransitionError"
                    ):
                        raise
                    updated = None
                if (
                    unchanged_candidate
                    and transition_accepted
                    and updated is not None
                    and updated.state == effective_to_state
                ):
                    # `elif` below: one hook turn can never produce two pings.
                    notify_action = replace(
                        action,
                        to_state=effective_to_state,
                        reason=(
                            f"executor turn finished (state unchanged: {effective_reason})"
                            if (effective_reason or "").strip()
                            else "executor turn finished (state unchanged)"
                        ),
                    )
                elif not already_at_state and _transition_applied(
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
        if type(error).__name__ == "StaleAttemptError":
            # A superseded attempt finished late: change nothing and notify no one.
            return None
        # Hooks must never block Claude, but log transition failures for pilot observability.
        if db_path is None and apply_action is None:
            from pitloop.schema import record_diagnostic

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
        notify_planner_pane(
            notify_action, env, runner=notify_runner, fallback_owner=persisted_owner,
            queue_path=(Path(state_path).parent / _PENDING_PING_FILENAME) if state_path is not None else None,
            db_path=db_path,
        )
    return action


def render_claude_hook_config(
    python_bin: str = "python3",
    *,
    include_rollover: bool = False,
    include_shunt: bool = False,
) -> dict[str, Any]:
    """Return a settings.json snippet for command-only, zero-token hooks."""
    py = shlex.quote(python_bin)
    command = f"{py} -m pitloop.cli hook-event"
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
    try:
        if _settings_conflict(env):
            return None  # reported on stderr; the harness is never blocked
        if _setting(env, "ROLE").lower() != "executor":
            return None
        project = _setting(env, "PROJECT")
        task_id = _setting(env, "TASK_ID")
    except Exception:
        return None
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


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Flush queued planner review pings")
    parser.add_argument("--flush-pings", action="store_true", required=True)
    parser.add_argument("--pane", required=True)
    parser.add_argument("--session", default="")
    parser.add_argument("--queue-path", type=Path)
    parser.add_argument("--max-attempts", type=int, default=15)
    parser.add_argument("--interval-sec", type=float, default=1.0)
    args = parser.parse_args()
    raise SystemExit(run_pending_ping_flusher(
        args.pane, session=args.session, queue_path=args.queue_path,
        max_attempts=args.max_attempts, interval_sec=args.interval_sec,
    ))
