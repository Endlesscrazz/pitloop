"""v1.6 M06: interrupted-upgrade resume, safe rollback and late-event reconciliation.

Every test builds a fresh home under tempfile.TemporaryDirectory(); the real user profile is never
read or written. A crash is a child process that dies with os._exit at one named point of the
upgrade, so no finally block, undo or lock release of the dying run can tidy up after it.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ocx import cli, profile_migration
from ocx.profile_migration import (
    FENCE_PREFIX,
    LOCK_NAME,
    MIGRATION_PHASES,
    ROLLED_BACK_DIR,
    SENTINEL_NAME,
    SOURCE_LOCK_NAME,
    _facet_values,
    _retirement_residue,
    resume_profile_migration,
    rollback_profile_migration,
    verify_restore_manifest,
)
from ocx.admission import supersede_task_evidence
from ocx.state_machine import TaskStateMachine
from ocx.workspace_profiles import load_workspace_profiles, register_migrated_profile, retired_store_profile
from tests.test_v16_m04_migration_preview import NOW, SyntheticHome, insert_delivery, insert_task, tree_snapshot
from tests.test_v16_m05_profile_upgrade import UpgradeCase, marker_of, read_ro, ticking_clock

TARGET = "work"
SRC = str(Path(profile_migration.__file__).resolve().parents[1])
# Where the child dies. Each patch replaces a module global that the upgrade looks up at call time.
CRASH_CHILD = """
import os, sys
from pathlib import Path
from ocx import profile_migration as pm
point = sys.argv[2]
after_stage = None
def die(*_args, **_kwargs):
    os._exit(70)
def die_at(phase_name):
    real = pm._phase
    def phase(manifest, name, clock):
        if name == phase_name:
            die()
        return real(manifest, name, clock)
    pm._phase = phase
if point == "backup":  # the snapshot files exist, the manifest was never written
    die_at("backup")
elif point == "staged":  # staged, parity never ran
    after_stage = die
elif point == "pre_commit":  # target files placed and sentinel written; the fence never committed
    real_json = pm._atomic_json
    def atomic(path, payload):
        real_json(path, payload)
        if path.name == pm.SENTINEL_NAME:
            die()
    pm._atomic_json = atomic
elif point == "pointer_switch":  # after hold.retire(), before the registry write
    pm.register_migrated_profile_locked = die
elif point == "post_switch_verification":  # registered; the manifest says switched, not completed
    die_at("completed")
elif point == "registered":  # the registry write is done; the manifest still says verified
    real_register = pm.register_migrated_profile_locked
    def register(*args, **kwargs):
        real_register(*args, **kwargs)
        die()
    pm.register_migrated_profile_locked = register
elif point.startswith("rollback"):
    if point == "rollback":  # registry switched back and target fenced; source still fenced
        pm._unfence_source = die
    elif point == "rollback_after_unfence":  # source unfenced and committed; sentinel still there
        real_unfence = pm._unfence_source
        def unfence(*args, **kwargs):
            real_unfence(*args, **kwargs)
            die()
        pm._unfence_source = unfence
    elif point == "rollback_after_target_fence":  # target fence committed; no sentinel, manifest untouched
        pm._strip_write_bits = die
    elif point == "rollback_after_sentinel":  # sentinel removed; manifest still says rollback_started
        real_remove = pm._remove_source_sentinel
        def remove(*args, **kwargs):
            real_remove(*args, **kwargs)
            die()
        pm._remove_source_sentinel = remove
    pm.rollback_profile_migration(target_profile="work", home_dir=Path(sys.argv[1]))
    os._exit(3)
pm.upgrade_profile(target_profile="work", home_dir=Path(sys.argv[1]), after_stage=after_stage,
                   make_default=True if "--default" in sys.argv[3:] else None)
