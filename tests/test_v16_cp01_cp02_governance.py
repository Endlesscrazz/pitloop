"""Pitloop v1.6 Package 16-A (Rev 4 rescope): CP02 scoped review-round authority,
atomic single-use launch claims, nested pool confirmation, and the two-phase
owner-mediated critic fallback.

CP01 (third-party `codexbar` quota probing) is deferred to a future release: Codex R1
findings 4-8 and Note 9 were removed/deferred with it, not fixed, so this file has no CP01
tests. The "Rev 4 Codex R2" section holds one regression test (or more) per R2 finding.

Offline only: recording stub runners and backends, injected clock, real SQLite, real Git
for the CLI tests. No live model calls.
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ocx import cli
from ocx.contracts import build_contract
from ocx.backends import BackendError, InPlaceBackend
from ocx.critic import (
    CriticFallbackRequested,
    RoundCapError,
    ScopedAuthorityError,
    decline_critic_fallback,
    launch_claim_settlement,
    next_state_from_critic,
    run_critic_fallback_review,
    run_critic_review,
)
from ocx.governance import (
    LAUNCH_POLICY_VERSION,
    GovernanceError,
    acquire_review_admission_lock,
    approved_base_round_cap,
    claim_authorized_launch,
    confirm_launch_claim,
    decide_scoped_round_limit,
    get_launch_claim,
    issue_launch_claim,
    list_launch_claim_events,
    list_launch_claims,
    load_review_round_authorization,
    record_launch_outcome,
    record_review_round_authorization,
    release_review_admission_lock,
    retire_pending_launch_claim,
    revoke_review_round_authorization,
    validate_review_round_authorization,
)
from ocx.schema import (
    REVIEW_ADMISSION_LOCK_DDL, SQLITE_DDL, CriticReport, ManagedTask, ensure_governance_schema,
)
from ocx.state_machine import TaskStateMachine
from tests._isolation import IsolatedTestCase
from tests._pitloop_shim import install_pitloop_shim_for_module


def setUpModule() -> None:
    # CI has no installed `pitloop`; the launcher resolver needs a resolvable name (test-only shim).
    install_pitloop_shim_for_module()

NOW = "2026-12-15T12:00:00Z"
LATER = "2026-12-15T12:30:00Z"


def memory_db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(SQLITE_DDL)
    return conn


class GovernanceTestCase(IsolatedTestCase):
    def setUp(self):
        self.conn = memory_db()
        self.addCleanup(self.conn.close)

    def rows(self, table):
        cursor = self.conn.execute(f"SELECT * FROM {table}")
        names = [c[0] for c in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]


class CP02AuthorizationTests(GovernanceTestCase):
    def record(self, **changes):
        arguments = dict(
            project="pitloop", task_id="t1", attempt_id=1, scope_kind="review_round_extension",
            extra_rounds=1, base_cap=2, actor="operator", reason="one more review round approved",
            expires_at="2026-12-16T00:00:00Z", decision_id="dec-9", auth_id="rra-1", now_utc=NOW,
        )
        arguments.update(changes)
        return record_review_round_authorization(self.conn, **arguments)

    def validate(self, requested_round=3, base_cap=2, auth_id="rra-1", now=NOW, **scope):
        arguments = dict(project="pitloop", task_id="t1", attempt_id=1)
        arguments.update(scope)
        return validate_review_round_authorization(
            self.conn, requested_round=requested_round, base_cap=base_cap, auth_id=auth_id, now_utc=now, **arguments,
        )

    def assertRefused(self, code, **kwargs):
        with self.assertRaises(GovernanceError) as raised:
            self.validate(**kwargs)
        self.assertEqual(raised.exception.code, code)

    def test_extra_round_allows_base_plus_one_and_refuses_base_plus_two(self):
        self.record()
        authorization = self.validate(requested_round=3)
        self.assertEqual((authorization.auth_id, authorization.extra_rounds), ("rra-1", 1))
        self.assertRefused("round_exceeds_authorized_extension", requested_round=4)
        # A larger base cap later cannot stretch what the human saw.
        self.assertRefused("round_exceeds_authorized_extension", requested_round=4, base_cap=3)

    def test_time_extension_cannot_extend_review_cap(self):
        self.record(scope_kind="time_extension", extra_rounds=0, auth_id="time-1")
        self.assertRefused("time_extension_cannot_extend_review_cap", auth_id="time-1")

    def test_missing_wrong_scope_expired_and_revoked_fail_closed(self):
        self.record()
        self.assertRefused("missing_round_authorization", auth_id=None)
        self.assertRefused("missing_round_authorization", auth_id="unknown")
        self.assertRefused("authorization_scope_mismatch", attempt_id=2)
        self.assertRefused("authorization_scope_mismatch", task_id="t2")
        self.assertRefused("authorization_scope_mismatch", project="other")
        self.assertRefused("authorization_expired", now="2026-12-16T00:00:00Z")
        self.assertTrue(revoke_review_round_authorization(self.conn, "rra-1", now_utc=NOW))
        self.assertRefused("authorization_revoked")

    def test_recording_validates_inputs(self):
        bad = {
            "kind": {"scope_kind": "waiver"},
            "zero_rounds": {"extra_rounds": 0},
            "too_many": {"extra_rounds": 4},
            "no_actor": {"actor": " "},
            "expired": {"expires_at": NOW},
            "bad_time": {"expires_at": "soon"},
        }
        for index, (name, changes) in enumerate(bad.items()):
            with self.subTest(name):
                with self.assertRaises(GovernanceError):
                    self.record(auth_id=f"bad-{index}", **changes)
        self.record()
        with self.assertRaises(GovernanceError) as raised:
            self.record()
        self.assertEqual(raised.exception.code, "authorization_exists")


def managed_task(**changes):
    return replace(ManagedTask(
        project="pitloop", task_id="t1", repo_root="/work/pitloop", branch="t1", base_ref="main",
        base_sha="base-sha", worktree="/work/wt/t1", goal="Handle input.", acceptance_cmd="true",
        allowed_paths=("module.py",), tier=2, executor="claude", model="author-model", state="reviewing",
        herdr_pane_id=None, herdr_agent=None, herdr_state=None, backend=None, review_rounds=0,
        last_review_lane=None, reason=None, created_at=NOW, updated_at=NOW, started_at=NOW, completed_at=None,
    ), **changes)


class CP02CriticTests(GovernanceTestCase):
    def setUp(self):
        super().setUp()
        models = patch("ocx.profile_models.default_models_path", return_value=None)
        models.start()
        self.addCleanup(models.stop)
        self.runner = Mock(return_value=subprocess.CompletedProcess(
            args=["fixture-critic"], returncode=0,
            stdout=json.dumps({"verdict": "approve", "summary": "ok", "blockers": [], "notes": []}), stderr="",
        ))
        record_review_round_authorization(
            self.conn, project="pitloop", task_id="t1", attempt_id=1, scope_kind="review_round_extension",
            extra_rounds=1, base_cap=2, actor="operator", reason="one more review round approved",
            expires_at="2026-12-16T00:00:00Z", auth_id="rra-1", now_utc=NOW,
        )
        record_review_round_authorization(
            self.conn, project="pitloop", task_id="t1", attempt_id=1, scope_kind="time_extension",
            extra_rounds=0, base_cap=2, actor="operator", reason="extra wall-clock time only",
            expires_at="2026-12-16T00:00:00Z", auth_id="time-1", now_utc=NOW,
        )

    def review(self, **changes):
        arguments = dict(
            base_sha="base-sha", head_sha="head-sha", diff_text="diff --git a/module.py b/module.py\n+x\n",
            round_num=3, runner=self.runner, now_iso=NOW, authority_connection=self.conn,
            authority_now_utc=NOW,
        )
        arguments.update(changes)
        return run_critic_review(managed_task(), **arguments)

    def test_valid_authorization_runs_round_and_records_auth_id(self):
        report = self.review(review_auth_id="rra-1")
        self.assertEqual(report.verdict, "approve")
        self.assertEqual(report.review_auth_id, "rra-1")
        self.assertEqual(report.to_dict()["review_auth_id"], "rra-1")
        self.assertIsNone(report.override_reason)

    def test_refusals_happen_before_any_critic_process(self):
        cases = {
            "round_exceeds_authorized_extension": dict(review_auth_id="rra-1", round_num=4),
            "time_extension_cannot_extend_review_cap": dict(review_auth_id="time-1"),
            "missing_round_authorization": dict(review_auth_id="nope"),
            "free-text explanation cannot extend": dict(
                require_scoped_authority=True, override_reason="Human approved one more review"),
            "without the task database": dict(review_auth_id="rra-1", authority_connection=None),
        }
        for expected, changes in cases.items():
            with self.subTest(expected):
                with self.assertRaises(RoundCapError) as raised:
                    self.review(**changes)
                self.assertIn(expected, str(raised.exception))
        self.runner.assert_not_called()

    def test_legacy_override_and_in_cap_rounds_unchanged(self):
        legacy = self.review(override_reason="Human approved one more review")
        self.assertEqual((legacy.verdict, legacy.review_auth_id), ("approve", None))
        in_cap = self.review(round_num=2, require_scoped_authority=True)
        self.assertIsNone(in_cap.review_auth_id)
        with self.assertRaises(TypeError):
            self.review(scoped_round_limit=9)
        self.assertIsNone(CriticReport.__dataclass_fields__["review_auth_id"].default)


def blocker(path="module.py"):
    return {"category": "correctness", "file_path": path, "line_number": 1,
            "title": "Missing check", "detail": "Handle the missing input.", "suggested_fix": "Add the check."}


class _CliReviewCase(IsolatedTestCase):
    """Shared harness: `pitloop review` with real Git, SQLite and a stub critic (no tests here)."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test Author")
        self.git("config", "user.email", "test@example.invalid")
        (self.repo / "module.py").write_text("value = 0\n")
        self.base = self.commit("base")
        self.db = self.root / "tasks.db"
        self.state = self.root / "state.json"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"review": {"max_rounds_by_tier": {"2": 1}}}))
        self.receipt = self.root / "candidate.receipt.json"
        with self.machine() as machine:
            contract = build_contract(
                task_id="candidate", project="sample", repo_root=self.repo, worktree=self.repo,
                goal="Handle input", base_ref="main", base_sha=self.base, tier=2,
                allowed_paths=("module.py", "evidence/", "tests/"), acceptance_cmd="true", executor="claude",
            )
            machine.create_task(contract)
            machine.transition_task("sample", "candidate", "running", source="test")
        self.git("checkout", "-b", contract.branch)
        self.change("value = 1\n")
        self.responses, self.calls = [], []
        env = patch.dict(os.environ, {"OCX_AUTO_MW": "0", "PITLOOP_AUTO_MW": "0"})
        env.start()
        self.addCleanup(env.stop)
        critic = patch("ocx.cli.run_critic_review", side_effect=self.critic)
        critic.start()
        self.addCleanup(critic.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD")

    def change(self, text):
        (self.repo / "module.py").write_text(text)
        return self.commit("change")

    def machine(self):
        return TaskStateMachine(self.db, self.state)

    def critic(self, task, **kwargs):
        self.calls.append(kwargs)
        response = {"reviewed_files": list(kwargs.get("changed_files") or []), **self.responses.pop(0)}

        def runner(command, **run_kwargs):
            return subprocess.CompletedProcess(command, 0, json.dumps(response), "")

        return run_critic_review(task, runner=runner, load_base_rules=False, **kwargs)

    def response(self, blockers=()):
        return {"verdict": "changes_requested" if blockers else "approve",
                "summary": "Checked candidate", "blockers": list(blockers), "notes": []}

    def invoke(self, command, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = ["--db", str(self.db), "--state-out", str(self.state), command, "candidate",
                "--config-path", str(self.config), *args, "--json"]
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(argv)
        output = stdout.getvalue()
        return code, json.loads(output) if output else None, stderr.getvalue()

    def verify(self):
        code, payload, error = self.invoke("verify")
        self.assertEqual(code, 0, error or payload)

    def review(self, *args, response=None):
        self.responses.append(response if response is not None else self.response())
        return self.invoke("review", *args)

    def authorize(self, **changes):
        arguments = dict(
            project="sample", task_id="candidate", attempt_id=1, scope_kind="review_round_extension",
            extra_rounds=1, base_cap=1, actor="operator", reason="one more review round approved",
            expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            auth_id="rra-cli", decision_id="dec-cli",
        )
        arguments.update(changes)
        conn = sqlite3.connect(self.db)
        try:
            return record_review_round_authorization(conn, **arguments)
        finally:
            conn.close()

    def reviews(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(
                "SELECT review_id, round_num, verdict, head_sha FROM critic_reviews ORDER BY review_id"
            ).fetchall()
        finally:
            conn.close()

    def first_round_requests_changes(self):
        self.verify()
        code, payload, error = self.review(response=self.response((blocker(),)))
        # A changes_requested verdict exits 1 by design; the round itself ran and was recorded.
        self.assertEqual(code, 1, error)
        self.assertEqual((payload["verdict"], payload["report"]["round_num"]), ("changes_requested", 1))
        self.assertEqual(len(self.calls), 1)

    def launch_claim_rows(self):
        conn = sqlite3.connect(self.db)
        try:
            ensure_governance_schema(conn)
            return conn.execute(
                "SELECT launch_id, role, executor, fallback_from, claim_status, outcome FROM launch_claims "
                "ORDER BY created_at, rowid"
            ).fetchall()
        finally:
            conn.close()


class CP02CliEndToEndTests(_CliReviewCase):
    """`pitloop review --review-auth-id/--require-scoped-authority` end to end."""

    def test_scoped_authorization_extends_exactly_one_round_and_needs_fresh_stage1(self):
        self.first_round_requests_changes()
        self.authorize()
        new_head = self.change("value = 2\n")
        # A new head_sha still needs fresh Stage 1 evidence: no critic runs without it.
        code, _, error = self.review("--review-auth-id", "rra-cli")
        self.assertEqual(code, 1)
        self.assertEqual(len(self.calls), 1, error)
        self.responses.clear()
        self.verify()
        code, payload, error = self.review("--review-auth-id", "rra-cli", "--require-scoped-authority",
                                           response=self.response((blocker(),)))
        self.assertEqual(code, 1, error)
        self.assertEqual((payload["verdict"], payload["report"]["round_num"]), ("changes_requested", 2))
        self.assertEqual(payload["report"]["review_auth_id"], "rra-cli")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1]["review_auth_id"], "rra-cli")
        review_section = json.loads(Path(payload["receipt_path"]).read_text())["review"]
        self.assertEqual(review_section["review_auth_id"], "rra-cli")
        self.assertEqual(review_section["round_num"], 2)
        self.assertEqual(review_section["head_sha"], new_head)
        # Round base_cap + 2 is refused before the critic runs.
        self.change("value = 3\n")
        self.verify()
        code, _, error = self.review("--review-auth-id", "rra-cli")
        self.assertEqual(code, 1)
        self.assertIn("round_exceeds_authorized_extension", error)
        self.assertEqual(len(self.calls), 2)
        # Rejected attempts and prior review rows stay intact.
        rows = self.reviews()
        self.assertEqual([(r[1], r[2]) for r in rows], [(1, "changes_requested"), (2, "changes_requested")])
        self.assertEqual(rows[1][3], new_head)

    def test_free_text_override_refused_under_scoped_authority_but_legacy_kept(self):
        self.first_round_requests_changes()
        code, _, error = self.review("--override", "Human approved one more review round",
                                     "--require-scoped-authority")
        self.assertEqual(code, 1)
        self.assertIn("free-text explanation cannot extend a review limit under scoped authority", error)
        self.assertEqual(len(self.calls), 1)
        self.responses.clear()
        code, payload, error = self.review("--override", "Human approved one more review round")
        self.assertEqual(code, 0, error or payload)
        self.assertEqual((payload["verdict"], payload["report"]["round_num"]), ("approve", 2))
        self.assertEqual(payload["report"]["override_reason"], "Human approved one more review round")
        self.assertNotIn("review_auth_id", payload["report"])
        self.assertEqual(len(self.calls), 2)

    def test_time_extension_wrong_attempt_expired_and_revoked_refused_by_cli(self):
        self.first_round_requests_changes()
        self.authorize(auth_id="time-cli", scope_kind="time_extension", extra_rounds=0)
        self.authorize(auth_id="attempt-cli", attempt_id=2)
        self.authorize(auth_id="task-cli", task_id="other")
        self.authorize(auth_id="revoked-cli")
        conn = sqlite3.connect(self.db)
        try:
            revoke_review_round_authorization(conn, "revoked-cli")
            self.authorize(auth_id="expired-cli")
            conn.execute("UPDATE review_round_authorizations SET expires_at = ? WHERE auth_id = ?",
                         ("2020-01-01T00:00:00Z", "expired-cli"))
            conn.commit()
        finally:
            conn.close()
        cases = {
            "time-cli": "time_extension_cannot_extend_review_cap",
            "attempt-cli": "authorization_scope_mismatch",
            "task-cli": "authorization_scope_mismatch",
            "revoked-cli": "authorization_revoked",
            "expired-cli": "authorization_expired",
            "missing-cli": "missing_round_authorization",
        }
        for auth_id, reason in cases.items():
            with self.subTest(auth_id):
                self.responses.clear()
                code, _, error = self.review("--review-auth-id", auth_id)
                self.assertEqual(code, 1)
                self.assertIn(reason, error)
        self.assertEqual(len(self.calls), 1, "no critic ran for any refused authorization")
        self.assertEqual(len(self.reviews()), 1)


# =========================================================================== CP02 pre-flag cap (R1 F1)


class CP02PreFlagDecisionTests(GovernanceTestCase):
    """decide_scoped_round_limit: the approved base cap is fixed before --max-rounds is read."""

    def setUp(self):
        super().setUp()
        for auth_id, kind, extra in (("rra-1", "review_round_extension", 1), ("time-1", "time_extension", 0)):
            record_review_round_authorization(
                self.conn, project="pitloop", task_id="t1", attempt_id=1, scope_kind=kind, extra_rounds=extra,
                base_cap=2, actor="operator", reason="recorded human decision", expires_at="2026-12-16T00:00:00Z",
                auth_id=auth_id, now_utc=NOW,
            )
        self.conn.execute(
            "INSERT INTO review_round_authorizations (auth_id, project, task_id, attempt_id, scope_kind, extra_rounds, "
            "base_cap, actor, reason, expires_at, created_at) VALUES ('expired-1', 'pitloop', 't1', 1, "
            "'review_round_extension', 1, 2, 'operator', 'old', '2020-01-01T00:00:00Z', '2020-01-01T00:00:00Z')"
        )
        self.conn.commit()

    def decide(self, **changes):
        arguments = dict(project="pitloop", task_id="t1", attempt_id=1, requested_round=1, approved_base_cap=2,
                         requested_max_rounds=None, auth_id=None, conn=self.conn, now_utc=NOW)
        arguments.update(changes)
        return decide_scoped_round_limit(**arguments)

    def assertRefused(self, code, **changes):
        with self.assertRaises(GovernanceError) as raised:
            self.decide(**changes)
        self.assertEqual(raised.exception.code, code, raised.exception)

    def test_raising_the_cap_above_the_approved_base_needs_a_grant(self):
        # Tier 2 cap 2 + --max-rounds 3; lower configured cap 1 + --max-rounds 2; --max-rounds 4.
        self.assertRefused("missing_round_authorization", approved_base_cap=2, requested_max_rounds=3)
        self.assertRefused("missing_round_authorization", approved_base_cap=1, requested_max_rounds=2)
        self.assertRefused("missing_round_authorization", requested_max_rounds=4)
        self.assertRefused("missing_round_authorization", requested_max_rounds=4, auth_id="unknown")
        self.assertRefused("authorization_expired", requested_max_rounds=4, auth_id="expired-1")
        self.assertRefused("time_extension_cannot_extend_review_cap", requested_max_rounds=4, auth_id="time-1")
        # Rounds above the base need a grant even without --max-rounds.
        self.assertRefused("missing_round_authorization", requested_round=3)

    def test_max_rounds_may_only_tighten_without_a_grant(self):
        decision = self.decide(requested_max_rounds=1)
        self.assertEqual((decision.round_limit, decision.auth_id), (1, None))
        self.assertRefused("missing_round_authorization", requested_round=2, requested_max_rounds=1)
        self.assertEqual(self.decide(requested_round=2).round_limit, 2)

    def test_valid_grant_allows_min_base_plus_extra_rounds_only(self):
        decision = self.decide(requested_round=3, auth_id="rra-1")
        self.assertEqual((decision.round_limit, decision.auth_id), (3, "rra-1"))
        self.assertEqual(self.decide(requested_round=3, requested_max_rounds=3, auth_id="rra-1").round_limit, 3)
        # A later, larger base cap never stretches what the human saw (min(base, grant.base) + extra).
        self.assertEqual(self.decide(requested_round=3, approved_base_cap=3, auth_id="rra-1").round_limit, 3)
        self.assertRefused("round_exceeds_authorized_extension", requested_round=4, auth_id="rra-1")
        self.assertRefused("round_exceeds_authorized_extension", requested_max_rounds=4, auth_id="rra-1")
        self.assertRefused("authorization_scope_mismatch", requested_round=3, auth_id="rra-1", task_id="t2")
        self.assertRefused("authorization_scope_mismatch", requested_round=3, auth_id="rra-1", attempt_id=2)
        revoke_review_round_authorization(self.conn, "rra-1", now_utc=NOW)
        self.assertRefused("authorization_revoked", requested_round=3, auth_id="rra-1")


class CP02CriticPreFlagAndAttemptTests(GovernanceTestCase):
    """run_critic_review: pre-flag cap (F1) and explicit attempt_id mismatch (F3), before any runner."""

    def setUp(self):
        super().setUp()
        models = patch("ocx.profile_models.default_models_path", return_value=None)
        models.start()
        self.addCleanup(models.stop)
        self.runner = Mock(return_value=subprocess.CompletedProcess(
            args=["fixture-critic"], returncode=0,
            stdout=json.dumps({"verdict": "approve", "summary": "ok", "blockers": [], "notes": []}), stderr="",
        ))
        for auth_id, attempt, kind, extra in (
            ("rra-1", 1, "review_round_extension", 1), ("rra-a2", 2, "review_round_extension", 1),
            ("time-1", 1, "time_extension", 0),
        ):
            record_review_round_authorization(
                self.conn, project="pitloop", task_id="t1", attempt_id=attempt, scope_kind=kind,
                extra_rounds=extra, base_cap=2, actor="operator", reason="recorded human decision",
                expires_at="2026-12-16T00:00:00Z", auth_id=auth_id, now_utc=NOW,
            )

    def review(self, task=None, **changes):
        arguments = dict(
            base_sha="base-sha", head_sha="head-sha", diff_text="diff --git a/module.py b/module.py\n+x\n",
            round_num=1, runner=self.runner, now_iso=NOW, authority_connection=self.conn, authority_now_utc=NOW,
        )
        arguments.update(changes)
        return run_critic_review(task or managed_task(), **arguments)

    def assertScopedRefusal(self, code, **changes):
        with self.assertRaises(ScopedAuthorityError) as raised:
            self.review(**changes)
        self.assertEqual(raised.exception.code, code, raised.exception)
        self.assertIsInstance(raised.exception, RoundCapError)

    def test_raised_max_rounds_refused_before_any_critic_process(self):
        self.assertScopedRefusal("missing_round_authorization", max_rounds=3, require_scoped_authority=True)
        self.assertScopedRefusal("missing_round_authorization", max_rounds=2, configured_tier_cap=1,
                                 require_scoped_authority=True)
        self.assertScopedRefusal("missing_round_authorization", max_rounds=4, review_auth_id="unknown")
        self.assertScopedRefusal("time_extension_cannot_extend_review_cap", max_rounds=4, review_auth_id="time-1")
        self.assertScopedRefusal("missing_round_authorization", max_rounds=2, configured_tier_cap=1,
                                 require_scoped_authority=True, override_reason="Human said one more round please")
        self.runner.assert_not_called()

    def test_valid_grant_runs_the_raised_cap_and_records_the_auth_id(self):
        report = self.review(round_num=3, max_rounds=3, review_auth_id="rra-1")
        self.assertEqual((report.verdict, report.review_auth_id, report.round_num), ("approve", "rra-1", 3))
        self.assertEqual(self.runner.call_count, 1)

    def test_explicit_attempt_id_must_match_the_task_attempt(self):
        # A caller-passed attempt is never preferred over the task's own attempt.
        self.assertScopedRefusal("authorization_scope_mismatch", round_num=3, review_auth_id="rra-a2", attempt_id=2)
        self.assertScopedRefusal("authorization_scope_mismatch", round_num=3, review_auth_id="rra-1", attempt_id=2)
        self.assertScopedRefusal("authorization_scope_mismatch", round_num=1, require_scoped_authority=True,
                                 attempt_id=7)
        # The grant scoped to attempt 2 does not cover the task's attempt 1 even with no caller attempt.
        self.assertScopedRefusal("authorization_scope_mismatch", round_num=3, review_auth_id="rra-a2")
        self.runner.assert_not_called()
        # The task's own attempt is used: a task on attempt 2 runs with the attempt-2 grant.
        report = self.review(task=managed_task(attempt_id=2), round_num=3, review_auth_id="rra-a2", attempt_id=2)
        self.assertEqual((report.verdict, report.attempt_id, report.review_auth_id), ("approve", 2, "rra-a2"))


class CP02CliPreFlagAndRewindTests(_CliReviewCase):
    """CLI review: pre-flag cap (F1) and the rewind guard under either scoped flag (F2)."""

    def test_cli_raised_max_rounds_refused_without_a_grant(self):
        self.verify()
        # Configured cap 1 + --max-rounds 2 under scoped enforcement.
        code, _, error = self.review("--require-scoped-authority", "--max-rounds", "2")
        self.assertEqual(code, 1)
        self.assertIn("missing_round_authorization", error)
        code, _, error = self.review("--review-auth-id", "nope", "--max-rounds", "4")
        self.assertEqual(code, 1)
        self.assertIn("missing_round_authorization", error)
        self.authorize(auth_id="time-cli", scope_kind="time_extension", extra_rounds=0)
        code, _, error = self.review("--review-auth-id", "time-cli", "--max-rounds", "4")
        self.assertEqual(code, 1)
        self.assertIn("time_extension_cannot_extend_review_cap", error)
        # Tier 2 default cap 2 + --max-rounds 3.
        self.config.write_text(json.dumps({}))
        code, _, error = self.review("--require-scoped-authority", "--max-rounds", "3")
        self.assertEqual(code, 1)
        self.assertIn("missing_round_authorization", error)
        self.assertEqual(self.calls, [], "no critic ran for any refused cap")
        self.assertEqual(self.reviews(), [])
        self.assertEqual(self.launch_claim_rows(), [], "nothing was claimed before the refusal")
        # Legacy behaviour without scoped flags is unchanged.
        self.responses.clear()
        self.config.write_text(json.dumps({"review": {"max_rounds_by_tier": {"2": 1}}}))
        code, payload, error = self.review("--max-rounds", "2")
        self.assertEqual(code, 0, error or payload)
        self.assertEqual(len(self.calls), 1)

    def test_rewind_with_exhausted_extension_and_override_is_refused(self):
        self.first_round_requests_changes()
        self.authorize()
        self.change("value = 2\n")
        self.verify()
        code, payload, error = self.review("--review-auth-id", "rra-cli", response=self.response((blocker(),)))
        self.assertEqual((code, payload["report"]["round_num"]), (1, 2), error)
        self.assertEqual(len(self.calls), 2)
        self.responses.clear()
        for flags in (("--review-auth-id", "rra-cli"), ("--require-scoped-authority",)):
            for earlier in ("2", "1"):
                with self.subTest(flags=flags, round=earlier):
                    code, _, error = self.review(
                        *flags, "--override", "Human approved one more review round", "--round", earlier,
                    )
                    self.assertEqual(code, 1)
                    self.assertIn("cannot rewind below persisted round history", error)
                    self.responses.clear()
        self.assertEqual(len(self.calls), 2, "the exhausted extension was never reused")
        self.assertEqual([(r[1], r[2]) for r in self.reviews()], [(1, "changes_requested"), (2, "changes_requested")])


# =========================================================================== launch claims


class LaunchClaimTestCase(IsolatedTestCase):
    ISSUE_NOW = "2026-12-15T12:00:00Z"
    CLAIM_NOW = "2026-12-15T12:01:00Z"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "tasks.db"
        self.machine = TaskStateMachine(self.db, self.root / "state.json")
        self.addCleanup(self.machine.connection.close)
        self.machine.create_task(build_contract(
            task_id="t1", project="pitloop", repo_root=self.root, worktree=self.root / "wt", goal="Govern launches",
            base_ref="main", base_sha="base", tier=2, allowed_paths=("src/",), acceptance_cmd="true", executor="codex",
        ))
        self.conn = self.machine.connection

    def issue(self, launch_id="L1", **changes):
        arguments = dict(project="pitloop", task_id="t1", attempt_id=1, contract_fingerprint="fp-1", role="worker",
                         executor="codex", launch_id=launch_id, now_utc=self.ISSUE_NOW, issued_task_state="queued")
        arguments.update(changes)
        return issue_launch_claim(self.conn, **arguments)

    def claim(self, launch_id="L1", conn=None, **changes):
        arguments = dict(launch_id=launch_id, role="worker", executor="codex", claimed_by="test-runner",
                         project="pitloop", task_id="t1", attempt_id=1, live_contract_fingerprint="fp-1",
                         now_utc=self.CLAIM_NOW)
        arguments.update(changes)
        return claim_authorized_launch(conn or self.conn, **arguments)

    def assertClaimRefused(self, code, launch_id="L1", **changes):
        with self.assertRaises(GovernanceError) as raised:
            self.claim(launch_id, **changes)
        self.assertEqual(raised.exception.code, code, raised.exception)

    def events(self, launch_id="L1"):
        return [(e["event_kind"], (e["reason"] or "").split(":")[0]) for e in list_launch_claim_events(self.conn, launch_id)]


class LaunchClaimSchemaTests(LaunchClaimTestCase):
    def test_fresh_and_repeat_migration_with_native_uniqueness(self):
        fresh = sqlite3.connect(":memory:")
        self.addCleanup(fresh.close)
        for _ in range(3):
            ensure_governance_schema(fresh)
        columns = {row[1]: (row[2], row[3]) for row in fresh.execute("PRAGMA table_info(launch_claims)")}
        for name in ("launch_id", "project", "task_id", "attempt_id", "contract_fingerprint", "role", "executor",
                     "policy_version", "expires_at", "claim_status", "created_at"):
            self.assertIn(name, columns)
        for name in ("project", "task_id", "attempt_id", "contract_fingerprint", "role", "executor",
                     "policy_version", "expires_at", "claim_status", "created_at"):
            self.assertEqual(columns[name][1], 1, f"{name} is NOT NULL")
        for name in ("fallback_from", "claimed_at", "claimed_by", "confirmed_at", "outcome", "outcome_reason",
                     "outcome_at", "goal_control_version"):
            self.assertEqual(columns[name][1], 0, f"{name} is nullable")
        indexes = fresh.execute("PRAGMA index_list(launch_claims)").fetchall()
        primary = [row for row in indexes if row[3] == "pk"]
        self.assertEqual(len(primary), 1)
        self.assertEqual(primary[0][2], 1, "the launch_id primary key is a unique index")
        self.assertEqual([row[2] for row in fresh.execute(f"PRAGMA index_info({primary[0][1]!r})")], ["launch_id"])
        event_columns = [row[1] for row in fresh.execute("PRAGMA table_info(launch_claim_events)")]
        self.assertEqual(event_columns, ["event_id", "launch_id", "event_kind", "actor", "reason", "created_at"])
        row = ("L", "p", "t", 1, "fp", "worker", "codex", "v", "2099-01-01T00:00:00Z", "pending", "2026-01-01T00:00:00Z")
        insert = ("INSERT INTO launch_claims (launch_id, project, task_id, attempt_id, contract_fingerprint, role, "
                  "executor, policy_version, expires_at, claim_status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)")
        fresh.execute(insert, row)
        with self.assertRaises(sqlite3.IntegrityError):
            fresh.execute(insert, row)
        # The CP01 ledgers are no longer created by 16-A: neither the governance migration nor
        # the full schema creates them (checked through SQLite itself, not by searching DDL text).
        full = sqlite3.connect(":memory:")
        self.addCleanup(full.close)
        full.executescript(SQLITE_DDL)
        ensure_governance_schema(full)
        for database in (fresh, full):
            for legacy in ("control_decisions", "governance_attestations"):
                self.assertEqual(database.execute(f"PRAGMA table_info({legacy})").fetchall(), [], legacy)

    def test_duplicate_launch_id_refused_without_mutating_history(self):
        self.issue()
        before_rows = [c.to_dict() for c in list_launch_claims(self.conn)]
        before_events = list_launch_claim_events(self.conn)
        with self.assertRaises(GovernanceError) as raised:
            self.issue(executor="claude", contract_fingerprint="fp-other")
        self.assertEqual(raised.exception.code, "duplicate_launch_id")
        self.assertEqual([c.to_dict() for c in list_launch_claims(self.conn)], before_rows)
        self.assertEqual(list_launch_claim_events(self.conn), before_events)
        self.assertFalse(self.conn.in_transaction)

    def test_existing_legacy_ledgers_and_rows_are_preserved(self):
        legacy = self.root / "legacy.db"
        conn = sqlite3.connect(legacy)
        self.addCleanup(conn.close)
        conn.executescript(SQLITE_DDL)
        conn.executescript("""
            CREATE TABLE control_decisions (decision_row_id INTEGER PRIMARY KEY, launch_id TEXT, reason TEXT);
            INSERT INTO control_decisions VALUES (1, 'old-launch', 'cp01 decision kept');
            CREATE TABLE governance_attestations (attestation_id TEXT PRIMARY KEY, consumed_at TEXT);
            INSERT INTO governance_attestations VALUES ('att-old', '2026-12-01T00:00:00Z');
            INSERT INTO task_events (project, task_id, from_state, to_state, source, reason, created_at)
                VALUES ('p', 't', NULL, 'queued', 'legacy', 'kept', '2026-12-01T00:00:00Z');
            INSERT INTO launch_claim_events (launch_id, event_kind, actor, reason, created_at)
                VALUES ('older', 'issued', 'a', 'kept', '2026-12-01T00:00:00Z');
        """)
        conn.commit()

        def snapshot():
            return {
                table: conn.execute(f"SELECT * FROM {table}").fetchall()
                for table in ("control_decisions", "governance_attestations", "task_events", "launch_claim_events")
            } | {"tasks_schema": conn.execute("PRAGMA table_info(tasks)").fetchall(),
                 "tables": sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))}

        # The machine's own (pre-existing) evidence migrations run first, so the baseline isolates
        # what the governance schema does to an existing ledger.
        with TaskStateMachine(legacy, self.root / "legacy.json"):
            pass
        before = snapshot()
        self.assertEqual(before["control_decisions"], [(1, "old-launch", "cp01 decision kept")])
        ensure_governance_schema(conn)
        ensure_governance_schema(conn)
        conn.executescript(SQLITE_DDL)
        conn.commit()
        with TaskStateMachine(legacy, self.root / "legacy.json"):
            pass
        self.assertEqual(snapshot(), before)


