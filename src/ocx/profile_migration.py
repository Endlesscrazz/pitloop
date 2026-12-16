"""v1.6 P6a: read-only profile migration preview (M04) and single-profile staged upgrade (M05).

Preview (M04) reads a home directory and reports what a migration from the legacy OCX store into a
named Pitloop workspace profile would do. It never writes to the home: SQLite files are inspected
through a private snapshot copy (main file plus committed WAL frames) in a system temporary
directory, so the source database, its -wal and its -shm stay byte-identical, mtimes included.

Upgrade (M05) moves ONE legacy store into ONE target profile and leaves every other profile alone:

1. Pre-flight gates run read-only and fail closed before any write (live workers, active launch or
   inbox claims, unconfirmed deliveries, stale bindings, two populated ledgers, existing targets).
2. Pause: an exclusive per-target lock file, then fence triggers on the source database so that no
   client can write to it while the copy runs. The gates run again under the fence.
3. Backup: SQLite's online backup API copies the source, committed WAL frames included, into an
   immutable snapshot; config and state files are copied beside it. A hashed restore manifest
   records every file, the schema, row counts, settings, hook registrations and the phase.
4. Stage: the snapshot is copied the same way into the staged destination database.
5. Verify: task and attempt IDs, branch and commit refs, contract fingerprints, review counts,
   approvals, event order, pending requests, lesson revisions and a digest of every table must match
   between source, snapshot and staged copy. Any mismatch unfences the source and deletes staging.
6. Switch: files move into the profile paths, the registry gains the profile in one atomic replace,
   and the source keeps its fence plus a sentinel file, so the old store can never accept writes
   again (no split brain).

Every location comes from explicit parameters (home_dir, xdg_*_home, profiles_path). Nothing here
reads environment variables, so a synthetic home can never fall through to the real one.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import Any

from .workspace_profiles import (
    PROFILE_NAME_RE,
    default_profiles_registry_path,
    load_workspace_profiles,
    register_migrated_profile,
)

MIGRATION_PHASES = ("backup", "staged", "verified", "switched", "completed")
MANIFEST_FORMAT = "pitloop-restore-manifest/1"
MANIFEST_NAME = "restore-manifest.json"
SENTINEL_NAME = "MIGRATED-TO-PITLOOP.json"
LOCK_NAME = ".migration.lock"
DEFAULT_TARGET_PROFILE = "default"
LEGACY_SOURCE_ID = "ocx"
FENCE_PREFIX = "pitloop_migration_fence_"
FENCE_MESSAGE = "pitloop: store fenced by profile migration; use the migrated Pitloop profile"

LIVE_WORKER_STATES = ("running", "verifying", "reviewing")
ACTIVE_CLAIM_STATUSES = ("pending", "claimed", "confirmed")
UNCONFIRMED_DELIVERY_STATUSES = ("ambiguous", "unresolved")
LEDGER_TABLES = (
    "tasks", "task_events", "launches", "dispatches", "reviews", "cuts", "lessons", "verifications",
    "critic_reviews", "launch_claims", "planner_delivery_queue", "goals",
)
METRIC_TABLES = ("token_turns", "measurement_events", "tool_telemetry", "rule_metrics", "shunt_events")

# Legacy OCX files Pitloop owns, by directory role. Anything else found there is unmanaged.
_OCX_OWNED: dict[str, dict[str, str]] = {
    "config": {"config.json": "config", "models.toml": "models"},
    "data": {
        "ocx.db": "database", "ocx.db-wal": "database_wal", "ocx.db-shm": "database_shm",
        "state.json": "state", "diagnostics.jsonl": "metrics", "alias-usage.json": "metrics",
        SENTINEL_NAME: "migration_sentinel",
    },
    "cache": {"active-override.json": "local_override", "discovered-models.json": "cache"},
}
_PROFILE_OWNED: dict[str, dict[str, str]] = {
    "config": {"config.json": "config", "models.toml": "models"},
    "data": {
        "pitloop.db": "database", "pitloop.db-wal": "database_wal", "pitloop.db-shm": "database_shm",
        "state.json": "state", "diagnostics.jsonl": "metrics",
    },
    "cache": {"active-override.json": "local_override"},
}
# Legacy file -> destination profile path key. The database moves through the backup API instead.
_COPY_TO_PROFILE = (
    ("config", "config.json", "config_path"),
    ("config", "models.toml", "models_path"),
    ("data", "state.json", "state_path"),
    ("data", "diagnostics.jsonl", "diagnostics_path"),
    ("cache", "active-override.json", "override_path"),
)
_SCRIPT_SUFFIXES = (".sh", ".bash", ".zsh", ".py", ".js", ".ts", ".rb", ".pl", ".fish")


class MigrationError(ValueError):
    """A migration request is invalid (bad name, unknown source)."""


# ---------------------------------------------------------------- layout

@dataclass(frozen=True)
class MigrationLayout:
    """Every root a migration may read or write. Built from explicit values only."""

    home_dir: Path
    xdg_config_home: Path
    xdg_data_home: Path
    xdg_cache_home: Path
    profiles_path: Path

    @classmethod
    def build(
        cls,
        *,
        home_dir: Path | str | None = None,
        xdg_config_home: Path | str | None = None,
        xdg_data_home: Path | str | None = None,
        xdg_cache_home: Path | str | None = None,
        profiles_path: Path | str | None = None,
    ) -> "MigrationLayout":
        home = Path(home_dir).expanduser() if home_dir is not None else Path.home()
        config = Path(xdg_config_home).expanduser() if xdg_config_home is not None else home / ".config"
        data = Path(xdg_data_home).expanduser() if xdg_data_home is not None else home / ".local" / "share"
        cache = Path(xdg_cache_home).expanduser() if xdg_cache_home is not None else home / ".cache"
        if profiles_path is not None:
            registry = Path(profiles_path).expanduser()
        elif home_dir is None and xdg_config_home is None:
            registry = default_profiles_registry_path()
        else:  # an explicit home never falls through to the machine registry
            registry = config / "pitloop" / "profiles.toml"
        return cls(home, config, data, cache, registry)

    def ocx_dirs(self) -> dict[str, Path]:
        return {
            "config": self.xdg_config_home / "ocx",
            "data": self.xdg_data_home / "ocx",
            "cache": self.xdg_cache_home / "ocx",
        }

    def profile_dirs(self, name: str) -> dict[str, Path]:
        return {
            "config": self.xdg_config_home / "pitloop" / "profiles" / name,
            "data": self.xdg_data_home / "pitloop" / "profiles" / name,
            "cache": self.xdg_cache_home / "pitloop" / "profiles" / name,
        }

    def profile_paths(self, name: str) -> dict[str, Path]:
        dirs = self.profile_dirs(name)
        return {
            "config_path": dirs["config"] / "config.json",
            "models_path": dirs["config"] / "models.toml",
            "db_path": dirs["data"] / "pitloop.db",
            "state_path": dirs["data"] / "state.json",
            "diagnostics_path": dirs["data"] / "diagnostics.jsonl",
            "override_path": dirs["cache"] / "active-override.json",
        }

    @property
    def legacy_models_path(self) -> Path:
        return self.xdg_config_home / "pitloop" / "models.toml"

    @property
    def staging_root(self) -> Path:
        return self.xdg_data_home / "pitloop" / "migrations"

    def to_dict(self) -> dict[str, str]:
        return {
            "home_dir": str(self.home_dir),
            "xdg_config_home": str(self.xdg_config_home),
            "xdg_data_home": str(self.xdg_data_home),
            "xdg_cache_home": str(self.xdg_cache_home),
            "profiles_path": str(self.profiles_path),
        }


# ---------------------------------------------------------------- small helpers

def _now(clock: Callable[[], datetime] | None) -> datetime:
    return (clock or (lambda: datetime.now(timezone.utc)))()


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _jsonable(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"blob_sha256": hashlib.sha256(bytes(value)).hexdigest()}
    return value


def _rows(cursor: sqlite3.Cursor) -> list[list[Any]]:
    return [[_jsonable(cell) for cell in row] for row in cursor.fetchall()]


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _file_entry(path: Path, category: str) -> dict[str, Any]:
    info = path.lstat()
    entry: dict[str, Any] = {"path": str(path), "category": category, "size": info.st_size, "mtime_ns": info.st_mtime_ns}
    if path.is_file() and not path.is_symlink():
        entry["sha256"] = _sha256_file(path)
    return entry


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({_quote(table)})")}


def _fence_triggers(conn: sqlite3.Connection) -> list[str]:
    return [
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE ? ORDER BY name",
            (FENCE_PREFIX + "%",),
        )
    ]


# ---------------------------------------------------------------- read-only database inspection

@contextmanager
def _snapshot_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open a private copy of db (+ committed WAL frames). The source files are only read.

    Opening the live file, even read-only, can touch the -shm index; a copy cannot. The -shm file is
    never copied: SQLite rebuilds the index from the -wal, keeping only checksummed committed frames.
    """
    with tempfile.TemporaryDirectory(prefix="pitloop-migrate-preview-") as scratch:
        copy = Path(scratch) / "snapshot.db"
        shutil.copyfile(db_path, copy)
        wal = Path(f"{db_path}-wal")
        if wal.is_file():
            shutil.copyfile(wal, Path(f"{copy}-wal"))
        conn = sqlite3.connect(copy)
        try:
            yield conn
        finally:
            conn.close()


