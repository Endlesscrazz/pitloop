"""Idempotent compiler from a canonical agents directory into harness configs.

The canonical directory is opt-in: pass it, or set `[skills].canonical_dir` in workflow.toml.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import tempfile
import tomllib
from typing import Any

from .harness_contract import HARNESS_CONTRACTS, required_shell_tools_map, required_write_tools_map

SUPPORTED_SYNC_HARNESSES = tuple(HARNESS_CONTRACTS)
REQUIRED_SHELL_TOOLS = required_shell_tools_map()
REQUIRED_WRITE_TOOLS = required_write_tools_map()
HARNESS_SPECIFIC_SKILL_EXCLUDES = frozenset({
    "ocx-mod",
    "retro-workspace",
    "synced",
    "claude-design-skill",
})


def _has_import_ref(existing_md: str, target: Path, home: Path, *, markdown_link: bool = False) -> bool:
    """Return True when `existing_md` already imports `target` (absolute or tilde form)."""
    candidates = [str(target)]
    try:
        rel = target.relative_to(home)
    except ValueError:
        pass
    else:
        candidates.append(f"~/{rel.as_posix()}")
    if markdown_link:
        return any(f"]({cand})" in existing_md for cand in candidates)
    lines = {line.strip() for line in existing_md.splitlines()}
    return any(f"@{cand}" in lines for cand in candidates)


_GEMINI_HOOK_SCRIPT = '''#!/usr/bin/env python3
"""Bridge stock Gemini CLI hooks to canonical guardrails and OCX events."""
import argparse
import json
import os
import socket
import subprocess
import sys


def fail_closed(reason):
    print(json.dumps({"decision": "deny", "reason": reason}))
    print(reason, file=sys.stderr)
    return 2


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--guardrail")
    parser.add_argument("--event", choices=("Stop", "Notification", "SessionEnd"))
    parser.add_argument("--ocx", default="pitloop")  # flag name kept for v1.6 compatibility
    args = parser.parse_args()
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("Expected an object")
    except (ValueError, OSError) as error:
        if args.guardrail:
            return fail_closed(f"Invalid guardrail stdin JSON: {error}")
        payload = {}
    if args.guardrail:
        if not os.path.isfile(args.guardrail):
            return fail_closed(f"Guardrail script is missing: {args.guardrail}")
        normalized = dict(payload)
        tool = payload.get("tool_name")
        tool_input = payload.get("tool_input", {})
        if not isinstance(tool_input, dict):
            return fail_closed("Guardrail tool_input must be an object")
        if tool == "run_shell_command":
            command = tool_input.get("command") or tool_input.get("CommandLine") or tool_input.get("cmd") or ""
            normalized["toolCall"] = {"name": "run_command", "args": {"CommandLine": command}}
        elif tool in ("write_file", "replace"):
            path = next((tool_input[key] for key in
                ("file_path", "path", "TargetFile", "FilePath", "AbsolutePath") if tool_input.get(key)), "")
            normalized["toolCall"] = {"name": "write_file", "args": {"TargetFile": path, "file_path": path}}
        try:
            proc = subprocess.run([sys.executable, args.guardrail, "--harness", "agy"],
                input=json.dumps(normalized), capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as error:
            return fail_closed(f"Guardrail execution failed: {error}")
        if proc.returncode not in (0, 2):
            return fail_closed(proc.stderr.strip() or f"Guardrail exited with code {proc.returncode}")
        if proc.returncode == 2:
            print(json.dumps({"decision": "deny", "reason": proc.stderr.strip() or proc.stdout.strip() or "Blocked by guardrail"}))
            return 0
        try:
            result = json.loads(proc.stdout)
            if not isinstance(result, dict):
                return fail_closed("Guardrail stdout JSON must be an object")
        except ValueError as error:
            return fail_closed(f"Invalid guardrail stdout JSON: {error}")
        result.setdefault("decision", "allow")
        if result["decision"] == "block":
            result["decision"] = "deny"
        print(json.dumps(result))
        return 0
    if os.environ.get("HERDR_ENV") == "1" and os.environ.get("HERDR_SOCKET_PATH") and os.environ.get("HERDR_PANE_ID"):
        status = "blocked" if args.event == "Notification" else "idle"
        request = {"jsonrpc": "2.0", "id": 1, "method": "pane.report_agent_session",
            "params": {"pane_id": os.environ["HERDR_PANE_ID"], "source": "ocx-gemini-hook",
                "agent": "gemini", "state": status}}
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(0.5)
                client.connect(os.environ["HERDR_SOCKET_PATH"])
                client.sendall((json.dumps(request) + "\\n").encode())
        except OSError:
            pass
    if args.event and os.environ.get("OCX_ROLE", "").lower() == "executor":
        normalized = dict(payload)
        normalized["hook_event_name"] = args.event
        if str(normalized.get("notification_type", "")).lower() == "toolpermission":
            normalized["notification_type"] = "permission_prompt"
        try:
            subprocess.run([args.ocx, "hook-event"], input=json.dumps(normalized),
                capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
    print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


@dataclass(frozen=True)
class _PlannedMutation:
    operation: str
    harness: str
    target: Path
    kind: str
    changed: bool
    content: str = ""
    source: Path | None = None
    needs_backup: bool = False


def compile_mcp_entry_for_harness(harness: str, spec: Mapping[str, Any]) -> dict[str, Any]:
    """Translate canonical HTTP authentication into the harness's header format."""
    is_http = spec.get("type") in ("http", "sse") or (bool(spec.get("url") or spec.get("httpUrl")) and not spec.get("command"))
    if harness in ("claude", "agy", "gemini") and is_http:
        entry = {
            k: v for k, v in spec.items()
            if k not in ("bearer_token_env_var", "http_headers", "env_http_headers")
        }
        hdrs = {
            str(k): str(v)
            for k, v in (spec.get("headers") if "headers" in spec else (spec.get("http_headers") or {})).items()
        }
        if isinstance(spec.get("env_http_headers"), Mapping):
            for ek, ev in (spec.get("env_http_headers") or {}).items():
                if str(ev).strip() and str(ek) not in hdrs:
                    hdrs[str(ek)] = f"${{{str(ev).strip()}}}"
        bvar = spec.get("bearer_token_env_var")
        if isinstance(bvar, str) and bvar.strip() and "Authorization" not in hdrs:
            hdrs["Authorization"] = f"Bearer ${{{bvar.strip()}}}"
        if harness == "gemini":
            for key in ("url", "httpUrl", "type"):
                entry.pop(key, None)
            if spec.get("type") == "sse":
                entry["url"] = str(spec.get("url") or spec.get("httpUrl"))
                entry["type"] = "sse"
            else:
                entry["httpUrl"] = str(spec.get("httpUrl") or spec.get("url"))
        else:
            entry["url"] = str(spec.get("url") or spec.get("httpUrl"))
            entry.pop("httpUrl", None)
            if spec.get("httpUrl"):
                entry.setdefault("type", "http")
        if hdrs or any(k in spec for k in ("headers", "http_headers", "env_http_headers")):
            entry["headers"] = hdrs
        return entry
    return dict(spec)


