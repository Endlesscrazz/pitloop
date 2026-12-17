"""Offline browser routing regressions and an opt-in $0 localhost live probe."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ocx.adapters import (
    AgyAdapter, ClaudeAdapter, CodexAdapter, GeminiAdapter, build_headless_argv,
    codex_mcp_disable_args,
)
from ocx.config import load_config, resolve_project_config, save_config
from ocx.critic import build_critic_command
from ocx.gate_policy import _effective_mcp_allowlist, resolve_browser_mcp_server
from ocx.sandbox_browser import (
    SANDBOX_BROWSER_NOTE_MARKER, attach_sandbox_browser_note, codex_browser_mcp_configured,
    detect_sandbox_browser_crash, effective_executor_mcp_allowlist, render_sandbox_browser_note,
)
from ocx.schema import TaskContract
from tests._pitloop_shim import install_pitloop_shim_for_module


def setUpModule() -> None:
    # CI has no installed `pitloop`; the launcher resolver needs a resolvable name (test-only shim).
    install_pitloop_shim_for_module()


class BrowserRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.codex_config = self.root / "config.toml"
        self.codex_config.write_text(
            '[mcp_servers.context7]\ncommand="context7"\n'
            '[mcp_servers.pitloop]\ncommand="pitloop"\n'
            '[mcp_servers.playwright]\ncommand="browser"\n'
            '[mcp_servers.other]\ncommand="other"\n', encoding="utf-8",
        )

    def config(self, data: dict):
        path = self.root / "pitloop.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return load_config(path)

    def contract(self, executor: str = "codex") -> TaskContract:
        return TaskContract(task_id="browser", project="demo", repo_root=str(self.root),
                            goal="Inspect the page", executor=executor)

    def test_config_empty_default_retains_optional_serialization(self) -> None:
        cfg = self.config({})
        self.assertEqual(cfg.default_browser_mcp_server, "")
        self.assertNotIn("browser_mcp_server", cfg.to_dict()["defaults"])
        self.assertEqual(resolve_browser_mcp_server(cfg, "demo"), "")

    def test_config_inheritance_override_and_round_trip(self) -> None:
        cfg = self.config({"defaults": {"browser_mcp_server": "playwright"}, "projects": {
            "empty": {"browser_mcp_server": ""}, "other": {"browser_mcp_server": "browser-2_A"},
        }})
        for project in (None, "unset", "empty"):
            self.assertEqual(resolve_project_config(cfg, project).browser_mcp_server, "playwright")
        self.assertEqual(resolve_browser_mcp_server(cfg, "other"), "browser-2_A")
        path = self.root / "saved.json"
        save_config(cfg, path)
        self.assertEqual(load_config(path).to_dict(), cfg.to_dict())

    def test_config_rejects_invalid_names_and_non_strings_at_both_levels(self) -> None:
        for value in (" ", " playwright", "browser ", "a.b", "a/b", "a\nb", 1, False, None, [], {}):
            for data, label in (
                ({"defaults": {"browser_mcp_server": value}}, "defaults.browser_mcp_server"),
                ({"projects": {"demo": {"browser_mcp_server": value}}}, "projects.demo.browser_mcp_server"),
            ):
                with self.subTest(value=value, label=label), self.assertRaisesRegex(ValueError, label):
                    self.config(data)

    def test_allowlist_normalizes_and_preserves_order(self) -> None:
        self.assertEqual(effective_executor_mcp_allowlist(
            [" context7 ", "pitloop", "context7", "", " "], " playwright ",
        ), ("context7", "pitloop", "playwright"))
        self.assertEqual(effective_executor_mcp_allowlist(["playwright", "playwright"], "playwright"),
                         ("playwright",))

    def test_empty_allowlist_never_disables_other_servers(self) -> None:
        for allowlist in ((), (" ",)):
            self.assertEqual(effective_executor_mcp_allowlist(allowlist, "playwright"), ())
            self.assertEqual(codex_mcp_disable_args(allowlist, browser_mcp_server="playwright",
                                                  codex_config_path=self.codex_config), [])

    def test_codex_preserves_browser_and_sandbox_with_revert_control(self) -> None:
        kwargs = dict(prompt_text="Inspect the page.", restricted=True,
                      mcp_allowlist=("context7", "pitloop"), codex_config_path=self.codex_config)
        plan = CodexAdapter().build_launch_plan(self.contract(), browser_mcp_server="playwright", **kwargs)
        control = CodexAdapter().build_launch_plan(self.contract(), **kwargs)
        disabled = "mcp_servers.playwright.enabled=false"
        self.assertNotIn(disabled, plan.argv)
        self.assertIn(disabled, control.argv)
        for candidate in (plan, control):
            self.assertIn("mcp_servers.other.enabled=false", candidate.argv)
            self.assertEqual(candidate.argv[candidate.argv.index("--sandbox") + 1], "workspace-write")
            self.assertIn("workspace-write", build_headless_argv(candidate))

    def test_critic_does_not_gain_executor_browser_route(self) -> None:
        cfg = self.config({"defaults": {"browser_mcp_server": "playwright",
                                        "executor_mcp_allowlist": ["context7", "pitloop"]}})
        allowed = _effective_mcp_allowlist(cfg, "demo")
        self.assertEqual(allowed, ("context7", "pitloop"))
        command = build_critic_command("codex", None, self.root, "review", mcp_allowlist=allowed,
                                       codex_config_path=self.codex_config)
        self.assertIn("mcp_servers.playwright.enabled=false", command)

    def test_configured_server_requires_enabled_table(self) -> None:
        for content, expected in (
            ('[mcp_servers.playwright]\ncommand="browser"', True),
            ('[mcp_servers.playwright]\nenabled=true', True),
            ('[mcp_servers.playwright]\nenabled=false', False),
            ('[mcp_servers]\nplaywright="not a table"', False),
            ('mcp_servers=[]', False), ('[mcp_servers.other]', False), ('broken=[', False),
        ):
            with self.subTest(content=content):
                self.codex_config.write_text(content, encoding="utf-8")
                self.assertEqual(codex_browser_mcp_configured(
                    "playwright", codex_config_path=self.codex_config,
                ), expected)

    def test_configured_server_fails_closed_on_missing_unreadable_and_empty(self) -> None:
        self.assertFalse(codex_browser_mcp_configured(""))
        self.assertFalse(codex_browser_mcp_configured("playwright", codex_config_path=self.root / "missing"))
        with patch.object(Path, "read_text", side_effect=PermissionError):
            self.assertFalse(codex_browser_mcp_configured("playwright", codex_config_path=self.codex_config))
        self.codex_config.write_bytes(b"\xff")
        self.assertFalse(codex_browser_mcp_configured("playwright", codex_config_path=self.codex_config))

    def test_configured_server_respects_codex_home(self) -> None:
        with patch.dict(os.environ, {"CODEX_HOME": str(self.root)}):
            self.assertTrue(codex_browser_mcp_configured("playwright"))

    def test_all_adapters_attach_once_and_keep_exact_prompt_slots(self) -> None:
        for adapter in (CodexAdapter(), ClaudeAdapter(), AgyAdapter(), GeminiAdapter()):
            with self.subTest(adapter=adapter.kind):
                kwargs = {"codex_config_path": self.codex_config} if adapter.kind == "codex" else {}
                contract = self.contract(adapter.kind)
                plan = adapter.build_launch_plan(contract, prompt_text="Inspect.", restricted=True,
                                                 browser_mcp_server="playwright", **kwargs)
                self.assertEqual(plan.prompt_text.count(SANDBOX_BROWSER_NOTE_MARKER), 1)
                self.assertIn("Use the playwright MCP tool", plan.prompt_text)
                start, end = plan.herdr_prompt_slot
                token, = plan.herdr_args[start:end]
                self.assertEqual(token, ("--prompt-interactive=" if adapter.kind in ("agy", "gemini") else "")
                                 + plan.prompt_text)
                self.assertIn(token, plan.argv)
                again = adapter.build_launch_plan(contract, prompt_text=plan.prompt_text, restricted=True, **kwargs)
                self.assertEqual(again.prompt_text, plan.prompt_text)
                if adapter.kind in ("agy", "gemini"):
                    self.assertIn("--sandbox", plan.argv)

    def test_unrestricted_prompts_and_empty_prompts_are_unchanged(self) -> None:
        for adapter in (CodexAdapter(), ClaudeAdapter(), AgyAdapter(), GeminiAdapter()):
            for prompt in ("Inspect.\n", "", " \n"):
                with self.subTest(adapter=adapter.kind, prompt=prompt):
                    plan = adapter.build_launch_plan(self.contract(adapter.kind), prompt_text=prompt,
                                                     browser_mcp_server="playwright")
                    self.assertEqual(plan.prompt_text, prompt or None)
                    self.assertNotIn(SANDBOX_BROWSER_NOTE_MARKER, " ".join(plan.argv))
            plan = adapter.build_launch_plan(self.contract(adapter.kind), prompt_text=" \n", restricted=True)
            self.assertEqual(plan.prompt_text, " \n")

    def test_restricted_loop_conversion_keeps_sandbox_and_exact_browser_note(self) -> None:
        from ocx.cli import _headless_loop_argv

        for adapter in (CodexAdapter(), ClaudeAdapter(), AgyAdapter(), GeminiAdapter()):
            with self.subTest(adapter=adapter.kind):
                plan = adapter.build_launch_plan(self.contract(adapter.kind), prompt_text="Inspect.",
                                                 restricted=True, browser_mcp_server="playwright")
                argv = _headless_loop_argv(plan, self.root, restricted=True)
                self.assertEqual(sum(SANDBOX_BROWSER_NOTE_MARKER in token for token in argv), 1)
                self.assertTrue(any(token == plan.prompt_text or token == "--prompt=" + plan.prompt_text
                                    for token in argv))
                if adapter.kind in ("codex", "agy", "gemini"):
                    self.assertIn("--sandbox", argv)
                    self.assertIn("--sandbox", _headless_loop_argv(plan, self.root))
                if adapter.kind == "agy":
                    self.assertNotIn("--dangerously-skip-permissions", argv)
                if adapter.kind == "gemini":
                    self.assertEqual(argv[argv.index("--approval-mode") + 1], "auto_edit")

    def test_missing_or_disabled_codex_browser_uses_fallback(self) -> None:
        for path in (self.root / "missing", self.codex_config):
            self.codex_config.write_text('[mcp_servers.playwright]\nenabled=false', encoding="utf-8")
            plan = CodexAdapter().build_launch_plan(self.contract(), prompt_text="Inspect.", restricted=True,
                                                    browser_mcp_server="playwright", codex_config_path=path)
            self.assertNotIn("Use the playwright MCP tool", plan.prompt_text)
            self.assertIn("if available in this session", plan.prompt_text)

    def test_note_contains_complete_stop_rule_and_fallback(self) -> None:
        note = render_sandbox_browser_note()
        for phrase in ("at most one", "Do not retry other browser engines or channels", "planner",
                       "Permission denied (1100)", "_RegisterApplication / SIGABRT",
                       "browser has been closed", "Chromium, Chrome, WebKit, Firefox, Playwright CLI"):
            self.assertIn(phrase, note)
        self.assertEqual(attach_sandbox_browser_note("", restricted=True), "")

    def test_executor_launch_kwargs_do_not_change_critic_policy(self) -> None:
        from ocx.cli import _executor_browser_kwargs
        cfg = self.config({"defaults": {"browser_mcp_server": "playwright",
                                        "executor_mcp_allowlist": ["context7", "pitloop"]}})
        for adapter in (CodexAdapter(), ClaudeAdapter(), AgyAdapter(), GeminiAdapter()):
            kwargs = _executor_browser_kwargs(adapter, cfg, "demo")
            self.assertEqual(kwargs["browser_mcp_server"], "playwright")
            self.assertEqual("mcp_allowlist" in kwargs, adapter.kind == "codex")
        self.assertEqual(_effective_mcp_allowlist(cfg, "demo"), ("context7", "pitloop"))

    def test_cli_dispatch_hash_tracks_the_exact_restricted_prompt(self) -> None:
        import hashlib
        from ocx import cli, middleware
        from tests import test_provider_identity as fixtures

        fixture = fixtures.CliLessonDeliveryTests("test_enabled_cut_then_pool_run_dispatches_the_rendered_prompt")
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        plans = []

        class RecordingPool(fixtures.FakePool):
            """Records the parent plan; the pane then runs the nested in-place --launch-id run."""

            def launch(self, plan, **kwargs):
                plans.append(plan)
                return super().launch(plan, **kwargs)

        for restricted in (False, True):
            task_id = "restricted" if restricted else "parity"
            payload = fixture.cut(task_id, {"PITLOOP_AUTO_MW": "1"}, "--goal", "Inspect OAuth. " * 400)
            path = Path(payload["prompt_path"])
            self.assertGreater(path.stat().st_size, 4096)
            rendered_hash = middleware.read_delivery_record(path)["rendered"]["prompt_sha256"]
            with patch.object(cli, "ExecutorPoolBackend", RecordingPool), \
                    patch.object(cli, "resolve_pool_session", return_value=""), \
                    patch.object(cli, "resolve_pool_tab", return_value=""):
                code, out, err = fixtures.run_cli([
                    "--db", str(fixture.db), "--state-out", str(fixture.st), "run", task_id,
                    "--project", "cli-repo", "--pool", "--inline-prompt", "--json",
                    *(["--restricted"] if restricted else []),
                ])
            self.assertEqual(code, 0, out + err)
            plan = plans[-1]
            record = middleware.read_delivery_record(path)
            # Deferred pool confirmation: the nested run confirmed the claimed launch and wrote
            # the record; its worker received exactly the parent's prompt.
            self.assertEqual(record["dispatched"]["launcher"], "cli:run:inplace")
            self.assertEqual(fixtures.PaneWorkerProcess.started[-1], list(plan.argv))
            self.assertEqual(_pool_claim(fixture.db, task_id), ("confirmed", "exited"))
            self.assertEqual(record["dispatched"]["prompt_sha256"],
                             hashlib.sha256(plan.prompt_text.encode("utf-8")).hexdigest())
            self.assertEqual(record["rendered"]["prompt_sha256"], rendered_hash)
            self.assertEqual(SANDBOX_BROWSER_NOTE_MARKER in plan.prompt_text, restricted)
            self.assertEqual(record["dispatched"]["matches_rendered"], not restricted)

    def _assert_large_builtin_pointer_parity(self, *, restricted: bool, mutate_spec: bool = False) -> None:
        from ocx import cli, middleware
        from tests import test_provider_identity as fixtures

        fixture = fixtures.CliLessonDeliveryTests("test_enabled_cut_then_pool_run_dispatches_the_rendered_prompt")
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        plans = []

        class RecordingPool(fixtures.FakePool):
            def launch(self, plan, **kwargs):
                plans.append(plan)
                return super().launch(plan, **kwargs)

        for executor in ("codex", "claude", "agy", "gemini"):
            with self.subTest(executor=executor, restricted=restricted):
                task_id = f"pointer-{executor}"
                payload = fixture.cut(task_id, {"PITLOOP_AUTO_MW": "1"}, "--goal", "Inspect OAuth. " * 400)
                path = Path(payload["prompt_path"])
                self.assertGreater(path.stat().st_size, 4096)
                rendered_hash = middleware.read_delivery_record(path)["rendered"]["prompt_sha256"]
                if mutate_spec:
                    path.write_text(path.read_text(encoding="utf-8") + "\nChanged after cut.\n", encoding="utf-8")
                with patch.object(cli, "ExecutorPoolBackend", RecordingPool), \
                        patch.object(cli, "resolve_pool_session", return_value=""), \
                        patch.object(cli, "resolve_pool_tab", return_value=""):
                    code, out, err = fixtures.run_cli([
                        "--db", str(fixture.db), "--state-out", str(fixture.st), "run", task_id,
                        "--project", "cli-repo", "--executor", executor, "--pool", "--json",
                        *(["--restricted"] if restricted else []),
                    ])
                self.assertEqual(code, 0, out + err)
                plan = plans[-1]
                self.assertIn("## Specification (on disk)", plan.prompt_text)
                self.assertNotEqual(plan.prompt_text, path.read_text(encoding="utf-8"))
                record = middleware.read_delivery_record(path)
                self.assertEqual(record["dispatched"]["launcher"], "cli:run:inplace")
                self.assertEqual(fixtures.PaneWorkerProcess.started[-1], list(plan.argv))
                self.assertEqual(_pool_claim(fixture.db, task_id), ("confirmed", "exited"))
                self.assertEqual(record["dispatched"]["matches_rendered"], not mutate_spec)
                self.assertEqual(record["dispatched"]["prompt_sha256"], middleware.prompt_sha256(path))
                self.assertEqual(record["rendered"]["prompt_sha256"], rendered_hash)
                self.assertEqual(SANDBOX_BROWSER_NOTE_MARKER in plan.prompt_text, restricted)
                start, end = plan.herdr_prompt_slot
                token, = plan.herdr_args[start:end]
                self.assertEqual(token, ("--prompt-interactive=" if executor in ("agy", "gemini") else "")
                                 + plan.prompt_text)
                self.assertIn(token, plan.argv)

    def test_unrestricted_large_builtin_pointer_preserves_rendered_parity(self) -> None:
        self._assert_large_builtin_pointer_parity(restricted=False)

    def test_restricted_large_builtin_pointer_preserves_parity_and_wire_note(self) -> None:
        self._assert_large_builtin_pointer_parity(restricted=True)

    def test_large_builtin_pointer_still_reports_actual_spec_drift(self) -> None:
        self._assert_large_builtin_pointer_parity(restricted=False, mutate_spec=True)

    def test_repair_dispatch_preserves_browser_policy_and_delivers_note(self) -> None:
        from types import SimpleNamespace
        from ocx import cli
        from tests import test_worktree_sandbox_git_writes as fixtures

        fixture = fixtures.AutofixRepairRefGuardTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        config = fixture.root / "policy.json"
        config.write_text(json.dumps({"defaults": {"browser_mcp_server": "playwright",
                                                   "executor_mcp_allowlist": ["context7", "pitloop"]}}))
        calls = []

        def repair(command, **kwargs):
            calls.append((command, kwargs))
            return 0

        def loop(machine, task, *, repair_dispatcher, **kwargs):
            self.assertEqual(repair_dispatcher(task, "Inspect the browser.", 1), 0)
            return SimpleNamespace(passed=True, project=task.project, task_id=task.task_id,
                                   rounds_used=1, final_state="ready_to_merge", summary="fixture",
                                   to_dict=lambda: {})

        with patch.dict(os.environ, {"OCX_CONFIG_PATH": str(config), "CODEX_HOME": str(self.root)}), \
                patch.object(cli, "run_guarded_host_repair", side_effect=repair), \
                patch.object(cli, "run_autofix_loop", side_effect=loop):
            self.assertEqual(fixture.main("cut", fixtures.TASK_ID, "--repo", str(fixture.repo),
                                          "--executor", "codex", "--goal", "Inspect.", "--json"), 0)
            self.assertEqual(fixture.main("autofix", fixtures.TASK_ID, "--restricted"), 0)
        command, kwargs = calls[0]
        self.assertNotIn("mcp_servers.playwright.enabled=false", command)
        self.assertIn("mcp_servers.other.enabled=false", command)
        self.assertIn(SANDBOX_BROWSER_NOTE_MARKER, kwargs["stdin_text"])
        self.assertEqual(command[command.index("--sandbox") + 1], "workspace-write")

    def test_custom_prompt_file_manifest_keeps_source_file_fingerprint(self) -> None:
        import hashlib
        from ocx import middleware
        from tests import test_provider_identity as fixtures

        fixture = fixtures._PoolRunCase()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        config = json.loads(fixture.config.read_text())
        config["harnesses"]["aider"] = {
            "family": "anthropic", "executable": "fixture", "default_model": "sonnet",
            "argv_template": ["--model", "{model}", "--prompt-file={prompt_file}"],
        }
        config["shunt"] = {"max_inline_prompt_bytes": 1024}
        fixture.config.write_text(json.dumps(config), encoding="utf-8")
        plans = []

        class FilePool(fixtures.FakePool):
            def launch(self, plan, **kwargs):
                plans.append(plan)
                return super().launch(plan, **kwargs)

        fixture.cut_and_run("file-prompt", FilePool, cut_args=("--goal", "Inspect. " * 1000))
        plan = plans[0]
        path = Path(plan.prompt_path)
        self.assertNotIn(plan.prompt_text, plan.argv)
        self.assertIn("--prompt-file=" + str(path), plan.argv)
        record = middleware.read_delivery_record(path)
        self.assertEqual(record["dispatched"]["launcher"], "cli:run:inplace")
        self.assertEqual(fixtures.PaneWorkerProcess.started[-1], list(plan.argv))
        self.assertEqual(_pool_claim(fixture.db, "file-prompt"), ("confirmed", "exited"))
        self.assertEqual(record["dispatched"]["prompt_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertTrue(record["dispatched"]["matches_rendered"])


def _pool_claim(db: Path, task_id: str) -> tuple[str, str | None]:
    """(claim_status, outcome) of the task's one worker launch claim from the pool handoff."""
    import sqlite3

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT claim_status, outcome FROM launch_claims WHERE task_id = ? AND role = 'worker'", (task_id,),
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1, rows
    return rows[0]


