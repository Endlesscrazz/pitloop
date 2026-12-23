"""`pitloop clean` stamps proved merges and records replay-safe insights receipts."""

from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pitloop.cli import _stamp_clean_merge, main
from pitloop.insights import build_insights_report
from pitloop.schema import SQLITE_DDL
from pitloop.state_machine import TaskStateMachine
from pitloop.worktree import WorktreeError, check_worktree_removable, resolve_branch_merge_proof

MERGE_COLUMNS_DDL = "    merged_at TEXT,\n    resolution TEXT,\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


class CleanMergeCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "pitloop.db"
        self.state = self.root / "state.json"
        for patcher in (
            patch.dict(os.environ, {"OCX_DISABLE_AUTO_SYNC": "1"}),
            patch("pitloop.cli.list_all_live_pane_ids", return_value=None),
            patch("pitloop.cli.list_herdr_agents", return_value=[]),
            patch("pitloop.cli.ensure_claude_worktree_trusted", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.repo = self.root / "demo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test")
        self.commit(self.repo, "README.md")

    def commit(self, repo: Path, name: str) -> str:
        (repo / name).write_text(f"{name}\n", encoding="utf-8")
        _git(repo, "add", name)
        _git(repo, "commit", "-m", f"add {name}")
        return _git(repo, "rev-parse", "HEAD")

    def cli(self, *argv: str, expect: int = 0) -> dict:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--db", str(self.db), "--state-out", str(self.state), *argv, "--json"])
        self.assertEqual(code, expect, err.getvalue())
        return json.loads(out.getvalue()) if code == 0 else {}

    def cut(self, task_id: str, *, commit: bool = True, base: str = "main") -> str:
        task = self.cli("cut", task_id, "--repo", str(self.repo), "--base", base, "--goal", task_id)["task"]
        if commit:
            self.commit(Path(task["worktree"]), f"{task_id}.txt")
        return task["branch"]

    def merge(self, branch: str, *, into: str = "main", ff: bool = False) -> str:
        _git(self.repo, "checkout", into)
        _git(self.repo, "merge", *(("--ff-only",) if ff else ("--no-ff", "-m", f"merge {branch}")), branch)
        sha = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "main")
        return sha

    def merge_on_origin(self, branch: str) -> str:
        """Merge on the hosting side: origin/main moves, local main stays stale."""
        origin, host = self.root / "origin.git", self.root / "host"
        _git(self.root, "init", "--bare", "-b", "main", str(origin))
        _git(self.repo, "remote", "add", "origin", str(origin))
        _git(self.repo, "push", "origin", "main", branch)
        _git(self.root, "clone", str(origin), str(host))
        _git(host, "config", "user.email", "host@example.com")
        _git(host, "config", "user.name", "Host")
        _git(host, "merge", "--no-ff", "-m", "merge PR", f"origin/{branch}")
        _git(host, "push", "origin", "main")
        _git(self.repo, "fetch", "origin")
        sha = _git(self.repo, "rev-parse", "refs/remotes/origin/main")
        self.assertNotEqual(sha, _git(self.repo, "rev-parse", "main"))
        return sha

    def machine(self) -> TaskStateMachine:
        machine = TaskStateMachine(self.db, self.state)
        self.addCleanup(machine.close)
        return machine

    def task(self, task_id: str):
        with TaskStateMachine(self.db, self.state) as machine:
            return machine.find_task(task_id)

    def rows(self, query: str) -> list[tuple]:
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute(query).fetchall()

    def receipts(self) -> list[dict]:
        return [json.loads(raw) for (raw,) in self.rows("SELECT payload FROM measurement_events ORDER BY sequence")]

    def metrics(self) -> tuple[int, int, int]:
        with closing(sqlite3.connect(self.db)) as conn:
            report = build_insights_report(conn)["time_and_friction"]
        return report["tasks_final_merged"], report["final_merge_count"], report["tasks_unresolved"]

    def assert_merged(self, task_id: str) -> None:
        task = self.task(task_id)
        self.assertEqual(task.resolution, "merged")
        self.assertTrue(task.merged_at.endswith("Z"), task.merged_at)
        self.assertIsNotNone(datetime.fromisoformat(task.merged_at.replace("Z", "+00:00")).tzinfo)

    def assert_no_credit(self, task_id: str) -> None:
        task = self.task(task_id)
        self.assertEqual((task.merged_at, task.resolution), (None, None))
        self.assertEqual(self.receipts(), [])
        self.assertEqual(self.metrics()[0], 0)


