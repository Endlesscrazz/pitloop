"""Insights engine: five sections on a rich Telemetry v2 DB and on a legacy DB."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import io
import json
from contextlib import closing, redirect_stdout
import tempfile
import time
import unittest

from ocx.insights import build_insights_report, render_insights_text
from ocx.schema import SQLITE_DDL, ensure_telemetry_v2_schema

NOW = "2026-12-08T12:00:00Z"


def _legacy_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(SQLITE_DDL)
    return conn


def _v2_db() -> sqlite3.Connection:
    conn = _legacy_db()
    ensure_telemetry_v2_schema(conn)
    return conn


def _task(conn, task_id, *, tier=2, state="archived", project="proj", start="2026-12-07T08:00:00Z",
          end="2026-12-07T10:00:00Z", transitions=()):
    conn.execute(
        "INSERT INTO tasks (project, task_id, repo_root, branch, base_ref, goal, tier, state, "
        "created_at, updated_at, started_at, completed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (project, task_id, "/r", "b", "main", "g", tier, state, start, end, start, end),
    )
    for to_state, ts, source in transitions:
        conn.execute(
            "INSERT INTO task_events (project, task_id, from_state, to_state, source, created_at) "
            "VALUES (?,?,?,?,?,?)", (project, task_id, None, to_state, source, ts),
        )


def _review(conn, task_id, round_num, verdict, *, reviewer="codex", model="family-x", project="proj",
            v2=None, ts="2026-12-07T09:00:00Z"):
    conn.execute(
        "INSERT INTO critic_reviews (project, task_id, round_num, reviewer, model, base_sha, head_sha, "
        "verdict, summary, created_at) VALUES (?,?,?,?,?,'b','h',?,'s',?)",
        (project, task_id, round_num, reviewer, model, verdict, ts),
    )
    if v2:
        conn.execute(
            "UPDATE critic_reviews SET diff_chars=?, product_files=?, excluded_files=?, downgraded_count=? "
            "WHERE review_id = last_insert_rowid()", v2,
        )


def _finding(conn, task_id, disposition, *, severity="blocker", reviewer="codex", model="family-x"):
    conn.execute(
        "INSERT INTO critic_findings (project, task_id, round_num, reviewer, model, severity, title, "
        "disposition, created_at) VALUES ('proj',?,1,?,?,?,'t',?,'2026-12-07T09:30:00Z')",
        (task_id, reviewer, model, severity, disposition),
    )


def _rich_db() -> sqlite3.Connection:
    conn = _v2_db()
    for i in range(4):
        tid = f"t{i}"
        _task(conn, tid, transitions=[
            ("running", "2026-12-07T08:00:00Z", "cli"),
            ("needs_you", "2026-12-07T08:30:00Z", "hook"),   # coding 30m
            ("running", "2026-12-07T09:30:00Z", "cli"),      # human_wait 60m
            ("reviewing", "2026-12-07T09:40:00Z", "cli"),    # coding 10m
            ("archived", "2026-12-07T10:00:00Z", "queue"),   # review 20m
        ])
        _review(conn, tid, 1, "approve", v2=(500, 1, 4, 1))
    _task(conn, "t4", tier=1, state="failed", transitions=[("running", "2026-12-07T08:00:00Z", "cli")])
    _review(conn, "t4", 1, "changes_requested", v2=(9000, 3, 3, 0))
    for rnd in (2, 3):
        _review(conn, "t4", rnd, "changes_requested", v2=(9000, 3, 3, 0))
    for _ in range(6):
        _finding(conn, "t4", "noise_excluded")
    for _ in range(3):
        _finding(conn, "t4", "fold_induced_churn")
    _finding(conn, "t4", "fixed_product_bug")
    _finding(conn, "t4", "missed_real_defect", severity="note")
    conn.execute(
        "INSERT INTO token_turns (turn_key, harness, session_id, ts, project, role, model, input_tokens, "
        "cache_create_tokens, cache_read_tokens, output_tokens, total_tokens) "
        "VALUES ('k1','claude','s','2026-12-07T09:00:00Z','proj','planner','opus-family',100000,50000,10000,20000,180000)")
    conn.execute(
        "INSERT INTO token_turns (turn_key, harness, session_id, ts, project, role, model, input_tokens, "
        "cache_create_tokens, cache_read_tokens, output_tokens, total_tokens) "
        "VALUES ('k2','codex','s2','2026-12-07T09:00:00Z','proj','executor','gpt-family',1000,0,0,500,1500)")
    conn.execute("INSERT INTO tool_telemetry VALUES ('a','claude','s','2026-12-07T09:00:00Z','proj','t0','Bash','wait_poll',30,10,100)")
    conn.execute("INSERT INTO tool_telemetry VALUES ('b','claude','s','2026-12-07T09:00:00Z','proj','t0','Read','read',10,5000,50)")
    # lessons + rules
    for i in range(11):
        conn.execute(
            "INSERT INTO lessons (repo, category, fingerprint, kind, summary, status, tier, catch_count, created_at, updated_at) "
            "VALUES ('repo-a','runtime_defect',?, 'check', ?, 'approved','aging',?, '2026-10-01T00:00:00Z','2026-10-01T00:00:00Z')",
            (f"fp{i}", f"lesson {i}", 1 if i == 0 else 0),
        )
    conn.execute("INSERT INTO rule_metrics VALUES ('r1','hook','repo-a',8,1,5,0,NULL,'active','2026-12-08T00:00:00Z')")
    conn.execute("INSERT INTO rule_metrics VALUES ('r2','hook','repo-a',2,0,9,0,NULL,'active','2026-12-08T00:00:00Z')")
    conn.commit()
    return conn


class InsightsV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = _rich_db()
        self.addCleanup(self.conn.close)
        self.report = build_insights_report(self.conn, since_days=7, now_iso=NOW)

    def test_time_and_friction(self) -> None:
        t = self.report["time_and_friction"]
        self.assertEqual((t["tasks_total"], t["tasks_final_merged"]), (5, 0))
        self.assertEqual(t["median_wall_sec"], 7200.0)
        self.assertEqual(t["phase_medians_sec"]["human_wait"], 3600.0)
        self.assertEqual(t["phase_medians_sec"]["review"], 1200.0)
        self.assertEqual(t["phase_medians_sec"]["coding"], 2400.0)
        self.assertEqual(t["attention_requests_per_task"], 0.8)

    def test_tokens_and_cost(self) -> None:
        k = self.report["tokens_and_cost"]
        self.assertEqual(k["total_tokens"], 181500)
        self.assertAlmostEqual(k["cache_hit_ratio"], round(10000 / 161000, 4))
        self.assertGreater(k["weighted_cost_usd"], 0)
        self.assertEqual(set(k["by_role"]), {"planner", "executor"})
        self.assertEqual(set(k["by_harness"]), {"claude", "codex"})
        self.assertEqual(k["tool_buckets"]["wait_poll"]["calls"], 30)

    def test_review_health(self) -> None:
        r = self.report["review_health"]
        self.assertEqual(r["total_reviews"], 7)
        self.assertEqual(r["first_pass_approve_rate"], 0.8)
        self.assertEqual(r["round3_plus_rate"], 0.2)
        self.assertEqual(r["fold_induced_churn"], 3)
        self.assertEqual(r["missed_real_defect"], 1)
        self.assertEqual(r["downgraded_total"], 4)
        self.assertEqual(r["resolution_rate"], round(1 / 7, 4))
        self.assertEqual(r["false_block_rate"], round(6 / 7, 4))
        self.assertIn("codex/family-x", r["by_critic"])
        self.assertFalse([k for k in r if k.startswith("_")])

    def test_recommendations_are_data_backed_and_capped(self) -> None:
        recs = self.report["recommendations"]
        codes = [rec["code"] for rec in recs]
        self.assertLessEqual(len(recs), 5)
        self.assertNotIn("high_review_churn", codes)  # Historical proximity labels cannot trigger advice.
        for expected in ("high_false_block_rate", "high_human_wait"):
            self.assertIn(expected, codes)
        for rec in recs:
            self.assertEqual(set(rec), {"code", "severity", "title", "evidence", "action"})
        self.assertIn("low_cache_hit", codes)  # 6% cache hit over 181k tokens

    def test_all_thresholded_rules_fire_on_their_data(self) -> None:
        conn = _v2_db()
        self.addCleanup(conn.close)
        for i in range(4):
            _task(conn, f"t{i}")
            _review(conn, f"t{i}", 1, "approve", v2=(100, 1, 9, 0))
        conn.execute(
            "INSERT INTO token_turns (turn_key, harness, session_id, ts, project, role, model, input_tokens, "
            "cache_create_tokens, cache_read_tokens, output_tokens, total_tokens) "
            "VALUES ('k','claude','s','2026-12-07T09:00:00Z','proj','executor','sonnet-family',200000,0,0,0,200000)")
        conn.execute("INSERT INTO tool_telemetry VALUES ('a','c','s','2026-12-07T09:00:00Z','proj','t0','Bash','wait_poll',50,1,1)")
        conn.execute("INSERT INTO tool_telemetry VALUES ('b','c','s','2026-12-07T09:00:00Z','proj','t0','Read','read',10,1,1)")
        conn.commit()
        codes = {r["code"] for r in build_insights_report(conn, now_iso=NOW)["recommendations"]}
        self.assertEqual(codes, {"evidence_bloat", "over_tiering", "low_cache_hit", "wait_poll_waste"})

    def test_bloat_audit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            big, small = Path(td, "big.md"), Path(td, "small.md")
            big.write_text("x\n" * 20)
            small.write_text("x\n" * 3)
            audit = build_insights_report(self.conn, now_iso=NOW, managed_files=[big, small, Path(td, "gone.md")])["bloat_audit"]
        self.assertEqual(audit["active_lessons_by_repo"], {"repo-a": 11})
        self.assertEqual(audit["over_cap_repos"], ["repo-a"])
        self.assertEqual(len(audit["stale_lesson_candidates"]), 11)
        self.assertEqual([r["rule_key"] for r in audit["net_negative_rules"]], ["r1"])
        budgets = {Path(b["path"]).name: b for b in audit["managed_file_budgets"]}
        self.assertTrue(budgets["big.md"]["over_budget"])
        self.assertFalse(budgets["small.md"]["over_budget"])
        self.assertIsNone(budgets["gone.md"]["lines"])

    def test_window_and_project_filters(self) -> None:
        self.assertEqual(build_insights_report(self.conn, now_iso="2027-03-01T00:00:00Z")["time_and_friction"]["tasks_total"], 0)
        self.assertEqual(build_insights_report(self.conn, now_iso=NOW, project="other")["time_and_friction"]["tasks_total"], 0)

    def test_render_text(self) -> None:
        text = render_insights_text(self.report)
        for heading in ("Time & friction", "Tokens & cost", "Review health", "Recommendations"):
            self.assertIn(heading, text)
        self.assertNotIn("Bloat & cleanup audit", text)
        self.assertLess(len(text.splitlines()), 40)
        full = render_insights_text(build_insights_report(self.conn, now_iso=NOW), include_prune=True)
        self.assertIn("Bloat & cleanup audit", full)
        self.assertIn("over cap: repo-a", full)

    def test_fast(self) -> None:
        started = time.perf_counter()
        build_insights_report(self.conn, now_iso=NOW)
        self.assertLess((time.perf_counter() - started) * 1000, 100)


class InsightsRegressionTests(unittest.TestCase):
    def test_legacy_token_turns_without_superseded(self) -> None:
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript(
            "CREATE TABLE token_turns (turn_key TEXT PRIMARY KEY, harness TEXT, session_id TEXT, ts TEXT, "
            "project TEXT, task_id TEXT, role TEXT, model TEXT, input_tokens INTEGER, cache_create_tokens INTEGER, "
            "cache_read_tokens INTEGER, output_tokens INTEGER, reasoning_tokens INTEGER, total_tokens INTEGER);"
            "INSERT INTO token_turns VALUES ('k','claude','s','2026-12-07T09:00:00Z','proj','t','executor','sonnet-family',10,0,5,5,0,20);"
        )
        report = build_insights_report(conn, now_iso=NOW)
        self.assertEqual(report["tokens_and_cost"]["total_tokens"], 20)

    def test_superseded_token_turns_are_skipped_when_column_exists(self) -> None:
        conn = _legacy_db()
        self.addCleanup(conn.close)
        for key, sup in (("a", 0), ("b", 1)):
            conn.execute(
                "INSERT INTO token_turns (turn_key, superseded, harness, session_id, ts, role, model, total_tokens) "
                "VALUES (?,?,'claude','s','2026-12-07T09:00:00Z','executor','m',100)", (key, sup))
        self.assertEqual(build_insights_report(conn, now_iso=NOW)["tokens_and_cost"]["total_tokens"], 100)

    def test_clean_and_archive_cannot_grant_final_credit(self) -> None:
        conn = _legacy_db()
        self.addCleanup(conn.close)
        for tid, source in (("a", "clean:merged"), ("b", "queue"), ("c", "cli"), ("d", "clean")):
            _task(conn, tid, transitions=[("running", "2026-12-07T08:00:00Z", "cli"),
                                          ("archived", "2026-12-07T10:00:00Z", source)])
        report = build_insights_report(conn, now_iso=NOW)
        self.assertEqual((report["time_and_friction"]["tasks_total"], report["time_and_friction"]["tasks_final_merged"]), (4, 0))

    def test_round2_in_window_is_not_first_pass(self) -> None:
        conn = _legacy_db()
        self.addCleanup(conn.close)
        _task(conn, "late")
        _review(conn, "late", 1, "changes_requested", ts="2026-11-01T09:00:00Z")   # before cutoff
        _review(conn, "late", 2, "approve", ts="2026-12-07T09:00:00Z")
        _task(conn, "clean")
        _review(conn, "clean", 1, "approve", ts="2026-12-07T09:00:00Z")
        review = build_insights_report(conn, now_iso=NOW)["review_health"]
        self.assertEqual(review["total_reviews"], 2)
        self.assertEqual(review["first_pass_approve_rate"], 1.0)  # only the genuine round-1 task counts
        only_late = sqlite3.connect(":memory:")
        self.addCleanup(only_late.close)
        only_late.executescript(SQLITE_DDL)
        _task(only_late, "late")
        _review(only_late, "late", 2, "approve", ts="2026-12-07T09:00:00Z")
        self.assertIsNone(build_insights_report(only_late, now_iso=NOW)["review_health"]["first_pass_approve_rate"])

    def test_findings_of_superseded_reviews_are_excluded(self) -> None:
        conn = _v2_db()
        self.addCleanup(conn.close)
        _task(conn, "t")
        _review(conn, "t", 1, "changes_requested")
        _review(conn, "t", 2, "changes_requested")
        conn.execute("UPDATE critic_reviews SET superseded = 1 WHERE round_num = 1")
        for review_id, disposition in ((1, "noise_excluded"), (1, "noise_excluded"), (2, "fixed_product_bug")):
            conn.execute(
                "INSERT INTO critic_findings (review_id, project, task_id, round_num, reviewer, model, severity, title, "
                "disposition, created_at) VALUES (?, 'proj','t',1,'codex','family-x','blocker','x',?,'2026-12-07T09:30:00Z')",
                (review_id, disposition))
        review = build_insights_report(conn, now_iso=NOW)["review_health"]
        self.assertEqual(review["resolution_rate"], 1.0)
        self.assertEqual(review["false_block_rate"], 0.0)
        self.assertEqual(review["by_critic"]["codex/family-x"]["resolved_blockers"], 1)


class InsightsLegacyTests(unittest.TestCase):
    def test_legacy_db_degrades_gracefully(self) -> None:
        conn = _legacy_db()
        self.addCleanup(conn.close)
        _task(conn, "t0", transitions=[("running", "2026-12-07T08:00:00Z", "cli"), ("archived", "2026-12-07T10:00:00Z", "queue")])
        _review(conn, "t0", 1, "approve")
        conn.commit()
        report = build_insights_report(conn, now_iso=NOW)
        self.assertEqual(report["time_and_friction"]["tasks_final_merged"], 0)
        self.assertEqual(report["review_health"]["total_reviews"], 1)
        self.assertEqual(report["review_health"]["first_pass_approve_rate"], 1.0)
        self.assertIsNone(report["review_health"]["resolution_rate"])
        self.assertEqual(report["review_health"]["downgraded_total"], 0)
        self.assertEqual(report["tokens_and_cost"]["tool_buckets"], {})
        self.assertEqual(report["bloat_audit"]["net_negative_rules"], [])
        self.assertEqual(report["recommendations"], [])
        text = render_insights_text(report, include_prune=True)
        self.assertIn("none: no threshold crossed", text)

    def test_empty_database_without_tables(self) -> None:
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        report = build_insights_report(conn, now_iso=NOW)
        self.assertEqual(report["time_and_friction"]["tasks_total"], 0)
        self.assertTrue(render_insights_text(report, include_prune=True))


class MeasurementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "metrics.db"
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        conn.executescript(SQLITE_DDL)
        _task(conn, "a", transitions=[("needs_you", NOW, "wave_merge"), ("archived", NOW, "clean")])
        _task(conn, "b")
        conn.commit()
        self.receipt = dict(kind="integration", event_id="merge", destination_ref="main",
                            destination_sha="a"*40, changes={"a": "one", "b": "two"},
                            action_id="accept", approval="reviewed")
        self.check = dict(self.receipt, kind="verification", event_id="pass", check="tests",
                          passed=True, independent=True)

    def report(self, *events):
        from ocx import cli
        args = ["--db", str(self.db), "--state-out", str(self.db.with_suffix(".json")),
                "insights", "--project", "proj", "--since", "2020-01-01", "--json", "--no-sync"]
        for event in events:
            args.extend(["--record", json.dumps({"batch_id": "squash", **event})])
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(args), 0)
        return json.loads(output.getvalue())["report"]["time_and_friction"]

    def ratios(self, report, actions, minutes):
        self.assertEqual(report["human_interventions_per_final_merge"], actions)
        self.assertEqual(report["active_human_minutes_per_final_merge"], minutes)

    def test_candidate_attempts_and_abandonment_are_separate(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE tasks SET attempt_id=2 WHERE task_id='a'")
        grade = dict(kind="candidate", task_id="a", event_id="grade", attempt_id=2,
                     candidate_sha="f"*40, check="held-out", independent=True, passed=True)
        report = self.report(grade, grade, dict(kind="abandon", task_id="a", event_id="close"))
        self.assertEqual((report["tasks_started"], report["attempts_started"]), (2, 3))
        self.assertEqual((report["tasks_verified"], report["attempts_verified"]), (1, 1))
        self.assertEqual((report["tasks_final_merged"], report["tasks_abandoned"], report["tasks_unresolved"]),
                         (0, 1, 1))

    def test_reject_nonindependent_and_wrong_destination(self):
        from ocx.insights import record_measurement
        with closing(sqlite3.connect(self.db)) as conn, conn:
            for event in (dict(self.check, independent=False), dict(self.receipt, destination_ref="wave/dev"),
                          dict(self.receipt, destination_sha="HEAD")):
                with self.assertRaises(ValueError):
                    record_measurement(conn, "proj", dict(event, batch_id="test"))
        report = self.report(self.receipt, dict(self.check, destination_sha="b"*40))
        self.assertEqual(report["tasks_final_merged"], 0)
        failed = dict(self.check, event_id="failed", passed=False)
        self.assertEqual(self.report(failed)["tasks_final_merged"], 0)

    def test_attention_window_excludes_old_and_future_actions_and_clips_intervals(self):
        from ocx.insights import record_measurement
        with closing(sqlite3.connect(self.db)) as conn:
            def record(**event):
                record_measurement(conn, "proj", dict(batch_id="squash", **event))

            record(**dict(self.receipt, approved_at="2026-12-09T12:00:00Z"))
            record(**self.check)
            record(kind="coverage", event_id="coverage", action_coverage="complete", interval_coverage="complete")
            for label, time in (("old", "2026-12-07T11:00:00Z"), ("inside", "2026-12-08T10:00:00Z"),
                                ("future", "2026-12-08T13:00:00Z")):
                record(kind="action", event_id=label, action_id=label, action="reply")
                conn.execute("UPDATE measurement_events SET created_at=? WHERE event_id=?", (time, label))
            record(kind="interval", actor="one", event_id="left",
                   start="2026-12-07T11:58:00Z", end="2026-12-07T12:03:00Z")
            record(kind="interval", actor="one", event_id="right",
                   start="2026-12-08T11:58:00Z", end="2026-12-08T12:03:00Z")
            record(kind="interval", actor="one", event_id="outside",
                   start="2026-12-08T13:00:00Z", end="2026-12-08T14:00:00Z")
            conn.execute("UPDATE tasks SET created_at='2026-12-07T13:00:00Z'")
            report = build_insights_report(conn, since_days=1, now_iso=NOW)
            self.ratios(report["time_and_friction"], 1, 5)

    def test_generic_change_id_is_scoped_to_task_across_rebase(self):
        changes = {"a": "fix", "b": "fix"}
        for sha in ("a"*40, "b"*40):
            receipt = dict(self.receipt, changes=changes, destination_sha=sha, event_id="merge-" + sha)
            check = dict(self.check, changes=changes, destination_sha=sha, event_id="check-" + sha)
            report = self.report(receipt, check, check)
            self.assertEqual((report["tasks_final_merged"], report["final_merge_count"]), (2, 1))

    def test_partial_squash_replay_changed_sha(self):
        report = self.report(self.receipt)
        self.assertEqual(report["tasks_wave_integrated"], 1)
        self.assertEqual(report["tasks_final_merged"], 0)
        self.assertEqual(report["tasks_destination_integrated"], 2)
        self.ratios(report, None, None)
        partial = dict(self.check, changes={"a": "one"})
        self.assertEqual(self.report(partial, partial)["tasks_final_merged"], 1)
        new = dict(self.receipt, event_id="replace", destination_sha="b"*40)
        self.assertEqual(self.report(new, self.receipt, partial)["tasks_final_merged"], 0)
        recheck = dict(self.check, event_id="recheck", destination_sha="b"*40)
        self.assertEqual(self.report(recheck)["tasks_final_merged"], 2)

    def test_unknown_approval_and_incomplete_cohort(self):
        report = self.report(self.receipt, self.check)
        self.ratios(report, "unknown", "unknown")
        self.assertEqual((report["final_merge_count"], report["verified_changes_per_merge"]), (1, 2))
        self.assertEqual(report["automated_needs_you_events"], 1)
        observer = dict(event_id="observer", kind="action", action="approval", action_id="accept")
        coverage = dict(event_id="observe", kind="coverage", action_coverage="complete")
        self.ratios(self.report(observer, coverage), 1, "unknown")
        permission = dict(event_id="policy", kind="policy_permission", run_id="test", permission="allowed")
        self.assertEqual(self.report(permission)["human_interventions"], 1)
        run = dict(event_id="run", kind="action", action="manual_run_start", run_id="test", action_id="start")
        outcome = dict(event_id="end", kind="run_outcome", run_id="test", outcome="passed")
        self.assertEqual(self.report(run, outcome)["human_interventions"], 2)
        other = dict(self.receipt, batch_id="other", changes={"b": "two"}, event_id="other")
        self.ratios(self.report(other, dict(self.check, batch_id="other", event_id="check2")), "unknown", "unknown")

    def test_timing_only(self):
        interval = dict(event_id="time", kind="interval", actor="one", start=NOW, end="2026-12-08T12:04:00Z")
        coverage = dict(event_id="observe", kind="coverage", interval_coverage="complete")
        self.ratios(self.report(self.receipt, self.check, interval, coverage), "unknown", 4)
        self.ratios(self.report(dict(interval, event_id="overlap"),
                                dict(interval, event_id="another", actor="two")), "unknown", 8)
        incomplete = dict(kind="coverage", batch_id="failed", event_id="partial", interval_coverage="incomplete")
        self.ratios(self.report(dict(kind="assignment", batch_id="failed", event_id="extra", task_id="a"),
                                incomplete), "unknown", "unknown")

    def test_explicit_zero(self):
        receipt = dict(self.receipt, approved_at="2019-01-01T00:00:00Z")
        coverage = dict(event_id="both", kind="coverage", action_coverage="complete", interval_coverage="complete")
        self.ratios(self.report(receipt, self.check, coverage), 0, 0)


if __name__ == "__main__":
    unittest.main()
