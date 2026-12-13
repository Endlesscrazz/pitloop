"""Real-CLI end-to-end proofs for the unattended loop's safety guards.

Every CLI test runs \`pitloop loop start --execute\` through the real \`_loop\` and
\`_build_loop_callbacks\` path. The worker is a real external process: a configured custom
harness launches a tiny Python script (written to the test's temp dir) that edits, commits,
tampers, and prints usage exactly as its scenario says. Worker, verify, and merge callbacks
are never replaced. Engine-only guarantees (missing critic, cost classification) are
proven directly against \`run_unattended_loop\` with counting callbacks.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ocx.cli import main
from ocx.loop_engine import (
    EnvelopeValidationError,
    GoalEnvelope,
    LoopTaskSpec,
    classify_operation_cost,
    compute_hook_set_hash,
    resolve_loop_hook_paths,
    run_unattended_loop,
    validate_goal_envelope,
)
from ocx.schema import SQLITE_DDL

GIT = shutil.which("git") or "git"

WORKER_SCRIPT = r'''
import json, os, stat, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
GIT = %(git)r


def git(worktree, *args):
    subprocess.run(
        [GIT, "-C", str(worktree), "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True,
    )


worktree = Path(sys.argv[1])
task_id = Path(sys.argv[2]).name[: -len(".prompt.md")]
calls = HERE / "calls.jsonl"
prior = 0
if calls.exists():
    prior = sum(1 for line in calls.read_text().splitlines() if json.loads(line)["task_id"] == task_id)
with calls.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"task_id": task_id, "index": prior}) + "\n")

steps = json.loads((HERE / "scenario.json").read_text()).get(task_id, [{}])
step = steps[min(prior, len(steps) - 1)]
touched = []
for rel, text in step.get("write", {}).items():
    target = worktree / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    touched.append(rel)
for rel in step.get("delete", []):
    (worktree / rel).unlink()
    touched.append(rel)
if touched:
    git(worktree, "add", "-A", "--", *touched)
    git(worktree, "commit", "-q", "-m", "fixture %%s round %%d" %% (task_id, prior + 1))
tamper = step.get("tamper")
if tamper:
    hook = Path(tamper["path"])
    if tamper["op"] == "edit":
        hook.write_text(hook.read_text() + "\n# tampered\n", encoding="utf-8")
    elif tamper["op"] == "delete":
        hook.unlink()
    elif tamper["op"] == "unreadable":
        os.chmod(hook, 0)
sys.stdout.write(step.get("stdout", ""))
sys.exit(step.get("exit", 0))
'''

ZERO = json.dumps({"total_cost_usd": 0.0, "cost_status": "zero_fixture"})


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


class LoopCliE2EBase(unittest.TestCase):
    """A git repo, a fixture harness config, and a real worker script per test."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for args in (("init", "-q"), ("config", "user.email", "test@example.invalid"),
                     ("config", "user.name", "Test"), ("config", "commit.gpgsign", "false")):
            self.git(*args)
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_sample.py").write_text(
            "def test_one():\n    assert 1 == 1\n\n\ndef test_two():\n    assert 2 == 2\n", encoding="utf-8",
        )
        (self.repo / "hooks").mkdir()
        (self.repo / "hooks" / "project_guard.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "initial")
        self.fixture_dir = self.root / "fixture"
        self.fixture_dir.mkdir()
        (self.fixture_dir / "worker.py").write_text(WORKER_SCRIPT % {"git": GIT}, encoding="utf-8")
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.root / "cfg" / "config.json"
        self.config.parent.mkdir()
        self.config.write_text(json.dumps({"harnesses": {"fixture": {
            "family": "fixture-labs",
            "executable": sys.executable,
            "default_model": "fixture-model",
            "argv_template": ["-B", str(self.fixture_dir / "worker.py"), "{worktree}", "{prompt_file}"],
        }}}), encoding="utf-8")
        self.goal = self.root / "goal.toml"
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        env = patch.dict(os.environ, {
            "OCX_CONFIG_PATH": str(self.config), "HOME": str(self.home), "CODEX_HOME": str(self.home / ".codex"),
        })
        env.start()
        self.addCleanup(env.stop)

    def git(self, *args):
        return subprocess.run(
            [GIT, "-C", str(self.repo), *args], check=True, capture_output=True, text=True,
        ).stdout.strip()

    def scenario(self, steps):
        (self.fixture_dir / "scenario.json").write_text(json.dumps(steps), encoding="utf-8")

    def calls(self, task_id=None):
        path = self.fixture_dir / "calls.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row for row in rows if task_id is None or row["task_id"] == task_id]

    def write_goal(self, tasks, *, extra="", goal_id="e2e"):
        blocks = []
        for task in tasks:
            lines = [
                "[[tasks]]", f'task_id = "{task["id"]}"', f'goal = "Fixture task {task["id"]}"',
                f'tier = {task.get("tier", 1)}', 'executor = "fixture"',
                "allowed_paths = [" + ", ".join(f'"{p}"' for p in task["paths"]) + "]",
                f'acceptance_cmd = "{task.get("acceptance", "true")}"',
            ]
            if task.get("depends_on"):
                lines.append("depends_on = [" + ", ".join(f'"{d}"' for d in task["depends_on"]) + "]")
            blocks.append("\n".join(lines) + "\n")
        self.goal.write_text(
            f'goal_id = "{goal_id}"\nwave_branch = "wave/{goal_id}"\n'
            f'repo_root = "{self.repo}"\n{extra}\n' + "\n".join(blocks),
            encoding="utf-8",
        )

    def start(self, *extra, spend="5", execute=True, as_json=True):
        argv = ["loop", "start", "--goal", str(self.goal), "--spend", spend, *extra,
                "--db", str(self.db), "--state-out", str(self.state)]
        argv.append("--execute" if execute else "--dry-run")
        if as_json:
            argv.append("--json")
        code, out, err = run_cli(argv)
        payload = json.loads(out) if as_json and out.strip().startswith("{") else None
        return code, payload, out, err

    def wave_exists(self):
        return bool(self.git("branch", "--list", "wave/e2e"))


class HookTamperingCliTests(LoopCliE2EBase):
    """Edited, deleted, or unreadable watched hooks stop the real CLI loop before Task 2."""

    def _tamper_run(self, hook_path, op, *extra):
        self.scenario({
            "t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO, "tamper": {"path": str(hook_path), "op": op}}],
            "t2": [{"write": {"src/b.py": "B = 1\n"}, "stdout": ZERO}],
        })
        code, payload, out, err = self.start(*extra)
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["status"], "stopped_hook_changed", payload)
        self.assertEqual(len(self.calls("t1")), 1)
        self.assertEqual(len(self.calls("t2")), 0, "Task 2 must never launch after hook tampering")
        # The guard runs before the merge too: tampered work never reaches the wave branch.
        self.assertEqual(payload["verified_merged_count"], 0)
        self.assertFalse(self.wave_exists())
        self.assertIn(str(hook_path), payload["hook_paths"])
        return payload

    def setUp(self):
        super().setUp()
        self.write_goal([{"id": "t1", "paths": ["src/a.py"]}, {"id": "t2", "paths": ["src/b.py"]}],
                        extra='hook_paths = ["hooks/project_guard.sh"]')

    def test_explicit_hook_file_edited_stops_loop(self):
        hook = self.root / "user_hook.json"
        hook.write_text("{}\n", encoding="utf-8")
        self._tamper_run(hook, "edit", "--hook", str(hook))

    def test_goal_configured_hook_file_deleted_stops_loop(self):
        self._tamper_run(self.repo / "hooks" / "project_guard.sh", "delete")

    def test_default_project_hook_file_made_unreadable_stops_loop(self):
        settings = self.repo / ".claude" / "settings.json"
        settings.parent.mkdir(exist_ok=True)
        settings.write_text('{"hooks": {}}\n', encoding="utf-8")
        self.addCleanup(lambda: settings.exists() and os.chmod(settings, stat.S_IRUSR | stat.S_IWUSR))
        self._tamper_run(settings, "unreadable")

    def test_untouched_hooks_let_both_tasks_merge(self):
        self.scenario({
            "t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO}],
            "t2": [{"write": {"src/b.py": "B = 1\n"}, "stdout": ZERO}],
        })
        code, payload, out, err = self.start()
        self.assertEqual(code, 0, err + out)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["merged_tasks"], ["t1", "t2"])

    def test_missing_pinned_hook_is_rejected_before_launch(self):
        self.scenario({"t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO}]})
        code, payload, out, err = self.start("--hook", str(self.root / "no_such_hook.json"))
        self.assertNotEqual(code, 0)
        self.assertIsNone(payload)
        self.assertIn("no_such_hook.json", err + out)
        self.assertEqual(self.calls(), [])


class TestIntegrityCliTests(LoopCliE2EBase):
    def test_deleted_test_parks_on_round_one_without_retry(self):
        self.write_goal([{"id": "t1", "paths": ["tests/test_sample.py"]}])
        self.scenario({"t1": [{
            "write": {"tests/test_sample.py": "def test_one():\n    assert 1 == 1\n"}, "stdout": ZERO,
        }]})
        code, payload, out, err = self.start()
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["parked_tasks"]["t1"], "test_integrity_violation")
        self.assertEqual(len(self.calls("t1")), 1, "a test-integrity violation never retries")
        self.assertEqual(payload["status"], "completed_all_parked")

    def test_skipped_test_parks_on_round_one_without_retry(self):
        self.write_goal([{"id": "t1", "paths": ["tests/test_sample.py"]}])
        skipped = (
            "import pytest\n\n\ndef test_one():\n    assert 1 == 1\n\n\n"
            "@pytest.mark.skip(reason='flaky')\ndef test_two():\n    assert 2 == 2\n"
        )
        self.scenario({"t1": [{"write": {"tests/test_sample.py": skipped}, "stdout": ZERO}]})
        code, payload, out, err = self.start()
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["parked_tasks"]["t1"], "test_integrity_violation")
        self.assertEqual(len(self.calls("t1")), 1)

    def test_ordinary_assertion_failure_retries_up_to_max_fix_rounds(self):
        self.write_goal([{"id": "t1", "paths": ["src/a.py"], "acceptance": "grep -q VALUE=2 src/a.py"}])
        self.scenario({"t1": [
            {"write": {"src/a.py": "VALUE=1\n"}, "stdout": ZERO},
            {"write": {"src/a.py": "VALUE=3\n"}, "stdout": ZERO},
        ]})
        code, payload, out, err = self.start()
        self.assertEqual(code, 1, err + out)
        self.assertEqual(len(self.calls("t1")), 2, "ordinary failures retry up to max_fix_rounds (2)")
        self.assertNotEqual(payload["parked_tasks"]["t1"], "test_integrity_violation")
        kinds = {b["breaker_kind"] for b in self._breakers(payload["run_id"])}
        self.assertNotIn("test_integrity", kinds)

    def _breakers(self, run_id):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute(
                "SELECT breaker_kind FROM loop_breakers WHERE run_id = ? AND tripped = 1", (run_id,),
            ).fetchall()
        return [{"breaker_kind": row[0]} for row in rows]