def _validate_hook_events(hooks: Mapping[str, Any], path: Path) -> None:
    for event in ("PreToolUse", "Stop", "Notification", "SessionEnd"):
        if event in hooks and not isinstance(hooks[event], list):
            raise ValueError(f"Expected {event} array in {path}")


def _load_mcp_json_dict_strict(path: Path) -> dict[str, Any]:
    doc = _load_json_dict_strict(path)
    if "mcpServers" in doc and not isinstance(doc["mcpServers"], dict):
        raise ValueError(f"Expected mcpServers object in {path}")
    return doc


def list_canonical_skill_dirs(canonical_dir: Path) -> list[Path]:
    """List portable canonical skills, excluding hidden and harness-specific entries."""
    skills_dir = canonical_dir / "skills"
    if not skills_dir.is_dir():
        return []
    return [
        entry for entry in sorted(skills_dir.iterdir())
        if entry.is_dir() and not entry.name.startswith(".")
        and entry.name not in HARNESS_SPECIFIC_SKILL_EXCLUDES
    ]


def skill_dir_matches_canonical(dst: Path, canonical_src: Path) -> bool:
    """Check that a skill links to canonical content or has an identical file tree."""
    try:
        if dst.is_symlink():
            return dst.is_dir() and dst.resolve() == canonical_src.resolve()
        if not dst.is_dir():
            return False

        def file_tree(root: Path) -> dict[Path, tuple[bool, bytes]]:
            return {
                p.relative_to(root): (p.is_symlink(), p.read_bytes() if p.is_file() else b"")
                for p in sorted(root.rglob("*")) if p.is_file() or p.is_symlink()
            }

        return file_tree(dst) == file_tree(canonical_src)
    except OSError:
        return False


def _atomic_write_text(target: Path, content: str, *, backup_dir: Path | None = None, dry_run: bool = False) -> bool:
    existing = target.read_text(encoding="utf-8") if (target.is_file() and not target.is_symlink()) else None
    if existing == content:
        return False
    if dry_run:
        return True
    target.parent.mkdir(parents=True, exist_ok=True)
    if existing is not None and backup_dir is not None:
        backup_dir.mkdir(parents=True, exist_ok=True)
        rel_name = str(target).lstrip("/").replace("/", "__")
        shutil.copy2(target, backup_dir / rel_name)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent,
            prefix=f".{target.name}.", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return True


def _load_json_dict_strict(path: Path) -> dict[str, Any]:
    """Load an existing JSON object strictly; refuse to overwrite malformed or non-object files."""
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Refusing to overwrite malformed JSON configuration at {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Refusing to overwrite non-object JSON configuration at {path}")
    return data


def _try_load_json_dict(path: Path) -> tuple[dict[str, Any], bool]:
    if not path.is_file():
        return {}, True
    raw = path.read_text(encoding="utf-8", errors="replace")
    if not raw.strip():
        return {}, True
    try:
        data = json.loads(raw)
    except ValueError:
        return {}, False
    if not isinstance(data, dict):
        return {}, False
    return data, True


def _toml_key(name: str) -> str:
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name, ensure_ascii=False)


def _dump_toml_scalar(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, (list, tuple)):
        return "[" + ", ".join(_dump_toml_scalar(x) for x in val) + "]"
    if hasattr(val, "isoformat"):
        return val.isoformat()
    return json.dumps(str(val), ensure_ascii=False)


def _dump_toml_table(
    table: Mapping[str, Any],
    path: tuple[str, ...] = (),
    *,
    emit_header: bool = True,
) -> list[str]:
    lines: list[str] = []
    scalars: list[tuple[str, Any]] = []
    subtables: list[tuple[str, Mapping[str, Any]]] = []
    aot_items: list[tuple[str, list[Mapping[str, Any]]]] = []
    for k, v in table.items():
        if isinstance(v, Mapping):
            subtables.append((str(k), v))
        elif isinstance(v, list) and v and all(isinstance(x, Mapping) for x in v):
            aot_items.append((str(k), v))
        else:
            scalars.append((str(k), v))
    if emit_header and path and (scalars or not (subtables or aot_items)):
        hdr = ".".join(_toml_key(seg) for seg in path)
        lines.append(f"[{hdr}]")
    for k, v in scalars:
        lines.append(f"{_toml_key(k)} = {_dump_toml_scalar(v)}")
    if lines and (subtables or aot_items):
        lines.append("")
    for idx, (k, sub) in enumerate(subtables):
        lines.extend(_dump_toml_table(sub, (*path, k), emit_header=True))
        if idx < len(subtables) - 1 or aot_items:
            lines.append("")
    for idx, (k, arr) in enumerate(aot_items):
        elem_path = (*path, k)
        hdr = ".".join(_toml_key(seg) for seg in elem_path)
        for j, elem in enumerate(arr):
            lines.append(f"[[{hdr}]]")
            lines.extend(_dump_toml_table(elem, elem_path, emit_header=False))
            if j < len(arr) - 1 or idx < len(aot_items) - 1:
                lines.append("")
    return lines


