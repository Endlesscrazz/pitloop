"""Behavioral tests for cross-vendor quota failover and the worker watchdog."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Any
import unittest

from ocx.loop_engine import (
    EnvelopeValidationError,
    GoalEnvelope,
    LoopTaskSpec,
    check_worker_watchdog,
    executor_vendor_family,
    list_failover_checkpoints,
    load_goal_envelope_toml,
    record_failover_checkpoint,
    run_unattended_loop,
    select_failover_executor,
    validate_goal_envelope,
)
from ocx.schema import SQLITE_DDL

QUOTA_429 = {"exit_code": 1, "stderr": "HTTP 429: rate limit reached for this account"}


def _make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(SQLITE_DDL)
    return conn


def _envelope(
    *,
    executor: str = "claude",
    failover: tuple[str, ...] = (),
    watchdog: float = 0.0,
    max_fix_rounds: int = 2,
) -> GoalEnvelope:
    task = LoopTaskSpec(
        task_id="t1",
        goal="Implement module behavior cleanly",
        allowed_paths=("src/mod_a.py",),
        acceptance_cmd="python3 -m unittest",
        executor=executor,
    )
    return GoalEnvelope(
        goal_id="failover-goal",
        title="Failover goal",
        project="demo-repo",
        repo_root="/tmp/demo-repo",
        wave_branch="wave/failover-goal",
        base_sha="abc1234",
        spend_cap_usd=10.0,
        wall_clock_sec=6 * 3600.0,
        max_fix_rounds=max_fix_rounds,
        max_consecutive_failures=3,
        hook_set_hash="hookhash-v1",
        tasks=(task,),
        failover_executors=failover,
        worker_watchdog_sec=watchdog,
    )


class _Harness:
    """Deterministic fake worker, verifier, and merger that record every call."""

    def __init__(self, behavior: dict[str, dict[str, Any]], default: dict[str, Any] | None = None):
        self.behavior = behavior
        self.default = default or {"exit_code": 0, "stdout": "done", "tree_hash": "tree-ok"}
        self.worker_calls: list[tuple[str, int, str | None]] = []
        self.verified: list[str] = []
        self.merged: list[tuple[str, str]] = []

    def worker(self, task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict[str, Any]:
        self.worker_calls.append((task.executor, round_num, feedback))
        return dict(self.behavior.get(task.executor, self.default))

    def verify(self, task: LoopTaskSpec) -> dict[str, Any]:
        self.verified.append(task.executor)
        return {"passed": True}

    def merge(self, task: LoopTaskSpec, branch: str) -> tuple[bool, str]:
        self.merged.append((task.executor, branch))
        return True, "merged"

    def run(self, conn: sqlite3.Connection, envelope: GoalEnvelope, **kwargs: Any) -> dict[str, Any]:
        return run_unattended_loop(
            conn,
            envelope,
            worker_fn=self.worker,
            verify_fn=self.verify,
            merge_fn=self.merge,
            **kwargs,
        )


class VendorHelperTests(unittest.TestCase):
    def test_vendor_family_normalization(self) -> None:
        for name in ("claude", "Sonnet", "OPUS", "haiku"):
            self.assertEqual(executor_vendor_family(name), "anthropic")
        for name in ("codex", "gpt", "openai"):
            self.assertEqual(executor_vendor_family(name), "openai")
        for name in ("gemini", "agy", "antigravity"):
            self.assertEqual(executor_vendor_family(name), "google")
        self.assertEqual(executor_vendor_family("  Custom-X "), "custom-x")

    def test_select_skips_same_family_and_tried(self) -> None:
        chain = ("sonnet", "codex", "gemini")
        self.assertEqual(select_failover_executor("claude", chain, ["claude"]), "codex")
        self.assertEqual(select_failover_executor("codex", chain, ["claude", "codex"]), "gemini")
        self.assertIsNone(select_failover_executor("gemini", chain, ["claude", "codex", "gemini"]))
        self.assertIsNone(select_failover_executor("claude", ("opus", "haiku"), ["claude"]))
        self.assertIsNone(select_failover_executor("claude", (), ["claude"]))

    def test_watchdog_helper_is_pure_and_disabled_by_default(self) -> None:
        self.assertEqual(check_worker_watchdog(0.0, 100.0, 0.0), (False, 0.0))
        self.assertEqual(check_worker_watchdog(0.0, 100.0, -1.0), (False, 0.0))
        self.assertEqual(check_worker_watchdog(100.0, 50.0, 60.0), (False, 0.0))
        self.assertEqual(check_worker_watchdog(0.0, 59.0, 60.0), (False, 59.0))
        self.assertEqual(check_worker_watchdog(0.0, 60.0, 60.0), (True, 60.0))


class CheckpointTableTests(unittest.TestCase):
    def test_table_created_idempotently_on_legacy_db(self) -> None:
        conn = _make_db()
        self.assertEqual(list_failover_checkpoints(conn, "run-x"), [])
        self.assertEqual(list_failover_checkpoints(conn, "run-x"), [])
        record_failover_checkpoint(
            conn,
            run_id="run-x",
            task_id="t1",
            round_num=1,
            from_executor="claude",
            to_executor="codex",
            reason="quota_exceeded",
            last_tree_hash="abc",
            feedback="resume",
        )
        record_failover_checkpoint(
            conn,
            run_id="run-x",
            task_id="t2",
            round_num=1,
            from_executor="claude",
            to_executor="gemini",
            reason="quota_exceeded",
        )
        rows = list_failover_checkpoints(conn, "run-x")
        self.assertEqual([r["task_id"] for r in rows], ["t1", "t2"])
        self.assertEqual(rows[0]["last_tree_hash"], "abc")
        self.assertIsNone(rows[1]["feedback"])
        self.assertEqual(len(list_failover_checkpoints(conn, "run-x", task_id="t2")), 1)
        self.assertEqual(list_failover_checkpoints(conn, "other-run"), [])


class QuotaFailoverTests(unittest.TestCase):
    def test_claude_429_fails_over_to_codex_and_merges(self) -> None:
        conn = _make_db()
        harness = _Harness({"claude": {**QUOTA_429, "tree_hash": "tree-1"}})
        summary = harness.run(conn, _envelope(failover=("codex", "gemini")))

        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["merged_tasks"], ["t1"])
        self.assertEqual(summary["parked_tasks"], {})
        self.assertEqual([c[0] for c in harness.worker_calls], ["claude", "codex"])
        # Failover retry does not consume a fix round.
        self.assertEqual([c[1] for c in harness.worker_calls], [1, 1])
        self.assertIn("quota", harness.worker_calls[1][2].lower())
        self.assertEqual(harness.verified, ["codex"])
        self.assertEqual(harness.merged, [("codex", "wave/failover-goal")])

        self.assertEqual(len(summary["failovers"]), 1)
        record = summary["failovers"][0]
        self.assertEqual(record["from_executor"], "claude")
        self.assertEqual(record["to_executor"], "codex")
        self.assertEqual(record["round_num"], 1)
        self.assertEqual(record["last_tree_hash"], "tree-1")
        self.assertIn("quota_exceeded", record["reason"])
        rows = conn.execute(
            "SELECT run_id, task_id FROM loop_failover_checkpoints"
        ).fetchall()
        self.assertEqual(rows, [(summary["run_id"], "t1")])
        self.assertFalse(any(b.get("tripped") for b in summary["breakers"]))

    def test_envelope_tasks_are_not_mutated(self) -> None:
        conn = _make_db()
        envelope = _envelope(failover=("codex",))
        _Harness({"claude": QUOTA_429}).run(conn, envelope)
        self.assertEqual(envelope.tasks[0].executor, "claude")

    def test_same_vendor_candidate_is_skipped(self) -> None:
        conn = _make_db()
        harness = _Harness({"claude": QUOTA_429})
        summary = harness.run(conn, _envelope(failover=("sonnet", "codex")))
        self.assertEqual([c[0] for c in harness.worker_calls], ["claude", "codex"])
        self.assertEqual(summary["merged_tasks"], ["t1"])
        self.assertEqual(summary["failovers"][0]["to_executor"], "codex")

    def test_chain_walks_to_third_vendor(self) -> None:
        conn = _make_db()
        harness = _Harness({"claude": QUOTA_429, "codex": QUOTA_429})
        summary = harness.run(conn, _envelope(failover=("codex", "gemini")))
        self.assertEqual([c[0] for c in harness.worker_calls], ["claude", "codex", "gemini"])
        self.assertEqual(summary["merged_tasks"], ["t1"])
        self.assertEqual(
            [(f["from_executor"], f["to_executor"]) for f in summary["failovers"]],
            [("claude", "codex"), ("codex", "gemini")],
        )

    def test_exhausted_chain_trips_hard_breaker_and_parks(self) -> None:
        conn = _make_db()
        harness = _Harness({"claude": QUOTA_429, "codex": QUOTA_429})
        summary = harness.run(conn, _envelope(failover=("codex",)))
        self.assertEqual([c[0] for c in harness.worker_calls], ["claude", "codex"])
        self.assertEqual(summary["merged_tasks"], [])
        self.assertIn("t1", summary["parked_tasks"])
        self.assertIn("quota_exceeded", summary["parked_tasks"]["t1"])
        self.assertIn("failover chain exhausted", summary["parked_tasks"]["t1"])
        tripped = [b for b in summary["breakers"] if b.get("tripped")]
        self.assertTrue(any(b["breaker_kind"] == "quota_exceeded" for b in tripped))
        self.assertEqual(len(summary["failovers"]), 1)
        self.assertEqual(harness.merged, [])

    def test_same_family_only_chain_is_exhausted_immediately(self) -> None:
        conn = _make_db()
        harness = _Harness({"claude": QUOTA_429})
        summary = harness.run(conn, _envelope(failover=("sonnet", "opus")))
        self.assertEqual([c[0] for c in harness.worker_calls], ["claude"])
        self.assertIn("failover chain exhausted", summary["parked_tasks"]["t1"])
        self.assertEqual(summary["failovers"], [])

    def test_failover_works_with_single_fix_round(self) -> None:
        conn = _make_db()
        harness = _Harness({"claude": QUOTA_429})
        summary = harness.run(conn, _envelope(failover=("codex",), max_fix_rounds=1))
        self.assertEqual(summary["merged_tasks"], ["t1"])

    def test_empty_failover_preserves_legacy_hard_trip(self) -> None:
        conn = _make_db()
        harness = _Harness({"claude": QUOTA_429})
        summary = harness.run(conn, _envelope())
        self.assertEqual([c[0] for c in harness.worker_calls], ["claude"])
        self.assertEqual(
            summary["parked_tasks"]["t1"], "quota_exceeded: non-retryable worker failure"
        )
        self.assertEqual(summary["failovers"], [])
        tripped = [b for b in summary["breakers"] if b.get("tripped")]
        self.assertTrue(any(b["breaker_kind"] == "quota_exceeded" for b in tripped))

    def test_worker_reported_executor_counts_as_tried(self) -> None:
        conn = _make_db()
        harness = _Harness({"auto": {**QUOTA_429, "executor": "claude"}})
        summary = harness.run(conn, _envelope(executor="auto", failover=("sonnet", "codex")))
        self.assertEqual([c[0] for c in harness.worker_calls], ["auto", "codex"])
        self.assertEqual(summary["failovers"][0]["from_executor"], "claude")
        self.assertEqual(summary["merged_tasks"], ["t1"])


class FailoverFeedbackTests(unittest.TestCase):
    def test_failover_preserves_unresolved_critic_feedback(self) -> None:
        conn = _make_db()
        seen: list[tuple[str, int, str | None]] = []

        def worker(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict[str, Any]:
            seen.append((task.executor, round_num, feedback))
            if task.executor == "claude" and round_num == 2:
                return dict(QUOTA_429, tree_hash="tree-r2")
            return {"exit_code": 0, "stdout": "done", "tree_hash": f"tree-{round_num}"}

        critic_calls: list[tuple[str, int]] = []

        def critic(task: LoopTaskSpec, round_num: int) -> dict[str, Any]:
            critic_calls.append((task.executor, round_num))
            if round_num == 1:
                return {
                    "verdict": "changes_requested",
                    "summary": "needs fixes",
                    "blockers": [{"category": "bug", "title": "UNIQUE-R1-FINDING-XYZ"}],
                }
            return {"verdict": "approve"}

        summary = run_unattended_loop(
            conn,
            _envelope(failover=("codex",)),
            worker_fn=worker,
            verify_fn=lambda task: {"passed": True},
            critic_fn=critic,
            merge_fn=lambda task, branch: (True, "ok"),
        )
        self.assertEqual(summary["merged_tasks"], ["t1"])
        self.assertEqual([(s[0], s[1]) for s in seen], [("claude", 1), ("claude", 2), ("codex", 2)])
        codex_feedback = seen[2][2] or ""
        self.assertIn("UNIQUE-R1-FINDING-XYZ", codex_feedback)
        self.assertIn("quota", codex_feedback.lower())
        self.assertLess(codex_feedback.lower().index("quota"), codex_feedback.index("UNIQUE-R1"))
        checkpoint = summary["failovers"][0]
        self.assertEqual(checkpoint["round_num"], 2)
        self.assertIn("UNIQUE-R1-FINDING-XYZ", checkpoint["feedback"])
        self.assertEqual(critic_calls, [("claude", 1), ("codex", 2)])

    def test_failover_without_prior_feedback_has_only_takeover_notice(self) -> None:
        conn = _make_db()
        harness = _Harness({"claude": QUOTA_429})
        harness.run(conn, _envelope(failover=("codex",)))
        self.assertNotIn("Unresolved feedback", harness.worker_calls[1][2])


class GoalTomlTests(unittest.TestCase):
    def _load(self, extra: str) -> GoalEnvelope:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "goal.toml"
            path.write_text(
                'goal_id = "g1"\n'
                'wave_branch = "wave/g1"\n'
                "spend_cap_usd = 5\n"
                f"{extra}\n"
                "[[tasks]]\n"
                'task_id = "t1"\n'
                'goal = "Do work"\n'
                'allowed_paths = ["src/a.py"]\n'
                'acceptance_cmd = "pytest"\n',
                encoding="utf-8",
            )
            return load_goal_envelope_toml(path, base_sha="abc1234", hook_set_hash="h1")

    def test_defaults_are_backward_compatible(self) -> None:
        env = self._load("")
        self.assertEqual(env.failover_executors, ())
        self.assertEqual(env.worker_watchdog_sec, 0.0)
        validate_goal_envelope(env)

    def test_parses_failover_and_watchdog(self) -> None:
        env = self._load('failover_executors = ["codex", "gemini"]\nworker_watchdog_sec = 90')
        self.assertEqual(env.failover_executors, ("codex", "gemini"))
        self.assertEqual(env.worker_watchdog_sec, 90.0)
        validate_goal_envelope(env)

    def test_rejects_negative_watchdog(self) -> None:
        with self.assertRaises(EnvelopeValidationError):
            validate_goal_envelope(self._load("worker_watchdog_sec = -1"))
        with self.assertRaises(EnvelopeValidationError):
            validate_goal_envelope(_envelope(watchdog=-5.0))

    def test_rejects_bad_failover_lists(self) -> None:
        for bad in ('failover_executors = "codex"', 'failover_executors = ["codex", ""]',
                    "failover_executors = [1]"):
            with self.assertRaises(EnvelopeValidationError):
                self._load(bad)

    def test_rejects_non_numeric_watchdog(self) -> None:
        with self.assertRaises(EnvelopeValidationError):
            self._load('worker_watchdog_sec = "fast"')


class WatchdogTests(unittest.TestCase):
    def _run(self, *, stall_rounds: int, watchdog: float = 60.0, worker_extra: dict | None = None):
        conn = _make_db()
        now = [0.0]
        calls: list[int] = []

        def worker(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict[str, Any]:
            calls.append(round_num)
            if round_num <= stall_rounds:
                now[0] += 120.0
                return {"exit_code": 0, "stdout": "", **(worker_extra or {})}
            now[0] += 5.0
            return {"exit_code": 0, "stdout": "done", "tree_hash": "tree-ok"}

        merged: list[str] = []

        def merge(task: LoopTaskSpec, branch: str) -> tuple[bool, str]:
            merged.append(task.task_id)
            return True, "ok"

        summary = run_unattended_loop(
            conn,
            _envelope(watchdog=watchdog),
            worker_fn=worker,
            verify_fn=lambda task: {"passed": True},
            merge_fn=merge,
            clock=lambda: now[0],
        )
        return summary, calls, merged

    def test_stalled_worker_is_retried_then_merges(self) -> None:
        summary, calls, merged = self._run(stall_rounds=1)
        self.assertEqual(calls, [1, 2])
        self.assertEqual(merged, ["t1"])
        self.assertEqual(summary["merged_tasks"], ["t1"])

    def test_persistent_stall_parks_with_watchdog_reason(self) -> None:
        summary, calls, merged = self._run(stall_rounds=5)
        self.assertEqual(calls, [1, 2])
        self.assertEqual(merged, [])
        self.assertIn("watchdog_timeout", summary["parked_tasks"]["t1"])

    def test_explicit_stalled_flag_triggers_without_clock_movement(self) -> None:
        summary, calls, _ = self._run(stall_rounds=5, worker_extra={"stalled": True})
        self.assertEqual(calls, [1, 2])
        self.assertIn("watchdog_timeout", summary["parked_tasks"]["t1"])

    def test_slow_worker_that_made_progress_is_not_stalled(self) -> None:
        conn = _make_db()
        now = [0.0]

        def worker(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict[str, Any]:
            now[0] += 120.0
            return {"exit_code": 0, "stdout": "work", "tree_hash": "tree-ok"}

        summary = run_unattended_loop(
            conn,
            _envelope(watchdog=60.0),
            worker_fn=worker,
            verify_fn=lambda task: {"passed": True},
            merge_fn=lambda task, branch: (True, "ok"),
            clock=lambda: now[0],
        )
        self.assertEqual(summary["merged_tasks"], ["t1"])

    def _run_heartbeat(self, heartbeat, *, clock, wall_clock_fn=None):
        conn = _make_db()
        extra = {} if wall_clock_fn is None else {"wall_clock_fn": wall_clock_fn}
        return run_unattended_loop(
            conn,
            _envelope(watchdog=60.0),
            worker_fn=lambda task, round_num, feedback: {
                "exit_code": 0, "stdout": "", **heartbeat(),
            },
            verify_fn=lambda task: {"passed": True},
            merge_fn=lambda task, branch: (True, "ok"),
            clock=clock,
            **extra,
        )

    def test_heartbeat_epoch_compares_against_wall_clock_with_fake_clocks(self) -> None:
        wall = [1_700_000_000.0]
        summary = self._run_heartbeat(
            lambda: {"last_heartbeat_epoch": wall[0] - 120.0},
            clock=lambda: 5.0,
            wall_clock_fn=lambda: wall[0],
        )
        self.assertIn("watchdog_timeout", summary["parked_tasks"]["t1"])

    def test_heartbeat_epoch_with_real_monotonic_clock_detects_stall(self) -> None:
        # Regression: time.monotonic() and a Unix epoch are different clock domains.
        summary = self._run_heartbeat(
            lambda: {"last_heartbeat_epoch": time.time() - 120.0},
            clock=time.monotonic,
        )
        self.assertIn("watchdog_timeout", summary["parked_tasks"]["t1"])

    def test_recent_heartbeat_epoch_with_real_monotonic_clock_is_not_stalled(self) -> None:
        summary = self._run_heartbeat(
            lambda: {"last_heartbeat_epoch": time.time() - 1.0, "tree_hash": "t"},
            clock=time.monotonic,
        )
        self.assertEqual(summary["merged_tasks"], ["t1"])

    def test_heartbeat_monotonic_stays_in_clock_domain(self) -> None:
        now = [1000.0]
        summary = self._run_heartbeat(
            lambda: {"last_heartbeat_monotonic": now[0] - 90.0},
            clock=lambda: now[0],
            wall_clock_fn=lambda: 0.0,
        )
        self.assertIn("watchdog_timeout", summary["parked_tasks"]["t1"])

    def test_disabled_watchdog_ignores_slow_empty_worker(self) -> None:
        summary, calls, _ = self._run(stall_rounds=5, watchdog=0.0)
        self.assertEqual(calls, [1])
        self.assertNotIn("watchdog_timeout", str(summary["parked_tasks"]))


if __name__ == "__main__":
    unittest.main()
