"""Plan 5 unified Pitloop CLI, de-personalization, process helper, and SQLite concurrency tests."""

from __future__ import annotations

import concurrent.futures
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import pitloop
import pitloop.cli
from ocx import autofix, process_utils
from ocx.backends import BackendError, ExecutorPoolBackend
from ocx.herdr import default_pool_tab, inspect_executor_pool, resolve_pool_tab
from ocx.schema import LaunchPlan, TaskContract
from ocx.state_machine import TaskStateMachine
from tests._pitloop_shim import install_pitloop_shim_for_module


def setUpModule() -> None:
    # CI has no installed `pitloop`; the launcher resolver needs a resolvable name (test-only shim).
    install_pitloop_shim_for_module()

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")


def _hermetic_env(tmp_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC_DIR + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["XDG_DATA_HOME"] = str(tmp_dir / "xdg-data")
    env["XDG_CONFIG_HOME"] = str(tmp_dir / "xdg-config")
    env["OCX_DB_PATH"] = str(tmp_dir / "ocx.db")
    env["OCX_STATE_PATH"] = str(tmp_dir / "state.json")
    env["OCX_DIAGNOSTICS_PATH"] = str(tmp_dir / "diagnostics.jsonl")
    env["OCX_MODELS_PATH"] = str(tmp_dir / "models.toml")
    if extra:
        env.update(extra)
    return env


class Plan5PitloopCliTests(unittest.TestCase):
    def test_pitloop_package_exports_main_and_version(self) -> None:
        self.assertTrue(callable(pitloop.main))
        self.assertTrue(callable(pitloop.cli.main))
        self.assertIsInstance(pitloop.__version__, str)
        self.assertTrue(pitloop.__version__)

    def test_python_m_pitloop_and_pitloop_cli_help(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _hermetic_env(Path(td))
            for mod in ("pitloop", "pitloop.cli"):
                res = subprocess.run(
                    [sys.executable, "-m", mod, "--help"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=15,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                for cmd_name in ("models", "skill-match", "delegate-run", "goal", "profile", "route", "pool"):
                    self.assertIn(cmd_name, res.stdout)
                self.assertNotIn("5-executor-sessions", res.stdout)
                self.assertNotIn("6-executor-sessions", res.stdout)

    def test_pitloop_unified_subcommands_end_to_end_hermetic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "demo-repo"
            repo.mkdir()
            env = _hermetic_env(tmp)
            db_path = tmp / "ocx.db"
            state_path = tmp / "state.json"

            # 1. models --json
            r_models = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "models", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_models.returncode, 0, msg=r_models.stderr)
            models_payload = json.loads(r_models.stdout)
            self.assertIn("harnesses", models_payload)

            # 2. goal create + list
            r_goal = subprocess.run(
                [
                    sys.executable, "-m", "pitloop.cli",
                    "--db", str(db_path), "--state-out", str(state_path),
                    "goal", "create", "g-plan5", "--title", "Ship Pitloop unified",
                    "--planned", "3", "--json",
                ],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_goal.returncode, 0, msg=r_goal.stderr)
            goal_data = json.loads(r_goal.stdout)
            self.assertEqual(goal_data["goal_id"], "g-plan5")

            # 3. skill-match --json against isolated empty home
            fake_home = tmp / "home"
            fake_home.mkdir()
            r_skill = subprocess.run(
                [
                    sys.executable, "-m", "pitloop.cli",
                    "skill-match", "--task", "write unit tests",
                    "--cwd", str(repo), "--global-skills", str(fake_home / ".agents" / "skills"),
                    "--json",
                ],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_skill.returncode, 0, msg=r_skill.stderr)
            skill_data = json.loads(r_skill.stdout)
            self.assertIn("matches", skill_data)

            # 4. profile status --home <tmp> --json
            r_prof = subprocess.run(
                [
                    sys.executable, "-m", "pitloop.cli",
                    "profile", "status", "--home", str(fake_home), "--json",
                ],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_prof.returncode, 0, msg=r_prof.stderr)
            prof_data = json.loads(r_prof.stdout)
            self.assertFalse(prof_data["installed"])

            # 5. delegate-run --dry-run --json
            r_del = subprocess.run(
                [
                    sys.executable, "-m", "pitloop.cli",
                    "--db", str(db_path), "--state-out", str(state_path),
                    "delegate-run", "--class", "bulk-read",
                    "--prompt", "Summarize README", "--dry-run", "--json",
                ],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_del.returncode, 0, msg=r_del.stderr)
            del_data = json.loads(r_del.stdout)
            self.assertTrue(del_data["dry_run"])

            # Verify hermeticity: state.json and ocx.db were written inside tmp
            self.assertTrue(db_path.is_file())
            self.assertTrue(state_path.is_file())


class Plan5DePersonalizationTests(unittest.TestCase):
    def test_default_pool_tab_precedence(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(default_pool_tab(), "executor-sessions")
        with mock.patch.dict(os.environ, {"OCX_POOL_TAB": "workers-a"}, clear=True):
            self.assertEqual(default_pool_tab(), "workers-a")
        with mock.patch.dict(
            os.environ,
            {"OCX_POOL_TAB": "workers-a", "PITLOOP_POOL_TAB": "pitloop-workers"},
            clear=True,
        ):
            self.assertEqual(default_pool_tab(), "pitloop-workers")
            self.assertEqual(resolve_pool_tab("   "), "pitloop-workers")
            self.assertEqual(resolve_pool_tab(""), "pitloop-workers")

    def test_blank_pool_tab_never_matches_unrelated_tabs(self) -> None:
        def _fake_herdr(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd == ["herdr", "session", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="name status\nmain running\n", stderr="")
            if cmd[-2:] == ["tab", "list"]:
                payload = {"result": {"tabs": [
                    {"tab_id": "w1:t1", "label": "1-planner"},
                    {"tab_id": "w1:t2", "label": "workers-pool"},
                ]}}
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
            if cmd[-2:] == ["pane", "list"]:
                payload = {"result": {"panes": [
                    {"tab_id": "w1:t1", "pane_id": "w1:p1", "agent": None},
                    {"tab_id": "w1:t2", "pane_id": "w1:p2", "agent": None},
                ]}}
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="$ ", stderr="")

        with mock.patch.dict(os.environ, {"PITLOOP_POOL_TAB": "workers-pool"}, clear=True):
            slots = inspect_executor_pool(tab_substr="   ", runner=_fake_herdr)
            self.assertEqual([s["pane_id"] for s in slots], ["w1:p2"])
            backend = ExecutorPoolBackend(tab_substr="   ", runner=_fake_herdr)
            self.assertEqual(backend.tab_substr, "workers-pool")

    def test_executor_pool_backend_error_is_generic(self) -> None:
        def _empty_runner(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.dict(os.environ, {"PITLOOP_POOL_TAB": "custom-workers"}, clear=False):
            backend = ExecutorPoolBackend(runner=_empty_runner)
            self.assertEqual(backend.tab_substr, "custom-workers")
            plan = LaunchPlan(
                executor="claude",
                model="claude-sonnet-4-6",
                argv=("claude",),
                env={},
                cwd="/tmp",
            )
            with self.assertRaises(BackendError) as ctx:
                backend.launch(plan, task_id="t-1")
            msg = str(ctx.exception)
            self.assertIn("custom-workers", msg)
            self.assertIn("PITLOOP_POOL_TAB", msg)
            self.assertNotIn("5-executor-sessions", msg)
            self.assertNotIn("6-executor-sessions", msg)

    def test_cli_help_has_no_hardcoded_numbered_tabs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _hermetic_env(Path(td))
            for sub in ("run", "pool"):
                res = subprocess.run(
                    [sys.executable, "-m", "pitloop.cli", sub, "--help"],
                    capture_output=True, text=True, env=env, timeout=15,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                self.assertNotIn("5-executor-sessions", res.stdout)
                self.assertNotIn("6-executor-sessions", res.stdout)
                self.assertIn("PITLOOP_POOL_TAB", res.stdout)


class Plan5ProcessUtilsTests(unittest.TestCase):
    def test_terminate_process_group_stops_spawned_child(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            **process_utils.popen_group_kwargs(),
        )
        try:
            self.assertTrue(process_utils.process_group_alive(proc.pid))
            process_utils.terminate_process_group(proc, grace_sec=0.3)
            self.assertIsNotNone(proc.poll())
            self.assertFalse(process_utils.process_group_alive(proc.pid))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

    def test_autofix_reexports_process_group_symbols(self) -> None:
        self.assertIs(autofix._pgid_alive, process_utils.process_group_alive)
        self.assertIs(autofix.terminate_process_group, process_utils.terminate_process_group)

    def test_signal_process_group_guards_nonpositive_pid_and_falls_back_on_lookup_error(self) -> None:
        with mock.patch("os.kill") as kill_mock:
            killpg_patch = mock.patch("os.killpg") if hasattr(os, "killpg") else mock.nullcontext()
            with killpg_patch as killpg_mock:
                process_utils.signal_process_group(0, 15)
                process_utils.signal_process_group(-1, 9)
                kill_mock.assert_not_called()
                if killpg_mock is not None:
                    killpg_mock.assert_not_called()

        if hasattr(os, "killpg"):
            live_proc = mock.MagicMock()
            live_proc.poll.return_value = None
            with mock.patch("os.killpg", side_effect=ProcessLookupError()):
                process_utils.signal_process_group(99999, 15, proc=live_proc, force=False)
                live_proc.terminate.assert_called_once()

    def test_windows_fallback_when_killpg_missing(self) -> None:
        fake_proc = mock.MagicMock()
        with mock.patch("ocx.process_utils.hasattr", side_effect=lambda obj, name: False if name == "killpg" else hasattr(obj, name)):
            kwargs = process_utils.popen_group_kwargs()
            self.assertNotIn("start_new_session", kwargs)
            process_utils.signal_process_group(12345, 15, proc=fake_proc, force=False)
            fake_proc.terminate.assert_called_once()
            process_utils.signal_process_group(12345, 9, proc=fake_proc, force=True)
            fake_proc.kill.assert_called_once()


class Plan5SqliteConcurrencyTests(unittest.TestCase):
    def test_concurrent_writers_no_database_locked_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "concurrent.db"
            state_path = tmp / "state.json"

            # Verify PRAGMAs on initial connection
            with TaskStateMachine(db_path, state_path) as init_machine:
                mode = init_machine.connection.execute("PRAGMA journal_mode").fetchone()[0]
                busy = init_machine.connection.execute("PRAGMA busy_timeout").fetchone()[0]
                self.assertEqual(str(mode).lower(), "wal")
                self.assertGreaterEqual(int(busy), 5000)
                init_machine.create_goal("g-stress", "Concurrent goal", planned_sessions=24)

            num_workers = 8
            tasks_per_worker = 3
            barrier = threading.Barrier(num_workers)
            errors: list[BaseException] = []

            def _worker(worker_idx: int) -> list[str]:
                created: list[str] = []
                barrier.wait(timeout=10.0)
                with TaskStateMachine(db_path, state_path) as machine:
                    for item_idx in range(tasks_per_worker):
                        tid = f"w{worker_idx}-t{item_idx}"
                        contract = TaskContract(
                            task_id=tid,
                            project="stress-proj",
                            repo_root=str(tmp),
                            goal=f"Concurrent task {tid}",
                            base_ref="main",
                            branch=f"ocx/{tid}",
                            worktree=str(tmp / "wt" / tid),
                            tier=2,
                            executor="claude",
                            model="claude-sonnet-4-6",
                        )
                        machine.create_task(contract)
                        machine.update_task_routing(
                            "stress-proj", tid, domain="backend", complexity_score=4, profile="standard", effort="medium"
                        )
                        machine.link_task_to_goal("g-stress", "stress-proj", tid)
                        machine.transition_task("stress-proj", tid, "running", source="stress:run")
                        machine.transition_task("stress-proj", tid, "verifying", source="stress:verify")
                        machine.transition_task("stress-proj", tid, "ready_to_merge", source="stress:pass")
                        created.append(tid)
                return created

            with concurrent.futures.ThreadPoolExecutor(max_workers=num_workers) as pool:
                futures = [pool.submit(_worker, idx) for idx in range(num_workers)]
                for fut in concurrent.futures.as_completed(futures):
                    try:
                        fut.result()
                    except BaseException as exc:  # pragma: no cover - asserted empty below
                        errors.append(exc)

            self.assertEqual(errors, [], msg=f"Concurrent writer errors: {errors!r}")

            with TaskStateMachine(db_path, state_path) as verify_machine:
                tasks = verify_machine.list_tasks(include_archived=False)
                self.assertEqual(len(tasks), num_workers * tasks_per_worker)
                self.assertTrue(all(t.state == "ready_to_merge" for t in tasks))
                goals = verify_machine.list_goals()
                self.assertEqual(len(goals), 1)
                self.assertEqual(goals[0].ready, num_workers * tasks_per_worker)

            # state.json must be intact valid JSON after concurrent atomic replaces
            snapshot = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["counts"]["ready_to_merge"], num_workers * tasks_per_worker)
            self.assertEqual(len(snapshot["goals"]), 1)

    def test_reopen_active_task_does_not_nest_transaction_and_publishes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "reopen.db"
            state_path = tmp / "state.json"
            with TaskStateMachine(db_path, state_path) as machine:
                contract = TaskContract(
                    task_id="t-active",
                    project="demo",
                    repo_root=str(tmp),
                    goal="Active task",
                    base_ref="main",
                    branch="ocx/t-active",
                    worktree=str(tmp / "wt" / "t-active"),
                    tier=2,
                    executor="claude",
                    model="claude-sonnet-4-6",
                )
                machine.create_task(contract)
                machine.transition_task("demo", "t-active", "running", source="run:test")
                updated = machine.reopen_task(
                    "demo", "t-active", to_state="ready_to_merge", source="reopen:test", reason="ready now", publish=True,
                )
                self.assertEqual(updated.state, "ready_to_merge")
            snapshot = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["counts"]["ready_to_merge"], 1)


if __name__ == "__main__":
    unittest.main()
