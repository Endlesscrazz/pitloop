"""Subagent-aware context rollover state machine with leeway and immediate drain."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from dataclasses import asdict, dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Literal, cast

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows fallback
    _fcntl = None

RolloverPhase = Literal["NONE", "DEFERRED_SUBAGENT", "HANDOFF_REQUESTED", "ROLLING_OVER"]
RolloverAction = Literal["noop", "defer_for_subagents", "request_handoff", "trigger_clear"]

DEFAULT_THRESHOLD_PCT = 48
DEFAULT_HARD_CAP_PCT = 75
DEFAULT_MAX_LEEWAY_SEC = 600.0
DEFAULT_STALE_SUBAGENT_SEC = 900.0
DEFAULT_ROLLOVER_COOLDOWN_SEC = 180.0
DEFAULT_HANDOFF_TIMEOUT_SEC = 600.0
DEFAULT_IDENTITY_RETENTION_SEC = 14 * 86400.0
DEFAULT_PRUNE_INTERVAL_SEC = 3600.0

_LOCK_SHARD_COUNT = 32
_PRUNE_STAMP_NAME = ".last_prune"

_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")


def default_identity_state_dir() -> Path:
    """Keep globally unique birth identities reachable before profile selection."""
    env_dir = (os.environ.get("PITLOOP_ROLLOVER_STATE_DIR") or os.environ.get("OCX_ROLLOVER_STATE_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    return base / "ocx" / "rollover"


def default_rollover_state_dir() -> Path:
    if (os.environ.get("PITLOOP_ROLLOVER_STATE_DIR") or os.environ.get("OCX_ROLLOVER_STATE_DIR") or "").strip():
        return default_identity_state_dir()
    from .workspace_profiles import get_active_workspace_profile, resolve_workspace_profile

    profile = get_active_workspace_profile()
    profile_name = (os.environ.get("PITLOOP_PROFILE") or "").strip()
    if profile is None and profile_name:
        profile = resolve_workspace_profile(explicit=profile_name)
    if profile is not None:
        return profile.db_path.parent / "rollover"
    return default_identity_state_dir()


def _safe_key(value: str) -> str:
    cleaned = _SAFE_KEY_RE.sub("_", value.strip())
    if not cleaned or cleaned in (".", ".."):
        raise ValueError(f"Invalid rollover identifier: {value!r}")
    return cleaned[:120]


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
        os.replace(tmp_path, target)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _session_state_path(state_dir: Path, session_id: str) -> Path:
    return state_dir / "sessions" / f"{_safe_key(session_id)}.json"


def _lock_shard(session_id: str) -> int:
    """Map a session to a lock shard that every process agrees on (never the salted hash())."""
    digest = hashlib.sha256(_safe_key(session_id).encode("utf-8")).hexdigest()
    return int(digest, 16) % _LOCK_SHARD_COUNT


@contextlib.contextmanager
def _session_lock(state_dir: Path, session_id: str) -> Iterator[None]:
    """Serialize read-modify-write transitions on a session state file across concurrent hooks.

    Sessions share a fixed pool of shard locks so lock files stay bounded. Shards are not
    reentrant: never take a second session lock while holding one.
    """
    lock_path = state_dir / "locks" / f"shard-{_lock_shard(session_id):02d}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        if _fcntl is not None:
            _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX)
        try:
            yield
        finally:
            if _fcntl is not None:
                _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)


def _subagent_dir(state_dir: Path, session_id: str) -> Path:
    return state_dir / "subagents" / _safe_key(session_id)


def _subagent_file(state_dir: Path, session_id: str, agent_id: str) -> Path:
    return _subagent_dir(state_dir, session_id) / f"{_safe_key(agent_id)}.json"


@dataclass(frozen=True)
class SessionIdentity:
    session_id: str
    role: Literal["planner", "executor", "critic", "delegate"]
    launch_cwd: str
    recorded_at: float


def load_session_identity(
    session_id: str, *, state_dir: Path | None = None,
) -> SessionIdentity | None:
    """Read birth identity without creating state directories or lock files."""
    root = default_identity_state_dir() if state_dir is None else Path(state_dir)
    try:
        data = _read_json(root / "identities" / f"{_safe_key(session_id)}.json")
        role = data.get("role")
        launch_cwd = data.get("launch_cwd")
        recorded_at = data.get("recorded_at")
        if (
            data.get("session_id") != session_id
            or role not in ("planner", "executor", "critic", "delegate")
            or not isinstance(launch_cwd, str) or not launch_cwd.strip()
            or isinstance(recorded_at, bool) or not isinstance(recorded_at, (int, float))
            or not math.isfinite(recorded_at)
        ):
            return None
        return SessionIdentity(
            session_id, cast(Literal["planner", "executor", "critic", "delegate"], role),
            launch_cwd, float(recorded_at),
        )
    except (OSError, ValueError, OverflowError):
        return None


def touch_session_identity(
    session_id: str, *, state_dir: Path | None = None, now_epoch: float | None = None,
) -> None:
    """Mark an existing birth record as recently active; never creates or rewrites it."""
    root = default_identity_state_dir() if state_dir is None else Path(state_dir)
    now = time.time() if now_epoch is None else float(now_epoch)
    with contextlib.suppress(OSError, ValueError, OverflowError):
        os.utime(root / "identities" / f"{_safe_key(session_id)}.json", (now, now))


def record_session_identity(
    session_id: str, *, role: str, launch_cwd: str, state_dir: Path | None = None,
    now_epoch: float | None = None,
) -> SessionIdentity:
    """Freeze session birth identity once, independently of rollover transitions."""
    root = default_identity_state_dir() if state_dir is None else Path(state_dir)
    identity = _record_session_identity_locked(
        session_id, role=role, launch_cwd=launch_cwd, root=root, now_epoch=now_epoch,
    )
    # Outside the shard lock: pruning takes other sessions' locks, possibly on the same shard.
    _maybe_prune_rollover_state(root, now_epoch=now_epoch, keep_session_id=session_id)
    return identity


def _record_session_identity_locked(
    session_id: str, *, role: str, launch_cwd: str, root: Path, now_epoch: float | None,
) -> SessionIdentity:
    with _session_lock(root, session_id):
        path = root / "identities" / f"{_safe_key(session_id)}.json"
        existing = load_session_identity(session_id, state_dir=root)
        if existing is not None:
            touch_session_identity(session_id, state_dir=root, now_epoch=now_epoch)
            return existing
        if role not in ("planner", "executor", "critic", "delegate"):
            raise ValueError(f"Invalid session role: {role!r}")
        if not isinstance(launch_cwd, str) or not launch_cwd.strip():
            raise ValueError("Session launch_cwd must be a non-empty string")
        recorded_at = time.time() if now_epoch is None else float(now_epoch)
        if not math.isfinite(recorded_at):
            raise ValueError("Session recorded_at must be finite")
        identity = SessionIdentity(
            session_id, cast(Literal["planner", "executor", "critic", "delegate"], role),
            launch_cwd.strip(), recorded_at,
        )
        # os.replace overwrites a corrupt or invalid record in one step.
        _atomic_write_json(path, asdict(identity))
        if now_epoch is not None:
            # Keep the file's activity time on the same clock as the record.
            touch_session_identity(session_id, state_dir=root, now_epoch=recorded_at)
        return identity


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _last_activity(state_dir: Path, key: str) -> float | None:
    """Newest mtime across a session's identity, rollover state, and subagent records."""
    paths = [state_dir / "identities" / f"{key}.json", state_dir / "sessions" / f"{key}.json"]
    with contextlib.suppress(OSError):
        paths.extend((state_dir / "subagents" / key).glob("*.json"))
    return max((stamp for stamp in map(_mtime, paths) if stamp is not None), default=None)


