"""End-to-end tmux backend tests: real CLI subprocesses against a hermetic fake tmux on PATH."""

import hashlib
import json
import os
from pathlib import Path
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest

SRC = Path(__file__).resolve().parents[1] / "src"

FAKE_TMUX = r'''#!__PY__
"""Hermetic fake tmux: per-server panes in JSON files, optional real execution of pane commands."""
import hashlib, json, os, subprocess, sys

args = sys.argv[1:]
explicit = None
if args[:1] == ["-S"]:
    explicit, args = args[1], args[2:]
if explicit:
    socket = explicit
elif os.environ.get("TMUX"):
    socket = os.environ["TMUX"].split(",")[0]
else:
    socket = os.environ.get("FAKE_TMUX_DEFAULT_SOCKET", "/tmp/fake-default.sock")
state_dir = os.environ["FAKE_TMUX_STATE"]
os.makedirs(state_dir, exist_ok=True)
state_path = os.path.join(state_dir, hashlib.md5(socket.encode()).hexdigest() + ".json")
with open(os.environ["FAKE_TMUX_LOG"], "a") as log:
    log.write(json.dumps({"explicit_socket": explicit, "socket": socket, "args": args}) + "\n")
try:
    with open(state_path) as handle:
        state = json.load(handle)
except FileNotFoundError:
    state = {"next": 1, "panes": {}}

def save():
    with open(state_path, "w") as handle:
        json.dump(state, handle)

def fail(message, code=1):
    sys.stderr.write(message + "\n")
    raise SystemExit(code)

def opt(flag):
    return args[args.index(flag) + 1] if flag in args else None

def render(fmt, pane, info):
    return (fmt.replace("#{pane_id}", pane).replace("#{pane_dead}", str(info["dead"]))
            .replace("#{pane_current_command}", info.get("command", "claude"))
            .replace("#{@pitloop_planner}", info.get("option", ""))
            .replace("#{socket_path}", "" if os.environ.get("FAKE_TMUX_NO_SOCKET_PATH") else socket))

if os.environ.get("FAKE_TMUX_FAIL") == (args[0] if args else ""):
    fail("fake tmux: forced failure")
cmd = args[0] if args else ""
if cmd in ("split-window", "new-window"):
    pane = "%" + str(state["next"])
    state["next"] += 1
    shell_command = args[-1]
    if os.environ.get("FAKE_TMUX_DIE_AT_CREATE") != "1":
        state["panes"][pane] = {"dead": 0, "cwd": opt("-c"), "cmd": shell_command, "keys": [], "command": "claude"}
    save()
    if os.environ.get("FAKE_TMUX_RUN_COMMAND") == "1":
        server_env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"),
                      "TMUX": socket + ",1,0", "TMUX_PANE": pane}
        server_env.update(json.loads(os.environ.get("FAKE_TMUX_SERVER_ENV", "{}")))
        subprocess.run(shell_command, shell=True, env=server_env, cwd=opt("-c"), check=False)
    if "-P" in args:
        print(pane)
elif cmd == "display-message":
    pane = opt("-t")
    if pane not in state["panes"]:
        fail("can't find pane: " + str(pane))
    print(render(args[-1], pane, state["panes"][pane]))
elif cmd == "list-panes":
    hook = os.environ.get("FAKE_TMUX_LIST_HOOK")
    if hook:
        subprocess.run([sys.executable, hook], check=False)
    for pane, info in state["panes"].items():
        print(render(opt("-F"), pane, info))
elif cmd == "kill-pane":
    state["panes"].pop(opt("-t"), None)
    save()
elif cmd == "send-keys":
    pane = opt("-t")
    if pane not in state["panes"]:
        fail("can't find pane: " + str(pane))
    state["panes"][pane]["keys"].append(args[args.index("-t") + 2:])
    save()
elif cmd == "has-session":
    if opt("-t") not in os.environ.get("FAKE_TMUX_SESSIONS", "").split(","):
        fail("can't find session: " + str(opt("-t")))
else:
    fail("fake tmux: unsupported command " + cmd)
'''.replace("__PY__", sys.executable)
FAKE_CLAUDE = "#!__PY__\nimport json, os, sys\nwith open(os.path.join(os.getcwd(), \".fake-claude-out.json\"), \"w\") as out:\n    json.dump({\"argv\": sys.argv[1:], \"env\": dict(os.environ), \"cwd\": os.getcwd()}, out)\n".replace("__PY__", sys.executable)

