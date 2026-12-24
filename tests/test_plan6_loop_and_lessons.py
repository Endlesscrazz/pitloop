"""Hermetic unit and fake-agent integration tests for Plan 6 loop engine and lessons."""

from __future__ import annotations

import contextlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from ocx.critic import is_ask_review, next_effective_round, next_governed_round
from ocx.failover_cooldown import record_quota_cooldown
from ocx.lessons import (
    LESSON_KINDS,
    LESSON_TIERS,
    approve_lesson,
    dismiss_lesson,
    match_lessons,
    mine_repeated_blockers,
    prune_stale_lessons,
    record_lesson_catch,
    suggest_lesson_kind,
)
from ocx.loop_engine import (
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    DEFAULT_MAX_FIX_ROUNDS,
    DEFAULT_WALL_CLOCK_SEC,
    FORBIDDEN_WAVE_BRANCHES,
    NEVER_AUTONOMOUS_ACTIONS,
    SLEEP_GAP_THRESHOLD_SEC,
    CircuitBreakerTracker,
    EnvelopeValidationError,
    GoalEnvelope,
    LoopTaskSpec,
    acquire_wave_lease,
    check_goal_executor_policy,
    check_goal_reviewer_policy,
    classify_failure,
    combine_goal_policies,
    compute_hook_set_hash,
    compute_task_spec_sha256,
    create_loop_run,
    get_loop_run,
    is_autonomous_action_allowed,
    list_loop_runs,
    load_goal_envelope_toml,
    normalize_error_signature,
    process_started_at,
    run_unattended_loop,
    stop_loop_run,
    validate_goal_envelope,
)
from ocx.goal_verifier import CapabilityProbeResult, GoalCheckSpec, GoalVerificationReport
from ocx.loop_questions import (
    answer_question, cancel_pending_questions, create_question, deliver_question_to_planner, list_questions,
)
from ocx.schema import SQLITE_DDL, OcxConfig


def _make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(SQLITE_DDL)
    return conn


def _make_task(
    task_id: str = "t1",
    *,
    goal: str = "Implement module behavior cleanly",
    allowed_paths: tuple[str, ...] = ("src/mod_a.py",),
    acceptance_cmd: str = "python3 -m unittest",
    depends_on: tuple[str, ...] = (),
    tier: int = 2,
) -> LoopTaskSpec:
    return LoopTaskSpec(
        task_id=task_id,
        goal=goal,
        allowed_paths=allowed_paths,
        acceptance_cmd=acceptance_cmd,
        depends_on=depends_on,
        tier=tier,
    )


def _approve_critic(task: LoopTaskSpec, round_num: int) -> dict:
    """A Tier 2 loop always has a critic; this one approves at a known $0 cost."""
    return {"verdict": "approve", "blockers": [], "ask_findings": [], "summary": "ok", "cost_usd": 0.0}


def _make_envelope(
    tasks: tuple[LoopTaskSpec, ...] | None = None,
    *,
    goal_id: str = "demo-goal",
    wave_branch: str = "wave/demo-goal",
    base_sha: str = "abc1234",
    spend_cap_usd: float = 10.0,
    wall_clock_sec: float = DEFAULT_WALL_CLOCK_SEC,
    max_fix_rounds: int = DEFAULT_MAX_FIX_ROUNDS,
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES,
    hook_set_hash: str = "hookhash-v1",
) -> GoalEnvelope:
    return GoalEnvelope(
        goal_id=goal_id,
        title="Demo Unattended Wave",
        project="demo-repo",
        repo_root="/tmp/demo-repo",
        wave_branch=wave_branch,
        base_sha=base_sha,
        spend_cap_usd=spend_cap_usd,
        wall_clock_sec=wall_clock_sec,
        max_fix_rounds=max_fix_rounds,
        max_consecutive_failures=max_consecutive_failures,
        hook_set_hash=hook_set_hash,
        tasks=tasks if tasks is not None else (_make_task(),),
    )


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


class GoalFileContractTests(unittest.TestCase):
    """Strict single-read parsing, and the one executor/model/reviewer rule."""

    TASK = (
        '[[tasks]]\ntask_id = "t1"\ngoal = "g"\nallowed_paths = ["a.py"]\nacceptance_cmd = "true"\n'
    )

    def load(self, text: str, **options) -> GoalEnvelope:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "goal.toml"
            path.write_text(text, encoding="utf-8")
            return load_goal_envelope_toml(path, base_sha="abc", hook_set_hash="h", **options)

    def test_unknown_keys_are_rejected_at_root_and_in_every_section(self) -> None:
        base = "spend_cap_usd = 1\n"
        for label, extra in (
            ("executor", '[executor]\nallowed = ["x"]\n'),
            ("check", '[[check]]\ncmd = "true"\n'),
            ("[goal]", '[goal]\ntitel = "x"\n'),
            ("[limits]", "[limits]\nspend_cap = 1\n"),
            ("[reviewers]", '[reviewers]\nallow = ["x"]\n'),
            ("[executors]", '[executors]\nallowed_model = ["x"]\n'),
            ("[result]", '[result]\nsummry = "x"\n'),
            ("[[checks]]", '[[checks]]\ncommnd = "true"\n'),
        ):
            with self.subTest(label=label), self.assertRaisesRegex(EnvelopeValidationError, "unknown or invalid"):
                self.load(base + extra + self.TASK)
        with self.assertRaisesRegex(EnvelopeValidationError, "unknown or invalid"):
            self.load(base + self.TASK + 'acceptence = "true"\n')

    def test_legacy_aliases_and_shipped_goal_files_validate(self) -> None:
        envelope = self.load(
            '[goal]\nid = "g"\nrepo = "."\n[limits]\nspend_cap_usd = 1\nisolation = "auto"\n'
            '[[tasks]]\nid = "t1"\ngoal = "g"\nallow = ["a.py"]\nacceptance = "true"\n'
            'fast_acceptance = "true"\nmodel = "m"\n'
        )
        validate_goal_envelope(envelope)
        self.assertIsNone(envelope.executor_policy)
        self.assertEqual(envelope.deferred_fields, ())
        shipped = sorted((Path(__file__).resolve().parents[1] / "docs" / "plans").glob("goal-to-result*.toml"))
        self.assertIn("goal-to-result-phase1.toml", [p.name for p in shipped])
        for path in shipped:
            with self.subTest(path=path.name):
                loaded = load_goal_envelope_toml(path, base_sha="abc", hook_set_hash="h")
                validate_goal_envelope(loaded)
                self.assertEqual(loaded.spec_sha256, hashlib.sha256(path.read_bytes()).hexdigest())
                self.assertEqual(loaded.deferred_fields, ())

    def test_goal_file_is_read_exactly_once(self) -> None:
        real = Path.read_bytes
        with patch.object(Path, "read_bytes", autospec=True, side_effect=real) as reads, \
                patch.object(Path, "read_text", autospec=True, side_effect=AssertionError("second read")):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "goal.toml"
                with open(path, "w", encoding="utf-8") as stream:
                    stream.write("spend_cap_usd = 1\n" + self.TASK)
                load_goal_envelope_toml(path, base_sha="abc", hook_set_hash="h")
        self.assertEqual(reads.call_count, 1)

    def test_absent_policy_is_unconstrained_and_empty_or_malformed_refuses(self) -> None:
        self.assertIsNone(check_goal_executor_policy(None, "codex", "auto", model_sent=False))
        self.assertIsNone(check_goal_executor_policy({"executors": ["codex"]}, "codex", None))
        for policy in (
            {"executors": []}, {"models": []}, {}, [], ["codex"], "", "not json", "[]", "{}", "null-ish",
            {"executors": "codex"}, {"executors": [""]}, {"allowed": ["codex"]},
        ):
            with self.subTest(policy=policy):
                self.assertIsNotNone(check_goal_executor_policy(policy, "codex", "gpt-5"))
        self.assertIsNotNone(check_goal_reviewer_policy({"reviewers": []}, "claude", "opus"))
        self.assertIsNone(check_goal_reviewer_policy(None, "claude", "opus"))
        declared = self.load('spend_cap_usd = 1\n[executors]\nallowed = []\n[reviewers]\n' + self.TASK)
        self.assertEqual(declared.executor_policy, {"executors": []})
        self.assertIsNone(declared.reviewer_policy)

    def test_restricted_models_refuse_an_unprovable_model(self) -> None:
        policy = json.dumps({"models": ["gpt-5"]})
        self.assertIsNone(check_goal_executor_policy(policy, "codex", "gpt-5"))
        for model, sent in (("auto", True), ("", True), (None, True), ("unknown", True), ("gpt-5", False),
                            ("gpt-4", True)):
            with self.subTest(model=model, sent=sent):
                self.assertIsNotNone(check_goal_executor_policy(policy, "codex", model, model_sent=sent))
        self.assertIsNotNone(check_goal_executor_policy({"require_explicit_model": True}, "codex", "auto"))
        self.assertIsNone(check_goal_executor_policy({"require_explicit_model": True}, "codex", "gpt-5"))


    def test_goal_gate_fields_are_parsed(self) -> None:
        base = "spend_cap_usd = 1\n"
        plain = self.load(base + self.TASK)
        self.assertEqual((plain.checks, plain.result_summary, plain.max_goal_repair_rounds), ((), "", 0))
        self.assertFalse(plain.has_goal_gate)
        envelope = self.load(base + '[[checks]]\nid = "c"\ncmd = "true"\nrequires = ["db"]\n' + self.TASK)
        self.assertEqual(envelope.checks, (GoalCheckSpec("c", "true", capabilities=("db",)),))
        self.assertTrue(envelope.has_goal_gate)
        validate_goal_envelope(envelope)
        json.dumps(envelope.to_dict())
        for text in ('[goal]\nresult_summary = "works"\nresult = "other"\n', '[goal]\nresult = "works"\n',
                     'result = "works"\n', '[result]\nsummary = "works"\n', '[result]\ndescription = "works"\n',
                     '[goal]\nresult = {summary = "works"}\n'):
            with self.subTest(text=text):
                envelope = self.load(base + text + self.TASK)
                self.assertEqual((envelope.result_summary, envelope.deferred_fields), ("works", ()))
        for text in ("max_goal_repair_rounds = 2\n", "[goal]\nmax_goal_repair_rounds = 2\n",
                     "[limits]\nmax_goal_repair_rounds = 2\n"):
            with self.subTest(text=text):
                self.assertEqual(self.load(base + text + self.TASK).max_goal_repair_rounds, 2)

    def test_malformed_goal_gate_fields_are_refused(self) -> None:
        for text in ("max_goal_repair_rounds = -1\n", "max_goal_repair_rounds = true\n",
                     "max_goal_repair_rounds = 1.0\n", 'max_goal_repair_rounds = "1"\n', "result = 5\n",
                     'result = " "\n', '[result]\nsummary = ""\n', '[goal]\nresult = {text = "works"}\n',
                     '[[checks]]\nid = "c"\n', '[[checks]]\ncmd = "true"\ntimeout_sec = 0\n',
                     '[[checks]]\nid = "c"\ncmd = "a"\n[[checks]]\nid = "c"\ncmd = "b"\n'):
            with self.subTest(text=text), self.assertRaises(EnvelopeValidationError):
                self.load("spend_cap_usd = 1\n" + text + self.TASK)
        spec = GoalCheckSpec("c", "true")
        for changes in ({"checks": ({"id": "c", "cmd": "true"},)}, {"checks": (spec, spec)}, {"checks": "c"},
                        {"checks": (replace(spec, command=" "),)}, {"checks": (replace(spec, timeout_sec=0),)},
                        {"result_summary": None}, {"max_goal_repair_rounds": True}):
            with self.subTest(changes=changes), self.assertRaises(EnvelopeValidationError):
                validate_goal_envelope(replace(_make_envelope(), **changes))

    def test_combined_policy_allows_only_what_every_policy_allows(self) -> None:
        self.assertIsNone(combine_goal_policies([None, None], "reviewers"))
        self.assertEqual(
            combine_goal_policies(
                [{"reviewers": ["claude", "codex"]}, '{"reviewers": ["codex", "agy"], "models": ["m"]}'], "reviewers"),
            {"reviewers": ["codex"], "models": ["m"]},
        )
        self.assertEqual(combine_goal_policies(
            [{"models": ["m"], "require_explicit_model": True}, {"models": ["m"]}], "executors"),
            {"models": ["m"], "require_explicit_model": True})
        for policies in ([{"reviewers": ["claude"]}, {"reviewers": ["codex"]}], [None, "not json"],
                         [{"reviewers": ["claude"]}, "[]"], [{"reviewers": ["claude"]}, {"reviewers": [""]}],
                         [{"reviewers": ["claude"]}, {"models": "opus"}]):
            with self.subTest(policies=policies):
                combined = combine_goal_policies(policies, "reviewers")
                self.assertIsNotNone(check_goal_reviewer_policy(combined, "claude", "opus"))