class LaunchClaimTransitionTests(LaunchClaimTestCase):
    def test_competing_claims_exactly_one_wins(self):
        self.issue()
        barrier = threading.Barrier(2)
        results = []

        def contender(name):
            conn = sqlite3.connect(self.db, timeout=15)
            try:
                barrier.wait()
                results.append(("ok", self.claim(conn=conn, claimed_by=name).claimed_by))
            except GovernanceError as error:
                results.append(("refused", error.code))
            finally:
                conn.close()

        threads = [threading.Thread(target=contender, args=(f"runner-{i}",)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(sorted(kind for kind, _ in results), ["ok", "refused"])
        self.assertIn(("refused", "launch_already_claimed"), results)
        self.assertEqual(get_launch_claim(self.conn, "L1").claim_status, "claimed")
        self.assertEqual([kind for kind, _ in self.events()], ["issued", "claimed", "refused"])

    def test_delayed_claim_after_expiry_is_refused_and_dead(self):
        self.issue(ttl_sec=60)
        self.assertClaimRefused("launch_claim_expired", now_utc="2026-12-15T12:05:00Z")
        claim = get_launch_claim(self.conn, "L1")
        self.assertEqual((claim.claim_status, claim.claimed_at), ("expired", None))
        self.assertClaimRefused("launch_not_pending")
        self.assertEqual(self.events(), [("issued", "worker codex"), ("refused", "launch_claim_expired"),
                                         ("refused", "launch_not_pending")])

    def test_changed_target_attempt_contract_and_policy_are_refused(self):
        cases = {
            "executor": ("launch_target_changed", {"executor": "claude"}),
            "role": ("launch_target_changed", {"role": "reviewer"}),
            "contract": ("contract_changed", {"live_contract_fingerprint": "fp-amended"}),
            "contract_fn": ("contract_changed", {"live_contract_fingerprint": None,
                                                 "contract_fingerprint_fn": lambda: "fp-amended"}),
            "policy": ("policy_version_changed", {"policy_version": "cp02.launch.v2"}),
            "caller_attempt": ("attempt_changed", {"attempt_id": 2}),
        }
        for index, (name, (code, changes)) in enumerate(cases.items()):
            with self.subTest(name):
                self.issue(launch_id=f"L-{index}")
                self.assertClaimRefused(code, launch_id=f"L-{index}", **changes)
                claim = get_launch_claim(self.conn, f"L-{index}")
                self.assertEqual((claim.claim_status, claim.claimed_at), ("refused", None))
                # The refused grant can never be claimed later, even with the right target.
                self.assertClaimRefused("launch_not_pending", launch_id=f"L-{index}")
        self.issue(launch_id="L-attempt")
        self.conn.execute("UPDATE tasks SET attempt_id = 2 WHERE task_id = 't1'")
        self.conn.commit()
        self.assertClaimRefused("attempt_changed", launch_id="L-attempt", attempt_id=None)

    def test_stopped_task_and_goal_control_version_fence(self):
        self.issue(launch_id="L-held")
        self.machine.transition_task("pitloop", "t1", "held", source="test", reason="stopped by planner")
        self.assertClaimRefused("task_not_launchable", launch_id="L-held")
        self.machine.transition_task("pitloop", "t1", "running", source="test", reason="resumed")
        self.issue(launch_id="L-stop")
        self.assertClaimRefused("launch_stopped", launch_id="L-stop", stop_check=lambda claim: "goal stop requested")
        # A pending grant fenced at control version 3 stays invalid after a stop/resume bumps it to 4.
        self.issue(launch_id="L-fenced", goal_control_version=3)
        self.assertClaimRefused("goal_control_version_changed", launch_id="L-fenced", current_goal_control_version=4)
        self.assertClaimRefused("launch_not_pending", launch_id="L-fenced", current_goal_control_version=3)
        self.issue(launch_id="L-ok", goal_control_version=4)
        self.assertEqual(self.claim("L-ok", current_goal_control_version=4).claim_status, "claimed")
        # A task that failed after issuance is not launched by the stale grant.
        self.issue(launch_id="L-failed", issued_task_state="running")
        self.machine.transition_task("pitloop", "t1", "failed", source="test", reason="worker failed")
        self.assertClaimRefused("task_not_launchable", launch_id="L-failed")

    def test_confirm_and_outcome_are_single_use_without_replay(self):
        self.issue()
        with self.assertRaises(GovernanceError) as raised:
            confirm_launch_claim(self.conn, "L1")
        self.assertEqual(raised.exception.code, "launch_not_claimed")
        self.assertEqual(self.claim().claim_status, "claimed")
        self.assertEqual(confirm_launch_claim(self.conn, "L1", actor="runner").claim_status, "confirmed")
        settled = record_launch_outcome(self.conn, "L1", "exited", "exit 0", actor="runner")
        self.assertEqual((settled.claim_status, settled.outcome), ("confirmed", "exited"))
        with self.assertRaises(GovernanceError) as raised:
            record_launch_outcome(self.conn, "L1", "exited", "again")
        self.assertEqual(raised.exception.code, "launch_outcome_recorded")
        self.assertClaimRefused("launch_already_claimed")
        self.assertEqual([kind for kind, _ in self.events()], ["issued", "claimed", "confirmed", "outcome", "refused"])
        # A claim that crashed before any process started is consumed as "failed".
        self.issue(launch_id="L2")
        self.claim("L2")
        crashed = record_launch_outcome(self.conn, "L2", "error", "crashed before launch")
        self.assertEqual(crashed.claim_status, "failed")
        self.assertClaimRefused("launch_already_claimed", launch_id="L2")
        self.assertClaimRefused("unknown_launch_id", launch_id="never-issued")
        self.assertEqual(get_launch_claim(self.conn, "L1").policy_version, LAUNCH_POLICY_VERSION)


# =========================================================================== nested run --pool -> inplace


class _RecordingPool:
    instances: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.argv = None
        _RecordingPool.instances.append(self)

    def launch(self, plan, *, task_id, wait=False):
        self.argv = list(self.kwargs["ocx_argv_builder"]("w9:p1"))
        return SimpleNamespace(pane_id="w9:p1", message="handed off to the pool pane")


class _RecordingInPlace:
    """Records launches; confirms the start via on_launch exactly like the real in-place backend."""

    name = "inplace"
    launches: list = []
    observations: list = []
    crash_before_start = False
    observe = None

    def __init__(self, *args, **kwargs):
        pass

    def is_available(self):
        return True

    def launch(self, plan, *, task_id, wait=True, on_launch=None):
        _RecordingInPlace.launches.append((task_id, list(plan.argv)))
        if _RecordingInPlace.crash_before_start:
            from ocx.backends import BackendError

            raise BackendError("simulated crash after the claim, before the worker started")
        _RecordingInPlace.observations.append(("before_start", _RecordingInPlace.observe()))
        on_launch(4242)
        _RecordingInPlace.observations.append(("after_start", _RecordingInPlace.observe()))
        from ocx.schema import BackendHandle

        return BackendHandle(backend="inplace", pid=4242, exit_code=0, message="worker done")


class NestedPoolLaunchTests(IsolatedTestCase):
    """`run --pool` hands off only; the nested `run --backend inplace --launch-id` claims and launches."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        home = self.root / "home"
        home.mkdir()
        env = patch.dict(os.environ, {"HOME": str(home), "OCX_AUTO_MW": "0", "PITLOOP_AUTO_MW": "0",
                                      "PITLOOP_PROFILES_PATH": str(self.root / "no-profiles.toml"),
                                      "CODEX_HOME": str(home / ".codex")})
        env.start()
        self.addCleanup(env.stop)
        for name in ("HERDR_PANE_ID", "PITLOOP_PROFILE", "OCX_CONFIG_PATH"):
            os.environ.pop(name, None)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for args in (("init", "-b", "main"), ("config", "user.name", "Test"), ("config", "user.email", "t@example.invalid")):
            self.git(*args)
        (self.repo / "module.py").write_text("value = 0\n")
        self.git("add", ".")
        self.git("commit", "-m", "base")
        base = self.git("rev-parse", "HEAD")
        self.db = self.root / "tasks.db"
        self.state = self.root / "state.json"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({}))
        with TaskStateMachine(self.db, self.state) as machine:
            machine.create_task(build_contract(
                task_id="candidate", project="sample", repo_root=self.repo, worktree=self.repo,
                goal="Handle input", base_ref="main", base_sha=base, tier=2,
                allowed_paths=("module.py",), acceptance_cmd="true", executor="claude",
            ))
        _RecordingPool.instances = []
        _RecordingInPlace.launches = []
        _RecordingInPlace.observations = []
        _RecordingInPlace.crash_before_start = False
        _RecordingInPlace.observe = self.observe
        self.marked = []
        for target, value in (
            ("ocx.cli.ExecutorPoolBackend", _RecordingPool),
            ("ocx.cli.InPlaceBackend", _RecordingInPlace),
            ("ocx.cli.resolve_pool_session", lambda *_a, **_k: ""),
            ("ocx.cli.resolve_pool_tab", lambda *_a, **_k: ""),
            ("ocx.cli.ensure_worktree_trusted", lambda *_a, **_k: {"claude": True, "codex": True}),
            ("ocx.middleware.mark_dispatched", lambda *_a, **k: self.marked.append(k.get("launcher")) or {}),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def invoke(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(argv)
        output = stdout.getvalue().strip()
        payload = json.loads(output.splitlines()[-1]) if output.startswith("{") else None
        return code, payload, stderr.getvalue()

    def observe(self):
        conn = sqlite3.connect(self.db)
        try:
            ensure_governance_schema(conn)
            state = conn.execute("SELECT state FROM tasks WHERE task_id = 'candidate'").fetchone()[0]
            claims = conn.execute("SELECT claim_status FROM launch_claims ORDER BY created_at").fetchall()
            return state, [c[0] for c in claims], list(self.marked)
        finally:
            conn.close()

    def task_state(self):
        return self.observe()[0]

    def claims(self):
        conn = sqlite3.connect(self.db)
        try:
            return list_launch_claims(conn)
        finally:
            conn.close()

    def events(self, launch_id):
        conn = sqlite3.connect(self.db)
        try:
            return [(e["event_kind"], (e["reason"] or "").split(":")[0]) for e in list_launch_claim_events(conn, launch_id)]
        finally:
            conn.close()

    def running_transitions(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(
                "SELECT source FROM task_events WHERE task_id = 'candidate' AND to_state = 'running' ORDER BY rowid"
            ).fetchall()
        finally:
            conn.close()

    def pool_handoff(self):
        code, payload, error = self.invoke([
            "--db", str(self.db), "--state-out", str(self.state), "run", "candidate", "--pool",
            "--executor", "claude", "--config-path", str(self.config), "--json",
        ])
        self.assertEqual(code, 0, error)
        self.assertEqual(len(_RecordingPool.instances), 1)
        nested = _RecordingPool.instances[0].argv
        self.assertIsNotNone(nested)
        return payload, nested[1:]  # drop the ocx2 binary path

    def test_outer_pool_handoff_never_marks_dispatched_or_running(self):
        payload, nested = self.pool_handoff()
        self.assertTrue(payload["handoff"])
        self.assertEqual(payload["task"]["state"], "queued")
        self.assertEqual(self.marked, [], "pool handoff is not a dispatched launch")
        self.assertEqual(self.running_transitions(), [])
        [claim] = self.claims()
        self.assertEqual((claim.claim_status, claim.role, claim.executor, claim.launch_id),
                         ("pending", "worker", "claude", payload["launch_id"]))
        self.assertEqual(nested[nested.index("--launch-id") + 1], claim.launch_id)
        self.assertEqual(nested[nested.index("--backend") + 1], "inplace")
        self.assertEqual(_RecordingInPlace.launches, [])

    def test_nested_inplace_claims_then_marks_running_once_on_launch_confirmation(self):
        _payload, nested = self.pool_handoff()
        code, result, error = self.invoke([*nested, "--json"])
        self.assertEqual(code, 0, error)
        self.assertEqual(len(_RecordingInPlace.launches), 1)
        # Claimed (not yet dispatched/running) until the backend confirms the process started.
        self.assertEqual(_RecordingInPlace.observations[0], ("before_start", ("queued", ["claimed"], [])))
        self.assertEqual(_RecordingInPlace.observations[1],
                         ("after_start", ("running", ["confirmed"], ["cli:run:inplace"])))
        self.assertEqual(self.marked, ["cli:run:inplace"])
        self.assertEqual([r[0] for r in self.running_transitions()], ["run:inplace"], "running exactly once")
        [claim] = self.claims()
        self.assertEqual((claim.claim_status, claim.outcome, claim.claimed_by), ("confirmed", "exited", "cli:run:inplace"))
        self.assertEqual([kind for kind, _ in self.events(claim.launch_id)], ["issued", "claimed", "confirmed", "outcome"])
        self.assertEqual(result["task"]["state"], "running")
        # The same launch id is never replayed.
        code, _, error = self.invoke([*nested, "--json"])
        self.assertEqual(code, 1)
        self.assertIn("launch_already_claimed", error)
        self.assertEqual(len(_RecordingInPlace.launches), 1)
        self.assertEqual(self.marked, ["cli:run:inplace"])

    def assertLateRefusal(self, nested, code_text):
        code, _, error = self.invoke([*nested, "--json"])
        self.assertEqual(code, 1, error)
        self.assertIn(code_text, error)
        self.assertEqual(_RecordingInPlace.launches, [], "zero worker processes")
        self.assertEqual(self.marked, [], "zero dispatched records")
        self.assertEqual([r for r in self.running_transitions() if r[0] == "run:inplace"], [], "zero running")

    def test_late_refusals_launch_nothing(self):
        cases = ("expired", "changed_target", "amended_contract", "stopped")
        for case in cases:
            with self.subTest(case):
                _RecordingPool.instances = []
                _payload, nested = self.pool_handoff()
                launch_id = nested[nested.index("--launch-id") + 1]
                conn = sqlite3.connect(self.db)
                try:
                    if case == "expired":
                        conn.execute("UPDATE launch_claims SET expires_at = '2020-01-01T00:00:00Z' WHERE launch_id = ?",
                                     (launch_id,))
                        expected = "launch_claim_expired"
                    elif case == "changed_target":
                        nested[nested.index("--executor") + 1] = "codex"
                        index = nested.index("--model")
                        del nested[index:index + 2]
                        nested.remove("--model-resolved")
                        expected = "launch_target_changed"
                    elif case == "amended_contract":
                        conn.execute("UPDATE tasks SET acceptance_cmd = 'false' WHERE task_id = 'candidate'")
                        expected = "contract_changed"
                    else:
                        conn.execute("UPDATE tasks SET state = 'held' WHERE task_id = 'candidate'")
                        expected = "task_not_launchable"
                    conn.commit()
                finally:
                    conn.close()
                self.assertLateRefusal(nested, expected)
                self.assertEqual(self.events(launch_id)[-1], ("refused", expected))
                conn = sqlite3.connect(self.db)
                try:
                    conn.execute("UPDATE tasks SET state = 'queued', acceptance_cmd = 'true' WHERE task_id = 'candidate'")
                    conn.commit()
                finally:
                    conn.close()

    def test_crash_after_claim_consumes_the_launch_without_replay(self):
        _payload, nested = self.pool_handoff()
        _RecordingInPlace.crash_before_start = True
        code, _, error = self.invoke([*nested, "--json"])
        self.assertNotEqual(code, 0)
        self.assertIn("simulated crash", error)
        [claim] = self.claims()
        self.assertEqual((claim.claim_status, claim.outcome), ("failed", "error"))
        self.assertEqual(self.marked, [])
        self.assertEqual(self.task_state(), "queued")
        _RecordingInPlace.crash_before_start = False
        code, _, error = self.invoke([*nested, "--json"])
        self.assertEqual(code, 1)
        self.assertIn("launch_already_claimed", error)
        self.assertEqual(len(_RecordingInPlace.launches), 1, "the retry with the same launch id started nothing")
        self.assertEqual(self.marked, [])
        self.assertEqual(self.running_transitions(), [])


# =========================================================================== two-phase owner-mediated fallback


def model_not_found(model):
    return lambda command: subprocess.CompletedProcess(command, 1, "", f"error: model '{model}' not found")


def approve_for(files, *, envelope_model=None):
    def respond(command):
        review = {"verdict": "approve", "summary": "fallback reviewed", "blockers": [], "notes": [],
                  "reviewed_files": list(files)}
        stdout = json.dumps(review)
        if envelope_model is not None:
            stdout = json.dumps({"type": "result", "result": stdout,
                                 "modelUsage": {envelope_model: {"canonicalModel": envelope_model}}})
        return subprocess.CompletedProcess(command, 0, stdout, "")
    return respond


class SimulatedCrash(BaseException):
    """A process death between phases (not an Exception, so no handler swallows it)."""


class _RecordingRunner:
    def __init__(self, responses, snapshot=None):
        self.responses = list(responses)
        self.argvs = []
        self.snapshots = []
        self.snapshot = snapshot

    def __call__(self, command, **run_kwargs):
        self.argvs.append(list(command))
        if self.snapshot is not None:
            self.snapshots.append(self.snapshot())
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response(command)


class TwoPhaseFallbackCriticTests(IsolatedTestCase):
    """critic.py: defer_fallback raises instead of launching; the fallback-only path launches once."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = Path(directory.name)
        env = patch.dict(os.environ, {"HOME": str(home), "CODEX_HOME": str(home / ".codex")})
        env.start()
        self.addCleanup(env.stop)
        models = patch("ocx.profile_models.default_models_path", return_value=None)
        models.start()
        self.addCleanup(models.stop)

    def primary(self, runner, *, executor="claude", author_model="claude-opus-5-5", reviewer="codex",
                model="gpt-5.5", **changes):
        arguments = dict(
            base_sha="base-sha", head_sha="head-sha", diff_text="diff --git a/module.py b/module.py\n+x\n",
            round_num=2, max_rounds=2, reviewer=reviewer, model=model, runner=runner, now_iso=NOW,
            load_base_rules=False, enforce_opposite_vendor=True, require_coverage=True,
            changed_files=["module.py"], defer_fallback=True, attempt_id=1, contract_fingerprint="fp-1",
        )
        arguments.update(changes)
        return run_critic_review(managed_task(executor=executor, model=author_model), **arguments)

    def assertSecondaryArgv(self, argv, rejected):
        self.assertNotIn("--model", argv)
        self.assertNotIn(rejected, argv)

    def test_codex_shape_defers_then_launches_exactly_one_fallback(self):
        runner = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"])])
        with self.assertRaises(CriticFallbackRequested) as raised:
            self.primary(runner)
        self.assertEqual(len(runner.argvs), 1, "no inline second process")
        self.assertEqual(runner.argvs[0][:3], ["codex", "exec", "--cd"])
        self.assertEqual(runner.argvs[0][runner.argvs[0].index("--model") + 1], "gpt-5.5")
        request = raised.exception.request
        self.assertEqual((request.chosen_reviewer, request.requested_model, len(request.primary_attempts)),
                         ("codex", "gpt-5.5", 1))
        self.assertEqual((request.attempt_id, request.contract_fingerprint), (1, "fp-1"))
        report = run_critic_fallback_review(request)
        self.assertEqual(len(runner.argvs), 2, "strictly two process launches")
        secondary = runner.argvs[1]
        self.assertEqual(secondary[:3], ["codex", "exec", "--cd"])
        self.assertSecondaryArgv(secondary, "gpt-5.5")
        self.assertEqual((report.verdict, report.round_num, report.attempt_id), ("approve", 2, 1))
        self.assertIn("model_fallback", [note.category for note in report.notes])
        self.assertNotEqual(report.reviewer_executed_model, "gpt-5.5")
        self.assertEqual(report.reviewer_requested_model, "gpt-5.5")
        self.assertIn("unavailable", report.fallback_reason)
        self.assertEqual(report.created_at, NOW)

    def test_claude_shape_records_the_runtime_model_never_the_rejected_one(self):
        runner = _RecordingRunner([
            model_not_found("claude-opus-5-5"), approve_for(["module.py"], envelope_model="claude-sonnet-5-5"),
        ])
        with self.assertRaises(CriticFallbackRequested) as raised:
            self.primary(runner, executor="codex", author_model="gpt-5.5", reviewer="claude", model="claude-opus-5-5")
        report = run_critic_fallback_review(raised.exception.request)
        self.assertEqual([argv[:2] for argv in runner.argvs], [["claude", "-p"], ["claude", "-p"]])
        self.assertEqual(runner.argvs[0][runner.argvs[0].index("--model") + 1], "claude-opus-5-5")
        self.assertSecondaryArgv(runner.argvs[1], "claude-opus-5-5")
        self.assertEqual((report.verdict, report.model, report.reviewer_executed_model),
                         ("approve", "claude-sonnet-5-5", "claude-sonnet-5-5"))
        self.assertEqual(report.reviewer_provider, "anthropic")
        self.assertIn("model_fallback", [note.category for note in report.notes])

    def test_fallback_refused_by_provider_independence_launches_nothing_more(self):
        runner = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"])])
        with self.assertRaises(CriticFallbackRequested) as raised:
            self.primary(runner)
        same_vendor = lambda harness, requested, **kw: "claude-opus-5-5" if requested is None else requested
        with patch("ocx.critic.resolve_executed_model_id", side_effect=same_vendor):
            report = run_critic_fallback_review(raised.exception.request)
        self.assertEqual(len(runner.argvs), 1, "1 attempted primary, 0 secondary processes")
        self.assertEqual(report.verdict, "error")
        self.assertIn("fallback not launched", report.summary)
        self.assertIn("not independent", report.summary)
        self.assertIsNone(report.reviewer_executed_model)

    def test_cost_guard_and_owner_decline_launch_no_secondary(self):
        runner = _RecordingRunner([model_not_found("gpt-5.5")])
        report = self.primary(runner, fallback_cost_guard=lambda cost, status: "review budget exhausted")
        self.assertEqual((report.verdict, len(runner.argvs)), ("error", 1))
        self.assertIn("review budget exhausted", report.summary)
        runner = _RecordingRunner([model_not_found("gpt-5.5")])
        with self.assertRaises(CriticFallbackRequested) as raised:
            self.primary(runner)
        declined = decline_critic_fallback(raised.exception.request, "task contract changed during the review")
        self.assertEqual((declined.verdict, declined.round_num, len(runner.argvs)), ("error", 2, 1))
        self.assertIn("task contract changed", declined.summary)
        self.assertIsNone(declined.reviewer_executed_model)

    def test_secondary_timeout_is_an_error_report_for_the_same_round(self):
        runner = _RecordingRunner([model_not_found("gpt-5.5"), subprocess.TimeoutExpired("codex", 1)])
        with self.assertRaises(CriticFallbackRequested) as raised:
            self.primary(runner)
        report = run_critic_fallback_review(raised.exception.request)
        self.assertEqual((report.verdict, report.round_num, len(runner.argvs)), ("error", 2, 2))
        self.assertIn("TimeoutExpired", report.summary)


class TwoPhaseFallbackCliTests(_CliReviewCase):
    """CLI review: durable claims before each critic process; the owner phase runs the fallback."""

    def setUp(self):
        super().setUp()
        home = self.root / "home"
        home.mkdir()
        env = patch.dict(os.environ, {"HOME": str(home), "CODEX_HOME": str(home / ".codex"),
                                      "PITLOOP_PROFILES_PATH": str(self.root / "no-profiles.toml")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PITLOOP_PROFILE", None)
        self.config.write_text(json.dumps({}))
        self.process = None

    def critic(self, task, **kwargs):
        self.calls.append(kwargs)
        return run_critic_review(task, runner=self.process, load_base_rules=False, **kwargs)

    def run_review(self, *responses):
        self.process = _RecordingRunner(responses, snapshot=self.launch_claim_rows)
        return self.invoke("review", "--reviewer", "codex", "--model", "gpt-5.5")

    def critic_rows(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT round_num, verdict, summary FROM critic_reviews ORDER BY review_id").fetchall()
        finally:
            conn.close()

    def task_state(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT state FROM tasks WHERE task_id = 'candidate'").fetchone()[0]
        finally:
            conn.close()

    def test_successful_fallback_commits_a_fresh_claim_before_each_process(self):
        self.verify()
        code, payload, error = self.run_review(model_not_found("gpt-5.5"), approve_for(["module.py"]))
        self.assertEqual(code, 0, error or payload)
        before_primary, before_secondary = self.process.snapshots
        self.assertEqual([(r[1], r[2], r[3], r[4]) for r in before_primary], [("reviewer", "codex", None, "claimed")])
        self.assertEqual([(r[1], r[2], r[3], r[4], r[5]) for r in before_secondary], [
            ("reviewer", "codex", None, "confirmed", "model_rejected"),
            ("reviewer", "codex", "gpt-5.5", "claimed", None),
        ])
        self.assertNotEqual(before_secondary[0][0], before_secondary[1][0])
        self.assertEqual(len(self.process.argvs), 2)
        self.assertIn("--model", self.process.argvs[0])
        self.assertNotIn("--model", self.process.argvs[1])
        self.assertNotIn("gpt-5.5", self.process.argvs[1])
        report = payload["report"]
        self.assertEqual((report["verdict"], report["round_num"]), ("approve", 1))
        self.assertIn("model_fallback", [note["category"] for note in report["notes"]])
        self.assertNotEqual(report["reviewer_executed_model"], "gpt-5.5")
        self.assertEqual([r[:2] for r in self.critic_rows()], [(1, "approve")], "one aggregated review round")
        final = self.launch_claim_rows()
        self.assertEqual([(r[4], r[5]) for r in final], [("confirmed", "model_rejected"), ("confirmed", "approve")])

    def test_storage_failure_before_secondary_launch_declines_the_fallback(self):
        self.verify()
        real = cli.issue_and_claim_launch
        calls = []

        def flaky(*args, **kwargs):
            calls.append(kwargs.get("fallback_from"))
            if kwargs.get("fallback_from"):
                raise GovernanceError("claim_storage_failed", "OperationalError: disk I/O error")
            return real(*args, **kwargs)

        with patch("ocx.cli.issue_and_claim_launch", side_effect=flaky):
            code, payload, error = self.run_review(model_not_found("gpt-5.5"), approve_for(["module.py"]))
        self.assertEqual(code, 1, error)
        self.assertEqual(calls, [None, "gpt-5.5"])
        self.assertEqual(len(self.process.argvs), 1, "0 secondary processes")
        self.assertEqual(payload["report"]["verdict"], "error")
        self.assertIn("claim_storage_failed", payload["report"]["summary"])
        self.assertEqual([(r[4], r[5]) for r in self.launch_claim_rows()], [("confirmed", "model_rejected")])
        self.assertEqual([r[1] for r in self.critic_rows()], ["error"], "the primary attempt is retained")
        self.assertEqual(self.task_state(), "needs_you")

    def test_timeouts_keep_the_pre_launch_claims_intact(self):
        self.verify()
        code, payload, _ = self.run_review(subprocess.TimeoutExpired("codex", 1))
        self.assertEqual((code, payload["report"]["verdict"]), (1, "error"))
        self.assertEqual([(r[1], r[4], r[5]) for r in self.launch_claim_rows()], [("reviewer", "confirmed", "error")])
        code, payload, _ = self.run_review(model_not_found("gpt-5.5"), subprocess.TimeoutExpired("codex", 1))
        self.assertEqual((code, payload["report"]["verdict"]), (1, "error"))
        self.assertIn("TimeoutExpired", payload["report"]["summary"])
        rows = self.launch_claim_rows()
        self.assertEqual([(r[3], r[4], r[5]) for r in rows], [
            (None, "confirmed", "error"), (None, "confirmed", "model_rejected"), ("gpt-5.5", "confirmed", "error"),
        ])
        self.assertEqual(len(self.process.argvs), 2)

    def assertNoReplay(self, launch_ids):
        conn = sqlite3.connect(self.db)
        try:
            for launch_id in launch_ids:
                with self.assertRaises(GovernanceError) as raised:
                    claim_authorized_launch(conn, launch_id=launch_id, role="reviewer", executor="codex",
                                            claimed_by="restart", project="sample", task_id="candidate", attempt_id=1)
                self.assertEqual(raised.exception.code, "launch_already_claimed")
        finally:
            conn.close()

    def test_crash_between_primary_and_fallback_keeps_the_audit_trail(self):
        self.verify()
        with patch("ocx.cli._owner_critic_fallback", side_effect=SimulatedCrash()):
            with self.assertRaises(SimulatedCrash):
                self.run_review(model_not_found("gpt-5.5"), approve_for(["module.py"]))
        rows = self.launch_claim_rows()
        self.assertEqual([(r[3], r[4], r[5]) for r in rows], [(None, "confirmed", "model_rejected")])
        self.assertEqual(len(self.process.argvs), 1)
        self.assertNoReplay([rows[0][0]])

    def test_crash_after_the_fallback_claim_keeps_it_consumed_without_replay(self):
        self.verify()
        with patch("ocx.cli.run_critic_fallback_review", side_effect=SimulatedCrash()):
            with self.assertRaises(SimulatedCrash):
                self.run_review(model_not_found("gpt-5.5"), approve_for(["module.py"]))
        rows = self.launch_claim_rows()
        self.assertEqual([(r[3], r[4]) for r in rows], [(None, "confirmed"), ("gpt-5.5", "claimed")])
        self.assertEqual(len(self.process.argvs), 1, "the crash happened before the secondary process")
        self.assertNoReplay([row[0] for row in rows])

    def test_unprovable_provider_independence_refuses_before_any_secondary_claim(self):
        self.verify()
        same_vendor = lambda harness, requested, **kw: "claude-opus-5-5" if requested in (None, "auto") else requested
        with patch("ocx.critic.resolve_executed_model_id", side_effect=same_vendor):
            code, payload, _ = self.run_review(model_not_found("gpt-5.5"), approve_for(["module.py"]))
        self.assertEqual((code, payload["report"]["verdict"], len(self.process.argvs)), (1, "error", 1))
        self.assertIn("not independent", payload["report"]["summary"])
        self.assertEqual([(r[3], r[5]) for r in self.launch_claim_rows()], [(None, "model_rejected")])

    def test_contract_drift_refuses_the_fallback(self):
        self.verify()

        def drift_then_reject(command):
            conn = sqlite3.connect(self.db)
            try:
                conn.execute("UPDATE tasks SET acceptance_cmd = 'false' WHERE task_id = 'candidate'")
                conn.commit()
            finally:
                conn.close()
            return model_not_found("gpt-5.5")(command)

        code, payload, _ = self.run_review(drift_then_reject, approve_for(["module.py"]))
        self.assertEqual((code, payload["report"]["verdict"], len(self.process.argvs)), (1, "error", 1))
        self.assertIn("contract changed", payload["report"]["summary"])
        self.assertEqual(len(self.launch_claim_rows()), 1, "no secondary claim")


class _McpGateCase(IsolatedTestCase):
    """A real PitloopMcpServer over a real Git repo; the critic process is a recording stub."""

    def setUp(self):
        from ocx.mcp_server import PitloopMcpServer

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name).resolve()
        home = self.tmp / "home"
        home.mkdir()
        env = patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid", "HOME": str(home), "CODEX_HOME": str(home / ".codex"),
            "PITLOOP_PROFILES_PATH": str(self.tmp / "no-profiles.toml"), "OCX_AUTO_MW": "0", "PITLOOP_AUTO_MW": "0",
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PITLOOP_PROFILE", None)
        self.db = self.tmp / "ocx.db"
        self.config = self.tmp / "config.json"
        self.config.write_text(json.dumps({}))
        self.server = PitloopMcpServer(
            db_path=self.db, state_path=self.tmp / "state.json", config_path=self.config,
            skills_dir=self.tmp / "no-global-skills",
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="name status\n", stderr=""),
        )
        repo = self.tmp / "repos" / "demo-repo"
        repo.mkdir(parents=True)
        self.git(repo, "init", "-q", "-b", "main")
        (repo / "README.md").write_text("demo\n")
        (repo / "src").mkdir()
        (repo / "src" / "__init__.py").write_text("")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "init")
        payload, is_error = self.call("pitloop_dispatch", {
            "task_id": "task-one", "repo": str(repo), "goal": "Add a helper module", "allowed_paths": ["src/"],
            "acceptance_cmd": f"{os.sys.executable} -c \"import sys; sys.exit(0)\"", "tier": 2, "executor": "claude",
        })
        self.assertFalse(is_error, payload)
        worktree = Path(payload["task"]["worktree"])
        (worktree / "src" / "helper.py").write_text("VALUE = 1\n")
        self.git(worktree, "add", "-A")
        self.git(worktree, "commit", "-q", "-m", "work")

    @staticmethod
    def git(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()

    def call(self, name, arguments):
        reply = self.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": name, "arguments": arguments}})
        result = reply["result"]
        return json.loads(result["content"][0]["text"]), result["isError"]

    def query(self, sql):
        conn = sqlite3.connect(self.db)
        try:
            ensure_governance_schema(conn)
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def claim_rows(self):
        return self.query("SELECT launch_id, role, executor, fallback_from, claim_status, outcome FROM launch_claims "
                          "ORDER BY created_at, rowid")

    def recording_runner(self, *responses):
        runner = _RecordingRunner(responses, snapshot=self.claim_rows)
        self.server.critic_runner = runner
        return runner


class McpGateGovernanceTests(_McpGateCase):
    def test_gate_pre_flag_cap_refuses_before_any_claim_or_critic(self):
        runner = self.recording_runner(approve_for(["src/helper.py"]))
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True, "max_rounds": 3})
        self.assertTrue(is_error)
        self.assertIn("missing_round_authorization", payload["error"])
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True, "max_rounds": 4,
                                                       "review_auth_id": "unknown"})
        self.assertTrue(is_error)
        self.assertIn("missing_round_authorization", payload["error"])
        self.config.write_text(json.dumps({"review": {"max_rounds_by_tier": {"2": 1}}}))
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True, "max_rounds": 2})
        self.assertTrue(is_error)
        self.assertIn("exceeds the automated cap (1 for tier 2)", payload["error"])
        self.assertEqual(runner.argvs, [])
        self.assertEqual(self.claim_rows(), [])
        self.assertNotIn(("reviewing",), self.query("SELECT state FROM tasks"))
        conn = sqlite3.connect(self.db)
        try:
            record_review_round_authorization(
                conn, project="demo-repo", task_id="task-one", attempt_id=1, scope_kind="review_round_extension",
                extra_rounds=1, base_cap=1, actor="operator", reason="one more review round approved",
                expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), auth_id="rra-mcp",
            )
        finally:
            conn.close()
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True, "max_rounds": 2,
                                                       "review_auth_id": "rra-mcp"})
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertEqual(payload["stage2"]["review_auth_id"], "rra-mcp")
        self.assertEqual(len(runner.argvs), 1)
        self.assertEqual([(r[1], r[4], r[5]) for r in self.claim_rows()], [("reviewer", "confirmed", "approve")])

    def assertFallbackGate(self, parallel):
        runner = self.recording_runner(model_not_found("gpt-6.1-sol"), approve_for(["src/helper.py"]))
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True,
                                                       "parallel_review": parallel})
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertIn("model_fallback", [note["category"] for note in payload["stage2"]["notes"]])
        self.assertEqual(len(runner.argvs), 2, "strictly two process launches")
        self.assertIn("--model", runner.argvs[0])
        self.assertNotIn("--model", runner.argvs[1])
        before_primary, before_secondary = runner.snapshots
        self.assertEqual([(r[1], r[3], r[4]) for r in before_primary], [("reviewer", None, "claimed")])
        self.assertEqual([(r[3], r[4], r[5]) for r in before_secondary], [
            (None, "confirmed", "model_rejected"), ("gpt-6.1-sol", "claimed", None),
        ])
        self.assertEqual(self.query("SELECT round_num, verdict FROM critic_reviews"), [(1, "approve")])

    def test_serial_gate_runs_the_fallback_on_the_owner_thread(self):
        self.assertFallbackGate(parallel=False)

    def test_parallel_gate_runs_the_fallback_on_the_owner_thread(self):
        self.assertFallbackGate(parallel=True)

    def test_parallel_stage1_exception_declines_the_fallback(self):
        from ocx import mcp_server

        runner = self.recording_runner(model_not_found("gpt-6.1-sol"), approve_for(["src/helper.py"]))
        real = mcp_server.run_verification

        def acceptance_crashes(task, **kwargs):
            if task.acceptance_cmd is None:  # the fast checks (acceptance stripped)
                return real(task, **kwargs)
            raise RuntimeError("acceptance runner crashed")

        with patch.object(mcp_server, "run_verification", side_effect=acceptance_crashes):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True,
                                                           "parallel_review": True})
        self.assertTrue(is_error)
        self.assertIn("Stage 1 verification failed to run", payload["error"])
        self.assertEqual(len(runner.argvs), 1, "0 secondary processes")
        self.assertEqual([(r[3], r[4], r[5]) for r in self.claim_rows()], [(None, "confirmed", "model_rejected")])
        self.assertEqual(self.query("SELECT state FROM tasks"), [("needs_you",)], "left reviewing cleanly")



