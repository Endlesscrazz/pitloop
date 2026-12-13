"""Historical route scoring and evidence-based rule audit tests."""

import json
import sqlite3
import unittest

from ocx.router import audit_rules, suggest_route
from ocx.schema import OcxConfig, SQLITE_DDL
from ocx.shunt import record_shunt_event
from tests.test_outcomes import seed_verified


NOW = "2026-12-01T12:00:00Z"


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)
        self.connection.executescript(SQLITE_DDL)
        self.sequence = 0

    def task(self, task_id=None, *, project="repo-alpha", executor="claude", state="ready_to_merge", rounds=1, tier=2):
        self.sequence += 1
        task_id = task_id or f"task-{self.sequence:03d}"
        self.connection.execute("""INSERT INTO tasks
            (project, task_id, repo_root, branch, base_ref, goal, executor, state, review_rounds, tier, created_at, updated_at)
            VALUES (?, ?, '/work/repo-alpha', ?, 'main', 'Improve behavior', ?, ?, ?, ?, ?, ?)""",
            (project, task_id, task_id, executor, state, rounds, tier, NOW, NOW))
        return task_id

    def legacy_run(self, task_id, *, lane="sonnet", project="repo-alpha", exit_code=0, tier=2, rounds=1, role="executor"):
        self.sequence += 1
        run_id = f"run-{self.sequence:03d}"
        self.connection.execute("""INSERT INTO dispatches
            (line_hash, ts, event, run_id, role, project, task_id, lane, tier)
            VALUES (?, ?, 'start', ?, ?, ?, ?, ?, ?)""",
            (run_id + "-start", NOW, run_id, role, project, task_id, lane, tier))
        self.connection.execute("""INSERT INTO dispatches (line_hash, ts, event, run_id, exit_code)
            VALUES (?, ?, 'exit', ?, ?)""", (run_id + "-exit", NOW, run_id, exit_code))
        for round_num in range(1, rounds + 1):
            for event in ("launch", "attest"):
                self.connection.execute("""INSERT INTO reviews (line_hash, ts, event, project, task_id, round_num)
                    VALUES (?, ?, ?, ?, ?, ?)""", (f"{run_id}-{round_num}-{event}", NOW, event, project, task_id, round_num))

    def tokens(self, task_id, harness, amount, *, project="repo-alpha", role="executor"):
        self.sequence += 1
        self.connection.execute("""INSERT INTO token_turns
            (turn_key, harness, session_id, ts, project, task_id, role, model, total_tokens)
            VALUES (?, ?, 'session-001', ?, ?, ?, ?, 'worker-model', ?)""",
            (f"turn-{self.sequence}", harness, NOW, project, task_id, role, amount))

    def verification(self, failed=(), *, include_lint=False, malformed=False, secret_count=0, scope_count=0):
        names = ["clean_worktree", "secret_scan", "scope_boundary", "acceptance"]
        if include_lint:
            names.append("lint")
        checks = [{"name": name, "passed": name not in failed} for name in names]
        self.connection.execute("""INSERT INTO verifications
            (project, task_id, base_sha, head_sha, passed, checks_json, secret_count, scope_violation_count, created_at)
            VALUES ('repo-alpha', 'task-001', 'base', 'head', ?, ?, ?, ?, ?)""",
            (not failed, "{broken" if malformed else json.dumps(checks), secret_count, scope_count, NOW))

    def critic(self, task_id, *, round_num=1, verdict="approve", blockers=0, notes=0):
        self.connection.execute("""INSERT INTO critic_reviews
            (project, task_id, round_num, reviewer, model, base_sha, head_sha,
             verdict, blocker_count, note_count, summary, created_at)
            VALUES ('repo-alpha', ?, ?, 'codex', 'worker-model', 'base', 'head', ?, ?, ?, 'Review', ?)""",
            (task_id, round_num, verdict, blockers, notes, NOW))

    def audit(self, **options):
        return {item.rule_id: item for item in audit_rules(self.connection, **options)}


