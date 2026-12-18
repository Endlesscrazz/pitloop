"""Regression tests for the v1.12 gate, amend, review-cap, tell, and status fixes."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from ocx import cli
from ocx.critic import (
    HARD_MAX_ROUNDS, _round_limit, next_state_from_critic, run_critic_review, save_critic_review,
)
from ocx.schema import ALLOWED_TRANSITIONS, CriticFinding, CriticReport
from ocx.state_machine import TaskStateMachine, is_task_accepted_for_head


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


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


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = _init_repo(self.root)
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        config_env = patch.dict(os.environ, {"OCX_CONFIG_PATH": str(self.root / "missing-config.json")})
        config_env.start()
        self.addCleanup(config_env.stop)
        telemetry = patch.object(cli, "_auto_sync_tokens", return_value=None)
        telemetry.start()
        self.addCleanup(telemetry.stop)

    def cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", str(self.db), "--state-out", str(self.state), *argv])
        return code, out.getvalue(), err.getvalue()

    def cut(self, task_id: str, *extra: str, tier: str = "2") -> Path:
        code, out, err = self.cli(
            "cut", task_id, "--repo", str(self.repo), "--tier", tier, "--goal", task_id, "--json", *extra,
        )
        self.assertEqual(code, 0, err)
        return Path(json.loads(out)["task"]["worktree"])

    def commit(self, wt: Path, name: str, text: str = "X = 1\n") -> str:
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text(text, encoding="utf-8")
        _git(wt, "add", name)
        _git(wt, "commit", "-m", f"add {name}")
        return _git(wt, "rev-parse", "HEAD")

    def project(self) -> str:
        return self.repo.name

    def machine(self) -> TaskStateMachine:
        return TaskStateMachine(self.db, self.state)


class AcceptSatisfiesQueueTests(_Base):
    def _blocked_tier2(self) -> tuple[Path, str]:
        wt = self.cut("pkt-a", "--acceptance", "true")
        head = self.commit(wt, "a.py")
        self.assertEqual(self.cli("event", "pkt-a", "running")[0], 0)
        self.assertEqual(self.cli("verify", "pkt-a")[0], 0)
        base = _git(self.repo, "rev-parse", "main")
        with self.machine() as machine:
            save_critic_review(machine.connection, CriticReport(
                self.project(), "pkt-a", 1, "codex", "m", base, head, "changes_requested",
                (CriticFinding("blocker", "B", "D", "a.py", 1, None),), (), "R1 block", 1.0,
                "2026-12-03T00:00:00Z",
            ))
            machine.connection.commit()
        return wt, head

    def queue(self) -> tuple[int, str, str]:
        return self.cli("queue", "wave/w1", "--repo", str(self.repo), "--tasks", "pkt-a", "--json")

    def test_accepted_tier2_head_passes_queue_and_stamps_goal(self) -> None:
        self._blocked_tier2()
        with self.machine() as machine:
            machine.create_goal("g1", "Goal", project=self.project())
            machine.link_task_to_goal("g1", self.project(), "pkt-a")
        code, _, err = self.cli("accept", "pkt-a", "--reason", "named checks pass", "--json")
        self.assertEqual(code, 0, err)
        code, out, err = self.queue()
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["merged_tasks"], ["pkt-a"])
        with self.machine() as machine:
            row = machine.connection.execute(
                "SELECT merged_at FROM task_goals WHERE task_id = 'pkt-a'"
            ).fetchone()
            self.assertIsNotNone(row[0])
        state = json.loads(self.state.read_text(encoding="utf-8"))
        goal = next(g for g in state["goals"] if g["goal_id"] == "g1")
        self.assertEqual(goal["merged"], 1)

    def test_blocked_review_without_accept_is_refused(self) -> None:
        self._blocked_tier2()
        with self.machine() as machine:
            machine.transition_task(self.project(), "pkt-a", "ready_to_merge", source="test")
        code, _, err = self.queue()
        self.assertEqual(code, 1)
        self.assertIn("changes_requested", err)

    def test_new_commit_after_accept_fails_closed(self) -> None:
        wt, head = self._blocked_tier2()
        self.assertEqual(self.cli("accept", "pkt-a", "--reason", "named checks pass")[0], 0)
        with self.machine() as machine:
            self.assertTrue(is_task_accepted_for_head(machine.connection, self.project(), "pkt-a", head))
        new_head = self.commit(wt, "b.py")
        self.assertEqual(self.cli("verify", "pkt-a")[0], 0)
        with self.machine() as machine:
            self.assertFalse(is_task_accepted_for_head(machine.connection, self.project(), "pkt-a", new_head))
            if machine.get_task(self.project(), "pkt-a").state != "ready_to_merge":
                machine.transition_task(self.project(), "pkt-a", "ready_to_merge", source="test")
        code, _, err = self.queue()
        self.assertEqual(code, 1)
        self.assertIn("pitloop accept", err)


class CleanIntoTests(_Base):
    def _merged_into_wave(self, task_id: str) -> tuple[Path, str]:
        wt = self.cut(task_id)
        self.commit(wt, f"{task_id}.py")
        branch = f"pitloop/{task_id}"
        _git(self.repo, "checkout", "-b", "wave/foo", "main")
        _git(self.repo, "merge", "--no-ff", branch, "-m", "merge")
        _git(self.repo, "checkout", "main")
        return wt, branch

    def test_clean_into_wave_deletes_branch_while_main_checked_out(self) -> None:
        wt, branch = self._merged_into_wave("pkt-m")
        code, _, err = self.cli("clean", "pkt-m", "--into", "wave/foo", "--json")
        self.assertEqual(code, 0, err)
        self.assertFalse(wt.exists())
        self.assertEqual(_git(self.repo, "branch", "--list", branch), "")

    def test_clean_into_refuses_unmerged_branch(self) -> None:
        wt = self.cut("pkt-u")
        self.commit(wt, "u.py")
        _git(self.repo, "branch", "wave/foo", "main")
        code, _, err = self.cli("clean", "pkt-u", "--into", "wave/foo", "--json")
        self.assertEqual(code, 1)
        self.assertIn("not merged", err)
        self.assertTrue(wt.is_dir())
        self.assertNotEqual(_git(self.repo, "branch", "--list", "pitloop/pkt-u"), "")


class AmendTests(_Base):
    def test_add_allow_lets_verify_pass_and_syncs_contract(self) -> None:
        wt = self.cut("pkt-x", "--allow", "src/x.py")
        self.commit(wt, "tests/extra.py")
        code, out, _ = self.cli("verify", "pkt-x", "--json")
        self.assertNotEqual(code, 0)
        code, _, err = self.cli("amend", "pkt-x", "--add-allow", "tests/extra.py", "--reason", "needs a test file", "--json")
        self.assertEqual(code, 0, err)
        code, out, err = self.cli("verify", "pkt-x", "--json")
        self.assertEqual(code, 0, err or out)
        contract = json.loads((wt.parent / "pkt-x.ocx.json").read_text(encoding="utf-8"))
        self.assertEqual(contract["allowed_paths"], ["src/x.py", "tests/extra.py"])
        with self.machine() as machine:
            task = machine.get_task(self.project(), "pkt-x")
            self.assertEqual(task.allowed_paths, ("src/x.py", "tests/extra.py"))
            event = [e for e in machine.get_events(self.project(), "pkt-x") if e.source == "amended"][-1]
            detail = json.loads(event.reason)
            self.assertEqual(detail["reason"], "needs a test file")
            self.assertEqual(detail["before"]["allowed_paths"], ["src/x.py"])
            self.assertEqual(detail["after"]["allowed_paths"], ["src/x.py", "tests/extra.py"])

    def test_replace_acceptance_and_validation(self) -> None:
        self.cut("pkt-y", "--allow", "src/y.py")
        code, _, err = self.cli("amend", "pkt-y", "--allow", "a", "--add-allow", "b", "--reason", "why")
        self.assertEqual(code, 1)
        self.assertIn("not both", err)
        code, _, err = self.cli("amend", "pkt-y", "--reason", "why")
        self.assertEqual(code, 1)
        self.assertIn("Nothing to amend", err)
        code, _, err = self.cli("amend", "pkt-y", "--acceptance", "true", "--reason", "  ")
        self.assertEqual(code, 1)
        self.assertIn("non-empty", err)
        code, _, err = self.cli("amend", "pkt-y", "--allow", "z.py", "--acceptance", "true", "--reason", "retarget")
        self.assertEqual(code, 0, err)
        with self.machine() as machine:
            task = machine.get_task(self.project(), "pkt-y")
            self.assertEqual((task.allowed_paths, task.acceptance_cmd), (("z.py",), "true"))


class ReviewCapAndTimeoutTests(_Base):
    def _task(self):
        from ocx.schema import ManagedTask  # noqa: F401  (type only)

        with self.machine() as machine:
            return machine.get_task(self.project(), "pkt-r")

    def test_round_limit_explicit_cap_and_default(self) -> None:
        self.assertEqual(_round_limit(None, tier=2), 2)
        self.assertEqual(_round_limit(3, tier=2), 2)
        self.assertEqual(_round_limit(3, tier=2, allow_explicit_up_to_hard_cap=True), 3)
        self.assertEqual(_round_limit(10, tier=2, allow_explicit_up_to_hard_cap=True), HARD_MAX_ROUNDS)
        report = CriticReport("p", "t", 2, "codex", "m", "a", "b", "changes_requested", (), (), "s", 1.0, "2026-12-03T00:00:00Z")
        self.assertEqual(next_state_from_critic(report, max_rounds=3, tier=2)[0], "needs_you")
        self.assertEqual(next_state_from_critic(report, max_rounds=3, tier=2, allow_explicit_up_to_hard_cap=True)[0], "running")

    def test_timeout_message_is_actionable(self) -> None:
        from ocx.schema import ManagedTask

        wt = self.cut("pkt-r")
        self.commit(wt, "r.py")
        task = self._task()
        runner = patch("subprocess.run", side_effect=subprocess.TimeoutExpired("critic", 5))
        with runner:
            report = run_critic_review(
                task, base_sha="a", head_sha="b", diff_text="diff --git a/r.py b/r.py\n+x\n",
                round_num=1, reviewer="codex", model="m", timeout_sec=5.0, load_base_rules=False,
                available_fn=lambda _name: True,
            )
        self.assertEqual(report.verdict, "error")
        self.assertIn("Critic timed out after 5s; retry with --timeout 600 --round 1", report.summary)

    def _dry_run(self, *extra: str) -> tuple[int, dict, str]:
        code, out, err = self.cli("review", "pkt-r", "--dry-run", "--json", *extra)
        return code, (json.loads(out) if out.strip() else {}), err

    def test_explicit_max_rounds_and_cap_validation(self) -> None:
        wt = self.cut("pkt-r")
        self.commit(wt, "r.py")
        code, payload, err = self._dry_run("--max-rounds", "3")
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["max_rounds"], 3)
        code, payload, err = self._dry_run()
        self.assertEqual(payload["max_rounds"], 2)
        code, _, err = self._dry_run("--max-rounds", "4")
        self.assertEqual(code, 1)
        self.assertIn("hard cap", err)
        code, _, err = self._dry_run("--max-rounds", "0")
        self.assertEqual(code, 1)

    def test_explicit_max_rounds_overrides_lower_config_cap(self) -> None:
        wt = self.cut("pkt-r")
        head = self.commit(wt, "r.py")
        self.assertEqual(self.cli("verify", "pkt-r")[0], 0)
        config = self.root / "config.json"
        config.write_text(json.dumps({"review": {"max_rounds_by_tier": {"2": 1}}}), encoding="utf-8")
        seen: list[dict] = []

        def fake(task, **kwargs):
            seen.append(kwargs)
            return CriticReport(
                task.project, task.task_id, kwargs["round_num"], "codex", "m", kwargs["base_sha"], head,
                "approve", (), (), "ok", 1.0, "2026-12-03T00:00:00Z",
            )

        with patch.object(cli, "run_critic_review", side_effect=fake):
            code, out, err = self.cli(
                "review", "pkt-r", "--round", "2", "--max-rounds", "2", "--config-path", str(config), "--json",
            )
            self.assertEqual(code, 0, err)
            self.assertEqual((seen[-1]["max_rounds"], seen[-1]["allow_explicit_up_to_hard_cap"]), (2, True))
            # Without --max-rounds the lower configured cap still applies and fails closed.
            code, _, err = self.cli("review", "pkt-r", "--config-path", str(config), "--json")
            self.assertEqual(code, 1)
            self.assertIn("cap (1 for tier 2)", err)
            # Above the hard cap needs --override.
            code, _, err = self.cli(
                "review", "pkt-r", "--max-rounds", "4", "--config-path", str(config), "--json",
            )
            self.assertEqual(code, 1)
            self.assertIn("hard cap", err)
            self.assertEqual(len(seen), 1)

    def test_timeout_defaults_and_no_round_burned(self) -> None:
        wt = self.cut("pkt-r")
        head = self.commit(wt, "r.py")
        self.assertEqual(self.cli("verify", "pkt-r")[0], 0)
        seen: list[float] = []

        def fake(task, **kwargs):
            seen.append(kwargs["timeout_sec"])
            return CriticReport(
                task.project, task.task_id, kwargs["round_num"], "codex", "m", kwargs["base_sha"], head,
                "error", (), (), "TimeoutExpired: Critic timed out after 1s; retry with --timeout 600 --round 1",
                1.0, "2026-12-03T00:00:00Z",
            )

        with patch.object(cli, "run_critic_review", side_effect=fake):
            code, out, _ = self.cli("review", "pkt-r", "--json")
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["task"]["review_rounds"], 0)
            self.cli("review", "pkt-r", "--json", "--full-diff")
            self.cli("review", "pkt-r", "--json", "--full-diff", "--timeout", "42")
        self.assertEqual(seen, [300.0, 600.0, 42.0])


class TellAndTransitionTests(_Base):
    def test_ready_to_merge_can_reverify_and_rerun(self) -> None:
        self.assertIn("verifying", ALLOWED_TRANSITIONS["ready_to_merge"])
        self.assertIn("running", ALLOWED_TRANSITIONS["ready_to_merge"])

    def test_tell_moves_waiting_task_to_running(self) -> None:
        self.cut("pkt-t")
        with self.machine() as machine:
            machine.transition_task(self.project(), "pkt-t", "running", source="test", herdr_pane_id="p1")
            machine.transition_task(self.project(), "pkt-t", "ready_to_merge", source="test")
        with patch.object(cli, "send_agent_prompt", return_value=(True, "sent")):
            code, out, err = self.cli("tell", "pkt-t", "keep going", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["task_state"], "running")
        with self.machine() as machine:
            task = machine.get_task(self.project(), "pkt-t")
            self.assertEqual(task.state, "running")
            self.assertEqual(machine.get_events(self.project(), "pkt-t")[-1].source, "tell")
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual([t["state"] for t in state["tasks"] if t["task_id"] == "pkt-t"], ["running"])

    def test_failed_tell_does_not_change_state(self) -> None:
        self.cut("pkt-t")
        with self.machine() as machine:
            machine.transition_task(self.project(), "pkt-t", "running", source="test", herdr_pane_id="p1")
            machine.transition_task(self.project(), "pkt-t", "needs_you", source="test")
        with patch.object(cli, "send_agent_prompt", return_value=(False, "nope")):
            code, _, _ = self.cli("tell", "pkt-t", "hi")
        self.assertEqual(code, 1)
        with self.machine() as machine:
            self.assertEqual(machine.get_task(self.project(), "pkt-t").state, "needs_you")


class StatusCompactionTests(_Base):
    def test_stale_ready_to_merge_hidden_unless_all(self) -> None:
        old = (datetime.now(timezone.utc) - timedelta(hours=72)).isoformat()
        for tid in ("old-r", "new-r", "old-n"):
            self.cut(tid)
        with self.machine() as machine:
            for tid in ("old-r", "new-r", "old-n"):
                machine.transition_task(self.project(), tid, "running", source="test", now_iso=old)
            machine.transition_task(self.project(), "old-r", "ready_to_merge", source="test", now_iso=old)
            machine.transition_task(self.project(), "old-n", "needs_you", source="test", now_iso=old)
            machine.transition_task(self.project(), "new-r", "ready_to_merge", source="test")
        _, out, _ = self.cli("status")
        self.assertNotIn("old-r", out)
        self.assertIn("new-r", out)
        self.assertIn("old-n", out)
        self.assertIn("(+1 stale ready_to_merge >48h hidden; pass --all to view)", out)
        _, out, _ = self.cli("status", "--all")
        self.assertIn("old-r", out)
        self.assertNotIn("hidden", out)
        _, out, _ = self.cli("status", "--json")
        self.assertEqual({t["task_id"] for t in json.loads(out)["tasks"]}, {"old-r", "new-r", "old-n"})

    def test_unchanged_old_snapshot_still_hides_stale_rows(self) -> None:
        old = (datetime.now(timezone.utc) - timedelta(hours=72)).isoformat()
        self.cut("stale-r")
        with self.machine() as machine:
            machine.transition_task(self.project(), "stale-r", "running", source="test", now_iso=old)
            machine.transition_task(self.project(), "stale-r", "ready_to_merge", source="test", now_iso=old)
        snapshot = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(snapshot["updated_at"], old)
        _, out, _ = self.cli("status")
        self.assertNotIn("stale-r", out)
        self.assertIn("(+1 stale ready_to_merge >48h hidden; pass --all to view)", out)

    def test_clock_is_injectable(self) -> None:
        self.cut("clk-r")
        with self.machine() as machine:
            machine.transition_task(self.project(), "clk-r", "running", source="test")
            machine.transition_task(self.project(), "clk-r", "ready_to_merge", source="test")
        _, out, _ = self.cli("status")
        self.assertIn("clk-r", out)
        with patch.object(cli, "_utc_now", return_value=datetime.now(timezone.utc) + timedelta(hours=49)):
            _, out, _ = self.cli("status")
        self.assertNotIn("clk-r", out)
        self.assertIn("hidden", out)


class QueueGoalStampTests(_Base):
    CHECK_NO_A = "python3 -c 'import pathlib; assert not pathlib.Path(\"a.py\").exists()'"

    def _ready(self, task_id: str, fname: str, acceptance: str = "true") -> None:
        wt = self.cut(task_id, "--acceptance", acceptance, tier="1")
        self.commit(wt, fname)
        self.assertEqual(self.cli("event", task_id, "running")[0], 0)
        self.assertEqual(self.cli("event", task_id, "ready_to_merge")[0], 0)
        code, _, err = self.cli("verify", task_id)
        self.assertEqual(code, 0, err)

    def _link(self, *task_ids: str) -> None:
        with self.machine() as machine:
            machine.create_goal("g1", "Goal", project=self.project())
            for tid in task_ids:
                machine.link_task_to_goal("g1", self.project(), tid)

    def _merged_at(self, task_id: str):
        with self.machine() as machine:
            return machine.connection.execute(
                "SELECT merged_at FROM task_goals WHERE task_id = ?", (task_id,),
            ).fetchone()[0]

    def test_skipped_already_merged_retry_is_stamped(self) -> None:
        self._ready("pkt-a", "a.py")
        self._link("pkt-a")
        args = ("queue", "wave/w1", "--repo", str(self.repo), "--tasks", "pkt-a", "--json")
        code, out, err = self.cli(*args)
        self.assertEqual(code, 0, err)
        with self.machine() as machine:
            machine.connection.execute("UPDATE task_goals SET merged_at = NULL")
            machine.connection.commit()
        self.assertIsNone(self._merged_at("pkt-a"))
        code, out, err = self.cli(*args)
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual((report["merged_tasks"], report["skipped_already_merged"]), ([], ["pkt-a"]))
        self.assertIsNotNone(self._merged_at("pkt-a"))

    def test_partial_failure_stamps_candidates_that_landed(self) -> None:
        self._ready("pkt-a", "a.py")
        self._ready("pkt-b", "b.py", acceptance=self.CHECK_NO_A)
        self._link("pkt-a", "pkt-b")
        code, _, err = self.cli("queue", "wave/w1", "--repo", str(self.repo), "--tasks", "pkt-a,pkt-b")
        self.assertEqual(code, 1)
        self.assertIn("rolling wave back", err)
        self.assertIsNotNone(self._merged_at("pkt-a"))
        self.assertIsNone(self._merged_at("pkt-b"))
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(next(g for g in state["goals"] if g["goal_id"] == "g1")["merged"], 1)


if __name__ == "__main__":
    unittest.main()
