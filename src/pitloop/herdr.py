"""Read live Herdr panes and identify their worktrees."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path, PurePath
import re
import subprocess
from typing import Any, Callable, Mapping, Sequence

from .schema import HerdrAgent

Runner = Callable[..., Any]


def parse_herdr_agents(raw_json: str, *, session: str = "") -> list[HerdrAgent]:
    """Return valid agents from the Herdr v0.9.3 response.

    `session` (when the caller knows which Herdr session answered) is stamped on every agent.
    """
    parsed = _parse_herdr_agents_strict(raw_json, session=session)
    return parsed if parsed is not None else []


def _parse_herdr_agents_strict(
    raw_json: str, *, session: str = "", incomplete: list[Any] | None = None,
) -> list[HerdrAgent] | None:
    """Like parse_herdr_agents, but None when the response is not a valid agent list.

    Items that are dropped because their metadata is incomplete are appended to `incomplete`
    (when given) as their pane ID (a non-empty string) or None (no usable pane ID), so a
    strict observer never mistakes an incompletely reported working pane for a closed one.
    """
    try:
        payload = json.loads(raw_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    result = payload.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("agents"), list):
        return None
    session_name = session if isinstance(session, str) else ""

    agents = []
    for item in result["agents"]:
        if not isinstance(item, dict):
            if incomplete is not None:
                incomplete.append(None)
            continue
        cwd = item.get("foreground_cwd")
        if not isinstance(cwd, str) or not cwd.strip():
            cwd = item.get("cwd")
        required = (item.get("pane_id"), item.get("agent"), item.get("agent_status"), cwd)
        if not all(isinstance(value, str) and value.strip() for value in required):
            if incomplete is not None:
                pane = item.get("pane_id")
                incomplete.append(pane.strip() if isinstance(pane, str) and pane.strip() else None)
            continue
        agents.append(
            HerdrAgent(
                pane_id=item["pane_id"],
                agent=item["agent"],
                agent_status=item["agent_status"],
                cwd=cwd,
                workspace_id=_text(item.get("workspace_id")),
                tab_id=_text(item.get("tab_id")),
                focused=item.get("focused") is True,
                title=_text(item.get("terminal_title_stripped")),
                session=session_name,
            )
        )
    return agents


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""




def _parse_running_sessions(stdout: Any) -> list[str]:
    sessions = []
    for line in _text(stdout).splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] != "name" and parts[1] == "running":
            sessions.append(parts[0])
    return sessions


def list_running_sessions(
    timeout_sec: float = 1.5, runner: Runner = subprocess.run
) -> list[str]:
    """Return names of running Herdr sessions from `herdr session list`."""
    try:
        result = runner(
            ["herdr", "session", "list"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        if result.returncode != 0:
            return []
    except (OSError, subprocess.SubprocessError):
        return []
    return _parse_running_sessions(result.stdout)


_AGENT_STATUS_PRIORITY = {"blocked": 0, "working": 1, "done": 2, "idle": 3}


def agent_sort_key(agent: HerdrAgent) -> tuple[int, str, str]:
    """Deterministic agent order: (status priority, session, pane_id)."""
    return (_AGENT_STATUS_PRIORITY.get(agent.agent_status, 4), agent.session, agent.pane_id)


@dataclass(frozen=True)
class HerdrObservation:
    """One session-qualified probe of Herdr (CP03).

    `discovery_failed` means `herdr session list` itself failed, timed out or listed no running
    session: nothing about any pane can be proven, so callers mutate nothing. Otherwise every
    listed session is either in `sessions_ok` (its agent list answered) or in `sessions_failed`
    (error or timeout; panes there are unknown, never closed). `live_pane_keys` holds
    `(session, pane_id)` for every agent of every healthy session, including agent items whose
    other metadata is incomplete (a working pane is never misread as closed). A healthy session
    whose list contains an item without a usable pane ID proves nothing about any of its panes:
    it is moved to `sessions_failed` (uncertain), never treated as proof of closure.
    """

    sessions_ok: frozenset[str] = frozenset()
    sessions_failed: dict[str, str] = field(default_factory=dict)
    discovery_failed: bool = False
    discovery_error: str | None = None
    live_pane_keys: frozenset[tuple[str, str]] = frozenset()
    agents: tuple[HerdrAgent, ...] = ()

    def session_health(self, session: str) -> str:
        """`ok` (proven), `failed` (probe error/timeout) or `unknown` (no proof either way)."""
        if self.discovery_failed:
            return "unknown"
        if session in self.sessions_ok:
            return "ok"
        if session in self.sessions_failed:
            return "failed"
        return "unknown"


def _probe_failure(error: BaseException) -> str:
    if isinstance(error, subprocess.TimeoutExpired):
        return "timeout"
    return f"{type(error).__name__}: {error}"


def observe_herdr_sessions(
    timeout_sec: float = 1.5, runner: Runner = subprocess.run
) -> HerdrObservation:
    """Probe every running Herdr session separately; never merges a failed session into `ok`."""
    try:
        listed = runner(
            ["herdr", "session", "list"], capture_output=True, text=True, timeout=timeout_sec,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return HerdrObservation(discovery_failed=True, discovery_error=_probe_failure(error))
    if listed.returncode != 0:
        detail = (_text(listed.stderr).strip() or _text(listed.stdout).strip() or f"exit {listed.returncode}")
        return HerdrObservation(discovery_failed=True, discovery_error=detail[:300])
    sessions = sorted(set(_parse_running_sessions(listed.stdout)))
    if not sessions:
        return HerdrObservation(discovery_failed=True, discovery_error="no running Herdr session")
    ok: set[str] = set()
    failed: dict[str, str] = {}
    agents: list[HerdrAgent] = []
    retained: set[tuple[str, str]] = set()
    for session_name in sessions:
        try:
            result = runner(
                ["herdr", "--session", session_name, "agent", "list"],
                capture_output=True, text=True, timeout=timeout_sec,
            )
        except (OSError, subprocess.SubprocessError) as error:
            failed[session_name] = _probe_failure(error)
            continue
        if result.returncode != 0:
            failed[session_name] = (
                _text(result.stderr).strip() or _text(result.stdout).strip() or f"exit {result.returncode}"
            )[:300]
            continue
        incomplete: list[Any] = []
        parsed = _parse_herdr_agents_strict(_text(result.stdout), session=session_name, incomplete=incomplete)
        if parsed is None:
            failed[session_name] = "invalid agent list response"
            continue
        if any(pane is None for pane in incomplete):
            failed[session_name] = "incomplete agent metadata without a pane ID"
            continue
        retained.update((session_name, pane) for pane in incomplete)
        ok.add(session_name)
        agents.extend(parsed)
    unique: dict[tuple[str, str], HerdrAgent] = {}
    for agent in sorted(agents, key=agent_sort_key):
        unique.setdefault((agent.session, agent.pane_id), agent)
    ordered = tuple(sorted(unique.values(), key=agent_sort_key))
    return HerdrObservation(
        sessions_ok=frozenset(ok),
        sessions_failed=failed,
        live_pane_keys=frozenset({(agent.session, agent.pane_id) for agent in ordered} | retained),
        agents=ordered,
    )


def list_herdr_agents(
    timeout_sec: float = 1.5, runner: Runner = subprocess.run
) -> list[HerdrAgent]:
    """Read agents across all running Herdr sessions (or mock runner in unit tests)."""
    if runner is not subprocess.run:
        try:
            result = runner(
                ["herdr", "agent", "list"],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            return parse_herdr_agents(result.stdout) if result.returncode == 0 else []
        except (OSError, subprocess.SubprocessError):
            return []

    sessions = list_running_sessions(timeout_sec=timeout_sec, runner=runner)
    if sessions:
        merged: list[HerdrAgent] = []
        seen: set[tuple[str, str]] = set()
        for session_name in sessions:
            try:
                res = runner(
                    ["herdr", "--session", session_name, "agent", "list"],
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                )
                if res.returncode != 0:
                    continue
                for agent in parse_herdr_agents(res.stdout, session=session_name):
                    key = (session_name, agent.pane_id)
                    if key not in seen:
                        seen.add(key)
                        merged.append(agent)
            except (OSError, subprocess.SubprocessError):
                continue
        return merged

    try:
        result = runner(
            ["herdr", "agent", "list"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        return parse_herdr_agents(result.stdout) if result.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        return []


def _session_prefix(session: str | None) -> list[str]:
    clean = session.strip() if isinstance(session, str) else ""
    return ["herdr", "--session", clean] if clean else ["herdr"]


def focus_pane(
    pane_id: str, timeout_sec: float = 1.5, runner: Runner = subprocess.run,
    *, session: str | None = None,
) -> tuple[bool, str]:
    """Focus a pane with the agent command, then the legacy pane command.

    With a known `session` the commands target exactly that Herdr session (no first-match guess).
    """
    if not isinstance(pane_id, str) or not pane_id.strip():
        return False, "No Herdr pane ID was provided."
    prefix = _session_prefix(session)
    known_session = len(prefix) > 1
    failures = []
    for command in (
        [*prefix, "agent", "focus", pane_id],
        [*prefix, "pane", "focus", pane_id],
    ):
        try:
            result = runner(
                command, capture_output=True, text=True, timeout=timeout_sec
            )
        except FileNotFoundError:
            return False, "Herdr is not installed or is not on PATH."
        except subprocess.TimeoutExpired:
            return False, "Herdr focus timed out."
        except (OSError, subprocess.SubprocessError) as error:
            return False, f"Herdr focus failed: {error}"
        if result.returncode == 0:
            return True, f"Focused Herdr pane {pane_id}."
        reason = (
            _text(result.stderr).strip()
            or _text(result.stdout).strip()
            or f"exit code {result.returncode}"
        )
        failures.append(reason)
    if runner is subprocess.run and not known_session:
        sess = resolve_session_for_pane(pane_id, timeout_sec=timeout_sec, runner=runner)
        if sess:
            for sub in (["herdr", "--session", sess, "agent", "focus", pane_id], ["herdr", "--session", sess, "pane", "focus", pane_id]):
                res = runner(sub, capture_output=True, text=True, timeout=timeout_sec)
                if res.returncode == 0:
                    return True, f"Focused Herdr pane {pane_id} (session {sess})."
    return False, "Herdr focus failed: " + "; ".join(failures)


def extract_worktree_identity(cwd: str) -> tuple[str, str] | None:
    """Identify a standard worktree root, including paths below that root."""
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    parts = PurePath(os.path.normpath(cwd)).parts
    for index, part in enumerate(parts):
        if (
            part == ".claude"
            and index >= 1
            and index + 2 < len(parts)
            and parts[index + 1] == "worktrees"
            and parts[index - 1] not in (os.sep, ".", "..")
            and parts[index + 2] not in (".", "..")
        ):
            return parts[index - 1], parts[index + 2]
        if (
            part.endswith("-worktrees")
            and part != "-worktrees"
            and index + 1 < len(parts)
            and parts[index + 1] not in (".", "..")
        ):
            return part.removesuffix("-worktrees"), parts[index + 1]
    return None


def send_agent_prompt(
    pane_id: str,
    message: str,
    *,
    wait: bool = False,
    timeout_sec: float = 30.0,
    runner: Runner = subprocess.run,
    session: str | None = None,
) -> tuple[bool, str]:
    """Send a prompt/message directly into a live Claude or Codex Herdr pane.

    With a known `session` the prompt targets exactly that Herdr session (no first-match guess).
    """
    if not isinstance(pane_id, str) or not pane_id.strip():
        return False, "No Herdr pane ID was provided."
    if not isinstance(message, str) or not message.strip():
        return False, "Message text cannot be empty."
    prefix = _session_prefix(session)
    known_session = len(prefix) > 1
    command = [*prefix, "agent", "prompt", pane_id.strip(), message]
    if wait:
        timeout_ms = max(1000, int(timeout_sec * 1000))
        command.extend(["--wait", "--timeout", str(timeout_ms)])
    try:
        result = runner(
            command,
            capture_output=True,
            text=True,
            timeout=max(2.0, timeout_sec + 2.0),
        )
    except FileNotFoundError:
        return False, "Herdr is not installed or is not on PATH."
    except subprocess.TimeoutExpired:
        return False, f"Herdr prompt timed out after {timeout_sec:.0f}s."
    except (OSError, subprocess.SubprocessError) as error:
        return False, f"Herdr prompt failed: {error}"
    if result.returncode == 0:
        return True, f"Sent message to Herdr pane {pane_id}."
    reason = (
        _text(result.stderr).strip()
        or _text(result.stdout).strip()
        or f"exit code {result.returncode}"
    )
    if runner is subprocess.run and not known_session:
        sess = resolve_session_for_pane(pane_id, runner=runner)
        if sess:
            retry_cmd = ["herdr", "--session", sess, *command[1:]]
            res2 = runner(retry_cmd, capture_output=True, text=True, timeout=max(2.0, timeout_sec + 2.0))
            if res2.returncode == 0:
                return True, f"Sent message to Herdr pane {pane_id} (session {sess})."
    return False, f"Herdr prompt refused: {reason}"


def read_agent_output(
    pane_id: str,
    *,
    lines: int = 40,
    source: str = "recent",
    timeout_sec: float = 3.0,
    runner: Runner = subprocess.run,
    session: str | None = None,
) -> tuple[bool, str]:
    """Read recent terminal output from a live Claude or Codex Herdr pane.

    With a known `session` the read targets exactly that Herdr session (no first-match guess).
    """
    if not isinstance(pane_id, str) or not pane_id.strip():
        return False, "No Herdr pane ID was provided."
    safe_lines = str(max(1, min(500, int(lines))))
    safe_source = source if source in ("visible", "recent", "recent-unwrapped", "detection") else "recent"
    prefix = _session_prefix(session)
    known_session = len(prefix) > 1
    for command in (
        [*prefix, "agent", "read", pane_id.strip(), "--source", safe_source, "--lines", safe_lines],
        [*prefix, "pane", "read", pane_id.strip(), "--lines", safe_lines],
    ):
        try:
            result = runner(
                command,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
        except FileNotFoundError:
            return False, "Herdr is not installed or is not on PATH."
        except subprocess.TimeoutExpired:
            return False, "Herdr read timed out."
        except (OSError, subprocess.SubprocessError) as error:
            return False, f"Herdr read failed: {error}"
        if result.returncode == 0:
            return True, _text(result.stdout)
    reason = (
        _text(result.stderr).strip()
        or _text(result.stdout).strip()
        or f"exit code {result.returncode}"
    )
    if runner is subprocess.run and not known_session:
        sess = resolve_session_for_pane(pane_id, timeout_sec=timeout_sec, runner=runner)
        if sess:
            for sub in (
                ["herdr", "--session", sess, "agent", "read", pane_id.strip(), "--source", safe_source, "--lines", safe_lines],
                ["herdr", "--session", sess, "pane", "read", pane_id.strip(), "--lines", safe_lines],
            ):
                res2 = runner(sub, capture_output=True, text=True, timeout=timeout_sec)
                if res2.returncode == 0:
                    return True, _text(res2.stdout)
    return False, f"Herdr read failed: {reason}"


def resolve_session_for_workspace(
    workspace_id: str,
    *,
    timeout_sec: float = 1.5,
    runner: Runner = subprocess.run,
) -> str | None:
    """Find which running Herdr session owns workspace_id (e.g. 'w2' -> 'work')."""
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        return None
    target_ws = workspace_id.strip()
    for session_name in list_running_sessions(timeout_sec=timeout_sec, runner=runner):
        try:
            res = runner(
                ["herdr", "--session", session_name, "workspace", "list"],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            if res.returncode != 0:
                continue
            payload = json.loads(_text(res.stdout))
            workspaces = (payload.get("result") or {}).get("workspaces") or []
            if any(isinstance(w, dict) and w.get("workspace_id") == target_ws for w in workspaces):
                return session_name
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            continue
    return None


def resolve_session_for_pane(
    pane_id: str,
    *,
    timeout_sec: float = 1.5,
    runner: Runner = subprocess.run,
) -> str | None:
    """Find which running Herdr session owns pane_id (e.g. 'ws1:p1' -> 'demo-session')."""
    if not isinstance(pane_id, str) or not pane_id.strip():
        return None
    clean_pane = pane_id.strip()
    if ":" in clean_pane:
        ws_prefix = clean_pane.split(":", 1)[0]
        by_ws = resolve_session_for_workspace(ws_prefix, timeout_sec=timeout_sec, runner=runner)
        if by_ws is not None:
            return by_ws
    for session_name in list_running_sessions(timeout_sec=timeout_sec, runner=runner):
        try:
            res = runner(
                ["herdr", "--session", session_name, "pane", "get", clean_pane],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            if res.returncode == 0:
                return session_name
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def list_all_live_pane_ids(
    *, timeout_sec: float = 1.5, runner: Runner = subprocess.run
) -> set[str] | None:
    """Return all live pane IDs across running Herdr sessions, or None if Herdr is not running."""
    sessions = list_running_sessions(timeout_sec=timeout_sec, runner=runner)
    if not sessions:
        return None
    live_ids: set[str] = set()
    responded = False
    for session_name in sessions:
        try:
            res = runner(
                ["herdr", "--session", session_name, "pane", "list"],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            if res.returncode != 0:
                continue
            payload = json.loads(_text(res.stdout))
            panes = (payload.get("result") or {}).get("panes") or []
            responded = True
            for item in panes:
                if isinstance(item, dict) and isinstance(item.get("pane_id"), str):
                    live_ids.add(item["pane_id"])
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            continue
    return live_ids if responded else None


def default_pool_tab() -> str:
    """Return configured executor pool tab substring from env or generic fallback."""
    for env_key in ("PITLOOP_POOL_TAB", "OCX_POOL_TAB"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val
    return "executor-sessions"


def resolve_pool_tab(tab_substr: str | None) -> str:
    """Normalize an optional tab substring, falling back to default_pool_tab() when blank."""
    cleaned = (tab_substr or "").strip() if isinstance(tab_substr, str) else ""
    return cleaned if cleaned else default_pool_tab()


def resolve_pool_session(session_filter: str | None) -> str:
    """Return the stripped session filter, falling back to $PITLOOP_POOL_SESSION (empty = all sessions)."""
    cleaned = session_filter.strip() if isinstance(session_filter, str) else ""
    return cleaned if cleaned else (os.environ.get("PITLOOP_POOL_SESSION") or "").strip()


def _allowed_pool_sessions(effective_session: str) -> set[str]:
    return {part.strip().lower() for part in effective_session.split(",") if part.strip()}


def inspect_executor_pool(
    *,
    tab_substr: str | None = None,
    session_filter: str | None = None,
    reserved_panes: set[str] | None = None,
    timeout_sec: float = 1.5,
    runner: Runner = subprocess.run,
) -> list[dict[str, Any]]:
    reserved = reserved_panes or set()
    effective_tab = resolve_pool_tab(tab_substr)
    needle = effective_tab.strip().lower()
    if not needle:
        return []
    allowed_sessions = _allowed_pool_sessions(resolve_pool_session(session_filter))
    slots: list[dict[str, Any]] = []
    for session_name in list_running_sessions(timeout_sec=timeout_sec, runner=runner):
        if allowed_sessions and session_name.lower() not in allowed_sessions:
            continue
        try:
            tres = runner(
                ["herdr", "--session", session_name, "tab", "list"],
                capture_output=True, text=True, timeout=timeout_sec,
            )
            pres = runner(
                ["herdr", "--session", session_name, "pane", "list"],
                capture_output=True, text=True, timeout=timeout_sec,
            )
            if tres.returncode != 0 or pres.returncode != 0:
                continue
            tabs = (json.loads(_text(tres.stdout)).get("result") or {}).get("tabs") or []
            panes = (json.loads(_text(pres.stdout)).get("result") or {}).get("panes") or []
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            continue

        matched_tabs: dict[str, str] = {}
        for t in tabs:
            if isinstance(t, dict) and isinstance(t.get("tab_id"), str):
                label = _text(t.get("label"))
                if needle in label.lower():
                    matched_tabs[t["tab_id"]] = label
        if not matched_tabs:
            continue

        for p in panes:
            if not isinstance(p, dict):
                continue
            tab_id = _text(p.get("tab_id"))
            pane_id = _text(p.get("pane_id"))
            if tab_id not in matched_tabs or not pane_id:
                continue
            tab_label = matched_tabs[tab_id]
            agent = p.get("agent") if isinstance(p.get("agent"), str) and p.get("agent").strip() else None
            agent_status = _text(p.get("agent_status")) or "unknown"
            title = _text(p.get("terminal_title_stripped"))

            at_shell_prompt = False
            if agent is None and pane_id not in reserved:
                try:
                    rread = runner(
                        ["herdr", "--session", session_name, "pane", "read", pane_id, "--lines", "4"],
                        capture_output=True, text=True, timeout=timeout_sec,
                    )
                    if rread.returncode == 0:
                        non_empty = [ln.rstrip() for ln in _text(rread.stdout).splitlines() if ln.strip()]
                        last_ln = non_empty[-1] if non_empty else ""
                        at_shell_prompt = last_ln.endswith(("%", "$", ">", "#"))
                except (OSError, subprocess.SubprocessError):
                    at_shell_prompt = False

            free = (agent is None) and (pane_id not in reserved) and at_shell_prompt
            slots.append({
                "session": session_name,
                "tab_id": tab_id,
                "tab_label": tab_label,
                "pane_id": pane_id,
                "free": free,
                "agent": agent,
                "agent_status": agent_status,
                "reserved": pane_id in reserved,
                "title": title,
            })

    slots.sort(key=lambda item: (str(item["tab_label"]), str(item["pane_id"])))
    return slots


def find_free_executor_pool_pane(
    *,
    tab_substr: str | None = None,
    session_filter: str | None = None,
    reserved_panes: set[str] | None = None,
    timeout_sec: float = 1.5,
    runner: Runner = subprocess.run,
) -> tuple[dict[str, Any] | None, int]:
    slots = inspect_executor_pool(
        tab_substr=tab_substr,
        session_filter=session_filter,
        reserved_panes=reserved_panes,
        timeout_sec=timeout_sec,
        runner=runner,
    )
    for slot in slots:
        if slot.get("free") is True:
            return slot, len(slots)
    return None, len(slots)


def release_executor_pool_pane(
    pane_id: str,
    *,
    session: str | None = None,
    tab_substr: str | None = None,
    session_filter: str | None = None,
    timeout_sec: float = 2.0,
    runner: Runner = subprocess.run,
) -> dict[str, Any]:
    """Send /exit to a finished executor pool pane so it returns to a free shell.

    Never closes the pane. Refuses (sends nothing) unless the pane is inside an executor pool tab,
    so a planner pane can never receive /exit. Fail-open: Herdr errors return released=False.
    """
    pane_id = (pane_id or "").strip()
    if not pane_id:
        return {"released": False, "reason": "empty_pane_id"}
    try:
        slots = inspect_executor_pool(
            tab_substr=tab_substr, session_filter=session_filter, timeout_sec=timeout_sec, runner=runner,
        )
        slot = next(
            (s for s in slots if s.get("pane_id") == pane_id and (not session or s.get("session") == session)),
            None,
        )
        if slot is None:
            return {"released": False, "reason": "not_a_pool_pane"}
        sess = str(slot["session"])
        if slot.get("free") is True or slot.get("agent") is None:
            return {"released": True, "already_free": True, "session": sess, "pane_id": pane_id}
        proc = runner(
            ["herdr", "--session", sess, "pane", "run", pane_id, "/exit"],
            capture_output=True, text=True, timeout=timeout_sec,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"released": False, "reason": f"{type(exc).__name__}: {exc}"}
    ok = proc.returncode == 0
    detail = "sent_exit" if ok else (_text(proc.stderr) or _text(proc.stdout) or f"exit {proc.returncode}").strip()
    return {"released": ok, "already_free": False, "session": sess, "pane_id": pane_id, "reason": detail}


def split_executor_pool_pane(
    slots: Sequence[Mapping[str, Any]],
    *,
    max_panes_per_tab: int = 4,
    cwd: str | None = None,
    timeout_sec: float = 5.0,
    runner: Runner = subprocess.run,
) -> dict[str, Any] | None:
    """Split a new pane below the last pane of the first pool tab that has fewer than max_panes_per_tab."""
    groups: dict[tuple[str, str, str], list[str]] = {}
    for slot in slots:
        pane = _text(slot.get("pane_id"))
        if not pane:
            continue
        key = (_text(slot.get("session")), _text(slot.get("tab_id")), _text(slot.get("tab_label")))
        groups.setdefault(key, []).append(pane)
    for (sess, tab_id, tab_label), panes in sorted(groups.items(), key=lambda kv: (kv[0][2], sorted(kv[1])[0])):
        if len(panes) >= max_panes_per_tab:
            continue
        anchor = sorted(panes)[-1]
        try:
            proc = runner(
                ["herdr", "--session", sess, "pane", "split", anchor,
                 "--direction", "down", "--no-focus", "--cwd", cwd or str(Path.home())],
                capture_output=True, text=True, timeout=timeout_sec,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        raw = _text(proc.stdout)
        new_id = ""
        try:
            parsed = json.loads(raw)
            result = parsed.get("result") if isinstance(parsed, dict) else None
            pane = result.get("pane") if isinstance(result, dict) else None
            if isinstance(pane, dict):
                new_id = _text(pane.get("pane_id"))
        except (ValueError, TypeError, AttributeError):
            match = re.search(r"\b(w[\w-]*:p[\w-]+)\b", raw)
            new_id = match.group(1) if match else ""
        if not new_id:
            return None
        return {
            "session": sess, "tab_id": tab_id, "tab_label": tab_label, "pane_id": new_id,
            "free": True, "agent": None, "agent_status": "unknown", "reserved": False,
            "title": "", "auto_split": True,
        }
    return None
