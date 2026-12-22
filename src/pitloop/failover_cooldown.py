"""Vendor-neutral reactive-failover cooldown store and chain derivation (pure, caller-free).

What this module is
-------------------
A small JSON store that remembers "this provider family is out of quota until <time>", plus two
pure helpers that turn the harness registry into a failover chain. Nothing in the repository calls
it yet: the loop and run commands adopt it in later packets. It adds no command and no flag.

Vendor neutrality
-----------------
The module holds no vendor names, no vendor tables, no account names and no preference order.
A cooldown key and a failover chain come only from the harness registry
(`build_registry`, `resolve_harness_spec`) and from the user's configuration. A registry that registers
any name under a different provider changes every answer here, with no code change.

One bucket per provider family
------------------------------
Cooldowns are kept **per provider family, not per account**. The key never depends on the model
passed to a call, so record-with-model and lookup-without-model (and the reverse) always agree.
Cooldowns steer **executors only**; they never pick or block a reviewer.

Storage guarantees
------------------
* Fail-open reads: a missing, unreadable or corrupt file means "nothing is cooling down".
  Corrupt JSON also prints one warning on stderr.
* Locked merge-on-write: every write holds an exclusive `flock` on `<path>.lock`, re-reads the
  file, prunes expired entries, applies one change, then writes a temp file in the same directory,
  `fsync`s it and `os.replace`s it into place. Two writers for two families keep both entries.
* Where `fcntl` is unavailable (non-POSIX) the file lock is skipped and the store degrades to the
  atomic temp file + `fsync` + `os.replace` alone; a process-local lock still orders threads in one process.
* A write that fails on disk prints a warning on stderr and never raises into the caller.
* The clock is injectable (`now`) so tests never sleep.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from .harnesses import HarnessSpec, build_registry, is_executable_available, resolve_harness_spec

DEFAULT_FAILOVER_COOLDOWN_SEC: int = 1800  # 30 minutes
COOLDOWN_FILENAME = "failover-cooldowns.json"
STORE_VERSION = 1
COOLDOWN_SOURCES = ("automatic", "manual")
DEFAULT_COOLDOWN_SOURCE = "automatic"
_EXCERPT_LIMIT = 300
# A provider value that does not name one vendor; the key then falls back to the harness family.
_NOT_A_VENDOR = ("unknown", "local")
_PROCESS_LOCK = threading.Lock()


@dataclass(frozen=True)
class CooldownEntry:
    """One cooling-down provider family. Times are timezone-aware ISO 8601 strings (UTC)."""

    family: str
    executor: str
    reason: str
    recorded_at: str
    expires_at: str
    error_excerpt: str = ""
    # "automatic" (recorded from a quota error) or "manual" (a person marked the tool out of quota).
    # An entry written before this field existed loads as "automatic".
    source: str = DEFAULT_COOLDOWN_SOURCE

    def to_dict(self) -> dict[str, str]:
        return {
            "executor": self.executor, "reason": self.reason, "recorded_at": self.recorded_at,
            "expires_at": self.expires_at, "error_excerpt": self.error_excerpt, "source": self.source,
        }


# ---- keys and chains (registry only) -------------------------------------------------------------

def _effective_registry(
    custom: Mapping[str, Any] | None, registry: Mapping[str, HarnessSpec] | None,
) -> Mapping[str, HarnessSpec]:
    return build_registry(custom) if registry is None else registry


def _find_spec(harness: str, registry: Mapping[str, HarnessSpec]) -> HarnessSpec | None:
    try:
        return resolve_harness_spec(harness, registry=registry)[0]
    except ValueError:
        return None


def _family_key(harness: str, registry: Mapping[str, HarnessSpec]) -> str:
    spec = _find_spec(harness, registry)
    if spec is None:
        return (harness or "").strip().lower() if isinstance(harness, str) else ""
    provider = (spec.model_provider or "").strip().lower()
    if provider and provider not in _NOT_A_VENDOR:
        return provider
    family = (spec.family or "").strip().lower()
    if family:
        return family
    return spec.name.strip().lower()


def cooldown_family_for_harness(
    harness: str,
    *,
    model: str | None = None,
    custom: Mapping[str, Any] | None = None,
    registry: Mapping[str, HarnessSpec] | None = None,
) -> str:
    """Return the one cooldown key for `harness`, read only from its registry entry.

    Order: the harness's pinned `model_provider` (unless it is "unknown" or "local"), else its
    `family`, else its name; an unregistered name is its own key (lower-cased).

    `model` is accepted so callers can pass what they have, and it is ignored on purpose: a key
    that moved when a model appeared would make a recorded cooldown never match a later lookup.
    """
    del model  # never part of the bucket identity
    return _family_key(harness, _effective_registry(custom, registry))


def _default_available(registry: Mapping[str, HarnessSpec]) -> Callable[[str], bool]:
    """Availability of a harness NAME: its registered executable is on PATH; unknown names fail closed."""

    def available(name: str) -> bool:
        spec = _find_spec(name, registry)
        return spec is not None and is_executable_available(spec.executable)

    return available


def _canonical_name(name: Any, registry: Mapping[str, HarnessSpec]) -> str:
    if not isinstance(name, str) or not name.strip():
        return ""
    spec = _find_spec(name, registry)
    return spec.name if spec is not None else name.strip().lower()


def derive_failover_chain(
    current_executor: str,
    *,
    configured_chain: Sequence[str] | None = None,
    enabled_harnesses: Sequence[str] | None = None,
    reviewer_harness: str | None = None,
    registry: Mapping[str, HarnessSpec] | None = None,
    custom: Mapping[str, Any] | None = None,
    available_fn: Callable[[str], bool] | None = None,
) -> tuple[str, ...]:
    """Return the ordered executors to try after `current_executor` hits its quota.

    `available_fn(name)` receives a canonical harness name. By default a harness is available when
    its registered executable is on PATH, and an unregistered name is unavailable; an injected
    function may admit any name. An unavailable harness is dropped, so it never spends a hop.

    * A non-empty `configured_chain` wins and keeps the user's order. Blanks, duplicates, the
      current executor, anything in the current cooldown family, and unavailable names are dropped.
    * Otherwise the chain is `enabled_harnesses` (default: registry order) with the same drops.
      One generic tie-break applies to this derived chain only: a candidate that is the
      `reviewer_harness` (or shares its cooldown family) moves to the end, so reviewer
      independence holds whenever another available candidate exists.
    """
    effective = _effective_registry(custom, registry)
    available = available_fn if available_fn is not None else _default_available(effective)
    current_name = _canonical_name(current_executor, effective)
    current_family = _family_key(current_executor, effective) if current_name else ""
    configured = [x for x in (configured_chain or ()) if isinstance(x, str) and x.strip()]
    source = configured if configured else list(enabled_harnesses if enabled_harnesses is not None else effective)
    chain: list[str] = []
    for raw in source:
        name = _canonical_name(raw, effective)
        if not name or name == current_name or name in chain:
            continue
        if current_family and _family_key(name, effective) == current_family:
            continue
        if not available(name):
            continue
        chain.append(name)
    if not configured and reviewer_harness and isinstance(reviewer_harness, str) and reviewer_harness.strip():
        reviewer_name = _canonical_name(reviewer_harness, effective)
        reviewer_family = _family_key(reviewer_harness, effective)
        same = [n for n in chain if n == reviewer_name or _family_key(n, effective) == reviewer_family]
        chain = [n for n in chain if n not in same] + same
    return tuple(chain)


def select_healthy_failover(
    current_executor: str,
    chain: Sequence[str],
    *,
    tried_executors: Sequence[str] = (),
    cooling_down: Sequence[str] = (),
    custom: Mapping[str, Any] | None = None,
    registry: Mapping[str, HarnessSpec] | None = None,
    available_fn: Callable[[str], bool] | None = None,
) -> str | None:
    """Return the first executor in `chain` that is available and not excluded, else None.

    Excluded: the current executor and its cooldown family, every tried executor (by name and by
    family), and every `cooling_down` entry by family (a harness name or a family key both work).
    """
    effective = _effective_registry(custom, registry)
    available = available_fn if available_fn is not None else _default_available(effective)
    skipped_names = {_canonical_name(x, effective) for x in (current_executor, *tried_executors)}
    skipped_names.discard("")
    skipped_families = {
        _family_key(x, effective) for x in (current_executor, *tried_executors, *cooling_down)
        if isinstance(x, str) and x.strip()
    }
    for raw in chain:
        name = _canonical_name(raw, effective)
        if not name or name in skipped_names or _family_key(name, effective) in skipped_families:
            continue
        if available(name):
            return name
    return None


# ---- path ----------------------------------------------------------------------------------------

def default_cooldown_path() -> Path:
    """The store path: PITLOOP_/OCX_FAILOVER_COOLDOWN_PATH, else beside the active override file.

    The fallback is `failover-cooldowns.json` next to `active_override.default_override_path()`, so it follows
    OCX_ACTIVE_OVERRIDE_PATH, then the active workspace profile, then the user cache directory.
    Conflicting PITLOOP_/OCX_ names raise `SettingConflictError` (the settings layer refuses them).
    """
    from .active_override import default_override_path
    from .config import resolve_path_setting

    configured = resolve_path_setting("FAILOVER_COOLDOWN_PATH")
    return configured if configured is not None else default_override_path().with_name(COOLDOWN_FILENAME)


# ---- store ---------------------------------------------------------------------------------------

def _now(now: datetime | None) -> datetime:
    current = datetime.now(timezone.utc) if now is None else now
    return current.replace(tzinfo=timezone.utc) if current.tzinfo is None else current.astimezone(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _warn(message: str) -> None:
    print(f"pitloop: warning: {message}", file=sys.stderr)


def _read_entries(path: Path) -> dict[str, CooldownEntry]:
    """Every well-formed entry in the file (expired ones included); fail-open on any problem."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as error:
        _warn(f"cannot read failover cooldown file {path}: {error.__class__.__name__}; treating it as empty")
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        _warn(f"failover cooldown file {path} is not valid JSON; treating it as empty")
        return {}
    items = payload.get("cooldowns") if isinstance(payload, dict) else None
    if not isinstance(items, dict):
        _warn(f"failover cooldown file {path} has an unexpected shape; treating it as empty")
        return {}
    entries: dict[str, CooldownEntry] = {}
    for family, item in items.items():
        if not isinstance(family, str) or not family or not isinstance(item, dict):
            continue
        executor, reason = item.get("executor"), item.get("reason")
        recorded, expires = item.get("recorded_at"), item.get("expires_at")
        if (not isinstance(executor, str) or not isinstance(reason, str)
                or _parse_time(recorded) is None or _parse_time(expires) is None):
            continue
        excerpt, source = item.get("error_excerpt"), item.get("source")
        entries[family] = CooldownEntry(
            family=family, executor=executor, reason=reason, recorded_at=recorded, expires_at=expires,
            error_excerpt=excerpt if isinstance(excerpt, str) else "",
            source=source if source in COOLDOWN_SOURCES else DEFAULT_COOLDOWN_SOURCE,
        )
    return entries