def _synthetic_stop_worker(command: list[str]) -> dict:
    """A worker fixture obeys the emitted rule and reports the first launch failure."""
    engines: list[str] = []
    note = render_sandbox_browser_note()
    for engine in ("chromium", "firefox", "webkit"):
        engines.append(engine)
        done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=10)
        signature = detect_sandbox_browser_crash(done.stdout + done.stderr)
        if signature and "at most one" in note:
            return {"attempts": len(engines), "engines": engines, "signature": signature,
                    "report": "Sandbox limit: use browser MCP or report to planner."}
    raise AssertionError("Worker did not obey the sandbox stop rule")


class LoopCallbackBrowserTests(unittest.TestCase):
    def setUp(self) -> None:
        from tests import test_provider_identity as fixtures

        home = fixtures._HomeCase()
        self.addCleanup(home.doCleanups)
        home.setUp()
        self.home = home.tmp
        config = Path(os.environ["CODEX_HOME"]) / "config.toml"
        config.parent.mkdir(parents=True)
        config.write_text('[mcp_servers.playwright]\ncommand="browser"\n'
                          '[mcp_servers.other]\ncommand="other"\n', encoding="utf-8")

    def _launch(self, executor: str, *, restricted: bool = False, capabilities: bool = False):
        from argparse import Namespace
        from dataclasses import replace
        from ocx import cli
        from ocx.loop_engine import compute_hook_set_hash, load_goal_envelope_toml
        from ocx.state_machine import TaskStateMachine
        from tests import test_v11_cli_wiring as fixtures

        fixture = fixtures.ExecuteHarness()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.write_goal([fixture.task("browser-loop", "src/a.py", executor=executor)])
        envelope = load_goal_envelope_toml(
            fixture.goal, spend_cap_usd=5.0, base_sha=fixture.git("rev-parse", "HEAD"),
            hook_set_hash=compute_hook_set_hash(()),
        )
        if capabilities:
            spec = envelope.tasks[0]
            envelope = replace(envelope, tasks=(replace(spec, goal=spec.goal + "\nCAPABILITIES: restricted"),))
        config = fixture.root / "policy.json"
        config.write_text(json.dumps({"defaults": {
            "browser_mcp_server": "playwright", "executor_mcp_allowlist": ["context7", "pitloop"],
        }}), encoding="utf-8")
        args = Namespace(db=fixture.db, state_out=fixture.state, config_path=config, restricted=restricted)
        machine = TaskStateMachine(fixture.db, fixture.state)
        self.addCleanup(machine.close)
        plans = []
        backend = fixtures.make_worker_backend(lambda plan, task_id, index: plans.append(plan))
        adapter = cli.get_adapter(executor)
        with patch.object(cli, "get_adapter", return_value=adapter), \
                patch.object(adapter, "build_launch_plan", wraps=adapter.build_launch_plan) as launch, \
                patch.object(cli, "SubprocessBackend", backend), \
                patch.object(cli, "ensure_claude_worktree_trusted"), \
                patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-loop-fixture",
                                        "UV_OFFLINE": "0", "npm_config_offline": "false"}):
            callbacks = cli._build_loop_callbacks(machine, envelope, args)
            result = callbacks["worker_fn"](envelope.tasks[0], 1, None)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(len(plans), 1)
        return plans[0], launch.call_args.kwargs

    def test_default_callbacks_keep_unrestricted_runtime(self) -> None:
        for executor in ("codex", "claude", "agy", "gemini"):
            with self.subTest(executor=executor):
                plan, kwargs = self._launch(executor)
                self.assertFalse(kwargs["restricted"])
                self.assertEqual(plan.env["OPENAI_API_KEY"], "synthetic-loop-fixture")
                self.assertEqual(plan.env["UV_OFFLINE"], "0")
                self.assertEqual(plan.env["npm_config_offline"], "false")
                self.assertNotIn(SANDBOX_BROWSER_NOTE_MARKER, plan.prompt_text)
                if executor in ("agy", "gemini"):
                    self.assertNotIn("--sandbox", plan.argv)

    def _assert_restricted_callbacks(self, *, restricted: bool = False, capabilities: bool = False) -> None:
        for executor in ("codex", "claude", "agy", "gemini"):
            with self.subTest(executor=executor):
                plan, kwargs = self._launch(executor, restricted=restricted, capabilities=capabilities)
                self.assertTrue(kwargs["restricted"])
                self.assertEqual(kwargs["browser_mcp_server"], "playwright")
                self.assertNotIn("OPENAI_API_KEY", plan.env)
                self.assertEqual(plan.env["UV_OFFLINE"], "1")
                self.assertEqual(plan.env["npm_config_offline"], "true")
                self.assertIn("Use the playwright MCP tool", plan.prompt_text)
                self.assertEqual(plan.prompt_text.count(SANDBOX_BROWSER_NOTE_MARKER), 1)
                self.assertTrue(any(token == plan.prompt_text or token == "--prompt=" + plan.prompt_text
                                    for token in plan.argv))
                if executor in ("codex", "agy", "gemini"):
                    self.assertIn("--sandbox", plan.argv)
                if executor == "codex":
                    self.assertEqual(kwargs["mcp_allowlist"], ("context7", "pitloop"))
                    self.assertEqual(plan.argv[plan.argv.index("--sandbox") + 1], "workspace-write")
                    self.assertNotIn("mcp_servers.playwright.enabled=false", plan.argv)
                    self.assertIn("mcp_servers.other.enabled=false", plan.argv)
                elif executor == "agy":
                    self.assertNotIn("--dangerously-skip-permissions", plan.argv)
                elif executor == "gemini":
                    self.assertEqual(plan.argv[plan.argv.index("--approval-mode") + 1], "auto_edit")

    def test_explicit_restriction_reaches_callbacks_and_runtime(self) -> None:
        self._assert_restricted_callbacks(restricted=True)

    def test_capabilities_restriction_reaches_callbacks_and_runtime(self) -> None:
        self._assert_restricted_callbacks(capabilities=True)


