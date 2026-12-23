"""Behavioral tests for v1.1 CLI wiring, hook parity fixes, and the S4 delta record."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from ocx.cli import main
from ocx.schema import SQLITE_DDL
from ocx.universal_hook import detect_harness_from_payload, handle_universal_hook
from ocx.universal_setup import setup_harnesses

REPO_ROOT = Path(__file__).resolve().parents[1]


def run_cli(argv, stdin_text=""):
    out, err = io.StringIO(), io.StringIO()
    stdin = io.StringIO(stdin_text)
    stdin.isatty = lambda: False  # type: ignore[method-assign]
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), patch("sys.stdin", stdin):
        try:
            code = main(argv)
        except SystemExit as exc:  # argparse errors
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


def init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "initial"],
        check=True,
    )


class DoctorWorkspaceCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        init_repo(self.repo)
        self.home = self.root / "home"
        self.home.mkdir()

    def lock(self, name, age):
        path = self.repo / ".git" / name
        path.write_text("lock")
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def doctor(self, *flags):
        with patch("ocx.doctor.shutil.which", return_value=None):  # age-only lock check
            return run_cli(["doctor", *flags, "--repo", str(self.repo), "--home-dir", str(self.home),
                            "--no-hook-repair", "--json"])

    def test_check_workspace_reports_stale_lock_without_deleting(self):
        lock = self.lock("index.lock", 900)
        code, out, _ = self.doctor("--check-workspace")
        report = json.loads(out)
        self.assertEqual(code, 1)
        self.assertTrue(report["dry_run"])
        self.assertTrue(lock.exists())
        self.assertEqual([a["status"] for a in report["actions"] if a["kind"] == "stale_index_lock"],
                         ["would_remove"])

    def test_fix_removes_stale_lock_and_keeps_fresh_lock(self):
        stale = self.lock("index.lock", 900)
        fresh = self.lock("fresh.lock", 1)
        # Only index.lock is audited; make the fresh case a second worktree lock.
        stale.unlink()
        wt = self.root / "wt"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "wt", str(wt)], check=True)
        fresh.unlink()
        stale = self.lock("index.lock", 900)
        admin = self.repo / ".git" / "worktrees" / "wt" / "index.lock"
        admin.write_text("lock")
        code, out, _ = self.doctor("--fix")
        report = json.loads(out)
        self.assertFalse(report["dry_run"])
        self.assertFalse(stale.exists())
        self.assertTrue(admin.exists())
        statuses = sorted(a["status"] for a in report["actions"] if a["kind"] == "stale_index_lock")
        self.assertEqual(statuses, ["removed", "skipped_fresh"])
        self.assertEqual(code, 1)  # a skipped fresh lock keeps the workspace unhealthy

    def test_fix_exits_zero_when_all_repaired(self):
        stale = self.lock("index.lock", 900)
        code, out, _ = self.doctor("--fix")
        self.assertEqual(code, 0)
        self.assertFalse(stale.exists())
        self.assertTrue(json.loads(out)["healthy"])


class LoopStartFailoverCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        init_repo(self.repo)
        self.goal = self.root / "goal.toml"
        self.goal.write_text(
            'goal_id = "g1"\n'
            'wave_branch = "wave/g1"\n'
            f'repo_root = "{self.repo}"\n'
            "\n[[tasks]]\n"
            'task_id = "t1"\n'
            'goal = "Do work"\n'
            'allowed_paths = ["src/a.py"]\n'
            'acceptance_cmd = "pytest"\n',
            encoding="utf-8",
        )
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"

    def start(self, *extra):
        return run_cli(["loop", "start", "--goal", str(self.goal), "--spend", "10", *extra,
                        "--dry-run", "--json", "--db", str(self.db), "--state-out", str(self.state)])

    def test_failover_and_watchdog_flags_reach_envelope(self):
        code, out, err = self.start("--failover", "codex,gemini", "--watchdog-sec", "90")
        self.assertEqual(code, 0, err + out)
        payload = json.loads(out)
        self.assertEqual(payload["failover_executors"], ["codex", "gemini"])
        self.assertEqual(payload["worker_watchdog_sec"], 90.0)

    def test_defaults_report_empty_failover(self):
        code, out, err = self.start()
        self.assertEqual(code, 0, err + out)
        payload = json.loads(out)
        self.assertEqual(payload["failover_executors"], [])
        self.assertEqual(payload["worker_watchdog_sec"], 0.0)

    def test_negative_watchdog_is_rejected(self):
        code, out, _ = self.start("--watchdog-sec", "-5")
        self.assertNotEqual(code, 0)
        self.assertNotIn('"validated": true', out)


def commit_file(cwd, rel, text, message="work"):
    work = Path(cwd)
    target = work / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    for args in (("add", rel), ("commit", "-q", "-m", message)):
        subprocess.run(
            ["git", "-C", str(work), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            check=True, capture_output=True,
        )


def make_worker_backend(script, *, cost=None, output=None):
    """Return a stand-in for SubprocessBackend; script(plan, task_id, call_index) does the worker's edits."""

    class Handle:
        def __init__(self, exit_code):
            self.exit_code = exit_code
            self.pid = None

    class FakeWorkerBackend:
        calls = []

        def __init__(self, *, popen=subprocess.Popen):
            self._popen = popen

        def launch(self, plan, *, task_id, wait=False):
            index = sum(1 for call in self.calls if call["task_id"] == task_id)
            self.calls.append({
                "task_id": task_id, "cwd": plan.cwd, "prompt": plan.prompt_text or "",
                "executor": plan.executor, "wait": wait, "argv": plan.argv,
            })
            script(plan, task_id, index)
            if output is not None:
                payload = "import sys; sys.stdout.write(%r)" % output
            elif cost is not None:
                payload = "import json; print(json.dumps({'total_cost_usd': %r, 'result': 'ok'}))" % cost
            else:
                # A fixture worker reports a genuine $0: a missing cost would be "unknown".
                payload = "import json; print(json.dumps({'total_cost_usd': 0.0, 'cost_status': 'zero_fixture'}))"
            self._popen([sys.executable, "-c", payload], cwd=plan.cwd, env=plan.env)
            return Handle(None)

    return FakeWorkerBackend


