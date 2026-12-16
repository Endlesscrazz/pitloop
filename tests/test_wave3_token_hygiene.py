"""Two-sided tests for Wave 3 token hygiene: pointer prompts, disk-first exec/verify, model profiles, and clean --merged."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ocx.cli import main
from ocx.config import load_config
from ocx.contracts import build_contract, render_pointer_prompt, select_launch_prompt
from ocx.harnesses import resolve_profile_model
from ocx.shunt import build_bulk_read_command, run_bulk_read, run_quiet_command
from ocx.verifier import run_shell_check, run_verification


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )
    return res.stdout.strip()


class Wave3TokenHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ocx-wave3-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "ocx.db"
        self.state_path = self.root / "state.json"
        self.repo = self.root / "demo-repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test User")
        (self.repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-m", "init")

    def _run_cli(self, *args: str) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--db", str(self.db_path), "--state-out", str(self.state_path), *args])
        return code, buf.getvalue()

    # --- 1. Thin pointer prompts ---

    def test_select_launch_prompt_inline_vs_pointer(self) -> None:
        contract = build_contract(
            task_id="t-ptr", project="demo-repo", repo_root=self.repo,
            goal="Implement bounded cache", allowed_paths=("src/",), acceptance_cmd="pytest -q",
        )
        small_path = self.root / "small.prompt.md"
        small_text = "Short task prompt\n" * 10
        small_path.write_text(small_text, encoding="utf-8")
        out_small, used_ptr_small = select_launch_prompt(contract, small_path, small_text)
        self.assertFalse(used_ptr_small)
        self.assertEqual(out_small, small_text)

        big_path = self.root / "big.prompt.md"
        big_text = "CAPABILITIES: restricted\n" + ("Detailed spec line with context.\n" * 300)
        big_path.write_text(big_text, encoding="utf-8")
        out_big, used_ptr_big = select_launch_prompt(contract, big_path, big_text)
        self.assertTrue(used_ptr_big)
        self.assertLess(len(out_big.encode("utf-8")), 2000)
        self.assertIn(str(big_path.resolve()), out_big)
        self.assertIn("pitloop bulk-read", out_big)

        # Escape hatch: inline_prompt=True sends full text
        out_forced, used_ptr_forced = select_launch_prompt(
            contract, big_path, big_text, inline_prompt=True,
        )
        self.assertFalse(used_ptr_forced)
        self.assertEqual(out_forced, big_text)

    def test_cli_run_uses_pointer_for_large_prompt_and_preserves_restricted(self) -> None:
        big_prompt = self.root / "huge.md"
        big_prompt.write_text(
            "GOAL: Ship pointer mode\nCAPABILITIES: restricted\n" + ("context line\n" * 600),
            encoding="utf-8",
        )
        code, _ = self._run_cli(
            "cut", "task-big", "--repo", str(self.repo),
            "--prompt-file", str(big_prompt), "--executor", "claude", "--json",
        )
        self.assertEqual(code, 0)

        code, out = self._run_cli("run", "task-big", "--dry-run", "--json")
        self.assertEqual(code, 0)
        preview = json.loads(out)
        self.assertEqual(preview["prompt_mode"], "pointer")
        self.assertLess(preview["prompt_bytes"], 2000)
        self.assertTrue(preview["restricted"])

        # --inline-prompt sends the full verbatim text
        code, out_inline = self._run_cli("run", "task-big", "--inline-prompt", "--dry-run", "--json")
        self.assertEqual(code, 0)
        preview_inline = json.loads(out_inline)
        self.assertEqual(preview_inline["prompt_mode"], "inline")
        self.assertGreater(preview_inline["prompt_bytes"], 6000)

    # --- 2. Disk-first exec/verify & multi-harness shunt ---

    def test_run_shell_check_persists_redacted_log(self) -> None:
        log_file = self.root / "check.log"
        fake_secret = "sk-ant-api03-1234567890abcdefghijklmnop"

        def fake_runner(*_args, **_kwargs):
            return subprocess.CompletedProcess(
                args=[], returncode=1,
                stdout=f"running tests...\ntoken={fake_secret}\nFAILED test_x\n",
                stderr="",
            )

        res = run_shell_check("acceptance", "pytest", self.repo, runner=fake_runner, log_path=log_file)
        self.assertFalse(res.passed)
        self.assertEqual(res.log_path, str(log_file))
        self.assertTrue(log_file.is_file())
        saved = log_file.read_text(encoding="utf-8")
        self.assertNotIn(fake_secret, saved)
        self.assertIn("<REDACTED>", saved)
        self.assertIn("FAILED test_x", saved)
        self.assertEqual(res.to_dict()["log_path"], str(log_file))

    def test_run_quiet_command_and_cli_exec(self) -> None:
        log_file = self.root / "exec.log"
        fake_secret = "sk-ant-api03-zzzzzzzzzzzzzzzzzzzzzzzzzz"
        noisy_lines = [f"ok line {i}" for i in range(120)]
        noisy_lines[42] = f"FAILED tests/test_core.py::test_alpha key={fake_secret}"
        noisy_lines[43] = "AssertionError: expected 1 == 2"
        noisy_out = "\n".join(noisy_lines) + "\n"

        def fake_runner(*_args, **_kwargs):
            return subprocess.CompletedProcess(args=[], returncode=1, stdout=noisy_out, stderr="")

        res = run_quiet_command(["pytest"], log_path=log_file, max_lines=6, runner=fake_runner)
        self.assertFalse(res["passed"])
        self.assertEqual(res["exit_code"], 1)
        self.assertEqual(res["total_lines"], 120)
        self.assertLessEqual(len(res["summary_lines"]), 6)
        self.assertGreater(res["tokens_saved"], 100)
        summary_blob = "\n".join(res["summary_lines"])
        self.assertIn("FAILED tests/test_core.py::test_alpha", summary_blob)
        self.assertNotIn(fake_secret, summary_blob)
        self.assertNotIn(fake_secret, log_file.read_text(encoding="utf-8"))

        # Live CLI exec with a real quick python command
        live_log = self.root / "live.log"
        code, out = self._run_cli(
            "exec", "--log-out", str(live_log), "--max-lines", "4", "--json", "--",
            "python3", "-c", "for i in range(30): print(f'row {i}')",
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["total_lines"], 30)
        self.assertEqual(len(payload["summary_lines"]), 4)
        self.assertTrue(live_log.is_file())

    def test_multi_harness_bulk_read(self) -> None:
        self.assertEqual(build_bulk_read_command("p", worker_harness="claude", worker_model="m")[0], "claude")
        self.assertEqual(build_bulk_read_command("p", worker_harness="codex", worker_model="m")[:2], ["codex", "exec"])
        self.assertEqual(build_bulk_read_command("p", worker_harness="gemini", worker_model="m")[0], "gemini")
        self.assertEqual(build_bulk_read_command("p", worker_harness="agy", worker_model="m")[0], "agy")
        with self.assertRaises(ValueError):
            build_bulk_read_command("p", worker_harness="unknown")

        target = self.root / "sample.txt"
        target.write_text("line\n" * 50, encoding="utf-8")
        seen_cmds: list[list[str]] = []

        def fake_runner(cmd, **_kwargs):
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="concise answer", stderr="")

        res = run_bulk_read(
            "summarize", [target], worker_harness="codex", worker_model="gpt-6.1-mini", runner=fake_runner,
        )
        self.assertEqual(res["worker_harness"], "codex")
        self.assertEqual(seen_cmds[0][:4], ["codex", "exec", "--model", "gpt-6.1-mini"])

    # --- 3. Portable model-tier profiles ---

    def test_resolve_profile_model_and_cli_flags(self) -> None:
        self.assertEqual(resolve_profile_model("claude", "cheap"), "claude-haiku-5-5")
        self.assertEqual(resolve_profile_model("codex", "cheap"), "gpt-6.1-mini")
        self.assertEqual(resolve_profile_model("codex", "frontier"), "gpt-6.2-astra")
        self.assertEqual(resolve_profile_model("gemini", "cheap"), "gemini-2.5-flash")
        self.assertEqual(resolve_profile_model("agy", "cheap"), "gemini-4-flash")
        with self.assertRaises(ValueError):
            resolve_profile_model("claude", "ultra")

        code, out = self._run_cli(
            "cut", "task-prof", "--repo", str(self.repo),
            "--goal", "cheap check", "--executor", "codex", "--profile", "cheap", "--json",
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["task"]["model"], "gpt-6.1-mini")

        # run --profile overrides cut model; explicit --model beats --profile
        code, out_front = self._run_cli("run", "task-prof", "--profile", "frontier", "--dry-run", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out_front)["model"], "gpt-6.2-astra")

        code, out_explicit = self._run_cli(
            "run", "task-prof", "--profile", "frontier", "--model", "gpt-6.1-sol", "--dry-run", "--json",
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out_explicit)["model"], "gpt-6.1-sol")

    # --- 4. ocx2 clean --merged sweep ---

    def test_clean_merged_sweeps_only_clean_merged_inactive_tasks(self) -> None:
        for tid in ("t-merged", "t-unmerged", "t-dirty", "t-running"):
            code, _ = self._run_cli(
                "cut", tid, "--repo", str(self.repo), "--goal", f"goal {tid}", "--executor", "claude", "--json",
            )
            self.assertEqual(code, 0)

        # Make t-unmerged have an unmerged commit
        wt_unmerged = self.repo / ".claude" / "worktrees" / "t-unmerged"
        (wt_unmerged / "unmerged.txt").write_text("wip\n", encoding="utf-8")
        _git(wt_unmerged, "add", "unmerged.txt")
        _git(wt_unmerged, "commit", "-m", "unmerged work")

        # Make t-dirty have an uncommitted file (branch itself is at main)
        wt_dirty = self.repo / ".claude" / "worktrees" / "t-dirty"
        (wt_dirty / "scratch.txt").write_text("dirty\n", encoding="utf-8")

        # Mark t-running as running
        self._run_cli("event", "t-running", "running", "--json")

        # Dry-run should preview t-merged only, removing nothing
        with patch("ocx.cli.list_herdr_agents", return_value=[]):
            code, dry_out = self._run_cli("clean", "--merged", "--dry-run", "--json")
        self.assertEqual(code, 0)
        dry = json.loads(dry_out)
        self.assertEqual([c["task_id"] for c in dry["cleaned"]], ["t-merged"])
        self.assertTrue((self.repo / ".claude" / "worktrees" / "t-merged").exists())

        # Real sweep cleans t-merged and skips the other 3 with exact reasons
        with patch("ocx.cli.list_herdr_agents", return_value=[]):
            code, real_out = self._run_cli("clean", "--merged", "--json")
        self.assertEqual(code, 0)
        res = json.loads(real_out)
        self.assertEqual([c["task_id"] for c in res["cleaned"]], ["t-merged"])
        reasons = {s["task_id"]: s["reason"] for s in res["skipped"]}
        self.assertEqual(reasons["t-unmerged"], "unmerged")
        self.assertEqual(reasons["t-dirty"], "dirty_worktree")
        self.assertEqual(reasons["t-running"], "active_state:running")
        self.assertFalse((self.repo / ".claude" / "worktrees" / "t-merged").exists())
        self.assertTrue(wt_unmerged.exists())
        self.assertTrue(wt_dirty.exists())

    def test_config_validation_for_new_shunt_fields(self) -> None:
        cfg_path = self.root / "cfg.json"
        cfg_path.write_text(json.dumps({
            "shunt": {"worker_harness": "codex", "max_inline_prompt_bytes": 2048}
        }), encoding="utf-8")
        cfg = load_config(cfg_path)
        self.assertEqual(cfg.shunt_worker_harness, "codex")
        self.assertEqual(cfg.shunt_max_inline_prompt_bytes, 2048)

        cfg_path.write_text(json.dumps({"shunt": {"worker_harness": "bad"}}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "worker_harness"):
            load_config(cfg_path)

        cfg_path.write_text(json.dumps({"shunt": {"max_inline_prompt_bytes": -1}}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "max_inline_prompt_bytes"):
            load_config(cfg_path)


if __name__ == "__main__":
    unittest.main()
