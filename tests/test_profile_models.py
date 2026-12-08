"""Hermetic unit tests for TOML-backed model profile overrides."""

from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from ocx.harnesses import (
    BUILTIN_HARNESS_SPECS,
    HarnessSpec,
    resolve_model_for_harness,
    resolve_profile_effort,
    resolve_profile_model,
)
from ocx.profile_models import (
    ModelOverrides,
    apply_model_overrides,
    default_models_path,
    load_model_overrides,
    render_default_models_toml,
)



def setUpModule():
    temporary = tempfile.TemporaryDirectory(prefix="ocx-hermetic-")
    unittest.addModuleCleanup(temporary.cleanup)
    root = Path(temporary.name)
    environment = patch.dict(os.environ, {
        "HOME": str(root), "OCX_MODELS_PATH": str(root / "models.toml"),
        "OCX_CONFIG_PATH": str(root / "config.json"),
    })
    environment.start()
    unittest.addModuleCleanup(environment.stop)


class ProfileModelsPathTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ocx-models-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)

    def test_default_path_returns_ocx_location_when_none_exist(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "home", return_value=self.home):
            self.assertEqual(default_models_path(), self.home / ".config/ocx/models.toml")

    def test_default_path_falls_back_to_pitloop_when_only_pitloop_exists(self) -> None:
        pitloop_path = self.home / ".config/pitloop/models.toml"
        pitloop_path.parent.mkdir(parents=True, exist_ok=True)
        pitloop_path.write_text("", encoding="utf-8")
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "home", return_value=self.home):
            self.assertEqual(default_models_path(), pitloop_path)

    def test_default_path_prefers_ocx_when_both_exist(self) -> None:
        ocx_path = self.home / ".config/ocx/models.toml"
        pitloop_path = self.home / ".config/pitloop/models.toml"
        for target in (ocx_path, pitloop_path):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("", encoding="utf-8")
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "home", return_value=self.home):
            self.assertEqual(default_models_path(), ocx_path)

    def test_env_var_takes_precedence_and_expands_tilde(self) -> None:
        ocx_path = self.home / ".config/ocx/models.toml"
        ocx_path.parent.mkdir(parents=True, exist_ok=True)
        ocx_path.write_text("", encoding="utf-8")
        custom_path = self.home / "custom/models.toml"
        with patch.dict(os.environ, {"OCX_MODELS_PATH": f"  {custom_path}  "}, clear=True), patch.object(
            Path, "home", return_value=self.home
        ):
            self.assertEqual(default_models_path(), custom_path)

        with patch.dict(os.environ, {"OCX_MODELS_PATH": "~/override/models.toml"}, clear=True), patch.object(
            Path, "home", return_value=self.home
        ):
            self.assertEqual(default_models_path(), (Path("~/override/models.toml")).expanduser())

    def test_blank_env_var_falls_through_to_default_search(self) -> None:
        with patch.dict(os.environ, {"OCX_MODELS_PATH": "   "}, clear=True), patch.object(
            Path, "home", return_value=self.home
        ):
            self.assertEqual(default_models_path(), self.home / ".config/ocx/models.toml")


class LoadModelOverridesTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="ocx-models-load-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "models.toml"

    def write_toml(self, content: str) -> Path:
        self.path.write_text(content, encoding="utf-8")
        return self.path

    def test_optional_default_path_missing_returns_empty_overrides(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "home", return_value=self.root):
            first = load_model_overrides()
            second = load_model_overrides()
        self.assertEqual(first, ModelOverrides())
        self.assertIsNot(first.tiers, second.tiers)

    def test_optional_env_path_missing_returns_empty_overrides(self) -> None:
        missing = self.root / "does-not-exist.toml"
        with patch.dict(os.environ, {"OCX_MODELS_PATH": str(missing)}, clear=True):
            self.assertEqual(load_model_overrides(), ModelOverrides())

    def test_optional_loads_pitloop_fallback_automatically(self) -> None:
        pitloop_path = self.root / ".config/pitloop/models.toml"
        pitloop_path.parent.mkdir(parents=True, exist_ok=True)
        pitloop_path.write_text('[tiers.claude]\ncheap = "claude-haiku-4-5"\n', encoding="utf-8")
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "home", return_value=self.root):
            loaded = load_model_overrides()
        self.assertEqual(loaded.tiers, {"claude": {"cheap": "claude-haiku-4-5"}})

    def test_explicit_missing_path_raises_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "not found"):
            load_model_overrides(self.root / "missing.toml")

    def test_directory_path_raises_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "not a file"):
            load_model_overrides(self.root)

    def test_invalid_toml_and_invalid_utf8_raise_value_error(self) -> None:
        self.write_toml("[tiers.claude\ncheap = 'unterminated")
        with self.assertRaisesRegex(ValueError, "Cannot read model overrides"):
            load_model_overrides(self.path)

        self.path.write_bytes(b"\xff\xfe\x00")
        with self.assertRaisesRegex(ValueError, "Cannot read model overrides"):
            load_model_overrides(self.path)

    def test_empty_file_returns_empty_overrides(self) -> None:
        self.write_toml("# comment only\n")
        self.assertEqual(load_model_overrides(self.path), ModelOverrides())

    def test_full_valid_toml_parses_all_sections(self) -> None:
        self.write_toml(
            """
            [tiers.claude]
            default = "claude-sonnet-5-5"
            cheap = "claude-haiku-4-5"
            standard = "claude-sonnet-5-5"
            frontier = "claude-opus-5-5"

            [tiers.codex]
            cheap = "gpt-6.1-mini"
            standard = "gpt-6.1-sol"
            frontier = "gpt-6.2-astra"

            [tiers.local_llm]
            default = "qwen2.5-coder:32b"
            frontier = "llama3.3-70b"

            [effort.claude]
            cheap = "LOW"
            standard = "Medium"
            frontier = "HIGH"

            [aliases.claude]
            fast = "claude-haiku-4-5"
            sonnet = "claude-sonnet-5-5"

            [aliases.codex]
            mini = "gpt-6.1-mini"

            [critics.preferred]
            claude = ["Codex", "agy"]
            codex = ["claude", "gemini"]

            [critics.adversarial]
            claude = ["codex", "gpt-6.2-astra"]
            codex = { harness = "claude", model = "claude-opus-5-5" }

            [routing]
            allowed_subagent_families = ["Anthropic", "OpenAI"]
            escalate_below_pass_rate = 0.75
            min_bucket_samples = 8
            """
        )
        loaded = load_model_overrides(self.path)
        self.assertEqual(
            loaded.tiers,
            {
                "claude": {
                    "default": "claude-sonnet-5-5",
                    "cheap": "claude-haiku-4-5",
                    "standard": "claude-sonnet-5-5",
                    "frontier": "claude-opus-5-5",
                },
                "codex": {
                    "cheap": "gpt-6.1-mini",
                    "standard": "gpt-6.1-sol",
                    "frontier": "gpt-6.2-astra",
                },
                "local_llm": {
                    "default": "qwen2.5-coder:32b",
                    "frontier": "llama3.3-70b",
                },
            },
        )
        self.assertEqual(
            loaded.effort,
            {"claude": {"cheap": "low", "standard": "medium", "frontier": "high"}},
        )
        self.assertEqual(
            loaded.aliases,
            {
                "claude": {"fast": "claude-haiku-4-5", "sonnet": "claude-sonnet-5-5"},
                "codex": {"mini": "gpt-6.1-mini"},
            },
        )
        self.assertEqual(
            loaded.preferred_critics,
            {"claude": ("codex", "agy"), "codex": ("claude", "gemini")},
        )
        self.assertEqual(
            loaded.adversarial_critics,
            {"claude": ("codex", "gpt-6.2-astra"), "codex": ("claude", "claude-opus-5-5")},
        )
        self.assertEqual(loaded.allowed_subagent_families, ("anthropic", "openai"))
        self.assertEqual(loaded.escalate_below_pass_rate, 0.75)
        self.assertIs(type(loaded.escalate_below_pass_rate), float)
        self.assertEqual(loaded.min_bucket_samples, 8)

    def test_routing_boundaries_and_empty_allowed_families(self) -> None:
        for rate in ("0", "0.0", "0.6", "1", "1.0"):
            with self.subTest(rate=rate):
                self.write_toml(
                    f"""
                    [routing]
                    allowed_subagent_families = []
                    escalate_below_pass_rate = {rate}
                    min_bucket_samples = 1
                    """
                )
                loaded = load_model_overrides(self.path)
                self.assertEqual(loaded.allowed_subagent_families, ())
                self.assertEqual(loaded.escalate_below_pass_rate, float(rate))
                self.assertIs(type(loaded.escalate_below_pass_rate), float)
                self.assertEqual(loaded.min_bucket_samples, 1)

    def test_rejects_malformed_claude_shorthand_everywhere(self) -> None:
        malformed_models = (
            "sonnet-5.5",
            "opus-5.5",
            "haiku-4.5",
            "claude-sonnet-5.5",
            "claude-opus-5.5",
            "claude-haiku-4.5",
            "claude-3.5-sonnet",
            "SONNET-5.5",
            "sonnet-5-5",
            "opus-5-5",
            "haiku-4-5",
        )
        for bad in malformed_models:
            with self.subTest(section="tiers.claude", model=bad):
                self.write_toml(f'[tiers.claude]\nstandard = "{bad}"\n')
                with self.assertRaises(ValueError):
                    load_model_overrides(self.path)

            with self.subTest(section="aliases.claude", model=bad):
                self.write_toml(f'[aliases.claude]\nmain = "{bad}"\n')
                with self.assertRaises(ValueError):
                    load_model_overrides(self.path)

            with self.subTest(section="critics.adversarial", model=bad):
                self.write_toml(f'[critics.adversarial]\ncodex = ["claude", "{bad}"]\n')
                with self.assertRaises(ValueError):
                    load_model_overrides(self.path)

        # Dotted shorthand is also rejected even on custom harnesses.
        for bad in ("sonnet-5.5", "opus-5.5", "haiku-4.5", "claude-sonnet-5.5"):
            with self.subTest(section="tiers.custom_agent", model=bad):
                self.write_toml(f'[tiers.custom_agent]\nstandard = "{bad}"\n')
                with self.assertRaises(ValueError):
                    load_model_overrides(self.path)

    def test_rejects_empty_whitespace_and_wrong_prefix_models(self) -> None:
        bad_cases = [
            '[tiers.claude]\ncheap = ""\n',
            '[tiers.claude]\ncheap = "   "\n',
            '[tiers.claude]\ncheap = "claude-haiku 5-5"\n',
            '[tiers.claude]\ncheap = "claude-haiku\\t5-5"\n',
            '[tiers.claude]\ncheap = 123\n',
            '[tiers.claude]\nstandard = "gpt-6.1-sol"\n',
            '[tiers.codex]\nstandard = "claude-sonnet-5-5"\n',
            '[tiers.gemini]\nstandard = "gpt-6.1-sol"\n',
            '[tiers.agy]\nstandard = "claude-opus-5-5"\n',
        ]
        for content in bad_cases:
            with self.subTest(content=content.strip()):
                self.write_toml(content)
                with self.assertRaises(ValueError):
                    load_model_overrides(self.path)

    def test_rejects_unknown_sections_and_profile_or_effort_keys(self) -> None:
        bad_cases = [
            '[unknown]\nfoo = "bar"\n',
            'tiers = "not-a-table"\n',
            '[tiers."bad name"]\ncheap = "model-a"\n',
            '[tiers.claude]\nfast = "claude-haiku-5-5"\n',
            '[effort.claude]\ndefault = "medium"\n',
            '[effort.claude]\nultra = "high"\n',
            '[effort.claude]\ncheap = "extreme"\n',
            '[effort.claude]\ncheap = ""\n',
            '[effort.claude]\ncheap = 2\n',
            '[aliases.claude]\n"bad alias" = "claude-sonnet-5-5"\n',
            '[critics.unknown]\nclaude = ["codex"]\n',
            '[critics.preferred]\nclaude = "codex"\n',
            '[critics.preferred]\nclaude = [""]\n',
            '[critics.preferred]\nclaude = ["bad critic"]\n',
            '[critics.adversarial]\nclaude = ["codex"]\n',
            '[critics.adversarial]\nclaude = ["codex", "gpt-6.2-astra", "extra"]\n',
            '[critics.adversarial]\nclaude = { harness = "codex" }\n',
            '[critics.adversarial]\nclaude = { harness = "codex", model = "gpt-6.2-astra", extra = true }\n',
            '[critics.adversarial]\nclaude = "codex:gpt-6.2-astra"\n',
        ]
        for content in bad_cases:
            with self.subTest(content=content.strip()):
                self.write_toml(content)
                with self.assertRaises(ValueError):
                    load_model_overrides(self.path)

    def test_rejects_invalid_routing_settings(self) -> None:
        bad_cases = [
            '[routing]\nunknown_key = 1\n',
            '[routing]\nallowed_subagent_families = "anthropic"\n',
            '[routing]\nallowed_subagent_families = [""]\n',
            '[routing]\nallowed_subagent_families = ["   "]\n',
            '[routing]\nallowed_subagent_families = [123]\n',
            '[routing]\nescalate_below_pass_rate = -0.01\n',
            '[routing]\nescalate_below_pass_rate = 1.01\n',
            '[routing]\nescalate_below_pass_rate = nan\n',
            '[routing]\nescalate_below_pass_rate = inf\n',
            '[routing]\nescalate_below_pass_rate = -inf\n',
            '[routing]\nescalate_below_pass_rate = true\n',
            '[routing]\nescalate_below_pass_rate = "0.5"\n',
            '[routing]\nmin_bucket_samples = 0\n',
            '[routing]\nmin_bucket_samples = -3\n',
            '[routing]\nmin_bucket_samples = true\n',
            '[routing]\nmin_bucket_samples = 2.5\n',
            '[routing]\nmin_bucket_samples = "5"\n',
        ]
        for content in bad_cases:
            with self.subTest(content=content.strip()):
                self.write_toml(content)
                with self.assertRaises(ValueError):
                    load_model_overrides(self.path)


