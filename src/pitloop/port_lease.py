"""Per-worktree loopback port leases with scoped Docker Compose teardown.

Each (project, task) pair holds at most one lease: a free loopback port plus a deterministic
``COMPOSE_PROJECT_NAME``. Releasing a lease tears down only that compose project and deletes
only that lease row, so sibling worktrees keep their stacks.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import os
import re
import secrets
import socket
import sqlite3
import subprocess
from typing import Any

from .schema import ddl_transaction

DEFAULT_PORT_RANGE = (41000, 41999)
DEFAULT_ENV_VAR = "TEST_DB_PORT"
_TEARDOWN_TIMEOUT_SEC = 120.0
_COMPOSE_MAX = 63

PORT_LEASES_DDL = """
CREATE TABLE IF NOT EXISTS port_leases (
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    port INTEGER NOT NULL,
    env_var TEXT NOT NULL,
    compose_project TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project, task_id)
)
"""


class PortLeaseExhaustedError(RuntimeError):
    """No free port remains in the requested range."""


@dataclass(frozen=True)
class PortLease:
    project: str
    task_id: str
    port: int
    env_var: str
    compose_project: str
    env_exports: dict[str, str] = field(default_factory=dict)
    created_at: str = ""


def ensure_port_leases_schema(conn: sqlite3.Connection) -> None:
    """Create the table and port index; commit only when the caller has no open transaction."""
    with ddl_transaction(conn):
        conn.execute(PORT_LEASES_DDL)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_port_leases_port ON port_leases(port)")


def make_compose_project_name(project: str, task_id: str, lease_token: str | None = None) -> str:
    """Compose-safe name: ``[a-z0-9_-]``, at most 63 chars, hash suffix, optional lease token.

    Without a token the name is deterministic for (project, task_id). A token makes every
    lease generation distinct, so a late release cannot touch a replacement's stack.
    """
    token = re.sub(r"[^a-z0-9]", "", (lease_token or "").lower())
    digest = hashlib.sha256(f"{project}\0{task_id}\0{token}".encode("utf-8")).hexdigest()[:10]
    suffix = f"-{digest}" + (f"-{token}" if token else "")
    slug = re.sub(r"[^a-z0-9_-]+", "-", f"{project}-{task_id}".lower()).strip("-_") or "pitloop"
    slug = slug[: _COMPOSE_MAX - len(suffix)].rstrip("-_") or "pitloop"
    return f"{slug}{suffix}"


def _loopback_port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _lease_from_row(row: Sequence[Any]) -> PortLease:
    project, task_id, port, env_var, compose_project = row[0], row[1], int(row[2]), row[3], row[4]
    return PortLease(
        project=project, task_id=task_id, port=port, env_var=env_var,
        compose_project=compose_project,
        env_exports={env_var: str(port), "COMPOSE_PROJECT_NAME": compose_project},
        created_at=row[5],
    )


_COLUMNS = "project, task_id, port, env_var, compose_project, created_at"
_SELECT = f"SELECT {_COLUMNS} FROM port_leases WHERE project = ? AND task_id = ?"


@contextmanager
def _write_txn(conn: sqlite3.Connection) -> Iterator[None]:
    """Write transaction: BEGIN IMMEDIATE when idle, else a savepoint inside the caller's one.

    A caller's open transaction is never committed here, so it stays rollbackable.
    """
    if conn.in_transaction:
        conn.execute("SAVEPOINT pitloop_port_lease")
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK TO SAVEPOINT pitloop_port_lease")
            conn.execute("RELEASE SAVEPOINT pitloop_port_lease")
            raise
        conn.execute("RELEASE SAVEPOINT pitloop_port_lease")
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    conn.commit()


def get_port_lease(conn: sqlite3.Connection, project: str, task_id: str) -> PortLease | None:
    """Read-only lookup: no DDL, no commit. A missing table means no lease."""
    try:
        row = conn.execute(_SELECT, (project, task_id)).fetchone()
    except sqlite3.OperationalError as error:
        if "no such table" in str(error).lower():
            return None
        raise
    return _lease_from_row(row) if row else None


def allocate_port_lease(
    conn: sqlite3.Connection, project: str, task_id: str,
    *, port_range: tuple[int, int] = DEFAULT_PORT_RANGE, env_var: str = DEFAULT_ENV_VAR,
    is_port_free: Callable[[int], bool] | None = None,
) -> PortLease:
    """Return the existing lease, or lease the lowest free port in ``port_range``."""
    start, end = port_range
    if start > end:
        raise ValueError(f"invalid port range: {port_range!r}")
    check = is_port_free or _loopback_port_is_free
    ensure_port_leases_schema(conn)
    for _attempt in range(3):  # a lost race re-reads the table and tries again
        try:
            with _write_txn(conn):
                row = conn.execute(_SELECT, (project, task_id)).fetchone()
                if row:
                    return _lease_from_row(row)
                leased = {int(r[0]) for r in conn.execute("SELECT port FROM port_leases")}
                created_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
                compose_project = make_compose_project_name(project, task_id, secrets.token_hex(3))
                for port in range(start, end + 1):
                    if port in leased or not check(port):
                        continue
                    conn.execute(
                        f"INSERT INTO port_leases ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?)",
                        (project, task_id, port, env_var, compose_project, created_at),
                    )
                    return _lease_from_row(
                        (project, task_id, port, env_var, compose_project, created_at))
                raise PortLeaseExhaustedError(
                    f"no free port in {start}-{end} for {project}/{task_id}")
        except sqlite3.IntegrityError:
            continue  # another writer won the port or the pair; look again
    existing = get_port_lease(conn, project, task_id)
    if existing:
        return existing
    raise PortLeaseExhaustedError(f"could not lease a port in {start}-{end} for {project}/{task_id}")


def release_port_lease(
    conn: sqlite3.Connection, project: str, task_id: str,
    *, teardown_cmd: Sequence[str] | None = None, runner: Callable[..., Any] | None = None,
    run_compose_down: bool = True, expected_lease: PortLease | None = None,
) -> dict[str, Any]:
    """Claim the exact lease row first; tear down its compose project only if the claim won.

    ``expected_lease`` pins the lease generation the caller saw. When the row was already
    released or replaced, nothing is deleted and no teardown runs.
    """
    unreleased = {"released": False, "compose_project": None, "port": None}
    if conn.in_transaction and (teardown_cmd or run_compose_down):
        raise RuntimeError(
            "release_port_lease with external teardown cannot run inside an open transaction; "
            "commit/rollback first or pass run_compose_down=False"
        )
    try:
        with _write_txn(conn):
            lease = expected_lease or get_port_lease(conn, project, task_id)
            if lease is None:
                return unreleased
            if expected_lease is not None and (
                    expected_lease.project != project or expected_lease.task_id != task_id):
                return unreleased
            cursor = conn.execute(
                "DELETE FROM port_leases WHERE project = ? AND task_id = ? AND port = ? "
                "AND compose_project = ? AND created_at = ?",
                (project, task_id, lease.port, lease.compose_project, lease.created_at),
            )
            if cursor.rowcount != 1:
                return unreleased
    except sqlite3.OperationalError as error:
        if "no such table" in str(error).lower():
            return unreleased
        raise
    argv: list[str] | None = None
    if teardown_cmd:
        argv = list(teardown_cmd)
    elif run_compose_down:
        argv = ["docker", "compose", "-p", lease.compose_project, "down", "-v", "--remove-orphans"]
    teardown: dict[str, Any] = {"ran": False}
    if argv:
        env = dict(os.environ)
        env.update(lease.env_exports)
        run = runner or subprocess.run
        try:
            proc = run(argv, env=env, capture_output=True, text=True,
                       timeout=_TEARDOWN_TIMEOUT_SEC, check=False)
            teardown = {"ran": True, "argv": argv, "returncode": getattr(proc, "returncode", None)}
        except (OSError, subprocess.SubprocessError) as error:  # missing docker is not fatal
            teardown = {"ran": False, "argv": argv, "error": f"{type(error).__name__}: {error}"}
    return {"released": True, "compose_project": lease.compose_project, "port": lease.port,
            "teardown": teardown}