os._exit(3)
"""
EXPECTED_PHASE = {"backup": "backup", "staged": "staged", "pre_commit": "pointer_switch",
                  "pointer_switch": "pointer_switch", "post_switch_verification": "post_switch_verification"}


def facets(path: Path, target: str | None = None) -> dict:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return _facet_values(conn, target)
    finally:
        conn.close()


def write(path: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def insert_authorization(conn: sqlite3.Connection, auth_id: str, *, revoked_at: str | None = None,
                         expires_at: str = "2099-01-01T00:00:00Z", decision: str | None = None) -> None:
    conn.execute(
        "INSERT INTO review_round_authorizations (auth_id, decision_id, project, task_id, attempt_id, scope_kind, "
        "extra_rounds, base_cap, actor, reason, expires_at, created_at, revoked_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (auth_id, decision or f"decision-{auth_id}", "demo", "legacy-task", 2, "task", 1, 2, "planner",
         f"reason {auth_id}", expires_at, NOW, revoked_at),
    )


def authorizations(path: Path) -> dict[str, tuple]:
    return {row[0]: row[1:] for row in read_ro(
        path, "SELECT auth_id, revoked_at, expires_at FROM review_round_authorizations ORDER BY auth_id")}


def table_counts(path: Path) -> dict[str, int]:
    names = [row[0] for row in read_ro(path, "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {name: read_ro(path, f'SELECT COUNT(*) FROM "{name}"')[0][0] for name in names}


class RecoveryCase(UpgradeCase):
    def seed(self) -> None:
        """A settled v2 ledger plus one live, one revoked and one expired review authorization."""
        self.synthetic.ocx_v2()
        conn = sqlite3.connect(self.synthetic.ocx_db)
        insert_authorization(conn, "auth-active")
        insert_authorization(conn, "auth-revoked", revoked_at=NOW)
        insert_authorization(conn, "auth-expired", expires_at="2026-01-01T00:00:00Z")
        conn.commit()
        conn.close()
        self.source_auths = authorizations(self.synthetic.ocx_db)

    def crash(self, point: str, home: SyntheticHome | None = None, *, make_default: bool = False) -> None:
        home = home or self.synthetic
        done = subprocess.run(
            [sys.executable, "-c", CRASH_CHILD, str(home.home), point, *(["--default"] if make_default else [])],
            capture_output=True, text=True,
            env={"PATH": os.environ["PATH"], "HOME": str(home.home), "PYTHONDONTWRITEBYTECODE": "1",
                 "PYTHONPATH": SRC},
        )
        self.assertEqual(done.returncode, 70, done.stdout + done.stderr)

    def resume(self, **kwargs) -> dict:
        return resume_profile_migration(target_profile=TARGET, home_dir=self.synthetic.home, clock=ticking_clock(),
                                        **kwargs)

    def rollback(self, **kwargs) -> dict:
        return rollback_profile_migration(target_profile=TARGET, home_dir=self.synthetic.home,
                                          clock=ticking_clock(), **kwargs)

    def migrate(self, target: str = TARGET) -> dict:
        result = self.upgrade(target)
        self.assertEqual(result["status"], "completed", result)
        return result

    @property
    def target_db(self) -> Path:
        return self.synthetic.profile_paths(TARGET)["db_path"]

    @property
    def staging(self) -> Path:
        return self.synthetic.data / "pitloop" / "migrations" / TARGET

    def registered(self) -> dict:
        return load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)[1]

    def runs(self) -> list[Path]:
        return sorted(path for path in self.staging.iterdir() if path.is_dir()) if self.staging.is_dir() else []

    def manifest(self) -> tuple[Path, dict]:
        marker = marker_of(self.synthetic.ocx_db)
        for run in self.runs():
            path = run / "restore-manifest.json"
            if path.is_file():
                data = json.loads(path.read_text())
                if marker is None or data["migration_id"] == marker["migration_id"]:
                    return path, data
        raise AssertionError("no manifest")

    def stable(self) -> dict:
        """The home, minus the per-source lock file that every locked call creates and removes."""
        snapshot = tree_snapshot(self.synthetic.root)
        lock_dir = str(self.synthetic.ocx_data.relative_to(self.synthetic.root))
        return {key: (value[:3] + (0,) + value[4:] if key == lock_dir else value)
                for key, value in snapshot.items() if not key.endswith(SOURCE_LOCK_NAME)}

    def triggers(self, path: Path) -> list[str]:
        return [row[0] for row in read_ro(path, "SELECT name FROM sqlite_master WHERE type = 'trigger'")
                if row[0].startswith(FENCE_PREFIX)]

    def assert_clean_completion(self, expected: dict) -> None:
        self.assertEqual(facets(self.target_db), expected)
        self.assertIn(TARGET, self.registered())
        marker = marker_of(self.synthetic.ocx_db)
        self.assertEqual(marker["target_profile"], TARGET)
        path, manifest = self.manifest()
        self.assertEqual(manifest["phase"], "completed")
        self.assertEqual(verify_restore_manifest(path), [])
        self.assertEqual([p["phase"] for p in manifest["phases"]], list(MIGRATION_PHASES))
        sentinel = json.loads((self.synthetic.ocx_data / SENTINEL_NAME).read_text())
        self.assertEqual(sentinel["migration_id"], manifest["migration_id"])
        self.assertEqual(len(self.runs()), 1, "an interrupted run was left beside the completed one")
        self.assertFalse((self.staging / LOCK_NAME).exists())
        self.assertEqual(stat.S_IMODE(self.synthetic.ocx_db.stat().st_mode) & 0o222, 0)
        # Zero revived authorizations: the revoked one stays revoked, the expired one keeps its expiry.
        self.assertEqual(authorizations(self.target_db), self.source_auths)


class InterruptedUpgradeResumeTests(RecoveryCase):
    def interrupt_and_resume_twice(self, point: str) -> dict:
        self.seed()
        expected = facets(self.synthetic.ocx_db, TARGET)
        source_counts = table_counts(self.synthetic.ocx_db)
        self.crash(point)
        self.assertEqual(TARGET in self.registered(), point == "post_switch_verification")

        first = self.resume()
        self.assertEqual(first["status"], "completed", first)
        self.assertFalse(first["noop"])
        self.assertEqual(first["interrupted_phase"], EXPECTED_PHASE[point])
        self.assert_clean_completion(expected)
        counts = table_counts(self.target_db)
        self.assertEqual({k: v for k, v in counts.items() if k in source_counts}, source_counts)  # no duplicates

        before = tree_snapshot(self.synthetic.root)
        registry = self.synthetic.registry.read_bytes()
        second = self.resume()
        self.assertEqual(second["status"], "completed", second)
        self.assertTrue(second["noop"])
        self.assertEqual(second["writes"], [])
        self.assertEqual(tree_snapshot(self.synthetic.root), before, "the second resume wrote something")
        self.assertEqual(self.synthetic.registry.read_bytes(), registry)
        self.assertEqual(table_counts(self.target_db), counts)
        return first

    def test_interrupted_backup_resumes_with_a_fresh_verified_run(self) -> None:
        result = self.interrupt_and_resume_twice("backup")
        self.assertTrue(any(path.endswith(LOCK_NAME) for path in result["discarded"]))

    def test_interrupted_staging_resumes_with_a_fresh_verified_run(self) -> None:
        self.interrupt_and_resume_twice("staged")

    def test_switch_interrupted_before_the_retirement_commit_resumes(self) -> None:
        result = self.interrupt_and_resume_twice("pre_commit")
        self.assertIn(str(self.synthetic.ocx_data / SENTINEL_NAME), result["discarded"])

    def test_pointer_switch_interrupted_after_retire_resumes_by_registering(self) -> None:
        result = self.interrupt_and_resume_twice("pointer_switch")
        _, manifest = self.manifest()
        self.assertEqual(manifest["recovery"][0]["interrupted_phase"], "pointer_switch")
        self.assertEqual(result["reconciliation"]["late_rows"], {})
        self.assertEqual(load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)[0], TARGET)

    def test_post_switch_verification_interruption_resumes(self) -> None:
        self.interrupt_and_resume_twice("post_switch_verification")
        _, manifest = self.manifest()
        self.assertEqual(manifest["recovery"][0]["interrupted_phase"], "post_switch_verification")


class LateEventReconciliationTests(RecoveryCase):
    def test_source_events_after_an_early_crash_reach_the_new_profile_once(self) -> None:
        self.seed()
        self.crash("staged")
        self.assertIsNone(marker_of(self.synthetic.ocx_db))  # the fence never committed: the source is live
        conn = sqlite3.connect(self.synthetic.ocx_db)
        insert_task(conn, "late-task", "feature/late-work")
        conn.execute("INSERT INTO task_events (project, task_id, from_state, to_state, source, created_at) "
                     "VALUES ('demo', 'late-task', NULL, 'archived', 'cli', ?)", (NOW,))
        conn.commit()
        conn.close()
        expected = facets(self.synthetic.ocx_db, TARGET)
        result = self.resume()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["late_events"]["late_rows"], {"task_events": 1, "tasks": 1})
        self.assertEqual(facets(self.target_db), expected)  # no lost work
        self.assertEqual(read_ro(self.target_db, "SELECT COUNT(*) FROM task_events WHERE task_id = 'late-task'"), [(1,)])
        self.assertEqual(table_counts(self.target_db)["task_events"], table_counts(self.synthetic.ocx_db)["task_events"])

    def test_late_ambiguous_delivery_keeps_dispatch_paused(self) -> None:
        self.seed()
        self.crash("backup")
        conn = sqlite3.connect(self.synthetic.ocx_db)
        insert_delivery(conn, "evt-late", "ambiguous")
        conn.commit()
        conn.close()
        before = self.stable()
        result = self.resume()
        self.assertEqual(result["status"], "blocked", result)
        self.assertIn("unconfirmed_delivery", [item["kind"] for item in result["blockers"]])
        self.assertEqual(self.stable(), before)  # refused before anything was discarded
        self.assertNotIn(TARGET, self.registered())
        self.assertIsNone(marker_of(self.synthetic.ocx_db))  # the source stays the live store
        write(self.synthetic.ocx_db, "UPDATE planner_delivery_queue SET status = 'pending' WHERE event_id = 'evt-late'")
        self.assertEqual(self.resume()["status"], "completed")

    def test_post_switch_work_is_kept_and_reported(self) -> None:
        self.seed()
        self.crash("post_switch_verification")
        write(self.target_db, "INSERT INTO task_events (project, task_id, from_state, to_state, source, created_at) "
                              "VALUES ('demo', 'fixture-task', 'ready_to_merge', 'merged', 'cli', '2026-12-02T00:00:00Z')")
        write(self.target_db, "UPDATE review_round_authorizations SET revoked_at = ? WHERE auth_id = 'auth-active'",
              ("2026-12-02T00:00:00Z",))  # narrowing an authorization is real work, not a revival
        result = self.resume()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["reconciliation"]["late_rows"], {"task_events": 1})
        self.assertEqual(result["reconciliation"]["changed_rows"], {"review_round_authorizations": 1})
        self.assertEqual(read_ro(self.target_db, "SELECT COUNT(*) FROM task_events WHERE to_state = 'merged'"), [(1,)])
        self.assertTrue(self.resume()["noop"])

    def test_unsafe_post_switch_differences_refuse_completion(self) -> None:
        self.seed()
        self.crash("post_switch_verification")
        cases = (
            ("duplicate_events",
             "INSERT INTO task_events (project, task_id, from_state, to_state, source, reason, created_at) "
             "SELECT project, task_id, from_state, to_state, source, reason, created_at FROM task_events "
             "WHERE event_id = 1", "DELETE FROM task_events WHERE event_id = (SELECT MAX(event_id) FROM task_events)"),
            ("revived_authorization",
             "UPDATE review_round_authorizations SET revoked_at = NULL WHERE auth_id = 'auth-revoked'",
             f"UPDATE review_round_authorizations SET revoked_at = '{NOW}' WHERE auth_id = 'auth-revoked'"),
            ("revived_authorization",
             "INSERT INTO review_round_authorizations SELECT 'auth-replay', decision_id, project, task_id, attempt_id, "
             "scope_kind, extra_rounds, base_cap, actor, reason, expires_at, created_at, NULL "
             "FROM review_round_authorizations WHERE auth_id = 'auth-expired'",
             "DELETE FROM review_round_authorizations WHERE auth_id = 'auth-replay'"),
            ("false_verification_credit", "UPDATE verifications SET passed = 0",
             "UPDATE verifications SET passed = 1"),
            ("lost_work", "DELETE FROM lessons WHERE fingerprint = 'lesson-b'", None),
        )
        for kind, damage, repair in cases:
            with self.subTest(kind=kind, damage=damage):
                write(self.target_db, damage)
                result = self.resume()
                self.assertEqual(result["status"], "blocked", result)
                self.assertIn(kind, [item["kind"] for item in result["blockers"]])
                self.assertEqual(self.manifest()[1]["phase"], "switched")  # no completion credit
                if repair:
                    write(self.target_db, repair)
        self.assertEqual(self.resume()["status"], "blocked")  # the lost lesson cannot be waved through

    def test_writes_into_an_unregistered_target_refuse_registration(self) -> None:
        self.seed()
        self.crash("pointer_switch")
        write(self.target_db, "INSERT INTO verifications (project, task_id, base_sha, head_sha, passed, checks_json, "
                              "created_at, attempt_id, contract_fingerprint) VALUES "
                              "('demo', 'fixture-task', 'a', 'b', 1, '[]', ?, 1, 'fp')", (NOW,))
        before = self.stable()
        result = self.resume()
        self.assertEqual(result["status"], "blocked", result)
        kinds = [item["kind"] for item in result["blockers"]]
        self.assertIn("unexpected_target_writes", kinds)
        self.assertIn("false_verification_credit", kinds)
        self.assertNotIn(TARGET, self.registered())
        self.assertEqual(self.stable(), before)

    def test_a_manifest_without_a_parity_match_gets_no_completion(self) -> None:
        self.seed()
        self.crash("pointer_switch")
        path, manifest = self.manifest()
        manifest["phases"] = [item for item in manifest["phases"] if item["phase"] != "verified"]
        manifest.pop("parity")
        profile_migration._write_manifest(path, manifest)  # a validly sealed but unverified record
        self.assertEqual(verify_restore_manifest(path), [])
        result = self.resume()
        self.assertEqual([item["kind"] for item in result["blockers"]], ["false_verification_credit"])
        self.assertNotIn(TARGET, self.registered())

    def test_tampered_staging_of_an_interrupted_run_is_never_promoted(self) -> None:
        self.seed()
        expected = facets(self.synthetic.ocx_db, TARGET)
        self.crash("staged")
        (staged,) = list(self.staging.glob("*/staged/pitloop.db"))
        write(staged, "DELETE FROM task_events WHERE event_id = 2")
        result = self.resume()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(facets(self.target_db), expected)
        self.assertFalse(staged.exists())


class RollbackTests(RecoveryCase):
    def test_rollback_rehearsal_restores_the_source_and_leaves_siblings_alone(self) -> None:
        self.seed()
        os.chmod(self.synthetic.ocx_db, 0o640)
        sibling_paths, sibling_entry = self.add_sibling()
        sibling_dirs = [self.synthetic.config / "pitloop" / "profiles" / "sibling",
                        self.synthetic.data / "pitloop" / "profiles" / "sibling"]
        siblings = {str(d): tree_snapshot(d) for d in sibling_dirs}
        source = facets(self.synthetic.ocx_db)
        self.migrate()
        self.assertTrue(self.triggers(self.synthetic.ocx_db))

        result = self.rollback()
        self.assertEqual(result["status"], "rolled_back", result)
        self.assertTrue(result["restored_source"])
        default_name, profiles = load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)
        self.assertNotIn(TARGET, profiles)
        self.assertEqual(profiles["sibling"].to_dict(), sibling_entry)
        self.assertEqual(default_name, "sibling")
        self.assertEqual({str(d): tree_snapshot(d) for d in sibling_dirs}, siblings)
        # The source is facet-identical to its backup and to itself before the migration.
        path, manifest = self.manifest()
        backup = Path(next(f["backup_path"] for f in manifest["files"] if f["role"] == "database"))
        self.assertEqual(facets(self.synthetic.ocx_db), source)
        self.assertEqual(facets(self.synthetic.ocx_db), facets(backup))
        self.assertEqual(self.triggers(self.synthetic.ocx_db), [])
        self.assertIsNone(marker_of(self.synthetic.ocx_db))
        with contextlib.closing(sqlite3.connect(self.synthetic.ocx_db)) as conn:
            self.assertEqual(_retirement_residue(conn), [])
        self.assertFalse((self.synthetic.ocx_data / SENTINEL_NAME).exists())
        self.assertEqual(stat.S_IMODE(self.synthetic.ocx_db.stat().st_mode), 0o640)
        self.assertEqual(authorizations(self.synthetic.ocx_db), self.source_auths)  # nothing revived
        # Target files left the profile paths for the run directory; nothing was deleted. The
        # ledger stays at its path, fenced and read-only, so a cached path can never start a new one.
        for key, value in self.synthetic.profile_paths(TARGET).items():
            self.assertEqual(value.exists(), key == "db_path", key)
        self.assertEqual(marker_of(self.target_db)["target_profile"], "ocx")
        self.assertTrue((path.parent / ROLLED_BACK_DIR / "pitloop.db").is_file())
        self.assertEqual(manifest["phase"], "rolled_back")
        self.assertEqual(verify_restore_manifest(path), [])
        self.assertEqual(read_ro(sibling_paths["db_path"], "SELECT COUNT(*) FROM tasks"), [(1,)])

        before = tree_snapshot(self.synthetic.root)
        again = self.rollback()
        self.assertEqual((again["status"], again["noop"], again["writes"]), ("rolled_back", True, []))
        self.assertEqual(tree_snapshot(self.synthetic.root), before)
        self.assertEqual(self.resume()["status"], "blocked")  # nothing to resume after a rollback

        insert_task(conn := sqlite3.connect(self.synthetic.ocx_db), "after-rollback", "feature/after")
        conn.commit()
        conn.close()
        with TaskStateMachine(self.synthetic.ocx_db):  # the old store works again
            pass
        same = self.upgrade(TARGET)  # the fenced ledger keeps its name taken
        self.assertEqual(same["status"], "blocked")
        self.assertIn("rolled_back_target", [item["kind"] for item in same["blockers"]])
        self.migrate("work2")  # and the store can migrate again under a new name

    def test_rollback_of_an_interrupted_switch(self) -> None:
        self.seed()
        source = facets(self.synthetic.ocx_db)
        self.crash("pointer_switch")
        result = self.rollback()
        self.assertEqual(result["status"], "rolled_back", result)
        self.assertEqual(facets(self.synthetic.ocx_db), source)
        self.assertIsNone(marker_of(self.synthetic.ocx_db))
        self.assertNotIn(TARGET, self.registered())
        self.assertNotEqual(stat.S_IMODE(self.synthetic.ocx_db.stat().st_mode) & 0o200, 0)

    def test_a_profile_removed_after_completion_is_not_re_registered(self) -> None:
        self.seed()
        self.migrate()
        from ocx.workspace_profiles import remove_workspace_profile
        remove_workspace_profile(TARGET, profiles_path=self.synthetic.registry, home_dir=self.synthetic.home)
        result = self.resume()
        self.assertEqual([item["kind"] for item in result["blockers"]], ["profile_removed"])
        self.assertNotIn(TARGET, self.registered())
        self.assertEqual(self.rollback()["status"], "rolled_back")
        self.assertIsNone(marker_of(self.synthetic.ocx_db))

    def test_rollback_before_retirement_keeps_the_newer_live_source(self) -> None:
        self.seed()
        self.crash("staged")
        write(self.synthetic.ocx_db, "INSERT INTO task_events (project, task_id, from_state, to_state, source, "
                                     "created_at) VALUES ('demo', 'fixture-task', 'x', 'y', 'cli', ?)", (NOW,))
        live = facets(self.synthetic.ocx_db)
        result = self.rollback()
        self.assertEqual(result["status"], "rolled_back", result)
        self.assertFalse(result["restored_source"])
        self.assertEqual(result["late_events"]["late_rows"], {"task_events": 1})
        self.assertEqual(facets(self.synthetic.ocx_db), live)  # the old backup never overwrote it
        self.assertEqual(self.runs(), [])

    def test_interrupted_rollback_blocks_resume_and_finishes_on_rerun(self) -> None:
        self.seed()
        source = facets(self.synthetic.ocx_db)
        self.migrate()
        self.crash("rollback")
        self.assertNotIn(TARGET, self.registered())
        self.assertEqual(marker_of(self.synthetic.ocx_db)["target_profile"], TARGET)
        self.assertEqual(self.manifest()[1]["phase"], "rollback_started")
        resumed = self.resume()
        self.assertEqual([item["kind"] for item in resumed["blockers"]], ["rollback_in_progress"])
        self.assertNotIn(TARGET, self.registered())  # never re-registered behind the rollback's back
        result = self.rollback()
        self.assertEqual(result["status"], "rolled_back", result)
        self.assertEqual(facets(self.synthetic.ocx_db), source)
        self.assertIsNone(marker_of(self.synthetic.ocx_db))


class NegativeControlTests(RecoveryCase):
    def corrupt_and_assert_refused(self, damage) -> None:
        self.seed()
        self.crash("pointer_switch")
        path, manifest = self.manifest()
        damage(path, manifest)
        before = self.stable()
        for result in (self.resume(), self.rollback()):
            self.assertEqual(result["status"], "blocked", result)
            self.assertEqual([item["kind"] for item in result["blockers"]], ["corrupt_restore_point"])
        self.assertEqual(self.stable(), before)  # no destructive downgrade, no registration
        self.assertEqual(marker_of(self.synthetic.ocx_db)["target_profile"], TARGET)
        self.assertNotIn(TARGET, self.registered())

    def test_flipped_backup_byte_refuses_resume_and_rollback(self) -> None:
        def flip(_path: Path, manifest: dict) -> None:
            backup = Path(next(f["backup_path"] for f in manifest["files"] if f["role"] == "database"))
            mode = stat.S_IMODE(backup.stat().st_mode)
            os.chmod(backup, 0o600)
            data = bytearray(backup.read_bytes())
            data[len(data) // 2] ^= 0xFF
            backup.write_bytes(bytes(data))
            os.chmod(backup, mode)
        self.corrupt_and_assert_refused(flip)

    def test_broken_manifest_digest_refuses_resume_and_rollback(self) -> None:
        def tamper(path: Path, manifest: dict) -> None:
            manifest["integrity"]["digest"] = "0" * 64
            path.write_text(json.dumps(manifest), encoding="utf-8")
        self.corrupt_and_assert_refused(tamper)

    def test_unreadable_manifest_refuses_resume_and_rollback(self) -> None:
        self.corrupt_and_assert_refused(lambda path, _m: path.write_text("{not json", encoding="utf-8"))

    def assert_newer_event_blocks_rollback(self, sql: str, params: tuple = ()) -> None:
        self.seed()
        self.assertEqual(self.upgrade(TARGET)["status"], "completed")
        write(self.target_db, sql, params)
        target_before = facets(self.target_db)
        before = self.stable()
        result = self.rollback()
        self.assertEqual(result["status"], "blocked", result)
        self.assertIn("newer_events", [item["kind"] for item in result["blockers"]])
        self.assertFalse(result["restored_source"])
        self.assertEqual(self.stable(), before)
        self.assertEqual(facets(self.target_db), target_before)  # the newer work is untouched
        self.assertIn(TARGET, self.registered())
        self.assertEqual(marker_of(self.synthetic.ocx_db)["target_profile"], TARGET)

    def test_newer_task_event_blocks_rollback(self) -> None:
        self.assert_newer_event_blocks_rollback(
            "INSERT INTO task_events (project, task_id, from_state, to_state, source, created_at) "
            "VALUES ('demo', 'fixture-task', 'ready_to_merge', 'merged', 'cli', ?)", (NOW,))

    def test_newer_approval_blocks_rollback(self) -> None:
        self.assert_newer_event_blocks_rollback(
            "INSERT INTO waivers (project, task_id, attempt_id, head_sha, actor, reason, accepted_at) "
            "VALUES ('demo', 'fixture-task', 1, 'c', 'planner', 'late approval', ?)", (NOW,))

    def test_newer_delivery_blocks_rollback(self) -> None:
        self.assert_newer_event_blocks_rollback(
            "INSERT INTO planner_delivery_queue (profile, project, event_id, request_id, logical_request_key, "
            "recipient_endpoint, recipient_session, recipient_pane, recipient_generation, task_id, message, "
            "priority, created_at, expires_at, max_attempts, status) VALUES "
            "('work', 'demo', 'evt-new', 'req-new', 'key-new', 'herdr', 's1', 'p1', 1, 'fixture-task', 'm', "
            "'completion', 1.0, 9e9, 3, 'pending')")

    def test_newer_launch_blocks_rollback(self) -> None:
        self.assert_newer_event_blocks_rollback(
            "INSERT INTO launches (line_hash, ts, project, task_id, executor, model) "
            "VALUES ('late-launch', ?, 'demo', 'fixture-task', 'claude', 'm')", (NOW,))

    def test_newer_revocation_blocks_rollback_so_the_grant_cannot_revive(self) -> None:
        self.assert_newer_event_blocks_rollback(
            "UPDATE review_round_authorizations SET revoked_at = ? WHERE auth_id = 'auth-active'", (NOW,))
        self.assertIsNotNone(authorizations(self.target_db)["auth-active"][0])


class RecoveryCliTests(RecoveryCase):
    def run_cli(self, *flags: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["profile", "migrate", "--home", str(self.synthetic.home), *flags], prog="pitloop")
        return code, out.getvalue()

    def test_resume_and_rollback_print_clean_json(self) -> None:
        self.seed()
        self.crash("pointer_switch")
        code, out = self.run_cli("--resume", "--target-profile", TARGET, "--json")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["status"], "completed")
        code, out = self.run_cli("--resume", "--json")  # the target is read from the retired store
        self.assertEqual((code, json.loads(out)["noop"]), (0, True))
        manifest_path, _ = self.manifest()
        code, out = self.run_cli("--rollback", "--manifest", str(manifest_path), "--json")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["status"], "rolled_back")
        code, out = self.run_cli("--rollback", "--target-profile", TARGET)
        self.assertEqual(code, 0)
        self.assertIn("nothing to do", out)

    def test_refusals_exit_nonzero_and_modes_are_exclusive(self) -> None:
        self.seed()
        code, out = self.run_cli("--resume", "--target-profile", TARGET, "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["blockers"][0]["kind"], "nothing_to_resume")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.main(["profile", "migrate", "--home", str(self.synthetic.home), "--resume", "--rollback"], prog="pitloop")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.main(["profile", "migrate", "--home", str(self.synthetic.home), "--apply", "--resume"], prog="pitloop")

    def test_manifest_outside_the_target_staging_is_refused(self) -> None:
        self.seed()
        self.crash("pointer_switch")
        elsewhere = Path(tempfile.mkdtemp(dir=self.synthetic.root)) / "restore-manifest.json"
        code, out = self.run_cli("--rollback", "--target-profile", TARGET, "--manifest", str(elsewhere), "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["blockers"][0]["kind"], "manifest_outside_staging")


class R2RollbackFenceTests(RecoveryCase):
    """R2 blocker 1: after a rollback the former target ledger is retired, never silently writable."""

    def test_open_wal_connection_cannot_write_after_rollback(self) -> None:
        self.seed()
        source = facets(self.synthetic.ocx_db)
        self.migrate()
        client = sqlite3.connect(self.target_db, isolation_level=None)
        self.addCleanup(client.close)
        self.assertEqual(client.execute("PRAGMA journal_mode = WAL").fetchone()[0], "wal")
        client.execute("SELECT COUNT(*) FROM tasks").fetchall()  # open and used, idle at the rollback
        result = self.rollback()
        self.assertEqual(result["status"], "rolled_back", result)
        with self.assertRaises(sqlite3.DatabaseError):
            client.execute("INSERT INTO task_events (project, task_id, from_state, to_state, source, created_at) "
                           "VALUES ('demo', 'fixture-task', 'a', 'b', 'cli', ?)", (NOW,))
        with self.assertRaises(sqlite3.DatabaseError):
            client.execute("UPDATE tasks SET state = 'merged'")
        self.assertEqual(facets(self.synthetic.ocx_db), source)  # the restored source is unaffected

    def test_cached_target_path_cannot_create_a_new_ledger_after_rollback(self) -> None:
        self.seed()
        source = facets(self.synthetic.ocx_db)
        self.migrate()
        cached = Path(str(self.target_db))  # resolved before the rollback
        self.assertEqual(self.rollback()["status"], "rolled_back")
        with self.assertRaisesRegex(sqlite3.OperationalError, "retired"):
            TaskStateMachine(cached)
        conn = sqlite3.connect(cached)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("INSERT INTO task_events (project, task_id, from_state, to_state, source, created_at) "
                             "VALUES ('demo', 'fixture-task', 'a', 'b', 'cli', ?)", (NOW,))
        finally:
            conn.close()
        self.assertEqual(retired_store_profile(cached), "ocx")
        self.assertEqual(facets(self.synthetic.ocx_db), source)


class R2DestinationIsolationTests(RecoveryCase):
    """R2 blocker 2: recovery never follows a link out of the profile layout."""

    def assert_both_refuse(self, kind: str, external: Path) -> None:
        outside = tree_snapshot(external)
        registry = self.synthetic.registry.read_bytes() if self.synthetic.registry.is_file() else None
        for result in (self.resume(), self.rollback()):
            self.assertEqual(result["status"], "blocked", result)
            self.assertIn(kind, [item["kind"] for item in result["blockers"]])
        self.assertEqual(tree_snapshot(external), outside, "an external file was opened, changed or moved")
        self.assertEqual(self.synthetic.registry.read_bytes() if self.synthetic.registry.is_file() else None, registry)
        self.assertEqual(marker_of(self.synthetic.ocx_db)["target_profile"], TARGET)

    def test_symlinked_destination_directory_is_refused(self) -> None:
        self.seed()
        self.crash("pointer_switch")
        data_dir = self.target_db.parent
        external = self.synthetic.root / "external"
        shutil.move(str(data_dir), str(external))
        data_dir.symlink_to(external, target_is_directory=True)
        self.assert_both_refuse("custom_path", external)

    def test_hard_linked_ledger_and_symlinked_sidecar_are_refused(self) -> None:
        self.seed()
        self.crash("pointer_switch")
        external = self.synthetic.root / "external"
        external.mkdir()
        os.link(self.target_db, external / "second-name.db")
        self.assert_both_refuse("custom_path", external)
        (external / "second-name.db").unlink()
        wal = Path(f"{self.target_db}-wal")
        (external / "foreign-wal").write_bytes(b"")
        wal.symlink_to(external / "foreign-wal")
        self.assert_both_refuse("custom_path", external)
        wal.unlink()
        self.assertEqual(self.resume()["status"], "completed")

    def test_resealed_manifest_cannot_point_outside_the_layout(self) -> None:
        self.seed()
        self.crash("pointer_switch")
        path, manifest = self.manifest()
        external = self.synthetic.root / "external"
        external.mkdir()
        manifest["destination"]["db_path"] = str(external / "pitloop.db")
        profile_migration._write_manifest(path, manifest)
        self.assertEqual(verify_restore_manifest(path), [])
        self.assert_both_refuse("manifest_layout", external)
        self.assertFalse((external / "pitloop.db").exists())


class R2InterruptedRollbackTests(RecoveryCase):
    """R2 blocker 3: a rollback cut short after the source was given back finishes cleanly."""

    def test_rollback_interrupted_after_unfence_finishes_without_overwriting(self) -> None:
        self.seed()
        self.migrate()
        self.crash("rollback_after_unfence")
        self.assertIsNone(marker_of(self.synthetic.ocx_db))
        self.assertTrue((self.synthetic.ocx_data / SENTINEL_NAME).is_file())
        self.assertEqual(self.manifest()[1]["phase"], "rollback_started")
        self.assertEqual([b["kind"] for b in self.resume()["blockers"]], ["rollback_in_progress"])
        write(self.synthetic.ocx_db, "INSERT INTO task_events (project, task_id, from_state, to_state, source, "
                                     "created_at) VALUES ('demo', 'fixture-task', 'x', 'y', 'cli', ?)", (NOW,))
        live = facets(self.synthetic.ocx_db)
        result = self.rollback()
        self.assertEqual(result["status"], "rolled_back", result)
        self.assertFalse((self.synthetic.ocx_data / SENTINEL_NAME).exists())
        self.assertIsNone(retired_store_profile(self.synthetic.ocx_db))
        self.assertEqual(facets(self.synthetic.ocx_db), live)  # newer source work kept
        self.assertEqual(self.manifest()[1]["phase"], "rolled_back")
        self.assertNotIn(TARGET, self.registered())
        with TaskStateMachine(self.synthetic.ocx_db):
            pass
        self.assertTrue(self.rollback()["noop"])

    def test_rollback_interrupted_after_sentinel_removal_finishes(self) -> None:
        self.seed()
        self.migrate()
        self.crash("rollback_after_sentinel")
        self.assertFalse((self.synthetic.ocx_data / SENTINEL_NAME).exists())
        self.assertEqual(self.manifest()[1]["phase"], "rollback_started")
        live = facets(self.synthetic.ocx_db)
        result = self.rollback()
        self.assertEqual(result["status"], "rolled_back", result)
        self.assertEqual(facets(self.synthetic.ocx_db), live)
        self.assertEqual(self.manifest()[1]["phase"], "rolled_back")
        before = tree_snapshot(self.synthetic.root)
        self.assertTrue(self.rollback()["noop"])
        self.assertEqual(tree_snapshot(self.synthetic.root), before)


class R2PostSwitchReconciliationTests(RecoveryCase):
    """R2 blockers 4-6: registered (post-switch) recovery."""

    NEW_EVENT = ("INSERT INTO task_events (project, task_id, from_state, to_state, source, reason, created_at) "
                 "VALUES ('demo', 'fixture-task', 'ready_to_merge', 'merged', 'cli', 'late', '2026-12-02T00:00:00Z')")

    def test_two_copies_of_one_new_late_event_are_a_duplicate(self) -> None:
        self.seed()
        self.crash("post_switch_verification")
        write(self.target_db, self.NEW_EVENT)
        write(self.target_db, self.NEW_EVENT)
        result = self.resume()
        self.assertEqual(result["status"], "blocked", result)
        self.assertIn("duplicate_late_event", [item["kind"] for item in result["blockers"]])
        self.assertEqual(self.manifest()[1]["phase"], "switched")
        write(self.target_db, "DELETE FROM task_events WHERE event_id = (SELECT MAX(event_id) FROM task_events)")
        self.assertEqual(self.resume()["status"], "completed")

    def test_migrated_delivery_turned_ambiguous_blocks_completion(self) -> None:
        self.seed()
        self.crash("post_switch_verification")
        write(self.target_db, "UPDATE planner_delivery_queue SET status = 'ambiguous' WHERE event_id = 'evt-pending'")
        result = self.resume()
        self.assertEqual(result["status"], "blocked", result)
        self.assertIn("unconfirmed_delivery", [item["kind"] for item in result["blockers"]])
        self.assertEqual(self.manifest()[1]["phase"], "switched")
        write(self.target_db, "UPDATE planner_delivery_queue SET status = 'acted' WHERE event_id = 'evt-pending'")
        self.assertEqual(self.resume()["status"], "completed")

    def test_contract_change_supersession_is_allowed(self) -> None:
        self.seed()
        self.crash("post_switch_verification")
        with TaskStateMachine(self.target_db) as machine:
            with machine.connection:
                machine.connection.execute("BEGIN IMMEDIATE")
                supersede_task_evidence(machine.connection, "demo", "legacy-task")
        self.assertEqual(read_ro(self.target_db, "SELECT DISTINCT superseded FROM verifications"), [(1,)])
        result = self.resume()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["reconciliation"]["changed_rows"].get("verifications"), 1)

    def test_reactivated_or_rewritten_evidence_is_refused(self) -> None:
        self.seed()
        write(self.synthetic.ocx_db, "UPDATE verifications SET superseded = 1")  # already superseded at migration
        self.crash("post_switch_verification")
        cases = (
            ("false_verification_credit", "UPDATE verifications SET superseded = 0",
             "UPDATE verifications SET superseded = 1"),
            ("false_verification_credit",
             "UPDATE critic_reviews SET superseded = 1, verdict = 'approve_with_notes' WHERE round_num = 1",
             "UPDATE critic_reviews SET superseded = 0, verdict = 'approve' WHERE round_num = 1"),
            ("revived_authorization", "UPDATE waivers SET superseded = 1, reason = 'widened'",
             "UPDATE waivers SET superseded = 0, reason = 'accepted on named checks'"),
        )
        for kind, damage, repair in cases:
            with self.subTest(damage=damage):
                write(self.target_db, damage)
                result = self.resume()
                self.assertEqual(result["status"], "blocked", result)
                self.assertIn(kind, [item["kind"] for item in result["blockers"]])
                write(self.target_db, repair)
        self.assertEqual(self.resume()["status"], "completed")


class R3ExpiryNarrowingTests(RecoveryCase):
    """R3 blocker 1: expiry narrowing follows admission.waiver_is_expired, not string order."""

    def seed_waivers(self) -> None:
        self.seed()
        conn = sqlite3.connect(self.synthetic.ocx_db)
        for waiver_id, expires in ((100, "2026-01-01T00:00:00Z"), (101, "2026-12-17T01:00:00Z")):
            conn.execute(
                "INSERT INTO waivers (waiver_id, project, task_id, attempt_id, head_sha, actor, reason, accepted_at, "
                "expires_at) VALUES (?, 'demo', 'fixture-task', 1, 'c', 'planner', 'bounded', ?, ?)",
                (waiver_id, NOW, expires))
        conn.commit()
        conn.close()
        self.crash("post_switch_verification")

    def assert_refused(self, sql: str, params: tuple, repair: str, repair_params: tuple) -> None:
        write(self.target_db, sql, params)
        result = self.resume()
        self.assertEqual(result["status"], "blocked", result)
        self.assertIn("revived_authorization", [item["kind"] for item in result["blockers"]])
        self.assertEqual(self.manifest()[1]["phase"], "switched")
        write(self.target_db, repair, repair_params)

    def test_clearing_an_expiry_is_never_narrowing(self) -> None:
        self.seed_waivers()
        restore = "UPDATE waivers SET expires_at = ? WHERE waiver_id = 100"
        for cleared in ("", "   ", None, "not a time"):
            with self.subTest(expires_at=cleared):
                self.assert_refused("UPDATE waivers SET expires_at = ? WHERE waiver_id = 100", (cleared,),
                                    restore, ("2026-01-01T00:00:00Z",))
        self.assertEqual(self.resume()["status"], "completed")

    def test_a_later_instant_with_an_earlier_looking_offset_is_refused(self) -> None:
        self.seed_waivers()
        later = "2026-12-17T00:30:00-05:00"  # 05:30Z: sorts before the baseline string, yet later
        self.assertLess(later, "2026-12-17T01:00:00Z")
        self.assert_refused("UPDATE waivers SET expires_at = ? WHERE waiver_id = 101", (later,),
                            "UPDATE waivers SET expires_at = ? WHERE waiver_id = 101", ("2026-12-17T01:00:00Z",))
        self.assertEqual(self.resume()["status"], "completed")

    def test_a_genuinely_earlier_instant_is_narrowing(self) -> None:
        self.seed_waivers()
        earlier = "2026-12-16T19:00:00-05:00"  # 2026-12-17T00:00Z, an hour before the baseline
        write(self.target_db, "UPDATE waivers SET expires_at = ? WHERE waiver_id = 101", (earlier,))
        write(self.target_db, "UPDATE review_round_authorizations SET expires_at = '2098-12-31T19:00:00-05:00' "
                              "WHERE auth_id = 'auth-active'")  # 2099-01-01T00:00Z: the same instant
        result = self.resume()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["reconciliation"]["narrowed_rows"],
                         {"waivers": 1, "review_round_authorizations": 1})


class R3BusyTargetRollbackTests(RecoveryCase):
    """R3 blocker 2: a reader that blocks the fence COMMIT leaves the target intact and usable."""

    def test_active_reader_on_a_delete_journal_target_blocks_cleanly_then_rollback_succeeds(self) -> None:
        self.seed()
        source = facets(self.synthetic.ocx_db)
        self.migrate()
        self.assertEqual(read_ro(self.target_db, "PRAGMA journal_mode"), [("delete",)])
        manifest_before = self.manifest()[0].read_bytes()
        reader = sqlite3.connect(self.target_db, isolation_level=None)
        self.addCleanup(reader.close)
        reader.execute("BEGIN DEFERRED")
        reader.execute("SELECT COUNT(*) FROM tasks").fetchall()  # holds a shared lock
        with mock.patch.object(profile_migration, "TARGET_LOCK_TIMEOUT_SEC", 0.2):
            result = self.rollback()
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual([item["kind"] for item in result["blockers"]], ["target_in_use"])
        self.assertFalse(self.target_db.with_name(SENTINEL_NAME).exists())
        self.assertEqual(self.manifest()[0].read_bytes(), manifest_before)  # still completed
        self.assertEqual(self.manifest()[1]["phase"], "completed")
        self.assertIsNone(marker_of(self.target_db))
        self.assertEqual(self.triggers(self.target_db), [])
        self.assertIn(TARGET, self.registered())
        reader.execute("ROLLBACK")
        write(self.target_db, "UPDATE tasks SET updated_at = updated_at")  # the target still takes writes
        self.assertTrue(self.resume()["noop"])
        result = self.rollback()
        self.assertEqual(result["status"], "rolled_back", result)
        self.assertEqual(marker_of(self.target_db)["target_profile"], "ocx")
        self.assertTrue(self.target_db.with_name(SENTINEL_NAME).is_file())
        self.assertEqual(facets(self.synthetic.ocx_db), source)

    def test_crash_after_the_target_fence_commits_is_finished_by_rollback(self) -> None:
        self.seed()
        source = facets(self.synthetic.ocx_db)
        self.migrate()
        self.crash("rollback_after_target_fence")
        self.assertEqual(marker_of(self.target_db)["target_profile"], "ocx")  # fenced, nothing else yet
        self.assertEqual(self.manifest()[1]["phase"], "completed")
        resumed = self.resume()
        self.assertEqual([item["kind"] for item in resumed["blockers"]], ["rollback_in_progress"])
        result = self.rollback()
        self.assertEqual(result["status"], "rolled_back", result)
        self.assertTrue(self.target_db.with_name(SENTINEL_NAME).is_file())
        self.assertEqual(facets(self.synthetic.ocx_db), source)
        self.assertNotIn(TARGET, self.registered())


class NoteAResumedSwitchKeepsPreviousDefaultTests(RecoveryCase):
    """Audit note A: resuming a registered but unrecorded switch keeps the earlier default for a rollback."""

    def test_rollback_after_resuming_a_registered_switch_restores_the_earlier_default(self) -> None:
        self.seed()
        self.synthetic.add_profile("sibling", populated=True, default=True)
        source = facets(self.synthetic.ocx_db)
        self.crash("registered", make_default=True)
        default_name, profiles = load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)
        self.assertEqual(default_name, TARGET)  # the crashed run made the new profile the default
        self.assertIn("sibling", profiles)
        self.assertEqual(self.manifest()[1]["phase"], "verified")
        result = self.resume()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["interrupted_phase"], "post_switch_verification")
        self.assertEqual(self.manifest()[1]["switch"]["previous_default"], "sibling")
        rolled = self.rollback()
        self.assertEqual(rolled["status"], "rolled_back", rolled)
        default_name, profiles = load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)
        self.assertNotIn(TARGET, profiles)
        self.assertEqual(default_name, "sibling")  # the earlier default comes back, not "no default"
        self.assertEqual(facets(self.synthetic.ocx_db), source)


class NoteBFinishRollbackRegistryTests(RecoveryCase):
    """Audit note B: finishing a rollback acts on the registry entry read under registry_lock."""

    def test_entry_registered_again_before_the_lock_is_still_removed(self) -> None:
        self.seed()
        self.migrate()
        self.crash("rollback_after_unfence")
        self.assertNotIn(TARGET, self.registered())  # the pre-lock read sees no entry
        destination = self.synthetic.profile_paths(TARGET)
        real_lock = profile_migration.registry_lock

        @contextlib.contextmanager
        def racing_lock(path, **kwargs):
            # Another process registers the migrated profile again after the pre-lock read.
            if TARGET not in self.registered():
                register_migrated_profile(TARGET, paths=destination, profiles_path=self.synthetic.registry)
            with real_lock(path, **kwargs):
                yield

        with mock.patch.object(profile_migration, "registry_lock", racing_lock):
            result = self.rollback()
        self.assertEqual(result["status"], "rolled_back", result)
        self.assertTrue(result["finished_interrupted_rollback"])
        self.assertIn(str(self.synthetic.registry), result["writes"])
        self.assertNotIn(TARGET, self.registered())  # no profile left pointing at the fenced ledger
        self.assertEqual(self.manifest()[1]["phase"], "rolled_back")


class NoteCBlankAuthorizationExpiryTests(RecoveryCase):
    """Codex #236 note: a blank review-authorization expiry is expired (governance), not unbounded."""

    def test_a_future_expiry_on_a_blank_authorization_expiry_is_a_revival(self) -> None:
        self.seed()
        conn = sqlite3.connect(self.synthetic.ocx_db)
        insert_authorization(conn, "auth-blank", expires_at="")
        insert_authorization(conn, "auth-space", expires_at="   ")
        conn.commit()
        conn.close()
        self.crash("post_switch_verification")
        for auth_id, blank in (("auth-blank", ""), ("auth-space", "   ")):
            with self.subTest(auth_id=auth_id):
                write(self.target_db, "UPDATE review_round_authorizations SET expires_at = '2099-06-01T00:00:00Z' "
                                      "WHERE auth_id = ?", (auth_id,))
                result = self.resume()
                self.assertEqual(result["status"], "blocked", result)
                revived = [item for item in result["blockers"] if item["kind"] == "revived_authorization"]
                self.assertTrue(revived, result)
                self.assertEqual(self.manifest()[1]["phase"], "switched")
                write(self.target_db, "UPDATE review_round_authorizations SET expires_at = ? WHERE auth_id = ?",
                      (blank, auth_id))
        self.assertEqual(self.resume()["status"], "completed")


