"""Model defaults, discovery, override routing, and bounded fallback contracts."""

from contextlib import redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from ocx.critic import build_critic_command, _is_model_not_found_error, run_critic_review
from ocx.delegate_runner import build_delegate_command, run_delegation, DelegationRunError
from ocx.harnesses import infer_harness_from_model, resolve_model_for_harness
from ocx.profile_models import discover_installed_models, load_model_overrides, resolve_role_profile
from tests.test_critic import managed_task, response_payload
from tests.test_mcp_server import McpTestCase


NATIVE_DEFAULT_MODELS = """
[roles]
executor = "standard"

[tiers.claude]
default = "auto"
cheap = "auto"
standard = "auto"
frontier = "auto"

[tiers.codex]
default = "auto"
cheap = "auto"
standard = "auto"
frontier = "auto"

[tiers.agy]
default = "auto"
cheap = "auto"
standard = "auto"
frontier = "auto"
"""


class ModelContracts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        # Isolated native-default tiers ("auto" = each harness CLI's live default), never the host file.
        (self.root / "models.toml").write_text(NATIVE_DEFAULT_MODELS, encoding="utf-8")
        env = patch.dict(os.environ, {"HOME": str(self.root),
                                     "OCX_MODELS_PATH": str(self.root / "models.toml"),
                                     "OCX_CONFIG_PATH": str(self.root / "config.json")})
        env.start()
        self.addCleanup(env.stop)

    def test_auto_commands_keep_effort(self):
        for harness in ("claude", "codex", "agy", "gemini"):
            for model in (None, "auto", " AUTO ", "", " "):
                with self.subTest(harness=harness, model=model):
                    argv = build_critic_command(harness, model, self.root, "review")
                    self.assertNotIn("--model", argv)
                    self.assertNotIn(None, argv)
                    if harness != "gemini":
                        self.assertTrue("--effort" in argv or 'model_reasoning_effort="high"' in argv)
                    result = run_delegation("research", "read", harness=harness, model="auto", dry_run=True)
                    argv = build_delegate_command(replace(result.plan, model=model), "read")
                    self.assertNotIn("--model", argv)
                    self.assertNotIn("-m", argv)

    def test_custom_auto_template_removes_model_pair(self):
        custom = {"local": {"family": "local", "executable": "local-cli",
                            "default_model": "auto", "herdr_kind": "local",
                            "critic_argv_template": ["--model", "{model}", "--cwd", "{cwd}", "{prompt}"]}}
        argv = build_critic_command("local", "auto", self.root, "review", custom_harnesses=custom)
        self.assertEqual(argv, ["local-cli", "--cwd", str(self.root), "review"])

    def test_critic_retry_stops_after_one_failure(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 1, "", "unknown model"))
        report = run_critic_review(managed_task(), base_sha="base", head_sha="head", diff_text="+changed",
                                   round_num=1, reviewer="codex", model="gpt-next", runner=runner, load_base_rules=False)
        self.assertEqual(report.verdict, "error")
        self.assertEqual(runner.call_count, 2)
        self.assertEqual(report.notes, ())

    def test_no_retry_for_auto_or_unrelated_failure(self):
        for model, diagnostic in (("auto", "unknown model"), ("gpt-next", "rate limited")):
            runner = Mock(return_value=subprocess.CompletedProcess([], 1, "", diagnostic))
            report = run_critic_review(managed_task(), base_sha="base", head_sha="head", diff_text="+changed",
                                       round_num=1, reviewer="codex", model=model, runner=runner, load_base_rules=False)
            self.assertEqual(report.verdict, "error")
            self.assertEqual(runner.call_count, 1)
            runner.reset_mock()
            with self.assertRaises(DelegationRunError):
                run_delegation("research", "read", model=model, runner=runner)
            self.assertEqual(runner.call_count, 1)

    def test_models_discovery_cli_json(self):
        from ocx import cli
        output = io.StringIO()
        with patch("ocx.profile_models.discover_installed_models", return_value={"codex": {"model": "auto", "available": True}}) as discovery, redirect_stdout(output):
            self.assertEqual(cli.main(["models", "--discover", "--write-cache", "--json"]), 0)
        discovery.assert_called_once_with(write_cache=True)
        self.assertEqual(json.loads(output.getvalue())["codex"]["model"], "auto")

    def test_harness_inference_and_passthrough(self):
        families = {"claude": ["claude-sonnet-6", "opus", "sonnet", "haiku"],
                    "codex": ["gpt-7.5-preview", "o1", "o1-next", "o3", "o3-next", "o4", "o4-next", "codex", "codex-next"],
                    "agy": ["gemini-next", "flash", "hydrogen"],
                    None: [None, "", "auto", "other-next", "o35"]}
        for family, models in families.items():
            for model in models:
                self.assertEqual(infer_harness_from_model(model), family)
        self.assertEqual(infer_harness_from_model(" GPT-7 "), "codex")
        for model in ("other-next", "gpt-7.5-preview", "auto"):
            self.assertEqual(resolve_model_for_harness("codex", model), model)

    def test_auto_aliases_roles(self):
        path = self.root / "models.toml"
        for alias in ("haiku", "sonnet", "opus"):
            path.write_text(f'[tiers.claude]\ncheap="{alias}"\nstandard="AUTO"\n[roles]\nreader="frontier"\n')
            overrides = load_model_overrides(path)
            self.assertEqual(overrides.tiers["claude"]["cheap"], alias)
            self.assertEqual(overrides.tiers["claude"]["standard"], "auto")
            self.assertEqual(resolve_role_profile("reader", overrides), "frontier")
            self.assertEqual(resolve_role_profile("executor", overrides), "standard")
            self.assertEqual(resolve_role_profile("designer", overrides), "frontier")
        path.write_text('[roles]\nreader="unknown"\n')
        with self.assertRaises(ValueError):
            load_model_overrides(path)

    def test_discovery_and_atomic_cache(self):
        for relative, content in {".claude/settings.json": '{"model":"sonnet"}',
                                  ".codex/config.toml": 'model="gpt-next"',
                                  ".gemini/antigravity-cli/settings.json": '{"model":"gemini-next"}'}.items():
            path = self.root / relative
            path.parent.mkdir(parents=True)
            path.write_text(content)
        with patch("ocx.profile_models.shutil.which", return_value="/bin/cli"):
            result = discover_installed_models(self.root)
            self.assertFalse((self.root / ".cache").exists())
            self.assertEqual(result["codex"]["model"], "gpt-next")
            self.assertEqual(result["claude"]["model"], "sonnet")
            self.assertEqual(result["agy"]["model"], "gemini-next")
            self.assertTrue(result["agy"]["available"])
            discover_installed_models(self.root, write_cache=True)
        self.assertEqual(json.loads((self.root / ".cache/ocx/discovered-models.json").read_text()), result)
        for path in (self.root / ".claude/settings.json", self.root / ".codex/config.toml"):
            path.write_text("broken[")
        (self.root / ".gemini/antigravity-cli/settings.json").unlink()
        with patch("ocx.profile_models.shutil.which", return_value=None):
            result = discover_installed_models(self.root)
        self.assertTrue(all(item == {"model": "auto", "available": False} for item in result.values()))

    def test_error_detection(self):
        for text in ("MODEL_NOT_FOUND", "model xyz not found", "Unknown model", "invalid model", "deprecated model", "model xyz does not exist", "unsupported model"):
            self.assertTrue(_is_model_not_found_error(text), text)
        self.assertFalse(_is_model_not_found_error("rate limit exceeded"))

    def test_critic_fallback_once(self):
        runner = Mock(side_effect=[subprocess.CompletedProcess([], 1, "", "model_not_found"),
                                  subprocess.CompletedProcess([], 0, json.dumps(response_payload()), "")])
        report = run_critic_review(managed_task(), base_sha="base", head_sha="head", diff_text="+changed",
                                   round_num=1, reviewer="codex", model="gpt-next", runner=runner, load_base_rules=False)
        self.assertEqual(report.verdict, "approve")
        self.assertEqual(runner.call_count, 2)
        self.assertIn("gpt-next", runner.call_args_list[0].args[0])
        self.assertNotIn("--model", runner.call_args_list[1].args[0])
        self.assertEqual(report.notes[0].category, "model_fallback")

    def test_delegation_retry_is_bounded(self):
        for success in (True, False):
            runner = Mock(side_effect=[subprocess.CompletedProcess([], 1, "", "unknown model"),
                                      subprocess.CompletedProcess([], 0 if success else 1, "read output", "unknown model")])
            if success:
                result = run_delegation("research", "read", model="gpt-next", runner=runner, output_dir=self.root)
                self.assertEqual(result.plan.harness, "codex")
                self.assertEqual(result.notes[0]["category"], "model_fallback")
            else:
                with self.assertRaises(DelegationRunError):
                    run_delegation("research", "read", model="gpt-next", runner=runner)
            self.assertEqual(runner.call_count, 2)
            self.assertNotIn("--model", runner.call_args.args[0])

    def test_delegation_preserves_explicit_model_family(self):
        result = run_delegation("research", "read", model="gpt-7",
                                allowed_families=("openai",), dry_run=True)
        self.assertEqual(result.plan.harness, "codex")
        self.assertEqual(result.plan.model, "gpt-7")
        self.assertIn("gpt-7", result.command)
        with patch("ocx.delegate_runner.resolve_delegation") as resolve:
            with self.assertRaisesRegex(ValueError, "refusing harness rerouting"):
                run_delegation("research", "read", model="gpt-7",
                               allowed_families=("anthropic",), dry_run=True)
            with self.assertRaisesRegex(ValueError, "does not match harness"):
                run_delegation("research", "read", harness="claude", model="gpt-7", dry_run=True)
        resolve.assert_not_called()
        result = run_delegation("research", "read", model="auto",
                                allowed_families=("openai",), dry_run=True)
        self.assertEqual(result.plan.harness, "codex")
        self.assertEqual(result.plan.model, "auto")


