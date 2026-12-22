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

Recovery (M06) reads where a run stopped from the source ledger's own retirement marker, then
resumes it (resume_profile_migration) or undoes it (rollback_profile_migration). Both verify the
manifest seal and every backup hash first and refuse, changing nothing, when either fails. Late
events are reconciled before dispatch resumes; a rollback refuses when the migrated profile holds
anything newer than its verified watermark. See the "recovery (M06)" section below.

Copies never get wider permissions than their source, and new directories are private (0700).

Every location comes from explicit parameters (home_dir, xdg_*_home, profiles_path). Nothing here
reads environment variables, so a synthetic home can never fall through to the real one.
"""

from __future__ import annotations

from collections import Counter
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
    _profiles_from_raw,
    _read_registry_raw,
    _write_registry,
    load_workspace_profiles,
    register_migrated_profile_locked,
    registry_lock,
)

WRITE_BITS = 0o222
MIGRATION_PHASES = ("backup", "staged", "verified", "switched", "completed")
ROLLBACK_PHASES = ("rollback_started", "rolled_back")  # appended after a switch when it is undone
PRE_SWITCH_PHASES = ("backup", "staged", "verified")  # the source was never retired in these
INTERRUPTION_POINTS = ("backup", "staged", "pointer_switch", "post_switch_verification")
ROLLED_BACK_DIR = "rolled-back-target"  # target files a rollback moves aside, inside the run directory
MANIFEST_FORMAT = "pitloop-restore-manifest/1"
MANIFEST_NAME = "restore-manifest.json"
SENTINEL_NAME = RETIRED_STORE_SENTINEL
LOCK_NAME = ".migration.lock"  # one per target profile, in staging
REGISTRY_LOCK_TIMEOUT_SEC = 2.0
TARGET_LOCK_TIMEOUT_SEC = 2.0  # bounded wait for the migrated ledger's write lock during a rollback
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
    rolled_back = layout.profile_dirs(target)["data"] / SENTINEL_NAME
    rolled_payload = _read_json(rolled_back) if _custom_location(layout, rolled_back) is None         and rolled_back.is_file() else None
    if isinstance(rolled_payload, dict) and rolled_payload.get("rolled_back"):
        conflicts.append({"kind": "rolled_back_target", "blocks_apply": True, "profile": target,
                          "path": str(rolled_back),
                          "detail": f"profile {target!r} was rolled back; its fenced ledger stays at its path. "
                                    "Choose another --target-profile, or archive that directory by hand first"})
    elif existing_target is not None:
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
                   f"Backup: {backup or 'not found'}. Nothing was changed. Finish it with "
                   f"'pitloop profile migrate --resume --target-profile {target}', or undo it with --rollback."),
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
        self.triggers += _create_fence(self.conn, self.migration_id)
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


def _create_fence(conn: sqlite3.Connection, migration_id: str) -> int:
    """Write-blocking triggers on every table, in the caller's write transaction. Returns how many."""
    count = 0
    for table in _tables(conn):  # the marker table too: no client may delete the marker
        for op in ("INSERT", "UPDATE", "DELETE"):
            name = f"{FENCE_PREFIX}{migration_id}_{table}_{op.lower()}"
            conn.execute(
                f"CREATE TRIGGER {_quote(name)} BEFORE {op} ON {_quote(table)} "
                f"BEGIN SELECT RAISE(ABORT, '{FENCE_MESSAGE}'); END"
            )
            count += 1
    return count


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
        return _gate_check(layout, source, target_profile, clock)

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


