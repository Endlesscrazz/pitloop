"""Unit tests for subagent-aware context rollover leeway and immediate drain."""

from __future__ import annotations

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, asdict
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from ocx import rollover
from ocx.rollover import (
    DEFAULT_PRUNE_INTERVAL_SEC,
    _lock_shard,
    can_execute_clear,
    default_identity_state_dir,
    default_rollover_state_dir,
    evaluate_rollover_stop,
    get_rollover_status,
    list_active_subagents,
    load_session_identity,
    prune_stale_rollover_state,
    record_session_identity,
    record_subagent_start,
    record_subagent_stop,
    render_rollover_hook_config,
)


class RolloverProfileDirectoryTests(unittest.TestCase):
    def test_profile_directory_and_explicit_override_precedence(self):
        from ocx.workspace_profiles import activate_workspace_profile, resolve_workspace_profile

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            root = Path(tmp)
            os.environ["XDG_DATA_HOME"] = str(root / "xdg")
            registry = root / "profiles.toml"
            registry.write_text(f'[profiles.work]\ndb_path = "{root / "custom/pitloop.db"}"\n')
            os.environ["PITLOOP_PROFILES_PATH"] = str(registry)
            with activate_workspace_profile(None):
                self.assertEqual(default_rollover_state_dir(), root / "xdg/ocx/rollover")
                os.environ["PITLOOP_PROFILE"] = "work"
                self.assertEqual(default_rollover_state_dir(), root / "custom/rollover")
            profile = resolve_workspace_profile(explicit="work")
            with activate_workspace_profile(profile):
                self.assertEqual(default_rollover_state_dir(), root / "custom/rollover")
                os.environ["OCX_ROLLOVER_STATE_DIR"] = str(root / "legacy")
                self.assertEqual(default_rollover_state_dir(), root / "legacy")
                os.environ["PITLOOP_ROLLOVER_STATE_DIR"] = str(root / "explicit")
                self.assertEqual(default_rollover_state_dir(), root / "explicit")
                self.assertEqual(default_identity_state_dir(), root / "explicit")

    def test_birth_identity_root_is_profile_independent_and_explicit_root_wins(self):
        from ocx.workspace_profiles import activate_workspace_profile, resolve_workspace_profile

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            root = Path(tmp)
            registry = root / "profiles.toml"
            registry.write_text(f'[profiles.work]\ndb_path = "{root / "custom/pitloop.db"}"\n')
            os.environ.update(XDG_DATA_HOME=str(root / "xdg"), PITLOOP_PROFILES_PATH=str(registry))
            profile = resolve_workspace_profile(explicit="work")
            with activate_workspace_profile(profile):
                birth = record_session_identity("birth", role="planner", launch_cwd="/repo")
                self.assertEqual(default_identity_state_dir(), root / "xdg/ocx/rollover")
            with activate_workspace_profile(None):
                self.assertEqual(load_session_identity("birth"), birth)
            explicit = root / "isolated"
            other = record_session_identity("birth", role="executor", launch_cwd="/other", state_dir=explicit)
            self.assertEqual(load_session_identity("birth", state_dir=explicit), other)
            self.assertEqual(load_session_identity("birth"), birth)
            self.assertFalse((root / "custom/rollover/identities").exists())


