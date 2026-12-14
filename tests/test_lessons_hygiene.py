"""Lesson governance: caps, TTL, net-negative pause, path exclusion, recommended targets."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
from unittest import mock
import sqlite3
import unittest

from ocx.lessons import (
    LESSON_TTL_DAYS,
    MAX_ACTIVE_LESSONS_PER_REPO,
    MAX_JIT_LESSONS,
    approve_lesson,
    auto_maintain_lessons,
    attribute_task_lesson_catches,
    ensure_task_lessons_schema,
    list_lessons,
    record_task_lessons,
    reset_task_lessons,
    canonical_blocker_category,
    match_lessons,
    mine_repeated_blockers,
)
from ocx.schema import SQLITE_DDL, ensure_telemetry_v2_schema

NOW = "2026-12-08T00:00:00Z"


class HygieneBase(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(SQLITE_DDL)
        self.addCleanup(self.conn.close)

    def add_lesson(self, fp, *, repo="repo-a", status="proposed", tier="aging", catches=0,
                   created="2026-12-01T00:00:00Z", category="runtime_defect", path_glob=None) -> int:
        cur = self.conn.execute(
            "INSERT INTO lessons (repo, path_glob, category, fingerprint, kind, summary, status, tier, "
            "catch_count, created_at, updated_at) VALUES (?,?,?,?,'check',?,?,?,?,?,?)",
            (repo, path_glob, category, fp, f"summary {fp}", status, tier, catches, created, created),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def add_review(self, task_id, findings, project="repo-a") -> None:
        self.conn.execute(
            "INSERT INTO critic_reviews (project, task_id, round_num, reviewer, model, base_sha, head_sha, "
            "verdict, blocker_count, findings_json, summary, created_at) "
            "VALUES (?,?,1,'codex','m','b','h','changes_requested',1,?,'s','2026-12-06T08:00:00Z')",
            (project, task_id, json.dumps(findings)),
        )
        self.conn.commit()


class TaskLessonTests(HygieneBase):
    def record(self, ids, task="t1", now=NOW):
        return record_task_lessons(self.conn, project="repo-a", task_id=task, lesson_ids=ids, now_iso=now)

    def attribute(self, task="t1", **kwargs):
        return attribute_task_lesson_catches(self.conn, project="repo-a", task_id=task, now_iso=NOW, **kwargs)

    def test_revision_attempts_and_unbiased_order(self):
        a, b, c = [self.add_lesson(fp, status="approved") for fp in ("a", "b", "c")]
        self.conn.execute("UPDATE lessons SET domain='python' WHERE lesson_id=?", (c,))
        def rank():
            return [r["lesson_id"] for r in match_lessons(self.conn, repo="repo-a")]
        self.assertEqual(rank(), [a, b])
        self.record([b])
        self.attribute(blocker_categories=[])
        self.assertEqual(self.conn.execute(
            "SELECT catch_count, non_recurrence_count FROM lessons WHERE lesson_id=?", (b,)).fetchone(), (0, 1))
        self.assertEqual(rank(), [a, b])
        reset_task_lessons(self.conn, project="repo-a", task_id="t1")
        self.record([b])
        self.attribute(blocker_categories=["runtime_defect"])
        self.assertEqual(self.conn.execute(
            "SELECT attempt_id, lesson_revision, superseded, outcome FROM task_lessons ORDER BY attempt_id"
        ).fetchall(), [(1, 1, 1, "non_recurrence"), (2, 1, 0, "recurred")])
        child = approve_lesson(self.conn, b, summary="Edited text")
        self.assertEqual((child["parent_lesson_id"], child["revision"], child["non_recurrence_count"],
                          child["catch_count"], child["evidence_count"]), (b, 2, 0, 0, 0))
        self.record([child["lesson_id"]])
        self.assertEqual(self.conn.execute("SELECT MAX(lesson_revision) FROM task_lessons").fetchone()[0], 2)
        newer = approve_lesson(self.conn, child["lesson_id"], domain="go")
        self.assertEqual(newer["revision"], 3)
        self.assertEqual(rank(), [a])

    def test_unscoped_pin_cannot_displace_a_wildcard_domain_match(self):
        global_id = self.add_lesson("global", repo=None, status="approved", tier="pinned")
        self.conn.execute("UPDATE lessons SET kind='global_rule' WHERE lesson_id=?", (global_id,))
        wildcard = self.add_lesson("wildcard", path_glob="src/*", status="approved")
        scoped = self.add_lesson("python", path_glob="src/*", status="approved", tier="pinned")
        self.conn.execute("UPDATE lessons SET domain='python' WHERE lesson_id=?", (scoped,))

        def matches(repo, **kwargs):
            return [row["lesson_id"] for row in match_lessons(
                self.conn, repo=repo, changed_paths=["src/main.py"], **kwargs)]

        self.assertEqual(matches("other-repo"), [])
        self.assertEqual(matches("repo-a"), [wildcard])
        self.assertEqual(matches("repo-a", top_k=1), [wildcard])
        self.assertEqual(matches("repo-a", domain="python"), [scoped, wildcard])

    def test_priority_and_pinning_outrank_observations(self):
        first = self.add_lesson("first", status="approved", catches=100)
        high = self.add_lesson("high", status="approved")
        pinned = self.add_lesson("pinned", status="approved", tier="pinned")
        approve_lesson(self.conn, high, priority=10)
        self.assertEqual([item["lesson_id"] for item in match_lessons(self.conn, repo="repo-a")],
                         [pinned, high, first])

    def test_migrate_legacy_delivery(self):
        self.conn.executescript("""
            DROP TABLE task_lessons;
            CREATE TABLE task_lessons(project, task_id, lesson_id, injected_at, attributed_at, outcome,
                PRIMARY KEY(project, task_id, lesson_id));
            INSERT INTO task_lessons VALUES ('p','t',2,'a','b','caught');
        """)
        self.assertTrue(ensure_task_lessons_schema(self.conn))
        self.assertEqual(self.conn.execute(
            "SELECT attempt_id, lesson_revision, outcome FROM task_lessons").fetchone(), (1, 1, "caught"))

    def test_record_deduplicates_ids_and_stamps_only_approved(self):
        approved = self.add_lesson("approved", status="approved")
        proposed = self.add_lesson("proposed")
        self.assertEqual(self.record([approved, approved, True, False, "2", None, 1.5, proposed]), 2)
        self.assertEqual(self.conn.execute(
            "SELECT lesson_id, injected_at FROM task_lessons ORDER BY lesson_id"
        ).fetchall(), [(approved, NOW), (proposed, NOW)])
        self.assertEqual(self.conn.execute(
            "SELECT lesson_id, last_triggered_at FROM lessons ORDER BY lesson_id"
        ).fetchall(), [(approved, NOW), (proposed, None)])
        self.assertEqual(self.record([approved], now="2026-12-09T00:00:00Z"), 0)
        self.assertEqual(self.conn.execute("SELECT injected_at FROM task_lessons LIMIT 1").fetchone()[0], NOW)
        self.assertEqual(self.conn.execute(
            "SELECT updated_at, last_triggered_at FROM lessons WHERE lesson_id = ?", (approved,)
        ).fetchone(), ("2026-12-09T00:00:00Z",) * 2)

    def test_legacy_migrations_and_writes_roll_back_with_outer_transaction(self):
        lid = self.add_lesson("legacy", status="approved")
        self.conn.execute("DROP TABLE task_lessons")
        self.conn.execute("ALTER TABLE lessons DROP COLUMN last_triggered_at")
        self.conn.execute("BEGIN")
        self.assertEqual(self.record([lid]), 1)
        self.assertTrue(ensure_task_lessons_schema(self.conn))
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertFalse(self.conn.execute("PRAGMA table_info(task_lessons)").fetchall())
        self.assertNotIn("last_triggered_at", [r[1] for r in self.conn.execute("PRAGMA table_info(lessons)")])
        self.assertEqual(self.record([lid]), 1)
        self.assertEqual(self.conn.execute("SELECT last_triggered_at FROM lessons").fetchone()[0], NOW)

    def test_empty_invalid_ids_do_not_migrate(self):
        self.conn.execute("DROP TABLE task_lessons")
        self.assertEqual(self.record([True, None, "1"]), 0)
        self.assertFalse(self.conn.execute("PRAGMA table_info(task_lessons)").fetchall())

    def test_unavailable_schema_is_readonly_safe(self):
        self.conn.execute("DROP TABLE task_lessons")
        self.conn.execute("PRAGMA query_only=ON")
        self.assertFalse(ensure_task_lessons_schema(self.conn))
        self.assertEqual(self.record([1]), 0)
        self.assertEqual(self.attribute(), {"non_recurrence": [], "recurred": []})

    def test_catches_are_canonical_idempotent_and_task_scoped(self):
        security = self.add_lesson("auth", status="approved", category="auth")
        runtime = self.add_lesson("runtime", status="approved", category="null_safety")
        self.record([security, runtime])
        self.record([runtime], task="other")
        self.assertEqual(self.attribute(blocker_categories=["secrets"]), {"non_recurrence": [runtime], "recurred": [security]})
        self.assertEqual(self.attribute(blocker_categories=[]), {"non_recurrence": [], "recurred": []})
        self.assertEqual(self.conn.execute("SELECT non_recurrence_count FROM lessons ORDER BY lesson_id").fetchall(), [(0,), (1,)])
        self.assertEqual(self.conn.execute(
            "SELECT outcome, attributed_at FROM task_lessons WHERE task_id = 't1' ORDER BY lesson_id"
        ).fetchall(), [("recurred", NOW), ("non_recurrence", NOW)])
        self.assertEqual(self.conn.execute(
            "SELECT last_triggered_at, updated_at FROM lessons WHERE lesson_id = ?", (runtime,)
        ).fetchone(), (NOW, NOW))
        self.assertIsNone(self.conn.execute(
            "SELECT attributed_at FROM task_lessons WHERE task_id = 'other'"
        ).fetchone()[0])
        self.conn.execute("BEGIN")
        self.assertEqual(self.attribute(task="other", blocker_categories=[])["non_recurrence"], [runtime])
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT non_recurrence_count FROM lessons WHERE lesson_id = ?", (runtime,)).fetchone()[0], 1)

    def test_all_rounds_and_both_review_formats_ignore_notes_and_bad_json(self):
        security = self.add_lesson("security", status="approved", category="security")
        runtime = self.add_lesson("runtime", status="approved", category="runtime")
        tests = self.add_lesson("tests", status="approved", category="tests")
        self.record([security, runtime, tests])
        self.conn.execute("ALTER TABLE critic_reviews ADD COLUMN blockers_json TEXT")
        self.add_review("t1", [{"category": "auth", "severity": "blocker"},
                               {"category": "boundary", "severity": "note"}, None])
        self.conn.execute("UPDATE critic_reviews SET blockers_json = ?", (json.dumps([{"category": "test_coverage"}]),))
        self.conn.commit()
        self.add_review("t1", [])  # A later clean round must not hide prior blockers.
        self.add_review("other", [{"category": "runtime", "severity": "blocker"}])
        for raw in ("invalid", "null", "{}", '["invalid"]'):
            self.add_review("t1", [])
            self.conn.execute("UPDATE critic_reviews SET findings_json = ? WHERE review_id = (SELECT MAX(review_id) FROM critic_reviews)", (raw,))
            self.conn.commit()
        self.assertEqual(self.attribute(), {"non_recurrence": [runtime], "recurred": [security, tests]})

    def test_explicit_empty_categories_override_review_history(self):
        lid = self.add_lesson("no-scan", status="approved", category="auth")
        self.record([lid])
        self.add_review("t1", [{"category": "security", "severity": "blocker"}])
        self.assertEqual(self.attribute(blocker_categories=[]), {"non_recurrence": [lid], "recurred": []})

    def test_missing_reviews_table_and_retired_lesson_do_not_raise_or_gain_credit(self):
        lid = self.add_lesson("retired", status="approved")
        self.record([lid])
        self.conn.execute("DROP TABLE critic_reviews")
        self.conn.execute("UPDATE lessons SET status = 'retired'")
        self.conn.commit()
        self.assertEqual(self.attribute(), {"non_recurrence": [lid], "recurred": []})
        self.assertEqual(self.conn.execute("SELECT non_recurrence_count FROM lessons").fetchone()[0], 0)

    def test_ledger_and_trigger_updates_are_atomic(self):
        lid = self.add_lesson("atomic", status="approved")
        self.conn.execute("""CREATE TRIGGER fail_trigger BEFORE UPDATE ON lessons
                             BEGIN SELECT RAISE(ABORT, 'cannot update'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.record([lid])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_lessons").fetchone()[0], 0)


    def test_existing_ledger_schema_is_readonly_and_lock_free(self):
        statements = []
        self.conn.execute("PRAGMA query_only=ON")
        self.conn.set_trace_callback(statements.append)
        self.assertTrue(ensure_task_lessons_schema(self.conn))
        self.assertFalse(self.conn.in_transaction)
        self.assertFalse(any(sql.startswith(("BEGIN", "CREATE")) for sql in statements))

    def test_reset_is_scoped_transactional_and_missing_table_safe(self):
        lid = self.add_lesson("reset", status="approved")
        self.record([lid])
        self.record([lid], task="other")
        record_task_lessons(self.conn, project="repo-b", task_id="t1", lesson_ids=[lid], now_iso=NOW)
        self.conn.execute("BEGIN")
        reset_task_lessons(self.conn, project="repo-a", task_id="t1")
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_lessons").fetchone()[0], 3)
        reset_task_lessons(self.conn, project="repo-a", task_id="t1")
        self.assertEqual(self.conn.execute("SELECT project, task_id FROM task_lessons WHERE superseded=0 ORDER BY project").fetchall(),
                         [("repo-a", "other"), ("repo-b", "t1")])
        self.conn.execute("DROP TABLE task_lessons")
        self.conn.execute("PRAGMA query_only=ON")
        reset_task_lessons(self.conn, project="repo-a", task_id="t1")
        self.assertFalse(self.conn.execute("PRAGMA table_info(task_lessons)").fetchall())

    def test_superseded_blockers_do_not_mark_new_run_recurred(self):
        lid = self.add_lesson("superseded", status="approved", category="security")
        self.record([lid])
        self.add_review("t1", [{"category": "auth", "severity": "blocker"}])
        self.conn.execute("ALTER TABLE critic_reviews ADD COLUMN blockers_json TEXT")
        self.conn.execute("UPDATE critic_reviews SET superseded = 1, blockers_json = ?",
                          (json.dumps([{"category": "secrets"}]),))
        self.conn.commit()
        self.add_review("t1", [])
        self.assertEqual(self.attribute(), {"non_recurrence": [lid], "recurred": []})
        self.assertEqual(self.conn.execute("SELECT non_recurrence_count FROM lessons").fetchone()[0], 1)

    def test_legacy_reviews_without_superseded_still_prevent_false_credit(self):
        lid = self.add_lesson("legacy-review", status="approved", category="security")
        self.record([lid])
        self.add_review("t1", [{"category": "auth", "severity": "blocker"}])
        self.conn.execute("ALTER TABLE critic_reviews DROP COLUMN superseded")
        self.assertEqual(self.attribute(), {"non_recurrence": [], "recurred": [lid]})


class LessonScopeAndListTests(HygieneBase):
    def test_scope_overrides_preserve_clear_and_normalize(self):
        lid = self.add_lesson("scope", path_glob="old/*")
        self.conn.execute("UPDATE lessons SET domain = 'python'")
        self.conn.commit()
        row = approve_lesson(self.conn, lid, now_iso=NOW)
        self.assertEqual((row["repo"], row["domain"], row["path_glob"]), ("repo-a", "python", "old/*"))
        row = approve_lesson(self.conn, lid, domain=" ", path_glob=" ./src\\* ", now_iso=NOW)
        self.assertEqual((row["repo"], row["domain"], row["path_glob"]), ("repo-a", None, "src/*"))
        row = approve_lesson(self.conn, row["lesson_id"], repo=None, domain=" security ", path_glob="", now_iso=NOW)
        self.assertEqual((row["repo"], row["domain"], row["path_glob"]), (None, "security", None))
        for field in ("repo", "domain", "path_glob"):
            row = approve_lesson(self.conn, row["lesson_id"], **{field: None}, now_iso=NOW)
            self.assertIsNone(row[field])

    def test_moving_scope_respects_destination_cap(self):
        for i in range(MAX_ACTIVE_LESSONS_PER_REPO):
            self.add_lesson(f"cap-{i}", status="approved")
        for status in ("approved", "proposed"):
            lid = self.add_lesson(f"move-{status}", repo="repo-b", status=status)
            with self.assertRaisesRegex(ValueError, "1-in-1-out"):
                approve_lesson(self.conn, lid, repo="repo-a", now_iso=NOW)
            self.assertEqual(list_lessons(self.conn, repo="repo-b")[-1]["repo"], "repo-b")

    def test_listing_is_readonly_filtered_and_ordered(self):
        expected = {}
        for status in ("dismissed", "proposed", "retired", "approved"):
            expected[status] = self.add_lesson(status, status=status)
        self.add_lesson("other", repo="elsewhere")
        self.conn.execute("PRAGMA query_only=ON")
        before = self.conn.total_changes
        self.assertEqual([r["lesson_id"] for r in list_lessons(self.conn, repo="REPO-A")],
                         [expected[k] for k in ("approved", "proposed", "retired", "dismissed")])
        self.assertEqual(list_lessons(self.conn, status="approved")[0]["lesson_id"], expected["approved"])
        self.assertEqual(list_lessons(self.conn), list_lessons(self.conn, status="all"))
        with self.assertRaises(ValueError):
            list_lessons(self.conn, status="invalid")
        self.assertEqual(self.conn.total_changes, before)

    def test_missing_table_listing_does_not_create_schema(self):
        self.conn.execute("DROP TABLE lessons")
        self.conn.execute("PRAGMA query_only=ON")
        self.assertEqual(list_lessons(self.conn), [])
        self.assertFalse(self.conn.execute("PRAGMA table_info(lessons)").fetchall())

    def test_cli_list_uses_readonly_connection_and_never_opens_machine(self):
        from ocx import cli
        with tempfile.TemporaryDirectory() as tmp:
            db, state = Path(tmp) / "lessons.db", Path(tmp) / "state.json"
            with contextlib.closing(sqlite3.connect(db)) as disk:
                self.conn.backup(disk)
            before = db.read_bytes()
            argv = ["--db", str(db), "--state-out", str(state), "learn", "--list", "--json"]
            with mock.patch.object(cli, "_open_machine", side_effect=AssertionError("must be read-only")), \
                    mock.patch.object(cli, "mine_repeated_blockers", side_effect=AssertionError("must not mine")):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(cli.main(argv), 0)
                self.assertEqual(json.loads(output.getvalue()), {"lessons": [], "count": 0})
                self.assertEqual(db.read_bytes(), before)
                db.unlink()
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(argv), 0)
                self.assertFalse(db.exists())
                self.assertFalse(state.exists())

    def test_cli_list_filters_formats_and_approve_scope(self):
        from ocx import cli
        approved = self.add_lesson("approved", status="approved", path_glob="src/*", catches=2)
        proposed = self.add_lesson("proposed", path_glob="old/*")
        self.conn.execute("UPDATE lessons SET domain = 'python'")
        self.conn.commit()
        with tempfile.TemporaryDirectory() as tmp:
            db, state = Path(tmp) / "lessons.db", Path(tmp) / "state.json"
            with contextlib.closing(sqlite3.connect(db)) as disk:
                self.conn.backup(disk)
            base = ["--db", str(db), "--state-out", str(state), "learn"]
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(cli.main(base + ["--list", "--status", "approved", "--repo", "REPO-A", "--json"]), 0)
            self.assertEqual([r["lesson_id"] for r in json.loads(output.getvalue())["lessons"]], [approved])
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(cli.main(base + ["--list", "--status", "approved"]), 0)
            self.assertIn(f"[#{approved} approved check/aging catches=2] (repo-a · src/* · python)", output.getvalue())
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(cli.main(base + ["--approve", str(proposed), "--domain", "", "--path-glob", "src/*", "--json"]), 0)
            row = json.loads(output.getvalue())
            self.assertEqual((row["repo"], row["domain"], row["path_glob"]), ("repo-a", None, "src/*"))


