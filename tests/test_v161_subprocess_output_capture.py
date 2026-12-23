"""Subprocess output capture: real OS pipes, real child interpreters, no network, no profile access.

Invariants (each has a must-fire test and a permitted twin):
  I1  capture is complete whatever the screen does
  I2  memory stays bounded while the screen is stalled (OS back-pressure, not buffering)
  I3  a descendant that holds or floods the pipe cannot extend a run past the hard bound
  I4  a permanently stalled sink never costs the capture, the exit code, or a later launch
"""

from __future__ import annotations

import ast
import inspect
import io
import os
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import Mock

from ocx import backends
from ocx.backends import CAPTURE_TIMERS, BackendError, SubprocessBackend, _write_chunk
from ocx.schema import BackendHandle, LaunchPlan

SRC_DIR = str(Path(backends.__file__).resolve().parent.parent)
PY = (sys.executable, "-B", "-c")
READ = 8192
QUOTA = "You have hit your usage limit. Try again later."
REPLACED = "\N{REPLACEMENT CHARACTER}"


def assert_flood_lines_real(case: unittest.TestCase, text: str, known: tuple) -> None:
    """Every line after the first is a known line; a last line without a newline may be a cut prefix of one."""
    parts = text.splitlines()[1:]
    if not parts:
        return
    complete = parts if text.endswith("\n") else parts[:-1]
    for line in complete:
        case.assertIn(line, known)
    if not text.endswith("\n"):
        last = parts[-1]
        case.assertTrue(bool(last) and any(word.startswith(last) for word in known), last)


def plan_for(code: str, *args: str) -> LaunchPlan:
    return LaunchPlan(
        executor="custom", model="m", argv=(*PY, code, *args),
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")}, cwd=tempfile.gettempdir(),
        herdr_kind="custom", herdr_args=(),
    )


def lines(count: int) -> bytes:
    """Deterministic 64-byte lines; the worker code below builds the identical bytes."""
    return b"".join(b"%06d %s\n" % (i, b"x" * 56) for i in range(count))


LINES_SRC = "lambda n: b''.join(b'%06d %s\\n' % (i, b'x' * 56) for i in range(n))"
# The worker writes with os.write so no Python-level buffer sits between it and the pipe.
WRITE_ALL = (
    "import os, sys, time\n"
    "def put(fd, data):\n"
    "    while data:\n"
    "        data = data[os.write(fd, data):]\n"
)


def live_pipeline_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate()
            if t.name.startswith(("pitloop-capture-", "pitloop-forward-")) and t.is_alive()]


def capture_threads() -> list[threading.Thread]:
    return [t for t in live_pipeline_threads() if t.name.startswith("pitloop-capture-")]


def forward_threads() -> list[threading.Thread]:
    return [t for t in live_pipeline_threads() if t.name.startswith("pitloop-forward-")]


def wait_for(predicate, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def fill_pipe(fd: int) -> int:
    """Fill a pipe write end until a write would block; return the byte count."""
    os.set_blocking(fd, False)
    total = 0
    try:
        for size in (4096, 1):
            while True:
                try:
                    total += os.write(fd, b"." * size)
                except BlockingIOError:
                    break
    finally:
        os.set_blocking(fd, True)
    return total


class PipeSink:
    """A text sink (like sys.stdout) on a real OS pipe, with a drainer thread behind a gate."""

    def __init__(self, test: unittest.TestCase, *, stalled: bool = False) -> None:
        self.read_fd, write_fd = os.pipe()
        self.fill = fill_pipe(write_fd) if stalled else 0
        self.sink = os.fdopen(write_fd, "w", encoding="utf-8", newline="")
        self.received = bytearray()
        self.gate = threading.Event()
        self.test = test
        test.__dict__.setdefault("sinks", []).append(self)
        self._closed = False
        self.drainer = threading.Thread(target=self._drain, daemon=True)
        self.drainer.start()
        if not stalled:
            self.gate.set()
        test.addCleanup(self.close)

    def _drain(self) -> None:
        self.gate.wait()
        while True:
            try:
                data = os.read(self.read_fd, 65536)
            except OSError:
                return
            if not data:
                return
            self.received.extend(data)

    def release(self) -> None:
        self.gate.set()

    def forwarded(self) -> bytes:
        return bytes(self.received[self.fill:])

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for other in self.test.sinks:  # cleanups run last-in first-out: free every stalled sink first
            other.gate.set()
        # A stuck forwarder finishes once the drainer reads; only then can the sink close.
        gone = wait_for(lambda: not forward_threads(), 15.0)
        try:
            self.sink.close()
        except (OSError, ValueError):
            pass
        self.drainer.join(timeout=15.0)
        try:
            os.close(self.read_fd)
        except OSError:
            pass
        self.test.assertTrue(gone, "a forwarder thread did not exit after its sink was released")


class RecordingPopen:
    """Popen wrapper that remembers the real process objects."""

    def __init__(self) -> None:
        self.processes: list[subprocess.Popen] = []

    def __call__(self, *args, **kwargs):
        process = subprocess.Popen(*args, **kwargs)
        self.processes.append(process)
        return process


class InterruptingProcess:
    """Real process whose blocking wait() first waits for a file, then raises the given error."""

    def __init__(self, real, ready_path: str | None, error: BaseException, events: list) -> None:
        self._real, self._ready, self._error, self._events = real, ready_path, error, events
        self._raised = False

    def __getattr__(self, name):
        return getattr(self._real, name)

    def wait(self, timeout=None):
        if timeout is None and not self._raised:
            self._raised = True
            self._events.append("wait")
            if callable(self._ready):
                wait_for(self._ready, 20.0)
            elif self._ready:
                wait_for(lambda: os.path.exists(self._ready), 20.0)
            raise self._error
        return self._real.wait(timeout=timeout)


class CaptureTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.popen = RecordingPopen()
        self.addCleanup(self._reap)
        self.backend = SubprocessBackend(popen=self.popen)

    def path(self, name: str) -> str:
        return os.path.join(self.tmp, name)

    def record_queues(self) -> list:
        """Make the backend build passthrough forward queues that this test can inspect afterwards."""
        created: list = []

        class RecordingForwardQueue(backends._ForwardQueue):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.peak_bytes = 0
                created.append(self)

            def _note_peak(self) -> None:
                self.peak_bytes = max(self.peak_bytes, sum(len(item) for item in self._items))

            def put_pre_exit(self, *args, **kwargs):
                with self._cond:  # re-entrant: the peak is read in the same critical section as the put
                    admitted = super().put_pre_exit(*args, **kwargs)
                    self._note_peak()
                    return admitted

            def put_post_exit(self, *args, **kwargs):
                with self._cond:
                    admitted = super().put_post_exit(*args, **kwargs)
                    self._note_peak()
                    return admitted

        patcher = mock.patch.object(backends, "_ForwardQueue", RecordingForwardQueue)
        patcher.start()
        self.addCleanup(patcher.stop)
        return created

    def assert_queues_empty(self, created: list) -> None:
        self.assertTrue(created, "no forwarding queue was created")
        for pending in created:
            self.assertTrue(pending.empty())
            self.assertEqual(pending.qsize(), 0)
            self.assertEqual(pending.buffered_bytes(), 0)

    def settled(self, path: str, quiet_sec: float = 0.5):
        """Condition: the progress file exists and has stopped growing (the worker is back-pressured)."""
        state = {"size": -1, "since": time.monotonic()}

        def check() -> bool:
            size = os.path.getsize(path) if os.path.exists(path) else 0
            if size != state["size"]:
                state["size"], state["since"] = size, time.monotonic()
            return size > 0 and time.monotonic() - state["since"] >= quiet_sec

        return check

    def _reap(self) -> None:
        for process in self.popen.processes:
            if process.poll() is None:
                process.kill()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            for pipe in (process.stdout, process.stderr):
                if pipe is not None and not pipe.closed:
                    pipe.close()

    def track_descendant(self, pid_file: str) -> int:
        self.assertTrue(wait_for(lambda: os.path.exists(pid_file) and os.path.getsize(pid_file) > 0))
        pid = int(Path(pid_file).read_text())
        self.addCleanup(self._kill_descendant, pid)
        return pid

    @staticmethod
    def _kill_descendant(pid: int) -> None:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        wait_for(lambda: not pid_alive(pid), 10.0)

    def run_capture(self, code: str, *args: str, **kwargs) -> BackendHandle:
        kwargs.setdefault("wait", True)
        kwargs.setdefault("capture_output", True)
        return self.backend.launch(plan_for(code, *args), task_id="t-capture", **kwargs)

    def assert_pipes_closed(self) -> None:
        for process in self.popen.processes:
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    self.assertTrue(pipe.closed)

    def assert_clean(self) -> None:
        self.assertEqual(live_pipeline_threads(), [])
        self.assert_pipes_closed()

    def stall_timer(self, started_marker: str, stall_sec: float, sink: PipeSink) -> dict:
        """Release the sink stall_sec after the worker reports it started; note the worker state then."""
        seen: dict = {"released": threading.Event()}

        def run() -> None:
            wait_for(lambda: os.path.exists(started_marker), 30.0)
            time.sleep(stall_sec)
            seen["done_at_release"] = os.path.exists(self.path("done"))
            seen["progress_at_release"] = (
                os.path.getsize(self.path("progress")) if os.path.exists(self.path("progress")) else 0)
            seen["released"].set()
            sink.release()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 30.0)
        return seen


