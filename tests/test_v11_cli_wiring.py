"""Behavioral tests for v1.1 CLI wiring, hook parity fixes, and the S4 delta record."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from ocx.cli import main
from ocx.schema import SQLITE_DDL
from ocx.universal_hook import detect_harness_from_payload, handle_universal_hook
from ocx.universal_setup import setup_harnesses

REPO_ROOT = Path(__file__).resolve().parents[1]


def run_cli(argv, stdin_text=""):
    out, err = io.StringIO(), io.StringIO()
    stdin = io.StringIO(stdin_text)
    stdin.isatty = lambda: False  # type: ignore[method-assign]
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), patch("sys.stdin", stdin):
        try:
            code = main(argv)
        except SystemExit as exc:  # argparse errors
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


def init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "initial"],
        check=True,
    )


class DoctorWorkspaceCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        init_repo(self.repo)
        self.home = self.root / "home"
        self.home.mkdir()

    def lock(self, name, age):
        path = self.repo / ".git" / name
        path.write_text("lock")
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def doctor(self, *flags):
        with patch("ocx.doctor.shutil.which", return_value=None):  # age-only lock check
            return run_cli(["doctor", *flags, "--repo", str(self.repo), "--home-dir", str(self.home),
                            "--no-hook-repair", "--json"])

    def test_check_workspace_reports_stale_lock_without_deleting(self):
        lock = self.lock("index.lock", 900)
        code, out, _ = self.doctor("--check-workspace")
        report = json.loads(out)
        self.assertEqual(code, 1)
        self.assertTrue(report["dry_run"])
        self.assertTrue(lock.exists())
        self.assertEqual([a["status"] for a in report["actions"] if a["kind"] == "stale_index_lock"],
                         ["would_remove"])

    def test_fix_removes_stale_lock_and_keeps_fresh_lock(self):
        stale = self.lock("index.lock", 900)
        fresh = self.lock("fresh.lock", 1)
        # Only index.lock is audited; make the fresh case a second worktree lock.
        stale.unlink()
        wt = self.root / "wt"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "wt", str(wt)], check=True)
        fresh.unlink()
        stale = self.lock("index.lock", 900)
        admin = self.repo / ".git" / "worktrees" / "wt" / "index.lock"
        admin.write_text("lock")
        code, out, _ = self.doctor("--fix")
        report = json.loads(out)
        self.assertFalse(report["dry_run"])
        self.assertFalse(stale.exists())
        self.assertTrue(admin.exists())
        statuses = sorted(a["status"] for a in report["actions"] if a["kind"] == "stale_index_lock")
        self.assertEqual(statuses, ["removed", "skipped_fresh"])
        self.assertEqual(code, 1)  # a skipped fresh lock keeps the workspace unhealthy

    def test_fix_exits_zero_when_all_repaired(self):
        stale = self.lock("index.lock", 900)
        code, out, _ = self.doctor("--fix")
        self.assertEqual(code, 0)
        self.assertFalse(stale.exists())
        self.assertTrue(json.loads(out)["healthy"])


class LoopStartFailoverCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        init_repo(self.repo)
        self.goal = self.root / "goal.toml"
        self.goal.write_text(
            'goal_id = "g1"\n'
            'wave_branch = "wave/g1"\n'
            f'repo_root = "{self.repo}"\n'
            "\n[[tasks]]\n"
            'task_id = "t1"\n'
            'goal = "Do work"\n'
            'allowed_paths = ["src/a.py"]\n'
            'acceptance_cmd = "pytest"\n',
            encoding="utf-8",
        )
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"

    def start(self, *extra):
        return run_cli(["loop", "start", "--goal", str(self.goal), "--spend", "10", *extra,
                        "--dry-run", "--json", "--db", str(self.db), "--state-out", str(self.state)])

    def test_failover_and_watchdog_flags_reach_envelope(self):
        code, out, err = self.start("--failover", "codex,gemini", "--watchdog-sec", "90")
        self.assertEqual(code, 0, err + out)
        payload = json.loads(out)
        self.assertEqual(payload["failover_executors"], ["codex", "gemini"])
        self.assertEqual(payload["worker_watchdog_sec"], 90.0)

    def test_defaults_report_empty_failover(self):
        code, out, err = self.start()
        self.assertEqual(code, 0, err + out)
        payload = json.loads(out)
        self.assertEqual(payload["failover_executors"], [])
        self.assertEqual(payload["worker_watchdog_sec"], 0.0)

    def test_negative_watchdog_is_rejected(self):
        code, out, _ = self.start("--watchdog-sec", "-5")
        self.assertNotEqual(code, 0)
        self.assertNotIn('"validated": true', out)


class LoopStartExecuteCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        init_repo(self.repo)
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.git("config", "commit.gpgsign", "false")
        self.goal = self.root / "goal.toml"
        self.goal.write_text(
            'goal_id = "test-exec"\n'
            'wave_branch = "wave/test-exec"\n'
            f'repo_root = "{self.repo}"\n'
            "\n[[tasks]]\n"
            'task_id = "t1"\n'
            'goal = "Create src/a.py"\n'
            'tier = 1\n'
            'executor = "claude"\n'
            'allowed_paths = ["src/a.py"]\n'
            'acceptance_cmd = "test -f src/a.py"\n',
            encoding="utf-8",
        )
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True,
        ).stdout.strip()

    def start(self, *extra):
        return run_cli(["loop", "start", "--goal", str(self.goal), "--spend", "5", *extra,
                        "--json", "--db", str(self.db), "--state-out", str(self.state)])

    def test_dry_run_and_execute_are_mutually_exclusive(self):
        code, out, _ = self.start("--dry-run", "--execute")
        self.assertNotEqual(code, 0)
        self.assertNotIn('"validated": true', out)
        self.assertFalse(self.db.exists())

    def test_execute_runs_worker_verify_and_merges_onto_wave_branch(self):
        import ocx.cli as cli_module

        main_branch = self.git("rev-parse", "--abbrev-ref", "HEAD")
        main_before = self.git("rev-parse", main_branch)
        launched = []

        class CommittingBackend:
            def __init__(self, *args, **kwargs):
                pass

            def launch(self, plan, *, task_id, wait=False):
                launched.append((task_id, plan.cwd, wait))
                work = Path(plan.cwd)
                (work / "src").mkdir(exist_ok=True)
                (work / "src" / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
                for args in (("add", "src/a.py"), ("commit", "-q", "-m", "add a.py")):
                    subprocess.run(
                        ["git", "-C", str(work), "-c", "user.name=Test",
                         "-c", "user.email=test@example.invalid", *args],
                        check=True, capture_output=True,
                    )
                return type("Handle", (), {"exit_code": 0})()

        with patch.object(cli_module, "SubprocessBackend", CommittingBackend), \
                patch.object(cli_module, "ensure_claude_worktree_trusted"), \
                patch.object(cli_module, "run_unattended_loop", wraps=cli_module.run_unattended_loop) as loop_spy:
            code, out, err = self.start("--execute")
        self.assertEqual(code, 0, err + out)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["merged_tasks"], ["t1"])
        self.assertEqual(payload["parked_tasks"], {})
        loop_spy.assert_called_once()
        self.assertEqual(
            sorted(loop_spy.call_args.kwargs), ["critic_fn", "merge_fn", "verify_fn", "worker_fn"],
        )
        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0][0], "t1")
        self.assertTrue(launched[0][2], "worker must run synchronously (wait=True)")
        self.assertEqual(self.git("show", "wave/test-exec:src/a.py"), "VALUE = 1")
        self.assertEqual(self.git("rev-parse", main_branch), main_before, "main must stay untouched")

    def test_execute_parks_task_when_worker_makes_no_commit(self):
        import ocx.cli as cli_module

        class IdleBackend:
            def __init__(self, *args, **kwargs):
                pass

            def launch(self, plan, *, task_id, wait=False):
                return type("Handle", (), {"exit_code": 0})()

        with patch.object(cli_module, "SubprocessBackend", IdleBackend), \
                patch.object(cli_module, "ensure_claude_worktree_trusted"):
            code, out, err = self.start("--execute")
        # Exit code follows the loop status ("completed"), not whether every task merged.
        self.assertEqual(code, 0, err + out)
        payload = json.loads(out)
        self.assertEqual(payload["merged_tasks"], [])
        self.assertIn("t1", payload["parked_tasks"])
        self.assertRegex(
            payload["parked_tasks"]["t1"], r"same_error|no_progress|fix_rounds_cap:verification_failed",
        )
        self.assertEqual(self.git("branch", "--list", "wave/test-exec"), "")


class CodexExecCommandTests(unittest.TestCase):
    def test_exec_command_detected_as_codex(self):
        payload = {"tool_name": "exec_command", "tool_input": {"cmd": "git status"}}
        self.assertEqual(detect_harness_from_payload(payload), "codex")

    def test_exec_command_cat_of_large_file_is_blocked_unmocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            database = root / "ocx.db"
            with contextlib.closing(sqlite3.connect(database)) as connection:
                connection.executescript(SQLITE_DDL)
            big_file = root / "large_file.py"
            big_file.write_text("".join(f"x_{i} = {i}\n" for i in range(450)))
            payload = {"tool_name": "exec_command", "tool_input": {"cmd": f"cat {big_file}"}}
            harness, result = handle_universal_hook(
                "pre-tool", payload, cwd=root, env={}, db_path=database)
            self.assertEqual(harness, "codex")
            self.assertEqual(result["decision"], "block")
            self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
            small_file = root / "small.py"
            small_file.write_text("x = 1\n")
            allowed_payload = {"tool_name": "exec_command", "tool_input": {"cmd": f"cat {small_file}"}}
            _, allowed = handle_universal_hook(
                "pre-tool", allowed_payload, cwd=root, env={}, db_path=database)
            self.assertNotEqual(allowed.get("decision"), "block")

    def test_unified_codex_matcher_includes_exec_command(self):
        for unified in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                dry = setup_harnesses(home_dir=home, harnesses=["codex"], with_mcp=False,
                                      unified=unified, apply=False)
                self.assertTrue(dry["dry_run"])
                self.assertFalse((home / ".codex/hooks.json").exists())
                setup_harnesses(home_dir=home, harnesses=["codex"], with_mcp=False,
                                unified=unified, apply=True)
                hooks = json.loads((home / ".codex/hooks.json").read_text())["hooks"]
            matcher = hooks["PreToolUse"][0]["matcher"].split("|")
            self.assertIn("exec_command", matcher, f"unified={unified}")
            self.assertIn("shell", matcher)


class AgyPreToolAllowTests(unittest.TestCase):
    PAYLOAD = json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "echo ok"}}})

    def test_pre_tool_allow_prints_decision_allow(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["hook", "--event", "pre-tool", "--db", str(Path(tmp) / "x.db")], self.PAYLOAD)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"decision": "allow"})

    def test_pre_tool_internal_error_fails_open_with_allow(self):
        with patch("ocx.universal_hook.handle_universal_hook", side_effect=RuntimeError("boom")):
            code, out, _ = run_cli(["hook", "--event", "pre-tool"], self.PAYLOAD)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"decision": "allow"})

    def test_stop_on_idle_agy_still_prints_empty_object(self):
        payload = json.dumps({"conversationId": "c1", "fullyIdle": True})
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["hook", "--event", "stop", "--db", str(Path(tmp) / "x.db")], payload)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {})


class S4DeltaRecordTests(unittest.TestCase):
    def test_s4_delta_json_is_valid_and_consistent(self):
        data = json.loads((REPO_ROOT / "docs/benchmarks/s4-delta-2026-12-09.json").read_text(encoding="utf-8"))
        s0, s4 = data["s0_totals"], data["s4_totals"]
        self.assertEqual(data["baseline_ref"], "docs/benchmarks/s0-baseline.json")
        self.assertEqual(s0["total_tasks"], 63)
        self.assertEqual(s4["total_tasks"], 118)
        self.assertEqual(sum(s4["by_state"].values()), s4["total_tasks"])
        self.assertEqual(sum(s4["by_executor"].values()), s4["total_tasks"])
        self.assertEqual(sum(s4["review_rounds_distribution"].values()), s4["total_tasks"])
        self.assertEqual(data["deltas"]["total_tasks_added"], s4["total_tasks"] - s0["total_tasks"])
        self.assertAlmostEqual(
            data["deltas"]["r3_plus_pct_overall_pp"], s4["r3_plus_pct"] - s0["r3_plus_pct"], places=2)
        self.assertAlmostEqual(
            data["deltas"]["non_claude_pct_overall_pp"], s4["non_claude_pct"] - s0["non_claude_pct"], places=2)


if __name__ == "__main__":
    unittest.main()
