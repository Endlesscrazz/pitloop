"""Directory-selected workspace profiles: isolated config, models, override, and database per tree.

A registry file (`profiles.toml`) maps working directories to named profiles. Each profile owns its
own `config.json`, `models.toml`, `active-override.json`, `pitloop.db`, `state.json`, and diagnostics
log. With no registry file, nothing here activates and the legacy single-profile paths apply.

This module only uses the standard library so `schema`, `config`, and the other path getters can import
it without creating an import cycle.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import tempfile
import time
import tomllib
from typing import Any

PROFILES_PATH_ENV = "PITLOOP_PROFILES_PATH"
PROFILE_ENV = "PITLOOP_PROFILE"
PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

RETIRED_STORE_SENTINEL = "MIGRATED-TO-PITLOOP.json"

_PATH_KEYS = ("config_path", "models_path", "db_path", "state_path", "diagnostics_path", "override_path")
_PROFILE_KEYS = frozenset({"match_paths", *_PATH_KEYS})


def default_profiles_registry_path() -> Path:
    configured = (os.environ.get(PROFILES_PATH_ENV) or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".config" / "pitloop" / "profiles.toml"


@dataclass(frozen=True)
class WorkspaceProfile:
    name: str
    match_paths: tuple[str, ...]
    config_path: Path
    models_path: Path
    db_path: Path
    state_path: Path
    diagnostics_path: Path
    override_path: Path
    is_default: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "match_paths": list(self.match_paths),
            "config_path": str(self.config_path),
            "models_path": str(self.models_path),
            "db_path": str(self.db_path),
            "state_path": str(self.state_path),
            "diagnostics_path": str(self.diagnostics_path),
            "override_path": str(self.override_path),
            "is_default": self.is_default,
        }


def _validate_name(name: Any) -> str:
    if not isinstance(name, str) or not PROFILE_NAME_RE.fullmatch(name):
        raise ValueError(
            f"Invalid workspace profile name {name!r}: use 1-32 chars of a-z, 0-9, '_' or '-', starting with a letter or digit"
        )
    return name


def _default_paths(name: str, home: Path) -> dict[str, Path]:
    config_dir = home / ".config" / "pitloop" / "profiles" / name
    data_dir = home / ".local" / "share" / "pitloop" / "profiles" / name
    cache_dir = home / ".cache" / "pitloop" / "profiles" / name
    return {
        "config_path": config_dir / "config.json",
        "models_path": config_dir / "models.toml",
        "db_path": data_dir / "pitloop.db",
        "state_path": data_dir / "state.json",
        "diagnostics_path": data_dir / "diagnostics.jsonl",
        "override_path": cache_dir / "active-override.json",
    }


def _build_profile(name: str, table: Mapping[str, Any], *, home: Path, is_default: bool) -> WorkspaceProfile:
    _validate_name(name)
    if not isinstance(table, Mapping):
        raise ValueError(f"profiles.{name} must be a table")
    unknown = set(table) - _PROFILE_KEYS
    if unknown:
        raise ValueError(f"Unknown profiles.{name} setting: {sorted(map(str, unknown))[0]}")
    raw_matches = table.get("match_paths", [])
    if not isinstance(raw_matches, list) or any(not isinstance(item, str) or not item.strip() for item in raw_matches):
        raise ValueError(f"profiles.{name}.match_paths must be a list of non-empty path strings")
    paths = _default_paths(name, home)
    for key in _PATH_KEYS:
        if key in table:
            value = table[key]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"profiles.{name}.{key} must be a non-empty path string")
            paths[key] = Path(value.strip()).expanduser()
    return WorkspaceProfile(
        name=name,
        match_paths=tuple(item.strip() for item in raw_matches),
        is_default=is_default,
        **paths,
    )


def _read_registry_raw(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as error:
        raise ValueError(f"Cannot read workspace profile registry {path}: {error}") from error
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"Invalid workspace profile registry {path}: {error}") from error
    unknown = set(data) - {"default_profile", "profiles"}
    if unknown:
        raise ValueError(f"Unknown workspace profile registry key: {sorted(unknown)[0]}")
    return data


def _profiles_from_raw(raw: Mapping[str, Any], home: Path) -> tuple[str | None, dict[str, WorkspaceProfile]]:
    default_name = raw.get("default_profile")
    if default_name is not None:
        default_name = _validate_name(default_name)
    tables = raw.get("profiles", {})
    if not isinstance(tables, Mapping):
        raise ValueError("profiles must be a table of profile tables")
    profiles = {
        name: _build_profile(name, table, home=home, is_default=(name == default_name))
        for name, table in tables.items()
    }
    if default_name is not None and default_name not in profiles:
        raise ValueError(f"default_profile {default_name!r} is not defined under [profiles]")
    return default_name, profiles


def load_workspace_profiles(
    path: Path | None = None, *, home_dir: Path | None = None,
) -> tuple[str | None, dict[str, WorkspaceProfile]]:
    """Return (default_profile, profiles_by_name); (None, {}) when the registry file is absent.

    home_dir anchors the default per-profile paths (default: the current user's home).
    """
    source = default_profiles_registry_path() if path is None else Path(path)
    if not source.is_file():
        return None, {}
    return _profiles_from_raw(_read_registry_raw(source), Path.home() if home_dir is None else Path(home_dir))


def retired_store_profile(db_path: Path | str) -> str | None:
    """Name of the profile that replaced this ledger, or None when it was never migrated.

    A migration leaves a sentinel file beside the retired ledger. An unreadable sentinel still
    counts as retired: a damaged marker must not open the old store for writes again.
    """
    ledger = Path(db_path).expanduser().resolve()
    try:
        payload = json.loads(ledger.with_name(RETIRED_STORE_SENTINEL).read_text(encoding="utf-8"))
    except OSError:
        return None
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        payload = {}
    if payload.get("source_db_name", "ocx.db") != ledger.name:
        return None
    return str(payload.get("migrated_to_profile") or "unknown")


def _resolved(value: Path | str) -> Path:
    return Path(os.path.expanduser(str(value))).resolve()


def match_workspace_profile(
    profiles: Mapping[str, WorkspaceProfile], target_path: Path | str | None = None,
) -> WorkspaceProfile | None:
    """Longest resolved match_paths prefix wins; ties break on profile name ascending."""
    candidate = _resolved(target_path if target_path is not None else Path.cwd())
    best: tuple[int, str] | None = None
    for name in sorted(profiles):
        for raw_root in profiles[name].match_paths:
            root = _resolved(raw_root)
            if candidate == root or root in candidate.parents:
                key = (-len(root.parts), name)
                if best is None or key < best:
                    best = key
    return profiles[best[1]] if best is not None else None


def resolve_workspace_profile(
    *,
    explicit: str | None = None,
    target_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    profiles_path: Path | None = None,
) -> WorkspaceProfile | None:
    """Pick the workspace profile: explicit name, PITLOOP_PROFILE, path match, default, or None."""
    source_env = os.environ if env is None else env
    if profiles_path is None and (source_env.get(PROFILES_PATH_ENV) or "").strip():
        profiles_path = Path(source_env[PROFILES_PATH_ENV].strip()).expanduser()
    default_name, profiles = load_workspace_profiles(profiles_path)
    requested = (explicit or "").strip() or (source_env.get(PROFILE_ENV) or "").strip()
    if requested:
        if requested not in profiles:
            raise ValueError(f"Unknown workspace profile: {requested!r}")
        return profiles[requested]
    if not profiles:
        return None
    matched = match_workspace_profile(profiles, target_path)
    if matched is not None:
        return matched
    if default_name is not None:
        return profiles[default_name]
    return None


_ACTIVE_WORKSPACE_PROFILE: ContextVar[WorkspaceProfile | None] = ContextVar(
    "_ACTIVE_WORKSPACE_PROFILE", default=None
)


def get_active_workspace_profile() -> WorkspaceProfile | None:
    return _ACTIVE_WORKSPACE_PROFILE.get()


@contextmanager
def activate_workspace_profile(profile: WorkspaceProfile | None) -> Iterator[WorkspaceProfile | None]:
    token = _ACTIVE_WORKSPACE_PROFILE.set(profile)
    try:
        yield profile
    finally:
        _ACTIVE_WORKSPACE_PROFILE.reset(token)


# ---------------------------------------------------------------- telemetry ownership

UNSCOPED = "unscoped"
OWNED = "owned"
FOREIGN = "foreign"
AMBIGUOUS = "ambiguous"
UNMAPPED = "unmapped"


def _telemetry_path(raw_path: Any) -> Path | None:
    """The resolved absolute path of a recorded cwd; None when it cannot name a directory.

    A relative value is refused: resolving it would silently use this process's own cwd.
    """
    if not isinstance(raw_path, (str, os.PathLike)):
        return None
    text = os.fspath(raw_path)
    if not isinstance(text, str) or not text.strip():
        return None
    expanded = os.path.expanduser(text.strip())
    if not os.path.isabs(expanded):
        return None
    try:
        return Path(os.path.realpath(expanded))
    except (OSError, ValueError):
        return None


def _linked_worktree_main_root(candidate: Path) -> Path | None:
    """Main repository root of the linked git worktree that holds candidate, or None.

    Only files are read (no git subprocess). A main checkout, a submodule, a missing directory and
    unreadable metadata all give None.
    """
    for directory in (candidate, *candidate.parents):
        marker = directory / ".git"
        try:
            if marker.is_dir():
                return None
            if not marker.is_file():
                continue
            text = marker.read_text(encoding="utf-8").strip()
            if not text.startswith("gitdir:"):
                return None
            git_dir = Path(os.path.realpath(directory / text.removeprefix("gitdir:").strip()))
            common_text = (git_dir / "commondir").read_text(encoding="utf-8").strip()
            common = Path(os.path.realpath(git_dir / common_text))
        except (OSError, UnicodeError, ValueError):
            return None
        return common.parent if common.name == ".git" else common
    return None


def _longest_root_owner(
    candidate: Path, profiles: Mapping[str, WorkspaceProfile],
) -> tuple[str, str | None]:
    """(owned, name) for the longest matching root; a tie between profiles is ambiguous."""
    depth = -1
    names: set[str] = set()
    for name, profile in profiles.items():
        for raw_root in profile.match_paths:
            root = _telemetry_path(raw_root)
            if root is None or not (candidate == root or root in candidate.parents):
                continue
            if len(root.parts) > depth:
                depth, names = len(root.parts), {name}
            elif len(root.parts) == depth:
                names.add(name)
    if not names:
        return UNMAPPED, None
    return (OWNED, next(iter(names))) if len(names) == 1 else (AMBIGUOUS, None)


def resolve_path_profile_ownership(
    raw_path: Any,
    active_profile: WorkspaceProfile | None,
    profiles_by_name: Mapping[str, WorkspaceProfile],
) -> tuple[str, str | None]:
    """Say who owns a recorded path: unscoped, owned, foreign, ambiguous or unmapped.

    The longest resolved match_paths root wins. Two profiles that tie on that root are ambiguous:
    telemetry never breaks a tie by name. A linked git worktree must agree with its main
    repository; an unmapped one inherits the main repository's owner.
    """
    if active_profile is None and not profiles_by_name:
        return UNSCOPED, None
    candidate = _telemetry_path(raw_path)
    if candidate is None:
        return UNMAPPED, None
    profiles = dict(profiles_by_name)
    if active_profile is not None:
        profiles[active_profile.name] = active_profile
    status, name = _longest_root_owner(candidate, profiles)
    if status == AMBIGUOUS:
        return AMBIGUOUS, None
    main_root = _linked_worktree_main_root(candidate)
    if main_root is not None:
        main_status, main_name = _longest_root_owner(main_root, profiles)
        if status == UNMAPPED:
            status, name = main_status, main_name
        elif main_status == AMBIGUOUS or (main_status == OWNED and main_name != name):
            return AMBIGUOUS, None
    if status != OWNED:
        return status, None
    if active_profile is not None and name == active_profile.name:
        return OWNED, name
    return FOREIGN, name


class TelemetryScope:
    """The profile that owns one telemetry ledger, with a per-instance ownership cache."""

    def __init__(
        self, profile: WorkspaceProfile | None = None,
        profiles: Mapping[str, WorkspaceProfile] | None = None,
    ) -> None:
        self.profile = profile
        # Without a profile nothing can be owned, so the scope is the legacy single-profile mode.
        self.profiles: dict[str, WorkspaceProfile] = dict(profiles or {}) if profile is not None else {}
        self._cache: dict[Any, tuple[str, str | None]] = {}

    @property
    def is_scoped(self) -> bool:
        return self.profile is not None

    @property
    def name(self) -> str:
        return self.profile.name if self.profile is not None else UNSCOPED

    def classify(self, raw_path: Any) -> str:
        key = os.fspath(raw_path) if isinstance(raw_path, (str, os.PathLike)) else None
        if key not in self._cache:
            self._cache[key] = resolve_path_profile_ownership(key, self.profile, self.profiles)
        return self._cache[key][0]

    def owns(self, raw_path: Any) -> bool:
        """True when a row with this cwd may be written or counted for the ledger's profile."""
        return self.classify(raw_path) in (OWNED, UNSCOPED)


def connection_db_file(connection: sqlite3.Connection) -> str:
    """The physical file of the main database; "" for an in-memory or private temp database."""
    for row in connection.execute("PRAGMA database_list"):
        if row[0] == 0:
            return str(row[2] or "")
    return ""


def resolve_telemetry_scope_for_file(
    db_file: str | Path,
    *,
    profile: WorkspaceProfile | str | None = None,
    profiles_path: Path | None = None,
) -> TelemetryScope:
    """resolve_telemetry_scope for a ledger path that may not exist yet ("" is in-memory)."""
    if profiles_path is None:
        profiles_path = default_profiles_registry_path()
    _, profiles = load_workspace_profiles(Path(profiles_path))
    active: WorkspaceProfile | None
    if isinstance(profile, WorkspaceProfile):
        active = profile
    else:
        requested = (profile or "").strip()
        active = None if requested else get_active_workspace_profile()
        if active is None:
            requested = requested or (os.environ.get(PROFILE_ENV) or "").strip()
            if requested:
                if requested not in profiles:
                    raise ValueError(f"Unknown workspace profile: {requested!r}")
                active = profiles[requested]
    if active is not None:
        profiles = {**profiles, active.name: active}
    owners: dict[str, str] = {}
    for name in sorted(profiles):
        ledger = os.path.realpath(profiles[name].db_path)
        if ledger in owners:
            raise ValueError(
                f"Duplicate DB path mapped to multiple workspace profiles: {owners[ledger]!r} and {name!r}"
            )
        owners[ledger] = name
    physical = str(db_file)
    owner = owners.get(os.path.realpath(physical)) if physical else None
    if active is not None:
        if owner is not None and owner != active.name:
            raise ValueError(
                f"Conflicting workspace profile and ledger: profile {active.name!r} is active, "
                f"but this database belongs to profile {owner!r}"
            )
        return TelemetryScope(active, profiles)
    if owner is not None:
        return TelemetryScope(profiles[owner], profiles)
    if physical and profiles:
        raise ValueError(
            "This database is not registered to any workspace profile; "
            "name the profile that owns it (-P NAME or PITLOOP_PROFILE)"
        )
    return TelemetryScope()


def resolve_telemetry_scope(
    connection: sqlite3.Connection,
    *,
    profile: WorkspaceProfile | str | None = None,
    profiles_path: Path | None = None,
) -> TelemetryScope:
    """The scope that every telemetry read and write on this connection must use.

    Refuses (ValueError) a malformed registry, an unknown profile, a ledger that two profiles
    share, a ledger that belongs to another profile, and an unregistered on-disk ledger with no
    named profile while a registry exists.
    """
    return resolve_telemetry_scope_for_file(
        connection_db_file(connection), profile=profile, profiles_path=profiles_path,
    )


def worker_profile_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Env entries that pin a worker process to the active (or inherited) workspace profile."""
    env = os.environ if source is None else source
    active = get_active_workspace_profile()
    name = active.name if active is not None else (env.get(PROFILE_ENV) or "").strip()
    if not name:
        return {}
    result = {PROFILE_ENV: name}
    registry = (env.get(PROFILES_PATH_ENV) or os.environ.get(PROFILES_PATH_ENV) or "").strip()
    if registry:
        result[PROFILES_PATH_ENV] = registry
    return result


# ---------------------------------------------------------------- registry writers

def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _render_registry(raw: Mapping[str, Any]) -> str:
    lines: list[str] = []
    default_name = raw.get("default_profile")
    if default_name:
        lines.append(f"default_profile = {_toml_str(str(default_name))}")
    for name in sorted(raw.get("profiles", {})):
        table = raw["profiles"][name]
        lines.append("")
        lines.append(f"[profiles.{name}]")
        matches = ", ".join(_toml_str(str(item)) for item in table.get("match_paths", []))
        lines.append(f"match_paths = [{matches}]")
        for key in _PATH_KEYS:
            if key in table:
                lines.append(f"{key} = {_toml_str(str(table[key]))}")
    return "\n".join(lines).strip() + "\n"


def _atomic_write_text(destination: Path, text: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent,
            prefix=f".{destination.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _write_registry(path: Path, raw: Mapping[str, Any]) -> Path | None:
    """Atomically replace the registry; copy any existing file to a timestamped .bak first."""
    backup: Path | None = None
    if path.is_file():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup = path.with_name(f"{path.name}.{stamp}.bak")
        shutil.copy2(path, backup)
    _atomic_write_text(path, _render_registry(raw))
    return backup


class RegistryBusy(TimeoutError):
    """The registry lock stayed taken for longer than the caller was willing to wait."""


@contextmanager
def registry_lock(profiles_path: Path | str, *, timeout_sec: float | None = None) -> Iterator[None]:
    """Hold the exclusive cross-process lock for a registry read-modify-write.

    The lock lives on a stable sibling file (`<profiles_path>.lock`), not the registry itself,
    because the registry is replaced atomically and a lock on a replaced inode would protect
    nothing. add, remove and the migration switch all take this one lock.

    timeout_sec=None waits as long as it takes. A number waits at most that long and then raises
    RegistryBusy: a caller that already holds another lock (the profile migration holds a SQLite
    write lock) must never wait without bound.
    """
    registry = Path(profiles_path)
    lock_path = registry.with_name(registry.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as handle:
        if timeout_sec is None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + max(0.0, timeout_sec)
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RegistryBusy(f"{lock_path} stayed locked for {timeout_sec:g}s") from None
                    time.sleep(0.02)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


_registry_lock = registry_lock  # the unbounded form, used by add and remove


def add_workspace_profile(
    name: str,
    *,
    match_paths: list[str] | tuple[str, ...] = (),
    is_default: bool = False,
    config_overrides: Mapping[str, Any] | None = None,
    models_text: str | None = None,
    custom_paths: Mapping[str, Path | str] | None = None,
    profiles_path: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Register a profile, create its config.json and models.toml when missing, and report an undo."""
    _validate_name(name)
    target = default_profiles_registry_path() if profiles_path is None else Path(profiles_path)
    with _registry_lock(target):
        return _add_locked(
            name, target, match_paths=match_paths, is_default=is_default, config_overrides=config_overrides,
            models_text=models_text, custom_paths=custom_paths, home_dir=home_dir,
        )


def _add_locked(
    name: str,
    target: Path,
    *,
    match_paths: list[str] | tuple[str, ...],
    is_default: bool,
    config_overrides: Mapping[str, Any] | None,
    models_text: str | None,
    custom_paths: Mapping[str, Path | str] | None,
    home_dir: Path | None,
) -> dict[str, Any]:
    raw = _read_registry_raw(target)
    tables: dict[str, Any] = {key: dict(value) for key, value in (raw.get("profiles") or {}).items()}
    if name in tables:
        raise ValueError(f"Workspace profile {name!r} already exists; remove it first or choose another name")
    matches = [str(item).strip() for item in match_paths]
    if any(not item for item in matches):
        raise ValueError("--match paths must be non-empty")
    table: dict[str, Any] = {"match_paths": matches}
    custom = dict(custom_paths or {})
    unknown = set(custom) - set(_PATH_KEYS)
    if unknown:
        raise ValueError(f"Unknown custom profile path: {sorted(unknown)[0]}")
    if home_dir is not None:
        for key, value in _default_paths(name, Path(home_dir)).items():
            table[key] = str(value)
    for key, value in custom.items():
        table[key] = str(value)
    tables[name] = table
    new_raw: dict[str, Any] = {"profiles": tables}
    default_name = raw.get("default_profile")
    if is_default:
        default_name = name
    if default_name:
        new_raw["default_profile"] = default_name
    _, parsed = _profiles_from_raw(new_raw, Path.home())  # validate before any write
    profile = parsed[name]

    from .config import _parse_config  # lazy: config imports schema, which imports this module
    from .harnesses import BUILTIN_HARNESS_SPECS
    from .profile_models import render_default_models_toml

    validated_config = _parse_config(dict(config_overrides or {}))
    created: list[str] = []
    if not profile.config_path.exists():
        profile.config_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            profile.config_path,
            json.dumps(validated_config.to_dict(), indent=2, ensure_ascii=False) + "\n",
        )
        created.append(str(profile.config_path))
    if not profile.models_path.exists():
        text = models_text if models_text is not None else render_default_models_toml(BUILTIN_HARNESS_SPECS)
        _atomic_write_text(profile.models_path, text)
        created.append(str(profile.models_path))
    backup = _write_registry(target, new_raw)
    return {
        "profile": profile.to_dict(),
        "profiles_path": str(target),
        "created_files": created,
        "backup_path": str(backup) if backup is not None else None,
        "undo_command": f"pitloop profile remove {name}",
    }


