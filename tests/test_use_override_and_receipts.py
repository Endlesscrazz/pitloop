"""`pitloop use` override, real executed-model receipts, and planner return pings."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ocx import cli, mcp_server
from datetime import datetime, timedelta, timezone

from ocx.active_override import (
    ActiveOverride,
    build_override_from_args,
    clear_active_override,
    default_override_path,
    load_active_override,
    parse_ttl,
    save_active_override,
)
from ocx.adapters import ClaudeAdapter, build_worker_env
from ocx.backends import ExecutorPoolBackend
from ocx.config import SETTINGS
from ocx.contracts import TaskContract
from ocx.critic import resolve_executed_model_id, run_critic_review
from ocx.schema import CriticReport, OcxConfig
from ocx.sandbox_browser import attach_sandbox_browser_note
from ocx.hooks import HookAction, notify_planner_pane, process_codex_notify, process_hook_stdin
from tests._isolation import verified_runner
from tests.test_critic import managed_task, response_payload
from tests.test_mcp_server import McpTestCase
from tests.test_phase3_cli import _git, _make_repo

REAL_MODEL = "gpt-6.2-astra"
# CLI review is strict by default: the fake critic reports covering the one changed file.
APPROVE = json.dumps(response_payload(reviewed_files=["src/app.py"]))


class HermeticCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.override_path = self.root / "active-override.json"
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.root),
            "OCX_MODELS_PATH": str(self.root / "models.toml"),
            "OCX_CONFIG_PATH": str(self.root / "config.json"),
            "OCX_ACTIVE_OVERRIDE_PATH": str(self.override_path),
            "OCX_DISABLE_PLANNER_NOTIFY": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        for name in ("HERDR_PANE_ID", "HERDR_SESSION", "OCX_PLANNER_PANE", "OCX_PLANNER_SESSION"):
            os.environ.pop(name, None)

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()


class ActiveOverrideTests(HermeticCase):
    def test_default_path_honors_env_then_home(self) -> None:
        self.assertEqual(default_override_path(), self.override_path)
        with mock.patch.dict(os.environ, {"OCX_ACTIVE_OVERRIDE_PATH": ""}):
            self.assertEqual(default_override_path(), self.root / ".cache" / "ocx" / "active-override.json")

    def test_model_target_infers_harness_for_both_roles(self) -> None:
        override = build_override_from_args("gpt-6.1-sol")
        self.assertEqual(
            (override.executor, override.reviewer, override.executor_model, override.reviewer_model, override.allow_same_family),
            ("codex", "codex", "gpt-6.1-sol", "gpt-6.1-sol", True),
        )

    def test_harness_target_and_split(self) -> None:
        agy = build_override_from_args("agy")
        self.assertEqual((agy.executor, agy.reviewer, agy.executor_model, agy.allow_same_family), ("agy", "agy", None, True))
        split = build_override_from_args(executor="codex", reviewer="agy")
        self.assertEqual((split.executor, split.reviewer, split.allow_same_family), ("codex", "agy", False))
        only_model = build_override_from_args(model="opus")
        self.assertEqual((only_model.executor, only_model.reviewer, only_model.executor_model), ("claude", "claude", "opus"))

    def test_invalid_inputs_raise(self) -> None:
        for kwargs in ({}, {"target": "mystery-model"}, {"model": "mystery-model"}, {"executor": "nope"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                build_override_from_args(**kwargs)

    def test_unknown_model_with_explicit_role_is_accepted(self) -> None:
        override = build_override_from_args("mystery-model", reviewer="codex")
        self.assertEqual((override.executor, override.reviewer, override.reviewer_model), (None, "codex", "mystery-model"))

    def test_save_load_clear_and_fail_open(self) -> None:
        self.assertIsNone(load_active_override())
        saved = save_active_override(build_override_from_args("codex"))
        self.assertEqual(saved, self.override_path)
        loaded = load_active_override()
        self.assertEqual(loaded.executor, "codex")
        self.assertTrue(loaded.updated_at)
        self.assertTrue(clear_active_override())
        self.assertFalse(clear_active_override())
        self.override_path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(load_active_override())
        self.override_path.write_text("[1]", encoding="utf-8")
        self.assertIsNone(load_active_override())

    def test_cli_use_set_split_status_reset(self) -> None:
        path = str(self.override_path)
        code, out, err = self.run_cli(["use", "gpt-6.1-sol", "--override-path", path, "--json"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)["active_override"]
        self.assertEqual(
            (data["executor"], data["reviewer"], data["executor_model"], data["reviewer_model"], data["allow_same_family"]),
            ("codex", "codex", "gpt-6.1-sol", "gpt-6.1-sol", True),
        )
        self.assertEqual(load_active_override().executor, "codex")

        self.assertEqual(self.run_cli(["use", "agy", "--override-path", path])[0], 0)
        self.assertEqual((load_active_override().executor, load_active_override().reviewer), ("agy", "agy"))

        self.assertEqual(self.run_cli(["use", "--executor", "codex", "--reviewer", "agy", "--override-path", path])[0], 0)
        split = load_active_override()
        self.assertEqual((split.executor, split.reviewer, split.allow_same_family), ("codex", "agy", False))

        code, out, _ = self.run_cli(["use", "--status", "--override-path", path])
        self.assertIn("executor=codex", out)
        self.assertIn("reviewer=agy", out)

        code, out, _ = self.run_cli(["use", "--reset", "--override-path", path, "--json"])
        self.assertEqual(code, 0)
        self.assertIsNone(json.loads(out)["active_override"])
        self.assertIsNone(load_active_override())

    def test_pitloop_override_path_name_is_honored_and_conflict_refuses(self) -> None:
        new_path = self.root / "pitloop-override.json"
        with mock.patch.dict(os.environ):
            os.environ.pop("OCX_ACTIVE_OVERRIDE_PATH")
            os.environ["PITLOOP_ACTIVE_OVERRIDE_PATH"] = str(new_path)
            code, _, err = self.run_cli(["use", "codex"])
            self.assertEqual(code, 0, err)
            self.assertTrue(new_path.is_file())
            self.assertFalse(self.override_path.exists())
        # Equal values under both names are accepted (the legacy name only warns).
        with mock.patch.dict(os.environ, {"PITLOOP_ACTIVE_OVERRIDE_PATH": str(self.override_path)}):
            code, _, err = self.run_cli(["use", "agy"])
            self.assertEqual(code, 0, err)
            self.assertTrue(self.override_path.is_file())
        # Different values refuse before anything is written.
        self.override_path.unlink()
        with mock.patch.dict(os.environ, {"PITLOOP_ACTIVE_OVERRIDE_PATH": str(new_path)}):
            code, out, err = self.run_cli(["use", "codex", "--reset"])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("PITLOOP_ACTIVE_OVERRIDE_PATH", err)
        self.assertIn("OCX_ACTIVE_OVERRIDE_PATH", err)
        self.assertFalse(self.override_path.exists())

    def test_cli_use_rejects_bad_target(self) -> None:
        code, _, err = self.run_cli(["use", "mystery-model", "--override-path", str(self.override_path)])
        self.assertNotEqual(code, 0)
        self.assertFalse(self.override_path.exists())


class OverrideSafetyTests(HermeticCase):
    NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def test_parse_ttl(self) -> None:
        self.assertEqual(parse_ttl("30m"), timedelta(minutes=30))
        self.assertEqual(parse_ttl("12h"), timedelta(hours=12))
        self.assertEqual(parse_ttl(" 2D "), timedelta(days=2))
        self.assertEqual(parse_ttl(None), timedelta(hours=12))
        for never in ("0", "never", "NEVER", "0h"):
            self.assertIsNone(parse_ttl(never), never)
        for bad in ("", "5x", "abc", "-1h", "1.5h", "h"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_ttl(bad)

    def test_default_ttl_is_twelve_hours_and_never_clears_expiry(self) -> None:
        default = build_override_from_args("codex", now=self.NOW)
        self.assertEqual(datetime.fromisoformat(default.expires_at), self.NOW + timedelta(hours=12))
        self.assertIsNone(build_override_from_args("codex", ttl="never", now=self.NOW).expires_at)
        self.assertIsNone(build_override_from_args("codex", ttl="0", now=self.NOW).expires_at)

    def test_expired_override_loads_as_none(self) -> None:
        save_active_override(build_override_from_args("codex", ttl="1h", now=self.NOW))
        self.assertIsNotNone(load_active_override(now=self.NOW + timedelta(minutes=59)))
        self.assertIsNone(load_active_override(now=self.NOW + timedelta(hours=1)))
        self.assertIsNone(load_active_override(now=self.NOW + timedelta(days=3)))
        save_active_override(build_override_from_args("codex", ttl="never", now=self.NOW))
        self.assertIsNotNone(load_active_override(now=self.NOW + timedelta(days=3650)))
        data = json.loads(self.override_path.read_text(encoding="utf-8"))
        data["expires_at"] = "not-a-date"
        self.override_path.write_text(json.dumps(data), encoding="utf-8")
        self.assertIsNone(load_active_override())

    def test_scope_limits_where_the_override_applies(self) -> None:
        inside = self.root / "work" / "app"
        inside.mkdir(parents=True)
        outside = self.root / "other"
        outside.mkdir()
        save_active_override(build_override_from_args("codex", scope=str(self.root / "work")))
        self.assertEqual(load_active_override().scope, str(self.root / "work"))
        self.assertIsNotNone(load_active_override(for_path=inside))
        self.assertIsNotNone(load_active_override(for_path=self.root / "work"))
        self.assertIsNone(load_active_override(for_path=outside))
        self.assertIsNone(load_active_override(for_path=self.root / "work-sibling"))
        self.assertIsNotNone(load_active_override(), "no path means no filtering")

    def test_exclude_paths_block_unless_all_or_scoped_inside(self) -> None:
        blocked = self.root / "private" / "repo"
        blocked.mkdir(parents=True)
        free = self.root / "public"
        free.mkdir()
        excludes = [str(self.root / "private")]
        save_active_override(build_override_from_args("codex"))
        self.assertIsNone(load_active_override(for_path=blocked, exclude_paths=excludes))
        self.assertIsNone(load_active_override(for_path=self.root / "private", exclude_paths=excludes))
        self.assertIsNotNone(load_active_override(for_path=free, exclude_paths=excludes))
        self.assertIsNotNone(load_active_override(for_path=blocked, exclude_paths=[" ", ""]))
        save_active_override(build_override_from_args("codex", ignore_excludes=True))
        self.assertIsNotNone(load_active_override(for_path=blocked, exclude_paths=excludes))
        save_active_override(build_override_from_args("codex", scope=str(blocked)))
        self.assertIsNotNone(load_active_override(for_path=blocked, exclude_paths=excludes))
        save_active_override(build_override_from_args("codex", scope=str(self.root)))
        self.assertIsNone(load_active_override(for_path=blocked, exclude_paths=excludes))
        self.assertIsNotNone(load_active_override(for_path=free, exclude_paths=excludes))

    def test_cli_use_ttl_scope_all_and_status_text(self) -> None:
        path = str(self.override_path)
        scope = self.root / "area"
        scope.mkdir()
        code, out, err = self.run_cli(["use", "codex", "--ttl", "2d", "--scope", str(scope), "--all",
                                       "--override-path", path, "--json"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)["active_override"]
        self.assertEqual(data["scope"], str(scope))
        self.assertIs(data["ignore_excludes"], True)
        self.assertGreater(datetime.fromisoformat(data["expires_at"]), datetime.now(timezone.utc) + timedelta(days=1, hours=23))
        code, out, _ = self.run_cli(["use", "--status", "--override-path", path])
        self.assertIn("expires: ", out)
        self.assertNotIn("expires: never", out)
        self.assertIn("pitloop use --reset", out)
        self.assertEqual(self.run_cli(["use", "agy", "--ttl", "never", "--override-path", path])[0], 0)
        code, out, _ = self.run_cli(["use", "--status", "--override-path", path])
        self.assertIn("expires: never", out)
        default = self.run_cli(["use", "codex", "--override-path", path, "--json"])[1]
        stamp = datetime.fromisoformat(json.loads(default)["active_override"]["expires_at"])
        self.assertLess(stamp, datetime.now(timezone.utc) + timedelta(hours=12, minutes=1))
        before = self.override_path.read_text(encoding="utf-8")
        code, _, _ = self.run_cli(["use", "agy", "--ttl", "soon", "--override-path", path])
        self.assertNotEqual(code, 0)
        self.assertEqual(self.override_path.read_text(encoding="utf-8"), before)

    def test_expired_override_hides_from_status(self) -> None:
        path = str(self.override_path)
        self.run_cli(["use", "codex", "--override-path", path])
        data = json.loads(self.override_path.read_text(encoding="utf-8"))
        data["expires_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        self.override_path.write_text(json.dumps(data), encoding="utf-8")
        code, out, err = self.run_cli(["use", "--status", "--override-path", path])
        self.assertNotIn("Active override (status)", out)
        self.assertIn("No usable override", out)
        self.assertIn("expired", err)


class ResolveExecutedModelTests(HermeticCase):
    def test_explicit_model_wins(self) -> None:
        with mock.patch("ocx.profile_models.discover_installed_models", return_value={
            "codex": {"model": "discovered-model"},
        }):
            self.assertEqual(resolve_executed_model_id("codex", " gpt-x "), "gpt-x")
        self.assertEqual(resolve_executed_model_id(
            "codex", " gpt-x ", cli_output=f"model: {REAL_MODEL}",
        ), REAL_MODEL)
        self.assertEqual(resolve_executed_model_id(
            "codex", " gpt-x ", observed_model=REAL_MODEL,
        ), REAL_MODEL)

    def test_header_in_cli_output(self) -> None:
        output = f"OpenAI Codex\n--------\nmodel: {REAL_MODEL}\nsandbox: read-only\n"
        self.assertEqual(resolve_executed_model_id("codex", "auto", cli_output=output), REAL_MODEL)

    def test_discovery_from_harness_settings(self) -> None:
        (self.root / ".codex").mkdir()
        (self.root / ".codex" / "config.toml").write_text(f'model = "{REAL_MODEL}"\n', encoding="utf-8")
        self.assertEqual(resolve_executed_model_id("codex", None, home_dir=self.root), REAL_MODEL)
        self.assertEqual(resolve_executed_model_id("claude", "auto", home_dir=self.root), "auto")

    def test_discovery_failure_is_fail_open(self) -> None:
        with mock.patch("ocx.profile_models.discover_installed_models", side_effect=RuntimeError("boom")):
            self.assertEqual(resolve_executed_model_id("codex", "auto"), "auto")

    def _review(self, runner: mock.Mock, model: str | None = "auto"):
        return run_critic_review(
            managed_task(), base_sha="base", head_sha="head", diff_text="+changed",
            round_num=1, reviewer="codex", model=model, runner=runner, load_base_rules=False,
        )

    def test_auto_review_omits_model_flag_but_records_real_model(self) -> None:
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, APPROVE, f"model: {REAL_MODEL}\n"))
        report = self._review(runner)
        self.assertNotIn("--model", runner.call_args[0][0])
        self.assertEqual(report.verdict, "approve")
        self.assertEqual(report.model, REAL_MODEL)

    def test_auto_review_falls_back_to_discovery_then_auto(self) -> None:
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, APPROVE, ""))
        self.assertEqual(self._review(runner).model, "auto")
        (self.root / ".codex").mkdir()
        (self.root / ".codex" / "config.toml").write_text(f'model = "{REAL_MODEL}"\n', encoding="utf-8")
        self.assertEqual(self._review(runner).model, REAL_MODEL)

    def test_fallback_retry_resolves_against_retry_output(self) -> None:
        runner = mock.Mock(side_effect=[
            subprocess.CompletedProcess([], 1, "", "unknown model gpt-next"),
            subprocess.CompletedProcess([], 0, APPROVE, "model: native-default\n"),
        ])
        report = self._review(runner, model="gpt-next")
        self.assertIn("--model", runner.call_args_list[0][0][0])
        self.assertNotIn("--model", runner.call_args_list[1][0][0])
        self.assertEqual(report.model, "native-default")


class CliFlowCase(HermeticCase):
    """Cut a Tier 2 claude task, commit a change, and pass Stage 1."""

    def setUp(self) -> None:
        super().setUp()
        self.repo = _make_repo(self.root)
        self.db = str(self.root / "ocx.db")
        self.state = str(self.root / "state.json")
        self.base = ["--db", self.db, "--state-out", self.state]

    def cli(self, *argv: str) -> tuple[int, str, str]:
        return self.run_cli([*self.base, *argv])

    def cut(self, task_id: str, *extra: str) -> dict:
        code, out, err = self.cli(
            "cut", task_id, "--repo", str(self.repo), "--goal", "Refactor", "--base", "main",
            "--tier", "2", "--json", *extra,
        )
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def verified_task(self, task_id: str = "feat-x") -> Path:
        data = self.cut(task_id, "--executor", "claude")
        wt = Path(data["task"]["worktree"])
        (wt / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        _git(wt, "add", "src/app.py")
        _git(wt, "commit", "-m", "refactor")
        code, _, err = self.cli("verify", task_id)
        self.assertEqual(code, 0, err)
        return wt

    def review(self, *extra: str, stderr: str = "", stdout: str = APPROVE) -> tuple[int, dict, list[list[str]]]:
        """Run `pitloop review` with only the critic CLI faked; git runs for real."""
        real_run = subprocess.run
        critic_commands: list[list[str]] = []

        def fake_run(command, *args, **kwargs):
            if command and command[0] == "git":
                return real_run(command, *args, **kwargs)
            critic_commands.append(list(command))
            return subprocess.CompletedProcess(command, 0, stdout, stderr)

        with mock.patch("ocx.critic.subprocess.run", side_effect=fake_run):
            code, out, err = self.cli("review", "feat-x", "--json", *extra)
        return code, json.loads(out) if out.strip() else {"stderr": err}, critic_commands

    def seed_empty_state(self) -> None:
        """Give `status` a snapshot to read so it never syncs from the host's live state."""
        Path(self.state).write_text(json.dumps({"tasks": [], "goals": []}), encoding="utf-8")

    def receipt(self, data: dict) -> dict:
        return json.loads(Path(data["receipt_path"]).read_text(encoding="utf-8"))