def prune_stale_rollover_state(
    state_dir: Path,
    *,
    now_epoch: float | None = None,
    max_age_sec: float = DEFAULT_IDENTITY_RETENTION_SEC,
    keep_session_id: str | None = None,
) -> int:
    """Delete identity and state JSON of sessions idle longer than max_age_sec.

    Returns the number of files removed. Lock files are never touched.
    """
    root = Path(state_dir)
    cutoff = (time.time() if now_epoch is None else float(now_epoch)) - max_age_sec
    keep = _safe_key(keep_session_id) if keep_session_id else None
    keys: set[str] = set()
    for folder in ("identities", "sessions"):
        with contextlib.suppress(OSError):
            keys.update(
                path.stem for path in (root / folder).glob("*.json") if not path.name.startswith(".")
            )
    keys.discard(keep or "")

    removed = 0
    for key in sorted(keys):
        activity = _last_activity(root, key)
        if activity is None or activity >= cutoff:
            continue
        try:
            with _session_lock(root, key):
                # Re-check under the lock: the session may have resumed since the scan.
                activity = _last_activity(root, key)
                if activity is None or activity >= cutoff:
                    continue
                for folder in ("identities", "sessions"):
                    try:
                        (root / folder / f"{key}.json").unlink()
                    except OSError:
                        continue
                    removed += 1
        except (OSError, ValueError):
            continue
    return removed