class SingleCleanTests(CleanMergeCase):
    def test_merge_commit_into_main_is_stamped_and_credited(self) -> None:
        branch = self.cut("one")
        branch_sha = _git(self.repo, "rev-parse", branch)
        merge_sha = self.merge(branch)
        payload = self.cli("clean", "one")
        self.assertTrue(payload["removal"]["deleted_branch"])
        self.assertEqual(payload["task"]["resolution"], "merged")
        self.assert_merged("one")  # stamped before the archive transition stored its task
        self.assertEqual(self.metrics(), (1, 1, 0))
        suffix = f"one:{merge_sha[:12]}:{branch_sha[:12]}"
        shared = {"batch_id": f"clean:{merge_sha[:12]}", "destination_ref": "main",
                  "destination_sha": merge_sha, "changes": {"one": branch_sha}}
        self.assertEqual(self.receipts(), [
            {**shared, "event_id": f"clean-int:{suffix}", "kind": "integration",
             "approval": "clean:git_ancestry", "action_id": f"clean-act:one:{merge_sha[:12]}"},
            {**shared, "event_id": f"clean-ver:{suffix}", "kind": "verification",
             "check": "clean:ancestor", "independent": True, "passed": True},
        ])

    def test_fast_forward_merge_is_credited(self) -> None:
        branch = self.cut("ff")
        merge_sha = self.merge(branch, ff=True)
        self.assertEqual(merge_sha, _git(self.repo, "rev-parse", branch))
        self.cli("clean", "ff")
        self.assert_merged("ff")
        self.assertEqual(self.metrics(), (1, 1, 0))

    def test_merge_into_origin_main_with_stale_local_main_is_credited(self) -> None:
        merge_sha = self.merge_on_origin(self.cut("remote"))
        self.cli("clean", "remote")
        self.assert_merged("remote")
        self.assertEqual(self.metrics(), (1, 1, 0))
        self.assertEqual({(e["destination_ref"], e["destination_sha"]) for e in self.receipts()},
                         {("origin/main", merge_sha)})
        self.assertEqual(self.receipts()[1]["check"], "clean:remote_default_ancestor")

    def test_squash_merge_is_credited_by_tree_equality(self) -> None:
        branch = self.cut("squashed")
        self.assertTrue(self.task("squashed").base_sha)
        _git(self.repo, "merge", "--squash", branch)
        _git(self.repo, "commit", "-m", "squash merge")
        tip = self.commit(self.repo, "later.txt")
        payload = self.cli("clean", "squashed")
        self.assertTrue(payload["removal"]["deleted_branch"])
        self.assert_merged("squashed")
        self.assertEqual(self.metrics(), (1, 1, 0))
        self.assertEqual({e["destination_sha"] for e in self.receipts()}, {tip})
        self.assertEqual(self.receipts()[1]["check"], "clean:tree_equal")

    def test_stamp_survives_a_stale_task_write(self) -> None:
        self.cut("stale", commit=False)
        machine = self.machine()
        stale = machine.find_task("stale")
        machine.stamp_task_merged(stale.project, "stale", merged_at="2026-12-20T00:00:00Z")
        with machine.connection:
            machine._store_task(stale)
        machine.transition_task(stale.project, "stale", "archived", source="clean")
        task = machine.find_task("stale")
        self.assertEqual((task.merged_at, task.resolution), ("2026-12-20T00:00:00Z", "merged"))
        self.assertEqual(task.to_dict()["resolution"], "merged")

    def test_failed_stamp_leaves_the_branch_for_a_rerun(self) -> None:
        branch = self.cut("retry")
        self.merge(branch)
        with patch("pitloop.cli.record_measurement", side_effect=ValueError("no receipt")):
            self.cli("clean", "retry", expect=1)
        self.assertTrue(_git(self.repo, "rev-parse", "--verify", branch))
        self.assert_no_credit("retry")  # the stamp rolled back with its receipts
        self.cli("clean", "retry")
        self.assert_merged("retry")
        self.assertEqual(self.metrics(), (1, 1, 0))


class SweepCleanTests(CleanMergeCase):
    def test_sweep_honors_the_fetched_remote_default(self) -> None:
        self.merge_on_origin(self.cut("swept"))
        self.cut("open")
        worktree = Path(self.task("swept").worktree)
        preview = self.cli("clean", "--merged", "--dry-run")
        self.assertEqual([c["task_id"] for c in preview["cleaned"]], ["swept"])
        self.assert_no_credit("swept")
        result = self.cli("clean", "--merged")
        self.assertEqual([c["task_id"] for c in result["cleaned"]], ["swept"])
        self.assertEqual([(s["task_id"], s["reason"]) for s in result["skipped"]], [("open", "unmerged")])
        self.assertFalse(worktree.exists())
        self.assert_merged("swept")
        self.assertIsNone(self.task("open").resolution)
        self.assertEqual(self.metrics(), (1, 1, 1))

    def test_explicit_into_never_falls_back_to_the_remote_default(self) -> None:
        self.merge_on_origin(self.cut("strict"))
        result = self.cli("clean", "--merged", "--into", "main")
        self.assertEqual([s["reason"] for s in result["skipped"]], ["unmerged"])
        self.cli("clean", "strict", "--into", "main", expect=1)
        self.assert_no_credit("strict")

    def test_tasks_sharing_one_destination_commit_all_keep_credit(self) -> None:
        # Same commit, two names: the batch must not drop the first task when the name drifts.
        for task_id, base in (("a", "main"), ("b", "HEAD")):
            self.merge(self.cut(task_id, base=base))
        self.cli("clean", "--merged")
        self.assertEqual(self.metrics(), (2, 1, 0))


