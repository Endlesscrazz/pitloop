"""goal_watch: the pure fire/quiet rules, the ledger reader, and the watch loop on a real ledger."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from pitloop import goal_watch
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
from tests._isolation import IsolatedTestCase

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


if __name__ == "__main__":
    unittest.main()
