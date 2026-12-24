"""Provider identity, unified harness registry, post-fallback provider checks, review policy
parity, and honest lesson delivery stages (PITLOOP_AUTO_MW) across CLI, MCP, and loop.

Hermetic: every critic and worker is a fake runner or a temp-dir Python script.
"""

from __future__ import annotations

import contextlib
from dataclasses import replace
import functools
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from ocx import cli as ocx_cli
from ocx import mcp_server
from ocx import middleware
from ocx.admission import resolve_review_policy
from ocx.critic import review_identity_payload, run_critic_review
from ocx.adapters import get_adapter
from ocx.backends import BackendError, ExecutorPoolBackend, InPlaceBackend, SubprocessBackend
from ocx.containers import ContainerBackend
from ocx.schema import ContainerSpec, LaunchPlan
from ocx.harness_manifests import (
    HarnessManifestError, _validate_manifest, default_manifest_dirs, discover_manifest_specs,
)
from ocx.harnesses import (
    BUILTIN_HARNESS_SPECS, build_registry, enabled_harness_names, harness_sends_model, model_provider_from_name,
    resolve_model_for_harness,
    parse_custom_harnesses, resolve_enabled_registry, resolve_model_provider, resolve_provider_host,
    select_opposite_family_critic,
)
from ocx.routing_policy import pair_opposite_critic
from ocx.mcp_server import PitloopMcpServer
from ocx.schema import ManagedTask
from ocx.state_machine import TaskStateMachine
from ocx.worktree import remove_worktree
from tests.test_loop_cli_e2e import GIT, WORKER_SCRIPT, ZERO
from tests._pitloop_shim import install_pitloop_shim_for_module


def setUpModule() -> None:
    # CI has no installed `pitloop`; the launcher resolver needs a resolvable name (test-only shim).
    install_pitloop_shim_for_module()