class OverrideScopeWiringTests(CliFlowCase):
    def write_excludes(self, *paths: Path) -> None:
        (self.root / "config.json").write_text(
            json.dumps({"override": {"exclude_paths": [str(p) for p in paths]}}), encoding="utf-8")

    def test_cut_honors_scope_excludes_all_and_expiry(self) -> None:
        save_active_override(build_override_from_args("codex"))
        self.assertEqual(self.cut("t-on")["task"]["executor"], "codex")
        self.write_excludes(self.repo)
        self.assertNotEqual(self.cut("t-excluded")["task"]["executor"], "codex")
        save_active_override(build_override_from_args("codex", ignore_excludes=True))
        self.assertEqual(self.cut("t-all")["task"]["executor"], "codex")
        self.write_excludes()
        save_active_override(build_override_from_args("codex", scope=str(self.root / "elsewhere")))
        self.assertNotEqual(self.cut("t-scope-out")["task"]["executor"], "codex")
        save_active_override(build_override_from_args("codex", scope=str(self.repo)))
        self.assertEqual(self.cut("t-scope-in")["task"]["executor"], "codex")
        save_active_override(build_override_from_args("codex"))
        data = json.loads(self.override_path.read_text(encoding="utf-8"))
        data["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.override_path.write_text(json.dumps(data), encoding="utf-8")
        self.assertNotEqual(self.cut("t-expired")["task"]["executor"], "codex")

    def test_run_and_review_ignore_excluded_repo(self) -> None:
        self.verified_task()
        save_active_override(build_override_from_args("codex"))
        self.write_excludes(self.repo)
        code, out, err = self.cli("run", "feat-x", "--dry-run", "--json")
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertEqual(plan["executor"], "claude")
        self.assertNotIn("active_override", plan)
        code, out, err = self.cli("review", "feat-x", "--dry-run", "--json")
        self.assertEqual(code, 0, err)
        self.assertNotIn("active_override", json.loads(out))

    def test_mcp_style_load_uses_config_excludes(self) -> None:
        from ocx.config import load_config

        self.write_excludes(self.repo)
        excludes = load_config(self.root / "config.json").override.exclude_paths
        save_active_override(build_override_from_args("codex"))
        self.assertIsNone(load_active_override(for_path=self.repo, exclude_paths=excludes))
        self.assertIsNotNone(load_active_override(for_path=self.root / "free", exclude_paths=excludes))


class OverrideVisibilityTests(CliFlowCase):
    def human_review(self) -> tuple[int, str, str]:
        real_run = subprocess.run

        def fake_run(command, *args, **kwargs):
            if command and command[0] == "git":
                return real_run(command, *args, **kwargs)
            return subprocess.CompletedProcess(command, 0, APPROVE, "")

        with mock.patch("ocx.critic.subprocess.run", side_effect=fake_run):
            return self.cli("review", "feat-x")

    def test_run_prints_and_returns_override_summary(self) -> None:
        self.cut("t-vis", "--executor", "claude")
        save_active_override(build_override_from_args("agy"))
        code, out, err = self.cli("run", "t-vis", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("override active: executor=agy reviewer=agy", out)
        code, out, _ = self.cli("run", "t-vis", "--dry-run", "--json")
        self.assertIn("executor=agy", json.loads(out)["active_override"])
        # An active override forces the role: a conflicting --executor is ignored (with a notice).
        code, out, err = self.cli("run", "t-vis", "--dry-run", "--executor", "codex")
        self.assertIn("override active", out)
        self.assertIn("executor=agy", out)
        self.assertIn("pass --ignore-override to bypass", err)
        code, out, _ = self.cli("run", "t-vis", "--dry-run", "--json", "--executor", "codex", "--ignore-override")
        self.assertNotIn("active_override", json.loads(out))
        self.assertEqual(json.loads(out)["executor"], "codex")

    def test_review_prints_and_records_override_summary(self) -> None:
        self.verified_task()
        save_active_override(build_override_from_args("claude"))
        code, out, err = self.human_review()
        self.assertEqual(code, 0, err)
        self.assertIn("override active: executor=claude reviewer=claude", out)
        self.assertIn("Review R1 APPROVE", out)

    def test_review_json_and_receipt_carry_override_summary(self) -> None:
        self.verified_task()
        save_active_override(build_override_from_args("claude"))
        code, data, _ = self.review()
        self.assertEqual(code, 0, data)
        self.assertIn("reviewer=claude", data["active_override"])
        self.assertEqual(self.receipt(data)["review"]["active_override"], data["active_override"])

    def test_review_without_override_has_no_marker(self) -> None:
        self.verified_task()
        code, data, _ = self.review("--reviewer", "codex")
        self.assertNotIn("active_override", data)
        self.assertNotIn("active_override", self.receipt(data)["review"])

    def test_list_header_keeps_json_shape(self) -> None:
        self.cut("t-list", "--executor", "claude")
        save_active_override(build_override_from_args("codex"))
        code, out, _ = self.cli("list")
        first = out.splitlines()[0]
        self.assertTrue(first.startswith("override active: executor=codex reviewer=codex same-family-ok (expires "), first)
        self.assertIn("t-list", out)
        code, out, _ = self.cli("list", "--json")
        rows = json.loads(out)
        self.assertIsInstance(rows, list)
        self.assertEqual(rows[0]["task_id"], "t-list")
        (self.root / "config.json").write_text(json.dumps({"override": {"exclude_paths": [str(Path.cwd())]}}), encoding="utf-8")
        code, out, _ = self.cli("list")
        self.assertNotIn("override active", out)

    def test_status_banner_shows_expiry(self) -> None:
        self.seed_empty_state()
        save_active_override(build_override_from_args("codex", ttl="never"))
        code, out, _ = self.cli("status")
        self.assertEqual(out.splitlines()[0], "Active override: executor=codex reviewer=codex same-family-ok (expires never)")
        self.assertIn("No active tasks", out)


class PriorityOrderTests(CliFlowCase):
    def test_cut_prefers_flag_over_override_over_default(self) -> None:
        save_active_override(build_override_from_args("gpt-6.1-sol"))
        from_override = self.cut("t-override")
        self.assertEqual(from_override["task"]["executor"], "codex")
        self.assertEqual(from_override["task"]["model"], "gpt-6.1-sol")
        forced = self.cut("t-forced", "--executor", "claude")
        self.assertEqual(forced["task"]["executor"], "codex")
        explicit = self.cut("t-explicit", "--executor", "claude", "--ignore-override")
        self.assertEqual(explicit["task"]["executor"], "claude")
        explicit_model = self.cut("t-model", "--model", "opus", "--ignore-override")
        self.assertEqual(explicit_model["task"]["executor"], "claude")
        clear_active_override()
        plain = self.cut("t-plain", "--executor", "codex")
        self.assertEqual(plain["task"]["executor"], "codex")

    def test_run_dry_run_prefers_flag_over_override(self) -> None:
        self.cut("t-run", "--executor", "claude")
        save_active_override(build_override_from_args("agy"))
        code, out, err = self.cli("run", "t-run", "--dry-run", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["executor"], "agy")
        code, out, err = self.cli("run", "t-run", "--dry-run", "--json", "--executor", "codex")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["executor"], "agy")
        code, out, err = self.cli("run", "t-run", "--dry-run", "--json", "--executor", "codex", "--ignore-override")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["executor"], "codex")
        code, out, err = self.cli("run", "t-run", "--dry-run", "--json", "--model", "claude-sonnet-5-5", "--ignore-override")
        self.assertEqual(json.loads(out)["executor"], "claude")

    def test_review_dry_run_prefers_flag_over_override(self) -> None:
        self.verified_task()
        save_active_override(build_override_from_args(reviewer="codex", model="gpt-override"))
        code, out, err = self.cli("review", "feat-x", "--dry-run", "--json")
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertEqual((plan["reviewer"], plan["model"]), ("codex", "gpt-override"))
        code, out, err = self.cli("review", "feat-x", "--dry-run", "--json", "--model", "gpt-explicit")
        plan = json.loads(out)
        self.assertEqual((plan["reviewer"], plan["model"]), ("codex", "gpt-explicit"))
        code, out, err = self.cli("review", "feat-x", "--dry-run", "--json", "--reviewer", "agy")
        self.assertEqual(json.loads(out)["reviewer"], "codex")
        code, out, err = self.cli("review", "feat-x", "--dry-run", "--json", "--reviewer", "agy", "--ignore-override")
        self.assertEqual(json.loads(out)["reviewer"], "agy")

    def test_status_reports_active_override(self) -> None:
        self.seed_empty_state()
        code, out, _ = self.cli("status", "--json")
        self.assertNotIn("active_override", json.loads(out))
        save_active_override(build_override_from_args("codex"))
        code, out, _ = self.cli("status", "--json")
        self.assertEqual(json.loads(out)["active_override"]["executor"], "codex")
        code, out, _ = self.cli("status")
        self.assertIn("Active override: executor=codex", out)