def register_migrated_profile(
    name: str,
    *,
    paths: Mapping[str, Path | str],
    profiles_path: Path,
    match_paths: list[str] | tuple[str, ...] = (),
    make_default: bool | None = None,
) -> dict[str, Any]:
    """Atomically register a profile whose files a migration already placed (the reader switch).

    Every path key is written explicitly. An existing name is refused, and other profiles' entries
    are carried over unchanged. make_default=None makes the profile the default only when the
    registry has no default yet, so readers that used the legacy fallback move to it.
    """
    with registry_lock(profiles_path):
        return register_migrated_profile_locked(
            name, paths=paths, profiles_path=profiles_path, match_paths=match_paths, make_default=make_default,
        )


def register_migrated_profile_locked(
    name: str,
    *,
    paths: Mapping[str, Path | str],
    profiles_path: Path,
    match_paths: list[str] | tuple[str, ...] = (),
    make_default: bool | None = None,
) -> dict[str, Any]:
    """register_migrated_profile for a caller that already holds registry_lock(profiles_path)."""
    _validate_name(name)
    missing = [key for key in _PATH_KEYS if key not in paths]
    if missing:
        raise ValueError(f"register_migrated_profile needs every path key; missing {missing[0]}")
    target = Path(profiles_path)
    raw = _read_registry_raw(target)
    tables: dict[str, Any] = {key: dict(value) for key, value in (raw.get("profiles") or {}).items()}
    if name in tables:
        raise ValueError(f"Workspace profile {name!r} already exists; a migration never replaces it")
    tables[name] = {"match_paths": [str(item) for item in match_paths], **{key: str(paths[key]) for key in _PATH_KEYS}}
    default_name = raw.get("default_profile")
    became_default = bool(make_default) or (make_default is None and not default_name)
    if became_default:
        default_name = name
    new_raw: dict[str, Any] = {"profiles": tables}
    if default_name:
        new_raw["default_profile"] = default_name
    _profiles_from_raw(new_raw, Path.home())  # validate before the write
    backup = _write_registry(target, new_raw)
    return {
        "profile": name,
        "profiles_path": str(target),
        "is_default": became_default,
        "backup_path": str(backup) if backup is not None else None,
    }


