"""Two-sided regression tests for `ocx clean --into` / `--dry-run` parity and `ocx pool` mapping."""

from __future__ import annotations

import io
import json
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
                {"session": "side", "tab_id": "t1", "tab_label": "6-executor-sessions", "pane_id": "w1:p3D", "free": False, "agent": "claude", "agent_status": "idle", "reserved": False, "title": "p3D"},
                {"session": "side", "tab_id": "t1", "tab_label": "6-executor-sessions", "pane_id": "w1:p31", "free": False, "agent": "claude", "agent_status": "working", "reserved": True, "title": "p31"},
                {"session": "side", "tab_id": "t1", "tab_label": "6-executor-sessions", "pane_id": "w1:p3E", "free": True, "agent": None, "agent_status": "unknown", "reserved": False, "title": "zsh"},
                {"session": "side", "tab_id": "t1", "tab_label": "6-executor-sessions", "pane_id": "w1:p3F", "free": False, "agent": "claude", "agent_status": "idle", "reserved": False, "title": "manual"},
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


if __name__ == "__main__":
    unittest.main()
