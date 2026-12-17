"""Real-git, two-sided tests for the shared fail-closed admission gate.

Every case drives real git repositories, the real SQLite store, and the real admission
glue. Only the AI critic itself is replaced by a deterministic fake verdict.
"""

from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ocx import cli
from ocx.adapters import build_worker_env
from ocx.admission import admit_candidate, allowed_waiver_tiers, contract_fingerprint_for_task
from ocx.config import load_config, resolve_project_review_spec
from ocx.dag import MergeQueueError, run_wave_merge_queue
from ocx.hooks import classify_claude_hook, process_hook_stdin
from ocx.schema import CriticFinding, CriticReport, TaskContract
from ocx.state_machine import TaskStateMachine, is_task_accepted_for_head


def _git(repo: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=check,
    ).stdout.strip()


def _git_ok(repo: Path, *args: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True).returncode == 0


def _init_repo(parent: Path, name: str = "demo") -> Path:
    repo = parent / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "t@example.com")
    (repo / "core.py").write_text("BASE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def fake_critic(verdict: str, *, during=None):
    """A deterministic critic that echoes the identity the gate bound before it started."""

    def _review(task, **kw):
        if during is not None:
            during()
        blockers = (
            (CriticFinding("blocker", "Bug", "Detail", "a.py", 1, None),)
            if verdict == "changes_requested" else ()
        )
        return CriticReport(
            task.project, task.task_id, kw["round_num"], "codex", "fixture-model",
            kw["base_sha"], kw["head_sha"], verdict, blockers, (), f"fixture {verdict}", 0.1,
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            attempt_id=kw.get("attempt_id"), contract_fingerprint=kw.get("contract_fingerprint"),
        )

    return _review


class _GateCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _init_repo(self.root)
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        self.config = self.root / "config.json"
        self.diag = self.root / "diag.jsonl"
        env = patch.dict(os.environ, {
            "OCX_CONFIG_PATH": str(self.config), "OCX_DIAGNOSTICS_PATH": str(self.diag),
            "OCX_DISABLE_PLANNER_NOTIFY": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        for name in ("HERDR_PANE_ID", "HERDR_SESSION", "OCX_PLANNER_PANE", "OCX_PLANNER_SESSION", "OCX_ATTEMPT_ID"):
            if name in os.environ:
                scrub = patch.dict(os.environ)
                scrub.start()
                self.addCleanup(scrub.stop)
                os.environ.pop(name, None)
        telemetry = patch.object(cli, "_auto_sync_tokens", return_value=None)
        telemetry.start()
        self.addCleanup(telemetry.stop)

    # ---- CLI helpers

    def cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", str(self.db), "--state-out", str(self.state), *argv])
        return code, out.getvalue(), err.getvalue()

    def cut(self, task_id: str, *, tier: int = 2, acceptance: str = "true", start: bool = True) -> Path:
        code, out, err = self.cli(
            "cut", task_id, "--repo", str(self.repo), "--tier", str(tier), "--goal", task_id,
            "--acceptance", acceptance, "--json",
        )
        self.assertEqual(code, 0, err)
        if start:
            self.assertEqual(self.cli("event", task_id, "running")[0], 0)
        return Path(json.loads(out)["task"]["worktree"])

    def commit(self, wt: Path, name: str, text: str = "X = 1\n") -> str:
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text(text, encoding="utf-8")
        _git(wt, "add", name)
        _git(wt, "commit", "-q", "-m", f"change {name}")
        return _git(wt, "rev-parse", "HEAD")

    def verify(self, task_id: str, *flags: str) -> tuple[int, dict, str]:
        code, out, err = self.cli("verify", task_id, "--json", *flags)
        return code, (json.loads(out) if out.strip() else {}), err

    def review(self, task_id: str, verdict: str, *extra: str, during=None) -> tuple[int, dict, str]:
        with patch.object(cli, "run_critic_review", side_effect=fake_critic(verdict, during=during)):
            code, out, err = self.cli("review", task_id, "--json", *extra)
        return code, (json.loads(out) if out.strip() else {}), err

    def queue(self, wave: str, *tasks: str, extra: tuple[str, ...] = ()) -> tuple[int, str, str]:
        return self.cli("queue", wave, "--repo", str(self.repo), "--tasks", ",".join(tasks), "--json", *extra)

    # ---- store helpers

    def project(self) -> str:
        return self.repo.name

    def machine(self) -> TaskStateMachine:
        return TaskStateMachine(self.db, self.state)

    def task(self, task_id: str):
        with self.machine() as machine:
            return machine.get_task(self.project(), task_id)

    def admit(self, task_id: str, sha: str | None = None, *, task=None, fingerprint: str | None = None,
              tiers=None, now=None):
        cfg = load_config(self.config)
        with self.machine() as machine:
            row = task if task is not None else machine.get_task(self.project(), task_id)
            candidate = sha if sha is not None else _git(self.repo, "rev-parse", row.branch)
            return admit_candidate(
                machine.connection, row, candidate, repo_root=self.repo,
                contract_fingerprint=fingerprint or contract_fingerprint_for_task(row, cfg),
                allow_human_waiver_tiers=tiers if tiers is not None else allowed_waiver_tiers(cfg, row.project),
                now=now,
            )

    def live_rows(self, table: str, task_id: str) -> list[dict]:
        with self.machine() as machine:
            cursor = machine.connection.execute(
                f"SELECT * FROM {table} WHERE project = ? AND task_id = ? AND COALESCE(superseded, 0) = 0",
                (self.project(), task_id),
            )
            names = [c[0] for c in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]

    def all_rows(self, table: str, task_id: str) -> list[dict]:
        with self.machine() as machine:
            cursor = machine.connection.execute(
                f"SELECT * FROM {table} WHERE project = ? AND task_id = ?", (self.project(), task_id),
            )
            names = [c[0] for c in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]

    def ref(self, name: str) -> str | None:
        out = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"],
            capture_output=True, text=True,
        )
        return out.stdout.strip() or None

    def ready_tier2(self, task_id: str, name: str = "a.py") -> tuple[Path, str]:
        wt = self.cut(task_id)
        head = self.commit(wt, name)
        code, _, err = self.verify(task_id)
        self.assertEqual(code, 0, err)
        code, payload, err = self.review(task_id, "approve")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["task"]["state"], "ready_to_merge")
        return wt, head


class OrdinaryPassTests(_GateCase):
    def test_strict_stage1_and_stage2_enter_wave_exactly_once(self) -> None:
        main_before = _git(self.repo, "rev-parse", "main")
        wt = self.cut("t1")
        head = self.commit(wt, "a.py")
        code, verified, err = self.verify("t1")
        self.assertEqual(code, 0, err)
        self.assertTrue(verified["report"]["strict_checks"])
        code, reviewed, err = self.review("t1", "approve")
        self.assertEqual(code, 0, err)
        self.assertEqual(reviewed["verdict"], "approve")
        self.assertTrue(reviewed["admission"]["admitted"], reviewed["admission"])
        self.assertEqual(reviewed["admission"]["candidate_sha"], head)

        code, out, err = self.queue("wave/w1", "t1")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["merged_tasks"], ["t1"])
        self.assertTrue(_git_ok(self.repo, "merge-base", "--is-ancestor", head, "wave/w1"))
        self.assertEqual(_git(self.repo, "rev-parse", "main"), main_before)
        wave_tip = self.ref("wave/w1")

        # A second queue run finds it already integrated: no second merge commit.
        code, out, err = self.queue("wave/w1", "t1")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["merged_tasks"], [])
        self.assertEqual(self.ref("wave/w1"), wave_tip)
        merges = _git(self.repo, "log", "--merges", "--format=%s", "main..wave/w1").splitlines()
        self.assertEqual(sum(1 for m in merges if m.startswith("Merge t1 ")), 1)

        receipt = json.loads(Path(verified["receipt_path"]).read_text(encoding="utf-8"))
        self.assertEqual(receipt["verify"]["head_sha"], head)
        self.assertEqual(receipt["review"]["head_sha"], head)
        self.assertEqual(receipt["review"]["verdict"], "approve")
        self.assertEqual(receipt["verify"]["contract_fingerprint"], receipt["review"]["contract_fingerprint"])
        self.assertEqual(receipt["verify"]["attempt_id"], 1)


class WaveGuardTests(_GateCase):
    def _snapshot(self) -> tuple[str, str, list[str]]:
        worktrees_dir = self.repo / ".claude" / "worktrees"
        return (
            _git(self.repo, "for-each-ref", "--format=%(refname) %(objectname)"),
            _git(self.repo, "worktree", "list", "--porcelain"),
            sorted(p.name for p in worktrees_dir.iterdir()) if worktrees_dir.is_dir() else [],
        )

    def test_non_wave_targets_fail_before_any_git_or_worktree_mutation(self) -> None:
        wt = self.cut("t1", tier=1)
        head = self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        before = self._snapshot()
        for target in ("main", "master", "MAIN", "wave/", "wave/../main", "wave/a b", "feature/x",
                       "wave/x\n", "wave/.hidden", "refs/heads/main"):
            for reset in (False, True):
                with self.subTest(target=target, reset=reset):
                    with self.assertRaises(MergeQueueError):
                        run_wave_merge_queue(
                            self.repo, wave_branch=target, base_ref="main",
                            task_candidates=[("t1", head, None)], reset=reset,
                        )
                    self.assertEqual(self._snapshot(), before)
        for extra in ((), ("--reset",)):
            with self.subTest(interactive=extra):
                code, _, err = self.queue("main", "t1", extra=extra)
                self.assertEqual(code, 1)
                self.assertIn("wave/*", err)
                self.assertEqual(self._snapshot(), before)

        code, out, err = self.queue("wave/ok", "t1")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["merged_tasks"], ["t1"])


