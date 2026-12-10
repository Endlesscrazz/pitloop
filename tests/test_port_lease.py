"""Per-worktree port leases and scoped compose teardown."""

import socket
import sqlite3
import subprocess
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


if __name__ == "__main__":
    unittest.main()
