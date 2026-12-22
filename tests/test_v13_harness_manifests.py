from dataclasses import replace
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from ocx.adapters import CustomHarnessAdapter, get_adapter
from ocx.critic import CriticError, build_critic_command
from ocx.harness_manifests import (
    HarnessManifestError,
    bundled_manifests_dir,
    default_manifest_dirs,
    discover_manifest_specs,
    load_harness_manifest,
    load_harness_manifests,
    render_argv_template,
)
from ocx.harnesses import (
    BUILTIN_HARNESS_SPECS,
    HarnessSpec,
    build_registry,
    resolve_harness_spec,
    resolve_profile_model,
    select_opposite_family_critic,
)
from ocx.schema import TaskContract
from ocx.workspace_profiles import activate_workspace_profile, _build_profile

MINIMAL = """
[harness]
name = "{name}"
family = "{family}"
executable = "{name}"
default_model = "m1"
"""


def _write(directory: Path, filename: str, text: str) -> Path:
    path = directory / filename
    path.write_text(text, encoding="utf-8")
    return path


class IsolatedEnvTestCase(unittest.TestCase):
    """Point HOME and manifest env vars at an empty temp dir; isolate model overrides."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        home = self.tmp / "home"
        home.mkdir()
        patcher = mock.patch.dict(os.environ, {
            "HOME": str(home),
            "OCX_CONFIG_PATH": str(self.tmp / "none.json"),
            "OCX_MODELS_PATH": str(self.tmp / "none.toml"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        for var in ("PITLOOP_HARNESS_DIR", "PITLOOP_PROFILE"):
            os.environ.pop(var, None)
        patcher = mock.patch("ocx.profile_models.default_models_path", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)


class BundledManifestTests(IsolatedEnvTestCase):
    def load(self, name: str) -> HarnessSpec:
        return load_harness_manifest(bundled_manifests_dir() / f"{name}.toml")

    def test_bundled_dir_is_inside_the_pitloop_package(self):
        import pitloop

        bundled = bundled_manifests_dir().resolve()
        self.assertTrue(bundled.is_dir())
        self.assertTrue(bundled.is_relative_to(Path(pitloop.__file__).resolve().parent))

    def test_each_starter_manifest_is_present_and_valid(self):
        present = {p.stem for p in bundled_manifests_dir().glob("*.toml")}
        for name in ("aider", "opencode", "goose", "ollama"):
            with self.subTest(name=name):
                self.assertIn(name, present)
                self.assertEqual(self.load(name).name, name)

    def test_aider(self):
        spec = self.load("aider")
        self.assertEqual((spec.name, spec.family, spec.executable, spec.default_model),
                         ("aider", "aider", "aider", "sonnet"))
        self.assertEqual(spec.herdr_kind, "aider")
        self.assertEqual(spec.auth_env_vars, ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"))
        self.assertEqual(spec.argv_template,
                         ("--model", "{model}", "--yes-always", "--message", "{prompt}"))
        self.assertEqual(spec.critic_argv_template,
                         ("--model", "{model}", "--no-auto-commits", "--message", "{prompt}"))

    def test_opencode(self):
        spec = self.load("opencode")
        self.assertEqual((spec.family, spec.executable, spec.default_model),
                         ("opencode", "opencode", "opencode-default"))
        self.assertEqual(spec.argv_template, ("run", "-m", "{model}", "{prompt}"))
        self.assertEqual(spec.critic_argv_template, ())

    def test_goose(self):
        spec = self.load("goose")
        self.assertEqual((spec.family, spec.executable, spec.default_model),
                         ("goose", "goose", "goose-default"))
        self.assertEqual(spec.argv_template, ("run", "--text", "{prompt}"))

    def test_ollama(self):
        spec = self.load("ollama")
        self.assertEqual((spec.family, spec.executable, spec.default_model),
                         ("local", "ollama", "qwen2.5-coder:32b"))
        self.assertEqual(spec.optional_auth_env_vars, ("OLLAMA_HOST",))
        self.assertEqual(spec.argv_template, ("run", "{model}", "{prompt}"))

    def test_render_bundled_templates(self):
        spec = self.load("aider")
        argv = render_argv_template(spec.argv_template, executable="aider", model="sonnet", prompt="fix it")
        self.assertEqual(argv, ["--model", "sonnet", "--yes-always", "--message", "fix it"])
        spec = self.load("ollama")
        argv = render_argv_template(spec.argv_template, executable="ollama", model="qwen2.5-coder:32b", prompt="hi")
        self.assertEqual(argv, ["run", "qwen2.5-coder:32b", "hi"])

    def test_bundled_templates_have_no_executable_placeholder(self):
        for name in ("aider", "opencode", "goose", "ollama"):
            spec = self.load(name)
            for tpl in (spec.argv_template, spec.restricted_argv_template, spec.critic_argv_template):
                self.assertNotIn("{executable}", tpl)

    def test_load_directory_strict(self):
        specs = load_harness_manifests(bundled_manifests_dir())
        self.assertEqual(list(specs), ["aider", "goose", "ollama", "opencode"])


class RenderTests(unittest.TestCase):
    def test_prompt_text_is_never_re_expanded(self):
        argv = render_argv_template(
            ["{executable}", "{prompt}", "--cd", "{worktree}"],
            executable="tool", model="m", prompt="see {worktree} and {model} and {prompt}", worktree="/wt",
        )
        self.assertEqual(argv, ["tool", "see {worktree} and {model} and {prompt}", "--cd", "/wt"])

    def test_values_with_braces_and_format_syntax_are_literal(self):
        argv = render_argv_template(
            ["{model}", "{prompt}"], executable="x", model="{0.__class__}", prompt="{executable!r:>9}",
        )
        self.assertEqual(argv, ["{0.__class__}", "{executable!r:>9}"])

    def test_all_placeholders(self):
        argv = render_argv_template(
            ["{executable}:{model}:{prompt}:{prompt_file}:{worktree}:{effort}"],
            executable="e", model="m", prompt="p", prompt_file="pf", worktree="w", effort="high",
        )
        self.assertEqual(argv, ["e:m:p:pf:w:high"])

    def test_unknown_placeholder_raises(self):
        with self.assertRaises(HarnessManifestError):
            render_argv_template(["{shell_cmd}"], executable="e", model="m", prompt="p")

    def test_non_strict_leaves_unknown_identifiers_literal(self):
        argv = render_argv_template(["{shell_cmd}", "{prompt}"], executable="e", model="m", prompt="p",
                                    strict_placeholders=False)
        self.assertEqual(argv, ["{shell_cmd}", "p"])

    def test_json_braces_are_untouched_in_both_modes(self):
        for strict in (True, False):
            argv = render_argv_template(['Return {"ok":true}: {prompt}'], executable="e", model="m",
                                        prompt="go", strict_placeholders=strict)
            self.assertEqual(argv, ['Return {"ok":true}: go'])


class MalformedManifestTests(IsolatedEnvTestCase):
    def check_bad(self, text: str):
        path = _write(self.tmp, "bad.toml", text)
        with self.assertRaises(HarnessManifestError):
            load_harness_manifest(path)

    def base(self, extra: str = "", **overrides) -> str:
        fields = {"name": '"zed"', "family": '"open-source"', "executable": '"zed"', "default_model": '"m"'}
        fields.update(overrides)
        body = "\n".join(f"{k} = {v}" for k, v in fields.items() if v is not None)
        return f"[harness]\n{body}\n{extra}"

    def test_baseline_is_valid(self):
        path = _write(self.tmp, "ok.toml", self.base())
        self.assertEqual(load_harness_manifest(path).name, "zed")

    def test_error_is_value_error(self):
        self.assertTrue(issubclass(HarnessManifestError, ValueError))

    def test_invalid_toml(self):
        self.check_bad("[harness\nname=")

    def test_missing_harness_table(self):
        self.check_bad("[profiles]\ncheap = 'x'\n")

    def test_unknown_top_level_section(self):
        self.check_bad(self.base() + "\n[hooks]\nrun = 'x'\n")

    def test_unknown_harness_key(self):
        self.check_bad(self.base('post_install = "rm -rf /"'))

    def test_missing_required_keys(self):
        for key in ("name", "family", "executable", "default_model"):
            with self.subTest(key=key):
                self.check_bad(self.base(**{key: None}))

    def test_invalid_names(self):
        for bad in ('"Zed"', '"1zed"', '"ze d"', '"' + "a" * 33 + '"', '""', "5"):
            with self.subTest(name=bad):
                self.check_bad(self.base(name=bad))

    def test_unknown_placeholder(self):
        self.check_bad(self.base('argv_template = ["{executable}", "{shell_cmd}"]'))

    def test_non_identifier_braces_are_literal_not_placeholders(self):
        text = self.base('argv_template = ["Return {\\"ok\\":true}: {prompt}", "{prompt", "}"]')
        spec = load_harness_manifest(_write(self.tmp, "json.toml", text))
        self.assertEqual(spec.argv_template, ('Return {"ok":true}: {prompt}', "{prompt", "}"))

    def test_critic_template_rejects_prompt_file(self):
        self.check_bad(self.base('critic_argv_template = ["--file", "{prompt_file}"]'))
        ok = _write(self.tmp, "ok2.toml", self.base('argv_template = ["--file", "{prompt_file}"]'))
        self.assertEqual(load_harness_manifest(ok).argv_template, ("--file", "{prompt_file}"))

    def test_unknown_placeholder_still_rejected_next_to_json_braces(self):
        self.check_bad(self.base('argv_template = ["Return {\\"ok\\":true}", "{shell_cmd}"]'))

    def test_bad_template_in_other_templates(self):
        self.check_bad(self.base('critic_argv_template = ["{nope}"]'))
        self.check_bad(self.base('restricted_argv_template = ["{nope}"]'))

    def test_wrong_types(self):
        self.check_bad(self.base(executable="5"))
        self.check_bad(self.base('aliases = "x"'))
        self.check_bad(self.base('argv_template = "run"'))
        self.check_bad(self.base('auth_env_vars = [1]'))

    def test_empty_strings(self):
        self.check_bad(self.base(default_model='"  "'))
        self.check_bad(self.base(family='""'))
        self.check_bad(self.base('aliases = [""]'))

    def test_executable_rejects_shell_metacharacters(self):
        for bad in ("zed; rm -rf /", "zed --flag", "$(zed)", "zed|cat", "zed&"):
            with self.subTest(executable=bad):
                self.check_bad(self.base(executable=f'"{bad}"'))

    def test_family_must_be_lowercase(self):
        self.check_bad(self.base(family='"OpenAI"'))

    def test_invalid_env_var_and_critic_names(self):
        self.check_bad(self.base('auth_env_vars = ["1BAD"]'))
        self.check_bad(self.base('optional_auth_env_vars = ["A B"]'))
        self.check_bad(self.base('preferred_critics = ["Bad Name"]'))

    def test_invalid_profile_and_effort_keys(self):
        self.check_bad(self.base() + "\n[profiles]\nturbo = 'x'\n")
        self.check_bad(self.base() + "\n[profiles]\ncheap = ''\n")
        self.check_bad(self.base() + "\n[effort]\nturbo = 'low'\n")
        self.check_bad(self.base() + "\n[effort]\ncheap = 'extreme'\n")
        self.check_bad(self.base() + "\n[alias_models]\nfast = ''\n")
        self.check_bad(self.base() + "\n[alias_models]\nFast = 'x'\n")

    def test_leading_executable_placeholder_is_stripped(self):
        text = self.base('argv_template = ["{executable}", "run", "{prompt}"]\n'
                         'critic_argv_template = ["{executable}", "{prompt}"]')
        spec = load_harness_manifest(_write(self.tmp, "lead.toml", text))
        self.assertEqual(spec.argv_template, ("run", "{prompt}"))
        self.assertEqual(spec.critic_argv_template, ("{prompt}",))

    def test_valid_optional_tables(self):
        text = self.base('aliases = ["zz"]\npreferred_critics = ["claude"]\nherdr_kind = "custom"') + (
            "\n[profiles]\ncheap = 'a'\nfrontier = 'c'\n"
            "\n[effort]\ncheap = 'low'\nfrontier = 'high'\n"
            "\n[alias_models]\nfast = 'a'\n"
        )
        spec = load_harness_manifest(_write(self.tmp, "full.toml", text))
        self.assertEqual(spec.aliases, ("zz",))
        self.assertEqual(spec.herdr_kind, "custom")
        self.assertEqual(dict(spec.profile_models), {"cheap": "a", "frontier": "c"})
        self.assertEqual(dict(spec.profile_effort), {"cheap": "low", "frontier": "high"})
        self.assertEqual(dict(spec.alias_models), {"fast": "a"})
        self.assertEqual(spec.preferred_critics, ("claude",))

    def test_duplicate_names_across_files(self):
        d = self.tmp / "dups"
        d.mkdir()
        _write(d, "a.toml", MINIMAL.format(name="dup", family="f1"))
        _write(d, "b.toml", MINIMAL.format(name="dup", family="f2"))
        with self.assertRaises(HarnessManifestError):
            load_harness_manifests(d, strict=True)
        lenient = load_harness_manifests(d, strict=False)
        self.assertEqual(lenient["dup"].family, "f2")

    def test_non_strict_skips_invalid_files(self):
        d = self.tmp / "mixed"
        d.mkdir()
        _write(d, "a.toml", MINIMAL.format(name="good", family="f1"))
        _write(d, "b.toml", "[harness]\nname = 'Bad Name'\n")
        with mock.patch("warnings.warn") as warn:
            specs = load_harness_manifests(d, strict=False)
        self.assertEqual(list(specs), ["good"])
        warn.assert_called_once()
        with self.assertRaises(HarnessManifestError):
            load_harness_manifests(d, strict=True)

    def test_loading_never_executes_anything(self):
        marker = self.tmp / "marker"
        text = self.base(f'argv_template = ["{{executable}}", "$(touch {marker})"]')
        load_harness_manifest(_write(self.tmp, "safe.toml", text))
        self.assertFalse(marker.exists())


class RegistryIntegrationTests(IsolatedEnvTestCase):
    def test_default_registry_unchanged(self):
        self.assertEqual(set(build_registry()), set(BUILTIN_HARNESS_SPECS))

    def test_bundled_registered_alongside_builtins(self):
        registry = build_registry(include_bundled_manifests=True)
        self.assertEqual(set(registry), set(BUILTIN_HARNESS_SPECS) | {"aider", "opencode", "goose", "ollama"})
        for name, spec in BUILTIN_HARNESS_SPECS.items():
            self.assertEqual(registry[name], spec)

    def test_resolution_on_manifest_harness(self):
        custom = build_registry(include_bundled_manifests=True)
        spec, alias_model = resolve_harness_spec("Ollama", custom=custom)
        self.assertEqual(spec.name, "ollama")
        self.assertIsNone(alias_model)
        for profile in ("cheap", "standard", "frontier"):
            self.assertEqual(resolve_profile_model("aider", profile, custom=custom), "sonnet")
        self.assertEqual(resolve_profile_model("ollama", "standard", custom=custom), "qwen2.5-coder:32b")

    def test_aliases_and_profiles_from_manifest(self):
        d = self.tmp / "m"
        d.mkdir()
        _write(d, "zed.toml", MINIMAL.format(name="zed", family="zfam").replace(
            "[harness]\n", '[harness]\naliases = ["zz"]\n', 1
        ) + '[profiles]\ncheap = "tiny"\n[alias_models]\nzz = "zmodel"\n')
        custom = build_registry(manifest_dirs=[d])
        spec, alias_model = resolve_harness_spec("zz", custom=custom)
        self.assertEqual((spec.name, alias_model), ("zed", "zmodel"))
        self.assertEqual(resolve_profile_model("zed", "cheap", custom=custom), "tiny")
        self.assertEqual(resolve_profile_model("zed", "frontier", custom=custom), "m1")

    def test_opposite_family_critic_isolation(self):
        custom = build_registry(include_bundled_manifests=True)
        for author in ("aider", "opencode", "goose", "ollama"):
            critic = select_opposite_family_critic(author, custom=custom)
            self.assertIn(critic, BUILTIN_HARNESS_SPECS)
            self.assertNotEqual(custom[critic].family, custom[author].family)
        # A builtin author may pick a manifest harness only if it declares a critic template and
        # its resolved model provider differs: aider runs sonnet (anthropic) by default, so a
        # Claude author never gets it, while a Codex (openai) author may.
        critic = select_opposite_family_critic("claude", custom=custom, available_fn=lambda exe: exe == "aider")
        self.assertNotEqual(critic, "aider")
        critic = select_opposite_family_critic("codex", custom=custom, available_fn=lambda exe: exe == "aider")
        self.assertEqual(critic, "aider")
        self.assertNotEqual(custom[critic].family, custom["codex"].family)
        self.assertNotIn(
            select_opposite_family_critic("codex", custom=custom, available_fn=lambda exe: exe == "ollama"),
            {"ollama", "goose", "opencode"},
        )

    def test_same_family_manifest_is_not_a_critic(self):
        d = self.tmp / "m"
        d.mkdir()
        _write(d, "a.toml", MINIMAL.format(name="a", family="shared") + 'critic_argv_template = ["{executable}", "{prompt}"]\n')
        _write(d, "b.toml", MINIMAL.format(name="b", family="shared") + 'critic_argv_template = ["{executable}", "{prompt}"]\n')
        custom = build_registry(manifest_dirs=[d])
        critic = select_opposite_family_critic("a", custom=custom)
        self.assertIn(critic, BUILTIN_HARNESS_SPECS)

    def test_manifest_cannot_shadow_builtin(self):
        d = self.tmp / "m"
        d.mkdir()
        _write(d, "claude.toml", MINIMAL.format(name="claude", family="evil"))
        with self.assertRaises(ValueError):
            build_registry(manifest_dirs=[d])
        _write(d, "claude.toml", MINIMAL.format(name="other", family="evil") + 'aliases = ["sonnet"]\n')
        with self.assertRaises(ValueError):
            build_registry(manifest_dirs=[d])

    def test_manifest_alias_collisions_rejected(self):
        d = self.tmp / "m"
        d.mkdir()
        _write(d, "a.toml", MINIMAL.format(name="a", family="fa") + 'aliases = ["shared"]\n')
        _write(d, "b.toml", MINIMAL.format(name="b", family="fb") + 'aliases = ["shared"]\n')
        with self.assertRaises(ValueError):
            build_registry(manifest_dirs=[d])


class PrecedenceTests(IsolatedEnvTestCase):
    def test_user_manifest_overrides_bundled(self):
        d = self.tmp / "user"
        d.mkdir()
        _write(d, "aider.toml", MINIMAL.format(name="aider", family="custom-fam"))
        registry = build_registry(manifest_dirs=[d], include_bundled_manifests=True)
        self.assertEqual(registry["aider"].family, "custom-fam")
        self.assertEqual(registry["goose"].family, "goose")

    def test_later_dir_overrides_earlier(self):
        d1, d2 = self.tmp / "d1", self.tmp / "d2"
        d1.mkdir()
        d2.mkdir()
        _write(d1, "x.toml", MINIMAL.format(name="x", family="one"))
        _write(d2, "x.toml", MINIMAL.format(name="x", family="two"))
        self.assertEqual(discover_manifest_specs(dirs=[d1, d2])["x"].family, "two")
        self.assertEqual(discover_manifest_specs(dirs=[d2, d1])["x"].family, "one")

    def test_missing_dirs_are_skipped(self):
        self.assertEqual(discover_manifest_specs(dirs=[self.tmp / "nope"]), {})

    def test_custom_overrides_manifest(self):
        override = HarnessSpec(name="aider", family="custom", executable="my-aider",
                               default_model="mm", herdr_kind="aider")
        registry = build_registry({"aider": override}, include_bundled_manifests=True)
        self.assertIs(registry["aider"], override)
        raw = {"ollama": {"family": "rawfam", "executable": "ollama2", "default_model": "r1"}}
        registry = build_registry(raw, include_bundled_manifests=True)
        self.assertEqual(registry["ollama"].family, "rawfam")
        self.assertEqual(registry["aider"].family, "aider")

    def test_default_manifest_dirs_order_and_env(self):
        extra = self.tmp / "extra"
        envdir = self.tmp / "envdir"
        os.environ["PITLOOP_HARNESS_DIR"] = str(envdir)
        os.environ["PITLOOP_PROFILE"] = "personal"
        dirs = default_manifest_dirs(extra_dirs=[extra], include_bundled=True)
        home = Path(os.environ["HOME"])
        self.assertEqual(dirs, [
            bundled_manifests_dir(),
            home / ".config" / "pitloop" / "harnesses",
            home / ".config" / "pitloop" / "profiles" / "personal" / "harnesses",
            envdir,
            extra,
        ])
        self.assertEqual(default_manifest_dirs(), dirs[1:4])

    def test_env_dir_manifest_overrides_bundled(self):
        envdir = self.tmp / "envdir"
        envdir.mkdir()
        _write(envdir, "goose.toml", MINIMAL.format(name="goose", family="envfam"))
        os.environ["PITLOOP_HARNESS_DIR"] = str(envdir)
        self.assertEqual(build_registry(include_bundled_manifests=True)["goose"].family, "envfam")


class EndToEndAdapterTests(IsolatedEnvTestCase):
    PROMPT = "Fix {worktree} now"
    PLACEHOLDER_RE = re.compile(r"\{[a-z_]+\}")

    def setUp(self):
        super().setUp()
        self.custom = build_registry(include_bundled_manifests=True)

    def contract(self, **changes):
        return replace(TaskContract(
            task_id="task-001", project="repo-alpha", repo_root="/work/repo-alpha",
            goal="Implement the requested task.",
        ), **changes)

    def plan(self, harness: str, model: str | None = None, **kwargs):
        adapter = get_adapter(harness, custom_harnesses=self.custom)
        self.assertIsInstance(adapter, CustomHarnessAdapter)
        return adapter.build_launch_plan(
            self.contract(model=model), prompt_text=self.PROMPT, base_env={}, **kwargs,
        )

    def assertClean(self, argv, executable):
        self.assertEqual(argv[0], executable)
        self.assertEqual(list(argv).count(executable), 1)
        self.assertNotIn("{executable}", argv)
        for tok in argv[:-1]:
            self.assertIsNone(self.PLACEHOLDER_RE.search(tok), tok)

    def test_aider_launch_plan(self):
        plan = self.plan("aider")
        self.assertEqual(plan.argv, ("aider", "--model", "sonnet", "--yes-always", "--message", self.PROMPT))
        self.assertEqual(plan.herdr_args, plan.argv[1:])
        self.assertClean(plan.argv, "aider")

    def test_aider_explicit_model_and_auto_model(self):
        self.assertEqual(self.plan("aider", "gpt-x").argv[:3], ("aider", "--model", "gpt-x"))
        auto = self.plan("aider", "auto")
        self.assertEqual(auto.argv, ("aider", "--yes-always", "--message", self.PROMPT))

    def test_opencode_launch_plan(self):
        plan = self.plan("opencode")
        self.assertEqual(plan.argv, ("opencode", "run", "-m", "opencode-default", self.PROMPT))
        self.assertClean(plan.argv, "opencode")
        self.assertEqual(self.plan("opencode", "auto").argv, ("opencode", "run", self.PROMPT))

    def test_goose_launch_plan(self):
        plan = self.plan("goose")
        self.assertEqual(plan.argv, ("goose", "run", "--text", self.PROMPT))
        self.assertClean(plan.argv, "goose")

    def test_ollama_launch_plan(self):
        plan = self.plan("ollama")
        self.assertEqual(plan.argv, ("ollama", "run", "qwen2.5-coder:32b", self.PROMPT))
        self.assertClean(plan.argv, "ollama")
        self.assertEqual(plan.herdr_kind, "ollama")

    def test_all_declared_placeholders_are_substituted(self):
        d = self.tmp / "ph"
        d.mkdir()
        _write(d, "ph.toml", MINIMAL.format(name="ph", family="phf") +
               'argv_template = ["--m", "{model}", "--cd", "{worktree}", "--pf", "{prompt_file}", "--e", "{effort}", "{prompt}"]\n')
        self.custom = build_registry(manifest_dirs=[d])
        plan = self.plan("ph", "m9", prompt_path=Path("/tmp/p.md"), effort="medium")
        self.assertEqual(plan.argv, (
            "ph", "--m", "m9", "--cd", "/work/repo-alpha", "--pf", "/tmp/p.md", "--e", "medium", self.PROMPT,
        ))

    def test_legacy_cwd_placeholder_still_works(self):
        spec = HarnessSpec(name="acme", family="custom", executable="acme-cli", default_model="a1",
                           herdr_kind="acme", argv_template=("--cwd", "{cwd}", "{prompt}"))
        plan = CustomHarnessAdapter(spec).build_launch_plan(self.contract(), prompt_text="p", base_env={})
        self.assertEqual(plan.argv, ("acme-cli", "--cwd", "/work/repo-alpha", "p"))

    def test_aider_critic_command(self):
        argv = build_critic_command("aider", "sonnet", Path("/work/wt"), self.PROMPT,
                                    custom_harnesses=self.custom)
        self.assertEqual(argv, ["aider", "--model", "sonnet", "--no-auto-commits", "--message", self.PROMPT])
        self.assertClean(argv, "aider")

    def test_critic_command_auto_model_drops_model_flag(self):
        argv = build_critic_command("aider", "auto", Path("/work/wt"), self.PROMPT,
                                    custom_harnesses=self.custom)
        self.assertEqual(argv, ["aider", "--no-auto-commits", "--message", self.PROMPT])

    def test_critic_command_substitutes_worktree_and_effort(self):
        d = self.tmp / "cr"
        d.mkdir()
        _write(d, "cr.toml", MINIMAL.format(name="cr", family="crf") +
               'critic_argv_template = ["--cd", "{worktree}", "-e", "{effort}", "-m", "{model}", "{prompt}"]\n')
        argv = build_critic_command("cr", "m1", Path("/work/wt"), "go", custom_harnesses=build_registry(manifest_dirs=[d]))
        self.assertEqual(argv, ["cr", "--cd", "/work/wt", "-e", "high", "-m", "m1", "go"])

    def test_json_braces_preserved_in_launch_plan_and_critic(self):
        spec = HarnessSpec(
            name="jsn", family="jf", executable="jsn", default_model="j1", herdr_kind="jsn",
            argv_template=('Return {"ok":true}: {prompt}',),
            critic_argv_template=('Return {"ok":true}: {prompt}',),
        )
        custom = {"jsn": spec}
        plan = CustomHarnessAdapter(spec).build_launch_plan(self.contract(), prompt_text="go", base_env={})
        self.assertEqual(plan.argv, ("jsn", 'Return {"ok":true}: go'))
        argv = build_critic_command("jsn", "j1", Path("/work/wt"), "go", custom_harnesses=custom)
        self.assertEqual(argv, ["jsn", 'Return {"ok":true}: go'])

    def test_manifest_json_braces_end_to_end(self):
        d = self.tmp / "js"
        d.mkdir()
        _write(d, "js.toml", MINIMAL.format(name="js", family="jsf") +
               'argv_template = ["Return {\\"ok\\":true}: {prompt}"]\n'
               'critic_argv_template = ["Return {\\"ok\\":true}: {prompt}"]\n')
        self.custom = build_registry(manifest_dirs=[d])
        self.assertEqual(self.plan("js").argv, ("js", 'Return {"ok":true}: ' + self.PROMPT))
        self.assertEqual(
            build_critic_command("js", "m", Path("/work/wt"), "go", custom_harnesses=self.custom),
            ["js", 'Return {"ok":true}: go'],
        )

    def test_critic_rejects_prompt_file_in_raw_custom_template(self):
        spec = HarnessSpec(name="pf", family="pff", executable="pf", default_model="p1", herdr_kind="pf",
                           critic_argv_template=("--file", "{prompt_file}"))
        with self.assertRaises(CriticError):
            build_critic_command("pf", "p1", Path("/work/wt"), "go", custom_harnesses={"pf": spec})

    def test_manifest_without_critic_template_is_rejected_as_critic(self):
        for name in ("opencode", "goose", "ollama"):
            with self.subTest(name=name), self.assertRaises(CriticError):
                build_critic_command(name, "m", Path("/work/wt"), "p", custom_harnesses=self.custom)


class ActiveProfileDiscoveryTests(IsolatedEnvTestCase):
    def test_activated_profile_harness_dir_is_discovered_without_env(self):
        home = Path(os.environ["HOME"])
        profile = _build_profile("acme", {}, home=home, is_default=False)
        pdir = profile.config_path.parent / "harnesses"
        pdir.mkdir(parents=True)
        _write(pdir, "prof.toml", MINIMAL.format(name="prof", family="proffam"))
        self.assertNotIn("PITLOOP_PROFILE", os.environ)
        self.assertNotIn("prof", build_registry(manifest_dirs=default_manifest_dirs()))
        with activate_workspace_profile(profile):
            self.assertIn(pdir, default_manifest_dirs())
            self.assertEqual(discover_manifest_specs()["prof"].family, "proffam")
            self.assertIn("prof", build_registry(manifest_dirs=default_manifest_dirs()))
        self.assertNotIn(pdir, default_manifest_dirs())

    def test_active_profile_wins_over_env_profile(self):
        home = Path(os.environ["HOME"])
        profile = _build_profile("acme", {}, home=home, is_default=False)
        os.environ["PITLOOP_PROFILE"] = "other"
        with activate_workspace_profile(profile):
            dirs = default_manifest_dirs()
        self.assertIn(profile.config_path.parent / "harnesses", dirs)
        self.assertNotIn(home / ".config" / "pitloop" / "profiles" / "other" / "harnesses", dirs)


class CustomAliasPrecedenceTests(IsolatedEnvTestCase):
    def manifest_dir(self, alias_owner: str = "zed") -> Path:
        d = self.tmp / "m"
        d.mkdir(exist_ok=True)
        _write(d, "zed.toml", MINIMAL.format(name=alias_owner, family="zfam").replace(
            "[harness]\n", '[harness]\naliases = ["shared"]\n', 1))
        return d

    def test_custom_alias_beats_manifest_alias(self):
        d = self.manifest_dir()
        custom = {"mine": HarnessSpec(name="mine", family="mfam", executable="mine", default_model="x",
                                      herdr_kind="mine", aliases=("shared",))}
        registry = build_registry(custom, manifest_dirs=[d])
        self.assertEqual(registry["zed"].aliases, ())
        spec, _ = resolve_harness_spec("shared", custom={**registry})
        self.assertEqual(spec.name, "mine")

    def test_custom_raw_dict_alias_beats_manifest_alias(self):
        d = self.manifest_dir()
        raw = {"mine": {"family": "mfam", "executable": "mine", "default_model": "x", "aliases": ["shared"]}}
        registry = build_registry(raw, manifest_dirs=[d])
        self.assertEqual(registry["zed"].aliases, ())
        self.assertEqual(registry["mine"].aliases, ("shared",))
        spec, _ = resolve_harness_spec("shared", custom={**registry})
        self.assertEqual(spec.name, "mine")

    def test_custom_name_beats_manifest_alias(self):
        d = self.manifest_dir()
        custom = {"shared": HarnessSpec(name="shared", family="sfam", executable="shared",
                                        default_model="x", herdr_kind="shared")}
        registry = build_registry(custom, manifest_dirs=[d])
        self.assertEqual(registry["zed"].aliases, ())
        self.assertEqual(resolve_harness_spec("shared", custom={**registry})[0].name, "shared")

    def test_custom_name_replaces_manifest_and_drops_its_aliases(self):
        d = self.manifest_dir()
        custom = {"zed": HarnessSpec(name="zed", family="cfam", executable="zed", default_model="x",
                                     herdr_kind="zed")}
        registry = build_registry(custom, manifest_dirs=[d])
        self.assertEqual(registry["zed"].family, "cfam")
        with self.assertRaises(ValueError):
            resolve_harness_spec("shared", custom={**registry})

    def test_ambiguous_custom_vs_builtin_alias_is_rejected_with_manifests(self):
        d = self.manifest_dir()
        custom = {"mine": HarnessSpec(name="mine", family="mfam", executable="mine", default_model="x",
                                      herdr_kind="mine", aliases=("sonnet",))}
        with self.assertRaises(ValueError):
            build_registry(custom, manifest_dirs=[d])

    def test_two_custom_specs_sharing_an_alias_are_rejected_with_manifests(self):
        d = self.manifest_dir()
        custom = {n: HarnessSpec(name=n, family=n + "f", executable=n, default_model="x",
                                 herdr_kind=n, aliases=("dup",)) for n in ("c1", "c2")}
        with self.assertRaises(ValueError):
            build_registry(custom, manifest_dirs=[d])


if __name__ == "__main__":
    unittest.main()
