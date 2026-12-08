"""Fail-open runtime hook routing for all supported harnesses."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
from typing import Any

from . import harness_hooks
from .active_override import load_active_override
from .rollover import DEFAULT_HARD_CAP_PCT, DEFAULT_MAX_LEEWAY_SEC, DEFAULT_THRESHOLD_PCT
from .schema import default_db_path
from .shunt import evaluate_pre_tool_use, format_shunt_denial, record_shunt_event


def detect_harness_from_payload(payload: Mapping[str, Any], explicit: str | None = None) -> str:
    """Prefer an explicit harness, then inspect native payload markers."""
    if isinstance(explicit, str) and explicit.strip() and explicit.strip().lower() != "auto":
        return explicit.strip().lower()
    if isinstance(payload, Mapping):
        if any(key in payload for key in (
            "toolCall", "conversationId", "workspacePaths", "fullyIdle", "terminationReason",
        )):
            return "agy"
        if "turn-id" in payload or payload.get("client") == "codex" or payload.get("tool_name") == "shell":
            return "codex"
    return "claude"


def _override_reminder(
    harness: str,
    response: dict[str, Any],
    *,
    cwd: str,
    exclude_paths: Sequence[str],
    env: Mapping[str, str],
    config_path: Path | None,
    override_path: Path | None,
    now_epoch: float | None,
) -> dict[str, Any]:
    """Add a one-line active-override reminder to a SessionStart response."""
    if harness_hooks._is_excluded_cwd(cwd, exclude_paths, env) or harness_hooks._is_executor_session(cwd, env):
        return response
    try:
        from .config import load_config

        cfg_excludes = load_config(config_path).override.exclude_paths
    except Exception:
        cfg_excludes = ()
    now = datetime.fromtimestamp(now_epoch, timezone.utc) if now_epoch is not None else None
    override = load_active_override(override_path, now=now, for_path=cwd, exclude_paths=cfg_excludes)
    if override is None:
        return response
    reminder = (
        f"Pitloop override active: {override.summary()} "
        f"(expires {override.expiry_text()}; clear with pitloop use --reset)"
    )
    if harness == "agy":
        steps = list(response.get("injectSteps") or []) if isinstance(response, dict) else []
        steps.insert(0, {"systemMessage": {"systemMessage": reminder}})
        return {**response, "injectSteps": steps}
    specific = dict(response.get("hookSpecificOutput") or {}) if isinstance(response, dict) else {}
    existing = specific.get("additionalContext")
    specific["hookEventName"] = specific.get("hookEventName") or "SessionStart"
    specific["additionalContext"] = f"{reminder}\n\n{existing}" if isinstance(existing, str) and existing else reminder
    return {**response, "hookSpecificOutput": specific}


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
    """Return the resolved harness and its native response; errors allow the tool."""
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
        }.get(normalized, normalized)
        eff_env = os.environ if env is None else env
        if normalized == "pre-tool":
            effective_cwd = str(cwd) if cwd is not None else harness_hooks._extract_cwd(payload, eff_env)
            if harness_hooks._is_excluded_cwd(effective_cwd, exclude_paths, eff_env):
                return resolved_harness, {}
            if harness_hooks._is_executor_session(effective_cwd, eff_env):
                return resolved_harness, {}
            decision = evaluate_pre_tool_use(
                payload, min_lines=min_lines, enabled=enabled,
                cwd=Path(effective_cwd), harness=resolved_harness,
            )
            if decision.action != "block_redirect":
                return resolved_harness, {}
            # Do not create a missing database or delay the hook on a busy writer.
            try:
                database = Path(db_path) if db_path is not None else default_db_path()
                connection = sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=0)
                try:
                    record_shunt_event(
                        connection, action=decision.action, tool_name=decision.tool_name,
                        file_path=decision.file_path, line_count=decision.line_count,
                    )
                finally:
                    connection.close()
            except Exception:
                pass
            return resolved_harness, format_shunt_denial(decision, resolved_harness)
        if normalized == "pre-invocation":
            normalized = "session-start"
        if normalized in harness_hooks.SUPPORTED_ROLLOVER_EVENTS:
            response = harness_hooks.handle_rollover_event(
                resolved_harness, normalized, payload, env=eff_env,
                exclude_paths=exclude_paths, state_dir=state_dir,
                threshold_pct=threshold_pct, hard_cap_pct=hard_cap_pct,
                max_leeway_sec=max_leeway_sec, spawn_clear=spawn_clear,
                pitloop_bin=pitloop_bin, now_epoch=now_epoch,
            )
            if normalized == "session-start" and isinstance(response, dict):
                try:
                    response = _override_reminder(
                        resolved_harness, response,
                        cwd=str(cwd) if cwd is not None else harness_hooks._extract_cwd(payload, eff_env),
                        exclude_paths=exclude_paths, env=eff_env,
                        config_path=config_path, override_path=override_path, now_epoch=now_epoch,
                    )
                except Exception:
                    pass
            return resolved_harness, response
    except Exception:
        pass
    return resolved_harness, {}
