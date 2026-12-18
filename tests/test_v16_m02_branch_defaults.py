"""P5b M02: new task branches default to pitloop/<task_id>; existing ocx/* branches keep working verbatim."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ocx import cli, mcp_server
from ocx.contracts import build_contract
from ocx.harness_hooks import _is_executor_session
from ocx.state_machine import TaskStateMachine
from ocx.worktree import (
    SIBLING_PACKET_REF_PREFIXES, create_worktree, default_worktree_path, remove_worktree,
)
from tests import test_mcp_server as mcp_base

SIDECAR_SUFFIXES = (".ocx.json", ".prompt.md", ".receipt.json")


def _git(repo: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=check,
    ).stdout.strip()


def _init_repo(parent: Path, name: str = "demo") -> Path:
    repo = parent / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / ".gitignore").write_text(".claude/worktrees/\n", encoding="utf-8")
    (repo / "core.py").write_text("BASE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _branch_exists(repo: Path, branch: str) -> bool:
    return bool(_git(repo, "branch", "--list", branch))


class _RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.repo = _init_repo(self.tmp)
        env = patch.dict(os.environ, {"OCX_CONFIG_PATH": str(self.tmp / "missing-config.json")})
        env.start()
        self.addCleanup(env.stop)


class DefaultBranchPrefixTests(_RepoCase):
    def test_create_worktree_defaults_to_pitloop_prefix(self) -> None:
        worktree, branch, _base = create_worktree(self.repo, "task-new")
        self.assertEqual(branch, "pitloop/task-new")
        self.assertEqual(_git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), "pitloop/task-new")
        self.assertTrue(_branch_exists(self.repo, "pitloop/task-new"))
        self.assertFalse(_branch_exists(self.repo, "ocx/task-new"))

    def test_explicit_legacy_branch_is_preserved_verbatim(self) -> None:
        worktree, branch, _base = create_worktree(self.repo, "legacy-task", branch="ocx/legacy-task")
        self.assertEqual(branch, "ocx/legacy-task")
        self.assertEqual(_git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), "ocx/legacy-task")
        self.assertFalse(_branch_exists(self.repo, "pitloop/legacy-task"))

    def test_build_contract_defaults_to_pitloop_prefix(self) -> None:
        common = dict(
            project="demo", repo_root=str(self.repo), goal="g", allowed_paths=["src/"],
            acceptance_cmd="true", base_sha="abc123",
        )
        self.assertEqual(build_contract(task_id="task-new", **common).branch, "pitloop/task-new")
        self.assertEqual(
            build_contract(task_id="legacy-task", branch="ocx/legacy-task", **common).branch, "ocx/legacy-task",
        )

    def test_ref_snapshot_tolerates_both_packet_prefixes(self) -> None:
        self.assertIn("refs/heads/pitloop/", SIBLING_PACKET_REF_PREFIXES)
        self.assertIn("refs/heads/ocx/", SIBLING_PACKET_REF_PREFIXES)

    def test_cli_cut_defaults_to_pitloop_prefix_and_records_it(self) -> None:
        code, out, err = self._cli("cut", "cli-new", "--repo", str(self.repo), "--tier", "2", "--goal", "g", "--json")
        self.assertEqual(code, 0, err)
        task = json.loads(out)["task"]
        self.assertEqual(task["branch"], "pitloop/cli-new")
        self.assertEqual(_git(Path(task["worktree"]), "rev-parse", "--abbrev-ref", "HEAD"), "pitloop/cli-new")

    def _cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), patch.object(
            cli, "_auto_sync_tokens", return_value=None,
        ):
            code = cli.main(["--db", str(self.tmp / "ocx.db"), "--state-out", str(self.tmp / "state.json"), *argv])
        return code, out.getvalue(), err.getvalue()


class SidecarCleanupTests(_RepoCase):
    def _cut_with_sidecars(self, task_id: str, branch: str) -> tuple[Path, list[Path]]:
        # The worktree directory name differs from the task id, so the sidecar name can only come from the branch.
        worktree_path = self.repo / ".claude" / "worktrees" / f"dir-for-{task_id}"
        worktree, created, _base = create_worktree(self.repo, task_id, branch=branch, worktree_path=worktree_path)
        self.assertEqual(created, branch)
        sidecars = [worktree.parent / f"{task_id}{suffix}" for suffix in SIDECAR_SUFFIXES]
        for sidecar in sidecars:
            sidecar.write_text("x", encoding="utf-8")
        return worktree, sidecars

    def test_remove_worktree_without_task_id_cleans_sidecars_for_both_prefixes(self) -> None:
        for task_id, branch in (("task-p", "pitloop/task-p"), ("task-o", "ocx/task-o")):
            with self.subTest(branch=branch):
                worktree, sidecars = self._cut_with_sidecars(task_id, branch)
                result = remove_worktree(self.repo, worktree, branch=branch, base_ref="main", task_id=None)
                self.assertTrue(result["removed_worktree"])
                self.assertTrue(result["deleted_branch"])
                self.assertFalse(worktree.exists())
                for sidecar in sidecars:
                    self.assertFalse(sidecar.exists(), sidecar)
                self.assertFalse(_branch_exists(self.repo, branch))

    def test_unrelated_branch_prefix_keeps_directory_named_sidecars_only(self) -> None:
        worktree, sidecars = self._cut_with_sidecars("task-f", "feature/task-f")
        directory_named = worktree.parent / f"{worktree.name}.prompt.md"
        directory_named.write_text("x", encoding="utf-8")
        remove_worktree(self.repo, worktree, branch="feature/task-f", base_ref="main", task_id=None)
        self.assertFalse(directory_named.exists())
        for sidecar in sidecars:
            self.assertTrue(sidecar.exists(), sidecar)


class ExecutorSessionClassificationTests(_RepoCase):
    """A custom worktree path hides the .claude/worktrees/ hint, so the branch prefix decides the role."""

    def _session_in_custom_worktree(self, task_id: str, branch: str) -> Path:
        custom = self.tmp / "elsewhere" / f"checkout-{task_id}"
        worktree, created, _base = create_worktree(self.repo, task_id, branch=branch, worktree_path=custom)
        self.assertEqual(created, branch)
        self.assertNotIn("/.claude/worktrees/", str(worktree))
        self.assertNotIn("-worktrees/", str(worktree))
        return worktree

    def test_pitloop_and_legacy_ocx_branches_classify_as_executor_without_role(self) -> None:
        for task_id, branch in (("task-p", "pitloop/task-p"), ("task-o", "ocx/task-o"), ("task-s", "session/task-s")):
            with self.subTest(branch=branch):
                worktree = self._session_in_custom_worktree(task_id, branch)
                self.assertTrue(_is_executor_session(str(worktree), {}))

    def test_non_packet_branches_and_explicit_delegate_role_stay_non_executor(self) -> None:
        self.assertFalse(_is_executor_session(str(self.repo), {}))  # main checkout on main
        worktree = self._session_in_custom_worktree("task-f", "feature/task-f")
        self.assertFalse(_is_executor_session(str(worktree), {}))
        packet = self._session_in_custom_worktree("task-d", "pitloop/task-d")
        self.assertFalse(_is_executor_session(str(packet), {"OCX_ROLE": "delegate"}))


class McpDispatchBranchTests(mcp_base.McpTestCase):
    def test_tool_schema_documents_the_pitloop_default(self) -> None:
        reply = self.server.handle_message(mcp_base.rpc("tools/list", {}, request_id=2))
        dispatch = next(tool for tool in reply["result"]["tools"] if tool["name"] == "pitloop_dispatch")
        description = dispatch["inputSchema"]["properties"]["task_id"]["description"]
        self.assertIn("becomes branch pitloop/<task_id>", description)
        self.assertNotIn("ocx/<task_id>", description)

    def test_dry_run_reports_pitloop_branch_and_creates_nothing(self) -> None:
        repo = self.make_repo()
        with patch.object(mcp_server, "match_skills", return_value=[]):
            payload, is_error = self.call(
                "pitloop_dispatch",
                {"task_id": "dry-new", "repo": str(repo), "goal": "g", "dry_run": True, "executor": "claude"},
            )
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["branch"], "pitloop/dry-new")
        self.assertFalse(Path(payload["worktree"]).exists())
        self.assertEqual(mcp_base.git(repo, "branch", "--list", "pitloop/*"), "")

    def test_dispatch_cuts_a_pitloop_branch_and_records_it(self) -> None:
        repo = self.make_repo()
        task = self.dispatch_task(repo, task_id="task-new")["task"]
        self.assertEqual(task["branch"], "pitloop/task-new")
        worktree = Path(task["worktree"])
        self.assertEqual(mcp_base.git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), "pitloop/task-new")
        self.assertEqual(
            self.rows("SELECT branch FROM tasks WHERE task_id = 'task-new'"), [("pitloop/task-new",)],
        )
        self.assertEqual(mcp_base.git(repo, "branch", "--list", "ocx/*"), "")


class LegacyOcxBranchTests(_RepoCase):
    """A task record that already carries an ocx/* branch is read, verified, merged and cleaned as-is."""

    def setUp(self) -> None:
        super().setUp()
        self.db = self.tmp / "ocx.db"
        self.state = self.tmp / "state.json"
        telemetry = patch.object(cli, "_auto_sync_tokens", return_value=None)
        telemetry.start()
        self.addCleanup(telemetry.stop)

    def cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", str(self.db), "--state-out", str(self.state), *argv])
        return code, out.getvalue(), err.getvalue()

    def recorded_branch(self, task_id: str) -> str:
        with TaskStateMachine(self.db, self.state) as machine:
            return machine.get_task(self.repo.name, task_id).branch

    def test_legacy_ocx_branch_survives_verify_merge_and_clean_unrenamed(self) -> None:
        code, out, err = self.cli(
            "cut", "legacy-task", "--repo", str(self.repo), "--tier", "2", "--goal", "legacy",
            "--acceptance", "true", "--branch", "ocx/legacy-task", "--json",
        )
        self.assertEqual(code, 0, err)
        worktree = Path(json.loads(out)["task"]["worktree"])
        self.assertEqual(json.loads(out)["task"]["branch"], "ocx/legacy-task")
        self.assertEqual(self.recorded_branch("legacy-task"), "ocx/legacy-task")

        (worktree / "legacy.py").write_text("X = 1\n", encoding="utf-8")
        _git(worktree, "add", "legacy.py")
        _git(worktree, "commit", "-m", "legacy work")
        head = _git(worktree, "rev-parse", "HEAD")

        code, out, err = self.cli("verify", "legacy-task", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.recorded_branch("legacy-task"), "ocx/legacy-task")
        receipts = sorted((self.repo / ".claude").rglob("legacy-task.receipt.json"))
        self.assertEqual(len(receipts), 1)
        receipt_bytes = receipts[0].read_bytes()
        self.assertIn(head.encode(), receipt_bytes)
        self.assertNotIn(b"pitloop/legacy-task", receipt_bytes)

        _git(self.repo, "merge", "--ff-only", "ocx/legacy-task")
        self.assertEqual(receipts[0].read_bytes(), receipt_bytes)
        self.assertFalse(_branch_exists(self.repo, "pitloop/legacy-task"))

        code, _out, err = self.cli("clean", "legacy-task", "--json")
        self.assertEqual(code, 0, err)
        self.assertFalse(worktree.exists())
        self.assertFalse(_branch_exists(self.repo, "ocx/legacy-task"))
        self.assertFalse(_branch_exists(self.repo, "pitloop/legacy-task"))
        self.assertEqual(self.recorded_branch("legacy-task"), "ocx/legacy-task")
        if receipts[0].exists():  # the receipt may live in the receipts dir and outlive the worktree
            self.assertEqual(receipts[0].read_bytes(), receipt_bytes)


if __name__ == "__main__":
    unittest.main()