class NoCreditTests(CleanMergeCase):
    def test_forced_clean_of_an_unmerged_branch(self) -> None:
        self.cut("forced")
        self.cli("clean", "forced", "--force")
        self.assertEqual(self.task("forced").state, "archived")
        self.assert_no_credit("forced")

    def test_branch_without_own_commits(self) -> None:
        self.cut("empty", commit=False)
        self.cli("clean", "empty")
        self.assert_no_credit("empty")

    def test_unknown_or_abbreviated_task_base(self) -> None:
        for task_id, base_sha in (("nobase", None), ("blank", ""), ("short", "abbreviate"), ("gone", "f" * 40)):
            with self.subTest(task_id):
                self.cut(task_id, commit=False)
                if base_sha == "abbreviate":
                    base_sha = _git(self.repo, "rev-parse", "--short", "main")
                with closing(sqlite3.connect(self.db)) as conn, conn:
                    conn.execute("UPDATE tasks SET base_sha = ? WHERE task_id = ?", (base_sha, task_id))
                self.cli("clean", task_id)
                self.assert_no_credit(task_id)

    def test_dry_run_writes_nothing(self) -> None:
        self.merge(self.cut("dry"))
        with closing(sqlite3.connect(self.db)) as conn:
            before = list(conn.iterdump())
        self.assertTrue(self.cli("clean", "dry", "--dry-run")["merged"])
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(list(conn.iterdump()), before)
        self.assert_no_credit("dry")

    def test_missing_branch_has_no_proof(self) -> None:
        branch = self.cut("missing")
        self.merge(branch)
        worktree = Path(self.task("missing").worktree)
        _git(self.repo, "worktree", "remove", str(worktree))
        _git(self.repo, "branch", "-D", branch)
        self.assertIsNone(check_worktree_removable(self.repo, worktree, branch=branch)["merge_proof"])
        self.cli("clean", "missing")
        self.assert_no_credit("missing")


class WaveTests(CleanMergeCase):
    def test_wave_merge_is_stamped_without_final_credit_then_upgraded(self) -> None:
        branch = self.cut("wave-task")
        _git(self.repo, "branch", "wave/demo", "main")
        self.merge(branch, into="wave/demo")
        self.cli("clean", "wave-task", "--into", "wave/demo", "--keep-branch")
        waved = self.task("wave-task")
        self.assertEqual(waved.resolution, "wave_merged")
        self.assertTrue(waved.merged_at)
        self.assertEqual((self.receipts(), self.metrics()[0]), ([], 0))

        self.merge("wave/demo")
        proof = resolve_branch_merge_proof(self.repo, branch, "main", task_base_sha=waved.base_sha)
        _stamp_clean_merge(self.machine(), waved, proof)
        self.assertEqual((self.task("wave-task").resolution, self.task("wave-task").merged_at),
                         ("merged", waved.merged_at))
        self.assertEqual(self.metrics(), (1, 1, 0))

    def test_stamp_order_never_downgrades_or_moves_the_first_time(self) -> None:
        self.cut("order", commit=False)
        machine = self.machine()
        project = machine.find_task("order").project
        for resolution, merged_at, expected in (
            ("wave_merged", "2026-12-01T00:00:00Z", "wave_merged"),
            ("wave_merged", "2026-12-02T00:00:00Z", "wave_merged"),
            ("merged", "2026-12-03T00:00:00Z", "merged"),
            ("merged", "2026-12-04T00:00:00Z", "merged"),
            ("wave_merged", "2026-12-05T00:00:00Z", "merged"),
        ):
            machine.stamp_task_merged(project, "order", merged_at=merged_at, resolution=resolution)
            task = machine.find_task("order")
            self.assertEqual((task.merged_at, task.resolution), ("2026-12-01T00:00:00Z", expected))
        with self.assertRaises(ValueError):
            machine.stamp_task_merged(project, "order", merged_at="2026-12-06T00:00:00Z", resolution="squashed")

    def test_wave_ref_spellings_never_grant_final_credit(self) -> None:
        branch = self.cut("spelled")
        self.merge(branch)
        task = self.task("spelled")
        proof = resolve_branch_merge_proof(self.repo, branch, "main", task_base_sha=task.base_sha)
        for ref in ("wave/r1", "refs/heads/wave/r1", "origin/wave/r1", "remotes/origin/wave/r1",
                    "refs/remotes/origin/wave/r1"):
            _stamp_clean_merge(self.machine(), task, {**proof, "destination_ref": ref})
            self.assertEqual((self.task("spelled").resolution, self.receipts()), ("wave_merged", []), ref)

    def test_head_on_a_wave_branch_never_grants_final_credit(self) -> None:
        _git(self.repo, "branch", "wave/r1", "main")
        for task_id, target in (("single", "single"), ("sweep", "--merged")):
            with self.subTest(task_id):
                self.merge(self.cut(task_id, base="HEAD"), into="wave/r1")
                _git(self.repo, "checkout", "wave/r1")
                self.cli("clean", target)
                _git(self.repo, "checkout", "main")
                self.assertEqual(self.task(task_id).resolution, "wave_merged")
                self.assertEqual((self.receipts(), self.metrics()[0]), ([], 0))
        for detach in (False, True):  # HEAD on main, or detached, stays a final destination
            task_id = f"final-{detach}".lower()
            self.merge(self.cut(task_id, base="HEAD"))
            if detach:
                _git(self.repo, "checkout", "--detach")
            self.cli("clean", task_id)
            self.assert_merged(task_id)