NOW = "2026-12-01T12:00:00+00:00"
DIFF = "diff --git a/src/a.py b/src/a.py\n+A = 1\n"
AIDER = {"aider": {"bundled": True}}
# A known-independent fallback fixture: aider with pinned provider metadata, so the fallback
# command (no --model, discovered model "auto") passes the pre-launch independence proof and the
# post-launch executed-provider checks below are still exercised. Unpinned AIDER + "auto" is
# refused before any secondary launch (R4 blocker 2).
AIDER_PINNED_OPENAI = {"aider": {"bundled": True, "model_provider": "openai"}}
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
}
MARKER = "## Pitloop Context (auto)"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run([GIT, "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def verdict_json(files: list[str] | None = None, verdict: str = "approve") -> str:
    payload = {"verdict": verdict, "summary": "reviewed", "blockers": [], "notes": []}
    if files is not None:
        payload["reviewed_files"] = files
    return json.dumps(payload)


def managed_task(**changes) -> ManagedTask:
    return replace(ManagedTask(
        project="repo-alpha", task_id="task-001", repo_root="/nonexistent/repo-alpha",
        branch="task-001", base_ref="main", base_sha="base-sha",
        worktree="/nonexistent/repo-alpha-worktrees/task-001", goal="Handle input.",
        acceptance_cmd="true", allowed_paths=("src/a.py",),
        tier=2, executor="claude", model="claude-sonnet-5-5", state="reviewing",
        herdr_pane_id=None, herdr_agent=None, herdr_state=None, backend=None,
        review_rounds=0, last_review_lane=None, reason=None, created_at=NOW,
        updated_at=NOW, started_at=NOW, completed_at=None,
    ), **changes)


class _HomeCase(unittest.TestCase):
    """A temp HOME so harness discovery never reads the real machine."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        home = self.tmp / "home"
        home.mkdir()
        env = mock.patch.dict(os.environ, {
            **GIT_ENV, "HOME": str(home), "CODEX_HOME": str(home / ".codex"),
            "PITLOOP_PROFILES_PATH": str(self.tmp / "no-profiles.toml"),
            "OCX_MODELS_PATH": str(self.tmp / "no-models.toml"),
        })
        env.start()
        self.addCleanup(env.stop)
        for key in ("PITLOOP_PROFILE", "OCX_CONFIG_PATH", "PITLOOP_HARNESS_DIR", "PITLOOP_AUTO_MW"):
            os.environ.pop(key, None)


# --------------------------------------------------------------------------- 1. identity


class ProviderResolutionTests(_HomeCase):
    def test_aider_running_sonnet_is_anthropic_not_aider(self) -> None:
        provider, evidence = resolve_model_provider("aider", custom=AIDER)
        self.assertEqual(provider, "anthropic")
        self.assertEqual(evidence, "default_model:sonnet")
        # The same holds for a custom harness whose family names the CLI.
        custom = {"myaider": {"family": "aider", "executable": "aider", "default_model": "sonnet"}}
        self.assertEqual(resolve_model_provider("myaider", custom=custom)[0], "anthropic")

    def test_explicit_model_name_wins_over_harness(self) -> None:
        self.assertEqual(resolve_model_provider("aider", "gpt-6.1-sol", custom=AIDER), ("openai", "model_name:gpt-6.1-sol"))
        self.assertEqual(resolve_model_provider("aider", "anthropic/claude-opus-5-5", custom=AIDER)[0], "anthropic")
        self.assertEqual(resolve_model_provider("aider", "openrouter/google/gemini-2.5-pro", custom=AIDER)[0], "google")
        self.assertEqual(resolve_model_provider("claude", "opus")[0], "anthropic")
        self.assertEqual(resolve_model_provider("codex", "mini")[0], "openai")  # harness alias resolves first
        self.assertEqual(resolve_model_provider("agy", "flash")[0], "google")

    def test_unmapped_models_are_unknown_never_guessed_from_the_cli(self) -> None:
        for harness, custom in (("aider", AIDER), ("codex", None), ("claude", None)):
            with self.subTest(harness=harness):
                provider, evidence = resolve_model_provider(harness, "my-custom-endpoint", custom=custom)
                self.assertEqual(provider, "unknown")
                self.assertEqual(evidence, "unmapped_model:my-custom-endpoint")
        self.assertIsNone(model_provider_from_name("claudette-7b"))
        self.assertIsNone(model_provider_from_name("auto"))

    def test_auto_model_uses_only_pinned_metadata(self) -> None:
        self.assertEqual(resolve_model_provider("codex", "auto"), ("openai", "harness_metadata:codex"))
        self.assertEqual(resolve_model_provider("aider", "auto", custom=AIDER)[0], "unknown")

    def test_local_host_is_not_a_model_origin(self) -> None:
        custom = {"ollama": {"bundled": True}}
        unmapped_local = {"ollama": {"bundled": True, "default_model": "llama3:8b"}}
        self.assertEqual(resolve_provider_host("ollama", custom=custom), "local")
        self.assertEqual(resolve_provider_host("claude"), "vendor")
        self.assertEqual(resolve_model_provider("ollama", custom=unmapped_local),
                         ("unknown", "local_host_unmapped_model:ollama"))
        self.assertEqual(resolve_model_provider("ollama", custom=custom),
                         ("qwen", "default_model:qwen2.5-coder:32b"))
        self.assertEqual(resolve_model_provider("ollama", "gpt-oss:20b", custom=custom)[0], "openai")

    def test_builtins_and_bundled_manifests_carry_provider_metadata(self) -> None:
        # Only the invariants this packet owns: each built-in we ship names its model provider.
        for name, provider in (("claude", "anthropic"), ("codex", "openai"), ("agy", "google"), ("gemini", "google")):
            self.assertEqual(BUILTIN_HARNESS_SPECS[name].model_provider, provider, name)
        for spec in BUILTIN_HARNESS_SPECS.values():
            self.assertNotIn(spec.model_provider, ("", "unknown"), spec.name)
        bundled = build_registry({}, include_bundled_manifests=True)
        self.assertEqual(bundled["ollama"].provider_host, "local")
        for name in ("aider", "goose", "ollama", "opencode"):
            self.assertEqual(bundled[name].model_provider, "unknown", name)

    def test_manifest_provider_keys_are_strictly_validated(self) -> None:
        base = {"name": "zed", "family": "zfam", "executable": "zed", "default_model": "m1"}
        for provider in ("openai", "deepseek", "mistral", "qwen"):
            with self.subTest(provider=provider):
                spec = _validate_manifest(
                    {"harness": {**base, "model_provider": provider, "provider_host": "local"}}, "zed.toml"
                )
                self.assertEqual((spec.model_provider, spec.provider_host), (provider, "local"))
        for bad in ({"model_provider": "acme"}, {"provider_host": "cloud"}, {"model_providers": "openai"},
                    {"model_provider": ""}):
            with self.subTest(bad=bad), self.assertRaises(HarnessManifestError):
                _validate_manifest({"harness": {**base, **bad}}, "zed.toml")

    def test_custom_config_provider_keys_are_validated(self) -> None:
        for provider in ("google", "deepseek", "mistral", "qwen"):
            with self.subTest(provider=provider):
                good = {"x1": {"family": "f", "executable": "x", "default_model": "m", "model_provider": provider}}
                self.assertEqual(parse_custom_harnesses(good)["x1"].model_provider, provider)
                bundled_override = build_registry({"aider": {"bundled": True, "model_provider": provider}})
                self.assertEqual(bundled_override["aider"].model_provider, provider)
        with self.assertRaises(ValueError):
            parse_custom_harnesses({"x1": {"family": "f", "executable": "x", "default_model": "m", "model_provider": "acme"}})
        with self.assertRaises(ValueError):
            build_registry({"aider": {"bundled": True, "model_provider": "acme"}})


class RoutePrefixAndBindingTests(_HomeCase):
    """R1-1 and R1-2: transport prefixes and unsent model overrides prove nothing."""

    def test_route_prefixes_are_not_model_origin(self) -> None:
        for model in ("openai/my-custom-endpoint", "vertex_ai/mystery-coder", "openrouter/acme/x-1",
                      "bedrock/mystery-model", "ollama/llama3"):
            with self.subTest(model=model):
                self.assertIsNone(model_provider_from_name(model))
                self.assertEqual(resolve_model_provider("aider", model, custom=AIDER)[0], "unknown")
        # The model segment itself still counts across proprietary and open-weight families.
        self.assertEqual(resolve_model_provider("aider", "openai/gpt-6.1-sol", custom=AIDER)[0], "openai")
        self.assertEqual(resolve_model_provider("aider", "bedrock/claude-opus-5-5", custom=AIDER)[0], "anthropic")
        self.assertEqual(resolve_model_provider("aider", "vertex_ai/qwen2.5-coder", custom=AIDER)[0], "qwen")
        self.assertEqual(resolve_model_provider("aider", "openrouter/qwen/qwq-32b", custom=AIDER)[0], "qwen")
        self.assertEqual(
            resolve_model_provider("aider", "openrouter/deepseek/deepseek-v4.1-flash-1214", custom=AIDER)[0],
            "deepseek",
        )
        for mistral_leaf in ("mistral-5-flash", "magistral-medium", "voxtral-small"):
            with self.subTest(mistral_leaf=mistral_leaf):
                self.assertEqual(
                    resolve_model_provider("aider", f"openrouter/mistralai/{mistral_leaf}", custom=AIDER)[0],
                    "mistral",
                )

    def test_open_weight_vendors_enforce_opposite_vendor_critic_independence(self) -> None:
        omp_pair = {
            "omp": {
                "family": "omp",
                "executable": "omp",
                "default_model": "openrouter/mistralai/mistral-5-flash",
                "argv_template": ["-p", "--model", "{model}", "--", "{prompt}"],
                "critic_argv_template": ["-p", "--model", "{model}", "--", "{prompt}"],
            },
            "omp-critic": {
                "family": "omp-critic",
                "executable": "omp",
                "default_model": "openrouter/deepseek/deepseek-v4.1-flash-1214",
                "critic_argv_template": ["-p", "--model", "{model}", "--", "{prompt}"],
            },
        }
        # Mixed-state check: proprietary Claude author vs open-weight DeepSeek critic,
        # and Mistral author vs DeepSeek critic (different vendor + different family) PASS;
        # Mistral author vs Mistral critic (same vendor, different family) FAILS CLOSED.
        self.assertEqual(
            resolve_model_provider("omp", "openrouter/mistralai/mistral-5-flash", custom=omp_pair, role="worker")[0],
            "mistral",
        )
        self.assertEqual(
            resolve_model_provider("omp-critic", "openrouter/deepseek/deepseek-v4.1-flash-1214", custom=omp_pair, role="critic")[0],
            "deepseek",
        )
        ok_runner = mock.Mock(
            return_value=subprocess.CompletedProcess(
                ["omp"], 0, '{"verdict":"approve","summary":"All invariants hold.","blockers":[],"notes":[]}', ""
            )
        )
        prop_author = run_critic_review(
            managed_task(executor="claude", model="sonnet"),
            base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF, round_num=1,
            reviewer="omp-critic", model="openrouter/deepseek/deepseek-v4.1-flash-1214",
            runner=ok_runner, load_base_rules=False, custom_harnesses=omp_pair,
            available_fn=lambda exe: True, enforce_opposite_vendor=True, now_iso=NOW,
        )
        self.assertEqual((prop_author.verdict, prop_author.author_provider, prop_author.reviewer_provider),
                         ("approve", "anthropic", "deepseek"))
        passed = run_critic_review(
            managed_task(executor="omp", model="openrouter/mistralai/mistral-5-flash"),
            base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF, round_num=1,
            reviewer="omp-critic", model="openrouter/deepseek/deepseek-v4.1-flash-1214",
            runner=ok_runner, load_base_rules=False, custom_harnesses=omp_pair,
            available_fn=lambda exe: True, enforce_opposite_vendor=True, now_iso=NOW,
        )
        self.assertEqual((passed.verdict, passed.author_provider, passed.reviewer_provider), ("approve", "mistral", "deepseek"))
        blocked_runner = mock.Mock()
        same_vendor = run_critic_review(
            managed_task(executor="omp", model="openrouter/mistralai/mistral-5-flash"),
            base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF, round_num=1,
            reviewer="omp-critic", model="openrouter/mistralai/codestral-2508",
            runner=blocked_runner, load_base_rules=False, custom_harnesses=omp_pair,
            available_fn=lambda exe: True, enforce_opposite_vendor=True, now_iso=NOW,
        )
        self.assertEqual(
            (same_vendor.verdict, same_vendor.author_provider, same_vendor.reviewer_provider),
            ("error", "mistral", "mistral"),
        )
        self.assertIn("same-vendor critic refused", same_vendor.summary)
        blocked_runner.assert_not_called()

    def test_route_prefixed_unknown_author_fails_closed(self) -> None:
        runner = mock.Mock()
        report = run_critic_review(
            managed_task(executor="aider", model="openai/my-custom-endpoint"),
            base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF, round_num=1, runner=runner,
            load_base_rules=False, custom_harnesses=AIDER, available_fn=lambda exe: True,
            enforce_opposite_vendor=True, now_iso=NOW,
        )
        self.assertEqual((report.verdict, report.author_provider), ("error", "unknown"))
        runner.assert_not_called()

    def test_model_binding_is_detected_per_role(self) -> None:
        custom = {**AIDER, "goose": {"bundled": True}}
        self.assertTrue(harness_sends_model("claude", custom=custom))
        self.assertTrue(harness_sends_model("aider", custom=custom))
        self.assertTrue(harness_sends_model("aider", role="critic", custom=custom))
        self.assertFalse(harness_sends_model("goose", custom=custom))
        self.assertTrue(get_adapter("aider", custom_harnesses=custom).sends_model)
        self.assertFalse(get_adapter("goose", custom_harnesses=custom).sends_model)
        self.assertTrue(get_adapter("claude").sends_model)

    def test_unsent_worker_model_never_names_the_author_provider(self) -> None:
        custom = {"goose": {"bundled": True}}
        self.assertEqual(resolve_model_provider("goose", "gpt-6.1-sol", custom=custom, role="worker"),
                         ("unknown", "model_not_sent:goose"))
        self.assertEqual(resolve_model_provider("aider", "gpt-6.1-sol", custom=AIDER, role="worker")[0], "openai")
        pinned = {"pin": {"family": "p", "executable": "p", "default_model": "m", "model_provider": "google",
                          "argv_template": ["{prompt}"]}}
        self.assertEqual(resolve_model_provider("pin", "gpt-6.1-sol", custom=pinned, role="worker")[0], "google")

    def nomodel_critic(self) -> dict:
        return {"nomodel": {"family": "nm", "executable": "nm", "default_model": "gpt-6.1-sol",
                            "critic_argv_template": ["review", "{prompt}"]}}

    def test_unsent_critic_model_cannot_establish_independence(self) -> None:
        runner = mock.Mock()
        report = run_critic_review(
            managed_task(), base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF, round_num=1,
            reviewer="nomodel", model="gpt-6.1-sol", runner=runner, load_base_rules=False,
            custom_harnesses=self.nomodel_critic(), available_fn=lambda exe: True,
            enforce_opposite_vendor=True, now_iso=NOW,
        )
        self.assertEqual(report.verdict, "error")
        self.assertEqual(report.reviewer_provider, "unknown")
        self.assertIn("reviewer model provider is unknown", report.summary)
        runner.assert_not_called()

    def test_unsent_critic_model_is_never_recorded_as_executed(self) -> None:
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, verdict_json(), ""))
        report = run_critic_review(
            managed_task(), base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF, round_num=1,
            reviewer="nomodel", model="gpt-6.1-sol", runner=runner, load_base_rules=False,
            custom_harnesses=self.nomodel_critic(), available_fn=lambda exe: True, now_iso=NOW,
        )
        self.assertEqual(report.verdict, "approve")
        self.assertEqual(report.reviewer_requested_model, "gpt-6.1-sol")
        self.assertEqual(report.reviewer_executed_model, "auto")
        self.assertEqual(report.reviewer_provider, "unknown")
        self.assertNotIn("gpt-6.1-sol", runner.call_args.args[0])
        # A template that binds {model} sends it, so the same request does count.
        bound = {"bound": {"family": "bm", "executable": "bm", "default_model": "x",
                           "critic_argv_template": ["--model", "{model}", "{prompt}"]}}
        report = run_critic_review(
            managed_task(), base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF, round_num=1,
            reviewer="bound", model="gpt-6.1-sol", runner=runner, load_base_rules=False,
            custom_harnesses=bound, available_fn=lambda exe: True, enforce_opposite_vendor=True, now_iso=NOW,
        )
        self.assertEqual((report.verdict, report.reviewer_provider), ("approve", "openai"))


class OppositeProviderSelectionTests(_HomeCase):
    def test_aider_sonnet_author_refuses_claude_and_picks_codex(self) -> None:
        available = lambda exe: exe in ("claude", "codex")  # noqa: E731
        critic = select_opposite_family_critic("aider", custom=AIDER, available_fn=available)
        self.assertEqual(critic, "codex")
        self.assertEqual(resolve_model_provider(critic)[0], "openai")
        self.assertEqual(select_opposite_family_critic("aider", custom=AIDER, available_fn=available, strict=True), "codex")

    def test_aider_running_gpt_may_get_claude(self) -> None:
        critic = select_opposite_family_critic(
            "aider", custom=AIDER, author_model="gpt-6.1-sol", available_fn=lambda exe: exe == "claude", strict=True,
        )
        self.assertEqual(critic, "claude")

    def test_strict_selection_fails_closed_for_unknown_author(self) -> None:
        with self.assertRaisesRegex(ValueError, "author model provider is unknown"):
            select_opposite_family_critic("aider", custom=AIDER, author_model="my-custom-endpoint", strict=True)
        # Non-strict keeps the legacy family rule for authors without provider evidence.
        self.assertIn(select_opposite_family_critic("aider", custom=AIDER, author_model="my-custom-endpoint"),
                      BUILTIN_HARNESS_SPECS)

    def test_routing_pairs_the_critic_against_the_resolved_author_model(self) -> None:
        # R1-7: an Aider author on a GPT model never gets Codex; on Sonnet it never gets Claude.
        self.assertNotEqual(pair_opposite_critic("aider", custom_harnesses=AIDER, author_model="gpt-6.1-sol")[0], "codex")
        self.assertNotEqual(pair_opposite_critic("aider", custom_harnesses=AIDER, author_model="sonnet")[0], "claude")
        self.assertEqual(pair_opposite_critic("aider", custom_harnesses=AIDER)[0], "codex")

    def test_strict_selection_never_returns_an_unknown_provider_critic(self) -> None:
        custom = {**AIDER, "opencode": {"bundled": True}}
        for author in ("claude", "codex"):
            critic = select_opposite_family_critic(author, custom=custom, strict=True,
                                                   available_fn=lambda exe: exe in ("opencode", "aider"))
            self.assertNotEqual(resolve_model_provider(critic, custom=custom)[0], "unknown")
            self.assertNotEqual(resolve_model_provider(critic, custom=custom)[0], resolve_model_provider(author)[0])


# --------------------------------------------------------------------------- 2 + 3. critic runs


class CriticProviderPolicyTests(_HomeCase):
    def review(self, task: ManagedTask, runner, **kwargs):
        return run_critic_review(
            task, base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF, round_num=1,
            runner=runner, load_base_rules=False, custom_harnesses=kwargs.pop("custom", AIDER),
            available_fn=kwargs.pop("available_fn", lambda exe: True), now_iso=NOW, **kwargs,
        )

    def test_unknown_author_provider_fails_closed_before_any_critic_runs(self) -> None:
        runner = mock.Mock()
        task = managed_task(executor="aider", model="my-custom-endpoint")
        report = self.review(task, runner, enforce_opposite_vendor=True)
        self.assertEqual(report.verdict, "error")
        self.assertIn("author model provider is unknown", report.summary)
        self.assertEqual(report.author_provider, "unknown")
        self.assertTrue(report.enforce_opposite_vendor)
        runner.assert_not_called()

    def test_unknown_reviewer_provider_fails_closed_before_any_critic_runs(self) -> None:
        runner = mock.Mock()
        report = self.review(managed_task(), runner, reviewer="aider", model="my-custom-endpoint",
                             enforce_opposite_vendor=True)
        self.assertEqual(report.verdict, "error")
        self.assertEqual((report.author_provider, report.reviewer_provider), ("anthropic", "unknown"))
        self.assertIn("reviewer model provider is unknown", report.summary)
        runner.assert_not_called()

    def test_same_provider_reviewer_is_refused_even_across_cli_families(self) -> None:
        runner = mock.Mock()
        report = self.review(managed_task(executor="aider", model="sonnet"), runner, reviewer="claude",
                             enforce_opposite_vendor=True)
        self.assertEqual(report.verdict, "error")
        self.assertIn("same-vendor critic refused", report.summary)
        self.assertEqual((report.author_provider, report.reviewer_provider), ("anthropic", "anthropic"))
        runner.assert_not_called()

    def fallback_runner(self, second_stdout: str):
        calls: list[list[str]] = []

        def runner(command, **_kwargs):
            calls.append(list(command))
            if "--model" in command:
                return subprocess.CompletedProcess(command, 1, "", "Error: model not found: gpt-6.1-sol")
            return subprocess.CompletedProcess(command, 0, second_stdout, "")
        return runner, calls

    def test_fallback_onto_the_authors_provider_is_refused_before_the_verdict_counts(self) -> None:
        envelope = json.dumps({"model": "claude-sonnet-5-5", "response": verdict_json()})
        runner, calls = self.fallback_runner(envelope)
        report = self.review(managed_task(), runner, reviewer="aider", model="gpt-6.1-sol",
                             enforce_opposite_vendor=True, custom=AIDER_PINNED_OPENAI)
        self.assertEqual(len(calls), 2, "the fallback process ran")
        self.assertEqual(report.verdict, "error")
        self.assertIn("after model fallback", report.summary)
        self.assertEqual(report.reviewer_requested_model, "gpt-6.1-sol")
        self.assertEqual(report.reviewer_executed_model, "claude-sonnet-5-5")
        self.assertEqual((report.author_provider, report.reviewer_provider), ("anthropic", "anthropic"))
        self.assertIn("fell back", report.fallback_reason)
        self.assertEqual(report.provider_evidence_source["reviewer"], "model_name:claude-sonnet-5-5")

    def test_fallback_onto_an_unknown_provider_is_refused(self) -> None:
        # Pre-launch proof passes (pinned), but the executed model proves no vendor: post-launch refusal.
        envelope = json.dumps({"model": "my-custom-endpoint", "response": verdict_json()})
        runner, calls = self.fallback_runner(envelope)
        report = self.review(managed_task(), runner, reviewer="aider", model="gpt-6.1-sol",
                             enforce_opposite_vendor=True, custom=AIDER_PINNED_OPENAI)
        self.assertEqual(len(calls), 2)
        self.assertEqual(report.verdict, "error")
        self.assertEqual(report.reviewer_provider, "unknown")
        self.assertEqual(report.reviewer_executed_model, "my-custom-endpoint")

    def test_strict_inline_fallback_onto_an_unpinned_auto_harness_never_launches(self) -> None:
        # R4 blocker 2: no discovered model ("auto") on an unpinned multi-provider harness is never
        # classified as the registry default ("sonnet"); it fails closed with 0 secondary calls.
        runner, calls = self.fallback_runner(json.dumps({"model": "gpt-6.1-mini", "response": verdict_json()}))
        report = self.review(managed_task(executor="codex", model="gpt-6.1-sol"), runner, reviewer="aider",
                             model="claude-opus-5-5", enforce_opposite_vendor=True)
        self.assertEqual(len(calls), 1, "0 secondary runner calls")
        self.assertEqual(report.verdict, "error")
        self.assertIn("fallback not launched", report.summary)
        self.assertIn("'auto'", report.summary)
        self.assertIn("reviewer model provider is unknown", report.summary)
        self.assertIsNone(report.reviewer_executed_model)

    def test_deferred_fallback_onto_an_unpinned_auto_harness_never_launches(self) -> None:
        from ocx.critic import CriticFallbackRequested, fallback_independence_problem, run_critic_fallback_review

        runner, calls = self.fallback_runner(json.dumps({"model": "gpt-6.1-mini", "response": verdict_json()}))
        with self.assertRaises(CriticFallbackRequested) as raised:
            self.review(managed_task(executor="codex", model="gpt-6.1-sol"), runner, reviewer="aider",
                        model="claude-opus-5-5", enforce_opposite_vendor=True, defer_fallback=True)
        request = raised.exception.request
        problem = fallback_independence_problem(request)
        self.assertIsNotNone(problem, "an unpinned 'auto' fallback is never proven independent")
        self.assertIn("'auto'", problem)
        report = run_critic_fallback_review(request, runner=runner)
        self.assertEqual(len(calls), 1, "0 secondary runner calls")
        self.assertEqual(report.verdict, "error")
        self.assertIn("fallback not launched", report.summary)

    def test_deferred_fallback_positive_and_post_launch_controls(self) -> None:
        from ocx.critic import CriticFallbackRequested, fallback_independence_problem, run_critic_fallback_review

        for executed, verdict, provider in (("gpt-6.1-mini", "approve", "openai"),
                                            ("claude-sonnet-5-5", "error", "anthropic")):
            with self.subTest(executed=executed):
                runner, calls = self.fallback_runner(json.dumps({"model": executed, "response": verdict_json()}))
                with self.assertRaises(CriticFallbackRequested) as raised:
                    self.review(managed_task(), runner, reviewer="aider", model="gpt-6.1-sol",
                                enforce_opposite_vendor=True, defer_fallback=True, custom=AIDER_PINNED_OPENAI)
                self.assertIsNone(fallback_independence_problem(raised.exception.request), "pinned: proven")
                report = run_critic_fallback_review(raised.exception.request, runner=runner)
                self.assertEqual(len(calls), 2, "exactly one secondary process")
                self.assertEqual((report.verdict, report.reviewer_provider), (verdict, provider))

    def test_fallback_that_stays_opposite_is_accepted(self) -> None:
        envelope = json.dumps({"model": "gpt-6.1-mini", "response": verdict_json()})
        runner, _ = self.fallback_runner(envelope)
        report = self.review(managed_task(), runner, reviewer="aider", model="gpt-6.1-sol",
                             enforce_opposite_vendor=True, custom=AIDER_PINNED_OPENAI)
        self.assertEqual(report.verdict, "approve")
        self.assertEqual(report.reviewer_provider, "openai")
        self.assertIsNotNone(report.fallback_reason)

    def test_without_the_policy_the_executed_identity_is_still_recorded(self) -> None:
        envelope = json.dumps({"model": "claude-sonnet-5-5", "response": verdict_json()})
        runner, _ = self.fallback_runner(envelope)
        report = self.review(managed_task(), runner, reviewer="aider", model="gpt-6.1-sol")
        self.assertEqual(report.verdict, "approve")
        self.assertFalse(report.enforce_opposite_vendor)
        self.assertEqual(report.reviewer_provider, "anthropic")

    def test_executed_model_header_on_the_authors_provider_is_refused_without_fallback(self) -> None:
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "model: claude-sonnet-5-5\n" + verdict_json(), ""))
        report = self.review(managed_task(), runner, enforce_opposite_vendor=True)
        self.assertEqual(report.reviewer_harness, "codex")
        self.assertEqual(report.verdict, "error")
        self.assertEqual(report.reviewer_provider, "anthropic")
        self.assertIsNone(report.fallback_reason)

    def test_timed_out_fallback_never_records_the_unavailable_model_as_executed(self) -> None:
        # R1-8: the fallback is recorded before it runs.
        def runner(command, **_kwargs):
            if "--model" in command:
                return subprocess.CompletedProcess(command, 1, "", "Error: model not found")
            raise subprocess.TimeoutExpired(command, 5)

        report = self.review(managed_task(), runner, reviewer="aider", model="gpt-6.1-sol",
                             enforce_opposite_vendor=True, custom=AIDER_PINNED_OPENAI)
        self.assertEqual(report.verdict, "error")
        self.assertIn("TimeoutExpired", report.summary)
        self.assertNotEqual(report.reviewer_executed_model, "gpt-6.1-sol")
        self.assertEqual(report.reviewer_executed_model, "auto")
        self.assertIn("fell back", report.fallback_reason)

    def test_failed_fallback_keeps_the_fallback_reason(self) -> None:
        def runner(command, **_kwargs):
            if "--model" in command:
                return subprocess.CompletedProcess(command, 1, "", "Error: model not found")
            return subprocess.CompletedProcess(command, 2, "", "crashed")

        report = self.review(managed_task(), runner, reviewer="aider", model="gpt-6.1-sol")
        self.assertEqual(report.verdict, "error")
        self.assertIsNotNone(report.fallback_reason)
        self.assertEqual(report.reviewer_executed_model, "auto")

    def test_pre_launch_failure_records_no_executed_model(self) -> None:
        runner = mock.Mock()
        report = self.review(managed_task(), runner, max_diff_chars=5)
        self.assertEqual(report.verdict, "error")
        self.assertIsNone(report.reviewer_executed_model)
        self.assertIsNone(report.fallback_reason)
        runner.assert_not_called()
        # The requested model is still visible, separately from what executed.
        self.assertTrue(report.reviewer_requested_model)

    def test_report_to_dict_carries_the_identity_fields(self) -> None:
        # R1-9: identity travels with the report everywhere it is serialized.
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "model: gpt-6.1-sol\n" + verdict_json(), ""))
        payload = self.review(managed_task(), runner, enforce_opposite_vendor=True).to_dict()
        for key in ("author_harness", "author_model", "author_provider", "reviewer_harness",
                    "reviewer_requested_model", "reviewer_executed_model", "reviewer_provider",
                    "provider_evidence_source", "fallback_reason", "enforce_opposite_vendor", "require_coverage"):
            self.assertIn(key, payload)
        self.assertEqual((payload["author_provider"], payload["reviewer_provider"]), ("anthropic", "openai"))
        self.assertIsInstance(payload["provider_evidence_source"], dict)
        json.dumps(payload)

    def test_stale_review_result_carries_the_identity_block(self) -> None:
        from ocx.schema import CriticReport
        critic = CriticReport("p", "t", 1, "codex", "gpt-6.1-sol", "a", "b", "approve", (), (), "ok", 0.1, NOW)
        machine = mock.Mock()
        machine.get_task.return_value = None
        identity = review_identity_payload(
            critic, author_executor="claude", author_model=None, custom_harnesses=None,
            enforce_opposite_vendor=True, require_coverage=True,
        )
        result = PitloopMcpServer._stale_review_result(
            machine, managed_task(), critic, RuntimeError("stale"), review_id=1, head_sha="b",
            attempt_id=1, contract_fp="fp", review_identity=identity,
        )
        self.assertEqual(result["review_identity"]["reviewer_provider"], "openai")

    def test_identity_payload_derives_the_same_fields_for_a_plain_report(self) -> None:
        from ocx.schema import CriticReport
        plain = CriticReport("p", "t", 1, "codex", "gpt-6.1-sol", "a", "b", "approve", (), (), "ok", 0.1, NOW)
        payload = review_identity_payload(
            plain, author_executor="aider", author_model=None, custom_harnesses=AIDER,
            enforce_opposite_vendor=True, require_coverage=True, policy_opt_outs=("x",),
        )
        self.assertEqual(payload["author_provider"], "anthropic")
        self.assertEqual(payload["reviewer_provider"], "openai")
        self.assertEqual(payload["policy_opt_outs"], ["x"])
        self.assertTrue(payload["enforce_opposite_vendor"] and payload["require_coverage"])


class ReviewPolicyTests(unittest.TestCase):
    def test_every_surface_defaults_strict_and_records_opt_outs(self) -> None:
        self.assertEqual(resolve_review_policy(None), ((True, True), ()))
        spec = SimpleNamespace(require_coverage=False, enforce_opposite_vendor=False)
        self.assertEqual(resolve_review_policy(spec, allow_same_vendor=True, skip_coverage=True),
                         ((False, False), ("enforce_opposite_vendor", "require_coverage")))
        strict_cfg = SimpleNamespace(require_coverage=True, enforce_opposite_vendor=True)
        self.assertEqual(resolve_review_policy(strict_cfg, allow_same_vendor=True, skip_coverage=True),
                         ((True, True), ()))


# --------------------------------------------------------------------------- 2. registry + MCP


class _McpCase(_HomeCase):
    def setUp(self) -> None:
        super().setUp()
        self.db = self.tmp / "ocx.db"
        self.state = self.tmp / "state.json"
        self.config = self.tmp / "config.json"
        self.config.write_text(json.dumps({"harnesses": AIDER}), encoding="utf-8")
        self.server = self.new_server()

    def new_server(self) -> PitloopMcpServer:
        return PitloopMcpServer(
            db_path=self.db, state_path=self.state, config_path=self.config,
            skills_dir=self.tmp / "no-skills",
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
        )

    def call(self, name: str, arguments: dict) -> tuple[dict, bool]:
        reply = self.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": name, "arguments": arguments}})
        result = reply["result"]
        return json.loads(result["content"][0]["text"]), result["isError"]

    def make_repo(self, name: str = "demo-repo") -> Path:
        repo = self.tmp / "repos" / name
        repo.mkdir(parents=True)
        git(repo, "init", "-q", "-b", "main")
        (repo / "src").mkdir()
        (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        return repo

    def dispatch(self, repo: Path, **extra) -> tuple[dict, bool]:
        return self.call("pitloop_dispatch", {
            "task_id": "task-one", "repo": str(repo), "goal": "Add a helper", "allowed_paths": ["src/"],
            "acceptance_cmd": f'{sys.executable} -c "raise SystemExit(0)"', "tier": 2, "executor": "claude", **extra,
        })

    def rows(self, sql: str) -> list[tuple]:
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return conn.execute(sql).fetchall()

    def seed_lesson(self) -> int:
        with self.server._machine() as machine:
            cur = machine.connection.execute(
                "INSERT INTO lessons (repo, category, fingerprint, kind, summary, status, tier, created_at, updated_at) "
                "VALUES ('demo-repo', 'auth', 'fp-delivery', 'check', 'Validate credentials first', "
                "'approved', 'pinned', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
            )
            machine.connection.commit()
            return cur.lastrowid


class UnifiedRegistryTests(_McpCase):
    def test_enabled_registry_honors_bundled_opt_ins(self) -> None:
        cfg = SimpleNamespace(harnesses={"aider": {"bundled": True}, "goose": {"bundled": True, "default_model": "gpt-6.1-sol"}})
        registry = resolve_enabled_registry(cfg)
        self.assertIn("aider", registry)
        self.assertEqual(registry["goose"].default_model, "gpt-6.1-sol")
        self.assertNotIn("opencode", registry)
        self.assertTrue(set(BUILTIN_HARNESS_SPECS) <= set(enabled_harness_names(custom={})))
        self.assertNotIn("aider", enabled_harness_names(custom={}))
        with self.assertRaisesRegex(ValueError, "bundled manifest"):
            parse_custom_harnesses({"nosuch": {"bundled": True}})
        with self.assertRaisesRegex(ValueError, "Unknown harnesses.aider setting"):
            parse_custom_harnesses({"aider": {"bundled": True, "executable": "/bin/sh"}})

    def test_default_manifest_dirs_join_every_surface(self) -> None:
        # R1-6: discovery, runtime resolution, and MCP validation share one registry.
        mdir = self.tmp / "manifests"
        mdir.mkdir()
        (mdir / "zed.toml").write_text(
            '[harness]\nname = "zed"\nfamily = "zfam"\nexecutable = "zed"\ndefault_model = "gpt-6.1-sol"\n'
            'argv_template = ["--model", "{model}", "{prompt}"]\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {"PITLOOP_HARNESS_DIR": str(mdir)}):
            self.assertIn("zed", discover_manifest_specs())
            self.assertIn("zed", build_registry({}))
            self.assertIn("zed", resolve_enabled_registry(SimpleNamespace(harnesses={})))
            self.assertEqual(get_adapter("zed").kind, "zed")
            payload, is_error = self.dispatch(self.make_repo(), executor="zed", dry_run=True)
            self.assertFalse(is_error, payload)
        self.assertNotIn("zed", build_registry({}))
        payload, is_error = self.dispatch(self.make_repo("other-repo"), executor="zed", dry_run=True)
        self.assertTrue(is_error)

    def test_dispatch_schema_has_no_hardcoded_executor_enum(self) -> None:
        reply = self.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tool = next(t for t in reply["result"]["tools"] if t["name"] == "pitloop_dispatch")
        self.assertNotIn("enum", tool["inputSchema"]["properties"]["executor"])

    def test_dispatch_accepts_enabled_harnesses_and_rejects_unregistered_names(self) -> None:
        repo = self.make_repo()
        payload, is_error = self.dispatch(repo, executor="aider", dry_run=True)
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["route"]["executor"], "aider")
        payload, is_error = self.dispatch(repo, executor="gemini", dry_run=True)
        self.assertFalse(is_error, payload)
        payload, is_error = self.dispatch(repo, executor="aider")
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["task"]["executor"], "aider")
        for name in ("goose", "nonexistent", "Claude"):
            with self.subTest(name=name):
                payload, is_error = self.dispatch(repo, task_id=f"t-{name.lower()}", executor=name)
                self.assertTrue(is_error)
                self.assertIn("Unknown or disabled executor", payload["error"])
        self.assertEqual(self.rows("SELECT task_id FROM tasks"), [("task-one",)])


# --------------------------------------------------------------------------- 5. delivery stages


class PaneWorkerProcess:
    """The worker process the pane's nested in-place run starts (never a real harness)."""

    started: list[list[str]] = []

    def __init__(self, argv, **_kwargs) -> None:
        self.args = list(argv)
        self.pid = 4242
        self.returncode: int | None = None
        PaneWorkerProcess.started.append(self.args)

    def wait(self, timeout=None) -> int:
        self.returncode = 0 if self.returncode is None else self.returncode
        return self.returncode

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15

    def kill(self) -> None:
        self.returncode = -9


class PaneInPlaceBackend(InPlaceBackend):
    """The real in-place backend (Popen -> on_launch -> wait) over a stub worker process."""

    def __init__(self, *_args, **_kwargs) -> None:
        super().__init__(isatty=lambda: True, env={}, popen=PaneWorkerProcess)


def run_nested_pool_command(argv: list[str]) -> tuple[int, str, str]:
    """Run the pool parent's nested 'run --backend inplace --launch-id' line as the pane would.

    The nested run claims the pending launch, starts the worker through the real in-place
    backend, and only on its launch confirmation writes dispatched, the model and running.
    """
    assert "--launch-id" in argv and argv[argv.index("--backend") + 1] == "inplace", argv
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(ocx_cli, "InPlaceBackend", PaneInPlaceBackend), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = ocx_cli.main(list(argv[1:]))  # drop the ocx2 binary path
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


class FakePool:
    """Stands in for the herdr pane pool only: the pane is 'acquired' and runs the handoff.

    Deferred pool confirmation: the parent 'run --pool' only issues a pending launch claim and
    hands off; inside the pane the nested 'run --backend inplace --launch-id <id>' claims it and
    is the single writer of dispatched, the model and running once its worker started.
    """

    nested: list[tuple[int, str, str]] = []

    def __init__(self, **kwargs) -> None:
        self.builder = kwargs.get("ocx_argv_builder")

    def run_pane(self) -> None:
        argv = self.builder("p-9")
        result = run_nested_pool_command(argv)
        FakePool.nested.append(result)
        if result[0] != 0:
            raise AssertionError(f"nested pool run failed ({result[0]}): {result[2]}{result[1]}")

    def launch(self, plan, **_kwargs):
        self.run_pane()
        return SimpleNamespace(pane_id="p-9", message="launched")


def in_process_cli_launcher(argv, **_kwargs):
    """Run MCP's 'pitloop run --pool' command line through the real CLI, in process."""
    cli_argv = list(argv[argv.index("pitloop.cli") + 1:])
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(ocx_cli, "ExecutorPoolBackend", FakePool), \
            mock.patch.object(ocx_cli, "resolve_pool_session", return_value=""), \
            mock.patch.object(ocx_cli, "resolve_pool_tab", return_value=""), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = ocx_cli.main(cli_argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())


def failing_herdr_path(root: Path) -> str:
    """A PATH whose 'herdr' always fails, so the real pool can never acquire a pane."""
    bindir = root / "fake-bin"
    bindir.mkdir(exist_ok=True)
    herdr = bindir / "herdr"
    herdr.write_text("#!/bin/sh\necho 'herdr: no server running' >&2\nexit 1\n", encoding="utf-8")
    herdr.chmod(0o755)
    return f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"


class McpLessonDeliveryTests(_McpCase):
    def launch_ok(self) -> None:
        self.server.runner = in_process_cli_launcher

    def test_disabled_injects_no_lesson_text_and_writes_no_rows(self) -> None:
        repo = self.make_repo()
        lid = self.seed_lesson()
        self.launch_ok()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "0"}):
            payload, is_error = self.dispatch(repo, launch=True)
        self.assertFalse(is_error, payload)
        prompt = Path(payload["prompt_path"]).read_text(encoding="utf-8")
        self.assertNotIn("Validate credentials first", prompt)
        self.assertNotIn(MARKER, prompt)
        self.assertEqual(self.rows("SELECT * FROM task_lessons"), [])
        delivery = payload["lesson_delivery"]
        self.assertFalse(delivery["enabled"])
        self.assertEqual(delivery["matched"], [str(lid)])  # matching is reported, never rendered
        self.assertEqual(delivery["rendered"]["lessons"], [])
        self.assertEqual(delivery["rendered"]["skip_reason"], "auto_mw_disabled")
        self.assertEqual(delivery["recorded"], [])
        self.assertEqual(delivery["rendered"]["prompt_sha256"], sha256_file(Path(payload["prompt_path"])))

    def test_enabled_rendered_fingerprint_matches_the_dispatched_prompt(self) -> None:
        repo = self.make_repo()
        lid = self.seed_lesson()
        self.launch_ok()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}):
            payload, is_error = self.dispatch(repo, launch=True)
        self.assertFalse(is_error, payload)
        prompt_path = Path(payload["prompt_path"])
        self.assertIn("Lesson [check]: Validate credentials first", prompt_path.read_text(encoding="utf-8"))
        delivery = payload["lesson_delivery"]
        self.assertEqual(delivery["rendered"]["lessons"], [str(lid)])
        self.assertEqual(delivery["recorded"], [str(lid)])
        self.assertEqual(self.rows("SELECT lesson_id FROM task_lessons"), [(lid,)])
        self.assertEqual(delivery["rendered"]["prompt_sha256"], sha256_file(prompt_path))
        self.assertTrue(delivery["dispatched"]["dispatched"])
        self.assertEqual(delivery["dispatched"]["prompt_sha256"], delivery["rendered"]["prompt_sha256"])
        self.assertTrue(delivery["dispatched"]["matches_rendered"])
        self.assertEqual(delivery["model_ack"], "unknown")
        # MCP reports the launcher's record as-is; it never re-marks after the launcher returns.
        # The pool parent only hands off: the nested in-place run records the launch.
        self.assertEqual(delivery["dispatched"]["launcher"], "cli:run:inplace")
        self.assertEqual(middleware.read_delivery_record(prompt_path)["dispatched"], delivery["dispatched"])

    def test_pre_launch_failure_leaves_dispatched_false(self) -> None:
        repo = self.make_repo()
        self.seed_lesson()
        self.server.runner = mock.Mock(return_value=subprocess.CompletedProcess([], 3, stdout="", stderr="no free pane"))
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}):
            payload, is_error = self.dispatch(repo, launch=True)
        self.assertTrue(is_error)
        delivery = payload["lesson_delivery"]
        self.assertFalse(delivery["dispatched"]["dispatched"])
        self.assertTrue(delivery["rendered"]["lessons"])
        record = middleware.read_delivery_record(Path(payload["prompt_path"]))
        self.assertFalse(record["dispatched"]["dispatched"])
        self.assertEqual(record["model_ack"], "unknown")

    def test_real_pool_failure_in_the_cli_subprocess_leaves_dispatched_false(self) -> None:
        # No mocked launcher: MCP spawns the real 'pitloop run --pool' process, whose pool
        # cannot acquire a pane (herdr fails), so the worker launch never happens.
        repo = self.make_repo()
        self.seed_lesson()
        self.server.runner = subprocess.run
        env = {"PITLOOP_AUTO_MW": "1", "PATH": failing_herdr_path(self.tmp), "PYTHONDONTWRITEBYTECODE": "1",
               "OCX_DIAGNOSTICS_PATH": str(self.tmp / "diag.jsonl")}
        with mock.patch.dict(os.environ, env):
            payload, is_error = self.dispatch(repo, launch=True)
        self.assertTrue(is_error)
        self.assertFalse(payload["launched"])
        delivery = payload["lesson_delivery"]
        self.assertFalse(delivery["dispatched"]["dispatched"])
        self.assertTrue(delivery["rendered"]["lessons"])
        self.assertFalse(middleware.read_delivery_record(Path(payload["prompt_path"]))["dispatched"]["dispatched"])

    def test_launcher_exception_is_a_pre_launch_failure(self) -> None:
        repo = self.make_repo()
        self.server.runner = mock.Mock(side_effect=subprocess.TimeoutExpired(["run"], 120))
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}):
            payload, is_error = self.dispatch(repo, launch=True)
        self.assertTrue(is_error)
        self.assertFalse(payload["lesson_delivery"]["dispatched"]["dispatched"])

    def test_existing_marker_renders_and_records_nothing(self) -> None:
        repo = self.make_repo()
        self.seed_lesson()
        original = mcp_server.write_prompt_file

        def with_marker(contract, path):
            original(contract, path)
            Path(path).write_text(Path(path).read_text(encoding="utf-8") + f"\n{MARKER}\n- prior block\n", encoding="utf-8")

        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}), \
                mock.patch.object(mcp_server, "write_prompt_file", side_effect=with_marker):
            payload, is_error = self.dispatch(repo)
        self.assertFalse(is_error, payload)
        delivery = payload["lesson_delivery"]
        self.assertEqual(delivery["rendered"]["skip_reason"], "existing_marker")
        self.assertEqual(delivery["rendered"]["lessons"], [])
        self.assertEqual(self.rows("SELECT * FROM task_lessons"), [])
        self.assertNotIn("Validate credentials first", Path(payload["prompt_path"]).read_text(encoding="utf-8"))

    def test_retry_after_archive_renders_fresh_and_ledger_is_reset(self) -> None:
        repo = self.make_repo()
        lid = self.seed_lesson()
        self.launch_ok()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}):
            first, _ = self.dispatch(repo, launch=True)
            with self.server._machine() as machine:
                machine.transition_task("demo-repo", "task-one", "archived", source="test", reason="done")
            remove_worktree(repo, Path(first["task"]["worktree"]), branch="pitloop/task-one",
                            base_ref="HEAD", force=True, delete_branch=True)
            second, is_error = self.dispatch(repo, launch=True)
        self.assertFalse(is_error, second)
        self.assertEqual(self.rows(
            "SELECT lesson_id, attempt_id, superseded FROM task_lessons ORDER BY attempt_id"
        ), [(lid, 1, 1), (lid, 2, 0)])
        self.assertEqual(second["lesson_delivery"]["dispatched"]["prompt_sha256"],
                         sha256_file(Path(second["prompt_path"])))

    def test_prompt_changed_after_render_is_reported_as_a_mismatch(self) -> None:
        repo = self.make_repo()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}):
            payload, _ = self.dispatch(repo)
        prompt_path = Path(payload["prompt_path"])
        prompt_path.write_text(prompt_path.read_text(encoding="utf-8") + "\nedited by hand\n", encoding="utf-8")
        stages = middleware.mark_dispatched(prompt_path, launcher="test")
        self.assertFalse(stages["dispatched"]["matches_rendered"])
        self.assertEqual(stages["model_ack"], "unknown")