# =========================================================================== Rev 4 Codex R2 regressions


def changes_for(files):
    def respond(command):
        review = {"verdict": "changes_requested", "summary": "needs work", "blockers": [blocker(files[0])],
                  "notes": [], "reviewed_files": list(files)}
        return subprocess.CompletedProcess(command, 0, json.dumps(review), "")
    return respond


def grant(db, **changes):
    arguments = dict(
        project="sample", task_id="candidate", attempt_id=1, scope_kind="review_round_extension", extra_rounds=1,
        base_cap=2, actor="operator", reason="recorded human decision",
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    )
    arguments.update(changes)
    conn = sqlite3.connect(db)
    try:
        return record_review_round_authorization(conn, **arguments)
    finally:
        conn.close()


def change_grant(db, auth_id, how):
    """Revoke or expire a persisted grant from another connection (a human or another process)."""
    conn = sqlite3.connect(db)
    try:
        if how == "revoke":
            revoke_review_round_authorization(conn, auth_id)
        else:
            conn.execute("UPDATE review_round_authorizations SET expires_at = '2020-01-01T00:00:00Z' WHERE auth_id = ?",
                         (auth_id,))
            conn.commit()
    finally:
        conn.close()


def claim_details(db):
    conn = sqlite3.connect(db)
    try:
        ensure_governance_schema(conn)
        cursor = conn.execute(
            "SELECT role, executor, fallback_from, claim_status, confirmed_at, outcome FROM launch_claims "
            "ORDER BY created_at, rowid")
        names = [c[0] for c in cursor.description]
        return [SimpleNamespace(**dict(zip(names, row))) for row in cursor.fetchall()]
    finally:
        conn.close()


class R2DecisionTests(GovernanceTestCase):
    """R2-1 a grant never raises an explicit cap; R2-2 a configured 0 stays 0; R2-4a the live row wins."""

    def setUp(self):
        super().setUp()
        for auth_id, extra, base in (("rra-2", 2, 2), ("rra-zero", 1, 0)):
            record_review_round_authorization(
                self.conn, project="pitloop", task_id="t1", attempt_id=1, scope_kind="review_round_extension",
                extra_rounds=extra, base_cap=base, actor="operator", reason="recorded human decision",
                expires_at="2026-12-16T00:00:00Z", auth_id=auth_id, now_utc=NOW,
            )

    def decide(self, **changes):
        arguments = dict(project="pitloop", task_id="t1", attempt_id=1, requested_round=1, approved_base_cap=2,
                         requested_max_rounds=None, auth_id=None, conn=self.conn, now_utc=NOW)
        arguments.update(changes)
        return decide_scoped_round_limit(**arguments)

    def assertRefused(self, code, **changes):
        with self.assertRaises(GovernanceError) as raised:
            self.decide(**changes)
        self.assertEqual(raised.exception.code, code, raised.exception)

    def test_grant_never_raises_an_explicit_requested_cap(self):
        # Base 2 + extra 2 (authorized limit 4), --max-rounds 3: the effective cap is 3.
        decision = self.decide(requested_round=3, requested_max_rounds=3, auth_id="rra-2")
        self.assertEqual((decision.round_limit, decision.auth_id), (3, "rra-2"))
        self.assertEqual(self.decide(requested_round=1, requested_max_rounds=3, auth_id="rra-2").round_limit, 3)
        self.assertRefused("round_exceeds_authorized_extension", requested_round=4, requested_max_rounds=3,
                           auth_id="rra-2")
        self.assertEqual(self.decide(requested_round=4, requested_max_rounds=4, auth_id="rra-2").round_limit, 4)
        self.assertEqual(self.decide(requested_round=3, auth_id="rra-2").round_limit, 4)
        self.assertRefused("round_exceeds_authorized_extension", requested_round=3, requested_max_rounds=5,
                           auth_id="rra-2")

    def test_configured_zero_cap_is_preserved_and_needs_a_grant(self):
        self.assertEqual(approved_base_round_cap(2, 0), 0)
        self.assertEqual([approved_base_round_cap(2, cap) for cap in (None, 1, 5)], [2, 1, 2])
        with self.assertRaises(GovernanceError):
            approved_base_round_cap(2, -1)
        self.assertRefused("missing_round_authorization", approved_base_cap=0)
        decision = self.decide(approved_base_cap=0, auth_id="rra-zero")
        self.assertEqual((decision.approved_base_cap, decision.round_limit, decision.auth_id), (0, 1, "rra-zero"))
        self.assertRefused("round_exceeds_authorized_extension", requested_round=2, approved_base_cap=0,
                           auth_id="rra-zero")

    def test_the_persisted_row_beats_a_snapshot_when_the_database_is_available(self):
        snapshot = load_review_round_authorization(self.conn, "rra-2")
        self.assertTrue(revoke_review_round_authorization(self.conn, "rra-2", now_utc=NOW))
        self.assertRefused("authorization_revoked", requested_round=3, auth_id="rra-2", authorization=snapshot)
        expired = load_review_round_authorization(self.conn, "rra-zero")
        self.conn.execute(
            "UPDATE review_round_authorizations SET expires_at = '2020-01-01T00:00:00Z' WHERE auth_id = 'rra-zero'")
        self.conn.commit()
        self.assertRefused("authorization_expired", approved_base_cap=0, auth_id="rra-zero", authorization=expired)
        # A snapshot is only an internal post-validation input (no connection, a worker thread).
        self.assertEqual(self.decide(requested_round=3, auth_id="rra-2", authorization=snapshot, conn=None).round_limit, 4)
        self.assertRefused("authorization_scope_mismatch", requested_round=3, auth_id="rra-zero", authorization=snapshot)


class R2CriticTests(GovernanceTestCase):
    """Direct run_critic_review: blank ids (R2-3), zero cap (R2-2), live grant (R2-4a), process_started (R2-8)."""

    def setUp(self):
        super().setUp()
        models = patch("ocx.profile_models.default_models_path", return_value=None)
        models.start()
        self.addCleanup(models.stop)
        self.runner = Mock(return_value=subprocess.CompletedProcess(
            args=["fixture-critic"], returncode=0,
            stdout=json.dumps({"verdict": "approve", "summary": "ok", "blockers": [], "notes": []}), stderr="",
        ))
        for auth_id, extra, base in (("rra-1", 1, 2), ("rra-zero", 1, 0)):
            record_review_round_authorization(
                self.conn, project="pitloop", task_id="t1", attempt_id=1, scope_kind="review_round_extension",
                extra_rounds=extra, base_cap=base, actor="operator", reason="recorded human decision",
                expires_at="2026-12-16T00:00:00Z", auth_id=auth_id, now_utc=NOW,
            )

    def review(self, task=None, **changes):
        arguments = dict(
            base_sha="base-sha", head_sha="head-sha", diff_text="diff --git a/module.py b/module.py\n+x\n",
            round_num=3, runner=self.runner, now_iso=NOW, authority_connection=self.conn, authority_now_utc=NOW,
        )
        arguments.update(changes)
        return run_critic_review(task or managed_task(), **arguments)

    def assertScopedRefusal(self, code, **changes):
        with self.assertRaises(ScopedAuthorityError) as raised:
            self.review(**changes)
        self.assertEqual(raised.exception.code, code, raised.exception)
        return raised.exception

    def test_blank_review_auth_id_stays_scoped_and_fails_closed(self):
        for blank in ("", "   "):
            with self.subTest(blank=blank):
                refusal = self.assertScopedRefusal(
                    "missing_round_authorization", review_auth_id=blank,
                    override_reason="Human approved one more review round",
                )
                self.assertIn("free-text explanation cannot extend", str(refusal))
        self.runner.assert_not_called()
        # Inside the base cap a blank id is an ordinary scoped round without any grant.
        report = self.review(review_auth_id=" ", round_num=1)
        self.assertEqual((report.verdict, report.review_auth_id), ("approve", None))

    def test_zero_cap_refuses_free_text_and_runs_only_with_a_grant(self):
        override = "Human approved one more review round"
        # A caller approved_base_cap is accepted only when it equals the derived cap (R1 #2).
        for changes in (dict(configured_tier_cap=0, require_scoped_authority=True),
                        dict(configured_tier_cap=0, approved_base_cap=0)):
            with self.subTest(**{k: str(v) for k, v in changes.items()}):
                self.assertScopedRefusal("missing_round_authorization", round_num=1, override_reason=override, **changes)
        self.runner.assert_not_called()
        for changes in (dict(configured_tier_cap=0), dict(configured_tier_cap=0, approved_base_cap=0)):
            with self.subTest(granted=str(changes)):
                report = self.review(round_num=1, review_auth_id="rra-zero", **changes)
                self.assertEqual((report.verdict, report.review_auth_id), ("approve", "rra-zero"))
        self.assertEqual(self.runner.call_count, 2)
        self.assertScopedRefusal("round_exceeds_authorized_extension", round_num=2, configured_tier_cap=0,
                                 review_auth_id="rra-zero")

    def test_a_revoked_snapshot_never_bypasses_the_live_row(self):
        snapshot = load_review_round_authorization(self.conn, "rra-1")
        revoke_review_round_authorization(self.conn, "rra-1", now_utc=NOW)
        self.assertScopedRefusal("authorization_revoked", review_auth_id="rra-1", review_authorization=snapshot)
        self.runner.assert_not_called()

    def test_process_started_is_true_only_when_a_critic_process_ran(self):
        common = dict(round_num=1, reviewer="codex", model="gpt-5.5", load_base_rules=False)
        refused = self.review(task=managed_task(model="claude-opus-5-5"), enforce_opposite_vendor=True,
                              **{**common, "reviewer": "claude", "model": "claude-opus-5-5"})
        oversized = self.review(max_diff_chars=1, **common)
        self.runner.assert_not_called()
        self.runner.side_effect = FileNotFoundError(2, "No such file or directory", "codex")
        startup = self.review(**common)
        self.runner.side_effect = subprocess.TimeoutExpired("codex", 1)
        timed_out = self.review(**common)
        self.runner.side_effect = None
        ran = self.review(**common)
        observed = {name: (r.verdict, r.process_started, r.launch_outcome, launch_claim_settlement(r))
                    for name, r in (("refused", refused), ("oversized", oversized), ("startup", startup),
                                    ("timeout", timed_out), ("ran", ran))}
        self.assertEqual(observed, {
            "refused": ("error", False, "refused", (False, "refused")),
            "oversized": ("error", False, "refused", (False, "refused")),
            "startup": ("error", False, "failed", (False, "failed")),
            "timeout": ("error", True, None, (True, "error")),
            "ran": ("approve", True, None, (True, "approve")),
        })
        self.assertNotIn("process_started", ran.to_dict(), "execution metadata is never serialized")
        # A plain report (no execution metadata) is never treated as a started process.
        self.assertEqual(launch_claim_settlement(CriticReport(
            "p", "t", 1, "codex", "m", "a", "b", "approve", (), (), "ok", 0.1, NOW)), (False, "refused"))


