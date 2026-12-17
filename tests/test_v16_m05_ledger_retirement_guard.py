"""v1.6 M05: no connection can run schema DDL on a retired legacy ledger.

Synthetic data only: SQLite files in a temporary directory, no process and no network. The central
case is a handle opened before the cutover: chmod does not revoke its writable descriptor, so only
a retirement check under the write lock can stop it.
"""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from ocx import lessons, loop_engine, port_lease, schema, state_machine, store, tokens
from ocx.delegate_jobs import DelegationJobs, PlannerInbox
from ocx.schema import OcxConfig
from ocx.state_machine import TaskStateMachine
from ocx.store import OcxStore

MARKER = {"migration_id": "mig-1", "target_profile": "work", "retired_at": "2026-12-17T01:11:00Z"}
LEGACY_DDL = "CREATE TABLE legacy_meta (k TEXT PRIMARY KEY, v TEXT)"
ENABLED = OcxConfig(background_delegation_enabled=True)
JOURNAL_MODES = ("delete", "wal")
# Initializers that read paths call (opens, lists, admission): on a current ledger they have
# nothing to create and must not wait for another writer's lock.
# Stores whose own BEGIN IMMEDIATE (delegate_jobs.py) runs before any schema code.
STORE_OWN_BEGIN = ("PlannerInbox", "DelegationJobs")
LOCK_FREE_WHEN_CURRENT = (
    "governance", "admission", "TaskStateMachine._ensure_schema", "TaskStateMachine()", "OcxStore()",
    "loop._ensure_tables", "loop._ensure_failover_table", "loop._ensure_loop_run_columns",
)


def setUpModule() -> None:
    """Isolated temp-DB inbox tests must not be blocked by an outer planner-notify disable.

    Both disable names are removed for this module only and restored when it ends.
    """
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    for name in ("OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_DISABLE_PLANNER_NOTIFY"):
        os.environ.pop(name, None)


def _construct(factory):
    """Run a constructor that opens its own connection, but hand it the pre-opened one."""
    def call(connection):
        path = connection.execute("PRAGMA database_list").fetchone()[2]
        real = sqlite3.connect

        def connect(database, *arguments, **options):
            return connection if str(database) == path else real(database, *arguments, **options)

        with mock.patch("sqlite3.connect", side_effect=connect):
            factory(Path(path))
    return call


def _bare_ensure_schema(connection):
    machine = object.__new__(TaskStateMachine)
    machine.connection = connection
    machine._ensure_schema()


# Entry points that also work inside a caller's open transaction.
NESTABLE = {
    "governance": schema.ensure_governance_schema,
    "runtime_bindings": schema.ensure_runtime_bindings_schema,
    "delegation_jobs": schema.ensure_delegation_jobs_schema,
    "planner_delivery": schema.ensure_planner_delivery_schema,
    "telemetry_v2": schema.ensure_telemetry_v2_schema,
    "admission": schema.ensure_admission_schema,
    "lessons_last_triggered": lessons.ensure_lessons_decay_schema,
    "task_lessons": lessons.ensure_task_lessons_schema,
    "loop._ensure_tables": loop_engine._ensure_tables,
    "loop._ensure_failover_table": loop_engine._ensure_failover_table,
    "loop._ensure_loop_run_columns": loop_engine._ensure_loop_run_columns,
    "port_leases": port_lease.ensure_port_leases_schema,
    "codex_session_totals": tokens._ensure_codex_session_totals,
    "agy_stream_totals": tokens._ensure_agy_stream_totals,
    "token_file_contexts": tokens._ensure_token_file_contexts,
}
ENTRY_POINTS = {
    **NESTABLE,
    "TaskStateMachine._ensure_schema": _bare_ensure_schema,
    "PlannerInbox": lambda connection: PlannerInbox(connection, profile="", config=ENABLED),
    "DelegationJobs": lambda connection: DelegationJobs(connection, profile="", config=ENABLED),
    "TaskStateMachine()": _construct(TaskStateMachine),
    "OcxStore()": _construct(OcxStore),
    "set_planner_wait": lambda connection: state_machine.set_planner_wait(
        connection, pane_id="w1:p1", planner_name="planner", reason="waiting"),
}


class LedgerTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.count = 0

    def ledger(self, mode="delete", ddl=LEGACY_DDL):
        self.count += 1
        path = self.root / f"ledger-{self.count}.db"
        with closing(sqlite3.connect(path)) as connection:
            connection.execute(f"PRAGMA journal_mode={mode}")
            connection.executescript(ddl)
        return path

    def current_ledger(self, mode="delete"):
        """A ledger on which every initializer has already run, so none has any DDL left to do."""
        path = self.ledger(mode)
        TaskStateMachine(path).close()
        OcxStore(path).close()
        for call in ENTRY_POINTS.values():
            with closing(sqlite3.connect(path)) as connection:
                call(connection)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute(f"PRAGMA journal_mode={mode}")
        return path

    def open(self, path, **options):
        connection = sqlite3.connect(path, **options)
        self.addCleanup(connection.close)
        return connection

    def retire(self, path):
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            schema.write_ledger_retired_marker(connection, **MARKER)
            connection.execute("COMMIT")

    def master(self, path):
        with closing(sqlite3.connect(path)) as connection:
            return connection.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()

    def assertRetired(self, call, *arguments, **options):
        with self.assertRaises(sqlite3.OperationalError) as caught:
            call(*arguments, **options)
        self.assertIn("'work'", str(caught.exception))
        self.assertIn("mig-1", str(caught.exception))


class MarkerTests(LedgerTestCase):
    def test_lifecycle(self):
        connection = self.open(self.ledger())
        connection.row_factory = sqlite3.Row
        before = connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
        self.assertIsNone(schema.read_ledger_retired_marker(connection))
        schema.assert_database_not_retired(connection)
        self.assertFalse(schema.clear_ledger_retired_marker(connection, migration_id="mig-1"))

        connection.execute("BEGIN IMMEDIATE")
        schema.write_ledger_retired_marker(connection, **MARKER)
        self.assertTrue(connection.in_transaction)
        connection.execute("COMMIT")
        self.assertEqual(schema.read_ledger_retired_marker(connection), MARKER)
        self.assertRetired(schema.assert_database_not_retired, connection)

        connection.execute("BEGIN IMMEDIATE")
        self.assertFalse(schema.clear_ledger_retired_marker(connection, migration_id="mig-2"))
        self.assertEqual(schema.read_ledger_retired_marker(connection), MARKER)
        self.assertTrue(schema.clear_ledger_retired_marker(connection, migration_id="mig-1"))
        self.assertTrue(connection.in_transaction)
        connection.execute("COMMIT")
        self.assertIsNone(schema.read_ledger_retired_marker(connection))
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0], before)

    def test_write_and_clear_belong_to_the_caller_transaction(self):
        path = self.ledger()
        connection = self.open(path)
        before = self.master(path)
        connection.execute("BEGIN IMMEDIATE")
        schema.write_ledger_retired_marker(connection, **MARKER)
        connection.execute("ROLLBACK")
        self.assertEqual(self.master(path), before)

        self.retire(path)
        connection.execute("BEGIN IMMEDIATE")
        self.assertTrue(schema.clear_ledger_retired_marker(connection, migration_id="mig-1"))
        connection.execute("ROLLBACK")
        self.assertEqual(schema.read_ledger_retired_marker(connection), MARKER)

    def test_a_second_write_is_idempotent_only_for_the_same_migration_and_target(self):
        path = self.ledger()
        self.retire(path)
        connection = self.open(path)
        connection.execute("BEGIN IMMEDIATE")
        schema.write_ledger_retired_marker(connection, **{**MARKER, "retired_at": "later"})
        for change in ({"migration_id": "mig-2"}, {"target_profile": "personal"}):
            with self.subTest(change), self.assertRaises(sqlite3.IntegrityError):
                schema.write_ledger_retired_marker(connection, **{**MARKER, **change})
        connection.execute("COMMIT")
        self.assertEqual(schema.read_ledger_retired_marker(connection), MARKER)

    def test_a_fence_trigger_without_a_marker_fails_closed(self):
        trigger = ("CREATE TRIGGER {} BEFORE INSERT ON legacy_meta "
                   "BEGIN SELECT RAISE(ABORT, 'fenced'); END;")
        fenced = {"migration_id": "", "target_profile": "migrated", "retired_at": ""}
        for name, marker in (("pitloop_migration_fence_legacy_meta_insert", fenced),
                             ("pitloopXmigrationXfenceXinsert", None)):
            for empty_marker_table in (False, True):
                with self.subTest(name=name, empty_marker_table=empty_marker_table):
                    ddl = LEGACY_DDL + ";" + trigger.format(name)
                    connection = self.open(self.ledger(
                        ddl=ddl + (schema.LEDGER_RETIRED_DDL if empty_marker_table else "")))
                    self.assertEqual(schema.read_ledger_retired_marker(connection), marker)
                    if marker:
                        with self.assertRaisesRegex(sqlite3.OperationalError, "'migrated'"):
                            schema.ensure_governance_schema(connection)


