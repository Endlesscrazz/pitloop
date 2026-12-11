"""v1.3 CLI wiring: profile presets/init --preset, harnesses listing, release version."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from ocx import cli
from ocx.profile_manager import validate_profile_dir

ROOT = Path(__file__).resolve().parents[1]

PROFILE_TOML = """[workspace]
root = "${HOME}/workspace"

[runtime]
default = "claude"

[hygiene]
enabled = true

[adoption]
manage_claude_md = false
manage_agents_md = false
manage_gemini_md = false
"""

CUSTOM_MANIFEST = """
[harness]
name = "mytool"
family = "community"
executable = "mytool"
default_model = "mytool-1"
aliases = ["mt"]
"""


class CliBase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "home").mkdir()
        env = patch.dict(os.environ, {
            "HOME": str(self.root / "home"),
            "OCX_DB_PATH": str(self.root / "ocx.db"),
            "OCX_STATE_PATH": str(self.root / "state.json"),
            "OCX_LOGS_DIR": str(self.root / "logs"),
            "OCX_CONFIG_PATH": str(self.root / "config.json"),
            "OCX_MODELS_PATH": str(self.root / "none.toml"),
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PITLOOP_HARNESS_DIR", None)
        os.environ.pop("PITLOOP_PROFILE", None)

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv), prog="pitloop")
        return code, out.getvalue(), err.getvalue()

    def run_json(self, *argv: str):
        code, out, err = self.run_cli(*argv)
        self.assertEqual(code, 0, err)
        return json.loads(out)


class ProfilePresetsCliTests(CliBase):
    def test_presets_json_lists_solo_team_fleet(self) -> None:
        payload = self.run_json("profile", "presets", "--json")
        self.assertEqual([p["name"] for p in payload], ["solo", "team", "fleet"])

    def test_presets_human_table(self) -> None:
        code, out, _ = self.run_cli("profile", "presets")
        self.assertEqual(code, 0)
        for name in ("solo", "team", "fleet"):
            self.assertIn(name, out)

    def test_init_with_preset_writes_starter_files_and_validates(self) -> None:
        profile = self.root / "profile"
        profile.mkdir()
        (profile / "profile.toml").write_text(PROFILE_TOML, encoding="utf-8")
        home = self.root / "target-home"
        home.mkdir()
        result = self.run_json(
            "profile", "init", str(profile), "--preset", "team", "--runtime", "tmux",
            "--home", str(home), "--apply", "--json",
        )
        self.assertTrue(result["applied"])
        self.assertTrue((profile / "topology.toml").is_file())
        self.assertTrue((profile / "worktree.toml").is_file())
        self.assertTrue((profile / "hooks" / "claude-rollover-hooks.json").is_file())
        self.assertIn('"tmux"', (profile / "topology.toml").read_text(encoding="utf-8"))
        self.assertTrue(validate_profile_dir(profile, home_dir=home)["valid"])

    def test_no_rollover_hooks_skips_hook_template(self) -> None:
        profile = self.root / "profile"
        profile.mkdir()
        (profile / "profile.toml").write_text(PROFILE_TOML, encoding="utf-8")
        home = self.root / "target-home"
        home.mkdir()
        self.run_json(
            "profile", "init", "--from", str(profile), "--preset", "solo",
            "--no-rollover-hooks", "--home", str(home), "--apply", "--json",
        )
        self.assertTrue((profile / "topology.toml").is_file())
        self.assertFalse((profile / "hooks" / "claude-rollover-hooks.json").exists())

    def test_conflicting_rollover_flags_fail(self) -> None:
        profile = self.root / "profile"
        profile.mkdir()
        (profile / "profile.toml").write_text(PROFILE_TOML, encoding="utf-8")
        code, _, err = self.run_cli(
            "profile", "init", str(profile), "--preset", "solo",
            "--rollover-hooks", "--no-rollover-hooks", "--home", str(self.root / "home"),
        )
        self.assertEqual(code, 1)
        self.assertIn("mutually exclusive", err)

    def test_runtime_without_preset_fails(self) -> None:
        profile = self.root / "profile"
        profile.mkdir()
        (profile / "profile.toml").write_text(PROFILE_TOML, encoding="utf-8")
        code, _, err = self.run_cli(
            "profile", "init", str(profile), "--runtime", "tmux", "--home", str(self.root / "home"),
        )
        self.assertEqual(code, 1)
        self.assertIn("preset", err)

    def test_init_without_source_dir_fails(self) -> None:
        code, _, err = self.run_cli("profile", "init", "--home", str(self.root / "home"))
        self.assertEqual(code, 1)
        self.assertIn("source directory", err)


class HarnessesCliTests(CliBase):
    def test_bundled_manifests_listed_beside_builtins(self) -> None:
        payload = self.run_json("harnesses", "--include-bundled", "--json")
        rows = {row["name"]: row for row in payload["harnesses"]}
        for name in ("claude", "codex", "agy", "gemini"):
            self.assertEqual(rows[name]["source"], "builtin")
        for name in ("aider", "opencode", "goose", "ollama"):
            self.assertEqual(rows[name]["source"], "manifest")
        self.assertEqual(list(rows), sorted(rows))
        for row in rows.values():
            self.assertEqual(
                set(row), {"name", "family", "executable", "default_model", "aliases", "source"}
            )

    def test_without_flags_lists_only_builtins(self) -> None:
        payload = self.run_json("harnesses", "--json")
        rows = {row["name"]: row["source"] for row in payload["harnesses"]}
        self.assertNotIn("aider", rows)
        self.assertEqual(set(rows.values()), {"builtin"})

    def test_manifest_dir_loads_custom_manifest(self) -> None:
        manifests = self.root / "manifests"
        manifests.mkdir()
        (manifests / "mytool.toml").write_text(CUSTOM_MANIFEST, encoding="utf-8")
        payload = self.run_json("harnesses", "--manifest-dir", str(manifests), "--json")
        rows = {row["name"]: row for row in payload["harnesses"]}
        self.assertEqual(rows["mytool"]["source"], "manifest")
        self.assertEqual(rows["mytool"]["family"], "community")
        self.assertEqual(rows["mytool"]["aliases"], ["mt"])
        self.assertNotIn("aider", rows)

    def test_human_table_lists_sources(self) -> None:
        code, out, _ = self.run_cli("harnesses", "--include-bundled")
        self.assertEqual(code, 0)
        self.assertIn("ollama", out)
        self.assertIn("builtin", out)
        self.assertIn("manifest", out)

    def test_models_include_bundled_manifests(self) -> None:
        plain = self.run_json("models", "--json")
        self.assertNotIn("aider", plain["harnesses"])
        bundled = self.run_json("models", "--include-bundled-manifests", "--json")
        for name in ("claude", "aider", "opencode", "goose", "ollama"):
            self.assertIn(name, bundled["harnesses"])


class VersionTests(unittest.TestCase):
    def test_versions_agree_at_or_after_1_3_0(self) -> None:
        import ocx
        import pitloop

        version = ocx.__version__
        self.assertGreaterEqual(tuple(int(part) for part in version.split(".")), (1, 3, 0))
        self.assertEqual(pitloop.__version__, version)
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertRegex(pyproject, re.compile(rf'^version = "{re.escape(version)}"$', re.M))
        plan = (ROOT / "PLAN.md").read_text(encoding="utf-8")
        self.assertIn(f"**Current Release:** `v{version}`", plan)
        self.assertIn("## Shipped (`v1.3.0`)", plan)


if __name__ == "__main__":
    unittest.main()
