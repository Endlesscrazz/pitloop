"""Exercise live hook, clean, queue-flusher, and doctor commands in isolated homes."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from ocx.hooks import default_pending_pings_path, notify_planner_review_verdict


class LiveUXPolishE2ETests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="live-ux-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("OCX_", "PITLOOP_", "HERDR_", "CLAUDE_", "XDG_", "GIT_"))}
        self.env.update(
            HOME=str(self.home), PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
            PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
            XDG_DATA_HOME=str(self.home / "data"), XDG_CONFIG_HOME=str(self.home / "cfg"),
            OCX_DB_PATH=str(self.root / "tasks.db"), OCX_STATE_PATH=str(self.root / "state.json"),
            OCX_DIAGNOSTICS_PATH=str(self.root / "diag.jsonl"),
            OCX_MODELS_PATH=str(self.root / "models.toml"),
            OCX_CONFIG_PATH=str(self.root / "config.json"),
        )
        self.prompts = self.root / "prompts.jsonl"
        herdr = self.bin / "herdr"
        herdr.write_text(f'''#!{sys.executable}
import json
from pathlib import Path
import sys
args = sys.argv[1:]
if "prompt" in args:
    with Path({str(self.prompts)!r}).open("a") as stream:
        stream.write(json.dumps(args) + "\\n")
print(json.dumps({{"id": "cli:pane:get", "result": {{"pane": {{"agent": "claude", "agent_session": {{"agent": "claude", "kind": "id", "source": "herdr:claude", "value": "sess-1"}}, "agent_status": "idle", "cwd": "/tmp", "label": "planner", "pane_id": args[-1], "tab_id": "w1:t1", "terminal_id": "term_1", "workspace_id": "w1"}}, "type": "pane_info"}}}}))
''')
        herdr.chmod(0o755)
        launcher = self.bin / "pitloop"
        launcher.write_text(f"#!{sys.executable}\nfrom pitloop.cli import main\nraise SystemExit(main())\n")
        launcher.chmod(0o755)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        (self.repo / "seed.txt").write_text("seed\n")
        self.git("add", "seed.txt")
        self.git("commit", "-qm", "seed")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], env=self.env,
                              check=True, capture_output=True, text=True).stdout.strip()

    def command(self, *args, payload="", env=None, module="pitloop.cli"):
        result = subprocess.run([sys.executable, "-m", module, *args], input=payload,
                                env=env or self.env, cwd=self.home,
                                capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def cut_and_start(self):
        self.command("cut", "fix-1", "--repo", str(self.repo), "--project", "demo",
                     "--goal", "Exercise live hooks", "--base", "main", "--acceptance", "true",
                     "--allow", "seed.txt", "--executor", "codex", "--json")
        self.command("event", "fix-1", "running", "--project", "demo", "--source", "run")

    def task_row(self):
        with closing(sqlite3.connect(self.env["OCX_DB_PATH"])) as connection:
            connection.row_factory = sqlite3.Row
            return dict(connection.execute("SELECT * FROM tasks WHERE project='demo' AND task_id='fix-1'").fetchone())

    def queued_ping(self):
        result = notify_planner_review_verdict(
            project="demo", task_id="fix-1", round_num=1, verdict="pass", blockers=0, notes=0,
            to_state="ready_to_merge", planner_pane="planner", current_pane="planner",
            env=self.env, is_pane_idle_fn=lambda *_: False, spawn_flusher=False,
        )
        self.assertFalse(result)
        return default_pending_pings_path(self.env)

    def test_startup_stop_suppresses_then_aged_stop_wakes_planner(self):
        self.cut_and_start()
        row = self.task_row()
        # The real cut producer must leave a clean worktree at the base commit.
        self.assertEqual(subprocess.run(
            ["git", "-C", row["worktree"], "status", "--porcelain"],
            check=True, capture_output=True, text=True).stdout, "")
        executor_env = {**self.env, "OCX_ROLE": "executor", "OCX_PROJECT": "demo",
                        "OCX_TASK_ID": "fix-1", "OCX_PLANNER_PANE": "planner"}
        self.command("hook", "--event", "stop", "--harness", "codex", env=executor_env)
        self.assertEqual(self.task_row()["state"], "running")
        self.assertFalse(self.prompts.exists())
        old = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
        with closing(sqlite3.connect(self.env["OCX_DB_PATH"])) as connection:
            connection.execute("UPDATE tasks SET started_at=?", (old,))
            connection.commit()
        self.command("hook", "--event", "stop", "--harness", "codex", env=executor_env)
        self.assertEqual(self.task_row()["state"], "needs_you")
        self.assertIn("0 commits and 0 changed files", self.task_row()["reason"])
        prompts = self.prompts.read_text().splitlines()
        self.assertEqual(len(prompts), 1)
        self.assertIn("-> needs_you", prompts[0])

    def test_clean_purges_and_flusher_drops_archived_ping(self):
        self.cut_and_start()
        self.command("event", "fix-1", "ready_to_merge", "--project", "demo")
        queue = self.queued_ping()
        entry = json.loads(queue.read_text())[0]
        self.assertEqual((entry["project"], entry["task_id"], entry["expected_state"]),
                         ("demo", "fix-1", "ready_to_merge"))
        self.command("clean", "fix-1", "--project", "demo", "--json")
        self.assertEqual(self.task_row()["state"], "archived")
        self.assertEqual(json.loads(queue.read_text()), [])
        self.queued_ping()
        self.command("--flush-pings", "--pane", "planner", "--queue-path", str(queue),
                     "--max-attempts", "1", module="ocx.hooks")
        self.assertEqual(json.loads(queue.read_text()), [])
        self.assertFalse(self.prompts.exists())

    def test_spawned_flusher_preserves_active_profile_database(self):
        from unittest.mock import patch
        from ocx.hooks import _spawn_pending_ping_flusher
        from ocx.state_machine import TaskStateMachine
        from ocx.workspace_profiles import WorkspaceProfile, activate_workspace_profile

        self.cut_and_start()
        self.command("event", "fix-1", "ready_to_merge", "--project", "demo")
        profile = WorkspaceProfile(
            name="demo", match_paths=(str(self.home),), config_path=Path(self.env["OCX_CONFIG_PATH"]),
            models_path=Path(self.env["OCX_MODELS_PATH"]), db_path=Path(self.env["OCX_DB_PATH"]),
            state_path=Path(self.env["OCX_STATE_PATH"]), diagnostics_path=Path(self.env["OCX_DIAGNOSTICS_PATH"]),
            override_path=self.root / "override.json")
        profile_env = {key: value for key, value in self.env.items() if key != "OCX_DB_PATH"}
        legacy_db = self.home / ".local/share/ocx/ocx.db"
        with TaskStateMachine(legacy_db, self.root / "legacy-state.json"):
            pass
        for archived in (False, True):
            with self.subTest(archived=archived):
                if archived:
                    self.command("clean", "fix-1", "--project", "demo", "--json")
                    self.prompts.unlink()
                queue = self.queued_ping()
                with patch.dict(os.environ, profile_env, clear=True), activate_workspace_profile(profile):
                    child = _spawn_pending_ping_flusher("planner", "", queue, profile_env)
                    self.assertIsNotNone(child)
                    try:
                        self.assertEqual(child.wait(timeout=15), 0)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                        self.fail("Spawned flusher timed out")
                self.assertEqual(json.loads(queue.read_text()), [])
                self.assertEqual(self.prompts.exists(), not archived)

    def test_codex_init_and_real_doctor_probe_all_required_tools(self):
        from ocx.doctor import _classify_harness_hook_commands, _probe_hook_commands

        self.command("init", "--harnesses", "codex", "--no-mcp", "--apply",
                     "--bin", str(self.bin / "pitloop"), "--json")
        # A new install leaves guardrails opt-in. Enable the policies the doctor probes.
        config_path = Path(self.env["OCX_CONFIG_PATH"])
        config = json.loads(config_path.read_text())
        config["guardrails"] = {
            "git_enabled": True,
            "role_boundaries": {"enabled": True, "workspace_root": str(self.home / "workspace-estate"),
                                "master_dirs": ["."], "projects_dir": "projects"},
        }
        config_path.write_text(json.dumps(config))
        document = json.loads((self.home / ".codex/hooks.json").read_text())
        for entries in document["hooks"].values():
            for entry in entries:
                for hook in entry["hooks"]:
                    words = shlex.split(hook["command"])
                    self.assertEqual(words[words.index("--harness") + 1], "codex")
        report = json.loads(self.command("doctor", "--harnesses", "codex", "--home", str(self.home),
                                         "--headless", "--json"))
        probe = next(check for check in report["checks"] if check["check"] == "guardrail_probe")
        self.assertTrue(probe["passed"], probe)
        shell, write, _ = _classify_harness_hook_commands("codex", document, True)
        self.assertEqual(set(shell), {"Bash", "shell", "exec_command", "exec"})
        self.assertEqual(set(write), {"Write", "Edit", "MultiEdit", "apply_patch"})
        boundary = self.home / "workspace-estate"
        target = str(boundary / "projects/demo/forbidden.py")

        def runner(*args, **kwargs):
            return subprocess.run(*args, **kwargs, env=self.env, cwd=self.home)

        for tool, commands in {**shell, **write}.items():
            with self.subTest(tool=tool):
                allow = {"cwd": str(self.home), "tool_name": tool}
                deny = {"cwd": str(boundary), "tool_name": tool}
                if tool in shell:
                    allow["tool_input"] = {"command": "echo ok"}
                    deny["tool_input"] = {"command": "git reset --hard"}
                    if tool == "exec":
                        allow["tool_input"] = 'await tools.exec_command({cmd: "echo ok"})'
                        deny["tool_input"] = 'await tools.exec_command({cmd: "git reset --hard"})'
                else:
                    allow["tool_input"] = {"file_path": str(self.home / "probe.txt")}
                    deny["tool_input"] = {"file_path": target}
                    if tool == "apply_patch":
                        for sample, path in ((allow, self.home / "probe.txt"), (deny, target)):
                            sample["tool_input"] = {"patch": f"*** Begin Patch\n*** Update File: {path}\n*** End Patch\n"}
                self.assertEqual(_probe_hook_commands("codex", commands, allow, deny, runner=runner),
                                 (True, True))