class R2NextStateTests(IsolatedTestCase):
    def test_a_scoped_limit_is_used_without_the_tier_clamp(self):
        report = CriticReport("p", "t", 3, "codex", "m", "a", "b", "changes_requested",
                              (), (), "needs work", 0.1, NOW)
        # The legacy clamp would cap a Tier 2 task at 2 and route round 3 to needs_you.
        self.assertEqual(next_state_from_critic(report, max_rounds=4, tier=2)[0], "needs_you")
        self.assertEqual(next_state_from_critic(report, max_rounds=4, tier=2, scoped_round_limit=4)[0], "running")
        self.assertEqual(next_state_from_critic(replace(report, round_num=4), tier=2, scoped_round_limit=4)[0],
                         "needs_you")


class _R2CliCase(_CliReviewCase):
    """A CLI review case whose critic process is a recording runner (claims are inspected)."""

    def setUp(self):
        super().setUp()
        home = self.root / "home"
        home.mkdir()
        env = patch.dict(os.environ, {"HOME": str(home), "CODEX_HOME": str(home / ".codex"),
                                      "PITLOOP_PROFILES_PATH": str(self.root / "no-profiles.toml")})
        env.start()
        self.addCleanup(env.stop)
        for name in ("PITLOOP_PROFILE", "OCX_MODELS_PATH"):
            os.environ.pop(name, None)
        self.config.write_text(json.dumps({}))
        self.process = _RecordingRunner([])

    def critic(self, task, **kwargs):
        self.calls.append(kwargs)
        return run_critic_review(task, runner=self.process, load_base_rules=False, **kwargs)

    def run_review(self, *args, responses=()):
        self.process = _RecordingRunner(responses)
        return self.invoke("review", *args)

    def task_state(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT state FROM tasks WHERE task_id = 'candidate'").fetchone()[0]
        finally:
            conn.close()


class R2CliScopedReviewTests(_R2CliCase):
    OVERRIDE = "Human approved one more review round"

    def test_blank_review_auth_id_with_override_fails_closed(self):
        self.config.write_text(json.dumps({"review": {"max_rounds_by_tier": {"2": 1}}}))
        self.verify()
        code, payload, error = self.run_review(responses=[changes_for(["module.py"])])
        self.assertEqual((code, payload["report"]["round_num"]), (1, 1), error)
        for blank in ("", "   "):
            with self.subTest(blank=blank):
                code, _, error = self.run_review("--review-auth-id", blank, "--override", self.OVERRIDE,
                                                 responses=[approve_for(["module.py"])])
                self.assertEqual(code, 1)
                self.assertIn("missing_round_authorization", error)
                self.assertIn("free-text explanation cannot extend a review limit under scoped authority", error)
                self.assertEqual(self.process.argvs, [])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.reviews()), 1)
        self.assertEqual(len(claim_details(self.db)), 1, "no claim for a refused round")

    def test_zero_cap_refuses_scoped_free_text_and_records_a_granted_receipt(self):
        self.config.write_text(json.dumps({"review": {"max_rounds_by_tier": {"2": 0}}}))
        self.verify()
        for flags in (("--require-scoped-authority", "--override", self.OVERRIDE),
                      ("--require-scoped-authority", "--force"),
                      ("--review-auth-id", "", "--override", self.OVERRIDE),
                      ("--review-auth-id", "unknown-zero", "--override", self.OVERRIDE)):
            with self.subTest(flags=flags):
                code, _, error = self.run_review(*flags, responses=[approve_for(["module.py"])])
                self.assertEqual(code, 1)
                self.assertIn("missing_round_authorization", error)
                self.assertIn("(0 for tier 2)", error)
        self.assertEqual((self.calls, claim_details(self.db), self.reviews()), ([], [], []))
        grant(self.db, auth_id="rra-zero", base_cap=0, extra_rounds=1)
        code, payload, error = self.run_review("--review-auth-id", "rra-zero", responses=[approve_for(["module.py"])])
        self.assertEqual(code, 0, error or payload)
        self.assertEqual((payload["report"]["round_num"], payload["report"]["review_auth_id"]), (1, "rra-zero"))
        self.assertEqual(json.loads(Path(payload["receipt_path"]).read_text())["review"]["review_auth_id"], "rra-zero")
        self.assertEqual(self.calls[-1]["approved_base_cap"], 0, "the same base cap reaches the critic")
        self.assertEqual([(c.claim_status, c.outcome) for c in claim_details(self.db)], [("confirmed", "approve")])

    def test_granted_rounds_route_to_running_until_the_extended_cap(self):
        self.verify()
        states = []
        for value, flags in ((1, ()), (2, ()), (3, ("--review-auth-id", "rra-4")), (4, ("--review-auth-id", "rra-4"))):
            if value == 3:
                grant(self.db, auth_id="rra-4", base_cap=2, extra_rounds=2)
            if value > 1:
                self.change(f"value = {value}\n")
                self.verify()
            code, payload, error = self.run_review(*flags, responses=[changes_for(["module.py"])])
            self.assertEqual(code, 1, error)
            states.append((payload["report"]["round_num"], payload["report"]["verdict"], payload["task"]["state"]))
        self.assertEqual(states, [
            (1, "changes_requested", "running"), (2, "changes_requested", "needs_you"),
            (3, "changes_requested", "running"), (4, "changes_requested", "needs_you"),
        ])
        self.change("value = 5\n")
        self.verify()
        code, _, error = self.run_review("--review-auth-id", "rra-4", responses=[approve_for(["module.py"])])
        self.assertEqual(code, 1)
        self.assertIn("round_exceeds_authorized_extension", error)
        self.assertEqual(len(self.process.argvs), 0)


class R2CliLaunchClaimTests(_R2CliCase):
    """R2-4b live grant before each claim, R2-8 confirmation only on start, R2-9 canonical binding."""

    def scoped_fallback(self, how):
        grant(self.db, auth_id="rra-fb", base_cap=2, extra_rounds=1)
        self.verify()

        def reject_after_the_grant_changed(command):
            change_grant(self.db, "rra-fb", how)
            return model_not_found("gpt-5.5")(command)

        code, payload, error = self.run_review(
            "--reviewer", "codex", "--model", "gpt-5.5", "--review-auth-id", "rra-fb", "--max-rounds", "3",
            responses=[reject_after_the_grant_changed, approve_for(["module.py"])],
        )
        self.assertEqual(code, 1, error)
        self.assertEqual(len(self.process.argvs), 1, "1 attempted primary, 0 secondary processes")
        self.assertEqual(payload["report"]["verdict"], "error")
        self.assertIn(f"authorization_{how}d" if how == "revoke" else "authorization_expired",
                      payload["report"]["summary"])
        self.assertEqual([(c.fallback_from, c.claim_status, c.outcome) for c in claim_details(self.db)], [
            (None, "confirmed", "model_rejected"), ("gpt-5.5", "refused", None),
        ])

    def test_grant_revoked_between_primary_and_fallback_refuses_the_secondary(self):
        self.scoped_fallback("revoke")

    def test_grant_expired_between_primary_and_fallback_refuses_the_secondary(self):
        self.scoped_fallback("expire")

    def test_grant_revoked_before_the_primary_claim_launches_nothing(self):
        grant(self.db, auth_id="rra-pre", base_cap=2, extra_rounds=1)
        self.verify()
        real = cli.resolve_primary_critic_target

        def revoke_then_resolve(*args, **kwargs):
            change_grant(self.db, "rra-pre", "revoke")  # after the pre-flag decision, before the claim
            return real(*args, **kwargs)

        with patch("ocx.cli.resolve_primary_critic_target", side_effect=revoke_then_resolve):
            code, _, error = self.run_review("--reviewer", "codex", "--model", "gpt-5.5", "--review-auth-id", "rra-pre",
                                             "--max-rounds", "3", responses=[approve_for(["module.py"])])
        self.assertEqual(code, 1)
        self.assertIn("authorization_revoked", error)
        self.assertEqual((self.process.argvs, self.calls), ([], []))
        self.assertEqual([(c.executor, c.claim_status) for c in claim_details(self.db)], [("codex", "refused")])
        self.assertNotEqual(self.task_state(), "reviewing")

    def test_claims_are_confirmed_only_when_the_critic_process_started(self):
        self.verify()
        cases = (
            ("pre_launch_refusal", ("--reviewer", "claude"), [], ("claude", "failed", False, "refused"), 0),
            ("startup_error", ("--reviewer", "codex", "--model", "gpt-5.5"),
             # The spawn was attempted (1 runner call) but no process started.
             [FileNotFoundError(2, "No such file or directory", "codex")], ("codex", "failed", False, "failed"), 1),
            ("timeout_after_start", ("--reviewer", "codex", "--model", "gpt-5.5"),
             [subprocess.TimeoutExpired("codex", 1)], ("codex", "confirmed", True, "error"), 1),
        )
        for name, flags, responses, expected, attempts in cases:
            with self.subTest(name):
                code, payload, error = self.run_review(*flags, responses=responses)
                self.assertEqual((code, payload["report"]["verdict"]), (1, "error"), error)
                self.assertEqual(len(self.process.argvs), attempts)
                claim = claim_details(self.db)[-1]
                self.assertEqual((claim.executor, claim.claim_status, claim.confirmed_at is not None, claim.outcome),
                                 expected)

    def test_automatic_and_remapped_reviewers_bind_the_executed_canonical_reviewer(self):
        models = self.root / "models.toml"
        models.write_text('[critics.adversarial]\nclaude = ["codex", "gpt-6.1-sol"]\n', encoding="utf-8")
        self.verify()
        for name, env in (("auto", {}), ("adversarial_remap", {"OCX_MODELS_PATH": str(models)})):
            with self.subTest(name), patch.dict(os.environ, env), \
                    patch("ocx.critic.is_executable_available", return_value=True):
                code, payload, error = self.run_review(responses=[approve_for(["module.py"])])
                self.assertEqual(code, 0, error or payload)
                [argv] = self.process.argvs
                claim = claim_details(self.db)[-1]
                self.assertNotEqual(claim.executor, "auto")
                self.assertEqual(claim.executor, payload["report"]["reviewer"])
                self.assertEqual(argv[0], claim.executor)
                if name == "adversarial_remap":
                    self.assertEqual((claim.executor, argv[argv.index("--model") + 1]), ("codex", "gpt-6.1-sol"))
                    self.assertEqual(payload["report"]["reviewer_requested_model"], "gpt-6.1-sol")
                self.change(f"value = {len(self.reviews()) + 10}\n")
                self.verify()


