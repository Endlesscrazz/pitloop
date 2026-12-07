"""Fail-open runtime hook routing for all supported harnesses."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import sqlite3
from typing import Any

from . import harness_hooks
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
            return resolved_harness, harness_hooks.handle_rollover_event(
                resolved_harness, normalized, payload, env=eff_env,
                exclude_paths=exclude_paths, state_dir=state_dir,
                threshold_pct=threshold_pct, hard_cap_pct=hard_cap_pct,
                max_leeway_sec=max_leeway_sec, spawn_clear=spawn_clear,
                pitloop_bin=pitloop_bin, now_epoch=now_epoch,
            )
    except Exception:
        pass
    return resolved_harness, {}
