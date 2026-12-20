"""v1.2 wiring: planner return address, review-verdict wake-up, explicit-config scope wiring."""

from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from unittest.mock import Mock, patch

from ocx import cli, mcp_server
from ocx.contracts import build_contract
from ocx.critic import run_critic_review
from ocx.hooks import (
    HookAction, _herdr_pane_is_idle, flush_pending_planner_pings, notify_planner_pane,
    notify_planner_review_verdict, planner_owner_from_env, process_hook_stdin, resolve_review_planner,
)
from ocx.mcp_server import PitloopMcpServer
from ocx.schema import SQLITE_DDL, CriticReport, default_db_path
from ocx.state_machine import TaskStateMachine, set_task_planner_owner
from tests._isolation import LedgerOpenSpy
from tests._pitloop_shim import install_pitloop_shim_for_module


def setUpModule() -> None:
    # CI has no installed `pitloop`; the launcher resolver needs a resolvable name (test-only shim).
    install_pitloop_shim_for_module()
    # The outer shell may disable planner notification; these tests exercise the enabled path.
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    for name in ("OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_DISABLE_PLANNER_NOTIFY"):
        os.environ.pop(name, None)


def verified(inner):
    """Wrap a prompt runner so the live `herdr pane get` identity check answers "claude".

    Everything else goes to `inner`, so call-count assertions still see only the prompt.
    """
    def run(command, *args, **kwargs):
        if list(command)[-3:-1] == ["pane", "get"]:
            body = {"result": {"pane": {"pane_id": command[-1], "agent": "claude", "agent_status": "idle"}}}
            return subprocess.CompletedProcess(command, 0, json.dumps(body), "")
        return inner(command, *args, **kwargs)

    return run


GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}
PLANNER_ENV_NAMES = (
    "OCX_PLANNER_PANE", "OCX_PLANNER_SESSION", "HERDR_PANE_ID", "HERDR_SESSION",
    "OCX_DISABLE_PLANNER_NOTIFY", "OCX_ROLE",
)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


def herdr_only(herdr: Mock):
    """Replacement for subprocess.run that fakes herdr calls and lets git run for real."""
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        if command and command[0] == "herdr":
            return herdr(command, *args, **kwargs)
        return real_run(command, *args, **kwargs)

    return run


def clean_env(**extra: str) -> dict[str, str]:
    """Environment overrides that also blank any planner address inherited from the shell."""
    return {**{name: "" for name in PLANNER_ENV_NAMES}, **extra}


def sqlite_rows(db: Path, sql: str, params: tuple = ()) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql, params).fetchall()


def make_task(machine: TaskStateMachine, project: str = "repo-alpha", task_id: str = "task-001"):
    return machine.create_task(build_contract(
        task_id=task_id, project=project, repo_root="/work/repo-alpha",
        goal="planner owner test", base_ref="main", base_sha="a" * 40, branch=f"ocx/{task_id}",
        worktree=f"/work/repo-alpha/.claude/worktrees/{task_id}", tier=2, executor="claude",
    ))


class PlannerOwnerStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db, self.state = self.root / "ocx.db", self.root / "state.json"

    def columns(self) -> set[str]:
        return {row[1] for row in sqlite_rows(self.db, "PRAGMA table_info(tasks)")}

    def test_new_database_has_columns_and_defaults_to_none(self) -> None:
        with TaskStateMachine(self.db, self.state) as machine:
            task = make_task(machine)
            self.assertIsNone(task.planner_pane_id)
            self.assertIsNone(task.planner_session)
            self.assertIn("planner_pane_id", task.to_dict())
        self.assertTrue({"planner_pane_id", "planner_session"} <= self.columns())

    def test_legacy_database_is_migrated_idempotently(self) -> None:
        legacy = SQLITE_DDL.replace("    planner_pane_id TEXT,\n    planner_session TEXT,\n", "")
        self.assertNotEqual(legacy, SQLITE_DDL)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(legacy)
            conn.execute(
                "INSERT INTO tasks (project, task_id, repo_root, branch, base_ref, goal, created_at, updated_at) "
                "VALUES ('p', 't', '/r', 'b', 'main', 'g', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
            )
            conn.commit()
        self.assertNotIn("planner_pane_id", self.columns())
        for _ in range(2):  # second open must not fail on duplicate columns
            with TaskStateMachine(self.db, self.state) as machine:
                task = machine.get_task("p", "t")
                self.assertIsNone(task.planner_pane_id)
        self.assertTrue({"planner_pane_id", "planner_session"} <= self.columns())

    def test_set_owner_persists_and_survives_transitions(self) -> None:
        with TaskStateMachine(self.db, self.state) as machine:
            make_task(machine)
            self.assertTrue(set_task_planner_owner(
                machine.connection, "repo-alpha", "task-001",
                planner_pane_id="w9:p10", planner_session="demo-session",
            ))
            machine.transition_task("repo-alpha", "task-001", "running", source="run")
            task = machine.get_task("repo-alpha", "task-001")
            self.assertEqual((task.planner_pane_id, task.planner_session), ("w9:p10", "demo-session"))
        rows = sqlite_rows(self.db, "SELECT planner_pane_id, planner_session FROM tasks")
        self.assertEqual(rows, [("w9:p10", "demo-session")])

    def test_blank_pane_never_erases_a_known_owner(self) -> None:
        with TaskStateMachine(self.db, self.state) as machine:
            make_task(machine)
            conn = machine.connection
            set_task_planner_owner(conn, "repo-alpha", "task-001", planner_pane_id="w9:p10", planner_session="demo-session")
            self.assertFalse(set_task_planner_owner(
                conn, "repo-alpha", "task-001", planner_pane_id="  ", planner_session="other"))
            self.assertFalse(set_task_planner_owner(
                conn, "repo-alpha", "task-001", planner_pane_id=None, planner_session=None))
            self.assertFalse(set_task_planner_owner(
                conn, "repo-alpha", "ghost", planner_pane_id="w1:p9", planner_session=None))
            task = machine.get_task("repo-alpha", "task-001")
            self.assertEqual((task.planner_pane_id, task.planner_session), ("w9:p10", "demo-session"))
            set_task_planner_owner(conn, "repo-alpha", "task-001", planner_pane_id="w2:p1", planner_session="")
            task = machine.get_task("repo-alpha", "task-001")
            self.assertEqual((task.planner_pane_id, task.planner_session), ("w2:p1", None))

    def test_read_only_legacy_database_does_not_raise(self) -> None:
        legacy = SQLITE_DDL.replace("    planner_pane_id TEXT,\n    planner_session TEXT,\n", "")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(legacy)
        with closing(sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)) as conn:
            self.assertFalse(set_task_planner_owner(
                conn, "p", "t", planner_pane_id="w9:p10", planner_session="demo-session"))

    def test_owner_from_env_prefers_explicit_planner_address(self) -> None:
        env = {"OCX_PLANNER_PANE": "w9:p10", "HERDR_PANE_ID": "w2:p7", "HERDR_SESSION": "pool"}
        self.assertEqual(planner_owner_from_env(env), ("w9:p10", ""))  # pool session is never mixed in
        env["OCX_PLANNER_SESSION"] = "demo-session"
        self.assertEqual(planner_owner_from_env(env), ("w9:p10", "demo-session"))
        self.assertEqual(
            planner_owner_from_env({"HERDR_PANE_ID": "w2:p7", "HERDR_SESSION": "main"}), ("w2:p7", "main"))
        self.assertEqual(planner_owner_from_env({}), ("", ""))

    def test_resolve_review_planner_order(self) -> None:
        persisted = Mock(planner_pane_id="w9:p10", planner_session="demo-session")
        env = {"OCX_PLANNER_PANE": "w3:p3", "OCX_PLANNER_SESSION": "e", "HERDR_PANE_ID": "w4:p4"}
        self.assertEqual(resolve_review_planner(persisted, env), ("w9:p10", "demo-session"))
        bare = Mock(planner_pane_id=None, planner_session=None)
        self.assertEqual(resolve_review_planner(bare, env), ("w3:p3", "e"))
        self.assertEqual(resolve_review_planner(bare, {"HERDR_PANE_ID": "w4:p4", "HERDR_SESSION": "h"}), ("w4:p4", "h"))
        self.assertEqual(resolve_review_planner(bare, {}), ("", ""))

    def test_persist_helper_captures_env_and_is_fail_open(self) -> None:
        with TaskStateMachine(self.db, self.state) as machine:
            make_task(machine)
            with patch.dict(os.environ, clean_env()):
                cli._persist_planner_owner(machine, "repo-alpha", "task-001")  # no address: no-op
                self.assertIsNone(machine.get_task("repo-alpha", "task-001").planner_pane_id)
            with patch.dict(os.environ, clean_env(HERDR_PANE_ID="w9:p10", HERDR_SESSION="demo-session")):
                cli._persist_planner_owner(machine, "repo-alpha", "task-001")
            task = machine.get_task("repo-alpha", "task-001")
            self.assertEqual((task.planner_pane_id, task.planner_session), ("w9:p10", "demo-session"))
            # An executor launched from a pool pane inherits OCX_PLANNER_PANE, which must win.
            with patch.dict(os.environ, clean_env(
                    OCX_PLANNER_PANE="w1:p3H", OCX_PLANNER_SESSION="demo-session", HERDR_PANE_ID="w2:pool")):
                cli._persist_planner_owner(machine, "repo-alpha", "task-001")
            self.assertEqual(machine.get_task("repo-alpha", "task-001").planner_pane_id, "w1:p3H")
            with patch.dict(os.environ, clean_env(HERDR_PANE_ID="w9:p9")), \
                    patch.object(cli, "set_task_planner_owner", side_effect=RuntimeError("boom")):
                cli._persist_planner_owner(machine, "repo-alpha", "task-001")  # must not raise


