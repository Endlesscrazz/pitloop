"""pitloop lock CLI plus per-project port lease wiring on cut, dispatch, and clean."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from ocx import cli
from ocx.mcp_server import PitloopMcpServer
from ocx.port_lease import get_port_lease
from ocx.verify_slot import acquire_verify_slot

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
}
PORT_RANGE = [43100, 43119]


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    stdin = io.StringIO("")
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(cli.sys, "stdin", stdin):
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


class LockCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"TMPDIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.tmp = Path(tmp.name)

    def test_runs_command_and_returns_its_exit_code(self):
        code, _, _ = run_cli(["lock", "--slot", "p4-ok", "--", sys.executable, "-c", "pass"])
        self.assertEqual(code, 0)
        code, _, _ = run_cli(["lock", "--slot", "p4-ok", "--", sys.executable, "-c", "raise SystemExit(7)"])
        self.assertEqual(code, 7)

    def test_empty_command_is_refused_with_exit_2(self):
        for argv in (["lock", "--slot", "p4-empty"], ["lock", "--slot", "p4-empty", "--"]):
            code, _, err = run_cli(argv)
            self.assertEqual(code, 2)
            self.assertIn("command", err)

    def test_busy_slot_times_out_with_124_and_does_not_run_command(self):
        marker = self.tmp / "ran"
        with acquire_verify_slot("p4-busy"):
            code, _, _ = run_cli([
                "lock", "--slot", "p4-busy", "--timeout", "0.2", "--",
                sys.executable, "-c", f"open({str(marker)!r}, 'w').close()",
            ])
        self.assertEqual(code, 124)
        self.assertFalse(marker.exists())

    def test_json_reports_exit_code_on_stderr(self):
        code, _, err = run_cli(["lock", "--slot", "p4-json", "--json", "--", sys.executable, "-c", "raise SystemExit(3)"])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(err.strip().splitlines()[-1]), {"slot": "p4-json", "exit_code": 3, "timed_out": False})


REAL_RUN = subprocess.run


def teardown_patch(fake):
    """Intercept only the teardown argv in cli's subprocess.run; every other call stays real."""
    def run(argv, *args, **kwargs):
        if isinstance(argv, (list, tuple)) and argv and (
                argv[0] == "guard-down" or (argv[0] == "docker" and "compose" in argv)):
            return fake(argv, *args, **kwargs)
        return REAL_RUN(argv, *args, **kwargs)
    return mock.patch("ocx.cli.subprocess.run", side_effect=run)


