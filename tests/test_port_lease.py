"""Per-worktree port leases and scoped compose teardown."""

from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

from ocx.port_lease import (
    PortLeaseExhaustedError, allocate_port_lease, ensure_port_leases_schema, get_port_lease,
    make_compose_project_name, release_port_lease,
)

RANGE = (42000, 42009)


class PortLeaseTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.free = lambda port: True

    def test_schema_is_self_bootstrapping_and_idempotent(self):
        ensure_port_leases_schema(self.conn)
        ensure_port_leases_schema(self.conn)
        columns = [row[1] for row in self.conn.execute("PRAGMA table_info(port_leases)")]
        self.assertEqual(columns, ["project", "task_id", "port", "env_var", "compose_project", "created_at"])

    def test_compose_name_is_safe_deterministic_and_collision_resistant(self):
        name = make_compose_project_name("My Project/X", "Task #1")
        self.assertEqual(name, make_compose_project_name("My Project/X", "Task #1"))
        self.assertRegex(name, r"^[a-z0-9][a-z0-9_-]*$")
        self.assertNotEqual(make_compose_project_name("a-b", "c"), make_compose_project_name("a", "b-c"))
        long = make_compose_project_name("p" * 100, "t" * 100)
        self.assertLessEqual(len(long), 63)
        self.assertNotEqual(long, make_compose_project_name("p" * 100, "t" * 99 + "u"))
        self.assertRegex(make_compose_project_name("!!!", "???"), r"^[a-z0-9][a-z0-9_-]*$")

    def test_concurrent_worktrees_get_distinct_ports_and_compose_projects(self):
        a = allocate_port_lease(self.conn, "proj", "task-a", port_range=RANGE, is_port_free=self.free)
        b = allocate_port_lease(self.conn, "proj", "task-b", port_range=RANGE, is_port_free=self.free)
        self.assertEqual((a.port, b.port), (42000, 42001))
        self.assertNotEqual(a.compose_project, b.compose_project)
        self.assertEqual(a.env_exports, {"TEST_DB_PORT": "42000", "COMPOSE_PROJECT_NAME": a.compose_project})

    def test_allocation_is_idempotent(self):
        first = allocate_port_lease(self.conn, "proj", "task-a", port_range=RANGE, is_port_free=self.free)
        again = allocate_port_lease(self.conn, "proj", "task-a", port_range=(43000, 43001),
                                    is_port_free=self.free)
        self.assertEqual(first, again)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM port_leases").fetchone()[0], 1)

    def test_busy_loopback_ports_are_skipped(self):
        busy = {42000, 42001}
        lease = allocate_port_lease(self.conn, "proj", "t", port_range=RANGE,
                                    is_port_free=lambda port: port not in busy)
        self.assertEqual(lease.port, 42002)

    def test_real_bound_port_is_skipped_by_default_check(self):
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        lease = allocate_port_lease(self.conn, "proj", "t", port_range=(port, port + 5))
        self.assertGreater(lease.port, port)

    def test_same_port_is_never_leased_to_two_tasks(self):
        a = allocate_port_lease(self.conn, "p1", "t", port_range=RANGE, is_port_free=self.free)
        # A different project still cannot reuse the leased port inside the same table.
        b = allocate_port_lease(self.conn, "p2", "t", port_range=RANGE, is_port_free=self.free)
        self.assertNotEqual(a.port, b.port)

    def test_exhausted_range_raises(self):
        allocate_port_lease(self.conn, "proj", "a", port_range=(42000, 42000), is_port_free=self.free)
        with self.assertRaises(PortLeaseExhaustedError):
            allocate_port_lease(self.conn, "proj", "b", port_range=(42000, 42000), is_port_free=self.free)
        with self.assertRaises(PortLeaseExhaustedError):
            allocate_port_lease(self.conn, "proj", "c", port_range=RANGE, is_port_free=lambda p: False)

    def test_custom_env_var(self):
        lease = allocate_port_lease(self.conn, "proj", "t", port_range=RANGE, env_var="DB_PORT",
                                    is_port_free=self.free)
        self.assertIn("DB_PORT", lease.env_exports)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        free = lambda port: True
        self.a = allocate_port_lease(self.conn, "proj", "task-a", port_range=RANGE, is_port_free=free)
        self.b = allocate_port_lease(self.conn, "proj", "task-b", port_range=RANGE, is_port_free=free)

    def test_release_tears_down_only_that_worktree(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        result = release_port_lease(self.conn, "proj", "task-a", runner=runner)
        self.assertTrue(result["released"])
        self.assertEqual(result["compose_project"], self.a.compose_project)
        self.assertEqual(result["port"], self.a.port)
        runner.assert_called_once()
        argv = runner.call_args.args[0]
        self.assertEqual(argv, ["docker", "compose", "-p", self.a.compose_project,
                                "down", "-v", "--remove-orphans"])
        env = runner.call_args.kwargs["env"]
        self.assertEqual(env["COMPOSE_PROJECT_NAME"], self.a.compose_project)
        self.assertNotIn(self.b.compose_project, " ".join(argv))
        self.assertIsNone(get_port_lease(self.conn, "proj", "task-a"))
        self.assertEqual(get_port_lease(self.conn, "proj", "task-b"), self.b)

    def test_custom_teardown_cmd_gets_scoped_env(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        release_port_lease(self.conn, "proj", "task-a", teardown_cmd=["make", "down"], runner=runner)
        self.assertEqual(runner.call_args.args[0], ["make", "down"])
        env = runner.call_args.kwargs["env"]
        self.assertEqual(env["TEST_DB_PORT"], str(self.a.port))
        self.assertEqual(env["COMPOSE_PROJECT_NAME"], self.a.compose_project)

    def test_run_compose_down_false_skips_teardown_but_deletes_lease(self):
        runner = Mock()
        result = release_port_lease(self.conn, "proj", "task-a", runner=runner, run_compose_down=False)
        runner.assert_not_called()
        self.assertTrue(result["released"])
        self.assertIsNone(get_port_lease(self.conn, "proj", "task-a"))

    def test_missing_docker_binary_is_fail_safe(self):
        runner = Mock(side_effect=FileNotFoundError("docker"))
        result = release_port_lease(self.conn, "proj", "task-a", runner=runner)
        self.assertTrue(result["released"])
        self.assertFalse(result["teardown"]["ran"])
        self.assertIsNone(get_port_lease(self.conn, "proj", "task-a"))

    def test_unknown_lease_returns_unreleased(self):
        runner = Mock()
        self.assertEqual(release_port_lease(self.conn, "proj", "nope", runner=runner),
                         {"released": False, "compose_project": None, "port": None})
        runner.assert_not_called()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM port_leases").fetchone()[0], 2)

    def test_port_is_reusable_after_release(self):
        release_port_lease(self.conn, "proj", "task-a", run_compose_down=False)
        again = allocate_port_lease(self.conn, "proj", "task-c", port_range=RANGE, is_port_free=lambda p: True)
        self.assertEqual(again.port, self.a.port)



class TransactionSafetyTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("CREATE TABLE unrelated (x INTEGER)")
        self.conn.commit()

    def unrelated_count(self):
        return self.conn.execute("SELECT COUNT(*) FROM unrelated").fetchone()[0]

    def test_get_port_lease_leaves_caller_transaction_rollbackable(self):
        allocate_port_lease(self.conn, "proj", "t", port_range=RANGE, is_port_free=lambda p: True)
        self.conn.execute("INSERT INTO unrelated VALUES (1)")
        self.assertTrue(self.conn.in_transaction)
        self.assertIsNotNone(get_port_lease(self.conn, "proj", "t"))
        self.assertIsNone(get_port_lease(self.conn, "proj", "other"))
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.unrelated_count(), 0)

    def test_get_port_lease_without_table_returns_none_and_creates_nothing(self):
        self.conn.execute("INSERT INTO unrelated VALUES (1)")
        self.assertIsNone(get_port_lease(self.conn, "proj", "t"))
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.unrelated_count(), 0)
        tables = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("port_leases", tables)

    def test_ensure_schema_does_not_commit_open_transaction(self):
        self.conn.execute("INSERT INTO unrelated VALUES (1)")
        ensure_port_leases_schema(self.conn)
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.unrelated_count(), 0)

    def test_allocate_and_release_inside_caller_transaction_roll_back_with_it(self):
        ensure_port_leases_schema(self.conn)
        self.conn.execute("INSERT INTO unrelated VALUES (1)")
        lease = allocate_port_lease(self.conn, "proj", "t", port_range=RANGE, is_port_free=lambda p: True)
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.unrelated_count(), 0)
        self.assertIsNone(get_port_lease(self.conn, "proj", "t"))
        self.assertEqual(lease.port, 42000)


class ReleaseInsideTransactionTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.lease = allocate_port_lease(self.conn, "proj", "t", port_range=RANGE,
                                         is_port_free=lambda p: True)
        self.conn.execute("CREATE TABLE unrelated (x INTEGER)")
        self.conn.execute("INSERT INTO unrelated VALUES (1)")
        self.assertTrue(self.conn.in_transaction)

    def test_external_teardown_inside_open_transaction_is_refused(self):
        for kwargs in ({}, {"run_compose_down": True}, {"teardown_cmd": ["make", "down"],
                                                         "run_compose_down": False}):
            runner = Mock()
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(RuntimeError):
                    release_port_lease(self.conn, "proj", "t", runner=runner, **kwargs)
                runner.assert_not_called()
                self.assertEqual(get_port_lease(self.conn, "proj", "t"), self.lease)
        self.assertTrue(self.conn.in_transaction)

    def test_db_only_release_inside_open_transaction_rolls_back_cleanly(self):
        runner = Mock()
        result = release_port_lease(self.conn, "proj", "t", runner=runner, run_compose_down=False)
        self.assertTrue(result["released"])
        runner.assert_not_called()
        self.assertTrue(self.conn.in_transaction)
        self.assertIsNone(get_port_lease(self.conn, "proj", "t"))
        self.conn.rollback()
        self.assertEqual(get_port_lease(self.conn, "proj", "t"), self.lease)


class LeaseGenerationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "leases.db")
        self.one = sqlite3.connect(self.path, timeout=10)
        self.two = sqlite3.connect(self.path, timeout=10)
        self.addCleanup(self.one.close)
        self.addCleanup(self.two.close)
        self.free = lambda port: True

    def test_replacement_gets_distinct_compose_project_and_name_stays_safe(self):
        first = allocate_port_lease(self.one, "proj", "t", port_range=RANGE, is_port_free=self.free)
        release_port_lease(self.one, "proj", "t", run_compose_down=False)
        second = allocate_port_lease(self.one, "proj", "t", port_range=RANGE, is_port_free=self.free)
        self.assertNotEqual(first.compose_project, second.compose_project)
        for lease in (first, second):
            self.assertRegex(lease.compose_project, r"^[a-z0-9][a-z0-9_-]*$")
            self.assertLessEqual(len(lease.compose_project), 63)
        long = allocate_port_lease(self.one, "p" * 90, "t" * 90, port_range=RANGE, is_port_free=self.free)
        self.assertLessEqual(len(long.compose_project), 63)
        again = allocate_port_lease(self.one, "proj", "t", port_range=RANGE, is_port_free=self.free)
        self.assertEqual(again, second)

    def test_delayed_release_neither_deletes_nor_tears_down_a_replacement(self):
        stale = allocate_port_lease(self.one, "proj", "t", port_range=RANGE, is_port_free=self.free)
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        first = release_port_lease(self.two, "proj", "t", runner=runner, expected_lease=stale)
        self.assertTrue(first["released"])
        replacement = allocate_port_lease(self.two, "proj", "t", port_range=RANGE, is_port_free=self.free)
        self.assertEqual(replacement.port, stale.port)  # same port, new generation
        runner.reset_mock()
        late = release_port_lease(self.one, "proj", "t", runner=runner, expected_lease=stale)
        self.assertEqual(late, {"released": False, "compose_project": None, "port": None})
        runner.assert_not_called()
        self.assertEqual(get_port_lease(self.two, "proj", "t"), replacement)

    def test_double_release_runs_teardown_once(self):
        allocate_port_lease(self.one, "proj", "t", port_range=RANGE, is_port_free=self.free)
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        self.assertTrue(release_port_lease(self.one, "proj", "t", runner=runner)["released"])
        self.assertFalse(release_port_lease(self.two, "proj", "t", runner=runner)["released"])
        runner.assert_called_once()

    def test_row_is_claimed_before_teardown_runs(self):
        allocate_port_lease(self.one, "proj", "t", port_range=RANGE, is_port_free=self.free)
        seen = {}

        def runner(argv, **kwargs):
            seen["lease"] = get_port_lease(self.two, "proj", "t")
            return subprocess.CompletedProcess(argv, 0, "", "")

        release_port_lease(self.one, "proj", "t", runner=runner)
        self.assertIsNone(seen["lease"])


if __name__ == "__main__":
    unittest.main()
