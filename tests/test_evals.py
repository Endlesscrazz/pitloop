"""Critic calibration: finding-level rates and legacy fallback."""

from __future__ import annotations

import sqlite3
import unittest

from ocx.evals import calibrate_critic, evaluate_harness_suite
from tests.test_outcomes import seed_verified
from ocx.schema import SQLITE_DDL, ensure_telemetry_v2_schema


def _db(with_findings: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(SQLITE_DDL)
    if with_findings:
        ensure_telemetry_v2_schema(conn)
    else:
        conn.execute("DROP TABLE critic_findings")
    return conn


def _finding(conn, disposition, *, reviewer="alpha", model="m1", severity="blocker", project="p"):
    conn.execute(
        "INSERT INTO critic_findings (project, task_id, round_num, reviewer, model, severity, title, disposition, created_at) "
        "VALUES (?, 't', 1, ?, ?, ?, 'x', ?, '2026-12-07T09:00:00Z')", (project, reviewer, model, severity, disposition))


class FindingCalibrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = _db()
        self.addCleanup(self.conn.close)

    def test_rates_per_reviewer_and_model(self) -> None:
        for _ in range(4):
            _finding(self.conn, "fixed_product_bug")
        _finding(self.conn, "trivial_accepted")
        _finding(self.conn, "noise_excluded")
        _finding(self.conn, "fold_induced_churn")
        _finding(self.conn, "process_churn")
        _finding(self.conn, "pending")                       # unresolved: ignored
        _finding(self.conn, "validator_dropped")             # resolved but neither true nor false block
        _finding(self.conn, "missed_real_defect", severity="note")
        for _ in range(2):
            _finding(self.conn, "noise_excluded", reviewer="beta", model="m2")
        self.conn.commit()
        report = calibrate_critic(self.conn)
        alpha = report["by_reviewer"]["alpha"]
        self.assertEqual(alpha["resolved_blockers"], 9)
        self.assertEqual(alpha["fixed_product_bug"], 4)
        self.assertEqual(alpha["resolution_rate"], round(4 / 9, 4))
        self.assertEqual(alpha["false_block_count"], 4)
        self.assertEqual(alpha["false_block_rate"], round(4 / 9, 4))
        self.assertEqual(alpha["fold_induced_churn"], 1)
        self.assertEqual(alpha["missed_real_defect"], 1)
        self.assertEqual(report["by_model"]["m1"]["resolved_blockers"], 9)
        beta = report["by_reviewer"]["beta"]
        self.assertEqual((beta["resolution_rate"], beta["false_block_rate"]), (0.0, 1.0))
        self.assertEqual(report["overall"]["resolved_blockers"], 11)
        self.assertTrue(report["finding_level"])
        # Legacy confusion keys survive next to the new ones.
        self.assertIn("cohens_kappa", report["overall"])
        self.assertIn("tp_approved_merged", alpha)

    def test_project_filter(self) -> None:
        _finding(self.conn, "fixed_product_bug", project="p")
        _finding(self.conn, "noise_excluded", project="q")
        self.conn.commit()
        self.assertEqual(calibrate_critic(self.conn, project="q")["overall"]["resolved_blockers"], 1)
        self.assertEqual(calibrate_critic(self.conn, project="q")["overall"]["resolution_rate"], 0.0)

    def test_findings_of_superseded_reviews_are_excluded(self) -> None:
        for round_num in (1, 2):
            self.conn.execute(
                "INSERT INTO critic_reviews (project, task_id, round_num, reviewer, model, base_sha, head_sha, "
                "verdict, summary, created_at, superseded) VALUES ('p','t',?,'alpha','m1','b','h',"
                "'changes_requested','s','2026-12-07T09:00:00Z',?)", (round_num, 1 if round_num == 1 else 0))
        for review_id, disposition in ((1, "noise_excluded"), (1, "noise_excluded"), (2, "fixed_product_bug")):
            self.conn.execute(
                "INSERT INTO critic_findings (review_id, project, task_id, round_num, reviewer, model, severity, title, disposition, created_at) "
                "VALUES (?, 'p','t',1,'alpha','m1','blocker','x',?,'2026-12-07T09:00:00Z')", (review_id, disposition))
        self.conn.commit()
        alpha = calibrate_critic(self.conn)["by_reviewer"]["alpha"]
        self.assertEqual((alpha["resolved_blockers"], alpha["resolution_rate"], alpha["false_block_rate"]), (1, 1.0, 0.0))

    def test_findings_without_review_link_columns_still_count(self) -> None:
        legacy = sqlite3.connect(":memory:")
        self.addCleanup(legacy.close)
        legacy.executescript(
            "CREATE TABLE critic_findings (project TEXT, task_id TEXT, reviewer TEXT, model TEXT, severity TEXT, disposition TEXT);"
            "INSERT INTO critic_findings VALUES ('p','t','alpha','m1','blocker','fixed_product_bug');")
        self.assertEqual(calibrate_critic(legacy)["overall"]["resolved_blockers"], 1)

    def test_legacy_fallback_without_resolved_rows(self) -> None:
        _finding(self.conn, "pending")
        self.conn.commit()
        for conn in (self.conn, _db(with_findings=False)):
            report = calibrate_critic(conn)
            self.assertNotIn("finding_level", report)
            self.assertNotIn("resolution_rate", report["overall"])
            self.assertEqual(report["overall"]["n_tasks"], 0)
            self.assertIn("false_block_rate", report["overall"])  # legacy verdict-based key kept
            self.assertEqual(report["by_reviewer"], {})

    def test_database_without_any_tables(self) -> None:
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        self.assertEqual(calibrate_critic(conn)["by_model"], {})


class HarnessOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.conn = _db()
        self.addCleanup(self.conn.close)

    def task(self, tid, *, tier=2, state="ready_to_merge", verified=False, lane="claude"):
        self.conn.execute("""INSERT INTO tasks
            (project,task_id,repo_root,branch,base_ref,goal,tier,state,executor,created_at,updated_at)
            VALUES ('p',?,'/missing','b','main','g',?,?,?, '2026-12-01', '2026-12-01')""", (tid,tier,state,lane))
        if verified:
            seed_verified(self.conn, 'p', tid)

    def test_ready_without_durable_approval_has_no_empirical_score(self):
        self.task('bare')
        report = evaluate_harness_suite(self.conn, harnesses=['claude'])
        row = report['scorecard'][0]
        self.assertIsNone(report['winner'])
        self.assertEqual((row['pending_count'],row['resolved_count']), (1,0))
        for field in ('pass_rate','first_pass_rate','composite_score'):
            self.assertIsNone(row[field])

    def test_tier_one_pass_has_no_reviewer_grade(self):
        self.task('small', tier=1, verified=True)
        row = evaluate_harness_suite(self.conn, harnesses=['claude'])['scorecard'][0]
        self.assertEqual(row['pass_rate'], 1.0)
        self.assertIsNone(row['first_pass_rate'])

    def test_mixed_tiers_use_neutral_prior_for_absent_reviewer_grade(self):
        for i in range(3):
            self.task(f'small-{i}', tier=1, lane='codex', verified=True)
            self.task(f'reviewed-{i}', tier=2, lane='claude', verified=True)
        report = evaluate_harness_suite(self.conn, harnesses=['claude', 'codex'])
        by_h = {row['harness']: row for row in report['scorecard']}
        self.assertIsNone(by_h['codex']['first_pass_rate'])
        self.assertEqual(by_h['codex']['pass_rate'], 1.0)
        self.assertEqual(by_h['codex']['composite_score'], 0.775)
        self.assertEqual(by_h['claude']['first_pass_rate'], 1.0)
        self.assertEqual(by_h['claude']['composite_score'], 0.925)

    def test_reviewed_failure_stays_in_both_resolved_denominators(self):
        self.task('pass', verified=True)
        self.task('failed', state='failed', verified=True)
        self.conn.execute("UPDATE critic_reviews SET verdict='changes_requested' WHERE task_id='failed'")
        self.task('pending')
        row = evaluate_harness_suite(self.conn, harnesses=['claude'])['scorecard'][0]
        self.assertEqual((row['verified_passes'],row['failures'],row['pending_count']), (1,1,1))
        self.assertEqual((row['pass_rate'],row['first_pass_rate']), (0.5,0.5))
        self.assertEqual(row['coverage'], 2/3)


if __name__ == "__main__":
    unittest.main()
