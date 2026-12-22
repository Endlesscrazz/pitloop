"""Idempotent, opt-in harness hooks and MCP setup using only the standard library."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timezone
import copy
import json
from pathlib import Path
import re
import shlex
import shutil
import tomllib
from typing import Any

from .harness_hooks import _atomic_write_text, _managed_command
from .harness_contract import HARNESS_CONTRACTS, unified_pre_tool_matcher

_MCP_START = "# managed-by:pitloop-mcp:start"
_MCP_END = "# managed-by:pitloop-mcp:end"
_HARNESSES = ("claude", "agy", "codex")
_EVENTS = {"PreToolUse": "pre-tool", "Stop": "stop", "SessionStart": "session-start",
           "PreInvocation": "pre-invocation", "SubagentStart": "subagent-start",
           "SubagentStop": "subagent-stop", "SessionEnd": "session-end",
           "Notification": "notification", "UserPromptSubmit": "user-prompt-submit"}
_UNIFIED_MATCHERS = {harness: unified_pre_tool_matcher(harness) for harness in _HARNESSES}


def _clean_entries(entries: list[Any], pitloop_bin: str) -> list[Any]:
    cleaned = []
    for entry in entries:
        if isinstance(entry, dict):
            if _managed_command(entry.get("command"), pitloop_bin):
                continue
            if isinstance(entry.get("hooks"), list):
                nested = _clean_entries(entry["hooks"], pitloop_bin)
                if entry["hooks"] and not nested:
                    continue
                entry["hooks"] = nested
        cleaned.append(entry)
    return cleaned


def _hooks(document: dict[str, Any], harness: str, pitloop_bin: str,
           uninstall: bool, exclude_paths: Sequence[str], min_lines: int,
           unified: bool = True) -> dict[str, Any]:
    updated = copy.deepcopy(document)
    previous = updated.get("pitloop" if harness == "agy" else "hooks", {})
    coverage: dict[str, list[str]] = {}
    if isinstance(previous, dict):
        for event, entries in previous.items():
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict) and (
                        _managed_command(entry.get("command"), pitloop_bin)
                        or any(_managed_command(h.get("command"), pitloop_bin)
                               for h in entry.get("hooks", []) if isinstance(h, dict))
                    ):
                        coverage.setdefault(event, []).extend(str(entry.get("matcher") or "").split("|"))
    if harness == "agy":
        updated.pop("pitloop-rollover", None)
        updated.pop("pitloop", None)
        if uninstall:
            return updated
        hooks: dict[str, Any] = {"enabled": True}
        updated["pitloop"] = hooks
        events = HARNESS_CONTRACTS[harness].supported_events
    else:
        hooks = updated.get("hooks", {})
        if not isinstance(hooks, dict):
            raise ValueError("Expected hooks to be an object")
        # Filter individual commands so mixed user/Pitloop groups keep user hooks.
        for event, entries in list(hooks.items()):
            if isinstance(entries, list):
                cleaned = _clean_entries(entries, pitloop_bin)
                if cleaned or not entries:
                    hooks[event] = cleaned
                else:
                    del hooks[event]
        if uninstall:
            if not hooks:
                updated.pop("hooks", None)
            return updated
        updated["hooks"] = hooks
        events = HARNESS_CONTRACTS[harness].supported_events
        if harness == "claude" and not unified:
            events = tuple(e for e in events if e not in ("SessionEnd", "Notification"))
    contract = HARNESS_CONTRACTS[harness]
    default_tools = (contract.shell_tools + contract.read_tools if harness == "codex"
                     else contract.read_tools + contract.shell_tools)
    effective_unified = unified or set(_UNIFIED_MATCHERS[harness].split("|")).issubset(
        coverage.get("PreToolUse", ())
    )
    matcher = _UNIFIED_MATCHERS[harness] if effective_unified else "|".join(default_tools)
    events = tuple(dict.fromkeys((*events, *(e for e in coverage if e in _EVENTS))))
    for event in events:
        words = [pitloop_bin, "hook", "--event", _EVENTS[event], "--harness", harness]
        if event == "PreToolUse":
            words += ["--min-lines", str(min_lines)]
        for path in exclude_paths:
            words += ["--exclude-path", str(path)]
        command = {"type": "command", "command": shlex.join(words) + " || true", "timeout": 10}
        # Antigravity PreToolUse/PostToolUse use grouped {matcher, hooks}; Stop/SessionStart/PreInvocation are flat.
        if harness == "agy" and event != "PreToolUse":
            entry: dict[str, Any] = command
        else:
            entry = {"matcher": "|".join(dict.fromkeys((*matcher.split("|"),
                     *(m for m in coverage.get(event, []) if m)))) if event == "PreToolUse" else "", "hooks": [command]}
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            raise ValueError(f"Expected {event} hooks to be a list")
        entries.append(entry)
    return updated


def _codex_mcp(raw: str, pitloop_bin: str, uninstall: bool) -> str:
    # The managed block includes its separator so uninstall restores original bytes.
    pattern = re.compile(r"(?:\n\n)?^" + re.escape(_MCP_START) + r"\n.*?^"
                         + re.escape(_MCP_END) + r"\n?", re.MULTILINE | re.DOTALL)
    if raw.count(_MCP_START) != raw.count(_MCP_END) or raw.count(_MCP_START) > 1:
        raise ValueError("Invalid Pitloop MCP fence in Codex config")
    if len(list(pattern.finditer(raw))) != raw.count(_MCP_START):
        raise ValueError("Invalid Pitloop MCP fence in Codex config")
    stripped = pattern.sub("", raw)
    if uninstall:
        return stripped
    # Never append a duplicate unmanaged TOML table or inline mcp_servers.pitloop entry.
    if stripped.strip():
        try:
            parsed = tomllib.loads(stripped)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"Invalid Codex TOML config: {exc}") from exc
        servers = parsed.get("mcp_servers")
        if isinstance(servers, dict) and "pitloop" in servers:
            raise ValueError("Unmanaged mcp_servers.pitloop table in Codex config")
    block = (f'{_MCP_START}\n[mcp_servers.pitloop]\n'
             f'command = {json.dumps(pitloop_bin, ensure_ascii=False)}\nargs = ["mcp"]\n'
             f'startup_timeout_sec = 20\ntool_timeout_sec = 120\n{_MCP_END}\n')
    return stripped + ("\n\n" if stripped else "") + block


def setup_harnesses(*, home_dir: Path | None = None, pitloop_bin: str = "pitloop",
                    harnesses: Sequence[str] | None = None, apply: bool = False,
                    uninstall: bool = False, with_hooks: bool = True, with_mcp: bool = True,
                    exclude_paths: Sequence[str] = (), min_lines: int = 400,
                    which_fn: Callable[[str], str | None] = shutil.which,
                    unified: bool = True) -> dict[str, Any]:
    """Plan all edits before writing; report an action for every selected target."""
    home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
    selected = list(dict.fromkeys(h.strip().lower() for h in harnesses)) if harnesses else [
        h for h in _HARNESSES if which_fn(h) is not None]
    if not selected:
        selected = list(_HARNESSES)
    if any(h not in _HARNESSES for h in selected):
        raise ValueError(f"Unsupported harnesses: {selected}")
    hook_paths = {"claude": ".claude/settings.json", "agy": ".gemini/config/hooks.json",
                  "codex": ".codex/hooks.json"}
    mcp_paths = {"claude": ".claude.json", "agy": ".gemini/config/mcp_config.json",
                 "codex": ".codex/config.toml"}
    plans = []
    for harness in selected:
        for kind, enabled, paths in (("hooks", with_hooks, hook_paths), ("mcp", with_mcp, mcp_paths)):
            if not enabled:
                continue
            target = home / paths[harness]
            exists = target.is_file()
            raw = ""
            if exists:
                with target.open(encoding="utf-8", newline="") as source:
                    raw = source.read()
            if kind == "mcp" and harness == "codex":
                rendered = _codex_mcp(raw, pitloop_bin, uninstall)
                changed = rendered != raw
            else:
                document = json.loads(raw) if raw.strip() else {}
                if not isinstance(document, dict):
                    raise ValueError(f"Expected JSON object in {target}")
                updated = copy.deepcopy(document)
                if kind == "hooks":
                    updated = _hooks(document, harness, pitloop_bin, uninstall, exclude_paths, min_lines, unified)
                else:
                    servers = updated.get("mcpServers", {})
                    if not isinstance(servers, dict):
                        raise ValueError(f"Expected mcpServers object in {target}")
                    if uninstall:
                        servers.pop("pitloop", None)
                        if not servers:
                            updated.pop("mcpServers", None)
                    else:
                        servers["pitloop"] = {"type": "stdio", "command": pitloop_bin, "args": ["mcp"]}
                        updated["mcpServers"] = servers
                changed = document != updated
                rendered = json.dumps(updated, indent=2, ensure_ascii=False) + "\n"
            plans.append((target, rendered, {"harness": harness, "kind": kind, "path": str(target),
                          "existed_before": exists, "changed": changed, "applied": bool(apply and changed),
                          "mode": "uninstall" if uninstall else "install", "backup_path": None}))
    for target, rendered, action in plans:
        if apply and action["changed"]:
            if action["existed_before"]:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                backup = target.with_name(f"{target.name}.pre-pitloop-{stamp}")
                shutil.copy2(target, backup)
                action["backup_path"] = str(backup)
            _atomic_write_text(target, rendered)
    return {"dry_run": not apply, "uninstall": uninstall, "harnesses": selected,
            "actions": [action for _, _, action in plans]}