class CrashDetectionTests(unittest.TestCase):
    def test_mach_signatures(self) -> None:
        for output in ("Permission denied (1100)", "bootstrap_look_up failed: 1100"):
            self.assertEqual(detect_sandbox_browser_crash(output), "mach_permission_denied_1100")

    def test_window_server_abort_signatures(self) -> None:
        for clue in ("SIGABRT", "Abort trap", "window server", "LSOpen"):
            self.assertEqual(detect_sandbox_browser_crash("_RegisterApplication: " + clue),
                             "window_server_register_abort")

    def test_browser_closed_requires_startup_context(self) -> None:
        for output in ("browserType.launch: Target page, context or browser has been closed",
                       "Playwright: browser has been closed", "sandbox crash: browser has been closed"):
            self.assertEqual(detect_sandbox_browser_crash(output), "browser_closed_on_launch")

    def test_normal_failures_are_not_sandbox_browser_crashes(self) -> None:
        for output in ("pytest: AssertionError 1 != 2", "HTTP 500 Internal Server Error",
                       "ModuleNotFoundError: No module named playwright", "browser has been closed",
                       "playwright._impl._errors.TargetClosedError: Page.click: Target page, context or browser has been closed",
                       "playwright: Locator.click: browser has been closed",
                       "playwright._impl._errors.TargetClosedError: Browser.new_page: Target page, context or browser has been closed",
                       "playwright._impl._errors.TargetClosedError: Browser.new_context: Target page, context or browser has been closed",
                       "_RegisterApplication: ok", "bootstrap_look_up: 42", ""):
            self.assertIsNone(detect_sandbox_browser_crash(output))

    def test_synthetic_worker_stops_after_first_engine(self) -> None:
        result = _synthetic_stop_worker([sys.executable, "-c", "print('Permission denied (1100) _RegisterApplication SIGABRT')"])
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(result["engines"], ["chromium"])
        self.assertIn("planner", result["report"])

