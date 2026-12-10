"""Hermetic tests for Phase 1 v2 Invisible Middleware spike."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from ocx.cli import main as ocx_main
from ocx.critic import CriticFinding, CriticReport, compact_non_code_diff, run_critic_review, save_critic_review
from ocx.lessons import approve_lesson, match_lessons, mine_repeated_blockers
from ocx.schema import ManagedTask
from ocx.state_machine import TaskStateMachine
from pitloop.cli import main as pitloop_main


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )
    return res.stdout.strip()


def _init_repo(root: Path, name: str = "demo-repo") -> Path:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def _run_cli(fn, argv: list[str], env_overrides: dict[str, str] | None = None) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    patch_env = mock.patch.dict(os.environ, env_overrides or {}, clear=False)
    with patch_env, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = fn(argv)
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 1
    return code, out.getvalue(), err.getvalue()


class InvisibleMiddlewareSpikeTests(unittest.TestCase):
    def test_lessons_synonym_and_jaccard_clustering_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ocx.db"
            st = Path(tmp) / "state.json"
            with TaskStateMachine(db, st) as sm:
                save_critic_review(sm.connection, CriticReport(
                    "demo-repo", "t-1", 1, "codex", "gpt-6.1-sol", "a" * 40, "b" * 40,
                    "changes_requested",
                    (CriticFinding(
                        severity="blocker", category="runtime",
                        file_path="backend/answers/dates.py", line_number=12,
                        title="Invalid summary dates raise uncaught exceptions",
                        detail="Parse fails on malformed date", suggested_fix=None,
                    ),),
                    (), "r1", 1.0, "2026-12-06T00:00:00Z",
                ))
                save_critic_review(sm.connection, CriticReport(
                    "demo-repo", "t-2", 1, "codex", "gpt-6.1-sol", "a" * 40, "c" * 40,
                    "changes_requested",
                    (CriticFinding(
                        severity="blocker", category="runtime defect",
                        file_path="backend/answers/settings.py", line_number=44,
                        title="Digit-only settings raise uncaught conversion error",
                        detail="Raises uncaught ValueError", suggested_fix=None,
                    ),),
                    (), "r1", 1.0, "2026-12-06T00:01:00Z",
                ))
                save_critic_review(sm.connection, CriticReport(
                    "demo-repo", "t-3", 1, "codex", "gpt-6.1-sol", "a" * 40, "d" * 40,
                    "changes_requested",
                    (CriticFinding(
                        severity="blocker", category="runtime",
                        file_path="backend/ws.py", line_number=9,
                        title="Completely unrelated websocket heartbeat timeout",
                        detail="Unrelated", suggested_fix=None,
                    ),),
                    (), "r1", 1.0, "2026-12-06T00:02:00Z",
                ))
                sm.connection.commit()

                first = mine_repeated_blockers(sm.connection)
                self.assertEqual(len(first), 1)
                self.assertEqual(first[0]["category"], "runtime_defect")
                self.assertEqual(first[0]["kind"], "code_invariant")
                self.assertEqual(first[0]["evidence_count"], 2)
                self.assertEqual(first[0]["path_glob"], "backend/answers/*")

                second = mine_repeated_blockers(sm.connection)
                self.assertEqual(len(second), 1)
                self.assertEqual(second[0]["lesson_id"], first[0]["lesson_id"])
                self.assertEqual(second[0]["fingerprint"], first[0]["fingerprint"])

    def test_compact_non_code_diff_compacts_lockfiles_but_keeps_code_fail_closed(self) -> None:
        code_hunk = "diff --git a/src/app.py b/src/app.py\n+x = 42\n"
        lock_hunk = "diff --git a/package-lock.json b/package-lock.json\n" + ("+line\n" * 1000)
        mixed = lock_hunk + code_hunk

        compacted, files = compact_non_code_diff(mixed, max_diff_chars=500)
        self.assertEqual(files, ["package-lock.json"])
        self.assertIn("src/app.py", compacted)
        self.assertIn("+x = 42", compacted)
        self.assertIn("compacted non-code diff", compacted)
        self.assertLessEqual(len(compacted), 500)

        # Oversized real source code diff MUST NOT be compacted and MUST still fail closed!
        huge_py = "diff --git a/src/huge.py b/src/huge.py\n" + ("+y = 1\n" * 1000)
        uncompacted, files_py = compact_non_code_diff(huge_py, max_diff_chars=500)
        self.assertEqual(files_py, [])
        self.assertEqual(uncompacted, huge_py)

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_repo(Path(tmp))
            task = ManagedTask(
                project="demo-repo", task_id="t-lock", repo_root=str(repo),
                branch="ocx/t-lock", base_ref="main", base_sha="a" * 40,
                worktree=str(repo), goal="test", acceptance_cmd=None,
                allowed_paths=(), tier=2, executor="claude", model=None,
                state="verifying", herdr_pane_id=None, herdr_agent=None,
                herdr_state=None, backend=None, review_rounds=0,
                last_review_lane=None, reason=None,
                created_at="2026-12-06T00:00:00Z", updated_at="2026-12-06T00:00:00Z",
                started_at=None, completed_at=None,
            )
            fake_out = json.dumps({
                "verdict": "approve", "summary": "ok",
                "blockers": [], "notes": [], "reviewed_files": ["src/app.py"],
            })
            ok_runner = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=fake_out, stderr="")

            # Explicit opt-out (PITLOOP_COMPACT_NON_CODE_DIFF=0): fail-closed on oversized lockfile or data (.json) diff
            huge_json = "diff --git a/data/catalogue.json b/data/catalogue.json\n" + ('+"item": 1,\n' * 2600) + code_hunk
            with mock.patch.dict(os.environ, {"PITLOOP_COMPACT_NON_CODE_DIFF": "0"}, clear=False):
                rep_default = run_critic_review(
                    task, base_sha="a" * 40, head_sha="b" * 40,
                    diff_text=mixed, round_num=1, max_diff_chars=500, runner=ok_runner,
                )
                self.assertEqual(rep_default.verdict, "error")
                self.assertIn("exceeds max_diff_chars", rep_default.summary)

                rep_json_default = run_critic_review(
                    task, base_sha="a" * 40, head_sha="b" * 40,
                    diff_text=huge_json, round_num=1, max_diff_chars=500, runner=ok_runner,
                )
                self.assertEqual(rep_json_default.verdict, "error")
                self.assertIn("exceeds max_diff_chars", rep_json_default.summary)

            # Default-on path (env unset): compacts non-code files and reports names
            with mock.patch.dict(os.environ, {"PITLOOP_COMPACT_NON_CODE_DIFF": ""}, clear=False):
                rep_ok = run_critic_review(
                    task, base_sha="a" * 40, head_sha="b" * 40,
                    diff_text=mixed, round_num=1, max_diff_chars=500, runner=ok_runner,
                )
                self.assertEqual(rep_ok.verdict, "approve", rep_ok.summary)
                self.assertIn("package-lock.json", rep_ok.summary)
                self.assertTrue(
                    any(
                        n.category == "diff_compaction" and "package-lock.json" in n.detail
                        for n in rep_ok.notes
                    ),
                    rep_ok.notes,
                )

                rep_json_ok = run_critic_review(
                    task, base_sha="a" * 40, head_sha="b" * 40,
                    diff_text=huge_json, round_num=1, max_diff_chars=500, runner=ok_runner,
                )
                self.assertEqual(rep_json_ok.verdict, "approve", rep_json_ok.summary)
                self.assertIn("data/catalogue.json", rep_json_ok.summary)
                self.assertTrue(
                    any(
                        n.category == "diff_compaction" and "data/catalogue.json" in n.detail
                        for n in rep_json_ok.notes
                    ),
                    rep_json_ok.notes,
                )

                # Oversized source code diff still fails closed even when opt-in is enabled
                rep_fail = run_critic_review(
                    task, base_sha="a" * 40, head_sha="b" * 40,
                    diff_text=huge_py, round_num=1, max_diff_chars=500, runner=ok_runner,
                )
                self.assertEqual(rep_fail.verdict, "error")
                self.assertIn("exceeds max_diff_chars", rep_fail.summary)

    def test_pitloop_help_8_verbs_and_init_and_legacy_aliases(self) -> None:
        code, out, err = _run_cli(pitloop_main, ["--help"])
        self.assertEqual(code, 0, err)
        self.assertIn("usage: pitloop", out)
        self.assertNotIn("==SUPPRESS==", out)
        for verb in ("init", "cut", "run", "verify", "review", "clean", "status", "loop"):
            self.assertIn(verb, out)

        # Legacy plumbing command still callable directly under pitloop
        code_m, out_m, err_m = _run_cli(pitloop_main, ["models", "--json"])
        self.assertEqual(code_m, 0, err_m)
        self.assertIn("harnesses", json.loads(out_m))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mp = root / "models.toml"
            cp = root / "config.json"

            # Dry-run writes zero files
            c0, o0, e0 = _run_cli(pitloop_main, ["init", "--dry-run", "--models-path", str(mp), "--config-path", str(cp), "--json"])
            self.assertEqual(c0, 0, e0)
            p0 = json.loads(o0)
            self.assertEqual(p0["models_status"], "would_initialize")
            self.assertFalse(mp.exists())
            self.assertFalse(cp.exists())

            # Real init writes both; second run preserves existing
            c1, o1, e1 = _run_cli(pitloop_main, ["init", "--models-path", str(mp), "--config-path", str(cp), "--json"])
            self.assertEqual(c1, 0, e1)
            self.assertEqual(json.loads(o1)["models_status"], "initialized")
            self.assertTrue(mp.is_file())
            self.assertTrue(cp.is_file())

            c2, o2, e2 = _run_cli(pitloop_main, ["init", "--models-path", str(mp), "--config-path", str(cp), "--json"])
            self.assertEqual(c2, 0, e2)
            self.assertEqual(json.loads(o2)["models_status"], "kept_existing")
            self.assertEqual(json.loads(o2)["config_status"], "kept_existing")

    def test_auto_mw_cut_review_clean_end_to_end_and_disabled_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root, "mw-repo")
            skill_dir = repo / ".agents" / "skills" / "auth-guard"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                "---\nname: auth-guard\ndescription: Auth token validation and OAuth PKCE security checks.\n---\nCheck PKCE.\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add skill")

            db = root / "ocx.db"
            st = root / "state.json"

            # Seed an approved lesson for mw-repo / src/*
            with TaskStateMachine(db, st) as sm:
                save_critic_review(sm.connection, CriticReport(
                    "mw-repo", "old-1", 1, "codex", "gpt-6.1-sol", "a" * 40, "b" * 40,
                    "changes_requested",
                    (CriticFinding(
                        severity="blocker", category="security",
                        file_path="src/app.py", line_number=1,
                        title="Validate OAuth state nonce before redirect",
                        detail="d", suggested_fix=None,
                    ),),
                    (), "r1", 1.0, "2026-12-06T00:00:00Z",
                ))
                save_critic_review(sm.connection, CriticReport(
                    "mw-repo", "old-2", 1, "codex", "gpt-6.1-sol", "a" * 40, "c" * 40,
                    "changes_requested",
                    (CriticFinding(
                        severity="blocker", category="security",
                        file_path="src/app.py", line_number=2,
                        title="Validate OAuth state nonce before redirect",
                        detail="d", suggested_fix=None,
                    ),),
                    (), "r1", 1.0, "2026-12-06T00:01:00Z",
                ))
                sm.connection.commit()
                mined = mine_repeated_blockers(sm.connection)
                self.assertEqual(len(mined), 1)
                approve_lesson(sm.connection, mined[0]["lesson_id"])

            # 1. Kill switch: explicit PITLOOP_AUTO_MW=0 -> no auto_mw block
            c_off, o_off, e_off = _run_cli(
                pitloop_main,
                ["--db", str(db), "--state-out", str(st), "cut", "t-off", "--repo", str(repo),
                 "--goal", "Fix OAuth PKCE token validation", "--allow", "src/app.py", "--json"],
                env_overrides={"PITLOOP_AUTO_MW": "0"},
            )
            self.assertEqual(c_off, 0, e_off)
            p_off = json.loads(o_off)
            self.assertNotIn("auto_mw", p_off)
            self.assertNotIn("## Pitloop Context (auto)", Path(p_off["prompt_path"]).read_text(encoding="utf-8"))

            # 2. Default-on: unset/empty PITLOOP_AUTO_MW injects skill + approved lesson under <50ms
            c_on, o_on, e_on = _run_cli(
                pitloop_main,
                ["--db", str(db), "--state-out", str(st), "cut", "t-on", "--repo", str(repo),
                 "--goal", "Fix OAuth PKCE token validation", "--allow", "src/app.py", "--json"],
                env_overrides={"PITLOOP_AUTO_MW": ""},
            )
            self.assertEqual(c_on, 0, e_on)
            p_on = json.loads(o_on)
            self.assertIn("auto_mw", p_on)
            self.assertLess(p_on["auto_mw"]["elapsed_ms"], 50.0)
            self.assertIn("auth-guard", p_on["auto_mw"]["skills"])
            self.assertEqual(len(p_on["auto_mw"]["lessons"]), 1)
            prompt_text = Path(p_on["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("## Pitloop Context (auto)", prompt_text)
            self.assertIn("auth-guard", prompt_text)
            self.assertIn("Validate OAuth state nonce", prompt_text)

            # 3. Default-on clean records outcome in task_routing
            c_cl, o_cl, e_cl = _run_cli(
                pitloop_main,
                ["--db", str(db), "--state-out", str(st), "clean", "t-on", "--project", "mw-repo", "--force", "--json"],
                env_overrides={"PITLOOP_AUTO_MW": ""},
            )
            self.assertEqual(c_cl, 0, e_cl)
            with sqlite3.connect(db) as conn:
                row = conn.execute(
                    "SELECT routing_reason FROM task_routing WHERE project = 'mw-repo' AND task_id = 't-on'"
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertIn("outcome=archived", str(row[0]))

            self.assertNotIn("PITLOOP_PORT_OFFSET=", prompt_text)
            self.assertIn("pitloop delegate-run", prompt_text)

    def test_parallel_test_slot_guard_is_opt_in_and_preserves_caller_ports(self) -> None:
        import time
        from ocx.shunt import run_quiet_command
        from ocx.test_guard import (
            OPT_IN_MAX_PARALLEL_TESTS,
            TestSlotTimeoutError,
            acquire_test_slot,
            compute_port_offset,
            is_port_offset_enabled,
            resolve_max_parallel_tests,
        )
        from ocx.verifier import run_shell_check

        # Default behavior: test slot gating and auto port-offset injection are OFF
        with mock.patch.dict(
            os.environ,
            {"PITLOOP_TEST_GUARD": "", "PITLOOP_MAX_PARALLEL_TESTS": "", "PITLOOP_AUTO_PORTS": ""},
            clear=False,
        ):
            self.assertEqual(resolve_max_parallel_tests(), 0)
            self.assertFalse(is_port_offset_enabled())

        # Opt-in via PITLOOP_TEST_GUARD=1 enables both bounded slots and port offsets
        with mock.patch.dict(
            os.environ,
            {"PITLOOP_TEST_GUARD": "1", "PITLOOP_MAX_PARALLEL_TESTS": "", "PITLOOP_AUTO_PORTS": ""},
            clear=False,
        ):
            self.assertEqual(resolve_max_parallel_tests(), OPT_IN_MAX_PARALLEL_TESTS)
            self.assertTrue(is_port_offset_enabled())

        # Explicit PITLOOP_MAX_PARALLEL_TESTS overrides without enabling auto ports
        with mock.patch.dict(
            os.environ,
            {"PITLOOP_TEST_GUARD": "", "PITLOOP_MAX_PARALLEL_TESTS": "4", "PITLOOP_AUTO_PORTS": ""},
            clear=False,
        ):
            self.assertEqual(resolve_max_parallel_tests(), 4)
            self.assertFalse(is_port_offset_enabled())

        off1 = compute_port_offset("repo-a", "task-1")
        off2 = compute_port_offset("repo-a", "task-1")
        self.assertEqual(off1, off2)
        self.assertEqual(off1 % 100, 0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_dir = root / "locks"
            # Disabled by default: multiple concurrent acquisitions do not block
            with mock.patch.dict(
                os.environ,
                {"PITLOOP_TEST_GUARD": "", "PITLOOP_MAX_PARALLEL_TESTS": ""},
                clear=False,
            ):
                with acquire_test_slot("repo-a", lock_dir=lock_dir) as s1:
                    with acquire_test_slot("repo-a", lock_dir=lock_dir) as s2:
                        self.assertIsNone(s1)
                        self.assertIsNone(s2)

            # Hold the single slot when explicitly enabled and verify a second caller times out cleanly
            with acquire_test_slot("repo-a", max_slots=1, lock_dir=lock_dir, wait_timeout_sec=1.0) as slot:
                self.assertEqual(slot, 0)
                with self.assertRaises(TestSlotTimeoutError):
                    with acquire_test_slot("repo-a", max_slots=1, lock_dir=lock_dir, wait_timeout_sec=0.15, poll_interval_sec=0.02):
                        pass

            # Verify PITLOOP_PORT_OFFSET is injected when port_offset is passed and env is unset
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("PITLOOP_PORT_OFFSET", None)
                os.environ.pop("OCX_PORT_OFFSET", None)
                chk = run_shell_check(
                    "acceptance",
                    'echo "OFFSET=$PITLOOP_PORT_OFFSET"',
                    root,
                    repo_key="repo-a",
                    port_offset=300,
                    max_parallel_tests=1,
                    lock_dir=lock_dir,
                )
                self.assertTrue(chk.passed, chk.output_excerpt)
                self.assertIn("OFFSET=300", chk.output_excerpt)

            # Caller-leased PITLOOP_PORT_OFFSET in env is never overwritten
            with mock.patch.dict(os.environ, {"PITLOOP_PORT_OFFSET": "5500"}, clear=False):
                chk_keep = run_shell_check(
                    "acceptance",
                    'echo "OFFSET=$PITLOOP_PORT_OFFSET"',
                    root,
                    repo_key="repo-a",
                    port_offset=300,
                    max_parallel_tests=1,
                    lock_dir=lock_dir,
                )
                self.assertTrue(chk_keep.passed, chk_keep.output_excerpt)
                self.assertIn("OFFSET=5500", chk_keep.output_excerpt)

            # Verify timed-out test command kills spawned child process group (no orphans)
            pid_file = root / "child.pid"
            cmd = f"sleep 60 & echo $! > {pid_file}; wait"
            timed = run_quiet_command(cmd, cwd=root, timeout_sec=0.25, repo_key="repo-a", max_parallel_tests=1, lock_dir=lock_dir)
            self.assertEqual(timed["exit_code"], 124)
            if pid_file.is_file() and pid_file.read_text().strip().isdigit():
                child_pid = int(pid_file.read_text().strip())
                time.sleep(0.15)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)

    def test_delegate_run_records_by_default_and_hook_config_full(self) -> None:
        from ocx.delegate_runner import DelegationRunResult
        from ocx.routing_policy import DelegationPlan

        c_hc, o_hc, e_hc = _run_cli(pitloop_main, ["hook-config", "--full"])
        self.assertEqual(c_hc, 0, e_hc)
        cfg = json.loads(o_hc)["hooks"]
        for ev in ("Notification", "Stop", "SessionEnd", "SubagentStart", "SubagentStop", "PreToolUse"):
            self.assertIn(ev, cfg)
        self.assertTrue(any("rollover stop-check" in str(item) for item in cfg["Stop"]))
        self.assertTrue(any("shunt-guard" in str(item) for item in cfg["PreToolUse"]))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "ocx.db"
            st = root / "state.json"
            fake_plan = DelegationPlan(
                task_class="bulk-read", harness="claude", family="anthropic",
                model="claude-haiku-4-5", profile="cheap", effort="low",
                claude_agent="haiku-reader", command_hint="pitloop delegate-run",
                reason="test",
            )
            fake_res = DelegationRunResult(
                plan=fake_plan, command=("claude", "-p"), dry_run=False, exit_code=0,
                summary="short summary", output_path=str(root / "out.txt"),
                full_chars=4000, summary_chars=40, est_tokens_saved=990, duration_ms=12,
            )
            with mock.patch("ocx.cli.run_delegation", return_value=fake_res):
                c_dr, o_dr, e_dr = _run_cli(
                    pitloop_main,
                    ["--db", str(db), "--state-out", str(st), "delegate-run",
                     "--class", "bulk-read", "--prompt", "Summarize", "--project", "demo", "--json"],
                )
            self.assertEqual(c_dr, 0, e_dr)
            payload = json.loads(o_dr)
            self.assertIn("delegation_id", payload)
            with sqlite3.connect(db) as conn:
                cnt = conn.execute("SELECT COUNT(*) FROM delegation_events").fetchone()[0]
                self.assertEqual(cnt, 1)


if __name__ == "__main__":
    unittest.main()
