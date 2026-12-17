"""v1.6 P6a: read-only profile migration preview (M04) and single-profile staged upgrade (M05).

Preview (M04) reads a home directory and reports what a migration from the legacy OCX store into a
named Pitloop workspace profile would do. It never writes to the home: SQLite files are inspected
through a private snapshot copy (main file plus committed WAL frames) in a system temporary
directory, so the source database, its -wal and its -shm stay byte-identical, mtimes included.

Upgrade (M05) moves ONE legacy store into ONE target profile and leaves every other profile alone:

1. Pre-flight gates run read-only and fail closed before any write (live workers and jobs, active
   leases and claims, unconfirmed deliveries, stale or unresolved bindings, two populated ledgers,
   existing targets, and any store reached through a link).
2. Pause: an exclusive lock beside the canonical source ledger, so two migrations of one source
   can never overlap, whatever their targets. The gates run again under that lock. Then one write
   transaction on the source stays open for the whole copy: no client can write, and a crash makes
   SQLite roll the uncommitted fence back. The journal mode is left alone: idle connections may stay
   open, an active writer makes the run refuse.
3. Backup: SQLite's online backup API copies the source, committed WAL frames included, into an
   immutable snapshot; config and state files are copied beside it. A hashed restore manifest
   records every file, the schema, row counts, settings, hook registrations and the phase.
4. Stage: the snapshot is copied the same way into the staged destination database. The legacy
   store has no profile name, so its inbox and job rows carry the profile key "" (or "ocx"). They
   are re-keyed to the target profile; otherwise the new profile could not see its own requests.
   Job handles and every other value stay verbatim.
5. Verify: task and attempt IDs, branch and commit refs, contract fingerprints, review counts,
   approvals, event order, pending requests, lesson revisions and a digest of every table must match
   between source, snapshot and staged copy (after the same re-keying). Any mismatch releases the
   source and deletes staging.
6. Switch, under the shared registry lock (bounded wait): the target is checked again, files move
   into the profile paths, the source is retired (the shared retirement marker and the fence
   triggers in one commit, a sentinel file, and no write permission on the ledger and its -wal),
   and then the registry gains the profile in one atomic replace. A crash between the retirement
   and the registry write is reported as an interrupted switch, with its manifest and backup. The source is retired first: no moment has two
   writable stores. The destination never carries the marker or a fence trigger.

Copies never get wider permissions than their source, and new directories are private (0700).

Every location comes from explicit parameters (home_dir, xdg_*_home, profiles_path). Nothing here
reads environment variables, so a synthetic home can never fall through to the real one.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import stat
import tempfile
from typing import Any
import uuid

from .schema import (
    LEDGER_RETIRED_TABLE,
    clear_ledger_retired_marker,
    ensure_delegation_jobs_schema,
    ensure_planner_delivery_schema,
    read_ledger_retired_marker,
    write_ledger_retired_marker,
)
from .workspace_profiles import (
    PROFILE_NAME_RE,
    RETIRED_STORE_SENTINEL,
    default_profiles_registry_path,
    RegistryBusy,
    load_workspace_profiles,
    register_migrated_profile_locked,
    registry_lock,
)

WRITE_BITS = 0o222
MIGRATION_PHASES = ("backup", "staged", "verified", "switched", "completed")
MANIFEST_FORMAT = "pitloop-restore-manifest/1"
MANIFEST_NAME = "restore-manifest.json"
SENTINEL_NAME = RETIRED_STORE_SENTINEL
LOCK_NAME = ".migration.lock"  # one per target profile, in staging
REGISTRY_LOCK_TIMEOUT_SEC = 2.0  # bounded: the source write lock is held while we wait for it
SOURCE_LOCK_NAME = ".ocx.db.migration.lock"  # one per source ledger, beside the canonical file
DEFAULT_TARGET_PROFILE = "default"
LEGACY_SOURCE_ID = "ocx"
# ocx.schema reads any trigger with this prefix as a retired ledger, even without a marker row.
FENCE_PREFIX = "pitloop_migration_fence_"
FENCE_MESSAGE = "pitloop: store fenced by profile migration; use the migrated Pitloop profile"

LIVE_WORKER_STATES = ("running", "verifying", "reviewing")
ACTIVE_CLAIM_STATUSES = ("pending", "claimed", "confirmed")
UNCONFIRMED_DELIVERY_STATUSES = ("ambiguous", "unresolved")
# Tables whose "profile" column names the workspace profile (elsewhere "profile" is a model tier).
PROFILE_KEYED_TABLES = (
    "planner_delivery_queue", "planner_delivery_events", "planner_delivery_actions",
    "delegation_jobs", "delegation_job_events", "delegation_job_owners",
)
SOURCE_PROFILE_KEYS = ("", "ocx")  # what an unnamed legacy store writes there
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
        "ocx.db-journal": "database_journal",
        "state.json": "state", "diagnostics.jsonl": "metrics", "alias-usage.json": "metrics",
        SENTINEL_NAME: "migration_sentinel", SOURCE_LOCK_NAME: "migration_lock",
    },
    "cache": {"active-override.json": "local_override", "discovered-models.json": "cache"},
}
_PROFILE_OWNED: dict[str, dict[str, str]] = {
    "config": {"config.json": "config", "models.toml": "models"},
    "data": {
        "pitloop.db": "database", "pitloop.db-wal": "database_wal", "pitloop.db-shm": "database_shm",
        "pitloop.db-journal": "database_journal",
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


def _rows(cursor: sqlite3.Cursor, target: str | None = None) -> list[list[Any]]:
    """All rows; with a target, show legacy values of the "profile" column as that profile."""
    rows = [[_jsonable(cell) for cell in row] for row in cursor.fetchall()]
    names = [column[0] for column in cursor.description]
    if target is not None and "profile" in names:
        index = names.index("profile")
        for row in rows:
            if row[index] in SOURCE_PROFILE_KEYS:
                row[index] = target
    return rows


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _file_entry(path: Path, category: str, *, read: bool = True) -> dict[str, Any]:
    info = path.lstat()
    entry: dict[str, Any] = {"path": str(path), "category": category, "size": info.st_size, "mtime_ns": info.st_mtime_ns}
    if read and not path.is_symlink() and path.is_file():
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


def _fence_triggers(conn: sqlite3.Connection, migration_id: str | None = None) -> list[str]:
    """Fence trigger names; with a migration_id, only the ones that migration owns."""
    prefix = FENCE_PREFIX if migration_id is None else f"{FENCE_PREFIX}{migration_id}_"
    names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' ORDER BY name")]
    return [name for name in names if name.startswith(prefix)]


def _retirement_residue(conn: sqlite3.Connection) -> list[str]:
    """Retirement objects in a database: the shared marker table and any fence trigger."""
    found = [LEDGER_RETIRED_TABLE] if _has(conn, LEDGER_RETIRED_TABLE) else []
    return found + _fence_triggers(conn)


def _custom_location(layout: MigrationLayout, path: Path, *, database: bool = False) -> str | None:
    """Why path is not a plain file or directory of this home, or None. Never opens the path.

    Links above the home (or above an explicit XDG root outside it) are the machine's own layout and
    are fine. A link anywhere below it means that the data belongs to some other place.
    """
    roots = (layout.home_dir, layout.xdg_config_home, layout.xdg_data_home, layout.xdg_cache_home)
    anchor = next((root for root in roots if path.is_relative_to(root)), None)
    if anchor is None:
        return "is outside this home"
    try:
        resolved = path.resolve()
        if resolved != anchor.resolve() / path.relative_to(anchor):
            return f"is reached through a symlink (real location: {resolved})"
        if database and path.is_file() and path.stat().st_nlink > 1:
            return "has more than one hard link"
    except (OSError, RuntimeError) as error:
        return f"cannot be resolved: {error}"
    return None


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
        for suffix in ("-wal", "-journal"):  # a leftover journal rolls back in the copy, not in the source
            try:
                shutil.copyfile(f"{db_path}{suffix}", f"{copy}{suffix}")
            except FileNotFoundError:
                pass
        conn = sqlite3.connect(copy)
        try:
            yield conn
        finally:
            conn.close()


def _ledger_blockers(
    conn: sqlite3.Connection, now: float, own_profiles: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Run the gates on an in-memory copy in the current inbox and job schema; conn is only read.

    The producers upgrade an old queue when they open it, and that decides what its rows mean (an
    old "delivered" was never confirmed). The copy gets the same upgrade before it is judged.
    """
    memory = sqlite3.connect(":memory:", isolation_level=None)
    try:
        conn.backup(memory)
        ensure_delegation_jobs_schema(memory)
        ensure_planner_delivery_schema(memory)
        return _blockers(memory, now, own_profiles)
    finally:
        memory.close()


