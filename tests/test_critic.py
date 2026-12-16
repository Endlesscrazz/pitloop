"""Deterministic critic tests; no test invokes a real model CLI."""

from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from ocx.critic import (
    DEFAULT_CRITIC_MODELS, MAX_AUTO_ROUNDS, CriticError, RoundCapError,
    build_critic_command, build_critic_prompt, list_critic_reviews,
    next_state_from_critic, parse_critic_output, run_critic_review,
    save_critic_review, select_critic_family, should_run_critic,
    AUTO_COMPACT_THRESHOLD_CHARS, extract_prior_blockers, filter_excluded_blockers,
    is_non_code_diff_compaction_enabled, latest_non_error_review, next_effective_round,
    extract_cli_review_envelope, resolve_executed_model_id, MeteredCriticReport,
)
from ocx.schema import CriticFinding, CriticReport, ManagedTask, SQLITE_DDL

NOW = "2026-12-01T12:00:00+00:00"
DIFF = "diff --git a/module.py b/module.py\n+return value\n"


def managed_task(**changes):
    return replace(ManagedTask(
        project="repo-alpha", task_id="task-001", repo_root="/work/repo-alpha",
        branch="task-001", base_ref="main", base_sha="base-sha",
        worktree="/work/repo-alpha-worktrees/task-001", goal="Handle missing input.",
        acceptance_cmd="python3 -m unittest", allowed_paths=("module.py",),
        tier=2, executor="claude", model="author-model", state="reviewing",
        herdr_pane_id=None, herdr_agent=None, herdr_state=None, backend=None,
        review_rounds=0, last_review_lane=None, reason=None, created_at=NOW,
        updated_at=NOW, started_at=NOW, completed_at=None,
    ), **changes)


def finding_payload(**changes):
    return {
        "category": "contract", "file_path": "module.py", "line_number": 12,
        "title": "Missing input fails", "detail": "None input raises TypeError.",
        "suggested_fix": "Handle None input and add a regression test.", **changes,
    }


def response_payload(**changes):
    return {
        "verdict": "approve", "summary": "Candidate reviewed.",
        "blockers": [], "notes": [], **changes,
    }


def critic_report(**changes):
    return replace(CriticReport(
        project="repo-alpha", task_id="task-001", round_num=1,
        reviewer="codex", model=DEFAULT_CRITIC_MODELS["codex"],
        base_sha="base-sha", head_sha="head-sha", verdict="approve",
        blockers=(), notes=(), summary="Candidate reviewed.",
        duration_sec=0.25, created_at=NOW,
    ), **changes)



def setUpModule():
    temporary = tempfile.TemporaryDirectory(prefix="ocx-hermetic-")
    unittest.addModuleCleanup(temporary.cleanup)
    root = Path(temporary.name)
    environment = patch.dict(os.environ, {
        "HOME": str(root), "OCX_MODELS_PATH": str(root / "models.toml"),
        "OCX_CONFIG_PATH": str(root / "config.json"),
    })
    environment.start()
    unittest.addModuleCleanup(environment.stop)


AGY_SETTINGS_PAIR = ["--settings", '{"permissions":{"deny":["command(*)"]}}']


class SelectionAndPolicyTests(unittest.TestCase):
    def test_all_author_aliases_choose_opposite_family(self):
        for executor in ("claude", "sonnet", "opus", "haiku"):
            with self.subTest(executor=executor):
                self.assertEqual(select_critic_family(executor), "codex")
        for executor in ("codex", "gpt"):
            with self.subTest(executor=executor):
                self.assertEqual(select_critic_family(executor), "claude")

    def test_unknown_author_is_refused(self):
        for executor in ("", "unknown", "gpt-other"):
            with self.subTest(executor=executor):
                with self.assertRaises(ValueError):
                    select_critic_family(executor)

    def test_tier_one_skips_after_checks_pass(self):
        self.assertEqual(should_run_critic(1), (
            False, "Tier 1 skips AI critic after deterministic checks pass",
        ))

    def test_higher_tiers_and_force_require_critic(self):
        for tier, force in ((2, False), (3, False), (1, True), (2, True)):
            with self.subTest(tier=tier, force=force):
                self.assertEqual(should_run_critic(tier, force=force), (
                    True, "Opposite-family critic required",
                ))

    def test_invalid_tier_is_rejected_even_when_forced(self):
        for tier in (0, 4, -1, True, 2.0, "2"):
            for force in (False, True):
                with self.subTest(tier=tier, force=force):
                    with self.assertRaises(ValueError):
                        should_run_critic(tier, force=force)


