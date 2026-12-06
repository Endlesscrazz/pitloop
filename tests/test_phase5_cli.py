"""End-to-end tests for Phase 5 CLI commands: container backend, reaper, disabled/enabled budgets, and OTel traces."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from ocx import cli
from ocx.schema import BackendHandle


def _git(repo_root: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _make_repo(parent: Path) -> Path:
    repo = parent / "repo-p5"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "user.email", "t@e.com")
    (repo / "main.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


class _FakeContainerBackend:
    name = "container"

    def is_available(self) -> bool:
        return True

    def launch(self, plan, *, task_id: str, wait: bool = False) -> BackendHandle:
        return BackendHandle(backend="container", container_id="abcdef1234567890", message="started container")


class Phase5CliEndToEndTests(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_container_backend_reap_advisory_vs_enforced_budget_and_otel_trace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _make_repo(root)
            db_path = root / "ocx.db"
            state_path = root / "state.json"
            cfg_off = root / "config-off.json"
            cfg_on = root / "config-on.json"
            trace_jsonl = root / "traces.jsonl"

            # 1. Cut task and launch on opt-in --backend container
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "cut", "p5-task", "--repo", str(repo), "--goal", "Harden container", "--base", "main", "--json",
            ])
            self.assertEqual(code, 0, err)

            with mock.patch("ocx.cli.ContainerBackend", return_value=_FakeContainerBackend()):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "run", "p5-task", "--backend", "container", "--json",
                ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["container_id"], "abcdef1234567890")

            # 2. Seed huge token burn (20M tokens) on p5-task
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    """INSERT INTO token_turns
                    (turn_key, harness, session_id, ts, project, task_id, role, model, input_tokens, output_tokens, total_tokens)
                    VALUES ('k1', 'claude', 's1', '2026-12-02T12:00:00Z', 'repo-p5', 'p5-task', 'executor', 'claude-sonnet-5-5', 10000000, 1000000, 11000000)"""
                )
                conn.commit()

            # 3. With default config (budgets.enabled = false), budget-check is ADVISORY and verify DOES NOT BLOCK!
            self._run_cli(["config", "--init", "--path", str(cfg_off)])
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "budget-check", "p5-task", "--config-path", str(cfg_off), "--json",
            ])
            self.assertEqual(code, 0, err)
            b_off = json.loads(out)
            self.assertFalse(b_off["enabled"])
            self.assertTrue(b_off["within_budget"])

            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "verify", "p5-task", "--config-path", str(cfg_off), "--json",
            ])
            self.assertEqual(code, 0, err)

            # 4. When budgets.enabled = true with $5 cap, verify trips circuit breaker -> needs_you!
            cfg_on.write_text(json.dumps({"budgets": {"enabled": True, "max_total_tokens": 2000000, "max_cost_usd": 5.0}}), encoding="utf-8")
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "verify", "p5-task", "--config-path", str(cfg_on), "--json",
            ])
            self.assertEqual(code, 1)
            self.assertIn("budget cap hit", err.lower())
            snap = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(snap["counts"]["needs_you"], 1)

            # 5. OTel trace renders ASCII waterfall AND exports valid OTLP v1 JSONL!
            code, out, err = self._run_cli([
                "--db", str(db_path), "--state-out", str(state_path),
                "trace", "p5-task", "--export-jsonl", str(trace_jsonl),
            ])
            self.assertEqual(code, 0, err)
            self.assertIn("ocx.task", out)
            self.assertIn("ocx.verify", out)
            self.assertTrue(trace_jsonl.is_file())
            otlp_line = json.loads(trace_jsonl.read_text(encoding="utf-8").strip())
            self.assertIn("resourceSpans", otlp_line)

            # 6. container-reap inspects only ocx.managed=true containers
            fake_ps = json.dumps({
                "ID": "deadbeef1234",
                "Names": "ocx-stale",
                "State": "exited",
                "Labels": "ocx.managed=true,ocx.project=repo-p5,ocx.task_id=old-gone,ocx.expires_at=100",
            }) + "\n"
            def docker_mock(cmd, *args, **kwargs):
                if cmd[:2] == ["docker", "ps"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=fake_ps, stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="deadbeef1234\n", stderr="")

            with mock.patch("ocx.containers.subprocess.run", side_effect=docker_mock):
                code, out, err = self._run_cli([
                    "--db", str(db_path), "--state-out", str(state_path),
                    "container-reap", "--json",
                ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["reaped"], ["deadbeef1234"])


if __name__ == "__main__":
    unittest.main()