class ApprovalCapTests(HygieneBase):
    def test_eleventh_active_lesson_is_refused_until_one_retires(self) -> None:
        ids = [self.add_lesson(f"fp{i}") for i in range(MAX_ACTIVE_LESSONS_PER_REPO + 1)]
        for lid in ids[:MAX_ACTIVE_LESSONS_PER_REPO]:
            approve_lesson(self.conn, lid, now_iso=NOW)
        with self.assertRaisesRegex(ValueError, "1-in-1-out"):
            approve_lesson(self.conn, ids[-1], now_iso=NOW)
        # Re-approving an already approved lesson does not count against itself.
        approve_lesson(self.conn, ids[0], tier="pinned", now_iso=NOW)
        # Another repo is unaffected.
        other = self.add_lesson("other", repo="repo-b")
        approve_lesson(self.conn, other, now_iso=NOW)
        # Retiring one frees a slot.
        self.conn.execute("UPDATE lessons SET status = 'retired' WHERE lesson_id = ?", (ids[1],))
        self.conn.commit()
        self.assertEqual(approve_lesson(self.conn, ids[-1], now_iso=NOW)["status"], "approved")


class JitCapTests(HygieneBase):
    def test_match_lessons_never_exceeds_cap(self) -> None:
        for i in range(8):
            self.add_lesson(f"j{i}", status="approved", path_glob="src/*")
        for top_k in (1, 3, 50):
            got = match_lessons(self.conn, repo="repo-a", changed_paths=["src/x.py"], top_k=top_k, now_iso=NOW)
            self.assertEqual(len(got), min(top_k, MAX_JIT_LESSONS))


