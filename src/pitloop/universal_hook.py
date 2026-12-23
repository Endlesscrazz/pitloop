"""Native hook routing with fail-closed guardrail configuration errors."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
from typing import Any

from . import harness_hooks
from .harness_contract import CODEX_ONLY_TOOL_NAMES, normalize_tool_call, tool_basename
from .active_override import load_active_override
from .rollover import DEFAULT_HARD_CAP_PCT, DEFAULT_MAX_LEEWAY_SEC, DEFAULT_THRESHOLD_PCT, SessionIdentity
from .schema import default_db_path
from .workspace_profiles import WorkspaceProfile, activate_workspace_profile, resolve_workspace_profile
from .shunt import (consume_pending_shunt_redirect, evaluate_pre_tool_use, format_shunt_denial,
                    record_shunt_event)


# Cap on the override reminder so the rollover handoff always keeps most of the inline budget.
_MAX_REMINDER_CHARS = harness_hooks._SESSION_START_MAX_CHARS // 4


def detect_harness_from_payload(payload: Mapping[str, Any], explicit: str | None = None) -> str:
    """Prefer an explicit harness, then inspect native payload markers."""
    if isinstance(explicit, str) and explicit.strip() and explicit.strip().lower() != "auto":
        return explicit.strip().lower()
    if isinstance(payload, Mapping):
        if any(key in payload for key in (
            "toolCall", "conversationId", "workspacePaths", "fullyIdle", "terminationReason",
        )):
            return "agy"
        if ("turn-id" in payload or payload.get("client") == "codex"
                or tool_basename(payload.get("tool_name", payload.get("name"))) in CODEX_ONLY_TOOL_NAMES):
            return "codex"
    return "claude"


def _compute_override_reminder(
    *,
    identity: SessionIdentity,
    exclude_paths: Sequence[str],
    env: Mapping[str, str],
    config_path: Path | None,
    override_path: Path | None,
    now_epoch: float | None,
    profile_name: str | None = None,
) -> str:
    """Return the one-line active-override reminder, or "" when none applies."""
    cwd = identity.launch_cwd
    if harness_hooks._is_excluded_cwd(cwd, exclude_paths, env) or identity.role != "planner":
        return ""
    try:
        from .config import load_config

        cfg_excludes = load_config(config_path).override.exclude_paths
    except Exception:
        cfg_excludes = ()
    now = datetime.fromtimestamp(now_epoch, timezone.utc) if now_epoch is not None else None
    override = load_active_override(override_path, now=now, for_path=cwd, exclude_paths=cfg_excludes)
    if override is None:
        return ""
    profile_note = f" profile={profile_name}" if profile_name else ""
    reminder = (
        f"Pitloop override active{profile_note}: {override.summary()} "
        f"(expires {override.expiry_text()}; clear with pitloop use --reset)"
    )
    if len(reminder) > _MAX_REMINDER_CHARS:
        # An absurdly long override must not starve the handoff of its budget.
        reminder = reminder[: _MAX_REMINDER_CHARS - 3].rstrip() + "..."
    return reminder


def _apply_override_reminder(harness: str, response: dict[str, Any], reminder: str) -> dict[str, Any]:
    """Add the reminder to a SessionStart response (first agy step, or prefix of additionalContext)."""
    if not reminder:
        return response
    if harness == "agy":
        steps = list(response.get("injectSteps") or []) if isinstance(response, dict) else []
        steps.insert(0, {"systemMessage": {"systemMessage": reminder}})
        return {**response, "injectSteps": steps}
    specific = dict(response.get("hookSpecificOutput") or {}) if isinstance(response, dict) else {}
    existing = specific.get("additionalContext")
    specific["hookEventName"] = specific.get("hookEventName") or "SessionStart"
    specific["additionalContext"] = f"{reminder}\n\n{existing}" if isinstance(existing, str) and existing else reminder
    return {**response, "hookSpecificOutput": specific}


def _rollover_budget_after_reminder(harness: str, reminder: str) -> int:
    """SessionStart chars left for the rollover banner once the reminder (and separator) is reserved."""
    separator = 0 if harness == "agy" else len("\n\n")
    return max(harness_hooks._SESSION_START_MAX_CHARS - len(reminder) - separator, 1)


def _build_git_prompt_footer(cwd: Path, *, timeout_sec: float = 1.5) -> str | None:
    """One-line read-only Git status for a prompt, or None (no upstream, any failure, out of time).

    All Git calls share one deadline, so their total wall time stays within timeout_sec.
    """
    deadline = time.monotonic() + timeout_sec

    def git(*args: str) -> str | None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        done = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(cwd), *args],
            capture_output=True, text=True, errors="replace", timeout=remaining, check=False,
        )
        return done.stdout.strip() if done.returncode == 0 else None

    try:
        # The upstream check comes first: without @{u} there is nothing to report.
        unpushed = git("rev-list", "--count", "@{u}..HEAD")
        if unpushed is None:
            return None
        branch = git("rev-parse", "--abbrev-ref", "HEAD")
        if branch is None:
            return None
        head = git("rev-parse", "--short", "HEAD")
        if head is None:
            return None
        status = git("status", "--porcelain")
        if status is None:
            return None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    dirty = sum(1 for line in status.splitlines() if line.strip())
    return f"[git: branch={branch} head={head} unpushed={unpushed} dirty={dirty}]"


def _git_prompt_footer_enabled(cfg: Any) -> bool:
    spec = getattr(cfg, "hooks", None)
    return bool(getattr(spec, "enabled", False)) and getattr(spec, "git_prompt_footer", False) is True


def _append_git_footer(response: dict[str, Any], footer: str | None) -> dict[str, Any]:
    """Add the footer as the last agy injected step, keeping the existing steps."""
    if not footer:
        return response
    steps = list(response.get("injectSteps") or [])
    steps.append({"systemMessage": {"systemMessage": footer}})
    return {**response, "injectSteps": steps}


def handle_universal_hook(
    event: str,
    payload: Mapping[str, Any],
    *,
    harness: str | None = "auto",
    env: Mapping[str, str] | None = None,
    cwd: Path | str | None = None,
    min_lines: int = 400,
    enabled: bool = True,
    db_path: Path | None = None,
    exclude_paths: Sequence[str] = (),
    state_dir: Path | None = None,
    threshold_pct: int = DEFAULT_THRESHOLD_PCT,
    hard_cap_pct: int = DEFAULT_HARD_CAP_PCT,
    max_leeway_sec: float = DEFAULT_MAX_LEEWAY_SEC,
    spawn_clear: bool = True,
    pitloop_bin: str | None = None,
    now_epoch: float | None = None,
    config_path: Path | None = None,
    override_path: Path | None = None,
) -> tuple[str, dict[str, Any]]:
    """Return native responses; broken configurations deny security-sensitive tools."""
    resolved_harness = "claude"
    try:
        resolved_harness = detect_harness_from_payload(payload, harness)
        if not isinstance(payload, Mapping):
            return resolved_harness, {}
        normalized = event.strip().lower().replace("_", "-")
        normalized = {
            "pre-tool-use": "pre-tool", "pretooluse": "pre-tool",
            "sessionstart": "session-start", "preinvocation": "pre-invocation",
            "subagentstart": "subagent-start", "subagentstop": "subagent-stop",
            "sessionend": "session-end",
        }.get(normalized, normalized)
        is_pre_invocation = normalized == "pre-invocation"
        if is_pre_invocation:
            normalized = "session-start"
        eff_env = os.environ if env is None else env
        effective_cwd = str(cwd) if cwd is not None else harness_hooks._extract_cwd(payload, eff_env)
        # Preserve None for the canonical birth-identity root. Resolve the profile
        # from that frozen identity before using any profile-owned rollover state.
        identity = harness_hooks.resolve_session_identity(
            payload, eff_env, state_dir=state_dir, cwd=effective_cwd,
            persist=False, now_epoch=now_epoch,
        )
        profile = _resolve_hook_profile(identity.launch_cwd, eff_env)
        with activate_workspace_profile(profile):
            cfg, cfg_error = _load_hook_config_checked(config_path)
            if normalized == "pre-tool" and cfg_error is not None:
                from .guardrails import _env_path

                op = normalize_tool_call(payload, harness=resolved_harness)
                if (op.kind in ("shell_exec", "code_exec", "file_write", "subagent_spawn", "peer_message")
                        or (op.kind == "file_read" and any(_env_path(p) for p in op.paths))):
                    return resolved_harness, _fail_closed_denial(resolved_harness,
                        "[pitloop:config_error] Pitloop config error; refusing tool call "
                        f"so guardrails are not silently disabled. Fix the broken Pitloop config file first: {cfg_error}")
            if cfg is not None and not cfg.hooks.enabled:
                return resolved_harness, {}
            if normalized == "session-start":
                identity = harness_hooks.resolve_session_identity(
                    payload, eff_env, state_dir=state_dir, cwd=identity.launch_cwd,
                    persist=True, now_epoch=now_epoch,
                )
            return resolved_harness, _handle_event(
                normalized, payload, harness=resolved_harness, env=eff_env, effective_cwd=effective_cwd,
                identity=identity,
                cfg=cfg, profile=profile, min_lines=min_lines, enabled=enabled, db_path=db_path,
                exclude_paths=exclude_paths, state_dir=state_dir, threshold_pct=threshold_pct,
                hard_cap_pct=hard_cap_pct, max_leeway_sec=max_leeway_sec, spawn_clear=spawn_clear,
                pitloop_bin=pitloop_bin, now_epoch=now_epoch, config_path=config_path,
                override_path=override_path, is_pre_invocation=is_pre_invocation,
            )
    except Exception:
        pass
    return resolved_harness, {}


def _resolve_hook_profile(effective_cwd: str, env: Mapping[str, str]) -> WorkspaceProfile | None:
    """Pick the workspace profile for a hook call; any failure falls back to the legacy paths."""
    try:
        return resolve_workspace_profile(target_path=effective_cwd, env=env)
    except Exception:
        return None


def _load_hook_config_checked(config_path: Path | None) -> tuple[Any, str | None]:
    """Distinguish an unconfigured install from a broken guardrail configuration."""
    from .config import load_config
    from .schema import record_diagnostic

    try:
        return load_config(config_path), None
    except Exception as error:
        detail = str(error)
        record_diagnostic("hook_config_error", detail)
        return None, detail


_PLANNER_WAIT_TYPES = {
    "permission_prompt": "permission prompt",
    "elicitation_dialog": "waiting for your answer",
}
_PLANNER_WAIT_MESSAGE_RE = re.compile(
    r"(?i)\b(permission|approval|waiting for (your )?(input|answer|response)|question|elicitation)\b"
)


def _planner_pane_id(identity: SessionIdentity, env: Mapping[str, str]) -> str:
    """Pane id for a planner session, or "" for executors and sessions outside a herdr pane."""
    pane_id = (env.get("HERDR_PANE_ID") or "").strip()
    if not pane_id or identity.role != "planner":
        return ""
    return pane_id


def _planner_wait_reason(payload: Mapping[str, Any]) -> str | None:
    """Map a Notification payload to a wait reason, or None when it is not an input request."""
    kind = payload.get("notification_type")
    if isinstance(kind, str):
        if kind == "idle_prompt":
            return None  # Passive 60s idle chime; real waits come from permission/elicitation/Stop asks.
        if kind in _PLANNER_WAIT_TYPES:
            return _PLANNER_WAIT_TYPES[kind]
    message = payload.get("message")
    if not isinstance(message, str):
        return None
    match = _PLANNER_WAIT_MESSAGE_RE.search(message)
    if match is None:
        return None
    word = match.group(1).lower()
    if word in ("permission", "approval"):
        return "permission prompt"
    if word in ("question", "elicitation") or "answer" in word:
        return "waiting for your answer"
    return "waiting for input"


_USER_ASK_RE = re.compile(
    r"(?i)\b(tell me|let me know|reply with|when you(?:'re| are) ready|your call|want me to|do you want|"
    r"should i|would you like|which option|choose one|please confirm|approve|"
    r"waiting (?:on|for) (?:you|your)|need your|by hand|complete it when|ready for your|over to you)\b"
)
_FENCE_RE = re.compile(r"```.*?(?:```|$)", re.DOTALL)


def _planner_stop_wait_reason(payload: Mapping[str, Any]) -> str | None:
    """Return a wait reason when a Stop turn ends by asking the user to act or answer."""
    text = payload.get("last_assistant_message")
    if not isinstance(text, str) or not text.strip():
        text = payload.get("message")
    if not isinstance(text, str) or not text.strip():
        return None
    tail = _FENCE_RE.sub("", text).strip()[-1500:]
    if not tail:
        return None
    if _USER_ASK_RE.search(tail):
        return "waiting for your reply"
    for line in tail.splitlines():
        if line.strip().endswith("?"):
            return "asked a question"
    return None


def _herdr_pane_label(env: Mapping[str, str]) -> str:
    """Best-effort herdr pane label; bounded, fail-open, and skippable."""
    pane_id = (env.get("HERDR_PANE_ID") or "").strip()
    if not pane_id or (env.get("OCX_DISABLE_HERDR_LABEL_LOOKUP") or "").strip() == "1":
        return ""
    try:
        import shutil
        import subprocess

        binary = shutil.which("herdr", path=env.get("PATH"))
        if not binary:
            return ""
        command = [binary]
        session = (env.get("HERDR_SESSION") or "").strip()
        if session:
            command += ["--session", session]
        command += ["pane", "get", pane_id]
        done = subprocess.run(command, capture_output=True, text=True, timeout=0.5, check=False)
        data = json.loads(done.stdout or "{}")
        if isinstance(data, dict):
            result = data.get("result")
            result = result if isinstance(result, dict) else {}
            nested = result.get("pane") if isinstance(result.get("pane"), dict) else data.get("pane")
            for source in (nested, data):
                if not isinstance(source, dict):
                    continue
                for key in ("label", "terminal_title_stripped"):
                    value = source.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
    except Exception:
        pass
    return ""


def _open_existing_db(db_path: Path | None) -> sqlite3.Connection:
    """Open the profile database read-write without creating it or waiting on a busy writer."""
    database = Path(db_path) if db_path is not None else default_db_path()
    return sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=0)


_STATE_LOCK_WAIT_SEC = 0.05


def _refresh_state_planner_waits(connection: sqlite3.Connection, env: Mapping[str, str]) -> None:
    """Patch planner_waits into the latest state.json under the shared state lock.

    The file is re-read and the waits are re-queried from SQLite inside the lock, right before the
    atomic rename, so a stale hook can neither restore a cleared alert nor clobber a newer snapshot.
    A busy lock or a missing file skips the patch (the database stays the source of truth and every
    full publish re-attaches the waits), so a PreToolUse hook never blocks or fails here.
    """
    from .reconciler import state_snapshot_lock
    from .state_machine import list_planner_waits_from_connection

    state_path = Path(env["OCX_STATE_PATH"]).expanduser() if env.get("OCX_STATE_PATH") else None
    if state_path is None:
        from .schema import default_state_path

        state_path = default_state_path()
    if not state_path.is_file():
        return
    with state_snapshot_lock(state_path, blocking=False, timeout_sec=_STATE_LOCK_WAIT_SEC) as held:
        if not held:
            return
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            return
        waits = list_planner_waits_from_connection(connection)
        if waits:
            state["planner_waits"] = waits
        elif "planner_waits" in state:
            del state["planner_waits"]
        else:
            return
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=state_path.parent, prefix=f".{state_path.name}.",
                suffix=".tmp", delete=False,
            ) as handle:
                temporary = Path(handle.name)
                json.dump(state, handle, indent=2)
                handle.write("\n")
            os.replace(temporary, state_path)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def _record_planner_wait(
    payload: Mapping[str, Any], *, pane_id: str, harness: str, env: Mapping[str, str],
    effective_cwd: str, db_path: Path | None, now_epoch: float | None,
    reason: str | None = None,
) -> None:
    """Upsert this planner's wait row when a Notification or Stop asks for input; never raises."""
    try:
        if reason is None:
            reason = _planner_wait_reason(payload)
        if reason is None:
            return
        from .state_machine import set_planner_wait

        planner_name = (
            (env.get("HERDR_PANE_LABEL") or "").strip()
            or (env.get("PITLOOP_SESSION_ROLE") or "").strip()
            or str(payload.get("session_name") or "").strip()
            or _herdr_pane_label(env)
            or Path(effective_cwd).name
            or "planner"
        )
        # Only the herdr session name works with `herdr --session`; the payload session_id is a
        # conversation id and must never be stored as the session.
        session = (env.get("HERDR_SESSION") or "").strip() or None
        now_iso = (
            datetime.fromtimestamp(now_epoch, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            if now_epoch is not None else None
        )
        connection = _open_existing_db(db_path)
        try:
            set_planner_wait(
                connection, pane_id=pane_id, planner_name=planner_name, reason=reason,
                session=session,
                project=(env.get("OCX_PROJECT") or "").strip() or None,
                harness=harness, now_iso=now_iso,
            )
            _refresh_state_planner_waits(connection, env)
        finally:
            connection.close()
    except Exception:
        pass


def _clear_planner_wait_for_pane(pane_id: str, *, env: Mapping[str, str], db_path: Path | None) -> None:
    """Drop this pane's wait row once the planner resumes or exits; never raises, never blocks."""
    try:
        from .state_machine import clear_planner_wait

        connection = _open_existing_db(db_path)
        try:
            if clear_planner_wait(connection, pane_id):
                _refresh_state_planner_waits(connection, env)
        finally:
            connection.close()
    except Exception:
        pass


_EXECUTOR_LIFECYCLE_EVENTS = {"stop": "Stop", "session-end": "SessionEnd", "notification": "Notification"}


def _guardrail_checks_enabled(spec: Any) -> tuple[bool, bool, bool]:
    """Return (any_enabled, secrets_enabled, git_enabled) for a guardrails spec."""
    secrets = bool(getattr(spec, "secrets_enabled", False))
    git = bool(getattr(spec, "git_enabled", False))
    roles = bool(getattr(getattr(spec, "role_boundaries", None), "enabled", False))
    gate = bool(getattr(getattr(spec, "escalation_gate", None), "enabled", False))
    pool = getattr(spec, "protect_pool_panes", False) is True
    subagent_tier = bool(getattr(spec, "subagent_tier_enabled", False))
    return (secrets or git or roles or gate or pool or subagent_tier), secrets, git


def _fail_closed_denial(harness: str, reason: str) -> dict[str, Any]:
    if harness == "agy":
        return {"decision": "deny", "reason": reason}
    return {
        "decision": "block", "reason": reason,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }


def _guardrail_response(
    payload: Mapping[str, Any], *, cfg: Any, harness: str, effective_cwd: str,
) -> dict[str, Any] | None:
    """Run the optional guardrails; None means allow and continue to the other checks."""
    spec = getattr(cfg, "guardrails", None) if cfg is not None else None
    if spec is None:
        return None
    any_enabled, secrets, git = _guardrail_checks_enabled(spec)
    if not any_enabled:
        return None
    try:
        from .guardrails import evaluate_guardrails, format_guardrail_response
    except ImportError:
        return None  # guardrails module not merged yet: standalone mode
    protect_pool = getattr(spec, "protect_pool_panes", False) is True
    try:
        extra: dict[str, Any] = {}
        if protect_pool:
            extra = {"pool_tab": getattr(cfg, "default_pool_tab", "") or None,
                     "pool_session": getattr(cfg, "default_pool_session", "") or None}
        decision = evaluate_guardrails(payload, harness=harness, cwd=effective_cwd, spec=spec, **extra)
        if getattr(decision, "action", "allow") != "allow":
            return format_guardrail_response(decision, harness)
    except Exception as exc:
        if secrets or git or protect_pool:
            return _fail_closed_denial(
                harness,
                f"Pitloop guardrail error ({type(exc).__name__}); denying because "
                "secrets/git/pool-pane guardrails fail closed.",
            )
    return None


def _native_reader_model(payload: Mapping[str, Any], *, harness: str) -> str | None:
    """Return the worker model when a tool call spawns a cheap native reader, else None."""
    op = normalize_tool_call(payload, harness=harness)
    if op.kind != "subagent_spawn" or not isinstance(op.raw_args, Mapping):
        return None
    agy = op.raw_name == "invoke_subagent"
    kind, model = (str(op.raw_args.get(key) or "").strip()
                   for key in (("TypeName", "Model") if agy else ("subagent_type", "model")))
    if agy:
        cheap = kind.lower() == "research" and model.lower() in ("flash_lite", "flash")
    else:
        cheap = kind.lower() == "explore" and "haiku" in model.lower()
    return model if cheap else None


def _record_shunt_row(db_path: Path | None, **row: Any) -> None:
    """Record best-effort telemetry; never create a missing database or wait on a busy writer."""
    try:
        database = Path(db_path) if db_path is not None else default_db_path()
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=0)
        try:
            record_shunt_event(connection, **row)
        finally:
            connection.close()
    except Exception:
        pass


