"""Plan 6 CLI integration tests for loop, learn, rollover, and verify/review flags."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")


def _env(tmp: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC_DIR + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["XDG_DATA_HOME"] = str(tmp / "xdg-data")
    env["XDG_CONFIG_HOME"] = str(tmp / "xdg-config")
    env["OCX_DB_PATH"] = str(tmp / "ocx.db")
    env["OCX_STATE_PATH"] = str(tmp / "state.json")
    env["OCX_DIAGNOSTICS_PATH"] = str(tmp / "diag.jsonl")
    env["OCX_MODELS_PATH"] = str(tmp / "models.toml")
    return env


class Plan6CliIntegrationTests(unittest.TestCase):
    def test_loop_start_dry_run_and_status_and_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            goal_toml = tmp / "goal.toml"
            goal_toml.write_text(
                f'goal_id = "g-p6"\n'
                f'title = "Nightly wave"\n'
                f'project = "demo"\n'
                f'repo_root = "{repo}"\n'
                f'wave_branch = "wave/g-p6"\n'
                f'[[tasks]]\n'
                f'task_id = "t1"\n'
                f'goal = "Update a.py"\n'
                f'allowed_paths = ["a.py"]\n'
                f'acceptance_cmd = "python3 -c \'assert True\'"\n',
                encoding="utf-8",
            )
            env = _env(tmp)
            db = tmp / "ocx.db"
            st = tmp / "state.json"

            # Dry-run fails without --spend
            r_no_spend = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "--db", str(db), "--state-out", str(st),
                 "loop", "start", "--goal", str(goal_toml), "--dry-run", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertNotEqual(r_no_spend.returncode, 0)

            # Dry-run succeeds with --spend
            r_dry = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "--db", str(db), "--state-out", str(st),
                 "loop", "start", "--goal", str(goal_toml), "--spend", "10", "--dry-run", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_dry.returncode, 0, msg=r_dry.stderr)
            dry_data = json.loads(r_dry.stdout)
            self.assertTrue(dry_data["validated"])
            self.assertEqual(dry_data["wave_branch"], "wave/g-p6")

            # Lock envelope + status + stop
            r_start = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "--db", str(db), "--state-out", str(st),
                 "loop", "start", "--goal", str(goal_toml), "--spend", "10", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_start.returncode, 0, msg=r_start.stderr)
            run_id = json.loads(r_start.stdout)["run_id"]

            r_stat = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "--db", str(db), "--state-out", str(st),
                 "loop", "status", run_id, "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_stat.returncode, 0, msg=r_stat.stderr)
            self.assertEqual(json.loads(r_stat.stdout)["run_id"], run_id)

            r_stop = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "--db", str(db), "--state-out", str(st),
                 "loop", "stop", run_id, "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_stop.returncode, 0, msg=r_stop.stderr)
            self.assertEqual(json.loads(r_stop.stdout)["status"], "stopped_manual")

    def test_learn_cli_mine_approve_match_and_rollover_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            env = _env(tmp)
            db = tmp / "ocx.db"
            st = tmp / "state.json"

            # Initialize DB and seed 2 repeated critic blockers across 2 tasks
            r_init = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "--db", str(db), "--state-out", str(st),
                 "learn", "--mine", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_init.returncode, 0, msg=r_init.stderr)
            self.assertEqual(json.loads(r_init.stdout)["proposals"], [])

            finding = json.dumps([{
                "severity": "blocker",
                "category": "boundary",
                "file_path": "src/auth/login.py",
                "line_number": 42,
                "title": "Missing empty token guard",
                "detail": "Empty token bypasses check",
                "suggested_fix": "Normalize at boundary",
            }])
            with sqlite3.connect(db) as conn:
                for tid in ("t-1", "t-2"):
                    conn.execute(
                        "INSERT INTO critic_reviews (project, task_id, round_num, reviewer, model, "
                        "base_sha, head_sha, verdict, blocker_count, note_count, findings_json, summary, created_at) "
                        "VALUES (?, ?, 1, 'codex', 'gpt-6.1-sol', 'aaa', 'bbb', 'changes_requested', 1, 0, ?, 'blocker', '2026-12-06T00:00:00Z')",
                        ("demo-repo", tid, finding),
                    )

            r_mine = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "--db", str(db), "--state-out", str(st),
                 "learn", "--mine", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_mine.returncode, 0, msg=r_mine.stderr)
            proposals = json.loads(r_mine.stdout)["proposals"]
            self.assertEqual(len(proposals), 1)
            lid = proposals[0]["lesson_id"]
            self.assertEqual(proposals[0]["kind"], "code_invariant")

            r_app = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "--db", str(db), "--state-out", str(st),
                 "learn", "--approve", str(lid), "--tier", "pinned", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_app.returncode, 0, msg=r_app.stderr)

            r_match = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "--db", str(db), "--state-out", str(st),
                 "learn", "--match", "--repo", "demo-repo", "--paths", "src/auth/login.py", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_match.returncode, 0, msg=r_match.stderr)
            self.assertEqual(len(json.loads(r_match.stdout)["matches"]), 1)

            # Rollover CLI subagent-start -> stop-check (defers) -> can-clear (exit 2) -> subagent-stop -> stop-check (requests handoff)
            ro_dir = tmp / "rollover"
            r_s1 = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "rollover", "subagent-start",
                 "--state-dir", str(ro_dir), "--session-id", "s1", "--agent-id", "a1", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_s1.returncode, 0, msg=r_s1.stderr)
            r_chk1 = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "rollover", "stop-check",
                 "--state-dir", str(ro_dir), "--session-id", "s1", "--pct", "52", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_chk1.returncode, 0, msg=r_chk1.stderr)
            self.assertEqual(json.loads(r_chk1.stdout)["action"], "defer_for_subagents")

            r_cc = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "rollover", "can-clear",
                 "--state-dir", str(ro_dir), "--session-id", "s1", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_cc.returncode, 2)

            r_s2 = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "rollover", "subagent-stop",
                 "--state-dir", str(ro_dir), "--session-id", "s1", "--agent-id", "a1", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_s2.returncode, 0, msg=r_s2.stderr)
            self.assertTrue(json.loads(r_s2.stdout)["drain_ready"])

            r_chk2 = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "rollover", "stop-check",
                 "--state-dir", str(ro_dir), "--session-id", "s1", "--pct", "53", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_chk2.returncode, 0, msg=r_chk2.stderr)
            self.assertEqual(json.loads(r_chk2.stdout)["action"], "request_handoff")

    def test_rollover_stop_check_reads_pct_from_stdin_when_session_id_given(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            env = _env(tmp)
            ro_dir = tmp / "rollover-stdin"
            res = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "rollover", "stop-check",
                 "--state-dir", str(ro_dir), "--session-id", "s-stdin", "--json"],
                input=json.dumps({"pct": 62}),
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["context_pct"], 62)
            self.assertEqual(data["action"], "request_handoff")

    def test_loop_start_resolves_goal_section_repo_and_fails_closed_on_nongit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            env = _env(tmp)
            db = tmp / "ocx.db"
            st = tmp / "state.json"

            # Valid git repo specified under [goal] repo_root
            repo = tmp / "nested-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            (repo / "f.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            head_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

            g_ok = tmp / "goal_section.toml"
            g_ok.write_text(
                f'[goal]\n'
                f'goal_id = "g-sec"\n'
                f'title = "Section repo"\n'
                f'project = "demo"\n'
                f'repo_root = "{repo}"\n'
                f'wave_branch = "wave/g-sec"\n'
                f'[[tasks]]\n'
                f'task_id = "t1"\n'
                f'goal = "Edit f.py"\n'
                f'allowed_paths = ["f.py"]\n'
                f'acceptance_cmd = "true"\n',
                encoding="utf-8",
            )
            r_ok = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "--db", str(db), "--state-out", str(st),
                 "loop", "start", "--goal", str(g_ok), "--spend", "5", "--dry-run", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(r_ok.returncode, 0, msg=r_ok.stderr)
            self.assertEqual(json.loads(r_ok.stdout)["base_sha"], head_sha)

            # Non-git repo_root must fail closed (never "0"*40)
            nongit = tmp / "not-a-repo"
            nongit.mkdir()
            g_bad = tmp / "goal_bad.toml"
            g_bad.write_text(
                f'[goal]\n'
                f'goal_id = "g-bad"\n'
                f'repo_root = "{nongit}"\n'
                f'wave_branch = "wave/g-bad"\n'
                f'[[tasks]]\n'
                f'task_id = "t1"\n'
                f'goal = "Edit"\n'
                f'allowed_paths = ["f.py"]\n'
                f'acceptance_cmd = "true"\n',
                encoding="utf-8",
            )
            r_bad = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "--db", str(db), "--state-out", str(st),
                 "loop", "start", "--goal", str(g_bad), "--spend", "5", "--dry-run", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertNotEqual(r_bad.returncode, 0)
            self.assertIn("base_sha", r_bad.stderr)


if __name__ == "__main__":
    unittest.main()