class ReceiptTests(CliFlowCase):
    def test_auto_model_records_real_id_from_stdout_header(self) -> None:
        self.verified_task()
        code, data, run = self.review("--reviewer", "codex", "--model", "auto", stderr=f"model: {REAL_MODEL}\n")
        self.assertEqual(code, 0, data)
        self.assertEqual(len(run), 1)
        self.assertNotIn("--model", run[0])
        self.assertEqual(data["report"]["model"], REAL_MODEL)
        self.assertEqual(self.receipt(data)["review"]["model"], REAL_MODEL)

    def test_auto_model_records_discovered_id(self) -> None:
        self.verified_task()
        (self.root / ".codex").mkdir()
        (self.root / ".codex" / "config.toml").write_text(f'model = "{REAL_MODEL}"\n', encoding="utf-8")
        code, data, run = self.review("--reviewer", "codex", "--model", "auto")
        self.assertNotIn("--model", run[0])
        self.assertEqual(self.receipt(data)["review"]["model"], REAL_MODEL)
        rows = subprocess.run(
            ["sqlite3", self.db, "select model from critic_reviews"], capture_output=True, text=True,
        )
        if rows.returncode == 0:
            self.assertEqual(rows.stdout.strip(), REAL_MODEL)

    def test_same_family_override_logged_and_strict_still_refuses(self) -> None:
        self.verified_task()
        save_active_override(build_override_from_args("claude"))
        code, data, _ = self.review(stderr="model: claude-sonnet-5-5\n")
        self.assertEqual(code, 0, data)
        self.assertEqual(data["report"]["reviewer"], "claude")
        self.assertIs(self.receipt(data)["review"].get("same_family_override"), True)
        # The override is an explicit, recorded opt-out of the strict opposite-vendor default.
        self.assertEqual(self.receipt(data)["review"]["policy_opt_outs"], ["enforce_opposite_vendor"])
        self.assertIs(self.receipt(data)["review"]["enforce_opposite_vendor"], False)

        code, strict, run = self.review("--enforce-opposite-vendor", "--reviewer", "claude", "--round", "2",
                                        "--override", "strict gate re-check pass")
        self.assertEqual(code, 1)
        self.assertEqual(strict["report"]["verdict"], "error")
        self.assertIn("same-vendor critic refused", strict["report"]["summary"])
        self.assertEqual(run, [])

    def test_strict_refuses_when_override_supplies_the_reviewer(self) -> None:
        self.verified_task()
        save_active_override(build_override_from_args("claude"))
        code, strict, run = self.review("--enforce-opposite-vendor")
        self.assertEqual(code, 1)
        self.assertIn("same-vendor critic refused", strict["report"]["summary"])
        self.assertNotIn("same_family_override", self.receipt(strict)["review"])
        self.assertEqual(run, [])

    def test_opposite_family_review_has_no_override_flag(self) -> None:
        self.verified_task()
        save_active_override(build_override_from_args(reviewer="codex"))
        code, data, _ = self.review()
        self.assertEqual(code, 0, data)
        self.assertNotIn("same_family_override", self.receipt(data)["review"])


