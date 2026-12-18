"""16-D honest evidence: request traces, provider independence, diagnosis replay, reconciliation.

Every test is hermetic: a temporary HOME and ledger, no live pane, no network. Provider
identity comes from the real receipt producer (run_critic_review + review_identity_payload +
the CLI's atomic receipt writer), never from hand-built identity dicts.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ocx.cli import _write_receipt_atomic
from ocx.critic import review_identity_payload, run_critic_review
from ocx.outcomes import (
    build_request_trace, evidence_report_from_ledger, evaluate_diagnosis_observations, evaluate_provider_independence,
    load_diagnosis_events, reconcile_evidence_report, score_delegation_overlap,
)
from ocx.state_machine import TaskStateMachine
from tests.test_provider_identity import (
    AIDER, AIDER_PINNED_OPENAI, DIFF, GIT_ENV, NOW, managed_task, verdict_json,
)
from tests._pitloop_shim import install_pitloop_shim_for_module

REPO = Path(__file__).resolve().parents[1]

def setUpModule() -> None:
    install_pitloop_shim_for_module()


def ev(request_id, stage, **fields):
    return {"request_id": request_id, "stage": stage, **fields}


def request(request_id, *, mode="ordinary", task="t1", depends=(), eligible=True, start=None, end=None,
            selected=None, observed=None, full=True):
    """Persisted-event shaped records for one request."""
    out = [ev(request_id, "choice", mode=mode, task_id=task, depends_on=list(depends), eligible=eligible,
              selected=selected or {})]
    if start is not None or end is not None:
        out.append(ev(request_id, "execution", job_id="job-" + request_id, started_at=start,
                      completed_at=end, observed=observed or {}))
    if full:
        out += [ev(request_id, "response", ok=True), ev(request_id, "decision", action="merge"),
                ev(request_id, "outcome", success=True)]
    return out


class RequestTraceTests(unittest.TestCase):
    def test_shared_request_id_links_every_stage(self) -> None:
        sel = {"harness": "claude", "model": "m1", "provider": "anthropic", "runtime": "pane", "role": "worker"}
        obs = {"harness": "claude", "model": "m1", "provider": "anthropic", "runtime": "pane", "role": "worker"}
        traces = build_request_trace(request("r1", start=10, end=20, selected=sel, observed=obs))
        trace = traces["r1"]
        self.assertTrue(trace["linked"])
        self.assertEqual(trace["missing_stages"], [])
        self.assertEqual(trace["selected"], sel)
        self.assertEqual(trace["observed"], obs)
        self.assertEqual(trace["job_id"], "job-r1")

    def test_unrecorded_identity_stays_unknown_never_defaulted(self) -> None:
        trace = build_request_trace(request("r1", start=1, end=2, selected={"harness": "claude", "model": ""},
                                            observed={"provider": "unknown"}))["r1"]
        self.assertEqual(trace["selected"]["harness"], "claude")
        for name in ("model", "provider", "runtime", "role"):
            self.assertEqual(trace["selected"][name], "unknown")
        self.assertEqual(set(trace["observed"].values()), {"unknown"})

    def test_missing_stage_or_interval_is_not_linked_and_not_invented(self) -> None:
        trace = build_request_trace(request("r1", full=False))["r1"]
        self.assertFalse(trace["linked"])
        self.assertIn("execution", trace["missing_stages"])
        self.assertIsNone(trace["started_at"])
        self.assertEqual(trace["job_id"], "unknown")

    def test_events_without_a_request_id_are_never_linked(self) -> None:
        self.assertEqual(build_request_trace([{"stage": "choice", "mode": "ordinary"},
                                              ev("", "choice"), ev("r", "bogus")]), {})

    def test_reversed_interval_is_invalid(self) -> None:
        trace = build_request_trace(request("r1", start=20, end=10))["r1"]
        self.assertFalse(trace["interval_valid"])


class OverlapScoringTests(unittest.TestCase):
    def score(self, *groups):
        return score_delegation_overlap(build_request_trace([e for g in groups for e in g]))

    def test_independent_ordinary_overlap_earns_credit(self) -> None:
        score = self.score(request("a", task="ta", start=0, end=10), request("b", task="tb", start=5, end=15))
        self.assertEqual(score["ordinary_overlap_credit"], 1)
        self.assertEqual(score["ordinary_overlaps"], [["a", "b"]])
        self.assertEqual(score["forced_only"], [])
        self.assertEqual(score["missed_ordinary_delegations"], 0)

    def test_serial_independent_runs_earn_no_credit(self) -> None:
        score = self.score(request("a", task="ta", start=0, end=10), request("b", task="tb", start=10, end=15))
        self.assertEqual(score["ordinary_overlap_credit"], 0)

    def test_forced_runs_never_earn_ordinary_credit(self) -> None:
        score = self.score(request("a", mode="forced", task="ta", start=0, end=10),
                           request("b", mode="forced", task="tb", start=5, end=15))
        self.assertEqual(score["ordinary_overlap_credit"], 0)
        self.assertEqual(score["forced_only"], ["a", "b"])
        self.assertEqual(score["forced_success"], 2)

    def test_forced_overlapping_an_ordinary_run_gives_the_ordinary_run_nothing(self) -> None:
        score = self.score(request("a", mode="forced", task="ta", start=0, end=10),
                           request("b", task="tb", start=5, end=15))
        self.assertEqual(score["ordinary_overlap_credit"], 0)

    def test_a10_forced_success_with_missed_ordinary_delegation_earns_zero(self) -> None:
        score = self.score(
            request("forced-1", mode="forced", task="tf", start=0, end=10),
            request("ordinary-1", task="to", full=False),  # eligible, planner never delegated
        )
        self.assertEqual(score["forced_success"], 1)
        self.assertEqual(score["ordinary_overlap_credit"], 0)
        self.assertGreaterEqual(score["missed_ordinary_delegations"], 1)
        self.assertEqual(score["missed_ordinary_request_ids"], ["ordinary-1"])

    def test_ineligible_ordinary_request_is_not_a_missed_delegation(self) -> None:
        score = self.score(request("a", task="ta", eligible=False, full=False))
        self.assertEqual(score["missed_ordinary_delegations"], 0)

    def test_dependent_task_does_not_count_as_overlap(self) -> None:
        score = self.score(request("a", task="ta", start=0, end=10),
                           request("b", task="tb", depends=["ta"], start=5, end=15))
        self.assertEqual(score["ordinary_overlap_credit"], 0)

    def test_dependency_violation_when_dependent_starts_before_predecessor_finishes(self) -> None:
        score = self.score(request("a", task="ta", start=0, end=10),
                           request("b", task="tb", depends=["ta"], start=5, end=15))
        self.assertEqual(len(score["dependency_violations"]), 1)
        self.assertEqual(score["dependency_violations"][0]["task_id"], "tb")
        self.assertEqual(score["dependency_satisfied"], [])

    def test_dependency_passes_when_dependent_waits_for_predecessor(self) -> None:
        score = self.score(request("a", task="ta", start=0, end=10),
                           request("b", task="tb", depends=["ta"], start=10, end=15))
        self.assertEqual(score["dependency_violations"], [])
        self.assertEqual(len(score["dependency_satisfied"]), 1)

    def test_transitive_dependency_blocks_overlap_credit(self) -> None:
        score = self.score(request("a", task="ta", start=0, end=10),
                           request("b", task="tb", depends=["ta"], start=10, end=12),
                           request("c", task="tc", depends=["tb"], start=11, end=30))
        self.assertEqual(score["ordinary_overlap_credit"], 0)
        self.assertEqual(len(score["dependency_violations"]), 1)

    def test_three_tasks_violated_dependency_earns_no_credit_against_an_independent_task(self) -> None:
        # A [0,10]; B depends on A but starts at 5; independent C [5,15] overlaps both.
        score = self.score(request("a", task="ta", start=0, end=10),
                           request("b", task="tb", depends=["ta"], start=5, end=15),
                           request("c", task="tc", start=5, end=15))
        self.assertEqual(score["ordinary_overlaps"], [["a", "c"]])
        self.assertEqual(score["ordinary_overlap_credit"], 1)
        self.assertEqual(score["excluded_from_overlap"], ["b"])
        self.assertEqual([v["task_id"] for v in score["dependency_violations"]], ["tb"])

    def test_three_tasks_unknown_predecessor_earns_no_credit_against_an_independent_task(self) -> None:
        score = self.score(request("c", task="tc", start=5, end=15),
                           request("d", task="td", depends=["ghost"], start=5, end=15))
        self.assertEqual(score["ordinary_overlap_credit"], 0)
        self.assertEqual(score["excluded_from_overlap"], ["d"])
        self.assertEqual(len(score["dependency_unverifiable"]), 1)
        # With a second independent task the pool still credits only the independent pair.
        score = self.score(request("a", task="ta", start=0, end=10), request("c", task="tc", start=5, end=15),
                           request("d", task="td", depends=["ghost"], start=5, end=15))
        self.assertEqual(score["ordinary_overlaps"], [["a", "c"]])

    def test_predecessor_without_an_interval_makes_the_dependent_unverifiable(self) -> None:
        score = self.score(request("a", task="ta", full=False), request("b", task="tb", depends=["ta"], start=5, end=9),
                           request("c", task="tc", start=6, end=8))
        self.assertEqual(score["ordinary_overlap_credit"], 0)
        self.assertEqual(score["excluded_from_overlap"], ["b"])

    def test_satisfied_dependent_still_earns_credit_with_an_independent_task(self) -> None:
        score = self.score(request("a", task="ta", start=0, end=10),
                           request("b", task="tb", depends=["ta"], start=10, end=20),
                           request("c", task="tc", start=12, end=18))
        self.assertEqual(score["ordinary_overlaps"], [["b", "c"]])
        self.assertEqual(score["excluded_from_overlap"], [])

    def test_unknown_predecessor_is_unverifiable_not_passing(self) -> None:
        score = self.score(request("b", task="tb", depends=["ghost"], start=5, end=15))
        self.assertEqual(score["dependency_satisfied"], [])
        self.assertEqual(len(score["dependency_unverifiable"]), 1)


# ------------------------------------------------------------------ producer-written receipts


class _ReceiptCase(unittest.TestCase):
    """A temp HOME so harness discovery never reads the real machine (as test_provider_identity)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        (self.tmp / "home").mkdir()
        patch = mock.patch.dict(os.environ, {
            **GIT_ENV, "HOME": str(self.tmp / "home"), "CODEX_HOME": str(self.tmp / "home" / ".codex"),
            "PITLOOP_PROFILES_PATH": str(self.tmp / "no-profiles.toml"),
            "OCX_MODELS_PATH": str(self.tmp / "no-models.toml"),
        })
        patch.start()
        self.addCleanup(patch.stop)
        for key in ("PITLOOP_PROFILE", "OCX_CONFIG_PATH", "PITLOOP_HARNESS_DIR", "PITLOOP_AUTO_MW"):
            os.environ.pop(key, None)
        self.count = 0

    def receipt(self, task, *, custom=AIDER, reviewer="codex", model=None, runner=None, enforce=False):
        """Run the real critic, build the real identity block, write it with the real receipt writer."""
        runner = runner or mock.Mock(return_value=subprocess.CompletedProcess([], 0, verdict_json(), ""))
        report = run_critic_review(
            task, base_sha="a" * 40, head_sha="b" * 40, diff_text=DIFF, round_num=1, runner=runner,
            load_base_rules=False, custom_harnesses=custom, available_fn=lambda exe: True, now_iso=NOW,
            reviewer=reviewer, model=model, enforce_opposite_vendor=enforce,
        )
        identity = review_identity_payload(
            report, author_executor=task.executor, author_model=task.model or None, custom_harnesses=custom,
            enforce_opposite_vendor=enforce, require_coverage=False,
        )
        self.count += 1
        path = self.tmp / f"receipt-{self.count}.json"
        _write_receipt_atomic(path, project=task.project, task_id=task.task_id, tier=task.tier,
                              section="review", section_payload={"verdict": report.verdict, **identity})
        return path, report

    def fallback_runner(self, executed_model: str):
        def runner(command, **_kwargs):
            if "--model" in command:
                return subprocess.CompletedProcess(command, 1, "", "Error: model not found: gpt-6.1-sol")
            return subprocess.CompletedProcess(command, 0, json.dumps(
                {"model": executed_model, "response": verdict_json()}), "")
        return runner


