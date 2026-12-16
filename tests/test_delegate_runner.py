"""Hermetic tests for cross-harness read-only delegation runner."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from ocx.delegate_runner import (
    DelegationRunError,
    DelegationRunResult,
    build_delegate_command,
    build_delegate_env,
    run_delegation,
)
from ocx.harnesses import use_custom_harnesses
from ocx.routing_policy import DelegationPlan, resolve_delegation


class BuildDelegateCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        ctx = use_custom_harnesses({})
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def test_claude_argv_is_read_only_plan_mode(self) -> None:
        plan = resolve_delegation("research", harness="claude")
        argv = build_delegate_command(plan, "--flag-like prompt")
        self.assertEqual(
            argv,
            [
                "claude",
                "-p",
                "--model",
                plan.model,
                "--effort",
                plan.effort,
                "--permission-mode",
                "plan",
                "--strict-mcp-config",
                "--",
                "--flag-like prompt",
            ],
        )

    def test_codex_argv_without_cwd(self) -> None:
        plan = resolve_delegation("lens-review", harness="codex")
        argv = build_delegate_command(plan, "Audit diff for regressions")
        self.assertEqual(
            argv,
            [
                "codex",
                "exec",
                "--model",
                plan.model,
                "-c",
                f'model_reasoning_effort="{plan.effort}"',
                "--sandbox",
                "read-only",
                "--",
                "Audit diff for regressions",
            ],
        )

    def test_codex_argv_with_cwd_adds_dash_c(self) -> None:
        plan = resolve_delegation("lens-review", harness="codex")
        workdir = Path("/tmp/example-repo")
        argv = build_delegate_command(plan, "Audit diff", cwd=workdir)
        self.assertEqual(
            argv,
            [
                "codex",
                "exec",
                "--model",
                plan.model,
                "-c",
                f'model_reasoning_effort="{plan.effort}"',
                "--sandbox",
                "read-only",
                "-C",
                str(workdir),
                "--",
                "Audit diff",
            ],
        )

    def test_gemini_argv(self) -> None:
        plan = resolve_delegation("bulk-read", harness="gemini")
        argv = build_delegate_command(plan, "Extract exports")
        self.assertEqual(argv, ["gemini", "--approval-mode", "plan", "-m", plan.model, "--prompt=Extract exports"])

    def test_agy_argv(self) -> None:
        plan = replace(resolve_delegation("research", harness="agy"), model="flash")
        argv = build_delegate_command(plan, "Trace module graph")
        self.assertEqual(
            argv,
            ["agy", "--mode", "plan", "--model", "flash", "--effort", plan.effort,
             "--settings", '{"permissions":{"deny":["command(*)"]}}', "--prompt=Trace module graph"],
        )
        self.assertNotIn("-p", argv)

    def test_agy_argv_omits_model_for_auto(self) -> None:
        plan = replace(resolve_delegation("research", harness="agy"), model="auto")
        argv = build_delegate_command(plan, "Trace module graph")
        self.assertEqual(
            argv, ["agy", "--mode", "plan", "--effort", plan.effort,
                   "--settings", '{"permissions":{"deny":["command(*)"]}}', "--prompt=Trace module graph"],
        )

    def test_agy_argv_prompt_starting_with_dashes_stays_bound_to_prompt_flag(self) -> None:
        plan = replace(resolve_delegation("research", harness="agy"), model="flash")
        argv = build_delegate_command(plan, "--output-format json")
        self.assertEqual(argv[-1], "--prompt=--output-format json")
        self.assertIn(["--settings", '{"permissions":{"deny":["command(*)"]}}'],
                      [argv[i:i+2] for i in range(len(argv) - 1)])
        self.assertNotIn("--output-format json", argv)
        self.assertNotIn("-p", argv)

    def test_unsupported_harness_fails_closed(self) -> None:
        fake_plan = DelegationPlan(
            task_class="research",
            harness="custom-agent",
            family="other",
            model="custom-v1",
            profile="cheap",
            effort="low",
            claude_agent=None,
            command_hint="",
            reason="custom test",
        )
        with self.assertRaises(DelegationRunError):
            build_delegate_command(fake_plan, "Inspect files")

    def test_empty_prompt_rejected(self) -> None:
        plan = resolve_delegation("research", harness="claude")
        with self.assertRaises(ValueError):
            build_delegate_command(plan, "   ")


class RunDelegationTests(unittest.TestCase):
    def setUp(self) -> None:
        ctx = use_custom_harnesses({})
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

        tmp = tempfile.TemporaryDirectory(prefix="ocx-delegate-test-")
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name).resolve()
        self.output_dir = self.tmp_dir / "artifacts"

    def test_worker_environment_is_fresh_and_fallback_reuses_isolated_identity(self):
        parent = {"OCX_ROLE": "executor", "OCX_TASK_ID": "parent", "OCX_SESSION_ID": "session",
                  "HERDR_PANE_ID": "test:p1", "HERDR_SESSION": "parent", "CLAUDE_PROJECT_DIR": "root",
                  "PATH": "/bin", "PITLOOP_PROFILE": "personal", "PITLOOP_PROFILES_PATH": "/tmp/profiles.toml"}
        original = dict(parent)
        worker = build_delegate_env(parent, cwd=self.tmp_dir)
        self.assertEqual(parent, original)
        self.assertEqual({k for k in worker if k.startswith("OCX_")}, {"OCX_ROLE"})
        self.assertEqual(worker["OCX_ROLE"], "delegate")
        self.assertEqual(worker["PITLOOP_PROFILE"], "personal")
        self.assertEqual(worker["PITLOOP_PROFILES_PATH"], "/tmp/profiles.toml")
        self.assertNotIn("HERDR_PANE_ID", worker)
        seen = []
        def runner(argv, **kwargs):
            seen.append(kwargs["env"])
            return subprocess.CompletedProcess(argv, 1 if len(seen) == 1 else 0,
                                               "" if len(seen) == 1 else "ok", "model not found")
        with patch.dict("os.environ", parent, clear=True):
            result = run_delegation("research", "Read source", harness="agy", model="flash",
                                    runner=runner, output_dir=self.output_dir)
        self.assertEqual(len(seen), 2)
        self.assertIs(seen[0], seen[1])
        self.assertEqual(seen[0], worker)
        self.assertEqual(result.notes[0]["category"], "model_fallback")

    def test_optional_models_aliases_and_family_fences(self):
        for model in (None, "", "auto", " AUTO ", "flash", "flash_lite", "pro", "standard"):
            with self.subTest(model=model):
                result = run_delegation("research", "Read source", harness="agy", model=model, dry_run=True)
                self.assertEqual(result.plan.harness, "agy")
                self.assertTrue(result.plan.model.startswith("gemini-"))
                self.assertIn(result.plan.model, result.command)
        with self.assertRaisesRegex(ValueError, "does not match"):
            run_delegation("research", "Read source", harness="agy", model="haiku", dry_run=True)
        with self.assertRaisesRegex(ValueError, "allowed_subagent_families"):
            run_delegation("research", "Read source", harness="agy", model="flash",
                           allowed_families=["anthropic"], dry_run=True)

    def test_dry_run_never_invokes_runner(self) -> None:
        runner = Mock(side_effect=AssertionError("runner must not be called in dry_run"))
        result = run_delegation(
            "research",
            "Inventory test modules",
            harness="codex",
            cwd=self.tmp_dir,
            output_dir=self.output_dir,
            dry_run=True,
            runner=runner,
        )
        runner.assert_not_called()
        self.assertIsInstance(result, DelegationRunResult)
        self.assertTrue(result.dry_run)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.summary, "")
        self.assertIsNone(result.output_path)
        self.assertEqual(result.full_chars, 0)
        self.assertEqual(result.summary_chars, 0)
        self.assertEqual(result.est_tokens_saved, 0)
        self.assertEqual(result.plan.harness, "codex")
        self.assertIn("-C", result.command)
        self.assertFalse(self.output_dir.exists())

        payload = result.to_dict()
        encoded = json.dumps(payload)
        self.assertIn('"dry_run": true', encoded)
        self.assertIsInstance(payload["command"], list)
        self.assertIsInstance(payload["plan"], dict)

    def test_short_output_inline_and_persisted_with_zero_savings(self) -> None:
        raw_stdout = "  Found 3 modules:\n- alpha.py\n- beta.py\n- gamma.py\n"
        captured: dict[str, object] = {}

        def fake_runner(argv, *, capture_output, text, timeout, cwd):
            captured["argv"] = argv
            captured["capture_output"] = capture_output
            captured["text"] = text
            captured["timeout"] = timeout
            captured["cwd"] = cwd
            return subprocess.CompletedProcess(argv, 0, raw_stdout, "")

        result = run_delegation(
            "bulk-read",
            "List exported modules",
            harness="claude",
            cwd=self.tmp_dir,
            output_dir=self.output_dir,
            max_inline_chars=1800,
            timeout_sec=45.0,
            runner=fake_runner,
        )
        self.assertFalse(result.dry_run)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.summary, raw_stdout.strip())
        self.assertEqual(result.full_chars, len(raw_stdout))
        self.assertEqual(result.summary_chars, len(raw_stdout.strip()))
        self.assertEqual(result.est_tokens_saved, 0)
        self.assertGreaterEqual(result.duration_ms, 0)

        self.assertTrue(captured["capture_output"])
        self.assertTrue(captured["text"])
        self.assertEqual(captured["timeout"], 45.0)
        self.assertEqual(captured["cwd"], str(self.tmp_dir))

        self.assertIsNotNone(result.output_path)
        artifact = Path(result.output_path or "")
        self.assertTrue(artifact.is_file())
        self.assertEqual(artifact.parent, self.output_dir)
        self.assertRegex(
            artifact.name,
            r"^delegate-bulk-read-\d{8}T\d{6}Z-[0-9a-f]{8}\.md$",
        )
        self.assertEqual(artifact.read_text(encoding="utf-8"), raw_stdout)

    def test_long_output_compacts_summary_preserves_pointer_and_saves_tokens(self) -> None:
        lines = [f"Line {idx:03d}: symbol_entry_{idx:03d} -> detail payload value" for idx in range(120)]
        full_output = "\n".join(lines) + "\n"
        fake_runner = Mock(return_value=subprocess.CompletedProcess([], 0, full_output, ""))

        result = run_delegation(
            "research",
            "Map all symbols",
            harness="claude",
            output_dir=self.output_dir,
            max_inline_chars=600,
            runner=fake_runner,
        )
        self.assertEqual(result.exit_code, 0)
        self.assertIsNotNone(result.output_path)
        artifact = Path(result.output_path or "")
        self.assertEqual(artifact.read_text(encoding="utf-8"), full_output)

        pointer = f"[Full output saved to {artifact}]"
        self.assertIn(pointer, result.summary)
        self.assertIn("Line 000:", result.summary)
        self.assertIn("Line 119:", result.summary)
        self.assertIn("lines omitted", result.summary)
        self.assertLessEqual(len(result.summary), 600)
        self.assertEqual(result.full_chars, len(full_output))
        self.assertEqual(result.summary_chars, len(result.summary))
        self.assertGreater(result.est_tokens_saved, 0)
        self.assertEqual(
            result.est_tokens_saved,
            (len(full_output) - len(result.summary)) // 4,
        )

    def test_long_single_line_output_compacts_with_pointer(self) -> None:
        full_output = "HEAD_MARKER_" + ("x" * 3000) + "_TAIL_MARKER"
        fake_runner = Mock(return_value=subprocess.CompletedProcess([], 0, full_output, ""))

        result = run_delegation(
            "research",
            "Extract blob",
            harness="gemini",
            output_dir=self.output_dir,
            max_inline_chars=400,
            runner=fake_runner,
        )
        pointer = f"[Full output saved to {result.output_path}]"
        self.assertIn(pointer, result.summary)
        self.assertIn("HEAD_MARKER_", result.summary)
        self.assertIn("_TAIL_MARKER", result.summary)
        self.assertLessEqual(len(result.summary), 400)
        self.assertGreater(result.est_tokens_saved, 0)

    def test_allowed_families_reroutes_disallowed_google_harnesses(self) -> None:
        for requested in ("gemini", "agy"):
            with self.subTest(requested=requested):
                result = run_delegation(
                    "research",
                    "Inspect dependencies",
                    harness=requested,
                    allowed_families=("openai", "anthropic"),
                    dry_run=True,
                )
                self.assertIn(result.plan.family, ("openai", "anthropic"))
                self.assertNotEqual(result.plan.family, "google")
                self.assertNotIn(result.plan.harness, ("gemini", "agy"))

        codex_result = run_delegation(
            "lens-review",
            "Check edge cases",
            harness="codex",
            allowed_families=("openai", "anthropic"),
            dry_run=True,
        )
        self.assertEqual(codex_result.plan.harness, "codex")
        self.assertEqual(codex_result.plan.family, "openai")

    def test_custom_harness_fails_closed_even_when_registered(self) -> None:
        custom = {
            "localbox": {
                "family": "local",
                "executable": "localbox-cli",
                "default_model": "local-v1",
            }
        }
        with self.assertRaises(DelegationRunError):
            run_delegation(
                "research",
                "Read module",
                harness="localbox",
                custom_harnesses=custom,
                dry_run=True,
            )

    def test_nonzero_exit_raises_delegation_run_error_with_clean_stderr(self) -> None:
        fake_runner = Mock(
            return_value=subprocess.CompletedProcess(
                ["claude"],
                2,
                "",
                "\n  fatal error:   permission denied   on workspace \n\n",
            )
        )
        with self.assertRaises(DelegationRunError) as ctx:
            run_delegation(
                "research",
                "Check status",
                harness="claude",
                output_dir=self.output_dir,
                runner=fake_runner,
            )
        msg = str(ctx.exception)
        self.assertIn("status 2", msg)
        self.assertIn("fatal error: permission denied on workspace", msg)
        self.assertNotIn("\n", msg)

    def test_timeout_raises_delegation_run_error(self) -> None:
        fake_runner = Mock(side_effect=subprocess.TimeoutExpired(cmd=["codex"], timeout=15.0))
        with self.assertRaises(DelegationRunError) as ctx:
            run_delegation(
                "lens-review",
                "Review module",
                harness="codex",
                timeout_sec=15.0,
                output_dir=self.output_dir,
                runner=fake_runner,
            )
        self.assertIn("timed out", str(ctx.exception))

    def test_missing_binary_raises_delegation_run_error(self) -> None:
        fake_runner = Mock(side_effect=FileNotFoundError(2, "No such file or directory", "agy"))
        with self.assertRaises(DelegationRunError) as ctx:
            run_delegation(
                "research",
                "Inspect layout",
                harness="agy",
                output_dir=self.output_dir,
                runner=fake_runner,
            )
        self.assertIn("not found", str(ctx.exception))
        self.assertIn("agy", str(ctx.exception))

    def test_scope_escalation_propagates_to_resolved_plan(self) -> None:
        small = run_delegation("research", "Check files", harness="claude", files=2, dry_run=True)
        large = run_delegation("research", "Check files", harness="claude", files=20, dry_run=True)
        self.assertEqual(small.plan.profile, "cheap")
        self.assertEqual(large.plan.profile, "standard")
        self.assertNotEqual(small.plan.model, large.plan.model)

    def test_input_validation_guards(self) -> None:
        with self.assertRaises(ValueError):
            run_delegation("research", "", dry_run=True)
        with self.assertRaises(ValueError):
            run_delegation("research", "valid", max_inline_chars=0, dry_run=True)
        with self.assertRaises(ValueError):
            run_delegation("research", "valid", timeout_sec=0, dry_run=True)
        with self.assertRaises(ValueError):
            run_delegation("research", "valid", timeout_sec=True, dry_run=True)
        with self.assertRaises(ValueError):
            run_delegation("unknown-class", "valid", dry_run=True)

    def test_default_harness_is_claude_and_cwd_none_passed_to_runner(self) -> None:
        seen_cwd = []

        def fake_runner(argv, *, capture_output, text, timeout, cwd):
            seen_cwd.append(cwd)
            return subprocess.CompletedProcess(argv, 0, "ok\n", "")

        result = run_delegation(
            "research",
            "Quick lookup",
            output_dir=self.output_dir,
            runner=fake_runner,
        )
        self.assertEqual(result.plan.harness, "claude")
        self.assertEqual(seen_cwd, [None])
        self.assertEqual(result.summary, "ok")


if __name__ == "__main__":
    unittest.main()
