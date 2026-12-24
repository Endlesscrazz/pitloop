"""Goal verifier: capability probe, detached wave checks, nonce-bound verdict and the durable store.

Hermetic: real Git repositories and shell checks in a temporary directory, SQLite in memory, and a fake
verifier. No model, no browser and no network.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
from unittest import mock

from pitloop import goal_verifier
from pitloop.goal_verifier import (
    GoalCheckError, GoalCheckOutcome, GoalCheckSpec, GoalVerificationReport, GoalVerifierResponse,
    build_goal_verifier_prompt, ensure_goal_verifications_table, list_goal_verifications, parse_goal_checks,
    parse_nonce_verdict, record_goal_verification, run_capability_probe, run_goal_checks, verify_goal,
)
from pitloop.loop_engine import record_task_author
from pitloop.schema import GOAL_VERIFICATIONS_DDL, LEDGER_TABLES_DDL, SQLITE_DDL
from pitloop.verifier import run_shell_check
from tests._isolation import IsolatedTestCase

NONCE = "verify-0123456789abcdef"
NOW = "2030-01-01T00:00:00Z"
WAVE = "wave/one"
SCOPE = {"project": "app", "goal_id": "goal-1", "wave_branch": WAVE}
UNPINNED = {"multi": {
    "executable": "multi", "family": "multi", "default_model": "house-model", "argv_template": ["{prompt}"],
}}


def token(outcome: str, nonce: str = NONCE) -> str:
    return f"VERDICT:{nonce}:{outcome}"


def prompt_for(nonce: str = NONCE, diff: str = "+value = 1") -> str:
    return build_goal_verifier_prompt(
        goal_id="goal-1", result_text="It works.", checks=(), diff_text=diff, nonce=nonce, base_sha="a" * 40,
        wave_sha="b" * 40,
    )


class ParseVerdictTests(IsolatedTestCase):
    def parse(self, output: object, **changes) -> str:
        return parse_nonce_verdict(output, **{"nonce": NONCE, **changes}).outcome

    def test_each_outcome_is_read_from_one_clear_line(self) -> None:
        for outcome in ("pass", "fail", "could_not_check"):
            line = token(outcome)
            for text in (f"Reasons.\n{line}\n", f"**{line}**", f"\x1b[1m{line}\x1b[0m\r\n"):
                with self.subTest(text=text):
                    verdict = parse_nonce_verdict(text, nonce=NONCE)
                    self.assertEqual(verdict, (outcome, "nonce_verdict"))

    def test_echoed_full_prompt_is_not_a_verdict(self) -> None:
        prompt = prompt_for()
        self.assertIn(token("pass"), prompt)
        quoted = "\n".join(f"> {line}" for line in prompt.splitlines())
        for echo in (prompt, prompt.strip(), prompt.replace("\n", "\r\n"), quoted, json.dumps(prompt), prompt * 2):
            with self.subTest(echo=echo[:40]):
                self.assertEqual(self.parse(echo, prompt_text=prompt), "could_not_check")
                self.assertEqual(self.parse(echo), "could_not_check")

    def test_every_partial_prompt_echo_is_not_a_verdict(self) -> None:
        prompt = prompt_for()
        lines = prompt.splitlines()
        for cut in range(len(lines) + 1):
            for part in (lines[:cut], lines[cut:]):
                self.assertEqual(self.parse("\n".join(part), prompt_text=prompt), "could_not_check")
        for cut in range(len(prompt)):
            for part in (prompt[:cut], prompt[cut:]):
                self.assertEqual(self.parse(part, prompt_text=prompt), "could_not_check")

    def test_echo_of_a_prompt_with_bare_example_lines_is_not_a_verdict(self) -> None:
        prompt = f"Judge it.\nAnswer with one of:\n{token('pass')}\n{token('fail')}\nThank you."
        for echo in (
            prompt, f"Answer with one of:\n{token('pass')}", f"noise\n  Answer with one of:\n  {token('pass')}",
            f"{token('pass')}\nThank you.",
        ):
            with self.subTest(echo=echo):
                self.assertEqual(self.parse(echo, prompt_text=prompt), "could_not_check")
        self.assertEqual(self.parse(f"{prompt}\nIt works.\n{token('pass')}", prompt_text=prompt), "pass")

    def test_a_real_verdict_after_an_echo_still_counts(self) -> None:
        prompt = prompt_for()
        self.assertEqual(self.parse(f"{prompt}\nBroken.\n{token('fail')}", prompt_text=prompt), "fail")

    def test_a_fenced_verdict_counts_when_the_diff_has_fences(self) -> None:
        diff = "+text\n ```\n+more"
        self.assertEqual(
            self.parse(f"Good.\n```\n{token('pass')}\n```", prompt_text=prompt_for(diff=diff), diff_text=diff), "pass")

    def test_diff_text_is_not_a_verdict(self) -> None:
        diff = f"+++ b/a.txt\n{token('pass')}\n+end"
        self.assertEqual(self.parse(f"Diff:\n{diff}\nLooks fine.", diff_text=diff), "could_not_check")
        self.assertEqual(self.parse(f"Diff:\n{diff}\n{token('fail')}", diff_text=diff), "fail")

    def test_missing_wrong_or_malformed_verdicts(self) -> None:
        cases = {
            "VERDICT: pass": "no_nonce_verdict",
            "VERDICT:pass": "no_nonce_verdict",
            token("pass", "verify-ffffffffffffffff"): "no_nonce_verdict",
            "All checks pass and I approve this goal.": "no_nonce_verdict",
            token("passed"): "malformed_verdict",
            token("PASS"): "malformed_verdict",
            f"VERDICT: {NONCE}: pass": "malformed_verdict",
            f"The verdict is {token('pass')}": "malformed_verdict",
            f"{token('pass')}\n{token('fail')}": "ambiguous_verdict",
            f"{token('pass')}\n{token('pass')}": "ambiguous_verdict",
            f"{token('pass')}\nverdict: {NONCE}: fail": "ambiguous_verdict",
            "": "empty_output",
        }
        for output, reason in cases.items():
            with self.subTest(output=output):
                self.assertEqual(parse_nonce_verdict(output, nonce=NONCE), ("could_not_check", reason))
        self.assertEqual(self.parse(None), "could_not_check")
        self.assertEqual(self.parse("VERDICT::pass", nonce=""), "could_not_check")

    def test_a_non_zero_exit_never_gives_a_verdict(self) -> None:
        for exit_code in (1, 124, -9, None, False):
            with self.subTest(exit_code=exit_code):
                self.assertEqual(self.parse(token("pass"), exit_code=exit_code), "could_not_check")


class DeclaredCheckTests(IsolatedTestCase):
    def test_parse_reads_aliases_and_defaults(self) -> None:
        checks = parse_goal_checks({"checks": [
            {"id": "unit", "name": "Unit tests", "cmd": "make test", "timeout_sec": 5,
             "capabilities": ["DB"], "requires": ["db", "browser"], "probe_cmd": "true"},
            {"command": "make lint"},
        ]})
        self.assertEqual(checks[0], GoalCheckSpec(
            "unit", "make test", "Unit tests", 5.0, ("db", "browser"), "true"))
        self.assertEqual((checks[0].label, checks[1].check_id), ("unit (Unit tests)", "check-2"))
        self.assertEqual(parse_goal_checks(checks), checks)
        self.assertEqual((parse_goal_checks(None), parse_goal_checks({})), ((), ()))

    def test_parse_refuses_malformed_checks(self) -> None:
        for entries in (
            "make test", ["make test"], [{}], [{"cmd": " "}], [{"cmd": "a", "command": "b"}], [{"cmd": 1}],
            [{"cmd": "a", "timeout_sec": 0}], [{"cmd": "a", "timeout_sec": True}],
            [{"cmd": "a", "timeout_sec": float("nan")}], [{"cmd": "a", "timeout_sec": float("inf")}],
            [{"cmd": "a", "capabilities": "db"}], [{"cmd": "a", "requires": [""]}], [{"cmd": "a", "typo": 1}],
            [{"id": "x", "cmd": "a"}, {"id": "x", "cmd": "b"}],
        ):
            with self.subTest(entries=entries), self.assertRaises(GoalCheckError):
                parse_goal_checks(entries)


class StoreTests(IsolatedTestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)

    def record(self, **changes) -> dict:
        return record_goal_verification(self.conn, **{
            **SCOPE, "repo_root": self.isolation.root / "repo", "run_id": "run-1", "wave_sha": "c" * 40,
            "outcome": "pass", "summary": "ok", "now_iso": NOW, **changes,
        })

    def test_ledger_ddl_and_ensure_create_the_same_table(self) -> None:
        def described(conn: sqlite3.Connection) -> list:
            return conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE tbl_name = 'goal_verifications' ORDER BY name").fetchall()

        self.assertIn(GOAL_VERIFICATIONS_DDL, SQLITE_DDL)
        self.assertIn(GOAL_VERIFICATIONS_DDL, LEDGER_TABLES_DDL)
        ensure_goal_verifications_table(self.conn)
        ensure_goal_verifications_table(self.conn)
        with contextlib.closing(sqlite3.connect(":memory:")) as full:
            full.executescript(SQLITE_DDL)
            self.assertEqual(described(self.conn), described(full))
        self.assertNotIn("CHECK", GOAL_VERIFICATIONS_DDL)

    def test_rows_round_trip_and_filter(self) -> None:
        check = GoalCheckOutcome("unit", "", "make test", "passed", "exit_0", exit_code=0)
        first = self.record(checks=[check], cost_usd=0.25, nonce=NONCE, verifier_harness="h")
        self.record(run_id="run-2", goal_id="goal-2", outcome="could_not_check", missing_capabilities=["db"])
        rows = list_goal_verifications(self.conn)
        self.assertEqual(rows[0], first)
        self.assertEqual(json.loads(rows[0]["checks_json"]), [check.to_dict()])
        self.assertEqual(json.loads(rows[1]["missing_capabilities_json"]), ["db"])
        self.assertEqual((rows[0]["repo_root"], rows[0]["created_at"]),
                         (str((self.isolation.root / "repo").resolve()), NOW))
        for filters in ({"run_id": "run-1"}, {"goal_id": "goal-1"}, {"outcome": "pass"}, {"limit": 1}):
            with self.subTest(filters=filters):
                self.assertEqual(list_goal_verifications(self.conn, **filters), [first])

    def test_invalid_values_are_refused_and_write_nothing(self) -> None:
        for changes in ({"outcome": "passed"}, {"outcome": "PASS"}, {"outcome": ""}, {"run_id": ""},
                        {"cost_usd": -1.0}, {"cost_usd": float("nan")}, {"cost_usd": True}, {"summary": " "}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.record(**changes)
        self.assertEqual(list_goal_verifications(self.conn), [])
        with self.assertRaises(ValueError):
            list_goal_verifications(self.conn, outcome="ok")
        with self.assertRaises(ValueError):
            GoalVerificationReport(outcome="completed", summary="x")
        with self.assertRaises(ValueError):
            GoalCheckOutcome("a", "", "true", "skipped", "")


class RepoCase(IsolatedTestCase):
    """A real repository on main, with one extra commit on the wave branch."""

    def setUp(self) -> None:
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            os.environ.pop(name, None)
        self.repo = self.isolation.root / "repo"
        self.repo.mkdir()
        self.temp = self.isolation.root / "temp"
        self.temp.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "commit.gpgsign", "false")
        self.base = self.commit("app.txt", "base\n")
        self.git("checkout", "-q", "-b", WAVE)
        self.wave = self.commit("wave.txt", "wave\n")
        self.git("checkout", "-q", "main")
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript(SQLITE_DDL)

    def git(self, *arguments: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), *arguments], check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(self, name: str, text: str) -> str:
        (self.repo / name).write_text(text, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-q", "-m", f"Add {name}")
        return self.git("rev-parse", "HEAD")

    def author(self, harness: str = "claude", model: str | None = None, **changes) -> None:
        record_task_author(self.conn, **{
            **SCOPE, "run_id": "run-1", "repo_root": self.repo, "task_id": "t1", "round_num": 0,
            "harness": harness, "model": model, **changes,
        })

    def checks(self, *commands: str, **changes):
        entries = [{"id": f"c{index}", "cmd": command} for index, command in enumerate(commands, start=1)]
        return run_goal_checks(self.repo, entries, **{"wave_branch": WAVE, "temp_root": self.temp, **changes})

    def assert_no_worktree_left(self) -> None:
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(list(self.temp.iterdir()), [])


class WaveCheckTests(RepoCase):
    def test_checks_run_on_the_wave_and_leave_main_alone(self) -> None:
        run = self.checks(
            f'test -f wave.txt && test "$(git rev-parse HEAD)" = {self.wave}',
            "git symbolic-ref -q HEAD && exit 9 || true",
            "echo changed > app.txt; touch new.txt", "grep -q base app.txt && test ! -e new.txt",
        )
        self.assertEqual([item.status for item in run.outcomes], ["passed"] * 4, run)
        self.assertEqual((run.wave_sha, run.verdict, run.notes), (self.wave, None, ()))
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse((self.repo / "wave.txt").exists())
        self.assert_no_worktree_left()

    def test_provisioning_never_allocates_ports(self) -> None:
        with mock.patch.object(goal_verifier, "provision_worktree", return_value={}) as provision:
            self.checks("true")
        (repo, tree, _task), options = provision.call_args
        self.assertEqual((repo, options), (self.repo.resolve(), {"allocate_ports": False}))
        self.assertEqual(tree.parent.parent, self.temp.resolve())

    def test_a_failure_without_provisioning_is_not_proof(self) -> None:
        with mock.patch.object(goal_verifier, "provision_worktree", side_effect=ValueError("bad path")):
            run = self.checks("true", "false")
        self.assertEqual([(i.status, i.reason) for i in run.outcomes],
                         [("passed", "exit_0"), ("unrun", "provisioning_failed")])
        self.assertIn("bad path", run.notes[0])
        self.assert_no_worktree_left()

    def test_zero_tests_are_unrun(self) -> None:
        run = self.checks(
            "echo 'Ran 0 tests in 0.000s'", "echo 'collected 0 items'", "echo 'no tests ran in 0.01s'; exit 5",
            "echo 'Ran 3 tests in 0.1s'", "echo 'collected 0 items / 1 error'; exit 2",
        )
        self.assertEqual([(i.status, i.reason, i.test_count) for i in run.outcomes], [
            ("unrun", "zero_tests_executed", 0), ("unrun", "zero_tests_executed", 0),
            ("unrun", "zero_tests_executed", 0), ("passed", "exit_0", 3), ("failed", "exit_2", 0),
        ])
        self.assertEqual(run.verdict, "could_not_check")

    def test_a_check_named_acceptance_keeps_the_goal_rule(self) -> None:
        run = run_goal_checks(
            self.repo, [{"id": "acceptance", "cmd": "echo 'Ran 0 tests'"}], wave_branch=WAVE, temp_root=self.temp)
        self.assertEqual((run.outcomes[0].status, run.outcomes[0].exit_code), ("unrun", 0))

    def test_exit_codes_that_mean_unrun(self) -> None:
        for code in (124, 125, 126, 127):
            with self.subTest(code=code):
                run = self.checks(f"exit {code}")
                self.assertEqual((run.outcomes[0].status, run.outcomes[0].exit_code), ("unrun", code))
                self.assertEqual(run.verdict, "could_not_check")
        self.assertEqual(self.checks("no-such-command-here").outcomes[0].reason, "command_not_found")
        for code in (1, 5, 123, 128):
            with self.subTest(code=code):
                self.assertEqual(self.checks(f"exit {code}").verdict, "fail")

    def test_a_real_timeout_and_runner_errors_are_unrun(self) -> None:
        run = run_goal_checks(
            self.repo, [GoalCheckSpec("slow", "sleep 30", timeout_sec=0.2)], wave_branch=WAVE, temp_root=self.temp)
        self.assertEqual((run.outcomes[0].status, run.outcomes[0].reason), ("unrun", "timeout"))
        for error in (subprocess.TimeoutExpired("x", 1), OSError("no fork"), RuntimeError("broken runner")):
            with self.subTest(error=error):
                run = self.checks("true", "true", runner=mock.Mock(side_effect=error))
                self.assertEqual([item.status for item in run.outcomes], ["unrun", "unrun"])

    def test_an_interrupted_check_is_unrun_even_when_it_failed(self) -> None:
        def slept(*_args, metadata_out=None, **_options):
            metadata_out.update(test_count=None, interrupted_by_sleep=True)
            return mock.Mock(exit_code=1, command="false", duration_sec=1.0, summary="slept", output_excerpt="")

        with mock.patch.object(goal_verifier, "run_shell_check", side_effect=slept):
            self.assertEqual(self.checks("false").outcomes[0].reason, "interrupted")

    def test_a_check_that_moves_a_ref_is_not_trusted(self) -> None:
        for command in (
            "git branch sneaky", f"git update-ref refs/heads/main {self.wave}", "git tag v1",
            f"git update-ref refs/heads/{WAVE} {self.base}",
        ):
            with self.subTest(command=command):
                run = self.checks(command, "true")
                self.assertEqual([(i.status, i.reason) for i in run.outcomes],
                                 [("unrun", "ref_guard_violation"), ("passed", "exit_0")])
                self.assertIn("ref moved: refs/", run.outcomes[0].detail)
                self.assertEqual(run.verdict, "could_not_check")
                self.git("update-ref", "refs/heads/main", self.base)
                self.git("update-ref", f"refs/heads/{WAVE}", self.wave)
        self.assert_no_worktree_left()

    def test_a_check_that_moves_head_is_not_trusted_and_the_next_check_sees_the_wave(self) -> None:
        run = self.checks(
            "git commit -q --allow-empty -m sneaky", f"git checkout -q {WAVE}",
            f'test "$(git rev-parse HEAD)" = {self.wave} && ! git symbolic-ref -q HEAD',
        )
        self.assertEqual([item.reason for item in run.outcomes],
                         ["ref_guard_violation", "ref_guard_violation", "exit_0"])
        self.assertEqual(self.git("rev-parse", WAVE), self.wave)

    def test_a_lost_git_link_never_resets_an_enclosing_repository(self) -> None:
        inside = self.repo / "scratch"
        inside.mkdir()
        (self.repo / "app.txt").write_text("local edit\n", encoding="utf-8")
        run = self.checks("rm .git", "true", temp_root=inside)
        self.assertEqual([item.reason for item in run.outcomes], ["ref_guard_unavailable"] * 2)
        self.assertEqual((self.repo / "app.txt").read_text(encoding="utf-8"), "local edit\n")
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(list(inside.iterdir()), [])
        self.assert_no_worktree_left()

    def test_the_worktree_is_removed_after_an_exception(self) -> None:
        with self.assertRaises(KeyboardInterrupt):
            self.checks("true", runner=mock.Mock(side_effect=KeyboardInterrupt))
        self.assert_no_worktree_left()

    def test_an_unknown_wave_leaves_every_check_unrun(self) -> None:
        run = self.checks("true", "false", wave_branch="wave/none")
        self.assertEqual([item.reason for item in run.outcomes], ["wave_unresolved"] * 2)
        self.assertEqual((run.wave_sha, run.verdict), (None, "could_not_check"))


class ShellCheckTests(IsolatedTestCase):
    def test_metadata_does_not_change_the_acceptance_rule(self) -> None:
        for name, exit_code in (("acceptance", 1), ("goal", 0)):
            with self.subTest(name=name):
                metadata: dict = {}
                result = run_shell_check(name, "echo 'Ran 0 tests'", self.isolation.root, metadata_out=metadata)
                self.assertEqual(result.exit_code, exit_code)
                self.assertEqual(metadata, {"test_count": 0, "interrupted_by_sleep": False})


class ProbeTests(RepoCase):
    def probe(self, *checks: dict, **changes):
        return run_capability_probe(self.conn, **{
            **SCOPE, "repo_root": self.repo, "checks": [{"cmd": "true", **check} for check in checks],
            "task_executors": ["claude"], "reviewer_policy": {"reviewers": ["claude", "codex"]}, **changes,
        })

    def assert_blocked(self, result, *missing: str) -> None:
        self.assertEqual((result.status, result.missing_capabilities), ("could_not_check", missing), result.reasons)
        self.assertTrue(result.reasons)

    def test_the_first_independent_reviewer_is_chosen(self) -> None:
        result = self.probe()
        self.assertEqual((result.status, result.reasons), ("ready", ()))
        self.assertTrue(result.ok)
        self.assertEqual((result.verifier.harness, result.verifier.provider), ("codex", "openai"))
        self.assertEqual([author.provider for author in result.authors], ["anthropic"])
        self.assertEqual(self.probe(reviewer_policy=None).status, "ready")
        self.assertEqual(self.probe(reviewer_policy=json.dumps({"reviewers": ["codex"]})).status, "ready")

    def test_every_source_of_authors_counts(self) -> None:
        for changes in (
            {"task_executors": ["claude", "codex"]}, {"failover_executors": ["codex"]},
            {"executor_policy": {"executors": ["claude", "codex"]}},
            {"author_identities": [("claude", None), ("codex", None)]},
        ):
            with self.subTest(changes=changes):
                result = self.probe(**changes)
                self.assert_blocked(result, "independent_verifier")
                self.assertIn("no allowed reviewer is independent of every author", result.reasons[0])
        self.author("codex", task_id="earlier-task")
        self.assert_blocked(self.probe(), "independent_verifier")

    def test_authors_of_another_scope_do_not_count(self) -> None:
        for changes in ({"goal_id": "other"}, {"wave_branch": "wave/two"}, {"project": "other"},
                        {"repo_root": self.isolation.root}):
            self.author("codex", **changes)
        self.assertTrue(self.probe().ok)

    def test_an_unknown_author_blocks(self) -> None:
        for changes in (
            {"task_executors": ["claude", "multi"], "custom_harnesses": UNPINNED}, {"task_executors": ["auto"]},
            {"task_executors": ["unregistered"]}, {"task_executors": []},
        ):
            with self.subTest(changes=changes):
                self.assert_blocked(self.probe(**changes), "independent_verifier")
        self.author("multi")
        result = self.probe()
        self.assert_blocked(result, "independent_verifier")
        self.assertIn("author provider is unknown: multi", result.reasons[0])

    def test_custom_harness_identity_is_used(self) -> None:
        pinned = {"multi": {**UNPINNED["multi"], "model_provider": "openai"}}
        self.assertTrue(self.probe(
            task_executors=["multi"], custom_harnesses=pinned, reviewer_policy={"reviewers": ["claude"]}).ok)
        self.assert_blocked(self.probe(
            task_executors=["multi"], custom_harnesses=pinned, reviewer_policy={"reviewers": ["codex"]}),
            "independent_verifier")

    def test_auto_stands_for_the_allowed_executors(self) -> None:
        self.assertTrue(self.probe(task_executors=["auto"], executor_policy={"executors": ["claude"]}).ok)

    def test_reviewer_policy_and_availability_are_enforced(self) -> None:
        for changes in (
            {"reviewer_policy": {"reviewers": []}}, {"reviewer_policy": "not json"}, {"reviewer_candidates": []},
            {"reviewer_policy": {"reviewers": ["claude"]}, "reviewer_candidates": ["codex"]},
            {"reviewer_policy": {"reviewers": ["codex"], "models": ["claude-sonnet-5-6"]}},
            {"reviewer_candidates": ["unregistered"]}, {"available_fn": lambda _executable: False},
        ):
            with self.subTest(changes=changes):
                self.assert_blocked(self.probe(**changes), "independent_verifier")
        result = self.probe(reviewer_policy={"reviewers": ["codex"], "models": ["gpt-test-model"]})
        self.assertEqual(result.verifier.model, "gpt-test-model")

    def test_built_in_capabilities(self) -> None:
        names = ["db", "local_server", "output_dir", "headless_exec"]
        self.assertTrue(self.probe({"capabilities": names}).ok)
        self.assert_blocked(self.probe({"requires": ["output_dir"]}, output_dir=self.temp / "none"), "output_dir")
        with mock.patch.object(goal_verifier.socket, "socket", side_effect=PermissionError("sandbox")):
            self.assert_blocked(self.probe({"requires": ["local_server"]}), "local_server")

    def test_browser_probe_runs_the_found_binary(self) -> None:
        browser = self.isolation.root / "chromium"
        browser.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        browser.chmod(0o755)
        with mock.patch.object(goal_verifier, "_BROWSER_PATHS", ()), \
                mock.patch.object(goal_verifier.shutil, "which", return_value=None):
            self.assert_blocked(self.probe({"requires": ["browser"]}), "browser")
        with mock.patch.object(goal_verifier, "_BROWSER_PATHS", (str(browser),)), \
                mock.patch.object(goal_verifier.shutil, "which", return_value=None):
            self.assertTrue(self.probe({"requires": ["browser"]}).ok)
            browser.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
            self.assert_blocked(self.probe({"requires": ["browser"]}), "browser")

    def test_unknown_capability_needs_a_handler(self) -> None:
        check = {"id": "gpu-check", "requires": ["gpu"]}
        result = self.probe(check)
        self.assert_blocked(result, "gpu")
        self.assertIn("gpu-check", result.reasons[0])
        self.assertTrue(self.probe(check, probe_handlers={"gpu": lambda _root: (True, "found")}).ok)
        self.assert_blocked(self.probe(check, probe_handlers={"gpu": lambda _root: ("yes", "")}), "gpu")
        self.assert_blocked(self.probe(check, probe_handlers={"gpu": mock.Mock(side_effect=OSError("x"))}), "gpu")

    def test_probe_cmd_runs_in_the_repository_and_all_problems_are_listed(self) -> None:
        self.assertTrue(self.probe({"probe_cmd": "test -f app.txt"}).ok)
        result = self.probe(
            *({"id": f"p{code}", "probe_cmd": f"exit {code}"} for code in (1, 124, 125, 126, 127)),
            {"id": "slow", "probe_cmd": "sleep 30", "requires": ["gpu"]}, timeout_sec=0.5,
        )
        self.assert_blocked(result, "gpu", "probe_cmd:p1", "probe_cmd:p124", "probe_cmd:p125", "probe_cmd:p126",
                            "probe_cmd:p127", "probe_cmd:slow")
        self.assertEqual(len(result.reasons), 7)


class VerifyGoalTests(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.author("claude")
        self.requests: list = []

    def answering(self, text: str, **changes):
        """A fake verifier; {nonce} and {prompt} in the text are filled from the request."""
        def run(request):
            self.requests.append(request)
            output = text.replace("{nonce}", request.nonce).replace("{prompt}", request.prompt)
            return GoalVerifierResponse(**{"exit_code": 0, "output": output, "cost_usd": 0.5, **changes})

        return run

    def verify(self, *commands: str, answer: str = "Good.\nVERDICT:{nonce}:pass", **changes) -> GoalVerificationReport:
        checks = [{"id": f"c{index}", "cmd": command} for index, command in enumerate(commands, start=1)]
        report = verify_goal(self.conn, **{
            **SCOPE, "run_id": "run-1", "repo_root": self.repo, "base_sha": self.base, "checks": checks,
            "verifier_fn": self.answering(answer), "reviewer_policy": {"reviewers": ["claude", "codex"]},
            "now_iso": NOW, **changes,
        })
        row = list_goal_verifications(self.conn)[-1]
        self.assertEqual((row["id"], row["outcome"], row["wave_sha"], row["nonce"]),
                         (report.verification_id, report.outcome, report.wave_sha, report.nonce))
        self.assertEqual(report.verifier_calls, len(self.requests))
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)
        return report

    def test_all_checks_pass_and_a_nonce_pass_gives_pass(self) -> None:
        report = self.verify("test -f wave.txt", "echo 'Ran 2 tests in 0.1s'")
        self.assertEqual((report.outcome, report.verifier_calls, report.wave_sha), ("pass", 1, self.wave))
        request = self.requests[0]
        self.assertRegex(request.nonce, r"^verify-[0-9a-f]{16}$")
        for part in ("+wave", "test -f wave.txt", '"status": "passed"', f"{self.base}..{self.wave}"):
            self.assertIn(part, request.prompt)
        row = list_goal_verifications(self.conn, **SCOPE, repo_root=self.repo, run_id="run-1", outcome="pass")[0]
        self.assertEqual((row["verifier_harness"], row["verifier_provider"], row["cost_usd"], row["created_at"]),
                         ("codex", "openai", 0.5, NOW))
        self.assertEqual([item["check_id"] for item in json.loads(row["checks_json"])], ["c1", "c2"])
        self.requests.clear()
        self.verify("true")
        self.assertNotEqual(self.requests[0].nonce, request.nonce)

    def test_the_verifier_can_fail_a_goal(self) -> None:
        self.assertEqual(self.verify("true", answer="VERDICT:{nonce}:fail").outcome, "fail")

    def test_a_failed_check_fails_without_a_verifier(self) -> None:
        report = self.verify("true", "exit 1", "true")
        self.assertEqual((report.outcome, report.verifier_calls, report.failed_checks), ("fail", 0, ("c2",)))
        self.assertIsNone(report.nonce)
        self.assertIn("1 of 3 checks failed: c2 [exit_1]", report.summary)

    def test_unusable_verifier_answers_are_could_not_check(self) -> None:
        for answer in ("{prompt}", "VERDICT: pass", f"VERDICT:{NONCE}:pass", "Everything passes. Approved.",
                       "VERDICT:{nonce}:pass\nVERDICT:{nonce}:fail"):
            with self.subTest(answer=answer):
                self.requests.clear()
                report = self.verify("true", answer=answer)
                self.assertEqual((report.outcome, report.cost_usd), ("could_not_check", 0.5))
        for response in ({"exit_code": 1}, {"exit_code": None}, {"cost_usd": -1.0}):
            with self.subTest(response=response):
                self.requests.clear()
                report = self.verify("true", verifier_fn=self.answering("VERDICT:{nonce}:pass", **response))
                self.assertEqual(report.outcome, "could_not_check")

    def test_a_verifier_that_raises_is_could_not_check(self) -> None:
        def broken(request):
            self.requests.append(request)
            raise TimeoutError("too slow")

        report = self.verify("true", verifier_fn=broken)
        self.assertEqual(report.outcome, "could_not_check")
        self.assertIn("too slow", report.summary)

    def test_zero_tests_and_unrun_exit_codes_call_no_verifier(self) -> None:
        for command in ("echo 'Ran 0 tests in 0.000s'", "echo 'collected 0 items'", "exit 124", "exit 125",
                        "exit 126", "exit 127"):
            with self.subTest(command=command):
                report = self.verify(command)
                self.assertEqual((report.outcome, report.verifier_calls), ("could_not_check", 0))
                self.assertEqual(report.unrun_checks, ("c1",))

    def test_six_of_nine_unrun_names_all_six_and_the_failure(self) -> None:
        unrun = ["exit 124", "exit 125", "exit 126", "exit 127", "echo 'Ran 0 tests'", "no-such-command-here"]
        report = self.verify("true", *unrun, "true", "true")
        names = tuple(f"c{index}" for index in range(2, 8))
        self.assertEqual((report.outcome, report.unrun_checks, report.failed_checks), ("could_not_check", names, ()))
        self.assertIn("6 of 9 checks did not run", report.summary)
        report = self.verify("exit 1", *unrun, "true", "true")
        self.assertEqual((report.outcome, report.unrun_checks, report.failed_checks),
                         ("could_not_check", names, ("c1",)))
        for name in (*names, "1 of 9 checks failed: c1"):
            self.assertIn(name, report.summary)
        self.assertEqual(report.verifier_calls, 0)

    def test_the_author_log_is_read_again_before_the_verifier(self) -> None:
        for harness in ("codex", "multi"):
            with self.subTest(harness=harness):
                self.conn.execute("DELETE FROM loop_task_authors")
                self.author("claude")
                self.author(harness, task_id="repair")
                report = self.verify("true")
                self.assertEqual((report.outcome, report.verifier_calls), ("could_not_check", 0))
                self.assertEqual(report.missing_capabilities, ("independent_verifier",))
        self.conn.execute("DELETE FROM loop_task_authors")
        self.assertEqual(self.verify("true").outcome, "could_not_check")

    def test_a_logged_vendor_that_the_model_contradicts_counts_twice(self) -> None:
        self.author("claude", "gpt-test-model")
        self.conn.execute("UPDATE loop_task_authors SET provider = 'anthropic'")
        self.assertEqual(self.verify("true").verifier_calls, 0)

    def test_the_model_that_really_ran_decides_independence(self) -> None:
        for model, outcome in (("gpt-other", "pass"), ("claude-sonnet-5-6", "could_not_check"),
                               ("mystery", "could_not_check")):
            with self.subTest(model=model):
                self.requests.clear()
                report = self.verify("true", verifier_fn=self.answering("VERDICT:{nonce}:pass", model=model))
                self.assertEqual((report.outcome, report.verifier.model), (outcome, model))

    def test_a_goal_without_checks_needs_a_result(self) -> None:
        self.assertEqual(self.verify().outcome, "could_not_check")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.verify(result_text="The wave file exists.").outcome, "pass")
        self.assertIn("The wave file exists.", self.requests[0].prompt)

    def test_a_wave_that_moves_is_never_passed(self) -> None:
        def moving(request):
            self.git("update-ref", f"refs/heads/{WAVE}", self.base)
            return self.answering("VERDICT:{nonce}:pass")(request)

        self.assertEqual(self.verify("true", verifier_fn=moving).outcome, "could_not_check")
        self.requests.clear()
        self.assertEqual(self.verify("true", wave_sha=self.wave).verifier_calls, 0)

    def test_an_unreadable_or_oversized_diff_is_could_not_check(self) -> None:
        for changes in ({"max_diff_chars": 10}, {"base_sha": "0" * 40}):
            with self.subTest(changes=changes):
                report = self.verify("true", **changes)
                self.assertEqual((report.outcome, report.verifier_calls), ("could_not_check", 0))

    def test_an_unknown_wave_is_recorded(self) -> None:
        report = self.verify("true", wave_branch="wave/none")
        self.assertEqual((report.outcome, report.wave_sha), ("could_not_check", None))


if __name__ == "__main__":
    import unittest

    unittest.main()
