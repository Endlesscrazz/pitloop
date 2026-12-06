"""Exercise the worktree lifecycle against real temporary Git repositories."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ocx.worktree import (
    WorktreeError, create_worktree, default_worktree_path, is_branch_merged,
    is_worktree_dirty, list_worktrees, remove_worktree, resolve_ref_sha, resolve_repo_root,
)


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve() / "repo-alpha"
        self.root.mkdir()
        self.environment = dict(os.environ)
        for name in tuple(self.environment):
            if name.startswith("GIT_"):
                self.environment.pop(name)
        self.environment.update({
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Test Author", "GIT_AUTHOR_EMAIL": "author@example.invalid",
            "GIT_COMMITTER_NAME": "Test Author", "GIT_COMMITTER_EMAIL": "author@example.invalid",
        })
        self.environment_patch = patch.dict(os.environ, self.environment, clear=True)
        self.environment_patch.start()
        self.addCleanup(self.environment_patch.stop)
        self.git("init", "-b", "main")
        self.git("config", "commit.gpgsign", "false")
        (self.root / ".gitignore").write_text(".claude/worktrees/\n", encoding="utf-8")
        (self.root / "README.md").write_text("repo-alpha\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "Initial commit")

    def git(self, *arguments, cwd=None, check=True):
        return subprocess.run(
            ["git", "-C", str(cwd or self.root), *arguments], capture_output=True,
            text=True, check=check, env=self.environment,
        )

    def commit_work(self, worktree):
        (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
        self.git("add", "feature.txt", cwd=worktree)
        self.git("commit", "-m", "Add feature", cwd=worktree)

    def test_resolve_root_and_refs(self):
        nested = self.root / "nested"
        nested.mkdir()
        self.assertEqual(resolve_repo_root(nested), self.root)
        self.assertEqual(resolve_ref_sha(self.root), self.git("rev-parse", "HEAD").stdout.strip())
        self.assertEqual(resolve_ref_sha(self.root, "main"), resolve_ref_sha(self.root))
        with self.assertRaises(WorktreeError) as caught:
            resolve_ref_sha(self.root, "missing-ref")
        self.assertIn("git -C", str(caught.exception))
        self.assertTrue(caught.exception.stderr)
        with self.assertRaises(WorktreeError):
            resolve_repo_root(self.root.parent)

    def test_default_path_rejects_unsafe_task_ids(self):
        self.assertEqual(default_worktree_path(self.root, "task-001"),
                         self.root / ".claude/worktrees/task-001")
        for task_id in ("../escape", "task/001", "task..001", ""):
            with self.subTest(task_id=task_id), self.assertRaises(ValueError):
                default_worktree_path(self.root, task_id)
            with self.assertRaises(ValueError):
                create_worktree(self.root, task_id, worktree_path=self.root.parent / "outside")

    def test_create_default_worktree(self):
        worktree, branch, base_sha = create_worktree(self.root, "task-001")
        self.assertEqual(worktree, default_worktree_path(self.root, "task-001"))
        self.assertEqual(branch, "ocx/task-001")
        self.assertEqual(base_sha, resolve_ref_sha(self.root))
        self.assertTrue((worktree / ".git").is_file())
        self.assertFalse(is_worktree_dirty(worktree))
        self.assertEqual(resolve_ref_sha(worktree), base_sha)

    def test_custom_path_branch_and_base(self):
        initial_sha = resolve_ref_sha(self.root)
        self.git("commit", "--allow-empty", "-m", "Second commit")
        custom_path = self.root.parent / "custom worktree"
        worktree, branch, base_sha = create_worktree(
            self.root, "task-001", base_ref=initial_sha,
            branch="feature/task-001", worktree_path=custom_path,
        )
        self.assertEqual((worktree, branch, base_sha),
                         (custom_path, "feature/task-001", initial_sha))
        self.assertEqual(resolve_ref_sha(worktree), initial_sha)

    def test_existing_path_and_existing_branch_refused(self):
        target = default_worktree_path(self.root, "task-001")
        target.mkdir(parents=True)
        with self.assertRaisesRegex(WorktreeError, "path already exists"):
            create_worktree(self.root, "task-001")
        self.assertNotEqual(self.git("show-ref", "--verify", "refs/heads/ocx/task-001",
                                     check=False).returncode, 0)
        self.git("branch", "ocx/task-002")
        with self.assertRaisesRegex(WorktreeError, "Branch already exists"):
            create_worktree(self.root, "task-002")
        self.assertFalse(default_worktree_path(self.root, "task-002").exists())

    def test_invalid_branch_and_base_refused(self):
        for branch in ("bad branch", "-unsafe", "", "feature/../task"):
            with self.subTest(branch=branch), self.assertRaises(WorktreeError):
                create_worktree(self.root, "task-001", branch=branch)
        with self.assertRaises(WorktreeError):
            create_worktree(self.root, "task-001", base_ref="missing-ref")
        self.assertFalse(default_worktree_path(self.root, "task-001").exists())

    def test_dirty_removal_refused_without_deleting_sidecars(self):
        worktree, branch, _base_sha = create_worktree(self.root, "task-001")
        (worktree / "untracked.txt").write_text("keep me", encoding="utf-8")
        sidecar = worktree.parent / "task-001.ocx.json"
        sidecar.write_text("{}", encoding="utf-8")
        self.assertTrue(is_worktree_dirty(worktree))
        with self.assertRaisesRegex(WorktreeError, "uncommitted changes"):
            remove_worktree(self.root, worktree, branch=branch)
        self.assertTrue(worktree.exists())
        self.assertTrue(sidecar.exists())
        self.assertEqual(resolve_ref_sha(self.root, branch), resolve_ref_sha(self.root))

    def test_unmerged_removal_refused(self):
        worktree, branch, _base_sha = create_worktree(self.root, "task-001")
        self.commit_work(worktree)
        self.assertFalse(is_worktree_dirty(worktree))
        self.assertFalse(is_branch_merged(self.root, branch))
        with self.assertRaisesRegex(WorktreeError, "not merged"):
            remove_worktree(self.root, worktree, branch=branch)
        self.assertTrue(worktree.exists())

    def test_merged_clean_removal_and_sidecar_cleanup(self):
        worktree, branch, _base_sha = create_worktree(self.root, "task-001")
        self.commit_work(worktree)
        self.git("merge", "--ff-only", branch)
        for suffix in (".ocx.json", ".prompt.md"):
            (worktree.parent / f"task-001{suffix}").write_text("sidecar", encoding="utf-8")
        other = worktree.parent / "task-002.ocx.json"
        other.write_text("keep", encoding="utf-8")
        self.assertTrue(is_branch_merged(self.root, branch))
        summary = remove_worktree(self.root, worktree, branch=branch)
        self.assertEqual(summary, {"removed_worktree": True, "deleted_branch": True, "branch": branch})
        self.assertFalse(worktree.exists())
        self.assertFalse((worktree.parent / "task-001.ocx.json").exists())
        self.assertFalse((worktree.parent / "task-001.prompt.md").exists())
        self.assertTrue(other.exists())
        self.assertEqual(len(list_worktrees(self.root)), 1)
        self.assertNotEqual(self.git("show-ref", "--verify", f"refs/heads/{branch}",
                                     check=False).returncode, 0)

    def test_force_removes_dirty_and_unmerged_worktree(self):
        worktree, branch, _base_sha = create_worktree(self.root, "task-001")
        self.commit_work(worktree)
        (worktree / "README.md").write_text("changed", encoding="utf-8")
        summary = remove_worktree(self.root, worktree, branch=branch, force=True)
        self.assertTrue(summary["removed_worktree"])
        self.assertTrue(summary["deleted_branch"])
        self.assertFalse(worktree.exists())

    def test_keep_branch(self):
        worktree, branch, _base_sha = create_worktree(self.root, "task-001")
        summary = remove_worktree(self.root, worktree, branch=branch, delete_branch=False)
        self.assertFalse(summary["deleted_branch"])
        self.assertEqual(resolve_ref_sha(self.root, branch), resolve_ref_sha(self.root))

    def test_missing_base_falls_back_to_head(self):
        worktree, branch, _base_sha = create_worktree(self.root, "task-001")
        self.git("branch", "-m", "main", "trunk")
        self.assertTrue(is_branch_merged(self.root, branch))
        self.commit_work(worktree)
        self.assertFalse(is_branch_merged(self.root, branch))
        self.git("merge", "--ff-only", branch)
        self.assertTrue(remove_worktree(self.root, worktree, branch=branch)["deleted_branch"])

    def test_missing_path_cleanup_is_repeatable(self):
        target = default_worktree_path(self.root, "task-001")
        target.parent.mkdir(parents=True)
        sidecar = target.parent / "task-001.prompt.md"
        sidecar.write_text("stale", encoding="utf-8")
        summary = remove_worktree(self.root, target, branch="ocx/task-001")
        self.assertEqual(summary, {
            "removed_worktree": False, "deleted_branch": False, "branch": "ocx/task-001",
        })
        self.assertFalse(sidecar.exists())
        self.assertEqual(remove_worktree(self.root, target, branch="ocx/task-001"), summary)

    def test_custom_worktree_path_cleans_task_sidecars(self):
        worktree, branch, _base_sha = create_worktree(
            self.root, "task-001", worktree_path=self.root.parent / "custom-dir",
        )
        sidecar = worktree.parent / "task-001.ocx.json"
        sidecar.write_text("{}", encoding="utf-8")
        remove_worktree(self.root, worktree, branch=branch)
        self.assertFalse(sidecar.exists())

    def test_list_worktrees_parses_paths_and_branches(self):
        worktree, branch, _base_sha = create_worktree(
            self.root, "task-001", worktree_path=self.root.parent / "path with space\nand newline",
        )
        records = list_worktrees(self.root)
        by_path = {record["worktree"]: record for record in records}
        self.assertEqual(set(by_path), {str(self.root), str(worktree)})
        self.assertEqual(by_path[str(worktree)]["branch"], f"refs/heads/{branch}")
        self.assertEqual(by_path[str(worktree)]["HEAD"], resolve_ref_sha(worktree))

    def test_remove_without_branch(self):
        worktree, branch, _base_sha = create_worktree(self.root, "task-001")
        summary = remove_worktree(self.root, worktree)
        self.assertEqual(summary, {"removed_worktree": True, "deleted_branch": False, "branch": None})
        self.assertEqual(resolve_ref_sha(self.root, branch), resolve_ref_sha(self.root))


if __name__ == "__main__":
    unittest.main()