class BranchDriftTests(_GateCase):
    def test_interactive_queue_refuses_moved_branch_and_logs_reason(self) -> None:
        wt, head_a = self.ready_tier2("t1")
        head_b = self.commit(wt, "b.py")
        self.assertNotEqual(head_a, head_b)
        code, _, err = self.queue("wave/w1", "t1")
        self.assertEqual(code, 1)
        self.assertIn("verification_head_mismatch", err)
        self.assertIn(f"branch moved since Stage 1 verified {head_a[:12]}", err)
        self.assertIsNone(self.ref("wave/w1"))
        decision = self.admit("t1", head_b)
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "verification_head_mismatch")
        stale = self.admit("t1", head_a)
        self.assertFalse(stale.admitted)
        self.assertEqual(stale.code, "branch_drift")
        logged = [json.loads(line) for line in self.diag.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(any(entry.get("kind") == "admission_refused" for entry in logged), logged)

    def test_unattended_loop_merges_only_the_verified_commit(self) -> None:
        wt = self.cut("t2")
        head_a = self.commit(wt, "a.py")
        envelope = SimpleNamespace(
            repo_root=str(self.repo), project=self.project(), wave_branch="wave/loop",
            base_sha=_git(self.repo, "rev-parse", "main"), hook_set_hash="hooks-v1", isolation="auto",
            goal_id="g1", wall_clock_sec=600.0, worker_watchdog_sec=0.0,
        )
        arguments = argparse.Namespace(config_path=self.config, db=self.db, state_out=self.state)
        spec = SimpleNamespace(task_id="t2", tier=2, executor="claude", goal="t2", allowed_paths=(),
                               acceptance_cmd="true", depends_on=())
        with self.machine() as machine:
            callbacks = cli._build_loop_callbacks(machine, envelope, arguments)
            verified = callbacks["verify_fn"](spec)
            self.assertTrue(verified["passed"], verified)
            self.assertEqual(verified["candidate_sha"], head_a)
            with patch.object(cli, "run_critic_review", side_effect=fake_critic("approve")):
                critic = callbacks["critic_fn"](spec, 1, candidate=verified)
            self.assertEqual(critic["verdict"], "approve", critic)

            head_b = self.commit(wt, "b.py")
            ok, message = callbacks["merge_fn"](spec, "wave/loop", candidate=verified)
            self.assertFalse(ok)
            self.assertIn("branch_drift", message)
            ok, message = callbacks["merge_fn"](spec, "wave/loop")
            self.assertFalse(ok)
            self.assertIn("no passing Stage 1 verification", message)
            self.assertIsNone(self.ref("wave/loop"))
            ok, message = callbacks["merge_fn"](spec, "main", candidate=verified)
            self.assertFalse(ok)
            self.assertIn("non-wave", message)

            _git(wt, "reset", "-q", "--hard", head_a)
            ok, message = callbacks["merge_fn"](spec, "wave/loop", candidate=verified)
            self.assertTrue(ok, message)
        self.assertTrue(_git_ok(self.repo, "merge-base", "--is-ancestor", head_a, "wave/loop"))
        self.assertFalse(_git_ok(self.repo, "merge-base", "--is-ancestor", head_b, "wave/loop"))

    def test_pre_integration_recheck_catches_last_moment_drift(self) -> None:
        wt_late = self.cut("t-late", tier=1)
        mover = f"git -C {shlex.quote(str(wt_late))} commit -q --allow-empty -m late-drift"
        wt_first = self.cut("t-first", tier=1, acceptance=mover)
        self.commit(wt_first, "first.py")
        self.commit(wt_late, "late.py")
        self.assertEqual(self.verify("t-first")[0], 0)  # its check moves t-late's branch once
        code, late, err = self.verify("t-late")
        self.assertEqual(code, 0, err)
        late_head = late["head_sha"]
        self.assertTrue(self.admit("t-first").admitted)
        self.assertTrue(self.admit("t-late").admitted)

        # Merging t-first re-runs its check, which moves t-late right before t-late's merge.
        code, _, err = self.queue("wave/w3", "t-first", "t-late")
        self.assertEqual(code, 1)
        self.assertIn("Pre-integration admission refused", err)
        self.assertIn("branch_drift", err)
        self.assertNotEqual(_git(self.repo, "rev-parse", "pitloop/t-late"), late_head)
        self.assertFalse(_git_ok(self.repo, "merge-base", "--is-ancestor", late_head, "wave/w3"))
        self.assertTrue(_git_ok(
            self.repo, "merge-base", "--is-ancestor", _git(self.repo, "rev-parse", "pitloop/t-first"), "wave/w3",
        ))


class RelaxedChecksTests(_GateCase):
    def test_weaker_checks_at_identical_head_never_satisfy_admission(self) -> None:
        wt = self.cut("t1", tier=1)
        head = self.commit(wt, "a.py")
        base = _git(self.repo, "rev-parse", "main")
        for flags in (("--allow-dirty",), ("--allow-test-deletion",), ("--fast-acceptance", "true"),
                      ("--base", base), ("--allow-zero-tests",), ("--allow-no-acceptance",)):
            with self.subTest(flags=flags):
                code, payload, err = self.verify("t1", *flags)
                self.assertEqual(code, 0, err)
                self.assertEqual(payload["head_sha"], head)
                self.assertFalse(payload["report"]["strict_checks"])
                # A complete Tier 1 gate never reports readiness for an inadmissible run.
                self.assertNotEqual(payload["task"]["state"], "ready_to_merge")
                self.assertEqual(payload["admission"]["code"], "relaxed_checks")
                with self.machine() as machine:  # even a stale ready_to_merge state is not trusted
                    machine.transition_task(self.project(), "t1", "ready_to_merge", source="test:stale-lifecycle")
                decision = self.admit("t1")
                self.assertFalse(decision.admitted)
                self.assertEqual(decision.code, "relaxed_checks")
                code, _, err = self.queue("wave/w1", "t1")
                self.assertEqual(code, 1)
                self.assertIn("relaxed_checks", err)
        self.assertIsNone(self.ref("wave/w1"))
        code, payload, err = self.verify("t1")
        self.assertEqual(code, 0, err)
        self.assertTrue(payload["report"]["strict_checks"])
        self.assertTrue(self.admit("t1").admitted)
        self.assertEqual(self.queue("wave/w1", "t1")[0], 0)

    def test_review_refuses_relaxed_stage1(self) -> None:
        wt = self.cut("t2")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t2", "--allow-dirty")[0], 0)
        code, _, err = self.review("t2", "approve")
        self.assertEqual(code, 1)
        self.assertIn("relaxed", err)
        self.assertEqual(self.live_rows("critic_reviews", "t2"), [])


class AmendmentTests(_GateCase):
    def test_amendment_supersedes_evidence_and_late_review_is_rejected(self) -> None:
        wt, head = self.ready_tier2("t1")
        code, _, err = self.cli("accept", "t1", "--reason", "named checks pass")
        self.assertEqual(code, 0, err)
        self.assertTrue(self.admit("t1").admitted)

        code, _, err = self.cli("amend", "t1", "--acceptance", "true && true", "--reason", "tighten acceptance")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.task("t1").state, "running")
        for table in ("verifications", "critic_reviews", "waivers"):
            self.assertTrue(self.all_rows(table, "t1"), table)
            self.assertEqual(self.live_rows(table, "t1"), [], table)
        with self.machine() as machine:
            self.assertFalse(is_task_accepted_for_head(machine.connection, self.project(), "t1", head))
        decision = self.admit("t1")
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "no_verification")
        self.assertEqual(self.queue("wave/w1", "t1")[0], 1)

        # A review that starts under contract C2 and returns after a same-SHA amendment to C3.
        self.assertEqual(self.verify("t1")[0], 0)

        def amend_mid_review() -> None:
            with self.machine() as machine:
                machine.amend_task_contract(
                    self.project(), "t1", reason="late tightening", acceptance_cmd="true && true && true",
                )

        before = self.task("t1")
        code, payload, err = self.review("t1", "approve", during=amend_mid_review)
        self.assertEqual(code, 1, err)  # the C2 review is rejected outright, never published
        self.assertIn("contract changed", err)
        self.assertEqual(payload["verdict"], "approve")  # raw critic verdict kept
        self.assertFalse(payload["passed"])
        self.assertFalse(payload["admission"]["admitted"])
        self.assertEqual(payload["admission"]["code"], "contract_changed")
        self.assertNotEqual(payload["task"]["state"], "ready_to_merge")
        after = self.task("t1")
        self.assertNotEqual(after.state, "ready_to_merge")
        self.assertEqual((after.review_rounds, after.last_review_lane), (before.review_rounds, before.last_review_lane))
        self.assertEqual(self.live_rows("critic_reviews", "t1"), [])
        self.assertEqual(self.verify("t1")[0], 0)  # strict Stage 1 under C3 on the same SHA
        with self.machine() as machine:
            machine.transition_task(self.project(), "t1", "ready_to_merge", source="test:stale-lifecycle")
        decision = self.admit("t1")
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "review_missing")
        code, _, err = self.queue("wave/w1", "t1")
        self.assertEqual(code, 1)
        self.assertIn("review_missing", err)
        self.assertIsNone(self.ref("wave/w1"))


class LatestResultWinsTests(_GateCase):
    def test_later_failure_or_rejection_on_same_sha_refuses(self) -> None:
        flag = self.root / "acceptance.flag"
        flag.write_text("ok", encoding="utf-8")
        wt = self.cut("t1", tier=1, acceptance=f"test -f {shlex.quote(str(flag))}")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        self.assertTrue(self.admit("t1").admitted)
        flag.unlink()
        self.assertEqual(self.verify("t1")[0], 1)
        decision = self.admit("t1")
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "verification_failed")

        self.ready_tier2("t2", "b.py")
        self.assertTrue(self.admit("t2").admitted)
        code, _, err = self.review("t2", "changes_requested")
        self.assertEqual(code, 1, err)
        decision = self.admit("t2")
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "review_not_approved")
        with self.machine() as machine:
            machine.transition_task(self.project(), "t2", "ready_to_merge", source="test:stale-lifecycle")
        code, _, err = self.queue("wave/w1", "t2")
        self.assertEqual(code, 1)
        self.assertIn("changes_requested", err)


class ReusedTaskIdTests(_GateCase):
    def _recreate(self, old) -> None:
        with self.machine() as machine:
            machine.create_task(TaskContract(
                task_id=old.task_id, project=old.project, repo_root=old.repo_root, goal=old.goal,
                base_ref=old.base_ref, base_sha=old.base_sha, branch=old.branch, worktree=old.worktree,
                acceptance_cmd=old.acceptance_cmd, allowed_paths=old.allowed_paths, tier=old.tier,
                executor=old.executor,
            ))

    def test_recreated_task_bumps_attempt_and_prior_evidence_never_matches(self) -> None:
        wt, head = self.ready_tier2("t1")
        self.assertEqual(self.cli("accept", "t1", "--reason", "named checks pass")[0], 0)
        old = self.task("t1")
        self.assertEqual(old.attempt_id, 1)
        old_fp = contract_fingerprint_for_task(old, load_config(self.config))
        self.assertTrue(self.admit("t1").admitted)
        with self.machine() as machine:
            machine.transition_task(self.project(), "t1", "archived", source="test")
        self._recreate(old)
        new = self.task("t1")
        self.assertEqual(new.attempt_id, 2)
        self.assertEqual(_git(self.repo, "rev-parse", new.branch), head)  # same commit A
        for table in ("verifications", "critic_reviews", "waivers"):
            self.assertEqual(self.live_rows(table, "t1"), [], table)
        with self.machine() as machine:
            machine.transition_task(self.project(), "t1", "running", source="test")
            machine.transition_task(self.project(), "t1", "ready_to_merge", source="test")
        decision = self.admit("t1", head)
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "no_verification")
        stale = self.admit("t1", head, task=old, fingerprint=old_fp)
        self.assertFalse(stale.admitted)
        self.assertEqual(stale.code, "attempt_mismatch")
        self.assertEqual(self.queue("wave/w1", "t1")[0], 1)

        # Deleting the row never resets the counter: evidence remembers attempt 2.
        self.assertEqual(self.verify("t1")[0], 0)
        with self.machine() as machine:
            machine.transition_task(self.project(), "t1", "archived", source="test")
            with machine.connection:
                machine.connection.execute("DELETE FROM tasks WHERE task_id = 't1'")
        self._recreate(old)
        self.assertEqual(self.task("t1").attempt_id, 3)


