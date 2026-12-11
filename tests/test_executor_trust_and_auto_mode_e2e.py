"""Real Git, CLI, MCP dispatch, and temporary harness trust stores."""

from dataclasses import replace
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from ocx import cli
from ocx.adapters import (
    ClaudeAdapter, CodexAdapter, build_headless_argv,
    ensure_worktree_trusted, prune_worktree_trust,
)
from ocx.mcp_server import PitloopMcpServer
from ocx.schema import TaskContract
from ocx.state_machine import TaskStateMachine


class ExecutorTrustE2ETests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.ancestor = self.root / "workspace"
        self.repo = self.ancestor / "nested" / "demo"
        self.repo.mkdir(parents=True)
        self.claude = self.home / ".claude.json"
        self.codex = self.home / ".codex" / "config.toml"
        self.codex.parent.mkdir()
        self.environment = {
            "PATH": os.environ.get("PATH", os.defpath), "HOME": str(self.home),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "XDG_DATA_HOME": str(self.root / "xdg"),
            "XDG_CONFIG_HOME": str(self.root / "cfg"),
            "OCX_DB_PATH": str(self.root / "ocx.db"),
            "OCX_STATE_PATH": str(self.root / "state.json"),
            "OCX_DIAGNOSTICS_PATH": str(self.root / "diag.jsonl"),
            "OCX_MODELS_PATH": str(self.root / "models.toml"),
            "OCX_CONFIG_PATH": str(self.root / "config.json"),
            "PITLOOP_PROFILES_PATH": str(self.root / "no-profiles.toml"),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        environment = patch.dict(os.environ, self.environment, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.git("init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("demo\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "init")
        self.worktree = self.repo / ".claude" / "worktrees" / "trust-task"

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], env=self.environment,
            capture_output=True, text=True, check=True, timeout=30,
        ).stdout.strip()

    def seed_trust(self, parent=None):
        parent = self.ancestor if parent is None else parent
        self.claude.write_text(json.dumps({"projects": {str(parent): {
            "hasTrustDialogAccepted": True,
            "hasClaudeMdExternalIncludesApproved": True,
            "hasClaudeMdExternalIncludesWarningShown": True,
            "enabledMcpjsonServers": ["context7"],
        }}, "other": "preserved"}))
        self.original_codex = (
            '# user settings stay intact\nmodel = "demo"\n'
            f'[projects.{json.dumps(str(parent))}]\ntrust_level = "trusted"\n'
            '# keep this MCP comment\n[mcp_servers.demo]\ncommand = "demo"\n'
        )
        self.codex.write_text(self.original_codex)

    def cli(self, *args, success=True):
        done = subprocess.run(
            [sys.executable, "-m", "pitloop.cli", *args], cwd=self.repo,
            env=self.environment, capture_output=True, text=True, timeout=30,
        )
        if success:
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
            return json.loads(done.stdout)
        self.assertNotEqual(done.returncode, 0)
        return done

    def cut(self):
        return self.cli(
            "cut", "trust-task", "--repo", str(self.repo), "--executor", "codex",
            "--goal", "Update the demo", "--allow", "README.md",
            "--acceptance", "true", "--json",
        )

    def assert_trusted(self, worktree):
        entry = json.loads(self.claude.read_text())["projects"][str(worktree)]
        for flag in (
            "hasTrustDialogAccepted", "hasClaudeMdExternalIncludesApproved",
            "hasClaudeMdExternalIncludesWarningShown",
        ):
            self.assertIs(entry[flag], True)
        self.assertEqual(entry["enabledMcpjsonServers"], ["context7"])
        codex = tomllib.loads(self.codex.read_text())
        self.assertEqual(codex["projects"][str(worktree)]["trust_level"], "trusted")
        self.assertEqual(codex["mcp_servers"]["demo"]["command"], "demo")

    def test_real_cut_and_clean_inherit_ancestor_trust_and_prune_both_stores(self):
        self.seed_trust()
        task = self.cut()["task"]
        self.assertEqual(Path(task["worktree"]), self.worktree)
        self.assert_trusted(self.worktree)
        self.cli("clean", "trust-task", "--into", "main", "--json")
        self.assertFalse(self.worktree.exists())
        projects = json.loads(self.claude.read_text())["projects"]
        self.assertNotIn(str(self.worktree), projects)
        self.assertIs(projects[str(self.ancestor)]["hasTrustDialogAccepted"], True)
        self.assertNotIn(str(self.worktree), tomllib.loads(self.codex.read_text())["projects"])
        self.assertEqual(self.codex.read_text().rstrip(), self.original_codex.rstrip())

    def test_real_cut_inherits_direct_parent_trust(self):
        self.seed_trust(self.repo)
        self.cut()
        self.assert_trusted(self.worktree)

    def test_real_run_restores_both_trust_stores_before_codex_subprocess_launch(self):
        self.cut()
        self.seed_trust()
        binaries = self.root / "bin"
        binaries.mkdir()
        capture = self.root / "launch.json"
        executable = binaries / "codex"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\nfrom pathlib import Path\n"
            "Path(os.environ['LAUNCH_CAPTURE']).write_text(json.dumps(sys.argv[1:]))\n"
        )
        executable.chmod(0o755)
        self.environment.update({
            "PATH": str(binaries) + os.pathsep + self.environment["PATH"],
            "LAUNCH_CAPTURE": str(capture),
        })
        self.cli("run", "trust-task", "--backend", "subprocess", "--wait", "--json")
        self.assert_trusted(self.worktree)
        argv = json.loads(capture.read_text())
        self.assertEqual(argv[0], "exec")
        self.assertEqual(argv.count("--dangerously-bypass-hook-trust"), 1)

    def test_real_clean_merged_prunes_both_stores(self):
        self.seed_trust()
        self.cut()
        self.cli("clean", "--merged", "--into", "main", "--json")
        self.assertFalse(self.worktree.exists())
        self.assertNotIn(str(self.worktree), json.loads(self.claude.read_text())["projects"])
        self.assertNotIn(str(self.worktree), tomllib.loads(self.codex.read_text())["projects"])

    def test_clean_dry_run_and_failed_removal_keep_trust(self):
        self.seed_trust()
        self.cut()
        before = self.claude.read_bytes(), self.codex.read_bytes()
        self.cli("clean", "trust-task", "--into", "main", "--dry-run", "--json")
        (self.worktree / "README.md").write_text("dirty\n")
        self.cli("clean", "trust-task", "--into", "main", "--json", success=False)
        self.assertEqual((self.claude.read_bytes(), self.codex.read_bytes()), before)

    def test_untrusted_repo_writes_nothing_in_helpers_and_real_cut(self):
        self.seed_trust(self.root / "unrelated")
        before = self.claude.read_bytes(), self.codex.read_bytes()
        self.assertEqual(ensure_worktree_trusted(self.repo, self.worktree), {"claude": False, "codex": False})
        self.cut()
        self.assertEqual((self.claude.read_bytes(), self.codex.read_bytes()), before)

    def test_claude_default_false_inherits_while_codex_explicit_distrust_blocks(self):
        for denied in (self.repo, self.repo.parent):
            with self.subTest(denied=denied):
                self.seed_trust()
                data = json.loads(self.claude.read_text())
                data["projects"][str(denied)] = {"hasTrustDialogAccepted": False}
                self.claude.write_text(json.dumps(data))
                with self.codex.open("a") as handle:
                    handle.write(f'[projects.{json.dumps(str(denied))}]\ntrust_level = "untrusted"\n')
                before = self.codex.read_bytes()
                self.assertEqual(ensure_worktree_trusted(self.repo, self.worktree), {"claude": True, "codex": False})
                projects = json.loads(self.claude.read_text())["projects"]
                self.assertIs(projects[str(self.worktree)]["hasTrustDialogAccepted"], True)
                self.assertEqual(projects[str(self.worktree)]["enabledMcpjsonServers"], ["context7"])
                self.assertEqual(projects[str(denied)], data["projects"][str(denied)])
                self.assertEqual(self.codex.read_bytes(), before)

    def test_resolved_nearer_distrust_precedes_raw_distant_trust(self):
        alias = self.root / "alias"
        alias.symlink_to(self.ancestor, target_is_directory=True)
        self.seed_trust(alias)
        data = json.loads(self.claude.read_text())
        data["projects"][str(self.repo.parent)] = {"hasTrustDialogAccepted": False}
        self.claude.write_text(json.dumps(data))
        with self.codex.open("a") as handle:
            handle.write(f'[projects.{json.dumps(str(self.repo.parent))}]\ntrust_level = "untrusted"\n')
        before = self.codex.read_bytes()
        self.assertEqual(
            ensure_worktree_trusted(alias / "nested" / "demo", self.worktree),
            {"claude": True, "codex": False},
        )
        self.assertEqual(self.codex.read_bytes(), before)
        entry = json.loads(self.claude.read_text())["projects"][str(self.worktree)]
        self.assertIs(entry["hasTrustDialogAccepted"], True)
        self.assertEqual(entry["enabledMcpjsonServers"], ["context7"])

    def test_nearest_trust_wins_and_entries_without_trust_do_not_block_inheritance(self):
        self.seed_trust(self.repo)
        data = json.loads(self.claude.read_text())
        data["projects"][str(self.ancestor)] = {"hasTrustDialogAccepted": False}
        self.claude.write_text(json.dumps(data))
        with self.codex.open("a") as handle:
            handle.write(f'[projects.{json.dumps(str(self.ancestor))}]\ntrust_level = "untrusted"\n')
        self.assertEqual(ensure_worktree_trusted(self.repo, self.worktree), {"claude": True, "codex": True})
        self.assert_trusted(self.worktree)
        self.seed_trust()
        data = json.loads(self.claude.read_text())
        data["projects"][str(self.repo)] = {"allowedTools": []}
        self.claude.write_text(json.dumps(data))
        with self.codex.open("a") as handle:
            handle.write(f'[projects.{json.dumps(str(self.repo))}]\ncustom = "keep"\n')
        self.assertEqual(ensure_worktree_trusted(self.repo, self.worktree), {"claude": True, "codex": True})
        self.assert_trusted(self.worktree)

    def test_resolved_chain_precedes_root_from_shorter_raw_symlink_chain(self):
        target = self.repo.joinpath(*(["deep"] * 12))
        target.mkdir(parents=True)
        alias = self.root / "shortcut"
        alias.symlink_to(target, target_is_directory=True)
        self.seed_trust(Path("/"))
        data = json.loads(self.claude.read_text())
        data["projects"][str(self.ancestor)] = {
            "hasTrustDialogAccepted": True, "enabledMcpjsonServers": ["resolved"],
        }
        self.claude.write_text(json.dumps(data))
        with self.codex.open("a") as handle:
            handle.write(f'[projects.{json.dumps(str(self.repo))}]\ntrust_level = "untrusted"\n')
        before = self.codex.read_bytes()
        self.assertEqual(ensure_worktree_trusted(alias, self.worktree), {"claude": True, "codex": False})
        entry = json.loads(self.claude.read_text())["projects"][str(self.worktree)]
        self.assertIs(entry["hasTrustDialogAccepted"], True)
        self.assertEqual(entry["enabledMcpjsonServers"], ["resolved"])
        self.assertEqual(self.codex.read_bytes(), before)

    def test_explicit_codex_trust_or_distrust_is_never_overwritten_or_pruned(self):
        for level in ("untrusted", "trusted"):
            with self.subTest(level=level):
                self.seed_trust()
                with self.codex.open("a") as handle:
                    handle.write(f'[projects.{json.dumps(str(self.worktree))}]\ntrust_level = "{level}"\n')
                before = self.codex.read_bytes()
                self.assertFalse(ensure_worktree_trusted(self.repo, self.worktree)["codex"])
                self.assertFalse(prune_worktree_trust(self.worktree)["codex"])
                self.assertEqual(self.codex.read_bytes(), before)

    def test_mcp_dispatch_persists_both_trust_stores(self):
        self.seed_trust()
        server = PitloopMcpServer(
            db_path=Path(self.environment["OCX_DB_PATH"]),
            state_path=Path(self.environment["OCX_STATE_PATH"]),
            config_path=self.root / "config.json", skills_dir=self.root / "no-skills",
        )
        payload = server._tool_dispatch({
            "repo": str(self.repo), "task_id": "trust-task", "goal": "Update demo",
            "allowed_paths": ["README.md"], "acceptance_cmd": "true",
            "executor": "codex", "tier": 2, "launch": False,
        })
        self.assertFalse(payload["launched"])
        self.assert_trusted(Path(payload["task"]["worktree"]))

    def test_failed_cut_and_dispatch_prune_trust_after_removing_worktree(self):
        def fail_after_trust():
            self.assert_trusted(self.worktree)
            raise RuntimeError("injected publish failure")

        for interface in ("cli", "mcp"):
            with self.subTest(interface=interface):
                self.seed_trust()
                original_claude = json.loads(self.claude.read_text())
                with patch.object(TaskStateMachine, "publish_state", side_effect=fail_after_trust):
                    if interface == "cli":
                        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                            with self.assertRaisesRegex(RuntimeError, "injected publish failure"):
                                cli.main([
                                    "cut", "trust-task", "--repo", str(self.repo), "--executor", "codex",
                                    "--goal", "Update demo", "--allow", "README.md",
                                    "--acceptance", "true", "--json",
                                ])
                    else:
                        server = PitloopMcpServer(
                            db_path=Path(self.environment["OCX_DB_PATH"]),
                            state_path=Path(self.environment["OCX_STATE_PATH"]),
                            config_path=self.root / "config.json", skills_dir=self.root / "no-skills",
                        )
                        with redirect_stderr(io.StringIO()):
                            with self.assertRaisesRegex(RuntimeError, "injected publish failure"):
                                server._tool_dispatch({
                                    "repo": str(self.repo), "task_id": "trust-task", "goal": "Update demo",
                                    "allowed_paths": ["README.md"], "acceptance_cmd": "true",
                                    "executor": "codex", "tier": 2, "launch": False,
                                })
                self.assertFalse(self.worktree.exists())
                self.assertEqual(self.git("branch", "--list", "ocx/trust-task"), "")
                self.assertEqual(json.loads(self.claude.read_text()), original_claude)
                self.assertEqual(self.codex.read_text().rstrip(), self.original_codex.rstrip())

    def test_missing_malformed_and_unwritable_configs_fail_open_independently(self):
        self.assertEqual(ensure_worktree_trusted(self.repo, self.worktree), {"claude": False, "codex": False})
        self.assertEqual(prune_worktree_trust(self.worktree), {"claude": False, "codex": False})
        for broken, healthy in ((self.claude, "codex"), (self.codex, "claude")):
            with self.subTest(broken=broken.name):
                self.seed_trust()
                broken.write_bytes(b"\xffinvalid")
                self.assertTrue(ensure_worktree_trusted(self.repo, self.worktree)[healthy])
                self.assertTrue(prune_worktree_trust(self.worktree)[healthy])
                self.assertEqual(broken.read_bytes(), b"\xffinvalid")
        self.seed_trust()
        before = self.claude.read_bytes(), self.codex.read_bytes()
        with patch("ocx.adapters.os.replace", side_effect=OSError("read only")):
            self.assertEqual(ensure_worktree_trusted(self.repo, self.worktree), {"claude": False, "codex": False})
        self.assertEqual((self.claude.read_bytes(), self.codex.read_bytes()), before)
        self.assertEqual(list(self.home.glob("*.tmp")) + list(self.codex.parent.glob("*.tmp")), [])

    def test_existing_claude_trust_keeps_approvals_and_only_fills_empty_mcp_list(self):
        for servers in ([], ["custom"]):
            with self.subTest(servers=servers):
                self.seed_trust()
                data = json.loads(self.claude.read_text())
                existing = {
                    "hasTrustDialogAccepted": True,
                    "hasClaudeMdExternalIncludesApproved": False,
                    "enabledMcpjsonServers": servers,
                    "custom": "keep",
                }
                data["projects"][str(self.worktree)] = existing
                self.claude.write_text(json.dumps(data))
                ensure_worktree_trusted(self.repo, self.worktree)
                entry = json.loads(self.claude.read_text())["projects"][str(self.worktree)]
                self.assertEqual(entry, {**existing, "enabledMcpjsonServers": servers or ["context7"]})

    def test_symlink_paths_inherit_and_respect_explicit_raw_distrust(self):
        alias = self.root / "alias"
        alias.symlink_to(self.ancestor, target_is_directory=True)
        self.seed_trust(alias)
        raw_repo = alias / "nested" / "demo"
        raw_worktree = raw_repo / ".claude" / "worktrees" / "trust-task"
        with self.codex.open("a") as handle:
            handle.write(f'[projects.{json.dumps(str(raw_worktree))}]\ntrust_level = "untrusted"\n')
        before = self.codex.read_bytes()
        result = ensure_worktree_trusted(raw_repo, raw_worktree)
        self.assertTrue(result["claude"])
        self.assertFalse(result["codex"])
        self.assertEqual(self.codex.read_bytes(), before)
        self.assertIn(str(raw_worktree.resolve()), json.loads(self.claude.read_text())["projects"])
        prune_worktree_trust(raw_worktree)
        self.assertNotIn(str(raw_worktree), json.loads(self.claude.read_text())["projects"])

    def test_codex_home_and_quoted_paths_round_trip(self):
        self.seed_trust()
        custom = self.root / "custom-codex"
        custom.mkdir()
        config = custom / "config.toml"
        config.write_text(self.original_codex)
        worktree = self.repo / 'work "quote" \\ slash'
        before = self.codex.read_bytes()
        with patch.dict(os.environ, {"CODEX_HOME": str(custom)}):
            self.assertTrue(ensure_worktree_trusted(self.repo, worktree)["codex"])
            self.assertEqual(tomllib.loads(config.read_text())["projects"][str(worktree)]["trust_level"], "trusted")
            self.assertTrue(prune_worktree_trust(worktree)["codex"])
        self.assertEqual(self.codex.read_bytes(), before)
        self.assertEqual(config.read_text().rstrip(), self.original_codex.rstrip())

    def test_prune_preserves_user_changes_in_managed_table(self):
        self.seed_trust()
        ensure_worktree_trusted(self.repo, self.worktree)
        with self.codex.open("a") as handle:
            handle.write('custom = "keep"\n')
        before = self.codex.read_bytes()
        self.assertFalse(prune_worktree_trust(self.worktree)["codex"])
        self.assertEqual(self.codex.read_bytes(), before)

    def test_codex_preserves_crlf_formatting_and_is_idempotent(self):
        self.seed_trust()
        original = self.original_codex.replace("\n", "\r\n").encode()
        self.codex.write_bytes(original)
        self.assertTrue(ensure_worktree_trusted(self.repo, self.worktree)["codex"])
        self.assertTrue(self.codex.read_bytes().startswith(original))
        before = self.claude.read_bytes(), self.codex.read_bytes()
        self.assertEqual(ensure_worktree_trusted(self.repo, self.worktree), {"claude": False, "codex": False})
        self.assertEqual((self.claude.read_bytes(), self.codex.read_bytes()), before)
        self.assertTrue(prune_worktree_trust(self.worktree)["codex"])
        self.assertEqual(self.codex.read_bytes().rstrip(), original.rstrip())
        self.assertEqual(prune_worktree_trust(self.worktree), {"claude": False, "codex": False})

    def test_prune_last_managed_entry_after_parent_trust_is_removed(self):
        self.seed_trust()
        ensure_worktree_trusted(self.repo, self.worktree)
        managed = self.codex.read_text().split("# managed-by:pitloop-worktree-trust", 1)[1]
        self.codex.write_text("# managed-by:pitloop-worktree-trust" + managed)
        self.assertTrue(prune_worktree_trust(self.worktree)["codex"])
        self.assertEqual(tomllib.loads(self.codex.read_text()), {})

    def test_marker_inside_user_multiline_string_is_preserved(self):
        self.seed_trust()
        marker = (
            '# managed-by:pitloop-worktree-trust\n'
            f'[projects.{json.dumps(str(self.worktree))}]\ntrust_level = "trusted"\n'
        )
        self.codex.write_text('notes = """\n' + marker + '"""\n' + self.original_codex)
        ensure_worktree_trusted(self.repo, self.worktree)
        before_notes = tomllib.loads(self.codex.read_text())["notes"]
        self.assertTrue(prune_worktree_trust(self.worktree)["codex"])
        self.assertEqual(tomllib.loads(self.codex.read_text())["notes"], before_notes)

    def test_launch_flags_and_headless_modes(self):
        contract = TaskContract(
            task_id="trust-task", project="demo", repo_root=str(self.repo),
            worktree=str(self.worktree), goal="Update demo",
        )
        for restricted, mode in ((False, "auto"), (True, "acceptEdits")):
            with self.subTest(restricted=restricted):
                plan = ClaudeAdapter().build_launch_plan(contract, prompt_text="Do it", restricted=restricted)
                self.assertEqual(plan.argv[plan.argv.index("--permission-mode") + 1], mode)
                self.assertEqual(plan.herdr_args[plan.herdr_args.index("--permission-mode") + 1], mode)
                argv = build_headless_argv(plan)
                self.assertEqual(argv.count("--permission-mode"), 1)
                self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
                self.assertEqual(build_headless_argv(replace(plan, argv=argv)), argv)
                explicit = replace(plan, argv=("claude", "--print", "--permission-mode", "plan", "Do it"))
                self.assertEqual(build_headless_argv(explicit), explicit.argv)
                equals = replace(plan, argv=("claude", "-p", f"--permission-mode={mode}", "Do it"))
                self.assertIn("--permission-mode=bypassPermissions", build_headless_argv(equals))
        flag = "--dangerously-bypass-hook-trust"
        plan = CodexAdapter().build_launch_plan(contract, prompt_text="Do it")
        self.assertIn(flag, plan.argv)
        self.assertIn(flag, plan.herdr_args)
        headless = build_headless_argv(plan)
        self.assertEqual(headless.count(flag), 1)
        self.assertEqual(build_headless_argv(replace(plan, argv=headless)), headless)
        for directory in (self.repo, self.worktree):
            with self.subTest(hooks=directory):
                hooks = directory / ".codex" / "hooks.json"
                hooks.parent.mkdir(parents=True, exist_ok=True)
                hooks.write_text("{}")
                for restricted in (False, True):
                    plan = CodexAdapter().build_launch_plan(contract, prompt_text="Do it", restricted=restricted)
                    self.assertNotIn(flag, plan.argv)
                    self.assertNotIn(flag, plan.herdr_args)
                    self.assertNotIn(flag, build_headless_argv(plan))
                hooks.unlink()

    def test_repo_local_codex_config_prevents_hook_trust_bypass(self):
        contract = TaskContract(
            task_id="trust-task", project="demo", repo_root=str(self.repo),
            worktree=str(self.worktree), goal="Update demo",
        )
        flag = "--dangerously-bypass-hook-trust"
        for directory in (self.repo, self.worktree):
            with self.subTest(config=directory):
                config = directory / ".codex" / "config.toml"
                config.parent.mkdir(parents=True, exist_ok=True)
                config.write_text('[hooks]\ncommand = "demo"\n')
                for restricted in (False, True):
                    plan = CodexAdapter().build_launch_plan(contract, prompt_text="Do it", restricted=restricted)
                    self.assertNotIn(flag, plan.argv)
                    self.assertNotIn(flag, plan.herdr_args)
                    self.assertNotIn(flag, build_headless_argv(plan))
                config.unlink()


if __name__ == "__main__":
    unittest.main()
