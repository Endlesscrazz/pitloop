"""v1.6 M04: read-only profile migration preview on synthetic homes.

Every test builds a fresh home under tempfile.TemporaryDirectory(); nothing reads or writes the real
user profile. The preview must leave every byte, mtime and database in the home unchanged.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ocx import cli
from ocx.profile_migration import preview_profile_migration, render_preview_text, upgrade_profile
from ocx.schema import SQLITE_DDL

NOW = "2026-12-01T00:00:00Z"
# Neutral fixture branch for new work; the legacy record keeps its recorded name verbatim.
LEGACY_BRANCH = "ocx/legacy-task"
FIXTURE_BRANCH = "feature/neutral-fixture"


def tree_snapshot(root: Path) -> dict[str, tuple]:
    """Path -> (kind, sha256 or link target, size, mtime_ns, mode) for every entry under root."""
    snapshot: dict[str, tuple] = {}
    if not root.exists():
        return snapshot
    for path in sorted([root, *root.rglob("*")]):
        info = path.lstat()
        key = str(path.relative_to(root))
        if path.is_symlink():
            snapshot[key] = ("link", os.readlink(path), 0, info.st_mtime_ns, info.st_mode)
        elif path.is_dir():
            snapshot[key] = ("dir", "", 0, info.st_mtime_ns, info.st_mode)
        else:
            snapshot[key] = ("file", hashlib.sha256(path.read_bytes()).hexdigest(), info.st_size, info.st_mtime_ns, info.st_mode)
    return snapshot


def insert_task(conn: sqlite3.Connection, task_id: str, branch: str, *, state: str = "archived",
                attempt: int = 1, review_rounds: int = 0, project: str = "demo", worktree: str | None = None) -> None:
    conn.execute(
        "INSERT INTO tasks (project, task_id, repo_root, branch, base_ref, base_sha, worktree, goal, state, "
        "review_rounds, created_at, updated_at, attempt_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (project, task_id, "/repo/demo", branch, "main", "a" * 40, worktree, f"goal {task_id}", state,
         review_rounds, NOW, NOW, attempt),
    )


def insert_delivery(conn: sqlite3.Connection, event_id: str, status: str, *, task_id: str = "legacy-task",
                    profile: str = "") -> None:
    conn.execute(
        "INSERT INTO planner_delivery_queue (profile, project, event_id, request_id, logical_request_key, "
        "recipient_endpoint, recipient_session, recipient_pane, recipient_generation, task_id, message, priority, "
        "created_at, expires_at, max_attempts, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (profile, "demo", event_id, f"req-{event_id}", f"key-{event_id}", "herdr", "s1", "p1", 1, task_id,
         f"message {event_id}", "completion", 1.0, 9e9, 3, status),
    )


def insert_claim(conn: sqlite3.Connection, launch_id: str, status: str, outcome: str | None,
                 *, task_id: str = "legacy-task", attempt: int = 2) -> None:
    conn.execute(
        "INSERT INTO launch_claims (launch_id, project, task_id, attempt_id, contract_fingerprint, role, executor, "
        "policy_version, expires_at, claim_status, outcome, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (launch_id, "demo", task_id, attempt, "fp-legacy", "worker", "claude", "v1", "2099-01-01T00:00:00Z",
         status, outcome, NOW),
    )


def seed_ledger(conn: sqlite3.Connection, root: Path) -> None:
    """A realistic settled v2 ledger: tasks, attempts, events, reviews, approvals, lessons, requests."""
    insert_task(conn, "legacy-task", LEGACY_BRANCH, attempt=2, review_rounds=2, worktree=str(root / "wt" / "legacy-task"))
    insert_task(conn, "fixture-task", FIXTURE_BRANCH, state="ready_to_merge")
    for index, (before, after) in enumerate((("queued", "running"), ("running", "verifying"), ("verifying", "archived"))):
        conn.execute(
            "INSERT INTO task_events (project, task_id, from_state, to_state, source, reason, created_at) VALUES (?,?,?,?,?,?,?)",
            ("demo", "legacy-task", before, after, "cli", f"step {index}", NOW),
        )
    for round_num in (1, 2):
        conn.execute(
            "INSERT INTO critic_reviews (project, task_id, round_num, reviewer, model, base_sha, head_sha, verdict, "
            "summary, created_at, attempt_id, contract_fingerprint) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("demo", "legacy-task", round_num, "codex", "m", "a" * 40, f"{round_num}" * 40, "approve", "ok", NOW, 2, "fp-legacy"),
        )
    conn.execute(
        "INSERT INTO verifications (project, task_id, base_sha, head_sha, passed, checks_json, created_at, attempt_id, "
        "contract_fingerprint) VALUES (?,?,?,?,?,?,?,?,?)",
        ("demo", "legacy-task", "a" * 40, "2" * 40, 1, "[]", NOW, 2, "fp-legacy"),
    )
    conn.execute(
        "INSERT INTO waivers (project, task_id, attempt_id, head_sha, contract_fingerprint, tier, actor, reason, accepted_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("demo", "legacy-task", 2, "2" * 40, "fp-legacy", 3, "planner", "accepted on named checks", NOW),
    )
    for fingerprint, revision in (("lesson-a", 3), ("lesson-b", 1)):
        conn.execute(
            "INSERT INTO lessons (category, fingerprint, summary, revision, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            ("scope", fingerprint, f"summary {fingerprint}", revision, NOW, NOW),
        )
    conn.execute(
        "INSERT INTO task_lessons (project, task_id, attempt_id, lesson_revision, lesson_id, injected_at) VALUES (?,?,?,?,?,?)",
        ("demo", "legacy-task", 2, 3, 1, NOW),
    )
    insert_claim(conn, "launch-settled", "confirmed", "completed")
    insert_delivery(conn, "evt-pending", "pending")


class SyntheticHome:
    """A throwaway home with XDG-style config, data and cache roots."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.home = root / "home"
        self.config = self.home / ".config"
        self.data = self.home / ".local" / "share"
        self.cache = self.home / ".cache"
        self.ocx_config = self.config / "ocx"
        self.ocx_data = self.data / "ocx"
        self.ocx_cache = self.cache / "ocx"
        self.registry = self.config / "pitloop" / "profiles.toml"
        self.home.mkdir(parents=True)

    @property
    def ocx_db(self) -> Path:
        return self.ocx_data / "ocx.db"

    def ocx_files(self) -> None:
        self.ocx_config.mkdir(parents=True, exist_ok=True)
        self.ocx_data.mkdir(parents=True, exist_ok=True)
        self.ocx_cache.mkdir(parents=True, exist_ok=True)
        (self.ocx_config / "config.json").write_text(json.dumps({"hooks": {"enabled": True}}) + "\n", encoding="utf-8")
        (self.ocx_config / "models.toml").write_text("# synthetic models\n", encoding="utf-8")
        (self.ocx_data / "state.json").write_text('{"tasks": []}\n', encoding="utf-8")
        (self.ocx_data / "diagnostics.jsonl").write_text('{"event": "x"}\n', encoding="utf-8")
        (self.ocx_cache / "active-override.json").write_text('{"executor": "codex"}\n', encoding="utf-8")

    def ocx_v1(self) -> None:
        self.ocx_files()
        conn = sqlite3.connect(self.ocx_db)
        conn.execute("CREATE TABLE launches (line_hash TEXT PRIMARY KEY, ts TEXT, project TEXT, task_id TEXT)")
        conn.execute("INSERT INTO launches VALUES ('h1', ?, 'demo', 'v1-task')", (NOW,))
        conn.commit()
        conn.close()

    def ocx_v2(self, *, seed: bool = True) -> None:
        self.ocx_files()
        conn = sqlite3.connect(self.ocx_db)
        conn.executescript(SQLITE_DDL)
        if seed:
            seed_ledger(conn, self.root)
        conn.commit()
        conn.close()

    def open_wal_writer(self) -> sqlite3.Connection:
        """Leave committed rows only in ocx.db-wal by holding a writer open with autocheckpoint off."""
        conn = sqlite3.connect(self.ocx_db)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        insert_task(conn, "wal-only-task", "feature/wal-only", attempt=1)
        conn.execute(
            "INSERT INTO task_events (project, task_id, from_state, to_state, source, created_at) VALUES (?,?,?,?,?,?)",
            ("demo", "wal-only-task", None, "archived", "cli", NOW),
        )
        conn.commit()
        return conn

    def ocx_v2_pre_admission(self) -> None:
        """A supported v2 ledger from before the admission columns (ensure_admission_schema adds them)."""
        self.ocx_files()
        conn = sqlite3.connect(self.ocx_db)
        conn.executescript(SQLITE_DDL)
        for table in ("waivers", "review_round_authorizations", "launch_claims", "launch_claim_events",
                      "task_runtime_bindings"):
            conn.execute(f"DROP TABLE {table}")
        for table, column in (("tasks", "attempt_id"), ("verifications", "attempt_id"),
                              ("verifications", "contract_fingerprint"), ("critic_reviews", "attempt_id"),
                              ("critic_reviews", "contract_fingerprint")):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        for task_id, branch in (("legacy-task", LEGACY_BRANCH), ("fixture-task", FIXTURE_BRANCH)):
            conn.execute(
                "INSERT INTO tasks (project, task_id, repo_root, branch, base_ref, goal, state, review_rounds, "
                "created_at, updated_at) VALUES ('demo', ?, '/repo/demo', ?, 'main', 'g', 'archived', 1, ?, ?)",
                (task_id, branch, NOW, NOW))
        conn.execute("INSERT INTO task_events (project, task_id, from_state, to_state, source, created_at) "
                     "VALUES ('demo', 'legacy-task', 'running', 'archived', 'cli', ?)", (NOW,))
        conn.execute("INSERT INTO critic_reviews (project, task_id, round_num, reviewer, model, base_sha, head_sha, "
                     "verdict, summary, created_at) VALUES ('demo', 'legacy-task', 1, 'codex', 'm', 'a', 'b', "
                     "'approve', 'ok', ?)", (NOW,))
        conn.commit()
        conn.close()

    def install_harness_hooks(self) -> dict[str, Path]:
        """Hook files in the exact format of the real installer, written into this synthetic home only."""
        from ocx.harness_hooks import install_harness_hooks

        install_harness_hooks(home_dir=self.home, harnesses=["claude", "agy", "codex"], apply=True)
        files = {"claude": self.home / ".claude" / "settings.json", "codex": self.home / ".codex" / "hooks.json",
                 "agy": self.home / ".gemini" / "config" / "hooks.json"}
        # A user hook that runs a Pitloop script, and an unrelated one that must not be reported.
        script = self.home / ".claude" / "hooks" / "pitloop-shunt.sh"
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/sh\npitloop shunt-guard\n", encoding="utf-8")
        settings = json.loads(files["claude"].read_text(encoding="utf-8"))
        outside = self.root / "outside-home" / "pitloop-outside.sh"  # exists, but outside this home
        outside.parent.mkdir()
        outside.write_text("#!/bin/sh\n", encoding="utf-8")
        settings["hooks"]["PreToolUse"] = [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "$HOME/.claude/hooks/pitloop-shunt.sh"},
            {"type": "command", "command": f"{outside} --check"},
            {"type": "command", "command": "~/../outside-home/pitloop-outside.sh"},
            {"type": "command", "command": "echo unrelated"},
        ]}]
        files["claude"].write_text(json.dumps(settings, indent=2), encoding="utf-8")
        return {**files, "script": script, "outside": outside}

    def leave_wal_frames(self) -> None:
        """Leave uncheckpointed committed rows on disk with no open connection, as after a crash."""
        writer = self.open_wal_writer()
        saved = self.root / "wal-image"
        saved.mkdir()
        for name in ("ocx.db", "ocx.db-wal"):
            shutil.copy2(self.ocx_data / name, saved / name)
        writer.close()
        for name in ("ocx.db", "ocx.db-wal"):
            shutil.copy2(saved / name, self.ocx_data / name)
        Path(f"{self.ocx_db}-shm").unlink(missing_ok=True)
        shutil.rmtree(saved)

    def profile_paths(self, name: str) -> dict[str, Path]:
        return {
            "config_path": self.config / "pitloop" / "profiles" / name / "config.json",
            "models_path": self.config / "pitloop" / "profiles" / name / "models.toml",
            "db_path": self.data / "pitloop" / "profiles" / name / "pitloop.db",
            "state_path": self.data / "pitloop" / "profiles" / name / "state.json",
            "diagnostics_path": self.data / "pitloop" / "profiles" / name / "diagnostics.jsonl",
            "override_path": self.cache / "pitloop" / "profiles" / name / "active-override.json",
        }

    def add_profile(self, name: str, *, populated: bool, default: bool = False,
                    custom: dict[str, Path] | None = None) -> dict[str, Path]:
        paths = {**self.profile_paths(name), **(custom or {})}
        paths["config_path"].parent.mkdir(parents=True, exist_ok=True)
        paths["config_path"].write_text('{"review": {}}\n', encoding="utf-8")
        paths["models_path"].write_text(f"# models for {name}\n", encoding="utf-8")
        paths["db_path"].parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(paths["db_path"])
        conn.executescript(SQLITE_DDL)
        if populated:
            insert_task(conn, f"{name}-task", f"feature/{name}-work")
        conn.commit()
        conn.close()
        text = self.registry.read_text(encoding="utf-8") if self.registry.is_file() else ""
        if default:
            text = f'default_profile = "{name}"\n' + text
        text += f"\n[profiles.{name}]\nmatch_paths = []\n" + "".join(
            f'{key} = "{value}"\n' for key, value in paths.items()
        )
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        self.registry.write_text(text, encoding="utf-8")
        return paths


class SyntheticHomeCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="pitloop-m04-")
        self.addCleanup(temp.cleanup)
        self.synthetic = SyntheticHome(Path(temp.name).resolve())
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.synthetic.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("PITLOOP_PROFILES_PATH", "PITLOOP_PROFILE"):
            os.environ.pop(name, None)

    def preview(self, **kwargs):
        return preview_profile_migration(home_dir=self.synthetic.home, **kwargs)

    def assert_read_only(self, **kwargs) -> dict:
        before = tree_snapshot(self.synthetic.root)
        report = self.preview(**kwargs)
        render_preview_text(report)
        self.assertEqual(tree_snapshot(self.synthetic.root), before, "preview wrote to the synthetic home")
        return report


class PreviewHomesTests(SyntheticHomeCase):
    def test_ocx_v1_home(self) -> None:
        self.synthetic.ocx_v1()
        report = self.assert_read_only()
        self.assertTrue(report["read_only"])
        source = next(s for s in report["sources"] if s["id"] == "ocx")
        self.assertEqual(source["generation"], "v1")
        self.assertTrue(source["populated"])
        self.assertEqual(source["database"]["row_counts"]["launches"], 1)
        categories = {item["category"] for item in source["files"]}
        self.assertTrue({"config", "models", "database", "state", "metrics", "local_override"} <= categories)
        self.assertEqual(report["blockers"], [])
        self.assertTrue(report["ready"])
        self.assertEqual(report["destinations"][0]["profile"], "default")
        actions = [item["action"] for item in report["owned_changes"]]
        self.assertEqual(actions[:5], ["fence", "backup", "stage", "map_profile_keys", "place"])
        self.assertIn("register_profile", actions)

    def test_ocx_v2_home_with_wal_frames(self) -> None:
        self.synthetic.ocx_v2()
        writer = self.synthetic.open_wal_writer()
        self.addCleanup(writer.close)
        self.assertGreater(Path(f"{self.synthetic.ocx_db}-wal").stat().st_size, 0)
        report = self.assert_read_only(target_profile="work")
        source = next(s for s in report["sources"] if s["id"] == "ocx")
        self.assertEqual(source["generation"], "v2")
        database = source["database"]
        self.assertEqual(database["row_counts"]["tasks"], 3)  # the WAL-only task is visible
        self.assertEqual(database["pending_deliveries"], 1)
        self.assertEqual(database["lesson_history"], {"lessons": 2, "task_lessons": 1})
        self.assertEqual([w["branch"] for w in database["worktrees"]], [LEGACY_BRANCH])
        self.assertIn("database_wal", {item["category"] for item in source["files"]})
        self.assertEqual(report["destinations"][0]["paths"]["db_path"],
                         str(self.synthetic.profile_paths("work")["db_path"]))
        self.assertTrue(report["ready"], report["blockers"])

    def test_existing_pitloop_profile_home(self) -> None:
        self.synthetic.add_profile("work", populated=True, default=True)
        report = self.assert_read_only()
        profile = next(s for s in report["sources"] if s["id"] == "profile:work")
        self.assertTrue(profile["registered"])
        self.assertTrue(profile["is_default"])
        self.assertTrue(profile["populated"])
        self.assertIsNone(report["selected_source"])
        self.assertEqual(report["owned_changes"], [])
        self.assertEqual([b["kind"] for b in report["blockers"]], ["no_legacy_store"])
        explicit = self.assert_read_only(source="work")
        self.assertEqual([b["kind"] for b in explicit["blockers"]], ["source_already_pitloop_profile"])

    def test_mixed_home(self) -> None:
        self.synthetic.ocx_v2()
        self.synthetic.add_profile("work", populated=True, default=True)
        self.synthetic.add_profile("demo-session", populated=False)
        (self.synthetic.config / "pitloop" / "models.toml").write_text("# legacy fallback\n", encoding="utf-8")
        report = self.assert_read_only(target_profile="migrated")
        ids = [s["id"] for s in report["sources"]]
        self.assertEqual(ids, ["ocx", "pitloop-shared", "profile:demo-session", "profile:work"])
        shared = next(s for s in report["sources"] if s["id"] == "pitloop-shared")
        self.assertEqual({f["category"] for f in shared["files"]}, {"profiles_registry", "models"})
        self.assertEqual(report["selected_source"], "ocx")
        self.assertFalse(report["destinations"][0]["becomes_default"])
        self.assertTrue(report["ready"], report["blockers"])
        self.assertEqual(report["conflicts"], [])