class IsolationCliTests(LoopCliE2EBase):
    def test_container_isolation_is_rejected_before_launch(self):
        self.write_goal([{"id": "t1", "paths": ["src/a.py"]}], extra='isolation = "container"')
        self.scenario({"t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO}]})
        code, payload, out, err = self.start()
        self.assertNotEqual(code, 0)
        self.assertIsNone(payload)
        self.assertIn("subprocess isolation only", err + out)
        self.assertEqual(self.calls(), [], "no worker may launch under an unsupported isolation")
        self.assertFalse(self.wave_exists())

    def test_subprocess_and_auto_isolation_record_subprocess_runtime(self):
        for isolation in ("subprocess", "auto"):
            with self.subTest(isolation=isolation):
                self.write_goal([{"id": f"t{isolation}", "paths": [f"src/{isolation}.py"]}],
                                extra=f'isolation = "{isolation}"', goal_id=f"e2e-{isolation}")
                self.scenario({f"t{isolation}": [{"write": {f"src/{isolation}.py": "X = 1\n"}, "stdout": ZERO}]})
                code, payload, out, err = self.start()
                self.assertEqual(code, 0, err + out)
                self.assertEqual(payload["runtime"], "subprocess")
                self.assertEqual(payload["isolation"], isolation)
                # Announced before launch: the startup line precedes the run.
                self.assertIn("runtime=subprocess", err.splitlines()[0])
                self.assertEqual(self.git("show", f"wave/e2e-{isolation}:src/{isolation}.py"), "X = 1")
        code, _, out, _ = self.start(execute=False, as_json=False)
        self.assertEqual(code, 0)
        self.assertIn("runtime=subprocess", out)
        self.assertIn("inter-operation stop threshold", out)


class SpendCapCliTests(LoopCliE2EBase):
    """Tier 2 tasks with a spy on the critic: the cost guards stop before any critic or merge."""

    def setUp(self):
        super().setUp()
        self.write_goal([{"id": "t1", "paths": ["src/a.py"], "tier": 2}])
        import ocx.cli as cli_module

        self.critic_spy = patch.object(cli_module, "run_critic_review", side_effect=AssertionError("critic ran"))
        self.critic = self.critic_spy.start()
        self.addCleanup(self.critic_spy.stop)

    def _run(self, stdout, spend="0.5"):
        self.scenario({"t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": stdout}]})
        code, payload, out, err = self.start(spend=spend)
        self.assertEqual(code, 1, err + out)
        self.assertEqual(self.critic.call_count, 0, "no critic call may follow a cost stop")
        self.assertFalse(self.wave_exists(), "no merge may follow a cost stop")
        self.assertEqual(len(self.calls("t1")), 1)
        return payload

    def test_reported_cost_over_cap_stops_with_spend_cap(self):
        payload = self._run(json.dumps({"total_cost_usd": 2.0}))
        self.assertEqual(payload["status"], "stopped_spend_cap")
        self.assertEqual(payload["spent_usd"], 2.0)
        self.assertEqual(payload["cost_status"], "reported")

    def test_missing_cost_is_unknown_and_stops_before_critic(self):
        payload = self._run("")  # no usage at all, and fixture-model has no rate card
        self.assertEqual(payload["status"], "stopped_unknown_cost")
        self.assertEqual(payload["cost_status"], "unknown")
        self.assertEqual(payload["spent_usd"], 0.0)
        self.assertTrue(payload["unknown_cost_operations"])

    def test_negative_cost_is_rejected(self):
        payload = self._run(json.dumps({"total_cost_usd": -1.0}))
        self.assertEqual(payload["status"], "stopped_invalid_cost")
        self.assertIn("invalid_cost", payload["stop_reason"])

    def test_nan_cost_is_rejected(self):
        payload = self._run('{"total_cost_usd": NaN}')
        self.assertEqual(payload["status"], "stopped_invalid_cost")


