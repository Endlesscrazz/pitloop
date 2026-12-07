"""Bounded per-repo test-suite concurrency guard and deterministic port allocator.

Prevents parallel worktree executors from trampling each other's local HTTP/DB
ports or saturating host CPU/RAM when multiple test suites run simultaneously.
Uses POSIX fcntl.flock so OS kernels automatically release slots on crash/SIGKILL.
"""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
import hashlib
import os
from pathlib import Path
import time

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    _fcntl = None  # type: ignore[assignment]

from .schema import default_db_path

DEFAULT_MAX_PARALLEL_TESTS = 0
OPT_IN_MAX_PARALLEL_TESTS = 2
DEFAULT_PORT_STEP = 100
DEFAULT_PORT_SLOTS = 20
_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY_ENV


def is_port_offset_enabled() -> bool:
    """Return True only when deterministic port-offset injection is opted in."""
    return _env_flag("PITLOOP_AUTO_PORTS") or _env_flag("PITLOOP_TEST_GUARD")


class TestSlotTimeoutError(TimeoutError):
    """Raised when no per-repo test execution slot becomes free before timeout."""


def compute_port_offset(
    project: str,
    task_id: str,
    *,
    step: int = DEFAULT_PORT_STEP,
    slots: int = DEFAULT_PORT_SLOTS,
) -> int:
    """Return a deterministic port offset (0, step, 2*step, ...) for a worktree task."""
    if step < 1 or slots < 1:
        raise ValueError("step and slots must be >= 1")
    digest = hashlib.sha256(f"{project.strip()}/{task_id.strip()}".encode("utf-8")).digest()
    slot_idx = int.from_bytes(digest[:4], "big") % slots
    return slot_idx * step


def resolve_max_parallel_tests(override: int | None = None) -> int:
    """Resolve max concurrent test runs per repo (0/disabled by default; opt-in via env)."""
    if override is not None:
        return int(override)
    raw = os.environ.get("PITLOOP_MAX_PARALLEL_TESTS", "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            return DEFAULT_MAX_PARALLEL_TESTS
    if _env_flag("PITLOOP_TEST_GUARD"):
        return OPT_IN_MAX_PARALLEL_TESTS
    return DEFAULT_MAX_PARALLEL_TESTS


def _repo_lock_dir(repo_key: str, lock_dir: Path | None = None) -> Path:
    base = lock_dir if lock_dir is not None else (default_db_path().parent / "test-slots")
    key_hash = hashlib.sha256(repo_key.strip().encode("utf-8")).hexdigest()[:16]
    target = base / key_hash
    target.mkdir(parents=True, exist_ok=True)
    return target


@contextlib.contextmanager
def acquire_test_slot(
    repo_key: str,
    *,
    max_slots: int | None = None,
    lock_dir: Path | None = None,
    wait_timeout_sec: float = 120.0,
    poll_interval_sec: float = 0.05,
) -> Iterator[int | None]:
    """Acquire one of N per-repo flock slots; auto-releases on exit or process death."""
    limit = resolve_max_parallel_tests(max_slots)
    if limit <= 0 or _fcntl is None or not repo_key.strip():
        yield None
        return

    slot_root = _repo_lock_dir(repo_key, lock_dir=lock_dir)
    deadline = time.monotonic() + max(0.0, float(wait_timeout_sec))
    acquired_fd: int | None = None
    acquired_slot: int | None = None

    while True:
        for slot_idx in range(limit):
            slot_path = slot_root / f"slot-{slot_idx}.lock"
            fd = os.open(str(slot_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            except OSError:
                os.close(fd)
                continue
            acquired_fd = fd
            acquired_slot = slot_idx
            try:
                os.ftruncate(fd, 0)
                os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            except OSError:
                pass
            break
        if acquired_fd is not None:
            break
        if time.monotonic() >= deadline:
            raise TestSlotTimeoutError(
                f"Timed out after {wait_timeout_sec:g}s waiting for a free test slot "
                f"(max_slots={limit}) for {repo_key}."
            )
        time.sleep(min(poll_interval_sec, max(0.005, deadline - time.monotonic())))

    try:
        yield acquired_slot
    finally:
        if acquired_fd is not None:
            try:
                _fcntl.flock(acquired_fd, _fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(acquired_fd)
            except OSError:
                pass
