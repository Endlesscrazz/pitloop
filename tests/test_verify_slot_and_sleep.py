"""Kernel flock verify slot and the wall-vs-monotonic sleep guard."""

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import uuid
from unittest.mock import patch

import ocx
from ocx.verify_slot import (
    SleepGuardResult, VerifySlotTimeoutError, acquire_verify_slot, evaluate_sleep_drift,
    resolve_sleep_drift_threshold, run_with_verify_slot, verify_slot_lock_path,
)
from ocx.verifier import run_shell_check

SRC_DIR = str(Path(ocx.__file__).resolve().parent.parent)
_HOLDER = textwrap.dedent("""
    import sys, time
    from ocx.verify_slot import acquire_verify_slot
    with acquire_verify_slot(sys.argv[1]):
        print("locked", flush=True)
        time.sleep(120)
""")


def spawn_holder(slot: str) -> subprocess.Popen:
    env = dict(os.environ, PYTHONPATH=SRC_DIR + os.pathsep + os.environ.get("PYTHONPATH", ""))
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, slot], stdout=subprocess.PIPE,
                            text=True, env=env)
    assert proc.stdout is not None
    if proc.stdout.readline().strip() != "locked":
        proc.kill()
        raise AssertionError("holder did not take the slot")
    return proc


class VerifySlotTests(unittest.TestCase):
    def setUp(self):
        self.slot = f"test-slot-{uuid.uuid4().hex}"
        self.holders: list[subprocess.Popen] = []
        self.addCleanup(self.stop_holders)

    def stop_holders(self):
        for proc in self.holders:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            if proc.stdout:
                proc.stdout.close()

    def holder(self):
        proc = spawn_holder(self.slot)
        self.holders.append(proc)
        return proc

    def test_lock_path_is_stable_and_scoped(self):
        path = verify_slot_lock_path(self.slot)
        self.assertEqual(path, verify_slot_lock_path(self.slot))
        self.assertNotEqual(path, verify_slot_lock_path(self.slot + "-other"))
        self.assertTrue(path.name.endswith(".lock"))
        self.assertEqual(len(path.stem), 24)
        self.assertTrue(path.parent.name.startswith("pitloop-verify-slots-"))
        self.assertEqual(path.parent.parent, Path(tempfile.gettempdir()))

    def test_lock_file_is_never_unlinked(self):
        with acquire_verify_slot(self.slot) as path:
            inode = path.stat().st_ino
        self.assertTrue(path.exists())
        with acquire_verify_slot(self.slot) as again:
            self.assertEqual(again.stat().st_ino, inode)

    def test_live_holder_blocks_second_acquirer_until_timeout(self):
        self.holder()
        started = time.monotonic()
        with self.assertRaises(VerifySlotTimeoutError) as caught:
            with acquire_verify_slot(self.slot, timeout_sec=0.4, wait_log_interval_sec=0):
                self.fail("must not acquire while the holder is alive")
        self.assertGreaterEqual(time.monotonic() - started, 0.35)
        self.assertEqual(caught.exception.exit_code, 124)
        self.assertIsInstance(caught.exception, TimeoutError)
        self.assertEqual(run_with_verify_slot(self.slot, [sys.executable, "-c", "pass"],
                                              timeout_sec=0.2), 124)

    def test_sigkill_of_holder_frees_the_slot_immediately(self):
        proc = self.holder()
        with self.assertRaises(VerifySlotTimeoutError):
            with acquire_verify_slot(self.slot, timeout_sec=0.2, wait_log_interval_sec=0):
                pass
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=10)
        started = time.monotonic()
        with acquire_verify_slot(self.slot, timeout_sec=5, wait_log_interval_sec=0):
            pass
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(run_with_verify_slot(self.slot, [sys.executable, "-c", "raise SystemExit(3)"],
                                              timeout_sec=5), 3)

    def test_on_wait_reports_waited_seconds(self):
        self.holder()
        waits: list[float] = []
        with self.assertRaises(VerifySlotTimeoutError):
            with acquire_verify_slot(self.slot, timeout_sec=0.5, poll_interval_sec=0.02,
                                     wait_log_interval_sec=0.1, on_wait=waits.append):
                pass
        self.assertGreaterEqual(len(waits), 2)
        self.assertEqual(waits, sorted(waits))

    def test_default_wait_notice_goes_to_stderr(self):
        self.holder()
        with patch("sys.stderr") as stderr:
            with self.assertRaises(VerifySlotTimeoutError):
                with acquire_verify_slot(self.slot, timeout_sec=0.3, poll_interval_sec=0.02,
                                         wait_log_interval_sec=0.1):
                    pass
        self.assertTrue(stderr.write.called)


