"""CLI gates with real Git and SQLite, and a stub critic process."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ocx import cli
from ocx.contracts import build_contract
from ocx.critic import run_critic_review
from ocx.state_machine import TaskStateMachine
from tests._isolation import IsolatedTestCase


def blocker(path="module.py"):
    return {"category": "correctness", "file_path": path, "line_number": 1,
            "title": "Missing check", "detail": "Handle the missing input.", "suggested_fix": "Add the check."}


class CriticGateV2E2ETests(IsolatedTestCase):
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
        self.config.write_text("{}")
        self.receipt = self.root / "candidate.receipt.json"
        with self.machine() as machine:
            contract = build_contract(
                task_id="candidate", project="sample", repo_root=self.repo, worktree=self.repo,
                goal="Handle input", base_ref="main", base_sha=self.base, tier=2,
                allowed_paths=("module.py", "evidence/", "auth.py", "tests/"),
                acceptance_cmd="true", executor="claude",
            )
            machine.create_task(contract)
            machine.transition_task("sample", "candidate", "running", source="test")
        # The worktree sits on the task's own branch: admission requires branch and HEAD to agree.
        self.git("checkout", "-b", contract.branch)
        self.change("value = 1\n")
        self.responses = []
        self.calls = []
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
        response = self.responses.pop(0)
        if isinstance(response, dict):
            # CLI review is strict by default: the stub critic reports covering the whole diff.
            response = {"reviewed_files": list(kwargs.get("changed_files") or []), **response}
        def runner(command, **run_kwargs):
            self.last_prompt = command[-1]
            if isinstance(response, Exception):
                raise response
            return subprocess.CompletedProcess(command, 0, json.dumps(response), "")
        return run_critic_review(task, runner=runner, load_base_rules=False, **kwargs)

    def response(self, blockers=()):
        return {"verdict": "changes_requested" if blockers else "approve",
                "summary": "Checked candidate", "blockers": list(blockers), "notes": []}

    def invoke(self, command, *args, text=False):
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = ["--db", str(self.db), "--state-out", str(self.state), command, "candidate",
                "--config-path", str(self.config), *args]
        if not text:
            argv.append("--json")
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(argv)
        output = stdout.getvalue()
        return code, json.loads(output) if output and not text else output, stderr.getvalue()

    def review(self, response=None, *args, text=False):
        self.responses.append(response if response is not None else self.response())
        if "--dry-run" not in args:
            self.verify()  # Stage 1 must exit 0 on current HEAD before review
        return self.invoke("review", *args, text=text)

    def verify(self):
        code, payload, error = self.invoke("verify")
        self.assertEqual(code, 0, error or payload)
        return payload

    def test_excluded_blocker_downgrade_then_true_delta_approval(self):
        (self.repo / "evidence").mkdir()
        (self.repo / "evidence/results.md").write_text("snapshot\n")
        r1_head = self.commit("evidence")
        code, r1, error = self.review(self.response((blocker(), blocker("evidence/results.md"))))
        self.assertEqual(code, 1, error)
        self.assertEqual(r1["downgraded_count"], 1)
        self.assertEqual(len(r1["report"]["blockers"]), 1)
        self.assertEqual(len(r1["report"]["notes"]), 1)
        r2_head = self.change("value = 2\n")
        code, r2, error = self.review()
        self.assertEqual(code, 0, error)
        self.assertEqual(r2["review_mode"], "delta")
        self.assertEqual(r2["prior_head_sha"], r1_head)
        sent = self.calls[-1]
        self.assertIn("-value = 1", sent["diff_text"])
        self.assertNotIn("-value = 0", sent["diff_text"])
        self.assertNotIn("evidence/results.md", sent["diff_text"])
        self.assertEqual(len(sent["prior_blockers"]), 1)
        self.assertIn("Missing check", self.last_prompt)
        self.assertEqual(sent["head_sha"], r2_head)
        receipt = json.loads(self.receipt.read_text())["review"]
        self.assertEqual(receipt["review_mode"], "delta")
        self.assertEqual(receipt["prior_head_sha"], r1_head)
        self.assertEqual(receipt["downgraded_count"], 0)

    def test_timeout_does_not_spend_round_one(self):
        code, first, _ = self.review(subprocess.TimeoutExpired("critic", 1))
        self.assertEqual(code, 1)
        self.assertEqual(first["report"]["verdict"], "error")
        self.assertEqual(first["task"]["review_rounds"], 0)
        code, retry, error = self.review()
        self.assertEqual(code, 0, error)
        self.assertEqual(retry["report"]["round_num"], 1)
        self.assertEqual(retry["review_mode"], "full")
        self.assertEqual(retry["task"]["review_rounds"], 1)

    def test_config_cap_override_validation_and_accept(self):
        self.config.write_text(json.dumps({"review": {"max_rounds_by_tier": {"2": 1}}}))
        self.verify()
        self.review(self.response((blocker(),)))
        code, _, error = self.invoke("review")
        self.assertEqual(code, 1)
        self.assertIn("pitloop accept", error)
        code, _, error = self.invoke("review", "--override", "ok")
        self.assertEqual(code, 1)
        self.assertIn("at least 12", error)
        code, accepted, error = self.invoke("accept", "--reason", "named checks pass")
        self.assertEqual(code, 0, error)
        self.assertEqual(accepted["task"]["state"], "ready_to_merge")
        self.assertEqual(accepted["downgraded_blockers"], 1)
        receipt = json.loads(self.receipt.read_text())
        self.assertTrue(receipt["verify"]["passed"])
        # The critic's review section is preserved verbatim; the override is a separate waiver.
        self.assertEqual(receipt["review"]["verdict"], "changes_requested")
        self.assertEqual(receipt["review"]["review_id"], 1)
        self.assertNotIn("accepted_on_named_checks", receipt["review"])
        self.assertTrue(receipt["waiver"]["accepted_on_named_checks"])
        self.assertEqual(receipt["waiver"]["downgraded_blockers"], 1)
        self.assertEqual(receipt["waiver"]["head_sha"], receipt["verify"]["head_sha"])
        with self.machine() as machine:
            self.assertEqual(machine.get_events("sample", "candidate")[-1].source, "accept:planner")

    def test_accept_requires_current_verification_and_explicit_bypass(self):
        code, _, error = self.invoke("accept", "--reason", "named checks pass")
        self.assertEqual(code, 1)
        self.assertIn("No passing Stage 1", error)
        self.verify()
        head = self.change("value = 3\n")
        code, _, error = self.invoke("accept", "--reason", "named checks pass")
        self.assertEqual(code, 1)
        self.assertIn("current HEAD", error)
        code, payload, error = self.invoke("accept", "--reason", "manual checks pass", "--allow-unverified")
        self.assertEqual(code, 0, error)
        self.assertEqual(payload["head_sha"], head)

    def test_accept_short_reason_rejected(self):
        code, _, error = self.invoke("accept", "--reason", "  ok  ", "--allow-unverified")
        self.assertEqual(code, 1)
        self.assertIn("at least 8", error)

    def test_accept_all_supported_states(self):
        for state in ("needs_you", "running", "reviewing", "verifying", "held", "failed"):
            with self.subTest(state=state):
                with self.machine() as machine:
                    task = machine.find_task("candidate")
                    if task.state != "running":
                        machine.transition_task("sample", "candidate", "running", source="test")
                    machine.transition_task("sample", "candidate", state, source="test")
                code, payload, error = self.invoke("accept", "--reason", "manual checks pass", "--allow-unverified")
                self.assertEqual(code, 0, error)
                self.assertEqual(payload["task"]["state"], "ready_to_merge")

    def test_update_warns_and_counts_amendments(self):
        code, payload, error = self.invoke("update", "--add-allow", "extra.py")
        self.assertEqual(code, 0, error)
        self.assertEqual(payload["scope_creep_warning"]["amendment_count"], 1)
        code, output, error = self.invoke("update", "--acceptance", "true", text=True)
        self.assertEqual(code, 0, error)
        self.assertIn("Post-cut scope amendment #2", error)
        code, payload, _ = self.invoke("update", "--tier", "2")
        self.assertNotIn("scope_creep_warning", payload)

    def test_verify_small_diff_hint_and_evidence_bloat_in_both_gates(self):
        self.change("".join(f"value_{i} = {i}\n" for i in range(4)))
        evidence = self.repo / "evidence"
        evidence.mkdir()
        for index in range(30):
            (evidence / f"result{index}.md").write_text("snapshot\n")
        self.commit("snapshots")
        payload = self.verify()
        self.assertEqual(payload["tier_hint"]["changed_lines"], 5)
        self.assertEqual(payload["tier_hint"]["product_files"], 1)
        self.assertEqual(payload["evidence_bloat_warning"]["excluded_files"], 30)
        code, payload, error = self.review()
        self.assertEqual(code, 0, error)
        self.assertEqual(payload["evidence_bloat_warning"]["product_files"], 1)
        self.assertIn("evidence_bloat_warning", json.loads(self.receipt.read_text())["review"])

    def test_verify_high_risk_or_large_diff_has_no_tier_hint(self):
        (self.repo / "auth.py").write_text("enabled = True\n")
        self.commit("auth")
        self.assertNotIn("tier_hint", self.verify())
        (self.repo / "auth.py").unlink()
        self.change("".join(f"value_{i} = {i}\n" for i in range(41)))
        self.assertNotIn("tier_hint", self.verify())

    def test_full_diff_flag_and_dry_run_delta_preview(self):
        self.review(self.response((blocker(),)))
        r1_head = self.git("rev-parse", "HEAD")
        self.change("value = 2\n")
        with patch("ocx.critic.is_executable_available", return_value=True):
            code, preview, error = self.invoke("review", "--dry-run")
        self.assertEqual(code, 0, error)
        self.assertEqual(preview["review_mode"], "delta")
        self.assertEqual(preview["prior_head_sha"], r1_head)
        code, result, error = self.review(None, "--full-diff")
        self.assertEqual(code, 0, error)
        self.assertEqual(result["review_mode"], "full")
        self.assertIsNone(result["prior_head_sha"])
        self.assertIn("-value = 0", self.calls[-1]["diff_text"])

    def test_non_ancestor_prior_head_falls_back_to_full(self):
        self.review(self.response((blocker(),)))
        self.git("reset", "-q", "--hard", self.base)  # the task branch is rewritten off the prior head
        self.change("value = 5\n")
        code, result, error = self.review()
        self.assertEqual(code, 0, error)
        self.assertEqual(result["review_mode"], "full")
        self.assertEqual(self.calls[-1]["prior_blockers"], ())

    def test_zero_cap_requires_current_verification_then_skips(self):
        self.config.write_text(json.dumps({"review": {"max_rounds_by_tier": {"2": 0}}}))
        code, _, error = self.invoke("review")
        self.assertEqual(code, 1)
        self.verify()
        code, payload, error = self.invoke("review")
        # A zero-round cap skips the critic, but Tier 2 still needs an approval or a waiver to be
        # admissible, so the complete gate does not pass and the task never becomes ready_to_merge.
        self.assertEqual(code, 1, error)
        self.assertTrue(payload["skipped"])
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["admission"]["code"], "review_missing")
        self.assertNotEqual(payload["task"]["state"], "ready_to_merge")
        self.assertEqual(self.calls, [])

    def test_zero_cap_force_runs_critic(self):
        self.config.write_text(json.dumps({"review": {"max_rounds_by_tier": {"2": 0}}}))
        code, payload, error = self.review(None, "--force")
        self.assertEqual(code, 0, error)
        self.assertEqual(payload["report"]["round_num"], 1)

    def test_delta_timeout_preserves_round_and_prior_context(self):
        self.review(self.response((blocker(),)))
        r1_head = self.git("rev-parse", "HEAD")
        self.change("value = 2\n")
        code, timed_out, _ = self.review(subprocess.TimeoutExpired("critic", 1))
        self.assertEqual(code, 1)
        self.assertEqual(timed_out["task"]["review_rounds"], 1)
        self.assertEqual(timed_out["review_mode"], "delta")
        self.assertEqual(timed_out["downgraded_count"], 0)
        code, retried, error = self.review()
        self.assertEqual(code, 0, error)
        self.assertEqual(retried["report"]["round_num"], 2)
        self.assertEqual(retried["prior_head_sha"], r1_head)
        self.assertEqual(len(self.calls[-1]["prior_blockers"]), 1)

    def test_valid_override_and_downgrade_notice_in_text_mode(self):
        self.config.write_text(json.dumps({"review": {"max_rounds_by_tier": {"2": 1}}}))
        self.review(self.response((blocker(),)))
        self.change("value = 2\n")
        code, output, error = self.review(
            self.response((blocker("evidence/results.md"),)),
            "--override", "Named checks justify another review", text=True,
        )
        self.assertEqual(code, 0, error)
        self.assertIn("pitloop accept", error)
        self.assertIn("auto-downgraded", output)

    def test_verify_and_review_warnings_in_text_mode(self):
        self.config.write_text(json.dumps({"review": {"evidence_bloat_min_files": 1, "evidence_bloat_ratio": 1}}))
        (self.repo / "evidence").mkdir()
        (self.repo / "evidence/results.md").write_text("snapshot\n")
        self.commit("snapshot")
        code, _, error = self.invoke("verify", text=True)
        self.assertEqual(code, 0, error)
        self.assertIn("consider Tier 1", error)
        self.assertIn("snapshot refresh", error)
        code, _, error = self.review(text=True)
        self.assertEqual(code, 0, error)
        self.assertIn("snapshot refresh", error)

    def test_project_cap_overrides_global_and_max_rounds_cannot_raise_it(self):
        # Name kept for test_integrity; the contract now is: --max-rounds raises a lower cap up to 3.
        self.config.write_text(json.dumps({
            "review": {"max_rounds_by_tier": {"2": 2}},
            "projects": {"sample": {"review": {"max_rounds_by_tier": {"2": 1}}}},
        }))
        self.review(self.response((blocker(),)), "--max-rounds", "2")
        code, _, error = self.invoke("review")
        self.assertEqual(code, 1)
        self.assertIn("cap (1 for tier 2)", error)
        self.change("value = 2\n")
        code, _, error = self.review(None, "--max-rounds", "2")
        self.assertEqual(code, 0, error)
        code, _, error = self.invoke("review", "--max-rounds", "4")
        self.assertEqual(code, 1)
        self.assertIn("hard cap", error)


if __name__ == "__main__":
    unittest.main()