class AutoMaintainTests(HygieneBase):
    def test_ttl_retires_only_idle_unpinned_lessons(self) -> None:
        self.conn.execute("DROP TABLE rule_metrics")  # Exercise legacy databases without rule telemetry.
        old = "2026-10-01T00:00:00Z"
        idle = self.add_lesson("idle", status="approved", created=old)
        caught = self.add_lesson("non_recurrence", status="approved", created=old, catches=2)
        pinned = self.add_lesson("pinned", status="approved", created=old, tier="pinned")
        fresh = self.add_lesson("fresh", status="approved", created="2026-12-01T00:00:00Z")
        result = auto_maintain_lessons(self.conn, now_iso=NOW)
        self.assertEqual([r["lesson_id"] for r in result["retired_lessons"]], [idle, caught])
        status = dict(self.conn.execute("SELECT lesson_id, status FROM lessons"))
        self.assertEqual(status[idle], "retired")
        for lid in (pinned, fresh):
            self.assertEqual(status[lid], "approved")
        self.assertEqual(result["active_by_repo"], {"repo-a": 2})
        self.assertEqual(result["paused_rules"], [])  # no rule_metrics table: graceful

    def test_ttl_boundary_and_custom_ttl(self) -> None:
        lid = self.add_lesson("edge", status="approved", created="2026-11-08T00:00:00Z")  # exactly 30d
        self.assertEqual(auto_maintain_lessons(self.conn, now_iso=NOW)["retired_lessons"], [])
        self.assertEqual(LESSON_TTL_DAYS, 30)
        self.assertEqual(
            [r["lesson_id"] for r in auto_maintain_lessons(self.conn, now_iso=NOW, ttl_days=7)["retired_lessons"]], [lid])

    def test_net_negative_rules_are_paused(self) -> None:
        ensure_telemetry_v2_schema(self.conn)
        rows = [
            ("neg", 5, 1, 4, "active"),        # paused
            ("few", 4, 0, 9, "active"),        # below min invocations
            ("good", 10, 8, 2, "active"),      # net positive
            ("tie", 10, 3, 3, "active"),       # tie is not negative
            ("done", 10, 0, 9, "retired"),     # not active
        ]
        for key, inv, saves, friction, status in rows:
            self.conn.execute(
                "INSERT INTO rule_metrics (rule_key, rule_kind, repo, invocations, saves, friction, status, updated_at) "
                "VALUES (?, 'hook', 'repo-a', ?, ?, ?, ?, '2026-12-08T00:00:00Z')", (key, inv, saves, friction, status))
        self.conn.commit()
        result = auto_maintain_lessons(self.conn, now_iso=NOW)
        self.assertEqual([r["rule_key"] for r in result["paused_rules"]], ["neg"])
        status = dict(self.conn.execute("SELECT rule_key, status FROM rule_metrics"))
        self.assertEqual(status["neg"], "paused_net_negative")
        self.assertEqual(status["few"], "active")
        self.assertEqual(status["done"], "retired")


