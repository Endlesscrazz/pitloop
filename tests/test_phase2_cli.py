"""End-to-end tests for Phase 2 event-driven OCX CLI commands."""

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
from ocx.schema import BackendHandle


def _git(repo_root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _make_repo(parent: Path) -> Path:
    repo = parent / "repo-alpha"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    (repo / "README.md").write_text("# repo-alpha\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")
    return repo


class _FakeBackend:
    name = "herdr"

    def __init__(self, pane_id: str = "w1:p99") -> None:
        self.pane_id = pane_id
        self.plans = []

    def is_available(self) -> bool:
        return True

    def launch(self, plan, *, task_id: str, wait: bool = False) -> BackendHandle:
        self.plans.append((plan, task_id, wait))
        return BackendHandle(backend="herdr", pane_id=self.pane_id, message="launched")


class Phase2CliEndToEndTests(unittest.TestCase):
    def _run_cli(self, argv: list[str], *, stdin_text: str = "") -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
            mock.patch.object(cli.sys, "stdin", io.StringIO(stdin_text)),
        ):
            code = cli.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_full_event_driven_lifecycle_cut_run_hook_clean_zero_polling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"

            # 1. ocx cut creates worktree, contract, prompt, SQLite task, and atomic state.json
            code, out, err = self._run_cli([
                "--db", str(db_path),
                "--state-out", str(state_path),
                "cut", "task-001",
                "--repo", str(repo),
                "--goal", "Add health check endpoint",
                "--base", "main",
                "--executor", "codex",
                "--tier", "2",
                "--acceptance", "python3 -m unittest",
                "--json",
            ])
            self.assertEqual(code, 0, err)
            cut_data = json.loads(out)
            worktree = Path(cut_data["task"]["worktree"])
            self.assertTrue(worktree.is_dir())
            self.assertTrue(Path(cut_data["contract_path"]).is_file())
            self.assertTrue(Path(cut_data["prompt_path"]).is_file())
            self.assertTrue(state_path.is_file())
            state_after_cut = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state_after_cut["counts"]["running"], 1)

            # 2. ocx run --dry-run does not launch anything
            code, out, err = self._run_cli([
                "--db", str(db_path),
                "--state-out", str(state_path),
                "run", "task-001", "--dry-run", "--json",
            ])
            self.assertEqual(code, 0, err)
            dry_plan = json.loads(out)
            self.assertEqual(dry_plan["executor"], "codex")

            # 3. ocx run transitions to running and writes herdr_pane_id straight to state.json
            fake_backend = _FakeBackend(pane_id="w1:p42")
            with mock.patch.object(cli, "select_backend", return_value=fake_backend):
                code, out, err = self._run_cli([
                    "--db", str(db_path),
                    "--state-out", str(state_path),
                    "run", "task-001", "--json",
                ])
            self.assertEqual(code, 0, err)
            run_data = json.loads(out)
            self.assertEqual(run_data["pane_id"], "w1:p42")
            self.assertEqual(run_data["task"]["state"], "running")
            state_after_run = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state_after_run["tasks"][0]["herdr_pane_id"], "w1:p42")

            # 4. Zero-polling Claude hook Notification flips task to needs_you immediately
            hook_env = {
                "OCX_ROLE": "executor",
                "OCX_PROJECT": "repo-alpha",
                "OCX_TASK_ID": "task-001",
                "HERDR_PANE_ID": "w1:p42",
            }
            with mock.patch.dict(os.environ, hook_env, clear=False):
                code, out, err = self._run_cli(
                    ["--db", str(db_path), "--state-out", str(state_path), "hook-event", "--json"],
                    stdin_text=json.dumps({
                        "hook_event_name": "Notification",
                        "notification_type": "permission_prompt",
                    }),
                )
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["to_state"], "needs_you")
            state_blocked = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state_blocked["counts"]["needs_you"], 1)
            self.assertEqual(state_blocked["tasks"][0]["state"], "needs_you")

            # 5. Zero-polling Stop hook flips task to ready_to_merge
            with mock.patch.dict(os.environ, hook_env, clear=False):
                code, out, err = self._run_cli(
                    ["--db", str(db_path), "--state-out", str(state_path), "hook-event", "--json"],
                    stdin_text=json.dumps({"hook_event_name": "Stop"}),
                )
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["to_state"], "ready_to_merge")

            # 6. Commit work on task branch and prove clean refuses unmerged branch without --force
            (worktree / "health.txt").write_text("ok\n", encoding="utf-8")
            _git(worktree, "add", "health.txt")
            _git(worktree, "commit", "-m", "add health")

            code, out, err = self._run_cli([
                "--db", str(db_path),
                "--state-out", str(state_path),
                "clean", "task-001",
            ])
            self.assertEqual(code, 1)
            self.assertIn("not merged", err.lower())

            # 7. Merge branch into main and clean succeeds, archiving task out of state.json
            _git(repo, "merge", "--ff-only", "pitloop/task-001")
            code, out, err = self._run_cli([
                "--db", str(db_path),
                "--state-out", str(state_path),
                "clean", "task-001", "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertFalse(worktree.exists())
            state_after_clean = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state_after_clean["tasks"], [])

            # 8. ocx list --all shows archived task
            code, out, err = self._run_cli([
                "--db", str(db_path),
                "--state-out", str(state_path),
                "list", "--all", "--json",
            ])
            self.assertEqual(code, 0, err)
            listed = json.loads(out)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["state"], "archived")

    def test_event_and_hook_config_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"

            code, _, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "task-002", "--repo", str(repo), "--goal", "Verify event command", "--base", "main",
            ])
            self.assertEqual(code, 0, err)

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "event", "task-002", "running", "--reason", "manual start", "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["state"], "running")

            code, out, err = self._run_cli(["hook-config"])
            self.assertEqual(code, 0, err)
            cfg = json.loads(out)
            self.assertIn("hooks", cfg)
            self.assertIn("Notification", cfg["hooks"])
            self.assertIn("Stop", cfg["hooks"])


if __name__ == "__main__":
    unittest.main()