class RenderUnitTests(unittest.TestCase):
    def test_truncated_lesson_lines_are_not_rendered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prompt = Path(tmp) / "t.prompt.md"
            prompt.write_text("# Task\n", encoding="utf-8")
            lines = [f"- line {i}" for i in range(20)]
            render = middleware.render_auto_context(prompt, lines, [(2, 7), (16, 9)])
            self.assertTrue(render["prompt_injected"])
            self.assertEqual(render["rendered_lessons"], [7])
            self.assertEqual(render["truncated_lines"], 5)
            self.assertEqual(render["prompt_sha256"], sha256_file(prompt))
            text = prompt.read_text(encoding="utf-8")
            self.assertIn("- line 14", text)
            self.assertNotIn("- line 16", text)
            # A second render finds the marker and changes nothing.
            again = middleware.render_auto_context(prompt, lines, [(2, 7)])
            self.assertEqual((again["skip_reason"], again["rendered_lessons"]), ("existing_marker", []))
            self.assertEqual(again["prompt_sha256"], render["prompt_sha256"])

    def test_verbatim_prompt_renders_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prompt = Path(tmp) / "t.prompt.md"
            prompt.write_text("verbatim\n", encoding="utf-8")
            render = middleware.render_auto_context(prompt, ["- Lesson [x]: y"], [(0, 1)], verbatim_prompt=True)
            self.assertEqual((render["skip_reason"], render["rendered_lessons"]), ("verbatim_prompt_file", []))
            self.assertEqual(prompt.read_text(encoding="utf-8"), "verbatim\n")

    def test_loop_discloses_that_prompts_carry_no_auto_lessons(self) -> None:
        for value in ("0", "1"):
            with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": value}):
                disclosure = middleware.loop_prompt_auto_context_disclosure()
            self.assertFalse(disclosure["auto_lessons"])
            self.assertEqual(disclosure["auto_mw_enabled"], value == "1")


class _Clock:
    def __init__(self, step: float) -> None:
        self.now, self.step = 0.0, step

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value