class OlderSchemaAndHarnessHookTests(SyntheticHomeCase):
    """R4 B2 and B4 in the read-only preview."""

    def test_pre_admission_v2_ledger_is_readable_and_ready(self) -> None:
        self.synthetic.ocx_v2_pre_admission()
        report = self.assert_read_only()
        source = next(s for s in report["sources"] if s["id"] == "ocx")
        self.assertNotIn("error", source["database"])
        self.assertEqual((source["generation"], source["populated"]), ("v2", True))
        self.assertEqual(source["database"]["row_counts"]["tasks"], 2)
        self.assertTrue(report["ready"], report["blockers"])

    def test_pre_admission_live_worker_is_still_found(self) -> None:
        self.synthetic.ocx_v2_pre_admission()
        conn = sqlite3.connect(self.synthetic.ocx_db)
        conn.execute("UPDATE tasks SET state = 'running' WHERE task_id = 'fixture-task'")
        conn.commit()
        conn.close()
        report = self.assert_read_only()
        self.assertEqual([(b["kind"], b["attempt_id"]) for b in report["blockers"]], [("live_worker", 1)])

    def test_external_harness_hooks_are_reported_and_untouched(self) -> None:
        self.synthetic.ocx_v2()
        files = self.synthetic.install_harness_hooks()
        report = self.assert_read_only()  # byte-for-byte: the harness files are only read
        hooks = [item for item in report["unmanaged_items"] if item.get("source", "").startswith("harness:")]
        by_harness: dict[str, list[dict]] = {}
        for item in hooks:
            by_harness.setdefault(item["harness"], []).append(item)
        self.assertEqual(sorted(by_harness), ["agy", "claude", "codex"])
        for harness, path in (("claude", files["claude"]), ("codex", files["codex"]), ("agy", files["agy"])):
            registrations = [i for i in by_harness[harness] if i["kind"] == "hook"]
            self.assertTrue(registrations, harness)
            for item in registrations:
                self.assertEqual(item["path"], str(path))
                self.assertTrue(item["decision_required"])
                self.assertRegex(item["command"], "pitloop")
        events = {(i["harness"], i["event"]) for i in hooks if i["kind"] == "hook"}
        self.assertTrue({("claude", "Stop"), ("codex", "SessionStart"), ("agy", "PreInvocation"),
                         ("claude", "PreToolUse")} <= events, events)
        self.assertNotIn("echo unrelated", json.dumps(hooks))
        scripts = [i for i in hooks if i["kind"] == "hook_script"]
        self.assertEqual([i["path"] for i in scripts], [str(files["script"])])  # never one outside the home
        self.assertIn(f"{files['outside']} --check", [i.get("command") for i in hooks])
        self.assertNotIn(str(files["claude"]), json.dumps(report["owned_changes"]))