class RouteTests(LedgerTests):
    def task(self, *args, **kwargs):
        tid = super().task(*args, **kwargs)
        if kwargs.get("state", "ready_to_merge") in ("ready_to_merge", "archived"):
            seed_verified(self.connection, kwargs.get("project", "repo-alpha"), tid, rounds=kwargs.get("rounds", 1))
        return tid

    def test_cold_start_tier_policy_and_configuration(self):
        for tier, expected in ((1, "codex"), (2, "claude"), (3, "claude")):
            with self.subTest(tier=tier):
                result = suggest_route(self.connection, tier=tier)
                self.assertEqual(result.recommended, expected)
                self.assertEqual(result.confidence, "low")
                self.assertIn("Cold-start fallback", result.reason)
                configured = suggest_route(self.connection, tier=tier, config=OcxConfig(default_executor="codex"))
                self.assertEqual(configured.recommended, "claude" if tier == 3 else "codex")
        self.assertEqual(suggest_route(self.connection, tier=1, config=OcxConfig()).recommended, "claude")

    def test_invalid_tier_rejected(self):
        for tier in (0, 4, True, 2.0, "2"):
            with self.subTest(tier=tier), self.assertRaises(ValueError):
                suggest_route(self.connection, tier=tier)

    def test_composite_score_uses_success_reviews_and_tokens(self):
        for task_id, executor, state, rounds, amount in (
            ("task-001", "claude", "ready_to_merge", 2, 2000),
            ("task-002", "claude", "failed", 2, 2000),
            ("task-003", "codex", "archived", 1, 1000)):
            self.task(task_id, executor=executor, state=state, rounds=rounds)
            self.tokens(task_id, executor, amount)
        result = suggest_route(self.connection, project="repo-alpha", min_parity_runs=0)
        self.assertEqual(result.recommended, "codex")
        self.assertAlmostEqual(result.claude_score, 0.55 * 0.5 + 0.30 * 0.5 + 0.15 * 0.5)
        self.assertAlmostEqual(result.codex_score, 1.0)
        self.assertEqual((result.claude_runs, result.codex_runs), (2, 1))
        self.assertEqual(result.metrics["claude"]["avg_tokens"], 2000)
        self.assertIn("0.55", result.reason)

    def test_managed_aliases_and_nonterminal_states(self):
        for executor in ("sonnet", "opus", "haiku", "gpt"):
            self.task(executor=executor)
        for state in ("queued", "running", "reviewing", "needs_you", "verifying"):
            self.task(state=state)
        self.task(executor="unknown")
        result = suggest_route(self.connection)
        self.assertEqual((result.claude_runs, result.codex_runs), (3, 1))

    def test_sparse_project_uses_global_prior_without_double_counting(self):
        self.task(executor="claude", state="failed")
        for sequence in range(3):
            self.task(f"task-prior-{sequence}", project="repo-beta", executor="codex")
        result = suggest_route(self.connection, project="repo-alpha", min_parity_runs=0)
        self.assertEqual(result.recommended, "codex")
        self.assertEqual((result.claude_runs, result.codex_runs), (1, 3))
        self.assertIn("all-project prior", result.reason)
        self.assertEqual(result.metrics["project_runs"], 1)

    def test_sufficient_project_history_excludes_other_projects_and_tiers(self):
        for sequence in range(3):
            self.task(f"task-local-{sequence}", executor="codex")
            self.task(f"task-other-{sequence}", project="repo-beta", executor="claude")
            self.task(f"task-tier-{sequence}", executor="claude", tier=3)
        result = suggest_route(self.connection, project="repo-alpha")
        self.assertEqual((result.claude_runs, result.codex_runs), (0, 3))
        self.assertEqual(result.metrics["scope"], "project history")

    def test_legacy_excluded_by_default_and_included_on_opt_in(self):
        self.legacy_run("task-001", lane="sonnet", exit_code=1, rounds=2)
        self.legacy_run("task-002", lane="gpt", rounds=1)
        self.legacy_run("task-003", lane="codex", rounds=1)
        default_res = suggest_route(self.connection)
        self.assertEqual((default_res.claude_runs, default_res.codex_runs), (0, 0))
        result = suggest_route(self.connection, include_legacy=True, min_parity_runs=0)
        self.assertEqual((result.claude_runs, result.codex_runs), (1, 0))
        self.assertEqual(result.metrics["codex"]["unknown_count"], 2)
        self.assertEqual(result.metrics["claude"]["avg_reviews"], 2)
        self.assertEqual(result.metrics["claude"]["success_rate"], 0)
        self.assertEqual(result.recommended, "codex")
        self.assertTrue(result.metrics["fallback"])
        self.assertIsNone(result.metrics["winner"])

    def test_legacy_launch_can_supply_missing_lane(self):
        self.legacy_run("task-001", lane=None)
        self.connection.execute("""INSERT INTO launches
            (line_hash, ts, project, task_id, executor, model)
            VALUES ('launch-001', ?, 'repo-alpha', 'task-001', 'gpt', 'gpt-model')""", (NOW,))
        result = suggest_route(self.connection, include_legacy=True)
        self.assertEqual(result.codex_runs, 0)
        self.assertEqual(result.metrics["codex"]["unknown_count"], 1)

    def test_legacy_does_not_duplicate_managed_tasks_or_include_planners(self):
        self.task("task-001", executor="codex")
        self.legacy_run("task-001", lane="gpt")
        self.legacy_run("task-planner", role="planner")
        self.legacy_run("task-reviewer", role="reviewer")
        self.legacy_run("task-running")
        self.connection.execute("DELETE FROM dispatches WHERE task_id IS NULL AND run_id = (SELECT run_id FROM dispatches WHERE task_id = 'task-running')")
        result = suggest_route(self.connection, include_legacy=True)
        self.assertEqual((result.claude_runs, result.codex_runs), (0, 1))

    def test_executor_tokens_are_summed_per_task_and_planner_tokens_ignored(self):
        for task_id, executor in (("task-001", "claude"), ("task-002", "codex"), ("task-003", "codex")):
            self.task(task_id, executor=executor)
        self.tokens("task-001", "claude", 1000)
        self.tokens("task-001", "claude", 1000)
        self.tokens("task-002", "codex", 1000)
        self.tokens("task-003", "codex", 3000)
        self.tokens("task-001", "claude", 90000, role="planner")
        self.tokens("task-001", "claude", 90000, project="repo-beta")
        result = suggest_route(self.connection)
        self.assertEqual(result.metrics["claude"]["avg_tokens"], 2000)
        self.assertEqual(result.metrics["codex"]["avg_tokens"], 2000)
        self.assertEqual(result.metrics["codex"]["token_tasks"], 2)

    def test_absent_token_telemetry_is_neutral(self):
        for sequence in range(3):
            self.task(f"task-{sequence}")
        self.connection.execute("DROP TABLE token_turns")
        result = suggest_route(self.connection)
        self.assertEqual(result.metrics["claude"]["token_efficiency"], 0.5)
        self.assertIsNone(result.metrics["claude"]["avg_tokens"])

    def test_confidence_boundaries(self):
        for total in range(1, 21):
            self.task()
            if total in (2, 3, 4, 5, 19, 20):
                with self.subTest(total=total):
                    expected = "low" if total < 5 else "medium" if total < 20 else "high"
                    self.assertEqual(suggest_route(self.connection, min_parity_runs=0).confidence, expected)

    def test_score_tie_uses_configured_default(self):
        for executor in ("claude", "codex"):
            for sequence in range(2):
                self.task(f"task-{executor}-{sequence}", executor=executor)
        self.assertEqual(suggest_route(self.connection, min_parity_runs=0).recommended, "claude")
        self.assertEqual(suggest_route(self.connection, min_parity_runs=0, config=OcxConfig(default_executor="codex")).recommended, "codex")

    def test_plain_and_sqlite_row_connections_are_supported(self):
        self.task()
        expected = suggest_route(self.connection)
        self.connection.row_factory = sqlite3.Row
        self.assertEqual(suggest_route(self.connection), expected)


    def test_exploration_floor_prevents_historical_claude_lock_in(self):
        # 10 perfect Claude runs vs only 1 Codex run -> exploration picks Codex until balanced!
        for idx in range(10):
            self.task(f"c-{idx}", executor="claude", state="ready_to_merge", rounds=1)
        self.task("x-0", executor="codex", state="ready_to_merge", rounds=1)
        res = suggest_route(self.connection, min_parity_runs=5)
        self.assertEqual(res.recommended, "codex")
        self.assertTrue(res.metrics["exploration"])
        self.assertIn("Exploration balance", res.reason)

        # Once Codex also reaches >=5 runs with worse success, UCB picks Claude
        for idx in range(1, 6):
            self.task(f"x-fail-{idx}", executor="codex", state="failed", rounds=2)
        post = suggest_route(self.connection, min_parity_runs=5)
        self.assertFalse(post.metrics["exploration"])
        self.assertEqual(post.recommended, "claude")


