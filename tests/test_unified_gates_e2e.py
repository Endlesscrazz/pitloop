"""Gate regressions using real CLI subprocesses, Git repositories, and acceptance runs."""

import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ocx import cli, mcp_server
from ocx.config import load_config
from ocx.gate_policy import build_gate_execution_plan, check_stage1_prerequisite
from ocx.state_machine import TaskStateMachine
from tests.test_mcp_server import GIT_ENV, McpTestCase


class UnifiedGateE2ETests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="unified-gates-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.config = self.root / "config.json"
        self.config.write_text("{}", encoding="utf-8")
        self.db = self.root / "tasks.db"
        self.state = self.root / "state.json"
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith("GIT_") and k not in (
                "PITLOOP_PROFILE", "OCX_ROLE", "CLAUDE_PROJECT_DIR",
                "OCX_TASK_ID", "OCX_PROJECT", "OCX_WORKTREE",
                "HERDR_PANE_ID", "HERDR_SESSION",
                "OCX_PLANNER_PANE", "OCX_PLANNER_SESSION",
            )
        }
        self.env.update(GIT_ENV, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
                        PYTHONDONTWRITEBYTECODE="1", OCX_CONFIG_PATH=str(self.config),
                        PITLOOP_PROFILES_PATH=str(self.root / "no-profiles.toml"),
                        XDG_DATA_HOME=str(self.root / "data"), XDG_CONFIG_HOME=str(self.root / "cfg"),
                        OCX_DB_PATH=str(self.db), OCX_STATE_PATH=str(self.state),
                        OCX_MODELS_PATH=str(self.root / "models.toml"),
                        OCX_DIAGNOSTICS_PATH=str(self.root / "diagnostics.jsonl"))
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "config", "commit.gpgsign", "false")
        (self.repo / ".gitignore").write_text(".claude/\n__pycache__/\n", encoding="utf-8")
        (self.repo / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "initial")

    def git(self, root, *args):
        return subprocess.run(["git", "-C", str(root), *args], env=self.env,
                              check=True, capture_output=True, text=True).stdout.strip()

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "pitloop.cli", "--db", str(self.db),
             "--state-out", str(self.state), *args],
            env=self.env, capture_output=True, text=True, timeout=60,
        )

    def cut(self, *args, tier="2"):
        done = self.run_cli("cut", "candidate", "--repo", str(self.repo), "--goal", "Fix gate policy",
                            "--executor", "claude", "--tier", tier, "--allow", "core.py",
                            "--allow", "tests/", "--json", *args)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.worktree = Path(json.loads(done.stdout)["task"]["worktree"])
        return json.loads(done.stdout)

    def commit(self, content="VALUE = 2\n"):
        (self.worktree / "core.py").write_text(content, encoding="utf-8")
        self.git(self.worktree, "add", ".")
        self.git(self.worktree, "commit", "-qm", "candidate")

    def receipt(self):
        return json.loads((self.worktree.parent / "candidate.receipt.json").read_text())

    def test_zero_tests_fail_then_discovery_passes_with_count_and_receipt(self):
        zero = f'{shlex.quote(sys.executable)} -c "print(\'Ran 0 tests\\n\\nOK\')"'
        self.cut("--acceptance", zero)
        tests = self.worktree / "tests"
        tests.mkdir()
        (tests / "test_real.py").write_text(
            "import unittest\nclass RealTests(unittest.TestCase):\n"
            "    def test_one(self): self.assertEqual(1 + 1, 2)\n"
            "    def test_two(self): self.assertTrue(True)\n", encoding="utf-8")
        self.commit()
        failed = self.run_cli("verify", "candidate", "--json")
        self.assertNotEqual(failed.returncode, 0, failed.stdout)
        payload = json.loads(failed.stdout)
        self.assertFalse(payload["report"]["passed"])
        acceptance = next(c for c in payload["report"]["checks"] if c["name"] == "acceptance")
        self.assertIn("Zero tests executed", acceptance["summary"])
        self.assertIn("--allow-zero-tests", acceptance["summary"])
        self.assertFalse(self.receipt()["verify"]["passed"])
        allowed = self.run_cli("verify", "candidate", "--allow-zero-tests", "--json")
        self.assertEqual(allowed.returncode, 0, allowed.stderr + allowed.stdout)
        discovery = f"{shlex.quote(sys.executable)} -m unittest discover -s tests"
        amended = self.run_cli("amend", "candidate", "--acceptance", discovery,
                               "--reason", "Use explicit test discovery")
        self.assertEqual(amended.returncode, 0, amended.stderr)
        passed = self.run_cli("verify", "candidate")
        self.assertEqual(passed.returncode, 0, passed.stderr + passed.stdout)
        self.assertIn("2 tests", passed.stdout)
        receipt = self.receipt()["verify"]
        self.assertTrue(receipt["passed"])
        self.assertIn("2 tests", next(c["summary"] for c in receipt["checks"] if c["name"] == "acceptance"))

    def test_required_acceptance_rejects_cut_and_fails_legacy_task(self):
        self.config.write_text(json.dumps({"defaults": {"require_acceptance": True}}))
        rejected = self.run_cli("cut", "missing", "--repo", str(self.repo), "--goal", "Test missing acceptance")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("--acceptance", rejected.stderr)
        self.cut("--no-acceptance")
        self.commit()
        failed = self.run_cli("verify", "candidate", "--json")
        self.assertNotEqual(failed.returncode, 0)
        acceptance = next(c for c in json.loads(failed.stdout)["report"]["checks"] if c["name"] == "acceptance")
        self.assertFalse(acceptance["passed"])
        self.assertIn("--allow-no-acceptance", acceptance["summary"])
        allowed = self.run_cli("verify", "candidate", "--allow-no-acceptance", "--json")
        self.assertEqual(allowed.returncode, 0, allowed.stderr + allowed.stdout)

    def test_project_default_acceptance_is_saved_in_cut_contract(self):
        self.config.write_text(json.dumps({"projects": {"repo": {
            "require_acceptance": True, "acceptance_cmd": "true",
        }}}))
        payload = self.cut()
        self.assertEqual(payload["task"]["acceptance_cmd"], "true")
        contract = json.loads((self.worktree.parent / "candidate.ocx.json").read_text())
        self.assertEqual(contract["acceptance_cmd"], "true")
        self.commit()
        verified = self.run_cli("verify", "candidate", "--json")
        self.assertEqual(verified.returncode, 0, verified.stderr + verified.stdout)

    def test_review_refuses_absent_failed_and_stale_stage1(self):
        self.assertNotIn("HERDR_PANE_ID", self.env)
        self.assertNotIn("HERDR_SESSION", self.env)
        self.assertNotIn("OCX_PLANNER_PANE", self.env)
        self.assertNotIn("OCX_PLANNER_SESSION", self.env)
        self.cut("--acceptance", "false")
        self.commit()

        def refuse():
            result = self.run_cli("review", "candidate", "--json")
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("Stage 1 verification must pass on HEAD", result.stderr)
            self.assertIn("pitloop verify candidate", result.stderr)
            with contextlib.closing(sqlite3.connect(self.db)) as conn:
                self.assertNotEqual(conn.execute("SELECT state FROM tasks WHERE task_id='candidate'").fetchone()[0],
                                    "ready_to_merge")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM critic_reviews").fetchone()[0], 0)

        refuse()
        failed = self.run_cli("verify", "candidate", "--json")
        self.assertNotEqual(failed.returncode, 0)
        refuse()
        self.assertEqual(self.run_cli("amend", "candidate", "--acceptance", "true",
                                      "--reason", "Use passing acceptance command").returncode, 0)
        self.assertEqual(self.run_cli("verify", "candidate").returncode, 0)
        self.commit("VALUE = 3\n")
        refuse()
        preview = self.run_cli("review", "candidate", "--dry-run", "--json")
        self.assertEqual(preview.returncode, 0, preview.stderr)


