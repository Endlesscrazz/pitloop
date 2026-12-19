"""Pitloop v1.6 Package 16-B: CP03 session- and binding_version-qualified runtime reliability,
and CP04 durable `goal stop` / `goal resume` controls with launch/race fencing.

Offline only: fake Herdr runners, recording pool/in-place backends, real SQLite, real Git for
the CLI launch tests, OCX_DISABLE_PLANNER_NOTIFY=1. No live Herdr, model or network call.
"""

from __future__ import annotations

import argparse
import contextlib
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from ocx import cli
from ocx import herdr as herdr_module
from ocx import mcp_server
from ocx.contracts import build_contract
from ocx.governance import (
    GovernanceError,
    claim_authorized_launch,
    consume_launch_claim,
    get_launch_claim,
    goal_control_for_task,
    goal_stop_problem,
    issue_launch_claim,
    list_launch_claim_events,
    list_launch_claims,
)
from ocx.backends import ExecutorPoolBackend
from ocx.critic import RoundCapError
from ocx.reconciler import reconcile_state
from ocx.schema import REVIEW_ADMISSION_LOCK_DDL, BackendHandle, HerdrAgent, VerificationReport
from ocx.worktree import remove_worktree
from ocx.state_machine import (
    TaskStateMachine,
    goal_execution_view,
    list_goals_from_connection,
    runtime_binding_view,
)
from tests.test_backends import _fake_herdr
from tests.test_mcp_server import McpTestCase
from tests._pitloop_shim import install_pitloop_shim_for_module


def setUpModule() -> None:
    # CI has no installed `pitloop`; the launcher resolver needs a resolvable name (test-only shim).
    install_pitloop_shim_for_module()

os.environ.setdefault("OCX_DISABLE_PLANNER_NOTIFY", "1")

NOW = "2026-12-15T12:00:00Z"
BINDING_KEYS = ("herdr_session", "binding_version", "runtime_health")


def _contract(task_id: str, project: str = "p", **changes):
    arguments = dict(task_id=task_id, project=project, repo_root=project, goal="g", allowed_paths=["src/"])
    arguments.update(changes)
    return build_contract(**arguments)


def _agents_json(panes):
    return json.dumps({"result": {"agents": [
        {"pane_id": pane, "agent": "claude", "agent_status": "working", "cwd": f"/work/{pane}"} for pane in panes
    ]}})


def herdr_runner(sessions, *, list_rc=0, list_error=None):
    """A fake `herdr` CLI. `sessions`: name -> list of live pane IDs, an int rc, or an exception."""

    def runner(cmd, **_kwargs):
        if cmd[1:3] == ["session", "list"]:
            if list_error is not None:
                raise list_error
            lines = ["name status"] + [f"{name} running" for name in sessions]
            return subprocess.CompletedProcess(cmd, list_rc, stdout="\n".join(lines), stderr="down" if list_rc else "")
        outcome = sessions[cmd[2]]
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, int):
            return subprocess.CompletedProcess(cmd, outcome, stdout="", stderr="session error")
        return subprocess.CompletedProcess(cmd, 0, stdout=_agents_json(outcome), stderr="")

    return runner


def _clean_herdr_env(testcase: unittest.TestCase) -> None:
    """The suite may run inside a Herdr pane: never let the ambient session leak into a binding."""
    patcher = mock.patch.dict(os.environ, {})
    patcher.start()
    testcase.addCleanup(patcher.stop)
    for name in ("HERDR_SESSION", "HERDR_PANE_ID", "PITLOOP_PROFILE", "OCX_CONFIG_PATH"):
        os.environ.pop(name, None)