class WaiverProvenanceTests(_GateCase):
    def test_accept_keeps_critic_review_and_writes_separate_waiver(self) -> None:
        wt = self.cut("t1")
        head_a = self.commit(wt, "a.py")
        code, verified, err = self.verify("t1")
        self.assertEqual(code, 0, err)
        receipt_path = Path(verified["receipt_path"])
        code, _, _ = self.review("t1", "changes_requested")
        self.assertEqual(code, 1)
        review_before = json.loads(receipt_path.read_text(encoding="utf-8"))["review"]
        self.assertEqual((review_before["verdict"], review_before["head_sha"]), ("changes_requested", head_a))

        head_b = self.commit(wt, "a.py", "X = 2\n")
        self.assertEqual(self.verify("t1")[0], 0)
        code, out, err = self.cli("accept", "t1", "--reason", "named checks pass", "--actor", "release-owner", "--json")
        self.assertEqual(code, 0, err)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["review"], review_before)  # verbatim: reviewer, model, review_id, verdict
        waiver = receipt["waiver"]
        self.assertEqual(waiver["head_sha"], head_b)
        self.assertEqual(waiver["actor"], "release-owner")
        self.assertEqual(waiver["attempt_id"], 1)
        self.assertEqual(waiver["downgraded_blockers"], 1)
        self.assertEqual(waiver["contract_fingerprint"], receipt["verify"]["contract_fingerprint"])
        for key in ("reason", "accepted_at", "expires_at"):
            self.assertIn(key, waiver)
        rows = self.live_rows("waivers", "t1")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["head_sha"], rows[0]["actor"], rows[0]["attempt_id"]), (head_b, "release-owner", 1))
        decision = self.admit("t1")
        self.assertTrue(decision.admitted, decision)
        self.assertEqual(decision.basis, "human_waiver")
        self.assertEqual(self.queue("wave/w1", "t1")[0], 0)

    def test_tier3_waiver_needs_explicit_config_and_expired_waiver_refuses(self) -> None:
        self.assertEqual(resolve_project_review_spec(load_config(self.config), None).allow_human_waiver_tiers, (1, 2))
        wt = self.cut("t3", tier=3)
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t3")[0], 0)
        self.assertEqual(self.review("t3", "changes_requested")[0], 1)
        code, _, err = self.cli("accept", "t3", "--reason", "named checks pass")
        self.assertEqual(code, 1)
        self.assertIn("cannot be accepted on a human waiver", err)
        self.assertEqual(self.all_rows("waivers", "t3"), [])

        self.config.write_text(json.dumps({"review": {"allow_human_waiver_tiers": [1, 2, 3]}}), encoding="utf-8")
        self.assertEqual(resolve_project_review_spec(load_config(self.config), None).allow_human_waiver_tiers, (1, 2, 3))
        self.assertEqual(self.cli("accept", "t3", "--reason", "named checks pass")[0], 0)
        self.assertTrue(self.admit("t3").admitted)
        forbidden = self.admit("t3", tiers=(1, 2))
        self.assertFalse(forbidden.admitted)
        self.assertEqual(forbidden.code, "waiver_tier_forbidden")

        self.config.write_text(json.dumps({"review": {"allow_human_waiver_tiers": [4]}}), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_config(self.config)
        self.config.unlink()

        wt2 = self.cut("t2")
        self.commit(wt2, "b.py")
        self.assertEqual(self.verify("t2")[0], 0)
        self.assertEqual(self.review("t2", "changes_requested")[0], 1)
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self.assertEqual(self.cli("accept", "t2", "--reason", "named checks pass", "--expires-at", past)[0], 1)
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        self.assertEqual(self.cli("accept", "t2", "--reason", "named checks pass", "--expires-at", future)[0], 0)
        self.assertTrue(self.admit("t2").admitted)
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        expired = self.admit("t2", now=later)
        self.assertFalse(expired.admitted)
        self.assertEqual(expired.code, "waiver_expired")


class AttemptPropagationTests(_GateCase):
    def test_worker_env_replaces_inherited_attempt(self) -> None:
        contract = SimpleNamespace(project="demo", task_id="t1", tier=2)
        inherited = {"PATH": "/bin", "OCX_ATTEMPT_ID": "1", "OCX_TASK_ID": "stale"}
        self.assertEqual(build_worker_env(contract, base_env=inherited, attempt_id=2)["OCX_ATTEMPT_ID"], "2")
        self.assertEqual(build_worker_env(contract, base_env=inherited, attempt_id=2, scrub=True)["OCX_ATTEMPT_ID"], "2")
        self.assertEqual(build_worker_env(contract, base_env=inherited)["OCX_ATTEMPT_ID"], "1")
        self.assertEqual(inherited["OCX_ATTEMPT_ID"], "1")
        action = classify_claude_hook(
            {"hook_event_name": "Stop"},
            {"OCX_ROLE": "executor", "OCX_PROJECT": "demo", "OCX_TASK_ID": "t1", "OCX_ATTEMPT_ID": "2"},
        )
        self.assertEqual(action.attempt_id, 2)

    def test_late_stop_from_superseded_attempt_never_clobbers_active_attempt(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        old = self.task("t1")
        with self.machine() as machine:
            machine.transition_task(self.project(), "t1", "archived", source="test")
            machine.create_task(TaskContract(
                task_id="t1", project=old.project, repo_root=old.repo_root, goal=old.goal,
                base_ref=old.base_ref, base_sha=old.base_sha, branch=old.branch, worktree=old.worktree,
                acceptance_cmd=old.acceptance_cmd, tier=old.tier,
            ))
            machine.transition_task(self.project(), "t1", "running", source="test", herdr_pane_id="w1:p7")
            machine.transition_task(self.project(), "t1", "verifying", source="test")
            machine.transition_task(self.project(), "t1", "reviewing", source="test", review_rounds=1)
            before = machine.get_task(self.project(), "t1")
            events_before = len(machine.get_events(self.project(), "t1"))
        self.assertEqual(before.attempt_id, 2)

        pings: list = []
        old_env = {"OCX_ROLE": "executor", "OCX_PROJECT": self.project(), "OCX_TASK_ID": "t1",
                   "OCX_ATTEMPT_ID": "1", "OCX_STATE_PATH": str(self.state)}
        for payload in ({"hook_event_name": "Stop"}, {"hook_event_name": "Stop"},
                        {"hook_event_name": "SessionEnd", "reason": "exit"}):
            result = process_hook_stdin(
                json.dumps(payload), env=old_env, db_path=self.db, state_path=self.state,
                notify_runner=lambda *a, **k: pings.append((a, k)),
            )
            self.assertIsNone(result)
        after = self.task("t1")
        self.assertEqual(
            (after.state, after.attempt_id, after.review_rounds, after.herdr_pane_id, after.reason),
            (before.state, before.attempt_id, before.review_rounds, before.herdr_pane_id, before.reason),
        )
        with self.machine() as machine:
            self.assertEqual(len(machine.get_events(self.project(), "t1")), events_before)
        self.assertEqual(pings, [])

        # The active attempt's own Stop still applies.
        wt2 = self.cut("t2")
        self.commit(wt2, "b.py")
        live_env = {**old_env, "OCX_TASK_ID": "t2", "OCX_ATTEMPT_ID": "1"}
        action = process_hook_stdin(
            json.dumps({"hook_event_name": "Stop"}), env=live_env, db_path=self.db, state_path=self.state,
            notify_runner=lambda *a, **k: None,
        )
        self.assertIsNotNone(action)
        self.assertEqual(self.task("t2").state, "ready_to_merge")


class RebaseAndRollbackTests(_GateCase):
    def test_clean_rebase_needs_fresh_evidence_and_conflict_refuses_cleanly(self) -> None:
        wt, head_a = self.ready_tier2("t1", "a.py")
        (self.repo / "m.py").write_text("M = 1\n", encoding="utf-8")
        _git(self.repo, "add", "m.py")
        _git(self.repo, "commit", "-q", "-m", "main moves")
        _git(wt, "rebase", "-q", "main")
        head_rebased = _git(wt, "rev-parse", "HEAD")
        self.assertNotEqual(head_rebased, head_a)
        patch_a = _git(self.repo, "show", head_a, "--format=", "--", "a.py")
        patch_b = _git(self.repo, "show", head_rebased, "--format=", "--", "a.py")
        self.assertEqual(patch_a, patch_b)  # identical patch content
        decision = self.admit("t1")
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "verification_head_mismatch")
        self.assertEqual(self.queue("wave/w1", "t1")[0], 1)
        self.assertEqual(self.verify("t1")[0], 0)
        refused = self.admit("t1")
        self.assertFalse(refused.admitted)  # Stage 1 is fresh, but no review covers the new SHA
        self.assertEqual(refused.code, "review_missing")
        self.assertEqual(self.review("t1", "approve")[0], 0)
        self.assertTrue(self.admit("t1").admitted)

        wt2, head2 = self.ready_tier2("t2", "core.py")
        (self.repo / "core.py").write_text("BASE = 3\n", encoding="utf-8")
        _git(self.repo, "commit", "-q", "-am", "conflicting main change")
        rebase = subprocess.run(["git", "-C", str(wt2), "rebase", "-q", "main"], capture_output=True, text=True)
        self.assertNotEqual(rebase.returncode, 0)
        _git(wt2, "rebase", "--abort")
        self.assertEqual(_git(wt2, "rev-parse", "HEAD"), head2)
        self.assertTrue(self.admit("t2").admitted)
        main_tip = _git(self.repo, "rev-parse", "main")
        code, _, err = self.queue("wave/w2", "t2", extra=("--base", "main"))
        self.assertEqual(code, 1)
        self.assertEqual(self.ref("wave/w2"), main_tip)
        queue_wt = self.repo / ".claude" / "worktrees" / "_queue-wave-w2"
        self.assertEqual(_git(queue_wt, "status", "--porcelain", "--untracked-files=all"), "")

    def test_combined_wave_regression_rolls_back_only_the_breaking_task(self) -> None:
        # -B: never write __pycache__ into the temp worktrees, which must stay clean.
        check = f"{shlex.quote(sys.executable)} -B -c 'import core, sys; sys.exit(0 if core.BASE == 1 else 1)'"
        wt1 = self.cut("t1", tier=1, acceptance=check)
        head1 = self.commit(wt1, "one.py")
        wt2 = self.cut("t2", tier=1)
        head2 = self.commit(wt2, "core.py", "BASE = 2\n")
        self.assertEqual(self.verify("t1")[0], 0)
        self.assertEqual(self.verify("t2")[0], 0)
        code, _, err = self.queue("wave/w1", "t1", "t2")
        self.assertEqual(code, 1)
        self.assertIn("Post-merge check", err)
        self.assertTrue(_git_ok(self.repo, "merge-base", "--is-ancestor", head1, "wave/w1"))
        self.assertFalse(_git_ok(self.repo, "merge-base", "--is-ancestor", head2, "wave/w1"))
        queue_wt = self.repo / ".claude" / "worktrees" / "_queue-wave-w1"
        green = subprocess.run(check, shell=True, cwd=queue_wt, capture_output=True)
        self.assertEqual(green.returncode, 0)
        self.assertEqual(_git(queue_wt, "status", "--porcelain", "--untracked-files=all"), "")


class ReceiptPersistenceTests(_GateCase):
    def test_unwritable_receipt_withdraws_evidence_and_blocks_integration(self) -> None:
        blocker = self.root / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        bad = str(blocker / "receipt.json")

        wt = self.cut("t1", tier=1)
        self.commit(wt, "a.py")
        code, _, err = self.verify("t1", "--receipt-out", bad)
        self.assertEqual(code, 1)
        self.assertIn("withdrawn", err)
        rows = self.live_rows("verifications", "t1")
        self.assertEqual([r["pending"] for r in rows], [2])  # kept as a durable, blocking result
        self.assertEqual(self.task("t1").state, "needs_you")
        self.assertEqual(self.admit("t1").code, "evidence_pending")
        self.assertEqual(self.queue("wave/w1", "t1")[0], 1)

        wt2 = self.cut("t2")
        self.commit(wt2, "b.py")
        self.assertEqual(self.verify("t2")[0], 0)
        code, _, err = self.review("t2", "approve", "--receipt-out", bad)
        self.assertEqual(code, 1)
        self.assertIn("withdrawn", err)
        self.assertEqual([r["pending"] for r in self.live_rows("critic_reviews", "t2")], [2])
        self.assertEqual(self.task("t2").state, "needs_you")
        self.assertEqual(self.admit("t2").code, "evidence_pending")

        wt3 = self.cut("t3")
        head3 = self.commit(wt3, "c.py")
        self.assertEqual(self.verify("t3")[0], 0)
        self.assertEqual(self.review("t3", "changes_requested")[0], 1)
        code, _, err = self.cli("accept", "t3", "--reason", "named checks pass", "--receipt-out", bad)
        self.assertEqual(code, 1)
        self.assertIn("withdrawn", err)
        self.assertEqual(self.live_rows("waivers", "t3"), [])
        with self.machine() as machine:
            self.assertFalse(is_task_accepted_for_head(machine.connection, self.project(), "t3", head3))
        self.assertNotEqual(self.task("t3").state, "ready_to_merge")
        self.assertFalse(self.admit("t3").admitted)
        self.assertIsNone(self.ref("wave/w1"))
        logged = self.diag.read_text(encoding="utf-8")
        self.assertIn("receipt_persistence_failed", logged)


# ---------------------------------------------------------------------------------------------
# Round 2 regressions: one class per review item (R2-1 .. R2-15).
# ---------------------------------------------------------------------------------------------

from ocx import mcp_server  # noqa: E402
from ocx.admission import (  # noqa: E402
    PENDING, resolve_contract_policy, stage1_evidence_problem,
)
from ocx.critic import save_critic_review  # noqa: E402
from ocx.gate_policy import check_stage1_prerequisite  # noqa: E402
from ocx.state_machine import StaleAttemptError  # noqa: E402
from ocx.worktree import remove_worktree  # noqa: E402
from tests.test_mcp_server import McpTestCase  # noqa: E402


def _bound_review(task, cfg, base_sha, head_sha, verdict, *, review_mode="full", prior_head_sha=None,
                  fingerprint=None, round_num=1):
    return CriticReport(
        task.project, task.task_id, round_num, "codex", "fixture-model", base_sha, head_sha, verdict,
        (CriticFinding("blocker", "Bug", "Detail", "a.py", 1, None),) if verdict == "changes_requested" else (),
        (), f"seeded {verdict}", 0.1, datetime.now(timezone.utc).isoformat(timespec="seconds"),
        review_mode=review_mode, prior_head_sha=prior_head_sha, attempt_id=task.attempt_id,
        contract_fingerprint=fingerprint or contract_fingerprint_for_task(task, cfg),
    )


class R2AdmissionAuthorityTests(_GateCase):
    """R2-1: a non-empty merge queue requires admission authority."""

    def test_queue_without_admission_fn_refuses_before_any_mutation(self) -> None:
        wt = self.cut("t1", tier=1)
        head = self.commit(wt, "a.py")  # never verified
        before = (_git(self.repo, "for-each-ref"), _git(self.repo, "worktree", "list", "--porcelain"))
        with self.assertRaisesRegex(MergeQueueError, "admission authority"):
            run_wave_merge_queue(self.repo, wave_branch="wave/x", base_ref="main",
                                 task_candidates=[("t1", head, None)])
        self.assertEqual((_git(self.repo, "for-each-ref"), _git(self.repo, "worktree", "list", "--porcelain")), before)
        self.assertFalse((self.repo / ".claude" / "worktrees" / "_queue-wave-x").exists())

        def real_admission(task_id, sha):
            return self.admit(task_id, sha)

        with self.assertRaisesRegex(MergeQueueError, "no_verification"):
            run_wave_merge_queue(self.repo, wave_branch="wave/x", base_ref="main",
                                 task_candidates=[("t1", head, None)], admission_fn=real_admission)
        self.assertFalse(_git_ok(self.repo, "merge-base", "--is-ancestor", head, "wave/x"))


class R2ReviewRangeTests(_GateCase):
    """R2-2: an approval must cover the exact range Stage 1 verified."""

    def test_review_base_override_cannot_authorize_a_wider_range(self) -> None:
        wt = self.cut("t1")
        head_a = self.commit(wt, "a.py")
        head_b = self.commit(wt, "b.py")
        self.assertEqual(self.verify("t1")[0], 0)
        code, _, err = self.review("t1", "approve", "--base", head_a)
        self.assertEqual(code, 1)
        self.assertIn("does not match the verified range", err)
        code, _, err = self.review("t1", "approve", "--exclude", "b.py")
        self.assertEqual(code, 1)
        self.assertIn("--exclude", err)
        self.assertEqual(self.all_rows("critic_reviews", "t1"), [])

        cfg = load_config(self.config)
        task = self.task("t1")
        with self.machine() as machine:  # a narrowed approval (A..B only) that reached the store anyway
            save_critic_review(machine.connection, _bound_review(task, cfg, head_a, head_b, "approve"))
            machine.connection.commit()
        decision = self.admit("t1")
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "review_range_mismatch")

    def test_delta_review_counts_only_with_a_covering_prior_review(self) -> None:
        wt = self.cut("t2")
        head_a = self.commit(wt, "a.py")
        self.assertEqual(self.verify("t2")[0], 0)
        self.assertEqual(self.review("t2", "changes_requested")[0], 1)
        head_b = self.commit(wt, "a.py", "X = 2\n")
        self.assertEqual(self.verify("t2")[0], 0)
        code, payload, err = self.review("t2", "approve")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["review_mode"], "delta")
        self.assertTrue(self.admit("t2").admitted)

        cfg = load_config(self.config)
        task = self.task("t2")
        base = self.all_rows("verifications", "t2")[-1]["base_sha"]
        with self.machine() as machine:  # a delta whose prior head no review of this contract covers
            save_critic_review(machine.connection, _bound_review(
                task, cfg, base, head_b, "approve", review_mode="delta", prior_head_sha="f" * 40, round_num=3))
            machine.connection.commit()
        decision = self.admit("t2")
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "review_range_mismatch")
        self.assertIsNotNone(head_a)


class R2EffectivePolicyTests(_GateCase):
    """R2-3: every effective term is in the fingerprint, resolved at one boundary."""

    def test_fingerprint_covers_base_ref_default_acceptance_and_review_policy(self) -> None:
        self.cut("t1", start=False)
        task = self.task("t1")
        bare = replace_task(task, acceptance_cmd=None)
        cfg = load_config(self.config)
        base_fp = contract_fingerprint_for_task(bare, cfg)
        self.assertNotEqual(contract_fingerprint_for_task(replace_task(bare, base_ref="develop"), cfg), base_fp)
        variants = (
            {"projects": {self.project(): {"acceptance_cmd": "make check"}}},
            {"projects": {self.project(): {"require_acceptance": True}}},
            {"review": {"require_coverage": True}},
            {"review": {"enforce_opposite_vendor": True}},
        )
        seen = {base_fp}
        for variant in variants:
            with self.subTest(variant=variant):
                self.config.write_text(json.dumps(variant), encoding="utf-8")
                fp = contract_fingerprint_for_task(bare, load_config(self.config))
                self.assertNotIn(fp, seen)
                seen.add(fp)
        self.config.write_text(json.dumps(variants[0]), encoding="utf-8")
        policy = resolve_contract_policy(bare, load_config(self.config))
        self.assertEqual(policy.acceptance_cmd, "make check")  # effective fallback, not the raw column

    def test_base_ref_amendment_and_policy_tightening_refuse_old_evidence(self) -> None:
        self.ready_tier2("t1")
        self.assertTrue(self.admit("t1").admitted)
        self.config.write_text(json.dumps({"review": {"require_coverage": True}}), encoding="utf-8")
        decision = self.admit("t1")
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "verification_contract_mismatch")
        self.config.unlink()
        self.assertTrue(self.admit("t1").admitted)
        _git(self.repo, "branch", "develop", "main")  # same commit, different ref name
        code, _, err = self.cli("amend", "t1", "--base-ref", "develop", "--reason", "retarget base ref")
        self.assertEqual(code, 0, err)
        self.assertFalse(self.admit("t1").admitted)
        self.assertEqual(self.live_rows("verifications", "t1"), [])