def _blockers(conn: sqlite3.Connection, now: float, own_profiles: tuple[str, ...] | None) -> list[dict[str, Any]]:
    """Unresolved work that makes a cutover unsafe. Read-only."""
    found: list[dict[str, Any]] = []
    marks = ",".join("?" for _ in LIVE_WORKER_STATES)
    # A supported v2 ledger from before the admission columns has no tasks.attempt_id: every task
    # there is attempt 1, which is what ensure_admission_schema fills in when it adds the column.
    task_attempt = "attempt_id" if "attempt_id" in _columns(conn, "tasks") else "1"
    if _has(conn, "tasks"):
        for project, task_id, attempt, state in conn.execute(
            f"SELECT project, task_id, {task_attempt}, state FROM tasks WHERE state IN ({marks}) ORDER BY project, task_id",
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
    for delivery_id, profile, project, task_id, status, lease, unresolved in conn.execute(
        "SELECT delivery_id, profile, project, task_id, status, lease_expires_at, binding_unresolved "
        "FROM planner_delivery_queue ORDER BY delivery_id"
    ):
        item = {"project": project, "task_id": task_id, "delivery_id": delivery_id}
        if status == "claimed":
            found.append({"kind": "active_inbox_claim", **item, "detail": "planner inbox delivery is leased (claimed)"})
        elif status in ("receipt_confirmed", "acked") and lease is not None and lease > now:
            # A lapsed lease is nobody's work: the destination settles it as the source would.
            found.append({"kind": "active_inbox_claim", **item,
                          "detail": f"a planner still holds the lease on this delivery ({status})"})
        elif status in UNCONFIRMED_DELIVERY_STATUSES:
            found.append({"kind": "unconfirmed_delivery", **item,
                          "detail": f"planner delivery is {status}; confirm or resolve it"})
        elif status == "pending" and unresolved:
            found.append({"kind": "unresolved_delivery_binding", **item,
                          "detail": "pending delivery has no complete recipient address, so nobody can claim it"})
        elif status == "pending" and own_profiles is not None and profile not in own_profiles:
            found.append({"kind": "foreign_profile_request", **item,
                          "detail": f"pending delivery belongs to profile {profile!r}, not to this store"})
    for job_id, profile, project, task_id, state, slot_held in conn.execute(
        "SELECT job_id, profile, project, task_id, state, slot_held FROM delegation_jobs ORDER BY created_at, job_id"
    ):
        item = {"project": project, "task_id": task_id, "job_id": job_id}
        if state == "running" or slot_held:
            found.append({"kind": "live_delegation_job", **item,
                          "detail": f"delegation job is {state} and " + ("still holds its worker slot" if slot_held else "has no result")})
        elif state == "queued" and own_profiles is not None and profile not in own_profiles:
            found.append({"kind": "foreign_profile_request", **item,
                          "detail": f"queued job belongs to profile {profile!r}, not to this store"})
    if _has(conn, "mcp_review_locks"):
        from .mcp_server import REVIEW_LOCK_TTL_SEC  # lazy: only ledgers with review locks need it

        for project, task_id in conn.execute(
            "SELECT project, task_id FROM mcp_review_locks WHERE claimed_at > ? ORDER BY project, task_id",
            (now - REVIEW_LOCK_TTL_SEC,),
        ):
            found.append({"kind": "active_review_lock", "project": project, "task_id": task_id,
                          "detail": "a review holds the admission lock for this task"})
    if _has(conn, "loop_runs"):
        for run_id, goal_id in conn.execute(
            "SELECT run_id, goal_id FROM loop_runs WHERE status = 'running' ORDER BY run_id"
        ):
            found.append({"kind": "live_loop_run", "run_id": run_id, "goal_id": goal_id,
                          "detail": "unattended loop run is still running; stop it first"})
    if _has(conn, "task_runtime_bindings"):
        task_state = "NULL"
        if _has(conn, "tasks"):
            same_attempt = "t.attempt_id = b.attempt_id" if task_attempt == "attempt_id" else "b.attempt_id = 1"
            task_state = ("(SELECT t.state FROM tasks t WHERE t.project = b.project AND t.task_id = b.task_id "
                          f"AND {same_attempt})")
        for project, task_id, attempt, pane, health, state in conn.execute(
            f"SELECT b.project, b.task_id, b.attempt_id, b.pane_id, b.runtime_health, {task_state} "
            "FROM task_runtime_bindings b WHERE b.status = 'active' ORDER BY b.project, b.task_id"
        ):
            if health != "live" or state not in LIVE_WORKER_STATES:
                found.append({"kind": "stale_binding", "project": project, "task_id": task_id, "attempt_id": attempt,
                              "detail": f"active binding to pane {pane} is {health} while the task is {state or 'missing'}"})
    return found


def _inspect(conn: sqlite3.Connection, now: float, own_profiles: tuple[str, ...] | None) -> dict[str, Any]:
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
    marker = read_ledger_retired_marker(conn)
    fenced = marker is not None
    pending = 0
    if "planner_delivery_queue" in counts:
        pending = conn.execute("SELECT COUNT(*) FROM planner_delivery_queue WHERE status = 'pending'").fetchone()[0]
    return {
        "generation": generation,
        "populated": any(counts.get(name, 0) > 0 for name in LEDGER_TABLES),
        "row_counts": counts,
        "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
        "fenced": fenced,
        "retired_to_profile": marker["target_profile"] if marker else None,
        "retired_by_migration": marker["migration_id"] if marker else None,
        "pending_deliveries": pending,
        "lesson_history": {"lessons": counts.get("lessons", 0), "task_lessons": counts.get("task_lessons", 0)},
        "goal_controls": counts.get("goal_execution_controls", 0),
        "metrics_rows": {name: counts[name] for name in METRIC_TABLES if name in counts},
        "worktrees": worktrees,
        # A retired ledger is refused as a whole, and its schema can no longer be upgraded.
        "blockers": [] if fenced else _ledger_blockers(conn, now, own_profiles),
    }


def _inspect_db(db_path: Path, now: float, own_profiles: tuple[str, ...] | None = None) -> dict[str, Any] | None:
    if not db_path.is_file():
        return None
    try:
        with _snapshot_connection(db_path) as conn:
            info = _inspect(conn, now, own_profiles)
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
    dirs: Mapping[str, Path], owned: Mapping[str, Mapping[str, str]], *, source_id: str, unsafe: set[Path],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    files: list[dict[str, Any]] = []
    unmanaged: list[dict[str, Any]] = []
    for role, root in dirs.items():
        if root in unsafe or not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if path.is_dir() and not path.is_symlink():
                continue
            category = owned.get(role, {}).get(str(relative))
            try:
                entry = _file_entry(path, category or "unmanaged", read=path not in unsafe)
            except FileNotFoundError:
                continue  # a running client or migration removed its temporary file meanwhile
            if category is not None:
                files.append(entry)
                continue
            kind = _classify_unmanaged(path, root)
            entry.update({
                "source": source_id, "kind": kind, "decision_required": kind != "backup",
                "action": "left in place; Pitloop never copies, moves, or deletes it",
            })
            unmanaged.append(entry)
    return files, unmanaged


def _custom_owned_paths(
    layout: MigrationLayout, dirs: Mapping[str, Path], owned: Mapping[str, Mapping[str, str]],
) -> dict[Path, str]:
    """Owned directories and files that really live elsewhere, with the reason. Opens nothing."""
    found: dict[Path, str] = {}
    for role, root in dirs.items():
        if not os.path.lexists(root):
            continue
        reason = _custom_location(layout, root)
        if reason is not None:
            found[root] = reason  # everything inside follows from this one finding
            continue
        for name, category in owned[role].items():
            path = root / name
            if os.path.lexists(path):
                reason = _custom_location(layout, path, database=category.startswith("database"))
                if reason is not None:
                    found[path] = reason
    return found


def _not_opened(path: Path, reason: str) -> dict[str, Any]:
    return {"path": str(path), "not_opened": reason, "populated": None, "blockers": []}


# Where install_harness_hooks() registers Pitloop hooks, relative to the home being migrated.
HARNESS_HOOK_FILES = (
    ("claude", (".claude", "settings.json")),
    ("codex", (".codex", "hooks.json")),
    ("agy", (".gemini", "config", "hooks.json")),
)
_PITLOOP_COMMAND = re.compile(r"\b(?:pitloop|ocx2?)\b", re.IGNORECASE)


def _hook_commands(node: Any, where: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], str]]:
    """Every (json key path, command) in a harness hook document, whatever its nesting."""
    if isinstance(node, dict):
        command = node.get("command")
        if isinstance(command, str):
            yield where, command
        for key, value in node.items():
            if key != "command":
                yield from _hook_commands(value, (*where, str(key)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _hook_commands(value, (*where, str(index)))


def _hook_scripts(layout: MigrationLayout, command: str) -> list[Path]:
    """Script files under the home being migrated that a hook command names. Never leaves that home."""
    home = str(layout.home_dir)
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    found: list[Path] = []
    for word in words:
        word = word.replace("${HOME}", home).replace("$HOME", home)
        if word.startswith("~/"):
            word = home + word[1:]
        if "/" not in word:
            continue
        path = Path(word)
        if path.is_absolute() and path.is_relative_to(layout.home_dir) \
                and _custom_location(layout, path) is None and path.is_file() and path not in found:
            found.append(path)
    return found


def _harness_hooks(layout: MigrationLayout) -> list[dict[str, Any]]:
    """Pitloop and OCX hook registrations in external harness configs, as unmanaged items.

    Reads only the files of HARNESS_HOOK_FILES under layout.home_dir, and only when none of them is
    reached through a link. A migration never writes them: they are reported for the user to keep,
    re-point or remove, and the restore manifest records them.
    """
    items: list[dict[str, Any]] = []
    action = "left in place; Pitloop never edits external harness configs during a migration"
    for harness, parts in HARNESS_HOOK_FILES:
        path = layout.home_dir.joinpath(*parts)
        if not os.path.lexists(path):
            continue
        reason = _custom_location(layout, path)
        if reason is not None:
            items.append({"path": str(path), "category": "unmanaged", "kind": "hook_config", "harness": harness,
                          "source": f"harness:{harness}", "not_opened": reason, "decision_required": True,
                          "action": action})
            continue
        document = _read_json(path)
        if document is None:
            items.append({**_file_entry(path, "unmanaged"), "kind": "hook_config", "harness": harness,
                          "source": f"harness:{harness}", "detail": "not valid JSON; not inspected",
                          "decision_required": True, "action": action})
            continue
        config_sha = _sha256_file(path)
        for where, command in _hook_commands(document):
            scripts = _hook_scripts(layout, command)
            names = " ".join([command, *(p.name for p in scripts)])
            if not _PITLOOP_COMMAND.search(names):
                continue
            event = next((key for key in reversed(where) if not key.isdigit() and key != "hooks"), "")
            items.append({"path": str(path), "category": "unmanaged", "kind": "hook", "harness": harness,
                          "source": f"harness:{harness}", "event": event, "where": ".".join(where),
                          "command": command, "sha256": config_sha, "decision_required": True, "action": action})
            for script in scripts:
                if any(item.get("path") == str(script) for item in items):
                    continue
                items.append({**_file_entry(script, "unmanaged"), "kind": "hook_script", "harness": harness,
                              "source": f"harness:{harness}", "referenced_by": str(path),
                              "decision_required": True, "action": action})
    return items


def _discover(layout: MigrationLayout, *, target: str, now: float) -> dict[str, Any]:
    conflicts: list[dict[str, Any]] = []
    unmanaged: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []

    # Legacy OCX store (v1 and v2 share these paths; the database schema tells them apart).
    ocx_dirs = layout.ocx_dirs()
    custom_ocx = _custom_owned_paths(layout, ocx_dirs, _OCX_OWNED)
    ocx_files, ocx_unmanaged = _scan_dirs(ocx_dirs, _OCX_OWNED, source_id=LEGACY_SOURCE_ID, unsafe=set(custom_ocx))
    unmanaged += ocx_unmanaged
    ocx_db_path = ocx_dirs["data"] / "ocx.db"
    ledger_paths = (ocx_dirs["data"], ocx_db_path, *(Path(f"{ocx_db_path}{suffix}") for suffix in ("-wal", "-shm", "-journal")))
    ledger_reason = next((custom_ocx[path] for path in ledger_paths if path in custom_ocx), None)
    if ledger_reason is not None:
        ocx_db: dict[str, Any] | None = _not_opened(ocx_db_path, ledger_reason)
    else:
        ocx_db = _inspect_db(ocx_db_path, now, (*SOURCE_PROFILE_KEYS, target))
    present = bool(ocx_files or ocx_unmanaged or custom_ocx)
    sentinel = ocx_dirs["data"] / SENTINEL_NAME
    sentinel_found = not custom_ocx.keys() & {ocx_dirs["data"], sentinel} and sentinel.is_file()
    sentinel_payload = _read_json(sentinel) if sentinel_found else None
    if present:
        generation = ocx_db["generation"] if ocx_db and "generation" in ocx_db else ("unknown" if ocx_db else "config-only" if ocx_files else "empty")
        sources.append({
            "id": LEGACY_SOURCE_ID, "kind": "ocx", "label": f"OCX {generation}", "generation": generation,
            "dirs": {role: str(path) for role, path in ocx_dirs.items()},
            "files": ocx_files, "database": ocx_db,
            "populated": bool(ocx_db and ocx_db.get("populated")),
            "retired": sentinel_found or bool(ocx_db and ocx_db.get("fenced")),
            "sentinel": sentinel_payload if isinstance(sentinel_payload, dict) else ({} if sentinel_found else None),
            "migratable": True,
        })
        for path, reason in custom_ocx.items():
            conflicts.append({"kind": "custom_path", "source": LEGACY_SOURCE_ID, "path": str(path),
                              "blocks_apply": True,
                              "detail": f"{path} {reason}; it was not opened. Move the data back or decide by hand"})

    # External harness hooks (Claude, Codex, Antigravity) under this home: reported, never touched.
    unmanaged += _harness_hooks(layout)

    # Shared Pitloop files that a migration reads but never moves.
    shared_files = [
        _file_entry(path, category) for path, category in (
            (layout.profiles_path, "profiles_registry"), (layout.legacy_models_path, "models"),
        ) if path.is_file()
    ]
    if layout.profiles_path.is_symlink():
        conflicts.append({"kind": "custom_path", "path": str(layout.profiles_path), "blocks_apply": True,
                          "detail": "the profile registry is a symlink; an atomic replace would break the link"})
    models_reason = _custom_location(layout, layout.legacy_models_path) if layout.legacy_models_path.is_file() else None
    if models_reason is not None:
        needed = present and not (ocx_dirs["config"] / "models.toml").is_file()  # only then is it a source
        conflicts.append({"kind": "custom_path", "source": LEGACY_SOURCE_ID if needed else "pitloop-shared",
                          "path": str(layout.legacy_models_path), "blocks_apply": needed,
                          "detail": f"the shared models file {models_reason}"})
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
        linked = _custom_owned_paths(layout, dirs, _PROFILE_OWNED)
        files, extra = _scan_dirs(dirs, _PROFILE_OWNED, source_id=f"profile:{name}", unsafe=set(linked))
        for key in custom:  # files at custom locations still belong to the profile
            path = Path(paths[key])
            for candidate in ([path, Path(f"{path}-wal"), Path(f"{path}-shm")] if key == "db_path" else [path]):
                reason = _custom_location(layout, candidate, database=key == "db_path")
                if reason is not None:
                    linked[candidate] = reason
                if os.path.lexists(candidate) and not candidate.is_dir():
                    files.append(_file_entry(candidate, "custom_" + key.removesuffix("_path"), read=reason is None))
        unmanaged += extra
        db_path = Path(paths["db_path"])
        db_reason = next((linked[path] for path in (
            db_path.parent, db_path, *(Path(f"{db_path}{suffix}") for suffix in ("-wal", "-shm", "-journal")),
        ) if path in linked), None)
        if db_reason is None:
            db_info = _inspect_db(db_path, now)
        else:
            db_info = _not_opened(db_path, db_reason) if os.path.lexists(db_path) else None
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
        custom_files = {str(paths[key]) for key in custom}
        for path, reason in linked.items():
            if str(path).removesuffix("-wal").removesuffix("-shm") not in custom_files:
                conflicts.append({"kind": "custom_path", "source": f"profile:{name}", "path": str(path),
                                  "blocks_apply": False, "detail": f"{path} {reason}; it was not opened"})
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
        "existing_paths": sorted(str(path) for path in target_paths.values() if os.path.lexists(path)),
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
    for path in (*target_paths.values(), layout.staging_root / target):
        reason = _custom_location(layout, path)
        if reason is not None:
            conflicts.append({"kind": "custom_path", "path": str(path), "blocks_apply": True,
                              "detail": f"destination {path} {reason}"})
    ledger = source.get("database") or {}
    if ledger and "not_opened" not in ledger and not source.get("retired") and not os.access(ledger["path"], os.W_OK):
        conflicts.append({"kind": "source_not_writable", "blocks_apply": True, "source": source["id"],
                          "detail": "the legacy ledger is read-only, so it cannot be fenced"})
    if source.get("retired"):
        conflicts.append(_interrupted_switch(layout, source, found["registered_profiles"]) or {
            "kind": "retired_source", "blocks_apply": True, "source": source["id"],
            "detail": "the legacy store is already fenced or migrated"})
    if not source.get("database"):
        conflicts.append({"kind": "no_source_ledger", "blocks_apply": True, "source": source["id"],
                          "detail": "the legacy store has no ocx.db; nothing to migrate (no empty ledger is created)"})
    stage = layout.staging_root / target / "<run>"
    dirs = {role: Path(path) for role, path in source["dirs"].items()}
    if source.get("database"):
        owned.append({"action": "fence", "path": source["database"]["path"],
                      "detail": "one held write transaction for the whole copy; after it, write-blocking triggers stay"})
        owned.append({"action": "backup", "from": source["database"]["path"], "to": str(stage / "backup" / "ocx.db"),
                      "detail": "SQLite online backup (committed WAL frames included); read-only snapshot"})
        owned.append({"action": "stage", "from": str(stage / "backup" / "ocx.db"), "to": str(stage / "staged" / "pitloop.db")})
        owned.append({"action": "map_profile_keys", "path": str(stage / "staged" / "pitloop.db"), "profile": target,
                      "tables": list(PROFILE_KEYED_TABLES), "from_keys": list(SOURCE_PROFILE_KEYS),
                      "detail": "legacy inbox and job rows get the target profile's key"})
        owned.append({"action": "place", "from": str(stage / "staged" / "pitloop.db"), "to": str(target_paths["db_path"])})
    for role, name, key in _COPY_TO_PROFILE:
        origin = _models_origin(layout, dirs) if key == "models_path" else dirs[role] / name
        if origin is not None and origin.is_file():
            owned.append({"action": "copy", "from": str(origin), "to": str(target_paths[key])})
    owned.append({"action": "register_profile", "path": str(layout.profiles_path), "profile": target,
                  "detail": "one atomic registry replace (the reader switch)"
                            + ("; becomes default_profile" if destination["becomes_default"] else "")})
    owned.append({"action": "write_sentinel", "path": str(dirs["data"] / SENTINEL_NAME)})
    if source.get("database"):
        owned.append({"action": "make_read_only", "path": source["database"]["path"],
                      "detail": "clears the write permission bits of the retired ledger"})
    owned.append({"action": "write_manifest", "path": str(stage / MANIFEST_NAME)})
    return {"destination": destination, "conflicts": conflicts, "owned_changes": owned}


def _interrupted_switch(
    layout: MigrationLayout, source: Mapping[str, Any], registered: list[str],
) -> dict[str, Any] | None:
    """A retired source whose target profile was never registered, or None. Reads only.

    That is the state a crash leaves between the retirement commit and the registry write. P6a only
    reports it and refuses another run (never overwrites, never un-retires); recovery is M06.
    """
    sentinel = source.get("sentinel") or {}
    database = source.get("database") or {}
    target = sentinel.get("migrated_to_profile") or database.get("retired_to_profile")
    migration_id = sentinel.get("migration_id") or database.get("retired_by_migration")
    if not target or target == "migrated" or target in registered:  # "migrated": a fence with no marker
        return None
    manifest = sentinel.get("manifest")
    if not manifest and migration_id and PROFILE_NAME_RE.fullmatch(str(target)):
        for candidate in sorted((layout.staging_root / str(target)).glob(f"*/{MANIFEST_NAME}")):
            loaded = _read_json(candidate)
            if isinstance(loaded, dict) and loaded.get("migration_id") == migration_id:
                manifest = str(candidate)
                break
    backup = sentinel.get("backup_path")
    if manifest and not backup:
        loaded = _read_json(Path(manifest))
        files = loaded.get("files", []) if isinstance(loaded, dict) else []
        backup = next((f.get("backup_path") for f in files if f.get("role") == "database"), None)
    return {
        "kind": "interrupted_switch", "blocks_apply": True, "source": source["id"],
        "target_profile": target, "migration_id": migration_id, "manifest_path": manifest, "backup_path": backup,
        "detail": (f"the legacy store was retired for profile {target!r}, but the registry has no such profile: "
                   f"the switch was interrupted. Manifest: {manifest or 'not found'}. "
                   f"Backup: {backup or 'not found'}. Nothing was changed; recovery is manual (M06)."),
    }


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
    clock: Callable[[], datetime] | None = None,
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
    return _preview(layout, source=source, target=target, now=_now(clock).timestamp())


def _preview(layout: MigrationLayout, *, source: str | None, target: str, now: float) -> dict[str, Any]:
    found = _discover(layout, target=target, now=now)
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
        {**{key: value for key, value in item.items() if key != "blocks_apply"}, "conflict": True}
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
        state = "not opened" if "not_opened" in database else "populated" if item.get("populated") else "empty"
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
        ("unmanaged items (your decision; left in place)", "unmanaged_items",
         lambda c: f"{c['kind']}: {c['path']}" + (f" [{c['event']}] {c['command']}" if c.get("command") else "")),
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

# Each facet is a list of (table, columns, order). A column that this ledger's schema lacks reads as
# NULL on every side (older supported v2 ledgers predate the admission columns); "COUNT(*)" and "*"
# pass through. An absent table is skipped on both sides; a query that fails records the same
# error string on both sides. Order positions count the selected columns.
_FACETS: dict[str, tuple[tuple[str, tuple[str, ...], str], ...]] = {
    "task_ids": (("tasks", ("project", "task_id"), "ORDER BY 1, 2"),),
    "attempt_ids": (
        ("tasks", ("project", "task_id", "attempt_id"), "ORDER BY 1, 2"),
        ("launch_claims", ("launch_id", "project", "task_id", "attempt_id"), "ORDER BY 1"),
    ),
    "branch_refs": (
        ("tasks", ("project", "task_id", "branch", "base_ref", "base_sha", "worktree"), "ORDER BY 1, 2"),
        ("cuts", ("line_hash", "ref", "base_sha"), "ORDER BY 1"),
    ),
    "commit_refs": (
        ("verifications", ("verification_id", "base_sha", "head_sha"), "ORDER BY 1"),
        ("critic_reviews", ("review_id", "base_sha", "head_sha"), "ORDER BY 1"),
        ("waivers", ("waiver_id", "head_sha"), "ORDER BY 1"),
    ),
    "contract_fingerprints": (
        ("verifications", ("verification_id", "contract_fingerprint"), "ORDER BY 1"),
        ("critic_reviews", ("review_id", "contract_fingerprint"), "ORDER BY 1"),
        ("launch_claims", ("launch_id", "contract_fingerprint"), "ORDER BY 1"),
    ),
    "review_counts": (
        ("tasks", ("project", "task_id", "review_rounds"), "ORDER BY 1, 2"),
        ("critic_reviews", ("project", "task_id", "COUNT(*)"), "GROUP BY 1, 2 ORDER BY 1, 2"),
        ("reviews", ("COUNT(*)",), ""),
    ),
    "approvals": (
        ("waivers", ("*",), "ORDER BY rowid"),
        ("review_round_authorizations", ("*",), "ORDER BY rowid"),
    ),
    "event_order": (
        ("task_events", ("event_id", "project", "task_id", "from_state", "to_state", "source", "created_at"), "ORDER BY 1"),
        ("launch_claim_events", ("event_id", "launch_id", "event_kind"), "ORDER BY 1"),
        ("goal_control_events", ("*",), "ORDER BY event_id"),
    ),
    "pending_requests": (
        ("planner_delivery_queue", ("*",), "WHERE status = 'pending' ORDER BY delivery_id"),
        ("decisions", ("*",), "ORDER BY decision_id"),
    ),
    "lesson_revisions": (
        ("lessons", ("lesson_id", "fingerprint", "revision", "status", "parent_lesson_id"), "ORDER BY 1"),
        ("task_lessons", ("*",), "ORDER BY rowid"),
    ),
}
_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]*")


def _facet_query(conn: sqlite3.Connection, table: str, columns: tuple[str, ...], order: str) -> str:
    present = _columns(conn, table)
    selected = [
        column if not _IDENTIFIER.fullmatch(column) or column in present else f"NULL AS {column}"
        for column in columns
    ]
    return f"SELECT {', '.join(selected)} FROM {_quote(table)} {order}".strip()


def _facet_values(conn: sqlite3.Connection, target: str | None = None) -> dict[str, Any]:
    """Every parity facet; with a target, as the ledger must look after the profile re-keying."""
    values: dict[str, Any] = {}
    for facet, queries in _FACETS.items():
        parts: list[Any] = []
        for table, columns, order in queries:
            if not _has(conn, table):
                parts.append(None)
                continue
            try:
                rows = conn.execute(_facet_query(conn, table, columns, order))
                parts.append(_rows(rows, target if table in PROFILE_KEYED_TABLES else None))
            except sqlite3.DatabaseError as error:
                parts.append(f"error: {error}")
        values[facet] = parts
    tables: dict[str, Any] = {}
    for name in _tables(conn):
        if name == LEDGER_RETIRED_TABLE:  # retirement state, not ledger data
            continue
        mapped = target if name in PROFILE_KEYED_TABLES else None
        try:
            rows = _rows(conn.execute(f"SELECT * FROM {_quote(name)} ORDER BY rowid"), mapped)
        except sqlite3.OperationalError:  # WITHOUT ROWID tables: order by every column
            columns = ", ".join(str(i + 1) for i in range(len(_columns(conn, name))))
            rows = _rows(conn.execute(f"SELECT * FROM {_quote(name)} ORDER BY {columns}"), mapped)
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

class _SourceHold:
    """The write hold on one source ledger, and its permanent retirement.

    acquire() opens one write transaction (BEGIN IMMEDIATE) in whatever journal mode the ledger
    uses, and puts the shared retirement marker and the fence triggers in it. The transaction stays
    open, without a gap, from before the backup until retire() commits it, so nobody can write in
    between. Idle connections are fine: in WAL mode they keep reading, and in rollback mode a
    connection with no open read transaction holds no lock. An active writer makes acquire()
    refuse, and a rollback-mode reader that still holds its shared lock makes retire() refuse.

    release() undoes exactly what this migration did: it drops only the triggers of its own
    migration_id, clears the shared marker only when this migration wrote it, restores the file
    modes it changed, and removes the sentinel only when it wrote that too.
    """

    def __init__(self, source_db: Path, sentinel: Path, migration_id: str, *,
                 target_profile: str, retired_at: str) -> None:
        self.source_db = source_db
        self.wal = Path(f"{source_db}-wal")
        self.target_profile = target_profile
        self.retired_at = retired_at
        self.sentinel = sentinel
        self.migration_id = migration_id
        self.mode = stat.S_IMODE(source_db.stat().st_mode)
        self.wal_mode: int | None = None  # set when retire() stripped the -wal write bits
        self.triggers = 0
        self.journal_mode = ""
        self._wrote_sentinel = False
        self.conn = sqlite3.connect(source_db, isolation_level=None, timeout=2)

    def acquire(self) -> dict[str, Any] | None:
        """Take the hold; return a blocker when the ledger is in use or already fenced."""
        self.journal_mode = str(self.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        try:
            self.conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if _busy(error):
                return {"kind": "source_in_use",
                        "detail": "another connection is writing to the legacy ledger; let it finish first"}
            raise
        existing = read_ledger_retired_marker(self.conn)  # a marker row, or a fence trigger alone
        if existing is not None:
            return {"kind": "retired_source", "retired_to_profile": existing["target_profile"],
                    "detail": "the legacy store is already fenced or migrated"}
        # The shared marker and the triggers commit together, in this transaction. Every schema
        # initializer reads the marker under the write lock, so a client that waits for that lock,
        # even on a descriptor opened before the chmod, sees the retirement when it gets the lock.
        write_ledger_retired_marker(
            self.conn, migration_id=self.migration_id, target_profile=self.target_profile,
            retired_at=self.retired_at,
        )
        for table in _tables(self.conn):  # the marker table too: no client may delete the marker
            for op in ("INSERT", "UPDATE", "DELETE"):
                name = f"{FENCE_PREFIX}{self.migration_id}_{table}_{op.lower()}"
                self.conn.execute(
                    f"CREATE TRIGGER {_quote(name)} BEFORE {op} ON {_quote(table)} "
                    f"BEGIN SELECT RAISE(ABORT, '{FENCE_MESSAGE}'); END"
                )
                self.triggers += 1
        return None

    def retire(self, sentinel: Mapping[str, Any]) -> dict[str, Any] | None:
        """Make the retirement permanent; return a blocker, with nothing committed, when it cannot.

        Order: the sentinel, then the COMMIT of marker and triggers, then a best-effort PASSIVE
        checkpoint, then no write bits on the ledger and its -wal. The marker is durable at the
        COMMIT, also while an idle reader pins an old snapshot so the checkpoint stays partial:
        SQLite reads committed WAL frames on every later open, also after that reader is killed.
        Without write bits a new connection opens read-only; one that is already open keeps its
        write access, and the marker in the same commit stops its schema setup.
        """
        _atomic_json(self.sentinel, sentinel)
        self._wrote_sentinel = True
        try:
            self.conn.execute("COMMIT")
        except sqlite3.OperationalError as error:
            if _busy(error):  # rollback mode: a reader still holds its shared lock
                return {"kind": "source_in_use",
                        "detail": "a reader kept the legacy ledger locked, so the retirement could not commit; "
                                  "nothing changed, try again when it is closed"}
            raise
        try:
            self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        except sqlite3.Error:
            pass  # best effort: the marker is already committed
        os.chmod(self.source_db, self.mode & ~WRITE_BITS)
        if self.wal.is_file():
            self.wal_mode = stat.S_IMODE(self.wal.stat().st_mode)
            os.chmod(self.wal, self.wal_mode & ~WRITE_BITS)
        return None

    def release(self) -> bool:
        """Give the source back as it was; True when none of this migration's state remains."""
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")
        os.chmod(self.source_db, self.mode)
        if self.wal_mode is not None and self.wal.is_file():
            os.chmod(self.wal, self.wal_mode)
        if self._owns_anything():
            self.conn.execute("BEGIN IMMEDIATE")
            # Triggers first: the marker table is fenced too, so clearing it needs them gone.
            for name in _fence_triggers(self.conn, self.migration_id):
                self.conn.execute(f"DROP TRIGGER {_quote(name)}")
            clear_ledger_retired_marker(self.conn, migration_id=self.migration_id)
            self.conn.execute("COMMIT")
        if self._wrote_sentinel:
            self.sentinel.unlink(missing_ok=True)
            self._wrote_sentinel = False
        return not self._owns_anything()

    def _owns_anything(self) -> bool:
        marker = read_ledger_retired_marker(self.conn)
        return bool(_fence_triggers(self.conn, self.migration_id)) or (
            marker is not None and marker["migration_id"] == self.migration_id)


def _busy(error: sqlite3.OperationalError) -> bool:
    text = str(error)
    return "locked" in text or "busy" in text


@contextmanager
def _source_lock(source_db: Path) -> Iterator[bool]:
    """Hold the exclusive migration lock of one canonical ledger; yields False when it is taken.

    The lock file sits beside the resolved ledger, so every path to one ledger meets at one lock
    (a ledger with several hard links is refused earlier). The kernel drops it when a process dies.
    """
    path = source_db.resolve().with_name(SOURCE_LOCK_NAME)
    handle = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # The previous holder may have removed the file that we locked.
            held = os.path.samestat(os.fstat(handle), os.stat(path))
        except (BlockingIOError, FileNotFoundError):
            held = False
        try:
            yield held
        finally:
            if held:
                path.unlink(missing_ok=True)  # still locked, so no other holder can exist
    finally:
        os.close(handle)


def _private_dirs(path: Path, created: list[Path]) -> None:
    """Create path and its missing parents with mode 0700 and note each one for cleanup."""
    for directory in reversed([item for item in (path, *path.parents) if not item.exists()]):
        directory.mkdir(mode=0o700)
        created.append(directory)


def _copy_file(source: Path, destination: Path, mode: int) -> None:
    """Copy into a new file that is private until its content is complete, then set its mode."""
    handle = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(handle, "wb") as target, open(source, "rb") as origin:
        shutil.copyfileobj(origin, target)
        target.flush()
        os.fchmod(target.fileno(), mode)
        os.fsync(target.fileno())


def _sqlite_copy(source: sqlite3.Connection, destination: Path, *, rekey_to: str | None = None) -> dict[str, int]:
    """Online backup into a fresh, private, single-file database (nothing left in a -wal).

    With rekey_to, legacy profile keys become that profile. Returns the re-keyed rows per table.
    """
    os.close(os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    changed: dict[str, int] = {}
    target = sqlite3.connect(destination, isolation_level=None)
    try:
        source.backup(target)
        target.execute("PRAGMA journal_mode = DELETE")
        if rekey_to is not None:
            marks = ",".join("?" for _ in SOURCE_PROFILE_KEYS)
            target.execute("BEGIN IMMEDIATE")
            # A destination never inherits retirement state. The snapshot is read before the fence
            # commits, so there is nothing to drop in practice; parity reports any leftover.
            for name in _fence_triggers(target):
                target.execute(f"DROP TRIGGER {_quote(name)}")
            target.execute(f"DROP TABLE IF EXISTS {LEDGER_RETIRED_TABLE}")
            for table in PROFILE_KEYED_TABLES:
                if "profile" in _columns(target, table):
                    changed[table] = target.execute(
                        f"UPDATE {table} SET profile = ? WHERE profile IN ({marks})", (rekey_to, *SOURCE_PROFILE_KEYS),
                    ).rowcount
            target.execute("COMMIT")
    finally:
        target.close()
    return changed


def _place_file(source: Path, destination: Path, mode: int, created: list[Path]) -> None:
    """Copy beside the destination under a temporary name, then rename into place."""
    _private_dirs(destination.parent, created)
    temporary = destination.with_name(f".{destination.name}.migrating")
    try:
        _copy_file(source, temporary, mode)
        if os.path.lexists(destination):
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
    _atomic_json(path, manifest)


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
    registry_timeout_sec: float = REGISTRY_LOCK_TIMEOUT_SEC,
) -> dict[str, Any]:
    """M05: back up, stage, verify, and switch ONE legacy store into ONE named profile.

    Returns a result dict whose "status" is "completed", "blocked" (nothing written), or "aborted"
    (staging removed, source released). after_stage is a test seam that sees the staged database
    path before parity runs.
    """
    if not isinstance(target_profile, str) or not PROFILE_NAME_RE.fullmatch(target_profile):
        raise MigrationError(f"Invalid target profile name {target_profile!r}")
    layout = MigrationLayout.build(
        home_dir=home_dir, xdg_config_home=xdg_config_home, xdg_data_home=xdg_data_home,
        xdg_cache_home=xdg_cache_home, profiles_path=profiles_path,
    )

    def check() -> tuple[dict[str, Any], dict[str, Any]]:
        report = _preview(layout, source=source, target=target_profile, now=_now(clock).timestamp())
        return report, {
            "mode": "apply", "target_profile": target_profile, "source": report["selected_source"],
            "conflicts": report["conflicts"], "unmanaged_items": report["unmanaged_items"],
        }

    report, base = check()
    if report["blockers"]:
        return _blocked(base, report["blockers"])
    source_db = Path(next(
        item for item in report["sources"] if item["id"] == report["selected_source"])["database"]["path"])
    with _source_lock(source_db) as held:
        if not held:
            return _blocked(base, [{"kind": "migration_in_progress",
                                    "detail": "another migration of this legacy ledger is running"}])
        # Another migration may have finished between the first check and this lock.
        report, base = check()
        if report["blockers"]:
            return _blocked(base, report["blockers"])
        return _upgrade_locked(layout, report, base, target_profile, make_default, clock, after_stage,
                               registry_timeout_sec)


def _target_taken(layout: MigrationLayout, target: str, target_paths: Mapping[str, Path]) -> list[str]:
    """Why the target is no longer free: its registry entry, or files at its paths. Reads only."""
    taken = [str(path) for path in target_paths.values() if os.path.lexists(path)]
    _, profiles = load_workspace_profiles(layout.profiles_path, home_dir=layout.home_dir)
    if target in profiles:
        taken.insert(0, f"{layout.profiles_path} [profiles.{target}]")
    return taken


def _blocked(base: Mapping[str, Any], blockers: list[dict[str, Any]]) -> dict[str, Any]:
    return {**base, "status": "blocked", "phase": None, "blockers": blockers, "writes": []}


def _upgrade_locked(
    layout: MigrationLayout, report: Mapping[str, Any], base: Mapping[str, Any], target_profile: str,
    make_default: bool | None, clock: Callable[[], datetime] | None, after_stage: Callable[[Path], None] | None,
    registry_timeout_sec: float,
) -> dict[str, Any]:
    """The writing half of upgrade_profile. The caller holds the source lock and passed the gates."""
    selected = next(item for item in report["sources"] if item["id"] == report["selected_source"])
    dirs = {role: Path(path) for role, path in selected["dirs"].items()}
    source_db = Path(selected["database"]["path"])
    target_paths = layout.profile_paths(target_profile)
    migration_id = uuid.uuid4().hex
    lock_dir = layout.staging_root / target_profile
    lock_path = lock_dir / LOCK_NAME
    run_dir = lock_dir / _now(clock).strftime("%Y%m%dT%H%M%S%fZ")
    sentinel = dirs["data"] / SENTINEL_NAME
    created: list[Path] = []
    placed: list[Path] = []
    placed_dirs: list[Path] = []
    switched = False
    hold: _SourceHold | None = None

    def undo() -> dict[str, Any]:
        """Undo everything before the switch: placed files, staging, then the hold on the source.

        Removes only what this run placed (files, then the directories it created, when empty).
        Idempotent, so a second call after a refusal changes nothing.
        """
        for path in placed:
            path.unlink(missing_ok=True)
        placed.clear()
        for directory in reversed(placed_dirs):
            try:
                directory.rmdir()
            except OSError:
                pass  # not empty: someone else's file is there now, and it stays
        placed_dirs.clear()
        if run_dir.exists():
            shutil.rmtree(run_dir)
        return {"source_unfenced": hold is None or hold.release(), "staging_removed": not run_dir.exists()}

    _private_dirs(lock_dir, created)
    try:
        handle = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return _blocked(base, [{"kind": "migration_in_progress", "detail": f"{lock_path} exists"}])
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump({"target_profile": target_profile, "source": str(source_db), "pid": os.getpid(),
                       "migration_id": migration_id, "at": _iso(_now(clock))}, stream)
        hold = _SourceHold(source_db, sentinel, migration_id, target_profile=target_profile,
                           retired_at=_iso(_now(clock)))
        problem = hold.acquire()
        if problem is not None:
            return {**_blocked(base, [problem]), **undo()}

        # Nobody can write to the source now. This reader sees it as it was before the fence.
        with closing_ro(source_db) as reader:
            late = _ledger_blockers(reader, _now(clock).timestamp(), (*SOURCE_PROFILE_KEYS, target_profile))
            if late:
                return {**_blocked(base, late), **undo()}

            backup_dir, staged_dir = run_dir / "backup", run_dir / "staged"
            for directory in (run_dir, backup_dir, staged_dir):
                directory.mkdir(mode=0o700)
            manifest: dict[str, Any] = {
                "format": MANIFEST_FORMAT,
                "migration_id": migration_id,
                "target_profile": target_profile,
                "created_at": _iso(_now(clock)),
                "layout": layout.to_dict(),
                "source": {"id": selected["id"], "kind": selected["kind"], "generation": selected.get("generation"),
                           "db_path": str(source_db), "dirs": selected["dirs"], "mode": f"{hold.mode:04o}",
                           "journal_mode": hold.journal_mode},
                "destination": {key: str(value) for key, value in target_paths.items()},
                "phase": None,
                "phases": [],
                "files": [],
                "fence": {"db_path": str(source_db), "triggers": hold.triggers, "message": FENCE_MESSAGE,
                          "trigger_prefix": f"{FENCE_PREFIX}{migration_id}_",
                          "marker": {"table": LEDGER_RETIRED_TABLE, "migration_id": migration_id,
                                     "target_profile": target_profile, "retired_at": hold.retired_at}},
                "unmanaged_items": [item["path"] for item in report["unmanaged_items"]],
            }
            manifest_path = run_dir / MANIFEST_NAME

            # Backup: read-only snapshot of the database (WAL included) and every owned file.
            backup_db = backup_dir / source_db.name
            _sqlite_copy(reader, backup_db)
            os.chmod(backup_db, hold.mode & ~WRITE_BITS)
            manifest["files"].append({"role": "database", "source_path": str(source_db), "backup_path": str(backup_db),
                                      "sha256": _sha256_file(backup_db), "size": backup_db.stat().st_size,
                                      "mode": f"{hold.mode:04o}", "destination_path": str(target_paths["db_path"])})
            copies: list[tuple[str, Path, Path, int]] = []  # path key, source, backup, source mode
            for role, name, key in _COPY_TO_PROFILE:
                origin = _models_origin(layout, dirs) if key == "models_path" else dirs[role] / name
                if origin is None or not origin.is_file():
                    continue
                mode = stat.S_IMODE(origin.stat().st_mode)
                saved = backup_dir / role / origin.name
                saved.parent.mkdir(mode=0o700, exist_ok=True)
                _copy_file(origin, saved, mode & ~WRITE_BITS)
                copies.append((key, origin, saved, mode))
                manifest["files"].append({"role": key.removesuffix("_path"), "source_path": str(origin),
                                          "backup_path": str(saved), "sha256": _sha256_file(saved),
                                          "size": saved.stat().st_size, "mode": f"{mode:04o}",
                                          "destination_path": str(target_paths[key])})
            settings = _read_json(dirs["config"] / "config.json")
            manifest["settings"] = {
                "config_sha256": next((f["sha256"] for f in manifest["files"] if f["role"] == "config"), None),
                "keys": sorted(settings) if isinstance(settings, dict) else [],
            }
            manifest["hook_registrations"] = {
                "config_hooks": settings.get("hooks") if isinstance(settings, dict) else None,
                "unmanaged_hooks": [item["path"] for item in report["unmanaged_items"]
                                    if item.get("kind") == "hook" and not item.get("source", "").startswith("harness:")],
                "harness_hooks": [
                    {key: item[key] for key in ("harness", "kind", "path", "event", "where", "command", "sha256",
                                                "referenced_by", "not_opened") if key in item}
                    for item in report["unmanaged_items"] if item.get("source", "").startswith("harness:")
                ],
            }
            staged_db = staged_dir / "pitloop.db"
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
                try:
                    rekeyed = _sqlite_copy(snapshot, staged_db, rekey_to=target_profile)
                except sqlite3.IntegrityError as error:
                    return {**base, "status": "aborted", "phase": "backup", "mismatches": ["profile_keys"],
                            "detail": f"two legacy profile keys collide in the target profile: {error}",
                            "writes": [], **undo()}
            manifest["profile_key_mapping"] = {"from": list(SOURCE_PROFILE_KEYS), "to": target_profile, "rows": rekeyed}
            staged_files: list[tuple[str, Path, Path, int]] = []  # path key, source, staged, source mode
            for key, origin, saved, mode in copies:
                staged = staged_dir / target_paths[key].name
                _copy_file(saved, staged, 0o600)
                staged_files.append((key, origin, staged, mode))
            manifest["staged"] = {"db_path": str(staged_db),
                                  "files": {key: str(path) for key, _, path, _ in staged_files}}
            _phase(manifest, "staged", clock)
            _write_manifest(manifest_path, manifest)
            if after_stage is not None:
                after_stage(staged_db)

            # Verify: source == snapshot verbatim, snapshot (re-keyed) == staged; files by hash.
            source_facets = _facet_values(reader)
            with closing_ro(backup_db) as snapshot:
                mismatches = _parity_mismatches(source_facets, _facet_values(snapshot))
                expected_facets = _facet_values(snapshot, target_profile)
            with closing_ro(staged_db) as staged_conn:
                staged_facets = _facet_values(staged_conn)
                residue = _retirement_residue(staged_conn)
            mismatches = sorted({*mismatches, *_parity_mismatches(expected_facets, staged_facets)})
            if residue:
                mismatches.append("retirement_marker")
            mismatches += [f"file:{key}" for key, origin, staged, _ in staged_files
                           if _sha256_file(origin) != _sha256_file(staged)]
            if mismatches:
                return {**base, "status": "aborted", "phase": "staged", "mismatches": mismatches,
                        "detail": "parity check failed; staging removed and the source released",
                        "writes": [], **undo()}
        manifest["parity"] = {"result": "match", "facets": {name: _digest(value) for name, value in staged_facets.items()}}
        _phase(manifest, "verified", clock)
        _write_manifest(manifest_path, manifest)

        # Switch. Verified lock order:
        #     _source_lock(source_db) -> SQLite BEGIN IMMEDIATE (the hold) -> registry_lock(profiles_path)
        # Only ocx.workspace_profiles (add, remove, migration registration) takes the registry lock,
        # and nothing that holds it opens a ledger for write, so this order cannot deadlock. The wait
        # is bounded anyway, because the source write lock is held while we wait. Inside the lock
        # there is nothing slow: the final re-check, placing the staged files, the retirement commit
        # and the registry write. Backup, staging, hashing and parity are all done above.
        try:
            with registry_lock(layout.profiles_path, timeout_sec=registry_timeout_sec):
                try:
                    taken = _target_taken(layout, target_profile, target_paths)
                    if taken:
                        return {**_blocked(base, [{"kind": "target_exists", "profile": target_profile,
                                                   "paths": taken,
                                                   "detail": f"profile {target_profile!r} appeared during the "
                                                             "migration; its files are left untouched"}]),
                                **undo()}
                    for key, staged, mode in [("db_path", staged_db, hold.mode),
                                              *((k, path, m) for k, _, path, m in staged_files)]:
                        _place_file(staged, target_paths[key], mode, placed_dirs)
                        placed.append(target_paths[key])
                    problem = hold.retire({
                        "migrated_to_profile": target_profile, "source_db_name": source_db.name,
                        "db_path": str(target_paths["db_path"]), "manifest": str(manifest_path),
                        "backup_path": str(backup_db), "migration_id": migration_id, "at": _iso(_now(clock)),
                        "fence": "the ledger is read-only and every table rejects INSERT, UPDATE and DELETE"})
                    if problem is not None:
                        return {**_blocked(base, [problem]), **undo()}
                    registered = register_migrated_profile_locked(
                        target_profile, paths=target_paths, profiles_path=layout.profiles_path,
                        make_default=make_default,
                    )
                except BaseException:
                    undo()  # still under the registry lock; removes only what this run placed
                    raise
        except RegistryBusy:
            return {**_blocked(base, [{"kind": "registry_busy", "path": str(layout.profiles_path),
                                       "detail": f"the profile registry stayed locked for {registry_timeout_sec:g}s; "
                                                 "nothing changed, try again"}]), **undo()}
        switched = True
        manifest["switch"] = {"registry": registered, "sentinel": str(sentinel)}
        _phase(manifest, "switched", clock)
        _write_manifest(manifest_path, manifest)
        _phase(manifest, "completed", clock)
        _write_manifest(manifest_path, manifest)
        return {
            **base, "status": "completed", "phase": "completed", "manifest_path": str(manifest_path),
            "backup_dir": str(backup_dir), "profile": {key: str(value) for key, value in target_paths.items()},
            "registry": registered, "sentinel": str(sentinel), "parity": manifest["parity"],
            "profile_key_mapping": manifest["profile_key_mapping"],
            "writes": [str(path) for path in placed] + [str(layout.profiles_path), str(sentinel), str(manifest_path)],
        }
    except BaseException:
        if not switched:
            undo()
        raise
    finally:
        if hold is not None:
            hold.conn.close()
        lock_path.unlink(missing_ok=True)
        if not switched:
            for directory in reversed(created):  # a blocked or aborted run leaves no empty directories
                try:
                    directory.rmdir()
                except OSError:
                    pass


@contextmanager
def closing_ro(path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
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
    """Replace path with private (0600) JSON in one rename."""
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