class ExplicitHarnessKeepsOverrideModelTests(CliFlowCase):
    def setUp(self) -> None:
        super().setUp()
        save_active_override(build_override_from_args("gpt-6.1-sol"))

    def test_cut_applies_override_model_to_matching_explicit_executor(self) -> None:
        matching = self.cut("t-match", "--executor", "codex")
        self.assertEqual((matching["task"]["executor"], matching["task"]["model"]), ("codex", "gpt-6.1-sol"))
        other = self.cut("t-other", "--executor", "claude", "--ignore-override")
        self.assertNotEqual(other["task"]["model"], "gpt-6.1-sol")
        explicit = self.cut("t-explicit", "--executor", "codex", "--model", "gpt-explicit")
        self.assertEqual(explicit["task"]["model"], "gpt-explicit")

    def test_run_applies_override_model_to_matching_explicit_executor(self) -> None:
        self.cut("t-run", "--executor", "claude")
        code, out, err = self.cli("run", "t-run", "--dry-run", "--json", "--executor", "codex")
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertEqual((plan["executor"], plan["model"]), ("codex", "gpt-6.1-sol"))
        code, out, _ = self.cli("run", "t-run", "--dry-run", "--json", "--executor", "codex", "--model", "gpt-explicit")
        self.assertEqual(json.loads(out)["model"], "gpt-explicit")
        code, out, _ = self.cli("run", "t-run", "--dry-run", "--json", "--executor", "claude", "--ignore-override")
        self.assertNotEqual(json.loads(out)["model"], "gpt-6.1-sol")

    def test_review_applies_override_model_to_matching_explicit_reviewer(self) -> None:
        self.verified_task()
        code, out, err = self.cli("review", "feat-x", "--dry-run", "--json", "--reviewer", "codex")
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertEqual((plan["reviewer"], plan["model"]), ("codex", "gpt-6.1-sol"))
        code, out, _ = self.cli("review", "feat-x", "--dry-run", "--json", "--reviewer", "agy", "--ignore-override")
        self.assertNotEqual(json.loads(out)["model"], "gpt-6.1-sol")
        code, out, _ = self.cli("review", "feat-x", "--dry-run", "--json", "--reviewer", "codex", "--model", "gpt-explicit")
        self.assertEqual(json.loads(out)["model"], "gpt-explicit")


