"""v1.4 tests: Invisible Middleware graduates to default-on with a kill switch and a cut budget."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from ocx import cli as ocx_cli
from ocx.critic import CriticFinding, CriticReport, run_critic_review, save_critic_review
from ocx.lessons import approve_lesson, mine_repeated_blockers
from ocx.state_machine import TaskStateMachine
from ocx.worktree import remove_worktree
from pitloop.cli import main as pitloop_main

MARKER = "## Pitloop Context (auto)"


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _init_repo(root: Path, name: str) -> Path:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    skill_dir = repo / ".agents" / "skills" / "auth-guard"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: auth-guard\ndescription: Auth token validation and OAuth PKCE security checks.\n---\nCheck PKCE.\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


@contextlib.contextmanager
def _env_without_auto_mw(extra: dict[str, str] | None = None):
    """Patch os.environ so PITLOOP_AUTO_MW is truly unset (not just empty)."""
    with mock.patch.dict(os.environ, extra or {}, clear=False):
        os.environ.pop("PITLOOP_AUTO_MW", None)
        yield


def _run_cli(argv: list[str], env: dict[str, str] | None = None, *, unset_auto_mw: bool = False) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    ctx = _env_without_auto_mw(env) if unset_auto_mw else mock.patch.dict(os.environ, env or {}, clear=False)
    with ctx, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = pitloop_main(argv)
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def _blocker_report(project: str, task_id: str, head: str, created_at: str) -> CriticReport:
    return CriticReport(
        project, task_id, 1, "codex", "critic-model", "a" * 40, head,
        "changes_requested",
        (CriticFinding(
            severity="blocker", category="security",
            file_path="src/app.py", line_number=1,
            title="Validate OAuth state nonce before redirect",
            detail="d", suggested_fix=None,
        ),),
        (), "r1", 1.0, created_at,
    )


class _Clock:
    """Deterministic clock: each call advances by `step` seconds."""

    def __init__(self, step: float) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value


class _ManualClock:
    """Clock that only moves when a test sets `now` (seconds)."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class AutoMwEnabledFlagTests(unittest.TestCase):
    def test_unset_and_empty_default_on(self) -> None:
        with _env_without_auto_mw():
            self.assertTrue(ocx_cli._auto_mw_enabled())
        for value in ("", "   "):
            with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": value}, clear=False):
                self.assertTrue(ocx_cli._auto_mw_enabled(), repr(value))

    def test_kill_switch_values_disable(self) -> None:
        for value in ("0", "false", "no", "off", "OFF", " False ", "No"):
            with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": value}, clear=False):
                self.assertFalse(ocx_cli._auto_mw_enabled(), repr(value))

    def test_explicit_on_values_enable(self) -> None:
        for value in ("1", "true", "yes", "on", "TRUE", " On "):
            with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": value}, clear=False):
                self.assertTrue(ocx_cli._auto_mw_enabled(), repr(value))

    def test_budget_env_parsing(self) -> None:
        cases = {"": 50.0, "abc": 50.0, "-5": 50.0, "nan": 50.0, "0": 0.0, "12.5": 12.5}
        for raw, expected in cases.items():
            with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW_BUDGET_MS": raw}, clear=False):
                self.assertEqual(ocx_cli._auto_mw_budget_ms(), expected, repr(raw))


class AutoMwCutTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = _init_repo(self.root, "mw14-repo")
        self.db = self.root / "ocx.db"
        self.st = self.root / "state.json"
        with TaskStateMachine(self.db, self.st) as sm:
            save_critic_review(sm.connection, _blocker_report("mw14-repo", "old-1", "b" * 40, "2026-12-06T00:00:00Z"))
            save_critic_review(sm.connection, _blocker_report("mw14-repo", "old-2", "c" * 40, "2026-12-06T00:01:00Z"))
            sm.connection.commit()
            mined = mine_repeated_blockers(sm.connection)
            approve_lesson(sm.connection, mined[0]["lesson_id"])

    def cut(self, task_id: str, env: dict[str, str] | None = None, *, unset_auto_mw: bool = False) -> dict:
        code, out, err = _run_cli(
            ["--db", str(self.db), "--state-out", str(self.st), "cut", task_id, "--repo", str(self.repo),
             "--goal", "Fix OAuth PKCE token validation", "--allow", "src/app.py", "--json"],
            env, unset_auto_mw=unset_auto_mw,
        )
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_default_on_when_unset(self) -> None:
        payload = self.cut("t-unset", unset_auto_mw=True)
        self.assertIn("auto_mw", payload)
        info = payload["auto_mw"]
        self.assertTrue(info["enabled"])
        self.assertEqual(info["budget_ms"], 50.0)
        self.assertIn("auth-guard", info["skills"])
        self.assertLessEqual(len(info["skills"]), 2)
        self.assertLessEqual(len(info["lessons"]), 3)
        self.assertTrue(info["prompt_injected"])
        prompt = Path(payload["prompt_path"]).read_text(encoding="utf-8")
        self.assertEqual(prompt.count(MARKER), 1)
        section = prompt.split(MARKER, 1)[1].strip().splitlines()
        self.assertLessEqual(len(section), 15)
        self.assertIn("Validate OAuth state nonce", prompt)

    def test_cut_and_clean_review_approval_credit_injected_lessons_once(self) -> None:
        # Freeze only the middleware clock to prove the default 50ms path deterministically.
        with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)):
            payload = self.cut("t-catch", unset_auto_mw=True)
        self.assertEqual(payload["auto_mw"]["budget_ms"], 50.0)
        self.assertFalse(payload["auto_mw"]["budget_exceeded"])
        lid = int(payload["auto_mw"]["lessons"][0])
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute(
                "SELECT lesson_id, outcome FROM task_lessons WHERE task_id = 't-catch'"
            ).fetchall(), [(lid, None)])
            self.assertIsNotNone(conn.execute("SELECT last_triggered_at FROM lessons WHERE lesson_id = ?", (lid,)).fetchone()[0])
            self.assertEqual(conn.execute("SELECT non_recurrence_count FROM lessons WHERE lesson_id = ?", (lid,)).fetchone()[0], 0)
        worktree = Path(payload["task"]["worktree"])
        (worktree / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        _git(worktree, "add", ".")
        _git(worktree, "commit", "-m", "change")
        config = self.root / "config.json"
        config.write_text("{}", encoding="utf-8")
        with TaskStateMachine(self.db, self.st) as sm:
            sm.transition_task("mw14-repo", "t-catch", "running", source="test")
        report = CriticReport(
            "mw14-repo", "t-catch", 1, "codex", "test-model", payload["task"]["base_sha"],
            _git(worktree, "rev-parse", "HEAD"), "approve", (), (), "ok", 0.1, "2026-12-11T00:00:00Z",
        )
        self.verify_stage1("t-catch", config)
        with mock.patch.object(ocx_cli, "run_critic_review", return_value=report):
            code, out, err = _run_cli(
                ["--db", str(self.db), "--state-out", str(self.st), "review", "t-catch",
                 "--project", "mw14-repo", "--config-path", str(config), "--json"], unset_auto_mw=True,
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["report"]["verdict"], "approve")
        with TaskStateMachine(self.db, self.st) as sm:
            self.assertEqual(sm.connection.execute("SELECT non_recurrence_count FROM lessons WHERE lesson_id = ?", (lid,)).fetchone()[0], 1)
            self.assertEqual(sm.connection.execute("SELECT outcome FROM task_lessons WHERE task_id = 't-catch'").fetchone()[0], "non_recurrence")
            ocx_cli._apply_auto_mw_on_review(
                sm, sm.get_task("mw14-repo", "t-catch"), report, target_state="ready_to_merge",
            )
            self.assertEqual(sm.connection.execute("SELECT non_recurrence_count FROM lessons WHERE lesson_id = ?", (lid,)).fetchone()[0], 1)

    def verify_stage1(self, task_id, config):
        # Stage 1 must pass on the current HEAD before review approval (mandatory gate).
        code, _, err = _run_cli(
            ["--db", str(self.db), "--state-out", str(self.st), "verify", task_id,
             "--project", "mw14-repo", "--config-path", str(config), "--json"], unset_auto_mw=True,
        )
        self.assertEqual(code, 0, err)

    def approve_cut(self, payload, task_id, *, advance_head=False):
        worktree = Path(payload["task"]["worktree"])
        (worktree / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        _git(worktree, "add", ".")
        _git(worktree, "commit", "-m", "change")
        config = self.root / "config.json"
        config.write_text("{}", encoding="utf-8")
        with TaskStateMachine(self.db, self.st) as sm:
            sm.transition_task("mw14-repo", task_id, "running", source="test")
        report = CriticReport(
            "mw14-repo", task_id, 1, "codex", "test-model", payload["task"]["base_sha"],
            _git(worktree, "rev-parse", "HEAD"), "approve", (), (), "ok", 0.1, "2026-12-11T00:00:00Z",
        )

        def review(*args, **kwargs):
            if advance_head:
                (worktree / "src" / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
                _git(worktree, "add", ".")
                _git(worktree, "commit", "-m", "late change")
            return report

        self.verify_stage1(task_id, config)
        with mock.patch.object(ocx_cli, "run_critic_review", side_effect=review), \
                mock.patch.object(ocx_cli, "_notify_review_verdict"):
            code, out, err = _run_cli(
                ["--db", str(self.db), "--state-out", str(self.st), "review", task_id,
                 "--project", "mw14-repo", "--config-path", str(config), "--json"], unset_auto_mw=True,
            )
        # A HEAD that moves during review fails the gate, and review exits non-zero for it.
        self.assertEqual(code, 1 if advance_head else 0, err)
        return json.loads(out)

    def archive_cut(self, task_id):
        with TaskStateMachine(self.db, self.st) as sm:
            task = sm.transition_task("mw14-repo", task_id, "archived", source="test", reason="done")
        remove_worktree(self.repo, Path(task.worktree), branch=task.branch,
                        base_ref="HEAD", force=True, delete_branch=True)

    def test_recut_archived_task_earns_one_catch_per_approved_run(self):
        for expected in (1, 2):
            with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)):
                cut = self.cut("t-reuse", unset_auto_mw=True)
            lid = int(cut["auto_mw"]["lessons"][0])
            self.assertEqual(self.approve_cut(cut, "t-reuse")["task"]["state"], "ready_to_merge")
            with TaskStateMachine(self.db, self.st) as sm:
                from ocx.lessons import attribute_task_lesson_catches
                self.assertEqual(attribute_task_lesson_catches(sm.connection, project="mw14-repo", task_id="t-reuse"),
                                 {"non_recurrence": [], "recurred": []})
                self.assertEqual(sm.connection.execute("SELECT non_recurrence_count FROM lessons WHERE lesson_id = ?", (lid,)).fetchone()[0], expected)
            self.archive_cut("t-reuse")

    def test_recut_without_injection_never_credits_abandoned_previous_run(self):
        for task_id, disabled in (("t-empty", False), ("t-disabled", True)):
            with self.subTest(disabled=disabled):
                with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)):
                    cut = self.cut(task_id, unset_auto_mw=True)
                self.assertTrue(cut["auto_mw"]["lessons"])
                self.archive_cut(task_id)
                with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)), \
                        mock.patch("ocx.lessons.match_lessons", return_value=[]):
                    cut = self.cut(task_id, {"PITLOOP_AUTO_MW": "0"} if disabled else None,
                                   unset_auto_mw=not disabled)
                self.assertEqual(self.approve_cut(cut, task_id)["task"]["state"], "ready_to_merge")
                with sqlite3.connect(self.db) as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM task_lessons WHERE superseded=0 AND task_id = ?", (task_id,)).fetchone()[0], 0)
                    self.assertEqual(conn.execute("SELECT SUM(catch_count) FROM lessons").fetchone()[0], 0)

    def test_failed_cut_publish_clears_recorded_injections(self):
        from ocx.lessons import record_task_lessons
        with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)), \
                mock.patch("ocx.lessons.record_task_lessons", wraps=record_task_lessons) as record, \
                mock.patch.object(TaskStateMachine, "publish_state", side_effect=OSError("publish failed")):
            code, out, err = _run_cli(
                ["--db", str(self.db), "--state-out", str(self.st), "cut", "t-failed", "--repo", str(self.repo),
                 "--goal", "Fix OAuth PKCE token validation", "--allow", "src/app.py", "--json"], unset_auto_mw=True,
            )
        self.assertEqual(code, 1, out)
        self.assertIn("publish failed", err)
        record.assert_called_once()
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM task_lessons WHERE superseded=0 AND task_id = 't-failed'").fetchone()[0], 0)

    def test_cli_head_drift_downgrade_never_credits_catches(self):
        with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)):
            cut = self.cut("t-drift", unset_auto_mw=True)
        self.assertEqual(self.approve_cut(cut, "t-drift", advance_head=True)["task"]["state"], "needs_you")
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT non_recurrence_count FROM lessons").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT attributed_at FROM task_lessons").fetchone()[0], None)

    def test_record_failure_keeps_matching_lessons_and_prompt(self) -> None:
        with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)), \
                mock.patch("ocx.lessons.record_task_lessons", side_effect=sqlite3.OperationalError("readonly")):
            payload = self.cut("t-readonly", unset_auto_mw=True)
        self.assertTrue(payload["auto_mw"]["lessons"])
        self.assertNotIn("error", payload["auto_mw"])
        self.assertIn("Validate OAuth state nonce", Path(payload["prompt_path"]).read_text())

    def test_prompt_file_stays_verbatim_by_default(self) -> None:
        packet = self.root / "packet.md"
        original = "# Fix OAuth PKCE token validation\n\nExact gates:\n1. keep API stable\n"
        packet.write_text(original, encoding="utf-8")
        code, out, err = _run_cli(
            ["--db", str(self.db), "--state-out", str(self.st), "cut", "t-verbatim", "--repo", str(self.repo),
             "--prompt-file", str(packet), "--allow", "src/app.py", "--json"],
            unset_auto_mw=True,
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        info = payload["auto_mw"]
        self.assertFalse(info["prompt_injected"])
        self.assertEqual(info["prompt_skip_reason"], "verbatim_prompt_file")
        self.assertIn("auth-guard", info["skills"])
        self.assertEqual(Path(payload["prompt_path"]).read_text(encoding="utf-8"), original)
        self.assertEqual(packet.read_text(encoding="utf-8"), original)
        self.assertEqual(len(info["matched_lessons"]), 1)
        self.assertEqual(info["delivered_lessons"], [])
        self.assertEqual(info["lessons"], [])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM task_lessons").fetchone()[0], 0)
            self.assertIsNone(conn.execute("SELECT last_triggered_at FROM lessons").fetchone()[0])

    def test_existing_context_marker_does_not_record_new_delivery(self) -> None:
        with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)), \
                mock.patch("ocx.middleware._AUTO_MW_MARKER", "# Task"):
            payload = self.cut("t-existing-marker", unset_auto_mw=True)
        info = payload["auto_mw"]
        self.assertTrue(info["matched_lessons"])
        self.assertFalse(info["prompt_injected"])
        self.assertEqual(info["delivered_lessons"], [])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM task_lessons").fetchone()[0], 0)
            self.assertIsNone(conn.execute("SELECT last_triggered_at FROM lessons").fetchone()[0])

    def test_truncated_context_does_not_record_omitted_lesson(self) -> None:
        with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)), \
                mock.patch("ocx.middleware._AUTO_MW_MAX_LINES", 1):
            payload = self.cut("t-truncated", unset_auto_mw=True)
        info = payload["auto_mw"]
        self.assertTrue(info["prompt_injected"])
        self.assertTrue(info["matched_lessons"])
        self.assertEqual(info["delivered_lessons"], [])
        self.assertNotIn("Validate OAuth state nonce", Path(payload["prompt_path"]).read_text())
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM task_lessons").fetchone()[0], 0)

    def test_failed_prompt_write_does_not_record_delivery(self) -> None:
        original_write = Path.write_text

        def write_text(path, text, *args, **kwargs):
            if path.name.endswith(".prompt.md") and MARKER in text:
                raise PermissionError("prompt is read-only")
            return original_write(path, text, *args, **kwargs)

        with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)), \
                mock.patch.object(Path, "write_text", write_text):
            payload = self.cut("t-write-failed", unset_auto_mw=True)
        self.assertIn("prompt is read-only", payload["auto_mw"]["error"])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM task_lessons").fetchone()[0], 0)
            self.assertIsNone(conn.execute("SELECT last_triggered_at FROM lessons").fetchone()[0])

    def test_kill_switch_values_skip_injection(self) -> None:
        for i, value in enumerate(("0", "false", "no", "off")):
            payload = self.cut(f"t-off-{i}", {"PITLOOP_AUTO_MW": value})
            self.assertNotIn("auto_mw", payload, value)
            self.assertNotIn(MARKER, Path(payload["prompt_path"]).read_text(encoding="utf-8"))

    def test_zero_budget_skips_extra_sections_and_logs_latency(self) -> None:
        with mock.patch.object(ocx_cli, "record_diagnostic") as diag:
            payload = self.cut("t-budget0", {"PITLOOP_AUTO_MW_BUDGET_MS": "0"}, unset_auto_mw=True)
        info = payload["auto_mw"]
        self.assertTrue(info["budget_exceeded"])
        self.assertEqual(info["skipped"], ["skills", "lessons"])
        self.assertEqual(info["skills"], [])
        self.assertEqual(info["lessons"], [])
        self.assertNotIn("error", info)
        prompt = Path(payload["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn(MARKER, prompt)
        self.assertIn("pitloop delegate-run", prompt)
        self.assertNotIn("Skill:", prompt)
        self.assertNotIn("Lesson [", prompt)
        kinds = [c.args[0] for c in diag.call_args_list]
        self.assertIn("auto_mw_cut_budget_exceeded", kinds)
        call = diag.call_args_list[kinds.index("auto_mw_cut_budget_exceeded")]
        self.assertEqual(call.kwargs["command"], "cut")
        self.assertIn("elapsed_ms", call.kwargs["extra"])

    def _cut_with_matcher_delay(self, task_id: str, *, skill_ms: float, lesson_ms: float):
        """Cut with a manual clock that jumps to `skill_ms`/`lesson_ms` inside each matcher."""
        import ocx.lessons as lessons_mod
        import ocx.skill_match as skill_mod

        clock = _ManualClock()
        real_skills, real_lessons = skill_mod.match_skills, lessons_mod.match_lessons

        def slow_skills(*args, **kwargs):
            result = real_skills(*args, **kwargs)
            clock.now = skill_ms / 1000.0
            return result

        def slow_lessons(*args, **kwargs):
            result = real_lessons(*args, **kwargs)
            clock.now = lesson_ms / 1000.0
            return result

        with mock.patch.object(ocx_cli, "_auto_mw_clock", clock), \
                mock.patch("ocx.skill_match.match_skills", side_effect=slow_skills) as sk_mock, \
                mock.patch("ocx.lessons.match_lessons", side_effect=slow_lessons) as les_mock, \
                mock.patch.object(ocx_cli, "record_diagnostic") as diag:
            payload = self.cut(task_id, unset_auto_mw=True)
        prompt = Path(payload["prompt_path"]).read_text(encoding="utf-8")
        kinds = [c.args[0] for c in diag.call_args_list]
        return payload["auto_mw"], prompt, kinds, sk_mock, les_mock

    def test_late_skill_results_are_dropped(self) -> None:
        # Clock reaches 80 ms inside skill matching: late skills are dropped, lessons never run.
        info, prompt, kinds, sk_mock, les_mock = self._cut_with_matcher_delay(
            "t-late-skills", skill_ms=80.0, lesson_ms=90.0,
        )
        sk_mock.assert_called_once()
        les_mock.assert_not_called()
        self.assertEqual(info["skills"], [])
        self.assertEqual(info["lessons"], [])
        self.assertEqual(info["skipped"], ["skills", "lessons"])
        self.assertTrue(info["budget_exceeded"])
        self.assertEqual(info["elapsed_ms"], 80.0)
        self.assertIn(MARKER, prompt)
        self.assertNotIn("Skill:", prompt)
        self.assertNotIn("auth-guard", prompt)
        self.assertNotIn("Lesson [", prompt)
        self.assertIn("auto_mw_cut_budget_exceeded", kinds)

    def test_late_lesson_results_are_dropped(self) -> None:
        # Skills return at 10 ms (in budget); clock reaches 80 ms inside lesson matching.
        info, prompt, kinds, sk_mock, les_mock = self._cut_with_matcher_delay(
            "t-late-lessons", skill_ms=10.0, lesson_ms=80.0,
        )
        les_mock.assert_called_once()
        self.assertIn("auth-guard", info["skills"])
        self.assertEqual(info["lessons"], [])
        self.assertEqual(info["skipped"], ["lessons"])
        self.assertTrue(info["budget_exceeded"])
        self.assertEqual(info["elapsed_ms"], 80.0)
        self.assertIn("Skill: `auth-guard`", prompt)
        self.assertNotIn("Lesson [", prompt)
        self.assertNotIn("Validate OAuth state nonce", prompt)
        self.assertIn("auto_mw_cut_budget_exceeded", kinds)

    def test_matchers_within_budget_append_both(self) -> None:
        info, prompt, kinds, _sk, _les = self._cut_with_matcher_delay(
            "t-in-budget", skill_ms=10.0, lesson_ms=40.0,
        )
        self.assertIn("auth-guard", info["skills"])
        self.assertEqual(len(info["lessons"]), 1)
        self.assertFalse(info["budget_exceeded"])
        self.assertNotIn("skipped", info)
        self.assertIn("Validate OAuth state nonce", prompt)
        self.assertNotIn("auto_mw_cut_budget_exceeded", kinds)

    def test_fast_clock_stays_within_budget_and_logs_nothing(self) -> None:
        with mock.patch.object(ocx_cli, "_auto_mw_clock", _Clock(0.0)), \
                mock.patch.object(ocx_cli, "record_diagnostic") as diag:
            payload = self.cut("t-fast", unset_auto_mw=True)
        info = payload["auto_mw"]
        self.assertFalse(info["budget_exceeded"])
        self.assertNotIn("skipped", info)
        self.assertEqual(info["elapsed_ms"], 0.0)
        self.assertNotIn("auto_mw_cut_budget_exceeded", [c.args[0] for c in diag.call_args_list])

    def test_skill_matcher_failure_fails_open(self) -> None:
        with mock.patch("ocx.skill_match.match_skills", side_effect=RuntimeError("skill index broken")), \
                mock.patch.object(ocx_cli, "record_diagnostic") as diag:
            payload = self.cut("t-skill-err", unset_auto_mw=True)
        self.assertEqual(payload["task"]["state"], "queued")
        self.assertIn("skill index broken", payload["auto_mw"]["error"])
        self.assertIn("auto_mw_cut_error", [c.args[0] for c in diag.call_args_list])
        self.assertTrue(Path(payload["task"]["worktree"]).is_dir())

    def test_lesson_matcher_failure_fails_open(self) -> None:
        with mock.patch("ocx.lessons.match_lessons", side_effect=sqlite3.OperationalError("locked")), \
                mock.patch.object(ocx_cli, "record_diagnostic") as diag:
            payload = self.cut("t-lesson-err", unset_auto_mw=True)
        self.assertIn("locked", payload["auto_mw"]["error"])
        self.assertIn("auto_mw_cut_error", [c.args[0] for c in diag.call_args_list])

    def test_diagnostic_failure_still_fails_open(self) -> None:
        with mock.patch("ocx.lessons.match_lessons", side_effect=RuntimeError("boom")), \
                mock.patch.object(ocx_cli, "record_diagnostic", side_effect=RuntimeError("diag down")):
            payload = self.cut("t-diag-err", unset_auto_mw=True)
        self.assertIn("boom", payload["auto_mw"]["error"])


class AutoMwWallClockDeadlineTests(unittest.TestCase):
    """Real wall-clock bound: a slow matcher must not block `cut` past the budget."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "ocx.db"
        with TaskStateMachine(self.db, self.root / "state.json") as sm:
            save_critic_review(sm.connection, _blocker_report("wall-repo", "old-1", "b" * 40, "2026-12-06T00:00:00Z"))
            save_critic_review(sm.connection, _blocker_report("wall-repo", "old-2", "c" * 40, "2026-12-06T00:01:00Z"))
            sm.connection.commit()
            approve_lesson(sm.connection, mine_repeated_blockers(sm.connection)[0]["lesson_id"])
        self.prompt = self.root / "t.prompt.md"
        self.prompt.write_text("# Task\n", encoding="utf-8")
        self.task = mock.Mock(project="wall-repo", task_id="t-wall", executor="claude", model=None)
        self.contract = mock.Mock(allowed_paths=("src/app.py",))

    def apply(self, machine, budget_ms: str = "30") -> tuple[dict, float]:
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW_BUDGET_MS": budget_ms}, clear=False), \
                mock.patch.object(ocx_cli, "record_diagnostic"):
            started = time.perf_counter()
            info = ocx_cli._apply_auto_mw_on_cut(
                machine, task=self.task, contract=self.contract, goal="Fix OAuth PKCE token validation",
                repo_root=self.root, prompt_path=self.prompt, route_rec=None, domain_arg=None,
            )
            return info, time.perf_counter() - started

    def disk_machine(self):
        sm = TaskStateMachine(self.db, self.root / "state.json")
        self.addCleanup(sm.close)
        return sm

    def test_slow_skill_matcher_is_abandoned_at_the_deadline(self) -> None:
        import threading
        release = threading.Event()
        finished = threading.Event()
        self.addCleanup(release.set)

        def slow_skills(*_args, **_kwargs):
            release.wait(timeout=2.0)
            finished.set()
            return [mock.Mock(name="late", path="late/SKILL.md")]

        with mock.patch("ocx.skill_match.match_skills", side_effect=slow_skills):
            info, wall = self.apply(self.disk_machine())
        self.assertLess(wall, 0.5)
        self.assertFalse(finished.is_set())
        self.assertTrue(info["budget_exceeded"])
        self.assertEqual(info["skipped"], ["skills", "lessons"])
        self.assertEqual(info["skills"], [])
        self.assertNotIn("error", info)
        text = self.prompt.read_text(encoding="utf-8")
        self.assertNotIn("Skill:", text)
        self.assertNotIn("Lesson [", text)

    def test_slow_lesson_matcher_is_abandoned_at_the_deadline(self) -> None:
        import threading
        release = threading.Event()
        finished = threading.Event()
        self.addCleanup(release.set)

        def slow_lessons(*_args, **_kwargs):
            release.wait(timeout=2.0)
            finished.set()
            return [{"lesson_id": 99, "kind": "repo_rule", "summary": "late lesson"}]

        with mock.patch("ocx.skill_match.match_skills", return_value=[]), \
                mock.patch("ocx.lessons.match_lessons", side_effect=slow_lessons):
            info, wall = self.apply(self.disk_machine())
        self.assertLess(wall, 0.5)
        self.assertFalse(finished.is_set())
        self.assertTrue(info["budget_exceeded"])
        self.assertEqual(info["skipped"], ["lessons"])
        self.assertEqual(info["lessons"], [])
        self.assertNotIn("error", info)
        self.assertNotIn("late lesson", self.prompt.read_text(encoding="utf-8"))

    def test_lessons_use_own_read_only_connection_in_worker(self) -> None:
        seen: list[sqlite3.Connection] = []
        import ocx.lessons as lessons_mod
        real = lessons_mod.match_lessons

        def spy(conn, **kwargs):
            seen.append(conn)
            return real(conn, **kwargs)

        machine = self.disk_machine()
        with mock.patch("ocx.skill_match.match_skills", return_value=[]), \
                mock.patch("ocx.lessons.match_lessons", side_effect=spy):
            info, _wall = self.apply(machine, budget_ms="5000")
        self.assertNotIn("error", info)
        self.assertEqual(len(info["lessons"]), 1)
        self.assertIsNot(seen[0], machine.connection)
        with self.assertRaises(sqlite3.ProgrammingError):
            seen[0].execute("SELECT 1")  # closed in the worker's finally block
        self.assertIn("Validate OAuth state nonce", self.prompt.read_text(encoding="utf-8"))

    def test_in_memory_database_matches_on_caller_thread(self) -> None:
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        machine = mock.Mock(db_path=Path(":memory:"), connection=conn)
        with mock.patch("ocx.skill_match.match_skills", return_value=[]):
            info, _wall = self.apply(machine, budget_ms="5000")
        self.assertNotIn("error", info)
        self.assertEqual(info["lessons"], [])
        self.assertFalse(info["budget_exceeded"])


class AutoMwReviewCleanHelperTests(unittest.TestCase):
    def test_review_helper_fails_open_and_skips_without_blockers(self) -> None:
        task = mock.Mock(project="p", task_id="t")
        no_blockers = mock.Mock(blockers=())
        self.assertIsNone(ocx_cli._apply_auto_mw_on_review(mock.Mock(), task, no_blockers))
        report = mock.Mock(blockers=("x",))
        with mock.patch("ocx.lessons.mine_repeated_blockers", side_effect=RuntimeError("mine fail")), \
                mock.patch.object(ocx_cli, "record_diagnostic") as diag:
            self.assertIsNone(ocx_cli._apply_auto_mw_on_review(mock.Mock(), task, report))
        self.assertEqual(diag.call_args.args[0], "auto_mw_review_error")

    def test_clean_helper_fails_open(self) -> None:
        machine = mock.Mock()
        machine.connection.execute.side_effect = sqlite3.OperationalError("no table")
        archived = mock.Mock(project="p", task_id="t", executor="claude", review_rounds=0)
        with mock.patch.object(ocx_cli, "record_diagnostic") as diag:
            self.assertFalse(ocx_cli._apply_auto_mw_on_clean(machine, archived))
        self.assertEqual(diag.call_args.args[0], "auto_mw_clean_error")


class AutoMwClosedLoopTests(unittest.TestCase):
    def test_cut_review_clean_closed_loop_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = _init_repo(root, "loop-repo")
            db, st = root / "ocx.db", root / "state.json"
            config = root / "config.json"
            config.write_text("{}", encoding="utf-8")
            # One prior task already hit the same blocker; the new review makes it repeat.
            with TaskStateMachine(db, st) as sm:
                save_critic_review(sm.connection, _blocker_report("loop-repo", "prior", "b" * 40, "2026-12-06T00:00:00Z"))
                sm.connection.commit()

            code, out, err = _run_cli(
                ["--db", str(db), "--state-out", str(st), "cut", "t-loop", "--repo", str(repo),
                 "--goal", "Fix OAuth PKCE token validation", "--allow", "src/app.py", "--json"],
                unset_auto_mw=True,
            )
            self.assertEqual(code, 0, err)
            cut_payload = json.loads(out)
            self.assertIn("auto_mw", cut_payload)
            worktree = Path(cut_payload["task"]["worktree"])
            (worktree / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(worktree, "add", ".")
            _git(worktree, "commit", "-m", "change")
            with TaskStateMachine(db, st) as sm:
                sm.transition_task("loop-repo", "t-loop", "running", source="test")

            response = {
                # CLI review is strict by default (coverage + opposite vendor), like MCP and loop.
                "verdict": "changes_requested", "summary": "Checked", "notes": [], "reviewed_files": ["src/app.py"],
                "blockers": [{
                    "category": "security", "file_path": "src/app.py", "line_number": 1,
                    "title": "Validate OAuth state nonce before redirect",
                    "detail": "d", "suggested_fix": "Check the nonce.",
                }],
            }

            def fake_critic(task, **kwargs):
                def runner(command, **_run_kwargs):
                    return subprocess.CompletedProcess(command, 0, json.dumps(response), "")
                return run_critic_review(task, runner=runner, load_base_rules=False, **kwargs)

            code, _, err = _run_cli(
                ["--db", str(db), "--state-out", str(st), "verify", "t-loop", "--project", "loop-repo",
                 "--config-path", str(config), "--json"], unset_auto_mw=True,
            )  # Stage 1 must pass on the current HEAD before review
            self.assertEqual(code, 0, err)
            with mock.patch("ocx.cli.run_critic_review", side_effect=fake_critic):
                code, out, err = _run_cli(
                    ["--db", str(db), "--state-out", str(st), "review", "t-loop", "--project", "loop-repo",
                     "--config-path", str(config), "--json"],
                    unset_auto_mw=True,
                )
            review_payload = json.loads(out)
            self.assertEqual(review_payload["report"]["verdict"], "changes_requested", err)
            self.assertEqual(review_payload["auto_mw"], {"enabled": True, "mined_proposals": 1})
            with sqlite3.connect(db) as conn:
                statuses = [r[0] for r in conn.execute("SELECT status FROM lessons").fetchall()]
            self.assertEqual(statuses, ["proposed"])

            code, out, err = _run_cli(
                ["--db", str(db), "--state-out", str(st), "clean", "t-loop", "--project", "loop-repo",
                 "--force", "--json"],
                unset_auto_mw=True,
            )
            self.assertEqual(code, 0, err)
            with TaskStateMachine(db, st) as sm:
                row = sm.connection.execute(
                    "SELECT routing_reason FROM task_routing WHERE project = 'loop-repo' AND task_id = 't-loop'"
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(str(row[0]).count("outcome=archived"), 1)
                archived = sm.get_task("loop-repo", "t-loop")
                # Idempotent: a second recording does not duplicate the outcome note.
                self.assertTrue(ocx_cli._apply_auto_mw_on_clean(sm, archived))
                row2 = sm.connection.execute(
                    "SELECT routing_reason FROM task_routing WHERE project = 'loop-repo' AND task_id = 't-loop'"
                ).fetchone()
                self.assertEqual(str(row2[0]).count("outcome=archived"), 1)


if __name__ == "__main__":
    unittest.main()
