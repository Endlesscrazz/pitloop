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
from unittest.mock import patch

from ocx.reconciler import reconcile_state
from ocx.schema import SQLITE_DDL, StateSnapshot
from ocx.state_machine import (
    TaskStateMachine, clear_planner_wait, list_planner_waits_from_connection, set_planner_wait,
    write_state_snapshot,
)
from ocx import cli
from ocx.reconciler import state_lock_path, state_snapshot_lock, write_state_atomic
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
                             ("elicitation_dialog", "waiting for your answer")):
            with self.subTest(kind=kind):
                self.call("notification", {"notification_type": kind})
                waits = self.waits()
                self.assertEqual(len(waits), 1)
                self.assertEqual(waits[0]["reason"], reason)
                self.assertEqual(waits[0]["planner_name"], "billing-planner")
        self.assertEqual(json.loads(self.state.read_text())["planner_waits"][0]["pane_id"], "w3:p1")

    def test_idle_prompt_notification_is_ignored_even_with_waiting_message(self):
        self.call("notification", {"notification_type": "idle_prompt", "message": "Claude is waiting for your input"})
        self.assertEqual(self.waits(), [])

    def test_non_ask_stop_clears_existing_planner_wait(self):
        self.call("notification", {"notification_type": "permission_prompt"})
        self.assertEqual(len(self.waits()), 1)
        self.call("stop", {"last_assistant_message": "Done: task marked complete."})
        self.assertEqual(self.waits(), [])
        self.assertNotIn("planner_waits", json.loads(self.state.read_text()))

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

    def test_stop_handoff_records_waiting_for_reply(self):
        for text in ("When both exist, tell me 'done'.", "Complete it when you're ready."):
            with self.subTest(text=text):
                self.call("stop", {"last_assistant_message": text})
                self.assertEqual(self.waits()[0]["reason"], "waiting for your reply")
                self.assertEqual(json.loads(self.state.read_text())["planner_waits"][0]["pane_id"], "w3:p1")
                self.call("session-end", {})

    def test_stop_question_records_asked_a_question(self):
        self.call("stop", {"last_assistant_message": "Built it.\nWhich branch goes next?"})
        self.assertEqual(self.waits()[0]["reason"], "asked a question")

    def test_stop_passive_status_and_code_fences_record_nothing(self):
        self.call("stop", {"last_assistant_message": "Waiting on executor Stop ping. Tests are running."})
        self.call("stop", {"last_assistant_message": "Done.\n```\nx = a ? b : c?\ntell me\n```"})
        self.call("stop", {})
        self.assertEqual(self.waits(), [])

    def test_stop_in_executor_never_records(self):
        payload = {"last_assistant_message": "Want me to continue?"}
        self.call("stop", payload, env={**self.env, "OCX_ROLE": "executor"})
        self.assertEqual(self.waits(), [])

    def test_user_prompt_submit_clears_wait(self):
        for event in ("user-prompt-submit", "user_prompt_submit"):
            with self.subTest(event=event):
                self.call("stop", {"last_assistant_message": "Want me to continue?"})
                self.assertEqual(len(self.waits()), 1)
                self.call(event, {"prompt": "yes"})
                self.assertEqual(self.waits(), [])
                self.assertNotIn("planner_waits", json.loads(self.state.read_text()))

    def test_herdr_pane_label_beats_role_and_folder(self):
        names = []
        for label in ("api-planner", "prod-planner"):
            env = {**self.env, "HERDR_PANE_LABEL": label}
            self.call("stop", {"last_assistant_message": "Want me to continue?"}, env=env)
            names.append(self.waits()[0]["planner_name"])
        self.assertEqual(names, ["api-planner", "prod-planner"])

    def test_stop_never_falls_back_to_notification_matching(self):
        self.call("stop", {"message": "Tests passed. No approval needed."})
        self.call("stop", {"last_assistant_message": "Done.\n```\npermission approval\n```"})
        self.assertEqual(self.waits(), [])

    def test_herdr_pane_get_json_shapes_resolve_label(self):
        from ocx.universal_hook import _herdr_pane_label
        shapes = ({"result": {"pane": {"label": "prod-planner", "terminal_title_stripped": "prod-planner"}}},
                  {"pane": {"terminal_title_stripped": "prod-planner"}}, {"label": "prod-planner"})
        env = {"HERDR_PANE_ID": "w3:p1", "PATH": "/x"}
        for shape in shapes:
            with self.subTest(shape=shape), patch("shutil.which", return_value="/x/herdr"), \
                    patch("subprocess.run", return_value=unittest.mock.Mock(stdout=json.dumps(shape))):
                self.assertEqual(_herdr_pane_label(env), "prod-planner")
        env2 = {k: v for k, v in self.env.items() if k != "PITLOOP_SESSION_ROLE"}
        with patch("shutil.which", return_value="/x/herdr"), patch("subprocess.run", return_value=unittest.mock.Mock(
                stdout=json.dumps(shapes[0]))):
            self.call("stop", {"last_assistant_message": "Want me to continue?"}, env=env2)
        self.assertEqual(self.waits()[0]["planner_name"], "prod-planner")

    def test_cli_user_prompt_submit_clears_wait(self):
        self.call("stop", {"last_assistant_message": "Want me to continue?"})
        self.assertEqual(len(self.waits()), 1)
        with patch.dict(os.environ, self.env, clear=True), patch("ocx.cli._read_rollover_stdin",
                                                     return_value={"cwd": str(self.root)}):
            code = cli.main(["hook", "--event", "user-prompt-submit", "--db", str(self.db)])
        self.assertEqual(code, 0)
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
        holder = os.open(state_lock_path(self.state), os.O_RDWR | os.O_CREAT)
        self.addCleanup(lambda: os.close(holder))
        fcntl.flock(holder, fcntl.LOCK_EX)
        started = time.monotonic()
        _refresh_state_planner_waits(self.connection, self.env)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(self.published_ids(), [])  # skipped, never blocked or raised
        fcntl.flock(holder, fcntl.LOCK_UN)
        with state_snapshot_lock(self.state, blocking=False, timeout_sec=0) as held:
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


class SyncPathAndSharedLockTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="planner-waits-cli-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "state.json"
        self.db = self.root / "ocx.db"
        with closing(sqlite3.connect(self.db)) as connection:
            connection.executescript(SQLITE_DDL)
            set_planner_wait(connection, pane_id="w5:p1", planner_name="billing-planner",
                             reason="waiting for your answer", session="work")
        (self.root / "logs").mkdir()
        self.env = {"OCX_STATE_PATH": str(self.state)}

    def sync(self):
        import argparse

        arguments = argparse.Namespace(
            db=self.db, logs_dir=self.root / "logs", state_out=self.state, json=False,
        )
        # Token-log scanning walks the real home directory; it is irrelevant to the state path under test.
        with patch("ocx.cli.list_herdr_agents", return_value=[]), patch("ocx.cli.sync_token_logs"):
            return cli._sync(arguments, emit=False)

    def test_real_sync_publishes_active_planner_waits_to_file_and_payload(self):
        payload = self.sync()
        self.assertEqual([w["pane_id"] for w in payload["planner_waits"]], ["w5:p1"])
        self.assertEqual(payload["planner_waits"][0]["session"], "work")
        published = json.loads(self.state.read_text())
        self.assertEqual(published["planner_waits"], payload["planner_waits"])

    def test_real_sync_keeps_planner_waits_when_telemetry_wraps_the_snapshot(self):
        from ocx.schema import TokenSummary

        summary = TokenSummary(today_total_tokens=10)
        with patch("ocx.cli.get_today_telemetry", return_value=summary):
            payload = self.sync()
        self.assertIn("telemetry", payload)
        self.assertEqual([w["pane_id"] for w in payload["planner_waits"]], ["w5:p1"])
        self.assertEqual([w["pane_id"] for w in json.loads(self.state.read_text())["planner_waits"]], ["w5:p1"])

    def test_sync_without_waits_omits_the_key(self):
        with closing(sqlite3.connect(self.db)) as connection:
            clear_planner_wait(connection, "w5:p1")
        self.assertNotIn("planner_waits", self.sync())

    def test_interleaved_sync_and_hook_refresh_never_lose_newer_updates(self):
        self.sync()
        errors = []

        def hook_loop():
            try:
                with closing(sqlite3.connect(self.db, timeout=5)) as connection:
                    for _ in range(40):
                        _refresh_state_planner_waits(connection, self.env)
            except Exception as error:  # pragma: no cover - failure path
                errors.append(error)

        thread = threading.Thread(target=hook_loop)
        thread.start()
        for index in range(15):
            snapshot = StateSnapshot(
                version=1, updated_at=f"2026-12-10T12:00:{index:02d}Z", counts={"running": index}, tasks=[],
            )
            write_state_atomic(snapshot, self.state)
            published = json.loads(self.state.read_text())  # every read sees a complete document
            self.assertIn("counts", published)
        thread.join(timeout=60)
        self.assertEqual(errors, [])
        final = json.loads(self.state.read_text())
        # The hook only patches planner_waits inside the lock, so the newest sync write survives intact.
        self.assertEqual(final["updated_at"], "2026-12-10T12:00:14Z")
        self.assertEqual(final["counts"], {"running": 14})

    def test_blocked_hook_skips_instead_of_writing_unlocked(self):
        self.sync()
        before = self.state.read_text()
        with closing(sqlite3.connect(self.db)) as connection:
            clear_planner_wait(connection, "w5:p1")
            with state_snapshot_lock(self.state, blocking=True):
                started = time.monotonic()
                # A separate fd in the same thread would hit the re-entrancy shortcut, so contend from a thread.
                def contend():
                    with closing(sqlite3.connect(self.db, timeout=5)) as other:
                        _refresh_state_planner_waits(other, self.env)

                worker = threading.Thread(target=contend)
                worker.start()
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
                self.assertLess(time.monotonic() - started, 2.0)
            self.assertEqual(self.state.read_text(), before)  # skipped: nothing written without the lock
            _refresh_state_planner_waits(connection, self.env)
        self.assertNotIn("planner_waits", json.loads(self.state.read_text()))

    def test_writer_lock_is_blocking_and_reentrant(self):
        with state_snapshot_lock(self.state, blocking=True) as outer:
            self.assertTrue(outer)
            with state_snapshot_lock(self.state, blocking=True) as inner:
                self.assertTrue(inner)
            write_state_atomic(StateSnapshot(version=1, updated_at="t", counts={}), self.state)
        waited = []
        holder_ready = threading.Event()
        release = threading.Event()

        def holder():
            with state_snapshot_lock(self.state, blocking=True):
                holder_ready.set()
                release.wait(5)

        thread = threading.Thread(target=holder)
        thread.start()
        holder_ready.wait(5)

        def writer():
            started = time.monotonic()
            write_state_atomic(StateSnapshot(version=1, updated_at="w", counts={}), self.state)
            waited.append(time.monotonic() - started)

        write_thread = threading.Thread(target=writer)
        write_thread.start()
        time.sleep(0.2)
        self.assertTrue(write_thread.is_alive())  # writer waits for the lock instead of racing
        release.set()
        thread.join(5)
        write_thread.join(5)
        self.assertEqual(json.loads(self.state.read_text())["updated_at"], "w")
        self.assertGreaterEqual(waited[0], 0.15)


if __name__ == "__main__":
    unittest.main()
