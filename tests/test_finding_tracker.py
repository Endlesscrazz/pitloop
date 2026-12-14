"""Telemetry migrations and passive attribution using real Git history."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

from ocx.critic import save_critic_review
from ocx.finding_tracker import (
    CANONICAL_CATEGORIES, canonicalize_category, finding_fingerprint,
    is_non_product_path, record_review_findings, attribute_fold_churn,
    attribute_task_merge, scan_post_merge_regressions,
)
from ocx.schema import SQLITE_DDL, CriticFinding, CriticReport, ensure_telemetry_v2_schema


def finding(path="module.py", line=20, severity="blocker", **kwargs):
    return CriticFinding(severity, "runtime", path, line, kwargs.get("title", "Handle missing input"), kwargs.get("detail", "Raises on None"))


def report(*findings, **kwargs):
    return CriticReport("demo", "task", 1, "codex", "gpt", kwargs.get("base", "base"),
                        kwargs.get("head", "head"), "changes_requested",
                        tuple(f for f in findings if f.severity == "blocker"),
                        tuple(f for f in findings if f.severity == "note"),
                        "Review", 0.1, "2026-12-01T12:00:00Z")


class SchemaTests(unittest.TestCase):
    def test_legacy_migration_is_additive_idempotent_and_transactional(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        legacy = SQLITE_DDL.split("CREATE TABLE IF NOT EXISTS critic_reviews", 1)[1].split(";", 1)[0]
        for column in ("diff_chars INTEGER DEFAULT 0", "product_files INTEGER DEFAULT 0",
                       "excluded_files INTEGER DEFAULT 0", "review_mode TEXT DEFAULT 'full'",
                       "downgraded_count INTEGER DEFAULT 0"):
            legacy = legacy.replace(",\n    " + column, "")
        connection.execute("CREATE TABLE IF NOT EXISTS critic_reviews" + legacy)
        connection.execute("""INSERT INTO critic_reviews
            (project, task_id, round_num, reviewer, model, base_sha, head_sha, verdict, summary, created_at)
            VALUES ('demo', 'legacy', 1, 'codex', 'gpt', 'base', 'head', 'approve', 'old review', '2026-01-01')""")
        connection.commit()
        save_critic_review(connection, report(finding()))
        ensure_telemetry_v2_schema(connection)
        ensure_telemetry_v2_schema(connection)
        self.assertEqual(connection.execute("SELECT diff_chars, review_mode FROM critic_reviews").fetchone(), (0, "full"))
        for table in ("critic_findings", "tool_telemetry", "rollover_events", "rule_metrics"):
            self.assertIsNotNone(connection.execute("SELECT name FROM sqlite_master WHERE name = ?", (table,)).fetchone())
        connection.rollback()
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM critic_reviews").fetchone()[0], 1)

    def test_fold_novelty_migration_preserves_existing_evidence(self):
        with sqlite3.connect(":memory:") as conn:
            self.addCleanup(conn.close)
            conn.executescript(SQLITE_DDL)
            conn.execute("ALTER TABLE fold_evidence DROP COLUMN report_novelty")
            conn.execute("""INSERT INTO fold_evidence
                         (finding_id, baseline_sha, head_sha, observed_introduction, learning_eligible)
                         VALUES (1, 'base', 'head', 'persistent', 1)""")
            ensure_telemetry_v2_schema(conn)
            ensure_telemetry_v2_schema(conn)
            self.assertEqual(conn.execute(
                "SELECT observed_introduction, report_novelty FROM fold_evidence"
            ).fetchall(), [("persistent", "unknown")])

    def test_category_and_path_normalization(self):
        for category in CANONICAL_CATEGORIES:
            self.assertEqual(canonicalize_category(category), category)
        for category, expected in (("auth", "security"), ("contract", "broken_contract"),
                                   ("coverage", "missing_test"), ("migration", "data_integrity"),
                                   ("process", "verification"), (None, "runtime_defect")):
            self.assertEqual(canonicalize_category(category), expected)
        self.assertEqual(finding_fingerprint("security", "./src/../a.py", "A BUG!"),
                         finding_fingerprint("security", "a.py", "a bug"))
        for path in ("evidence/check.json", "docs/x.py", "x.snap", "x.junit.xml", "a.md", "a.rst", "a.txt", "CHANGELOG", "test-selection.list"):
            self.assertTrue(is_non_product_path(path), path)
        self.assertFalse(is_non_product_path("src/file.py"))
        self.assertFalse(is_non_product_path(None))

    def test_record_dispositions_and_idempotency(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        r = report(finding(), finding("docs/a.md"), finding("evidence/a.json", severity="note"),
                   finding("excluded.py"), finding("x.py", severity="note", detail="[auto-downgraded: excluded path] reason"))
        ids = record_review_findings(connection, 1, r, excluded_paths=("./excluded.py",))
        self.assertEqual(ids, record_review_findings(connection, 1, r))
        rows = dict(connection.execute("SELECT file_path, disposition FROM critic_findings"))
        self.assertEqual(rows, {"module.py": "pending", "docs/a.md": "process_churn", "evidence/a.json": "pending", "excluded.py": "noise_excluded", "x.py": "noise_excluded"})


class GitAttributionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        for name in ("module.py", "other.py", "untouched.py", "report.md"):
            (self.root / name).write_text("".join(f"line {i}\n" for i in range(1, 81)))
        self.base = self.commit("initial")
        self.connection = sqlite3.connect(":memory:")
        self.connection.executescript(SQLITE_DDL)
        self.addCleanup(self.connection.close)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, text=True, capture_output=True).stdout.strip()

    def commit(self, subject, *, timestamp=None):
        self.git("add", ".")
        env = dict(os.environ)
        if timestamp is not None:
            env.update(GIT_AUTHOR_DATE=timestamp.isoformat(), GIT_COMMITTER_DATE=timestamp.isoformat())
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", subject],
                       check=True, capture_output=True, env=env)
        return self.git("rev-parse", "HEAD")

    def change(self, path, line=20):
        p = self.root / path
        lines = p.read_text().splitlines()
        lines[line - 1] += " changed"
        p.write_text("\n".join(lines) + "\n")

    def test_same_line_report_novelty_and_behavior_preserve_dispositions(self):
        save_critic_review(self.connection, report(finding(title="Count is too low"), head=self.base))
        self.change("other.py")
        unreviewed = self.commit("unreviewed baseline")
        self.change("module.py")
        head = self.commit("fold")
        controls = {
            "Count is too low": ("repeat_fingerprint", "unknown"),
            "Incorrect total": ("newly_reported", "unknown"),  # persistent_reworded
            "Incorrect sum": ("newly_reported", "persistent"),
            "Empty input crashes": ("newly_reported", "introduced"),
        }
        save_critic_review(self.connection, replace(
            report(*(finding(title=title) for title in controls), head=head), round_num=2))
        self.connection.execute("UPDATE critic_findings SET disposition='fold_induced_churn' WHERE round_num=2")
        self.connection.execute(
            """INSERT INTO verifications(project,task_id,base_sha,head_sha,passed,checks_json,created_at)
               VALUES ('demo','task',?,?,1,'[]','2026-12-01')""", (self.base, head))
        ids = dict(self.connection.execute("SELECT title, finding_id FROM critic_findings WHERE round_num=2"))
        probes = {ids["Incorrect sum"]: (False, False), ids["Empty input crashes"]: (True, False)}
        for base in (self.base, unreviewed):
            attribute_fold_churn(self.connection, self.root, "demo", "task",
                                 prev_head_sha=base, curr_head_sha=head, round_num=2,
                                 behavioral_comparisons=probes if base == self.base else None)
            rows = self.connection.execute(
                "SELECT title, report_novelty, observed_introduction, edit_proximity, verification_outcome, "
                "learning_eligible, disposition FROM fold_evidence JOIN critic_findings USING(finding_id) "
                "WHERE baseline_sha=?", (base,)
            ).fetchall()
            self.assertEqual(len(rows), len(controls))
            for title, *evidence in rows:
                with self.subTest(title=title, base=base):
                    expected = controls[title] if base == self.base else ("unknown", "unknown")
                    self.assertEqual(evidence, [*expected, 1, "passed", 1, "fold_induced_churn"])

    def test_reused_title_fingerprint_never_overrides_behavioral_replay(self):
        # report_novelty comes only from baseline fingerprints; observed_introduction only from (before, after).
        states = {"replayed_regression": (True, False), "no_comparison": None, "persistent": (False, False)}
        controls = {}
        for same_title in (False, True):
            for state, probe in states.items():
                title = f"{'Reused' if same_title else 'Fresh'} title {state}"
                expected_novelty = "repeat_fingerprint" if same_title else "newly_reported"
                expected_intro = {"replayed_regression": "introduced", "no_comparison": "unknown", "persistent": "persistent"}[state]
                controls[title] = (probe, expected_novelty, expected_intro)
        reused = [title for title in controls if title.startswith("Reused")]
        save_critic_review(self.connection, report(*(finding(title=title) for title in reused), head=self.base))
        self.change("module.py")
        head = self.commit("fold")
        save_critic_review(self.connection, replace(
            report(*(finding(title=title) for title in controls), head=head), round_num=2))
        self.assertEqual(len(controls), 6)
        ids = dict(self.connection.execute("SELECT title, finding_id FROM critic_findings WHERE round_num=2"))
        probes = {ids[title]: probe for title, (probe, _, _) in controls.items() if probe is not None}
        attribute_fold_churn(self.connection, self.root, "demo", "task",
                             prev_head_sha=self.base, curr_head_sha=head, round_num=2,
                             behavioral_comparisons=probes)
        rows = {title: (novelty, intro) for title, novelty, intro in self.connection.execute(
            "SELECT title, report_novelty, observed_introduction FROM fold_evidence JOIN critic_findings USING(finding_id)")}
        self.assertEqual(len(rows), 6)
        for title, (_, novelty, intro) in controls.items():
            with self.subTest(title=title):
                self.assertEqual(rows[title], (novelty, intro))

    def test_fold_proximity_round_scope_and_git_errors(self):
        r = report(finding(line=25), finding(line=26), finding(line=None), head=self.base)
        save_critic_review(self.connection, r)
        save_critic_review(self.connection, replace(r, round_num=2))
        self.change("module.py")
        head = self.commit("fold")
        args = dict(prev_head_sha=self.base, curr_head_sha=head, round_num=1)
        self.assertEqual(attribute_fold_churn(self.connection, self.root, "demo", "task", **args), 1)
        self.assertEqual(attribute_fold_churn(self.connection, self.root, "demo", "task", **args), 0)
        args["prev_head_sha"] = "nonexistent"
        self.assertEqual(attribute_fold_churn(self.connection, self.root, "demo", "task", **args), 0)

    def test_merge_nearby_untouched_and_non_product(self):
        save_critic_review(self.connection, report(finding(), finding("other.py", 70), finding("untouched.py"), finding("report.md"), head=self.base))
        # Simulate a pending legacy documentation blocker.
        self.connection.execute("UPDATE critic_findings SET disposition = 'pending' WHERE file_path = 'report.md'")
        self.change("module.py")
        self.change("other.py")
        self.change("report.md")
        head = self.commit("implement changes")
        counts = attribute_task_merge(self.connection, self.root, "demo", "task", merged_sha=head)
        self.assertEqual(counts, {"fixed_product_bug": 1, "trivial_accepted": 1, "process_churn": 1})
        self.assertEqual(self.connection.execute("SELECT disposition FROM critic_findings WHERE file_path = 'other.py'").fetchone()[0], "pending")
        self.assertEqual(attribute_task_merge(self.connection, self.root, "demo", "task", merged_sha=head), {})

    def test_named_checks_null_line_and_regression_scan(self):
        save_critic_review(self.connection, report(finding("module.py", None), finding("untouched.py"), head=self.base))
        self.change("module.py", 70)
        head = self.commit("implementation")
        self.assertEqual(attribute_task_merge(self.connection, self.root, "demo", "task", merged_sha=head, accepted_on_named_checks=True), {"fixed_product_bug": 1, "trivial_accepted": 1})
        self.assertEqual(self.connection.execute("SELECT disposition_source FROM critic_findings WHERE file_path = 'untouched.py'").fetchone()[0], "accept_bypass")
        self.change("untouched.py")
        fix = self.commit("fix: missing guard", timestamp=datetime.now(timezone.utc) + timedelta(seconds=1))
        self.assertEqual(scan_post_merge_regressions(self.connection, self.root, "demo"), 1)
        self.assertEqual(scan_post_merge_regressions(self.connection, self.root, "demo"), 0)
        self.assertEqual(self.connection.execute("SELECT resolution_sha FROM critic_findings WHERE file_path = 'untouched.py'").fetchone()[0], fix)

    def test_git_errors_leave_merge_findings_pending(self):
        save_critic_review(self.connection, report(finding(), head=self.base))
        self.assertEqual(attribute_task_merge(self.connection, self.root, "demo", "task", merged_sha="invalid"), {})
        self.assertEqual(scan_post_merge_regressions(self.connection, self.root / "missing", "demo"), 0)

    def test_deleted_and_binary_files_are_modified(self):
        (self.root / "binary.dat").write_bytes(b"\0old")
        base = self.commit("add binary")
        save_critic_review(self.connection, report(finding("binary.dat", None), finding("module.py", 20), head=base))
        (self.root / "binary.dat").write_bytes(b"\0new")
        (self.root / "module.py").unlink()
        head = self.commit("remove obsolete code")
        self.assertEqual(attribute_task_merge(self.connection, self.root, "demo", "task", merged_sha=head), {"fixed_product_bug": 2})

    def test_revert_flags_dropped_validator_only_within_window(self):
        save_critic_review(self.connection, report(finding(), finding("other.py"), head=self.base))
        self.connection.execute("UPDATE critic_findings SET disposition = 'validator_dropped', resolved_at = datetime('now')")
        self.connection.execute("UPDATE critic_findings SET resolved_at = '2000-01-01' WHERE file_path = 'other.py'")
        self.change("module.py")
        self.change("other.py")
        self.commit("Revert failed implementation", timestamp=datetime.now(timezone.utc) + timedelta(seconds=1))
        self.assertEqual(scan_post_merge_regressions(self.connection, self.root, "demo"), 1)
        self.assertEqual(self.connection.execute("SELECT disposition FROM critic_findings WHERE file_path = 'other.py'").fetchone()[0], "validator_dropped")

    def test_merge_uses_task_base_without_review_head(self):
        self.connection.execute("""INSERT INTO tasks
            (project, task_id, repo_root, branch, base_ref, base_sha, goal, created_at, updated_at)
            VALUES ('demo', 'task', '.', 'feature', 'main', ?, 'test', 'now', 'now')""", (self.base,))
        record_review_findings(self.connection, 99, report(finding()))
        self.change("module.py")
        head = self.commit("implement guard")
        self.assertEqual(attribute_task_merge(self.connection, self.root, "demo", "task", merged_sha=head), {"fixed_product_bug": 1})

    def test_git_paths_with_spaces_and_unicode(self):
        name = "module café.py"
        (self.root / name).write_text("old\n")
        base = self.commit("add module")
        save_critic_review(self.connection, report(finding(name, 1), head=base))
        (self.root / name).write_text("new\n")
        head = self.commit("update module")
        self.assertEqual(attribute_task_merge(self.connection, self.root, "demo", "task", merged_sha=head), {"fixed_product_bug": 1})

    def test_pre_merge_fix_is_not_a_post_merge_regression(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.change("module.py")
        self.commit("fix: pre-merge guard", timestamp=now - timedelta(hours=3))
        save_critic_review(self.connection, report(finding(), head=self.base))
        self.connection.execute(
            "UPDATE critic_findings SET disposition = 'trivial_accepted', resolved_at = ?",
            ((now - timedelta(hours=1)).isoformat(),),
        )
        self.assertEqual(scan_post_merge_regressions(self.connection, self.root, "demo"), 0)
        self.assertEqual(self.connection.execute("SELECT disposition FROM critic_findings").fetchone()[0], "trivial_accepted")

    def test_resolution_commit_and_ancestors_are_excluded_despite_clock_skew(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.change("module.py")
        fix = self.commit("fix: guard", timestamp=now - timedelta(hours=1))
        self.change("other.py")
        merged = self.commit("merge candidate", timestamp=now - timedelta(hours=2))
        save_critic_review(self.connection, report(finding(line=20), finding(line=21), head=self.base))
        self.connection.execute(
            "UPDATE critic_findings SET disposition = 'trivial_accepted', resolved_at = ?, resolution_sha = ?",
            ((now - timedelta(minutes=90)).isoformat(), merged),
        )
        self.connection.execute("UPDATE critic_findings SET resolution_sha = ? WHERE line_number = 20", (fix,))
        self.assertEqual(scan_post_merge_regressions(self.connection, self.root, "demo"), 0)
        self.change("module.py")
        self.commit("fix: later regression", timestamp=now + timedelta(seconds=1))
        self.assertEqual(scan_post_merge_regressions(self.connection, self.root, "demo"), 2)

    def test_regression_commit_must_be_strictly_after_resolution(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.change("module.py")
        self.commit("fix: same-second change", timestamp=now)
        save_critic_review(self.connection, report(finding(), head=self.base))
        self.connection.execute(
            "UPDATE critic_findings SET disposition = 'trivial_accepted', resolved_at = ?",
            (now.isoformat(),),
        )
        self.assertEqual(scan_post_merge_regressions(self.connection, self.root, "demo"), 0)

    def test_superseded_review_is_ignored_by_fold_and_merge_attribution(self):
        review_id = save_critic_review(self.connection, report(finding(), head=self.base))
        self.connection.execute("UPDATE critic_reviews SET superseded = 1 WHERE review_id = ?", (review_id,))
        self.change("module.py")
        head = self.commit("fold guard")
        self.assertEqual(attribute_fold_churn(
            self.connection, self.root, "demo", "task", prev_head_sha=self.base,
            curr_head_sha=head, round_num=1,
        ), 0)
        self.assertEqual(attribute_task_merge(self.connection, self.root, "demo", "task", merged_sha=head), {})
        self.assertEqual(self.connection.execute(
            "SELECT disposition, disposition_source, resolution_sha, resolved_at FROM critic_findings",
        ).fetchone(), ("pending", None, None, None))
