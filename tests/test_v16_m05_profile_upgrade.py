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
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from ocx import cli
from ocx.profile_migration import (
    MIGRATION_PHASES,
    SENTINEL_NAME,
    _FACETS,
    _facet_values,
    upgrade_profile,
    verify_restore_manifest,
)
from ocx.workspace_profiles import load_workspace_profiles, resolve_workspace_profile
from tests.test_v16_m04_migration_preview import (
    LEGACY_BRANCH,
    SyntheticHomeCase,
    insert_claim,
    insert_delivery,
    insert_task,
    tree_snapshot,
)


def ticking_clock():
    moment = [datetime(2026, 12, 1, tzinfo=timezone.utc)]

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
        writer = self.synthetic.open_wal_writer()
        self.addCleanup(writer.close)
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

        # Split brain: the old store (even this already-open writer) rejects writes; the new one accepts.
        with self.assertRaises(sqlite3.DatabaseError) as caught:
            insert_task(writer, "late-write", "feature/late")
        self.assertIn("fenced", str(caught.exception))
        writer.rollback()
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
        source_facets = self._facets(self.synthetic.ocx_db)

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
        self.assertEqual(tree_snapshot(self.synthetic.config) | {"data:" + k: v for k, v in tree_snapshot(self.synthetic.cache).items()}, before)

    @staticmethod
    def _facets(path: Path) -> dict:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return _facet_values(conn)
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
