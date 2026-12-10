"""Hermetic tests for planner_waits storage, snapshot publishing, and hook capture/auto-clear."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

import fcntl
import threading
import time

from ocx.reconciler import reconcile_state
from ocx.schema import SQLITE_DDL, StateSnapshot
from ocx.state_machine import (
    TaskStateMachine, clear_planner_wait, list_planner_waits_from_connection, set_planner_wait,
    state_file_lock, write_state_snapshot,
)
from ocx.universal_hook import _refresh_state_planner_waits
from ocx.universal_hook import handle_universal_hook


class PlannerWaitStorageTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)

    def test_set_creates_table_and_upserts_by_pane(self):
        set_planner_wait(self.connection, pane_id="w1:p1", planner_name="a", reason="permission prompt",
                         now_iso="2026-12-10T10:00:00Z")
        set_planner_wait(self.connection, pane_id="w1:p1", planner_name="a", reason="waiting for input",
                         now_iso="2026-12-10T10:05:00Z")
        waits = list_planner_waits_from_connection(self.connection, max_age_hours=10**6)
        self.assertEqual(len(waits), 1)
        self.assertEqual(waits[0]["reason"], "waiting for input")
        self.assertEqual(set(waits[0]), {
            "pane_id", "session", "planner_name", "project", "harness", "reason", "updated_at",
        })

    def test_clear_reports_whether_row_existed(self):
        self.assertFalse(clear_planner_wait(self.connection, "missing"))  # legacy DB: no table
        set_planner_wait(self.connection, pane_id="p", planner_name="a", reason="r")
        self.assertTrue(clear_planner_wait(self.connection, "p"))
        self.assertFalse(clear_planner_wait(self.connection, "p"))

    def test_list_tolerates_missing_table_orders_newest_first_and_drops_stale(self):
        self.assertEqual(list_planner_waits_from_connection(self.connection), [])
        set_planner_wait(self.connection, pane_id="old", planner_name="a", reason="r",
                         now_iso="2020-01-01T00:00:00Z")
        set_planner_wait(self.connection, pane_id="b", planner_name="b", reason="r",
                         now_iso="2026-12-10T10:00:00Z")
        set_planner_wait(self.connection, pane_id="c", planner_name="c", reason="r",
                         now_iso="2026-12-10T11:00:00Z")
        waits = list_planner_waits_from_connection(
            self.connection, now_epoch=1796900000.0,  # 2026-12-10T11:33Z
        )
        self.assertEqual([w["pane_id"] for w in waits], ["c", "b"])

    def test_ddl_declares_planner_waits(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.executescript(SQLITE_DDL)
            columns = [row[1] for row in connection.execute("PRAGMA table_info(planner_waits)")]
        self.assertEqual(columns, ["pane_id", "session", "planner_name", "project", "harness",
                                   "reason", "updated_at"])


class SnapshotTests(unittest.TestCase):
    def test_snapshot_omits_key_when_empty_and_includes_when_present(self):
        base = StateSnapshot(version=1, updated_at="t", counts={})
        self.assertNotIn("planner_waits", base.to_dict())
        wait = {"pane_id": "p", "session": None, "planner_name": "n", "project": None,
                "harness": "claude", "reason": "r", "updated_at": "t"}
        with_wait = StateSnapshot(version=1, updated_at="t", counts={}, planner_waits=[wait])
        self.assertEqual(with_wait.to_dict()["planner_waits"], [wait])

    def test_publish_state_includes_planner_waits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            machine = TaskStateMachine(db_path=root / "ocx.db", state_path=root / "state.json")
            try:
                set_planner_wait(machine.connection, pane_id="w2:p2", planner_name="planner",
                                 reason="permission prompt")
                machine.publish_state()
            finally:
                machine.connection.close()
            published = json.loads((root / "state.json").read_text())
        self.assertEqual(published["planner_waits"][0]["pane_id"], "w2:p2")


class HookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="planner-waits-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        with closing(sqlite3.connect(self.db)) as connection:
            connection.executescript(SQLITE_DDL)
        self.state.write_text(json.dumps({"version": 1, "counts": {}, "tasks": []}))
        self.env = {"HERDR_PANE_ID": "w3:p1", "PITLOOP_SESSION_ROLE": "billing-planner",
                    "OCX_STATE_PATH": str(self.state)}

    def call(self, event, payload, env=None):
        return handle_universal_hook(
            event, payload, cwd=self.root, env=self.env if env is None else env, db_path=self.db,
        )

    def waits(self):
        with closing(sqlite3.connect(self.db)) as connection:
            return list_planner_waits_from_connection(connection)

    def test_notification_types_record_reason_and_refresh_state(self):
        for kind, reason in (("permission_prompt", "permission prompt"),
                             ("elicitation_dialog", "waiting for your answer"),
                             ("idle_prompt", "waiting for input")):
            with self.subTest(kind=kind):
                self.call("notification", {"notification_type": kind})
                waits = self.waits()
                self.assertEqual(len(waits), 1)
                self.assertEqual(waits[0]["reason"], reason)
                self.assertEqual(waits[0]["planner_name"], "billing-planner")
        self.assertEqual(json.loads(self.state.read_text())["planner_waits"][0]["pane_id"], "w3:p1")

    def test_message_regex_matches_and_unrelated_message_is_ignored(self):
        self.call("notification", {"message": "Claude needs your permission to use Bash"})
        self.assertEqual(self.waits()[0]["reason"], "permission prompt")
        self.call("session-end", {})
        self.call("notification", {"message": "Build finished"})
        self.assertEqual(self.waits(), [])

    def test_pre_tool_and_session_end_clear_row_and_state(self):
        for event in ("pre-tool", "session-end"):
            with self.subTest(event=event):
                self.call("notification", {"notification_type": "permission_prompt"})
                self.assertEqual(len(self.waits()), 1)
                self.call(event, {"tool_name": "Bash", "tool_input": {"command": "ls"}})
                self.assertEqual(self.waits(), [])
                self.assertNotIn("planner_waits", json.loads(self.state.read_text()))

    def test_session_comes_only_from_herdr_session_never_the_conversation_id(self):
        payload = {"notification_type": "permission_prompt", "session_id": "conv-uuid-123"}
        self.call("notification", payload)
        self.assertIsNone(self.waits()[0]["session"])
        self.call("notification", payload, env={**self.env, "HERDR_SESSION": "  work  "})
        self.assertEqual(self.waits()[0]["session"], "work")
        self.call("notification", payload, env={**self.env, "HERDR_SESSION": "   "})
        self.assertIsNone(self.waits()[0]["session"])

    def test_executor_and_paneless_sessions_never_record(self):
        payload = {"notification_type": "permission_prompt"}
        self.call("notification", payload, env={**self.env, "OCX_ROLE": "executor"})
        self.call("notification", payload, env={"OCX_STATE_PATH": str(self.state)})
        self.assertEqual(self.waits(), [])

    def test_missing_database_is_never_created_and_hook_fails_open(self):
        missing = self.root / "absent.db"
        harness, response = handle_universal_hook(
            "notification", {"notification_type": "permission_prompt"},
            cwd=self.root, env=self.env, db_path=missing,
        )
        self.assertEqual(response, {})
        self.assertFalse(missing.exists())
        handle_universal_hook("pre-tool", {"tool_name": "Bash", "tool_input": {"command": "ls"}},
                              cwd=self.root, env=self.env, db_path=missing)
        self.assertFalse(missing.exists())

    def test_legacy_database_without_table_is_tolerated_on_pre_tool(self):
        legacy = self.root / "legacy.db"
        with closing(sqlite3.connect(legacy)) as connection:
            connection.execute("CREATE TABLE t (x)")
        _, response = handle_universal_hook(
            "pre-tool", {"tool_name": "Bash", "tool_input": {"command": "ls"}},
            cwd=self.root, env=self.env, db_path=legacy,
        )
        self.assertEqual(response, {})


class StateSyncAndLockTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="planner-waits-sync-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "state.json"
        self.db = self.root / "ocx.db"
        self.connection = sqlite3.connect(self.db)
        self.addCleanup(self.connection.close)
        self.connection.executescript(SQLITE_DDL)
        self.env = {"OCX_STATE_PATH": str(self.state)}

    def wait_row(self, pane_id="w2:p2"):
        set_planner_wait(self.connection, pane_id=pane_id, planner_name="billing-planner",
                         reason="permission prompt")

    def published_ids(self):
        return [w["pane_id"] for w in json.loads(self.state.read_text()).get("planner_waits", [])]

    def test_reconcile_output_keeps_active_waits_when_written_through_write_state_snapshot(self):
        self.wait_row()
        snapshot = reconcile_state([], [], now_iso="2026-12-10T12:00:00Z")
        self.assertIsNone(snapshot.planner_waits)  # reconcile_state alone knows nothing of waits
        write_state_snapshot(snapshot, self.state, connection=self.connection)
        self.assertEqual(self.published_ids(), ["w2:p2"])

    def test_snapshot_built_before_a_clear_cannot_restore_the_alert(self):
        self.wait_row()
        stale = StateSnapshot(version=1, updated_at="t", counts={}, planner_waits=list_planner_waits_from_connection(self.connection))
        clear_planner_wait(self.connection, "w2:p2")
        write_state_snapshot(stale, self.state, connection=self.connection)
        self.assertNotIn("planner_waits", json.loads(self.state.read_text()))

    def test_hook_refresh_patches_only_waits_and_keeps_a_newer_snapshot(self):
        self.wait_row()
        newer = StateSnapshot(version=1, updated_at="2026-12-10T13:00:00Z", counts={"running": 2}, tasks=[])
        write_state_snapshot(newer, self.state)  # no connection: written as-is
        _refresh_state_planner_waits(self.connection, self.env)
        published = json.loads(self.state.read_text())
        self.assertEqual(published["updated_at"], "2026-12-10T13:00:00Z")
        self.assertEqual(published["counts"], {"running": 2})
        self.assertEqual(self.published_ids(), ["w2:p2"])
        clear_planner_wait(self.connection, "w2:p2")
        _refresh_state_planner_waits(self.connection, self.env)
        self.assertNotIn("planner_waits", json.loads(self.state.read_text()))

    def test_hook_refresh_skips_fast_while_another_writer_holds_the_lock(self):
        self.wait_row()
        write_state_snapshot(StateSnapshot(version=1, updated_at="t", counts={}), self.state)
        holder = os.open(str(self.state) + ".lock", os.O_RDWR | os.O_CREAT)
        self.addCleanup(lambda: os.close(holder))
        fcntl.flock(holder, fcntl.LOCK_EX)
        started = time.monotonic()
        _refresh_state_planner_waits(self.connection, self.env)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(self.published_ids(), [])  # skipped, never blocked or raised
        fcntl.flock(holder, fcntl.LOCK_UN)
        with state_file_lock(self.state, timeout_sec=0) as held:
            self.assertTrue(held)

    def test_concurrent_writers_converge_on_the_database_truth(self):
        write_state_snapshot(StateSnapshot(version=1, updated_at="t", counts={}), self.state)
        errors = []

        def worker(index):
            try:
                with closing(sqlite3.connect(self.db, timeout=5)) as connection:
                    for step in range(10):
                        pane = f"w{index}:p{step}"
                        set_planner_wait(connection, pane_id=pane, planner_name="n", reason="r")
                        write_state_snapshot(
                            StateSnapshot(version=1, updated_at="t", counts={}), self.state, connection=connection,
                        )
                        clear_planner_wait(connection, pane)
                        _refresh_state_planner_waits(connection, self.env)
            except Exception as error:  # pragma: no cover - failure path
                errors.append(error)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        with closing(sqlite3.connect(self.db)) as connection:
            _refresh_state_planner_waits(connection, self.env)
            self.assertEqual(list_planner_waits_from_connection(connection), [])
        self.assertEqual(self.published_ids(), [])
        json.loads(self.state.read_text())  # never left half-written


if __name__ == "__main__":
    unittest.main()
