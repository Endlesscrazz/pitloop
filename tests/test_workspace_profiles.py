"""Workspace profiles: directory-selected, isolated config/models/override/database per tree."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from ocx import cli, mcp_server, schema
from ocx.active_override import (
    build_override_from_args,
    default_override_path,
    load_active_override,
    save_active_override,
)
from ocx.adapters import build_worker_env
from ocx.backends import ExecutorPoolBackend
from ocx.config import default_config_path, load_config
from ocx.contracts import TaskContract
from ocx.profile_models import default_models_path
from ocx.schema import LaunchPlan, default_db_path, default_diagnostics_path, default_state_path
from ocx.universal_hook import handle_universal_hook
from ocx.workspace_profiles import (
    activate_workspace_profile,
    add_workspace_profile,
    default_profiles_registry_path,
    get_active_workspace_profile,
    load_workspace_profiles,
    remove_workspace_profile,
    resolve_workspace_profile,
)
from tests.test_critic import response_payload
from tests.test_mcp_server import GIT_ENV, rpc, tool_call
from tests.test_phase3_cli import _git, _make_repo

APPROVE = json.dumps(response_payload())
_CLEARED = (
    "OCX_DB_PATH", "OCX_STATE_PATH", "OCX_CONFIG_PATH", "OCX_MODELS_PATH", "OCX_ACTIVE_OVERRIDE_PATH",
    "OCX_DIAGNOSTICS_PATH", "PITLOOP_PROFILE", "HERDR_PANE_ID", "HERDR_SESSION",
    "OCX_PLANNER_PANE", "OCX_PLANNER_SESSION",
)


class ProfileCase(unittest.TestCase):
    """Two temp trees, a temp HOME, and a temp registry; nothing touches the real machine."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="wp-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.tree_a = self.root / "tree-a"
        self.tree_b = self.root / "tree-b"
        self.tree_a.mkdir()
        self.tree_b.mkdir()
        self.registry = self.root / "profiles.toml"
        env = mock.patch.dict(os.environ, {
            **GIT_ENV,
            "HOME": str(self.home),
            "PITLOOP_PROFILES_PATH": str(self.registry),
            "OCX_DISABLE_PLANNER_NOTIFY": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        for name in _CLEARED:
            os.environ.pop(name, None)

    def add(self, name: str, tree: Path, **kwargs):
        return add_workspace_profile(name, match_paths=[str(tree)], **kwargs)

    def profile(self, name: str):
        return load_workspace_profiles()[1][name]

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def cli_json(self, *argv: str) -> dict | list:
        code, out, err = self.run_cli(list(argv))
        self.assertEqual(code, 0, err)
        return json.loads(out)


class ResolutionTests(ProfileCase):
    def test_registry_path_honors_env_then_home(self) -> None:
        self.assertEqual(default_profiles_registry_path(), self.registry)
        os.environ.pop("PITLOOP_PROFILES_PATH")
        self.assertEqual(default_profiles_registry_path(), self.home / ".config" / "pitloop" / "profiles.toml")

    def test_legacy_mode_when_registry_is_absent(self) -> None:
        self.assertEqual(load_workspace_profiles(), (None, {}))
        self.assertIsNone(resolve_workspace_profile(target_path=self.tree_a))
        self.assertIsNone(get_active_workspace_profile())
        self.assertEqual(default_db_path(), schema.DEFAULT_DATA_DIR / "ocx.db")
        self.assertEqual(default_state_path(), schema.DEFAULT_DATA_DIR / "state.json")
        self.assertEqual(default_diagnostics_path(), schema.DEFAULT_DATA_DIR / "diagnostics.jsonl")
        self.assertEqual(default_config_path(), self.home / ".config" / "ocx" / "config.json")
        self.assertEqual(default_models_path(), self.home / ".config" / "ocx" / "models.toml")
        self.assertEqual(default_override_path(), self.home / ".cache" / "ocx" / "active-override.json")

    def test_requested_profile_fails_closed_without_registry(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unknown workspace profile: 'alpha'"):
            resolve_workspace_profile(explicit="alpha")
        with self.assertRaisesRegex(ValueError, "Unknown workspace profile: 'beta'"):
            resolve_workspace_profile(env={"PITLOOP_PROFILE": "beta"})

    def test_two_profiles_match_their_own_trees(self) -> None:
        self.add("alpha", self.tree_a)
        self.add("beta", self.tree_b)
        (self.tree_a / "deep" / "er").mkdir(parents=True)
        self.assertEqual(resolve_workspace_profile(target_path=self.tree_a).name, "alpha")
        self.assertEqual(resolve_workspace_profile(target_path=self.tree_a / "deep" / "er").name, "alpha")
        self.assertEqual(resolve_workspace_profile(target_path=self.tree_b).name, "beta")
        self.assertIsNone(resolve_workspace_profile(target_path=self.root))

    def test_longest_prefix_wins_and_ties_break_by_name(self) -> None:
        nested = self.tree_a / "nested"
        nested.mkdir()
        self.registry.write_text(
            f'[profiles.alpha]\nmatch_paths = ["{self.tree_a}"]\n'
            f'[profiles.beta]\nmatch_paths = ["{nested}"]\n'
            f'[profiles.zeta]\nmatch_paths = ["{self.tree_b}"]\n'
            f'[profiles.eta]\nmatch_paths = ["{self.tree_b}"]\n',
            encoding="utf-8",
        )
        self.assertEqual(resolve_workspace_profile(target_path=nested).name, "beta")
        self.assertEqual(resolve_workspace_profile(target_path=self.tree_a).name, "alpha")
        self.assertEqual(resolve_workspace_profile(target_path=self.tree_b).name, "eta")

    def test_sibling_directory_with_shared_prefix_does_not_match(self) -> None:
        self.add("alpha", self.tree_a)
        sibling = self.root / "tree-a-other"
        sibling.mkdir()
        self.assertIsNone(resolve_workspace_profile(target_path=sibling))

    def test_explicit_beats_env_beats_path_match(self) -> None:
        self.add("alpha", self.tree_a)
        self.add("beta", self.tree_b)
        env = {"PITLOOP_PROFILE": "beta"}
        self.assertEqual(resolve_workspace_profile(target_path=self.tree_a, env=env).name, "beta")
        self.assertEqual(resolve_workspace_profile(explicit="alpha", target_path=self.tree_b, env=env).name, "alpha")
        self.assertEqual(resolve_workspace_profile(target_path=self.tree_a, env={}).name, "alpha")

    def test_unknown_explicit_or_env_profile_fails_closed(self) -> None:
        self.add("alpha", self.tree_a)
        with self.assertRaisesRegex(ValueError, "Unknown workspace profile: 'nope'"):
            resolve_workspace_profile(explicit="nope", target_path=self.tree_a)
        with self.assertRaisesRegex(ValueError, "Unknown workspace profile: 'nope'"):
            resolve_workspace_profile(target_path=self.tree_a, env={"PITLOOP_PROFILE": "nope"})
        code, _, err = self.run_cli(["-P", "nope", "list"])
        self.assertEqual(code, 1)
        self.assertIn("Unknown workspace profile", err)

    def test_default_profile_is_the_fallback(self) -> None:
        self.add("alpha", self.tree_a)
        self.add("beta", self.tree_b, is_default=True)
        self.assertEqual(resolve_workspace_profile(target_path=self.root).name, "beta")
        self.assertTrue(resolve_workspace_profile(target_path=self.root).is_default)
        self.assertEqual(resolve_workspace_profile(target_path=self.tree_a).name, "alpha")

    def test_registry_validation(self) -> None:
        for bad in ('[profiles."Bad Name"]\nmatch_paths = []\n',
                    '[profiles.alpha]\nmatch_paths = "x"\n',
                    '[profiles.alpha]\nbogus = 1\n',
                    'default_profile = "ghost"\n',
                    'surprise = 1\n'):
            with self.subTest(bad=bad):
                self.registry.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_workspace_profiles()
        for name in ("", "UPPER", "-lead", "a" * 33, "has space", "../x"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                add_workspace_profile(name, match_paths=[str(self.tree_a)])


class PathGetterTests(ProfileCase):
    def test_active_profile_redirects_every_getter(self) -> None:
        self.add("alpha", self.tree_a)
        profile = self.profile("alpha")
        config_dir = self.home / ".config" / "pitloop" / "profiles" / "alpha"
        data_dir = self.home / ".local" / "share" / "pitloop" / "profiles" / "alpha"
        self.assertEqual(profile.config_path, config_dir / "config.json")
        self.assertEqual(profile.models_path, config_dir / "models.toml")
        self.assertEqual(profile.db_path, data_dir / "pitloop.db")
        self.assertEqual(profile.state_path, data_dir / "state.json")
        self.assertEqual(profile.diagnostics_path, data_dir / "diagnostics.jsonl")
        self.assertEqual(profile.override_path, self.home / ".cache" / "pitloop" / "profiles" / "alpha" / "active-override.json")
        with activate_workspace_profile(profile):
            self.assertIs(get_active_workspace_profile(), profile)
            self.assertEqual(default_db_path(), profile.db_path)
            self.assertEqual(default_state_path(), profile.state_path)
            self.assertEqual(default_diagnostics_path(), profile.diagnostics_path)
            self.assertEqual(default_config_path(), profile.config_path)
            self.assertEqual(default_models_path(), profile.models_path)
            self.assertEqual(default_override_path(), profile.override_path)
        self.assertIsNone(get_active_workspace_profile())
        self.assertEqual(default_db_path(), schema.DEFAULT_DATA_DIR / "ocx.db")

    def test_explicit_env_paths_always_win(self) -> None:
        self.add("alpha", self.tree_a)
        overrides = {
            "OCX_DB_PATH": default_db_path, "OCX_STATE_PATH": default_state_path,
            "OCX_DIAGNOSTICS_PATH": default_diagnostics_path, "OCX_CONFIG_PATH": default_config_path,
            "OCX_MODELS_PATH": default_models_path, "OCX_ACTIVE_OVERRIDE_PATH": default_override_path,
        }
        with activate_workspace_profile(self.profile("alpha")):
            for variable, getter in overrides.items():
                with self.subTest(variable=variable), mock.patch.dict(os.environ, {variable: str(self.root / variable)}):
                    self.assertEqual(getter(), self.root / variable)

    def test_individual_paths_can_be_overridden_in_the_registry(self) -> None:
        custom_db = self.root / "elsewhere" / "custom.db"
        self.add("alpha", self.tree_a, custom_paths={"db_path": custom_db})
        profile = self.profile("alpha")
        self.assertEqual(profile.db_path, custom_db)
        self.assertEqual(profile.state_path.name, "state.json")
        self.assertEqual(profile.to_dict()["db_path"], str(custom_db))
        json.dumps(profile.to_dict())

    def test_context_activation_is_restored_after_errors(self) -> None:
        self.add("alpha", self.tree_a)
        with self.assertRaises(RuntimeError), activate_workspace_profile(self.profile("alpha")):
            raise RuntimeError("boom")
        self.assertIsNone(get_active_workspace_profile())


class RegistryWriterTests(ProfileCase):
    def test_add_creates_files_registry_and_undo(self) -> None:
        result = self.add("alpha", self.tree_a, is_default=True)
        profile = self.profile("alpha")
        self.assertEqual(result["undo_command"], "pitloop profile remove alpha")
        self.assertEqual(result["profiles_path"], str(self.registry))
        self.assertEqual(sorted(result["created_files"]), sorted([str(profile.config_path), str(profile.models_path)]))
        self.assertTrue(profile.config_path.is_file() and profile.models_path.is_file())
        self.assertEqual(load_workspace_profiles()[0], "alpha")
        self.assertEqual(load_config(profile.config_path).review.max_rounds_by_tier, {1: 1, 2: 2, 3: 3})

    def test_add_never_overwrites_existing_files_and_backs_up_registry(self) -> None:
        first = self.add("alpha", self.tree_a)
        self.assertIsNone(first["backup_path"])
        profile = self.profile("alpha")
        profile.config_path.write_text('{"ui": {"max_card_rows": 7}}', encoding="utf-8")
        second = self.add("beta", self.tree_b)
        self.assertIsNotNone(second["backup_path"])
        self.assertTrue(Path(second["backup_path"]).is_file())
        self.assertTrue(second["backup_path"].endswith(".bak"))
        self.assertEqual(load_config(profile.config_path).max_card_rows, 7)
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.add("alpha", self.tree_a)

    def test_add_writes_policy_overrides_and_rejects_invalid_ones(self) -> None:
        self.add("beta", self.tree_b, config_overrides={
            "review": {"enforce_opposite_vendor": True, "max_rounds_by_tier": {"1": 0, "2": 1, "3": 2}},
            "hooks": {"enabled": False},
            "mcp": {"enabled": False, "require_allowed_paths": True},
        })
        cfg = load_config(self.profile("beta").config_path)
        self.assertTrue(cfg.review.enforce_opposite_vendor)
        self.assertEqual(cfg.review.max_rounds_by_tier, {1: 0, 2: 1, 3: 2})
        self.assertFalse(cfg.hooks.enabled)
        self.assertFalse(cfg.mcp.enabled)
        self.assertTrue(cfg.mcp.require_allowed_paths)
        before = self.registry.read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            self.add("gamma", self.tree_a, config_overrides={"mcp": {"enabled": "no"}})
        self.assertEqual(self.registry.read_text(encoding="utf-8"), before)

    def test_remove_is_non_destructive_by_default(self) -> None:
        self.add("alpha", self.tree_a, is_default=True)
        self.add("beta", self.tree_b)
        profile = self.profile("alpha")
        result = remove_workspace_profile("alpha")
        self.assertEqual((result["removed"], result["purged"]), ("alpha", []))
        self.assertIn("pitloop profile add alpha --match", result["undo_command"])
        self.assertTrue(profile.config_path.is_file())
        default_name, profiles = load_workspace_profiles()
        self.assertIsNone(default_name)
        self.assertEqual(sorted(profiles), ["beta"])
        with self.assertRaisesRegex(ValueError, "Unknown workspace profile"):
            remove_workspace_profile("alpha")

    def test_purge_never_removes_a_custom_directory_named_like_a_profile_dir(self) -> None:
        custom = self.root / "mine" / "profiles" / "alpha"
        custom.mkdir(parents=True)
        sibling = custom / "unrelated.txt"
        sibling.write_text("keep", encoding="utf-8")
        db = custom / "pitloop.db"
        for suffix in ("", "-wal", "-shm"):
            Path(f"{db}{suffix}").write_text("x", encoding="utf-8")
        self.add("alpha", self.tree_a, custom_paths={
            "db_path": db, "state_path": custom / "state.json", "override_path": custom / "override.json",
            "config_path": custom / "config.json", "models_path": custom / "models.toml",
            "diagnostics_path": custom / "diag.jsonl",
        })
        profile = self.profile("alpha")
        profile.state_path.write_text("{}", encoding="utf-8")
        result = remove_workspace_profile("alpha", purge=True)
        self.assertTrue(sibling.is_file(), "unrelated sibling in a custom profiles/<name> dir must survive")
        self.assertTrue(custom.is_dir())
        for suffix in ("", "-wal", "-shm"):
            self.assertFalse(Path(f"{db}{suffix}").exists())
        self.assertFalse(profile.state_path.exists())
        self.assertNotIn(str(custom), result["purged"])

    def test_purge_only_recurses_into_the_three_default_dirs_under_the_given_home(self) -> None:
        other_home = self.root / "other-home"
        other_home.mkdir()
        self.add("alpha", self.tree_a, home_dir=other_home)
        profile = self.profile("alpha")
        config_dir = other_home / ".config" / "pitloop" / "profiles" / "alpha"
        extra = config_dir / "extra.txt"
        extra.write_text("owned by the profile", encoding="utf-8")
        profile.db_path.parent.mkdir(parents=True, exist_ok=True)
        profile.db_path.write_text("", encoding="utf-8")
        result = remove_workspace_profile("alpha", purge=True, home_dir=other_home)
        self.assertFalse(config_dir.exists())
        self.assertFalse(profile.db_path.parent.exists())
        self.assertIn(str(config_dir), result["purged"])
        self.assertTrue(other_home.is_dir())

    def test_purge_deletes_profile_dirs_and_only_custom_files(self) -> None:
        custom_db = self.root / "shared" / "custom.db"
        custom_db.parent.mkdir()
        custom_db.write_text("", encoding="utf-8")
        keep = self.root / "shared" / "keep.txt"
        keep.write_text("keep", encoding="utf-8")
        self.add("alpha", self.tree_a, custom_paths={"db_path": custom_db})
        profile = self.profile("alpha")
        profile.state_path.parent.mkdir(parents=True, exist_ok=True)
        profile.state_path.write_text("{}", encoding="utf-8")
        result = remove_workspace_profile("alpha", purge=True)
        self.assertTrue(result["purged"])
        self.assertFalse(profile.config_path.parent.exists())
        self.assertFalse(profile.state_path.parent.exists())
        self.assertFalse(custom_db.exists())
        self.assertTrue(keep.is_file(), "a custom path must not take its shared parent directory with it")


class RegistryLockTests(ProfileCase):
    def test_writers_wait_for_the_registry_lock(self) -> None:
        from ocx.workspace_profiles import _registry_lock

        finished = threading.Event()
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                self.add("alpha", self.tree_a)
            except BaseException as error:  # surfaced below
                errors.append(error)
            finally:
                finished.set()

        with _registry_lock(self.registry):
            thread = threading.Thread(target=worker)
            thread.start()
            self.assertFalse(finished.wait(0.4), "add must block while another writer holds the lock")
        thread.join(10)
        self.assertEqual(errors, [])
        self.assertIn("alpha", load_workspace_profiles()[1])
        self.assertTrue(self.registry.with_name(self.registry.name + ".lock").is_file())

    def test_concurrent_adds_in_threads_lose_nothing(self) -> None:
        names = [f"p{i}" for i in range(8)]
        trees = []
        for name in names:
            tree = self.root / f"tree-{name}"
            tree.mkdir()
            trees.append(tree)
        threads = [threading.Thread(target=self.add, args=(name, tree)) for name, tree in zip(names, trees)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(sorted(load_workspace_profiles()[1]), sorted(names))

    def test_concurrent_add_and_remove_both_apply(self) -> None:
        self.add("old", self.tree_a)
        gate = threading.Barrier(2)
        errors: list[BaseException] = []

        def run(action) -> None:
            try:
                gate.wait(10)
                action()
            except BaseException as error:
                errors.append(error)

        new_tree = self.root / "tree-new"
        new_tree.mkdir()
        threads = [
            threading.Thread(target=run, args=(lambda: self.add("new", new_tree),)),
            threading.Thread(target=run, args=(lambda: remove_workspace_profile("old"),)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(load_workspace_profiles()[1]), ["new"])

    def test_concurrent_adds_across_processes_lose_nothing(self) -> None:
        names = [f"proc{i}" for i in range(4)]
        script = (
            "import sys\n"
            "from ocx.workspace_profiles import add_workspace_profile\n"
            "add_workspace_profile(sys.argv[1], match_paths=[sys.argv[2]])\n"
        )
        src_dir = str(Path(cli.__file__).resolve().parent.parent)
        env = dict(os.environ, PYTHONPATH=src_dir)
        children = []
        for name in names:
            tree = self.root / f"tree-{name}"
            tree.mkdir()
            children.append(subprocess.Popen(
                [sys.executable, "-c", script, name, str(tree)], env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
        for child in children:
            _, err = child.communicate(timeout=60)
            self.assertEqual(child.returncode, 0, err)
        self.assertEqual(sorted(load_workspace_profiles()[1]), sorted(names))


class PolicyConfigTests(ProfileCase):
    def test_defaults_round_trip_unchanged(self) -> None:
        from ocx.schema import OcxConfig

        payload = OcxConfig().to_dict()
        self.assertNotIn("hooks", payload)
        self.assertNotIn("mcp", payload)
        self.assertNotIn("enforce_opposite_vendor", payload["review"])

    def test_policy_sections_are_strictly_validated(self) -> None:
        config = self.root / "c.json"
        for bad in ({"hooks": {"enabled": 1}}, {"hooks": {"nope": True}}, {"mcp": {"enabled": "yes"}},
                    {"mcp": {"require_acceptance": None}}, {"mcp": {"x": False}},
                    {"review": {"enforce_opposite_vendor": "true"}}, {"hooks": []}):
            with self.subTest(bad=bad):
                config.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_config(config)


class CliProfileTests(ProfileCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo_a = _make_repo(self.tree_a)
        self.repo_b = _make_repo(self.tree_b)

    def cut(self, repo: Path, task_id: str, *extra: str) -> dict:
        data = self.cli_json(
            "cut", task_id, "--repo", str(repo), "--goal", "Refactor", "--base", "main",
            "--tier", "2", "--executor", "claude", "--json", *extra,
        )
        return data

    def test_profile_subcommands_round_trip(self) -> None:
        added = self.cli_json(
            "profile", "add", "alpha", "--match", str(self.tree_a), "--default",
            "--enforce-opposite-vendor", "--review-caps", "1:0,2:1,3:2", "--require-mcp-guards",
            "--disable-hooks", "--json",
        )
        self.assertEqual(added["undo_command"], "pitloop profile remove alpha")
        cfg = load_config(Path(added["profile"]["config_path"]))
        self.assertTrue(cfg.review.enforce_opposite_vendor)
        self.assertEqual(cfg.review.max_rounds_by_tier, {1: 0, 2: 1, 3: 2})
        self.assertTrue(cfg.mcp.require_allowed_paths and cfg.mcp.require_acceptance and cfg.mcp.enabled)
        self.assertFalse(cfg.hooks.enabled)
        custom_db = self.root / "custom.db"
        self.cli_json("profile", "add", "beta", "--match", str(self.tree_b), "--disable-mcp",
                      "--db-path", str(custom_db), "--json")
        listing = self.cli_json("profile", "list", "--json")
        self.assertEqual(listing["default_profile"], "alpha")
        self.assertEqual([item["name"] for item in listing["profiles"]], ["alpha", "beta"])
        self.assertEqual(listing["profiles"][1]["db_path"], str(custom_db))
        self.assertFalse(load_config(Path(listing["profiles"][1]["config_path"])).mcp.enabled)
        which = self.cli_json("profile", "which", str(self.tree_b / "x"), "--json")
        self.assertEqual(which["profile"]["name"], "beta")
        which_default = self.cli_json("profile", "which", str(self.root), "--json")
        self.assertEqual(which_default["profile"]["name"], "alpha")
        self.assertEqual(self.cli_json("-P", "beta", "profile", "which", str(self.root), "--json")["profile"]["name"], "beta")
        code, out, _ = self.run_cli(["profile", "list"])
        self.assertEqual(code, 0)
        self.assertIn("alpha (default)", out)
        code, out, _ = self.run_cli(["profile", "remove", "beta"])
        self.assertEqual((code, "undo: pitloop profile add beta" in out), (0, True))
        self.assertTrue(Path(listing["profiles"][1]["config_path"]).is_file())
        purged = self.cli_json("profile", "remove", "alpha", "--purge", "--json")
        self.assertTrue(purged["purged"])
        self.assertFalse(Path(added["profile"]["config_path"]).exists())
        code, out, _ = self.run_cli(["profile", "which", str(self.tree_a)])
        self.assertIn("No workspace profile applies", out)

    def test_portable_profile_subcommands_still_parse(self) -> None:
        parser = cli._parser()
        for action in ("init --from /x", "sync", "status", "eject"):
            self.assertEqual(parser.parse_args(["profile", *action.split()]).profile_action, action.split()[0])
        self.assertEqual(parser.parse_args(["cut", "t", "--repo", "/r", "--profile", "cheap"]).profile, "cheap")
        parsed = parser.parse_args(["--profile", "alpha", "cut", "t", "--repo", "/r", "--profile", "cheap"])
        self.assertEqual((parsed.workspace_profile, parsed.profile), ("alpha", "cheap"))
        self.assertEqual(parser.parse_args(["-P", "beta", "list"]).workspace_profile, "beta")
        self.assertEqual(parser.parse_args(["--workspace-profile", "beta", "list"]).workspace_profile, "beta")
        self.assertIsNone(parser.parse_args(["list"]).workspace_profile)
        self.assertIsNone(parser.parse_args(["list"]).db)
        self.assertEqual(parser.parse_args(["--db", "/tmp/x.db", "list"]).db, Path("/tmp/x.db"))

    def test_cut_uses_repo_path_and_each_profile_has_its_own_database(self) -> None:
        self.add("alpha", self.tree_a)
        self.add("beta", self.tree_b)
        self.cut(self.repo_a, "task-a")
        self.cut(self.repo_b, "task-b")
        alpha, beta = self.profile("alpha"), self.profile("beta")
        self.assertTrue(alpha.db_path.is_file() and beta.db_path.is_file())
        self.assertNotEqual(alpha.db_path, beta.db_path)
        alpha_tasks = self.cli_json("-P", "alpha", "list", "--json")
        beta_tasks = self.cli_json("-P", "beta", "list", "--json")
        self.assertEqual([t["task_id"] for t in alpha_tasks], ["task-a"])
        self.assertEqual([t["task_id"] for t in beta_tasks], ["task-b"])
        # The task dict already has a portable-tier "profile" field (None here); plain list must not relabel it.
        self.assertIsNone(alpha_tasks[0]["profile"], "default list --json must not add the workspace label")
        with mock.patch("os.getcwd", return_value=str(self.tree_b)), mock.patch("pathlib.Path.cwd", return_value=self.tree_b):
            self.assertEqual([t["task_id"] for t in self.cli_json("list", "--json")], ["task-b"])

    def test_list_all_profiles_labels_each_row(self) -> None:
        self.add("alpha", self.tree_a)
        self.add("beta", self.tree_b)
        self.cut(self.repo_a, "task-a")
        self.cut(self.repo_b, "task-b")
        rows = self.cli_json("list", "--all-profiles", "--json")
        self.assertEqual({(r["profile"], r["task_id"]) for r in rows}, {("alpha", "task-a"), ("beta", "task-b")})
        code, out, err = self.run_cli(["list", "--all-profiles"])
        self.assertEqual(code, 0, err)
        self.assertIn("[alpha]", out)
        self.assertIn("[beta]", out)
        self.assertIn("profiles=alpha,beta", out)

    def test_list_all_profiles_is_read_only_and_survives_missing_databases(self) -> None:
        self.add("alpha", self.tree_a)
        self.add("beta", self.tree_b)
        self.assertEqual(self.cli_json("list", "--all-profiles", "--json"), [])
        self.assertFalse(self.profile("alpha").db_path.exists())
        self.assertFalse(self.profile("beta").db_path.exists())

    def test_list_all_profiles_without_registry_behaves_like_list(self) -> None:
        legacy_db = self.root / "legacy.db"
        self.assertEqual(self.cli_json("--db", str(legacy_db), "list", "--all-profiles", "--json"), [])

    def test_visibility_in_list_use_and_run(self) -> None:
        self.add("alpha", self.tree_a)
        self.cut(self.repo_a, "task-a")
        code, out, err = self.run_cli(["-P", "alpha", "list"])
        self.assertEqual(code, 0, err)
        self.assertIn("profile=alpha", out)
        used = self.cli_json("-P", "alpha", "use", "codex", "--json")
        self.assertEqual(used["profile"], "alpha")
        code, out, _ = self.run_cli(["-P", "alpha", "use", "--status"])
        self.assertIn("profile=alpha", out)
        plan = self.cli_json("-P", "alpha", "run", "task-a", "--dry-run", "--json")
        self.assertEqual(plan["profile"], "alpha")
        code, out, err = self.run_cli(["-P", "alpha", "run", "task-a", "--dry-run"])
        self.assertEqual(code, 0, err)
        self.assertIn("profile=alpha", out)

    def test_legacy_mode_output_has_no_profile_marker(self) -> None:
        db, state = self.root / "l.db", self.root / "l.json"
        base = ["--db", str(db), "--state-out", str(state)]
        self.cli_json(*base, "cut", "task-l", "--repo", str(self.repo_a), "--goal", "G", "--base", "main",
                      "--tier", "2", "--executor", "claude", "--json")
        code, out, _ = self.run_cli([*base, "list"])
        self.assertNotIn("profile=", out)
        self.assertNotIn("profile", self.cli_json(*base, "run", "task-l", "--dry-run", "--json"))
        self.assertNotIn("profile", self.cli_json(*base, "use", "--status", "--json"))

    def test_use_override_does_not_leak_between_profiles(self) -> None:
        self.add("alpha", self.tree_a)
        self.add("beta", self.tree_b)
        self.cli_json("-P", "alpha", "use", "codex", "--json")
        alpha, beta = self.profile("alpha"), self.profile("beta")
        self.assertTrue(alpha.override_path.is_file())
        self.assertFalse(beta.override_path.exists())
        self.assertIsNotNone(self.cli_json("-P", "alpha", "use", "--status", "--json")["active_override"])
        self.assertIsNone(self.cli_json("-P", "beta", "use", "--status", "--json")["active_override"])
        # MCP status follows the working directory's profile.
        server = mcp_server.PitloopMcpServer(pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
        for tree, expected in ((self.tree_a, "alpha"), (self.tree_b, "beta")):
            with mock.patch("os.getcwd", return_value=str(tree)), mock.patch("pathlib.Path.cwd", return_value=tree):
                payload = self.mcp(server, "pitloop_status", {"include_pool": False})
            self.assertEqual(payload["profile"], expected)
            self.assertEqual("active_override" in payload, expected == "alpha")

    def mcp(self, server, name: str, arguments: dict, *, error: bool = False) -> dict:
        reply = server.handle_message(tool_call(name, arguments))
        result = reply["result"]
        self.assertEqual(result["isError"], error, result)
        return json.loads(result["content"][0]["text"])

    def verified_task(self, profile: str, repo: Path, task_id: str = "feat-x") -> Path:
        data = self.cut(repo, task_id)
        worktree = Path(data["task"]["worktree"])
        (worktree / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        _git(worktree, "add", "src/app.py")
        _git(worktree, "commit", "-m", "refactor")
        code, out, err = self.run_cli(["-P", profile, "verify", task_id, "--json"])
        self.assertEqual(code, 0, err)
        return worktree

    def review(self, profile: str, *extra: str) -> tuple[int, str, str]:
        real_run = subprocess.run

        def fake_run(command, *args, **kwargs):
            if command and command[0] == "git":
                return real_run(command, *args, **kwargs)
            return subprocess.CompletedProcess(command, 0, APPROVE, "")

        with mock.patch("ocx.critic.subprocess.run", side_effect=fake_run):
            return self.run_cli(["-P", profile, "review", "feat-x", "--json", *extra])

    def test_enforce_opposite_vendor_profile_refuses_same_family_review(self) -> None:
        self.add("alpha", self.tree_a)
        self.add("beta", self.tree_b, config_overrides={"review": {"enforce_opposite_vendor": True}})
        self.verified_task("alpha", self.repo_a)
        self.verified_task("beta", self.repo_b)
        # Both opt out explicitly; beta's config demands opposite vendors, so it still refuses.
        code, out, err = self.review("beta", "--reviewer", "claude", "--allow-same-vendor")
        self.assertIn("same-vendor critic refused", out + err)
        code, out, err = self.review("alpha", "--reviewer", "claude", "--allow-same-vendor")
        self.assertNotIn("same-vendor critic refused", out + err)
        # Without the opt-out the strict default refuses in alpha as well.
        code, out, err = self.review("alpha", "--reviewer", "claude", "--round", "2",
                                     "--override", "re-check the strict default refusal")
        self.assertIn("same-vendor critic refused", out + err)

    def test_cli_error_diagnostics_land_in_the_active_profile(self) -> None:
        self.add("alpha", self.tree_a)
        profile = self.profile("alpha")
        real_record = cli.record_diagnostic
        seen: list[str | None] = []

        def record(*args, **kwargs):
            active = get_active_workspace_profile()
            seen.append(active.name if active is not None else None)
            with mock.patch.dict(sys.modules):  # the helper skips writes while unittest is loaded
                sys.modules.pop("unittest", None)
                return real_record(*args, **kwargs)

        argv = ["pitloop", "-P", "alpha", "run", "missing-task"]
        with mock.patch.object(sys, "argv", argv), mock.patch("ocx.cli.record_diagnostic", side_effect=record):
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main()
        self.assertEqual(code, 1, stderr.getvalue())
        self.assertEqual(seen, ["alpha"])
        rows = [json.loads(line) for line in profile.diagnostics_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["kind"] for row in rows], ["cli_error"])
        self.assertEqual(rows[0]["command"], "run")

    def test_explicit_diagnostics_env_still_wins_over_the_profile(self) -> None:
        self.add("alpha", self.tree_a)
        explicit = self.root / "explicit-diag.jsonl"
        with mock.patch.dict(os.environ, {"OCX_DIAGNOSTICS_PATH": str(explicit)}), mock.patch.object(
            sys, "argv", ["pitloop", "-P", "alpha", "run", "missing-task"],
        ):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(), 1)
        self.assertTrue(explicit.is_file())
        self.assertFalse(self.profile("alpha").diagnostics_path.exists())

    def test_receipt_and_verification_carry_the_profile(self) -> None:
        self.add("alpha", self.tree_a)
        self.verified_task("alpha", self.repo_a)
        receipts = list(self.root.rglob("*.receipt.json"))
        self.assertTrue(receipts)
        self.assertTrue(all(json.loads(p.read_text(encoding="utf-8"))["profile"] == "alpha" for p in receipts))
        target = self.root / "direct.receipt.json"
        cli._write_receipt_atomic(target, project="p", task_id="t", tier=2, section="verify", section_payload={})
        self.assertNotIn("profile", json.loads(target.read_text(encoding="utf-8")))
        with activate_workspace_profile(self.profile("alpha")):
            cli._write_receipt_atomic(target, project="p", task_id="t", tier=2, section="verify", section_payload={})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["profile"], "alpha")


class HookPolicyTests(ProfileCase):
    def setUp(self) -> None:
        super().setUp()
        self.add("alpha", self.tree_a)
        self.add("beta", self.tree_b, config_overrides={"hooks": {"enabled": False}})
        for tree in (self.tree_a, self.tree_b):
            (tree / "large.txt").write_text("line\n" * 401, encoding="utf-8")
            with contextlib.closing(__import__("sqlite3").connect(tree / "ocx.db")) as connection:
                connection.executescript(schema.SQLITE_DDL)

    def call(self, tree: Path, event: str = "pre-tool", payload: dict | None = None, **options):
        payload = payload if payload is not None else {"tool_name": "Read", "tool_input": {"file_path": "large.txt"}}
        return handle_universal_hook(
            event, payload, cwd=tree, env={}, db_path=tree / "ocx.db", state_dir=self.root / "state", **options,
        )

    def test_disabled_profile_returns_nothing_while_enabled_profile_still_blocks(self) -> None:
        _, alpha = self.call(self.tree_a)
        self.assertTrue(alpha, "alpha keeps the shunt")
        resolved, beta = self.call(self.tree_b)
        self.assertEqual((resolved, beta), ("claude", {}))
        self.assertEqual(self.call(self.tree_b, "session-start", {"cwd": str(self.tree_b)})[1], {})

    def test_profile_env_selects_the_hook_profile(self) -> None:
        _, response = handle_universal_hook(
            "pre-tool", {"tool_name": "Read", "tool_input": {"file_path": "large.txt"}},
            cwd=self.tree_a, env={"PITLOOP_PROFILE": "beta"}, db_path=self.tree_a / "ocx.db",
        )
        self.assertEqual(response, {})

    def test_shunt_setting_of_the_profile_is_respected(self) -> None:
        self.add("gamma", self.root / "tree-c", config_overrides={"shunt": {"enabled": False}})
        (self.root / "tree-c").mkdir()
        (self.root / "tree-c" / "large.txt").write_text("line\n" * 401, encoding="utf-8")
        self.assertEqual(self.call(self.root / "tree-c")[1], {})

    def test_rollover_can_be_disabled_on_its_own(self) -> None:
        self.add("gamma", self.root / "tree-c", config_overrides={"hooks": {"rollover_enabled": False}})
        (self.root / "tree-c").mkdir()
        for event in ("stop", "subagent-start", "subagent-stop", "session-start"):
            with self.subTest(event=event), mock.patch("ocx.universal_hook.harness_hooks.handle_rollover_event") as rollover:
                self.assertEqual(self.call(self.root / "tree-c", event, {"cwd": str(self.root / "tree-c")})[1], {})
                rollover.assert_not_called()
        with mock.patch("ocx.universal_hook.harness_hooks.handle_rollover_event", return_value={"x": 1}) as rollover:
            self.assertEqual(self.call(self.tree_a, "stop", {"cwd": str(self.tree_a)})[1], {"x": 1})
            rollover.assert_called_once()

    def test_session_start_reads_the_profile_override_and_names_it(self) -> None:
        alpha = self.profile("alpha")
        save_active_override(build_override_from_args("codex"), alpha.override_path)
        text = self.call(self.tree_a, "session-start", {"cwd": str(self.tree_a)})[1]["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Pitloop override active profile=alpha:", text)
        self.add("delta", self.root / "tree-d")
        (self.root / "tree-d").mkdir()
        self.assertEqual(self.call(self.root / "tree-d", "session-start", {"cwd": str(self.root / "tree-d")})[1], {})

    def test_broken_registry_or_config_fails_open(self) -> None:
        self.registry.write_text("not [valid toml", encoding="utf-8")
        _, response = self.call(self.tree_a)
        self.assertTrue(response, "hook falls back to legacy behaviour instead of crashing")
        self.registry.unlink()
        self.add("alpha", self.tree_a)
        self.profile("alpha").config_path.write_text("{broken", encoding="utf-8")
        self.assertTrue(self.call(self.tree_a)[1])


class McpPolicyTests(ProfileCase):
    def setUp(self) -> None:
        super().setUp()
        self.add("alpha", self.tree_a)
        self.add("beta", self.tree_b, config_overrides={"mcp": {"require_allowed_paths": True, "require_acceptance": True}})
        self.add("closed", self.root / "tree-c", config_overrides={"mcp": {"enabled": False}})
        (self.root / "tree-c").mkdir()
        self.server = mcp_server.PitloopMcpServer(
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""),
            skills_dir=self.root / "no-skills",
        )

    def call(self, name: str, arguments: dict, *, cwd: Path | None = None) -> tuple[dict, bool]:
        with mock.patch("os.getcwd", return_value=str(cwd or self.tree_a)), mock.patch("pathlib.Path.cwd", return_value=cwd or self.tree_a):
            result = self.server.handle_message(tool_call(name, arguments))["result"]
        return json.loads(result["content"][0]["text"]), result["isError"]

    def test_disabled_profile_rejects_every_tool(self) -> None:
        closed = self.root / "tree-c"
        for name, arguments in (
            ("pitloop_status", {}),
            ("pitloop_gate", {"task_id": "x"}),
            ("pitloop_delegate", {"task_class": "research", "prompt": "p", "cwd": str(closed)}),
            ("pitloop_dispatch", {"task_id": "t", "repo": str(closed), "goal": "g"}),
        ):
            with self.subTest(tool=name):
                payload, is_error = self.call(name, arguments, cwd=closed)
                self.assertTrue(is_error)
                self.assertEqual(payload["error"], "MCP tools are disabled for profile 'closed'.")

    def test_guard_requirements_reject_unguarded_dispatch(self) -> None:
        repo = _make_repo(self.tree_b)
        base = {"task_id": "t1", "repo": str(repo), "goal": "Add helper", "dry_run": True, "executor": "claude"}
        payload, is_error = self.call("pitloop_dispatch", base, cwd=self.tree_b)
        self.assertTrue(is_error)
        self.assertIn("allowed_paths", payload["error"])
        self.assertIn("'beta'", payload["error"])
        payload, is_error = self.call("pitloop_dispatch", {**base, "allowed_paths": ["src/"]}, cwd=self.tree_b)
        self.assertTrue(is_error)
        self.assertIn("acceptance_cmd", payload["error"])
        payload, is_error = self.call("pitloop_dispatch", {**base, "allowed_paths": ["src/"], "acceptance_cmd": "  "}, cwd=self.tree_b)
        self.assertTrue(is_error)
        self.assertIn("acceptance_cmd", payload["error"])
        payload, is_error = self.call(
            "pitloop_dispatch", {**base, "allowed_paths": ["src/"], "acceptance_cmd": "true"}, cwd=self.tree_b)
        self.assertFalse(is_error, payload)

    def test_dispatch_profile_follows_the_repo_not_the_working_directory(self) -> None:
        repo = _make_repo(self.tree_b)
        payload, is_error = self.call(
            "pitloop_dispatch", {"task_id": "t1", "repo": str(repo), "goal": "g", "dry_run": True}, cwd=self.tree_a)
        self.assertTrue(is_error, "beta guards apply because the repo lives in beta's tree")
        self.assertIn("'beta'", payload["error"])

    def test_status_reports_the_profile_and_uses_its_database(self) -> None:
        repo = _make_repo(self.tree_a)
        self.cli_dispatch(repo)
        self.assertTrue(self.profile("alpha").db_path.is_file())
        status, is_error = self.call("pitloop_status", {"include_pool": False}, cwd=self.tree_a)
        self.assertFalse(is_error, status)
        self.assertEqual(status["profile"], "alpha")
        self.assertEqual([t["task_id"] for t in status["tasks"]], ["t-alpha"])
        other, _ = self.call("pitloop_status", {"include_pool": False}, cwd=self.tree_b)
        self.assertEqual((other["profile"], other["tasks"]), ("beta", []))

    def cli_dispatch(self, repo: Path) -> dict:
        payload, is_error = self.call(
            "pitloop_dispatch",
            {"task_id": "t-alpha", "repo": str(repo), "goal": "Add helper", "executor": "claude",
             "allowed_paths": ["src/"], "acceptance_cmd": "true", "tier": 2},
            cwd=self.tree_a,
        )
        self.assertFalse(is_error, payload)
        return payload

    def test_gate_uses_the_profile_database_and_names_the_profile(self) -> None:
        repo = _make_repo(self.tree_a)
        self.cli_dispatch(repo)
        worktree = repo / ".claude" / "worktrees" / "t-alpha"
        (worktree / "src" / "app.py").write_text("VALUE = 7\n", encoding="utf-8")
        _git(worktree, "add", "-A")
        _git(worktree, "commit", "-m", "work")
        payload, is_error = self.call("pitloop_gate", {"task_id": "t-alpha"}, cwd=self.tree_a)
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["profile"], "alpha")
        self.assertIsNone(payload["stage2"])
        missing, is_error = self.call("pitloop_gate", {"task_id": "t-alpha"}, cwd=self.tree_b)
        self.assertTrue(is_error, "beta's database has no such task")
        self.assertIn("t-alpha", missing["error"])

    def test_pinned_server_ignores_profiles_for_its_paths(self) -> None:
        pinned = mcp_server.PitloopMcpServer(
            db_path=self.root / "pinned.db", state_path=self.root / "pinned.json",
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""),
        )
        self.assertEqual(pinned.db_path, self.root / "pinned.db")
        with activate_workspace_profile(self.profile("alpha")):
            self.assertEqual(pinned.db_path, self.root / "pinned.db")
            self.assertEqual(pinned.state_path, self.root / "pinned.json")
            self.assertEqual(self.server.db_path, self.profile("alpha").db_path)

    def profile(self, name: str):
        return load_workspace_profiles()[1][name]


class WorkerPropagationTests(ProfileCase):
    def contract(self) -> TaskContract:
        return TaskContract(
            project="demo", task_id="t1", repo_root=str(self.tree_a), branch="b", base_ref="main",
            base_sha="abc", worktree=str(self.tree_a / "wt"), goal="g", tier=2, executor="claude",
        )

    def test_worker_env_carries_the_active_profile(self) -> None:
        self.add("alpha", self.tree_a)
        profile = load_workspace_profiles()[1]["alpha"]
        with activate_workspace_profile(profile):
            env = build_worker_env(self.contract(), base_env={"PATH": "/bin"})
            scrubbed = build_worker_env(self.contract(), base_env={"PATH": "/bin"}, scrub=True)
        for worker in (env, scrubbed):
            self.assertEqual(worker["PITLOOP_PROFILE"], "alpha")
            self.assertEqual(worker["PITLOOP_PROFILES_PATH"], str(self.registry))
        plain = build_worker_env(self.contract(), base_env={"PATH": "/bin"})
        self.assertNotIn("PITLOOP_PROFILE", plain)

    def test_worker_env_forwards_an_inherited_profile_name(self) -> None:
        env = build_worker_env(self.contract(), base_env={"PATH": "/bin", "PITLOOP_PROFILE": "beta"}, scrub=True)
        self.assertEqual(env["PITLOOP_PROFILE"], "beta")

    def test_pool_launch_forwards_the_profile_into_the_pane_command(self) -> None:
        self.add("alpha", self.tree_a)
        profile = load_workspace_profiles()[1]["alpha"]
        sent: list[list[str]] = []

        def runner(argv, **kwargs):
            sent.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        slot = {"session": "s", "pane_id": "p1", "tab_label": "6-executor-sessions"}
        backend = ExecutorPoolBackend(
            runner=runner, tab_substr="executor", ocx_argv_builder=lambda pane_id: ["ocx2", "run", "t1"],
        )
        plan = LaunchPlan(executor="claude", model="m", argv=("claude",), env={}, cwd=str(self.tree_a))
        with activate_workspace_profile(profile), mock.patch(
            "ocx.herdr.find_free_executor_pool_pane", return_value=(slot, 1)
        ):
            backend.launch(plan, task_id="t1")
        pane_run = next(argv for argv in sent if "pane" in argv and "run" in argv)
        self.assertIn("PITLOOP_PROFILE=alpha", pane_run[-1])
        self.assertIn("PITLOOP_PROFILES_PATH=", pane_run[-1])
        sent.clear()
        with mock.patch("ocx.herdr.find_free_executor_pool_pane", return_value=(slot, 1)):
            backend.launch(plan, task_id="t1")
        self.assertNotIn("PITLOOP_PROFILE=", next(argv for argv in sent if "pane" in argv and "run" in argv)[-1])


if __name__ == "__main__":
    unittest.main()
