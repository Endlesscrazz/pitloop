"""Unit tests for subagent-aware context rollover leeway and immediate drain."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from ocx.rollover import (
    can_execute_clear,
    evaluate_rollover_stop,
    get_rollover_status,
    list_active_subagents,
    record_subagent_start,
    record_subagent_stop,
    render_rollover_hook_config,
)


class RolloverSubagentLeewayTests(unittest.TestCase):
    def test_defers_rollover_while_subagent_active_then_drains_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            sid = "planner-sess-1"
            t0 = 1_700_000_000.0

            # Two parallel subagents start
            r1 = record_subagent_start(sid, "sub-a", agent_type="Explore", state_dir=sdir, now_epoch=t0)
            r2 = record_subagent_start(sid, "sub-b", agent_type="Plan", state_dir=sdir, now_epoch=t0 + 1)
            self.assertEqual(r1["active_count"], 1)
            self.assertEqual(r2["active_count"], 2)

            # Planner crosses 52% context while subagents are working -> DEFERRED_SUBAGENT (no handoff/clear yet!)
            d1 = evaluate_rollover_stop(
                sid, context_pct=52, threshold_pct=48, max_leeway_sec=600.0,
                handoff_path="/tmp/handoff.md", state_dir=sdir, now_epoch=t0 + 10,
            )
            self.assertEqual(d1.action, "defer_for_subagents")
            self.assertEqual(d1.phase, "DEFERRED_SUBAGENT")
            self.assertEqual(set(d1.active_subagents), {"sub-a", "sub-b"})

            # First subagent finishes -> 1 still active -> drain_ready still False, Stop stays deferred
            s1 = record_subagent_stop(sid, "sub-a", state_dir=sdir, now_epoch=t0 + 60)
            self.assertFalse(s1["drain_ready"])
            self.assertEqual(s1["active_count"], 1)
            d2 = evaluate_rollover_stop(
                sid, context_pct=54, threshold_pct=48, max_leeway_sec=600.0,
                handoff_path="/tmp/handoff.md", state_dir=sdir, now_epoch=t0 + 65,
            )
            self.assertEqual(d2.action, "defer_for_subagents")

            # Last subagent finishes -> drain_ready becomes True!
            s2 = record_subagent_stop(sid, "sub-b", state_dir=sdir, now_epoch=t0 + 120)
            self.assertTrue(s2["drain_ready"])
            self.assertEqual(s2["active_count"], 0)

            # Next planner Stop IMMEDIATELY requests handoff (even if pct dipped slightly, it was armed!)
            d3 = evaluate_rollover_stop(
                sid, context_pct=55, threshold_pct=48, max_leeway_sec=600.0,
                handoff_path="/tmp/handoff.md", state_dir=sdir, now_epoch=t0 + 125,
            )
            self.assertEqual(d3.action, "request_handoff")
            self.assertEqual(d3.phase, "HANDOFF_REQUESTED")
            self.assertIn("subagents_drained", d3.reason)

            # Planner writes handoff and stops -> trigger_clear!
            d4 = evaluate_rollover_stop(
                sid, context_pct=56, threshold_pct=48, max_leeway_sec=600.0,
                handoff_path="/tmp/handoff.md", state_dir=sdir, now_epoch=t0 + 140,
            )
            self.assertEqual(d4.action, "trigger_clear")
            self.assertEqual(d4.phase, "ROLLING_OVER")
            ok, _msg = can_execute_clear(sid, state_dir=sdir, now_epoch=t0 + 141)
            self.assertTrue(ok)

    def test_leeway_expiration_forces_rollover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            sid = "planner-sess-2"
            t0 = 1_700_000_000.0
            record_subagent_start(sid, "slow-sub", state_dir=sdir, now_epoch=t0)
            d1 = evaluate_rollover_stop(
                sid, context_pct=50, max_leeway_sec=300.0, state_dir=sdir, now_epoch=t0 + 10,
            )
            self.assertEqual(d1.action, "defer_for_subagents")

            # After 301s (> 300s leeway), rollover triggers even though subagent is still recorded
            d2 = evaluate_rollover_stop(
                sid, context_pct=58, max_leeway_sec=300.0, state_dir=sdir, now_epoch=t0 + 315,
            )
            self.assertEqual(d2.action, "request_handoff")
            self.assertIn("leeway_expired", d2.reason)

    def test_hard_cap_pct_overrides_leeway_emergency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            sid = "planner-sess-3"
            t0 = 1_700_000_000.0
            record_subagent_start(sid, "sub-x", state_dir=sdir, now_epoch=t0)
            d = evaluate_rollover_stop(
                sid, context_pct=78, threshold_pct=48, hard_cap_pct=75,
                max_leeway_sec=600.0, state_dir=sdir, now_epoch=t0 + 5,
            )
            self.assertEqual(d.action, "request_handoff")
            self.assertIn("hard cap", d.reason.lower())

    def test_can_execute_clear_rearms_deferred_instead_of_killing_new_subagent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            sid = "planner-sess-4"
            t0 = 1_700_000_000.0
            # Transition cleanly to ROLLING_OVER
            evaluate_rollover_stop(sid, context_pct=50, state_dir=sdir, now_epoch=t0)
            evaluate_rollover_stop(sid, context_pct=51, state_dir=sdir, now_epoch=t0 + 5)

            # A subagent wakes up before /clear fires!
            record_subagent_start(sid, "late-sub", state_dir=sdir, now_epoch=t0 + 6)
            ok, msg = can_execute_clear(sid, state_dir=sdir, now_epoch=t0 + 7)
            self.assertFalse(ok)
            self.assertIn("DEFERRED_SUBAGENT", msg)
            st = get_rollover_status(sid, state_dir=sdir, now_epoch=t0 + 7)
            self.assertEqual(st["phase"], "DEFERRED_SUBAGENT")

            # As soon as late-sub finishes, next Stop immediately requests handoff!
            stop_info = record_subagent_stop(sid, "late-sub", state_dir=sdir, now_epoch=t0 + 20)
            self.assertTrue(stop_info["drain_ready"])
            d_next = evaluate_rollover_stop(sid, context_pct=52, state_dir=sdir, now_epoch=t0 + 22)
            self.assertEqual(d_next.action, "request_handoff")

    def test_stale_crashed_subagent_is_auto_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            sid = "planner-sess-5"
            t0 = 1_700_000_000.0
            record_subagent_start(sid, "zombie-sub", state_dir=sdir, now_epoch=t0)
            active_now = list_active_subagents(sid, state_dir=sdir, now_epoch=t0 + 100, stale_after_sec=900.0)
            self.assertEqual(len(active_now), 1)
            active_later = list_active_subagents(sid, state_dir=sdir, now_epoch=t0 + 1000, stale_after_sec=900.0)
            self.assertEqual(active_later, [])

    def test_render_rollover_hook_config_contains_all_three_events(self) -> None:
        cfg = render_rollover_hook_config("pitloop")
        self.assertIn("SubagentStart", cfg["hooks"])
        self.assertIn("SubagentStop", cfg["hooks"])
        self.assertIn("Stop", cfg["hooks"])

    def test_post_leeway_rolling_over_does_not_ping_pong_back_to_deferred(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            sid = "planner-sess-pingpong"
            t0 = 1_700_000_000.0
            record_subagent_start(sid, "slow-sub", state_dir=sdir, now_epoch=t0)
            # Defer at t0+10
            d1 = evaluate_rollover_stop(sid, context_pct=50, max_leeway_sec=300.0, state_dir=sdir, now_epoch=t0 + 10)
            self.assertEqual(d1.phase, "DEFERRED_SUBAGENT")
            # Leeway expires at t0+320 -> HANDOFF_REQUESTED
            d2 = evaluate_rollover_stop(sid, context_pct=55, max_leeway_sec=300.0, state_dir=sdir, now_epoch=t0 + 320)
            self.assertEqual(d2.phase, "HANDOFF_REQUESTED")
            # Handoff written at t0+330 -> ROLLING_OVER
            d3 = evaluate_rollover_stop(sid, context_pct=56, max_leeway_sec=300.0, state_dir=sdir, now_epoch=t0 + 330)
            self.assertEqual(d3.phase, "ROLLING_OVER")
            # Another Stop at t0+335 during cooldown must stay ROLLING_OVER (noop), NOT bounce to DEFERRED_SUBAGENT
            d4 = evaluate_rollover_stop(sid, context_pct=56, max_leeway_sec=300.0, state_dir=sdir, now_epoch=t0 + 335)
            self.assertEqual(d4.phase, "ROLLING_OVER")
            self.assertEqual(d4.action, "noop")


if __name__ == "__main__":
    unittest.main()