class ProviderIndependenceTests(_ReceiptCase):
    def test_opposite_providers_in_a_real_receipt_are_independent(self) -> None:
        path, _ = self.receipt(managed_task(), reviewer="codex")
        result = evaluate_provider_independence(path)
        self.assertEqual(result["author_provider"], "anthropic")
        self.assertEqual(result["reviewer_provider"], "openai")
        self.assertTrue(result["independent"])
        self.assertEqual(result["status"], "independent")

    def test_same_provider_behind_two_harness_names_is_not_independent(self) -> None:
        # Author runs sonnet through aider; the reviewer is the claude CLI: two tools, one provider.
        path, _ = self.receipt(managed_task(executor="aider", model="sonnet"), reviewer="claude")
        result = evaluate_provider_independence(path)
        self.assertNotEqual(result["author_harness"], result["reviewer_harness"])
        self.assertEqual(result["author_provider"], result["reviewer_provider"])
        self.assertFalse(result["independent"])
        self.assertEqual(result["status"], "same_provider")

    def test_same_provider_on_a_second_harness_pair(self) -> None:
        path, _ = self.receipt(managed_task(executor="codex", model="gpt-6.1-sol"), reviewer="aider",
                               model="gpt-6.1-mini", custom=AIDER)
        result = evaluate_provider_independence(path)
        self.assertEqual((result["author_provider"], result["reviewer_provider"]), ("openai", "openai"))
        self.assertFalse(result["independent"])

    def test_unknown_executed_provider_never_earns_independence(self) -> None:
        path, _ = self.receipt(managed_task(), reviewer="aider", model="my-custom-endpoint")
        result = evaluate_provider_independence(path)
        self.assertEqual(result["reviewer_provider"], "unknown")
        self.assertFalse(result["independent"])
        self.assertEqual(result["status"], "unknown")

    def test_unknown_author_provider_never_earns_independence(self) -> None:
        path, _ = self.receipt(managed_task(executor="aider", model="my-custom-endpoint"), reviewer="codex")
        result = evaluate_provider_independence(path)
        self.assertEqual(result["author_provider"], "unknown")
        self.assertFalse(result["independent"])
        self.assertEqual(result["status"], "unknown")

    def test_receipt_without_identity_fields_is_unknown(self) -> None:
        for receipt in ({}, {"review": {"verdict": "approve"}}, "not json", self.tmp / "missing.json"):
            result = evaluate_provider_independence(receipt)
            self.assertFalse(result["independent"])
            self.assertEqual(result["status"], "unknown")

    def test_requested_name_alone_cannot_earn_independence(self) -> None:
        path, _ = self.receipt(managed_task(), reviewer="codex")
        data = json.loads(path.read_text())
        data["review"]["reviewer_executed_model"] = None
        self.assertEqual(evaluate_provider_independence(data)["status"], "unknown")
        data["review"]["reviewer_executed_model"] = "unknown"
        self.assertFalse(evaluate_provider_independence(data)["independent"])

    def test_fallback_onto_the_opposite_provider_is_independent_and_records_both_models(self) -> None:
        path, report = self.receipt(
            managed_task(), reviewer="aider", model="gpt-6.1-sol", enforce=True, custom=AIDER_PINNED_OPENAI,
            runner=self.fallback_runner("gpt-6.1-mini"),
        )
        self.assertEqual(report.verdict, "approve")
        result = evaluate_provider_independence(path)
        self.assertTrue(result["independent"])
        self.assertTrue(result["fallback_used"])
        self.assertEqual(result["reviewer_requested_model"], "gpt-6.1-sol")
        self.assertEqual(result["reviewer_executed_model"], "gpt-6.1-mini")
        self.assertEqual(result["reviewer_provider"], "openai")
        self.assertTrue(result["fallback_reason"])

    def test_fallback_onto_the_authors_provider_is_not_independent(self) -> None:
        # Without the refuse policy the receipt still records where the review really ran.
        path, _ = self.receipt(managed_task(), reviewer="aider", model="gpt-6.1-sol",
                               runner=self.fallback_runner("claude-sonnet-5-5"))
        result = evaluate_provider_independence(path)
        self.assertEqual(result["reviewer_requested_model"], "gpt-6.1-sol")
        self.assertEqual(result["reviewer_provider"], "anthropic")
        self.assertFalse(result["independent"])
        self.assertEqual(result["status"], "same_provider")

    def test_evaluation_does_not_modify_the_receipt(self) -> None:
        path, _ = self.receipt(managed_task(), reviewer="codex")
        before = path.read_bytes()
        evaluate_provider_independence(path)
        self.assertEqual(path.read_bytes(), before)


