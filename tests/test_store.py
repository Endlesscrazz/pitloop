"""Integration tests for byte watermarks, task aggregation, and telemetry."""

from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
import unittest

from ocx.store import OcxStore

WORKTREE = "/tmp/repos/repo-alpha/.claude/worktrees/task-001"
ZERO_SYNC = {"launches": 0, "dispatches": 0, "reviews": 0, "cuts": 0, "parse_errors": 0}


def launch(
    task_id="task-001", timestamp="2026-12-01T12:00:00Z",
    project="repo-alpha", executor="sonnet", model="model-a", dryrun=False,
):
    return (
        f"{timestamp} project={project} id={task_id} executor={executor} "
        f"model={model} runtime=[claude-code] dryrun={int(dryrun)}"
    )


def dispatch_start(
    task_id="task-001", timestamp="2026-12-01T12:00:01Z", run_id="run-001",
    project="repo-alpha", lane="sonnet",
):
    return (
        f"{timestamp} event=start run_id={run_id} role=executor project={project} "
        f"id={task_id} lane={lane} wt={WORKTREE} tier=2 risk=medium "
        f"t_exec={datetime.fromisoformat(timestamp).timestamp()}"
    )


def dispatch_exit(
    timestamp="2026-12-01T12:01:00Z", run_id="run-001", exit_code=0,
):
    return (
        f"{timestamp} event=exit run_id={run_id} exit={exit_code} "
        f"t_end={datetime.fromisoformat(timestamp).timestamp()}"
    )


def review_launch(
    timestamp="2026-12-01T12:02:00Z", task_id="task-001", reviewer="gpt",
):
    return (
        f"{timestamp} project=repo-alpha id={task_id} reviewer={reviewer} "
        "account=personal model=review-model effort=high base=abc123"
    )


