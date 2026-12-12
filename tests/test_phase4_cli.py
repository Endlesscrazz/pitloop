"""End-to-end tests for Phase 4 CLI commands: tokens, bulk-read, shunt-guard, route, audit-rules, config."""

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


class Phase4CliEndToEndTests(unittest.TestCase):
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

    def test_tokens_bulk_read_shunt_guard_route_audit_and_config_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "ocx.db"
            state_path = root / "state.json"
            cfg_path = root / "config.json"
            claude_dir = root / "claude-projects" / "proj-a"
            codex_dir = root / "codex-sessions" / "2026"
            claude_dir.mkdir(parents=True)
            codex_dir.mkdir(parents=True)

            # 1. Config --init creates config.json cleanly
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "config", "--init", "--path", str(cfg_path), "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertTrue(cfg_path.is_file())
            self.assertTrue(json.loads(out)["initialized"])

            # 2. Seed synthetic Claude + Codex JSONL logs and run ocx tokens
            today_ts = "2026-12-02T15:00:00Z"
            (claude_dir / "sess1.jsonl").write_text(
                json.dumps({
                    "type": "assistant",
                    "sessionId": "s-claude-1",
                    "cwd": "/work/projects/repo-alpha/.claude/worktrees/task-01",
                    "timestamp": today_ts,
                    "message": {
                        "id": "msg_01",
                        "model": "claude-sonnet-5-5",
                        "usage": {
                            "input_tokens": 500,
                            "cache_creation_input_tokens": 1500,
                            "cache_read_tokens": 0,
                            "cache_read_input_tokens": 8000,
                            "output_tokens": 300,
                        },
                    },
                }) + "\n",
                encoding="utf-8",
            )
            (codex_dir / "rollout-1.jsonl").write_text(
                json.dumps({
                    "type": "session_meta",
                    "payload": {"id": "s-codex-1", "cwd": "/work/projects/repo-alpha"},
                }) + "\n" + json.dumps({
                    "timestamp": today_ts,
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 4000,
                                "cached_input_tokens": 3000,
                                "cache_write_input_tokens": 0,
                                "output_tokens": 400,
                                "reasoning_output_tokens": 100,
                                "total_tokens": 4400,
                            }
                        },
                    },
                }) + "\n",
                encoding="utf-8",
            )

            env_override = {
                "OCX_CLAUDE_PROJECTS_DIR": str(root / "claude-projects"),
                "OCX_CODEX_SESSIONS_DIRS": str(root / "codex-sessions"),
                "OCX_GEMINI_DIRS": "",
            }
            with mock.patch.dict(os.environ, env_override, clear=False):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "tokens", "--json",
                ])
            self.assertEqual(code, 0, err)
            tok_data = json.loads(out)
            self.assertEqual(tok_data["report"]["totals"]["total_tokens"], 10300 + 4400)
            harnesses = {row["harness"] for row in tok_data["report"]["by_harness"]}
            self.assertEqual(harnesses, {"claude", "codex"})

            # 3. shunt-guard blocks untargeted >400-line Read (exit 2) and allows targeted offset/limit Read (exit 0)
            big_file = root / "huge.py"
            big_file.write_text("x = 1\n" * 450, encoding="utf-8")

            code, out, err = self._run_cli(
                ["--db", str(db_path), "--state-out", str(state_path), "shunt-guard", "--config-path", str(cfg_path), "--json"],
                stdin_text=json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(big_file)}}),
            )
            self.assertEqual(code, 2)
            self.assertFalse(json.loads(out)["allowed"])
            self.assertIn("bulk-read", err)

            code, out, err = self._run_cli(
                ["--db", str(db_path), "--state-out", str(state_path), "shunt-guard", "--config-path", str(cfg_path), "--json"],
                stdin_text=json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(big_file), "offset": 1, "limit": 50}}),
            )
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out)["allowed"])

            # 4. bulk-read runs cheap worker and logs tokens_saved into SQLite + state.json telemetry
            fake_proc = subprocess.CompletedProcess(args=["claude"], returncode=0, stdout="Defines x = 1.", stderr="")
            with mock.patch("ocx.shunt.subprocess.run", return_value=fake_proc):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "bulk-read", "--question", "What is defined?", "--paths", str(big_file), "--json",
                ])
            self.assertEqual(code, 0, err)
            br = json.loads(out)
            self.assertGreater(br["tokens_saved"], 100)

            # 5. route and audit-rules return structured JSON cleanly
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "route", "--project", "repo-alpha", "--tier", "2", "--config-path", str(cfg_path), "--json",
            ])
            self.assertEqual(code, 0, err)
            route_res = json.loads(out)
            self.assertIn(route_res["recommended"], ("claude", "codex"))

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "audit-rules", "--json",
            ])
            self.assertEqual(code, 0, err)
            audit_items = json.loads(out)
            sec = [item for item in audit_items if item["rule_id"] == "stage1.secret_scan"]
            self.assertEqual(sec[0]["status"], "security_invariant")


    def test_tell_logs_and_auto_executor_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo-gamma"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            db_path = root / "ocx.db"
            state_path = root / "state.json"

            # Cut with --executor auto (default!)
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "auto-task", "--repo", str(repo), "--goal", "Test auto route", "--base", "main", "--json",
            ])
            self.assertEqual(code, 0, err)
            cut_task = json.loads(out)["task"]
            self.assertIn(cut_task["executor"], ("claude", "codex"))

            # Attach a live pane via event, then test tell and logs
            code, _, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "event", "auto-task", "running", "--pane-id", "w1:p77",
            ])
            self.assertEqual(code, 0, err)

            with mock.patch("ocx.cli.send_agent_prompt", return_value=(True, "Sent message to Herdr pane w1:p77.")):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "tell", "auto-task", "Proceed with option A", "--json",
                ])
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(out)["ok"])

            # The executor commits real work before its turn ends (0-commit Stop guard).
            wt = Path(cut_task["worktree"])
            (wt / "work.txt").write_text("done\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-m", "work"], check=True, capture_output=True)

            # Codex turn-complete notification transitions running -> ready_to_merge
            with mock.patch.dict(os.environ, {"OCX_ROLE": "executor", "OCX_PROJECT": "repo-gamma", "OCX_TASK_ID": "auto-task"}, clear=False):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "codex-notify", '{"type":"agent-turn-complete"}', "--json",
                ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out).get("to_state"), "ready_to_merge", (out, err))

            with mock.patch("ocx.cli.read_agent_output", return_value=(True, "All 12 tests passed.\n")):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "logs", "auto-task", "--lines", "20", "--json",
                ])
            self.assertEqual(code, 0, err)
            self.assertIn("12 tests passed", json.loads(out)["output"])


if __name__ == "__main__":
    unittest.main()
