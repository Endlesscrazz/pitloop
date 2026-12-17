"""Test lifecycle persistence, audit events, and immediate atomic publication."""

from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ocx.contracts import build_contract
from ocx.reconciler import write_state_atomic
from ocx.schema import ALLOWED_TRANSITIONS, LIFECYCLE_TO_UI_STATE
from ocx.state_machine import InvalidTransitionError, TaskNotFoundError, TaskStateMachine


class StateMachineTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.db_path = self.root / "data" / "ocx.db"
        self.state_path = self.root / "ui" / "state.json"
        self.machine = TaskStateMachine(self.db_path, self.state_path)
        self.addCleanup(self.machine.close)
        self.contract = build_contract(
            task_id="task-001", project="repo-alpha", repo_root="repo-alpha",
            goal="Add a feature", allowed_paths=["src/", "tests/"],
        )
        self.initial_time = "2026-12-01T10:00:00Z"

    def create(self, **kwargs):
        return self.machine.create_task(self.contract, now_iso=self.initial_time, **kwargs)

    def transition(self, state, **kwargs):
        return self.machine.transition_task("repo-alpha", "task-001", state, source="test", **kwargs)

    def read_state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def test_create_persists_contract_and_initial_event(self):
        task = self.create()
        self.assertEqual(task.state, "queued")
        self.assertEqual(task.branch, "pitloop/task-001")
        self.assertEqual(task.allowed_paths, ("src/", "tests/"))
        self.assertEqual(task.model, "")
        self.assertEqual(self.machine.get_task("repo-alpha", "task-001"), task)
        self.assertIsNone(self.machine.get_task("repo-alpha", "missing"))
        self.assertEqual(self.read_state()["tasks"][0]["summary"], "queued")
        events = self.machine.get_events("repo-alpha", "task-001")
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0].from_state)
        self.assertEqual(events[0].to_state, "queued")
        self.assertEqual(events[0].source, "cut")
        self.assertEqual(events[0].created_at, self.initial_time)

    def test_full_lifecycle_and_publication_on_every_transition(self):
        with patch("ocx.state_machine.write_state_atomic", wraps=write_state_atomic) as writer:
            self.create()
            self.assertEqual(writer.call_count, 1)
            for step, state in enumerate(
                ("running", "verifying", "reviewing", "ready_to_merge", "archived"), start=1,
            ):
                with self.subTest(state=state):
                    timestamp = f"2026-12-01T10:0{step}:00Z"
                    task = self.transition(state, now_iso=timestamp)
                    self.assertEqual(writer.call_count, step + 1)
                    published = self.read_state()
                    self.assertEqual(published["updated_at"], timestamp)
                    if state == "archived":
                        self.assertEqual(published["tasks"], [])
                        self.assertEqual(sum(published["counts"].values()), 0)
                    else:
                        self.assertEqual(published["tasks"][0]["state"], LIFECYCLE_TO_UI_STATE[state])
                        self.assertEqual(published["tasks"][0]["last_event_at"], timestamp)
                    if state in ("ready_to_merge", "archived"):
                        self.assertEqual(task.completed_at, timestamp)
            self.assertEqual(task.started_at, "2026-12-01T10:01:00Z")
        self.assertEqual(self.machine.list_tasks(), [])
        self.assertEqual(len(self.machine.list_tasks(include_archived=True)), 1)
        events = self.machine.get_events("repo-alpha", "task-001")
        self.assertEqual([event.to_state for event in events],
                         ["queued", "running", "verifying", "reviewing", "ready_to_merge", "archived"])
        self.assertEqual([event.from_state for event in events],
                         [None, "queued", "running", "verifying", "reviewing", "ready_to_merge"])
        self.assertEqual([event.event_id for event in events], sorted(event.event_id for event in events))

    def test_illegal_transition_does_not_change_database_or_snapshot(self):
        original = self.create()
        before = self.state_path.read_bytes()
        for state in ("ready_to_merge", "verifying", "reviewing", "unknown"):
            with self.subTest(state=state), self.assertRaises(InvalidTransitionError):
                self.transition(state)
            self.assertEqual(self.machine.get_task("repo-alpha", "task-001"), original)
            self.assertEqual(self.state_path.read_bytes(), before)
            self.assertEqual(len(self.machine.get_events("repo-alpha", "task-001")), 1)
        self.transition("archived")
        with self.assertRaises(InvalidTransitionError):
            self.transition("running")

    def test_transition_table_is_enforced_for_every_state_pair(self):
        for from_state, destinations in ALLOWED_TRANSITIONS.items():
            for to_state in ALLOWED_TRANSITIONS:
                if from_state == to_state:
                    continue
                task_id = f"{from_state}-{to_state}"
                with self.subTest(from_state=from_state, to_state=to_state):
                    contract = replace(self.contract, task_id=task_id, branch=f"ocx/{task_id}")
                    self.machine.create_task(contract, publish=False)
                    if from_state not in ("queued", "running"):
                        self.machine.transition_task("repo-alpha", task_id, "running",
                                                     source="test", publish=False)
                    if from_state != "queued":
                        self.machine.transition_task("repo-alpha", task_id, from_state,
                                                     source="test", publish=False)
                    if to_state in destinations:
                        updated = self.machine.transition_task(
                            "repo-alpha", task_id, to_state, source="test", publish=False,
                        )
                        self.assertEqual(updated.state, to_state)
                    else:
                        with self.assertRaises(InvalidTransitionError):
                            self.machine.transition_task("repo-alpha", task_id, to_state,
                                                         source="test", publish=False)

    def test_same_state_metadata_update_is_audited_and_published(self):
        self.create()
        self.transition("running", now_iso="2026-12-01T10:01:00Z")
        updated = self.transition(
            "running", herdr_pane_id="pane-001", herdr_agent="codex", herdr_state="working",
            backend="local", executor="codex", model="model-alpha", review_rounds=1,
            last_review_lane="review-alpha", reason="Checking the feature",
            now_iso="2026-12-01T10:02:00Z",
        )
        self.assertEqual(updated.herdr_pane_id, "pane-001")
        self.assertEqual(updated.herdr_agent, "codex")
        self.assertEqual(updated.herdr_state, "working")
        self.assertEqual(updated.backend, "local")
        self.assertEqual(updated.executor, "codex")
        self.assertEqual(updated.model, "model-alpha")
        self.assertEqual(updated.review_rounds, 1)
        self.assertEqual(updated.last_review_lane, "review-alpha")
        self.assertEqual(updated.started_at, "2026-12-01T10:01:00Z")
        self.assertEqual(self.read_state()["tasks"][0]["summary"], "Checking the feature")
        event = self.machine.get_events("repo-alpha", "task-001")[-1]
        self.assertEqual((event.from_state, event.to_state), ("running", "running"))
        self.assertEqual(event.reason, "Checking the feature")
        self.assertEqual(event.source, "test")
        self.assertEqual(event.created_at, "2026-12-01T10:02:00Z")

    def test_identical_same_state_update_is_a_noop(self):
        original = self.create()
        with patch.object(self.machine, "publish_state") as publisher:
            self.assertEqual(self.transition("queued"), original)
            self.assertEqual(self.transition("queued", executor="claude"), original)
            publisher.assert_not_called()
        self.assertEqual(len(self.machine.get_events("repo-alpha", "task-001")), 1)

    def test_duplicate_active_task_refused(self):
        original = self.create()
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.create()
        self.assertEqual(self.machine.get_task("repo-alpha", "task-001"), original)
        self.assertEqual(len(self.machine.get_events("repo-alpha", "task-001")), 1)

    def test_archived_task_can_be_replaced_without_losing_audit_history(self):
        self.create()
        self.transition("running", herdr_pane_id="pane-001")
        self.transition("archived", reason="Complete")
        replacement = self.machine.create_task(
            replace(self.contract, goal="Start a new attempt"), now_iso="2026-12-02T10:00:00Z",
        )
        self.assertEqual(replacement.state, "queued")
        self.assertEqual(replacement.goal, "Start a new attempt")
        self.assertIsNone(replacement.reason)
        self.assertIsNone(replacement.herdr_pane_id)
        self.assertIsNone(replacement.started_at)
        self.assertIsNone(replacement.completed_at)
        self.assertEqual(len(self.machine.list_tasks(include_archived=True)), 1)
        events = self.machine.get_events("repo-alpha", "task-001")
        self.assertEqual(len(events), 4)
        self.assertIsNone(events[-1].from_state)
        self.assertEqual(events[-1].source, "cut")

    def test_find_task_missing_exact_and_ambiguous(self):
        with self.assertRaises(TaskNotFoundError):
            self.machine.find_task("task-001")
        self.create()
        self.assertEqual(self.machine.find_task("task-001").project, "repo-alpha")
        with self.assertRaises(TaskNotFoundError):
            self.machine.find_task("task-00")
        self.machine.create_task(replace(self.contract, project="repo-beta"))
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.machine.find_task("task-001")
        self.assertEqual(self.machine.find_task("task-001", project="repo-beta").project, "repo-beta")
        with self.assertRaises(TaskNotFoundError):
            self.machine.find_task("task-001", project="repo-missing")

    def test_list_tasks_filters_project_and_archived(self):
        self.create()
        self.machine.create_task(replace(self.contract, project="repo-beta"))
        self.transition("archived")
        self.assertEqual([task.project for task in self.machine.list_tasks()], ["repo-beta"])
        self.assertEqual(self.machine.list_tasks(project="repo-alpha"), [])
        self.assertEqual(len(self.machine.list_tasks(project="repo-alpha", include_archived=True)), 1)
        self.assertEqual(len(self.machine.list_tasks(include_archived=True)), 2)

    def test_elapsed_summary_and_timestamp_semantics(self):
        self.create()
        self.transition("running", now_iso="2026-12-01T10:01:00Z")
        snapshot = self.machine.build_snapshot(now_iso="2026-12-01T10:02:30Z")
        self.assertEqual(snapshot.tasks[0].elapsed_sec, 90)
        self.assertEqual(snapshot.tasks[0].summary, "running (claude)")
        self.assertEqual(self.machine.build_snapshot(now_iso=self.initial_time).tasks[0].elapsed_sec, 0)
        self.transition("verifying", now_iso="2026-12-01T10:03:00Z")
        snapshot = self.machine.build_snapshot(now_iso="2026-12-01T10:03:00Z")
        self.assertEqual(snapshot.tasks[0].summary, "verifying")
        self.assertEqual(snapshot.tasks[0].elapsed_sec, 120)
        self.transition("reviewing", review_rounds=1, now_iso="2026-12-01T10:04:00Z")
        self.assertEqual(self.read_state()["tasks"][0]["summary"], "reviewing (R1)")
        self.transition("ready_to_merge", now_iso="2026-12-01T10:05:00Z")
        self.assertIsNone(self.read_state()["tasks"][0]["elapsed_sec"])
        self.assertEqual(self.read_state()["tasks"][0]["summary"], "ready to merge")
        restarted = self.transition("running", now_iso="2026-12-01T10:06:00Z")
        self.assertEqual(restarted.started_at, "2026-12-01T10:01:00Z")
        self.assertIsNone(restarted.completed_at)

    def test_failure_retry_and_reason_reset(self):
        self.create()
        failed = self.transition("failed", reason="Executor stopped", now_iso="2026-12-01T10:01:00Z")
        self.assertEqual(failed.completed_at, "2026-12-01T10:01:00Z")
        self.assertEqual(self.read_state()["tasks"][0]["summary"], "Executor stopped")
        running = self.transition("running", now_iso="2026-12-01T10:02:00Z")
        self.assertIsNone(running.reason)
        self.assertIsNone(running.completed_at)
        self.assertEqual(running.started_at, "2026-12-01T10:02:00Z")
        self.transition("needs_you", reason="Need a decision")
        self.assertEqual(self.read_state()["counts"]["needs_you"], 1)
        self.transition("running")
        self.assertEqual(self.read_state()["tasks"][0]["summary"], "running (claude)")

    def test_snapshot_sorts_priority_then_newest_update(self):
        specifications = (
            ("run-old", "running", "2026-12-01T10:01:00Z"),
            ("run-new", "running", "2026-12-01T10:02:00Z"),
            ("ready", "ready_to_merge", "2026-12-01T10:03:00Z"),
            ("failed", "failed", "2026-12-01T10:04:00Z"),
            ("needs", "needs_you", "2026-12-01T10:00:00Z"),
        )
        for task_id, state, timestamp in specifications:
            contract = replace(self.contract, task_id=task_id, branch=f"ocx/{task_id}")
            self.machine.create_task(contract, publish=False)
            if state == "ready_to_merge":
                self.machine.transition_task("repo-alpha", task_id, "running", source="test", publish=False)
            self.machine.transition_task("repo-alpha", task_id, state, source="test",
                                         now_iso=timestamp, publish=False)
        snapshot = self.machine.build_snapshot(now_iso="2026-12-01T11:00:00Z")
        self.assertEqual([task.task_id for task in snapshot.tasks],
                         ["needs", "failed", "ready", "run-new", "run-old"])
        self.assertEqual(snapshot.counts, {"needs_you": 1, "failed": 1, "ready_to_merge": 1, "running": 2})

    def test_snapshot_orders_equivalent_timezones_correctly(self):
        self.create(publish=False)
        self.transition("running", now_iso="2026-12-01T12:00:00+02:00", publish=False)
        self.assertEqual(
            self.machine.build_snapshot(now_iso="2026-12-01T10:01:00Z").tasks[0].elapsed_sec, 60,
        )

    def test_publish_can_be_disabled_then_requested_explicitly(self):
        self.create(publish=False)
        self.assertFalse(self.state_path.exists())
        self.transition("running", publish=False)
        self.assertFalse(self.state_path.exists())
        snapshot = self.machine.publish_state(now_iso="2026-12-01T10:02:00Z")
        self.assertEqual(self.read_state(), snapshot.to_dict())

    def test_optional_state_path_and_context_manager(self):
        with TaskStateMachine(self.root / "other" / "ocx.db") as machine:
            machine.create_task(self.contract)
            self.assertEqual(machine.publish_state().counts["running"], 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            machine.list_tasks()

    def test_persists_across_connections(self):
        self.create()
        self.transition("running", model="model-alpha")
        with TaskStateMachine(self.db_path, self.state_path) as machine:
            self.assertEqual(machine.find_task("task-001").model, "model-alpha")
            self.assertEqual(len(machine.get_events("repo-alpha", "task-001")), 2)

    def test_event_failure_rolls_back_task_update(self):
        self.create()
        with patch.object(self.machine, "_record_event", side_effect=sqlite3.OperationalError("write failed")):
            with self.assertRaises(sqlite3.OperationalError):
                self.transition("running")
        self.assertEqual(self.machine.find_task("task-001").state, "queued")
        self.assertEqual(len(self.machine.get_events("repo-alpha", "task-001")), 1)
        self.assertEqual(self.read_state()["tasks"][0]["summary"], "queued")

    def test_event_failure_rolls_back_creation(self):
        with patch.object(self.machine, "_record_event", side_effect=sqlite3.OperationalError("write failed")):
            with self.assertRaises(sqlite3.OperationalError):
                self.create()
        self.assertIsNone(self.machine.get_task("repo-alpha", "task-001"))
        self.assertFalse(self.state_path.exists())

    def test_atomic_publication_preserves_old_snapshot_when_replace_fails(self):
        self.create()
        before = self.state_path.read_bytes()
        with patch("ocx.reconciler.os.replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                self.transition("running")
        self.assertEqual(self.state_path.read_bytes(), before)
        self.assertEqual(self.machine.find_task("task-001").state, "running")
        self.assertEqual(list(self.state_path.parent.glob("*.tmp")), [])
        self.machine.publish_state()
        self.assertEqual(self.read_state()["tasks"][0]["summary"], "running (claude)")

    def test_publication_occurs_after_database_commit(self):
        seen_states = []

        def inspect_commit(snapshot, path):
            with sqlite3.connect(self.db_path) as connection:
                seen_states.append(connection.execute("SELECT state FROM tasks").fetchone()[0])
                count = connection.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]
                self.assertEqual(count, len(seen_states))
            write_state_atomic(snapshot, path)

        with patch("ocx.state_machine.write_state_atomic", side_effect=inspect_commit):
            self.create()
            self.transition("running")
        self.assertEqual(seen_states, ["queued", "running"])

    def test_missing_task_and_invalid_metadata(self):
        with self.assertRaises(TaskNotFoundError):
            self.transition("running")
        self.create()
        for changes in ({"review_rounds": -1}, {"review_rounds": True}, {"executor": "unknown"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.transition("running", **changes)
        with self.assertRaises(ValueError):
            self.machine.transition_task("repo-alpha", "task-001", "running", source="")
        self.assertEqual(len(self.machine.get_events("repo-alpha", "task-001")), 1)


if __name__ == "__main__":
    unittest.main()


class SessionQualifiedBindingTests(unittest.TestCase):
    """CP03-3 / CP03-4: bindings are (session, pane)-qualified and version-fenced."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.machine = TaskStateMachine(root / "ocx.db", root / "state.json")
        self.addCleanup(self.machine.close)
        for task_id in ("t1", "t2", "t3"):
            self.machine.create_task(build_contract(
                task_id=task_id, project="p", repo_root="p", goal="g", allowed_paths=["src/"],
            ), now_iso="2026-12-15T10:00:00Z")

    def bind(self, task_id, session, pane, state="running", **kwargs):
        return self.machine.transition_task(
            "p", task_id, state, source="run:herdr", herdr_pane_id=pane, herdr_session=session, **kwargs,
        )

    def binding(self, task_id):
        return self.machine.get_runtime_binding("p", task_id)

    def event_count(self, task_id):
        return len(self.machine.get_events("p", task_id))

    def test_cp03_3_same_pane_id_in_two_sessions_coexists(self):
        self.bind("t1", "alpha", "w1:p3")
        self.bind("t2", "beta", "w1:p3")
        self.assertEqual(self.machine.get_task("p", "t1").herdr_pane_id, "w1:p3")
        self.assertEqual(self.machine.get_task("p", "t2").herdr_pane_id, "w1:p3")
        self.assertEqual((self.binding("t1")["herdr_session"], self.binding("t1")["status"]), ("alpha", "active"))
        self.assertEqual((self.binding("t2")["herdr_session"], self.binding("t2")["status"]), ("beta", "active"))

    def test_cp03_3_same_session_rebind_supersedes_the_old_owner(self):
        self.bind("t1", "alpha", "w1:p3")
        self.bind("t3", "alpha", "w1:p3")
        self.assertIsNone(self.machine.get_task("p", "t1").herdr_pane_id)
        self.assertIsNone(self.binding("t1"))
        old = self.machine.get_runtime_binding("p", "t1", include_inactive=True)
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(self.binding("t3")["herdr_session"], "alpha")

    def test_legacy_empty_session_is_a_wildcard(self):
        self.bind("t1", "alpha", "w1:p3")
        self.machine.transition_task("p", "t2", "running", source="run:herdr", herdr_pane_id="w1:p3")
        self.assertIsNone(self.machine.get_task("p", "t1").herdr_pane_id)
        self.assertEqual(self.machine.get_task("p", "t2").herdr_pane_id, "w1:p3")

    def test_binding_version_strictly_increases_and_is_never_reused(self):
        self.bind("t1", "work", "w1:p3")
        self.assertEqual(self.binding("t1")["binding_version"], 1)
        self.machine.transition_task("p", "t1", "failed", source="exit:herdr", herdr_pane_id="", herdr_state="closed")
        closed = self.machine.get_runtime_binding("p", "t1", include_inactive=True)
        self.assertEqual((closed["status"], closed["runtime_health"]), ("closed", "closed"))
        self.bind("t1", "work", "w1:p3")  # the very same (session, pane) again
        self.assertEqual(self.binding("t1")["binding_version"], 2)
        self.bind("t1", "other", "w1:p3")  # same pane, new session
        self.assertEqual(self.binding("t1")["binding_version"], 3)
        versions = [row[0] for row in self.machine.connection.execute(
            "SELECT binding_version FROM task_runtime_bindings WHERE task_id = 't1' ORDER BY binding_version")]
        self.assertEqual(versions, [1, 2, 3])

    def test_cp03_4_late_observation_of_an_old_binding_version_is_refused(self):
        self.bind("t1", "work", "w1:p3")
        self.machine.transition_task("p", "t1", "failed", source="exit:herdr", herdr_pane_id="", herdr_state="closed")
        self.bind("t1", "work", "w1:p3")
        before_task = self.machine.get_task("p", "t1")
        before_events = self.event_count("t1")
        before_rows = self.machine.connection.execute("SELECT * FROM task_runtime_bindings").fetchall()
        result = self.machine.observe_runtime(
            "p", "t1", expected_attempt_id=1, expected_binding_version=1, herdr_session="work",
            pane_id="w1:p3", observed_health="closed",
        )
        self.assertEqual((result.applied, result.reason), (False, "stale_binding_version"))
        self.assertEqual(self.machine.get_task("p", "t1"), before_task)
        self.assertEqual(self.event_count("t1"), before_events)
        self.assertEqual(
            [tuple(r) for r in self.machine.connection.execute("SELECT * FROM task_runtime_bindings").fetchall()],
            [tuple(r) for r in before_rows],
        )

    def test_observation_with_wrong_session_is_a_binding_mismatch(self):
        self.bind("t1", "alpha", "w1:p3")
        result = self.machine.observe_runtime(
            "p", "t1", expected_attempt_id=1, expected_binding_version=1, herdr_session="beta",
            pane_id="w1:p3", observed_health="closed",
        )
        self.assertEqual((result.applied, result.reason), (False, "binding_mismatch"))
        self.assertEqual(self.machine.get_task("p", "t1").state, "running")

    def test_cp03_4_recut_rejects_an_attempt_one_observation(self):
        self.bind("t1", "work", "w1:p3")
        self.machine.transition_task("p", "t1", "archived", source="cancel", herdr_pane_id="", herdr_state="closed")
        recut = self.machine.create_task(build_contract(
            task_id="t1", project="p", repo_root="p", goal="g", allowed_paths=["src/"],
        ))
        self.assertEqual(recut.attempt_id, 2)
        self.bind("t1", "work", "w1:p3")
        self.assertEqual((self.binding("t1")["attempt_id"], self.binding("t1")["binding_version"]), (2, 1))
        result = self.machine.observe_runtime(
            "p", "t1", expected_attempt_id=1, expected_binding_version=1, herdr_session="work",
            pane_id="w1:p3", observed_health="closed",
        )
        self.assertEqual((result.applied, result.reason), (False, "stale_attempt"))
        self.assertEqual(self.machine.get_task("p", "t1").state, "running")
        # Audit history survives the recut.
        self.assertEqual(self.machine.connection.execute(
            "SELECT COUNT(*) FROM task_runtime_bindings WHERE task_id = 't1' AND attempt_id = 1").fetchone()[0], 1)

    def test_unknown_health_is_written_only_on_change_and_never_fails_the_task(self):
        self.bind("t1", "alpha", "w1:p7")
        events = self.event_count("t1")
        for _ in range(2):
            result = self.machine.observe_runtime(
                "p", "t1", expected_attempt_id=1, expected_binding_version=1, herdr_session="alpha",
                pane_id="w1:p7", observed_health="unknown",
            )
        self.assertEqual((result.applied, result.changed), (True, False))
        task = self.machine.get_task("p", "t1")
        self.assertEqual((task.state, task.herdr_pane_id), ("running", "w1:p7"))
        self.assertEqual(self.binding("t1")["runtime_health"], "unknown")
        self.assertEqual(self.event_count("t1"), events)

    def test_closed_observation_fails_the_task_and_closes_the_binding_atomically(self):
        self.bind("t1", "gamma", "w2:p9")
        result = self.machine.observe_runtime(
            "p", "t1", expected_attempt_id=1, expected_binding_version=1, herdr_session="gamma",
            pane_id="w2:p9", observed_health="closed",
        )
        self.assertTrue(result.applied)
        task = self.machine.get_task("p", "t1")
        self.assertEqual((task.state, task.herdr_pane_id, task.herdr_state), ("failed", None, "closed"))
        closed = self.machine.get_runtime_binding("p", "t1", include_inactive=True)
        self.assertEqual((closed["status"], closed["runtime_health"]), ("closed", "closed"))
        self.assertEqual(self.machine.get_events("p", "t1")[-1].source, "reconcile:herdr")

    def test_snapshot_carries_binding_fields_only_for_session_bound_tasks(self):
        self.bind("t1", "alpha", "w1:p3")
        self.machine.transition_task("p", "t2", "running", source="run:herdr", herdr_pane_id="w9:p9")
        tasks = {t["task_id"]: t for t in self.machine.build_snapshot().to_dict()["tasks"]}
        self.assertEqual(
            {k: tasks["t1"][k] for k in ("herdr_session", "binding_version", "runtime_health")},
            {"herdr_session": "alpha", "binding_version": 1, "runtime_health": "live"},
        )
        for name in ("herdr_session", "binding_version", "runtime_health"):
            self.assertNotIn(name, tasks["t2"])
            self.assertNotIn(name, tasks["t3"])
