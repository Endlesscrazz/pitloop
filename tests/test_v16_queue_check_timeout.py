"""Integration-check timeout for `pitloop queue` and the `loop` merge callback.

Both CLI paths resolve one limit with `_resolve_queue_check_timeout_sec`: the `--timeout`
override when given (queue only), else max(180, projects.<name>.verify_timeout_sec).
Every case drives the real CLI, real git, and the real SQLite store. Only the AI critic
is replaced by a deterministic approval, and the unit-level cases spy on the guarded runner.
"""

from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ocx import cli
from ocx.schema import CriticReport
from ocx.state_machine import TaskStateMachine


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


def _approve(task, **kw):
    return CriticReport(
        task.project, task.task_id, kw["round_num"], "codex", "fixture-model",
        kw["base_sha"], kw["head_sha"], "approve", (), (), "fixture approve", 0.1,
        datetime.now(timezone.utc).isoformat(timespec="seconds"),
        attempt_id=kw.get("attempt_id"), contract_fingerprint=kw.get("contract_fingerprint"),
    )


class _RecordingRunner:
    """Stands in for the guarded check runner and records the timeout each call received."""

    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def __call__(self, cmd, cwd, timeout_sec=180.0):
        self.timeouts.append(timeout_sec)
        return subprocess.CompletedProcess(cmd, 0, "", "")


class QueueTimeoutCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = self.root / "demo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.name", "Test")
        _git(self.repo, "config", "user.email", "t@example.com")
        (self.repo / "core.py").write_text("BASE = 1\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init")
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        self.config = self.root / "config.json"
        env = patch.dict(os.environ, {
            "OCX_CONFIG_PATH": str(self.config),
            "OCX_DIAGNOSTICS_PATH": str(self.root / "diag.jsonl"),
            "OCX_DISABLE_PLANNER_NOTIFY": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        for name in ("HERDR_PANE_ID", "HERDR_SESSION", "OCX_PLANNER_PANE", "OCX_PLANNER_SESSION", "OCX_ATTEMPT_ID"):
            if name in os.environ:
                scrub = patch.dict(os.environ)
                scrub.start()
                self.addCleanup(scrub.stop)
                os.environ.pop(name, None)
        telemetry = patch.object(cli, "_auto_sync_tokens", return_value=None)
        telemetry.start()
        self.addCleanup(telemetry.stop)

    def configure(self, **project_settings: object) -> None:
        self.config.write_text(json.dumps({"projects": {"demo": project_settings}}), encoding="utf-8")

    def cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", str(self.db), "--state-out", str(self.state), *argv])
        return code, out.getvalue(), err.getvalue()

    def machine(self) -> TaskStateMachine:
        return TaskStateMachine(self.db, self.state)

    def ref(self, name: str) -> str | None:
        out = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"],
            capture_output=True, text=True,
        )
        return out.stdout.strip() or None

    def ready_task(self, task_id: str, acceptance: str = "true") -> tuple[Path, str]:
        code, out, err = self.cli(
            "cut", task_id, "--repo", str(self.repo), "--tier", "2", "--goal", task_id,
            "--acceptance", acceptance, "--json",
        )
        self.assertEqual(code, 0, err)
        wt = Path(json.loads(out)["task"]["worktree"])
        self.assertEqual(self.cli("event", task_id, "running")[0], 0)
        (wt / f"{task_id}.py").write_text("X = 1\n", encoding="utf-8")
        _git(wt, "add", f"{task_id}.py")
        _git(wt, "commit", "-q", "-m", f"change {task_id}")
        head = _git(wt, "rev-parse", "HEAD")
        code, _, err = self.cli("verify", task_id, "--json")
        self.assertEqual(code, 0, err)
        with patch.object(cli, "run_critic_review", side_effect=_approve):
            code, out, err = self.cli("review", task_id, "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["task"]["state"], "ready_to_merge")
        return wt, head

    def queue(self, wave: str, *tasks: str, extra: tuple[str, ...] = ()) -> tuple[int, str, str]:
        return self.cli("queue", wave, "--repo", str(self.repo), "--tasks", ",".join(tasks), "--json", *extra)

    def queue_timeouts(self, *extra: str, task_id: str = "t1") -> list[float]:
        self.ready_task(task_id)
        runner = _RecordingRunner()
        with patch.object(cli, "_run_guarded_check", runner):
            code, _, err = self.queue("wave/w1", task_id, extra=extra)
        self.assertEqual(code, 0, err)
        return runner.timeouts

    def loop_timeouts(self, task_id: str = "t1") -> list[float]:
        wt, _ = self.ready_task(task_id)
        envelope = SimpleNamespace(
            repo_root=str(self.repo), project=self.repo.name, wave_branch="wave/loop",
            base_sha=_git(self.repo, "rev-parse", "main"), hook_set_hash="hooks-v1", isolation="auto",
            goal_id="g1", wall_clock_sec=600.0, worker_watchdog_sec=0.0,
        )
        arguments = argparse.Namespace(config_path=self.config, db=self.db, state_out=self.state)
        spec = SimpleNamespace(task_id=task_id, tier=2, executor="claude", goal=task_id, allowed_paths=(),
                               acceptance_cmd="true", depends_on=())
        runner = _RecordingRunner()
        with self.machine() as machine:
            callbacks = cli._build_loop_callbacks(machine, envelope, arguments)
            verified = callbacks["verify_fn"](spec)
            self.assertTrue(verified["passed"], verified)
            with patch.object(cli, "run_critic_review", side_effect=_approve):
                critic = callbacks["critic_fn"](spec, 1, candidate=verified)
            self.assertEqual(critic["verdict"], "approve", critic)
            with patch.object(cli, "_run_guarded_check", runner):
                ok, message = callbacks["merge_fn"](spec, "wave/loop", candidate=verified)
        self.assertTrue(ok, message)
        return runner.timeouts


class ParserTests(unittest.TestCase):
    BASE = ["queue", "wave/s1", "--repo", "/tmp/repo", "--tasks", "a"]

    def parse(self, *extra: str) -> argparse.Namespace:
        return cli._parser().parse_args([*self.BASE, *extra])

    def test_timeout_defaults_to_none_so_config_decides(self) -> None:
        self.assertIsNone(self.parse().timeout)

    def test_timeout_420_parses(self) -> None:
        self.assertEqual(self.parse("--timeout", "420").timeout, 420.0)

    def test_non_positive_timeout_is_rejected_by_argparse(self) -> None:
        for value in ("0", "-5"):
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    self.parse("--timeout", value)
                self.assertEqual(raised.exception.code, 2)


class ResolverTests(unittest.TestCase):
    def test_override_wins_and_takes_max_across_tasks(self) -> None:
        cfg = SimpleNamespace()
        rows = [SimpleNamespace(verify=120.0), SimpleNamespace(verify=900.0)]
        with patch.object(cli, "build_gate_execution_plan",
                          side_effect=lambda _cfg, task: SimpleNamespace(verify_timeout_sec=task.verify)):
            self.assertEqual(cli._resolve_queue_check_timeout_sec(cfg, rows), 900.0)
            self.assertEqual(cli._resolve_queue_check_timeout_sec(cfg, rows, timeout_override=7), 7.0)
            self.assertEqual(cli._resolve_queue_check_timeout_sec(cfg, []), 180.0)


class QueuePathTests(QueueTimeoutCase):
    def test_configured_value_above_180_reaches_the_guarded_check(self) -> None:
        self.configure(verify_timeout_sec=360)
        self.assertEqual(self.queue_timeouts(), [360.0])

    def test_unset_config_gives_180(self) -> None:
        self.assertEqual(self.queue_timeouts(), [180.0])

    def test_configured_value_below_180_still_gives_180(self) -> None:
        self.configure(verify_timeout_sec=120)
        self.assertEqual(self.queue_timeouts(), [180.0])

    def test_flag_beats_config_when_higher_than_config(self) -> None:
        self.configure(verify_timeout_sec=360)
        self.assertEqual(self.queue_timeouts("--timeout", "900"), [900.0])

    def test_flag_beats_config_when_lower_than_config(self) -> None:
        self.configure(verify_timeout_sec=360)
        self.assertEqual(self.queue_timeouts("--timeout", "30"), [30.0])

    def test_invalid_flag_is_rejected_before_any_work(self) -> None:
        for value in ("0", "-5"):
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    self.queue("wave/w1", "t1", extra=("--timeout", value))
                self.assertEqual(raised.exception.code, 2)
        self.assertIsNone(self.ref("wave/w1"))


class LoopMergePathTests(QueueTimeoutCase):
    def test_configured_value_above_180_reaches_the_guarded_check(self) -> None:
        self.configure(verify_timeout_sec=360)
        self.assertEqual(self.loop_timeouts(), [360.0])

    def test_unset_config_gives_180(self) -> None:
        self.assertEqual(self.loop_timeouts(), [180.0])

    def test_configured_value_below_180_still_gives_180(self) -> None:
        self.configure(verify_timeout_sec=120)
        self.assertEqual(self.loop_timeouts(), [180.0])


class RealSlowCheckTests(QueueTimeoutCase):
    SLOW = "sleep 0.8"

    def test_short_flag_rolls_back_cleanly(self) -> None:
        self.ready_task("t1", acceptance=self.SLOW)
        base = _git(self.repo, "rev-parse", "main")
        code, _, err = self.queue("wave/slow", "t1", extra=("--timeout", "0.2"))
        self.assertEqual(code, 1, err)
        self.assertIn("rolled back", err)
        self.assertEqual(self.ref("wave/slow"), base)
        queue_wt = self.repo / ".claude" / "worktrees" / "_queue-wave-slow"
        self.assertEqual(_git(queue_wt, "status", "--porcelain", "--untracked-files=all"), "")
        self.assertFalse((queue_wt / "t1.py").exists())

    def test_long_flag_merges_cleanly(self) -> None:
        _, head = self.ready_task("t1", acceptance=self.SLOW)
        code, out, err = self.queue("wave/slow", "t1", extra=("--timeout", "5.0"))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["merged_tasks"], ["t1"])
        self.assertEqual(
            subprocess.run(["git", "-C", str(self.repo), "merge-base", "--is-ancestor", head, "wave/slow"]).returncode, 0,
        )


if __name__ == "__main__":
    unittest.main()
