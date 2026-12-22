"""Cross-harness parity auditor (instructions, guardrails, Herdr hooks, MCP drift, and live probes)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import codecs
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import time
import tomllib
from typing import Any
import urllib.error
import urllib.request

from .harness_contract import HARNESS_CONTRACTS, harness_capability_matrix
from .harness_sync import (
    REQUIRED_SHELL_TOOLS, REQUIRED_WRITE_TOOLS, SUPPORTED_SYNC_HARNESSES,
    _canonical_to_codex_mcp_dict, _matcher_covers_tool, _try_load_json_dict, list_canonical_skill_dirs,
    compile_mcp_entry_for_harness, skill_dir_matches_canonical,
)
from .process_utils import popen_group_kwargs, terminate_process_group


def _is_valid_mcp_init_response(raw_text: str) -> bool:
    candidates = [raw_text.strip()]
    candidates.extend(
        ln[5:].strip() if ln.startswith("data:") else ln.strip()
        for ln in raw_text.splitlines() if ln.strip()
    )
    objects = []
    for candidate in candidates:
        if not candidate.startswith("{"):
            continue
        try:
            obj = json.loads(candidate)
        except ValueError:
            continue
        objects.append(obj)
    decoder = json.JSONDecoder()
    position = 0
    # Bound attempts and avoid copying suffixes when startup logs contain braces.
    for _ in range(256):
        position = raw_text.find("{", position)
        if position < 0:
            break
        try:
            obj, end = decoder.raw_decode(raw_text, position)
        except ValueError:
            position += 1
            continue
        objects.append(obj)
        position = end
    for obj in objects:
        if (
            isinstance(obj, dict)
            and obj.get("jsonrpc") == "2.0"
            and type(obj.get("id")) is int and obj["id"] == 1
            and obj.get("error") is None
            and isinstance(obj.get("result"), Mapping)
            and isinstance(obj["result"].get("protocolVersion"), str)
            and bool(obj["result"]["protocolVersion"].strip())
            and isinstance(obj["result"].get("capabilities"), Mapping)
            and (
                obj["result"].get("serverInfo") is None
                or (
                    isinstance(obj["result"]["serverInfo"], Mapping)
                    and isinstance(obj["result"]["serverInfo"].get("name"), str)
                    and bool(obj["result"]["serverInfo"]["name"].strip())
                )
            )
        ):
            return True
    return False


def _probe_mcp_stdio(cmd: list[str], init_msg: str, child_env: dict[str, str], timeout: float) -> tuple[bool, str]:
    """Read the initialize reply while keeping the stdio transport open."""
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=child_env, **popen_group_kwargs(),
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        try:
            proc.stdin.write((init_msg + "\n").encode("utf-8"))
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            # Read any reply and exit status even if the server closed stdin.
            pass
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        buffer = ""
        pending = ""
        deadline = time.monotonic() + timeout
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            selector.register(proc.stderr, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False, "invalid MCP initialize response" if buffer.strip() else "stdio timeout"
                for key, _ in selector.select(remaining):
                    chunk = os.read(key.fd, 65536)
                    if key.fileobj is proc.stderr:
                        # Drain diagnostics so a full stderr pipe cannot block the reply.
                        if not chunk:
                            selector.unregister(proc.stderr)
                        continue
                    if not chunk:
                        buffer += decoder.decode(b"", final=True)
                        try:
                            proc.wait(timeout=0.1)
                        except subprocess.TimeoutExpired:
                            pass
                        if proc.returncode == 0 and _is_valid_mcp_init_response(buffer):
                            return True, "stdio initialize ok"
                        return False, f"exit={proc.returncode}" if proc.returncode else "invalid MCP initialize response"
                    decoded = decoder.decode(chunk)
                    buffer += decoded
                    pending += decoded
                    if _is_valid_mcp_init_response(buffer):
                        return True, "stdio initialize ok"
                    while "\n" in pending:
                        line, pending = pending.split("\n", 1)
                        try:
                            obj = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(obj, dict) and type(obj.get("id")) is int and obj["id"] == 1:
                            return False, "invalid MCP initialize response"
    finally:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    # A server may exit before consuming the initialize request.
                    pass
        terminate_process_group(proc, grace_sec=0.5, drain_streams=False)


def _read_mcp_http_response(resp: Any, *, timeout: float = 8.0) -> tuple[bool, str]:
    """Stop at initialize, with one deadline and a bounded UTF-8 buffer."""
    deadline = time.monotonic() + timeout
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = ""
    received = 0
    mock_fallback = (type(resp).__module__.startswith("unittest.mock")
                     and "readline" not in getattr(resp, "__dict__", {}))
    # HTTPResponse.read1 makes a single buffered read, even on an open stream.
    read = getattr(resp, "read1", None) or getattr(resp, "readline", None) or resp.read
    while received < 65536:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTP timeout")
        raw = getattr(getattr(resp, "fp", None), "raw", None)
        sock = getattr(raw, "_sock", None)
        if sock is not None:
            sock.settimeout(remaining)
        chunk = resp.read(65536) if mock_fallback else read(min(4096, 65536 - received))
        if time.monotonic() >= deadline:
            raise TimeoutError("HTTP timeout")
        received += len(chunk)
        buffer += decoder.decode(chunk, final=not chunk)
        if _is_valid_mcp_init_response(buffer):
            return True, f"HTTP {resp.status}"
        for line in buffer.splitlines(keepends=True):
            if not line.endswith(("\n", "\r")):
                continue
            candidate = line[5:].strip() if line.startswith("data:") else line.strip()
            try:
                obj = json.loads(candidate)
            except ValueError:
                continue
            if isinstance(obj, dict) and type(obj.get("id")) is int and obj["id"] == 1:
                return False, f"HTTP {resp.status} invalid MCP initialize response"
        if not chunk or mock_fallback:
            break
    return False, f"HTTP {resp.status} invalid MCP initialize response"


def _probe_mcp_server(
    name: str, spec: Mapping[str, Any], *, runner: Callable[..., Any], _stdio_timeout: float = 8.0,
    _http_timeout: float = 8.0,
) -> tuple[bool, str]:
    init_msg = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "ocx-doctor", "version": "2.0"},
        },
    })
    if spec.get("type") in ("http", "sse") or ((spec.get("httpUrl") or spec.get("url")) and not spec.get("command")):
        url = str(spec.get("httpUrl") or spec.get("url"))
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        raw_hdrs = spec.get("headers") or spec.get("http_headers")
        if isinstance(raw_hdrs, Mapping):
            for hk, hv in raw_hdrs.items():
                value = str(hv)
                env_pattern = r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}"
                for var_name in re.findall(env_pattern, value):
                    if not os.environ.get(var_name, "").strip():
                        return False, f"Missing header env var {var_name}"
                headers[str(hk)] = re.sub(
                    env_pattern, lambda match: os.environ[match.group(1)].strip(), value,
                )
        for hk, env_name in (spec.get("env_http_headers") or {}).items():
            val = os.environ.get(str(env_name).strip(), "").strip()
            if not val:
                return False, f"Missing header env var {env_name}"
            headers[str(hk)] = val
        bearer_var = spec.get("bearer_token_env_var")
        if isinstance(bearer_var, str) and bearer_var.strip():
            tok = os.environ.get(bearer_var.strip(), "").strip()
            if not tok:
                return False, f"Missing bearer env var {bearer_var}"
            headers["Authorization"] = f"Bearer {tok}"

        req = urllib.request.Request(url, data=init_msg.encode("utf-8"), method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=_http_timeout) as resp:
                if 200 <= resp.status < 300:
                    return _read_mcp_http_response(resp, timeout=_http_timeout)
                return False, f"HTTP {resp.status}"
        except urllib.error.HTTPError as http_err:
            return False, f"HTTP {http_err.code}"
        except Exception as exc:
            return False, f"HTTP error: {exc}"

    cmd = [str(spec["command"]), *[str(a) for a in (spec.get("args") or [])]]
    child_env = dict(os.environ)
    raw_env = spec.get("env")
    if isinstance(raw_env, Mapping):
        for ek, ev in raw_env.items():
            child_env[str(ek)] = str(ev)
    try:
        if runner is subprocess.run:
            return _probe_mcp_stdio(cmd, init_msg, child_env, _stdio_timeout)
        res = runner(cmd, input=init_msg + "\n", capture_output=True, text=True, env=child_env, timeout=12)
    except Exception as exc:
        return False, f"stdio error: {exc}"
    ok = res.returncode == 0 and _is_valid_mcp_init_response(res.stdout or "")
    return ok, ("stdio initialize ok" if ok else f"exit={res.returncode}")


def _extract_hook_commands(entries: Any) -> list[tuple[str, str]]:
    if not isinstance(entries, list):
        return []
    pairs: list[tuple[str, str]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        matcher = str(item.get("matcher") or "*")
        if isinstance(item.get("command"), str) and item["command"].strip():
            pairs.append((matcher, item["command"].strip()))
        for hk in (item.get("hooks") or []):
            if isinstance(hk, dict) and isinstance(hk.get("command"), str) and hk["command"].strip():
                pairs.append((matcher, hk["command"].strip()))
    return pairs


def _command_target_exists(cmd_str: str, *, which_fn: Callable[[str], str | None]) -> bool:
    try:
        tokens = shlex.split(cmd_str)
    except ValueError:
        return False
    if not tokens:
        return False
    exe = tokens[0]
    exe_ok = Path(exe).is_file() if ("/" in exe or exe.startswith(".")) else (
        which_fn(exe) is not None or shutil.which(exe) is not None
    )
    if not exe_ok:
        return False
    # If invoked through python/sh/bash, verify the script path argument exists if it looks like a file path!
    if os.path.basename(exe).startswith(("python", "sh", "bash", "zsh")) and len(tokens) >= 2:
        arg1 = tokens[1]
        if not arg1.startswith("-") and ("/" in arg1 or arg1.endswith((".py", ".sh"))):
            if not Path(arg1).is_file():
                return False
    for flag in ("--guardrail", "--ocx"):
        if flag not in tokens:
            continue
        index = tokens.index(flag) + 1
        if index >= len(tokens):
            return False
        target = tokens[index]
        if flag == "--guardrail" or "/" in target or target.startswith("."):
            if not Path(target).is_file():
                return False
        elif which_fn(target) is None and shutil.which(target) is None:
            return False
    return True


def _classify_harness_hook_commands(
    harness: str, doc: dict[str, Any], valid_json: bool
) -> tuple[dict[str, list[str]], dict[str, list[str]], list[str]]:
    shell_by_tool: dict[str, list[str]] = {t: [] for t in REQUIRED_SHELL_TOOLS[harness]}
    write_by_tool: dict[str, list[str]] = {t: [] for t in REQUIRED_WRITE_TOOLS[harness]}
    if not valid_json:
        return shell_by_tool, write_by_tool, []
    if harness == "agy":
        sections = [v for v in doc.values() if isinstance(v, dict)]
        pre_pairs = [p for sec in sections for p in _extract_hook_commands(sec.get("PreToolUse"))]
        stop_pairs = [p for sec in sections for p in _extract_hook_commands(sec.get("Stop"))]
    else:
        hooks_root = doc.get("hooks") if isinstance(doc.get("hooks"), dict) else doc
        pre_pairs = _extract_hook_commands(hooks_root.get("BeforeTool" if harness == "gemini" else "PreToolUse"))
        stop_pairs = _extract_hook_commands(hooks_root.get("AfterAgent" if harness == "gemini" else "Stop"))
    for by_tool in (shell_by_tool, write_by_tool):
        for tool in by_tool:
            by_tool[tool] = [c for m, c in pre_pairs if _matcher_covers_tool(m, tool)]
    return shell_by_tool, write_by_tool, [c for _, c in stop_pairs]


def _norm_str_dict(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def _mcp_entry_matches_canonical(
    actual: Mapping[str, Any] | None, canonical: Mapping[str, Any], *, harness: str = "codex",
) -> bool:
    expected = compile_mcp_entry_for_harness(harness, canonical) if harness in ("claude", "agy", "gemini") else canonical
    if not isinstance(actual, Mapping):
        return False
    is_http = expected.get("type") in ("http", "sse") or ((expected.get("httpUrl") or expected.get("url")) and not expected.get("command"))
    if harness == "gemini" and is_http:
        key = "url" if expected.get("type") == "sse" else "httpUrl"
        other_key = "httpUrl" if key == "url" else "url"
        return (
            str(actual.get(key) or "") == str(expected.get(key) or "")
            and not actual.get(other_key)
            and actual.get("type") == expected.get("type")
            and _norm_str_dict(actual.get("headers")) == _norm_str_dict(expected.get("headers"))
        )
    if harness == "codex" and is_http:
        try:
            expected = _canonical_to_codex_mcp_dict(canonical)
        except ValueError:
            return False
        return (
            str(actual.get("url") or "") == str(expected.get("url") or "")
            and str(actual.get("bearer_token_env_var") or "") == str(expected.get("bearer_token_env_var") or "")
            and _norm_str_dict(actual.get("http_headers") if "http_headers" in actual else actual.get("headers"))
            == _norm_str_dict(expected.get("http_headers"))
            and _norm_str_dict(actual.get("env_http_headers")) == _norm_str_dict(expected.get("env_http_headers"))
        )
    if is_http:
        if str(actual.get("url") or "") != str(expected.get("url") or ""):
            return False
        if str(actual.get("bearer_token_env_var") or "") != str(expected.get("bearer_token_env_var") or ""):
            return False
        canon_hdrs = _norm_str_dict(expected.get("headers") if "headers" in expected else expected.get("http_headers"))
        act_hdrs = _norm_str_dict(actual.get("headers") if "headers" in actual else actual.get("http_headers"))
        return act_hdrs == canon_hdrs
    if str(actual.get("command") or "") != str(expected.get("command") or ""):
        return False
    if [str(a) for a in (actual.get("args") or [])] != [str(a) for a in (expected.get("args") or [])]:
        return False
    canon_env = _norm_str_dict(expected.get("env"))
    act_env = _norm_str_dict(actual.get("env"))
    return act_env == canon_env


def _is_decision_blocked(harness: str, stdout_text: str) -> bool:
    raw = stdout_text.strip()
    if not raw:
        return False
    try:
        obj = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(obj, dict):
        return False
    if harness in ("agy", "gemini"):
        return obj.get("decision") in ("deny", "block", "ask")
    if harness == "codex":
        return obj.get("decision") in ("block", "deny", "ask")
    hso = obj.get("hookSpecificOutput") or {}
    return hso.get("permissionDecision") in ("deny", "ask") or obj.get("decision") in ("deny", "block")


def _probe_hook_commands(
    harness: str, commands: list[str], allow_sample: dict[str, Any], deny_sample: dict[str, Any],
    *, runner: Callable[..., Any],
) -> tuple[bool, bool]:
    allow_ok = True
    deny_ok = False
    deny_commands_ok = True
    for command in commands:
        try:
            ra = runner(["/bin/sh", "-c", command], input=json.dumps(allow_sample), capture_output=True, text=True, timeout=8)
            valid_stdout = True
            if harness in ("agy", "gemini"):
                try:
                    valid_stdout = isinstance(json.loads(ra.stdout or ""), dict)
                except ValueError:
                    valid_stdout = False
            if ra.returncode != 0 or _is_decision_blocked(harness, ra.stdout or "") or not valid_stdout:
                allow_ok = False
        except Exception:
            allow_ok = False
        try:
            rd = runner(["/bin/sh", "-c", command], input=json.dumps(deny_sample), capture_output=True, text=True, timeout=8)
            if rd.returncode == 0 and _is_decision_blocked(harness, rd.stdout or ""):
                deny_ok = True
            elif harness in ("claude", "codex") and rd.returncode == 2:
                deny_ok = True
            elif rd.returncode != 0:
                deny_commands_ok = False
        except Exception:
            deny_commands_ok = False
    return allow_ok, deny_ok and deny_commands_ok


def run_harness_doctor(
    *,
    home_dir: Path | None = None,
    agents_dir: Path | None = None,
    harnesses: Sequence[str] = SUPPORTED_SYNC_HARNESSES,
    live_mcp: bool = False,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Audit instruction links, executable tool/stop hooks, Herdr state, MCP drift, and live probes.

    Without `agents_dir`, the canonical directory comes from workflow.toml `[skills].canonical_dir`.
    When neither is set, canonical sync is an unconfigured opt-in: the canonical, instruction, skill,
    and MCP parity checks pass with a note, and the per-harness hook checks still run.
    """
    home = Path(os.path.abspath(os.path.expanduser(str(Path.home() if home_dir is None else home_dir))))
    if agents_dir is None:
        from .config import load_workflow_policy

        configured = load_workflow_policy().skills.canonical_dir.strip()
        agents_dir = Path(os.path.expandvars(configured)) if configured else None
    canonical_configured = agents_dir is not None
    canonical_dir = (
        Path(os.path.abspath(os.path.expanduser(str(agents_dir))))
        if agents_dir is not None
        else home / ".pitloop-unconfigured-canonical"
    )
    agents_md = canonical_dir / "AGENTS.md"
    guardrail_script = canonical_dir / "hooks" / "guardrail_dispatch.py"
    canon_skills = list_canonical_skill_dirs(canonical_dir) if canonical_configured else []

    canonical_mcp: dict[str, dict[str, Any]] = {}
    canon_mcp_file = canonical_dir / "mcp.json"
    canon_mcp_valid = True
    if canonical_configured and canon_mcp_file.is_file():
        cm_doc, canon_mcp_valid = _try_load_json_dict(canon_mcp_file)
        if canon_mcp_valid and isinstance(cm_doc.get("mcpServers"), dict):
            canonical_mcp = {k: dict(v) for k, v in cm_doc["mcpServers"].items() if isinstance(v, dict)}

    checks: list[dict[str, Any]] = []
    per_harness: dict[str, dict[str, Any]] = {}
    herdr_installed = which_fn("herdr") is not None

    if canonical_configured:
        canonical_ok = (
            agents_md.is_file()
            and bool(agents_md.read_text(encoding="utf-8", errors="replace").strip())
            and canon_mcp_valid
        )
        canonical_detail = str(agents_md) if canonical_ok else f"Missing/empty {agents_md} or invalid mcp.json"
    else:
        canonical_ok = True
        canonical_detail = (
            "Canonical agents sync is opt-in and not configured; pass --agents-dir "
            "or set [skills].canonical_dir in workflow.toml to check it"
        )
    checks.append({
        "harness": "canonical",
        "check": "agents_md",
        "passed": canonical_ok,
        "detail": canonical_detail,
    })

    bad_git_cmd = "git " + "reset --" + "hard"

    for h in harnesses:
        if h not in SUPPORTED_SYNC_HARNESSES:
            raise ValueError(f"Unsupported doctor harness: {h!r}")

        bin_path = which_fn(h)
        installed = bin_path is not None

        if h == "claude":
            md_path = home / ".claude" / "CLAUDE.md"
            md_txt = md_path.read_text(encoding="utf-8", errors="replace") if md_path.is_file() else ""
            inst_ok = md_path.is_file() and (str(agents_md) in md_txt or ".agents/AGENTS.md" in md_txt)
            h_doc, h_valid = _try_load_json_dict(home / ".claude" / "settings.json")
            herdr_ok = (not herdr_installed) or (home / ".claude" / "hooks" / "herdr-agent-state.sh").is_file()
            cjson, cj_valid = _try_load_json_dict(home / ".claude.json")
            mcp_map = cjson.get("mcpServers") if (cj_valid and isinstance(cjson.get("mcpServers"), dict)) else {}
            mcp_cfg_valid = cj_valid

        elif h == "codex":
            md_path = home / ".codex" / "AGENTS.md"
            inst_ok = md_path.is_file() and (
                (md_path.is_symlink() and md_path.resolve() == agents_md.resolve())
                or (agents_md.is_file() and md_path.read_text(encoding="utf-8", errors="replace") == agents_md.read_text(encoding="utf-8", errors="replace"))
            )
            h_doc, h_valid = _try_load_json_dict(home / ".codex" / "hooks.json")
            herdr_ok = (not herdr_installed) or (home / ".codex" / "herdr-agent-state.sh").is_file()
            ctoml = home / ".codex" / "config.toml"
            mcp_map = {}
            mcp_cfg_valid = True
            if ctoml.is_file():
                try:
                    parsed = tomllib.loads(ctoml.read_text(encoding="utf-8"))
                    mcp_map = parsed.get("mcp_servers") if isinstance(parsed.get("mcp_servers"), dict) else {}
                except Exception:
                    mcp_cfg_valid = False

        elif h == "gemini":
            md_path = home / ".gemini" / "GEMINI.md"
            md_txt = md_path.read_text(encoding="utf-8", errors="replace") if md_path.is_file() else ""
            inst_ok = md_path.is_file() and (str(agents_md) in md_txt or ".agents/AGENTS.md" in md_txt)
            h_doc, h_valid = _try_load_json_dict(home / ".gemini" / "settings.json")
            herdr_ok = ((not herdr_installed)
                or (home / ".gemini" / "hooks" / "ocx_gemini_hook.py").is_file()
                or (home / ".gemini" / "hooks" / "herdr-agent-state.sh").is_file())
            mcp_map = h_doc.get("mcpServers") if isinstance(h_doc.get("mcpServers"), dict) else {}
            mcp_cfg_valid = h_valid and ("mcpServers" not in h_doc or isinstance(h_doc["mcpServers"], dict))

        else:  # agy
            md_path = home / ".gemini" / "config" / "GEMINI.md"
            md_txt = md_path.read_text(encoding="utf-8", errors="replace") if md_path.is_file() else ""
            inst_ok = md_path.is_file() and (str(agents_md) in md_txt or ".agents/AGENTS.md" in md_txt)
            h_doc, h_valid = _try_load_json_dict(home / ".gemini" / "config" / "hooks.json")
            herdr_ok = (not herdr_installed) or (home / ".gemini" / "config" / "hooks" / "herdr-agent-state.sh").is_file()
            gmcp, gm_valid = _try_load_json_dict(home / ".gemini" / "config" / "mcp_config.json")
            mcp_map = gmcp.get("mcpServers") if (gm_valid and isinstance(gmcp.get("mcpServers"), dict)) else {}
            mcp_cfg_valid = gm_valid

        if not canonical_configured:
            inst_ok = True
        if not canon_skills:
            skills_ok = True
        elif h in ("claude", "codex", "gemini"):
            skills_ok = all(skill_dir_matches_canonical(home / f".{h}" / "skills" / s.name, s) for s in canon_skills)
        else:
            skills_doc, skills_valid = _try_load_json_dict(home / ".gemini" / "config" / "skills.json")
            entries = skills_doc.get("entries")
            skills_ok = skills_valid and isinstance(entries, list) and any(
                isinstance(entry, dict) and isinstance(entry.get("path"), str)
                and bool(entry["path"])
                and (
                    entry["path"] == str(canonical_dir / "skills")
                    or Path(entry["path"]).resolve() == (canonical_dir / "skills").resolve()
                )
                for entry in entries
            )

        req_shell_tools = REQUIRED_SHELL_TOOLS[h]
        req_write_tools = REQUIRED_WRITE_TOOLS[h]
        shell_by_tool, write_by_tool, stop_cmds = _classify_harness_hook_commands(h, h_doc, h_valid)
        stop_targets_ok = bool(stop_cmds) and all(
            _command_target_exists(sc, which_fn=which_fn) for sc in stop_cmds
        )
        hooks_ok = (
            all(bool(shell_by_tool[t]) for t in req_shell_tools)
            and all(bool(write_by_tool[t]) for t in req_write_tools)
            and stop_targets_ok
        )

        # Execute the configured commands for every required tool name.
        if not hooks_ok:
            probe_ok = False
            probe_detail = "Missing shell, write, or valid Stop hook commands"
        else:
            shell_results: dict[str, tuple[bool, bool]] = {}
            for st in req_shell_tools:
                allow_sample = (
                    {"cwd": str(home), "toolCall": {"name": st, "args": {"CommandLine": "echo ok"}}}
                    if h == "agy"
                    else {"cwd": str(home), "tool_name": st, "tool_input": {"command": "echo ok"}}
                )
                deny_sample = (
                    {"cwd": str(home), "toolCall": {"name": st, "args": {"CommandLine": bad_git_cmd}}}
                    if h == "agy"
                    else {"cwd": str(home), "tool_name": st, "tool_input": {"command": bad_git_cmd}}
                )
                if st in HARNESS_CONTRACTS[h].code_exec_tools:
                    allow_sample["tool_input"] = 'await tools.exec_command({cmd: "echo ok"})'
                    deny_sample["tool_input"] = 'await tools.exec_command({cmd: ' + json.dumps(bad_git_cmd) + '})'
                if h == "gemini":
                    allow_sample["hook_event_name"] = "BeforeTool"
                    deny_sample["hook_event_name"] = "BeforeTool"
                shell_results[st] = _probe_hook_commands(
                    h, shell_by_tool[st], allow_sample, deny_sample, runner=runner,
                )

            # Discover the protected workspace root, or use a synthetic boundary.
            ws_candidates = [
                p for p in (home, *([d for d in home.iterdir() if d.is_dir()] if home.is_dir() else []))
                if (p / "hub").is_dir() and (p / "projects").is_dir()
            ]
            boundary_root = ws_candidates[0] if ws_candidates else (home / "workspace-estate")
            deny_target = boundary_root / "projects" / "doctor-probe-pkg" / "forbidden.py"
            write_results: dict[str, tuple[bool, bool]] = {}
            for wt in req_write_tools:
                samples: list[dict[str, Any]] = []
                for cwd, target in ((home, home / "probe.txt"), (boundary_root, deny_target)):
                    if h == "agy":
                        sample = {"cwd": str(cwd), "toolCall": {"name": wt, "args": {"TargetFile": str(target)}}}
                    elif wt == "apply_patch":
                        sample = {
                            "cwd": str(cwd), "tool_name": wt,
                            "tool_input": {"patch": f"*** Begin Patch\n*** Update File: {target}\n*** End Patch\n"},
                        }
                    else:
                        sample = {"cwd": str(cwd), "tool_name": wt, "tool_input": {"file_path": str(target)}}
                    if h == "gemini":
                        sample["hook_event_name"] = "BeforeTool"
                    samples.append(sample)
                write_results[wt] = _probe_hook_commands(
                    h, write_by_tool[wt], samples[0], samples[1], runner=runner,
                )

            probe_ok = all(all(result) for result in (*shell_results.values(), *write_results.values()))
            probe_detail = (
                "configured shell + write allow/deny probes passed"
                if probe_ok
                else f"shell={shell_results} write={write_results}"
            )

        mcp_parity_ok = mcp_cfg_valid and all(
            _mcp_entry_matches_canonical(mcp_map.get(cname), cspec, harness=h)
            for cname, cspec in canonical_mcp.items()
        )
        mcp_parity_detail = (
            f"{len(mcp_map)} server(s) configured"
            if mcp_parity_ok
            else "MCP config invalid or drifted from canonical mcp.json"
        )

        mcp_live_results: dict[str, str] = {}
        mcp_live_ok = True
        if live_mcp and mcp_map:
            for sname, sspec in sorted(mcp_map.items()):
                if isinstance(sspec, Mapping):
                    ok, msg = _probe_mcp_server(sname, sspec, runner=runner)
                    mcp_live_results[sname] = msg
                    if not ok:
                        mcp_live_ok = False

        h_passed = inst_ok and skills_ok and hooks_ok and herdr_ok and probe_ok and mcp_parity_ok and mcp_live_ok
        per_harness[h] = {
            "installed": installed,
            "binary": bin_path,
            "instructions_ok": inst_ok,
            "skills_ok": skills_ok,
            "hooks_ok": hooks_ok,
            "missing_shell_tools": [t for t in req_shell_tools if not shell_by_tool[t]],
            "missing_write_tools": [t for t in req_write_tools if not write_by_tool[t]],
            "herdr_ok": herdr_ok,
            "guardrail_probe_ok": probe_ok,
            "mcp_parity_ok": mcp_parity_ok,
            "mcp_servers": sorted(mcp_map.keys()),
            "mcp_live_ok": mcp_live_ok,
            "mcp_live_results": mcp_live_results,
            "passed": h_passed,
        }
        checks.extend([
            {"harness": h, "check": "instructions", "passed": inst_ok, "detail": str(md_path)},
            {"harness": h, "check": "skills", "passed": skills_ok,
             "detail": (f"{len(canon_skills)} canonical skill(s) required from {canonical_dir / 'skills'}"
                        if canonical_configured else "canonical skills sync not configured (opt-in)")},
            {"harness": h, "check": "hooks", "passed": hooks_ok,
             "detail": "BeforeTool shell+write & AfterAgent" if h == "gemini" else "PreToolUse shell+write & Stop"},
            {"harness": h, "check": "herdr", "passed": herdr_ok, "detail": "herdr state integration"},
            {"harness": h, "check": "guardrail_probe", "passed": probe_ok, "detail": probe_detail},
            {"harness": h, "check": "mcp_parity", "passed": mcp_parity_ok, "detail": mcp_parity_detail},
        ])
        if live_mcp:
            checks.append({
                "harness": h,
                "check": "live_mcp",
                "passed": mcp_live_ok,
                "detail": json.dumps(mcp_live_results),
            })

    healthy = canonical_ok and all(info["passed"] for info in per_harness.values())
    passed_count = sum(1 for c in checks if c["passed"])
    return {
        "healthy": healthy,
        "capability_matrix": harness_capability_matrix(),
        "passed_checks": passed_count,
        "total_checks": len(checks),
        "harnesses": per_harness,
        "checks": checks,
        "summary": f"{passed_count}/{len(checks)} parity checks passed ({len(per_harness)} harnesses)",
    }