class MachineTestCase(unittest.TestCase):
    def setUp(self):
        _clean_herdr_env(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        self.machine = TaskStateMachine(self.db, self.state)
        self.addCleanup(self.machine.close)

    def cut(self, task_id, project="p"):
        return self.machine.create_task(_contract(task_id, project), now_iso=NOW)

    def bind(self, task_id, session, pane, project="p"):
        return self.machine.transition_task(project, task_id, "running", source="run:herdr",
                                            herdr_pane_id=pane, herdr_session=session, herdr_state="working")

    def events(self, task_id, project="p"):
        return len(self.machine.get_events(project, task_id))

    def table_snapshot(self, table):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {table}"))


# =========================================================================== schema & migration


class SchemaAndMigrationTests(MachineTestCase):
    def info(self, table):
        return [tuple(row) for row in self.machine.connection.execute(f"PRAGMA table_info({table})")]

    def test_exact_sidecar_table_info(self):
        self.assertEqual(self.info("task_runtime_bindings"), [
            (0, "project", "TEXT", 1, None, 1),
            (1, "task_id", "TEXT", 1, None, 2),
            (2, "attempt_id", "INTEGER", 1, None, 3),
            (3, "binding_version", "INTEGER", 1, None, 4),
            (4, "herdr_session", "TEXT", 1, "''", 0),
            (5, "pane_id", "TEXT", 1, None, 0),
            (6, "agent", "TEXT", 0, None, 0),
            (7, "status", "TEXT", 1, None, 0),
            (8, "runtime_health", "TEXT", 1, "'live'", 0),
            (9, "bound_at", "TEXT", 1, None, 0),
            (10, "last_observed_at", "TEXT", 0, None, 0),
            (11, "source", "TEXT", 0, None, 0),
            (12, "launch_id", "TEXT", 0, None, 0),
        ])
        self.assertEqual(self.info("goal_execution_controls"), [
            (0, "goal_id", "TEXT", 0, None, 1),
            (1, "state", "TEXT", 1, None, 0),
            (2, "control_version", "INTEGER", 1, "0", 0),
            (3, "stopped_at", "TEXT", 0, None, 0),
            (4, "stopped_by", "TEXT", 0, None, 0),
            (5, "stopped_reason", "TEXT", 0, None, 0),
            (6, "resumed_at", "TEXT", 0, None, 0),
            (7, "resumed_by", "TEXT", 0, None, 0),
            (8, "resumed_reason", "TEXT", 0, None, 0),
            (9, "updated_at", "TEXT", 1, None, 0),
        ])
        self.assertEqual(self.info("goal_control_events"), [
            (0, "event_id", "INTEGER", 0, None, 1),
            (1, "goal_id", "TEXT", 1, None, 0),
            (2, "action", "TEXT", 1, None, 0),
            (3, "actor", "TEXT", 0, None, 0),
            (4, "reason", "TEXT", 0, None, 0),
            (5, "prev_version", "INTEGER", 1, None, 0),
            (6, "new_version", "INTEGER", 1, None, 0),
            (7, "snapshot_json", "TEXT", 0, None, 0),
            (8, "created_at", "TEXT", 1, None, 0),
        ])
        indexes = {row[1]: row[2] for row in self.machine.connection.execute(
            "PRAGMA index_list(task_runtime_bindings)")}
        self.assertEqual(indexes.get("idx_trb_active_task"), 1)
        self.assertEqual(indexes.get("idx_trb_active_pane"), 1)

    def test_core_tables_gain_no_columns(self):
        for table in ("tasks", "goals", "task_goals"):
            names = {row[1] for row in self.machine.connection.execute(f"PRAGMA table_info({table})")}
            for forbidden in ("herdr_session", "binding_version", "runtime_health", "control_version",
                              "execution", "stopped_at", "goal_control_version"):
                self.assertNotIn(forbidden, names, table)

    def test_existing_database_migrates_with_zero_rows_and_reopens_idempotently(self):
        self.cut("t1")
        self.machine.create_goal("g1", "Goal", now_iso=NOW)
        self.machine.link_task_to_goal("g1", "p", "t1", now_iso=NOW)
        with self.machine.connection:
            for table in ("task_runtime_bindings", "goal_execution_controls", "goal_control_events"):
                self.machine.connection.execute(f"DROP TABLE {table}")
        self.machine.close()
        for _ in range(2):  # migrate, then reopen idempotently
            with TaskStateMachine(self.db, self.state) as reopened:
                for table in ("task_runtime_bindings", "goal_execution_controls", "goal_control_events"):
                    self.assertEqual(reopened.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
                self.assertEqual(reopened.get_task("p", "t1").state, "queued")
                self.assertNotIn("execution", reopened.list_goals()[0].to_dict())

    def test_existing_bindings_table_without_launch_id_gains_the_column_idempotently(self):
        self.cut("t1")
        self.bind("t1", "alpha", "w1:p3")
        with self.machine.connection:  # a 16-B database created before the launch_id column
            conn = self.machine.connection
            conn.execute("ALTER TABLE task_runtime_bindings RENAME TO trb_old")
            conn.execute("DROP INDEX IF EXISTS idx_trb_active_task")
            conn.execute("DROP INDEX IF EXISTS idx_trb_active_pane")
            conn.executescript(
                "CREATE TABLE task_runtime_bindings (project TEXT NOT NULL, task_id TEXT NOT NULL, "
                "attempt_id INTEGER NOT NULL, binding_version INTEGER NOT NULL, herdr_session TEXT NOT NULL DEFAULT '', "
                "pane_id TEXT NOT NULL, agent TEXT, status TEXT NOT NULL, runtime_health TEXT NOT NULL DEFAULT 'live', "
                "bound_at TEXT NOT NULL, last_observed_at TEXT, source TEXT, "
                "PRIMARY KEY (project, task_id, attempt_id, binding_version));"
                "INSERT INTO task_runtime_bindings SELECT project, task_id, attempt_id, binding_version, herdr_session, "
                "pane_id, agent, status, runtime_health, bound_at, last_observed_at, source FROM trb_old;"
                "DROP TABLE trb_old;"
            )
        self.machine.close()
        for _ in range(2):  # migrate, then reopen idempotently
            with TaskStateMachine(self.db, self.state) as reopened:
                names = [row[1] for row in reopened.connection.execute("PRAGMA table_info(task_runtime_bindings)")]
                self.assertEqual(names[-1], "launch_id")
                self.assertEqual(names.count("launch_id"), 1)
                row = reopened.get_runtime_binding("p", "t1")
                self.assertEqual((row["herdr_session"], row["pane_id"], row["binding_version"], row["launch_id"]),
                                 ("alpha", "w1:p3", 1, None))

    def test_legacy_and_read_only_databases_without_sidecars_do_not_crash(self):
        self.cut("t1")
        self.machine.create_goal("g1", "Goal", now_iso=NOW)
        self.machine.link_task_to_goal("g1", "p", "t1", now_iso=NOW)
        with self.machine.connection:
            for table in ("task_runtime_bindings", "goal_execution_controls", "goal_control_events"):
                self.machine.connection.execute(f"DROP TABLE {table}")
        uri = f"{self.db.resolve().as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as ro:
            ro.row_factory = sqlite3.Row
            goals = list_goals_from_connection(ro)
            self.assertEqual([g.goal_id for g in goals], ["g1"])
            self.assertIsNone(goals[0].execution)
            self.assertEqual(runtime_binding_view(ro), {})
            self.assertIsNone(goal_execution_view(ro, "g1"))
            control = goal_control_for_task(ro, "p", "t1")
            self.assertEqual((control.state, control.control_version), ("running", 0))
            self.assertIsNone(goal_stop_problem(ro, "p", "t1"))


# =========================================================================== CP03 reconcile (CLI)


class ReconcileTestCase(MachineTestCase):
    def reconcile(self, runner, *, live_panes=frozenset(), legacy_agents=()):
        # `self.observer` is the very mock the CLI calls (never a replaced outer one).
        self.observer = mock.Mock(side_effect=lambda *a, **k: herdr_module.observe_herdr_sessions(runner=runner))
        with mock.patch("ocx.cli.observe_herdr_sessions", self.observer), \
                mock.patch("ocx.cli.list_all_live_pane_ids", return_value=set(live_panes)), \
                mock.patch("ocx.cli.list_herdr_agents", return_value=list(legacy_agents)), \
                mock.patch("ocx.cli.record_diagnostic"):
            cli._reconcile_dead_managed_panes(self.db, self.state)

    def binding(self, task_id, project="p"):
        return self.machine.get_runtime_binding(project, task_id, include_inactive=True)


class CP03PartialOutageTests(ReconcileTestCase):
    def setUp(self):
        super().setUp()
        for task_id, session, pane in (("x", "alpha", "w1:p7"), ("y", "beta", "w1:p1"), ("z", "gamma", "w2:p9")):
            self.cut(task_id)
            self.bind(task_id, session, pane)

    def test_cp03_5_partial_outage_unknown_live_closed(self):
        for failure in (1, subprocess.TimeoutExpired("herdr", 1.5)):
            with self.subTest(failure=type(failure).__name__):
                if failure != 1:
                    self.setUp_fresh()
                x_events = self.events("x")
                self.reconcile(herdr_runner({"alpha": failure, "beta": ["w1:p1"], "gamma": []}))
                x, y, z = (self.machine.get_task("p", t) for t in ("x", "y", "z"))
                self.assertEqual((x.state, x.herdr_pane_id), ("running", "w1:p7"))
                self.assertEqual(self.binding("x")["runtime_health"], "unknown")
                self.assertEqual(self.events("x"), x_events)  # no failure event
                self.assertEqual((y.state, y.herdr_pane_id), ("running", "w1:p1"))
                self.assertEqual(self.binding("y")["runtime_health"], "live")
                self.assertEqual((z.state, z.herdr_pane_id, z.herdr_state), ("failed", None, "closed"))
                self.assertEqual((self.binding("z")["status"], self.binding("z")["runtime_health"]),
                                 ("closed", "closed"))
                # Health is written only on change: a second identical pass writes nothing.
                rows = self.table_snapshot("task_runtime_bindings")
                self.reconcile(herdr_runner({"alpha": failure, "beta": ["w1:p1"], "gamma": []}))
                self.assertEqual(self.table_snapshot("task_runtime_bindings"), rows)

    def setUp_fresh(self):
        self.machine.close()
        MachineTestCase.setUp(self)
        for task_id, session, pane in (("x", "alpha", "w1:p7"), ("y", "beta", "w1:p1"), ("z", "gamma", "w2:p9")):
            self.cut(task_id)
            self.bind(task_id, session, pane)

    def test_cp03_5_total_outage_mutates_no_task_and_marks_all_unknown(self):
        for kwargs in ({"list_rc": 1}, {"list_error": subprocess.TimeoutExpired("herdr", 1.5)}):
            with self.subTest(**{k: str(v) for k, v in kwargs.items()}):
                tasks = self.table_snapshot("tasks")
                events = self.table_snapshot("task_events")
                self.reconcile(herdr_runner({"alpha": [], "beta": [], "gamma": []}, **kwargs))
                self.assertEqual(self.table_snapshot("tasks"), tasks)
                self.assertEqual(self.table_snapshot("task_events"), events)
                for task_id in ("x", "y", "z"):
                    self.assertEqual(self.binding(task_id)["runtime_health"], "unknown")
                    self.assertEqual(self.binding(task_id)["status"], "active")

    def test_cp03_5_publish_state_and_sync_emit_the_same_binding_keys(self):
        self.reconcile(herdr_runner({"alpha": 1, "beta": ["w1:p1"], "gamma": []}))
        published = {t["task_id"]: t for t in self.machine.publish_state().to_dict()["tasks"]}

        records = [{"project": "p", "task_id": t, "worktree": None, "latest_dispatch_event": "start",
                    "review_rounds": 0, "last_event_at": NOW} for t in ("x", "y", "z")]

        class FakeStore:
            def __init__(self, db):
                self.connection = sqlite3.connect(db)
                self.connection.row_factory = sqlite3.Row

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.connection.close()

            def sync_logs(self, _logs):
                return {}

            def get_task_records(self):
                return [dict(r) for r in records]

        agents = herdr_module.observe_herdr_sessions(
            runner=herdr_runner({"alpha": ["w1:p7"], "beta": ["w1:p1"], "gamma": []})).agents
        arguments = argparse.Namespace(db=self.db, logs_dir=self.root / "logs", state_out=self.root / "sync.json",
                                       json=False)
        with mock.patch("ocx.cli._open_store", FakeStore), \
                mock.patch("ocx.cli.sync_token_logs", return_value=None), \
                mock.patch("ocx.cli.list_herdr_agents", return_value=list(agents)):
            synced = {t["task_id"]: t for t in cli._sync(arguments, emit=False)["tasks"]}
        for task_id in ("x", "y"):
            self.assertEqual({k: published[task_id].get(k) for k in BINDING_KEYS},
                             {k: synced[task_id].get(k) for k in BINDING_KEYS}, task_id)
            for key in BINDING_KEYS:
                self.assertIn(key, synced[task_id])
        self.assertEqual(published["x"]["runtime_health"], "unknown")
        self.assertEqual(synced["x"]["herdr_pane_id"], "w1:p7")  # matched in alpha, not beta


class CP03CollisionAndRaceTests(ReconcileTestCase):
    def test_cp03_5_cross_session_pane_collision_never_keeps_a_dead_task_alive(self):
        self.cut("x")
        self.bind("x", "alpha", "w1:p1")
        self.reconcile(herdr_runner({"alpha": [], "beta": ["w1:p1"]}),
                       live_panes={"w1:p1"}, legacy_agents=[SimpleNamespace(pane_id="w1:p1")])
        x = self.machine.get_task("p", "x")
        self.assertEqual((x.state, x.herdr_pane_id), ("failed", None))
        self.assertEqual(self.binding("x")["status"], "closed")

    def test_legacy_sessionless_task_keeps_the_legacy_path(self):
        self.cut("legacy")
        self.machine.transition_task("p", "legacy", "running", source="run:herdr", herdr_pane_id="w1:p4")
        runner = mock.Mock(side_effect=herdr_runner({}))
        self.reconcile(runner, live_panes={"w1:p4"}, legacy_agents=[SimpleNamespace(pane_id="w1:p4")])
        # No session-bound task: neither the CLI's observer nor the Herdr runner is ever called.
        self.observer.assert_not_called()
        runner.assert_not_called()
        self.assertEqual(self.machine.get_task("p", "legacy").state, "running")

    def test_cp03_4_rebind_during_the_probe_is_refused_as_stale(self):
        self.cut("t1")
        self.bind("t1", "work", "w1:p3")
        machine = self.machine

        def racing_probe(*_a, **_k):
            # While Herdr is being asked, another writer closes v1 and binds the same pane again (v2).
            machine.transition_task("p", "t1", "failed", source="exit:herdr", herdr_pane_id="", herdr_state="closed")
            machine.transition_task("p", "t1", "running", source="run:herdr", herdr_pane_id="w1:p3",
                                    herdr_session="work", herdr_state="working")
            return herdr_module.observe_herdr_sessions(runner=herdr_runner({"work": []}))

        events = None
        with mock.patch("ocx.cli.observe_herdr_sessions", side_effect=racing_probe), \
                mock.patch("ocx.cli.list_all_live_pane_ids", return_value=None), \
                mock.patch("ocx.cli.record_diagnostic") as diagnostic, \
                mock.patch.object(TaskStateMachine, "observe_runtime", autospec=True,
                                  side_effect=TaskStateMachine.observe_runtime) as observe:
            cli._reconcile_dead_managed_panes(self.db, self.state)
            events = self.events("t1")
        self.assertEqual(observe.call_count, 1)
        self.assertEqual(observe.call_args.kwargs["expected_binding_version"], 1)
        task = self.machine.get_task("p", "t1")
        self.assertEqual((task.state, task.herdr_pane_id), ("running", "w1:p3"))
        active = self.machine.get_runtime_binding("p", "t1")
        self.assertEqual((active["binding_version"], active["runtime_health"]), (2, "live"))
        self.assertEqual(events, self.events("t1"))
        diagnostic.assert_not_called()


# =========================================================================== CP04 controls


class CP04ControlTests(MachineTestCase):
    def setUp(self):
        super().setUp()
        self.machine.create_goal("g1", "Goal", now_iso=NOW)

    def test_stop_resume_versions_are_event_ids_and_idempotent(self):
        stop = self.machine.stop_goal("g1", actor="operator", reason="pause intake")
        self.assertEqual((stop["changed"], stop["prev_version"]), (True, 0))
        again = self.machine.stop_goal("g1", actor="operator")
        self.assertEqual((again["changed"], again["control_version"]), (False, stop["control_version"]))
        resume = self.machine.resume_goal("g1", actor="operator")
        self.assertTrue(resume["changed"])
        self.assertGreater(resume["control_version"], stop["control_version"])
        self.assertFalse(self.machine.resume_goal("g1")["changed"])
        events = self.machine.connection.execute(
            "SELECT event_id, action, prev_version, new_version FROM goal_control_events ORDER BY event_id").fetchall()
        self.assertEqual([tuple(e) for e in events], [
            (stop["control_version"], "stop", 0, stop["control_version"]),
            (resume["control_version"], "resume", stop["control_version"], resume["control_version"]),
        ])
        # Versions are globally unique across goals.
        self.machine.create_goal("g2", "Other", now_iso=NOW)
        other = self.machine.stop_goal("g2")
        self.assertNotIn(other["control_version"], (stop["control_version"], resume["control_version"]))

    def test_resume_on_never_stopped_goal_is_a_no_op(self):
        result = self.machine.resume_goal("g1")
        self.assertEqual((result["changed"], result["control_version"]), (False, 0))
        self.assertEqual(self.machine.connection.execute("SELECT COUNT(*) FROM goal_control_events").fetchone()[0], 0)

    def test_stop_works_on_any_goal_status_without_touching_it(self):
        for status in ("active", "paused", "done"):
            with self.subTest(status=status):
                goal_id = f"g-{status}"
                self.machine.create_goal(goal_id, status, now_iso=NOW)
                self.machine.update_goal(goal_id, status=status)
                self.assertTrue(self.machine.stop_goal(goal_id)["changed"])
                self.assertEqual(self.machine.get_goal(goal_id)["status"], status)
                self.machine.update_goal(goal_id, status="active")
                self.assertEqual(self.machine.get_goal_control(goal_id)["state"], "stopped")

    def test_cp04_3_execution_view_counts_and_text_line(self):
        for task_id in ("queued", "live", "unknown", "claimed", "review", "locked"):
            self.cut(task_id)
            self.machine.link_task_to_goal("g1", "p", task_id, now_iso=NOW)
        self.bind("live", "alpha", "w1:p1")
        self.bind("unknown", "alpha", "w1:p2")
        self.machine.observe_runtime("p", "unknown", expected_attempt_id=1, expected_binding_version=1,
                                     herdr_session="alpha", pane_id="w1:p2", observed_health="unknown")
        stuck = issue_launch_claim(self.machine.connection, project="p", task_id="claimed", attempt_id=1,
                                   contract_fingerprint="fp", role="worker", executor="claude")
        claim_authorized_launch(self.machine.connection, launch_id=stuck.launch_id, role="worker",
                                executor="claude", claimed_by="crashed-run")
        self.machine.transition_task("p", "review", "running", source="test")
        self.machine.transition_task("p", "review", "reviewing", source="test")
        self.machine.connection.execute(REVIEW_ADMISSION_LOCK_DDL)
        self.machine.connection.execute(
            "INSERT INTO mcp_review_locks (project, task_id, owner, claimed_at) VALUES (?, ?, ?, ?)",
            ("p", "locked", "owner-1", 1.0),
        )
        self.machine.connection.commit()
        never = self.machine.list_goals()[0].to_dict()
        self.assertNotIn("execution", never)
        stop = self.machine.stop_goal("g1", actor="planner", reason="budget")
        goal = self.machine.list_goals()[0].to_dict()
        execution = goal["execution"]
        self.assertEqual(execution, {
            "control": "stopped", "control_version": stop["control_version"], "intake": "stopped",
            "already_live": 1, "uncertain": 2, "open_review": 2,
            "stopped_at": execution["stopped_at"], "stopped_by": "planner", "stopped_reason": "budget",
        })
        self.assertEqual({k: v for k, v in goal.items() if k != "execution"}, never)
        line = cli._format_goal_line(goal)
        self.assertIn("STOPPED (live 1, uncertain 2, review 2)", line)
        self.assertNotIn("STOPPED", cli._format_goal_line(never))
        # Resumed: the view disappears again (byte-identical to never stopped).
        self.machine.resume_goal("g1")
        self.assertNotIn("execution", self.machine.list_goals()[0].to_dict())


class CP04ClaimFenceTests(MachineTestCase):
    """CP04-2: pre-stop grants never survive stop -> resume; fresh stamped claims succeed once."""

    def setUp(self):
        super().setUp()
        self.cut("a")
        self.machine.create_goal("g1", "Goal", now_iso=NOW)
        self.conn = self.machine.connection

    def issue(self, **kwargs):
        return issue_launch_claim(self.conn, project="p", task_id="a", attempt_id=1, contract_fingerprint="fp",
                                  role=kwargs.pop("role", "worker"), executor="claude", **kwargs)

    def claim(self, claim, role="worker"):
        return claim_authorized_launch(self.conn, launch_id=claim.launch_id, role=role, executor="claude",
                                       claimed_by="test")

    def assertRefused(self, claim, code, role="worker"):
        with self.assertRaises(GovernanceError) as raised:
            self.claim(claim, role)
        self.assertEqual(raised.exception.code, code)
        self.assertEqual(get_launch_claim(self.conn, claim.launch_id).claim_status, "refused")
        self.assertEqual(list_launch_claim_events(self.conn, claim.launch_id)[-1]["event_kind"], "refused")

    def test_cp04_2_pre_stop_claim_is_refused_after_stop_and_resume(self):
        self.machine.link_task_to_goal("g1", "p", "a", now_iso=NOW)
        pre_stop = self.issue()
        self.assertEqual(pre_stop.goal_control_version, 0)
        self.machine.stop_goal("g1")
        stopped_claim = self.issue()
        self.assertRefused(stopped_claim, "goal_stopped")
        resumed = self.machine.resume_goal("g1")
        self.assertRefused(pre_stop, "goal_control_version_mismatch")
        fresh = self.issue()
        self.assertEqual(fresh.goal_control_version, resumed["control_version"])
        self.assertEqual(self.claim(fresh).claim_status, "claimed")
        with self.assertRaises(GovernanceError) as replay:
            self.claim(fresh)
        self.assertEqual(replay.exception.code, "launch_already_claimed")

    def test_cp04_4_pre_link_claim_is_refused_once_linked(self):
        pre_link = self.issue()
        self.assertIsNone(pre_link.goal_control_version)
        self.machine.link_task_to_goal("g1", "p", "a", now_iso=NOW)
        self.assertRefused(pre_link, "goal_control_version_mismatch")

    def test_claimed_before_stop_is_never_consumed_after_it(self):
        self.machine.link_task_to_goal("g1", "p", "a", now_iso=NOW)
        claimed = self.claim(self.issue(role="reviewer"), role="reviewer")
        self.machine.stop_goal("g1")
        with self.assertRaises(GovernanceError) as raised:
            consume_launch_claim(self.conn, claimed.launch_id, expected={"role": "reviewer"})
        self.assertEqual(raised.exception.code, "goal_stopped")
        self.machine.resume_goal("g1")
        with self.assertRaises(GovernanceError) as raised:
            consume_launch_claim(self.conn, claimed.launch_id, expected={"role": "reviewer"})
        self.assertEqual(raised.exception.code, "goal_control_version_mismatch")

    def test_cp04_2_critic_fallback_secondary_after_stop_is_refused(self):
        self.machine.transition_task("p", "a", "running", source="test")
        self.machine.transition_task("p", "a", "reviewing", source="test")
        self.machine.link_task_to_goal("g1", "p", "a", now_iso=NOW)
        task = self.machine.get_task("p", "a")
        cfg = SimpleNamespace()
        primary = cli._claim_reviewer_launch(self.machine, task, cfg, contract_fp="", executor="codex",
                                             claimed_by="cli:review")
        self.machine.stop_goal("g1")
        request = SimpleNamespace(chosen_reviewer="claude", requested_model="gpt-x")
        declined = object()
        with mock.patch("ocx.cli.fallback_independence_problem", return_value=None), \
                mock.patch("ocx.cli.decline_critic_fallback", return_value=declined) as decline, \
                mock.patch("ocx.cli.run_critic_fallback_review") as secondary_run:
            report, secondary = cli._owner_critic_fallback(
                self.machine, task, cfg, request, contract_fp="", claimed_by="cli:review:fallback")
        self.assertIs(report, declined)
        self.assertIsNone(secondary)
        secondary_run.assert_not_called()
        self.assertIn("goal_stopped", decline.call_args.args[1])
        statuses = [(c.role, c.claim_status) for c in list_launch_claims(self.conn)]
        self.assertEqual(sorted(statuses), [("reviewer", "claimed"), ("reviewer", "refused")])
        self.assertEqual(primary.claim_status, "claimed")


# =========================================================================== CP04 CLI launches


class _RecordingPool:
    instances: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.argv = None
        _RecordingPool.instances.append(self)

    def launch(self, plan, *, task_id, wait=False):
        self.argv = list(self.kwargs["ocx_argv_builder"]("w9:p1"))
        return BackendHandle(backend="pool", pane_id="w9:p1", session="work")


class _RecordingInPlace:
    name = "inplace"
    launches: list = []

    def __init__(self, *args, **kwargs):
        pass

    def is_available(self):
        return True

    def launch(self, plan, *, task_id, wait=True, on_launch=None):
        _RecordingInPlace.launches.append(task_id)
        if on_launch is not None:
            on_launch(4242)
        return BackendHandle(backend="inplace", pid=4242, exit_code=0, message="done")


class CliLaunchTestCase(unittest.TestCase):
    def setUp(self):
        _clean_herdr_env(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        home = self.root / "home"
        home.mkdir()
        env = mock.patch.dict(os.environ, {
            "HOME": str(home), "OCX_AUTO_MW": "0", "PITLOOP_AUTO_MW": "0",
            "PITLOOP_PROFILES_PATH": str(self.root / "no-profiles.toml"), "CODEX_HOME": str(home / ".codex"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for args in (("init", "-b", "main"), ("config", "user.name", "T"), ("config", "user.email", "t@example.invalid")):
            self.git(*args)
        (self.repo / "module.py").write_text("value = 0\n")
        self.git("add", ".")
        self.git("commit", "-m", "base")
        base = self.git("rev-parse", "HEAD")
        self.db = self.root / "tasks.db"
        self.state = self.root / "state.json"
        self.config = self.root / "config.json"
        self.config.write_text("{}")
        with TaskStateMachine(self.db, self.state) as machine:
            machine.create_goal("g1", "Goal", now_iso=NOW)
            for task_id in ("a", "b"):
                machine.create_task(build_contract(
                    task_id=task_id, project="sample", repo_root=self.repo, worktree=self.repo,
                    goal="Handle input", base_ref="main", base_sha=base, tier=2,
                    allowed_paths=("module.py",), acceptance_cmd="true", executor="claude",
                ))
                machine.link_task_to_goal("g1", "sample", task_id)
            machine.transition_task("sample", "b", "running", source="run:herdr", herdr_pane_id="w2:p2",
                                    herdr_session="work", herdr_state="working")
        _RecordingPool.instances = []
        _RecordingInPlace.launches = []
        for target, value in (
            ("ocx.cli.ExecutorPoolBackend", _RecordingPool),
            ("ocx.cli.InPlaceBackend", _RecordingInPlace),
            ("ocx.cli.resolve_pool_session", lambda *_a, **_k: ""),
            ("ocx.cli.resolve_pool_tab", lambda *_a, **_k: ""),
            ("ocx.cli.ensure_worktree_trusted", lambda *_a, **_k: {"claude": True, "codex": True}),
            ("ocx.middleware.mark_dispatched", lambda *_a, **_k: {}),
            ("ocx.cli.observe_herdr_sessions",
             lambda *_a, **_k: herdr_module.observe_herdr_sessions(runner=herdr_runner({"work": ["w2:p2"]}))),
            ("ocx.cli.list_all_live_pane_ids", lambda *_a, **_k: {"w2:p2"}),
            ("ocx.cli.list_herdr_agents", lambda *_a, **_k: []),
        ):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def cli(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(["--db", str(self.db), "--state-out", str(self.state), *argv])
        return code, stdout.getvalue(), stderr.getvalue()

    def json_cli(self, *argv):
        code, out, err = self.cli(*argv, "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out.strip().splitlines()[-1])

    def control(self):
        with TaskStateMachine(self.db, self.state) as machine:
            return machine.get_goal_control("g1")

    def task(self, task_id):
        with TaskStateMachine(self.db, self.state) as machine:
            return machine.get_task("sample", task_id)

    def claims(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return list_launch_claims(conn)

    def run_pool(self, task_id):
        return self.cli("run", task_id, "--pool", "--executor", "claude", "--config-path", str(self.config), "--json")


class CP04EndToEndTests(CliLaunchTestCase):
    def test_cp04_1_stop_survives_everything_and_resume_launches_nothing(self):
        stop = self.json_cli("goal", "stop", "g1", "--reason", "hold intake", "--actor", "planner")
        self.assertTrue(stop["changed"])
        version = stop["control_version"]
        # Reopen the DB and an MCP server; status, sync, reconcile and goal update never resume it.
        server = mcp_server.PitloopMcpServer(db_path=self.db, state_path=self.state, config_path=self.config,
                                             skills_dir=self.root / "no-skills",
                                             pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
        status = server._tool_status({"include_pool": False})
        self.assertEqual(status["goals"][0]["execution"]["control"], "stopped")
        self.assertEqual(self.cli("status")[0], 0)
        self.assertEqual(self.cli("sync", "--logs-dir", str(self.root / "logs"))[0], 0)
        cli._reconcile_dead_managed_panes(self.db, self.state)
        self.json_cli("goal", "update", "g1", "--status", "active")
        self.assertEqual((self.control()["state"], self.control()["control_version"]), ("stopped", version))
        # run A is refused: zero launches, an audited refused claim. Live B is untouched.
        code, _out, err = self.run_pool("a")
        self.assertEqual(code, 1)
        self.assertIn("goal_stopped", err)
        self.assertEqual(_RecordingPool.instances, [])
        refused = self.claims()
        self.assertEqual([c.claim_status for c in refused], ["refused"])
        b = self.task("b")
        self.assertEqual((b.state, b.herdr_pane_id), ("running", "w2:p2"))
        # Idempotent stop.
        self.assertFalse(self.json_cli("goal", "stop", "g1")["changed"])
        # Resume bumps the version and launches nothing.
        resume = self.json_cli("goal", "resume", "g1")
        self.assertTrue(resume["changed"])
        self.assertGreater(resume["control_version"], version)
        self.assertEqual((_RecordingPool.instances, _RecordingInPlace.launches), ([], []))
        self.assertEqual(len(self.claims()), 1)
        self.assertFalse(self.json_cli("goal", "resume", "g1")["changed"])
        # An explicit run now launches exactly once.
        code, out, err = self.run_pool("a")
        self.assertEqual(code, 0, err)
        nested = _RecordingPool.instances[0].argv[1:]
        code, _out, err = self.cli(*nested[4:])
        self.assertEqual(code, 0, err)
        self.assertEqual(_RecordingInPlace.launches, ["a"])
        # Replaying the spent launch_id or the old refused one launches nothing more.
        for launch_id in (nested[nested.index("--launch-id") + 1], refused[0].launch_id):
            replay = list(nested[4:])
            replay[replay.index("--launch-id") + 1] = launch_id
            code, _out, err = self.cli(*replay)
            self.assertNotEqual(code, 0)
        self.assertEqual(_RecordingInPlace.launches, ["a"])

    def test_cp04_3_execution_parity_across_state_status_and_mcp(self):
        self.json_cli("goal", "stop", "g1")
        with TaskStateMachine(self.db, self.state) as machine:
            machine.publish_state()
        state_goal = json.loads(self.state.read_text())["goals"][0]
        status_goal = self.json_cli("status")["goals"][0]
        goal_status_goal = self.json_cli("goal", "status")["goals"][0]
        self.assertEqual(goal_status_goal["execution"], status_goal["execution"])
        server = mcp_server.PitloopMcpServer(db_path=self.db, state_path=self.state, config_path=self.config,
                                             skills_dir=self.root / "no-skills")
        mcp_goal = server._tool_status({"include_pool": False})["goals"][0]
        self.assertEqual(state_goal["execution"], status_goal["execution"])
        self.assertEqual(state_goal["execution"], mcp_goal["execution"])
        self.assertEqual(state_goal["execution"]["already_live"], 1)
        code, out, _err = self.cli("goal", "list")
        self.assertIn("STOPPED (live 1, uncertain 0, review 0)", out)

    def test_cp04_unhold_to_running_is_refused_on_a_stopped_goal(self):
        with TaskStateMachine(self.db, self.state) as machine:
            machine.transition_task("sample", "a", "held", source="hold:cli", reason="wait")
        self.json_cli("goal", "stop", "g1")
        code, _out, err = self.cli("unhold", "a", "--to", "running", "--reason", "go")
        self.assertEqual(code, 1, err)
        self.assertIn("goal_stopped", err)
        self.assertEqual(self.task("a").state, "held")
        # Releasing to a non-running state is not a launch and stays allowed.
        self.assertEqual(self.cli("unhold", "a", "--to", "needs_you", "--reason", "later")[0], 0)
        self.assertEqual(self.task("a").state, "needs_you")

    def test_cp04_direct_backends_refuse_before_any_process(self):
        self.json_cli("goal", "stop", "g1")
        for backend in ("inplace", "container", "subprocess"):
            with self.subTest(backend=backend), \
                    mock.patch("ocx.cli.ContainerBackend") as container, \
                    mock.patch("ocx.cli.SubprocessBackend") as sub:
                code, _out, err = self.cli("run", "a", "--backend", backend, "--executor", "claude",
                                           "--config-path", str(self.config))
                self.assertEqual(code, 1, err)
                self.assertIn("goal_stopped", err)
                container.return_value.launch.assert_not_called()
                sub.return_value.launch.assert_not_called()
        self.assertEqual(_RecordingInPlace.launches, [])
        self.assertEqual(self.task("a").state, "queued")


class CP04McpDispatchTests(McpTestCase):
    def setUp(self):
        super().setUp()
        _clean_herdr_env(self)

    def test_cp04_dispatch_launch_true_on_stopped_goal_spawns_no_child(self):
        repo = self.make_repo()
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout="{}", stderr=""))
        self.server.runner = runner
        with TaskStateMachine(self.db, self.state) as machine:
            machine.create_goal("g1", "Goal")
            machine.stop_goal("g1")

        real_write = mcp_server.middleware.write_delivery_record

        def link_then_write(*args, **kwargs):
            # A concurrent `goal link` lands between the cut and the launch.
            with TaskStateMachine(self.db, self.state) as machine:
                machine.link_task_to_goal("g1", repo.name, "task-one")
            return real_write(*args, **kwargs)

        with mock.patch.object(mcp_server.middleware, "write_delivery_record", side_effect=link_then_write), \
                mock.patch.object(mcp_server, "match_skills", return_value=[]):
            payload, is_error = self.call("pitloop_dispatch", {
                "task_id": "task-one", "repo": str(repo), "goal": "g", "executor": "claude",
                "allowed_paths": ["src/"], "acceptance_cmd": "true", "launch": True,
            })
        self.assertTrue(is_error)
        self.assertIn("goal_stopped", payload["error"])
        runner.assert_not_called()
        self.assertEqual(self.rows("SELECT state FROM tasks WHERE task_id = 'task-one'"), [("queued",)])

    def test_cp04_dispatch_launch_false_cut_is_allowed_on_stopped_goal(self):
        repo = self.make_repo()
        with TaskStateMachine(self.db, self.state) as machine:
            machine.create_goal("g1", "Goal")
            machine.stop_goal("g1")
        real_write = mcp_server.middleware.write_delivery_record

        def link_then_write(*args, **kwargs):
            # The same linking fixture as the launch=True test: the cut task is linked to g1.
            with TaskStateMachine(self.db, self.state) as machine:
                machine.link_task_to_goal("g1", repo.name, "task-one")
            return real_write(*args, **kwargs)

        with mock.patch.object(mcp_server.middleware, "write_delivery_record", side_effect=link_then_write), \
                mock.patch.object(mcp_server, "match_skills", return_value=[]):
            payload = self.dispatch_task(repo, launch=False)
        self.assertFalse(payload["launched"])
        self.assertEqual(self.rows("SELECT state FROM tasks WHERE task_id = 'task-one'"), [("queued",)])
        self.assertEqual(self.rows("SELECT goal_id FROM task_goals WHERE task_id = 'task-one'"), [("g1",)])
        with TaskStateMachine(self.db, self.state) as machine:
            self.assertEqual(machine.get_goal_control("g1")["state"], "stopped")

    def test_failed_launch_rollback_restores_binding_history_and_leaves_zero_active_bindings(self):
        """B13: the real pitloop_dispatch(launch=True) rollback path through _restore_task."""
        repo = self.make_repo()
        task = self.dispatch_task(repo)["task"]
        project = repo.name
        with TaskStateMachine(self.db, self.state) as machine:
            # Historical bindings: v1 closed, v2 superseded by a same-pane rebind, v3 closed.
            machine.transition_task(project, "task-one", "running", source="run:herdr", herdr_pane_id="w1:p1",
                                    herdr_session="alpha", herdr_state="working")
            machine.transition_task(project, "task-one", "needs_you", source="test")
            machine.transition_task(project, "task-one", "running", source="run:herdr", herdr_pane_id="w1:p1",
                                    herdr_session="alpha", herdr_state="working")
            machine.transition_task(project, "task-one", "failed", source="exit:herdr", herdr_pane_id="",
                                    herdr_state="closed")
            machine.transition_task(project, "task-one", "archived", source="test", reason="done")
        remove_worktree(repo, Path(task["worktree"]), branch="pitloop/task-one", base_ref="HEAD",
                        force=True, delete_branch=True)
        history = self.rows("SELECT * FROM task_runtime_bindings ORDER BY binding_version")
        self.assertEqual([(r[3], r[7]) for r in history], [(1, "superseded"), (2, "closed")])

        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout="{}", stderr=""))
        self.server.runner = runner

        failed: list = []

        def bind_then_fail(_machine, *args, **kwargs):
            # A new active binding of the re-dispatched attempt exists when the dispatch fails,
            # so the rollback (_restore_task) must remove it and bring the history back.
            if failed:
                return None  # the republish after the rollback
            failed.append(True)
            with contextlib.closing(sqlite3.connect(self.db)) as conn:
                attempt = conn.execute("SELECT attempt_id FROM tasks WHERE task_id = 'task-one'").fetchone()[0]
                conn.execute(
                    "INSERT INTO task_runtime_bindings (project, task_id, attempt_id, binding_version, herdr_session, "
                    "pane_id, agent, status, runtime_health, bound_at, last_observed_at, source) "
                    "VALUES (?, 'task-one', ?, 1, 'beta', 'w1:p9', 'claude', 'active', 'live', ?, NULL, 'run:herdr')",
                    (project, attempt, NOW),
                )
                conn.commit()
            self.assertEqual(self.rows("SELECT COUNT(*) FROM task_runtime_bindings WHERE status = 'active'"), [(1,)])
            raise RuntimeError("publish failed")

        with mock.patch.object(mcp_server, "match_skills", return_value=[]), \
                mock.patch.object(mcp_server.TaskStateMachine, "publish_state", autospec=True,
                                  side_effect=bind_then_fail):
            payload, is_error = self.call("pitloop_dispatch", {
                "task_id": "task-one", "repo": str(repo), "goal": "reuse", "executor": "claude",
                "allowed_paths": ["src/"], "acceptance_cmd": "true", "launch": True,
            })
        runner.assert_not_called()
        self.assertTrue(is_error, payload)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM task_runtime_bindings WHERE status = 'active'"), [(0,)])
        # The prior audit history comes back verbatim (no row of the failed launch survives).
        self.assertEqual(self.rows("SELECT * FROM task_runtime_bindings ORDER BY binding_version"), history)
        self.assertEqual(self.rows("SELECT state FROM tasks WHERE task_id = 'task-one'"), [("archived",)])


# =========================================================================== CP04-4 races


class CP04RaceTests(MachineTestCase):
    def setUp(self):
        super().setUp()
        self.cut("a")
        self.machine.create_goal("g1", "Goal", now_iso=NOW)
        self.machine.link_task_to_goal("g1", "p", "a", now_iso=NOW)
        self.other = TaskStateMachine(self.db, self.state)
        self.addCleanup(self.other.close)

    def fence(self, machine):
        return cli._goal_stop_fence(machine)

    def test_stop_vs_outer_and_nested_run_claims(self):
        outer = issue_launch_claim(self.machine.connection, project="p", task_id="a", attempt_id=1,
                                   contract_fingerprint="fp", role="worker", executor="claude")
        self.other.stop_goal("g1")  # second connection stops between issuance and handoff
        from ocx.governance import refuse_launch_claim_if_goal_fenced

        with self.assertRaises(GovernanceError) as raised:
            refuse_launch_claim_if_goal_fenced(self.machine.connection, outer.launch_id)
        self.assertEqual(raised.exception.code, "goal_stopped")
        self.assertEqual(get_launch_claim(self.machine.connection, outer.launch_id).claim_status, "refused")
        # The nested claim (a pending claim presented after the stop) is refused too.
        nested = issue_launch_claim(self.machine.connection, project="p", task_id="a", attempt_id=1,
                                    contract_fingerprint="fp", role="worker", executor="claude")
        with self.assertRaises(GovernanceError):
            claim_authorized_launch(self.machine.connection, launch_id=nested.launch_id, role="worker",
                                    executor="claude", claimed_by="nested")

    def test_stop_vs_goal_update_status(self):
        self.other.stop_goal("g1")
        for status in ("paused", "active", "done", "active"):
            self.machine.update_goal("g1", status=status)
        self.assertEqual(self.other.get_goal_control("g1")["state"], "stopped")

    def test_stop_vs_unhold_to_running(self):
        self.machine.transition_task("p", "a", "held", source="hold:cli", reason="wait")
        # Stop commits on the other connection first: the unhold refuses atomically.
        self.other.stop_goal("g1")
        with self.assertRaises(GovernanceError):
            self.machine.transition_task("p", "a", "running", source="unhold:cli", reason="go",
                                         before_commit=self.fence(self.machine))
        self.assertEqual(self.machine.get_task("p", "a").state, "held")
        # An unhold committed BEFORE the stop is counted (live), never lost.
        self.other.resume_goal("g1")
        self.machine.transition_task("p", "a", "running", source="unhold:cli", reason="go",
                                     before_commit=self.fence(self.machine))
        self.other.stop_goal("g1")
        execution = self.other.list_goals()[0].execution
        self.assertEqual(execution["already_live"] + execution["uncertain"], 1)

    def test_stop_vs_unhold_threaded_barrier(self):
        self.machine.transition_task("p", "a", "held", source="hold:cli", reason="wait")
        barrier = threading.Barrier(2)
        outcome: dict[str, object] = {}

        def stopper():
            with TaskStateMachine(self.db, self.state) as machine:
                barrier.wait()
                outcome["stop"] = machine.stop_goal("g1")["changed"]

        def unholder():
            with TaskStateMachine(self.db, self.state) as machine:
                barrier.wait()
                try:
                    machine.transition_task("p", "a", "running", source="unhold:cli", reason="go",
                                            before_commit=cli._goal_stop_fence(machine))
                    outcome["unhold"] = "running"
                except GovernanceError as error:
                    outcome["unhold"] = error.code

        threads = [threading.Thread(target=stopper), threading.Thread(target=unholder)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertTrue(outcome["stop"])
        state = self.machine.get_task("p", "a").state
        execution = self.machine.list_goals()[0].execution
        if outcome["unhold"] == "running":  # serialized before the stop: counted, never uncounted
            self.assertEqual(state, "running")
            self.assertEqual(execution["already_live"] + execution["uncertain"], 1)
        else:
            self.assertEqual((outcome["unhold"], state), ("goal_stopped", "held"))
            self.assertEqual(execution["already_live"] + execution["uncertain"], 0)

    def test_stop_vs_goal_link_and_pre_link_claim(self):
        self.cut("late")
        pre_link = issue_launch_claim(self.machine.connection, project="p", task_id="late", attempt_id=1,
                                      contract_fingerprint="fp", role="worker", executor="claude")
        self.other.stop_goal("g1")
        self.other.link_task_to_goal("g1", "p", "late")
        self.assertEqual(goal_stop_problem(self.machine.connection, "p", "late")[0], "goal_stopped")
        with self.assertRaises(GovernanceError) as raised:
            claim_authorized_launch(self.machine.connection, launch_id=pre_link.launch_id, role="worker",
                                    executor="claude", claimed_by="t")
        self.assertEqual(raised.exception.code, "goal_stopped")
        self.other.resume_goal("g1")
        second = issue_launch_claim(self.machine.connection, project="p", task_id="late", attempt_id=1,
                                    contract_fingerprint="fp", role="worker", executor="claude",
                                    goal_control_version=None)
        self.assertIsNotNone(second.goal_control_version)  # stamped live inside the write lock

    def test_crash_after_claim_survives_restart_counted_uncertain_never_replayed(self):
        claim = issue_launch_claim(self.machine.connection, project="p", task_id="a", attempt_id=1,
                                   contract_fingerprint="fp", role="worker", executor="claude")
        claim_authorized_launch(self.machine.connection, launch_id=claim.launch_id, role="worker",
                                executor="claude", claimed_by="crashed")
        self.machine.stop_goal("g1")
        self.machine.close()
        with TaskStateMachine(self.db, self.state) as restarted:
            self.assertEqual(get_launch_claim(restarted.connection, claim.launch_id).claim_status, "claimed")
            execution = restarted.list_goals()[0].execution
            self.assertEqual((execution["uncertain"], execution["already_live"]), (1, 0))
            with self.assertRaises(GovernanceError) as raised:
                claim_authorized_launch(restarted.connection, launch_id=claim.launch_id, role="worker",
                                        executor="claude", claimed_by="replay")
            self.assertEqual(raised.exception.code, "launch_already_claimed")
            self.assertEqual(restarted.get_goal_control("g1")["state"], "stopped")


# =========================================================================== R2: Codex R1 (#195) blockers


def _other(db, state):
    """A second, independent connection (another process committing concurrently)."""
    return TaskStateMachine(db, state)


class R2B01SamePaneRebindTests(MachineTestCase):
    def test_rebind_to_identical_session_and_pane_after_needs_you_starts_a_new_version(self):
        self.cut("t")
        self.bind("t", "alpha", "w1:p3")
        self.machine.transition_task("p", "t", "needs_you", source="claude_hook", reason="question")
        # Same (session, pane), no pane clear in between: an explicit launch/rebind.
        self.bind("t", "alpha", "w1:p3")
        rows = self.machine.connection.execute(
            "SELECT binding_version, status, herdr_session, pane_id FROM task_runtime_bindings ORDER BY binding_version"
        ).fetchall()
        self.assertEqual([tuple(r) for r in rows], [(1, "superseded", "alpha", "w1:p3"), (2, "active", "alpha", "w1:p3")])
        late = self.machine.observe_runtime("p", "t", expected_attempt_id=1, expected_binding_version=1,
                                            herdr_session="alpha", pane_id="w1:p3", observed_health="closed")
        self.assertEqual((late.applied, late.reason), (False, "stale_binding_version"))
        task = self.machine.get_task("p", "t")
        self.assertEqual((task.state, task.herdr_pane_id), ("running", "w1:p3"))
        self.assertEqual(self.machine.get_runtime_binding("p", "t")["binding_version"], 2)

    def test_metadata_update_keeping_ownership_keeps_the_version(self):
        self.cut("t")
        self.bind("t", "alpha", "w1:p3")
        self.machine.transition_task("p", "t", "running", source="tell", herdr_state="working", herdr_agent="claude")
        self.machine.transition_task("p", "t", "running", source="claude_hook", herdr_pane_id="w1:p3",
                                     origin_pane_id="w1:p3", origin_session="alpha", herdr_state="working")
        self.assertEqual(self.machine.get_runtime_binding("p", "t")["binding_version"], 1)


class R2B02LegacyPassFenceTests(ReconcileTestCase):
    def test_queued_task_bound_during_the_agent_probe_is_never_failed_by_the_legacy_pass(self):
        self.cut("old")
        self.machine.transition_task("p", "old", "running", source="run:herdr", herdr_pane_id="w9:p9")
        self.cut("q")
        machine = self.machine

        def agents_while_binding(*_a, **_k):
            # While the bare agent list is being read, `q` is launched session-qualified.
            machine.transition_task("p", "q", "running", source="run:inplace", herdr_pane_id="w1:p5",
                                    herdr_session="alpha", herdr_state="working")
            return [SimpleNamespace(pane_id="w9:p9")]

        with mock.patch("ocx.cli.observe_herdr_sessions",
                        side_effect=lambda *a, **k: herdr_module.observe_herdr_sessions(
                            runner=herdr_runner({"alpha": ["w1:p5"]}))), \
                mock.patch("ocx.cli.list_all_live_pane_ids", return_value={"w9:p9"}), \
                mock.patch("ocx.cli.list_herdr_agents", side_effect=agents_while_binding), \
                mock.patch("ocx.cli.record_diagnostic") as diagnostic:
            cli._reconcile_dead_managed_panes(self.db, self.state)
        q = self.machine.get_task("p", "q")
        self.assertEqual((q.state, q.herdr_pane_id), ("running", "w1:p5"))
        self.assertEqual(self.machine.get_runtime_binding("p", "q")["status"], "active")
        self.assertEqual(self.machine.get_task("p", "old").state, "running")
        diagnostic.assert_not_called()

    def test_session_bound_non_running_task_never_falls_through_to_bare_id_cleanup(self):
        self.cut("nb")
        self.bind("nb", "alpha", "w1:p6")
        self.machine.transition_task("p", "nb", "needs_you", source="claude_hook", reason="question")
        self.cut("old")
        self.machine.transition_task("p", "old", "running", source="run:herdr", herdr_pane_id="w9:p9")
        events = self.events("nb")
        # The bare pane list no longer shows w1:p6 (another session answered for the bare ID).
        self.reconcile(herdr_runner({"alpha": ["w1:p6"]}), live_panes={"w9:p9"},
                       legacy_agents=[SimpleNamespace(pane_id="w9:p9")])
        nb = self.machine.get_task("p", "nb")
        self.assertEqual((nb.state, nb.herdr_pane_id), ("needs_you", "w1:p6"))
        self.assertEqual(self.binding("nb")["status"], "active")
        self.assertEqual(self.events("nb"), events)


def _agent(pane, cwd, session, status="working"):
    return HerdrAgent(pane_id=pane, agent="claude", agent_status=status, cwd=cwd, session=session)


def _record(task_id, worktree, **binding):
    return {"project": "p", "task_id": task_id, "worktree": worktree, "latest_dispatch_event": "start",
            "review_rounds": 0, "last_event_at": NOW, **binding}


class R2B03ReconcilerBindingStatusTests(unittest.TestCase):
    def reconcile(self, records, agents):
        snapshot = reconcile_state(records, agents, now_iso=NOW, path_exists=lambda _path: True)
        return {task.task_id: task for task in snapshot.tasks}

    def test_alpha_bound_task_never_acquires_a_beta_agent_in_the_same_worktree(self):
        tasks = self.reconcile(
            [_record("a", "/work/shared", herdr_session="alpha", herdr_binding_pane="w1:p1",
                     herdr_binding_status="active")],
            [_agent("w1:p2", "/work/shared", "beta")],
        )
        self.assertIsNone(tasks["a"].herdr_pane_id)

    def test_closed_binding_never_steals_its_former_pane_from_the_active_owner(self):
        tasks = self.reconcile(
            [_record("a", "/work/a", herdr_session="alpha", herdr_binding_pane="w1:p3", herdr_binding_status="closed"),
             _record("b", "/work/b", herdr_session="alpha", herdr_binding_pane="w1:p3", herdr_binding_status="active")],
            [_agent("w1:p3", "/work/b", "alpha")],
        )
        self.assertEqual(tasks["b"].herdr_pane_id, "w1:p3")
        self.assertIsNone(tasks["a"].herdr_pane_id)

    def test_closed_binding_never_reclaims_its_former_pane_even_by_worktree(self):
        tasks = self.reconcile(
            [_record("a", "/work/a", herdr_session="alpha", herdr_binding_pane="w1:p3", herdr_binding_status="closed")],
            [_agent("w1:p3", "/work/a", "alpha")],
        )
        self.assertIsNone(tasks["a"].herdr_pane_id)


class R2B04SyncParityTests(ReconcileTestCase):
    """B4: real OcxStore + real SQLite TaskStateMachine, zero telemetry ledger entries."""

    def test_sync_and_publish_state_agree_for_live_unknown_and_closed_without_telemetry(self):
        for task_id, session, pane in (("x", "alpha", "w1:p7"), ("y", "beta", "w1:p1"), ("z", "gamma", "w2:p9")):
            self.cut(task_id)
            self.bind(task_id, session, pane)
        self.reconcile(herdr_runner({"alpha": 1, "beta": ["w1:p1"], "gamma": []}))
        logs = self.root / "logs"
        logs.mkdir()
        published = self.machine.publish_state().to_dict()
        arguments = argparse.Namespace(db=self.db, logs_dir=logs, state_out=self.root / "sync.json", json=False)
        agents = herdr_module.observe_herdr_sessions(runner=herdr_runner({"beta": ["w1:p1"]})).agents
        # The real OcxStore reads the (empty) telemetry ledgers; token logs on this host are not scanned.
        with mock.patch("ocx.cli.list_herdr_agents", return_value=list(agents)), \
                mock.patch("ocx.cli.sync_token_logs", return_value=None):
            synced = cli._sync(arguments, emit=False)
        with cli._open_store(self.db) as store:
            self.assertEqual(store.get_task_records(), [])  # zero telemetry ledger records

        def comparable(payload):
            return [{k: v for k, v in task.items() if k != "elapsed_sec"} for task in payload["tasks"]]

        self.assertEqual(comparable(synced), comparable(published))
        self.assertEqual(synced["counts"], published["counts"])
        by_id = {task["task_id"]: task for task in synced["tasks"]}
        self.assertEqual({t: by_id[t]["state"] for t in "xyz"}, {"x": "running", "y": "running", "z": "failed"})
        self.assertEqual(
            {t: tuple(by_id[t].get(k) for k in BINDING_KEYS) for t in "xyz"},
            {"x": ("alpha", 1, "unknown"), "y": ("beta", 1, "live"), "z": ("gamma", 1, "closed")},
        )
        self.assertEqual(by_id["x"]["herdr_pane_id"], "w1:p7")  # kept through the alpha outage


class R2B05TaskDirectedSessionTests(CliLaunchTestCase):
    def setUp(self):
        super().setUp()
        with TaskStateMachine(self.db, self.state) as machine:
            machine.transition_task("sample", "a", "running", source="run:herdr", herdr_pane_id="w1:p3",
                                    herdr_session="alpha", herdr_state="working")
            machine.transition_task("sample", "b", "running", source="run:herdr", herdr_pane_id="w1:p3",
                                    herdr_session="beta", herdr_state="working")
            machine.publish_state()

    def assert_session(self, mocked, session):
        self.assertEqual(mocked.call_args.kwargs.get("session"), session, mocked.call_args)
        self.assertEqual(mocked.call_args.args[0], "w1:p3")

    def test_jump_tell_and_logs_target_the_bound_session(self):
        for task_id, session in (("a", "alpha"), ("b", "beta")):
            with self.subTest(task=task_id), \
                    mock.patch("ocx.cli.focus_pane", return_value=(True, "focused")) as focus, \
                    mock.patch("ocx.cli.send_agent_prompt", return_value=(True, "sent")) as tell, \
                    mock.patch("ocx.cli.read_agent_output", return_value=(True, "out\n")) as logs:
                self.assertEqual(self.cli("jump", task_id)[0], 0)
                self.assertEqual(self.cli("tell", task_id, "hello", "--project", "sample")[0], 0)
                self.assertEqual(self.cli("logs", task_id, "--project", "sample")[0], 0)
                for mocked in (focus, tell, logs):
                    self.assert_session(mocked, session)
                # The exact Herdr argv those calls produce carries `--session <bound>`.
                sent: list = []

                def runner(cmd, **_kw):
                    sent.append(list(cmd))
                    return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

                herdr_module.focus_pane("w1:p3", runner=runner, session=focus.call_args.kwargs["session"])
                herdr_module.send_agent_prompt("w1:p3", "hello", runner=runner, session=tell.call_args.kwargs["session"])
                herdr_module.read_agent_output("w1:p3", runner=runner, session=logs.call_args.kwargs["session"])
                self.assertTrue(sent)
                self.assertTrue(all(cmd[:3] == ["herdr", "--session", session] for cmd in sent), sent)

    def test_legacy_sessionless_task_keeps_the_bare_call(self):
        with TaskStateMachine(self.db, self.state) as machine:
            machine.transition_task("sample", "a", "failed", source="exit", herdr_pane_id="", herdr_state="closed")
            machine.create_task(build_contract(
                task_id="legacy", project="sample", repo_root=self.repo, worktree=self.repo, goal="g",
                base_ref="main", allowed_paths=("module.py",), executor="claude",
            ))
            machine.transition_task("sample", "legacy", "running", source="run:herdr", herdr_pane_id="w5:p5")
            machine.publish_state()
        with mock.patch("ocx.cli.send_agent_prompt", return_value=(True, "sent")) as tell:
            self.assertEqual(self.cli("tell", "legacy", "hi", "--project", "sample")[0], 0)
        self.assertNotIn("session", tell.call_args.kwargs)


class R2B05CleanSessionTests(unittest.TestCase):
    def test_clean_releases_exactly_the_bound_session_pane(self):
        from ocx.config import save_config
        from ocx.schema import OcxConfig

        def git(repo, *a):
            return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()

        _clean_herdr_env(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "demo"
            repo.mkdir()
            for args in (("init", "-b", "main"), ("config", "user.email", "t@example.invalid"),
                         ("config", "user.name", "T")):
                git(repo, *args)
            (repo / "README.md").write_text("x\n", encoding="utf-8")
            git(repo, "add", "README.md")
            git(repo, "commit", "-m", "init")
            base = ["--db", str(root / "ocx.db"), "--state-out", str(root / "state.json")]
            cfg_path = root / "config.json"
            save_config(OcxConfig(), cfg_path)
            errors = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(errors), \
                    mock.patch.dict(os.environ, {"OCX_DISABLE_AUTO_SYNC": "1"}):
                for task_id in ("pkt-1", "pkt-2"):
                    code = cli.main([*base, "cut", task_id, "--repo", str(repo), "--goal", "g",
                                     "--acceptance", "true", "--json"])
                    self.assertEqual(code, 0, errors.getvalue())
            with TaskStateMachine(root / "ocx.db", root / "state.json") as machine:
                machine.transition_task("demo", "pkt-1", "running", source="run:pool", herdr_pane_id="w1:p2",
                                        herdr_session="alpha", herdr_state="working")
                machine.transition_task("demo", "pkt-1", "ready_to_merge", source="test")
                machine.transition_task("demo", "pkt-2", "running", source="run:pool", herdr_pane_id="w1:p2",
                                        herdr_session="beta", herdr_state="working")
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"OCX_DISABLE_AUTO_SYNC": "1"}), \
                    mock.patch("ocx.cli.release_executor_pool_pane", return_value={"released": True}) as release, \
                    redirect_stdout(out):
                code = cli.main([*base, "clean", "pkt-1", "--json", "--config-path", str(cfg_path)])
            self.assertEqual(code, 0)
            release.assert_called_once()
            self.assertEqual(release.call_args.args[0], "w1:p2")
            self.assertEqual(release.call_args.kwargs["session"], "alpha")
            self.assertTrue(json.loads(out.getvalue())["pane_released"])


class _StopDuringLaunch:
    """A recording in-place backend that commits `goal stop` after its process started."""

    name = "inplace"
    launches: list = []
    observed: dict = {}

    def __init__(self, *args, **kwargs):
        pass

    def is_available(self):
        return True

    def launch(self, plan, *, task_id, wait=True, on_launch=None):
        _StopDuringLaunch.launches.append(task_id)
        db, state = _StopDuringLaunch.observed["paths"]
        with _other(db, state) as other:
            other.stop_goal("g1", actor="planner")  # the process is already running here
        if on_launch is not None:
            on_launch(4242)
        with _other(db, state) as other:
            _StopDuringLaunch.observed["state"] = other.get_task("sample", task_id).state
            _StopDuringLaunch.observed["claims"] = [c.claim_status for c in list_launch_claims(other.connection)]
            _StopDuringLaunch.observed["execution"] = other.list_goals()[0].execution
        return BackendHandle(backend="inplace", pid=4242, exit_code=0, message="done")


class R2B06WorkerPreSpawnFenceTests(CliLaunchTestCase):
    def nested_argv(self):
        code, _out, err = self.run_pool("a")
        self.assertEqual(code, 0, err)
        return _RecordingPool.instances[-1].argv[1:][4:]

    def run_nested_with(self, interleave):
        nested = self.nested_argv()
        real = cli._launch_claimed_inplace

        def between_claim_and_spawn(*args, **kwargs):
            interleave()
            return real(*args, **kwargs)

        with mock.patch("ocx.cli._launch_claimed_inplace", side_effect=between_claim_and_spawn):
            return self.cli(*nested)

    def test_stop_between_claim_and_spawn_refuses_with_zero_processes(self):
        for resume in (False, True):
            with self.subTest(resume=resume):
                if resume:
                    self.setUp_again()

                def interleave():
                    with _other(self.db, self.state) as other:
                        other.stop_goal("g1")
                        if resume:
                            other.resume_goal("g1")

                code, _out, err = self.run_nested_with(interleave)
                self.assertNotEqual(code, 0)
                self.assertIn("goal_control_version_mismatch" if resume else "goal_stopped", err)
                self.assertEqual(_RecordingInPlace.launches, [])
                claim = self.claims()[-1]
                self.assertEqual((claim.claim_status, claim.outcome), ("failed", "refused"))
                self.assertEqual(self.task("a").state, "queued")

    def setUp_again(self):
        with TaskStateMachine(self.db, self.state) as machine:
            if machine.get_goal_control("g1")["state"] == "stopped":
                machine.resume_goal("g1")
        _RecordingPool.instances = []
        _RecordingInPlace.launches = []

    def test_stop_after_the_process_started_preserves_the_live_worker(self):
        nested = self.nested_argv()
        _StopDuringLaunch.launches = []
        _StopDuringLaunch.observed = {"paths": (self.db, self.state)}
        with mock.patch("ocx.cli.InPlaceBackend", _StopDuringLaunch):
            code, _out, err = self.cli(*nested)
        self.assertEqual(code, 0, err)
        self.assertEqual(_StopDuringLaunch.launches, ["a"])
        self.assertEqual(_StopDuringLaunch.observed["state"], "running")  # never failed or killed
        self.assertEqual(_StopDuringLaunch.observed["claims"], ["confirmed"])
        execution = _StopDuringLaunch.observed["execution"]
        self.assertEqual(execution["control"], "stopped")
        self.assertEqual(execution["already_live"] + execution["uncertain"], 2)  # a (just started) and b
        self.assertEqual(self.claims()[-1].outcome, "exited")


class R2B06ReviewerPreSpawnFenceTests(MachineTestCase):
    def setUp(self):
        super().setUp()
        self.cut("a")
        self.machine.create_goal("g1", "Goal", now_iso=NOW)
        self.machine.link_task_to_goal("g1", "p", "a", now_iso=NOW)
        self.machine.transition_task("p", "a", "running", source="test")
        self.machine.transition_task("p", "a", "reviewing", source="test")

    def test_stop_or_stop_resume_between_reviewer_claim_and_critic_spawn_starts_zero_critics(self):
        for resume in (False, True):
            with self.subTest(resume=resume):
                if self.machine.get_goal_control("g1")["state"] == "stopped":
                    self.machine.resume_goal("g1")
                task = self.machine.get_task("p", "a")
                claim = cli._claim_reviewer_launch(self.machine, task, SimpleNamespace(), contract_fp="",
                                                   executor="codex", claimed_by="cli:review")
                with _other(self.db, self.state) as other:
                    other.stop_goal("g1")
                    if resume:
                        other.resume_goal("g1")
                with mock.patch("ocx.cli.run_critic_review") as critic:
                    with self.assertRaises(RoundCapError) as raised:
                        cli._run_cli_critic(self.machine, task, SimpleNamespace(), contract_fp="", claims=[claim])
                critic.assert_not_called()
                self.assertEqual(raised.exception.code,
                                 "goal_control_version_mismatch" if resume else "goal_stopped")
                self.assertEqual(list_launch_claim_events(self.machine.connection, claim.launch_id)[-1]["event_kind"],
                                 "refused")


class R2B06McpGateFenceTests(McpTestCase):
    def test_stop_after_the_gate_claimed_its_reviewer_starts_zero_critics(self):
        _clean_herdr_env(self)
        repo = self.make_repo()
        task = self.dispatch_task(repo)["task"]
        with TaskStateMachine(self.db, self.state) as machine:
            machine.create_goal("g1", "Goal")
            machine.link_task_to_goal("g1", repo.name, "task-one")
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        from ocx import cli as ocx_cli

        real_enter = ocx_cli._enter_primary_reviewing

        def enter_then_stop(*args, **kwargs):
            entered = real_enter(*args, **kwargs)
            with TaskStateMachine(self.db, self.state) as other:
                other.stop_goal("g1")  # committed after the reviewer claim, before the critic
            return entered

        with mock.patch.object(ocx_cli, "_enter_primary_reviewing", side_effect=enter_then_stop), \
                mock.patch.object(mcp_server, "run_critic_review") as critic:
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True,
                                                           "reviewer": "codex"})
        self.assertTrue(is_error, payload)
        critic.assert_not_called()
        self.assertIn("goal_stopped", json.dumps(payload))
        self.assertEqual(self.rows("SELECT state FROM tasks WHERE task_id = 'task-one'"), [("needs_you",)])


class R2B07DirectBackendStopDuringPreparationTests(CliLaunchTestCase):
    def test_stop_committed_during_preparation_launches_zero_processes(self):
        for backend in ("subprocess", "inplace", "container"):
            with self.subTest(backend=backend):
                with TaskStateMachine(self.db, self.state) as machine:
                    if machine.get_goal_control("g1")["state"] == "stopped":
                        machine.resume_goal("g1")
                before = len(self.claims())

                def trust_then_stop(*_a, **_k):
                    # The early pre-check already passed; the stop commits during preparation.
                    with _other(self.db, self.state) as other:
                        other.stop_goal("g1")
                    return {"claude": True, "codex": True}

                with mock.patch("ocx.cli.ensure_worktree_trusted", side_effect=trust_then_stop), \
                        mock.patch("ocx.cli.ContainerBackend") as container, \
                        mock.patch("ocx.cli.SubprocessBackend") as sub:
                    code, _out, err = self.cli("run", "a", "--backend", backend, "--executor", "claude",
                                               "--config-path", str(self.config))
                self.assertEqual(code, 1, err)
                self.assertIn("goal_stopped", err)
                container.return_value.launch.assert_not_called()
                sub.return_value.launch.assert_not_called()
                self.assertEqual(_RecordingInPlace.launches, [])
                new = self.claims()[before:]
                self.assertEqual([(c.role, c.claim_status) for c in new], [("worker", "refused")])
                self.assertEqual(self.task("a").state, "queued")


class R2B08SecondWorkerTests(CliLaunchTestCase):
    def test_run_on_an_already_live_task_after_stop_and_resume_is_refused(self):
        self.json_cli("goal", "stop", "g1")
        self.json_cli("goal", "resume", "g1")
        binding_before = self.binding_rows()
        dispatched = mock.Mock(return_value={})
        with mock.patch("ocx.middleware.mark_dispatched", dispatched):
            code, _out, err = self.run_pool("b")
            self.assertEqual(code, 1, err)
            self.assertIn("worker_already_live", err)
            self.assertEqual(_RecordingPool.instances, [])  # nothing typed into any pane
            with mock.patch("ocx.cli.SubprocessBackend") as sub:
                code, _out, err = self.cli("run", "b", "--backend", "subprocess", "--executor", "claude",
                                           "--config-path", str(self.config))
            self.assertEqual(code, 1, err)
            self.assertIn("worker_already_live", err)
            sub.return_value.launch.assert_not_called()
        dispatched.assert_not_called()
        self.assertEqual(_RecordingInPlace.launches, [])
        self.assertEqual(self.binding_rows(), binding_before)
        b = self.task("b")
        self.assertEqual((b.state, b.herdr_pane_id), ("running", "w2:p2"))
        self.assertEqual(sorted(c.claim_status for c in self.claims()), ["refused", "refused"])

    def binding_rows(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return conn.execute("SELECT * FROM task_runtime_bindings ORDER BY task_id, binding_version").fetchall()


def _passing_verification(task):
    return VerificationReport(task.project, task.task_id, task.base_sha or "", task.base_sha or "", True,
                              (), (), (), (), 0.1, NOW)


class R2B09CriticFenceTests(CliLaunchTestCase):
    def test_autofix_critic_on_a_stopped_goal_starts_zero_critics(self):
        from ocx import autofix as autofix_module

        real_loop = autofix_module.run_autofix_loop
        ungoverned = mock.Mock(side_effect=AssertionError("ungoverned critic"))

        def loop(machine, task, **kwargs):
            kwargs.setdefault("critic_fn", ungoverned)  # what an unfenced caller would run
            return real_loop(machine, task, verify_fn=_passing_verification, **kwargs)

        self.json_cli("goal", "stop", "g1")
        with mock.patch("ocx.cli.run_autofix_loop", side_effect=loop), \
                mock.patch("ocx.cli.run_critic_review") as critic:
            code, out, err = self.cli("autofix", "a", "--project", "sample", "--config-path", str(self.config),
                                      "--json")
        critic.assert_not_called()
        ungoverned.assert_not_called()
        self.assertEqual(code, 1, err)
        self.assertIn("goal_stopped", out + err)
        self.assertEqual([(c.role, c.claim_status) for c in self.claims()], [("reviewer", "refused")])

    def test_stop_between_loop_author_completion_and_critic_launch_starts_zero_critics(self):
        envelope = SimpleNamespace(
            repo_root=str(self.repo), project="sample", wave_branch="wave/loop",
            base_sha=self.git("rev-parse", "main"), hook_set_hash="hooks-v1", isolation="auto",
            goal_id="g1", wall_clock_sec=600.0, worker_watchdog_sec=0.0,
        )
        arguments = argparse.Namespace(config_path=self.config, db=self.db, state_out=self.state)
        spec = SimpleNamespace(task_id="a", tier=2, executor="claude", goal="a", allowed_paths=(),
                               acceptance_cmd="true", depends_on=())
        with TaskStateMachine(self.db, self.state) as machine:
            callbacks = cli._build_loop_callbacks(machine, envelope, arguments)
            # The loop worker finished; the stop commits before the critic launches.
            with _other(self.db, self.state) as other:
                other.stop_goal("g1")
            with mock.patch("ocx.cli.run_critic_review") as critic:
                result = callbacks["critic_fn"](spec, 1)
            critic.assert_not_called()
        self.assertEqual(result["verdict"], "error")
        self.assertTrue(result.get("goal_stopped"))
        self.assertEqual(result["cost_usd"], 0.0)
        self.assertEqual([(c.role, c.claim_status) for c in self.claims()], [("reviewer", "refused")])
        self.assertEqual(self.task("a").state, "queued")  # never moved to reviewing


class _LockedReads:
    """A connection proxy whose reads of one table fail like a locked or unreadable database."""

    def __init__(self, conn, table, error):
        self._conn, self._table, self._error = conn, table, error

    def execute(self, sql, *args):
        if self._table in sql and sql.lstrip().upper().startswith("SELECT"):
            raise self._error
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class R2B10GoalControlReadFailureTests(MachineTestCase):
    def setUp(self):
        super().setUp()
        self.cut("a")
        self.machine.create_goal("g1", "Goal", now_iso=NOW)
        self.machine.link_task_to_goal("g1", "p", "a", now_iso=NOW)

    def test_legacy_database_without_the_control_table_is_allowed(self):
        legacy = sqlite3.connect(":memory:")
        self.addCleanup(legacy.close)
        legacy.execute("CREATE TABLE task_goals (project TEXT, task_id TEXT, goal_id TEXT)")
        legacy.execute("INSERT INTO task_goals VALUES ('p', 'a', 'g1')")
        control = goal_control_for_task(legacy, "p", "a")
        self.assertEqual((control.state, control.control_version), ("running", 0))
        self.assertIsNone(goal_stop_problem(legacy, "p", "a"))
        bare = sqlite3.connect(":memory:")
        self.addCleanup(bare.close)
        self.assertIsNone(goal_control_for_task(bare, "p", "a"))  # no task_goals: unlinked

    def test_locked_control_tables_fail_closed(self):
        # WAL mode: only an exclusive-locking-mode writer blocks readers ("database is locked"),
        # and it can take that lock only while no other connection has the database open.
        self.machine.close()
        holder = sqlite3.connect(self.db, timeout=0, isolation_level=None)
        reader = sqlite3.connect(self.db, timeout=0)
        self.addCleanup(reader.close)
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("UPDATE goals SET title = title")
        try:
            with self.assertRaises(GovernanceError) as raised:
                goal_control_for_task(reader, "p", "a")
            self.assertEqual(raised.exception.code, "goal_control_unreadable")
            self.assertEqual(goal_stop_problem(reader, "p", "a")[0], "goal_control_unreadable")
            with self.assertRaises(GovernanceError):
                cli._raise_if_goal_stopped(SimpleNamespace(connection=reader), SimpleNamespace(project="p", task_id="a"))
        finally:
            holder.execute("ROLLBACK")
            holder.close()

    def test_unreadable_control_table_refuses_the_claim_with_zero_launches(self):
        for error in (sqlite3.OperationalError("database is locked"), sqlite3.DatabaseError("disk I/O error")):
            with self.subTest(error=str(error)):
                claim = issue_launch_claim(self.machine.connection, project="p", task_id="a", attempt_id=1,
                                           contract_fingerprint="fp", role="worker", executor="claude")
                proxy = _LockedReads(self.machine.connection, "goal_execution_controls", error)
                launched = []
                with self.assertRaises(GovernanceError) as raised:
                    claim_authorized_launch(proxy, launch_id=claim.launch_id, role="worker", executor="claude",
                                            claimed_by="t")
                    launched.append(claim.launch_id)
                self.assertEqual(raised.exception.code, "goal_control_unreadable")
                self.assertEqual(launched, [])
                self.assertEqual(get_launch_claim(self.machine.connection, claim.launch_id).claim_status, "refused")


class R2B11ExecutionCountTests(MachineTestCase):
    def setUp(self):
        super().setUp()
        self.machine.create_goal("g1", "Goal", now_iso=NOW)

    def linked(self, task_id):
        self.cut(task_id)
        self.machine.link_task_to_goal("g1", "p", task_id, now_iso=NOW)

    def execution(self):
        self.machine.stop_goal("g1")
        view = self.machine.list_goals()[0].execution
        return (view["already_live"], view["uncertain"])

    def test_unhold_to_running_without_any_binding_is_uncertain(self):
        self.linked("t")
        self.machine.transition_task("p", "t", "held", source="hold:cli", reason="wait")
        self.machine.transition_task("p", "t", "running", source="unhold:cli", reason="go")
        self.assertEqual(self.execution(), (0, 1))

    def test_superseded_binding_without_an_active_live_binding_is_uncertain(self):
        self.linked("t")
        self.bind("t", "alpha", "w1:p1")
        self.cut("other")
        self.bind("other", "alpha", "w1:p1")  # takes the pane: t's binding is superseded
        self.assertEqual(self.machine.get_runtime_binding("p", "t", include_inactive=True)["status"], "superseded")
        self.assertEqual(self.machine.get_task("p", "t").state, "running")
        self.assertEqual(self.execution(), (0, 1))

    def test_confirmed_live_binding_wins_over_a_stale_claim_and_is_counted_once(self):
        self.linked("t")
        stale = issue_launch_claim(self.machine.connection, project="p", task_id="t", attempt_id=1,
                                   contract_fingerprint="fp", role="worker", executor="claude")
        claim_authorized_launch(self.machine.connection, launch_id=stale.launch_id, role="worker",
                                executor="claude", claimed_by="crashed")
        self.bind("t", "alpha", "w1:p1")
        self.assertEqual(self.execution(), (1, 0))


class R2B12StopDuringSyncTests(CliLaunchTestCase):
    def test_stop_committed_while_sync_probes_herdr_is_never_overwritten(self):
        def probe_while_stopping(*_a, **_k):
            with _other(self.db, self.state) as other:
                other.stop_goal("g1", actor="planner")
            return []

        with mock.patch("ocx.cli.list_herdr_agents", side_effect=probe_while_stopping):
            self.assertEqual(self.cli("sync", "--logs-dir", str(self.root / "logs"))[0], 0)
        state_goal = json.loads(self.state.read_text())["goals"][0]
        status_goal = self.json_cli("status")["goals"][0]
        server = mcp_server.PitloopMcpServer(db_path=self.db, state_path=self.state, config_path=self.config,
                                             skills_dir=self.root / "no-skills")
        mcp_goal = server._tool_status({"include_pool": False})["goals"][0]
        for goal in (state_goal, status_goal, mcp_goal):
            self.assertEqual(goal["execution"]["control"], "stopped")
        self.assertEqual(state_goal["execution"], status_goal["execution"])
        self.assertEqual(state_goal["execution"], mcp_goal["execution"])
        self.assertEqual((state_goal["execution"]["already_live"], state_goal["execution"]["uncertain"]), (1, 0))

    def test_status_never_serves_an_obsolete_cached_execution_view(self):
        with TaskStateMachine(self.db, self.state) as machine:
            machine.publish_state()
        cached = json.loads(self.state.read_text())
        with TaskStateMachine(self.db, None) as machine:  # a write that never published state.json
            machine.stop_goal("g1", publish=False)
        self.assertEqual(json.loads(self.state.read_text()), cached)
        status_goal = self.json_cli("status")["goals"][0]
        self.assertEqual(status_goal["execution"]["control"], "stopped")


class R2B14PoolSessionPropagationTests(CliLaunchTestCase):
    """B14: the real ExecutorPoolBackend, a recording Herdr runner serving alpha and beta."""

    SESSIONS = {"alpha": ("1-executor-sessions", "w1:p3"), "beta": ("2-executor-sessions", "w1:p3")}

    def test_selected_session_flows_from_the_pool_into_the_nested_binding(self):
        for selected in ("beta", "alpha"):
            with self.subTest(selected=selected):
                with TaskStateMachine(self.db, self.state) as machine:
                    machine.transition_task("sample", "b", "failed", source="exit", herdr_pane_id="",
                                            herdr_state="closed")
                    if machine.get_task("sample", "a").state != "queued":
                        machine.transition_task("sample", "a", "failed", source="exit", herdr_pane_id="",
                                                herdr_state="closed")
                sent: list = []
                handles: list = []

                def real_pool(**kwargs):
                    backend = ExecutorPoolBackend(
                        **{**kwargs, "session_filter": selected, "tab_substr": "executor-sessions"},
                        runner=_fake_herdr(self.SESSIONS, sent),
                    )
                    launch = backend.launch

                    def recording_launch(*args, **kw):
                        handle = launch(*args, **kw)
                        handles.append(handle)
                        return handle

                    backend.launch = recording_launch
                    return backend

                with mock.patch("ocx.cli.ExecutorPoolBackend", side_effect=real_pool):
                    code, _out, err = self.run_pool("a")
                self.assertEqual(code, 0, err)
                runs = [cmd for cmd in sent if cmd[3:5] == ["pane", "run"]]
                self.assertEqual(len(runs), 1)
                self.assertEqual(runs[0][:3], ["herdr", "--session", selected])
                shell_line = runs[0][-1]
                self.assertTrue(shell_line.startswith(f"HERDR_SESSION={selected} "), shell_line)
                self.assertEqual((handles[0].session, handles[0].pane_id), (selected, "w1:p3"))
                # Run the emitted nested command with exactly that environment (as the pane would).
                import shlex
                tokens = shlex.split(shell_line)
                env = dict(token.split("=", 1) for token in tokens if "=" in token.split("/")[0] and
                           not token.startswith("-"))
                argv = [token for token in tokens if token not in {f"{k}={v}" for k, v in env.items()}]
                self.assertEqual(env.get("HERDR_SESSION"), selected)
                with mock.patch.dict(os.environ, {**env, "HERDR_PANE_ID": "w1:p3"}):
                    code, _out, err = self.cli(*argv[1:][4:])
                self.assertEqual(code, 0, err)
                with TaskStateMachine(self.db, self.state) as machine:
                    binding = machine.get_runtime_binding("sample", "a", include_inactive=True)
                self.assertEqual((binding["herdr_session"], binding["pane_id"]), (selected, "w1:p3"))


class R2Note3IncompleteAgentMetadataTests(ReconcileTestCase):
    def runner(self, items):
        def run(cmd, **_kw):
            if cmd[1:3] == ["session", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="name status\nalpha running", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"result": {"agents": items}}), stderr="")
        return run

    def test_working_pane_with_incomplete_metadata_is_never_read_as_closed(self):
        self.cut("t")
        self.bind("t", "alpha", "w1:p3")
        observation = herdr_module.observe_herdr_sessions(runner=self.runner([{"pane_id": "w1:p3", "agent": "claude"}]))
        self.assertIn(("alpha", "w1:p3"), observation.live_pane_keys)
        self.assertEqual(observation.agents, ())
        self.reconcile(self.runner([{"pane_id": "w1:p3", "agent": "claude"}]))
        task = self.machine.get_task("p", "t")
        self.assertEqual((task.state, task.herdr_pane_id), ("running", "w1:p3"))
        self.assertEqual(self.binding("t")["runtime_health"], "live")

    def test_malformed_item_without_a_pane_makes_the_session_uncertain(self):
        self.cut("t")
        self.bind("t", "alpha", "w1:p3")
        items = [{"agent": "claude", "agent_status": "working"}, "garbage"]
        observation = herdr_module.observe_herdr_sessions(runner=self.runner(items))
        self.assertEqual(observation.session_health("alpha"), "failed")
        self.reconcile(self.runner(items))
        task = self.machine.get_task("p", "t")
        self.assertEqual((task.state, task.herdr_pane_id), ("running", "w1:p3"))
        self.assertEqual(self.binding("t")["runtime_health"], "unknown")

    def test_legacy_parser_filtering_is_unchanged(self):
        raw = json.dumps({"result": {"agents": [
            {"pane_id": "w1:p3", "agent": "claude"},
            {"pane_id": "w1:p4", "agent": "claude", "agent_status": "idle", "cwd": "/x"},
        ]}})
        self.assertEqual([a.pane_id for a in herdr_module.parse_herdr_agents(raw)], ["w1:p4"])



# =========================================================================== R3: Codex delta R2 (#196) blockers


class R3B01QueuedWorkerConflictTests(MachineTestCase):
    """B1: an unresolved worker claim blocks a second worker whatever the task state is."""

    def setUp(self):
        super().setUp()
        self.cut("a")
        self.machine.create_goal("g1", "Goal", now_iso=NOW)
        self.machine.link_task_to_goal("g1", "p", "a", now_iso=NOW)
        self.conn = self.machine.connection

    def issue(self):
        return issue_launch_claim(self.conn, project="p", task_id="a", attempt_id=1, contract_fingerprint="fp",
                                  role="worker", executor="claude", issued_task_state="queued")

    def claim(self, claim):
        return claim_authorized_launch(self.conn, launch_id=claim.launch_id, role="worker", executor="claude",
                                       claimed_by="t")

    def assertWorkerRefused(self, call):
        with self.assertRaises(GovernanceError) as raised:
            call()
        self.assertEqual(raised.exception.code, "worker_already_live", raised.exception)

    def test_confirmed_worker_on_a_queued_task_refuses_a_second_worker_after_stop_and_resume(self):
        from ocx.governance import confirm_launch_claim, refuse_launch_claim_if_goal_fenced

        first = self.claim(self.issue())
        confirm_launch_claim(self.conn, first.launch_id, actor="worker-1")
        self.machine.stop_goal("g1")
        self.machine.resume_goal("g1")
        self.assertEqual(self.machine.get_task("p", "a").state, "queued")  # running not written yet
        second = self.issue()
        self.assertWorkerRefused(lambda: self.claim(second))
        self.assertEqual(get_launch_claim(self.conn, second.launch_id).claim_status, "refused")
        self.assertEqual(list_launch_claim_events(self.conn, second.launch_id)[-1]["event_kind"], "refused")
        pool = self.issue()  # a pool parent's pending claim is refused before anything is typed
        self.assertWorkerRefused(lambda: refuse_launch_claim_if_goal_fenced(self.conn, pool.launch_id))
        live = get_launch_claim(self.conn, first.launch_id)
        self.assertEqual((live.claim_status, live.outcome), ("confirmed", None))

    def test_spent_direct_launch_on_a_queued_task_refuses_a_second_direct_launch(self):
        from ocx.governance import authorize_direct_launch

        def direct():
            return authorize_direct_launch(self.conn, project="p", task_id="a", attempt_id=1,
                                           contract_fingerprint="fp", role="worker", executor="claude",
                                           claimed_by="t", issued_task_state="queued")

        first = direct()
        self.assertEqual((first.claim_status, first.outcome), ("claimed", None))
        self.assertWorkerRefused(direct)
        live = get_launch_claim(self.conn, first.launch_id)
        self.assertEqual((live.claim_status, live.outcome), ("claimed", None))

    def test_interleaved_claims_on_a_queued_task_never_both_spawn(self):
        from ocx.governance import fence_claimed_launch, record_launch_outcome

        first, second = self.issue(), self.issue()
        self.claim(first)
        self.claim(second)  # both claimed before either spent its launch right or wrote running
        expected = {"role": "worker", "executor": "claude"}
        self.assertWorkerRefused(lambda: consume_launch_claim(self.conn, first.launch_id, expected=expected))
        self.assertWorkerRefused(lambda: fence_claimed_launch(self.conn, second.launch_id, expected=expected))
        record_launch_outcome(self.conn, first.launch_id, "refused", "worker_already_live", actor="t")
        consume_launch_claim(self.conn, second.launch_id, expected=expected)  # exactly one worker
        self.assertWorkerRefused(lambda: self.claim(self.issue()))


class _StopDuringSubprocessWait:
    """A Popen stand-in: `goal stop` commits while the blocking launch waits for the process."""

    observed: dict = {}

    def __init__(self, *args, **kwargs):
        self.pid, self.returncode = 5151, None

    def wait(self, timeout=None):
        db, state = _StopDuringSubprocessWait.observed["paths"]
        with _other(db, state) as other:
            other.stop_goal("g1", actor="planner")
            _StopDuringSubprocessWait.observed["state"] = other.get_task("sample", "a").state
            _StopDuringSubprocessWait.observed["claims"] = [
                (c.claim_status, c.outcome) for c in list_launch_claims(other.connection)]
            _StopDuringSubprocessWait.observed["execution"] = other.list_goals()[0].execution
        self.returncode = 0
        return 0


class R3B02BlockingSubprocessVisibilityTests(CliLaunchTestCase):
    """B2: a confirmed blocking subprocess worker is never invisible to stopped-goal counts."""

    def test_goal_stop_during_subprocess_wait_counts_the_confirmed_worker(self):
        from ocx.backends import SubprocessBackend

        _StopDuringSubprocessWait.observed = {"paths": (self.db, self.state)}
        with mock.patch("ocx.cli.SubprocessBackend", lambda *a, **k: SubprocessBackend(popen=_StopDuringSubprocessWait)):
            code, _out, err = self.cli("run", "a", "--backend", "subprocess", "--executor", "claude", "--wait",
                                       "--config-path", str(self.config))
        observed = _StopDuringSubprocessWait.observed
        self.assertIn("execution", observed, err)
        self.assertEqual(observed["state"], "running")  # recorded when the process started
        self.assertEqual(observed["claims"], [("confirmed", None)])
        execution = observed["execution"]
        self.assertEqual(execution["control"], "stopped")
        # b is live in work/w2:p2; a (no pane, confirmed, unresolved) is uncertain -- never 0/0.
        self.assertEqual((execution["already_live"], execution["uncertain"]), (1, 1))
        self.assertEqual(self.claims()[-1].outcome, "exited")
        self.assertNotEqual(self.task("a").state, "queued")

    def test_confirmed_unresolved_worker_of_a_queued_task_is_uncertain(self):
        from ocx.governance import confirm_launch_claim

        with TaskStateMachine(self.db, self.state) as machine:
            claim = issue_launch_claim(machine.connection, project="sample", task_id="a", attempt_id=1,
                                       contract_fingerprint="fp", role="worker", executor="claude")
            claim_authorized_launch(machine.connection, launch_id=claim.launch_id, role="worker",
                                    executor="claude", claimed_by="t")
            confirm_launch_claim(machine.connection, claim.launch_id, actor="t")
            machine.stop_goal("g1")
            self.assertEqual(machine.get_task("sample", "a").state, "queued")
            execution = machine.list_goals()[0].execution
        self.assertEqual((execution["already_live"], execution["uncertain"]), (1, 1))


class R3B03AutofixFallbackFenceTests(CliLaunchTestCase):
    """B3: a goal stop during the primary critic starts zero fallback critics."""

    def test_stop_during_the_primary_critic_starts_zero_secondary_critics(self):
        from ocx import autofix as autofix_module
        from ocx import critic as critic_module

        with TaskStateMachine(self.db, self.state) as machine:
            machine.connection.execute("UPDATE tasks SET executor = 'codex' WHERE task_id = 'a'")
            machine.connection.commit()
        invocations: list = []

        def recording_runner(cmd, **_kwargs):
            invocations.append(list(cmd))
            if len(invocations) == 1:
                with _other(self.db, self.state) as other:
                    other.stop_goal("g1", actor="planner")  # committed while the primary runs
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Error: model not found: opus")

        real_loop, real_review = autofix_module.run_autofix_loop, critic_module.run_critic_review

        def loop(machine, task, **kwargs):
            return real_loop(machine, task, verify_fn=_passing_verification, **kwargs)

        def review(task, *args, **kwargs):
            return real_review(task, *args, runner=recording_runner, **kwargs)

        with mock.patch("ocx.cli.run_autofix_loop", side_effect=loop), \
                mock.patch("ocx.cli.run_critic_review", side_effect=review), \
                mock.patch("ocx.critic.is_executable_available", return_value=True):
            code, out, err = self.cli("autofix", "a", "--project", "sample", "--config-path", str(self.config),
                                      "--json")
        self.assertEqual(len(invocations), 1, invocations)  # 1 primary, 0 secondary
        self.assertIn("claude", invocations[0][0])
        self.assertNotEqual(code, 0, out + err)
        reviewers = [c for c in self.claims() if c.role == "reviewer"]
        self.assertEqual([(c.executor, c.fallback_from is None, c.claim_status) for c in reviewers],
                         [("claude", True, "confirmed"), ("claude", False, "refused")])
        self.assertEqual(reviewers[0].outcome, "model_rejected")
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            refused = list_launch_claim_events(conn, reviewers[1].launch_id)
        self.assertEqual(refused[-1]["event_kind"], "refused")
        self.assertIn("goal_stopped", refused[-1]["reason"])


class R3B04BindingVersionRebindTests(ReconcileTestCase):
    """B4: every owning launch onto a pane starts a new binding version; hooks never do."""

    def version(self, task_id="t"):
        return self.machine.get_runtime_binding("p", task_id)["binding_version"]

    def test_sessionless_relaunch_from_needs_you_on_the_same_pane_rejects_the_stale_observation(self):
        self.cut("t")
        self.machine.transition_task("p", "t", "running", source="run:inplace", herdr_pane_id="w1:p3")
        self.assertEqual(self.version(), 1)
        captured = [c for c in self.machine.list_legacy_pane_candidates() if c["task_id"] == "t"][0]
        self.machine.transition_task("p", "t", "needs_you", source="claude_hook", reason="waiting for permission",
                                     origin_pane_id="w1:p3")
        self.machine.transition_task("p", "t", "running", source="run:inplace", herdr_pane_id="w1:p3", rebind=True)
        self.assertEqual(self.version(), 2)
        result = self.machine.apply_legacy_pane_observation(
            "p", "t", expected_attempt_id=captured["attempt_id"], expected_state=captured["state"],
            expected_pane_id=captured["pane_id"], expected_binding_version=captured["binding_version"],
            fail_reason="no live agent",
        )
        self.assertEqual((result.applied, result.reason), (False, "stale_binding_version"))
        task = self.machine.get_task("p", "t")
        self.assertEqual((task.state, task.herdr_pane_id), ("running", "w1:p3"))

    def test_default_rebind_covers_a_sessionless_launch_from_needs_you(self):
        self.cut("t")
        self.machine.transition_task("p", "t", "running", source="run:inplace", herdr_pane_id="w1:p3")
        self.machine.transition_task("p", "t", "needs_you", source="claude_hook", reason="waiting",
                                     origin_pane_id="w1:p3")
        self.machine.transition_task("p", "t", "running", source="run:inplace", herdr_pane_id="w1:p3")
        self.assertEqual(self.version(), 2)

    def test_explicit_running_to_running_rebind_on_the_same_pane_rejects_the_stale_closure(self):
        for session in ("alpha", ""):
            with self.subTest(session=session or "sessionless"):
                task_id = f"t-{session or 'legacy'}"
                self.cut(task_id)
                qualified = {"herdr_session": session} if session else {}
                self.machine.transition_task("p", task_id, "running", source="run:herdr", herdr_pane_id="w4:p4"
                                             if session else "w5:p5", **qualified)
                pane = "w4:p4" if session else "w5:p5"
                self.assertEqual(self.version(task_id), 1)
                self.machine.transition_task("p", task_id, "running", source="run:herdr", herdr_pane_id=pane,
                                             rebind=True, **qualified)
                self.assertEqual(self.version(task_id), 2)
                stale = self.machine.observe_runtime(
                    "p", task_id, expected_attempt_id=1, expected_binding_version=1, herdr_session=session,
                    pane_id=pane, observed_health="closed",
                )
                self.assertEqual((stale.applied, stale.reason), (False, "stale_binding_version"))
                self.assertEqual(self.machine.get_task("p", task_id).state, "running")

    def test_metadata_updates_and_hooks_keep_the_binding_version(self):
        self.cut("t")
        self.machine.transition_task("p", "t", "running", source="run:herdr", herdr_pane_id="w1:p3",
                                     herdr_session="alpha", rebind=True)
        self.machine.transition_task("p", "t", "running", source="tell", reason="message delivered",
                                     herdr_state="working")
        self.machine.transition_task("p", "t", "running", source="run:herdr", herdr_pane_id="w1:p3",
                                     herdr_session="alpha", herdr_agent="claude", rebind=False)
        self.machine.transition_task("p", "t", "needs_you", source="claude_hook", reason="waiting",
                                     origin_pane_id="w1:p3", origin_session="alpha", herdr_pane_id="w1:p3")
        self.machine.transition_task("p", "t", "running", source="claude_hook", reason="working",
                                     origin_pane_id="w1:p3", origin_session="alpha", herdr_pane_id="w1:p3")
        self.assertEqual(self.version(), 1)


class R3B05ConsistentRuntimeReadTests(CliLaunchTestCase):
    """B5: pane and binding are read in one statement; an unreadable binding fails closed."""

    def setUp(self):
        super().setUp()
        with TaskStateMachine(self.db, self.state) as machine:
            machine.transition_task("sample", "a", "running", source="run:herdr", herdr_pane_id="w1:p3",
                                    herdr_session="alpha", herdr_state="working")
        self.rebinds = 0

    def rebind(self):
        self.rebinds += 1
        with _other(self.db, self.state) as other:
            other.transition_task("sample", "a", "running", source="run:herdr", herdr_pane_id=f"w1:p{3 + self.rebinds}",
                                  herdr_session="beta", rebind=True, publish=False)
        return f"w1:p{3 + self.rebinds}"

    def test_task_directed_commands_never_target_a_torn_address(self):
        real_find = TaskStateMachine.find_task
        panes: list = []

        def find_then_rebind(machine, *args, **kwargs):
            task = real_find(machine, *args, **kwargs)
            panes.append(self.rebind())  # a concurrent rebind between the task read and the binding read
            return task

        with mock.patch.object(TaskStateMachine, "find_task", find_then_rebind):
            first_rebind = len(panes)
            pane, error = cli._resolve_task_pane(
                argparse.Namespace(db=self.db, state_out=self.state, task_id="a", project="sample"))
            self.assertEqual((pane, error), (panes[first_rebind], None))
        # `jump` targets the published snapshot, built from the same one-statement read (below).
        for argv, target in ((("tell", "a", "hello", "--project", "sample"), "send_agent_prompt"),
                             (("logs", "a", "--project", "sample"), "read_agent_output")):
            with self.subTest(command=argv[0]), \
                    mock.patch.object(TaskStateMachine, "find_task", find_then_rebind), \
                    mock.patch(f"ocx.cli.{target}", return_value=(True, "ok\n")) as called:
                first_rebind = len(panes)
                self.cli(*argv)
                called.assert_called_once()
                # The pane committed by the rebind that raced this command's own task read.
                self.assertEqual((called.call_args.args[0], called.call_args.kwargs.get("session")),
                                 (panes[first_rebind], "beta"))

    def test_managed_task_snapshots_never_pair_a_new_pane_with_the_old_session(self):
        from ocx import state_machine as state_machine_module

        real_rows = state_machine_module.task_runtime_rows
        rebound: list = []

        def rebind_then_joined_read(connection, *args, **kwargs):
            # Controlled interleaving: a second connection commits a rebind immediately before
            # each joined read, after the caller already decided to read.
            rebound.append(self.rebind())
            return real_rows(connection, *args, **kwargs)

        with TaskStateMachine(self.db, self.state) as machine, \
                mock.patch.object(state_machine_module, "task_runtime_rows", rebind_then_joined_read):
            snapshot = machine.managed_task_snapshots(now_iso=NOW)[("sample", "a")]
            snapshot_rebind = rebound[-1]
            records = {r["task_id"]: r for r in machine.managed_sync_records(now_iso=NOW)}
            record_rebind = rebound[-1]
            published = {t.task_id: t for t in machine.publish_state(now_iso=NOW).tasks}["a"]
            published_rebind = rebound[-1]
        self.assertTrue(rebound)  # the competing rebind really fired before every joined read
        self.assertEqual(len(rebound), 3)
        # Each read pairs the pane the competing rebind committed with that rebind's own session/version.
        self.assertEqual((snapshot.herdr_pane_id, snapshot.herdr_session, snapshot.binding_version),
                         (snapshot_rebind, "beta", 2))
        record = records["a"]
        self.assertEqual((record["managed_snapshot"].herdr_pane_id, record["herdr_binding_pane"],
                          record["herdr_session"], record["binding_version"]),
                         (record_rebind, record_rebind, "beta", 3))
        published_pair = (published.herdr_pane_id, published.herdr_session, published.binding_version)
        self.assertEqual(published_pair, (published_rebind, "beta", 4))
        with mock.patch("ocx.cli.focus_pane", return_value=(True, "focused")) as focus:
            self.assertEqual(self.cli("jump", "a")[0], 0)  # jump targets the consistent (pane, session)
        self.assertEqual((focus.call_args.args[0], focus.call_args.kwargs.get("session")), published_pair[:2])

    def test_unreadable_binding_table_fails_closed(self):
        locked = sqlite3.OperationalError("database is locked")

        def locked_machine(db, state):
            machine = TaskStateMachine(db, state)
            machine.connection = _LockedReads(machine.connection, "task_runtime_bindings", locked)
            return machine

        arguments = argparse.Namespace(db=self.db, state_out=self.root / "absent.json", task_id="a", project="sample")
        with mock.patch("ocx.cli._open_machine", side_effect=locked_machine):
            pane, session, error = cli._resolve_task_runtime_address(arguments)
            with mock.patch("ocx.cli.send_agent_prompt") as tell:
                code, _out, _err = self.cli("tell", "a", "hello", "--project", "sample")
        self.assertEqual((pane, session), (None, None))
        self.assertIn("unreadable", error)
        self.assertEqual(code, 1)
        tell.assert_not_called()  # never a bare pane-ID message
        machine = locked_machine(self.db, self.state)
        self.addCleanup(machine.close)
        with self.assertRaises(sqlite3.OperationalError):
            machine.managed_task_snapshots(now_iso=NOW)


class R3B05CleanConsistentReadTests(unittest.TestCase):
    def test_clean_never_releases_a_torn_bare_pane(self):
        from ocx.config import save_config
        from ocx.schema import OcxConfig

        def git(repo, *a):
            return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()

        _clean_herdr_env(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "demo"
            repo.mkdir()
            for args in (("init", "-b", "main"), ("config", "user.email", "t@example.invalid"),
                         ("config", "user.name", "T")):
                git(repo, *args)
            (repo / "README.md").write_text("x\n", encoding="utf-8")
            git(repo, "add", "README.md")
            git(repo, "commit", "-m", "init")
            db, state = root / "ocx.db", root / "state.json"
            base = ["--db", str(db), "--state-out", str(state)]
            cfg_path = root / "config.json"
            save_config(OcxConfig(), cfg_path)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                    mock.patch.dict(os.environ, {"OCX_DISABLE_AUTO_SYNC": "1"}):
                self.assertEqual(cli.main([*base, "cut", "pkt-1", "--repo", str(repo), "--goal", "g",
                                           "--acceptance", "true", "--json"]), 0)
            with TaskStateMachine(db, state) as machine:
                machine.transition_task("demo", "pkt-1", "running", source="run:pool", herdr_pane_id="w1:p2",
                                        herdr_session="alpha", herdr_state="working")
                machine.transition_task("demo", "pkt-1", "ready_to_merge", source="test")
            real_find = TaskStateMachine.find_task
            fired: list = []

            def find_then_rebind(machine, *args, **kwargs):
                task = real_find(machine, *args, **kwargs)
                if not fired:
                    fired.append(True)
                    with _other(db, state) as other:
                        other.transition_task("demo", "pkt-1", "ready_to_merge", source="test",
                                              herdr_pane_id="w1:p9", herdr_session="beta", publish=False)
                return task

            out = io.StringIO()
            with mock.patch.dict(os.environ, {"OCX_DISABLE_AUTO_SYNC": "1"}), \
                    mock.patch.object(TaskStateMachine, "find_task", find_then_rebind), \
                    mock.patch("ocx.cli.release_executor_pool_pane", return_value={"released": True}) as release, \
                    redirect_stdout(out), redirect_stderr(io.StringIO()):
                cli.main([*base, "clean", "pkt-1", "--json", "--config-path", str(cfg_path)])
            self.assertTrue(fired)
            for call in release.call_args_list:  # never the old pane without its session
                self.assertEqual((call.args[0], call.kwargs.get("session")), ("w1:p9", "beta"))


class R3B06InactiveBindingMatchTests(MachineTestCase):
    """B6: a closed qualified record never claims or reserves another session's agent."""

    SHARED = "/work/p/.claude/worktrees/owner"

    def test_ordinary_closed_record_never_steals_the_shared_worktree_agent(self):
        snapshot = reconcile_state(
            [_record("a", self.SHARED, herdr_session="alpha", herdr_binding_pane="w1:p3",
                     herdr_binding_status="closed", runtime_health="closed")],
            [_agent("w1:p3", self.SHARED, "beta")], now_iso=NOW, path_exists=lambda _path: True,
        )
        tasks = {(t.project, t.task_id): t for t in snapshot.tasks}
        self.assertEqual((tasks[("p", "a")].herdr_pane_id, tasks[("p", "a")].herdr_agent), (None, None))
        self.assertEqual(tasks[("p", "owner")].herdr_pane_id, "w1:p3")  # its live owner is never suppressed

    def test_managed_closed_record_never_reserves_the_shared_worktree_agent(self):
        self.machine.create_task(_contract("a", worktree=self.SHARED), now_iso=NOW)
        self.bind("a", "alpha", "w1:p3")
        closed = self.machine.observe_runtime("p", "a", expected_attempt_id=1, expected_binding_version=1,
                                              herdr_session="alpha", pane_id="w1:p3", observed_health="closed")
        self.assertTrue(closed.applied)
        snapshot = reconcile_state(
            [], [_agent("w1:p3", self.SHARED, "beta")], now_iso=NOW, path_exists=lambda _path: True,
            managed_records=self.machine.managed_sync_records(now_iso=NOW),
        )
        tasks = {(t.project, t.task_id): t for t in snapshot.tasks}
        a = tasks[("p", "a")]
        self.assertEqual((a.state, a.herdr_pane_id, a.herdr_session, a.runtime_health),
                         ("failed", None, "alpha", "closed"))
        owner = tasks[("p", "owner")]
        self.assertEqual((owner.herdr_pane_id, owner.herdr_agent, owner.state), ("w1:p3", "claude", "running"))


class R3B07UnboundManagedLiveAgentTests(MachineTestCase):
    """B7: an unbound managed task keeps live Herdr evidence (blocked -> needs_you)."""

    WORKTREE = "/work/p/.claude/worktrees/u"

    def setUp(self):
        super().setUp()
        self.machine.create_task(_contract("u", worktree=self.WORKTREE), now_iso=NOW)
        self.machine.transition_task("p", "u", "running", source="run:subprocess")
        self.assertIsNone(self.machine.get_runtime_binding("p", "u", include_inactive=True))
        self.agent = HerdrAgent(pane_id="w3:p1", agent="claude", agent_status="blocked", cwd=self.WORKTREE,
                                session="work")

    def assert_blocked_agent_surfaces(self, task):
        self.assertEqual((task["state"], task["herdr_pane_id"], task["herdr_agent"], task["herdr_state"]),
                         ("needs_you", "w3:p1", "claude", "blocked"))
        self.assertEqual(task.get("herdr_session"), "work")

    def test_reconcile_state_surfaces_the_blocked_agent(self):
        snapshot = reconcile_state([], [self.agent], now_iso=NOW, path_exists=lambda _path: True,
                                   managed_records=self.machine.managed_sync_records(now_iso=NOW))
        tasks = {t.task_id: t.to_dict() for t in snapshot.tasks}
        self.assert_blocked_agent_surfaces(tasks["u"])
        self.assertEqual(snapshot.counts["needs_you"], 1)

    def test_sync_surfaces_the_blocked_agent_with_zero_telemetry(self):
        logs = self.root / "logs"
        logs.mkdir()
        arguments = argparse.Namespace(db=self.db, logs_dir=logs, state_out=self.root / "sync.json", json=False)
        with mock.patch("ocx.cli.list_herdr_agents", return_value=[self.agent]), \
                mock.patch("ocx.cli.sync_token_logs", return_value=None):
            synced = cli._sync(arguments, emit=False)
        self.assert_blocked_agent_surfaces({t["task_id"]: t for t in synced["tasks"]}["u"])



# =========================================================================== delta R4 (Codex review 197)


class _FakeDetachedHerdr:
    """A direct Herdr backend: the worker starts detached in alpha/w1:p3 (no exit code)."""

    name = "herdr"
    launches: list = []

    def __init__(self, *args, **kwargs):
        pass

    def is_available(self):
        return True

    def launch(self, plan, *, task_id, wait=False, on_launch=None):
        _FakeDetachedHerdr.launches.append(task_id)
        if on_launch is not None:
            on_launch(None)
        return BackendHandle(backend="herdr", pane_id="w1:p3", session="alpha")


class R4B01DetachedWorkerClosureTests(CliLaunchTestCase):
    """B1: a proven pane closure settles the detached worker's confirmed claim atomically."""

    def setUp(self):
        super().setUp()
        _FakeDetachedHerdr.launches = []
        patcher = mock.patch("ocx.cli.HerdrBackend", _FakeDetachedHerdr)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_herdr(self):
        return self.cli("run", "a", "--backend", "herdr", "--executor", "claude", "--config-path", str(self.config))

    def close_pane(self):
        with TaskStateMachine(self.db, self.state) as machine:
            binding = machine.get_runtime_binding("sample", "a")
            return machine.observe_runtime(
                "sample", "a", expected_attempt_id=1, expected_binding_version=int(binding["binding_version"]),
                herdr_session="alpha", pane_id="w1:p3", observed_health="closed")

    def test_closure_settles_the_claim_and_stop_resume_allows_a_fresh_worker(self):
        code, _out, err = self.run_herdr()
        self.assertEqual(code, 0, err)
        [first] = self.claims()
        self.assertEqual((first.claim_status, first.outcome), ("confirmed", None))
        self.assertEqual(self.task("a").herdr_pane_id, "w1:p3")
        self.assertTrue(self.close_pane().applied)
        # (a) the confirmed claim is settled by the closure itself.
        settled = [c for c in self.claims() if c.launch_id == first.launch_id][0]
        self.assertEqual((settled.claim_status, settled.outcome), ("confirmed", "closed"))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(list_launch_claim_events(conn, first.launch_id)[-1]["event_kind"], "outcome")
        self.assertEqual(self.task("a").state, "failed")
        # (b) the stopped-goal view never counts the dead worker as uncertain.
        stopped = self.json_cli("goal", "stop", "g1")
        with TaskStateMachine(self.db, self.state) as machine:
            execution = machine.list_goals()[0].execution
        self.assertEqual((execution["already_live"], execution["uncertain"]), (1, 0), stopped)  # b live in w2:p2
        # (c) after stop -> resume, a fresh worker launch succeeds.
        self.json_cli("goal", "resume", "g1")
        code, _out, err = self.run_herdr()
        self.assertEqual(code, 0, err)
        self.assertNotIn("worker_already_live", err)
        self.assertEqual(_FakeDetachedHerdr.launches, ["a", "a"])
        self.assertEqual(self.task("a").state, "running")


class R4B01ClaimSettlementTests(MachineTestCase):
    """B1 (machine level): atomic settlement, legacy fallback, and unknown outcomes kept uncertain."""

    def setUp(self):
        super().setUp()
        self.machine.create_goal("g1", "Goal", now_iso=NOW)
        self.conn = self.machine.connection

    def linked(self, task_id):
        self.cut(task_id)
        self.machine.link_task_to_goal("g1", "p", task_id, now_iso=NOW)

    def direct(self, task_id):
        from ocx.governance import authorize_direct_launch

        return authorize_direct_launch(self.conn, project="p", task_id=task_id, attempt_id=1,
                                       contract_fingerprint="fp", role="worker", executor="claude",
                                       claimed_by="t", issued_task_state=self.machine.get_task("p", task_id).state)

    def confirmed_bound(self, task_id, pane):
        from ocx.governance import confirm_launch_claim

        claim = self.direct(task_id)
        confirm_launch_claim(self.conn, claim.launch_id, actor="t")
        self.bind(task_id, "alpha", pane)  # legacy/test setup: no launch_id on the binding
        return claim

    def close(self, task_id, pane):
        return self.machine.observe_runtime("p", task_id, expected_attempt_id=1, expected_binding_version=1,
                                            herdr_session="alpha", pane_id=pane, observed_health="closed")

    def execution(self):
        self.machine.stop_goal("g1")
        view = self.machine.list_goals()[0].execution
        self.machine.resume_goal("g1")
        return (view["already_live"], view["uncertain"])

    def assertWorkerRefused(self, task_id):
        with self.assertRaises(GovernanceError) as raised:
            self.direct(task_id)
        self.assertEqual(raised.exception.code, "worker_already_live", raised.exception)

    def test_legacy_binding_closure_settles_the_unique_confirmed_claim_and_allows_a_retry(self):
        self.linked("a")
        claim = self.confirmed_bound("a", "w1:p3")
        self.assertEqual(self.execution(), (1, 0))
        self.assertTrue(self.close("a", "w1:p3").applied)
        settled = get_launch_claim(self.conn, claim.launch_id)
        self.assertEqual((settled.claim_status, settled.outcome), ("confirmed", "closed"))
        self.assertEqual(self.machine.get_task("p", "a").state, "failed")
        self.assertEqual(self.execution(), (0, 0))
        self.assertEqual(self.direct("a").claim_status, "claimed")  # a fresh worker is admitted

    def test_settlement_and_closure_commit_together_or_not_at_all(self):
        self.linked("a")
        claim = self.confirmed_bound("a", "w1:p3")
        with mock.patch("ocx.governance._settle_claim_row", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError):
                self.close("a", "w1:p3")
        self.assertEqual(self.machine.get_runtime_binding("p", "a")["status"], "active")
        self.assertEqual(self.machine.get_task("p", "a").state, "running")
        self.assertIsNone(get_launch_claim(self.conn, claim.launch_id).outcome)

    def test_unknown_outcomes_stay_uncertain_and_keep_blocking(self):
        from ocx.governance import confirm_launch_claim

        self.linked("crashed")  # claimed, never confirmed or bound (crash after claim)
        crashed = self.direct("crashed")
        self.linked("unverified")  # confirmed, no verified closure (no binding at all)
        unverified = self.direct("unverified")
        confirm_launch_claim(self.conn, unverified.launch_id, actor="t")
        self.assertEqual(self.execution(), (0, 2))
        for task_id in ("crashed", "unverified"):
            self.assertWorkerRefused(task_id)
        self.assertEqual((get_launch_claim(self.conn, crashed.launch_id).claim_status,
                          get_launch_claim(self.conn, crashed.launch_id).outcome), ("claimed", None))
        self.assertIsNone(get_launch_claim(self.conn, unverified.launch_id).outcome)

    def test_ambiguous_legacy_claims_are_never_guessed(self):
        self.linked("a")
        first = self.confirmed_bound("a", "w1:p3")
        extra = issue_launch_claim(self.conn, project="p", task_id="a", attempt_id=1, contract_fingerprint="fp",
                                   role="worker", executor="claude")
        with self.conn:  # a second unresolved confirmed worker claim (forced; never via the fences)
            self.conn.execute("UPDATE launch_claims SET claim_status = 'confirmed' WHERE launch_id = ?",
                              (extra.launch_id,))
        self.assertTrue(self.close("a", "w1:p3").applied)
        self.assertIsNone(get_launch_claim(self.conn, first.launch_id).outcome)
        self.assertIsNone(get_launch_claim(self.conn, extra.launch_id).outcome)
        self.assertWorkerRefused("a")


class _FailingBlockingSubprocess:
    """A blocking subprocess backend: the process starts (on_launch), then the wait fails."""

    name = "subprocess"

    def __init__(self, *args, **kwargs):
        pass

    def is_available(self):
        return True

    def launch(self, plan, *, task_id, wait=False, on_launch=None):
        if on_launch is not None:
            on_launch(5151)
        raise RuntimeError("wait failed")


class R4B02BlockingRecoveryFenceTests(CliLaunchTestCase):
    """B2: a failing blocking launch settles its claim and fails its task in ONE fenced write."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch("ocx.cli.SubprocessBackend", _FailingBlockingSubprocess)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.real_transition = TaskStateMachine.transition_task
        self.seen: dict = {}

    def run_blocking(self, before_recovery):
        test = self

        def transition(machine, project, task_id, to_state, **kwargs):
            if to_state == "failed" and str(kwargs.get("source", "")).startswith("exit:") and "fired" not in test.seen:
                test.seen["fired"] = True
                before_recovery()
            return test.real_transition(machine, project, task_id, to_state, **kwargs)

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(TaskStateMachine, "transition_task", transition), \
                redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(RuntimeError):
            cli.main(["--db", str(self.db), "--state-out", str(self.state), "run", "a", "--backend", "subprocess",
                      "--executor", "claude", "--wait", "--config-path", str(self.config)])
        err = stderr.getvalue()
        self.assertTrue(self.seen.get("fired"), err)
        return 1, err

    def old_claim(self):
        return [c for c in self.claims() if c.claimed_by == "cli:run:subprocess"][0]

    def test_interleaved_governed_herdr_replacement_never_starts_while_recovery_is_pending(self):
        from ocx.governance import authorize_direct_launch, confirm_launch_claim

        def replacement():
            # Codex's interleaving: a confirmed Herdr replacement launch between the failure and recovery.
            with _other(self.db, self.state) as other:
                try:
                    claim = authorize_direct_launch(
                        other.connection, project="sample", task_id="a", attempt_id=1, contract_fingerprint="fp",
                        role="worker", executor="claude", claimed_by="replacement", issued_task_state="running")
                except GovernanceError as error:
                    self.seen["replacement"] = error.code
                    return
                confirm_launch_claim(other.connection, claim.launch_id, actor="replacement")
                other.transition_task("sample", "a", "running", source="run:herdr", herdr_pane_id="w1:p5",
                                      herdr_session="alpha", herdr_state="working", rebind=True, publish=False)
                self.seen["replacement"] = claim.launch_id

        code, err = self.run_blocking(replacement)
        self.assertEqual(code, 1)
        replaced = self.seen["replacement"]
        a = self.task("a")
        if replaced != "worker_already_live":
            # Whatever happened, the old recovery must never fail the replacement or its binding.
            self.assertEqual((a.state, a.herdr_pane_id), ("running", "w1:p5"), err)
        # The old claim is still unresolved while recovery runs: the replacement is refused.
        self.assertEqual(replaced, "worker_already_live")
        self.assertEqual((a.state, self.old_claim().outcome), ("failed", "error"))

    def test_forced_replacement_owner_is_never_failed_and_only_the_old_claim_settles(self):
        def forced_replacement():
            with _other(self.db, self.state) as other:
                rogue = issue_launch_claim(other.connection, project="sample", task_id="a", attempt_id=1,
                                           contract_fingerprint="fp", role="worker", executor="claude")
                with other.connection:
                    other.connection.execute("UPDATE launch_claims SET claim_status = 'confirmed', claimed_by = "
                                             "'replacement' WHERE launch_id = ?", (rogue.launch_id,))
                other.transition_task("sample", "a", "running", source="run:herdr", herdr_pane_id="w1:p5",
                                      herdr_session="alpha", herdr_state="working", rebind=True, publish=False)
                self.seen["binding"] = other.get_runtime_binding("sample", "a")

        code, err = self.run_blocking(forced_replacement)
        self.assertEqual(code, 1)
        a = self.task("a")
        self.assertEqual((a.state, a.herdr_pane_id), ("running", "w1:p5"), err)
        with TaskStateMachine(self.db, self.state) as machine:
            binding = machine.get_runtime_binding("sample", "a")
        self.assertEqual(binding, self.seen["binding"])  # the replacement's binding is untouched
        self.assertEqual(binding["status"], "active")
        self.assertEqual(self.old_claim().outcome, "error")
        replacement = [c for c in self.claims() if c.claimed_by == "replacement"][0]
        self.assertEqual((replacement.claim_status, replacement.outcome), ("confirmed", None))

    def test_normal_recovery_settles_the_claim_and_fails_the_task_in_one_transaction(self):
        def observe():
            with _other(self.db, self.state) as other:
                self.seen["before"] = (other.get_task("sample", "a").state,
                                       get_launch_claim(other.connection, self.old_claim().launch_id).outcome)

        code, _err = self.run_blocking(observe)
        self.assertEqual(code, 1)
        # Immediately before the recovery write, neither the claim outcome nor the failure is committed...
        self.assertEqual(self.seen["before"], ("running", None))
        # ...and afterwards both are, with the claim settled inside the task's failure transaction.
        self.assertEqual((self.task("a").state, self.old_claim().outcome), ("failed", "error"))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(list_launch_claim_events(conn, self.old_claim().launch_id)[-1]["event_kind"], "outcome")


class R4B03RetainedPaneReopenTests(MachineTestCase):
    """B3: reopening an archived task onto its retained pane starts a new binding version."""

    def test_reopen_with_session_only_renews_the_retained_pane_binding(self):
        self.cut("t")
        self.bind("t", "alpha", "w1:p3")
        self.assertEqual(self.machine.get_runtime_binding("p", "t")["binding_version"], 1)
        self.machine.transition_task("p", "t", "archived", source="test", reason="archived early")
        self.assertEqual(self.machine.get_task("p", "t").herdr_pane_id, "w1:p3")  # the pane is retained
        self.machine.reopen_task("p", "t", to_state="running", herdr_session="alpha")
        binding = self.machine.get_runtime_binding("p", "t")
        self.assertEqual((binding["herdr_session"], binding["pane_id"], binding["binding_version"]),
                         ("alpha", "w1:p3", 2))
        stale = self.machine.observe_runtime("p", "t", expected_attempt_id=1, expected_binding_version=1,
                                             herdr_session="alpha", pane_id="w1:p3", observed_health="closed")
        self.assertEqual((stale.applied, stale.reason), (False, "stale_binding_version"))
        self.assertEqual(self.machine.get_task("p", "t").state, "running")

    def test_reopen_without_session_also_renews_the_retained_pane_binding(self):
        self.cut("t")
        self.bind("t", "alpha", "w1:p3")
        self.machine.transition_task("p", "t", "archived", source="test", reason="archived early")
        self.machine.reopen_task("p", "t", to_state="running")
        binding = self.machine.get_runtime_binding("p", "t")
        self.assertEqual((binding["herdr_session"], binding["binding_version"]), ("alpha", 2))


class R4B04StaleSnapshotTargetTests(CliLaunchTestCase):
    """B4: a stale state.json never targets a pane SQLite has reassigned."""

    def setUp(self):
        super().setUp()
        with TaskStateMachine(self.db, self.state) as machine:
            machine.transition_task("sample", "a", "running", source="run:herdr", herdr_pane_id="w1:p3",
                                    herdr_session="alpha", herdr_state="working")
        self.assertEqual({t["task_id"]: t.get("herdr_pane_id") for t in json.loads(self.state.read_text())["tasks"]},
                         {"a": "w1:p3", "b": "w2:p2"})

    def transfer(self):
        # Task b takes alpha/w1:p3 from a; state.json is NOT republished (still shows a on w1:p3).
        with _other(self.db, self.state) as other:
            other.transition_task("sample", "b", "running", source="run:herdr", herdr_pane_id="w1:p3",
                                  herdr_session="alpha", rebind=True, publish=False)

    def test_transfer_between_find_task_and_the_joined_read_targets_no_pane(self):
        real_find = TaskStateMachine.find_task
        fired: list = []

        def find_then_transfer(machine, *args, **kwargs):
            task = real_find(machine, *args, **kwargs)
            if not fired:
                fired.append(True)
                self.transfer()
            return task

        with mock.patch.object(TaskStateMachine, "find_task", find_then_transfer):
            pane, session, error = cli._resolve_task_runtime_address(
                argparse.Namespace(db=self.db, state_out=self.state, task_id="a", project="sample"))
        self.assertTrue(fired)
        self.assertEqual((pane, session), (None, None))
        self.assertIn("lost its Herdr pane", error)
        for argv, target in ((("tell", "a", "hello", "--project", "sample"), "send_agent_prompt"),
                             (("logs", "a", "--project", "sample"), "read_agent_output"),
                             (("jump", "a"), "focus_pane")):
            with self.subTest(command=argv[0]), mock.patch(f"ocx.cli.{target}", return_value=(True, "ok\n")) as called:
                code, _out, err = self.cli(*argv)
                self.assertEqual(code, 1, err)
                called.assert_not_called()  # never b's pane

    def test_unbound_task_never_targets_a_snapshot_pane_another_task_owns(self):
        with TaskStateMachine(self.db, self.state) as machine:
            machine.create_task(build_contract(
                task_id="u", project="sample", repo_root=self.repo, worktree=self.repo / "u", goal="g",
                base_ref="main", tier=2, allowed_paths=("module.py",), acceptance_cmd="true", executor="claude"))
            machine.publish_state()
        state = json.loads(self.state.read_text())
        [stale] = [t for t in state["tasks"] if t["task_id"] == "u"]
        stale.update(herdr_pane_id="w2:p2", herdr_session="work")
        self.state.write_text(json.dumps(state))  # a stale overlay naming b's pane for u
        pane, session, error = cli._resolve_task_runtime_address(
            argparse.Namespace(db=self.db, state_out=self.state, task_id="u", project="sample"))
        self.assertEqual((pane, session), (None, None))
        self.assertIn("now belongs to sample/b", error)
        stale.update(herdr_pane_id="w7:p7")  # a pane no task owns: the live overlay stands
        self.state.write_text(json.dumps(state))
        pane, session, error = cli._resolve_task_runtime_address(
            argparse.Namespace(db=self.db, state_out=self.state, task_id="u", project="sample"))
        self.assertEqual((pane, session, error), ("w7:p7", "work", None))


class R4B05SyncOwnershipTests(MachineTestCase):
    """B5: sync matching uses raw binding ownership, never the stripped public snapshot fields."""

    SHARED = "/work/p/.claude/worktrees/owner"
    LEGACY = "/work/p/.claude/worktrees/leg"

    def sync(self, agents):
        logs = self.root / "logs"
        logs.mkdir(exist_ok=True)
        arguments = argparse.Namespace(db=self.db, logs_dir=logs, state_out=self.root / "sync.json", json=False)
        with mock.patch("ocx.cli.list_herdr_agents", return_value=list(agents)), \
                mock.patch("ocx.cli.sync_token_logs", return_value=None):
            synced = cli._sync(arguments, emit=False)
        return {(t["project"], t["task_id"]): t for t in synced["tasks"]}

    def reconcile(self, agents):
        snapshot = reconcile_state([], agents, now_iso=NOW, path_exists=lambda _path: True,
                                   managed_records=self.machine.managed_sync_records(now_iso=NOW))
        return {(t.project, t.task_id): t.to_dict() for t in snapshot.tasks}

    def test_superseded_task_never_acquires_a_live_only_agent_through_its_former_worktree(self):
        self.machine.create_task(_contract("a", worktree=self.SHARED), now_iso=NOW)
        self.bind("a", "alpha", "w1:p3")
        self.cut("other")
        self.bind("other", "alpha", "w1:p3")  # takes the pane: a's binding is superseded
        self.assertEqual(self.machine.get_runtime_binding("p", "a", include_inactive=True)["status"], "superseded")
        blocked = _agent("w2:p9", self.SHARED, "beta", status="blocked")
        for tasks in (self.reconcile([blocked]), self.sync([blocked])):
            a = tasks[("p", "a")]
            self.assertEqual((a.get("herdr_pane_id"), a.get("herdr_agent"), a["state"]), (None, None, "running"))
            owner = tasks[("p", "owner")]  # the live-only owner is never suppressed
            self.assertEqual((owner["herdr_pane_id"], owner["state"]), ("w2:p9", "needs_you"))

    def test_sessionless_active_binding_matches_only_its_exact_pane(self):
        self.machine.create_task(_contract("leg", worktree=self.LEGACY), now_iso=NOW)
        self.machine.transition_task("p", "leg", "running", source="run:herdr", herdr_pane_id="w2:p3",
                                     herdr_state="working")
        binding = self.machine.get_runtime_binding("p", "leg")
        self.assertEqual((binding["herdr_session"], binding["pane_id"], binding["status"]), ("", "w2:p3", "active"))
        unrelated = HerdrAgent(pane_id="w9:p5", agent="codex", agent_status="blocked", cwd=self.LEGACY, session="")
        for tasks in (self.reconcile([unrelated]), self.sync([unrelated])):
            leg = tasks[("p", "leg")]
            self.assertEqual((leg["herdr_pane_id"], leg["state"]), ("w2:p3", "running"))
            self.assertNotEqual(leg.get("herdr_agent"), "codex")
        exact = HerdrAgent(pane_id="w2:p3", agent="claude", agent_status="working", cwd=self.LEGACY, session="")
        leg = self.reconcile([unrelated, exact])[("p", "leg")]
        self.assertEqual((leg["herdr_pane_id"], leg["herdr_agent"]), ("w2:p3", "claude"))


class R4B06FailedBeforeBlockedTests(MachineTestCase):
    """B6: a blocked agent never overrides a failed managed task (legacy `failed_before_blocked`)."""

    WORKTREE = "/work/p/.claude/worktrees/f"

    def setUp(self):
        super().setUp()
        self.machine.create_task(_contract("f", worktree=self.WORKTREE), now_iso=NOW)
        self.machine.transition_task("p", "f", "running", source="run:subprocess")
        self.machine.transition_task("p", "f", "failed", source="exit:subprocess", reason="worker exited with code 7")
        self.agent = HerdrAgent(pane_id="w3:p1", agent="claude", agent_status="blocked", cwd=self.WORKTREE,
                                session="work")
        self.published = {t.task_id: t for t in self.machine.publish_state(now_iso=NOW).tasks}["f"]
        self.assertEqual(self.published.state, "failed")

    def assert_failure_kept(self, task):
        self.assertEqual((task["state"], task["summary"]), ("failed", self.published.summary))

    def test_reconcile_state_keeps_the_failure_and_its_summary(self):
        snapshot = reconcile_state([], [self.agent], now_iso=NOW, path_exists=lambda _path: True,
                                   managed_records=self.machine.managed_sync_records(now_iso=NOW))
        self.assert_failure_kept({t.task_id: t.to_dict() for t in snapshot.tasks}["f"])
        self.assertEqual((snapshot.counts["failed"], snapshot.counts["needs_you"]), (1, 0))
        legacy = reconcile_state([_record("f", self.WORKTREE, latest_dispatch_event="exit",
                                          latest_dispatch_exit_code=7)],
                                 [self.agent], now_iso=NOW, path_exists=lambda _path: True)
        self.assertEqual(legacy.tasks[0].state, "failed")  # the legacy precedence the overlay matches

    def test_sync_keeps_the_failure_and_its_summary(self):
        logs = self.root / "logs"
        logs.mkdir()
        arguments = argparse.Namespace(db=self.db, logs_dir=logs, state_out=self.root / "sync.json", json=False)
        with mock.patch("ocx.cli.list_herdr_agents", return_value=[self.agent]), \
                mock.patch("ocx.cli.sync_token_logs", return_value=None):
            synced = cli._sync(arguments, emit=False)
        self.assert_failure_kept({t["task_id"]: t for t in synced["tasks"]}["f"])

    def test_running_task_still_surfaces_the_blocked_agent(self):
        self.machine.create_task(_contract("r", worktree="/work/p/.claude/worktrees/r"), now_iso=NOW)
        self.machine.transition_task("p", "r", "running", source="run:subprocess")
        agent = HerdrAgent(pane_id="w3:p2", agent="claude", agent_status="blocked",
                           cwd="/work/p/.claude/worktrees/r", session="work")
        snapshot = reconcile_state([], [agent], now_iso=NOW, path_exists=lambda _path: True,
                                   managed_records=self.machine.managed_sync_records(now_iso=NOW))
        self.assertEqual({t.task_id: t.state for t in snapshot.tasks}["r"], "needs_you")

if __name__ == "__main__":
    unittest.main()