class GatePlanParityTests(McpTestCase):
    def test_dispatch_uses_shared_acceptance_defaults_and_requirements(self):
        repo = self.make_repo()
        cases = (
            ({"defaults": {"require_acceptance": True}}, None, True, None),
            ({"projects": {repo.name: {"require_acceptance": True}}}, "   ", True, None),
            ({"defaults": {"require_acceptance": True, "acceptance_cmd": "true"}}, None, False, "true"),
            ({"projects": {repo.name: {"require_acceptance": True, "acceptance_cmd": "true"}}}, "   ", False, "true"),
            ({"mcp": {"require_acceptance": True}, "defaults": {"acceptance_cmd": "true"}}, None, False, "true"),
            ({"defaults": {"require_acceptance": True},
              "projects": {repo.name: {"require_acceptance": False}}}, None, False, None),
            ({"defaults": {"acceptance_cmd": "false"},
              "projects": {repo.name: {"acceptance_cmd": "true"}}}, None, False, "true"),
            ({"defaults": {"require_acceptance": True, "acceptance_cmd": "false"}}, "true", False, "true"),
        )
        for index, (config, explicit, rejected, expected) in enumerate(cases):
            with self.subTest(config=config, explicit=explicit):
                self.server.config_path.write_text(json.dumps(config))
                args = {"task_id": f"dispatch-{index}", "repo": str(repo),
                        "goal": "Check shared acceptance policy", "executor": "claude"}
                if explicit is not None:
                    args["acceptance_cmd"] = explicit
                payload, error = self.call("pitloop_dispatch", args)
                self.assertEqual(error, rejected, payload)
                if rejected:
                    self.assertIn("requires acceptance_cmd", payload["error"])
                    self.assertFalse(self.db.exists(), "Rejected dispatch must not create task storage")
                else:
                    self.assertEqual(payload["task"]["acceptance_cmd"], expected)

    def test_cli_and_sequential_parallel_mcp_use_same_execution_policy(self):
        repo = self.make_repo()
        config_path = self.server.config_path
        config_path.write_text(json.dumps({"projects": {repo.name: {
            "verify_timeout_sec": 420, "receipts_dir": "gate-logs",
            "verify_load_threshold": 3.5, "verify_load_workers": 2,
            "executor_mcp_allowlist": ["context7", "pitloop"], "require_acceptance": True,
        }}}))
        self.server.critic_available_fn = lambda _: True
        codex_config = self.tmp / "codex.toml"
        codex_config.write_text(
            '[mcp_servers.context7]\ncommand="context7"\n[mcp_servers.pitloop]\ncommand="pitloop"\n'
            '[mcp_servers.extra]\ncommand="extra"\n', encoding="utf-8")
        critic_argv = []

        def runner(argv, **kwargs):
            critic_argv.append(argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "verdict": "approve", "summary": "Reviewed", "blockers": [], "notes": [],
                "reviewed_files": ["src/helper.py"],
            }), "")

        self.server.critic_runner = runner
        plans = []
        for index, mode in enumerate(("cli", "sequential", "parallel")):
            task = self.dispatch_task(
                repo, task_id=f"parity-{index}",
                acceptance_cmd=f'{shlex.quote(sys.executable)} -c "print(\'Ran 2 tests\')"',
            )["task"]
            self.commit_change(Path(task["worktree"]), "src/helper.py")
            with TaskStateMachine(self.db, self.state) as machine:
                row = machine.find_task(task["task_id"])
            plan = build_gate_execution_plan(load_config(config_path), row)
            plans.append(plan)
            seen = []
            real_verify = mcp_server.run_verification

            def verify(t, **kwargs):
                seen.append((t.acceptance_cmd, kwargs))
                return real_verify(t, **kwargs)

            with mock.patch("ocx.adapters.codex_config_toml_path", return_value=codex_config):
                if mode == "cli":
                    common = ["--db", str(self.db), "--state-out", str(self.state)]
                    out = io.StringIO()
                    with mock.patch.object(cli, "run_verification", side_effect=verify), contextlib.redirect_stdout(out):
                        code = cli.main([*common, "verify", task["task_id"], "--config-path", str(config_path), "--json"])
                    self.assertEqual(code, 0, out.getvalue())
                    real_critic = cli.run_critic_review

                    def review(t, **kwargs):
                        return real_critic(t, **kwargs, runner=runner, available_fn=lambda _: True)

                    with mock.patch.object(cli, "run_critic_review", side_effect=review), contextlib.redirect_stdout(io.StringIO()):
                        code = cli.main([*common, "review", task["task_id"], "--config-path", str(config_path), "--json"])
                    self.assertEqual(code, 0)
                else:
                    with mock.patch.object(mcp_server, "run_verification", side_effect=verify):
                        payload, error = self.call("pitloop_gate", {
                            "task_id": task["task_id"], "run_review": True,
                            "parallel_review": mode == "parallel",
                        })
                    self.assertFalse(error, payload)
                    self.assertTrue(payload["passed"], payload)
            self.assertEqual(len(seen), 2 if mode == "parallel" else 1)
            for acceptance, kwargs in seen:
                self.assertEqual(kwargs["timeout_sec"], 420)
                self.assertEqual(kwargs["log_dir"], repo / "gate-logs")
                self.assertEqual(kwargs["load_threshold"], 3.5)
                self.assertEqual(kwargs["scaled_workers"], 2)
                self.assertEqual(kwargs["require_acceptance"], acceptance is not None)
            self.assertIn("Ran 2 tests", (repo / "gate-logs" / f'{task["task_id"]}.verify-acceptance.log').read_text())
        self.assertEqual(plans, [plans[0]] * 3)
        self.assertEqual(len(critic_argv), 3)
        for argv in critic_argv:
            self.assertIn("mcp_servers.extra.enabled=false", argv)
            self.assertNotIn("mcp_servers.context7.enabled=false", argv)
            self.assertNotIn("mcp_servers.pitloop.enabled=false", argv)

    def test_mcp_missing_acceptance_and_zero_tests_require_explicit_overrides(self):
        repo = self.make_repo()
        task = self.dispatch_task(repo, acceptance_cmd="")["task"]
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        self.server.config_path.write_text(json.dumps({"defaults": {"require_acceptance": True}}))
        failed, error = self.call("pitloop_gate", {"task_id": task["task_id"]})
        self.assertFalse(error, failed)
        self.assertFalse(failed["passed"])
        allowed, error = self.call("pitloop_gate", {"task_id": task["task_id"], "allow_no_acceptance": True})
        self.assertFalse(error, allowed)
        self.assertTrue(allowed["passed"], allowed)
        zero = self.dispatch_task(
            repo, task_id="zero", acceptance_cmd=f'{shlex.quote(sys.executable)} -c "print(\'NO TESTS RAN\')"',
        )["task"]
        self.commit_change(Path(zero["worktree"]), "src/helper.py")
        failed, error = self.call("pitloop_gate", {"task_id": "zero"})
        self.assertFalse(error, failed)
        self.assertFalse(failed["passed"])
        allowed, error = self.call("pitloop_gate", {"task_id": "zero", "allow_zero_tests": True})
        self.assertFalse(error, allowed)
        self.assertTrue(allowed["passed"], allowed)
