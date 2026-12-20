"""Read-only two-commit 'git diff' reads must not touch the worktree index.

A plain 'git diff' or 'git status' on a stat-dirty worktree refreshes stale stat data and
rewrites the index under index.lock. That can collide with a worker's 'git add'. Every
product diff below compares two commits ('base..head'), so git never needs the index.

Proof uses real git only, with no sleep, retry or skip:

* A tracked file in a linked worktree is made stat-dirty (same content, shifted mtime).
* Each product function runs with GIT_TRACE2_EVENT on. Git's own trace must show the diff
  ran and must show no 'index' region (no index read, no index write, no refresh).
* The real index file must keep the same bytes, inode and mtime.
* Control: plain 'git diff' and 'git diff HEAD' in the same fixture do read and rewrite
  the index, so the fixture can tell a rewriting diff from an index-free one.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ocx import finding_tracker, verifier

GIT = shutil.which("git") or "git"
CLEAN_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}
MTIME_SHIFT_NS = 5_000_000_000


def git(path, *args):
    return subprocess.run(
        [GIT, "-C", str(path), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


def index_path(path):
    """The real index file of a repository or linked worktree."""
    raw = Path(git(path, "rev-parse", "--git-path", "index"))
    return raw if raw.is_absolute() else Path(path) / raw


def index_snapshot(path):
    idx = index_path(path)
    info = os.stat(idx)
    return idx.read_bytes(), info.st_ino, info.st_mtime_ns


def make_stat_dirty(path, rel="a.py"):
    """Shift one tracked file's mtime: the content is the same, the cached stat data is stale."""
    target = Path(path) / rel
    info = os.stat(target)
    os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns + MTIME_SHIFT_NS))


class DiffIndexCase(unittest.TestCase):
    """A real repository with a linked worktree that holds one commit past the base."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        env.update(CLEAN_GIT_ENV)
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "commit.gpgsign", "false")
        (self.repo / "a.py").write_text("A = 1\n", encoding="utf-8")
        (self.repo / "b.py").write_text("B = 1\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "initial")
        self.base_sha = git(self.repo, "rev-parse", "HEAD")
        self.wt = self.root / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "task", str(self.wt), "main")
        (self.wt / "b.py").write_text("B = 2\n", encoding="utf-8")
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-q", "-m", "change b")
        self.head_sha = git(self.wt, "rev-parse", "HEAD")
        self.trace = self.root / "trace2.jsonl"

    def traced(self, act):
        """Run act on a stat-dirty worktree; return its result, git's trace events and index snapshots."""
        make_stat_dirty(self.wt)
        before = index_snapshot(self.wt)
        with patch.dict(os.environ, {"GIT_TRACE2_EVENT": str(self.trace)}):
            result = act()
        events = [json.loads(line) for line in self.trace.read_text(encoding="utf-8").splitlines()]
        return result, events, before, index_snapshot(self.wt)

    def assertIndexFree(self, act):
        result, events, before, after = self.traced(act)
        self.events = events
        commands = [event.get("name") for event in events if event.get("event") == "cmd_name"]
        self.assertIn("diff", commands, "git trace did not record the diff")
        touched = sorted({event["label"] for event in events
                          if event.get("event") == "region_enter" and event.get("category") == "index"})
        self.assertEqual(touched, [], "a two-commit diff read, refreshed or wrote the index")
        self.assertEqual(after, before, "a two-commit diff rewrote the index")
        return result


class FixtureControlTests(DiffIndexCase):
    def test_a_worktree_diff_reads_and_rewrites_the_index(self):
        # Control: the trace and the snapshot both see a diff that touches the index.
        self.assertTrue((self.wt / ".git").is_file())
        for args in (("diff",), ("diff", "HEAD")):
            with self.subTest(args=args):
                _, events, before, after = self.traced(lambda: git(self.wt, *args))
                touched = {event["label"] for event in events
                           if event.get("event") == "region_enter" and event.get("category") == "index"}
                self.assertLessEqual({"do_read_index", "refresh", "do_write_index"}, touched)
                self.assertNotEqual(after, before)
                self.trace.unlink()

    def test_a_held_index_lock_blocks_git_add(self):
        # Control: the lock below is the real file git takes, and it does block a writer.
        lock = index_path(self.wt).with_name("index.lock")
        lock.touch(exist_ok=False)
        self.addCleanup(lock.unlink)
        add = subprocess.run([GIT, "-C", str(self.wt), "add", "-A"], capture_output=True, text=True)
        self.assertNotEqual(add.returncode, 0)
        self.assertIn("index.lock", add.stderr)


class TwoCommitDiffReadsLeaveIndexAloneTests(DiffIndexCase):
    def test_verifier_changed_files(self):
        files = self.assertIndexFree(lambda: verifier.get_changed_files(self.wt, self.base_sha, self.head_sha))
        self.assertEqual(files, ["b.py"])

    def test_verifier_unified_diff(self):
        diff = self.assertIndexFree(lambda: verifier.get_unified_diff(self.wt, self.base_sha, self.head_sha))
        self.assertIn("+B = 2", diff)

    def test_verifier_patch_id(self):
        patch_id = self.assertIndexFree(lambda: verifier.compute_patch_id(self.wt, self.base_sha, self.head_sha))
        self.assertEqual(len(patch_id), 40)

    def test_verifier_review_diff(self):
        diff = self.assertIndexFree(lambda: verifier.get_review_diff(
            self.wt, self.base_sha, self.head_sha, exclude_globs=("*.md",)))
        self.assertIn("+B = 2", diff)

    def test_finding_tracker_diff_reads_both_forms(self):
        # One call runs both the '--unified=0' read and the '--name-only -z' read.
        changes = self.assertIndexFree(lambda: finding_tracker._diff(self.wt, self.base_sha, self.head_sha))
        self.assertEqual(changes, {"b.py": [(1, 1)]})
        argvs = [event["argv"] for event in self.events if event.get("event") == "start"]
        self.assertTrue(any("--unified=0" in argv for argv in argvs))
        self.assertTrue(any("--name-only" in argv for argv in argvs))


class TwoCommitDiffUnderAHeldLockTests(DiffIndexCase):
    """While a writer holds index.lock, every two-commit read still succeeds and leaves the lock alone."""

    def setUp(self):
        super().setUp()
        self.lock = index_path(self.wt).with_name("index.lock")
        self.lock.write_bytes(b"held by a writer\n")
        self.addCleanup(self.lock.unlink)

    def test_all_product_reads_succeed(self):
        make_stat_dirty(self.wt)
        before = index_snapshot(self.wt)
        self.assertEqual(verifier.get_changed_files(self.wt, self.base_sha, self.head_sha), ["b.py"])
        self.assertIn("+B = 2", verifier.get_unified_diff(self.wt, self.base_sha, self.head_sha))
        self.assertIsNotNone(verifier.compute_patch_id(self.wt, self.base_sha, self.head_sha))
        self.assertIn("+B = 2", verifier.get_review_diff(self.wt, self.base_sha, self.head_sha))
        self.assertEqual(finding_tracker._diff(self.wt, self.base_sha, self.head_sha), {"b.py": [(1, 1)]})
        self.assertEqual(self.lock.read_bytes(), b"held by a writer\n")
        self.assertEqual(index_snapshot(self.wt), before)


if __name__ == "__main__":
    unittest.main()
