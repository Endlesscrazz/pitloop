"""Lesson governance: caps, TTL, net-negative pause, path exclusion, recommended targets."""

from __future__ import annotations

import json
import sqlite3
import unittest

from ocx.lessons import (
    LESSON_TTL_DAYS,
    MAX_ACTIVE_LESSONS_PER_REPO,
    MAX_JIT_LESSONS,
    approve_lesson,
    auto_maintain_lessons,
    canonical_blocker_category,
    match_lessons,
    mine_repeated_blockers,
)
from ocx.schema import SQLITE_DDL

NOW = "2026-12-08T00:00:00Z"

FINDINGS_DDL = """CREATE TABLE critic_findings (finding_id INTEGER PRIMARY KEY AUTOINCREMENT, review_id INTEGER, project TEXT, task_id TEXT, round_num INTEGER, reviewer TEXT, model TEXT, severity TEXT, category TEXT, canonical_category TEXT, file_path TEXT, line_number INTEGER, title TEXT, fingerprint TEXT, disposition TEXT, disposition_source TEXT, resolution_sha TEXT, created_at TEXT, resolved_at TEXT);"""
RULES_DDL = """CREATE TABLE rule_metrics (rule_key TEXT, rule_kind TEXT, repo TEXT, invocations INTEGER, saves INTEGER, friction INTEGER, total_ms INTEGER, last_hit_at TEXT, status TEXT, updated_at TEXT);"""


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
        old = "2026-10-01T00:00:00Z"
        idle = self.add_lesson("idle", status="approved", created=old)
        caught = self.add_lesson("caught", status="approved", created=old, catches=2)
        pinned = self.add_lesson("pinned", status="approved", created=old, tier="pinned")
        fresh = self.add_lesson("fresh", status="approved", created="2026-12-01T00:00:00Z")
        result = auto_maintain_lessons(self.conn, now_iso=NOW)
        self.assertEqual([r["lesson_id"] for r in result["retired_lessons"]], [idle])
        status = dict(self.conn.execute("SELECT lesson_id, status FROM lessons"))
        self.assertEqual(status[idle], "retired")
        for lid in (caught, pinned, fresh):
            self.assertEqual(status[lid], "approved")
        self.assertEqual(result["active_by_repo"], {"repo-a": 3})
        self.assertEqual(result["paused_rules"], [])  # no rule_metrics table: graceful

    def test_ttl_boundary_and_custom_ttl(self) -> None:
        lid = self.add_lesson("edge", status="approved", created="2026-11-08T00:00:00Z")  # exactly 30d
        self.assertEqual(auto_maintain_lessons(self.conn, now_iso=NOW)["retired_lessons"], [])
        self.assertEqual(LESSON_TTL_DAYS, 30)
        self.assertEqual(
            [r["lesson_id"] for r in auto_maintain_lessons(self.conn, now_iso=NOW, ttl_days=7)["retired_lessons"]], [lid])

    def test_net_negative_rules_are_paused(self) -> None:
        self.conn.executescript(RULES_DDL)
        rows = [
            ("neg", 5, 1, 4, "active"),        # paused
            ("few", 4, 0, 9, "active"),        # below min invocations
            ("good", 10, 8, 2, "active"),      # net positive
            ("tie", 10, 3, 3, "active"),       # tie is not negative
            ("done", 10, 0, 9, "retired"),     # not active
        ]
        for key, inv, saves, friction, status in rows:
            self.conn.execute(
                "INSERT INTO rule_metrics (rule_key, rule_kind, repo, invocations, saves, friction, status) "
                "VALUES (?, 'hook', 'repo-a', ?, ?, ?, ?)", (key, inv, saves, friction, status))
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
        self.conn.executescript(FINDINGS_DDL)
        for task in ("t1", "t2"):
            self.add_review(task, [self.finding("Zzz real defect in parser", "runtime_defect"),
                                   self.finding("Aaa churn finding", "runtime_defect", "src/b.py")])
        rows = [("t1", "Zzz real defect in parser", "fixed_product_bug"),
                ("t2", "Zzz real defect in parser", "fixed_product_bug"),
                ("t1", "Aaa churn finding", "fold_induced_churn"),
                ("t2", "Aaa churn finding", "noise_excluded")]
        for task, title, disp in rows:
            self.conn.execute(
                "INSERT INTO critic_findings (project, task_id, severity, title, disposition) "
                "VALUES ('repo-a', ?, 'blocker', ?, ?)", (task, title, disp))
        self.conn.commit()
        proposals = mine_repeated_blockers(self.conn, now_iso=NOW)
        self.assertEqual(len(proposals), 1)
        self.assertIn("real defect", proposals[0]["summary"])
        self.assertEqual(proposals[0]["fixed_product_bug_tasks"], 2)

    def test_fixed_bug_clusters_sort_first(self) -> None:
        self.conn.executescript(FINDINGS_DDL)
        for task in ("t1", "t2"):
            self.add_review(task, [self.finding("Aaa plain issue", "runtime_defect"),
                                   self.finding("Zzz fixed issue", "security")])
            self.conn.execute(
                "INSERT INTO critic_findings (project, task_id, severity, title, disposition) "
                "VALUES ('repo-a', ?, 'blocker', 'Zzz fixed issue', 'fixed_product_bug')", (task,))
        self.conn.commit()
        proposals = mine_repeated_blockers(self.conn, now_iso=NOW)
        self.assertEqual(proposals[0]["fixed_product_bug_tasks"], 2)
        self.assertEqual(proposals[1]["fixed_product_bug_tasks"], 0)


if __name__ == "__main__":
    unittest.main()