_AGY_ERROR_REASONS = ("ERROR", "FAILED", "CRASH", "TIMEOUT")
_AGY_CANCEL_REASONS = ("USER_CANCELED", "CANCELED", "CANCELLED", "INTERRUPTED")


def _run_executor_lifecycle(
    normalized: str, payload: Mapping[str, Any], *, env: Mapping[str, str], db_path: Path | None,
    harness: str = "claude",
) -> None:
    """Record an executor stop/session-end/notification; never raises."""
    try:
        from . import hooks

        hook_payload = dict(payload)
        if harness == "agy" and normalized == "stop":
            # Antigravity Stop carries its own idle/termination semantics; a bare
            # Stop would otherwise be read as a clean finish (ready_to_merge).
            if hook_payload.get("fullyIdle") is False:
                return
            reason = str(hook_payload.get("terminationReason") or "").upper()
            if reason in _AGY_CANCEL_REASONS:
                return
            if reason in _AGY_ERROR_REASONS:
                hook_payload["hook_event_name"] = "SessionEnd"
                hook_payload["reason"] = "error"
        if not hook_payload.get("hook_event_name"):
            hook_payload["hook_event_name"] = _EXECUTOR_LIFECYCLE_EVENTS[normalized]
        hooks.process_hook_stdin(json.dumps(hook_payload), env=env, db_path=db_path)
    except Exception:
        pass


