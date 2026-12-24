"""Native multi-harness rollover adapter and one-command hook installer.

Translates native hook protocols for Claude Code, Antigravity (agy), and
Codex CLI into Pitloop's single subagent-aware rollover state machine,
stages handoffs for synchronous SessionStart injection, resets panes across
harnesses without external glue scripts, and installs/uninstalls hooks
safely with backups.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

from .schema import RolloverPolicySpec
from .rollover import (
    DEFAULT_HARD_CAP_PCT,
    DEFAULT_MAX_LEEWAY_SEC,
    DEFAULT_THRESHOLD_PCT,
    SessionIdentity,
    can_execute_clear,
    default_rollover_state_dir,
    evaluate_rollover_stop,
    load_session_identity,
    record_session_identity,
    touch_session_identity,
    record_subagent_start,
    record_subagent_stop,
)

SUPPORTED_ROLLOVER_HARNESSES: tuple[str, ...] = ("claude", "agy", "codex")
SUPPORTED_ROLLOVER_EVENTS: tuple[str, ...] = (
    "stop",
    "session-start",
    "subagent-start",
    "subagent-stop",
)
HARNESS_CLEAR_COMMANDS: dict[str, str] = {
    "claude": "/clear",
    "agy": "/clear",
    "codex": "/new",
}
_AGY_HOOK_GROUP_NAME = "pitloop-rollover"
_PENDING_TTL_SEC = 1800.0
_CTX_FILE_TTL_SEC = 3600.0
_EXTRA_CONTEXT_MAX_CHARS = 12_000
# Harnesses replace an inline hook payload above ~10 KB with a ~2 KB preview, which
# would cut off the end of the handoff. Keep the whole SessionStart banner below that.
_SESSION_START_MAX_CHARS = 8500
_HANDOFF_TAIL_FRACTION = 0.45
_MIN_EXTRA_EXCERPT_CHARS = 200


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_key(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip())
    return cleaned[:96] or "unknown"


def _atomic_write_text(path: Path, text: str) -> None:
    target = Path(os.path.realpath(path)) if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    prior_mode: int | None = None
    if target.exists():
        try:
            prior_mode = stat.S_IMODE(os.stat(target).st_mode)
        except OSError:
            prior_mode = None
    tmp = target.parent / f".{target.name}.tmp.{os.getpid()}"
    tmp.write_text(text, encoding="utf-8")
    if prior_mode is not None:
        os.chmod(tmp, prior_mode)
    os.replace(tmp, target)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def default_pending_rollover_dir(state_dir: Path | None = None) -> Path:
    base = state_dir if state_dir is not None else default_rollover_state_dir()
    return base / "pending"


def _extract_session_id(payload: Mapping[str, Any]) -> str:
    for key in ("session_id", "conversationId", "conversation_id"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_cwd(payload: Mapping[str, Any], env: Mapping[str, str]) -> str:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    ws = payload.get("workspacePaths")
    if isinstance(ws, list) and ws and isinstance(ws[0], str) and ws[0].strip():
        return ws[0].strip()
    ws_obj = payload.get("workspace")
    if isinstance(ws_obj, dict):
        cdir = ws_obj.get("current_dir")
        if isinstance(cdir, str) and cdir.strip():
            return cdir.strip()
    return str(env.get("PWD") or os.getcwd())


def _extract_transcript_path(payload: Mapping[str, Any]) -> str:
    for key in ("transcript_path", "transcriptPath"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_launch_cwd(
    payload: Mapping[str, Any], env: Mapping[str, str], *, fallback_cwd: str | None = None,
) -> str:
    """Prefer launch metadata, ignoring ambient project roots outside this workspace."""
    workspace = payload.get("workspace")
    if isinstance(workspace, dict):
        project_dir = workspace.get("project_dir")
        if isinstance(project_dir, str) and project_dir.strip():
            return project_dir.strip()
    cwd = fallback_cwd if fallback_cwd is not None else _extract_cwd(payload, env)
    project_dir = (env.get("CLAUDE_PROJECT_DIR") or "").strip()
    if project_dir and os.path.isabs(project_dir):
        if not cwd:
            return project_dir
        real_project = os.path.realpath(project_dir)
        real_cwd = os.path.realpath(cwd)
        if real_cwd == real_project or real_cwd.startswith(real_project.rstrip(os.sep) + os.sep):
            return project_dir
    return cwd


def _launch_role(env: Mapping[str, str]) -> str:
    """Explicit launch role; PITLOOP_ROLE wins over the legacy OCX_ROLE."""
    return ((env.get("PITLOOP_ROLE") or "").strip() or (env.get("OCX_ROLE") or "").strip()).lower()


def resolve_session_identity(
    payload: Mapping[str, Any], env: Mapping[str, str], *, state_dir: Path | None = None,
    cwd: str | None = None, persist: bool = False, now_epoch: float | None = None,
    exclude_paths: Sequence[str] = (),
) -> SessionIdentity:
    """Resolve immutable birth identity, with explicit worker launch roles first.

    With persist, no new record is written for a launch directory under an excluded path.
    """
    session_id = _extract_session_id(payload)
    explicit_role = _launch_role(env)
    if explicit_role not in ("executor", "critic", "delegate") and session_id:
        existing = load_session_identity(session_id, state_dir=state_dir)
        if existing is not None:
            return existing
    launch_cwd = _extract_launch_cwd(payload, env, fallback_cwd=cwd)
    role = explicit_role if explicit_role in ("executor", "critic", "delegate") else (
        "executor" if _is_executor_session(launch_cwd, env) else "planner"
    )
    if persist and session_id and not _is_excluded_cwd(launch_cwd, exclude_paths, env):
        try:
            recorded = record_session_identity(
                session_id, role=role, launch_cwd=launch_cwd, state_dir=state_dir, now_epoch=now_epoch,
            )
        except (OSError, ValueError):
            pass  # Keep the banner available when identity persistence fails.
        else:
            if explicit_role not in ("executor", "critic", "delegate") or recorded.role == explicit_role:
                return recorded
        # Explicit launch roles override a conflicting record without rewriting birth identity.
    return SessionIdentity(session_id, role, launch_cwd, time.time() if now_epoch is None else float(now_epoch))


def _is_executor_session(cwd: str, env: Mapping[str, str]) -> bool:
    role = _launch_role(env)
    if role == "delegate":
        return False
    if role in ("executor", "critic"):
        return True
    if not cwd:
        return False
    norm = os.path.realpath(cwd) if os.path.exists(cwd) else cwd
    if "/.claude/worktrees/" in norm or "-worktrees/" in norm:
        return True
    try:
        res = subprocess.run(
            ["git", "-C", norm, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=2.0, check=False,
        )
        if res.returncode == 0:
            br = res.stdout.strip()
            if br.startswith(("session/", "ocx/", "pitloop/")):
                return True
    except Exception:
        pass
    return False


def _is_excluded_cwd(
    cwd: str,
    exclude_paths: Sequence[str],
    env: Mapping[str, str],
) -> bool:
    if not cwd:
        return False
    raw_entries: list[str] = [str(p).strip() for p in exclude_paths if str(p).strip()]
    env_raw = (env.get("PITLOOP_ROLLOVER_EXCLUDE_PATHS") or "").strip()
    if env_raw:
        raw_entries.extend(part.strip() for part in env_raw.split(os.pathsep) if part.strip())
    if not raw_entries:
        return False
    real_cwd = os.path.realpath(os.path.expanduser(cwd))
    for entry in raw_entries:
        real_ex = os.path.realpath(os.path.expanduser(entry)).rstrip(os.sep)
        if not real_ex:
            continue
        if real_cwd == real_ex or real_cwd.startswith(real_ex + os.sep):
            return True
    return False


_DEFAULT_CONTEXT_WINDOW = 1_000_000


def _resolve_context_window(
    context_window_tokens: int,
    model: str,
    claude_settings_path: Path | None,
) -> int:
    """Pick the context-window denominator: explicit config > env > model settings > default."""
    if isinstance(context_window_tokens, int) and not isinstance(context_window_tokens, bool) \
            and context_window_tokens > 0:
        return int(context_window_tokens)
    try:
        env_window = int((os.environ.get("PITLOOP_CONTEXT_WINDOW") or "").strip())
    except ValueError:
        env_window = 0
    if env_window > 0:
        return env_window
    if model:
        settings_path = (
            Path(claude_settings_path) if claude_settings_path is not None
            else Path.home() / ".claude" / "settings.json"
        )
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
            model_settings = data.get("modelSettings") if isinstance(data, dict) else None
            entry = model_settings.get(model) if isinstance(model_settings, dict) else None
            window = entry.get("autoCompactWindow") if isinstance(entry, dict) else None
            if isinstance(window, int) and not isinstance(window, bool) and window > 0:
                return window
        except (OSError, ValueError, AttributeError):
            pass
    return _DEFAULT_CONTEXT_WINDOW


def _first_positive_int(source: Mapping[str, Any], keys: Sequence[str]) -> int:
    """Return the first value that is a real positive int (never a bool), else 0."""
    for key in keys:
        value = source.get(key)
        if type(value) is int and value > 0:
            return value
    return 0


def _model_name(value: Any) -> str:
    """Read a model name from a plain string or a {"id": ...} object."""
    if isinstance(value, dict):
        value = value.get("id")
    return value.strip() if isinstance(value, str) else ""


def _context_usage_meta(tokens: int, window: int, model: str) -> dict[str, Any]:
    """Keep only the usage fields that were really observed."""
    fields = {"context_tokens": tokens, "context_window_tokens": window, "model": model}
    return {key: value for key, value in fields.items() if value}


def _payload_context_tokens(payload: Mapping[str, Any], context_window: Mapping[str, Any]) -> int:
    """Read the observed context size from a native hook payload, or 0 when it has none."""
    tokens = _first_positive_int(payload, ("context_tokens", "used_tokens", "total_tokens")) \
        or _first_positive_int(context_window, ("used_tokens", "current_usage"))
    usage = context_window.get("current_usage")
    if tokens or not isinstance(usage, dict):
        return tokens
    return sum(
        _first_positive_int(usage, (key,))
        for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )


def _read_context_pct(
    session_id: str,
    payload: Mapping[str, Any],
    transcript_path: str,
    *,
    ctx_dirs: Sequence[Path] = (),
    now_epoch: float | None = None,
    ctx_file_prefixes: Sequence[str] = (),
    context_window_tokens: int = 0,
    claude_settings_path: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Resolve live context % from payload, telemetry JSON, or transcript fallback."""
    now = time.time() if now_epoch is None else float(now_epoch)
    meta: dict[str, Any] = {}

    # 1. Direct payload fields
    raw_cw = payload.get("context_window")
    cw: Mapping[str, Any] = raw_cw if isinstance(raw_cw, dict) else {}
    tokens = _payload_context_tokens(payload, cw)
    window = _first_positive_int(payload, ("context_window_tokens",)) \
        or _first_positive_int(cw, ("context_window_size",))
    model = _model_name(payload.get("model"))
    for val in (*(payload.get(key) for key in ("pct", "context_pct", "used_percentage")), cw.get("used_percentage")):
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            return int(round(val)), _context_usage_meta(tokens, window, model)
    if tokens > 0:
        window = window or _resolve_context_window(context_window_tokens, model, claude_settings_path)
        return max(1, int(round(tokens * 100 / max(1, window)))), _context_usage_meta(tokens, window, model)

    # 2. Live statusline telemetry files (Pitloop XDG + /tmp compatibility)
    prefixes: list[str] = []
    for raw_pfx in (
        *ctx_file_prefixes, "pitloop-ctx-", "ctx-",
        os.environ.get("PITLOOP_CTX_FILE_PREFIX") or "",
    ):
        pfx_clean = str(raw_pfx).strip()
        if pfx_clean and pfx_clean not in prefixes:
            prefixes.append(pfx_clean)
    candidates: list[Path] = []
    for cdir in ctx_dirs:
        for pfx in prefixes:
            candidates.append(Path(cdir) / f"{pfx}{session_id}.json")
    for pfx in prefixes:
        candidates.append(Path("/tmp") / f"{pfx}{session_id}.json")
    for ctx_file in candidates:
        if not ctx_file.is_file():
            continue
        try:
            data = json.loads(ctx_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        ts = float(data.get("ts") or 0.0)
        if ts > 0 and (now - ts) >= _CTX_FILE_TTL_SEC:
            continue
        try:
            pct = int(round(float(data.get("pct") or 0)))
        except (TypeError, ValueError, OverflowError):
            pct = 0
        # Keep file fields local: a file without usage must not leak into the transcript fallback.
        tokens = _first_positive_int(data, ("context_tokens", "used_tokens", "tokens", "total_tokens"))
        window = _first_positive_int(data, ("context_window_tokens", "window", "max_tokens"))
        model = _model_name(data.get("model"))
        if pct <= 0 and tokens > 0:
            window = window or _resolve_context_window(context_window_tokens, model, claude_settings_path)
            pct = max(1, int(round(tokens * 100 / max(1, window))))
        if pct > 0:
            file_meta = {key: value for key, value in data.items()
                         if key not in ("context_tokens", "context_window_tokens", "model")}
            return pct, {**file_meta, **_context_usage_meta(tokens, window, model)}

    # 3. Native transcript JSONL fallback across supported harnesses.
    if transcript_path and os.path.isfile(transcript_path):
        try:
            last_ctx = 0
            last_model = ""
            last_window = 0
            has_usage = False
            with open(transcript_path, "r", encoding="utf-8", errors="ignore") as handle:
                for line in handle:
                    if not any(key in line for key in ("usage", "input_tokens", '"model"', '"token_count"')):
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    rec_type = obj.get("type")
                    tok = 0
                    if rec_type == "assistant":
                        msg = obj.get("message") or {}
                        if not isinstance(msg, dict):
                            continue
                        usage = msg.get("usage") or {}
                        model_name = str(msg.get("model") or "").strip()
                        if model_name:
                            last_model = model_name
                        tok = (
                            int(usage.get("input_tokens") or 0)
                            + int(usage.get("cache_creation_input_tokens") or 0)
                            + int(usage.get("cache_read_input_tokens") or 0)
                        )
                    elif rec_type == "PLANNER_RESPONSE":
                        tok = int(obj.get("input_tokens") or 0) + int(obj.get("cache_read_tokens") or 0)
                    elif rec_type == "event_msg":
                        event = obj.get("payload")
                        if not isinstance(event, dict) or event.get("type") != "token_count":
                            continue
                        info = event.get("info")
                        if not isinstance(info, dict):
                            continue  # Codex emits info:null between turns.
                        usage = info.get("last_token_usage", info.get("total_token_usage"))
                        if not isinstance(usage, dict):
                            continue
                        try:
                            # cached_input_tokens is already part of input_tokens.
                            tok = int(usage.get("input_tokens", usage.get("total_tokens", 0)))
                            window = int(info.get("model_context_window") or 0)
                        except (TypeError, ValueError):
                            continue
                        if tok < 0:
                            continue
                        last_ctx, last_window, has_usage = tok, max(0, window), True
                        continue
                    if tok > 0:
                        last_ctx = tok
                        last_window, has_usage = 0, True
            if has_usage:
                window = last_window or _resolve_context_window(
                    context_window_tokens, last_model, claude_settings_path,
                )
                meta["context_tokens"] = last_ctx
                meta["context_window_tokens"] = window
                if last_model:
                    meta["model"] = last_model
                return max(1 if last_ctx > 0 else 0, int(round(last_ctx * 100 / max(1, window)))), meta
        except Exception:
            pass

    return 0, meta


_GENERIC_ROLE_TOKENS = frozenset({"claude", "codex", "agy", "session"})
_MIN_HANDOFF_BYTES = 80
_HANDOFF_MTIME_SLACK_SEC = 5.0
_FALLBACK_MARKER = "(auto-fallback)"

# Neutral core rollover texts. A profile's workflow.toml [rollover] table can replace each one.
_CORE_REQUEST_HANDOFF = (
    "Context reached {pct}% ({threshold_pct}% rollover trigger). Write a concise handoff to "
    "`{target_path}` with the goal, the current state, the open work and blockers, and a "
    "`## Next three actions` section with the exact next steps. "
    "Do not start new work; finish writing the file and stop."
)
_CORE_RESUME_NUDGE = (
    "Context rollover complete ({harness}). Handoff saved at {handoff_path}; "
    "start from the \"Next three actions\" section of the handoff. "
    "If anything looks truncated or missing, read {handoff_path} in full first."
)
_CORE_SESSION_START_PREFIX = (
    "Pitloop auto-rollover handoff loaded from `{handoff_path}`. "
    "Check the current state, then start from `## Next three actions` below; "
    "read `{handoff_path}` directly if any section was omitted.\n\n"
)
_CORE_FALLBACK_WARNING = (
    "WARNING: Pitloop auto-rollover fell back to an auto-generated stub "
    "(no handoff file was found at `{handoff_path}`). Check the current state before acting.\n\n"
)
_CORE_FALLBACK_NEXT_ACTIONS: tuple[str, ...] = (
    "Check `git status` and active tasks via `pitloop status`.",
    "Re-attach any active background monitors or pending reviews.",
    "Continue from the most recent decisions.",
)


def _rollover_diagnostic(detail: str) -> None:
    """Record a rollover policy problem without ever raising into a hook."""
    try:
        from .schema import record_diagnostic

        record_diagnostic("rollover_policy", detail, command="rollover")
    except Exception:
        pass


def _resolve_rollover_policy(rollover_policy: RolloverPolicySpec | None = None) -> RolloverPolicySpec:
    """Return the given policy, else the active profile's [rollover] table; never raises.

    Every loader diagnostic, a missing workflow.toml included, is recorded. Callers load the
    policy only on rollover paths, so ordinary turns below the trigger write no rows.
    """
    if rollover_policy is not None:
        return rollover_policy
    try:
        from .config import load_workflow_policy

        policy = load_workflow_policy()
        for note in policy.diagnostics:
            _rollover_diagnostic(note)
        rollover = policy.rollover
        return rollover if isinstance(rollover, RolloverPolicySpec) else RolloverPolicySpec()
    except Exception as error:
        _rollover_diagnostic(f"cannot load the workflow policy ({type(error).__name__}: {error}); using core texts")
        return RolloverPolicySpec()


def _render_rollover_text(template: str, core: str, key: str, values: Mapping[str, Any]) -> str:
    """Fill a configured template, or the core text when it is unset, malformed, or renders blank."""
    if template:
        try:
            text = template.format(**values)
        except Exception as error:  # KeyError, ValueError, IndexError and friends from str.format
            _rollover_diagnostic(f"rollover.{key}: cannot fill the template ({type(error).__name__}: {error}); "
                                 "using the core text")
        else:
            if text.strip():
                return text
            _rollover_diagnostic(f"rollover.{key}: the template renders blank; using the core text")
    return core.format(**values)


def _render_rollover_block(template: str, core: str, key: str, values: Mapping[str, Any]) -> str:
    """Like _render_rollover_text, but always end with one blank line before the text that follows."""
    text = _render_rollover_text(template, core, key, values)
    return text if text.endswith("\n\n") else text.rstrip("\n") + "\n\n"


def _fallback_next_actions(policy: RolloverPolicySpec) -> tuple[str, ...]:
    configured = tuple(policy.fallback_next_actions or ())
    actions = tuple(action for action in configured if isinstance(action, str) and action.strip())
    if actions:
        return actions
    if configured:
        _rollover_diagnostic("rollover.fallback_next_actions: every entry is blank; using the core actions")
    return _CORE_FALLBACK_NEXT_ACTIONS


def _generic_role_tokens(policy: RolloverPolicySpec | None) -> frozenset[str]:
    if policy is None:
        return _GENERIC_ROLE_TOKENS
    extra = {
        token.strip().lower() for token in (policy.generic_role_tokens or ())
        if isinstance(token, str) and token.strip()
    }
    return _GENERIC_ROLE_TOKENS | extra


def _handoff_root(cwd: str) -> Path:
    return Path(os.path.realpath(cwd)) if cwd and os.path.exists(cwd) else Path.cwd()


def _resolve_handoff_dirs(root: Path, handoff_dirs: Sequence[str]) -> list[Path]:
    resolved: list[Path] = []
    for raw in handoff_dirs:
        text = str(raw).strip()
        if not text:
            continue
        cand = Path(text).expanduser()
        if not cand.is_absolute():
            cand = root / cand
        resolved.append(cand)
    return resolved


def _next_handoff_path(
    cwd: str,
    harness: str,
    *,
    handoff_dirs: Sequence[str] = (),
    role_hint: str = "",
) -> Path:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    root = _handoff_root(cwd)
    hdir = next((c for c in _resolve_handoff_dirs(root, handoff_dirs) if c.is_dir()), None)
    if hdir is None:
        hdir = root / ".pitloop" / "handoffs"
        hdir.mkdir(parents=True, exist_ok=True)
    slug = _safe_key(role_hint).strip("_").lower()[:40] if role_hint.strip() else ""
    base = f"{today}-{slug or _safe_key(harness)}-handoff"
    cand = hdir / f"{base}.md"
    if not cand.exists():
        return cand
    idx = 2
    while (hdir / f"{base}-{idx}.md").exists():
        idx += 1
    return hdir / f"{base}-{idx}.md"


def _is_real_handoff(path: Path, since_epoch: float | None) -> bool:
    try:
        if not path.is_file():
            return False
        info = path.stat()
        if info.st_size < _MIN_HANDOFF_BYTES:
            return False
        if since_epoch is not None and info.st_mtime < since_epoch - _HANDOFF_MTIME_SLACK_SEC:
            return False
        with path.open(encoding="utf-8", errors="replace") as handle:
            head = handle.read(200)
    except OSError:
        return False
    return _FALLBACK_MARKER not in head.lower()


def _role_tokens(role_hint: str, rollover_policy: RolloverPolicySpec | None = None) -> set[str]:
    generic = _generic_role_tokens(rollover_policy)
    return {
        tok for tok in re.split(r"[^a-z0-9]+", role_hint.lower())
        if len(tok) >= 3 and tok not in generic
    }


def _find_recent_handoff(
    *,
    cwd: str,
    target_path: Path,
    handoff_dirs: Sequence[str] = (),
    since_epoch: float | None = None,
    role_hint: str = "",
    rollover_policy: RolloverPolicySpec | None = None,
) -> Path | None:
    """Return the newest real handoff the session wrote, preferring the requested target path."""
    if _is_real_handoff(target_path, since_epoch):
        return target_path
    root = _handoff_root(cwd)
    dirs: list[Path] = []
    for d in (*_resolve_handoff_dirs(root, handoff_dirs), target_path.parent):
        if d.is_dir() and d not in dirs:
            dirs.append(d)
    tokens = _role_tokens(role_hint, _resolve_rollover_policy(rollover_policy))
    ranked: list[tuple[tuple[int, int, float], Path]] = []
    seen: set[Path] = set()
    for d in dirs:
        try:
            entries = sorted(d.glob("*.md"))
        except OSError:
            continue
        for entry in entries:
            if entry in seen or not _is_real_handoff(entry, since_epoch):
                continue
            seen.add(entry)
            stem = entry.stem.lower()
            score = (
                sum(1 for tok in tokens if tok in stem),
                1 if "handoff" in stem else 0,
                entry.stat().st_mtime,
            )
            ranked.append((score, entry))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked[0][1]


_TRANSCRIPT_SKIP_PREFIXES = (
    "<command-", "<local-command-", "<task-notification", "<system-reminder",
    "Stop hook feedback:", "<agent-message", "[Image:",
)
# Tag-style blocks are dropped whole; the rest are stripped line by line so real text survives.
_TRANSCRIPT_BLOCK_PREFIXES = _TRANSCRIPT_SKIP_PREFIXES[:4]
# Closed agent-message blocks are cut out first, so user text before or after them survives.
_AGENT_MESSAGE_BLOCK_RE = re.compile(r"<agent-message\b[^>]*>.*?</agent-message>", re.DOTALL | re.IGNORECASE)


def _user_record_text(obj: Any) -> str:
    """Return the user text of one transcript record (Claude `user` or Codex `response_item`)."""
    if not isinstance(obj, dict):
        return ""
    rec_type = obj.get("type")
    content: Any = None
    if rec_type == "user":
        msg = obj.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
    elif rec_type == "response_item":
        payload = obj.get("payload")
        if isinstance(payload, dict) and payload.get("role") == "user":
            content = payload.get("content")
    if isinstance(content, list):
        content = "\n".join(
            str(block.get("text") or "") for block in content
            if isinstance(block, dict) and block.get("type") in ("text", "input_text")
        )
    return content if isinstance(content, str) else ""


def _recent_user_messages(transcript_path: str, limit: int = 6) -> list[str]:
    if not transcript_path or not os.path.isfile(transcript_path):
        return []
    messages: list[str] = []
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                text = _user_record_text(obj).strip()
                if not text or text.startswith(_TRANSCRIPT_BLOCK_PREFIXES):
                    continue
                text = _AGENT_MESSAGE_BLOCK_RE.sub("\n", text)
                kept = [
                    ln.strip() for ln in text.splitlines()
                    if ln.strip() and not ln.strip().startswith(_TRANSCRIPT_SKIP_PREFIXES)
                ]
                if not kept:
                    continue
                messages.append(" ".join(" ".join(kept).split())[:200])
    except OSError:
        return []
    return messages[-limit:]


def _detect_git_branch(cwd: str) -> str:
    """Current git branch of `cwd`; "" outside a repo, detached HEAD, or on any error."""
    if not cwd:
        return ""
    try:
        res = subprocess.run(
            ["git", "-C", cwd, "branch", "--show-current"],
            capture_output=True, text=True, check=False, timeout=3.0,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


def _write_fallback_handoff(
    handoff_path: Path,
    harness: str,
    cwd: str,
    *,
    transcript_path: str = "",
    role_hint: str = "",
    pane_id: str = "",
    git_branch: str | None = None,
    rollover_policy: RolloverPolicySpec | None = None,
) -> None:
    actions = _fallback_next_actions(_resolve_rollover_policy(rollover_policy))
    if git_branch is None:
        git_branch = _detect_git_branch(cwd)
    lines = [
        f"# HANDOFF (auto-fallback) - {role_hint.strip() or harness} - {_utc_now_iso()}",
        f"- Harness: {harness}",
    ]
    if pane_id.strip():
        lines.append(f"- Pane: `{pane_id.strip()}`")
    lines.append(f"- CWD: `{cwd}`")
    if git_branch:
        lines.append(f"- Git branch: `{git_branch}`")
    lines += ["", "## Next three actions"]
    lines.extend(f"{index}. {action}" for index, action in enumerate(actions, start=1))
    recent = _recent_user_messages(transcript_path)
    if recent:
        lines.extend(["", "## Recent user context (extracted from transcript)"])
        lines.extend(f"- {msg}" for msg in recent)
    _atomic_write_text(handoff_path, "\n".join(lines) + "\n")


def _pending_keys(
    cwd: str, pane_id: str, *, profile: str = "", herdr_session: str = "", harness: str = "",
) -> list[str]:
    norm_cwd = os.path.realpath(cwd) if cwd else ""
    keys: list[str] = []
    if pane_id:
        session_key = f"{_safe_key(herdr_session)}-" if herdr_session else ""
        keys.append(f"pane-{session_key}{_safe_key(pane_id)}")
    if norm_cwd:
        cwd_hash = hashlib.sha256(norm_cwd.encode("utf-8")).hexdigest()[:12]
        keys.append(f"cwd-{_safe_key(profile)}-{_safe_key(harness)}-{cwd_hash}")
    return keys


@contextmanager
def _pending_handoff_lock(pending_dir: Path):
    """Serialize owner validation, marker replacement, and consumption across hooks."""
    root = pending_dir.resolve()
    root.parent.mkdir(parents=True, exist_ok=True)
    with (root.parent / f".{root.name}.lock").open("a+", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _stage_pending_handoff(
    *,
    pending_dir: Path,
    harness: str = "",
    profile: str = "",
    herdr_session: str = "",
    cwd: str,
    pane_id: str,
    handoff_path: Path,
    session_id: str,
    now_epoch: float | None = None,
    is_fallback: bool = False,
) -> list[Path]:
    now = time.time() if now_epoch is None else float(now_epoch)
    payload = {
        "harness": harness,
        "profile": profile,
        "herdr_session": herdr_session,
        "handoff_path": str(handoff_path),
        "cwd": os.path.realpath(cwd) if cwd else "",
        "pane_id": pane_id,
        "from_session": session_id,
        "is_fallback": bool(is_fallback),
        "ts": now,
    }
    written: list[Path] = []
    with _pending_handoff_lock(pending_dir):
        for key in _pending_keys(cwd, pane_id, profile=profile, herdr_session=herdr_session, harness=harness):
            target = pending_dir / f"{key}.json"
            _atomic_write_json(target, payload)
            written.append(target)
    return written


def _load_extra_sections(paths: Sequence[str], cwd: str) -> list[tuple[Path, str]]:
    """Read configured context files as (path, content); unreadable or empty files are skipped."""
    sections: list[tuple[Path, str]] = []
    base = Path(cwd).expanduser() if cwd else Path.cwd()
    for raw in paths:
        try:
            text = str(raw).strip()
            if not text:
                continue
            path = Path(text).expanduser()
            if not path.is_absolute():
                path = base / path
            if not path.is_file():
                continue
            with path.open(encoding="utf-8", errors="replace") as source:
                content = source.read(_EXTRA_CONTEXT_MAX_CHARS).strip()
            if content:
                sections.append((path, content))
        except Exception:
            continue
    return sections


def _load_extra_context(paths: Sequence[str], cwd: str) -> str:
    """Render configured context files as banner sections; unreadable files are skipped."""
    return "\n\n".join(
        f"## Extra Context: {path.name}\n\n{content}" for path, content in _load_extra_sections(paths, cwd)
    )


def _fit_handoff(prefix: str, body: str, hpath: Path, budget: int) -> str:
    """Return prefix + handoff body within budget, keeping both head and tail when it must cut."""
    if len(prefix) + len(body) <= budget:
        return prefix + body
    marker = (
        "\n\n[... middle of handoff omitted to fit the inline cap; "
        f"read the full file at `{hpath}` ...]\n\n"
    )
    avail = budget - len(prefix) - len(marker)
    if avail < 40:
        # Budget too small for head + tail: keep what fits of the header and pointer.
        return (prefix + marker.strip())[:budget]
    tail_budget = int(avail * _HANDOFF_TAIL_FRACTION)
    nxt = body.rfind("## Next three actions")
    if nxt >= 0:
        # Keep the whole actions section when it fits and still leaves a useful head.
        tail_budget = max(tail_budget, min(len(body) - nxt, int(avail * 0.75)))
    head = body[: avail - tail_budget].rstrip()
    tail = body[len(body) - tail_budget:]
    # Start on a line boundary unless the cut already falls on one.
    if body[len(body) - tail_budget - 1] != "\n":
        newline = tail.find("\n")
        if 0 <= newline < len(tail) - 1:
            tail = tail[newline + 1:]
    return prefix + head + marker + tail


def _append_extra_sections(banner: str, sections: Sequence[tuple[Path, str]], budget: int) -> str:
    """Append extra context only inside the remaining budget; never alters the existing banner."""
    sep = "\n\n"

    def join(base: str, part: str) -> str:
        return f"{base}{sep}{part}" if base else part

    pointers: list[Path] = []
    for index, (path, content) in enumerate(sections):
        remaining = budget - len(banner) - (len(sep) if banner else 0)
        header = f"## Extra Context: {path.name}{sep}"
        if len(header) + len(content) <= remaining:
            banner = join(banner, header + content)
            continue
        note = f"\n\n[... truncated; read `{path}` for the rest]"
        # Keep a little space for on-demand pointers to the files that follow.
        later = sum(len(str(p)) + 4 for p, _ in sections[index + 1:])
        reserve = min(len(sep) + 60 + later, remaining // 4) if later else 0
        room = remaining - len(header) - len(note) - reserve
        if room >= _MIN_EXTRA_EXCERPT_CHARS:
            banner = join(banner, f"{header}{content[:room].rstrip()}{note}")
            pointers.extend(p for p, _ in sections[index + 1:])
        else:
            pointers.extend(p for p, _ in sections[index:])
        break
    if pointers:
        lead = "Extra context omitted for space; read on demand: "
        picked: list[str] = []
        for item in (f"`{p}`" for p in pointers):
            line = lead + ", ".join([*picked, item])
            if len(join(banner, line)) > budget:
                break
            picked.append(item)
        if picked:
            banner = join(banner, lead + ", ".join(picked))
    return banner


def _claim_extra_context(harness: str, session_id: str, pending_dir: Path) -> bool:
    """Antigravity maps PreInvocation to session-start, so inject extras once per conversation."""
    if harness != "agy" or not session_id:
        return True
    try:
        marker = pending_dir / f"extra-ctx-{_safe_key(session_id)}.marker"
        if marker.exists():
            return False
        pending_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text("1", encoding="utf-8")
    except OSError:
        pass
    return True


def _pending_owner_matches(
    data: Mapping[str, Any], *, cwd: str, profile: str, herdr_session: str, harness: str,
) -> bool:
    for key, expected in (("profile", profile), ("herdr_session", herdr_session), ("harness", harness)):
        if key in data and data[key] != expected:
            return False
    if "cwd" not in data:
        return True
    recorded_cwd = str(data.get("cwd") or "")
    return (os.path.realpath(recorded_cwd) if recorded_cwd else "") == (os.path.realpath(cwd) if cwd else "")


def _consume_pending_handoff(
    *,
    pending_dir: Path,
    cwd: str,
    pane_id: str,
    session_id: str = "",
    profile: str = "",
    herdr_session: str = "",
    harness: str = "",
    now_epoch: float | None = None,
) -> dict[str, Any] | None:
    with _pending_handoff_lock(pending_dir):
        return _consume_pending_handoff_locked(
            pending_dir=pending_dir, cwd=cwd, pane_id=pane_id, session_id=session_id,
            profile=profile, herdr_session=herdr_session, harness=harness, now_epoch=now_epoch,
        )


def _consume_pending_handoff_locked(
    *, pending_dir: Path, cwd: str, pane_id: str, session_id: str,
    profile: str, herdr_session: str, harness: str, now_epoch: float | None,
) -> dict[str, Any] | None:
    now = time.time() if now_epoch is None else float(now_epoch)
    keys = _pending_keys(cwd, pane_id, profile=profile, herdr_session=herdr_session, harness=harness)
    found: dict[str, Any] | None = None
    same_session_markers: list[Path] = []
    for key in keys:
        candidate = pending_dir / f"{key}.json"
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except ValueError:
            data = None
        except OSError:
            continue
        if not isinstance(data, dict):
            # Cwd keys include profile/harness/workspace ownership. Pane keys are
            # shared across those owners, so retain undecidable recent garbage.
            try:
                if key.startswith("cwd-") or now - candidate.stat().st_mtime > _PENDING_TTL_SEC:
                    candidate.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        if not _pending_owner_matches(
            data, cwd=cwd, profile=profile, herdr_session=herdr_session, harness=harness,
        ):
            continue
        if key.startswith("pane-") and data.get("pane_id", pane_id) != pane_id:
            continue
        from_sess = str(data.get("from_session") or "").strip()
        if session_id and from_sess and session_id == from_sess:
            # Never consume or inject back into the pre-clear conversation.
            same_session_markers.append(candidate)
            continue
        candidate.unlink(missing_ok=True)
        try:
            age = now - float(data.get("ts") or 0.0)
        except (TypeError, ValueError):
            continue
        if age <= _PENDING_TTL_SEC and found is None:
            found = data
    if found is not None:
        # A usable sibling supersedes a same-conversation alias of this owner.
        for candidate in same_session_markers:
            candidate.unlink(missing_ok=True)
    return found


def run_pane_clear(
    *,
    harness: str,
    pane_id: str,
    handoff_path: str,
    herdr_session: str = "",
    session_id: str = "",
    state_dir: Path | None = None,
    profile: str = "",
    cwd: str = "",
    pending_dir: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep_fn: Callable[[float], None] = time.sleep,
    rollover_policy: RolloverPolicySpec | None = None,
) -> dict[str, Any]:
    """Wait for pane idle across any supported harness and send its native reset command."""
    norm_harness = (harness or "").strip().lower()
    if norm_harness not in SUPPORTED_ROLLOVER_HARNESSES:
        return {"ok": False, "reason": f"unsupported_harness:{norm_harness}"}
    if not pane_id.strip():
        return {"ok": False, "reason": "empty_pane_id"}
    herdr_bin = shutil.which("herdr")
    if not herdr_bin and runner is subprocess.run:
        return {"ok": False, "reason": "herdr_not_installed"}

    prefix = [herdr_bin or "herdr"]
    if herdr_session.strip():
        prefix.extend(["--session", herdr_session.strip()])

    env_override = os.environ.get(f"PITLOOP_CLEAR_CMD_{norm_harness.upper()}", "").strip()
    clear_cmd = env_override or HARNESS_CLEAR_COMMANDS[norm_harness]

    def send_clear() -> dict[str, Any] | None:
        wait = runner(
            [*prefix, "agent", "wait", pane_id, "--until", "idle", "--until", "done", "--until", "unknown", "--timeout", "60000"],
            capture_output=True, text=True, check=False, timeout=65.0,
        )
        if wait.returncode != 0:
            return {"ok": False, "reason": f"wait_idle_failed:{wait.returncode}"}
        if session_id:
            allowed, reason = can_execute_clear(session_id, state_dir=state_dir)
            if not allowed:
                return {"ok": False, "reason": f"clear_blocked:{reason}"}
        sent = runner(
            [*prefix, "pane", "run", pane_id, clear_cmd],
            capture_output=True, text=True, check=False, timeout=10.0,
        )
        if sent.returncode != 0:
            return {"ok": False, "reason": f"pane_run_failed:{sent.returncode}", "command": clear_cmd}
        return None

    sleep_fn(1.0)
    failure = send_clear()
    if failure is not None:
        return failure

    sleep_fn(2.0)
    pdir = pending_dir if pending_dir is not None else default_pending_rollover_dir(state_dir)
    pane_key = _pending_keys(cwd, pane_id, profile=profile, herdr_session=herdr_session, harness=norm_harness)[0]
    marker = pdir / f"{pane_key}.json"
    if marker.is_file():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        owned = isinstance(data, dict) and bool(data) and _pending_owner_matches(
            data, cwd=cwd, profile=profile, herdr_session=herdr_session, harness=norm_harness,
        )
    else:
        owned = False
    if owned:
        failure = send_clear()
        if failure is not None:
            return failure
        sleep_fn(2.0)

    runner(
        [*prefix, "agent", "wait", pane_id, "--until", "idle", "--until", "done", "--until", "unknown", "--timeout", "15000"],
        capture_output=True, text=True, check=False, timeout=20.0,
    )
    nudge = _render_rollover_text(
        _resolve_rollover_policy(rollover_policy).resume_nudge_template, _CORE_RESUME_NUDGE,
        "resume_nudge_template", {"harness": norm_harness, "handoff_path": handoff_path},
    )
    prompt_res = runner(
        [*prefix, "agent", "prompt", pane_id, nudge],
        capture_output=True, text=True, check=False, timeout=10.0,
    )
    if prompt_res.returncode != 0:
        return {"ok": False, "reason": f"resume_prompt_failed:{prompt_res.returncode}"}
    return {"ok": True, "harness": norm_harness, "pane_id": pane_id, "command": clear_cmd}


def handle_rollover_event(
    harness: str,
    event: str,
    payload: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    state_dir: Path | None = None,
    pending_dir: Path | None = None,
    ctx_dirs: Sequence[Path] = (),
    threshold_pct: int = DEFAULT_THRESHOLD_PCT,
    hard_cap_pct: int = DEFAULT_HARD_CAP_PCT,
    max_leeway_sec: float = DEFAULT_MAX_LEEWAY_SEC,
    spawn_clear: bool = True,
    pitloop_bin: str | None = None,
    clear_spawner: Callable[..., Any] | None = None,
    exclude_paths: Sequence[str] = (),
    now_epoch: float | None = None,
    extra_context_files: Sequence[str] = (),
    ctx_file_prefixes: Sequence[str] = (),
    handoff_dirs: Sequence[str] = (),
    context_window_tokens: int = 0,
    max_context_tokens: int = 0,
    claude_settings_path: Path | None = None,
    max_session_start_chars: int = _SESSION_START_MAX_CHARS,
    rollover_policy: RolloverPolicySpec | None = None,
) -> dict[str, Any]:
    """Handle one native hook event for claude, agy, or codex and return native stdout JSON.

    Rollover texts come from rollover_policy when given, else from the active profile's
    workflow.toml; any problem there falls back to the neutral core texts.
    """
    norm_harness = (harness or "").strip().lower()
    norm_event = (event or "").strip().lower()
    if norm_harness not in SUPPORTED_ROLLOVER_HARNESSES:
        return {}
    if norm_event not in SUPPORTED_ROLLOVER_EVENTS:
        return {}

    loaded_policy: list[RolloverPolicySpec] = []

    def policy() -> RolloverPolicySpec:
        # Load once, and only on the paths that render text or rank handoffs.
        if not loaded_policy:
            loaded_policy.append(_resolve_rollover_policy(rollover_policy))
        return loaded_policy[0]

    eff_env = os.environ if env is None else env
    eff_state_dir = state_dir if state_dir is not None else default_rollover_state_dir()
    eff_pending_dir = pending_dir if pending_dir is not None else default_pending_rollover_dir(eff_state_dir)
    cwd = _extract_cwd(payload, eff_env)
    identity = resolve_session_identity(
        payload, eff_env, state_dir=state_dir, cwd=cwd,
        persist=(norm_event == "session-start"), now_epoch=now_epoch, exclude_paths=exclude_paths,
    )
    # Every hook event counts as activity, so pruning spares sessions whose rollover
    # state lives in a profile directory apart from the identity records.
    touch_session_identity(identity.session_id, state_dir=state_dir, now_epoch=now_epoch)
    if identity.role == "delegate":
        return {}
    launch_cwd = identity.launch_cwd
    has_explicit_cwd = bool(
        (isinstance(payload.get("cwd"), str) and str(payload.get("cwd")).strip())
        or (isinstance(payload.get("workspacePaths"), list) and payload.get("workspacePaths"))
        or (isinstance(payload.get("workspace"), dict) and payload.get("workspace", {}).get("current_dir"))
        or (isinstance(payload.get("workspace"), dict) and payload.get("workspace", {}).get("project_dir"))
    )
    pane_id = str(eff_env.get("HERDR_PANE_ID") or "")
    herdr_session = str(eff_env.get("HERDR_SESSION") or "")
    from .workspace_profiles import get_active_workspace_profile

    active_profile = get_active_workspace_profile()
    profile = active_profile.name if active_profile is not None else str(eff_env.get("PITLOOP_PROFILE") or "")

    # Never interfere with explicitly excluded workspace roots, executors, or critics.
    # For subagent-start/stop payloads that omit cwd, keep exclude_paths active against
    # the fallback cwd and check the explicit launch role without falsely skipping on an
    # unrelated process cwd.
    if _is_excluded_cwd(launch_cwd, exclude_paths, eff_env):
        return {}
    if norm_event in ("subagent-start", "subagent-stop") and not has_explicit_cwd:
        persisted = load_session_identity(identity.session_id, state_dir=state_dir) if identity.session_id else None
        if (persisted is not None and identity.role != "planner") or (
            _launch_role(eff_env) in ("executor", "critic", "delegate")
        ):
            return {}
    elif identity.role != "planner":
        return {}

    # 1. SessionStart / PreInvocation: inject staged handoff synchronously into fresh session
    if norm_event == "session-start":
        current_sid = _extract_session_id(payload)
        pending = _consume_pending_handoff(
            pending_dir=eff_pending_dir, cwd=launch_cwd, pane_id=pane_id,
            session_id=current_sid, now_epoch=now_epoch,
            profile=profile, herdr_session=herdr_session, harness=norm_harness,
        )
        budget = int(max_session_start_chars) if int(max_session_start_chars) > 0 else _SESSION_START_MAX_CHARS
        banner = ""
        if pending:
            try:
                hpath = Path(str(pending.get("handoff_path") or ""))
                handoff_text = (
                    hpath.read_text(encoding="utf-8", errors="replace").strip() if hpath.is_file() else ""
                )
            except OSError:
                handoff_text = ""
            if handoff_text:
                active = policy()
                values = {"handoff_path": str(hpath)}
                prefix = ""
                if pending.get("is_fallback") is True or _FALLBACK_MARKER in handoff_text[:200].lower():
                    prefix = _render_rollover_block(
                        active.fallback_warning_template, _CORE_FALLBACK_WARNING,
                        "fallback_warning_template", values,
                    )
                prefix += _render_rollover_block(
                    active.session_start_prefix_template, _CORE_SESSION_START_PREFIX,
                    "session_start_prefix_template", values,
                )
                banner = _fit_handoff(prefix, handoff_text, hpath, budget)
        if extra_context_files and _claim_extra_context(
            norm_harness, current_sid, eff_pending_dir,
        ):
            extras = _load_extra_sections(extra_context_files, launch_cwd)
            if extras:
                banner = _append_extra_sections(banner, extras, budget)
        banner = banner[:budget]
        if not banner:
            return {}
        if norm_harness == "agy":
            return {
                "injectSteps": [
                    {"systemMessage": {"systemMessage": banner}}
                ]
            }
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": banner,
            }
        }

    session_id = _extract_session_id(payload)
    if not session_id:
        return {}

    # 2. SubagentStart / SubagentStop
    if norm_event == "subagent-start":
        agent_id = str(payload.get("agent_id") or payload.get("subagent_id") or f"sub-{os.getpid()}").strip()
        agent_type = str(payload.get("agent_type") or "subagent")
        record_subagent_start(session_id, agent_id, agent_type=agent_type, state_dir=eff_state_dir, now_epoch=now_epoch)
        return {}

    if norm_event == "subagent-stop":
        agent_id = str(payload.get("agent_id") or payload.get("subagent_id") or "").strip()
        if agent_id:
            record_subagent_stop(session_id, agent_id, state_dir=eff_state_dir, now_epoch=now_epoch)
        return {}

    # 3. Stop event (planners/interactive sessions only; executors/critics/excluded paths already exited above)
    if norm_harness == "agy":
        term_reason = str(payload.get("terminationReason") or "").upper()
        if term_reason in ("ERROR", "USER_CANCELED"):
            return {}
        # Antigravity natively reports fullyIdle=False while subagents/background tasks run!
        if payload.get("fullyIdle") is False:
            record_subagent_start(
                session_id, "agy-background-task", agent_type="agy_background",
                state_dir=eff_state_dir, now_epoch=now_epoch,
            )
        elif payload.get("fullyIdle") is True:
            record_subagent_stop(
                session_id, "agy-background-task",
                state_dir=eff_state_dir, now_epoch=now_epoch,
            )

    transcript_path = _extract_transcript_path(payload)
    pct, ctx_meta = _read_context_pct(
        session_id, payload, transcript_path, ctx_dirs=ctx_dirs, now_epoch=now_epoch,
        ctx_file_prefixes=ctx_file_prefixes,
        context_window_tokens=context_window_tokens,
        claude_settings_path=claude_settings_path,
    )
    role_hint = str(eff_env.get("PITLOOP_SESSION_ROLE") or ctx_meta.get("session_name") or "").strip()
    pane_id = pane_id or str(ctx_meta.get("pane_id") or "")
    herdr_session = str(eff_env.get("HERDR_SESSION") or ctx_meta.get("herdr_session") or "")

    context_tokens: int | None = _first_positive_int(ctx_meta, ("context_tokens",)) or None
    if context_tokens is None and max_context_tokens > 0 and pct > 0:
        # Percentage-only telemetry: estimate the size from the best known window.
        window = _first_positive_int(ctx_meta, ("context_window_tokens",)) or _resolve_context_window(
            context_window_tokens, _model_name(ctx_meta.get("model")), claude_settings_path,
        )
        context_tokens = int(round(pct * window / 100))

    hpath_candidate = _next_handoff_path(
        launch_cwd, norm_harness, handoff_dirs=handoff_dirs, role_hint=role_hint,
    )
    decision = evaluate_rollover_stop(
        session_id,
        context_pct=pct,
        threshold_pct=threshold_pct,
        hard_cap_pct=hard_cap_pct,
        max_leeway_sec=max_leeway_sec,
        handoff_path=str(hpath_candidate),
        state_dir=eff_state_dir,
        now_epoch=now_epoch,
        context_tokens=context_tokens,
        max_context_tokens=max_context_tokens,
    )

    if decision.action in ("noop", "allow", "defer_for_subagents"):
        return {}

    if decision.action == "request_handoff":
        target_path = decision.handoff_path or str(hpath_candidate)
        reason = _render_rollover_text(
            policy().request_handoff_template, _CORE_REQUEST_HANDOFF, "request_handoff_template",
            {"pct": pct, "threshold_pct": threshold_pct, "target_path": target_path},
        )
        if norm_harness == "agy":
            return {"decision": "continue", "reason": reason}
        return {"decision": "block", "reason": reason}

    if decision.action == "trigger_clear":
        ok_clear, _ = can_execute_clear(session_id, state_dir=eff_state_dir, now_epoch=now_epoch)
        if not ok_clear:
            return {}
        target = Path(decision.handoff_path or str(hpath_candidate))
        found = _find_recent_handoff(
            cwd=launch_cwd, target_path=target, handoff_dirs=handoff_dirs,
            since_epoch=decision.requested_at, role_hint=role_hint, rollover_policy=policy(),
        )
        is_fallback = found is None
        if found is not None:
            target = found
        else:
            if target.is_file() and target.stat().st_size >= _MIN_HANDOFF_BYTES:
                target = hpath_candidate  # never overwrite an existing stale handoff
            _write_fallback_handoff(
                target, norm_harness, launch_cwd, transcript_path=transcript_path,
                role_hint=role_hint, pane_id=pane_id, rollover_policy=policy(),
            )
        _stage_pending_handoff(
            pending_dir=eff_pending_dir,
            harness=norm_harness,
            cwd=launch_cwd,
            pane_id=pane_id,
            handoff_path=target,
            session_id=session_id,
            now_epoch=now_epoch,
            is_fallback=is_fallback,
            profile=profile,
            herdr_session=herdr_session,
        )
        if spawn_clear and pane_id:
            if clear_spawner is not None:
                clear_spawner(
                    harness=norm_harness,
                    pane_id=pane_id,
                    herdr_session=herdr_session,
                    handoff_path=str(target),
                    pending_dir=eff_pending_dir,
                    session_id=session_id, state_dir=eff_state_dir, profile=profile, cwd=launch_cwd,
                )
            else:
                bin_cmd = [pitloop_bin] if pitloop_bin else [sys.executable, "-m", "pitloop.cli"]
                argv = [
                    *bin_cmd, "rollover", "pane-clear",
                    "--harness", norm_harness,
                    "--pane", pane_id,
                    "--handoff", str(target),
                    "--state-dir", str(eff_state_dir),
                    "--session-id", session_id,
                    "--cwd", launch_cwd,
                ]
                if profile:
                    # Workspace profile is a global CLI option, before the command.
                    argv[len(bin_cmd):len(bin_cmd)] = ["--profile", profile]
                if herdr_session:
                    argv.extend(["--herdr-session", herdr_session])
                subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
        return {}

    return {}


def _managed_command(value: Any, pitloop_bin: str = "pitloop") -> bool:
    if not isinstance(value, str):
        return False
    try:
        words = shlex.split(value)
    except ValueError:
        return False
    return (len(words) >= 3
            and (words[0] == pitloop_bin or Path(words[0]).name in ("pitloop", "ocx2", "ocx"))
            and words[1:3] in (["rollover", "handle"], ["hook", "--event"]))


def _is_pitloop_hook_entry(entry: Any, pitloop_bin: str = "pitloop") -> bool:
    if isinstance(entry, dict):
        if _managed_command(entry.get("command"), pitloop_bin):
            return True
        nested = entry.get("hooks")
        return bool(isinstance(nested, list) and nested
                    and all(_is_pitloop_hook_entry(h, pitloop_bin) for h in nested))
    return False


def _reconcile_event(entries: list[Any], command: str, *, pitloop_bin: str,
                     uninstall: bool, exclude_paths: Sequence[str], flat: bool = False) -> list[Any]:
    """Keep user commands and exactly one managed handler, preferring unified hooks."""
    managed: list[dict[str, Any]] = []
    def clean(items: list[Any]) -> list[Any]:
        kept = []
        for item in items:
            if isinstance(item, dict) and _managed_command(item.get("command"), pitloop_bin):
                if uninstall and shlex.split(item["command"])[1:3] == ["hook", "--event"]:
                    kept.append(item)
                else:
                    managed.append(item)
            elif isinstance(item, dict) and isinstance(item.get("hooks"), list):
                nested = clean(item["hooks"])
                if nested or not item["hooks"]:
                    kept.append({**item, "hooks": nested})
            else:
                kept.append(item)
        return kept
    kept = clean(entries)
    if uninstall:
        return kept
    unified = next((item for item in managed
                    if shlex.split(item["command"])[1:3] == ["hook", "--event"]), None)
    handler = dict(unified) if unified else {"type": "command", "command": command, "timeout": 10}
    if unified and exclude_paths:
        words = shlex.split(handler["command"])
        stripped = []
        index = 0
        while index < len(words):
            if words[index] == "--exclude-path":
                index += 2
            elif words[index].startswith("--exclude-path="):
                index += 1
            else:
                stripped.append(words[index])
                index += 1
        suffix = stripped[-2:] == ["||", "true"]
        if suffix:
            stripped = stripped[:-2]
        handler["command"] = shlex.join(stripped) + _format_exclude_flags(exclude_paths) + (" || true" if suffix else "")
    kept.append(handler if flat else {"matcher": "", "hooks": [handler]})
    return kept


def _format_exclude_flags(exclude_paths: Sequence[str]) -> str:
    parts: list[str] = []
    for raw in exclude_paths:
        val = str(raw).strip()
        if val:
            parts.append(f"--exclude-path {shlex.quote(val)}")
    return (" " + " ".join(parts)) if parts else ""


def _merge_claude_or_codex_hooks(
    existing: dict[str, Any],
    *,
    harness: str,
    pitloop_cmd: str,
    uninstall: bool,
    exclude_paths: Sequence[str] = (),
) -> dict[str, Any]:
    updated = json.loads(json.dumps(existing)) if existing else {}
    hooks = updated.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
        updated["hooks"] = hooks

    events = (
        ("Stop", "SubagentStart", "SubagentStop", "SessionStart")
        if harness == "claude"
        else ("Stop", "SessionStart")
    )
    event_flag = {
        "Stop": "stop",
        "SubagentStart": "subagent-start",
        "SubagentStop": "subagent-stop",
        "SessionStart": "session-start",
    }
    ex_flags = _format_exclude_flags(exclude_paths)
    pitloop_bin = shlex.split(pitloop_cmd)[0]
    for ev in events:
        current = hooks.get(ev, [])
        cmd = f"{pitloop_cmd} rollover handle --harness {harness} --event {event_flag[ev]}{ex_flags} || true"
        cleaned = _reconcile_event(current if isinstance(current, list) else [], cmd,
                                   pitloop_bin=pitloop_bin, uninstall=uninstall, exclude_paths=exclude_paths)
        if cleaned:
            hooks[ev] = cleaned
        else:
            hooks.pop(ev, None)
    return updated


def _merge_agy_hooks(
    existing: dict[str, Any],
    *,
    pitloop_cmd: str,
    uninstall: bool,
    exclude_paths: Sequence[str] = (),
) -> dict[str, Any]:
    updated = json.loads(json.dumps(existing)) if existing else {}
    updated.pop(_AGY_HOOK_GROUP_NAME, None)
    group = updated.get("pitloop")
    if not isinstance(group, dict):
        if uninstall:
            return updated
        group = {"enabled": True}
        updated[_AGY_HOOK_GROUP_NAME] = group
    ex_flags = _format_exclude_flags(exclude_paths)
    for event, flag in (("Stop", "stop"), ("SessionStart", "session-start"), ("PreInvocation", "session-start")):
        cmd = f"{pitloop_cmd} rollover handle --harness agy --event {flag}{ex_flags} || true"
        entries = group.get(event, [])
        # Removing rollover integration must preserve unified lifecycle handlers.
        if uninstall:
            entries = [e for e in entries if not (isinstance(e, dict)
                       and _managed_command(e.get("command"), shlex.split(pitloop_cmd)[0])
                       and shlex.split(e["command"])[1:3] == ["rollover", "handle"])]
        else:
            entries = _reconcile_event(entries, cmd, pitloop_bin=shlex.split(pitloop_cmd)[0],
                                       uninstall=False, exclude_paths=exclude_paths, flat=True)
        if entries:
            group[event] = entries
        else:
            group.pop(event, None)
    return updated


def install_harness_hooks(
    *,
    home_dir: Path | None = None,
    pitloop_bin: str = "pitloop",
    harnesses: Sequence[str] | None = None,
    apply: bool = False,
    uninstall: bool = False,
    exclude_paths: Sequence[str] = (),
    which_fn: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """Install or uninstall native Pitloop rollover hooks across Claude, Antigravity, and Codex."""
    home = Path.home() if home_dir is None else Path(home_dir)
    if harnesses:
        selected = []
        for h in harnesses:
            norm = h.strip().lower()
            if norm not in SUPPORTED_ROLLOVER_HARNESSES:
                raise ValueError(f"Unsupported harness {h!r}; expected one of {SUPPORTED_ROLLOVER_HARNESSES}")
            if norm not in selected:
                selected.append(norm)
    else:
        selected = [h for h in SUPPORTED_ROLLOVER_HARNESSES if which_fn(h) is not None]
        if not selected:
            selected = list(SUPPORTED_ROLLOVER_HARNESSES)

    pitloop_cmd = shlex.quote(pitloop_bin)
    targets = {
        "claude": home / ".claude" / "settings.json",
        "agy": home / ".gemini" / "config" / "hooks.json",
        "codex": home / ".codex" / "hooks.json",
    }
    actions: list[dict[str, Any]] = []
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    for harness in selected:
        target = targets[harness]
        existed = target.is_file()
        existing: dict[str, Any] = {}
        if existed:
            raw = target.read_text(encoding="utf-8")
            existing = json.loads(raw) if raw.strip() else {}
            if not isinstance(existing, dict):
                raise ValueError(f"Expected JSON object in {target}")
        if harness == "agy":
            new_doc = _merge_agy_hooks(
                existing, pitloop_cmd=pitloop_cmd, uninstall=uninstall, exclude_paths=exclude_paths,
            )
        else:
            new_doc = _merge_claude_or_codex_hooks(
                existing, harness=harness, pitloop_cmd=pitloop_cmd, uninstall=uninstall, exclude_paths=exclude_paths,
            )
        old_json = json.dumps(existing, indent=2, sort_keys=True)
        new_json = json.dumps(new_doc, indent=2, sort_keys=True)
        changed = old_json != new_json
        backup_path: str | None = None
        if apply and changed:
            if existed:
                bpath = target.parent / f"{target.name}.pre-pitloop-{stamp}"
                shutil.copy2(target, bpath)
                backup_path = str(bpath)
            _atomic_write_json(target, new_doc)
        actions.append({
            "harness": harness,
            "path": str(target),
            "existed_before": existed,
            "changed": changed,
            "applied": bool(apply and changed),
            "mode": "uninstall" if uninstall else "install",
            "backup_path": backup_path,
        })

    return {
        "dry_run": not apply,
        "uninstall": uninstall,
        "harnesses": selected,
        "actions": actions,
    }