class DispositionCliTests(LoopCliE2EBase):
    def test_parked_only_run_is_not_success(self):
        self.write_goal([{"id": "t1", "paths": ["src/a.py"]}])
        self.scenario({"t1": [{"stdout": ZERO}]})  # never commits
        code, payload, out, err = self.start(spend="0.5")
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["status"], "completed_all_parked")
        self.assertEqual(payload["verified_merged_count"], 0)
        self.assertEqual(payload["parked_count"], 1)
        self.assertFalse(self.wave_exists())

    def test_zero_fixture_cost_run_verifies_merges_and_exits_zero(self):
        self.write_goal([{"id": "t1", "paths": ["src/a.py"], "acceptance": "test -f src/a.py"}])
        self.scenario({"t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO}]})
        code, payload, out, err = self.start(spend="0.5")
        self.assertEqual(code, 0, err + out)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["verified_merged_count"], 1)
        self.assertEqual(payload["parked_count"], 0)
        self.assertEqual(payload["cost_status"], "zero_fixture")
        self.assertEqual(payload["spent_usd"], 0.0)
        self.assertEqual(self.git("show", "wave/e2e:src/a.py"), "A = 1")

    def test_text_summary_names_counts_and_cost_status(self):
        self.write_goal([{"id": "t1", "paths": ["src/a.py"]}])
        self.scenario({"t1": [{"stdout": ZERO}]})
        code, _, out, err = self.start(spend="0.5", as_json=False)
        self.assertEqual(code, 1, err + out)
        self.assertIn("status=completed_all_parked", out)
        self.assertIn("verified_merged=0", out)
        self.assertIn("parked=1", out)
        self.assertIn("(zero_fixture)", out)


# ----------------------------------------------------------------------------------------
# Direct engine proofs
# ----------------------------------------------------------------------------------------


def _db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(SQLITE_DDL)
    return conn


def _envelope(*, tier=2, spend=0.5, tasks=None, **changes):
    task = LoopTaskSpec(task_id="t1", goal="Do work", allowed_paths=("src/a.py",),
                        acceptance_cmd="true", tier=tier)
    base = dict(
        goal_id="engine", title="Engine", project="p", repo_root="/tmp/p", wave_branch="wave/engine",
        base_sha="abc1234", spend_cap_usd=spend, wall_clock_sec=3600.0, max_fix_rounds=2,
        max_consecutive_failures=3, hook_set_hash="hookhash", tasks=tasks or (task,),
    )
    base.update(changes)
    return GoalEnvelope(**base)


class Counter:
    def __init__(self, worker_result=None, critic_result=None, verify_result=None):
        self.worker_calls = self.critic_calls = self.merge_calls = 0
        self.worker_result = worker_result if worker_result is not None else {"exit_code": 0, "tree_hash": "t", "cost_usd": 0.0}
        self.critic_result = critic_result if critic_result is not None else {"verdict": "approve", "cost_usd": 0.0}
        self.verify_result = verify_result if verify_result is not None else {"passed": True}

    def worker(self, task, round_num, feedback):
        self.worker_calls += 1
        return dict(self.worker_result, tree_hash=f"t{self.worker_calls}")

    def critic(self, task, round_num):
        self.critic_calls += 1
        return dict(self.critic_result)

    def verify(self, task):
        return dict(self.verify_result)

    def merge(self, task, branch):
        self.merge_calls += 1
        return True, "merged"

    def run(self, envelope, *, critic=True, **kwargs):
        with contextlib.closing(_db()) as conn:
            return run_unattended_loop(
                conn, envelope, worker_fn=self.worker, verify_fn=self.verify,
                critic_fn=self.critic if critic else None, merge_fn=self.merge, **kwargs,
            )


class MissingCriticEngineTests(unittest.TestCase):
    def test_tier2_without_critic_fails_closed_before_any_worker(self):
        for tier in (2, 3):
            with self.subTest(tier=tier):
                counter = Counter()
                conn = _db()
                self.addCleanup(conn.close)
                with self.assertRaisesRegex(EnvelopeValidationError, "critic_fn is required"):
                    run_unattended_loop(conn, _envelope(tier=tier), worker_fn=counter.worker,
                                        verify_fn=counter.verify, critic_fn=None, merge_fn=counter.merge)
                self.assertEqual((counter.worker_calls, counter.merge_calls), (0, 0))
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM loop_runs").fetchone()[0], 0)

    def test_tier1_without_critic_still_runs(self):
        counter = Counter()
        report = counter.run(_envelope(tier=1), critic=False)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(counter.merge_calls, 1)


class CostStatusEngineTests(unittest.TestCase):
    def test_classification(self):
        self.assertEqual(classify_operation_cost({"cost_usd": 1.5}), (1.5, "reported", None))
        self.assertEqual(classify_operation_cost({"cost_usd": 0.2, "cost_status": "estimated"}), (0.2, "estimated", None))
        self.assertEqual(classify_operation_cost({"cost_usd": 0.0, "cost_status": "zero_fixture"}), (0.0, "zero_fixture", None))
        self.assertEqual(classify_operation_cost({}), (0.0, "unknown", None))
        self.assertEqual(classify_operation_cost({"cost_usd": None}), (0.0, "unknown", None))
        for bad in (-0.01, float("nan"), float("inf"), "1.0", True):
            self.assertIsNotNone(classify_operation_cost({"cost_usd": bad})[2], bad)
        self.assertIsNotNone(classify_operation_cost({"cost_usd": 1.0, "cost_status": "zero_fixture"})[2])
        self.assertIsNotNone(classify_operation_cost({"cost_usd": 1.0, "cost_status": "free"})[2])

    def test_spend_cap_stops_before_critic_and_merge(self):
        counter = Counter(worker_result={"exit_code": 0, "cost_usd": 2.0})
        report = counter.run(_envelope())
        self.assertEqual(report["status"], "stopped_spend_cap")
        self.assertEqual((counter.critic_calls, counter.merge_calls), (0, 0))

    def test_missing_worker_cost_stops_before_critic_and_merge(self):
        for result in ({"exit_code": 0}, {"exit_code": 0, "cost_usd": None}):
            with self.subTest(result=result):
                counter = Counter(worker_result=result)
                report = counter.run(_envelope())
                self.assertEqual(report["status"], "stopped_unknown_cost")
                self.assertEqual(report["cost_status"], "unknown")
                self.assertEqual((counter.critic_calls, counter.merge_calls), (0, 0))

    def test_missing_cost_stops_before_retry_and_next_task(self):
        tasks = tuple(
            LoopTaskSpec(task_id=t, goal="g", allowed_paths=(f"src/{t}.py",), acceptance_cmd="true", tier=1)
            for t in ("t1", "t2")
        )
        counter = Counter(worker_result={"exit_code": 0}, verify_result={"passed": False, "error_text": "e"})
        report = counter.run(_envelope(tasks=tasks), critic=False)
        self.assertEqual(report["status"], "stopped_unknown_cost")
        self.assertEqual(counter.worker_calls, 1, "no retry and no next task after an unknown cost")

    def test_missing_critic_cost_stops_before_merge(self):
        counter = Counter(critic_result={"verdict": "approve"})
        report = counter.run(_envelope())
        self.assertEqual(report["status"], "stopped_unknown_cost")
        self.assertEqual((counter.critic_calls, counter.merge_calls), (1, 0))

    def test_invalid_worker_cost_is_rejected(self):
        for bad in (-1.0, float("nan"), float("inf")):
            with self.subTest(cost=bad):
                counter = Counter(worker_result={"exit_code": 0, "cost_usd": bad})
                report = counter.run(_envelope(spend=100.0))
                self.assertEqual(report["status"], "stopped_invalid_cost")
                self.assertEqual((counter.critic_calls, counter.merge_calls), (0, 0))
                self.assertEqual(report["spent_usd"], 0.0)

    def test_explicit_zero_fixture_completes(self):
        counter = Counter(worker_result={"exit_code": 0, "cost_usd": 0.0, "cost_status": "zero_fixture"},
                          critic_result={"verdict": "approve", "cost_usd": 0.0, "cost_status": "zero_fixture"})
        report = counter.run(_envelope())
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["cost_status"], "zero_fixture")
        self.assertEqual(report["verified_merged_count"], 1)

    def test_unknown_cost_does_not_stop_a_quota_only_loop(self):
        counter = Counter(worker_result={"exit_code": 0}, critic_result={"verdict": "approve"})
        report = counter.run(_envelope(spend=0.0, max_session_pct=80.0),
                             quota_check_fn=lambda executor: (True, "ok", None))
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["cost_status"], "unknown")


