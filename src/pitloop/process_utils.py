"""Cross-platform process-group helpers for bounded subprocess execution."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from typing import Any


def popen_group_kwargs() -> dict[str, Any]:
    """Return Popen kwargs to isolate a child process tree on POSIX or Windows."""
    if hasattr(os, "killpg"):
        return {"start_new_session": True}
    create_flag = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return {"creationflags": create_flag} if create_flag else {}


def process_group_alive(pid: int) -> bool:
    """Return True if the process group (POSIX) or process (Windows) is still alive."""
    if pid <= 0:
        return False
    try:
        if hasattr(os, "killpg"):
            os.killpg(pid, 0)
        else:
            os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def signal_process_group(
    pid: int,
    sig: int,
    *,
    proc: subprocess.Popen[Any] | None = None,
    force: bool = False,
) -> None:
    """Send a signal to a process group on POSIX, or fall back to Popen/os.kill."""
    if pid <= 0:
        return
    if hasattr(os, "killpg"):
        try:
            os.killpg(pid, sig)
            return
        except ProcessLookupError:
            if proc is None or proc.poll() is not None:
                return
        except OSError:
            pass
    if proc is not None:
        try:
            if force:
                proc.kill()
            else:
                proc.terminate()
            return
        except OSError:
            return
    try:
        os.kill(pid, sig)
    except OSError:
        pass


def terminate_process_group(
    proc: subprocess.Popen[Any],
    grace_sec: float = 1.5,
    *,
    drain_streams: bool = True,
) -> None:
    """Gracefully terminate a process group/tree, escalating to kill after grace_sec."""
    pgid = proc.pid
    signal_process_group(pgid, signal.SIGTERM, proc=proc, force=False)

    deadline = time.monotonic() + max(0.1, grace_sec)
    while time.monotonic() < deadline:
        if proc.poll() is None:
            try:
                proc.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                pass
        if not process_group_alive(pgid):
            break
        time.sleep(0.05)

    if process_group_alive(pgid):
        kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
        signal_process_group(pgid, kill_sig, proc=proc, force=True)
        kill_deadline = time.monotonic() + 1.0
        while time.monotonic() < kill_deadline and process_group_alive(pgid):
            if proc.poll() is None:
                try:
                    proc.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    pass
            time.sleep(0.05)

    if drain_streams:
        try:
            proc.communicate(timeout=1.0)
        except Exception:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