def run_cli(argv: list[str], env: dict[str, str] | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = ocx_cli.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


class CliLessonDeliveryTests(_HomeCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.tmp / "cli-repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        self.db, self.st = self.tmp / "ocx.db", self.tmp / "state.json"
        with TaskStateMachine(self.db, self.st) as sm:
            cur = sm.connection.execute(
                "INSERT INTO lessons (repo, category, fingerprint, kind, summary, status, tier, created_at, updated_at) "
                "VALUES ('cli-repo', 'auth', 'fp-cli', 'check', 'Check the OAuth nonce', "
                "'approved', 'pinned', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
            )
            sm.connection.commit()
            self.lid = cur.lastrowid

    def cut(self, task_id: str, env: dict[str, str], *extra: str) -> dict:
        code, out, err = run_cli(
            ["--db", str(self.db), "--state-out", str(self.st), "cut", task_id, "--repo", str(self.repo),
             "--goal", "Fix OAuth token validation", "--allow", "src/app.py", "--executor", "claude",
             "--json", *extra], env,
        )
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def ledger(self, task_id: str) -> list[tuple]:
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return conn.execute("SELECT lesson_id FROM task_lessons WHERE task_id = ?", (task_id,)).fetchall()

    def test_disabled_cut_renders_nothing_and_records_nothing(self) -> None:
        payload = self.cut("t-off", {"PITLOOP_AUTO_MW": "0"})
        prompt = Path(payload["prompt_path"])
        self.assertNotIn(MARKER, prompt.read_text(encoding="utf-8"))
        self.assertEqual(self.ledger("t-off"), [])
        delivery = payload["lesson_delivery"]
        self.assertFalse(delivery["enabled"])
        self.assertEqual(delivery["rendered"]["lessons"], [])
        self.assertEqual(delivery["rendered"]["prompt_sha256"], sha256_file(prompt))
        self.assertEqual(middleware.read_delivery_record(prompt)["enabled"], False)

    def test_enabled_cut_then_pool_run_dispatches_the_rendered_prompt(self) -> None:
        with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)):
            payload = self.cut("t-on", {"PITLOOP_AUTO_MW": "1"})
        prompt = Path(payload["prompt_path"])
        delivery = payload["lesson_delivery"]
        self.assertEqual(delivery["rendered"]["lessons"], [str(self.lid)])
        self.assertEqual(self.ledger("t-on"), [(self.lid,)])
        self.assertEqual(delivery["rendered"]["prompt_sha256"], sha256_file(prompt))
        self.assertFalse(delivery["dispatched"]["dispatched"])

        with mock.patch.object(ocx_cli, "ExecutorPoolBackend", FakePool), \
                mock.patch.object(ocx_cli, "resolve_pool_session", return_value=""), \
                mock.patch.object(ocx_cli, "resolve_pool_tab", return_value=""):
            code, out, err = run_cli(["--db", str(self.db), "--state-out", str(self.st), "run", "t-on",
                                      "--project", "cli-repo", "--pool", "--json"])
        self.assertEqual(code, 0, err + out)
        record = middleware.read_delivery_record(prompt)
        self.assertTrue(record["dispatched"]["dispatched"])
        self.assertTrue(record["dispatched"]["matches_rendered"])
        self.assertEqual(record["dispatched"]["prompt_sha256"], sha256_file(prompt))
        # Deferred pool confirmation: the nested in-place run, not the pool parent, records it.
        self.assertEqual(record["dispatched"]["launcher"], "cli:run:inplace")
        self.assertEqual(record["model_ack"], "unknown")

    def test_real_pool_that_cannot_acquire_a_pane_leaves_dispatched_false(self) -> None:
        # R1-4: the real ExecutorPoolBackend runs; only herdr itself fails.
        payload = self.cut("t-nopane", {"PITLOOP_AUTO_MW": "1"})
        code, _, err = run_cli(["--db", str(self.db), "--state-out", str(self.st), "run", "t-nopane",
                                "--project", "cli-repo", "--pool", "--json"],
                               {"PATH": failing_herdr_path(self.tmp)})
        self.assertNotEqual(code, 0, err)
        record = middleware.read_delivery_record(Path(payload["prompt_path"]))
        self.assertFalse(record["dispatched"]["dispatched"])
        self.assertIsNone(record["dispatched"]["prompt_sha256"])

    def test_pre_launch_failure_in_run_leaves_dispatched_false(self) -> None:
        payload = self.cut("t-fail", {"PITLOOP_AUTO_MW": "1"})
        # Any refusal before the launch point (here: the budget check) leaves dispatched=false.
        with mock.patch.object(ocx_cli, "enforce_task_budget", side_effect=ValueError("budget exceeded")):
            code, _, err = run_cli(["--db", str(self.db), "--state-out", str(self.st), "run", "t-fail",
                                    "--project", "cli-repo", "--pool", "--json"])
        self.assertNotEqual(code, 0)
        self.assertIn("budget exceeded", err)
        self.assertFalse(middleware.read_delivery_record(Path(payload["prompt_path"]))["dispatched"]["dispatched"])

    def test_budget_timeout_skips_lessons_and_records_none(self) -> None:
        with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(1.0)):
            payload = self.cut("t-slow", {"PITLOOP_AUTO_MW": "1"})
        delivery = payload["lesson_delivery"]
        self.assertIn("lessons", payload["auto_mw"]["skipped"])
        self.assertEqual(delivery["rendered"]["lessons"], [])
        self.assertEqual(self.ledger("t-slow"), [])
        self.assertNotIn("Check the OAuth nonce", Path(payload["prompt_path"]).read_text(encoding="utf-8"))
        self.assertEqual(delivery["rendered"]["prompt_sha256"], sha256_file(Path(payload["prompt_path"])))

    def test_verbatim_prompt_file_renders_and_records_nothing(self) -> None:
        packet = self.tmp / "packet.md"
        packet.write_text("# Exact packet\n", encoding="utf-8")
        with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)):
            payload = self.cut("t-verbatim", {"PITLOOP_AUTO_MW": "1"}, "--prompt-file", str(packet))
        delivery = payload["lesson_delivery"]
        self.assertEqual(delivery["rendered"]["skip_reason"], "verbatim_prompt_file")
        self.assertEqual(delivery["rendered"]["lessons"], [])
        self.assertEqual(self.ledger("t-verbatim"), [])
        self.assertEqual(Path(payload["prompt_path"]).read_text(encoding="utf-8"), "# Exact packet\n")


# --------------------------------------------------------------------------- 6. parity


CRITIC_ROLE_FILES = ["src/a.py"]


def codex_stdout(model: str) -> str:
    return f"model: {model}\n" + verdict_json(CRITIC_ROLE_FILES)