class TransactionTests(LedgerTestCase):
    def test_the_write_lock_is_held_before_the_check_and_until_commit(self):
        path = self.ledger()
        connection, other = self.open(path), self.open(path, timeout=0)
        statements = []
        connection.set_trace_callback(statements.append)
        with schema.ddl_transaction(connection) as guarded:
            self.assertIs(guarded, connection)
            self.assertEqual(statements[0], "BEGIN IMMEDIATE")
            self.assertIn("sqlite_master", statements[1])
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                other.execute("BEGIN IMMEDIATE")
            connection.execute("CREATE TABLE made (x)")
        self.assertFalse(connection.in_transaction)
        self.assertIn("made", [row[1] for row in self.master(path)])

    def test_any_failure_rolls_back(self):
        path = self.ledger()
        connection = self.open(path)
        before = self.master(path)
        for error in (ValueError, KeyboardInterrupt):
            with self.subTest(error=error), self.assertRaises(error):
                with schema.ddl_transaction(connection):
                    connection.execute("CREATE TABLE made (x)")
                    raise error
            self.assertFalse(connection.in_transaction)
            self.assertEqual(self.master(path), before)

    def test_a_nested_failure_undoes_only_its_own_work(self):
        path = self.ledger()
        connection = self.open(path)
        connection.execute("BEGIN")
        connection.execute("INSERT INTO legacy_meta VALUES ('caller', 'kept')")
        with self.assertRaises(ValueError), schema.ddl_transaction(connection):
            with schema.ddl_transaction(connection):
                connection.execute("CREATE TABLE inner_made (x)")
            connection.execute("CREATE TABLE made (x)")
            raise ValueError
        self.assertTrue(connection.in_transaction)
        with schema.ddl_transaction(connection):
            connection.execute("CREATE TABLE later (x)")
        self.assertTrue(connection.in_transaction)
        connection.commit()
        self.assertEqual([row[1] for row in self.master(path) if row[0] == "table"], ["later", "legacy_meta"])
        self.assertEqual(connection.execute("SELECT v FROM legacy_meta").fetchall(), [("kept",)])

    def test_script_handles_triggers_strings_and_comments_without_committing(self):
        path = self.ledger()
        connection = self.open(path)
        before = self.master(path)
        script = """
        -- a comment; with a semicolon
        CREATE TABLE a (x TEXT DEFAULT 'p;q'); /* c; d */ CREATE TABLE b (x);
        CREATE TRIGGER copy AFTER INSERT ON a BEGIN
            INSERT INTO b VALUES (new.x);
            INSERT INTO b VALUES ('r;s');
        END;
        CREATE INDEX b_x ON b(x)  -- no final semicolon; only a comment
        """
        connection.execute("BEGIN")
        schema.execute_ddl_script(connection, script)
        self.assertTrue(connection.in_transaction)
        connection.execute("INSERT INTO a DEFAULT VALUES")
        self.assertEqual(connection.execute("SELECT x FROM b ORDER BY x").fetchall(), [("p;q",), ("r;s",)])
        self.assertTrue(connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'b_x'").fetchone())
        connection.rollback()
        self.assertEqual(self.master(path), before)

    def test_an_incomplete_script_fails_and_leaves_nothing(self):
        path = self.ledger()
        connection = self.open(path)
        before = self.master(path)
        with self.assertRaises(sqlite3.OperationalError), schema.ddl_transaction(connection):
            schema.execute_ddl_script(connection, "CREATE TABLE a (x); CREATE TABLE b (")
        self.assertEqual(self.master(path), before)


class RetiredLedgerTests(LedgerTestCase):
    def test_a_handle_opened_before_retirement_is_refused_everywhere(self):
        for mode in JOURNAL_MODES:
            for build in (self.ledger, self.current_ledger):
                template = build(mode)
                for name, call in ENTRY_POINTS.items():
                    with self.subTest(mode=mode, ledger=build.__name__, entry_point=name):
                        path = self.root / f"{mode}-{build.__name__}-{self.count}.db"
                        self.count += 1
                        path.write_bytes(template.read_bytes())
                        connection = self.open(path)  # zero statements before the retirement
                        self.retire(path)
                        before, content = self.master(path), path.read_bytes()
                        self.assertRetired(call, connection)
                        self.assertEqual(self.master(path), before)
                        if mode == "delete":  # not even the journal mode in the header changed
                            self.assertEqual(path.read_bytes(), content)

    def test_chmod_alone_does_not_stop_the_handle_but_the_marker_does(self):
        for retired in (False, True):
            with self.subTest(retired=retired):
                path = self.ledger()
                connection = self.open(path)
                if retired:
                    self.retire(path)
                os.chmod(path, 0o444)
                self.addCleanup(os.chmod, path, 0o644)
                before = self.master(path)
                if retired:
                    self.assertRetired(PlannerInbox, connection, profile="", config=ENABLED)
                    self.assertEqual(self.master(path), before)
                else:
                    PlannerInbox(connection, profile="", config=ENABLED)
                    self.assertGreater(len(self.master(path)), len(before))

    def read_only_handles(self, path):
        """Fresh handles that cannot take the write lock, each opened after the retirement."""
        def mode_ro():
            return sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)

        def query_only():
            connection = sqlite3.connect(path)
            connection.execute("PRAGMA query_only = ON")
            return connection

        def chmod_0444():
            os.chmod(path, 0o444)
            self.addCleanup(os.chmod, path, 0o644)
            return sqlite3.connect(path)  # SQLite falls back to a read-only open

        return {"mode=ro": mode_ro, "query_only": query_only, "chmod 0444": chmod_0444}

    def test_a_read_only_handle_still_names_the_target_profile(self):
        # query_only makes BEGIN IMMEDIATE itself fail, before the check under the lock; on
        # mode=ro and read-only files BEGIN IMMEDIATE succeeds and the first DDL fails.
        for name, call in ENTRY_POINTS.items():
            for kind in self.read_only_handles(Path("unused")):
                with self.subTest(entry_point=name, handle=kind):
                    path = self.ledger()
                    self.retire(path)
                    before = self.master(path)
                    connection = self.read_only_handles(path)[kind]()
                    self.addCleanup(connection.close)
                    if kind == "query_only" and name in STORE_OWN_BEGIN:
                        # Known gap: _Store opens its own BEGIN IMMEDIATE in delegate_jobs.py,
                        # before any schema code. It still fails closed and creates nothing.
                        with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                            call(connection)
                    else:
                        self.assertRetired(call, connection)
                    self.assertEqual(self.master(path), before)

    def test_a_read_only_handle_on_a_normal_ledger_keeps_the_sqlite_error(self):
        path = self.ledger()
        before = self.master(path)
        for kind, open_handle in self.read_only_handles(path).items():
            with self.subTest(handle=kind):
                connection = open_handle()
                self.addCleanup(connection.close)
                with self.assertRaisesRegex(sqlite3.OperationalError, "readonly") as caught:
                    schema.ensure_governance_schema(connection)
                self.assertNotIn("retired", str(caught.exception))
        self.assertEqual(self.master(path), before)

    def test_the_lock_failure_is_kept_as_the_cause(self):
        path = self.ledger()
        self.retire(path)
        connection = self.open(path)
        connection.execute("PRAGMA query_only = ON")
        with self.assertRaises(sqlite3.OperationalError) as caught:
            schema.ensure_governance_schema(connection)
        self.assertIn("'work'", str(caught.exception))
        self.assertIn("readonly", str(caught.exception.__cause__))

    def test_a_busy_lock_on_a_normal_ledger_keeps_the_sqlite_error(self):
        path = self.ledger()
        holder = self.open(path)
        holder.execute("BEGIN IMMEDIATE")
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            schema.ensure_governance_schema(self.open(path, timeout=0))
        holder.rollback()

    def test_fresh_opens_are_refused(self):
        path = self.ledger()
        self.retire(path)
        before = self.master(path)
        for factory in (TaskStateMachine, OcxStore,
                        lambda db: PlannerInbox(db, profile="", config=ENABLED),
                        lambda db: DelegationJobs(db, profile="", config=ENABLED)):
            self.assertRetired(factory, path)
        self.assertEqual(self.master(path), before)

    def test_a_caller_transaction_is_refused_and_stays_usable(self):
        path = self.ledger()
        self.retire(path)
        before = self.master(path)
        for name, call in NESTABLE.items():
            with self.subTest(entry_point=name):
                connection = self.open(path)
                connection.execute("BEGIN")
                self.assertRetired(call, connection)
                self.assertTrue(connection.in_transaction)
                connection.execute("COMMIT")
                self.assertEqual(self.master(path), before)

    def test_a_stale_read_snapshot_cannot_create_anything(self):
        # WAL: the caller still sees the ledger from before the retirement, so the check passes.
        path = self.ledger("wal")
        connection = self.open(path, timeout=0)
        connection.execute("BEGIN")
        connection.execute("SELECT * FROM legacy_meta").fetchall()
        self.retire(path)
        before = self.master(path)
        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
            schema.ensure_governance_schema(connection)
        connection.commit()
        self.assertEqual(self.master(path), before)

    def test_token_sync_is_refused(self):
        path = self.current_ledger()
        connection = self.open(path)
        self.retire(path)
        before = self.master(path)
        self.assertRetired(
            tokens.sync_token_logs, connection,
            claude_projects_dir=self.root / "none", codex_sessions_dirs=[], gemini_dirs=[])
        self.assertEqual(self.master(path), before)

    def test_lesson_initializers_never_hide_a_retirement_behind_a_read_only_error(self):
        path = self.ledger()
        self.retire(path)
        for call in (lessons.ensure_lessons_decay_schema, lessons.ensure_task_lessons_schema,
                     lessons._ensure_tables):
            with self.subTest(call=call.__name__):
                self.assertRetired(call, self.open(f"{path.as_uri()}?mode=ro", uri=True))

    def test_the_never_raising_planner_column_helper_reports_false(self):
        for retired in (False, True):
            with self.subTest(retired=retired):
                path = self.ledger(ddl="CREATE TABLE tasks (project TEXT, task_id TEXT)")
                connection = self.open(path)
                if retired:
                    self.retire(path)
                before = self.master(path)
                self.assertIs(state_machine._ensure_planner_columns(connection), not retired)
                self.assertEqual(self.master(path) == before, retired)


