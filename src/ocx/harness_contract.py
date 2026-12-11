"""Canonical vendor tool names, payload normalization, and native capabilities."""
from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import json
import re
import shlex
from typing import Any, Literal
import warnings


def _unique(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


@dataclass(frozen=True)
class HarnessContract:
    name: str
    read_tools: tuple[str, ...]
    write_tools: tuple[str, ...]
    shell_tools: tuple[str, ...]
    code_exec_tools: tuple[str, ...]
    message_tools: tuple[str, ...]
    subagent_tools: tuple[str, ...]
    supported_events: tuple[str, ...]

    @property
    def unified_pre_tool_tools(self) -> tuple[str, ...]:
        return _unique(self.read_tools + self.shell_tools + self.code_exec_tools + self.write_tools
                       + self.message_tools + self.subagent_tools)

    @property
    def required_shell_tools(self) -> tuple[str, ...]:
        return _unique(self.shell_tools + self.code_exec_tools)

    @property
    def required_write_tools(self) -> tuple[str, ...]:
        return self.write_tools


HARNESS_CONTRACTS = {
    "claude": HarnessContract("claude", ("Read",), ("Write", "Edit", "MultiEdit"), ("Bash",), (),
        ("SendMessage",), ("Agent", "Task"), ("PreToolUse", "Stop", "SessionStart", "SubagentStart",
        "SubagentStop", "SessionEnd", "Notification", "UserPromptSubmit")),
    "codex": HarnessContract("codex", ("Read",), ("Write", "Edit", "MultiEdit", "apply_patch"),
        ("Bash", "shell", "exec_command"), ("exec",), (), (), ("PreToolUse", "Stop", "SessionStart")),
    "agy": HarnessContract("agy", ("read_file", "view_file"), ("write_file", "edit_file", "write_to_file",
        "replace_file_content", "multi_replace_file_content"), ("run_command",), (), ("send_message",),
        ("invoke_subagent",), ("PreToolUse", "Stop", "SessionStart", "PreInvocation")),
    "gemini": HarnessContract("gemini", ("read_file",), ("write_file", "replace"),
        ("run_shell_command",), (), (), (), ("BeforeTool", "AfterAgent", "SessionStart")),
}

CODEX_ONLY_TOOL_NAMES = frozenset(HARNESS_CONTRACTS["codex"].unified_pre_tool_tools).difference(
    tool for name, contract in HARNESS_CONTRACTS.items() if name != "codex"
    for tool in contract.unified_pre_tool_tools
)


def tool_basename(name: Any) -> str:
    """Strip a namespace from valid tool names; ignore malformed names."""
    return name.rsplit(".", 1)[-1] if isinstance(name, str) else ""


@dataclass(frozen=True)
class NormalizedToolCall:
    harness: str
    raw_name: str
    kind: Literal["file_read", "file_write", "shell_exec", "code_exec", "peer_message", "subagent_spawn", "other"]
    paths: tuple[str, ...]
    command: str
    nested_commands: tuple[str, ...]
    nested_paths: tuple[str, ...]
    read_bounded: bool
    raw_args: Any


_PATH_KEYS = ("AbsolutePath", "Path", "file_path", "path", "target_file", "TargetFile")
_PATCH_PATH = re.compile(r"^\*\*\* (?:(?:Update|Add|Delete) File: |Move to: )(.+)$", re.M)
_JS_STRING = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`', re.S)


def _paths(args: Any) -> tuple[str, ...]:
    if isinstance(args, str):
        return tuple(_PATCH_PATH.findall(args))
    if not isinstance(args, Mapping):
        return ()
    paths = [args[k] for k in _PATH_KEYS if isinstance(args.get(k), str)]
    for key in ("edits", "files", "replacements"):
        items = args.get(key, ())
        if isinstance(items, list):
            for item in items:
                paths.extend(_paths(item))
    for key in ("patch", "input"):
        if isinstance(args.get(key), str):
            paths.extend(_PATCH_PATH.findall(args[key]))
    return _unique(paths)


def _js_text(literal: str) -> str:
    try:
        if literal.startswith('"'):
            return json.loads(literal)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.literal_eval(literal)
    except (ValueError, SyntaxError):
        return literal[1:-1].replace(r'\n', '\n').replace(r'\`', '`')


def normalize_tool_call(payload: Mapping[str, Any], *, harness: str | None = None) -> NormalizedToolCall:
    call = payload.get("toolCall")
    if isinstance(call, Mapping):
        name, args = call.get("name", ""), call.get("args", {})
        inferred = "agy"
    else:
        name = payload.get("tool_name", payload.get("name", ""))
        args = payload.get("tool_input", payload.get("input", payload.get("arguments", {})))
        inferred = "codex" if tool_basename(name) in CODEX_ONLY_TOOL_NAMES else "claude"
    name = tool_basename(name)
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            pass
    resolved = harness if harness and harness != "auto" else inferred
    kind = "other"
    # The registry owns names even when a caller uses a shared vendor alias.
    contracts = tuple(HARNESS_CONTRACTS.values())
    for category, attr in (("file_read", "read_tools"), ("file_write", "write_tools"),
                           ("shell_exec", "shell_tools"), ("code_exec", "code_exec_tools"),
                           ("peer_message", "message_tools"), ("subagent_spawn", "subagent_tools")):
        if any(name in getattr(c, attr) for c in contracts):
            kind = category
            break
    data = args if isinstance(args, Mapping) else {}
    command = ""
    nested_commands, nested_paths = (), ()
    if kind == "shell_exec":
        command = next((data[k] for k in ("command", "cmd", "CommandLine", "commandLine") if k in data), "")
        if isinstance(command, list):
            command = shlex.join(str(item) for item in command)
        command = str(command)
    elif kind == "code_exec":
        command = args if isinstance(args, str) else next(
            (data[k] for k in ("input", "code", "command", "cmd") if isinstance(data.get(k), str)), "")
        literals = [_js_text(m.group()) for m in _JS_STRING.finditer(command)]
        # Inspect string bodies and executable raw lines without interpreting JavaScript.
        nested_commands = _unique(literals + command.splitlines())
        targets = list(_paths(command))
        for literal in literals:
            targets.extend(_paths(literal))
        path_field = r"\b(?:" + "|".join(_PATH_KEYS) + r")[\"']?\s*:\s*("
        for match in re.finditer(path_field + _JS_STRING.pattern + r")", command):
            targets.append(_js_text(match.group(1)))
        targets.extend(re.findall(r'[^\s\'"`<>;,(){}]*\.env(?:\.[\w.-]+)?', command))
        nested_paths = _unique(targets)
    bounded = kind == "file_read" and any(data.get(k) is not None for k in
        ("offset", "limit", "StartLine", "EndLine", "ByteOffset"))
    return NormalizedToolCall(resolved, name, kind, _paths(args), command,
                              nested_commands, nested_paths, bounded, args)


def unified_pre_tool_matcher(harness: str) -> str:
    return "|".join(HARNESS_CONTRACTS[harness].unified_pre_tool_tools)


def required_shell_tools_map() -> dict[str, tuple[str, ...]]:
    return {name: c.required_shell_tools for name, c in HARNESS_CONTRACTS.items()}


def required_write_tools_map() -> dict[str, tuple[str, ...]]:
    return {name: c.required_write_tools for name, c in HARNESS_CONTRACTS.items()}


def harness_capability_matrix() -> dict[str, dict[str, Any]]:
    events = _unique(e for c in HARNESS_CONTRACTS.values() for e in c.supported_events)
    return {name: {"supported_events": c.supported_events,
                   "unsupported_events": tuple(e for e in events if e not in c.supported_events)}
            for name, c in HARNESS_CONTRACTS.items()}
