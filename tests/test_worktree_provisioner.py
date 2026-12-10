"""Exercise the worktree.toml provisioner against real temporary Git repositories."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from ocx import worktree_provisioner as provisioner
from ocx.worktree import create_worktree, provision_existing_worktree, remove_worktree
from ocx.worktree_provisioner import (
    WorktreeProvisionConfig, allocate_port_offset, load_worktree_config, provision_worktree,
    regenerate_lockfiles_if_needed,
)


class ProvisionerTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve() / "repo-alpha"
        self.root.mkdir()
        environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        environment.update({
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Test Author", "GIT_AUTHOR_EMAIL": "author@example.invalid",
            "GIT_COMMITTER_NAME": "Test Author", "GIT_COMMITTER_EMAIL": "author@example.invalid",
        })
        self.environment = environment
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git("init", "-b", "main")
        self.git("config", "commit.gpgsign", "false")
        (self.root / ".gitignore").write_text(".claude/worktrees/\n", encoding="utf-8")
        (self.root / "README.md").write_text("repo-alpha\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "Initial commit")

    def git(self, *arguments, cwd=None):
        return subprocess.run(
            ["git", "-C", str(cwd or self.root), *arguments], capture_output=True,
            text=True, check=True, env=self.environment,
        )

    def write_config(self, text, name="worktree.toml"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def write_file(self, relative, text="data\n"):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def tree(self, base):
        return {
            str(path.relative_to(base)) for path in base.rglob("*")
            if ".git" not in path.relative_to(base).parts
        }

    def port_offset(self, worktree):
        text = (worktree / ".pitloop-ports.env").read_text(encoding="utf-8")
        return int(text.splitlines()[0].split("=")[1])


class LoaderTests(ProvisionerTestCase):
    def test_absent_config_returns_none(self):
        self.assertIsNone(load_worktree_config(self.root))

    def test_root_config_wins_over_fallback(self):
        self.write_config('port_base = 1000\n', ".pitloop/worktree.toml")
        self.assertEqual(load_worktree_config(self.root).port_base, 1000)
        self.write_config('port_base = 2000\n')
        self.assertEqual(load_worktree_config(self.root).port_base, 2000)

    def test_full_schema_and_defaults(self):
        self.write_config(
            'env_links = [".env"]\ncache_links = [".venv"]\ncache_copies = ["node_modules"]\n'
            'port_base = 8000\nport_stride = 5\nport_env_file = "ports/p.env"\n'
            'lockfiles = ["uv.lock"]\nregenerate_cmd = "uv lock"\n'
        )
        config = load_worktree_config(self.root)
        self.assertEqual(config.env_links, (".env",))
        self.assertEqual(config.cache_copies, ("node_modules",))
        self.assertEqual((config.port_base, config.port_stride), (8000, 5))
        self.assertEqual(config.port_env_file, "ports/p.env")
        self.assertEqual(WorktreeProvisionConfig().port_stride, 10)

    def test_invalid_values_raise(self):
        for text in ('port_stride = 0', 'port_base = -1', 'port_base = "8000"',
                     'env_links = ".env"', 'bogus = 1', 'port_base = ='):
            with self.subTest(text=text):
                self.write_config(text + "\n")
                with self.assertRaises(ValueError):
                    load_worktree_config(self.root)

    def test_unsafe_paths_rejected_in_every_field(self):
        for field in ("env_links", "cache_links", "cache_copies", "lockfiles"):
            for bad in ("../secret.env", "/etc/passwd", ".git/config", ".GIT/config", "a/../../b",
                        ".git", "", "."):
                with self.subTest(field=field, bad=bad):
                    with self.assertRaises(ValueError):
                        WorktreeProvisionConfig(**{field: (bad,)})
        with self.assertRaises(ValueError):
            WorktreeProvisionConfig(port_env_file="../ports.env")


class CreateWorktreeTests(ProvisionerTestCase):
    def test_absent_config_creates_no_extra_files(self):
        path, branch, base = create_worktree(self.root, "task-a")
        self.assertEqual(self.tree(path), {".gitignore", "README.md"})
        self.assertEqual(branch, "ocx/task-a")
        self.assertEqual(len(base), 40)

    def test_env_links(self):
        self.write_file(".env", "A=1\n")
        self.write_file("sub/.env", "B=2\n")
        self.write_config('env_links = [".env", "sub/.env", "missing.env"]\n')
        path, _, _ = create_worktree(self.root, "task-a")
        for relative, content in ((".env", "A=1\n"), ("sub/.env", "B=2\n")):
            link = path / relative
            self.assertTrue(link.is_symlink())
            self.assertEqual(Path(os.readlink(link)), self.root / relative)
            self.assertEqual(link.read_text(encoding="utf-8"), content)
        self.assertFalse((path / "missing.env").exists())
        self.assertFalse((path / "missing.env").is_symlink())

    def test_provision_false_skips_provisioning(self):
        self.write_file(".env")
        self.write_config('env_links = [".env"]\nport_base = 8000\n')
        path, _, _ = create_worktree(self.root, "task-a", provision=False)
        self.assertEqual(self.tree(path), {".gitignore", "README.md"})

    def test_existing_target_never_overwritten(self):
        self.write_file(".env", "SOURCE\n")
        self.git("add", "-f", ".env")
        self.git("commit", "-m", "track env")
        self.write_file(".env", "SOURCE-CHANGED\n")
        self.write_config('env_links = [".env"]\n')
        path, _, _ = create_worktree(self.root, "task-a")
        self.assertFalse((path / ".env").is_symlink())
        self.assertEqual((path / ".env").read_text(encoding="utf-8"), "SOURCE\n")
        receipt = provision_existing_worktree(self.root, path, "task-a")
        self.assertEqual(receipt["linked_env"], [])
        self.assertEqual(receipt["skipped"][0]["reason"], "target_exists")

    def test_traversal_in_config_fails_before_creating_worktree(self):
        (self.root.parent / "secret.env").write_text("S\n", encoding="utf-8")
        for bad in ("../secret.env", "/etc/passwd", ".git/config"):
            with self.subTest(bad=bad):
                self.write_config(f'env_links = ["{bad}"]\n')
                with self.assertRaises(ValueError):
                    create_worktree(self.root, "task-a")
                self.assertFalse((self.root / ".claude" / "worktrees" / "task-a").exists())
                self.assertEqual(self.git("branch", "--list", "ocx/task-a").stdout.strip(), "")

    def test_symlinked_parent_escape_rejected_without_side_effects(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "x.env").write_text("X\n", encoding="utf-8")
        os.symlink(outside, self.root / "link")
        self.write_file("ok.env")
        config = WorktreeProvisionConfig(env_links=("ok.env", "link/x.env"))
        worktree = self.root.parent / "wt"
        worktree.mkdir()
        with self.assertRaises(ValueError):
            provision_worktree(self.root, worktree, "task-a", config=config)
        self.assertEqual(list(worktree.iterdir()), [])

    def test_receipt_is_json_serializable(self):
        self.write_file(".env")
        self.write_config('env_links = [".env"]\nport_base = 8000\nlockfiles = ["uv.lock"]\n')
        path, _, _ = create_worktree(self.root, "task-a")
        receipt = provision_existing_worktree(self.root, path, "task-a")
        parsed = json.loads(json.dumps(receipt))
        self.assertTrue(parsed["configured"])
        self.assertEqual(parsed["lockfiles"], ["uv.lock"])

    def test_unconfigured_receipt(self):
        path, _, _ = create_worktree(self.root, "task-a")
        self.assertEqual(provision_existing_worktree(self.root, path, "task-a"), {
            "configured": False, "linked_env": [], "linked_caches": [],
            "copied_caches": [], "skipped": [], "ports": None,
        })


class CacheTests(ProvisionerTestCase):
    def test_cache_links_and_copies(self):
        self.write_file(".venv/bin/tool", "tool\n")
        self.write_file("node_modules/pkg/index.js", "js\n")
        self.write_config(
            'cache_links = [".venv", "absent_dir"]\ncache_copies = ["node_modules"]\n'
        )
        path, _, _ = create_worktree(self.root, "task-a")
        self.assertTrue((path / ".venv").is_symlink())
        self.assertEqual((path / ".venv" / "bin" / "tool").read_text(encoding="utf-8"), "tool\n")
        self.assertFalse((path / "node_modules").is_symlink())
        copied = path / "node_modules" / "pkg" / "index.js"
        self.assertEqual(copied.read_text(encoding="utf-8"), "js\n")
        copied.write_text("changed\n", encoding="utf-8")  # the copy is independent
        self.assertEqual(
            (self.root / "node_modules/pkg/index.js").read_text(encoding="utf-8"), "js\n")
        self.assertFalse((path / "absent_dir").is_symlink())

    def test_cow_failure_falls_back_to_copytree(self):
        self.write_file("cache/a/b.txt", "b\n")
        worktree = self.root.parent / "wt"
        worktree.mkdir()
        failed = subprocess.CompletedProcess(["cp"], 1, "", "clonefile failed")
        config = WorktreeProvisionConfig(cache_copies=("cache",))
        with patch.object(provisioner.sys, "platform", "darwin"), \
                patch.object(provisioner.subprocess, "run", return_value=failed) as run, \
                patch.object(provisioner.shutil, "copytree",
                             wraps=provisioner.shutil.copytree) as copytree:
            receipt = provision_worktree(self.root, worktree, "task-a", config=config)
        self.assertEqual(run.call_args.args[0][:2], ["cp", "-cR"])
        self.assertEqual(copytree.call_args_list[0].args, (self.root / "cache", worktree / "cache"))
        self.assertEqual(receipt["copied_caches"], [{"path": "cache", "method": "copy"}])
        self.assertEqual((worktree / "cache/a/b.txt").read_text(encoding="utf-8"), "b\n")

    def test_cow_partial_copy_is_discarded_before_fallback(self):
        self.write_file("cache/a.txt", "a\n")
        worktree = self.root.parent / "wt"
        worktree.mkdir()

        def partial(command, **_):
            Path(command[-1]).mkdir()
            (Path(command[-1]) / "stale.txt").write_text("stale", encoding="utf-8")
            return subprocess.CompletedProcess(command, 1, "", "partial")

        with patch.object(provisioner.sys, "platform", "darwin"), \
                patch.object(provisioner.subprocess, "run", side_effect=partial):
            provision_worktree(self.root, worktree, "task-a",
                               config=WorktreeProvisionConfig(cache_copies=("cache",)))
        self.assertEqual(sorted(p.name for p in (worktree / "cache").iterdir()), ["a.txt"])

    def test_cow_success_reports_cow(self):
        self.write_file("cache.bin", "x")
        worktree = self.root.parent / "wt"
        worktree.mkdir()

        def clone(command, **_):
            Path(command[-1]).write_text("x", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(provisioner.sys, "platform", "darwin"), \
                patch.object(provisioner.subprocess, "run", side_effect=clone):
            receipt = provision_worktree(self.root, worktree, "task-a",
                                         config=WorktreeProvisionConfig(cache_copies=("cache.bin",)))
        self.assertEqual(receipt["copied_caches"], [{"path": "cache.bin", "method": "cow"}])

    def test_copy_file_and_existing_target_skipped(self):
        self.write_file("one.cache", "one\n")
        self.write_file("two.cache", "two\n")
        worktree = self.root.parent / "wt"
        worktree.mkdir()
        (worktree / "two.cache").write_text("keep\n", encoding="utf-8")
        config = WorktreeProvisionConfig(cache_copies=("one.cache", "two.cache"))
        receipt = provision_worktree(self.root, worktree, "task-a", config=config)
        self.assertEqual((worktree / "one.cache").read_text(encoding="utf-8"), "one\n")
        self.assertEqual((worktree / "two.cache").read_text(encoding="utf-8"), "keep\n")
        self.assertEqual(receipt["skipped"], [
            {"kind": "cache_copy", "path": "two.cache", "reason": "target_exists"}])

    def test_copy_of_directory_containing_worktree_is_skipped(self):
        self.write_file(".claude/settings.json", "{}\n")
        path, _, _ = create_worktree(self.root, "task-a", provision=False)
        config = WorktreeProvisionConfig(cache_copies=(".claude",))
        receipt = provision_worktree(self.root, path, "task-a", config=config)
        self.assertEqual(receipt["copied_caches"], [])
        self.assertEqual(receipt["skipped"][0]["reason"], "worktree_inside_source")
        self.assertFalse((path / ".claude").exists())


class PortTests(ProvisionerTestCase):
    def test_three_worktrees_get_distinct_offsets_and_slots_are_reused(self):
        self.write_config('port_base = 8000\nport_stride = 10\n')
        first, _, _ = create_worktree(self.root, "task-a")
        second, branch2, _ = create_worktree(self.root, "task-b")
        third, _, _ = create_worktree(self.root, "task-c")
        self.assertEqual([self.port_offset(p) for p in (first, second, third)], [0, 10, 20])
        self.assertEqual(
            (second / ".pitloop-ports.env").read_text(encoding="utf-8"),
            "PORT_OFFSET=10\nPORT_BASE=8000\nAPP_PORT=8010\n",
        )
        remove_worktree(self.root, second, branch=branch2, force=True)
        fourth, _, _ = create_worktree(self.root, "task-d")
        self.assertEqual(self.port_offset(fourth), 10)
        self.assertEqual(self.port_offset(third), 20)

    def test_allocation_receipt_and_idempotence(self):
        config = WorktreeProvisionConfig(port_base=9000, port_stride=5)
        worktree = self.root.parent / "wt"
        worktree.mkdir()
        other = self.root.parent / "other"
        other.mkdir()
        (other / ".pitloop-ports.env").write_text("PORT_OFFSET=0\n", encoding="utf-8")
        first = allocate_port_offset(self.root, worktree, config, active_worktrees=[other, worktree])
        self.assertEqual(first, {
            "slot": 1, "port_offset": 5, "port_base": 9000, "app_port": 9005,
            "env_file": str(worktree / ".pitloop-ports.env"),
        })
        again = allocate_port_offset(self.root, worktree, config, active_worktrees=[other])
        self.assertEqual(again, first)

    def test_existing_offset_that_collides_is_reassigned(self):
        config = WorktreeProvisionConfig(port_base=9000)
        worktree = self.root.parent / "wt"
        worktree.mkdir()
        other = self.root.parent / "other"
        other.mkdir()
        for directory in (worktree, other):
            (directory / ".pitloop-ports.env").write_text("PORT_OFFSET=0\n", encoding="utf-8")
        result = allocate_port_offset(self.root, worktree, config, active_worktrees=[other])
        self.assertEqual(result["port_offset"], 10)

    def test_port_range_overflow_raises(self):
        config = WorktreeProvisionConfig(port_base=65530, port_stride=10)
        worktree = self.root.parent / "wt"
        worktree.mkdir()
        other = self.root.parent / "other"
        other.mkdir()
        (other / ".pitloop-ports.env").write_text("PORT_OFFSET=0\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            allocate_port_offset(self.root, worktree, config, active_worktrees=[other])
        self.assertFalse((worktree / ".pitloop-ports.env").exists())

    def test_no_ports_when_port_base_is_zero(self):
        self.write_config('env_links = []\n')
        path, _, _ = create_worktree(self.root, "task-a")
        self.assertFalse((path / ".pitloop-ports.env").exists())

    def test_custom_env_file_creates_parent_directory(self):
        config = WorktreeProvisionConfig(port_base=7000, port_env_file="config/ports.env")
        worktree = self.root.parent / "wt"
        worktree.mkdir()
        receipt = provision_worktree(self.root, worktree, "task-a", config=config, active_worktrees=[])
        self.assertTrue((worktree / "config" / "ports.env").is_file())
        self.assertEqual(receipt["ports"]["app_port"], 7000)
        self.assertEqual([p.name for p in (worktree / "config").iterdir()], ["ports.env"])


class RegenerateTests(ProvisionerTestCase):
    def config(self, **overrides):
        values = {"lockfiles": ("uv.lock", "web/package-lock.json"),
                  "regenerate_cmd": "uv lock --upgrade-package 'a b'"}
        values.update(overrides)
        return WorktreeProvisionConfig(**values)

    def test_skips_without_matching_change(self):
        runner = MagicMock()
        cases = (
            {"config": None}, {"config": self.config(lockfiles=())},
            {"config": self.config(regenerate_cmd="")},
            {"config": self.config(), "changed_paths": ["README.md", "../uv.lock"]},
        )
        for case in cases:
            with self.subTest(case=case):
                result = regenerate_lockfiles_if_needed(
                    self.root, runner=runner, repo_root=self.root.parent, **case)
                self.assertEqual(result, {"ran": False, "reason": "no_lockfile_change", "matched": []})
        runner.assert_not_called()

    def test_runs_argv_without_shell_in_worktree(self):
        runner = MagicMock(return_value=subprocess.CompletedProcess([], 0, "locked\n", ""))
        result = regenerate_lockfiles_if_needed(
            self.root, config=self.config(), runner=runner, timeout_sec=7,
            changed_paths=["./uv.lock", "src/x.py", "web//package-lock.json", "uv.lock"],
        )
        self.assertEqual(result["matched"], ["uv.lock", "web/package-lock.json"])
        self.assertEqual((result["ran"], result["ok"], result["returncode"]), (True, True, 0))
        self.assertEqual(result["stdout"], "locked\n")
        args, kwargs = runner.call_args
        self.assertEqual(args[0], ["uv", "lock", "--upgrade-package", "a b"])
        self.assertEqual(kwargs["cwd"], str(self.root))
        self.assertEqual(kwargs["timeout"], 7)
        self.assertFalse(kwargs.get("shell", False))

    def test_nonzero_exit_reported(self):
        runner = MagicMock(return_value=subprocess.CompletedProcess([], 2, "", "boom\n"))
        result = regenerate_lockfiles_if_needed(
            self.root, config=self.config(), runner=runner, changed_paths=["uv.lock"])
        self.assertEqual((result["ran"], result["ok"], result["returncode"]), (True, False, 2))
        self.assertEqual(result["stderr"], "boom\n")

    def test_timeout_and_missing_binary_reported(self):
        for error, expected in ((subprocess.TimeoutExpired(["uv"], 1), "timed_out"),
                                (FileNotFoundError("uv"), "stderr")):
            with self.subTest(error=type(error).__name__):
                runner = MagicMock(side_effect=error)
                result = regenerate_lockfiles_if_needed(
                    self.root, config=self.config(), runner=runner, changed_paths=["uv.lock"])
                self.assertTrue(result["ran"])
                self.assertFalse(result["ok"])
                self.assertIsNone(result["returncode"])
                self.assertIn(expected, result)

    def test_loads_config_from_repo_root_and_runs_real_command(self):
        self.write_config('lockfiles = ["uv.lock"]\nregenerate_cmd = "git rev-parse --is-inside-work-tree"\n')
        result = regenerate_lockfiles_if_needed(
            self.root, repo_root=self.root, changed_paths=["uv.lock"])
        self.assertEqual((result["ok"], result["stdout"].strip()), (True, "true"))


if __name__ == "__main__":
    unittest.main()