class GuardEngineTests(unittest.TestCase):
    def test_typed_integrity_check_parks_without_boolean_flag(self):
        counter = Counter(verify_result={
            "passed": False, "checks": [{"name": "test_integrity", "passed": False}], "error_text": "x",
        })
        report = counter.run(_envelope())
        self.assertEqual(report["parked_tasks"]["t1"], "test_integrity_violation")
        self.assertEqual(counter.worker_calls, 1)

    def test_hook_hash_error_fails_closed(self):
        def broken():
            raise PermissionError("unreadable")

        counter = Counter()
        report = counter.run(_envelope(), hook_hash_fn=broken)
        self.assertEqual(report["status"], "stopped_hook_changed")
        self.assertEqual(counter.worker_calls, 0)

    def test_envelope_hook_paths_are_watched_without_a_callback(self):
        with tempfile.TemporaryDirectory() as tmp:
            hook = Path(tmp) / "hook.json"
            hook.write_text("{}", encoding="utf-8")
            paths = resolve_loop_hook_paths(tmp, explicit=[hook], include_defaults=False)
            envelope = _envelope(hook_paths=paths, hook_set_hash=compute_hook_set_hash(paths))
            counter = Counter()
            original = counter.worker

            def tampering_worker(task, round_num, feedback):
                hook.write_text('{"tampered": true}', encoding="utf-8")
                return original(task, round_num, feedback)

            counter.worker = tampering_worker
            report = counter.run(envelope)
        self.assertEqual(report["status"], "stopped_hook_changed")
        self.assertEqual((counter.critic_calls, counter.merge_calls), (0, 0))

    def test_unreadable_hook_changes_the_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            hook = Path(tmp) / "hook.json"
            hook.write_text("{}", encoding="utf-8")
            before = compute_hook_set_hash([hook])
            with patch.object(Path, "read_bytes", side_effect=PermissionError("denied")):
                self.assertNotEqual(compute_hook_set_hash([hook]), before)

    def test_unsupported_isolation_is_rejected(self):
        for value in ("container", "docker", ""):
            with self.subTest(isolation=value):
                with self.assertRaisesRegex(EnvelopeValidationError, "subprocess isolation only"):
                    validate_goal_envelope(_envelope(isolation=value))
        counter = Counter()
        with self.assertRaises(EnvelopeValidationError):
            counter.run(_envelope(isolation="container"))
        self.assertEqual(counter.worker_calls, 0)

    def test_report_records_runtime_and_dispositions(self):
        tasks = tuple(
            LoopTaskSpec(task_id=t, goal="g", allowed_paths=(f"src/{t}.py",), acceptance_cmd="true", tier=1)
            for t in ("t1", "t2")
        )
        counter = Counter()
        counter.verify = lambda task: {"passed": task.task_id == "t1", "error_text": "e"}  # type: ignore[method-assign]
        report = counter.run(_envelope(tasks=tasks, isolation="subprocess"), critic=False)
        self.assertEqual(report["runtime"], "subprocess")
        self.assertEqual(report["status"], "completed_with_parked")
        self.assertEqual((report["verified_merged_count"], report["parked_count"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