class SessionIdentityTests(unittest.TestCase):
    def test_identity_is_frozen_write_once_and_separate_from_rollover(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = record_session_identity(
                "birth", role="planner", launch_cwd=" /repo ", state_dir=root, now_epoch=10,
            )
            path = root / "identities" / "birth.json"
            original_bytes = path.read_bytes()
            with self.assertRaises(FrozenInstanceError):
                first.role = "executor"
            later = record_session_identity(
                "birth", role="executor", launch_cwd="/repo/.claude/worktrees/t1",
                state_dir=root, now_epoch=20,
            )
            self.assertEqual(later, first)
            self.assertEqual(first.launch_cwd, "/repo")
            self.assertEqual(first.recorded_at, 10.0)
            for now in (30, 40):
                evaluate_rollover_stop("birth", context_pct=63, state_dir=root, now_epoch=now)
            self.assertEqual(load_session_identity("birth", state_dir=root), first)
            self.assertEqual(path.read_bytes(), original_bytes)
            self.assertNotIn("role", json.loads((root / "sessions" / "birth.json").read_text()))

    def test_load_is_read_only_and_rejects_invalid_or_unreadable_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "absent"
            self.assertIsNone(load_session_identity("birth", state_dir=root))
            self.assertFalse(root.exists())
            self.assertIsNone(load_session_identity("..", state_dir=root))
            original = record_session_identity(
                "birth", role="critic", launch_cwd="/repo", state_dir=root, now_epoch=10,
            )
            path = root / "identities" / "birth.json"
            for field, value in (
                ("role", "unknown"), ("launch_cwd", " "), ("launch_cwd", 5),
                ("session_id", "other"), ("recorded_at", "10"), ("recorded_at", True),
                ("recorded_at", float("nan")),
            ):
                with self.subTest(field=field, value=value):
                    path.write_text(json.dumps({**asdict(original), field: value}))
                    before = sorted(root.rglob("*"))
                    self.assertIsNone(load_session_identity("birth", state_dir=root))
                    self.assertEqual(sorted(root.rglob("*")), before)
            for body in ("{", "[]", "{}"):
                path.write_text(body)
                self.assertIsNone(load_session_identity("birth", state_dir=root))
            path.write_text(json.dumps(asdict(original)))
            with patch("pathlib.Path.read_text", side_effect=PermissionError):
                self.assertIsNone(load_session_identity("birth", state_dir=root))

    def test_invalid_record_can_be_replaced_and_new_inputs_are_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for role, cwd in (("other", "/repo"), ("planner", " "), ("executor", None)):
                with self.subTest(role=role, cwd=cwd), self.assertRaises(ValueError):
                    record_session_identity("birth", role=role, launch_cwd=cwd, state_dir=root)
            path = root / "identities" / "birth.json"
            path.parent.mkdir()
            path.write_text("invalid")
            identity = record_session_identity("birth", role="executor", launch_cwd="/repo", state_dir=root)
            self.assertEqual(load_session_identity("birth", state_dir=root), identity)

    def test_concurrent_birth_writers_return_the_same_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            barrier = threading.Barrier(8)
            def record(index):
                barrier.wait(timeout=5)
                return record_session_identity(
                    "race", role="planner" if index % 2 else "executor",
                    launch_cwd=f"/repo/{index}", state_dir=Path(tmp), now_epoch=index,
                )
            with ThreadPoolExecutor(max_workers=8) as pool:
                records = list(pool.map(record, range(8)))
            self.assertEqual(records, [records[0]] * 8)
            self.assertEqual(load_session_identity("race", state_dir=Path(tmp)), records[0])


T0 = 1_700_000_000.0
DAY = 86400.0


def _identity_path(root: Path, session_id: str) -> Path:
    return root / "identities" / f"{session_id}.json"


def _set_mtime(path: Path, stamp: float) -> None:
    os.utime(path, (stamp, stamp))


class SessionLockShardTests(unittest.TestCase):
    def test_shard_index_is_stable_across_hash_seeds(self):
        session_ids = ["birth", "planner-sess-1", "0f8b6c1e-2d3a-4c5b-9e7f-1a2b3c4d5e6f", "a/b c"]
        script = (
            "import json, sys\n"
            "from ocx.rollover import _lock_shard\n"
            "print(json.dumps([_lock_shard(s) for s in sys.argv[1:]]))\n"
        )
        src = str(Path(__file__).resolve().parents[1] / "src")
        expected = [_lock_shard(sid) for sid in session_ids]
        for seed in ("1", "2", "42"):
            result = subprocess.run(
                [sys.executable, "-c", script, *session_ids],
                capture_output=True, text=True, check=True, timeout=30,
                env=dict(os.environ, PYTHONPATH=src, PYTHONHASHSEED=seed, PYTHONDONTWRITEBYTECODE="1"),
            )
            self.assertEqual(json.loads(result.stdout), expected, seed)
        self.assertTrue(all(0 <= shard < 32 for shard in expected))

    def test_many_sessions_share_a_bounded_lock_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index in range(120):
                sid = f"session-{index}"
                record_session_identity(sid, role="planner", launch_cwd="/repo", state_dir=root, now_epoch=T0)
                evaluate_rollover_stop(sid, context_pct=60, state_dir=root, now_epoch=T0)
            locks = list((root / "locks").glob("*.lock"))
            self.assertLessEqual(len(locks), 32)
            self.assertTrue(all(path.name.startswith("shard-") for path in locks))
            self.assertEqual(list((root / "sessions").glob("*.lock")), [])
            self.assertEqual(len(list((root / "sessions").glob("*.json"))), 120)


class CorruptIdentityRecoveryTests(unittest.TestCase):
    CORRUPT = ("{not json", "", "[]", json.dumps({"session_id": "birth", "role": "nobody"}))

    def test_corrupt_record_is_replaced_with_a_valid_identity(self):
        for body in self.CORRUPT:
            with self.subTest(body=body), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = _identity_path(root, "birth")
                path.parent.mkdir()
                path.write_text(body)
                identity = record_session_identity(
                    "birth", role="executor", launch_cwd="/repo", state_dir=root, now_epoch=T0,
                )
                self.assertEqual((identity.role, identity.recorded_at), ("executor", T0))
                self.assertEqual(load_session_identity("birth", state_dir=root), identity)
                self.assertEqual([p.name for p in path.parent.iterdir()], ["birth.json"])

    def test_concurrent_callers_recover_one_identity(self):
        for body in self.CORRUPT:
            with self.subTest(body=body), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = _identity_path(root, "birth")
                path.parent.mkdir()
                path.write_text(body)
                barrier = threading.Barrier(8)

                def record(index):
                    barrier.wait(timeout=5)
                    return record_session_identity(
                        "birth", role="planner", launch_cwd=f"/repo/{index}", state_dir=root,
                    )

                with ThreadPoolExecutor(max_workers=8) as pool:
                    records = list(pool.map(record, range(8)))
                self.assertIsNotNone(records[0])
                self.assertEqual(records, [records[0]] * 8)
                self.assertEqual(load_session_identity("birth", state_dir=root), records[0])


class StaleStatePruningTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def record(self, session_id, now, role="planner", cwd="/repo"):
        return record_session_identity(
            session_id, role=role, launch_cwd=cwd, state_dir=self.root, now_epoch=now,
        )

    def test_resume_refreshes_activity_without_rewriting_the_record(self):
        first = self.record("resumed", T0, role="critic")
        path = _identity_path(self.root, "resumed")
        original = path.read_bytes()
        self.assertEqual(path.stat().st_mtime, T0)
        self.assertEqual(self.record("resumed", T0 + 20 * DAY, cwd="/elsewhere"), first)
        self.assertEqual(path.stat().st_mtime, T0 + 20 * DAY)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(load_session_identity("resumed", state_dir=self.root), first)
        self.assertEqual(path.stat().st_mtime, T0 + 20 * DAY)

    def test_old_but_resumed_sessions_survive_and_idle_ones_are_pruned(self):
        born = {sid: self.record(sid, T0, role="executor", cwd="/repo/wt")
                for sid in ("restarted", "rolled", "delegating", "idle")}
        original = {sid: _identity_path(self.root, sid).read_bytes() for sid in born}
        for sid in ("rolled", "idle"):
            evaluate_rollover_stop(sid, context_pct=60, state_dir=self.root, now_epoch=T0)
            _set_mtime(self.root / "sessions" / f"{sid}.json", T0)
        later = T0 + 20 * DAY
        # Hold the throttled auto-prune off so the explicit call below does the work.
        _set_mtime(self.root / "locks" / ".last_prune", later)

        self.record("restarted", later)
        _set_mtime(self.root / "sessions" / "rolled.json", later - DAY)
        record_subagent_start("delegating", "child", state_dir=self.root, now_epoch=later)
        _set_mtime(self.root / "subagents" / "delegating" / "child.json", later - DAY)

        self.assertEqual(prune_stale_rollover_state(self.root, now_epoch=later), 2)

        for sid in ("restarted", "rolled", "delegating"):
            with self.subTest(sid=sid):
                self.assertEqual(load_session_identity(sid, state_dir=self.root), born[sid])
                self.assertEqual(_identity_path(self.root, sid).read_bytes(), original[sid])
        self.assertTrue((self.root / "sessions" / "rolled.json").is_file())
        self.assertFalse(_identity_path(self.root, "idle").exists())
        self.assertFalse((self.root / "sessions" / "idle.json").exists())

    def test_retention_boundary_kept_session_and_orphan_state(self):
        for sid in ("edge", "stale", "kept"):
            self.record(sid, T0)
        orphan = self.root / "sessions" / "orphan.json"
        orphan.parent.mkdir(exist_ok=True)
        orphan.write_text("{}")
        _set_mtime(orphan, T0)
        _set_mtime(_identity_path(self.root, "edge"), T0 + DAY)

        removed = prune_stale_rollover_state(
            self.root, now_epoch=T0 + 15 * DAY, keep_session_id="kept",
        )

        self.assertEqual(removed, 2)
        self.assertTrue(_identity_path(self.root, "edge").is_file())
        self.assertTrue(_identity_path(self.root, "kept").is_file())
        self.assertFalse(_identity_path(self.root, "stale").exists())
        self.assertFalse(orphan.exists())

    def test_lock_files_are_never_deleted(self):
        self.record("old-session", T0)
        legacy = self.root / "sessions" / "old-session.lock"
        legacy.parent.mkdir(exist_ok=True)
        legacy.touch()
        _set_mtime(legacy, T0 - 60 * DAY)
        shards = sorted((self.root / "locks").glob("*.lock"))
        for shard in shards:
            _set_mtime(shard, T0 - 60 * DAY)

        prune_stale_rollover_state(self.root, now_epoch=T0 + 60 * DAY)

        self.assertFalse(_identity_path(self.root, "old-session").exists())
        self.assertTrue(legacy.is_file())
        self.assertEqual(legacy.stat().st_mtime, T0 - 60 * DAY)
        self.assertTrue(shards)
        self.assertTrue(all(shard.is_file() for shard in shards))

    def test_recording_prunes_at_most_once_per_interval(self):
        self.record("first", T0)
        later = T0 + 20 * DAY
        self.record("second", later)
        self.assertFalse(_identity_path(self.root, "first").exists())

        self.record("third", T0)
        _set_mtime(self.root / "locks" / ".last_prune", later)
        self.record("fourth", later + DEFAULT_PRUNE_INTERVAL_SEC - 1)
        self.assertTrue(_identity_path(self.root, "third").is_file())
        self.record("fifth", later + DEFAULT_PRUNE_INTERVAL_SEC)
        self.assertFalse(_identity_path(self.root, "third").exists())

    def test_pruning_failure_never_breaks_recording(self):
        with patch.object(rollover, "prune_stale_rollover_state", side_effect=OSError("disk")):
            identity = self.record("birth", T0)
        self.assertEqual(load_session_identity("birth", state_dir=self.root), identity)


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