class R2ReviewAdmissionTests(_R2CliCase):
    """R2-5: CLI review and MCP gate share one DB-backed admission lock per task."""

    def mcp_server(self):
        from ocx.mcp_server import PitloopMcpServer

        return PitloopMcpServer(
            db_path=self.db, state_path=self.state, config_path=self.config, skills_dir=self.root / "no-skills",
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
        )

    def lock_rows(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(REVIEW_ADMISSION_LOCK_DDL)
            return conn.execute("SELECT project, task_id, owner FROM mcp_review_locks").fetchall()
        finally:
            conn.close()

    def test_concurrent_cli_and_mcp_invocations_cannot_spend_the_same_round(self):
        grant(self.db, auth_id="rra-lock", base_cap=2, extra_rounds=1)
        self.verify()
        concurrent = {}
        server = self.mcp_server()

        def primary_runs_while_others_try(command):
            # Both contenders start while the first review holds the lock (its critic is running).
            concurrent["cli"] = self.invoke("review", "--review-auth-id", "rra-lock", "--max-rounds", "3")
            reply = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "pitloop_gate", "arguments": {"task_id": "candidate", "run_review": True,
                                                      "review_auth_id": "rra-lock", "max_rounds": 3}}})
            concurrent["mcp"] = reply["result"]
            return approve_for(["module.py"])(command)

        code, payload, error = self.run_review("--review-auth-id", "rra-lock", "--max-rounds", "3",
                                               responses=[primary_runs_while_others_try])
        self.assertEqual(code, 0, error or payload)
        cli_code, _, cli_error = concurrent["cli"]
        self.assertEqual(cli_code, 1)
        self.assertIn("already in progress", cli_error)
        self.assertTrue(concurrent["mcp"]["isError"])
        self.assertIn("already in progress", concurrent["mcp"]["content"][0]["text"])
        self.assertEqual(len(self.process.argvs), 1, "exactly one critic started")
        self.assertEqual(len(self.calls), 1, "the second invocation never reached the critic")
        self.assertEqual([(r[1], r[2]) for r in self.reviews()], [(1, "approve")])
        self.assertEqual(len(claim_details(self.db)), 1)
        self.assertEqual(self.lock_rows(), [], "released after the review")

    def test_two_connections_race_for_the_lock_and_exactly_one_wins(self):
        barrier = threading.Barrier(2)
        results = []

        def contender():
            conn = sqlite3.connect(self.db, timeout=15)
            try:
                barrier.wait()
                results.append(("ok", acquire_review_admission_lock(conn, "sample", "candidate")))
            except GovernanceError as error:
                results.append(("refused", error.code))
            finally:
                conn.close()

        threads = [threading.Thread(target=contender) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(sorted(kind for kind, _ in results), ["ok", "refused"])
        self.assertIn(("refused", "review_in_progress"), results)
        [owner] = [value for kind, value in results if kind == "ok"]
        conn = sqlite3.connect(self.db)
        try:
            release_review_admission_lock(conn, "sample", "candidate", owner)
            release_review_admission_lock(conn, "sample", "candidate", acquire_review_admission_lock(
                conn, "sample", "candidate"))
        finally:
            conn.close()

    def test_a_live_lock_refuses_and_an_error_verdict_still_allows_a_retry(self):
        self.verify()
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(REVIEW_ADMISSION_LOCK_DDL)
            conn.execute("INSERT INTO mcp_review_locks VALUES ('sample', 'candidate', 'mcp-gate', ?)", (time.time(),))
            conn.commit()
        finally:
            conn.close()
        code, _, error = self.run_review(responses=[approve_for(["module.py"])])
        self.assertEqual(code, 1)
        self.assertIn("already in progress", error)
        self.assertEqual((self.calls, claim_details(self.db)), ([], []))
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("UPDATE mcp_review_locks SET claimed_at = 1.0")  # a crashed holder's stale lock
            conn.commit()
        finally:
            conn.close()
        failing = lambda command: subprocess.CompletedProcess(command, 2, "", "critic crashed")
        code, payload, error = self.run_review(responses=[failing])
        self.assertEqual((code, payload["report"]["verdict"]), (1, "error"), error)
        code, payload, error = self.run_review(responses=[approve_for(["module.py"])])
        self.assertEqual((code, payload["report"]["verdict"]), (0, "approve"), error or payload)
        self.assertEqual([r[2] for r in self.reviews()], ["error", "approve"])
        self.assertEqual(self.lock_rows(), [])


class R2ClaimClockTests(LaunchClaimTestCase):
    """R2-10: the claim's clock is sampled after BEGIN IMMEDIATE, not before waiting for it."""

    def claim_while_locked(self, *, now_utc, hold_sec, before_release=None):
        holder = sqlite3.connect(self.db, timeout=15)
        holder.execute("BEGIN IMMEDIATE")
        result = {}

        def claimant():
            conn = sqlite3.connect(self.db, timeout=15)
            try:
                result["claim"] = claim_authorized_launch(
                    conn, launch_id="L1", role="worker", executor="codex", claimed_by="waiting-runner",
                    project="pitloop", task_id="t1", attempt_id=1, live_contract_fingerprint="fp-1", now_utc=now_utc,
                )
            except GovernanceError as error:
                result["code"] = error.code
            finally:
                conn.close()

        thread = threading.Thread(target=claimant)
        thread.start()
        try:
            time.sleep(hold_sec)
            self.assertTrue(thread.is_alive(), "the claimant is waiting for the write lock")
            if before_release is not None:
                before_release()
        finally:
            holder.rollback()
            holder.close()
            thread.join(30)
        return result

    def test_a_claim_that_expires_while_waiting_for_the_lock_is_refused(self):
        self.issue(now_utc=None, expires_at=(datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat())
        result = self.claim_while_locked(now_utc=None, hold_sec=1.6)
        self.assertEqual(result, {"code": "launch_claim_expired"}, "0 launches")
        self.assertEqual(get_launch_claim(self.conn, "L1").claim_status, "expired")

    def test_an_injected_clock_is_sampled_after_the_lock_and_stamps_claimed_at(self):
        self.issue()
        clock = ["2026-12-15T12:01:00Z"]
        samples = []

        def now():
            samples.append(clock[0])
            return clock[0]

        def advance():
            self.assertEqual(samples, [], "never sampled while waiting for the lock")
            clock[0] = "2026-12-15T12:20:00Z"  # past the 15-minute claim TTL

        result = self.claim_while_locked(now_utc=now, hold_sec=0.3, before_release=advance)
        self.assertEqual(result, {"code": "launch_claim_expired"})
        self.assertEqual(samples, ["2026-12-15T12:20:00Z"])
        self.issue(launch_id="L2")
        claimed = self.claim("L2", now_utc=lambda: "2026-12-15T12:02:00Z")
        self.assertEqual(claimed.claimed_at, "2026-12-15T12:02:00.000000Z")


class R2InPlaceReapTests(IsolatedTestCase):
    """R2-7: a failed on_launch never leaves the started child running."""

    def test_failed_on_launch_terminates_and_reaps_a_real_child(self):
        plan = SimpleNamespace(argv=[sys.executable, "-c", "import time; time.sleep(30)"], cwd=None, env=None)
        pids = []

        def on_launch(pid):
            pids.append(pid)
            raise GovernanceError("launch_not_claimed", "stale attempt rejected after the start")

        started = time.monotonic()
        with self.assertRaises(GovernanceError):
            InPlaceBackend(isatty=lambda: True, env={}).launch(plan, task_id="t1", on_launch=on_launch)
        self.assertLess(time.monotonic() - started, 20, "the child was stopped, not waited out")
        [pid] = pids
        self.assertIsNotNone(pid)
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)  # already reaped: no zombie is left
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


class _RealChildInPlace(InPlaceBackend):
    """The real in-place backend, starting a real (sleeping) child instead of a harness."""

    children: list = []

    def __init__(self, *args, **kwargs):
        def popen(argv, **popen_kwargs):
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            _RealChildInPlace.children.append(child)
            return child

        super().__init__(isatty=lambda: True, env={}, popen=popen)


class R2NestedLaunchFailureTests(NestedPoolLaunchTests):
    """R2-7 end to end: the nested run's on_launch fails; its real worker child is stopped and reaped."""

    def run_nested_with_real_child(self, nested):
        _RealChildInPlace.children = []
        with patch("ocx.cli.InPlaceBackend", _RealChildInPlace):
            code, _, error = self.invoke([*nested, "--json"])
        [child] = _RealChildInPlace.children
        self.assertIsNotNone(child.poll(), "the worker child was stopped and reaped")
        return code, error

    def test_claim_confirmation_failure_stops_the_child_and_moves_nothing(self):
        _payload, nested = self.pool_handoff()
        with patch("ocx.cli.confirm_launch_claim",
                   side_effect=GovernanceError("launch_not_claimed", "simulated confirmation failure")):
            code, error = self.run_nested_with_real_child(nested)
        self.assertNotEqual(code, 0)
        self.assertIn("simulated confirmation failure", error)
        [claim] = self.claims()
        self.assertEqual((claim.claim_status, claim.confirmed_at, claim.outcome), ("failed", None, "error"))
        self.assertEqual((self.task_state(), self.marked, self.running_transitions()), ("queued", [], []))

    def test_failure_after_running_stops_the_child_and_fails_the_task(self):
        _payload, nested = self.pool_handoff()
        with patch("ocx.middleware.mark_dispatched", side_effect=OSError("delivery record not writable")):
            code, error = self.run_nested_with_real_child(nested)
        self.assertNotEqual(code, 0)
        self.assertIn("delivery record not writable", error)
        [claim] = self.claims()
        self.assertEqual((claim.claim_status, claim.outcome), ("confirmed", "error"), "a process did start")
        self.assertEqual(self.task_state(), "failed", "never left running without its worker")


class R2McpGateTests(_McpGateCase):
    """MCP pitloop_gate: zero cap (R2-2), scoped routing (R2-6), live grant (R2-4), binding (R2-8/9)."""

    def gate(self, **arguments):
        return self.call("pitloop_gate", {"task_id": "task-one", "run_review": True, **arguments})

    def grant(self, **changes):
        arguments = dict(project="demo-repo", task_id="task-one", base_cap=2)
        arguments.update(changes)
        return grant(self.db, **arguments)

    def test_zero_cap_refuses_without_a_grant_and_records_a_granted_receipt(self):
        self.config.write_text(json.dumps({"review": {"max_rounds_by_tier": {"2": 0}}}))
        runner = self.recording_runner(approve_for(["src/helper.py"]))
        payload, is_error = self.gate()
        self.assertTrue(is_error)
        self.assertIn("missing_round_authorization", payload["error"])
        self.assertIn("(0 for tier 2)", payload["error"])
        self.assertEqual((runner.argvs, self.claim_rows()), ([], []))
        self.grant(auth_id="rra-mcp-zero", base_cap=0, extra_rounds=1)
        payload, is_error = self.gate(review_auth_id="rra-mcp-zero")
        self.assertFalse(is_error, payload)
        self.assertEqual((payload["stage2"]["verdict"], payload["stage2"]["review_auth_id"]), ("approve", "rra-mcp-zero"))
        # R1 #12: the receipt path is top-level and the assertion always runs.
        receipt = json.loads(Path(payload["receipt_path"]).read_text())
        self.assertEqual(receipt["review"]["review_auth_id"], "rra-mcp-zero")
        self.assertEqual([(r[4], r[5]) for r in self.claim_rows()], [("confirmed", "approve")])

    def test_granted_rounds_route_to_running_until_the_extended_cap(self):
        states = []
        for round_num in (1, 2, 3, 4):
            if round_num == 3:
                self.grant(auth_id="rra-mcp-4", extra_rounds=2)
            self.recording_runner(changes_for(["src/helper.py"]))
            extra = {"review_auth_id": "rra-mcp-4"} if round_num >= 3 else {}
            payload, is_error = self.gate(**extra)
            self.assertFalse(is_error, payload)
            states.append((payload["stage2"]["round_num"], payload["stage2"]["verdict"], payload["state"]))
        self.assertEqual(states, [
            (1, "changes_requested", "running"), (2, "changes_requested", "needs_you"),
            (3, "changes_requested", "running"), (4, "changes_requested", "needs_you"),
        ])

    def test_grant_revoked_before_the_fallback_refuses_the_secondary(self):
        self.grant(auth_id="rra-mcp-fb", extra_rounds=1)

        def reject_after_revoke(command):
            change_grant(self.db, "rra-mcp-fb", "revoke")
            return model_not_found("gpt-6.1-sol")(command)

        runner = self.recording_runner(reject_after_revoke, approve_for(["src/helper.py"]))
        payload, is_error = self.gate(review_auth_id="rra-mcp-fb", max_rounds=3)
        self.assertEqual(len(runner.argvs), 1, "1 attempted primary, 0 secondary processes")
        self.assertIn("authorization_revoked", json.dumps(payload))
        self.assertEqual([(r[3], r[4], r[5]) for r in self.claim_rows()], [
            (None, "confirmed", "model_rejected"), ("gpt-6.1-sol", "refused", None),
        ])

    def test_pre_launch_refusal_is_never_confirmed_and_auto_remap_binds_the_executed_reviewer(self):
        runner = self.recording_runner(approve_for(["src/helper.py"]))
        payload, is_error = self.gate(reviewer="claude")  # same vendor as the claude author
        self.assertEqual(runner.argvs, [])
        self.assertEqual(self.query("SELECT executor, claim_status, confirmed_at, outcome FROM launch_claims"),
                         [("claude", "failed", None, "refused")])
        models = self.tmp / "models.toml"
        models.write_text('[critics.adversarial]\nclaude = ["codex", "gpt-6.1-sol"]\n', encoding="utf-8")
        runner = self.recording_runner(approve_for(["src/helper.py"]))
        with patch.dict(os.environ, {"OCX_MODELS_PATH": str(models)}):
            payload, is_error = self.gate()
        self.assertFalse(is_error, payload)
        [argv] = runner.argvs
        self.assertEqual((argv[0], argv[argv.index("--model") + 1]), ("codex", "gpt-6.1-sol"))
        executors = self.query("SELECT executor, claim_status FROM launch_claims ORDER BY created_at, rowid")
        self.assertEqual(executors[-1], (payload["stage2"]["reviewer"], "confirmed"))
        self.assertEqual(executors[-1][0], "codex")


# --------------------------------------------------------------------------- Codex R1 (review 188) fixes


class _R1HomeMixin:
    def isolate_home(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = Path(directory.name)
        env = patch.dict(os.environ, {"HOME": str(home), "CODEX_HOME": str(home / ".codex"),
                                      "PITLOOP_PROFILES_PATH": str(home / "no-profiles.toml")})
        env.start()
        self.addCleanup(env.stop)
        for name in ("PITLOOP_PROFILE", "OCX_MODELS_PATH"):
            os.environ.pop(name, None)
        models = patch("ocx.profile_models.default_models_path", return_value=None)
        models.start()
        self.addCleanup(models.stop)


class R1DirectCriticAuthorityTests(_R1HomeMixin, GovernanceTestCase):
    """R1 #1 (inline fallback re-checks the live grant), #2 (public API bypasses), #11 (fallback identity)."""

    def setUp(self):
        super().setUp()
        self.isolate_home()
        record_review_round_authorization(
            self.conn, project="pitloop", task_id="t1", attempt_id=1, scope_kind="review_round_extension",
            extra_rounds=1, base_cap=2, actor="operator", reason="recorded human decision",
            expires_at="2026-12-15T13:00:00Z", auth_id="rra-1", now_utc=NOW,
        )

    def review(self, runner, **changes):
        arguments = dict(
            base_sha="base-sha", head_sha="head-sha", diff_text="diff --git a/module.py b/module.py\n+x\n",
            round_num=3, reviewer="codex", model="gpt-5.5", runner=runner, now_iso=NOW, load_base_rules=False,
            authority_connection=self.conn, authority_now_utc=NOW, review_auth_id="rra-1",
        )
        arguments.update(changes)
        return run_critic_review(managed_task(), **arguments)

    def test_inline_fallback_refused_when_the_grant_is_revoked_between_attempts(self):
        def reject_after_revoke(command):
            revoke_review_round_authorization(self.conn, "rra-1", now_utc=NOW)
            return model_not_found("gpt-5.5")(command)

        runner = _RecordingRunner([reject_after_revoke, approve_for(["module.py"])])
        report = self.review(runner)
        self.assertEqual(len(runner.argvs), 1, "1 attempted primary, 0 secondary processes")
        self.assertEqual(report.verdict, "error")
        self.assertIn("fallback not launched", report.summary)
        self.assertIn("authorization_revoked", report.summary)
        self.assertIsNone(report.reviewer_executed_model)

    def test_inline_fallback_refused_when_the_grant_expires_between_attempts(self):
        clock = ["2026-12-15T12:00:00Z"]

        def reject_after_expiry(command):
            clock[0] = "2026-12-15T13:30:00Z"  # past the grant's expires_at
            return model_not_found("gpt-5.5")(command)

        runner = _RecordingRunner([reject_after_expiry, approve_for(["module.py"])])
        report = self.review(runner, authority_now_utc=lambda: clock[0])
        self.assertEqual(len(runner.argvs), 1, "1 attempted primary, 0 secondary processes")
        self.assertEqual(report.verdict, "error")
        self.assertIn("authorization_expired", report.summary)

    def test_inline_fallback_still_runs_while_the_grant_stays_valid(self):
        runner = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"])])
        report = self.review(runner)
        self.assertEqual((len(runner.argvs), report.verdict, report.review_auth_id), (2, "approve", "rra-1"))

    def test_validated_path_without_a_live_check_never_launches_an_inline_fallback(self):
        from ocx.critic import _run_critic_review_validated

        snapshot = load_review_round_authorization(self.conn, "rra-1")
        runner = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"])])
        report = _run_critic_review_validated(
            managed_task(), base_sha="base-sha", head_sha="head-sha",
            diff_text="diff --git a/module.py b/module.py\n+x\n", round_num=3, reviewer="codex", model="gpt-5.5",
            runner=runner, now_iso=NOW, load_base_rules=False, authority_now_utc=NOW, review_auth_id="rra-1",
            review_authorization=snapshot, approved_base_cap=2,
        )
        self.assertEqual((len(runner.argvs), report.verdict), (1, "error"))
        self.assertIn("no live task database check", report.summary)

    def test_public_api_refuses_a_snapshot_without_the_task_database(self):
        snapshot = load_review_round_authorization(self.conn, "rra-1")
        revoke_review_round_authorization(self.conn, "rra-1", now_utc=NOW)
        for changes in (dict(review_authorization=snapshot), dict(review_authorization=snapshot, review_auth_id=None),
                        dict(require_scoped_authority=True, round_num=1, review_auth_id=None)):
            with self.subTest(changes=sorted(changes)):
                runner = _RecordingRunner([approve_for(["module.py"])])
                with self.assertRaises(ScopedAuthorityError) as raised:
                    self.review(runner, authority_connection=None, **changes)
                self.assertEqual(raised.exception.code, "missing_round_authorization")
                self.assertIn("without the task database", str(raised.exception))
                self.assertEqual(runner.argvs, [])

    def test_public_api_derives_the_base_cap_and_refuses_a_caller_override(self):
        runner = _RecordingRunner([approve_for(["module.py"])])
        with self.assertRaises(ScopedAuthorityError) as raised:
            self.review(runner, review_auth_id=None, require_scoped_authority=True,
                        approved_base_cap=3, configured_tier_cap=0)
        self.assertEqual(raised.exception.code, "approved_base_cap_mismatch")
        self.assertEqual(runner.argvs, [])
        # Without the override the derived cap (0) applies: round 3 needs a grant that allows it.
        with self.assertRaises(ScopedAuthorityError) as raised:
            self.review(runner, review_auth_id=None, require_scoped_authority=True, configured_tier_cap=0)
        self.assertEqual(raised.exception.code, "missing_round_authorization")
        self.assertEqual(runner.argvs, [])

    def test_secondary_startup_failure_never_records_an_executed_model(self):
        # Deferred (owner-mediated) fallback whose secondary process cannot start.
        runner = _RecordingRunner([model_not_found("gpt-5.5"), FileNotFoundError("codex")])
        with self.assertRaises(CriticFallbackRequested) as raised:
            self.review(runner, round_num=1, review_auth_id=None, require_scoped_authority=True, defer_fallback=True)
        request = raised.exception.request
        claim = owner_fallback_claim(self.conn, request, "FB-startup")
        report = run_critic_fallback_review(request, authority_connection=self.conn, authority_now_utc=NOW,
                                            secondary_claim=claim)
        self.assertEqual(len(runner.argvs), 2)
        self.assertEqual((report.verdict, report.process_started, report.launch_outcome), ("error", False, "failed"))
        self.assertIn("FileNotFoundError", report.summary)
        self.assertIsNone(report.reviewer_executed_model)
        self.assertIn("did not start", report.fallback_reason)
        # Inline fallback: the primary did run (process_started), the secondary did not.
        runner = _RecordingRunner([model_not_found("gpt-5.5"), FileNotFoundError("codex")])
        inline = self.review(runner, round_num=1, review_auth_id=None, require_scoped_authority=True)
        self.assertEqual((inline.verdict, inline.process_started), ("error", True))
        self.assertIsNone(inline.reviewer_executed_model)


class R1McpRoundRetryTests(_McpGateCase):
    """R1 #3: a failed authorized round never consumes it (serial and parallel MCP gates)."""

    def setUp(self):
        super().setUp()
        self.config.write_text(json.dumps({"review": {"max_rounds_by_tier": {"2": 0}}}))
        grant(self.db, project="demo-repo", task_id="task-one", auth_id="rra-last", base_cap=0, extra_rounds=1)

    def review_rounds(self):
        return self.query("SELECT review_rounds FROM tasks WHERE task_id = 'task-one'")[0][0]

    def retry_last_authorized_round(self, failure, **arguments):
        runner = self.recording_runner(failure)
        payload, is_error = self.call("pitloop_gate", {
            "task_id": "task-one", "run_review": True, "review_auth_id": "rra-last", **arguments})
        self.assertEqual(len(runner.argvs), 1)
        self.assertIn('"error"', json.dumps(payload))
        self.assertEqual(self.review_rounds(), 0, "an error verdict never advances review_rounds")
        runner = self.recording_runner(approve_for(["src/helper.py"]))
        payload, is_error = self.call("pitloop_gate", {
            "task_id": "task-one", "run_review": True, "review_auth_id": "rra-last", **arguments})
        self.assertFalse(is_error, payload)
        self.assertEqual((payload["stage2"]["round_num"], payload["stage2"]["verdict"]), (1, "approve"))
        self.assertEqual(len(runner.argvs), 1)
        self.assertEqual(self.query("SELECT round_num, verdict FROM critic_reviews ORDER BY review_id"),
                         [(1, "error"), (1, "approve")])

    def test_serial_gate_retries_the_last_authorized_round_after_a_startup_failure(self):
        self.retry_last_authorized_round(FileNotFoundError("codex"))

    def test_parallel_gate_retries_the_last_authorized_round_after_a_timeout(self):
        self.retry_last_authorized_round(subprocess.TimeoutExpired("codex", 1), parallel_review=True)


class R1McpDispatchHandoffTests(_McpGateCase):
    """R1 #5: a pending pool handoff is never marked dispatched by MCP."""

    def test_async_handoff_returns_before_nested_confirmation_without_a_dispatch_record(self):
        from ocx import middleware

        handoff = {"handoff": True, "launch_id": "launch-worker-x", "backend": "pool", "pane_id": "w9:p1",
                   "task": {"project": "demo-repo", "task_id": "task-two", "state": "queued"}}

        def outer_pool(argv, **kw):
            # Producer-shaped: the real outer `run --pool` issues the pending worker claim.
            conn = sqlite3.connect(self.db)
            try:
                issue_launch_claim(conn, project="demo-repo", task_id="task-two", attempt_id=1,
                                   contract_fingerprint="fp-handoff", role="worker", executor="claude",
                                   launch_id="launch-worker-x", issued_task_state="queued")
            finally:
                conn.close()
            return subprocess.CompletedProcess(argv, 0, json.dumps(handoff), "")

        self.server.runner = outer_pool
        repo = self.tmp / "repos" / "demo-repo"
        payload, is_error = self.call("pitloop_dispatch", {
            "task_id": "task-two", "repo": str(repo), "goal": "Add another helper", "allowed_paths": ["src/"],
            "acceptance_cmd": "true", "tier": 2, "executor": "claude", "launch": True,
        })
        self.assertFalse(is_error, payload)
        self.assertEqual((payload["handoff"], payload["launch_pending"], payload["launch_id"]),
                         (True, True, "launch-worker-x"))
        self.assertFalse(payload["launched"], "a pending handoff is not a launch")
        record = middleware.read_delivery_record(Path(payload["prompt_path"])) or {}
        dispatched = record.get("dispatched") or {}
        self.assertFalse(dispatched.get("dispatched"), "the nested worker owns the dispatch record")
        self.assertNotEqual(dispatched.get("launcher"), "mcp:dispatch:fallback")


class R1FallbackClaimStateTests(LaunchClaimTestCase):
    """R1 #6: a fallback reviewer claim requires `reviewing` inside BEGIN IMMEDIATE."""

    def test_state_changed_by_another_connection_before_the_claim_refuses_it(self):
        with self.conn:
            self.conn.execute("UPDATE tasks SET state = 'reviewing'")
        reviewer = dict(role="reviewer", executor="codex")
        self.issue("FB1", fallback_from="gpt-5.5", issued_task_state="reviewing", **reviewer)
        self.issue("FB2", fallback_from="gpt-5.5", issued_task_state="reviewing", **reviewer)
        # Still reviewing inside the claim transaction: the fallback claim succeeds.
        self.assertEqual(self.claim("FB1", required_live_states=("reviewing",), **reviewer).claim_status, "claimed")
        other = sqlite3.connect(self.db)  # another connection moves the task after the owner's check
        try:
            with other:
                other.execute("UPDATE tasks SET state = 'needs_you'")
        finally:
            other.close()
        self.assertClaimRefused("task_state_changed", "FB2", required_live_states=("reviewing",), **reviewer)
        self.assertEqual(get_launch_claim(self.conn, "FB2").claim_status, "refused")


class R1CliFallbackStateRaceTests(TwoPhaseFallbackCliTests):
    """R1 #6 end to end: the task leaves reviewing after the owner's preliminary check."""

    def test_task_leaving_reviewing_after_the_preliminary_check_launches_no_secondary(self):
        self.verify()
        from ocx import critic as critic_module

        real_problem = critic_module.fallback_independence_problem

        def move_then_check(request):
            with self.machine() as machine:
                machine.transition_task("sample", "candidate", "needs_you", source="test:other-connection")
            return real_problem(request)

        with patch("ocx.cli.fallback_independence_problem", side_effect=move_then_check):
            code, payload, error = self.run_review(model_not_found("gpt-5.5"), approve_for(["module.py"]))
        self.assertEqual(len(self.process.argvs), 1, "1 attempted primary, 0 secondary processes")
        self.assertIn("task_state_changed", json.dumps(payload) + error)
        self.assertEqual([(r[3], r[4], r[5]) for r in self.launch_claim_rows()], [
            (None, "confirmed", "model_rejected"), ("gpt-5.5", "refused", None),
        ])


class R1CliTransitionBindingTests(_R2CliCase):
    """R1 #7: CLI review moves only the claimed attempt/contract to reviewing (else 0 critic launches)."""

    def change_between_claim_and_transition(self, sql):
        real_claim = cli._claim_reviewer_launch

        def claim_then_change(*args, **kwargs):
            claim = real_claim(*args, **kwargs)
            conn = sqlite3.connect(self.db)
            try:
                with conn:
                    conn.execute(sql)
            finally:
                conn.close()
            return claim

        self.verify()
        with patch("ocx.cli._claim_reviewer_launch", side_effect=claim_then_change):
            code, payload, error = self.run_review(responses=[approve_for(["module.py"])])
        self.assertNotEqual(code, 0)
        self.assertEqual((self.calls, self.process.argvs, self.reviews()), ([], [], []))
        [claim] = claim_details(self.db)
        self.assertEqual((claim.claim_status, claim.confirmed_at, claim.outcome), ("failed", None, "refused"))
        self.assertNotEqual(self.task_state(), "reviewing")
        return error

    def test_recreated_attempt_between_claim_and_transition_fails_closed(self):
        error = self.change_between_claim_and_transition("UPDATE tasks SET attempt_id = 2")
        self.assertIn("superseded", error)

    def test_amended_contract_between_claim_and_transition_fails_closed(self):
        error = self.change_between_claim_and_transition("UPDATE tasks SET acceptance_cmd = 'false'")
        self.assertIn("contract changed", error)


class _ExitAfterRecutInPlace(_RecordingInPlace):
    """The old worker runs; meanwhile the task is archived and recut as a new running attempt."""

    def launch(self, plan, *, task_id, wait=True, on_launch=None):
        on_launch(4243)
        _ExitAfterRecutInPlace.recut()
        from ocx.schema import BackendHandle

        return BackendHandle(backend="inplace", pid=4243, exit_code=1, message="old worker failed")


class R1NestedWorkerAttemptTests(R2NestedLaunchFailureTests):
    """R1 #8 (old worker never touches a replacement attempt) and #9 (publication failure)."""

    def recut(self):
        conn = sqlite3.connect(self.db)
        try:
            with conn:
                conn.execute("UPDATE tasks SET attempt_id = 2, state = 'running', herdr_pane_id = 'w2:p2', "
                             "reason = 'replacement attempt'")
        finally:
            conn.close()

    def task_row(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(
                "SELECT state, attempt_id, herdr_pane_id, reason FROM tasks WHERE task_id = 'candidate'").fetchone()
        finally:
            conn.close()

    def test_old_worker_exit_never_fails_or_detaches_the_replacement_attempt(self):
        _payload, nested = self.pool_handoff()
        _ExitAfterRecutInPlace.recut = staticmethod(self.recut)
        with patch("ocx.cli.InPlaceBackend", _ExitAfterRecutInPlace):
            code, _, error = self.invoke([*nested, "--json"])
        self.assertEqual(self.task_row(), ("running", 2, "w2:p2", "replacement attempt"))
        [claim] = self.claims()
        self.assertEqual((claim.claim_status, claim.outcome), ("confirmed", "failed"), "the outcome is still recorded")

    def test_confirmation_failure_recovery_never_fails_the_replacement_attempt(self):
        _payload, nested = self.pool_handoff()

        def recut_then_fail(*_args, **_kwargs):
            self.recut()
            raise OSError("delivery record not writable")

        with patch("ocx.middleware.mark_dispatched", side_effect=recut_then_fail):
            code, error = self.run_nested_with_real_child(nested)
        self.assertNotEqual(code, 0)
        self.assertEqual(self.task_row(), ("running", 2, "w2:p2", "replacement attempt"))
        [claim] = self.claims()
        self.assertEqual((claim.claim_status, claim.outcome), ("confirmed", "error"))

    def test_state_publication_failure_after_commit_still_fails_the_terminated_worker(self):
        _payload, nested = self.pool_handoff()
        real_publish = TaskStateMachine.publish_state
        raised = []

        def publish_fails_once_running(machine, *args, **kwargs):
            current = machine.get_task("sample", "candidate")
            if not raised and current is not None and current.state == "running":
                raised.append(True)
                raise OSError("state snapshot not writable")
            return real_publish(machine, *args, **kwargs)

        with patch.object(TaskStateMachine, "publish_state", publish_fails_once_running):
            code, error = self.run_nested_with_real_child(nested)
        self.assertEqual(raised, [True])
        self.assertNotEqual(code, 0)
        self.assertIn("state snapshot not writable", error)
        self.assertEqual(self.task_state(), "failed", "never left running without its worker")
        [claim] = self.claims()
        self.assertEqual((claim.claim_status, claim.outcome), ("confirmed", "error"))


class R1ReviewLockLivenessTests(R2ReviewAdmissionTests):
    """R1 #4: a live owner keeps the admission lock past the lease; a crashed owner's lock is reclaimed."""

    def advance_clock(self, seconds):
        real_time = time.time
        return patch("ocx.governance.time", SimpleNamespace(time=lambda: real_time() + seconds))

    def test_a_long_running_live_review_keeps_its_lock_past_the_lease(self):
        self.verify()
        conn = sqlite3.connect(self.db)
        try:
            owner = acquire_review_admission_lock(conn, "sample", "candidate")  # this live process holds it
            self.assertIn(f"|{os.getpid()}|", owner)
            with self.advance_clock(4000):  # well past the 1800 s lease
                code, _, error = self.run_review(responses=[approve_for(["module.py"])])
                self.assertEqual(code, 1)
                self.assertIn("already in progress", error)
                reply = self.mcp_server().handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "pitloop_gate", "arguments": {"task_id": "candidate", "run_review": True}}})
                self.assertTrue(reply["result"]["isError"])
                self.assertIn("already in progress", reply["result"]["content"][0]["text"])
            self.assertEqual((self.calls, claim_details(self.db)), ([], []))
            self.assertEqual([row[2] for row in self.lock_rows()], [owner])
        finally:
            release_review_admission_lock(conn, "sample", "candidate", owner)
            conn.close()

    def test_a_crashed_owner_lock_is_reclaimed_once_its_lease_expired(self):
        import socket

        self.verify()
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        crashed = f"rl1|{socket.gethostname()}|{dead.pid}|deadbeef"
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(REVIEW_ADMISSION_LOCK_DDL)
            conn.execute("INSERT INTO mcp_review_locks VALUES ('sample', 'candidate', ?, ?)", (crashed, time.time()))
            conn.commit()
        finally:
            conn.close()
        code, _, error = self.run_review(responses=[approve_for(["module.py"])])
        self.assertEqual(code, 1)
        self.assertIn("already in progress", error, "inside its lease even a dead owner's lock holds")
        with self.advance_clock(4000):
            code, payload, error = self.run_review(responses=[approve_for(["module.py"])])
        self.assertEqual((code, payload["report"]["verdict"]), (0, "approve"), error or payload)
        self.assertEqual(self.lock_rows(), [])


class R1AutoReviewerTests(_R2CliCase):
    """R1 #10: an explicit reviewer="auto" routes automatically (CLI) and binds the executed reviewer."""

    def test_cli_reviewer_auto_routes_and_binds_the_claim_to_the_executed_reviewer(self):
        self.verify()
        code, payload, error = self.run_review("--reviewer", "auto", responses=[approve_for(["module.py"])])
        self.assertEqual(code, 0, error or payload)
        [argv] = self.process.argvs
        [claim] = claim_details(self.db)
        self.assertEqual((claim.executor, claim.claim_status), (argv[0], "confirmed"))
        self.assertEqual(payload["report"]["reviewer"], argv[0])
        self.assertNotEqual(argv[0], "auto")


class R1McpAutoReviewerTests(_McpGateCase):
    """R1 #10: an explicit reviewer="auto" routes automatically (MCP) and binds the executed reviewer."""

    def test_mcp_reviewer_auto_routes_and_binds_the_claim_to_the_executed_reviewer(self):
        runner = self.recording_runner(approve_for(["src/helper.py"]))
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True, "reviewer": "auto"})
        self.assertFalse(is_error, payload)
        [argv] = runner.argvs
        self.assertEqual(self.query("SELECT executor, claim_status FROM launch_claims"), [(argv[0], "confirmed")])
        self.assertEqual(payload["stage2"]["reviewer"], argv[0])
        self.assertNotEqual(argv[0], "auto")


# --------------------------------------------------------------------------- Codex R2 (review 189) fixes


def failing_critic(command):
    return subprocess.CompletedProcess(command, 2, "", "critic crashed")


class R3RoundFloorCliTests(_R2CliCase):
    """R2 #1 (CLI): an amendment plus an error row never resets an exhausted round budget."""

    def test_error_after_an_amendment_keeps_the_persisted_round_floor(self):
        self.verify()
        for value in (1, 2):
            if value > 1:
                self.change(f"value = {value}\n")
                self.verify()
            code, payload, error = self.run_review(responses=[changes_for(["module.py"])])
            self.assertEqual((code, payload["report"]["round_num"]), (1, value), error)
        with self.machine() as machine:
            machine.amend_task_contract("sample", "candidate", reason="material scope change for the fix",
                                        add_allowed_paths=("docs/",))
            self.assertEqual(machine.get_task("sample", "candidate").review_rounds, 2)
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM critic_reviews WHERE COALESCE(superseded, 0) = 0")
                             .fetchone()[0], 0, "the amendment superseded both review rows")
        finally:
            conn.close()
        grant(self.db, auth_id="rra-floor", base_cap=2, extra_rounds=1)
        self.verify()
        code, payload, error = self.run_review("--review-auth-id", "rra-floor", responses=[failing_critic])
        self.assertEqual((code, payload["report"]["round_num"], payload["report"]["verdict"]), (1, 3, "error"), error)
        # Retry without authorization: still round 3 (never reset to 1), refused before any critic.
        for flags in (("--require-scoped-authority",), ("--review-auth-id", "")):
            with self.subTest(flags=flags):
                code, _, error = self.run_review(*flags, responses=[approve_for(["module.py"])])
                self.assertEqual(code, 1)
                self.assertIn("Review round 3", error)
                self.assertIn("missing_round_authorization", error)
                self.assertEqual(self.process.argvs, [], "0 critic processes")
        # The error spent no round: the authorized round 3 can still be retried with the grant.
        code, payload, error = self.run_review("--review-auth-id", "rra-floor", responses=[approve_for(["module.py"])])
        self.assertEqual((payload["report"]["round_num"], payload["report"]["verdict"]), (3, "approve"), error)


class R3RoundFloorMcpTests(_McpGateCase):
    """R2 #1 (MCP): the gate uses the same floor-preserving round calculation as CLI review."""

    def test_error_after_an_amendment_keeps_the_persisted_round_floor(self):
        for expected in (1, 2):
            self.recording_runner(changes_for(["src/helper.py"]))
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
            self.assertFalse(is_error, payload)
            self.assertEqual(payload["stage2"]["round_num"], expected)
        with TaskStateMachine(self.db, self.tmp / "state.json") as machine:
            machine.amend_task_contract("demo-repo", "task-one", reason="material scope change for the fix",
                                        add_allowed_paths=("docs/",))
            self.assertEqual(machine.get_task("demo-repo", "task-one").review_rounds, 2)
        grant(self.db, project="demo-repo", task_id="task-one", auth_id="rra-mcp-floor", base_cap=2, extra_rounds=1)
        runner = self.recording_runner(FileNotFoundError("codex"))
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True,
                                                       "review_auth_id": "rra-mcp-floor"})
        self.assertEqual(len(runner.argvs), 1)
        self.assertIn('"error"', json.dumps(payload))
        self.assertEqual(self.query("SELECT round_num, verdict FROM critic_reviews WHERE COALESCE(superseded, 0) = 0"),
                         [(3, "error")])
        runner = self.recording_runner(approve_for(["src/helper.py"]))
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertTrue(is_error)
        self.assertIn("Review round 3", payload["error"])
        self.assertIn("missing_round_authorization", payload["error"])
        self.assertEqual(runner.argvs, [], "0 critic processes")
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True,
                                                       "review_auth_id": "rra-mcp-floor"})
        self.assertFalse(is_error, payload)
        self.assertEqual((payload["stage2"]["round_num"], payload["stage2"]["verdict"]), (3, "approve"))


def owner_fallback_claim(conn, request, launch_id):
    """Producer-shaped owner phase: issue and claim (real governance calls) the fresh fallback claim.

    Ensures the live task row the claim and consume steps re-read exists: reviewing, the
    request's attempt and exactly the contract terms of the task the request captured.
    """
    fp = request.contract_fingerprint or "fp-1"
    attempt = int(request.attempt_id or 1)
    task = request.task
    conn.execute(
        "INSERT OR IGNORE INTO tasks (project, task_id, repo_root, branch, base_ref, base_sha, worktree, goal, "
        "acceptance_cmd, allowed_paths_json, tier, created_at, updated_at, state, attempt_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'reviewing', ?)",
        (task.project, task.task_id, task.repo_root, task.branch, task.base_ref, task.base_sha, task.worktree,
         task.goal, task.acceptance_cmd, json.dumps(list(task.allowed_paths)), task.tier, NOW, NOW, attempt),
    )
    conn.commit()
    issue_launch_claim(conn, project=request.task.project, task_id=request.task.task_id, attempt_id=attempt,
                       contract_fingerprint=fp, role="reviewer", executor=request.chosen_reviewer,
                       fallback_from=request.requested_model, launch_id=launch_id,
                       issued_task_state="reviewing", now_utc=NOW)
    return claim_authorized_launch(conn, launch_id=launch_id, role="reviewer", executor=request.chosen_reviewer,
                                   claimed_by="owner:fallback", project=request.task.project,
                                   task_id=request.task.task_id, attempt_id=attempt,
                                   live_contract_fingerprint=fp, required_live_states=("reviewing",), now_utc=NOW)