class MergeProofTests(CleanMergeCase):
    def test_head_fallback_names_head(self) -> None:
        branch = self.cut("fallback")
        merge_sha = self.merge(branch)
        base_sha = self.task("fallback").base_sha
        proof = resolve_branch_merge_proof(self.repo, branch, "gone", task_base_sha=base_sha)
        self.assertEqual(proof, {
            "destination_ref": "HEAD", "destination_sha": merge_sha, "match_kind": "ancestor",
            "branch_sha": _git(self.repo, "rev-parse", branch), "has_own_commits": True,
        })
        self.assertIsNone(resolve_branch_merge_proof(
            self.repo, branch, "gone", task_base_sha=base_sha, strict_base_ref=True))

    def test_tree_equal_match_and_unproved_branches(self) -> None:
        branch = self.cut("recut")
        self.assertIsNone(resolve_branch_merge_proof(self.repo, branch, "main"))
        self.assertIsNone(resolve_branch_merge_proof(self.repo, "pitloop/absent", "main"))
        with self.assertRaises(WorktreeError):
            check_worktree_removable(self.repo, self.root / "none", branch=branch)
        _git(self.repo, "merge", "--squash", branch)
        _git(self.repo, "commit", "-m", "squash merge")
        tip = self.commit(self.repo, "later.txt")
        for base_ref, named in (("main", "main"), ("gone", "HEAD")):
            proof = resolve_branch_merge_proof(self.repo, branch, base_ref)
            self.assertEqual((proof["match_kind"], proof["destination_ref"], proof["destination_sha"]),
                             ("tree_equal", named, tip))
            self.assertFalse(proof["has_own_commits"])  # no recorded task base: fail closed

    def test_replay_with_ref_and_match_kind_drift(self) -> None:
        branch = self.cut("drift")
        self.merge(branch)
        task = self.task("drift")
        proof = resolve_branch_merge_proof(self.repo, branch, "main", task_base_sha=task.base_sha)
        remote = {**proof, "destination_ref": "origin/main", "match_kind": "remote_default_ancestor"}
        for replay in (remote, proof, remote):
            _stamp_clean_merge(self.machine(), task, replay)
        self.assertEqual([e["destination_ref"] for e in self.receipts()], ["origin/main"] * 2)
        self.assertEqual(self.metrics(), (1, 1, 0))


class LegacyDatabaseTests(CleanMergeCase):
    def test_legacy_rows_stay_null_beside_a_stamped_row(self) -> None:
        legacy = SQLITE_DDL.replace(MERGE_COLUMNS_DDL, "")
        self.assertNotEqual(legacy, SQLITE_DDL)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(legacy)
            conn.execute(
                "INSERT INTO tasks (project, task_id, repo_root, branch, base_ref, goal, state, created_at, updated_at) "
                "VALUES ('demo', 'old', ?, 'pitloop/old', 'main', 'g', 'archived', "
                "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')", (str(self.repo),),
            )
            conn.commit()
            before = conn.execute("SELECT * FROM tasks").fetchall()
        for _ in range(2):  # the second open finds a current schema
            self.assertEqual((self.task("old").merged_at, self.task("old").resolution), (None, None))
        self.assertEqual([row[:-2] for row in self.rows("SELECT * FROM tasks")], before)
        self.merge(self.cut("new"))
        self.cli("clean", "new")
        self.assert_merged("new")
        self.assertEqual(self.rows("SELECT merged_at, resolution FROM tasks WHERE task_id = 'old'"), [(None, None)])


if __name__ == "__main__":
    unittest.main()
