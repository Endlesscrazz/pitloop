"""End-to-end CLI integration tests for Plan 2: models.toml hot-swap, skill-match, and delegate-run."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ocx.cli import main


class Plan2CliIntegrationTests(unittest.TestCase):
    def _run_cli(self, argv: list[str], *, env_extra: dict[str, str] | None = None) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with patch.dict(os.environ, env_extra or {}, clear=False):
            with redirect_stdout(out), redirect_stderr(err):
                code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_models_toml_hot_swap_flows_to_delegate_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_path = root / "models.toml"
            cfg_path = root / "config.json"

            # 1) Initialize starter models.toml
            code, out, err = self._run_cli(["models", "--init", "--path", str(models_path), "--json"])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["status"], "initialized")
            self.assertTrue(models_path.is_file())

            # 2) Hot-swap claude standard model + restrict subagent families in 2 lines
            models_path.write_text(
                '[tiers.claude]\nstandard = "claude-sonnet-6-0"\n'
                '[routing]\nallowed_subagent_families = ["openai", "anthropic"]\n',
                encoding="utf-8",
            )
            env = {"OCX_MODELS_PATH": str(models_path)}

            code, out, err = self._run_cli(["models", "--json"], env_extra=env)
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["harnesses"]["claude"]["profile_models"]["standard"], "claude-sonnet-6-0")

            code, out, err = self._run_cli(
                ["delegate-route", "--class", "lens-review", "--harness", "claude", "--config-path", str(cfg_path), "--json"],
                env_extra=env,
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["model"], "claude-sonnet-6-0")

            # Restricted family (google) is redirected to an allowed family
            code, out, err = self._run_cli(
                ["delegate-route", "--class", "bulk-read", "--harness", "gemini", "--config-path", str(cfg_path), "--json"],
                env_extra=env,
            )
            self.assertEqual(code, 0, err)
            self.assertIn(json.loads(out)["family"], ("openai", "anthropic"))

            # 3) Malformed dotted Claude ID fails closed
            models_path.write_text('[tiers.claude]\nstandard = "sonnet-5.5"\n', encoding="utf-8")
            code, _, err = self._run_cli(["models", "--json"], env_extra=env)
            self.assertEqual(code, 1)
            self.assertIn("OCX failed", err)

    def test_skill_match_cli_and_route_with_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skills_dir = root / "global_skills"
            ms = skills_dir / "moonshot"
            ms.mkdir(parents=True)
            (ms / "SKILL.md").write_text(
                '---\n'
                'name: moonshot\n'
                'description: Scope new projects with 10x reframing. Triggers include "/moonshot", "10x redesign". Excludes routine bug fixes.\n'
                '---\n# /moonshot\n',
                encoding="utf-8",
            )

            code, out, err = self._run_cli([
                "skill-match",
                "--task", "Let us do a 10x redesign of the billing pipeline",
                "--cwd", str(root),
                "--global-skills", str(skills_dir),
                "--json",
            ])
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            self.assertEqual([m["name"] for m in data["matches"]], ["moonshot"])
            self.assertIn("SKILL.md", data["pointers"])

            # Exclusion suppresses false match on routine bug fix
            code, out, err = self._run_cli([
                "skill-match",
                "--task", "routine bug fix for null pointer",
                "--cwd", str(root),
                "--global-skills", str(skills_dir),
                "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["matches"], [])

            # route --packet --with-skills attaches matched_skills + skill_pointers
            pkt = root / "pkt.md"
            pkt.write_text("# Packet\nRun /moonshot for 10x redesign of orchestrator\n", encoding="utf-8")
            db_path = root / "ocx.db"
            state_path = root / "state.json"
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "route", "--packet", str(pkt), "--repo", str(root),
                "--with-skills", "--global-skills", str(skills_dir), "--json",
            ])
            self.assertEqual(code, 0, err)
            route_payload = json.loads(out)
            self.assertEqual([m["name"] for m in route_payload["matched_skills"]], ["moonshot"])
            self.assertIn("moonshot", route_payload["skill_pointers"])

    def test_delegate_run_dry_run_and_recorded_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "ocx.db"
            state_path = root / "state.json"
            cfg_path = root / "config.json"
            out_dir = root / "artifacts"

            # Dry-run resolves command without calling subprocess
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "delegate-run", "--class", "research", "--prompt", "locate auth callers",
                "--harness", "codex", "--config-path", str(cfg_path), "--dry-run", "--json",
            ])
            self.assertEqual(code, 0, err)
            dry = json.loads(out)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["plan"]["harness"], "codex")
            self.assertIn("read-only", dry["command"])

            # Real run with patched subprocess returns compacted summary + records savings in SQLite
            verbose = "\n".join(f"line {i}: symbol details and context" for i in range(250))
            fake_completed = subprocess.CompletedProcess(args=["codex"], returncode=0, stdout=verbose, stderr="")
            with patch("ocx.delegate_runner.subprocess.run", return_value=fake_completed):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "delegate-run", "--class", "research", "--prompt", "locate auth callers",
                    "--harness", "codex", "--output-dir", str(out_dir), "--max-inline-chars", "600",
                    "--record", "--project", "demo", "--config-path", str(cfg_path), "--json",
                ])
            self.assertEqual(code, 0, err)
            res = json.loads(out)
            self.assertFalse(res["dry_run"])
            self.assertGreater(res["est_tokens_saved"], 0)
            self.assertTrue(Path(res["output_path"]).is_file())
            self.assertIn(res["output_path"], res["summary"])
            self.assertIsInstance(res["delegation_id"], int)

            conn = sqlite3.connect(str(db_path))
            try:
                row = conn.execute(
                    "SELECT task_class, worker_harness, raw_est_tokens, summary_tokens, outcome "
                    "FROM delegation_events WHERE rowid = ?",
                    (res["delegation_id"],),
                ).fetchone()
            finally:
                conn.close()
            self.assertEqual(
                row,
                ("research", "codex", res["full_chars"] // 4, res["summary_chars"] // 4, "completed"),
            )

    def test_reviewer_findings_corrupt_overwrite_isolation_and_adversarial_critic(self) -> None:
        from ocx.critic import resolve_critic_target

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corrupt = root / "corrupt-models.toml"
            corrupt.write_text("[[broken toml", encoding="utf-8")
            env_corrupt = {"OCX_MODELS_PATH": str(corrupt)}

            # models --init --overwrite recovers cleanly from a corrupt models.toml
            code, out, err = self._run_cli(
                ["models", "--init", "--overwrite", "--path", str(corrupt), "--json"],
                env_extra=env_corrupt,
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["status"], "initialized")

            # config --init --overwrite recovers cleanly from a corrupt config.json
            corrupt_cfg = root / "corrupt-config.json"
            corrupt_cfg.write_text("{broken json", encoding="utf-8")
            code, out, err = self._run_cli(
                ["config", "--init", "--overwrite", "--path", str(corrupt_cfg), "--json"],
            )
            self.assertEqual(code, 0, err)

            # [critics.adversarial] and [tiers.<critic>] default both affect resolve_critic_target
            adv_models = root / "adv-models.toml"
            adv_models.write_text(
                '[critics.adversarial]\nclaude = ["codex", "gpt-6.2-astra"]\n'
                '[tiers.claude]\ndefault = "claude-opus-6-0"\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"OCX_MODELS_PATH": str(adv_models)}, clear=False):
                rev, mod = resolve_critic_target("claude")
                self.assertEqual((rev, mod), ("codex", "gpt-6.2-astra"))
                rev2, mod2 = resolve_critic_target("codex")
                self.assertEqual((rev2, mod2), ("claude", "claude-opus-6-0"))

            # models --path does NOT bleed from OCX_MODELS_PATH
            clean_models = root / "clean-models.toml"
            clean_models.write_text('[tiers.claude]\nstandard = "claude-sonnet-6-1"\n', encoding="utf-8")
            code, out, err = self._run_cli(
                ["models", "--path", str(clean_models), "--json"],
                env_extra={"OCX_MODELS_PATH": str(adv_models)},
            )
            self.assertEqual(code, 0, err)
            info = json.loads(out)["harnesses"]["claude"]
            self.assertEqual(info["profile_models"]["standard"], "claude-sonnet-6-1")
            self.assertNotEqual(info["default_model"], "claude-opus-6-0")

    def test_run_auto_preserves_routed_effort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "demo"
            repo.mkdir()
            for args in (
                ["init", "-b", "main"],
                ["config", "user.email", "t@example.com"],
                ["config", "user.name", "Test"],
            ):
                subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            db_path = root / "ocx.db"
            state_path = root / "state.json"
            cfg_path = root / "config.json"
            code, _, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "docs-tweak", "--repo", str(repo), "--tier", "1",
                "--goal", "Update docs README typo", "--allow", "README.md", "--json",
            ])
            self.assertEqual(code, 0, err)

            # Without explicit --effort, run --executor auto keeps routed 'low' effort instead of forcing 'high'
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "run", "docs-tweak", "--executor", "auto", "--config-path", str(cfg_path), "--dry-run", "--json",
            ])
            self.assertEqual(code, 0, err)
            preview = json.loads(out)
            self.assertEqual(preview["effort"], "low")


if __name__ == "__main__":
    unittest.main()