def _active(entries: Mapping[str, CooldownEntry], moment: datetime) -> dict[str, CooldownEntry]:
    return {
        family: entry for family, entry in entries.items()
        if (_parse_time(entry.expires_at) or moment) > moment
    }


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Exclusive lock on `<path>.lock`; without fcntl only the process-local lock is held."""
    with _PROCESS_LOCK:
        if fcntl is None:
            yield
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path) + ".lock", "a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write_entries(path: Path, entries: Mapping[str, CooldownEntry]) -> None:
    """Atomic write: temp file in the same directory, fsync, os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": STORE_VERSION, "cooldowns": {f: e.to_dict() for f, e in sorted(entries.items())}}
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _merge_write(path: Path, moment: datetime, change: Callable[[dict[str, CooldownEntry]], Any]) -> Any:
    """Under the lock: re-read, prune expired entries, apply `change`, write. Returns change()'s result."""
    with _locked(path):
        entries = _active(_read_entries(path), moment)
        result = change(entries)
        _write_entries(path, entries)
        return result


def _excerpt(text: str) -> str:
    return " ".join(str(text or "").split())[:_EXCERPT_LIMIT]


def record_quota_cooldown(
    executor: str,
    *,
    reason: str = "quota_exceeded",
    ttl_sec: int = DEFAULT_FAILOVER_COOLDOWN_SEC,
    error_excerpt: str = "",
    source: str = DEFAULT_COOLDOWN_SOURCE,
    model: str | None = None,
    custom: Mapping[str, Any] | None = None,
    registry: Mapping[str, HarnessSpec] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> CooldownEntry:
    """Mark `executor`'s provider family as cooling down for `ttl_sec` seconds.

    `reason` is any non-empty text ("quota_exceeded", "manual_mark", ...), so a later manual
    "mark out of quota" verb needs no store change. `ttl_sec` is a positive int (a bool is refused).
    ``source`` is "automatic" (default) or "manual"; it is stored and listed, and changes nothing else.
    A second record for the same family replaces the first. A disk failure warns on stderr and
    still returns the entry; it never raises into the caller.
    """
    if not isinstance(executor, str) or not executor.strip():
        raise ValueError("executor must be a non-empty string")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason must be a non-empty string")
    if type(ttl_sec) is not int or ttl_sec <= 0:
        raise ValueError("ttl_sec must be a positive integer")
    if source not in COOLDOWN_SOURCES:
        raise ValueError(f"source must be one of {COOLDOWN_SOURCES}")
    moment = _now(now)
    family = cooldown_family_for_harness(executor, model=model, custom=custom, registry=registry)
    entry = CooldownEntry(
        family=family, executor=executor.strip().lower(), reason=reason.strip(),
        recorded_at=_stamp(moment), expires_at=_stamp(moment + timedelta(seconds=ttl_sec)),
        error_excerpt=_excerpt(error_excerpt), source=source,
    )
    target = default_cooldown_path() if path is None else Path(path)
    try:
        _merge_write(target, moment, lambda entries: entries.__setitem__(family, entry))
    except OSError as error:
        _warn(f"cannot write failover cooldown file {target}: {error.__class__.__name__}")
    return entry


def load_active_cooldowns(
    *, path: Path | None = None, now: datetime | None = None,
) -> dict[str, CooldownEntry]:
    """Entries whose `expires_at` is after `now`, by family. Fail-open: never raises on a bad file."""
    target = default_cooldown_path() if path is None else Path(path)
    return _active(_read_entries(target), _now(now))


def is_harness_cooling_down(
    harness: str,
    *,
    model: str | None = None,
    custom: Mapping[str, Any] | None = None,
    registry: Mapping[str, HarnessSpec] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> CooldownEntry | None:
    """The active entry for `harness`'s family (the same key `record_quota_cooldown` uses), or None."""
    family = cooldown_family_for_harness(harness, model=model, custom=custom, registry=registry)
    return load_active_cooldowns(path=path, now=now).get(family)


def cooling_down_families(*, path: Path | None = None, now: datetime | None = None) -> set[str]:
    return set(load_active_cooldowns(path=path, now=now))


def cooling_down_executors(*, path: Path | None = None, now: datetime | None = None) -> list[str]:
    """The executor recorded for each active family, ordered by family."""
    entries = load_active_cooldowns(path=path, now=now)
    return [entries[family].executor for family in sorted(entries)]


def earliest_cooldown_expiry(*, path: Path | None = None, now: datetime | None = None) -> str | None:
    """The soonest `expires_at` among active entries, or None when nothing is cooling down."""
    entries = load_active_cooldowns(path=path, now=now)
    if not entries:
        return None
    return min((e.expires_at for e in entries.values()), key=lambda value: _parse_time(value) or datetime.max.replace(tzinfo=timezone.utc))


def clear_cooldown(
    family_or_executor: str | None = None,
    *,
    model: str | None = None,
    custom: Mapping[str, Any] | None = None,
    registry: Mapping[str, HarnessSpec] | None = None,
    path: Path | None = None,
    now: datetime | None = None,
) -> bool:
    """Remove one bucket (a harness name or a family key) or, with None, every entry.

    Returns True when an active entry was removed. Locked and atomic like every write; a disk
    failure warns on stderr and returns False.
    """
    target = default_cooldown_path() if path is None else Path(path)
    moment = _now(now)
    family: str | None = None
    if family_or_executor is not None:
        if not isinstance(family_or_executor, str) or not family_or_executor.strip():
            raise ValueError("family_or_executor must be a non-empty string or None")
        family = cooldown_family_for_harness(family_or_executor, model=model, custom=custom, registry=registry)

    def change(entries: dict[str, CooldownEntry]) -> bool:
        if family is None:
            removed = bool(entries)
            entries.clear()
            return removed
        return entries.pop(family, None) is not None

    try:
        return bool(_merge_write(target, moment, change))
    except OSError as error:
        _warn(f"cannot write failover cooldown file {target}: {error.__class__.__name__}")
        return False