def replace_task(task, **changes):
    from dataclasses import replace as _replace

    return _replace(task, **changes)


class R2PublicationBoundaryTests(_GateCase):
    """R2-4: evidence stays inadmissible until its receipt and state are persisted."""

    def test_concurrent_reader_never_sees_unpublished_evidence(self) -> None:
        wt = self.cut("t1", tier=1)
        self.commit(wt, "a.py")
        seen: list = []
        real = cli._write_receipt_atomic

        def observing_write(path, **kwargs):
            seen.append((self.admit("t1").code, self.task("t1").state))  # a separate connection
            return real(path, **kwargs)

        with patch.object(cli, "_write_receipt_atomic", side_effect=observing_write):
            self.assertEqual(self.verify("t1")[0], 0)
        self.assertEqual(seen, [("evidence_pending", "verifying")])
        self.assertTrue(self.admit("t1").admitted)
        self.assertEqual(self.task("t1").state, "ready_to_merge")

    def test_loop_verify_persists_receipt_and_fails_closed(self) -> None:
        wt = self.cut("t2", tier=1)
        self.commit(wt, "a.py")
        envelope = SimpleNamespace(
            repo_root=str(self.repo), project=self.project(), wave_branch="wave/loop",
            base_sha=_git(self.repo, "rev-parse", "main"), hook_set_hash="h", isolation="auto",
        )
        arguments = argparse.Namespace(config_path=self.config, db=self.db, state_out=self.state)
        spec = SimpleNamespace(task_id="t2", tier=1, executor="claude", goal="t2", allowed_paths=(),
                               acceptance_cmd="true", depends_on=())
        receipt = wt.parent / "t2.receipt.json"
        receipt.mkdir()  # unwritable receipt path
        with self.machine() as machine:
            result = cli._build_loop_callbacks(machine, envelope, arguments)["verify_fn"](spec)
        self.assertFalse(result["passed"])
        self.assertIn("persistence failed", result["summary"])
        self.assertEqual([r["pending"] for r in self.live_rows("verifications", "t2")], [2])
        self.assertNotEqual(self.task("t2").state, "ready_to_merge")
        receipt.rmdir()
        with self.machine() as machine:
            result = cli._build_loop_callbacks(machine, envelope, arguments)["verify_fn"](spec)
        self.assertTrue(result["passed"], result)
        self.assertEqual(json.loads(receipt.read_text())["verify"]["head_sha"], result["candidate_sha"])


class R2NoResurrectionTests(_GateCase):
    """R2-5: a failed receipt never resurrects an older pass or approval."""

    def test_failed_rejection_receipt_keeps_refusing(self) -> None:
        self.ready_tier2("t1")
        self.assertTrue(self.admit("t1").admitted)
        bad = str(self._blocker() / "r.json")
        self.assertEqual(self.review("t1", "changes_requested", "--receipt-out", bad)[0], 1)
        decision = self.admit("t1")
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "evidence_pending")

    def test_failed_verify_receipt_keeps_refusing(self) -> None:
        flag = self.root / "flag"
        flag.write_text("ok", encoding="utf-8")
        wt = self.cut("t2", tier=1, acceptance=f"test -f {shlex.quote(str(flag))}")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t2")[0], 0)
        self.assertTrue(self.admit("t2").admitted)
        flag.unlink()
        self.assertEqual(self.verify("t2", "--receipt-out", str(self._blocker() / "r.json"))[0], 1)
        decision = self.admit("t2")
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "evidence_pending")

    def _blocker(self) -> Path:
        blocker = self.root / "blocker"
        if not blocker.exists():
            blocker.write_text("file", encoding="utf-8")
        return blocker


class R2ContractChangeTests(_GateCase):
    """R2-7: update and amend share one supersession rule; going back never revives evidence."""

    def test_update_away_and_back_keeps_old_evidence_superseded(self) -> None:
        _, head = self.ready_tier2("t1")
        self.assertEqual(self.cli("accept", "t1", "--reason", "named checks pass")[0], 0)
        cfg = load_config(self.config)
        original_fp = contract_fingerprint_for_task(self.task("t1"), cfg)
        self.assertEqual(self.cli("update", "t1", "--tier", "3")[0], 0)
        self.assertEqual(self.task("t1").state, "running")
        self.assertEqual(self.cli("update", "t1", "--tier", "2")[0], 0)
        self.assertEqual(contract_fingerprint_for_task(self.task("t1"), cfg), original_fp)
        for table in ("verifications", "critic_reviews", "waivers"):
            self.assertEqual(self.live_rows(table, "t1"), [], table)
        with self.machine() as machine:
            self.assertFalse(is_task_accepted_for_head(machine.connection, self.project(), "t1", head))
        self.assertEqual(self.admit("t1").code, "no_verification")


class R2StaleAttemptTests(_GateCase):
    """R2-8: a pending completion from attempt 1 never touches attempt 2."""

    def test_review_completing_after_recreation_changes_nothing(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        code, verified, _ = self.verify("t1")
        self.assertEqual(code, 0)
        receipt = Path(verified["receipt_path"])
        receipt_before = receipt.read_bytes()
        old = self.task("t1")

        def recreate_mid_review() -> None:
            with self.machine() as machine:
                machine.transition_task(self.project(), "t1", "archived", source="test")
                machine.create_task(TaskContract(
                    task_id="t1", project=old.project, repo_root=old.repo_root, goal=old.goal,
                    base_ref=old.base_ref, base_sha=old.base_sha, branch=old.branch, worktree=old.worktree,
                    acceptance_cmd=old.acceptance_cmd, tier=old.tier,
                ))
                machine.transition_task(self.project(), "t1", "running", source="test")

        with patch.object(cli, "_notify_review_verdict") as notify:
            code, _, err = self.review("t1", "approve", during=recreate_mid_review)
        self.assertEqual(code, 1)
        self.assertIn("superseded", err)
        notify.assert_not_called()
        active = self.task("t1")
        self.assertEqual((active.attempt_id, active.state, active.review_rounds, active.last_review_lane),
                         (2, "running", 0, None))
        self.assertEqual(receipt.read_bytes(), receipt_before)
        with self.machine() as machine:
            with self.assertRaises(StaleAttemptError):
                machine.transition_task(self.project(), "t1", "verifying", source="late", expected_attempt_id=1)
        self.assertEqual(self.task("t1").state, "running")


class R2ReviewTupleTests(_GateCase):
    """R2-9: a late old-contract review never shadows a newer valid approval."""

    def test_old_contract_review_returning_late_does_not_shadow(self) -> None:
        _, head = self.ready_tier2("t1")
        cfg = load_config(self.config)
        task = self.task("t1")
        base = self.all_rows("verifications", "t1")[-1]["base_sha"]
        with self.machine() as machine:
            save_critic_review(machine.connection, _bound_review(
                task, cfg, base, head, "changes_requested", fingerprint="0" * 64, round_num=2))
            machine.connection.commit()
        self.assertTrue(self.admit("t1").admitted)
        with self.machine() as machine:  # a later rejection inside the exact tuple still wins
            save_critic_review(machine.connection, _bound_review(task, cfg, base, head, "changes_requested", round_num=3))
            machine.connection.commit()
        self.assertEqual(self.admit("t1").code, "review_not_approved")


class R2LoopTierTests(_GateCase):
    """R2-10: a stored tier edit mid-loop is never masked by the envelope."""

    def test_mid_loop_tier_raise_refuses_merge(self) -> None:
        wt = self.cut("t1", tier=1)
        self.commit(wt, "a.py")
        envelope = SimpleNamespace(
            repo_root=str(self.repo), project=self.project(), wave_branch="wave/loop",
            base_sha=_git(self.repo, "rev-parse", "main"), hook_set_hash="h", isolation="auto",
        )
        arguments = argparse.Namespace(config_path=self.config, db=self.db, state_out=self.state)
        spec = SimpleNamespace(task_id="t1", tier=1, executor="claude", goal="t1", allowed_paths=(),
                               acceptance_cmd="true", depends_on=())
        with self.machine() as machine:
            callbacks = cli._build_loop_callbacks(machine, envelope, arguments)
            verified = callbacks["verify_fn"](spec)
            self.assertTrue(verified["passed"], verified)
            self.assertEqual(self.cli("update", "t1", "--tier", "3")[0], 0)
            ok, message = callbacks["merge_fn"](spec, "wave/loop", candidate=verified)
        self.assertFalse(ok)
        self.assertIn("tier 3 != 1", message)
        self.assertIsNone(self.ref("wave/loop"))


class R2PolicyReloadTests(_GateCase):
    """R2-11: the pre-merge boundary reloads policy and refuses a revoked waiver tier."""

    def test_revoking_waiver_tier_between_candidates_refuses_the_second(self) -> None:
        allow = json.dumps({"review": {"allow_human_waiver_tiers": [1, 2, 3]}})
        revoke = json.dumps({"review": {"allow_human_waiver_tiers": [1, 2]}})
        self.config.write_text(allow, encoding="utf-8")
        revoker = f"printf '%s' {shlex.quote(revoke)} > {shlex.quote(str(self.config))}"
        wt1 = self.cut("t1", acceptance=revoker)
        head1 = self.commit(wt1, "one.py")
        self.assertEqual(self.verify("t1")[0], 0)  # its check revokes the tier once already
        self.config.write_text(allow, encoding="utf-8")
        self.assertEqual(self.review("t1", "approve")[0], 0)
        wt2 = self.cut("t2", tier=3)
        head2 = self.commit(wt2, "two.py")
        self.assertEqual(self.verify("t2")[0], 0)
        self.assertEqual(self.review("t2", "changes_requested")[0], 1)
        self.assertEqual(self.cli("accept", "t2", "--reason", "named checks pass")[0], 0)
        self.assertTrue(self.admit("t2").admitted)

        code, _, err = self.queue("wave/w1", "t1", "t2")
        self.assertEqual(code, 1)
        self.assertIn("waiver policy changed", err)
        self.assertTrue(_git_ok(self.repo, "merge-base", "--is-ancestor", head1, "wave/w1"))
        self.assertFalse(_git_ok(self.repo, "merge-base", "--is-ancestor", head2, "wave/w1"))


class R2NestedRefTests(_GateCase):
    """R2-12: invalid nested refs and slug collisions fail before any mutation."""

    def _queued_worktree(self, wave: str) -> tuple[Path, str]:
        wt = self.cut("t1", tier=1)
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        self.assertEqual(self.queue(wave, "t1")[0], 0)
        queue_wt = self.repo / ".claude" / "worktrees" / f"_queue-{wave.replace('/', '-')}"
        return queue_wt, _git(queue_wt, "rev-parse", "HEAD")

    def test_lock_component_and_slug_collision_leave_worktree_untouched(self) -> None:
        allow = lambda tid, sha: (True, "fixture")  # noqa: E731
        lock_wt, lock_head = self._queued_worktree("wave/sprint.lock-task")
        self.assertEqual(self.queue("wave/a-b", "t1")[0], 0)
        slug_wt = self.repo / ".claude" / "worktrees" / "_queue-wave-a-b"
        cases = (
            ("wave/sprint.lock/task", lock_wt, "wave/sprint.lock-task"),  # invalid .lock component
            ("wave/a/b", slug_wt, "wave/a-b"),                            # valid name, same slug
        )
        for target, existing, owner in cases:
            with self.subTest(target=target):
                head = _git(existing, "rev-parse", "HEAD")
                files = sorted(p.name for p in existing.iterdir())
                with self.assertRaises(MergeQueueError):
                    run_wave_merge_queue(self.repo, wave_branch=target, base_ref="main", reset=True,
                                         task_candidates=[("t1", lock_head, None)], admission_fn=allow)
                self.assertTrue(existing.is_dir())
                self.assertEqual(_git(existing, "rev-parse", "HEAD"), head)
                self.assertEqual(sorted(p.name for p in existing.iterdir()), files)
                self.assertEqual(_git(existing, "symbolic-ref", "--short", "HEAD"), owner)
                self.assertIsNone(self.ref(target))


class _McpGateBase(McpTestCase):
    """Shared helpers for gate tests driven through the real MCP server (no tests of its own)."""

    def setUp(self) -> None:
        super().setUp()
        self.repo = self.make_repo()

    def dispatch(self, tier: int = 2) -> Path:
        task = self.dispatch_task(self.repo, tier=tier)["task"]
        worktree = Path(task["worktree"])
        self.commit_change(worktree, "src/helper.py")
        return worktree

    def critic(self, *, during=None):
        def review(task, **kwargs):
            if during is not None:
                during()
            return self.critic_report(task, kwargs)

        return patch.object(mcp_server, "run_critic_review", side_effect=review)

    def task_row(self):
        with self.server._machine() as machine:
            return machine.get_task("demo-repo", "task-one")


class R2McpGateTests(_McpGateBase):
    """R2-4, R2-6, R2-13 through the real MCP gate."""

    def test_complete_gates_are_decided_by_admission(self) -> None:
        self.dispatch(tier=1)
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "allow_dirty": True})
        self.assertFalse(is_error, payload)
        self.assertTrue(payload["stage1"]["passed"])
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["admission"]["code"], "relaxed_checks")
        self.assertNotEqual(payload["state"], "ready_to_merge")
        payload, _ = self.call("pitloop_gate", {"task_id": "task-one"})
        self.assertTrue(payload["passed"], payload)
        self.assertEqual(payload["state"], "ready_to_merge")

    def test_sequential_and_parallel_review_with_relaxed_stage1_do_not_pass(self) -> None:
        self.dispatch()
        for parallel in (False, True):
            with self.subTest(parallel=parallel), self.critic():
                payload, is_error = self.call("pitloop_gate", {
                    "task_id": "task-one", "run_review": True, "parallel_review": parallel, "allow_dirty": True,
                })
                self.assertFalse(is_error, payload)
                self.assertEqual(payload["stage2"]["verdict"], "approve")
                self.assertFalse(payload["passed"])
                self.assertNotEqual(payload["state"], "ready_to_merge")
        payload, _ = self.call("pitloop_gate", {"task_id": "task-one"})  # verify-only keeps Stage 1 semantics
        self.assertTrue(payload["passed"], payload)

    def test_late_amendment_during_review_fails_the_gate(self) -> None:
        self.dispatch()

        def amend() -> None:
            with self.server._machine() as machine:
                machine.amend_task_contract("demo-repo", "task-one", reason="late change", acceptance_cmd="true")

        with self.critic(during=amend):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        # The old-contract review is never published, but the gate reports a structured result.
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertFalse(payload["stage2"]["passed"])
        self.assertEqual(payload["stage2"]["admission"]["code"], "contract_changed")
        self.assertFalse(payload["passed"])
        self.assertFalse(payload["admission"]["admitted"])
        self.assertNotEqual(self.task_row().state, "ready_to_merge")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM critic_reviews WHERE COALESCE(superseded, 0) = 0"), [(0,)])
        with self.critic():  # a fresh gate under the amended contract still works
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        self.assertTrue(payload["passed"], payload)

    def test_receipt_failure_in_sequential_and_parallel_gates(self) -> None:
        worktree = self.dispatch()
        receipt = worktree.parent / "task-one.receipt.json"
        receipt.mkdir()
        for parallel in (False, True):
            with self.subTest(parallel=parallel), self.critic():
                payload, is_error = self.call("pitloop_gate", {
                    "task_id": "task-one", "run_review": True, "parallel_review": parallel,
                })
                self.assertTrue(is_error, payload)
                self.assertNotEqual(self.task_row().state, "ready_to_merge")
                latest = self.rows("SELECT pending FROM verifications ORDER BY verification_id DESC LIMIT 1")
                self.assertEqual(latest, [(2,)])
                self.assertEqual(self.rows("SELECT COUNT(*) FROM critic_reviews WHERE pending = 0"), [(0,)])

    def test_failed_redispatch_restores_acceptance_evidence(self) -> None:
        worktree = self.dispatch()
        head = git(worktree, "rev-parse", "HEAD")
        with self.server._machine() as machine:
            machine.record_accepted_event("demo-repo", "task-one", reason="named checks pass", head_sha=head,
                                          contract_fingerprint="c" * 64)
            machine.transition_task("demo-repo", "task-one", "archived", source="test")
        remove_worktree(self.repo, worktree, branch="pitloop/task-one", base_ref="HEAD", force=True, delete_branch=True)
        snapshot = self.rows("SELECT event_id, superseded FROM task_events WHERE source = 'accepted'")
        waivers = self.rows("SELECT waiver_id, superseded, pending FROM waivers")
        with patch.object(mcp_server.TaskStateMachine, "publish_state", side_effect=RuntimeError("publish failed")):
            payload, is_error = self.call(
                "pitloop_dispatch", {"task_id": "task-one", "repo": str(self.repo), "goal": "again", "executor": "codex"})
        self.assertTrue(is_error)
        self.assertEqual(self.rows("SELECT event_id, superseded FROM task_events WHERE source = 'accepted'"), snapshot)
        self.assertEqual(self.rows("SELECT waiver_id, superseded, pending FROM waivers"), waivers)
        with contextlib.closing(__import__("sqlite3").connect(self.db)) as conn:
            self.assertTrue(is_task_accepted_for_head(conn, "demo-repo", "task-one", head))