class SleepDriftTests(unittest.TestCase):
    def test_small_drift_is_not_interrupted(self):
        result = evaluate_sleep_drift(100.0, 160.0, 5.0, 65.0 - 59.0 + 5.0)
        self.assertIsInstance(result, SleepGuardResult)
        self.assertEqual(result.drift_sec, 54.0)
        self.assertFalse(result.interrupted_by_sleep)
        self.assertEqual(result.threshold_sec, 60.0)

    def test_drift_at_threshold_is_allowed_and_above_is_not(self):
        self.assertFalse(evaluate_sleep_drift(0, 70, 0, 10).interrupted_by_sleep)
        self.assertTrue(evaluate_sleep_drift(0, 70.5, 0, 10).interrupted_by_sleep)

    def test_threshold_override_and_env(self):
        self.assertTrue(evaluate_sleep_drift(0, 20, 0, 10, threshold_sec=5).interrupted_by_sleep)
        with patch.dict(os.environ, {"PITLOOP_SLEEP_DRIFT_SEC": "5"}):
            self.assertEqual(resolve_sleep_drift_threshold(None), 5.0)
            self.assertEqual(resolve_sleep_drift_threshold(9), 9.0)
        with patch.dict(os.environ, {"PITLOOP_SLEEP_DRIFT_SEC": "junk"}):
            self.assertEqual(resolve_sleep_drift_threshold(None), 60.0)


class AcceptanceGuardTests(unittest.TestCase):
    def run_check(self, wall, mono, **extra):
        walls, monos = iter(wall), iter(mono)
        return run_shell_check(
            "acceptance", "true", Path.cwd(), sleep_guard=True,
            wall_clock=lambda: next(walls), mono_clock=lambda: next(monos), **extra,
        )

    def test_drift_within_threshold_passes(self):
        result = self.run_check([1000.0, 1050.0], [10.0, 20.0])
        self.assertTrue(result.passed)
        self.assertEqual(result.exit_code, 0)
        self.assertNotIn("INTERRUPTED_BY_SLEEP", result.summary + result.output_excerpt)

    def test_drift_above_threshold_fails_even_when_command_exits_zero(self):
        result = self.run_check([1000.0, 1300.0], [10.0, 20.0])
        self.assertFalse(result.passed)
        self.assertIn("INTERRUPTED_BY_SLEEP", result.summary)
        self.assertIn("INTERRUPTED_BY_SLEEP", result.output_excerpt)
        self.assertIn('"interrupted_by_sleep": true', result.output_excerpt)
        self.assertNotEqual(result.exit_code, 0)

    def test_threshold_is_injectable(self):
        result = self.run_check([0.0, 30.0], [0.0, 10.0], sleep_drift_threshold_sec=10.0)
        self.assertFalse(result.passed)

    def test_real_command_runs_under_verify_slot(self):
        slot = f"accept-{uuid.uuid4().hex}"
        result = run_shell_check("acceptance", "true", Path.cwd(), verify_slot=slot,
                                 verify_slot_timeout_sec=5)
        self.assertTrue(result.passed)

    def test_busy_slot_times_out_with_124(self):
        slot = f"accept-{uuid.uuid4().hex}"
        proc = spawn_holder(slot)
        self.addCleanup(lambda: (proc.kill(), proc.wait(), proc.stdout.close()))
        result = run_shell_check("acceptance", "true", Path.cwd(), verify_slot=slot,
                                 verify_slot_timeout_sec=0.3)
        self.assertFalse(result.passed)
        self.assertEqual(result.exit_code, 124)

    def test_env_switch_disables_the_slot(self):
        slot = f"accept-{uuid.uuid4().hex}"
        proc = spawn_holder(slot)
        self.addCleanup(lambda: (proc.kill(), proc.wait(), proc.stdout.close()))
        with patch.dict(os.environ, {"OCX_DISABLE_VERIFY_SLOT": "1"}):
            result = run_shell_check("acceptance", "true", Path.cwd(), verify_slot=slot,
                                     verify_slot_timeout_sec=0.3)
        self.assertTrue(result.passed)


if __name__ == "__main__":
    unittest.main()
