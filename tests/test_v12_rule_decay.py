"""v1.2 rule decay: last_triggered_at tracking and opt-in 60-day retirement."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import ocx.lessons as lessons_mod

from ocx.lessons import (
    approve_lesson,
    auto_maintain_lessons,
    ensure_lessons_decay_schema,
    match_lessons,
    prune_stale_lessons,
    record_lesson_catch,
    record_lesson_trigger,
)
from ocx.schema import SQLITE_DDL

NOW = "2026-12-10T00:00:00Z"


def _days_ago(days: int) -> str:
    from datetime import datetime, timedelta, timezone

    base = datetime(2026, 12, 10, tzinfo=timezone.utc)
    return (base - timedelta(days=days)).isoformat(timespec="seconds").replace("+00:00", "Z")


class DecayBase(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(SQLITE_DDL)
        self.addCleanup(self.conn.close)

    def add(self, fp, *, kind="code_invariant", tier="aging", status="approved", catches=0,
            created_days=100, triggered_days=None, review_by=None, repo="repo-a") -> int:
        created = _days_ago(created_days)
        triggered = _days_ago(triggered_days) if triggered_days is not None else None
        cur = self.conn.execute(
            "INSERT INTO lessons (repo, category, fingerprint, kind, summary, status, tier, catch_count, "
            "review_by, created_at, updated_at, last_triggered_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (repo, "general", fp, kind, f"summary {fp}", status, tier, catches, review_by,
             created, created, triggered),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def status_of(self, lid: int) -> str:
        return self.conn.execute("SELECT status FROM lessons WHERE lesson_id = ?", (lid,)).fetchone()[0]


LEGACY_DDL = """
CREATE TABLE lessons (
    lesson_id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT, domain TEXT, path_glob TEXT,
    category TEXT NOT NULL, fingerprint TEXT NOT NULL UNIQUE, kind TEXT NOT NULL DEFAULT 'code_invariant',
    summary TEXT NOT NULL, evidence_count INTEGER NOT NULL DEFAULT 2, status TEXT NOT NULL DEFAULT 'proposed',
    tier TEXT NOT NULL DEFAULT 'aging', catch_count INTEGER NOT NULL DEFAULT 0, review_by TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""


def _cols(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(lessons)")}


class MigrationTests(unittest.TestCase):
    def _legacy(self, path: str = ":memory:") -> sqlite3.Connection:
        conn = sqlite3.connect(path)
        conn.executescript(LEGACY_DDL)
        conn.execute(
            "INSERT INTO lessons (repo, category, fingerprint, summary, status, created_at, updated_at) "
            "VALUES ('repo-a','general','fp','s','approved','2026-08-01T00:00:00Z','2026-08-01T00:00:00Z')"
        )
        conn.commit()
        return conn

    def test_adds_column_idempotently(self) -> None:
        conn = self._legacy()
        self.addCleanup(conn.close)
        self.assertNotIn("last_triggered_at", _cols(conn))
        self.assertTrue(ensure_lessons_decay_schema(conn))
        self.assertIn("last_triggered_at", _cols(conn))
        self.assertTrue(ensure_lessons_decay_schema(conn))

    def test_missing_table_returns_false(self) -> None:
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        self.assertFalse(ensure_lessons_decay_schema(conn))

    def test_open_transaction_is_not_committed(self) -> None:
        conn = self._legacy()
        self.addCleanup(conn.close)
        conn.execute("UPDATE lessons SET summary = 'dirty'")
        self.assertTrue(conn.in_transaction)
        self.assertTrue(ensure_lessons_decay_schema(conn))
        self.assertTrue(conn.in_transaction)
        conn.rollback()
        self.assertEqual(conn.execute("SELECT summary FROM lessons").fetchone()[0], "s")
        self.assertNotIn("last_triggered_at", _cols(conn))

    def test_read_only_legacy_db_is_tolerated_and_unmodified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy.db")
            self._legacy(path).close()
            ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            self.addCleanup(ro.close)
            self.assertFalse(ensure_lessons_decay_schema(ro))
            self.assertEqual(record_lesson_trigger(ro, [1]), 0)
            matched = match_lessons(ro, repo="repo-a", now_iso=NOW, record_trigger=True)
            self.assertEqual(len(matched), 1)
            self.assertNotIn("last_triggered_at", matched[0])
            found = prune_stale_lessons(ro, now_iso=NOW)
            self.assertEqual([c["prune_reason"] for c in found], ["unused_for_60_days"])
            self.assertNotIn("last_triggered_at", _cols(ro))


class ZeroWriteReadTests(unittest.TestCase):
    """Pure reads must issue no DDL and no writes, even on legacy or read-only DBs."""

    WRITE_PREFIXES = ("CREATE", "ALTER", "INSERT", "UPDATE", "DELETE", "BEGIN", "DROP", "COMMIT")

    def _traced(self, conn: sqlite3.Connection) -> list[str]:
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        return statements

    def _assert_no_writes(self, statements: list[str]) -> None:
        bad = [s for s in statements if s.lstrip().upper().startswith(self.WRITE_PREFIXES)]
        self.assertEqual(bad, [])

    def test_legacy_db_without_critic_reviews_gets_no_ddl(self) -> None:
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript(LEGACY_DDL)
        conn.execute(
            "INSERT INTO lessons (repo, category, fingerprint, summary, status, created_at, updated_at) "
            "VALUES ('repo-a','general','fp','s','approved','2026-08-01T00:00:00Z','2026-08-01T00:00:00Z')"
        )
        conn.commit()
        before_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        statements = self._traced(conn)
        changes = conn.total_changes
        self.assertEqual(len(match_lessons(conn, repo="repo-a", now_iso=NOW)), 1)
        self.assertEqual(len(prune_stale_lessons(conn, now_iso=NOW)), 1)
        self.assertGreater(len(statements), 0)
        self._assert_no_writes(statements)
        self.assertEqual(conn.total_changes, changes)
        self.assertFalse(conn.in_transaction)
        self.assertEqual({r[0] for r in conn.execute("SELECT name FROM sqlite_master")}, before_tables)
        self.assertNotIn("last_triggered_at", _cols(conn))

    def test_empty_db_reads_return_nothing_and_create_nothing(self) -> None:
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        statements = self._traced(conn)
        self.assertEqual(match_lessons(conn, repo="repo-a", now_iso=NOW), [])
        self.assertEqual(prune_stale_lessons(conn, now_iso=NOW), [])
        self._assert_no_writes(statements)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0], 0)

    def test_read_only_uri_reads_issue_no_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ro.db")
            conn = sqlite3.connect(path)
            conn.executescript(LEGACY_DDL)
            conn.execute(
                "INSERT INTO lessons (repo, category, fingerprint, summary, status, created_at, updated_at) "
                "VALUES ('repo-a','general','fp','s','approved','2026-08-01T00:00:00Z','2026-08-01T00:00:00Z')"
            )
            conn.commit()
            conn.close()
            ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            self.addCleanup(ro.close)
            statements = self._traced(ro)
            self.assertEqual(len(match_lessons(ro, repo="repo-a", now_iso=NOW)), 1)
            self.assertEqual(len(prune_stale_lessons(ro, now_iso=NOW, apply=False)), 1)
            self._assert_no_writes(statements)


