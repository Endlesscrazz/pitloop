"""Tests for the cooldown CLI, the pre-launch skip on every run entry point, status visibility, and the tail bound.

Hermetic: synthetic tools (tool-a, tool-a-alt, tool-b, tool-c) are custom harnesses that point at the
current Python interpreter. No agent binary, no herdr, no network and no real home directory is used,
and nothing is skipped. Backends are replaced by recorders that never start a process; everything
else (config, cooldown store, SQLite, git worktrees, launch claims, critic selection) is real.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from typing import Any
import unittest
from unittest import mock

from ocx import cli, mcp_server
from ocx.active_override import ActiveOverride, save_active_override
from ocx.backends import InPlaceBackend
from ocx.config import load_config
from ocx.failover_cooldown import load_active_cooldowns, record_quota_cooldown
from ocx import harnesses as ocx_harnesses
from ocx.harnesses import build_registry, resolve_model_provider
from ocx.schema import BackendHandle, CriticReport
from tests import test_v161_loop_failover_alignment as align
from tests._pitloop_shim import install_pitloop_shim_for_module
from tests.test_critic import response_payload
from tests.test_mcp_server import McpTestCase

ROOT = Path(__file__).resolve().parent.parent
GIT = shutil.which("git") or "git"
APPROVE = json.dumps(response_payload(reviewed_files=["src/app.py", "src/second.py"]))
# Words that must never appear in anything this packet adds to public files (kept in tests only).
FORBIDDEN_VENDOR_WORDS = align.FORBIDDEN_VENDOR_WORDS
QUOTA_STDERR = "HTTP 429: rate limit reached for this account"


def setUpModule() -> None:
    install_pitloop_shim_for_module()


def _tool(family: str, model: str) -> dict[str, Any]:
    return {
        "family": family, "executable": sys.executable, "default_model": model,
        "argv_template": ["-B", "-c", "pass", "{model}"], "critic_argv_template": ["-B", "-c", "pass", "{model}"],
        "profile_models": {"cheap": model, "standard": model, "frontier": model},
    }


# tool-a and tool-a-alt share one provider family (fam-a), so marking either benches both.
HARNESSES = {
    "tool-a": _tool("fam-a", "tool-a-model"),
    "tool-a-alt": _tool("fam-a", "tool-a-alt-model"),
    "tool-b": _tool("fam-b", "tool-b-model"),
    "tool-c": _tool("fam-c", "tool-c-model"),
}
CONFIG = {
    "harnesses": HARNESSES,
    "defaults": {"failover_executors": ["tool-b", "tool-c"], "failover_cooldown_sec": 900},
}
MODELS = {name: spec["default_model"] for name, spec in HARNESSES.items()}


class FakeInPlace(InPlaceBackend):
    """The real in-place backend class with the process start replaced by a recorder."""

    plans: list = []
    work: Any = None  # optional callable(plan): the "worker" edits and commits inside plan.cwd

    def __init__(self, *_args, **_kwargs) -> None:
        super().__init__(isatty=lambda: True, env={})

    def launch(self, plan, *, task_id, wait=True, on_launch=None):
        type(self).plans.append(plan)
        if on_launch is not None:
            on_launch(None)
        if type(self).work is not None:
            type(self).work(plan)
        return BackendHandle(backend="inplace", exit_code=0)


class FakePool:
    """Stands in for the pane pool only: records the plan and the nested child argv it would type."""

    plans: list = []
    argvs: list = []

    def __init__(self, **kwargs) -> None:
        self.builder = kwargs["ocx_argv_builder"]

    def launch(self, plan, **_kwargs):
        type(self).plans.append(plan)
        type(self).argvs.append(self.builder("p-9"))
        return BackendHandle(backend="pool", pane_id="p-9")


def _fake_backend(backend_name: str, *, pane: str | None = None) -> type:
    class Fake:
        name = backend_name
        plans: list = []

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def is_available(self) -> bool:
            return True

        def launch(self, plan, *, task_id, wait=True, on_launch=None):
            type(self).plans.append(plan)
            if on_launch is not None:
                on_launch(4242)
            return BackendHandle(
                backend=backend_name, pane_id=pane, pid=None if pane else 4242,
                exit_code=0 if wait else None, session="s-1" if pane else None,
            )

    Fake.__name__ = f"Fake_{backend_name}"
    return Fake


FakeSubprocess = _fake_backend("subprocess")
FakeHerdr = _fake_backend("herdr", pane="p-1")
FakeTmux = _fake_backend("tmux", pane="%1")
FakeContainer = _fake_backend("container")


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run([GIT, "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _scrub_environment(root: Path, config: Path) -> None:
    """Drop every ambient PITLOOP_/OCX_/HERDR_ setting, then pin the hermetic ones this suite needs."""
    for name in list(os.environ):
        if name.startswith(("PITLOOP_", "OCX_", "HERDR_", "TMUX")):
            del os.environ[name]
    home = root / "home"
    home.mkdir(exist_ok=True)
    models = root / "models.toml"
    models.write_text("", encoding="utf-8")
    shim_dir = os.environ["PATH"].split(os.pathsep)[0]  # the pitloop stand-in installed by setUpModule
    os.environ.update({
        "HOME": str(home), "CODEX_HOME": str(home / ".codex"),
        "XDG_CONFIG_HOME": str(root / "xdg"), "XDG_DATA_HOME": str(root / "xdg-data"),
        "OCX_MODELS_PATH": str(models), "OCX_CONFIG_PATH": str(config),
        "OCX_ACTIVE_OVERRIDE_PATH": str(root / "active-override.json"),
        "OCX_DISABLE_PLANNER_NOTIFY": "1", "PITLOOP_PROFILES_PATH": str(root / "no-profiles.toml"),
        "PATH": os.pathsep.join([shim_dir, str(Path(GIT).parent), "/usr/bin", "/bin"]),
    })


def _normalize(text: str) -> str:
    return " ".join(text.split())


class CooldownCase(McpTestCase):
    """CLI and MCP share one SQLite file, one config, one override file and one cooldown file."""

    config_payload: dict[str, Any] = CONFIG

    def new_server(self):
        config = self.tmp / "config.json"
        config.write_text(json.dumps(self.config_payload), encoding="utf-8")
        self.config = config
        return mcp_server.PitloopMcpServer(
            db_path=self.db, state_path=self.state, config_path=config, skills_dir=self.tmp / "no-global-skills",
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="name status\n", stderr=""),
        )

    def setUp(self) -> None:
        super().setUp()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        _scrub_environment(self.tmp, self.config)
        os.environ.update({
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
        })
        self.override_path = Path(os.environ["OCX_ACTIVE_OVERRIDE_PATH"])
        self.cooldown_path = self.tmp / "failover-cooldowns.json"  # beside the override file by default
        self.cfg = load_config(self.config)
        self.registry = build_registry(self.cfg.harnesses)
        # Model names of synthetic tools prove no vendor on their own; map each to a neutral provider so the
        # opposite-provider reviewer rules can be exercised without naming any real vendor.
        real_lookup = ocx_harnesses.model_provider_from_name

        def neutral_lookup(name: str) -> str | None:
            for tool in HARNESSES:
                if str(name).startswith(tool + "-model") or str(name) == MODELS[tool]:
                    return "prov-" + tool.split("-")[1]
            return real_lookup(name)

        patcher = mock.patch.object(ocx_harnesses, "model_provider_from_name", side_effect=neutral_lookup)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.base = ["--db", str(self.db), "--state-out", str(self.state)]
        self.repo = self.make_repo()
        FakeInPlace.plans, FakeInPlace.work = [], None
        FakePool.plans, FakePool.argvs = [], []
        for fake in (FakeSubprocess, FakeHerdr, FakeTmux, FakeContainer):
            fake.plans = []

    # ---- plumbing
    def cli(self, *argv: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = cli.main([*self.base, *argv])
            except SystemExit as exit_signal:  # argparse refusals
                code = int(exit_signal.code or 0)
        return code, stdout.getvalue(), stderr.getvalue()

    def events(self, task_id: str) -> list[str]:
        return [r[0] for r in self.rows("SELECT source FROM task_events WHERE task_id = ? ORDER BY event_id", (task_id,))]

    def task_row(self, task_id: str) -> dict[str, Any]:
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        self.assertIsNotNone(row, task_id)
        return dict(row)

    def author(self, task_id: str) -> tuple[str, str]:
        row = self.task_row(task_id)
        return row["executor"], row["model"]

    def provider(self, harness: str) -> str:
        return resolve_model_provider(harness, MODELS.get(harness), custom=self.cfg.harnesses)[0]

    def mark(self, tool: str, *extra: str) -> dict[str, Any]:
        code, out, err = self.cli("cooldown", "mark", tool, "--json", *extra)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def set_override(self, override: ActiveOverride) -> None:
        save_active_override(override)

    def cut(self, task_id: str, executor: str = "tool-a", *extra: str) -> dict[str, Any]:
        code, out, err = self.cli(
            "cut", task_id, "--repo", str(self.repo), "--goal", "Refactor", "--base", "main", "--tier", "2",
            "--executor", executor, "--json", *extra,
        )
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def run_cli(
        self, task_id: str, *extra: str, backend: str | None = "inplace", pool: bool = False,
    ) -> tuple[int, dict[str, Any], str]:
        """A real (non-dry-run) run: only the process or pane start is replaced by a recorder."""
        mode = ["--pool"] if pool else (["--backend", backend] if backend else [])
        with mock.patch.object(cli, "InPlaceBackend", FakeInPlace), \
                mock.patch.object(cli, "ExecutorPoolBackend", FakePool), \
                mock.patch.object(cli, "SubprocessBackend", FakeSubprocess), \
                mock.patch.object(cli, "HerdrBackend", FakeHerdr), \
                mock.patch.object(cli, "TmuxBackend", FakeTmux), \
                mock.patch.object(cli, "ContainerBackend", FakeContainer), \
                mock.patch.object(cli, "resolve_pool_session", return_value=""), \
                mock.patch.object(cli, "resolve_pool_tab", return_value=""):
            code, out, err = self.cli("run", task_id, *mode, "--json", *extra)
        lines = [line for line in out.strip().splitlines() if line.strip()]
        return code, (json.loads(lines[-1]) if lines else {}), err

    def worktree(self, task_id: str) -> Path:
        return Path(self.task_row(task_id)["worktree"])

    def commit_work(self, worktree: Path, content: str = "VALUE = 42\n", rel: str = "src/app.py") -> str:
        target = worktree / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _git(worktree, "add", "-A")
        _git(worktree, "commit", "-q", "-m", f"work {content.strip()}")
        return _git(worktree, "rev-parse", "HEAD")

    def fake_critic(self):
        def critic(task, **kwargs):
            return CriticReport(
                project=task.project, task_id=task.task_id, round_num=kwargs["round_num"],
                reviewer=kwargs["reviewer"] or "tool-c", model=kwargs["model"] or "auto",
                base_sha=kwargs["base_sha"], head_sha=kwargs["head_sha"],
                verdict="approve", blockers=(), notes=(), summary="ok",
                duration_sec=0.1, created_at="2026-01-01T00:00:00Z",
            )
        return mock.patch.object(mcp_server, "run_critic_review", side_effect=critic)

    def review_reviewer(self, task_id: str) -> str:
        """The reviewer a real 'pitloop review' picks (only the critic subprocess is faked)."""
        real_run = subprocess.run

        def fake_run(command, *args, **kwargs):
            if command and Path(str(command[0])).name == "git":
                return real_run(command, *args, **kwargs)
            return subprocess.CompletedProcess(command, 0, APPROVE, "")

        code, _, err = self.cli("verify", task_id)
        self.assertEqual(code, 0, err)
        with mock.patch("ocx.critic.subprocess.run", side_effect=fake_run):
            code, out, err = self.cli("review", task_id, "--json")
        summary = json.loads(out)["report"]["summary"] if out.strip().startswith("{") else out
        self.assertEqual(code, 0, (summary, err))
        return json.loads(out)["report"]["reviewer"]

    def gate_reviewer(self, task_id: str) -> str:
        """The reviewer 'pitloop_gate' picks for the task (the critic call itself is faked)."""
        real = mcp_server.run_critic_review
        picked: list[str] = []

        def spy(task, **kwargs):
            report = real(task, **kwargs)
            picked.append(report.reviewer)
            return report

        self.server.critic_runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, APPROVE, ""))
        self.server.critic_available_fn = lambda executable: executable == sys.executable  # synthetic tools only
        with mock.patch.object(mcp_server, "run_critic_review", side_effect=spy):
            payload, is_error = self.call("pitloop_gate", {"task_id": task_id, "run_review": True})
        self.assertEqual(len(picked), 1, payload)
        return picked[0]

    def assert_opposite_reviewers(self, task_id: str, author: str) -> None:
        """Both review paths must pick a reviewer from another provider than the recorded author."""
        self.assertEqual(self.author(task_id)[0], author)
        for label, picked in (("review", self.review_reviewer(task_id)), ("gate", self.gate_reviewer(task_id))):
            self.assertNotEqual(self.provider(picked), self.provider(author), (label, picked, author))
            self.assertNotEqual(picked, author, label)


class CooldownVerbTests(CooldownCase):
    def test_mark_records_manual_source_and_names_every_tool_sharing_the_family(self) -> None:
        data = self.mark("tool-a")
        self.assertEqual(data["family"], "fam-a")
        self.assertEqual(data["affected_tools"], ["tool-a", "tool-a-alt"])
        self.assertEqual(data["source"], "manual")
        self.assertEqual(data["reason"], "manual_mark")
        self.assertEqual(data["executor"], "tool-a")
        stored = load_active_cooldowns(path=self.cooldown_path)["fam-a"]
        self.assertEqual((stored.source, stored.executor), ("manual", "tool-a"))
        self.assertEqual(stored.expires_at, data["expires_at"])

    def test_mark_of_the_alternate_tool_benches_the_same_family(self) -> None:
        data = self.mark("tool-a-alt", "--reason", "weekly cap")
        self.assertEqual((data["family"], data["affected_tools"], data["reason"]),
                         ("fam-a", ["tool-a", "tool-a-alt"], "weekly cap"))

    def test_mark_text_output_shows_family_tools_source_reason_expiry_and_the_clear_hint(self) -> None:
        code, out, err = self.cli("cooldown", "mark", "tool-a", "--reason", "cap reached")
        self.assertEqual(code, 0, err)
        entry = load_active_cooldowns(path=self.cooldown_path)["fam-a"]
        for expected in ("fam-a", "tool-a", "tool-a-alt", "manual", "cap reached", entry.expires_at,
                         "pitloop cooldown clear tool-a"):
            self.assertIn(expected, out)

    def test_ttl_omitted_uses_the_configured_default(self) -> None:
        data = self.mark("tool-b")
        span = datetime.fromisoformat(data["expires_at"]) - datetime.fromisoformat(data["recorded_at"])
        self.assertEqual(span, timedelta(seconds=900))

    def test_ttl_accepts_durations_and_positive_seconds(self) -> None:
        for raw, seconds in (("45m", 2700), ("2h", 7200), ("1d", 86400), ("120", 120)):
            with self.subTest(ttl=raw):
                data = self.mark("tool-b", "--ttl", raw)
                span = datetime.fromisoformat(data["expires_at"]) - datetime.fromisoformat(data["recorded_at"])
                self.assertEqual(span, timedelta(seconds=seconds))

    def test_ttl_that_never_expires_or_is_not_a_duration_is_refused_and_writes_nothing(self) -> None:
        for raw in ("0", "never", "none", "off", "0m", "-5", "abc"):
            with self.subTest(ttl=raw):
                code, out, err = self.cli("cooldown", "mark", "tool-b", f"--ttl={raw}")
                self.assertNotEqual(code, 0, (out, err))
                self.assertEqual(load_active_cooldowns(path=self.cooldown_path), {})

    def test_ttl_helper_reuses_the_override_parser(self) -> None:
        from ocx import active_override
        self.assertIs(cli.parse_ttl, active_override.parse_ttl)
        self.assertEqual(cli._parse_cooldown_ttl_sec(None, 33), 33)
        self.assertEqual(cli._parse_cooldown_ttl_sec(" 7 ", 33), 7)
        for bad in ("", "  ", "0", "never"):
            with self.assertRaises(ValueError):
                cli._parse_cooldown_ttl_sec(bad, 33)

    def test_mark_refuses_an_unknown_tool(self) -> None:
        code, out, err = self.cli("cooldown", "mark", "no-such-tool")
        self.assertNotEqual(code, 0)
        self.assertEqual(load_active_cooldowns(path=self.cooldown_path), {})

    def test_clear_names_family_and_every_affected_tool(self) -> None:
        self.mark("tool-a")
        code, out, err = self.cli("cooldown", "clear", "tool-a", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["family"], data["affected_tools"], data["cleared"]), ("fam-a", ["tool-a", "tool-a-alt"], True))
        self.assertEqual(load_active_cooldowns(path=self.cooldown_path), {})
        code, out, _ = self.cli("cooldown", "clear", "tool-a", "--json")
        self.assertFalse(json.loads(out)["cleared"])
        code, out, _ = self.cli("cooldown", "clear", "tool-a")
        self.assertIn("fam-a", out)
        self.assertIn("tool-a-alt", out)

    def test_clear_of_the_alternate_tool_clears_the_shared_family(self) -> None:
        self.mark("tool-a")
        code, out, err = self.cli("cooldown", "clear", "tool-a-alt", "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["cleared"])

    def test_clear_accepts_an_active_family_key_and_refuses_unknown_names(self) -> None:
        self.mark("tool-a")
        code, out, err = self.cli("cooldown", "clear", "fam-a", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["affected_tools"], ["tool-a", "tool-a-alt"])
        code, out, err = self.cli("cooldown", "clear", "nobody")
        self.assertNotEqual(code, 0)

    def test_clear_all_lists_every_cleared_family_with_its_tools(self) -> None:
        self.mark("tool-a")
        self.mark("tool-b")
        code, out, err = self.cli("cooldown", "clear", "--all", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertTrue(data["cleared"])
        self.assertEqual(
            data["cleared_families"],
            [{"family": "fam-a", "affected_tools": ["tool-a", "tool-a-alt"]},
             {"family": "fam-b", "affected_tools": ["tool-b"]}],
        )
        self.assertEqual(load_active_cooldowns(path=self.cooldown_path), {})
        code, out, _ = self.cli("cooldown", "clear", "--all")
        self.assertIn("No active cooldowns.", out)
        self.mark("tool-a")
        code, out, _ = self.cli("cooldown", "clear", "--all")
        self.assertIn("fam-a", out)
        self.assertIn("tool-a-alt", out)

    def test_clear_needs_exactly_one_target(self) -> None:
        self.mark("tool-a")
        for argv in (("cooldown", "clear"), ("cooldown", "clear", "tool-a", "--all")):
            with self.subTest(argv=argv):
                code, out, err = self.cli(*argv)
                self.assertNotEqual(code, 0)
        self.assertIn("fam-a", load_active_cooldowns(path=self.cooldown_path))

    def test_status_text_and_json_show_every_field_for_manual_and_automatic_entries(self) -> None:
        self.mark("tool-a", "--reason", "cap reached")
        auto = record_quota_cooldown(
            "tool-b", ttl_sec=600, source="automatic", custom=self.cfg.harnesses, path=self.cooldown_path,
        )
        code, out, err = self.cli("cooldown", "status", "--json")
        self.assertEqual(code, 0, err)
        cooldowns = json.loads(out)["cooldowns"]
        self.assertEqual(list(cooldowns), ["fam-a", "fam-b"])
        self.assertEqual(cooldowns["fam-a"]["affected_tools"], ["tool-a", "tool-a-alt"])
        self.assertEqual(cooldowns["fam-b"]["affected_tools"], ["tool-b"])
        self.assertEqual((cooldowns["fam-a"]["source"], cooldowns["fam-b"]["source"]), ("manual", "automatic"))
        self.assertEqual(cooldowns["fam-b"]["expires_at"], auto.expires_at)
        for info in cooldowns.values():
            self.assertEqual(set(info) >= {"family", "affected_tools", "executor", "source", "reason", "expires_at"}, True)
        code, out, err = self.cli("cooldown", "status")
        self.assertEqual(code, 0, err)
        for expected in ("fam-a", "tool-a-alt", "manual", "cap reached", "fam-b", "automatic", "quota_exceeded",
                         cooldowns["fam-a"]["expires_at"], auto.expires_at):
            self.assertIn(expected, out)

    def test_status_with_nothing_active_and_with_a_broken_config(self) -> None:
        code, out, _ = self.cli("cooldown", "status")
        self.assertEqual((code, out.strip()), (0, "No active cooldowns."))
        code, out, _ = self.cli("cooldown", "status", "--json")
        self.assertEqual(json.loads(out), {"cooldowns": {}})
        self.mark("tool-a")
        self.config.write_text("{not json", encoding="utf-8")
        code, out, err = self.cli("cooldown", "status", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(list(json.loads(out)["cooldowns"]), ["fam-a"])

    def test_status_survives_a_malformed_explicit_config_file_in_text_and_json(self) -> None:
        self.mark("tool-a", "--reason", "cap reached")
        broken = self.tmp / "broken-config.json"
        broken.write_text("{not json", encoding="utf-8")
        for path in (broken, ROOT / "README.md"):
            with self.subTest(path=path.name):
                code, out, err = self.cli("cooldown", "status", "--config-path", str(path), "--json")
                self.assertEqual(code, 0, err)
                self.assertEqual(list(json.loads(out)["cooldowns"]), ["fam-a"])
                code, out, err = self.cli("cooldown", "status", "--config-path", str(path))
                self.assertEqual(code, 0, err)
                for expected in ("fam-a", "manual", "cap reached"):
                    self.assertIn(expected, out)
        # A broken config is still fatal for the verbs that write.
        code, _, _ = self.cli("cooldown", "mark", "tool-b", "--config-path", str(broken))
        self.assertNotEqual(code, 0)

    def test_status_with_a_valid_explicit_config_still_names_custom_tools(self) -> None:
        self.mark("tool-a")
        code, out, err = self.cli("cooldown", "status", "--config-path", str(self.config), "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["cooldowns"]["fam-a"]["affected_tools"], ["tool-a", "tool-a-alt"])

    def test_status_survives_a_malformed_active_profile_config(self) -> None:
        record_quota_cooldown(
            "tool-a", ttl_sec=600, source="manual", reason="cap reached", custom=self.cfg.harnesses,
            path=self.cooldown_path,
        )
        workspace = self.tmp / "profile-workspace"
        workspace.mkdir()
        code, out, err = self.cli("profile", "add", "alpha", "--match", str(workspace), "--json")
        self.assertEqual(code, 0, err)
        profile_config = Path(json.loads(out)["profile"]["config_path"])
        profile_config.write_text("{not json", encoding="utf-8")
        os.environ.pop("OCX_CONFIG_PATH")  # the profile's own config.json now decides
        for argv in (("-P", "alpha", "cooldown", "status", "--json"), ("-P", "alpha", "cooldown", "status")):
            with self.subTest(argv=argv):
                code, out, err = self.cli(*argv)
                self.assertEqual(code, 0, err)
                self.assertIn("fam-a", out)
        os.environ["PITLOOP_PROFILE"] = "alpha"  # the environment selects the same profile
        code, out, err = self.cli("cooldown", "status", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(list(json.loads(out)["cooldowns"]), ["fam-a"])

    def test_help_states_the_automatic_and_manual_boundary_without_vendor_names(self) -> None:
        for argv in (("cooldown", "--help"), ("cooldown", "mark", "--help"), ("cooldown", "clear", "--help"),
                     ("cooldown", "status", "--help")):
            code, out, err = self.cli(*argv)
            self.assertEqual(code, 0, err)
            lowered = out.lower()
            for word in FORBIDDEN_VENDOR_WORDS:
                self.assertIsNone(re.search(rf"\b{re.escape(word)}\b", lowered), (argv, word))
        code, out, _ = self.cli("cooldown", "--help")
        text = _normalize(out)
        self.assertIn("'pitloop loop start' and headless 'pitloop run --backend subprocess --wait' switch tools automatically", text)
        self.assertIn("no tool's live limit output has been verified", text)
        self.assertNotIn("not automatic yet", text)
        self.assertNotIn("never detects a quota error by itself", text)
        for launch in ("--pool", "inplace", "herdr", "tmux", "container", "--backend subprocess --wait"):
            self.assertIn(launch, text)
        self.assertIn("honors active cooldown marks before launch", text)


class StatusVisibilityTests(CooldownCase):
    def seed(self) -> dict[str, Any]:
        self.mark("tool-a", "--reason", "cap reached")
        return {
            "automatic": record_quota_cooldown(
                "tool-b", ttl_sec=600, source="automatic", custom=self.cfg.harnesses, path=self.cooldown_path),
            "manual": load_active_cooldowns(path=self.cooldown_path)["fam-a"],
        }

    def assert_entries(self, text_or_map: Any, entries: dict[str, Any]) -> None:
        for entry in entries.values():
            blob = json.dumps(text_or_map) if not isinstance(text_or_map, str) else text_or_map
            for field in (entry.family, entry.executor, entry.source, entry.reason, entry.expires_at):
                self.assertIn(field, blob)

    def test_cli_status_text_with_no_active_tasks_shows_cooldowns(self) -> None:
        entries = self.seed()
        code, out, err = self.cli("status")
        self.assertEqual(code, 0, err)
        self.assertIn("Cooldowns:", out)
        self.assertIn("No active tasks", out)
        self.assertLess(out.index("Cooldowns:"), out.index("No active tasks"))
        self.assert_entries(out, entries)

    def test_cli_status_text_with_tasks_shows_cooldowns_before_the_table(self) -> None:
        entries = self.seed()
        self.cut("status-task", "tool-b")
        code, out, err = self.cli("status")
        self.assertEqual(code, 0, err)
        self.assertIn("status-task", out)
        self.assertLess(out.index("Cooldowns:"), out.index("status-task"))
        self.assert_entries(out, entries)

    def test_cli_status_json_carries_failover_cooldowns_even_without_tasks(self) -> None:
        entries = self.seed()
        code, out, err = self.cli("status", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(set(data["failover_cooldowns"]), {"fam-a", "fam-b"})
        self.assertEqual(data["failover_cooldowns"]["fam-b"], entries["automatic"].to_dict())
        self.assertEqual(data["failover_cooldowns"]["fam-a"]["source"], "manual")
        self.assert_entries(data["failover_cooldowns"], entries)

    def test_cli_status_shows_nothing_extra_when_no_cooldown_is_active(self) -> None:
        code, out, _ = self.cli("status")
        self.assertNotIn("Cooldowns:", out)
        code, out, _ = self.cli("status", "--json")
        self.assertNotIn("failover_cooldowns", json.loads(out))

    def test_mcp_status_carries_the_same_cooldown_map(self) -> None:
        entries = self.seed()
        payload, is_error = self.call("pitloop_status", {"include_pool": False})
        self.assertFalse(is_error, payload)
        self.assertEqual(set(payload["failover_cooldowns"]), {"fam-a", "fam-b"})
        self.assertEqual(payload["failover_cooldowns"]["fam-b"], entries["automatic"].to_dict())
        self.assertEqual(payload["failover_cooldowns"]["fam-a"], entries["manual"].to_dict())
        self.assert_entries(payload["failover_cooldowns"], entries)
        code, out, _ = self.cli("status", "--json")
        self.assertEqual(json.loads(out)["failover_cooldowns"], payload["failover_cooldowns"])

    def test_mcp_status_omits_the_key_when_nothing_is_cooling_down(self) -> None:
        payload, _ = self.call("pitloop_status", {"include_pool": False})
        self.assertNotIn("failover_cooldowns", payload)

    def test_a_corrupt_cooldown_file_fails_open_in_both_status_views(self) -> None:
        self.cooldown_path.write_text("{broken", encoding="utf-8")
        code, out, _ = self.cli("status", "--json")
        self.assertEqual(code, 0)
        self.assertNotIn("failover_cooldowns", json.loads(out))
        payload, is_error = self.call("pitloop_status", {"include_pool": False})
        self.assertFalse(is_error)
        self.assertNotIn("failover_cooldowns", payload)



class RunSkipCase(CooldownCase):
    """Shared helpers for the pre-launch skip tests."""

    def prepared(self, task_id: str, executor: str = "tool-a", *cut_extra: str) -> dict[str, Any]:
        data = self.cut(task_id, executor, *cut_extra)
        self.mark("tool-a")
        return data

    def snapshot(self, task_id: str) -> tuple[dict[str, Any], list[str], bytes]:
        raw = self.cooldown_path.read_bytes() if self.cooldown_path.exists() else b""
        return self.task_row(task_id), self.events(task_id), raw

    def switch_line(self, err: str) -> str:
        lines = [line for line in err.splitlines() if "executor switch" in line]
        self.assertEqual(len(lines), 1, err)
        return lines[0]

    def assert_switch_line(self, err: str, original: str = "tool-a", replacement: str = "tool-b") -> None:
        line = self.switch_line(err)
        for part in (f"{original} -> {replacement}", "reason=cooldown_active", "source=manual", "mode=config",
                     "expires_at=", f"pitloop cooldown clear {original}"):
            self.assertIn(part, line)

    def assert_failover(self, info: dict[str, Any], replacement: str = "tool-b") -> None:
        entry = load_active_cooldowns(path=self.cooldown_path)["fam-a"]
        self.assertEqual(info, {
            "from_executor": "tool-a", "to_executor": replacement, "family": "fam-a", "reason": "cooldown_active",
            "source": "manual", "mode": "config", "expires_at": entry.expires_at,
        })

    def assert_persisted(self, task_id: str, replacement: str = "tool-b", *, one_event: bool = True) -> None:
        self.assertEqual(self.author(task_id), (replacement, MODELS[replacement]))
        if one_event:
            self.assertEqual(self.events(task_id).count("run:failover"), 1, self.events(task_id))

    def assert_plan(self, plan: Any, replacement: str = "tool-b") -> None:
        self.assertEqual((plan.executor, plan.model), (replacement, MODELS[replacement]))

    def claims(self, task_id: str) -> list[tuple]:
        return self.rows("SELECT launch_id, executor, claim_status FROM launch_claims WHERE task_id = ?", (task_id,))

    def child_argv(self, index: int = 0) -> list[str]:
        argv = FakePool.argvs[index]
        return argv[argv.index("--db"):]

    def run_child(self, argv: list[str]) -> tuple[int, str, str]:
        with mock.patch.object(cli, "InPlaceBackend", FakeInPlace):
            return self.cli(*argv[argv.index("run"):])

    def run_child_full(self, argv: list[str]) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "InPlaceBackend", FakeInPlace), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()


class Row01DryRunTests(RunSkipCase):
    def dry(self, task_id: str, *extra: str) -> tuple[int, str, str]:
        return self.cli("run", task_id, "--backend", "inplace", "--dry-run", *extra)

    def test_row01_dry_run_text_skips_before_the_preview_and_writes_nothing(self) -> None:
        self.prepared("dry-text")
        before = self.snapshot("dry-text")
        code, out, err = self.dry("dry-text")
        self.assertEqual(code, 0, err)
        self.assertIn("[dry-run]", out)
        self.assertIn("executor=tool-b model=tool-b-model", out)
        self.assertNotIn("tool-a", out)
        self.assert_switch_line(err)
        self.assertEqual(self.snapshot("dry-text"), before)
        self.assertEqual(self.events("dry-text").count("run:failover"), 0)

    def test_row01_dry_run_json_carries_the_failover_block(self) -> None:
        self.prepared("dry-json")
        before = self.snapshot("dry-json")
        code, out, err = self.dry("dry-json", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["executor"], data["model"]), ("tool-b", "tool-b-model"))
        self.assert_failover(data["failover"])
        self.assertNotIn("active_override", data)
        self.assert_switch_line(err)
        self.assertEqual(self.snapshot("dry-json"), before)

    def test_row01_dry_run_opens_an_active_executor_override_without_leaking_its_model(self) -> None:
        self.cut("dry-override", "tool-a")
        self.set_override(ActiveOverride(
            executor="tool-a", executor_model="tool-a-override-model", updated_at=datetime.now(timezone.utc).isoformat(),
        ))
        raw_override = self.override_path.read_bytes()
        code, out, err = self.dry("dry-override", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["model"], "tool-a-override-model")  # nothing cooling yet: override governs
        self.mark("tool-a")
        before = self.snapshot("dry-override")
        code, out, err = self.dry("dry-override", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["executor"], data["model"]), ("tool-b", "tool-b-model"))
        self.assertNotIn("active_override", data)
        self.assertNotIn("override-model", out)
        self.assertEqual(self.override_path.read_bytes(), raw_override)
        self.assertEqual(self.snapshot("dry-override"), before)

    def test_row01_explicit_and_stored_models_never_reach_the_replacement(self) -> None:
        self.cut("dry-models", "tool-a", "--model", "tool-a-alt-model")
        self.mark("tool-a")
        code, out, err = self.dry("dry-models", "--json", "--executor", "tool-a", "--model", "tool-a-model")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["executor"], data["model"]), ("tool-b", "tool-b-model"))
        self.assertNotIn("tool-a-", out.replace("tool-a -> tool-b", ""))

    def test_row01_all_candidates_cooling_down_refuses_cleanly_with_the_way_out(self) -> None:
        self.cut("dry-all", "tool-a")
        for tool in ("tool-a", "tool-b", "tool-c"):
            self.mark(tool, "--ttl", "10m" if tool != "tool-c" else "2h")
        before = self.snapshot("dry-all")
        earliest = min(entry.expires_at for entry in load_active_cooldowns(path=self.cooldown_path).values())
        for extra in ((), ("--json",)):
            code, out, err = self.dry("dry-all", *extra)
            self.assertNotEqual(code, 0)
            self.assertEqual(out.strip(), "")
            self.assertIn(earliest, err)
            self.assertIn("pitloop cooldown clear tool-a", err)
            self.assertIn("pitloop cooldown clear --all", err)
        self.assertEqual(self.snapshot("dry-all"), before)  # no cooldown written, no expiry extended, no event


class PoolSkipTests(RunSkipCase):
    def test_row02_run_pool_flag_hands_off_the_replacement_and_the_child_persists_it(self) -> None:
        self.prepared("pool-flag")
        before_row = self.task_row("pool-flag")
        code, data, err = self.run_cli("pool-flag", pool=True)
        self.assertEqual(code, 0, err)
        self.assert_failover(data["failover"])
        self.assert_switch_line(err)
        self.assertEqual(len(FakePool.plans), 1)
        self.assert_plan(FakePool.plans[0])
        claim = self.claims("pool-flag")
        self.assertEqual([(row[1], row[2]) for row in claim], [("tool-b", "pending")])
        self.assertEqual(self.events("pool-flag").count("run:failover"), 1)
        self.assertEqual(self.task_row("pool-flag")["executor"], before_row["executor"])  # nothing persisted yet
        argv = FakePool.argvs[0]
        self.assertEqual(argv[argv.index("--executor") + 1], "tool-b")
        self.assertEqual(argv[argv.index("--model") + 1], "tool-b-model")
        self.assertIn("--model-resolved", argv)
        self.assertEqual(argv[argv.index("--launch-id") + 1], data["launch_id"])
        self.assertEqual(argv[argv.index("--failover-reason") + 1], "quota_exceeded")
        # Run the real nested child: it persists the replacement and never repeats the skip or the event.
        code, out, err = self.run_child_full(self.child_argv())
        self.assertEqual(code, 0, err)
        self.assertEqual(len(FakeInPlace.plans), 1)
        self.assert_plan(FakeInPlace.plans[0])
        self.assert_persisted("pool-flag")
        self.assertNotIn("executor switch", err)
        self.assertEqual(self.claims("pool-flag")[0][2], "confirmed")
        self.commit_work(self.worktree("pool-flag"))
        self.assert_opposite_reviewers("pool-flag", "tool-b")

    def test_row02_backend_pool_behaves_like_the_pool_flag(self) -> None:
        self.prepared("pool-backend")
        code, data, err = self.run_cli("pool-backend", backend="pool")
        self.assertEqual(code, 0, err)
        self.assert_failover(data["failover"])
        self.assert_switch_line(err)
        self.assert_plan(FakePool.plans[0])
        self.assertEqual(self.claims("pool-backend")[0][1], "tool-b")
        self.assertIn("--failover-reason", FakePool.argvs[0])
        code, _, err = self.run_child_full(self.child_argv())
        self.assertEqual(code, 0, err)
        self.assert_persisted("pool-backend")

    def test_row02_pool_without_a_cooldown_keeps_the_original_executor_and_no_failover_flag(self) -> None:
        self.cut("pool-plain", "tool-a")
        code, data, err = self.run_cli("pool-plain", pool=True)
        self.assertEqual(code, 0, err)
        self.assertNotIn("failover", data)
        self.assertNotIn("--failover-reason", FakePool.argvs[0])
        self.assertEqual(self.claims("pool-plain")[0][1], "tool-a")
        self.assertEqual(self.events("pool-plain").count("run:failover"), 0)

    def test_row02_pool_with_an_active_override_opens_it_across_the_nested_child(self) -> None:
        self.cut("pool-override", "tool-a")
        self.set_override(ActiveOverride(
            executor="tool-a", executor_model="tool-a-override-model", updated_at=datetime.now(timezone.utc).isoformat(),
        ))
        raw_override = self.override_path.read_bytes()
        self.mark("tool-a")
        code, data, err = self.run_cli("pool-override", pool=True)
        self.assertEqual(code, 0, err)
        self.assertNotIn("active_override", data)
        self.assert_plan(FakePool.plans[0])
        argv = FakePool.argvs[0]
        self.assertNotIn("tool-a-override-model", argv)
        code, out, err = self.run_child_full(self.child_argv())
        self.assertEqual(code, 0, err)
        self.assert_plan(FakeInPlace.plans[0])
        self.assertNotIn("override-model", " ".join(FakeInPlace.plans[0].argv))
        self.assert_persisted("pool-override")
        self.assertEqual(self.override_path.read_bytes(), raw_override)
        self.assertNotIn("active_override", out)

    def test_row02_pool_refuses_before_any_claim_when_every_candidate_is_cooling(self) -> None:
        self.cut("pool-all", "tool-a")
        for tool in ("tool-a", "tool-b", "tool-c"):
            self.mark(tool)
        before = self.snapshot("pool-all")
        code, data, err = self.run_cli("pool-all", pool=True)
        self.assertNotEqual(code, 0)
        self.assertEqual(self.claims("pool-all"), [])
        self.assertEqual(FakePool.plans, [])
        self.assertIn("pitloop cooldown clear tool-a", err)
        self.assertEqual(self.snapshot("pool-all"), before)

    def test_row04_nested_child_does_not_repeat_the_skip_or_the_event(self) -> None:
        self.prepared("nested-once")
        self.run_cli("nested-once", pool=True)
        self.mark("tool-b")  # a second skip in the child would now have to pick tool-c
        code, out, err = self.run_child_full(self.child_argv())
        self.assertEqual(code, 0, err)
        self.assert_plan(FakeInPlace.plans[0])  # still tool-b: the child trusts its parent's decision
        self.assertNotIn("executor switch", err)
        self.assertNotIn("failover", out)
        self.assert_persisted("nested-once")


class Row04FailoverReasonGuardTests(RunSkipCase):
    """Audit condition 9: --failover-reason fails closed, before any role decision or launch."""

    def setUp(self) -> None:
        super().setUp()
        self.cut("guard", "tool-a")
        self.cut("guard-other", "tool-a")
        code, data, err = self.run_cli("guard", pool=True)  # no cooldown: a plain pending worker claim
        self.assertEqual(code, 0, err)
        self.launch_id = data["launch_id"]
        self.child = self.child_argv()
        self.before = self.snapshot("guard")

    def child_with(self, **changes: Any) -> list[str]:
        argv = list(self.child) + ["--failover-reason", "quota_exceeded"]
        for flag, value in changes.items():
            flag = "--" + flag.replace("_", "-")
            if value is None:
                at = argv.index(flag)
                del argv[at:at + 2]
            elif flag in argv:
                argv[argv.index(flag) + 1] = value
            else:
                argv.extend([flag, value])
        return argv

    def assert_refused(self, argv: list[str], needle: str | None = None) -> None:
        FakeInPlace.plans = []
        code, out, err = self.run_child_full(argv)
        self.assertNotEqual(code, 0, (out, err))
        self.assertEqual(FakeInPlace.plans, [])
        if needle:
            self.assertIn(needle, err)
        self.assertEqual(self.snapshot("guard"), self.before)

    def test_missing_launch_id_is_refused(self) -> None:
        self.assert_refused(self.child_with(launch_id=None), "--launch-id")

    def test_bogus_launch_id_is_refused(self) -> None:
        self.assert_refused(self.child_with(launch_id="bogus-claim"), "no such launch claim")

    def test_claim_for_a_different_task_is_refused(self) -> None:
        argv = self.child_with()
        argv[argv.index("run") + 1] = "guard-other"
        FakeInPlace.plans = []
        code, out, err = self.run_child_full(argv)
        self.assertNotEqual(code, 0)
        self.assertIn("different task", err)
        self.assertEqual(FakeInPlace.plans, [])
        self.assertEqual(self.claims("guard")[0][2], "pending")

    def test_mismatched_executor_is_refused(self) -> None:
        self.assert_refused(self.child_with(executor="tool-c"), "does not match --executor")

    def test_dry_run_is_refused(self) -> None:
        self.assert_refused([*self.child_with(), "--dry-run"], "--dry-run")

    def test_non_inplace_backend_is_refused(self) -> None:
        self.assert_refused(self.child_with(backend="subprocess"), "--backend inplace")

    def test_bad_reason_value_is_refused(self) -> None:
        argv = self.child_with()
        argv[argv.index("--failover-reason") + 1] = "something_else"
        self.assert_refused(argv, "quota_exceeded")

    def test_consumed_claim_is_refused(self) -> None:
        code, _, err = self.run_child_full(list(self.child))  # the legitimate child consumes the claim
        self.assertEqual(code, 0, err)
        spent = self.claims("guard")[0][2]
        self.assertNotEqual(spent, "pending")
        FakeInPlace.plans = []
        code, out, err = self.run_child_full(self.child_with())
        self.assertNotEqual(code, 0)
        self.assertEqual(FakeInPlace.plans, [])
        self.assertIn("not pending", err)
        self.assertEqual(self.claims("guard")[0][2], spent)

    def test_retired_claim_is_refused(self) -> None:
        from ocx.governance import retire_pending_launch_claim
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            retire_pending_launch_claim(conn, self.launch_id, reason="test retire", actor="test")
        retired = self.claims("guard")[0][2]
        self.assertNotEqual(retired, "pending")
        FakeInPlace.plans = []
        code, out, err = self.run_child_full(self.child_with())
        self.assertNotEqual(code, 0)
        self.assertEqual(FakeInPlace.plans, [])
        self.assertIn("not pending", err)
        self.assertEqual(self.claims("guard")[0][2], retired)

    def test_a_valid_flag_with_a_live_claim_is_accepted(self) -> None:
        code, out, err = self.run_child_full(self.child_with())
        self.assertEqual(code, 0, err)
        self.assertEqual(len(FakeInPlace.plans), 1)
        self.assertEqual(FakeInPlace.plans[0].executor, "tool-a")  # no override: the flag changes nothing by itself

    def test_the_flag_is_hidden_from_help(self) -> None:
        code, out, err = self.cli("run", "--help")
        self.assertEqual(code, 0, err)
        self.assertNotIn("failover-reason", out)


class DirectBackendSkipTests(RunSkipCase):
    def run_direct(self, task_id: str, *extra: str, backend: str | None, fake: type | None) -> dict[str, Any]:
        self.prepared(task_id)
        code, data, err = self.run_cli(task_id, *extra, backend=backend)
        self.assertEqual(code, 0, err)
        self.assert_failover(data["failover"])
        self.assert_switch_line(err)
        self.assert_persisted(task_id)
        self.assertEqual(data["task"]["executor"], "tool-b")
        self.assertEqual(data["task"]["model"], "tool-b-model")
        plans = (fake or FakeInPlace).plans
        self.assertEqual(len(plans), 1)
        self.assert_plan(plans[0])
        return data

    def test_row03_inplace_direct_persists_the_replacement_and_reviewers_follow_it(self) -> None:
        self.run_direct("direct-inplace", backend="inplace", fake=None)
        self.commit_work(self.worktree("direct-inplace"))
        self.assert_opposite_reviewers("direct-inplace", "tool-b")

    def test_row05_subprocess_wait_persists_the_replacement_and_reviewers_follow_it(self) -> None:
        self.run_direct("sub-wait", "--wait", backend="subprocess", fake=FakeSubprocess)
        self.commit_work(self.worktree("sub-wait"))
        self.assert_opposite_reviewers("sub-wait", "tool-b")

    def test_row05_subprocess_detached(self) -> None:
        data = self.run_direct("sub-detached", backend="subprocess", fake=FakeSubprocess)
        self.assertEqual(data["backend"], "subprocess")
        self.assertEqual(self.task_row("sub-detached")["state"], "running")

    def test_row06_herdr_backend(self) -> None:
        data = self.run_direct("herdr-plain", backend="herdr", fake=FakeHerdr)
        self.assertEqual(data["backend"], "herdr")

    def test_row06_herdr_spawn_and_workspace_and_session_flags(self) -> None:
        for flag, value in (("--spawn", None), ("--workspace", "w-1"), ("--herdr-session", "s-1")):
            with self.subTest(flag=flag):
                task_id = "herdr" + flag.replace("--", "-")
                extra = (flag,) if value is None else (flag, value)
                data = self.run_direct(task_id, *extra, backend=None, fake=FakeHerdr)
                self.assertEqual(data["backend"], "herdr")
                FakeHerdr.plans = []

    def test_row07_tmux_backend(self) -> None:
        data = self.run_direct("tmux-plain", backend="tmux", fake=FakeTmux)
        self.assertEqual(data["backend"], "tmux")

    def test_row08_container_backend(self) -> None:
        data = self.run_direct("container-plain", backend="container", fake=FakeContainer)
        self.assertEqual(data["backend"], "container")

    def test_row09_auto_backend_shares_the_same_gate(self) -> None:
        data = self.run_direct("auto-plain", backend=None, fake=FakeInPlace)
        self.assertEqual(data["backend"], "inplace")

    def test_every_direct_backend_refuses_before_launch_when_everything_is_cooling(self) -> None:
        self.cut("direct-all", "tool-a")
        for tool in ("tool-a", "tool-b", "tool-c"):
            self.mark(tool)
        before = self.snapshot("direct-all")
        fakes = (FakeInPlace, FakeSubprocess, FakeHerdr, FakeTmux, FakeContainer)
        for backend in ("inplace", "subprocess", "herdr", "tmux", "container", None):
            with self.subTest(backend=backend):
                code, data, err = self.run_cli("direct-all", backend=backend)
                self.assertNotEqual(code, 0)
                self.assertIn("pitloop cooldown clear tool-a", err)
        self.assertEqual([fake.plans for fake in fakes], [[]] * len(fakes))
        self.assertEqual(self.snapshot("direct-all"), before)


class Row10McpDispatchTests(RunSkipCase):
    def test_row10_dispatch_launch_flows_through_run_pool_and_skips_the_cooled_down_tool(self) -> None:
        self.mark("tool-a")
        fake = mock.Mock(return_value=subprocess.CompletedProcess(
            [], 0, stdout='{"pane_id": "p-7", "backend": "pool"}\n', stderr=""))
        self.server.runner = fake
        payload, is_error = self.call("pitloop_dispatch", {
            "task_id": "mcp-skip", "repo": str(self.repo), "goal": "Add a helper module", "allowed_paths": ["src/"],
            "acceptance_cmd": f"{sys.executable} -c \"import sys; sys.exit(0)\"", "tier": 2,
            "executor": "tool-a", "launch": True,
        })
        self.assertFalse(is_error, payload)
        argv = fake.call_args.args[0]
        self.assertIn("--pool", argv)
        self.assertEqual(argv[argv.index("--executor") + 1], "tool-a")  # dispatch itself stays untouched
        self.assertEqual(self.author("mcp-skip")[0], "tool-a")
        # Replay the exact argv through the real CLI pool parent, then run its nested child.
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "ExecutorPoolBackend", FakePool), \
                mock.patch.object(cli, "resolve_pool_session", return_value=""), \
                mock.patch.object(cli, "resolve_pool_tab", return_value=""), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(list(argv[argv.index("pitloop.cli") + 1:]))
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertIn("pitloop cooldown clear tool-a", stderr.getvalue())
        self.assert_plan(FakePool.plans[0])
        self.assertEqual(json.loads(stdout.getvalue().strip().splitlines()[-1])["failover"]["to_executor"], "tool-b")
        code, out, err = self.run_child_full(self.child_argv())
        self.assertEqual(code, 0, err)
        self.assert_persisted("mcp-skip")
        self.commit_work(self.worktree("mcp-skip"))
        self.assert_opposite_reviewers("mcp-skip", "tool-b")


class FixRoundAndScopeConditionTests(RunSkipCase):
    def test_scope_s2_fix_round_reruns_the_replacement_in_the_same_worktree_with_prior_work_intact(self) -> None:
        self.cut("fix-round", "tool-a")
        code, data, err = self.run_cli("fix-round", backend="inplace")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.author("fix-round"), ("tool-a", "tool-a-model"))
        worktree = self.worktree("fix-round")
        first = self.commit_work(worktree, "VALUE = 42\n")
        self.mark("tool-a")
        FakeInPlace.plans = []
        FakeInPlace.work = lambda plan: self.commit_work(Path(plan.cwd), "VALUE = 43\n", "src/second.py")
        code, data, err = self.run_cli("fix-round", backend="inplace")
        self.assertEqual(code, 0, err)
        self.assert_failover(data["failover"])
        self.assert_switch_line(err)
        self.assertEqual(len(FakeInPlace.plans), 1)
        self.assertEqual(Path(FakeInPlace.plans[0].cwd).resolve(), worktree.resolve())
        self.assert_plan(FakeInPlace.plans[0])
        self.assertEqual(self.worktree("fix-round"), worktree)
        history = _git(worktree, "log", "--format=%H").splitlines()
        self.assertIn(first, history)
        self.assertEqual(history[1], first)  # the replacement's commit sits on top of the prior one
        self.assertEqual((worktree / "src" / "app.py").read_text(encoding="utf-8"), "VALUE = 42\n")
        self.assertTrue((worktree / "src" / "second.py").is_file())
        self.assert_persisted("fix-round")
        self.assert_opposite_reviewers("fix-round", "tool-b")

    def test_scope_s3_one_switch_one_hop_never_counts_a_review_round_or_an_attempt(self) -> None:
        for label, kwargs in (("inplace", {"backend": "inplace"}), ("subprocess", {"backend": "subprocess"}),
                              ("pool", {"pool": True})):
            with self.subTest(path=label):
                task_id = f"hop-{label}"
                self.cut(task_id, "tool-a")
                self.mark("tool-a")
                before = self.task_row(task_id)
                code, data, err = self.run_cli(task_id, **kwargs)
                self.assertEqual(code, 0, err)
                if label == "pool":
                    code, _, err = self.run_child_full(self.child_argv())
                    self.assertEqual(code, 0, err)
                after = self.task_row(task_id)
                self.assertEqual((after["review_rounds"], after["attempt_id"]), (before["review_rounds"], before["attempt_id"]))
                self.assertEqual(self.events(task_id).count("run:failover"), 1)
                self.assertEqual(after["executor"], "tool-b")
        # A dry run changes neither counter either.
        self.cut("hop-dry", "tool-a")
        before = self.task_row("hop-dry")
        self.cli("run", "hop-dry", "--backend", "inplace", "--dry-run")
        self.assertEqual(self.task_row("hop-dry"), before)

    def test_scope_s1_both_the_switch_line_and_the_refusal_name_the_clear_command(self) -> None:
        self.prepared("s1")
        code, data, err = self.run_cli("s1", backend="inplace")
        self.assertIn("pitloop cooldown clear tool-a", self.switch_line(err))
        self.mark("tool-b")
        self.mark("tool-c")
        code, data, err = self.run_cli("s1", backend="inplace")
        self.assertNotEqual(code, 0)
        self.assertIn("pitloop cooldown clear tool-a", err)


class DerivedModeAndHygieneTests(RunSkipCase):
    config_payload = {"harnesses": HARNESSES, "defaults": {"failover_cooldown_sec": 900}}

    def test_derived_mode_picks_a_registered_tool_from_another_family_and_keeps_the_reviewer_last(self) -> None:
        from ocx.critic import resolve_critic_target
        self.prepared("derived")
        reviewer = resolve_critic_target("tool-a", custom_harnesses=self.cfg.harnesses)[0]
        code, out, err = self.cli("run", "derived", "--backend", "inplace", "--dry-run", "--json")
        self.assertEqual(code, 0, err)
        info = json.loads(out)["failover"]
        self.assertEqual(info["mode"], "derived")
        self.assertNotEqual(self.registry[info["to_executor"]].family, "fam-a")
        self.assertIn(info["to_executor"], ("tool-b", "tool-c"))
        self.assertNotEqual(info["to_executor"], reviewer)  # another candidate exists, so independence holds


class TailBoundLoopTests(align._IsolatedUnitCase):
    """The automatic loop detector looks only at the final tail of stderr (and of stdout on a failure)."""

    def worker_step(self, stderr: str) -> dict[str, Any]:
        return {"exit_code": 1, "stdout": "", "stderr": stderr}

    def test_early_rate_limit_warning_then_five_more_lines_and_an_ordinary_crash_does_not_switch(self) -> None:
        stderr = "warn: 429 rate limit seen once, retried\n" + "\n".join(f"step {i} ok" for i in range(5)) \
            + "\nAssertionError: bad value"
        rig = align.Rig({"tool-a": [self.worker_step(stderr)]})
        report, err = self.run_loop(rig, align._envelope(failover=("tool-b",)), **self.cooldown_kwargs())
        self.assertEqual([call[1] for call in rig.calls], ["tool-a"])
        self.assertFalse(self.cooldowns.exists())
        self.assertEqual(report["failovers"], [])
        self.assertNotIn("loop failover", err)

    def test_a_real_quota_error_followed_by_a_long_traceback_parks_instead_of_switching(self) -> None:
        stderr = align.QUOTA_STDERR + "\n" + "\n".join(f'  File "x.py", line {i}, in step' for i in range(8)) \
            + "\nRuntimeError: later failure"
        rig = align.Rig({"tool-a": [self.worker_step(stderr)]})
        report, err = self.run_loop(rig, align._envelope(failover=("tool-b",)), **self.cooldown_kwargs())
        self.assertEqual([call[1] for call in rig.calls], ["tool-a"])
        self.assertFalse(self.cooldowns.exists())
        self.assertIn("t1", report["parked_tasks"])
        self.assertEqual(report["failovers"], [])

    def test_a_quota_error_in_the_final_tail_records_an_automatic_cooldown_and_switches(self) -> None:
        for label, stderr in (
            ("last line", "setup ok\n" + align.QUOTA_STDERR),
            ("fifth line from the end", "\n".join([align.QUOTA_STDERR, "a", "b", "c", "d"])),
        ):
            with self.subTest(case=label):
                self.cooldowns.unlink(missing_ok=True)
                rig = align.Rig({"tool-a": [self.worker_step(stderr)]})
                report, _ = self.run_loop(rig, align._envelope(failover=("tool-b",)), **self.cooldown_kwargs())
                self.assertEqual(report["status"], "completed")
                self.assertEqual([call[1] for call in rig.calls], ["tool-a", "tool-b"])
                self.assertEqual(load_active_cooldowns(path=self.cooldowns)["fam-a"].source, "automatic")

    def test_the_tail_is_also_bounded_by_characters(self) -> None:
        stderr = align.QUOTA_STDERR + " " + "x" * 600  # one long line: the phrase falls outside the last 500 characters
        self.assertFalse(loop_signal(1, stderr, ""))
        self.assertTrue(loop_signal(1, "x" * 600 + " " + align.QUOTA_STDERR, ""))

    def test_signal_rules_for_stderr_and_stdout(self) -> None:
        late = "\n".join(f"ok {i}" for i in range(6))
        self.assertFalse(loop_signal(0, "429 rate limit\n" + late, ""))
        self.assertTrue(loop_signal(0, late + "\n429 rate limit", ""))  # exit 0 with a stderr tail phrase stays True
        self.assertTrue(loop_signal(1, "", "x\nError: HTTP 429 too many requests"))
        self.assertFalse(loop_signal(0, "", "x\nError: HTTP 429 too many requests"))


def loop_signal(exit_code: int | None, stderr: str, stdout: str) -> bool:
    from ocx.loop_engine import _quota_signal_in_stderr_or_tail
    return _quota_signal_in_stderr_or_tail(exit_code, stderr, stdout)


class ConfigTrimTests(unittest.TestCase):
    def test_failover_executors_are_trimmed_then_deduplicated_and_blanks_stay_refused(self) -> None:
        from ocx.config import _failover_executors
        self.assertEqual(_failover_executors([" tool-a ", "tool-a", " tool-b"], HARNESSES), ("tool-a", "tool-b"))
        self.assertEqual(_failover_executors(["tool-b", "tool-a"], HARNESSES), ("tool-b", "tool-a"))
        for bad in ([""], ["   "], ["tool-a", " "], [1], "tool-a", ["no-such-tool"], [" no-such-tool "]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _failover_executors(bad, HARNESSES)

    def test_a_padded_config_entry_loads_trimmed(self) -> None:
        with contextlib.ExitStack() as stack:
            tmp = Path(stack.enter_context(__import__("tempfile").TemporaryDirectory()))
            path = tmp / "config.json"
            path.write_text(json.dumps({
                "harnesses": HARNESSES, "defaults": {"failover_executors": [" tool-b ", "tool-b", " tool-c"]},
            }), encoding="utf-8")
            self.assertEqual(load_config(path).default_failover_executors, ("tool-b", "tool-c"))


class PublicHygieneTests(unittest.TestCase):
    def readme_section(self) -> str:
        readme = (ROOT / "docs" / "QUOTA-FAILOVER.md").read_text(encoding="utf-8")
        return readme.split("### Quota failover settings", 1)[1].split("\n---\n", 1)[0]

    def backlog_item(self, label: str) -> str:
        rows = [line for line in (ROOT / "BACKLOG.md").read_text(encoding="utf-8").splitlines()
                if line.startswith(f"| **{label}**")]
        self.assertEqual(len(rows), 1, label)
        return rows[0]

    def assert_no_vendor_words(self, text: str, where: str) -> None:
        lowered = text.lower()
        for word in FORBIDDEN_VENDOR_WORDS:
            self.assertIsNone(re.search(rf"\b{re.escape(word)}\b", lowered), (where, word))

    def test_readme_section_has_no_vendor_names_or_internal_labels(self) -> None:
        text = self.readme_section()
        self.assert_no_vendor_words(text, "README failover section")
        import importlib.util as _ilu
        import json as _json
        import tempfile as _tempfile
        spec = _ilu.spec_from_file_location(
            "commit_msg_hygiene", Path(__file__).resolve().parents[1] / "scripts" / "commit_msg_hygiene.py")
        hygiene = _ilu.module_from_spec(spec)
        spec.loader.exec_module(hygiene)
        with _tempfile.TemporaryDirectory() as hygiene_tmp:
            env = {"HOME": hygiene_tmp}
            self.assertIsNone(hygiene.load_hygiene_config(Path(hygiene_tmp) / "absent.json", env))
            config_file = Path(hygiene_tmp) / "synthetic.json"
            config_file.write_text(_json.dumps({"blocked_words": ["acme-corp"], "blocked_regexes": [r"\bpacket-label-\d+\b"]}), encoding="utf-8")
            config = hygiene.load_hygiene_config(config_file, env)
            for subject in (text,):
                self.assertEqual(hygiene.scan_text(subject, None), [])
                self.assertEqual(hygiene.scan_text(subject, config), [])
                self.assertGreaterEqual(len(hygiene.scan_text(subject + "\nacme-corp\n", config)), 1)
                self.assertGreaterEqual(len(hygiene.scan_text(subject + "\npacket-label-7\n", config)), 1)
        self.assertNotIn("RULE-", text)

    def test_readme_documents_the_verbs_and_the_automatic_versus_manual_boundary(self) -> None:
        text = _normalize(self.readme_section()).replace("`", "")
        for command in ("pitloop cooldown mark", "pitloop cooldown clear", "pitloop cooldown status",
                        "pitloop loop start", "pitloop run", "pitloop status"):
            self.assertIn(command, text)
        self.assertIn("--ttl", text)
        self.assertIn("--all", text)
        lowered = text.lower()
        self.assertIn("pitloop loop start and headless pitloop run --backend subprocess --wait switch tools automatically", lowered)
        self.assertIn("manual", lowered)
        self.assertIn("no tool's live limit output has been verified", lowered)
        self.assertNotIn("not automatic yet", lowered)
        self.assertNotIn("never detects a quota error by itself", lowered)
        for launch in ("--pool", "inplace", "herdr", "tmux", "container", "--backend subprocess --wait"):
            self.assertIn(launch, text)

    def test_readme_states_the_tail_bound_trade_off(self) -> None:
        text = _normalize(self.readme_section()).replace("`", "").lower()
        self.assertIn("last 5 non-empty lines", text)
        self.assertIn("500 characters", text)
        self.assertIn("stderr", text)
        self.assertIn("non-zero exit", text)
        self.assertIn("park", text)

    def test_readme_keeps_the_provider_family_boundaries_and_the_demo_line(self) -> None:
        text = self.readme_section()
        for boundary in ("not per account", "never pick or block a reviewer", "autofix", "defaults.failover_executors",
                         "defaults.failover_cooldown_sec", "PITLOOP_FAILOVER_COOLDOWN_PATH"):
            self.assertIn(boundary, text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("\nPYTHONPATH=src python3 -B examples/cross-harness-demo/demo.py\n", readme)

    def test_backlog_items_are_public_plain_english(self) -> None:
        for label in ("BL-07", "BL-08"):
            item = self.backlog_item(label)
            self.assertGreater(len(item.strip()), 80, label)
            self.assert_no_vendor_words(item, label)
            self.assertNotIn("RULE-", item)
            self.assertIsNone(re.search(r"\b[0-9a-f]{8}\b", item), label)  # no ruling hashes
            self.assertIsNone(re.search(r"\d{4}-\d{2}-\d{2}|\d{2}:\d{2}", item), label)  # no timestamps
            import importlib.util as _ilu
            import json as _json
            import tempfile as _tempfile
            spec = _ilu.spec_from_file_location(
                "commit_msg_hygiene", Path(__file__).resolve().parents[1] / "scripts" / "commit_msg_hygiene.py")
            hygiene = _ilu.module_from_spec(spec)
            spec.loader.exec_module(hygiene)
            with _tempfile.TemporaryDirectory() as hygiene_tmp:
                env = {"HOME": hygiene_tmp}
                self.assertIsNone(hygiene.load_hygiene_config(Path(hygiene_tmp) / "absent.json", env))
                config_file = Path(hygiene_tmp) / "synthetic.json"
                config_file.write_text(_json.dumps({"blocked_words": ["acme-corp"], "blocked_regexes": [r"\bpacket-label-\d+\b"]}), encoding="utf-8")
                config = hygiene.load_hygiene_config(config_file, env)
                for subject in (item,):
                    self.assertEqual(hygiene.scan_text(subject, None), [])
                    self.assertEqual(hygiene.scan_text(subject, config), [])
                    self.assertGreaterEqual(len(hygiene.scan_text(subject + "\nacme-corp\n", config)), 1)
                    self.assertGreaterEqual(len(hygiene.scan_text(subject + "\npacket-label-7\n", config)), 1)
        self.assertIn("probe", self.backlog_item("BL-07").lower())
        self.assertIn("pane", self.backlog_item("BL-07").lower())
        self.assertIn("same-vendor", self.backlog_item("BL-08").lower())
        self.assertIn("failover_reviewers", self.backlog_item("BL-08"))

    @staticmethod
    def pre_launch_gate_source() -> str:
        """The pre-launch skip block of _run, found by its shape (an `if raw_launch_id is None` statement)."""
        import ast
        import inspect
        import textwrap
        source = textwrap.dedent(inspect.getsource(cli._run))
        tree = ast.parse(source)
        found = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name) and node.test.left.id == "raw_launch_id"
            and len(node.test.ops) == 1 and isinstance(node.test.ops[0], ast.Is)
            and isinstance(node.test.comparators[0], ast.Constant) and node.test.comparators[0].value is None
        ]
        assert len(found) == 1, "the pre-launch skip block must be a single 'if raw_launch_id is None' statement"
        segment = ast.get_source_segment(source, found[0])
        assert segment, "could not read the pre-launch skip block"
        return segment

    def test_new_source_code_adds_no_vendor_names(self) -> None:
        import inspect
        from ocx import config as ocx_config, loop_engine
        pieces = [
            inspect.getsource(obj) for obj in (
                cli._cooldown, cli._parse_cooldown_ttl_sec, cli._affected_tools_for_family,
                cli._cooldown_config_for_read, cli._validate_failover_reason, cli._record_failover_event,
                ocx_config._failover_executors, loop_engine._quota_signal_in_stderr_or_tail,
                mcp_server.PitloopMcpServer._tool_status,
            )
        ]
        # Everything this packet added to the large run command, when the base commit is reachable.
        base = "5a240d7ee61945020eb883e0a08336d91bef8cb1"
        reachable = subprocess.run([GIT, "-C", str(ROOT), "cat-file", "-e", f"{base}^{{commit}}"],
                                   capture_output=True, check=False).returncode == 0
        if reachable:
            # The engine moved from src/ocx to src/pitloop after the base: compare each base blob with its current file.
            for name in ("cli.py", "mcp_server.py"):
                diff = subprocess.run(
                    [GIT, "-C", str(ROOT), "diff", "-U0", f"{base}:src/ocx/{name}", "--", f"src/pitloop/{name}"],
                    capture_output=True, text=True, check=True,
                ).stdout
                pieces.append("\n".join(
                    line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")
                ))
        pieces.append(self.pre_launch_gate_source())
        self.assert_no_vendor_words("\n".join(pieces), "added source")


if __name__ == "__main__":
    unittest.main()