class StopHookFallbackTests(unittest.TestCase):
    EXECUTOR_ENV = {
        "OCX_ROLE": "executor", "OCX_PROJECT": "repo-alpha", "OCX_TASK_ID": "task-001",
        "HERDR_PANE_ID": "w1:p5",
    }

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.db, self.state = root / "ocx.db", root / "state.json"
        with TaskStateMachine(self.db, self.state) as machine:
            make_task(machine)
            machine.transition_task(
                "repo-alpha", "task-001", "running", source="run", herdr_pane_id="w1:p5", herdr_state="working")

    def set_owner(self, pane: str, session: str) -> None:
        with TaskStateMachine(self.db, self.state) as machine:
            set_task_planner_owner(
                machine.connection, "repo-alpha", "task-001", planner_pane_id=pane, planner_session=session)

    def stop(self, env: dict[str, str]) -> Mock:
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        process_hook_stdin(
            '{"hook_event_name":"Stop"}', env=env, db_path=self.db, state_path=self.state,
            notify_runner=verified(runner))
        return runner

    def test_persisted_owner_is_used_when_env_address_is_absent(self) -> None:
        self.set_owner("w9:p10", "demo-session")
        runner = self.stop(dict(self.EXECUTOR_ENV))
        runner.assert_called_once()
        command = runner.call_args[0][0]
        self.assertEqual(command[:6], ["herdr", "--session", "demo-session", "agent", "prompt", "w9:p10"])
        self.assertIn("-> ready_to_merge", command[6])

    def test_env_address_wins_over_persisted_owner(self) -> None:
        self.set_owner("w9:p10", "demo-session")
        runner = self.stop({**self.EXECUTOR_ENV, "OCX_PLANNER_PANE": "w3:p3", "OCX_PLANNER_SESSION": "env"})
        self.assertEqual(runner.call_args[0][0][:6], ["herdr", "--session", "env", "agent", "prompt", "w3:p3"])

    def test_persisted_owner_never_self_pings(self) -> None:
        self.set_owner("w1:p5", "demo-session")  # the executor's own pane
        self.stop(dict(self.EXECUTOR_ENV)).assert_not_called()

    def test_no_owner_anywhere_does_not_ping(self) -> None:
        self.stop(dict(self.EXECUTOR_ENV)).assert_not_called()

    def test_notify_planner_pane_direct_fallback(self) -> None:
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        action = HookAction("p", "t", "ready_to_merge", "s", "done", None, None)
        self.assertTrue(notify_planner_pane(
            action, {"HERDR_PANE_ID": "w1:p5"}, runner=verified(runner), fallback_owner=("w9:p10", "")))
        self.assertEqual(runner.call_args[0][0][:4], ["herdr", "agent", "prompt", "w9:p10"])
        self.assertFalse(notify_planner_pane(action, {"HERDR_PANE_ID": "w1:p5"}, runner=runner, fallback_owner=("", "")))


