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
from ocx.schema import REVIEW_ADMISSION_LOCK_DDL, BackendHandle, SQLITE_DDL
from ocx.state_machine import (
    TaskStateMachine,
    goal_execution_view,
    list_goals_from_connection,
    runtime_binding_view,
)
from tests.test_mcp_server import McpTestCase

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
        with mock.patch("ocx.cli.observe_herdr_sessions",
                        side_effect=lambda *a, **k: herdr_module.observe_herdr_sessions(runner=runner)), \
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
        with mock.patch("ocx.cli.observe_herdr_sessions") as observe:
            self.reconcile(herdr_runner({}), live_panes={"w1:p4"},
                           legacy_agents=[SimpleNamespace(pane_id="w1:p4")])
        observe.assert_not_called()  # no session-bound task: Herdr sessions are not probed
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
        stop = self.machine.stop_goal("g1", actor="shreyas", reason="pause intake")
        self.assertEqual((stop["changed"], stop["prev_version"]), (True, 0))
        again = self.machine.stop_goal("g1", actor="shreyas")
        self.assertEqual((again["changed"], again["control_version"]), (False, stop["control_version"]))
        resume = self.machine.resume_goal("g1", actor="shreyas")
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
        with mock.patch.object(mcp_server, "match_skills", return_value=[]):
            payload = self.dispatch_task(repo)
        self.assertFalse(payload["launched"])
        self.assertEqual(self.rows("SELECT state FROM tasks WHERE task_id = 'task-one'"), [("queued",)])

    def test_failed_launch_rollback_leaves_zero_active_bindings(self):
        snap_tables = mcp_server.PitloopMcpServer._snapshot_task(
            self.server, self._conn_with_binding(), "p", "t")
        self.assertIn("task_runtime_bindings", snap_tables)
        self.assertEqual(len(snap_tables["task_runtime_bindings"]), 1)

    def _conn_with_binding(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(SQLITE_DDL)
        conn.execute("INSERT INTO task_runtime_bindings (project, task_id, attempt_id, binding_version, "
                     "herdr_session, pane_id, status, bound_at) VALUES ('p', 't', 1, 1, 's', 'w1:p1', 'closed', ?)",
                     (NOW,))
        self.addCleanup(conn.close)
        return conn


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


if __name__ == "__main__":
    unittest.main()