def git(repo: Path, *args: str) -> str:
    return _git(repo, *args)


class R2LaunchAttemptTests(_GateCase):
    """R2-14: the real launch-plan path carries the recreated attempt."""

    def test_run_dry_run_plan_carries_attempt_two(self) -> None:
        wt = self.cut("t1", start=False)
        old = self.task("t1")
        with self.machine() as machine:
            machine.transition_task(self.project(), "t1", "archived", source="test")
            machine.create_task(TaskContract(
                task_id="t1", project=old.project, repo_root=old.repo_root, goal=old.goal,
                base_ref=old.base_ref, base_sha=old.base_sha, branch=old.branch, worktree=old.worktree,
                acceptance_cmd=old.acceptance_cmd, tier=old.tier,
            ))
        with patch.dict(os.environ, {"OCX_ATTEMPT_ID": "1"}):
            code, out, err = self.cli("run", "t1", "--dry-run", "--json", "--executor", "claude")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["attempt_id"], "2")
        from ocx.adapters import get_adapter
        from ocx.contracts import build_contract

        contract = build_contract(task_id="t1", project=old.project, repo_root=old.repo_root, goal=old.goal,
                                  branch=old.branch, worktree=str(wt), acceptance_cmd="true", tier=2)
        for executor in ("claude", "codex", "agy", "gemini"):
            with self.subTest(executor=executor):
                plan = get_adapter(executor).build_launch_plan(contract, prompt_text="x", attempt_id=2)
                self.assertEqual(plan.env["OCX_ATTEMPT_ID"], "2")


class R2SharedStage1Tests(_GateCase):
    """R2-15: review prerequisites and admission share one Stage 1 rule."""

    def test_prerequisite_and_admission_agree_and_never_weaken(self) -> None:
        wt = self.cut("t1")
        head = self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1", "--allow-dirty")[0], 0)
        cfg = load_config(self.config)
        task = self.task("t1")
        fp = contract_fingerprint_for_task(task, cfg)
        with self.machine() as machine:
            problem, _ = stage1_evidence_problem(machine.connection, project=self.project(), task_id="t1",
                                                 attempt_id=1, head_sha=head, contract_fingerprint=fp)
            bare = check_stage1_prerequisite(machine.connection, project=self.project(), task_id="t1", head_sha=head)
            full = check_stage1_prerequisite(machine.connection, project=self.project(), task_id="t1", head_sha=head,
                                             attempt_id=1, contract_fingerprint=fp)
        self.assertEqual(problem[0], "relaxed_checks")
        self.assertEqual(self.admit("t1").code, "relaxed_checks")
        for result in (bare, full):
            self.assertFalse(result.ok)
            self.assertIn("relaxed_checks", result.reason)
        self.assertEqual(self.verify("t1")[0], 0)
        with self.machine() as machine:
            self.assertTrue(check_stage1_prerequisite(
                machine.connection, project=self.project(), task_id="t1", head_sha=head).ok)
        # A pending row behaves as absent (R3-8: behavioural, not a constant check).
        row_id = self.live_rows("verifications", "t1")[-1]["verification_id"]
        with self.machine() as machine:
            set_evidence_state(machine.connection, "verifications", "verification_id", row_id, PENDING)
            machine.connection.commit()
            pending = check_stage1_prerequisite(machine.connection, project=self.project(), task_id="t1",
                                                head_sha=head)
        self.assertFalse(pending.ok)
        self.assertIn("evidence_pending", pending.reason)
        self.assertEqual(self.admit("t1").code, "evidence_pending")


# ---------------------------------------------------------------------------------------------
# Round 3 regressions (R3-1 .. R3-8).
# ---------------------------------------------------------------------------------------------

from ocx.admission import set_evidence_state  # noqa: E402
from ocx.state_machine import StaleContractError  # noqa: E402


def _recreate(machine, old, *, start: bool = True) -> None:
    """Archive the task and create attempt N+1 with the same terms (what a re-dispatch does)."""
    machine.transition_task(old.project, old.task_id, "archived", source="test")
    machine.create_task(TaskContract(
        task_id=old.task_id, project=old.project, repo_root=old.repo_root, goal=old.goal,
        base_ref=old.base_ref, base_sha=old.base_sha, branch=old.branch, worktree=old.worktree,
        acceptance_cmd=old.acceptance_cmd, tier=old.tier, allowed_paths=tuple(old.allowed_paths or ()),
    ))
    if start:
        machine.transition_task(old.project, old.task_id, "running", source="test")


class R3BranchAndHeadTests(_GateCase):
    """R3-1: the branch ref is always resolved; the worktree HEAD is an extra check."""

    def test_head_moving_during_review_fails_the_gate(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        code, payload, err = self.review("t1", "approve", during=lambda: self.commit(wt, "late.py"))
        self.assertEqual(code, 1, err)
        self.assertEqual(payload["verdict"], "approve")
        self.assertFalse(payload["passed"])
        self.assertFalse(payload["admission"]["admitted"])
        self.assertNotEqual(self.task("t1").state, "ready_to_merge")

    def test_detached_worktree_head_differs_from_branch(self) -> None:
        wt = self.cut("t1")
        head = self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)

        def detach_and_commit() -> None:
            _git(wt, "checkout", "-q", "--detach")
            self.commit(wt, "detached.py")

        code, payload, err = self.review("t1", "approve", during=detach_and_commit)
        self.assertEqual(code, 1, err)
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["admission"]["code"], "worktree_drift")
        self.assertEqual(self.ref("pitloop/t1"), head)  # the branch itself never moved
        self.assertNotEqual(self.task("t1").state, "ready_to_merge")

    def test_worktree_head_never_replaces_branch_resolution(self) -> None:
        wt, head = self.ready_tier2("t1")
        self.assertTrue(self.admit("t1").admitted)
        with self.machine() as machine:
            task = machine.get_task(self.project(), "t1")
            fp = contract_fingerprint_for_task(task, load_config(self.config))
            moved = admit_candidate(machine.connection, task, head, repo_root=self.repo, contract_fingerprint=fp,
                                    worktree_head_sha="0" * 40)
            self.assertEqual(moved.code, "worktree_drift")
            main_sha = _git(self.repo, "rev-parse", "main")
            _git(self.repo, "update-ref", "refs/heads/pitloop/t1", main_sha)  # branch moves; HEAD claim unchanged
            pinned = admit_candidate(machine.connection, task, head, repo_root=self.repo, contract_fingerprint=fp,
                                     worktree_head_sha=head)
            self.assertEqual(pinned.code, "branch_drift")
            _git(self.repo, "update-ref", "-d", "refs/heads/pitloop/t1")
            missing = admit_candidate(machine.connection, task, head, repo_root=self.repo, contract_fingerprint=fp,
                                      worktree_head_sha=head)
            self.assertEqual(missing.code, "branch_unresolvable")
        self.assertIsNotNone(wt)