def _maybe_prune_rollover_state(
    state_dir: Path, *, now_epoch: float | None, keep_session_id: str,
) -> None:
    """Best-effort pruning, at most once per DEFAULT_PRUNE_INTERVAL_SEC."""
    now = time.time() if now_epoch is None else float(now_epoch)
    stamp = state_dir / "locks" / _PRUNE_STAMP_NAME
    try:
        last = _mtime(stamp)
        # A stamp from the future (clock step) must not disable pruning.
        if last is not None and 0.0 <= now - last < DEFAULT_PRUNE_INTERVAL_SEC:
            return
        stamp.touch()
        os.utime(stamp, (now, now))
        prune_stale_rollover_state(state_dir, now_epoch=now, keep_session_id=keep_session_id)
    except (OSError, ValueError, OverflowError):
        pass


@dataclass(frozen=True)
class RolloverDecision:
    session_id: str
    action: RolloverAction
    phase: RolloverPhase
    reason: str
    context_pct: int
    active_subagents: tuple[str, ...]
    deferred_elapsed_sec: float = 0.0
    handoff_path: str | None = None
    requested_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["active_subagents"] = list(self.active_subagents)
        return payload


def list_active_subagents(
    session_id: str,
    *,
    state_dir: Path | None = None,
    now_epoch: float | None = None,
    stale_after_sec: float = DEFAULT_STALE_SUBAGENT_SEC,
) -> list[dict[str, Any]]:
    """List live subagents for a session, automatically pruning stale entries."""
    root = default_rollover_state_dir() if state_dir is None else Path(state_dir)
    sdir = _subagent_dir(root, session_id)
    if not sdir.is_dir():
        return []
    now = time.time() if now_epoch is None else float(now_epoch)
    active: list[dict[str, Any]] = []
    for entry in sorted(sdir.iterdir()):
        if not entry.is_file() or entry.suffix != ".json" or entry.name.startswith("."):
            continue
        data = _read_json(entry)
        started_at = float(data.get("started_at") or 0.0)
        if started_at <= 0.0 or (stale_after_sec > 0 and (now - started_at) > stale_after_sec):
            entry.unlink(missing_ok=True)
            continue
        active.append({
            "agent_id": str(data.get("agent_id") or entry.stem),
            "agent_type": str(data.get("agent_type") or "subagent"),
            "started_at": started_at,
        })
    return active