class R3PublicFallbackAuthorityTests(_R1HomeMixin, GovernanceTestCase):
    """R2 #2: the public deferred-fallback boundary needs a live grant AND a fresh single-use claim."""

    def setUp(self):
        super().setUp()
        self.isolate_home()
        record_review_round_authorization(
            self.conn, project="pitloop", task_id="t1", attempt_id=1, scope_kind="review_round_extension",
            extra_rounds=1, base_cap=2, actor="operator", reason="recorded human decision",
            expires_at="2026-12-15T13:00:00Z", auth_id="rra-1", now_utc=NOW,
        )

    def deferred_request(self, runner):
        with self.assertRaises(CriticFallbackRequested) as raised:
            run_critic_review(
                managed_task(), base_sha="base-sha", head_sha="head-sha",
                diff_text="diff --git a/module.py b/module.py\n+x\n", round_num=3, reviewer="codex", model="gpt-5.5",
                runner=runner, now_iso=NOW, load_base_rules=False, authority_connection=self.conn,
                authority_now_utc=NOW, review_auth_id="rra-1", defer_fallback=True,
            )
        self.assertEqual(len(runner.argvs), 1)
        return raised.exception.request

    def assertFallbackRefused(self, request, runner, code, *, runs=1, **kwargs):
        with self.assertRaises(ScopedAuthorityError) as raised:
            run_critic_fallback_review(request, **kwargs)
        self.assertEqual(raised.exception.code, code, raised.exception)
        self.assertEqual(len(runner.argvs), runs, "0 more secondary runner calls")

    def consumed_events(self, launch_id):
        return [e for e in list_launch_claim_events(self.conn, launch_id) if e["event_kind"] == "consumed"]

    def test_grant_revoked_before_the_public_fallback_fails_closed(self):
        runner = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"])])
        request = self.deferred_request(runner)
        claim = owner_fallback_claim(self.conn, request, "FB-revoked")
        revoke_review_round_authorization(self.conn, "rra-1", now_utc=NOW)
        self.assertFallbackRefused(request, runner, "authorization_revoked",
                                   authority_connection=self.conn, authority_now_utc=NOW, secondary_claim=claim)
        # No database: the grant cannot be proven, so the cached limit is never trusted.
        self.assertFallbackRefused(request, runner, "missing_round_authorization", secondary_claim=claim)
        self.assertEqual(self.consumed_events("FB-revoked"), [], "a refused claim is never spent")

    def test_grant_expired_before_the_public_fallback_fails_closed(self):
        runner = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"])])
        request = self.deferred_request(runner)
        claim = owner_fallback_claim(self.conn, request, "FB-expired")
        self.assertFallbackRefused(request, runner, "authorization_expired", authority_connection=self.conn,
                                   authority_now_utc="2026-12-15T13:30:00Z", secondary_claim=claim)
        self.assertFallbackRefused(request, runner, "missing_round_authorization", secondary_claim=claim)

    def test_missing_secondary_claim_on_a_scoped_public_fallback_refuses(self):
        runner = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"])])
        request = self.deferred_request(runner)
        # A live, valid grant alone is not enough: 0 secondary runner calls without the owner's claim.
        self.assertFallbackRefused(request, runner, "fallback_claim_missing",
                                   authority_connection=self.conn, authority_now_utc=NOW)

    def test_a_secondary_claim_must_be_the_live_owner_issued_fallback_claim(self):
        runner = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"])])
        request = self.deferred_request(runner)
        pending = issue_launch_claim(self.conn, project="pitloop", task_id="t1", attempt_id=1,
                                     contract_fingerprint=request.contract_fingerprint or "fp-1", role="reviewer",
                                     executor="codex", fallback_from="gpt-5.5", launch_id="FB-pending", now_utc=NOW)
        self.assertFallbackRefused(request, runner, "fallback_claim_invalid", authority_connection=self.conn,
                                   authority_now_utc=NOW, secondary_claim=pending)
        wrong = owner_fallback_claim(self.conn, replace(request, chosen_reviewer="claude"), "FB-wrong-reviewer")
        self.assertFallbackRefused(request, runner, "fallback_claim_invalid", authority_connection=self.conn,
                                   authority_now_utc=NOW, secondary_claim=wrong)
        self.assertFallbackRefused(request, runner, "fallback_claim_invalid", authority_connection=self.conn,
                                   authority_now_utc=NOW, secondary_claim=SimpleNamespace(launch_id="FB-unknown"))

    def test_fresh_claim_runs_once_and_a_replay_runs_zero_more_times(self):
        runner = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"]), approve_for(["module.py"])])
        request = self.deferred_request(runner)
        claim = owner_fallback_claim(self.conn, request, "FB-once")
        report = run_critic_fallback_review(request, authority_connection=self.conn, authority_now_utc=NOW,
                                            secondary_claim=claim)
        self.assertEqual((len(runner.argvs), report.verdict, report.review_auth_id), (2, "approve", "rra-1"))
        self.assertEqual(len(self.consumed_events("FB-once")), 1)
        # Immediate replay of the same request and claim (the owner has not settled it yet).
        self.assertFallbackRefused(request, runner, "fallback_claim_consumed", runs=2,
                                   authority_connection=self.conn, authority_now_utc=NOW, secondary_claim=claim)
        # Replay after the owner settled it (confirmed + outcome) refuses too.
        confirm_launch_claim(self.conn, "FB-once", actor="owner", now_utc=NOW)
        record_launch_outcome(self.conn, "FB-once", "approve", actor="owner", now_utc=NOW)
        self.assertFallbackRefused(request, runner, "fallback_claim_consumed", runs=2,
                                   authority_connection=self.conn, authority_now_utc=NOW, secondary_claim=claim)
        self.assertEqual(len(self.consumed_events("FB-once")), 1, "spent exactly once")


class _ChangeBeforeConfirmInPlace(InPlaceBackend):
    """The real in-place backend; a real child starts, then `change()` runs before on_launch."""

    children: list = []
    change = None

    def __init__(self, *args, **kwargs):
        def popen(argv, **popen_kwargs):
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            _ChangeBeforeConfirmInPlace.children.append(child)
            _ChangeBeforeConfirmInPlace.change()
            return child

        super().__init__(isatty=lambda: True, env={}, popen=popen)


class _NestedRollbackAssertions:
    """All four artefacts a refused nested confirmation must leave untouched (R2 #3/#4)."""

    NESTED_PLANNER = {"OCX_PLANNER_PANE": "w-nested:p7", "OCX_PLANNER_SESSION": "nested-session"}

    def planner(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT planner_pane_id, planner_session, attempt_id FROM tasks "
                                "WHERE task_id = 'candidate'").fetchone()
        finally:
            conn.close()

    def delivery_dispatched(self):
        from ocx import middleware

        record = middleware.read_delivery_record(self.root / "candidate.prompt.md") or {}
        return bool((record.get("dispatched") or {}).get("dispatched"))

    def assertFullRollback(self, *, state, planner, claim_status):
        # 1. task.state
        self.assertEqual(self.task_state(), state)
        self.assertEqual(self.running_transitions(), [], "never moved to running")
        # 2. planner owner: the nested address was never written (nor anything else)
        self.assertEqual(self.planner(), planner, "planner_pane_id/planner_session unchanged")
        # 3. the launch claim is not confirmed
        [claim] = self.claims()
        self.assertNotEqual(claim.claim_status, "confirmed")
        self.assertIsNone(claim.confirmed_at)
        self.assertEqual(claim.claim_status, claim_status)
        # 4. no dispatched delivery record
        self.assertEqual(self.marked, [], "never marked dispatched")
        self.assertFalse(self.delivery_dispatched(), "no dispatched delivery record")


class R3NestedConfirmationFenceTests(_NestedRollbackAssertions, NestedPoolLaunchTests):
    """R2 #3: the running transition re-checks attempt, exact contract and launchability."""

    def run_with_change(self, nested, change):
        _ChangeBeforeConfirmInPlace.children = []
        _ChangeBeforeConfirmInPlace.change = staticmethod(change)
        with patch("ocx.cli.InPlaceBackend", _ChangeBeforeConfirmInPlace), patch.dict(os.environ, self.NESTED_PLANNER):
            code, _, error = self.invoke([*nested, "--json"])
        [child] = _ChangeBeforeConfirmInPlace.children
        self.assertIsNotNone(child.poll(), "the worker child was terminated and reaped")
        return code, error

    def assertRefusedUntouched(self, code, error, reason, state, planner):
        self.assertNotEqual(code, 0)
        self.assertIn(reason, error)
        self.assertFullRollback(state=state, planner=planner, claim_status="failed")
        [claim] = self.claims()
        self.assertEqual(claim.outcome, "error")

    def test_planner_hold_between_claim_and_on_launch_is_never_overridden(self):
        _payload, nested = self.pool_handoff()
        before = self.planner()

        def hold():
            with TaskStateMachine(self.db, self.state) as machine:
                machine.transition_task("sample", "candidate", "held", source="planner", reason="hold this task")

        code, error = self.run_with_change(nested, hold)
        self.assertRefusedUntouched(code, error, "task_not_launchable", "held", before)

    def test_same_attempt_amendment_between_claim_and_on_launch_refuses(self):
        _payload, nested = self.pool_handoff()
        before = self.planner()

        def amend():
            conn = sqlite3.connect(self.db)
            try:
                with conn:
                    conn.execute("UPDATE tasks SET acceptance_cmd = 'false' WHERE task_id = 'candidate'")
            finally:
                conn.close()

        code, error = self.run_with_change(nested, amend)
        self.assertRefusedUntouched(code, error, "contract_changed", "queued", before)


class R3NestedPlannerOwnerTests(_NestedRollbackAssertions, NestedPoolLaunchTests):
    """R2 #4: a nested launch writes its planner address only with its claimed running transition."""

    OLD = {"OCX_PLANNER_PANE": "w-old:p1", "OCX_PLANNER_SESSION": "old-session"}

    def test_stale_nested_handoff_never_overwrites_the_replacement_planner(self):
        with patch.dict(os.environ, self.OLD):
            _payload, nested = self.pool_handoff()
        self.assertEqual(self.planner(), ("w-old:p1", "old-session", 1))
        # Archive and recut: a replacement attempt owned by a different planner.
        conn = sqlite3.connect(self.db)
        try:
            with conn:
                conn.execute("UPDATE tasks SET attempt_id = 2, state = 'queued', planner_pane_id = 'w-new:p2', "
                             "planner_session = 'new-session' WHERE task_id = 'candidate'")
        finally:
            conn.close()
        with patch.dict(os.environ, self.OLD):  # the pool forwards the original planner address
            code, _, error = self.invoke([*nested, "--json"])
        self.assertEqual(code, 1)
        self.assertIn("attempt_changed", error)
        self.assertEqual(_RecordingInPlace.launches, [], "0 worker processes")
        # The stale claim is refused at claim time: never claimed, never confirmed.
        self.assertFullRollback(state="queued", planner=("w-new:p2", "new-session", 2), claim_status="refused")

    def test_a_claimed_nested_launch_writes_its_planner_with_the_running_transition(self):
        _payload, nested = self.pool_handoff()
        with patch.dict(os.environ, {"OCX_PLANNER_PANE": "w-live:p3", "OCX_PLANNER_SESSION": "live-session"}):
            code, _, error = self.invoke([*nested, "--json"])
        self.assertEqual(code, 0, error)
        # Not written before the claim: the before-start observation still saw no address.
        self.assertEqual(_RecordingInPlace.observations[0], ("before_start", ("queued", ["claimed"], [])))
        self.assertEqual(self.planner(), ("w-live:p3", "live-session", 1))
        self.assertEqual(self.task_state(), "running")