class CaptureTimersTests(unittest.TestCase):
    def test_capture_timers_are_the_only_time_literals(self):
        self.assertTrue(CAPTURE_TIMERS)
        for key in ("poll_interval_sec", "post_exit_drain_sec", "forward_flush_timeout_sec",
                    "reader_join_timeout_sec", "interrupt_forward_join_sec"):
            self.assertIn(key, CAPTURE_TIMERS)
        for key, value in CAPTURE_TIMERS.items():
            self.assertIsInstance(value, float, key)
            self.assertGreater(value, 0.0, key)
        module = ast.parse(inspect.getsource(backends))
        names = {"_trim_tail", "_write_chunk", "_post_exit_byte_cap", "_forward_queue_memory_bound",
                 "_offer_chunk", "_drain_after_exit", "_capture_reader", "_read_synthetic", "_forward_worker",
                 "_join_until"}
        queue_methods = {"__init__", "put_pre_exit", "put_post_exit", "get", "clear", "empty", "qsize",
                         "buffered_bytes"}
        checked = []
        queue_checked = []
        for node in ast.walk(module):
            if isinstance(node, ast.ClassDef) and node.name == "SubprocessBackend":
                checked += [n for n in node.body if isinstance(n, ast.FunctionDef) and n.name == "_launch_captured"]
            if isinstance(node, ast.ClassDef) and node.name == "_ForwardQueue":
                queue_checked += [n for n in node.body if isinstance(n, ast.FunctionDef)]
            if isinstance(node, ast.FunctionDef) and node.name in names:
                checked.append(node)
        self.assertEqual(len(checked), len(names) + 1)
        self.assertEqual({f.name for f in queue_checked}, queue_methods)
        checked += queue_checked
        for function in checked:
            for node in ast.walk(function):
                if isinstance(node, ast.Constant):
                    self.assertNotIsInstance(node.value, float, f"float literal in {function.name}")
                if isinstance(node, ast.keyword) and node.arg == "timeout":
                    self.assertNotIsInstance(node.value, ast.Constant, f"literal timeout in {function.name}")

    def test_launch_defaults_come_from_capture_timers(self):
        parameters = inspect.signature(SubprocessBackend.launch).parameters
        self.assertEqual(parameters["post_exit_drain_sec"].default, CAPTURE_TIMERS["post_exit_drain_sec"])
        self.assertEqual(parameters["forward_flush_timeout"].default, CAPTURE_TIMERS["forward_flush_timeout_sec"])
        self.assertFalse(parameters["capture_output"].default)
        handle = BackendHandle(backend="subprocess")
        self.assertEqual((handle.stdout, handle.stderr), ("", ""))


class I1CompleteCaptureTests(CaptureTestCase):
    def test_i1_must_fire_capture_complete_when_screen_stalls_past_every_timer(self):
        stall_sec = max(CAPTURE_TIMERS.values()) * 1.5
        sink = PipeSink(self, stalled=True)
        started = self.path("started")
        code = WRITE_ALL + (
            "open(sys.argv[1], 'w').close()\n"
            "put(2, b'e' * 20000)\n"
            f"put(2, ('{QUOTA}\\n').encode())\n"
            "sys.exit(1)\n"
        )
        seen = self.stall_timer(started, stall_sec, sink)
        handle = self.run_capture(code, started, forward_stderr=sink.sink)
        self.assertFalse(seen["released"].is_set(), "launch returned only after the screen was released")
        self.assertEqual(handle.exit_code, 1)
        self.assertEqual(handle.stderr, "e" * 20000 + QUOTA + "\n")
        self.assertEqual(handle.stdout, "")
        self.assertEqual(capture_threads(), [])
        self.assert_pipes_closed()
        sink.release()
        self.assertTrue(wait_for(lambda: not live_pipeline_threads()))
        self.assertTrue(wait_for(lambda: sink.forwarded().startswith(b"e" * 10)))

    def test_i1_permitted_twin_brief_screen_stall_forwards_and_captures_all_bytes(self):
        sink = PipeSink(self, stalled=True)
        payload = b"s" * 20000 + b"END\n"
        code = WRITE_ALL + "put(2, b's' * 20000 + b'END\\n')\n"
        timer = threading.Timer(0.4, sink.release)
        timer.start()
        self.addCleanup(timer.cancel)
        handle = self.run_capture(code, forward_stderr=sink.sink)
        self.assertEqual(handle.stderr.encode(), payload)
        self.assertTrue(wait_for(lambda: sink.forwarded() == payload))
        self.assert_clean()