class AuditTests(LedgerTests):
    def test_empty_audit_keeps_controls_and_secret_scan_is_invariant(self):
        items = self.audit()
        self.assertEqual(items["stage1.secret_scan"].status, "security_invariant")
        self.assertNotIn("stage1.lint", items)
        for rule_id, item in items.items():
            if rule_id != "stage1.secret_scan":
                self.assertEqual(item.status, "keep")
                self.assertIn("Insufficient sample", item.recommendation)

    def test_secret_boundary_never_pruned_even_with_no_hits(self):
        for sequence in range(5):
            self.verification(include_lint=True)
        items = self.audit()
        self.assertEqual(items["stage1.secret_scan"].status, "security_invariant")
        self.assertEqual(items["stage1.scope_boundary"].status, "prune_candidate")
        self.assertEqual(items["stage1.lint"].status, "prune_candidate")
        self.assertEqual(items["stage1.acceptance"].status, "keep")
        self.assertEqual(items["stage1.clean_worktree"].status, "keep")
        self.assertIn("core regression", items["stage1.acceptance"].recommendation)

    def test_secret_check_failure_counts_even_without_a_finding_total(self):
        self.verification(failed=("secret_scan",))
        item = self.audit()["stage1.secret_scan"]
        self.assertEqual(item.hits, 1)
        self.assertEqual(item.status, "security_invariant")

    def test_small_sample_does_not_prune_or_tune(self):
        for sequence in range(4):
            self.verification(failed=("clean_worktree",), include_lint=True)
        items = self.audit()
        for rule_id in ("stage1.clean_worktree", "stage1.scope_boundary", "stage1.lint"):
            self.assertEqual(items[rule_id].status, "keep")
            self.assertIn("Insufficient sample", items[rule_id].recommendation)

    def test_high_failure_rate_tunes_checks_and_tracks_counts(self):
        for sequence in range(5):
            self.verification(failed=("clean_worktree", "acceptance") if sequence < 3 else (),
                              secret_count=int(sequence == 0), scope_count=int(sequence < 3))
        items = self.audit()
        for rule_id in ("stage1.clean_worktree", "stage1.scope_boundary", "stage1.acceptance"):
            self.assertEqual(items[rule_id].status, "tune")
            self.assertEqual(items[rule_id].hits, 3)
            self.assertAlmostEqual(items[rule_id].hit_rate, 0.6)
        self.assertEqual(items["stage1.secret_scan"].hits, 1)
        self.assertEqual(items["stage1.secret_scan"].status, "security_invariant")

    def test_exact_half_failure_rate_keeps_check(self):
        for sequence in range(6):
            self.verification(failed=("acceptance",) if sequence < 3 else ())
        self.assertEqual(self.audit()["stage1.acceptance"].status, "keep")

    def test_corrupt_checks_do_not_count_as_successful_optional_checks(self):
        for sequence in range(5):
            self.verification(malformed=True)
        items = self.audit()
        self.assertEqual(items["stage1.scope_boundary"].samples, 0)
        self.assertEqual(items["stage1.scope_boundary"].status, "keep")

    def test_zero_blockers_on_tier_two_suggests_tier_one(self):
        for sequence in range(5):
            task_id = self.task()
            self.critic(task_id, notes=2)
        item = self.audit()["stage2.critic"]
        self.assertEqual((item.samples, item.hits, item.status), (5, 0, "tune"))
        self.assertIn("downgrading routine slices to Tier 1", item.recommendation)
        self.assertIn("10 notes", item.recommendation)

    def test_zero_blockers_on_tier_three_does_not_suggest_downgrade(self):
        for sequence in range(5):
            self.critic(self.task(tier=3))
        self.assertEqual(self.audit()["stage2.critic"].status, "keep")

    def test_critic_counts_tasks_not_rounds_and_approval_at_cap_is_not_cap_hit(self):
        for sequence in range(5):
            task_id = self.task()
            self.critic(task_id, verdict="changes_requested", blockers=1)
            self.critic(task_id, round_num=2)
        item = self.audit()["stage2.critic"]
        self.assertEqual((item.samples, item.hits, item.status), (5, 5, "keep"))
        self.assertIn("0/5 hit the cap", item.recommendation)

    def test_high_cap_rate_tunes_critic(self):
        for sequence in range(5):
            task_id = self.task()
            self.critic(task_id, blockers=1, verdict="changes_requested")
            if sequence < 2:
                self.critic(task_id, round_num=2, blockers=1, verdict="changes_requested")
        item = self.audit()["stage2.critic"]
        self.assertEqual(item.status, "tune")
        self.assertIn("Round-cap rate 40%", item.recommendation)

    def test_shunt_tunes_low_savings_or_high_latency(self):
        for saved, duration in ((499, 100), (1000, 25001), (500, 25000), (1000, 100)):
            with self.subTest(saved=saved, duration=duration):
                self.connection.execute("DELETE FROM shunt_events")
                for sequence in range(5):
                    record_shunt_event(self.connection, action="bulk_read", tool_name="Read", tokens_saved=saved, duration_ms=duration)
                record_shunt_event(self.connection, action="pass", tool_name="Read", duration_ms=999999)
                item = self.audit()["phase4.read_shunt"]
                self.assertEqual(item.samples, 5)
                self.assertEqual(item.status, "tune" if saved < 500 or duration > 25000 else "keep")
                if item.status == "tune":
                    self.assertIn("raise shunt.min_lines threshold", item.recommendation)

    def test_shunt_does_not_tune_before_sample_minimum(self):
        for sequence in range(4):
            record_shunt_event(self.connection, action="bulk_read", tool_name="Read", tokens_saved=0, duration_ms=60000)
        self.assertEqual(self.audit()["phase4.read_shunt"].status, "keep")

    def test_invalid_min_samples(self):
        for min_samples in (0, -1, True, 5.0):
            with self.subTest(min_samples=min_samples), self.assertRaises(ValueError):
                audit_rules(self.connection, min_samples=min_samples)


if __name__ == "__main__":
    unittest.main()