class ConcurrencyTests(unittest.TestCase):
    def _db(self, tmp: str) -> str:
        path = os.path.join(tmp, "lessons.db")
        conn = sqlite3.connect(path)
        conn.executescript(SQLITE_DDL)
        conn.execute(
            "INSERT INTO lessons (repo, category, fingerprint, kind, summary, status, tier, catch_count, "
            "created_at, updated_at) VALUES ('repo-a','general','fp','code_invariant','s','approved','aging',0,?,?)",
            (_days_ago(100), _days_ago(100)),
        )
        conn.commit()
        conn.close()
        return path

    def test_apply_selects_inside_the_write_transaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._db(tmp)
            pruner = sqlite3.connect(path)
            other = sqlite3.connect(path, timeout=0)
            self.addCleanup(pruner.close)
            self.addCleanup(other.close)
            real = lessons_mod._fetch_dicts
            probe: dict[str, object] = {}

            def spy(cursor):
                rows = real(cursor)
                if "attempt" not in probe:
                    probe["attempt"] = True
                    probe["in_tx"] = pruner.in_transaction
                    try:
                        other.execute("UPDATE lessons SET last_triggered_at = ?", (NOW,))
                        other.commit()
                        probe["locked"] = False
                    except sqlite3.OperationalError:
                        probe["locked"] = True
                return rows

            with mock.patch.object(lessons_mod, "_fetch_dicts", side_effect=spy):
                got = prune_stale_lessons(pruner, now_iso=NOW, apply=True)
            self.assertTrue(probe["in_tx"], "selection must run inside the write transaction")
            self.assertTrue(probe["locked"], "a concurrent writer must be blocked during selection")
            self.assertTrue(got[0]["retired"])

    def test_trigger_committed_before_apply_is_not_retired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._db(tmp)
            pruner = sqlite3.connect(path)
            other = sqlite3.connect(path)
            self.addCleanup(pruner.close)
            self.addCleanup(other.close)
            self.assertEqual(record_lesson_trigger(other, [1], triggered_at=_days_ago(1)), 1)
            self.assertEqual(prune_stale_lessons(pruner, now_iso=NOW, apply=True), [])
            self.assertEqual(pruner.execute("SELECT status FROM lessons").fetchone()[0], "approved")