def record_subagent_start(
    session_id: str,
    agent_id: str,
    *,
    agent_type: str = "subagent",
    state_dir: Path | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Record one running subagent in its own atomic file (race-free for parallel subagents)."""
    root = default_rollover_state_dir() if state_dir is None else Path(state_dir)
    now = time.time() if now_epoch is None else float(now_epoch)
    payload = {
        "session_id": session_id,
        "agent_id": agent_id,
        "agent_type": agent_type,
        "started_at": now,
    }
    _atomic_write_json(_subagent_file(root, session_id, agent_id), payload)
    active = list_active_subagents(session_id, state_dir=root, now_epoch=now)
    return {
        "session_id": session_id,
        "agent_id": agent_id,
        "active_count": len(active),
        "active_subagents": [a["agent_id"] for a in active],
    }


def record_subagent_stop(
    session_id: str,
    agent_id: str,
    *,
    state_dir: Path | None = None,
    now_epoch: float | None = None,
    stale_after_sec: float = DEFAULT_STALE_SUBAGENT_SEC,
) -> dict[str, Any]:
    """Remove a finished subagent and report whether a deferred rollover is now ready to drain."""
    root = default_rollover_state_dir() if state_dir is None else Path(state_dir)
    now = time.time() if now_epoch is None else float(now_epoch)
    _subagent_file(root, session_id, agent_id).unlink(missing_ok=True)
    with _session_lock(root, session_id):
        active = list_active_subagents(
            session_id, state_dir=root, now_epoch=now, stale_after_sec=stale_after_sec,
        )
        st_path = _session_state_path(root, session_id)
        st = _read_json(st_path)
        phase = str(st.get("phase") or "NONE")
        drain_ready = (phase == "DEFERRED_SUBAGENT") and (len(active) == 0)
        if drain_ready:
            st["drain_ready"] = True
            st["drained_at"] = now
            _atomic_write_json(st_path, st)
    return {
        "session_id": session_id,
        "agent_id": agent_id,
        "active_count": len(active),
        "active_subagents": [a["agent_id"] for a in active],
        "phase": phase,
        "drain_ready": drain_ready,
    }


def evaluate_rollover_stop(
    session_id: str,
    *,
    context_pct: int,
    threshold_pct: int = DEFAULT_THRESHOLD_PCT,
    hard_cap_pct: int = DEFAULT_HARD_CAP_PCT,
    max_leeway_sec: float = DEFAULT_MAX_LEEWAY_SEC,
    stale_subagent_sec: float = DEFAULT_STALE_SUBAGENT_SEC,
    handoff_path: str | None = None,
    state_dir: Path | None = None,
    now_epoch: float | None = None,
    context_tokens: int | None = None,
    max_context_tokens: int = 0,
) -> RolloverDecision:
    """Evaluate a planner Stop event with subagent leeway and immediate drain-on-finish.

    A positive max_context_tokens adds an absolute ceiling beside threshold_pct; the first
    one reached triggers. The hard cap scales by the same hard_cap_pct / threshold_pct ratio.
    """
    if threshold_pct < 1 or hard_cap_pct < threshold_pct:
        raise ValueError("Require 1 <= threshold_pct <= hard_cap_pct")
    if max_leeway_sec < 0:
        raise ValueError("max_leeway_sec must be non-negative")
    if type(max_context_tokens) is not int or max_context_tokens < 0:
        raise ValueError("max_context_tokens must be a non-negative integer")
    if context_tokens is not None and (type(context_tokens) is not int or context_tokens < 0):
        raise ValueError("context_tokens must be a non-negative integer or None")

    root = default_rollover_state_dir() if state_dir is None else Path(state_dir)
    now = time.time() if now_epoch is None else float(now_epoch)
    with _session_lock(root, session_id):
        return _evaluate_rollover_stop_locked(
            session_id,
            root=root,
            now=now,
            context_pct=context_pct,
            threshold_pct=threshold_pct,
            hard_cap_pct=hard_cap_pct,
            max_leeway_sec=max_leeway_sec,
            stale_subagent_sec=stale_subagent_sec,
            handoff_path=handoff_path,
            context_tokens=context_tokens,
            max_context_tokens=max_context_tokens,
        )


def _evaluate_rollover_stop_locked(
    session_id: str,
    *,
    root: Path,
    now: float,
    context_pct: int,
    threshold_pct: int,
    hard_cap_pct: int,
    max_leeway_sec: float,
    stale_subagent_sec: float,
    handoff_path: str | None,
    context_tokens: int | None = None,
    max_context_tokens: int = 0,
) -> RolloverDecision:
    st_path = _session_state_path(root, session_id)
    st = _read_json(st_path)

    over_threshold = context_pct >= threshold_pct
    over_hard_cap = context_pct >= hard_cap_pct
    threshold_text = f"{context_pct}% (>= {threshold_pct}%)"
    hard_cap_used, hard_cap_limit = f"{context_pct}%", f"{hard_cap_pct}%"
    token_state: dict[str, int] = {}
    if max_context_tokens > 0 and context_tokens is not None:
        hard_cap_tokens = max(
            max_context_tokens, int(round(max_context_tokens * hard_cap_pct / max(1, threshold_pct))),
        )
        if context_tokens >= max_context_tokens:
            token_state = {"context_tokens": context_tokens, "max_context_tokens": max_context_tokens}
            if not over_threshold:
                threshold_text = (
                    f"{context_pct}% with {context_tokens} tokens (>= max_context_tokens {max_context_tokens})"
                )
            over_threshold = True
        if context_tokens >= hard_cap_tokens:
            if not over_hard_cap:
                hard_cap_used = f"{context_pct}% with {context_tokens} tokens"
                hard_cap_limit = f"{hard_cap_tokens} tokens, scaled from max_context_tokens {max_context_tokens}"
            over_hard_cap = True

    def save_state(state: dict[str, Any]) -> None:
        # Token fields describe this evaluation only; never keep them from an earlier one.
        for key in ("context_tokens", "max_context_tokens"):
            state.pop(key, None)
        state.update(token_state)
        _atomic_write_json(st_path, state)

    active = list_active_subagents(
        session_id, state_dir=root, now_epoch=now, stale_after_sec=stale_subagent_sec,
    )
    active_ids = tuple(a["agent_id"] for a in active)

    phase: RolloverPhase = st.get("phase", "NONE")
    if phase not in ("NONE", "DEFERRED_SUBAGENT", "HANDOFF_REQUESTED", "ROLLING_OVER"):
        phase = "NONE"
    ts = float(st.get("ts") or 0.0)
    age_s = max(0.0, now - ts) if ts > 0.0 else 0.0
    deferred_since = float(st.get("deferred_since") or 0.0)
    deferred_elapsed = max(0.0, now - deferred_since) if deferred_since > 0.0 else 0.0
    saved_handoff = str(st.get("handoff_path") or handoff_path or "") or None

    # 1. Handle ROLLING_OVER phase: never abandon rollover if a subagent woke the planner.
    if phase == "ROLLING_OVER":
        if active_ids and not over_hard_cap and deferred_elapsed < max_leeway_sec:
            new_deferred_since = deferred_since if deferred_since > 0.0 else now
            st.update({
                "phase": "DEFERRED_SUBAGENT",
                "deferred_since": new_deferred_since,
                "drain_ready": False,
                "ts": now,
                "pct": context_pct,
            })
            save_state(st)
            return RolloverDecision(
                session_id=session_id,
                action="defer_for_subagents",
                phase="DEFERRED_SUBAGENT",
                reason=f"Subagent(s) active during rollover ({', '.join(active_ids)}); deferring until drain",
                context_pct=context_pct,
                active_subagents=active_ids,
                deferred_elapsed_sec=max(0.0, now - new_deferred_since),
                handoff_path=saved_handoff,
            )
        if age_s < DEFAULT_ROLLOVER_COOLDOWN_SEC:
            return RolloverDecision(
                session_id=session_id,
                action="noop",
                phase="ROLLING_OVER",
                reason="Rollover already in progress",
                context_pct=context_pct,
                active_subagents=active_ids,
                deferred_elapsed_sec=deferred_elapsed,
                handoff_path=saved_handoff,
            )
        phase = "NONE"
    elif phase == "HANDOFF_REQUESTED" and age_s > DEFAULT_HANDOFF_TIMEOUT_SEC:
        phase = "NONE"

    # 2. NONE -> check threshold; if subagents are running, enter DEFERRED_SUBAGENT leeway.
    if phase == "NONE":
        if not over_threshold:
            return RolloverDecision(
                session_id=session_id,
                action="noop",
                phase="NONE",
                reason=f"Context {context_pct}% below threshold {threshold_pct}%",
                context_pct=context_pct,
                active_subagents=active_ids,
                handoff_path=saved_handoff,
            )
        if active_ids and not over_hard_cap:
            st = {
                "session_id": session_id,
                "phase": "DEFERRED_SUBAGENT",
                "deferred_since": now,
                "drain_ready": False,
                "handoff_path": saved_handoff,
                "pct": context_pct,
                "ts": now,
            }
            save_state(st)
            return RolloverDecision(
                session_id=session_id,
                action="defer_for_subagents",
                phase="DEFERRED_SUBAGENT",
                reason=(
                    f"Context reached {threshold_text}, but {len(active_ids)} "
                    f"subagent(s) still working; granting leeway up to {int(max_leeway_sec)}s"
                ),
                context_pct=context_pct,
                active_subagents=active_ids,
                deferred_elapsed_sec=0.0,
                handoff_path=saved_handoff,
            )
        reason = (
            f"Context reached hard cap {hard_cap_used} (>= {hard_cap_limit})"
            if active_ids
            else f"Context reached {threshold_text}"
        )
        st = {
            "session_id": session_id,
            "phase": "HANDOFF_REQUESTED",
            "deferred_since": 0.0,
            "handoff_path": saved_handoff,
            "requested_at": now,
            "pct": context_pct,
            "ts": now,
        }
        save_state(st)
        return RolloverDecision(
            session_id=session_id,
            action="request_handoff",
            phase="HANDOFF_REQUESTED",
            reason=reason,
            context_pct=context_pct,
            active_subagents=active_ids,
            handoff_path=saved_handoff,
            requested_at=now,
        )

    # 3. DEFERRED_SUBAGENT -> stay deferred while subagents work inside leeway; drain IMMEDIATELY once done!
    if phase == "DEFERRED_SUBAGENT":
        if active_ids and deferred_elapsed < max_leeway_sec and not over_hard_cap:
            st["ts"] = now
            st["pct"] = context_pct
            save_state(st)
            return RolloverDecision(
                session_id=session_id,
                action="defer_for_subagents",
                phase="DEFERRED_SUBAGENT",
                reason=(
                    f"Waiting for {len(active_ids)} active subagent(s) "
                    f"({int(deferred_elapsed)}s/{int(max_leeway_sec)}s leeway)"
                ),
                context_pct=context_pct,
                active_subagents=active_ids,
                deferred_elapsed_sec=deferred_elapsed,
                handoff_path=saved_handoff,
            )
        if not active_ids:
            trigger_reason = "subagents_drained: all subagents finished; rolling over now"
        elif over_hard_cap:
            trigger_reason = f"hard_cap_reached: context {hard_cap_used} >= {hard_cap_limit}"
        else:
            trigger_reason = f"leeway_expired: deferred {int(deferred_elapsed)}s >= {int(max_leeway_sec)}s"
        st.update({
            "phase": "HANDOFF_REQUESTED",
            "drain_ready": False,
            "handoff_path": saved_handoff,
            "requested_at": now,
            "pct": context_pct,
            "ts": now,
        })
        save_state(st)
        return RolloverDecision(
            session_id=session_id,
            action="request_handoff",
            phase="HANDOFF_REQUESTED",
            reason=trigger_reason,
            context_pct=context_pct,
            active_subagents=active_ids,
            deferred_elapsed_sec=deferred_elapsed,
            handoff_path=saved_handoff,
            requested_at=now,
        )

    # 4. HANDOFF_REQUESTED -> if new subagent started, defer; else trigger /clear!
    if active_ids and not over_hard_cap and deferred_elapsed < max_leeway_sec:
        new_deferred_since = deferred_since if deferred_since > 0.0 else now
        st.update({
            "phase": "DEFERRED_SUBAGENT",
            "deferred_since": new_deferred_since,
            "drain_ready": False,
            "pct": context_pct,
            "ts": now,
        })
        save_state(st)
        return RolloverDecision(
            session_id=session_id,
            action="defer_for_subagents",
            phase="DEFERRED_SUBAGENT",
            reason="Active subagent detected before /clear; deferring until drain",
            context_pct=context_pct,
            active_subagents=active_ids,
            deferred_elapsed_sec=max(0.0, now - new_deferred_since),
            handoff_path=saved_handoff,
        )

    req_at = float(st.get("requested_at") or st.get("ts") or 0.0) or None
    st.update({
        "phase": "ROLLING_OVER",
        "handoff_path": saved_handoff,
        "requested_at": req_at,
        "pct": context_pct,
        "ts": now,
    })
    save_state(st)
    return RolloverDecision(
        session_id=session_id,
        action="trigger_clear",
        phase="ROLLING_OVER",
        reason="Handoff saved and 0 active subagents; ready for /clear rollover",
        context_pct=context_pct,
        active_subagents=active_ids,
        deferred_elapsed_sec=deferred_elapsed,
        handoff_path=saved_handoff,
        requested_at=req_at,
    )


def can_execute_clear(
    session_id: str,
    *,
    state_dir: Path | None = None,
    now_epoch: float | None = None,
    stale_subagent_sec: float = DEFAULT_STALE_SUBAGENT_SEC,
) -> tuple[bool, str]:
    """Final safety gate for clear-worker right before sending /clear.

    If a subagent became active before /clear was sent, re-arms DEFERRED_SUBAGENT
    instead of killing the subagent or silently abandoning rollover.
    """
    root = default_rollover_state_dir() if state_dir is None else Path(state_dir)
    now = time.time() if now_epoch is None else float(now_epoch)
    with _session_lock(root, session_id):
        active = list_active_subagents(
            session_id, state_dir=root, now_epoch=now, stale_after_sec=stale_subagent_sec,
        )
        if active:
            st_path = _session_state_path(root, session_id)
            st = _read_json(st_path)
            st.update({
                "session_id": session_id,
                "phase": "DEFERRED_SUBAGENT",
                "deferred_since": float(st.get("deferred_since") or now),
                "drain_ready": False,
                "ts": now,
            })
            _atomic_write_json(st_path, st)
            ids = ", ".join(a["agent_id"] for a in active)
            return False, f"Re-armed DEFERRED_SUBAGENT: active subagent(s) still running ({ids})"
    return True, "0 active subagents; safe to /clear"


def get_rollover_status(
    session_id: str,
    *,
    state_dir: Path | None = None,
    now_epoch: float | None = None,
    stale_subagent_sec: float = DEFAULT_STALE_SUBAGENT_SEC,
) -> dict[str, Any]:
    root = default_rollover_state_dir() if state_dir is None else Path(state_dir)
    now = time.time() if now_epoch is None else float(now_epoch)
    st = _read_json(_session_state_path(root, session_id))
    active = list_active_subagents(
        session_id, state_dir=root, now_epoch=now, stale_after_sec=stale_subagent_sec,
    )
    return {
        "session_id": session_id,
        "phase": str(st.get("phase") or "NONE"),
        "pct": int(st.get("pct") or 0),
        "drain_ready": bool(st.get("drain_ready", False)),
        "deferred_since": float(st.get("deferred_since") or 0.0),
        "handoff_path": st.get("handoff_path"),
        "active_subagents": active,
    }


def render_rollover_hook_config(pitloop_bin: str = "pitloop") -> dict[str, Any]:
    """Return generic Claude Code hook configuration for subagent-aware rollover."""
    return {
        "hooks": {
            "SubagentStart": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{pitloop_bin} rollover subagent-start",
                            "timeout": 5,
                        }
                    ],
                }
            ],
            "SubagentStop": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{pitloop_bin} rollover subagent-stop",
                            "timeout": 5,
                        }
                    ],
                }
            ],
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{pitloop_bin} rollover stop-check",
                            "timeout": 10,
                        }
                    ],
                }
            ],
        }
    }