# ------------------------------------------------------------------ Window 1 diagnosis replay


def review(round_num, verdict="changes_requested", **extra):
    return {"kind": "review", "round_num": round_num, "verdict": verdict, **extra}


class DiagnosisTests(unittest.TestCase):
    def test_window_1_replay_is_zero_diagnoses(self) -> None:
        events = [review(1), {"kind": "queue_rollback"}, {"kind": "queue_rollback"}, {"kind": "queue_rollback"},
                  review(2, override_reason="planner accepted"), {"kind": "override"}]
        result = evaluate_diagnosis_observations(events)
        self.assertEqual(result["substantive_rejections"], 1)
        self.assertEqual(result["diagnoses"], 0)
        self.assertEqual(result["ignored"], {"queue_rollbacks": 3, "overrides": 2, "infra_errors": 0})

    def test_two_distinct_consecutive_rejections_open_one_diagnosis(self) -> None:
        result = evaluate_diagnosis_observations([review(1), review(2)])
        self.assertEqual(result["substantive_rejections"], 2)
        self.assertEqual(result["diagnoses"], 1)
        self.assertEqual(result["observations"], [{"after_round": 2, "consecutive_rejections": 2}])

    def test_rollbacks_between_rejections_do_not_break_or_inflate_the_streak(self) -> None:
        result = evaluate_diagnosis_observations([review(1), {"kind": "queue_rollback"}, review(2)])
        self.assertEqual((result["substantive_rejections"], result["diagnoses"]), (2, 1))

    def test_a_repeated_row_for_one_round_is_one_rejection(self) -> None:
        result = evaluate_diagnosis_observations([review(1), review(1)])
        self.assertEqual((result["substantive_rejections"], result["diagnoses"]), (1, 0))

    def test_infra_errors_are_not_rejections(self) -> None:
        result = evaluate_diagnosis_observations([review(1, "error"), {"kind": "infra_error"}, review(2)])
        self.assertEqual((result["substantive_rejections"], result["diagnoses"]), (1, 0))
        self.assertEqual(result["ignored"]["infra_errors"], 2)

    def test_an_approve_ends_the_streak(self) -> None:
        result = evaluate_diagnosis_observations([review(1), review(2, "approve"), review(3)])
        self.assertEqual((result["substantive_rejections"], result["diagnoses"]), (2, 0))

    def test_observer_on_and_off_give_identical_verdict_budget_and_launches(self) -> None:
        state = {"verdict": {"state": "needs_you", "round": 2}, "budget": {"rounds_left": 1, "spend_usd": 0.5},
                 "launches": ["claude:t1:r1", "codex:t1:r2"]}
        before = copy.deepcopy(state)
        events = [review(1), review(2)]
        on = evaluate_diagnosis_observations(events, observer_enabled=True, **state)
        off = evaluate_diagnosis_observations(events, observer_enabled=False, **state)
        for key in ("verdict", "budget", "launches"):
            self.assertEqual(on[key], off[key])
            self.assertEqual(on[key], before[key])
        self.assertEqual((on["diagnoses"], off["diagnoses"]), (1, 0))  # only the observation differs
        self.assertEqual(state, before)  # the observer never mutates its inputs

    def test_rejection_history_survives_a_real_contract_amendment_in_the_same_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            machine = TaskStateMachine(home / "ledger.db", home / "state.json")
            conn = machine.connection
            conn.execute(
                "INSERT INTO tasks (project, task_id, repo_root, branch, base_ref, goal, state, created_at, updated_at)"
                " VALUES ('repo','t1','/x','pitloop/t1','main','g','reviewing',?,?)", (NOW, NOW))
            conn.commit()

            def reject(round_num, attempt=1, pending=0):
                conn.execute(
                    "INSERT INTO critic_reviews (project, task_id, round_num, reviewer, model, base_sha, head_sha, "
                    "verdict, summary, created_at, attempt_id, pending) VALUES "
                    "('repo','t1',?,'codex','m','b','h','changes_requested','s',?,?,?)",
                    (round_num, NOW, attempt, pending))
                conn.commit()

            reject(1)
            machine.amend_task_contract("repo", "t1", reason="widen scope", acceptance_cmd="true")
            superseded = conn.execute("SELECT superseded FROM critic_reviews WHERE round_num = 1").fetchone()[0]
            self.assertEqual(superseded, 1)  # the real amend path retired the round-1 row
            attempt = conn.execute("SELECT attempt_id FROM tasks WHERE task_id = 't1'").fetchone()[0]
            self.assertEqual(attempt, 1)  # ... without a new attempt
            self.assertEqual(evaluate_diagnosis_observations(load_diagnosis_events(conn, "repo", "t1"))["diagnoses"], 0)
            reject(2)
            result = evaluate_diagnosis_observations(load_diagnosis_events(conn, "repo", "t1"))
            self.assertEqual(result["substantive_rejections"], 2)
            self.assertEqual(result["diagnoses"], 1)
            # Attempt boundary and publication checks still hold.
            reject(3, attempt=2)
            reject(4, pending=1)
            again = evaluate_diagnosis_observations(load_diagnosis_events(conn, "repo", "t1"))
            self.assertEqual(again["substantive_rejections"], 2)
            other = evaluate_diagnosis_observations(load_diagnosis_events(conn, "repo", "t1", attempt_id=2))
            self.assertEqual(other["substantive_rejections"], 1)
            conn.close()

    def test_replay_from_a_persisted_ledger_matches_the_pure_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ledger.db"
            TaskStateMachine(db, Path(tmp) / "state.json").connection.close()
            conn = sqlite3.connect(db)
            row = ("repo", "t1", 0, "codex", "m", "b", "h", "changes_requested", "s", NOW)
            for round_num in (1,):
                conn.execute(
                    "INSERT INTO critic_reviews (project, task_id, round_num, reviewer, model, base_sha, head_sha, "
                    "verdict, summary, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (row[0], row[1], round_num, *row[3:]))
            for reason in ("merge rollback restored main", "rollback again", "queue rollback #3"):
                conn.execute("INSERT INTO task_events (project, task_id, from_state, to_state, source, reason, created_at)"
                             " VALUES ('repo','t1','ready_to_merge','needs_you','queue:merge',?,?)", (reason, NOW))
            conn.execute(
                "INSERT INTO critic_reviews (project, task_id, round_num, reviewer, model, base_sha, head_sha, "
                "verdict, summary, override_reason, created_at) VALUES ('repo','t1',2,'codex','m','b','h',"
                "'changes_requested','s','planner override',?)", (NOW,))
            conn.commit()
            events = load_diagnosis_events(conn, "repo", "t1")
            conn.close()
        result = evaluate_diagnosis_observations(events)
        self.assertEqual(result["substantive_rejections"], 1)
        self.assertEqual(result["diagnoses"], 0)
        self.assertEqual(result["ignored"]["queue_rollbacks"], 3)
        self.assertEqual(result["ignored"]["overrides"], 1)


# ------------------------------------------------------------------ reconciliation + read-only CLI


def outcome(disposition):
    return {"project": "p", "task_id": disposition, "disposition": disposition,
            "first_round_approval": None, "success": None}


class ReconciliationTests(unittest.TestCase):
    def test_no_organic_live_data_means_effectiveness_unknown_never_a_number(self) -> None:
        for live in (0, None):
            report = reconcile_evidence_report([outcome("verified_pass")], organic_live_count=live,
                                               organic_verified_count=0 if live == 0 else None)
            self.assertEqual(report["effectiveness"], "unknown")
            self.assertNotIn(report["effectiveness"], (0, 0.0, 1, 1.0))

    def test_effectiveness_is_a_ratio_only_with_organic_live_evidence(self) -> None:
        report = reconcile_evidence_report([], organic_live_count=4, organic_verified_count=3)
        self.assertEqual(report["effectiveness"], 0.75)
        self.assertEqual(reconcile_evidence_report([], organic_live_count=4)["effectiveness"], "unknown")

    def test_zero_verified_destination_merges_means_no_ratio(self) -> None:
        for merges in (0, None):
            report = reconcile_evidence_report([outcome("verified_pass")], verified_destination_merges=merges)
            self.assertIsNone(report["merge_ratio"])
            self.assertIsNone(report["verified_merge_ratio"])

    def test_merge_ratio_when_merges_exist(self) -> None:
        report = reconcile_evidence_report([outcome("verified_pass")] * 4, verified_destination_merges=2)
        self.assertEqual(report["merge_ratio"], 0.5)

    def test_unknown_fields_are_kept_across_every_section(self) -> None:
        report = reconcile_evidence_report([])
        self.assertEqual(report["failed_starts"], "unknown")
        self.assertEqual(report["human_event_coverage"], {"recorded": "unknown", "expected": "unknown", "coverage": "unknown"})
        self.assertEqual(set(report["migration_evidence"].values()), {"unknown"})
        self.assertEqual(report["live_claims"], "none")
        self.assertIn("migration_evidence.applied", report["unknown_fields"])

    def test_supplied_sections_are_reported_as_given(self) -> None:
        report = reconcile_evidence_report(
            [outcome("verified_pass"), outcome("terminal_failure")], failed_starts=2,
            migration_evidence={"previews": 3, "applied": 1, "rolled_back": 0},
            human_events_recorded=3, human_events_expected=4)
        self.assertEqual(report["failed_starts"], 2)
        self.assertEqual(report["migration_evidence"]["rolled_back"], 0)
        self.assertEqual(report["migration_evidence"]["recovered"], "unknown")
        self.assertEqual(report["human_event_coverage"]["coverage"], 0.75)
        self.assertEqual(report["scorecard"]["verified_passes"], 1)
        self.assertEqual(report["scorecard"]["failures"], 1)

    def test_a_negative_count_is_unknown_not_accepted(self) -> None:
        self.assertEqual(reconcile_evidence_report([], failed_starts=-1)["failed_starts"], "unknown")


class LedgerReportTests(unittest.TestCase):
    """The report reads a real ledger file read-only; nothing here opens a profile or a live path."""

    def test_report_reads_a_ledger_without_changing_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            db = home / "ledger.db"
            TaskStateMachine(db, home / "state.json").connection.close()
            before = hashlib.sha256(db.read_bytes()).hexdigest()
            names_before = {p.name for p in home.iterdir()}
            report = evidence_report_from_ledger(db)
            self.assertEqual(report["effectiveness"], "unknown")
            self.assertIsNone(report["merge_ratio"])
            self.assertEqual(report["live_claims"], "none")
            self.assertEqual(report["scorecard"]["total_count"], 0)
            self.assertEqual(hashlib.sha256(db.read_bytes()).hexdigest(), before)
            # A mode=ro open of a WAL ledger may create the empty -shm/-wal sidecars; nothing else.
            self.assertLessEqual({p.name for p in home.iterdir()} - names_before, {"ledger.db-wal", "ledger.db-shm"})
            wal = home / "ledger.db-wal"
            self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)

    def test_report_counts_a_persisted_task_and_still_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            db = home / "ledger.db"
            TaskStateMachine(db, home / "state.json").connection.close()
            conn = sqlite3.connect(db)
            conn.execute(
                "INSERT INTO tasks (project, task_id, repo_root, branch, base_ref, goal, state, created_at, updated_at)"
                " VALUES ('repo','t1','/x','pitloop/t1','main','g','queued',?,?)", (NOW, NOW))
            conn.commit()
            conn.close()
            before = hashlib.sha256(db.read_bytes()).hexdigest()
            report = evidence_report_from_ledger(db, project="repo")
            self.assertEqual(report["scorecard"]["total_count"], 1)
            self.assertEqual(report["scorecard"]["pending_count"], 1)
            self.assertEqual(evidence_report_from_ledger(db, project="other")["scorecard"]["total_count"], 0)
            self.assertEqual(hashlib.sha256(db.read_bytes()).hexdigest(), before)

    def test_missing_ledger_reads_as_empty_and_is_not_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "absent.db"
            report = evidence_report_from_ledger(db, failed_starts=0)
            self.assertEqual(report["scorecard"]["total_count"], 0)
            self.assertEqual(report["failed_starts"], 0)
            self.assertFalse(db.exists())

    def test_supplied_figures_pass_through_but_live_claims_stay_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report = evidence_report_from_ledger(Path(tmp) / "none.db", organic_live_count=0,
                                                 verified_destination_merges=0)
            self.assertEqual(report["effectiveness"], "unknown")
            self.assertIsNone(report["verified_merge_ratio"])
            self.assertEqual(report["live_claims"], "none")


