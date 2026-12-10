import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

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

    def test_bundled_dir_has_four_manifests(self):
        names = sorted(p.stem for p in bundled_manifests_dir().glob("*.toml"))
        self.assertEqual(names, ["aider", "goose", "ollama", "opencode"])

    def test_aider(self):
        spec = self.load("aider")
        self.assertEqual((spec.name, spec.family, spec.executable, spec.default_model),
                         ("aider", "aider", "aider", "sonnet"))
        self.assertEqual(spec.herdr_kind, "aider")
        self.assertEqual(spec.auth_env_vars, ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"))
        self.assertEqual(spec.argv_template,
                         ("{executable}", "--model", "{model}", "--yes-always", "--message", "{prompt}"))
        self.assertEqual(spec.critic_argv_template,
                         ("{executable}", "--model", "{model}", "--no-auto-commits", "--message", "{prompt}"))

    def test_opencode(self):
        spec = self.load("opencode")
        self.assertEqual((spec.family, spec.executable, spec.default_model),
                         ("opencode", "opencode", "opencode-default"))
        self.assertEqual(spec.argv_template, ("{executable}", "run", "-m", "{model}", "{prompt}"))
        self.assertEqual(spec.critic_argv_template, ())

    def test_goose(self):
        spec = self.load("goose")
        self.assertEqual((spec.family, spec.executable, spec.default_model),
                         ("goose", "goose", "goose-default"))
        self.assertEqual(spec.argv_template, ("{executable}", "run", "--text", "{prompt}"))

    def test_ollama(self):
        spec = self.load("ollama")
        self.assertEqual((spec.family, spec.executable, spec.default_model),
                         ("local", "ollama", "qwen2.5-coder:32b"))
        self.assertEqual(spec.optional_auth_env_vars, ("OLLAMA_HOST",))
        self.assertEqual(spec.argv_template, ("{executable}", "run", "{model}", "{prompt}"))

    def test_render_bundled_templates(self):
        spec = self.load("aider")
        argv = render_argv_template(spec.argv_template, executable="aider", model="sonnet", prompt="fix it")
        self.assertEqual(argv, ["aider", "--model", "sonnet", "--yes-always", "--message", "fix it"])
        spec = self.load("ollama")
        argv = render_argv_template(spec.argv_template, executable="ollama", model="qwen2.5-coder:32b", prompt="hi")
        self.assertEqual(argv, ["ollama", "run", "qwen2.5-coder:32b", "hi"])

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

    def test_unbalanced_brace(self):
        self.check_bad(self.base('argv_template = ["{executable}", "{prompt"]'))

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
        # A builtin author may pick a manifest harness only if it declares a critic template.
        critic = select_opposite_family_critic("claude", custom=custom, available_fn=lambda exe: exe == "aider")
        self.assertEqual(critic, "aider")
        self.assertNotEqual(custom[critic].family, custom["claude"].family)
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


if __name__ == "__main__":
    unittest.main()
