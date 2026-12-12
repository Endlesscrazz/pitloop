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
        self.assertNotEqual(_git(self.repo, "rev-parse", "ocx/t-late"), late_head)
        self.assertFalse(_git_ok(self.repo, "merge-base", "--is-ancestor", late_head, "wave/w3"))
        self.assertTrue(_git_ok(
            self.repo, "merge-base", "--is-ancestor", _git(self.repo, "rev-parse", "ocx/t-first"), "wave/w3",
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
                self.assertEqual(payload["task"]["state"], "ready_to_merge")  # state alone is not trusted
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

        code, payload, err = self.review("t1", "approve", during=amend_mid_review)
        self.assertEqual(code, 0, err)  # the critic verdict itself was approve
        self.assertEqual(payload["verdict"], "approve")
        self.assertNotEqual(payload["task"]["state"], "ready_to_merge")
        self.assertFalse(payload["admission"]["admitted"])
        self.assertEqual(self.verify("t1")[0], 0)  # strict Stage 1 under C3 on the same SHA
        with self.machine() as machine:
            machine.transition_task(self.project(), "t1", "ready_to_merge", source="test:stale-lifecycle")
        decision = self.admit("t1")
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.code, "review_contract_mismatch")
        code, _, err = self.queue("wave/w1", "t1")
        self.assertEqual(code, 1)
        self.assertIn("review_contract_mismatch", err)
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
        self.assertEqual(self.live_rows("verifications", "t1"), [])
        self.assertEqual(self.task("t1").state, "needs_you")
        self.assertEqual(self.admit("t1").code, "no_verification")
        self.assertEqual(self.queue("wave/w1", "t1")[0], 1)

        wt2 = self.cut("t2")
        self.commit(wt2, "b.py")
        self.assertEqual(self.verify("t2")[0], 0)
        code, _, err = self.review("t2", "approve", "--receipt-out", bad)
        self.assertEqual(code, 1)
        self.assertIn("withdrawn", err)
        self.assertEqual(self.live_rows("critic_reviews", "t2"), [])
        self.assertEqual(self.task("t2").state, "needs_you")
        self.assertEqual(self.admit("t2").code, "review_missing")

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


if __name__ == "__main__":
    unittest.main()
