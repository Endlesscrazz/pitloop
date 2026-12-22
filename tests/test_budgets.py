"""Cache-aware costs, advisory defaults, and atomic budget enforcement."""

from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ocx.budgets import (
    MODEL_PRICING_PER_MILLION, BudgetExceededError, enforce_task_budget,
    estimate_turn_cost_usd, evaluate_task_budget, resolve_model_rates,
)
from ocx.contracts import build_contract
from ocx.reconciler import write_state_atomic
from ocx.schema import BudgetSpec, SQLITE_DDL
from ocx.state_machine import TaskStateMachine


def insert_turn(connection, *, turn_key="turn-001", project="repo-alpha", task_id="task-001",
                model="claude-sonnet", input_tokens=0, cache_create_tokens=0,
                cache_read_tokens=0, output_tokens=0, total_tokens=None):
    if total_tokens is None:
        total_tokens = input_tokens + cache_create_tokens + cache_read_tokens + output_tokens
    with connection:
        connection.execute(
            "INSERT INTO token_turns (turn_key, harness, session_id, ts, project, task_id, "
            "role, model, input_tokens, cache_create_tokens, cache_read_tokens, "
            "output_tokens, total_tokens) VALUES (?, 'test', 'session-001', "
            "'2026-12-02T12:00:00Z', ?, ?, 'executor', ?, ?, ?, ?, ?, ?)",
            (turn_key, project, task_id, model, input_tokens, cache_create_tokens,
             cache_read_tokens, output_tokens, total_tokens),
        )


class PricingTests(unittest.TestCase):
    def test_reference_rates_and_case_insensitive_family_matching(self):
        expected = {
            "claude-opus": (15.0, 18.75, 1.50, 75.0),
            "claude-sonnet": (3.0, 3.75, 0.30, 15.0),
            "claude-haiku": (0.80, 1.00, 0.08, 4.0),
            "gpt-6-astra": (5.0, 5.0, 0.50, 20.0),
            "gpt-6": (2.50, 2.50, 0.25, 10.0),
            "codex": (2.00, 2.00, 0.20, 8.0),
            "default": (3.0, 3.75, 0.30, 15.0),
        }
        self.assertEqual(MODEL_PRICING_PER_MILLION, expected)
        aliases = {"CLAUDE-OPUS-4-5": "claude-opus", "opus": "claude-opus",
                   "claude-SONNET-latest": "claude-sonnet", "Haiku": "claude-haiku",
                   "GPT-6-ASTRA-CODEX": "gpt-6-astra", "astra": "gpt-6-astra",
                   "gpt-6-codex": "gpt-6", "CODEX-mini": "codex", "gpt-other": "codex",
                   "unknown": "default", "": "default"}
        for model, family in aliases.items():
            with self.subTest(model=model):
                self.assertEqual(resolve_model_rates(model), expected[family])
        for model, rates in expected.items():
            with self.subTest(model=model):
                self.assertEqual(estimate_turn_cost_usd(
                    model, input_tokens=1_000_000, cache_create_tokens=1_000_000,
                    cache_read_tokens=1_000_000, output_tokens=1_000_000,
                ), round(sum(rates), 6))

    def test_cache_aware_cost_prices_each_category(self):
        self.assertEqual(estimate_turn_cost_usd(
            "claude-sonnet", input_tokens=100_000, cache_create_tokens=200_000,
            cache_read_tokens=300_000, output_tokens=400_000,
        ), 7.14)
        self.assertEqual(estimate_turn_cost_usd("claude-haiku", cache_read_tokens=1), 0.0)
        self.assertEqual(estimate_turn_cost_usd("claude-haiku", cache_read_tokens=7), 0.000001)

    def test_95_percent_cache_reads_reduce_cost_with_tenfold_cache_discount(self):
        raw_cost = estimate_turn_cost_usd("claude-sonnet", input_tokens=1_000_000)
        cached_cost = estimate_turn_cost_usd(
            "claude-sonnet", input_tokens=50_000, cache_read_tokens=950_000,
        )
        cache_only_cost = estimate_turn_cost_usd("claude-sonnet", cache_read_tokens=1_000_000)
        self.assertEqual(raw_cost, 3.0)
        self.assertEqual(cache_only_cost, raw_cost / 10)
        self.assertEqual(cached_cost, 0.435)
        self.assertLess(cached_cost, raw_cost * 0.15)

    def test_zero_and_negative_counts_never_produce_negative_costs(self):
        self.assertEqual(estimate_turn_cost_usd("unknown"), 0.0)
        self.assertEqual(estimate_turn_cost_usd(
            "claude-opus", input_tokens=-10, cache_create_tokens=-20,
            cache_read_tokens=-30, output_tokens=-40,
        ), 0.0)


class BudgetEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)
        self.connection.executescript(SQLITE_DDL)

    def test_absent_table_is_zero_usage_without_creating_it(self):
        self.connection.execute("DROP TABLE token_turns")
        for spec in (None, BudgetSpec(enabled=True)):
            with self.subTest(spec=spec):
                status = evaluate_task_budget(self.connection, "repo-alpha", "task-001", spec=spec)
                self.assertTrue(status.within_budget)
                self.assertEqual(status.total_tokens, 0)
                self.assertEqual(status.estimated_cost_usd, 0.0)
        self.assertIsNone(self.connection.execute(
            "SELECT name FROM sqlite_master WHERE name = 'token_turns'",
        ).fetchone())

    def test_unrelated_database_errors_are_not_hidden(self):
        self.connection.execute("DROP TABLE token_turns")
        self.connection.execute("CREATE TABLE token_turns (model TEXT)")
        with self.assertRaises(sqlite3.OperationalError):
            evaluate_task_budget(self.connection, "repo-alpha", "task-001")

    def test_no_turns_are_within_budget(self):
        status = evaluate_task_budget(self.connection, "repo-alpha", "task-001", spec=BudgetSpec(enabled=True))
        self.assertTrue(status.enabled)
        self.assertTrue(status.within_budget)
        self.assertEqual(status.telemetry_status, "unknown")
        self.assertIn("telemetry unknown: observed 0 tokens is unverified", status.reason)
        self.assertNotIn("$0.0000", status.reason)
        self.assertEqual(status.total_tokens, 0)

    def test_multiple_turns_use_model_and_cache_rates_for_only_the_selected_task(self):
        insert_turn(self.connection, input_tokens=100, cache_create_tokens=200,
                    cache_read_tokens=300, output_tokens=400, total_tokens=1234)
        insert_turn(self.connection, turn_key="turn-002", model="claude-opus",
                    input_tokens=100, cache_read_tokens=1000)
        insert_turn(self.connection, turn_key="other-project", project="repo-beta", input_tokens=100_000_000)
        insert_turn(self.connection, turn_key="other-task", task_id="task-002", input_tokens=100_000_000)
        self.connection.row_factory = sqlite3.Row
        status = evaluate_task_budget(self.connection, "repo-alpha", "task-001")
        self.assertEqual((status.project, status.task_id), ("repo-alpha", "task-001"))
        self.assertEqual(status.total_tokens, 2334)
        # The first turn's 234 unreported tokens receive the output rate.
        self.assertEqual(status.estimated_cost_usd, 0.0136)
        self.assertIs(self.connection.row_factory, sqlite3.Row)

    def test_plain_connection_factory_is_unchanged(self):
        insert_turn(self.connection, input_tokens=1000)
        status = evaluate_task_budget(self.connection, "repo-alpha", "task-001")
        self.assertEqual(status.estimated_cost_usd, 0.003)
        self.assertIsNone(self.connection.row_factory)

    def test_disabled_budgets_are_advisory_even_above_both_caps(self):
        insert_turn(self.connection, input_tokens=100_000_000)
        for spec in (None, BudgetSpec(enabled=False, max_total_tokens=1000, max_cost_usd=0.01)):
            with self.subTest(spec=spec):
                status = evaluate_task_budget(self.connection, "repo-alpha", "task-001", spec=spec)
                self.assertFalse(status.enabled)
                self.assertTrue(status.within_budget)
                self.assertEqual(status.total_tokens, 100_000_000)
                self.assertEqual(status.estimated_cost_usd, 300.0)
                self.assertTrue(status.reason.startswith("advisory only (budgets disabled): "))
                self.assertIn("100000000/", status.reason)
                self.assertIn("tok, $300.0000/$", status.reason)
                self.assertTrue(status.reason.endswith(" est."))

    def test_exact_caps_pass_and_only_strict_excess_breaches(self):
        insert_turn(self.connection, input_tokens=1000)
        exact = BudgetSpec(enabled=True, max_total_tokens=1000, max_cost_usd=0.003)
        self.assertTrue(evaluate_task_budget(self.connection, "repo-alpha", "task-001", spec=exact).within_budget)
        for spec, expected, absent in (
            (replace(exact, max_total_tokens=999), "max_total_tokens", "max_cost_usd"),
            (replace(exact, max_cost_usd=0.0029), "max_cost_usd", "max_total_tokens"),
        ):
            with self.subTest(spec=spec):
                status = evaluate_task_budget(self.connection, "repo-alpha", "task-001", spec=spec)
                self.assertFalse(status.within_budget)
                self.assertTrue(status.reason.startswith("budget cap hit: "))
                self.assertIn(expected, status.reason)
                self.assertNotIn(absent, status.reason)
        both = evaluate_task_budget(self.connection, "repo-alpha", "task-001",
                                    spec=replace(exact, max_total_tokens=999, max_cost_usd=0.0029))
        self.assertIn("max_total_tokens", both.reason)
        self.assertIn("max_cost_usd", both.reason)


class BudgetEnforcementTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ocx-budget-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state_path = self.root / "state.json"
        self.machine = TaskStateMachine(self.root / "ocx.db", self.state_path)
        self.addCleanup(self.machine.close)
        self.machine.create_task(build_contract(
            task_id="task-001", project="repo-alpha", repo_root="repo-alpha", goal="Verify budget handling",
        ))

    def test_disabled_or_within_budget_returns_status_without_any_mutation(self):
        insert_turn(self.machine.connection, input_tokens=100_000_000)
        for spec in (None, BudgetSpec(enabled=False, max_total_tokens=1000, max_cost_usd=0.01),
                     BudgetSpec(enabled=True, max_total_tokens=100_000_000, max_cost_usd=300.0)):
            with self.subTest(spec=spec):
                original = self.machine.get_task("repo-alpha", "task-001")
                original_events = self.machine.get_events("repo-alpha", "task-001")
                before = self.state_path.read_bytes()
                total_changes = self.machine.connection.total_changes
                expected = evaluate_task_budget(self.machine.connection, "repo-alpha", "task-001", spec=spec)
                with patch.object(self.machine, "transition_task") as transition, patch.object(
                    self.machine, "publish_state",
                ) as publish, patch.object(self.machine, "get_task") as get_task:
                    status = enforce_task_budget(self.machine, "repo-alpha", "task-001", spec=spec)
                self.assertEqual(status, expected)
                transition.assert_not_called()
                publish.assert_not_called()
                get_task.assert_not_called()
                self.assertEqual(self.machine.connection.total_changes, total_changes)
                self.assertEqual(self.state_path.read_bytes(), before)
                self.assertEqual(self.machine.get_task("repo-alpha", "task-001"), original)
                self.assertEqual(self.machine.get_events("repo-alpha", "task-001"), original_events)

    def test_token_and_cost_breaches_publish_needs_you_atomically_before_raising(self):
        insert_turn(self.machine.connection, input_tokens=2000)
        specs = (BudgetSpec(enabled=True, max_total_tokens=1000, max_cost_usd=10.0),
                 BudgetSpec(enabled=True, max_total_tokens=5_000_000, max_cost_usd=0.001))
        for spec in specs:
            with self.subTest(spec=spec):
                self.machine.transition_task("repo-alpha", "task-001", "running", source="test")
                with patch("ocx.state_machine.write_state_atomic", wraps=write_state_atomic) as writer:
                    with self.assertRaises(BudgetExceededError) as raised:
                        enforce_task_budget(self.machine, "repo-alpha", "task-001", spec=spec)
                writer.assert_called_once()
                status = raised.exception.status
                self.assertIsInstance(raised.exception, RuntimeError)
                self.assertEqual(str(raised.exception), status.reason)
                self.assertTrue(status.enabled)
                self.assertFalse(status.within_budget)
                task = self.machine.get_task("repo-alpha", "task-001")
                self.assertEqual(task.state, "needs_you")
                self.assertEqual(task.reason, status.reason)
                event = self.machine.get_events("repo-alpha", "task-001")[-1]
                self.assertEqual((event.source, event.reason), ("budget", status.reason))
                published = json.loads(self.state_path.read_text())
                self.assertEqual(published["tasks"][0]["state"], "needs_you")
                self.assertEqual(published["tasks"][0]["summary"], status.reason)
                self.assertEqual(published["counts"]["needs_you"], 1)

    def test_repeated_breach_with_same_reason_does_not_write_or_add_events(self):
        insert_turn(self.machine.connection, input_tokens=2000)
        spec = BudgetSpec(enabled=True, max_total_tokens=1000)
        with self.assertRaises(BudgetExceededError):
            enforce_task_budget(self.machine, "repo-alpha", "task-001", spec=spec)
        before = self.state_path.read_bytes()
        events = self.machine.get_events("repo-alpha", "task-001")
        with patch.object(self.machine, "transition_task") as transition, patch.object(
            self.machine, "publish_state",
        ) as publish, self.assertRaises(BudgetExceededError):
            enforce_task_budget(self.machine, "repo-alpha", "task-001", spec=spec)
        transition.assert_not_called()
        publish.assert_not_called()
        self.assertEqual(self.machine.get_events("repo-alpha", "task-001"), events)
        self.assertEqual(self.state_path.read_bytes(), before)

    def test_needs_you_with_changed_reason_is_updated(self):
        self.machine.transition_task("repo-alpha", "task-001", "needs_you", source="test", reason="other reason")
        insert_turn(self.machine.connection, input_tokens=2000)
        with self.assertRaises(BudgetExceededError) as raised:
            enforce_task_budget(self.machine, "repo-alpha", "task-001", spec=BudgetSpec(enabled=True, max_total_tokens=1000))
        self.assertEqual(self.machine.get_task("repo-alpha", "task-001").reason, raised.exception.status.reason)
        self.assertEqual(self.machine.get_events("repo-alpha", "task-001")[-1].source, "budget")

    def test_archived_and_missing_tasks_raise_without_state_mutations(self):
        insert_turn(self.machine.connection, input_tokens=2000)
        insert_turn(self.machine.connection, turn_key="missing", task_id="missing", input_tokens=2000)
        self.machine.transition_task("repo-alpha", "task-001", "archived", source="test")
        before = self.state_path.read_bytes()
        for task_id in ("task-001", "missing"):
            with self.subTest(task_id=task_id), patch.object(self.machine, "transition_task") as transition:
                with self.assertRaises(BudgetExceededError):
                    enforce_task_budget(self.machine, "repo-alpha", task_id,
                                        spec=BudgetSpec(enabled=True, max_total_tokens=1000))
                transition.assert_not_called()
                self.assertEqual(self.state_path.read_bytes(), before)
        self.assertEqual(self.machine.get_task("repo-alpha", "task-001").state, "archived")


    def test_enforce_syncs_native_jsonl_logs_automatically_before_evaluating(self):
        import json, tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_dir = root / "claude-projects" / "proj"
            claude_dir.mkdir(parents=True)
            log_file = claude_dir / "sess-budget.jsonl"
            log_file.write_text(json.dumps({
                "type": "assistant",
                "timestamp": "2026-12-03T12:00:00Z",
                "cwd": "/work/repo-alpha/.claude/worktrees/task-001",
                "message": {
                    "id": "msg_b1",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 600_000, "output_tokens": 500_000},
                },
            }) + "\n", encoding="utf-8")

            spec = BudgetSpec(enabled=True, max_total_tokens=500_000, max_cost_usd=100.0)
            with self.assertRaises(BudgetExceededError):
                enforce_task_budget(
                    self.machine, "repo-alpha", "task-001",
                    spec=spec,
                    claude_projects_dir=root / "claude-projects",
                    codex_sessions_dir=root / "codex-empty",
                )
            self.assertEqual(self.machine.get_task("repo-alpha", "task-001").state, "needs_you")


    def test_env_var_log_dir_overrides_do_not_raise_name_error(self):
        import json, os, tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_dir = root / "env-claude" / "proj"
            claude_dir.mkdir(parents=True)
            (claude_dir / "s1.jsonl").write_text(json.dumps({
                "type": "assistant",
                "timestamp": "2026-12-03T12:00:00Z",
                "cwd": "/work/repo-alpha/.claude/worktrees/task-001",
                "message": {"id": "m_env1", "model": "claude-opus-5-5", "usage": {"input_tokens": 400_000, "output_tokens": 200_000}},
            }) + "\n", encoding="utf-8")
            with patch.dict(os.environ, {
                "OCX_CLAUDE_PROJECTS_DIR": str(root / "env-claude"),
                "OCX_CODEX_SESSIONS_DIR": str(root / "env-codex"),
            }):
                with self.assertRaises(BudgetExceededError):
                    enforce_task_budget(
                        self.machine, "repo-alpha", "task-001",
                        spec=BudgetSpec(enabled=True, max_total_tokens=500_000, max_cost_usd=100.0),
                    )


if __name__ == "__main__":
    unittest.main()