class TriggerTests(DecayBase):
    def test_record_lesson_trigger_stamps_only_approved(self) -> None:
        a = self.add("a")
        p = self.add("p", status="proposed")
        n = record_lesson_trigger(self.conn, [a, a, p, "x", True], triggered_at=NOW)  # type: ignore[list-item]
        self.assertEqual(n, 1)
        row = self.conn.execute("SELECT last_triggered_at, catch_count FROM lessons WHERE lesson_id = ?", (a,)).fetchone()
        self.assertEqual(row, (NOW, 0))
        self.assertIsNone(self.conn.execute("SELECT last_triggered_at FROM lessons WHERE lesson_id = ?", (p,)).fetchone()[0])
        self.assertEqual(record_lesson_trigger(self.conn, []), 0)

    def test_increment_catch(self) -> None:
        a = self.add("a", kind="check")
        record_lesson_trigger(self.conn, [a], triggered_at=NOW, increment_catch=True)
        self.assertEqual(self.conn.execute("SELECT catch_count FROM lessons").fetchone()[0], 1)

    def test_record_trigger_works_on_legacy_db(self) -> None:
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript(LEGACY_DDL)
        conn.execute(
            "INSERT INTO lessons (repo, category, fingerprint, summary, status, created_at, updated_at) "
            "VALUES ('repo-a','general','fp','s','approved','2026-08-01T00:00:00Z','2026-08-01T00:00:00Z')"
        )
        conn.commit()
        self.assertEqual(record_lesson_trigger(conn, [1], triggered_at=NOW), 1)
        self.assertEqual(conn.execute("SELECT last_triggered_at FROM lessons").fetchone()[0], NOW)

    def test_match_lessons_default_is_read_only(self) -> None:
        self.add("a")
        got = match_lessons(self.conn, repo="repo-a", now_iso=NOW)
        self.assertEqual(len(got), 1)
        self.assertIsNone(self.conn.execute("SELECT last_triggered_at FROM lessons").fetchone()[0])

    def test_match_lessons_record_trigger_stamps(self) -> None:
        a = self.add("a")
        got = match_lessons(self.conn, repo="repo-a", now_iso=NOW, record_trigger=True)
        self.assertEqual([m["lesson_id"] for m in got], [a])
        self.assertEqual(got[0]["last_triggered_at"], NOW)
        self.assertEqual(self.conn.execute("SELECT last_triggered_at FROM lessons").fetchone()[0], NOW)