class MiningTests(HygieneBase):
    def finding(self, title, category="security", path="src/a.py", severity="blocker") -> dict:
        return {"severity": severity, "category": category, "file_path": path, "title": title, "detail": "d"}

    def test_canonical_buckets(self) -> None:
        cases = {"boundary": "runtime_defect", "contract": "broken_contract", "auth": "security",
                 "test_integrity": "missing_test", "data_loss": "data_integrity", "lint": "verification",
                 "something-new": "runtime_defect", "Missing Test": "missing_test"}
        for raw, bucket in cases.items():
            self.assertEqual(canonical_blocker_category(raw), bucket, raw)

    def test_recommended_target(self) -> None:
        for task in ("t1", "t2"):
            self.add_review(task, [self.finding("Unvalidated token", "security"),
                                   self.finding("Contract drift in payload", "broken_contract"),
                                   self.finding("Null deref in loader", "runtime_defect")])
        by_cat = {p["category"]: p for p in mine_repeated_blockers(self.conn, now_iso=NOW)}
        self.assertEqual(by_cat["security"]["recommended_target"], "deterministic_check")
        self.assertEqual(by_cat["broken_contract"]["recommended_target"], "review_md_hard_line")
        self.assertEqual(by_cat["runtime_defect"]["recommended_target"], "review_md_hard_line")
        self.assertEqual(by_cat["security"]["canonical_category"], "security")

    def test_aliased_categories_group_before_threshold(self) -> None:
        for task, category in (("t1", "auth"), ("t2", "security"), ("t3", "security")):
            self.add_review(task, [self.finding("Unvalidated session token", category)])
        proposals = mine_repeated_blockers(self.conn, min_distinct_tasks=3, now_iso=NOW)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["evidence_count"], 3)
        self.assertEqual(proposals[0]["canonical_category"], "security")
        self.assertEqual(proposals[0]["recommended_target"], "deterministic_check")
        # Re-mining updates the same lesson instead of creating a duplicate.
        again = mine_repeated_blockers(self.conn, min_distinct_tasks=3, now_iso=NOW)
        self.assertEqual([p["lesson_id"] for p in again], [proposals[0]["lesson_id"]])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM lessons").fetchone()[0], 1)

    def test_existing_alias_fingerprint_is_reused(self) -> None:
        for task in ("t1", "t2"):
            self.add_review(task, [self.finding("Unvalidated session token", "security")])
        first = mine_repeated_blockers(self.conn, now_iso=NOW)[0]["lesson_id"]
        self.add_review("t3", [self.finding("Unvalidated session token", "auth")])
        again = mine_repeated_blockers(self.conn, now_iso=NOW)
        self.assertEqual([p["lesson_id"] for p in again], [first])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM lessons").fetchone()[0], 1)

    def test_evidence_snapshot_and_junit_paths_are_excluded(self) -> None:
        for path in ("evidence/run1/out.txt", "pkg/__snapshots__/a.snap", "reports/x.junit.xml", "a/evidence/b.log"):
            for task in ("t1", "t2"):
                self.add_review(task, [self.finding(f"Noise from {path}", "security", path)])
        self.assertEqual(mine_repeated_blockers(self.conn, now_iso=NOW), [])

    def test_min_distinct_tasks_raises_the_bar(self) -> None:
        for task in ("t1", "t2"):
            self.add_review(task, [self.finding("Unvalidated token")])
        self.assertEqual(mine_repeated_blockers(self.conn, min_distinct_tasks=3, now_iso=NOW), [])
        self.assertEqual(len(mine_repeated_blockers(self.conn, now_iso=NOW)), 1)

    def test_critic_findings_drop_noise_and_prioritize_fixed_bugs(self) -> None:
        ensure_telemetry_v2_schema(self.conn)
        for task in ("t1", "t2"):
            self.add_review(task, [self.finding("Zzz real defect in parser", "runtime_defect"),
                                   self.finding("Aaa churn finding", "runtime_defect", "src/b.py")])
        rows = [("t1", "Zzz real defect in parser", "fixed_product_bug"),
                ("t2", "Zzz real defect in parser", "fixed_product_bug"),
                ("t1", "Aaa churn finding", "fold_induced_churn"),
                ("t2", "Aaa churn finding", "noise_excluded")]
        for task, title, disp in rows:
            self.conn.execute(
                "INSERT INTO critic_findings (project, task_id, round_num, severity, title, disposition, created_at) "
                "VALUES ('repo-a', ?, 1, 'blocker', ?, ?, '2026-12-07T09:00:00Z')", (task, title, disp))
        self.conn.commit()
        proposals = mine_repeated_blockers(self.conn, now_iso=NOW)
        self.assertEqual(len(proposals), 1)
        self.assertIn("real defect", proposals[0]["summary"])
        self.assertEqual(proposals[0]["fixed_product_bug_tasks"], 2)

    def test_historical_fold_labels_remain_mineable(self):
        for task in ("first", "second"):
            self.add_review(task, [self.finding("Parser loses data")])
            self.conn.execute(
                "INSERT INTO critic_findings (project, task_id, round_num, severity, title, disposition, created_at) "
                "VALUES ('repo-a', ?, 2, 'blocker', 'Parser loses data', 'fold_induced_churn', ?)", (task, NOW))
        self.assertEqual(len(mine_repeated_blockers(self.conn, now_iso=NOW)), 1)
        self.assertEqual(self.conn.execute("SELECT DISTINCT disposition FROM critic_findings").fetchall(),
                         [("fold_induced_churn",)])

    def test_fixed_bug_clusters_sort_first(self) -> None:
        ensure_telemetry_v2_schema(self.conn)
        for task in ("t1", "t2"):
            self.add_review(task, [self.finding("Aaa plain issue", "runtime_defect"),
                                   self.finding("Zzz fixed issue", "security")])
            self.conn.execute(
                "INSERT INTO critic_findings (project, task_id, round_num, severity, title, disposition, created_at) "
                "VALUES ('repo-a', ?, 1, 'blocker', 'Zzz fixed issue', 'fixed_product_bug', '2026-12-07T09:00:00Z')", (task,))
        self.conn.commit()
        proposals = mine_repeated_blockers(self.conn, now_iso=NOW)
        self.assertEqual(proposals[0]["fixed_product_bug_tasks"], 2)
        self.assertEqual(proposals[1]["fixed_product_bug_tasks"], 0)


if __name__ == "__main__":
    unittest.main()
