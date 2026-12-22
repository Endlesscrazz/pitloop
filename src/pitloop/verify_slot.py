"""Kernel ``flock(2)`` verify slot and a wall-vs-monotonic host sleep guard.

The slot serializes verification runs that share one scarce resource (a test database, a
port range, a simulator). It relies only on the kernel: the lock dies with the holding
process, even after ``SIGKILL``. There is no PID file and no liveness probe. The lock file
is never unlinked, so every contender locks the same inode.

Optional load-aware throttling lowers a pytest-xdist worker count (`-n N`) when the host's
1-minute load average is above a threshold. It is opt-in and needs no daemon.

The sleep guard compares wall-clock elapsed time with monotonic elapsed time. The monotonic
clock does not advance while the host sleeps, so a large gap means the run was suspended and
its result must not certify anything.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import math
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
DEFAULT_LOAD_THRESHOLD = 6.0
DEFAULT_SCALED_WORKERS = 4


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


def compute_load_aware_workers(
    requested_workers: int,
    *,
    load_1m: float | None = None,
    load_threshold: float = DEFAULT_LOAD_THRESHOLD,
    scaled_workers: int = DEFAULT_SCALED_WORKERS,
    loadavg_fn: Callable[[], tuple[float, float, float]] | None = None,
) -> tuple[int, float | None, bool]:
    """Return ``(effective_workers, observed_load_1m, throttled)``.

    Never raises the worker count. A non-positive threshold or one requested worker disables
    throttling. An unreadable load average fails open (no throttle).
    """
    if load_threshold <= 0 or requested_workers <= 1:
        return requested_workers, None, False
    observed = load_1m
    if observed is None:
        reader = loadavg_fn if loadavg_fn is not None else getattr(os, "getloadavg", None)
        if reader is None:
            return requested_workers, None, False
        try:
            observed = float(reader()[0])
        except OSError:
            return requested_workers, None, False
    if not math.isfinite(observed) or observed <= load_threshold:
        return requested_workers, observed, False
    effective = max(1, min(requested_workers, scaled_workers))
    return effective, observed, effective < requested_workers


def _is_pytest_token(token: str) -> bool:
    name = Path(token).name
    return "pytest" in name or name == "py.test"


def _positive_int(text: str) -> int | None:
    return int(text) if text.isdigit() and int(text) > 0 else None


def _find_worker_flag(command: Sequence[str]) -> tuple[int, int, str, int] | None:
    """Locate the last numeric xdist worker flag after a pytest token.

    Returns ``(start_index, token_count, style, workers)``; style is ``"split"`` (``-n N``),
    ``"eq"`` (``-n=N``), or ``"joined"`` (``-nN``). A later non-numeric flag such as ``-n auto``
    wins, as it does in pytest, so the command is left alone.
    """
    found: tuple[int, int, str, int] | None = None
    seen_pytest = False
    index = 0
    while index < len(command):
        token = command[index]
        if not seen_pytest:
            seen_pytest = _is_pytest_token(token)
            index += 1
            continue
        if token == "--":
            break
        nxt = command[index + 1] if index + 1 < len(command) else None
        if token in ("-n", "--numprocesses"):
            value = _positive_int(nxt) if nxt is not None else None
            found = (index, 2, "split", value) if value is not None else None
            index += 2
            continue
        for prefix in ("-n=", "--numprocesses="):
            if token.startswith(prefix):
                value = _positive_int(token[len(prefix):])
                found = (index, 1, "eq", value) if value is not None else None
                break
        else:
            if token.startswith("-n") and not token.startswith("--") and len(token) > 2:
                value = _positive_int(token[2:])
                found = (index, 1, "joined", value) if value is not None else None
        index += 1
    return found


def rewrite_worker_flag(
    command: Sequence[str],
    *,
    load_threshold: float = DEFAULT_LOAD_THRESHOLD,
    scaled_workers: int = DEFAULT_SCALED_WORKERS,
    load_1m: float | None = None,
    loadavg_fn: Callable[[], tuple[float, float, float]] | None = None,
) -> tuple[list[str], int | None, float | None, bool]:
    """Return ``(command, effective_workers, observed_load_1m, throttled)``.

    Only a positive integer pytest-xdist flag (``-n N``, ``-n=N``, ``-nN``,
    ``--numprocesses N``, ``--numprocesses=N``) after a pytest token is rewritten, and only
    when throttled. With no such flag the command comes back unchanged with ``None`` workers.
    """
    argv = list(command)
    located = _find_worker_flag(argv)
    if located is None:
        return argv, None, None, False
    start, count, style, requested = located
    effective, observed, throttled = compute_load_aware_workers(
        requested, load_1m=load_1m, load_threshold=load_threshold,
        scaled_workers=scaled_workers, loadavg_fn=loadavg_fn,
    )
    if not throttled:
        return argv, requested, observed, False
    flag = argv[start]
    if style == "split":
        argv[start + 1] = str(effective)
    elif style == "eq":
        argv[start] = f"{flag.split('=', 1)[0]}={effective}"
    else:
        argv[start] = f"-n{effective}"
    return argv, effective, observed, True


def run_with_verify_slot(
    slot_name: str,
    command: Sequence[str],
    *,
    timeout_sec: float | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    load_threshold: float | None = None,
    scaled_workers: int | None = None,
    loadavg_fn: Callable[[], tuple[float, float, float]] | None = None,
) -> int:
    """Run ``command`` while holding the slot; return its exit code, or 124 on slot timeout.

    With ``load_threshold`` set, the host load is read after the slot is taken, and a pytest-xdist
    worker count above ``scaled_workers`` (default 4) is lowered when the load exceeds it.
    """
    try:
        with acquire_verify_slot(slot_name, timeout_sec=timeout_sec):
            if load_threshold is not None:
                requested = _find_worker_flag(list(command))
                cap = DEFAULT_SCALED_WORKERS if scaled_workers is None else scaled_workers
                command, effective, observed, throttled = rewrite_worker_flag(
                    command, load_threshold=load_threshold, scaled_workers=cap, loadavg_fn=loadavg_fn,
                )
                if throttled and requested is not None:
                    print(
                        f"[verify-slot] load {observed:.2f} > {load_threshold:g} -> scaling workers "
                        f"{requested[3]} -> {effective}",
                        file=sys.stderr, flush=True,
                    )
            result = subprocess.run(
                list(command), cwd=str(cwd) if cwd is not None else None,
                env=dict(env) if env is not None else None, check=False,
            )
            return result.returncode
    except VerifySlotTimeoutError:
        return TIMEOUT_EXIT_CODE


run_in_verify_slot = run_with_verify_slot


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