class AliasBeatsOverrideTests(CliFlowCase):
    """A model-carrying alias such as "sonnet" is an explicit model choice and beats `pitloop use opus`."""

    OPUS = "claude-opus-5-5"

    def setUp(self) -> None:
        super().setUp()
        save_active_override(build_override_from_args("opus"))

    def test_override_role_model_skips_aliases_but_keeps_canonical_names(self) -> None:
        from ocx.active_override import override_role_model

        override = load_active_override()
        self.assertEqual(override_role_model(override, "executor", "claude"), "opus")
        self.assertEqual(override_role_model(override, "reviewer", "claude"), "opus")
        for alias in ("sonnet", "opus", "haiku"):
            self.assertIsNone(override_role_model(override, "executor", alias), alias)
            self.assertIsNone(override_role_model(override, "reviewer", alias), alias)

    def test_cut_alias_executor_wins(self) -> None:
        alias = self.cut("t-alias", "--executor", "sonnet")["task"]
        self.assertNotEqual(alias["model"], self.OPUS)
        self.assertNotEqual(alias["model"], "opus")
        canonical = self.cut("t-canonical", "--executor", "claude")["task"]
        self.assertEqual(canonical["model"], self.OPUS)

    def test_run_alias_executor_wins(self) -> None:
        self.cut("t-run", "--executor", "claude")
        code, out, err = self.cli("run", "t-run", "--dry-run", "--json", "--executor", "sonnet")
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertNotIn("opus", plan["model"])
        code, out, _ = self.cli("run", "t-run", "--dry-run", "--json", "--executor", "claude")
        self.assertEqual(json.loads(out)["model"], self.OPUS)

    def test_review_alias_reviewer_wins(self) -> None:
        self.verified_task()
        code, out, err = self.cli("review", "feat-x", "--dry-run", "--json", "--reviewer", "sonnet")
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertNotIn("opus", plan["model"])
        code, out, _ = self.cli("review", "feat-x", "--dry-run", "--json", "--reviewer", "claude")
        self.assertEqual(json.loads(out)["model"], self.OPUS)