def _blockers(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Unresolved work that makes a cutover unsafe. Read-only."""
    found: list[dict[str, Any]] = []
    marks = ",".join("?" for _ in LIVE_WORKER_STATES)
    if _has(conn, "tasks"):
        for project, task_id, attempt, state in conn.execute(
            f"SELECT project, task_id, attempt_id, state FROM tasks WHERE state IN ({marks}) ORDER BY project, task_id",
            LIVE_WORKER_STATES,
        ):
            found.append({"kind": "live_worker", "project": project, "task_id": task_id, "attempt_id": attempt,
                          "detail": f"task is {state}; finish, park, or fail it before migrating"})
    if _has(conn, "launch_claims"):
        claim_marks = ",".join("?" for _ in ACTIVE_CLAIM_STATUSES)
        for launch_id, project, task_id, attempt, status, role in conn.execute(
            f"SELECT launch_id, project, task_id, attempt_id, claim_status, role FROM launch_claims "
            f"WHERE outcome IS NULL AND claim_status IN ({claim_marks}) ORDER BY created_at, launch_id",
            ACTIVE_CLAIM_STATUSES,
        ):
            found.append({"kind": "active_launch_claim", "project": project, "task_id": task_id, "attempt_id": attempt,
                          "launch_id": launch_id,
                          "detail": f"{role} launch claim is {status} with no outcome; reconcile it first"})
    if _has(conn, "planner_delivery_queue"):
        for delivery_id, project, task_id, status in conn.execute(
            "SELECT delivery_id, project, task_id, status FROM planner_delivery_queue "
            "WHERE status = 'claimed' ORDER BY delivery_id"
        ):
            found.append({"kind": "active_inbox_claim", "project": project, "task_id": task_id,
                          "delivery_id": delivery_id, "detail": "planner inbox delivery is leased (claimed)"})
        delivery_marks = ",".join("?" for _ in UNCONFIRMED_DELIVERY_STATUSES)
        for delivery_id, project, task_id, status in conn.execute(
            f"SELECT delivery_id, project, task_id, status FROM planner_delivery_queue "
            f"WHERE status IN ({delivery_marks}) ORDER BY delivery_id",
            UNCONFIRMED_DELIVERY_STATUSES,
        ):
            found.append({"kind": "unconfirmed_delivery", "project": project, "task_id": task_id,
                          "delivery_id": delivery_id, "detail": f"planner delivery is {status}; confirm or resolve it"})
    if _has(conn, "task_runtime_bindings"):
        task_state = "NULL"
        if _has(conn, "tasks"):
            task_state = ("(SELECT t.state FROM tasks t WHERE t.project = b.project AND t.task_id = b.task_id "
                          "AND t.attempt_id = b.attempt_id)")
        for project, task_id, attempt, pane, health, state in conn.execute(
            f"SELECT b.project, b.task_id, b.attempt_id, b.pane_id, b.runtime_health, {task_state} "
            "FROM task_runtime_bindings b WHERE b.status = 'active' ORDER BY b.project, b.task_id"
        ):
            if health != "live" or state not in LIVE_WORKER_STATES:
                found.append({"kind": "stale_binding", "project": project, "task_id": task_id, "attempt_id": attempt,
                              "detail": f"active binding to pane {pane} is {health} while the task is {state or 'missing'}"})
    return found


def _inspect(conn: sqlite3.Connection) -> dict[str, Any]:
    tables = _tables(conn)
    counts = {name: conn.execute(f"SELECT COUNT(*) FROM {_quote(name)}").fetchone()[0] for name in tables}
    if "tasks" in counts:
        generation = "v2"
    elif any(name in counts for name in ("launches", "dispatches", "reviews", "cuts")):
        generation = "v1"
    else:
        generation = "empty" if not tables else "unknown"
    worktrees: list[dict[str, Any]] = []
    if "tasks" in counts and "worktree" in _columns(conn, "tasks"):
        for project, task_id, branch, worktree in conn.execute(
            "SELECT project, task_id, branch, worktree FROM tasks WHERE worktree IS NOT NULL AND worktree <> '' "
            "ORDER BY project, task_id"
        ):
            worktrees.append({"project": project, "task_id": task_id, "branch": branch, "worktree": worktree,
                              "exists": Path(worktree).exists(), "action": "kept in place; path recorded verbatim"})
    pending = 0
    if "planner_delivery_queue" in counts:
        pending = conn.execute("SELECT COUNT(*) FROM planner_delivery_queue WHERE status = 'pending'").fetchone()[0]
    return {
        "generation": generation,
        "populated": any(counts.get(name, 0) > 0 for name in LEDGER_TABLES),
        "row_counts": counts,
        "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
        "fenced": bool(_fence_triggers(conn)),
        "pending_deliveries": pending,
        "lesson_history": {"lessons": counts.get("lessons", 0), "task_lessons": counts.get("task_lessons", 0)},
        "goal_controls": counts.get("goal_execution_controls", 0),
        "metrics_rows": {name: counts[name] for name in METRIC_TABLES if name in counts},
        "worktrees": worktrees,
        "blockers": _blockers(conn),
    }


def _inspect_db(db_path: Path) -> dict[str, Any] | None:
    if not db_path.is_file():
        return None
    try:
        with _snapshot_connection(db_path) as conn:
            info = _inspect(conn)
    except sqlite3.DatabaseError as error:
        return {"path": str(db_path), "error": f"{type(error).__name__}: {error}", "populated": True, "blockers": [
            {"kind": "unreadable_ledger", "detail": f"cannot read {db_path.name}: {error}"}]}
    info["path"] = str(db_path)
    return info


# ---------------------------------------------------------------- discovery

def _classify_unmanaged(path: Path, root: Path) -> str:
    relative = path.relative_to(root).parts
    if any(part in ("hooks", "hook") for part in relative[:-1]):
        return "hook"
    if any(part in ("integrations", "plugins", "bin") for part in relative[:-1]):
        return "integration"
    if path.suffix in _SCRIPT_SUFFIXES or (path.is_file() and os.access(path, os.X_OK)):
        return "script"
    if path.name.endswith(".bak") or ".bak." in path.name:
        return "backup"
    return "unknown_file"


def _scan_dirs(
    dirs: Mapping[str, Path], owned: Mapping[str, Mapping[str, str]], *, source_id: str,
    skip_subdirs: Mapping[str, tuple[str, ...]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    files: list[dict[str, Any]] = []
    unmanaged: list[dict[str, Any]] = []
    for role, root in dirs.items():
        if not root.is_dir():
            continue
        skipped = (skip_subdirs or {}).get(role, ())
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if relative.parts and relative.parts[0] in skipped:
                continue
            if path.is_dir() and not path.is_symlink():
                continue
            category = owned.get(role, {}).get(str(relative))
            if category is not None:
                files.append(_file_entry(path, category))
                continue
            kind = _classify_unmanaged(path, root)
            entry = _file_entry(path, "unmanaged")
            entry.update({
                "source": source_id, "kind": kind, "decision_required": kind != "backup",
                "action": "left in place; Pitloop never copies, moves, or deletes it",
            })
            unmanaged.append(entry)
    return files, unmanaged


def _is_custom(path: Path, base: Path) -> bool:
    """True when path resolves outside base (a symlink below the XDG root moved the data elsewhere)."""
    try:
        return path.resolve() != base.resolve() / path.relative_to(base)
    except ValueError:
        return True


def _discover(layout: MigrationLayout) -> dict[str, Any]:
    conflicts: list[dict[str, Any]] = []
    unmanaged: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []

    # Legacy OCX store (v1 and v2 share these paths; the database schema tells them apart).
    ocx_dirs = layout.ocx_dirs()
    ocx_files, ocx_unmanaged = _scan_dirs(ocx_dirs, _OCX_OWNED, source_id=LEGACY_SOURCE_ID)
    unmanaged += ocx_unmanaged
    ocx_db_path = ocx_dirs["data"] / "ocx.db"
    ocx_db = _inspect_db(ocx_db_path)
    present = bool(ocx_files or ocx_unmanaged)
    sentinel = ocx_dirs["data"] / SENTINEL_NAME
    if present:
        generation = ocx_db["generation"] if ocx_db and "generation" in ocx_db else ("config-only" if ocx_files else "empty")
        sources.append({
            "id": LEGACY_SOURCE_ID, "kind": "ocx", "label": f"OCX {generation}", "generation": generation,
            "dirs": {role: str(path) for role, path in ocx_dirs.items()},
            "files": ocx_files, "database": ocx_db,
            "populated": bool(ocx_db and ocx_db.get("populated")),
            "retired": sentinel.is_file() or bool(ocx_db and ocx_db.get("fenced")),
            "migratable": True,
        })
        bases = {"config": layout.xdg_config_home, "data": layout.xdg_data_home, "cache": layout.xdg_cache_home}
        for role, path in ocx_dirs.items():
            if path.exists() and _is_custom(path, bases[role]):
                conflicts.append({"kind": "custom_path", "source": LEGACY_SOURCE_ID, "path": str(path),
                                  "resolved": str(path.resolve()), "blocks_apply": True,
                                  "detail": f"OCX {role} directory is a symlink; move it or decide by hand"})

    # Shared Pitloop files that a migration reads but never moves.
    shared_files = [
        _file_entry(path, category) for path, category in (
            (layout.profiles_path, "profiles_registry"), (layout.legacy_models_path, "models"),
        ) if path.is_file()
    ]
    if shared_files:
        sources.append({"id": "pitloop-shared", "kind": "pitloop_shared", "label": "Pitloop shared files",
                        "files": shared_files, "database": None, "populated": False, "retired": False,
                        "migratable": False})

    # Named Pitloop profiles: registered ones and directories on disk with no registry entry.
    default_name: str | None = None
    profiles: dict[str, Any] = {}
    try:
        default_name, profiles = load_workspace_profiles(layout.profiles_path, home_dir=layout.home_dir)
    except ValueError as error:
        conflicts.append({"kind": "invalid_registry", "path": str(layout.profiles_path), "blocks_apply": True,
                          "detail": str(error)})
    on_disk: set[str] = set()
    for root in (layout.xdg_config_home / "pitloop" / "profiles", layout.xdg_data_home / "pitloop" / "profiles"):
        if root.is_dir():
            on_disk |= {child.name for child in root.iterdir() if child.is_dir() and PROFILE_NAME_RE.fullmatch(child.name)}
    db_owners: dict[str, list[str]] = {}
    for name in sorted(set(profiles) | on_disk):
        profile = profiles.get(name)
        expected = layout.profile_paths(name)
        paths = {key: Path(value) for key, value in profile.to_dict().items() if key.endswith("_path")} if profile else expected
        custom = sorted(key for key, value in paths.items() if Path(value) != expected[key])
        dirs = layout.profile_dirs(name)
        files, extra = _scan_dirs(dirs, _PROFILE_OWNED, source_id=f"profile:{name}")
        for key in custom:  # files at custom locations still belong to the profile
            path = Path(paths[key])
            for candidate in ([path, Path(f"{path}-wal"), Path(f"{path}-shm")] if key == "db_path" else [path]):
                if candidate.is_file():
                    files.append(_file_entry(candidate, "custom_" + key.removesuffix("_path")))
        unmanaged += extra
        db_info = _inspect_db(Path(paths["db_path"]))
        db_owners.setdefault(str(Path(paths["db_path"]).expanduser().resolve()), []).append(name)
        sources.append({
            "id": f"profile:{name}", "kind": "pitloop_profile", "name": name, "label": f"Pitloop profile {name}",
            "registered": profile is not None, "is_default": name == default_name,
            "paths": {key: str(value) for key, value in paths.items()}, "files": files, "database": db_info,
            "populated": bool(db_info and db_info.get("populated")), "retired": False, "migratable": False,
        })
        if profile is None:
            conflicts.append({"kind": "unregistered_profile_dir", "source": f"profile:{name}", "blocks_apply": False,
                              "detail": f"profile directories for {name!r} exist but the registry has no entry"})
        for key in custom:
            conflicts.append({"kind": "custom_path", "source": f"profile:{name}", "path": str(paths[key]),
                              "setting": key, "blocks_apply": False,
                              "detail": f"profile {name!r} sets a custom {key}; it is reported and left untouched"})
    legacy_key = str(ocx_db_path.expanduser().resolve())
    for db_key, owners in sorted(db_owners.items()):
        if len(owners) > 1 or (db_key == legacy_key and owners):
            sharing = owners + ([LEGACY_SOURCE_ID] if db_key == legacy_key else [])
            conflicts.append({"kind": "shared_ledger", "path": db_key, "sources": sharing, "blocks_apply": True,
                              "detail": "more than one store points at the same database file"})
    return {"sources": sources, "conflicts": conflicts, "unmanaged_items": unmanaged, "default_profile": default_name,
            "registered_profiles": sorted(profiles)}


# ---------------------------------------------------------------- planning

def _select_source(sources: list[dict[str, Any]], requested: str | None) -> tuple[dict[str, Any] | None, str | None]:
    by_id = {item["id"]: item for item in sources}
    if requested:
        key = requested if requested in by_id else f"profile:{requested}"
        if requested in ("ocx", "ocx2", "ocx-v1", "ocx-v2", LEGACY_SOURCE_ID):
            key = LEGACY_SOURCE_ID
        if key not in by_id:
            return None, f"no source named {requested!r} in this home"
        return by_id[key], None
    return by_id.get(LEGACY_SOURCE_ID), None


def _plan(layout: MigrationLayout, found: dict[str, Any], source: dict[str, Any] | None, target: str) -> dict[str, Any]:
    target_paths = layout.profile_paths(target)
    existing_target = next((s for s in found["sources"] if s.get("id") == f"profile:{target}"), None)
    destination = {
        "profile": target,
        "profiles_path": str(layout.profiles_path),
        "paths": {key: str(value) for key, value in target_paths.items()},
        "existing_paths": sorted(str(path) for path in target_paths.values() if path.exists()),
        "registered": bool(existing_target and existing_target.get("registered")),
        "becomes_default": found["default_profile"] is None,
        "staging_root": str(layout.staging_root / target),
    }
    conflicts: list[dict[str, Any]] = []
    owned: list[dict[str, Any]] = []
    if source is None or source["kind"] != "ocx":
        return {"destination": destination, "conflicts": conflicts, "owned_changes": owned}
    if existing_target is not None:
        if existing_target.get("populated") and source.get("populated"):
            conflicts.append({
                "kind": "two_populated_ledgers", "blocks_apply": True,
                "ledgers": [source["database"]["path"], existing_target["database"]["path"]],
                "detail": "both the legacy store and the target profile hold work; Pitloop never merges or picks one",
            })
        else:
            conflicts.append({"kind": "target_exists", "blocks_apply": True, "profile": target,
                              "detail": f"profile {target!r} already exists; choose a new --target-profile"})
    elif destination["existing_paths"]:
        conflicts.append({"kind": "target_path_exists", "blocks_apply": True, "paths": destination["existing_paths"],
                          "detail": "destination files already exist; Pitloop never writes over them"})
    if source.get("retired"):
        conflicts.append({"kind": "retired_source", "blocks_apply": True, "source": source["id"],
                          "detail": "the legacy store is already fenced or migrated"})
    if not source.get("database"):
        conflicts.append({"kind": "no_source_ledger", "blocks_apply": True, "source": source["id"],
                          "detail": "the legacy store has no ocx.db; nothing to migrate (no empty ledger is created)"})
    stage = layout.staging_root / target / "<run>"
    dirs = {role: Path(path) for role, path in source["dirs"].items()}
    if source.get("database"):
        owned.append({"action": "fence", "path": source["database"]["path"],
                      "detail": "write-blocking triggers on every table for the whole migration (kept after switch)"})
        owned.append({"action": "backup", "from": source["database"]["path"], "to": str(stage / "backup" / "ocx.db"),
                      "detail": "SQLite online backup (committed WAL frames included); read-only snapshot"})
        owned.append({"action": "stage", "from": str(stage / "backup" / "ocx.db"), "to": str(stage / "staged" / "pitloop.db")})
        owned.append({"action": "place", "from": str(stage / "staged" / "pitloop.db"), "to": str(target_paths["db_path"])})
    for role, name, key in _COPY_TO_PROFILE:
        origin = _models_origin(layout, dirs) if key == "models_path" else dirs[role] / name
        if origin is not None and origin.is_file():
            owned.append({"action": "copy", "from": str(origin), "to": str(target_paths[key])})
    owned.append({"action": "register_profile", "path": str(layout.profiles_path), "profile": target,
                  "detail": "one atomic registry replace (the reader switch)"
                            + ("; becomes default_profile" if destination["becomes_default"] else "")})
    owned.append({"action": "write_sentinel", "path": str(dirs["data"] / SENTINEL_NAME)})
    owned.append({"action": "write_manifest", "path": str(stage / MANIFEST_NAME)})
    return {"destination": destination, "conflicts": conflicts, "owned_changes": owned}


def _models_origin(layout: MigrationLayout, dirs: Mapping[str, Path]) -> Path | None:
    primary = dirs["config"] / "models.toml"
    if primary.is_file():
        return primary
    return layout.legacy_models_path if layout.legacy_models_path.is_file() else None


def preview_profile_migration(
    *,
    home_dir: Path | str | None = None,
    xdg_config_home: Path | str | None = None,
    xdg_data_home: Path | str | None = None,
    xdg_cache_home: Path | str | None = None,
    profiles_path: Path | str | None = None,
    source: str | None = None,
    target_profile: str | None = None,
) -> dict[str, Any]:
    """M04: report sources, destinations, owned changes, conflicts, unmanaged items and blockers.

    Guaranteed read-only: no file, directory, mtime, or database in the home is written.
    """
    target = target_profile or DEFAULT_TARGET_PROFILE
    if not PROFILE_NAME_RE.fullmatch(target):
        raise MigrationError(f"Invalid target profile name {target!r}")
    layout = MigrationLayout.build(
        home_dir=home_dir, xdg_config_home=xdg_config_home, xdg_data_home=xdg_data_home,
        xdg_cache_home=xdg_cache_home, profiles_path=profiles_path,
    )
    return _preview(layout, source=source, target=target)


def _preview(layout: MigrationLayout, *, source: str | None, target: str) -> dict[str, Any]:
    found = _discover(layout)
    selected, problem = _select_source(found["sources"], source)
    plan = _plan(layout, found, selected, target)
    conflicts = found["conflicts"] + plan["conflicts"]
    blockers: list[dict[str, Any]] = []
    if problem:
        blockers.append({"kind": "unknown_source", "detail": problem})
    elif selected is None:
        blockers.append({"kind": "no_legacy_store", "detail": "no legacy OCX store found; nothing to migrate"})
    elif selected["kind"] != "ocx":
        blockers.append({"kind": "source_already_pitloop_profile", "source": selected["id"],
                         "detail": "this source is already a Pitloop profile; it stays untouched"})
    elif selected.get("database"):
        blockers += [dict(item, source=selected["id"]) for item in selected["database"].get("blockers", [])]
    blockers += [
        {"kind": item["kind"], "detail": item["detail"], "conflict": True}
        for item in conflicts if item.get("blocks_apply") and (selected is not None and selected["kind"] == "ocx")
        and (item.get("source") in (None, LEGACY_SOURCE_ID))
    ]
    return {
        "mode": "preview",
        "read_only": True,
        "layout": layout.to_dict(),
        "selected_source": selected["id"] if selected else None,
        "target_profile": target,
        "sources": found["sources"],
        "destinations": [plan["destination"]] if selected is not None and selected["kind"] == "ocx" else [],
        "owned_changes": plan["owned_changes"],
        "conflicts": conflicts,
        "unmanaged_items": found["unmanaged_items"],
        "blockers": blockers,
        "ready": not blockers,
    }


def render_preview_text(report: Mapping[str, Any]) -> str:
    lines = ["Profile migration preview (read-only; nothing was written)"]
    lines.append(f"source: {report.get('selected_source') or '-'} -> target profile: {report.get('target_profile')}")
    lines.append("sources:")
    for item in report.get("sources", []):
        database = item.get("database") or {}
        counts = database.get("row_counts", {})
        state = "populated" if item.get("populated") else "empty"
        extra = f" tasks={counts['tasks']}" if "tasks" in counts else ""
        flags = " retired" if item.get("retired") else ""
        lines.append(f"  - {item['id']} [{item.get('label', item['kind'])}] files={len(item.get('files', []))} ledger={state}{extra}{flags}")
    lines.append("destinations:")
    for item in report.get("destinations", []):
        lines.append(f"  - profile {item['profile']} · db={item['paths']['db_path']}"
                     + (" · becomes default" if item.get("becomes_default") else ""))
    if not report.get("destinations"):
        lines.append("  (none)")
    for title, key, render in (
        ("owned changes (planned, not done)", "owned_changes",
         lambda c: f"{c['action']}: " + (f"{c['from']} -> {c['to']}" if "from" in c else c.get("path", ""))),
        ("conflicts", "conflicts", lambda c: f"{c['kind']}: {c['detail']}" + (" [blocks apply]" if c.get("blocks_apply") else "")),
        ("unmanaged items (your decision; left in place)", "unmanaged_items", lambda c: f"{c['kind']}: {c['path']}"),
        ("blockers", "blockers", lambda c: f"{c['kind']}: {c['detail']}"),
    ):
        items = report.get(key, [])
        lines.append(f"{title}: {len(items)}")
        lines.extend(f"  - {render(item)}" for item in items)
    if report.get("ready"):
        lines.append(f"next: pitloop profile migrate --apply --target-profile {report.get('target_profile')}")
    else:
        lines.append("next: resolve the blockers above, then preview again")
    return "\n".join(lines)


# ---------------------------------------------------------------- parity

# Each facet is a list of (required tables, query). A query whose tables are absent is skipped on
# both sides; a query that fails records the same error string on both sides.
_FACETS: dict[str, tuple[tuple[tuple[str, ...], str], ...]] = {
    "task_ids": ((("tasks",), "SELECT project, task_id FROM tasks ORDER BY project, task_id"),),
    "attempt_ids": (
        (("tasks",), "SELECT project, task_id, attempt_id FROM tasks ORDER BY project, task_id"),
        (("launch_claims",), "SELECT launch_id, project, task_id, attempt_id FROM launch_claims ORDER BY launch_id"),
    ),
    "branch_refs": (
        (("tasks",), "SELECT project, task_id, branch, base_ref, base_sha, worktree FROM tasks ORDER BY project, task_id"),
        (("cuts",), "SELECT line_hash, ref, base_sha FROM cuts ORDER BY line_hash"),
    ),
    "commit_refs": (
        (("verifications",), "SELECT verification_id, base_sha, head_sha FROM verifications ORDER BY verification_id"),
        (("critic_reviews",), "SELECT review_id, base_sha, head_sha FROM critic_reviews ORDER BY review_id"),
        (("waivers",), "SELECT waiver_id, head_sha FROM waivers ORDER BY waiver_id"),
    ),
    "contract_fingerprints": (
        (("verifications",), "SELECT verification_id, contract_fingerprint FROM verifications ORDER BY verification_id"),
        (("critic_reviews",), "SELECT review_id, contract_fingerprint FROM critic_reviews ORDER BY review_id"),
        (("launch_claims",), "SELECT launch_id, contract_fingerprint FROM launch_claims ORDER BY launch_id"),
    ),
    "review_counts": (
        (("tasks",), "SELECT project, task_id, review_rounds FROM tasks ORDER BY project, task_id"),
        (("critic_reviews",), "SELECT project, task_id, COUNT(*) FROM critic_reviews GROUP BY project, task_id ORDER BY project, task_id"),
        (("reviews",), "SELECT COUNT(*) FROM reviews"),
    ),
    "approvals": (
        (("waivers",), "SELECT * FROM waivers ORDER BY waiver_id"),
        (("review_round_authorizations",), "SELECT * FROM review_round_authorizations ORDER BY auth_id"),
    ),
    "event_order": (
        (("task_events",), "SELECT event_id, project, task_id, from_state, to_state, source, created_at FROM task_events ORDER BY event_id"),
        (("launch_claim_events",), "SELECT event_id, launch_id, event_kind FROM launch_claim_events ORDER BY event_id"),
        (("goal_control_events",), "SELECT * FROM goal_control_events ORDER BY event_id"),
    ),
    "pending_requests": (
        (("planner_delivery_queue",), "SELECT * FROM planner_delivery_queue WHERE status = 'pending' ORDER BY delivery_id"),
        (("decisions",), "SELECT * FROM decisions ORDER BY decision_id"),
    ),
    "lesson_revisions": (
        (("lessons",), "SELECT lesson_id, fingerprint, revision, status, parent_lesson_id FROM lessons ORDER BY lesson_id"),
        (("task_lessons",), "SELECT * FROM task_lessons ORDER BY project, task_id, attempt_id, lesson_id, lesson_revision"),
    ),
}


def _facet_values(conn: sqlite3.Connection) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for facet, queries in _FACETS.items():
        parts: list[Any] = []
        for needed, query in queries:
            if not all(_has(conn, table) for table in needed):
                parts.append(None)
                continue
            try:
                parts.append(_rows(conn.execute(query)))
            except sqlite3.DatabaseError as error:
                parts.append(f"error: {error}")
        values[facet] = parts
    tables: dict[str, Any] = {}
    for name in _tables(conn):
        try:
            rows = _rows(conn.execute(f"SELECT * FROM {_quote(name)} ORDER BY rowid"))
        except sqlite3.OperationalError:  # WITHOUT ROWID tables: order by every column
            columns = ", ".join(str(i + 1) for i in range(len(_columns(conn, name))))
            rows = _rows(conn.execute(f"SELECT * FROM {_quote(name)} ORDER BY {columns}"))
        tables[name] = {"rows": len(rows), "sha256": _digest(rows)}
    values["table_digests"] = tables
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_sequence'").fetchone():
        values["autoincrement"] = _rows(conn.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name"))
    else:
        values["autoincrement"] = []
    return values


def _parity_mismatches(left: Mapping[str, Any], right: Mapping[str, Any]) -> list[str]:
    return sorted(name for name in set(left) | set(right) if left.get(name) != right.get(name))


# ---------------------------------------------------------------- sqlite write helpers (upgrade only)

def _install_fence(conn: sqlite3.Connection) -> int:
    installed = 0
    for table in _tables(conn):
        for op in ("INSERT", "UPDATE", "DELETE"):
            name = f"{FENCE_PREFIX}{table}_{op.lower()}"
            conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS {_quote(name)} BEFORE {op} ON {_quote(table)} "
                f"BEGIN SELECT RAISE(ABORT, '{FENCE_MESSAGE}'); END"
            )
            installed += 1
    return installed


def _drop_fence(conn: sqlite3.Connection) -> None:
    for name in _fence_triggers(conn):
        conn.execute(f"DROP TRIGGER IF EXISTS {_quote(name)}")


def _sqlite_copy(source: sqlite3.Connection, destination: Path) -> None:
    """Online backup into a fresh single-file database (rollback journal, nothing left in a -wal)."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    target = sqlite3.connect(destination, isolation_level=None)
    try:
        source.backup(target)
        target.execute("PRAGMA journal_mode = DELETE")
        _drop_fence(target)
    finally:
        target.close()


def _copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def _place_file(source: Path, destination: Path) -> None:
    """Copy into the destination directory under a temporary name, fsync, then rename into place."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.migrating")
    try:
        shutil.copy2(source, temporary)
        with open(temporary, "rb") as stream:
            os.fsync(stream.fileno())
        if destination.exists():
            raise FileExistsError(f"refusing to overwrite {destination}")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


# ---------------------------------------------------------------- manifest

def _seal(manifest: dict[str, Any]) -> dict[str, Any]:
    body = {key: value for key, value in manifest.items() if key != "integrity"}
    manifest["integrity"] = {"algorithm": "sha256", "scope": "canonical JSON of every other key",
                             "digest": _digest(body)}
    return manifest


def _write_manifest(path: Path, manifest: dict[str, Any]) -> None:
    _seal(manifest)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def verify_restore_manifest(path: Path | str) -> list[str]:
    """Return problems with a restore manifest: a broken seal or a backup file whose hash changed."""
    manifest = json.loads(Path(path).read_text(encoding="utf-8"))
    problems: list[str] = []
    body = {key: value for key, value in manifest.items() if key != "integrity"}
    if manifest.get("integrity", {}).get("digest") != _digest(body):
        problems.append("manifest digest does not match its contents")
    for entry in manifest.get("files", []):
        backup = Path(entry["backup_path"])
        if not backup.is_file():
            problems.append(f"missing backup {backup}")
        elif _sha256_file(backup) != entry["sha256"]:
            problems.append(f"backup changed: {backup}")
    return problems


def _phase(manifest: dict[str, Any], phase: str, clock: Callable[[], datetime] | None) -> None:
    manifest["phase"] = phase
    manifest["phases"].append({"phase": phase, "at": _iso(_now(clock))})


# ---------------------------------------------------------------- upgrade

def upgrade_profile(
    *,
    target_profile: str,
    source: str | None = None,
    home_dir: Path | str | None = None,
    xdg_config_home: Path | str | None = None,
    xdg_data_home: Path | str | None = None,
    xdg_cache_home: Path | str | None = None,
    profiles_path: Path | str | None = None,
    make_default: bool | None = None,
    clock: Callable[[], datetime] | None = None,
    after_stage: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """M05: back up, stage, verify, and switch ONE legacy store into ONE named profile.

    Returns a result dict whose "status" is "completed", "blocked" (nothing written), or "aborted"
    (staging removed, source unfenced). after_stage is a test seam that sees the staged database
    path before parity runs.
    """
    if not isinstance(target_profile, str) or not PROFILE_NAME_RE.fullmatch(target_profile):
        raise MigrationError(f"Invalid target profile name {target_profile!r}")
    layout = MigrationLayout.build(
        home_dir=home_dir, xdg_config_home=xdg_config_home, xdg_data_home=xdg_data_home,
        xdg_cache_home=xdg_cache_home, profiles_path=profiles_path,
    )
    report = _preview(layout, source=source, target=target_profile)
    base = {"mode": "apply", "target_profile": target_profile, "source": report["selected_source"],
            "conflicts": report["conflicts"], "unmanaged_items": report["unmanaged_items"]}
    lock_dir = layout.staging_root / target_profile
    if (lock_dir / LOCK_NAME).exists():
        report["blockers"].append({"kind": "migration_in_progress", "detail": f"{lock_dir / LOCK_NAME} exists"})
    if report["blockers"]:
        return {**base, "status": "blocked", "phase": None, "blockers": report["blockers"], "writes": []}

    selected = next(item for item in report["sources"] if item["id"] == report["selected_source"])
    dirs = {role: Path(path) for role, path in selected["dirs"].items()}
    source_db = Path(selected["database"]["path"])
    target_paths = layout.profile_paths(target_profile)

    # Pause: exclusive lock for this target. O_EXCL makes two concurrent migrations impossible.
    created_dirs = [parent for parent in (lock_dir, *lock_dir.parents) if not parent.exists()]
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / LOCK_NAME
    try:
        handle = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return {**base, "status": "blocked", "phase": None, "writes": [],
                "blockers": [{"kind": "migration_in_progress", "detail": f"{lock_path} exists"}]}
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        json.dump({"target_profile": target_profile, "source": str(source_db), "pid": os.getpid(),
                   "at": _iso(_now(clock))}, stream)
    run_dir = lock_dir / _now(clock).strftime("%Y%m%dT%H%M%S%fZ")
    placed: list[Path] = []
    switched = False
    conn = sqlite3.connect(source_db, isolation_level=None, timeout=10)
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("BEGIN IMMEDIATE")
        fence_count = _install_fence(conn)
        conn.execute("COMMIT")
        # The fence is up: nothing can change the source now. Re-run the gates on the live file.
        late = _blockers(conn)
        if late:
            return {**base, "status": "blocked", "phase": None, "blockers": late,
                    "writes": [], **_rollback(conn, run_dir, placed)}

        run_dir.mkdir(parents=True)
        backup_dir, staged_dir = run_dir / "backup", run_dir / "staged"
        manifest: dict[str, Any] = {
            "format": MANIFEST_FORMAT,
            "target_profile": target_profile,
            "created_at": _iso(_now(clock)),
            "layout": layout.to_dict(),
            "source": {"id": selected["id"], "kind": selected["kind"], "generation": selected.get("generation"),
                       "db_path": str(source_db), "dirs": selected["dirs"]},
            "destination": {key: str(value) for key, value in target_paths.items()},
            "phase": None,
            "phases": [],
            "files": [],
            "fence": {"db_path": str(source_db), "triggers": fence_count, "message": FENCE_MESSAGE},
            "unmanaged_items": [item["path"] for item in report["unmanaged_items"]],
        }
        manifest_path = run_dir / MANIFEST_NAME

        # Backup: immutable snapshot of the database (WAL included) and every owned file.
        backup_db = backup_dir / source_db.name
        _sqlite_copy(conn, backup_db)
        manifest["files"].append({"role": "database", "source_path": str(source_db), "backup_path": str(backup_db),
                                  "sha256": _sha256_file(backup_db), "size": backup_db.stat().st_size})
        copies: list[tuple[str, Path, Path]] = []
        for role, name, key in _COPY_TO_PROFILE:
            origin = _models_origin(layout, dirs) if key == "models_path" else dirs[role] / name
            if origin is None or not origin.is_file():
                continue
            saved = backup_dir / role / origin.name
            _copy_file(origin, saved)
            copies.append((key, origin, saved))
            manifest["files"].append({"role": key.removesuffix("_path"), "source_path": str(origin),
                                      "backup_path": str(saved), "sha256": _sha256_file(saved),
                                      "size": saved.stat().st_size, "destination_path": str(target_paths[key])})
        for entry in manifest["files"]:
            os.chmod(entry["backup_path"], 0o444)
        settings = _read_json(dirs["config"] / "config.json")
        manifest["settings"] = {"config_sha256": next((f["sha256"] for f in manifest["files"] if f["role"] == "config"), None),
                                "keys": sorted(settings) if isinstance(settings, dict) else []}
        manifest["hook_registrations"] = {
            "config_hooks": settings.get("hooks") if isinstance(settings, dict) else None,
            "unmanaged_hooks": [item["path"] for item in report["unmanaged_items"] if item.get("kind") == "hook"],
        }
        with closing_ro(backup_db) as snapshot:
            manifest["database"] = {
                "user_version": snapshot.execute("PRAGMA user_version").fetchone()[0],
                "schema_sha256": _digest(_rows(snapshot.execute(
                    "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"))),
                "row_counts": {name: snapshot.execute(f"SELECT COUNT(*) FROM {_quote(name)}").fetchone()[0]
                               for name in _tables(snapshot)},
            }
        _phase(manifest, "backup", clock)
        _write_manifest(manifest_path, manifest)

        # Stage: destination database and files, still invisible to every reader.
        staged_db = staged_dir / "pitloop.db"
        with closing_ro(backup_db) as snapshot:
            _sqlite_copy(snapshot, staged_db)
        staged_files: list[tuple[str, Path]] = []
        for key, origin, saved in copies:
            staged = staged_dir / Path(target_paths[key]).name
            _copy_file(saved, staged)
            os.chmod(staged, 0o644)
            staged_files.append((key, staged))
        manifest["staged"] = {"db_path": str(staged_db), "files": {key: str(path) for key, path in staged_files}}
        _phase(manifest, "staged", clock)
        _write_manifest(manifest_path, manifest)
        if after_stage is not None:
            after_stage(staged_db)

        # Verify: source (fenced, live) == snapshot == staged, facet by facet; files by hash.
        source_facets = _facet_values(conn)
        with closing_ro(backup_db) as snapshot:
            backup_facets = _facet_values(snapshot)
        with closing_ro(staged_db) as staged:
            staged_facets = _facet_values(staged)
        mismatches = sorted(set(_parity_mismatches(source_facets, staged_facets))
                            | set(_parity_mismatches(backup_facets, staged_facets)))
        for key, staged in staged_files:
            origin = next(o for k, o, _ in copies if k == key)
            if _sha256_file(origin) != _sha256_file(staged):
                mismatches.append(f"file:{key}")
        if mismatches:
            return {**base, "status": "aborted", "phase": "staged", "mismatches": mismatches,
                    "detail": "parity check failed; staging removed and the source unfenced",
                    "writes": [], **_rollback(conn, run_dir, placed)}
        manifest["parity"] = {"result": "match", "facets": {name: _digest(value) for name, value in staged_facets.items()}}
        _phase(manifest, "verified", clock)
        _write_manifest(manifest_path, manifest)

        # Switch: place files (not yet visible), then one atomic registry replace makes them live.
        for path in target_paths.values():
            if path.exists():
                raise FileExistsError(f"destination appeared during migration: {path}")
        _place_file(staged_db, target_paths["db_path"])
        placed.append(target_paths["db_path"])
        for key, staged in staged_files:
            _place_file(staged, target_paths[key])
            placed.append(target_paths[key])
        registered = register_migrated_profile(
            target_profile, paths=target_paths, profiles_path=layout.profiles_path, make_default=make_default,
        )
        switched = True
        sentinel = dirs["data"] / SENTINEL_NAME
        _atomic_json(sentinel, {"migrated_to_profile": target_profile, "db_path": str(target_paths["db_path"]),
                                "manifest": str(manifest_path), "at": _iso(_now(clock)),
                                "fence": "every table rejects INSERT, UPDATE and DELETE"})
        manifest["switch"] = {"registry": registered, "sentinel": str(sentinel)}
        _phase(manifest, "switched", clock)
        _write_manifest(manifest_path, manifest)
        _phase(manifest, "completed", clock)
        _write_manifest(manifest_path, manifest)
        return {
            **base, "status": "completed", "phase": "completed", "manifest_path": str(manifest_path),
            "backup_dir": str(backup_dir), "profile": {key: str(value) for key, value in target_paths.items()},
            "registry": registered, "sentinel": str(sentinel), "parity": manifest["parity"],
            "writes": [str(path) for path in placed] + [str(layout.profiles_path), str(sentinel), str(manifest_path)],
        }
    except BaseException:
        if not switched:
            _rollback(conn, run_dir, placed)
        raise
    finally:
        conn.close()
        lock_path.unlink(missing_ok=True)
        for directory in created_dirs:  # a blocked or aborted run leaves no empty directories behind
            try:
                directory.rmdir()
            except OSError:
                break


def _rollback(conn: sqlite3.Connection, run_dir: Path, placed: list[Path]) -> dict[str, Any]:
    """Undo everything before the switch: placed files, staging, and the source fence."""
    for path in placed:
        path.unlink(missing_ok=True)
    placed.clear()
    if run_dir.exists():
        shutil.rmtree(run_dir)
    if conn.in_transaction:
        conn.execute("ROLLBACK")
    _drop_fence(conn)
    return {"source_unfenced": not _fence_triggers(conn), "staging_removed": not run_dir.exists()}


@contextmanager
def closing_ro(path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        yield conn
    finally:
        conn.close()


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)