def cut(task_id="task-001", project="repo-alpha", timestamp="20261201T115900Z"):
    return (
        f"v=1 kind=cut t={timestamp} project={project.encode().hex()} "
        f"id={task_id.encode().hex()} run=cut-001 "
        f"root={'/tmp/repos/repo-alpha'.encode().hex()} wt={WORKTREE.encode().hex()} "
        "ref=main base=abc123"
    )


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ocx-tests-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.database = self.root / "nested" / "data" / "ocx.db"
        self.store = OcxStore(self.database)
        self.addCleanup(self.store.close)

    def write_log(self, name, lines, mode="w"):
        with (self.logs / name).open(mode, encoding="utf-8", newline="") as stream:
            stream.write("".join(line + "\n" for line in lines))

    def watermark(self, name="ocx.log"):
        return dict(self.store.connection.execute(
            "SELECT * FROM watermarks WHERE log_name = ?", (name,)
        ).fetchone())

    def populate(self):
        self.write_log("ocx.log", [
            launch("task-old", "2026-11-30T12:00:00Z"),
            launch(),
            launch("task-002", "2026-12-01T13:00:00Z", "repo-beta", "gpt", "model-b"),
            launch("task-dry", "2026-12-01T14:00:00Z", "repo-gamma", dryrun=True),
            launch(timestamp="2026-12-01T23:00:00Z", model="dry-model", dryrun=True),
            "2026-11-30T12:00:00Z project=repo-alpha broken",
            "2026-12-01T12:00:00Z project=repo-alpha broken",
        ])
        self.write_log("ocx-dispatch.log", [
            dispatch_start("task-old", "2026-11-30T12:00:01Z", "run-old"),
            dispatch_exit("2026-11-30T12:01:00Z", "run-old"),
            dispatch_start(), dispatch_exit(),
            dispatch_start("task-002", "2026-12-01T13:00:01Z", "run-002", "repo-beta", "gpt"),
            dispatch_exit("2026-12-01T13:01:00Z", "run-002", 2),
        ])
        self.write_log("ocx-review.log", [
            review_launch("2026-11-30T12:02:00Z", "task-old"),
            review_launch(),
            review_launch("2026-12-01T12:03:00Z", reviewer="sonnet"),
            "2026-12-01T12:04:00Z event=attest project=repo-alpha id=task-001 "
            f"lane=sonnet wt_hex={WORKTREE.encode().hex()} cand=abc123 exit=0",
            "2026-12-01T12:05:00Z event=override project=repo-alpha id=task-001 "
            "approval=A111 round=4",
        ])
        self.write_log("ocx-base.log", [
            cut(), cut("task-cut", "repo-delta", "20261201T150000Z"),
        ])
        return self.store.sync_logs(self.logs)

    def test_initializes_parent_schema_and_row_factory(self):
        self.assertTrue(self.database.is_file())
        self.assertIs(self.store.connection.row_factory, sqlite3.Row)
        tables = {
            row["name"] for row in self.store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        self.assertTrue({"watermarks", "launches", "dispatches", "reviews", "cuts"} <= tables)

    def test_context_manager_closes_connection(self):
        with OcxStore(self.root / "context.db") as store:
            self.assertEqual(store.sync_logs(self.logs), ZERO_SYNC)
            connection = store.connection
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    def test_missing_directory_and_files_are_skipped(self):
        self.assertEqual(self.store.sync_logs(self.root / "missing"), ZERO_SYNC)
        self.assertEqual(self.store.sync_logs(self.logs), ZERO_SYNC)

    def test_initial_sync_ingests_every_log_and_counts_errors(self):
        self.assertEqual(self.populate(), {
            "launches": 5, "dispatches": 6, "reviews": 5, "cuts": 2, "parse_errors": 2,
        })
        self.assertEqual(self.watermark()["parse_errors"], 2)
        for name in ("ocx.log", "ocx-dispatch.log", "ocx-review.log", "ocx-base.log"):
            with self.subTest(name=name):
                self.assertEqual(self.watermark(name)["byte_offset"], (self.logs / name).stat().st_size)

    def test_incremental_sync_advances_without_recounting(self):
        self.write_log("ocx.log", [launch()])
        self.assertEqual(self.store.sync_logs(self.logs)["launches"], 1)
        first_offset = self.watermark()["byte_offset"]
        self.assertEqual(self.store.sync_logs(self.logs), ZERO_SYNC)
        self.write_log("ocx.log", [launch("task-002"), launch()], mode="a")
        self.assertEqual(self.store.sync_logs(self.logs), dict(ZERO_SYNC, launches=1))
        self.assertGreater(self.watermark()["byte_offset"], first_offset)
        self.assertEqual(self.store.sync_logs(self.logs), ZERO_SYNC)

    def test_partial_trailing_line_waits_for_newline(self):
        complete = (launch() + "\n").encode()
        partial = launch("task-002").encode()
        (self.logs / "ocx.log").write_bytes(complete + partial)
        self.assertEqual(self.store.sync_logs(self.logs), dict(ZERO_SYNC, launches=1))
        self.assertEqual(self.watermark()["byte_offset"], len(complete))
        self.assertEqual(self.store.sync_logs(self.logs), ZERO_SYNC)
        with (self.logs / "ocx.log").open("ab") as stream:
            stream.write(b"\n")
        self.assertEqual(self.store.sync_logs(self.logs), dict(ZERO_SYNC, launches=1))
        self.assertEqual(self.watermark()["byte_offset"], len(complete + partial) + 1)

    def test_split_utf8_write_is_not_decoded_until_complete(self):
        raw_line = (launch(project="repo-café") + "\n").encode("utf-8")
        split_at = raw_line.index("é".encode("utf-8")) + 1
        (self.logs / "ocx.log").write_bytes(raw_line[:split_at])
        self.assertEqual(self.store.sync_logs(self.logs), ZERO_SYNC)
        self.assertEqual(self.watermark()["byte_offset"], 0)
        with (self.logs / "ocx.log").open("ab") as stream:
            stream.write(raw_line[split_at:])
        self.assertEqual(self.store.sync_logs(self.logs), dict(ZERO_SYNC, launches=1))
        self.assertEqual(self.watermark()["byte_offset"], len(raw_line))
        self.assertEqual(self.store.get_task_records()[0]["project"], "repo-café")

    def test_inode_rotation_replays_without_duplicates(self):
        self.write_log("ocx.log", [launch()])
        self.store.sync_logs(self.logs)
        original_inode = self.watermark()["inode"]
        (self.logs / "ocx.log").rename(self.logs / "ocx.log.1")
        self.write_log("ocx.log", [launch(), launch("task-002")])
        self.assertNotEqual((self.logs / "ocx.log").stat().st_ino, original_inode)
        self.assertEqual(self.store.sync_logs(self.logs), dict(ZERO_SYNC, launches=1))
        self.assertEqual(len(self.store.get_task_records()), 2)

    def test_truncation_resets_offset_and_preserves_idempotency(self):
        self.write_log("ocx.log", [launch(), launch("task-002")])
        self.store.sync_logs(self.logs)
        original_inode = self.watermark()["inode"]
        self.write_log("ocx.log", [launch()])
        self.assertEqual((self.logs / "ocx.log").stat().st_ino, original_inode)
        self.assertEqual(self.store.sync_logs(self.logs), ZERO_SYNC)
        self.assertEqual(self.watermark()["byte_offset"], (self.logs / "ocx.log").stat().st_size)
        self.write_log("ocx.log", [launch("task-003")], mode="a")
        self.assertEqual(self.store.sync_logs(self.logs), dict(ZERO_SYNC, launches=1))
        self.assertEqual(len(self.store.get_task_records()), 3)

    def test_blank_and_crlf_lines_are_safe(self):
        (self.logs / "ocx.log").write_bytes(("\r\n \t\r\n" + launch() + "\r\n").encode())
        self.assertEqual(self.store.sync_logs(self.logs), dict(ZERO_SYNC, launches=1))
        self.assertEqual(self.watermark()["byte_offset"], (self.logs / "ocx.log").stat().st_size)

    def test_invalid_utf8_counts_error_and_continues(self):
        (self.logs / "ocx.log").write_bytes(
            b"2026-12-01T12:00:00Z bad=\xff\n"
            + (launch() + "\n").encode()
        )
        self.assertEqual(
            self.store.sync_logs(self.logs), dict(ZERO_SYNC, launches=1, parse_errors=1)
        )
        self.assertEqual(self.store.sync_logs(self.logs), ZERO_SYNC)
        self.assertEqual(self.store.get_stats()["parse_errors"], 1)

    def test_rotated_errors_are_idempotent_and_watermarks_persist(self):
        lines = [launch(), "2026-12-01T12:00:00Z malformed"]
        self.write_log("ocx.log", lines)
        self.store.sync_logs(self.logs)
        self.store.close()
        self.store = OcxStore(self.database)
        self.addCleanup(self.store.close)
        self.assertEqual(self.store.sync_logs(self.logs), ZERO_SYNC)
        (self.logs / "ocx.log").rename(self.logs / "ocx.log.1")
        self.write_log("ocx.log", lines + [launch("task-002")])
        self.assertEqual(self.store.sync_logs(self.logs), dict(ZERO_SYNC, launches=1))
        self.assertEqual(self.store.get_stats()["parse_errors"], 1)
        self.assertEqual(self.watermark()["parse_errors"], 1)

    def test_task_records_include_full_dispatch_and_review_history(self):
        self.populate()
        records = {
            (record["project"], record["task_id"]): record
            for record in self.store.get_task_records()
        }
        self.assertEqual(len(records), 4)
        self.assertEqual(records[("repo-alpha", "task-001")], {
            "project": "repo-alpha", "task_id": "task-001", "executor": "sonnet",
            "model": "model-a", "worktree": WORKTREE, "tier": 2, "risk": "medium",
            "latest_run_id": "run-001", "latest_dispatch_event": "exit",
            "latest_dispatch_exit_code": 0, "latest_dispatch_ts": "2026-12-01T12:01:00Z",
            "latest_dispatch_epoch": datetime.fromisoformat("2026-12-01T12:01:00Z").timestamp(),
            "review_rounds": 2, "last_review_lane": "sonnet",
            "last_review_ts": "2026-12-01T12:03:00Z", "last_attest_exit_code": 0,
            "last_attest_ts": "2026-12-01T12:04:00Z", "override_count": 1,
            "last_event_at": "2026-12-01T12:05:00Z",
        })
        self.assertEqual(records[("repo-beta", "task-002")]["latest_dispatch_exit_code"], 2)
        self.assertIsNone(records[("repo-delta", "task-cut")]["executor"])
        self.assertEqual(records[("repo-delta", "task-cut")]["worktree"], WORKTREE)

    def test_dryrun_only_tasks_are_excluded_but_other_evidence_includes_them(self):
        self.write_log("ocx.log", [launch(dryrun=True), launch("task-002", dryrun=True)])
        self.write_log("ocx-base.log", [cut("task-002")])
        self.store.sync_logs(self.logs)
        records = self.store.get_task_records()
        self.assertEqual([record["task_id"] for record in records], ["task-002"])
        self.assertIsNone(records[0]["model"])

    def test_dispatch_review_and_launch_only_tasks_are_included(self):
        self.write_log("ocx.log", [launch("task-launch")])
        self.write_log("ocx-dispatch.log", [dispatch_start("task-dispatch")])
        self.write_log("ocx-review.log", [review_launch(task_id="task-review")])
        self.store.sync_logs(self.logs)
        records = {record["task_id"]: record for record in self.store.get_task_records()}
        self.assertEqual(set(records), {"task-launch", "task-dispatch", "task-review"})
        self.assertEqual(records["task-dispatch"]["executor"], "sonnet")
        self.assertIsNone(records["task-review"]["model"])
        self.assertIsNone(records["task-launch"]["latest_dispatch_event"])

    def test_late_exit_does_not_replace_newer_active_run(self):
        self.write_log("ocx-dispatch.log", [
            dispatch_start(run_id="run-old"),
            dispatch_start(timestamp="2026-12-01T12:02:00Z", run_id="run-new"),
            dispatch_exit(timestamp="2026-12-01T12:03:00Z", run_id="run-old", exit_code=1),
        ])
        self.store.sync_logs(self.logs)
        record = self.store.get_task_records()[0]
        self.assertEqual(record["latest_run_id"], "run-new")
        self.assertEqual(record["latest_dispatch_event"], "start")
        self.assertIsNone(record["latest_dispatch_exit_code"])
        self.assertEqual(record["last_event_at"], "2026-12-01T12:03:00Z")

    def test_latest_metadata_uses_timezones_not_timestamp_string_order(self):
        self.write_log("ocx.log", [
            launch(timestamp="2026-12-01T10:00:00-0700", executor="gpt", model="new"),
            launch(timestamp="2026-12-01T16:00:00Z", executor="sonnet", model="old"),
        ])
        self.store.sync_logs(self.logs)
        record = self.store.get_task_records()[0]
        self.assertEqual(record["executor"], "gpt")
        self.assertEqual(record["model"], "new")
        self.assertEqual(record["last_event_at"], "2026-12-01T10:00:00-0700")

    def test_same_task_id_in_different_projects_stays_separate(self):
        self.write_log("ocx.log", [launch(), launch(project="repo-beta")])
        self.store.sync_logs(self.logs)
        self.assertEqual(len(self.store.get_task_records()), 2)
        self.assertEqual(self.store.get_stats()["unique_tasks"], 2)

    def test_latest_failed_attest_is_exposed(self):
        self.write_log("ocx-review.log", [
            "2026-12-01T12:04:00Z event=attest project=repo-alpha id=task-001 lane=gpt exit=0",
            "2026-12-01T12:05:00Z event=attest project=repo-alpha id=task-001 lane=gpt exit=2",
        ])
        self.store.sync_logs(self.logs)
        record = self.store.get_task_records()[0]
        self.assertEqual(record["last_attest_exit_code"], 2)
        self.assertEqual(record["last_attest_ts"], "2026-12-01T12:05:00Z")

    def test_stats_without_since(self):
        self.populate()
        self.assertEqual(self.store.get_stats(), {
            "real_launches": 3, "dryrun_launches": 2, "unique_tasks": 4,
            "by_executor": {"sonnet": 2, "gpt": 1},
            "by_project": {"repo-alpha": 2, "repo-beta": 1},
            "review_launches": 3, "review_attests": 1, "review_overrides": 1,
            "by_reviewer": {"gpt": 2, "sonnet": 1},
            "avg_reviews_per_reviewed_task": 1.5,
            "completed_dispatches": 2, "failed_dispatches": 1, "parse_errors": 2,
        })

    def test_stats_with_since_filters_each_event_and_error_date(self):
        self.populate()
        self.assertEqual(self.store.get_stats(since="2026-12-01"), {
            "real_launches": 2, "dryrun_launches": 2, "unique_tasks": 3,
            "by_executor": {"sonnet": 1, "gpt": 1},
            "by_project": {"repo-alpha": 1, "repo-beta": 1},
            "review_launches": 2, "review_attests": 1, "review_overrides": 1,
            "by_reviewer": {"gpt": 1, "sonnet": 1},
            "avg_reviews_per_reviewed_task": 2.0,
            "completed_dispatches": 1, "failed_dispatches": 1, "parse_errors": 1,
        })

    def test_future_and_empty_stats_have_zero_counts(self):
        empty = {
            "real_launches": 0, "dryrun_launches": 0, "unique_tasks": 0,
            "by_executor": {}, "by_project": {}, "review_launches": 0,
            "review_attests": 0, "review_overrides": 0, "by_reviewer": {},
            "avg_reviews_per_reviewed_task": 0.0, "completed_dispatches": 0,
            "failed_dispatches": 0, "parse_errors": 0,
        }
        self.assertEqual(self.store.get_stats(), empty)
        self.populate()
        self.assertEqual(self.store.get_stats(since="2026-12-02"), empty)

    def test_since_exit_uses_start_identity_from_before_cutoff(self):
        self.write_log("ocx-dispatch.log", [
            dispatch_start(timestamp="2026-11-30T23:59:00Z"),
            dispatch_exit(timestamp="2026-12-01T00:01:00Z"),
        ])
        self.store.sync_logs(self.logs)
        stats = self.store.get_stats(since="2026-12-01")
        self.assertEqual(stats["unique_tasks"], 1)
        self.assertEqual(stats["completed_dispatches"], 1)

    def test_stats_limit_top_projects_and_exclude_dryruns_from_breakdowns(self):
        self.write_log("ocx.log", [
            launch(task_id=f"task-{index:03}", project=f"repo-{index:03}")
            for index in range(12)
        ] + [launch(task_id="task-dry", project="repo-dry", executor="dry", dryrun=True)])
        self.store.sync_logs(self.logs)
        stats = self.store.get_stats()
        self.assertEqual(len(stats["by_project"]), 10)
        self.assertEqual(stats["by_executor"], {"sonnet": 12})
        self.assertNotIn("repo-dry", stats["by_project"])

    def test_undated_error_uses_observation_time(self):
        self.write_log("ocx.log", ["broken record"])
        self.store.sync_logs(self.logs)
        timestamp = self.store.connection.execute("SELECT ts FROM ingest_errors").fetchone()[0]
        self.assertIsNotNone(datetime.fromisoformat(timestamp).tzinfo)
        self.assertEqual(self.store.get_stats()["parse_errors"], 1)
        self.assertEqual(self.store.get_stats(since="9999-01-01")["parse_errors"], 0)


if __name__ == "__main__":
    unittest.main()