class ApplyModelOverridesTests(unittest.TestCase):
    def test_overrides_apply_cleanly_without_mutating_builtins(self) -> None:
        snapshot = deepcopy(BUILTIN_HARNESS_SPECS)
        overrides = ModelOverrides(
            tiers={
                "claude": {
                    "default": "claude-opus-5-5",
                    "cheap": "claude-haiku-4-5",
                    "frontier": "claude-opus-6-0",
                },
                "unregistered_harness": {"default": "local-model-1"},
            },
            effort={
                "claude": {"cheap": "medium"},
                "codex": {"standard": "high"},
            },
            aliases={
                "claude": {"fast": "claude-haiku-4-5", "sonnet": "claude-sonnet-6-0"},
            },
            preferred_critics={
                "claude": ("gemini", "codex"),
            },
            adversarial_critics={
                "claude": ("codex", "gpt-6.2-astra"),
            },
        )

        result = apply_model_overrides(BUILTIN_HARNESS_SPECS, overrides)

        # Built-in specs remain untouched.
        self.assertEqual(BUILTIN_HARNESS_SPECS, snapshot)
        self.assertNotIn("unregistered_harness", result)
        self.assertEqual(set(result.keys()), set(BUILTIN_HARNESS_SPECS.keys()))

        # Overridden claude fields.
        claude = result["claude"]
        self.assertEqual(claude.default_model, "claude-opus-5-5")
        self.assertEqual(claude.profile_models["cheap"], "claude-haiku-4-5")
        self.assertEqual(claude.profile_models["standard"], "claude-sonnet-5-5")
        self.assertEqual(claude.profile_models["frontier"], "claude-opus-6-0")
        self.assertEqual(claude.profile_effort["cheap"], "medium")
        self.assertEqual(claude.profile_effort["standard"], "medium")
        self.assertEqual(claude.profile_effort["frontier"], "high")
        self.assertEqual(claude.alias_models["fast"], "claude-haiku-4-5")
        self.assertEqual(claude.alias_models["sonnet"], "claude-sonnet-6-0")
        self.assertEqual(claude.alias_models["opus"], "claude-opus-5-5")
        self.assertEqual(claude.preferred_critics, ("gemini", "codex"))

        # Partially overridden codex fields.
        codex = result["codex"]
        self.assertEqual(codex.profile_effort["standard"], "high")
        self.assertEqual(codex.profile_effort["cheap"], "low")
        self.assertEqual(codex.default_model, BUILTIN_HARNESS_SPECS["codex"].default_model)

        # Untouched harness gets fresh independent nested dicts.
        gemini = result["gemini"]
        self.assertEqual(gemini, BUILTIN_HARNESS_SPECS["gemini"])
        self.assertIsNot(gemini.profile_models, BUILTIN_HARNESS_SPECS["gemini"].profile_models)
        self.assertIsNot(gemini.profile_effort, BUILTIN_HARNESS_SPECS["gemini"].profile_effort)
        self.assertIsNot(gemini.alias_models, BUILTIN_HARNESS_SPECS["gemini"].alias_models)

        # Mutating returned dicts does not mutate BUILTIN_HARNESS_SPECS.
        result["gemini"].profile_models["cheap"] = "gemini-99-test"  # type: ignore[index]
        self.assertEqual(BUILTIN_HARNESS_SPECS, snapshot)

    def test_overridden_specs_work_with_harness_resolvers(self) -> None:
        overrides = ModelOverrides(
            tiers={"claude": {"cheap": "claude-haiku-4-5", "frontier": "claude-opus-6-0"}},
            effort={"claude": {"cheap": "medium"}},
            aliases={"claude": {"fast": "claude-haiku-4-5"}},
        )
        overridden = apply_model_overrides(BUILTIN_HARNESS_SPECS, overrides)
        self.assertEqual(resolve_profile_model("claude", "cheap", custom=overridden), "claude-haiku-4-5")
        self.assertEqual(resolve_profile_model("claude", "frontier", custom=overridden), "claude-opus-6-0")
        self.assertEqual(resolve_profile_effort("claude", "cheap", custom=overridden), "medium")
        self.assertEqual(resolve_model_for_harness("claude", "fast", custom=overridden), "claude-haiku-4-5")

    def test_apply_rejects_invalid_programmatic_overrides(self) -> None:
        bad = ModelOverrides(tiers={"claude": {"cheap": "sonnet-5.5"}})
        with self.assertRaises(ValueError):
            apply_model_overrides(BUILTIN_HARNESS_SPECS, bad)

    def test_apply_works_with_custom_harness_specs(self) -> None:
        custom_spec = HarnessSpec(
            name="local_llm",
            family="local",
            executable="local-cli",
            default_model="local-small-v1",
            herdr_kind="local_llm",
            profile_models={"cheap": "local-small-v1", "standard": "local-med-v1"},
            profile_effort={"cheap": "low"},
            preferred_critics=("codex",),
        )
        specs = {**BUILTIN_HARNESS_SPECS, "local_llm": custom_spec}
        overrides = ModelOverrides(
            tiers={"local_llm": {"frontier": "local-xl-v2"}},
            effort={"local_llm": {"frontier": "high"}},
            preferred_critics={"local_llm": ("claude", "codex")},
        )
        result = apply_model_overrides(specs, overrides)
        self.assertEqual(result["local_llm"].profile_models["frontier"], "local-xl-v2")
        self.assertEqual(result["local_llm"].profile_models["cheap"], "local-small-v1")
        self.assertEqual(result["local_llm"].profile_effort["frontier"], "high")
        self.assertEqual(result["local_llm"].preferred_critics, ("claude", "codex"))


