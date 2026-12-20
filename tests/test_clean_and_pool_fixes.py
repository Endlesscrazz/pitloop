"""Two-sided regression tests for `ocx clean --into` / `--dry-run` parity and `ocx pool` mapping."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from ocx.cli import main
from ocx.contracts import build_contract
from ocx.state_machine import TaskStateMachine


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _make_repo(root: Path, name: str = "demo") -> Path:
    repo = root / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


class CleanIntoAndDryRunParityTests(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_clean_into_wave_and_dry_run_verdict_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"
            base_sha = _git(repo, "rev-parse", "main")

            # Cut a task pinned to an immutable base SHA (wave packet pattern)
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "pkt-wave", "--repo", str(repo), "--base", base_sha, "--goal", "wave work", "--json",
            ])
            self.assertEqual(code, 0, err)
            task = json.loads(out)["task"]
            wt = Path(task["worktree"])
            branch = task["branch"]

            # Make a commit on the task branch and merge it into a wave branch (not main/base_sha)
            (wt / "feature.py").write_text("X = 1\n", encoding="utf-8")
            _git(wt, "add", "feature.py")
            _git(wt, "commit", "-m", "implement feature")
            _git(repo, "checkout", "-b", "wave/r1", base_sha)
            _git(repo, "merge", "--no-ff", branch, "-m", "merge into wave")
            _git(repo, "checkout", "main")

            # 1) Without --into: BOTH --dry-run and real run FAIL with identical verdict
            dry_code, _, dry_err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clean", "pkt-wave", "--keep-branch", "--dry-run", "--json",
            ])
            real_code, _, real_err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clean", "pkt-wave", "--keep-branch", "--json",
            ])
            self.assertEqual(dry_code, 1)
            self.assertEqual(real_code, 1)
            self.assertIn(f"Branch {branch} is not merged into {base_sha}", dry_err)
            self.assertIn(f"Branch {branch} is not merged into {base_sha}", real_err)
            self.assertTrue(wt.is_dir())

            # 2) Unknown --into ref: BOTH --dry-run and real run FAIL CLOSED (no silent fallback to HEAD)
            bad_dry_code, _, _ = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clean", "pkt-wave", "--into", "refs/heads/does-not-exist", "--dry-run", "--json",
            ])
            bad_real_code, _, _ = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clean", "pkt-wave", "--into", "refs/heads/does-not-exist", "--json",
            ])
            self.assertEqual(bad_dry_code, 1)
            self.assertEqual(bad_real_code, 1)

            # 3) Dirty worktree even when merged into wave/r1: BOTH --dry-run and real run FAIL
            dirty_file = wt / "scratch.tmp"
            dirty_file.write_text("uncommitted\n", encoding="utf-8")
            dirty_dry, _, dirty_dry_err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clean", "pkt-wave", "--into", "wave/r1", "--keep-branch", "--dry-run", "--json",
            ])
            dirty_real, _, dirty_real_err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clean", "pkt-wave", "--into", "wave/r1", "--keep-branch", "--json",
            ])
            self.assertEqual(dirty_dry, 1)
            self.assertEqual(dirty_real, 1)
            self.assertIn("uncommitted changes", dirty_dry_err)
            self.assertIn("uncommitted changes", dirty_real_err)
            # With --force, --dry-run previews without removing
            force_dry, force_out, force_err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clean", "pkt-wave", "--into", "wave/r1", "--keep-branch", "--force", "--dry-run", "--json",
            ])
            self.assertEqual(force_dry, 0, force_err)
            self.assertTrue(json.loads(force_out)["dirty"])
            self.assertTrue(wt.is_dir())
            dirty_file.unlink()

            # 4) Clean worktree + --into wave/r1: BOTH --dry-run and real run PASS without --force
            ok_dry, ok_dry_out, ok_dry_err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clean", "pkt-wave", "--into", "wave/r1", "--keep-branch", "--dry-run", "--json",
            ])
            self.assertEqual(ok_dry, 0, ok_dry_err)
            dry_payload = json.loads(ok_dry_out)
            self.assertTrue(dry_payload["dry_run"])
            self.assertTrue(dry_payload["merged"])
            self.assertFalse(dry_payload["dirty"])
            self.assertEqual(dry_payload["merge_target"], "wave/r1")
            self.assertTrue(wt.is_dir())

            ok_real, ok_real_out, ok_real_err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clean", "pkt-wave", "--into", "wave/r1", "--keep-branch", "--json",
            ])
            self.assertEqual(ok_real, 0, ok_real_err)
            real_payload = json.loads(ok_real_out)
            self.assertEqual(real_payload["task"]["state"], "archived")
            self.assertTrue(real_payload["removal"]["removed_worktree"])
            self.assertFalse(real_payload["removal"]["deleted_branch"])
            self.assertFalse(wt.exists())
            # Branch preserved via --keep-branch
            self.assertTrue(_git(repo, "rev-parse", "--verify", branch))

    def test_clean_merged_into_wave_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"
            base_sha = _git(repo, "rev-parse", "main")

            for tid in ("pkt-in-wave", "pkt-unmerged"):
                code, _, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "cut", tid, "--repo", str(repo), "--base", base_sha, "--goal", tid, "--json",
                ])
                self.assertEqual(code, 0, err)

            with TaskStateMachine(db_path, state_path) as sm:
                t_in = sm.find_task("pkt-in-wave")
                t_un = sm.find_task("pkt-unmerged")
            wt_in = Path(t_in.worktree)
            wt_un = Path(t_un.worktree)
            (wt_in / "a.py").write_text("A = 1\n", encoding="utf-8")
            _git(wt_in, "add", "a.py")
            _git(wt_in, "commit", "-m", "a")
            (wt_un / "b.py").write_text("B = 2\n", encoding="utf-8")
            _git(wt_un, "add", "b.py")
            _git(wt_un, "commit", "-m", "b")

            _git(repo, "checkout", "-b", "wave/r2", base_sha)
            _git(repo, "merge", "--no-ff", t_in.branch, "-m", "merge pkt-in-wave")
            _git(repo, "checkout", "main")

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clean", "--merged", "--into", "wave/r2", "--keep-branch", "--dry-run", "--json",
            ])
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            self.assertEqual([c["task_id"] for c in data["cleaned"]], ["pkt-in-wave"])
            self.assertEqual([s["task_id"] for s in data["skipped"]], ["pkt-unmerged"])


class CleanTreeEqualRecutTests(unittest.TestCase):
    """A superseded v1 branch whose tree equals a merged -v2 re-cut cleans without --force."""

    def setUp(self) -> None:
        patcher = patch.dict(os.environ, {"OCX_DISABLE_AUTO_SYNC": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def _setup(self, root: Path, *, v1_content: str = "X = 1\n"):
        repo = _make_repo(root)
        common = ["--db", str(root / "ocx.db"), "--state-out", str(root / "state.json")]
        branches = {}
        worktrees = {}
        for tid, content in (("pkt-v1", v1_content), ("pkt-v2", "X = 1\n")):
            code, out, err = self._run_cli(
                [*common, "cut", tid, "--repo", str(repo), "--base", "main", "--goal", tid, "--json"])
            self.assertEqual(code, 0, err)
            task = json.loads(out)["task"]
            worktrees[tid], branches[tid] = Path(task["worktree"]), task["branch"]
            (worktrees[tid] / "feature.py").write_text(content, encoding="utf-8")
            _git(worktrees[tid], "add", "feature.py")
            _git(worktrees[tid], "commit", "-m", f"work {tid}")
        _git(repo, "merge", "--ff-only", branches["pkt-v2"])
        (repo / "later.txt").write_text("later\n", encoding="utf-8")
        _git(repo, "add", "later.txt")
        _git(repo, "commit", "-m", "later work on main")
        return repo, common, branches, worktrees

    def _branch_exists(self, repo: Path, branch: str) -> bool:
        return subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
            capture_output=True, text=True,
        ).returncode == 0

    def test_clean_task_accepts_tree_equal_recut_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, common, branches, worktrees = self._setup(Path(tmp))
            code, out, err = self._run_cli([*common, "clean", "pkt-v1", "--dry-run", "--json"])
            self.assertEqual(code, 0, err)
            preview = json.loads(out)
            self.assertTrue(preview["merged"])
            self.assertTrue(preview["merged_via_tree_match"])
            self.assertTrue(worktrees["pkt-v1"].is_dir())
            code, out, err = self._run_cli([*common, "clean", "pkt-v1", "--json"])
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["task"]["state"], "archived")
            self.assertTrue(payload["removal"]["deleted_branch"])
            self.assertFalse(worktrees["pkt-v1"].exists())
            self.assertFalse(self._branch_exists(repo, branches["pkt-v1"]))

    def test_clean_task_with_into_ref_accepts_tree_equal_recut(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, common, branches, _worktrees = self._setup(Path(tmp))
            code, _out, err = self._run_cli([*common, "clean", "pkt-v1", "--into", "main", "--json"])
            self.assertEqual(code, 0, err)
            self.assertFalse(self._branch_exists(repo, branches["pkt-v1"]))

    def test_clean_merged_cleans_tree_equal_recut(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, common, branches, _worktrees = self._setup(Path(tmp))
            code, out, err = self._run_cli([*common, "clean", "--merged", "--dry-run", "--json"])
            self.assertEqual(code, 0, err)
            self.assertIn("pkt-v1", [c["task_id"] for c in json.loads(out)["cleaned"]])
            code, out, err = self._run_cli([*common, "clean", "--merged", "--json"])
            self.assertEqual(code, 0, err)
            self.assertIn("pkt-v1", [c["task_id"] for c in json.loads(out)["cleaned"]])
            self.assertFalse(self._branch_exists(repo, branches["pkt-v1"]))

    def test_clean_refuses_branch_with_different_tree_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, common, branches, worktrees = self._setup(Path(tmp), v1_content="X = 999\n")
            code, _out, err = self._run_cli([*common, "clean", "pkt-v1", "--json"])
            self.assertEqual(code, 1)
            self.assertIn("not merged", err)
            self.assertTrue(worktrees["pkt-v1"].is_dir())
            self.assertTrue(self._branch_exists(repo, branches["pkt-v1"]))
            code, out, err = self._run_cli([*common, "clean", "--merged", "--json"])
            self.assertEqual(code, 0, err)
            data = json.loads(out)
            self.assertEqual([s["task_id"] for s in data["skipped"] if s["task_id"] == "pkt-v1"], ["pkt-v1"])
            self.assertTrue(self._branch_exists(repo, branches["pkt-v1"]))


class PoolPaneMappingTests(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_pool_prefers_active_then_newest_and_omits_free_and_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "ocx.db"
            state_path = root / "state.json"

            with TaskStateMachine(db_path, state_path) as sm:
                for tid in (
                    "old-on-p3D", "new-on-p3D",
                    "old-on-p31", "active-on-p31",
                    "stale-on-free-p3E", "closed-on-p3F",
                ):
                    sm.create_task(
                        build_contract(
                            project="demo",
                            task_id=tid,
                            repo_root=str(root),
                            branch=f"session/{tid}",
                            base_ref="main",
                            base_sha="abc123",
                            worktree=str(root / tid),
                            goal=tid,
                        ),
                        publish=False,
                    )

            # Seed pre-cutover duplicate herdr_pane_id rows directly via SQLite (reproducing live DB)
            conn = sqlite3.connect(str(db_path))
            try:
                rows = [
                    # p3D: older ready_to_merge vs newer needs_you
                    ("ready_to_merge", "w1:p3D", "idle", "2026-12-03T23:15:17Z", "old-on-p3D"),
                    ("needs_you", "w1:p3D", "blocked", "2026-12-06T02:06:03Z", "new-on-p3D"),
                    # p31: active running beats newer non-active row
                    ("ready_to_merge", "w1:p31", "done", "2026-12-06T03:00:00Z", "old-on-p31"),
                    ("running", "w1:p31", "working", "2026-12-06T01:58:49Z", "active-on-p31"),
                    # p3E: free pane must NOT inherit stale historical row
                    ("ready_to_merge", "w1:p3E", "idle", "2026-12-04T01:41:18Z", "stale-on-free-p3E"),
                    # p3F: explicitly closed task must NOT claim an occupied pane
                    ("ready_to_merge", "w1:p3F", "closed", "2026-12-06T03:10:00Z", "closed-on-p3F"),
                ]
                for state, pane, hstate, ts, tid in rows:
                    conn.execute(
                        "UPDATE tasks SET state = ?, herdr_pane_id = ?, herdr_state = ?, updated_at = ? WHERE task_id = ?",
                        (state, pane, hstate, ts, tid),
                    )
                conn.commit()
            finally:
                conn.close()

            fake_slots = [
                {"session": "demo-session", "tab_id": "t1", "tab_label": "6-executor-sessions", "pane_id": "w1:p3D", "free": False, "agent": "claude", "agent_status": "idle", "reserved": False, "title": "p3D"},
                {"session": "demo-session", "tab_id": "t1", "tab_label": "6-executor-sessions", "pane_id": "w1:p31", "free": False, "agent": "claude", "agent_status": "working", "reserved": True, "title": "p31"},
                {"session": "demo-session", "tab_id": "t1", "tab_label": "6-executor-sessions", "pane_id": "w1:p3E", "free": True, "agent": None, "agent_status": "unknown", "reserved": False, "title": "zsh"},
                {"session": "demo-session", "tab_id": "t1", "tab_label": "6-executor-sessions", "pane_id": "w1:p3F", "free": False, "agent": "claude", "agent_status": "idle", "reserved": False, "title": "manual"},
            ]

            with patch("ocx.cli.inspect_executor_pool", return_value=fake_slots) as mock_inspect:
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "pool", "--json",
                ])

            self.assertEqual(code, 0, err)
            mock_inspect.assert_called_once()
            self.assertIn("w1:p31", mock_inspect.call_args.kwargs["reserved_panes"])
            by_id = {s["pane_id"]: s for s in json.loads(out)["slots"]}

            self.assertEqual(by_id["w1:p3D"]["ocx_task_id"], "new-on-p3D")
            self.assertEqual(by_id["w1:p3D"]["ocx_state"], "needs_you")
            self.assertEqual(by_id["w1:p31"]["ocx_task_id"], "active-on-p31")
            self.assertEqual(by_id["w1:p31"]["ocx_state"], "running")
            self.assertNotIn("ocx_task_id", by_id["w1:p3E"])
            self.assertNotIn("ocx_task_id", by_id["w1:p3F"])


class _RepoWithOriginCase(unittest.TestCase):
    """Real repository plus a local bare origin; hermetic config via OCX_CONFIG_PATH."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = _make_repo(self.root)
        self.origin = self.root / "origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(self.origin)], capture_output=True, check=True)
        _git(self.repo, "remote", "add", "origin", str(self.origin))
        _git(self.repo, "push", "origin", "main")
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        self.config_path = self.root / "config.json"
        self.config_path.write_text("{}", encoding="utf-8")
        patcher = patch.dict(os.environ, {"OCX_CONFIG_PATH": str(self.config_path), "OCX_DISABLE_AUTO_SYNC": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--db", str(self.db), "--state-out", str(self.state), *argv])
        return code, out.getvalue(), err.getvalue()

    def cut(self, task_id: str, *extra: str) -> tuple[Path, str]:
        code, out, err = self.run_cli("cut", task_id, "--repo", str(self.repo), "--goal", task_id, "--json", *extra)
        self.assertEqual(code, 0, err)
        task = json.loads(out)["task"]
        return Path(task["worktree"]), task["branch"]

    def commit_in(self, worktree: Path, name: str) -> None:
        (worktree / name).write_text(name, encoding="utf-8")
        _git(worktree, "add", name)
        _git(worktree, "commit", "-m", f"add {name}")

    def remote_branches(self) -> set[str]:
        out = _git(self.repo, "ls-remote", "--heads", "origin")
        return {line.split("\t")[1].removeprefix("refs/heads/") for line in out.splitlines()}

    def task_state(self, task_id: str) -> str:
        with TaskStateMachine(self.db, self.state) as sm:
            return sm.find_task(task_id).state


class CleanDeleteRemoteTests(_RepoWithOriginCase):
    def push_and_merge(self, task_id: str, *extra: str) -> tuple[Path, str]:
        worktree, branch = self.cut(task_id, *extra)
        self.commit_in(worktree, f"{task_id}.txt")
        _git(worktree, "push", "origin", branch)
        _git(self.repo, "merge", "--no-ff", branch, "-m", f"merge {task_id}")
        return worktree, branch

    def test_delete_remote_removes_merged_branch_and_dry_run_does_not(self) -> None:
        worktree, branch = self.push_and_merge("pkt-merged")
        code, out, err = self.run_cli("clean", "pkt-merged", "--into", "main", "--delete-remote", "--dry-run", "--json")
        self.assertEqual(code, 0, err)
        preview = json.loads(out)
        self.assertTrue(preview["remote"]["would_delete_remote"])
        self.assertIn(branch, self.remote_branches())
        self.assertTrue(worktree.is_dir())
        code, out, err = self.run_cli("clean", "pkt-merged", "--into", "main", "--delete-remote", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["remote"]["remote_branch_deleted"])
        self.assertEqual(payload["remote"]["remote_proof"], "merged")
        self.assertNotIn(branch, self.remote_branches())
        self.assertIn("main", self.remote_branches())
        self.assertEqual(self.task_state("pkt-merged"), "archived")

    def test_without_flag_remote_branch_is_left_alone(self) -> None:
        _, branch = self.push_and_merge("pkt-optin")
        code, _, err = self.run_cli("clean", "pkt-optin", "--into", "main", "--json")
        self.assertEqual(code, 0, err)
        self.assertIn(branch, self.remote_branches())

    def test_force_does_not_bypass_missing_proof(self) -> None:
        worktree, branch = self.cut("pkt-unproven")
        self.commit_in(worktree, "unmerged.txt")
        _git(worktree, "push", "origin", branch)
        for flags in (("--dry-run",), ()):
            code, _, err = self.run_cli("clean", "pkt-unproven", "--into", "main", "--force", "--delete-remote", *flags)
            self.assertEqual(code, 1)
            self.assertIn("no_merge_or_tag_proof", err)
        self.assertIn(branch, self.remote_branches())
        self.assertTrue(worktree.is_dir())
        self.assertEqual(_git(self.repo, "rev-parse", "--verify", branch), _git(worktree, "rev-parse", "HEAD"))
        self.assertNotEqual(self.task_state("pkt-unproven"), "archived")

    def test_tag_on_remote_sha_allows_deleting_unmerged_branch(self) -> None:
        worktree, branch = self.cut("pkt-tagged")
        self.commit_in(worktree, "tagged.txt")
        _git(worktree, "push", "origin", branch)
        _git(worktree, "tag", "archive-pkt-tagged")
        code, out, err = self.run_cli("clean", "pkt-tagged", "--into", "main", "--force", "--delete-remote", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["remote"]["remote_proof"], "tagged")
        self.assertNotIn(branch, self.remote_branches())

    def test_protected_branches_survive_even_with_force(self) -> None:
        self.config_path.write_text(json.dumps({"guardrails": {"protected_branches": ["team/frozen"]}}), encoding="utf-8")
        for index, name in enumerate(("wave/r1-hotfix", "release/v1", "stage/x", "integ/x", "team/frozen")):
            task_id = f"pkt-prot-{index}"
            worktree, branch = self.push_and_merge(task_id, "--branch", name)
            self.assertEqual(branch, name)
            code, _, err = self.run_cli("clean", task_id, "--into", "main", "--force", "--delete-remote")
            self.assertEqual(code, 1, name)
            self.assertIn("protected_", err)
            self.assertIn(name, self.remote_branches())
            self.assertTrue(worktree.is_dir())

    def test_unreachable_origin_leaves_single_task_untouched(self) -> None:
        for task_id, pushed in (("pkt-unreach-a", False), ("pkt-unreach-b", True)):
            with self.subTest(task_id=task_id, pushed=pushed):
                worktree, branch = self.cut(task_id)
                self.commit_in(worktree, f"{task_id}.txt")
                if pushed:
                    _git(worktree, "push", "origin", branch)
                _git(self.repo, "merge", "--no-ff", branch, "-m", f"merge {task_id}")
                _git(self.repo, "remote", "set-url", "origin", str(self.root / "no-such-origin.git"))
                if not pushed:
                    # Without a tracking ref nothing can be verified, so the preview refuses too.
                    code, _, err = self.run_cli("clean", task_id, "--into", "main", "--delete-remote", "--dry-run")
                    self.assertEqual(code, 1, err)
                # With a stale tracking ref the preview may pass, but the real push must fail cleanly.
                code, _, err = self.run_cli("clean", task_id, "--into", "main", "--delete-remote")
                self.assertEqual(code, 1, err)
                self.assertTrue(worktree.is_dir())
                self.assertTrue(_git(self.repo, "rev-parse", "--verify", branch))
                self.assertNotEqual(self.task_state(task_id), "archived")
                _git(self.repo, "remote", "set-url", "origin", str(self.origin))

    def test_sweep_skips_remote_when_origin_unreachable_but_cleans_locally(self) -> None:
        worktree, branch = self.cut("pkt-sweep-unreach")
        self.commit_in(worktree, "x.txt")
        _git(self.repo, "merge", "--no-ff", branch, "-m", "merge")
        _git(self.repo, "remote", "set-url", "origin", str(self.root / "no-such-origin.git"))
        code, out, err = self.run_cli("clean", "--merged", "--into", "main", "--delete-remote", "--json")
        self.assertEqual(code, 0, err)
        remote = json.loads(out)["cleaned"][0]["remote"]
        self.assertEqual(remote["remote_skipped_reason"], "remote_unreachable")
        self.assertEqual(self.task_state("pkt-sweep-unreach"), "archived")

    def test_missing_remote_branch_is_reported_without_error(self) -> None:
        worktree, branch = self.cut("pkt-local-only")
        _git(self.repo, "merge", "--no-ff", branch, "-m", "merge", "--allow-unrelated-histories")
        code, out, err = self.run_cli("clean", "pkt-local-only", "--into", "main", "--delete-remote", "--json")
        self.assertEqual(code, 0, err)
        remote = json.loads(out)["remote"]
        self.assertFalse(remote["remote_branch_deleted"])
        self.assertEqual(remote["remote_skipped_reason"], "remote_not_found")

    def test_sweep_deletes_proven_remote_and_skips_unproven_with_reason(self) -> None:
        _, good_branch = self.push_and_merge("pkt-sweep-good")
        worktree, ahead_branch = self.push_and_merge("pkt-sweep-ahead")
        self.commit_in(worktree, "remote-extra.txt")
        _git(worktree, "push", "origin", ahead_branch)
        _git(worktree, "reset", "--hard", "HEAD~1")
        code, out, err = self.run_cli("clean", "--merged", "--into", "main", "--delete-remote", "--dry-run", "--json")
        self.assertEqual(code, 0, err)
        preview = {item["task_id"]: item["remote"] for item in json.loads(out)["cleaned"]}
        self.assertTrue(preview["pkt-sweep-good"]["would_delete_remote"])
        self.assertEqual(preview["pkt-sweep-ahead"]["remote_skipped_reason"], "no_merge_or_tag_proof")
        self.assertTrue({good_branch, ahead_branch} <= self.remote_branches())
        code, out, err = self.run_cli("clean", "--merged", "--into", "main", "--delete-remote", "--json")
        self.assertEqual(code, 0, err)
        result = {item["task_id"]: item["remote"] for item in json.loads(out)["cleaned"]}
        self.assertTrue(result["pkt-sweep-good"]["remote_branch_deleted"])
        self.assertFalse(result["pkt-sweep-ahead"]["remote_branch_deleted"])
        self.assertEqual(result["pkt-sweep-ahead"]["remote_skipped_reason"], "no_merge_or_tag_proof")
        self.assertEqual(self.remote_branches() & {good_branch, ahead_branch}, {ahead_branch})


class CleanMissingBranchTests(_RepoWithOriginCase):
    def drop_local_branch(self, task_id: str, *, keep_worktree: bool, push: bool = False) -> Path:
        worktree, branch = self.cut(task_id)
        if push:
            _git(worktree, "push", "origin", branch)
        if keep_worktree:
            _git(worktree, "checkout", "--detach")
        else:
            _git(self.repo, "worktree", "remove", "--force", str(worktree))
        _git(self.repo, "branch", "-D", branch)
        return worktree

    def rows(self, *argv: str) -> dict[str, dict]:
        code, out, err = self.run_cli("clean", *argv, "--json")
        self.assertEqual(code, 0, err)
        return {row["task_id"]: row for row in json.loads(out)["missing"]}

    def build_scenarios(self) -> dict[str, Path]:
        worktrees = {
            "gone-ok": self.drop_local_branch("gone-ok", keep_worktree=False),
            "gone-remote": self.drop_local_branch("gone-remote", keep_worktree=False, push=True),
            "gone-dirty": self.drop_local_branch("gone-dirty", keep_worktree=True),
            "gone-clean-wt": self.drop_local_branch("gone-clean-wt", keep_worktree=True),
            "gone-running": self.drop_local_branch("gone-running", keep_worktree=False),
        }
        (worktrees["gone-dirty"] / "scratch.txt").write_text("uncommitted", encoding="utf-8")
        with TaskStateMachine(self.db, self.state) as sm:
            sm.transition_task("demo", "gone-running", "running", source="test")
        self.cut("still-here")
        return worktrees

    def test_check_missing_reports_only_rows_without_local_branch(self) -> None:
        self.build_scenarios()
        rows = self.rows("--check-missing")
        self.assertEqual(set(rows), {"gone-ok", "gone-remote", "gone-dirty", "gone-clean-wt", "gone-running"})
        self.assertTrue(rows["gone-ok"]["eligible_to_prune"])
        self.assertFalse(rows["gone-ok"]["worktree_exists"])
        self.assertFalse(rows["gone-ok"]["remote_branch_exists"])
        self.assertFalse(rows["gone-remote"]["eligible_to_prune"])
        self.assertTrue(rows["gone-remote"]["remote_branch_exists"])
        self.assertFalse(rows["gone-dirty"]["eligible_to_prune"])
        self.assertTrue(rows["gone-dirty"]["worktree_dirty"])
        self.assertTrue(rows["gone-clean-wt"]["eligible_to_prune"])
        self.assertTrue(rows["gone-clean-wt"]["worktree_exists"])
        self.assertFalse(rows["gone-running"]["eligible_to_prune"])
        self.assertEqual(rows["gone-running"]["state"], "running")
        for task_id in rows:
            self.assertNotEqual(self.task_state(task_id), "archived")

    def test_check_missing_text_output_lists_rows(self) -> None:
        self.build_scenarios()
        code, out, err = self.run_cli("clean", "--check-missing", "--project", "demo")
        self.assertEqual(code, 0, err)
        self.assertIn("Missing-branch rows: 5 · eligible: 2", out)
        code, out, _ = self.run_cli("clean", "--check-missing", "--project", "other-project")
        self.assertIn("Missing-branch rows: 0", out)

    def test_prune_missing_dry_run_does_not_mutate(self) -> None:
        worktrees = self.build_scenarios()
        rows = self.rows("--prune-missing", "--dry-run")
        self.assertTrue(rows["gone-ok"]["eligible_to_prune"])
        self.assertFalse(any(row["pruned"] for row in rows.values()))
        for task_id in rows:
            self.assertNotEqual(self.task_state(task_id), "archived")
        self.assertTrue(worktrees["gone-clean-wt"].is_dir())

    def test_prune_missing_archives_only_eligible_rows(self) -> None:
        worktrees = self.build_scenarios()
        rows = self.rows("--prune-missing")
        self.assertEqual({tid for tid, row in rows.items() if row["pruned"]}, {"gone-ok", "gone-clean-wt"})
        self.assertEqual(self.task_state("gone-ok"), "archived")
        self.assertEqual(self.task_state("gone-clean-wt"), "archived")
        self.assertFalse(worktrees["gone-clean-wt"].exists())
        self.assertTrue(rows["gone-clean-wt"]["worktree_removed"])
        for task_id in ("gone-remote", "gone-dirty", "gone-running", "still-here"):
            self.assertNotEqual(self.task_state(task_id), "archived", task_id)
        self.assertTrue(worktrees["gone-dirty"].is_dir())
        self.assertEqual((worktrees["gone-dirty"] / "scratch.txt").read_text(encoding="utf-8"), "uncommitted")
        self.assertEqual(self.rows("--check-missing").keys(), {"gone-remote", "gone-dirty", "gone-running"})

    def dump_database(self) -> list[str]:
        connection = sqlite3.connect(str(self.db))
        try:
            return list(connection.iterdump())
        finally:
            connection.close()

    def test_check_and_dry_run_never_create_a_missing_database(self) -> None:
        for argv in (("--check-missing",), ("--prune-missing", "--dry-run")):
            with self.subTest(argv=argv):
                code, out, err = self.run_cli("clean", *argv, "--json")
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["missing"], [])
                self.assertFalse(self.db.exists())
                self.assertFalse(self.state.exists())

    def test_check_and_dry_run_never_alter_or_migrate_an_existing_database(self) -> None:
        self.build_scenarios()
        connection = sqlite3.connect(str(self.db))
        try:
            columns = [row[1] for row in connection.execute("PRAGMA table_info(verifications)")]
            self.assertIn("superseded", columns)
            connection.execute(
                "INSERT INTO verifications (project, task_id, base_sha, head_sha, passed, checks_json, "
                "secret_count, scope_violation_count, changed_files_json, duration_sec, created_at, superseded) "
                "VALUES ('demo', 'gone-ok', 'a', 'b', 1, '[]', 0, 0, '[]', 0.1, '2026-01-01T00:00:00Z', 0)")
            connection.commit()
        finally:
            connection.close()
        before = self.dump_database()
        state_before = self.state.read_bytes()
        for argv in (("--check-missing",), ("--prune-missing", "--dry-run")):
            with self.subTest(argv=argv):
                rows = self.rows(*argv)
                self.assertTrue(rows["gone-ok"]["eligible_to_prune"])
                self.assertEqual(self.dump_database(), before)
                self.assertEqual(self.state.read_bytes(), state_before)
        connection = sqlite3.connect(str(self.db))
        try:
            self.assertEqual(connection.execute("SELECT superseded FROM verifications").fetchone()[0], 0)
        finally:
            connection.close()

    def test_missing_flags_are_mutually_exclusive_with_other_modes(self) -> None:
        self.cut("some-task")
        for argv in (("some-task", "--check-missing"), ("--merged", "--prune-missing"),
                     ("--check-missing", "--prune-missing"), ("--check-missing", "--delete-remote")):
            with self.subTest(argv=argv):
                code, _, _ = self.run_cli("clean", *argv)
                self.assertEqual(code, 1)


class ProjectVerifyConfigTests(_RepoWithOriginCase):
    def configure(self, **project_settings: object) -> None:
        self.config_path.write_text(json.dumps({"projects": {"demo": project_settings}}), encoding="utf-8")

    def cut_committed(self, task_id: str) -> Path:
        worktree, _ = self.cut(task_id, "--acceptance", "printf acceptance-output")
        self.commit_in(worktree, "feature.txt")
        return worktree

    def verify_timeout_used(self, *extra: str) -> float:
        from ocx import cli as cli_module

        real = cli_module.run_verification
        with patch.object(cli_module, "run_verification", wraps=real) as spy:
            code, _, err = self.run_cli("verify", "pkt-v", "--json", *extra)
        self.assertEqual(code, 0, err)
        return spy.call_args.kwargs["timeout_sec"]

    def test_project_timeout_is_used_unless_cli_flag_is_given(self) -> None:
        self.cut_committed("pkt-v")
        self.assertEqual(self.verify_timeout_used(), 120.0)
        self.configure(verify_timeout_sec=600)
        self.assertEqual(self.verify_timeout_used(), 600)
        self.assertEqual(self.verify_timeout_used("--timeout", "45"), 45.0)

    def test_receipts_dir_holds_receipt_sidecar_and_logs_and_survives_clean(self) -> None:
        self.configure(receipts_dir="artifacts/receipts")
        worktree = self.cut_committed("pkt-r")
        relative = self.repo / "artifacts" / "receipts"
        code, out, err = self.run_cli("verify", "pkt-r", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["receipt_path"], str(relative / "pkt-r.receipt.json"))
        self.assertTrue((relative / "pkt-r.receipt.json").is_file())
        self.assertTrue((relative / "pkt-r.receipt.json.sha256").is_file())
        self.assertIn("acceptance-output", (relative / "pkt-r.verify-acceptance.log").read_text(encoding="utf-8"))
        self.assertFalse((worktree.parent / "pkt-r.receipt.json").exists())
        self.assertFalse((worktree.parent / "pkt-r.verify-acceptance.log").exists())
        code, out, err = self.run_cli("accept", "pkt-r", "--reason", "named checks passed", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["receipt_path"], str(relative / "pkt-r.receipt.json"))
        receipt = json.loads((relative / "pkt-r.receipt.json").read_text(encoding="utf-8"))
        self.assertIn("verify", receipt)
        # A human waiver lives in its own section; it never fabricates a critic review.
        self.assertNotIn("review", receipt)
        self.assertTrue(receipt["waiver"]["accepted_on_named_checks"])
        _git(self.repo, "merge", "--no-ff", "pitloop/pkt-r", "-m", "merge")
        code, _, err = self.run_cli("clean", "pkt-r", "--into", "main", "--json")
        self.assertEqual(code, 0, err)
        self.assertFalse(worktree.exists())
        for name in ("pkt-r.receipt.json", "pkt-r.receipt.json.sha256", "pkt-r.verify-acceptance.log"):
            self.assertTrue((relative / name).is_file(), name)

    def test_absolute_receipts_dir_and_explicit_receipt_out_precedence(self) -> None:
        absolute = self.root / "elsewhere"
        self.configure(receipts_dir=str(absolute))
        self.cut_committed("pkt-a")
        code, _, err = self.run_cli("verify", "pkt-a", "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue((absolute / "pkt-a.receipt.json").is_file())
        explicit = self.root / "explicit.receipt.json"
        code, _, err = self.run_cli("verify", "pkt-a", "--json", "--receipt-out", str(explicit))
        self.assertEqual(code, 0, err)
        self.assertTrue(explicit.is_file())


if __name__ == "__main__":
    unittest.main()
