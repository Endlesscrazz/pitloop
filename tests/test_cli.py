"""CLI tests with a stub store and synthetic task records."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from ocx import cli
from ocx.schema import HerdrAgent


def state_task(task_id="task-001", project="repo-alpha", state="running", **changes):
    return {
        "task_id": task_id, "project": project, "state": state,
        "executor": "sonnet", "model": "claude-sonnet",
        "worktree": "/work/repo-alpha-worktrees/task-001",
        "herdr_pane_id": "w1:p3", "herdr_agent": "claude", "herdr_state": "working",
        "review_rounds": 0, "last_review_lane": None,
        "last_event_at": "2026-12-01T11:00:00Z", "elapsed_sec": None,
        "summary": "running (sonnet) · 0 reviews", **changes,
    }


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.logs = self.root / "logs"
        self.database = self.root / "ocx.db"
        self.state_path = self.root / "state.json"
        self.environment = patch.dict(os.environ, {
            "OCX_LOGS_DIR": str(self.logs), "OCX_DB_PATH": str(self.database),
            "OCX_STATE_PATH": str(self.state_path),
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

        self.store = Mock()
        self.store.sync_logs.return_value = {"inserted": 1, "parse_errors": 0}
        self.store.get_task_records.return_value = [{
            "project": "repo-alpha", "task_id": "task-001",
            "executor": "sonnet", "model": "claude-sonnet",
            "worktree": "/work/repo-alpha-worktrees/task-001", "tier": 2,
            "latest_dispatch_event": "start", "latest_dispatch_exit_code": None,
            "latest_dispatch_epoch": None, "review_rounds": 0,
            "last_event_at": "2026-12-01T11:00:00Z",
        }]
        self.store.get_stats.return_value = {
            "real_launches": 11, "dryrun_launches": 2, "unique_tasks": 8,
            "by_executor": {"sonnet": 4, "opus": 1, "claude": 1, "haiku": 1, "codex": 2, "gpt": 1, "other": 1},
            "by_project": {"repo-alpha": 11}, "review_launches": 6,
            "review_attests": 4, "review_overrides": 1, "by_reviewer": {"gpt": 6},
            "avg_reviews_per_reviewed_task": 1.5, "completed_dispatches": 7,
            "failed_dispatches": 2, "parse_errors": 1,
        }
        self.open_store = self._patch("ocx.cli._open_store")
        self.open_store.return_value.__enter__.return_value = self.store
        self.agents = self._patch("ocx.cli.list_herdr_agents")
        self.agents.return_value = [HerdrAgent(
            pane_id="w1:p3", agent="claude", agent_status="working",
            cwd="/work/repo-alpha-worktrees/task-001",
        )]
        self.focus = self._patch("ocx.cli.focus_pane")
        self.focus.return_value = (True, "Focused Herdr pane w1:p3.")
        self.sleep = self._patch("ocx.cli.time.sleep")

    def _patch(self, target):
        patcher = patch(target)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def run_cli(self, *arguments):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = cli.main(list(arguments))
        return result, stdout.getvalue(), stderr.getvalue()

    def save_state(self, tasks):
        counts = {"needs_you": 0, "ready_to_merge": 0, "running": 0, "failed": 0}
        for task in tasks:
            counts[task["state"]] += 1
        state = {
            "version": 1, "updated_at": "2026-12-01T12:00:00Z",
            "counts": counts, "tasks": tasks,
        }
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        return state

    def test_accept_is_visible_in_pitloop_help(self):
        output = cli._parser(prog="pitloop").format_help()
        self.assertIn("Accept a task on named checks", output)

    def test_accept_requires_a_named_reason(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli._parser().parse_args(["accept", "candidate"])

    def test_sync_uses_store_defaults_and_publishes_state(self):
        code, output, error = self.run_cli("sync")
        self.assertEqual((code, error), (0, ""))
        self.open_store.assert_called_once_with(self.database)
        self.store.sync_logs.assert_called_once_with(self.logs)
        self.store.get_task_records.assert_called_once_with()
        self.agents.assert_called_once_with()
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["tasks"][0]["herdr_pane_id"], "w1:p3")
        self.assertIn("1 running", output)
        self.assertEqual(len(output.splitlines()), 1)

    def test_sync_json_is_only_the_snapshot(self):
        code, output, error = self.run_cli("sync", "--json")
        self.assertEqual((code, error), (0, ""))
        state = json.loads(output)
        self.assertEqual(state["version"], 1)
        self.assertEqual(state["counts"]["running"], 1)
        self.assertEqual(json.loads(self.state_path.read_text(encoding="utf-8")), state)

    def test_global_paths_before_subcommand(self):
        state_path = self.root / "custom" / "state.json"
        code, output, error = self.run_cli(
            "--logs-dir", str(self.root / "custom-logs"),
            "--db", str(self.root / "custom.db"),
            "--state-out", str(state_path), "sync",
        )
        self.assertEqual((code, error), (0, ""))
        self.open_store.assert_called_once_with(self.root / "custom.db")
        self.store.sync_logs.assert_called_once_with(self.root / "custom-logs")
        self.assertTrue(state_path.exists())

    def test_global_paths_after_subcommand(self):
        state_path = self.root / "custom-state.json"
        code, output, error = self.run_cli(
            "sync", "--db", str(self.root / "custom.db"),
            "--logs-dir", str(self.logs), "--state-out", str(state_path),
        )
        self.assertEqual((code, error), (0, ""))
        self.open_store.assert_called_once_with(self.root / "custom.db")
        self.assertTrue(state_path.exists())

    def test_status_reads_saved_state_without_opening_store(self):
        self.save_state([state_task()])
        code, output, error = self.run_cli("status")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("STATE", output)
        self.assertIn("repo-alpha", output)
        self.assertIn("task-001", output)
        self.open_store.assert_not_called()
        self.agents.assert_not_called()

    def test_status_groups_table_by_state_priority(self):
        self.save_state([
            state_task("task-run", state="running"),
            state_task("task-ready", state="ready_to_merge"),
            state_task("task-failed", state="failed"),
            state_task("task-blocked", state="needs_you"),
        ])
        code, output, error = self.run_cli("status")
        self.assertEqual((code, error), (0, ""))
        lines = output.splitlines()
        self.assertEqual([line.split()[0] for line in lines[1:]], [
            "needs_you", "failed", "ready_to_merge", "running",
        ])
        project_columns = [line.index("repo-alpha") for line in lines[1:]]
        self.assertEqual(len(set(project_columns)), 1)

    def test_status_project_filter_and_json_counts(self):
        self.save_state([
            state_task("task-001", project="repo-alpha", state="running"),
            state_task("task-002", project="repo-beta", state="needs_you"),
        ])
        code, output, error = self.run_cli("status", "--project", "repo-beta", "--json")
        self.assertEqual((code, error), (0, ""))
        state = json.loads(output)
        self.assertEqual([task["project"] for task in state["tasks"]], ["repo-beta"])
        self.assertEqual(state["counts"], {
            "needs_you": 1, "ready_to_merge": 0, "running": 0, "failed": 0,
        })

    def test_status_text_project_filter(self):
        self.save_state([state_task(), state_task("task-002", project="repo-beta")])
        code, output, error = self.run_cli("status", "--project", "repo-beta")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("repo-beta", output)
        self.assertNotIn("repo-alpha", output)

    def test_status_empty_filtered_result(self):
        self.save_state([state_task()])
        code, output, error = self.run_cli("status", "--project", "repo-empty")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(output.strip(), "No active tasks for repo-empty.")

    def test_status_empty_snapshot(self):
        self.save_state([])
        self.assertEqual(self.run_cli("status"), (0, "No active tasks.\n", ""))

    def test_status_missing_state_syncs_once_without_extra_output(self):
        code, output, error = self.run_cli("status", "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["tasks"][0]["task_id"], "task-001")
        self.store.sync_logs.assert_called_once_with(self.logs)

    def test_status_corrupt_state_syncs_once(self):
        self.state_path.write_text("{", encoding="utf-8")
        code, output, error = self.run_cli("status", "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["version"], 1)
        self.store.sync_logs.assert_called_once()

    def test_status_invalid_task_list_has_helpful_error(self):
        self.state_path.write_text('{"tasks": null}', encoding="utf-8")
        code, output, error = self.run_cli("status")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("Run 'ocx sync'", error)

    def test_stats_text_includes_executor_split_and_failures(self):
        code, output, error = self.run_cli("stats")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("11 real, 2 dry-run", output)
        self.assertIn("Claude 7 · GPT 3", output)
        self.assertIn("Reviews/task: 1.50", output)
        self.assertIn("2 failed", output)
        self.store.get_stats.assert_called_once_with(since=None)
        self.store.sync_logs.assert_not_called()
        self.agents.assert_not_called()

    def test_stats_json_and_since_are_forwarded(self):
        code, output, error = self.run_cli("stats", "--since", "2026-11-01", "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output), self.store.get_stats.return_value)
        self.store.get_stats.assert_called_once_with(since="2026-11-01")

    def test_stats_empty_totals(self):
        self.store.get_stats.return_value = {}
        code, output, error = self.run_cli("stats")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("0 real", output)
        self.assertIn("Reviews/task: 0.00", output)

    def test_jump_focuses_saved_pane(self):
        self.save_state([state_task()])
        code, output, error = self.run_cli("jump", "task-001")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("Focused", output)
        self.focus.assert_called_once_with("w1:p3")
        self.open_store.assert_not_called()

    def test_jump_reports_missing_snapshot(self):
        code, output, error = self.run_cli("jump", "task-001")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("Run 'ocx sync'", error)
        self.open_store.assert_not_called()
        self.focus.assert_not_called()

    def test_jump_reports_missing_task(self):
        self.save_state([state_task()])
        code, output, error = self.run_cli("jump", "task-404")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("not found", error)
        self.focus.assert_not_called()

    def test_jump_reports_missing_pane(self):
        self.save_state([state_task(herdr_pane_id=None)])
        code, output, error = self.run_cli("jump", "task-001")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("no live Herdr pane", error)
        self.focus.assert_not_called()

    def test_jump_reports_focus_failure(self):
        self.save_state([state_task()])
        self.focus.return_value = (False, "Herdr focus timed out.")
        self.assertEqual(self.run_cli("jump", "task-001"), (1, "", "Herdr focus timed out.\n"))

    def test_jump_rejects_ambiguous_task_ids(self):
        self.save_state([state_task(), state_task(project="repo-beta")])
        code, output, error = self.run_cli("jump", "task-001")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("multiple projects", error)
        self.focus.assert_not_called()

    def test_watch_runs_exact_iterations_without_final_sleep(self):
        code, output, error = self.run_cli("watch", "--interval", "0.25", "--iterations", "3")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(self.store.sync_logs.call_count, 3)
        self.assertEqual(len(output.splitlines()), 3)
        self.assertEqual(self.sleep.call_count, 2)
        self.sleep.assert_called_with(0.25)

    def test_watch_one_iteration_never_sleeps(self):
        code, output, error = self.run_cli("watch", "--iterations", "1")
        self.assertEqual((code, error), (0, ""))
        self.store.sync_logs.assert_called_once()
        self.sleep.assert_not_called()

    def test_watch_zero_iterations_does_no_work(self):
        self.assertEqual(self.run_cli("watch", "--iterations", "0"), (0, "", ""))
        self.store.sync_logs.assert_not_called()
        self.sleep.assert_not_called()

    def test_watch_uses_default_interval(self):
        code, output, error = self.run_cli("watch", "--iterations", "2")
        self.assertEqual((code, error), (0, ""))
        self.sleep.assert_called_once_with(5.0)

    def test_watch_keyboard_interrupt_during_sleep_exits_cleanly(self):
        self.sleep.side_effect = KeyboardInterrupt()
        code, output, error = self.run_cli("watch")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("Watch stopped.", output)
        self.store.sync_logs.assert_called_once()

    def test_watch_keyboard_interrupt_during_sync_exits_cleanly(self):
        self.agents.side_effect = KeyboardInterrupt()
        code, output, error = self.run_cli("watch")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("Watch stopped.", output)

    def test_store_errors_return_one_with_clear_message(self):
        for error in (OSError("disk unavailable"), sqlite3.DatabaseError("database unavailable")):
            with self.subTest(error=type(error).__name__):
                self.store.sync_logs.side_effect = error
                code, output, message = self.run_cli("sync")
                self.assertEqual((code, output), (1, ""))
                self.assertIn(str(error), message)

    def test_atomic_write_errors_return_one(self):
        with patch("ocx.cli.write_state_atomic", side_effect=OSError("state unavailable")):
            code, output, error = self.run_cli("sync")
        self.assertEqual((code, output), (1, ""))
        self.assertIn("state unavailable", error)

    def test_invalid_arguments_use_argparse_errors(self):
        for arguments in (
            (), ("stats", "--since", "2026-02-30"),
            ("stats", "--since", "20261201"), ("stats", "--since", "2026-1-1"),
            ("watch", "--interval", "0"), ("watch", "--interval", "-1"),
            ("watch", "--interval", "nan"), ("watch", "--interval", "inf"),
            ("watch", "--interval", "bad"), ("watch", "--iterations", "-1"),
            ("watch", "--iterations", "bad"), ("jump",),
        ):
            with self.subTest(arguments=arguments):
                with self.assertRaises(SystemExit) as caught:
                    self.run_cli(*arguments)
                self.assertEqual(caught.exception.code, 2)

    def test_cli_module_import_does_not_require_store(self):
        # Import in a fresh process that rejects every attempted store import.
        script = (
            "import importlib.abc, sys\n"
            "class RejectStore(importlib.abc.MetaPathFinder):\n"
            "    def find_spec(self, fullname, path, target=None):\n"
            "        if fullname == 'ocx.store':\n"
            "            raise ImportError('store is not ready')\n"
            "sys.meta_path.insert(0, RejectStore())\n"
            "from ocx.cli import main\n"
            "try:\n"
            "    main(['--help'])\n"
            "except SystemExit as error:\n"
            "    raise SystemExit(error.code)\n"
        )
        completed = subprocess.run(
            [sys.executable, "-B", "-c", script], capture_output=True, text=True,
            env={**os.environ, "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1])},
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("usage: ocx", completed.stdout)


if __name__ == "__main__":
    unittest.main()