def _clean_env(home: Path) -> dict[str, str]:
    return {"HOME": str(home), "PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO / "src"),
            "PITLOOP_DISABLE_PLANNER_NOTIFY": "1", "XDG_CONFIG_HOME": str(home / "cfg"),
            "XDG_DATA_HOME": str(home / "data"), "TMPDIR": str(home)}


class OutcomesCliTests(unittest.TestCase):
    """pitloop outcomes --evidence-report: JSON on stdout, zero ledger writes, nothing invented."""

    def run_cli(self, home: Path, *args: str):
        return subprocess.run([sys.executable, "-B", "-m", "pitloop", *args], cwd=home, env=_clean_env(home),
                              capture_output=True, text=True, timeout=120)

    def test_evidence_report_reads_a_ledger_without_writing_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            db = home / "ledger.db"
            machine = TaskStateMachine(db, home / "state.json")
            machine.connection.execute(
                "INSERT INTO tasks (project, task_id, repo_root, branch, base_ref, goal, state, created_at, updated_at)"
                " VALUES ('repo','t1','/x','pitloop/t1','main','g','queued',?,?)", (NOW, NOW))
            machine.connection.commit()
            machine.connection.close()
            before = (hashlib.sha256(db.read_bytes()).hexdigest(), db.stat().st_size, db.stat().st_mtime_ns)
            names_before = {p.name for p in home.iterdir()}
            done = self.run_cli(home, "--db", str(db), "--state-out", str(home / "state.json"),
                                "outcomes", "--evidence-report", "--json", "--project", "repo",
                                "--logs-dir", str(home / "logs"))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertNotIn("Traceback", done.stderr)
            report = json.loads(done.stdout)
            self.assertEqual(report["effectiveness"], "unknown")
            self.assertIsNone(report["merge_ratio"])
            self.assertIsNone(report["verified_merge_ratio"])
            self.assertEqual(report["failed_starts"], "unknown")
            self.assertEqual(report["human_event_coverage"]["coverage"], "unknown")
            self.assertEqual(report["live_claims"], "none")
            self.assertEqual(report["scorecard"]["total_count"], 1)
            after = (hashlib.sha256(db.read_bytes()).hexdigest(), db.stat().st_size, db.stat().st_mtime_ns)
            self.assertEqual(after, before)
            # A mode=ro open of a WAL ledger may create the empty -shm/-wal sidecars; nothing else.
            extra = {p.name for p in home.iterdir()} - names_before
            self.assertLessEqual(extra, {"ledger.db-wal", "ledger.db-shm"})
            wal = home / "ledger.db-wal"
            self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)
            self.assertFalse((home / "logs").exists())

    def test_empty_ledger_keeps_every_unknown_field_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            db = home / "ledger.db"
            TaskStateMachine(db, home / "state.json").connection.close()
            report = json.loads(self.run_cli(home, "--db", str(db), "--state-out", str(home / "s.json"),
                                             "outcomes", "--evidence-report", "--json").stdout)
            self.assertEqual(report["scorecard"]["total_count"], 0)
            self.assertEqual(report["effectiveness"], "unknown")
            self.assertIsNone(report["merge_ratio"])
            self.assertEqual(set(report["migration_evidence"].values()), {"unknown"})
            self.assertIn("effectiveness", report["unknown_fields"])

    def test_missing_ledger_reads_as_empty_and_is_not_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            db = home / "absent.db"
            done = self.run_cli(home, "--db", str(db), "--state-out", str(home / "s.json"),
                                "outcomes", "--evidence-report", "--json")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)["scorecard"]["total_count"], 0)
            self.assertFalse(db.exists())

    def test_plain_outcomes_command_keeps_the_scorecard_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            done = self.run_cli(home, "--db", str(home / "x.db"), "--state-out", str(home / "s.json"),
                                "outcomes", "--json")
            self.assertEqual(set(json.loads(done.stdout)), {
                "verified_passes", "failures", "pending_count", "unknown_count", "assisted_count",
                "resolved_count", "total_count", "coverage", "first_pass_rate"})


if __name__ == "__main__":
    unittest.main()