class PromptAndCommandTests(unittest.TestCase):
    def test_delta_prompt_limits_review_to_prior_blockers_and_new_delta_defects(self):
        blockers = [{"title": "Missing guard", "file_path": "module.py", "detail": "Fails"}]
        prompt = build_critic_prompt(
            managed_task(), base_sha="base", head_sha="head", diff_text=DIFF,
            round_num=2, review_mode="delta", prior_head_sha="prior-head",
            prior_blockers=blockers, excluded_count=2,
        )
        self.assertIn("Prior head SHA: prior-head", prompt)
        context = prompt.split("Prior blockers: ", 1)[1].splitlines()[0]
        self.assertEqual(json.loads(context)[0]["title"], "Missing guard")
        for phrase in (
            "Verify ONLY (1) whether each prior blocker is resolved",
            "(2) whether the delta diff introduced a new hard-line defect",
            "NEVER invent fresh blockers against untouched code",
            "Excluded generated/evidence paths are out of scope; NEVER read them or file blockers against them.",
        ):
            self.assertIn(phrase, prompt)
        self.assertNotIn("full candidate diff", prompt)

    def test_prior_blockers_json_is_bounded_and_valid(self):
        prompt = build_critic_prompt(
            managed_task(), base_sha="base", head_sha="head", diff_text=DIFF,
            round_num=2, review_mode="delta",
            prior_blockers=[{"title": "Issue", "detail": "α\"" * 200}] * 100,
        )
        context = prompt.split("Prior blockers: ", 1)[1].splitlines()[0]
        self.assertLessEqual(len(context), 8_000)
        self.assertTrue(json.loads(context))

    def test_full_fallback_does_not_claim_delta_scope(self):
        prompt = build_critic_prompt(
            managed_task(), base_sha="base", head_sha="head", diff_text=DIFF, round_num=2,
        )
        self.assertIn("full candidate diff", prompt)
        self.assertNotIn("delta-only", prompt)

    def test_non_blocker_guidance_applies_to_round_one(self):
        prompt = build_critic_prompt(
            managed_task(), base_sha="base", head_sha="head", diff_text=DIFF,
        )
        for phrase in ("evidence/report wording", "test-selection lists", "synthetic/unreachable",
                       "cleanup nits MUST be emitted as notes, never blockers"):
            self.assertIn(phrase, prompt)

    def test_prompt_contains_review_rules_context_and_json_contract(self):
        prompt = build_critic_prompt(
            managed_task(), base_sha="base-sha", head_sha="head-sha",
            diff_text=DIFF, verification_summary="12 deterministic checks passed",
        )
        for required in (
            "read-only", "full candidate diff", "root cause", "runtime defect",
            "security breach", "missing test for changed logic", "broken contract",
            "Notes NEVER block", "single JSON object", '"verdict"', '"summary"',
            '"blockers"', '"notes"', "repo-alpha", "task-001", "base-sha",
            "head-sha", DIFF, "12 deterministic checks passed",
        ):
            with self.subTest(required=required):
                self.assertIn(required, prompt)
        self.assertNotIn("[diff truncated", prompt)

    def test_diff_is_truncated_at_requested_boundary(self):
        diff_text = "α" * 25 + "TAIL-MUST-NOT-APPEAR"
        prompt = build_critic_prompt(
            managed_task(), base_sha="base", head_sha="head",
            diff_text=diff_text, max_diff_chars=25,
        )
        self.assertIn("α" * 25, prompt)
        self.assertNotIn("TAIL-MUST-NOT-APPEAR", prompt)
        self.assertIn("[diff truncated: 20 characters omitted]", prompt)

    def test_default_diff_bound_and_exact_limit(self):
        for diff_size in (400_000, 400_001):
            with self.subTest(diff_size=diff_size):
                prompt = build_critic_prompt(
                    managed_task(), base_sha="base", head_sha="head",
                    diff_text="+" * diff_size,
                )
                self.assertEqual("[diff truncated" in prompt, diff_size > 400_000)
                self.assertLess(len(prompt), 403_000)

    def test_zero_diff_budget_and_invalid_budget(self):
        prompt = build_critic_prompt(
            managed_task(), base_sha="base", head_sha="head",
            diff_text="PRIVATE-DIFF", max_diff_chars=0,
        )
        self.assertNotIn("PRIVATE-DIFF", prompt)
        self.assertIn("[diff truncated", prompt)
        for max_diff_chars in (-1, True, 1.5):
            with self.subTest(max_diff_chars=max_diff_chars):
                with self.assertRaises(ValueError):
                    build_critic_prompt(
                        managed_task(), base_sha="base", head_sha="head",
                        diff_text=DIFF, max_diff_chars=max_diff_chars,
                    )

    def test_codex_command_is_read_only_and_prompt_is_one_literal_argument(self):
        prompt = "Review spaces ' quotes ; $(fixture)\nnext line"
        self.assertEqual(build_critic_command(
            "codex", "critic-model", Path("/work/repo-alpha"), prompt,
        ), [
            "codex", "exec", "--cd", "/work/repo-alpha", "-s", "read-only",
            "--model", "critic-model", "-c", 'model_reasoning_effort="high"', "--", prompt,
        ])

    def test_claude_command_is_noninteractive_and_read_only(self):
        self.assertEqual(build_critic_command(
            "claude", "critic-model", Path("/work/repo-alpha"), "Review diff",
        ), [
            "claude", "-p", "--model", "critic-model", "--effort", "high", "--permission-mode",
            "plan", "--output-format", "json", "Review diff",
        ])

    def test_agy_stdin_command_has_no_print_flag_or_prompt(self):
        argv = build_critic_command(
            "agy", "critic-model", Path("/work/repo-alpha"), "Review diff", use_stdin=True,
        )
        self.assertEqual(argv, [
            "agy", "--output-format", "json", "--mode", "plan",
            "--model", "critic-model", "--effort", "high",
            "--settings", '{"permissions":{"deny":["command(*)"]}}',
        ])
        self.assertNotIn("-p", argv)

    def test_agy_argument_command_binds_prompt_with_prompt_flag(self):
        argv = build_critic_command(
            "agy", "critic-model", Path("/work/repo-alpha"), "Review diff", use_stdin=False,
        )
        self.assertEqual(argv, [
            "agy", "--output-format", "json", "--mode", "plan",
            "--model", "critic-model", "--effort", "high",
            "--settings", '{"permissions":{"deny":["command(*)"]}}', "--prompt=Review diff",
        ])
        self.assertNotIn("-p", argv)

    def test_agy_prompt_starting_with_dashes_is_not_parsed_as_flag(self):
        prompt = "--output-format text"
        argv = build_critic_command(
            "agy", "critic-model", Path("/work/repo-alpha"), prompt, use_stdin=False,
        )
        self.assertEqual(argv[-1], f"--prompt={prompt}")
        self.assertIn(AGY_SETTINGS_PAIR, [argv[i:i+2] for i in range(len(argv) - 1)])
        self.assertNotIn(prompt, argv)
        self.assertNotIn("-p", argv)

    def test_agy_command_omits_model_when_none_or_auto(self):
        for model in (None, "auto", "AUTO", "  "):
            for use_stdin in (True, False):
                with self.subTest(model=model, use_stdin=use_stdin):
                    argv = build_critic_command(
                        "agy", model, Path("/work/repo-alpha"), "Review diff", use_stdin=use_stdin,
                    )
                    self.assertNotIn("--model", argv)
                    self.assertNotIn("-p", argv)
                    self.assertEqual(argv[:5], ["agy", "--output-format", "json", "--mode", "plan"])
                    self.assertEqual(argv[5:7], ["--effort", "high"])
                    self.assertIn(AGY_SETTINGS_PAIR, [argv[i:i+2] for i in range(len(argv) - 1)])

    def test_unknown_reviewer_is_refused(self):
        with self.assertRaises(ValueError):
            build_critic_command("unknown", "model", Path("/work/repo-alpha"), "")