class McpOverrideTests(McpTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.override_path = self.tmp / "override.json"
        env = mock.patch.dict(os.environ, {
            "OCX_ACTIVE_OVERRIDE_PATH": str(self.override_path), "HOME": str(self.tmp),
        })
        env.start()
        self.addCleanup(env.stop)

    def test_dispatch_dry_run_uses_override_unless_arg_given(self) -> None:
        save_active_override(build_override_from_args("gpt-6.1-sol"))
        repo = self.make_repo()
        payload = self.dispatch_task(repo, "mcp-override", executor="auto", dry_run=True)
        self.assertEqual(payload["route"]["executor"], "codex")
        self.assertEqual(payload["route"]["model"], "gpt-6.1-sol")
        forced = self.dispatch_task(repo, "mcp-forced", executor="claude", dry_run=True)
        self.assertEqual(forced["route"]["executor"], "codex")
        explicit = self.dispatch_task(repo, "mcp-explicit", executor="claude", dry_run=True, ignore_override=True)
        self.assertEqual(explicit["route"]["executor"], "claude")
        by_model = self.dispatch_task(
            repo, "mcp-model", executor="auto", model="opus", dry_run=True, ignore_override=True,
        )
        self.assertEqual(by_model["route"]["executor"], "claude")

    def test_gate_review_uses_override_reviewer_unless_arg_given(self) -> None:
        repo = self.make_repo()
        task = self.dispatch_task(repo)["task"]
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        save_active_override(build_override_from_args(reviewer="codex", model="gpt-override"))

        def fake_critic(t, **kwargs):
            return CriticReport(
                project=t.project, task_id=t.task_id, round_num=kwargs["round_num"],
                reviewer=kwargs["reviewer"], model=kwargs["model"] or "auto",
                base_sha=kwargs["base_sha"], head_sha=kwargs["head_sha"],
                verdict="approve", blockers=(), notes=(), summary="ok",
                duration_sec=0.1, created_at="2026-01-01T00:00:00Z",
            )

        with mock.patch.object(mcp_server, "run_critic_review", side_effect=fake_critic) as critic:
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        self.assertEqual(critic.call_args.kwargs["reviewer"], "codex")
        self.assertEqual(critic.call_args.kwargs["model"], "gpt-override")
        self.assertIs(critic.call_args.kwargs["enforce_opposite_vendor"], True)

    def test_gate_explicit_reviewer_and_model_beat_override(self) -> None:
        repo = self.make_repo()
        task = self.dispatch_task(repo)["task"]
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        save_active_override(build_override_from_args(reviewer="codex", model="gpt-override"))

        def fake_critic(t, **kwargs):
            return CriticReport(
                project=t.project, task_id=t.task_id, round_num=kwargs["round_num"],
                reviewer=kwargs["reviewer"], model=kwargs["model"] or "auto",
                base_sha=kwargs["base_sha"], head_sha=kwargs["head_sha"],
                verdict="approve", blockers=(), notes=(), summary="ok",
                duration_sec=0.1, created_at="2026-01-01T00:00:00Z",
            )

        with mock.patch.object(mcp_server, "run_critic_review", side_effect=fake_critic) as critic:
            self.call("pitloop_gate", {"task_id": "task-one", "run_review": True, "ignore_override": True,
                                       "reviewer": "agy", "model": "gemini-explicit"})
        self.assertEqual(critic.call_args.kwargs["reviewer"], "agy")
        self.assertEqual(critic.call_args.kwargs["model"], "gemini-explicit")

    def test_dispatch_explicit_executor_keeps_override_model(self) -> None:
        save_active_override(build_override_from_args("gpt-6.1-sol"))
        repo = self.make_repo()
        real = self.dispatch_task(repo, "mcp-real", executor="codex")
        self.assertEqual(real["task"]["model"], "gpt-6.1-sol")
        other = self.dispatch_task(repo, "mcp-other", executor="claude", ignore_override=True)
        self.assertNotEqual(other["task"]["model"], "gpt-6.1-sol")
        explicit = self.dispatch_task(repo, "mcp-explicit", executor="codex", model="gpt-explicit")
        self.assertEqual(explicit["task"]["model"], "gpt-explicit")

    def test_dispatch_explicit_alias_model_beats_override_model(self) -> None:
        save_active_override(build_override_from_args("opus"))
        repo = self.make_repo()
        # The MCP schema only accepts canonical executors, so the alias arrives as the model arg.
        alias = self.dispatch_task(repo, "mcp-alias", executor="claude", model="sonnet")
        self.assertNotIn("opus", alias["task"]["model"] or "")
        canonical = self.dispatch_task(repo, "mcp-canonical", executor="claude")
        self.assertEqual(canonical["task"]["model"], "claude-opus-5-5")

    def test_gate_explicit_reviewer_keeps_override_model(self) -> None:
        repo = self.make_repo()
        task = self.dispatch_task(repo)["task"]
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        save_active_override(build_override_from_args(reviewer="codex", model="gpt-override"))

        def fake_critic(t, **kwargs):
            return CriticReport(
                project=t.project, task_id=t.task_id, round_num=kwargs["round_num"],
                reviewer=kwargs["reviewer"], model=kwargs["model"] or "auto",
                base_sha=kwargs["base_sha"], head_sha=kwargs["head_sha"],
                verdict="approve", blockers=(), notes=(), summary="ok",
                duration_sec=0.1, created_at="2026-01-01T00:00:00Z",
            )

        with mock.patch.object(mcp_server, "run_critic_review", side_effect=fake_critic) as critic:
            self.call("pitloop_gate", {"task_id": "task-one", "run_review": True, "reviewer": "codex"})
        self.assertEqual(critic.call_args.kwargs["reviewer"], "codex")
        self.assertEqual(critic.call_args.kwargs["model"], "gpt-override")

    def test_status_includes_active_override(self) -> None:
        payload, _ = self.call("pitloop_status", {"include_pool": False})
        self.assertNotIn("active_override", payload)
        save_active_override(build_override_from_args("agy"))
        payload, _ = self.call("pitloop_status", {"include_pool": False})
        self.assertEqual(payload["active_override"]["executor"], "agy")


class PlannerReturnTests(HermeticCase):
    ENV = {
        "OCX_ROLE": "executor", "OCX_PROJECT": "repo-alpha", "OCX_TASK_ID": "task-001",
        "HERDR_PANE_ID": "w1:p5", "OCX_PLANNER_PANE": "w9:p1", "OCX_PLANNER_SESSION": "demo-session",
    }
    STOP = json.dumps({"hook_event_name": "Stop"})

    def test_build_worker_env_propagates_return_address(self) -> None:
        contract = TaskContract(project="repo-alpha", task_id="t", repo_root="/r", goal="g", tier=2)
        env = build_worker_env(contract, base_env={"HERDR_PANE_ID": "w9:p1", "HERDR_SESSION": "demo-session"})
        self.assertEqual((env["OCX_PLANNER_PANE"], env["OCX_PLANNER_SESSION"]), ("w9:p1", "demo-session"))
        scrubbed = build_worker_env(contract, base_env={"HERDR_PANE_ID": "w9:p1", "HOME": "/h"}, scrub=True)
        self.assertNotIn("OCX_PLANNER_PANE", scrubbed)
        named = build_worker_env(contract, base_env={"HOME": "/h"}, scrub=True, planner_pane_id="w9:p1")
        self.assertEqual(named["OCX_PLANNER_PANE"], "w9:p1")
        explicit = build_worker_env(contract, base_env={}, planner_pane_id="w2:p1")
        self.assertEqual(explicit["OCX_PLANNER_PANE"], "w2:p1")
        self.assertNotIn("OCX_PLANNER_PANE", build_worker_env(contract, base_env={}))

    def test_inherited_planner_address_beats_local_pane(self) -> None:
        contract = TaskContract(project="repo-alpha", task_id="t", repo_root="/r", goal="g", tier=2)
        pool_env = {
            "OCX_PLANNER_PANE": "w9:p1", "OCX_PLANNER_SESSION": "demo-session",
            "HERDR_PANE_ID": "w2:p7", "HERDR_SESSION": "pool-session",
        }
        env = build_worker_env(contract, base_env=pool_env)
        self.assertEqual((env["OCX_PLANNER_PANE"], env["OCX_PLANNER_SESSION"]), ("w9:p1", "demo-session"))
        # Without an inherited address the local pane and session are used.
        local = build_worker_env(contract, base_env={"HERDR_PANE_ID": "w2:p7", "HERDR_SESSION": "pool-session"})
        self.assertEqual((local["OCX_PLANNER_PANE"], local["OCX_PLANNER_SESSION"]), ("w2:p7", "pool-session"))
        # A pane without an inherited session never borrows the local session.
        no_session = build_worker_env(contract, base_env={
            "OCX_PLANNER_PANE": "w9:p1", "HERDR_PANE_ID": "w2:p7", "HERDR_SESSION": "pool-session"})
        self.assertEqual(no_session["OCX_PLANNER_PANE"], "w9:p1")
        self.assertNotIn("OCX_PLANNER_SESSION", no_session)

    def test_restricted_launch_plan_keeps_inherited_planner(self) -> None:
        contract = TaskContract(project="repo-alpha", task_id="t", repo_root="/r", goal="g", tier=2)
        plan = ClaudeAdapter().build_launch_plan(contract, prompt_text="", base_env={
            "OCX_PLANNER_PANE": "w9:p1", "OCX_PLANNER_SESSION": "demo-session",
            "HERDR_PANE_ID": "w2:p7", "HERDR_SESSION": "pool-session", "HOME": "/h",
        }, restricted=True)
        self.assertEqual((plan.env["OCX_PLANNER_PANE"], plan.env["OCX_PLANNER_SESSION"]), ("w9:p1", "demo-session"))

    def test_pool_launch_forwards_planner_address_into_pane_command(self) -> None:
        from types import SimpleNamespace

        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        backend = ExecutorPoolBackend(
            tab_substr="executor", runner=runner,
            ocx_argv_builder=lambda pane: ["pitloop", "run", "task-1", "--executor", "claude"],
        )
        slot = {"session": "pool-session", "pane_id": "w2:p1", "tab_label": "6-executor-sessions"}
        plan = SimpleNamespace(
            executor="claude", model="m", herdr_kind="claude",
            env={"OCX_PLANNER_PANE": "w9:p1", "OCX_PLANNER_SESSION": "side with space"},
        )
        # The pane also inherits the shared models/manifest paths when set; this test pins
        # the planner-address prefix only, so keep those unset here.
        shared = mock.patch.dict(os.environ)
        shared.start()
        self.addCleanup(shared.stop)
        # The pool launch also forwards resolved global settings (suppression, storage paths,
        # policy), so none of them may be set here either.
        for name in ("OCX_MODELS_PATH", "PITLOOP_HARNESS_DIR", *(
                prefix + suffix for suffix in SETTINGS for prefix in ("OCX_", "PITLOOP_"))):
            os.environ.pop(name, None)
        with mock.patch("ocx.herdr.find_free_executor_pool_pane", return_value=(slot, 1)):
            handle = backend.launch(plan, task_id="task-1")
        self.assertEqual(handle.pane_id, "w2:p1")
        command = runner.call_args_list[0][0][0]
        self.assertEqual(command[:6], ["herdr", "--session", "pool-session", "pane", "run", "w2:p1"])
        self.assertTrue(command[6].startswith("HERDR_SESSION=pool-session OCX_PLANNER_PANE=w9:p1 OCX_PLANNER_SESSION='side with space' pitloop run"))
        plain = SimpleNamespace(executor="claude", model="m", herdr_kind="claude", env={})
        runner.reset_mock()
        with mock.patch("ocx.herdr.find_free_executor_pool_pane", return_value=(slot, 1)):
            backend.launch(plain, task_id="task-1")
        self.assertTrue(runner.call_args_list[0][0][0][6].startswith("HERDR_SESSION=pool-session pitloop run"))

    def test_stop_hook_prompts_planner_pane(self) -> None:
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        action = process_hook_stdin(
            self.STOP, env=self.ENV, apply_action=mock.Mock(), notify_runner=verified_runner(runner))
        self.assertEqual(action.to_state, "ready_to_merge")
        runner.assert_called_once()
        command = runner.call_args[0][0]
        self.assertEqual(command[:6], ["herdr", "--session", "demo-session", "agent", "prompt", "w9:p1"])
        self.assertEqual(command[6], "[pitloop] repo-alpha/task-001 -> ready_to_merge (executor turn finished)")
        self.assertEqual(runner.call_args[1]["timeout"], 5)

    def test_no_session_flag_without_planner_session(self) -> None:
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        env = {k: v for k, v in self.ENV.items() if k != "OCX_PLANNER_SESSION"}
        process_hook_stdin(self.STOP, env=env, apply_action=mock.Mock(), notify_runner=verified_runner(runner))
        self.assertEqual(runner.call_args[0][0][:4], ["herdr", "agent", "prompt", "w9:p1"])

    def test_never_self_pings(self) -> None:
        runner = mock.Mock()
        env = {**self.ENV, "OCX_PLANNER_PANE": "w1:p5"}
        process_hook_stdin(self.STOP, env=env, apply_action=mock.Mock(), notify_runner=runner)
        runner.assert_not_called()

    def test_no_ping_without_planner_pane_or_when_transition_fails(self) -> None:
        runner = mock.Mock()
        env = {k: v for k, v in self.ENV.items() if k != "OCX_PLANNER_PANE"}
        process_hook_stdin(self.STOP, env=env, apply_action=mock.Mock(), notify_runner=runner)
        failing = mock.Mock(side_effect=RuntimeError("store down"))
        action = process_hook_stdin(self.STOP, env=self.ENV, apply_action=failing, notify_runner=runner)
        self.assertIsNotNone(action)
        runner.assert_not_called()

    def test_notify_failures_never_raise(self) -> None:
        for runner in (mock.Mock(side_effect=OSError("no herdr")),
                       mock.Mock(side_effect=subprocess.TimeoutExpired("herdr", 5)),
                       mock.Mock(return_value=subprocess.CompletedProcess([], 1, "", "bad pane"))):
            action = process_hook_stdin(
                self.STOP, env=self.ENV, apply_action=mock.Mock(), notify_runner=verified_runner(runner))
            self.assertEqual(action.to_state, "ready_to_merge")
        self.assertFalse(notify_planner_pane(
            HookAction("p", "t", "ready_to_merge", "s", "r", None, None), self.ENV,
            runner=verified_runner(runner)))

    def test_only_terminal_states_notify(self) -> None:
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        for state, expected in (("running", False), ("reviewing", False), ("needs_you", True), ("failed", True)):
            runner.reset_mock()
            sent = notify_planner_pane(
                HookAction("p", "t", state, "s", "why", None, None), self.ENV, runner=verified_runner(runner))
            self.assertEqual(sent, expected, state)
            self.assertEqual(runner.called, expected, state)

    def test_disable_env_skips_real_subprocess(self) -> None:
        env = {**self.ENV, "OCX_DISABLE_PLANNER_NOTIFY": "1"}
        with mock.patch("ocx.hooks.subprocess.run") as real:
            process_hook_stdin(self.STOP, env=env, apply_action=mock.Mock())
        real.assert_not_called()

    def test_codex_notify_prompts_planner_pane(self) -> None:
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        action = process_codex_notify(
            json.dumps({"type": "agent-turn-complete"}), env=self.ENV,
            apply_action=mock.Mock(), notify_runner=verified_runner(runner),
        )
        self.assertEqual(action.to_state, "ready_to_merge")
        self.assertEqual(runner.call_args[0][0][5], "w9:p1")
        runner.reset_mock()
        process_codex_notify("{}", env={**self.ENV, "OCX_PLANNER_PANE": "w1:p5"},
                             apply_action=mock.Mock(), notify_runner=runner)
        runner.assert_not_called()


class CutPlannerPaneTests(CliFlowCase):
    def test_cut_appends_return_pane_once(self) -> None:
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w9:p1"}):
            data = self.cut("t-pane", "--executor", "claude")
        prompt = Path(data["task"]["worktree"]).parent / "t-pane.prompt.md"
        text = prompt.read_text(encoding="utf-8")
        self.assertEqual(text.count("w9:p1"), 1)
        self.assertIn("pitloop:planner-pane=w9:p1", text)

    def test_cut_skips_line_when_prompt_already_names_pane(self) -> None:
        packet = self.root / "packet.md"
        packet.write_text("# Packet\nOwning planner pane: w9:p1\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w9:p1"}):
            data = self.cut("t-pane2", "--executor", "claude", "--prompt-file", str(packet))
        prompt = Path(data["task"]["worktree"]).parent / "t-pane2.prompt.md"
        self.assertEqual(prompt.read_text(encoding="utf-8").count("w9:p1"), 1)

    def test_cut_never_mutates_a_prompt_file_even_with_a_pane(self) -> None:
        packet = self.root / "packet.md"
        original = "# Packet\n\nExact gates:\n1. keep API stable\n"
        packet.write_text(original, encoding="utf-8")
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w9:p9"}):
            data = self.cut("t-verbatim", "--executor", "claude", "--prompt-file", str(packet))
        prompt = Path(data["task"]["worktree"]).parent / "t-verbatim.prompt.md"
        self.assertEqual(prompt.read_text(encoding="utf-8"), original)
        self.assertEqual(packet.read_text(encoding="utf-8"), original)

    def test_cut_without_herdr_pane_adds_nothing(self) -> None:
        data = self.cut("t-pane3", "--executor", "claude")
        prompt = Path(data["task"]["worktree"]).parent / "t-pane3.prompt.md"
        self.assertNotIn("planner-pane", prompt.read_text(encoding="utf-8"))