def _purge_targets(profile: WorkspaceProfile, home: Path) -> tuple[list[Path], list[Path]]:
    """Return (directories to delete recursively, individual files to delete) for a purge.

    A directory is removed recursively only when it IS one of the three default profile-owned
    directories under the given home (config, data, cache). Any other path, even one whose parent
    happens to be named `profiles/<name>`, is deleted as individual files and its parent is never
    touched, so a custom location can never take unrelated files with it.
    """
    name = profile.name
    config_root = home / ".config" / "pitloop" / "profiles" / name
    data_root = home / ".local" / "share" / "pitloop" / "profiles" / name
    cache_root = home / ".cache" / "pitloop" / "profiles" / name
    entries = (
        (profile.config_path, config_root, [profile.config_path]),
        (profile.models_path, config_root, [profile.models_path]),
        (profile.db_path, data_root, [profile.db_path, Path(f"{profile.db_path}-wal"), Path(f"{profile.db_path}-shm")]),
        (profile.state_path, data_root, [profile.state_path]),
        (profile.diagnostics_path, data_root, [profile.diagnostics_path]),
        (profile.override_path, cache_root, [profile.override_path]),
    )
    directories: list[Path] = []
    files: list[Path] = []
    for anchor, root, owned in entries:
        if anchor.parent.resolve() == root.resolve():
            if root not in directories:
                directories.append(root)
        else:
            files.extend(owned)
    return directories, files