class I2BoundedMemoryTests(CaptureTestCase):
    def test_i2_must_fire_pre_exit_backpressure_bounds_queue_during_screen_stall(self):
        probe_r, probe_w = os.pipe()
        pipe_capacity = fill_pipe(probe_w)
        os.close(probe_r)
        os.close(probe_w)
        queue_bytes, keep, total_lines = 32768, 4096, 8192  # 512 KB of lines
        sink = PipeSink(self, stalled=True)
        started = self.path("started")
        code = WRITE_ALL + (
            f"data = ({LINES_SRC})({total_lines}) + b'FINAL-MARKER\\n'\n"
            "open(sys.argv[1], 'w').close()\n"
            "progress = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_APPEND)\n"
            "for at in range(0, len(data), 8192):\n"
            "    put(1, data[at:at + 8192])\n"
            "    os.write(progress, b'.')\n"
            "open(sys.argv[3], 'w').close()\n"
        )
        created = self.record_queues()
        seen = self.stall_timer(started, 0.6, sink)
        handle = self.run_capture(
            code, started, self.path("progress"), self.path("done"), forward_stdout=sink.sink,
            max_capture_bytes=keep, max_forward_queue_bytes=queue_bytes,
        )
        data = lines(total_lines) + b"FINAL-MARKER\n"
        true_bound = (queue_bytes // READ + 1) * READ + max(keep * 4, 262144)
        self.assertEqual(backends._forward_queue_memory_bound(queue_bytes // READ, keep), true_bound)
        self.assertEqual(len(created), 1)
        self.assertLessEqual(created[0].peak_bytes, true_bound)
        self.assertFalse(seen["done_at_release"], "worker finished while the screen was stalled")
        written_at_release = seen["progress_at_release"] * READ
        bound = queue_bytes + 3 * READ + 2 * pipe_capacity + READ
        self.assertGreater(len(data), bound)
        self.assertLessEqual(written_at_release, bound)
        self.assertEqual(handle.exit_code, 0)
        self.assertTrue(wait_for(lambda: len(sink.forwarded()) >= len(data)))
        self.assertEqual(sink.forwarded(), data)
        self.assertEqual(handle.stdout.encode(), data[-keep:])
        self.assertTrue(handle.stdout.endswith("FINAL-MARKER\n"))
        self.assert_clean()

    def test_i2_permitted_twin_large_interleaved_streams_forward_without_deadlock(self):
        keep, count = 16384, 4096  # 256 KB per stream
        out_sink, err_sink = PipeSink(self), PipeSink(self)
        code = WRITE_ALL + (
            f"out = ({LINES_SRC})({count}) + b'OUT-MARKER\\n'\n"
            f"err = ({LINES_SRC})({count}) + b'ERR-MARKER\\n'\n"
            "for at in range(0, len(out), 8192):\n"
            "    put(1, out[at:at + 8192])\n"
            "    put(2, err[at:at + 8192])\n"
        )
        started = time.monotonic()
        handle = self.run_capture(
            code, forward_stdout=out_sink.sink, forward_stderr=err_sink.sink, max_capture_bytes=keep)
        self.assertLess(time.monotonic() - started, 30.0)
        out, err = lines(count) + b"OUT-MARKER\n", lines(count) + b"ERR-MARKER\n"
        self.assertEqual(handle.stdout.encode(), out[-keep:])
        self.assertEqual(handle.stderr.encode(), err[-keep:])
        self.assertTrue(wait_for(lambda: out_sink.forwarded() == out and err_sink.forwarded() == err))
        self.assert_clean()


DESCENDANT = (
    "import subprocess\n"
    "child = subprocess.Popen([sys.executable, '-B', '-c', {code!r}], stdin=subprocess.DEVNULL)\n"
    "open(sys.argv[1] + '.tmp', 'w').write(str(child.pid))\n"
    "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
)
FLOOD = ("import sys, time\n"
         "while True:\n"
         "    try:\n"
         "        sys.stderr.write('noise line\\n'); sys.stderr.flush()\n"
         "    except OSError:\n"
         "        time.sleep(0.05)\n")
TRICKLE = ("import sys, time\n"
           "while True:\n"
           "    try:\n"
           "        sys.stderr.write('trickle\\n'); sys.stderr.flush()\n"
           "    except OSError:\n"
           "        pass\n"
           "    time.sleep(0.04)\n")
SLEEPER = "import time; time.sleep(60)"


class I3HardBoundTests(CaptureTestCase):
    def descendant_worker(self, descendant_code: str, tail: str) -> str:
        return WRITE_ALL + DESCENDANT.format(code=descendant_code) + tail

    def test_i3_must_fire_silent_descendant_holding_pipes_returns_promptly(self):
        pid_file = self.path("pid")
        code = self.descendant_worker(SLEEPER, (
            f"put(1, b'{QUOTA}\\n')\n"
            f"put(2, b'{QUOTA}\\n')\n"
            "sys.exit(1)\n"))
        started = time.monotonic()
        handle = self.run_capture(code, pid_file)
        elapsed = time.monotonic() - started
        pid = self.track_descendant(pid_file)
        self.assertLess(elapsed, 4.0)
        self.assertTrue(pid_alive(pid))
        self.assertEqual(handle.exit_code, 1)
        self.assertEqual(handle.stdout, QUOTA + "\n")
        self.assertEqual(handle.stderr, QUOTA + "\n")
        self.assert_clean()

    def test_i3_must_fire_flooding_descendant_hits_hard_bound_and_miss_stays_safe(self):
        pid_file, keep = self.path("pid"), 4096
        code = self.descendant_worker(FLOOD, "put(2, b'WORKER-MARKER\\n')\nsys.exit(1)\n")
        started = time.monotonic()
        handle = self.run_capture(code, pid_file, max_capture_bytes=keep)
        elapsed = time.monotonic() - started
        pid = self.track_descendant(pid_file)
        self.assertLess(elapsed, 4.0)
        self.assertTrue(pid_alive(pid))
        self.assertEqual(handle.exit_code, 1)
        self.assertLessEqual(len(handle.stderr.encode("utf-8")), keep)
        self.assert_clean()
        # Contract: the flood may displace the marker (a safe miss). What remains is only real output.
        assert_flood_lines_real(self, handle.stderr, ("noise line", "WORKER-MARKER"))

    def test_i3_must_fire_trickling_descendant_cannot_reset_post_exit_drain_timer(self):
        pid_file = self.path("pid")
        code = self.descendant_worker(TRICKLE, "put(1, b'worker-done\\n')\n")
        started = time.monotonic()
        handle = self.run_capture(code, pid_file, post_exit_drain_sec=CAPTURE_TIMERS["post_exit_drain_sec"])
        elapsed = time.monotonic() - started
        pid = self.track_descendant(pid_file)
        self.assertLess(elapsed, 4.0)
        self.assertTrue(pid_alive(pid))
        self.assertEqual(handle.exit_code, 0)
        self.assertEqual(handle.stdout, "worker-done\n")
        self.assert_clean()

    def test_i3_permitted_twin_no_descendant_hits_eof_without_waiting_drain_timer(self):
        out_sink, err_sink = PipeSink(self), PipeSink(self)
        code = WRITE_ALL + "put(1, b'plain out\\n')\nput(2, b'plain err\\n')\n"
        started = time.monotonic()
        handle = self.run_capture(
            code, forward_stdout=out_sink.sink, forward_stderr=err_sink.sink, post_exit_drain_sec=3.0)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual((handle.stdout, handle.stderr), ("plain out\n", "plain err\n"))
        self.assertTrue(wait_for(lambda: out_sink.forwarded() == b"plain out\n"
                                 and err_sink.forwarded() == b"plain err\n"))
        self.assert_clean()


class I4PermanentStallTests(CaptureTestCase):
    STALL_WORKER = WRITE_ALL + "put(2, b'p' * 20000 + b'STALL-MARKER\\n')\nsys.exit(1)\n"

    def test_i4_must_fire_permanent_screen_stall_returns_complete_capture_and_clears_queue(self):
        sink = PipeSink(self, stalled=True)
        created = self.record_queues()
        started = time.monotonic()
        handle = self.run_capture(self.STALL_WORKER, forward_stderr=sink.sink, forward_flush_timeout=0.3)
        self.assertLess(time.monotonic() - started, 4.0)
        self.assertEqual(handle.stderr, "p" * 20000 + "STALL-MARKER\n")
        self.assertEqual(handle.exit_code, 1)
        self.assertEqual(capture_threads(), [])
        self.assert_pipes_closed()
        self.assertLessEqual(len(forward_threads()), 1)
        self.assertGreater(len(forward_threads()), 0)  # the sink is still stalled
        self.assert_queues_empty(created)

    def test_i4_must_fire_child_interpreter_exits_zero_after_sys_stdout_stall_and_release(self):
        sentinel = self.path("sentinel")
        child_code = (
            "import sys, os\n"
            "from ocx.backends import SubprocessBackend\n"
            "from ocx.schema import LaunchPlan\n"
            "worker = 'import os; os.write(1, b\"M\" * 20000 + b\"CHILD-MARKER\\\\n\")'\n"
            "plan = LaunchPlan(executor='custom', model='m', argv=(sys.executable, '-B', '-c', worker),\n"
            "                  env={'PATH': os.environ.get('PATH', '/usr/bin:/bin')}, cwd=os.getcwd(),\n"
            "                  herdr_kind='custom', herdr_args=())\n"
            "handle = SubprocessBackend().launch(plan, task_id='t', wait=True, capture_output=True,\n"
            "                                    forward_stdout=sys.stdout, forward_flush_timeout=0.3)\n"
            "assert handle.exit_code == 0, handle.exit_code\n"
            "assert handle.stdout.endswith('CHILD-MARKER\\n') and handle.stdout.startswith('MMMM'), handle.stdout[-40:]\n"
            "open(sys.argv[1], 'w').close()\n"
            "print('CHILD_AFTER_CAPTURE_LINE', flush=True)\n"
        )
        read_fd, write_fd = os.pipe()
        fill = fill_pipe(write_fd)
        isolated = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": SRC_DIR,
                    "XDG_CONFIG_HOME": self.tmp, "XDG_DATA_HOME": self.tmp,
                    "OCX_CONFIG_PATH": self.path("config.json"), "OCX_DISABLE_PLANNER_NOTIFY": "1"}
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", child_code, sentinel], stdout=write_fd, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, env=isolated,
        )
        self.popen.processes.append(child)
        os.close(write_fd)
        try:
            self.assertTrue(wait_for(lambda: os.path.exists(sentinel) or child.poll() is not None, 60.0))
            self.assertTrue(os.path.exists(sentinel), "child did not reach the sentinel (exit "
                            f"{child.poll()}) while stdout was stalled")
            time.sleep(0.1)
            drained = bytearray()
            while True:
                data = os.read(read_fd, 65536)
                if not data:
                    break
                drained.extend(data)
        finally:
            os.close(read_fd)
        child.wait(timeout=30)
        stderr = child.stderr.read()
        self.assertEqual(child.returncode, 0, stderr)
        self.assertEqual(stderr, b"")
        self.assertIn(b"CHILD_AFTER_CAPTURE_LINE\n", bytes(drained[fill:]))

    def test_i4_must_fire_child_interpreter_exits_zero_while_sys_stdout_stays_stalled(self):
        child_code = (
            "import sys, os, threading\n"
            "from ocx.backends import SubprocessBackend\n"
            "from ocx.schema import LaunchPlan\n"
            "worker = 'import os; os.write(1, b\"M\" * 20000)'\n"
            "plan = LaunchPlan(executor='custom', model='m', argv=(sys.executable, '-B', '-c', worker),\n"
            "                  env={'PATH': os.environ.get('PATH', '/usr/bin:/bin')}, cwd=os.getcwd(),\n"
            "                  herdr_kind='custom', herdr_args=())\n"
            "handle = SubprocessBackend().launch(plan, task_id='t', wait=True, capture_output=True,\n"
            "                                    forward_stdout=sys.stdout, forward_flush_timeout=0.2)\n"
            "assert handle.exit_code == 0, handle.exit_code\n"
            "assert handle.stdout == 'M' * 20000, len(handle.stdout)\n"
            "assert any(t.name == 'pitloop-forward-stdout' for t in threading.enumerate()), 'no stalled forwarder'\n"
        )
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)  # never read: the pipe stays stalled past interpreter exit
        fill_pipe(write_fd)
        isolated = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": SRC_DIR,
                    "XDG_CONFIG_HOME": self.tmp, "XDG_DATA_HOME": self.tmp,
                    "OCX_CONFIG_PATH": self.path("config.json"), "OCX_DISABLE_PLANNER_NOTIFY": "1"}
        try:
            child = subprocess.Popen(
                [sys.executable, "-B", "-c", child_code], stdout=write_fd, stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL, env=isolated,
            )
        finally:
            os.close(write_fd)
        self.popen.processes.append(child)
        _, stderr = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 0, stderr)
        self.assertEqual(stderr, b"")

    def test_i4_must_fire_second_launch_on_same_stalled_sink_still_captures_and_bounds_threads(self):
        sink = PipeSink(self, stalled=True)
        first = self.run_capture(self.STALL_WORKER, forward_stderr=sink.sink, forward_flush_timeout=0.25)
        self.assertLessEqual(len(forward_threads()), 1)
        started = time.monotonic()
        second_code = WRITE_ALL + "put(2, b'q' * 20000 + b'SECOND-MARKER\\n')\nsys.exit(3)\n"
        second = self.run_capture(second_code, forward_stderr=sink.sink, forward_flush_timeout=0.25)
        self.assertLess(time.monotonic() - started, 4.0)
        self.assertEqual(first.stderr, "p" * 20000 + "STALL-MARKER\n")
        self.assertEqual(first.exit_code, 1)
        self.assertEqual(second.stderr, "q" * 20000 + "SECOND-MARKER\n")
        self.assertEqual(second.exit_code, 3)
        self.assertLessEqual(len(forward_threads()), 2)
        self.assertEqual(capture_threads(), [])

    def test_i4_permitted_twin_isolated_streams_healthy_stderr_forwards_while_stdout_stalls(self):
        stalled, healthy = PipeSink(self, stalled=True), PipeSink(self)
        code = WRITE_ALL + "put(1, b'o' * 20000 + b'OUT\\n')\nput(2, b'e' * 20000 + b'ERR\\n')\n"
        handle = self.run_capture(
            code, forward_stdout=stalled.sink, forward_stderr=healthy.sink, forward_flush_timeout=0.5)
        self.assertEqual(handle.stdout, "o" * 20000 + "OUT\n")
        self.assertEqual(handle.stderr, "e" * 20000 + "ERR\n")
        self.assertTrue(wait_for(lambda: healthy.forwarded() == b"e" * 20000 + b"ERR\n"))

    def launch_interrupted(self, error, code, *args, ready=None, **kwargs):
        events: list = []

        def popen(*a, **k):
            return InterruptingProcess(self.popen(*a, **k), ready, error, events)

        started = time.monotonic()
        try:
            SubprocessBackend(popen=popen).launch(
                plan_for(code, *args), task_id="t-int", wait=True, capture_output=True,
                on_launch=lambda pid: events.append(("launch", pid)), **kwargs)
        except BaseException as caught:
            return caught, events, time.monotonic() - started
        self.fail("launch did not raise")

    def test_i4_permitted_twin_keyboard_interrupt_cleans_up_worker_and_propagates(self):
        caught, events, _elapsed = self.launch_interrupted(KeyboardInterrupt(), SLEEPER)
        self.assertIsInstance(caught, KeyboardInterrupt)
        self.assertEqual(events[0][0], "launch")
        self.assertEqual(events[1], "wait")
        self.assertIsInstance(events[0][1], int)
        self.assertIsNotNone(self.popen.processes[0].poll())
        self.assert_clean()

    def test_i4_permitted_twin_oserror_during_wait_reaps_worker_and_raises_backend_error(self):
        error = OSError("wait failed")
        caught, _events, _elapsed = self.launch_interrupted(error, SLEEPER)
        self.assertIsInstance(caught, BackendError)
        self.assertIs(caught.__cause__, error)
        self.assertIsNotNone(self.popen.processes[0].poll())
        self.assert_clean()

    def held_pipe_worker(self) -> str:
        return WRITE_ALL + DESCENDANT.format(code=SLEEPER) + "time.sleep(60)\n"

    def test_i4_permitted_twin_keyboard_interrupt_does_not_hang_on_descendant_held_pipe(self):
        pid_file = self.path("pid")
        caught, _events, elapsed = self.launch_interrupted(
            KeyboardInterrupt(), self.held_pipe_worker(), pid_file, ready=pid_file)
        pid = self.track_descendant(pid_file)
        self.assertIsInstance(caught, KeyboardInterrupt)
        self.assertLess(elapsed, 8.0)
        self.assertTrue(pid_alive(pid))
        self.assertIsNotNone(self.popen.processes[0].poll())
        self.assert_clean()

    def test_i4_permitted_twin_oserror_does_not_hang_on_descendant_held_pipe(self):
        pid_file = self.path("pid")
        caught, _events, elapsed = self.launch_interrupted(
            OSError("wait failed"), self.held_pipe_worker(), pid_file, ready=pid_file)
        pid = self.track_descendant(pid_file)
        self.assertIsInstance(caught, BackendError)
        self.assertLess(elapsed, 8.0)
        self.assertTrue(pid_alive(pid))
        self.assert_clean()

    def test_i4_must_fire_interrupt_while_reader_blocked_on_full_queue_leaves_queue_empty(self):
        for error in (KeyboardInterrupt(), OSError("wait failed")):
            with self.subTest(error=type(error).__name__):
                self.popen.processes.clear()
                sink = PipeSink(self, stalled=True)
                created = self.record_queues()
                progress = self.path(f"progress-{type(error).__name__}")
                code = WRITE_ALL + (
                    "progress = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_APPEND)\n"
                    "for _ in range(64):\n"  # 512 KB: far more than pipe + one queued chunk + two in flight
                    "    put(2, b'r' * 8192)\n"
                    "    os.write(progress, b'.')\n"
                    "time.sleep(60)\n"
                )
                caught, _events, elapsed = self.launch_interrupted(
                    error, code, progress, ready=self.settled(progress),
                    forward_stderr=sink.sink, max_forward_queue_bytes=READ)
                self.assertIsInstance(caught, BackendError if isinstance(error, OSError) else KeyboardInterrupt)
                self.assertLess(elapsed, 8.0)
                self.assertLess(os.path.getsize(progress), 64)  # the worker really was back-pressured
                self.assertEqual(capture_threads(), [])
                self.assertGreater(len(forward_threads()), 0)  # the sink is still stalled
                self.assert_queues_empty(created)
                created.clear()
                sink.release()
                self.assertTrue(wait_for(lambda: not forward_threads()))

    def test_i4_permitted_twin_keyboard_interrupt_under_stalled_sink_propagates_promptly(self):
        sink = PipeSink(self, stalled=True)
        wrote = self.path("wrote")
        code = WRITE_ALL + "put(2, b'z' * 20000)\nopen(sys.argv[1], 'w').close()\ntime.sleep(60)\n"
        caught, _events, elapsed = self.launch_interrupted(
            KeyboardInterrupt(), code, wrote, ready=wrote, forward_stderr=sink.sink)
        self.assertIsInstance(caught, KeyboardInterrupt)
        self.assertLess(elapsed, 8.0)
        self.assertIsNotNone(self.popen.processes[0].poll())
        self.assertEqual(capture_threads(), [])


