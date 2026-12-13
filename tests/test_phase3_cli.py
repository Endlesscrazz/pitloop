"""End-to-end tests for Phase 3 CLI commands: ocx verify and ocx review."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ocx import cli


_REAL_RUN = subprocess.run


def _critic_only(proc):
    """Return only the critic command; pass git and other calls to the real runner."""
    def run(command, *args, **kwargs):
        if isinstance(command, (list, tuple)) and command and Path(str(command[0])).name == "git":
            return _REAL_RUN(command, *args, **kwargs)
        return proc
    return run


def _git(repo_root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _make_repo(parent: Path) -> Path:
    repo = parent / "repo-beta"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "README.md").write_text("# repo-beta\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


class Phase3CliEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        # Never read the developer's live ~/.config/ocx/config.json (hermetic review caps).
        config_dir = tempfile.TemporaryDirectory()
        self.addCleanup(config_dir.cleanup)
        config = Path(config_dir.name) / "config.json"
        config.write_text("{}", encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"OCX_CONFIG_PATH": str(config)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_tier1_verify_passes_and_skips_ai_critic_directly_to_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "tier1-doc", "--repo", str(repo),
                "--goal", "Update readme", "--base", "main",
                "--tier", "1", "--allow", "README.md",
                "--acceptance", "python3 -c \"assert True\"",
                "--json",
            ])
            self.assertEqual(code, 0, err)
            wt = Path(json.loads(out)["task"]["worktree"])
            (wt / "README.md").write_text("# repo-beta updated\n", encoding="utf-8")
            _git(wt, "add", "README.md")
            _git(wt, "commit", "-m", "update readme")

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "verify", "tier1-doc", "--json",
            ])
            self.assertEqual(code, 0, err)
            res = json.loads(out)
            self.assertTrue(res["report"]["passed"])
            self.assertEqual(res["task"]["state"], "ready_to_merge")

            # Confirm ocx review reports skipped cleanly for Tier 1
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "review", "tier1-doc", "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out)["skipped"])

    def test_verify_blocks_secret_and_scope_violation_but_excuses_untouched_main_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"

            # Put a legacy secret-like token directly on main BEFORE branching
            (repo / "legacy.txt").write_text("OLD=AKIAIOSFODNN7REALKEY1\n", encoding="utf-8")
            _git(repo, "add", "legacy.txt")
            _git(repo, "commit", "-m", "legacy file on main")

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "sec-check", "--repo", str(repo),
                "--goal", "Edit app.py safely", "--base", "main",
                "--tier", "2", "--allow", "src/",
                "--json",
            ])
            self.assertEqual(code, 0, err)
            wt = Path(json.loads(out)["task"]["worktree"])

            # Edit only src/app.py cleanly -> passes even though legacy.txt sits on main!
            (wt / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(wt, "add", "src/app.py")
            _git(wt, "commit", "-m", "clean change")

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "verify", "sec-check", "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["report"]["secret_findings"], [])

            # Now introduce a secret AND touch out-of-scope file -> fails closed
            (wt / "README.md").write_text("TOKEN=sk-proj-abc1234567890123456789012345\n", encoding="utf-8")
            _git(wt, "add", "README.md")
            _git(wt, "commit", "-m", "bad change")

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "verify", "sec-check", "--json",
            ])
            self.assertEqual(code, 1)
            data = json.loads(out)
            self.assertFalse(data["report"]["passed"])
            self.assertEqual(len(data["report"]["secret_findings"]), 1)
            self.assertEqual(data["report"]["scope_violations"], ["README.md"])
            self.assertEqual(data["task"]["state"], "failed")
            # Raw secret must NEVER appear in JSON report!
            self.assertNotIn("sk-proj-abc1234567890123456789012345", out)

    def test_tier2_review_loop_notes_approve_and_hard_2_round_cap_with_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "feat-auth", "--repo", str(repo),
                "--goal", "Refactor auth check", "--base", "main",
                "--executor", "claude", "--tier", "2",
                "--json",
            ])
            self.assertEqual(code, 0, err)
            wt = Path(json.loads(out)["task"]["worktree"])
            (wt / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
            _git(wt, "add", "src/app.py")
            _git(wt, "commit", "-m", "refactor")

            # Verify first
            code, _, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "verify", "feat-auth",
            ])
            self.assertEqual(code, 0, err)

            # Dry-run review chooses opposite family (codex for claude author)
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "review", "feat-auth", "--dry-run", "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["reviewer"], "codex")

            # Round 1: critic returns 1 blocker -> transitions back to running
            r1_proc = subprocess.CompletedProcess(
                args=["codex"], returncode=0, stderr="",
                stdout=json.dumps({
                    "reviewed_files": ["src/app.py"],  # strict CLI default requires coverage
                    "verdict": "changes_requested",
                    "summary": "Missing edge test",
                    "blockers": [{
                        "category": "tests", "file_path": "src/app.py", "line_number": 1,
                        "title": "Missing test", "detail": "Add regression test", "suggested_fix": "Add test"
                    }],
                    "notes": [],
                }),
            )
            with mock.patch("ocx.critic.subprocess.run", side_effect=_critic_only(r1_proc)):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "review", "feat-auth", "--json",
                ])
            self.assertEqual(code, 1, (out, err))
            self.assertTrue(out.strip(), err)
            r1_data = json.loads(out)
            self.assertEqual(r1_data["report"]["round_num"], 1)
            self.assertEqual(r1_data["task"]["state"], "running", r1_data)

            # Round 2: critic STILL finds a blocker -> hits cap -> needs_you (flips mod strip!)
            with mock.patch("ocx.critic.subprocess.run", side_effect=_critic_only(r1_proc)):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "review", "feat-auth", "--json",
                ])
            self.assertEqual(code, 1)
            r2_data = json.loads(out)
            self.assertEqual(r2_data["report"]["round_num"], 2)
            self.assertEqual(r2_data["task"]["state"], "needs_you")
            snap = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(snap["counts"]["needs_you"], 1)

            # Round 3 WITHOUT --override -> refused cleanly by hard cap!
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "review", "feat-auth", "--json",
            ])
            self.assertEqual(code, 1)
            self.assertIn("cap", err.lower())

            # Round 3 WITH --override and notes-only response -> forced APPROVE -> ready_to_merge!
            r3_proc = subprocess.CompletedProcess(
                args=["codex"], returncode=0, stderr="",
                stdout=json.dumps({
                    "reviewed_files": ["src/app.py"],  # strict CLI default requires coverage
                    "verdict": "changes_requested",  # even if model says changes_requested, 0 blockers -> approve!
                    "summary": "Only style note remains",
                    "blockers": [],
                    "notes": [{
                        "category": "style", "file_path": "src/app.py", "line_number": 1,
                        "title": "Naming nit", "detail": "Optional rename"
                    }],
                }),
            )
            with mock.patch("ocx.critic.subprocess.run", side_effect=_critic_only(r3_proc)):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "review", "feat-auth", "--override", "human approved final pass", "--json",
                ])
            self.assertEqual(code, 0, err)
            r3_data = json.loads(out)
            self.assertEqual(r3_data["report"]["verdict"], "approve")
            self.assertEqual(r3_data["report"]["override_reason"], "human approved final pass")
            self.assertEqual(r3_data["task"]["state"], "ready_to_merge")


if __name__ == "__main__":
    unittest.main()