class R3ContractBoundPublicationTests(_GateCase):
    """R3-2: publication is bound to the attempt AND the contract the run captured."""

    def test_tier_raise_during_verification_rejects_the_stale_run(self) -> None:
        wt = self.cut("t1", tier=1)
        self.commit(wt, "a.py")
        receipt = wt.parent / "t1.receipt.json"
        real = cli.run_verification

        def raise_tier_mid_run(task, **kwargs):
            report = real(task, **kwargs)
            with self.machine() as machine:
                machine.amend_task_contract(self.project(), "t1", reason="raise tier", tier=3)
            return report

        with patch.object(cli, "run_verification", side_effect=raise_tier_mid_run):
            code, _, err = self.verify("t1")
        self.assertNotEqual(code, 0)
        self.assertIn("contract changed", err)
        task = self.task("t1")
        self.assertEqual((task.tier, task.state == "ready_to_merge"), (3, False))
        self.assertFalse(receipt.exists())
        self.assertEqual(self.live_rows("verifications", "t1"), [])
        self.assertEqual(self.admit("t1").code, "no_verification")

    def test_old_contract_review_finishing_after_new_contract_review(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        receipt = wt.parent / "t1.receipt.json"
        after_new: dict = {}

        def new_contract_cycle() -> None:
            with self.machine() as machine:
                machine.amend_task_contract(self.project(), "t1", reason="tighten", acceptance_cmd="true && true")
            self.assertEqual(self.verify("t1")[0], 0)
            code, payload, err = self.review("t1", "approve")
            self.assertEqual(code, 0, err)
            task = self.task("t1")
            after_new.update(state=task.state, rounds=task.review_rounds, lane=task.last_review_lane,
                             receipt=receipt.read_bytes())

        code, _, err = self.review("t1", "approve", during=new_contract_cycle)
        self.assertEqual(code, 1, err)
        self.assertIn("contract changed", err)
        task = self.task("t1")
        self.assertEqual(after_new["state"], "ready_to_merge")
        self.assertEqual((task.state, task.review_rounds, task.last_review_lane),
                         (after_new["state"], after_new["rounds"], after_new["lane"]))
        self.assertEqual(receipt.read_bytes(), after_new["receipt"])
        self.assertEqual(len(self.live_rows("critic_reviews", "t1")), 1)
        self.assertTrue(self.admit("t1").admitted)

    def _lock_rows(self, task_id: str) -> list[tuple]:
        with self.machine() as machine:
            return machine.connection.execute(
                "SELECT owner FROM mcp_review_locks WHERE project = ? AND task_id = ?", (self.project(), task_id),
            ).fetchall()

    def test_amend_between_lock_acquisition_and_task_capture_cannot_adopt_new_contract(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        receipt = wt.parent / "t1.receipt.json"
        after_new: dict = {}
        real_acquire = cli.acquire_review_admission_lock
        fired: list[bool] = []

        def acquire_then_amend(conn, project, task_id, **kwargs):
            owner = real_acquire(conn, project, task_id, **kwargs)
            if fired:  # only the revoked review's own acquisition is hooked
                return owner
            fired.append(True)
            # Between lock acquisition and task capture: amend (revokes the row), verify, review anew.
            with self.machine() as machine:
                machine.amend_task_contract(self.project(), "t1", reason="tighten", acceptance_cmd="true && true")
            self.assertEqual(self.verify("t1")[0], 0)
            code, _, err = self.review("t1", "approve")
            self.assertEqual(code, 0, err)
            task = self.task("t1")
            after_new.update(state=task.state, rounds=task.review_rounds, lane=task.last_review_lane,
                             receipt=receipt.read_bytes())
            return owner

        critic_calls: list[bool] = []
        with patch.object(cli, "acquire_review_admission_lock", acquire_then_amend):
            code, _, err = self.review("t1", "approve", during=lambda: critic_calls.append(True))
        self.assertEqual(code, 1, err)
        self.assertIn("contract changed", err)
        self.assertTrue(fired)
        self.assertEqual(critic_calls, [])  # the revoked holder never spawned a critic
        task = self.task("t1")
        self.assertEqual(after_new["state"], "ready_to_merge")
        self.assertEqual((task.state, task.review_rounds, task.last_review_lane),
                         (after_new["state"], after_new["rounds"], after_new["lane"]))  # no reviewer claimed
        self.assertEqual(receipt.read_bytes(), after_new["receipt"])
        self.assertEqual(len(self.live_rows("critic_reviews", "t1")), 1)
        self.assertEqual(self._lock_rows("t1"), [])  # nobody's row left behind, none deleted early
        self.assertTrue(self.admit("t1").admitted)

    def test_revoked_lock_holder_fails_closed_even_when_contract_reverts(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        critic_calls: list[bool] = []

        def amend_away_and_back() -> None:
            critic_calls.append(True)
            with self.machine() as machine:
                machine.amend_task_contract(self.project(), "t1", reason="away", acceptance_cmd="true && true")
                machine.amend_task_contract(self.project(), "t1", reason="back", acceptance_cmd="true")
            self.assertEqual(self.verify("t1")[0], 0)

        code, _, err = self.review("t1", "approve", during=amend_away_and_back)
        self.assertEqual(code, 1, err)  # A -> B -> A: same text, but this holder's admission was revoked
        self.assertIn("contract changed", err)
        self.assertNotEqual(self.task("t1").state, "ready_to_merge")
        self.assertEqual(self.live_rows("critic_reviews", "t1"), [])
        self.assertEqual(self._lock_rows("t1"), [])

    def test_transition_contract_guard_runs_under_the_write_lock(self) -> None:
        self.cut("t1")
        with self.machine() as machine:
            with self.assertRaises(StaleContractError):
                machine.transition_task(self.project(), "t1", "verifying", source="late",
                                        expected_attempt_id=1, contract_guard=lambda current: False)
            self.assertEqual(machine.get_task(self.project(), "t1").state, "running")
            written: list = []
            machine.transition_task(self.project(), "t1", "verifying", source="ok", expected_attempt_id=1,
                                    contract_guard=lambda current: True,
                                    before_commit=lambda current: written.append(current.state))
            self.assertEqual(written, ["running"])


class R3StrictnessTests(_GateCase):
    """R3-4 and R3-5: effective review strictness is persisted, enforced, and chosen consistently."""

    def strictness(self, task_id: str) -> list[tuple]:
        return [(r["require_coverage"], r["enforce_opposite_vendor"], r["review_mode"])
                for r in self.all_rows("critic_reviews", task_id)]

    def test_cli_flags_are_persisted_as_effective_strictness(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        # The CLI is strict by default (like MCP and the loop); an explicit opt-out is persisted.
        self.assertEqual(self.review("t1", "approve", "--allow-same-vendor")[0], 0)
        self.assertEqual(self.strictness("t1"), [(1, 0, "full")])
        self.config.write_text(json.dumps({"review": {"require_coverage": True}}), encoding="utf-8")
        wt2 = self.cut("t2")
        self.commit(wt2, "b.py")
        self.assertEqual(self.verify("t2")[0], 0)
        # A config-demanded rule cannot be opted out of: coverage stays on.
        self.assertEqual(self.review("t2", "approve", "--allow-same-vendor", "--no-require-coverage")[0], 0)
        self.assertEqual(self.strictness("t2"), [(1, 0, "full")])
        self.assertTrue(self.admit("t2").admitted)
        wt3 = self.cut("t3")
        self.commit(wt3, "c.py")
        self.assertEqual(self.verify("t3")[0], 0)
        self.assertEqual(self.review("t3", "approve")[0], 0)
        self.assertEqual(self.strictness("t3"), [(1, 1, "full")])

    def test_weaker_review_never_satisfies_a_stricter_contract(self) -> None:
        self.config.write_text(json.dumps({"review": {"require_coverage": True}}), encoding="utf-8")
        wt = self.cut("t1")
        head = self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        cfg = load_config(self.config)
        task = self.task("t1")
        base = self.all_rows("verifications", "t1")[-1]["base_sha"]
        with self.machine() as machine:
            save_critic_review(machine.connection, _bound_review(task, cfg, base, head, "approve"),
                               strictness=(False, False))
            machine.connection.commit()
        decision = self.admit("t1")
        self.assertEqual(decision.code, "review_range_mismatch")
        self.assertIn("require_coverage", decision.reason)

    def test_delta_chain_member_weaker_than_contract_refuses(self) -> None:
        self.config.write_text(json.dumps({"review": {"require_coverage": True}}), encoding="utf-8")
        wt = self.cut("t1")
        head_a = self.commit(wt, "a.py")
        head_b = self.commit(wt, "b.py")
        self.assertEqual(self.verify("t1")[0], 0)
        cfg = load_config(self.config)
        task = self.task("t1")
        base = self.all_rows("verifications", "t1")[-1]["base_sha"]
        with self.machine() as machine:
            save_critic_review(machine.connection, _bound_review(task, cfg, base, head_a, "changes_requested"),
                               strictness=(False, False))
            save_critic_review(machine.connection, _bound_review(
                task, cfg, base, head_b, "approve", review_mode="delta", prior_head_sha=head_a, round_num=2),
                strictness=(True, False))
            machine.connection.commit()
        decision = self.admit("t1")
        self.assertEqual(decision.code, "review_range_mismatch")
        self.assertIn("require_coverage", decision.reason)

    def test_cli_tightening_between_rounds_falls_back_to_full_review(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        # Round 1 opted out of coverage; the strict default round 2 cannot build a delta on it.
        self.assertEqual(self.review("t1", "changes_requested", "--no-require-coverage")[0], 1)
        self.commit(wt, "a.py", "X = 2\n")
        self.assertEqual(self.verify("t1")[0], 0)
        code, payload, err = self.review("t1", "approve")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["review_mode"], "full")
        self.assertEqual(self.strictness("t1")[-1], (1, 1, "full"))
        self.assertTrue(self.admit("t1").admitted)

    def test_config_tightening_between_rounds_falls_back_to_full_review(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        self.assertEqual(self.review("t1", "changes_requested")[0], 1)
        self.config.write_text(json.dumps({"review": {"require_coverage": True}}), encoding="utf-8")
        self.commit(wt, "a.py", "X = 2\n")
        self.assertEqual(self.verify("t1")[0], 0)
        code, payload, err = self.review("t1", "approve")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["review_mode"], "full")
        self.assertTrue(self.admit("t1").admitted)

    def test_qualifying_prior_review_still_allows_a_delta(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        self.assertEqual(self.review("t1", "changes_requested", "--require-coverage")[0], 1)
        self.commit(wt, "a.py", "X = 2\n")
        self.assertEqual(self.verify("t1")[0], 0)
        code, payload, err = self.review("t1", "approve", "--require-coverage")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["review_mode"], "delta")
        self.assertTrue(self.admit("t1").admitted)


class R3PrerequisiteConfigTests(_GateCase):
    """R3-6 and R3-8: the prerequisite trusts the current configuration, never a run's record."""

    def test_tightened_config_refuses_on_both_prerequisite_paths(self) -> None:
        wt = self.cut("t1")
        head = self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        with self.machine() as machine:
            self.assertTrue(check_stage1_prerequisite(
                machine.connection, project=self.project(), task_id="t1", head_sha=head).ok)
        self.config.write_text(json.dumps({"review": {"require_coverage": True}}), encoding="utf-8")
        cfg = load_config(self.config)
        task = self.task("t1")
        with self.machine() as machine:
            explicit = check_stage1_prerequisite(
                machine.connection, project=self.project(), task_id="t1", head_sha=head,
                attempt_id=task.attempt_id, contract_fingerprint=contract_fingerprint_for_task(task, cfg))
            omitted = check_stage1_prerequisite(machine.connection, project=self.project(), task_id="t1",
                                                head_sha=head)
            given = check_stage1_prerequisite(machine.connection, project=self.project(), task_id="t1",
                                              head_sha=head, cfg=cfg)
        for result in (explicit, omitted, given):
            self.assertFalse(result.ok)
            self.assertIn("verification_contract_mismatch", result.reason)

    def test_pending_verification_row_is_not_a_prerequisite(self) -> None:
        wt = self.cut("t1")
        head = self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        row_id = self.live_rows("verifications", "t1")[-1]["verification_id"]
        with self.machine() as machine:
            set_evidence_state(machine.connection, "verifications", "verification_id", row_id, PENDING)
            machine.connection.commit()
            pending = check_stage1_prerequisite(
                machine.connection, project=self.project(), task_id="t1", head_sha=head)
            published_view = check_stage1_prerequisite(
                machine.connection, project=self.project(), task_id="t1", head_sha=head,
                assume_published=(("verifications", row_id),))
        self.assertFalse(pending.ok)
        self.assertIn("evidence_pending", pending.reason)
        self.assertTrue(published_view.ok, published_view)


class R3AmendTierTests(_GateCase):
    """R3-7: amend supports --tier with the shared supersession rule."""

    def test_tier_only_amendment_supersedes_and_reopens(self) -> None:
        wt, head = self.ready_tier2("t1")
        code, out, err = self.cli("amend", "t1", "--tier", "3", "--reason", "raise risk", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual((payload["amendment"]["before"]["tier"], payload["amendment"]["after"]["tier"]), (2, 3))
        task = self.task("t1")
        self.assertEqual((task.tier, task.state), (3, "running"))
        for table in ("verifications", "critic_reviews"):
            self.assertEqual(self.live_rows(table, "t1"), [], table)
        sidecar = json.loads((wt.parent / "t1.ocx.json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["tier"], 3)
        self.assertEqual(self.admit("t1").code, "no_verification")
        self.assertIsNotNone(head)

    def test_invalid_tier_is_refused(self) -> None:
        self.cut("t1")
        with self.assertRaises(SystemExit):
            self.cli("amend", "t1", "--tier", "4", "--reason", "bad")
        with self.machine() as machine:
            for bad in (0, 4, "2", True):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    machine.amend_task_contract(self.project(), "t1", reason="bad", tier=bad)
        self.assertEqual(self.task("t1").tier, 2)


class R3McpGateTests(_McpGateBase):
    """R3-1, R3-3, R3-4 through the real MCP gate."""

    def recreate(self) -> None:
        with self.server._machine() as machine:
            _recreate(machine, machine.get_task("demo-repo", "task-one"))

    def attempt_two_untouched(self) -> None:
        task = self.task_row()
        self.assertEqual((task.attempt_id, task.state, task.review_rounds), (2, "running", 0))
        self.assertEqual(self.rows(
            "SELECT COUNT(*) FROM verifications WHERE attempt_id = 2"), [(0,)])
        self.assertEqual(self.rows(
            "SELECT COUNT(*) FROM critic_reviews WHERE attempt_id = 2"), [(0,)])

    def test_recreated_during_parallel_verification(self) -> None:
        worktree = self.dispatch()
        receipt = worktree.parent / "task-one.receipt.json"
        real = mcp_server.run_verification
        calls: list = []

        def verify(task, **kwargs):
            calls.append(1)
            report = real(task, **kwargs)
            if len(calls) == 2:  # the full run in the worker, after the fast checks
                self.recreate()
            return report

        with self.critic(), patch.object(mcp_server, "run_verification", side_effect=verify):
            payload, is_error = self.call("pitloop_gate", {
                "task_id": "task-one", "run_review": True, "parallel_review": True})
        self.assertTrue(is_error, payload)
        self.assertEqual(len(calls), 2)
        self.attempt_two_untouched()
        self.assertFalse(receipt.exists())

    def test_recreated_during_critic_exception(self) -> None:
        self.dispatch()

        def review(task, **kwargs):
            self.recreate()
            raise RuntimeError("critic crashed")

        for parallel in (False, True):
            with self.subTest(parallel=parallel):
                if parallel:
                    self.recreate_fresh()
                with patch.object(mcp_server, "run_critic_review", side_effect=review):
                    payload, is_error = self.call("pitloop_gate", {
                        "task_id": "task-one", "run_review": True, "parallel_review": parallel})
                self.assertTrue(is_error, payload)
                task = self.task_row()
                self.assertEqual(task.state, "running")  # recovery never touched the new attempt
                self.assertEqual(task.review_rounds, 0)

    def recreate_fresh(self) -> None:
        with self.server._machine() as machine:
            task = machine.get_task("demo-repo", "task-one")
            if task.state != "running":
                machine.transition_task("demo-repo", "task-one", "running", source="test")

    def test_head_moving_during_mcp_review_fails(self) -> None:
        worktree = self.dispatch()
        with self.critic(during=lambda: self.commit_change(worktree, "src/late.py")):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        self.assertFalse(payload["passed"])
        self.assertNotEqual(self.task_row().state, "ready_to_merge")

    def test_detached_mcp_worktree_fails(self) -> None:
        worktree = self.dispatch()

        def detach() -> None:
            git(worktree, "checkout", "-q", "--detach")
            self.commit_change(worktree, "src/detached.py")

        with self.critic(during=detach):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        self.assertFalse(payload["passed"])
        self.assertNotEqual(self.task_row().state, "ready_to_merge")

    def test_mcp_reviews_record_full_strictness(self) -> None:
        self.dispatch()
        with self.critic():
            payload, _ = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertTrue(payload["passed"], payload)
        self.assertEqual(self.rows("SELECT require_coverage, enforce_opposite_vendor FROM critic_reviews"), [(1, 1)])


# ---------------------------------------------------------------------------------------------
# Round 4 regressions (R3 review items 1-5): the publication and reporting boundary.
# ---------------------------------------------------------------------------------------------

from ocx.state_machine import InvalidTransitionError  # noqa: E402

_TIGHTEN = json.dumps({"review": {"require_coverage": True}})


class R4PolicyReloadAtPublicationTests(_GateCase):
    """Item 1: the guard re-reads authoritative config; a policy tightened mid-run retires the run."""

    def test_config_tightened_during_verification(self) -> None:
        wt = self.cut("t1", tier=1)
        self.commit(wt, "a.py")
        receipt = wt.parent / "t1.receipt.json"
        real = cli.run_verification

        def tighten_mid_run(task, **kwargs):
            report = real(task, **kwargs)
            self.config.write_text(_TIGHTEN, encoding="utf-8")
            return report

        with patch.object(cli, "run_verification", side_effect=tighten_mid_run):
            code, _, err = self.verify("t1")
        self.assertNotEqual(code, 0)
        self.assertIn("contract changed", err)
        self.assertFalse(receipt.exists())
        self.assertNotEqual(self.task("t1").state, "ready_to_merge")
        self.assertEqual(self.live_rows("verifications", "t1"), [])

    def test_config_tightened_during_review(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        receipt = wt.parent / "t1.receipt.json"
        before = receipt.read_bytes()
        rounds = self.task("t1").review_rounds
        code, payload, err = self.review(
            "t1", "approve", during=lambda: self.config.write_text(_TIGHTEN, encoding="utf-8"))
        self.assertEqual(code, 1, err)
        self.assertEqual(payload["verdict"], "approve")
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["admission"]["code"], "contract_changed")
        self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual(self.task("t1").review_rounds, rounds)
        self.assertEqual(self.live_rows("critic_reviews", "t1"), [])

    def test_loop_publication_rereads_config(self) -> None:
        wt = self.cut("t2", tier=1)
        self.commit(wt, "a.py")
        envelope = SimpleNamespace(
            repo_root=str(self.repo), project=self.project(), wave_branch="wave/loop",
            base_sha=_git(self.repo, "rev-parse", "main"), hook_set_hash="h", isolation="auto",
        )
        arguments = argparse.Namespace(config_path=self.config, db=self.db, state_out=self.state)
        spec = SimpleNamespace(task_id="t2", tier=1, executor="claude", goal="t2", allowed_paths=(),
                               acceptance_cmd="true", depends_on=())
        real = cli.run_verification

        def tighten_mid_run(task, **kwargs):
            report = real(task, **kwargs)
            self.config.write_text(_TIGHTEN, encoding="utf-8")
            return report

        with self.machine() as machine, patch.object(cli, "run_verification", side_effect=tighten_mid_run):
            result = cli._build_loop_callbacks(machine, envelope, arguments)["verify_fn"](spec)
        self.assertFalse(result["passed"])
        self.assertNotEqual(self.task("t2").state, "ready_to_merge")
        self.assertEqual(self.live_rows("verifications", "t2"), [])


class R4StagedReceiptTests(_GateCase):
    """Item 3: legality is checked before the receipt is written; a failed commit restores it."""

    def test_archiving_during_review_never_replaces_the_receipt(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        receipt = wt.parent / "t1.receipt.json"
        before = receipt.read_bytes()

        def archive() -> None:
            with self.machine() as machine:
                machine.transition_task(self.project(), "t1", "archived", source="test")

        code, _, err = self.review("t1", "approve", during=archive)
        self.assertNotEqual(code, 0)
        self.assertIn("Illegal transition: archived -> ready_to_merge", err)  # InvalidTransitionError
        self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual(self.task("t1").state, "archived")
        # A current-contract failure keeps the row as a durable blocking result (not retired).
        self.assertEqual([(r["pending"], r["superseded"]) for r in self.all_rows("critic_reviews", "t1")], [(2, 0)])

    def test_before_commit_never_runs_for_an_illegal_or_skipped_transition(self) -> None:
        self.cut("t1")
        calls: list = []
        with self.machine() as machine:
            machine.transition_task(self.project(), "t1", "archived", source="test")
            with self.assertRaises(InvalidTransitionError):
                machine.transition_task(self.project(), "t1", "ready_to_merge", source="late",
                                        before_commit=lambda current: calls.append("receipt"))
            with self.assertRaises(InvalidTransitionError):
                machine.transition_task(self.project(), "t1", "archived", source="late",
                                        expected_from_states=("running",),
                                        before_commit=lambda current: calls.append("receipt"))
        self.assertEqual(calls, [])

    def test_failed_commit_after_receipt_write_restores_previous_bytes(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        receipt = wt.parent / "t1.receipt.json"
        sidecar = wt.parent / "t1.receipt.json.sha256"
        before = (receipt.read_bytes(), sidecar.read_bytes())
        row_id = _pending_copy(self, "t1")
        _block_publication(self, row_id)  # a real SQLite failure after the receipt write
        writes: list = []
        real = cli._write_receipt_atomic

        def recording_write(path, **kwargs):
            result = real(path, **kwargs)
            writes.append(json.loads(Path(path).read_text(encoding="utf-8"))["verify"]["verification_id"])
            return result

        task = self.task("t1")
        with self.machine() as machine, patch.object(cli, "_write_receipt_atomic", side_effect=recording_write):
            with self.assertRaises(sqlite3.DatabaseError):
                cli._publish_gate_evidence(
                    machine, task, evidence=("verifications", "verification_id", row_id),
                    receipt_target=receipt, section="verify", section_payload={"verification_id": row_id},
                    to_state=task.state, source="test", reason="test", command="test",
                    contract_fp=contract_fingerprint_for_task(task, load_config(self.config)),
                    config_path=self.config,
                )
        self.assertEqual(writes, [row_id])  # the receipt write really happened
        self.assertEqual((receipt.read_bytes(), sidecar.read_bytes()), before)
        row = [r for r in self.all_rows("verifications", "t1") if r["verification_id"] == row_id][0]
        self.assertEqual((row["pending"], row["superseded"]), (2, 0))  # durable, blocking
        self.assertEqual(self.admit("t1").code, "evidence_pending")

class R4BoundReportingTests(_GateCase):
    """Item 5: CLI reporting is bound to the run's captured attempt and contract."""

    def _recreate_after_publication(self):
        real = cli._publish_gate_evidence

        def publish_then_recreate(machine, task, **kwargs):
            updated = real(machine, task, **kwargs)
            with self.machine() as other:
                _recreate(other, other.get_task(task.project, task.task_id))
            return updated

        return patch.object(cli, "_publish_gate_evidence", side_effect=publish_then_recreate)

    def test_review_report_after_recreation_refuses(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        with self._recreate_after_publication():
            code, payload, err = self.review("t1", "approve")
        self.assertEqual(code, 1, err)
        self.assertEqual(payload["verdict"], "approve")
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["admission"]["code"], "attempt_mismatch")
        self.assertEqual(self.task("t1").attempt_id, 2)

    def test_tier1_verify_report_after_recreation_refuses(self) -> None:
        wt = self.cut("t1", tier=1)
        self.commit(wt, "a.py")
        with self._recreate_after_publication():
            code, payload, err = self.verify("t1")
        self.assertEqual(payload["admission"]["code"], "attempt_mismatch")
        self.assertFalse(payload["admission"]["admitted"])

    def test_snapshot_rejects_contract_change_before_reading_evidence(self) -> None:
        _, head = self.ready_tier2("t1")
        task = self.task("t1")
        cfg = load_config(self.config)
        fp = contract_fingerprint_for_task(task, cfg)
        with self.machine() as machine:
            self.assertTrue(cli._admission_snapshot(machine, task, cfg, head)["admitted"])
            machine.amend_task_contract(self.project(), "t1", reason="change", acceptance_cmd="true && true")
            stale = cli._admission_snapshot(machine, task, cfg, head, expected_contract_fingerprint=fp)
        self.assertEqual(stale["code"], "contract_mismatch")


class R4McpLifecycleTests(_McpGateBase):
    """Item 2: every MCP lifecycle transition carries the original attempt and contract."""

    def test_recreated_during_parallel_fast_checks(self) -> None:
        worktree = self.dispatch()
        real = mcp_server.run_verification
        calls: list = []

        def verify(task, **kwargs):
            calls.append(1)
            report = real(task, **kwargs)
            if len(calls) == 1:  # the fast checks, before the gate enters reviewing
                with self.server._machine() as machine:
                    _recreate(machine, machine.get_task("demo-repo", "task-one"))
            return report

        with self.critic() as critic, patch.object(mcp_server, "run_verification", side_effect=verify):
            payload, is_error = self.call("pitloop_gate", {
                "task_id": "task-one", "run_review": True, "parallel_review": True})
        self.assertTrue(is_error, payload)
        self.assertEqual(len(calls), 1)  # neither acceptance nor the critic ran
        critic.assert_not_called()
        task = self.task_row()
        self.assertEqual((task.attempt_id, task.state, task.review_rounds), (2, "running", 0))
        self.assertFalse((worktree.parent / "task-one.receipt.json").exists())

    def test_amended_during_critic_exception_is_untouched(self) -> None:
        self.dispatch()

        amendments = iter(("true", "true && true"))

        def review(task, **kwargs):
            with self.server._machine() as machine:
                machine.amend_task_contract("demo-repo", "task-one", reason="amend",
                                            acceptance_cmd=next(amendments))
            raise RuntimeError("critic crashed")

        for parallel in (False, True):
            with self.subTest(parallel=parallel):
                with self.server._machine() as machine:
                    if machine.get_task("demo-repo", "task-one").state != "running":
                        machine.transition_task("demo-repo", "task-one", "running", source="test")
                with patch.object(mcp_server, "run_critic_review", side_effect=review):
                    payload, is_error = self.call("pitloop_gate", {
                        "task_id": "task-one", "run_review": True, "parallel_review": parallel})
                self.assertTrue(is_error, payload)
                task = self.task_row()
                # Recovery was bound to the old contract, so the amended task is left as it was.
                self.assertEqual((task.state, task.review_rounds), ("reviewing", 0))
                self.assertEqual(self.rows(
                    "SELECT COUNT(*) FROM critic_reviews WHERE COALESCE(superseded, 0) = 0 AND pending = 0"),
                    [(0,)])


# ---------------------------------------------------------------------------------------------
# Round 5 regressions (R4 review items 1-5).
# ---------------------------------------------------------------------------------------------

import hashlib  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402


def _pending_copy(case, task_id: str) -> int:
    """A second, pending verification row identical to the latest (a run awaiting publication)."""
    with contextlib.closing(sqlite3.connect(case.db)) as conn:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(verifications)") if r[1] != "verification_id"]
        latest = conn.execute(
            "SELECT MAX(verification_id) FROM verifications WHERE task_id = ?", (task_id,)).fetchone()[0]
        names = ", ".join(columns)
        cursor = conn.execute(
            f"INSERT INTO verifications ({names}) SELECT {names} FROM verifications WHERE verification_id = ?",
            (latest,))
        conn.execute("UPDATE verifications SET pending = 1 WHERE verification_id = ?", (cursor.lastrowid,))
        conn.commit()
        return int(cursor.lastrowid)


def _block_publication(case, row_id: int) -> None:
    """Make publishing exactly this row fail inside SQLite (marking it failed still works)."""
    with contextlib.closing(sqlite3.connect(case.db)) as conn:
        conn.execute(
            "CREATE TRIGGER block_publish BEFORE UPDATE OF pending ON verifications "
            f"WHEN OLD.verification_id = {int(row_id)} AND NEW.pending = 0 "
            "BEGIN SELECT RAISE(ABORT, 'injected publication failure'); END")
        conn.commit()


class R5CurrentContractFailureTests(_GateCase):
    """Item 1: only stale runs are retired; current-contract failures block; state.json is separate."""

    def test_overlapping_pass_then_fail_on_the_same_contract_refuses(self) -> None:
        flag = self.root / "acceptance.flag"
        wt = self.cut("t1", tier=1, acceptance=f"test -f {shlex.quote(str(flag))}")
        self.commit(wt, "a.py")
        real = cli.run_verification
        nested: list = []

        def failing_run_overlapped_by_a_pass(task, **kwargs):
            if nested:
                return real(task, **kwargs)
            report = real(task, **kwargs)  # flag absent: this run fails
            nested.append(1)
            flag.write_text("ok", encoding="utf-8")
            code, payload, err = self.verify("t1")  # an overlapping run passes and publishes
            self.assertEqual(code, 0, err)
            self.assertEqual(payload["task"]["state"], "ready_to_merge")
            flag.unlink()
            return report

        with patch.object(cli, "run_verification", side_effect=failing_run_overlapped_by_a_pass):
            code, _, err = self.verify("t1")
        self.assertNotEqual(code, 0)
        self.assertIn("Illegal transition: ready_to_merge -> failed", err)
        rows = self.all_rows("verifications", "t1")
        self.assertEqual([(r["passed"], r["pending"], r["superseded"]) for r in rows], [(1, 0, 0), (0, 2, 0)])
        decision = self.admit("t1")
        self.assertFalse(decision.admitted)  # the earlier pass is never resurrected
        self.assertEqual(decision.code, "evidence_pending")

    def test_state_snapshot_failure_after_commit_keeps_committed_evidence(self) -> None:
        wt = self.cut("t1", tier=1)
        self.commit(wt, "a.py")
        real = cli._publish_gate_evidence

        def publish_with_broken_snapshot(machine, task, **kwargs):
            with patch.object(machine, "publish_state", side_effect=OSError("state.json: disk full")):
                return real(machine, task, **kwargs)

        with patch.object(cli, "_publish_gate_evidence", side_effect=publish_with_broken_snapshot):
            code, payload, err = self.verify("t1")
        self.assertEqual(code, 0, err)
        self.assertIn("state snapshot not written", err)
        self.assertEqual(self.task("t1").state, "ready_to_merge")
        self.assertEqual([(r["pending"], r["superseded"]) for r in self.all_rows("verifications", "t1")], [(0, 0)])
        self.assertTrue(Path(payload["receipt_path"]).is_file())
        self.assertTrue(self.admit("t1").admitted)
        self.assertIn("state_publish_failed", self.diag.read_text(encoding="utf-8"))


class R5ReceiptOwnershipTests(_GateCase):
    """Item 2: a failed publisher rolls back only its own write, under the ownership lock."""

    def test_interleaved_publication_keeps_the_winner_receipt_and_sidecar(self) -> None:
        wt = self.cut("t1")
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        receipt = wt.parent / "t1.receipt.json"
        sidecar = wt.parent / "t1.receipt.json.sha256"
        loser, winner = _pending_copy(self, "t1"), _pending_copy(self, "t1")
        _block_publication(self, loser)
        task = self.task("t1")
        fp = contract_fingerprint_for_task(task, load_config(self.config))
        real = cli._write_receipt_atomic
        log: list = []
        loser_wrote = threading.Event()

        def write(path, **kwargs):
            result = real(path, **kwargs)
            vid = kwargs["section_payload"]["verification_id"]
            log.append(("write", vid))
            if vid == loser:
                loser_wrote.set()
                time.sleep(0.5)  # the winner is now waiting to publish
            return result

        def publish(machine, row_id):
            return cli._publish_gate_evidence(
                machine, task, evidence=("verifications", "verification_id", row_id), receipt_target=receipt,
                section="verify", section_payload={"verification_id": row_id}, to_state=task.state,
                source="test", reason="test", command="test", contract_fp=fp, config_path=self.config,
            )

        outcome: dict = {}

        def winner_thread() -> None:
            loser_wrote.wait(5)
            with TaskStateMachine(self.db, self.state) as machine:
                outcome["winner"] = publish(machine, winner)

        real_replace = os.replace

        def replace_recording_restores(src, dst, *args, **kwargs):
            # Record the restore at the exact replacement boundary (still under ownership).
            result = real_replace(src, dst, *args, **kwargs)
            if str(src).endswith(".restore") and Path(dst) == receipt:
                log.append(("restored", loser))
            return result

        with patch.object(cli, "_write_receipt_atomic", side_effect=write),                 patch.object(cli.os, "replace", side_effect=replace_recording_restores):
            thread = threading.Thread(target=winner_thread)
            thread.start()
            with self.machine() as machine:
                real_transition = machine.transition_task

                def slow_failing_transition(*args, **kwargs):
                    try:
                        return real_transition(*args, **kwargs)
                    except sqlite3.DatabaseError:
                        # The SQLite transaction is rolled back and its writer lock released;
                        # widen the gap before this publisher restores its receipt.
                        time.sleep(0.5)
                        raise

                with patch.object(machine, "transition_task", side_effect=slow_failing_transition),                         self.assertRaises(sqlite3.DatabaseError):
                    publish(machine, loser)
            thread.join(10)
        self.assertIn("winner", outcome)
        # The winner could not write until the loser had restored its receipt under ownership.
        self.assertEqual(log, [("write", loser), ("restored", loser), ("write", winner)])
        body = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(body["verify"]["verification_id"], winner)
        self.assertEqual(sidecar.read_text(encoding="utf-8").split()[0],
                         hashlib.sha256(receipt.read_bytes()).hexdigest())
        states = {r["verification_id"]: (r["pending"], r["superseded"]) for r in self.all_rows("verifications", "t1")}
        self.assertEqual((states[loser], states[winner]), ((2, 0), (0, 0)))


class R5SnapshotConfigTests(_GateCase):
    """Item 4: reporting re-reads the active default config even without a config path."""

    def test_default_config_change_after_publication_is_detected(self) -> None:
        _, head = self.ready_tier2("t1")
        task = self.task("t1")
        cfg = load_config(self.config)
        fp = contract_fingerprint_for_task(task, cfg)
        with self.machine() as machine:
            self.assertTrue(cli._admission_snapshot(machine, task, cfg, head, expected_contract_fingerprint=fp)["admitted"])
            self.config.write_text(_TIGHTEN, encoding="utf-8")  # OCX_CONFIG_PATH: the active default
            snapshot = cli._admission_snapshot(machine, task, cfg, head, expected_contract_fingerprint=fp)
        self.assertFalse(snapshot["admitted"])
        self.assertEqual(snapshot["code"], "contract_mismatch")


class R5McpParallelStaleTests(_McpGateBase):
    """Item 3: a completed critic verdict survives a stale parallel Stage 1 publication."""

    def test_parallel_amendment_during_review_keeps_the_verdict(self) -> None:
        worktree = self.dispatch()
        receipt = worktree.parent / "task-one.receipt.json"

        def amend() -> None:
            with self.server._machine() as machine:
                machine.amend_task_contract("demo-repo", "task-one", reason="late change", acceptance_cmd="true")

        with self.critic(during=amend):
            payload, is_error = self.call("pitloop_gate", {
                "task_id": "task-one", "run_review": True, "parallel_review": True})
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertTrue(payload["stage2"]["stale"])
        self.assertEqual(payload["stage2"]["attempt_id"], 1)
        self.assertTrue(payload["stage2"]["contract_fingerprint"])
        self.assertEqual(payload["admission"]["code"], "contract_changed")
        self.assertFalse(payload["admission"]["admitted"])
        self.assertFalse(payload["passed"])
        self.assertFalse(receipt.exists())
        self.assertEqual(self.rows(
            "SELECT COUNT(*) FROM verifications WHERE pending = 0 AND COALESCE(superseded, 0) = 0"), [(0,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM critic_reviews"), [(0,)])
        self.assertNotEqual(self.task_row().state, "ready_to_merge")


# ---------------------------------------------------------------------------------------------
# Round 6 regressions (R5 review items 1-3).
# ---------------------------------------------------------------------------------------------


class R6OwnershipFailsClosedTests(_GateCase):
    """Item 1: no exclusive receipt ownership means no publication."""

    def test_unopenable_lock_path_fails_publication_closed(self) -> None:
        wt = self.cut("t1", tier=1)
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        receipt = wt.parent / "t1.receipt.json"
        sidecar = wt.parent / "t1.receipt.json.sha256"
        lock = wt.parent / "t1.receipt.json.lock"
        self.assertTrue(lock.is_file())
        before = (receipt.read_bytes(), sidecar.read_bytes())
        # A directory at the lock path makes open(lock, "a+b") raise IsADirectoryError (an
        # OSError) deterministically, even as root; the receipt directory stays writable.
        lock.unlink()
        lock.mkdir()
        self.commit(wt, "b.py")
        code, _, err = self.verify("t1")
        self.assertNotEqual(code, 0)
        self.assertIn("kept as a failed, blocking result", err)
        self.assertIn("IsADirectoryError", err)
        self.assertTrue(lock.is_dir())
        self.assertEqual((receipt.read_bytes(), sidecar.read_bytes()), before)
        latest = self.all_rows("verifications", "t1")[-1]
        self.assertEqual((latest["pending"], latest["superseded"]), (2, 0))
        self.assertEqual(self.admit("t1").code, "evidence_pending")
        self.assertNotEqual(self.task("t1").state, "ready_to_merge")


class R6McpParallelDriftAndAmendTests(_McpGateBase):
    """Item 2: the stale refusal is bound to the reviewed range, and HEAD drift fails the raw gate."""

    def test_head_moves_and_contract_changes_during_parallel_review(self) -> None:
        worktree = self.dispatch()
        head_a = git(worktree, "rev-parse", "HEAD")
        with self.server._machine() as machine:
            captured_fp = contract_fingerprint_for_task(
                machine.get_task("demo-repo", "task-one"), load_config(self.server.config_path))
        real = mcp_server.run_verification
        calls: list = []

        def verify(task, **kwargs):
            calls.append(1)
            if len(calls) == 2:  # the full run in the worker: HEAD moves A -> B first
                self.commit_change(worktree, "src/late.py")
            return real(task, **kwargs)

        def amend() -> None:
            with self.server._machine() as machine:
                machine.amend_task_contract("demo-repo", "task-one", reason="late change", acceptance_cmd="true")

        with self.critic(during=amend), patch.object(mcp_server, "run_verification", side_effect=verify):
            payload, is_error = self.call("pitloop_gate", {
                "task_id": "task-one", "run_review": True, "parallel_review": True})
        self.assertFalse(is_error, payload)
        head_b = git(worktree, "rev-parse", "HEAD")
        self.assertNotEqual(head_a, head_b)
        self.assertEqual(payload["stage1"]["head_sha"], head_b)
        stage2 = payload["stage2"]
        self.assertEqual(stage2["verdict"], "approve")
        self.assertEqual(stage2["admission"]["candidate_sha"], head_a)  # what the critic reviewed
        self.assertEqual(stage2["contract_fingerprint"], captured_fp)  # the pre-amendment contract
        self.assertEqual(stage2["admission"]["contract_fingerprint"], captured_fp)
        self.assertFalse(payload["gate_passed"])  # HEAD drift fails the raw gate too
        self.assertEqual(payload["head_drift"], {"reviewed_head": head_a, "verified_head": head_b})
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["admission"]["code"], "contract_changed")
        self.assertFalse((worktree.parent / "task-one.receipt.json").exists())


# ---------------------------------------------------------------------------------------------
# Round 7 regression (R6 review): a failed publisher never demotes a newer publication.
# ---------------------------------------------------------------------------------------------


class R7FailedPublisherNeverDemotesTests(_GateCase):
    """A failed v1 publication interleaved with a successful v2 leaves v2 published and ready."""

    def _two_pending(self):
        wt = self.cut("t1", tier=1)
        self.commit(wt, "a.py")
        self.assertEqual(self.verify("t1")[0], 0)
        with self.machine() as machine:
            machine.transition_task(self.project(), "t1", "verifying", source="test")
        v1, v2 = _pending_copy(self, "t1"), _pending_copy(self, "t1")
        task = self.task("t1")
        fp = contract_fingerprint_for_task(task, load_config(self.config))
        receipt = wt.parent / "t1.receipt.json"

        def publish(machine, row_id):
            return cli._publish_gate_evidence(
                machine, task, evidence=("verifications", "verification_id", row_id), receipt_target=receipt,
                section="verify", section_payload={"verification_id": row_id}, to_state="ready_to_merge",
                source="test", reason="test", command="test", contract_fp=fp, config_path=self.config,
            )

        return wt, receipt, v1, v2, publish

    def assert_v2_wins(self, receipt: Path, v1: int, v2: int) -> None:
        self.assertEqual(self.task("t1").state, "ready_to_merge")
        states = {r["verification_id"]: (r["pending"], r["superseded"]) for r in self.all_rows("verifications", "t1")}
        self.assertEqual((states[v1], states[v2]), ((2, 0), (0, 0)))
        self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["verify"]["verification_id"], v2)
        sidecar = receipt.with_name(receipt.name + ".sha256")
        self.assertEqual(sidecar.read_text(encoding="utf-8").split()[0],
                         hashlib.sha256(receipt.read_bytes()).hexdigest())
        self.assertTrue(self.admit("t1").admitted)

    def test_receipt_failure_parks_before_releasing_ownership(self) -> None:
        _, receipt, v1, v2, publish = self._two_pending()
        real = cli._write_receipt_atomic
        v1_failing = threading.Event()
        log: list = []

        def write(path, **kwargs):
            vid = kwargs["section_payload"]["verification_id"]
            if vid == v1:
                v1_failing.set()
                time.sleep(0.5)  # v2 is now waiting for ownership
                log.append(("failed", v1))
                raise OSError("injected receipt failure")
            log.append(("write", vid))
            return real(path, **kwargs)

        real_park = TaskStateMachine.transition_task

        def recording_transition(machine, project, task_id, to_state, **kwargs):
            result = real_park(machine, project, task_id, to_state, **kwargs)
            if kwargs.get("source") == "publish:failed":
                log.append(("parked", v1))
            return result

        outcome: dict = {}

        def v2_thread() -> None:
            v1_failing.wait(5)
            with TaskStateMachine(self.db, self.state) as machine:
                outcome["v2"] = publish(machine, v2)

        with patch.object(cli, "_write_receipt_atomic", side_effect=write), \
                patch.object(TaskStateMachine, "transition_task", recording_transition):
            thread = threading.Thread(target=v2_thread)
            thread.start()
            with self.machine() as machine:
                real_mark = machine.mark_evidence_failed

                def slow_mark(*args, **kwargs):
                    time.sleep(0.5)  # widen any gap between v1's failure and its parking
                    return real_mark(*args, **kwargs)

                with patch.object(machine, "mark_evidence_failed", side_effect=slow_mark),                         self.assertRaises(cli.EvidencePersistenceError):
                    publish(machine, v1)
            thread.join(10)
        self.assertIn("v2", outcome)
        # v1 restored and parked while it still owned the receipt; only then could v2 publish.
        self.assertEqual(log, [("failed", v1), ("parked", v1), ("write", v2)])
        self.assert_v2_wins(receipt, v1, v2)

    def test_ownership_failure_after_newer_publication_never_demotes(self) -> None:
        _, receipt, v1, v2, publish = self._two_pending()
        with self.machine() as machine:
            self.assertEqual(publish(machine, v2).state, "ready_to_merge")
        lock = receipt.with_name(receipt.name + ".lock")
        lock.unlink()
        lock.mkdir()  # v1 cannot take ownership (IsADirectoryError), even as root
        with self.machine() as machine, self.assertRaises(cli.EvidencePersistenceError):
            publish(machine, v1)
        self.assert_v2_wins(receipt, v1, v2)


if __name__ == "__main__":
    unittest.main()