def remove_workspace_profile(
    name: str, *, purge: bool = False, profiles_path: Path | None = None, home_dir: Path | None = None,
) -> dict[str, Any]:
    """Unregister a profile; delete its files only with purge=True."""
    _validate_name(name)
    target = default_profiles_registry_path() if profiles_path is None else Path(profiles_path)
    with _registry_lock(target):
        return _remove_locked(name, target, purge=purge, home=Path(home_dir) if home_dir is not None else Path.home())


def _remove_locked(name: str, target: Path, *, purge: bool, home: Path) -> dict[str, Any]:
    raw = _read_registry_raw(target)
    tables: dict[str, Any] = {key: dict(value) for key, value in (raw.get("profiles") or {}).items()}
    if name not in tables:
        raise ValueError(f"Unknown workspace profile: {name!r}")
    _, before = _profiles_from_raw(raw, home)
    profile = before[name]
    del tables[name]
    new_raw: dict[str, Any] = {"profiles": tables}
    if raw.get("default_profile") and raw["default_profile"] != name:
        new_raw["default_profile"] = raw["default_profile"]
    backup = _write_registry(target, new_raw)
    purged: list[str] = []
    if purge:
        directories, files = _purge_targets(profile, home)
        for directory in directories:
            if directory.is_dir():
                shutil.rmtree(directory)
                purged.append(str(directory))
        for item in files:
            if item.is_file():
                item.unlink()
                purged.append(str(item))
    undo_parts = ["pitloop", "profile", "add", shlex.quote(name)]
    for item in profile.match_paths:
        undo_parts += ["--match", shlex.quote(item)]
    if raw.get("default_profile") == name:
        undo_parts.append("--default")
    return {
        "removed": name,
        "purged": purged,
        "profiles_path": str(target),
        "backup_path": str(backup) if backup is not None else None,
        "undo_command": " ".join(undo_parts),
    }