class VerdictWakeupTests(unittest.TestCase):
    KWARGS = dict(
        project="proj", task_id="t1", round_num=2, verdict="approve", blockers=0, notes=3,
        to_state="ready_to_merge", planner_pane="p-9", planner_session="sess",
    )

    def setUp(self) -> None:
        # A queued ping for an unknown task counts as stale when a profile database exists, so the
        # lookup is pointed at a database that does not exist (hermetic: never the real profile DB).
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.absent_db = str(Path(directory.name) / "absent.db")
        patcher = patch.dict(os.environ, {"OCX_DB_PATH": self.absent_db})
        patcher.start()
        self.addCleanup(patcher.stop)

    class Runner:
        """Records herdr calls; answers 'pane get' with a configurable agent status."""

        def __init__(self, status="idle", get_returncode=0, get_stdout=None):
            self.calls = []
            self.status, self.get_returncode, self.get_stdout = status, get_returncode, get_stdout

        def __call__(self, command, **kwargs):
            self.calls.append(command)
            if "pane" in command and "get" in command:
                out = self.get_stdout
                if out is None:
                    out = json.dumps({"result": {"pane": {
                        "pane_id": command[-1], "agent": "claude", "agent_status": self.status}}})
                return subprocess.CompletedProcess(command, self.get_returncode, out, "")
            return subprocess.CompletedProcess(command, 0, "", "")

        def prompts(self):
            return [c for c in self.calls if "prompt" in c]

    def test_different_pane_always_notifies_without_idle_probe(self) -> None:
        probe = Mock(return_value=False)
        runner = self.Runner()
        self.assertTrue(notify_planner_review_verdict(
            **self.KWARGS, current_pane="p-1", runner=runner, is_pane_idle_fn=probe))
        probe.assert_not_called()
        self.assertEqual(len(runner.prompts()), 1)
        self.assertEqual(runner.prompts()[0][:6], ["herdr", "--session", "sess", "agent", "prompt", "p-9"])
        self.assertIn("proj/t1 R2 APPROVE (blockers=0 notes=3) -> ready_to_merge", runner.prompts()[0][6])

    def test_same_pane_notifies_when_planner_is_idle(self) -> None:
        probe = Mock(return_value=True)
        runner = self.Runner()
        self.assertTrue(notify_planner_review_verdict(
            **self.KWARGS, current_pane="p-9", runner=runner, is_pane_idle_fn=probe))
        probe.assert_called_once_with("p-9", "sess")
        self.assertEqual(len(runner.prompts()), 1)

    def test_same_pane_skips_when_planner_is_working_or_probe_fails(self) -> None:
        runner = self.Runner()
        self.assertFalse(notify_planner_review_verdict(
            **self.KWARGS, current_pane="p-9", runner=runner, is_pane_idle_fn=lambda pane, session: False))
        self.assertFalse(notify_planner_review_verdict(
            **self.KWARGS, current_pane="p-9", runner=runner, is_pane_idle_fn=Mock(side_effect=OSError("x"))))
        self.assertEqual(runner.prompts(), [])

    def test_default_idle_probe_uses_herdr_pane_get(self) -> None:
        for status, expected in (("idle", True), ("done", True), ("working", False), ("blocked", False)):
            # One live `pane get` answers both the recipient check and the idle check (no second call).
            probe = self.Runner(status=status)
            with patch("ocx.hooks.subprocess.run", Mock(side_effect=AssertionError("global run"))):
                sent = notify_planner_review_verdict(**self.KWARGS, current_pane="p-9", runner=probe)
            self.assertEqual(sent, expected, status)
            self.assertEqual(
                [call for call in probe.calls if call[-3:-1] == ["pane", "get"]],
                [["herdr", "--session", "sess", "pane", "get", "p-9"]])
            self.assertEqual(len(probe.prompts()), 1 if expected else 0)
            if expected:
                self.assertEqual(probe.prompts()[0][3:6], ["agent", "prompt", "p-9"])

    def test_default_idle_probe_is_false_on_error_or_garbage(self) -> None:
        self.assertFalse(_herdr_pane_is_idle("p-9", "s", runner=self.Runner(get_returncode=1)))
        self.assertFalse(_herdr_pane_is_idle("p-9", "s", runner=self.Runner(get_stdout="not json")))
        self.assertFalse(_herdr_pane_is_idle("p-9", "s", runner=self.Runner(get_stdout="{}")))
        self.assertFalse(_herdr_pane_is_idle("p-9", "s", runner=Mock(side_effect=FileNotFoundError("herdr"))))
        self.assertTrue(_herdr_pane_is_idle("p-9", "", runner=self.Runner(status="IDLE")))

    def test_disable_env_blocks_probe_and_prompt(self) -> None:
        probe = Mock(return_value=True)
        with patch.object(sys.modules["ocx.hooks"].subprocess, "run") as run:
            sent = notify_planner_review_verdict(
                **self.KWARGS, current_pane="p-9", env={"OCX_DISABLE_PLANNER_NOTIFY": "1"}, is_pane_idle_fn=probe)
        self.assertFalse(sent)
        probe.assert_not_called()
        run.assert_not_called()

    def test_same_pane_working_queues_ping_and_delivers_when_idle_or_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            qp = Path(tmp) / "pending-planner-pings.json"
            runner = self.Runner()
            # Working pane: not sent immediately, queued instead of dropped.
            self.assertFalse(notify_planner_review_verdict(
                **self.KWARGS, current_pane="p-9", runner=runner,
                is_pane_idle_fn=lambda pane, sess: False, queue_path=qp, spawn_flusher=False,
            ))
            self.assertEqual(runner.prompts(), [])
            self.assertTrue(qp.is_file())
            # Flush while still working keeps the ping queued.
            self.assertEqual(flush_pending_planner_pings(
                "p-9", session="sess", queue_path=qp, runner=runner,
                is_pane_idle_fn=lambda pane, sess: False,
            ), 0)
            self.assertEqual(runner.prompts(), [])
            # Once pane reports idle/done, flush delivers once and clears queue.
            self.assertEqual(flush_pending_planner_pings(
                "p-9", session="sess", queue_path=qp, runner=runner,
                is_pane_idle_fn=lambda pane, sess: True,
            ), 1)
            self.assertEqual(len(runner.prompts()), 1)
            self.assertEqual(runner.prompts()[0][:6], ["herdr", "--session", "sess", "agent", "prompt", "p-9"])
            self.assertIn("proj/t1 R2 APPROVE (blockers=0 notes=3) -> ready_to_merge", runner.prompts()[0][6])
            # Second flush is a no-op (no double delivery).
            self.assertEqual(flush_pending_planner_pings(
                "p-9", session="sess", queue_path=qp, runner=runner,
                is_pane_idle_fn=lambda pane, sess: True,
            ), 0)
            self.assertEqual(len(runner.prompts()), 1)

    def test_same_pane_already_idle_delivers_immediately_without_queueing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            qp = Path(tmp) / "pending-planner-pings.json"
            runner = self.Runner()
            self.assertTrue(notify_planner_review_verdict(
                **self.KWARGS, current_pane="p-9", runner=runner,
                is_pane_idle_fn=lambda pane, sess: True, queue_path=qp, spawn_flusher=False,
            ))
            self.assertEqual(len(runner.prompts()), 1)
            self.assertFalse(qp.exists())

    def test_stop_hook_flushes_queued_review_verdict_for_owning_pane(self) -> None:
        from ocx.universal_hook import handle_universal_hook
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state.json"
            state.write_text("{}", encoding="utf-8")
            env = {
                "HERDR_PANE_ID": "p-9",
                "HERDR_SESSION": "sess",
                "OCX_STATE_PATH": str(state),
                "OCX_DB_PATH": self.absent_db,
            }
            runner = self.Runner()
            self.assertFalse(notify_planner_review_verdict(
                **self.KWARGS, current_pane="p-9", env=env, runner=runner,
                is_pane_idle_fn=lambda pane, sess: False, spawn_flusher=False,
            ))
            self.assertEqual(runner.prompts(), [])
            delivered_cmds: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                if cmd and cmd[0] == "herdr" and cmd[-3:-1] == ["pane", "get"]:
                    body = {"result": {"pane": {"pane_id": cmd[-1], "agent": "claude"}}}
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(body), "")
                if cmd and cmd[0] == "herdr":
                    delivered_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch("ocx.hooks.subprocess.run", side_effect=fake_run):
                handle_universal_hook("stop", {"last_assistant_message": "Done."}, cwd=root, env=env)
            self.assertEqual(len(delivered_cmds), 1)
            self.assertEqual(delivered_cmds[0][:6], ["herdr", "--session", "sess", "agent", "prompt", "p-9"])
            self.assertIn("proj/t1 R2 APPROVE", delivered_cmds[0][6])

    def test_failed_flush_requeues_ping_for_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            qp = Path(tmp) / "pending-planner-pings.json"
            fail_runner = Mock(return_value=subprocess.CompletedProcess([], 1, "", "herdr busy"))
            ok_runner = self.Runner()
            self.assertFalse(notify_planner_review_verdict(
                **self.KWARGS, current_pane="p-9", runner=ok_runner,
                is_pane_idle_fn=lambda pane, sess: False, queue_path=qp, spawn_flusher=False,
            ))
            self.assertEqual(flush_pending_planner_pings(
                "p-9", session="sess", queue_path=qp, runner=fail_runner, assume_idle=True,
            ), 0)
            self.assertEqual(flush_pending_planner_pings(
                "p-9", session="sess", queue_path=qp, runner=ok_runner, assume_idle=True,
            ), 1)
            self.assertEqual(len(ok_runner.prompts()), 1)