class PreviewNegativeControlTests(SyntheticHomeCase):
    def test_two_populated_ledgers_are_reported_not_resolved(self) -> None:
        self.synthetic.ocx_v2()
        target = self.synthetic.add_profile("default", populated=True)
        report = self.assert_read_only()
        conflict = next(c for c in report["conflicts"] if c["kind"] == "two_populated_ledgers")
        self.assertEqual(conflict["ledgers"], [str(self.synthetic.ocx_db), str(target["db_path"])])
        self.assertTrue(conflict["blocks_apply"])
        self.assertIn("two_populated_ledgers", [b["kind"] for b in report["blockers"]])
        self.assertFalse(report["ready"])
        self.assertNotIn("register_profile", [c["action"] for c in report["owned_changes"] if c.get("profile") != "default"])
        self.assertTrue(self.synthetic.ocx_db.is_file())
        self.assertTrue(target["db_path"].is_file())

    def test_unmanaged_script_and_hook_are_left_for_the_user(self) -> None:
        self.synthetic.ocx_v2()
        hook = self.synthetic.ocx_config / "hooks" / "pre-run.sh"
        hook.parent.mkdir()
        hook.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        script = self.synthetic.ocx_data / "my-integration.py"
        script.write_text("print('x')\n", encoding="utf-8")
        report = self.assert_read_only()
        unmanaged = {item["path"]: item for item in report["unmanaged_items"]}
        self.assertEqual(unmanaged[str(hook)]["kind"], "hook")
        self.assertEqual(unmanaged[str(script)]["kind"], "script")
        for item in unmanaged.values():
            self.assertTrue(item["decision_required"])
        touched = json.dumps(report["owned_changes"])
        self.assertNotIn(str(hook), touched)
        self.assertNotIn(str(script), touched)
        self.assertTrue(hook.is_file() and script.is_file())

    def test_custom_paths_are_conflicts(self) -> None:
        self.synthetic.ocx_v2()
        elsewhere = self.synthetic.root / "elsewhere" / "custom.db"
        self.synthetic.add_profile("custom", populated=False, custom={"db_path": elsewhere})
        report = self.assert_read_only(target_profile="fresh")
        custom = [c for c in report["conflicts"] if c["kind"] == "custom_path"]
        self.assertEqual([(c["source"], c["setting"]) for c in custom], [("profile:custom", "db_path")])
        self.assertFalse(custom[0]["blocks_apply"])
        profile = next(s for s in report["sources"] if s["id"] == "profile:custom")
        self.assertIn("custom_db", {f["category"] for f in profile["files"]})

    def test_symlinked_legacy_store_blocks_apply(self) -> None:
        self.synthetic.ocx_v2()
        real = self.synthetic.root / "moved-data"
        shutil.move(str(self.synthetic.ocx_data), real)
        self.synthetic.ocx_data.symlink_to(real, target_is_directory=True)
        report = self.assert_read_only()
        custom = [c for c in report["conflicts"] if c["kind"] == "custom_path"]
        self.assertEqual(len(custom), 1)
        self.assertTrue(custom[0]["blocks_apply"])
        self.assertIn("custom_path", [b["kind"] for b in report["blockers"]])

    def assert_not_opened(self, *, touched: Path) -> dict:
        """Preview and apply both refuse, and neither opens the linked ledger nor changes a byte."""
        real_connect, real_copy = sqlite3.connect, shutil.copyfile
        opened: list[str] = []

        def connect(target, *args, **kwargs):
            opened.append(str(target))
            return real_connect(target, *args, **kwargs)

        def copyfile(origin, *args, **kwargs):
            opened.append(str(origin))
            return real_copy(origin, *args, **kwargs)

        before = tree_snapshot(self.synthetic.root)
        with mock.patch("sqlite3.connect", connect), mock.patch("shutil.copyfile", copyfile):
            report = self.preview()
            result = upgrade_profile(target_profile="work", home_dir=self.synthetic.home)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("custom_path", [b["kind"] for b in result["blockers"]])
        self.assertEqual(tree_snapshot(self.synthetic.root), before)
        self.assertFalse([item for item in opened if str(touched) in item or str(self.synthetic.ocx_db) in item], opened)
        source = next(s for s in report["sources"] if s["id"] == "ocx")
        self.assertIn("not_opened", source["database"])
        self.assertNotIn("sha256", json.dumps([f for f in source["files"] if f["category"] == "database"]))
        return report

    def test_symlinked_database_file_is_a_conflict_and_is_never_opened(self) -> None:
        self.synthetic.ocx_v2()
        real = self.synthetic.root / "outside" / "real.db"
        real.parent.mkdir()
        shutil.move(str(self.synthetic.ocx_db), real)
        self.synthetic.ocx_db.symlink_to(real)
        report = self.assert_not_opened(touched=real)
        self.assertEqual([c["path"] for c in report["conflicts"] if c["kind"] == "custom_path"], [str(self.synthetic.ocx_db)])

    def test_symlinked_directory_is_a_conflict_and_is_never_opened(self) -> None:
        self.synthetic.ocx_v2()
        for link in (self.synthetic.ocx_data, self.synthetic.data):  # the store, then a parent component
            with self.subTest(link=link.name):
                real = self.synthetic.root / f"outside-{link.name}"
                shutil.move(str(link), real)
                link.symlink_to(real, target_is_directory=True)
                self.assert_not_opened(touched=real)
                link.unlink()
                shutil.move(str(real), link)

    def test_symlinked_config_and_hard_linked_ledger_block(self) -> None:
        self.synthetic.ocx_v2()
        config = self.synthetic.ocx_config / "config.json"
        real = self.synthetic.root / "dotfiles-config.json"
        shutil.move(str(config), real)
        config.symlink_to(real)
        report = self.assert_read_only()
        self.assertEqual([c["path"] for c in report["conflicts"]], [str(config)])
        self.assertFalse(report["ready"])
        config.unlink()
        os.link(self.synthetic.ocx_db, self.synthetic.root / "second-name.db")
        report = self.assert_read_only()
        self.assertEqual([c["path"] for c in report["conflicts"]], [str(self.synthetic.ocx_db)])
        self.assertFalse(report["ready"])

    def test_symlinked_profile_ledger_is_reported_and_not_opened(self) -> None:
        self.synthetic.ocx_v2()
        paths = self.synthetic.add_profile("demo-session", populated=True)
        real = self.synthetic.root / "side-real.db"
        shutil.move(str(paths["db_path"]), real)
        paths["db_path"].symlink_to(real)
        report = self.assert_read_only(target_profile="fresh")
        side = next(s for s in report["sources"] if s["id"] == "profile:demo-session")
        self.assertIn("not_opened", side["database"])
        self.assertEqual([(c["kind"], c["source"]) for c in report["conflicts"]], [("custom_path", "profile:demo-session")])
        self.assertTrue(report["ready"], report["blockers"])  # another profile never blocks this one

    def test_shared_ledger_is_a_conflict(self) -> None:
        self.synthetic.ocx_v2()
        self.synthetic.add_profile("alias", populated=False, custom={"db_path": self.synthetic.ocx_db})
        report = self.assert_read_only(target_profile="fresh")
        shared = next(c for c in report["conflicts"] if c["kind"] == "shared_ledger")
        self.assertEqual(sorted(shared["sources"]), ["alias", "ocx"])
        self.assertFalse(report["ready"])


