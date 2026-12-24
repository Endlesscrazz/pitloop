"""Real-CLI end-to-end proofs for the unattended loop's safety guards.

Every CLI test runs `pitloop loop start --execute` through the real `_loop` and
`_build_loop_callbacks` path. The worker is a real external process: a configured custom
harness launches a tiny Python script (written to the test's temp dir) that edits, commits,
tampers, and prints usage exactly as its scenario says. Worker, verify, and merge callbacks
are never replaced. Engine-only guarantees (missing critic, cost classification) are
proven directly against `run_unattended_loop` with counting callbacks.
"""

from __future__ import annotations

import contextlib
import hashlib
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
import threading
import time
import unittest
from unittest.mock import patch

from ocx.cli import main
from ocx.critic import list_critic_reviews, next_effective_round, next_governed_round
from ocx.failover_cooldown import record_quota_cooldown
from ocx.loop_engine import (
    EnvelopeValidationError,
    GoalEnvelope,
    LoopTaskSpec,
    _record_task_merge,
    _set_goal_repair_status,
    classify_operation_cost,
    compute_hook_set_hash,
    ensure_loop_goal_repairs_table,
    harness_usage_cost,
    list_goal_repairs,
    load_goal_envelope_toml,
    resolve_loop_hook_paths,
    run_unattended_loop,
    stop_loop_run,
    validate_goal_envelope,
    worktree_hook_drift,
)
from ocx.loop_questions import answer_question, create_question, deliver_question_to_planner, get_question
from ocx.schema import SQLITE_DDL
from ocx.state_machine import TaskStateMachine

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
    prompt = Path(sys.argv[2]).read_text(encoding="utf-8")
    stream.write(json.dumps({"task_id": task_id, "index": prior, "prompt": prompt, "pid": os.getpid()}) + "\n")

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
for rel, text in step.get("raw_write", {}).items():  # uncommitted edits inside the worktree
    target = worktree / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