def _canonical_to_codex_mcp_dict(spec: Mapping[str, Any]) -> dict[str, Any]:
    if spec.get("type") in ("http", "sse") or (bool(spec.get("url") or spec.get("httpUrl")) and not spec.get("command")):
        entry: dict[str, Any] = {"url": str(spec.get("url") or spec.get("httpUrl"))}
        if isinstance(spec.get("bearer_token_env_var"), str) and spec["bearer_token_env_var"].strip():
            entry["bearer_token_env_var"] = spec["bearer_token_env_var"].strip()
        raw_hdrs = spec.get("headers") if "headers" in spec else spec.get("http_headers")
        static_hdrs: dict[str, str] = {}
        raw_env_hdrs = spec.get("env_http_headers")
        env_hdrs = {str(k): str(v) for k, v in raw_env_hdrs.items()} if isinstance(raw_env_hdrs, Mapping) else {}
        for hk_raw, hv_raw in (raw_hdrs.items() if isinstance(raw_hdrs, Mapping) else ()):
            hk, hv = str(hk_raw), str(hv_raw)
            m_bearer = re.fullmatch(r"Bearer\s+\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))", hv.strip())
            m_env = re.fullmatch(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))", hv.strip())
            if hk.lower() == "authorization" and m_bearer:
                var_name = m_bearer.group(1) or m_bearer.group(2)
                entry.setdefault("bearer_token_env_var", var_name)
            elif m_env:
                env_hdrs[hk] = m_env.group(1) or m_env.group(2)
            else:
                if re.search(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}", hv):
                    raise ValueError(
                        f"Codex HTTP MCP header {hk!r} does not support partial env interpolation {hv!r}; "
                        "use Authorization: Bearer ${VAR} or full ${VAR}"
                    )
                static_hdrs[hk] = hv
        if static_hdrs:
            entry["http_headers"] = static_hdrs
        if env_hdrs:
            entry["env_http_headers"] = env_hdrs
        return entry
    entry = {
        "command": str(spec["command"]),
        "args": [str(a) for a in (spec.get("args") or [])],
        "startup_timeout_sec": int(spec.get("startup_timeout_sec", 20)),
        "tool_timeout_sec": int(spec.get("tool_timeout_sec", 60)),
    }
    env_map = spec.get("env")
    if isinstance(env_map, Mapping) and env_map:
        entry["env"] = {str(k): str(v) for k, v in env_map.items()}
    return entry


def _upsert_codex_toml_mcp_servers(raw_toml: str, canonical_mcp: Mapping[str, Mapping[str, Any]]) -> str:
    """Parse TOML into an AST dict, upsert canonical mcp_servers losslessly, and verify round-trip."""
    doc: dict[str, Any] = tomllib.loads(raw_toml) if raw_toml.strip() else {}
    mcp_table = doc.setdefault("mcp_servers", {})
    if not isinstance(mcp_table, dict):
        raise ValueError("Expected mcp_servers table in Codex config.toml")
    changed = False
    for srv_name, srv_spec in sorted(canonical_mcp.items()):
        desired = _canonical_to_codex_mcp_dict(srv_spec)
        if mcp_table.get(srv_name) != desired:
            mcp_table[srv_name] = desired
            changed = True
    if not changed and raw_toml.strip():
        return raw_toml
    rendered = "\n".join(_dump_toml_table(doc)).rstrip() + "\n"
    if tomllib.loads(rendered) != doc:
        raise ValueError("Lossless TOML serialization round-trip check failed")
    return rendered


def _matcher_covers_tool(matcher: str, tool: str) -> bool:
    matcher = matcher.strip()
    if matcher in ("", "*"):
        return True
    parts = [tok.strip() for tok in matcher.split("|") if tok.strip()]
    if tool in parts:
        return True
    try:
        return re.fullmatch(matcher, tool) is not None
    except re.error:
        return False


def _hook_cmd_script_valid(
    cmd: str, *, canonical_gd: Path, canonical_ob: Path, canonical_gh: Path | None = None,
) -> bool:
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    if not tokens:
        return False
    managed = False
    for name, canonical in (
        ("guardrail_dispatch.py", canonical_gd), ("ocx_hook_bridge.py", canonical_ob),
        ("ocx_gemini_hook.py", canonical_gh),
    ):
        if name in cmd:
            managed = True
            if canonical is None or str(canonical) not in tokens or not canonical.is_file():
                return False
    if managed:
        return True
    return all(
        Path(tok).expanduser().is_file()
        for tok in tokens[:2] if "/" in tok or tok.endswith((".py", ".sh"))
    )


def _prune_stale_managed_hooks(
    entries: list[Any], *, canonical_gd: Path, canonical_ob: Path, canonical_gh: Path | None = None,
) -> list[Any]:
    result: list[Any] = []
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("hooks"), list):
            result.append(item)
            continue
        kept = []
        for hook in item["hooks"]:
            cmd = str(hook.get("command") or "") if isinstance(hook, dict) else ""
            if any(name in cmd for name in ("guardrail_dispatch.py", "ocx_hook_bridge.py", "ocx_gemini_hook.py")) and not _hook_cmd_script_valid(
                cmd, canonical_gd=canonical_gd, canonical_ob=canonical_ob, canonical_gh=canonical_gh,
            ):
                continue
            kept.append(hook)
        if len(kept) == len(item["hooks"]):
            result.append(item)
        elif kept:
            result.append({**item, "hooks": kept})
    return result


_UNIVERSAL_HOOK_HARNESSES = ("claude", "codex", "agy")
_UNIVERSAL_HOOK_EVENTS = {
    "PreToolUse": "pre-tool", "Stop": "stop", "Notification": "notification", "SessionEnd": "session-end",
}


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"Expected a finite number, got {value!r}")
    return number


# Value-taking options of the `pitloop hook` subcommand (cli.py), with the type each value must parse as.
_UNIVERSAL_HOOK_OPTIONS = {
    "--event": str, "--harness": str, "--logs-dir": str, "--db": str, "--state-out": str, "--exclude-path": str,
    "--min-lines": int, "--threshold": int, "--hard-cap": int, "--leeway": _finite_float,
    "--bin": str, "--state-dir": str,
}