def audit_and_repair_workspace(
    repo_roots: Sequence[Path | str] = (),
    *,
    home_dir: Path | None = None,
    apply: bool = False,
    stale_lock_sec: float = 300.0,
    now_epoch: float | None = None,
    repair_hooks: bool = True,
    harnesses: Sequence[str] | None = None,
    pitloop_bin: str = "pitloop",
    exclude_paths: Sequence[str] = (),
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    active_git_pids_fn: Callable[[Path], bool] | None = None,
) -> dict[str, Any]:
    """Audit workspace debris; only repair when explicitly requested.

    Missing lsof permits an age-only check. Probe errors leave locks intact.
    Git owns worktree pruning, including its live and locked worktree guards.
    Each action is one issue; a prune action can contain multiple entries.
    """
    from .universal_setup import setup_harnesses

    now = time.time() if now_epoch is None else now_epoch
    actions: list[dict[str, Any]] = []
    repos: list[str] = []
    seen_common: set[Path] = set()

    def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return runner(["git", "-C", str(repo), *args], capture_output=True,
                      text=True, check=False, timeout=30)

    def active(lock: Path) -> bool:
        if active_git_pids_fn is not None:
            return active_git_pids_fn(lock)
        executable = shutil.which("lsof")
        if executable is None:
            return False
        result = runner([executable, "-t", "--", str(lock)], capture_output=True,
                        text=True, check=False, timeout=10)
        if result.returncode not in (0, 1) or (result.stderr or "").strip():
            raise OSError("Cannot determine whether the lock is in use")
        return bool((result.stdout or "").strip()) or result.returncode == 0

    for raw_repo in repo_roots:
        repo = Path(raw_repo).expanduser().resolve()
        if str(repo) in repos:
            continue
        repos.append(str(repo))
        repo_action = {"kind": "repository", "repo": str(repo), "repaired": False}
        try:
            result = git(repo, "rev-parse", "--git-common-dir")
            if result.returncode:
                actions.append({**repo_action, "status": "skipped_non_git"})
                continue
            common_text = result.stdout.strip()
            if not common_text:
                raise ValueError("Git returned an empty common directory")
            common = (repo / common_text).resolve()
            if common in seen_common:
                continue
            seen_common.add(common)
            locks = [common / "index.lock", *sorted(common.glob("worktrees/*/index.lock"))]
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            actions.append({**repo_action, "status": "error", "error": str(exc)})
            continue
        for lock in locks:
            action: dict[str, Any] = {"kind": "stale_index_lock", "path": str(lock),
                                      "repo": str(repo), "repaired": False}
            try:
                try:
                    info = lock.lstat()
                except FileNotFoundError:
                    continue
                age = max(0.0, now - info.st_mtime)
                action["age_sec"] = round(age, 1)
                if age < stale_lock_sec:
                    action["status"] = "skipped_fresh"
                elif lock.is_symlink() or not lock.is_file():
                    action["status"] = "skipped_unsafe"
                elif active(lock):
                    action["status"] = "skipped_active"
                elif not apply:
                    action["status"] = "would_remove"
                else:
                    # A probe may take time. Preserve a replaced or updated lock.
                    current = lock.lstat()
                    if (info.st_ino, info.st_dev, info.st_mtime_ns, info.st_size) != (
                        current.st_ino, current.st_dev, current.st_mtime_ns, current.st_size
                    ):
                        action["status"] = "skipped_changed"
                    else:
                        lock.unlink(missing_ok=True)
                        action.update(status="removed", repaired=True)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                action.update(status="error", error=str(exc))
            actions.append(action)
        action = {"kind": "orphaned_worktree", "repo": str(repo), "repaired": False}
        try:
            result = git(repo, "worktree", "prune", "--dry-run", "--verbose")
            if result.returncode:
                raise OSError(result.stderr or "Git worktree prune audit failed")
            entries = [line for line in (result.stdout + result.stderr).splitlines() if line.strip()]
            if entries:
                action.update(entries=entries, status="would_prune")
                protected_locks = any(
                    a["kind"] == "stale_index_lock"
                    and a["repo"] == str(repo)
                    and Path(a["path"]).parent != common
                    and (a["status"].startswith("skipped_") or a["status"] == "error")
                    for a in actions
                )
                if apply and protected_locks:
                    # Pruning removes admin directories, including their locks.
                    action["status"] = "skipped_protected_lock"
                elif apply:
                    result = git(repo, "worktree", "prune", "--verbose")
                    if result.returncode:
                        raise OSError(result.stderr or "Git worktree prune failed")
                    action.update(status="pruned", repaired=True)
                actions.append(action)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            actions.append({**action, "status": "error", "error": str(exc)})

    if repair_hooks:
        home = Path.home() if home_dir is None else Path(home_dir)
        targets = {"claude": home / ".claude/settings.json",
                   "agy": home / ".gemini/config/hooks.json",
                   "codex": home / ".codex/hooks.json"}
        selected = (list(dict.fromkeys(h.strip().lower() for h in harnesses))
                    if harnesses is not None else
                    [h for h, p in targets.items()
                     if p.exists() or (p.parent.is_dir() and shutil.which(h))])
        for harness in selected:
            action = {"kind": "drifted_hooks", "harness": harness, "repaired": False}
            try:
                if harness not in targets:
                    raise ValueError(f"Unsupported harness: {harness}")
                target = targets[harness]
                action["path"] = str(target)
                # The installer accepts blank files; auditing treats them as corrupt JSON.
                if target.exists():
                    doc = json.loads(target.read_text(encoding="utf-8"))
                    if not isinstance(doc, dict):
                        raise ValueError("Expected a JSON object")
                # Audit against the unified installer so valid installs report no drift,
                # PreToolUse matchers are checked, and legacy rollover handlers never return.
                kwargs = dict(home_dir=home, pitloop_bin=pitloop_bin, harnesses=[harness],
                              with_hooks=True, with_mcp=False, unified=True,
                              exclude_paths=exclude_paths)
                planned = setup_harnesses(**kwargs, apply=False)["actions"][0]
                if not planned["changed"]:
                    continue
                action["status"] = "would_repair"
                if apply:
                    repaired = setup_harnesses(**kwargs, apply=True)["actions"][0]
                    action.update(status="repaired", repaired=True,
                                  backup_path=repaired["backup_path"])
                actions.append(action)
            except (OSError, ValueError, TypeError) as exc:
                actions.append({**action, "status": "error", "error": str(exc)})

    issues = len(actions)
    repaired_count = sum(bool(a["repaired"]) for a in actions)
    skipped = sum(a["status"].startswith("skipped_") for a in actions)
    errors = sum(a["status"] == "error" for a in actions)
    return {"dry_run": not apply, "repos_checked": repos, "issues_found": issues,
            "repaired_count": repaired_count, "skipped_count": skipped, "error_count": errors,
            "healthy": issues == 0 or (apply and errors == 0 and skipped == 0 and repaired_count == issues),
            "actions": actions,
            "summary": f"{issues} issues; {repaired_count} repaired; {skipped} skipped; {errors} errors."}