class RenderDefaultModelsTomlTests(unittest.TestCase):
    def test_render_builtin_specs_produces_valid_roundtrip_toml(self) -> None:
        rendered = render_default_models_toml(BUILTIN_HARNESS_SPECS)
        self.assertIn("# OCX model tier", rendered)
        self.assertIn("[tiers.claude]", rendered)
        self.assertIn("[effort.claude]", rendered)
        self.assertIn("[aliases.claude]", rendered)
        self.assertIn("[critics.preferred]", rendered)
        self.assertIn("[critics.adversarial]", rendered)
        self.assertIn("# [routing]", rendered)

        parsed_raw = tomllib.loads(rendered)
        self.assertIn("tiers", parsed_raw)
        self.assertIn("effort", parsed_raw)
        self.assertIn("aliases", parsed_raw)
        self.assertIn("critics", parsed_raw)

        with tempfile.TemporaryDirectory(prefix="ocx-models-render-") as tmpdir:
            toml_path = Path(tmpdir) / "models.toml"
            toml_path.write_text(rendered, encoding="utf-8")
            overrides = load_model_overrides(toml_path)

        reapplied = apply_model_overrides(BUILTIN_HARNESS_SPECS, overrides)
        self.assertEqual(reapplied, BUILTIN_HARNESS_SPECS)
        self.assertEqual(overrides.adversarial_critics["claude"], ("codex", "gpt-6.2-astra"))
        self.assertEqual(overrides.adversarial_critics["codex"], ("claude", "claude-opus-5-5"))
        self.assertIsNone(overrides.allowed_subagent_families)
        self.assertIsNone(overrides.escalate_below_pass_rate)
        self.assertIsNone(overrides.min_bucket_samples)

    def test_render_minimal_custom_spec_is_valid_toml(self) -> None:
        minimal = {
            "custom_agent": HarnessSpec(
                name="custom_agent",
                family="local",
                executable="custom-cli",
                default_model="model-v1",
                herdr_kind="custom_agent",
            )
        }
        rendered = render_default_models_toml(minimal)
        parsed = tomllib.loads(rendered)
        self.assertEqual(parsed["tiers"]["custom_agent"]["default"], "model-v1")


if __name__ == "__main__":
    unittest.main()