class ParserTests(unittest.TestCase):
    def test_clean_json_approval(self):
        self.assertEqual(parse_critic_output(json.dumps(response_payload())), (
            "approve", "Candidate reviewed.", (), (),
        ))

    def test_plain_verdicts_are_not_cli_envelopes(self):
        raw = json.dumps(response_payload(model="extra-verdict-field"))
        for harness in ("claude", "codex", "agy", "gemini"):
            with self.subTest(harness=harness):
                self.assertEqual(extract_cli_review_envelope(harness, raw), (raw, None))

    def test_gemini_and_agy_envelopes_preserve_inner_response(self):
        for harness in ("agy", "gemini"):
            for field in ("model", "modelVersion"):
                for inner in (response_payload(), json.dumps(response_payload())):
                    with self.subTest(harness=harness, field=field, inner=inner):
                        raw = "Warning: CLI configuration\n" + json.dumps({
                            field: "gemini-next", "response": inner,
                        }, indent=2)
                        response, model = extract_cli_review_envelope(harness, raw)
                        self.assertEqual(model, "gemini-next")
                        self.assertEqual(parse_critic_output(response)[0], "approve")

    def test_claude_envelope_model_fallbacks(self):
        for envelope, expected in (
            ({"modelUsage": {"usage-key": {"canonicalModel": " canonical-id "}}}, "canonical-id"),
            ({"modelUsage": {"usage-key": {"canonicalModel": " "}}}, "usage-key"),
            ({"modelUsage": {"usage-key": None}}, "usage-key"),
            ({"modelUsage": {}, "model": "reported-model"}, "reported-model"),
            ({"modelUsage": None, "model": "reported-model"}, "reported-model"),
            ({}, None),
        ):
            with self.subTest(envelope=envelope):
                raw = json.dumps({"result": json.dumps(response_payload()), **envelope})
                response, observed = extract_cli_review_envelope("claude", raw)
                self.assertEqual(observed, expected)
                self.assertEqual(parse_critic_output(response)[0], "approve")
    def test_runtime_evidence_wins_over_aliases_and_explicit_requests(self):
        for requested in ("auto", "sonnet", "opus", "haiku", "requested-id", None):
            with self.subTest(requested=requested):
                self.assertEqual(resolve_executed_model_id(
                    "claude", requested, observed_model=" claude-sonnet-5-5 ",
                    cli_output="model: other-id",
                ), "claude-sonnet-5-5")
                self.assertEqual(resolve_executed_model_id(
                    "codex", requested, cli_output="model: gpt-6.1-sol",
                ), "gpt-6.1-sol")

    def test_non_codex_ignores_model_lines_in_review_output(self):
        for harness in ("claude", "agy", "gemini", "custom"):
            with self.subTest(harness=harness):
                self.assertEqual(resolve_executed_model_id(
                    harness, "requested-id", cli_output="model: foo\n",
                ), "requested-id")

    def test_empty_and_auto_runtime_models_fall_back_to_request(self):
        for observed in (None, "", " ", " AUTO "):
            with self.subTest(observed=observed):
                self.assertEqual(resolve_executed_model_id(
                    "claude", " sonnet ", observed_model=observed,
                    cli_output="model: auto",
                ), "sonnet")

    def test_concrete_header_after_auto_header_is_used(self):
        self.assertEqual(resolve_executed_model_id(
            "codex", "requested-id", cli_output="model: auto\nmodel: actual-id\n",
        ), "actual-id")
    def test_fenced_and_prose_wrapped_json(self):
        raw_json = json.dumps(response_payload())
        fence = chr(96) * 3
        for wrapped in (
            f"{fence}json\n{raw_json}\n{fence}",
            f"I reviewed the diff.\n{raw_json}\nReview complete.",
            f"Result follows:\n{fence}json\n{raw_json}\n{fence}\nDone.",
        ):
            with self.subTest(wrapped=wrapped):
                self.assertEqual(parse_critic_output(wrapped)[0], "approve")

    def test_quoted_braces_backslashes_and_quotes_do_not_break_extraction(self):
        summary = 'Literal } and { with "quoted" text and \\ path.'
        raw_json = json.dumps(response_payload(
            summary=summary, notes=[finding_payload(detail='Text contains "}" and [ ].')],
        ))
        verdict, actual_summary, blockers, notes = parse_critic_output(
            f"Review:\n{raw_json}\nDone."
        )
        self.assertEqual(verdict, "approve")
        self.assertEqual(actual_summary, summary)
        self.assertEqual(blockers, ())
        self.assertEqual(notes[0].detail, 'Text contains "}" and [ ].')

    def test_notes_only_force_approval_even_with_changes_requested(self):
        verdict, _, blockers, notes = parse_critic_output(json.dumps(response_payload(
            verdict="changes_requested", notes=[finding_payload()] * 10,
        )))
        self.assertEqual(verdict, "approve")
        self.assertEqual(blockers, ())
        self.assertEqual(len(notes), 10)
        self.assertTrue(all(finding.severity == "note" for finding in notes))

    def test_nonempty_blockers_force_changes_even_with_approve(self):
        verdict, _, blockers, notes = parse_critic_output(json.dumps(response_payload(
            verdict="approve", blockers=[finding_payload()], notes=[finding_payload()],
        )))
        self.assertEqual(verdict, "changes_requested")
        self.assertEqual(blockers, (CriticFinding(
            severity="blocker", **finding_payload(),
        ),))
        self.assertEqual(notes[0].severity, "note")

    def test_optional_finding_locations_and_fix_can_be_null_or_absent(self):
        for finding in (
            finding_payload(file_path=None, line_number=None, suggested_fix=None),
            {"category": "contract", "title": "A defect", "detail": "A concrete failure"},
        ):
            with self.subTest(finding=finding):
                blockers = parse_critic_output(json.dumps(response_payload(
                    blockers=[finding],
                )))[2]
                self.assertIsNone(blockers[0].file_path)
                self.assertIsNone(blockers[0].line_number)
                self.assertIsNone(blockers[0].suggested_fix)

    def test_malformed_missing_ambiguous_and_nonobject_output_are_rejected(self):
        valid = json.dumps(response_payload())
        for raw_stdout in (
            "", "not JSON", "{broken}", valid[:-1], "[]", f"[{valid}]",
            valid + "\n" + valid, '{"summary": "ok", "blockers": [}',
        ):
            with self.subTest(raw_stdout=raw_stdout):
                with self.assertRaises(CriticError):
                    parse_critic_output(raw_stdout)

    def test_missing_or_invalid_required_fields_are_rejected(self):
        for field in ("verdict", "summary", "blockers", "notes"):
            payload = response_payload()
            del payload[field]
            with self.subTest(missing=field):
                with self.assertRaises(CriticError):
                    parse_critic_output(json.dumps(payload))
        for changes in (
            {"summary": None}, {"summary": " "}, {"summary": 1}, {"verdict": "error"},
            {"blockers": None}, {"blockers": {}}, {"notes": "optional"},
            {"notes": None}, {"notes": [None]},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(CriticError):
                    parse_critic_output(json.dumps(response_payload(**changes)))

    def test_invalid_finding_fields_are_rejected_on_both_sides(self):
        invalid_findings = [
            "bad finding", {}, finding_payload(category=""), finding_payload(title=4),
            finding_payload(detail=None), finding_payload(file_path=[]),
            finding_payload(suggested_fix=1),
        ]
        invalid_findings.extend(
            finding_payload(line_number=line_number)
            for line_number in (True, 0, -2, 1.5, "12")
        )
        for array_name in ("blockers", "notes"):
            for finding in invalid_findings:
                with self.subTest(array_name=array_name, finding=finding):
                    with self.assertRaises(CriticError):
                        parse_critic_output(json.dumps(response_payload(
                            **{array_name: [finding]},
                        )))

    def test_duplicate_keys_are_rejected(self):
        raw_stdout = (
            '{"verdict":"approve","summary":"reviewed","blockers":'
            + json.dumps([finding_payload()]) + ',"blockers":[],"notes":[]}'
        )
        with self.assertRaisesRegex(CriticError, "Duplicate JSON key"):
            parse_critic_output(raw_stdout)


class ReviewRunnerTests(unittest.TestCase):
    def setUp(self):
        model_path_patch = patch("ocx.profile_models.default_models_path", return_value=None)
        model_path_patch.start()
        self.addCleanup(model_path_patch.stop)
        self.runner = Mock(return_value=subprocess.CompletedProcess(
            args=["fixture-critic"], returncode=0,
            stdout=json.dumps(response_payload()), stderr="",
        ))

    def test_all_excluded_blockers_become_notes_and_approve(self):
        self.runner.return_value.stdout = json.dumps(response_payload(
            verdict="changes_requested", blockers=[finding_payload(file_path="./evidence/run.json")],
            notes=[finding_payload(title="Existing note")],
        ))
        report = self.run_review(excluded_paths=("evidence/run.json",))
        self.assertEqual(report.verdict, "approve")
        self.assertEqual(report.blockers, ())
        self.assertEqual(len(report.notes), 2)
        self.assertEqual(report.notes[1].severity, "note")
        self.assertTrue(report.notes[1].detail.startswith("[auto-downgraded: excluded path] "))

    def test_glob_filter_preserves_real_blocker(self):
        self.runner.return_value.stdout = json.dumps(response_payload(blockers=[
            finding_payload(file_path="evidence/run.json"), finding_payload(),
        ]))
        report = self.run_review(exclude_globs=("evidence/**",))
        self.assertEqual(report.verdict, "changes_requested")
        self.assertEqual([b.file_path for b in report.blockers], ["module.py"])
        self.assertEqual(len(report.notes), 1)

    def test_runner_forwards_delta_context_and_excluded_count(self):
        self.run_review(round_num=2, review_mode="delta", prior_head_sha="prior-head",
                        prior_blockers=[{"title": "Prior issue"}], excluded_paths=("run.snap",))
        prompt = self.runner.call_args.args[0][-1]
        self.assertIn("Prior head SHA: prior-head", prompt)
        self.assertIn('"title":"Prior issue"', prompt)
        self.assertIn("NEVER read them or file blockers", prompt)

    def test_default_compaction_starts_above_auto_threshold(self):
        prefix = "diff --git a/uv.lock b/uv.lock\n"
        for size in (AUTO_COMPACT_THRESHOLD_CHARS, AUTO_COMPACT_THRESHOLD_CHARS + 1):
            with self.subTest(size=size), patch.dict(os.environ, {}, clear=True):
                report = self.run_review(diff_text=prefix + "+" * (size - len(prefix)))
                self.assertEqual(report.verdict, "approve")
                self.assertEqual(bool(report.notes), size > AUTO_COMPACT_THRESHOLD_CHARS)
                prompt = self.runner.call_args.args[0][-1]
                self.assertEqual("[compacted non-code diff:" in prompt, size > AUTO_COMPACT_THRESHOLD_CHARS)

    def test_explicit_opt_out_keeps_diff_and_enforces_size_limit(self):
        diff = "diff --git a/uv.lock b/uv.lock\n" + "+" * 130_000
        with patch.dict(os.environ, {"PITLOOP_COMPACT_NON_CODE_DIFF": "0"}):
            report = self.run_review(diff_text=diff)
            self.assertEqual(report.verdict, "approve")
            self.assertIn(diff, self.runner.call_args.args[0][-1])
            self.runner.reset_mock()
            report = self.run_review(diff_text=diff, max_diff_chars=100)
        self.assertEqual(report.verdict, "error")
        self.runner.assert_not_called()

    def test_default_compaction_preserves_code_and_smaller_size_limit(self):
        with patch.dict(os.environ, {}, clear=True):
            report = self.run_review(diff_text=DIFF + "+" * 400_000)
            self.assertEqual(report.verdict, "error")
            self.runner.assert_not_called()
            diff = "diff --git a/uv.lock b/uv.lock\n" + "+" * 1000
            report = self.run_review(diff_text=diff, max_diff_chars=300)
            self.assertEqual(report.verdict, "approve")
            self.assertEqual(report.notes[0].category, "diff_compaction")

    def run_review(self, **changes):
        arguments = {
            "base_sha": "base-sha", "head_sha": "head-sha", "diff_text": DIFF,
            "round_num": 1, "runner": self.runner, "now_iso": NOW,
        }
        arguments.update(changes)
        task = arguments.pop("task", managed_task())
        return run_critic_review(task, **arguments)

    def test_rounds_one_and_two_run_with_complete_report(self):
        self.assertEqual(MAX_AUTO_ROUNDS, 2)
        for round_num in (1, 2):
            with self.subTest(round_num=round_num):
                report = self.run_review(round_num=round_num)
                self.assertEqual(report.verdict, "approve")
                self.assertEqual(report.round_num, round_num)
                self.assertEqual(report.project, "repo-alpha")
                self.assertEqual(report.task_id, "task-001")
                self.assertEqual((report.base_sha, report.head_sha), ("base-sha", "head-sha"))
                self.assertEqual(report.reviewer, "codex")
                self.assertEqual(report.model, "gpt-6.1-sol")
                self.assertEqual(report.created_at, NOW)
                self.assertGreaterEqual(report.duration_sec, 0)
                self.assertIsNone(report.override_reason)
        self.assertEqual(self.runner.call_count, 2)

    def test_opposite_family_and_default_model_for_both_authors(self):
        for executor, reviewer in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(executor=executor):
                report = self.run_review(task=managed_task(executor=executor))
                self.assertEqual(report.reviewer, reviewer)
                self.assertEqual(report.model, DEFAULT_CRITIC_MODELS[reviewer])
                self.assertEqual(self.runner.call_args.args[0][0], reviewer)

    def test_explicit_same_family_and_model_overrides_are_allowed(self):
        report = self.run_review(reviewer="claude", model="custom-critic")
        self.assertEqual(report.reviewer, "claude")
        self.assertEqual(report.model, "custom-critic")

    def test_claude_runtime_model_overrides_alias_and_parses_findings(self):
        self.runner.return_value.stdout = "Warning: configuration [notice]\n" + json.dumps({
            "type": "result",
            "result": json.dumps(response_payload(
                verdict="changes_requested", blockers=[finding_payload()],
                notes=[finding_payload(title="Optional follow-up")],
            )),
            "modelUsage": {"usage-key": {"canonicalModel": "claude-sonnet-5-5"}},
        }, indent=2)
        report = self.run_review(reviewer="claude", model="sonnet")
        self.assertEqual(report.model, "claude-sonnet-5-5")
        self.assertEqual(report.verdict, "changes_requested")
        self.assertEqual(report.blockers[0].title, "Missing input fails")
        self.assertEqual(report.notes[0].title, "Optional follow-up")

    def test_claude_auto_records_model_usage_key(self):
        self.runner.return_value.stdout = json.dumps({
            "result": json.dumps(response_payload()),
            "modelUsage": {"claude-opus-5-5": {}},
        })
        report = self.run_review(reviewer="claude", model="auto")
        self.assertEqual(report.model, "claude-opus-5-5")
        self.assertEqual(report.verdict, "approve")

    def test_observed_model_is_retained_for_error_reports(self):
        for returncode, response in ((1, json.dumps(response_payload())), (0, "invalid review")):
            with self.subTest(returncode=returncode):
                self.runner.return_value = subprocess.CompletedProcess([], returncode, json.dumps({
                    "result": response, "modelUsage": {"claude-opus-5-5": {}},
                }), "CLI failed" if returncode else "")
                report = self.run_review(reviewer="claude", model="opus")
                self.assertEqual(report.model, "claude-opus-5-5")
                self.assertEqual(report.verdict, "error")

    def test_multiple_envelopes_cannot_approve_a_review(self):
        envelope = json.dumps({"result": json.dumps(response_payload()), "model": "actual-id"})
        self.runner.return_value.stdout = envelope + "\n" + envelope
        report = self.run_review(reviewer="claude", model="sonnet")
        self.assertEqual(report.verdict, "error")

    def test_fallback_records_model_from_final_attempt(self):
        self.runner.side_effect = [
            subprocess.CompletedProcess([], 1, "", "unknown model"),
            subprocess.CompletedProcess([], 0, json.dumps({
                "result": json.dumps(response_payload()),
                "modelUsage": {"claude-opus-5-5": {}},
            }), ""),
        ]
        report = self.run_review(reviewer="claude", model="sonnet")
        self.assertEqual(report.model, "claude-opus-5-5")
        self.assertEqual(report.verdict, "approve")
        self.assertEqual(report.notes[0].category, "model_fallback")

    def test_empty_diff_is_rejected_before_runner(self):
        for diff_text in ("", " \t\n"):
            with self.subTest(diff_text=diff_text):
                with self.assertRaisesRegex(CriticError, "^Empty diff: nothing to review$"):
                    self.run_review(diff_text=diff_text)
        self.runner.assert_not_called()

    def test_round_three_without_human_reason_is_refused(self):
        for override_reason in (None, "", " \t\n"):
            with self.subTest(override_reason=override_reason):
                with self.assertRaisesRegex(RoundCapError, '--override "<reason>"'):
                    self.run_review(round_num=3, override_reason=override_reason)
        self.runner.assert_not_called()

    def test_round_three_with_human_reason_is_recorded(self):
        report = self.run_review(round_num=3, override_reason="Human approved one more review")
        self.assertEqual(report.verdict, "approve")
        self.assertEqual(report.override_reason, "Human approved one more review")
        self.assertEqual(report.round_num, 3)

    def test_higher_configured_limit_cannot_bypass_hard_cap(self):
        with self.assertRaises(RoundCapError):
            self.run_review(round_num=3, max_rounds=10)
        self.runner.assert_not_called()

    def test_lower_configured_limit_is_enforced(self):
        with self.assertRaises(RoundCapError):
            self.run_review(round_num=2, max_rounds=1)
        self.runner.assert_not_called()

    def test_invalid_round_values_are_rejected(self):
        for changes in (
            {"round_num": 0}, {"round_num": True}, {"round_num": 1.5},
            {"max_rounds": 0}, {"max_rounds": True},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    self.run_review(**changes)
        self.runner.assert_not_called()

    def test_runner_receives_worktree_capture_timeout_and_scrubbed_codex_env(self):
        with patch.dict(os.environ, {
            "PATH": "/fixture/bin", "OPENAI_API_KEY": "fixture-key",
            "OCX_PROJECT": "stale", "UNLISTED": "discard",
        }, clear=True):
            self.run_review(timeout_sec=4.5, verification_summary="Checks passed")
        keywords = self.runner.call_args.kwargs
        self.assertEqual(keywords, {
            "cwd": Path("/work/repo-alpha-worktrees/task-001"),
            "capture_output": True, "text": True, "timeout": 4.5,
            "env": {
                "PATH": "/fixture/bin", "OCX_ROLE": "critic",
                "OCX_PROJECT": "repo-alpha", "OCX_TASK_ID": "task-001", "OCX_TIER": "2",
                "OCX_ATTEMPT_ID": "1",
                "AZURE_LOGGING_ENABLE_LOG_FILE": "false", "AZURE_CORE_COLLECT_TELEMETRY": "false",
            },
        })
        self.assertIn("Checks passed", self.runner.call_args.args[0][-1])

    def test_repo_root_is_used_when_worktree_is_absent(self):
        self.run_review(task=managed_task(worktree=None, executor="codex"))
        self.assertEqual(self.runner.call_args.kwargs["cwd"], Path("/work/repo-alpha"))
        self.assertIsNone(self.runner.call_args.kwargs["env"])

    def test_clock_is_injectable_and_real_timestamp_has_timezone(self):
        with patch("ocx.critic.time.perf_counter", side_effect=[10.0, 11.25]):
            report = self.run_review(now_iso=None)
        self.assertEqual(report.duration_sec, 1.25)
        self.assertTrue(report.created_at.endswith("+00:00"))

    def test_nonzero_exit_is_error_even_with_approving_stdout(self):
        self.runner.return_value = subprocess.CompletedProcess(
            args=["fixture-critic"], returncode=9,
            stdout=json.dumps(response_payload()), stderr="fixture failure",
        )
        report = self.run_review()
        self.assertEqual(report.verdict, "error")
        self.assertIn("code 9", report.summary)
        self.assertIn("fixture failure", report.summary)
        self.assertEqual((report.blockers, report.notes), ((), ()))

    def test_timeout_missing_binary_and_os_failure_are_errors(self):
        for error in (
            subprocess.TimeoutExpired(cmd="fixture-critic", timeout=0.1),
            FileNotFoundError("fixture executable unavailable"),
            PermissionError("fixture executable denied"),
        ):
            with self.subTest(error=error):
                self.runner.side_effect = error
                report = self.run_review(override_reason="Human context")
                self.assertEqual(report.verdict, "error")
                self.assertIn(type(error).__name__, report.summary)
                self.assertEqual((report.blockers, report.notes), ((), ()))
                self.assertEqual(report.override_reason, "Human context")

    def test_invalid_stdout_returns_error(self):
        self.runner.return_value.stdout = "{not JSON}"
        report = self.run_review()
        self.assertEqual(report.verdict, "error")
        self.assertIn("JSON", report.summary)
        self.assertEqual((report.blockers, report.notes), ((), ()))

    def test_runner_preserves_both_parser_invariants(self):
        for payload, expected in (
            (response_payload(blockers=[finding_payload()]), "changes_requested"),
            (response_payload(verdict="changes_requested", notes=[finding_payload()]), "approve"),
        ):
            with self.subTest(expected=expected):
                self.runner.return_value.stdout = json.dumps(payload)
                self.assertEqual(self.run_review().verdict, expected)


class CriticCostMeteringTests(unittest.TestCase):
    """run_critic_review carries the critic's own cost; it never guesses a structured critic's spend."""

    def setUp(self):
        model_path_patch = patch("ocx.profile_models.default_models_path", return_value=None)
        model_path_patch.start()
        self.addCleanup(model_path_patch.stop)
        self.runner = Mock(return_value=subprocess.CompletedProcess(
            args=["fixture-critic"], returncode=0, stdout=json.dumps(response_payload()), stderr="",
        ))

    def run_review(self, **changes):
        arguments = {
            "base_sha": "base-sha", "head_sha": "head-sha", "diff_text": DIFF,
            "round_num": 1, "runner": self.runner, "now_iso": NOW,
        }
        arguments.update(changes)
        task = arguments.pop("task", managed_task(executor="codex"))
        return run_critic_review(task, **arguments)

    def claude_envelope(self, **fields):
        return json.dumps({"type": "result", "result": json.dumps(response_payload()),
                           "modelUsage": {"claude-sonnet-5-5": {}}, **fields})

    def test_claude_reported_cost_is_carried_on_the_report(self):
        self.runner.return_value.stdout = self.claude_envelope(total_cost_usd=0.42)
        report = self.run_review()
        self.assertIsInstance(report, MeteredCriticReport)
        self.assertIsInstance(report, CriticReport)
        self.assertEqual((report.cost_usd, report.cost_status), (0.42, "reported"))
        self.assertNotIn("cost_usd", report.to_dict(), "metering never changes stored reviews")

    def test_claude_usage_tokens_are_estimated(self):
        self.runner.return_value.stdout = self.claude_envelope(usage={"input_tokens": 1000000, "output_tokens": 0})
        report = self.run_review()
        self.assertEqual(report.cost_status, "estimated")
        self.assertAlmostEqual(report.cost_usd, 3.0)

    def test_claude_without_cost_or_usage_is_unknown(self):
        for fields in ({}, {"total_cost_usd": None}, {"usage": {}}):
            with self.subTest(fields=fields):
                self.runner.return_value.stdout = self.claude_envelope(**fields)
                report = self.run_review()
                self.assertEqual(report.verdict, "approve")
                self.assertEqual((report.cost_usd, report.cost_status), (None, "unknown"))

    def test_invalid_reported_cost_passes_through_for_the_loop_to_reject(self):
        self.runner.return_value.stdout = self.claude_envelope(total_cost_usd=-1.5)
        report = self.run_review()
        self.assertEqual((report.cost_usd, report.cost_status), (-1.5, "reported"))

    def test_codex_plain_text_critic_cost_is_unknown_not_guessed(self):
        report = self.run_review(task=managed_task(executor="claude"))
        self.assertEqual(report.reviewer, "codex")
        self.assertEqual(report.verdict, "approve")
        self.assertEqual((report.cost_usd, report.cost_status), (None, "unknown"))

    def test_unmetered_codex_critic_blocks_merge_under_a_spend_cap(self):
        from ocx.loop_engine import GoalEnvelope, LoopTaskSpec, run_unattended_loop

        envelope = GoalEnvelope(
            goal_id="codex-cost", title="t", project="p", repo_root="/tmp/p", wave_branch="wave/codex-cost",
            base_sha="abc1234", spend_cap_usd=0.5, wall_clock_sec=3600.0, max_fix_rounds=2,
            max_consecutive_failures=3, hook_set_hash="h",
            tasks=(LoopTaskSpec(task_id="task-001", goal="g", allowed_paths=("module.py",), acceptance_cmd="true"),),
        )
        merges = []

        def critic_fn(spec, round_num):
            report = self.run_review(task=managed_task(executor="claude"))
            return {"verdict": report.verdict, "cost_usd": report.cost_usd, "cost_status": report.cost_status}

        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript(SQLITE_DDL)
        result = run_unattended_loop(
            conn, envelope,
            worker_fn=lambda spec, r, fb: {"exit_code": 0, "tree_hash": "t", "cost_usd": 0.0},
            verify_fn=lambda spec: {"passed": True}, critic_fn=critic_fn,
            merge_fn=lambda spec, branch: merges.append(spec.task_id) or (True, "merged"),
        )
        self.assertEqual(result["status"], "stopped_unknown_cost")
        self.assertEqual(merges, [])
        self.assertEqual(self.runner.call_count, 1)

    def test_reviews_that_never_ran_a_model_cost_zero(self):
        refused = self.run_review(task=managed_task(executor="claude"), reviewer="claude", enforce_opposite_vendor=True)
        self.assertEqual(refused.verdict, "error")
        self.assertEqual((refused.cost_usd, refused.cost_status), (0.0, "zero_fixture"))
        too_large = self.run_review(max_diff_chars=10)
        self.assertEqual((too_large.cost_usd, too_large.cost_status), (0.0, "zero_fixture"))
        self.runner.side_effect = FileNotFoundError("claude")
        missing = self.run_review()
        self.assertEqual((missing.cost_usd, missing.cost_status), (0.0, "zero_fixture"))

    def _fallback_runs(self, first_stdout, *, second_stdout=None, **kwargs):
        second = second_stdout if second_stdout is not None else self.claude_envelope(total_cost_usd=0.2)
        self.runner.side_effect = [
            subprocess.CompletedProcess([], 1, first_stdout, "unknown model"),
            subprocess.CompletedProcess([], 0, second, ""),
        ]
        return self.run_review(reviewer="claude", model="sonnet", **kwargs)

    def test_first_attempt_is_guarded_before_any_model_fallback(self):
        from ocx.loop_engine import attempt_cost_refusal

        def guard(cost, status):
            return attempt_cost_refusal(cost, status, spend_cap_usd=0.5)

        cases = {
            "unknown": ("", (None, "unknown")),
            "negative": ('{"total_cost_usd": -1.0}', (-1.0, "reported")),
            "over_cap": ('{"total_cost_usd": 2.0}', (2.0, "reported")),
        }
        for name, (first, expected) in cases.items():
            with self.subTest(case=name):
                self.runner.reset_mock()
                report = self._fallback_runs(first, fallback_cost_guard=guard)
                self.assertEqual(self.runner.call_count, 1, "attempt 2 must never launch")
                self.assertEqual(report.verdict, "error")
                self.assertIn("fallback not launched", report.summary)
                self.assertEqual((report.cost_usd, report.cost_status), expected)
        self.runner.reset_mock()
        report = self._fallback_runs('{"total_cost_usd": NaN}', fallback_cost_guard=guard)
        self.assertEqual(self.runner.call_count, 1)
        self.assertNotEqual(report.cost_usd, report.cost_usd)  # NaN is carried for the loop to reject

    def test_disabled_fallback_never_launches_a_second_process(self):
        report = self._fallback_runs('{"total_cost_usd": 0.1}', allow_model_fallback=False)
        self.assertEqual(self.runner.call_count, 1)
        self.assertEqual(report.verdict, "error")
        self.assertEqual((report.cost_usd, report.cost_status), (0.1, "reported"))

    def test_allowed_fallback_sums_every_attempt(self):
        report = self._fallback_runs('{"total_cost_usd": 0.1}')
        self.assertEqual(self.runner.call_count, 2)
        self.assertEqual(report.verdict, "approve")
        self.assertEqual(report.cost_status, "reported")
        self.assertAlmostEqual(report.cost_usd, 0.3)

    def test_unknown_first_attempt_keeps_the_review_cost_unknown(self):
        report = self._fallback_runs("")
        self.assertEqual(self.runner.call_count, 2)
        self.assertEqual((report.cost_usd, report.cost_status), (None, "unknown"))

    def test_timed_out_review_cost_is_unknown(self):
        self.runner.side_effect = subprocess.TimeoutExpired(["claude"], 1)
        report = self.run_review()
        self.assertEqual(report.verdict, "error")
        self.assertEqual((report.cost_usd, report.cost_status), (None, "unknown"))


class ReviewContextTests(unittest.TestCase):
    def test_errors_do_not_spend_rounds_or_replace_prior_review(self):
        prior = {"verdict": "changes_requested", "round_num": 1, "head_sha": "prior"}
        rows = [prior, {"verdict": "error", "round_num": 2}]
        self.assertEqual(latest_non_error_review(rows), prior)
        self.assertIsNot(latest_non_error_review(rows), prior)
        self.assertEqual(next_effective_round(rows, fallback_rounds=99), 2)
        self.assertEqual(next_effective_round([*rows, {"verdict": "approve", "round_num": 2}]), 3)

    def test_empty_and_all_error_history(self):
        self.assertIsNone(latest_non_error_review([]))
        self.assertIsNone(latest_non_error_review([{"verdict": "error"}]))
        self.assertEqual(next_effective_round([], fallback_rounds=2), 3)
        self.assertEqual(next_effective_round([], fallback_rounds=-2), 1)
        self.assertEqual(next_effective_round([{"verdict": "error", "round_num": 3}], fallback_rounds=3), 1)

    def test_round_uses_maximum_completed_number(self):
        self.assertEqual(next_effective_round([
            {"verdict": "approve", "round_num": "2"},
            {"verdict": "changes_requested", "round_num": 1},
            {"verdict": "error", "round_num": 8},
        ]), 3)
        self.assertEqual(next_effective_round([{"verdict": "approve"}]), 1)

    def test_extract_blockers_from_persisted_json_or_list(self):
        finding = {"severity": "blocker", **finding_payload()}
        findings = [finding, {**finding, "severity": "note"}, None]
        expected = {key: finding[key] for key in ("title", "file_path", "line_number", "detail", "category")}
        for value in (findings, json.dumps(findings)):
            with self.subTest(value=value):
                self.assertEqual(extract_prior_blockers({"findings_json": value}), (expected,))

    def test_malformed_findings_fail_open(self):
        self.assertEqual(extract_prior_blockers(None), ())
        for value in ("{bad json", "null", "{}", 2, None, {}):
            with self.subTest(value=value):
                self.assertEqual(extract_prior_blockers({"findings_json": value}), ())

    def test_excluded_path_normalization_and_globs(self):
        paths = (".\\evidence\\run.json", "src/../evidence/other.json", "/nested/test.snap", "evidence",
                 "src/module.py", None)
        blockers = tuple(CriticFinding(severity="blocker", **finding_payload(file_path=p)) for p in paths)
        kept, notes = filter_excluded_blockers(
            blockers, excluded_paths=("/evidence/run.json",),
            exclude_globs=("./evidence/**", "**/*.snap"),
        )
        self.assertEqual(kept, blockers[4:])
        self.assertEqual(len(notes), 4)
        for original, note in zip(blockers, notes):
            self.assertEqual(note, replace(original, severity="note",
                detail=f"[auto-downgraded: excluded path] {original.detail}"))
        self.assertEqual(blockers[0].severity, "blocker")

    def test_no_exclusions_preserves_findings(self):
        blocker = CriticFinding(severity="blocker", **finding_payload())
        self.assertEqual(filter_excluded_blockers((blocker,)), ((blocker,), ()))

    def test_compaction_environment_defaults_and_explicit_opt_outs(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(is_non_code_diff_compaction_enabled())
        for value in ("0", "false", "NO", " Off ", "FALSE"):
            with self.subTest(value=value), patch.dict(os.environ, {"PITLOOP_COMPACT_NON_CODE_DIFF": value}):
                self.assertFalse(is_non_code_diff_compaction_enabled())
        for value in ("", "1", "true", "yes", "on", "other"):
            with self.subTest(value=value), patch.dict(os.environ, {"PITLOOP_COMPACT_NON_CODE_DIFF": value}):
                self.assertTrue(is_non_code_diff_compaction_enabled())


class StateDecisionTests(unittest.TestCase):
    def test_approval_with_notes_is_ready_to_merge(self):
        note = CriticFinding(severity="note", **finding_payload())
        self.assertEqual(next_state_from_critic(critic_report(notes=(note,))), (
            "ready_to_merge", "R1 approved by codex (1 notes)",
        ))

    def test_error_needs_human(self):
        self.assertEqual(next_state_from_critic(critic_report(
            verdict="error", summary="Timeout",
        )), ("needs_you", "R1 critic error: Timeout"))

    def test_first_round_blocker_returns_to_running(self):
        blocker = CriticFinding(severity="blocker", **finding_payload())
        self.assertEqual(next_state_from_critic(critic_report(
            verdict="changes_requested", blockers=(blocker,),
        )), ("running", "R1 requested changes (1 blockers)"))

    def test_second_and_later_round_blockers_need_human(self):
        blocker = CriticFinding(severity="blocker", **finding_payload())
        for round_num in (2, 3):
            with self.subTest(round_num=round_num):
                self.assertEqual(next_state_from_critic(critic_report(
                    verdict="changes_requested", blockers=(blocker,), round_num=round_num,
                )), ("needs_you", f"R{round_num} hit round cap (1 blockers)"))

    def test_configured_limits_cannot_bypass_hard_cap(self):
        report = critic_report(verdict="changes_requested", round_num=2)
        self.assertEqual(next_state_from_critic(report, max_rounds=10)[0], "needs_you")
        report = replace(report, round_num=1)
        self.assertEqual(next_state_from_critic(report, max_rounds=1)[0], "needs_you")


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)
        self.connection.executescript(SQLITE_DDL)

    def test_review_roundtrip_preserves_all_fields_and_findings(self):
        blocker = CriticFinding(severity="blocker", **finding_payload())
        note = replace(blocker, severity="note", title="Optional wording")
        report = critic_report(
            round_num=3, verdict="changes_requested", blockers=(blocker,), notes=(note,),
            override_reason="Human approved a final check",
        )
        review_id = save_critic_review(self.connection, report)
        self.assertIsInstance(review_id, int)
        rows = list_critic_reviews(self.connection, "repo-alpha", "task-001")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["review_id"], review_id)
        for field in (
            "project", "task_id", "round_num", "reviewer", "model", "base_sha",
            "head_sha", "verdict", "summary", "duration_sec", "override_reason", "created_at",
        ):
            with self.subTest(field=field):
                self.assertEqual(row[field], getattr(report, field))
        self.assertEqual((row["blocker_count"], row["note_count"]), (1, 1))
        self.assertEqual(json.loads(row["findings_json"]), [
            blocker.to_dict(), note.to_dict(),
        ])

    def test_rows_are_filtered_and_ordered_by_round_then_id(self):
        later_id = save_critic_review(self.connection, critic_report(round_num=2))
        first_id = save_critic_review(self.connection, critic_report(round_num=1))
        second_id = save_critic_review(self.connection, critic_report(round_num=1))
        save_critic_review(self.connection, critic_report(project="repo-beta"))
        save_critic_review(self.connection, critic_report(task_id="task-002"))
        rows = list_critic_reviews(self.connection, "repo-alpha", "task-001")
        self.assertEqual([row["review_id"] for row in rows], [
            first_id, second_id, later_id,
        ])
        self.assertEqual(list_critic_reviews(self.connection, "missing", "task-001"), [])

    def test_works_with_sqlite_row_factory_without_mutating_it(self):
        self.connection.row_factory = sqlite3.Row
        save_critic_review(self.connection, critic_report())
        row = list_critic_reviews(self.connection, "repo-alpha", "task-001")[0]
        self.assertEqual(row["verdict"], "approve")
        self.assertIs(self.connection.row_factory, sqlite3.Row)

    def test_transaction_control_stays_with_caller(self):
        save_critic_review(self.connection, critic_report())
        self.assertTrue(self.connection.in_transaction)
        self.connection.rollback()
        self.assertEqual(list_critic_reviews(self.connection, "repo-alpha", "task-001"), [])


if __name__ == "__main__":
    unittest.main()


class TruncationSafetyTests(unittest.TestCase):
    def test_oversize_diff_and_truncated_summary_fail_closed(self):
        # 1. Summary admitting truncation is rejected even with 0 blockers
        with self.assertRaises(CriticError):
            parse_critic_output(json.dumps({
                "verdict": "approve",
                "summary": "No blockers found in the supplied diff; the truncated portion could not be reviewed.",
                "blockers": [],
                "notes": [],
            }))
        # 2. Diff exceeding max_diff_chars fails closed with verdict='error' before invoking model
        called = False
        def must_not_run(*args, **kwargs):
            nonlocal called
            called = True
            raise AssertionError("Model must not run on truncated diff")

        report = run_critic_review(
            managed_task(), base_sha="b", head_sha="h",
            diff_text="+" * 500, round_num=1, max_diff_chars=100, runner=must_not_run,
        )
        self.assertFalse(called)
        self.assertEqual(report.verdict, "error")
        self.assertIn("exceeds max_diff_chars", report.summary)


class ReviewTelemetryTests(unittest.TestCase):
    def test_save_metrics_and_findings_in_caller_transaction(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.executescript(SQLITE_DDL)
        report = critic_report(blockers=(CriticFinding("blocker", "contract", "module.py", 12, "Handle input", "None fails"),), review_mode="delta", downgraded_count=2)
        review_id = save_critic_review(connection, report, diff_chars=150, product_files=2, excluded_files=1, excluded_paths=("module.py",))
        row = connection.execute("SELECT diff_chars, product_files, excluded_files, review_mode, downgraded_count FROM critic_reviews WHERE review_id = ?", (review_id,)).fetchone()
        self.assertEqual(row, (150, 2, 1, "delta", 2))
        self.assertEqual(connection.execute("SELECT review_id, disposition FROM critic_findings").fetchone(), (review_id, "noise_excluded"))
        connection.rollback()
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM critic_reviews").fetchone()[0], 0)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM critic_findings").fetchone()[0], 0)

    def test_save_tolerates_legacy_untyped_finding_fields(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.executescript(SQLITE_DDL)
        save_critic_review(connection, critic_report(blockers=(CriticFinding("blocker", "bug", "d", "f.py", 1, None),)))
        self.assertEqual(connection.execute("SELECT title, line_number, disposition FROM critic_findings").fetchone(), ("1", None, "pending"))
