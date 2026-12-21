"""Test deterministic verification with synthetic secrets and real Git repos."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from ocx.schema import (
    SQLITE_DDL, CheckResult, ManagedTask, SecretFinding, VerificationReport,
)
from ocx.verifier import (
    SECRET_RULES, VerificationError, _git, check_allowed_paths, get_changed_files,
    get_latest_verification, get_unified_diff, redact_secret, resolve_diff_range,
    run_shell_check, run_verification, save_verification, scan_diff_for_secrets,
    resolve_delta_diff_range, format_excluded_manifest,
    detect_test_runner_count,
)


OPENAI_TOKEN = "sk-proj-synthetic-test-00000000000000000000"  # ocx-allow-secret: synthetic scanner fixture
ANTHROPIC_TOKEN = "sk-ant-synthetic-test-00000000000000000000"  # ocx-allow-secret: synthetic scanner fixture
AWS_TOKEN = "AKIAIOSFODNN7EXAMPLE"  # ocx-allow-secret: synthetic scanner fixture
GITHUB_TOKEN = "ghp_synthetictest00000000000000000000"  # ocx-allow-secret: synthetic scanner fixture
GENERIC_TOKEN = "synthetic-test-token-0000000000000000"
DATABASE_PASSWORD = "synthetic-password-00000000"


def added_diff(lines: list[str], path: str = "src/config.py", start: int = 1) -> str:
    return (f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n"
            f"@@ -0,0 +{start},{len(lines)} @@\n"
            + "\n".join("+" + line for line in lines) + "\n")


class TestRunnerCountTests(unittest.TestCase):
    def test_explicit_zero_counts_across_runners(self):
        for output in ("Ran 0 tests in 0.001s\nOK", "collected 0 items", "NO TESTS RAN",
                       "No tests found, exiting with code 0", "0 tests ran", "Tests: 0 total",
                       "? demo [no test files]", "running 0 tests\ntest result: ok. 0 passed"):
            with self.subTest(output=output):
                self.assertEqual(detect_test_runner_count(output), 0)

    def test_positive_counts_and_ordinary_output(self):
        for output, expected in (("Ran 1 test in 0s", 1), ("Ran 7 tests in 0.2s", 7),
                                 ("=== 12 passed, 2 skipped in 0.1s ===", 12),
                                 ("\x1b[32mTests  3 passed (3)\x1b[0m", 3),
                                 ("Tests: 5 passed, 5 total", 5), ("build completed", None)):
            with self.subTest(output=output):
                self.assertEqual(detect_test_runner_count(output), expected)

    def test_zero_guard_is_acceptance_only_and_uses_full_output(self):
        output = "Ran 0 tests\n" + "x" * 10000
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, output, ""))
        result = run_shell_check("acceptance", "test-runner", Path("."), runner=runner)
        self.assertFalse(result.passed)
        self.assertIn("--allow-zero-tests", result.summary)
        self.assertTrue(run_shell_check("lint", "lint", Path("."), runner=runner).passed)
        self.assertTrue(run_shell_check("acceptance", "test-runner", Path("."),
                                       runner=runner, allow_zero_tests=True).passed)

    def test_go_passing_package_outweighs_empty_package(self):
        output = "ok example/pkg 0.2s\n? example/cmd [no test files]\n"
        self.assertIsNone(detect_test_runner_count(output))  # Package success gives no test count.
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, output, ""))
        self.assertTrue(run_shell_check("acceptance", "go test ./...", Path("."), runner=runner).passed)

    def test_go_only_empty_packages_fail_acceptance(self):
        output = "? example/cmd [no test files]\n? example/other [no test files]\n"
        self.assertEqual(detect_test_runner_count(output), 0)
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, output, ""))
        self.assertFalse(run_shell_check("acceptance", "go test ./...", Path("."), runner=runner).passed)

    def test_cargo_counts_target_once_and_ignores_empty_targets(self):
        output = (
            "running 5 tests\ntest result: ok. 5 passed; 0 failed; 0 ignored\n"
            "running 0 tests\ntest result: ok. 0 passed; 0 failed; 0 ignored\n"
        )
        self.assertEqual(detect_test_runner_count(output), 5)
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, output, ""))
        result = run_shell_check("acceptance", "cargo test", Path("."), runner=runner)
        self.assertTrue(result.passed)
        self.assertEqual(result.summary, "Command passed (5 tests).")

    def test_cargo_only_empty_targets_fail_acceptance(self):
        output = "running 0 tests\ntest result: ok. 0 passed; 0 failed; 0 ignored\n"
        self.assertEqual(detect_test_runner_count(output), 0)
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, output, ""))
        self.assertFalse(run_shell_check("acceptance", "cargo test", Path("."), runner=runner).passed)

    def test_distinct_suites_sum_without_duplicate_summary_counts(self):
        for output in (
            "Ran 3 tests in 0.1s\nOK\n==== 4 passed in 0.2s ====\n",
            "Ran 3 tests in 0.1s\nRan 4 tests in 0.2s\n",
            "running 3 tests\ntest result: ok. 3 passed\nrunning 4 tests\ntest result: ok. 4 passed\n",
            "Tests: 3 passed, 3 total\nTests: 4 passed, 4 total\n",
            "Test Files 1 passed (1)\nTests 3 passed (3)\nTest Files 1 passed (1)\nTests 4 passed (4)\n",
        ):
            with self.subTest(output=output):
                self.assertEqual(detect_test_runner_count(output), 7)


class SecretScannerTests(unittest.TestCase):
    def test_rules_are_compiled(self):
        self.assertTrue(SECRET_RULES)
        self.assertTrue(all(isinstance(pattern, re.Pattern) for pattern in SECRET_RULES.values()))

    def test_added_provider_keys_are_found_and_redacted(self):
        for token in (OPENAI_TOKEN, ANTHROPIC_TOKEN, AWS_TOKEN, GITHUB_TOKEN):
            with self.subTest(token_kind=token.split("-", 1)[0]):
                findings = scan_diff_for_secrets(added_diff([f'token = "{token}"']))
                self.assertEqual(len(findings), 1)
                self.assertEqual(findings[0].path, "src/config.py")
                self.assertEqual(findings[0].line_number, 1)
                self.assertNotIn(token, findings[0].redacted_snippet)
                self.assertIn("<REDACTED>", findings[0].redacted_snippet)

    def test_all_github_pat_prefixes(self):
        for prefix in "pousr":
            with self.subTest(prefix=prefix):
                token = f"gh{prefix}_synthetictest00000000000000000000"
                self.assertEqual(len(scan_diff_for_secrets(added_diff([token]))), 1)

    def test_private_key_headers(self):
        for kind in ("", "RSA ", "EC ", "OPENSSH ", "DSA ", "PGP "):
            with self.subTest(kind=kind):
                header = f"-----BEGIN {kind}PRIVATE KEY-----"
                finding = scan_diff_for_secrets(added_diff([header]))[0]
                self.assertEqual(finding.rule, "private_key_header")
                self.assertNotIn(header, finding.redacted_snippet)

    def test_database_urls_and_drivers(self):
        for scheme in ("postgres", "postgresql", "mysql", "mongodb", "redis", "postgresql+psycopg"):
            with self.subTest(scheme=scheme):
                database_url = f"{scheme}://synthetic_user:{DATABASE_PASSWORD}@localhost/test"
                findings = scan_diff_for_secrets(added_diff([database_url]))
                self.assertEqual(len(findings), 1)
                self.assertEqual(findings[0].rule, "database_url")
                self.assertNotIn(DATABASE_PASSWORD, findings[0].redacted_snippet)

    def test_generic_assignment_names_case_and_separators(self):
        for name in ("api_key", "secret_key", "access_token", "PRIVATE_KEY"):
            for separator in ("=", ":"):
                with self.subTest(name=name, separator=separator):
                    findings = scan_diff_for_secrets(added_diff([
                        f"{name} {separator} '{GENERIC_TOKEN}'",
                    ]))
                    self.assertEqual(len(findings), 1)
                    self.assertEqual(findings[0].rule, "generic_assignment")
                    self.assertNotIn(GENERIC_TOKEN, findings[0].redacted_snippet)

    def test_overlapping_provider_and_generic_matches_are_not_duplicated(self):
        findings = scan_diff_for_secrets(added_diff([f'api_key = "{ANTHROPIC_TOKEN}"']))
        self.assertEqual(len(findings), 1)

    def test_context_deleted_and_metadata_lines_are_never_scanned(self):
        patch_text = (
            f"diff --git a/{OPENAI_TOKEN} b/{OPENAI_TOKEN}\n"
            f"--- a/{OPENAI_TOKEN}\n+++ b/{OPENAI_TOKEN}\n"
            "@@ -4,2 +4,2 @@\n"
            f" {OPENAI_TOKEN}\n-{AWS_TOKEN}\n+ordinary text\n"
            "\\ No newline at end of file\n"
        )
        self.assertEqual(scan_diff_for_secrets(patch_text), [])
        self.assertEqual(scan_diff_for_secrets("+" + OPENAI_TOKEN), [])
        self.assertEqual(scan_diff_for_secrets(""), [])

    def test_line_numbers_across_context_deletions_and_hunks(self):
        patch_text = (
            "--- a/src/settings.py\n+++ b/src/settings.py\n"
            "@@ -10,3 +10,4 @@\n context\n-deleted\n"
            f"+{OPENAI_TOKEN}\n+ordinary text\n context\n"
            f"@@ -80 +81 @@\n-old\n+{AWS_TOKEN}\n"
            "--- /dev/null\n+++ b/second.txt\n"
            f"@@ -0,0 +1 @@\n+{GITHUB_TOKEN}\n"
        )
        findings = scan_diff_for_secrets(patch_text)
        self.assertEqual([(finding.path, finding.line_number) for finding in findings], [
            ("src/settings.py", 11), ("src/settings.py", 81), ("second.txt", 1),
        ])

    def test_exemption_markers_skip_the_entire_added_line(self):
        for marker in ("# ocx-allow-secret", "// ocx-allow-secret", "# OCX-ALLOW-SECRET"):
            with self.subTest(marker=marker):
                self.assertEqual(scan_diff_for_secrets(added_diff([
                    f"{OPENAI_TOKEN} {AWS_TOKEN} {marker}",
                ])), [])
        findings = scan_diff_for_secrets(added_diff([
            f"# ocx-allow-secret {OPENAI_TOKEN}", AWS_TOKEN,
        ]))
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].line_number, 2)

    def test_placeholder_filter_applies_to_assignments_and_database_passwords(self):
        placeholders = (
            "example", "changeme", "placeholder", "your_api_key", "xxxx", "redacted",
            "<synthetic-secret-value>", "{synthetic_secret_value}", "${SYNTHETIC_SECRET_VALUE}",
        )
        for placeholder in placeholders:
            with self.subTest(placeholder=placeholder):
                template = (placeholder if placeholder.startswith(("<", "{", "$"))
                            else placeholder + "-00000000000000000000")
                self.assertEqual(scan_diff_for_secrets(added_diff([
                    f'api_key = "{template}"',
                    f"postgres://template_user:{template}@localhost/test",
                ])), [])
        # Provider-specific shapes remain high signal, including AWS's public example ID.
        self.assertEqual(len(scan_diff_for_secrets(added_diff([AWS_TOKEN]))), 1)

    def test_short_or_unquoted_values_do_not_trigger_generic_rules(self):
        self.assertEqual(scan_diff_for_secrets(added_diff([
            'api_key = "short"', f"api_key = {GENERIC_TOKEN}",
            "postgres://template_user:short@localhost/test", 'message = "ordinary text"',
        ])), [])

    def test_all_secrets_on_a_line_are_redacted_in_every_finding(self):
        secrets = (OPENAI_TOKEN, AWS_TOKEN, GITHUB_TOKEN, GENERIC_TOKEN)
        content = f'{OPENAI_TOKEN} {AWS_TOKEN} {GITHUB_TOKEN} api_key="{GENERIC_TOKEN}"'
        findings = scan_diff_for_secrets(added_diff([content]))
        self.assertEqual(len(findings), 4)
        for finding in findings:
            for token in secrets:
                self.assertNotIn(token, finding.redacted_snippet)
        self.assertEqual(redact_secret("ordinary text"), "ordinary text")
        self.assertEqual(redact_secret(""), "")
        self.assertNotIn(OPENAI_TOKEN, redact_secret(f"{OPENAI_TOKEN} # ocx-allow-secret"))

    def test_quoted_git_paths_and_header_like_added_content(self):
        patch_text = (
            '--- /dev/null\n+++ "b/folder\\tname.py"\n@@ -0,0 +1 @@\n'
            f"+{OPENAI_TOKEN}\n"
        )
        self.assertEqual(scan_diff_for_secrets(patch_text)[0].path, "folder\tname.py")
        findings = scan_diff_for_secrets(added_diff([f"++ b/{OPENAI_TOKEN}"]))
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].path, "src/config.py")

    def test_deleted_file_and_no_newline_marker(self):
        patch_text = (
            "--- a/deleted.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n"
            f"-{OPENAI_TOKEN}\n\\ No newline at end of file\n"
        )
        self.assertEqual(scan_diff_for_secrets(patch_text), [])
        self.assertEqual(len(scan_diff_for_secrets(
            added_diff([OPENAI_TOKEN]) + "\\ No newline at end of file\n"
        )), 1)


class AllowedPathsTests(unittest.TestCase):
    def test_no_restrictions(self):
        self.assertEqual(check_allowed_paths(["anywhere/file.py"], ()), [])
        self.assertEqual(check_allowed_paths([], ("src/",)), [])

    def test_exact_directory_and_glob_rules(self):
        self.assertEqual(check_allowed_paths([
            "src/app.py", "src/auth/login.py", "src/auth/nested/session.py", "tests/test_app.py",
        ], ("src/app.py", "src/auth/", "tests/test_*.py")), [])
        self.assertEqual(check_allowed_paths(["src/auth/login.py"], ("src/auth",)), [])

    def test_boundary_and_sorted_violations(self):
        self.assertEqual(check_allowed_paths([
            "z.txt", "src/authorization.py", "src/auth/login.py", "a.txt", "src/app.py.bak",
        ], ("src/auth", "src/app.py")), [
            "a.txt", "src/app.py.bak", "src/authorization.py", "z.txt",
        ])

    def test_relative_paths_cannot_escape_a_directory_rule(self):
        self.assertEqual(check_allowed_paths(["src/../outside.py"], ("src/",)), ["src/../outside.py"])
        self.assertEqual(check_allowed_paths(["src/app.py"], ("./src/",)), [])


class ShellCheckTests(unittest.TestCase):
    def test_runner_arguments_and_combined_output(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "synthetic stdout", "synthetic stderr"))
        result = run_shell_check("acceptance", "printf synthetic", Path.cwd(), timeout_sec=3.5, runner=runner)
        self.assertTrue(result.passed)
        self.assertEqual(result.command, "printf synthetic")
        self.assertEqual(result.output_excerpt, "synthetic stdout\nsynthetic stderr")
        self.assertGreaterEqual(result.duration_sec, 0)
        runner.assert_called_once_with(
            ["/bin/sh", "-lc", "printf synthetic"], cwd=Path.cwd(), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=3.5, check=False,
        )

    def test_nonzero_exit_and_output_tail(self):
        output = "prefix" + "-" * 2000 + "synthetic tail"
        result = run_shell_check("lint", "false", Path.cwd(), runner=Mock(
            return_value=subprocess.CompletedProcess([], 7, output, ""),
        ))
        self.assertFalse(result.passed)
        self.assertEqual(result.exit_code, 7)
        self.assertEqual(result.output_excerpt, output[-1500:])

    def test_timeout_preserves_partial_byte_output_and_redacts(self):
        timeout = subprocess.TimeoutExpired("synthetic command", 0.1,
                                            output=OPENAI_TOKEN.encode(), stderr=b"partial error")
        result = run_shell_check("acceptance", "synthetic command", Path.cwd(),
                                 timeout_sec=0.1, runner=Mock(side_effect=timeout))
        self.assertFalse(result.passed)
        self.assertEqual(result.exit_code, 124)
        self.assertIn("timed out", result.summary)
        self.assertIn("partial error", result.output_excerpt)
        self.assertNotIn(OPENAI_TOKEN, result.output_excerpt)
        self.assertLessEqual(len(result.output_excerpt), 1500)

    def test_oserror_is_a_failed_check(self):
        result = run_shell_check("lint", "synthetic command", Path.cwd(),
                                 runner=Mock(side_effect=OSError("synthetic launch failure")))
        self.assertFalse(result.passed)
        self.assertEqual(result.exit_code, 127)
        self.assertIn("synthetic launch failure", result.output_excerpt)

    def test_command_tokens_are_redacted_in_the_result(self):
        command = f"printf '%s' '{OPENAI_TOKEN}'"
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, OPENAI_TOKEN, ""))
        result = run_shell_check("acceptance", command, Path.cwd(), runner=runner)
        self.assertEqual(runner.call_args.args[0], ["/bin/sh", "-lc", command])
        self.assertNotIn(OPENAI_TOKEN, json.dumps(result.to_dict()))

    def test_redaction_precedes_truncation(self):
        output = OPENAI_TOKEN + "-" * 1490
        result = run_shell_check("lint", "synthetic command", Path.cwd(), runner=Mock(
            return_value=subprocess.CompletedProcess([], 0, output, ""),
        ))
        self.assertNotIn(OPENAI_TOKEN[-20:], result.output_excerpt)
        self.assertIn("<REDACTED>", result.output_excerpt)


class GitVerificationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve() / "repo-alpha"
        self.root.mkdir()
        environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        environment.update({
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Synthetic Author", "GIT_AUTHOR_EMAIL": "author@example.invalid",
            "GIT_COMMITTER_NAME": "Synthetic Author", "GIT_COMMITTER_EMAIL": "author@example.invalid",
        })
        environment_patch = patch.dict(os.environ, environment, clear=True)
        environment_patch.start()
        self.addCleanup(environment_patch.stop)
        self.git("init", "-b", "main")
        self.git("config", "commit.gpgsign", "false")
        self.write("README.md", "Synthetic repository\n")
        self.commit("Initial commit")
        self.initial_sha = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("checkout", "-b", "feature/synthetic-task")
        self.task = ManagedTask(
            project="repo-alpha", task_id="synthetic-task", repo_root=str(self.root),
            branch="feature/synthetic-task", base_ref="main", base_sha=None,
            worktree=str(self.root), goal="Test deterministic verification", acceptance_cmd=None,
            allowed_paths=(), tier=2, executor="codex", model="synthetic-model", state="verifying",
            herdr_pane_id=None, herdr_agent=None, herdr_state=None, backend=None,
            review_rounds=0, last_review_lane=None, reason=None,
            created_at="2026-12-01T10:00:00Z", updated_at="2026-12-01T10:00:00Z",
            started_at=None, completed_at=None,
        )

    def git(self, *arguments):
        return subprocess.run(["git", "-C", str(self.root), *arguments], capture_output=True,
                              text=True, check=True)

    def write(self, path, content):
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")

    def commit(self, message):
        self.git("add", "--all")
        self.git("commit", "-m", message)

    def check_named(self, report, name):
        return next(check for check in report.checks if check.name == name)

    def test_delta_range_uses_ancestor_prior_head(self):
        self.write("module.py", "initial\n")
        self.commit("First candidate")
        prior = self.git("rev-parse", "HEAD").stdout.strip()
        self.write("module.py", "fixed\n")
        self.commit("Fix candidate")
        head = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(resolve_delta_diff_range(
            self.root, base_sha=self.initial_sha, prior_head_sha=prior, head_sha=head,
        ), (prior, head, "delta"))
        delta = get_unified_diff(self.root, prior, head)
        self.assertIn("-initial", delta)
        self.assertIn("+fixed", delta)

    def test_delta_range_falls_back_for_missing_invalid_equal_or_nonancestor(self):
        self.write("side.py", "side\n")
        self.commit("Side commit")
        side = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("checkout", "-b", "other", self.initial_sha)
        self.write("other.py", "other\n")
        self.commit("Other commit")
        head = self.git("rev-parse", "HEAD").stdout.strip()
        for prior in (None, "", " ", head, side, "f" * 40, "--help", "not-a-sha"):
            with self.subTest(prior=prior):
                self.assertEqual(resolve_delta_diff_range(
                    self.root, base_sha=self.initial_sha, prior_head_sha=prior, head_sha=head,
                ), (self.initial_sha, head, "full"))

    def test_delta_range_falls_back_when_git_unavailable(self):
        with patch("ocx.verifier.subprocess.run", side_effect=FileNotFoundError):
            self.assertEqual(resolve_delta_diff_range(
                self.root, base_sha="base", prior_head_sha="a" * 40, head_sha="b" * 40,
            ), ("base", "b" * 40, "full"))

    def test_excluded_manifest_is_one_line_without_reading_files(self):
        with patch.object(Path, "read_bytes", side_effect=AssertionError("Must not read excluded files")):
            manifest = format_excluded_manifest(self.root, ["evidence/run.json", "test.snap"], max_entries=1)
        self.assertEqual(manifest, "# Excluded generated/evidence/snapshot files: 2 omitted from diff body; out of scope for blockers.\n")
        self.assertEqual(len(manifest.splitlines()), 1)
        self.assertEqual(format_excluded_manifest(self.root, []), "")

    def test_clean_no_changes_returns_frozen_successful_report(self):
        report = run_verification(self.task, now_iso="2026-12-01T12:00:00Z")
        self.assertTrue(report.passed)
        self.assertEqual([check.name for check in report.checks], [
            "clean_worktree", "secret_scan", "scope_boundary",
        ])
        self.assertEqual(report.base_sha, self.initial_sha)
        self.assertEqual(report.head_sha, self.initial_sha)
        self.assertEqual(report.changed_files, ())
        self.assertEqual(report.created_at, "2026-12-01T12:00:00Z")
        self.assertIsInstance(report.checks, tuple)
        with self.assertRaises(FrozenInstanceError):
            report.passed = False

    def test_merge_main_into_branch_does_not_rescan_main_secret(self):
        self.write("src/feature.py", "synthetic feature\n")
        self.commit("Add unrelated feature")
        self.git("checkout", "main")
        self.write("legacy.txt", OPENAI_TOKEN + "\n")
        self.commit("Add synthetic legacy fixture on main")
        main_sha = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("checkout", self.task.branch)
        self.git("merge", "--no-ff", "main", "-m", "Merge main into feature")
        report = run_verification(self.task)
        self.assertTrue(report.passed)
        self.assertTrue(self.check_named(report, "secret_scan").passed)
        self.assertEqual(report.secret_findings, ())
        self.assertEqual(report.base_sha, main_sha)
        self.assertEqual(report.changed_files, ("src/feature.py",))
        self.assertNotIn(OPENAI_TOKEN, get_unified_diff(self.root, report.base_sha, report.head_sha))

    def test_acceptance_with_small_clock_drift_passes(self):
        task = replace(self.task, acceptance_cmd="true")
        walls, monos = iter([1000.0, 1040.0]), iter([5.0, 15.0])
        report = run_verification(
            task, wall_clock=lambda: next(walls), mono_clock=lambda: next(monos),
            verify_slot_timeout_sec=30,
        )
        self.assertTrue(report.passed)
        self.assertTrue(self.check_named(report, "acceptance").passed)

    def test_acceptance_with_large_clock_drift_fails_as_interrupted_by_sleep(self):
        task = replace(self.task, acceptance_cmd="true")
        walls, monos = iter([1000.0, 1400.0]), iter([5.0, 15.0])
        report = run_verification(
            task, wall_clock=lambda: next(walls), mono_clock=lambda: next(monos),
            verify_slot_timeout_sec=30,
        )
        acceptance = self.check_named(report, "acceptance")
        self.assertFalse(report.passed)
        self.assertFalse(acceptance.passed)
        self.assertIn("INTERRUPTED_BY_SLEEP", acceptance.summary)
        self.assertIn("sleep_guard=", acceptance.output_excerpt)

    def test_sleep_threshold_env_override_and_slot_opt_out(self):
        task = replace(self.task, acceptance_cmd="true")
        walls, monos = iter([0.0, 30.0]), iter([0.0, 10.0])
        with patch.dict(os.environ, {"PITLOOP_SLEEP_DRIFT_SEC": "10"}):
            report = run_verification(
                task, wall_clock=lambda: next(walls), mono_clock=lambda: next(monos),
                use_verify_slot=False,
            )
        self.assertIn("INTERRUPTED_BY_SLEEP", self.check_named(report, "acceptance").summary)

    def test_main_moving_without_merge_uses_common_ancestor(self):
        self.write("feature.txt", "synthetic feature\n")
        self.commit("Add feature")
        feature_sha = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("checkout", "main")
        self.write("main-only.txt", AWS_TOKEN + "\n")
        self.commit("Advance main")
        self.git("checkout", self.task.branch)
        base_sha, head_sha = resolve_diff_range(self.root, "main")
        self.assertEqual((base_sha, head_sha), (self.initial_sha, feature_sha))
        self.assertEqual(get_changed_files(self.root, base_sha, head_sha), ["feature.txt"])
        self.assertTrue(run_verification(self.task).passed)

    def test_untouched_main_secret_does_not_trigger_scan(self):
        self.git("checkout", "main")
        self.write("legacy.txt", OPENAI_TOKEN + "\n")
        self.commit("Add synthetic fixture")
        self.git("checkout", "-b", "feature/after-fixture")
        self.write("feature.txt", "synthetic feature\n")
        self.commit("Add unrelated feature")
        report = run_verification(replace(self.task, branch="feature/after-fixture"))
        self.assertTrue(report.passed)
        self.assertEqual(report.secret_findings, ())

    def test_added_secret_fails_closed_with_redacted_report(self):
        self.write("src/settings.py", f'api_key = "{OPENAI_TOKEN}"\n')
        self.commit("Add synthetic secret")
        report = run_verification(self.task)
        self.assertFalse(report.passed)
        self.assertFalse(self.check_named(report, "secret_scan").passed)
        self.assertEqual(len(report.secret_findings), 1)
        self.assertNotIn(OPENAI_TOKEN, json.dumps(report.to_dict()))

    def test_scope_boundary_passes_and_fails(self):
        self.write("src/auth/login.py", "synthetic feature\n")
        self.write("tests/test_login.py", "synthetic test\n")
        self.commit("Add in-scope files")
        task = replace(self.task, allowed_paths=("src/auth", "tests/test_*.py"))
        self.assertTrue(run_verification(task).passed)
        self.write("outside.txt", "outside scope\n")
        self.commit("Add out-of-scope file")
        report = run_verification(task)
        self.assertFalse(report.passed)
        self.assertFalse(self.check_named(report, "scope_boundary").passed)
        self.assertEqual(report.scope_violations, ("outside.txt",))

    def test_untracked_unstaged_and_staged_changes_fail_clean_check(self):
        for dirty_kind in ("untracked", "unstaged", "staged"):
            with self.subTest(dirty_kind=dirty_kind):
                task = replace(self.task, base_sha=self.git("rev-parse", "HEAD").stdout.strip())
                path = "untracked.txt" if dirty_kind == "untracked" else "README.md"
                self.write(path, f"uncommitted synthetic {dirty_kind} content\n")
                if dirty_kind == "staged":
                    self.git("add", "README.md")
                report = run_verification(task)
                self.assertFalse(report.passed)
                self.assertFalse(self.check_named(report, "clean_worktree").passed)
                self.assertEqual(report.changed_files, ())
                allowed_report = run_verification(task, allow_dirty=True)
                self.assertTrue(allowed_report.passed)
                self.assertTrue(self.check_named(allowed_report, "clean_worktree").passed)
                self.commit(f"Commit {dirty_kind} content")

    def test_acceptance_and_lint_real_commands_in_order_and_correct_directory(self):
        task = replace(self.task, acceptance_cmd="test -f README.md && printf 'acceptance passed'")
        report = run_verification(task, lint_cmd="printf 'lint passed'")
        self.assertTrue(report.passed)
        self.assertEqual([check.name for check in report.checks], [
            "clean_worktree", "secret_scan", "scope_boundary", "acceptance", "lint",
        ])
        self.assertIn("acceptance passed", self.check_named(report, "acceptance").output_excerpt)
        self.assertIn("lint passed", self.check_named(report, "lint").output_excerpt)

    def test_acceptance_failure_and_lint_failure_fail_the_report(self):
        for acceptance_cmd, lint_cmd, failed_name in (
            ("printf 'synthetic failure' >&2; exit 9", "true", "acceptance"),
            ("true", "exit 8", "lint"),
        ):
            with self.subTest(failed_name=failed_name):
                report = run_verification(replace(self.task, acceptance_cmd=acceptance_cmd), lint_cmd=lint_cmd)
                self.assertFalse(report.passed)
                self.assertFalse(self.check_named(report, failed_name).passed)
                self.assertEqual(len(report.checks), 5)

    def test_log_dir_receives_check_logs_instead_of_worktree_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            log_dir = Path(directory) / "artifacts" / "receipts"
            task = replace(self.task, acceptance_cmd="printf 'acceptance output'")
            report = run_verification(task, lint_cmd="printf 'lint output'", log_dir=log_dir)
            self.assertTrue(report.passed)
            acceptance_log = log_dir / f"{task.task_id}.verify-acceptance.log"
            lint_log = log_dir / f"{task.task_id}.verify-lint.log"
            self.assertIn("acceptance output", acceptance_log.read_text(encoding="utf-8"))
            self.assertIn("lint output", lint_log.read_text(encoding="utf-8"))
            self.assertEqual(self.check_named(report, "acceptance").log_path, str(acceptance_log))
            self.assertEqual(self.check_named(report, "lint").log_path, str(lint_log))
            beside_worktree = Path(task.worktree).parent / f"{task.task_id}.verify-acceptance.log"
            self.assertFalse(beside_worktree.exists())

    def test_real_acceptance_timeout(self):
        command = f"exec {shlex.quote(sys.executable)} -c 'import time; time.sleep(5)'"
        report = run_verification(replace(self.task, acceptance_cmd=command), timeout_sec=0.05)
        self.assertFalse(report.passed)
        self.assertEqual(self.check_named(report, "acceptance").exit_code, 124)

    def test_runner_is_forwarded_only_to_declared_commands(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "synthetic output", ""))
        report = run_verification(replace(self.task, acceptance_cmd="synthetic acceptance"),
                                  lint_cmd="synthetic lint", timeout_sec=2.5, runner=runner)
        self.assertTrue(report.passed)
        self.assertEqual(runner.call_count, 2)
        self.assertEqual([call.args[0] for call in runner.call_args_list], [
            ["/bin/sh", "-lc", "synthetic acceptance"], ["/bin/sh", "-lc", "synthetic lint"],
        ])
        self.assertTrue(all(call.kwargs["timeout"] == 2.5 for call in runner.call_args_list))

    def test_missing_worktree_and_invalid_repository_or_ref_raise(self):
        for task in (
            replace(self.task, worktree=None),
            replace(self.task, worktree=str(self.root / "missing")),
            replace(self.task, worktree=str(self.root / "README.md")),
            replace(self.task, worktree=str(self.root.parent)),
            replace(self.task, base_ref="missing-reference"),
        ):
            with self.subTest(worktree=task.worktree, base_ref=task.base_ref):
                with self.assertRaises(VerificationError):
                    run_verification(task)
        with self.assertRaises(VerificationError):
            resolve_diff_range(self.root, "--help")

    def test_pinned_base_sha_is_used_when_present(self):
        self.write("feature.txt", "synthetic feature\n")
        self.commit("Add feature")
        report = run_verification(replace(self.task, base_sha=self.initial_sha, base_ref="missing-reference"))
        self.assertTrue(report.passed)
        self.assertEqual(report.base_sha, self.initial_sha)
        self.assertEqual(report.changed_files, ("feature.txt",))

    def test_unrelated_history_falls_back_to_resolved_base(self):
        self.git("checkout", "--orphan", "feature/orphan")
        self.write("orphan.txt", "synthetic orphan content\n")
        self.commit("Create unrelated history")
        base_sha, head_sha = resolve_diff_range(self.root, "main")
        self.assertEqual(base_sha, self.initial_sha)
        self.assertEqual(head_sha, self.git("rev-parse", "HEAD").stdout.strip())
        self.assertTrue(run_verification(self.task).passed)

    def test_detached_head_still_resolves_a_merge_base(self):
        self.write("feature.txt", "synthetic feature\n")
        self.commit("Add feature")
        self.git("checkout", "--detach", "HEAD")
        report = run_verification(self.task)
        self.assertTrue(report.passed)
        self.assertEqual(report.base_sha, self.initial_sha)

    def test_changed_files_and_scan_preserve_unusual_paths(self):
        paths = ("path with spaces.txt", "tab\tname.txt", "line\nname.txt", "café.txt")
        for path in paths:
            self.write(path, OPENAI_TOKEN + "\n")
        self.commit("Add synthetic fixtures with unusual paths")
        report = run_verification(self.task)
        self.assertEqual(set(report.changed_files), set(paths))
        self.assertEqual({finding.path for finding in report.secret_findings}, set(paths))
        self.assertTrue(all(finding.line_number == 1 for finding in report.secret_findings))

    def test_binary_marked_text_is_still_scanned(self):
        self.write(".gitattributes", "*.data binary\n")
        self.commit("Mark fixture as binary")
        base_sha = self.git("rev-parse", "HEAD").stdout.strip()
        self.write("synthetic.data", "\x00" + OPENAI_TOKEN + "\n")
        self.commit("Add binary synthetic fixture")
        report = run_verification(replace(self.task, base_sha=base_sha))
        self.assertFalse(self.check_named(report, "secret_scan").passed)

    def test_git_errors_raise_instead_of_returning_success(self):
        with patch("ocx.verifier.subprocess.run", side_effect=OSError("synthetic git error")):
            with self.assertRaises(VerificationError):
                resolve_diff_range(self.root, "main")
        with self.assertRaises(VerificationError):
            get_unified_diff(self.root, "missing", self.initial_sha)
        with self.assertRaises(VerificationError):
            get_changed_files(self.root, "missing", self.initial_sha)

    def test_default_timestamp_has_utc_timezone(self):
        timestamp = run_verification(self.task).created_at
        self.assertIsNotNone(datetime.fromisoformat(timestamp.replace("Z", "+00:00")).tzinfo)
        self.assertTrue(timestamp.endswith("Z"))

    def test_missing_acceptance_is_required_only_when_requested(self):
        task = replace(self.task, acceptance_cmd="   ")
        self.assertTrue(run_verification(task).passed)
        report = run_verification(task, require_acceptance=True)
        self.assertFalse(report.passed)
        self.assertFalse(self.check_named(report, "acceptance").passed)
        self.assertTrue(run_verification(task, require_acceptance=True, allow_no_acceptance=True).passed)
        report = run_verification(task, require_acceptance=True, default_acceptance_cmd="true")
        self.assertTrue(report.passed)
        self.assertEqual(self.check_named(report, "acceptance").command, "true")

    def test_allow_no_acceptance_skips_configured_default(self):
        runner = Mock(side_effect=AssertionError("Default acceptance must not run"))
        for command in (None, "", "   "):
            with self.subTest(command=command):
                report = run_verification(
                    replace(self.task, acceptance_cmd=command), runner=runner,
                    require_acceptance=True, allow_no_acceptance=True, default_acceptance_cmd="false",
                )
                self.assertTrue(report.passed)
                self.assertNotIn("acceptance", [check.name for check in report.checks])
        runner.assert_not_called()

    def test_allow_no_acceptance_preserves_explicit_task_and_fast_commands(self):
        for command, fast in (("true", None), (None, "true"), ("false", "true")):
            with self.subTest(command=command, fast=fast):
                report = run_verification(
                    replace(self.task, acceptance_cmd=command), fast_acceptance_cmd=fast,
                    require_acceptance=True, allow_no_acceptance=True, default_acceptance_cmd="false",
                )
                self.assertTrue(report.passed)
                self.assertEqual(self.check_named(report, "acceptance").command, "true")


    def test_failed_status_in_run_verification_names_the_status_subcommand(self):
        real_run = subprocess.run

        def fail_status(command, *args, **kwargs):
            if "status" in command:
                return subprocess.CompletedProcess(command, 128, "", "fatal: synthetic status failure\n")
            return real_run(command, *args, **kwargs)

        with patch("ocx.verifier.subprocess.run", side_effect=fail_status):
            with self.assertRaises(VerificationError) as caught:
                run_verification(self.task)
        message = str(caught.exception)
        self.assertTrue(message.startswith("Git status failed: "), message)
        self.assertIn("synthetic status failure", message)
        self.assertNotIn("--no-optional-locks failed", message)


class InheritedPythonPathTests(unittest.TestCase):
    """Real subprocess checks: declared commands never inherit the caller's PYTHONPATH.

    Commands run under `/bin/sh -lc`, so a login profile script that re-exports PYTHONPATH is
    outside the scope of this strip; these tests cover only the inherited environment.
    """

    PROBE = (
        "import os, sys; print('HOME=' + os.environ.get('HOME', '')); "
        "print('PYTHONPATH=' + repr(os.environ.get('PYTHONPATH'))); "
        "sys.stdout.flush(); import decoy_mod; print('IMPORTED=' + decoy_mod.MARKER)"
    )

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        base = Path(self.directory.name).resolve()
        self.decoy = base / "decoy"
        self.decoy.mkdir()
        (self.decoy / "decoy_mod.py").write_text('MARKER = "decoy"\n', encoding="utf-8")
        self.cwd = base / "work"
        self.cwd.mkdir()
        # An isolated HOME keeps the real login profile out of `/bin/sh -lc`; it stays patched
        # through the Git fixture setup and every subprocess call in the test.
        self.home = base / "home"
        self.home.mkdir()
        home_patch = patch.dict(os.environ, {"HOME": str(self.home)})
        home_patch.start()
        self.addCleanup(home_patch.stop)

    def test_acceptance_and_lint_do_not_inherit_caller_pythonpath(self):
        command = f"{shlex.quote(sys.executable)} -c {shlex.quote(self.PROBE)}"
        with patch.dict(os.environ, {"PYTHONPATH": str(self.decoy)}):
            # The probe itself proves the caller environment is poisoned before the check runs.
            control = subprocess.run([sys.executable, "-c", self.PROBE], cwd=self.cwd,
                                     capture_output=True, text=True, check=False)
            self.assertEqual(control.returncode, 0, control.stderr)
            self.assertIn("IMPORTED=decoy", control.stdout)
            for name in ("acceptance", "lint"):
                with self.subTest(name=name):
                    result = run_shell_check(name, command, self.cwd, timeout_sec=60)
                    self.assertFalse(result.passed, result.output_excerpt)
                    self.assertIn(f"HOME={self.home}", result.output_excerpt)
                    self.assertIn("PYTHONPATH=None", result.output_excerpt)
                    self.assertIn("ModuleNotFoundError", result.output_excerpt)
                    self.assertNotIn("IMPORTED=decoy", result.output_excerpt)

    def test_worktree_code_wins_over_poisoned_caller_pythonpath(self):
        fixture = GitVerificationTests("test_clean_no_changes_returns_frozen_successful_report")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (self.decoy / "sample_pkg.py").write_text('VERSION = "decoy"\n', encoding="utf-8")
        fixture.write("src/sample_pkg.py", 'VERSION = "worktree"\n')
        fixture.commit("Add sample package")
        self.assertEqual(os.environ["HOME"], str(self.home))
        probe = "import os; print('HOME=' + os.environ['HOME']); import sample_pkg; print('VERSION=' + sample_pkg.VERSION)"
        python = shlex.quote(sys.executable)
        bare = f"{python} -c {shlex.quote(probe)}"
        explicit = f"PYTHONPATH=src {python} -c {shlex.quote(probe)}"
        with patch.dict(os.environ, {"PYTHONPATH": str(self.decoy)}):
            report = run_verification(replace(fixture.task, acceptance_cmd=bare))
            check = fixture.check_named(report, "acceptance")
            self.assertFalse(report.passed)
            self.assertFalse(check.passed, check.output_excerpt)
            self.assertIn("ModuleNotFoundError", check.output_excerpt)
            self.assertNotIn("VERSION=decoy", check.output_excerpt)

            report = run_verification(replace(fixture.task, acceptance_cmd=explicit))
            check = fixture.check_named(report, "acceptance")
            self.assertTrue(check.passed, check.output_excerpt)
            self.assertIn(f"HOME={self.home}", check.output_excerpt)
            self.assertTrue(report.passed, [c.summary for c in report.checks if not c.passed])
            self.assertIn("VERSION=worktree", check.output_excerpt)
            self.assertNotIn("VERSION=decoy", check.output_excerpt)


class GitErrorPrefixTests(unittest.TestCase):
    """The error prefix names the git subcommand, not a leading option."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        # A plain directory that is not a repository, so real git fails in it.
        self.worktree = Path(self.directory.name).resolve()

    def failure_message(self, *arguments):
        with self.assertRaises(VerificationError) as caught:
            _git(self.worktree, *arguments)
        return str(caught.exception)

    def test_leading_no_optional_locks_names_the_subcommand(self):
        message = self.failure_message("--no-optional-locks", "status", "--porcelain")
        self.assertTrue(message.startswith("Git status failed: "), message)

    def test_leading_config_pair_is_skipped(self):
        message = self.failure_message("-c", "core.quotepath=false", "status")
        self.assertTrue(message.startswith("Git status failed: "), message)

    def test_leading_directory_option_and_value_are_skipped(self):
        message = self.failure_message("-C", str(self.worktree), "diff")
        self.assertTrue(message.startswith("Git diff failed: "), message)

    def test_option_with_equals_value_is_one_token(self):
        message = self.failure_message("--git-dir=/nonexistent-synthetic", "status")
        self.assertTrue(message.startswith("Git status failed: "), message)

    def test_mixed_leading_options_are_skipped(self):
        message = self.failure_message(
            "--no-optional-locks", "-c", "core.quotepath=false", "-C", str(self.worktree), "status")
        self.assertTrue(message.startswith("Git status failed: "), message)

    def test_plain_subcommand_is_unchanged(self):
        message = self.failure_message("rev-parse", "HEAD")
        self.assertTrue(message.startswith("Git rev-parse failed: "), message)

    def test_flags_only_keeps_the_first_argument(self):
        failed = subprocess.CompletedProcess([], 1, "", "synthetic failure\n")
        for arguments, expected in (
            (("--version",), "Git --version failed: synthetic failure"),
            (("--no-optional-locks",), "Git --no-optional-locks failed: synthetic failure"),
            (("-c", "core.quotepath=false"), "Git -c failed: synthetic failure"),
        ):
            with self.subTest(arguments=arguments):
                with patch("ocx.verifier.subprocess.run", return_value=failed):
                    with self.assertRaises(VerificationError) as caught:
                        _git(self.worktree, *arguments)
                self.assertEqual(str(caught.exception), expected)

    def test_empty_arguments_report_a_generic_command_name(self):
        failed = subprocess.CompletedProcess([], 1, "", "synthetic failure\n")
        with patch("ocx.verifier.subprocess.run", return_value=failed):
            with self.assertRaises(VerificationError) as caught:
                _git(self.worktree)
        self.assertEqual(str(caught.exception), "Git command failed: synthetic failure")


