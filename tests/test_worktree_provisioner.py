"""Exercise the worktree.toml provisioner against real temporary Git repositories."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from ocx import worktree_provisioner as provisioner
from ocx.dag import MergeQueueError, run_wave_merge_queue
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
        self.assertFalse(config.copy_env_example)
        self.assertTrue(config.clean_requires_merged)

    def test_portable_profile_aliases_provision_env_and_ports(self):
        self.write_file(".env", "LOCAL=1\n")
        self.write_file(".env.example", "EXAMPLE=1\n")
        self.write_config(
            'link_local_env = [".env"]\nport_slot_base = 8000\nport_slot_stride = 7\n'
            'copy_env_example = true\nclean_requires_merged = false\n'
        )
        config = load_worktree_config(self.root)
        self.assertEqual(config.env_links, (".env",))
        self.assertEqual((config.port_base, config.port_stride), (8000, 7))
        self.assertTrue(config.copy_env_example)
        self.assertFalse(config.clean_requires_merged)
        first, _, _ = create_worktree(self.root, "task-a")
        second, _, _ = create_worktree(self.root, "task-b")
        self.assertTrue((first / ".env").is_symlink())
        self.assertEqual((first / ".env").read_text(encoding="utf-8"), "LOCAL=1\n")
        self.assertEqual([self.port_offset(p) for p in (first, second)], [0, 7])

    def test_alias_and_canonical_duplicates_are_rejected(self):
        for alias, canonical, value in (
            ("link_local_env", "env_links", '[".env"]'),
            ("port_slot_base", "port_base", "8000"),
            ("port_slot_stride", "port_stride", "7"),
        ):
            with self.subTest(alias=alias):
                self.write_config(f"{alias} = {value}\n{canonical} = {value}\n")
                with self.assertRaisesRegex(ValueError, f"{alias} and {canonical}"):
                    load_worktree_config(self.root)

    def test_optional_flags_require_booleans(self):
        for field in ("copy_env_example", "clean_requires_merged"):
            for value in (0, 1, "true", None, []):
                with self.subTest(field=field, value=value):
                    with self.assertRaisesRegex(ValueError, f"{field}: expected a boolean"):
                        WorktreeProvisionConfig(**{field: value})

    def test_unknown_key_with_aliases_is_still_rejected(self):
        self.write_config('link_local_env = [".env"]\ncopy_env_examples = true\n')
        with self.assertRaisesRegex(ValueError, "unknown worktree.toml keys: copy_env_examples"):
            load_worktree_config(self.root)

    def test_alias_values_keep_canonical_validation(self):
        for text in ('link_local_env = ["../secret.env"]', 'link_local_env = [".git/config"]',
                     'port_slot_base = true', 'port_slot_base = 65536', 'port_slot_stride = 0'):
            with self.subTest(text=text):
                self.write_config(text + "\n")
                with self.assertRaises(ValueError):
                    load_worktree_config(self.root)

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
        self.assertEqual(branch, "pitloop/task-a")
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
                self.assertEqual(self.git("branch", "--list", "pitloop/task-a").stdout.strip(), "")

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


class EnvExampleTests(ProvisionerTestCase):
    def test_copy_and_reprovision_preserve_existing_env(self):
        self.write_file(".env.example", "EXAMPLE=1\n")
        self.write_config('copy_env_example = true\n')
        path, _, _ = create_worktree(self.root, "task-a", provision=False)
        receipt = provision_existing_worktree(self.root, path, "task-a")
        self.assertTrue(receipt["copied_env_example"])
        self.assertFalse((path / ".env").is_symlink())
        self.assertEqual((path / ".env").read_text(encoding="utf-8"), "EXAMPLE=1\n")
        (path / ".env").write_text("KEEP=1\n", encoding="utf-8")
        receipt = provision_existing_worktree(self.root, path, "task-a")
        self.assertFalse(receipt["copied_env_example"])
        self.assertEqual((path / ".env").read_text(encoding="utf-8"), "KEEP=1\n")
        self.assertEqual((self.root / ".env.example").read_text(encoding="utf-8"), "EXAMPLE=1\n")

    def test_existing_env_link_is_preserved(self):
        self.write_file(".env", "LOCAL=1\n")
        self.write_file(".env.example", "EXAMPLE=1\n")
        self.write_config('env_links = [".env"]\ncopy_env_example = true\n')
        path, _, _ = create_worktree(self.root, "task-a", provision=False)
        receipt = provision_existing_worktree(self.root, path, "task-a")
        self.assertEqual(receipt["linked_env"], [".env"])
        self.assertFalse(receipt["copied_env_example"])
        self.assertTrue((path / ".env").is_symlink())
        self.assertEqual((path / ".env").read_text(encoding="utf-8"), "LOCAL=1\n")

    def test_missing_env_link_falls_back_to_example(self):
        self.write_file(".env.example", "EXAMPLE=1\n")
        self.write_config('env_links = [".env"]\ncopy_env_example = true\n')
        path, _, _ = create_worktree(self.root, "task-a")
        self.assertEqual((path / ".env").read_text(encoding="utf-8"), "EXAMPLE=1\n")

    def test_missing_example_and_disabled_copy_create_no_env(self):
        self.write_config('copy_env_example = true\n')
        first, _, _ = create_worktree(self.root, "task-a")
        self.assertFalse((first / ".env").exists())
        self.write_file(".env.example")
        self.write_config('copy_env_example = false\n')
        second, _, _ = create_worktree(self.root, "task-b")
        self.assertFalse((second / ".env").exists())

    def test_dangling_target_symlink_is_preserved(self):
        self.write_file(".env.example", "EXAMPLE=1\n")
        path, _, _ = create_worktree(self.root, "task-a", provision=False)
        missing = self.root.parent / "missing.env"
        os.symlink(missing, path / ".env")
        receipt = provision_worktree(
            self.root, path, "task-a", config=WorktreeProvisionConfig(copy_env_example=True))
        self.assertFalse(receipt["copied_env_example"])
        self.assertEqual(Path(os.readlink(path / ".env")), missing)
        self.assertFalse(missing.exists())


class MergeQueueProvisionTests(ProvisionerTestCase):
    def test_two_queue_runs_provision_links_without_port_file_or_false_dirty(self):
        self.write_file(".gitignore", ".claude/worktrees/\n.env\n.venv\n")
        self.write_config('env_links = [".env"]\ncache_links = [".venv"]\nport_base = 8000\n')
        self.git("add", ".gitignore", "worktree.toml")
        self.git("commit", "-m", "configure provisioning")
        base = self.git("rev-parse", "HEAD").stdout.strip()
        self.write_file(".env", "LOCAL=1\n")
        self.write_file(".venv/bin/tool", "tool\n")
        check = "test -L .env && test -L .venv && test ! -e .pitloop-ports.env"

        for task_id in ("task-a", "task-b"):
            with self.subTest(task_id=task_id):
                self.write_file(f"{task_id}.txt", task_id)
                self.git("add", f"{task_id}.txt")
                self.git("commit", "-m", f"add {task_id}")
                candidate = self.git("rev-parse", "HEAD").stdout.strip()
                report = run_wave_merge_queue(
                    self.root, wave_branch="wave/links", base_ref=base,
                    task_candidates=[(task_id, candidate, check)],
                    # Provisioning fixture: no task store; admission authority is explicit.
                    admission_fn=lambda tid, sha: (True, "provisioning fixture candidate"),
                )
                self.assertEqual(report.merged_tasks, (task_id,))
                queue = Path(report.worktree_path)
                self.assertEqual(queue.name, "_queue-wave-links")
                self.assertTrue((queue / ".env").is_symlink())
                self.assertTrue((queue / ".venv").is_symlink())
                self.assertFalse((queue / ".pitloop-ports.env").exists())
                self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all",
                                          cwd=queue).stdout, "")
        self.assertTrue((queue / "task-a.txt").is_file())
        self.assertTrue((queue / "task-b.txt").is_file())
        (queue / "unexpected.txt").write_text("untracked\n", encoding="utf-8")
        with self.assertRaisesRegex(MergeQueueError, "uncommitted changes"):
            run_wave_merge_queue(self.root, wave_branch="wave/links", base_ref=base,
                                 task_candidates=[])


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
    def test_port_allocation_can_be_disabled_without_disabling_links(self):
        self.write_file(".env", "LOCAL=1\n")
        worktree = self.root.parent / "wt"
        worktree.mkdir()
        with patch.object(provisioner, "allocate_port_offset") as allocate:
            receipt = provision_worktree(
                self.root, worktree, "queue", allocate_ports=False,
                config=WorktreeProvisionConfig(env_links=(".env",), port_base=8000),
            )
        allocate.assert_not_called()
        self.assertEqual(receipt["linked_env"], [".env"])
        self.assertIsNone(receipt["ports"])
        self.assertFalse((worktree / ".pitloop-ports.env").exists())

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


class AutoExcludeTests(ProvisionerTestCase):
    def status(self, cwd):
        return self.git("status", "--porcelain", "--untracked-files=all", cwd=cwd).stdout

    def exclude_text(self):
        return (self.root / ".git" / "info" / "exclude").read_text(encoding="utf-8")

    def test_trailing_slash_gitignore_does_not_leave_symlink_untracked(self):
        (self.root / ".gitignore").write_text(".claude/worktrees/\n.venv/\n", encoding="utf-8")
        self.git("commit", "-am", "ignore venv dir")
        self.write_file(".venv/bin/tool", "tool\n")
        self.write_config('cache_links = [".venv"]\nport_base = 8000\n')
        path, _, _ = create_worktree(self.root, "task-a")
        self.assertTrue((path / ".venv").is_symlink())
        self.assertTrue((path / ".pitloop-ports.env").is_file())
        self.assertEqual(self.status(path), "")

    def test_symlink_is_untracked_without_exclude_proving_the_fix_matters(self):
        (self.root / ".gitignore").write_text(".claude/worktrees/\n.venv/\n", encoding="utf-8")
        self.git("commit", "-am", "ignore venv dir")
        self.write_file(".venv/bin/tool", "tool\n")
        worktree = self.root.parent / "bare-wt"
        self.git("worktree", "add", "-b", "bare", str(worktree))
        os.symlink(self.root / ".venv", worktree / ".venv")
        self.assertIn(".venv", self.status(worktree))

    def test_nested_paths_and_all_provision_kinds_are_excluded(self):
        self.write_file(".env", "A=1\n")
        self.write_file("web/node_modules/pkg/index.js", "js\n")
        self.write_file(".uv-cache/x", "x\n")
        self.write_config(
            'env_links = [".env"]\ncache_links = ["web/node_modules"]\n'
            'cache_copies = [".uv-cache"]\nport_base = 8000\n')
        path, _, _ = create_worktree(self.root, "task-a")
        text = self.exclude_text()
        for pattern in ("/.env", "/web/node_modules", "/.uv-cache", "/.pitloop-ports.env"):
            self.assertIn(pattern + "\n", text)
        self.assertEqual(self.status(path), "")

    def test_block_is_idempotent_and_preserves_user_entries(self):
        info = self.root / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "exclude").write_text("# mine\nscratch.txt", encoding="utf-8")
        self.write_file(".venv/bin/tool", "tool\n")
        self.write_file("other/cache/f", "f\n")
        self.write_config('cache_links = [".venv", "other/cache"]\n')
        create_worktree(self.root, "task-a")
        first = self.exclude_text()
        create_worktree(self.root, "task-b")
        second = self.exclude_text()
        self.assertEqual(first, second)
        self.assertTrue(second.startswith("# mine\nscratch.txt\n"))
        self.assertEqual(second.count("# managed-by:pitloop-provisioner\n"), 1)
        self.assertEqual(second.count("/.venv\n"), 1)

    def test_existing_block_entries_are_kept_when_new_paths_are_added(self):
        self.write_file(".venv/bin/tool", "tool\n")
        self.write_config('cache_links = [".venv"]\n')
        create_worktree(self.root, "task-a")
        self.write_file("extra/dir/f", "f\n")
        self.write_config('cache_links = [".venv", "extra/dir"]\n')
        create_worktree(self.root, "task-b")
        text = self.exclude_text()
        self.assertIn("/.venv\n", text)
        self.assertIn("/extra/dir\n", text)
        self.assertEqual(text.count("# managed-by:pitloop-provisioner\n"), 1)

    def test_nothing_provisioned_writes_no_exclude_block(self):
        self.write_config('cache_links = ["missing"]\n')
        create_worktree(self.root, "task-a")
        exclude = self.root / ".git" / "info" / "exclude"
        self.assertNotIn("managed-by", exclude.read_text(encoding="utf-8") if exclude.exists() else "")

    def test_exclude_failure_never_fails_provisioning(self):
        self.write_file(".venv/bin/tool", "tool\n")
        worktree = self.root.parent / "wt"
        worktree.mkdir()
        receipt = provision_worktree(self.root, worktree, "t",
                                     config=WorktreeProvisionConfig(cache_links=(".venv",)))
        self.assertEqual(receipt["linked_caches"], [".venv"])
        self.assertIn("exclude_error", receipt)


class WorktreeErgonomicsTests(ProvisionerTestCase):
    def test_new_keys_default_off_and_require_booleans(self):
        config = WorktreeProvisionConfig()
        self.assertFalse(config.shared_uv_cache)
        self.assertFalse(config.copy_git_identity)
        for key in ("shared_uv_cache", "copy_git_identity"):
            self.write_config(f'{key} = "yes"\n')
            with self.assertRaises(ValueError):
                load_worktree_config(self.root)
        self.write_config("shared_uv_cache = true\ncopy_git_identity = true\n")
        loaded = load_worktree_config(self.root)
        self.assertTrue(loaded.shared_uv_cache and loaded.copy_git_identity)

    def test_shared_uv_cache_is_exported_in_port_env_file(self):
        shared = self.root.parent / "shared-uv"
        self.write_config("port_base = 8000\nshared_uv_cache = true\n")
        with patch.dict(os.environ, {"UV_CACHE_DIR": str(shared)}):
            path, _, _ = create_worktree(self.root, "task-a")
        text = (path / ".pitloop-ports.env").read_text(encoding="utf-8")
        self.assertIn(f"UV_CACHE_DIR={shared}\n", text)
        self.assertTrue(text.startswith("PORT_OFFSET=0\n"))
        self.assertTrue(shared.is_dir())

    def test_shared_uv_cache_without_ports_writes_env_file_and_defaults_to_home_cache(self):
        self.write_config("shared_uv_cache = true\n")
        env = {k: v for k, v in os.environ.items() if k != "UV_CACHE_DIR"}
        env["HOME"] = str(self.root.parent / "home")
        with patch.dict(os.environ, env, clear=True):
            path, _, _ = create_worktree(self.root, "task-a")
        text = (path / ".pitloop-ports.env").read_text(encoding="utf-8")
        self.assertIn("pitloop/uv-cache", text)
        self.assertNotIn("PORT_OFFSET", text)

    def test_default_off_leaves_port_file_unchanged(self):
        self.write_config("port_base = 8000\n")
        path, _, _ = create_worktree(self.root, "task-a")
        self.assertEqual((path / ".pitloop-ports.env").read_text(encoding="utf-8"),
                         "PORT_OFFSET=0\nPORT_BASE=8000\nAPP_PORT=8000\n")

    def use_global_identity(self, name="Synthetic Person", email="person@example.invalid"):
        global_config = self.root.parent / "global.gitconfig"
        global_config.write_text(f"[user]\n\tname = {name}\n\temail = {email}\n", encoding="utf-8")
        self.environment["GIT_CONFIG_GLOBAL"] = str(global_config)
        patcher = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def local(self, key, cwd=None):
        found = subprocess.run(["git", "-C", str(cwd or self.root), "config", "--local", "--get", key],
                               capture_output=True, text=True, env=self.environment)
        return found.stdout.strip() if found.returncode == 0 else None

    def worktree_config_extension(self, cwd=None):
        found = subprocess.run(["git", "-C", str(cwd or self.root), "config", "--get",
                                "extensions.worktreeConfig"],
                               capture_output=True, text=True, env=self.environment)
        return found.stdout.strip() if found.returncode == 0 else None

    def test_copy_git_identity_copies_to_local_config_without_enabling_extension(self):
        self.use_global_identity()
        self.write_config("copy_git_identity = true\n")
        path, _, _ = create_worktree(self.root, "task-a")
        self.assertEqual(self.local("user.name", path), "Synthetic Person")
        self.assertEqual(self.local("user.email", path), "person@example.invalid")
        self.assertIsNone(self.worktree_config_extension())
        self.assertIsNone(self.worktree_config_extension(path))

    def test_copy_git_identity_does_not_enable_extension_with_core_worktree(self):
        self.use_global_identity()
        other = self.root.parent / "repo-core-worktree"
        other.mkdir()
        self.git("init", "-b", "main", cwd=other)
        self.git("config", "core.worktree", str(other), cwd=other)
        result = provisioner._copy_git_identity(other)
        self.assertEqual(sorted(result["copied"]), ["user.email", "user.name"])
        self.assertEqual(self.local("user.name", other), "Synthetic Person")
        self.assertIsNone(self.worktree_config_extension(other))

    def test_copy_git_identity_keeps_values_already_set_locally(self):
        self.use_global_identity()
        self.git("config", "user.name", "Local Person")
        result = provisioner._copy_git_identity(self.root)
        self.assertEqual(result["kept"], ["user.name"])
        self.assertEqual(result["copied"], ["user.email"])
        self.assertEqual(self.local("user.name"), "Local Person")
        self.assertEqual(self.local("user.email"), "person@example.invalid")

    def test_copy_git_identity_uses_worktree_scope_only_when_user_enabled_it(self):
        self.use_global_identity()
        self.git("config", "extensions.worktreeConfig", "true")
        self.write_config("copy_git_identity = true\n")
        path, _, _ = create_worktree(self.root, "task-a")
        scoped = subprocess.run(["git", "-C", str(path), "config", "--worktree", "--get", "user.name"],
                                capture_output=True, text=True, env=self.environment)
        self.assertEqual(scoped.stdout.strip(), "Synthetic Person")
        self.assertIsNone(self.local("user.name"))
        self.assertEqual(self.worktree_config_extension(), "true")

    def test_copy_git_identity_without_identity_is_a_noop(self):
        result = provisioner._copy_git_identity(self.root)
        self.assertEqual(result["copied"], [])
        self.assertIsNone(self.worktree_config_extension())

    def test_copy_git_identity_off_by_default(self):
        self.use_global_identity()
        self.write_config('env_links = [".env"]\n')
        path, _, _ = create_worktree(self.root, "task-a")
        self.assertIsNone(self.local("user.name", path))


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


class ResolvedPathSafetyTests(ProvisionerTestCase):
    def setUp(self):
        super().setUp()
        self.outside = self.root.parent / "outside"
        self.outside.mkdir()
        (self.outside / "secret").write_text("SECRET\n", encoding="utf-8")
        self.worktree = self.root.parent / "wt"
        self.worktree.mkdir()

    def assert_rejected(self, config):
        with self.assertRaises(ValueError):
            provision_worktree(self.root, self.worktree, "task-a", config=config,
                               active_worktrees=[])
        self.assertEqual(list(self.worktree.iterdir()), [])

    def test_source_symlink_to_outside_file_rejected(self):
        os.symlink(self.outside / "secret", self.root / ".env")
        self.write_file("ok.env")
        self.assert_rejected(WorktreeProvisionConfig(env_links=("ok.env", ".env")))

    def test_example_source_escape_rejected_before_links_are_created(self):
        self.write_file("ok.env")
        os.symlink(self.outside / "secret", self.root / ".env.example")
        self.assert_rejected(WorktreeProvisionConfig(env_links=("ok.env",), copy_env_example=True))

    def test_example_source_into_git_rejected_before_links_are_created(self):
        self.write_file("ok.env")
        os.symlink(self.root / ".git/config", self.root / ".env.example")
        self.assert_rejected(WorktreeProvisionConfig(env_links=("ok.env",), copy_env_example=True))

    def test_example_symlink_inside_root_is_copied(self):
        self.write_file("templates/example.env", "EXAMPLE=1\n")
        os.symlink(self.root / "templates/example.env", self.root / ".env.example")
        receipt = provision_worktree(
            self.root, self.worktree, "task-a", config=WorktreeProvisionConfig(copy_env_example=True))
        self.assertTrue(receipt["copied_env_example"])
        self.assertFalse((self.worktree / ".env").is_symlink())
        self.assertEqual((self.worktree / ".env").read_text(encoding="utf-8"), "EXAMPLE=1\n")

    def test_source_symlink_to_outside_directory_rejected_for_every_kind(self):
        os.symlink(self.outside, self.root / "cache")
        for field in ("env_links", "cache_links", "cache_copies"):
            with self.subTest(field=field):
                self.assert_rejected(WorktreeProvisionConfig(**{field: ("cache",)}))

    def test_source_symlink_to_root_itself_rejected(self):
        os.symlink(self.root, self.root / "self")
        self.assert_rejected(WorktreeProvisionConfig(cache_links=("self",)))

    def test_source_symlink_inside_root_is_linked_to_real_path(self):
        self.write_file("real/.env", "R\n")
        os.symlink(self.root / "real" / ".env", self.root / ".env")
        receipt = provision_worktree(
            self.root, self.worktree, "task-a",
            config=WorktreeProvisionConfig(env_links=(".env",)), active_worktrees=[])
        self.assertEqual(receipt["linked_env"], [".env"])
        self.assertEqual((self.worktree / ".env").read_text(encoding="utf-8"), "R\n")

    def test_symlinked_parent_into_git_dir_rejected(self):
        os.symlink(self.root / ".git", self.root / "gitlink")
        self.assertTrue((self.root / "gitlink" / "config").exists())
        self.write_file("ok.env")
        self.assert_rejected(WorktreeProvisionConfig(env_links=("ok.env", "gitlink/config")))
        self.assert_rejected(WorktreeProvisionConfig(cache_copies=("gitlink/hooks",)))

    def test_symlinked_parent_into_git_dir_rejected_on_target_side(self):
        self.write_file("d/x.env")
        (self.worktree / ".git").mkdir()
        os.symlink(self.worktree / ".git", self.worktree / "d")
        with self.assertRaises(ValueError):
            provision_worktree(self.root, self.worktree, "task-a",
                               config=WorktreeProvisionConfig(env_links=("d/x.env",)),
                               active_worktrees=[])
        self.assertEqual(list((self.worktree / ".git").iterdir()), [])

    def test_existing_target_symlink_is_skipped_never_written_through(self):
        self.write_file(".env")
        os.symlink(self.outside / "secret", self.worktree / ".env")
        receipt = provision_worktree(
            self.root, self.worktree, "task-a",
            config=WorktreeProvisionConfig(env_links=(".env",)), active_worktrees=[])
        self.assertEqual(receipt["skipped"][0]["reason"], "target_exists")
        self.assertEqual(Path(os.readlink(self.worktree / ".env")), self.outside / "secret")
        self.assertEqual((self.outside / "secret").read_text(encoding="utf-8"), "SECRET\n")

    def test_reprovisioning_is_idempotent_after_links_exist(self):
        self.write_file(".env")
        config = WorktreeProvisionConfig(env_links=(".env",), cache_links=("missing",))
        first = provision_worktree(self.root, self.worktree, "task-a", config=config,
                                   active_worktrees=[])
        second = provision_worktree(self.root, self.worktree, "task-a", config=config,
                                    active_worktrees=[])
        self.assertEqual(first["linked_env"], [".env"])
        self.assertEqual(second["linked_env"], [])
        self.assertEqual(second["skipped"][0]["reason"], "target_exists")

    def test_port_env_file_symlinked_parent_escape_rejected(self):
        os.symlink(self.outside, self.worktree / "ports")
        config = WorktreeProvisionConfig(port_base=8000, port_env_file="ports/p.env")
        with self.assertRaises(ValueError):
            provision_worktree(self.root, self.worktree, "task-a", config=config,
                               active_worktrees=[])
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["secret"])

    def test_create_worktree_with_escaping_symlink_leaves_nothing(self):
        os.symlink(self.outside / "secret", self.root / ".env")
        self.write_config('env_links = [".env"]\n')
        with self.assertRaises(ValueError):
            create_worktree(self.root, "task-a")
        self.assertFalse((self.root / ".claude" / "worktrees" / "task-a").exists())
        self.assertEqual(self.git("branch", "--list", "pitloop/task-a").stdout.strip(), "")


class PortFailClosedTests(ProvisionerTestCase):
    def setUp(self):
        super().setUp()
        self.worktree = self.root.parent / "wt"
        self.worktree.mkdir()
        self.config = WorktreeProvisionConfig(port_base=8000)

    def assert_no_port_file(self):
        self.assertFalse((self.worktree / ".pitloop-ports.env").exists())

    def test_git_worktree_list_failure_raises(self):
        failed = subprocess.CompletedProcess(["git"], 128, "", "fatal: broken")
        real_run = subprocess.run

        def run(command, *args, **kwargs):
            if "list" in command:
                return failed
            return real_run(command, *args, **kwargs)

        with patch.object(provisioner.subprocess, "run", side_effect=run):
            with self.assertRaisesRegex(RuntimeError, "cannot list worktrees"):
                allocate_port_offset(self.root, self.worktree, self.config)
        self.assert_no_port_file()

    def test_git_worktree_list_oserror_raises(self):
        real_run = subprocess.run

        def run(command, *args, **kwargs):
            if "list" in command:
                raise FileNotFoundError("git")
            return real_run(command, *args, **kwargs)

        with patch.object(provisioner.subprocess, "run", side_effect=run):
            with self.assertRaisesRegex(RuntimeError, "cannot list worktrees"):
                allocate_port_offset(self.root, self.worktree, self.config)
        self.assert_no_port_file()

    def test_non_git_repo_root_raises(self):
        not_a_repo = self.root.parent / "plain"
        not_a_repo.mkdir()
        with self.assertRaises(RuntimeError):
            allocate_port_offset(not_a_repo, self.worktree, self.config)
        self.assert_no_port_file()

    def test_flock_failure_raises_even_with_explicit_worktrees(self):
        with patch.object(provisioner.fcntl, "flock", side_effect=OSError("no locks")):
            with self.assertRaisesRegex(RuntimeError, "port allocation lock"):
                allocate_port_offset(self.root, self.worktree, self.config, active_worktrees=[])
        self.assert_no_port_file()

    def test_lock_file_open_failure_raises(self):
        with patch("builtins.open", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(RuntimeError, "port allocation lock"):
                allocate_port_offset(self.root, self.worktree, self.config, active_worktrees=[])
        self.assert_no_port_file()

    def test_missing_fcntl_raises(self):
        with patch.object(provisioner, "fcntl", None):
            with self.assertRaisesRegex(RuntimeError, "fcntl"):
                allocate_port_offset(self.root, self.worktree, self.config, active_worktrees=[])
        self.assert_no_port_file()

    def test_unreadable_peer_port_file_raises(self):
        peer = self.root.parent / "peer"
        peer.mkdir()
        peer_file = peer / ".pitloop-ports.env"
        peer_file.write_text("PORT_OFFSET=0\n", encoding="utf-8")
        real_open = Path.open

        def deny_peer(path, *args, **kwargs):
            if path == peer_file:
                raise PermissionError(13, "Permission denied")
            return real_open(path, *args, **kwargs)

        with patch.object(Path, "open", autospec=True, side_effect=deny_peer):
            with self.assertRaisesRegex(RuntimeError, "cannot read port file"):
                allocate_port_offset(self.root, self.worktree, self.config, active_worktrees=[peer])
        self.assert_no_port_file()

    def test_peer_without_port_file_is_not_an_error(self):
        peer = self.root.parent / "peer"
        peer.mkdir()
        result = allocate_port_offset(self.root, self.worktree, self.config, active_worktrees=[peer])
        self.assertEqual(result["port_offset"], 0)

    def test_discovery_failure_in_create_worktree_leaves_nothing(self):
        self.write_config('port_base = 8000\n')
        with patch.object(provisioner, "_discover_worktrees", side_effect=RuntimeError("git down")):
            with self.assertRaisesRegex(RuntimeError, "git down"):
                create_worktree(self.root, "task-a")
        self.assertFalse((self.root / ".claude" / "worktrees" / "task-a").exists())


class RollbackTests(ProvisionerTestCase):
    def assert_clean(self, task_id="task-a", worktrees=1):
        self.assertFalse((self.root / ".claude" / "worktrees" / task_id).exists())
        self.assertEqual(self.git("branch", "--list", f"pitloop/{task_id}").stdout.strip(), "")
        listed = self.git("worktree", "list", "--porcelain").stdout
        self.assertEqual(listed.count("worktree "), worktrees)
        self.assertNotIn(task_id, listed)

    def test_provision_failure_removes_worktree_and_branch(self):
        self.write_config('env_links = [".env"]\n')
        with patch("ocx.worktree.provision_worktree", side_effect=RuntimeError("boom")):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                create_worktree(self.root, "task-a")
        self.assert_clean()

    def test_late_failure_after_links_and_copies_rolls_back_without_touching_sources(self):
        self.write_file(".env", "A=1\n")
        self.write_file(".venv/bin/tool", "tool\n")
        self.write_file("cache/blob", "blob\n")
        self.write_config(
            'env_links = [".env"]\ncache_links = [".venv"]\ncache_copies = ["cache"]\n'
            'port_base = 8000\n'
        )
        with patch.object(provisioner, "_discover_worktrees", side_effect=RuntimeError("late")):
            with self.assertRaisesRegex(RuntimeError, "late"):
                create_worktree(self.root, "task-a")
        self.assert_clean()
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), "A=1\n")
        self.assertEqual((self.root / ".venv/bin/tool").read_text(encoding="utf-8"), "tool\n")
        self.assertEqual((self.root / "cache/blob").read_text(encoding="utf-8"), "blob\n")

    def test_failure_leaves_other_worktrees_alone_and_name_is_reusable(self):
        self.write_config('port_base = 8000\n')
        keeper, keeper_branch, _ = create_worktree(self.root, "task-keep")
        with patch("ocx.worktree.provision_worktree", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                create_worktree(self.root, "task-a")
        self.assert_clean(worktrees=2)
        self.assertTrue(keeper.is_dir())
        self.assertEqual(self.git("branch", "--list", keeper_branch).stdout.strip().lstrip("+* "),
                         keeper_branch)
        again, _, _ = create_worktree(self.root, "task-a")
        self.assertEqual(self.port_offset(again), 10)

    def test_rollback_failure_is_noted_and_original_error_kept(self):
        self.write_config('env_links = [".env"]\n')
        real_git = __import__("ocx.worktree", fromlist=["_git"])._git

        def flaky_git(repo_root, *arguments, **kwargs):
            if arguments[:2] == ("worktree", "remove"):
                from ocx.worktree import WorktreeError
                raise WorktreeError(["git", *arguments], "locked")
            return real_git(repo_root, *arguments, **kwargs)

        with patch("ocx.worktree.provision_worktree", side_effect=RuntimeError("boom")), \
                patch("ocx.worktree._git", side_effect=flaky_git):
            with self.assertRaises(RuntimeError) as caught:
                create_worktree(self.root, "task-a")
        self.assertEqual(str(caught.exception), "boom")
        self.assertTrue(any("locked" in note for note in caught.exception.__notes__))
        self.assert_clean()


if __name__ == "__main__":
    unittest.main()
