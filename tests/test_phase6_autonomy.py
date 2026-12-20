"""Phase 6 tests: hierarchical decisions, 90s catchup, arch-check drift, autofix invariants, DAG & gated wave queue."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from ocx import cli
from ocx.adapters import build_worker_env
from ocx.arch_sync import check_architecture_sync
from ocx.autofix import run_autofix_loop
from ocx.autonomy import (
    build_catchup_brief, record_autonomous_decision, record_human_escalation, render_catchup_html,
    render_catchup_text,
)
from ocx.contracts import build_contract
from ocx.critic import CriticFinding, CriticReport, run_critic_review, save_critic_review
from ocx.dag import DagTaskNode, DagValidationError, MergeQueueError, build_wave_plan, run_wave_merge_queue
from ocx import schema
from ocx.schema import ArchSyncPolicySpec, BudgetSpec, CheckResult, VerificationReport
from ocx.state_machine import TaskStateMachine


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    return res.stdout.strip()


def _init_repo(parent: Path, name: str = "alpha") -> Path:
    repo = parent / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "t@example.com")
    (repo / "core.py").write_text("BASE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


class Phase6AutonomyTests(unittest.TestCase):
    def setUp(self) -> None:
        # Never read the developer's live ~/.config/ocx/config.json (hermetic review caps).
        config_dir = tempfile.TemporaryDirectory()
        self.addCleanup(config_dir.cleanup)
        config = Path(config_dir.name) / "config.json"
        config.write_text("{}", encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"OCX_CONFIG_PATH": str(config)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_catchup_renderers_use_canonical_branding_without_rewriting_user_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with TaskStateMachine(root / "ocx.db", root / "state.json") as machine:
                summary = "OCX CATCH-UP used ocx2 decision in the previous version"
                record_autonomous_decision(
                    machine.connection, actor="test", summary=summary, undo_cmd="echo unchanged",
                )
                brief = build_catchup_brief(machine.connection)
            text, html = render_catchup_text(brief), render_catchup_html(brief)
            self.assertTrue(text.startswith("=== PITLOOP CATCH-UP"))
            self.assertIn("PITLOOP Executive Catch-Up", html)
            self.assertIn("PITLOOP 90-Second Catch-Up", html)
            self.assertIn("pitloop decision undo --id <id>", text)
            self.assertIn("pitloop decision undo --id &lt;ID&gt;", html)
            self.assertIn(summary, text)
            self.assertIn(summary, html)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_decision_tiers_blocked_tasks_in_catchup_and_cli_syntax(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root, "svc-a")
            db, st = root / "ocx.db", root / "state.json"

            # Needs_you task with NO DecisionRecord MUST still appear in Bucket 1 of catchup!
            self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "cut", "pkt-blocked", "--repo", str(repo), "--goal", "blocked task",
            ])
            self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "event", "pkt-blocked", "needs_you", "--reason", "waiting for permission",
            ])
            code, lonely_out, err = self._run_cli(["--db", str(db), "--state-out", str(st), "catchup"])
            self.assertEqual(code, 0, err)
            self.assertIn("1. NEEDS YOUR CALL (1)", lonely_out)
            self.assertIn("pkt-blocked", lonely_out)
            self.assertIn("1 needs_you", lonely_out)

            # Reversible Tier B without --undo MUST fail closed
            code, _, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "decision", "record", "--summary", "Widened allow wall",
            ])
            self.assertEqual(code, 1)
            self.assertIn("undo_cmd", err)

            code, out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "decision", "record", "--actor", "master-planner", "--tier", "tier_b",
                "--project", "svc-a", "--task-id", "pkt-1",
                "--summary", "Widened file wall",
                "--undo", "git -C /tmp/svc-a revert --no-edit abc1234",
                "--json",
            ])
            self.assertEqual(code, 0, err)
            d1_id = json.loads(out)["decision_id"]

            code, out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "decision", "escalate", "--category", "product_copy",
                "--project", "svc-a", "--task-id", "pkt-2",
                "--summary", "Choose badge wording",
                "--option-a", "Priority", "--option-b", "Flagged",
                "--recommended", "A", "--json",
            ])
            self.assertEqual(code, 0, err)
            esc_id = json.loads(out)["decision_id"]

            html_path = root / "catchup.html"
            code, text_out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "catchup", "--visual", str(html_path),
            ])
            self.assertEqual(code, 0, err)
            self.assertIn("pitloop decision undo --id <id>", text_out)
            html_body = html_path.read_text(encoding="utf-8")
            self.assertIn(f"pitloop decision resolve --id {esc_id} --choice A", html_body)

            # Both --id and positional ID work
            code, _, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "decision", "resolve", str(esc_id), "--choice", "A",
            ])
            self.assertEqual(code, 0, err)
            code, undo_out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "decision", "undo", "--id", str(d1_id),
            ])
            self.assertEqual(code, 0, err)
            self.assertIn("revert --no-edit abc1234", undo_out)

    def test_arch_check_detects_missing_north_star_missing_status_invalid_date_and_retired_edges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "projects" / "Clones").mkdir(parents=True)
            r_bare = _init_repo(ws / "projects", "no-status-repo")

            # 1. Missing both North Star and STATUS.md MUST report explicit drift findings (never 0 drift!)
            # The layout this check used before it was configurable, now set explicitly.
            layout = ArchSyncPolicySpec(
                north_star_path="hub/ARCHITECTURE-NORTH-STAR.md",
                project_dirs=("projects",),
                extra_project_subdirs=("projects/Clones",),
            )
            rep_missing = check_architecture_sync(ws, arch_sync=layout)
            kinds_missing = {(f.kind, f.project) for f in rep_missing.findings}
            self.assertIn(("missing_north_star", "workspace"), kinds_missing)
            self.assertIn(("missing_status_file", "no-status-repo"), kinds_missing)

            # 2. Invalid updated date + retired active edge + unlisted clone
            (ws / "hub").mkdir()
            (r_bare / "STATUS.md").write_text("---\nstate: retiring\nupdated: not-a-date\nsummary: paused\n---\n", encoding="utf-8")
            r_clone = _init_repo(ws / "projects" / "Clones", "partner-portal")
            (r_clone / "STATUS.md").write_text("---\nhealth: green\nupdated: 2026-10-01\n---\n", encoding="utf-8")
            ns = ws / "hub" / "ARCHITECTURE-NORTH-STAR.md"
            ns.write_text(
                "# North Star\n\n## 2. Project Boundaries\n| `no-status-repo` | old | a | b | Retiring |\n\n"
                "## 3. Cross-Project Interaction Graph\n- `no-status-repo` -> `core-hub`: live feed\n",
                encoding="utf-8",
            )
            rep2 = check_architecture_sync(ws, north_star_path=ns, max_git_lag_days=3, arch_sync=layout)
            kinds2 = {(f.kind, f.project) for f in rep2.findings}
            self.assertIn(("invalid_or_missing_updated", "no-status-repo"), kinds2)
            self.assertIn(("retired_active_edge", "no-status-repo"), kinds2)
            self.assertIn(("unlisted_in_north_star", "partner-portal"), kinds2)
            self.assertIn(("missing_state_or_milestone", "partner-portal"), kinds2)

    def test_autofix_legal_transitions_real_tier2_critic_cap_timeout_and_exact_commit_range_undo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root)
            machine = TaskStateMachine(root / "ocx.db", root / "state.json")
            self.addCleanup(machine.close)
            base_sha = _git(repo, "rev-parse", "main")

            # 1. Queued Tier 1 task succeeds on pass 0 without InvalidTransitionError!
            c_t1 = build_contract(
                task_id="t1-queued", project="alpha", repo_root=str(repo), goal="tier1",
                base_ref="main", base_sha=base_sha, branch="ocx/t1-queued", worktree=str(repo),
                tier=1, executor="claude",
            )
            t1 = machine.create_task(c_t1)
            res_t1 = run_autofix_loop(
                machine, t1,
                repair_dispatcher=lambda _t, _p, _r: 0,
                verify_fn=lambda t: VerificationReport(
                    t.project, t.task_id, base_sha, base_sha, True, (), (), (), (), 0.1, "2026-12-03T00:00:00Z"
                ),
            )
            self.assertTrue(res_t1.passed)
            self.assertEqual(res_t1.final_state, "ready_to_merge")

            # 2. Real critic policy on Tier 2 (cap=2) with injected runner: R1 blocker -> 1 repair (2 commits!) -> R2 blocker -> escalates cleanly (no uncaught RoundCapError!) and records exact before..after undo range!
            wt2 = root / "wt2"
            subprocess.run(["git", "clone", "--quiet", str(repo), str(wt2)], check=True)
            _git(wt2, "config", "user.name", "T")
            _git(wt2, "config", "user.email", "t@e.com")
            (wt2 / "core.py").write_text("BASE = 2\n", encoding="utf-8")
            _git(wt2, "add", "core.py")
            _git(wt2, "commit", "-m", "initial task commit")
            pre_repair_sha = _git(wt2, "rev-parse", "HEAD")

            c_t2 = build_contract(
                task_id="t2-cap", project="alpha", repo_root=str(repo), goal="tier2",
                base_ref="main", base_sha=base_sha, branch="main", worktree=str(wt2),
                tier=2, executor="claude",
            )
            t2 = machine.create_task(c_t2)

            def make_two_commits(_task, _prompt, _rnd):
                (wt2 / "core.py").write_text("BASE = 3\n", encoding="utf-8")
                _git(wt2, "add", "core.py")
                _git(wt2, "commit", "-m", "repair part 1")
                (wt2 / "extra.py").write_text("EXTRA = 1\n", encoding="utf-8")
                _git(wt2, "add", "extra.py")
                _git(wt2, "commit", "-m", "repair part 2")
                return 0

            def real_critic_with_mock_runner(task_obj, **kw):
                payload = json.dumps({
                    "verdict": "changes_requested",
                    "summary": "Still has a blocker.",
                    "blockers": [{"title": "Bug", "detail": "Fix core.py", "file_path": "core.py", "line_number": 1, "suggested_fix": None}],
                    "notes": [],
                })
                return run_critic_review(
                    task_obj,
                    runner=lambda *_a, **_k: subprocess.CompletedProcess(["codex"], 0, payload, ""),
                    **kw,
                )

            res_t2 = run_autofix_loop(
                machine, t2,
                repair_dispatcher=make_two_commits,
                max_rounds=2,
                verify_fn=lambda t: VerificationReport(
                    t.project, t.task_id, base_sha, _git(wt2, "rev-parse", "HEAD"), True, (), (), (), (), 0.1, "2026-12-03T00:00:00Z"
                ),
                critic_fn=real_critic_with_mock_runner,
            )
            post_repair_sha = _git(wt2, "rev-parse", "HEAD")
            self.assertFalse(res_t2.passed)
            self.assertEqual(res_t2.rounds_used, 1)
            self.assertEqual(res_t2.final_state, "needs_you")
            self.assertIsNotNone(res_t2.escalation_id)
            row = machine.connection.execute(
                "SELECT undo_cmd FROM decisions WHERE task_id = 't2-cap' AND tier = 'tier_a'"
            ).fetchone()
            self.assertIn(f"{pre_repair_sha}..{post_repair_sha}", row[0])

            # 3. Repair TimeoutExpired does not abandon task in running; escalates cleanly to needs_you and records 0 false undo rows!
            c_to = build_contract(
                task_id="t-timeout", project="alpha", repo_root=str(repo), goal="timeout",
                base_ref="main", base_sha=base_sha, branch="ocx/t-timeout", worktree=str(repo),
                tier=1, executor="claude",
            )
            t_to = machine.create_task(c_to)
            res_to = run_autofix_loop(
                machine, t_to,
                repair_dispatcher=lambda _t, _p, _r: (_ for _ in ()).throw(subprocess.TimeoutExpired("claude", 5)),
                max_rounds=2,
                verify_fn=lambda t: VerificationReport(
                    t.project, t.task_id, base_sha, base_sha, False,
                    (CheckResult("acceptance", False, "pytest", 1, 0.1, "failed", "err"),),
                    (), (), (), 0.1, "2026-12-03T00:00:00Z",
                ),
            )
            self.assertFalse(res_to.passed)
            self.assertEqual(res_to.final_state, "needs_you")
            no_commit_rows = machine.connection.execute(
                "SELECT COUNT(*) FROM decisions WHERE task_id = 't-timeout' AND tier = 'tier_a'"
            ).fetchone()[0]
            self.assertEqual(no_commit_rows, 0)

    def test_dag_character_class_and_unrestricted_collisions_and_gated_incremental_wave_queue(self) -> None:
        # 1. Bracket character class overlap src/[ab].py vs src/[bc].py MUST be rejected!
        with self.assertRaises(DagValidationError):
            build_wave_plan("w1", ".", "main", [
                DagTaskNode("a", "edit ab", allowed_paths=("src/[ab].py",)),
                DagTaskNode("b", "edit bc", allowed_paths=("src/[bc].py",)),
            ])

        # Disjoint character classes src/[ab].py vs src/[cd].py are allowed in parallel!
        disjoint_plan = build_wave_plan("w1", ".", "main", [
            DagTaskNode("a", "edit ab", allowed_paths=("src/[ab].py",)),
            DagTaskNode("b", "edit cd", allowed_paths=("src/[cd].py",)),
        ])
        self.assertEqual(disjoint_plan.layers, (("a", "b"),))

        # Empty allowed_paths (unrestricted) beside another task MUST be rejected!
        with self.assertRaises(DagValidationError):
            build_wave_plan("w1", ".", "main", [
                DagTaskNode("a", "unrestricted", allowed_paths=()),
                DagTaskNode("b", "scoped", allowed_paths=("web/*",)),
            ])

        # 2. Gated wave queue: rejects unverified/held tasks, preserves incremental wave progress, rolls back on timeout or regression of task A by task B!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root, "wave-repo")
            db, st = root / "ocx.db", root / "state.json"

            # Cut Tier 1 pkt-a and pkt-b
            for tid, fname, content, check in (
                ("pkt-a", "a.py", "VAL = 10\n", "python3 -c 'import pathlib, a; assert a.VAL == 10 and not pathlib.Path(\"regressed_a.txt\").exists()'"),
                ("pkt-b", "b.py", "B = 20\n", "python3 -c 'import b; assert b.B == 20'"),
            ):
                code, out, err = self._run_cli([
                    "--db", str(db), "--state-out", str(st),
                    "cut", tid, "--repo", str(repo), "--tier", "1",
                    "--goal", tid, "--acceptance", check, "--json",
                ])
                self.assertEqual(code, 0, err)
                wt = Path(json.loads(out)["task"]["worktree"])
                (wt / fname).write_text(content, encoding="utf-8")
                _git(wt, "add", fname)
                _git(wt, "commit", "-m", f"add {fname}")

            # Queue MUST reject queued pkt-a AND manually ready_to_merge pkt-a without Stage 1 verification!
            code, _, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "queue", "wave/r1", "--repo", str(repo), "--tasks", "pkt-a",
            ])
            self.assertEqual(code, 1)
            self.assertIn("ready_to_merge", err)
            self._run_cli(["--db", str(db), "--state-out", str(st), "event", "pkt-a", "running"])
            self._run_cli(["--db", str(db), "--state-out", str(st), "event", "pkt-a", "ready_to_merge"])
            code, _, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "queue", "wave/r1", "--repo", str(repo), "--tasks", "pkt-a",
            ])
            self.assertEqual(code, 1)
            self.assertIn("no passing Stage 1 verification", err)

            # Verify pkt-a and pkt-b; hold pkt-b -> queue pkt-b rejected while held!
            self._run_cli(["--db", str(db), "--state-out", str(st), "verify", "pkt-a"])
            self._run_cli(["--db", str(db), "--state-out", str(st), "verify", "pkt-b"])
            self._run_cli(["--db", str(db), "--state-out", str(st), "hold", "pkt-b", "--reason", "wait"])
            code, _, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "queue", "wave/r1", "--repo", str(repo), "--tasks", "pkt-b",
            ])
            self.assertEqual(code, 1)
            self.assertIn("held", err)
            self._run_cli(["--db", str(db), "--state-out", str(st), "unhold", "pkt-b"])

            # Incremental queue 1: merge pkt-a first
            code, q1_out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "queue", "wave/r1", "--repo", str(repo), "--tasks", "pkt-a", "--json",
            ])
            self.assertEqual(code, 0, err)
            sha_after_a = json.loads(q1_out)["final_sha"]

            # Incremental queue 2: merge pkt-b WITHOUT losing pkt-a!
            code, q2_out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "queue", "wave/r1", "--repo", str(repo), "--tasks", "pkt-b", "--json",
            ])
            self.assertEqual(code, 0, err)
            q2_data = json.loads(q2_out)
            q_wt = Path(q2_data["worktree_path"])
            self.assertTrue((q_wt / "a.py").is_file())
            self.assertTrue((q_wt / "b.py").is_file())
            sha_after_b = q2_data["final_sha"]
            self.assertNotEqual(sha_after_a, sha_after_b)

            # Task C passes its own check, but overwrites a.py breaking pkt-a's accumulated check -> MUST fail and roll wave back to sha_after_b!
            code, out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "cut", "pkt-c", "--repo", str(repo), "--tier", "1",
                "--goal", "regresses a", "--acceptance", "python3 -c 'assert True'", "--json",
            ])
            wt_c = Path(json.loads(out)["task"]["worktree"])
            (wt_c / "regressed_a.txt").write_text("oops\n", encoding="utf-8")
            _git(wt_c, "add", "regressed_a.txt")
            _git(wt_c, "commit", "-m", "break a")
            self._run_cli(["--db", str(db), "--state-out", str(st), "verify", "pkt-c"])

            code, _, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "queue", "wave/r1", "--repo", str(repo), "--tasks", "pkt-c",
            ])
            self.assertEqual(code, 1)
            self.assertIn("pkt-a", err)
            self.assertEqual(_git(q_wt, "rev-parse", "HEAD"), sha_after_b)

            # Timeout inside check_runner ALSO rolls back cleanly to sha_after_b!
            cand_c = _git(wt_c, "rev-parse", "HEAD")
            with self.assertRaises(MergeQueueError):
                run_wave_merge_queue(
                    repo,
                    wave_branch="wave/r1",
                    base_ref="main",
                    task_candidates=[("pkt-c", cand_c, "sleep 10")],
                    check_runner=lambda *_a: (_ for _ in ()).throw(subprocess.TimeoutExpired("sleep", 1)),
                    # This case exercises check-timeout rollback, so admission is granted explicitly.
                    admission_fn=lambda tid, sha: (True, "timeout rollback fixture"),
                )
            self.assertEqual(_git(q_wt, "rev-parse", "HEAD"), sha_after_b)
            self.assertEqual(_git(q_wt, "status", "--porcelain"), "")

    def test_six_pilot_improvements_and_restricted_offline_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root, "imp-repo")
            db, st = root / "ocx.db", root / "state.json"

            code, out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "cut", "pkt-six", "--repo", str(repo), "--tier", "3",
                "--allow", "core.py", "--goal", "six improvements", "--json",
            ])
            self.assertEqual(code, 0, err)
            cut_payload = json.loads(out)
            wt = Path(cut_payload["task"]["worktree"])

            c_restricted = build_contract(
                task_id="pkt-six", project="imp-repo", repo_root=str(repo), goal="six",
                base_ref="main", base_sha=cut_payload["task"]["base_sha"], branch=cut_payload["task"]["branch"],
                worktree=str(wt), tier=3, executor="claude",
            )
            r_env = build_worker_env(c_restricted, scrub=True, offline_packages=True)
            self.assertEqual(r_env["npm_config_offline"], "true")
            self.assertEqual(r_env["UV_OFFLINE"], "1")

            code, _, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "update", "pkt-six", "--clear-allow", "--allow", "x.py",
            ])
            self.assertEqual(code, 1)
            self.assertIn("Cannot combine", err)

            code, out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "update", "pkt-six", "--add-allow", "evidence/**", "--actor", "planner-A", "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["allowed_paths"], ["core.py", "evidence/**"])

            code, out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "update", "pkt-six", "--allow", "core.py", "--allow", "evidence/**", "--allow", "extra.py",
                "--actor", "planner-B", "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["replaced_warning"]["previous_actor"], "planner-A")

            (wt / "evidence").mkdir()
            (wt / "evidence" / "big.txt").write_text("E" * 500_000 + "\n", encoding="utf-8")
            (wt / "core.py").write_text("BASE = 2\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", "code + huge evidence")
            head_sha = _git(wt, "rev-parse", "HEAD")

            code, v_out, err = self._run_cli(["--db", str(db), "--state-out", str(st), "verify", "pkt-six"])
            self.assertEqual(code, 0, err)
            self.assertIn(f"head={head_sha}", v_out)
            self.assertIn("state=awaiting_review", v_out)
            receipt_file = wt.parent / "pkt-six.receipt.json"
            raw_sha = hashlib.sha256(receipt_file.read_bytes()).hexdigest()
            self.assertIn(f"sha256={raw_sha}", v_out)
            self.assertNotIn("receipt_sha256", json.loads(receipt_file.read_text(encoding="utf-8")))

            code, r_out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "review", "pkt-six", "--round", "3", "--dry-run", "--json",
            ])
            self.assertEqual(code, 0, err)
            r_preview = json.loads(r_out)
            self.assertEqual(r_preview["max_rounds"], 3)
            self.assertEqual(r_preview["round_num"], 3)
            self.assertLess(r_preview["diff_chars"], 2000)
            self.assertIn("evidence/big.txt", r_preview["excluded_paths"])

            code, h_out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "hold", "pkt-six", "--reason", "waiting on upstream pa-base merge",
            ])
            self.assertEqual(code, 0, err)
            self.assertIn("HELD: waiting on upstream pa-base merge", h_out)

            code, u_out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st),
                "unhold", "pkt-six", "--to", "ready_to_merge",
            ])
            self.assertEqual(code, 0, err)
            self.assertIn("ready_to_merge", u_out)


    def test_r2_astra_regressions_dag_rounds_autofix_descendants_and_queue_reviews(self) -> None:
        import os, time
        from ocx.autofix import run_process_group_bounded
        from ocx.critic import save_critic_review

        for left_wall, right_wall in (
            (("src/*.py",), ("src/nested/x.py",)),
            (("src/api.v2",), ("src/api.v2/x.py",)),
            ((".",), ("web/*",)),
            (("src/../web/a.py",), ("web/*",)),
            (("src/[\u03b1\u03b2].py",), ("src/[\u03b2\u03b3].py",)),
        ):
            with self.subTest(left=left_wall, right=right_wall):
                with self.assertRaises(DagValidationError):
                    build_wave_plan("w", ".", "main", [
                        DagTaskNode("a", "a", allowed_paths=left_wall),
                        DagTaskNode("b", "b", allowed_paths=right_wall),
                    ])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pid_file = root / "grandchild.pid"
            spawn_py = root / "spawner.py"
            spawn_py.write_text(
                "import pathlib, signal, subprocess, sys, time\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])\n"
                "pathlib.Path(sys.argv[1]).write_text(str(p.pid))\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            cmd = f"python3 {str(spawn_py)!r} {str(pid_file)!r} && sleep 10"
            with self.assertRaises(subprocess.TimeoutExpired):
                run_process_group_bounded(cmd, cwd=root, shell=True, timeout_sec=0.5)
            self.assertTrue(pid_file.is_file())
            grand_pid = int(pid_file.read_text().strip())
            time.sleep(0.2)
            with self.assertRaises(ProcessLookupError):
                os.kill(grand_pid, 0)

            repo = _init_repo(root, "r2-repo")
            db, st = root / "ocx.db", root / "state.json"
            self._run_cli(["--db", str(db), "--state-out", str(st), "cut", "t-cap", "--repo", str(repo), "--tier", "1", "--goal", "cap"])
            code, _, err = self._run_cli(["--db", str(db), "--state-out", str(st), "autofix", "t-cap", "--max-rounds", "4"])
            self.assertEqual(code, 1)
            self.assertIn("2-repair hard cap", err)

            code, out, err = self._run_cli(["--db", str(db), "--state-out", str(st), "cut", "t-t3", "--repo", str(repo), "--tier", "3", "--goal", "t3", "--json"])
            wt3 = Path(json.loads(out)["task"]["worktree"])
            (wt3 / "core.py").write_text("BASE = 5\n", encoding="utf-8")
            _git(wt3, "add", "core.py")
            _git(wt3, "commit", "-m", "edit")
            cand_sha = _git(wt3, "rev-parse", "HEAD")
            base_sha = _git(repo, "rev-parse", "main")
            self._run_cli(["--db", str(db), "--state-out", str(st), "verify", "t-t3"])

            with TaskStateMachine(db, st) as machine:
                save_critic_review(machine.connection, CriticReport(
                    "r2-repo", "t-t3", 1, "codex", "gpt-6-astra", base_sha, cand_sha,
                    "approve", (), (), "R1 ok", 1.0, "2026-12-03T00:00:00Z"
                ))
                save_critic_review(machine.connection, CriticReport(
                    "r2-repo", "t-t3", 2, "codex", "gpt-6-astra", base_sha, cand_sha,
                    "changes_requested", (CriticFinding("blocker", "B", "D", "core.py", 1, None),), (), "R2 block", 1.0, "2026-12-03T00:00:05Z"
                ))
                machine.connection.commit()
                machine.transition_task("r2-repo", "t-t3", "ready_to_merge", source="test", review_rounds=2)

            code, _, err = self._run_cli(["--db", str(db), "--state-out", str(st), "review", "t-t3", "--round", "1"])
            self.assertEqual(code, 1)
            self.assertIn("cannot rewind", err)

            code, _, err = self._run_cli(["--db", str(db), "--state-out", str(st), "queue", "wave/w2", "--repo", str(repo), "--tasks", "t-t3"])
            self.assertEqual(code, 1)
            self.assertIn("changes_requested", err)


    def test_r3_symlink_rollback_caret_fnmatch_and_review_id_ordering(self) -> None:
        from ocx.critic import save_critic_review
        from ocx.dag import _restore_worktree_to_sha

        # 1. Python fnmatch treats [^a] literally (`^` or `a`), so src/[^a].py and src/a.py OVERLAP on src/a.py!
        with self.assertRaises(DagValidationError):
            build_wave_plan("w-caret", ".", "main", [
                DagTaskNode("a", "a", allowed_paths=("src/[^a].py",)),
                DagTaskNode("b", "b", allowed_paths=("src/a.py",)),
            ])
        # Whereas Python fnmatch `[!a]` negates `a`, so `src/[!a].py` and `src/a.py` are disjoint!
        ok_plan = build_wave_plan("w-bang", ".", "main", [
            DagTaskNode("a", "a", allowed_paths=("src/[!a].py",)),
            DagTaskNode("b", "b", allowed_paths=("src/a.py",)),
        ])
        self.assertEqual(ok_plan.layers, (("a", "b"),))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root, "sym-repo")
            base_sha = _git(repo, "rev-parse", "main")
            outside_file = root / "outside_precious.txt"
            outside_file.write_text("DO_NOT_DELETE\n", encoding="utf-8")

            # 2. Untracked symlinks (pointing to tracked core.py AND to outside_file) MUST be unlinked without deleting targets!
            (repo / "link_to_tracked").symlink_to(repo / "core.py")
            (repo / "link_to_outside").symlink_to(outside_file)
            _restore_worktree_to_sha(repo, base_sha)
            self.assertFalse((repo / "link_to_tracked").is_symlink())
            self.assertFalse((repo / "link_to_outside").is_symlink())
            self.assertTrue((repo / "core.py").is_file(), "Tracked file deleted through untracked symlink!")
            self.assertTrue(outside_file.is_file(), "External file deleted through untracked symlink!")
            self.assertEqual(_git(repo, "status", "--porcelain", "--untracked-files=all"), "")

            # 3. Queue selects chronological latest review (greatest review_id), NOT highest round_num!
            db, st = root / "ocx.db", root / "state.json"
            code, out, err = self._run_cli(["--db", str(db), "--state-out", str(st), "cut", "t-ord", "--repo", str(repo), "--tier", "3", "--goal", "ord", "--json"])
            wt = Path(json.loads(out)["task"]["worktree"])
            (wt / "core.py").write_text("BASE = 7\n", encoding="utf-8")
            _git(wt, "add", "core.py")
            _git(wt, "commit", "-m", "v7")
            cand_sha = _git(wt, "rev-parse", "HEAD")
            self._run_cli(["--db", str(db), "--state-out", str(st), "verify", "t-ord"])

            # Case A: R3 approve (review_id=1) followed LATER by overridden R1 changes_requested (review_id=2) -> MUST reject!
            with TaskStateMachine(db, st) as machine:
                save_critic_review(machine.connection, CriticReport(
                    "sym-repo", "t-ord", 3, "codex", "gpt-6-astra", base_sha, cand_sha,
                    "approve", (), (), "old R3 ok", 1.0, "2026-12-03T00:00:00Z"
                ))
                save_critic_review(machine.connection, CriticReport(
                    "sym-repo", "t-ord", 1, "codex", "gpt-6-astra", base_sha, cand_sha,
                    "changes_requested", (CriticFinding("blocker", "B", "D", "core.py", 1, None),), (), "newer R1 block", 1.0, "2026-12-03T00:00:10Z"
                ))
                machine.connection.commit()
                machine.transition_task("sym-repo", "t-ord", "ready_to_merge", source="test", review_rounds=3)

            code, _, err = self._run_cli(["--db", str(db), "--state-out", str(st), "queue", "wave/w-ord", "--repo", str(repo), "--tasks", "t-ord"])
            self.assertEqual(code, 1)
            self.assertIn("changes_requested", err)

            # Case B: Newer overridden R2 approve (review_id=3) -> now latest review IS approve -> queue succeeds!
            # The approval must be bound to the task's active attempt and contract to count.
            from ocx.admission import contract_fingerprint_for_task

            with TaskStateMachine(db, st) as machine:
                task = machine.get_task("sym-repo", "t-ord")
                save_critic_review(machine.connection, CriticReport(
                    "sym-repo", "t-ord", 2, "codex", "gpt-6-astra", base_sha, cand_sha,
                    "approve", (), (), "newest R2 ok", 1.0, "2026-12-03T00:00:20Z"
                ), attempt_id=task.attempt_id, contract_fingerprint=contract_fingerprint_for_task(task))
                machine.connection.commit()
            code, _, err = self._run_cli(["--db", str(db), "--state-out", str(st), "queue", "wave/w-ord", "--repo", str(repo), "--tasks", "t-ord"])
            self.assertEqual(code, 0, err)


    def test_backslash_untracked_filename_and_held_preserved_on_container_finish(self) -> None:
        from ocx.dag import _restore_worktree_to_sha
        from ocx.schema import BackendHandle

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root, "bs-repo")
            (repo / "src" / "ocx").mkdir(parents=True)
            tracked = repo / "src" / "ocx" / "containers.py"
            tracked.write_text("TRACKED = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add tracked")
            base_sha = _git(repo, "rev-parse", "HEAD")

            # 1. Literal POSIX filename containing backslashes MUST delete itself, NEVER src/ocx/containers.py!
            untracked_bs = repo / "src\\ocx\\containers.py"
            untracked_bs.write_text("UNTRACKED = 1\n", encoding="utf-8")
            _restore_worktree_to_sha(repo, base_sha)
            self.assertTrue(tracked.is_file(), "Tracked file deleted due to backslash normalization!")
            self.assertFalse(untracked_bs.exists(), "Untracked backslash file was not removed!")

            # 2. Concurrent hold while foreground container executes MUST NOT be overwritten to ready_to_merge on exit!
            db, st = root / "ocx.db", root / "state.json"
            self._run_cli(["--db", str(db), "--state-out", str(st), "cut", "t-hold-fg", "--repo", str(repo), "--goal", "fg"])

            def concurrent_hold_launch(self_cb, plan, *, task_id: str, wait: bool = False, run_timeout_sec=None):
                # Simulate operator placing task on hold while container is mid-run!
                with TaskStateMachine(db, st) as m:
                    m.transition_task("bs-repo", "t-hold-fg", "held", source="hold:cli", reason="hold during run")
                return BackendHandle(backend="container", container_id="c-1", exit_code=0, message="ok")

            with (
                mock.patch("ocx.containers.ContainerBackend.is_available", return_value=True),
                mock.patch("ocx.containers.ContainerBackend.launch", new=concurrent_hold_launch),
            ):
                code, out, err = self._run_cli([
                    "--db", str(db), "--state-out", str(st),
                    "run", "t-hold-fg", "--backend", "container", "--json",
                ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["task"]["state"], "held")


    def test_atomic_hold_interleaving_before_exit_and_hook_transactions(self) -> None:
        from ocx.hooks import process_hook_stdin
        from ocx.schema import BackendHandle

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root, "race-repo")
            db, st = root / "ocx.db", root / "state.json"
            self._run_cli(["--db", str(db), "--state-out", str(st), "cut", "t-race", "--repo", str(repo), "--goal", "race"])

            real_transition = TaskStateMachine.transition_task
            injected = {"done": False}

            def racing_transition(self_sm, project, task_id, to_state, **kwargs):
                if kwargs.get("source") == "exit:container" and not injected["done"]:
                    injected["done"] = True
                    with TaskStateMachine(db, st) as operator_sm:
                        operator_sm.transition_task(project, task_id, "held", source="hold:cli", reason="interleaved hold")
                return real_transition(self_sm, project, task_id, to_state, **kwargs)

            with (
                mock.patch("ocx.containers.ContainerBackend.is_available", return_value=True),
                mock.patch(
                    "ocx.containers.ContainerBackend.launch",
                    return_value=BackendHandle(backend="container", container_id="c-race", exit_code=0, message="ok"),
                ),
                mock.patch.object(TaskStateMachine, "transition_task", new=racing_transition),
            ):
                code, out, err = self._run_cli([
                    "--db", str(db), "--state-out", str(st),
                    "run", "t-race", "--backend", "container", "--json",
                ])
            self.assertEqual(code, 0, err)
            self.assertTrue(injected["done"])
            payload_task = json.loads(out)["task"]
            self.assertEqual(payload_task["state"], "held")
            self.assertEqual(payload_task["reason"], "interleaved hold")

            process_hook_stdin(
                json.dumps({"hook_event_name": "Stop"}),
                env={"OCX_ROLE": "executor", "OCX_PROJECT": "race-repo", "OCX_TASK_ID": "t-race"},
                db_path=db,
                state_path=st,
            )
            with TaskStateMachine(db, st) as verify_sm:
                after_hook = verify_sm.get_task("race-repo", "t-race")
                assert after_hook is not None
                self.assertEqual(after_hook.state, "held")
                self.assertEqual(after_hook.reason, "interleaved hold")

class RetiredLedgerGuardTests(unittest.TestCase):
    """v1.6 DDL guards: autonomy's table bootstrap must refuse a retired legacy ledger."""

    MARKER = {"migration_id": "mig-1", "target_profile": "work", "retired_at": "2026-12-17T01:11:00Z"}

    def _retired_wal_ledger(self, root: Path) -> tuple[Path, sqlite3.Connection]:
        path = root / "legacy.db"
        with contextlib.closing(sqlite3.connect(path)) as setup:
            setup.execute("PRAGMA journal_mode=wal")
            setup.execute("CREATE TABLE legacy_meta (k TEXT PRIMARY KEY, v TEXT)")
            setup.commit()
        idle = sqlite3.connect(path)  # opened before the retirement, zero statements run
        self.addCleanup(idle.close)
        with contextlib.closing(sqlite3.connect(path)) as retirer:
            retirer.execute("BEGIN IMMEDIATE")
            schema.write_ledger_retired_marker(retirer, **self.MARKER)
            retirer.execute("COMMIT")
        return path, idle

    @staticmethod
    def _master(path: Path) -> list[tuple[object, ...]]:
        with contextlib.closing(sqlite3.connect(path)) as conn:
            return conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()

    def test_autonomy_entry_points_fail_closed_on_a_retired_wal_ledger_without_writes(self) -> None:
        entry_points = {
            "record_autonomous_decision": lambda conn: record_autonomous_decision(
                conn, actor="agent", summary="s", undo_cmd="git revert HEAD"),
            "build_catchup_brief": lambda conn: build_catchup_brief(conn),
        }
        for name, call in entry_points.items():
            with self.subTest(entry_point=name), tempfile.TemporaryDirectory() as tmp:
                path, idle = self._retired_wal_ledger(Path(tmp))
                before = self._master(path)
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    call(idle)
                self.assertIn("retired", str(caught.exception))
                self.assertIn("'work'", str(caught.exception))
                self.assertFalse(idle.in_transaction)
                self.assertEqual(self._master(path), before)
                self.assertNotIn("decisions", [row[1] for row in before])

    def test_autonomy_bootstrap_keeps_a_callers_open_transaction_uncommitted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ocx.db"
            conn = sqlite3.connect(path)
            self.addCleanup(conn.close)
            conn.execute("CREATE TABLE caller_scratch (x)")
            conn.commit()
            conn.execute("BEGIN")
            conn.execute("INSERT INTO caller_scratch VALUES (1)")
            build_catchup_brief(conn)
            self.assertTrue(conn.in_transaction)
            self.assertTrue(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'decisions'").fetchone())
            conn.rollback()  # nothing was committed behind the caller's back
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM caller_scratch").fetchone(), (0,))
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'decisions'").fetchone())


class WorkflowPolicyNeutralDefaultsTests(unittest.TestCase):
    """Default actor, recommendation label, and arch-sync layout come from workflow.toml."""

    def setUp(self) -> None:
        config_dir = tempfile.TemporaryDirectory()
        self.addCleanup(config_dir.cleanup)
        self.config_dir = Path(config_dir.name)
        (self.config_dir / "config.json").write_text("{}", encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"OCX_CONFIG_PATH": str(self.config_dir / "config.json")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _workflow(self, text: str) -> None:
        (self.config_dir / "workflow.toml").write_text(text, encoding="utf-8")

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _escalate(self, conn: sqlite3.Connection, **extra: str):
        return record_human_escalation(
            conn, summary="Pick a name", option_a="One", option_b="Two", recommended="A", **extra,
        )

    def test_escalation_actor_defaults_to_planner_then_follows_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with TaskStateMachine(Path(tmp) / "ocx.db", Path(tmp) / "state.json") as machine:
                self.assertEqual(self._escalate(machine.connection).actor, "planner")
                self._workflow('[topology]\ndefault_actor = "lead-agent"\n')
                self.assertEqual(self._escalate(machine.connection).actor, "lead-agent")
                self.assertEqual(self._escalate(machine.connection, actor="explicit").actor, "explicit")

    def test_cli_decision_actor_defaults_to_planner_then_follows_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db, st = Path(tmp) / "ocx.db", Path(tmp) / "state.json"
            base = ["--db", str(db), "--state-out", str(st), "decision", "record",
                    "--summary", "Small fix", "--undo", "git revert HEAD", "--json"]
            code, out, err = self._run_cli(base)
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["actor"], "planner")
            self._workflow('[topology]\ndefault_actor = "lead-agent"\n')
            code, out, err = self._run_cli(base)
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["actor"], "lead-agent")
            code, out, err = self._run_cli(base + ["--actor", "someone"])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["actor"], "someone")

    def test_recommendation_label_default_configured_explicit_and_escaped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with TaskStateMachine(Path(tmp) / "ocx.db", Path(tmp) / "state.json") as machine:
                self._escalate(machine.connection)
                brief = build_catchup_brief(machine.connection)
            html_default = render_catchup_html(brief)
            self.assertIn("Planner recommends: <code>A</code>", html_default)
            self.assertNotIn("Master Planner", html_default)
            self._workflow('[topology]\nrecommendation_label = "Lead <b>suggests</b>"\n')
            html_configured = render_catchup_html(brief)
            self.assertIn("Lead &lt;b&gt;suggests&lt;/b&gt;: <code>A</code>", html_configured)
            self.assertNotIn("<b>suggests", html_configured)
            html_explicit = render_catchup_html(brief, recommendation_label="Team picks")
            self.assertIn("Team picks: <code>A</code>", html_explicit)

    def test_legacy_and_new_actor_rows_render_together(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with TaskStateMachine(Path(tmp) / "ocx.db", Path(tmp) / "state.json") as machine:
                conn = machine.connection
                record_autonomous_decision(conn, actor="master-planner", summary="Legacy ruling",
                                           undo_cmd="git revert legacy")
                record_autonomous_decision(conn, actor="planner", summary="New ruling",
                                           undo_cmd="git revert new")
                self._escalate(conn, actor="master-planner")
                self._escalate(conn)
                brief = build_catchup_brief(conn)
            self.assertEqual({d.actor for d in brief.decided_while_away}, {"master-planner", "planner"})
            self.assertEqual({d.actor for d in brief.needs_your_call}, {"master-planner", "planner"})
            text = render_catchup_text(brief)
            html_out = render_catchup_html(brief)
            for rendered in (text, html_out):
                self.assertIn("Legacy ruling", rendered)
                self.assertIn("New ruling", rendered)
                self.assertIn("master-planner", rendered)
            self.assertEqual(html_out.count("Planner recommends:"), 2)

    def test_wave_merge_decision_actor_follows_workflow(self) -> None:
        for configured, expected in ((None, "planner"), ("lead-agent", "lead-agent")):
            with self.subTest(configured=configured), tempfile.TemporaryDirectory() as tmp:
                if configured:
                    self._workflow(f'[topology]\ndefault_actor = "{configured}"\n')
                else:
                    (self.config_dir / "workflow.toml").unlink(missing_ok=True)
                repo = _init_repo(Path(tmp))
                _git(repo, "checkout", "-b", "feature")
                (repo / "feature.py").write_text("X = 1\n", encoding="utf-8")
                _git(repo, "add", ".")
                _git(repo, "commit", "-m", "feature")
                cand = _git(repo, "rev-parse", "HEAD")
                _git(repo, "checkout", "main")
                with TaskStateMachine(Path(tmp) / "ocx.db", Path(tmp) / "state.json") as machine:
                    run_wave_merge_queue(
                        repo, wave_branch="wave/policy", base_ref="main",
                        task_candidates=[("pkt-f", cand, None)], conn=machine.connection,
                        project="alpha", admission_fn=lambda tid, sha: (True, "fixture"),
                    )
                    actors = [row[0] for row in machine.connection.execute(
                        "SELECT actor FROM decisions WHERE category = 'wave_merge'")]
                self.assertEqual(actors, [expected])

    def _layout(self, ws: Path) -> tuple[Path, Path]:
        (ws / "projects" / "Clones").mkdir(parents=True)
        top = _init_repo(ws / "projects", "top-repo")
        clone = _init_repo(ws / "projects" / "Clones", "clone-repo")
        (ws / "hub").mkdir()
        return top, clone

    def test_arch_sync_neutral_defaults_skip_north_star_and_extra_subdirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self._layout(ws)
            report = check_architecture_sync(ws)
            kinds = {(f.kind, f.project) for f in report.findings}
            self.assertNotIn(("missing_north_star", "workspace"), kinds)
            self.assertIsNone(report.north_star_path)
            self.assertEqual([r.project for r in report.repos], ["top-repo"])
            self.assertIn(("missing_status_file", "top-repo"), kinds)

    def test_arch_sync_configured_layout_matches_prior_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self._layout(ws)
            self._workflow(
                '[arch_sync]\nnorth_star_path = "hub/ARCHITECTURE-NORTH-STAR.md"\n'
                'project_dirs = ["projects"]\nextra_project_subdirs = ["projects/Clones"]\n'
            )
            report = check_architecture_sync(ws)
            self.assertEqual(
                sorted((r.location, r.project) for r in report.repos),
                [("projects", "top-repo"), ("projects/Clones", "clone-repo")],
            )
            kinds = {(f.kind, f.project) for f in report.findings}
            self.assertIn(("missing_north_star", "workspace"), kinds)
            ns = ws / "hub" / "ARCHITECTURE-NORTH-STAR.md"
            ns.write_text("# North Star\n- top-repo\n", encoding="utf-8")
            report = check_architecture_sync(ws)
            self.assertEqual(report.north_star_path, str(ns.resolve()))
            kinds = {(f.kind, f.project) for f in report.findings}
            self.assertIn(("unlisted_in_north_star", "clone-repo"), kinds)
            self.assertNotIn(("unlisted_in_north_star", "top-repo"), kinds)

    def test_arch_sync_north_star_path_expands_environment_variables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            self._layout(ws)
            ns = ws / "hub" / "NORTH-STAR.md"
            ns.write_text("# North Star\n- top-repo\n", encoding="utf-8")
            self._workflow('[arch_sync]\nnorth_star_path = "${WORKSPACE_ROOT}/hub/NORTH-STAR.md"\n')
            with mock.patch.dict(os.environ, {"WORKSPACE_ROOT": str(ws)}):
                report = check_architecture_sync(ws)
            self.assertEqual(report.north_star_path, str(ns))
            self.assertNotIn("missing_north_star", {f.kind for f in report.findings})

    def test_arch_sync_custom_status_filename_and_cli_wiring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            top, _ = self._layout(ws)
            (top / "STATE.md").write_text("---\nstate: active\nupdated: 2099-01-01\n---\n", encoding="utf-8")
            self._workflow('[arch_sync]\nstatus_filename = "STATE.md"\n')
            code, out, err = self._run_cli(["arch-check", str(ws), "--json"])
            payload = json.loads(out)
            self.assertEqual(payload["repo_count"], 1, err)
            self.assertEqual(payload["repos"][0]["state_or_milestone"], "active")
            self.assertEqual(code, 0, payload["findings"])
            self.assertIsNone(payload["north_star_path"])
            db, st = ws / "ocx.db", ws / "state.json"
            code, out, err = self._run_cli([
                "--db", str(db), "--state-out", str(st), "catchup", "--workspace-root", str(ws), "--json",
            ])
            self.assertEqual(code, 0, err)
            drift = json.loads(out)["drift_summary"]
            self.assertEqual((drift["repo_count"], drift["drift_count"]), (1, 0))


if __name__ == "__main__":
    unittest.main()