class VerificationPersistenceTests(unittest.TestCase):
    def test_stage1_prerequisite_rejects_absent_stale_and_latest_failed_records(self):
        from ocx.gate_policy import check_stage1_prerequisite

        from dataclasses import fields

        from ocx.admission import flags_are_strict, relaxed_check_flags
        from ocx.verifier import ScopedVerificationReport

        fingerprint = "f" * 64

        def bound(report, **flags):
            base = {item.name: getattr(report, item.name) for item in fields(VerificationReport)}
            relaxed = relaxed_check_flags(**flags)
            return ScopedVerificationReport(
                **base, attempt_id=1, contract_fingerprint=fingerprint,
                strict_checks=flags_are_strict(relaxed), relaxed_flags=relaxed,
            )

        def prerequisite(head=None, contract=fingerprint):
            return check_stage1_prerequisite(
                self.connection, project=self.report.project, task_id=self.report.task_id,
                head_sha=head or self.report.head_sha, attempt_id=1, contract_fingerprint=contract,
            )

        self.assertFalse(prerequisite().ok)
        save_verification(self.connection, bound(replace(self.report, passed=True)))
        self.assertTrue(prerequisite().ok)
        self.assertFalse(prerequisite("c" * 40).ok)
        self.assertFalse(prerequisite(contract="e" * 64).ok)
        # A weaker legacy record (no identity, no strictness) never satisfies the shared rule.
        save_verification(self.connection, replace(self.report, passed=True))
        self.assertFalse(prerequisite().ok)
        save_verification(self.connection, bound(replace(self.report, passed=True), allow_dirty=True))
        self.assertIn("relaxed_checks", prerequisite().reason)
        save_verification(self.connection, bound(self.report))
        result = prerequisite()
        self.assertFalse(result.ok)
        self.assertEqual(result.latest_verification["passed"], 0)
        self.assertIn("pitloop verify", result.reason)
        # Omitting identity never falls back to a head-only check.
        untracked = check_stage1_prerequisite(
            self.connection, project=self.report.project, task_id=self.report.task_id,
            head_sha=self.report.head_sha,
        )
        self.assertFalse(untracked.ok)
        self.assertIn("not tracked", untracked.reason)

    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)
        self.connection.executescript(SQLITE_DDL)
        self.report = VerificationReport(
            project="repo-alpha", task_id="synthetic-task", base_sha="a" * 40, head_sha="b" * 40,
            passed=False, checks=(CheckResult(
                name="secret_scan", passed=False, command=None, exit_code=1, duration_sec=0.01,
                summary="Synthetic finding", output_excerpt="<REDACTED>",
            ),), secret_findings=(SecretFinding("src/config.py", 3, "openai_key", "<REDACTED>"),),
            scope_violations=("outside.txt",), changed_files=("src/config.py", "outside.txt"),
            duration_sec=0.02, created_at="2026-12-01T12:00:00Z",
        )

    def test_save_and_get_latest_roundtrip(self):
        verification_id = save_verification(self.connection, self.report)
        row = get_latest_verification(self.connection, "repo-alpha", "synthetic-task")
        self.assertIsInstance(verification_id, int)
        self.assertEqual(row["verification_id"], verification_id)
        self.assertEqual(row["base_sha"], self.report.base_sha)
        self.assertEqual(row["head_sha"], self.report.head_sha)
        self.assertEqual(row["passed"], 0)
        self.assertEqual(row["secret_count"], 1)
        self.assertEqual(row["scope_violation_count"], 1)
        self.assertEqual(row["duration_sec"], 0.02)
        self.assertEqual(row["created_at"], self.report.created_at)
        self.assertEqual(json.loads(row["checks_json"]), [check.to_dict() for check in self.report.checks])
        self.assertEqual(json.loads(row["changed_files_json"]), list(self.report.changed_files))
        self.assertFalse(self.connection.in_transaction)

    def test_latest_is_by_id_and_scoped_to_project_and_task(self):
        first_id = save_verification(self.connection, self.report)
        later_report = replace(self.report, passed=True, created_at="2026-11-01T12:00:00Z")
        latest_id = save_verification(self.connection, later_report)
        save_verification(self.connection, replace(self.report, project="repo-beta"))
        save_verification(self.connection, replace(self.report, task_id="other-task"))
        row = get_latest_verification(self.connection, "repo-alpha", "synthetic-task")
        self.assertGreater(latest_id, first_id)
        self.assertEqual(row["verification_id"], latest_id)
        self.assertEqual(row["passed"], 1)

    def test_missing_row_and_parameterized_lookup(self):
        self.assertIsNone(get_latest_verification(self.connection, "repo-alpha", "missing"))
        save_verification(self.connection, self.report)
        self.assertIsNone(get_latest_verification(self.connection, "' OR 1=1 --", "synthetic-task"))
        quoted_report = replace(self.report, project="synthetic'project")
        save_verification(self.connection, quoted_report)
        self.assertEqual(get_latest_verification(
            self.connection, quoted_report.project, quoted_report.task_id,
        )["project"], quoted_report.project)

    def test_row_factory_is_supported_and_preserved(self):
        for factory in (None, sqlite3.Row):
            with self.subTest(factory=factory):
                self.connection.row_factory = factory
                save_verification(self.connection, self.report)
                self.assertIsInstance(get_latest_verification(
                    self.connection, "repo-alpha", "synthetic-task",
                ), dict)
                self.assertIs(self.connection.row_factory, factory)

    def test_report_survives_reopening_a_file_database(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "verification.db"
            connection = sqlite3.connect(database)
            try:
                connection.executescript(SQLITE_DDL)
                verification_id = save_verification(connection, self.report)
            finally:
                connection.close()
            connection = sqlite3.connect(database)
            try:
                row = get_latest_verification(connection, self.report.project, self.report.task_id)
                self.assertEqual(row["verification_id"], verification_id)
            finally:
                connection.close()


if __name__ == "__main__":
    unittest.main()