def _gate_check(
    layout: MigrationLayout, source: str | None, target: str, clock: Callable[[], datetime] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run every read-only gate; return the preview report and the base of an apply result."""
    report = _preview(layout, source=source, target=target, now=_now(clock).timestamp())
    return report, {
        "mode": "apply", "target_profile": target, "source": report["selected_source"],
        "conflicts": report["conflicts"], "unmanaged_items": report["unmanaged_items"],
    }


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
    run_dir = lock_dir / f"{_now(clock).strftime('%Y%m%dT%H%M%S%fZ')}-{migration_id[:8]}"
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
                watermark = _watermark(staged_conn)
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
        # M06: what the destination held when it was verified (the newer-event guard of a rollback),
        # and the switch decision a resume must repeat after an interrupted switch.
        manifest["watermark"] = watermark
        manifest["switch_plan"] = {"make_default": make_default}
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
                    previous_default = _read_registry_raw(layout.profiles_path).get("default_profile")
                    problem = hold.retire({
                        "migrated_to_profile": target_profile, "source_db_name": source_db.name,
                        "db_path": str(target_paths["db_path"]), "manifest": str(manifest_path),
                        "backup_path": str(backup_db), "migration_id": migration_id, "at": _iso(_now(clock)),
                        "fence": "the ledger is read-only and every table rejects INSERT, UPDATE and DELETE"})
                    if problem is not None:
                        return {**_blocked(base, [problem]), **undo()}
                    # Record the default this switch may replace before the registry write: a crash
                    # between that write and the switched record leaves a resume nothing else to read
                    # it from, and a later rollback needs it to give the earlier default back.
                    manifest["switch_plan"]["previous_default"] = previous_default
                    _write_manifest(manifest_path, manifest)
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
        manifest["switch"] = {"registry": registered, "sentinel": str(sentinel), "previous_default": previous_default,
                              "wal_mode": f"{hold.wal_mode:04o}" if hold.wal_mode is not None else None}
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


# ---------------------------------------------------------------- recovery (M06)
#
# A migration can stop at four points. Which one is read from the source ledger itself: the
# retirement marker commits in one transaction with the fence, so its presence is the truth about
# whether the source was ever retired. The sentinel file and the manifest phase only add detail.
#
#   backup / staged / switch before the retirement commit: SQLite rolled the uncommitted fence back
#       when the process died, so the source never stopped being the live store and may hold work
#       newer than the interrupted backup (late events). Resume discards that run (only files that
#       are byte copies of its own staging) and runs a fresh, fully verified upgrade, so the late
#       events reach the new profile. Rollback only discards the run; it never restores an old
#       backup over a source that may have moved on.
#   pointer_switch (retired, not registered): nothing accepts work; that is the dispatch pause.
#       Resume reconciles before it clears the pause by registering: the source must still equal
#       its verified backup, and the placed ledger must still equal the copy that passed parity,
#       row for row, with no unresolved claims or deliveries. Any difference refuses.
#   post_switch_verification (registered, manifest not completed): readers already use the new
#       profile, so late events there are real work. Resume completes only when no migrated row was
#       lost, duplicated, rewritten in history, or widened in authority.
#
# Rollback undoes a switched migration only when the target holds nothing newer than its verified
# watermark and the backup still matches its sealed hashes. It never deletes target files: it moves
# this migration's files aside into the run directory.

_HISTORY_TABLES = frozenset({
    "task_events", "launch_claim_events", "goal_control_events", "planner_delivery_events",
    "delegation_job_events", "verifications", "critic_reviews", "reviews", "critic_findings",
})
_UNRESOLVED_DELIVERY_KINDS = ("unconfirmed_delivery", "unresolved_delivery_binding")
_CREDIT_TABLES = frozenset({"verifications", "critic_reviews", "reviews", "critic_findings"})
# Authorization rows, the one change that narrows each, and the columns a replay may differ in.
_AUTHORIZATIONS: dict[str, tuple[str, Any, str]] = {
    "review_round_authorizations": ("revoked_at", None, "auth_id"),  # NULL -> a time revokes
    "waivers": ("superseded", 0, "waiver_id"),  # 0 -> 1 supersedes
}


# Tables whose reader treats a NULL or blank expiry as already expired: governance.parse_utc returns
# None for it and the authorization is refused. Waivers keep admission.waiver_is_expired's reading,
# where NULL or "" means no expiry.
_BLANK_EXPIRY_EXPIRED = frozenset({"review_round_authorizations"})


def _expiry(value: Any, table: str | None = None) -> tuple[str, datetime | None]:
    """An expiry as its table's reader reads it: ("none", None) for no expiry, ("at", a UTC instant),
    or ("bad", None) for a value that counts as already expired.

    Waivers (admission.waiver_is_expired): NULL or "" is no expiry; an unreadable value is expired.
    Review-round authorizations (governance.parse_utc): NULL, blank and unreadable are all expired.
    A naive time is UTC, "Z" and explicit offsets are honoured.
    """
    if value in (None, ""):
        return ("bad", None) if table in _BLANK_EXPIRY_EXPIRED else ("none", None)
    try:
        moment = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return "bad", None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return "at", moment.astimezone(timezone.utc)


def _expiry_narrows(old: Any, new: Any, table: str | None = None) -> bool:
    """True when the new expiry ends authority no later than the old one, compared as instants.

    Clearing an expiry, or an expired-on-read value ("bad") on either side, is never narrowing: such a
    baseline already counts as expired, so any readable replacement would revive it. For a review
    authorization that includes a blank baseline expiry.
    """
    (old_kind, old_at), (new_kind, new_at) = _expiry(old, table), _expiry(new, table)
    if "bad" in (old_kind, new_kind):
        return False
    if old_kind == "none":
        return True  # unbounded -> unbounded (NULL and "" alike) or -> a bound
    return new_kind == "at" and new_at <= old_at


def _expired(value: Any, now: datetime, table: str | None = None) -> bool:
    kind, moment = _expiry(value, table)
    return kind == "bad" or (kind == "at" and now >= moment)


# Changes that only take authority away: superseding evidence, revoking or shortening a grant.
# Each check takes (old, new, table); only the expiry reading depends on the table.
_NARROWING: dict[str, Callable[[Any, Any, str | None], bool]] = {
    "superseded": lambda old, new, _table: old in (0, None) and new == 1,
    "revoked_at": lambda old, new, _table: old is None and new is not None,
    "expires_at": _expiry_narrows,
}
_NARROWING_NOTES = frozenset({"superseded_at", "superseded_reason", "revoked_reason"})  # may only be filled in


def _narrowing_only(columns: list[str], old: tuple, new: tuple, table: str | None = None) -> bool:
    """True when a row changed only by narrowing transitions (and their notes), nothing else."""
    diff = [(column, left, right) for column, left, right in zip(columns, old, new) if left != right]
    if not any(column in _NARROWING for column, _, _ in diff):
        return False
    for column, left, right in diff:
        if column in _NARROWING:
            if not _NARROWING[column](left, right, table):
                return False
        elif column not in _NARROWING_NOTES or left is not None:
            return False
    return True


def _cell(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "blob:" + hashlib.sha256(bytes(value)).hexdigest()
    return value


def _schema_digest(conn: sqlite3.Connection) -> str:
    """Digest of the schema, without retirement objects (same shape as manifest database.schema_sha256)."""
    rows = [
        [type_, name, sql] for type_, name, sql in conn.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name")
        if name != LEDGER_RETIRED_TABLE and not str(name).startswith(FENCE_PREFIX)
    ]
    return _digest(rows)


def _watermark(conn: sqlite3.Connection) -> dict[str, Any]:
    """Row count and highest rowid of every table, and the schema digest. Read-only."""
    tables: dict[str, Any] = {}
    for name in _tables(conn):
        if name == LEDGER_RETIRED_TABLE:
            continue
        count = conn.execute(f"SELECT COUNT(*) FROM {_quote(name)}").fetchone()[0]
        try:
            highest = conn.execute(f"SELECT MAX(rowid) FROM {_quote(name)}").fetchone()[0]
        except sqlite3.OperationalError:  # WITHOUT ROWID
            highest = None
        tables[name] = {"rows": count, "max_rowid": highest}
    return {"schema_sha256": _schema_digest(conn), "tables": tables}


def _keyed_rows(
    conn: sqlite3.Connection, table: str, columns: list[str], rekey_to: str | None,
) -> tuple[bool, dict[Any, tuple]]:
    """rowid -> row over columns (legacy profile keys shown as rekey_to); (False, index -> row) without rowid."""
    select = ", ".join(_quote(column) for column in columns)
    index = columns.index("profile") if rekey_to is not None and table in PROFILE_KEYED_TABLES \
        and "profile" in columns else -1

    def shape(values: tuple) -> tuple:
        cells = [_cell(value) for value in values]
        if index >= 0 and cells[index] in SOURCE_PROFILE_KEYS:
            cells[index] = rekey_to
        return tuple(cells)
    try:
        return True, {row[0]: shape(row[1:]) for row in conn.execute(f"SELECT rowid, {select} FROM {_quote(table)}")}
    except sqlite3.OperationalError:
        rows = conn.execute(f"SELECT {select} FROM {_quote(table)}").fetchall()
        return False, dict(enumerate(sorted((shape(row) for row in rows), key=repr)))


def _reconcile(
    baseline: sqlite3.Connection, current: sqlite3.Connection, *, rekey_to: str | None, now_iso: str,
) -> dict[str, Any]:
    """Compare a ledger with the verified baseline it started from. Both connections are only read.

    Rows are matched by rowid (the backup API keeps rowids). Reported per table: late rows (newer
    than the baseline), changed rows, lost rows, duplicates (a late row whose content, primary-key
    alias aside, repeats a baseline row: a replay), history rewrites, and authorizations that a
    change or a replay would make usable again.
    """
    report: dict[str, Any] = {
        "late_rows": {}, "changed_rows": {}, "narrowed_rows": {}, "lost_rows": {}, "missing_columns": {},
        "duplicates": {}, "late_duplicates": {}, "rewritten_history": {}, "revived_authorizations": [],
        "schema_changed": _schema_digest(baseline) != _schema_digest(current),
    }
    for table in _tables(baseline):
        if table == LEDGER_RETIRED_TABLE:
            continue
        info = list(baseline.execute(f"PRAGMA table_info({_quote(table)})"))
        columns = [row[1] for row in info]
        keys = [row for row in info if row[5]]
        alias = keys[0][1] if len(keys) == 1 and str(keys[0][2]).upper() == "INTEGER" else None
        keyed, base = _keyed_rows(baseline, table, columns, rekey_to)
        if not _has(current, table):
            if base:
                report["lost_rows"][table] = len(base)
            report["schema_changed"] = True
            continue
        missing = [column for column in columns if column not in _columns(current, table)]
        if missing:
            report["missing_columns"][table] = missing
            if base:
                report["lost_rows"][table] = len(base)
            continue
        _, rows = _keyed_rows(current, table, columns, None)
        if keyed:
            lost = [key for key in base if key not in rows]
            late = [rows[key] for key in rows if key not in base]
            changed = [(base[key], rows[key]) for key in base if key in rows and rows[key] != base[key]]
        else:
            before, after = Counter(base.values()), Counter(rows.values())
            lost = list((before - after).elements())
            late = list((after - before).elements())
            changed = []
        for name, items in (("lost_rows", lost), ("late_rows", late), ("changed_rows", changed)):
            if items:
                report[name][table] = len(items)

        def content(row: tuple, skip: tuple[str, ...] = ()) -> tuple:
            return tuple(value for column, value in zip(columns, row) if column != alias and column not in skip)
        seen = Counter(content(row) for row in base.values())
        duplicates = sum(1 for row in late if content(row) in seen)
        if duplicates:
            report["duplicates"][table] = duplicates
        if table not in METRIC_TABLES:  # a replay can also repeat a row that is itself late
            repeats = sum(count - 1 for count in Counter(content(row) for row in late).values() if count > 1)
            if repeats:
                report["late_duplicates"][table] = repeats
        narrowed = [pair for pair in changed if _narrowing_only(columns, *pair, table)]
        rewrites = [pair for pair in changed if not _narrowing_only(columns, *pair, table)]
        if narrowed:
            report["narrowed_rows"][table] = len(narrowed)
        if rewrites and table in _HISTORY_TABLES:
            report["rewritten_history"][table] = len(rewrites)
        if table in _AUTHORIZATIONS:
            narrowing, open_value, ident = _AUTHORIZATIONS[table]
            at = columns.index(narrowing) if narrowing in columns else -1
            expiry = columns.index("expires_at") if "expires_at" in columns else -1
            ident_at = columns.index(ident) if ident in columns else -1
            for old, new in rewrites:  # anything but narrowing could widen a grant again
                diff = {column for column, left, right in zip(columns, old, new) if left != right}
                report["revived_authorizations"].append(
                    {"table": table, "id": old[ident_at] if ident_at >= 0 else None, "changed": sorted(diff)})

            now_at = _expiry(now_iso)[1] or datetime.now(timezone.utc)

            def closed(row: tuple) -> bool:
                return (at >= 0 and row[at] != open_value) or (expiry >= 0 and _expired(row[expiry], now_at, table))
            spent = {content(row, (narrowing, ident)) for row in base.values() if closed(row)}
            for row in late:
                if (at < 0 or row[at] == open_value) and content(row, (narrowing, ident)) in spent:
                    report["revived_authorizations"].append(
                        {"table": table, "id": row[ident_at] if ident_at >= 0 else None, "replayed": True})
    return report


def _reconcile_findings(rec: Mapping[str, Any], *, strict: bool, where: str, newer_kind: str) -> list[dict[str, Any]]:
    """Blockers from a reconciliation. strict: any difference at all; else only unsafe ones."""
    found: list[dict[str, Any]] = []
    if rec["lost_rows"] or rec["missing_columns"]:
        found.append({"kind": "lost_work", "tables": {**rec["lost_rows"]}, "missing_columns": rec["missing_columns"],
                      "detail": f"{where}: migrated rows are missing; nothing is completed or restored over them"})
    if rec["duplicates"]:
        found.append({"kind": "duplicate_events", "tables": rec["duplicates"],
                      "detail": f"{where}: newer rows repeat migrated rows (a replay)"})
    if rec["late_duplicates"]:
        found.append({"kind": "duplicate_late_event", "tables": rec["late_duplicates"],
                      "detail": f"{where}: one newer row appears more than once under different ids (a replay)"})
    if rec["revived_authorizations"]:
        found.append({"kind": "revived_authorization", "rows": rec["revived_authorizations"],
                      "detail": f"{where}: a revoked, superseded or expired authorization would be usable again"})
    credit = {table: count for table, count in rec["rewritten_history"].items() if table in _CREDIT_TABLES}
    if credit:
        found.append({"kind": "false_verification_credit", "tables": credit,
                      "detail": f"{where}: migrated verification or review records were rewritten"})
    history = {table: count for table, count in rec["rewritten_history"].items() if table not in _CREDIT_TABLES}
    if history:
        found.append({"kind": "rewritten_history", "tables": history,
                      "detail": f"{where}: migrated event history was rewritten"})
    if strict and (rec["late_rows"] or rec["changed_rows"] or rec["schema_changed"]):
        found.append({"kind": newer_kind, "late_rows": rec["late_rows"], "changed_rows": rec["changed_rows"],
                      "schema_changed": rec["schema_changed"],
                      "detail": f"{where}: holds rows or schema newer than the verified migration"})
    return found


def _summary(rec: Mapping[str, Any]) -> dict[str, Any]:
    return {key: rec[key] for key in ("late_rows", "changed_rows", "narrowed_rows", "lost_rows", "duplicates",
                                      "late_duplicates", "schema_changed")}


@contextmanager
def _read_txn(path: Path) -> Iterator[sqlite3.Connection]:
    """One consistent read of a ledger that may be in use (a read transaction, rolled back)."""
    conn = sqlite3.connect(path, isolation_level=None, timeout=2)
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


def _manifest_problems(path: Path) -> list[str]:
    try:
        return verify_restore_manifest(path)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return [f"manifest is unreadable: {error}"]


def _migration_runs(layout: MigrationLayout, target: str) -> list[dict[str, Any]]:
    """Run directories of one target, oldest first, with their manifests (None when absent)."""
    root = layout.staging_root / target
    runs: list[dict[str, Any]] = []
    if not root.is_dir():
        return runs
    for run_dir in sorted(path for path in root.iterdir() if path.is_dir() and not path.is_symlink()):
        path = run_dir / MANIFEST_NAME
        manifest = _read_json(path) if path.is_file() else None
        runs.append({"run_dir": run_dir, "manifest_path": path if path.is_file() else None,
                     "manifest": manifest if isinstance(manifest, dict) else None,
                     "unreadable": path.is_file() and not isinstance(manifest, dict)})
    return runs


def _retired_target(layout: MigrationLayout) -> str | None:
    source_db = layout.ocx_dirs()["data"] / "ocx.db"
    if not source_db.is_file() or _custom_location(layout, source_db, database=True) is not None:
        return None
    try:
        with _snapshot_connection(source_db) as snap:
            marker = read_ledger_retired_marker(snap)
    except (OSError, sqlite3.DatabaseError):
        return None
    name = marker and marker.get("target_profile")
    return name if name and PROFILE_NAME_RE.fullmatch(name) else None


def _recovery_target(layout: MigrationLayout, target_profile: str | None) -> str:
    target = target_profile or _retired_target(layout) or DEFAULT_TARGET_PROFILE
    if not isinstance(target, str) or not PROFILE_NAME_RE.fullmatch(target):
        raise MigrationError(f"Invalid target profile name {target!r}")
    return target


def _layout_problems(
    layout: MigrationLayout, target: str, run_dir: Path | None, manifest: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Why recovery must not touch this run's destination: a path outside the profile layout, or a link.

    Checked before any destination file is opened or moved. The manifest is sealed, but a seal is
    only a digest, so its paths are bound to the layout too: the destination must be exactly the
    profile's default paths, and the backup and staging files must sit inside this run directory.
    Every destination file, every ledger sidecar and the rollback archive directory must be a plain
    path of this home (no symlink anywhere along it); the ledger and its sidecars have one link.
    """
    problems: list[dict[str, Any]] = []
    expected = layout.profile_paths(target)
    if manifest is not None and run_dir is not None:
        wrong: list[str] = []
        if manifest.get("destination") != {key: str(value) for key, value in expected.items()}:
            wrong.append("destination")
        if (manifest.get("source") or {}).get("db_path") not in (None, str(layout.ocx_dirs()["data"] / "ocx.db")):
            wrong.append("source.db_path")
        for item in manifest.get("files", []):
            key = "db_path" if item.get("role") == "database" else f"{item.get('role')}_path"
            backup = Path(str(item.get("backup_path", "")))
            if str(expected.get(key)) != item.get("destination_path") or not backup.is_relative_to(run_dir / "backup")                     or _custom_location(layout, backup, database=key == "db_path") is not None:
                wrong.append(f"files.{item.get('role')}")
        staged = manifest.get("staged") or {}
        for path in [staged.get("db_path"), *(staged.get("files") or {}).values()]:
            if path is not None and not Path(path).is_relative_to(run_dir / "staged"):
                wrong.append("staged")
        if wrong:
            problems.append({"kind": "manifest_layout", "fields": sorted(set(wrong)),
                             "detail": "the restore manifest names paths outside this profile's layout; "
                                       "nothing was opened or moved"})
    checked: list[tuple[Path, bool]] = []
    for key, path in expected.items():
        checked.append((path, key == "db_path"))
        if key == "db_path":
            checked += [(Path(f"{path}{suffix}"), True) for suffix in ("-wal", "-shm", "-journal")]
            checked.append((path.with_name(SENTINEL_NAME), False))
    if run_dir is not None:
        checked.append((run_dir / ROLLED_BACK_DIR, False))
    for path, database in checked:
        reason = _custom_location(layout, path, database=database)
        if reason is not None:
            problems.append({"kind": "custom_path", "path": str(path),
                             "detail": f"{path} {reason}; recovery does not open or move it"})
    return problems


def _recovery_state(layout: MigrationLayout, target: str, manifest_path: Path | str | None) -> dict[str, Any]:
    """Where a migration of the legacy store into target stopped. Reads only; never opens the live files for write."""
    dirs = layout.ocx_dirs()
    source_db = dirs["data"] / "ocx.db"
    state: dict[str, Any] = {"source_db": source_db, "sentinel": dirs["data"] / SENTINEL_NAME, "blockers": []}
    blockers = state["blockers"]
    for path in (dirs["data"], source_db, layout.staging_root / target):
        reason = _custom_location(layout, path, database=path == source_db)
        if reason is not None:
            blockers.append({"kind": "custom_path", "path": str(path), "detail": f"{path} {reason}"})
    if blockers:
        return state
    if not source_db.is_file():
        blockers.append({"kind": "no_legacy_store", "detail": f"{source_db} does not exist; nothing to recover"})
        return state
    try:
        with _snapshot_connection(source_db) as snap:
            state["marker"] = read_ledger_retired_marker(snap)
            state["fences"] = _fence_triggers(snap)
    except sqlite3.DatabaseError as error:
        blockers.append({"kind": "source_unreadable", "detail": f"the legacy ledger cannot be read: {error}"})
        return state
    try:
        default_name, profiles = load_workspace_profiles(layout.profiles_path, home_dir=layout.home_dir)
    except ValueError as error:
        blockers.append({"kind": "invalid_registry", "path": str(layout.profiles_path), "detail": str(error)})
        return state
    state["default_profile"] = default_name
    state["registry_entry"] = profiles[target].to_dict() if target in profiles else None
    runs = _migration_runs(layout, target)
    if manifest_path is not None:
        wanted = Path(manifest_path).expanduser().absolute()
        if not wanted.parent.parent == layout.staging_root / target \
                or wanted.name != MANIFEST_NAME:
            blockers.append({"kind": "manifest_outside_staging", "path": str(wanted),
                             "detail": f"a restore manifest of profile {target!r} lives at "
                                       f"{layout.staging_root / target}/<run>/{MANIFEST_NAME}"})
            return state
        runs = [run for run in runs if run["run_dir"] == wanted.parent]
        if not runs:
            blockers.append({"kind": "manifest_not_found", "path": str(wanted), "detail": f"{wanted} does not exist"})
            return state
    state["runs"] = runs
    marker = state["marker"]
    if marker is None:
        if state["fences"]:
            blockers.append({"kind": "unknown_fence", "triggers": state["fences"],
                             "detail": "the legacy ledger has fence triggers but no retirement marker; decide by hand"})
        state["retired"] = False
        state["candidates"] = [run for run in runs if run["manifest"] is None
                               or run["manifest"].get("phase") in PRE_SWITCH_PHASES]
        # A rollback that stopped after the source was given back: the marker is gone already.
        rolling = [run for run in runs if run["manifest"] is not None
                   and run["manifest"].get("phase") == "rollback_started"]
        if rolling:
            run = rolling[-1]
            problems = _manifest_problems(run["manifest_path"])
            if problems:
                blockers.append({"kind": "corrupt_restore_point", "manifest_path": str(run["manifest_path"]),
                                 "problems": problems,
                                 "detail": "the restore manifest or its backup does not match its seal; nothing was changed"})
                return state
            blockers += _layout_problems(layout, target, run["run_dir"], run["manifest"])
            state["rollback_run"] = run
            state["migration_id"] = run["manifest"].get("migration_id")
        else:
            blockers += _layout_problems(layout, target, None, None)
            for run in state["candidates"]:
                if run["manifest"] is not None:
                    blockers += _layout_problems(layout, target, run["run_dir"], run["manifest"])
        return state
    state["retired"] = True
    if marker["target_profile"] != target or not marker.get("migration_id"):
        blockers.append({"kind": "retired_for_other_profile", "retired_to_profile": marker["target_profile"],
                         "detail": f"the legacy store was retired for profile {marker['target_profile']!r}, "
                                   f"not {target!r}; nothing is recovered"})
        return state
    migration_id = marker["migration_id"]
    state["migration_id"] = migration_id
    run = next((item for item in runs if item["manifest"] is not None
                and item["manifest"].get("migration_id") == migration_id), None)
    if run is None:
        unreadable = [str(item["manifest_path"]) for item in runs if item["unreadable"]]
        blockers.append({"kind": "corrupt_restore_point" if unreadable else "manifest_not_found",
                         "migration_id": migration_id, "unreadable": unreadable,
                         "detail": f"no readable restore manifest for migration {migration_id}; nothing was changed"})
        return state
    problems = _manifest_problems(run["manifest_path"])
    if problems:
        blockers.append({"kind": "corrupt_restore_point", "manifest_path": str(run["manifest_path"]),
                         "problems": problems,
                         "detail": "the restore manifest or its backup does not match its seal; nothing was changed"})
        return state
    blockers += _layout_problems(layout, target, run["run_dir"], run["manifest"])
    if blockers:
        return state
    state["run"] = run
    manifest = run["manifest"]
    destination = manifest.get("destination") or {}
    entry = state["registry_entry"]
    state["registered"] = entry is not None
    if entry is not None and any(str(entry.get(key)) != str(value) for key, value in destination.items()):
        blockers.append({"kind": "registry_mismatch", "profile": target,
                         "detail": f"profile {target!r} is registered with other paths than this migration placed"})
    db_path = Path(destination.get("db_path", ""))
    # A rollback whose target fence committed before it could record anything else.
    state["target_rollback_fenced"] = db_path.is_file() and _target_fenced(db_path, _rollback_fence_id(migration_id))
    state["completed"] = manifest.get("phase") == "completed" and entry is not None         and not state["target_rollback_fenced"]
    return state


def _verified(manifest: Mapping[str, Any]) -> bool:
    """True when this manifest recorded a parity match before any switch."""
    phases = [item.get("phase") for item in manifest.get("phases", [])]
    return phases[:3] == ["backup", "staged", "verified"] and (manifest.get("parity") or {}).get("result") == "match"


def _backup_db(manifest: Mapping[str, Any]) -> Path:
    return Path(next(item["backup_path"] for item in manifest["files"] if item["role"] == "database"))


def _target_file_findings(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Placed non-database files that changed since the migration copied them."""
    changed = []
    for item in manifest.get("files", []):
        if item.get("role") == "database":
            continue
        path = Path(item["destination_path"])
        if os.path.lexists(path) and (path.is_symlink() or not path.is_file() or _sha256_file(path) != item["sha256"]):
            changed.append(str(path))
    return [{"kind": "newer_state", "paths": changed,
             "detail": "profile files changed after the migration copied them"}] if changed else []


def _source_findings(source_db: Path, backup_db: Path, now_iso: str) -> list[dict[str, Any]]:
    """The retired source must still hold exactly its verified backup (the fence kept it so)."""
    with closing_ro(backup_db) as baseline, _snapshot_connection(source_db) as source:
        rec = _reconcile(baseline, source, rekey_to=None, now_iso=now_iso)
    return [dict(item, kind="source_diverged") if item["kind"] == "newer_events" else item
            for item in _reconcile_findings(rec, strict=True, where="the legacy store", newer_kind="newer_events")]


def _previous_default(manifest: Mapping[str, Any]) -> str | None:
    """The default a switch may have replaced, for resume and both rollback paths.

    The switched record wins once it exists (a resume that registers reads the registry afresh).
    Before it, a run that crashed after its registry write left only the value it recorded in
    switch_plan just before that write. A run older than that record gives None.
    """
    switch = manifest.get("switch")
    if isinstance(switch, Mapping) and "previous_default" in switch:
        return switch["previous_default"]
    plan = manifest.get("switch_plan")
    return plan.get("previous_default") if isinstance(plan, Mapping) else None


def _unregister_locked(layout: MigrationLayout, name: str, previous_default: str | None) -> dict[str, Any]:
    """Remove one profile entry; every other entry stays byte-for-byte. Caller holds registry_lock."""
    raw = _read_registry_raw(layout.profiles_path)
    tables = {key: dict(value) for key, value in (raw.get("profiles") or {}).items()}
    tables.pop(name, None)
    default_name = raw.get("default_profile")
    if default_name == name:
        default_name = previous_default if previous_default in tables else None
    new_raw: dict[str, Any] = {"profiles": tables}
    if default_name:
        new_raw["default_profile"] = default_name
    _profiles_from_raw(new_raw, layout.home_dir)  # validate before the write
    backup = _write_registry(layout.profiles_path, new_raw)
    return {"profile": name, "default_profile": default_name, "backup_path": str(backup) if backup else None}


def _remove_empty_dirs(paths: list[Path]) -> None:
    for directory in paths:
        try:
            directory.rmdir()
        except OSError:
            pass  # not empty or already gone: whatever is there stays


def _stale_lock(layout: MigrationLayout, target: str, source_db: Path) -> tuple[Path | None, dict[str, Any] | None]:
    """The target's .migration.lock left by a dead run of this source, or a blocker for a foreign one.

    Only called under the source lock: every run of this source holds it for its whole life, so a
    lock file that names this source belongs to a run that is gone.
    """
    path = layout.staging_root / target / LOCK_NAME
    if not os.path.lexists(path):
        return None, None
    payload = _read_json(path)
    if isinstance(payload, dict) and payload.get("source") == str(source_db):
        return path, None
    return None, {"kind": "migration_in_progress", "path": str(path),
                  "detail": f"{path} does not belong to a run of this legacy store; nothing was changed"}


def _discard_interrupted(
    layout: MigrationLayout, state: Mapping[str, Any], target: str, now_iso: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Plan, check, then remove what interrupted pre-retirement runs left. (blocker, record)."""
    source_db: Path = state["source_db"]
    candidates = state["candidates"]
    record: dict[str, Any] = {"runs": [str(run["run_dir"]) for run in candidates], "removed": [],
                              "interrupted_phase": None, "late_events": None}
    if any(run["unreadable"] for run in candidates):
        return {"kind": "corrupt_restore_point", "detail": "an interrupted run has an unreadable manifest; nothing was changed",
                "manifests": [str(run["manifest_path"]) for run in candidates if run["unreadable"]]}, record
    for run in candidates:
        if run["manifest"] is not None:
            problems = _manifest_problems(run["manifest_path"])
            if problems:
                return {"kind": "corrupt_restore_point", "manifest_path": str(run["manifest_path"]),
                        "problems": problems,
                        "detail": "the interrupted run's manifest or backup does not match its seal; nothing was changed"}, record
    lock_path, problem = _stale_lock(layout, target, source_db)
    if problem is not None:
        return problem, record
    if state.get("registry_entry") is not None:
        return {"kind": "target_exists", "profile": target,
                "detail": f"profile {target!r} is registered but the legacy store was never retired; nothing to resume"}, record
    ids = {run["manifest"].get("migration_id") for run in candidates if run["manifest"]}
    if lock_path is not None:
        ids.add((_read_json(lock_path) or {}).get("migration_id"))
    target_paths = layout.profile_paths(target)
    staged: dict[str, list[Path]] = {}
    for run in candidates:
        manifest = run["manifest"] or {}
        plan = manifest.get("staged") or {}
        if plan.get("db_path"):
            staged.setdefault("db_path", []).append(Path(plan["db_path"]))
        for key, path in (plan.get("files") or {}).items():
            staged.setdefault(key, []).append(Path(path))
    removable: list[Path] = []
    for key, path in target_paths.items():
        extras = [Path(f"{path}{suffix}") for suffix in ("-wal", "-shm", "-journal")] if key == "db_path" else []
        for extra in extras:
            if os.path.lexists(extra):
                return {"kind": "target_path_exists", "paths": [str(extra)],
                        "detail": f"{extra} exists, so the placed ledger was opened; it is left untouched"}, record
        if not os.path.lexists(path):
            continue
        digest = _sha256_file(path) if path.is_file() and not path.is_symlink() else None
        if digest is None or not any(copy.is_file() and _sha256_file(copy) == digest for copy in staged.get(key, [])):
            return {"kind": "target_path_exists", "paths": [str(path)],
                    "detail": f"{path} is not a copy this migration staged; Pitloop never removes it"}, record
        removable.append(path)
    sentinel: Path = state["sentinel"]
    if os.path.lexists(sentinel):
        payload = _read_json(sentinel)
        if not isinstance(payload, dict) or payload.get("migration_id") not in ids or sentinel.is_symlink():
            return {"kind": "retired_source", "path": str(sentinel),
                    "detail": "the sentinel does not belong to an interrupted run; nothing was changed"}, record
        removable.append(sentinel)
    if not candidates and lock_path is None and not removable:
        return {"kind": "nothing_to_resume",
                "detail": f"no interrupted migration into {target!r} was found; nothing was changed"}, record
    newest = candidates[-1]["manifest"] if candidates else None
    phase = (newest or {}).get("phase")
    record["interrupted_phase"] = ("backup" if newest is None else "pointer_switch" if phase == "verified" else "staged")
    if newest is not None:  # late events: what the live source gained after the interrupted backup
        with closing_ro(_backup_db(newest)) as baseline, _snapshot_connection(source_db) as source:
            record["late_events"] = _summary(_reconcile(baseline, source, rekey_to=None, now_iso=now_iso))
    for path in removable:
        path.unlink()
        record["removed"].append(str(path))
    _remove_empty_dirs([directory for directory in layout.profile_dirs(target).values()])
    for run in candidates:
        shutil.rmtree(run["run_dir"])
        record["removed"].append(str(run["run_dir"]))
    if lock_path is not None:
        lock_path.unlink(missing_ok=True)
        record["removed"].append(str(lock_path))
    return None, record


def _recovery_entry(manifest: dict[str, Any], action: str, clock: Callable[[], datetime] | None, **detail: Any) -> None:
    manifest.setdefault("recovery", []).append({"action": action, "at": _iso(_now(clock)), **detail})


def resume_profile_migration(
    *,
    target_profile: str | None = None,
    manifest_path: Path | str | None = None,
    home_dir: Path | str | None = None,
    xdg_config_home: Path | str | None = None,
    xdg_data_home: Path | str | None = None,
    xdg_cache_home: Path | str | None = None,
    profiles_path: Path | str | None = None,
    clock: Callable[[], datetime] | None = None,
    registry_timeout_sec: float = REGISTRY_LOCK_TIMEOUT_SEC,
) -> dict[str, Any]:
    """M06: finish an interrupted migration; a completed one is a no-op that writes nothing.

    "status" is "completed" (with "noop" when there was nothing left to do) or "blocked" (nothing
    changed, except that a blocked fresh run after an interrupted pre-retirement run has already
    discarded that run's copies; the source stays the live store then).
    """
    layout = MigrationLayout.build(
        home_dir=home_dir, xdg_config_home=xdg_config_home, xdg_data_home=xdg_data_home,
        xdg_cache_home=xdg_cache_home, profiles_path=profiles_path,
    )
    target = _recovery_target(layout, target_profile)
    base = {"mode": "resume", "target_profile": target, "source": LEGACY_SOURCE_ID}
    state = _recovery_state(layout, target, manifest_path)
    if state["blockers"]:
        return _blocked(base, state["blockers"])
    if state.get("completed"):  # decided read-only: a second resume never takes a lock or writes
        return _noop(base, state)
    with _source_lock(state["source_db"]) as held:
        if not held:
            return _blocked(base, [{"kind": "migration_in_progress",
                                    "detail": "another migration of this legacy ledger is running"}])
        state = _recovery_state(layout, target, manifest_path)
        if state["blockers"]:
            return _blocked(base, state["blockers"])
        if state.get("completed"):
            return _noop(base, state)
        if state["retired"]:
            return _resume_retired(layout, state, base, target, clock, registry_timeout_sec)
        return _resume_restart(layout, state, base, target, clock, registry_timeout_sec)


def _noop(base: Mapping[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    manifest = state["run"]["manifest"]
    return {**base, "status": "completed", "phase": "completed", "noop": True, "interrupted_phase": None,
            "migration_id": state["migration_id"], "manifest_path": str(state["run"]["manifest_path"]),
            "profile": dict(manifest.get("destination") or {}), "writes": []}


def _resume_restart(
    layout: MigrationLayout, state: Mapping[str, Any], base: Mapping[str, Any], target: str,
    clock: Callable[[], datetime] | None, registry_timeout_sec: float,
) -> dict[str, Any]:
    """The source was never retired: drop the stale run, then run a fresh verified upgrade."""
    if state.get("rollback_run") is not None:
        return _blocked(base, [{"kind": "rollback_in_progress",
                                "manifest_path": str(state["rollback_run"]["manifest_path"]),
                                "detail": "a rollback of this migration started; finish it with --rollback"}])
    make_default = next((run["manifest"].get("switch_plan", {}).get("make_default")
                         for run in reversed(state["candidates"]) if run["manifest"]), None)
    # Late events first, before anything is discarded: unresolved work the live source gained after
    # the crash (a live worker, an ambiguous delivery) keeps the dispatch pause and changes nothing.
    with _snapshot_connection(state["source_db"]) as snap:
        late = _ledger_blockers(snap, _now(clock).timestamp(), (*SOURCE_PROFILE_KEYS, target))
    if late:
        return {**_blocked(base, [dict(item, late=True) for item in late]), "source_live": True}
    problem, record = _discard_interrupted(layout, state, target, _iso(_now(clock)))
    if problem is not None:
        return _blocked(base, [problem])
    report, apply_base = _gate_check(layout, None, target, clock)
    extra = {"interrupted_phase": record["interrupted_phase"], "discarded": record["removed"],
             "late_events": record["late_events"]}
    if report["blockers"]:  # late events the gates refuse (a live worker, an ambiguous delivery)
        return {**_blocked({**apply_base, **base}, report["blockers"]), **extra, "source_live": True}
    result = _upgrade_locked(layout, report, apply_base, target, make_default, clock, None, registry_timeout_sec)
    return {**result, **base, **extra, "noop": False, "writes": [*record["removed"], *result.get("writes", [])]}


def _resume_retired(
    layout: MigrationLayout, state: Mapping[str, Any], base: Mapping[str, Any], target: str,
    clock: Callable[[], datetime] | None, registry_timeout_sec: float,
) -> dict[str, Any]:
    """The source is retired for this migration: reconcile, then register (if needed) and complete."""
    run = state["run"]
    manifest_path: Path = run["manifest_path"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    migration_id = state["migration_id"]
    now_iso = _iso(_now(clock))
    if manifest.get("phase") in ROLLBACK_PHASES or state.get("target_rollback_fenced"):
        return _blocked(base, [{"kind": "rollback_in_progress", "manifest_path": str(manifest_path),
                                "detail": "a rollback of this migration started; finish it with --rollback"}])
    if manifest.get("phase") == "completed":  # completed, then the profile was removed from the registry
        return _blocked(base, [{"kind": "profile_removed", "manifest_path": str(manifest_path),
                                "detail": f"this migration completed, but profile {target!r} is no longer registered; "
                                          "it is not re-registered behind your back. Use --rollback to give the "
                                          "legacy store back, or register the profile again by hand"}])
    if not _verified(manifest) or manifest.get("phase") not in ("verified", "switched"):
        return _blocked(base, [{"kind": "false_verification_credit", "manifest_path": str(manifest_path),
                                "detail": "the manifest has no parity match before the switch; nothing is completed"}])
    destination = {key: Path(value) for key, value in manifest["destination"].items()}
    target_db = destination["db_path"]
    backup_db = _backup_db(manifest)
    registered = bool(state.get("registered"))
    interrupted = "post_switch_verification" if registered else "pointer_switch"
    findings = _source_findings(state["source_db"], backup_db, now_iso)
    if not target_db.is_file():
        findings.append({"kind": "target_missing", "path": str(target_db),
                         "detail": "the placed ledger is gone; nothing is registered or completed"})
        return _blocked(base, findings)
    with closing_ro(backup_db) as baseline, _read_txn(target_db) as current:
        rec = _reconcile(baseline, current, rekey_to=target, now_iso=now_iso)
        facets = {name: _digest(value) for name, value in _facet_values(current).items()}
        unresolved = _ledger_blockers(current, _now(clock).timestamp(), (target,))
    if registered:  # live work is normal now; an unconfirmed delivery outcome is not
        unresolved = [item for item in unresolved if item["kind"] in _UNRESOLVED_DELIVERY_KINDS]
    if registered:  # readers use it already: newer work is real, only unsafe differences refuse
        findings += _reconcile_findings(rec, strict=False, where="the migrated profile", newer_kind="newer_events")
        findings += [dict(item, late=True) for item in unresolved]
    else:  # the dispatch pause: nothing may differ from the copy that passed parity
        findings += _reconcile_findings(rec, strict=True, where="the unregistered migrated profile",
                                        newer_kind="unexpected_target_writes")
        if facets != manifest["parity"]["facets"]:
            findings.append({"kind": "false_verification_credit", "path": str(target_db),
                             "detail": "the placed ledger no longer matches the copy that passed parity"})
        findings += _target_file_findings(manifest)
        findings += [dict(item, late=True) for item in unresolved]
    if findings:
        return {**_blocked(base, findings), "interrupted_phase": interrupted, "migration_id": migration_id,
                "manifest_path": str(manifest_path), "reconciliation": _summary(rec)}
    writes: list[str] = []
    sentinel: Path = state["sentinel"]
    if not registered:
        writes += _complete_retirement(state["source_db"], sentinel, manifest, manifest_path, migration_id, clock)
        try:
            with registry_lock(layout.profiles_path, timeout_sec=registry_timeout_sec):
                taken = _target_taken(layout, target, {})
                if taken:
                    return _blocked(base, [{"kind": "target_exists", "profile": target, "paths": taken,
                                            "detail": f"profile {target!r} was registered by someone else; "
                                                      "nothing was changed"}])
                previous_default = _read_registry_raw(layout.profiles_path).get("default_profile")
                registered_entry = register_migrated_profile_locked(
                    target, paths=destination, profiles_path=layout.profiles_path,
                    make_default=(manifest.get("switch_plan") or {}).get("make_default"),
                )
        except RegistryBusy:
            return _blocked(base, [{"kind": "registry_busy", "path": str(layout.profiles_path),
                                    "detail": f"the profile registry stayed locked for {registry_timeout_sec:g}s; "
                                              "the profile was not registered, try again"}])
        writes.append(str(layout.profiles_path))
        manifest["switch"] = {"registry": registered_entry, "sentinel": str(sentinel),
                              "previous_default": previous_default, "wal_mode": None}
    elif manifest.get("phase") == "verified":  # registered, then stopped before the switched record
        # The registry already holds the switch, so its default is no longer the earlier one: use the
        # default the run recorded just before its registry write (None from a run that predates it).
        manifest["switch"] = {"registry": {"profile": target, "profiles_path": str(layout.profiles_path),
                                           "is_default": state.get("default_profile") == target},
                              "sentinel": str(sentinel),
                              "previous_default": _previous_default(manifest),
                              "wal_mode": None}
    if manifest.get("phase") == "verified":
        _phase(manifest, "switched", clock)
    _recovery_entry(manifest, "resume", clock, interrupted_phase=interrupted, reconciliation=_summary(rec))
    _phase(manifest, "completed", clock)
    _write_manifest(manifest_path, manifest)
    writes.append(str(manifest_path))
    lock_path, _ = _stale_lock(layout, target, state["source_db"])
    if lock_path is not None:
        lock_path.unlink(missing_ok=True)
        writes.append(str(lock_path))
    return {**base, "status": "completed", "phase": "completed", "noop": False, "interrupted_phase": interrupted,
            "migration_id": migration_id, "manifest_path": str(manifest_path),
            "profile": {key: str(value) for key, value in destination.items()},
            "reconciliation": _summary(rec), "writes": writes}


def _complete_retirement(
    source_db: Path, sentinel: Path, manifest: Mapping[str, Any], manifest_path: Path, migration_id: str,
    clock: Callable[[], datetime] | None,
) -> list[str]:
    """Finish the retirement a crash may have cut short: no write bits, and the sentinel. Idempotent."""
    writes: list[str] = []
    for path in (source_db, Path(f"{source_db}-wal")):
        if path.is_file() and stat.S_IMODE(path.stat().st_mode) & WRITE_BITS:
            os.chmod(path, stat.S_IMODE(path.stat().st_mode) & ~WRITE_BITS)
            writes.append(str(path))
    if not os.path.lexists(sentinel):
        _atomic_json(sentinel, {
            "migrated_to_profile": manifest["target_profile"], "source_db_name": source_db.name,
            "db_path": manifest["destination"]["db_path"], "manifest": str(manifest_path),
            "backup_path": str(_backup_db(manifest)), "migration_id": migration_id, "at": _iso(_now(clock)),
            "fence": "the ledger is read-only and every table rejects INSERT, UPDATE and DELETE"})
        writes.append(str(sentinel))
    return writes


def rollback_profile_migration(
    *,
    target_profile: str | None = None,
    manifest_path: Path | str | None = None,
    home_dir: Path | str | None = None,
    xdg_config_home: Path | str | None = None,
    xdg_data_home: Path | str | None = None,
    xdg_cache_home: Path | str | None = None,
    profiles_path: Path | str | None = None,
    clock: Callable[[], datetime] | None = None,
    registry_timeout_sec: float = REGISTRY_LOCK_TIMEOUT_SEC,
) -> dict[str, Any]:
    """M06: give the legacy store back, or refuse without a destructive downgrade.

    "status" is "rolled_back" (with "noop" when it already was), or "blocked" (nothing changed).
    Refused when the manifest seal or a backup hash fails, when the source moved away from its
    backup, or when the target holds anything newer than its verified watermark.
    """
    layout = MigrationLayout.build(
        home_dir=home_dir, xdg_config_home=xdg_config_home, xdg_data_home=xdg_data_home,
        xdg_cache_home=xdg_cache_home, profiles_path=profiles_path,
    )
    target = _recovery_target(layout, target_profile)
    base = {"mode": "rollback", "target_profile": target, "source": LEGACY_SOURCE_ID}
    state = _recovery_state(layout, target, manifest_path)
    if state["blockers"]:
        return _blocked(base, state["blockers"])
    done = _rolled_back(state)
    if done is not None:
        return {**base, **done}
    with _source_lock(state["source_db"]) as held:
        if not held:
            return _blocked(base, [{"kind": "migration_in_progress",
                                    "detail": "another migration of this legacy ledger is running"}])
        state = _recovery_state(layout, target, manifest_path)
        if state["blockers"]:
            return _blocked(base, state["blockers"])
        done = _rolled_back(state)
        if done is not None:
            return {**base, **done}
        if state.get("rollback_run") is not None:
            return _finish_rollback(layout, state, base, target, clock, registry_timeout_sec)
        if not state["retired"]:
            # Never retired: the source is still the live store and may be newer than any backup.
            problem, record = _discard_interrupted(layout, state, target, _iso(_now(clock)))
            if problem is not None:
                if problem["kind"] == "nothing_to_resume":
                    problem = {**problem, "kind": "nothing_to_roll_back",
                               "detail": f"no migration into {target!r} to roll back; nothing was changed"}
                return _blocked(base, [problem])
            return {**base, "status": "rolled_back", "noop": False, "restored_source": False,
                    "interrupted_phase": record["interrupted_phase"], "late_events": record["late_events"],
                    "detail": "the legacy store was never retired; the interrupted run was discarded and the "
                              "store kept as it is (it may hold work newer than that run's backup)",
                    "writes": record["removed"]}
        return _rollback_retired(layout, state, base, target, clock, registry_timeout_sec)


def _rolled_back(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """A no-op result when the newest run of this target is already rolled back. Reads only."""
    if state["blockers"] or state.get("retired") or state.get("registry_entry") is not None:
        return None
    runs = [run for run in state.get("runs", []) if run["manifest"] is not None]
    if not runs or state.get("candidates") or runs[-1]["manifest"].get("phase") != "rolled_back":
        return None
    return {"status": "rolled_back", "noop": True, "restored_source": True,
            "migration_id": runs[-1]["manifest"].get("migration_id"),
            "manifest_path": str(runs[-1]["manifest_path"]), "writes": []}


def _newer_target_state(
    manifest: Mapping[str, Any], backup_db: Path, target: str, conn: sqlite3.Connection, now_iso: str,
) -> list[dict[str, Any]]:
    """The newer-event guard: anything in the target that the verified migration did not put there."""
    with closing_ro(backup_db) as baseline:
        rec = _reconcile(baseline, conn, rekey_to=target, now_iso=now_iso)
    findings = _reconcile_findings(rec, strict=True, where="the migrated profile", newer_kind="newer_events")
    facets = {name: _digest(value) for name, value in _facet_values(conn).items()}
    watermark = manifest.get("watermark") or {}
    newer_rowids = {
        table: value for table, value in _watermark(conn)["tables"].items()
        if (watermark.get("tables") or {}).get(table, {}).get("max_rowid") not in (None, value.get("max_rowid"))
    }
    if not findings and (facets != manifest["parity"]["facets"] or newer_rowids
                         or (watermark and _schema_digest(conn) != watermark.get("schema_sha256"))):
        findings.append({"kind": "newer_events", "tables": sorted(newer_rowids),
                         "detail": "the migrated profile no longer matches its verified watermark"})
    return findings


def _rollback_fence_id(migration_id: str) -> str:
    return f"rollback-{migration_id}"


def _target_fenced(target_db: Path, fence_id: str) -> bool:
    """True when the target ledger already carries this rollback's committed retirement. Reads a copy."""
    with _snapshot_connection(target_db) as snap:
        marker = read_ledger_retired_marker(snap)
    return marker is not None and marker.get("migration_id") == fence_id


def _fence_target_locked(conn: sqlite3.Connection, fence_id: str, retired_at: str) -> None:
    """Retire the target ledger for good, inside conn's open BEGIN IMMEDIATE; commits.

    The same mechanism as the source retirement (M05): the shared marker and write-blocking
    triggers commit together, a sentinel sits beside the ledger, and the ledger and its -wal lose
    their write bits. A connection that was already open hits the triggers on its next write; a
    client that kept the old path finds a retired ledger there, never an empty path to create one.
    """
    write_ledger_retired_marker(conn, migration_id=fence_id, target_profile=LEGACY_SOURCE_ID, retired_at=retired_at)
    _create_fence(conn, fence_id)
    conn.execute("COMMIT")  # a reader still holding its shared lock (rollback journal) makes this busy
    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
    except sqlite3.Error:
        pass  # best effort: the marker is already committed


def _strip_write_bits(db_path: Path) -> None:
    for path in (db_path, Path(f"{db_path}-wal")):
        if path.is_file() and not path.is_symlink():
            os.chmod(path, stat.S_IMODE(path.stat().st_mode) & ~WRITE_BITS)


def _remove_source_sentinel(sentinel: Path, migration_id: str) -> bool:
    """Remove the legacy store's sentinel when this migration wrote it. True when it was removed."""
    payload = _read_json(sentinel) if sentinel.is_file() and not sentinel.is_symlink() else None
    if isinstance(payload, dict) and payload.get("migration_id") == migration_id:
        sentinel.unlink()
        return True
    return False


def _rollback_retired(
    layout: MigrationLayout, state: Mapping[str, Any], base: Mapping[str, Any], target: str,
    clock: Callable[[], datetime] | None, registry_timeout_sec: float,
) -> dict[str, Any]:
    run = state["run"]
    manifest_path: Path = run["manifest_path"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    migration_id: str = state["migration_id"]
    source_db: Path = state["source_db"]
    backup_db = _backup_db(manifest)
    destination = {key: Path(value) for key, value in manifest["destination"].items()}
    target_db = destination["db_path"]
    fence_id = _rollback_fence_id(migration_id)
    started = manifest.get("phase") == "rollback_started"
    now_iso = _iso(_now(clock))
    refuse = {"migration_id": migration_id, "manifest_path": str(manifest_path), "restored_source": False}

    # 1. Read-only checks, before any lock beyond the source lock.
    findings = _source_findings(source_db, backup_db, now_iso)
    with _snapshot_connection(source_db) as snap:
        if _schema_digest(snap) != manifest["database"]["schema_sha256"]:
            findings.append({"kind": "source_diverged", "detail": "the legacy schema differs from its backup"})
    fenced = target_db.is_file() and _target_fenced(target_db, fence_id)
    if target_db.is_file():
        # A ledger this rollback already fenced is read-only: read a copy of it.
        with (_snapshot_connection(target_db) if fenced else _read_txn(target_db)) as current:
            findings += _newer_target_state(manifest, backup_db, target, current, now_iso)
    elif not started:
        findings.append({"kind": "target_missing", "path": str(target_db),
                         "detail": "the migrated ledger is gone, so newer work cannot be ruled out; nothing was changed"})
    findings += _target_file_findings(manifest)
    if findings:
        return {**_blocked(base, findings), **refuse}

    # 2. Under the registry lock: retire the target ledger in place (its newer-event check and its
    #    fence in one write transaction), then switch readers back and move the other files aside.
    aside = run["run_dir"] / ROLLED_BACK_DIR
    writes: list[str] = []
    try:
        with registry_lock(layout.profiles_path, timeout_sec=registry_timeout_sec):
            _, profiles = load_workspace_profiles(layout.profiles_path, home_dir=layout.home_dir)
            entry = profiles[target].to_dict() if target in profiles else None
            if entry is not None and any(str(entry.get(key)) != str(value) for key, value in destination.items()):
                return {**_blocked(base, [{"kind": "registry_mismatch", "profile": target,
                                           "detail": "the registered profile is not the one this migration placed"}]),
                        **refuse}
            if target_db.is_file() and not fenced:
                # Nothing is written to disk before this commit: a reader or writer that keeps the
                # lock (also one that only lets the COMMIT fail, as a rollback-journal reader does)
                # leaves the target registered, unfenced and usable, and the manifest unchanged.
                conn = sqlite3.connect(target_db, isolation_level=None, timeout=TARGET_LOCK_TIMEOUT_SEC)
                try:
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        late = _newer_target_state(manifest, backup_db, target, conn, now_iso)
                        if late:
                            return {**_blocked(base, late), **refuse}
                        _fence_target_locked(conn, fence_id, now_iso)
                    except sqlite3.OperationalError as error:
                        if not _busy(error):
                            raise
                        return {**_blocked(base, [{"kind": "target_in_use",
                                                   "detail": "another connection holds the migrated ledger; "
                                                             "nothing changed, try again when it is closed"}]),
                                **refuse}
                finally:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    conn.close()
                fenced = True
                writes.append(str(target_db))
            if fenced:  # idempotent: also finishes a fence whose commit outlived a crash
                _strip_write_bits(target_db)
                sentinel_path = target_db.with_name(SENTINEL_NAME)
                if not os.path.lexists(sentinel_path):
                    _atomic_json(sentinel_path, {
                        "migrated_to_profile": LEGACY_SOURCE_ID, "source_db_name": target_db.name,
                        "rolled_back": True, "migration_id": fence_id,
                        "rolled_back_migration": migration_id, "profile": target, "restored_db": str(source_db),
                        "manifest": str(manifest_path), "archive": str(aside), "at": now_iso,
                        "fence": "rolled back: this ledger is read-only and every table rejects INSERT, UPDATE "
                                 "and DELETE; its work lives in the restored legacy store"})
                    writes.append(str(sentinel_path))
            if not started:
                _start_rollback(manifest, manifest_path, entry is not None, clock)
                writes.append(str(manifest_path))
            if entry is not None:
                previous = _previous_default(manifest)
                manifest.setdefault("rollback", {})["registry"] = _unregister_locked(layout, target, previous)
                writes.append(str(layout.profiles_path))
            moved = _archive_target(manifest, destination, aside)
            writes += moved
    except RegistryBusy:
        return {**_blocked(base, [{"kind": "registry_busy", "path": str(layout.profiles_path),
                                   "detail": f"the profile registry stayed locked for {registry_timeout_sec:g}s; "
                                             "nothing changed, try again"}]), **refuse}

    # 3. Give the source back: the fence and marker go in one commit; the data is the backup's.
    try:
        _unfence_source(source_db, manifest, migration_id)
    except sqlite3.OperationalError as error:
        if not _busy(error):
            raise
        return {**_blocked(base, [{"kind": "source_in_use", "rollback_in_progress": True,
                                   "detail": "a reader kept the legacy ledger locked; run --rollback again"}]),
                **refuse}
    writes.append(str(source_db))
    with closing_ro(backup_db) as baseline, _snapshot_connection(source_db) as restored:
        rec = _reconcile(baseline, restored, rekey_to=None, now_iso=now_iso)
        residue = _retirement_residue(restored)
        schema_ok = _schema_digest(restored) == manifest["database"]["schema_sha256"]
    problems = _reconcile_findings(rec, strict=True, where="the restored legacy store", newer_kind="source_diverged")
    if residue or not schema_ok or problems:
        return {**base, "status": "failed", "migration_id": migration_id, "manifest_path": str(manifest_path),
                "residue": residue, "problems": problems, "writes": writes,
                "detail": "the restored legacy store does not match its backup; nothing more was changed"}
    return _close_rollback(layout, state, base, target, run, manifest, manifest_path, migration_id, writes,
                           moved, clock, source_parity="match")


def _start_rollback(manifest: dict[str, Any], manifest_path: Path, registered: bool,
                    clock: Callable[[], datetime] | None) -> None:
    manifest["rollback"] = {"started_at": _iso(_now(clock)), "unregistered": registered}
    _phase(manifest, "rollback_started", clock)
    _write_manifest(manifest_path, manifest)


def _close_rollback(
    layout: MigrationLayout, state: Mapping[str, Any], base: Mapping[str, Any], target: str,
    run: Mapping[str, Any], manifest: dict[str, Any], manifest_path: Path, migration_id: str,
    writes: list[str], moved: list[str], clock: Callable[[], datetime] | None, *, source_parity: str,
) -> dict[str, Any]:
    """The idempotent tail of a rollback: sentinel, empty directories, stale lock, rolled_back record."""
    sentinel: Path = state["sentinel"]
    if _remove_source_sentinel(sentinel, migration_id):
        writes.append(str(sentinel))
    _remove_empty_dirs(list(layout.profile_dirs(target).values()))
    lock_path, _ = _stale_lock(layout, target, state["source_db"])
    if lock_path is not None:
        lock_path.unlink(missing_ok=True)
    manifest.setdefault("rollback", {}).update({"moved_aside": moved, "completed_at": _iso(_now(clock)),
                                                "source_parity": source_parity,
                                                "target_fence": _rollback_fence_id(migration_id)})
    _recovery_entry(manifest, "rollback", clock, moved_aside=len(moved))
    _phase(manifest, "rolled_back", clock)
    _write_manifest(manifest_path, manifest)
    writes.append(str(manifest_path))
    return {**base, "status": "rolled_back", "noop": False, "restored_source": True, "migration_id": migration_id,
            "manifest_path": str(manifest_path), "source_db": str(state["source_db"]), "moved_aside": moved,
            "archive": str(run["run_dir"] / ROLLED_BACK_DIR), "source_parity": source_parity, "writes": writes}


def _finish_rollback(
    layout: MigrationLayout, state: Mapping[str, Any], base: Mapping[str, Any], target: str,
    clock: Callable[[], datetime] | None, registry_timeout_sec: float,
) -> dict[str, Any]:
    """A rollback that stopped after the source was given back: finish only the cleanup.

    The source is the live store again and may already hold newer work, so it is never compared
    with, or restored from, the backup here. The target must already be fenced (that happens before
    the source is released); the registry entry, the sentinel and the record are finished.
    """
    run = state["rollback_run"]
    manifest_path: Path = run["manifest_path"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    migration_id = str(manifest["migration_id"])
    destination = {key: Path(value) for key, value in manifest["destination"].items()}
    target_db = destination["db_path"]
    refuse = {"migration_id": migration_id, "manifest_path": str(manifest_path), "restored_source": False}
    if target_db.is_file() and not _target_fenced(target_db, _rollback_fence_id(migration_id)):
        return {**_blocked(base, [{"kind": "target_not_fenced", "path": str(target_db),
                                   "detail": "the rollback released the source but the migrated ledger is not "
                                             "fenced; decide by hand, nothing was changed"}]), **refuse}
    writes: list[str] = []
    try:
        with registry_lock(layout.profiles_path, timeout_sec=registry_timeout_sec):
            # Read the entry under the lock, as _rollback_retired does: the one read before it is stale.
            _, profiles = load_workspace_profiles(layout.profiles_path, home_dir=layout.home_dir)
            entry = profiles[target].to_dict() if target in profiles else None
            if entry is not None:
                if any(str(entry.get(key)) != str(value) for key, value in destination.items()):
                    return {**_blocked(base, [{"kind": "registry_mismatch", "profile": target,
                                               "detail": "the registered profile is not the one this migration placed"}]),
                            **refuse}
                previous = _previous_default(manifest)
                manifest.setdefault("rollback", {})["registry"] = _unregister_locked(layout, target, previous)
                writes.append(str(layout.profiles_path))
            moved = _archive_target(manifest, destination, run["run_dir"] / ROLLED_BACK_DIR)
            writes += moved
    except RegistryBusy:
        return {**_blocked(base, [{"kind": "registry_busy", "path": str(layout.profiles_path),
                                   "detail": f"the profile registry stayed locked for {registry_timeout_sec:g}s; "
                                             "nothing changed, try again"}]), **refuse}
    result = _close_rollback(layout, state, base, target, run, manifest, manifest_path, migration_id, writes,
                             moved, clock, source_parity="not compared: the source was live again before this run")
    return {**result, "finished_interrupted_rollback": True}


def _archive_target(manifest: Mapping[str, Any], destination: Mapping[str, Path], aside: Path) -> list[str]:
    """Copy the fenced ledger into the archive and move this migration's other files there.

    The ledger itself stays at its path, retired. Idempotent; never deletes.
    """
    moved: list[str] = []
    aside.mkdir(mode=0o700, exist_ok=True)
    db_path = destination["db_path"]
    archive = aside / db_path.name
    if db_path.is_file() and not os.path.lexists(archive):
        with _snapshot_connection(db_path) as snap:
            _sqlite_copy(snap, archive)
        os.chmod(archive, 0o400)
        moved.append(str(archive))
    owned = [Path(item["destination_path"]) for item in manifest.get("files", []) if item.get("role") != "database"]
    for path in owned:
        if not os.path.lexists(path):
            continue
        place = aside / path.name
        number = 0
        while os.path.lexists(place):
            number += 1
            place = aside / f"{path.name}.{number}"
        os.replace(path, place)
        moved.append(str(place))
    return moved


def _unfence_source(source_db: Path, manifest: Mapping[str, Any], migration_id: str) -> None:
    """Undo this migration's retirement on the source: write bits, then triggers and marker in one commit."""
    mode = int(manifest["source"]["mode"], 8)
    os.chmod(source_db, mode)
    # SQLite gives -wal and -shm the ledger's mode when it creates them, so a read-only reader of the
    # retired ledger leaves read-only ones behind. A writer needs both writable again.
    recorded = (manifest.get("switch") or {}).get("wal_mode")
    for suffix, wanted in (("-wal", int(recorded, 8) if recorded else mode), ("-shm", mode)):
        side = Path(f"{source_db}{suffix}")
        if side.is_file() and not side.is_symlink():
            os.chmod(side, wanted)
    conn = sqlite3.connect(source_db, isolation_level=None, timeout=2)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for name in _fence_triggers(conn, migration_id):  # triggers first: they fence the marker table too
            conn.execute(f"DROP TRIGGER {_quote(name)}")
        clear_ledger_retired_marker(conn, migration_id=migration_id)
        conn.execute("COMMIT")
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


def render_recovery_text(result: Mapping[str, Any]) -> str:
    mode = result.get("mode", "resume")
    lines = [f"Profile migrate [{mode}] · status={result.get('status')} · target={result.get('target_profile')}"
             + (" · nothing to do" if result.get("noop") else "")]
    if result.get("interrupted_phase"):
        lines.append(f"  [stopped ] {result['interrupted_phase']}")
    for item in result.get("blockers", []):
        lines.append(f"  [blocker ] {item['kind']}: {item['detail']}")
    if result.get("manifest_path"):
        lines.append(f"  [manifest] {result['manifest_path']}")
    for path in result.get("moved_aside", []):
        lines.append(f"  [aside   ] {path}")
    if result.get("status") == "completed" and result.get("profile", {}).get("db_path"):
        lines.append(f"  [db      ] {result['profile']['db_path']}")
    if result.get("status") == "rolled_back" and result.get("restored_source"):
        lines.append("  [restored] the legacy store is writable again and matches its verified backup")
    return "\n".join(lines)
