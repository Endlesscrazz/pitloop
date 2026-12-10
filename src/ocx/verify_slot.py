"""Kernel ``flock(2)`` verify slot and a wall-vs-monotonic host sleep guard.

The slot serializes verification runs that share one scarce resource (a test database, a
port range, a simulator). It relies only on the kernel: the lock dies with the holding
process, even after ``SIGKILL``. There is no PID file and no liveness probe. The lock file
is never unlinked, so every contender locks the same inode.

The sleep guard compares wall-clock elapsed time with monotonic elapsed time. The monotonic
clock does not advance while the host sleeps, so a large gap means the run was suspended and
its result must not certify anything.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

try:  # fcntl is POSIX only.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

DEFAULT_SLEEP_DRIFT_SEC = 60.0
SLEEP_DRIFT_ENV = "PITLOOP_SLEEP_DRIFT_SEC"
DISABLE_VERIFY_SLOT_ENV = "OCX_DISABLE_VERIFY_SLOT"
INTERRUPTED_BY_SLEEP = "INTERRUPTED_BY_SLEEP"
TIMEOUT_EXIT_CODE = 124


class VerifySlotTimeoutError(TimeoutError):
    """The slot stayed busy until ``timeout_sec`` expired."""

    exit_code = TIMEOUT_EXIT_CODE


def verify_slot_lock_path(slot_name: str) -> Path:
    """Return the persistent lock file path for one slot name (not created here)."""
    uid = os.getuid() if hasattr(os, "getuid") else 0
    digest = hashlib.sha256(str(slot_name).encode("utf-8")).hexdigest()[:24]
    return Path(tempfile.gettempdir()) / f"pitloop-verify-slots-{uid}" / f"{digest}.lock"


def verify_slot_disabled() -> bool:
    return os.environ.get(DISABLE_VERIFY_SLOT_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _default_on_wait(slot_name: str) -> Callable[[float], None]:
    def _log(waited_sec: float) -> None:
        print(f"[verify-slot] waiting {waited_sec:.0f}s for slot {slot_name!r}", file=sys.stderr, flush=True)
    return _log


@contextmanager
def acquire_verify_slot(
    slot_name: str,
    *,
    timeout_sec: float | None = None,
    poll_interval_sec: float = 0.05,
    wait_log_interval_sec: float = 10.0,
    on_wait: Callable[[float], None] | None = None,
) -> Iterator[Path]:
    """Hold an exclusive kernel lock for ``slot_name``; yield the lock file path.

    Raises VerifySlotTimeoutError when ``timeout_sec`` expires first. ``timeout_sec=None``
    waits without a limit. The lock is released when the descriptor closes or the process dies.
    """
    if fcntl is None:  # pragma: no cover
        raise RuntimeError("verify slots need fcntl file locking, which is unavailable here")
    path = verify_slot_lock_path(slot_name)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        started = time.monotonic()
        next_log = wait_log_interval_sec
        notify = on_wait
        if notify is None and wait_log_interval_sec > 0:
            notify = _default_on_wait(slot_name)
        interval = max(poll_interval_sec, 0.001)
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                pass
            waited = time.monotonic() - started
            if timeout_sec is not None and waited >= timeout_sec:
                raise VerifySlotTimeoutError(
                    f"verify slot {slot_name!r} still busy after {timeout_sec:g}s"
                )
            if notify is not None and wait_log_interval_sec > 0 and waited >= next_log:
                try:
                    notify(waited)
                except Exception:  # a broken logger must not break locking
                    pass
                next_log = waited + wait_log_interval_sec
            remaining = interval if timeout_sec is None else min(interval, max(timeout_sec - waited, 0.0))
            time.sleep(remaining if remaining > 0 else 0.001)
        yield path
    finally:
        os.close(descriptor)  # closing the descriptor releases the flock


def run_with_verify_slot(
    slot_name: str,
    command: Sequence[str],
    *,
    timeout_sec: float | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Run ``command`` while holding the slot; return its exit code, or 124 on slot timeout."""
    try:
        with acquire_verify_slot(slot_name, timeout_sec=timeout_sec):
            result = subprocess.run(
                list(command), cwd=str(cwd) if cwd is not None else None,
                env=dict(env) if env is not None else None, check=False,
            )
            return result.returncode
    except VerifySlotTimeoutError:
        return TIMEOUT_EXIT_CODE


@dataclass(frozen=True)
class SleepGuardResult:
    wall_elapsed_sec: float
    monotonic_elapsed_sec: float
    drift_sec: float
    interrupted_by_sleep: bool
    threshold_sec: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def resolve_sleep_drift_threshold(threshold_sec: float | None = None) -> float:
    """Explicit value, else ``PITLOOP_SLEEP_DRIFT_SEC``, else 60 seconds."""
    if threshold_sec is not None:
        return float(threshold_sec)
    raw = os.environ.get(SLEEP_DRIFT_ENV, "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return DEFAULT_SLEEP_DRIFT_SEC
        if value >= 0:
            return value
    return DEFAULT_SLEEP_DRIFT_SEC


def evaluate_sleep_drift(
    wall_start: float, wall_end: float, mono_start: float, mono_end: float,
    *, threshold_sec: float = DEFAULT_SLEEP_DRIFT_SEC,
) -> SleepGuardResult:
    """Flag a run whose wall and monotonic elapsed times differ by more than the threshold."""
    wall_elapsed = wall_end - wall_start
    mono_elapsed = mono_end - mono_start
    drift = wall_elapsed - mono_elapsed
    return SleepGuardResult(
        wall_elapsed_sec=wall_elapsed, monotonic_elapsed_sec=mono_elapsed,
        drift_sec=drift, interrupted_by_sleep=abs(drift) > threshold_sec,
        threshold_sec=threshold_sec,
    )