def make_report(task, round_num, verdict, *, reviewer="codex", blockers=(), notes=(), cost_usd=0.01):
    from ocx.critic import MeteredCriticReport

    # A metered report, as run_critic_review returns: the loop needs the critic's own cost.
    return MeteredCriticReport(
        project=task.project, task_id=task.task_id, round_num=round_num, reviewer=reviewer, model="gpt-test",
        base_sha="a" * 40, head_sha="b" * 40, verdict=verdict, blockers=tuple(blockers), notes=tuple(notes),
        summary=f"{verdict} in round {round_num}", duration_sec=0.1, created_at="2026-12-10T00:00:00+00:00",
        cost_usd=cost_usd, cost_status="reported",
    )


class ExecuteHarness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        init_repo(self.repo)
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.git("config", "commit.gpgsign", "false")
        self.goal = self.root / "goal.toml"
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        self.write_goal([self.task("t1", "src/a.py")])

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True,
        ).stdout.strip()

    @staticmethod
    def task(task_id, path, *, tier=1, depends_on=(), acceptance=None, executor="claude"):
        lines = [
            "[[tasks]]", f'task_id = "{task_id}"', f'goal = "Create {path}"', f"tier = {tier}",
            f'executor = "{executor}"', f'allowed_paths = ["{path}"]',
            f'acceptance_cmd = "{acceptance or "test -f " + path}"',
        ]
        if depends_on:
            lines.append("depends_on = [" + ", ".join(f'"{d}"' for d in depends_on) + "]")
        return "\n".join(lines) + "\n"

    def write_goal(self, tasks):
        self.goal.write_text(
            'goal_id = "test-exec"\n'
            'wave_branch = "wave/test-exec"\n'
            f'repo_root = "{self.repo}"\n\n' + "\n".join(tasks),
            encoding="utf-8",
        )

    def start(self, *extra):
        return run_cli(["loop", "start", "--goal", str(self.goal), "--spend", "5", *extra,
                        "--json", "--db", str(self.db), "--state-out", str(self.state)])

    def execute(self, backend, *, report_fn=None):
        import ocx.cli as cli_module

        patches = [
            patch.object(cli_module, "SubprocessBackend", backend),
            patch.object(cli_module, "ensure_claude_worktree_trusted"),
        ]
        spy = None
        if report_fn is not None:
            spy = patch.object(cli_module, "run_critic_review", side_effect=report_fn)
            patches.append(spy)
        with contextlib.ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in patches]
            code, out, err = self.start("--execute")
        return code, json.loads(out) if out.strip().startswith("{") else out, err, (mocks[-1] if report_fn else None)

    def task_state(self, task_id, project="repo"):
        from ocx.state_machine import TaskStateMachine

        with TaskStateMachine(self.db, self.state) as machine:
            return machine.get_task(project, task_id)

    def callbacks(self, **envelope_changes):
        from argparse import Namespace
        from dataclasses import replace as dc_replace

        import ocx.cli as cli_module
        from ocx.loop_engine import compute_hook_set_hash, load_goal_envelope_toml
        from ocx.state_machine import TaskStateMachine

        envelope = load_goal_envelope_toml(
            self.goal, spend_cap_usd=5.0, base_sha=self.git("rev-parse", "HEAD"),
            hook_set_hash=compute_hook_set_hash(()),
        )
        envelope = dc_replace(envelope, **envelope_changes)
        machine = TaskStateMachine(self.db, self.state)
        self.addCleanup(machine.close)
        args = Namespace(db=self.db, state_out=self.state, config_path=None)
        return machine, envelope, cli_module._build_loop_callbacks(machine, envelope, args)


