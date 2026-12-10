"""Tests for parallel gate review, idle pool-slot reclaim, and stale-aware status."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from ocx import mcp_server
from ocx.backends import (
    BackendError, ExecutorPoolBackend, annotate_reclaimable, is_slot_reclaimable,
    load_pane_task_states, reclaim_idle_pool_slots,
)
from ocx.schema import LaunchPlan
from tests.test_mcp_server import McpTestCase


class ParallelGateTests(McpTestCase):
    def _task(self, acceptance_exit: int = 0, **extra: object) -> dict:
        repo = self.make_repo()
        task = self.dispatch_task(
            repo, acceptance_cmd=f"{sys.executable} -c \"import sys; sys.exit({acceptance_exit})\"", **extra,
        )["task"]
        return task

    def _gate(self, critic: mock.Mock, **args: object) -> tuple[dict, bool]:
        with mock.patch.object(mcp_server, "run_critic_review", critic):
            return self.call("pitloop_gate", {"task_id": "task-one", "parallel_review": True, **args})

    def _approve(self, calls: list[str] | None = None) -> mock.Mock:
        def fake(task, **kwargs):
            if calls is not None:
                calls.append(task.task_id)
            return self.critic_report(task, kwargs)
        return mock.Mock(side_effect=fake)

    def test_fast_check_failure_never_invokes_critic(self) -> None:
        task = self._task()
        self.commit_change(Path(task["worktree"]), "docs/outside.md", "x\n")  # scope violation
        critic = self._approve()
        payload, is_error = self._gate(critic)
        self.assertFalse(is_error, payload)
        self.assertEqual(critic.call_count, 0)
        self.assertFalse(payload["stage1"]["passed"])
        self.assertEqual(payload["state"], "failed")
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["stage2"], {"skipped": True, "reason": "Stage 1 failed"})
        self.assertEqual(self.rows("SELECT passed FROM verifications"), [(0,)])
        self.assertEqual(self.rows("SELECT * FROM critic_reviews"), [])

    def test_dirty_worktree_never_invokes_critic(self) -> None:
        task = self._task()
        worktree = Path(task["worktree"])
        self.commit_change(worktree, "src/helper.py")
        (worktree / "src" / "scratch.py").write_text("x = 1\n", encoding="utf-8")
        critic = self._approve()
        payload, _ = self._gate(critic)
        self.assertEqual(critic.call_count, 0)
        self.assertEqual(payload["state"], "failed")

    def test_acceptance_and_critic_overlap(self) -> None:
        task = self._task()
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        barrier = threading.Barrier(2, timeout=10)
        real_verify = mcp_server.run_verification
        spans: dict[str, tuple[float, float]] = {}

        def verify(t, **kwargs):
            if t.acceptance_cmd is None:  # fast pre-check runs alone, before the critic exists
                return real_verify(t, **kwargs)
            start = time.monotonic()
            barrier.wait()  # only passes when the critic call is in flight at the same moment
            report = real_verify(t, **kwargs)
            spans["acceptance"] = (start, time.monotonic())
            return report

        def fake_critic(t, **kwargs):
            start = time.monotonic()
            barrier.wait()
            spans["critic"] = (start, time.monotonic())
            return self.critic_report(t, kwargs)

        with mock.patch.object(mcp_server, "run_verification", side_effect=verify):
            payload, is_error = self._gate(mock.Mock(side_effect=fake_critic))
        self.assertFalse(is_error, payload)
        self.assertFalse(barrier.broken)
        a_start, a_end = spans["acceptance"]
        c_start, c_end = spans["critic"]
        self.assertLess(max(a_start, c_start), min(a_end, c_end))
        self.assertEqual(payload["state"], "ready_to_merge")

    def test_acceptance_failure_with_critic_approve_fails_closed(self) -> None:
        task = self._task(acceptance_exit=1)
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        critic = self._approve()
        payload, is_error = self._gate(critic)
        self.assertFalse(is_error, payload)
        self.assertEqual(critic.call_count, 1)
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertFalse(payload["stage1"]["passed"])
        self.assertEqual(payload["state"], "failed")
        self.assertFalse(payload["passed"])
        self.assertTrue(payload["parallel_review"])
        self.assertEqual(self.rows("SELECT state FROM tasks WHERE task_id = 'task-one'"), [("failed",)])
        self.assertEqual(self.rows("SELECT passed FROM verifications"), [(0,)])
        self.assertEqual(self.rows("SELECT verdict FROM critic_reviews"), [("approve",)])

    def test_both_pass_reaches_ready_to_merge_and_persists_both_receipts(self) -> None:
        task = self._task()
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        critic = self._approve()
        payload, is_error = self._gate(critic, reviewer="codex")
        self.assertFalse(is_error, payload)
        self.assertTrue(payload["passed"])
        self.assertTrue(payload["parallel_review"])
        self.assertEqual(payload["state"], "ready_to_merge")
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertIn("acceptance", {c["name"] for c in payload["stage1"]["checks"]})
        self.assertEqual(self.rows("SELECT task_id, passed FROM verifications"), [("task-one", 1)])
        self.assertEqual(
            self.rows("SELECT task_id, round_num, verdict FROM critic_reviews"), [("task-one", 1, "approve")],
        )
        receipt = json.loads(Path(payload["receipt_path"]).read_text(encoding="utf-8"))
        self.assertIn("verify", receipt)
        self.assertIn("review", receipt)
        self.assertTrue(receipt["verify"]["passed"])
        self.assertEqual(receipt["review"]["verdict"], "approve")

    def test_critic_blocker_with_passing_acceptance_does_not_merge(self) -> None:
        task = self._task()
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        critic = mock.Mock(side_effect=lambda t, **kw: self.critic_report(t, kw, verdict="changes_requested"))
        payload, _ = self._gate(critic)
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["state"], "running")

    def test_critic_crash_after_passing_stage1_needs_you(self) -> None:
        task = self._task()
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        payload, is_error = self._gate(mock.Mock(side_effect=RuntimeError("boom")))
        self.assertTrue(is_error)
        self.assertIn("boom", payload["error"])
        self.assertEqual(payload["state"], "needs_you")
        self.assertTrue(payload["stage1"]["passed"])
        self.assertEqual(self.rows("SELECT passed FROM verifications"), [(1,)])

    def test_default_stays_sequential(self) -> None:
        task = self._task()
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        with mock.patch.object(mcp_server, "run_critic_review", self._approve()):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        self.assertNotIn("parallel_review", payload)
        self.assertEqual(payload["state"], "ready_to_merge")

    def test_tier1_ignores_parallel_review(self) -> None:
        task = self._task(tier=1)
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        critic = self._approve()
        payload, is_error = self._gate(critic)
        self.assertFalse(is_error, payload)
        self.assertEqual(critic.call_count, 0)
        self.assertNotIn("parallel_review", payload)
        self.assertEqual(payload["state"], "ready_to_merge")

    def test_schema_exposes_parallel_review_and_status_options(self) -> None:
        by_name = {t["name"]: t["inputSchema"] for t in mcp_server.TOOL_DEFINITIONS}
        self.assertEqual(by_name["pitloop_gate"]["properties"]["parallel_review"]["type"], "boolean")
        self.assertIs(by_name["pitloop_gate"]["properties"]["parallel_review"]["default"], False)
        props = by_name["pitloop_status"]["properties"]
        self.assertIs(props["include_stale"]["default"], True)
        self.assertEqual(props["stale_hours"]["default"], 48)


class StaleStatusTests(McpTestCase):
    def _seed(self) -> None:
        repo = self.make_repo()
        for task_id in ("old-ready", "new-ready", "old-needs-you", "old-failed"):
            self.dispatch_task(repo, task_id=task_id)
        old = "2020-01-01T00:00:00Z"
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            for task_id, state, stamp in (
                ("old-ready", "ready_to_merge", old),
                ("new-ready", "ready_to_merge", "2999-01-01T00:00:00Z"),
                ("old-needs-you", "needs_you", old),
                ("old-failed", "failed", old),
            ):
                conn.execute("UPDATE tasks SET state = ?, updated_at = ? WHERE task_id = ?", (state, stamp, task_id))

    def _status(self, **args: object) -> dict:
        with mock.patch.object(mcp_server, "inspect_executor_pool", return_value=[]):
            payload, is_error = self.call("pitloop_status", args)
        self.assertFalse(is_error, payload)
        return payload

    def test_default_includes_everything_and_reports_stale_count(self) -> None:
        self._seed()
        payload = self._status()
        self.assertEqual(len(payload["tasks"]), 4)
        self.assertEqual(payload["stale_ready_count"], 1)
        self.assertNotIn("stale_ready_hidden", payload)

    def test_include_stale_false_hides_only_old_ready_to_merge(self) -> None:
        self._seed()
        payload = self._status(include_stale=False)
        self.assertEqual(
            sorted(t["task_id"] for t in payload["tasks"]), ["new-ready", "old-failed", "old-needs-you"],
        )
        self.assertEqual(payload["stale_ready_count"], 1)
        self.assertEqual(payload["stale_ready_hidden"], 1)
        self.assertEqual(payload["counts"]["ready_to_merge"], 2)  # counts stay a true total

    def test_stale_hours_threshold_is_respected(self) -> None:
        self._seed()
        payload = self._status(include_stale=False, stale_hours=10_000_000)
        self.assertEqual(payload["stale_ready_count"], 0)
        self.assertEqual(payload["stale_ready_hidden"], 0)
        self.assertEqual(len(payload["tasks"]), 4)

    def test_no_database_reports_zero_stale(self) -> None:
        payload = self._status()
        self.assertEqual(payload["stale_ready_count"], 0)

    def test_pool_status_flags_reclaimable_slots(self) -> None:
        repo = self.make_repo()
        self.dispatch_task(repo, task_id="busy-task")
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "UPDATE tasks SET state = 'needs_you', herdr_pane_id = 'w1:p2' WHERE task_id = 'busy-task'",
            )
        base = {"session": "s", "tab_id": "t1", "tab_label": "executor-sessions", "free": False,
                "agent": "claude", "reserved": False}
        slots = [
            {**base, "pane_id": "w1:p1", "agent_status": "idle"},
            {**base, "pane_id": "w1:p2", "agent_status": "idle"},
            {**base, "pane_id": "w1:p3", "agent_status": "working"},
        ]
        with mock.patch.object(mcp_server, "inspect_executor_pool", return_value=slots):
            payload, _ = self.call("pitloop_status", {})
        flags = {s["pane_id"]: s["reclaimable"] for s in payload["pool"]["slots"]}
        self.assertEqual(flags, {"w1:p1": True, "w1:p2": False, "w1:p3": False})


def slot(pane_id: str, *, status: str = "idle", agent: str | None = "claude", free: bool = False,
         reserved: bool = False) -> dict:
    return {"session": "s", "tab_id": "t1", "tab_label": "executor-sessions", "pane_id": pane_id,
            "free": free, "agent": agent, "agent_status": status, "reserved": reserved, "title": ""}


class ReclaimPredicateTests(unittest.TestCase):
    def test_reclaimable_matrix(self) -> None:
        cases = [
            ("idle, no task", slot("p"), {}, True),
            ("done, no task", slot("p", status="done"), {}, True),
            ("idle, ready_to_merge", slot("p"), {"p": ["ready_to_merge"]}, True),
            ("idle, archived and ready", slot("p"), {"p": ["archived", "ready_to_merge"]}, True),
            ("working, no task", slot("p", status="working"), {}, False),
            ("blocked", slot("p", status="blocked"), {}, False),
            ("unknown status", slot("p", status="unknown"), {}, False),
            ("idle, running", slot("p"), {"p": ["running"]}, False),
            ("idle, verifying", slot("p"), {"p": ["verifying"]}, False),
            ("idle, reviewing", slot("p"), {"p": ["reviewing"]}, False),
            ("idle, needs_you", slot("p"), {"p": ["needs_you"]}, False),
            ("idle, mixed with live task", slot("p"), {"p": ["ready_to_merge", "running"]}, False),
            ("idle, held", slot("p"), {"p": ["held"]}, False),
            ("reserved", slot("p", reserved=True), {}, False),
            ("shell already free", slot("p", agent=None, free=True), {}, False),
            ("bindings unreadable", slot("p"), None, False),
            ("not from a pool tab", {**slot("p"), "tab_id": ""}, {}, False),
        ]
        for label, pane, states, expected in cases:
            with self.subTest(label):
                self.assertIs(is_slot_reclaimable(pane, states), expected)

    def test_annotate_adds_flag_without_mutating_input(self) -> None:
        original = slot("p")
        annotated = annotate_reclaimable([original], {})
        self.assertTrue(annotated[0]["reclaimable"])
        self.assertNotIn("reclaimable", original)

    def test_load_pane_task_states_reads_db_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "x.db"
            self.assertIsNone(load_pane_task_states(db))  # missing file
            with contextlib.closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("CREATE TABLE tasks (herdr_pane_id TEXT, state TEXT)")
                conn.executemany("INSERT INTO tasks VALUES (?, ?)", [
                    ("p1", "running"), ("p1", "archived"), ("p2", "ready_to_merge"), (None, "queued"), ("", "queued"),
                ])
            self.assertEqual(load_pane_task_states(db), {"p1": ["running", "archived"], "p2": ["ready_to_merge"]})
            bad = Path(tmp) / "bad.db"
            bad.write_text("not sqlite", encoding="utf-8")
            self.assertIsNone(load_pane_task_states(bad))


class FakePool:
    """Mutable pane state plus a runner that records commands and honours /exit."""

    def __init__(self, panes: list[dict]) -> None:
        self.panes = {p["pane_id"]: dict(p) for p in panes}
        self.sent: list[list[str]] = []

    def inspect(self, **_kw):
        return [dict(p) for p in self.panes.values()]

    def runner(self, cmd, **_kw):
        self.sent.append(list(cmd))
        if cmd[:2] == ["herdr", "--session"] and cmd[3:5] == ["pane", "run"] and cmd[6] == "/exit":
            self.panes[cmd[5]].update(agent=None, agent_status="unknown", free=True)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def exits(self) -> list[str]:
        return [c[5] for c in self.sent if c[3:5] == ["pane", "run"] and c[6] == "/exit"]


class ReclaimBehaviourTests(unittest.TestCase):
    def _backend(self, pool: FakePool, states, **kw) -> ExecutorPoolBackend:
        return ExecutorPoolBackend(
            tab_substr="executor-sessions", runner=pool.runner, pane_task_states_fn=lambda: states,
            ocx_argv_builder=lambda pane: ["ocx2", "run", "task-001"], auto_split=False, **kw,
        )

    def _launch(self, backend: ExecutorPoolBackend, pool: FakePool):
        plan = LaunchPlan(executor="claude", model="m", argv=("claude",), env={}, cwd="/w",
                          herdr_kind="claude", herdr_args=())
        with mock.patch("ocx.herdr.inspect_executor_pool", side_effect=pool.inspect):
            return backend.launch(plan, task_id="task-001")

    def test_reclaim_helper_exits_only_safe_panes(self) -> None:
        pool = FakePool([
            slot("p1", status="working"), slot("p2"), slot("p3"), slot("p4", status="done"),
        ])
        states = {"p2": ["needs_you"], "p3": ["archived"], "p4": ["running"]}
        with mock.patch("ocx.herdr.inspect_executor_pool", side_effect=pool.inspect):
            results = reclaim_idle_pool_slots(
                pane_task_states=states, tab_substr="executor-sessions", limit=10,
                runner=pool.runner, wait_sec=0,
            )
        self.assertEqual(pool.exits(), ["p3"])
        self.assertEqual([(r["pane_id"], r["reclaimed"]) for r in results], [("p3", True)])
        self.assertFalse(any("close" in c for c in pool.sent))

    def test_unreadable_bindings_reclaim_nothing(self) -> None:
        pool = FakePool([slot("p1")])
        with mock.patch("ocx.herdr.inspect_executor_pool", side_effect=pool.inspect):
            self.assertEqual(reclaim_idle_pool_slots(pane_task_states=None, runner=pool.runner, wait_sec=0), [])
        self.assertEqual(pool.sent, [])

    def test_pane_that_starts_working_before_exit_is_left_alone(self) -> None:
        pool = FakePool([slot("p1")])
        calls = {"n": 0}

        def inspect(**kw):
            calls["n"] += 1
            if calls["n"] > 1:  # the fresh re-check sees the agent working again
                pool.panes["p1"]["agent_status"] = "working"
            return pool.inspect()

        with mock.patch("ocx.herdr.inspect_executor_pool", side_effect=inspect):
            results = reclaim_idle_pool_slots(pane_task_states={}, runner=pool.runner, wait_sec=0)
        self.assertEqual(pool.exits(), [])
        self.assertEqual(results[0]["reason"], "no_longer_reclaimable")

    def test_launch_reclaims_idle_finished_slot_when_pool_is_full(self) -> None:
        pool = FakePool([slot("p1", status="working"), slot("p2"), slot("p3")])
        states = {"p2": ["needs_you"], "p3": ["ready_to_merge"]}
        handle = self._launch(self._backend(pool, states), pool)
        self.assertEqual(handle.pane_id, "p3")
        self.assertEqual(pool.exits(), ["p3"])
        run_cmds = [c for c in pool.sent if c[3:5] == ["pane", "run"]]
        self.assertEqual([c[5] for c in run_cmds], ["p3", "p3"])  # /exit, then the launch line
        self.assertEqual(run_cmds[0][6], "/exit")

    def test_launch_never_touches_working_or_needs_you_panes(self) -> None:
        pool = FakePool([slot("p1", status="working"), slot("p2")])
        with self.assertRaises(BackendError):
            self._launch(self._backend(pool, {"p2": ["needs_you"]}), pool)
        self.assertEqual(pool.sent, [])

    def test_reclaim_can_be_disabled(self) -> None:
        pool = FakePool([slot("p1")])
        with self.assertRaises(BackendError):
            self._launch(self._backend(pool, {}, reclaim=False), pool)
        self.assertEqual(pool.exits(), [])

    def test_prefers_already_free_shell_over_reclaim(self) -> None:
        pool = FakePool([slot("p1"), slot("p2", agent=None, free=True, status="unknown")])
        handle = self._launch(self._backend(pool, {}), pool)
        self.assertEqual(handle.pane_id, "p2")
        self.assertEqual(pool.exits(), [])


class ReclaimDatabaseResolutionTests(unittest.TestCase):
    """The pane bindings must come from the right database, and unreadable means hands off."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _db(self, name: str, rows: list[tuple[str, str]]) -> Path:
        path = self.tmp / name
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("CREATE TABLE tasks (herdr_pane_id TEXT, state TEXT)")
            conn.executemany("INSERT INTO tasks VALUES (?, ?)", rows)
        return path

    def _plan(self, **env: str) -> LaunchPlan:
        return LaunchPlan(executor="claude", model="m", argv=("claude",), env=dict(env), cwd="/w",
                          herdr_kind="claude", herdr_args=())

    def _launch(self, pool: FakePool, plan: LaunchPlan, **kw):
        backend = ExecutorPoolBackend(
            tab_substr="executor-sessions", runner=pool.runner, auto_split=False,
            ocx_argv_builder=lambda pane: ["ocx2", "run", "task-001"], **kw,
        )
        with mock.patch("ocx.herdr.inspect_executor_pool", side_effect=pool.inspect):
            return backend.launch(plan, task_id="task-001")

    def test_explicit_db_path_protects_needs_you_task(self) -> None:
        db = self._db("custom.db", [("p1", "needs_you")])
        pool = FakePool([slot("p1")])
        with self.assertRaises(BackendError):
            self._launch(pool, self._plan(), db_path=db)
        self.assertEqual(pool.exits(), [])

    def test_plan_env_db_path_protects_needs_you_task(self) -> None:
        db = self._db("worker.db", [("p1", "needs_you")])
        pool = FakePool([slot("p1")])
        with self.assertRaises(BackendError):
            self._launch(pool, self._plan(OCX_DB_PATH=str(db)))
        self.assertEqual(pool.exits(), [])

    def test_plan_env_db_path_allows_reclaim_when_task_is_done(self) -> None:
        db = self._db("worker.db", [("p1", "ready_to_merge")])
        pool = FakePool([slot("p1")])
        handle = self._launch(pool, self._plan(OCX_DB_PATH=str(db)))
        self.assertEqual(handle.pane_id, "p1")
        self.assertEqual(pool.exits(), ["p1"])

    def test_explicit_db_path_wins_over_plan_env(self) -> None:
        protected = self._db("explicit.db", [("p1", "running")])
        permissive = self._db("env.db", [])
        pool = FakePool([slot("p1")])
        with self.assertRaises(BackendError):
            self._launch(pool, self._plan(OCX_DB_PATH=str(permissive)), db_path=protected)
        self.assertEqual(pool.exits(), [])

    def test_missing_db_fails_closed(self) -> None:
        pool = FakePool([slot("p1")])
        with self.assertRaises(BackendError):
            self._launch(pool, self._plan(), db_path=self.tmp / "absent.db")
        self.assertEqual(pool.exits(), [])

    def test_unreadable_db_fails_closed(self) -> None:
        bad = self.tmp / "bad.db"
        bad.write_text("not sqlite", encoding="utf-8")
        pool = FakePool([slot("p1")])
        with self.assertRaises(BackendError):
            self._launch(pool, self._plan(OCX_DB_PATH=str(bad)))
        self.assertEqual(pool.exits(), [])

    def test_task_moving_to_needs_you_before_exit_aborts_reclaim(self) -> None:
        pool = FakePool([slot("p1")])
        reads = {"n": 0}

        def states():
            reads["n"] += 1
            # First read (the scan) sees a finished task; the final pre-/exit read sees needs_you.
            return {"p1": ["ready_to_merge" if reads["n"] == 1 else "needs_you"]}

        with mock.patch("ocx.herdr.inspect_executor_pool", side_effect=pool.inspect):
            results = reclaim_idle_pool_slots(
                pane_task_states_fn=states, runner=pool.runner, wait_sec=0,
            )
        self.assertGreaterEqual(reads["n"], 2)
        self.assertEqual(pool.exits(), [])
        self.assertEqual(results[0]["reason"], "no_longer_reclaimable")

    def test_bindings_becoming_unreadable_before_exit_aborts_reclaim(self) -> None:
        pool = FakePool([slot("p1")])
        reads = {"n": 0}

        def states():
            reads["n"] += 1
            return {} if reads["n"] == 1 else None

        with mock.patch("ocx.herdr.inspect_executor_pool", side_effect=pool.inspect):
            reclaim_idle_pool_slots(pane_task_states_fn=states, runner=pool.runner, wait_sec=0)
        self.assertEqual(pool.exits(), [])


if __name__ == "__main__":
    unittest.main()