class R3ScopedRefusalAfterReviewingTests(_R2CliCase):
    """R2 #5: a scoped refusal after `reviewing` recovers the claimed attempt, releases the lock."""

    def lock_rows(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(REVIEW_ADMISSION_LOCK_DDL)
            return conn.execute("SELECT owner FROM mcp_review_locks").fetchall()
        finally:
            conn.close()

    def refuse_after_reviewing(self, how, auth_id):
        grant(self.db, auth_id=auth_id, base_cap=2, extra_rounds=1)
        real_critic = self.critic
        seen = []

        def change_then_critic(task, **kwargs):
            seen.append(self.task_state())  # the CLI already moved the task to reviewing
            change_grant(self.db, auth_id, how)
            return real_critic(task, **kwargs)

        with patch("ocx.cli.run_critic_review", side_effect=change_then_critic):
            code, _, error = self.run_review("--review-auth-id", auth_id, "--max-rounds", "3",
                                             responses=[approve_for(["module.py"])])
        self.assertEqual(seen, ["reviewing"])
        return code, error

    def test_revoked_or_expired_grant_after_reviewing_recovers_the_task(self):
        self.verify()
        for how, code_text in (("revoke", "authorization_revoked"), ("expire", "authorization_expired")):
            with self.subTest(how):
                code, error = self.refuse_after_reviewing(how, f"rra-late-{how}")
                self.assertEqual(code, 1)
                self.assertIn(code_text, error)
                self.assertEqual(self.process.argvs, [], "0 runner calls")
                claim = claim_details(self.db)[-1]
                self.assertEqual((claim.claim_status, claim.confirmed_at, claim.outcome), ("failed", None, "refused"))
                self.assertEqual(self.lock_rows(), [], "the admission lock was released")
                self.assertEqual(self.task_state(), "needs_you", "recovered out of reviewing")
                self.assertEqual(self.reviews(), [])


class R3ReviewLockReclaimTests(_McpGateCase):
    """R2 #6: a live MCP server reclaims its own abandoned lock; an in-flight lock is never stolen."""

    def lock_owners(self):
        return [row[0] for row in self.query("SELECT owner FROM mcp_review_locks")]

    def test_failed_release_in_a_live_server_is_reclaimed_without_a_restart(self):
        self.recording_runner(changes_for(["src/helper.py"]))
        locked = sqlite3.OperationalError("database is locked")
        with patch("ocx.governance._delete_review_lock_row", side_effect=locked):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        [abandoned] = self.lock_owners()
        self.assertIn(f"|{os.getpid()}|", abandoned, "left behind by this (still live) server process")
        runner = self.recording_runner(changes_for(["src/helper.py"]))
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["stage2"]["round_num"], 2)
        self.assertEqual(len(runner.argvs), 1)
        self.assertEqual(self.lock_owners(), [], "the reclaimed lock was released normally")

    def test_an_in_flight_lock_of_this_process_is_never_stolen(self):
        runner = self.recording_runner(approve_for(["src/helper.py"]))
        holder = sqlite3.connect(self.db)
        self.addCleanup(holder.close)
        owner = acquire_review_admission_lock(holder, "demo-repo", "task-one")
        real_time = time.time
        with patch("ocx.governance.time", SimpleNamespace(time=lambda: real_time() + 4000)):  # past the lease
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
            self.assertTrue(is_error)
            self.assertIn("already in progress", payload["error"])
            other = sqlite3.connect(self.db)
            try:
                with self.assertRaises(GovernanceError) as raised:
                    acquire_review_admission_lock(other, "demo-repo", "task-one")
            finally:
                other.close()
            self.assertEqual(raised.exception.code, "review_in_progress")
        self.assertEqual((runner.argvs, self.lock_owners()), ([], [owner]))
        release_review_admission_lock(holder, "demo-repo", "task-one", owner)
        self.assertEqual(self.lock_owners(), [])

    def test_a_failed_release_frees_the_token_but_keeps_other_rows_protected(self):
        holder = sqlite3.connect(self.db)
        self.addCleanup(holder.close)
        owner = acquire_review_admission_lock(holder, "demo-repo", "task-one")
        with patch("ocx.governance._delete_review_lock_row", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                release_review_admission_lock(holder, "demo-repo", "task-one", owner)
        self.assertEqual(self.lock_owners(), [owner])
        reclaimed = acquire_review_admission_lock(holder, "demo-repo", "task-one")  # no clock advance needed
        self.assertNotEqual(reclaimed, owner)
        self.assertEqual(self.lock_owners(), [reclaimed])
        with self.assertRaises(GovernanceError):
            acquire_review_admission_lock(holder, "demo-repo", "task-one")  # the new request is in flight
        release_review_admission_lock(holder, "demo-repo", "task-one", reclaimed)


class R3McpHandoffStatusTests(_McpGateCase):
    """R2 #7: MCP reports handoff success and a confirmed worker launch separately."""

    def dispatch_with_outer_pool(self, task_id, *, then=None, exit_code=0, issue=True, claim_changes=None):
        launch_id = f"launch-worker-{task_id}"
        handoff = {"handoff": True, "launch_id": launch_id, "backend": "pool", "pane_id": "w9:p1"}

        def outer_pool(argv, **kw):
            conn = sqlite3.connect(self.db)
            try:
                if issue:
                    fields = dict(project="demo-repo", task_id=task_id, attempt_id=1,
                                  contract_fingerprint="fp-handoff", role="worker", executor="claude",
                                  launch_id=launch_id, issued_task_state="queued")
                    fields.update(claim_changes or {})
                    issue_launch_claim(conn, **fields)
                if then is not None:
                    then(conn, launch_id, task_id)
            finally:
                conn.close()
            return subprocess.CompletedProcess(argv, exit_code, json.dumps(handoff), "" if exit_code == 0 else "boom")

        self.server.runner = outer_pool
        repo = self.tmp / "repos" / "demo-repo"
        return self.call("pitloop_dispatch", {
            "task_id": task_id, "repo": str(repo), "goal": "Add another helper", "allowed_paths": ["src/"],
            "acceptance_cmd": "true", "tier": 2, "executor": "claude", "launch": True,
        })

    @staticmethod
    def nested_confirms(conn, launch_id, task_id):
        claim_authorized_launch(conn, launch_id=launch_id, role="worker", executor="claude", claimed_by="nested",
                                project="demo-repo", task_id=task_id, attempt_id=1,
                                live_contract_fingerprint="fp-handoff")
        confirm_launch_claim(conn, launch_id, actor="nested")

    @staticmethod
    def nested_refused(conn, launch_id, task_id):
        try:
            claim_authorized_launch(conn, launch_id=launch_id, role="worker", executor="codex", claimed_by="nested",
                                    project="demo-repo", task_id=task_id, attempt_id=1)
        except GovernanceError:
            pass

    def status(self, payload):
        return (payload.get("launched"), payload.get("launch_pending"), payload.get("launch_claim_status"))

    def test_pending_handoff_is_a_successful_dispatch_but_not_a_launch(self):
        payload, is_error = self.dispatch_with_outer_pool("task-pending")
        self.assertFalse(is_error, payload)
        self.assertTrue(payload["handoff_ok"])
        self.assertEqual(self.status(payload), (False, True, "pending"))

    def test_already_confirmed_nested_launch_is_launched_and_not_pending(self):
        payload, is_error = self.dispatch_with_outer_pool("task-confirmed", then=self.nested_confirms)
        self.assertFalse(is_error, payload)
        self.assertEqual(self.status(payload), (True, False, "confirmed"))

    def test_refused_claim_or_failed_handoff_is_a_dispatch_failure(self):
        payload, is_error = self.dispatch_with_outer_pool("task-refused", then=self.nested_refused)
        self.assertTrue(is_error)
        self.assertEqual(self.status(payload), (False, False, "refused"))
        payload, is_error = self.dispatch_with_outer_pool("task-failed-handoff", exit_code=3)
        self.assertTrue(is_error)
        self.assertFalse(payload["handoff_ok"])
        self.assertEqual(self.status(payload)[:2], (False, False))

    def assertFailsClosed(self, payload, is_error):
        self.assertTrue(is_error, payload)
        self.assertTrue(payload["handoff_ok"], "the outer handoff itself succeeded")
        self.assertEqual(self.status(payload), (False, False, None))
        self.assertIn("missing, mismatched or stale", payload["error"])

    def test_missing_claim_id_on_a_handoff_fails_closed(self):
        self.assertFailsClosed(*self.dispatch_with_outer_pool("task-no-claim", issue=False))

    def test_mismatched_claim_project_task_or_role_fails_closed(self):
        for name, changes in (("project", {"project": "other-repo"}), ("task_id", {"task_id": "task-other"}),
                              ("role", {"role": "reviewer"})):
            with self.subTest(name):
                self.assertFailsClosed(*self.dispatch_with_outer_pool(f"task-mismatch-{name}", claim_changes=changes))

    def test_stale_attempt_claim_fails_closed(self):
        def recut(conn, launch_id, task_id):
            with conn:  # archive + recut after the handoff: the live row is now attempt 2
                conn.execute("UPDATE tasks SET attempt_id = 2 WHERE project = 'demo-repo' AND task_id = ?", (task_id,))

        self.assertFailsClosed(*self.dispatch_with_outer_pool("task-stale", then=recut))
        # A claim already confirmed for the old attempt is stale too: never reported as launched.
        def confirm_then_recut(conn, launch_id, task_id):
            self.nested_confirms(conn, launch_id, task_id)
            recut(conn, launch_id, task_id)

        self.assertFailsClosed(*self.dispatch_with_outer_pool("task-stale-confirmed", then=confirm_then_recut))


# --------------------------------------------------------------------------- Codex R3 (review 190) fixes


def _sql(db, statement, params=()):
    """One committed write from another connection (a planner, a recut or an amendment)."""
    conn = sqlite3.connect(db)
    try:
        with conn:
            conn.execute(statement, params)
    finally:
        conn.close()


def _consumed_events(db):
    conn = sqlite3.connect(db)
    try:
        return [e for e in list_launch_claim_events(conn) if e["event_kind"] == "consumed"]
    finally:
        conn.close()


def _consume_refusals(db):
    """The `refused` audit events written by consume_launch_claim (reason `consume <code>: ...`)."""
    conn = sqlite3.connect(db)
    try:
        return [e["reason"].split(":")[0] for e in list_launch_claim_events(conn)
                if e["event_kind"] == "refused" and (e["reason"] or "").startswith("consume ")]
    finally:
        conn.close()


class _R4McpCase(_McpGateCase):
    def gate(self, **arguments):
        return self.call("pitloop_gate", {"task_id": "task-one", "run_review": True, **arguments})

    def lock_rows(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(REVIEW_ADMISSION_LOCK_DDL)
            return conn.execute("SELECT owner FROM mcp_review_locks").fetchall()
        finally:
            conn.close()

    def task_state(self):
        return self.query("SELECT state FROM tasks WHERE task_id = 'task-one'")[0][0]

    def assertPrimaryRefused(self, runner):
        self.assertEqual(runner.argvs, [], "0 runner calls")
        self.assertEqual(self.query("SELECT role, claim_status, confirmed_at, outcome FROM launch_claims"),
                         [("reviewer", "failed", None, "refused")], "the unused claim is settled refused, never confirmed")
        self.assertEqual(self.lock_rows(), [], "the review admission lock was released")


class R4McpGrantRevokedDuringReviewingTests(_R4McpCase):
    """R3 #1: a grant revoked while the task enters `reviewing` launches no MCP critic (serial or parallel)."""

    def revoke_during_reviewing(self, *, parallel):
        auth_id = f"rra-r4-{'parallel' if parallel else 'serial'}"
        grant(self.db, project="demo-repo", task_id="task-one", auth_id=auth_id, base_cap=2, extra_rounds=1)
        real_ready = cli._ensure_transition_ready
        seen = []

        def enter_then_revoke(machine, task, target, *args, **kwargs):
            task = real_ready(machine, task, target, *args, **kwargs)
            if target == "reviewing":  # committed after the primary claim, during the transition
                seen.append(task.state)
                change_grant(self.db, auth_id, "revoke")
            return task

        runner = self.recording_runner(approve_for(["src/helper.py"]))
        with patch("ocx.cli._ensure_transition_ready", side_effect=enter_then_revoke):
            payload, is_error = self.gate(review_auth_id=auth_id, max_rounds=3, parallel_review=parallel)
        self.assertEqual(seen, ["reviewing"])
        self.assertTrue(is_error, payload)
        self.assertIn("authorization_revoked", json.dumps(payload))
        self.assertPrimaryRefused(runner)
        self.assertEqual(self.task_state(), "needs_you", "recovered out of reviewing")

    def test_serial_gate_revalidates_the_live_grant_before_the_critic(self):
        self.revoke_during_reviewing(parallel=False)

    def test_parallel_gate_revalidates_the_live_grant_before_submitting_the_critic(self):
        self.revoke_during_reviewing(parallel=True)

    def test_parallel_gate_with_a_live_grant_still_runs_the_critic(self):
        grant(self.db, project="demo-repo", task_id="task-one", auth_id="rra-r4-ok", base_cap=2, extra_rounds=1)
        runner = self.recording_runner(approve_for(["src/helper.py"]))
        payload, is_error = self.gate(review_auth_id="rra-r4-ok", max_rounds=3, parallel_review=True)
        self.assertFalse(is_error, payload)
        self.assertEqual((len(runner.argvs), payload["stage2"]["review_auth_id"]), (1, "rra-r4-ok"))


class R4McpPlannerHoldAfterPrimaryClaimTests(_R4McpCase):
    """R3 #2 (MCP): a planner hold committed after the primary claim is never overwritten to reviewing."""

    def hold_after_claim(self, *, parallel):
        real_claim = cli._claim_reviewer_launch

        def claim_then_hold(*args, **kwargs):
            claim = real_claim(*args, **kwargs)
            _sql(self.db, "UPDATE tasks SET state = 'held' WHERE task_id = 'task-one'")
            return claim

        runner = self.recording_runner(approve_for(["src/helper.py"]))
        with patch("ocx.cli._claim_reviewer_launch", side_effect=claim_then_hold):
            payload, is_error = self.gate(parallel_review=parallel)
        self.assertTrue(is_error, payload)
        self.assertIn("held", json.dumps(payload))
        self.assertEqual(self.task_state(), "held", "the planner hold is preserved")
        self.assertPrimaryRefused(runner)

    def test_serial_gate_keeps_a_planner_hold(self):
        self.hold_after_claim(parallel=False)

    def test_parallel_gate_keeps_a_planner_hold(self):
        self.hold_after_claim(parallel=True)


class R4CliPlannerHoldAfterPrimaryClaimTests(_R2CliCase):
    """R3 #2 (CLI): the shared reviewing transition re-checks launchability on the live row."""

    def lock_rows(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(REVIEW_ADMISSION_LOCK_DDL)
            return conn.execute("SELECT owner FROM mcp_review_locks").fetchall()
        finally:
            conn.close()

    def hold_after_claim(self, *, captured_state=None):
        self.verify()
        if captured_state is not None:
            _sql(self.db, "UPDATE tasks SET state = ? WHERE task_id = 'candidate'", (captured_state,))
        real_claim = cli._claim_reviewer_launch
        captured = []

        def claim_then_hold(machine, task, cfg, **kwargs):
            captured.append(task.state)
            claim = real_claim(machine, task, cfg, **kwargs)
            _sql(self.db, "UPDATE tasks SET state = 'held' WHERE task_id = 'candidate'")
            return claim

        with patch("ocx.cli._claim_reviewer_launch", side_effect=claim_then_hold):
            code, payload, error = self.run_review(responses=[approve_for(["module.py"])])
        self.assertNotEqual(code, 0, payload)
        self.assertIn("held", error + json.dumps(payload))
        self.assertEqual(self.task_state(), "held", "the planner hold is preserved")
        self.assertEqual(self.process.argvs, [], "0 runner calls")
        [claim] = claim_details(self.db)
        self.assertEqual((claim.claim_status, claim.confirmed_at, claim.outcome), ("failed", None, "refused"))
        self.assertEqual(self.lock_rows(), [], "the review admission lock was released")
        return captured

    def test_hold_after_the_primary_claim_is_preserved(self):
        self.hold_after_claim()

    def test_hold_is_preserved_when_the_captured_task_already_said_reviewing(self):
        captured = self.hold_after_claim(captured_state="reviewing")
        self.assertEqual(captured, ["reviewing"], "the snapshot said reviewing; the live row was still checked")


class R4EnterPrimaryReviewingTests(LaunchClaimTestCase):
    """R3 #2 (shared boundary): never short-circuit on a snapshot that already says `reviewing`."""

    def setUp(self):
        super().setUp()
        self.machine.transition_task("pitloop", "t1", "running", source="test")
        self.machine.transition_task("pitloop", "t1", "verifying", source="test")
        self.machine.transition_task("pitloop", "t1", "reviewing", source="test")
        self.captured = self.machine.get_task("pitloop", "t1")
        self.issue("R1", role="reviewer", issued_task_state="reviewing")
        self.primary = self.claim("R1", role="reviewer")

    def enter(self):
        return cli._enter_primary_reviewing(
            self.machine, self.captured, source="test:review", attempt_id=1, contract_guard=None,
            claim=self.primary, actor="test",
        )

    def test_still_reviewing_is_a_guarded_no_op(self):
        self.assertEqual(self.enter().state, "reviewing")
        self.assertEqual(get_launch_claim(self.conn, "R1").claim_status, "claimed")

    def test_live_hold_or_post_claim_failure_refuses_and_settles_the_claim(self):
        for state in ("held", "cancelled", "failed"):
            with self.subTest(state):
                self.conn.execute("UPDATE launch_claims SET claim_status = 'claimed', outcome = NULL, "
                                  "outcome_reason = NULL, outcome_at = NULL WHERE launch_id = 'R1'")
                self.conn.execute("UPDATE tasks SET state = ? WHERE task_id = 't1'", (state,))
                self.conn.commit()
                with self.assertRaises(cli.TaskNotLaunchableError):
                    self.enter()
                self.assertEqual(self.machine.get_task("pitloop", "t1").state, state, "never overwritten")
                claim = get_launch_claim(self.conn, "R1")
                self.assertEqual((claim.claim_status, claim.confirmed_at, claim.outcome), ("failed", None, "refused"))


class R4PublicFallbackLiveTaskTests(_R1HomeMixin, GovernanceTestCase):
    """R3 #3 (public API): consumption re-reads the live task row; a hold, recut or amendment refuses."""

    MUTATIONS = {
        "held": "UPDATE tasks SET state = 'held'",
        "left_reviewing": "UPDATE tasks SET state = 'needs_you'",
        "recut": "UPDATE tasks SET attempt_id = 2",
        "amended_goal": "UPDATE tasks SET goal = 'Handle more input.'",
        "amended_paths": "UPDATE tasks SET allowed_paths_json = '[\"module.py\", \"other.py\"]'",
        "amended_acceptance": "UPDATE tasks SET acceptance_cmd = 'false'",
    }

    def setUp(self):
        super().setUp()
        self.isolate_home()
        record_review_round_authorization(
            self.conn, project="pitloop", task_id="t1", attempt_id=1, scope_kind="review_round_extension",
            extra_rounds=1, base_cap=2, actor="operator", reason="recorded human decision",
            expires_at="2026-12-15T13:00:00Z", auth_id="rra-1", now_utc=NOW,
        )

    def deferred_request(self, runner):
        with self.assertRaises(CriticFallbackRequested) as raised:
            run_critic_review(
                managed_task(), base_sha="base-sha", head_sha="head-sha",
                diff_text="diff --git a/module.py b/module.py\n+x\n", round_num=3, reviewer="codex", model="gpt-5.5",
                runner=runner, now_iso=NOW, load_base_rules=False, authority_connection=self.conn,
                authority_now_utc=NOW, review_auth_id="rra-1", defer_fallback=True,
            )
        return raised.exception.request

    def consumed(self, launch_id):
        return [e for e in list_launch_claim_events(self.conn, launch_id) if e["event_kind"] == "consumed"]

    def test_task_changed_after_the_secondary_claim_fails_closed(self):
        for name, statement in self.MUTATIONS.items():
            with self.subTest(name):
                self.conn.execute("DELETE FROM tasks")
                self.conn.commit()
                runner = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"])])
                request = self.deferred_request(runner)
                claim = owner_fallback_claim(self.conn, request, f"FB-{name}")
                self.conn.execute(statement + " WHERE project = 'pitloop' AND task_id = 't1'")
                self.conn.commit()
                with self.assertRaises(ScopedAuthorityError) as raised:
                    run_critic_fallback_review(request, authority_connection=self.conn, authority_now_utc=NOW,
                                               secondary_claim=claim)
                self.assertEqual(raised.exception.code, "fallback_task_changed", raised.exception)
                self.assertEqual(len(runner.argvs), 1, "0 secondary runner calls")
                self.assertEqual(self.consumed(f"FB-{name}"), [], "0 consumed events")

    def test_live_contract_fingerprint_mismatch_fails_closed_and_a_match_runs_once(self):
        runner = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"])])
        request = self.deferred_request(runner)
        claim = owner_fallback_claim(self.conn, request, "FB-fp")
        with self.assertRaises(ScopedAuthorityError) as raised:
            run_critic_fallback_review(request, authority_connection=self.conn, authority_now_utc=NOW,
                                       secondary_claim=claim, live_contract_fingerprint_fn=lambda: "fp-amended")
        self.assertEqual(raised.exception.code, "fallback_task_changed")
        self.assertEqual((len(runner.argvs), self.consumed("FB-fp")), (1, []))
        fresh = owner_fallback_claim(self.conn, request, "FB-fp-ok")
        report = run_critic_fallback_review(request, authority_connection=self.conn, authority_now_utc=NOW,
                                            secondary_claim=fresh, live_contract_fingerprint_fn=lambda: "fp-1")
        self.assertEqual((len(runner.argvs), report.verdict, len(self.consumed("FB-fp-ok"))), (2, "approve", 1))


class R4CliFallbackLiveTaskTests(_CliReviewCase):
    """R3 #3 (CLI owner phase): a task change after the secondary claim launches no secondary."""

    def setUp(self):
        super().setUp()
        home = self.root / "home"
        home.mkdir()
        env = patch.dict(os.environ, {"HOME": str(home), "CODEX_HOME": str(home / ".codex"),
                                      "PITLOOP_PROFILES_PATH": str(self.root / "no-profiles.toml")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PITLOOP_PROFILE", None)
        self.config.write_text(json.dumps({}))
        self.process = None

    def critic(self, task, **kwargs):
        self.calls.append(kwargs)
        return run_critic_review(task, runner=self.process, load_base_rules=False, **kwargs)

    def change_after_secondary_claim(self, statement, refusal):
        self.verify()
        real_claim = cli._claim_reviewer_launch

        def claim_then_change(*args, **kwargs):
            claim = real_claim(*args, **kwargs)
            if kwargs.get("fallback_from") is not None:
                _sql(self.db, statement + " WHERE task_id = 'candidate'")
            return claim

        self.process = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"])])
        with patch("ocx.cli._claim_reviewer_launch", side_effect=claim_then_change):
            code, payload, error = self.invoke("review", "--reviewer", "codex", "--model", "gpt-5.5")
        self.assertEqual(len(self.process.argvs), 1, "1 attempted primary, 0 secondary processes")
        self.assertEqual(_consumed_events(self.db), [], "0 consumed events")
        self.assertEqual(_consume_refusals(self.db), [f"consume {refusal}"], "refused inside consume")
        self.assertEqual([(r[3], r[4], r[5]) for r in self.launch_claim_rows()], [
            (None, "confirmed", "model_rejected"), ("gpt-5.5", "failed", "refused"),
        ])

    def test_planner_hold_after_the_secondary_claim(self):
        self.change_after_secondary_claim("UPDATE tasks SET state = 'held'", "task_not_launchable")

    def test_recut_after_the_secondary_claim(self):
        self.change_after_secondary_claim("UPDATE tasks SET attempt_id = 2", "attempt_changed")

    def test_same_attempt_amendment_after_the_secondary_claim(self):
        self.change_after_secondary_claim("UPDATE tasks SET acceptance_cmd = 'false'", "contract_changed")


class R4McpFallbackLiveTaskTests(_R4McpCase):
    """R3 #3 (MCP owner phase): a task change after the secondary claim launches no secondary."""

    def change_after_secondary_claim(self, statement, refusal):
        real_claim = cli._claim_reviewer_launch

        def claim_then_change(*args, **kwargs):
            claim = real_claim(*args, **kwargs)
            if kwargs.get("fallback_from") is not None:
                _sql(self.db, statement + " WHERE task_id = 'task-one'")
            return claim

        runner = self.recording_runner(model_not_found("gpt-6.1-sol"), approve_for(["src/helper.py"]))
        with patch("ocx.cli._claim_reviewer_launch", side_effect=claim_then_change):
            payload, _is_error = self.gate()
        self.assertEqual(len(runner.argvs), 1, "1 attempted primary, 0 secondary processes")
        self.assertEqual(_consumed_events(self.db), [], "0 consumed events")
        self.assertEqual(_consume_refusals(self.db), [f"consume {refusal}"], "refused inside consume")
        self.assertEqual([(r[3], r[4], r[5]) for r in self.claim_rows()], [
            (None, "confirmed", "model_rejected"), ("gpt-6.1-sol", "failed", "refused"),
        ])

    def test_planner_hold_after_the_secondary_claim(self):
        self.change_after_secondary_claim("UPDATE tasks SET state = 'held'", "task_not_launchable")

    def test_recut_after_the_secondary_claim(self):
        self.change_after_secondary_claim("UPDATE tasks SET attempt_id = 2", "attempt_changed")

    def test_same_attempt_amendment_after_the_secondary_claim(self):
        self.change_after_secondary_claim("UPDATE tasks SET goal = 'Add a different helper module'", "contract_changed")


class R4RetirePendingLaunchClaimTests(LaunchClaimTestCase):
    """R3 #4 (governance): only a still-pending claim is retired; a taken claim is never overwritten."""

    def test_pending_claim_is_retired_and_can_never_be_claimed(self):
        self.issue()
        retired, changed = retire_pending_launch_claim(self.conn, "L1", reason="agent not detected", actor="test")
        self.assertTrue(changed)
        self.assertEqual((retired.claim_status, retired.outcome, retired.outcome_reason),
                         ("failed", "handoff_failed", "agent not detected"))
        self.assertEqual(self.events(), [("issued", "worker codex"), ("outcome", "handoff_failed")])
        self.assertClaimRefused("launch_already_claimed")
        self.assertEqual(self.events()[-1][0], "refused")

    def test_claimed_or_confirmed_claim_is_returned_untouched(self):
        self.issue("L-claimed")
        self.claim("L-claimed")
        self.issue("L-confirmed")
        self.claim("L-confirmed")
        confirm_launch_claim(self.conn, "L-confirmed", actor="nested")
        for launch_id, status in (("L-claimed", "claimed"), ("L-confirmed", "confirmed")):
            with self.subTest(status):
                before = get_launch_claim(self.conn, launch_id)
                current, changed = retire_pending_launch_claim(self.conn, launch_id, reason="late timeout")
                self.assertFalse(changed)
                self.assertEqual(current, before)
                self.assertEqual(current.claim_status, status)
                self.assertNotIn("outcome", [kind for kind, _ in self.events(launch_id)])


class _TimeoutPool(_RecordingPool):
    """Types the nested command into the pane, then times out detecting the agent (like ExecutorPoolBackend)."""

    before_raise = None

    def launch(self, plan, *, task_id, wait=False):
        self.argv = list(self.kwargs["ocx_argv_builder"]("w9:p1"))
        if _TimeoutPool.before_raise is not None:
            _TimeoutPool.before_raise(self.argv[1:])
        raise BackendError("no agent detected in pane w9:p1 within 20s")


class R4FailedPoolHandoffTests(NestedPoolLaunchTests):
    """R3 #4 end to end: a failed pool handoff never leaves a launchable pending claim behind."""

    def setUp(self):
        super().setUp()
        _TimeoutPool.before_raise = None

    def failing_handoff(self):
        _RecordingPool.instances = []
        with patch("ocx.cli.ExecutorPoolBackend", _TimeoutPool):
            result = self.invoke([
                "--db", str(self.db), "--state-out", str(self.state), "run", "candidate", "--pool",
                "--executor", "claude", "--config-path", str(self.config), "--json",
            ])
        [pool] = _RecordingPool.instances
        return (*result, pool.argv[1:])

    def test_delayed_first_command_is_refused_and_only_the_retry_worker_launches(self):
        code, _payload, error, delayed = self.failing_handoff()
        self.assertNotEqual(code, 0)
        self.assertIn("no agent detected", error)
        first_id = delayed[delayed.index("--launch-id") + 1]
        [first] = self.claims()
        self.assertEqual((first.launch_id, first.claim_status, first.outcome, first.confirmed_at),
                         (first_id, "failed", "handoff_failed", None), "pending -> failed at handoff failure")
        self.assertEqual(self.events(first_id), [("issued", "worker claude"), ("outcome", "handoff_failed")])
        # The caller retries with a fresh claim; then the delayed first command finally runs.
        _RecordingPool.instances = []
        retry_payload, retry_nested = self.pool_handoff()
        self.assertNotEqual(retry_payload["launch_id"], first_id)
        code, _, error = self.invoke([*delayed, "--json"])
        self.assertEqual(code, 1)
        self.assertIn("launch_already_claimed", error)
        self.assertEqual(_RecordingInPlace.launches, [], "the delayed first command launched nothing")
        code, _, error = self.invoke([*retry_nested, "--json"])
        self.assertEqual(code, 0, error)
        self.assertEqual(len(_RecordingInPlace.launches), 1, "exactly one worker for the attempt")
        self.assertEqual([(c.launch_id, c.claim_status, c.outcome) for c in self.claims()], [
            (first_id, "failed", "handoff_failed"), (retry_payload["launch_id"], "confirmed", "exited"),
        ])
        self.assertEqual([r[0] for r in self.running_transitions()], ["run:inplace"])

    def test_nested_worker_that_already_confirmed_is_reconciled_not_retired(self):
        _TimeoutPool.before_raise = lambda nested: self.invoke([*nested, "--json"])
        code, payload, error, _nested = self.failing_handoff()
        self.assertEqual(code, 0, error)
        self.assertEqual((payload["handoff"], payload["reconciled_claim_status"]), (True, "confirmed"))
        self.assertIn("no agent detected", payload["handoff_warning"])
        [claim] = self.claims()
        self.assertEqual((claim.launch_id, claim.claim_status, claim.outcome),
                         (payload["launch_id"], "confirmed", "exited"), "the live claim is never overwritten")
        self.assertNotIn(("outcome", "handoff_failed"), self.events(claim.launch_id))
        self.assertEqual(len(_RecordingInPlace.launches), 1, "no second worker")

    def test_nested_worker_that_already_claimed_is_reconciled_not_retired(self):
        def nested_claims(nested):
            conn = sqlite3.connect(self.db)
            try:
                claim_authorized_launch(conn, launch_id=nested[nested.index("--launch-id") + 1], role="worker",
                                        executor="claude", claimed_by="nested", project="sample",
                                        task_id="candidate", attempt_id=1)
            finally:
                conn.close()

        _TimeoutPool.before_raise = nested_claims
        code, payload, error, _nested = self.failing_handoff()
        self.assertEqual(code, 0, error)
        self.assertEqual(payload["reconciled_claim_status"], "claimed")
        [claim] = self.claims()
        self.assertEqual((claim.claim_status, claim.outcome), ("claimed", None))
        self.assertEqual(_RecordingInPlace.launches, [], "the outer run never starts a worker itself")


class R4McpHandoffReconcileTests(_McpGateCase):
    """R3 #4 (MCP): a handoff that timed out after the nested worker took its claim is not a failure."""

    def dispatch(self, task_id, *, confirm):
        launch_id = f"launch-worker-{task_id}"
        calls = []

        def outer_pool(argv, **kw):
            calls.append(argv)
            conn = sqlite3.connect(self.db)
            try:
                issue_launch_claim(conn, project="demo-repo", task_id=task_id, attempt_id=1,
                                   contract_fingerprint="fp-handoff", role="worker", executor="claude",
                                   launch_id=launch_id, issued_task_state="queued")
                claim_authorized_launch(conn, launch_id=launch_id, role="worker", executor="claude",
                                        claimed_by="nested", project="demo-repo", task_id=task_id, attempt_id=1,
                                        live_contract_fingerprint="fp-handoff")
                if confirm:
                    confirm_launch_claim(conn, launch_id, actor="nested")
                status = get_launch_claim(conn, launch_id).claim_status
            finally:
                conn.close()
            # Exactly what `run --pool --json` prints when it reconciled a taken claim on timeout.
            handoff = {"handoff": True, "launch_id": launch_id, "backend": "pool", "pane_id": None,
                       "reconciled_claim_status": status,
                       "handoff_warning": "BackendError: no agent detected in pane w9:p1 within 20s"}
            return subprocess.CompletedProcess(argv, 0, json.dumps(handoff), "")

        self.server.runner = outer_pool
        repo = self.tmp / "repos" / "demo-repo"
        payload, is_error = self.call("pitloop_dispatch", {
            "task_id": task_id, "repo": str(repo), "goal": "Add another helper", "allowed_paths": ["src/"],
            "acceptance_cmd": "true", "tier": 2, "executor": "claude", "launch": True,
        })
        self.assertEqual(len(calls), 1, "MCP never retries into a second worker")
        return payload, is_error

    def test_confirmed_nested_worker_is_reported_launched(self):
        payload, is_error = self.dispatch("task-reconciled-confirmed", confirm=True)
        self.assertFalse(is_error, payload)
        self.assertEqual((payload["launched"], payload["launch_pending"], payload["launch_claim_status"]),
                         (True, False, "confirmed"))
        self.assertIn("no agent detected", payload["handoff_warning"])

    def test_claimed_nested_worker_is_reported_pending(self):
        payload, is_error = self.dispatch("task-reconciled-claimed", confirm=False)
        self.assertFalse(is_error, payload)
        self.assertEqual((payload["launched"], payload["launch_pending"], payload["launch_claim_status"]),
                         (False, True, "claimed"))



# --------------------------------------------------------------------------- Codex R4 (review 192) fixes

HOLD_REASON = "planner hold: wait for the R5 ruling (do not publish)"


def _hold_sql(task_id):
    return (f"UPDATE tasks SET state = 'held', reason = ? WHERE task_id = '{task_id}'", (HOLD_REASON,))


class _HeldAssertions:
    """Blocker 1: a held task keeps `held` and its reason; nothing is published, admitted or queued."""

    def held_row(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(f"SELECT state, reason FROM tasks WHERE task_id = '{self.HELD_TASK}'").fetchone()
        finally:
            conn.close()

    def published_rows(self, table, key):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(f"SELECT {key} FROM {table} WHERE task_id = ? AND COALESCE(pending, 0) = 0 "
                                f"ORDER BY {key}", (self.HELD_TASK,)).fetchall()
        finally:
            conn.close()

    def to_states_since(self, marker):
        conn = sqlite3.connect(self.db)
        try:
            return [r[0] for r in conn.execute(
                "SELECT to_state FROM task_events WHERE task_id = ? AND rowid > ? ORDER BY rowid",
                (self.HELD_TASK, marker))]
        finally:
            conn.close()

    def event_marker(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM task_events").fetchone()[0]
        finally:
            conn.close()

    def live_admitted(self):
        with TaskStateMachine(self.db, self.db.with_name("admission-state.json")) as machine:
            task = machine.get_task(self.HELD_PROJECT, self.HELD_TASK)
            head = subprocess.run(["git", "-C", str(task.worktree or task.repo_root), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip()
            return cli._admission_snapshot(machine, task, cli.load_config(self.config), head,
                                           config_path=self.config).get("admitted")

    def assertHoldKept(self, payload, *, marker, review_rows_before, verification_rows_before=None):
        self.assertEqual(self.held_row(), ("held", HOLD_REASON), "state and original reason kept verbatim")
        self.assertNotEqual((payload or {}).get("passed"), True, "no actionable success while held")
        admission = (payload or {}).get("admission")
        if isinstance(admission, dict):
            self.assertFalse(admission.get("admitted"), admission)
        self.assertEqual(self.published_rows("critic_reviews", "review_id"), review_rows_before,
                         "no review evidence published while held")
        if verification_rows_before is not None:
            self.assertEqual(self.published_rows("verifications", "verification_id"), verification_rows_before,
                             "no verification evidence published while held")
        self.assertFalse(self.live_admitted(), "never admitted while held")
        self.assertNotIn("ready_to_merge", self.to_states_since(marker), "no queue promotion")
        self.assertEqual([s for s in self.to_states_since(marker) if s in ("needs_you", "failed")], [],
                         "never parked or failed out of the hold")


class R5CliHeldPublicationTests(_HeldAssertions, _R2CliCase):
    """Blocker 1 (CLI review): a hold committed during the review wins inside the publication."""

    HELD_PROJECT, HELD_TASK = "sample", "candidate"

    def hold_then(self, respond):
        def response(command):
            _sql(self.db, *_hold_sql(self.HELD_TASK))
            return respond(command)
        return response

    def test_late_critic_approval_while_held_is_never_published(self):
        self.verify()
        marker, before = self.event_marker(), self.published_rows("critic_reviews", "review_id")
        code, payload, error = self.run_review(responses=[self.hold_then(approve_for(["module.py"]))])
        self.assertNotEqual(code, 0, error)
        self.assertEqual(len(self.process.argvs), 1)
        self.assertHoldKept(payload, marker=marker, review_rows_before=before)
        self.assertEqual((payload["verdict"], payload.get("held")), ("approve", True))
        self.assertEqual((payload["admission"]["admitted"], payload["admission"].get("code")), (False, "task_held"))
        self.assertEqual(payload["admission"].get("hold_reason"), HOLD_REASON)

    def test_declined_fallback_after_a_hold_never_parks_the_task(self):
        self.verify()
        real_claim = cli._claim_reviewer_launch

        def claim_then_hold(*args, **kwargs):
            claim = real_claim(*args, **kwargs)
            if kwargs.get("fallback_from") is not None:
                _sql(self.db, *_hold_sql(self.HELD_TASK))
            return claim

        marker, before = self.event_marker(), self.published_rows("critic_reviews", "review_id")
        with patch("ocx.cli._claim_reviewer_launch", side_effect=claim_then_hold):
            code, payload, error = self.run_review(
                "--reviewer", "codex", "--model", "gpt-5.5",
                responses=[model_not_found("gpt-5.5"), approve_for(["module.py"])],
            )
        self.assertNotEqual(code, 0, error)
        self.assertEqual(len(self.process.argvs), 1, "0 secondary processes")
        self.assertHoldKept(payload, marker=marker, review_rows_before=before)
        self.assertEqual((payload["verdict"], payload.get("held"), payload["admission"].get("code")),
                         ("error", True, "task_held"))


class R5McpHeldPublicationTests(_HeldAssertions, _R4McpCase):
    """Blocker 1 (MCP serial + parallel): review and Stage 1 publications never overwrite a hold."""

    HELD_PROJECT, HELD_TASK = "demo-repo", "task-one"

    def hold_then(self, respond):
        def response(command):
            _sql(self.db, *_hold_sql(self.HELD_TASK))
            return respond(command)
        return response

    def snapshot(self):
        return (self.event_marker(), self.published_rows("critic_reviews", "review_id"))

    def test_late_critic_approval_while_held_is_never_published(self):
        self.recording_runner(self.hold_then(approve_for(["src/helper.py"])))
        marker, before = self.snapshot()
        payload, is_error = self.gate()
        self.assertHoldKept(payload, marker=marker, review_rows_before=before)
        self.assertTrue(is_error, payload)
        self.assertTrue(payload.get("held"), payload)
        self.assertEqual(payload["admission"]["code"], "task_held")

    def test_declined_fallback_after_a_hold_never_parks_the_task(self):
        real_claim = cli._claim_reviewer_launch

        def claim_then_hold(*args, **kwargs):
            claim = real_claim(*args, **kwargs)
            if kwargs.get("fallback_from") is not None:
                _sql(self.db, *_hold_sql(self.HELD_TASK))
            return claim

        runner = self.recording_runner(model_not_found("gpt-6.1-sol"), approve_for(["src/helper.py"]))
        marker, before = self.snapshot()
        with patch("ocx.cli._claim_reviewer_launch", side_effect=claim_then_hold):
            payload, is_error = self.gate()
        self.assertEqual(len(runner.argvs), 1, "0 secondary processes")
        self.assertHoldKept(payload, marker=marker, review_rows_before=before)
        self.assertTrue(is_error, payload)
        self.assertTrue(payload.get("held"), payload)

    def test_critic_error_after_a_hold_never_parks_the_task(self):
        def crash(command):
            raise RuntimeError("critic process crashed")

        self.recording_runner(self.hold_then(crash))
        marker, before = self.snapshot()
        payload, is_error = self.gate()
        self.assertTrue(is_error, payload)
        self.assertIn("critic process crashed", json.dumps(payload))
        self.assertHoldKept(payload, marker=marker, review_rows_before=before)

    def parallel_stage1(self, outcome):
        from ocx import mcp_server

        real = mcp_server.run_verification
        calls = []

        def verification(task, **kwargs):
            calls.append(task.acceptance_cmd)
            report = real(task, **kwargs)
            if len(calls) == 2:  # the full Stage 1 run, concurrent with the critic
                _sql(self.db, *_hold_sql(self.HELD_TASK))
                if outcome == "raises":
                    raise RuntimeError("acceptance runner crashed")
                report = replace(report, passed=False, checks=tuple(
                    replace(check, passed=False) if index == 0 else check
                    for index, check in enumerate(report.checks)))
            return report

        self.recording_runner(approve_for(["src/helper.py"]))
        marker, before = self.snapshot()
        verified_before = self.published_rows("verifications", "verification_id")
        with patch("ocx.mcp_server.run_verification", side_effect=verification):
            payload, is_error = self.gate(parallel_review=True)
        self.assertEqual(len(calls), 2)
        self.assertHoldKept(payload, marker=marker, review_rows_before=before,
                            verification_rows_before=verified_before)
        self.assertTrue(is_error, payload)
        return payload

    def test_parallel_stage1_verification_failure_while_held(self):
        payload = self.parallel_stage1("fails")
        self.assertTrue(payload.get("held"), payload)
        self.assertEqual(payload["admission"]["code"], "task_held")

    def test_parallel_stage1_verification_error_while_held(self):
        payload = self.parallel_stage1("raises")
        self.assertIn("acceptance runner crashed", json.dumps(payload))


class R5PublishFailedRecoveryHoldTests(_HeldAssertions, _R2CliCase):
    """Blocker 1 (`publish:failed`): parking re-checks the hold inside its own transaction."""

    HELD_PROJECT, HELD_TASK = "sample", "candidate"

    def test_receipt_failure_after_a_hold_never_parks_the_task(self):
        self.verify()
        real_get = TaskStateMachine.get_task
        armed = []

        def write_fails(*_args, **_kwargs):
            armed.append(True)
            raise OSError("receipt disk full")

        def get_then_hold(machine, project, task_id):
            current = real_get(machine, project, task_id)
            if armed and current is not None and current.state != "held":
                # The hold commits right after block() read the task, before its transition.
                _sql(self.db, *_hold_sql(self.HELD_TASK))
            return current

        marker, before = self.event_marker(), self.published_rows("critic_reviews", "review_id")
        with patch("ocx.cli._write_receipt_atomic", side_effect=write_fails), \
                patch.object(TaskStateMachine, "get_task", get_then_hold):
            code, payload, error = self.run_review(responses=[approve_for(["module.py"])])
        self.assertNotEqual(code, 0)
        self.assertIn("receipt disk full", error)
        self.assertEqual(armed, [True])
        self.assertHoldKept(payload, marker=marker, review_rows_before=before)


class R5ConsumeClaimExpiryTests(_R1HomeMixin, IsolatedTestCase):
    """Blocker 3: one post-lock clock judges the secondary claim's expiry AND the live grant."""

    CLAIM_EXPIRES = "2026-12-15T12:15:00Z"  # issued at NOW with the 15-minute TTL

    def setUp(self):
        self.isolate_home()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "tasks.db"
        self.conn = sqlite3.connect(self.db, timeout=15)
        self.addCleanup(self.conn.close)
        self.conn.executescript(SQLITE_DDL)
        record_review_round_authorization(
            self.conn, project="pitloop", task_id="t1", attempt_id=1, scope_kind="review_round_extension",
            extra_rounds=1, base_cap=2, actor="operator", reason="recorded human decision",
            expires_at="2026-12-15T13:00:00Z", auth_id="rra-1", now_utc=NOW,
        )

    def deferred(self, launch_id):
        runner = _RecordingRunner([model_not_found("gpt-5.5"), approve_for(["module.py"]), approve_for(["module.py"])])
        with self.assertRaises(CriticFallbackRequested) as raised:
            run_critic_review(
                managed_task(), base_sha="base-sha", head_sha="head-sha",
                diff_text="diff --git a/module.py b/module.py\n+x\n", round_num=3, reviewer="codex", model="gpt-5.5",
                runner=runner, now_iso=NOW, load_base_rules=False, authority_connection=self.conn,
                authority_now_utc=NOW, review_auth_id="rra-1", defer_fallback=True,
            )
        request = raised.exception.request
        claim = owner_fallback_claim(self.conn, request, launch_id)
        self.assertEqual(claim.expires_at, "2026-12-15T12:15:00.000000Z")
        return runner, request, claim

    def event_kinds(self, launch_id):
        return [(e["event_kind"], (e["reason"] or "").split(":")[0])
                for e in list_launch_claim_events(self.conn, launch_id)]

    def assertExpiredRefusal(self, runner, launch_id, call):
        with self.assertRaises(ScopedAuthorityError) as raised:
            call()
        self.assertEqual(raised.exception.code, "fallback_claim_expired", raised.exception)
        self.assertEqual(len(runner.argvs), 1, "0 secondary runner calls")
        kinds = self.event_kinds(launch_id)
        self.assertNotIn("consumed", [kind for kind, _ in kinds], "0 consumed events")
        self.assertEqual(kinds[-1], ("refused", "consume launch_claim_expired"), "durable refused event")

    def test_malformed_equal_and_past_expiry_refuse_with_a_still_valid_grant(self):
        for name, now, expires in (("malformed", "2026-12-15T12:05:00Z", "soon"),
                                   ("equal", self.CLAIM_EXPIRES, None),
                                   ("past", "2026-12-15T12:30:00Z", None)):
            with self.subTest(name):
                self.conn.execute("DELETE FROM tasks")
                self.conn.commit()
                runner, request, claim = self.deferred(f"FB-{name}")
                if expires is not None:
                    self.conn.execute("UPDATE launch_claims SET expires_at = ? WHERE launch_id = ?",
                                      (expires, claim.launch_id))
                    self.conn.commit()
                self.assertExpiredRefusal(runner, claim.launch_id, lambda: run_critic_fallback_review(
                    request, authority_connection=self.conn, authority_now_utc=now, secondary_claim=claim))

    def test_expiry_crossed_while_waiting_for_the_write_lock_is_refused(self):
        runner, request, claim = self.deferred("FB-lock")
        clock = ["2026-12-15T12:05:00Z"]
        result = {}
        holder = sqlite3.connect(self.db, timeout=15)
        holder.execute("BEGIN IMMEDIATE")

        def fallback():
            conn = sqlite3.connect(self.db, timeout=15)
            try:
                result["report"] = run_critic_fallback_review(
                    request, authority_connection=conn, authority_now_utc=lambda: clock[0], secondary_claim=claim)
            except ScopedAuthorityError as error:
                result["code"] = error.code
            finally:
                conn.close()

        thread = threading.Thread(target=fallback)
        thread.start()
        try:
            time.sleep(0.4)
            self.assertTrue(thread.is_alive(), "the consume transaction is waiting for BEGIN IMMEDIATE")
            clock[0] = "2026-12-15T12:20:00Z"  # past the claim (12:15), grant still valid (13:00)
        finally:
            holder.rollback()
            holder.close()
            thread.join(30)
        self.assertEqual(result, {"code": "fallback_claim_expired"})
        self.assertEqual(len(runner.argvs), 1, "0 secondary runner calls")
        kinds = self.event_kinds("FB-lock")
        self.assertNotIn("consumed", [kind for kind, _ in kinds])
        self.assertEqual(kinds[-1], ("refused", "consume launch_claim_expired"))

    def test_valid_before_expiry_runs_once_and_a_replay_runs_zero_more(self):
        runner, request, claim = self.deferred("FB-ok")
        report = run_critic_fallback_review(request, authority_connection=self.conn,
                                            authority_now_utc="2026-12-15T12:14:59Z", secondary_claim=claim)
        self.assertEqual((report.verdict, len(runner.argvs)), ("approve", 2))
        with self.assertRaises(ScopedAuthorityError) as raised:
            run_critic_fallback_review(request, authority_connection=self.conn,
                                       authority_now_utc="2026-12-15T12:14:59Z", secondary_claim=claim)
        self.assertEqual(raised.exception.code, "fallback_claim_consumed")
        self.assertEqual(len(runner.argvs), 2, "a replay runs zero more times")
        self.assertEqual([kind for kind, _ in self.event_kinds("FB-ok")].count("consumed"), 1)


class R5FallbackMeteringTests(TwoPhaseFallbackCriticTests):
    """Blocker 4: primary cost, status and execution duration count exactly once in every outcome."""

    USAGE = {"input_tokens": 1000, "output_tokens": 200}
    OWNER_WAIT = 100.0

    def setUp(self):
        super().setUp()
        self.clock = [0.0]
        timer = patch("ocx.critic.time", SimpleNamespace(perf_counter=lambda: self.clock[0]))
        timer.start()
        self.addCleanup(timer.stop)

    def takes(self, seconds, respond):
        def response(command):
            self.clock[0] += seconds
            return respond(command)
        return response

    def primary_rejected(self, command):
        return subprocess.CompletedProcess(command, 1, json.dumps({"usage": self.USAGE}),
                                           "error: model 'claude-opus-5-5' not found")

    def secondary_ok(self, command):
        review = json.dumps({"verdict": "approve", "summary": "fallback reviewed", "blockers": [], "notes": [],
                             "reviewed_files": ["module.py"]})
        return subprocess.CompletedProcess(command, 0, json.dumps({
            "type": "result", "result": review, "usage": self.USAGE,
            "modelUsage": {"claude-sonnet-5-5": {"canonicalModel": "claude-sonnet-5-5"}}}), "")

    def deferred(self, *secondary):
        from ocx.loop_engine import harness_usage_cost

        runner = _RecordingRunner([self.takes(2.0, self.primary_rejected), *secondary])
        with self.assertRaises(CriticFallbackRequested) as raised:
            self.primary(runner, executor="codex", author_model="gpt-5.5", reviewer="claude",
                         model="claude-opus-5-5")
        request = raised.exception.request
        primary_cost = harness_usage_cost(json.dumps({"usage": self.USAGE}), model="claude-opus-5-5")
        self.assertEqual(primary_cost[1], "estimated")
        self.clock[0] += self.OWNER_WAIT  # the owner decides and claims: never counted
        return runner, request, primary_cost[0]

    def test_the_request_carries_the_primary_metering_measured_once(self):
        _runner, request, primary_usd = self.deferred()
        self.assertEqual((getattr(request, "primary_cost_usd", None), getattr(request, "primary_cost_status", None)),
                         (primary_usd, "estimated"))
        self.assertEqual((getattr(request, "primary_duration_sec", None), getattr(request, "primary_priced_model", None)),
                         (2.0, "claude-opus-5-5"), "priced as the requested model; duration excludes the owner wait")

    def test_declined_fallback_counts_the_primary_once_at_its_requested_price(self):
        runner, request, primary_usd = self.deferred()
        report = decline_critic_fallback(request, "owner declined")
        self.assertEqual(len(runner.argvs), 1)
        self.assertEqual((report.cost_usd, report.cost_status), (primary_usd, "estimated"), "never re-priced as auto")
        self.assertEqual(report.duration_sec, 2.0, "owner wait excluded")
        self.assertEqual((report.reviewer_requested_model, report.reviewer_executed_model), ("claude-opus-5-5", None))

    def test_successful_fallback_adds_the_secondary_once(self):
        from ocx.loop_engine import harness_usage_cost

        runner, request, primary_usd = self.deferred(self.takes(3.0, self.secondary_ok))
        report = run_critic_fallback_review(request)
        secondary_usd = harness_usage_cost(self.secondary_ok(["claude"]).stdout, model="claude-sonnet-5-5")[0]
        self.assertEqual((report.verdict, len(runner.argvs)), ("approve", 2))
        self.assertAlmostEqual(report.cost_usd, primary_usd + secondary_usd)
        self.assertEqual(report.cost_status, "estimated")
        self.assertEqual(report.duration_sec, 5.0, "primary 2s + secondary 3s; owner wait excluded")
        self.assertEqual((report.reviewer_requested_model, report.reviewer_executed_model),
                         ("claude-opus-5-5", "claude-sonnet-5-5"), "requested pricing != executed identity")

    def test_secondary_startup_refusal_counts_the_primary_once(self):
        runner, request, primary_usd = self.deferred(FileNotFoundError("claude"))
        report = run_critic_fallback_review(request)
        self.assertEqual((report.verdict, len(runner.argvs)), ("error", 2))
        self.assertFalse(report.process_started)
        self.assertEqual((report.cost_usd, report.cost_status), (primary_usd, "estimated"))
        self.assertEqual(report.duration_sec, 2.0)
        self.assertIsNone(report.reviewer_executed_model)

    def test_secondary_pre_launch_refusal_counts_the_primary_once(self):
        runner, request, primary_usd = self.deferred(self.takes(3.0, self.secondary_ok))
        with patch("ocx.critic.fallback_independence_problem", return_value="not independent (test)"):
            report = run_critic_fallback_review(request)
        self.assertEqual((report.verdict, len(runner.argvs)), ("error", 1))
        self.assertEqual((report.cost_usd, report.cost_status, report.duration_sec), (primary_usd, "estimated", 2.0))

    def test_secondary_timeout_keeps_the_total_unknown_and_counts_execution_time_only(self):
        def times_out(command):
            self.clock[0] += 3.0
            raise subprocess.TimeoutExpired(command, 3)

        runner, request, _primary_usd = self.deferred(times_out)
        report = run_critic_fallback_review(request)
        self.assertEqual((report.verdict, len(runner.argvs)), ("error", 2))
        self.assertEqual((report.cost_usd, report.cost_status), (None, "unknown"), "unknown stays unknown")
        self.assertEqual(report.duration_sec, 5.0)


class R5ReconcilePoolHandoffTests(LaunchClaimTestCase):
    """Blocker 5 (shared helper): one reconciliation for every pool handoff, CLI and MCP."""

    def reconcile(self, launch_id="L1", **kwargs):
        from ocx.governance import reconcile_pool_handoff

        status = reconcile_pool_handoff(self.conn, launch_id, project="pitloop", task_id="t1", **kwargs)
        return status.launched, status.launch_pending, status.dispatch_ok

    def confirmed(self, launch_id="L1"):
        self.issue(launch_id)
        self.claim(launch_id)
        confirm_launch_claim(self.conn, launch_id, actor="nested", now_utc=self.CLAIM_NOW)

    def set_state(self, state):
        self.conn.execute("UPDATE tasks SET state = ? WHERE task_id = 't1'", (state,))
        self.conn.commit()

    def test_pending_and_claimed_are_pending(self):
        self.issue("L-pending")
        self.assertEqual(self.reconcile("L-pending"), (False, True, True))
        self.issue("L-claimed")
        self.claim("L-claimed")
        self.assertEqual(self.reconcile("L-claimed"), (False, True, True))

    def test_clean_confirmed_is_launched(self):
        self.confirmed()
        self.set_state("running")
        self.assertEqual(self.reconcile(expected_attempt_id=1), (True, False, True))
        record_launch_outcome(self.conn, "L1", "exited", "worker exit code 0", now_utc=self.CLAIM_NOW)
        self.assertEqual(self.reconcile(), (True, False, True))

    def test_confirmed_with_an_error_or_unknown_outcome_is_a_launch_failure(self):
        for outcome in ("error", "failed", "something-unknown"):
            with self.subTest(outcome):
                launch_id = f"L-{outcome}"
                self.confirmed(launch_id)
                record_launch_outcome(self.conn, launch_id, outcome, "post-confirmation failure", now_utc=self.CLAIM_NOW)
                self.assertEqual(self.reconcile(launch_id), (False, False, False))

    def test_confirmed_whose_task_was_already_failed_before_the_outcome_is_a_launch_failure(self):
        self.confirmed()
        self.set_state("failed")  # recovery committed; outcome not (yet) recorded
        self.assertEqual(self.reconcile(), (False, False, False))

    def test_stale_attempt_missing_and_mismatched_claims_fail_closed(self):
        self.confirmed()
        self.assertEqual(self.reconcile(expected_attempt_id=2), (False, False, False))
        self.conn.execute("UPDATE tasks SET attempt_id = 2 WHERE task_id = 't1'")
        self.conn.commit()
        self.assertEqual(self.reconcile(), (False, False, False))
        self.assertEqual(self.reconcile("L-missing"), (False, False, False))
        self.assertEqual(self.reconcile(""), (False, False, False))
        self.conn.execute("UPDATE tasks SET attempt_id = 1 WHERE task_id = 't1'")
        self.conn.commit()
        self.issue("L-reviewer", role="reviewer")
        self.assertEqual(self.reconcile("L-reviewer"), (False, False, False))

    def test_failed_refused_or_expired_claims_are_launch_failures(self):
        self.issue("L-retired")
        retire_pending_launch_claim(self.conn, "L-retired", reason="handoff failed")
        self.assertEqual(self.reconcile("L-retired"), (False, False, False))
        self.issue("L-held")
        self.set_state("held")
        self.assertEqual(self.reconcile("L-held"), (False, False, False), "a pending claim that can never start")


class _SnapshotProbeConnection:
    """Read-connection proxy: records each SELECT and, once, runs `between_reads` right after the
    first SELECT that reads `launch_claims` has been fully fetched (between two separate reads)."""

    def __init__(self, conn, between_reads=None):
        self._conn = conn
        self._between_reads = between_reads
        self.selects = []
        self.hook_ran = False

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def execute(self, sql, params=()):
        cursor = self._conn.execute(sql, params)
        if not sql.lstrip().upper().startswith("SELECT"):
            return cursor
        description, rows = cursor.description, cursor.fetchall()
        self.selects.append(" ".join(sql.split()))
        if self._between_reads is not None and "launch_claims" in sql:
            hook, self._between_reads = self._between_reads, None
            hook()
            self.hook_ran = True
        return SimpleNamespace(description=description, fetchall=lambda: rows)


class R6ReconcileSnapshotRaceTests(LaunchClaimTestCase):
    """Review 193: the claim and the live task are read in one snapshot across two connections."""

    def setUp(self):
        super().setUp()
        self.conn_read = sqlite3.connect(self.db, timeout=15.0)
        self.addCleanup(self.conn_read.close)
        self.conn_write = sqlite3.connect(self.db, timeout=15.0)
        self.addCleanup(self.conn_write.close)

    def reconcile(self, conn, launch_id="L1"):
        from ocx.governance import reconcile_pool_handoff

        return reconcile_pool_handoff(conn, launch_id, project="pitloop", task_id="t1", expected_attempt_id=1)

    def confirmed_with_state(self, state):
        self.issue()
        self.claim()
        confirm_launch_claim(self.conn, "L1", actor="nested", now_utc=self.CLAIM_NOW)
        self.conn.execute("UPDATE tasks SET state = ? WHERE project = 'pitloop' AND task_id = 't1'", (state,))
        self.conn.commit()

    def outcome_then_hold(self):
        """The worker records outcome=error, then the planner holds the failed task (same attempt)."""
        record_launch_outcome(self.conn_write, "L1", "error", "worker crashed", now_utc=self.CLAIM_NOW)
        self.conn_write.execute("UPDATE tasks SET state = 'held' WHERE project = 'pitloop' AND task_id = 't1'")
        self.conn_write.commit()

    def assertFailure(self, status, code="launch_failed"):
        self.assertEqual((status.launched, status.launch_pending, status.dispatch_ok, status.code),
                         (False, False, False, code), status)

    def test_outcome_and_hold_committed_between_reads_is_still_a_launch_failure(self):
        import re

        self.confirmed_with_state("failed")  # recovery failed the task; the outcome is not written yet
        self.assertFailure(self.reconcile(self.conn_read))  # before the interleaving

        probe = _SnapshotProbeConnection(self.conn_read, self.outcome_then_hold)
        status = self.reconcile(probe)
        self.assertTrue(probe.hook_ran, "the second connection committed during reconciliation")
        self.assertFailure(status)
        claim_reads = [sql for sql in probe.selects if re.search(r"\blaunch_claims\b", sql)]
        task_reads = [sql for sql in probe.selects if re.search(r"\btasks\b", sql)]
        self.assertEqual(len(claim_reads), 1, probe.selects)
        self.assertEqual(task_reads, claim_reads, "claim and live task are read by one SQL statement")

        live = self.conn_read.execute(
            "SELECT state, attempt_id FROM tasks WHERE project = 'pitloop' AND task_id = 't1'").fetchone()
        self.assertEqual(live, ("held", 1), "same-attempt state change committed")
        after = self.reconcile(self.conn_read)  # after the interleaving
        self.assertFailure(after)
        self.assertEqual((after.claim_status, after.outcome), ("confirmed", "error"))

    def test_clean_confirmed_running_missing_task_and_missing_claim_keep_their_codes(self):
        self.confirmed_with_state("running")
        probe = _SnapshotProbeConnection(self.conn_read)
        status = self.reconcile(probe)
        self.assertEqual((status.launched, status.launch_pending, status.dispatch_ok, status.code),
                         (True, False, True, "launched"), status)
        self.assertEqual(len(probe.selects), 1, probe.selects)
        self.assertFailure(self.reconcile(self.conn_read, "L-missing"), "missing_claim")
        self.conn_write.execute("DELETE FROM tasks WHERE project = 'pitloop' AND task_id = 't1'")
        self.conn_write.commit()
        missing_task = self.reconcile(self.conn_read)
        self.assertFailure(missing_task, "task_missing")
        self.assertEqual(missing_task.claim_status, "confirmed")


class _SyncPool(_RecordingPool):
    """A normal handoff whose nested command runs before launch() returns."""

    on_handoff = None

    def launch(self, plan, *, task_id, wait=False):
        self.argv = list(self.kwargs["ocx_argv_builder"]("w9:p1"))
        if _SyncPool.on_handoff is not None:
            _SyncPool.on_handoff(self.argv[1:])
        return SimpleNamespace(pane_id="w9:p1", message="handed off")


class R5PoolPostConfirmationFailureTests(NestedPoolLaunchTests):
    """Blocker 5 end to end (CLI): a worker that failed after confirmation is never a launch success."""

    def setUp(self):
        super().setUp()
        _TimeoutPool.before_raise = None
        _SyncPool.on_handoff = None

    def nested_fails_after_confirmation(self, nested, *, record_outcome=True):
        patches = [patch("ocx.middleware.mark_dispatched", side_effect=OSError("delivery record not writable"))]
        if not record_outcome:  # the window: the task is failed but the outcome was never written
            patches.append(patch("ocx.cli._record_worker_outcome"))
        for item in patches:
            item.start()
        try:
            code, _, error = self.invoke([*nested, "--json"])
        finally:
            for item in reversed(patches):
                item.stop()
        self.assertNotEqual(code, 0)
        self.assertIn("delivery record not writable", error)

    def outer(self, pool):
        with patch("ocx.cli.ExecutorPoolBackend", pool):
            return self.invoke([
                "--db", str(self.db), "--state-out", str(self.state), "run", "candidate", "--pool",
                "--executor", "claude", "--config-path", str(self.config), "--json",
            ])

    def assertLaunchFailure(self, code, payload, *, outcome):
        self.assertNotEqual(code, 0, "never reported as a successful launch")
        [claim] = self.claims()
        self.assertEqual((claim.claim_status, claim.outcome), ("confirmed", outcome))
        self.assertEqual(self.task_state(), "failed")
        self.assertEqual(len(_RecordingInPlace.launches), 1, "zero blind retries")
        if payload is not None:
            self.assertEqual((payload["launched"], payload["launch_pending"], payload["dispatch_ok"]),
                             (False, False, False))

    def test_timed_out_handoff_after_a_post_confirmation_failure(self):
        _TimeoutPool.before_raise = self.nested_fails_after_confirmation
        code, payload, error = self.outer(_TimeoutPool)
        self.assertIn("no agent detected", error)
        self.assertLaunchFailure(code, payload, outcome="error")

    def test_normal_handoff_after_a_post_confirmation_failure(self):
        _SyncPool.on_handoff = self.nested_fails_after_confirmation
        code, payload, _error = self.outer(_SyncPool)
        self.assertLaunchFailure(code, payload, outcome="error")

    def test_failure_window_before_the_outcome_is_recorded(self):
        _TimeoutPool.before_raise = lambda nested: self.nested_fails_after_confirmation(nested, record_outcome=False)
        code, payload, _error = self.outer(_TimeoutPool)
        self.assertLaunchFailure(code, payload, outcome=None)

    def test_clean_normal_handoff_is_launched(self):
        _SyncPool.on_handoff = lambda nested: self.invoke([*nested, "--json"])
        code, payload, error = self.outer(_SyncPool)
        self.assertEqual(code, 0, error)
        self.assertEqual((payload.get("launched"), payload.get("launch_pending"), payload.get("launch_claim_status")),
                         (True, False, "confirmed"))

    def test_plain_pending_handoff_is_pending(self):
        code, payload, error = self.outer(_RecordingPool)
        self.assertEqual(code, 0, error)
        self.assertEqual((payload.get("launched"), payload.get("launch_pending"), payload.get("launch_claim_status")),
                         (False, True, "pending"))


class R5McpHandoffFailureTests(_McpGateCase):
    """Blocker 5 (MCP dispatch): the shared reconciliation never reports a failed worker as launched."""

    def dispatch(self, task_id, *, outcome, task_state):
        launch_id = f"launch-worker-{task_id}"
        calls = []

        def outer_pool(argv, **kw):
            calls.append(argv)
            conn = sqlite3.connect(self.db)
            try:
                issue_launch_claim(conn, project="demo-repo", task_id=task_id, attempt_id=1,
                                   contract_fingerprint="fp-handoff", role="worker", executor="claude",
                                   launch_id=launch_id, issued_task_state="queued")
                claim_authorized_launch(conn, launch_id=launch_id, role="worker", executor="claude",
                                        claimed_by="nested", project="demo-repo", task_id=task_id, attempt_id=1,
                                        live_contract_fingerprint="fp-handoff")
                confirm_launch_claim(conn, launch_id, actor="nested")
                if outcome is not None:
                    record_launch_outcome(conn, launch_id, outcome, "launch confirmation failed")
                with conn:
                    conn.execute("UPDATE tasks SET state = ? WHERE task_id = ?", (task_state, task_id))
            finally:
                conn.close()
            # What an older outer `run --pool` printed for a timed-out handoff it reconciled.
            handoff = {"handoff": True, "launch_id": launch_id, "backend": "pool", "pane_id": None,
                       "reconciled_claim_status": "confirmed",
                       "handoff_warning": "BackendError: no agent detected in pane w9:p1 within 20s"}
            return subprocess.CompletedProcess(argv, 0, json.dumps(handoff), "")

        self.server.runner = outer_pool
        repo = self.tmp / "repos" / "demo-repo"
        payload, is_error = self.call("pitloop_dispatch", {
            "task_id": task_id, "repo": str(repo), "goal": "Add another helper", "allowed_paths": ["src/"],
            "acceptance_cmd": "true", "tier": 2, "executor": "claude", "launch": True,
        })
        self.assertEqual(len(calls), 1, "MCP never retries into a second worker")
        return payload, is_error

    def test_confirmed_worker_with_an_error_outcome_is_a_launch_failure(self):
        payload, is_error = self.dispatch("task-post-confirm-error", outcome="error", task_state="failed")
        self.assertTrue(is_error, payload)
        self.assertEqual((payload["launched"], payload["launch_pending"]), (False, False))
        self.assertEqual(payload["launch_outcome"], "error")

    def test_confirmed_worker_failed_before_its_outcome_is_a_launch_failure(self):
        payload, is_error = self.dispatch("task-post-confirm-window", outcome=None, task_state="failed")
        self.assertTrue(is_error, payload)
        self.assertEqual((payload["launched"], payload["launch_pending"]), (False, False))

    def test_cleanly_exited_worker_is_launched(self):
        payload, is_error = self.dispatch("task-post-confirm-clean", outcome="exited", task_state="running")
        self.assertFalse(is_error, payload)
        self.assertEqual((payload["launched"], payload["launch_pending"]), (True, False))


if __name__ == "__main__":
    unittest.main()