class LoopStartExecuteCliTests(ExecuteHarness):
    def test_dry_run_and_execute_are_mutually_exclusive(self):
        code, out, _ = self.start("--dry-run", "--execute")
        self.assertNotEqual(code, 0)
        self.assertNotIn('"validated": true', out)
        self.assertFalse(self.db.exists())

    def test_execute_runs_worker_verify_and_merges_onto_wave_branch(self):
        import ocx.cli as cli_module

        main_branch = self.git("rev-parse", "--abbrev-ref", "HEAD")
        main_before = self.git("rev-parse", main_branch)
        backend = make_worker_backend(
            lambda plan, task_id, index: commit_file(plan.cwd, "src/a.py", "VALUE = 1\n"),
        )
        with patch.object(cli_module, "run_unattended_loop", wraps=cli_module.run_unattended_loop) as loop_spy:
            code, payload, err, _ = self.execute(backend)
        self.assertEqual(code, 0, err + str(payload))
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["merged_tasks"], ["t1"])
        self.assertEqual(payload["parked_tasks"], {})
        loop_spy.assert_called_once()
        callbacks = loop_spy.call_args.kwargs
        for name in ("worker_fn", "verify_fn", "critic_fn", "merge_fn", "hook_hash_fn"):
            self.assertTrue(callable(callbacks.get(name)), f"{name} must be wired and callable")
        self.assertEqual([call["task_id"] for call in backend.calls], ["t1"])
        self.assertEqual(self.git("show", "wave/test-exec:src/a.py"), "VALUE = 1")
        self.assertEqual(self.git("rev-parse", main_branch), main_before, "main must stay untouched")

    def test_execute_parks_task_when_worker_makes_no_commit(self):
        code, payload, err, _ = self.execute(make_worker_backend(lambda plan, task_id, index: None))
        # A parked-only run is never success: explicit status and a non-zero exit code.
        self.assertEqual(code, 1, err + str(payload))
        self.assertEqual(payload["status"], "completed_all_parked")
        self.assertEqual(payload["verified_merged_count"], 0)
        self.assertEqual(payload["parked_count"], 1)
        self.assertEqual(payload["merged_tasks"], [])
        self.assertRegex(
            payload["parked_tasks"]["t1"], r"same_error|no_progress|fix_rounds_cap:verification_failed",
        )
        self.assertEqual(self.git("branch", "--list", "wave/test-exec"), "")


class LoopExecuteTier2CriticTests(ExecuteHarness):
    def setUp(self):
        super().setUp()
        self.write_goal([self.task("t1", "src/a.py", tier=2)])

    def test_changes_requested_feeds_back_then_approves_and_persists_reviews(self):
        from ocx.critic import resolve_critic_target
        from ocx.loop_engine import executor_vendor_family
        from ocx.schema import CriticFinding
        from ocx.state_machine import TaskStateMachine

        seen = []

        def fake_review(task, **kwargs):
            seen.append((task.executor, kwargs))
            reviewer, _ = resolve_critic_target(task.executor)
            if kwargs["round_num"] == 1:
                blocker = CriticFinding(
                    severity="blocker", category="correctness", file_path="src/a.py", line_number=1,
                    title="Wrong constant", detail="VALUE must be 2 for the acceptance rule",
                )
                return make_report(task, 1, "changes_requested", reviewer=reviewer, blockers=[blocker])
            return make_report(task, kwargs["round_num"], "approve", reviewer=reviewer)

        backend = make_worker_backend(
            lambda plan, task_id, index: commit_file(plan.cwd, "src/a.py", f"VALUE = {index + 1}\n", f"round {index}"),
        )
        code, payload, err, _ = self.execute(backend, report_fn=fake_review)
        self.assertEqual(code, 0, err + str(payload))
        self.assertEqual(payload["merged_tasks"], ["t1"], payload)
        self.assertEqual(len(backend.calls), 2)
        self.assertNotIn("Feedback for round", backend.calls[0]["prompt"])
        self.assertIn("Wrong constant", backend.calls[1]["prompt"])
        self.assertIn("VALUE must be 2", backend.calls[1]["prompt"])
        # Opposite vendor: the critic is asked for opposite-vendor enforcement against the actual worker.
        for worker_executor, kwargs in seen:
            self.assertEqual(worker_executor, "claude")
            self.assertTrue(kwargs["enforce_opposite_vendor"])
            # Unattended reviews never launch a second (fallback) critic process.
            self.assertFalse(kwargs["allow_model_fallback"])
        reviewer, _ = resolve_critic_target("claude")
        self.assertNotEqual(executor_vendor_family(reviewer), executor_vendor_family("claude"))
        with TaskStateMachine(self.db, self.state) as machine:
            rows = machine.connection.execute(
                "SELECT round_num, verdict, reviewer FROM critic_reviews WHERE task_id = 't1' ORDER BY round_num",
            ).fetchall()
        self.assertEqual([(r[0], r[1]) for r in rows], [(1, "changes_requested"), (2, "approve")])
        self.assertEqual({r[2] for r in rows}, {reviewer})
        self.assertGreater(payload["spent_usd"], 0, "worker and critic cost must be reported")

    def test_ask_finding_parks_task_in_needs_you_without_merging(self):
        from ocx.schema import CriticFinding

        def fake_review(task, **kwargs):
            ask = CriticFinding(
                severity="blocker", category="design", file_path=None, line_number=None,
                title="Which storage?", detail="Spec is ambiguous", action="ask",
            )
            return make_report(task, kwargs["round_num"], "changes_requested", blockers=[ask])

        backend = make_worker_backend(
            lambda plan, task_id, index: commit_file(plan.cwd, "src/a.py", "VALUE = 1\n"),
        )
        code, payload, err, _ = self.execute(backend, report_fn=fake_review)
        self.assertEqual(code, 1, err + str(payload))
        self.assertEqual(payload["status"], "completed_all_parked")
        self.assertEqual(payload["merged_tasks"], [])
        self.assertEqual(payload["parked_tasks"]["t1"], "critic_ask_human")
        self.assertEqual(self.task_state("t1").state, "needs_you")
        self.assertEqual(len(backend.calls), 1)
        self.assertEqual(self.git("branch", "--list", "wave/test-exec"), "")

    def test_stored_tier1_row_cannot_skip_tier2_review(self):
        backend = make_worker_backend(
            lambda plan, task_id, index: commit_file(plan.cwd, "src/a.py", "VALUE = 1\n"),
        )
        self.write_goal([self.task("t1", "src/a.py", tier=1)])
        machine, envelope, callbacks = self.callbacks()
        import ocx.cli as cli_module

        with patch.object(cli_module, "SubprocessBackend", backend), \
                patch.object(cli_module, "ensure_claude_worktree_trusted"):
            first = callbacks["worker_fn"](envelope.tasks[0], 1, None)
            self.assertEqual(first["exit_code"], 0)
            from dataclasses import replace as dc_replace

            tier2 = dc_replace(envelope.tasks[0], tier=2)
            second = callbacks["worker_fn"](tier2, 2, None)
        self.assertEqual(second["exit_code"], 1)
        self.assertIn("contract_mismatch", second["stderr"])
        self.assertIn("tier 1 != 2", second["stderr"])
        self.assertEqual(self.task_state("t1").state, "needs_you")
        self.assertEqual(len(backend.calls), 1, "a mismatched row must never launch a worker")