if step.get("read_run_db"):
    import sqlite3
    with sqlite3.connect(step["read_run_db"]) as db:
        row = db.execute("SELECT envelope_json FROM loop_runs ORDER BY started_at DESC, run_id DESC LIMIT 1").fetchone()
    with (HERE / "observations.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"task_id": task_id, "runtime": json.loads(row[0]).get("runtime") if row else None}) + "\n")
if step.get("read_authors_db"):
    import sqlite3
    with sqlite3.connect(step["read_authors_db"]) as db:
        rows = db.execute("SELECT harness FROM loop_task_authors WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
    with (HERE / "observations.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"task_id": task_id, "authors": [row[0] for row in rows]}) + "\n")
if step.get("sleep"):
    import time
    time.sleep(step["sleep"])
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

CRITIC_SCRIPT = r'''
import json, os, re, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
prompt = sys.stdin.read()
nonce = re.search(r"\[BEGIN RESULT (verify-[0-9a-f]{16})\]", prompt)
if nonce:  # the final goal verification, not a Stage 2 review
    with (HERE / "verifier_calls.jsonl").open("a", encoding="utf-8") as stream:
        seen = sorted(str(path) for path in Path("src").glob("*"))
        stream.write(json.dumps({"prompt": prompt, "cwd": str(Path.cwd()), "src": seen,
                                 "env": sorted(os.environ)}) + "\n")
    reply = json.loads((HERE / "verifier.json").read_text())
    reply["result"] = reply["result"].replace("{nonce}", nonce[1])
    sys.stdout.write(json.dumps(reply))
    sys.exit(0)
calls = HERE / "critic_calls.jsonl"
prior = len(calls.read_text().splitlines()) if calls.exists() else 0
with calls.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"prompt": prompt}) + "\n")
config_path = HERE / "critic.json"
config = json.loads(config_path.read_text()) if config_path.exists() else {}
if "steps" in config:  # one reply per call; the last one repeats
    config = config["steps"][min(prior, len(config["steps"]) - 1)]
if "raw" in config:
    sys.stdout.write(config["raw"])
else:
    payload = {"verdict": "approve", "summary": "Fixture critic reviewed the whole diff.",
               "blockers": [], "notes": [], "reviewed_files": ["src/a.py"]}
    payload.update(config.get("fields", {}))
    sys.stdout.write(json.dumps(payload))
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
        (self.fixture_dir / "critic.py").write_text(CRITIC_SCRIPT, encoding="utf-8")
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.root / "cfg" / "config.json"
        self.config.parent.mkdir()
        worker_argv = ["-B", str(self.fixture_dir / "worker.py"), "{worktree}", "{prompt_file}"]
        # Explicit, mutually opposite model providers: the fixture templates never send a model,
        # so pinned provider metadata is the only identity evidence the strict review accepts.
        self.config.write_text(json.dumps({"harnesses": {
            "fixture": {
                "family": "fixture-labs", "executable": sys.executable, "default_model": "fixture-model",
                "argv_template": worker_argv, "preferred_critics": ["fixturecritic"],
                "model_provider": "anthropic",
            },
            # Same worker script, but a priced model: cost rules must not guess for it either.
            "fixturepriced": {
                "family": "fixture-labs", "executable": sys.executable, "default_model": "gpt-5-codex",
                "argv_template": worker_argv, "preferred_critics": ["fixturecritic"],
                "model_provider": "openai",
            },
            # A real external critic process from a different family (opposite-vendor rule).
            "fixturecritic": {
                "family": "critic-labs", "executable": sys.executable, "default_model": "fixture-critic-model",
                "critic_argv_template": ["-B", str(self.fixture_dir / "critic.py")],
                "model_provider": "google",
            },
        }}), encoding="utf-8")
        self.goal = self.root / "goal.toml"
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        env = patch.dict(os.environ, {
            "OCX_CONFIG_PATH": str(self.config), "HOME": str(self.home), "CODEX_HOME": str(self.home / ".codex"),
            # Per test: a quota failover must never cool the fixture harness down for a later test.
            "OCX_FAILOVER_COOLDOWN_PATH": str(self.root / "cooldowns.json"),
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
                f'tier = {task.get("tier", 1)}', f'executor = "{task.get("executor", "fixture")}"',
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

    def critic_config(self, config):
        (self.fixture_dir / "critic.json").write_text(json.dumps(config), encoding="utf-8")

    def critic_calls(self):
        path = self.fixture_dir / "critic_calls.jsonl"
        return len(path.read_text().splitlines()) if path.exists() else 0

    def critic_prompts(self):
        return [json.loads(line)["prompt"] for line in (self.fixture_dir / "critic_calls.jsonl").read_text().splitlines()]

    def observations(self):
        path = self.fixture_dir / "observations.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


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


class PricedWorkerUnknownCostCliTests(LoopCliE2EBase):
    """A priced model (gpt-5-codex) gets no guessed cost: no usable usage means unknown."""

    def setUp(self):
        super().setUp()
        self.write_goal([{"id": "t1", "paths": ["src/a.py"], "tier": 2, "executor": "fixturepriced"}])

    def _assert_unknown(self, stdout):
        self.scenario({"t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": stdout}]})
        code, payload, out, err = self.start(spend="0.5")
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["status"], "stopped_unknown_cost", payload)
        self.assertEqual(payload["cost_status"], "unknown")
        self.assertEqual(self.critic_calls(), 0, "no critic may run after an unknown worker cost")
        self.assertFalse(self.wave_exists())
        self.assertEqual(len(self.calls("t1")), 1)

    def test_null_cost(self):
        self._assert_unknown(json.dumps({"total_cost_usd": None, "result": "done"}))

    def test_absent_usage(self):
        self._assert_unknown("worked on the task, no usage printed\n")

    def test_empty_usage_object(self):
        self._assert_unknown(json.dumps({"type": "turn.completed", "usage": {}}) + "\n")

    def test_declared_unknown_with_zero_cost_stays_unknown(self):
        self._assert_unknown(json.dumps({"total_cost_usd": 0.0, "cost_status": "unknown"}))

    def test_positive_token_usage_is_estimated_and_proceeds(self):
        usage = {"type": "turn.completed", "usage": {"input_tokens": 1000, "output_tokens": 100}}
        self.scenario({"t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": json.dumps(usage) + "\n"}]})
        self.critic_config({"fields": {"total_cost_usd": 0.01}})
        code, payload, out, err = self.start(spend="0.5")
        self.assertEqual(code, 0, err + out)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["cost_status"], "estimated")


class ExternalCriticCostCliTests(LoopCliE2EBase):
    """A real external critic process: its own reported cost drives the guards."""

    def setUp(self):
        super().setUp()
        self.write_goal([{"id": "t1", "paths": ["src/a.py"], "tier": 2}])
        self.scenario({"t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO}]})

    def _run(self, critic_config):
        self.critic_config(critic_config)
        code, payload, out, err = self.start(spend="0.5")
        return code, payload, out + err

    def test_reported_critic_cost_merges(self):
        code, payload, text = self._run({"fields": {"total_cost_usd": 0.02}})
        self.assertEqual(code, 0, text)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["spent_usd"], 0.02)
        self.assertEqual(payload["cost_status"], "reported")
        self.assertEqual(self.critic_calls(), 1)
        self.assertTrue(self.wave_exists())

    def test_critic_over_cap_stops_before_merge(self):
        code, payload, text = self._run({"fields": {"total_cost_usd": 2.0}})
        self.assertEqual(code, 1, text)
        self.assertEqual(payload["status"], "stopped_spend_cap")
        self.assertEqual(payload["spent_usd"], 2.0)
        self.assertEqual(self.critic_calls(), 1)
        self.assertFalse(self.wave_exists())

    def _assert_invalid(self, cost_literal):
        raw = ('{"verdict": "approve", "summary": "Reviewed fully.", "blockers": [], "notes": [], '
               '"reviewed_files": ["src/a.py"], "total_cost_usd": ' + cost_literal + '}')
        code, payload, text = self._run({"raw": raw})
        self.assertEqual(code, 1, text)
        self.assertEqual(payload["status"], "stopped_invalid_cost")
        self.assertIn("invalid_cost", payload["stop_reason"])
        self.assertEqual(self.critic_calls(), 1)
        self.assertFalse(self.wave_exists())

    def test_negative_critic_cost_is_rejected(self):
        self._assert_invalid("-1.0")

    def test_nan_critic_cost_is_rejected(self):
        self._assert_invalid("NaN")

    def test_critic_without_cost_is_unknown_and_stops_before_merge(self):
        code, payload, text = self._run({"fields": {}})
        self.assertEqual(code, 1, text)
        self.assertEqual(payload["status"], "stopped_unknown_cost")
        self.assertEqual(self.critic_calls(), 1)
        self.assertFalse(self.wave_exists())

    def test_critic_ask_with_unknown_cost_records_cost_stop_not_a_park(self):
        ask = {"category": "design", "file_path": None, "line_number": None, "title": "Which store?",
               "detail": "The spec is ambiguous.", "suggested_fix": None, "action": "ask"}
        code, payload, text = self._run({"fields": {"verdict": "changes_requested", "blockers": [ask]}})
        self.assertEqual(code, 1, text)
        self.assertEqual(payload["status"], "stopped_unknown_cost")
        self.assertNotIn("t1", payload["parked_tasks"])
        self.assertIsNotNone(payload["stop_reason"])


class WorktreeHookCliTests(LoopCliE2EBase):
    """A worker editing hook files inside its own task worktree stops the run."""

    def test_editing_tracked_worktree_hook_stops_before_retry(self):
        settings = self.repo / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text('{"hooks": {}}\n', encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "project hooks")
        self.write_goal([{"id": "t1", "paths": ["src/a.py"], "acceptance": "grep -q VALUE=2 src/a.py"}])
        self.scenario({"t1": [{
            "write": {"src/a.py": "VALUE=1\n"}, "stdout": ZERO,
            "raw_write": {".claude/settings.json": '{"hooks": {"PreToolUse": []}}\n'},
        }]})
        code, payload, out, err = self.start()
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["status"], "stopped_hook_changed", payload)
        self.assertEqual(len(self.calls("t1")), 1, "no retry after a worktree hook edit")
        self.assertEqual(settings.read_text(encoding="utf-8"), '{"hooks": {}}\n', "repo-level hook untouched")
        self.assertIn(".claude/settings.json", payload["worktree_hook_paths"])

    def test_new_worktree_hook_file_stops_before_merge_and_next_task(self):
        self.write_goal([{"id": "t1", "paths": ["src/a.py"]}, {"id": "t2", "paths": ["src/b.py"]}])
        self.scenario({
            "t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO, "raw_write": {".codex/hooks.json": "{}"}}],
            "t2": [{"write": {"src/b.py": "B = 1\n"}, "stdout": ZERO}],
        })
        code, payload, out, err = self.start()
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["status"], "stopped_hook_changed")
        self.assertEqual(len(self.calls("t2")), 0)
        self.assertFalse(self.wave_exists())


class PreparedWorktreeAndRootCliTests(LoopCliE2EBase):
    def test_model_usage_costs_are_summed_through_the_cli(self):
        self.write_goal([{"id": "t1", "paths": ["src/a.py"]}])
        usage = {"result": "ok", "modelUsage": {"m-a": {"costUSD": 0.10}, "m-b": {"costUSD": 0.70}}}
        self.scenario({"t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": json.dumps(usage)}]})
        code, payload, out, err = self.start(spend="0.5")
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["status"], "stopped_spend_cap")
        self.assertAlmostEqual(payload["spent_usd"], 0.8)
        self.assertFalse(self.wave_exists())

    def test_worktree_toml_provisioned_hook_stops_before_any_worker_spawns(self):
        codex = self.repo / ".codex"
        codex.mkdir()
        (codex / "hooks.json").write_text('{"hooks": {}}\n', encoding="utf-8")  # untracked: absent at base
        (self.repo / "worktree.toml").write_text('cache_copies = [".codex"]\n', encoding="utf-8")
        self.write_goal([{"id": "t1", "paths": ["src/a.py"]}])
        self.scenario({"t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO}]})
        code, payload, out, err = self.start()
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["status"], "stopped_hook_changed", payload)
        self.assertEqual(self.calls(), [], "no worker process may spawn in a worktree with a changed hook")
        self.assertTrue((self.repo / ".claude" / "worktrees" / "t1" / ".codex" / "hooks.json").exists())
        self.assertFalse(self.wave_exists())

    def test_launch_from_a_subdirectory_watches_root_level_hooks(self):
        settings = self.repo / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text('{"hooks": {}}\n', encoding="utf-8")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "keep.py").write_text("KEEP = 1\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "hooks and src")
        self.goal.write_text(
            'goal_id = "e2e"\nwave_branch = "wave/e2e"\nrepo_root = "."\n\n'
            '[[tasks]]\ntask_id = "t1"\ngoal = "Fixture task t1"\ntier = 1\nexecutor = "fixture"\n'
            'allowed_paths = ["src/a.py"]\nacceptance_cmd = "true"\n\n'
            '[[tasks]]\ntask_id = "t2"\ngoal = "Fixture task t2"\ntier = 1\nexecutor = "fixture"\n'
            'allowed_paths = ["src/b.py"]\nacceptance_cmd = "true"\n',
            encoding="utf-8",
        )
        self.scenario({
            "t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO, "tamper": {"path": str(settings), "op": "edit"}}],
            "t2": [{"write": {"src/b.py": "B = 1\n"}, "stdout": ZERO}],
        })
        previous = os.getcwd()
        os.chdir(self.repo / "src")
        self.addCleanup(os.chdir, previous)
        code, payload, out, err = self.start()
        self.assertEqual(code, 1, err + out)
        self.assertEqual(Path(payload["repo_root"]).resolve(), self.repo.resolve())
        self.assertIn(str((self.repo / ".claude" / "settings.json").resolve()),
                      [str(Path(p).resolve()) for p in payload["hook_paths"]])
        self.assertEqual(payload["status"], "stopped_hook_changed")
        self.assertEqual(len(self.calls("t2")), 0)


class StartupValidationCliTests(LoopCliE2EBase):
    def setUp(self):
        super().setUp()
        self.write_goal([{"id": "t1", "paths": ["src/a.py"]}])
        self.scenario({"t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO}]})

    def test_directory_at_default_hook_path_is_rejected_before_launch(self):
        (self.repo / ".claude" / "settings.json").mkdir(parents=True)
        code, payload, out, err = self.start()
        self.assertNotEqual(code, 0)
        self.assertIsNone(payload)
        self.assertIn("IsADirectoryError", err + out)
        self.assertEqual(self.calls(), [])

    def test_hook_and_hook_paths_spellings_feed_one_watched_set(self):
        first, second = self.root / "first.json", self.root / "second.json"
        first.write_text("{}", encoding="utf-8")
        second.write_text("[]", encoding="utf-8")
        code, payload, out, err = self.start("--hook", str(first), "--hook-paths", str(second), execute=False)
        self.assertEqual(code, 0, err + out)
        self.assertIn(str(first), payload["hook_paths"])
        self.assertIn(str(second), payload["hook_paths"])
        code, alias_only, out, err = self.start("--hook-paths", str(second), execute=False)
        self.assertEqual(code, 0, err + out)
        self.assertIn(str(second), alias_only["hook_paths"])
        self.assertNotIn(str(first), alias_only["hook_paths"])

    def test_blank_isolation_is_rejected_before_launch(self):
        for value in ("", "   "):
            with self.subTest(isolation=repr(value)):
                self.write_goal([{"id": "t1", "paths": ["src/a.py"]}], extra=f'isolation = "{value}"')
                code, payload, out, err = self.start()
                self.assertNotEqual(code, 0)
                self.assertIsNone(payload)
                self.assertIn("subprocess isolation only", err + out)
                self.assertEqual(self.calls(), [])

    def test_runtime_is_stored_before_the_first_worker_runs(self):
        for isolation in ("auto", "subprocess"):
            with self.subTest(isolation=isolation):
                task_id = f"r{isolation}"
                self.write_goal([{"id": task_id, "paths": [f"src/{isolation}.py"]}],
                                extra=f'isolation = "{isolation}"', goal_id=f"rt-{isolation}")
                self.scenario({task_id: [{"write": {f"src/{isolation}.py": "X = 1\n"}, "stdout": ZERO,
                                          "read_run_db": str(self.db)}]})
                code, payload, out, err = self.start()
                self.assertEqual(code, 0, err + out)
                seen = [o for o in self.observations() if o["task_id"] == task_id]
                self.assertEqual(seen, [{"task_id": task_id, "runtime": "subprocess"}])

    def test_startup_message_qualifies_unknown_cost_rule(self):
        code, _, out, _ = self.start(execute=False, as_json=False)
        self.assertEqual(code, 0)
        self.assertIn("with a positive USD cap, an unknown cost stops the run", out)


# ----------------------------------------------------------------------------------------
# Direct engine proofs
# ----------------------------------------------------------------------------------------


class RestartCliTests(LoopCliE2EBase):
    """Goal control, goal links, stable bases, merge receipts, and author rows through the real CLI."""

    def setUp(self):
        super().setUp()
        self.write_goal([{"id": "t1", "paths": ["src/a.py"]}, {"id": "t2", "paths": ["src/b.py"]}])
        self.scenario({
            "t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO}],
            "t2": [{"write": {"src/b.py": "B = 1\n"}, "stdout": ZERO}],
        })

    def sql(self, statement, *args):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(statement, args).fetchall()]

    def machine(self):
        return contextlib.closing(TaskStateMachine(self.db, self.state))

    def assert_integrity_failure(self, *expected):
        launched = len(self.calls())
        code, payload, out, err = self.start()
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["status"], "failed_wave_integrity", payload)
        self.assertEqual(len(self.calls()), launched, "no worker may launch on a bad receipt")
        run = self.sql("SELECT * FROM loop_runs WHERE run_id = ?", payload["run_id"])[0]
        self.assertEqual(run["status"], "failed_wave_integrity")
        self.assertTrue(run["ended_at"])
        for text in (*expected, "Recovery:", "fresh wave/* branch", "audited reset"):
            self.assertIn(text, run["stop_reason"])
        self.assertEqual(self.sql("SELECT * FROM loop_wave_leases"), [])

    def test_goal_stop_halts_the_live_worker_and_the_loop(self):
        self.scenario({"t1": [{"sleep": 120, "stdout": ZERO}], "t2": [{}]})

        def stop_once_running():
            deadline = time.monotonic() + 60
            while not self.calls("t1") and time.monotonic() < deadline:
                time.sleep(0.05)
            with self.machine() as machine:
                machine.stop_goal("e2e", reason="operator")

        stopper = threading.Thread(target=stop_once_running)
        started = time.monotonic()
        stopper.start()
        code, payload, out, err = self.start()
        stopper.join()
        self.assertLess(time.monotonic() - started, 60, "the live worker must not run to its end")
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["status"], "stopped_goal", payload)
        self.assertIn("goal_stopped", payload["stop_reason"])
        self.assertEqual((len(self.calls("t1")), len(self.calls("t2"))), (1, 0))
        self.assertTrue(self.sql("SELECT ended_at FROM loop_runs")[0]["ended_at"])

    def test_start_on_a_stopped_goal_is_refused_before_any_launch(self):
        with self.machine() as machine:
            machine.create_goal("e2e", "Fixture goal")
            machine.stop_goal("e2e")
        code, payload, out, err = self.start()
        self.assertEqual(code, 1)
        self.assertIsNone(payload)
        self.assertIn("goal_stopped", err)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.sql("SELECT * FROM loop_runs"), [])

    def test_a_stop_of_another_run_of_the_goal_never_halts_this_worker(self):
        self.assertEqual(self.start()[0], 0)
        self.sql("DELETE FROM loop_task_merges")
        self.sql("UPDATE loop_runs SET status = 'stopped_manual', started_at = '2999-01-01T00:00:00Z'")
        self.write_goal([{"id": "t3", "paths": ["src/c.py"]}])
        self.scenario({"t3": [{"write": {"src/c.py": "C = 1\n"}, "sleep": 1, "stdout": ZERO}]})
        code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (0, "completed"), err + out)

    def test_created_and_reused_tasks_are_linked_to_the_goal(self):
        self.scenario({"t1": [{"stdout": ZERO}], "t2": [{"stdout": ZERO}]})  # no commits: both park
        self.assertEqual(self.start()[1]["status"], "completed_all_parked")
        links = "SELECT task_id, goal_id FROM task_goals ORDER BY task_id"
        expected = [{"task_id": "t1", "goal_id": "e2e"}, {"task_id": "t2", "goal_id": "e2e"}]
        self.assertEqual(self.sql(links), expected)
        self.sql("DELETE FROM task_goals")  # rows cut before loops linked their tasks
        self.start()
        self.assertEqual(self.sql(links), expected)

    def test_a_task_of_another_goal_is_refused_and_left_alone(self):
        self.scenario({"t1": [{"stdout": ZERO}], "t2": [{"write": {"src/b.py": "B = 1\n"}, "stdout": ZERO}]})
        self.start()
        launched = len(self.calls("t1"))
        with self.machine() as machine:
            machine.create_goal("other", "Other goal")
            machine.link_task_to_goal("other", "repo", "t1")
        before = self.sql("SELECT state, updated_at FROM tasks WHERE task_id = 't1'")
        code, payload, out, err = self.start()
        self.assertEqual(code, 1, err + out)
        self.assertIn("t1", payload["parked_tasks"])
        self.assertEqual(len(self.calls("t1")), launched)
        self.assertEqual(self.sql("SELECT goal_id FROM task_goals WHERE task_id = 't1'"), [{"goal_id": "other"}])
        self.assertEqual(self.sql("SELECT state, updated_at FROM tasks WHERE task_id = 't1'"), before)

    def test_restart_after_head_moved_keeps_the_base_and_hook_baseline(self):
        base = self.git("rev-parse", "HEAD")

        def record_then_stop(*args, **kwargs):
            _record_task_merge(*args, **kwargs)
            with self.machine() as machine:
                machine.stop_goal("e2e")

        with patch("ocx.loop_engine._record_task_merge", record_then_stop):
            stopped = self.start()[1]
        self.assertEqual((stopped["status"], stopped["merged_tasks"]), ("stopped_goal", ["t1"]))
        with self.machine() as machine:
            machine.resume_goal("e2e")
        # The new HEAD carries a hook file that no existing task worktree has.
        settings = self.repo / ".claude" / "settings.json"
        settings.parent.mkdir(exist_ok=True)
        settings.write_text("{}\n", encoding="utf-8")
        self.git("add", "-f", ".claude/settings.json")
        self.git("commit", "-q", "-m", "move HEAD")
        code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (0, "completed"), err + out)
        self.assertEqual(payload["base_sha"], base)
        self.assertEqual(payload["merged_tasks"], ["t1", "t2"])
        self.assertEqual((len(self.calls("t1")), len(self.calls("t2"))), (1, 1))

    def test_crash_between_merge_and_receipt_is_reconciled(self):
        with patch("ocx.loop_engine._record_task_merge", side_effect=RuntimeError("crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.start()
        merge_sha = self.git("rev-parse", "wave/e2e")
        self.assertEqual(self.sql("SELECT * FROM loop_task_merges"), [])
        self.assertEqual(self.sql("SELECT * FROM loop_wave_leases"), [])
        code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (0, "completed"), err + out)
        self.assertEqual((len(self.calls("t1")), len(self.calls("t2"))), (1, 1))
        receipt = self.sql("SELECT * FROM loop_task_merges WHERE task_id = 't1'")[0]
        self.assertEqual(receipt["merge_commit_sha"], merge_sha)
        self.assertEqual(receipt["candidate_sha"], self.git("rev-parse", "pitloop/t1"))

    def test_crash_window_never_hides_spec_drift(self):
        self.assertEqual(self.start()[0], 0)
        self.sql("DELETE FROM loop_task_merges WHERE task_id = 't1'")
        self.write_goal([
            {"id": "t1", "paths": ["src/a.py"], "acceptance": "test -f src/a.py"},
            {"id": "t2", "paths": ["src/b.py"]},
        ])
        self.assert_integrity_failure("t1: merge commit", "does not match the goal file")
        self.assertEqual(self.sql("SELECT * FROM loop_task_merges WHERE task_id = 't1'"), [])

    def test_missing_commit_and_drifted_spec_name_every_bad_task(self):
        self.assertEqual(self.start()[0], 0)
        self.sql("UPDATE loop_task_merges SET merge_commit_sha = ? WHERE task_id = 't1'", "f" * 40)
        self.write_goal([
            {"id": "t1", "paths": ["src/a.py"]},
            {"id": "t2", "paths": ["src/b.py"], "acceptance": "test -f src/b.py"},
        ])
        self.assert_integrity_failure(
            "t1: merge commit ffffffffffff is missing", "t2: task spec changed after it merged",
        )

    def test_every_author_is_logged_before_its_worker_spawns(self):
        config = json.loads(self.config.read_text())
        unpinned = dict(config["harnesses"]["fixture"], family="other-labs")
        del unpinned["model_provider"]
        config["harnesses"]["fixtureunpinned"] = unpinned
        self.config.write_text(json.dumps(config), encoding="utf-8")
        self.write_goal([{"id": "t1", "paths": ["src/a.py"]}], extra='failover_executors = ["fixtureunpinned"]')
        self.scenario({"t1": [
            {"read_authors_db": str(self.db), "stdout": ZERO + "\n429 rate limit exceeded\n", "exit": 1},
            {"read_authors_db": str(self.db), "write": {"src/a.py": "A = 1\n"}, "stdout": ZERO},
        ]})
        code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (0, "completed"), err + out)
        self.assertEqual(
            [row["authors"] for row in self.observations()], [["fixture"], ["fixture", "fixtureunpinned"]],
        )
        rows = self.sql("SELECT * FROM loop_task_authors ORDER BY id")
        self.assertEqual([(r["harness"], r["resolved_model"], r["provider"]) for r in rows],
                         [("fixture", "auto", "anthropic"), ("fixtureunpinned", "auto", "unknown")])
        self.assertEqual({(r["run_id"], r["goal_id"], r["wave_branch"], r["repo_root"]) for r in rows},
                         {(payload["run_id"], "e2e", "wave/e2e", str(self.repo))})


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


class GoalContractCliBase(LoopCliE2EBase):
    """Registers the goal file as a stored contract and reads what the loop did with it."""

    def setUp(self):
        super().setUp()
        config = json.loads(self.config.read_text(encoding="utf-8"))
        fixture = config["harnesses"]["fixture"]
        # Two harnesses whose templates really send {model}, from different families.
        for name, model in (("fixturemodel", "fixture-model"), ("fixturealt", "alt-model")):
            config["harnesses"][name] = {
                **fixture, "family": f"{name}-labs", "default_model": model,
                "model_provider": "anthropic" if name == "fixturemodel" else "openai",
                "argv_template": [*fixture["argv_template"], "{model}"],
            }
        config["defaults"] = {"failover_executors": ["fixturealt"]}
        self.config.write_text(json.dumps(config), encoding="utf-8")

    def contract(self, *, extra="", executor="fixture", tier=1, task_id="t1", goal_id="e2e"):
        path = f"src/{task_id}.py"
        self.write_goal(
            [{"id": task_id, "paths": [path], "executor": executor, "tier": tier}],
            extra="spend_cap_usd = 5\n" + extra, goal_id=goal_id,
        )
        self.scenario({task_id: [{"write": {path: "A = 1\n"}, "stdout": ZERO}]})

    def cli(self, *argv):
        return run_cli([*argv, "--db", str(self.db), "--state-out", str(self.state)])

    def register(self, action="create"):
        code, out, err = self.cli("goal", action, "e2e", "--from-file", str(self.goal))
        self.assertEqual(code, 0, err + out)

    def sql(self, statement, *params):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(statement, params).fetchall()

    def assert_nothing_launched(self):
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.critic_calls(), 0)
        self.assertFalse(self.wave_exists())

    def assert_policy_park(self, code, payload, output, task_id="t1"):
        self.assertEqual(code, 1, output)
        self.assertIsNotNone(payload, output)
        parked = payload["parked_tasks"].get(task_id, "")
        self.assertTrue(parked.startswith("executor_policy_violation:"), payload)
        kinds = {row[0] for row in self.sql("SELECT breaker_kind FROM loop_breakers WHERE tripped = 1")}
        self.assertIn("executor_policy_violation", kinds)
        self.assertNotIn("fix_rounds", kinds)


class LockedGoalCliTests(GoalContractCliBase):
    def test_one_byte_drift_is_refused_and_reregistering_recovers(self):
        self.contract()
        self.register()
        with self.goal.open("a", encoding="utf-8") as stream:
            stream.write(" ")
        for execute in (False, True):
            code, _, out, err = self.start(execute=execute)
            self.assertNotEqual(code, 0)
            self.assertIn("goal_spec_drift", out + err)
        self.assert_nothing_launched()
        self.register("update")
        code, payload, out, err = self.start()
        self.assertEqual(code, 0, err + out)
        self.assertTrue(payload["locked_goal"])

    def test_legacy_goal_and_contract_goal_run_side_by_side(self):
        code, _, err = self.cli("goal", "create", "old", "--title", "Legacy", "--owner", "lead")
        self.assertEqual(code, 0, err)
        self.contract()
        self.register()
        code, payload, out, err = self.start()
        self.assertEqual(code, 0, err + out)
        self.write_goal([{"id": "t2", "paths": ["src/b.py"]}], goal_id="old")
        self.scenario({"t2": [{"write": {"src/b.py": "B = 1\n"}, "stdout": ZERO}]})
        # A plain --owner label on a legacy goal is not a contract field.
        code, payload, out, err = self.start()
        self.assertEqual(code, 0, err + out)
        self.assertFalse(payload["locked_goal"])
        code, out, err = self.cli("goal", "list", "--json")
        self.assertEqual(code, 0, err)
        rows = {row["goal_id"]: row for row in json.loads(out)}
        self.assertNotIn("spec_sha256", rows["old"])
        self.assertEqual(len(rows["e2e"]["spec_sha256"]), 64)

    def test_locked_goal_refuses_widening_flags_and_allows_tightening(self):
        extra_hook = self.root / "extra_hook.json"
        extra_hook.write_text("{}\n", encoding="utf-8")
        self.contract(extra=(
            'wall_clock_hours = 1\nmax_session_pct = 80\nmax_weekly_pct = 80\nworker_watchdog_sec = 600\n'
            'failover_executors = ["fixtureunpinned", "fixturealt"]\nhook_paths = ["hooks/project_guard.sh"]\n'
        ))
        self.register()
        for flags in (
            ("--spend", "6"), ("--hours", "2"), ("--max-session-pct", "90"), ("--max-weekly-pct", "90"),
            ("--failover", "fixtureunpinned,fixturecritic"), ("--watchdog-sec", "900"), ("--watchdog-sec", "0"),
            ("--hook", str(extra_hook)),
        ):
            for execute in (False, True):
                with self.subTest(flags=flags, execute=execute):
                    spend = flags[1] if flags[0] == "--spend" else "5"
                    rest = () if flags[0] == "--spend" else flags
                    code, _, out, err = self.start(*rest, spend=spend, execute=execute)
                    self.assertNotEqual(code, 0)
                    self.assertIn("locked_goal_override", out + err)
                    self.assertIn(flags[0], out + err)
        self.assert_nothing_launched()
        code, payload, out, err = self.start(
            "--hours", "0.5", "--max-session-pct", "70", "--max-weekly-pct", "70", "--failover", "fixturealt",
            "--watchdog-sec", "300", "--hook", str(self.repo / "hooks" / "project_guard.sh"),
            spend="4", execute=False,
        )
        self.assertEqual(code, 0, err + out)
        self.assertEqual(payload["overrides_widened"], [])

    def test_allow_override_is_recorded_on_the_loop_run(self):
        self.contract()
        self.register()
        code, payload, out, err = self.start("--allow-override", spend="6")
        self.assertEqual(code, 0, err + out)
        (stored,), = self.sql("SELECT override_json FROM loop_runs WHERE run_id = ?", payload["run_id"])
        record = json.loads(stored)
        self.assertTrue(record["allow_override"])
        self.assertEqual(record["widened"], ["--spend 6 (contract 5)"])

    def test_checks_and_result_are_enforced_now(self):
        action = "create"
        for extra in ('[[checks]]\nid = "c"\ncmd = "true"\n', 'result = "the feature works"\n',
                      'max_goal_repair_rounds = 1\n[result]\nsummary = "the feature works"\n'):
            with self.subTest(extra=extra):
                self.contract(extra=extra)
                self.register(action)
                action = "update"
                code, payload, out, err = self.start(execute=False)
                self.assertEqual(code, 0, err + out)
                self.assertEqual(payload["not_enforced_yet"], [])

    def test_malformed_stored_contract_json_refuses_execute(self):
        self.contract(extra='[[checks]]\nid = "c"\ncmd = "true"\n')
        self.register()
        for column in ("checks_json", "limits_json"):
            (good,), = self.sql(f"SELECT {column} FROM goals WHERE goal_id = 'e2e'")
            for bad in ("not json", '"text"', "{}" if column == "checks_json" else "[]", '[{"id": "c"}]'):
                with self.subTest(column=column, bad=bad):
                    self.sql(f"UPDATE goals SET {column} = ? WHERE goal_id = 'e2e'", bad)
                    code, _, out, err = self.start()
                    self.assertNotEqual(code, 0)
                    self.assertIn(f"goal_fields_not_enforced_yet: {column}", out + err)
            self.sql(f"UPDATE goals SET {column} = ? WHERE goal_id = 'e2e'", good)
        self.assert_nothing_launched()

    def test_spend_caps_are_accepted_stored_and_execute(self):
        self.contract(extra="agents_cap_usd = 40\ndriver_cap_usd = 2.5\n")
        self.register()
        (stored,), = self.sql("SELECT limits_json FROM goals WHERE goal_id = 'e2e'")
        limits = json.loads(stored)
        self.assertEqual((limits["agents_cap_usd"], limits["driver_cap_usd"]), (40, 2.5))
        code, payload, out, err = self.start()
        self.assertEqual(code, 0, err + out)
        self.assertEqual(payload["not_enforced_yet"], [])
        self.assertEqual(len(self.calls("t1")), 1)
        self.assertTrue(self.wave_exists())

    def test_invalid_spend_caps_are_refused(self):
        for key in ("agents_cap_usd", "driver_cap_usd"):
            for value in ("-1", "nan", "inf", '"5"', "true", '""'):
                with self.subTest(key=key, value=value):
                    self.contract(extra=f"{key} = {value}\n")
                    code, _, out, err = self.start()
                    self.assertNotEqual(code, 0)
                    self.assertIn(f"{key} must be a finite number", out + err)
                    code, out, err = self.cli("goal", "create", "e2e", "--from-file", str(self.goal))
                    self.assertNotEqual(code, 0, out)
        self.assert_nothing_launched()

    def test_question_fields_are_enforced_and_execute(self):
        self.contract(extra='owner_planner = "lead"\nquestion_timeout_sec = 60\n')
        self.register()
        code, payload, out, err = self.start()
        self.assertEqual(code, 0, err + out)
        self.assertEqual(payload["not_enforced_yet"], [])
        self.assertEqual((payload["owner_planner"], payload["question_timeout_sec"]), ("lead", 60.0))

    def test_stored_owner_reaches_the_loop(self):
        self.contract(extra='owner_planner = "lead"\n')
        self.register()
        self.assertEqual(self.cli("goal", "update", "e2e", "--owner", "successor")[0], 0)
        code, payload, out, err = self.start(execute=False)
        self.assertEqual(code, 0, err + out)
        self.assertEqual(payload["owner_planner"], "successor", "a locked goal's row is the newer owner")
        self.assertEqual(payload["question_timeout_sec"], 1800.0)
        # On a goal that was never registered from a file, the file wins and the row fills a gap.
        self.assertEqual(self.cli("goal", "create", "old", "--title", "Legacy", "--owner", "stored")[0], 0)
        for extra, owner in (('owner_planner = "lead"\n', "lead"), ("", "stored")):
            self.contract(extra=extra, goal_id="old")
            code, payload, out, err = self.start(execute=False)
            self.assertEqual((code, payload["owner_planner"]), (0, owner), err + out)

    def test_invalid_question_fields_are_refused(self):
        for extra in ("question_timeout_sec = 0\n", "question_timeout_sec = -1\n", "question_timeout_sec = nan\n",
                      'question_timeout_sec = "60"\n', "question_timeout_sec = true\n", "owner_planner = 1\n"):
            with self.subTest(extra=extra):
                self.contract(extra=extra)
                code, _, out, err = self.start(execute=False)
                self.assertNotEqual(code, 0)
                self.assertIn(extra.split(" =")[0], out + err)


class PlannerQuestionCliTests(GoalContractCliBase):
    """Reviewer questions through the real CLI loop, worker, critic, and stored review rows."""

    COST = {"total_cost_usd": 0.0, "cost_status": "zero_fixture", "reviewed_files": ["src/t1.py"]}

    @staticmethod
    def finding(title, action):
        return {"category": "design", "file_path": "src/t1.py", "line_number": 1, "title": title,
                "detail": f"{title} detail", "suggested_fix": None, "action": action}

    def setUp(self):
        super().setUp()
        self.contract(tier=2, extra='owner_planner = "lead"\n')
        self.scenario({"t1": [{"write": {"src/t1.py": f"A = {n}\n"}, "stdout": ZERO} for n in range(1, 6)]})
        ask = {"fields": {**self.COST, "verdict": "changes_requested", "blockers": [
            self.finding("Which store?", "ask"), self.finding("Leaked handle", "fix")]}}
        reject = {"fields": {**self.COST, "verdict": "changes_requested",
                             "blockers": [self.finding("Wrong constant", "fix")]}}
        self.critic_config({"steps": [ask, reject, {"fields": self.COST}]})

    def answering(self, then=None):
        """Real inbox delivery, then the planner's answer arrives before the first poll."""
        def deliver(conn, question_id, **options):
            result = deliver_question_to_planner(conn, question_id, **{**options, "env": {}})
            self.assertTrue(result[0], result)
            answer_question(conn, question_id, "Use the file store.", actor="lead", env={})
            self.rounds_after_answer = self.next_rounds(conn)
            if then is not None:
                then(conn, question_id)
            return result
        return patch("ocx.loop_engine.deliver_question_to_planner", deliver)

    @staticmethod
    def next_rounds(conn):
        task = conn.execute("SELECT project, review_rounds FROM tasks WHERE task_id = 't1'").fetchone()
        rows = list_critic_reviews(conn, task[0], "t1")
        return next_effective_round(rows, fallback_rounds=task[1]), next_governed_round(rows, completed_rounds=task[1])

    def test_tier2_ask_answer_reject_fix_approve_stays_inside_the_round_cap(self):
        with self.answering():
            code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (0, "completed"), err + out)
        self.assertEqual(self.sql("SELECT round_num, verdict FROM critic_reviews ORDER BY review_id"),
                         [(1, "changes_requested"), (1, "changes_requested"), (2, "approve")])
        self.assertEqual(self.rounds_after_answer, (1, 1))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(self.next_rounds(conn), (3, 3), "both real rounds still count against the cap of 2")
        self.assertEqual(self.sql("SELECT task_id, priority FROM planner_delivery_queue"), [("t1", "decision")])

        prompts = [call["prompt"] for call in self.calls("t1")]
        self.assertEqual(len(prompts), 3)
        self.assertNotIn("Use the file store.", prompts[0])
        self.assertIn("Leaked handle", prompts[1])
        self.assertIn("Wrong constant", prompts[2])
        for prompt in prompts[1:]:
            self.assertEqual(prompt.count("Use the file store."), 1)
        first, *later = self.critic_prompts()
        self.assertNotIn("Use the file store.", first)
        self.assertEqual(len(later), 2)
        for prompt in later:
            self.assertIn("Use the file store.", prompt)

    def test_an_unanswered_ask_still_spends_its_round(self):
        self.write_goal([{"id": "t1", "paths": ["src/t1.py"], "tier": 2}],
                        extra='spend_cap_usd = 5\nowner_planner = "lead"\nquestion_timeout_sec = 1\n')
        with patch.dict(os.environ, {"OCX_DISABLE_PLANNER_NOTIFY": "0"}):
            code, payload, out, err = self.start()
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["parked_tasks"], {"t1": "critic_ask_human_timeout"})
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(self.next_rounds(conn), (2, 2))

    def test_disabled_delivery_parks_the_task(self):
        with patch.dict(os.environ, {"OCX_DISABLE_PLANNER_NOTIFY": "1"}), \
                patch("ocx.loop_engine.time.sleep") as sleep:
            code, payload, out, err = self.start()
        self.assertEqual(code, 1, err + out)
        self.assertEqual(payload["parked_tasks"],
                         {"t1": "critic_ask_human_delivery_refused: planner_notify_disabled"})
        self.assertNotIn(5.0, [call.args[0] for call in sleep.call_args_list])
        self.assertEqual(self.sql("SELECT status FROM loop_questions"), [("cancelled",)])

    def test_restart_gives_worker_and_critic_the_ruling_of_this_scope_only(self):
        def stop_and_add_foreign_rulings(conn, question_id):
            mine = get_question(conn, question_id)
            scope = {key: mine[key] for key in ("project", "repo_root", "goal_id", "wave_branch", "task_id")}
            for key, other in (("repo_root", str(self.root / "other")), ("goal_id", "other"),
                               ("wave_branch", "wave/other"), ("task_id", "t9")):
                row = create_question(
                    conn, run_id="other-run", round_num=1, kind="critic_ask", recipient_planner="lead",
                    question={"summary": "?"}, expires_at="2999-01-01T00:00:00Z", **{**scope, key: other},
                )
                answer_question(conn, row["question_id"], "LEAKED RULING", actor="lead", env={})
            stop_loop_run(conn, mine["run_id"], "operator")

        with self.answering(then=stop_and_add_foreign_rulings):
            code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (1, "stopped_manual"), err + out)
        self.assertEqual((len(self.calls("t1")), self.critic_calls()), (1, 1))
        self.critic_config({"fields": self.COST})
        code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (0, "completed"), err + out)
        worker, critic = self.calls("t1")[1]["prompt"], self.critic_prompts()[1]
        self.assertIn("Leaked handle", worker)
        for prompt in (worker, critic):
            self.assertIn("Use the file store.", prompt)
            self.assertNotIn("LEAKED RULING", prompt)

    def test_goal_stop_while_waiting_cancels_the_question(self):
        def deliver(conn, question_id, **options):
            code, out, err = self.cli("goal", "stop", "e2e", "--reason", "operator")
            self.assertEqual(code, 0, err + out)
            return True, {}

        with patch("ocx.loop_engine.deliver_question_to_planner", deliver):
            code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (1, "stopped_goal"), err + out)
        self.assertEqual(self.sql("SELECT status FROM loop_questions"), [("cancelled",)])
        self.assertEqual(len(self.calls("t1")), 1)

    def test_without_an_owner_nothing_is_stored(self):
        self.write_goal([{"id": "t1", "paths": ["src/t1.py"], "tier": 2}], extra="spend_cap_usd = 5\n")
        code, payload, out, err = self.start()
        self.assertEqual((code, payload["parked_tasks"]), (1, {"t1": "critic_ask_human"}), err + out)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM loop_questions"), [(0,)])


class GoalPolicyCliTests(GoalContractCliBase):
    def test_disallowed_executor_never_launches_registered_or_not(self):
        for registered in (False, True):
            with self.subTest(registered=registered):
                self.contract(extra='[executors]\nallowed = ["claude"]\n')
                if registered:
                    # The loop already created this goal row without a contract.
                    self.register("update")
                code, payload, out, err = self.start()
                self.assert_policy_park(code, payload, err + out)
                self.assert_nothing_launched()

    def test_empty_or_malformed_policy_launches_nothing(self):
        for extra in ("[executors]\nallowed = []\n", "[executors]\nallowed_models = []\n"):
            with self.subTest(extra=extra):
                self.contract(extra=extra)
                code, payload, out, err = self.start()
                self.assert_policy_park(code, payload, err + out)
        self.contract()
        self.register("update")
        self.sql("UPDATE goals SET allowed_executors_json = 'not json' WHERE goal_id = 'e2e'")
        code, payload, out, err = self.start()
        self.assert_policy_park(code, payload, err + out)
        self.assert_nothing_launched()

    def test_allowed_models_refuses_a_model_the_harness_never_sends(self):
        self.contract(extra='[executors]\nallowed_models = ["fixture-model"]\n')
        code, payload, out, err = self.start()
        self.assert_policy_park(code, payload, err + out)
        self.assert_nothing_launched()

    def test_allowed_executor_and_sent_model_complete(self):
        self.contract(executor="fixturemodel",
                      extra='[executors]\nallowed = ["fixturemodel"]\nallowed_models = ["fixture-model"]\n')
        code, payload, out, err = self.start()
        self.assertEqual(code, 0, err + out)
        self.assertEqual(len(self.calls("t1")), 1)

    def test_loop_failover_checks_the_model_not_only_the_harness(self):
        for models, launches in (('["fixture-model"]', 1), ('["fixture-model", "alt-model"]', 2)):
            with self.subTest(models=models):
                goal_id = f"e2e-{launches}"
                self.write_goal(
                    [{"id": f"t{launches}", "paths": [f"src/{launches}.py"], "executor": "fixturemodel"}],
                    goal_id=goal_id, extra=(
                        'failover_executors = ["fixturealt"]\n'
                        f'[executors]\nallowed = ["fixturemodel", "fixturealt"]\nallowed_models = {models}\n'
                    ),
                )
                self.scenario({f"t{launches}": [
                    {"stdout": ZERO + "\nError: quota exceeded", "exit": 1},
                    {"write": {f"src/{launches}.py": "X = 1\n"}, "stdout": ZERO},
                ]})
                (self.root / "cooldowns.json").unlink(missing_ok=True)
                code, payload, out, err = self.start()
                self.assertEqual(len(self.calls(f"t{launches}")), launches, err + out)
                if launches == 1:
                    self.assert_policy_park(code, payload, err + out, task_id="t1")
                    self.assertEqual(payload["failovers"], [])
                else:
                    self.assertEqual([f["to_executor"] for f in payload["failovers"]], ["fixturealt"])

    def test_disallowed_reviewer_never_starts(self):
        for index, extra in enumerate((
            '[reviewers]\nallowed = ["claude"]\n',
            "[reviewers]\nallowed = []\n",
            '[reviewers]\nallowed_models = ["fixture-critic-model"]\n',  # the template never sends it
        )):
            with self.subTest(extra=extra):
                task_id = f"r{index}"
                self.contract(tier=2, extra=extra, task_id=task_id, goal_id=f"e2e-{task_id}")
                code, payload, out, err = self.start()
                self.assert_policy_park(code, payload, err + out, task_id=task_id)
                self.assertEqual(len(self.calls(task_id)), 1)
                self.assertEqual(self.critic_calls(), 0)

    def test_allowed_reviewer_reviews_and_merges(self):
        self.contract(tier=2, extra='[reviewers]\nallowed = ["fixturecritic"]\n')
        self.critic_config({"fields": {"total_cost_usd": 0.0, "cost_status": "zero_fixture", "reviewed_files": ["src/t1.py"]}})
        code, payload, out, err = self.start()
        self.assertEqual(code, 0, err + out)
        self.assertEqual(self.critic_calls(), 1)

    def cut_linked_task(self, executor):
        code, out, err = self.cli(
            "cut", "t1", "--repo", str(self.repo), "--goal", "Fixture task t1", "--allow", "src/a.py",
            "--accept", "true", "--executor", executor, "--goal-id", "e2e",
        )
        self.assertEqual(code, 0, err + out)

    def test_run_refuses_a_disallowed_pair_for_a_linked_task(self):
        self.contract(extra='[executors]\nallowed = ["fixturemodel"]\nallowed_models = ["fixture-model"]\n')
        self.register()
        self.cut_linked_task("fixturemodel")
        for flags in (
            ("--executor", "fixture"), ("--executor", "fixturemodel", "--model", "other-model"),
            ("--executor", "fixturealt"),
        ):
            for mode in (("--dry-run",), ("--backend", "subprocess", "--wait")):
                with self.subTest(flags=flags, mode=mode):
                    code, out, err = self.cli("run", "t1", *flags, *mode)
                    self.assertNotEqual(code, 0, out)
                    self.assertIn("executor_policy_violation", out + err)
        self.assertEqual(self.calls(), [])
        for executor in ("fixturemodel", "auto"):
            code, out, err = self.cli("run", "t1", "--executor", executor, "--dry-run", "--json")
            self.assertEqual(code, 0, err + out)
            self.assertEqual(json.loads(out)["executor"], "fixturemodel")

    def test_run_cooldown_failover_refuses_a_disallowed_replacement(self):
        self.contract(extra='[executors]\nallowed_models = ["fixture-model"]\n')
        self.register()
        self.cut_linked_task("fixturemodel")
        record_quota_cooldown("fixturemodel", reason="quota_exceeded", ttl_sec=600,
                              custom=json.loads(self.config.read_text())["harnesses"],
                              path=self.root / "cooldowns.json")
        code, out, err = self.cli("run", "t1", "--executor", "fixturemodel", "--backend", "subprocess", "--wait")
        self.assertNotEqual(code, 0, out)
        self.assertIn("executor_policy_violation", out + err)
        self.assertEqual(self.calls(), [])

    def test_run_quota_failover_parks_instead_of_launching_a_disallowed_replacement(self):
        self.contract(extra='[executors]\nallowed_models = ["fixture-model"]\n')
        self.register()
        self.cut_linked_task("fixturemodel")
        self.scenario({"t1": [{"stdout": "Error: quota exceeded", "exit": 1}]})
        code, out, err = self.cli("run", "t1", "--executor", "fixturemodel", "--backend", "subprocess", "--wait")
        self.assertEqual(len(self.calls("t1")), 1, err + out)
        (state, reason), = self.sql("SELECT state, reason FROM tasks WHERE task_id = 't1'")
        self.assertEqual(state, "needs_you", reason)
        self.assertTrue(reason.startswith("executor_policy_violation:"), reason)

    def test_autofix_repair_obeys_the_goal_policy(self):
        for allowed, repairs in (('["claude"]', 0), ('["codex"]', 1)):
            with self.subTest(allowed=allowed):
                goal_id, task_id = f"fix-{repairs}", f"fix{repairs}"
                self.write_goal([{"id": task_id, "paths": ["src/a.py"]}], goal_id=goal_id,
                                extra=f"spend_cap_usd = 5\n[executors]\nallowed = {allowed}\n")
                code, out, err = self.cli("goal", "create", goal_id, "--from-file", str(self.goal))
                self.assertEqual(code, 0, err + out)
                code, out, err = self.cli(
                    "cut", task_id, "--repo", str(self.repo), "--goal", "Fix it", "--allow", "src/a.py",
                    "--accept", "false", "--executor", "codex", "--goal-id", goal_id,
                )
                self.assertEqual(code, 0, err + out)
                with patch("ocx.cli.run_guarded_host_repair", return_value=1) as repair:
                    code, out, err = self.cli("autofix", task_id, "--max-rounds", "1")
                self.assertEqual(repair.call_count, repairs, err + out)
                if not repairs:
                    self.assertIn("executor_policy_violation", out + err)


class GoalGateCliBase(GoalContractCliBase):
    """Fixture reviewers and assertions for goals that declare [[checks]] or a result."""

    PASS = {"result": "The wave delivers it.\nVERDICT:{nonce}:pass", "total_cost_usd": 0.03}
    REVIEWERS = '[reviewers]\nallowed = ["fixturecritic"]\n'

    def setUp(self):
        super().setUp()
        config = json.loads(self.config.read_text(encoding="utf-8"))
        harnesses = config["harnesses"]
        # A worker of the same vendor as fixturecritic, a reviewer that really sends its model, and one
        # whose CLI is not installed.
        harnesses["fixturegoogle"] = {**harnesses["fixture"], "family": "google-labs", "model_provider": "google"}
        harnesses["fixturesender"] = {
            **harnesses["fixturecritic"], "family": "sender-labs", "default_model": "gemini-fixture",
            "critic_argv_template": [*harnesses["fixturecritic"]["critic_argv_template"], "{model}"],
        }
        harnesses["fixturemissing"] = {
            **harnesses["fixturecritic"], "family": "missing-labs", "executable": str(self.root / "no-such-cli"),
        }
        # The default chain's harness sends a model of no known vendor: the probe would rightly refuse it.
        del config["defaults"]
        self.config.write_text(json.dumps(config), encoding="utf-8")
        self.main_sha = self.git("rev-parse", "HEAD")
        self.verifier(self.PASS)

    def verifier(self, reply):
        (self.fixture_dir / "verifier.json").write_text(json.dumps(reply), encoding="utf-8")

    def verifier_calls(self):
        path = self.fixture_dir / "verifier_calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def gated(self, *commands, extra="", reviewers=REVIEWERS, **options):
        checks = "".join(f'[[checks]]\nid = "c{n}"\ncmd = "{cmd}"\n' for n, cmd in enumerate(commands, start=1))
        self.contract(extra=f'{extra}result = "src/t1.py sets A"\n{reviewers}{checks}', **options)

    def assert_stopped(self, status, *, launched=1, verifier_calls=0):
        """The run ended as `status` with exit 1; the stored row agrees and main never moved."""
        code, payload, out, err = self.start()
        self.assertIsNotNone(payload, err + out)
        self.assertEqual((code, payload["status"]), (1, status), err + out)
        (stored, ended, reason), = self.sql(
            "SELECT status, ended_at, stop_reason FROM loop_runs WHERE run_id = ?", payload["run_id"])
        self.assertEqual((stored, reason), (status, payload["stop_reason"]))
        self.assertTrue(ended)
        self.assertEqual(len(self.calls()), launched)
        self.assertEqual(len(self.verifier_calls()), verifier_calls)
        self.assertEqual(self.wave_exists(), bool(launched), "a merged wave is kept, never removed")
        self.assert_main_untouched()
        return payload

    def assert_main_untouched(self):
        self.assertEqual(self.git("rev-parse", "HEAD"), self.main_sha)
        self.assertNotIn("pitloop-goal-verif", self.git("worktree", "list", "--porcelain"))


class GoalGateCliTests(GoalGateCliBase):
    """The pre-launch probe and the final 3-state gate through the real CLI, worker, checks and verifier."""

    def test_happy_path_completes_with_an_independent_nonce_verdict(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["harnesses"]["fixturecritic"]["auth_env_vars"] = ["FIXTURE_LOGIN"]
        self.config.write_text(json.dumps(config), encoding="utf-8")
        self.gated("test -f src/t1.py", tier=2)
        self.critic_config({"fields": {"total_cost_usd": 0.02, "reviewed_files": ["src/t1.py"]}})
        with patch.dict(os.environ, {"FIXTURE_LOGIN": "x", "FIXTURECRITIC_HOME": "x", "OTHER_TOKEN": "x"}):
            code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (0, "completed"), err + out)
        self.assertEqual(payload["capability_probe"]["status"], "ready")
        self.assertEqual(payload["goal_verification"]["outcome"], "pass")
        self.assertEqual((payload["spent_usd"], payload["cost_status"]), (0.05, "reported"))
        self.assertEqual((self.critic_calls(), len(self.verifier_calls())), (1, 1))
        call, = self.verifier_calls()
        self.assertEqual(call["src"], ["src/t1.py"], "the verifier sees the wave commit, not the checkout")
        self.assertNotEqual(call["cwd"], str(self.repo))
        self.assertIn("src/t1.py sets A", call["prompt"])
        self.assertLessEqual({"FIXTURE_LOGIN", "FIXTURECRITIC_HOME"}, set(call["env"]))
        self.assertNotIn("OTHER_TOKEN", call["env"], "the verifier gets no secret of anything else")
        row, = self.sql("SELECT run_id, outcome, wave_sha, verifier_harness, verifier_provider, cost_usd "
                        "FROM goal_verifications")
        self.assertEqual(row, (payload["run_id"], "pass", self.git("rev-parse", "wave/e2e"),
                               "fixturecritic", "google", 0.03))
        self.assert_main_untouched()
        # A restart launches no worker again, and verifies the same wave afresh.
        code, _, out, err = self.start(as_json=False)
        self.assertEqual(code, 0, err + out)
        self.assertIn("[goal probe] ready", out)
        self.assertIn("[goal verification] pass: all 1 checks passed", out)
        self.assertEqual((len(self.calls()), len(self.verifier_calls())), (1, 2))

    def test_a_blocked_probe_launches_no_worker(self):
        for missing, options in (
            ("teleport", {"reviewers": self.REVIEWERS + '[[checks]]\nid = "t"\ncmd = "true"\nrequires = ["teleport"]\n'}),
            ("independent_verifier", {"executor": "fixturegoogle"}),
            ("independent_verifier", {"extra": 'failover_executors = ["fixturegoogle"]\n'}),
            ("independent_verifier", {"reviewers": self.REVIEWERS + '[executors]\nallowed = ["fixture", "fixturegoogle"]\n'}),
            ("independent_verifier", {"reviewers": '[reviewers]\nallowed = ["fixturemissing"]\n'}),
        ):
            with self.subTest(missing=missing, options=options):
                self.gated("true", **options)
                payload = self.assert_stopped("could_not_check", launched=0)
                self.assertEqual(payload["capability_probe"]["missing_capabilities"], [missing])
                self.assertIn(missing, payload["stop_reason"])
                self.assertIsNone(payload["goal_verification"])
                self.assertEqual(payload["cost_status"], "zero_fixture")

    def test_exit_zero_without_a_nonce_verdict_could_not_check(self):
        self.gated("true")
        self.verifier({"result": "Everything looks good to me. pass", "total_cost_usd": 0.03})
        payload = self.assert_stopped("could_not_check", verifier_calls=1)
        self.assertIn("no_nonce_verdict", payload["stop_reason"])
        self.assertEqual(payload["spent_usd"], 0.03)

    def test_six_of_nine_unrun_checks_are_all_named(self):
        self.gated("true", "exit 127", "exit 126", "true", "no-such-command-here", "exit 124",
                   "echo 'Ran 0 tests in 0.000s'; exit 5", "exit 125", "true")
        payload = self.assert_stopped("could_not_check")
        unrun = ["c2", "c3", "c5", "c6", "c7", "c8"]
        self.assertEqual(payload["goal_verification"]["unrun_checks"], unrun)
        self.assertIn(f"unrun checks: {', '.join(unrun)}", payload["stop_reason"])
        self.assertIn("6 of 9 checks did not run", payload["goal_verification"]["summary"])
        self.assertEqual(payload["cost_status"], "zero_fixture")

    def test_authors_that_exhaust_every_reviewer_could_not_check(self):
        self.gated("true", extra='failover_executors = ["fixturegoogle"]\n')
        self.scenario({"t1": [{"stdout": ZERO + "\n429 rate limit exceeded\n", "exit": 1},
                              {"write": {"src/t1.py": "A = 1\n"}, "stdout": ZERO}]})
        # The real probe already refuses this chain (see above); the final gate must not rely on that.
        with patch("ocx.cli.run_capability_probe", return_value={"status": "ready"}):
            payload = self.assert_stopped("could_not_check", launched=2)
        self.assertEqual(self.sql("SELECT harness FROM loop_task_authors ORDER BY id"),
                         [("fixture",), ("fixturegoogle",)])
        self.assertEqual(payload["goal_verification"]["missing_capabilities"], ["independent_verifier"])

    def test_a_failed_check_fails_the_goal_and_keeps_the_wave(self):
        self.gated("true", "grep -q 'A = 2' src/t1.py")
        payload = self.assert_stopped("failed_goal_check")
        self.assertIn("failed checks: c2", payload["stop_reason"])
        self.assertEqual(self.git("show", "wave/e2e:src/t1.py"), "A = 1")
        self.assertEqual(payload["merged_tasks"], ["t1"])

    def test_a_verifier_fail_verdict_fails_the_goal(self):
        self.gated("true")
        self.verifier({**self.PASS, "result": "A is wrong.\nVERDICT:{nonce}:fail"})
        self.assert_stopped("failed_goal_check", verifier_calls=1)

    def test_an_unknown_verifier_cost_is_reported_as_unknown(self):
        self.gated("true")
        self.verifier({"result": self.PASS["result"]})
        code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (0, "completed"), err + out)
        self.assertEqual((payload["cost_status"], payload["unknown_cost_operations"]), ("unknown", ["goal_verify"]))

    def test_an_invalid_verifier_cost_never_passes(self):
        self.gated("true")
        self.verifier({**self.PASS, "total_cost_usd": -1.0})
        payload = self.assert_stopped("could_not_check", verifier_calls=1)
        self.assertEqual(payload["cost_status"], "unknown")

    def test_goal_stop_wins_before_the_gate_and_before_the_verifier(self):
        def stopping(real):
            def run(*args, **kwargs):
                result = real(*args, **kwargs)
                self.assertEqual(self.cli("goal", "stop", "e2e", "--reason", "operator")[0], 0)
                return result
            return run

        from ocx.goal_verifier import run_goal_checks

        self.gated("true")
        for target, real, verified in (
            ("ocx.loop_engine._record_task_merge", _record_task_merge, False),
            ("ocx.goal_verifier.run_goal_checks", run_goal_checks, True),
        ):
            with self.subTest(target=target), patch(target, stopping(real)):
                payload = self.assert_stopped("stopped_goal")
                self.assertEqual(payload["goal_verification"] is not None, verified)
                self.assertEqual(payload["spent_usd"], 0.0)
            self.assertEqual(self.cli("goal", "resume", "e2e")[0], 0)

    def test_an_executed_model_outside_the_policy_never_passes(self):
        policy = '[reviewers]\nallowed = ["fixturesender"]\nallowed_models = ["gemini-fixture"]\n'
        self.gated("true", reviewers=policy)
        self.verifier({**self.PASS, "model": "gemini-other"})
        payload = self.assert_stopped("could_not_check", verifier_calls=1)
        self.assertIn("reviewer_policy_violation", payload["stop_reason"])
        self.assertEqual(payload["spent_usd"], 0.03, "a refused verdict was still paid for")
        self.verifier({**self.PASS, "model": "gemini-fixture"})
        code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (0, "completed"), err + out)


class GoalRepairCliTests(GoalGateCliBase):
    """One bounded repair of a goal whose parts all merged but do not fit together (A = 1, B = 2)."""

    COST = {"total_cost_usd": 0.0, "cost_status": "zero_fixture"}
    # The executor is always named: "auto" could route to a real CLI of this machine.
    SPEC = {"goal": "Make A equal to B", "allowed_paths": ["src/a.py"], "acceptance_cmd": "test -f src/a.py",
            "executor": "fixture"}
    A_EQUALS_B = "test $(cut -c5- src/a.py) = $(cut -c5- src/b.py)"

    def setUp(self):
        super().setUp()
        self.repair_id = self.repair_task(1)
        self.goal_file()
        self.repair_writes({"src/a.py": "A = 2\n"})
        self.critic_config({"fields": {**self.COST, "reviewed_files": ["src/a.py", "src/b.py"]}})
        self.asked = []

    def repair_task(self, index):
        scope = "\0".join(("repo", str(self.repo), "e2e", "wave/e2e"))
        return f"goal-repair-{hashlib.sha256(scope.encode()).hexdigest()[:8]}-{index}"

    def goal_file(self, *, owner='owner_planner = "lead"\n', rounds=1, check=A_EQUALS_B, policy="", extra="",
                  executor="fixture", t2_tier=1):
        self.write_goal(
            [{"id": "t1", "paths": ["src/a.py"], "executor": executor},
             {"id": "t2", "paths": ["src/b.py"], "executor": executor, "tier": t2_tier,
              "acceptance": "grep -q '^B = ' src/b.py"}],
            extra=f'spend_cap_usd = 5\n{owner}max_goal_repair_rounds = {rounds}\n{extra}result = "A equals B"\n'
                  f'{self.REVIEWERS}{policy}[[checks]]\nid = "equal"\ncmd = "{check}"\n',
        )

    def repair_writes(self, files, **step):
        self.scenario({
            "t1": [{"write": {"src/a.py": "A = 1\n"}, "stdout": ZERO}],
            "t2": [{"write": {"src/b.py": "B = 2\n"}, "stdout": ZERO}],
            # A second round needs a change of its own to commit.
            self.repair_id: [{"write": {path: text + "\n" * extra for path, text in files.items()}, "stdout": ZERO, **step}
                             for extra in range(2)],
        })

    def repairing(self, **changes):
        """Real inbox delivery, then the planner submits a repair through the real CLI."""
        spec_path = self.root / "repair.json"
        spec_path.write_text(json.dumps({**self.SPEC, **changes}), encoding="utf-8")

        def deliver(conn, question_id, **options):
            result = deliver_question_to_planner(conn, question_id, **{**options, "env": {}})
            self.assertTrue(result[0], result)
            self.asked.append(get_question(conn, question_id))
            code, out, err = self.cli("loop", "repair", question_id, "--from-file", str(spec_path), "--actor", "lead")
            self.assertEqual(code, 0, err + out)
            return result
        return patch("ocx.loop_engine.deliver_question_to_planner", deliver)

    def ledger(self):
        return self.sql("SELECT repair_index, repair_task_id, status FROM loop_goal_repairs ORDER BY repair_index")

    def assert_completed(self):
        code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (0, "completed"), err + out)
        self.assert_main_untouched()
        return payload

    def assert_failed(self, status="failed_goal_check", *, wave_a="A = 1", repair_launches=0):
        code, payload, out, err = self.start()
        self.assertEqual((code, payload["status"]), (1, status), err + out)
        self.assertEqual(self.git("show", "wave/e2e:src/a.py"), wave_a)
        self.assertEqual(self.git("show", "wave/e2e:src/b.py"), "B = 2")
        self.assertEqual(len(self.calls(self.repair_id)), repair_launches)
        self.assert_main_untouched()
        return payload

    def test_a_repair_from_the_wave_tip_passes_the_whole_gate_again(self):
        self.goal_file(t2_tier=3)
        with self.repairing(tier=1):
            payload = self.assert_completed()
        self.assertEqual(payload["merged_tasks"], ["t1", "t2", self.repair_id])
        self.assertEqual([(row["repair_index"], row["repair_task_id"], row["status"]) for row in payload["goal_repairs"]],
                         [(1, self.repair_id, "merged")])
        question, = self.asked
        asked = json.loads(question["question_json"])
        self.assertEqual((question["kind"], asked["repair_index"], asked["existing_task_ids"]),
                         ("goal_repair", 1, ["t1", "t2"]))
        self.assertEqual([item["check_id"] for item in asked["failed_checks"]], ["equal"])
        # Cut from the wave tip that failed, so it holds both tasks; never below the goal's highest tier.
        self.assertEqual(self.sql("SELECT base_sha, tier FROM tasks WHERE task_id = ?", self.repair_id),
                         [(asked["wave_sha"], 3)])
        self.assertEqual(self.git("show", f"{asked['wave_sha']}:src/a.py"), "A = 1")
        self.assertEqual(self.git("show", f"pitloop/{self.repair_id}:src/b.py"), "B = 2")
        self.assertEqual(self.git("show", "wave/e2e:src/a.py"), "A = 2")
        self.assertEqual(self.critic_calls(), 2, "one review of t2 and one of the repair")
        self.assertEqual(self.sql("SELECT task_id, is_repair FROM loop_task_merges ORDER BY task_id"),
                         [(self.repair_id, 1), ("t1", 0), ("t2", 0)])
        self.assertEqual(self.sql("SELECT harness, provider FROM loop_task_authors WHERE task_id = ?", self.repair_id),
                         [("fixture", "anthropic")])
        self.assertEqual(self.sql("SELECT outcome FROM goal_verifications ORDER BY id"), [("fail",), ("pass",)])
        self.assertEqual(len(self.verifier_calls()), 1)

    def test_a_restart_after_the_repair_launches_nothing_and_checks_its_receipt(self):
        with self.repairing():
            self.assert_completed()
        launched, reviewed = len(self.calls()), self.critic_calls()
        with patch("ocx.loop_engine.deliver_question_to_planner") as deliver:
            payload = self.assert_completed()
            self.assertEqual(payload["merged_tasks"], ["t1", "t2", self.repair_id])
            self.sql("UPDATE loop_goal_repairs SET spec_sha256 = 'drifted'")
            payload = self.assert_failed("failed_wave_integrity", wave_a="A = 2", repair_launches=1)
        self.assertIn(f"{self.repair_id}: repair spec changed after it merged", payload["stop_reason"])
        deliver.assert_not_called()
        self.assertEqual((len(self.calls()), self.critic_calls(), len(self.asked)), (launched, reviewed, 1))

    def crash_then_restart(self, target, real, crashes, *, ledger, repair_launches):
        """Crash inside `target`, then prove that a restart finishes the same repair without a question."""
        def crashing(*args, **kwargs):
            if crashes(args):
                raise RuntimeError("crash")
            return real(*args, **kwargs)

        with self.repairing(), patch(target, crashing), self.assertRaisesRegex(RuntimeError, "crash"):
            self.start()
        self.assertEqual(self.sql("SELECT COUNT(*) FROM sqlite_master WHERE name = 'loop_goal_repairs'"), [(1,)])
        self.assertEqual((self.ledger(), len(self.calls(self.repair_id))), (ledger, repair_launches))
        with patch("ocx.loop_engine.deliver_question_to_planner") as deliver:
            payload = self.assert_completed()
        deliver.assert_not_called()
        self.assertEqual(self.ledger(), [(1, self.repair_id, "merged")])
        self.assertEqual(payload["merged_tasks"], ["t1", "t2", self.repair_id])
        self.assertEqual(self.sql("SELECT is_repair FROM loop_task_merges WHERE task_id = ?", self.repair_id), [(1,)])
        self.assertEqual({task: len(self.calls(task)) for task in ("t1", "t2", self.repair_id)},
                         {"t1": 1, "t2": 1, self.repair_id: 1})

    def test_a_crash_after_acceptance_resumes_the_same_repair(self):
        self.crash_then_restart(
            "ocx.loop_engine._set_goal_repair_status", _set_goal_repair_status, lambda args: True,
            ledger=[(1, self.repair_id, "accepted")], repair_launches=0)

    def test_a_crash_between_the_answer_and_the_ledger_never_asks_twice(self):
        self.crash_then_restart(
            "ocx.loop_engine._accept_goal_repair", None, lambda args: True, ledger=[], repair_launches=0)

    def test_a_crash_between_the_repair_merge_and_its_receipt_is_reconciled(self):
        self.crash_then_restart(
            "ocx.loop_engine._record_task_merge", _record_task_merge, lambda args: args[3].task_id == self.repair_id,
            ledger=[(1, self.repair_id, "running")], repair_launches=1)

    def test_a_tampered_unfinished_repair_never_launches(self):
        with self.repairing(), patch("ocx.loop_engine._set_goal_repair_status", side_effect=RuntimeError("crash")), \
                self.assertRaisesRegex(RuntimeError, "crash"):
            self.start()
        self.sql("UPDATE loop_goal_repairs SET spec_json = replace(spec_json, 'src/a.py', 'src/b.py')")
        payload = self.assert_failed("failed_wave_integrity")
        self.assertIn("repair spec changed after it was accepted", payload["stop_reason"])

    def test_a_second_failure_ends_the_goal_and_keeps_the_wave(self):
        self.repair_writes({"src/a.py": "A = 3\n"})
        with self.repairing():
            payload = self.assert_failed(wave_a="A = 3", repair_launches=1)
        self.assertIn("no repair round is left (1 of 1 used)", payload["stop_reason"])
        self.assertIn("failed checks: equal", payload["stop_reason"])
        self.assertEqual((self.ledger(), len(self.asked)), ([(1, self.repair_id, "merged")], 1))
        self.assertEqual(self.sql("SELECT outcome FROM goal_verifications"), [("fail",), ("fail",)])

    def test_a_repair_that_breaks_an_accumulated_check_is_rolled_back(self):
        self.repair_writes({"src/b.py": "C = 1\n"})
        with self.repairing(allowed_paths=["src/b.py"], acceptance_cmd="test -f src/b.py"):
            payload = self.assert_failed(repair_launches=1)
        self.assertIn("merge_failed", payload["parked_tasks"][self.repair_id])
        self.assertIn("Post-merge check for 't2' failed", payload["stop_reason"])
        self.assertEqual(self.ledger(), [(1, self.repair_id, "failed")])
        self.assertEqual(payload["merged_tasks"], ["t1", "t2"])

    def test_a_rejected_repair_never_merges(self):
        self.critic_config({"fields": {**self.COST, "verdict": "changes_requested", "reviewed_files": ["src/a.py"],
                                       "blockers": [PlannerQuestionCliTests.finding("Wrong constant", "fix")]}})
        with self.repairing():
            payload = self.assert_failed(repair_launches=2)
        self.assertIn(self.repair_id, payload["parked_tasks"])
        self.assertEqual(self.ledger(), [(1, self.repair_id, "failed")])

    def assert_refused_repair(self, wanted):
        with self.repairing(executor=wanted):
            payload = self.assert_failed()
        self.assertTrue(payload["parked_tasks"][self.repair_id].startswith("executor_policy_violation:"), payload)
        self.assertIn("executor_policy_violation", payload["stop_reason"])
        self.assertEqual(self.ledger(), [(1, self.repair_id, "parked")])
        self.assertEqual(self.sql("SELECT * FROM loop_task_authors WHERE task_id = ?", self.repair_id), [])

    def test_a_disallowed_executor_never_launches(self):
        self.goal_file(policy='[executors]\nallowed = ["fixture"]\n')
        self.assert_refused_repair("fixturemodel")

    def test_a_disallowed_model_never_launches(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["harnesses"]["fixturemodel"]["default_model"] = "claude-fixture"  # a name that proves its vendor
        self.config.write_text(json.dumps(config), encoding="utf-8")
        self.goal_file(executor="fixturemodel", policy='[executors]\nallowed = ["fixturemodel", "fixturealt"]\n'
                                                       'allowed_models = ["claude-fixture"]\n')
        self.assert_refused_repair("fixturealt")

    def test_hook_drift_in_the_repair_worktree_stops_the_loop(self):
        self.goal_file(extra='hook_paths = ["hooks/project_guard.sh"]\n')
        self.repair_writes({"src/a.py": "A = 2\n"}, raw_write={"hooks/project_guard.sh": "#!/bin/sh\nexit 1\n"})
        with self.repairing():
            self.assert_failed("stopped_hook_changed", repair_launches=1)
        self.assertEqual(self.critic_calls(), 0)
        reasons = " ".join(str(row) for row in self.sql("SELECT * FROM loop_breakers WHERE tripped = 1"))
        self.assertIn(f"worktree_hook_changed:{self.repair_id}:hooks/project_guard.sh", reasons)

    def test_nobody_is_asked_without_a_real_failure_an_owner_or_a_round(self):
        for options, status in (({"check": "exit 127"}, "could_not_check"), ({"owner": ""}, "failed_goal_check"),
                                ({"rounds": 0}, "failed_goal_check")):
            with self.subTest(options=options):
                self.goal_file(**options)
                self.assert_failed(status)
                self.assertEqual(self.sql("SELECT COUNT(*) FROM loop_questions"), [(0,)])
                self.assertEqual(self.ledger(), [])

    def test_an_unanswered_or_undelivered_question_fails_the_goal(self):
        self.goal_file(extra="question_timeout_sec = 1\n")
        with patch.dict(os.environ, {"OCX_DISABLE_PLANNER_NOTIFY": "0"}):
            self.assertIn("is expired without a repair", self.assert_failed()["stop_reason"])
        with patch.dict(os.environ, {"OCX_DISABLE_PLANNER_NOTIFY": "1"}):
            self.assertIn("not delivered: planner_notify_disabled", self.assert_failed()["stop_reason"])
        self.assertEqual(self.sql("SELECT status FROM loop_questions ORDER BY rowid"), [("expired",), ("cancelled",)])
        self.assertEqual(self.ledger(), [])

    def test_goal_stop_while_waiting_cancels_the_question(self):
        def deliver(conn, question_id, **options):
            self.assertEqual(self.cli("goal", "stop", "e2e", "--reason", "operator")[0], 0)
            return True, {}

        with patch("ocx.loop_engine.deliver_question_to_planner", deliver):
            self.assert_failed("stopped_goal")
        self.assertEqual(self.sql("SELECT kind, status FROM loop_questions"), [("goal_repair", "cancelled")])

    def test_the_ledger_is_added_to_an_older_database_once(self):
        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            scope = {"project": "repo", "repo_root": self.repo, "goal_id": "e2e", "wave_branch": "wave/e2e"}
            self.assertEqual(list_goal_repairs(conn, **scope), [])
            for _ in range(2):
                ensure_loop_goal_repairs_table(conn)
            self.assertEqual(list_goal_repairs(conn, **scope), [])
            with self.assertRaisesRegex(ValueError, "invalid goal repair status"):
                _set_goal_repair_status(conn, ("repo", str(self.repo), "e2e", "wave/e2e"), "r", "done", "now")
            self.assertFalse(conn.in_transaction)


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


class HarnessUsageCostTests(unittest.TestCase):
    def test_declared_status_is_preserved(self):
        self.assertEqual(harness_usage_cost('{"total_cost_usd": 0, "cost_status": "unknown"}', model="gpt-5-codex"),
                         (0.0, "unknown"))
        self.assertEqual(harness_usage_cost('{"cost_usd": 0.0, "cost_status": "zero_fixture"}', model=None),
                         (0.0, "zero_fixture"))
        self.assertEqual(harness_usage_cost('{"total_cost_usd": 0.5}', model=None), (0.5, "reported"))

    def test_null_absent_and_empty_usage_are_unknown_on_priced_models(self):
        for model in ("gpt-5-codex", "claude-sonnet-5-5"):
            for stdout in ('{"total_cost_usd": null}', "plain text", "",
                           '{"type": "turn.completed", "usage": {}}',
                           '{"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0}}',
                           '{"usage": {"input_tokens": 0}}', '{"cost_status": "unknown"}'):
                with self.subTest(model=model, stdout=stdout):
                    self.assertEqual(harness_usage_cost(stdout, model=model), (None, "unknown"))

    def test_positive_usage_is_estimated_only_for_priced_models(self):
        usage = '{"type": "turn.completed", "usage": {"input_tokens": 1000000, "output_tokens": 0}}'
        cost, status = harness_usage_cost(usage, model="gpt-5-codex")
        self.assertEqual(status, "estimated")
        self.assertAlmostEqual(cost, 2.0)
        self.assertEqual(harness_usage_cost(usage, model="fixture-model"), (None, "unknown"))

    def test_model_usage_costs_are_summed_not_first_only(self):
        doc = {"result": "ok", "modelUsage": {"m-a": {"costUSD": 0.10}, "m-b": {"costUSD": 0.70}}}
        cost, status = harness_usage_cost(json.dumps(doc), model="claude-sonnet-5-5")
        self.assertEqual(status, "reported")
        self.assertAlmostEqual(cost, 0.80)

    def test_aggregate_total_wins_over_model_usage(self):
        doc = {"total_cost_usd": 1.25, "modelUsage": {"m-a": {"costUSD": 0.10}, "m-b": {"costUSD": 0.70}}}
        self.assertEqual(harness_usage_cost(json.dumps(doc), model=None), (1.25, "reported"))

    def test_model_usage_with_invalid_or_missing_entry_cannot_establish_a_total(self):
        invalid = {"modelUsage": {"m-a": {"costUSD": 0.10}, "m-b": {"costUSD": -0.5}}}
        cost, status = harness_usage_cost(json.dumps(invalid), model=None)
        self.assertIsNotNone(classify_operation_cost({"cost_usd": cost, "cost_status": status})[2])
        missing = {"modelUsage": {"m-a": {"costUSD": 0.10}, "m-b": {"inputTokens": 5}}}
        self.assertEqual(harness_usage_cost(json.dumps(missing), model=None), (None, "unknown"))

    def test_invalid_figures_pass_through_for_rejection(self):
        cost, status = harness_usage_cost('{"total_cost_usd": -2}', model="gpt-5-codex")
        self.assertEqual((cost, status), (-2.0, "reported"))
        self.assertIsNotNone(classify_operation_cost({"cost_usd": cost, "cost_status": status})[2])
        nan_cost, _ = harness_usage_cost('{"total_cost_usd": NaN}', model="gpt-5-codex")
        self.assertIsNotNone(classify_operation_cost({"cost_usd": nan_cost})[2])


class AccountingBoundaryStopTests(unittest.TestCase):
    """Cost stops fire where the cost is accounted, before any park can end the run."""

    def _final_round_failure(self, worker_result):
        counter = Counter(worker_result=worker_result)
        report = counter.run(_envelope(tier=1, max_fix_rounds=1), critic=False)
        self.assertEqual(counter.worker_calls, 1)
        self.assertEqual(counter.merge_calls, 0)
        self.assertNotIn("t1", report["parked_tasks"])
        self.assertIsNotNone(report["stop_reason"])
        return report

    def test_final_round_failure_with_negative_cost_records_invalid_cost(self):
        report = self._final_round_failure({"exit_code": 1, "stderr": "crash", "cost_usd": -1.0})
        self.assertEqual(report["status"], "stopped_invalid_cost")

    def test_final_round_failure_with_unknown_cost_records_unknown_cost(self):
        report = self._final_round_failure({"exit_code": 1, "stderr": "crash"})
        self.assertEqual(report["status"], "stopped_unknown_cost")

    def test_final_round_failure_over_cap_records_spend_cap(self):
        report = self._final_round_failure({"exit_code": 1, "stderr": "crash", "cost_usd": 5.0})
        self.assertEqual(report["status"], "stopped_spend_cap")

    def test_critic_ask_with_missing_cost_records_unknown_cost(self):
        counter = Counter(critic_result={
            "verdict": "changes_requested", "ask_findings": [{"title": "Which store?"}],
        })
        report = counter.run(_envelope())
        self.assertEqual(report["status"], "stopped_unknown_cost")
        self.assertNotIn("t1", report["parked_tasks"])
        self.assertEqual(counter.merge_calls, 0)

    def test_critic_ask_with_known_cost_still_parks(self):
        counter = Counter(critic_result={
            "verdict": "changes_requested", "ask_findings": [{"title": "Which store?"}], "cost_usd": 0.01,
        })
        report = counter.run(_envelope())
        self.assertEqual(report["parked_tasks"]["t1"], "critic_ask_human")
        self.assertEqual(report["status"], "completed_all_parked")


class StopPrecedenceAndPersistenceTests(unittest.TestCase):
    def test_manual_stop_during_unmetered_worker_keeps_stopped_manual(self):
        from ocx.loop_engine import list_loop_runs, stop_loop_run

        counter = Counter()
        holder = {}

        def worker(task, round_num, feedback):
            counter.worker_calls += 1
            stop_loop_run(holder["conn"], list_loop_runs(holder["conn"])[0]["run_id"], "operator_requested")
            return {"exit_code": 0, "tree_hash": "t1"}  # no cost reported

        def runner(conn, envelope, **kwargs):
            holder["conn"] = conn
            kwargs["worker_fn"] = worker
            return run_unattended_loop(conn, envelope, **kwargs)

        self._assert_manual_stop_wins_via(counter, runner)
        self.assertEqual((counter.worker_calls, counter.critic_calls), (1, 0))

    def _assert_manual_stop_wins_via(self, counter, runner):
        with contextlib.closing(_db()) as conn:
            report = runner(conn, _envelope(), worker_fn=counter.worker, verify_fn=counter.verify,
                            critic_fn=counter.critic, merge_fn=counter.merge)
            row = conn.execute(
                "SELECT status, cost_status, unknown_cost_operations_json FROM loop_runs WHERE run_id = ?",
                (report["run_id"],),
            ).fetchone()
        self.assertEqual((report["status"], report["cost_status"]), ("stopped_manual", "unknown"))
        self.assertEqual((row[0], row[1]), ("stopped_manual", "unknown"))
        self.assertTrue(json.loads(row[2]))
        self.assertEqual(counter.merge_calls, 0)

    def test_manual_stop_during_unmetered_critic_keeps_stopped_manual(self):
        from ocx.loop_engine import list_loop_runs, stop_loop_run

        counter = Counter()
        holder = {}

        def critic(task, round_num):
            counter.critic_calls += 1
            stop_loop_run(holder["conn"], list_loop_runs(holder["conn"])[0]["run_id"], "operator_requested")
            return {"verdict": "approve"}  # no cost reported

        def runner(conn, envelope, **kwargs):
            holder["conn"] = conn
            kwargs["critic_fn"] = critic
            return run_unattended_loop(conn, envelope, **kwargs)

        self._assert_manual_stop_wins_via(counter, runner)

    def test_cost_state_columns_are_migrated_and_persisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.executescript(SQLITE_DDL)  # the shipped schema has no cost columns
                before = {r[1] for r in conn.execute("PRAGMA table_info(loop_runs)")}
                self.assertNotIn("cost_status", before)
                counter = Counter(worker_result={"exit_code": 0})
                report = run_unattended_loop(
                    conn, _envelope(tier=1, spend=0.0, max_session_pct=80.0), worker_fn=counter.worker,
                    verify_fn=counter.verify, merge_fn=counter.merge,
                    quota_check_fn=lambda executor: (True, "ok", None),
                )
                after = {r[1] for r in conn.execute("PRAGMA table_info(loop_runs)")}
            self.assertIn("cost_status", after)
            self.assertIn("unknown_cost_operations_json", after)
            self.assertEqual(report["status"], "completed")
            state = Path(tmp) / "state.json"
            code, out, err = run_cli(["loop", "status", report["run_id"], "--json", "--db", str(db_path),
                                      "--state-out", str(state)])
            self.assertEqual(code, 0, err + out)
            stored = json.loads(out)
            self.assertEqual(stored["cost_status"], "unknown")
            self.assertEqual(stored["unknown_cost_operations"], ["worker:t1:round_1"])
            self.assertEqual(stored["spent_usd"], 0.0)
            code, text, err = run_cli(["loop", "status", report["run_id"], "--db", str(db_path),
                                       "--state-out", str(state)])
            self.assertEqual(code, 0, err + text)
            self.assertIn("cost_status=unknown", text)
            self.assertIn("unknown cost: worker:t1:round_1", text)
            code, listing, err = run_cli(["loop", "status", "--db", str(db_path), "--state-out", str(state)])
            self.assertIn("(cost_status=unknown)", listing)
            code, listing_json, err = run_cli(["loop", "status", "--json", "--db", str(db_path),
                                               "--state-out", str(state)])
            self.assertEqual(json.loads(listing_json)["runs"][0]["cost_status"], "unknown")


class TwoConnectionSqliteTests(unittest.TestCase):
    """Cost-state persistence stays correct when a second connection shares the database."""

    def test_concurrent_migration_never_raises_duplicate_column(self):
        from ocx.loop_engine import _ensure_loop_run_columns

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            with contextlib.closing(sqlite3.connect(db_path)) as setup:
                setup.executescript(SQLITE_DDL)  # the shipped schema: no cost columns yet
            other = sqlite3.connect(db_path)
            self.addCleanup(other.close)
            migrated_by_other = []

            class StaleFirstRead(sqlite3.Connection):
                """Reads the old schema, then lets the other connection migrate before acting."""

                def execute(self, sql, *args):
                    cursor = super().execute(sql, *args)
                    if sql.startswith("PRAGMA table_info") and not migrated_by_other:
                        rows = cursor.fetchall()
                        _ensure_loop_run_columns(other)  # the race: B migrates between A's read and ALTER
                        migrated_by_other.append(True)
                        return _Rows(rows)
                    return cursor

            class _Rows(list):
                def fetchall(self):
                    return list(self)

            racer = sqlite3.connect(db_path, factory=StaleFirstRead)
            self.addCleanup(racer.close)
            _ensure_loop_run_columns(racer)  # must re-check under the lock, not ALTER again
            self.assertEqual(migrated_by_other, [True])
            for conn in (racer, other):
                columns = [row[1] for row in conn.execute("PRAGMA table_info(loop_runs)").fetchall()]
                self.assertEqual(columns.count("cost_status"), 1)
                self.assertEqual(columns.count("unknown_cost_operations_json"), 1)

    def test_every_committed_snapshot_pairs_spend_with_its_cost_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "runs.db"
            with contextlib.closing(sqlite3.connect(db_path)) as setup:
                setup.executescript(SQLITE_DDL)
            reader = sqlite3.connect(db_path)
            self.addCleanup(reader.close)
            snapshots = []

            class Observed(sqlite3.Connection):
                """Reads the run from a second connection after every commit."""

                def commit(self):
                    super().commit()
                    row = reader.execute(
                        "SELECT spent_usd, cost_status, unknown_cost_operations_json FROM loop_runs"
                    ).fetchone()
                    if row is not None:
                        snapshots.append((row[0], row[1], json.loads(row[2]) if row[2] else []))

            writer = sqlite3.connect(db_path, factory=Observed)
            self.addCleanup(writer.close)
            results = iter([{"exit_code": 0, "cost_usd": 0.2}, {"exit_code": 0}])  # reported, then unknown
            counter = Counter()
            counter.verify = lambda task: {"passed": False, "error_text": f"e{counter.worker_calls}"}  # type: ignore[method-assign]

            def worker(task, round_num, feedback):
                counter.worker_calls += 1
                return dict(next(results), tree_hash=f"t{round_num}")

            report = run_unattended_loop(
                writer, _envelope(tier=1, spend=10.0), worker_fn=worker, verify_fn=counter.verify,
                merge_fn=counter.merge,
            )
        self.assertEqual(report["status"], "stopped_unknown_cost")
        legal = {
            (0.0, None, ()),
            (0.2, "reported", ()),
            (0.2, "unknown", ("worker:t1:round_2",)),
        }
        self.assertTrue(snapshots)
        for spent, status, ops in snapshots:
            self.assertIn((round(spent, 6), status, tuple(ops)), legal, snapshots)
        self.assertEqual(snapshots[-1], (0.2, "unknown", ["worker:t1:round_2"]))
        self.assertIn((0.2, "reported", []), snapshots)


class RuntimeAndIsolationEngineTests(unittest.TestCase):
    def test_runtime_is_persisted_before_the_first_worker(self):
        for isolation in ("auto", "subprocess"):
            with self.subTest(isolation=isolation), contextlib.closing(_db()) as conn:
                seen = []

                def worker(task, round_num, feedback):
                    row = conn.execute("SELECT envelope_json FROM loop_runs").fetchone()
                    seen.append(json.loads(row[0])["runtime"])
                    return {"exit_code": 0, "tree_hash": "t1", "cost_usd": 0.0}

                run_unattended_loop(conn, _envelope(tier=1, isolation=isolation), worker_fn=worker,
                                    verify_fn=lambda t: {"passed": True}, merge_fn=lambda t, b: (True, "ok"))
                self.assertEqual(seen, ["subprocess"])

    def test_blank_isolation_in_toml_is_rejected_not_defaulted(self):
        with tempfile.TemporaryDirectory() as tmp:
            goal = Path(tmp) / "goal.toml"
            body = ('goal_id = "g"\nwave_branch = "wave/g"\nspend_cap_usd = 1\n{extra}\n[[tasks]]\n'
                    'task_id = "t1"\ngoal = "x"\nallowed_paths = ["a.py"]\nacceptance_cmd = "true"\ntier = 1\n')
            for extra, expected in (("", "auto"), ('isolation = ""', ""), ('isolation = "   "', "   ")):
                with self.subTest(extra=extra):
                    goal.write_text(body.format(extra=extra), encoding="utf-8")
                    envelope = load_goal_envelope_toml(goal, base_sha="abc", hook_set_hash="h")
                    self.assertEqual(envelope.isolation, expected)
                    if expected == "auto":
                        validate_goal_envelope(envelope)
                    else:
                        with self.assertRaisesRegex(EnvelopeValidationError, "subprocess isolation only"):
                            validate_goal_envelope(envelope)


class HookStartupEngineTests(unittest.TestCase):
    def test_existing_unreadable_default_hook_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".claude" / "settings.json").mkdir(parents=True)
            with self.assertRaisesRegex(EnvelopeValidationError, "IsADirectoryError"):
                resolve_loop_hook_paths(tmp)

    def test_absent_default_hooks_are_allowed(self):
        from ocx.loop_engine import DEFAULT_PROJECT_HOOK_FILES

        with tempfile.TemporaryDirectory() as tmp:
            resolved = resolve_loop_hook_paths(tmp)
            for rel in (".claude/settings.json", ".codex/hooks.json"):
                self.assertIn(os.path.normpath(os.path.abspath(Path(tmp) / rel)), resolved)
            for rel in DEFAULT_PROJECT_HOOK_FILES:
                self.assertFalse((Path(tmp) / rel).exists())
                self.assertIn(os.path.normpath(os.path.abspath(Path(tmp) / rel)), resolved)

    def test_worktree_drift_detects_edit_creation_and_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".claude").mkdir()
            (root / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
            import hashlib

            baseline = ((".claude/settings.json", hashlib.sha256(b"{}").hexdigest()), (".codex/hooks.json", "<missing>"))
            self.assertEqual(worktree_hook_drift(root, baseline), [])
            (root / ".claude" / "settings.json").write_text('{"x": 1}', encoding="utf-8")
            self.assertEqual(worktree_hook_drift(root, baseline), [".claude/settings.json"])
            (root / ".claude" / "settings.json").unlink()
            (root / ".codex").mkdir()
            (root / ".codex" / "hooks.json").write_text("{}", encoding="utf-8")
            self.assertEqual(worktree_hook_drift(root, baseline), [".claude/settings.json", ".codex/hooks.json"])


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
            with patch("ocx.loop_engine.open", side_effect=PermissionError("denied"), create=True):
                self.assertNotEqual(compute_hook_set_hash([hook]), before)
            with patch("ocx.loop_engine.os.stat", side_effect=PermissionError("denied")):
                self.assertNotEqual(compute_hook_set_hash([hook]), before)
            hook.unlink()
            missing = compute_hook_set_hash([hook])
            hook.mkdir()  # a directory at the hook path is never the missing marker or a digest
            self.assertNotIn(compute_hook_set_hash([hook]), (before, missing))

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