class GoalGateEngineTests(unittest.TestCase):
    """The probe before the first worker and the 3-state verdict after the last merge."""

    READY = CapabilityProbeResult("ready")

    def setUp(self) -> None:
        self.conn = _make_db()
        self.addCleanup(self.conn.close)
        self.launched: list[str] = []
        self.verified: list[str] = []

    def run_loop(self, verdict=None, *, probe=READY, gate=True, spend=10.0, **options) -> dict:
        def worker(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            self.launched.append(task.task_id)
            return {"exit_code": 0, "tree_hash": f"t{len(self.launched)}", "cost_usd": 0.0}

        def verify_goal(run_id: str):
            self.verified.append(run_id)
            if isinstance(verdict, Exception):
                raise verdict
            return verdict

        def probe_fn():
            if isinstance(probe, Exception):
                raise probe
            return probe

        envelope = options.pop("envelope", None) or _make_envelope(spend_cap_usd=spend)
        if gate:
            envelope = replace(envelope, result_summary="it works")
        return run_unattended_loop(self.conn, envelope, **{
            "worker_fn": worker, "verify_fn": lambda task: {"passed": True}, "critic_fn": _approve_critic,
            "merge_fn": lambda task, branch: (True, "merged"), "capability_probe_fn": probe_fn,
            "goal_verify_fn": verify_goal, **options,
        })

    @staticmethod
    def report(outcome: str = "pass", **changes) -> GoalVerificationReport:
        return GoalVerificationReport(**{"outcome": outcome, "summary": "why", "verifier_calls": 1,
                                         "cost_usd": 0.5, **changes})

    def test_a_gated_goal_without_a_verifier_never_starts(self) -> None:
        with self.assertRaisesRegex(EnvelopeValidationError, "goal_verify_fn is required"):
            self.run_loop(goal_verify_fn=None)
        self.assertEqual((self.launched, list_loop_runs(self.conn)), ([], []))

    def test_a_goal_without_checks_and_result_has_no_gate(self) -> None:
        result = self.run_loop(probe=AssertionError("probe ran"), gate=False)
        self.assertEqual((result["status"], self.verified), ("completed", []))
        self.assertIsNone(result["capability_probe"])
        self.assertIsNone(result["goal_verification"])

    def test_every_unproven_probe_stops_before_the_first_worker(self) -> None:
        blocked = CapabilityProbeResult("could_not_check", ("browser",), ("no browser was found",))
        for probe in (blocked, blocked.to_dict(), RuntimeError("boom"), None, {}, {"status": "ready", "ok": False}):
            with self.subTest(probe=probe):
                result = self.run_loop(self.report(), probe=probe)
                row = get_loop_run(self.conn, result["run_id"])
                self.assertEqual((result["status"], row["status"]), ("could_not_check", "could_not_check"))
                self.assertTrue(row["ended_at"])
                self.assertTrue(row["stop_reason"].startswith("capability_probe: "))
                self.assertIsNone(result["goal_verification"])
                self.assertEqual((self.launched, self.verified), ([], []))
                if probe is blocked:
                    self.assertIn("missing: browser; no browser was found", row["stop_reason"])

    def test_without_a_probe_callback_the_loop_probes_the_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            envelope = replace(_make_envelope(), repo_root=tmp)  # its task runs on "auto": no known vendor
            result = self.run_loop(self.report(), envelope=envelope, capability_probe_fn=None)
        self.assertEqual((result["status"], self.launched), ("could_not_check", []))
        self.assertEqual(result["capability_probe"]["missing_capabilities"], ("independent_verifier",))

    def test_the_verdict_decides_the_run_and_doubt_is_never_a_pass_or_a_fail(self) -> None:
        for verdict, status in (
            (self.report("pass"), "completed"), (self.report("fail").to_dict(), "failed_goal_check"),
            (self.report("could_not_check"), "could_not_check"), (RuntimeError("boom"), "could_not_check"),
            ({"outcome": "PASS"}, "could_not_check"), ({}, "could_not_check"), (None, "could_not_check"),
            (True, "could_not_check"),
        ):
            with self.subTest(verdict=verdict):
                result = self.run_loop(verdict)
                self.assertEqual(result["status"], status)
                self.assertEqual(get_loop_run(self.conn, result["run_id"])["status"], status)
                self.assertEqual(self.verified[-1], result["run_id"])
                self.assertEqual(result["merged_tasks"], ["t1"])
                self.assertEqual(result["stop_reason"] is None, status == "completed")

    def test_the_verifier_cost_is_accounted_honestly(self) -> None:
        for changes, spent, cost_status, unknown in (
            ({}, 0.5, "reported", []), ({"cost_usd": None}, 0.0, "unknown", ["goal_verify"]),
            ({"cost_usd": None, "verifier_calls": 0}, 0.0, "reported", []),
        ):
            with self.subTest(changes=changes):
                result = self.run_loop(self.report(**changes))
                self.assertEqual((result["status"], result["spent_usd"]), ("completed", spent))
                self.assertEqual((result["cost_status"], result["unknown_cost_operations"]), (cost_status, unknown))
        self.assertEqual(self.run_loop(RuntimeError("boom"))["cost_status"], "unknown")
        for bad in (-1.0, math.nan, math.inf, "1"):
            with self.subTest(bad=bad):
                result = self.run_loop(self.report(cost_usd=bad))
                self.assertEqual((result["status"], result["cost_status"]), ("could_not_check", "unknown"))
                self.assertIn("invalid_cost", result["stop_reason"])

    def test_a_guard_that_trips_after_the_last_merge_runs_no_verifier(self) -> None:
        def merge_then_stop(task: LoopTaskSpec, branch: str) -> tuple[bool, str]:
            stop_loop_run(self.conn, list_loop_runs(self.conn)[0]["run_id"], "operator")
            return True, "merged"

        merged: list[str] = []
        self.assertEqual(self.run_loop(self.report(), merge_fn=merge_then_stop)["status"], "stopped_manual")
        result = self.run_loop(
            self.report(), merge_fn=lambda task, branch: (merged.append(branch) is None, "merged"),
            hook_hash_fn=lambda: "changed" if merged else "hookhash-v1",
        )
        self.assertEqual((result["status"], result["merged_tasks"]), ("stopped_hook_changed", ["t1"]))
        self.assertEqual(self.verified, [])

    def test_an_unmerged_task_never_reaches_the_gate(self) -> None:
        result = self.run_loop(self.report(), merge_fn=lambda task, branch: (False, "conflict"))
        self.assertEqual((result["status"], self.verified), ("completed_all_parked", []))

    def test_a_verifier_without_parameters_is_called_too(self) -> None:
        self.assertEqual(self.run_loop(goal_verify_fn=lambda: self.report())["status"], "completed")


class PolicyEngineTests(unittest.TestCase):
    """Every spawn point in run_unattended_loop checks the executor before it launches."""

    def run_loop(self, envelope: GoalEnvelope, *, refused: tuple[str, ...], **options):
        conn = _make_db()
        self.addCleanup(conn.close)
        launched: list[str] = []
        exits = options.pop("exits", {})

        def worker(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            launched.append(task.executor)
            return {"exit_code": 0, "tree_hash": "t", "cost_usd": 0.0, **exits.get(task.executor, {})}

        with tempfile.TemporaryDirectory() as tmp:
            result = run_unattended_loop(
                conn, replace(envelope, repo_root=tmp),
                worker_fn=options.pop("worker_fn", worker), verify_fn=lambda task: {"passed": True},
                critic_fn=options.pop("critic_fn", _approve_critic),
                merge_fn=lambda task, branch: (False, "not merged here"),
                policy_check_fn=lambda task, reason: "refused" if task.executor in refused else None,
                **options,
            )
        kinds = {row["breaker_kind"] for row in result["breakers"] if row["tripped"]}
        self.assertNotIn("fix_rounds", kinds)
        return result, launched, kinds

    def envelope(self, executor: str = "codex", chain: tuple[str, ...] = ("claude",)) -> GoalEnvelope:
        task = replace(_make_task(tier=2), executor=executor)
        return replace(_make_envelope((task,)), failover_executors=chain)

    def assert_policy_park(self, result: dict, kinds: set) -> None:
        self.assertTrue(result["parked_tasks"]["t1"].startswith("executor_policy_violation:"), result)
        self.assertIn("executor_policy_violation", kinds)

    def test_disallowed_first_executor_never_launches(self) -> None:
        result, launched, kinds = self.run_loop(self.envelope(), refused=("codex",))
        self.assertEqual(launched, [])
        self.assert_policy_park(result, kinds)

    def test_envelope_policy_applies_without_a_callback(self) -> None:
        conn = _make_db()
        self.addCleanup(conn.close)
        launched: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            result = run_unattended_loop(
                conn, replace(self.envelope(), repo_root=tmp, executor_policy={"executors": ["claude"]}),
                worker_fn=lambda *a: launched.append("x"), verify_fn=lambda task: {"passed": True},
                critic_fn=_approve_critic, merge_fn=lambda task, branch: (False, "no"),
            )
        self.assertEqual(launched, [])
        self.assertTrue(result["parked_tasks"]["t1"].startswith("executor_policy_violation:"))

    def test_reactive_quota_failover_refuses_a_disallowed_replacement(self) -> None:
        result, launched, kinds = self.run_loop(
            self.envelope(), refused=("claude",), exits={"codex": {"exit_code": 1, "stderr": "quota exceeded"}},
        )
        self.assertEqual(launched, ["codex"])
        self.assertEqual(result["failovers"], [])
        self.assert_policy_park(result, kinds)

    def test_quota_gate_skips_to_an_allowed_replacement_or_parks(self) -> None:
        gate = lambda executor: (executor != "codex", "session_cap", None)
        result, launched, kinds = self.run_loop(self.envelope(), refused=("claude",), quota_check_fn=gate)
        self.assertEqual(launched, [])
        self.assert_policy_park(result, kinds)
        _, launched, _ = self.run_loop(
            self.envelope(chain=("claude", "gemini")), refused=("claude",), quota_check_fn=gate,
        )
        self.assertEqual(launched[0], "gemini")
        self.assertNotIn("claude", launched)

    def test_cooldown_skip_refuses_a_disallowed_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cooldowns = Path(tmp) / "cooldowns.json"
            record_quota_cooldown("codex", reason="quota_exceeded", ttl_sec=600, path=cooldowns)
            result, launched, kinds = self.run_loop(
                self.envelope(), refused=("claude",), cooldown_path=cooldowns,
            )
        self.assertEqual(launched, [])
        self.assert_policy_park(result, kinds)

    def test_typed_worker_and_critic_refusals_park_without_retry(self) -> None:
        calls: list[int] = []

        def worker(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            calls.append(round_num)
            return {"exit_code": 1, "cost_usd": 0.0, "executor_policy_violation": "model refused"}

        result, _, kinds = self.run_loop(self.envelope(), refused=(), worker_fn=worker)
        self.assertEqual(calls, [1])
        self.assert_policy_park(result, kinds)

        result, launched, kinds = self.run_loop(
            self.envelope(), refused=(),
            critic_fn=lambda task, round_num: {
                "verdict": "error", "cost_usd": 0.0, "executor_policy_violation": "reviewer refused",
            },
        )
        self.assertEqual(launched, ["codex"])
        self.assert_policy_park(result, kinds)


class EnvelopeValidationTests(unittest.TestCase):
    def test_valid_envelope_passes(self) -> None:
        env = _make_envelope(
            tasks=(
                _make_task("t1", allowed_paths=("src/a/",)),
                _make_task("t2", allowed_paths=("src/b/",)),
                _make_task("t3", allowed_paths=("src/a/",), depends_on=("t1",)),
            )
        )
        validate_goal_envelope(env)

    def test_rejects_missing_or_non_positive_spend_cap(self) -> None:
        for bad_spend in (0.0, -5.0, math.nan, math.inf):
            with self.assertRaises(EnvelopeValidationError):
                validate_goal_envelope(_make_envelope(spend_cap_usd=bad_spend))

        with tempfile.TemporaryDirectory() as tmp:
            toml_path = Path(tmp) / "goal.toml"
            toml_path.write_text(
                'goal_id = "no-spend"\n'
                'wave_branch = "wave/no-spend"\n'
                '[[tasks]]\n'
                'task_id = "t1"\n'
                'goal = "Do work"\n'
                'allowed_paths = ["src/a.py"]\n'
                'acceptance_cmd = "pytest"\n',
                encoding="utf-8",
            )
            with self.assertRaises(EnvelopeValidationError):
                load_goal_envelope_toml(toml_path, base_sha="abc", hook_set_hash="h1")

    def test_load_goal_envelope_toml_cli_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            toml_path = Path(tmp) / "goal.toml"
            toml_path.write_text(
                '[goal]\n'
                'goal_id = "overnight"\n'
                'title = "Overnight Refactor"\n'
                'project = "sample"\n'
                'repo_root = "/tmp/sample"\n'
                'wave_branch = "wave/overnight"\n'
                '[limits]\n'
                'spend_cap_usd = 5.0\n'
                'wall_clock_hours = 4.0\n'
                '[[tasks]]\n'
                'id = "t1"\n'
                'goal = "Refactor parser"\n'
                'allow = ["src/parser.py"]\n'
                'acceptance = "python3 -m unittest"\n',
                encoding="utf-8",
            )
            env = load_goal_envelope_toml(
                toml_path,
                spend_cap_usd=12.5,
                wall_clock_hours=6.0,
                base_sha="deadbeef",
                hook_set_hash="hash-123",
            )
            validate_goal_envelope(env)
            self.assertEqual(env.spend_cap_usd, 12.5)
            self.assertEqual(env.wall_clock_sec, 6.0 * 3600.0)
            self.assertEqual(env.wave_branch, "wave/overnight")
            self.assertEqual(len(env.tasks), 1)
            self.assertEqual(env.tasks[0].task_id, "t1")

    def test_rejects_forbidden_wave_branches_and_bad_prefixes(self) -> None:
        for branch in (*FORBIDDEN_WAVE_BRANCHES, "refs/heads/main", "feature/x", "wave/", "wave/a..b", "wave/bad name"):
            with self.assertRaises(EnvelopeValidationError, msg=f"branch={branch!r}"):
                validate_goal_envelope(_make_envelope(wave_branch=branch))

    def test_rejects_cyclic_dag_and_unknown_deps(self) -> None:
        cyclic = _make_envelope(
            tasks=(
                _make_task("a", allowed_paths=("src/a.py",), depends_on=("b",)),
                _make_task("b", allowed_paths=("src/b.py",), depends_on=("a",)),
            )
        )
        with self.assertRaises(EnvelopeValidationError):
            validate_goal_envelope(cyclic)

        unknown = _make_envelope(
            tasks=(_make_task("a", allowed_paths=("src/a.py",), depends_on=("missing",)),)
        )
        with self.assertRaises(EnvelopeValidationError):
            validate_goal_envelope(unknown)

    def test_rejects_overlapping_allowed_paths_on_parallel_tasks(self) -> None:
        overlapping = _make_envelope(
            tasks=(
                _make_task("a", allowed_paths=("src/core/",)),
                _make_task("b", allowed_paths=("src/core/parser.py",)),
            )
        )
        with self.assertRaises(EnvelopeValidationError):
            validate_goal_envelope(overlapping)

        # Serializing via depends_on makes overlapping paths valid.
        serialized = _make_envelope(
            tasks=(
                _make_task("a", allowed_paths=("src/core/",)),
                _make_task("b", allowed_paths=("src/core/parser.py",), depends_on=("a",)),
            )
        )
        validate_goal_envelope(serialized)

    def test_rejects_missing_acceptance_cmd_and_oversized_goal(self) -> None:
        with self.assertRaises(EnvelopeValidationError):
            validate_goal_envelope(_make_envelope(tasks=(_make_task("a", acceptance_cmd="  "),)))

        with self.assertRaises(EnvelopeValidationError):
            validate_goal_envelope(_make_envelope(tasks=(_make_task("a", goal="x" * 601),)))

    def test_never_autonomous_actions_hard_enforced(self) -> None:
        for action in NEVER_AUTONOMOUS_ACTIONS:
            self.assertFalse(is_autonomous_action_allowed(action))
            self.assertFalse(is_autonomous_action_allowed(action.upper()))
        self.assertTrue(is_autonomous_action_allowed("format_code"))
        self.assertTrue(is_autonomous_action_allowed("merge_to_wave_branch"))

    def test_compute_hook_set_hash_deterministic_and_tamper_evident(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h1 = Path(tmp) / "pre-commit"
            h2 = Path(tmp) / "post-edit"
            h1.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            h2.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

            digest_a = compute_hook_set_hash([h1, h2])
            digest_b = compute_hook_set_hash([h2, h1])
            self.assertEqual(digest_a, digest_b)

            h2.write_text("#!/bin/sh\necho tampered\n", encoding="utf-8")
            digest_c = compute_hook_set_hash([h1, h2])
            self.assertNotEqual(digest_a, digest_c)


class FakeAgentSubprocessEndToEndTests(unittest.TestCase):
    def _db(self) -> sqlite3.Connection:
        conn = _make_db()
        self.addCleanup(conn.close)
        return conn

    def test_real_subprocess_fake_agent_dag_merges_only_to_wave_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Loop Tester")
            _git(repo, "config", "user.email", "tester@example.com")
            (repo / "src").mkdir()
            (repo / "src" / "a.py").write_text("VAL_A = 0\n", encoding="utf-8")
            (repo / "src" / "b.py").write_text("VAL_B = 0\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "initial")

            base_sha = _git(repo, "rev-parse", "main")
            _git(repo, "checkout", "-b", "wave/demo")

            # Fake agent script invoked as a real subprocess.
            # On task t1 round 1 it intentionally writes a broken value (forcing a real retry),
            # then fixes it on round 2. On task t2 it succeeds on round 1.
            fake_agent = root / "fake_agent.py"
            fake_agent.write_text(
                "import pathlib, sys\n"
                "repo = pathlib.Path(sys.argv[1])\n"
                "task_id = sys.argv[2]\n"
                "round_num = int(sys.argv[3])\n"
                "if task_id == 't1':\n"
                "    val = 1 if round_num == 1 else 42\n"
                "    (repo / 'src' / 'a.py').write_text(f'VAL_A = {val}\\n', encoding='utf-8')\n"
                "elif task_id == 't2':\n"
                "    (repo / 'src' / 'b.py').write_text('VAL_B = 99\\n', encoding='utf-8')\n"
                "print(f'agent ok {task_id} r{round_num}')\n",
                encoding="utf-8",
            )

            hook_file = root / "hook.sh"
            hook_file.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            hook_hash = compute_hook_set_hash([hook_file])

            envelope = GoalEnvelope(
                goal_id="demo",
                title="Real Subprocess Wave",
                project="demo-proj",
                repo_root=str(repo),
                wave_branch="wave/demo",
                base_sha=base_sha,
                spend_cap_usd=5.0,
                wall_clock_sec=3600.0,
                max_fix_rounds=2,
                max_consecutive_failures=3,
                hook_set_hash=hook_hash,
                tasks=(
                    LoopTaskSpec(
                        task_id="t1",
                        goal="Set VAL_A to 42",
                        allowed_paths=("src/a.py",),
                        acceptance_cmd=(
                            f"{sys.executable} -c "
                            "\"import sys; sys.path.insert(0, 'src'); import a; assert a.VAL_A == 42\""
                        ),
                    ),
                    LoopTaskSpec(
                        task_id="t2",
                        goal="Set VAL_B to 99",
                        allowed_paths=("src/b.py",),
                        acceptance_cmd=(
                            f"{sys.executable} -c "
                            "\"import sys; sys.path.insert(0, 'src'); import b; assert b.VAL_B == 99\""
                        ),
                        depends_on=("t1",),
                    ),
                ),
            )

            conn = self._db()
            worker_rounds: list[tuple[str, int]] = []

            def worker_fn(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
                worker_rounds.append((task.task_id, round_num))
                proc = subprocess.run(
                    [sys.executable, str(fake_agent), str(repo), task.task_id, str(round_num)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                # Hash working tree files to measure real progress
                tree_blob = (repo / "src" / "a.py").read_text() + (repo / "src" / "b.py").read_text()
                tree_hash = f"tree-{hash(tree_blob)}"
                return {
                    "exit_code": proc.returncode,
                    "cost_usd": 0.25,
                    "tree_hash": tree_hash,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                }

            def verify_fn(task: LoopTaskSpec) -> dict:
                proc = subprocess.run(
                    task.acceptance_cmd,
                    cwd=repo,
                    shell=True,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                return {
                    "passed": proc.returncode == 0,
                    "summary": "ok" if proc.returncode == 0 else "acceptance failed",
                    "test_integrity_failed": False,
                    "error_text": proc.stderr or proc.stdout,
                }

            def critic_fn(task: LoopTaskSpec, round_num: int) -> dict:
                return {
                    "verdict": "approve",
                    "blockers": [],
                    "ask_findings": [],
                    "summary": f"Approved {task.task_id} r{round_num}",
                    "cost_usd": 0.05,
                }

            def merge_fn(task: LoopTaskSpec, wave_branch: str) -> tuple[bool, str]:
                self.assertEqual(wave_branch, "wave/demo")
                _git(repo, "checkout", wave_branch)
                _git(repo, "add", ".")
                _git(repo, "commit", "-m", f"merge {task.task_id}")
                return True, f"committed {task.task_id} to {wave_branch}"

            result = run_unattended_loop(
                conn,
                envelope,
                worker_fn=worker_fn,
                verify_fn=verify_fn,
                critic_fn=critic_fn,
                merge_fn=merge_fn,
                hook_hash_fn=lambda: compute_hook_set_hash([hook_file]),
            )

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["merged_tasks"], ["t1", "t2"])
            self.assertEqual(result["parked_tasks"], {})
            self.assertEqual(worker_rounds, [("t1", 1), ("t1", 2), ("t2", 1)])
            self.assertAlmostEqual(result["spent_usd"], 0.85, places=4)

            # Verify zero touches to main while wave/demo advanced with both commits.
            self.assertEqual(_git(repo, "rev-parse", "main"), base_sha)
            self.assertNotEqual(_git(repo, "rev-parse", "wave/demo"), base_sha)
            log_subjects = _git(repo, "log", f"{base_sha}..wave/demo", "--pretty=%s").splitlines()
            self.assertEqual(log_subjects, ["merge t2", "merge t1"])


class CircuitBreakerTests(unittest.TestCase):
    def _db(self) -> sqlite3.Connection:
        conn = _make_db()
        self.addCleanup(conn.close)
        return conn

    def test_classify_failure_and_normalize_error_signature(self) -> None:
        self.assertEqual(classify_failure(1, "HTTP 429 Too Many Requests"), ("quota_exceeded", False))
        self.assertEqual(classify_failure(1, "401 Unauthorized: invalid api key"), ("auth_error", False))
        self.assertEqual(classify_failure(0, "approval required: interactive prompt"), ("permission_denied", False))
        self.assertEqual(classify_failure(124, "command timed out"), ("timeout", True))
        self.assertEqual(classify_failure(137, "killed"), ("crash", True))
        self.assertEqual(classify_failure(0, "all good"), ("unknown", False))

        sig_a = normalize_error_signature(
            "2026-12-06T08:01:02Z ERROR in /tmp/run_aaa/mod.py:42 commit a1b2c3d4: BoomError"
        )
        sig_b = normalize_error_signature(
            "2026-12-06T09:15:44Z ERROR in /var/folders/xx/yy/T/mod.py:99 commit deadbeef: BoomError"
        )
        sig_c = normalize_error_signature("DifferentError: completely other failure")
        self.assertEqual(sig_a, sig_b)
        self.assertEqual(len(sig_a), 16)
        self.assertNotEqual(sig_a, sig_c)

    def test_fix_rounds_hard_cap_and_reset(self) -> None:
        conn = self._db()
        env = _make_envelope(max_fix_rounds=2)
        rounds_seen: list[int] = []

        def worker_fn(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            rounds_seen.append(round_num)
            return {"exit_code": 0, "cost_usd": 0.1, "tree_hash": f"tree-r{round_num}"}

        def verify_fn(task: LoopTaskSpec) -> dict:
            # Distinct error per round so same_error does not trip before fix_rounds cap.
            return {
                "passed": False,
                "summary": f"fail round {len(rounds_seen)}",
                "test_integrity_failed": False,
                "error_text": f"unique_error_kind_{len(rounds_seen)}",
            }

        result = run_unattended_loop(
            conn,
            env,
            worker_fn=worker_fn,
            verify_fn=verify_fn,
            critic_fn=lambda t, r: {"verdict": "approve", "blockers": [], "ask_findings": [], "summary": "ok", "cost_usd": 0.0},
            merge_fn=lambda t, b: (True, "ok"),
        )
        self.assertEqual(rounds_seen, [1, 2])
        self.assertIn("t1", result["parked_tasks"])
        self.assertIn("fix_rounds_cap", result["parked_tasks"]["t1"])

        tracker = CircuitBreakerTracker(conn)
        tripped = [b for b in tracker.list_breakers(result["run_id"]) if b["breaker_kind"] == "fix_rounds"]
        self.assertEqual(len(tripped), 1)
        self.assertTrue(tripped[0]["tripped"])

        tracker.reset_breaker(result["run_id"], "t1", "fix_rounds", "2026-12-06T10:00:00Z")
        after = [b for b in tracker.list_breakers(result["run_id"]) if b["breaker_kind"] == "fix_rounds"]
        self.assertFalse(after[0]["tripped"])
        self.assertEqual(after[0]["count"], 0)

    def test_goal_spend_cap_stops_loop(self) -> None:
        conn = self._db()
        env = _make_envelope(
            tasks=(
                _make_task("t1", allowed_paths=("src/a.py",)),
                _make_task("t2", allowed_paths=("src/b.py",)),
                _make_task("t3", allowed_paths=("src/c.py",)),
            ),
            spend_cap_usd=1.0,
        )
        launched: list[str] = []

        def worker_fn(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            launched.append(task.task_id)
            return {"exit_code": 0, "cost_usd": 0.6, "tree_hash": f"tree-{task.task_id}"}

        result = run_unattended_loop(
            conn,
            env,
            worker_fn=worker_fn,
            verify_fn=lambda t: {"passed": True, "summary": "ok", "test_integrity_failed": False, "error_text": ""},
            critic_fn=lambda t, r: {"verdict": "approve", "blockers": [], "ask_findings": [], "summary": "ok", "cost_usd": 0.0},
            merge_fn=lambda t, b: (True, "ok"),
        )
        self.assertEqual(result["status"], "stopped_spend_cap")
        self.assertEqual(launched, ["t1", "t2"])
        self.assertEqual(result["merged_tasks"], ["t1"])

    def test_wall_clock_cap_with_injected_clock_excludes_sleep_gap(self) -> None:
        conn = self._db()
        now = [0.0]

        def fake_clock() -> float:
            return now[0]

        # Test 1: 1-hour sleep gap (3600s > 300s) is excluded from 6-hour budget.
        env_sleep = _make_envelope(
            tasks=(
                _make_task("t1", allowed_paths=("src/a.py",)),
                _make_task("t2", allowed_paths=("src/b.py",)),
            ),
            wall_clock_sec=6 * 3600.0,
        )

        def worker_sleep(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            if task.task_id == "t1":
                now[0] += 100.0  # active work (<= 300s)
                # Machine sleeps 1 hour after t1 completes before next tick? Advance inside verify/merge
            else:
                now[0] += 120.0  # active work
            return {"exit_code": 0, "cost_usd": 0.1, "tree_hash": f"t-{task.task_id}"}

        def merge_sleep(task: LoopTaskSpec, branch: str) -> tuple[bool, str]:
            if task.task_id == "t1":
                now[0] += 3600.0  # 1-hour machine sleep gap (> SLEEP_GAP_THRESHOLD_SEC)
            return True, "ok"

        res_sleep = run_unattended_loop(
            conn,
            env_sleep,
            worker_fn=worker_sleep,
            verify_fn=lambda t: {"passed": True, "summary": "ok", "test_integrity_failed": False, "error_text": ""},
            critic_fn=lambda t, r: {"verdict": "approve", "blockers": [], "ask_findings": [], "summary": "ok", "cost_usd": 0.0},
            merge_fn=merge_sleep,
            clock=fake_clock,
        )
        self.assertEqual(res_sleep["status"], "completed")
        self.assertEqual(res_sleep["merged_tasks"], ["t1", "t2"])
        # Active time should be ~220s, NOT 3820s!
        self.assertLess(res_sleep["elapsed_active_sec"], SLEEP_GAP_THRESHOLD_SEC)
        self.assertAlmostEqual(res_sleep["elapsed_active_sec"], 220.0, places=2)

        # Test 2: Active time reaches wall_clock_sec and stops the loop.
        now[0] = 0.0
        env_cap = _make_envelope(
            tasks=(
                _make_task("t1", allowed_paths=("src/a.py",)),
                _make_task("t2", allowed_paths=("src/b.py",)),
                _make_task("t3", allowed_paths=("src/c.py",)),
            ),
            wall_clock_sec=400.0,
        )
        ran: list[str] = []

        def worker_cap(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            ran.append(task.task_id)
            now[0] += 250.0  # <= 300s so counted as active
            return {"exit_code": 0, "cost_usd": 0.1, "tree_hash": f"t-{task.task_id}"}

        res_cap = run_unattended_loop(
            conn,
            env_cap,
            worker_fn=worker_cap,
            verify_fn=lambda t: {"passed": True, "summary": "ok", "test_integrity_failed": False, "error_text": ""},
            critic_fn=lambda t, r: {"verdict": "approve", "blockers": [], "ask_findings": [], "summary": "ok", "cost_usd": 0.0},
            merge_fn=lambda t, b: (True, "ok"),
            clock=fake_clock,
        )
        self.assertEqual(res_cap["status"], "stopped_wall_clock")
        self.assertEqual(ran, ["t1", "t2"])
        self.assertGreaterEqual(res_cap["elapsed_active_sec"], 400.0)

    def test_consecutive_failures_pauses_goal_after_three(self) -> None:
        conn = self._db()
        env = _make_envelope(
            tasks=(
                _make_task("t1", allowed_paths=("src/a.py",)),
                _make_task("t2", allowed_paths=("src/b.py",)),
                _make_task("t3", allowed_paths=("src/c.py",)),
                _make_task("t4", allowed_paths=("src/d.py",)),
            ),
            max_consecutive_failures=3,
        )
        attempted: list[str] = []

        def worker_fn(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            attempted.append(task.task_id)
            return {"exit_code": 1, "cost_usd": 0.1, "tree_hash": "x", "stderr": "429 quota exceeded"}

        result = run_unattended_loop(
            conn,
            env,
            worker_fn=worker_fn,
            verify_fn=lambda t: {"passed": False, "summary": "no", "test_integrity_failed": False, "error_text": ""},
            critic_fn=_approve_critic,
            merge_fn=lambda t, b: (True, "ok"),
        )
        self.assertEqual(result["status"], "paused_consecutive_failures")
        self.assertEqual(attempted, ["t1", "t2", "t3"])
        self.assertNotIn("t4", result["parked_tasks"])
        self.assertEqual(result["consecutive_failures"], 3)

    def test_no_progress_breaker_trips_and_resets(self) -> None:
        conn = self._db()
        env = _make_envelope()
        run_id = create_loop_run(conn, env, now_iso="2026-12-06T08:00:00Z")
        tracker = CircuitBreakerTracker(conn)

        # Falling blockers counts as progress.
        tripped, reason = tracker.record_no_progress(
            run_id, "t1", tree_hash_changed=False, blocker_count=1, prev_blocker_count=3, now_iso="2026-12-06T08:01:00Z"
        )
        self.assertFalse(tripped)
        self.assertIsNone(reason)

        # Unchanged tree + non-falling blockers trips after 1 round.
        tripped, reason = tracker.record_no_progress(
            run_id, "t1", tree_hash_changed=False, blocker_count=2, prev_blocker_count=2, now_iso="2026-12-06T08:02:00Z"
        )
        self.assertTrue(tripped)
        self.assertIn("no_progress", reason or "")

        # Reset clears breaker.
        tracker.reset_breaker(run_id, "t1", "no_progress", "2026-12-06T08:03:00Z")
        rows = [b for b in tracker.list_breakers(run_id) if b["breaker_kind"] == "no_progress"]
        self.assertFalse(rows[0]["tripped"])
        self.assertEqual(rows[0]["count"], 0)

        # Inside loop: worker leaves tree unchanged (equals base_sha) -> parks after R1 without R2.
        calls: list[int] = []
        res = run_unattended_loop(
            conn,
            env,
            worker_fn=lambda t, r, fb: (calls.append(r) or {"exit_code": 0, "cost_usd": 0.1, "tree_hash": env.base_sha}),
            verify_fn=lambda t: {"passed": False, "summary": "still broken", "test_integrity_failed": False, "error_text": "err"},
            critic_fn=_approve_critic,
            merge_fn=lambda t, b: (True, "ok"),
        )
        self.assertEqual(calls, [1])
        self.assertIn("no_progress", res["parked_tasks"]["t1"])

    def test_same_error_breaker_trips_on_normalized_repeat_and_resets(self) -> None:
        conn = self._db()
        env = _make_envelope(max_fix_rounds=2)
        calls: list[int] = []

        def worker_fn(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            calls.append(round_num)
            return {"exit_code": 0, "cost_usd": 0.1, "tree_hash": f"tree-r{round_num}"}

        def verify_fn(task: LoopTaskSpec) -> dict:
            if len(calls) == 1:
                err = "2026-12-06T08:00:01Z /tmp/wt1/foo.py:12 commit 1234abcd: AssertionError: bad state"
            else:
                err = "2026-12-06T08:04:59Z /var/folders/a/b/T/foo.py:88 commit feedcafe: AssertionError: bad state"
            return {"passed": False, "summary": "failed", "test_integrity_failed": False, "error_text": err}

        res = run_unattended_loop(
            conn,
            env,
            worker_fn=worker_fn,
            verify_fn=verify_fn,
            critic_fn=_approve_critic,
            merge_fn=lambda t, b: (True, "ok"),
        )
        self.assertEqual(calls, [1, 2])
        self.assertIn("same_error", res["parked_tasks"]["t1"])

        tracker = CircuitBreakerTracker(conn)
        tracker.reset_breaker(res["run_id"], "t1", "same_error", "2026-12-06T09:00:00Z")
        row = next(b for b in tracker.list_breakers(res["run_id"]) if b["breaker_kind"] == "same_error")
        self.assertFalse(row["tripped"])
        self.assertEqual(row["count"], 0)

    def test_permission_denial_launch_failure_and_mass_failure_probe(self) -> None:
        conn = self._db()
        env = _make_envelope()
        run_id = create_loop_run(conn, env, now_iso="2026-12-06T08:00:00Z")
        tracker = CircuitBreakerTracker(conn)

        # Permission denial: 1st round does not trip, 2nd consecutive round trips.
        t1, r1 = tracker.record_permission_denial(run_id, "t1", "2026-12-06T08:01:00Z")
        self.assertFalse(t1)
        self.assertIsNone(r1)
        t2, r2 = tracker.record_permission_denial(run_id, "t1", "2026-12-06T08:02:00Z")
        self.assertTrue(t2)
        self.assertIn("permission_denial", r2 or "")
        tracker.reset_breaker(run_id, "t1", "permission_denial", "2026-12-06T08:03:00Z")
        t3, _ = tracker.record_permission_denial(run_id, "t1", "2026-12-06T08:04:00Z")
        self.assertFalse(t3)

        # Same launch failure: failures within 10s dedup and count once; 3 distinct windows trip.
        f1, _ = tracker.record_launch_failure(run_id, "codex:gpt", "timeout", 100.0, "2026-12-06T08:01:00Z")
        self.assertFalse(f1)
        # 5 seconds later -> deduped (still count 1)
        f1_dup, _ = tracker.record_launch_failure(run_id, "codex:gpt", "timeout", 105.0, "2026-12-06T08:01:05Z")
        self.assertFalse(f1_dup)
        # 15 seconds later -> count 2
        f2, _ = tracker.record_launch_failure(run_id, "codex:gpt", "timeout", 115.0, "2026-12-06T08:01:15Z")
        self.assertFalse(f2)
        # 30 seconds later -> count 3 -> TRIPS!
        f3, f3_reason = tracker.record_launch_failure(run_id, "codex:gpt", "timeout", 130.0, "2026-12-06T08:01:30Z")
        self.assertTrue(f3)
        self.assertIn("same_launch_failure", f3_reason or "")
        tracker.reset_breaker(run_id, "codex:gpt", "same_launch_failure", "2026-12-06T08:02:00Z")
        f_after, _ = tracker.record_launch_failure(run_id, "codex:gpt", "timeout", 200.0, "2026-12-06T08:03:00Z")
        self.assertFalse(f_after)

        # Mass failure probe: 5+ workers and >50% dead = failed probe (True)
        self.assertTrue(tracker.check_mass_failure_probe(5, 3))
        self.assertTrue(tracker.check_mass_failure_probe(6, 4))
        self.assertFalse(tracker.check_mass_failure_probe(5, 2))
        self.assertFalse(tracker.check_mass_failure_probe(6, 3))
        self.assertFalse(tracker.check_mass_failure_probe(4, 4))

    def test_test_integrity_hard_stop_hook_change_and_critic_ask_human(self) -> None:
        conn = self._db()

        # 1. Test integrity hard stop: parks immediately on R1 without retrying.
        calls_ti: list[int] = []
        res_ti = run_unattended_loop(
            conn,
            _make_envelope(goal_id="ti"),
            worker_fn=lambda t, r, fb: (calls_ti.append(r) or {"exit_code": 0, "cost_usd": 0.1, "tree_hash": f"h{r}"}),
            verify_fn=lambda t: {"passed": False, "summary": "deleted test", "test_integrity_failed": True, "error_text": ""},
            critic_fn=_approve_critic,
            merge_fn=lambda t, b: (True, "ok"),
        )
        self.assertEqual(calls_ti, [1])
        self.assertEqual(res_ti["parked_tasks"]["t1"], "test_integrity_violation")

        # 2. Hook-set hash change mid-run halts before launching next task.
        hook_state = ["hash-initial"]
        env_hook = _make_envelope(
            goal_id="hook-change",
            hook_set_hash="hash-initial",
            tasks=(
                _make_task("t1", allowed_paths=("src/a.py",)),
                _make_task("t2", allowed_paths=("src/b.py",)),
            ),
        )
        launched_hook: list[str] = []

        def worker_hook(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            launched_hook.append(task.task_id)
            hook_state[0] = "hash-tampered"
            return {"exit_code": 0, "cost_usd": 0.1, "tree_hash": f"h-{task.task_id}"}

        res_hook = run_unattended_loop(
            conn,
            env_hook,
            worker_fn=worker_hook,
            verify_fn=lambda t: {"passed": True, "summary": "ok", "test_integrity_failed": False, "error_text": ""},
            critic_fn=lambda t, r: {"verdict": "approve", "blockers": [], "ask_findings": [], "summary": "ok", "cost_usd": 0.0},
            merge_fn=lambda t, b: (True, "ok"),
            hook_hash_fn=lambda: hook_state[0],
        )
        self.assertEqual(res_hook["status"], "stopped_hook_changed")
        self.assertEqual(res_hook["stop_reason"], "hook_set_changed")
        self.assertEqual(launched_hook, ["t1"])

        # 3. Critic ask_findings parks without burning a fix round.
        calls_ask: list[int] = []
        res_ask = run_unattended_loop(
            conn,
            _make_envelope(goal_id="ask-human"),
            worker_fn=lambda t, r, fb: (calls_ask.append(r) or {"exit_code": 0, "cost_usd": 0.1, "tree_hash": f"h{r}"}),
            verify_fn=lambda t: {"passed": True, "summary": "ok", "test_integrity_failed": False, "error_text": ""},
            critic_fn=lambda t, r: {
                "verdict": "changes_requested",
                "blockers": [],
                "ask_findings": [{"title": "Confirm schema migration strategy"}],
                "summary": "Needs human choice",
                "cost_usd": 0.05,
            },
            merge_fn=lambda t, b: (True, "ok"),
        )
        self.assertEqual(calls_ask, [1])
        self.assertEqual(res_ask["parked_tasks"]["t1"], "critic_ask_human")
        fix_breakers = [b for b in res_ask["breakers"] if b["breaker_kind"] == "fix_rounds"]
        self.assertEqual(fix_breakers, [])

    def test_fault_isolation_independent_task_merges_and_dependent_skips(self) -> None:
        conn = self._db()
        env = _make_envelope(
            goal_id="fault-iso",
            tasks=(
                _make_task("task_a", allowed_paths=("src/a.py",)),
                _make_task("task_b", allowed_paths=("src/b.py",)),
                _make_task("task_c", allowed_paths=("src/c.py",), depends_on=("task_a",)),
            ),
        )
        launched: list[str] = []

        def worker_fn(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            launched.append(task.task_id)
            if task.task_id == "task_a":
                return {"exit_code": 1, "cost_usd": 0.1, "tree_hash": "a", "stderr": "401 unauthorized"}
            return {"exit_code": 0, "cost_usd": 0.1, "tree_hash": f"ok-{task.task_id}"}

        res = run_unattended_loop(
            conn,
            env,
            worker_fn=worker_fn,
            verify_fn=lambda t: {"passed": True, "summary": "ok", "test_integrity_failed": False, "error_text": ""},
            critic_fn=lambda t, r: {"verdict": "approve", "blockers": [], "ask_findings": [], "summary": "ok", "cost_usd": 0.0},
            merge_fn=lambda t, b: (True, "merged"),
        )
        # Partly parked is never plain success.
        self.assertEqual(res["status"], "completed_with_parked")
        self.assertEqual(res["verified_merged_count"], 1)
        self.assertEqual(res["parked_count"], 1)
        self.assertEqual(res["skipped_count"], 1)
        self.assertIn("task_a", res["parked_tasks"])
        self.assertEqual(res["merged_tasks"], ["task_b"])
        self.assertEqual(res["skipped_tasks"]["task_c"], "blocked_by_dependency:task_a")
        self.assertNotIn("task_c", launched)

        # Verify loop_runs persistence & manual stop API.
        runs = list_loop_runs(conn)
        self.assertEqual(len(runs), 1)
        stored = get_loop_run(conn, res["run_id"])
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored["status"], "completed_with_parked")

        active_run_id = create_loop_run(conn, env, now_iso="2026-12-06T12:00:00Z")
        stopped = stop_loop_run(conn, active_run_id, "operator_requested", now_iso="2026-12-06T12:05:00Z")
        self.assertEqual(stopped["status"], "stopped_manual")
        self.assertEqual(stopped["stop_reason"], "operator_requested")

    def test_critic_bundled_feedback_round2_approval_and_permission_denial_loop(self) -> None:
        conn = self._db()
        env = _make_envelope(goal_id="critic-r2")
        feedbacks: list[str | None] = []

        def worker_fn(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            feedbacks.append(feedback)
            return {"exit_code": 0, "cost_usd": 0.1, "tree_hash": f"tree-r{round_num}"}

        def critic_fn(task: LoopTaskSpec, round_num: int) -> dict:
            if round_num == 1:
                return {
                    "verdict": "changes_requested",
                    "blockers": [
                        {"category": "boundary", "file_path": "src/a.py", "line_number": 10, "title": "Check empty input", "detail": "Guard None"},
                        {"category": "type", "file_path": "src/a.py", "line_number": 20, "title": "Return int", "detail": "Wrong type"},
                    ],
                    "ask_findings": [],
                    "summary": "2 blockers in round 1",
                    "cost_usd": 0.05,
                }
            return {"verdict": "approve", "blockers": [], "ask_findings": [], "summary": "Fixed", "cost_usd": 0.05}

        res = run_unattended_loop(
            conn,
            env,
            worker_fn=worker_fn,
            verify_fn=lambda t: {"passed": True, "summary": "ok", "test_integrity_failed": False, "error_text": ""},
            critic_fn=critic_fn,
            merge_fn=lambda t, b: (True, "ok"),
        )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["merged_tasks"], ["t1"])
        self.assertIsNone(feedbacks[0])
        self.assertIsNotNone(feedbacks[1])
        self.assertIn("Check empty input", feedbacks[1] or "")
        self.assertIn("Return int", feedbacks[1] or "")

        # Permission denial in 2 consecutive rounds parks the task inside the loop.
        perm_res = run_unattended_loop(
            conn,
            _make_envelope(goal_id="perm-loop"),
            worker_fn=lambda t, r, fb: {"exit_code": 1, "cost_usd": 0.05, "tree_hash": f"p{r}", "stderr": "permission denied"},
            verify_fn=lambda t: {"passed": True, "summary": "ok", "test_integrity_failed": False, "error_text": ""},
            critic_fn=_approve_critic,
            merge_fn=lambda t, b: (True, "ok"),
        )
        self.assertIn("permission_denial", perm_res["parked_tasks"]["t1"])

    def test_consecutive_failure_streak_resets_on_merge_and_manual_stop_mid_loop(self) -> None:
        conn = self._db()
        env = _make_envelope(
            goal_id="streak-reset",
            tasks=(
                _make_task("f1", allowed_paths=("src/f1.py",)),
                _make_task("f2", allowed_paths=("src/f2.py",)),
                _make_task("ok1", allowed_paths=("src/ok1.py",)),
                _make_task("f3", allowed_paths=("src/f3.py",)),
                _make_task("f4", allowed_paths=("src/f4.py",)),
            ),
            max_consecutive_failures=3,
        )

        def worker_streak(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            if task.task_id == "ok1":
                return {"exit_code": 0, "cost_usd": 0.1, "tree_hash": "ok1-hash"}
            return {"exit_code": 1, "cost_usd": 0.1, "tree_hash": "x", "stderr": "429 rate limit"}

        res = run_unattended_loop(
            conn,
            env,
            worker_fn=worker_streak,
            verify_fn=lambda t: {"passed": True, "summary": "ok", "test_integrity_failed": False, "error_text": ""},
            critic_fn=lambda t, r: {"verdict": "approve", "blockers": [], "ask_findings": [], "summary": "ok", "cost_usd": 0.0},
            merge_fn=lambda t, b: (True, "ok"),
        )
        # 2 fails -> 1 merge (streak=0) -> 2 fails (streak=2 < 3) => finished, partly parked.
        self.assertEqual(res["status"], "completed_with_parked")
        self.assertEqual(res["merged_tasks"], ["ok1"])
        self.assertEqual(res["consecutive_failures"], 2)

        # Manual stop invoked mid-run halts before next task.
        env_stop = _make_envelope(
            goal_id="manual-stop",
            tasks=(
                _make_task("t1", allowed_paths=("src/a.py",)),
                _make_task("t2", allowed_paths=("src/b.py",)),
            ),
        )
        ran_stop: list[str] = []

        def worker_stop(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            ran_stop.append(task.task_id)
            running = [r for r in list_loop_runs(conn) if r["goal_id"] == "manual-stop" and r["status"] == "running"]
            if running:
                stop_loop_run(conn, running[0]["run_id"], "user_ctrl_c", now_iso="2026-12-06T12:10:00Z")
            return {"exit_code": 0, "cost_usd": 0.1, "tree_hash": f"h-{task.task_id}"}

        res_stop = run_unattended_loop(
            conn,
            env_stop,
            worker_fn=worker_stop,
            verify_fn=lambda t: {"passed": True, "summary": "ok", "test_integrity_failed": False, "error_text": ""},
            critic_fn=lambda t, r: {"verdict": "approve", "blockers": [], "ask_findings": [], "summary": "ok", "cost_usd": 0.0},
            merge_fn=lambda t, b: (True, "ok"),
        )
        self.assertEqual(res_stop["status"], "stopped_manual")
        self.assertEqual(ran_stop, ["t1"])


class LessonsEngineTests(unittest.TestCase):
    def _db(self) -> sqlite3.Connection:
        conn = _make_db()
        self.addCleanup(conn.close)
        return conn
    def _insert_critic_review(
        self,
        conn: sqlite3.Connection,
        *,
        project: str,
        task_id: str,
        findings: list[dict],
        round_num: int = 1,
        superseded: int = 0,
    ) -> None:
        conn.execute(
            """INSERT INTO critic_reviews (
                superseded, project, task_id, round_num, reviewer, model,
                base_sha, head_sha, verdict, blocker_count, note_count,
                findings_json, summary, duration_sec, created_at
            ) VALUES (?, ?, ?, ?, 'codex', 'gpt', 'base', 'head', 'changes_requested',
                      ?, 0, ?, 'review summary', 1.0, '2026-12-06T08:00:00Z')""",
            (superseded, project, task_id, round_num, len(findings), json.dumps(findings)),
        )
        conn.commit()

    def test_suggest_lesson_kind_escalation_ladder(self) -> None:
        self.assertEqual(suggest_lesson_kind("boundary", 1), "code_invariant")
        self.assertEqual(suggest_lesson_kind("concurrency", 3), "code_invariant")
        self.assertEqual(suggest_lesson_kind("test_integrity", 2), "check")
        self.assertEqual(suggest_lesson_kind("lint", 1), "check")
        self.assertEqual(suggest_lesson_kind("test_hygiene", 2), "review")
        self.assertEqual(suggest_lesson_kind("workflow_note", 1), "repo_rule")
        self.assertEqual(suggest_lesson_kind("workflow_note", 2), "global_rule")
        for k in ("code_invariant", "check", "review", "repo_rule", "global_rule"):
            self.assertIn(k, LESSON_KINDS)
        self.assertEqual(LESSON_TIERS, ("pinned", "aging", "perishable"))

    def test_mining_one_off_vs_repeated_and_dismissed_never_resurfaces(self) -> None:
        conn = self._db()
        # One-off blocker -> 0 proposals.
        self._insert_critic_review(
            conn,
            project="repo-a",
            task_id="t1",
            findings=[{
                "severity": "blocker",
                "category": "boundary",
                "file_path": "src/auth/login.py",
                "title": "Missing null guard on session token",
                "detail": "Token can be None",
            }],
        )
        # Same task round 2 still only 1 distinct task -> 0 proposals!
        self._insert_critic_review(
            conn,
            project="repo-a",
            task_id="t1",
            round_num=2,
            findings=[{
                "severity": "blocker",
                "category": "boundary",
                "file_path": "src/auth/login.py",
                "title": "Missing null guard on session token",
                "detail": "Token can be None",
            }],
        )
        self.assertEqual(mine_repeated_blockers(conn, now_iso="2026-12-06T08:10:00Z"), [])

        # Second distinct task with same blocker -> 1 proposal with kind='code_invariant'.
        self._insert_critic_review(
            conn,
            project="repo-a",
            task_id="t2",
            findings=[
                {
                    "severity": "blocker",
                    "category": "boundary",
                    "file_path": "src/auth/refresh.py",
                    "title": "Missing null guard on session token",
                    "detail": "Token can be None",
                },
                {
                    "severity": "blocker",
                    "category": "test_integrity",
                    "file_path": "tests/test_auth.py",
                    "title": "Skipped failing unit test",
                    "detail": "Removed assertion",
                },
            ],
        )
        self._insert_critic_review(
            conn,
            project="repo-a",
            task_id="t3",
            findings=[{
                "severity": "blocker",
                "category": "test_integrity",
                "file_path": "tests/test_billing.py",
                "title": "Skipped failing unit test",
                "detail": "Removed assertion",
            }],
        )
        proposals = mine_repeated_blockers(conn, now_iso="2026-12-06T08:20:00Z")
        self.assertEqual(len(proposals), 2)
        by_cat = {p["category"]: p for p in proposals}
        self.assertEqual(by_cat["boundary"]["kind"], "code_invariant")
        self.assertEqual(by_cat["boundary"]["path_glob"], "src/auth/*")
        self.assertEqual(by_cat["boundary"]["evidence_count"], 2)
        self.assertEqual(by_cat["test_integrity"]["kind"], "check")
        self.assertEqual(by_cat["test_integrity"]["path_glob"], "tests/*")

        # Dismiss the boundary proposal -> never resurfaces on re-mine even with new evidence!
        dismissed = dismiss_lesson(conn, by_cat["boundary"]["lesson_id"], now_iso="2026-12-06T08:30:00Z")
        self.assertEqual(dismissed["status"], "dismissed")
        self._insert_critic_review(
            conn,
            project="repo-a",
            task_id="t4",
            findings=[{
                "severity": "blocker",
                "category": "boundary",
                "file_path": "src/auth/logout.py",
                "title": "Missing null guard on session token",
                "detail": "Token can be None",
            }],
        )
        remine = mine_repeated_blockers(conn, now_iso="2026-12-06T08:40:00Z")
        self.assertEqual([p["category"] for p in remine], ["test_integrity"])

    def test_jit_match_lessons_zero_bloat_top3_cap_and_latency(self) -> None:
        conn = self._db()
        # Seed 100 approved lessons across unrelated repos + 5 relevant lessons in repo-a.
        for idx in range(100):
            conn.execute(
                """INSERT INTO lessons (
                    repo, domain, path_glob, category, fingerprint, kind, summary,
                    evidence_count, status, tier, catch_count, review_by, created_at, updated_at
                ) VALUES (?, 'other', 'pkg/other/*', 'boundary', ?, 'code_invariant', ?,
                          2, 'approved', 'aging', 0, '2027-06-01T00:00:00Z',
                          '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')""",
                (f"unrelated-repo-{idx}", f"fp-unrelated-{idx}", f"Unrelated rule {idx}"),
            )
        for idx in range(5):
            tier = "pinned" if idx == 4 else "aging"
            conn.execute(
                """INSERT INTO lessons (
                    repo, domain, path_glob, category, fingerprint, kind, summary,
                    evidence_count, status, tier, catch_count, review_by, created_at, updated_at
                ) VALUES ('repo-a', 'auth', 'src/auth/*', 'boundary', ?, 'code_invariant', ?,
                          3, 'approved', ?, ?, '2027-06-01T00:00:00Z',
                          '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')""",
                (f"fp-auth-{idx}", f"Auth rule {idx}", tier, idx),
            )
        # Add an expired perishable lesson that would otherwise match repo-a.
        conn.execute(
            """INSERT INTO lessons (
                repo, domain, path_glob, category, fingerprint, kind, summary,
                evidence_count, status, tier, catch_count, review_by, created_at, updated_at
            ) VALUES ('repo-a', 'auth', 'src/auth/*', 'boundary', 'fp-expired', 'code_invariant',
                      'Expired temporary workaround', 2, 'approved', 'perishable', 0,
                      '2026-12-05T00:00:00Z', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"""
        )
        conn.commit()

        # Zero bloat for unrelated repo or unrelated paths.
        self.assertEqual(
            match_lessons(
                conn,
                repo="totally-other-repo",
                changed_paths=["docs/readme.md"],
                now_iso="2026-12-06T09:00:00Z",
            ),
            [],
        )
        self.assertEqual(
            match_lessons(
                conn,
                repo="repo-a",
                changed_paths=["src/billing/invoice.py"],
                now_iso="2026-12-06T09:00:00Z",
            ),
            [],
        )

        # Relevant match capped at <= 3 and executes in <15ms.
        started = time.perf_counter()
        matched = match_lessons(
            conn,
            repo="repo-a",
            changed_paths=["src/auth/login.py"],
            domain="auth",
            top_k=10,
            now_iso="2026-12-06T09:00:00Z",
        )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        self.assertEqual(len(matched), 3)
        self.assertLess(elapsed_ms, 15.0)
        # Pinned tie-break ranks first, and expired perishable is excluded.
        self.assertEqual(matched[0]["summary"], "Auth rule 4")
        self.assertNotIn("fp-expired", [m["fingerprint"] for m in matched])

    def test_prune_stale_lessons_surfaces_idle_checks_and_due_prose(self) -> None:
        conn = self._db()
        # Insert 4 lessons to approve with different kinds/tiers.
        rows = [
            ("repo-a", "check", "fp-idle-check", "Idle check rule"),
            ("repo-a", "check", "fp-active-check", "Active check rule"),
            ("repo-a", "repo_rule", "fp-due-prose", "Due repo prose rule"),
            ("repo-a", "repo_rule", "fp-pinned-prose", "Pinned repo prose rule"),
        ]
        ids: dict[str, int] = {}
        for repo, kind, fp, summary in rows:
            cur = conn.execute(
                """INSERT INTO lessons (
                    repo, domain, path_glob, category, fingerprint, kind, summary,
                    evidence_count, status, tier, catch_count, review_by, created_at, updated_at
                ) VALUES (?, NULL, NULL, 'general', ?, ?, ?, 2, 'proposed', 'aging', 0, NULL,
                          '2026-09-01T00:00:00Z', '2026-09-01T00:00:00Z')""",
                (repo, fp, kind, summary),
            )
            assert cur.lastrowid is not None
            ids[fp] = cur.lastrowid
        conn.commit()

        approve_lesson(conn, ids["fp-idle-check"], tier="aging", kind="check", review_days=90, now_iso="2026-09-01T00:00:00Z")
        approve_lesson(conn, ids["fp-active-check"], tier="aging", kind="check", review_days=90, now_iso="2026-09-01T00:00:00Z")
        record_lesson_catch(conn, ids["fp-active-check"], now_iso="2026-11-15T00:00:00Z")
        approve_lesson(conn, ids["fp-due-prose"], tier="aging", kind="repo_rule", review_days=90, now_iso="2026-09-01T00:00:00Z")
        approve_lesson(conn, ids["fp-pinned-prose"], tier="pinned", kind="repo_rule", review_days=90, now_iso="2026-09-01T00:00:00Z")

        # 95 days later (2026-12-05): idle check (>60d, 0 catches) and due prose (>90d) surface;
        # active check (caught 20 days ago, so recently triggered) and pinned prose do NOT surface.
        candidates = prune_stale_lessons(conn, now_iso="2026-12-05T00:00:00Z", check_idle_days=60)
        by_fp = {c["fingerprint"]: c for c in candidates}
        self.assertEqual(set(by_fp.keys()), {"fp-idle-check", "fp-due-prose"})
        self.assertEqual(by_fp["fp-idle-check"]["recommended_action"], "archive")
        self.assertEqual(by_fp["fp-due-prose"]["recommended_action"], "review_keep_promote_or_retire")

        # Confirm nothing was auto-deleted from SQLite.
        total = conn.execute("SELECT COUNT(*) FROM lessons WHERE status = 'approved'").fetchone()[0]
        self.assertEqual(total, 4)

    def test_mining_cross_repo_global_rule_ignores_notes_and_superseded(self) -> None:
        conn = self._db()
        # Repeated note (not blocker) -> ignored.
        for tid in ("n1", "n2"):
            self._insert_critic_review(
                conn,
                project="repo-a",
                task_id=tid,
                findings=[{"severity": "note", "category": "style", "title": "Prefer shorter var name", "detail": "nit"}],
            )
        # Superseded blockers -> ignored.
        for tid in ("s1", "s2"):
            self._insert_critic_review(
                conn,
                project="repo-a",
                task_id=tid,
                superseded=1,
                findings=[{"severity": "blocker", "category": "boundary", "title": "Old superseded issue", "detail": "old"}],
            )
        # Generic category across 2 distinct repos -> promoted to global_rule with repo=None.
        self._insert_critic_review(
            conn,
            project="repo-a",
            task_id="g1",
            findings=[{"severity": "blocker", "category": "workflow", "file_path": "scripts/deploy.sh", "title": "Always quote shell paths", "detail": "Unquoted var"}],
        )
        self._insert_critic_review(
            conn,
            project="repo-b",
            task_id="g2",
            findings=[{"severity": "blocker", "category": "workflow", "file_path": "scripts/build.sh", "title": "Always quote shell paths", "detail": "Unquoted var"}],
        )
        proposals = mine_repeated_blockers(conn, now_iso="2026-12-06T09:00:00Z")
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "global_rule")
        self.assertIsNone(proposals[0]["repo"])
        self.assertEqual(proposals[0]["path_glob"], "scripts/*")


class Plan6ReviewRegressionTests(unittest.TestCase):
    def test_mid_task_spend_cap_blocks_critic_and_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "ocx.db")
            self.addCleanup(conn.close)
            env = GoalEnvelope(
                goal_id="g-mid-spend",
                title="Mid-task spend test",
                project="demo",
                repo_root=td,
                wave_branch="wave/g-mid-spend",
                base_sha="a" * 40,
                spend_cap_usd=1.0,
                wall_clock_sec=3600.0,
                max_fix_rounds=2,
                max_consecutive_failures=3,
                hook_set_hash="h" * 64,
                tasks=(
                    LoopTaskSpec(
                        task_id="t1",
                        goal="Work",
                        allowed_paths=("a.py",),
                        acceptance_cmd="true",
                        tier=2,
                    ),
                ),
            )
            critic_called = False
            merge_called = False

            def _worker(_task, _r, _fb):
                return {"exit_code": 0, "cost_usd": 1.5, "tree_hash": "tree-1", "stdout": "ok", "stderr": ""}

            def _verify(_task):
                return {"passed": True, "summary": "ok", "test_integrity_failed": False, "error_text": ""}

            def _critic(_task, _r):
                nonlocal critic_called
                critic_called = True
                return {"verdict": "approve", "blockers": [], "ask_findings": [], "summary": "ok", "cost_usd": 0.5}

            def _merge(_task, _branch):
                nonlocal merge_called
                merge_called = True
                return True, "merged"

            res = run_unattended_loop(
                conn, env, worker_fn=_worker, verify_fn=_verify, critic_fn=_critic, merge_fn=_merge,
            )
            self.assertEqual(res["status"], "stopped_spend_cap")
            self.assertFalse(critic_called)
            self.assertFalse(merge_called)

    def test_manual_stop_during_final_task_is_not_overwritten_to_completed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "ocx.db")
            self.addCleanup(conn.close)
            env = GoalEnvelope(
                goal_id="g-stop-last",
                title="Stop on final task",
                project="demo",
                repo_root=td,
                wave_branch="wave/g-stop-last",
                base_sha="a" * 40,
                spend_cap_usd=10.0,
                wall_clock_sec=3600.0,
                max_fix_rounds=2,
                max_consecutive_failures=3,
                hook_set_hash="h" * 64,
                tasks=(
                    LoopTaskSpec(
                        task_id="t1",
                        goal="Work",
                        allowed_paths=("a.py",),
                        acceptance_cmd="true",
                        tier=1,
                    ),
                ),
            )

            def _worker(_task, _r, _fb):
                runs = list_loop_runs(conn)
                stop_loop_run(conn, runs[0]["run_id"], "operator_stop", now_iso="2026-12-06T09:00:00Z")
                return {"exit_code": 0, "cost_usd": 0.1, "tree_hash": "tree-1", "stdout": "ok", "stderr": ""}

            merge_called = False

            def _merge(_task, _branch):
                nonlocal merge_called
                merge_called = True
                return True, "merged"

            res = run_unattended_loop(
                conn,
                env,
                worker_fn=_worker,
                verify_fn=lambda _t: {"passed": True, "summary": "ok", "test_integrity_failed": False, "error_text": ""},
                critic_fn=None,
                merge_fn=_merge,
            )
            self.assertEqual(res["status"], "stopped_manual")
            self.assertFalse(merge_called)
            row = get_loop_run(conn, res["run_id"])
            assert row is not None
            self.assertEqual(row["status"], "stopped_manual")

    def test_launch_failure_stays_tripped_across_different_error_classes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = sqlite3.connect(Path(td) / "ocx.db")
            self.addCleanup(conn.close)
            tracker = CircuitBreakerTracker(conn)
            for idx in range(3):
                tripped, _ = tracker.record_launch_failure(
                    "run-1", "codex:gpt-6.1-sol", "crash", float(idx * 20), "2026-12-06T09:00:00Z",
                )
            self.assertTrue(tripped)
            # Different error class must NOT untrip the breaker!
            still_tripped, reason = tracker.record_launch_failure(
                "run-1", "codex:gpt-6.1-sol", "timeout", 100.0, "2026-12-06T09:02:00Z",
            )
            self.assertTrue(still_tripped)
            self.assertIn("same_launch_failure", reason or "")

    def test_load_goal_envelope_toml_rejects_string_paths_and_bool_coercion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bad_paths = tmp / "bad_paths.toml"
            bad_paths.write_text(
                'goal_id = "g1"\nspend_cap_usd = 5.0\nwave_branch = "wave/g1"\n'
                '[[tasks]]\ntask_id = "t1"\ngoal = "Fix"\nallowed_paths = "src/auth/"\nacceptance_cmd = "true"\n',
                encoding="utf-8",
            )
            with self.assertRaises(EnvelopeValidationError):
                load_goal_envelope_toml(bad_paths, base_sha="a" * 40, hook_set_hash="h" * 64)

            bad_bool_tier = tmp / "bad_tier.toml"
            bad_bool_tier.write_text(
                'goal_id = "g1"\nspend_cap_usd = 5.0\nwave_branch = "wave/g1"\n'
                '[[tasks]]\ntask_id = "t1"\ngoal = "Fix"\nallowed_paths = ["a.py"]\ntier = true\nacceptance_cmd = "true"\n',
                encoding="utf-8",
            )
            with self.assertRaises(EnvelopeValidationError):
                load_goal_envelope_toml(bad_bool_tier, base_sha="a" * 40, hook_set_hash="h" * 64)

            bad_bool_hours = tmp / "bad_hours.toml"
            bad_bool_hours.write_text(
                'goal_id = "g1"\nspend_cap_usd = 5.0\nwall_clock_hours = true\nwave_branch = "wave/g1"\n'
                '[[tasks]]\ntask_id = "t1"\ngoal = "Fix"\nallowed_paths = ["a.py"]\nacceptance_cmd = "true"\n',
                encoding="utf-8",
            )
            with self.assertRaises(EnvelopeValidationError):
                load_goal_envelope_toml(bad_bool_hours, base_sha="a" * 40, hook_set_hash="h" * 64)


class RestartEngineTests(unittest.TestCase):
    """Leases, receipts, and author rows for direct run_unattended_loop callers on real git repos."""

    WAVE = "wave/demo-goal"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.repo = self.make_repo("one")
        self.launched: list[str] = []

    def make_repo(self, parent: str) -> Path:
        repo = self.root / parent / "app"
        repo.mkdir(parents=True)
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "test@example.invalid")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "commit", "-q", "--allow-empty", "-m", parent)
        return repo

    def envelope(self, repo: Path | None = None, *tasks: LoopTaskSpec, **changes) -> GoalEnvelope:
        repo = repo or self.repo
        values = {**_make_envelope(tasks or (_make_task(tier=1),)).__dict__, "repo_root": str(repo),
                  "base_sha": _git(repo, "rev-parse", "HEAD"), "project": "app", **changes}
        return GoalEnvelope(**values)

    def commit_on_wave(self, repo: Path, name: str) -> dict[str, str]:
        """Merge an empty candidate commit onto the wave branch without touching the checkout."""
        base = _git(repo, "rev-parse", "HEAD")
        tree = _git(repo, "rev-parse", "HEAD^{tree}")
        listed = _git(repo, "for-each-ref", "--format=%(objectname)", f"refs/heads/{self.WAVE}")
        candidate = _git(repo, "commit-tree", tree, "-p", base, "-m", f"candidate {name}")
        merge = _git(repo, "commit-tree", tree, "-p", listed or base, "-p", candidate, "-m", f"merge {name}")
        _git(repo, "update-ref", f"refs/heads/{self.WAVE}", merge)
        return {"candidate_sha": candidate, "merge_commit_sha": merge, "base_sha": base}

    def run_loop(self, envelope: GoalEnvelope, **overrides) -> dict:
        def worker(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            self.launched.append(task.task_id)
            return {"exit_code": 0, "tree_hash": f"t{len(self.launched)}", "cost_usd": 0.0}

        def merge(task: LoopTaskSpec, branch: str) -> tuple:
            return True, "merged", self.commit_on_wave(Path(envelope.repo_root), task.task_id)

        options = {"worker_fn": worker, "verify_fn": lambda task: {"passed": True},
                   "critic_fn": _approve_critic, "merge_fn": merge, **overrides}
        return run_unattended_loop(self.conn, envelope, **options)

    def hold_lease(self, *, pid: int | None = None, started: str | None = None, **changes) -> None:
        """Another run's lease; by default its owner is this live process."""
        create_loop_run(self.conn, self.envelope())  # creates the tables
        values = {"run_id": "other-run", "goal_id": "other-goal", "repo_root": str(self.repo),
                  "wave_branch": self.WAVE, "now_iso": "2000-01-01T00:00:00Z", **changes}
        self.assertIsNone(acquire_wave_lease(self.conn, **values))
        if pid is not None or started is not None:
            self.conn.execute(
                "UPDATE loop_wave_leases SET pid = COALESCE(?, pid), pid_started_at = COALESCE(?, pid_started_at)",
                (pid, started),
            )
            self.conn.commit()

    def dead_pid(self) -> int:
        proc = subprocess.Popen([sys.executable, "-c", ""])
        proc.wait()
        return proc.pid

    def assert_blocked(self) -> None:
        report = self.run_loop(self.envelope())
        self.assertEqual(report["status"], "blocked_wave_lease", report)
        self.assertIn("other-run (goal other-goal", report["stop_reason"])
        self.assertEqual(self.launched, [])
        self.assertTrue(get_loop_run(self.conn, report["run_id"])["ended_at"])
        self.assertEqual([row["run_id"] for row in self.conn.execute("SELECT run_id FROM loop_wave_leases")],
                         ["other-run"])

    def test_restart_skips_merged_tasks_and_releases_the_lease(self) -> None:
        first = self.run_loop(self.envelope())
        again = self.run_loop(self.envelope())
        self.assertEqual((first["status"], again["status"]), ("completed", "completed"))
        self.assertEqual(again["merged_tasks"], ["t1"])
        self.assertEqual(self.launched, ["t1"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM loop_wave_leases").fetchone()[0], 0)

    def test_legacy_two_tuple_merge_completes_without_a_receipt(self) -> None:
        report = self.run_loop(self.envelope(), merge_fn=lambda task, branch: (True, "merged"))
        self.assertEqual(report["status"], "completed")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM loop_task_merges").fetchone()[0], 0)

    def test_goals_on_one_wave_are_blocked_however_old_the_heartbeat(self) -> None:
        self.hold_lease()  # a live owner whose heartbeat is decades old
        self.assert_blocked()

    def test_unverifiable_owner_is_never_reclaimed(self) -> None:
        self.hold_lease(started="ps:some other start")
        with patch("ocx.loop_engine.process_started_at", return_value=None):
            self.assert_blocked()
        with patch("ocx.loop_engine.os.kill", side_effect=PermissionError("not permitted")):
            self.assert_blocked()

    def test_dead_owner_is_reclaimed_and_its_questions_expire(self) -> None:
        self.hold_lease(pid=self.dead_pid())
        for question_id, run_id in (("q-1", "other-run"), ("q-2", "other-run"), ("q-3", "live-run")):
            create_question(
                self.conn, question_id=question_id, run_id=run_id, project="app", repo_root=self.repo,
                goal_id="other-goal", wave_branch=self.WAVE, task_id="t1", round_num=1, kind="critic_ask",
                recipient_planner="planner-a", question={"summary": "Which option?"},
                now_iso="2000-01-01T00:00:00Z", expires_at="2000-01-01T00:30:00Z",
            )
        answer_question(self.conn, "q-2", "The first.", actor="planner-a", env={}, now_iso="2000-01-01T00:01:00Z")
        self.assertEqual(self.run_loop(self.envelope())["status"], "completed")
        self.assertEqual([(row["question_id"], row["run_id"], row["status"]) for row in list_questions(self.conn)],
                         [("q-1", "other-run", "expired"), ("q-2", "other-run", "answered"), ("q-3", "live-run", "pending")])

    def test_reused_pid_is_reclaimed_without_a_questions_table(self) -> None:
        self.hold_lease(started="ps:some other start")  # this PID is alive, but it is another process
        self.assertEqual(self.run_loop(self.envelope())["status"], "completed")

    def test_process_start_time_is_stable_and_parses_linux_stat(self) -> None:
        own = process_started_at(os.getpid())
        self.assertTrue(own)
        with patch.dict(os.environ, {"TZ": "Asia/Tokyo", "LC_ALL": "de_DE.UTF-8"}):
            self.assertEqual(process_started_at(os.getpid()), own)
        self.assertIsNone(process_started_at(self.dead_pid()))
        fields = " ".join(str(number) for number in range(4, 30))
        with patch("ocx.loop_engine.sys.platform", "linux"), \
                patch("ocx.loop_engine.Path.read_text", return_value=f"7 (odd) name (x) S {fields}"):
            self.assertEqual(process_started_at(7), "proc:22")

    def test_repos_with_the_same_name_do_not_collide(self) -> None:
        twin = self.make_repo("two")
        self.assertEqual(self.run_loop(self.envelope())["status"], "completed")
        self.hold_lease()
        report = self.run_loop(self.envelope(twin))  # same project, goal, wave, and task IDs
        self.assertEqual(report["status"], "completed", report)
        self.assertEqual(self.launched, ["t1", "t1"])
        rows = self.conn.execute("SELECT repo_root, merge_commit_sha FROM loop_task_merges").fetchall()
        self.assertEqual({row["repo_root"]: row["merge_commit_sha"] for row in rows},
                         {str(repo): _git(repo, "rev-parse", self.WAVE) for repo in (self.repo, twin)})

    def test_wave_merge_decision_off_the_wave_branch_is_ignored(self) -> None:
        create_loop_run(self.conn, self.envelope())
        orphan = _git(self.repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "elsewhere")
        self.conn.execute(
            "INSERT INTO decisions (ts, actor, tier, category, project, task_id, summary, undo_cmd) "
            "VALUES ('now', 'a', 'tier_b', 'wave_merge', 'app', 't1', 's', ?)", (f"git revert {orphan}",),
        )
        self.conn.commit()
        self.assertEqual(self.run_loop(self.envelope())["status"], "completed")
        self.assertEqual(self.launched, ["t1"])

    def test_merged_repair_row_does_not_break_completion(self) -> None:
        create_loop_run(self.conn, self.envelope())
        commits = self.commit_on_wave(self.repo, "repair")
        self.conn.execute(
            "INSERT INTO loop_task_merges VALUES ('app', ?, 'demo-goal', ?, 'goal-repair-1', ?, ?, ?, 'spec', 1, "
            "'old-run', '2026-12-01T00:00:00Z')",
            (str(self.repo), self.WAVE, commits["candidate_sha"], commits["merge_commit_sha"], commits["base_sha"]),
        )
        self.conn.commit()
        tasks = (_make_task(tier=1), _make_task("t2", allowed_paths=("src/b.py",), tier=1))
        # One repair plus one of two tasks is not "all tasks", although both counts are two.
        partial = self.run_loop(self.envelope(None, *tasks), verify_fn=lambda t: {"passed": t.task_id == "t1"})
        self.assertEqual(partial["status"], "completed_with_parked", partial)
        for _restart in range(2):
            report = self.run_loop(self.envelope(None, *tasks))
            self.assertEqual(report["status"], "completed", report)
            self.assertEqual(sorted(report["merged_tasks"]), ["goal-repair-1", "t1", "t2"])

        # Once the repair ledger exists, a receipt it does not know fails integrity.
        self.conn.execute("CREATE TABLE loop_goal_repairs (project TEXT, repo_root TEXT, goal_id TEXT, "
                          "wave_branch TEXT, repair_task_id TEXT, spec_sha256 TEXT)")
        self.conn.commit()
        launched = len(self.launched)
        report = self.run_loop(self.envelope(None, *tasks))
        self.assertEqual(report["status"], "failed_wave_integrity")
        self.assertIn("goal-repair-1", report["stop_reason"])
        self.conn.execute("INSERT INTO loop_goal_repairs VALUES ('app', ?, 'demo-goal', ?, 'goal-repair-1', 'spec')",
                          (str(self.repo), self.WAVE))
        self.conn.commit()
        self.assertEqual(self.run_loop(self.envelope(None, *tasks))["status"], "completed")
        self.assertEqual(len(self.launched), launched)

    def test_direct_callers_log_every_failover_author_before_the_worker(self) -> None:
        seen: list[list[tuple[str, str]]] = []

        def worker(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            seen.append([tuple(row) for row in self.conn.execute(
                "SELECT harness, provider FROM loop_task_authors ORDER BY id")])
            if len(seen) == 1:
                return {"exit_code": 1, "stderr": "429 rate limit exceeded", "cost_usd": 0.0}
            return {"exit_code": 0, "tree_hash": "t", "cost_usd": 0.0}

        task = LoopTaskSpec("t1", "Do work", ("src/a.py",), "true", tier=1, executor="unregistered-tool")
        report = self.run_loop(self.envelope(None, task, failover_executors=("claude",)), worker_fn=worker)
        self.assertEqual(report["status"], "completed", report)
        first = ("unregistered-tool", "unknown")
        self.assertEqual(seen, [[first], [first, ("claude", "anthropic")]])

    def test_task_spec_hash_covers_the_contract_and_ignores_path_order(self) -> None:
        task = _make_task(allowed_paths=("a", "b"))
        same = _make_task(allowed_paths=("b", "a"), depends_on=("t0",))
        self.assertEqual(compute_task_spec_sha256(task), compute_task_spec_sha256(same))
        for change in ({"goal": "x"}, {"allowed_paths": ("a",)}, {"acceptance_cmd": "x"}, {"tier": 3}):
            self.assertNotEqual(compute_task_spec_sha256(task),
                                compute_task_spec_sha256(_make_task(**{"allowed_paths": ("a", "b"), **change})))

    def test_restart_tables_are_added_to_an_older_database(self) -> None:
        with contextlib.closing(_make_db()) as old:
            names = ("loop_wave_leases", "loop_wave_bases", "loop_task_merges", "loop_task_authors")
            for name in names:
                old.execute(f"DROP TABLE {name}")
            old.commit()
            list_loop_runs(old)
            present = {row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertLessEqual(set(names), present)


class QuestionLoopTests(unittest.TestCase):
    """Reviewer questions with an owning planner, on one injected clock and a scripted critic."""

    START = datetime(2030, 1, 1, tzinfo=timezone.utc)
    ASK = {"title": "Which store?", "detail": "Both fit.", "action": "ask"}
    BUG = {"title": "Leaked handle", "detail": "Never closed.", "action": "fix"}

    def setUp(self) -> None:
        self.conn = _make_db()
        self.addCleanup(self.conn.close)
        self.now = 0.0
        self.sleeps: list[float] = []
        self.on_sleep: list = []  # one callable per sleep, run after the clock moved
        self.delivered: list[str] = []
        self.launches: list[tuple[str, int, str]] = []
        self.verdicts: dict[str, list[dict]] = {}

    def stamp(self) -> str:
        return (self.START + timedelta(seconds=self.now)).isoformat()

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep:
            self.on_sleep.pop(0)()

    def deliver(self, conn: sqlite3.Connection, question_id: str) -> tuple[bool, object]:
        self.delivered.append(question_id)
        return True, {"queued": True}

    def answer(self, question_id: str | None = None, text: str = "Use the file store.") -> None:
        answer_question(self.conn, question_id or self.delivered[-1], text, actor="planner-a", env={},
                        now_iso=self.stamp())

    def answer_at_once(self, conn: sqlite3.Connection, question_id: str) -> tuple[bool, object]:
        self.delivered.append(question_id)
        self.answer(question_id)
        return True, {}

    def ask(self, *blockers: dict) -> dict:
        return {"verdict": "changes_requested", "blockers": [self.ASK, *blockers], "ask_findings": [self.ASK],
                "summary": "Needs a decision", "cost_usd": 0.0}

    def reject(self) -> dict:
        return {"verdict": "changes_requested", "blockers": [self.BUG], "summary": "Defect", "cost_usd": 0.0}

    def envelope(self, *tasks: LoopTaskSpec, **changes) -> GoalEnvelope:
        return replace(_make_envelope(tasks or None), **{"owner_planner": "planner-a", **changes})

    def three_tasks(self) -> tuple[LoopTaskSpec, ...]:
        return (_make_task("t1"), _make_task("t_dep", allowed_paths=("src/dep.py",), depends_on=("t1",)),
                _make_task("t2", allowed_paths=("src/b.py",)))

    def run_loop(self, envelope: GoalEnvelope, **options) -> dict:
        def worker(task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict:
            self.launches.append((task.task_id, round_num, feedback or ""))
            return {"exit_code": 0, "tree_hash": f"h{len(self.launches)}", "cost_usd": 0.0}

        def critic(task: LoopTaskSpec, round_num: int) -> dict:
            script = self.verdicts.get(task.task_id)
            return script.pop(0) if script else _approve_critic(task, round_num)

        values = {
            "run_id": "run-1", "worker_fn": worker, "critic_fn": critic, "verify_fn": lambda task: {"passed": True},
            "merge_fn": lambda task, branch: (True, "merged"), "clock": lambda: self.now, "now_iso_fn": self.stamp,
            "deliver_question_fn": self.deliver, "sleep_fn": self.sleep, **options,
        }
        return run_unattended_loop(self.conn, envelope, **values)

    def statuses(self) -> list[str]:
        return [row["status"] for row in list_questions(self.conn)]

    def test_other_tasks_run_while_one_waits_for_its_answer(self) -> None:
        self.verdicts["t1"] = [self.ask(self.BUG)]
        self.on_sleep = [lambda: self.assertEqual([t for t, _, _ in self.launches], ["t1", "t2"]), self.answer]
        report = self.run_loop(self.envelope(*self.three_tasks()))
        self.assertEqual(report["status"], "completed", report)
        self.assertEqual(report["merged_tasks"], ["t2", "t1", "t_dep"])
        self.assertEqual([(task, num) for task, num, _ in self.launches],
                         [("t1", 1), ("t2", 1), ("t1", 1), ("t_dep", 1)])
        self.assertEqual(len(self.sleeps), 2)
        self.assertEqual(report["elapsed_active_sec"], sum(self.sleeps), "waiting is active wall-clock time")
        question, = list_questions(self.conn)
        self.assertEqual(
            {key: question[key] for key in ("run_id", "project", "goal_id", "wave_branch", "task_id", "round_num",
                                            "kind", "recipient_planner", "expires_at")},
            {"run_id": "run-1", "project": "demo-repo", "goal_id": "demo-goal", "wave_branch": "wave/demo-goal",
             "task_id": "t1", "round_num": 1, "kind": "critic_ask", "recipient_planner": "planner-a",
             "expires_at": "2030-01-01T00:30:00Z"},
        )
        payload = json.loads(question["question_json"])
        self.assertEqual((payload["ask_findings"], payload["blockers"]), ([self.ASK], [self.BUG]))
        resumed = self.launches[2][2]
        for text in ("Use the file store.", "planner-a", question["question_id"], "Which store?", "Leaked handle"):
            self.assertIn(text, resumed)
        for other in (self.launches[1][2], self.launches[3][2]):
            self.assertEqual(other, "", "a ruling never reaches a sibling task")

    def test_an_answered_ask_costs_no_fix_round_and_rulings_stay(self) -> None:
        self.verdicts["t1"] = [self.ask(), self.reject()]
        report = self.run_loop(self.envelope(), deliver_question_fn=self.answer_at_once)
        self.assertEqual(report["status"], "completed", report)
        self.assertEqual([num for _, num, _ in self.launches], [1, 1, 2])
        self.assertEqual(self.sleeps, [])
        final = self.launches[2][2]
        self.assertIn("Leaked handle", final)
        self.assertEqual(final.count("Use the file store."), 1)
        self.assertEqual([b for b in report["breakers"] if b["tripped"]], [])

    def test_refused_delivery_parks_without_waiting_and_spares_other_questions(self) -> None:
        self.verdicts = {"t1": [self.ask()], "t2": [self.ask()]}

        def deliver(conn, question_id):
            question, = [row for row in list_questions(conn) if row["question_id"] == question_id]
            if question["task_id"] == "t2":
                return False, "recipient_not_registered"
            return self.deliver(conn, question_id)

        self.on_sleep = [self.answer]
        report = self.run_loop(self.envelope(*self.three_tasks()), deliver_question_fn=deliver)
        self.assertEqual(report["parked_tasks"], {"t2": "critic_ask_human_delivery_refused: recipient_not_registered"})
        self.assertEqual(report["merged_tasks"], ["t1", "t_dep"])
        self.assertCountEqual(self.statuses(), ["answered", "cancelled"])

        for deliver in (lambda conn, qid: (False, "recipient_not_registered"), lambda conn, qid: 1 / 0):
            self.sleeps.clear()
            self.verdicts = {"t1": [self.ask()]}
            report = self.run_loop(self.envelope(goal_id="refused"), run_id=None, deliver_question_fn=deliver)
            self.assertRegex(report["parked_tasks"]["t1"],
                             "^critic_ask_human_delivery_refused: (recipient_not_registered|ZeroDivisionError)")
            self.assertEqual(self.sleeps, [])

    def test_timeout_parks_only_the_task_and_its_dependents(self) -> None:
        self.verdicts["t1"] = [self.ask()]
        report = self.run_loop(
            self.envelope(*self.three_tasks(), question_timeout_sec=150.0, max_consecutive_failures=1),
            poll_interval_sec=600.0,
        )
        self.assertEqual(report["status"], "completed_with_parked", report)
        self.assertEqual(report["parked_tasks"], {"t1": "critic_ask_human_timeout"})
        self.assertEqual(report["skipped_tasks"], {"t_dep": "blocked_by_dependency:t1"})
        self.assertEqual(report["merged_tasks"], ["t2"])
        self.assertEqual(report["consecutive_failures"], 0)
        self.assertEqual(self.sleeps, [60.0, 60.0, 30.0], "steps stop at 60 s and at the deadline")
        self.assertEqual(self.statuses(), ["expired"])

    def test_a_deadline_late_in_a_second_never_shortens_the_wait(self) -> None:
        self.now = 14 * 3600 + 0.99
        self.assertEqual(self.stamp(), "2030-01-01T14:00:00.990000+00:00")
        self.verdicts["t1"] = [self.ask()]
        results = []

        def deliver(conn, question_id):
            self.now += 0.05  # the real inbox delivery reads the clock at 14:00:01.040
            results.append(deliver_question_to_planner(
                conn, question_id, profile="test", config=OcxConfig(), env={},
                now_fn=lambda: datetime.fromisoformat(self.stamp()).timestamp(),
            ))
            return results[-1]

        report = self.run_loop(self.envelope(question_timeout_sec=1.0), deliver_question_fn=deliver)
        self.assertTrue(results[0][0], results)
        self.assertEqual(list_questions(self.conn)[0]["expires_at"], "2030-01-01T14:00:02Z")
        self.assertEqual(report["parked_tasks"], {"t1": "critic_ask_human_timeout"})
        self.assertAlmostEqual(sum(self.sleeps), 0.96, places=3, msg="it waits until 14:00:02, not less")

    def test_a_question_cancelled_elsewhere_parks_its_task(self) -> None:
        self.verdicts["t1"] = [self.ask()]
        self.on_sleep = [lambda: cancel_pending_questions(self.conn, run_id="run-1", now_iso=self.stamp())]
        report = self.run_loop(self.envelope())
        self.assertEqual(report["parked_tasks"], {"t1": "critic_ask_human_cancelled"})
        self.assertEqual(report["consecutive_failures"], 0)

    def test_every_hard_stop_ends_the_wait_and_cancels_the_question(self) -> None:
        def stop_goal():
            self.conn.execute("INSERT INTO goal_execution_controls (goal_id, state, control_version, updated_at) "
                              "VALUES ('demo-goal', 'stopped', 1, '2030-01-01T00:00:00Z')")
            self.conn.commit()

        hooks = {"hash": "hookhash-v1"}
        cases = (
            ("stopped_manual", {}, {}, lambda: stop_loop_run(self.conn, "run-1", "operator")),
            ("stopped_hook_changed", {}, {"hook_hash_fn": lambda: hooks["hash"]}, lambda: hooks.update(hash="x")),
            ("stopped_wall_clock", {"wall_clock_sec": 100.0}, {"poll_interval_sec": 60.0}, lambda: None),
            ("stopped_goal", {}, {}, stop_goal),
        )
        for status, changes, options, event in cases:
            with self.subTest(status=status):
                self.setUp()
                self.verdicts["t1"] = [self.ask()]
                self.on_sleep = [event]
                report = self.run_loop(self.envelope(**changes), **options)
                self.assertEqual(report["status"], status, report)
                self.assertLessEqual(len(self.sleeps), 2)
                self.assertEqual(len(self.launches), 1)
                self.assertEqual(self.statuses(), ["cancelled"])

    def test_a_stop_wins_over_an_answer_and_a_cap_hit_elsewhere_cancels(self) -> None:
        self.verdicts["t1"] = [self.ask()]
        self.on_sleep = [lambda: (self.answer(), stop_loop_run(self.conn, "run-1", "operator"))]
        self.assertEqual(self.run_loop(self.envelope())["status"], "stopped_manual")
        self.assertEqual(len(self.launches), 1)

        self.setUp()
        self.verdicts = {"t1": [self.ask()], "t2": [{**_approve_critic(None, 1), "cost_usd": 50.0}]}
        report = self.run_loop(self.envelope(*self.three_tasks()))
        self.assertEqual(report["status"], "stopped_spend_cap")
        self.assertEqual((self.sleeps, self.statuses()), ([], ["cancelled"]))

    def test_an_interrupted_wait_leaves_no_open_question(self) -> None:
        self.verdicts["t1"] = [self.ask()]

        def interrupt():
            raise KeyboardInterrupt

        self.on_sleep = [interrupt]
        with self.assertRaises(KeyboardInterrupt):
            self.run_loop(self.envelope())
        self.assertEqual(self.statuses(), ["cancelled"])

    def test_the_third_question_of_a_task_parks_it(self) -> None:
        self.verdicts["t1"] = [self.ask() for _ in range(5)]
        report = self.run_loop(self.envelope(), deliver_question_fn=self.answer_at_once)
        self.assertEqual(report["parked_tasks"], {"t1": "critic_ask_human_qa_cap"})
        self.assertEqual([num for _, num, _ in self.launches], [1, 1, 1])
        self.assertEqual(self.statuses(), ["answered", "answered"])
        self.assertEqual([b for b in report["breakers"] if b["breaker_kind"] == "fix_rounds"], [])

    def test_without_an_owner_an_ask_parks_at_once_and_stores_nothing(self) -> None:
        for owner in (None, "  "):
            with self.subTest(owner=owner):
                self.verdicts["t1"] = [self.ask()]
                report = self.run_loop(self.envelope(owner_planner=owner), run_id=None)
                self.assertEqual(report["parked_tasks"], {"t1": "critic_ask_human"})
                self.assertEqual(report["consecutive_failures"], 1)
        self.assertEqual((self.sleeps, self.delivered, self.statuses()), ([], [], []))

    def test_a_restart_keeps_the_ruling_and_its_blockers_in_scope(self) -> None:
        scope = {"project": "demo-repo", "repo_root": "/tmp/demo-repo", "goal_id": "demo-goal",
                 "wave_branch": "wave/demo-goal", "task_id": "t1"}
        for key, other in (("repo_root", "/tmp/other"), ("goal_id", "other"), ("wave_branch", "wave/other"),
                           ("task_id", "t9"), ("project", "other")):
            row = create_question(
                self.conn, run_id="old", round_num=1, kind="critic_ask", recipient_planner="planner-a",
                question={"summary": "?"}, now_iso=self.stamp(), expires_at="2030-01-01T01:00:00Z",
                **{**scope, key: other},
            )
            self.answer(row["question_id"], f"LEAK from another {key}")
        self.verdicts["t1"] = [self.ask(self.BUG)]
        self.on_sleep = [lambda: (self.answer(), stop_loop_run(self.conn, "run-1", "operator"))]
        self.assertEqual(self.run_loop(self.envelope())["status"], "stopped_manual")
        report = self.run_loop(self.envelope(), run_id="run-2")
        self.assertEqual(report["status"], "completed", report)
        self.assertEqual(len(self.launches), 2)
        task_id, round_num, feedback = self.launches[1]
        self.assertEqual((task_id, round_num), ("t1", 1))
        self.assertIn("Use the file store.", feedback)
        self.assertIn("Leaked handle", feedback)
        self.assertNotIn("LEAK", feedback)

    def test_question_fields_load_and_validate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "goal.toml"
            task = '[[tasks]]\ntask_id = "t1"\ngoal = "g"\nacceptance_cmd = "true"\nallowed_paths = ["a.py"]\n'
            for head, expected in (
                ("spend_cap_usd = 1\n", (None, 1800.0)),
                ('spend_cap_usd = 1\nowner_planner = " "\n', (None, 1800.0)),
                ('spend_cap_usd = 1\nowner_planner = "p"\nquestion_timeout_sec = 5\n', ("p", 5.0)),
                ('[goal]\nowner_planner = "p"\n[limits]\nspend_cap_usd = 1\nquestion_timeout_sec = 7.5\n', ("p", 7.5)),
            ):
                path.write_text(head + task, encoding="utf-8")
                loaded = load_goal_envelope_toml(path, base_sha="abc", hook_set_hash="h")
                self.assertEqual((loaded.owner_planner, loaded.question_timeout_sec), expected)
        for bad in ({"question_timeout_sec": 0}, {"question_timeout_sec": math.inf}, {"question_timeout_sec": True},
                    {"owner_planner": 7}):
            with self.subTest(bad=bad), self.assertRaises(EnvelopeValidationError):
                validate_goal_envelope(self.envelope(**bad))


class AnsweredAskRoundTests(unittest.TestCase):
    """An answered ask gives its critic round back; everything else still counts."""

    @staticmethod
    def row(round_num: int, verdict: str = "changes_requested", **extra) -> dict:
        return {"round_num": round_num, "verdict": verdict, "findings_json": "[]", **extra}

    def test_both_round_counters(self) -> None:
        answered = {"ask_answered": True}
        for rows, expected in (
            ([self.row(1)], 2),  # an ask without an answer is an ordinary spent round
            ([self.row(1, **answered)], 1),
            ([self.row(1, **answered), self.row(1)], 2),
            ([self.row(1, **answered), self.row(1), self.row(2, "approve")], 3),
            ([self.row(1), self.row(2, **answered), self.row(2, **answered)], 2),
            ([self.row(3, **answered)], 3),  # its earlier rows were superseded: rounds 1 and 2 stay spent
            ([self.row(1, **answered), self.row(1, "error")], 1),
        ):
            with self.subTest(rows=rows):
                self.assertEqual(next_effective_round(rows), expected)
                self.assertEqual(next_governed_round(rows), expected)
        self.assertEqual(next_governed_round([self.row(1, **answered)], completed_rounds=2), 3)

    def test_ask_reviews_are_recognised_by_their_findings(self) -> None:
        ask = json.dumps([{"action": "fix"}, {"action": "ask"}])
        self.assertTrue(is_ask_review({"findings_json": ask}))
        for other in ('[{"action": "fix"}]', "[]", "not json", None, '{"action": "ask"}'):
            self.assertFalse(is_ask_review({"findings_json": other}), other)


if __name__ == "__main__":
    unittest.main()
