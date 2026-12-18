"""Verify scope modes, stale-base clean ancestry, test rename pairing, and verdict notify."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ocx.config import _parse_config
from ocx.hooks import notify_planner_review_verdict
from ocx.schema import ManagedTask
from ocx.verifier import check_scope_boundary, check_test_integrity, run_verification
from ocx.worktree import (
    WorktreeError, check_worktree_removable, remove_worktree, resolve_remote_default_refs,
)


class GitFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "repo-alpha"
        self.root.mkdir()
        environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        environment.update({
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Test Author", "GIT_AUTHOR_EMAIL": "author@example.invalid",
            "GIT_COMMITTER_NAME": "Test Author", "GIT_COMMITTER_EMAIL": "author@example.invalid",
        })
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git("init", "-b", "main")
        self.git("config", "commit.gpgsign", "false")
        self.commit_file("README.md", "alpha\n", "Initial commit")
        self.initial_sha = self.sha("HEAD")

    def git(self, *arguments, cwd=None):
        return subprocess.run(
            ["git", "-C", str(cwd or self.root), *arguments],
            capture_output=True, text=True, check=True,
        ).stdout

    def sha(self, ref, cwd=None):
        return self.git("rev-parse", ref, cwd=cwd).strip()

    def commit_file(self, name, text, message, cwd=None):
        path = Path(cwd or self.root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-m", message, cwd=cwd)


class ScopeModeTests(unittest.TestCase):
    def test_denylist_passes_non_wall_files_outside_allowlist(self):
        self.assertEqual(
            check_scope_boundary(["tests/test_extra.py", "src/a.py"], ["src/a.py"],
                                 scope_mode="denylist", hard_wall_paths=["secrets/**", "infra"]),
            [],
        )

    def test_denylist_fails_hard_wall_file(self):
        self.assertEqual(
            check_scope_boundary(["src/a.py", "infra/main.tf", "secrets/key.txt"], [],
                                 scope_mode="denylist", hard_wall_paths=["secrets/*", "infra"]),
            ["infra/main.tf", "secrets/key.txt"],
        )

    def test_allowlist_hard_wall_overrides_allowed_glob(self):
        self.assertEqual(
            check_scope_boundary(["src/a.py", "src/locked/b.py"], ["src"],
                                 hard_wall_paths=["src/locked"]),
            ["src/locked/b.py"],
        )

    def test_allowlist_default_still_flags_outside_files(self):
        self.assertEqual(check_scope_boundary(["src/a.py", "docs/x.md"], ["src"]), ["docs/x.md"])

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(Exception):
            check_scope_boundary(["a"], [], scope_mode="open")

    def test_config_accepts_and_validates_scope_keys(self):
        ok = _parse_config({"projects": {"p": {"scope_mode": "denylist", "hard_wall_paths": ["a/*"]}}})
        self.assertEqual(ok.projects["p"]["scope_mode"], "denylist")
        for bad in (
            {"scope_mode": "open"}, {"hard_wall_paths": "a"}, {"hard_wall_paths": [""]},
            {"hard_wall_paths": [1]},
        ):
            with self.assertRaises(ValueError, msg=str(bad)):
                _parse_config({"projects": {"p": bad}})


class TestIntegrityRenameTests(unittest.TestCase):
    @staticmethod
    def diff(removed, added):
        lines = [
            "diff --git a/tests/test_a.py b/tests/test_a.py",
            "--- a/tests/test_a.py", "+++ b/tests/test_a.py",
            f"@@ -1,{len(removed)} +1,{len(added)} @@",
        ]
        lines += [f"-    def {name}(self):" for name in removed]
        lines += [f"+    def {name}(self):" for name in added]
        return "\n".join(lines) + "\n"

    def test_renaming_two_tests_passes(self):
        self.assertEqual(
            check_test_integrity(self.diff(["test_one", "test_two"], ["test_uno", "test_dos"])), [],
        )

    def test_deleting_one_test_fails(self):
        out = check_test_integrity(self.diff(["test_one"], []))
        self.assertEqual(len(out), 1)
        self.assertIn("test_one", out[0])

    def test_deleting_two_and_adding_one_fails(self):
        out = check_test_integrity(self.diff(["test_one", "test_two"], ["test_new"]))
        self.assertEqual(len(out), 1)

    def test_renames_in_other_file_do_not_cover_deletion(self):
        diff = self.diff(["test_one"], []) + self.diff([], ["test_new"]).replace("test_a", "test_b")
        self.assertEqual(len(check_test_integrity(diff)), 1)

    def test_allowed_rename_mapping_pairs_first(self):
        self.assertEqual(
            check_test_integrity(self.diff(["test_one"], ["test_two"]),
                                 allowed_renames={"test_one": "test_two"}),
            [],
        )

    def test_same_name_in_two_classes_is_counted_per_occurrence(self):
        diff = "\n".join([
            "diff --git a/tests/test_a.py b/tests/test_a.py",
            "--- a/tests/test_a.py", "+++ b/tests/test_a.py",
            "@@ -1,2 +1,1 @@",
            "-    def test_common(self):",
            "-    def test_common(self):",
            "+    def test_renamed(self):",
        ]) + "\n"
        out = check_test_integrity(diff)
        self.assertEqual(len(out), 1)
        self.assertIn("test_common", out[0])

    def test_skip_marker_still_fails_with_rename(self):
        diff = self.diff(["test_one"], ["test_uno"]).rstrip("\n").replace(
            "+    def test_uno", "+    @unittest.skip('x')\n+    def test_uno") + "\n"
        diff = diff.replace("+1,1 @@", "+1,2 @@")
        self.assertTrue(any("skip" in v for v in check_test_integrity(diff)))


class ScopeWindowTests(GitFixture):
    def make_task(self, base_ref="main"):
        return ManagedTask(
            project="repo-alpha", task_id="t1", repo_root=str(self.root), branch="task",
            base_ref=base_ref, base_sha=self.initial_sha, worktree=str(self.root), goal="g",
            acceptance_cmd=None, allowed_paths=("src/task.py",), tier=2, executor="codex",
            model="m", state="verifying", herdr_pane_id=None, herdr_agent=None,
            herdr_state=None, backend=None, review_rounds=0, last_review_lane=None, reason=None,
            created_at="2026-12-01T10:00:00Z", updated_at="2026-12-01T10:00:00Z",
            started_at=None, completed_at=None,
        )

    def advance_target_and_merge(self):
        self.git("checkout", "-b", "task")
        self.git("checkout", "main")
        for index in range(5):
            self.commit_file(f"outside/f{index}.txt", str(index), f"target {index}")
        self.git("checkout", "task")
        self.git("merge", "--no-ff", "-m", "merge target", "main")

    def setUp(self):
        super().setUp()
        missing = str(self.root.parent / "no-such-config.json")
        patcher = patch.dict(os.environ, {"OCX_CONFIG_PATH": missing})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_project_config_scope_is_applied_without_explicit_args(self):
        config = self.root.parent / "config.json"
        config.write_text(json.dumps({"projects": {"repo-alpha": {
            "scope_mode": "denylist", "hard_wall_paths": ["infra"],
        }}}), encoding="utf-8")
        self.git("checkout", "-b", "task")
        self.commit_file("docs/extra.md", "x", "extra")
        with patch.dict(os.environ, {"OCX_CONFIG_PATH": str(config)}):
            report = run_verification(self.make_task(), include_patch_id=False, use_verify_slot=False)
            self.assertTrue(self.scope_check(report).passed, report.scope_violations)
            self.commit_file("infra/x.tf", "x", "wall")
            report = run_verification(self.make_task(), include_patch_id=False, use_verify_slot=False)
        self.assertFalse(self.scope_check(report).passed)
        self.assertEqual(report.scope_violations, ("infra/x.tf",))

    def test_unreadable_config_falls_back_to_allowlist(self):
        config = self.root.parent / "bad.json"
        config.write_text("{not json", encoding="utf-8")
        self.git("checkout", "-b", "task")
        self.commit_file("docs/extra.md", "x", "extra")
        with patch.dict(os.environ, {"OCX_CONFIG_PATH": str(config)}):
            report = run_verification(self.make_task(), include_patch_id=False, use_verify_slot=False)
        self.assertFalse(self.scope_check(report).passed)

    def verify(self, task=None):
        return run_verification(
            task or self.make_task(), include_patch_id=False, use_verify_slot=False,
        )

    def scope_check(self, report):
        return next(c for c in report.checks if c.name == "scope_boundary")

    def test_inherited_target_commits_are_not_scope_violations(self):
        self.advance_target_and_merge()
        self.commit_file("src/task.py", "x", "task work")
        report = self.verify()
        self.assertTrue(self.scope_check(report).passed, report.scope_violations)
        self.assertEqual(report.changed_files, ("src/task.py",))

    def test_own_outside_edit_still_fails(self):
        self.advance_target_and_merge()
        self.commit_file("src/task.py", "x", "task work")
        self.commit_file("outside/own.txt", "y", "task stray edit")
        report = self.verify()
        self.assertFalse(self.scope_check(report).passed)
        self.assertEqual(report.scope_violations, ("outside/own.txt",))

    def test_unmerged_target_keeps_cut_base(self):
        self.git("checkout", "-b", "task")
        self.git("checkout", "main")
        self.commit_file("outside/a.txt", "a", "target moved")
        self.git("checkout", "task")
        self.commit_file("src/task.py", "x", "task work")
        report = self.verify()
        self.assertEqual(report.base_sha, self.initial_sha)
        self.assertTrue(self.scope_check(report).passed)

    def test_fetched_origin_ref_is_used_when_local_base_is_stale(self):
        self.git("checkout", "-b", "task")
        self.git("checkout", "main")
        for index in range(3):
            self.commit_file(f"outside/f{index}.txt", str(index), f"target {index}")
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.git("reset", "--hard", self.initial_sha)
        self.git("checkout", "task")
        self.git("merge", "--no-ff", "-m", "merge origin", "origin/main")
        self.commit_file("src/task.py", "x", "task work")
        report = self.verify()
        self.assertTrue(self.scope_check(report).passed, report.scope_violations)
        self.assertEqual(report.changed_files, ("src/task.py",))

    def test_denylist_mode_end_to_end(self):
        self.git("checkout", "-b", "task")
        self.commit_file("docs/extra.md", "x", "extra")
        report = run_verification(
            self.make_task(), include_patch_id=False, use_verify_slot=False,
            scope_mode="denylist", hard_wall_paths=["infra"],
        )
        self.assertTrue(self.scope_check(report).passed)
        self.commit_file("infra/x.tf", "x", "wall")
        report = run_verification(
            self.make_task(), include_patch_id=False, use_verify_slot=False,
            scope_mode="denylist", hard_wall_paths=["infra"],
        )
        self.assertFalse(self.scope_check(report).passed)


class StaleBaseCleanTests(GitFixture):
    def setUp(self):
        super().setUp()
        self.worktree = self.root / ".claude" / "worktrees" / "t1"
        self.git("worktree", "add", "-b", "ocx/t1", str(self.worktree))
        self.commit_file("work.txt", "w", "task work", cwd=self.worktree)

    def fetch_origin_merged(self):
        """Simulate a fetched origin/main that contains the branch while local main is stale."""
        self.git("update-ref", "refs/remotes/origin/main", "ocx/t1")

    def branches(self):
        return self.git("branch", "--format=%(refname:short)").split()

    def test_resolve_remote_default_refs_is_local_only(self):
        self.assertEqual(resolve_remote_default_refs(self.root, "main"), [])
        self.fetch_origin_merged()
        self.assertEqual(resolve_remote_default_refs(self.root, "main"), ["origin/main"])
        self.git("update-ref", "refs/remotes/origin/wave/r2", "ocx/t1")
        self.assertEqual(
            resolve_remote_default_refs(self.root, "wave/r2"), ["origin/wave/r2", "origin/main"],
        )

    def test_merged_into_fetched_origin_removes_and_deletes_branch(self):
        self.fetch_origin_merged()
        result = remove_worktree(self.root, self.worktree, branch="ocx/t1", base_ref="main")
        self.assertTrue(result["deleted_branch"])
        self.assertNotIn("ocx/t1", self.branches())
        self.assertFalse(self.worktree.exists())

    def test_merged_into_fetched_origin_keep_branch(self):
        self.fetch_origin_merged()
        result = remove_worktree(
            self.root, self.worktree, branch="ocx/t1", base_ref="main", delete_branch=False,
        )
        self.assertFalse(result["deleted_branch"])
        self.assertIn("ocx/t1", self.branches())
        self.assertFalse(self.worktree.exists())

    def test_local_branch_named_like_remote_ref_cannot_shadow_it(self):
        self.git("branch", "origin/main", "ocx/t1")
        self.assertEqual(resolve_remote_default_refs(self.root, "main"), [])
        with self.assertRaises(WorktreeError):
            remove_worktree(self.root, self.worktree, branch="ocx/t1", base_ref="main")
        self.assertIn("ocx/t1", self.branches())

    def test_dirty_worktree_still_refuses(self):
        self.fetch_origin_merged()
        (self.worktree / "scratch.txt").write_text("dirty", encoding="utf-8")
        with self.assertRaises(WorktreeError):
            check_worktree_removable(self.root, self.worktree, branch="ocx/t1", base_ref="main")
        self.assertTrue(self.worktree.exists())

    def test_unmerged_branch_still_refuses(self):
        self.git("update-ref", "refs/remotes/origin/main", "main")
        with self.assertRaises(WorktreeError):
            remove_worktree(self.root, self.worktree, branch="ocx/t1", base_ref="main")
        self.assertIn("ocx/t1", self.branches())

    def test_strict_base_ref_ignores_fetched_origin(self):
        self.fetch_origin_merged()
        with self.assertRaises(WorktreeError):
            check_worktree_removable(
                self.root, self.worktree, branch="ocx/t1", base_ref="main", strict_base_ref=True,
            )


class NotifyReviewVerdictTests(unittest.TestCase):
    KWARGS = dict(
        project="proj", task_id="t1", round_num=2, verdict="approve", blockers=0, notes=3,
        to_state="ready_to_merge", planner_pane="p-9", planner_session="sess",
    )

    def setUp(self):
        # The outer shell may disable planner notification; these tests exercise the enabled path.
        patcher = patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_DISABLE_PLANNER_NOTIFY"):
            os.environ.pop(name, None)

    class Runner:
        def __init__(self, returncode=0, error=None):
            self.calls, self.returncode, self.error = [], returncode, error
            self.probes = []  # live `herdr pane get` identity checks; `calls` holds only prompts

        def __call__(self, command, **kwargs):
            if list(command)[-3:-1] == ["pane", "get"]:
                self.probes.append(command)
                body = {"result": {"pane": {"pane_id": command[-1], "agent": "claude"}}}
                return type("R", (), {"returncode": 0, "stdout": json.dumps(body)})()
            self.calls.append((command, kwargs))
            if self.error:
                raise self.error
            return type("R", (), {"returncode": self.returncode})()

    def test_sends_exact_command_with_session(self):
        runner = self.Runner()
        self.assertTrue(notify_planner_review_verdict(**self.KWARGS, runner=runner))
        command, kwargs = runner.calls[0]
        self.assertEqual(command, [
            "herdr", "--session", "sess", "agent", "prompt", "p-9",
            "[pitloop] proj/t1 R2 APPROVE (blockers=0 notes=3) -> ready_to_merge",
        ])
        self.assertEqual(kwargs["timeout"], 5)

    def test_omits_session_when_empty(self):
        runner = self.Runner()
        notify_planner_review_verdict(**{**self.KWARGS, "planner_session": ""}, runner=runner)
        self.assertEqual(runner.calls[0][0][:2], ["herdr", "agent"])

    def test_skips_self_ping_and_missing_pane(self):
        runner = self.Runner()
        self.assertFalse(notify_planner_review_verdict(**self.KWARGS, current_pane="p-9", runner=runner))
        self.assertFalse(notify_planner_review_verdict(**{**self.KWARGS, "planner_pane": ""}, runner=runner))
        self.assertEqual(runner.calls, [])

    def test_disable_env_skips_when_no_runner(self):
        with patch("ocx.hooks.subprocess.run") as run:
            self.assertFalse(notify_planner_review_verdict(
                **self.KWARGS, env={"OCX_DISABLE_PLANNER_NOTIFY": "1"}))
            run.assert_not_called()

    def test_fail_open_on_runner_error_and_nonzero(self):
        self.assertFalse(notify_planner_review_verdict(**self.KWARGS, runner=self.Runner(error=OSError("x"))))
        self.assertFalse(notify_planner_review_verdict(**self.KWARGS, runner=self.Runner(returncode=1)))


if __name__ == "__main__":
    unittest.main()
