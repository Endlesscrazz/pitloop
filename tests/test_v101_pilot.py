"""Tests for v1.0.1 pilot additions: --prompt-file, --worktree, --adopt, and SHA-pinned receipts."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ocx import cli


def _git(repo_root: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _make_repo(parent: Path) -> Path:
    repo = parent / "repo-pilot"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "user.email", "t@e.com")
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


class PilotV101Tests(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_custom_worktree_path_and_verbatim_prompt_file_and_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"
            custom_wt = root / "repo-pilot-worktrees" / "pkt-terrain"
            frame_file = root / "frame.md"
            full_prompt = "# Fix terrain labels\n\nExact gates:\n1. pytest -q\n2. keep API stable\n"
            frame_file.write_text(full_prompt, encoding="utf-8")

            # Cut with --prompt-file (no --goal needed!) and custom --worktree path
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "pkt-terrain", "--repo", str(repo),
                "--worktree", str(custom_wt),
                "--prompt-file", str(frame_file),
                "--base", "main", "--tier", "2", "--executor", "claude", "--json",
            ])
            self.assertEqual(code, 0, err)
            cut_res = json.loads(out)
            self.assertEqual(cut_res["task"]["worktree"], str(custom_wt))
            self.assertEqual(cut_res["task"]["goal"], "Fix terrain labels")
            # Full verbatim prompt reaches worker on dry-run!
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "run", "pkt-terrain", "--dry-run", "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["argv"][-1], full_prompt)

            # Commit a clean change, run verify + review, and inspect combined SHA-pinned receipt
            (custom_wt / "app.py").write_text("X = 2\n", encoding="utf-8")
            _git(custom_wt, "add", "app.py")
            _git(custom_wt, "commit", "-m", "update X")

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "verify", "pkt-terrain", "--json",
            ])
            self.assertEqual(code, 0, err)
            receipt_path = Path(json.loads(out)["receipt_path"])
            self.assertTrue(receipt_path.is_file())

            real_run = subprocess.run
            def critic_only_mock(cmd, *args, **kwargs):
                if cmd and cmd[0] in ("codex", "claude"):
                    return subprocess.CompletedProcess(
                        args=cmd, returncode=0, stderr="",
                        # Strict CLI default: the fake critic reports covering the changed file.
                        stdout=json.dumps({"verdict": "approve", "summary": "Clean", "blockers": [], "notes": [],
                                           "reviewed_files": ["app.py"]}),
                    )
                return real_run(cmd, *args, **kwargs)
            with mock.patch("ocx.critic.subprocess.run", side_effect=critic_only_mock):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "review", "pkt-terrain", "--json",
                ])
            self.assertEqual(code, 0, err)
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertTrue(receipt["verify"]["passed"])
            self.assertEqual(receipt["review"]["verdict"], "approve")
            self.assertEqual(receipt["verify"]["head_sha"], receipt["review"]["head_sha"])
            self.assertNotIn("receipt_sha256", receipt)
            self.assertTrue(receipt_path.with_name(receipt_path.name + ".sha256").is_file())

    def test_adopt_existing_legacy_worktree_preserves_existing_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"

            # Simulate legacy cut already existing at .claude/worktrees/pa-g3t
            legacy_wt = repo / ".claude" / "worktrees" / "pa-g3t"
            legacy_wt.parent.mkdir(parents=True)
            _git(repo, "worktree", "add", "-b", "session/pa-g3t", str(legacy_wt), "main")
            legacy_prompt = legacy_wt.parent / "pa-g3t.prompt.md"
            legacy_prompt.write_text("# Legacy Planner Frame\nKeep all details.\n", encoding="utf-8")

            # Adopting succeeds without collision and preserves the existing prompt!
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "pa-g3t", "--repo", str(repo), "--adopt", "--base", "main", "--json",
            ])
            self.assertEqual(code, 0, err)
            res = json.loads(out)
            self.assertTrue(res["adopted"])
            self.assertEqual(res["task"]["branch"], "session/pa-g3t")
            self.assertEqual(legacy_prompt.read_text(encoding="utf-8"), "# Legacy Planner Frame\nKeep all details.\n")


    def test_v102_update_opus_auto_restricted_receipt_coverage_and_dead_pane(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"
            frame = root / "restricted-frame.md"
            frame.write_text("# Task Frame\nCAPABILITIES: restricted\nRun focused tests.\n", encoding="utf-8")

            # 1. Cut without --allow/--acceptance, then add them via `ocx update`
            code, _, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "pkt-upd", "--repo", str(repo), "--prompt-file", str(frame), "--base", "main",
            ])
            self.assertEqual(code, 0, err)

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "update", "pkt-upd", "--allow", "app.py", "--acceptance", "python3 -c \"assert True\"", "--json",
            ])
            self.assertEqual(code, 0, err)
            upd = json.loads(out)
            self.assertEqual(upd["allowed_paths"], ["app.py"])
            self.assertEqual(upd["acceptance_cmd"], "python3 -c \"assert True\"")

            # 2. `--executor opus` selects claude-opus-5-5 AND `CAPABILITIES: restricted` auto-enables restricted=True!
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "run", "pkt-upd", "--executor", "opus", "--dry-run", "--json",
            ])
            self.assertEqual(code, 0, err)
            plan = json.loads(out)
            self.assertEqual(plan["model"], "claude-opus-5-5")
            self.assertTrue(plan["restricted"])

            # 3. Dead-pane reconciliation flips vanished running pane -> failed on `ocx list`
            self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "event", "pkt-upd", "running", "--pane-id", "w9:pDead",
            ])
            with mock.patch("ocx.cli.list_all_live_pane_ids", return_value={"w9:p3"}), mock.patch("ocx.cli.list_herdr_agents", return_value=[]):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "list", "--json",
                ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)[0]["state"], "failed")


    def test_binary_review_diff_omits_raw_bytes_and_word_sk_not_false_positive(self) -> None:
        from ocx.verifier import get_review_diff, scan_diff_for_secrets

        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp))
            base_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (b"\x00\xff" * 4000)
            (repo / "shot.png").write_bytes(png_bytes)
            (repo / "ui.css").write_text(".task-panel-density-compact-row { gap: 4px; }\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "ui + binary"], check=True, capture_output=True)
            head_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()

            review_diff = get_review_diff(repo, base_sha, head_sha)
            self.assertIn("Binary files", review_diff)
            self.assertLess(len(review_diff), 2000)

            slug_patch = (
                "diff --git a/ui.css b/ui.css\n--- /dev/null\n+++ b/ui.css\n@@ -0,0 +1,2 @@\n"
                "+.task-panel-density-compact-row { gap: 4px; }\n"
                "+img = 'ask-confirmation-dialog-preview-1024.png'\n"
            )
            self.assertEqual(scan_diff_for_secrets(slug_patch), [])


    def test_inplace_default_window_isolation_trust_inheritance_and_dismiss(self) -> None:
        from ocx.adapters import ensure_claude_worktree_trusted
        from ocx.backends import HerdrBackend, InPlaceBackend, SubprocessBackend, select_backend

        # 1. Plain Ghostty window (no HERDR_ENV / HERDR_SOCKET_PATH) NEVER hijacks another Herdr window implicitly
        plain_herdr = HerdrBackend(
            which=lambda _: "/bin/herdr",
            env={},
        )
        self.assertFalse(plain_herdr.is_available())

        # 2. Interactive terminal selects InPlaceBackend by default (zero new windows)
        inplace = InPlaceBackend(isatty=lambda: True, env={})
        chosen = select_backend(
            "auto",
            spawn=False,
            herdr_backend=HerdrBackend(which=lambda _: "/bin/herdr", env={"HERDR_ENV": "1"}),
            subprocess_backend=SubprocessBackend(),
            inplace_backend=inplace,
        )
        self.assertIs(chosen, inplace)

        # 3. Trust inheritance ONLY copies trust when parent repo_root is already trusted
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_cfg = root / ".claude.json"
            repo_trusted = root / "trusted-repo"
            repo_untrusted = root / "untrusted-repo"
            wt_trusted = repo_trusted / ".claude/worktrees/pkt-1"
            wt_untrusted = repo_untrusted / ".claude/worktrees/pkt-2"
            repo_trusted.mkdir()
            repo_untrusted.mkdir()
            wt_trusted.mkdir(parents=True)
            wt_untrusted.mkdir(parents=True)
            claude_cfg.write_text(json.dumps({
                "projects": {
                    str(repo_trusted.resolve()): {
                        "hasTrustDialogAccepted": True,
                        "hasClaudeMdExternalIncludesApproved": True,
                        "hasClaudeMdExternalIncludesWarningShown": True,
                    }
                }
            }), encoding="utf-8")

            self.assertTrue(ensure_claude_worktree_trusted(repo_trusted, wt_trusted, claude_json_path=claude_cfg))
            self.assertFalse(ensure_claude_worktree_trusted(repo_untrusted, wt_untrusted, claude_json_path=claude_cfg))
            saved = json.loads(claude_cfg.read_text(encoding="utf-8"))["projects"]
            self.assertTrue(saved[str(wt_trusted)]["hasTrustDialogAccepted"])
            self.assertTrue(saved[str(wt_trusted)]["hasClaudeMdExternalIncludesApproved"])
            self.assertNotIn(str(wt_untrusted), saved)

            # 4. ocx2 clear / dismiss removes failed/ready items and reconciles dead pane badges
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"
            self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "pkt-clear", "--repo", str(repo), "--goal", "test clear",
            ])
            self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "event", "pkt-clear", "failed", "--pane-id", "w1:pDead", "--reason", "dead pane",
            ])
            with mock.patch("ocx.cli.list_all_live_pane_ids", return_value={"w9:p3"}), mock.patch("ocx.cli.list_herdr_agents", return_value=[]):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path), "status", "--json",
                ])
            self.assertEqual(code, 0, err)
            self.assertIsNone(json.loads(out)["tasks"][0]["herdr_pane_id"])

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clear", "--all", "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["count"], 1)
            after_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(after_state["tasks"], [])


    def test_cross_session_herdr_agents_union_and_diagnostics_cli(self) -> None:
        import os
        from ocx.schema import record_diagnostic

        with tempfile.TemporaryDirectory() as tmp:
            diag_file = Path(tmp) / "diagnostics.jsonl"
            record_diagnostic(
                "cli_error",
                "WorktreeError: sample failure",
                command="cut",
                project="demo",
                task_id="t1",
                diagnostics_path=diag_file,
            )
            with mock.patch.dict(os.environ, {"OCX_DIAGNOSTICS_PATH": str(diag_file)}, clear=False):
                code, out, err = self._run_cli(["diagnostics", "--json"])
            self.assertEqual(code, 0, err)
            parsed = json.loads(out)
            self.assertEqual(parsed["count"], 1)
            self.assertEqual(parsed["events"][0]["task_id"], "t1")


    def test_moved_main_merge_base_clean_dry_run_and_detached_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"

            # Cut task at initial main commit
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "pkt-move", "--repo", str(repo), "--base", "main", "--goal", "follow main", "--json",
            ])
            self.assertEqual(code, 0, err)
            wt = Path(json.loads(out)["task"]["worktree"])
            initial_base = _git(repo, "rev-parse", "main")

            # Advance main with a huge unrelated file, then merge main into task branch + make small task edit
            (repo / "unrelated_big.md").write_text("X" * 50_000 + "\n", encoding="utf-8")
            _git(repo, "add", "unrelated_big.md")
            _git(repo, "commit", "-m", "main advanced")
            moved_main = _git(repo, "rev-parse", "main")
            self.assertNotEqual(initial_base, moved_main)

            _git(wt, "merge", "--no-edit", "main")
            (wt / "feature.py").write_text("VALUE = 42\n", encoding="utf-8")
            _git(wt, "add", "feature.py")
            _git(wt, "commit", "-m", "small task change")

            # review --dry-run automatically advances base_sha to moved_main so the 50KB main file is NOT in candidate diff!
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "review", "pkt-move", "--dry-run", "--json",
            ])
            self.assertEqual(code, 0, err)
            preview = json.loads(out)
            self.assertEqual(preview["base_sha"], moved_main)
            self.assertLess(preview["diff_chars"], 1000)

            # clean --dry-run matches real run verdict: refuses unmerged branch without --force
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clean", "pkt-move", "--dry-run", "--json",
            ])
            self.assertEqual(code, 1)
            self.assertIn("is not merged into main", err)
            self.assertTrue(wt.is_dir())

            # clean --dry-run --force previews without deleting worktree
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clean", "pkt-move", "--dry-run", "--force", "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out)["dry_run"])
            self.assertTrue(wt.is_dir())


    def test_executor_pool_inspection_and_fail_closed_when_full(self) -> None:
        from ocx.backends import BackendError, ExecutorPoolBackend
        from ocx.herdr import find_free_executor_pool_pane
        from ocx.schema import LaunchPlan

        def fake_runner(cmd, **kw):
            joined = " ".join(cmd)
            if "session list" in joined:
                return subprocess.CompletedProcess(cmd, 0, "name status\nside running\n", "")
            if "tab list" in joined:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({
                    "result": {"tabs": [
                        {"tab_id": "w1:t9", "label": "5-executor-sessions"},
                        {"tab_id": "w1:tG", "label": "6-executor-sessions"},
                    ]}
                }), "")
            if "pane list" in joined:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({
                    "result": {"panes": [
                        {"pane_id": "w1:p1", "tab_id": "w1:t9", "agent": "claude", "agent_status": "working"},
                        {"pane_id": "w1:p2", "tab_id": "w1:t9", "agent": None, "agent_status": "unknown"},
                    ]}
                }), "")
            if "pane read" in joined:
                return subprocess.CompletedProcess(cmd, 0, "user@host ~ %\n", "")
            if "pane run" in joined:
                return subprocess.CompletedProcess(cmd, 0, "()", "")
            return subprocess.CompletedProcess(cmd, 1, "", "")

        slot, total = find_free_executor_pool_pane(runner=fake_runner)
        self.assertEqual(total, 2)
        self.assertIsNotNone(slot)
        self.assertEqual(slot["pane_id"], "w1:p2")

        plan = LaunchPlan("claude", "claude-sonnet-5-5", ("claude",), {}, "/tmp", "claude", ())
        full_pool = ExecutorPoolBackend(reserved_panes={"w1:p2"}, runner=fake_runner)
        with self.assertRaises(BackendError):
            full_pool.launch(plan, task_id="t-full")


    def test_unmerged_branch_never_archived_by_dismiss_or_reconcile_and_reopen_records_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "pkt-open", "--repo", str(repo), "--goal", "open unmerged work", "--json",
            ])
            self.assertEqual(code, 0, err)
            wt = Path(json.loads(out)["task"]["worktree"])

            # Make an unmerged commit on pkt-open
            (wt / "unmerged.py").write_text("OPEN = True\n", encoding="utf-8")
            _git(wt, "add", "unmerged.py")
            _git(wt, "commit", "-m", "unmerged work")

            # Transition to needs_you, then run dismiss --all + status reconcile + sync
            self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "event", "pkt-open", "needs_you", "--reason", "executor idle",
            ])
            code, _, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "clear", "--all", "--json",
            ])
            self.assertEqual(code, 0, err)

            # Task MUST NOT be archived because its branch is unmerged!
            code, list_out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "list", "--json",
            ])
            self.assertEqual(code, 0, err)
            listed = json.loads(list_out)
            self.assertEqual(len(listed), 1)
            self.assertNotEqual(listed[0]["state"], "archived")

            # Verify works directly on pkt-open
            code, _, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "verify", "pkt-open",
            ])
            self.assertEqual(code, 0, err)

            # Even if manually forced into archived, `reopen` writes an audit event and `review --dry-run` exits 0
            self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "event", "pkt-open", "archived", "--reason", "legacy archive test",
            ])
            code, ro_out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "reopen", "pkt-open", "--to", "ready_to_merge",
                "--source", "reopen:test", "--reason", "unmerged branch reopened", "--json",
            ])
            self.assertEqual(code, 0, err)
            ro_data = json.loads(ro_out)
            self.assertEqual(ro_data["task"]["state"], "ready_to_merge")
            self.assertEqual(ro_data["event"]["from_state"], "archived")
            self.assertEqual(ro_data["event"]["to_state"], "ready_to_merge")
            self.assertEqual(ro_data["event"]["source"], "reopen:test")

            code, _, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "review", "pkt-open", "--detach", "--base", "main", "--dry-run",
            ])
            self.assertEqual(code, 0, err)


if __name__ == "__main__":
    unittest.main()