class LockWaiterTests(LedgerTestCase):
    def wait_out_retirement(self, path, call):
        """Start `call` on a pre-opened handle, retire the ledger while it waits for the write lock."""
        waiting, outcome = threading.Event(), []
        connection = self.open(path, timeout=30, check_same_thread=False)
        connection.set_trace_callback(
            lambda statement: waiting.set() if statement == "BEGIN IMMEDIATE" else None)

        def run():
            try:
                outcome.append(call(connection))
            except BaseException as error:
                outcome.append(error)

        holder = self.open(path)
        holder.execute("BEGIN IMMEDIATE")
        schema.write_ledger_retired_marker(holder, **MARKER)
        thread = threading.Thread(target=run)
        thread.start()
        try:
            reached = waiting.wait(30)
            finished_early = bool(outcome)
        finally:
            holder.execute("COMMIT")
            thread.join(60)
        self.assertTrue(reached, "the waiter never asked for the write lock")
        self.assertFalse(finished_early, "the waiter did not wait for the write lock")
        self.assertFalse(thread.is_alive())
        return outcome[0]

    def test_a_waiter_sees_the_retirement_when_it_gets_the_lock(self):
        for mode in JOURNAL_MODES:
            for name in ("PlannerInbox", "DelegationJobs", "governance", "task_lessons",
                         "loop._ensure_tables", "port_leases", "agy_stream_totals", "OcxStore()"):
                with self.subTest(mode=mode, entry_point=name):
                    path = self.ledger(mode)
                    before = self.master(path)
                    error = self.wait_out_retirement(path, ENTRY_POINTS[name])
                    self.assertIsInstance(error, sqlite3.OperationalError)
                    self.assertIn("'work'", str(error))
                    added = [row[1] for row in self.master(path) if row not in before]
                    self.assertEqual(added, [schema.LEDGER_RETIRED_TABLE])

    def test_the_waiting_inbox_can_never_enqueue(self):
        path = self.ledger()

        def open_and_enqueue(connection):
            return PlannerInbox(connection, profile="", config=ENABLED).enqueue(
                project="demo", event_id="e1", request_id="r1", recipient_endpoint="/tmp/a.sock",
                recipient_session="main", recipient_pane="w1:p1", recipient_generation=1, message="m")

        self.assertIn("'work'", str(self.wait_out_retirement(path, open_and_enqueue)))
        self.assertNotIn("planner_delivery_queue", [row[1] for row in self.master(path)])