class PreviewCliTests(SyntheticHomeCase):
    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["profile", "migrate", "--home", str(self.synthetic.home), *args], prog="pitloop")
        return code, out.getvalue(), err.getvalue()

    def test_default_is_a_read_only_preview_with_clean_json(self) -> None:
        self.synthetic.ocx_v2()
        before = tree_snapshot(self.synthetic.root)
        code, stdout, _ = self.run_cli("--json")
        self.assertEqual(code, 0)
        report = json.loads(stdout)  # the whole stdout is one JSON document
        self.assertEqual(report["mode"], "preview")
        self.assertEqual(report["selected_source"], "ocx")
        self.assertEqual(tree_snapshot(self.synthetic.root), before)

    def test_text_preview_and_flags(self) -> None:
        self.synthetic.ocx_v2()
        before = tree_snapshot(self.synthetic.root)
        code, stdout, _ = self.run_cli("--preview", "--profile", "ocx", "--target-profile", "work")
        self.assertEqual(code, 0)
        self.assertIn("read-only; nothing was written", stdout)
        self.assertIn("pitloop profile migrate --apply --target-profile work", stdout)
        self.assertEqual(tree_snapshot(self.synthetic.root), before)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["profile", "migrate", "--preview", "--apply"], prog="pitloop")

    def run_alias(self, alias: str, *args: str) -> subprocess.CompletedProcess:
        """Run a real process under a legacy name; its own HOME and TMPDIR sit outside --home."""
        outside = self.synthetic.root / "outside"
        for name in ("home", "tmp"):
            (outside / name).mkdir(parents=True, exist_ok=True)
        code = f"import sys; sys.argv[0] = '/somewhere/{alias}'; from ocx.cli import main; raise SystemExit(main())"
        before = tree_snapshot(self.synthetic.home), tree_snapshot(outside / "home")
        done = subprocess.run(
            [sys.executable, "-c", code, "profile", "migrate", "--home", str(self.synthetic.home), *args],
            capture_output=True, text=True, cwd=outside,
            env={"PATH": os.environ["PATH"], "HOME": str(outside / "home"), "TMPDIR": str(outside / "tmp"),
                 "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1]), "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertEqual((tree_snapshot(self.synthetic.home), tree_snapshot(outside / "home")), before)
        self.assertEqual(list((outside / "tmp").iterdir()), [])
        self.assertIn(f"'{alias}' is deprecated", done.stderr)
        return done

    def test_legacy_aliases_warn_but_write_nothing(self) -> None:
        self.synthetic.ocx_v2()
        for alias in ("ocx", "ocx2"):
            for mode in (["--preview"], []):
                with self.subTest(alias=alias, mode=mode):
                    done = self.run_alias(alias, *mode, "--json")
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertEqual(json.loads(done.stdout)["mode"], "preview")
            with self.subTest(alias=alias, mode="error"):  # a failed preview leaves no diagnostic row either
                self.assertEqual(self.run_alias(alias, "--preview", "--target-profile", "BAD!").returncode, 1)


if __name__ == "__main__":
    unittest.main()