class DecayTests(DecayBase):
    def reasons(self, **kw) -> dict[str, str]:
        return {c["fingerprint"]: c["prune_reason"] for c in prune_stale_lessons(self.conn, now_iso=NOW, **kw)}

    def test_never_triggered_old_lesson_is_flagged(self) -> None:
        self.add("old", created_days=70)
        self.add("young", created_days=10)
        got = prune_stale_lessons(self.conn, now_iso=NOW)
        self.assertEqual([c["fingerprint"] for c in got], ["old"])
        self.assertEqual(got[0]["prune_reason"], "unused_for_60_days")
        self.assertEqual(got[0]["recommended_action"], "retire")
        self.assertEqual(got[0]["days_since_triggered"], 70)

    def test_recent_trigger_protects_old_lesson(self) -> None:
        self.add("recent", created_days=200, triggered_days=10)
        self.assertEqual(self.reasons(), {})

    def test_stale_trigger_is_flagged_with_days(self) -> None:
        self.add("stale", created_days=200, triggered_days=65)
        got = prune_stale_lessons(self.conn, now_iso=NOW)
        self.assertEqual(got[0]["days_since_triggered"], 65)
        self.assertEqual(got[0]["last_activity_at"], _days_ago(65))

    def test_pinned_never_flagged_or_retired(self) -> None:
        pid = self.add("pin", tier="pinned", created_days=120)
        self.assertEqual(self.reasons(), {})
        prune_stale_lessons(self.conn, now_iso=NOW, apply=True)
        self.assertEqual(self.status_of(pid), "approved")

    def test_pinned_zero_catch_check_not_retired_by_apply(self) -> None:
        pid = self.add("pinchk", kind="check", tier="pinned", created_days=120)
        got = prune_stale_lessons(self.conn, now_iso=NOW, apply=True)
        self.assertTrue(all(not c["retired"] for c in got))
        self.assertEqual(self.status_of(pid), "approved")

    def test_decay_days_is_configurable_and_validated(self) -> None:
        self.add("x", created_days=20)
        self.assertEqual(self.reasons(decay_days=14), {"x": "unused_for_14_days"})
        with self.assertRaises(ValueError):
            prune_stale_lessons(self.conn, now_iso=NOW, decay_days=0)
        with self.assertRaises(ValueError):
            prune_stale_lessons(self.conn, now_iso=NOW, check_idle_days=0)

    def test_historical_catches_do_not_exempt_from_decay(self) -> None:
        lid = self.add("caught", catches=2, created_days=200)
        self.assertEqual(self.reasons(), {"caught": "unused_for_60_days"})
        got = prune_stale_lessons(self.conn, now_iso=NOW, apply=True)
        self.assertTrue(got[0]["retired"])
        self.assertEqual(self.status_of(lid), "retired")

    def test_recent_catch_counts_as_trigger(self) -> None:
        lid = self.add("caught", kind="check", catches=0, created_days=200)
        record_lesson_catch(self.conn, lid, now_iso=_days_ago(5))
        self.assertEqual(self.reasons(), {})

    def test_triggered_check_is_not_zero_catch_flagged(self) -> None:
        self.add("chk", kind="check", created_days=100, triggered_days=5)
        self.assertEqual(self.reasons(), {})


class ApplyTests(DecayBase):
    def seed(self) -> dict[str, int]:
        return {
            "unused": self.add("unused", created_days=90),
            "perish": self.add("perish", tier="perishable", created_days=30, review_by=_days_ago(1)),
            "check": self.add("check", kind="check", created_days=80),
            "prose": self.add("prose", kind="repo_rule", created_days=30, review_by=_days_ago(1)),
            "pinned": self.add("pinned", tier="pinned", created_days=150),
            "fresh": self.add("fresh", created_days=5),
        }

    def test_dry_run_makes_zero_writes(self) -> None:
        ids = self.seed()
        before = list(self.conn.iterdump())
        changes = self.conn.total_changes
        got = prune_stale_lessons(self.conn, now_iso=NOW)
        self.assertEqual({c["fingerprint"] for c in got}, {"unused", "perish", "check", "prose"})
        self.assertTrue(all(c["retired"] is False for c in got))
        self.assertEqual(self.conn.total_changes, changes)
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertTrue(all(self.status_of(i) == "approved" for i in ids.values()))

    def test_apply_retires_actionable_and_keeps_review_due_and_pinned(self) -> None:
        ids = self.seed()
        got = prune_stale_lessons(self.conn, now_iso=NOW, apply=True)
        by_fp = {c["fingerprint"]: c for c in got}
        for fp in ("unused", "perish", "check"):
            self.assertTrue(by_fp[fp]["retired"], fp)
            self.assertEqual(self.status_of(ids[fp]), "retired")
        self.assertFalse(by_fp["prose"]["retired"])
        for fp in ("prose", "pinned", "fresh"):
            self.assertEqual(self.status_of(ids[fp]), "approved")
        self.assertEqual(
            self.conn.execute("SELECT updated_at FROM lessons WHERE lesson_id = ?", (ids["unused"],)).fetchone()[0], NOW
        )

    def test_apply_does_not_commit_callers_transaction(self) -> None:
        ids = self.seed()
        self.conn.execute("UPDATE lessons SET summary = 'dirty' WHERE lesson_id = ?", (ids["fresh"],))
        prune_stale_lessons(self.conn, now_iso=NOW, apply=True)
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.status_of(ids["unused"]), "approved")


class AutoMaintainTests(DecayBase):
    def test_recent_trigger_prevents_ttl_retirement(self) -> None:
        keep = self.add("keep", created_days=200, triggered_days=3)
        drop = self.add("drop", created_days=200)
        result = auto_maintain_lessons(self.conn, now_iso=NOW)
        self.assertEqual([r["lesson_id"] for r in result["retired_lessons"]], [drop])
        self.assertEqual(self.status_of(keep), "approved")


if __name__ == "__main__":
    unittest.main()