class PortWiringBase(unittest.TestCase):
    PROJECT_SETTINGS: dict = {"port_range": PORT_RANGE}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.config_path = self.tmp / "config.json"
        env = mock.patch.dict(os.environ, {
            **GIT_ENV, "OCX_CONFIG_PATH": str(self.config_path), "OCX_DISABLE_AUTO_SYNC": "1",
            "PITLOOP_PROFILES_PATH": str(self.tmp / "no-profiles.toml"),
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PITLOOP_PROFILE", None)
        self.repo = self.tmp / "repo-alpha"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("x\n", encoding="utf-8")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-q", "-m", "initial")
        self.db, self.state = self.tmp / "ocx.db", self.tmp / "state.json"
        self.write_config(self.PROJECT_SETTINGS)
        self.free = mock.patch("ocx.port_lease._loopback_port_is_free", return_value=True)
        self.free.start()
        self.addCleanup(self.free.stop)

    def write_config(self, settings):
        projects = {"repo-alpha": settings} if settings is not None else {}
        self.config_path.write_text(json.dumps({"projects": projects}), encoding="utf-8")

    def cli(self, *argv):
        return run_cli(["--db", str(self.db), "--state-out", str(self.state), *argv])

    def cut(self, task_id="t1"):
        code, out, err = self.cli("cut", task_id, "--repo", str(self.repo), "--goal", "g", "--base", "main",
                                  "--executor", "codex", "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def lease(self, task_id="t1"):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return get_port_lease(conn, "repo-alpha", task_id)


class CutAndCleanPortLeaseTests(PortWiringBase):
    def test_cut_leases_port_and_writes_env_file_outside_git_status(self):
        data = self.cut()
        lease = data["port_lease"]
        self.assertEqual(lease["env_var"], "TEST_DB_PORT")
        self.assertEqual(lease["port"], PORT_RANGE[0])
        worktree = Path(data["task"]["worktree"])
        text = (worktree / ".pitloop-ports.env").read_text(encoding="utf-8")
        self.assertIn(f"TEST_DB_PORT={lease['port']}", text.splitlines())
        self.assertIn(f"COMPOSE_PROJECT_NAME={lease['compose_project']}", text.splitlines())
        status = subprocess.run(["git", "-C", str(worktree), "status", "--porcelain"],
                                capture_output=True, text=True, check=True).stdout
        self.assertNotIn(".pitloop-ports.env", status)
        self.assertEqual(self.lease().port, lease["port"])

    def test_custom_env_var_and_sibling_tasks_get_distinct_ports(self):
        self.write_config({"port_range": PORT_RANGE, "port_env_var": "APP_DB_PORT"})
        first, second = self.cut("t1"), self.cut("t2")
        self.assertEqual(first["port_lease"]["env_var"], "APP_DB_PORT")
        self.assertNotEqual(first["port_lease"]["port"], second["port_lease"]["port"])

    def test_project_without_port_range_has_no_lease_or_env_file(self):
        self.write_config(None)
        data = self.cut()
        self.assertNotIn("port_lease", data)
        self.assertFalse((Path(data["task"]["worktree"]) / ".pitloop-ports.env").exists())

    def test_clean_releases_lease_with_custom_teardown_outside_transaction(self):
        self.write_config({"port_range": PORT_RANGE, "compose_teardown_cmd": ["guard-down", "--now"]})
        data = self.cut()
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs["env"]["COMPOSE_PROJECT_NAME"]))
            return subprocess.CompletedProcess(argv, 0)

        with teardown_patch(fake_run):
            code, out, err = self.cli("clean", "t1", "--force", "--json")
        self.assertEqual(code, 0, err)
        released = json.loads(out)["port_lease"]
        self.assertTrue(released["released"])
        self.assertEqual(released["port"], data["port_lease"]["port"])
        self.assertEqual(calls, [(["guard-down", "--now"], data["port_lease"]["compose_project"])])
        self.assertIsNone(self.lease())

    def test_clean_without_lease_runs_no_teardown(self):
        self.write_config(None)
        self.cut()
        run = mock.Mock()
        with teardown_patch(run):
            code, out, err = self.cli("clean", "t1", "--force", "--json")
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["port_lease"]["released"])
        run.assert_not_called()

    def test_clean_runs_teardown_in_repo_root_even_from_another_directory(self):
        data = self.cut()
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        seen = []

        def fake_run(argv, **kwargs):
            seen.append((list(argv), kwargs.get("cwd")))
            return subprocess.CompletedProcess(argv, 0)

        previous = os.getcwd()
        os.chdir(elsewhere)
        self.addCleanup(os.chdir, previous)
        with teardown_patch(fake_run):
            code, out, err = self.cli("clean", "t1", "--force", "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["port_lease"]["released"])
        expected = ["docker", "compose", "-p", data["port_lease"]["compose_project"], "down", "-v", "--remove-orphans"]
        self.assertEqual(seen, [(expected, str(self.repo))])

    def test_clean_survives_teardown_tool_missing(self):
        self.cut()
        with teardown_patch(mock.Mock(side_effect=FileNotFoundError("docker"))):
            code, out, err = self.cli("clean", "t1", "--force", "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)["port_lease"]
        self.assertTrue(report["released"])
        self.assertFalse(report["teardown"]["ran"])
        self.assertIsNone(self.lease())


class PortEnvFileSymlinkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.worktree = self.root / "wt"
        self.worktree.mkdir()
        git(self.worktree, "init", "-q")
        self.sentinel = self.root / "external.txt"
        self.sentinel.write_text("keep me\n", encoding="utf-8")

    def test_symlinked_env_file_is_refused_and_target_untouched(self):
        (self.worktree / ".pitloop-ports.env").symlink_to(self.sentinel)
        with self.assertRaisesRegex(ValueError, "Refusing to write port lease env through symlink"):
            cli._write_port_env_file(self.worktree, {"TEST_DB_PORT": "43100"})
        self.assertEqual(self.sentinel.read_text(encoding="utf-8"), "keep me\n")

    def test_dangling_symlink_is_refused_and_not_created(self):
        missing = self.root / "not-created.txt"
        (self.worktree / ".pitloop-ports.env").symlink_to(missing)
        with self.assertRaisesRegex(ValueError, "Refusing to write port lease env through symlink"):
            cli._write_port_env_file(self.worktree, {"TEST_DB_PORT": "43100"})
        self.assertFalse(missing.exists())

    def test_regular_file_is_merged_keeping_unrelated_lines(self):
        env_file = self.worktree / ".pitloop-ports.env"
        env_file.write_text("PITLOOP_PORT_OFFSET=5\nTEST_DB_PORT=1\n", encoding="utf-8")
        cli._write_port_env_file(self.worktree, {"TEST_DB_PORT": "43100"})
        self.assertEqual(env_file.read_text(encoding="utf-8").splitlines(),
                         ["PITLOOP_PORT_OFFSET=5", "TEST_DB_PORT=43100"])


class DispatchPortLeaseTests(PortWiringBase):
    def test_dispatch_returns_port_lease_and_writes_env_file(self):
        server = PitloopMcpServer(
            db_path=self.db, state_path=self.state, config_path=self.config_path,
            skills_dir=self.tmp / "no-skills",
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
        )
        reply = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "pitloop_dispatch", "arguments": {
                "task_id": "d1", "repo": str(self.repo), "goal": "Add helper", "allowed_paths": ["src/"],
                "acceptance_cmd": "true", "tier": 2, "executor": "claude"}}})
        result = reply["result"]
        self.assertFalse(result.get("isError"), result)
        payload = json.loads(result["content"][0]["text"])
        lease = payload["port_lease"]
        self.assertEqual(lease["port"], PORT_RANGE[0])
        worktree = Path(payload["task"]["worktree"])
        self.assertIn(f"TEST_DB_PORT={lease['port']}", (worktree / ".pitloop-ports.env").read_text(encoding="utf-8"))
        self.assertEqual(self.lease("d1").port, lease["port"])


if __name__ == "__main__":
    unittest.main()
