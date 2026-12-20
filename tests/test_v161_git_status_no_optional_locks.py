"""A read-only 'git status' must never take .git/index.lock or rewrite the index.

Background status checks run while a worker runs 'git add' and 'git commit'. A plain
'git status' refreshes stale stat data and rewrites the index, so it takes index.lock and
can make the worker's 'git add' fail. Each product call site passes '--no-optional-locks'.

Two kinds of proof live here, and neither one uses a sleep, a retry or a source-text pin:

* Index proofs: real git only. A tracked file is made stat-dirty (same content, shifted
  mtime), the product function runs, and the real index file must keep the same bytes,
  inode and mtime. In a linked worktree the index is not at '<worktree>/.git/index', so
  its path comes from 'git rev-parse --git-path index'.
* One loop overlap proof: 'pitloop loop start --execute' with a thin 'git' wrapper first on
  PATH. The index.lock collision is SIMULATED by that wrapper: when a 'git status' omits
  '--no-optional-locks', the wrapper creates the worktree's index.lock and holds it across
  the worker's real 'git add' and 'git commit'. With the flag the wrapper takes no lock and
  hands the call to real git. Named pipes order the steps, so no timing is involved.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from ocx import cli, containers, dag, guardrails, hooks, worktree
from ocx.schema import ManagedTask
from ocx.verifier import run_verification
from tests import test_loop_cli_e2e as e2e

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


class RepoCase(unittest.TestCase):
    """A real repository with a linked worktree on its own branch."""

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

    def assertIndexUntouched(self, path, act, *, prepare=True):
        if prepare:
            make_stat_dirty(path)
        before = index_snapshot(path)
        result = act()
        self.assertEqual(index_snapshot(path), before, "the index was rewritten by a read-only status call")
        return result


class FixtureControlTests(RepoCase):
    def test_a_plain_status_rewrites_the_index_of_a_stat_dirty_linked_worktree(self):
        # Control: the fixture really can tell a rewriting status from a lock-free one.
        self.assertTrue((self.wt / ".git").is_file())
        self.assertNotEqual(index_path(self.wt), self.wt / ".git" / "index")
        make_stat_dirty(self.wt)
        before = index_snapshot(self.wt)
        git(self.wt, "status", "--porcelain")
        self.assertNotEqual(index_snapshot(self.wt), before)

    def test_a_lock_free_status_leaves_the_index_alone(self):
        make_stat_dirty(self.wt)
        before = index_snapshot(self.wt)
        git(self.wt, "--no-optional-locks", "status", "--porcelain")
        self.assertEqual(index_snapshot(self.wt), before)


class ReadOnlyStatusLeavesIndexAloneTests(RepoCase):
    def test_loop_worker_fingerprint(self):
        fingerprint = self.assertIndexUntouched(self.wt, lambda: cli._worktree_fingerprint(self.wt))
        self.assertIn(self.base_sha, fingerprint)

    def test_worktree_dirty_probe(self):
        dirty = self.assertIndexUntouched(self.wt, lambda: worktree.is_worktree_dirty(self.wt))
        self.assertFalse(dirty)

    def test_verification_clean_worktree_check(self):
        task = ManagedTask(
            project="repo", task_id="t1", repo_root=str(self.repo), branch="task", base_ref="main",
            base_sha=None, worktree=str(self.wt), goal="g", acceptance_cmd=None, allowed_paths=(),
            tier=2, executor="codex", model="m", state="verifying", herdr_pane_id=None,
            herdr_agent=None, herdr_state=None, backend=None, review_rounds=0, last_review_lane=None,
            reason=None, created_at="2026-12-01T10:00:00Z", updated_at="2026-12-01T10:00:00Z",
            started_at=None, completed_at=None,
        )
        report = self.assertIndexUntouched(
            self.wt, lambda: run_verification(task, use_verify_slot=False, now_iso="2026-12-01T12:00:00Z"))
        clean = next(check for check in report.checks if check.name == "clean_worktree")
        self.assertTrue(clean.passed, clean.summary)

    def test_stop_hook_no_change_probe(self):
        task = types.SimpleNamespace(worktree=str(self.wt), base_sha=self.base_sha, base_ref="main")
        self.assertTrue(self.assertIndexUntouched(self.wt, lambda: hooks._worktree_has_no_changes(task)))

    def test_destructive_command_context(self):
        reason = self.assertIndexUntouched(self.wt, lambda: guardrails._destructive_reason(self.wt))
        self.assertIn("dirty=no", reason)

    def test_container_preflight_on_a_linked_worktree(self):
        make_stat_dirty(self.wt)
        before = index_snapshot(self.wt)
        staged, *_ = containers.prepare_container_workspace(self.wt)
        self.addCleanup(shutil.rmtree, staged, ignore_errors=True)
        self.assertEqual(index_snapshot(self.wt), before, "the index was rewritten by a read-only status call")

    def test_container_dirty_check_of_a_tree(self):
        self.assertFalse(self.assertIndexUntouched(self.repo, lambda: containers._is_git_tree_dirty(self.repo)))

    def test_container_dirty_check_of_a_nested_repository(self):
        nested = self.repo / "vendor" / "lib"
        nested.mkdir(parents=True)
        git(nested, "init", "-q", "-b", "main")
        (nested / "n.py").write_text("N = 1\n", encoding="utf-8")
        git(nested, "add", "-A")
        git(nested, "commit", "-q", "-m", "nested")
        (self.repo / ".gitignore").write_text("vendor/\n", encoding="utf-8")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-q", "-m", "ignore nested")
        make_stat_dirty(nested, "n.py")
        before = index_snapshot(nested)
        self.assertFalse(containers._is_git_tree_dirty(self.repo))
        self.assertEqual(index_snapshot(nested), before, "the nested index was rewritten by a read-only status call")


class SubmoduleStatusTests(RepoCase):
    def test_container_preflight_checks_a_submodule_lock_free(self):
        lib = self.root / "lib"
        lib.mkdir()
        git(lib, "init", "-q", "-b", "main")
        git(lib, "config", "commit.gpgsign", "false")
        (lib / "n.py").write_text("N = 1\n", encoding="utf-8")
        git(lib, "add", "-A")
        git(lib, "commit", "-q", "-m", "lib")
        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "vendor/lib")
        git(self.repo, "commit", "-q", "-m", "add submodule")
        sub = self.repo / "vendor" / "lib"
        make_stat_dirty(sub, "n.py")
        before = index_snapshot(sub)
        staged, *_ = containers.prepare_container_workspace(self.repo)
        self.addCleanup(shutil.rmtree, staged, ignore_errors=True)
        self.assertEqual(index_snapshot(sub), before, "the submodule index was rewritten by a read-only status call")


class MergeQueueStatusTests(RepoCase):
    def spy(self, on_update_ref):
        """Run real git for every call; run on_update_ref right after the integration reset's update-ref."""
        real_run = subprocess.run

        def run(cmd, *args, **kwargs):
            result = real_run(cmd, *args, **kwargs)
            if isinstance(cmd, list) and "update-ref" in cmd:
                on_update_ref()
            return result

        shim = {name: getattr(subprocess, name) for name in dir(subprocess) if not name.startswith("__")}
        shim["run"] = run
        return patch.object(dag, "subprocess", types.SimpleNamespace(**shim))

    def test_integration_restore_checks_stay_lock_free(self):
        snapshots = []

        def perturb():
            make_stat_dirty(self.wt)
            snapshots.append(index_snapshot(self.wt))

        with self.spy(perturb):
            dag._restore_worktree_to_sha(self.wt, self.base_sha)
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(index_snapshot(self.wt), snapshots[0], "the index was rewritten by a read-only status call")

    def queue(self, **kwargs):
        return dag.run_wave_merge_queue(
            self.repo, wave_branch="wave/x", base_ref="main", admission_fn=lambda task_id, sha: (True, "ok"), **kwargs)

    def candidate(self):
        git(self.repo, "checkout", "-q", "-b", "feat", "main")
        (self.repo / "c.py").write_text("C = 1\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "candidate")
        sha = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        return sha

    def test_reused_integration_worktree_is_inspected_lock_free(self):
        report = self.queue(task_candidates=[])
        queue_wt = Path(report.worktree_path)
        make_stat_dirty(queue_wt)
        before = index_snapshot(queue_wt)
        self.queue(task_candidates=[])
        self.assertEqual(index_snapshot(queue_wt), before, "the index was rewritten by a read-only status call")

    def test_post_check_dirtiness_probe_is_lock_free(self):
        sha = self.candidate()
        seen = []

        def check_runner(cmd, cwd, timeout_sec=180.0):
            make_stat_dirty(cwd, "c.py")
            seen.append((Path(cwd), index_snapshot(cwd)))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        report = self.queue(task_candidates=[("t1", sha, "true")], check_runner=check_runner)
        self.assertEqual(report.merged_tasks, ("t1",))
        (queue_wt, snapshot), = seen
        self.assertEqual(index_snapshot(queue_wt), snapshot, "the index was rewritten by a read-only status call")


WRAPPER = r'''#!%(python)s
import os, subprocess, sys

REAL = %(git)r
HERE = %(here)r
argv = sys.argv[1:]


def delegate():
    os.execv(REAL, [REAL, *argv])


index, flag, cdir = 0, False, os.getcwd()
while index < len(argv):
    word = argv[index]
    if word == "-C":
        cdir = os.path.join(cdir, argv[index + 1])
        index += 2
    elif word == "-c":
        index += 2
    elif word == "--no-optional-locks":
        flag = True
        index += 1
    elif word.startswith("-"):
        index += 1
    else:
        break
if index >= len(argv) or argv[index] != "status" or not os.path.exists(HERE + "/worker-started"):
    delegate()
wanted = open(HERE + "/worker-started").read()
raw = subprocess.run([REAL, "-C", cdir, "rev-parse", "--git-path", "index.lock"],
                     capture_output=True, text=True).stdout.strip()
lock = os.path.realpath(raw if os.path.isabs(raw) else os.path.join(cdir, raw))
if lock != wanted:
    delegate()
try:
    os.close(os.open(HERE + "/status-claimed", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
except FileExistsError:
    delegate()
if flag:
    with open(HERE + "/status-seen", "w") as pipe:
        pipe.write("free")
    delegate()
os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))  # simulated index.lock
with open(HERE + "/status-seen", "w") as pipe:
    pipe.write("locked")
with open(HERE + "/worker-done") as pipe:
    pipe.read()
os.unlink(lock)
delegate()
'''

OVERLAP_WORKER = r'''
import json, os, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
GIT = %(git)r
worktree = Path(sys.argv[1])


def git(*args):
    return subprocess.run(
        [GIT, "-C", str(worktree), "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "commit.gpgsign=false", *args], capture_output=True, text=True)


raw = git("rev-parse", "--git-path", "index.lock").stdout.strip()
lock = os.path.realpath(raw if os.path.isabs(raw) else worktree / raw)
(HERE / "worker-started.tmp").write_text(lock)
os.replace(HERE / "worker-started.tmp", HERE / "worker-started")
mode = (HERE / "status-seen").read_text()  # blocks until one status call reached the wrapper
(worktree / "src").mkdir(exist_ok=True)
(worktree / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
add = git("add", "-A", "--", "src/a.py")
commit = git("commit", "-q", "-m", "fixture work") if add.returncode == 0 else add
(HERE / "outcome.json").write_text(json.dumps(
    {"mode": mode, "add": add.returncode, "commit": commit.returncode, "stderr": add.stderr + commit.stderr}))
if mode == "locked":
    (HERE / "worker-done").write_text("done")  # lets the wrapper drop the simulated lock
if add.returncode or commit.returncode:
    sys.exit(1)
sys.stdout.write(json.dumps({"total_cost_usd": 0.0, "cost_status": "zero_fixture"}))
'''


class LoopStatusOverlapTests(e2e.LoopCliE2EBase):
    """The loop's own status checks must not collide with the worker's 'git add' and 'git commit'.

    The index.lock collision is SIMULATED by a wrapper first on PATH: when 'git status' omits
    '--no-optional-locks', the wrapper holds the worktree's index.lock across the worker's real
    'git add -A' and 'git commit'. With the flag it takes no lock and runs real git. Named
    pipes order the steps; there is no sleep and no retry.
    """

    def setUp(self):
        super().setUp()
        (self.fixture_dir / "worker.py").write_text(OVERLAP_WORKER % {"git": GIT}, encoding="utf-8")
        bindir = self.root / "bin"
        bindir.mkdir()
        wrapper = bindir / "git"
        wrapper.write_text(WRAPPER % {"python": sys.executable, "git": GIT, "here": str(self.fixture_dir)},
                           encoding="utf-8")
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
        for name in ("status-seen", "worker-done"):
            os.mkfifo(self.fixture_dir / name)
        patcher = patch.dict(os.environ, {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_worker_commits_while_the_loop_polls_status(self):
        self.write_goal([{"id": "t1", "paths": ["src/a.py"], "acceptance": "test -f src/a.py"}])
        code, payload, out, err = self.start(spend="0.5")
        outcome = json.loads((self.fixture_dir / "outcome.json").read_text(encoding="utf-8"))
        self.assertEqual(outcome["mode"], "free", "the loop's status call took the simulated index.lock")
        self.assertEqual((outcome["add"], outcome["commit"]), (0, 0), outcome["stderr"])
        self.assertEqual(code, 0, err + out)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["verified_merged_count"], 1)
        self.assertEqual(self.git("show", "wave/e2e:src/a.py"), "A = 1")