class LoopExecuteWaveAndSpendTests(ExecuteHarness):
    def test_dependent_task_worktree_inherits_wave_branch_commits(self):
        self.write_goal([
            self.task("t1", "src/a.py"),
            self.task("t2", "src/b.py", depends_on=["t1"], acceptance="test -f src/a.py && test -f src/b.py"),
        ])
        saw_prerequisite = {}

        def script(plan, task_id, index):
            saw_prerequisite[task_id] = (Path(plan.cwd) / "src" / "a.py").exists()
            commit_file(plan.cwd, "src/a.py" if task_id == "t1" else "src/b.py", f"{task_id}\n")

        code, payload, err, _ = self.execute(make_worker_backend(script))
        self.assertEqual(code, 0, err + str(payload))
        self.assertEqual(payload["merged_tasks"], ["t1", "t2"], payload)
        self.assertEqual(saw_prerequisite, {"t1": False, "t2": True})
        tip_files = self.git("ls-tree", "-r", "--name-only", "wave/test-exec").splitlines()
        self.assertIn("src/a.py", tip_files)
        self.assertIn("src/b.py", tip_files)

    def test_worker_cost_reaches_loop_and_trips_spend_cap(self):
        self.write_goal([
            self.task("t1", "src/a.py"), self.task("t2", "src/b.py"), self.task("t3", "src/c.py"),
        ])
        paths = {"t1": "src/a.py", "t2": "src/b.py", "t3": "src/c.py"}
        backend = make_worker_backend(
            lambda plan, task_id, index: commit_file(plan.cwd, paths[task_id], "x\n"), cost=3.0,
        )
        code, payload, err, _ = self.execute(backend)
        self.assertEqual(code, 1, err + str(payload))
        self.assertEqual(payload["status"], "stopped_spend_cap")
        # t2's own cost crosses the cap, so the pre-merge guard halts the loop before t2 merges.
        self.assertEqual(payload["merged_tasks"], ["t1"])
        self.assertEqual(payload["spent_usd"], 6.0)
        self.assertEqual([c["task_id"] for c in backend.calls], ["t1", "t2"])