# Quotes, command substitution, backticks, pipes, redirects, and a newline: all must stay literal.
WEIRD_VALUE = (
    "odd dir/it's \"quoted\" $(touch pwned) " + chr(96) + "id" + chr(96) + "; && | > out\nsecond line\\n"
)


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
        self.state_dir = self.root / "tmux-state"
        self.log = self.root / "tmux.log"
        self.sock_a = str(self.root / "server-a.sock")
        self.sock_b = str(self.root / "server-b.sock")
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
            "FAKE_TMUX_STATE": str(self.state_dir),
            "FAKE_TMUX_LOG": str(self.log),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        self.git("init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("demo\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "init")
        # The planner's own pane, alive and running an agent, on server A.
        self.seed_pane(self.sock_a, "%1", "claude", next_id=10)

    # ---- plumbing -------------------------------------------------------------------
    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], env=self.env,
            capture_output=True, text=True, check=True, timeout=30,
        ).stdout.strip()

    def state_file(self, socket):
        return self.state_dir / (hashlib.md5(socket.encode()).hexdigest() + ".json")

    def seed_pane(self, socket, pane, command, next_id=None, option=""):
        path = self.state_file(socket)
        path.parent.mkdir(parents=True, exist_ok=True)
        state = json.loads(path.read_text()) if path.exists() else {"next": 1, "panes": {}}
        state["panes"][pane] = {"dead": 0, "cwd": None, "cmd": "", "keys": [], "command": command,
                                 "option": option}
        if next_id is not None:
            state["next"] = next_id
        path.write_text(json.dumps(state))

    def remove_pane(self, socket, pane):
        path = self.state_file(socket)
        state = json.loads(path.read_text())
        state["panes"].pop(pane)
        path.write_text(json.dumps(state))

    def panes(self, socket):
        path = self.state_file(socket)
        return json.loads(path.read_text())["panes"] if path.exists() else {}

    def tmux_env(self, socket=None, pane=None, **extra):
        env = {"TMUX": f"{socket or self.sock_a},1,0"}
        if pane:
            env["TMUX_PANE"] = pane
        env.update(extra)
        return env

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

    def tmux_logs(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines() if line]

    def tmux_calls(self):
        return [entry["args"] for entry in self.tmux_logs()]

    def sent_keys(self, since=0, socket=None):
        return [
            entry for entry in self.tmux_logs()[since:]
            if entry["args"][0] == "send-keys" and (socket is None or entry["socket"] == socket)
        ]

    def db_row(self, task_id="tmux-task"):
        connection = sqlite3.connect(self.root / "ocx.db")
        try:
            return connection.execute(
                "SELECT state, backend, herdr_pane_id, herdr_state, planner_pane_id, planner_session "
                "FROM tasks WHERE task_id = ?", (task_id,),
            ).fetchone()
        finally:
            connection.close()

    def db_value(self, sql, params=()):
        connection = sqlite3.connect(self.root / "ocx.db")
        try:
            return connection.execute(sql, params).fetchone()[0]
        finally:
            connection.close()

    def db_update(self, sql, params=()):
        connection = sqlite3.connect(self.root / "ocx.db")
        try:
            with connection:
                connection.execute(sql, params)
        finally:
            connection.close()

    def project(self):
        connection = sqlite3.connect(self.root / "ocx.db")
        try:
            return connection.execute(
                "SELECT project FROM tasks WHERE task_id = 'tmux-task'").fetchone()[0]
        finally:
            connection.close()

    def launch_task(self):
        """Cut and run a task from the planner pane %1 on server A; return the worker address."""
        self.cut()
        self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json",
            extra_env=self.tmux_env(pane="%1"),
        )
        return self.db_row()[2]

    def end_worker(self):
        """End the running tmux worker for real: its pane exits, then the normal reconcile sees it."""
        pane, _, socket = self.db_row()[2].partition("@")
        self.remove_pane(socket, pane)
        self.run_cli("status", "--json", extra_env=self.tmux_env(socket, pane="%1"))

    def active_bindings(self):
        return self.db_value("SELECT COUNT(*) FROM task_runtime_bindings WHERE status = 'active'")

    def worker_hook_env(self, pane="%10", socket=None, **changes):
        base = {
            "OCX_ROLE": "executor", "OCX_PROJECT": self.project(), "OCX_TASK_ID": "tmux-task",
            "PITLOOP_EXECUTOR_STOP_GRACE_SEC": "0",
            **self.tmux_env(socket, pane),
        }
        return {**base, **changes}

    STOP = json.dumps({"hook_event_name": "Stop"})

    # ---- launch ----------------------------------------------------------------------
    def test_run_backend_tmux_targets_server_by_socket_and_forwards_env(self):
        task = self.cut()
        env = self.tmux_env(
            pane="%1", OCX_PLANNER_PANE=WEIRD_VALUE, OCX_PLANNER_SESSION=WEIRD_VALUE,
            FAKE_TMUX_RUN_COMMAND="1", SECRET_TOKEN="must-not-leak")
        done = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--inline-prompt", "--json", extra_env=env)
        payload = json.loads(done.stdout)
        self.assertEqual(payload["backend"], "tmux")
        self.assertEqual(payload["pane_id"], f"%10@{self.sock_a}")
        self.assertEqual(payload["task"]["state"], "running")
        self.assertEqual(self.db_row()[:4], ("running", "tmux", f"%10@{self.sock_a}", "working"))

        create = next(e for e in self.tmux_logs() if e["args"][0] == "split-window")
        self.assertEqual(create["explicit_socket"], self.sock_a)
        args = create["args"]
        self.assertEqual(args[args.index("-F") + 1], "#{pane_id}")
        self.assertEqual(args[args.index("-c") + 1], task["worktree"])
        self.assertNotIn("-t", args)
        self.assertEqual(shlex.split(args[-1])[:2], ["sh", "-c"])
        for entry in self.tmux_logs():
            if entry["args"][0] in ("display-message", "list-panes"):
                self.assertEqual(entry["explicit_socket"], self.sock_a)

        # The fake server really ran the command with its own env: only quoted forwards arrive.
        record = json.loads((Path(task["worktree"]) / ".fake-claude-out.json").read_text())
        self.assertEqual(Path(record["cwd"]).resolve(), Path(task["worktree"]).resolve())
        self.assertEqual(record["env"]["OCX_TASK_ID"], "tmux-task")
        self.assertEqual(record["env"]["OCX_ROLE"], "executor")
        self.assertEqual(record["env"]["OCX_PLANNER_PANE"], WEIRD_VALUE)
        self.assertEqual(record["env"]["OCX_PLANNER_SESSION"], WEIRD_VALUE)
        self.assertEqual(record["env"]["TMUX_PANE"], "%10")
        self.assertNotIn("SECRET_TOKEN", record["env"])
        self.assertFalse((self.repo / "pwned").exists())
        self.assertFalse((Path(task["worktree"]) / "pwned").exists())

    def test_planner_address_records_pane_and_server_socket(self):
        self.launch_task()
        row = self.db_row()
        self.assertEqual((row[4], row[5]), ("%1", self.sock_a))

    def test_restricted_worker_gets_env_i_with_plan_env_and_no_server_secrets(self):
        task = self.cut()
        env = self.tmux_env(
            pane="%1", FAKE_TMUX_RUN_COMMAND="1", SECRET_TOKEN="client-secret",
            FAKE_TMUX_SERVER_ENV=json.dumps({
                "SERVER_SECRET_TOKEN": "contaminated", "AWS_SECRET_ACCESS_KEY": "contaminated",
                "npm_config_offline": "false", "PIP_NO_INDEX": "0", "UV_OFFLINE": "0",
            }))
        self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--restricted", "--inline-prompt",
            "--json", extra_env=env)
        create = next(c for c in self.tmux_calls() if c[0] == "split-window")
        inner = shlex.split(shlex.split(create[-1])[2])
        self.assertEqual(inner[:5], ["cd", task["worktree"], "&&", "exec", "env"])
        self.assertEqual(inner[5], "-i")
        record = json.loads((Path(task["worktree"]) / ".fake-claude-out.json").read_text())
        worker_env = record["env"]
        for name in ("SERVER_SECRET_TOKEN", "AWS_SECRET_ACCESS_KEY", "SECRET_TOKEN"):
            self.assertNotIn(name, worker_env)
        self.assertEqual(worker_env["npm_config_offline"], "true")
        self.assertEqual(worker_env["NPM_CONFIG_OFFLINE"], "true")
        self.assertEqual(worker_env["PIP_NO_INDEX"], "1")
        self.assertEqual(worker_env["UV_OFFLINE"], "1")
        self.assertEqual(worker_env["OCX_TASK_ID"], "tmux-task")
        self.assertEqual(worker_env["OCX_PLANNER_PANE"], "%1")
        self.assertEqual(worker_env["TMUX_PANE"], "%10")
        self.assertEqual(worker_env["TMUX"], f"{self.sock_a},1,0")

    def test_unrestricted_worker_keeps_server_env_but_still_gets_ocx(self):
        task = self.cut()
        env = self.tmux_env(
            pane="%1", FAKE_TMUX_RUN_COMMAND="1",
            FAKE_TMUX_SERVER_ENV=json.dumps({"SERVER_ONLY_MARKER": "kept"}))
        self.run_cli("run", "tmux-task", "--backend", "tmux", "--json", extra_env=env)
        record = json.loads((Path(task["worktree"]) / ".fake-claude-out.json").read_text())
        self.assertEqual(record["env"]["SERVER_ONLY_MARKER"], "kept")
        self.assertEqual(record["env"]["OCX_TASK_ID"], "tmux-task")

    def test_window_mode_named_session_without_tmux_env_learns_socket_from_tmux(self):
        self.cut()
        done = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--tmux-session", "demo-session",
            "--tmux-mode", "window", "--json",
            extra_env={"FAKE_TMUX_SESSIONS": "demo-session,other", "FAKE_TMUX_DEFAULT_SOCKET": self.sock_b},
        )
        payload = json.loads(done.stdout)
        self.assertEqual(payload["backend"], "tmux")
        self.assertTrue(payload["pane_id"].endswith(f"@{self.sock_b}"), payload["pane_id"])
        calls = self.tmux_calls()
        self.assertIn(["has-session", "-t", "demo-session"], calls)
        create = next(call for call in calls if call[0] == "new-window")
        self.assertEqual(create[create.index("-t") + 1], "demo-session:")
        self.assertEqual(create[create.index("-n") + 1], "tmux-task")

    def test_split_direction_down_uses_vertical_flag(self):
        self.cut()
        self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--direction", "down", "--json",
            extra_env=self.tmux_env())
        create = next(call for call in self.tmux_calls() if call[0] == "split-window")
        self.assertIn("-v", create)
        self.assertNotIn("-h", create)

    def test_unavailable_tmux_fails_cleanly_and_leaves_task_unlaunched(self):
        self.cut()
        for extra in ({}, {"FAKE_TMUX_SESSIONS": "other"}):
            with self.subTest(extra=extra):
                panes_before = {s: self.panes(s) for s in (self.sock_a, self.sock_b)}
                calls_before = len(self.tmux_logs())
                args = ["run", "tmux-task", "--backend", "tmux", "--json"]
                if extra:
                    args += ["--tmux-session", "missing"]
                done = self.run_cli(*args, extra_env=extra, check=False)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("tmux is unavailable", done.stderr + done.stdout)
                self.assertNotEqual(self.db_row()[0], "running")
                # No pane was created, probed, or killed: the inventory is exactly as it was.
                self.assertEqual({s: self.panes(s) for s in (self.sock_a, self.sock_b)}, panes_before)
                issued = [e["args"][0] for e in self.tmux_logs()[calls_before:]]
                for forbidden in ("split-window", "new-window", "kill-pane", "send-keys"):
                    self.assertNotIn(forbidden, issued)

    def test_pane_that_dies_at_launch_is_reported_and_task_not_running(self):
        self.cut()
        done = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json",
            extra_env=self.tmux_env(FAKE_TMUX_DIE_AT_CREATE="1"), check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("No live claude process in tmux pane", done.stderr + done.stdout)
        self.assertNotEqual(self.db_row()[0], "running")
        probes = [call[0] for call in self.tmux_calls()]
        for expected in ("display-message", "list-panes", "kill-pane"):
            self.assertIn(expected, probes)

    def test_creation_failure_surfaces_tmux_error(self):
        self.cut()
        done = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json",
            extra_env=self.tmux_env(FAKE_TMUX_FAIL="split-window"), check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("forced failure", done.stderr + done.stdout)

    def test_relaunch_is_refused_while_the_worker_lives_and_accepted_once_it_ended(self):
        self.launch_task()
        first = self.db_row()[2]
        self.assertEqual(self.active_bindings(), 1)
        # The first worker's pane is still alive: a second launch must be refused.
        refused = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json",
            extra_env=self.tmux_env(pane="%1"), check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("worker_already_live", refused.stderr + refused.stdout)
        self.assertEqual(self.db_row()[2], first)
        self.assertEqual(self.active_bindings(), 1)
        # The worker ends (no raw SQL): the reconcile fails the task and closes its binding.
        self.end_worker()
        self.assertEqual(self.db_row()[0], "failed")
        self.assertEqual(self.active_bindings(), 0)
        again = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json", extra_env=self.tmux_env(pane="%1"))
        second = json.loads(again.stdout)["pane_id"]
        self.assertNotEqual(second, first)
        self.assertEqual(self.db_row()[:3], ("running", "tmux", second))
        self.assertEqual(self.active_bindings(), 1)

    # ---- worker identity -------------------------------------------------------------
    HERDR_CLIENT_ENV = {
        "HERDR_PANE_ID": "w1:p2", "HERDR_SESSION": "demo-session", "HERDR_ENV": "1",
        "HERDR_SOCKET_PATH": "/run/herdr/side.sock",
    }

    def test_workers_never_inherit_a_herdr_pane_identity(self):
        task = self.cut()
        for restricted in (False, True):
            with self.subTest(restricted=restricted):
                out = Path(task["worktree"]) / ".fake-claude-out.json"
                out.unlink(missing_ok=True)
                if restricted:
                    self.end_worker()  # a real relaunch: the first worker's pane is gone
                env = self.tmux_env(
                    pane="%1", OCX_PLANNER_PANE="%1", OCX_PLANNER_SESSION=self.sock_a,
                    FAKE_TMUX_RUN_COMMAND="1", **self.HERDR_CLIENT_ENV,
                    FAKE_TMUX_SERVER_ENV=json.dumps(
                        {"HERDR_PANE_ID": "w9:p9", "HERDR_ENV": "1", "KEEP_ME": "yes"}))
                args = ["run", "tmux-task", "--backend", "tmux", "--inline-prompt", "--json"]
                if restricted:
                    args.append("--restricted")
                self.run_cli(*args, extra_env=env)
                worker = json.loads(out.read_text())["env"]
                for name in ("HERDR_PANE_ID", "HERDR_SESSION", "HERDR_ENV", "HERDR_SOCKET_PATH"):
                    self.assertNotIn(name, worker)
                self.assertEqual(worker["OCX_PLANNER_PANE"], "%1")
                self.assertEqual(worker["OCX_PLANNER_SESSION"], self.sock_a)
                self.assertRegex(worker["TMUX_PANE"], r"^%[0-9]+$")
                self.assertEqual(("KEEP_ME" in worker), not restricted)

    # ---- planner server resolution ---------------------------------------------------
    def test_explicit_planner_pane_without_session_is_pinned_to_the_planners_server(self):
        self.cut()
        self.seed_pane(self.sock_b, "%1", "claude", next_id=60)  # a decoy planner-looking pane on B
        self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json",
            extra_env=self.tmux_env(self.sock_a, pane="%9", OCX_PLANNER_PANE="%1"))
        row = self.db_row()
        self.assertEqual((row[4], row[5]), ("%1", self.sock_a))
        before = len(self.tmux_logs())
        # The worker's env carries the planner's socket, so its hook reaches A's %1, never B's.
        env = self.worker_hook_env(OCX_PLANNER_PANE="%1", OCX_PLANNER_SESSION=row[5])
        self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=env)
        sent = self.sent_keys(before)
        self.assertEqual(len(sent), 2)
        self.assertTrue(all(e["explicit_socket"] == self.sock_a for e in sent))
        self.assertEqual(self.panes(self.sock_b)["%1"]["keys"], [])

    def test_worker_env_for_an_explicit_planner_pane_gets_the_planners_socket(self):
        task = self.cut()
        self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json",
            extra_env=self.tmux_env(self.sock_b, pane="%9", OCX_PLANNER_PANE="%1",
                                    FAKE_TMUX_RUN_COMMAND="1"))
        record = json.loads((Path(task["worktree"]) / ".fake-claude-out.json").read_text())
        self.assertEqual(record["env"]["OCX_PLANNER_PANE"], "%1")
        self.assertEqual(record["env"]["OCX_PLANNER_SESSION"], self.sock_b)

    def test_hook_with_explicit_planner_pane_but_no_server_types_nothing(self):
        self.launch_task()
        before = len(self.tmux_logs())
        env = self.worker_hook_env(OCX_PLANNER_PANE="%1", OCX_PLANNER_SESSION="")
        self.db_update("UPDATE tasks SET planner_pane_id = NULL, planner_session = NULL")
        self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=env)
        self.assertEqual(self.sent_keys(before), [])

    def test_pwsh_nu_ssh_and_editors_are_refused_even_when_the_pane_is_marked(self):
        self.launch_task()
        for command in ("pwsh", "nu", "ssh", "vim", "2.1.5"):
            for option in ("", "1"):
                with self.subTest(command=command, option=option):
                    self.seed_pane(self.sock_a, "%1", command, option=option)
                    self.db_update("UPDATE tasks SET state = 'running' WHERE task_id = 'tmux-task'")
                    before = len(self.tmux_logs())
                    self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=self.worker_hook_env())
                    self.assertEqual(self.sent_keys(before), [])

    def test_marked_agent_pane_that_returns_to_a_shell_stops_receiving(self):
        self.launch_task()
        self.seed_pane(self.sock_a, "%1", "claude", option="1")
        before = len(self.tmux_logs())
        self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=self.worker_hook_env())
        self.assertEqual(len(self.sent_keys(before)), 2)
        for command in ("zsh", "ssh", "pwsh"):
            with self.subTest(command=command):
                self.seed_pane(self.sock_a, "%1", command, option="1")
                self.db_update("UPDATE tasks SET state = 'running' WHERE task_id = 'tmux-task'")
                before = len(self.tmux_logs())
                self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=self.worker_hook_env())
                self.assertEqual(self.sent_keys(before), [])

    def _executor_launch_with_explicit_planner_pane(self, ambient):
        # %1 exists on both servers; the executor may not guess which one is the planner's.
        self.seed_pane(self.sock_a, "%1", "claude")
        self.seed_pane(self.sock_b, "%1", "claude", next_id=60)
        self.cut()
        self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json",
            extra_env=self.tmux_env(ambient, pane="%9", OCX_PLANNER_PANE="%1", OCX_ROLE="executor"))
        row = self.db_row()
        self.assertEqual((row[4], row[5] or ""), ("%1", ""))
        pane, _, socket_of_worker = row[2].partition("@")
        self.assertEqual(socket_of_worker, ambient)  # the worker was launched on the ambient server
        before = len(self.tmux_logs())
        env = self.worker_hook_env(
            pane=pane, socket=socket_of_worker, OCX_PLANNER_PANE="%1", OCX_PLANNER_SESSION="")
        done = self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=env)
        self.assertTrue(json.loads(done.stdout)["matched"])
        self.assertEqual(self.db_row()[0], "needs_you")  # the hook was accepted, then nothing was typed
        self.assertEqual(self.sent_keys(before), [])
        for socket in (self.sock_a, self.sock_b):
            self.assertEqual(self.panes(socket)["%1"]["keys"], [])

    def test_executor_launch_on_server_a_never_infers_it_for_an_explicit_planner_pane(self):
        self._executor_launch_with_explicit_planner_pane(self.sock_a)

    def test_executor_launch_on_server_b_never_infers_it_for_an_explicit_planner_pane(self):
        self._executor_launch_with_explicit_planner_pane(self.sock_b)

    def test_unrestricted_worker_never_inherits_a_stale_planner_address_from_the_server(self):
        task = self.cut()
        out = Path(task["worktree"]) / ".fake-claude-out.json"
        self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--inline-prompt", "--json",
            extra_env=self.tmux_env(
                self.sock_b, pane="%9", OCX_ROLE="executor", FAKE_TMUX_RUN_COMMAND="1",
                FAKE_TMUX_SERVER_ENV=json.dumps({
                    "OCX_PLANNER_PANE": "%1", "OCX_PLANNER_SESSION": self.sock_a, "KEEP_ME": "yes"})))
        worker = json.loads(out.read_text())["env"]
        self.assertNotIn("OCX_PLANNER_PANE", worker)  # nothing resolved one, and the server's is dropped
        self.assertNotIn("OCX_PLANNER_SESSION", worker)
        self.assertEqual(worker["KEEP_ME"], "yes")  # unrestricted workers still keep the server env
        row = self.db_row()
        self.assertEqual(row[4:], (None, None))
        pane, _, socket = row[2].partition("@")
        before = len(self.tmux_logs())
        done = self.run_cli(
            "hook-event", "--json", stdin=self.STOP,
            extra_env=self.worker_hook_env(pane=pane, socket=socket))
        self.assertTrue(json.loads(done.stdout)["matched"])
        # The fake worker committed, so the accepted Stop is ready_to_merge, not still running.
        self.assertEqual(self.db_row()[0], "ready_to_merge")
        self.assertEqual(self.sent_keys(before), [])
        for server in (self.sock_a, self.sock_b):
            self.assertTrue(all(p["keys"] == [] for p in self.panes(server).values()))

    def test_executor_restating_the_planner_pane_keeps_the_saved_server(self):
        self.launch_task()  # saves ("%1", socket A) from the planner
        self.end_worker()  # a real relaunch: the first worker's pane is gone
        self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json",
            extra_env=self.tmux_env(self.sock_b, pane="%9", OCX_PLANNER_PANE="%1", OCX_ROLE="executor"))
        row = self.db_row()
        self.assertEqual((row[4], row[5]), ("%1", self.sock_a))

    # ---- bare / ambiguous addresses --------------------------------------------------
    def test_outside_tmux_launch_with_failed_display_message_stores_a_qualified_address(self):
        self.cut()
        # Server A also owns a %10; the new worker lands on B (the default server) as %10 too.
        self.seed_pane(self.sock_a, "%10", "claude")
        self.seed_pane(self.sock_b, "%1", "claude", next_id=10)
        done = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--tmux-session", "demo-session", "--json",
            extra_env={"FAKE_TMUX_SESSIONS": "demo-session", "FAKE_TMUX_DEFAULT_SOCKET": self.sock_b,
                       "FAKE_TMUX_FAIL": "display-message"})
        address = json.loads(done.stdout)["pane_id"]
        self.assertEqual(address, f"%10@{self.sock_b}")
        self.assertEqual(self.db_row()[2], address)
        subs = [c[0] for c in self.tmux_calls()]
        self.assertIn("display-message", subs)
        self.assertIn("list-panes", subs)
        # Reconcile looks at B only: the worker is alive there even though A's %10 is gone.
        self.remove_pane(self.sock_a, "%10")
        self.run_cli("status", "--json", extra_env={"FAKE_TMUX_DEFAULT_SOCKET": self.sock_a})
        self.assertEqual(self.db_row()[0], "running")

    def test_launch_is_cancelled_when_no_probe_can_name_the_server(self):
        self.cut()
        done = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--tmux-session", "demo-session", "--json",
            extra_env={"FAKE_TMUX_SESSIONS": "demo-session", "FAKE_TMUX_DEFAULT_SOCKET": self.sock_b,
                       "FAKE_TMUX_FAIL": "display-message", "FAKE_TMUX_NO_SOCKET_PATH": "1"},
            check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("Could not determine which tmux server owns pane", done.stderr + done.stdout)
        self.assertNotEqual(self.db_row()[0], "running")
        self.assertEqual(self.panes(self.sock_b), {})  # the stray pane was killed

    def test_hook_without_a_server_is_ignored_rather_than_matched_loosely(self):
        self.launch_task()
        before = len(self.tmux_logs())
        env = self.worker_hook_env(pane="%10")
        env.pop("TMUX")
        done = self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env={**env, "TMUX": ""})
        self.assertFalse(json.loads(done.stdout)["matched"])
        self.assertEqual(self.db_row()[0], "running")
        self.assertEqual(self.sent_keys(before), [])

    # ---- dry-run ownership -----------------------------------------------------------
    def test_dry_run_never_writes_planner_owner_and_real_run_claims_it(self):
        self.cut()
        self.assertEqual(self.db_row()[4:], (None, None))
        preview = self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--dry-run", "--json",
            extra_env=self.tmux_env(pane="%1"))
        self.assertEqual(json.loads(preview.stdout)["task_id"], "tmux-task")
        self.assertEqual(self.db_row()[4:], (None, None))
        self.assertNotEqual(self.db_row()[0], "running")
        self.run_cli(
            "run", "tmux-task", "--backend", "tmux", "--json", extra_env=self.tmux_env(pane="%2"))
        row = self.db_row()
        self.assertEqual((row[4], row[5]), ("%2", self.sock_a))

    # ---- planner wake-up -------------------------------------------------------------
    def test_executor_stop_hook_wakes_tmux_planner_via_its_server_socket(self):
        address = self.launch_task()
        before = len(self.tmux_logs())
        done = self.run_cli(
            "hook-event", "--json", stdin=self.STOP, extra_env=self.worker_hook_env())
        self.assertTrue(json.loads(done.stdout)["matched"])
        logs = self.tmux_logs()[before:]
        self.assertEqual([e["args"][0] for e in logs], ["display-message", "send-keys", "send-keys"])
        self.assertTrue(all(e["explicit_socket"] == self.sock_a for e in logs))
        typed, enter = logs[1]["args"], logs[2]["args"]
        self.assertEqual(typed[:4], ["send-keys", "-t", "%1", "-l"])
        self.assertIn(f"[pitloop] {self.project()}/tmux-task -> needs_you", typed[4])
        self.assertEqual(enter, ["send-keys", "-t", "%1", "Enter"])
        self.assertEqual(self.db_row()[0], "needs_you")
        self.assertEqual(address, f"%10@{self.sock_a}")

    def test_planner_pane_that_is_not_a_coding_agent_is_never_typed_into(self):
        self.launch_task()
        for command in ("zsh", "bash", "-zsh", "login", "pwsh", "nu", "ssh", "vim", "python3", "node", ""):
            with self.subTest(command=command):
                self.seed_pane(self.sock_a, "%1", command)
                before = len(self.tmux_logs())
                self.db_update("UPDATE tasks SET state = 'running' WHERE task_id = 'tmux-task'")
                self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=self.worker_hook_env())
                self.assertEqual(self.sent_keys(before), [])
                self.assertIn("display-message", [e["args"][0] for e in self.tmux_logs()[before:]])

    def test_dead_or_missing_planner_pane_is_not_typed_into(self):
        self.launch_task()
        self.remove_pane(self.sock_a, "%1")
        before = len(self.tmux_logs())
        self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=self.worker_hook_env())
        self.assertEqual(self.sent_keys(before), [])

    def test_executor_in_planner_pane_never_pings_itself(self):
        self.launch_task()
        before = len(self.tmux_logs())
        env = self.worker_hook_env(OCX_PLANNER_PANE="%10", OCX_PLANNER_SESSION=self.sock_a)
        self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=env)
        self.assertEqual(self.sent_keys(before), [])
        self.assertEqual(self.db_row()[0], "needs_you")

    def test_overlapping_pane_ids_on_two_servers_ping_the_planner_server_only(self):
        self.launch_task()
        # Server B has a %10 too, running an agent; server A's %1 is the persisted planner.
        self.seed_pane(self.sock_b, "%10", "claude", next_id=50)
        self.seed_pane(self.sock_b, "%1", "claude")
        before = len(self.tmux_logs())
        env = self.worker_hook_env(OCX_PLANNER_PANE="%10", OCX_PLANNER_SESSION=self.sock_b)
        self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=env)
        sent = self.sent_keys(before)
        self.assertEqual(len(sent), 2)
        self.assertTrue(all(e["explicit_socket"] == self.sock_b for e in sent))
        self.assertEqual(sent[0]["args"][2], "%10")
        self.assertEqual(self.panes(self.sock_a)["%10"]["keys"], [])
        self.assertEqual(len(self.panes(self.sock_b)["%10"]["keys"]), 2)

    def test_persisted_planner_pane_is_used_when_hook_env_lacks_address(self):
        self.launch_task()
        before = len(self.tmux_logs())
        self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=self.worker_hook_env())
        self.assertEqual([e["args"][2] for e in self.sent_keys(before)], ["%1", "%1"])

    def test_disabled_notify_sends_nothing(self):
        self.launch_task()
        before = len(self.tmux_logs())
        env = self.worker_hook_env(
            OCX_PLANNER_PANE="%1", OCX_PLANNER_SESSION=self.sock_a, OCX_DISABLE_PLANNER_NOTIFY="1")
        self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=env)
        self.assertEqual(self.sent_keys(before), [])

    # ---- stale hooks -----------------------------------------------------------------
    def test_delayed_hooks_from_a_replaced_pane_are_rejected(self):
        self.launch_task()
        replacement = f"%11@{self.sock_a}"
        self.seed_pane(self.sock_a, "%11", "claude")
        self.db_update("UPDATE tasks SET herdr_pane_id = ? WHERE task_id = 'tmux-task'", (replacement,))
        before = len(self.tmux_logs())
        for payload in (self.STOP, json.dumps({"hook_event_name": "SessionEnd", "reason": "other"})):
            self.run_cli("hook-event", "--json", stdin=payload, extra_env=self.worker_hook_env(pane="%10"))
        row = self.db_row()
        self.assertEqual((row[0], row[2]), ("running", replacement))
        self.assertEqual(self.sent_keys(before), [])
        # The replacement's own hook is accepted.
        self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=self.worker_hook_env(pane="%11"))
        self.assertEqual(self.db_row()[0], "needs_you")
        self.assertEqual(len(self.sent_keys(before)), 2)

    def test_session_end_from_the_live_pane_clears_its_address(self):
        self.launch_task()
        payload = json.dumps({"hook_event_name": "SessionEnd", "reason": "other"})
        self.run_cli("hook-event", "--json", stdin=payload, extra_env=self.worker_hook_env())
        row = self.db_row()
        self.assertEqual((row[2], row[3]), (None, "closed"))
        self.assertNotEqual(row[0], "running")

    def test_hook_from_a_different_server_with_the_same_pane_id_is_rejected(self):
        self.launch_task()
        before = len(self.tmux_logs())
        env = self.worker_hook_env(pane="%10", socket=self.sock_b)
        self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=env)
        self.assertEqual(self.db_row()[0], "running")
        self.assertEqual(self.sent_keys(before), [])

    # ---- reconcile -------------------------------------------------------------------
    def test_status_fails_running_task_whose_pane_vanished_on_its_own_server(self):
        self.launch_task()
        self.remove_pane(self.sock_a, "%10")
        self.run_cli("status", "--json", extra_env=self.tmux_env(self.sock_b))
        self.assertEqual(self.db_row()[0], "failed")
        lists = [e for e in self.tmux_logs() if e["args"][0] == "list-panes"]
        self.assertTrue(lists and all(e["explicit_socket"] == self.sock_a for e in lists))

    def test_status_keeps_needs_you_and_its_reason_but_clears_a_vanished_pane(self):
        address = self.launch_task()
        self.run_cli("hook-event", "--json", stdin=self.STOP, extra_env=self.worker_hook_env())
        self.assertEqual(self.db_row()[0], "needs_you")
        reason = self.db_value("SELECT reason FROM tasks WHERE task_id = 'tmux-task'")
        self.assertTrue(reason)
        self.assertEqual(self.db_row()[2], address)
        self.remove_pane(self.sock_a, "%10")
        self.run_cli("status", "--json", extra_env=self.tmux_env(self.sock_b))
        row = self.db_row()
        self.assertEqual((row[0], row[2], row[3]), ("needs_you", None, "closed"))
        self.assertEqual(self.db_value("SELECT reason FROM tasks WHERE task_id = 'tmux-task'"), reason)
        self.assertIsNone(self.db_value("SELECT completed_at FROM tasks WHERE task_id = 'tmux-task'"))
        events = self.db_value("SELECT COUNT(*) FROM task_events WHERE task_id = 'tmux-task' AND source = 'reconcile:tmux'")
        self.assertEqual(events, 1)
        self.run_cli("status", "--json", extra_env=self.tmux_env(self.sock_b))  # idempotent
        self.assertEqual(self.db_row()[0], "needs_you")

    def test_same_pane_id_alive_on_another_server_does_not_keep_a_dead_task_alive(self):
        self.launch_task()
        self.remove_pane(self.sock_a, "%10")
        self.seed_pane(self.sock_b, "%10", "claude")
        self.run_cli("status", "--json", extra_env=self.tmux_env(self.sock_b))
        self.assertEqual(self.db_row()[0], "failed")

    def test_status_keeps_task_alive_when_its_pane_is_live_on_its_server(self):
        self.launch_task()
        self.seed_pane(self.sock_b, "%77", "claude")
        self.run_cli("status", "--json", extra_env=self.tmux_env(self.sock_b))
        self.assertEqual(self.db_row()[0], "running")

    def test_unknown_server_ownership_is_never_reconciled_destructively(self):
        self.launch_task()
        self.db_update("UPDATE tasks SET herdr_pane_id = '%10' WHERE task_id = 'tmux-task'")
        self.remove_pane(self.sock_a, "%10")
        self.run_cli("status", "--json", extra_env=self.tmux_env(self.sock_a))
        row = self.db_row()
        self.assertEqual((row[0], row[2]), ("running", "%10"))
        self.assertNotIn("list-panes", [c[0] for c in self.tmux_calls()])

    def test_unreachable_server_does_not_fail_tasks(self):
        self.launch_task()
        self.run_cli(
            "status", "--json",
            extra_env=self.tmux_env(FAKE_TMUX_FAIL="list-panes"))
        self.assertEqual(self.db_row()[0], "running")

    def test_paneless_inplace_replacement_during_probe_is_not_failed_by_stale_view(self):
        self.launch_task()
        self.remove_pane(self.sock_a, "%10")
        hook = self.root / "swap_inplace.py"
        hook.write_text(textwrap.dedent(f"""
            import sqlite3
            connection = sqlite3.connect({str(self.root / "ocx.db")!r}, timeout=10)
            with connection:
                connection.execute(
                    "UPDATE tasks SET backend = 'inplace', herdr_pane_id = NULL, state = 'running', "
                    "herdr_state = NULL WHERE task_id = 'tmux-task'")
        """))
        self.run_cli(
            "status", "--json", extra_env=self.tmux_env(FAKE_TMUX_LIST_HOOK=str(hook)))
        row = self.db_row()
        self.assertEqual((row[0], row[1], row[2]), ("running", "inplace", None))
        events = sqlite3.connect(self.root / "ocx.db").execute(
            "SELECT source FROM task_events WHERE task_id = 'tmux-task'").fetchall()
        self.assertNotIn(("reconcile:tmux",), events)

    def test_state_change_between_probe_and_write_is_not_overwritten(self):
        self.launch_task()
        self.remove_pane(self.sock_a, "%10")
        hook = self.root / "swap_state.py"
        hook.write_text(textwrap.dedent(f"""
            import sqlite3
            connection = sqlite3.connect({str(self.root / "ocx.db")!r}, timeout=10)
            with connection:
                connection.execute("UPDATE tasks SET state = 'needs_you' WHERE task_id = 'tmux-task'")
        """))
        self.run_cli(
            "status", "--json", extra_env=self.tmux_env(FAKE_TMUX_LIST_HOOK=str(hook)))
        self.assertEqual(self.db_row()[0], "needs_you")

    def test_replacement_worker_installed_during_probe_is_not_failed_by_stale_view(self):
        self.launch_task()
        self.remove_pane(self.sock_a, "%10")  # the old worker's pane is gone
        replacement = f"%20@{self.sock_a}"
        hook = self.root / "swap_worker.py"
        hook.write_text(textwrap.dedent(f"""
            import sqlite3
            connection = sqlite3.connect({str(self.root / "ocx.db")!r}, timeout=10)
            with connection:
                connection.execute(
                    "UPDATE tasks SET herdr_pane_id = ?, state = 'running' WHERE task_id = 'tmux-task'",
                    ({replacement!r},))
        """))
        self.run_cli(
            "status", "--json",
            extra_env=self.tmux_env(FAKE_TMUX_LIST_HOOK=str(hook)))
        row = self.db_row()
        self.assertEqual((row[0], row[2]), ("running", replacement))


if __name__ == "__main__":
    unittest.main()
