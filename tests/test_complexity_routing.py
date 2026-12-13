"""Tests for complexity routing, model validation, review excludes, and delegate-route."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout

from ocx.cli import main
from ocx.config import load_config, save_config
from ocx.harnesses import resolve_model_for_harness, resolve_profile_effort
from ocx.router import suggest_route
from ocx.routing_policy import (
    extract_packet_features,
    pair_opposite_critic,
    resolve_delegation,
    score_complexity,
)
from ocx.schema import OcxConfig, TaskContract
from ocx.state_machine import TaskStateMachine
from ocx.verifier import DEFAULT_REVIEW_EXCLUDES, format_excluded_manifest, match_excluded_paths


class ComplexityRoutingTests(unittest.TestCase):
    def test_resolve_model_fail_closed_and_aliases(self) -> None:
        self.assertEqual(resolve_model_for_harness("claude", "sonnet"), "claude-sonnet-5-5")
        self.assertEqual(resolve_model_for_harness("claude", "claude-sonnet-5-5"), "claude-sonnet-5-5")
        self.assertEqual(resolve_model_for_harness("claude", "frontier"), "claude-opus-5-5")
        self.assertEqual(resolve_model_for_harness("codex", "codex"), "gpt-6.1-sol")
        self.assertEqual(resolve_model_for_harness("codex", "astra"), "gpt-6.2-astra")
        self.assertEqual(resolve_model_for_harness("codex", "cheap"), "gpt-6.1-mini")
        self.assertEqual(resolve_profile_effort("claude", "cheap"), "low")
        self.assertEqual(resolve_profile_effort("codex", "standard"), "medium")
        self.assertEqual(resolve_profile_effort("agy", "frontier"), "high")

        for bad in ("sonnet-5.5", "opus-5.5", "claude-sonnet-5.5"):
            with self.assertRaises(ValueError) as ctx:
                resolve_model_for_harness("claude", bad)
            self.assertIn("claude-sonnet-5-5", str(ctx.exception))

        with self.assertRaises(ValueError):
            resolve_model_for_harness("codex", "sonnet-5.5")

        for harness, model in (("claude", "nonexistent-model"),
                               ("claude", "claude-sonnet-6"),
                               ("codex", "gpt-7.5-preview")):
            with self.subTest(harness=harness, model=model):
                self.assertEqual(resolve_model_for_harness(harness, model), model)

    def test_complexity_scorer_buckets_and_speed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            god_file = root / "src/big_module.py"
            god_file.parent.mkdir(parents=True)
            god_file.write_text("x = 1\n" * 950, encoding="utf-8")

            t0 = time.perf_counter()
            f_low = extract_packet_features("Update README.md typo docs only", repo_root=root, tier=1)
            d_low = score_complexity(f_low)
            elapsed_ms = (time.perf_counter() - t0) * 1000
            self.assertLess(elapsed_ms, 50.0)
            self.assertEqual((d_low.profile, d_low.effort), ("cheap", "low"))
            self.assertLessEqual(d_low.score, 2)

            f_std = extract_packet_features(
                "Update src/a.py, src/b.py, src/c.py for retry logic",
                repo_root=root, tier=2,
            )
            d_std = score_complexity(f_std)
            self.assertEqual((d_std.profile, d_std.effort), ("standard", "medium"))

            f_high = extract_packet_features(
                "Refactor src/big_module.py and src/a.py and src/b.py",
                repo_root=root, tier=2,
            )
            d_high = score_complexity(f_high)
            self.assertEqual((d_high.profile, d_high.effort), ("standard", "high"))
            self.assertIn(d_high.score, (6, 7))

            f_front = extract_packet_features(
                "Tier 3 auth OAuth migration touching src/big_module.py, src/a.py, src/b.py, "
                "src/c.py, src/d.py, src/e.py, src/f.py",
                repo_root=root, tier=3,
            )
            d_front = score_complexity(f_front)
            self.assertEqual((d_front.profile, d_front.effort), ("frontier", "high"))
            self.assertGreaterEqual(d_front.score, 8)

            f_ui = extract_packet_features("Rebuild docs/architecture.html SVG editorial layout", tier=2)
            d_ui = score_complexity(f_ui)
            self.assertEqual(d_ui.domain, "visual-ui")
            self.assertEqual(d_ui.preferred_harness_hint, "claude")

    def test_review_excludes_evidence_and_junit_with_manifest(self) -> None:
        changed = [
            "src/app.py",
            "evidence/run-1/log.txt",
            "AI_docs/evidence/u1/report.json",
            "reports/unit.junit.xml",
            "results.junit.xml",
            "tests/__snapshots__/a.snap",
        ]
        matched = match_excluded_paths(changed, DEFAULT_REVIEW_EXCLUDES)
        self.assertEqual(
            matched,
            [
                "evidence/run-1/log.txt",
                "AI_docs/evidence/u1/report.json",
                "reports/unit.junit.xml",
                "results.junit.xml",
                "tests/__snapshots__/a.snap",
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            f1 = wt / "evidence/run-1/log.txt"
            f1.parent.mkdir(parents=True)
            f1.write_text("line1\nline2\n", encoding="utf-8")
            manifest = format_excluded_manifest(wt, ["evidence/run-1/log.txt", "missing.junit.xml"])
            self.assertIn("2 omitted from diff body", manifest)
            self.assertIn("out of scope for blockers", manifest)
            self.assertNotIn("evidence/run-1/log.txt", manifest)
            self.assertNotIn("missing.junit.xml", manifest)

    def test_partitioned_bandit_auto_escalation_and_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ocx.db"
            # Seed a legacy tasks table without the 5 new routing columns to verify ALTER TABLE migration.
            conn = sqlite3.connect(db)
            conn.execute("""
                CREATE TABLE tasks (
                    project TEXT NOT NULL, task_id TEXT NOT NULL, repo_root TEXT NOT NULL,
                    branch TEXT NOT NULL, base_ref TEXT NOT NULL, base_sha TEXT, worktree TEXT,
                    goal TEXT NOT NULL, acceptance_cmd TEXT, allowed_paths_json TEXT NOT NULL DEFAULT '[]',
                    tier INTEGER NOT NULL DEFAULT 2, executor TEXT NOT NULL DEFAULT 'claude',
                    model TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'queued',
                    herdr_pane_id TEXT, herdr_agent TEXT, herdr_state TEXT, backend TEXT,
                    review_rounds INTEGER NOT NULL DEFAULT 0, last_review_lane TEXT, reason TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, started_at TEXT, completed_at TEXT,
                    PRIMARY KEY (project, task_id)
                )
            """)
            conn.commit()
            conn.close()

            with TaskStateMachine(db) as machine:
                # tasks table stays backward-compatible (no new columns that would break old ManagedTask(**row))
                task_cols = {r[1] for r in machine.connection.execute("PRAGMA table_info(tasks)")}
                self.assertNotIn("domain", task_cols)
                routing_cols = {r[1] for r in machine.connection.execute("PRAGMA table_info(task_routing)")}
                for expected in ("domain", "complexity_score", "profile", "effort", "routing_reason"):
                    self.assertIn(expected, routing_cols)

                # Seed 5 runs on standard profile with 2/5 pass rate (40% < 60%) to trigger auto-escalation.
                for idx in range(5):
                    contract = TaskContract(
                        task_id=f"t-{idx}", project="demo", repo_root=tmp,
                        goal="Auth work", branch=f"ocx/t-{idx}", base_ref="main",
                        tier=2, executor="codex" if idx % 2 else "claude", model="gpt-6.1-sol",
                    )
                    machine.create_task(contract, publish=False)
                    machine.update_task_routing(
                        "demo", f"t-{idx}", domain="auth-security", complexity_score=5,
                        profile="standard", effort="medium", routing_reason="test",
                    )
                    machine.transition_task("demo", f"t-{idx}", "running", source="test", publish=False)
                    if idx < 2:
                        from tests.test_outcomes import seed_verified
                        seed_verified(machine.connection, "demo", f"t-{idx}")
                    target = "ready_to_merge" if idx < 2 else "failed"
                    machine.transition_task("demo", f"t-{idx}", target, source="test", publish=False)

                rec = suggest_route(
                    machine.connection, project="demo", tier=2,
                    domain="auth-security", profile="standard", min_parity_runs=0,
                )
                self.assertTrue(rec.metrics["escalated"])
                self.assertEqual(rec.metrics["profile"], "frontier")
                self.assertEqual(rec.metrics["effort"], "high")
                self.assertIsNotNone(rec.metrics["critic_harness"])
                critic_h, _, _ = pair_opposite_critic(rec.recommended, tier=2)
                self.assertEqual(rec.metrics["critic_harness"], critic_h)

    def test_cli_route_packet_and_delegate_route_and_model_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "ocx.db"
            state = root / "state.json"
            cfg_path = root / "config.json"
            save_config(OcxConfig(allowed_subagent_families=("openai",)), cfg_path)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.allowed_subagent_families, ("openai",))

            packet = root / "packet.md"
            packet.write_text("Tier 2: update src/a.py, src/b.py, src/c.py for caching", encoding="utf-8")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = main([
                    "route", "--db", str(db), "--state-out", str(state),
                    "--project", "demo", "--tier", "2", "--packet", str(packet), "--json",
                ])
            self.assertEqual(rc, 0)
            route_data = json.loads(out.getvalue())
            self.assertEqual(route_data["metrics"]["profile"], "standard")
            self.assertEqual(route_data["metrics"]["effort"], "medium")
            self.assertIn("critic_harness", route_data["metrics"])

            # delegate-route across codex + allowed_subagent_families enforcement + SQLite recording
            out2 = io.StringIO()
            with redirect_stdout(out2):
                rc2 = main([
                    "delegate-route", "--db", str(db), "--state-out", str(state),
                    "--config-path", str(cfg_path),
                    "--class", "lens-review", "--harness", "claude",
                    "--project", "demo", "--record", "--json",
                ])
            self.assertEqual(rc2, 0)
            del_data = json.loads(out2.getvalue())
            self.assertEqual(del_data["harness"], "codex")
            self.assertEqual(del_data["model"], "gpt-6.1-sol")
            self.assertEqual(del_data["effort"], "medium")
            self.assertIn("delegation_id", del_data)

            # Verify cut rejects malformed model string fail-closed on a real git repo
            import subprocess
            subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
            err = io.StringIO()
            with redirect_stderr(err):
                rc3 = main([
                    "cut", "bad-model-task", "--db", str(db), "--state-out", str(state),
                    "--repo", str(root), "--goal", "test", "--executor", "claude", "--model", "sonnet-5.5",
                ])
            self.assertEqual(rc3, 1)
            self.assertIn("Invalid model 'sonnet-5.5'", err.getvalue())

            # Verify all 5 delegation classes resolve cleanly
            for cls_name in ("bulk-read", "research", "lens-review", "visual-design", "deep-synthesis"):
                plan = resolve_delegation(cls_name, harness="codex")
                self.assertTrue(plan.model)
                self.assertIn(plan.effort, ("low", "medium", "high"))


if __name__ == "__main__":
    unittest.main()