class AutofixRepairModelArgsTests(unittest.TestCase):
    """The unattended repair dispatcher must never pass `--model auto` to a harness CLI."""

    PROMPT = "repair the failing check"

    def dispatch(self, executor, model, *, restricted):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        wt = Path(tmp.name) / "wt"
        wt.mkdir()
        task = mock.Mock(
            project="repo-alpha", task_id="task-001", repo_root=tmp.name, goal="repair",
            base_ref="main", base_sha="a" * 40, branch="ocx/task-001", worktree=str(wt),
            acceptance_cmd=None, allowed_paths=(), tier=2, executor=executor, model=model,
        )
        machine = mock.MagicMock()
        machine.__enter__.return_value = machine
        machine.find_task.return_value = task
        captured = {}

        def fake_loop(_machine, current, *, repair_dispatcher, **_kwargs):
            captured["code"] = repair_dispatcher(current, self.PROMPT, 1)
            return mock.Mock(passed=True, to_dict=lambda: {}, project="repo-alpha",
                             task_id="task-001", rounds_used=1, final_state="x", summary="")

        arguments = mock.Mock(
            db=Path(tmp.name) / "ocx.db", state_out=Path(tmp.name) / "state.json",
            task_id="task-001", project="repo-alpha", restricted=restricted,
            max_rounds=1, timeout=5, json=True, override_reason=None, config_path=None,
        )
        with mock.patch.object(cli, "load_config", return_value=OcxConfig()), \
             mock.patch.object(cli, "_open_machine", return_value=machine), \
             mock.patch.object(cli, "run_autofix_loop", side_effect=fake_loop), \
             mock.patch.object(cli, "run_guarded_host_repair", return_value=0) as repair, \
             contextlib.redirect_stdout(io.StringIO()):
            cli._autofix(arguments)
        self.assertEqual(captured["code"], 0)
        repair.assert_called_once()
        return list(repair.call_args[0][0]), repair.call_args

    def test_auto_omits_model_and_explicit_keeps_it_for_all_harnesses(self):
        for executor in ("codex", "gemini", "agy", "claude"):
            for restricted in (False, True):
                with self.subTest(executor=executor, restricted=restricted):
                    auto_cmd, _ = self.dispatch(executor, "auto", restricted=restricted)
                    self.assertNotIn("--model", auto_cmd)
                    self.assertTrue(any(self.PROMPT in tok for tok in auto_cmd) or executor == "codex")
                    explicit_cmd, call = self.dispatch(executor, "gpt-6-astra", restricted=restricted)
                    index = explicit_cmd.index("--model")
                    self.assertEqual(explicit_cmd[index + 1], "gpt-6-astra")
                    if executor == "codex":
                        expected_prompt = attach_sandbox_browser_note(self.PROMPT, restricted=True) if restricted else self.PROMPT
                        self.assertEqual(call.kwargs["stdin_text"], expected_prompt)
                    else:
                        self.assertTrue(any(self.PROMPT in tok for tok in explicit_cmd))
                    if restricted and executor == "codex":
                        self.assertIn("workspace-write", explicit_cmd)
                        self.assertIn("workspace-write", auto_cmd)


if __name__ == "__main__":
    unittest.main()