class McpModelContracts(McpTestCase):
    def run_cli(self, *args):
        from ocx import cli
        output = io.StringIO()
        with redirect_stdout(output):
            status = cli.main(["--db", str(self.db), "--state-out", str(self.state), *args])
        self.assertEqual(status, 0, output.getvalue())
        return json.loads(output.getvalue())

    def test_cli_cut_and_run_infer_model(self):
        repo = self.make_repo()
        with patch("ocx.cli.suggest_route", side_effect=AssertionError("should infer")):
            result = self.run_cli("cut", "cli-model", "--repo", str(repo), "--goal", "test", "--model", "gpt-7.5-preview", "--json")
        self.assertEqual(result["task"]["executor"], "codex")
        self.assertEqual(result["task"]["model"], "gpt-7.5-preview")
        for executor in ([], ["--executor", "auto"]):
            result = self.run_cli("run", "cli-model", "--model", "claude-sonnet-6", "--dry-run", "--json", *executor)
            self.assertEqual(result["executor"], "claude")
            self.assertEqual(result["model"], "claude-sonnet-6")

    def test_cli_review_infers_reviewer_from_model(self):
        repo = self.make_repo()
        task = self.dispatch_task(repo)["task"]
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        for model, reviewer in (("gpt-7", "codex"), ("claude-sonnet-6", "claude")):
            with self.subTest(model=model):
                result = self.run_cli("review", "task-one", "--dry-run", "--model", model, "--json")
                self.assertEqual(result["reviewer"], reviewer)
                self.assertEqual(result["model"], model)

    def test_dispatch_infers_new_model(self):
        repo = self.make_repo()
        with patch("ocx.mcp_server.suggest_route", side_effect=AssertionError("should infer")):
            result, error = self.call("pitloop_dispatch", {"repo": str(repo), "task_id": "model-test", "goal": "test", "model": "gpt-7.5-preview", "dry_run": True})
        self.assertFalse(error, result)
        self.assertEqual(result["route"]["executor"], "codex")
        self.assertEqual(result["route"]["model"], "gpt-7.5-preview")

    def test_delegate_infers_new_model(self):
        result, error = self.call("pitloop_delegate", {"task_class": "research", "prompt": "read", "model": "claude-sonnet-6", "dry_run": True})
        self.assertFalse(error, result)
        self.assertEqual(result["harness"], "claude")
        self.assertEqual(result["model"], "claude-sonnet-6")

    def test_gate_forwards_model_and_guard(self):
        repo = self.make_repo()
        task = self.dispatch_task(repo)["task"]
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        with patch("ocx.mcp_server.run_critic_review", side_effect=lambda t, **kw: self.critic_report(t, kw)) as runner:
            result, error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True, "model": "gpt-7.5-preview"})
        self.assertFalse(error, result)
        self.assertEqual(runner.call_args.kwargs["model"], "gpt-7.5-preview")
        self.assertEqual(runner.call_args.kwargs["reviewer"], "codex")
        self.assertTrue(runner.call_args.kwargs["enforce_opposite_vendor"])
