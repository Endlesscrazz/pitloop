"""End-to-end tmux backend tests: real CLI subprocesses against a hermetic fake tmux on PATH."""

import json
import os
from pathlib import Path
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest

SRC = Path(__file__).resolve().parents[1] / "src"

FAKE_TMUX = "#!__PY__\n\"\"\"Hermetic fake tmux: records argv, keeps panes in a JSON file, optionally runs pane commands.\"\"\"\nimport json, os, subprocess, sys\n\nargs = sys.argv[1:]\nstate_path = os.environ[\"FAKE_TMUX_STATE\"]\nlog_path = os.environ[\"FAKE_TMUX_LOG\"]\nwith open(log_path, \"a\") as log:\n    log.write(json.dumps(args) + \"\\n\")\ntry:\n    with open(state_path) as handle:\n        state = json.load(handle)\nexcept FileNotFoundError:\n    state = {\"next\": 1, \"panes\": {}}\n\ndef save():\n    with open(state_path, \"w\") as handle:\n        json.dump(state, handle)\n\ndef fail(message, code=1):\n    sys.stderr.write(message + \"\\n\")\n    raise SystemExit(code)\n\ndef opt(flag):\n    return args[args.index(flag) + 1] if flag in args else None\n\nif os.environ.get(\"FAKE_TMUX_FAIL\") == (args[0] if args else \"\"):\n    fail(\"fake tmux: forced failure\")\ncmd = args[0] if args else \"\"\nif cmd in (\"split-window\", \"new-window\"):\n    pane = \"%\" + str(state[\"next\"])\n    state[\"next\"] += 1\n    shell_command = args[-1]\n    if os.environ.get(\"FAKE_TMUX_DIE_AT_CREATE\") != \"1\":\n        state[\"panes\"][pane] = {\"dead\": 0, \"cwd\": opt(\"-c\"), \"cmd\": shell_command, \"keys\": []}\n    if os.environ.get(\"FAKE_TMUX_RUN_COMMAND\") == \"1\":\n        # The tmux server's own environment: no variables from the caller.\n        server_env = {\"PATH\": os.environ[\"PATH\"], \"HOME\": os.environ.get(\"HOME\", \"/\")}\n        subprocess.run(shell_command, shell=True, env=server_env, cwd=opt(\"-c\"), check=False)\n    save()\n    if \"-P\" in args:\n        print(pane)\nelif cmd == \"display-message\":\n    pane = opt(\"-t\")\n    if pane not in state[\"panes\"]:\n        fail(\"can't find pane: \" + str(pane))\n    fmt = args[-1]\n    print(fmt.replace(\"#{pane_id}\", pane).replace(\"#{pane_dead}\", str(state[\"panes\"][pane][\"dead\"])))\nelif cmd == \"list-panes\":\n    fmt = opt(\"-F\")\n    for pane, info in state[\"panes\"].items():\n        print(fmt.replace(\"#{pane_id}\", pane).replace(\"#{pane_dead}\", str(info[\"dead\"])))\nelif cmd == \"kill-pane\":\n    state[\"panes\"].pop(opt(\"-t\"), None)\n    save()\nelif cmd == \"send-keys\":\n    pane = opt(\"-t\")\n    if pane not in state[\"panes\"]:\n        state[\"panes\"][pane] = {\"dead\": 0, \"cwd\": None, \"cmd\": \"\", \"keys\": []}\n    state[\"panes\"][pane][\"keys\"].append(args[args.index(\"-t\") + 2:])\n    save()\nelif cmd == \"has-session\":\n    if opt(\"-t\") not in os.environ.get(\"FAKE_TMUX_SESSIONS\", \"\").split(\",\"):\n        fail(\"can't find session: \" + str(opt(\"-t\")))\nelse:\n    fail(\"fake tmux: unsupported command \" + cmd)\n".replace("__PY__", sys.executable)
FAKE_CLAUDE = "#!__PY__\nimport json, os, sys\nwith open(os.environ.get(\"FAKE_CLAUDE_OUT\", \"/dev/null\") if False else os.path.join(os.getcwd(), \".fake-claude-out.json\"), \"w\") as out:\n    json.dump({\"argv\": sys.argv[1:], \"env\": dict(os.environ), \"cwd\": os.getcwd()}, out)\n".replace("__PY__", sys.executable)

WEIRD_VALUE = "odd dir/it's \"quoted\" $(touch pwned) `id`; && | > out\nsecond line\\n"


class FakeTmuxCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, body in (("tmux", FAKE_TMUX), ("claude", FAKE_CLAUDE)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "tmux-state.json"
        self.log = self.root / "tmux.log"
        self.env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "HOME": str(self.home),
            "PYTHONPATH": str(SRC),
            "OCX_DB_PATH": str(self.root / "ocx.db"),
            "OCX_STATE_PATH": str(self.root / "state.json"),
            "OCX_DIAGNOSTICS_PATH": str(self.root / "diag.jsonl"),
            "OCX_MODELS_PATH": str(self.root / "models.toml"),
            "OCX_CONFIG_PATH": str(self.root / "config.json"),
            "PITLOOP_PROFILES_PATH": str(self.root / "no-profiles.toml"),
            "XDG_DATA_HOME": str(self.root / "xdg"),
            "XDG_CONFIG_HOME": str(self.root / "cfg"),
            "FAKE_TMUX_STATE": str(self.state),
            "FAKE_TMUX_LOG": str(self.log),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        self.git("init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("demo\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "init")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], env=self.env,
            capture_output=True, text=True, check=True, timeout=30,
        ).stdout.strip()

    def run_cli(self, *args, extra_env=None, stdin=None, check=True):
        env = {**self.env, **(extra_env or {})}
        done = subprocess.run(
            [sys.executable, "-m", "pitloop.cli", *args], cwd=self.repo, env=env,
            input=stdin, capture_output=True, text=True, timeout=60,
        )
        if check:
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        return done

    def cut(self, task_id="tmux-task"):
        done = self.run_cli(
            "cut", task_id, "--repo", str(self.repo), "--executor", "claude",
            "--goal", "Touch the readme", "--allow", "README.md",
            "--acceptance", "true", "--json",
        )
        return json.loads(done.stdout)["task"]

    def tmux_calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines() if line]

    def panes(self):
        return json.loads(self.state.read_text())["panes"] if self.state.exists() else {}

    def db_row(self, task_id="tmux-task"):
        connection = sqlite3.connect(self.root / "ocx.db")
        try:
            return connection.execute(
                "SELECT state, backend, herdr_pane_id, herdr_state, planner_pane_id FROM tasks "
                "WHERE task_id = ?", (task_id,),
            ).fetchone()
        finally:
            connection.close()

    def test_run_backend_tmux_splits_pane_and_forwards_env_without_leaking_secrets(self):
        task = self.cut()
        env = {
            "TMUX": "/tmp/fake-tmux,1,0", "TMUX_PANE": "%1", "OCX_PLANNER_PANE": "%1",
            "FAKE_TMUX_RUN_COMMAND": "1",
            "OCX_PLANNER_SESSION": WEIRD_VALUE,
            "SECRET_TOKEN": "must-not-leak",
        }
        done = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--inline-prompt", "--json", extra_env=env)
        payload = json.loads(done.stdout)
        self.assertEqual(payload["backend"], "tmux")
        self.assertRegex(payload["pane_id"], r"^%[0-9]+$")
        self.assertEqual(payload["task"]["state"], "running")
        self.assertEqual(self.db_row()[:4], ("running", "tmux", payload["pane_id"], "working"))

        create = next(call for call in self.tmux_calls() if call[0] == "split-window")
        self.assertIn("-P", create)
        self.assertEqual(create[create.index("-F") + 1], "#{pane_id}")
        self.assertEqual(create[create.index("-c") + 1], task["worktree"])
        self.assertNotIn("-t", create)  # inside tmux the current session is the default
        outer = shlex.split(create[-1])
        self.assertEqual(outer[:2], ["sh", "-c"])

        # The fake tmux server really ran the command with an empty env: only quoted forwards arrive.
        record = json.loads((Path(task["worktree"]) / ".fake-claude-out.json").read_text())
        self.assertEqual(Path(record["cwd"]).resolve(), Path(task["worktree"]).resolve())
        self.assertEqual(record["env"]["OCX_TASK_ID"], "tmux-task")
        self.assertEqual(record["env"]["OCX_ROLE"], "executor")
        self.assertEqual(record["env"]["OCX_PLANNER_PANE"], "%1")
        self.assertEqual(record["env"]["OCX_PLANNER_SESSION"], WEIRD_VALUE)
        self.assertNotIn("SECRET_TOKEN", record["env"])
        self.assertFalse((self.repo / "pwned").exists())
        self.assertFalse((Path(task["worktree"]) / "pwned").exists())
        self.assertEqual(self.db_row()[4], "%1")

    def test_window_mode_and_named_session_target(self):
        self.cut()
        done = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--tmux-session", "side",
            "--tmux-mode", "window", "--json",
            extra_env={"FAKE_TMUX_SESSIONS": "side,other"},
        )
        self.assertEqual(json.loads(done.stdout)["backend"], "tmux")
        calls = self.tmux_calls()
        self.assertIn(["has-session", "-t", "side"], calls)
        create = next(call for call in calls if call[0] == "new-window")
        self.assertEqual(create[create.index("-t") + 1], "side:")
        self.assertEqual(create[create.index("-n") + 1], "tmux-task")

    def test_split_direction_down_uses_vertical_flag(self):
        self.cut()
        self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--direction", "down", "--json",
            extra_env={"TMUX": "/tmp/fake-tmux,1,0"},
        )
        create = next(call for call in self.tmux_calls() if call[0] == "split-window")
        self.assertIn("-v", create)
        self.assertNotIn("-h", create)

    def test_unavailable_tmux_fails_cleanly_and_leaves_task_unlaunched(self):
        self.cut()
        for extra in ({}, {"FAKE_TMUX_SESSIONS": "other"}):
            with self.subTest(extra=extra):
                args = ["run", "tmux-task", "--backend", "tmux", "--json"]
                if extra:
                    args += ["--tmux-session", "missing"]
                done = self.run_cli(*args, extra_env=extra, check=False)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("tmux is unavailable", done.stderr + done.stdout)
                self.assertNotEqual(self.db_row()[0], "running")
                self.assertEqual(self.panes(), {})

    def test_pane_that_dies_at_launch_is_reported_and_task_not_running(self):
        self.cut()
        done = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json",
            extra_env={"TMUX": "/tmp/fake-tmux,1,0", "FAKE_TMUX_DIE_AT_CREATE": "1"}, check=False,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("No live claude process in tmux pane", done.stderr + done.stdout)
        self.assertNotEqual(self.db_row()[0], "running")
        probes = [call[0] for call in self.tmux_calls()]
        self.assertIn("display-message", probes)
        self.assertIn("list-panes", probes)
        self.assertIn("kill-pane", probes)

    def test_creation_failure_surfaces_tmux_error(self):
        self.cut()
        done = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json",
            extra_env={"TMUX": "/tmp/fake-tmux,1,0", "FAKE_TMUX_FAIL": "split-window"}, check=False,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("forced failure", done.stderr + done.stdout)

    def stop_payload(self):
        return json.dumps({"hook_event_name": "Stop"})

    def executor_env(self, **changes):
        base = {
            "OCX_ROLE": "executor", "OCX_PROJECT": "repo", "OCX_TASK_ID": "tmux-task",
            "PITLOOP_EXECUTOR_STOP_GRACE_SEC": "0",
        }
        return {**base, **changes}

    def launch_task(self):
        self.cut()
        self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json",
            extra_env={"TMUX": "/tmp/fake-tmux,1,0", "TMUX_PANE": "%1"},
        )
        project = self.db_project()
        return project

    def db_project(self):
        connection = sqlite3.connect(self.root / "ocx.db")
        try:
            return connection.execute(
                "SELECT project FROM tasks WHERE task_id = 'tmux-task'").fetchone()[0]
        finally:
            connection.close()

    def test_executor_stop_hook_wakes_tmux_planner_with_send_keys_then_enter(self):
        project = self.launch_task()
        pane_count_before = len(self.tmux_calls())
        env = self.executor_env(
            OCX_PROJECT=project, OCX_PLANNER_PANE="%1", TMUX_PANE="%2",
        )
        done = self.run_cli("hook-event", "--json", stdin=self.stop_payload(), extra_env=env)
        self.assertTrue(json.loads(done.stdout)["matched"])
        sent = [call for call in self.tmux_calls()[pane_count_before:] if call[0] == "send-keys"]
        self.assertEqual(len(sent), 2, sent)
        self.assertEqual(sent[0][:4], ["send-keys", "-t", "%1", "-l"])
        self.assertIn(f"[pitloop] {project}/tmux-task -> needs_you", sent[0][4])
        self.assertEqual(sent[1], ["send-keys", "-t", "%1", "Enter"])
        self.assertEqual(self.db_row()[0], "needs_you")

    def test_executor_in_planner_pane_never_pings_itself(self):
        project = self.launch_task()
        before = len(self.tmux_calls())
        env = self.executor_env(OCX_PROJECT=project, OCX_PLANNER_PANE="%1", TMUX_PANE="%1")
        self.run_cli("hook-event", "--json", stdin=self.stop_payload(), extra_env=env)
        self.assertEqual([c for c in self.tmux_calls()[before:] if c[0] == "send-keys"], [])
        self.assertEqual(self.db_row()[0], "needs_you")

    def test_persisted_planner_pane_is_used_when_hook_env_lacks_address(self):
        project = self.launch_task()
        before = len(self.tmux_calls())
        env = self.executor_env(OCX_PROJECT=project, TMUX_PANE="%2")
        self.run_cli("hook-event", "--json", stdin=self.stop_payload(), extra_env=env)
        sent = [c for c in self.tmux_calls()[before:] if c[0] == "send-keys"]
        self.assertEqual([c[2] for c in sent], ["%1", "%1"])

    def test_disabled_notify_sends_nothing(self):
        project = self.launch_task()
        before = len(self.tmux_calls())
        env = self.executor_env(
            OCX_PROJECT=project, OCX_PLANNER_PANE="%1", TMUX_PANE="%2", OCX_DISABLE_PLANNER_NOTIFY="1")
        self.run_cli("hook-event", "--json", stdin=self.stop_payload(), extra_env=env)
        self.assertEqual([c for c in self.tmux_calls()[before:] if c[0] == "send-keys"], [])

    def test_sync_fails_running_task_whose_tmux_pane_vanished(self):
        self.launch_task()
        pane = self.db_row()[2]
        state = json.loads(self.state.read_text())
        state["panes"].pop(pane)
        self.state.write_text(json.dumps(state))
        self.run_cli("status", "--json", extra_env={"TMUX": "/tmp/fake-tmux,1,0"})
        self.assertEqual(self.db_row()[0], "failed")
        self.assertIn("list-panes", [c[0] for c in self.tmux_calls()])


if __name__ == "__main__":
    unittest.main()