class LoopExecuteReuseTests(ExecuteHarness):
    def run_worker(self, callbacks, spec, round_num=1):
        import ocx.cli as cli_module

        backend = make_worker_backend(
            lambda plan, task_id, index: commit_file(
                plan.cwd, spec.allowed_paths[0], f"{task_id} round {round_num}\n", f"{task_id} r{round_num}",
            ),
        )
        with patch.object(cli_module, "SubprocessBackend", backend), \
                patch.object(cli_module, "ensure_claude_worktree_trusted"):
            return callbacks["worker_fn"](spec, round_num, None), backend

    def test_unrelated_descendant_base_is_rejected_on_reuse(self):
        machine, envelope, callbacks = self.callbacks()
        spec = envelope.tasks[0]
        first, _ = self.run_worker(callbacks, spec)
        self.assertEqual(first["exit_code"], 0)
        # A later, unrelated commit descends from the envelope base but is not the wave tip.
        self.git("commit", "-q", "--allow-empty", "-m", "unrelated")
        descendant = self.git("rev-parse", "HEAD")
        machine.update_task_contract("repo", "t1", base_ref=descendant, base_sha=descendant, source="test")
        second, backend = self.run_worker(callbacks, spec, round_num=2)
        self.assertEqual(second["exit_code"], 1)
        self.assertIn("contract_mismatch", second["stderr"])
        self.assertIn("base_sha", second["stderr"])
        self.assertEqual(len(backend.calls), 0)
        self.assertEqual(self.task_state("t1").state, "needs_you")

    def test_reused_dependent_task_synced_to_wave_tip_passes_scope_boundary(self):
        self.write_goal([
            self.task("t1", "src/a.py"),
            self.task("t2", "src/b.py", depends_on=["t1"], acceptance="test -f src/a.py && test -f src/b.py"),
        ])
        machine, envelope, callbacks = self.callbacks()
        t1, t2 = envelope.tasks
        # t2 is cut before t1 reaches the wave branch, so its row keeps the envelope base.
        first, _ = self.run_worker(callbacks, t2)
        self.assertEqual(first["exit_code"], 0)
        self.assertEqual(self.task_state("t2").base_sha, envelope.base_sha)
        done, _ = self.run_worker(callbacks, t1)
        self.assertEqual(done["exit_code"], 0)
        self.assertTrue(callbacks["verify_fn"](t1)["passed"])
        merged, detail = callbacks["merge_fn"](t1, envelope.wave_branch)
        self.assertTrue(merged, detail)
        wave_tip = self.git("rev-parse", envelope.wave_branch)
        # Reuse t2: the wave tip is merged into its worktree and its base moves to that tip.
        again, _ = self.run_worker(callbacks, t2, round_num=2)
        self.assertEqual(again["exit_code"], 0)
        row = self.task_state("t2")
        self.assertEqual((row.base_sha, row.base_ref), (wave_tip, wave_tip))
        self.assertTrue((Path(row.worktree) / "src" / "a.py").exists())
        result = callbacks["verify_fn"](t2)
        scope = [c for c in result["checks"] if c["name"] == "scope_boundary"]
        self.assertTrue(scope and scope[0]["passed"], result)
        self.assertTrue(result["passed"], result)

    def test_earlier_wave_base_resumes_and_syncs_but_unrelated_base_is_rejected(self):
        self.write_goal([
            self.task("t1", "src/a.py"),
            self.task("t2", "src/b.py", depends_on=["t1"], acceptance="test -f src/a.py && test -f src/b.py && test -f src/c.py"),
            self.task("t3", "src/c.py"),
        ])
        machine, envelope, callbacks = self.callbacks()
        t1, t2, t3 = envelope.tasks
        self.run_worker(callbacks, t1)
        self.assertTrue(callbacks["verify_fn"](t1)["passed"])
        self.assertTrue(callbacks["merge_fn"](t1, envelope.wave_branch)[0])
        w1 = self.git("rev-parse", envelope.wave_branch)
        # t2 is cut from W1, then parked.
        self.run_worker(callbacks, t2)
        self.assertEqual(self.task_state("t2").base_sha, w1)
        self.run_worker(callbacks, t3)
        self.assertTrue(callbacks["verify_fn"](t3)["passed"])
        self.assertTrue(callbacks["merge_fn"](t3, envelope.wave_branch)[0])
        w2 = self.git("rev-parse", envelope.wave_branch)
        self.assertNotEqual(w1, w2)
        # (1) W1 is an earlier trusted wave commit: t2 resumes and advances to W2.
        resumed, backend = self.run_worker(callbacks, t2, round_num=2)
        self.assertEqual(resumed["exit_code"], 0, resumed["stderr"])
        self.assertEqual(len(backend.calls), 1)
        row = self.task_state("t2")
        self.assertEqual((row.base_sha, row.base_ref), (w2, w2))
        self.assertTrue((Path(row.worktree) / "src" / "c.py").exists())
        self.assertTrue(callbacks["verify_fn"](t2)["passed"])
        # (2) A commit off the envelope base that is not on the wave lineage is still refused.
        self.git("commit", "-q", "--allow-empty", "-m", "unrelated")
        unrelated = self.git("rev-parse", "HEAD")
        machine.update_task_contract("repo", "t2", base_ref=unrelated, base_sha=unrelated, source="test")
        refused, backend = self.run_worker(callbacks, t2, round_num=3)
        self.assertEqual(refused["exit_code"], 1)
        self.assertIn("contract_mismatch", refused["stderr"])
        self.assertEqual(len(backend.calls), 0)

    def test_stale_base_would_flag_prerequisite_files_without_the_update(self):
        # Guards the premise of the test above: against the old base, a.py is outside t2's allowed_paths.
        self.write_goal([
            self.task("t1", "src/a.py"),
            self.task("t2", "src/b.py", depends_on=["t1"], acceptance="test -f src/b.py"),
        ])
        machine, envelope, callbacks = self.callbacks()
        t1, t2 = envelope.tasks
        self.run_worker(callbacks, t2)
        self.run_worker(callbacks, t1)
        callbacks["verify_fn"](t1)
        callbacks["merge_fn"](t1, envelope.wave_branch)
        row = self.task_state("t2")
        subprocess.run(
            ["git", "-C", row.worktree, "-c", "user.name=T", "-c", "user.email=t@example.invalid",
             "merge", "--no-edit", envelope.wave_branch], check=True, capture_output=True,
        )
        result = callbacks["verify_fn"](t2)
        scope = [c for c in result["checks"] if c["name"] == "scope_boundary"]
        self.assertTrue(scope and not scope[0]["passed"], result)


