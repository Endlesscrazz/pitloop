"""Hermetic tests for rollback-safe Goals Rollup sidecar tables, state machine, reconciler, and CLI."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from ocx import cli
from ocx.contracts import build_contract
from ocx.reconciler import read_state, reconcile_state, write_state_atomic
from ocx.schema import LEDGER_TABLES_DDL, GoalSummary, StateSnapshot, schema_is_current
from ocx.state_machine import (
    GoalNotFoundError, TaskNotFoundError, TaskStateMachine, list_goals_from_connection,
)

EXPECTED_TASKS_COLUMNS = [
    "project",
    "task_id",
    "repo_root",
    "branch",
    "base_ref",
    "base_sha",
    "worktree",
    "goal",
    "acceptance_cmd",
    "allowed_paths_json",
    "tier",
    "executor",
    "model",
    "state",
    "herdr_pane_id",
    "herdr_agent",
    "herdr_state",
    "backend",
    "review_rounds",
    "last_review_lane",
    "reason",
    "created_at",
    "updated_at",
    "started_at",
    "completed_at",
    "planner_pane_id",
    "planner_session",
    "attempt_id",
    "merged_at",
    "resolution",
]


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_repo(parent: Path, name: str = "repo-alpha") -> Path:
    repo = parent / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


class GoalsRollupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "ocx.db"
        self.state_path = self.root / "state.json"

        # Keep CLI status/clean tests 100% hermetic from any live terminal multiplexer.
        p1 = mock.patch("ocx.cli.list_all_live_pane_ids", return_value=None)
        p2 = mock.patch("ocx.cli.list_herdr_agents", return_value=[])
        p3 = mock.patch("ocx.cli.ensure_claude_worktree_trusted", return_value=None)
        for patcher in (p1, p2, p3):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", str(self.db_path), "--state-out", str(self.state_path), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_tasks_table_columns_unchanged_and_sidecar_tables_present(self) -> None:
        with TaskStateMachine(self.db_path, self.state_path) as machine:
            task_cols = [
                row[1]
                for row in machine.connection.execute("PRAGMA table_info(tasks)").fetchall()
            ]
            self.assertEqual(task_cols, EXPECTED_TASKS_COLUMNS)

            goal_cols = [
                row[1]
                for row in machine.connection.execute("PRAGMA table_info(goals)").fetchall()
            ]
            self.assertEqual(
                goal_cols,
                [
                    "goal_id",
                    "title",
                    "project",
                    "wave_branch",
                    "planned_sessions",
                    "status",
                    "created_at",
                    "updated_at",
                    "owner_planner",
                    "spec_path",
                    "spec_sha256",
                    "result_summary",
                    "checks_json",
                    "limits_json",
                    "allowed_reviewers_json",
                    "allowed_executors_json",
                ],
            )

            link_cols = [
                row[1]
                for row in machine.connection.execute("PRAGMA table_info(task_goals)").fetchall()
            ]
            self.assertEqual(link_cols, ["project", "task_id", "goal_id", "merged_at"])

    def test_empty_goals_omits_goals_key_for_backward_compatibility(self) -> None:
        with TaskStateMachine(self.db_path, self.state_path) as machine:
            contract = build_contract(
                task_id="t-solo",
                project="repo-alpha",
                repo_root=str(self.root / "repo-alpha"),
                goal="Standalone task",
            )
            machine.create_task(contract, now_iso="2026-12-01T10:00:00Z")

        raw_state = read_state(self.state_path)
        self.assertIsNotNone(raw_state)
        assert raw_state is not None
        self.assertNotIn("goals", raw_state)

        code, out, err = self._run_cli(["status", "--json"])
        self.assertEqual(code, 0, err)
        parsed = json.loads(out)
        self.assertNotIn("goals", parsed)

        # StateSnapshot with empty list also omits "goals".
        empty_snap = StateSnapshot(
            version=1,
            updated_at="2026-12-01T10:00:00Z",
            counts={"needs_you": 0, "ready_to_merge": 0, "running": 0, "failed": 0},
            tasks=[],
            goals=[],
        )
        self.assertNotIn("goals", empty_snap.to_dict())

    def test_reconciler_round_trips_goals_atomically(self) -> None:
        summary = GoalSummary(
            goal_id="goal-rt",
            title="Round-trip goal",
            project="repo-alpha",
            wave_branch="wave/w1",
            planned=4,
            running=1,
            ready=1,
            merged=1,
            needs_you=1,
            failed=0,
        )
        snap = reconcile_state([], [], now_iso="2026-12-01T12:00:00Z", goals=[summary])
        write_state_atomic(snap, self.state_path)
        loaded = read_state(self.state_path)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["goals"], [summary.to_dict()])

    def test_full_goal_rollup_counts_sqlite_state_json_and_cli_status(self) -> None:
        repo = _init_repo(self.root, "repo-alpha")

        code, out, err = self._run_cli([
            "goal", "create", "ship-v2",
            "--title", "Ship release v2",
            "--project", "repo-alpha",
            "--wave", "wave/v2",
            "--planned", "5",
            "--json",
        ])
        self.assertEqual(code, 0, err)
        created = json.loads(out)
        self.assertEqual(created["goal_id"], "ship-v2")
        self.assertEqual(created["planned_sessions"], 5)
        self.assertEqual(created["status"], "active")

        with TaskStateMachine(self.db_path, self.state_path) as machine:
            for tid, state in (
                ("t-run", "running"),
                ("t-need", "needs_you"),
                ("t-ready", "ready_to_merge"),
                ("t-fail", "failed"),
                ("t-clean", "ready_to_merge"),
            ):
                contract = build_contract(
                    task_id=tid,
                    project="repo-alpha",
                    repo_root=str(repo),
                    goal=f"Work on {tid}",
                )
                machine.create_task(contract, publish=False, now_iso="2026-12-01T10:00:00Z")
                machine.transition_task(
                    "repo-alpha", tid, "running", source="test", publish=False, now_iso="2026-12-01T10:01:00Z"
                )
                if state != "running":
                    machine.transition_task(
                        "repo-alpha", tid, state, source="test", publish=False, now_iso="2026-12-01T10:02:00Z"
                    )
                machine.link_task_to_goal("ship-v2", "repo-alpha", tid, publish=False, now_iso="2026-12-01T10:02:30Z")

            # Clean/archive t-clean via source="clean" -> automatically sets task_goals.merged_at!
            machine.transition_task(
                "repo-alpha",
                "t-clean",
                "archived",
                source="clean",
                reason="worktree removed and archived",
                publish=True,
                now_iso="2026-12-01T10:05:00Z",
            )

            merged_at_row = machine.connection.execute(
                "SELECT merged_at FROM task_goals WHERE project = ? AND task_id = ?",
                ("repo-alpha", "t-clean"),
            ).fetchone()
            self.assertEqual(merged_at_row["merged_at"], "2026-12-01T10:05:00Z")

            summaries = machine.list_goals()
            self.assertEqual(len(summaries), 1)
            expected = GoalSummary(
                goal_id="ship-v2",
                title="Ship release v2",
                project="repo-alpha",
                wave_branch="wave/v2",
                planned=5,
                running=1,
                ready=1,
                merged=1,
                needs_you=1,
                failed=1,
            )
            self.assertEqual(summaries[0], expected)

        # Assert exact counts in state.json
        state = read_state(self.state_path)
        self.assertIsNotNone(state)
        assert state is not None
        self.assertEqual(state["goals"], [expected.to_dict()])

        # Assert exact counts in `ocx status --json`
        code, status_json_out, err = self._run_cli(["status", "--json"])
        self.assertEqual(code, 0, err)
        status_payload = json.loads(status_json_out)
        self.assertEqual(status_payload["goals"], [expected.to_dict()])

        # Assert human `ocx status` prints compact Goals: header
        code, status_text, err = self._run_cli(["status"])
        self.assertEqual(code, 0, err)
        self.assertIn("Goals:", status_text)
        self.assertIn("ship-v2: 1/5 merged · 1 live · 1 ready · 1 needs_you · 1 failed", status_text)

        # Assert `ocx goal status ship-v2 --json` returns detailed rollup + linked tasks
        code, gstat_out, err = self._run_cli(["goal", "status", "ship-v2", "--json"])
        self.assertEqual(code, 0, err)
        gstat = json.loads(gstat_out)
        self.assertEqual(gstat["merged"], 1)
        self.assertEqual(gstat["planned"], 5)
        self.assertEqual(len(gstat["tasks"]), 5)

        # Assert `ocx goal status` (no id) returns active goals
        code, all_gstat_out, err = self._run_cli(["goal", "status", "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(all_gstat_out)["goals"], [expected.to_dict()])

    def test_cut_with_goal_id_links_automatically_and_rejects_unknown_goal(self) -> None:
        repo = _init_repo(self.root, "repo-alpha")

        code, _, err = self._run_cli([
            "goal", "create", "wave-1", "--title", "Wave 1", "--project", "repo-alpha", "--planned", "2",
        ])
        self.assertEqual(code, 0, err)

        # Cutting with an unknown goal fails cleanly without creating a worktree.
        bad_wt = self.root / "wt-bad"
        code, _, err = self._run_cli([
            "cut", "pkt-bad",
            "--repo", str(repo),
            "--worktree", str(bad_wt),
            "--goal", "Should fail",
            "--goal-id", "does-not-exist",
            "--executor", "claude",
        ])
        self.assertEqual(code, 1)
        self.assertIn("Goal not found", err)
        self.assertFalse(bad_wt.exists())

        # Cutting with a valid --goal-id links the task immediately and publishes state.json.
        wt = self.root / "wt-ok"
        code, out, err = self._run_cli([
            "cut", "pkt-ok",
            "--repo", str(repo),
            "--worktree", str(wt),
            "--goal", "Implement linked task",
            "--goal-id", "wave-1",
            "--executor", "claude",
            "--json",
        ])
        self.assertEqual(code, 0, err)
        cut_payload = json.loads(out)
        self.assertEqual(cut_payload["goal_link"]["goal_id"], "wave-1")
        self.assertEqual(cut_payload["goal_link"]["task_id"], "pkt-ok")

        # Verify task_goals row and state.json
        with TaskStateMachine(self.db_path, self.state_path) as machine:
            linked = machine.list_goal_tasks("wave-1")
            self.assertEqual(len(linked), 1)
            self.assertEqual(linked[0]["task_id"], "pkt-ok")

        state = read_state(self.state_path)
        assert state is not None
        self.assertEqual(len(state["goals"]), 1)
        self.assertEqual(state["goals"][0]["goal_id"], "wave-1")
        self.assertEqual(state["goals"][0]["planned"], 2)

    def test_planned_scales_up_when_more_tasks_linked_than_planned_sessions(self) -> None:
        with TaskStateMachine(self.db_path, self.state_path) as machine:
            machine.create_goal("scale-g", "Auto-scale planned", planned_sessions=2)
            for idx in range(1, 5):
                tid = f"task-{idx}"
                c = build_contract(task_id=tid, project="repo-alpha", repo_root="/tmp/repo-alpha", goal=tid)
                machine.create_task(c, publish=False)
                if idx == 1:
                    machine.transition_task("repo-alpha", tid, "running", source="test", publish=False)
                    machine.transition_task("repo-alpha", tid, "verifying", source="test", publish=False)
                elif idx == 2:
                    machine.transition_task("repo-alpha", tid, "running", source="test", publish=False)
                    machine.transition_task("repo-alpha", tid, "reviewing", source="test", publish=False)
                elif idx == 3:
                    machine.transition_task("repo-alpha", tid, "held", source="hold", reason="waiting", publish=False)
                # idx == 4 remains queued
                machine.link_task_to_goal("scale-g", "repo-alpha", tid, publish=False)

            machine.publish_state()
            summaries = machine.list_goals()
            self.assertEqual(len(summaries), 1)
            g = summaries[0]
            self.assertEqual(g.planned, 4)  # max(2, 4)
            self.assertEqual(g.running, 2)  # verifying + reviewing
            self.assertEqual(g.needs_you, 1)  # held
            self.assertEqual(g.ready, 0)
            self.assertEqual(g.merged, 0)
            self.assertEqual(g.failed, 0)

    def test_goal_lifecycle_update_done_filtering_link_merged_and_clean_merged(self) -> None:
        with TaskStateMachine(self.db_path, self.state_path) as machine:
            machine.create_goal("g-done", "Finish milestone", project="repo-alpha", planned_sessions=2)
            for tid in ("t-1", "t-2"):
                c = build_contract(task_id=tid, project="repo-alpha", repo_root="/tmp/repo-alpha", goal=tid)
                machine.create_task(c, publish=False)
                machine.transition_task("repo-alpha", tid, "running", source="test", publish=False)
                machine.link_task_to_goal("g-done", "repo-alpha", tid, publish=False)

            # Explicit CLI `goal link --merged` marks merged even before archive
            code, link_out, err = self._run_cli([
                "goal", "link", "g-done", "t-1", "--project", "repo-alpha", "--merged", "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertIsNotNone(json.loads(link_out)["merged_at"])

            # `clean:merged` transition automatically marks t-2 merged
            machine.transition_task(
                "repo-alpha", "t-2", "archived", source="clean:merged", now_iso="2026-12-01T11:00:00Z",
            )

            g = machine.list_goals()[0]
            self.assertEqual((g.merged, g.running, g.planned), (2, 0, 2))

            # Update goal to done via CLI -> excluded from active state.json & default list, included with --all
            code, upd_out, err = self._run_cli([
                "goal", "update", "g-done", "--status", "done", "--title", "Milestone complete", "--json",
            ])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(upd_out)["status"], "done")
            self.assertEqual(json.loads(upd_out)["title"], "Milestone complete")

            state = read_state(self.state_path)
            assert state is not None
            self.assertNotIn("goals", state)

            code, list_active, err = self._run_cli(["goal", "list", "--json"])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(list_active), [])

            code, list_all, err = self._run_cli(["goal", "list", "--all", "--json"])
            self.assertEqual(code, 0, err)
            all_rows = json.loads(list_all)
            self.assertEqual(len(all_rows), 1)
            self.assertEqual(all_rows[0]["goal_id"], "g-done")
            self.assertEqual(all_rows[0]["merged"], 2)

    def test_goal_validation_and_error_handling(self) -> None:
        with TaskStateMachine(self.db_path, self.state_path) as machine:
            for bad_id in ("", "has space", "bad/slash", "semi;colon"):
                with self.assertRaises(ValueError):
                    machine.create_goal(bad_id, "Valid title")
            with self.assertRaises(ValueError):
                machine.create_goal("ok-id", "   ")
            with self.assertRaises(ValueError):
                machine.create_goal("ok-id", "Valid", planned_sessions=-1)

            machine.create_goal("ok-id", "Valid")
            with self.assertRaises(ValueError):
                machine.create_goal("ok-id", "Duplicate")

            with self.assertRaises(ValueError):
                machine.update_goal("ok-id", status="cancelled")
            with self.assertRaises(GoalNotFoundError):
                machine.update_goal("missing-goal", title="Nope")
            with self.assertRaises(GoalNotFoundError):
                machine.link_task_to_goal("missing-goal", "repo-alpha", "t1")
            with self.assertRaises(TaskNotFoundError):
                machine.link_task_to_goal("ok-id", "repo-alpha", "missing-task")

    def test_owner_planner_create_update_cli_and_state_json(self) -> None:
        code, out, _ = self._run_cli(["goal", "create", "g-own", "--title", "Owned", "--owner", "app-planner", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["owner_planner"], "app-planner")

        code, _, _ = self._run_cli(["goal", "create", "g-free", "--title", "Unowned"])
        self.assertEqual(code, 0)

        code, out, _ = self._run_cli(["goal", "list"])
        self.assertEqual(code, 0)
        own_line = next(line for line in out.splitlines() if "g-own" in line)
        free_line = next(line for line in out.splitlines() if "g-free" in line)
        self.assertIn("owner=app-planner", own_line)
        self.assertNotIn("owner=", free_line)

        state = read_state(self.state_path)
        assert state is not None
        by_id = {g["goal_id"]: g for g in state["goals"]}
        self.assertEqual(by_id["g-own"]["owner_planner"], "app-planner")
        self.assertNotIn("owner_planner", by_id["g-free"])

        code, out, _ = self._run_cli(["goal", "update", "g-free", "--owner", "infra-planner", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["owner_planner"], "infra-planner")
        # Updating something else keeps the owner.
        code, out, _ = self._run_cli(["goal", "update", "g-free", "--title", "Renamed", "--json"])
        self.assertEqual(json.loads(out)["owner_planner"], "infra-planner")
        state = read_state(self.state_path)
        assert state is not None
        by_id = {g["goal_id"]: g for g in state["goals"]}
        self.assertEqual(by_id["g-free"]["owner_planner"], "infra-planner")

    def test_goal_summary_omits_owner_planner_when_unset(self) -> None:
        self.assertNotIn("owner_planner", GoalSummary(goal_id="a", title="A").to_dict())
        self.assertEqual(
            GoalSummary(goal_id="a", title="A", owner_planner="p").to_dict()["owner_planner"], "p",
        )

    def test_list_goals_from_connection_tolerates_legacy_goals_table_without_owner_planner(self) -> None:
        # No TaskStateMachine is opened, so the additive migration never runs.
        legacy = sqlite3.connect(self.db_path)
        legacy.row_factory = sqlite3.Row
        legacy.executescript(
            """
            CREATE TABLE goals (
                goal_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                project TEXT,
                wave_branch TEXT,
                planned_sessions INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE task_goals (
                project TEXT NOT NULL,
                task_id TEXT NOT NULL,
                goal_id TEXT NOT NULL,
                merged_at TEXT,
                PRIMARY KEY (project, task_id)
            );
            CREATE TABLE tasks (project TEXT NOT NULL, task_id TEXT NOT NULL, state TEXT NOT NULL);
            INSERT INTO goals VALUES ('legacy-1', 'Legacy one', 'repo-alpha', NULL, 3, 'active',
                '2026-11-01T00:00:00Z', '2026-11-02T00:00:00Z');
            INSERT INTO goals VALUES ('legacy-done', 'Legacy done', NULL, NULL, 1, 'done',
                '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z');
            """
        )
        try:
            active = list_goals_from_connection(legacy)
            everything = list_goals_from_connection(legacy, include_done=True)
            cols = [row[1] for row in legacy.execute("PRAGMA table_info(goals)")]
        finally:
            legacy.close()
        self.assertEqual([g.goal_id for g in active], ["legacy-1"])
        self.assertIsNone(active[0].owner_planner)
        self.assertEqual(active[0].planned, 3)
        self.assertNotIn("owner_planner", active[0].to_dict())
        self.assertEqual({g.goal_id for g in everything}, {"legacy-1", "legacy-done"})
        # The read path must not migrate: the column stays absent.
        self.assertNotIn("owner_planner", cols)

    def test_list_goals_from_connection_reports_owner_when_column_exists(self) -> None:
        with TaskStateMachine(self.db_path, self.state_path) as machine:
            machine.create_goal("g-own", "Owned", owner_planner="app-planner")
            summaries = list_goals_from_connection(machine.connection)
        self.assertEqual(summaries[0].owner_planner, "app-planner")

    def test_additive_migration_adds_owner_planner_to_older_db(self) -> None:
        legacy = sqlite3.connect(self.db_path)
        legacy.executescript(
            """
            CREATE TABLE goals (
                goal_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                project TEXT,
                wave_branch TEXT,
                planned_sessions INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO goals VALUES ('old-goal', 'Old', NULL, NULL, 2, 'active',
                '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z');
            """
        )
        legacy.commit()
        legacy.close()

        for _ in range(2):  # second open proves the migration is idempotent
            with TaskStateMachine(self.db_path, self.state_path) as machine:
                cols = [row[1] for row in machine.connection.execute("PRAGMA table_info(goals)")]
                self.assertEqual(cols.count("owner_planner"), 1)
                old = machine.get_goal("old-goal")
                assert old is not None
                self.assertIsNone(old["owner_planner"])
        with TaskStateMachine(self.db_path, self.state_path) as machine:
            machine.update_goal("old-goal", owner_planner="legacy-planner")
            summaries = machine.list_goals()
            self.assertEqual(summaries[0].owner_planner, "legacy-planner")
        state = read_state(self.state_path)
        assert state is not None
        self.assertEqual(state["goals"][0]["owner_planner"], "legacy-planner")

    def test_recut_archived_task_clears_old_goal_link_and_empty_goal_id_rejected(self) -> None:
        with TaskStateMachine(self.db_path, self.state_path) as machine:
            machine.create_goal("old-goal", "Old Wave", project="repo-alpha", planned_sessions=1)
            c = build_contract(task_id="reuse-me", project="repo-alpha", repo_root="/tmp/repo-alpha", goal="v1")
            machine.create_task(c, publish=False)
            machine.link_task_to_goal("old-goal", "repo-alpha", "reuse-me", publish=False)
            machine.transition_task("repo-alpha", "reuse-me", "running", source="test", publish=False)
            machine.transition_task("repo-alpha", "reuse-me", "archived", source="clean", publish=False)
            self.assertEqual(machine.list_goals()[0].merged, 1)

            # Re-cutting the archived task clears its stale task_goals link so it does not count as merged
            c2 = build_contract(task_id="reuse-me", project="repo-alpha", repo_root="/tmp/repo-alpha", goal="v2")
            machine.create_task(c2, publish=True)
            self.assertEqual(machine.list_goals()[0].merged, 0)
            self.assertEqual(machine.list_goal_tasks("old-goal"), [])

        # Empty --goal-id fails closed
        repo = _init_repo(self.root, "repo-empty")
        code, _, err = self._run_cli([
            "cut", "empty-goal-task", "--repo", str(repo), "--goal", "test", "--goal-id", "", "--json",
        ])
        self.assertEqual(code, 1)
        self.assertIn("Goal", err)


class GoalContractStorageTests(unittest.TestCase):
    """goal create/update --from-file: the 7 nullable contract columns beside legacy rows."""

    CONTRACT = (
        "spec_path", "spec_sha256", "result_summary", "checks_json", "limits_json",
        "allowed_reviewers_json", "allowed_executors_json",
    )
    setUp = GoalsRollupTests.setUp
    _run_cli = GoalsRollupTests._run_cli

    def _goal_file(self, goal_id: str = "locked", extra: str = "", name: str = "goal.toml") -> Path:
        path = self.root / name
        path.write_text(
            f'[goal]\ngoal_id = "{goal_id}"\ntitle = "Locked goal"\nproject = "repo-alpha"\n'
            f'[limits]\nspend_cap_usd = 5.0\n{extra}\n'
            '[[tasks]]\ntask_id = "t1"\ngoal = "Do one thing"\nallowed_paths = ["app.py"]\n'
            'acceptance_cmd = "true"\n',
            encoding="utf-8",
        )
        return path

    def test_from_file_row_and_legacy_null_row_coexist(self) -> None:
        code, _, err = self._run_cli(["goal", "create", "legacy", "--title", "Legacy", "--owner", "lead"])
        self.assertEqual(code, 0, err)
        path = self._goal_file(extra=(
            '[executors]\nallowed_executors = ["codex"]\nmodels = ["standard"]\n'
            '[reviewers]\nallowed = ["claude"]\n[result]\nsummary = "it works"\n'
            '[[checks]]\nid = "c1"\ncmd = "true"\n'
        ))
        code, out, err = self._run_cli(["goal", "create", "locked", "--from-file", str(path), "--json"])
        self.assertEqual(code, 0, err)
        created = json.loads(out)
        self.assertEqual((created["title"], created["project"], created["wave_branch"], created["planned_sessions"]),
                         ("Locked goal", "repo-alpha", "wave/locked", 1))
        self.assertEqual(created["spec_path"], str(path.resolve()))
        self.assertEqual(created["spec_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(json.loads(created["allowed_executors_json"]), {"executors": ["codex"], "models": ["standard"]})
        self.assertEqual(json.loads(created["allowed_reviewers_json"]), {"reviewers": ["claude"]})
        self.assertEqual(created["result_summary"], "it works")
        self.assertEqual(json.loads(created["checks_json"]), [{"id": "c1", "cmd": "true"}])
        self.assertEqual(json.loads(created["limits_json"]), {"spend_cap_usd": 5.0})

        with TaskStateMachine(self.db_path, self.state_path) as machine:
            legacy = machine.get_goal("legacy")
            assert legacy is not None
            self.assertEqual([legacy[column] for column in self.CONTRACT], [None] * 7)
            summaries = {g.goal_id: g.to_dict() for g in machine.list_goals()}
        self.assertFalse(set(self.CONTRACT) & set(summaries["legacy"]))
        self.assertEqual(summaries["locked"]["spec_sha256"], created["spec_sha256"])
        for goal_id in ("legacy", "locked"):
            code, out, err = self._run_cli(["goal", "status", goal_id, "--json"])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["goal_id"], goal_id)

    def test_update_from_file_replaces_the_whole_contract(self) -> None:
        first = self._goal_file(extra='[executors]\nallowed = ["codex"]\n[goal.result]\n')
        first.write_text(
            first.read_text(encoding="utf-8").replace("[goal]\n", '[goal]\nowner_planner = "lead"\n')
            .replace("[goal.result]\n", ""), encoding="utf-8",
        )
        self.assertEqual(self._run_cli(["goal", "create", "locked", "--from-file", str(first)])[0], 0)
        second = self._goal_file(name="second.toml")
        code, out, err = self._run_cli(
            ["goal", "update", "locked", "--from-file", str(second), "--status", "paused", "--json"])
        self.assertEqual(code, 0, err)
        updated = json.loads(out)
        self.assertEqual(updated["status"], "paused")
        self.assertIsNone(updated["allowed_executors_json"])
        self.assertIsNone(updated["owner_planner"])
        self.assertEqual(updated["spec_path"], str(second.resolve()))

    def test_from_file_refusals_store_nothing(self) -> None:
        path = self._goal_file()
        for argv in (
            ["goal", "create", "other-id", "--from-file", str(path)],
            ["goal", "create", "locked", "--from-file", str(path), "--project", "elsewhere"],
            ["goal", "create", "locked", "--from-file", str(self._goal_file(extra="[executor]\n", name="bad.toml"))],
        ):
            code, _, err = self._run_cli(argv)
            self.assertEqual(code, 1, err)
        with TaskStateMachine(self.db_path, self.state_path) as machine:
            self.assertEqual(machine.list_goals(include_done=True), [])
        with self.assertRaises(SystemExit) as raised:
            self._run_cli(["goal", "create", "locked", "--title", "T", "--from-file", str(path)])
        self.assertEqual(raised.exception.code, 2)

    def test_upgraded_ledger_reads_as_current_after_one_open(self) -> None:
        with TaskStateMachine(self.db_path, self.state_path):
            pass
        with contextlib.closing(sqlite3.connect(self.db_path)) as previous, previous:
            for table, column in [("goals", name) for name in self.CONTRACT] + [("loop_runs", "override_json")]:
                previous.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        with TaskStateMachine(self.db_path, self.state_path) as machine:
            self.assertTrue(schema_is_current(machine.connection, LEDGER_TABLES_DDL))

    def test_owner_planner_era_db_gains_the_contract_columns_once(self) -> None:
        with contextlib.closing(sqlite3.connect(self.db_path)) as legacy:
            legacy.executescript(
                "CREATE TABLE goals (goal_id TEXT PRIMARY KEY, title TEXT NOT NULL, project TEXT, wave_branch TEXT, "
                "planned_sessions INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active', "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, owner_planner TEXT);"
                "INSERT INTO goals VALUES ('old', 'Old', NULL, NULL, 1, 'active', 'now', 'now', NULL);"
            )
        for _ in range(2):
            with TaskStateMachine(self.db_path, self.state_path) as machine:
                columns = [row[1] for row in machine.connection.execute("PRAGMA table_info(goals)")]
                old = machine.get_goal("old")
            assert old is not None
            for column in self.CONTRACT:
                self.assertEqual(columns.count(column), 1)
                self.assertIsNone(old[column])


if __name__ == "__main__":
    unittest.main()
