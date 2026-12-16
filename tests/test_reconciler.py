"""Reconciler tests independent of parsers and OcxStore."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from ocx.reconciler import read_state, reconcile_state, write_state_atomic
from ocx.schema import HerdrAgent, STATE_VERSION

NOW = "2026-12-01T12:00:00Z"
NOW_EPOCH = datetime(2026, 12, 1, 12, tzinfo=timezone.utc).timestamp()
WORKTREE = "/work/repo-alpha/.claude/worktrees/task-001"


def task_record(**changes):
    return {
        "project": "repo-alpha", "task_id": "task-001",
        "executor": "sonnet", "model": "claude-sonnet",
        "worktree": WORKTREE, "tier": 2, "risk": "low",
        "latest_run_id": "run-001", "latest_dispatch_event": None,
        "latest_dispatch_exit_code": None, "latest_dispatch_ts": None,
        "latest_dispatch_epoch": None, "review_rounds": 0,
        "last_review_lane": None, "last_review_ts": None,
        "last_attest_exit_code": None, "last_attest_ts": None,
        "override_count": 0, "last_event_at": "2026-12-01T11:00:00Z",
        **changes,
    }


def live_agent(status="working", **changes):
    return HerdrAgent(**{
        "pane_id": "w1:p3", "agent": "claude", "agent_status": status,
        "cwd": WORKTREE, **changes,
    })


def snapshot(records, agents=(), exists=True, **changes):
    return reconcile_state(
        records, list(agents), now_iso=NOW, now_epoch=NOW_EPOCH,
        path_exists=lambda worktree: exists, **changes,
    )


class StatePrecedenceTests(unittest.TestCase):
    def test_state_matrix_covers_evidence_combinations(self):
        cases = [
            ("failed_exit", {"latest_dispatch_event": "exit", "latest_dispatch_exit_code": 7}, None, "failed"),
            ("failed_before_blocked", {"latest_dispatch_event": "exit", "latest_dispatch_exit_code": 7}, "blocked", "failed"),
            ("working_supersedes_failed", {"latest_dispatch_event": "exit", "latest_dispatch_exit_code": 7}, "working", "running"),
            ("blocked_before_start", {"latest_dispatch_event": "start"}, "blocked", "needs_you"),
            ("review_limit", {"review_rounds": 3}, None, "needs_you"),
            ("review_limit_before_working", {"review_rounds": 3}, "working", "needs_you"),
            ("more_than_review_limit", {"review_rounds": 4}, "done", "needs_you"),
            ("working", {}, "working", "running"),
            ("active_start", {"latest_dispatch_event": "start"}, None, "running"),
            ("unknown_live_start", {"latest_dispatch_event": "start"}, "thinking", "running"),
            ("successful_exit", {"latest_dispatch_event": "exit", "latest_dispatch_exit_code": 0}, None, "ready_to_merge"),
            ("unknown_exit_code", {"latest_dispatch_event": "exit"}, None, None),
            ("tier_one", {"tier": 1}, None, "ready_to_merge"),
            ("clean_attest", {"last_attest_exit_code": 0}, None, "ready_to_merge"),
            ("failed_attest", {"last_attest_exit_code": 1}, None, None),
            ("done", {}, "done", "ready_to_merge"),
            ("done_supersedes_start", {"latest_dispatch_event": "start"}, "done", "ready_to_merge"),
            ("idle_clean", {"last_attest_exit_code": 0}, "idle", "ready_to_merge"),
            ("idle_tier_one", {"tier": 1}, "idle", "ready_to_merge"),
            ("idle_without_completion", {}, "idle", "running"),
            ("idle_suppresses_start_then_live_fallback", {"latest_dispatch_event": "start"}, "idle", "running"),
            ("unknown_live", {}, "thinking", "running"),
            ("untouched_worktree", {}, None, None),
            ("under_review_limit_without_completion", {"review_rounds": 2}, None, None),
            ("historical_override_is_not_active_blocker", {"override_count": 1, "tier": 1}, None, "ready_to_merge"),
        ]
        for name, changes, status, expected in cases:
            with self.subTest(name=name):
                agents = [live_agent(status)] if status else []
                tasks = snapshot([task_record(**changes)], agents).tasks
                self.assertEqual(tasks[0].state if tasks else None, expected)

    def test_clean_attest_must_follow_latest_review(self):
        for attest_ts, expected in (
            ("2026-12-01T09:00:00Z", "needs_you"),
            ("2026-12-01T10:00:00Z", "ready_to_merge"),
            ("2026-12-01T11:00:00Z", "ready_to_merge"),
            (None, "needs_you"),
        ):
            with self.subTest(attest_ts=attest_ts):
                record = task_record(
                    review_rounds=3, last_review_ts="2026-12-01T10:00:00Z",
                    last_attest_exit_code=0, last_attest_ts=attest_ts,
                )
                self.assertEqual(snapshot([record]).tasks[0].state, expected)

    def test_attest_comparison_uses_timezones(self):
        record = task_record(
            review_rounds=3, last_review_ts="2026-12-01T10:00:00Z",
            last_attest_exit_code=0, last_attest_ts="2026-12-01T05:30:00-05:00",
        )
        self.assertEqual(snapshot([record]).tasks[0].state, "ready_to_merge")

    def test_stale_attest_alone_does_not_make_task_ready(self):
        record = task_record(
            last_review_ts="2026-12-01T10:00:00Z",
            last_attest_exit_code=0, last_attest_ts="2026-12-01T09:00:00Z",
        )
        self.assertEqual(snapshot([record]).tasks, [])

    def test_new_start_replaces_previous_exit_evidence(self):
        record = task_record(latest_dispatch_event="start", latest_dispatch_exit_code=7)
        self.assertEqual(snapshot([record]).tasks[0].state, "running")

    def test_archived_tasks_are_omitted_for_every_dispatch_state(self):
        for changes in (
            {"latest_dispatch_event": "start"},
            {"latest_dispatch_event": "exit", "latest_dispatch_exit_code": 1},
            {"latest_dispatch_event": "exit", "latest_dispatch_exit_code": 0},
            {"review_rounds": 3}, {"tier": 1},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(snapshot([task_record(**changes)], exists=False).tasks, [])

    def test_missing_worktree_is_archived_without_live_pane(self):
        exists = Mock(return_value=True)
        result = reconcile_state(
            [task_record(worktree=None, latest_dispatch_event="start")], [],
            now_iso=NOW, now_epoch=NOW_EPOCH, path_exists=exists,
        )
        self.assertEqual(result.tasks, [])
        exists.assert_not_called()

    def test_live_pane_keeps_missing_worktree_active(self):
        for status, changes, expected in (
            ("working", {}, "running"), ("blocked", {}, "needs_you"),
            ("done", {}, "ready_to_merge"),
            ("idle", {"tier": 1}, "ready_to_merge"),
            ("idle", {}, "running"),
        ):
            with self.subTest(status=status, changes=changes):
                result = snapshot([task_record(**changes)], [live_agent(status)], exists=False)
                self.assertEqual(result.tasks[0].state, expected)

    def test_unknown_live_status_with_missing_worktree_does_not_infer_readiness(self):
        result = snapshot([task_record(tier=1)], [live_agent("thinking")], exists=False)
        self.assertEqual(result.tasks[0].state, "running")


class MatchingTests(unittest.TestCase):
    def test_exact_normalized_path_match(self):
        record = task_record(worktree="/work/custom/../custom/task-001/")
        agent = live_agent(cwd="/work/custom/task-001")
        task = snapshot([record], [agent]).tasks[0]
        self.assertEqual(task.herdr_pane_id, "w1:p3")
        self.assertEqual(task.herdr_agent, "claude")
        self.assertEqual(task.herdr_state, "working")

    def test_identity_match_across_worktree_conventions(self):
        agent = live_agent(cwd="/another/repo-alpha-worktrees/task-001/src")
        result = snapshot([task_record()], [agent], exists=False)
        self.assertEqual(len(result.tasks), 1)
        self.assertEqual(result.tasks[0].herdr_pane_id, "w1:p3")

    def test_live_pane_matches_record_without_worktree_path(self):
        task = snapshot([task_record(worktree=None)], [live_agent()], exists=False).tasks[0]
        self.assertIsNone(task.worktree)
        self.assertEqual(task.state, "running")

    def test_exact_match_is_reserved_before_identity_matches(self):
        records = [
            task_record(worktree="/elsewhere/task-001", tier=1),
            task_record(project="repo-beta", task_id="task-002", worktree=WORKTREE),
        ]
        tasks = snapshot(records, [live_agent()]).tasks
        by_project = {task.project: task for task in tasks}
        self.assertIsNone(by_project["repo-alpha"].herdr_pane_id)
        self.assertEqual(by_project["repo-beta"].herdr_pane_id, "w1:p3")

    def test_live_only_worker_is_discovered_without_disk_path(self):
        result = snapshot([], [live_agent()], exists=False)
        task = result.tasks[0]
        self.assertEqual((task.project, task.task_id), ("repo-alpha", "task-001"))
        self.assertEqual(task.state, "running")
        self.assertEqual(task.worktree, WORKTREE)
        self.assertEqual(task.executor, "claude")
        self.assertEqual(task.last_event_at, NOW)

    def test_live_only_blocked_and_done_workers(self):
        for status, expected in (("blocked", "needs_you"), ("done", "ready_to_merge")):
            with self.subTest(status=status):
                self.assertEqual(snapshot([], [live_agent(status)], exists=False).tasks[0].state, expected)

    def test_unrelated_live_pane_is_not_discovered(self):
        self.assertEqual(snapshot([], [live_agent(cwd="/work/repo-alpha")]).tasks, [])

    def test_duplicate_live_panes_produce_one_deterministic_task(self):
        agents = [
            live_agent("working", pane_id="w1:p2"),
            live_agent("blocked", pane_id="w1:p1"),
        ]
        first = snapshot([], agents)
        second = snapshot([], list(reversed(agents)))
        self.assertEqual(first.to_dict(), second.to_dict())
        self.assertEqual(len(first.tasks), 1)
        self.assertEqual(first.tasks[0].state, "needs_you")

    def test_no_identity_match_between_projects_with_same_task_id(self):
        agent = live_agent(cwd="/work/repo-beta-worktrees/task-001")
        tasks = snapshot([task_record(tier=1)], [agent]).tasks
        self.assertEqual(len(tasks), 2)
        by_project = {task.project: task for task in tasks}
        self.assertIsNone(by_project["repo-alpha"].herdr_pane_id)
        self.assertEqual(by_project["repo-beta"].herdr_pane_id, "w1:p3")

    def test_reconciliation_does_not_mutate_input_records(self):
        record = task_record(latest_dispatch_event="start")
        before = dict(record)
        snapshot([record], [live_agent()])
        self.assertEqual(record, before)


class SnapshotDetailsTests(unittest.TestCase):
    def test_state_priority_then_newest_timestamp(self):
        records = [
            task_record(task_id="task-run", latest_dispatch_event="start"),
            task_record(task_id="task-ready", tier=1),
            task_record(task_id="task-failed", latest_dispatch_event="exit", latest_dispatch_exit_code=1),
            task_record(task_id="task-old", review_rounds=3, last_event_at="2026-12-01T09:00:00Z"),
            task_record(task_id="task-new", review_rounds=3, last_event_at="2026-12-01T10:00:00Z"),
        ]
        result = snapshot(records)
        self.assertEqual([task.task_id for task in result.tasks], [
            "task-new", "task-old", "task-failed", "task-ready", "task-run",
        ])
        self.assertEqual(result.counts, {
            "needs_you": 2, "ready_to_merge": 1, "running": 1, "failed": 1,
        })
        self.assertEqual(result.version, STATE_VERSION)

    def test_timestamp_sort_is_chronological_with_offsets(self):
        records = [
            task_record(task_id="task-001", tier=1, last_event_at="2026-12-01T11:00:00Z"),
            task_record(task_id="task-002", tier=1, last_event_at="2026-12-01T07:00:00-05:00"),
        ]
        self.assertEqual(snapshot(records).tasks[0].task_id, "task-002")

    def test_elapsed_start_time_and_clock_skew(self):
        for dispatch_epoch, expected in (
            (NOW_EPOCH - 240.9, 240), (NOW_EPOCH + 30, 0), (None, None),
        ):
            with self.subTest(dispatch_epoch=dispatch_epoch):
                record = task_record(
                    latest_dispatch_event="start", latest_dispatch_epoch=dispatch_epoch
                )
                self.assertEqual(snapshot([record]).tasks[0].elapsed_sec, expected)

    def test_completed_task_has_no_running_elapsed_time(self):
        record = task_record(
            latest_dispatch_event="exit", latest_dispatch_exit_code=0,
            latest_dispatch_epoch=NOW_EPOCH - 20,
        )
        self.assertIsNone(snapshot([record]).tasks[0].elapsed_sec)

    def test_summaries_are_short_and_describe_evidence(self):
        examples = [
            (task_record(), [live_agent("blocked")], "blocked in herdr"),
            (task_record(latest_dispatch_event="start", review_rounds=1), [], "1 review"),
            (task_record(last_attest_exit_code=0, review_rounds=2), [], "tests/R4 clean"),
            (task_record(executor="executor-" * 20), [live_agent()], "running"),
        ]
        for record, agents, expected in examples:
            with self.subTest(expected=expected):
                summary = snapshot([record], agents).tasks[0].summary
                self.assertIn(expected, summary)
                self.assertLess(len(summary), 60)

    def test_epoch_and_iso_clock_can_be_injected_independently(self):
        from_epoch = reconcile_state([], [], now_epoch=NOW_EPOCH)
        self.assertEqual(from_epoch.updated_at, NOW)
        from_iso = reconcile_state(
            [task_record(latest_dispatch_event="start", latest_dispatch_epoch=NOW_EPOCH - 10)],
            [], now_iso=NOW, path_exists=lambda worktree: True,
        )
        self.assertEqual(from_iso.tasks[0].elapsed_sec, 10)

    def test_empty_state_has_all_counts(self):
        result = snapshot([])
        self.assertEqual(result.tasks, [])
        self.assertEqual(result.counts, {
            "needs_you": 0, "ready_to_merge": 0, "running": 0, "failed": 0,
        })


class AtomicStateTests(unittest.TestCase):
    def test_write_creates_parent_and_round_trips_utf8(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "nested" / "state.json"
            result = snapshot([task_record(latest_dispatch_event="start", review_rounds=1)])
            write_state_atomic(result, state_path)
            self.assertEqual(read_state(state_path), result.to_dict())
            self.assertIn("·", state_path.read_text(encoding="utf-8"))
            self.assertEqual(list(state_path.parent.iterdir()), [state_path])

    def test_replace_uses_complete_fsynced_sibling(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state_path.write_text('{"old": true}', encoding="utf-8")
            result = snapshot([])
            real_replace = os.replace
            real_fsync = os.fsync
            events = []

            def observed_fsync(descriptor):
                real_fsync(descriptor)
                events.append("fsync")

            def observed_replace(source, destination):
                self.assertEqual(Path(source).parent, state_path.parent)
                self.assertEqual(read_state(state_path), {"old": True})
                self.assertEqual(json.loads(Path(source).read_text(encoding="utf-8")), result.to_dict())
                self.assertEqual(events, ["fsync"])
                events.append("replace")
                real_replace(source, destination)

            with patch("ocx.reconciler.os.fsync", side_effect=observed_fsync), patch(
                "ocx.reconciler.os.replace", side_effect=observed_replace
            ):
                write_state_atomic(result, state_path)
            self.assertEqual(events, ["fsync", "replace"])
            self.assertEqual(read_state(state_path), result.to_dict())

    def test_failed_replace_preserves_old_state_and_removes_temporary(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state_path.write_text('{"old": true}', encoding="utf-8")
            with patch("ocx.reconciler.os.replace", side_effect=OSError("disk failure")):
                with self.assertRaises(OSError):
                    write_state_atomic(snapshot([]), state_path)
            self.assertEqual(read_state(state_path), {"old": True})
            self.assertEqual(list(Path(directory).iterdir()), [state_path])

    def test_failed_fsync_preserves_old_state_and_removes_temporary(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state_path.write_text('{"old": true}', encoding="utf-8")
            with patch("ocx.reconciler.os.fsync", side_effect=OSError("disk failure")):
                with self.assertRaises(OSError):
                    write_state_atomic(snapshot([]), state_path)
            self.assertEqual(read_state(state_path), {"old": True})
            self.assertEqual(list(Path(directory).iterdir()), [state_path])

    def test_read_missing_corrupt_and_nonobject_states(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            self.assertIsNone(read_state(state_path))
            for content in ("{", "[]", "null", '"text"'):
                with self.subTest(content=content):
                    state_path.write_text(content, encoding="utf-8")
                    self.assertIsNone(read_state(state_path))
            state_path.write_bytes(b"\xff\xfe")
            self.assertIsNone(read_state(state_path))


if __name__ == "__main__":
    unittest.main()


class SessionQualifiedMatchingTests(unittest.TestCase):
    """CP03-2: pane IDs repeat across Herdr sessions; (session, pane) is the identity."""

    WT_A = "/work/repo-alpha/.claude/worktrees/task-a"
    WT_B = "/work/repo-alpha/.claude/worktrees/task-b"

    def records(self):
        return [
            task_record(task_id="task-a", worktree=self.WT_A, latest_dispatch_event="start",
                        herdr_session="alpha", binding_version=1, runtime_health="live",
                        herdr_binding_pane="w1:p3"),
            task_record(task_id="task-b", worktree=self.WT_B, latest_dispatch_event="start",
                        herdr_session="beta", binding_version=4, runtime_health="live",
                        herdr_binding_pane="w1:p3"),
        ]

    def agents(self):
        return [
            live_agent(pane_id="w1:p3", cwd=self.WT_A, session="alpha"),
            live_agent(pane_id="w1:p3", cwd=self.WT_B, session="beta"),
        ]

    def test_cp03_2_identical_pane_in_two_sessions_reconciles_both(self):
        result = snapshot(self.records(), self.agents())
        tasks = {task.task_id: task for task in result.tasks}
        self.assertEqual(set(tasks), {"task-a", "task-b"})
        self.assertEqual({t.state for t in tasks.values()}, {"running"})
        self.assertEqual((tasks["task-a"].herdr_session, tasks["task-a"].herdr_pane_id), ("alpha", "w1:p3"))
        self.assertEqual((tasks["task-b"].herdr_session, tasks["task-b"].herdr_pane_id), ("beta", "w1:p3"))
        self.assertEqual(tasks["task-b"].binding_version, 4)
        self.assertEqual(result.counts["running"], 2)

    def test_cp03_2_output_is_identical_whatever_the_agent_order(self):
        forward = snapshot(self.records(), self.agents()).to_dict()
        backward = snapshot(self.records(), list(reversed(self.agents()))).to_dict()
        self.assertEqual(forward, backward)
        self.assertEqual(json.dumps(forward, sort_keys=True), json.dumps(backward, sort_keys=True))

    def test_bound_record_never_takes_another_sessions_pane(self):
        # task-a is bound to alpha/w1:p3, but only beta/w1:p3 is live (cwd elsewhere): no match.
        records = [self.records()[0]]
        result = snapshot(records, [live_agent(pane_id="w1:p3", cwd="/elsewhere", session="beta")])
        self.assertIsNone(result.tasks[0].herdr_pane_id)

    def test_unbound_snapshot_keys_are_unchanged(self):
        task = snapshot([task_record()], [live_agent(session="alpha")]).tasks[0].to_dict()
        for name in ("herdr_session", "binding_version", "runtime_health"):
            self.assertNotIn(name, task)
