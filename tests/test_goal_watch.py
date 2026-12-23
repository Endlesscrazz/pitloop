"""goal_watch: the pure fire/quiet rules, the ledger reader, and the watch loop on a real ledger."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pitloop
from pitloop import cli, goal_watch
from pitloop.contracts import build_contract
from pitloop.goal_watch import (
    LaunchRecord, PaneObservation, PlannerView, Snapshot, TaskView, WatchConfig, WatchMemo,
    collect_goal_snapshot, decide, fingerprint, run_goal_watch,
)
from pitloop.herdr import HerdrObservation
from pitloop.insights import _weighted_cost_usd
from pitloop.loop_engine import record_task_author
from pitloop.loop_questions import answer_question, create_question
from pitloop.schema import HerdrAgent
from pitloop.state_machine import TaskStateMachine
from tests import test_loop_cli_e2e as e2e
from tests._isolation import HERDR_SOCKET_VARS, LIVE_ADDRESS_VARS, IsolatedTestCase

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
MILLION = 1_000_000
ALLOW_EXECUTORS = json.dumps({"executors": ["codex"], "models": ["fixture-good"]})
ALLOW_REVIEWERS = json.dumps({"reviewers": ["claude"], "models": ["fixture-good"]})


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def task(state: str = "running", age: float = 0.0, task_id: str = "t1", **extra) -> TaskView:
    return TaskView(task_id=task_id, state=state, age=age, **extra)


def snap(*tasks: TaskView, **extra) -> Snapshot:
    return Snapshot(now=T0, tasks=tasks, **extra)


CAPS = WatchConfig(agents_cap_usd=10.0, driver_cap_usd=5.0, wall_clock_hours=2.0)
WORKING = PlannerView("working")
IDLE = PlannerView("idle", status_age=9999)

FIRE_CASES = (
    ("failed", snap(task("failed", 0)), "failed for 0 min: t1"),
    ("needs_you", snap(task("needs_you", 600)), "needs_you for 10 min: t1"),
    ("ready_to_merge", snap(task("ready_to_merge", 1200)), "ready_to_merge for 20 min: t1"),
    ("newly merged", snap(task("archived", 9999, merged=True)), "merged: t1"),
    ("long running", snap(task("verifying", 5400)), "no state change for 90 min: t1 (verifying)"),
    ("wrong reviewer", snap(reviews=(LaunchRecord("t1", "codex", "fixture-good"),),
                            reviewer_policy=ALLOW_REVIEWERS), "WRONG REVIEW MODEL t1: "),
    ("planner blocked", snap(planner=PlannerView("blocked", status_age=120)), "planner waits at a prompt"),
    ("planner stuck", snap(planner=PlannerView("working", screen_age=600)),
     "planner screen unchanged for 10 min while working"),
    ("planner idle", snap(task("needs_you", 0), planner=PlannerView("done", status_age=600)),
     "planner idle for 10 min and no task runs"),
    ("planner missing", snap(planner=PlannerView("missing")), "planner pane not found"),
    ("agents cap", snap(agents_usd=10.0), "CAP agents $10.00 of $10.00"),
    ("agents 80%", snap(agents_usd=8.0), "80% of the agents' cap: $8.00"),
    ("driver cap", snap(driver_usd=5.0), "CAP driver $5.00 of $5.00"),
    ("time limit", snap(hours=2.0), "time limit: 2.0 h"),
    ("goal state", snap(goal_status="paused"), "goal state: paused"),
)

QUIET_CASES = (
    ("normal work", snap(task("running", 60), planner=WORKING, agents_usd=1.0, driver_usd=1.0, hours=0.5)),
    ("needs_you below the hold", snap(task("needs_you", 300))),
    ("known merge, planner done", snap(task("archived", 9999, merged=True, merged_before=True),
                                       planner=PlannerView("done", status_age=9999))),
    ("allowed reviewer", snap(reviews=(LaunchRecord("t1", "claude", "fixture-good"),),
                              reviewer_policy=ALLOW_REVIEWERS)),
    ("short prompt", snap(planner=PlannerView("blocked", status_age=60))),
    ("idle planner, live task", snap(task("running", 60), planner=IDLE)),
    ("80% already warned", snap(agents_usd=9.9, warned=True)),
)


class DecideTests(unittest.TestCase):
    def test_all_fifteen_fire_cases(self) -> None:
        self.assertEqual(len(FIRE_CASES), 15)
        for name, snapshot, expected in FIRE_CASES:
            with self.subTest(name):
                reasons = decide(snapshot, CAPS)
                self.assertEqual(len(reasons), 1, reasons)
                if expected.endswith(": "):  # the policy text after the prefix belongs to loop_engine
                    self.assertTrue(reasons[0].startswith(expected), reasons)
                else:
                    self.assertEqual(reasons[0], expected)

    def test_all_seven_quiet_cases(self) -> None:
        self.assertEqual(len(QUIET_CASES), 7)
        for name, snapshot in QUIET_CASES:
            with self.subTest(name):
                self.assertEqual(decide(snapshot, CAPS), [])

    def test_hold_thresholds_and_stored_caps(self) -> None:
        config = WatchConfig(hold_thresholds={"needs_you": 30})
        self.assertEqual(decide(snap(task("needs_you", 30)), config), ["needs_you for 0 min: t1"])
        stored = snap(agents_usd=3.0, agents_cap_usd=3.0)
        self.assertEqual(decide(stored, WatchConfig()), ["CAP agents $3.00 of $3.00"])
        self.assertEqual(decide(stored, WatchConfig(agents_cap_usd=100.0)), [])

    def test_pending_question_holds_needs_you_until_it_expires(self) -> None:
        held = task("needs_you", 900, pending_until=T0 + 1)
        self.assertEqual(decide(snap(held), WatchConfig()), [])
        expired = replace(held, pending_until=T0)
        self.assertEqual(decide(snap(expired), WatchConfig()), ["needs_you for 15 min: t1"])
        failed = task("failed", 0, pending_until=T0 + 60)
        self.assertEqual(decide(snap(failed), WatchConfig()), ["failed for 0 min: t1"])

    def test_idle_planner_is_quiet_only_when_the_whole_plan_merged(self) -> None:
        merged = task("archived", merged=True, merged_before=True)
        self.assertEqual(decide(snap(merged, planner=IDLE, planned_sessions=1), WatchConfig()), [])
        self.assertEqual(len(decide(snap(merged, planner=IDLE, planned_sessions=2), WatchConfig())), 1)
        self.assertEqual(len(decide(snap(planner=IDLE), WatchConfig())), 1)

    def test_fingerprint_ignores_spinners_and_counters(self) -> None:
        dot = chr(0xB7)
        first = f"{chr(0x280B)} Working (12s {dot} 1.2k tokens {dot} 45%)"
        later = f"{chr(0x2839)} Working (318s {dot} 9.8k tokens {dot} 61%)"
        self.assertEqual(fingerprint(first), fingerprint(later))
        self.assertNotEqual(fingerprint(first), fingerprint(first + chr(10) + "edited module.py"))


class Clock:
    def __init__(self, start: float) -> None:
        self.now = start
        self.sleeps: list[float] = []
        self.on_sleep = None

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self.on_sleep is not None:
            self.on_sleep()
        self.now += seconds
        if len(self.sleeps) > 200:
            raise AssertionError("the watch never ended")


class LedgerCase(IsolatedTestCase):
    """One goal with one running task in a real temporary ledger."""

    def setUp(self) -> None:
        self.root = self.isolation.root
        self.db = self.root / "watch.db"
        self.state = self.root / "watch-state.json"
        self.clock = Clock(T0 + 60)
        self.synced: list[dict] = []
        with self.machine() as machine:
            machine.create_goal("g1", "Goal", project="demo", publish=False, now_iso=iso(T0))
        self.add_task("t1", state="running")

    @contextlib.contextmanager
    def machine(self):
        with TaskStateMachine(self.db, self.state) as machine:
            yield machine

    def add_task(self, task_id: str, *, project: str = "demo", goal: str | None = "g1",
                 state: str | None = None, executor: str = "codex", model: str = "fixture-good") -> None:
        contract = build_contract(
            task_id=task_id, project=project, repo_root=str(self.root), goal="work",
            executor=executor, model=model,
        )
        with self.machine() as machine:
            machine.create_task(contract, publish=False, now_iso=iso(T0))
            if goal:
                machine.link_task_to_goal(goal, project, task_id, publish=False, now_iso=iso(T0))
            if state:
                machine.transition_task(project, task_id, state, source="test", publish=False, now_iso=iso(T0))

    def move(self, task_id: str, state: str, at: float = T0) -> None:
        with self.machine() as machine:
            machine.transition_task("demo", task_id, state, source="test", publish=False, now_iso=iso(at))

    def sql(self, statement: str, *values) -> list:
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(statement, values).fetchall()

    def contract(self, *, limits: dict | None = None, reviewers: str | None = None,
                 executors: str | None = None) -> None:
        self.sql(
            "UPDATE goals SET limits_json = ?, allowed_reviewers_json = ?, allowed_executors_json = ?",
            None if limits is None else json.dumps(limits), reviewers, executors,
        )

    def turn(self, key: str, *, task_id: str | None = None, project: str = "demo", session: str = "s-other",
             ts: float = T0 + 10, model: str = "fixture-good", superseded: int = 0) -> None:
        self.sql(
            "INSERT INTO token_turns (turn_key, superseded, harness, session_id, ts, cwd, project, task_id, "
            "role, model, input_tokens) VALUES (?, ?, 'claude', ?, ?, ?, ?, ?, 'executor', ?, ?)",
            key, superseded, session, iso(ts), f"/work/projects/{project}", project, task_id, model, MILLION,
        )

    def review(self, reviewer: str, model: str, *, task_id: str = "t1", superseded: int = 0) -> None:
        self.sql(
            "INSERT INTO critic_reviews (superseded, project, task_id, round_num, reviewer, model, base_sha, "
            "head_sha, verdict, summary, created_at) VALUES (?, 'demo', ?, 1, ?, ?, 'a', 'b', 'approve', 'ok', ?)",
            superseded, task_id, reviewer, model, iso(T0),
        )

    def author(self, harness: str, model: str, *, task_id: str = "t1") -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            record_task_author(
                conn, run_id="run-1", project="demo", repo_root=self.root, goal_id="g1",
                wave_branch="wave/demo", task_id=task_id, round_num=1, harness=harness, model=model,
            )

    def ask(self, question_id: str, *, expires: float, project: str = "demo", goal_id: str = "g1") -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            create_question(
                conn, question_id=question_id, run_id="run-1", project=project, repo_root=self.root,
                goal_id=goal_id, wave_branch="wave/demo", task_id="t1", round_num=1, kind="critic_ask",
                recipient_planner="fixture-planner", question={"summary": "Which option?"},
                expires_at=iso(expires), now_iso=iso(T0),
            )

    def answer(self, question_id: str) -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            answer_question(conn, question_id, "the first one", actor="fixture-planner", env={}, now_iso=iso(T0))

    def snapshot(self, config: WatchConfig | None = None, **extra) -> Snapshot:
        extra.setdefault("now", self.clock.now)
        return collect_goal_snapshot(self.db, "g1", config or WatchConfig(), **extra)

    def watch(self, config: WatchConfig | None = None, **extra):
        extra.setdefault("sync_fn", lambda conn, **kwargs: self.synced.append(kwargs))
        return run_goal_watch(
            extra.pop("goal_id", "g1"), db_path=extra.pop("db_path", self.db), state_path=self.state,
            config=config or WatchConfig(max_seconds=0), sleep_fn=self.clock.sleep, now_fn=self.clock, **extra,
        )

    def control_state(self) -> list:
        return self.sql("SELECT state, stopped_by FROM goal_execution_controls WHERE goal_id = 'g1'")


class SnapshotTests(LedgerCase):
    def test_pending_question_row_suppresses_then_releases_needs_you(self) -> None:
        self.move("t1", "needs_you")
        config = WatchConfig()
        self.ask("q1", expires=T0 + 1800)
        self.assertEqual(decide(self.snapshot(config, now=T0 + 1799), config), [])
        self.assertEqual(decide(self.snapshot(config, now=T0 + 1800), config), ["needs_you for 30 min: t1"])

    def test_ledger_without_the_questions_table_keeps_the_plain_alarm(self) -> None:
        self.move("t1", "needs_you")
        self.sql("DROP TABLE loop_questions")  # a ledger written before the question store
        self.assertEqual(decide(self.snapshot(now=T0 + 700), WatchConfig()), ["needs_you for 11 min: t1"])

    def test_answered_or_foreign_questions_do_not_suppress(self) -> None:
        self.move("t1", "needs_you")
        self.ask("q1", expires=T0 + 9999)
        self.answer("q1")
        self.ask("q2", expires=T0 + 9999, goal_id="g2")
        self.ask("q3", expires=T0 + 9999, project="elsewhere")
        self.assertEqual(decide(self.snapshot(now=T0 + 700), WatchConfig()), ["needs_you for 11 min: t1"])

    def test_non_finite_expiry_never_silences_the_alarm(self) -> None:
        self.move("t1", "needs_you")
        self.ask("q1", expires=T0 + 9999)
        for expires in ("inf", "nan"):
            with self.subTest(expires):
                self.sql("UPDATE loop_questions SET expires_at = ?", expires)
                self.assertEqual(decide(self.snapshot(now=T0 + 700), WatchConfig()), ["needs_you for 11 min: t1"])

    def test_age_counts_from_the_last_state_change(self) -> None:
        self.move("t1", "verifying", T0 + 100)
        self.sql("UPDATE tasks SET updated_at = ?", iso(T0 + 5000))
        self.assertEqual(self.snapshot(now=T0 + 400).tasks[0].age, 300)

    def test_disallowed_reviewer_fires_and_superseded_rows_do_not(self) -> None:
        self.contract(reviewers=ALLOW_REVIEWERS)
        self.review("codex", "fixture-good", superseded=1)
        self.review("claude", "fixture-good")
        self.assertEqual(decide(self.snapshot(), WatchConfig()), [])
        self.review("claude", "fixture-bad")
        reasons = decide(self.snapshot(), WatchConfig())
        self.assertEqual(len(reasons), 1)
        self.assertIn("WRONG REVIEW MODEL t1", reasons[0])
        self.assertIn("fixture-bad", reasons[0])

    def test_disallowed_worker_in_the_author_log_fires(self) -> None:
        self.contract(executors=ALLOW_EXECUTORS)
        self.author("codex", "fixture-good")
        # The loop cuts the row with the harness default, so the author log outranks it.
        self.sql("UPDATE tasks SET model = 'fixture-default'")
        self.assertEqual(decide(self.snapshot(), WatchConfig()), [])
        self.author("claude", "fixture-good")
        self.author("codex", "fixture-bad")
        reasons = decide(self.snapshot(), WatchConfig())
        self.assertEqual(len(reasons), 2, reasons)
        self.assertTrue(all(reason.startswith("WRONG WORKER MODEL t1: ") for reason in reasons))

    def test_disallowed_worker_in_the_task_row_fires_once_launched(self) -> None:
        self.contract(executors=ALLOW_EXECUTORS)
        self.add_task("t2", executor="claude", model="fixture-bad")  # queued: nothing was launched
        self.assertEqual(decide(self.snapshot(), WatchConfig()), [])
        self.move("t2", "running")
        reasons = decide(self.snapshot(), WatchConfig())
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn("WRONG WORKER MODEL t2", reasons[0])

    def test_spend_is_scoped_to_tasks_and_named_sessions_since_start(self) -> None:
        self.add_task("t1", project="elsewhere", goal=None)  # same task ID, another project
        self.turn("linked", task_id="t1")
        self.turn("named", session="s-agent", project="elsewhere")
        self.turn("driver", session="s-driver", task_id="t1")
        self.turn("same-directory")  # inside the project folder, tied to no task or session
        self.turn("other-project-task", task_id="t1", project="elsewhere")
        self.turn("before-start", task_id="t1", ts=T0 - 10)
        self.turn("superseded", task_id="t1", superseded=1)
        self.turn("synthetic", task_id="t1", model="<synthetic>")
        unit = _weighted_cost_usd("fixture-good", MILLION, 0, 0, 0)
        config = WatchConfig(agent_session_ids=("s-agent",), driver_session_ids=("s-driver",))
        snapshot = self.snapshot(config)
        self.assertEqual(snapshot.agents_usd, 2 * unit)
        self.assertEqual(snapshot.driver_usd, unit)
        self.assertEqual(snapshot.unattributed_workspace_usd, 2 * unit)
        self.assertEqual(self.snapshot().driver_usd, 0.0)

    def test_unattributed_spend_never_breaches_the_agents_cap(self) -> None:
        unit = _weighted_cost_usd("fixture-good", MILLION, 0, 0, 0)
        self.turn("linked", task_id="t1")
        for index in range(5):
            self.turn(f"cwd-{index}")
        result = self.watch(WatchConfig(max_seconds=0, agents_cap_usd=3 * unit))
        self.assertEqual((result.exit_code, result.reasons), (0, ()))
        self.assertEqual(result.agents_usd, unit)
        self.assertEqual(result.unattributed_workspace_usd, 5 * unit)
        self.assertEqual(self.control_state(), [])

    def test_time_counts_from_the_first_loop_run_and_spend_from_the_goal(self) -> None:
        self.assertEqual(self.snapshot(now=T0 + 7200).hours, 2.0)
        self.sql(
            "INSERT INTO loop_runs (run_id, goal_id, wave_branch, base_sha, spend_cap_usd, wall_clock_sec, "
            "hook_set_hash, envelope_json, started_at, updated_at) "
            "VALUES ('r1', 'g1', 'wave/demo', 'a', 1, 1, 'h', '{}', ?, ?)", iso(T0 + 3600), iso(T0 + 3600),
        )
        self.turn("before-the-run", task_id="t1", ts=T0 + 60)
        snapshot = self.snapshot(now=T0 + 7200)
        self.assertEqual(snapshot.hours, 1.0)
        self.assertGreater(snapshot.agents_usd, 0)

    def test_stored_limits_apply_and_a_stopped_goal_is_reported(self) -> None:
        self.contract(limits={"wall_clock_sec": 30, "max_fix_rounds": 2})
        self.assertEqual(decide(self.snapshot(), WatchConfig()), ["time limit: 0.0 h"])
        self.contract(limits=None)
        with self.machine() as machine:
            machine.stop_goal("g1", actor="someone", publish=False)
        self.assertEqual(decide(self.snapshot(), WatchConfig()), ["goal state: stopped"])


class WatchLoopTests(LedgerCase):
    def test_quiet_timeout_exits_zero(self) -> None:
        result = self.watch(WatchConfig(interval_sec=30, max_seconds=70))
        self.assertEqual((result.exit_code, result.action, result.reasons), (0, False, ()))
        self.assertEqual(self.clock.sleeps, [30, 30, 10])
        payload = json.loads(json.dumps(result.to_dict()))
        self.assertIs(payload["action"], False)
        self.assertEqual(payload["reasons"], [])
        self.assertEqual(self.control_state(), [])

    def test_cap_breach_stops_the_goal_and_exits_three(self) -> None:
        self.contract(limits={"agents_cap_usd": 1.0})
        self.turn("linked", task_id="t1")
        result = self.watch()
        self.assertEqual((result.exit_code, result.action, result.goal_stopped), (3, True, True))
        self.assertTrue(result.reasons[0].startswith("CAP agents $"), result.reasons)
        self.assertEqual(self.control_state(), [("stopped", "goal-watch")])
        self.assertIs(result.to_dict()["action"], True)
        # A second watch finds the goal already stopped and writes no second event.
        self.assertEqual(self.watch().exit_code, 3)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM goal_control_events"), [(1,)])

    def test_cap_stop_survives_a_fault_in_another_rule(self) -> None:
        self.turn("linked", task_id="t1")
        with mock.patch.object(goal_watch, "decide", side_effect=RuntimeError("rule fault")):
            result = self.watch(WatchConfig(max_seconds=0, agents_cap_usd=1.0))
        self.assertEqual((result.exit_code, result.goal_stopped, result.polls), (3, True, 1))
        self.assertTrue(result.reasons[0].startswith("CAP agents spend"), result.reasons)
        self.assertEqual(self.control_state(), [("stopped", "goal-watch")])

    def test_failed_stop_is_reported(self) -> None:
        self.turn("linked", task_id="t1")
        with mock.patch.object(TaskStateMachine, "stop_goal", side_effect=sqlite3.OperationalError("locked")):
            result = self.watch(WatchConfig(max_seconds=0, agents_cap_usd=1.0))
        self.assertEqual((result.exit_code, result.goal_stopped), (3, False))
        self.assertIn("goal stop FAILED", result.reasons[-1])

    def test_other_alerts_never_stop_the_goal(self) -> None:
        result = self.watch(WatchConfig(max_seconds=0, wall_clock_hours=0, driver_cap_usd=0))
        self.assertEqual(result.exit_code, 3)
        self.assertEqual(self.control_state(), [])

    def test_sync_is_a_bounded_subset_on_a_connection_closed_before_sleep(self) -> None:
        connections: list[sqlite3.Connection] = []
        kwargs_seen: list[dict] = []

        def sync(conn, **kwargs):
            conn.execute("SELECT 1")
            connections.append(conn)
            kwargs_seen.append(kwargs)

        def closed_before_sleep() -> None:
            for conn in connections:
                with self.assertRaises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")

        self.clock.on_sleep = closed_before_sleep
        result = self.watch(WatchConfig(max_seconds=60, profile="fixture-profile"), sync_fn=sync)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(len(connections), 3)
        self.assertEqual(
            kwargs_seen[0], {"max_age_days": 1.0, "is_subset_sync": True, "profile": "fixture-profile"},
        )

    def test_default_sync_and_sync_interval(self) -> None:
        with mock.patch.object(goal_watch, "sync_token_logs") as sync:
            self.watch(WatchConfig(max_seconds=120, interval_sec=30, sync_interval_sec=60), sync_fn=None)
        self.assertEqual(sync.call_count, 3)
        self.assertEqual(sync.call_args.kwargs, {"max_age_days": 1.0, "is_subset_sync": True, "profile": None})

    def test_real_sync_picks_up_a_new_log_turn_and_stops_the_goal(self) -> None:
        now = datetime.now(timezone.utc).timestamp()
        logs = self.root / "claude-logs" / "session"
        logs.mkdir(parents=True)
        row = {
            "type": "assistant", "sessionId": "s-real", "timestamp": iso(now),
            "cwd": str(self.root / "demo" / ".claude" / "worktrees" / "t1"),
            "message": {"id": "m1", "model": "fixture-good", "usage": {"input_tokens": MILLION}},
        }
        (logs / "s-real.jsonl").write_text(json.dumps(row) + chr(10), encoding="utf-8")
        self.clock.now = now + 1
        env = {
            "PITLOOP_CLAUDE_PROJECTS_DIR": str(logs.parent),
            "PITLOOP_CODEX_SESSIONS_DIRS": "", "PITLOOP_GEMINI_DIRS": "",
        }
        with mock.patch.dict(os.environ, env):
            result = self.watch(WatchConfig(max_seconds=0, agents_cap_usd=1.0), sync_fn=None)
        self.assertEqual((result.exit_code, result.goal_stopped), (3, True), result)
        self.assertEqual(result.agents_usd, _weighted_cost_usd("fixture-good", MILLION, 0, 0, 0))

    def test_five_failed_syncs_in_a_row_fail_closed(self) -> None:
        def sync(conn, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        result = self.watch(WatchConfig(max_seconds=0), sync_fn=sync)
        self.assertEqual((result.exit_code, result.action, result.polls), (3, True, 5))
        self.assertIn("source read failed 5 times", result.reasons[0])
        self.assertIn("database is locked", result.reasons[0])

    def test_five_unreadable_ledger_polls_fail_closed(self) -> None:
        broken = self.root / "broken.db"
        broken.write_bytes(b"not a database" * 100)
        result = self.watch(WatchConfig(), db_path=broken)
        self.assertEqual((result.exit_code, result.action, result.polls), (3, True, 5))
        self.assertIn("source read failed", result.reasons[0])

    def test_a_clean_poll_resets_the_error_count(self) -> None:
        calls = []

        def sync(conn, **kwargs):
            calls.append(1)
            if len(calls) % 5:
                raise OSError("flaky")

        result = self.watch(WatchConfig(max_seconds=600), sync_fn=sync)
        self.assertEqual(result.exit_code, 0)
        self.assertGreater(result.polls, 5)

    def test_bad_input_exits_one_without_creating_or_stopping_anything(self) -> None:
        missing = self.root / "missing.db"
        for name, config, extra in (
            ("unknown goal", WatchConfig(), {"goal_id": "nope"}),
            ("empty goal", WatchConfig(), {"goal_id": " "}),
            ("no ledger", WatchConfig(), {"db_path": missing}),
            ("zero interval", WatchConfig(interval_sec=0), {}),
            ("negative cap", WatchConfig(agents_cap_usd=-1), {}),
            ("bad start", WatchConfig(start="yesterday"), {}),
            ("infinite start", WatchConfig(start="inf"), {}),
        ):
            with self.subTest(name):
                result = self.watch(config, **extra)
                self.assertEqual((result.exit_code, result.action), (1, False))
                self.assertTrue(result.error)
        self.assertFalse(missing.exists())
        for limits in ('{"agents_cap_usd": "lots"}', "not json"):
            self.sql("UPDATE goals SET limits_json = ?", limits)
            self.assertEqual(self.watch().exit_code, 1, limits)

    def test_memo_keeps_once_only_alerts_from_repeating_after_a_restart(self) -> None:
        self.add_task("t2", state="running")
        self.contract(reviewers=ALLOW_REVIEWERS)
        self.turn("linked", task_id="t1")
        unit = _weighted_cost_usd("fixture-good", MILLION, 0, 0, 0)
        config = WatchConfig(max_seconds=600, agents_cap_usd=unit / 0.9)

        def merge_t2() -> None:
            self.review("codex", "fixture-good")
            with self.machine() as machine:
                machine.mark_task_goal_merged("demo", "t2", now_iso=iso(T0))

        first = self.watch(replace(config, max_seconds=0))
        self.assertEqual(len(first.reasons), 1, first.reasons)
        self.assertTrue(first.reasons[0].startswith("80% "))

        self.clock.on_sleep = merge_t2
        memo = WatchMemo.from_dict(json.loads(json.dumps(first.memo.to_dict())))
        second = self.watch(config, memo=memo)
        self.assertEqual(second.exit_code, 3)
        self.assertEqual(second.reasons[0], "merged: t2")
        self.assertTrue(second.reasons[1].startswith("WRONG REVIEW MODEL t1"), second.reasons)
        self.assertEqual(len(second.reasons), 2, second.reasons)

        self.clock.on_sleep = None
        third = self.watch(replace(config, max_seconds=0), memo=second.memo)
        self.assertEqual((third.exit_code, third.reasons), (0, ()))

    def test_planner_screen_that_only_ticks_counts_as_stuck(self) -> None:
        frames = iter(range(10_000))

        def pane(config):
            return PaneObservation("working", f"Thinking ({next(frames)}s)")

        result = self.watch(WatchConfig(interval_sec=100, max_seconds=2000), pane_fn=pane)
        self.assertEqual(result.reasons, ("planner screen unchanged for 10 min while working",))
        self.assertEqual(result.polls, 7)

    def test_planner_status_age_restarts_when_the_status_changes(self) -> None:
        statuses = iter(["blocked", "working"])

        def pane(config):
            return PaneObservation(next(statuses, "blocked"), "same")

        result = self.watch(WatchConfig(interval_sec=60, max_seconds=2000), pane_fn=pane)
        self.assertEqual(result.reasons, ("planner waits at a prompt",))
        self.assertEqual(result.polls, 5)

    def test_broken_pane_reader_stays_quiet(self) -> None:
        def pane(config):
            raise RuntimeError("no terminal")

        result = self.watch(WatchConfig(max_seconds=900), pane_fn=pane)
        self.assertEqual(result.exit_code, 0)


class PlannerPaneTests(unittest.TestCase):
    def observe(self, config: WatchConfig, agents=(), probe=HerdrObservation(discovery_failed=True),
                screen=(True, "text")) -> PaneObservation:
        herdr = goal_watch.herdr
        with mock.patch.object(herdr, "list_herdr_agents", return_value=list(agents)), \
                mock.patch.object(herdr, "observe_herdr_sessions", return_value=probe), \
                mock.patch.object(herdr, "read_agent_output", return_value=screen):
            return goal_watch.observe_planner_pane(config)

    def test_unconfigured_pane_is_unavailable_without_asking_herdr(self) -> None:
        with mock.patch.object(goal_watch.herdr, "list_herdr_agents") as listing:
            self.assertEqual(goal_watch.observe_planner_pane(WatchConfig()).status, "unavailable")
        listing.assert_not_called()

    def test_found_pane_reports_status_and_screen(self) -> None:
        agent = HerdrAgent("w1:p1", "agent", "working", "/w", session="main")
        config = WatchConfig(planner_pane="w1:p1", planner_session="main")
        self.assertEqual(self.observe(config, [agent]), PaneObservation("working", "text"))
        self.assertEqual(self.observe(config, [agent], screen=(False, "no")), PaneObservation("working", None))

    def test_missing_needs_proof(self) -> None:
        with_session = WatchConfig(planner_pane="w1:p1", planner_session="main")
        healthy = HerdrObservation(sessions_ok=frozenset({"main"}))
        self.assertEqual(self.observe(with_session, probe=healthy).status, "missing")
        self.assertEqual(self.observe(WatchConfig(planner_pane="w1:p1"), probe=healthy).status, "missing")
        for name, probe in (
            ("herdr not attached", HerdrObservation(discovery_failed=True)),
            ("planner session failed", HerdrObservation(
                sessions_ok=frozenset({"other"}), sessions_failed={"main": "timeout"})),
            ("pane still listed", HerdrObservation(
                sessions_ok=frozenset({"main"}), live_pane_keys=frozenset({("main", "w1:p1")}))),
        ):
            with self.subTest(name):
                self.assertEqual(self.observe(with_session, probe=probe).status, "unavailable")


def turn_line(cwd: Path, message_id: str, *, tokens: int = MILLION) -> str:
    """One assistant turn as the harness writes it to its JSONL log, stamped now."""
    row = {
        "type": "assistant", "sessionId": "s-live", "timestamp": iso(time.time()), "cwd": str(cwd),
        "message": {"id": message_id, "model": "fixture-good", "usage": {"input_tokens": tokens}},
    }
    return json.dumps(row) + chr(10)


def log_env(projects_dir: Path) -> dict[str, str]:
    return {
        "PITLOOP_CLAUDE_PROJECTS_DIR": str(projects_dir),
        "PITLOOP_CODEX_SESSIONS_DIRS": "", "PITLOOP_GEMINI_DIRS": "",
    }


class WatchCliTests(LedgerCase):
    """`pitloop goal watch` end to end through `cli.main`, on the wall clock."""

    def setUp(self) -> None:
        super().setUp()
        self.now = time.time()
        self.sql("UPDATE goals SET created_at = ?", iso(self.now - 60))
        self.sql("UPDATE task_events SET created_at = ?", iso(self.now))
        self.logs = self.root / "claude-logs"
        (self.logs / "session").mkdir(parents=True)
        env = mock.patch.dict(os.environ, log_env(self.logs))
        env.start()
        self.addCleanup(env.stop)
        self.memo = self.root / "memo" / "watch.json"

    def run_watch(self, *argv: str, db: Path | None = None) -> tuple[int, str, str]:
        argv = ("goal", "watch", *argv, "--db", str(db or self.db), "--state-out", str(self.state))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(list(argv))
            except SystemExit as exit_:
                code = exit_.code
        return code, out.getvalue(), err.getvalue()

    def poll(self, *argv: str) -> tuple[int, dict]:
        """One poll of g1 as JSON."""
        code, out, err = self.run_watch("g1", "--json", "--max-seconds", "0", *argv)
        self.assertTrue(out.strip(), err)
        payload = json.loads(out)
        self.assertEqual((payload["exit_code"], payload["action"]), (code, code == 3), payload)
        return code, payload

    def test_quiet_exits_zero_and_action_exits_three(self) -> None:
        code, payload = self.poll()
        self.assertEqual((code, payload["reasons"], payload["goal_stopped"], payload["polls"]), (0, [], False, 1))
        self.assertLessEqual(
            {"agents_usd", "driver_usd", "unattributed_workspace_usd", "hours", "error", "memo"}, set(payload),
        )
        code, out, err = self.run_watch("g1", "--max-seconds", "0")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("QUIET goal g1 · agents $0.00 · driver $0.00"), out)

        self.move("t1", "failed", time.time())
        self.assertEqual(self.poll()[0], 3)
        code, out, err = self.run_watch("g1")
        self.assertEqual(code, 3, err)
        self.assertTrue(out.startswith("ACTION goal g1 · "), out)
        self.assertIn("  - failed for 0 min: t1", out)

    def test_bad_input_and_bad_flags_exit_one(self) -> None:
        missing = self.root / "missing.db"
        for argv, message in (
            (("nope",), "unknown goal: nope"),
            (("g1", "--interval-sec", "0"), "interval_sec must be greater than 0"),
            (("g1", "--interval-sec", "soon"), "invalid float value"),
            (("g1", "--agents-cap-usd", "-1"), "agents_cap_usd"),
            (("g1", "--start", "yesterday"), "start is not a timestamp"),
            (("g1", "--no-such-flag"), "unrecognized arguments: --no-such-flag"),
            ((), "goal_id"),
        ):
            with self.subTest(argv=argv):
                code, _out, err = self.run_watch(*argv)
                self.assertEqual(code, 1, err)
                self.assertIn(message, err)
        code, _out, err = self.run_watch("g1", db=missing)
        self.assertEqual(code, 1, err)
        self.assertFalse(missing.exists(), "a wrong --db must not create a ledger")
        code, out, _err = self.run_watch("nope", "--json")
        self.assertEqual((code, json.loads(out)["action"], json.loads(out)["error"]), (1, False, "unknown goal: nope"))

    def test_memo_file_keeps_once_only_alerts_across_runs(self) -> None:
        self.add_task("t2", state="running")
        self.sql("UPDATE task_events SET created_at = ?", iso(self.now))
        unit = _weighted_cost_usd("fixture-good", MILLION, 0, 0, 0)
        self.contract(limits={"agents_cap_usd": unit / 0.9})
        self.turn("linked", task_id="t1", ts=self.now)
        memo = ("--memo-file", str(self.memo))

        code, payload = self.poll(*memo)
        self.assertEqual(code, 3, payload)
        self.assertTrue(payload["reasons"][0].startswith("80% "), payload)
        self.assertEqual(json.loads(self.memo.read_text(encoding="utf-8"))["goal_id"], "g1")
        self.assertEqual(self.poll(*memo)[0], 0)
        self.assertEqual(self.poll()[0], 3, "without the memo the warning fires again")

        with self.machine() as machine:
            machine.mark_task_goal_merged("demo", "t2")
        code, payload = self.poll(*memo)
        self.assertEqual((code, payload["reasons"]), (3, ["merged: t2"]))
        self.assertEqual(self.poll(*memo)[0], 0)
        self.assertEqual([path.name for path in self.memo.parent.iterdir()], [self.memo.name])

    def test_unusable_memo_file_is_refused_and_left_alone(self) -> None:
        self.memo.parent.mkdir()
        for text in ("not json", '{"harnesses": {}}', '["g1"]', '{"goal_id": "g1", "merged": 5}',
                     '{"goal_id": "g1", "reported": [{}]}'):
            with self.subTest(text=text):
                self.memo.write_text(text, encoding="utf-8")
                code, payload = self.poll("--memo-file", str(self.memo))
                self.assertEqual(code, 1, payload)
                self.assertIn("memo file", payload["error"])
                self.assertEqual(self.memo.read_text(encoding="utf-8"), text)
        self.memo.write_text("", encoding="utf-8")  # mktemp leaves an empty file
        self.assertEqual(self.poll("--memo-file", str(self.memo))[0], 0)
        saved = self.memo.read_text(encoding="utf-8")
        code, _out, err = self.run_watch("nope", "--memo-file", str(self.memo))
        self.assertEqual(code, 1, err)
        self.assertEqual(self.memo.read_text(encoding="utf-8"), saved, "a refused run keeps the memo")

    def test_a_memo_that_cannot_be_saved_never_hides_an_alert(self) -> None:
        with mock.patch.object(cli, "_save_watch_memo", side_effect=PermissionError("read-only")):
            code, payload = self.poll("--memo-file", str(self.memo))
            self.assertEqual(code, 1, payload)
            self.assertIn("cannot save the memo file", payload["error"])
            self.move("t1", "failed", time.time())
            code, payload = self.poll("--memo-file", str(self.memo))
            self.assertEqual(code, 3, payload)
            self.assertIn("cannot save the memo file", payload["error"])

    def test_subset_sync_sees_a_newly_appended_turn(self) -> None:
        unit = _weighted_cost_usd("fixture-good", MILLION, 0, 0, 0)
        worktree = self.root / "demo" / ".claude" / "worktrees" / "t1"
        log = self.logs / "session" / "s-live.jsonl"
        log.write_text(turn_line(worktree, "m1"), encoding="utf-8")
        cap = ("--agents-cap-usd", repr(2 * unit))
        with mock.patch.object(goal_watch, "sync_token_logs", wraps=goal_watch.sync_token_logs) as sync:
            code, payload = self.poll(*cap)
            self.assertEqual((code, payload["agents_usd"]), (0, round(unit, 6)), payload)
            with log.open("a", encoding="utf-8") as stream:
                stream.write(turn_line(worktree, "m2"))
            code, payload = self.poll(*cap)
        self.assertEqual((code, payload["agents_usd"], payload["goal_stopped"]), (3, round(2 * unit, 6), True), payload)
        self.assertEqual(sync.call_args.kwargs, {"max_age_days": 1.0, "is_subset_sync": True, "profile": None})

    def test_pending_question_suppresses_needs_you_until_it_expires(self) -> None:
        self.move("t1", "needs_you", self.now - 700)
        self.ask("q1", expires=self.now + 1800)
        code, payload = self.poll()
        self.assertEqual((code, payload["reasons"]), (0, []))
        self.sql("UPDATE loop_questions SET expires_at = ?", iso(self.now - 1))
        code, payload = self.poll()
        self.assertEqual((code, payload["reasons"]), (3, ["needs_you for 11 min: t1"]))

    def test_disallowed_reviewer_or_worker_exits_three(self) -> None:
        self.contract(reviewers=ALLOW_REVIEWERS, executors=ALLOW_EXECUTORS)
        self.review("claude", "fixture-good")
        self.author("codex", "fixture-good")
        self.assertEqual(self.poll()[0], 0)
        for label, add in (("REVIEW", lambda: self.review("codex", "fixture-good")),
                           ("WORKER", lambda: self.author("claude", "fixture-good"))):
            with self.subTest(label):
                add()
                code, payload = self.poll()
                self.assertEqual(code, 3, payload)
                self.assertTrue(any(r.startswith(f"WRONG {label} MODEL t1") for r in payload["reasons"]), payload)

    def test_every_flag_reaches_the_watch(self) -> None:
        config_path = self.root / "flags.json"
        config_path.write_text(json.dumps({"harnesses": {"fixture": {
            "family": "fixture-labs", "executable": sys.executable, "default_model": "fixture-model",
            "argv_template": ["{worktree}"], "model_provider": "anthropic",
        }}}), encoding="utf-8")
        seen: list[dict] = []

        def fake(goal_id, **kwargs):
            seen.append(kwargs)
            return goal_watch.WatchResult(goal_id, 0)

        with mock.patch.object(cli, "run_goal_watch", side_effect=fake), \
                mock.patch.object(cli, "get_active_workspace_profile", return_value="fixture-profile"):
            self.assertEqual(self.run_watch("g1", "--config-path", str(config_path))[0], 0)
            code, _out, err = self.run_watch(
                "g1", "--config-path", str(config_path), "--interval-sec", "5", "--max-seconds", "9",
                "--sync-interval-sec", "7", "--agents-cap-usd", "1.5", "--driver-cap-usd", "2.5",
                "--wall-clock-hours", "3.5", "--agent-session", "a1", "--agent-session", "a2",
                "--driver-session", "d1", "--start", "2026-01-01T00:00:00Z", "--planner-pane", "w1:p1",
                "--planner-session", "main",
            )
            self.assertEqual(code, 0, err)
        defaults, full = (call["config"] for call in seen)
        self.assertEqual(set(defaults.custom_harnesses), {"fixture"})
        self.assertEqual(
            defaults, WatchConfig(profile="fixture-profile", custom_harnesses=defaults.custom_harnesses),
        )
        self.assertEqual(full, WatchConfig(
            interval_sec=5.0, max_seconds=9.0, sync_interval_sec=7.0, agents_cap_usd=1.5, driver_cap_usd=2.5,
            wall_clock_hours=3.5, agent_session_ids=("a1", "a2"), driver_session_ids=("d1",),
            start="2026-01-01T00:00:00Z", planner_pane="w1:p1", planner_session="main",
            profile="fixture-profile", custom_harnesses=full.custom_harnesses,
        ))
        self.assertEqual((seen[1]["db_path"], seen[1]["state_path"]), (self.db, self.state))


class LiveGoalWatchTests(e2e.GoalContractCliBase):
    """A real unattended loop with a real worker process, watched by a real `goal watch` process."""

    def setUp(self) -> None:
        super().setUp()
        self.logs = self.root / "claude-logs"
        (self.logs / "session").mkdir(parents=True)
        env = mock.patch.dict(os.environ, {
            **log_env(self.logs), "PYTHONPATH": str(Path(pitloop.__file__).resolve().parents[1]),
        })
        env.start()
        self.addCleanup(env.stop)  # restores the whole environment, popped names included
        for name in (*LIVE_ADDRESS_VARS, *HERDR_SOCKET_VARS):
            os.environ.pop(name, None)

    def test_cap_breach_halts_the_live_worker_and_finalizes_the_run(self) -> None:
        self.contract(extra="agents_cap_usd = 1\n")
        self.scenario({"t1": [{"sleep": 120, "stdout": e2e.ZERO}]})
        self.register()
        tokens = 10 * MILLION
        spent = _weighted_cost_usd("fixture-good", tokens, 0, 0, 0)
        self.assertGreaterEqual(spent, 1.0)
        watched: list[subprocess.CompletedProcess] = []

        def watch_once_the_worker_runs() -> None:
            deadline = time.monotonic() + 60
            while not self.calls("t1") and time.monotonic() < deadline:
                time.sleep(0.05)
            worktree = self.repo / ".claude" / "worktrees" / "t1"
            (self.logs / "session" / "s-live.jsonl").write_text(
                turn_line(worktree, "m1", tokens=tokens), encoding="utf-8",
            )
            watched.append(subprocess.run(
                [sys.executable, "-B", "-m", "pitloop.cli", "goal", "watch", "e2e", "--json",
                 "--interval-sec", "0.2", "--max-seconds", "30",
                 "--db", str(self.db), "--state-out", str(self.state)],
                capture_output=True, text=True, timeout=60,
            ))

        watcher = threading.Thread(target=watch_once_the_worker_runs)
        started = time.monotonic()
        watcher.start()
        code, payload, out, err = self.start()
        elapsed = time.monotonic() - started
        watcher.join()

        self.assertTrue(watched, "goal watch never ran")
        self.assertEqual(watched[0].returncode, 3, watched[0].stdout + watched[0].stderr)
        report = json.loads(watched[0].stdout)
        self.assertEqual((report["action"], report["goal_stopped"]), (True, True), report)
        self.assertEqual(report["agents_usd"], round(spent, 6), report)
        self.assertTrue(report["reasons"][0].startswith("CAP agents $"), report)

        self.assertLess(elapsed, 60, "the live worker must not run to its end")
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["status"], "stopped_goal", payload)
        (call,) = self.calls("t1")
        with self.assertRaises(ProcessLookupError):
            os.kill(call["pid"], 0)  # signal 0 only asks whether the worker is still there
        ((status, ended_at),) = self.sql("SELECT status, ended_at FROM loop_runs")
        self.assertEqual(status, "stopped_goal")
        self.assertTrue(ended_at)
        self.assertEqual(self.sql("SELECT * FROM loop_wave_leases"), [])
        self.assertEqual(
            self.sql("SELECT state, stopped_by FROM goal_execution_controls WHERE goal_id = 'e2e'"),
            [("stopped", "goal-watch")],
        )


if __name__ == "__main__":
    unittest.main()
