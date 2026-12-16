"""Exercise the worktree lifecycle against real temporary Git repositories."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ocx.worktree import (
    WorktreeError, check_remote_branch_deletable, check_worktree_removable, create_worktree, default_worktree_path,
    delete_remote_branch, is_branch_merged, is_branch_tree_merged, is_worktree_dirty, list_worktrees,
    remove_worktree, resolve_ref_sha, resolve_repo_root,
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
        self.assertEqual(branch, "pitloop/task-001")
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
        self.assertNotEqual(self.git("show-ref", "--verify", "refs/heads/pitloop/task-001",
                                     check=False).returncode, 0)
        self.git("branch", "pitloop/task-002")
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

    def _recut_fixture(self):
        """v1 and a tree-equal v2 re-cut; v2 merges into main (fast-forward), then main moves further ahead."""
        wt1, branch1, _ = create_worktree(self.root, "task-v1")
        wt2, branch2, _ = create_worktree(self.root, "task-v2")
        for worktree, message in ((wt1, "v1 attempt"), (wt2, "v2 re-cut")):
            (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
            self.git("add", "feature.txt", cwd=worktree)
            self.git("commit", "-m", message, cwd=worktree)
        self.assertNotEqual(resolve_ref_sha(self.root, branch1), resolve_ref_sha(self.root, branch2))
        self.git("merge", "--ff-only", branch2)
        return wt1, branch1, wt2, branch2

    def _advance_main(self):
        (self.root / "later.txt").write_text("later\n", encoding="utf-8")
        self.git("add", "later.txt")
        self.git("commit", "-m", "later work on main")

    def test_tree_equal_recut_is_tree_merged_even_after_base_moves_on(self):
        _wt1, branch1, _wt2, _branch2 = self._recut_fixture()
        self.assertFalse(is_branch_merged(self.root, branch1, "main"))
        self.assertTrue(is_branch_tree_merged(self.root, branch1, "main"))  # base tip tree equals branch tree
        self._advance_main()
        self.assertFalse(is_branch_merged(self.root, branch1, "main"))
        self.assertTrue(is_branch_tree_merged(self.root, branch1, "main"))  # superseded commit is mid-range

    def test_check_and_remove_accept_tree_equal_recut_without_force(self):
        wt1, branch1, _wt2, _branch2 = self._recut_fixture()
        self._advance_main()
        checked = check_worktree_removable(self.root, wt1, branch=branch1, base_ref="main")
        self.assertTrue(checked["merged"])
        self.assertTrue(checked["merged_via_tree_match"])
        summary = remove_worktree(self.root, wt1, branch=branch1, base_ref="main")
        self.assertTrue(summary["removed_worktree"])
        self.assertTrue(summary["deleted_branch"])
        self.assertFalse(wt1.exists())
        self.assertNotEqual(self.git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch1}", check=False).returncode, 0)

    def test_strict_base_ref_still_accepts_tree_equal_recut(self):
        wt1, branch1, _wt2, _branch2 = self._recut_fixture()
        self._advance_main()
        summary = remove_worktree(self.root, wt1, branch=branch1, base_ref="main", strict_base_ref=True)
        self.assertTrue(summary["deleted_branch"])

    def test_different_tree_is_refused_without_force(self):
        _wt1, _branch1, _wt2, _branch2 = self._recut_fixture()
        wt3, branch3, _ = create_worktree(self.root, "task-v3")
        (wt3 / "feature.txt").write_text("different\n", encoding="utf-8")
        self.git("add", "feature.txt", cwd=wt3)
        self.git("commit", "-m", "different content", cwd=wt3)
        self._advance_main()
        self.assertFalse(is_branch_tree_merged(self.root, branch3, "main"))
        with self.assertRaises(WorktreeError) as caught:
            remove_worktree(self.root, wt3, branch=branch3, base_ref="main")
        self.assertIn("not merged", str(caught.exception))
        self.assertTrue(wt3.exists())
        self.assertEqual(self.git("rev-parse", "--verify", f"refs/heads/{branch3}").returncode, 0)

    def test_unrelated_history_with_identical_tree_fails_closed(self):
        self._recut_fixture()
        main_tree = self.git("rev-parse", "main^{tree}").stdout.strip()
        orphan = self.git("commit-tree", main_tree, "-m", "unrelated root").stdout.strip()
        self.git("branch", "ocx/unrelated", orphan)
        self.assertEqual(self.git("rev-parse", "ocx/unrelated^{tree}").stdout.strip(), main_tree)
        self.assertFalse(is_branch_merged(self.root, "ocx/unrelated", "main"))
        self.assertFalse(is_branch_tree_merged(self.root, "ocx/unrelated", "main"))
        with self.assertRaises(WorktreeError):
            remove_worktree(self.root, self.root.parent / "absent-worktree", branch="ocx/unrelated", base_ref="main")
        self.assertEqual(self.git("rev-parse", "--verify", "refs/heads/ocx/unrelated").returncode, 0)


class RemoteBranchDeleteTests(unittest.TestCase):
    """Real Git repositories with a local bare repository standing in for origin."""

    git = WorktreeTests.git
    commit_work = WorktreeTests.commit_work

    def setUp(self):  # noqa: F811 - extend the shared repository fixture with a bare origin
        WorktreeTests.setUp(self)
        self.origin = self.root.parent / "origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(self.origin)],
                       capture_output=True, check=True, env=self.environment)
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "origin", "main")

    def remote_branches(self):
        output = self.git("ls-remote", "--heads", "origin").stdout
        return {line.split("\t")[1].removeprefix("refs/heads/") for line in output.splitlines()}

    def push_feature_branch(self, branch, *, merge=False):
        self.git("checkout", "-b", branch)
        (self.root / f"{branch.replace('/', '-')}.txt").write_text(branch, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", f"Work on {branch}")
        self.git("push", "origin", branch)
        self.git("checkout", "main")
        if merge:
            self.git("merge", "--no-ff", branch, "-m", f"Merge {branch}")
        return self.git("rev-parse", branch).stdout.strip()

    def test_deletes_remote_branch_merged_into_target(self):
        self.push_feature_branch("ocx/task-a", merge=True)
        report = delete_remote_branch(self.root, "ocx/task-a", merge_target="main")
        self.assertTrue(report["remote_branch_deleted"])
        self.assertEqual(report["remote_proof"], "merged")
        self.assertNotIn("ocx/task-a", self.remote_branches())
        self.assertIn("main", self.remote_branches())

    def test_unmerged_untagged_remote_branch_is_refused_and_kept(self):
        self.push_feature_branch("ocx/task-b")
        with self.assertRaisesRegex(WorktreeError, "no_merge_or_tag_proof"):
            delete_remote_branch(self.root, "ocx/task-b", merge_target="main")
        report = delete_remote_branch(self.root, "ocx/task-b", merge_target="main", strict=False)
        self.assertFalse(report["remote_branch_deleted"])
        self.assertEqual(report["remote_skipped_reason"], "no_merge_or_tag_proof")
        self.assertIn("ocx/task-b", self.remote_branches())

    def test_tag_on_remote_sha_proves_unmerged_branch(self):
        sha = self.push_feature_branch("ocx/task-c")
        self.git("tag", "keep-c", sha)
        report = delete_remote_branch(self.root, "ocx/task-c", merge_target="main")
        self.assertTrue(report["remote_branch_deleted"])
        self.assertEqual(report["remote_proof"], "tagged")
        self.assertNotIn("ocx/task-c", self.remote_branches())

    def test_remote_ahead_of_merged_local_branch_is_refused(self):
        merged_sha = self.push_feature_branch("ocx/task-d", merge=True)
        self.git("checkout", "ocx/task-d")
        (self.root / "extra.txt").write_text("unmerged extra\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "Extra commit only on remote")
        self.git("push", "origin", "ocx/task-d")
        self.git("checkout", "main")
        self.git("branch", "-f", "ocx/task-d", merged_sha)
        self.assertTrue(is_branch_merged(self.root, "ocx/task-d", "main"))
        verdict = check_remote_branch_deletable(self.root, "ocx/task-d", merge_target="main")
        self.assertFalse(verdict["deletable"])
        self.assertEqual(verdict["reason"], "no_merge_or_tag_proof")
        with self.assertRaises(WorktreeError):
            delete_remote_branch(self.root, "ocx/task-d", merge_target="main")
        self.assertIn("ocx/task-d", self.remote_branches())

    def test_remote_sha_missing_locally_is_unverified(self):
        other = self.root.parent / "other-clone"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(other)],
                       capture_output=True, check=True, env=self.environment)
        self.git("checkout", "-b", "ocx/task-e", cwd=other)
        (other / "remote-only.txt").write_text("x\n", encoding="utf-8")
        self.git("add", ".", cwd=other)
        self.git("commit", "-m", "Remote only", cwd=other)
        self.git("push", "origin", "ocx/task-e", cwd=other)
        report = delete_remote_branch(self.root, "ocx/task-e", merge_target="main", strict=False)
        self.assertEqual(report["remote_skipped_reason"], "remote_sha_unverified")
        with self.assertRaisesRegex(WorktreeError, "remote_sha_unverified"):
            delete_remote_branch(self.root, "ocx/task-e", merge_target="main")
        self.assertIn("ocx/task-e", self.remote_branches())

    def test_branch_missing_on_origin_is_reported_not_an_error(self):
        report = delete_remote_branch(self.root, "ocx/never-pushed", merge_target="main")
        self.assertFalse(report["remote_branch_deleted"])
        self.assertEqual(report["remote_skipped_reason"], "remote_not_found")

    def test_unreachable_origin_is_an_error_when_strict_and_a_skip_otherwise(self):
        self.git("remote", "set-url", "origin", str(self.root.parent / "no-such-origin.git"))
        verdict = check_remote_branch_deletable(self.root, "ocx/task-h", merge_target="main")
        self.assertEqual(verdict["reason"], "remote_unreachable")
        with self.assertRaisesRegex(WorktreeError, "remote_unreachable"):
            delete_remote_branch(self.root, "ocx/task-h", merge_target="main")
        report = delete_remote_branch(self.root, "ocx/task-h", merge_target="main", strict=False)
        self.assertEqual(report["remote_skipped_reason"], "remote_unreachable")
        self.assertFalse(report["remote_branch_deleted"])

    def test_protected_branches_and_patterns_are_never_deleted(self):
        for branch in ("master", "wave/r1-hotfix", "release/v1", "stage/x", "integ/x", "team/frozen"):
            self.git("branch", "-f", branch, "main")
            self.git("push", "origin", branch)
        cases = [("main", "protected_branch"), ("master", "protected_branch"),
                 ("wave/r1-hotfix", "protected_pattern"), ("release/v1", "protected_pattern"),
                 ("stage/x", "protected_pattern"), ("integ/x", "protected_pattern"),
                 ("team/frozen", "protected_branch")]
        for branch, reason in cases:
            with self.subTest(branch=branch):
                with self.assertRaisesRegex(WorktreeError, reason):
                    delete_remote_branch(self.root, branch, merge_target="main",
                                         protected_branches=("team/frozen",))
        self.assertTrue({"main", "master", "wave/r1-hotfix", "release/v1", "stage/x", "integ/x",
                         "team/frozen"} <= self.remote_branches())

    def test_dry_run_previews_without_touching_origin(self):
        self.push_feature_branch("ocx/task-f", merge=True)
        report = delete_remote_branch(self.root, "ocx/task-f", merge_target="main", dry_run=True)
        self.assertTrue(report["would_delete_remote"])
        self.assertFalse(report["remote_branch_deleted"])
        self.assertIn("ocx/task-f", self.remote_branches())

    def test_remote_that_moved_after_the_check_is_not_deleted(self):
        self.push_feature_branch("ocx/task-g", merge=True)
        verdict = check_remote_branch_deletable(self.root, "ocx/task-g", merge_target="main")
        self.assertTrue(verdict["deletable"])
        self.git("checkout", "ocx/task-g")
        (self.root / "late.txt").write_text("late\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "Late push")
        self.git("push", "origin", "ocx/task-g")
        self.git("checkout", "main")
        with patch("ocx.worktree.check_remote_branch_deletable", return_value=verdict):
            with self.assertRaises(WorktreeError):
                delete_remote_branch(self.root, "ocx/task-g", merge_target="main")
        self.assertIn("ocx/task-g", self.remote_branches())

    def test_remove_worktree_keeps_receipts_in_an_external_directory(self):
        path, branch, _ = create_worktree(self.root, "keep-receipts")
        external = self.root.parent / "artifacts" / "receipts"
        external.mkdir(parents=True)
        kept = [external / "keep-receipts.receipt.json", external / "keep-receipts.receipt.json.sha256",
                external / "keep-receipts.verify-acceptance.log"]
        for item in kept:
            item.write_text("evidence\n", encoding="utf-8")
        adjacent = path.parent / "keep-receipts.receipt.json"
        adjacent.write_text("adjacent\n", encoding="utf-8")
        remove_worktree(self.root, path, branch=branch, base_ref="main")
        self.assertFalse(adjacent.exists())
        self.assertTrue(all(item.is_file() for item in kept))


if __name__ == "__main__":
    unittest.main()