def _handle_event(
    normalized: str,
    payload: Mapping[str, Any],
    *,
    harness: str,
    env: Mapping[str, str],
    effective_cwd: str,
    identity: SessionIdentity,
    cfg: Any,
    profile: WorkspaceProfile | None,
    min_lines: int,
    enabled: bool,
    db_path: Path | None,
    exclude_paths: Sequence[str],
    state_dir: Path | None,
    threshold_pct: int,
    hard_cap_pct: int,
    max_leeway_sec: float,
    spawn_clear: bool,
    pitloop_bin: str | None,
    now_epoch: float | None,
    config_path: Path | None,
    override_path: Path | None,
    is_pre_invocation: bool = False,
) -> dict[str, Any]:
    if normalized == "pre-tool":
        # Guardrails run first and apply to every role, including executors.
        guarded = _guardrail_response(payload, cfg=cfg, harness=harness, effective_cwd=effective_cwd)
        if guarded is not None:
            return guarded
        if harness_hooks._is_excluded_cwd(identity.launch_cwd, exclude_paths, env):
            return {}
        if identity.role != "planner":
            return {}
        planner_pane = (env.get("HERDR_PANE_ID") or "").strip()
        if planner_pane:
            # The planner is running tools again, so any pending input alert is stale.
            _clear_planner_wait_for_pane(planner_pane, env=env, db_path=db_path)
        shunt_on = enabled and (cfg is None or cfg.shunt_enabled)
        # A subagent shares its parent's session id. Leave its reads untracked, or the
        # worker that a denial recommends would be refused the same file.
        session_id = "" if payload.get("agent_id") else harness_hooks._extract_session_id(payload)
        shunt_state_dir = None
        if session_id:
            shunt_state_dir = Path(state_dir) if state_dir is not None else harness_hooks.default_rollover_state_dir()
            if min_lines == 400 and cfg is not None:
                min_lines = cfg.shunt_min_lines
            worker_model = _native_reader_model(payload, harness=harness) if shunt_on else None
            if worker_model is not None:
                pending = consume_pending_shunt_redirect(session_id, shunt_state_dir)
                if pending is not None:
                    _record_shunt_row(
                        db_path, action="native_subagent_redirect", worker_model=worker_model,
                        tool_name=normalize_tool_call(payload, harness=harness).raw_name, **pending,
                    )
                return {}
        decision = evaluate_pre_tool_use(
            payload, min_lines=min_lines, enabled=shunt_on,
            cwd=Path(effective_cwd), harness=harness,
            session_id=session_id or None, state_dir=shunt_state_dir,
        )
        if decision.action != "block_redirect":
            return {}
        _record_shunt_row(
            db_path, action=decision.action, tool_name=decision.tool_name,
            file_path=decision.file_path, line_count=decision.line_count,
        )
        return format_shunt_denial(decision, harness, min_lines=min_lines)
    if identity.role == "delegate":
        return {}
    if normalized in ("notification", "session-end", "stop", "user-prompt-submit"):
        planner_pane = _planner_pane_id(identity, env)
        if planner_pane:
            if normalized == "stop":
                stop_reason = _planner_stop_wait_reason(payload)
                if stop_reason:
                    _record_planner_wait(
                        payload, pane_id=planner_pane, harness=harness, env=env,
                        effective_cwd=identity.launch_cwd, db_path=db_path, now_epoch=now_epoch,
                        reason=stop_reason,
                    )
                else:
                    _clear_planner_wait_for_pane(planner_pane, env=env, db_path=db_path)
                try:
                    from .hooks import flush_pending_planner_pings
                    flush_pending_planner_pings(
                        planner_pane,
                        session=(env.get("HERDR_SESSION") or "").strip(),
                        env=env,
                        assume_idle=True,
                        now_epoch=now_epoch,
                    )
                except Exception:
                    pass
            elif normalized == "notification":
                _record_planner_wait(
                    payload, pane_id=planner_pane, harness=harness, env=env,
                    effective_cwd=identity.launch_cwd, db_path=db_path, now_epoch=now_epoch,
                )
            else:
                _clear_planner_wait_for_pane(planner_pane, env=env, db_path=db_path)
    if normalized in _EXECUTOR_LIFECYCLE_EVENTS and (env.get("OCX_ROLE") or "").strip().lower() == "executor":
        # Executors report lifecycle through the same entry and never trigger planner rollover.
        _run_executor_lifecycle(normalized, payload, env=env, db_path=db_path, harness=harness)
        return {}
    footer_on = _git_prompt_footer_enabled(cfg)
    if footer_on and normalized == "user-prompt-submit" and harness in ("claude", "codex"):
        footer = _build_git_prompt_footer(Path(effective_cwd))
        if footer:
            return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": footer}}
    git_footer = None
    if footer_on and harness == "agy" and is_pre_invocation:
        git_footer = _build_git_prompt_footer(Path(effective_cwd))
    if normalized in harness_hooks.SUPPORTED_ROLLOVER_EVENTS:
        if cfg is not None and not cfg.hooks.rollover_enabled:
            return _append_git_footer({}, git_footer)
        rollover_spec = getattr(cfg, "rollover", None) if cfg is not None else None
        extra: dict[str, Any] = {}
        if rollover_spec is not None:
            if threshold_pct == DEFAULT_THRESHOLD_PCT:
                threshold_pct = int(getattr(rollover_spec, "threshold_pct", threshold_pct))
            files = tuple(getattr(rollover_spec, "extra_context_files", ()) or ())
            if files:
                extra["extra_context_files"] = files
            prefixes = tuple(getattr(rollover_spec, "ctx_file_prefixes", ()) or ())
            if prefixes:
                extra["ctx_file_prefixes"] = prefixes
            hdirs = tuple(getattr(rollover_spec, "handoff_dirs", ()) or ())
            if hdirs:
                extra["handoff_dirs"] = hdirs
            window_tokens = int(getattr(rollover_spec, "context_window_tokens", 0) or 0)
            if window_tokens > 0:
                extra["context_window_tokens"] = window_tokens
            max_tokens = int(getattr(rollover_spec, "max_context_tokens", 0) or 0)
            if max_tokens > 0:
                extra["max_context_tokens"] = max_tokens
        reminder = ""
        if normalized == "session-start":
            # Reserve the reminder's exact length first so the combined output stays under the cap.
            try:
                reminder = _compute_override_reminder(
                    identity=identity, exclude_paths=exclude_paths, env=env,
                    config_path=config_path, override_path=override_path, now_epoch=now_epoch,
                    profile_name=profile.name if profile is not None else None,
                )
            except Exception:
                reminder = ""
            if reminder:
                extra["max_session_start_chars"] = _rollover_budget_after_reminder(harness, reminder)
            if git_footer:
                # Reserve the footer too: override + handoff + footer stay under one cap.
                budget = extra.get("max_session_start_chars", harness_hooks._SESSION_START_MAX_CHARS)
                extra["max_session_start_chars"] = max(budget - len(git_footer), 1)
        response = harness_hooks.handle_rollover_event(
            harness, normalized, payload, env=env,
            exclude_paths=exclude_paths, state_dir=state_dir,
            threshold_pct=threshold_pct, hard_cap_pct=hard_cap_pct,
            max_leeway_sec=max_leeway_sec, spawn_clear=spawn_clear,
            pitloop_bin=pitloop_bin, now_epoch=now_epoch, **extra,
        )
        if reminder and isinstance(response, dict):
            try:
                response = _apply_override_reminder(harness, response, reminder)
            except Exception:
                pass
        if git_footer and isinstance(response, dict):
            response = _append_git_footer(response, git_footer)
        return response
    return {}