BLOCK_FLOOD = ("import os, time\n"
               "block = b'f' * 8192\n"
               "while True:\n"
               "    try:\n"
               "        os.write(2, block)\n"
               "    except OSError:\n"
               "        time.sleep(0.05)\n")


class SlowSink:
    """A live sink with a fixed per-write delay and no stall race: it writes into a buffer."""

    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.received = bytearray()
        self.buffer = self  # _write_chunk prefers the binary buffer

    def write(self, data: bytes) -> int:
        time.sleep(self.delay)
        self.received.extend(data)
        return len(data)

    def flush(self) -> None:
        pass


class F1PostExitForwardTests(CaptureTestCase):
    def test_f1_must_fire_live_slow_sink_above_queue_size_gets_all_bytes(self):
        final = b"FINAL-ERROR-LINE\n"
        for total_lines, queue_bytes in ((8192, 32768), (32768, None)):  # 512 KB, then 2 MB
            with self.subTest(total_lines=total_lines):
                sink = SlowSink(0.002)
                created = self.record_queues()
                kwargs = {} if queue_bytes is None else {"max_forward_queue_bytes": queue_bytes}
                forward_bytes = 262144 if queue_bytes is None else queue_bytes
                code = WRITE_ALL + f"put(1, ({LINES_SRC})({total_lines}) + b'FINAL-ERROR-LINE\\n')\n"
                handle = self.run_capture(code, forward_stdout=sink, **kwargs)
                expected = lines(total_lines) + final
                lost = len(expected) - len(sink.received)
                self.assertEqual(lost, 0, f"screen lost {lost} of {len(expected)} bytes")
                self.assertEqual(bytes(sink.received), expected)
                self.assertEqual(handle.exit_code, 0)
                self.assertTrue(handle.stdout.endswith("FINAL-ERROR-LINE\n"))
                self.assertGreater(len(expected), forward_bytes)
                true_bound = (forward_bytes // READ + 1) * READ + max(65536 * 4, 262144)
                self.assertEqual(backends._forward_queue_memory_bound(forward_bytes // READ, 65536), true_bound)
                self.assertEqual(len(created), 1)
                self.assertLessEqual(created[0].peak_bytes, true_bound)
                self.assert_clean()

    def test_f1_permitted_twin_permanent_stall_above_queue_bound_still_ends_per_i4(self):
        probe_r, probe_w = os.pipe()
        pipe_capacity = fill_pipe(probe_w)
        os.close(probe_r)
        os.close(probe_w)
        pre_exit_queue_bound = READ  # max_forward_queue_bytes=READ is one chunk
        payload = b"p" * (2 * READ + max(1024, pipe_capacity // 2)) + b"OVERFLOW-STALL-MARKER\n"
        true_bound = (1 + 1) * READ + max(65536 * 4, 262144)
        sink = PipeSink(self, stalled=True)
        created = self.record_queues()
        code = WRITE_ALL + f"put(2, b'p' * {len(payload) - 22} + b'OVERFLOW-STALL-MARKER\\n')\nsys.exit(1)\n"
        started = time.monotonic()
        handle = self.run_capture(
            code, forward_stderr=sink.sink, max_forward_queue_bytes=pre_exit_queue_bound,
            forward_flush_timeout=0.3,
        )
        self.assertLess(time.monotonic() - started, 4.0)
        self.assertEqual(handle.exit_code, 1)
        self.assertEqual(handle.stderr.encode(), payload)
        self.assertEqual(len(created), 1)
        self.assertGreater(created[0].peak_bytes, pre_exit_queue_bound)
        self.assertLessEqual(created[0].peak_bytes, true_bound)
        self.assert_queues_empty(created)
        self.assertEqual(capture_threads(), [])
        self.assert_pipes_closed()
        self.assertTrue(0 < len(forward_threads()) <= 1)


class F1PostExitByteBudgetTests(CaptureTestCase):
    KEEP = 65537  # post-exit byte cap 262148 is not a multiple of the 8192-byte read size
    BYTE_CAP = 4 * KEEP
    BOUND = (1 + 1) * READ + BYTE_CAP  # max_chunks=1: one queued chunk, one in hand, the post-exit cap

    def test_real_pipe_post_exit_flood_never_passes_the_byte_cap_bound(self):
        self.assertEqual(backends._forward_queue_memory_bound(1, self.KEEP), self.BOUND)
        pid_file = self.path("pid")
        sink = PipeSink(self, stalled=True)
        created = self.record_queues()
        # The worker fills the queue and holds one chunk in hand, then starts a fast descendant and exits.
        code = WRITE_ALL + "put(2, b'w' * 16384)\n" + DESCENDANT.format(code=BLOCK_FLOOD)
        handle = self.run_capture(
            code, pid_file, forward_stderr=sink.sink, max_capture_bytes=self.KEEP,
            max_forward_queue_bytes=READ, forward_flush_timeout=0.3,
        )
        self.track_descendant(pid_file)
        self.assertEqual(handle.exit_code, 0)
        self.assertEqual(len(created), 1)
        self.assertGreaterEqual(created[0].peak_bytes, 2 * READ)  # pre-exit queue and post-exit overflow
        self.assertLessEqual(created[0].peak_bytes, self.BOUND)
        self.assert_queues_empty(created)
        self.assertEqual(capture_threads(), [])
        self.assert_pipes_closed()

    def drain(self, payload: bytes, preseed: int = 0) -> tuple:
        """Run _drain_after_exit on a real pipe fed by a writer thread; return (queue, tail)."""
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        selector = selectors.DefaultSelector()
        selector.register(read_fd, selectors.EVENT_READ)
        pending, tail, cancel_read = backends._ForwardQueue(1), bytearray(), threading.Event()
        for _ in range(preseed):  # chunks already queued or in hand when the worker exited
            pending.put_post_exit(b"q" * READ, cancel_read)

        def push() -> None:
            try:
                rest = payload
                while rest:
                    rest = rest[os.write(write_fd, rest):]
            except OSError:
                pass
            finally:
                os.close(write_fd)

        writer = threading.Thread(target=push, daemon=True)
        writer.start()
        try:
            backends._drain_after_exit(
                read_fd, selector, pending, tail, self.KEEP, CAPTURE_TIMERS["forward_flush_timeout_sec"],
                cancel_read, CAPTURE_TIMERS["poll_interval_sec"])
        finally:
            selector.close()
            os.close(read_fd)  # frees a writer still blocked on the full pipe
            writer.join(timeout=15.0)
        self.assertFalse(writer.is_alive())
        return pending, tail

    def test_real_pipe_drain_after_exit_stays_within_the_byte_cap(self):
        flood = b"d" * (34 * READ)  # more than the cap
        pending, _tail = self.drain(flood)
        self.assertEqual(pending.buffered_bytes(), self.BYTE_CAP)
        pending, _tail = self.drain(flood, preseed=2)  # one queued chunk and one in hand
        self.assertEqual(pending.buffered_bytes(), self.BOUND)

    def test_real_pipe_drain_reads_a_final_marker_inside_the_budget(self):
        payload = b"p" * (self.BYTE_CAP - 4) + b"END\n"
        pending, tail = self.drain(payload)
        self.assertEqual(len(payload), self.BYTE_CAP)
        self.assertEqual(pending.buffered_bytes(), self.BYTE_CAP)
        self.assertTrue(bytes(tail).endswith(b"END\n"))

    def test_r2_launch_captures_and_forwards_every_byte_including_the_final_marker(self):
        payload = b"p" * (self.BYTE_CAP - 4) + b"END\n"
        sink = PipeSink(self)
        created = self.record_queues()
        code = WRITE_ALL + f"put(2, b'p' * {self.BYTE_CAP - 4} + b'END\\n')\n"
        handle = self.run_capture(
            code, forward_stderr=sink.sink, max_capture_bytes=self.KEEP, max_forward_queue_bytes=READ)
        self.assertEqual(handle.exit_code, 0)
        self.assertTrue(handle.stderr.endswith("END\n"))
        self.assertEqual(handle.stderr.encode(), payload[-self.KEEP:])
        self.assertTrue(wait_for(lambda: len(sink.forwarded()) >= len(payload)))
        self.assertEqual(sink.forwarded(), payload)
        self.assertTrue(sink.forwarded().endswith(b"END\n"))
        self.assertLessEqual(created[0].peak_bytes, self.BOUND)
        self.assert_clean()

    def test_flood_line_checker_must_fire_on_corrupted_or_unprefixed_lines(self):
        known = ("noise line", "WORKER-MARKER")
        for label, text in (
            ("corrupted middle line", "ise line\nnoise line\nnoise lXne\nnoise line\n"),
            ("newline-terminated cut line", "ise line\nnoise line\nnoi\n"),
            ("non-prefix cut last line", "ise line\nnoise line\nzzz"),
            ("blank lines in the middle", "ise line\nnoise line\n \n \nnoise line\nx"),
        ):
            with self.subTest(case=label), self.assertRaises(AssertionError):
                assert_flood_lines_real(self, text, known)

    def test_flood_line_checker_permitted_twin_accepts_a_cut_first_or_last_line(self):
        known = ("noise line", "WORKER-MARKER")
        for text in ("ise line\nnoise line\nnoise line\nnoi", "ise line\nnoise line\nWORKER-MARKER\n",
                     "ise line\nnoise line\nnoise line", "cut", ""):
            with self.subTest(text=text):
                assert_flood_lines_real(self, text, known)

    def test_synthetic_post_exit_reads_never_pass_the_byte_cap(self):
        for label, make in (("bytes", lambda: io.BytesIO(b"x" * 400000)),
                            ("text", lambda: io.StringIO("\N{LATIN SMALL LETTER E WITH ACUTE}" * 200000))):
            with self.subTest(stream=label):
                exited, cancel_read = threading.Event(), threading.Event()
                exited.set()
                pending, tail = backends._ForwardQueue(1), bytearray()
                backends._read_synthetic(make(), pending, tail, self.KEEP, exited, cancel_read, 0.05)
                self.assertEqual(pending.buffered_bytes(), self.BYTE_CAP)
                self.assertLessEqual(pending.buffered_bytes(), self.BOUND)
                self.assertLessEqual(len(tail), 2 * self.KEEP)


class UnitContractTests(CaptureTestCase):
    def test_on_launch_runs_once_before_any_read_or_wait(self):
        events: list = []
        sink = PipeSink(self)

        def on_launch(pid):
            events.append(("on_launch", pid, len(live_pipeline_threads())))

        def popen(*args, **kwargs):
            real = self.popen(*args, **kwargs)
            original_wait = real.wait

            def wait(*a, **k):
                events.append("wait")
                return original_wait(*a, **k)
            real.wait = wait
            return real

        handle = SubprocessBackend(popen=popen).launch(
            plan_for(WRITE_ALL + "put(1, b'hi\\n')\n"), task_id="t", wait=True, capture_output=True,
            on_launch=on_launch, forward_stdout=sink.sink)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0][0], "on_launch")
        self.assertEqual(events[0][2], 0)  # no reader or forwarder existed yet
        self.assertEqual(events[0][1], handle.pid)
        self.assertEqual(events[1], "wait")
        self.assertEqual(handle.stdout, "hi\n")

    def test_on_launch_failure_stops_child_closes_pipes_and_reraises(self):
        class Boom(Exception):
            pass

        def on_launch(_pid):
            raise Boom("refused")

        with self.assertRaises(Boom):
            self.backend.launch(plan_for(SLEEPER), task_id="t", wait=True, capture_output=True,
                                on_launch=on_launch)
        process = self.popen.processes[0]
        self.assertIsNotNone(process.poll())
        self.assertTrue(process.stdout.closed and process.stderr.closed)
        self.assertEqual(live_pipeline_threads(), [])

    def test_without_capture_plain_popen_call_is_unchanged(self):
        plan = plan_for("pass")
        for wait, capture in ((True, False), (False, True), (False, False)):
            with self.subTest(wait=wait, capture=capture):
                process = Mock(pid=4321, returncode=0)
                popen = Mock(return_value=process)
                handle = SubprocessBackend(popen=popen).launch(
                    plan, task_id="t", wait=wait, capture_output=capture)
                popen.assert_called_once_with(
                    plan.argv, cwd=plan.cwd, env=plan.env, start_new_session=not wait,
                    stdin=subprocess.DEVNULL)
                self.assertEqual((handle.stdout, handle.stderr), ("", ""))
                self.assertEqual(process.wait.call_count, 1 if wait else 0)

    def test_streamless_process_waits_without_readers(self):
        class Streamless:
            pid, returncode = 77, None

            def wait(self, timeout=None):
                self.returncode = 5
                return 5

        calls = []

        def popen(*args, **kwargs):
            calls.append(kwargs)
            return Streamless()

        sink = PipeSink(self)
        handle = SubprocessBackend(popen=popen).launch(
            plan_for("pass"), task_id="t", wait=True, capture_output=True,
            forward_stdout=sink.sink, forward_stderr=sink.sink)
        self.assertEqual(handle.exit_code, 5)
        self.assertEqual((handle.stdout, handle.stderr), ("", ""))
        self.assertEqual(calls[0]["stdout"], subprocess.PIPE)
        self.assertEqual(live_pipeline_threads(), [])

    def test_synthetic_non_fd_stream_reads_cleanly_to_eof(self):
        class Synthetic:
            pid, returncode = 78, None

            def __init__(self):
                self.stdout, self.stderr = io.BytesIO(b"synthetic out\n"), io.BytesIO(b"synthetic err\n")

            def wait(self, timeout=None):
                self.returncode = 0
                return 0

        holder = []

        def popen(*args, **kwargs):
            holder.append(Synthetic())
            return holder[0]

        with self.assertRaises(io.UnsupportedOperation):
            io.BytesIO().fileno()
        sink = PipeSink(self)
        handle = SubprocessBackend(popen=popen).launch(
            plan_for("pass"), task_id="t", wait=True, capture_output=True, forward_stdout=sink.sink)
        self.assertEqual((handle.stdout, handle.stderr), ("synthetic out\n", "synthetic err\n"))
        self.assertTrue(holder[0].stdout.closed and holder[0].stderr.closed)
        self.assertTrue(wait_for(lambda: sink.forwarded() == b"synthetic out\n"))
        self.assertEqual(live_pipeline_threads(), [])

    def test_shared_sink_forwards_both_streams_cleanly(self):
        sink = PipeSink(self)
        code = WRITE_ALL + "put(1, b'OUT-LINE ' * 50 + b'\\n')\ntime.sleep(0.2)\nput(2, b'ERR-LINE ' * 50 + b'\\n')\n"
        handle = self.run_capture(code, forward_stdout=sink.sink, forward_stderr=sink.sink)
        out, err = b"OUT-LINE " * 50 + b"\n", b"ERR-LINE " * 50 + b"\n"
        self.assertEqual((handle.stdout.encode(), handle.stderr.encode()), (out, err))
        self.assertTrue(wait_for(lambda: sink.forwarded() in (out + err, err + out)))
        self.assert_clean()

    def test_invalid_utf8_decoded_with_replacement_and_trimmed_prefix_dropped(self):
        code = WRITE_ALL + "put(1, b'abc\\xff\\xfedef')\nput(2, 'é'.encode() * 10)\n"
        handle = self.run_capture(code, max_capture_bytes=1000)
        self.assertEqual(handle.stdout, "abc" + REPLACED * 2 + "def")
        trimmed = self.run_capture(code, max_capture_bytes=3)
        self.assertEqual(trimmed.stdout, "def")
        self.assertEqual(trimmed.stderr, REPLACED + "é")  # cut inside a character: replaced, earlier bytes gone
        self.assertNotIn("abc", trimmed.stdout)

    def test_write_chunk_handles_buffer_text_none_closed_and_broken_sinks(self):
        raw = io.BytesIO()
        with_buffer = io.TextIOWrapper(raw, encoding="utf-8")
        _write_chunk(with_buffer, b"\xff raw bytes")
        self.assertEqual(raw.getvalue(), b"\xff raw bytes")

        class TextOnly:
            def __init__(self):
                self.written = []

            def write(self, text):
                self.written.append(text)

            def flush(self):
                pass

        text_only = TextOnly()
        _write_chunk(text_only, b"bad \xff byte")
        self.assertEqual(text_only.written, ["bad " + REPLACED + " byte"])
        no_buffer = TextOnly()
        no_buffer.buffer = None
        _write_chunk(no_buffer, b"x")
        self.assertEqual(no_buffer.written, ["x"])
        _write_chunk(None, b"ignored")
        closed = io.TextIOWrapper(io.BytesIO())
        closed.close()
        _write_chunk(closed, b"after close")

        class Broken:
            def __init__(self, error):
                self.error = error

            def write(self, _text):
                raise self.error

            def flush(self):
                pass

        for error in (BrokenPipeError(), OSError("gone"), ValueError("closed")):
            _write_chunk(Broken(error), b"x")

    def test_write_chunk_writes_a_real_pipe_through_its_descriptor_across_short_writes(self):
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)

        class DescriptorOnly:
            """Any use of the buffered or text write path fails the test."""

            def fileno(self):
                return write_fd

            @property
            def buffer(self):
                raise AssertionError("the buffered writer must not be touched")

            def write(self, _data):
                raise AssertionError("the sink's write must not be called")

        payload = bytes(range(256)) * 4  # below the smallest pipe buffer, so no drainer is needed
        real_write = os.write

        def short_write(fd, data):
            return real_write(fd, data[:100] if fd == write_fd else data)

        with mock.patch.object(backends.os, "write", side_effect=short_write):
            _write_chunk(DescriptorOnly(), payload)
        received = bytearray()
        while len(received) < len(payload):
            received.extend(os.read(read_fd, 65536))
        self.assertEqual(bytes(received), payload)

    def test_write_chunk_never_falls_back_when_the_descriptor_is_broken(self):
        for error in (OSError("gone"), ValueError("closed")):
            sink = Mock(closed=False)
            sink.fileno.side_effect = error
            _write_chunk(sink, b"x")
            sink.buffer.write.assert_not_called()
            sink.write.assert_not_called()

    def test_zero_max_capture_bytes_returns_empty_strings(self):
        sink = PipeSink(self)
        code = WRITE_ALL + "put(1, b'out data\\n')\nput(2, b'err data\\n')\n"
        for keep in (0, -5):
            with self.subTest(keep=keep):
                handle = self.run_capture(code, max_capture_bytes=keep, forward_stdout=sink.sink)
                self.assertEqual((handle.stdout, handle.stderr), ("", ""))
        self.assertTrue(wait_for(lambda: sink.forwarded() == b"out data\n" * 2))

    def test_added_source_carries_no_vendor_names_or_private_labels(self):
        vendors = ("clau" + "de", "co" + "dex", "anthro" + "pic", "open" + "ai", "goo" + "gle", "gem" + "ini",
                   "ag" + "y")
        module_text = inspect.getsource(backends)
        added = [
            inspect.getsource(SubprocessBackend.launch), inspect.getsource(SubprocessBackend._launch_captured),
            module_text[module_text.index("CAPTURE_TIMERS: dict"):module_text.index("class SubprocessBackend")],
            inspect.getsource(BackendHandle),
        ]
        for text in added:
            lowered = text.lower()
            for word in vendors:
                self.assertNotIn(word, lowered)
        import importlib.util as _ilu
        import json as _json
        import tempfile as _tempfile
        spec = _ilu.spec_from_file_location(
            "commit_msg_hygiene", Path(__file__).resolve().parents[1] / "scripts" / "commit_msg_hygiene.py")
        hygiene = _ilu.module_from_spec(spec)
        spec.loader.exec_module(hygiene)
        with _tempfile.TemporaryDirectory() as hygiene_tmp:
            env = {"HOME": hygiene_tmp}
            self.assertIsNone(hygiene.load_hygiene_config(Path(hygiene_tmp) / "absent.json", env))
            config_file = Path(hygiene_tmp) / "synthetic.json"
            config_file.write_text(_json.dumps({"blocked_words": ["acme-corp"], "blocked_regexes": [r"\bpacket-label-\d+\b"]}), encoding="utf-8")
            config = hygiene.load_hygiene_config(config_file, env)
            for subject in added:
                self.assertEqual(hygiene.scan_text(subject, None), [])
                self.assertEqual(hygiene.scan_text(subject, config), [])
                self.assertGreaterEqual(len(hygiene.scan_text(subject + "\nacme-corp\n", config)), 1)
                self.assertGreaterEqual(len(hygiene.scan_text(subject + "\npacket-label-7\n", config)), 1)


if __name__ == "__main__":
    unittest.main()