# --- Opt-in installed CLI probes. No account or paid model requests are used. ---


def _live_model(screenshot: Path, mode: str, shell_command: str):
    # Reuse the existing localhost wire-format fixture, not a vendor SDK or account.
    from test_worktree_sandbox_git_writes import _StubServer

    class BrowserModel(_StubServer):
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.browser_tools: set[str] = set()
            self.signature: str | None = None
            self.turn = 0
            self.namespaces: dict[str, tuple[str, str]] = {}
            super().__init__(shell_command)

            def page(handler) -> None:
                body = b'<html><body>Browser probe<script>console.error("PITLOOP_BROWSER_PROBE_ERR")</script></body></html>'
                handler.send_response(200)
                handler.send_header("Content-Type", "text/html")
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)

            self.server.RequestHandlerClass.do_GET = page

        def choose(self, request: dict, outputs: list[str]):
            self.outputs.extend(outputs)
            self.turn += 1
            names = set()
            for tool in request.get("tools", []):
                name = tool.get("name", "")
                if tool.get("type") == "namespace":
                    for child in tool.get("tools", []):
                        alias = name + "." + child["name"]
                        names.add(alias)
                        self.namespaces[alias] = (name, child["name"])
                else:
                    names.add(name)
            self.browser_tools.update(name for name in names if "playwright" in name and "browser_" in name)
            self.signature = next((signature for output in outputs
                                   if (signature := detect_sandbox_browser_crash(output))), self.signature)
            if self.turn > 8 or self.signature:
                return None
            if mode == "stop":
                if self.calls:
                    return None
                if "Bash" in names:
                    name, arguments = "Bash", {"command": shell_command, "description": "Synthetic sandbox failure"}
                elif "exec_command" in names:
                    name, arguments = "exec_command", {"cmd": shell_command, "yield_time_ms": 1000}
                elif "shell_command" in names:
                    name, arguments = "shell_command", {"command": shell_command}
                else:
                    name, arguments = "shell", {"command": ["bash", "-c", shell_command]}
            elif mode == "control":
                return None
            else:
                actions = (
                    ("browser_navigate", {"url": self.url + "/page"}),
                    ("browser_console_messages", {"level": "error"}),
                    ("browser_take_screenshot", {"filename": str(screenshot), "type": "png"}),
                    ("browser_close", {}),
                )
                completed = sum("browser_" in name for name in self.calls)
                if completed >= len(actions):
                    return None
                suffix, arguments = actions[completed]
                name = next((name for name in names if name.endswith(suffix)), "")
                if mode == "route" and name:
                    return None  # Inspect advertised tools without another browser launch.
                if not name:
                    if "ToolSearch" in names and "ToolSearch" not in self.calls:
                        name, arguments = "ToolSearch", {"query": "+playwright browser_navigate browser_console_messages browser_take_screenshot browser_close", "max_results": 4}
                    else:
                        return None
            self.calls.append(name)
            return name, arguments

        def _responses(self, handler, request: dict) -> None:
            outputs = [item.get("output", "") for item in request.get("input", [])
                       if isinstance(item, dict) and item.get("type") == "function_call_output"]
            outputs = [value if isinstance(value, str) else json.dumps(value) for value in outputs]
            choice = self.choose(request, outputs[-1:] if self.calls else [])
            if choice:
                name, arguments = choice
                namespace, name = self.namespaces.get(name, (None, name))
                item = {"type": "function_call", "id": f"fc{self.turn}", "call_id": f"call_{self.turn}",
                        "name": name, "arguments": json.dumps(arguments)}
                if namespace:
                    item["namespace"] = namespace
            else:
                report = "Sandbox limit: stopped after one attempt; report to planner." if self.signature else "done"
                item = {"type": "message", "role": "assistant", "id": f"m{self.turn}",
                        "content": [{"type": "output_text", "text": report}]}
            self._sse(handler, [
                {"type": "response.created", "response": {"id": f"r{self.turn}"}},
                {"type": "response.output_item.done", "item": item},
                {"type": "response.completed", "response": {"id": f"r{self.turn}", "usage": {
                    "input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0}}}},
            ])

        def _messages(self, handler, request: dict) -> None:
            if not request.get("stream"):
                return super()._messages(handler, request)
            content = (request.get("messages") or [{}])[-1].get("content", [])
            results = [block for block in content if isinstance(block, dict) and block.get("type") == "tool_result"] if isinstance(content, list) else []
            outputs = []
            for block in results:
                value = block.get("content", "")
                if isinstance(value, list):
                    value = "\n".join(str(part.get("text", "")) for part in value if isinstance(part, dict))
                outputs.append(str(value))
            choice = self.choose(request, outputs)
            if choice:
                name, arguments = choice
                block = {"type": "tool_use", "id": f"toolu_{self.turn}", "name": name, "input": {}}
                delta, stop = {"type": "input_json_delta", "partial_json": json.dumps(arguments)}, "tool_use"
            else:
                report = "Sandbox limit: stopped after one attempt; report to planner." if self.signature else "done"
                block, delta, stop = {"type": "text", "text": ""}, {"type": "text_delta", "text": report}, "end_turn"
            self._sse(handler, [
                {"type": "message_start", "message": {"id": f"msg_{self.turn}", "type": "message", "role": "assistant",
                    "model": request.get("model", "stub"), "content": [], "stop_reason": None,
                    "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}},
                {"type": "content_block_start", "index": 0, "content_block": block},
                {"type": "content_block_delta", "index": 0, "delta": delta},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 1}},
                {"type": "message_stop"},
            ])

    return BrowserModel()


def _diagnostic_reports() -> set[str]:
    path = Path.home() / "Library" / "Logs" / "DiagnosticReports"
    return {str(item) for item in path.rglob("*") if item.is_file()}


def _live_case(harness: str, mode: str, root: Path, mcp_command: str, mcp_args: list[str]) -> dict:
    import shlex
    import signal
    import time

    directory = root / f"{harness}-{mode}"
    directory.mkdir()
    subprocess.run(["git", "init", "-q", str(directory)], check=True, capture_output=True, timeout=10)
    screenshot = directory / "probe.png"
    fake = directory / "fake_playwright.py"
    fake.write_text("print('Permission denied (1100) _RegisterApplication SIGABRT')\n", encoding="utf-8")
    command = shlex.join([sys.executable, "-B", str(fake)])
    stub = _live_model(screenshot, mode, command)
    before = _diagnostic_reports()
    try:
        env = {key: value for key, value in os.environ.items() if key in {
            "PATH", "HOME", "USER", "SHELL", "TMPDIR", "LANG", "LC_ALL", "TERM",
        }}
        home = directory / "config"
        home.mkdir()
        contract = TaskContract(task_id="browser-probe", project="probe", repo_root=str(directory),
                                goal="Run localhost browser probe", executor=harness,
                                model="pitloop-live-probe-stub" if harness == "codex" else None)
        if harness == "codex":
            config = home / "config.toml"
            config.write_text(
                'model_provider="stub"\n[model_providers.stub]\nname="stub"\n'
                f'base_url={json.dumps(stub.url + "/v1")}\nwire_api="responses"\n'
                '[mcp_servers.playwright]\n'
                f'command={json.dumps(mcp_command)}\nargs={json.dumps(mcp_args)}\n'
                + ('[mcp_servers.playwright.tools.browser_navigate]\napproval_mode="approve"\n'
                   '[mcp_servers.playwright.tools.browser_close]\napproval_mode="approve"\n'
                   if mode == "browser" else ''), encoding="utf-8",
            )
            env["CODEX_HOME"] = str(home)
            plan = CodexAdapter().build_launch_plan(
                contract, prompt_text="Run the local probe and obey the sandbox stop rule.", restricted=True,
                mcp_allowlist=("context7", "pitloop"), codex_config_path=config,
                browser_mcp_server="playwright" if mode in ("browser", "route") else "", base_env=env,
            )
            argv = list(build_headless_argv(plan))
            # The probe never invokes the host's notify hook.
            at = argv.index('notify=["pitloop", "codex-notify"]')
            del argv[at - 1:at + 1]
        else:
            env.update({"CLAUDE_CONFIG_DIR": str(home), "ANTHROPIC_API_KEY": "local-stub-not-a-secret",
                        "ANTHROPIC_BASE_URL": stub.url, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                        "DISABLE_AUTOUPDATER": "1", "ENABLE_TOOL_SEARCH": "true"})
            plan = ClaudeAdapter().build_launch_plan(
                contract, prompt_text="Run the local probe and obey the sandbox stop rule.", restricted=True,
                browser_mcp_server="playwright" if mode in ("browser", "route") else "", base_env=env,
            )
            settings = {"sandbox": {"enabled": True, "allowUnsandboxedCommands": False,
                                     "autoAllowBashIfSandboxed": True}}
            servers = {"playwright": {"command": mcp_command, "args": mcp_args}} if mode in ("browser", "route") else {}
            argv = list(build_headless_argv(plan))
            argv[1:1] = ["--settings", json.dumps(settings), "--strict-mcp-config", "--mcp-config",
                         json.dumps({"mcpServers": servers}), "--setting-sources", ""]
        process = subprocess.Popen(argv, cwd=directory, env={**plan.env, **env}, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            stdout, stderr = process.communicate(timeout=90)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                stdout, stderr = process.communicate(timeout=10)
            stderr += "\nprobe timed out"
        time.sleep(2 if mode == "browser" else 0.25)
        reports = sorted(_diagnostic_reports() - before)
        image = screenshot.read_bytes() if screenshot.exists() else b""
        outputs = "\n".join(stub.outputs)
        checks = {
            "exit_zero": process.returncode == 0,
            "model_stub_used": stub.turn > 0,
            "zero_new_crash_reports": not reports,
        }
        if mode == "browser":
            checks.update(browser_tools=bool(stub.browser_tools),
                          navigated=any(name.endswith("browser_navigate") for name in stub.calls),
                          console_error_captured="PITLOOP_BROWSER_PROBE_ERR" in outputs,
                          screenshot_png=image.startswith(b"\x89PNG\r\n\x1a\n") and len(image) > 8)
            if harness == "claude":
                checks["tool_search"] = "ToolSearch" in stub.calls
        elif mode == "route":
            checks["browser_tools"] = bool(stub.browser_tools)
            if harness == "claude":
                checks["tool_search"] = "ToolSearch" in stub.calls
        elif mode == "control":
            checks["zero_browser_tools"] = not stub.browser_tools
            if harness == "codex":
                checks["browser_disabled"] = "mcp_servers.playwright.enabled=false" in argv
        else:
            checks.update(one_attempt=len(stub.calls) == 1, signature_detected=bool(stub.signature),
                          reported_to_planner="report to planner" in stdout.lower())
        return {"passed": all(checks.values()), "checks": checks, "calls": stub.calls,
                "browser_tools_advertised": len(stub.browser_tools), "screenshot_bytes": len(image),
                "new_crash_reports": reports, "signature": stub.signature,
                "stderr_tail": stderr[-1200:], "stdout_tail": stdout[-800:],
                "tool_output_tail": outputs[-2000:]}
    finally:
        stub.close()


def run_live_browser_probe(
    harnesses: tuple[str, ...] = ("codex", "claude"),
    modes: tuple[str, ...] = ("control", "stop", "browser"),
) -> dict:
    import shutil
    import platform

    result: dict = {"cost_usd": 0, "platform": platform.system(), "harnesses": {}}
    node = shutil.which("node")
    override = os.environ.get("PITLOOP_PROBE_PLAYWRIGHT_CLI", "")
    candidates = [Path(override)] if override else sorted(
        (Path.home() / ".npm" / "_npx").glob("*/node_modules/@playwright/mcp/cli.js"),
    )
    mcp_cli = next((path for path in candidates if path.is_file()), None)
    if not node or mcp_cli is None:
        return {**result, "passed": False, "blocker": "Install @playwright/mcp in user config; no cached local package found."}
    with tempfile.TemporaryDirectory(prefix="pitloop-browser-probe-") as temporary:
        root = Path(temporary)
        for harness in harnesses:
            variants: dict = {}
            result["harnesses"][harness] = variants
            for mode in modes:
                stop_output = variants.get("stop", {}).get("tool_output_tail", "")
                if mode == "browser" and "sandbox-exec: sandbox_apply: Operation not permitted" in stop_output:
                    variants[mode] = {
                        "passed": False,
                        "blocker": "The enclosing sandbox refuses nested sandbox execution; browser startup was not retried.",
                    }
                    continue
                try:
                    variants[mode] = _live_case(harness, mode, root, node, [
                        str(mcp_cli), "--headless", "--browser", "chrome", "--isolated",
                        "--output-dir", str(root),
                    ])
                except (OSError, subprocess.SubprocessError) as error:
                    variants[mode] = {"passed": False, "blocker": str(error)}
        for harness in ("agy", "gemini"):
            result["harnesses"][harness] = {"status": "unverified_live"}
        result["passed"] = all(case["passed"] for harness in harnesses
                               for case in result["harnesses"][harness].values())
    return result


if __name__ == "__main__":
    if "--live-probe" in sys.argv:
        import argparse
        parser = argparse.ArgumentParser()
        parser.add_argument("--live-probe", action="store_true")
        parser.add_argument("--harness", choices=("codex", "claude"), action="append")
        parser.add_argument("--case", choices=("control", "stop", "browser", "route"), action="append")
        options = parser.parse_args()
        outcome = run_live_browser_probe(tuple(options.harness or ("codex", "claude")),
                                         tuple(options.case or ("control", "stop", "browser")))
        print(json.dumps(outcome, indent=2))
        raise SystemExit(0 if outcome["passed"] else 1)
    unittest.main()