def _is_executable_path(token: str) -> bool:
    """A path-qualified program must be an absolute (after ~ expansion), existing, executable file."""
    path = os.path.expanduser(token)
    return os.path.isabs(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def _universal_hook_arguments(tokens: list[str]) -> list[str] | None:
    """Return the tokens after `hook` when the program prefix is a real Pitloop launch, else None."""
    if not tokens:
        return None
    program = tokens[0]
    if ("/" in program or program.startswith("~")) and not _is_executable_path(program):
        return None
    name = program.rsplit("/", 1)[-1]
    if name in ("pitloop", "ocx2"):
        arguments = tokens[1:]
    elif (re.fullmatch(r"python(?:3(?:\.\d+)?)?", name) and tokens[1:2] == ["-m"]
            and tokens[2:3] and tokens[2] in ("pitloop", "pitloop.cli", "ocx.cli")):
        arguments = tokens[3:]
    else:
        return None
    return arguments[1:] if arguments[:1] == ["hook"] else None


def _is_universal_pitloop_hook(cmd: str, *, expected_event: str, expected_harness: str) -> bool:
    """True only for a plain `pitloop hook` launch that the real CLI accepts for this event and harness.

    Fails closed: anything the shell or the CLI parser could read differently is not a universal hook.
    """
    if expected_harness not in _UNIVERSAL_HOOK_HARNESSES or "\n" in cmd or "\r" in cmd:
        return False
    # Only the raw, unquoted suffix is the shell operator; a quoted '||' stays and is rejected below.
    raw = re.sub(r"[ \t]+\|\|[ \t]+true[ \t]*$", "", cmd).strip(" \t")
    if re.search(r"[;&|<>`]|\$\(", raw):
        return False
    try:
        tokens = shlex.split(raw)
    except ValueError:
        return False
    # Unquoted globs, braces, comments and variables can change the arguments the CLI receives.
    unquoted = re.sub(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.""", "", raw)
    if re.search(r"[()*?\[\]{}#$]", unquoted):
        return False
    # The shell expands ~ only when nothing up to the first "/" is quoted.
    if tokens and tokens[0].startswith("~") and not re.match(r"~[^/'\"\\\s]*(?:/|$)", raw):
        return False
    arguments = _universal_hook_arguments(tokens)
    if arguments is None:
        return False
    seen: dict[str, str] = {}
    remaining = iter(arguments)
    for token in remaining:
        if token == "--no-clear":
            continue
        flag, has_value, value = token.partition("=")
        if flag not in _UNIVERSAL_HOOK_OPTIONS:
            return False
        if not has_value:
            value = next(remaining, "")
            # argparse reads a separate dash-prefixed value as an option, unless it is a negative number.
            if value.startswith("-") and not re.fullmatch(r"-(?:\d+|\d*\.\d+)", value):
                return False
        if not value:
            return False
        try:
            _UNIVERSAL_HOOK_OPTIONS[flag](value)
        except ValueError:
            return False
        if flag != "--exclude-path" and seen.setdefault(flag, value) != value:
            return False
    return seen.get("--event") == expected_event and seen.get("--harness") == expected_harness


def _entry_commands(entry: Any, *, allow_flat: bool) -> Iterator[str]:
    """Yield the commands of a grouped ({"hooks": [...]}) entry, and of a flat ({"command": ...}) one if allowed.

    Only agy events other than PreToolUse run flat entries; anywhere else a flat entry is no coverage.
    """
    if not isinstance(entry, dict):
        return
    nested = entry.get("hooks")
    for hook in (*((entry,) if allow_flat else ()), *(nested if isinstance(nested, list) else ())):
        if isinstance(hook, dict) and hook.get("command"):
            yield str(hook["command"])


def _has_universal_hook(entries: list[Any], event: str, harness: str, tool: str | None = None) -> bool:
    return any(
        _is_universal_pitloop_hook(cmd, expected_event=_UNIVERSAL_HOOK_EVENTS[event], expected_harness=harness)
        for item in entries
        if isinstance(item, dict) and (tool is None or _matcher_covers_tool(str(item.get("matcher", "")), tool))
        for cmd in _entry_commands(item, allow_flat=harness == "agy" and event != "PreToolUse")
    )


def _agy_section_enabled(section: Any) -> bool:
    return isinstance(section, dict) and section.get("enabled", True) is not False


def _agy_repair_section(sections: Mapping[str, Any], path: Path) -> str:
    """Pick the section that receives repairs. A disabled section is never picked."""
    for key, section in sections.items():
        if _agy_section_enabled(section) and ("guardrail_dispatch.py" in json.dumps(section) or any(
            _has_universal_hook(section[event], event, "agy")
            for event in _UNIVERSAL_HOOK_EVENTS if isinstance(section.get(event), list)
        )):
            return key
    default = "ocx-universal-guardrails"
    if default not in sections or _agy_section_enabled(sections[default]):
        return default
    if not isinstance(sections[default], dict):
        raise ValueError(f"Expected section object at {default} in {path}")
    key, suffix = f"{default}-active", 2
    while key in sections and not _agy_section_enabled(sections[key]):
        key, suffix = f"{default}-active-{suffix}", suffix + 1
    return key


def _render_hook_doc(path: Path, original: dict[str, Any], updated: dict[str, Any]) -> str:
    """Keep the file's own text when no hook changed, so formatting alone is never drift."""
    if updated == original and path.is_file():
        return path.read_text(encoding="utf-8")
    return json.dumps(updated, indent=2, ensure_ascii=False) + "\n"


def _has_guard_command(
    entries: list[Any], *, marker_substrings: tuple[str, ...], tool: str | None = None,
    excluded_substrings: tuple[str, ...] = (), allow_flat: bool = False, canonical_gd: Path, canonical_ob: Path,
) -> bool:
    for item in entries:
        if not isinstance(item, dict):
            continue
        if tool is not None and not _matcher_covers_tool(str(item.get("matcher", "")), tool):
            continue
        for cmd in _entry_commands(item, allow_flat=allow_flat):
            if (all(sub in cmd for sub in marker_substrings)
                    and not any(sub in cmd for sub in excluded_substrings)
                    and _hook_cmd_script_valid(cmd, canonical_gd=canonical_gd, canonical_ob=canonical_ob)):
                return True
    return False


def _has_shell_guard(entries: list[Any], tool: str, *, canonical_gd: Path, canonical_ob: Path) -> bool:
    return _has_guard_command(
        entries, marker_substrings=("guardrail_dispatch.py",), tool=tool,
        excluded_substrings=("--only role-boundary",),
        canonical_gd=canonical_gd, canonical_ob=canonical_ob,
    )


def _has_write_guard(entries: list[Any], tool: str, *, canonical_gd: Path, canonical_ob: Path) -> bool:
    return any(
        _has_guard_command(entries, marker_substrings=(marker,), tool=tool, canonical_gd=canonical_gd, canonical_ob=canonical_ob)
        for marker in ("guardrail_dispatch.py", "role-boundary")
    )


def discover_canonical_mcp_servers(agents_dir: Path, gemini_config_dir: Path) -> dict[str, dict[str, Any]]:
    """Load canonical MCP specs from <agents_dir>/mcp.json or existing gemini mcp_config.json."""
    agents_dir = Path(os.path.abspath(os.path.expanduser(str(agents_dir))))
    gemini_config_dir = Path(os.path.abspath(os.path.expanduser(str(gemini_config_dir))))
    if (agents_dir / "mcp.json").exists():
        agents_mcp = _load_mcp_json_dict_strict(agents_dir / "mcp.json")
        if isinstance(agents_mcp.get("mcpServers"), dict):
            return {k: dict(v) for k, v in agents_mcp["mcpServers"].items() if isinstance(v, dict)}
    if (gemini_config_dir / "mcp_config.json").exists():
        gem_mcp = _load_mcp_json_dict_strict(gemini_config_dir / "mcp_config.json")
        if isinstance(gem_mcp.get("mcpServers"), dict):
            return {k: dict(v) for k, v in gem_mcp["mcpServers"].items() if isinstance(v, dict)}
    return {}


def sync_harnesses(
    *,
    home_dir: Path | None = None,
    agents_dir: Path | None = None,
    harnesses: Sequence[str] = SUPPORTED_SYNC_HARNESSES,
    mcp_servers: Mapping[str, Mapping[str, Any]] | None = None,
    ocx_bin: str = "pitloop",
    python_bin: str = "/usr/bin/python3",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Compile canonical instructions, skills, guardrails, hooks, and MCP servers into each harness.

    Without `agents_dir`, the canonical directory comes from workflow.toml `[skills].canonical_dir`;
    when that is empty too, this raises ValueError instead of guessing a home-directory path.
    """
    home = Path(os.path.abspath(os.path.expanduser(str(Path.home() if home_dir is None else home_dir))))
    if agents_dir is None:
        from .config import load_workflow_policy

        configured = load_workflow_policy().skills.canonical_dir.strip()
        if not configured:
            raise ValueError(
                "No canonical agents directory is configured. Pass --agents-dir, "
                "or set [skills].canonical_dir in workflow.toml."
            )
        agents_dir = Path(os.path.expandvars(configured))
    canonical_dir = Path(os.path.abspath(os.path.expanduser(str(agents_dir))))
    agents_md = canonical_dir / "AGENTS.md"
    if not agents_md.is_file():
        raise FileNotFoundError(f"Canonical AGENTS.md not found at {agents_md}")

    unknown = [h for h in harnesses if h not in SUPPORTED_SYNC_HARNESSES]
    if unknown:
        raise ValueError(f"Unsupported sync harness(es): {unknown}")

    claude_dir = home / ".claude"
    codex_dir = home / ".codex"
    gemini_cfg_dir = home / ".gemini" / "config"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = canonical_dir / "backups" / f"sync-{stamp}"

    # Phase 1: read, validate, and prepare every mutation before touching disk.
    if "claude" in harnesses:
        _load_json_dict_strict(claude_dir / "settings.json")
        _load_mcp_json_dict_strict(home / ".claude.json")
    if "codex" in harnesses:
        _load_json_dict_strict(codex_dir / "hooks.json")
        ct_pre = codex_dir / "config.toml"
        if ct_pre.is_file() and ct_pre.read_text(encoding="utf-8").strip():
            try:
                pre_doc = tomllib.loads(ct_pre.read_text(encoding="utf-8"))
                if tomllib.loads("\n".join(_dump_toml_table(pre_doc)).rstrip() + "\n") != pre_doc:
                    raise ValueError(f"TOML round-trip precheck failed for {ct_pre}")
            except tomllib.TOMLDecodeError as exc:
                raise ValueError(f"Refusing to overwrite malformed TOML at {ct_pre}: {exc}") from exc
    if "agy" in harnesses:
        _load_json_dict_strict(gemini_cfg_dir / "skills.json")
        _load_json_dict_strict(gemini_cfg_dir / "hooks.json")
        _load_mcp_json_dict_strict(gemini_cfg_dir / "mcp_config.json")
    if "gemini" in harnesses:
        settings_path = home / ".gemini" / "settings.json"
        gemini_settings = _load_mcp_json_dict_strict(settings_path)
        if "hooks" in gemini_settings:
            if not isinstance(gemini_settings["hooks"], dict):
                raise ValueError(f"Expected hooks object in {settings_path}")
            for event in ("BeforeTool", "AfterAgent", "Notification", "SessionEnd"):
                if event in gemini_settings["hooks"] and not isinstance(gemini_settings["hooks"][event], list):
                    raise ValueError(f"Expected {event} array in {settings_path}")

    resolved_mcp = (
        {k: dict(v) for k, v in mcp_servers.items()}
        if mcp_servers is not None
        else discover_canonical_mcp_servers(canonical_dir, gemini_cfg_dir)
    )

    guardrail_script = canonical_dir / "hooks" / "guardrail_dispatch.py"
    ocx_bridge_script = canonical_dir / "hooks" / "ocx_hook_bridge.py"
    guard_paths = {"canonical_gd": guardrail_script, "canonical_ob": ocx_bridge_script}
    q_py = shlex.quote(python_bin)
    q_gd = shlex.quote(str(guardrail_script))
    q_ob = shlex.quote(str(ocx_bridge_script))
    q_ocx = shlex.quote(ocx_bin)
    planned: list[_PlannedMutation] = []
    planned_skill_links: set[Path] = set()

    def plan_write(harness_name: str, path: Path, content: str, kind: str) -> None:
        existing = path.read_text(encoding="utf-8") if path.is_file() and not path.is_symlink() else None
        planned.append(_PlannedMutation("write_text", harness_name, path, kind, existing != content, content=content))

    def plan_skill_link(harness_name: str, dst: Path, source: Path, *, canonical: bool = False) -> None:
        if dst in planned_skill_links:
            return
        if not dst.exists() and not dst.is_symlink():
            operation = "skill_link"
        elif canonical and not skill_dir_matches_canonical(dst, source):
            operation = "skill_replace"
        else:
            return
        planned_skill_links.add(dst)
        planned.append(_PlannedMutation(
            operation, harness_name, dst, "skill", True, source=source,
            needs_backup=operation == "skill_replace" and not dst.is_symlink(),
        ))

    if "claude" in harnesses:
        claude_md = claude_dir / "CLAUDE.md"
        ref_line = f"@{agents_md}"
        existing_md = claude_md.read_text(encoding="utf-8") if claude_md.is_file() else ""
        if not _has_import_ref(existing_md, agents_md, home):
            extra_refs: list[str] = []
            friction = claude_dir / "context" / "friction-rules.md"
            if friction.is_file() and not _has_import_ref(existing_md, friction, home):
                extra_refs.append(f"@{friction}")
            lines = ["# Global Instructions (Unified Contract)", ref_line, *extra_refs]
            new_md = "\n".join(lines)
            if existing_md.strip():
                new_md += "\n\n" + existing_md.lstrip("\n")
            if not new_md.endswith("\n"):
                new_md += "\n"
        else:
            new_md = existing_md
        plan_write("claude", claude_md, new_md, "instructions")

        claude_skills_dir = claude_dir / "skills"
        for entry in list_canonical_skill_dirs(canonical_dir):
            dst = claude_skills_dir / entry.name
            plan_skill_link("claude", dst, entry, canonical=True)

        settings_path = claude_dir / "settings.json"
        settings = _load_json_dict_strict(settings_path)
        original_settings = copy.deepcopy(settings)
        hooks_map = settings.setdefault("hooks", {})
        if not isinstance(hooks_map, dict):
            raise ValueError(f"Expected hooks object in {settings_path}")
        _validate_hook_events(hooks_map, settings_path)
        for event in ("PreToolUse", "Stop"):
            if event in hooks_map:
                hooks_map[event] = _prune_stale_managed_hooks(hooks_map[event], **guard_paths)
        if guardrail_script.is_file():
            cl_pre = hooks_map.get("PreToolUse", [])
            has_shell_gd = _has_shell_guard(cl_pre, "Bash", **guard_paths) or (
                _has_guard_command(cl_pre, marker_substrings=("git-guardrail",), tool="Bash", **guard_paths)
                and _has_guard_command(cl_pre, marker_substrings=("secrets-guardrail",), tool="Bash", **guard_paths)
            ) or all(_has_universal_hook(cl_pre, "PreToolUse", "claude", t) for t in REQUIRED_SHELL_TOOLS["claude"])
            if not has_shell_gd:
                cl_pre.append({
                    "matcher": "|".join(REQUIRED_SHELL_TOOLS["claude"]),
                    "hooks": [{"type": "command", "command": f"{q_py} {q_gd} --harness claude", "timeout": 10}],
                })
            has_write_gd = all(
                _has_write_guard(cl_pre, t, **guard_paths) or _has_universal_hook(cl_pre, "PreToolUse", "claude", t)
                for t in REQUIRED_WRITE_TOOLS["claude"]
            )
            if not has_write_gd:
                cl_pre.append({
                    "matcher": "|".join(REQUIRED_WRITE_TOOLS["claude"]),
                    "hooks": [{"type": "command", "command": f"{q_py} {q_gd} --harness claude --only role-boundary", "timeout": 10}],
                })
            if cl_pre:
                hooks_map["PreToolUse"] = cl_pre
        for ev in ("Stop", "Notification", "SessionEnd"):
            ev_list = hooks_map.get(ev, [])
            if not (_has_guard_command(ev_list, marker_substrings=("hook-event",), **guard_paths)
                    or _has_universal_hook(ev_list, ev, "claude")):
                hooks_map.setdefault(ev, []).append({
                    "matcher": "",
                    "hooks": [{"type": "command", "command": f"{q_ocx} hook-event", "timeout": 5}],
                })
        plan_write("claude", settings_path, _render_hook_doc(settings_path, original_settings, settings), "hooks")

        if resolved_mcp:
            cjson_path = home / ".claude.json"
            cjson_doc = _load_json_dict_strict(cjson_path)
            cmcp = cjson_doc.setdefault("mcpServers", {})
            if not isinstance(cmcp, dict):
                raise ValueError(f"Expected mcpServers object in {cjson_path}")
            for srv_name, srv_spec in sorted(resolved_mcp.items()):
                cmcp[srv_name] = compile_mcp_entry_for_harness("claude", srv_spec)
            rendered_cjson = json.dumps(cjson_doc, indent=2, ensure_ascii=False) + "\n"
            plan_write("claude", cjson_path, rendered_cjson, "mcp")

    if "codex" in harnesses:
        codex_agents = codex_dir / "AGENTS.md"
        needs_backup = False
        if codex_agents.is_symlink():
            codex_changed = codex_agents.resolve() != agents_md.resolve()
        elif not codex_agents.exists():
            codex_changed = True
        else:
            codex_changed = (
                codex_agents.read_text(encoding="utf-8", errors="replace")
                != agents_md.read_text(encoding="utf-8")
            )
            needs_backup = codex_changed
        planned.append(_PlannedMutation(
            "codex_agents_link", "codex", codex_agents, "instructions", codex_changed,
            source=agents_md, needs_backup=needs_backup,
        ))

        codex_skills_dir = codex_dir / "skills"
        canon_skills = list_canonical_skill_dirs(canonical_dir)
        for entry in canon_skills:
            plan_skill_link("codex", codex_skills_dir / entry.name, entry, canonical=True)
        canonical_names = {entry.name for entry in canon_skills}
        src_root = claude_dir / "skills"
        if src_root.is_dir():
            for entry in sorted(src_root.iterdir()):
                if entry.name in canonical_names or entry.name.startswith(".") or entry.name in HARNESS_SPECIFIC_SKILL_EXCLUDES or not entry.is_dir():
                    continue
                dst = codex_skills_dir / entry.name
                plan_skill_link("codex", dst, entry)

        c_hooks_path = codex_dir / "hooks.json"
        c_hooks_doc = _load_json_dict_strict(c_hooks_path)
        original_chooks = copy.deepcopy(c_hooks_doc)
        c_hooks = c_hooks_doc.setdefault("hooks", {}) if ("hooks" in c_hooks_doc or not c_hooks_doc) else c_hooks_doc
        if not isinstance(c_hooks, dict):
            raise ValueError(f"Expected hooks object in {c_hooks_path}")
        _validate_hook_events(c_hooks, c_hooks_path)
        for event in ("PreToolUse", "Stop"):
            if event in c_hooks:
                c_hooks[event] = _prune_stale_managed_hooks(c_hooks[event], **guard_paths)
        if guardrail_script.is_file():
            pre_list = c_hooks.get("PreToolUse", [])
            has_bash_gd = all(
                _has_shell_guard(pre_list, t, **guard_paths) or _has_universal_hook(pre_list, "PreToolUse", "codex", t)
                for t in REQUIRED_SHELL_TOOLS["codex"]
            )
            if not has_bash_gd:
                for entry in pre_list:
                    if (isinstance(entry, dict) and isinstance(entry.get("hooks"), list)
                            and isinstance(entry.get("matcher"), str)
                            and any(_has_shell_guard([entry], t, **guard_paths) for t in REQUIRED_SHELL_TOOLS["codex"])):
                        matcher = entry["matcher"]
                        missing = [t for t in REQUIRED_SHELL_TOOLS["codex"] if not _matcher_covers_tool(matcher, t)]
                        entry["matcher"] = "|".join((matcher, *missing))
                        break
                else:
                    pre_list.append({
                        "matcher": "|".join(REQUIRED_SHELL_TOOLS["codex"]),
                        "hooks": [{"type": "command", "command": f"{q_py} {q_gd} --harness codex", "timeout": 10}],
                    })
            has_patch_gd = all(
                _has_write_guard(pre_list, t, **guard_paths) or _has_universal_hook(pre_list, "PreToolUse", "codex", t)
                for t in REQUIRED_WRITE_TOOLS["codex"]
            )
            if not has_patch_gd:
                pre_list.append({
                    "matcher": "|".join(REQUIRED_WRITE_TOOLS["codex"]),
                    "hooks": [{"type": "command", "command": f"{q_py} {q_gd} --harness codex --only role-boundary", "timeout": 10}],
                })
            if pre_list:
                c_hooks["PreToolUse"] = pre_list
        stop_list = c_hooks.get("Stop", [])
        if not (_has_guard_command(stop_list, marker_substrings=("hook-event",), **guard_paths)
                or _has_universal_hook(stop_list, "Stop", "codex")):
            c_hooks.setdefault("Stop", []).append({
                "matcher": "",
                "hooks": [{"type": "command", "command": f"{q_ocx} hook-event", "timeout": 5}],
            })
        plan_write("codex", c_hooks_path, _render_hook_doc(c_hooks_path, original_chooks, c_hooks_doc), "hooks")

        if resolved_mcp:
            ctoml_path = codex_dir / "config.toml"
            raw_toml = ctoml_path.read_text(encoding="utf-8") if ctoml_path.is_file() else ""
            if raw_toml.strip():
                try:
                    tomllib.loads(raw_toml)
                except tomllib.TOMLDecodeError as exc:
                    raise ValueError(f"Refusing to overwrite malformed TOML at {ctoml_path}: {exc}") from exc
            new_toml = _upsert_codex_toml_mcp_servers(raw_toml, resolved_mcp)
            plan_write("codex", ctoml_path, new_toml, "mcp")

    if "agy" in harnesses:
        gem_md = gemini_cfg_dir / "GEMINI.md"
        gem_ref = f"@[Global Agent Contract]({agents_md})"
        existing_gem = gem_md.read_text(encoding="utf-8") if gem_md.is_file() else ""
        if not _has_import_ref(existing_gem, agents_md, home, markdown_link=True):
            gem_lines = ["# Global Instructions", "", gem_ref]
            friction = claude_dir / "context" / "friction-rules.md"
            friction_present = (_has_import_ref(existing_gem, friction, home, markdown_link=True)
                                or _has_import_ref(existing_gem, friction, home))
            if friction.is_file() and not friction_present:
                gem_lines.append(f"@[Friction Rules]({friction})")
            new_gem = "\n".join(gem_lines)
            if existing_gem.strip():
                new_gem += "\n\n" + existing_gem.lstrip("\n")
            if not new_gem.endswith("\n"):
                new_gem += "\n"
        else:
            new_gem = existing_gem
        plan_write("agy", gem_md, new_gem, "instructions")

        g_skills_path = gemini_cfg_dir / "skills.json"
        g_skills = _load_json_dict_strict(g_skills_path)
        entries = g_skills.setdefault("entries", [])
        if not isinstance(entries, list):
            raise ValueError(f"Expected entries array in {g_skills_path}")
        wanted_paths = {str(e.get("path")) for e in entries if isinstance(e, dict)}
        if str(canonical_dir / "skills") not in wanted_paths:
            entries.append({"path": str(canonical_dir / "skills")})
        claude_skills_available = (claude_dir / "skills").is_dir() or any(
            dst.parent == claude_dir / "skills" for dst in planned_skill_links
        )
        if claude_skills_available and str(claude_dir / "skills") not in wanted_paths:
            entries.append({
                "path": str(claude_dir / "skills"),
                "exclude": sorted(HARNESS_SPECIFIC_SKILL_EXCLUDES),
            })
        rendered_gskills = json.dumps(g_skills, indent=2, ensure_ascii=False) + "\n"
        plan_write("agy", g_skills_path, rendered_gskills, "skills")

        g_hooks_path = gemini_cfg_dir / "hooks.json"
        g_hooks = _load_json_dict_strict(g_hooks_path)
        original_ghooks = copy.deepcopy(g_hooks)
        all_pre: list[Any] = []
        all_stop: list[Any] = []
        for section_key, section in g_hooks.items():
            if not _agy_section_enabled(section):
                continue  # a disabled section never runs: it gives no coverage and stays untouched
            for event, collected in (("PreToolUse", all_pre), ("Stop", all_stop)):
                if event in section:
                    if not isinstance(section[event], list):
                        raise ValueError(f"Expected {event} array at {section_key} in {g_hooks_path}")
                    section[event] = _prune_stale_managed_hooks(section[event], **guard_paths)
                    collected.extend(section[event])
        repairs: dict[str, dict[str, Any]] = {}
        if guardrail_script.is_file() and not all(
            has_guard(all_pre, t, **guard_paths) or _has_universal_hook(all_pre, "PreToolUse", "agy", t)
            for has_guard, tools in ((_has_shell_guard, REQUIRED_SHELL_TOOLS["agy"]), (_has_write_guard, REQUIRED_WRITE_TOOLS["agy"]))
            for t in tools
        ):
            repairs["PreToolUse"] = {
                "matcher": "|".join(REQUIRED_SHELL_TOOLS["agy"] + REQUIRED_WRITE_TOOLS["agy"]),
                "hooks": [{"type": "command", "command": f"{q_py} {q_gd} --harness agy", "timeout": 10}],
            }
        stop_cmd = (
            f"{q_py} {q_ob} --harness agy --event Stop"
            if ocx_bridge_script.is_file()
            else f"{q_ocx} hook-event"
        )
        if not _has_universal_hook(all_stop, "Stop", "agy") and not any(
            _has_guard_command(all_stop, marker_substrings=(marker,), allow_flat=True, **guard_paths)
            for marker in ("ocx_hook_bridge.py", "hook-event")
        ):
            repairs["Stop"] = {
                "hooks": [{"type": "command", "command": stop_cmd, "timeout": 5}],
            }
        if repairs:
            section = g_hooks.setdefault(_agy_repair_section(original_ghooks, g_hooks_path), {})
            for event, entry in repairs.items():
                section.setdefault(event, []).append(entry)
        plan_write("agy", g_hooks_path, _render_hook_doc(g_hooks_path, original_ghooks, g_hooks), "hooks")

        if resolved_mcp:
            gmcp_path = gemini_cfg_dir / "mcp_config.json"
            gmcp = _load_json_dict_strict(gmcp_path)
            srv_map = gmcp.setdefault("mcpServers", {})
            if not isinstance(srv_map, dict):
                raise ValueError(f"Expected mcpServers object in {gmcp_path}")
            for srv_name, srv_spec in sorted(resolved_mcp.items()):
                srv_map[srv_name] = compile_mcp_entry_for_harness("agy", srv_spec)
            rendered_gmcp = json.dumps(gmcp, indent=2, ensure_ascii=False) + "\n"
            plan_write("agy", gmcp_path, rendered_gmcp, "mcp")

    if "gemini" in harnesses:
        gemini_dir = home / ".gemini"
        gem_md = gemini_dir / "GEMINI.md"
        existing_md = gem_md.read_text(encoding="utf-8") if gem_md.is_file() else ""
        refs = [f"@{path}" for path in (agents_md, claude_dir / "context" / "friction-rules.md")
                if path.is_file() and not _has_import_ref(existing_md, path, home)]
        new_md = ("\n".join(refs) + "\n\n" + existing_md.lstrip("\n")) if refs else existing_md
        plan_write("gemini", gem_md, new_md if new_md.endswith("\n") else new_md + "\n", "instructions")

        canon_skills = list_canonical_skill_dirs(canonical_dir)
        for entry in canon_skills:
            plan_skill_link("gemini", gemini_dir / "skills" / entry.name, entry, canonical=True)
        canonical_names = {entry.name for entry in canon_skills}
        src_root = claude_dir / "skills"
        if src_root.is_dir():
            for entry in sorted(src_root.iterdir()):
                if (entry.name in canonical_names or entry.name.startswith(".")
                        or entry.name in HARNESS_SPECIFIC_SKILL_EXCLUDES or not entry.is_dir()):
                    continue
                plan_skill_link("gemini", gemini_dir / "skills" / entry.name, entry)

        gemini_hook_script = gemini_dir / "hooks" / "ocx_gemini_hook.py"
        plan_write("gemini", gemini_hook_script, _GEMINI_HOOK_SCRIPT, "hook_bridge")
        q_gem_hook = shlex.quote(str(gemini_hook_script))
        settings_path = gemini_dir / "settings.json"
        settings = _load_json_dict_strict(settings_path)
        hooks = settings.setdefault("hooks", {})
        for event in ("BeforeTool", "AfterAgent", "Notification", "SessionEnd"):
            hooks[event] = _prune_stale_managed_hooks(
                hooks.get(event, []), canonical_gh=gemini_hook_script, **guard_paths,
            )

        def ensure_gemini_hook(event: str, matcher: str, name: str, command: str, timeout: int) -> None:
            desired = {"name": name, "type": "command", "command": command, "timeout": timeout}
            for item in hooks[event]:
                if not isinstance(item, dict) or item.get("matcher") != matcher:
                    continue
                for hook in (item.get("hooks") or []):
                    if isinstance(hook, dict) and hook.get("command") == command:
                        hook.update(desired)
                        return
            hooks[event].append({"matcher": matcher, "hooks": [desired]})

        if guardrail_script.is_file():
            ensure_gemini_hook("BeforeTool", "|".join(REQUIRED_SHELL_TOOLS["gemini"] + REQUIRED_WRITE_TOOLS["gemini"]), "ocx-guardrails",
                f"{q_py} {q_gem_hook} --guardrail {q_gd}", 10000)
        for event, normalized_event in (("AfterAgent", "Stop"), ("Notification", "Notification"), ("SessionEnd", "SessionEnd")):
            ensure_gemini_hook(event, "*", f"ocx-{normalized_event.lower()}",
                f"{q_py} {q_gem_hook} --event {normalized_event} --ocx {q_ocx}", 5000)
        if resolved_mcp:
            servers = settings.setdefault("mcpServers", {})
            for srv_name, srv_spec in sorted(resolved_mcp.items()):
                servers[srv_name] = compile_mcp_entry_for_harness("gemini", srv_spec)
        plan_write("gemini", settings_path, json.dumps(settings, indent=2, ensure_ascii=False) + "\n", "hooks")

    # Phase 2: commit only after every harness has a validated plan.
    changes: list[dict[str, Any]] = []
    for mutation in planned:
        changed = mutation.changed
        if not dry_run and changed:
            if mutation.operation == "write_text":
                changed = _atomic_write_text(mutation.target, mutation.content, backup_dir=backup_dir)
            else:
                assert mutation.source is not None
                mutation.target.parent.mkdir(parents=True, exist_ok=True)
                if mutation.needs_backup:
                    backup_dir.mkdir(parents=True, exist_ok=True)
                    backup_path = backup_dir / (
                        f"{mutation.harness}__skills__{mutation.target.name}"
                        if mutation.operation == "skill_replace" else "codex__AGENTS.md"
                    )
                    if mutation.target.is_dir():
                        shutil.copytree(mutation.target, backup_path, symlinks=True, dirs_exist_ok=True)
                    else:
                        shutil.copy2(mutation.target, backup_path)
                if mutation.operation == "skill_replace" and mutation.target.is_dir() and not mutation.target.is_symlink():
                    shutil.rmtree(mutation.target)
                elif mutation.operation in ("codex_agents_link", "skill_replace"):
                    mutation.target.unlink(missing_ok=True)
                mutation.target.symlink_to(mutation.source)
        changes.append({
            "harness": mutation.harness,
            "path": str(mutation.target),
            "kind": mutation.kind,
            "changed": changed,
        })

    changed_count = sum(1 for item in changes if item["changed"])
    return {
        "dry_run": dry_run,
        "agents_dir": str(canonical_dir),
        "harnesses": list(harnesses),
        "changed_count": changed_count,
        "backup_dir": str(backup_dir) if (changed_count > 0 and not dry_run and backup_dir.exists()) else None,
        "changes": changes,
    }