class LoopExecuteStructuredSpendTests(ExecuteHarness):
    def test_codex_jsonl_usage_trips_spend_cap(self):
        self.write_goal([
            self.task("t1", "src/a.py", executor="codex"),
            self.task("t2", "src/b.py", executor="codex"),
            self.task("t3", "src/c.py", executor="codex"),
        ])
        paths = {"t1": "src/a.py", "t2": "src/b.py", "t3": "src/c.py"}
        event = {"type": "turn.completed", "usage": {
            "input_tokens": 1000000, "cached_input_tokens": 0, "output_tokens": 300000,
        }}
        backend = make_worker_backend(
            lambda plan, task_id, index: commit_file(plan.cwd, paths[task_id], "x\n"),
            output=json.dumps(event) + "\n",
        )
        code, payload, err, _ = self.execute(backend)
        self.assertEqual(code, 1, err + str(payload))
        self.assertEqual(payload["status"], "stopped_spend_cap")
        # Each worker costs 1M * $2/M + 300k * $8/M = $4.40, so t2 pushes the total past the $5 cap.
        self.assertAlmostEqual(payload["spent_usd"], 8.8, places=4)
        self.assertEqual([c["task_id"] for c in backend.calls], ["t1", "t2"])


class LoopExecuteHelperTests(unittest.TestCase):
    def test_structured_output_flags_are_requested(self):
        from ocx.cli import _headless_loop_argv

        codex = _headless_loop_argv(self.plan(["codex", "--model", "m", "do it"]), Path("/tmp/x"))
        self.assertEqual(codex[:3], ("codex", "exec", "--json"))
        for exe in ("gemini", "agy"):
            argv = _headless_loop_argv(self.plan([exe, "--prompt-interactive=do it"]), Path("/tmp/x"))
            self.assertEqual(argv[1:3], ("--output-format", "json"), argv)
        again = _headless_loop_argv(self.plan(["codex", "exec", "--json", "do it"]), Path("/tmp/x"))
        self.assertEqual(again.count("--json"), 1)

    def test_codex_jsonl_usage_drives_cost(self):
        from ocx.cli import _estimate_worker_cost_usd

        jsonl = "\n".join(json.dumps(event) for event in (
            {"type": "thread.started", "thread_id": "t"},
            {"type": "turn.completed", "usage": {"input_tokens": 600000, "cached_input_tokens": 300000, "output_tokens": 50000}},
            {"type": "turn.completed", "usage": {"input_tokens": 400000, "cached_input_tokens": 100000, "output_tokens": 50000}},
        ))
        # input 1,000,000 of which 400,000 cached; output 100,000. gpt rates: $2 in, $8 out per 1M.
        # (600,000 + 0.1 * 400,000) * 2 / 1e6 + 100,000 * 8 / 1e6 = 1.28 + 0.8
        self.assertAlmostEqual(_estimate_worker_cost_usd(jsonl, model="gpt-5-codex", prompt_text="p"), 2.08, places=6)

    def test_gemini_and_agy_json_stats_drive_cost(self):
        from ocx.cli import _estimate_worker_cost_usd

        doc = json.dumps({"response": "done", "stats": {"models": {"gemini-2.5-pro": {"tokens": {
            "prompt": 1000000, "cached": 200000, "candidates": 100000, "thoughts": 50000, "total": 1150000,
        }}}}})
        # (800,000 + 0.1 * 200,000) * 1.25 / 1e6 + 150,000 * 5 / 1e6 = 1.025 + 0.75
        self.assertAlmostEqual(_estimate_worker_cost_usd(doc, model="agy-model", prompt_text="p"), 1.775, places=6)
        meta = json.dumps({"usageMetadata": {"promptTokenCount": 1000000, "candidatesTokenCount": 100000}})
        self.assertAlmostEqual(_estimate_worker_cost_usd(meta, model="gemini-2.5-pro", prompt_text="p"), 1.75, places=6)

    def test_claude_json_cost_and_usage(self):
        from ocx.cli import _estimate_worker_cost_usd

        self.assertEqual(_estimate_worker_cost_usd('{"total_cost_usd": 0.42, "usage": {"input_tokens": 9}}', model="m", prompt_text="p"), 0.42)
        usage_only = '{"usage": {"input_tokens": 1000000, "output_tokens": 100000}}'
        self.assertAlmostEqual(_estimate_worker_cost_usd(usage_only, model="sonnet", prompt_text="p"), 4.5, places=6)

    def test_no_size_guess_without_structured_usage(self):
        from ocx.cli import _worker_cost_report

        # All-zero or empty usage and plain text are not measurements: the cost is unknown.
        structured = '{"type":"turn.completed","usage":{"input_tokens":0,"output_tokens":0}}'
        self.assertEqual(_worker_cost_report(structured, model="gpt", prompt_text="x" * 40000), (None, "unknown"))
        self.assertEqual(_worker_cost_report("plain", model="gpt", prompt_text="x" * 40000), (None, "unknown"))

    def plan(self, argv):
        from ocx.schema import LaunchPlan

        return LaunchPlan(executor="claude", model="m", argv=tuple(argv), env={}, cwd="/tmp/x")

    def test_headless_argv_is_non_interactive_for_every_harness(self):
        from ocx.cli import _headless_loop_argv

        claude = _headless_loop_argv(self.plan(["claude", "--model", "m", "--effort", "high", "do it"]), Path("/tmp/x"))
        self.assertIn("-p", claude)
        self.assertIn("--permission-mode", claude)
        self.assertEqual(claude[claude.index("--output-format") + 1], "json")
        codex = _headless_loop_argv(self.plan(["codex", "--model", "m", "do it"]), Path("/tmp/x"))
        self.assertEqual(codex[:2], ("codex", "exec"))
        for exe in ("gemini", "agy"):
            argv = _headless_loop_argv(
                self.plan([exe, "--approval-mode", "yolo", "--prompt-interactive=do it"]), Path("/tmp/x"),
            )
            self.assertEqual(argv[0], exe)
            self.assertFalse([t for t in argv if "prompt-interactive" in t or t in ("-i",)], argv)
            self.assertIn("--prompt=do it", argv)

    def test_cost_is_parsed_from_json_then_tokens_never_size(self):
        from ocx.cli import _estimate_worker_cost_usd

        self.assertEqual(
            _estimate_worker_cost_usd('{"total_cost_usd": 1.25, "result": "x"}', model="m", prompt_text="p"), 1.25,
        )
        self.assertEqual(
            _estimate_worker_cost_usd('noise\n{"type":"x","cost_usd": 0.5}\n', model="m", prompt_text="p"), 0.5,
        )
        by_tokens = _estimate_worker_cost_usd(
            '{"usage": {"input_tokens": 1000000, "output_tokens": 0}}', model="sonnet", prompt_text="p",
        )
        self.assertAlmostEqual(by_tokens, 3.0)
        self.assertIsNone(_estimate_worker_cost_usd("plain text output", model="sonnet", prompt_text="x" * 4000))