class _SurfaceFixture(_HomeCase):
    """Fixture harnesses, a fake codex critic, and drivers for CLI review, MCP gate, and loop."""

    POLICY_FIELDS = ("author_provider", "reviewer_provider", "enforce_opposite_vendor", "require_coverage")

    def setUp(self) -> None:
        super().setUp()
        self.fixture_dir = self.tmp / "fixture"
        self.fixture_dir.mkdir()
        (self.fixture_dir / "worker.py").write_text(WORKER_SCRIPT % {"git": GIT}, encoding="utf-8")
        worker_argv = ["-B", str(self.fixture_dir / "worker.py"), "{worktree}", "{prompt_file}"]
        self.config = self.tmp / "cfg" / "config.json"
        self.config.parent.mkdir()
        self.config.write_text(json.dumps({"harnesses": {
            # Same worker program; only the model differs, so only the provider evidence differs.
            # The templates bind {model}, so the model really is sent to the worker.
            "unkfixture": {"family": "fixture-labs", "executable": sys.executable,
                           "default_model": "my-custom-endpoint", "argv_template": [*worker_argv, "{model}"]},
            "anthfixture": {"family": "fixture-labs", "executable": sys.executable,
                            "default_model": "claude-sonnet-5-5", "argv_template": [*worker_argv, "{model}"]},
            # Same default model, but the template never sends it: the author model is unknown.
            "unboundfixture": {"family": "fixture-labs", "executable": sys.executable,
                               "default_model": "claude-sonnet-5-5", "argv_template": worker_argv},
        }}), encoding="utf-8")
        env = mock.patch.dict(os.environ, {"OCX_CONFIG_PATH": str(self.config)})
        env.start()
        self.addCleanup(env.stop)
        self.critic_stdout = codex_stdout("gpt-6.1-sol")
        self.critic_calls: list[list[str]] = []

    def runner(self, command, **_kwargs):
        self.critic_calls.append(list(command))
        return subprocess.CompletedProcess(command, 0, self.critic_stdout, "")

    def wrapped_critic(self):
        real = run_critic_review

        def fake(task, **kwargs):
            kwargs.pop("runner", None)
            return real(task, runner=self.runner, load_base_rules=False, **kwargs)
        return fake

    def new_repo(self, name: str) -> Path:
        repo = self.tmp / name
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        (repo / "README.md").write_text("x\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        return repo

    @staticmethod
    def commit_change(worktree: Path) -> None:
        (worktree / "src").mkdir(exist_ok=True)
        (worktree / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
        git(worktree, "add", "-A")
        git(worktree, "commit", "-q", "-m", "work")

    def receipt_review(self, worktree_parent: Path, task_id: str) -> dict:
        receipt = json.loads((worktree_parent / f"{task_id}.receipt.json").read_text(encoding="utf-8"))
        return receipt["review"]

    def via_cli(self, executor: str, tag: str) -> dict:
        repo = self.new_repo(f"cli-{tag}")
        db, st = self.tmp / f"cli-{tag}.db", self.tmp / f"cli-{tag}.json"
        code, out, err = run_cli(["--db", str(db), "--state-out", str(st), "cut", "t1", "--repo", str(repo),
                                  "--goal", "g", "--allow", "src/a.py", "--executor", executor, "--json"],
                                 {"PITLOOP_AUTO_MW": "0"})
        self.assertEqual(code, 0, err)
        worktree = Path(json.loads(out)["task"]["worktree"])
        self.commit_change(worktree)
        with TaskStateMachine(db, st) as sm:
            sm.transition_task(repo.name, "t1", "running", source="test")
        code, out, err = run_cli(["--db", str(db), "--state-out", str(st), "verify", "t1", "--project", repo.name,
                                  "--config-path", str(self.config), "--json"])
        self.assertEqual(code, 0, err + out)
        with mock.patch.object(ocx_cli, "run_critic_review", side_effect=self.wrapped_critic()), \
                mock.patch.object(ocx_cli, "_notify_review_verdict"):
            code, out, err = run_cli(["--db", str(db), "--state-out", str(st), "review", "t1", "--project", repo.name,
                                      "--config-path", str(self.config), "--json"])
        payload = json.loads(out)
        section = self.receipt_review(worktree.parent, "t1")
        self.assertEqual(payload["review_identity"]["author_provider"], section["author_provider"])
        return section

    def via_mcp(self, executor: str, tag: str) -> dict:
        repo = self.new_repo(f"mcp-{tag}")
        server = PitloopMcpServer(
            db_path=self.tmp / f"mcp-{tag}.db", state_path=self.tmp / f"mcp-{tag}.json", config_path=self.config,
            skills_dir=self.tmp / "no-skills", critic_runner=self.runner,
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
        )

        def call(name, arguments):
            reply = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                           "params": {"name": name, "arguments": arguments}})
            return json.loads(reply["result"]["content"][0]["text"]), reply["result"]["isError"]

        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "0"}):
            payload, is_error = call("pitloop_dispatch", {
                "task_id": "t1", "repo": str(repo), "goal": "g", "allowed_paths": ["src/a.py"],
                "acceptance_cmd": f'{sys.executable} -c "raise SystemExit(0)"', "tier": 2, "executor": executor,
            })
            self.assertFalse(is_error, payload)
            worktree = Path(payload["task"]["worktree"])
            self.commit_change(worktree)
            with mock.patch.object(mcp_server.PitloopMcpServer, "_notify_verdict"):
                payload, is_error = call("pitloop_gate", {"task_id": "t1", "run_review": True})
        self.assertFalse(is_error, payload)
        self.assertIn("review_identity", payload["stage2"])
        return self.receipt_review(worktree.parent, "t1")

    def via_loop(self, executor: str, tag: str) -> dict:
        repo = self.new_repo(f"loop-{tag}")
        (self.fixture_dir / "scenario.json").write_text(json.dumps(
            {"t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO}]}), encoding="utf-8")
        goal = self.tmp / f"goal-{tag}.toml"
        goal.write_text(
            f'goal_id = "g-{tag}"\nwave_branch = "wave/g-{tag}"\nrepo_root = "{repo}"\n\n'
            f'[[tasks]]\ntask_id = "t1"\ngoal = "Fixture"\ntier = 2\nexecutor = "{executor}"\n'
            f'allowed_paths = ["src/a.py"]\nacceptance_cmd = "true"\n', encoding="utf-8")
        with mock.patch.object(ocx_cli, "run_critic_review", side_effect=self.wrapped_critic()):
            run_cli(["loop", "start", "--goal", str(goal), "--spend", "5", "--db", str(self.tmp / f"loop-{tag}.db"),
                     "--state-out", str(self.tmp / f"loop-{tag}.json"), "--execute", "--json"])
        receipts = sorted(repo.rglob("t1.receipt.json")) + sorted(self.tmp.rglob(f"loop-{tag}/**/t1.receipt.json"))
        self.assertTrue(receipts, "the loop review wrote a receipt")
        return json.loads(receipts[0].read_text(encoding="utf-8"))["review"]

    def run_everywhere(self, executor: str, tag: str) -> list[dict]:
        return [self.via_cli(executor, tag), self.via_mcp(executor, tag), self.via_loop(executor, tag)]

    def assert_parity(self, sections: list[dict], **expected) -> None:
        for surface, section in zip(("cli", "mcp", "loop"), sections):
            with self.subTest(surface=surface):
                for key, value in expected.items():
                    self.assertEqual(section[key], value, f"{surface}: {key}")
        projected = [{k: s[k] for k in (*self.POLICY_FIELDS, "verdict")} for s in sections]
        self.assertEqual(projected[0], projected[1])
        self.assertEqual(projected[1], projected[2])

class CrossSurfaceParityTests(_SurfaceFixture):
    """One fixture set through CLI review, MCP pitloop_gate, and the unattended loop review."""

    def test_unknown_author_provider_is_refused_identically(self) -> None:
        sections = self.run_everywhere("unkfixture", "unk")
        self.assert_parity(sections, verdict="error", author_provider="unknown",
                           enforce_opposite_vendor=True, require_coverage=True, reviewer_provider=None)
        self.assertEqual(self.critic_calls, [], "no critic process runs for an unknown author")

    def test_executed_model_on_the_authors_provider_is_refused_identically(self) -> None:
        self.critic_stdout = codex_stdout("claude-sonnet-5-5")
        sections = self.run_everywhere("anthfixture", "same")
        self.assert_parity(sections, verdict="error", author_provider="anthropic", reviewer_provider="anthropic",
                           reviewer_harness="codex", enforce_opposite_vendor=True, require_coverage=True)
        self.assertEqual(len(self.critic_calls), 3)

    def test_loop_reviews_the_author_the_worker_actually_launched(self) -> None:
        # R1-3: the loop worker launches unboundfixture without a model, so its review must not
        # credit the default model name: author_model is "auto" and the strict review refuses.
        section = self.via_loop("unboundfixture", "unbound")
        self.assertEqual(section["author_harness"], "unboundfixture")
        self.assertEqual(section["author_model"], "auto")
        self.assertEqual(section["author_provider"], "unknown")
        self.assertEqual(section["verdict"], "error")
        self.assertEqual(self.critic_calls, [])
        # The bound fixture with the same default model is an Anthropic author.
        section = self.via_loop("anthfixture", "bound")
        self.assertEqual((section["author_model"], section["author_provider"]), ("claude-sonnet-5-5", "anthropic"))

    def test_loop_strips_auto_context_from_a_reused_prompt(self) -> None:
        # R1-5: a prompt rendered by 'pitloop cut' (with an auto-context block) is reused by
        # the loop; the worker's prompt must carry no automatic context.
        repo = self.new_repo("loop-reuse")
        db, st = self.tmp / "loop-reuse.db", self.tmp / "loop-reuse.json"
        with TaskStateMachine(db, st) as sm:
            sm.connection.execute(
                "INSERT INTO lessons (repo, category, fingerprint, kind, summary, status, tier, created_at, updated_at) "
                "VALUES ('loop-reuse', 'auth', 'fp-reuse', 'check', 'Reused lesson text', "
                "'approved', 'pinned', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
            )
            sm.connection.commit()
        code, out, err = run_cli(["--db", str(db), "--state-out", str(st), "cut", "t1", "--repo", str(repo),
                                  "--goal", "Fixture", "--allow", "src/a.py", "--acceptance", "true",
                                  "--tier", "2", "--executor", "anthfixture", "--json"],
                                 {"PITLOOP_AUTO_MW": "1"})
        self.assertEqual(code, 0, err)
        prompt = Path(json.loads(out)["prompt_path"])
        self.assertIn(MARKER, prompt.read_text(encoding="utf-8"))
        (self.fixture_dir / "scenario.json").write_text(json.dumps(
            {"t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO}]}), encoding="utf-8")
        goal = self.tmp / "goal-reuse.toml"
        goal.write_text(
            f'goal_id = "g-reuse"\nwave_branch = "wave/g-reuse"\nrepo_root = "{repo}"\n\n'
            f'[[tasks]]\ntask_id = "t1"\ngoal = "Fixture"\ntier = 2\nexecutor = "anthfixture"\n'
            f'allowed_paths = ["src/a.py"]\nacceptance_cmd = "true"\n', encoding="utf-8")
        with mock.patch.object(ocx_cli, "run_critic_review", side_effect=self.wrapped_critic()):
            run_cli(["loop", "start", "--goal", str(goal), "--spend", "5", "--db", str(db),
                     "--state-out", str(st), "--execute", "--json"], {"PITLOOP_AUTO_MW": "1"})
        calls = [json.loads(line) for line in (self.fixture_dir / "calls.jsonl").read_text().splitlines()]
        self.assertTrue(any(call["task_id"] == "t1" for call in calls), "the loop launched the reused task")
        text = prompt.read_text(encoding="utf-8")
        self.assertNotIn(MARKER, text)
        self.assertNotIn("Reused lesson text", text)
        receipt = json.loads((prompt.parent / "t1.receipt.json").read_text(encoding="utf-8"))["review"]
        self.assertFalse(receipt["prompt_auto_context"]["auto_lessons"])

    def test_opposite_provider_is_accepted_identically(self) -> None:
        sections = self.run_everywhere("anthfixture", "ok")
        self.assert_parity(sections, verdict="approve", author_provider="anthropic", reviewer_provider="openai",
                           reviewer_harness="codex", enforce_opposite_vendor=True, require_coverage=True)
        for section in sections:
            self.assertEqual(section["reviewer_executed_model"], "gpt-6.1-sol")
            self.assertEqual(section["policy_opt_outs"], [])


class CliReviewPreviewAndSkipTests(_SurfaceFixture):
    """R1-7 dry-run preview selection and R1-9 skipped-review receipts (same fixture set)."""

    def cut_verified(self, tag: str, *extra: str) -> tuple[Path, Path, Path, str]:
        repo = self.new_repo(f"pv-{tag}")
        db, st = self.tmp / f"pv-{tag}.db", self.tmp / f"pv-{tag}.json"
        code, out, err = run_cli(["--db", str(db), "--state-out", str(st), "cut", "t1", "--repo", str(repo),
                                  "--goal", "g", "--allow", "src/a.py", *extra, "--json"], {"PITLOOP_AUTO_MW": "0"})
        self.assertEqual(code, 0, err)
        worktree = Path(json.loads(out)["task"]["worktree"])
        self.commit_change(worktree)
        with TaskStateMachine(db, st) as sm:
            sm.transition_task(repo.name, "t1", "running", source="test")
        code, out, err = run_cli(["--db", str(db), "--state-out", str(st), "verify", "t1", "--project", repo.name,
                                  "--config-path", str(self.config), "--json"])
        self.assertEqual(code, 0, err + out)
        return repo, db, st, str(worktree)

    def dry_run(self, *cut_extra: str) -> dict:
        repo, db, st, _ = self.cut_verified("dry-" + "-".join(cut_extra[-1:]).replace(".", "-"), *cut_extra)
        code, out, err = run_cli(["--db", str(db), "--state-out", str(st), "review", "t1", "--project", repo.name,
                                  "--config-path", str(self.config), "--dry-run", "--json"])
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_dry_run_preview_pairs_against_the_author_model(self) -> None:
        self.config.write_text(json.dumps({"harnesses": AIDER}), encoding="utf-8")
        gpt = self.dry_run("--executor", "aider", "--model", "gpt-6.1-sol")
        self.assertEqual(gpt["author_provider"], "openai")
        self.assertNotEqual(gpt["reviewer"], "codex")
        sonnet = self.dry_run("--executor", "aider", "--model", "sonnet")
        self.assertEqual(sonnet["author_provider"], "anthropic")
        self.assertEqual(sonnet["reviewer"], "codex")
        unknown = self.dry_run("--executor", "aider", "--model", "my-custom-endpoint")
        self.assertIsNone(unknown["reviewer"])
        self.assertIn("author model provider is unknown", unknown["critic_refusal"])

    def test_skipped_tier1_review_receipt_carries_the_identity_block(self) -> None:
        repo, db, st, worktree = self.cut_verified("skip", "--executor", "anthfixture", "--tier", "1")
        code, out, err = run_cli(["--db", str(db), "--state-out", str(st), "review", "t1", "--project", repo.name,
                                  "--config-path", str(self.config), "--json"])
        self.assertEqual(code, 0, err + out)
        section = self.receipt_review(Path(worktree).parent, "t1")
        self.assertTrue(section["skipped"])
        self.assertEqual(section["author_provider"], "anthropic")
        self.assertIsNone(section["reviewer_harness"])
        self.assertTrue(section["enforce_opposite_vendor"] and section["require_coverage"])
        self.assertEqual(section["policy_opt_outs"], [])



# --------------------------------------------------------------------------- R2 blockers


def write_models_toml(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


class RestrictedTemplateBindingTests(_HomeCase):
    """R2-1: the template a --restricted launch selects decides whether the model is sent."""

    RESTRICTED = {"rfix": {
        "family": "rf", "executable": "rf", "default_model": "gpt-6.1-sol",
        "argv_template": ["--model", "{model}", "{prompt}"],
        "restricted_argv_template": ["--safe", "{prompt}"],
    }}

    def test_restricted_template_without_model_is_unsent(self) -> None:
        self.assertTrue(harness_sends_model("rfix", custom=self.RESTRICTED))
        self.assertFalse(harness_sends_model("rfix", custom=self.RESTRICTED, restricted=True))
        adapter = get_adapter("rfix", custom_harnesses=self.RESTRICTED)
        self.assertTrue(adapter.sends_model_for(restricted=False))
        self.assertFalse(adapter.sends_model_for(restricted=True))
        self.assertTrue(get_adapter("claude").sends_model_for(restricted=True))

    def test_restricted_template_that_binds_the_model_still_sends_it(self) -> None:
        bound = {"rfix": {**self.RESTRICTED["rfix"], "restricted_argv_template": ["--safe", "--model", "{model}", "{prompt}"]}}
        self.assertTrue(harness_sends_model("rfix", custom=bound, restricted=True))
        self.assertTrue(get_adapter("rfix", custom_harnesses=bound).sends_model_for(restricted=True))

    def run_task(self, *flags: str) -> str | None:
        repo = self.tmp / "rrepo"
        if not repo.exists():
            repo.mkdir()
            git(repo, "init", "-q", "-b", "main")
            (repo / "a.py").write_text("A = 0\n", encoding="utf-8")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "init")
        config = self.tmp / "rcfg.json"
        config.write_text(json.dumps({"harnesses": self.RESTRICTED}), encoding="utf-8")
        task_id = "t-" + ("restricted" if flags else "plain")
        db, st = self.tmp / "r.db", self.tmp / "r.json"
        env = {"OCX_CONFIG_PATH": str(config), "PITLOOP_AUTO_MW": "0"}
        code, _, err = run_cli(["--db", str(db), "--state-out", str(st), "cut", task_id, "--repo", str(repo),
                                "--goal", "g", "--allow", "a.py", "--executor", "rfix", "--json"], env)
        self.assertEqual(code, 0, err)
        with mock.patch.object(ocx_cli, "ExecutorPoolBackend", FakePool), \
                mock.patch.object(ocx_cli, "resolve_pool_session", return_value=""), \
                mock.patch.object(ocx_cli, "resolve_pool_tab", return_value=""):
            code, out, err = run_cli(["--db", str(db), "--state-out", str(st), "run", task_id, "--project", "rrepo",
                                      "--pool", "--json", *flags], env)
        self.assertEqual(code, 0, err + out)
        with TaskStateMachine(db, st) as sm:
            return sm.get_task("rrepo", task_id).model

    def test_restricted_run_records_no_unsent_author_model(self) -> None:
        self.assertEqual(self.run_task(), "gpt-6.1-sol")
        self.assertEqual(self.run_task("--restricted"), "auto")
        self.assertEqual(resolve_model_provider("rfix", "auto", custom=self.RESTRICTED)[0], "unknown")


class ExecutedModelClassificationTests(_HomeCase):
    """R2-2: an executed model ID is classified raw; request aliases are never re-expanded."""

    def review(self, executed: str, **kwargs):
        envelope = json.dumps({"model": executed, "response": verdict_json()})

        def runner(command, **_kwargs):
            if "--model" in command:
                return subprocess.CompletedProcess(command, 1, "", "Error: model not found: gpt-6.1-sol")
            return subprocess.CompletedProcess(command, 0, envelope, "")

        # Pinned (known-independent) fallback, so the strict pre-launch proof passes and the
        # executed-ID classification below is what decides (R4 blocker 2 refuses unpinned "auto").
        return run_critic_review(
            managed_task(), base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF, round_num=1,
            reviewer="aider", model="gpt-6.1-sol", runner=runner, load_base_rules=False,
            custom_harnesses=AIDER_PINNED_OPENAI, available_fn=lambda exe: True, now_iso=NOW, **kwargs,
        )

    def test_literal_profile_name_executed_is_unknown(self) -> None:
        # Request time: "standard" is a profile name and does expand.
        self.assertNotEqual(resolve_model_provider("aider", "standard", custom=AIDER)[1], "unmapped_model:standard")
        # Executed: the CLI reported the literal string "standard"; it proves no vendor.
        self.assertEqual(resolve_model_provider("aider", "standard", custom=AIDER, expand_aliases=False),
                         ("unknown", "unmapped_model:standard"))
        report = self.review("standard", enforce_opposite_vendor=True)
        self.assertEqual(report.verdict, "error")
        self.assertEqual((report.reviewer_executed_model, report.reviewer_provider), ("standard", "unknown"))
        lenient = self.review("standard")
        self.assertEqual((lenient.verdict, lenient.reviewer_provider), ("approve", "unknown"))

    def test_alias_remapped_fallback_is_judged_by_the_executed_id(self) -> None:
        models = self.tmp / "models.toml"
        write_models_toml(models, '[aliases.aider]\nsonnet = "gpt-6.1-sol"\n')
        with mock.patch.dict(os.environ, {"OCX_MODELS_PATH": str(models)}):
            # Request time the user alias remaps "sonnet" to a GPT model...
            self.assertEqual(resolve_model_provider("aider", "sonnet", custom=AIDER)[0], "openai")
            # ...but a CLI that reports it ran "sonnet" ran an Anthropic model.
            self.assertEqual(resolve_model_provider("aider", "sonnet", custom=AIDER, expand_aliases=False)[0],
                             "anthropic")
            report = self.review("sonnet", enforce_opposite_vendor=True)
        self.assertEqual(report.verdict, "error")
        self.assertIn("after model fallback", report.summary)
        self.assertEqual((report.reviewer_executed_model, report.reviewer_provider), ("sonnet", "anthropic"))
        # A raw GPT executed ID against the same Anthropic author is accepted.
        accepted = self.review("gpt-6.1-mini", enforce_opposite_vendor=True)
        self.assertEqual((accepted.verdict, accepted.reviewer_provider), ("approve", "openai"))


class DefaultModelParityTests(_HomeCase):
    """R2-3: an empty model and the same default passed explicitly resolve identically."""

    def spec(self, default: str, template: list[str] | None = None) -> dict:
        return {"pin": {"family": "p", "executable": "p", "default_model": default, "model_provider": "openai",
                        "argv_template": template or ["--model", "{model}", "{prompt}"]}}

    def test_unmapped_default_is_unknown_with_or_without_an_explicit_model(self) -> None:
        custom = self.spec("my-custom-endpoint")
        implicit = resolve_model_provider("pin", None, custom=custom)
        explicit = resolve_model_provider("pin", "my-custom-endpoint", custom=custom)
        self.assertEqual(implicit[0], "unknown")
        self.assertEqual(explicit[0], "unknown")
        self.assertEqual(resolve_model_provider("pin", None, custom=custom, role="worker")[0], "unknown")
        runner = mock.Mock()
        report = run_critic_review(
            managed_task(executor="pin", model=None), base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF,
            round_num=1, runner=runner, load_base_rules=False, custom_harnesses=custom,
            available_fn=lambda exe: True, enforce_opposite_vendor=True, now_iso=NOW,
        )
        self.assertEqual((report.verdict, report.author_provider), ("error", "unknown"))
        runner.assert_not_called()

    def test_mapped_default_and_auto_still_resolve(self) -> None:
        custom = self.spec("gpt-6.1-sol")
        self.assertEqual(resolve_model_provider("pin", None, custom=custom)[0], "openai")
        self.assertEqual(resolve_model_provider("pin", "gpt-6.1-sol", custom=custom)[0], "openai")
        # "auto" (the CLI picks) still falls back to pinned metadata.
        self.assertEqual(resolve_model_provider("pin", "auto", custom=self.spec("my-custom-endpoint"))[0], "openai")


class CriticProfilePairingTests(_HomeCase):
    """R2-4: candidate critics are judged by the profile model they would actually run."""

    def custom(self, standard: str) -> dict:
        return {
            "anthauthor": {"family": "af", "executable": "af", "default_model": "claude-sonnet-5-5",
                           "preferred_critics": ["gptcritic", "codex"]},
            "gptcritic": {"family": "gc", "executable": "gc", "default_model": "gpt-6.1-sol",
                          "profile_models": {"standard": standard, "frontier": standard},
                          "critic_argv_template": ["--model", "{model}", "{prompt}"]},
        }

    def test_gpt_default_with_sonnet_profile_never_pairs_with_an_anthropic_author(self) -> None:
        critic, model, _ = pair_opposite_critic("anthauthor", custom_harnesses=self.custom("claude-sonnet-5-5"))
        self.assertNotEqual(critic, "gptcritic")
        self.assertEqual(resolve_model_provider(critic, model, custom=self.custom("claude-sonnet-5-5"))[0], "openai")

    def test_gpt_profile_critic_is_still_paired(self) -> None:
        critic, model, _ = pair_opposite_critic("anthauthor", custom_harnesses=self.custom("gpt-6.1-mini"))
        self.assertEqual((critic, model), ("gptcritic", "gpt-6.1-mini"))


class FencedAutoContextTests(unittest.TestCase):
    """R2-5: multiline lessons never survive stripping."""

    def test_rendered_blocks_are_fenced(self) -> None:
        self.assertNotEqual(middleware.AUTO_CONTEXT_START, middleware.AUTO_CONTEXT_END)
        block = (f"# T\n\n{middleware.AUTO_CONTEXT_START}\n{MARKER}\n- Lesson [x]: first line\n"
                 f"second line of the same lesson\n\n    indented detail\n- Lesson [y]: next\n"
                 f"{middleware.AUTO_CONTEXT_END}\n\n## Feedback for round 2\nkeep me\n")
        out = middleware.strip_auto_context(block)
        for gone in ("pitloop:auto-context", MARKER, "Lesson", "second line", "indented detail"):
            self.assertNotIn(gone, out)
        self.assertIn("## Feedback for round 2\nkeep me", out)

    def test_legacy_unfenced_block_strips_to_the_next_heading(self) -> None:
        legacy = (f"# T\n\nbody\n\n{MARKER}\n- Lesson [x]: first\ncontinued\n\n  more\n- Lesson [y]: two\n"
                  f"## Feedback for round 2\nkeep me\n")
        out = middleware.strip_auto_context(legacy)
        self.assertEqual(out, "# T\n\nbody\n## Feedback for round 2\nkeep me\n")
        tail = f"# T\n\nbody\n\n{MARKER}\n- Lesson [x]: a\nwrapped\n"
        self.assertEqual(middleware.strip_auto_context(tail), "# T\n\nbody\n")

    def test_text_without_any_block_is_untouched(self) -> None:
        text = "# T\n\n- a list item\n\n## Next\n- another\n"
        self.assertEqual(middleware.strip_auto_context(text), text)

    def test_renderer_writes_a_fenced_block_that_strips_completely(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        prompt = Path(tmp.name) / "t.prompt.md"
        prompt.write_text("# Task\n", encoding="utf-8")
        middleware.render_auto_context(
            prompt, ["- Lesson [x]: line one\nline two of the lesson", "- Lesson [y]: next"], [(0, 1), (1, 2)])
        text = prompt.read_text(encoding="utf-8")
        self.assertIn(middleware.AUTO_CONTEXT_START, text)
        self.assertIn(middleware.AUTO_CONTEXT_END, text)
        self.assertIn("line two of the lesson", text)
        self.assertEqual(middleware.strip_auto_context(text), "# Task\n")


def sleeper_plan(tmp: Path, script: str) -> LaunchPlan:
    return LaunchPlan(executor="custom", model="m", argv=(sys.executable, "-B", "-c", script, str(tmp / "launched")),
                      env=dict(os.environ), cwd=str(tmp))


# The child waits for the 'launched' sentinel the on_launch callback writes; if on_launch
# only ran after the child exited, the child would give up and exit 3.
WAIT_FOR_SENTINEL = (
    "import os, sys, time\n"
    "deadline = time.monotonic() + 10\n"
    "while not os.path.exists(sys.argv[1]):\n"
    "    if time.monotonic() > deadline: sys.exit(3)\n"
    "    time.sleep(0.02)\n"
)


class BlockingLaunchConfirmationTests(unittest.TestCase):
    """R2-6: blocking backends confirm the launch before they wait on the worker."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def on_launch(self, events: list):
        def callback(pid=None) -> None:
            events.append(("launched", pid))
            (self.tmp / "launched").write_text("1", encoding="utf-8")
        return callback

    def test_subprocess_wait_confirms_while_the_worker_runs(self) -> None:
        events: list = []
        handle = SubprocessBackend().launch(sleeper_plan(self.tmp, WAIT_FOR_SENTINEL), task_id="t", wait=True,
                                            on_launch=self.on_launch(events))
        self.assertEqual(handle.exit_code, 0)
        self.assertEqual(events, [("launched", handle.pid)])

    def test_subprocess_spawn_failure_never_confirms(self) -> None:
        events: list = []
        with self.assertRaises(Exception):
            SubprocessBackend(popen=mock.Mock(side_effect=OSError("no such file"))).launch(
                sleeper_plan(self.tmp, WAIT_FOR_SENTINEL), task_id="t", wait=True, on_launch=self.on_launch(events))
        self.assertEqual(events, [])

    def test_inplace_confirms_while_the_worker_runs(self) -> None:
        events: list = []
        handle = InPlaceBackend(isatty=lambda: True, env={}).launch(
            sleeper_plan(self.tmp, WAIT_FOR_SENTINEL), task_id="t", on_launch=self.on_launch(events))
        self.assertEqual(handle.exit_code, 0)
        self.assertEqual(len(events), 1)
        self.assertIsNotNone(events[0][1])

    def test_inplace_spawn_failure_never_confirms(self) -> None:
        events: list = []
        backend = InPlaceBackend(isatty=lambda: True, env={}, popen=mock.Mock(side_effect=OSError("missing")))
        with self.assertRaises(Exception):
            backend.launch(sleeper_plan(self.tmp, WAIT_FOR_SENTINEL), task_id="t", on_launch=self.on_launch(events))
        self.assertEqual(events, [])

    def container_plan(self) -> LaunchPlan:
        return LaunchPlan(executor="codex", model="m", argv=("python", "-c", "print(1)"),
                          env={"OCX_PROJECT": "p", "OCX_TASK_ID": "t"}, cwd=str(self.tmp / "no-git"))

    def real_spawn(self, script: str, *args: str):
        """A popen_fn that really spawns a process in place of 'docker run'."""
        spawned: list[list[str]] = []
        procs: list = []

        def popen(command, **kwargs):
            spawned.append(list(command))
            proc = subprocess.Popen([sys.executable, "-B", "-c", script, *args], **kwargs)
            procs.append(proc)
            return proc
        popen.procs = procs
        return popen, spawned

    def foreground(self, popen, events: list, inspect, *, inspect_interval_sec=0.02, **launch_kwargs):
        backend = ContainerBackend(popen_fn=popen, inspect_fn=inspect, watchdog_fn=lambda *a: None,
                                   inspect_interval_sec=inspect_interval_sec)
        with mock.patch("ocx.containers._confirm_container_stopped", return_value=False):
            return backend.launch(self.container_plan(), task_id="t", wait=True,
                                  on_launch=self.on_launch(events), **launch_kwargs)

    STARTED = "running 2026-12-13T08:00:00.123Z"
    CREATED = "created 0001-01-01T00:00:00Z"

    def test_real_spawn_confirms_while_the_container_runs(self) -> None:
        events: list = []
        popen, spawned = self.real_spawn(WAIT_FOR_SENTINEL, str(self.tmp / "launched"))
        handle = self.foreground(popen, events, lambda name: self.STARTED)
        self.assertEqual(spawned[0][:2], ["docker", "run"])
        self.assertEqual(handle.exit_code, 0, "the container saw the confirmation while running")
        self.assertEqual(len(events), 1)
        seen_pids = [pid for _, pid in events]
        self.assertIsInstance(seen_pids[0], int)
        self.assertEqual(seen_pids[0], popen.procs[0].pid)

    def test_a_missing_docker_binary_never_confirms(self) -> None:
        events: list = []
        with self.assertRaises(Exception):
            self.foreground(mock.Mock(side_effect=FileNotFoundError("docker")), events, lambda name: self.STARTED)
        self.assertEqual(events, [])

    def test_slow_startup_rejection_never_confirms(self) -> None:
        # Docker spends 1.15 s (e.g. pulling) and then exits 125: the container never started.
        for code in (125, 126, 127):
            with self.subTest(code=code):
                events: list = []
                popen, _ = self.real_spawn(f"import sys, time; time.sleep(1.15); sys.exit({code})")
                handle = self.foreground(popen, events, lambda name: self.CREATED)
                self.assertEqual((handle.exit_code, events), (code, []))

    def test_fast_worker_failure_still_confirms(self) -> None:
        # The container started and its worker exited 1 before inspect could look: dispatched.
        events: list = []
        popen, _ = self.real_spawn("import sys; sys.exit(1)")
        handle = self.foreground(popen, events, lambda name: None)
        self.assertEqual(handle.exit_code, 1)
        self.assertEqual(len(events), 1)

    def test_running_container_is_confirmed_before_the_timeout(self) -> None:
        events: list = []
        answers = iter([None, self.CREATED])
        popen, _ = self.real_spawn("import time; time.sleep(30)")
        alive_at_confirm: list[bool] = []
        original = self.on_launch(events)

        def on_launch(pid=None):
            alive_at_confirm.append(popen.procs[0].poll() is None)
            original(pid)

        backend = ContainerBackend(popen_fn=popen, inspect_fn=lambda name: next(answers, self.STARTED),
                                   watchdog_fn=lambda *a: None, inspect_interval_sec=0.02)
        with mock.patch("ocx.containers._confirm_container_stopped", return_value=False), \
                self.assertRaisesRegex(Exception, "timed out"):
            backend.launch(self.container_plan(), task_id="t", wait=True, on_launch=on_launch, run_timeout_sec=1)
        self.assertEqual(len(events), 1)
        self.assertEqual(alive_at_confirm, [True])
        seen_pids = [pid for _, pid in events]
        self.assertIsInstance(seen_pids[0], int)
        self.assertEqual(seen_pids[0], popen.procs[0].pid)

    def test_never_started_container_that_times_out_is_not_confirmed(self) -> None:
        events: list = []
        popen, _ = self.real_spawn("import time; time.sleep(30)")
        with self.assertRaisesRegex(Exception, "timed out"):
            self.foreground(popen, events, lambda name: self.CREATED, run_timeout_sec=1)
        self.assertEqual(events, [])

    def test_signal_killed_client_with_an_unstarted_container_is_not_confirmed(self) -> None:
        # R5-3a: the docker client died from SIGTERM (-15) while docker said "created".
        script = "import os, signal, time; time.sleep(0.1); os.kill(os.getpid(), signal.SIGTERM)"
        for inspect in (lambda name: self.CREATED, lambda name: None):
            with self.subTest(inspect=inspect(None)):
                events: list = []
                popen, _ = self.real_spawn(script)
                handle = self.foreground(popen, events, inspect)
                self.assertEqual(handle.exit_code, -15)
                self.assertEqual(events, [])

    def test_fast_exit_after_an_unstarted_report_is_not_confirmed(self) -> None:
        events: list = []
        popen, _ = self.real_spawn("import time; time.sleep(0.2)")
        handle = self.foreground(popen, events, lambda name: self.CREATED)
        self.assertEqual((handle.exit_code, events), (0, []))

    def test_slow_inspect_never_turns_a_spent_budget_into_success(self) -> None:
        # R5-3b: 0.1 s budget, a 0.3 s inspect and a 0.2 s process: a timeout, not success.
        def slow_inspect(name):
            time.sleep(0.3)
            return None

        events: list = []
        popen, _ = self.real_spawn("import time; time.sleep(0.2)")
        started = time.monotonic()
        with self.assertRaisesRegex(Exception, "timed out"):
            self.foreground(popen, events, slow_inspect, run_timeout_sec=0.1)
        self.assertLess(time.monotonic() - started, 5)

    def test_the_same_run_within_its_budget_succeeds(self) -> None:
        events: list = []
        popen, _ = self.real_spawn("import time; time.sleep(0.2)")
        handle = self.foreground(popen, events, lambda name: self.STARTED, run_timeout_sec=5)
        self.assertEqual(handle.exit_code, 0)
        self.assertEqual(len(events), 1)

    def test_default_inspect_is_clamped_to_the_remaining_budget(self) -> None:
        # Patched at the public subprocess boundary: the real 'docker inspect' call gets the
        # remaining budget as its timeout (at most 5 s), and none once the budget is spent.
        backend = ContainerBackend()
        done = subprocess.CompletedProcess([], 0, "running 2026-12-13T08:00:00Z\n", "")
        with mock.patch("ocx.containers.subprocess.run", return_value=done) as run:
            self.assertEqual(backend._inspect_state("c1", 0.25), "started")
            self.assertEqual(run.call_args.args[0][:2], ["docker", "inspect"])
            self.assertEqual(run.call_args.args[0][-1], "c1")
            self.assertEqual(run.call_args.kwargs["timeout"], 0.25)
            self.assertEqual(backend._inspect_state("c1", 60.0), "started")
            self.assertEqual(run.call_args.kwargs["timeout"], 5.0)
            self.assertIsNone(backend._inspect_state("c1", 0.0))
            self.assertEqual(run.call_count, 2, "no inspect once the budget is spent")

    def test_created_then_removed_after_a_clean_exit_is_confirmed(self) -> None:
        # R6-2a: docker said "created" early; the container then ran, exited 0 and was removed
        # by --rm before inspect saw it running. The post-exit inspect finds nothing: dispatched.
        events: list = []
        popen, _ = self.real_spawn("import time; time.sleep(0.15)")

        def inspect(name):
            return self.CREATED if popen.procs[0].poll() is None else None

        handle = self.foreground(popen, events, inspect)
        self.assertEqual(handle.exit_code, 0)
        self.assertEqual([pid for _, pid in events], [popen.procs[0].pid])

    def test_still_created_after_exit_is_not_confirmed(self) -> None:
        # R6-2b: the post-exit inspect still says "created": the container never ran.
        for script, code in (("import time; time.sleep(0.1)", 0),
                             ("import os, signal, time; time.sleep(0.1); os.kill(os.getpid(), signal.SIGTERM)", -15)):
            with self.subTest(code=code):
                events: list = []
                popen, _ = self.real_spawn(script)
                handle = self.foreground(popen, events, lambda name: self.CREATED)
                self.assertEqual((handle.exit_code, events), (code, []))

    def test_fast_exit_wakes_the_loop_before_a_long_inspect_interval(self) -> None:
        # R6-3: even a wait clamped to the 0.8 s budget would be too slow.
        events: list = []
        popen, _ = self.real_spawn("pass")
        started = time.monotonic()
        handle = self.foreground(popen, events, lambda name: None, inspect_interval_sec=2.0, run_timeout_sec=0.8)
        self.assertLess(time.monotonic() - started, 0.7)
        self.assertEqual(handle.exit_code, 0)
        self.assertEqual([pid for _, pid in events], [popen.procs[0].pid])

    def test_real_child_exiting_near_the_deadline_completes_cleanly(self) -> None:
        # R7: leave room for process and thread startup on busy CI hosts. The controlled
        # clock below covers exits within a millisecond of the deadline.
        procs: list = []

        def popen(command, **kwargs):
            procs.append(subprocess.Popen(["/bin/sleep", "0.1"], **kwargs))
            return procs[0]

        def inspect(name):
            # "created" while the client runs; gone afterwards (removed by --rm after it ran).
            return self.CREATED if procs[0].poll() is None else None

        events: list = []
        started = time.monotonic()
        handle = self.foreground(popen, events, inspect, inspect_interval_sec=2.0, run_timeout_sec=0.8)
        self.assertLess(time.monotonic() - started, 0.7)
        self.assertEqual(handle.exit_code, 0)
        self.assertEqual([pid for _, pid in events], [procs[0].pid])

    def test_exit_stamped_before_the_deadline_wins_over_a_slow_inspect(self) -> None:
        # R7: the waiter stamps the exit before the deadline while inspect runs past it.
        procs: list = []

        def popen(command, **kwargs):
            procs.append(subprocess.Popen(["/bin/sleep", "0.02"], **kwargs))
            return procs[0]

        def slow_inspect(name):
            time.sleep(0.9)
            return None

        events: list = []
        handle = self.foreground(popen, events, slow_inspect, inspect_interval_sec=0.01, run_timeout_sec=0.6)
        self.assertEqual(handle.exit_code, 0)
        self.assertEqual([pid for _, pid in events], [procs[0].pid])

    def test_exit_stamp_must_be_strictly_before_the_deadline(self) -> None:
        import threading

        deadline = 1.0  # The clock starts at zero.
        for offset in (-0.001, 0.0, 0.001):
            with self.subTest(offset=offset):
                clock = _Clock(step=0.0)
                inspecting = threading.Barrier(2, timeout=5)
                waiter: threading.Thread
                proc = mock.Mock(pid=1234, stdout=None, stderr=None, returncode=None)

                def wait():
                    nonlocal waiter
                    waiter = threading.current_thread()
                    inspecting.wait()
                    clock.now = deadline + offset
                    proc.returncode = 0
                    return 0

                def slow_inspect(name):
                    if proc.returncode is None:
                        # Release the child during inspect, then let the real waiter stamp
                        # the exit before advancing the clock past the deadline.
                        inspecting.wait()
                        waiter.join(timeout=5)
                        clock.now = deadline + 1
                    return None

                proc.wait.side_effect = wait
                popen = mock.Mock(return_value=proc)
                events: list = []
                with mock.patch("ocx.containers.time.monotonic", clock):
                    if offset < 0:
                        handle = self.foreground(popen, events, slow_inspect, run_timeout_sec=deadline)
                        self.assertEqual(handle.exit_code, 0)
                        self.assertEqual(events, [("launched", proc.pid)])
                    else:
                        with self.assertRaisesRegex(BackendError, "timed out"):
                            self.foreground(popen, events, slow_inspect, run_timeout_sec=deadline)
                proc.wait.assert_called_once_with()
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(clock.now, deadline + 1)

    def test_inspect_status_parsing(self) -> None:
        backend = ContainerBackend(inspect_fn=lambda name: name)
        for raw, started in ((self.STARTED, True), ("exited 2026-12-13T08:00:00Z", True),
                             ("dead 2026-12-13T08:00:00Z", True), (self.CREATED, False),
                             ("running 0001-01-01T00:00:00Z", False), ("running", False), ("", False),
                             ("restarting 2026-12-13T08:00:00Z", False)):
            with self.subTest(raw=raw):
                self.assertEqual(backend._container_started(raw), started)

    def test_injected_runner_confirms_after_return_unless_rejected(self) -> None:
        for code, confirmed in ((0, True), (7, True), (125, False), (127, False)):
            with self.subTest(code=code):
                events: list = []
                backend = ContainerBackend(runner=mock.Mock(return_value=subprocess.CompletedProcess([], code, "", "")),
                                           watchdog_fn=lambda *a: None)
                with mock.patch("ocx.containers._confirm_container_stopped", return_value=True):
                    backend.launch(self.container_plan(), task_id="t", wait=True, on_launch=self.on_launch(events))
                self.assertEqual(bool(events), confirmed)
        events = []
        backend = ContainerBackend(runner=mock.Mock(side_effect=FileNotFoundError("docker")), watchdog_fn=lambda *a: None)
        with self.assertRaises(Exception):
            backend.launch(self.container_plan(), task_id="t", wait=True, on_launch=self.on_launch(events))
        self.assertEqual(events, [])

    def test_container_pre_launch_refusal_never_confirms(self) -> None:
        events: list = []
        (self.tmp / "repo" / ".git").mkdir(parents=True)
        plan = replace(self.container_plan(), cwd=str(self.tmp / "repo"))
        runner = mock.Mock()
        with self.assertRaises(Exception):
            ContainerBackend(runner=runner).launch(plan, task_id="t", wait=False, on_launch=self.on_launch(events))
        self.assertEqual(events, [])
        runner.assert_not_called()


class NestedDispatchRecordTests(unittest.TestCase):
    """R2-6: a nested in-place run inside the pool pane never rewrites the pool's dispatch record."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.prompt = Path(tmp.name) / "t.prompt.md"
        self.prompt.write_text("# Task\n", encoding="utf-8")
        middleware.write_delivery_record(self.prompt, middleware.build_delivery_stages(
            enabled=False, matched=[], render=None, recorded=[], prompt_path=self.prompt, surface="test"))

    def test_same_prompt_relaunch_keeps_the_pool_record(self) -> None:
        first = middleware.mark_dispatched(self.prompt, dispatched_prompt=self.prompt, launcher="cli:run:pool")
        pool = dict(first["dispatched"])
        middleware.mark_dispatched(self.prompt, dispatched_prompt=self.prompt, launcher="cli:run:inplace")
        record = middleware.read_delivery_record(self.prompt)["dispatched"]
        self.assertEqual((record["launcher"], record["at"]), (pool["launcher"], pool["at"]))
        self.assertEqual([r["launcher"] for r in record["relaunches"]], ["cli:run:inplace"])

    def test_a_different_prompt_is_a_new_dispatch(self) -> None:
        middleware.mark_dispatched(self.prompt, dispatched_prompt=self.prompt, launcher="cli:run:pool")
        self.prompt.write_text("# Task\n\nround 2 feedback\n", encoding="utf-8")
        middleware.mark_dispatched(self.prompt, dispatched_prompt=self.prompt, launcher="cli:run:inplace")
        record = middleware.read_delivery_record(self.prompt)["dispatched"]
        self.assertEqual(record["launcher"], "cli:run:inplace")
        self.assertNotIn("relaunches", record)


class _FakeWorker:
    """A worker process that is not a process: it reads the dispatch record when the backend waits on it."""

    def __init__(self, prompt_path: Path, seen: list) -> None:
        self.pid = 4242
        self.returncode: int | None = None
        self._prompt_path = prompt_path
        self._seen = seen
        # Real, readable pipes whose write ends are already closed: the capture readers see a clean EOF.
        self.stdout = self._empty_pipe()
        self.stderr = self._empty_pipe()

    @staticmethod
    def _empty_pipe():
        read_fd, write_fd = os.pipe()
        os.close(write_fd)
        return os.fdopen(read_fd, "rb")

    def wait(self, timeout: float | None = None) -> int:
        record = middleware.read_delivery_record(self._prompt_path) or {}
        self._seen.append(record.get("dispatched"))
        self.returncode = 0
        return 0

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


class _FakeProcessFactory:
    """The only fake: stands in for subprocess.Popen. started lists every worker it created."""

    def __init__(self, prompt_path: Path, error: OSError | None = None) -> None:
        self.prompt_path = prompt_path
        self.error = error
        self.started: list[_FakeWorker] = []
        self.seen_in_wait: list = []

    def close(self) -> None:
        for worker in self.started:
            worker.stdout.close()
            worker.stderr.close()

    def __call__(self, argv, **_kwargs):
        if self.error is not None:
            raise self.error
        worker = _FakeWorker(self.prompt_path, self.seen_in_wait)
        self.started.append(worker)
        return worker


class CliBlockingRunDispatchTests(_HomeCase):
    """R2-6: 'pitloop run --backend subprocess --wait' records dispatched before the worker is waited on.

    The record is read at the moment the backend waits on the worker, so there is no race with a real
    process. Only the process factory (subprocess.Popen) is replaced; the CLI and backend wiring are real.
    """

    def setUp(self) -> None:
        super().setUp()
        repo = self.tmp / "brepo"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        (repo / "a.py").write_text("A = 0\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        config = self.tmp / "bcfg.json"
        config.write_text(json.dumps({"harnesses": {"probe": {
            "family": "pf", "executable": sys.executable, "default_model": "gpt-6.1-sol",
            "argv_template": ["-B", "-c", "pass", "{prompt_file}", "{model}"]}}}), encoding="utf-8")
        self.db, self.st = self.tmp / "b.db", self.tmp / "b.json"
        self.env = {"OCX_CONFIG_PATH": str(config), "PITLOOP_AUTO_MW": "0"}
        code, out, err = run_cli(["--db", str(self.db), "--state-out", str(self.st), "cut", "t1", "--repo", str(repo),
                                  "--goal", "g", "--allow", "a.py", "--executor", "probe", "--json"], self.env)
        self.assertEqual(code, 0, err)
        self.prompt_path = Path(json.loads(out)["prompt_path"])

    def factory(self, error: OSError | None = None) -> _FakeProcessFactory:
        factory = _FakeProcessFactory(self.prompt_path, error=error)
        self.addCleanup(factory.close)
        return factory

    def run_blocking(self) -> tuple[int, str, str]:
        return run_cli(["--db", str(self.db), "--state-out", str(self.st), "run", "t1", "--project", "brepo",
                        "--backend", "subprocess", "--wait", "--json"], self.env)

    def record(self) -> dict:
        return middleware.read_delivery_record(self.prompt_path)["dispatched"]

    def plain_plan(self) -> LaunchPlan:
        return LaunchPlan(executor="probe", model="m", argv=(sys.executable, "-c", "pass"), env={},
                          cwd=str(self.tmp), prompt_path=str(self.prompt_path))

    def plain_on_launch(self, _pid=None) -> None:
        middleware.mark_dispatched(self.prompt_path, dispatched_prompt=self.prompt_path,
                                   launcher="cli:run:subprocess")

    def test_capture_path_marks_dispatched_before_the_wait_through_the_cli(self) -> None:
        factory = self.factory()
        with mock.patch.object(ocx_cli, "SubprocessBackend", functools.partial(SubprocessBackend, popen=factory)):
            code, out, err = self.run_blocking()
        self.assertEqual(code, 0, err + out)
        self.assertEqual(len(factory.started), 1)
        (during,) = factory.seen_in_wait
        self.assertIsNotNone(during, "no dispatch record was readable while the backend waited")
        self.assertIs(during["dispatched"], True)
        self.assertEqual(during["launcher"], "cli:run:subprocess")

    def test_plain_path_marks_dispatched_before_the_wait_at_backend_level(self) -> None:
        """Stays at backend level: 'pitloop run --backend subprocess --wait' always takes the capture path."""
        factory = self.factory()
        handle = SubprocessBackend(popen=factory).launch(
            self.plain_plan(), task_id="t1", wait=True, capture_output=False, on_launch=self.plain_on_launch)
        self.assertEqual(handle.exit_code, 0)
        (during,) = factory.seen_in_wait
        self.assertIsNotNone(during, "no dispatch record was readable while the backend waited")
        self.assertIs(during["dispatched"], True)
        self.assertEqual(during["launcher"], "cli:run:subprocess")

    def test_failed_start_never_marks_dispatched_on_the_plain_path(self) -> None:
        factory = self.factory(OSError("cannot exec"))
        with self.assertRaises(BackendError):
            SubprocessBackend(popen=factory).launch(
                self.plain_plan(), task_id="t1", wait=True, capture_output=False, on_launch=self.plain_on_launch)
        self.assertEqual(factory.started, [])
        self.assertIs(self.record()["dispatched"], False)

    def test_failed_start_never_marks_dispatched_on_the_capture_path_through_the_cli(self) -> None:
        factory = self.factory(OSError("cannot exec"))
        with mock.patch.object(ocx_cli, "SubprocessBackend", functools.partial(SubprocessBackend, popen=factory)):
            code, out, err = self.run_blocking()
        self.assertNotEqual(code, 0, out)
        self.assertEqual(factory.started, [])
        self.assertIs(self.record()["dispatched"], False)

    def test_blocking_subprocess_run_marks_dispatched_after_return(self) -> None:
        code, out, err = self.run_blocking()
        self.assertEqual(code, 0, err + out)
        record = self.record()
        self.assertIs(record["dispatched"], True)
        self.assertEqual(record["launcher"], "cli:run:subprocess")


class PoolHarnessDirForwardingTests(_HomeCase):
    """R2-7: env-discovered manifests stay visible inside the pool pane."""

    def launch(self, env: dict[str, str] | None = None) -> str:
        sent: list[list[str]] = []

        def runner(cmd, **_kwargs):
            sent.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        slot = {"session": "demo-session", "tab_id": "w1:t1", "tab_label": "executor-sessions", "pane_id": "w1:p1",
                "free": True}
        with mock.patch("ocx.herdr.find_free_executor_pool_pane", return_value=(slot, 1)):
            ExecutorPoolBackend(tab_substr="executor-sessions", runner=runner,
                                ocx_argv_builder=lambda pane: ["pitloop", "run", "t1"]).launch(
                LaunchPlan(executor="zed", model="m", argv=("zed",), env=env or {}, cwd=str(self.tmp)), task_id="t1")
        return next(c for c in sent if c[3:5] == ["pane", "run"])[-1]

    def test_harness_dir_is_forwarded_when_set(self) -> None:
        mdir = self.tmp / "my manifests"
        with mock.patch.dict(os.environ, {"PITLOOP_HARNESS_DIR": str(mdir)}):
            line = self.launch()
        self.assertIn(f"PITLOOP_HARNESS_DIR={shlex.quote(str(mdir))}", line)
        self.assertTrue(line.endswith("pitloop run t1"))

    def test_harness_dir_is_absent_when_unset(self) -> None:
        self.assertNotIn("PITLOOP_HARNESS_DIR", self.launch())

    def pane_env(self, line: str) -> dict[str, str]:
        env: dict[str, str] = {}
        for token in shlex.split(line):
            if "=" not in token:
                break
            name, value = token.split("=", 1)
            env[name] = value
        return env

    def test_relative_paths_are_forwarded_absolute(self) -> None:
        # R3-5: the pane shell starts in another directory, so relative paths must not leak.
        here = self.tmp / "launch-cwd"
        here.mkdir()
        old = os.getcwd()
        os.chdir(here)
        self.addCleanup(os.chdir, old)
        # default_manifest_dirs() reads PITLOOP_HARNESS_DIR as ONE directory, so the pane gets
        # that one directory, absolute; discovery in the pane then sees the same manifests.
        (here / "harnesses").mkdir()
        (here / "harnesses" / "zed.toml").write_text(
            '[harness]\nname = "zed"\nfamily = "zfam"\nexecutable = "zed"\ndefault_model = "m"\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {"PITLOOP_HARNESS_DIR": "./harnesses"}):
            self.assertIn(Path("./harnesses"), default_manifest_dirs())
            env = self.pane_env(self.launch({"PITLOOP_PROFILES_PATH": "./profiles.toml"}))
        self.assertEqual(env["PITLOOP_HARNESS_DIR"], str(here / "harnesses"))
        self.assertEqual(env["PITLOOP_PROFILES_PATH"], str(here / "profiles.toml"))
        os.chdir(self.tmp)  # the pane's own working directory differs
        with mock.patch.dict(os.environ, {"PITLOOP_HARNESS_DIR": env["PITLOOP_HARNESS_DIR"]}):
            self.assertIn("zed", discover_manifest_specs())

    def test_relative_models_path_is_forwarded_absolute(self) -> None:
        # R5-2a: the pane must read the same models.toml (aliases) as the parent.
        here = self.tmp / "models-cwd"
        here.mkdir()
        old = os.getcwd()
        os.chdir(here)
        self.addCleanup(os.chdir, old)
        with mock.patch.dict(os.environ, {"OCX_MODELS_PATH": "./models.toml"}):
            env = self.pane_env(self.launch())
        self.assertEqual(env["OCX_MODELS_PATH"], str(here / "models.toml"))

    def test_absolute_models_path_is_forwarded_unchanged(self) -> None:
        with mock.patch.dict(os.environ, {"OCX_MODELS_PATH": str(self.tmp / "m.toml")}):
            env = self.pane_env(self.launch())
        self.assertEqual(env["OCX_MODELS_PATH"], str(self.tmp / "m.toml"))

    def test_absolute_paths_are_forwarded_unchanged(self) -> None:
        first = self.tmp / "a"
        with mock.patch.dict(os.environ, {"PITLOOP_HARNESS_DIR": str(first)}):
            env = self.pane_env(self.launch({"PITLOOP_PROFILES_PATH": str(self.tmp / "p.toml")}))
        self.assertEqual(env["PITLOOP_HARNESS_DIR"], str(first))
        self.assertEqual(env["PITLOOP_PROFILES_PATH"], str(self.tmp / "p.toml"))


class RejectedModelWithoutFallbackTests(_HomeCase):
    """R2-8: a rejected requested model that never fell back is never recorded as executed."""

    def runner(self, calls: list):
        def run(command, **_kwargs):
            calls.append(list(command))
            if "--model" in command:
                return subprocess.CompletedProcess(command, 1, "", "Error: model not found: gpt-6.1-sol")
            return subprocess.CompletedProcess(command, 0, verdict_json(), "")
        return run

    def review(self, calls: list, **kwargs):
        return run_critic_review(
            managed_task(), base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF, round_num=1,
            reviewer="aider", model="gpt-6.1-sol", runner=self.runner(calls), load_base_rules=False,
            custom_harnesses=AIDER, available_fn=lambda exe: True, now_iso=NOW, **kwargs,
        )

    def test_disabled_fallback_records_no_executed_model(self) -> None:
        calls: list = []
        report = self.review(calls, allow_model_fallback=False)
        self.assertEqual(len(calls), 1)
        self.assertEqual(report.verdict, "error")
        self.assertIsNone(report.reviewer_executed_model)
        self.assertEqual(report.reviewer_provider, "unknown")
        self.assertEqual(report.reviewer_requested_model, "gpt-6.1-sol")
        self.assertEqual(report.provider_evidence_source["reviewer"], "requested_model_rejected")

    def test_cost_guard_refusal_records_no_executed_model(self) -> None:
        calls: list = []
        report = self.review(calls, fallback_cost_guard=lambda *a: "over budget")
        self.assertEqual(len(calls), 1)
        self.assertIn("over budget", report.summary)
        self.assertIsNone(report.reviewer_executed_model)
        self.assertEqual(report.reviewer_provider, "unknown")

    def test_allowed_fallback_records_what_ran(self) -> None:
        calls: list = []
        report = self.review(calls)
        self.assertEqual(len(calls), 2)
        self.assertEqual(report.reviewer_executed_model, "auto")
        self.assertIn("fell back", report.fallback_reason)


# --------------------------------------------------------------------------- R3 blockers


class RecordedAuthorAliasTests(_HomeCase):
    """R3-1: a recorded author model is classified raw, like an executed reviewer model."""

    def setUp(self) -> None:
        super().setUp()
        models = self.tmp / "models.toml"
        write_models_toml(models, '[aliases.aider]\nsonnet = "gpt-6.1-sol"\n')
        env = mock.patch.dict(os.environ, {"OCX_MODELS_PATH": str(models)})
        env.start()
        self.addCleanup(env.stop)

    def review(self, model: str, runner, **kwargs):
        return run_critic_review(
            managed_task(executor="aider", model=model), base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF,
            round_num=1, runner=runner, load_base_rules=False, custom_harnesses=AIDER,
            available_fn=lambda exe: True, enforce_opposite_vendor=True, now_iso=NOW, **kwargs,
        )

    def test_alias_remap_never_turns_a_sonnet_author_into_openai(self) -> None:
        self.assertEqual(resolve_model_provider("aider", "sonnet", custom=AIDER)[0], "openai")  # request-time
        runner = mock.Mock()
        report = self.review("sonnet", runner, reviewer="claude")
        self.assertEqual(report.author_provider, "anthropic")
        self.assertEqual(report.verdict, "error")
        self.assertIn("same-vendor critic refused", report.summary)
        runner.assert_not_called()
        # Strict auto-selection never picks Claude for this author either.
        self.assertNotEqual(select_opposite_family_critic("aider", custom=AIDER, author_model="sonnet", strict=True),
                            "claude")

    def test_a_gpt_author_still_gets_claude(self) -> None:
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, verdict_json(), ""))
        report = self.review("gpt-6.1-sol", runner, reviewer="claude")
        self.assertEqual((report.author_provider, report.verdict), ("openai", "approve"))

    def test_identity_payload_fallback_classifies_the_reviewer_raw(self) -> None:
        from ocx.schema import CriticReport
        critic = CriticReport("p", "t", 1, "aider", "sonnet", "a", "b", "approve", (), (), "ok", 0.1, NOW)
        payload = review_identity_payload(critic, author_executor="claude", author_model="claude-sonnet-5-5",
                                          custom_harnesses=AIDER, enforce_opposite_vendor=True, require_coverage=True)
        self.assertEqual(payload["reviewer_provider"], "anthropic")
        self.assertEqual(payload["author_provider"], "anthropic")


class RestrictedRecordedAuthorTests(_HomeCase):
    """R3-2: a model recorded by restricted_argv_template is real author evidence."""

    def custom(self, *, pinned: str | None, restricted_binds: bool = True) -> dict:
        spec = {"family": "rf", "executable": "rf", "default_model": "gpt-6.1-sol",
                "argv_template": ["{prompt}"],
                "restricted_argv_template": ["--safe", *(["--model", "{model}"] if restricted_binds else []), "{prompt}"]}
        if pinned:
            spec["model_provider"] = pinned
        return {"rfix": spec}

    def review(self, model: str | None, custom: dict, runner):
        return run_critic_review(
            managed_task(executor="rfix", model=model), base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF,
            round_num=1, reviewer="claude", runner=runner, load_base_rules=False, custom_harnesses=custom,
            available_fn=lambda exe: True, enforce_opposite_vendor=True, now_iso=NOW,
        )

    def test_restricted_sonnet_is_kept_and_claude_is_refused(self) -> None:
        for pinned in ("openai", None):
            with self.subTest(pinned=pinned):
                runner = mock.Mock()
                report = self.review("sonnet", self.custom(pinned=pinned), runner)
                self.assertEqual((report.author_model, report.author_provider), ("sonnet", "anthropic"))
                self.assertEqual(report.verdict, "error")
                self.assertIn("same-vendor critic refused", report.summary)
                runner.assert_not_called()

    def test_unsent_models_still_fall_back_to_metadata_or_unknown(self) -> None:
        # Neither template binds {model}: a recorded "sonnet" proves nothing.
        neither = self.custom(pinned="openai", restricted_binds=False)
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, verdict_json(), ""))
        report = self.review("sonnet", neither, runner)
        self.assertEqual((report.author_model, report.author_provider), ("auto", "openai"))
        self.assertEqual(report.verdict, "approve")
        # Empty task model: the plain launch never sent the default.
        self.assertEqual(resolve_model_provider("rfix", None, custom=self.custom(pinned="openai"), role="worker")[0],
                         "openai")
        self.assertEqual(resolve_model_provider("rfix", None, custom=self.custom(pinned=None), role="worker")[0],
                         "unknown")
        report = self.review(None, self.custom(pinned=None), mock.Mock())
        self.assertEqual((report.author_provider, report.verdict), ("unknown", "error"))


class SingleWriterDispatchTests(NestedDispatchRecordTests):
    """R3-4: preserve_existing never rewrites an existing dispatched record."""

    def test_preserve_existing_keeps_a_mismatched_nested_record(self) -> None:
        self.prompt.write_text("# Task\n\nchanged during pane acquisition\n", encoding="utf-8")
        nested = middleware.mark_dispatched(self.prompt, dispatched_prompt=self.prompt, launcher="cli:run:inplace")
        before = dict(nested["dispatched"])
        middleware.mark_dispatched(self.prompt, dispatched_prompt=self.prompt, launcher="cli:run:pool",
                                   prompt_sha256="0" * 64, preserve_existing=True)
        after = middleware.read_delivery_record(self.prompt)["dispatched"]
        for key in ("prompt_sha256", "matches_rendered", "at", "launcher"):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual([r["launcher"] for r in after["relaunches"]], ["cli:run:pool"])

    def test_without_preserve_a_different_fingerprint_is_rewritten(self) -> None:
        middleware.mark_dispatched(self.prompt, dispatched_prompt=self.prompt, launcher="cli:run:inplace")
        middleware.mark_dispatched(self.prompt, dispatched_prompt=self.prompt, launcher="cli:run:pool",
                                   prompt_sha256="0" * 64)
        self.assertEqual(middleware.read_delivery_record(self.prompt)["dispatched"]["prompt_sha256"], "0" * 64)

    def test_preserve_existing_writes_when_nothing_was_dispatched(self) -> None:
        middleware.mark_dispatched(self.prompt, dispatched_prompt=self.prompt, launcher="mcp:dispatch:fallback",
                                   preserve_existing=True)
        record = middleware.read_delivery_record(self.prompt)["dispatched"]
        self.assertEqual((record["dispatched"], record["launcher"]), (True, "mcp:dispatch:fallback"))


class PoolParentNeverOverwritesTests(CliLessonDeliveryTests):
    """R3-4 end to end: the nested worker's fingerprint survives the pool parent's return."""

    def test_nested_worker_mismatch_survives_the_parent(self) -> None:
        payload = self.cut("t-nested", {"PITLOOP_AUTO_MW": "1"})
        prompt = Path(payload["prompt_path"])

        class NestedWorkerPool(FakePool):
            def launch(self, plan, **_kwargs):
                # Inside the pane: the prompt changed while the pane was acquired, and the
                # nested in-place run records what it actually launched.
                with prompt.open("a", encoding="utf-8") as handle:
                    handle.write("\nlate edit\n")
                self.run_pane()
                return SimpleNamespace(pane_id="p-9", message="launched")

        with mock.patch.object(ocx_cli, "ExecutorPoolBackend", NestedWorkerPool), \
                mock.patch.object(ocx_cli, "resolve_pool_session", return_value=""), \
                mock.patch.object(ocx_cli, "resolve_pool_tab", return_value=""):
            code, out, err = run_cli(["--db", str(self.db), "--state-out", str(self.st), "run", "t-nested",
                                      "--project", "cli-repo", "--pool", "--json"])
        self.assertEqual(code, 0, err + out)
        record = middleware.read_delivery_record(prompt)["dispatched"]
        self.assertEqual(record["launcher"], "cli:run:inplace")
        self.assertEqual(record["prompt_sha256"], sha256_file(prompt))
        self.assertFalse(record["matches_rendered"])
        # The pool parent never writes a dispatch record (not even a relaunch note): single writer.
        self.assertNotIn("relaunches", record)


class McpDispatchFallbackAndExecutorTests(_McpCase):
    """R3-4 MCP fallback and the R3 note on explicit empty executors."""

    def test_successful_launcher_without_a_record_gets_a_fallback_record(self) -> None:
        self.server.runner = mock.Mock(return_value=subprocess.CompletedProcess(
            [], 0, stdout=json.dumps({"pane_id": "p-1", "backend": "pool"}), stderr=""))
        payload, is_error = self.dispatch(self.make_repo(), launch=True)
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["lesson_delivery"]["dispatched"]["launcher"], "mcp:dispatch:fallback")

    def test_launcher_record_is_never_replaced_by_the_fallback(self) -> None:
        self.server.runner = in_process_cli_launcher
        payload, is_error = self.dispatch(self.make_repo(), launch=True)
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["lesson_delivery"]["dispatched"]["launcher"], "cli:run:inplace")
        self.assertNotIn("relaunches", payload["lesson_delivery"]["dispatched"])

    def test_explicit_empty_executor_is_refused_not_routed(self) -> None:
        for blank in ("", "   "):
            with self.subTest(executor=blank):
                payload, is_error = self.dispatch(self.make_repo(f"blank{len(blank)}"), executor=blank, dry_run=True)
                self.assertTrue(is_error)
                self.assertIn("Unknown or disabled executor ''", payload["error"])

    def test_omitted_executor_still_means_auto(self) -> None:
        # (An explicit null is already refused by argument validation, before dispatch runs.)
        for args in ({},):
            with self.subTest(args=args):
                repo = self.make_repo(f"omitted{len(args)}")
                payload, is_error = self.call("pitloop_dispatch", {
                    "task_id": f"task-auto{len(args)}", "repo": str(repo), "goal": "Add a helper",
                    "allowed_paths": ["src/"], "acceptance_cmd": f'{sys.executable} -c "raise SystemExit(0)"',
                    "tier": 2, "dry_run": True, **args,
                })
                self.assertFalse(is_error, payload)


# --------------------------------------------------------------------------- R4 blockers


class _PoolRunCase(_HomeCase):
    """One repo, a config with bundled Aider, and an in-process 'pitloop run --pool'."""

    def setUp(self) -> None:
        super().setUp()
        self.repo = self.tmp / "prepo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.py").write_text("A = 0\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        self.config = self.tmp / "pcfg.json"
        self.config.write_text(json.dumps({"harnesses": AIDER}), encoding="utf-8")
        self.db, self.st = self.tmp / "p.db", self.tmp / "p.json"
        self.env = {"OCX_CONFIG_PATH": str(self.config), "PITLOOP_AUTO_MW": "0"}

    def alias_sonnet_to_gpt(self) -> None:
        models = self.tmp / "models.toml"
        write_models_toml(models, '[aliases.aider]\nsonnet = "gpt-6.1-sol"\n')
        self.env["OCX_MODELS_PATH"] = str(models)

    def cut_and_run(self, task_id: str, pool_cls, *, cut_args: tuple[str, ...] = (),
                    run_args: tuple[str, ...] = ()) -> ManagedTask:
        code, _, err = run_cli(["--db", str(self.db), "--state-out", str(self.st), "cut", task_id, "--repo",
                                str(self.repo), "--goal", "g", "--allow", "a.py", "--executor", "aider", "--json",
                                *cut_args], self.env)
        self.assertEqual(code, 0, err)
        with mock.patch.object(ocx_cli, "ExecutorPoolBackend", pool_cls), \
                mock.patch.object(ocx_cli, "resolve_pool_session", return_value=""), \
                mock.patch.object(ocx_cli, "resolve_pool_tab", return_value=""):
            code, out, err = run_cli(["--db", str(self.db), "--state-out", str(self.st), "run", task_id,
                                      "--project", "prepo", "--pool", "--json", *run_args], self.env)
        self.assertEqual(code, 0, err + out)
        with TaskStateMachine(self.db, self.st) as sm:
            return sm.get_task("prepo", task_id)

    def review(self, task: ManagedTask, reviewer: str | None):
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, codex_stdout("gpt-6.1-sol"), ""))
        with mock.patch.dict(os.environ, self.env):
            report = run_critic_review(
                replace(task, worktree="/nonexistent/wt"), base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF,
                round_num=1, reviewer=reviewer, runner=runner, load_base_rules=False, custom_harnesses=AIDER,
                available_fn=lambda exe: True, enforce_opposite_vendor=True, now_iso=NOW,
            )
        return report, runner


class PoolAliasCanonicalModelTests(_PoolRunCase):
    """R4-1a: the pool launch sends and records the canonical model, never the raw alias."""

    def recording_pool(self):
        seen: list = []

        class RecordingPool(FakePool):
            def launch(self, plan, **kwargs):
                seen.append(plan)
                return super().launch(plan, **kwargs)
        return RecordingPool, seen

    def test_alias_remap_is_canonicalized_and_review_refuses_codex(self) -> None:
        self.alias_sonnet_to_gpt()
        pool, seen = self.recording_pool()
        task = self.cut_and_run("t-alias", pool)
        self.assertEqual(seen[0].model, "gpt-6.1-sol")
        self.assertIn("gpt-6.1-sol", seen[0].argv)
        self.assertNotIn("sonnet", seen[0].argv)
        self.assertEqual(task.model, "gpt-6.1-sol")
        report, runner = self.review(task, "codex")
        self.assertEqual(report.author_provider, "openai")
        self.assertEqual(report.verdict, "error")
        self.assertIn("same-vendor critic refused", report.summary)
        runner.assert_not_called()

    def test_without_the_remap_sonnet_stays_anthropic_and_codex_is_accepted(self) -> None:
        pool, seen = self.recording_pool()
        task = self.cut_and_run("t-plain", pool)
        self.assertEqual(task.model, seen[0].model)
        report, _ = self.review(task, "codex")
        self.assertEqual((report.author_provider, report.verdict), ("anthropic", "approve"))


class ExactlyOnceAliasTests(_PoolRunCase):
    """R5-1: aliases expand exactly once (daily -> sonnet, never on to gpt-6.1-sol)."""

    def setUp(self) -> None:
        super().setUp()
        models = self.tmp / "models.toml"
        write_models_toml(models, '[aliases.aider]\ndaily = "sonnet"\nsonnet = "gpt-6.1-sol"\n')
        self.env["OCX_MODELS_PATH"] = str(models)

    def test_run_model_daily_resolves_once_to_sonnet(self) -> None:
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(resolve_model_for_harness("aider", "daily", custom=AIDER), "sonnet")
            self.assertEqual(resolve_model_provider("aider", "daily", custom=AIDER)[0], "anthropic")
        task = self.cut_and_run("t-daily", FakePool, run_args=("--model", "daily"))
        self.assertEqual(task.model, "sonnet")
        report, _ = self.review(task, "codex")
        self.assertEqual((report.author_provider, report.verdict), ("anthropic", "approve"))

    def test_cut_model_daily_then_run_stays_sonnet(self) -> None:
        # The contract model was already resolved by 'pitloop cut'; run never expands it again.
        self.assertEqual(self.cut_and_run("t-cut-daily", FakePool, cut_args=("--model", "daily")).model, "sonnet")

    def test_raw_default_is_still_expanded_once(self) -> None:
        # Aider's raw default 'sonnet' is expanded exactly once, to gpt-6.1-sol.
        self.assertEqual(self.cut_and_run("t-default", FakePool).model, "gpt-6.1-sol")


class NestedPoolModelResolvedTests(_PoolRunCase):
    """R6-1: the nested in-place run uses the parent's resolved model verbatim."""

    def setUp(self) -> None:
        super().setUp()
        models = self.tmp / "models.toml"
        write_models_toml(models, '[aliases.aider]\ndaily = "sonnet"\nsonnet = "gpt-6.1-sol"\n')
        self.env["OCX_MODELS_PATH"] = str(models)

    def nested_pool(self, launched: list):
        """A pool whose pane really runs the parent's nested argv through cli.main()."""

        class InPlaceRecorder:
            name = "inplace"

            def __init__(self, *args, **kwargs) -> None:
                pass

            def is_available(self) -> bool:
                return True

            def launch(self, plan, *, task_id, wait=True, on_launch=None, **_kwargs):
                launched.append(("nested", plan))
                if on_launch is not None:
                    on_launch(None)  # the worker started: the claimed launch is confirmed
                return SimpleNamespace(backend="inplace", pane_id=None, pid=None, exit_code=0,
                                       container_id=None, message="ok")

        class ExecutingPool(FakePool):
            def __init__(self, **kwargs) -> None:
                self.builder = kwargs["ocx_argv_builder"]

            def launch(self, plan, *, task_id, **_kwargs):
                launched.append(("parent", plan))
                argv = self.builder("p-9")
                launched.append(("argv", argv))
                with mock.patch.object(ocx_cli, "InPlaceBackend", InPlaceRecorder):
                    code = ocx_cli.main(list(argv[1:]))
                launched.append(("nested_exit", code))
                return SimpleNamespace(pane_id="p-9", message="launched")

        return ExecutingPool

    def test_parent_and_nested_run_both_launch_sonnet(self) -> None:
        launched: list = []
        task = self.cut_and_run("t-nest-daily", self.nested_pool(launched), run_args=("--model", "daily"))
        steps = dict((kind, value) for kind, value in launched)
        argv = steps["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertIn("--model-resolved", argv)
        self.assertEqual(steps["nested_exit"], 0)
        for kind in ("parent", "nested"):
            with self.subTest(kind=kind):
                plan = steps[kind]
                self.assertEqual(plan.model, "sonnet")
                self.assertIn("sonnet", plan.argv)
                self.assertNotIn("gpt-6.1-sol", plan.argv)
        self.assertEqual(task.model, "sonnet")
        report, _ = self.review(task, "codex")
        self.assertEqual(report.author_provider, "anthropic")

    def test_without_the_flag_a_direct_run_still_resolves_the_alias(self) -> None:
        # A user's own 'run --model sonnet' resolves once, through the user alias.
        task = self.cut_and_run("t-direct", FakePool, run_args=("--executor", "aider", "--model", "sonnet"))
        self.assertEqual(task.model, "gpt-6.1-sol")


class PoolSingleWriterModelTests(_PoolRunCase):
    """R5-2b: a nested run:inplace event, not a value comparison, decides who wrote the model."""

    def nested_transition(self, task_id: str, model: str) -> None:
        with TaskStateMachine(self.db, self.st) as sm:
            sm.transition_task("prepo", task_id, "running", source="run:inplace", model=model, publish=False)

    def test_nested_model_equal_to_the_old_value_is_preserved(self) -> None:
        # Stored gpt-6.1-sol; the parent (no alias config) requests sonnet; the pane maps
        # sonnet -> gpt-6.1-sol and records it. The parent must not write sonnet back.
        case = self

        class NestedPool(FakePool):
            def launch(self, plan, *, task_id, **_kwargs):
                case.assertEqual(plan.model, "claude-sonnet-5-5")  # the parent's own request
                case.nested_transition(task_id, "gpt-6.1-sol")
                return SimpleNamespace(pane_id="p-9", message="launched")

        task = self.cut_and_run("t-equal", NestedPool, cut_args=("--model", "gpt-6.1-sol"),
                                run_args=("--model", "sonnet"))
        self.assertEqual(task.model, "gpt-6.1-sol")

    def test_nested_write_after_the_handoff_is_never_raced_by_the_parent(self) -> None:
        # Deferred pool confirmation: the parent never transitions the task, so a nested write
        # that commits after launch() returned can never be overwritten by the parent.
        case = self
        real_transition = TaskStateMachine.transition_task
        sources: list[str] = []

        def transition(machine, project, task_id, to_state, **kwargs):
            sources.append(kwargs.get("source"))
            return real_transition(machine, project, task_id, to_state, **kwargs)

        class LateNestedPool(FakePool):
            def launch(self, plan, *, task_id, **_kwargs):
                return SimpleNamespace(pane_id="p-9", message="launched")  # handoff only

        with mock.patch.object(TaskStateMachine, "transition_task", transition):
            task = self.cut_and_run("t-race", LateNestedPool)
        self.assertNotIn("run:pool", sources, "the pool parent never writes running")
        self.assertEqual(task.state, "queued")
        case.nested_transition("t-race", "gpt-6.1-mini")
        with TaskStateMachine(self.db, self.st) as sm:
            self.assertEqual(sm.get_task("prepo", "t-race").model, "gpt-6.1-mini")

    def test_the_nested_run_records_the_parents_resolved_model(self) -> None:
        task = self.cut_and_run("t-solo", FakePool, cut_args=("--model", "gpt-6.1-sol"), run_args=("--model", "sonnet"))
        self.assertEqual(task.model, "claude-sonnet-5-5")
        self.assertEqual(task.state, "running")
        with TaskStateMachine(self.db, self.st) as sm:
            sources = [row[0] for row in sm.connection.execute(
                "SELECT source FROM task_events WHERE task_id = 't-solo' ORDER BY event_id")]
        self.assertIn("run:inplace", sources)
        self.assertNotIn("run:pool", sources)


class PoolNestedModelTests(_PoolRunCase):
    """R4-1b: the parent keeps a concrete model the nested in-place run recorded."""

    def test_nested_executed_model_survives_the_parent(self) -> None:
        db, st = self.db, self.st

        class NestedModelPool(FakePool):
            def launch(self, plan, *, task_id, **_kwargs):
                # The nested in-place run records its launch (and model) as run:inplace.
                with TaskStateMachine(db, st) as sm:
                    sm.transition_task("prepo", task_id, "running", source="run:inplace",
                                       model="gpt-6.1-mini", publish=False)
                return SimpleNamespace(pane_id="p-9", message="launched")

        self.assertEqual(self.cut_and_run("t-nested", NestedModelPool).model, "gpt-6.1-mini")

    def test_nested_run_records_the_concrete_model_it_launched(self) -> None:
        self.assertEqual(self.cut_and_run("t-quiet", FakePool).model, "sonnet")

    def test_handoff_without_a_nested_launch_records_no_model(self) -> None:
        class HandoffOnlyPool(FakePool):
            def launch(self, plan, *, task_id, **_kwargs):
                return SimpleNamespace(pane_id="p-9", message="launched")

        before = self.cut_and_run("t-handoff", HandoffOnlyPool)
        self.assertEqual(before.state, "queued", "a handoff alone is not a launch")
        with TaskStateMachine(self.db, self.st) as sm:
            sources = [row[0] for row in sm.connection.execute(
                "SELECT source FROM task_events WHERE task_id = 't-handoff' ORDER BY event_id")]
        self.assertNotIn("run:pool", sources)
        self.assertNotIn("run:inplace", sources)

    def test_stale_auto_is_replaced_by_the_nested_runs_concrete_model(self) -> None:
        db = self.db

        class NestedAutoPool(FakePool):
            def launch(self, plan, *, task_id, **kwargs):
                # A stale 'auto' left on the row before the pane runs is never kept as executed.
                with contextlib.closing(sqlite3.connect(db, timeout=5)) as conn:
                    conn.execute("UPDATE tasks SET model = 'auto' WHERE task_id = ?", (task_id,))
                    conn.commit()
                return super().launch(plan, task_id=task_id, **kwargs)

        self.assertEqual(self.cut_and_run("t-auto", NestedAutoPool).model, "sonnet")


class CliContainerDispatchTests(_HomeCase):
    """R4-2: a backend that withholds on_launch is never marked dispatched by the CLI."""

    def run_container(self, task_id: str, docker_exit: int) -> dict:
        repo = self.tmp / f"crepo-{task_id}"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        (repo / "a.py").write_text("A = 0\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        config = self.tmp / "ccfg.json"
        config.write_text(json.dumps({"harnesses": {"probe": {
            "family": "pf", "executable": "probe-worker", "default_model": "gpt-6.1-sol",
            "argv_template": ["{prompt_file}", "{model}"]}}}), encoding="utf-8")
        db, st = self.tmp / f"{task_id}.db", self.tmp / f"{task_id}.json"
        env = {"OCX_CONFIG_PATH": str(config), "PITLOOP_AUTO_MW": "0"}
        code, out, err = run_cli(["--db", str(db), "--state-out", str(st), "cut", task_id, "--repo", str(repo),
                                  "--goal", "g", "--allow", "a.py", "--executor", "probe", "--json"], env)
        self.assertEqual(code, 0, err)
        prompt = Path(json.loads(out)["prompt_path"])

        main_runs: list[list[str]] = []

        def docker(command, **_kwargs):
            if command[:2] == ["docker", "run"] and "--name" in command:
                main_runs.append(list(command))
                return subprocess.CompletedProcess(command, docker_exit, "", "docker: rejected" if docker_exit else "")
            return subprocess.CompletedProcess(command, 0, "/usr/local/bin/probe-worker\n", "")

        real = ContainerBackend

        def factory(spec=None, **kwargs):
            image_spec = replace(spec or ContainerSpec(), image="ocx-worker:local")  # passes the image check
            return real(image_spec, **{**kwargs, "runner": docker, "which": lambda exe: "/usr/bin/docker",
                                       "watchdog_fn": lambda *a: None})

        with mock.patch.object(ocx_cli, "ContainerBackend", factory), \
                mock.patch("ocx.containers._confirm_container_stopped", return_value=True):
            run_cli(["--db", str(db), "--state-out", str(st), "run", task_id, "--project", repo.name,
                     "--backend", "container", "--wait", "--json"], env)
        self.assertEqual(len(main_runs), 1, "the container run itself was attempted")
        return middleware.read_delivery_record(prompt)["dispatched"]

    def test_docker_exit_125_leaves_dispatched_false(self) -> None:
        record = self.run_container("t125", 125)
        self.assertFalse(record["dispatched"])
        self.assertIsNone(record["prompt_sha256"])

    def test_a_started_container_is_dispatched(self) -> None:
        record = self.run_container("t0", 0)
        self.assertTrue(record["dispatched"])
        self.assertEqual(record["launcher"], "cli:run:container")


class DeliveryRecordLockTests(unittest.TestCase):
    """R4-4: the read-check-write in mark_dispatched is atomic across writers."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.prompt = Path(tmp.name) / "t.prompt.md"
        self.prompt.write_text("# Task A\n", encoding="utf-8")
        middleware.write_delivery_record(self.prompt, middleware.build_delivery_stages(
            enabled=True, matched=[], render={"prompt_sha256": "a" * 64}, recorded=[],
            prompt_path=self.prompt, surface="test"))

    def test_parent_read_then_worker_write_never_loses_the_worker_fingerprint(self) -> None:
        import threading

        parent_read, worker_done = threading.Event(), threading.Event()
        real_read = middleware.read_delivery_record
        parent_thread: list = []

        def read(prompt_path):
            record = real_read(prompt_path)
            if parent_thread and threading.current_thread() is parent_thread[0]:
                parent_read.set()
                # Give the worker every chance to write inside the parent's read-check-write.
                worker_done.wait(timeout=0.5)
            return record

        def parent() -> None:
            middleware.mark_dispatched(self.prompt, launcher="cli:run:pool", prompt_sha256="a" * 64,
                                       preserve_existing=True)

        def worker() -> None:
            parent_read.wait(timeout=5)
            middleware.mark_dispatched(self.prompt, launcher="cli:run:inplace", prompt_sha256="b" * 64)
            worker_done.set()

        with mock.patch.object(middleware, "read_delivery_record", side_effect=read):
            threads = [threading.Thread(target=parent), threading.Thread(target=worker)]
            parent_thread.append(threads[0])
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
        record = real_read(self.prompt)["dispatched"]
        self.assertEqual(record["prompt_sha256"], "b" * 64)
        self.assertFalse(record["matches_rendered"])
        self.assertEqual(record["launcher"], "cli:run:inplace")

    def test_lock_is_exclusive_across_independent_handles(self) -> None:
        import threading

        entered: list[str] = []
        with middleware.delivery_record_lock(self.prompt):
            thread = threading.Thread(target=lambda: (middleware.write_delivery_record(self.prompt, {"x": 1}),
                                                      entered.append("writer")))
            thread.start()
            thread.join(timeout=0.3)
            self.assertEqual(entered, [], "a writer must wait while the lock is held")
        thread.join(timeout=5)
        self.assertEqual(entered, ["writer"])
        self.assertEqual(middleware.read_delivery_record(self.prompt), {"x": 1})

    def test_lock_degrades_to_no_lock_without_fcntl(self) -> None:
        with mock.patch.dict(sys.modules, {"fcntl": None}):
            with middleware.delivery_record_lock(self.prompt):
                self.assertTrue(middleware.write_delivery_record(self.prompt, {"y": 2}))
        self.assertEqual(middleware.read_delivery_record(self.prompt), {"y": 2})


class StripAutoContextTests(unittest.TestCase):
    def test_strip_removes_every_managed_block_and_keeps_the_rest(self) -> None:
        text = (f"# Task\n\nDo it.\n\n{MARKER}\n- Route: x\n- Lesson [check]: secret\n"
                f"\n## Feedback for round 2\nfix\n\n{MARKER}\n- Lesson [x]: again\n")
        stripped = middleware.strip_auto_context(text)
        self.assertNotIn(MARKER, stripped)
        self.assertNotIn("Lesson", stripped)
        self.assertIn("## Feedback for round 2\nfix", stripped)
        self.assertTrue(stripped.startswith("# Task\n\nDo it."))
        self.assertEqual(middleware.strip_auto_context("plain\n"), "plain\n")


if __name__ == "__main__":
    unittest.main()
