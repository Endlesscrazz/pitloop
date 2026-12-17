"""v1.6 M05: single-profile WAL-aware backup and verified staged upgrade on synthetic homes.

Every test builds a fresh home under tempfile.TemporaryDirectory(). The real user profile is never
read or written. Branch fixtures are neutral; the one recorded legacy branch name is asserted to
survive the migration byte for byte.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import unittest
from unittest import mock

from ocx import cli
from ocx import profile_migration, schema
from ocx.delegate_jobs import DelegationJobs, PlannerInbox
from ocx.profile_migration import (
    FENCE_PREFIX,
    MIGRATION_PHASES,
    SENTINEL_NAME,
    SOURCE_LOCK_NAME,
    _FACETS,
    _facet_values,
    upgrade_profile,
    verify_restore_manifest,
)
from ocx.schema import OcxConfig
from ocx.state_machine import TaskStateMachine
from ocx.store import OcxStore
from ocx.workspace_profiles import (
    activate_workspace_profile,
    add_workspace_profile,
    load_workspace_profiles,
    resolve_workspace_profile,
)
from tests.test_v16_m05_ledger_retirement_guard import ENTRY_POINTS
from tests.test_v16_m04_migration_preview import (
    LEGACY_BRANCH,
    SyntheticHomeCase,
    insert_claim,
    insert_delivery,
    insert_task,
    tree_snapshot,
)


START = datetime(2026, 12, 1, tzinfo=timezone.utc)
EPOCH = START.timestamp()
ENABLED = OcxConfig(background_delegation_enabled=True)
RECIPIENT = {"recipient_endpoint": "herdr", "recipient_session": "s1", "recipient_pane": "p1", "recipient_generation": 1}


def setUpModule() -> None:
    """Isolated temp-DB inbox tests must not be blocked by an outer planner-notify disable.

    Both disable names are removed for this module only and restored when it ends.
    """
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    for name in ("OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_DISABLE_PLANNER_NOTIFY"):
        os.environ.pop(name, None)


def enqueue(inbox: PlannerInbox) -> dict:
    return inbox.enqueue(project="demo", event_id="evt-1", request_id="req-1", message="please decide", **RECIPIENT)


def ticking_clock():
    moment = [START]

    def tick() -> datetime:
        moment[0] += timedelta(milliseconds=1)
        return moment[0]
    return tick


def read_ro(path: Path, query: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return conn.execute(query, params).fetchall()
    finally:
        conn.close()


class UpgradeCase(SyntheticHomeCase):
    def upgrade(self, target: str = "work", **kwargs):
        return upgrade_profile(target_profile=target, home_dir=self.synthetic.home, clock=ticking_clock(), **kwargs)

    def add_sibling(self) -> tuple[dict[str, Path], dict]:
        paths = self.synthetic.add_profile("sibling", populated=True, default=True)
        _, profiles = load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)
        return paths, profiles["sibling"].to_dict()


class WalAwareUpgradeTests(UpgradeCase):
    def test_committed_wal_rows_reach_backup_and_destination(self) -> None:
        self.synthetic.ocx_v2()
        self.synthetic.leave_wal_frames()
        wal = Path(f"{self.synthetic.ocx_db}-wal")
        self.assertGreater(wal.stat().st_size, 0)
        # Prove the row lives only in the WAL: the main file alone does not have it.
        main_only = self.synthetic.root / "main-only.db"
        shutil.copyfile(self.synthetic.ocx_db, main_only)
        self.assertEqual(read_ro(main_only, "SELECT COUNT(*) FROM tasks WHERE task_id = 'wal-only-task'"), [(0,)])

        result = self.upgrade()
        self.assertEqual(result["status"], "completed", result)
        destination = Path(result["profile"]["db_path"])
        backup = next(Path(f["backup_path"]) for f in json.loads(Path(result["manifest_path"]).read_text())["files"]
                      if f["role"] == "database")
        for path in (destination, backup):
            with self.subTest(path=path.name):
                self.assertEqual(read_ro(path, "SELECT branch FROM tasks WHERE task_id = 'wal-only-task'"),
                                 [("feature/wal-only",)])
                self.assertEqual(read_ro(path, "SELECT COUNT(*) FROM tasks"), [(3,)])
                self.assertEqual(read_ro(path, "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger'"), [(0,)])

        # Split brain: the old store is read-only, and stays fenced even if someone restores its mode.
        self.assertEqual(self.synthetic.ocx_db.stat().st_mode & 0o222, 0)
        for expected in ("readonly", "fenced"):
            old_store = sqlite3.connect(self.synthetic.ocx_db)
            with self.assertRaises(sqlite3.DatabaseError) as caught:
                insert_task(old_store, "late-write", "feature/late")
            old_store.close()
            self.assertIn(expected, str(caught.exception))
            for suffix in ("", "-wal", "-shm"):  # someone restores the write bits by hand
                path = Path(f"{self.synthetic.ocx_db}{suffix}")
                if path.exists():
                    os.chmod(path, 0o600)
        new_store = sqlite3.connect(destination)
        insert_task(new_store, "after-switch", "feature/after")
        new_store.commit()
        new_store.close()
        sentinel = json.loads((self.synthetic.ocx_data / SENTINEL_NAME).read_text())
        self.assertEqual(sentinel["migrated_to_profile"], "work")


class ParityAndIsolationTests(UpgradeCase):
    def test_parity_preserves_records_and_leaves_sibling_untouched(self) -> None:
        self.synthetic.ocx_v2()
        sibling_paths, sibling_entry = self.add_sibling()
        sibling_dirs = [self.synthetic.config / "pitloop" / "profiles" / "sibling",
                        self.synthetic.data / "pitloop" / "profiles" / "sibling"]
        before = {str(d): tree_snapshot(d) for d in sibling_dirs}
        hook = self.synthetic.ocx_config / "hooks" / "user-hook.sh"
        hook.parent.mkdir()
        hook.write_text("#!/bin/sh\n", encoding="utf-8")
        source_facets = self._facets(self.synthetic.ocx_db, "work")  # with the documented profile re-keying

        result = self.upgrade("work")
        self.assertEqual(result["status"], "completed", result)
        destination = Path(result["profile"]["db_path"])
        self.assertEqual(self._facets(destination), source_facets)
        self.assertEqual(sorted(result["parity"]["facets"]), sorted([*_FACETS, "table_digests", "autoincrement"]))
        # Recorded branch names survive verbatim, including the legacy one.
        self.assertEqual(read_ro(destination, "SELECT branch FROM tasks WHERE task_id = 'legacy-task'"), [(LEGACY_BRANCH,)])
        self.assertEqual(read_ro(destination, "SELECT attempt_id, review_rounds FROM tasks WHERE task_id = 'legacy-task'"), [(2, 2)])
        self.assertEqual([r[0] for r in read_ro(destination, "SELECT to_state FROM task_events ORDER BY event_id")],
                         ["running", "verifying", "archived"])
        self.assertEqual(read_ro(destination, "SELECT fingerprint, revision FROM lessons ORDER BY lesson_id"),
                         [("lesson-a", 3), ("lesson-b", 1)])
        self.assertEqual(read_ro(destination, "SELECT status FROM planner_delivery_queue"), [("pending",)])
        # Config and override files arrive byte-identical; the user hook is left in place.
        target = self.synthetic.profile_paths("work")
        self.assertEqual(target["config_path"].read_bytes(), (self.synthetic.ocx_config / "config.json").read_bytes())
        self.assertEqual(target["override_path"].read_bytes(), (self.synthetic.ocx_cache / "active-override.json").read_bytes())
        self.assertTrue(hook.is_file())
        self.assertIn(str(hook), [item["path"] for item in result["unmanaged_items"]])
        # The sibling profile: files byte-identical, registry entry unchanged, still the default.
        self.assertEqual({str(d): tree_snapshot(d) for d in sibling_dirs}, before)
        default_name, profiles = load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)
        self.assertEqual(profiles["sibling"].to_dict(), sibling_entry)
        self.assertEqual(default_name, "sibling")
        self.assertFalse(result["registry"]["is_default"])
        resolved = resolve_workspace_profile(explicit="work", profiles_path=self.synthetic.registry, env={})
        self.assertEqual(resolved.db_path, target["db_path"])
        self.assertEqual(read_ro(sibling_paths["db_path"], "SELECT COUNT(*) FROM tasks"), [(1,)])

    def test_manifest_is_sealed_and_records_every_phase(self) -> None:
        self.synthetic.ocx_v2()
        result = self.upgrade("work")
        manifest_path = Path(result["manifest_path"])
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual([p["phase"] for p in manifest["phases"]], list(MIGRATION_PHASES))
        self.assertEqual(manifest["phase"], "completed")
        self.assertEqual(verify_restore_manifest(manifest_path), [])
        roles = {f["role"] for f in manifest["files"]}
        self.assertTrue({"database", "config", "models", "state", "diagnostics", "override"} <= roles)
        self.assertEqual(manifest["database"]["row_counts"]["tasks"], 2)
        self.assertEqual(manifest["hook_registrations"]["config_hooks"], {"enabled": True})
        self.assertEqual(manifest["settings"]["keys"], ["hooks"])
        self.assertGreater(manifest["fence"]["triggers"], 0)
        tampered = dict(manifest, target_profile="other")
        manifest_path.write_text(json.dumps(tampered))
        self.assertIn("manifest digest does not match its contents", verify_restore_manifest(manifest_path))
        # With no default before, the migrated profile becomes the default reader.
        default_name, _ = load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)
        self.assertEqual(default_name, "work")

    def test_parity_mismatch_aborts_and_cleans_staging(self) -> None:
        self.synthetic.ocx_v2()
        before = tree_snapshot(self.synthetic.config) | {"data:" + k: v for k, v in tree_snapshot(self.synthetic.cache).items()}

        def drop_an_event(staged: Path) -> None:
            conn = sqlite3.connect(staged)
            conn.execute("DELETE FROM task_events WHERE event_id = 2")
            conn.commit()
            conn.close()

        result = self.upgrade("work", after_stage=drop_an_event)
        self.assertEqual(result["status"], "aborted")
        self.assertIn("event_order", result["mismatches"])
        self.assertTrue(result["source_unfenced"])
        self.assertTrue(result["staging_removed"])
        self.assertFalse((self.synthetic.data / "pitloop").exists())
        for path in self.synthetic.profile_paths("work").values():
            self.assertFalse(path.exists(), path)
        self.assertFalse(self.synthetic.registry.exists())
        self.assertFalse((self.synthetic.ocx_data / SENTINEL_NAME).exists())
        self.assertEqual(read_ro(self.synthetic.ocx_db, "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger'"), [(0,)])
        self.assertIsNone(marker_of(self.synthetic.ocx_db))
        self.assertEqual(tree_snapshot(self.synthetic.config) | {"data:" + k: v for k, v in tree_snapshot(self.synthetic.cache).items()}, before)

    @staticmethod
    def _facets(path: Path, target: str | None = None) -> dict:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return _facet_values(conn, target)
        finally:
            conn.close()


class CutoverBlockerTests(UpgradeCase):
    def _seed(self, mutate) -> None:
        self.synthetic.ocx_v2()
        conn = sqlite3.connect(self.synthetic.ocx_db)
        mutate(conn)
        conn.commit()
        conn.close()

    def _assert_blocked(self, kind: str) -> None:
        before = tree_snapshot(self.synthetic.root)
        existed = {path: path.exists() for path in self.synthetic.profile_paths("work").values()}
        result = self.upgrade("work")
        self.assertEqual(result["status"], "blocked", result)
        self.assertIn(kind, [b["kind"] for b in result["blockers"]])
        self.assertEqual(result["writes"], [])
        self.assertEqual(tree_snapshot(self.synthetic.root), before, "a blocked upgrade wrote something")
        self.assertEqual({path: path.exists() for path in existed}, existed)

    def test_live_worker_blocks(self) -> None:
        self._seed(lambda c: insert_task(c, "live-task", "feature/live", state="running"))
        self._assert_blocked("live_worker")

    def test_active_launch_claim_blocks(self) -> None:
        self._seed(lambda c: insert_claim(c, "launch-open", "pending", None))
        self._assert_blocked("active_launch_claim")

    def test_active_inbox_claim_blocks(self) -> None:
        self._seed(lambda c: insert_delivery(c, "evt-claimed", "claimed"))
        self._assert_blocked("active_inbox_claim")

    def test_unconfirmed_delivery_blocks(self) -> None:
        self._seed(lambda c: insert_delivery(c, "evt-ambiguous", "ambiguous"))
        self._assert_blocked("unconfirmed_delivery")

    def test_stale_binding_blocks(self) -> None:
        def stale(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO task_runtime_bindings (project, task_id, attempt_id, binding_version, pane_id, status, "
                "runtime_health, bound_at) VALUES ('demo', 'legacy-task', 2, 1, 'p9', 'active', 'lost', ?)",
                ("2026-12-01T00:00:00Z",),
            )
        self._seed(stale)
        self._assert_blocked("stale_binding")

    def test_foreign_profile_request_blocks(self) -> None:
        self._seed(lambda c: insert_delivery(c, "evt-foreign", "pending", profile="someone-else"))
        self._assert_blocked("foreign_profile_request")

    def test_running_loop_and_review_lock_block(self) -> None:
        def loop(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO loop_runs (run_id, goal_id, wave_branch, base_sha, spend_cap_usd, wall_clock_sec, hook_set_hash, "
                "envelope_json, started_at, updated_at) VALUES ('r1', 'g1', 'wave', 'a', 1, 1, 'h', '{}', 't', 't')")
            conn.execute("CREATE TABLE mcp_review_locks (project TEXT, task_id TEXT, owner TEXT, claimed_at REAL)")
            conn.execute("INSERT INTO mcp_review_locks VALUES ('demo', 'fixture-task', 'cli', ?)", (EPOCH,))
        self._seed(loop)
        self._assert_blocked("live_loop_run")
        self._assert_blocked("active_review_lock")

    # -- producer lifecycle: the states come from the real inbox and job store, not from raw rows

    def _inbox(self) -> PlannerInbox:
        return PlannerInbox(self.synthetic.ocx_db, profile="", config=ENABLED, now_fn=lambda: EPOCH)

    def test_receipt_confirmed_and_acked_live_leases_block(self) -> None:
        for step in ("receipt_confirmed", "acked"):
            with self.subTest(step=step):
                shutil.rmtree(self.synthetic.home)
                self.synthetic.home.mkdir()
                self.synthetic.ocx_v2(seed=False)
                inbox = self._inbox()
                enqueue(inbox)
                claimed = inbox.claim(project="demo", **RECIPIENT, lease_ttl=600)
                fence = {"project": "demo", "claim_token": claimed["claim_token"], "request_id": "req-1", **RECIPIENT}
                inbox.confirm_receipt(claimed["delivery_id"], **fence)
                if step == "acked":
                    inbox.ack(claimed["delivery_id"], **fence)
                self.assertEqual(read_ro(self.synthetic.ocx_db, "SELECT status FROM planner_delivery_queue"), [(step,)])
                self._assert_blocked("active_inbox_claim")
                # The same row with a lapsed lease is nobody's work any more.
                late = lambda: datetime.fromtimestamp(EPOCH + 601, timezone.utc)  # noqa: E731
                self.assertTrue(profile_migration.preview_profile_migration(
                    home_dir=self.synthetic.home, target_profile="work", clock=late)["ready"])

    def test_pending_delivery_with_unresolved_binding_blocks(self) -> None:
        # The producer marks a row of the old push queue, which had no recipient endpoint, as unresolved.
        self.synthetic.ocx_v2(seed=False)
        conn = sqlite3.connect(self.synthetic.ocx_db)
        for table in ("planner_delivery_actions", "planner_delivery_claim_attempts", "planner_delivery_events", "planner_delivery_queue"):
            conn.execute(f"DROP TABLE {table}")
        conn.execute(
            "CREATE TABLE planner_delivery_queue (delivery_id INTEGER PRIMARY KEY AUTOINCREMENT, profile TEXT NOT NULL, "
            "project TEXT NOT NULL, event_id TEXT NOT NULL, request_id TEXT NOT NULL, recipient_session TEXT, "
            "recipient_pane TEXT NOT NULL, recipient_generation INTEGER NOT NULL, message TEXT NOT NULL, priority TEXT NOT NULL, "
            "created_at REAL NOT NULL, expires_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'pending', UNIQUE (profile, event_id, recipient_pane, recipient_generation))")
        conn.execute(
            "INSERT INTO planner_delivery_queue (profile, project, event_id, request_id, recipient_pane, recipient_generation, "
            "message, priority, created_at, expires_at, max_attempts) VALUES ('', 'demo', 'e', 'r', 'p', 1, 'm', 'routine', ?, ?, 3)",
            (EPOCH, EPOCH + 9999))
        conn.commit()
        conn.close()
        self._assert_blocked("unresolved_delivery_binding")
        self._inbox()  # the real store opens the ledger and upgrades the queue
        self.assertEqual(read_ro(self.synthetic.ocx_db, "SELECT status, binding_unresolved FROM planner_delivery_queue"), [("pending", 1)])
        self._assert_blocked("unresolved_delivery_binding")

    def test_running_and_slot_holding_jobs_block(self) -> None:
        self.synthetic.ocx_v2(seed=False)
        jobs = DelegationJobs(self.synthetic.ocx_db, profile="", config=ENABLED, now_fn=lambda: EPOCH)
        job = jobs.submit_job(project="demo", request_key="k", payload={"x": 1}, owner_session="s1")
        self.assertIsNotNone(jobs.claim_job(job_id=job["job_id"], worker_pid=os.getpid()))
        self._assert_blocked("live_delegation_job")
        # A cancel ends the job at once, but its worker may still run and keeps the slot.
        self.assertEqual(jobs.cancel_job(job["job_id"])["state"], "cancelled")
        self.assertEqual(read_ro(self.synthetic.ocx_db, "SELECT state, slot_held FROM delegation_jobs"), [("cancelled", 1)])
        self._assert_blocked("live_delegation_job")

    def test_two_populated_ledgers_block(self) -> None:
        self.synthetic.ocx_v2()
        self.synthetic.add_profile("work", populated=True)
        self._assert_blocked("two_populated_ledgers")

    def test_existing_empty_target_blocks(self) -> None:
        self.synthetic.ocx_v2()
        self.synthetic.add_profile("work", populated=False)
        self._assert_blocked("target_exists")

    def test_second_run_after_switch_is_blocked(self) -> None:
        self.synthetic.ocx_v2()
        self.assertEqual(self.upgrade("work")["status"], "completed")
        self._assert_blocked("retired_source")


class SourceOwnershipTests(UpgradeCase):
    """Finding 1: one lock per canonical source ledger, and each migration owns only its own fence."""

    def _triggers(self) -> list[str]:
        return [row[0] for row in read_ro(self.synthetic.ocx_db, "SELECT name FROM sqlite_master WHERE type = 'trigger'")]

    def test_second_target_is_blocked_while_the_first_runs(self) -> None:
        self.synthetic.ocx_v2()
        seen: list[dict] = []
        first = self.upgrade("first", after_stage=lambda _: seen.append(self.upgrade("second")))
        self.assertEqual(seen[0]["status"], "blocked")
        self.assertEqual([b["kind"] for b in seen[0]["blockers"]], ["migration_in_progress"])
        self.assertEqual(first["status"], "completed", first)
        prefix = FENCE_PREFIX + json.loads(Path(first["manifest_path"]).read_text())["migration_id"] + "_"
        self.assertTrue(self._triggers() and all(name.startswith(prefix) for name in self._triggers()))
        self.assertFalse((self.synthetic.ocx_data / SOURCE_LOCK_NAME).exists())

    def test_parallel_migrations_into_two_targets_complete_once(self) -> None:
        self.synthetic.ocx_v2()
        barrier, results = threading.Barrier(2), {}

        def run(target: str) -> None:
            barrier.wait()
            results[target] = self.upgrade(target)

        threads = [threading.Thread(target=run, args=(name,)) for name in ("first", "second")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(sorted(r["status"] for r in results.values()), ["blocked", "completed"])
        winner = next(name for name, r in results.items() if r["status"] == "completed")
        _, profiles = load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)
        self.assertEqual(list(profiles), [winner])

    def test_retirement_is_rechecked_under_the_source_lock(self) -> None:
        self.synthetic.ocx_v2()
        real_lock, done = profile_migration._source_lock, []

        def slow_lock(source_db: Path):  # the other migration finishes between the first check and the lock
            if not done:
                done.append(True)
                self.assertEqual(self.upgrade("first")["status"], "completed")
            return real_lock(source_db)

        with mock.patch.object(profile_migration, "_source_lock", slow_lock):
            late = self.upgrade("second")
        self.assertEqual(late["status"], "blocked")
        # "conflict" marks the recheck; the hold's own fence check behind it is only the second line.
        self.assertIn(("retired_source", True), [(b["kind"], b.get("conflict")) for b in late["blockers"]])
        self.assertTrue(self._triggers())
        self.assertEqual(self.synthetic.ocx_db.stat().st_mode & 0o222, 0)

    def test_release_keeps_a_fence_that_another_migration_owns(self) -> None:
        self.synthetic.ocx_v2()
        foreign = f"{FENCE_PREFIX}otherid_tasks_insert"
        conn = sqlite3.connect(self.synthetic.ocx_db)
        conn.execute(f"CREATE TRIGGER {foreign} BEFORE INSERT ON tasks BEGIN SELECT RAISE(ABORT, 'x'); END")
        conn.close()
        hold = profile_migration._SourceHold(self.synthetic.ocx_db, self.synthetic.ocx_data / SENTINEL_NAME, "mine",
                                             target_profile="work", retired_at="t")
        self.assertEqual(hold.acquire()["kind"], "retired_source")
        self.assertTrue(hold.release())
        hold.conn.close()
        self.assertEqual(self._triggers(), [foreign])

    def test_failed_registry_switch_gives_the_source_back(self) -> None:
        self.synthetic.ocx_v2()
        os.chmod(self.synthetic.ocx_db, 0o640)
        with mock.patch.object(profile_migration, "register_migrated_profile_locked", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(OSError, "disk full"):
            self.upgrade("work")
        self.assertEqual(stat.S_IMODE(self.synthetic.ocx_db.stat().st_mode), 0o640)
        self.assertEqual(self._triggers(), [])
        self.assertFalse((self.synthetic.ocx_data / SENTINEL_NAME).exists())
        self.assertFalse((self.synthetic.data / "pitloop").exists())
        with TaskStateMachine(self.synthetic.ocx_db) as machine:  # the old store works again
            self.assertEqual(machine.connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(self.upgrade("work")["status"], "completed")


class ProfileRekeyTests(UpgradeCase):
    """Finding 2: the new profile can reach the requests that the unnamed legacy store wrote."""

    def test_inbox_and_jobs_work_under_the_destination_profile(self) -> None:
        self.synthetic.ocx_v2(seed=False)
        options = {"config": ENABLED, "now_fn": lambda: EPOCH}
        old_inbox = PlannerInbox(self.synthetic.ocx_db, profile="", **options)
        enqueue(old_inbox)
        old_jobs = DelegationJobs(self.synthetic.ocx_db, profile="", **options)
        owner = {"project": "demo", "task_id": "t1", "owner_session": "s1"}
        old_jobs.bind_owner(**owner)
        request = {**owner, "request_key": "k", "payload": {"x": 1}}
        job_id = old_jobs.submit_job(**request)["job_id"]

        result = self.upgrade("work")
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["profile_key_mapping"]["to"], "work")
        self.assertEqual(result["profile_key_mapping"]["rows"]["planner_delivery_queue"], 1)
        profile = resolve_workspace_profile(explicit="work", profiles_path=self.synthetic.registry, env={})
        with activate_workspace_profile(profile):
            jobs = DelegationJobs(profile.db_path, **options)
            status = jobs.get_status(job_id)  # the handle that the owner already holds still works
            self.assertEqual((status["profile"], status["state"]), ("work", "queued"))
            self.assertFalse(jobs.submit_job(**request)["created"])
            self.assertEqual(jobs.claim_job(job_id=job_id)["job_id"], job_id)
            inbox = PlannerInbox(profile.db_path, **options)
            self.assertFalse(enqueue(inbox)["created"])
            claimed = inbox.claim(project="demo", **RECIPIENT)
            self.assertEqual(claimed["message"], "please decide")
            fence = {"project": "demo", "claim_token": claimed["claim_token"], "request_id": "req-1", **RECIPIENT}
            inbox.confirm_receipt(claimed["delivery_id"], **fence)
            self.assertFalse(inbox.submit_action(claimed["delivery_id"], action_payload={"ok": True}, **fence)["duplicate"])
        # The backup keeps the original keys.
        backup = Path(result["backup_dir"]) / "ocx.db"
        self.assertEqual(read_ro(backup, "SELECT profile FROM planner_delivery_queue"), [("",)])

    def test_wrong_rekeying_fails_parity(self) -> None:
        self.synthetic.ocx_v2()

        def undo_mapping(staged: Path) -> None:
            conn = sqlite3.connect(staged)
            conn.execute("UPDATE planner_delivery_queue SET profile = ''")
            conn.commit()
            conn.close()

        result = self.upgrade("work", after_stage=undo_mapping)
        self.assertEqual(result["status"], "aborted")
        self.assertEqual(result["mismatches"], ["pending_requests", "table_digests"])

    def test_colliding_profile_keys_abort(self) -> None:
        self.synthetic.ocx_v2()
        conn = sqlite3.connect(self.synthetic.ocx_db)
        insert_delivery(conn, "evt-pending", "pending", profile="ocx")  # same event as the "" row
        conn.commit()
        conn.close()
        result = self.upgrade("work")
        self.assertEqual((result["status"], result["mismatches"]), ("aborted", ["profile_keys"]))
        self.assertFalse((self.synthetic.data / "pitloop").exists())


RETIRED_TO_WORK = "use target profile 'work'"  # the shared guard names the destination


def master(db: Path | sqlite3.Connection) -> list[tuple]:
    """The whole schema of a ledger: every table, index, trigger and view."""
    query = "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    return db.execute(query).fetchall() if isinstance(db, sqlite3.Connection) else read_ro(db, query)


def marker_of(path: Path) -> dict | None:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return schema.read_ledger_retired_marker(conn)
    finally:
        conn.close()


class MarkerInHoldTests(UpgradeCase):
    """R3 (a): the shared marker is written in the hold transaction and only its writer clears it."""

    def hold(self, migration_id: str = "mine") -> profile_migration._SourceHold:
        hold = profile_migration._SourceHold(
            self.synthetic.ocx_db, self.synthetic.ocx_data / SENTINEL_NAME, migration_id,
            target_profile="work", retired_at="2026-12-17T00:00:00Z")
        self.addCleanup(hold.conn.close)
        return hold

    def test_marker_is_written_in_the_hold_transaction_and_release_clears_it(self) -> None:
        self.synthetic.ocx_v1()
        before = master(self.synthetic.ocx_db)
        hold = self.hold()
        self.assertIsNone(hold.acquire())
        self.assertTrue(hold.conn.in_transaction)
        self.assertEqual(schema.read_ledger_retired_marker(hold.conn),
                         {"migration_id": "mine", "target_profile": "work", "retired_at": "2026-12-17T00:00:00Z"})
        self.assertIsNone(marker_of(self.synthetic.ocx_db))  # not committed yet: nobody else sees it
        self.assertTrue(hold.release())
        self.assertEqual(master(self.synthetic.ocx_db), before)

    def test_release_after_retirement_clears_its_committed_marker(self) -> None:
        self.synthetic.ocx_v1()
        before, mode = master(self.synthetic.ocx_db), stat.S_IMODE(self.synthetic.ocx_db.stat().st_mode)
        hold = self.hold()
        self.assertIsNone(hold.acquire())
        hold.retire({"migrated_to_profile": "work"})
        self.assertEqual(marker_of(self.synthetic.ocx_db)["migration_id"], "mine")
        self.assertTrue(hold.release())
        self.assertEqual(master(self.synthetic.ocx_db), before)
        self.assertEqual(stat.S_IMODE(self.synthetic.ocx_db.stat().st_mode), mode)
        self.assertFalse((self.synthetic.ocx_data / SENTINEL_NAME).exists())

    def test_a_foreign_marker_is_never_cleared(self) -> None:
        self.synthetic.ocx_v1()
        conn = sqlite3.connect(self.synthetic.ocx_db, isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        schema.write_ledger_retired_marker(conn, migration_id="theirs", target_profile="elsewhere", retired_at="t")
        conn.execute("COMMIT")
        conn.close()
        before = master(self.synthetic.ocx_db)
        hold = self.hold()
        refusal = hold.acquire()
        self.assertEqual((refusal["kind"], refusal["retired_to_profile"]), ("retired_source", "elsewhere"))
        self.assertTrue(hold.release())  # nothing of its own to undo
        self.assertEqual(master(self.synthetic.ocx_db), before)
        self.assertEqual(marker_of(self.synthetic.ocx_db)["migration_id"], "theirs")
        result = self.upgrade("work")
        self.assertEqual(result["status"], "blocked")
        # Retired for a profile that the registry lacks: reported as an interrupted switch, never touched.
        found = [b for b in result["blockers"] if b["kind"] == "interrupted_switch"]
        self.assertEqual([(b["target_profile"], b["manifest_path"]) for b in found], [("elsewhere", None)])
        self.assertEqual(master(self.synthetic.ocx_db), before)

    def test_an_aborted_upgrade_leaves_no_marker(self) -> None:
        self.synthetic.ocx_v1()
        before = master(self.synthetic.ocx_db)

        def drop_a_row(staged: Path) -> None:
            conn = sqlite3.connect(staged)
            conn.execute("DELETE FROM launches")
            conn.commit()
            conn.close()

        result = self.upgrade("work", after_stage=drop_a_row)
        self.assertEqual((result["status"], result["source_unfenced"]), ("aborted", True))
        self.assertIsNone(marker_of(self.synthetic.ocx_db))
        self.assertEqual(master(self.synthetic.ocx_db), before)


class CleanDestinationTests(UpgradeCase):
    """R3 (b): the promoted profile database carries no retirement state; the source does."""

    def test_destination_and_backup_carry_no_marker_or_fence(self) -> None:
        for build in (self.synthetic.ocx_v1, self.synthetic.ocx_v2):
            with self.subTest(source=build.__name__):
                shutil.rmtree(self.synthetic.home)
                self.synthetic.home.mkdir()
                build()
                result = self.upgrade("work")
                self.assertEqual(result["status"], "completed", result)
                migration_id = json.loads(Path(result["manifest_path"]).read_text())["migration_id"]
                self.assertEqual(marker_of(self.synthetic.ocx_db)["target_profile"], "work")
                self.assertEqual(marker_of(self.synthetic.ocx_db)["migration_id"], migration_id)
                for path in (Path(result["profile"]["db_path"]), Path(result["backup_dir"]) / "ocx.db"):
                    self.assertIsNone(marker_of(path))
                    names = [row[1] for row in master(path)]
                    self.assertNotIn(schema.LEDGER_RETIRED_TABLE, names)
                    self.assertFalse([name for name in names if name.startswith(FENCE_PREFIX)], names)
                with TaskStateMachine(Path(result["profile"]["db_path"])) as machine:
                    schema.assert_database_not_retired(machine.connection)

    def test_retirement_state_in_staging_aborts_the_switch(self) -> None:
        def add_marker(conn: sqlite3.Connection) -> None:
            conn.execute("BEGIN IMMEDIATE")
            schema.write_ledger_retired_marker(conn, migration_id="stray", target_profile="x", retired_at="t")
            conn.execute("COMMIT")

        def add_fence(conn: sqlite3.Connection) -> None:
            conn.execute(f"CREATE TRIGGER {FENCE_PREFIX}stray BEFORE INSERT ON tasks BEGIN SELECT RAISE(ABORT, 'x'); END")

        for name, residue in (("marker", add_marker), ("fence", add_fence)):
            with self.subTest(residue=name):
                shutil.rmtree(self.synthetic.home)
                self.synthetic.home.mkdir()
                self.synthetic.ocx_v2()

                def stage(staged: Path) -> None:
                    conn = sqlite3.connect(staged, isolation_level=None)
                    residue(conn)
                    conn.close()

                result = self.upgrade("work", after_stage=stage)
                self.assertEqual(result["status"], "aborted", result)
                self.assertEqual(result["mismatches"], ["retirement_marker"])
                self.assertIsNone(marker_of(self.synthetic.ocx_db))
                self.assertFalse(self.synthetic.registry.exists())


class RetiredSourceTests(UpgradeCase):
    """R3 (c): handles opened before the cutover fail with the target-profile error and change nothing."""

    def test_v1_source_rejects_new_clients(self) -> None:
        self.synthetic.ocx_v1()
        result = self.upgrade("work")
        self.assertEqual(result["status"], "completed", result)
        before = tree_snapshot(self.synthetic.ocx_data)
        for client in (TaskStateMachine, OcxStore):
            with self.subTest(client=client.__name__), self.assertRaises(sqlite3.OperationalError) as caught:
                client(self.synthetic.ocx_db)
            self.assertIn(RETIRED_TO_WORK, str(caught.exception))
        self.assertEqual(tree_snapshot(self.synthetic.ocx_data), before)
        self.assertEqual(self.tables(self.synthetic.ocx_db), ["launches", schema.LEDGER_RETIRED_TABLE])
        with TaskStateMachine(Path(result["profile"]["db_path"])) as machine:  # the new store takes the schema
            self.assertEqual(machine.connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

    @staticmethod
    def tables(db: Path | sqlite3.Connection) -> list[str]:
        return [row[1] for row in master(db) if row[0] == "table" and not row[1].startswith("sqlite_")]

    def open_before_migration(self) -> sqlite3.Connection:
        """A connection whose writable file descriptor is older than the retirement."""
        conn = sqlite3.connect(self.synthetic.ocx_db, timeout=30, check_same_thread=False)
        self.addCleanup(conn.close)
        self.assertEqual(self.tables(conn), ["launches"])
        return conn

    def assert_unchanged(self, conn: sqlite3.Connection) -> None:
        self.assertEqual(self.tables(conn), ["launches", schema.LEDGER_RETIRED_TABLE])
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM launches").fetchone()[0], 1)
        self.assertEqual(schema.read_ledger_retired_marker(conn)["target_profile"], "work")

    def migrate_while_waiting(self, client) -> BaseException | None:
        """Start client(waiting) during the write hold, let retirement commit, and return its error.

        `waiting` is the event that the client sets when it is about to wait for the write lock.
        """
        waiting, outcome, threads = threading.Event(), [], []

        def run() -> None:
            try:
                client(waiting)
                outcome.append(None)
            except BaseException as error:  # noqa: BLE001 - the test inspects it
                outcome.append(error)

        def start(_: Path) -> None:
            threads.append(threading.Thread(target=run))
            threads[0].start()
            self.assertTrue(waiting.wait(10))
            threads[0].join(0.2)
            self.assertEqual(outcome, [], "the client did not wait for the migration")

        result = self.upgrade("work", after_stage=start)
        self.assertEqual(result["status"], "completed", result)
        threads[0].join(30)
        self.assertEqual(len(outcome), 1)
        return outcome[0]

    @staticmethod
    def announce(conn: sqlite3.Connection, waiting: threading.Event) -> None:
        conn.set_trace_callback(lambda sql: waiting.set() if sql.startswith("BEGIN IMMEDIATE") else None)

    def test_waiting_inbox_cannot_initialize_or_enqueue_after_retirement(self) -> None:
        self.synthetic.ocx_v1()
        conn = self.open_before_migration()

        def client(waiting: threading.Event) -> None:
            self.announce(conn, waiting)
            PlannerInbox(conn, profile="", config=ENABLED)

        error = self.migrate_while_waiting(client)
        self.assertIsInstance(error, sqlite3.OperationalError)
        self.assertIn(RETIRED_TO_WORK, str(error))
        before = master(conn)
        # Stores set up earlier resume on the same handle. The v1 ledger never got their tables,
        # and the guard refused to create them, so every write fails and nothing appears.
        for store in (PlannerInbox, DelegationJobs):
            resumed = store(self.synthetic.root / "scratch.db", profile="", config=ENABLED)
            resumed._db = conn
            with self.subTest(store=store.__name__), self.assertRaises(sqlite3.OperationalError):
                if store is PlannerInbox:
                    enqueue(resumed)
                else:
                    resumed.submit_job(project="demo", request_key="k", payload={"x": 1}, owner_session="s1")
            self.assertFalse(conn.in_transaction)
        self.assertEqual(master(conn), before)
        self.assert_unchanged(conn)

    def test_waiting_state_machine_cannot_initialize_after_retirement(self) -> None:
        self.synthetic.ocx_v1()
        conn = self.open_before_migration()
        real_connect, main = sqlite3.connect, threading.current_thread()

        def client(waiting: threading.Event) -> None:
            def connect(*args, **kwargs):
                opened = real_connect(*args, **kwargs)
                if threading.current_thread() is not main:
                    self.announce(opened, waiting)
                return opened

            with mock.patch("sqlite3.connect", connect):
                TaskStateMachine(self.synthetic.ocx_db)

        error = self.migrate_while_waiting(client)
        self.assertIsInstance(error, sqlite3.OperationalError)
        self.assertIn(RETIRED_TO_WORK, str(error))
        self.assert_unchanged(conn)

    def test_pre_opened_handles_fail_at_every_guarded_entry_point(self) -> None:
        self.synthetic.ocx_v1()
        handles = {name: self.open_before_migration() for name in ENTRY_POINTS}  # opened, idle, before cutover
        result = self.upgrade("work")
        self.assertEqual(result["status"], "completed", result)
        before = master(self.synthetic.ocx_db)
        for name, call in ENTRY_POINTS.items():
            with self.subTest(entry_point=name), self.assertRaises(sqlite3.OperationalError) as caught:
                call(handles[name])
            self.assertIn(RETIRED_TO_WORK, str(caught.exception))
            self.assertEqual(master(self.synthetic.ocx_db), before, name)
        conn = handles["governance"]
        for statement in ("INSERT INTO launches VALUES ('h2', 't', 'demo', 'x')",
                          f"DELETE FROM {schema.LEDGER_RETIRED_TABLE}"):
            with self.subTest(statement=statement), self.assertRaisesRegex(sqlite3.DatabaseError, "fenced"):
                conn.execute(statement)
            conn.rollback()
        self.assertEqual(master(self.synthetic.ocx_db), before)
        self.assert_unchanged(conn)

    def test_failed_switch_removes_the_marker_and_fence(self) -> None:
        self.synthetic.ocx_v1()
        with mock.patch.object(profile_migration, "register_migrated_profile_locked", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(OSError, "disk full"):
            self.upgrade("work")
        self.assertEqual(read_ro(self.synthetic.ocx_db, "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"), [("launches",)])
        with TaskStateMachine(self.synthetic.ocx_db) as machine:
            self.assertEqual(machine.connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

    def test_cli_refuses_a_retired_ledger_and_names_the_replacement(self) -> None:
        self.synthetic.ocx_v2()
        self.assertEqual(self.upgrade("work")["status"], "completed")
        other = self.synthetic.ocx_data / "other.db"
        for db, code, text in ((self.synthetic.ocx_db, 1, "moved to profile 'work'"), (other, 0, "")):
            with self.subTest(db=db.name):
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    self.assertEqual(cli.main(["--db", str(db), "list", "--json"], prog="pitloop"), code)
                self.assertIn(text, err.getvalue())


class PermissionTests(UpgradeCase):
    """Finding 5: private files stay private in the backup and in the destination."""

    def test_private_source_is_never_widened(self) -> None:
        self.synthetic.ocx_v2()
        for directory in (self.synthetic.ocx_config, self.synthetic.ocx_data, self.synthetic.ocx_cache):
            os.chmod(directory, 0o700)
            for path in directory.iterdir():
                os.chmod(path, 0o600)
        old_umask = os.umask(0)  # nothing may depend on the umask
        self.addCleanup(os.umask, old_umask)
        result = self.upgrade("work")
        self.assertEqual(result["status"], "completed", result)

        def mode(path: Path) -> int:
            return stat.S_IMODE(path.lstat().st_mode)

        self.assertEqual(mode(self.synthetic.ocx_db), 0o400)
        targets = self.synthetic.profile_paths("work")
        for path in targets.values():
            self.assertEqual(mode(path), 0o600, path)
            self.assertEqual(mode(path.parent), 0o700, path.parent)
        staging = self.synthetic.data / "pitloop" / "migrations"
        for path in (staging, *staging.rglob("*")):
            self.assertEqual(mode(path) & 0o077, 0, path)
        backups = [p for p in Path(result["backup_dir"]).rglob("*") if p.is_file()]
        self.assertEqual(len(backups), len(targets))
        for path in backups:
            self.assertEqual(mode(path), 0o400, path)

    def test_shared_source_keeps_its_mode_and_backups_lose_only_write_bits(self) -> None:
        self.synthetic.ocx_v2()
        config = self.synthetic.ocx_config / "config.json"
        os.chmod(config, 0o640)
        result = self.upgrade("work")
        self.assertEqual(stat.S_IMODE(self.synthetic.profile_paths("work")["config_path"].stat().st_mode), 0o640)
        saved = next(p for p in Path(result["backup_dir"]).rglob("config.json"))
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o440)


class RegistryRaceTests(UpgradeCase):
    """R4 B1: promotion runs under the shared registry lock, with a bounded wait and a clean refusal."""

    def test_registry_lock_is_shared_and_its_wait_is_bounded(self) -> None:
        from ocx.workspace_profiles import RegistryBusy, registry_lock

        with registry_lock(self.synthetic.registry):
            started = datetime.now()
            with self.assertRaises(RegistryBusy):
                with registry_lock(self.synthetic.registry, timeout_sec=0.2):
                    pass
            self.assertLess((datetime.now() - started).total_seconds(), 2)
            adder = threading.Thread(target=add_workspace_profile, args=("other",),
                                     kwargs={"profiles_path": self.synthetic.registry, "home_dir": self.synthetic.home})
            adder.start()
            adder.join(0.3)
            self.assertTrue(adder.is_alive(), "add_workspace_profile did not wait for the registry lock")
        adder.join(30)
        self.assertIn("other", load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)[1])

    def test_busy_registry_blocks_and_gives_the_source_back(self) -> None:
        from ocx.workspace_profiles import registry_lock

        self.synthetic.ocx_v2()
        mode = stat.S_IMODE(self.synthetic.ocx_db.stat().st_mode)
        with registry_lock(self.synthetic.registry):
            result = self.upgrade("work", registry_timeout_sec=0.2)
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual([b["kind"] for b in result["blockers"]], ["registry_busy"])
        self.assertTrue(result["source_unfenced"])
        self.assertIsNone(marker_of(self.synthetic.ocx_db))
        self.assertEqual(read_ro(self.synthetic.ocx_db, "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger'"), [(0,)])
        self.assertEqual(stat.S_IMODE(self.synthetic.ocx_db.stat().st_mode), mode)
        self.assertFalse((self.synthetic.ocx_data / SENTINEL_NAME).exists())
        for path in self.synthetic.profile_paths("work").values():
            self.assertFalse(path.exists(), path)
        self.assertFalse((self.synthetic.data / "pitloop" / "migrations" / "work").exists())
        conn = sqlite3.connect(self.synthetic.ocx_db)
        insert_task(conn, "still-writable", "feature/still")
        conn.commit()
        conn.close()

    def test_target_added_before_the_switch_blocks_without_touching_its_files(self) -> None:
        self.synthetic.ocx_v2()
        created: dict[Path, bytes] = {}

        def add_target(_: Path) -> None:
            add_workspace_profile("work", profiles_path=self.synthetic.registry, home_dir=self.synthetic.home)
            for path in self.synthetic.profile_paths("work").values():
                if path.exists():
                    created[path] = path.read_bytes()

        result = self.upgrade("work", after_stage=add_target)
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual([b["kind"] for b in result["blockers"]], ["target_exists"])
        self.assertTrue(created)
        self.assertEqual({path: path.read_bytes() for path in created}, created)
        self.assertFalse(self.synthetic.profile_paths("work")["db_path"].exists())
        self.assertIsNone(marker_of(self.synthetic.ocx_db))
        self.assertEqual(sorted(load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)[1]), ["work"])

    def test_add_workspace_profile_waits_for_the_promotion_and_then_refuses(self) -> None:
        self.synthetic.ocx_v2()
        real_place, outcome, threads = profile_migration._place_file, [], []

        def add() -> None:
            try:
                add_workspace_profile("work", profiles_path=self.synthetic.registry, home_dir=self.synthetic.home)
                outcome.append(None)
            except ValueError as error:
                outcome.append(error)

        def place(*args, **kwargs):
            if not threads:
                threads.append(threading.Thread(target=add))
                threads[0].start()
                threads[0].join(0.3)
                self.assertTrue(threads[0].is_alive(), "add_workspace_profile ran inside the promotion")
            return real_place(*args, **kwargs)

        with mock.patch.object(profile_migration, "_place_file", place):
            result = self.upgrade("work")
        threads[0].join(30)
        self.assertEqual(result["status"], "completed", result)
        self.assertIn("already exists", str(outcome[0]))
        profile = load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)[1]["work"]
        self.assertEqual(str(profile.db_path), result["profile"]["db_path"])

    def test_a_crash_between_retire_and_registration_is_reported_and_refused(self) -> None:
        self.synthetic.ocx_v2()
        child = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from ocx import profile_migration\n"
            "profile_migration.register_migrated_profile_locked = lambda *a, **k: os._exit(70)\n"
            "profile_migration.upgrade_profile(target_profile='work', home_dir=Path(sys.argv[1]))\n"
            "os._exit(3)\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", child, str(self.synthetic.home)], capture_output=True, text=True,
            env={"PATH": os.environ["PATH"], "HOME": str(self.synthetic.home), "PYTHONDONTWRITEBYTECODE": "1",
                 "PYTHONPATH": str(Path(profile_migration.__file__).resolve().parents[1])},
        )
        self.assertEqual(done.returncode, 70, done.stderr)
        self.assertEqual(marker_of(self.synthetic.ocx_db)["target_profile"], "work")  # retired, not registered
        self.assertNotIn("work", load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)[1])
        before = tree_snapshot(self.synthetic.root)
        report = profile_migration.preview_profile_migration(home_dir=self.synthetic.home, target_profile="work")
        again = self.upgrade("work")
        self.assertEqual(again["status"], "blocked")
        for blockers in (report["blockers"], again["blockers"]):
            found = [b for b in blockers if b["kind"] == "interrupted_switch"]
            self.assertEqual(len(found), 1, blockers)
            self.assertEqual(found[0]["target_profile"], "work")
            self.assertTrue(Path(found[0]["manifest_path"]).is_file())
            self.assertTrue(Path(found[0]["backup_path"]).is_file())
            self.assertIn(found[0]["manifest_path"], found[0]["detail"])
            self.assertIn(found[0]["backup_path"], found[0]["detail"])
        self.assertEqual([b["detail"] for b in report["blockers"] if b["kind"] == "interrupted_switch"],
                         [b["detail"] for b in again["blockers"] if b["kind"] == "interrupted_switch"])
        self.assertEqual(tree_snapshot(self.synthetic.root), before)  # never un-retired, never overwritten
        self.assertEqual(marker_of(self.synthetic.ocx_db)["target_profile"], "work")


class OlderSchemaUpgradeTests(UpgradeCase):
    """R4 B2: a supported pre-admission v2 ledger upgrades with full parity."""

    def test_pre_admission_ledger_upgrades(self) -> None:
        self.synthetic.ocx_v2_pre_admission()
        result = self.upgrade("work")
        self.assertEqual(result["status"], "completed", result)
        destination = Path(result["profile"]["db_path"])
        self.assertEqual(read_ro(destination, "SELECT branch FROM tasks WHERE task_id = 'legacy-task'"), [(LEGACY_BRANCH,)])
        self.assertNotIn("attempt_id", [row[1] for row in read_ro(destination, "PRAGMA table_info(tasks)")])
        # Every facet is really compared: none degrades to the same error string on both sides.
        with contextlib.closing(sqlite3.connect(f"{destination.as_uri()}?mode=ro", uri=True)) as conn:
            facets = profile_migration._facet_values(conn)
        errors = [(name, part) for name, parts in facets.items() if isinstance(parts, list)
                  for part in parts if isinstance(part, str)]
        self.assertEqual(errors, [])
        self.assertEqual(facets["attempt_ids"][0], [["demo", "fixture-task", None], ["demo", "legacy-task", None]])
        with TaskStateMachine(destination) as machine:  # the new store adds the admission columns itself
            columns = [row[1] for row in machine.connection.execute("PRAGMA table_info(tasks)")]
        self.assertIn("attempt_id", columns)


class IdleConnectionTests(UpgradeCase):
    """R4 B3: idle connections no longer block; active writers and held read locks still do."""

    def test_idle_wal_connection_migrates_and_is_fenced(self) -> None:
        self.synthetic.ocx_v2()
        idle = self.synthetic.open_wal_writer()  # wal_autocheckpoint=0, committed WAL-only rows, left open
        self.addCleanup(idle.close)
        self.assertGreater(Path(f"{self.synthetic.ocx_db}-wal").stat().st_size, 0)
        result = self.upgrade("work")
        self.assertEqual(result["status"], "completed", result)
        backup = Path(result["backup_dir"]) / "ocx.db"
        destination = Path(result["profile"]["db_path"])
        for path in (backup, destination):
            self.assertEqual(read_ro(path, "SELECT branch FROM tasks WHERE task_id = 'wal-only-task'"), [("feature/wal-only",)])
        with contextlib.closing(sqlite3.connect(f"{backup.as_uri()}?mode=ro", uri=True)) as b, \
                contextlib.closing(sqlite3.connect(f"{destination.as_uri()}?mode=ro", uri=True)) as d:
            self.assertEqual(profile_migration._facet_values(b, "work")["table_digests"]["tasks"],
                             profile_migration._facet_values(d)["table_digests"]["tasks"])
        wal = Path(f"{self.synthetic.ocx_db}-wal")  # kept by the idle connection
        self.assertTrue(wal.exists())
        self.assertEqual(stat.S_IMODE(wal.stat().st_mode) & 0o222, 0)
        self.assertEqual(stat.S_IMODE(self.synthetic.ocx_db.stat().st_mode) & 0o222, 0)
        before = tree_snapshot(self.synthetic.ocx_data)
        with self.assertRaisesRegex(sqlite3.DatabaseError, "fenced"):
            insert_task(idle, "late", "feature/late")
        idle.rollback()
        with self.assertRaisesRegex(sqlite3.OperationalError, "use target profile 'work'"):
            schema.ensure_governance_schema(idle)
        self.assertEqual(tree_snapshot(self.synthetic.ocx_data), before)

    def test_an_active_writer_blocks_and_the_source_stays_usable(self) -> None:
        self.synthetic.ocx_v2()
        writer = sqlite3.connect(self.synthetic.ocx_db, isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        result = self.upgrade("work")
        self.assertEqual([b["kind"] for b in result["blockers"]], ["source_in_use"])
        writer.execute("COMMIT")
        self.assertIsNone(marker_of(self.synthetic.ocx_db))
        insert_task(writer, "still-writable", "feature/still")

    def test_the_hold_has_no_gap_during_the_backup(self) -> None:
        self.synthetic.ocx_v2()
        idle = self.synthetic.open_wal_writer()
        self.addCleanup(idle.close)
        real_copy, refused = profile_migration._sqlite_copy, []

        def copy(source, destination, **options):
            if not refused:
                probe = sqlite3.connect(self.synthetic.ocx_db, timeout=0.1)
                try:
                    insert_task(probe, "mid-backup", "feature/mid")
                    probe.commit()
                    refused.append(False)
                except sqlite3.OperationalError as error:
                    refused.append("locked" in str(error))
                finally:
                    probe.close()
            return real_copy(source, destination, **options)

        with mock.patch.object(profile_migration, "_sqlite_copy", copy):
            result = self.upgrade("work")
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(refused, [True])
        self.assertEqual(read_ro(Path(result["profile"]["db_path"]), "SELECT COUNT(*) FROM tasks WHERE task_id = 'mid-backup'"), [(0,)])

    def test_rollback_mode_reader_holding_a_shared_lock_blocks_the_commit(self) -> None:
        self.synthetic.ocx_v1()
        mode = stat.S_IMODE(self.synthetic.ocx_db.stat().st_mode)
        reader = sqlite3.connect(self.synthetic.ocx_db, isolation_level=None)
        self.addCleanup(reader.close)

        def hold_shared(_: Path) -> None:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM launches").fetchall()

        result = self.upgrade("work", after_stage=hold_shared)
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual([b["kind"] for b in result["blockers"]], ["source_in_use"])
        reader.execute("COMMIT")
        self.assertTrue(result["source_unfenced"])
        self.assertIsNone(marker_of(self.synthetic.ocx_db))
        self.assertEqual(stat.S_IMODE(self.synthetic.ocx_db.stat().st_mode), mode)
        self.assertFalse((self.synthetic.ocx_data / SENTINEL_NAME).exists())
        for path in self.synthetic.profile_paths("work").values():
            self.assertFalse(path.exists(), path)
        self.assertFalse(self.synthetic.registry.exists())
        reader.execute("INSERT INTO launches VALUES ('h2', 't', 'demo', 'x')")

    def test_rollback_mode_idle_connection_migrates(self) -> None:
        self.synthetic.ocx_v1()
        idle = sqlite3.connect(self.synthetic.ocx_db)
        self.addCleanup(idle.close)
        idle.execute("SELECT COUNT(*) FROM launches").fetchall()  # used, but no open read transaction
        self.assertEqual(self.upgrade("work")["status"], "completed")
        with self.assertRaisesRegex(sqlite3.DatabaseError, "fenced"):
            idle.execute("INSERT INTO launches VALUES ('h2', 't', 'demo', 'x')")

    def test_marker_survives_a_killed_idle_process_with_an_incomplete_checkpoint(self) -> None:
        self.synthetic.ocx_v2()
        child = subprocess.Popen(
            [sys.executable, "-c",
             "import sqlite3, sys, time\n"
             "c = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
             "c.execute('PRAGMA wal_autocheckpoint = 0')\n"
             "c.execute(\"INSERT INTO launches (line_hash, ts, project, task_id, executor, model) VALUES ('w', 't', 'demo', 'x', 'e', 'm')\")\n"
             "c.execute('BEGIN')\n"
             "c.execute('SELECT COUNT(*) FROM tasks').fetchall()  # pins an old read snapshot\n"
             "print('ready', flush=True)\n"
             "time.sleep(600)\n",
             str(self.synthetic.ocx_db)],
            stdout=subprocess.PIPE, text=True,
            env={"PATH": os.environ["PATH"], "HOME": str(self.synthetic.home)},
        )
        self.addCleanup(lambda: child.poll() is None and child.kill())
        self.assertEqual(child.stdout.readline().strip(), "ready")
        result = self.upgrade("work")
        self.assertEqual(result["status"], "completed", result)
        child.send_signal(signal.SIGKILL)
        child.wait(30)
        child.stdout.close()
        self.assertEqual(marker_of(self.synthetic.ocx_db)["target_profile"], "work")
        fresh = sqlite3.connect(self.synthetic.ocx_db)
        self.addCleanup(fresh.close)
        self.assertEqual(schema.read_ledger_retired_marker(fresh)["target_profile"], "work")
        with self.assertRaises(sqlite3.OperationalError):
            insert_task(fresh, "late", "feature/late")
        fresh.rollback()
        with self.assertRaisesRegex(sqlite3.OperationalError, "use target profile 'work'"):
            schema.ensure_governance_schema(fresh)
        with self.assertRaisesRegex(sqlite3.OperationalError, "use target profile 'work'"):
            TaskStateMachine(self.synthetic.ocx_db)
        self.assertEqual(read_ro(Path(result["profile"]["db_path"]), "SELECT COUNT(*) FROM launches WHERE line_hash = 'w'"), [(1,)])


class HarnessHookManifestTests(UpgradeCase):
    """R4 B4: external harness hook registrations reach the manifest and stay untouched."""

    def test_upgrade_records_harness_hooks_without_touching_them(self) -> None:
        self.synthetic.ocx_v2()
        files = self.synthetic.install_harness_hooks()
        roots = [self.synthetic.home / name for name in (".claude", ".codex", ".gemini")]
        before = {str(root): tree_snapshot(root) for root in roots}
        result = self.upgrade("work")
        self.assertEqual(result["status"], "completed", result)
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        recorded = manifest["hook_registrations"]["harness_hooks"]
        self.assertEqual({item["harness"] for item in recorded}, {"claude", "codex", "agy"})
        self.assertIn(str(files["script"]), [item["path"] for item in recorded if item["kind"] == "hook_script"])
        self.assertEqual({str(root): tree_snapshot(root) for root in roots}, before)
        self.assertNotIn(str(files["claude"]), json.dumps(result["writes"]))


class UpgradeCliTests(UpgradeCase):
    def test_apply_prints_clean_json(self) -> None:
        self.synthetic.ocx_v2()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["profile", "migrate", "--home", str(self.synthetic.home), "--apply",
                             "--target-profile", "work", "--json"], prog="pitloop")
        self.assertEqual(code, 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(read_ro(Path(result["profile"]["db_path"]),
                                 "SELECT branch FROM tasks WHERE task_id = 'legacy-task'"), [(LEGACY_BRANCH,)])

    def test_blocked_apply_exits_nonzero(self) -> None:
        self.synthetic.ocx_v2()
        conn = sqlite3.connect(self.synthetic.ocx_db)
        insert_task(conn, "live-task", "feature/live", state="reviewing")
        conn.commit()
        conn.close()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["profile", "migrate", "--home", str(self.synthetic.home), "--apply", "--json"], prog="pitloop")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
