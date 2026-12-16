"""`pitloop queue --timeout` reaches the guarded check runner in run_wave_merge_queue."""

import contextlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ocx import dag
from ocx.cli import _parser
from ocx.dag import MergeQueueError, run_wave_merge_queue


def _admit(task_id, sha):
    return True, "timeout fixture candidate"


class QueueCliTimeoutTests(unittest.TestCase):
    BASE = ["queue", "wave/s1", "--repo", "/tmp/repo", "--tasks", "a"]

    def parse(self, *extra):
        return _parser().parse_args([*self.BASE, *extra])

    def test_default_is_180(self):
        self.assertEqual(self.parse().timeout, 180.0)

    def test_timeout_420_parses(self):
        self.assertEqual(self.parse("--timeout", "420").timeout, 420.0)

    def test_non_positive_timeout_is_rejected(self):
        for value in ("0", "-5"):
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    self.parse("--timeout", value)
                self.assertEqual(raised.exception.code, 2)


class QueueTimeoutTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve() / "repo-timeout"
        self.root.mkdir()
        environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        environment.update({
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Test Author", "GIT_AUTHOR_EMAIL": "author@example.invalid",
            "GIT_COMMITTER_NAME": "Test Author", "GIT_COMMITTER_EMAIL": "author@example.invalid",
        })
        self.environment = environment
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git("init", "-b", "main")
        self.git("config", "commit.gpgsign", "false")
        (self.root / ".gitignore").write_text(".claude/worktrees/\n", encoding="utf-8")
        (self.root / "README.md").write_text("repo-timeout\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "Initial commit")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        (self.root / "task-a.txt").write_text("a\n", encoding="utf-8")
        self.git("add", "task-a.txt")
        self.git("commit", "-m", "add task-a")
        self.candidate = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("checkout", "-q", self.base)

    def git(self, *arguments, cwd=None):
        return subprocess.run(
            ["git", "-C", str(cwd or self.root), *arguments], capture_output=True,
            text=True, check=True, env=self.environment,
        )

    def queue(self, check, wave="wave/timeout", **options):
        return run_wave_merge_queue(
            self.root, wave_branch=wave, base_ref=self.base,
            task_candidates=[("task-a", self.candidate, check)],
            admission_fn=_admit, **options,
        )


class RunWaveMergeQueueTimeoutTests(QueueTimeoutTestCase):
    def test_timeout_is_forwarded_to_guarded_check(self):
        calls = []

        def fake_guarded(cmd, cwd, timeout_sec=180.0):
            calls.append((cmd, timeout_sec))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(dag, "_run_guarded_check", fake_guarded):
            report = self.queue("true", check_timeout_sec=420.0)
        self.assertEqual(report.merged_tasks, ("task-a",))
        self.assertEqual(calls, [("true", 420.0)])

    def test_default_timeout_is_180(self):
        calls = []

        def fake_guarded(cmd, cwd, timeout_sec=180.0):
            calls.append(timeout_sec)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(dag, "_run_guarded_check", fake_guarded):
            self.queue("true")
        self.assertEqual(calls, [180.0])

    def test_invalid_timeout_fails_closed_before_any_mutation(self):
        for value in (0, -1, float("nan"), float("inf")):
            with self.subTest(value=value):
                with self.assertRaises(MergeQueueError):
                    self.queue("true", check_timeout_sec=value)
        self.assertFalse((self.root / ".claude" / "worktrees").exists())
        self.assertEqual(self.git("branch", "--list", "wave/*").stdout.strip(), "")

    def test_custom_two_arg_check_runner_stays_compatible(self):
        calls = []

        def runner(cmd, cwd):
            calls.append((cmd, Path(cwd).name))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        report = self.queue("true", check_runner=runner, check_timeout_sec=420.0)
        self.assertEqual(report.merged_tasks, ("task-a",))
        self.assertEqual(calls, [("true", "_queue-wave-timeout")])


class RunWaveMergeQueueRealTimeoutTests(QueueTimeoutTestCase):
    CHECK = "sleep 0.5"

    def test_slow_check_rolls_back_under_short_timeout(self):
        with self.assertRaises(MergeQueueError) as raised:
            self.queue(self.CHECK, check_timeout_sec=0.1)
        self.assertIn("rolled back", str(raised.exception))
        wave_tip = self.git("rev-parse", "wave/timeout").stdout.strip()
        self.assertEqual(wave_tip, self.base)
        queue_wt = self.root / ".claude" / "worktrees" / "_queue-wave-timeout"
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all", cwd=queue_wt).stdout, "")
        self.assertFalse((queue_wt / "task-a.txt").exists())

    def test_slow_check_succeeds_under_long_timeout(self):
        report = self.queue(self.CHECK, wave="wave/timeout-ok", check_timeout_sec=5.0)
        self.assertEqual(report.merged_tasks, ("task-a",))
        self.assertTrue((Path(report.worktree_path) / "task-a.txt").is_file())


if __name__ == "__main__":
    unittest.main()