class NormalLedgerTests(LedgerTestCase):
    def test_every_entry_point_still_works_and_is_idempotent(self):
        for mode in JOURNAL_MODES:
            for name, call in ENTRY_POINTS.items():
                with self.subTest(mode=mode, entry_point=name):
                    path = self.ledger(mode)
                    with closing(sqlite3.connect(path)) as connection:
                        call(connection)
                    first = self.master(path)
                    with closing(sqlite3.connect(path)) as connection:
                        call(connection)
                    self.assertEqual(self.master(path), first)
                    self.assertNotIn(schema.LEDGER_RETIRED_TABLE, [row[1] for row in first])

    def test_a_caller_transaction_is_never_committed(self):
        for name, call in NESTABLE.items():
            with self.subTest(entry_point=name):
                path = self.ledger()
                before = self.master(path)
                connection = self.open(path)
                connection.execute("BEGIN")
                connection.execute("INSERT INTO legacy_meta VALUES ('caller', 'open')")
                call(connection)
                self.assertTrue(connection.in_transaction)
                connection.rollback()
                self.assertEqual(self.master(path), before)
                self.assertEqual(connection.execute("SELECT * FROM legacy_meta").fetchall(), [])

    def test_store_schema_matches_a_plain_script_run(self):
        plain, guarded = self.ledger(), self.ledger()
        with closing(sqlite3.connect(plain)) as connection:
            connection.executescript(schema.SQLITE_DDL)
            connection.executescript(store._ERROR_DDL)
        OcxStore(guarded).close()
        self.assertEqual(self.master(guarded), self.master(plain))

    def test_the_ledger_pragmas_still_apply(self):
        for factory in (TaskStateMachine, OcxStore):
            with self.subTest(factory=factory.__name__), factory(self.ledger()) as ledger:
                values = [ledger.connection.execute(f"PRAGMA {name}").fetchone()[0]
                          for name in ("journal_mode", "synchronous", "busy_timeout")]
                self.assertEqual(values, ["wal", 1, 5000])

    def test_normal_writes_and_reads(self):
        path = self.ledger()
        TaskStateMachine(path).close()
        recipient = {"project": "demo", "recipient_endpoint": "/tmp/a.sock", "recipient_session": "main",
                     "recipient_pane": "w1:p1", "recipient_generation": 1}
        inbox = PlannerInbox(path, profile="", config=ENABLED)
        queued = inbox.enqueue(**recipient, event_id="e1", request_id="r1", message="m")
        self.assertEqual(inbox.claim(**recipient)["delivery_id"], queued["delivery_id"])
        with closing(sqlite3.connect(path)) as connection:
            lease = port_lease.allocate_port_lease(connection, "demo", "t1", is_port_free=lambda port: True)
            self.assertEqual(port_lease.get_port_lease(connection, "demo", "t1"), lease)
            self.assertEqual(loop_engine.list_loop_runs(connection), [])
            self.assertEqual(tokens.sync_token_logs(
                connection, claude_projects_dir=self.root / "none", codex_sessions_dirs=[], gemini_dirs=[],
            )["parse_errors"], 0)

    def test_a_current_ledger_opens_while_another_connection_writes(self):
        # Nothing to create: no initializer may wait for the write lock (base behaviour).
        path = self.current_ledger("wal")
        holder = self.open(path)
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("INSERT INTO legacy_meta VALUES ('writer', 'busy')")
        for name in LOCK_FREE_WHEN_CURRENT:
            with self.subTest(entry_point=name), closing(sqlite3.connect(path, timeout=0)) as connection:
                ENTRY_POINTS[name](connection)
        holder.rollback()

    def test_the_fast_path_never_skips_a_missing_column(self):
        # Every column the state machine migrates must make the ledger "not current".
        for table, column in (("task_events", "superseded"), ("tasks", "planner_pane_id"),
                              ("goals", "owner_planner"), ("task_runtime_bindings", "launch_id"),
                              ("critic_reviews", "superseded"), ("lessons", "revision")):
            with self.subTest(table=table, column=column):
                path = self.current_ledger()
                with closing(sqlite3.connect(path)) as connection:
                    connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
                    connection.commit()
                TaskStateMachine(path).close()
                with closing(sqlite3.connect(path)) as connection:
                    columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
                self.assertIn(column, columns)

    def test_an_aborted_migration_restores_normal_use(self):
        path = self.ledger()
        self.retire(path)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.assertTrue(schema.clear_ledger_retired_marker(connection, migration_id="mig-1"))
            connection.execute("COMMIT")
        TaskStateMachine(path).close()
        self.assertIn("tasks", [row[1] for row in self.master(path)])


if __name__ == "__main__":
    unittest.main()