class GitCliBase(unittest.TestCase):
    """A real repo plus a SQLite task, driven through cli.main with an explicit --config-path."""

    PROJECT_CONFIG = {"projects": {"sample": {"scope_mode": "denylist", "hard_wall_paths": ["infra"]}}}

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        env = patch.dict(os.environ, {
            **GIT_ENV, **clean_env(),
            "OCX_AUTO_MW": "0", "OCX_DISABLE_AUTO_SYNC": "1",
            "OCX_CONFIG_PATH": str(self.root / "no-such-config.json"),  # implicit config has no scope settings
            "PITLOOP_AUTO_MW": "0", "PITLOOP_DISABLE_AUTO_SYNC": "1",
            "PITLOOP_CONFIG_PATH": str(self.root / "no-such-config.json"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "module.py").write_text("value = 0\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.db, self.state = self.root / "tasks.db", self.root / "state.json"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps(self.PROJECT_CONFIG))
        self.plain_config = self.root / "plain.json"
        self.plain_config.write_text("{}")
        with TaskStateMachine(self.db, self.state) as machine:
            contract = build_contract(
                task_id="candidate", project="sample", repo_root=self.repo, worktree=self.repo,
                goal="Handle input", base_ref="main", base_sha=self.base, tier=2,
                allowed_paths=("module.py",), acceptance_cmd="true", executor="claude",
            )
            machine.create_task(contract)
            machine.transition_task("sample", "candidate", "running", source="test")
        # The worktree sits on the task's own branch: admission requires branch and HEAD to agree.
        git(self.repo, "checkout", "-q", "-b", contract.branch)

    def commit_file(self, rel: str, text: str = "x\n") -> str:
        target = self.repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", f"add {rel}")
        return git(self.repo, "rev-parse", "HEAD")

    def invoke(self, command: str, config: Path, *args: str) -> tuple[int, dict | str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = ["--db", str(self.db), "--state-out", str(self.state), command, "candidate",
                "--config-path", str(config), *args, "--json"]
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(argv)
        out = stdout.getvalue()
        return code, (json.loads(out) if out else ""), stderr.getvalue()


class CliVerifyScopeWiringTests(GitCliBase):
    @staticmethod
    def scope_check(payload: dict) -> dict:
        return next(c for c in payload["report"]["checks"] if c["name"] == "scope_boundary")

    def test_explicit_config_path_enforces_denylist_and_hard_wall(self) -> None:
        self.commit_file("docs/extra.md")  # outside allowed_paths, but not a hard wall
        code, payload, error = self.invoke("verify", self.config)
        self.assertEqual(code, 0, error or payload)
        self.assertTrue(self.scope_check(payload)["passed"])
        self.commit_file("infra/main.tf")
        code, payload, error = self.invoke("verify", self.config)
        self.assertEqual(code, 1, error)
        check = self.scope_check(payload)
        self.assertFalse(check["passed"])
        self.assertIn("infra/main.tf", check["output_excerpt"])
        self.assertNotIn("docs/extra.md", check["output_excerpt"])
        self.assertEqual(payload["task"]["state"], "failed")

    def test_config_without_scope_settings_keeps_allowlist(self) -> None:
        self.commit_file("docs/extra.md")
        code, payload, _ = self.invoke("verify", self.plain_config)
        self.assertEqual(code, 1)
        self.assertFalse(self.scope_check(payload)["passed"])

    def test_cli_passes_scope_kwargs_into_run_verification(self) -> None:
        self.commit_file("docs/extra.md")
        with patch.object(cli, "run_verification", wraps=cli.run_verification) as spy:
            self.invoke("verify", self.config)
        self.assertEqual(spy.call_args.kwargs["scope_mode"], "denylist")
        self.assertEqual(spy.call_args.kwargs["hard_wall_paths"], ("infra",))
        self.assertEqual(cli._project_scope_kwargs(cli.load_config(self.plain_config), "sample"),
                         {"scope_mode": "allowlist", "hard_wall_paths": ()})


class CliReviewWakeupTests(GitCliBase):
    def setUp(self) -> None:
        super().setUp()
        self.commit_file("module.py", "value = 1\n")
        self.responses: list = []
        critic = patch("ocx.cli.run_critic_review", side_effect=self.critic)
        critic.start()
        self.addCleanup(critic.stop)

    def critic(self, task, **kwargs):
        response = self.responses.pop(0)
        if isinstance(response, dict):
            # CLI review is strict by default: the stub critic reports covering the whole diff.
            response = {"reviewed_files": list(kwargs.get("changed_files") or []), **response}

        def runner(command, **run_kwargs):
            if isinstance(response, Exception):
                raise response
            return subprocess.CompletedProcess(command, 0, json.dumps(response), "")

        return run_critic_review(task, runner=runner, load_base_rules=False, **kwargs)

    def review(self, response) -> tuple[int, dict | str, str]:
        self.responses.append(response)
        code, _, error = self.invoke("verify", self.plain_config)
        self.assertEqual(code, 0, error)  # Stage 1 must exit 0 on the current HEAD first
        return self.invoke("review", self.plain_config)

    def set_owner(self, pane: str, session: str) -> None:
        with TaskStateMachine(self.db, self.state) as machine:
            set_task_planner_owner(machine.connection, "sample", "candidate",
                                   planner_pane_id=pane, planner_session=session)

    APPROVE = {"verdict": "approve", "summary": "ok", "blockers": [], "notes": []}
    CHANGES = {"verdict": "changes_requested", "summary": "no", "notes": [], "blockers": [{
        "category": "correctness", "file_path": "module.py", "line_number": 1,
        "title": "Missing check", "detail": "Handle it.", "suggested_fix": "Add it."}]}

    def test_approve_wakes_persisted_planner(self) -> None:
        self.set_owner("w9:p10", "demo-session")
        with patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p7"}), \
                patch.object(cli, "notify_planner_review_verdict", return_value=True) as notify:
            code, payload, error = self.review(self.APPROVE)
        self.assertEqual(code, 0, error)
        notify.assert_called_once()
        kwargs = notify.call_args.kwargs
        self.assertEqual((kwargs["planner_pane"], kwargs["planner_session"]), ("w9:p10", "demo-session"))
        self.assertEqual(kwargs["current_pane"], "w1:p7")
        self.assertEqual((kwargs["project"], kwargs["task_id"], kwargs["round_num"]), ("sample", "candidate", 1))
        self.assertEqual((kwargs["verdict"], kwargs["blockers"], kwargs["to_state"]),
                         ("approve", 0, payload["task"]["state"]))
        self.assertEqual(payload["task"]["state"], "ready_to_merge")

    def test_changes_requested_and_error_verdicts_also_notify(self) -> None:
        self.set_owner("w9:p10", "")
        with patch.object(cli, "notify_planner_review_verdict", return_value=True) as notify:
            code, payload, _ = self.review(self.CHANGES)
            self.assertEqual(code, 1)
            self.assertEqual((notify.call_args.kwargs["verdict"], notify.call_args.kwargs["blockers"]),
                             ("changes_requested", 1))
            code, payload, _ = self.review(subprocess.TimeoutExpired("critic", 1))
            self.assertEqual(code, 1)
            self.assertEqual(payload["report"]["verdict"], "error")
            self.assertEqual(notify.call_args.kwargs["verdict"], "error")
        self.assertEqual(notify.call_count, 2)

    def test_env_fallback_catches_background_review_from_planner_pane(self) -> None:
        with patch.dict(os.environ, {"HERDR_PANE_ID": "w9:p10", "HERDR_SESSION": "demo-session"}), \
                patch.object(cli, "notify_planner_review_verdict", return_value=True) as notify:
            self.review(self.APPROVE)
        kwargs = notify.call_args.kwargs
        self.assertEqual((kwargs["planner_pane"], kwargs["planner_session"], kwargs["current_pane"]),
                         ("w9:p10", "demo-session", "w9:p10"))

    def test_review_succeeds_when_notify_raises_or_herdr_missing(self) -> None:
        self.set_owner("w9:p10", "demo-session")
        with patch.object(cli, "notify_planner_review_verdict", side_effect=RuntimeError("boom")):
            code, _, error = self.review(self.APPROVE)
        self.assertEqual(code, 0, error)
        self.set_owner("w9:p10", "demo-session")
        with TaskStateMachine(self.db, self.state) as machine:
            machine.transition_task("sample", "candidate", "running", source="test")
        with patch("ocx.hooks.subprocess.run", herdr_only(Mock(side_effect=FileNotFoundError("herdr")))):
            code, _, error = self.review(self.APPROVE)
        self.assertEqual(code, 0, error)

    @contextlib.contextmanager
    def sentinel_default_ledger(self):
        """Yield the list of ledger opens other than `--db` (`self.db`); each one is also refused.

        A sentinel ledger sits in the patched default data directory (`self.sentinel`). The spy on
        `sqlite3.connect` allows only `self.db` (and in-memory databases). The sentinel, the active
        profile's ledger under `$HOME/.local/share/...` and any other file are recorded and refused.
        """
        data_dir = self.root / "sentinel-home" / ".local" / "share" / "pitloop"
        data_dir.mkdir(parents=True)
        self.sentinel = data_dir / "ocx.db"
        with closing(sqlite3.connect(self.sentinel)) as connection:
            connection.execute("CREATE TABLE sentinel (x)")
        spy = LedgerOpenSpy(self.db)
        with patch("ocx.schema.DEFAULT_DATA_DIR", data_dir), patch.object(sqlite3, "connect", spy), \
                patch.dict(os.environ):
            for name in ("OCX_DB_PATH", "PITLOOP_DB_PATH", "PITLOOP_PROFILE"):
                os.environ.pop(name, None)
            yield spy.opened

    def test_sentinel_spy_catches_the_default_ledger_and_any_other_ledger(self) -> None:
        """Negative control: opening the patched default ledger is recorded and refused."""
        other = self.root / "other.db"
        with self.sentinel_default_ledger() as opened:
            with self.assertRaises(sqlite3.OperationalError):
                sqlite3.connect(self.sentinel)
            with self.assertRaises(sqlite3.OperationalError):
                sqlite3.connect(self.sentinel.resolve().as_uri() + "?mode=ro", uri=True)
            with self.assertRaises(sqlite3.OperationalError):
                sqlite3.connect(other)  # inside the test root, but not the allowed --db
            with closing(sqlite3.connect(self.db)):
                pass  # the allowed ledger still opens
            with closing(sqlite3.connect(":memory:")):
                pass
            self.assertEqual(
                opened, [os.path.realpath(self.sentinel), os.path.realpath(self.sentinel), os.path.realpath(other)])
            self.assertEqual(default_db_path(), self.sentinel)  # the default really is the sentinel

    def bind_worker(self, pane: str, session: str) -> None:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute(
                "INSERT INTO task_runtime_bindings (project, task_id, attempt_id, binding_version, "
                "herdr_session, pane_id, agent, status, bound_at) "
                "VALUES ('sample', 'other-worker', 1, 1, ?, ?, 'claude', 'active', '2026-12-18T00:00:00Z')",
                (session, pane))
            connection.commit()

    def test_review_db_binding_refuses_delivery_and_never_opens_default_ledger(self) -> None:
        self.set_owner("w9:p10", "demo-session")
        self.bind_worker("w9:p10", "demo-session")  # the --db ledger says the planner pane is really a worker
        sent = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        with self.sentinel_default_ledger() as opened, \
                patch("ocx.hooks.subprocess.run", herdr_only(verified(sent))), \
                patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p7"}):
            code, _, error = self.review(self.APPROVE)
        self.assertEqual(code, 0, error)
        self.assertEqual(sent.call_count, 0, "a worker-bound pane in --db must receive no prompt")
        self.assertEqual(opened, [], "the default ledger must not be opened when --db is given")

    def test_hook_event_db_binding_refuses_delivery_and_never_opens_default_ledger(self) -> None:
        self.bind_worker("w9:p10", "demo-session")
        self.set_owner("w9:p10", "demo-session")
        sent = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        env = {
            "OCX_ROLE": "executor", "OCX_PROJECT": "sample", "OCX_TASK_ID": "candidate",
            "OCX_PLANNER_PANE": "w9:p10", "OCX_PLANNER_SESSION": "demo-session", "HERDR_PANE_ID": "w1:p7",
        }
        with self.sentinel_default_ledger() as opened, \
                patch("ocx.hooks.subprocess.run", herdr_only(verified(sent))), patch.dict(os.environ, env):
            hooks_action = process_hook_stdin(
                json.dumps({"hook_event_name": "Stop"}), env=os.environ, db_path=self.db, state_path=self.state)
        self.assertIsNotNone(hooks_action)
        self.assertEqual(sent.call_count, 0)
        self.assertEqual(opened, [])

    def test_real_notify_sends_exactly_one_prompt_to_other_pane(self) -> None:
        self.set_owner("w9:p10", "demo-session")
        sent = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        with self.sentinel_default_ledger() as opened, \
                patch("ocx.hooks.subprocess.run", herdr_only(verified(sent))), \
                patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p7"}):
            code, _, error = self.review(self.APPROVE)
        self.assertEqual(opened, [], "the default ledger must never be opened by this test")
        self.assertEqual(code, 0, error)
        sent.assert_called_once()
        command = sent.call_args[0][0]
        self.assertEqual(command[:6], ["herdr", "--session", "demo-session", "agent", "prompt", "w9:p10"])
        self.assertIn("sample/candidate R1 APPROVE", command[6])

    def test_disable_env_suppresses_wakeup(self) -> None:
        self.set_owner("w9:p10", "demo-session")
        sent = Mock()
        with patch("ocx.hooks.subprocess.run", herdr_only(sent)), \
                patch.dict(os.environ, {"OCX_DISABLE_PLANNER_NOTIFY": "1", "HERDR_PANE_ID": "w1:p7"}):
            code, _, _ = self.review(self.APPROVE)
        self.assertEqual(code, 0)
        sent.assert_not_called()


class PoolRunOwnerRegressionTests(GitCliBase):
    """cut from a planner pane -> run --pool from a plain shell -> nested inplace run in the pool pane."""

    PLANNER, EXECUTOR = "w2:p2", "w1:p3W"

    def setUp(self) -> None:
        super().setUp()
        self.commit_file("module.py", "value = 1\n")
        for name in ("ensure_claude_worktree_trusted", "ensure_worktree_trusted"):
            trusted = patch(f"ocx.cli.{name}", return_value=None)  # never touch host trust files
            trusted.start()
            self.addCleanup(trusted.stop)

    def owner(self) -> tuple:
        return sqlite_rows(self.db, "SELECT planner_pane_id, planner_session FROM tasks")[0]

    def run_cli(self, *args: str) -> int:
        argv = ["--db", str(self.db), "--state-out", str(self.state), "run", "candidate",
                "--config-path", str(self.plain_config), *args]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return cli.main(argv)

    def cut_from_planner_pane(self) -> None:
        with patch.dict(os.environ, clean_env(HERDR_PANE_ID=self.PLANNER, HERDR_SESSION="demo-session")), \
                TaskStateMachine(self.db, self.state) as machine:
            cli._persist_planner_owner(machine, "sample", "candidate")
        self.assertEqual(self.owner(), (self.PLANNER, "demo-session"))

    def pool_run_from_plain_shell(self) -> Mock:
        from ocx.backends import ExecutorPoolBackend
        from ocx.schema import BackendHandle

        launched = Mock(return_value=BackendHandle(backend="pool", pane_id="w1:p3W"))
        with patch.object(ExecutorPoolBackend, "launch", autospec=True,
                          side_effect=lambda backend, plan, **kw: launched(plan, **kw)), \
                patch.dict(os.environ, clean_env()):  # no HERDR_PANE_ID, no OCX_PLANNER_PANE
            self.assertEqual(self.run_cli("--pool"), 0)
        return launched

    def nested_inplace_run(self, **extra_env: str) -> Mock:
        from ocx.backends import InPlaceBackend
        from ocx.schema import BackendHandle

        launched = Mock(return_value=BackendHandle(backend="inplace", pane_id=None, exit_code=None))
        env = clean_env(OCX_ROLE="executor", HERDR_PANE_ID=self.EXECUTOR, **extra_env)
        with patch.object(InPlaceBackend, "is_available", return_value=True), \
                patch.object(InPlaceBackend, "launch", autospec=True,
                             side_effect=lambda backend, plan, **kw: launched(plan, **kw)), \
                patch.dict(os.environ, env):
            self.run_cli("--backend", "inplace")
        return launched

    def test_pool_launch_env_carries_saved_planner_and_nested_run_keeps_it(self) -> None:
        self.cut_from_planner_pane()
        pool_launch = self.pool_run_from_plain_shell()
        plan = pool_launch.call_args[0][0]
        self.assertEqual((plan.env["OCX_PLANNER_PANE"], plan.env["OCX_PLANNER_SESSION"]),
                         (self.PLANNER, "demo-session"))
        self.assertEqual(self.owner(), (self.PLANNER, "demo-session"))
        # Pool pane: only HERDR_PANE_ID of the executor is visible, the prefix was lost.
        inplace_launch = self.nested_inplace_run()
        self.assertEqual(self.owner(), (self.PLANNER, "demo-session"))  # never the executor pane
        self.assertEqual(inplace_launch.call_args[0][0].env["OCX_PLANNER_PANE"], self.PLANNER)
        # And with the prefix that ExecutorPoolBackend really sends.
        self.nested_inplace_run(OCX_PLANNER_PANE=self.PLANNER, OCX_PLANNER_SESSION="demo-session")
        self.assertEqual(self.owner(), (self.PLANNER, "demo-session"))

    def test_executor_pane_never_becomes_owner_even_when_nothing_is_saved(self) -> None:
        self.nested_inplace_run()
        self.assertEqual(self.owner(), (None, None))

    def test_bare_planner_shell_pane_is_saved_only_when_nothing_is_saved(self) -> None:
        from ocx.backends import ExecutorPoolBackend
        from ocx.schema import BackendHandle

        # A dry-run preview resolves the address but never writes it.
        with patch.dict(os.environ, clean_env(HERDR_PANE_ID="w5:p1")):
            self.assertEqual(self.run_cli("--dry-run"), 0)
        self.assertEqual(self.owner(), (None, None))

        def launch_from(pane: str) -> None:
            launched = Mock(return_value=BackendHandle(backend="pool", pane_id=self.EXECUTOR))
            with patch.object(ExecutorPoolBackend, "launch", autospec=True,
                              side_effect=lambda backend, plan, **kw: launched(plan, **kw)), \
                    patch.dict(os.environ, clean_env(HERDR_PANE_ID=pane)):
                self.assertEqual(self.run_cli("--pool"), 0)
            launched.assert_called_once()

        launch_from("w5:p1")
        self.assertEqual(self.owner(), ("w5:p1", None))
        launch_from("w6:p6")
        self.assertEqual(self.owner(), ("w5:p1", None))  # a different bare pane never replaces it

    def test_stop_and_review_still_target_the_planner(self) -> None:
        self.cut_from_planner_pane()
        self.pool_run_from_plain_shell()
        self.nested_inplace_run()
        # Stop hook inside the executor pane (no OCX_PLANNER_PANE in its env).
        sent = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        process_hook_stdin(
            '{"hook_event_name":"Stop"}', db_path=self.db, state_path=self.state, notify_runner=verified(sent),
            env={"OCX_ROLE": "executor", "OCX_PROJECT": "sample", "OCX_TASK_ID": "candidate",
                 "HERDR_PANE_ID": self.EXECUTOR, "OCX_DISABLE_AUTO_SYNC": "1"},
        )
        sent.assert_called_once()
        self.assertEqual(sent.call_args[0][0][:6],
                         ["herdr", "--session", "demo-session", "agent", "prompt", self.PLANNER])
        self.assertEqual(self.owner(), (self.PLANNER, "demo-session"))
        # Review run from a background shell in some other pane still wakes the planner.
        report = lambda task, **kw: CriticReport(  # noqa: E731
            project=task.project, task_id=task.task_id, round_num=kw["round_num"], reviewer="codex",
            model="m", base_sha=kw["base_sha"], head_sha=kw["head_sha"], verdict="approve",
            blockers=(), notes=(), summary="ok", duration_sec=0.1, created_at="2026-01-01T00:00:00Z")
        with patch("ocx.cli.run_critic_review", side_effect=report), \
                patch.dict(os.environ, clean_env(HERDR_PANE_ID="w9:p9")), \
                patch.object(cli, "notify_planner_review_verdict", return_value=True) as notify:
            code, _, error = self.invoke("verify", self.plain_config)
            self.assertEqual(code, 0, error)  # Stage 1 must exit 0 on the current HEAD first
            code, _, error = self.invoke("review", self.plain_config)
        self.assertEqual(code, 0, error)
        kwargs = notify.call_args.kwargs
        self.assertEqual((kwargs["planner_pane"], kwargs["planner_session"]), (self.PLANNER, "demo-session"))


class McpWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name).resolve()
        env = mock.patch.dict(os.environ, {
            **GIT_ENV, **clean_env(),
            "PITLOOP_PROFILES_PATH": str(self.tmp / "no-profiles.toml"),
            "OCX_CONFIG_PATH": str(self.tmp / "no-such-config.json"),  # implicit config has no scope settings
            "OCX_DISABLE_AUTO_SYNC": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PITLOOP_PROFILE", None)
        self.db, self.state = self.tmp / "ocx.db", self.tmp / "state.json"
        self.config = self.tmp / "config.json"
        self.config.write_text(json.dumps({"projects": {"demo-repo": {
            "scope_mode": "denylist", "hard_wall_paths": ["infra"]}}}))
        self.server = PitloopMcpServer(
            db_path=self.db, state_path=self.state, config_path=self.config,
            skills_dir=self.tmp / "no-global-skills",
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
        )
        self.repo = self.tmp / "repos" / "demo-repo"
        self.repo.mkdir(parents=True)
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("demo\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")

    def call(self, name: str, arguments: dict) -> tuple[dict, bool]:
        reply = self.server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
        self.assertNotIn("error", reply, reply)
        result = reply["result"]
        return json.loads(result["content"][0]["text"]), result["isError"]

    def dispatch(self, task_id: str = "task-one") -> Path:
        with mock.patch.object(mcp_server, "match_skills", return_value=[]):
            payload, is_error = self.call("pitloop_dispatch", {
                "task_id": task_id, "repo": str(self.repo), "goal": "Add a helper", "allowed_paths": ["src/"],
                "acceptance_cmd": f"{sys.executable} -c \"import sys; sys.exit(0)\"", "tier": 2,
                "executor": "claude",
            })
        self.assertFalse(is_error, payload)
        return Path(payload["task"]["worktree"])

    @staticmethod
    def commit_file(worktree: Path, rel: str) -> None:
        target = worktree / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n")
        git(worktree, "add", "-A")
        git(worktree, "commit", "-q", "-m", f"add {rel}")

    @staticmethod
    def report(task, kwargs, verdict="approve") -> CriticReport:
        return CriticReport(
            project=task.project, task_id=task.task_id, round_num=kwargs["round_num"], reviewer="codex",
            model="test-model", base_sha=kwargs["base_sha"], head_sha=kwargs["head_sha"], verdict=verdict,
            blockers=(), notes=(), summary="fine", duration_sec=0.1, created_at="2026-01-01T00:00:00Z",
        )

    def scope_check(self, payload: dict) -> dict:
        return next(c for c in payload["stage1"]["checks"] if c["name"] == "scope_boundary")

    def test_dispatch_persists_planner_owner(self) -> None:
        with patch.dict(os.environ, {"HERDR_PANE_ID": "w9:p1", "HERDR_SESSION": "plan-sess"}):
            self.dispatch()
        self.assertEqual(
            sqlite_rows(self.db, "SELECT planner_pane_id, planner_session FROM tasks"),
            [("w9:p1", "plan-sess")])

    def test_dispatch_from_executor_role_saves_only_explicit_planner(self) -> None:
        with patch.dict(os.environ, {
                "OCX_ROLE": "executor", "OCX_PLANNER_PANE": "w2:p2", "OCX_PLANNER_SESSION": "demo-session",
                "HERDR_PANE_ID": "w1:p3W"}):
            self.dispatch("task-explicit")
        self.assertEqual(
            sqlite_rows(self.db, "SELECT planner_pane_id, planner_session FROM tasks WHERE task_id = ?",
                        ("task-explicit",)),
            [("w2:p2", "demo-session")])
        with patch.dict(os.environ, {"OCX_ROLE": "executor", "HERDR_PANE_ID": "w1:p3W"}):
            self.dispatch("task-bare")
        self.assertEqual(
            sqlite_rows(self.db, "SELECT planner_pane_id, planner_session FROM tasks WHERE task_id = ?",
                        ("task-bare",)),
            [(None, None)])

    def test_dispatch_without_planner_address_leaves_columns_null(self) -> None:
        self.dispatch()
        self.assertEqual(sqlite_rows(self.db, "SELECT planner_pane_id, planner_session FROM tasks"),
                         [(None, None)])

    def test_sequential_gate_uses_explicit_config_scope(self) -> None:
        worktree = self.dispatch()
        self.commit_file(worktree, "docs/extra.md")
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one"})
        self.assertFalse(is_error, payload)
        self.assertTrue(self.scope_check(payload)["passed"], payload)
        self.assertTrue(payload["stage1"]["passed"])
        self.commit_file(worktree, "infra/main.tf")
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one"})
        self.assertFalse(is_error, payload)
        self.assertFalse(self.scope_check(payload)["passed"])
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["state"], "failed")

    def test_parallel_gate_uses_explicit_config_scope(self) -> None:
        worktree = self.dispatch()
        self.commit_file(worktree, "docs/extra.md")
        args = {"task_id": "task-one", "parallel_review": True, "reviewer": "codex"}
        with mock.patch.object(mcp_server, "run_critic_review",
                               side_effect=lambda t, **k: self.report(t, k)) as critic:
            payload, is_error = self.call("pitloop_gate", args)
            self.assertFalse(is_error, payload)
            self.assertTrue(payload["parallel_review"], payload)
            self.assertTrue(payload["passed"], payload)
            self.assertTrue(self.scope_check(payload)["passed"])
            self.assertEqual(critic.call_count, 1)
            self.commit_file(worktree, "infra/main.tf")
            payload, is_error = self.call("pitloop_gate", args)
        self.assertFalse(is_error, payload)
        self.assertFalse(self.scope_check(payload)["passed"])
        self.assertFalse(payload["passed"])
        self.assertEqual(critic.call_count, 1)  # the fast pre-check failed closed before any review

    def test_gate_without_scope_settings_keeps_allowlist(self) -> None:
        plain = self.tmp / "plain.json"
        plain.write_text("{}")
        self.server.config_path = plain
        worktree = self.dispatch()
        self.commit_file(worktree, "docs/extra.md")
        payload, _ = self.call("pitloop_gate", {"task_id": "task-one"})
        self.assertFalse(self.scope_check(payload)["passed"])

    def test_gate_review_wakes_persisted_planner(self) -> None:
        with patch.dict(os.environ, {"HERDR_PANE_ID": "w9:p1", "HERDR_SESSION": "plan-sess"}):
            worktree = self.dispatch()
            self.commit_file(worktree, "src/helper.py")
            with mock.patch.object(mcp_server, "run_critic_review",
                                   side_effect=lambda t, **k: self.report(t, k)), \
                    mock.patch.object(mcp_server, "notify_planner_review_verdict", return_value=True) as notify:
                payload, is_error = self.call(
                    "pitloop_gate", {"task_id": "task-one", "run_review": True, "reviewer": "codex"})
        self.assertFalse(is_error, payload)
        notify.assert_called_once()
        kwargs = notify.call_args.kwargs
        self.assertEqual((kwargs["planner_pane"], kwargs["planner_session"]), ("w9:p1", "plan-sess"))
        self.assertEqual((kwargs["verdict"], kwargs["to_state"], kwargs["round_num"]),
                         ("approve", "ready_to_merge", 1))
        self.assertEqual(kwargs["current_pane"], "w9:p1")

    def test_gate_review_notifies_in_parallel_mode_and_is_fail_open(self) -> None:
        with patch.dict(os.environ, {"HERDR_PANE_ID": "w9:p1"}):
            worktree = self.dispatch()
            self.commit_file(worktree, "src/helper.py")
            with mock.patch.object(mcp_server, "run_critic_review",
                                   side_effect=lambda t, **k: self.report(t, k)), \
                    mock.patch.object(mcp_server, "notify_planner_review_verdict",
                                      side_effect=RuntimeError("herdr down")) as notify:
                payload, is_error = self.call(
                    "pitloop_gate", {"task_id": "task-one", "parallel_review": True, "reviewer": "codex"})
        self.assertFalse(is_error, payload)
        self.assertTrue(payload["passed"], payload)
        notify.assert_called_once()


if __name__ == "__main__":
    unittest.main()