class LoopExecuteSupervisionTests(ExecuteHarness):
    """Workers are polled in bounded steps and stopped by watchdog, wall clock, or the stop flag."""

    def run_sleeper(self, **envelope_changes):
        from dataclasses import replace as dc_replace

        import ocx.cli as cli_module
        from ocx.adapters import get_adapter as real_get_adapter

        class SleepAdapter:
            def __init__(self, real):
                self.real, self.kind, self.default_model = real, real.kind, real.default_model

            def build_launch_plan(self, contract, **kwargs):
                plan = self.real.build_launch_plan(contract, **kwargs)
                return dc_replace(plan, argv=(sys.executable, "-c", "import time; time.sleep(120)"))

        machine, envelope, callbacks = self.callbacks(**envelope_changes)
        self.machine, self.envelope = machine, envelope
        with patch.object(cli_module, "get_adapter", side_effect=lambda ex, **kw: SleepAdapter(real_get_adapter(ex, **kw))), \
                patch.object(cli_module, "ensure_claude_worktree_trusted"):
            started = time.monotonic()
            result = callbacks["worker_fn"](envelope.tasks[0], 1, None)
        return result, time.monotonic() - started

    def assertDead(self, pid):
        from ocx.process_utils import process_group_alive

        self.assertIsNotNone(pid)
        for _ in range(20):
            if not process_group_alive(pid):
                return
            time.sleep(0.1)
        self.fail(f"worker process group {pid} is still alive")

    def test_watchdog_terminates_silent_worker(self):
        result, elapsed = self.run_sleeper(worker_watchdog_sec=1.0)
        self.assertEqual(result["exit_code"], 124)
        self.assertTrue(result["stalled"])
        self.assertIn("watchdog_timeout", result["stderr"])
        self.assertLess(elapsed, 30)
        self.assertDead(result["pid"])

    def test_wall_clock_limit_terminates_worker(self):
        result, elapsed = self.run_sleeper(wall_clock_sec=1.0)
        self.assertEqual(result["exit_code"], 124)
        self.assertIn("wall_clock_cap", result["stderr"])
        self.assertLess(elapsed, 30)
        self.assertDead(result["pid"])

    def test_keyboard_interrupt_terminates_detached_process_group(self):
        import ocx.cli as cli_module
        from ocx.process_utils import terminate_process_group as real_terminate

        terminated = []

        def spy(proc, *args, **kwargs):
            terminated.append(proc.pid)
            return real_terminate(proc, *args, **kwargs)

        real_sleep, interrupts = time.sleep, []

        launched = []
        real_launch = cli_module.SubprocessBackend.launch

        def recording_launch(backend, *args, **kwargs):
            handle = real_launch(backend, *args, **kwargs)
            launched.append(handle.pid)
            return handle

        def interrupting_sleep(seconds):
            # cli_module.time is the global module: only the supervision poll of a live worker may interrupt.
            if launched and not interrupts and seconds == cli_module._LOOP_POLL_SEC:
                interrupts.append(True)
                raise KeyboardInterrupt
            real_sleep(seconds)

        with patch.object(cli_module, "terminate_process_group", side_effect=spy), \
                patch.object(cli_module.SubprocessBackend, "launch", recording_launch), \
                patch.object(cli_module.time, "sleep", side_effect=interrupting_sleep):
            # Setup sleeps before the worker exists (a timed subprocess wait under load) must pass through.
            time.sleep(0.0005)
            time.sleep(cli_module._LOOP_POLL_SEC)
            with self.assertRaises(KeyboardInterrupt):
                self.run_sleeper()
        self.assertEqual(terminated, launched)
        self.assertEqual(len(terminated), 1)
        self.assertDead(terminated[0])

    def test_stop_request_terminates_worker(self):
        from ocx.loop_engine import create_loop_run, stop_loop_run
        from dataclasses import replace as dc_replace
        from ocx.loop_engine import compute_hook_set_hash, load_goal_envelope_toml
        from ocx.state_machine import TaskStateMachine

        envelope = load_goal_envelope_toml(
            self.goal, spend_cap_usd=5.0, base_sha=self.git("rev-parse", "HEAD"),
            hook_set_hash=compute_hook_set_hash(()),
        )
        with TaskStateMachine(self.db, self.state) as seed:
            run_id = create_loop_run(seed.connection, envelope)
            stop_loop_run(seed.connection, run_id, "operator requested stop")
        result, elapsed = self.run_sleeper()
        self.assertEqual(result["exit_code"], 130)
        self.assertIn("loop_stop_requested", result["stderr"])
        self.assertLess(elapsed, 30)
        self.assertDead(result["pid"])