class R1DirectRollbackPreviousDefaultTests(RecoveryCase):
    """Codex #238 blocker 1: both rollback paths use the default a crashed switch recorded."""

    def crash_after_registration(self) -> dict:
        self.seed()
        self.synthetic.add_profile("sibling", populated=True, default=True)
        source = facets(self.synthetic.ocx_db)
        self.crash("registered", make_default=True)
        default_name, _ = load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)
        self.assertEqual(default_name, TARGET)
        manifest = self.manifest()[1]
        self.assertEqual(manifest["phase"], "verified")
        self.assertNotIn("switch", manifest)  # only the pre-write record exists
        return source

    def assert_sibling_default_again(self) -> None:
        default_name, profiles = load_workspace_profiles(self.synthetic.registry, home_dir=self.synthetic.home)
        self.assertNotIn(TARGET, profiles)
        self.assertEqual(default_name, "sibling")

    def test_direct_rollback_after_registration_restores_the_earlier_default(self) -> None:
        source = self.crash_after_registration()
        result = self.rollback()
        self.assertEqual(result["status"], "rolled_back", result)
        self.assert_sibling_default_again()
        self.assertEqual(facets(self.synthetic.ocx_db), source)

    def test_finished_rollback_after_registration_restores_the_earlier_default(self) -> None:
        self.crash_after_registration()
        self.crash("rollback_after_unfence")
        self.assert_sibling_default_again()
        destination = self.synthetic.profile_paths(TARGET)
        real_lock = profile_migration.registry_lock

        @contextlib.contextmanager
        def racing_lock(path, **kwargs):
            # Re-registered as the default after the pre-lock read: the finish must give sibling back.
            if TARGET not in self.registered():
                register_migrated_profile(TARGET, paths=destination, profiles_path=self.synthetic.registry,
                                          make_default=True)
            with real_lock(path, **kwargs):
                yield

        with mock.patch.object(profile_migration, "registry_lock", racing_lock):
            result = self.rollback()
        self.assertEqual(result["status"], "rolled_back", result)
        self.assertTrue(result["finished_interrupted_rollback"])
        self.assert_sibling_default_again()


if __name__ == "__main__":
    unittest.main()