class CodexExecCommandTests(unittest.TestCase):
    def test_exec_command_detected_as_codex(self):
        payload = {"tool_name": "exec_command", "tool_input": {"cmd": "git status"}}
        self.assertEqual(detect_harness_from_payload(payload), "codex")

    def test_exec_command_cat_of_large_file_is_blocked_unmocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            database = root / "ocx.db"
            with contextlib.closing(sqlite3.connect(database)) as connection:
                connection.executescript(SQLITE_DDL)
            big_file = root / "large_file.py"
            big_file.write_text("".join(f"x_{i} = {i}\n" for i in range(450)))
            payload = {"tool_name": "exec_command", "tool_input": {"cmd": f"cat {big_file}"}}
            harness, result = handle_universal_hook(
                "pre-tool", payload, cwd=root, env={}, db_path=database)
            self.assertEqual(harness, "codex")
            self.assertEqual(result["decision"], "block")
            self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
            small_file = root / "small.py"
            small_file.write_text("x = 1\n")
            allowed_payload = {"tool_name": "exec_command", "tool_input": {"cmd": f"cat {small_file}"}}
            _, allowed = handle_universal_hook(
                "pre-tool", allowed_payload, cwd=root, env={}, db_path=database)
            self.assertNotEqual(allowed.get("decision"), "block")

    def test_unified_codex_matcher_includes_exec_command(self):
        for unified in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                dry = setup_harnesses(home_dir=home, harnesses=["codex"], with_mcp=False,
                                      unified=unified, apply=False)
                self.assertTrue(dry["dry_run"])
                self.assertFalse((home / ".codex/hooks.json").exists())
                setup_harnesses(home_dir=home, harnesses=["codex"], with_mcp=False,
                                unified=unified, apply=True)
                hooks = json.loads((home / ".codex/hooks.json").read_text())["hooks"]
            matcher = hooks["PreToolUse"][0]["matcher"].split("|")
            self.assertIn("exec_command", matcher, f"unified={unified}")
            self.assertIn("shell", matcher)


class AgyPreToolAllowTests(unittest.TestCase):
    PAYLOAD = json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "echo ok"}}})

    def test_pre_tool_allow_prints_decision_allow(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["hook", "--event", "pre-tool", "--db", str(Path(tmp) / "x.db")], self.PAYLOAD)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"decision": "allow"})

    def test_pre_tool_internal_error_fails_open_with_allow(self):
        with patch("ocx.universal_hook.handle_universal_hook", side_effect=RuntimeError("boom")):
            code, out, _ = run_cli(["hook", "--event", "pre-tool"], self.PAYLOAD)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"decision": "allow"})

    def test_stop_on_idle_agy_still_prints_empty_object(self):
        payload = json.dumps({"conversationId": "c1", "fullyIdle": True})
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["hook", "--event", "stop", "--db", str(Path(tmp) / "x.db")], payload)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {})


class S4DeltaRecordTests(unittest.TestCase):
    def test_s4_delta_json_is_valid_and_consistent(self):
        data = json.loads((REPO_ROOT / "docs/benchmarks/s4-delta-2026-12-09.json").read_text(encoding="utf-8"))
        s0, s4 = data["s0_totals"], data["s4_totals"]
        self.assertEqual(data["baseline_ref"], "docs/benchmarks/s0-baseline.json")
        self.assertEqual(s0["total_tasks"], 63)
        self.assertEqual(s4["total_tasks"], 118)
        self.assertEqual(sum(s4["by_state"].values()), s4["total_tasks"])
        self.assertEqual(sum(s4["by_executor"].values()), s4["total_tasks"])
        self.assertEqual(sum(s4["review_rounds_distribution"].values()), s4["total_tasks"])
        self.assertEqual(data["deltas"]["total_tasks_added"], s4["total_tasks"] - s0["total_tasks"])
        self.assertAlmostEqual(
            data["deltas"]["r3_plus_pct_overall_pp"], s4["r3_plus_pct"] - s0["r3_plus_pct"], places=2)
        self.assertAlmostEqual(
            data["deltas"]["non_claude_pct_overall_pp"], s4["non_claude_pct"] - s0["non_claude_pct"], places=2)


if __name__ == "__main__":
    unittest.main()
