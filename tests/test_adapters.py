"""Harness adapter tests with synthetic task contracts and environments."""

from dataclasses import replace
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from ocx.adapters import (
    AgyAdapter,
    ClaudeAdapter,
    CodexAdapter,
    CustomHarnessAdapter,
    GeminiAdapter,
    model_cli_args,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_MODEL,
    HarnessAdapter,
    NON_SECRET_CLI_ENV_DEFAULTS,
    SAFE_ENV_PASSTHROUGH,
    SECRET_ENV_PATTERNS,
    build_headless_argv,
    build_worker_env,
    get_adapter,
)
from ocx.harnesses import HarnessSpec
from ocx.schema import TaskContract


def task_contract(**changes):
    return replace(TaskContract(
        task_id="task-001", project="repo-alpha", repo_root="/work/repo-alpha",
        goal="Implement the requested task.",
    ), **changes)


class HeadlessArgvTests(unittest.TestCase):
    def claude_plan(self):
        return ClaudeAdapter().build_launch_plan(task_contract(), prompt_text="Do the task.", effort="high")

    def codex_plan(self):
        return CodexAdapter().build_launch_plan(task_contract(), prompt_text="Do the task.")

    def test_claude_headless_adds_print_and_permission_mode(self):
        plan = self.claude_plan()
        argv = build_headless_argv(plan)
        self.assertEqual(argv[:2], ("claude", "-p"))
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(argv.count("--permission-mode"), 1)
        self.assertIn("--model", argv)
        self.assertIn(DEFAULT_CLAUDE_MODEL, argv)
        self.assertIn("--effort", argv)
        self.assertEqual(argv[-1], "Do the task.")

    def test_claude_headless_is_idempotent_and_leaves_interactive_argv(self):
        plan = self.claude_plan()
        interactive = plan.argv
        once = build_headless_argv(plan)
        twice = build_headless_argv(replace(plan, argv=once))
        self.assertEqual(once, twice)
        self.assertEqual(once.count("-p"), 1)
        self.assertEqual(plan.argv, interactive)
        self.assertNotIn("-p", interactive)
        self.assertEqual(interactive[interactive.index("--permission-mode") + 1], "auto")
        self.assertEqual(interactive[0], "claude")
        self.assertEqual(interactive[-1], "Do the task.")

    def test_claude_headless_respects_existing_flags(self):
        plan = replace(self.claude_plan(), argv=("claude", "--print", "--permission-mode", "plan", "hi"))
        self.assertEqual(build_headless_argv(plan), plan.argv)

    def test_claude_headless_guards_dash_prompt(self):
        plan = replace(self.claude_plan(), argv=("claude", "--effort", "high", "-x"))
        argv = build_headless_argv(plan)
        self.assertEqual(argv[-2:], ("--", "-x"))

    def test_claude_headless_preserves_prompt_that_looks_like_permission_option(self):
        for prompt in ("--permission-mode=auto", "--permission-mode=acceptEdits", "--print"):
            with self.subTest(prompt=prompt):
                plan = ClaudeAdapter().build_launch_plan(task_contract(), prompt_text=prompt)
                argv = build_headless_argv(plan)
                self.assertEqual(argv[-2:], ("--", prompt))
                self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
                self.assertEqual(build_headless_argv(replace(plan, argv=argv)), argv)

    def test_codex_headless_uses_exec_explicit_workspace_write_and_never_approval(self):
        # The sandbox is always explicit; codex-cli refuses --approve-for-me beside --sandbox.
        plan = self.codex_plan()
        argv = build_headless_argv(plan)
        self.assertEqual(argv[:6], (
            "codex", "exec", "--sandbox", "workspace-write", "-c", 'approval_policy="never"',
        ))
        self.assertNotIn("--full-auto", argv)
        self.assertIn("--cd", argv)
        self.assertEqual(argv[-1], "Do the task.")
        self.assertEqual(build_headless_argv(replace(plan, argv=argv)), argv)
        self.assertEqual(argv.count("exec"), 1)
        self.assertEqual(argv.count("--sandbox"), 1)
        self.assertNotIn("--approve-for-me", argv)
        stray = replace(plan, argv=("codex", "--approve-for-me", "Do the task."))
        self.assertEqual(build_headless_argv(stray), (
            "codex", "exec", "--sandbox", "workspace-write", "-c", 'approval_policy="never"', "Do the task.",
        ))
        self.assertEqual(plan.argv[:2], ("codex", "--model"))
        self.assertNotIn("exec", plan.argv)

    def test_codex_headless_keeps_existing_sandbox_and_drops_full_auto(self):
        base = self.codex_plan()
        restricted = replace(base, argv=("codex", "--sandbox", "read-only", "--full-auto", "Do the task."))
        argv = build_headless_argv(restricted)
        self.assertEqual(argv, (
            "codex", "exec", "-c", 'approval_policy="never"', "--sandbox", "read-only", "Do the task.",
        ))
        self.assertEqual(build_headless_argv(replace(base, argv=argv)), argv)
        short = replace(base, argv=("codex", "-s", "read-only", "Do the task."))
        self.assertEqual(build_headless_argv(short).count("--sandbox"), 0)
        self.assertEqual(build_headless_argv(short).count("-s"), 1)
        self.assertNotIn("--approve-for-me", build_headless_argv(short))
        # A stray --approve-for-me next to an explicit sandbox is dropped; a set policy is kept.
        both = replace(base, argv=(
            "codex", "--sandbox", "workspace-write", "--approve-for-me",
            "-c", 'approval_policy="on-request"', "Do the task.",
        ))
        argv = build_headless_argv(both)
        self.assertNotIn("--approve-for-me", argv)
        self.assertEqual(argv.count("-c"), 1)
        self.assertIn('approval_policy="on-request"', argv)
        bypass = replace(base, argv=("codex", "--dangerously-bypass-approvals-and-sandbox", "Do the task."))
        self.assertEqual(
            build_headless_argv(bypass),
            ("codex", "exec", "--dangerously-bypass-approvals-and-sandbox", "Do the task."),
        )

    def test_other_commands_pass_through(self):
        base = self.claude_plan()
        for argv in (("python3", "-c", "print(1)"), ("echo", "hi"), ("agy", "--mode", "auto", "x"), ()):
            with self.subTest(argv=argv):
                self.assertEqual(build_headless_argv(replace(base, argv=argv)), argv)
        # executor label alone never rewrites a synthetic command
        self.assertEqual(
            build_headless_argv(replace(base, executor="claude", argv=("python3", "-c", "pass"))),
            ("python3", "-c", "pass"),
        )


class WorkerEnvironmentTests(unittest.TestCase):
    def test_task_markers_and_explicit_paths(self):
        environment = build_worker_env(
            task_contract(tier=3), base_env={},
            db_path=Path("/state/ocx.db"), state_path=Path("/state/state.json"),
        )
        self.assertEqual(environment, {
            "OCX_ROLE": "executor", "OCX_PROJECT": "repo-alpha",
            "OCX_TASK_ID": "task-001", "OCX_TIER": "3", "OCX_ATTEMPT_ID": "1",
            "OCX_DB_PATH": "/state/ocx.db", "OCX_STATE_PATH": "/state/state.json",
            **NON_SECRET_CLI_ENV_DEFAULTS,
        })

    def test_claude_keeps_standard_environment_and_removes_stale_ocx(self):
        parent = {
            "PATH": "/bin", "ANTHROPIC_API_KEY": "fixture-claude-key",
            "CUSTOM_SETTING": "keep", "OCX_ROLE": "planner",
            "OCX_PROJECT": "stale-project", "OCX_TASK_ID": "stale-task",
            "OCX_TIER": "1", "OCX_DB_PATH": "/stale/ocx.db",
            "OCX_STATE_PATH": "/stale/state.json", "OCX_STRAY": "discard",
        }
        original = dict(parent)
        environment = build_worker_env(task_contract(), base_env=parent)
        self.assertEqual(environment["ANTHROPIC_API_KEY"], "fixture-claude-key")
        self.assertEqual(environment["CUSTOM_SETTING"], "keep")
        self.assertEqual(environment["OCX_ROLE"], "executor")
        self.assertEqual(environment["OCX_PROJECT"], "repo-alpha")
        self.assertEqual(environment["OCX_TASK_ID"], "task-001")
        self.assertEqual(environment["OCX_TIER"], "2")
        for name in ("OCX_STRAY", "OCX_DB_PATH", "OCX_STATE_PATH"):
            self.assertNotIn(name, environment)
        self.assertEqual(parent, original)

    def test_scrub_keeps_exact_allowlist_and_removes_all_secret_names(self):
        secrets = {
            "OPENAI_API_KEY": "fixture-openai-key",
            "AZURE_CLIENT_SECRET": "fixture-azure-secret",
            "DATABASE_URL": "fixture-database-url",
            "ANTHROPIC_API_KEY": "fixture-claude-key", "ACCESS_TOKEN": "fixture-token",
            "APP_PASSWORD": "fixture-password", "APP_CREDENTIAL": "fixture-credential",
            "AUTH_HEADER": "fixture-auth", "SESSION_COOKIE": "fixture-cookie",
            "AWS_REGION": "fixture-region", "lowercase_secret": "fixture-secret",
        }
        safe = {name: f"fixture-{name.lower()}" for name in SAFE_ENV_PASSTHROUGH}
        parent = {**safe, **secrets, "UNLISTED_VALUE": "discard", "OCX_STRAY": "discard"}
        original = dict(parent)
        environment = build_worker_env(task_contract(), base_env=parent, scrub=True)
        self.assertEqual(environment, {
            **safe, "OCX_ROLE": "executor", "OCX_PROJECT": "repo-alpha",
            "OCX_TASK_ID": "task-001", "OCX_TIER": "2", "OCX_ATTEMPT_ID": "1",
            **NON_SECRET_CLI_ENV_DEFAULTS,
        })
        self.assertEqual(parent, original)
        for name in secrets:
            self.assertNotIn(name, environment)

    def test_cli_log_file_and_telemetry_defaults_are_set_without_leaking_azure_secrets(self):
        self.assertEqual(NON_SECRET_CLI_ENV_DEFAULTS, {
            "AZURE_LOGGING_ENABLE_LOG_FILE": "false", "AZURE_CORE_COLLECT_TELEMETRY": "false",
        })
        parent = {
            "PATH": "/bin", "HOME": "/home/fixture",
            "AZURE_CLIENT_SECRET": "fixture-azure-secret", "AZURE_STORAGE_KEY": "fixture-storage-key",
            "AZURE_LOGGING_ENABLE_LOG_FILE": "true", "AZURE_CORE_COLLECT_TELEMETRY": "true",
        }
        scrubbed = build_worker_env(task_contract(), base_env=parent, scrub=True)
        self.assertEqual(scrubbed["AZURE_LOGGING_ENABLE_LOG_FILE"], "false")
        self.assertEqual(scrubbed["AZURE_CORE_COLLECT_TELEMETRY"], "false")
        self.assertEqual(
            {name for name in scrubbed if name.startswith("AZURE_")}, set(NON_SECRET_CLI_ENV_DEFAULTS),
        )
        self.assertNotIn("fixture-azure-secret", scrubbed.values())
        self.assertNotIn("fixture-storage-key", scrubbed.values())
        # Without scrub the defaults apply only where the caller set nothing.
        unset = build_worker_env(task_contract(), base_env={"PATH": "/bin"})
        self.assertEqual(unset["AZURE_LOGGING_ENABLE_LOG_FILE"], "false")
        self.assertEqual(unset["AZURE_CORE_COLLECT_TELEMETRY"], "false")
        explicit = build_worker_env(task_contract(), base_env=parent)
        self.assertEqual(explicit["AZURE_LOGGING_ENABLE_LOG_FILE"], "true")
        self.assertEqual(explicit["AZURE_CORE_COLLECT_TELEMETRY"], "true")
        self.assertEqual(explicit["AZURE_CLIENT_SECRET"], "fixture-azure-secret")

    def test_allowlist_is_the_required_base_environment(self):
        self.assertEqual(SAFE_ENV_PASSTHROUGH, {
            "PATH", "HOME", "USER", "SHELL", "TERM", "COLORTERM", "LANG", "LC_ALL",
            "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "CODEX_HOME",
            "HERDR_ENV", "HERDR_SOCKET_PATH", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID",
            "HERDR_PANE_ID",
        })
        self.assertTrue({
            "KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "AUTH", "COOKIE",
            "AZURE_", "AWS_", "DATABASE_URL",
        }.issubset(SECRET_ENV_PATTERNS))

    def test_scrub_excludes_secret_names_even_if_allowlist_changes(self):
        with patch("ocx.adapters.SAFE_ENV_PASSTHROUGH", {"PATH", "OPENAI_API_KEY"}):
            environment = build_worker_env(
                task_contract(), base_env={"PATH": "/bin", "OPENAI_API_KEY": "fixture-key"},
                scrub=True,
            )
        self.assertEqual(environment["PATH"], "/bin")
        self.assertNotIn("OPENAI_API_KEY", environment)

    def test_none_reads_current_environment_but_empty_mapping_stays_empty(self):
        with patch.dict(os.environ, {"PATH": "/fixture/bin", "HOME": "/fixture/home"}, clear=True):
            for scrub in (False, True):
                with self.subTest(scrub=scrub):
                    inherited = build_worker_env(task_contract(), scrub=scrub)
                    empty = build_worker_env(task_contract(), base_env={}, scrub=scrub)
                    self.assertEqual(inherited["PATH"], "/fixture/bin")
                    self.assertEqual(inherited["HOME"], "/fixture/home")
                    self.assertNotIn("PATH", empty)
                    self.assertNotIn("HOME", empty)


class HarnessAdapterTests(unittest.TestCase):
    def test_interface_is_abstract(self):
        with self.assertRaises(TypeError):
            HarnessAdapter()

    def test_claude_default_command_and_environment(self):
        self.assertEqual(DEFAULT_CLAUDE_MODEL, "claude-sonnet-5-5")
        plan = ClaudeAdapter().build_launch_plan(
            task_contract(), prompt_text="Implement task-001.",
            base_env={"ANTHROPIC_API_KEY": "fixture-key", "OCX_ROLE": "planner"},
        )
        self.assertEqual(plan.executor, "claude")
        self.assertEqual(plan.model, DEFAULT_CLAUDE_MODEL)
        self.assertEqual(plan.argv, (
            "claude", "--model", "claude-sonnet-5-5", "--effort", "high",
            "--permission-mode", "auto", "Implement task-001.",
        ))
        self.assertEqual(plan.herdr_kind, "claude")
        self.assertEqual(plan.herdr_args, plan.argv[1:])
        self.assertEqual(plan.cwd, "/work/repo-alpha")
        self.assertEqual(plan.env["ANTHROPIC_API_KEY"], "fixture-key")
        self.assertEqual(plan.env["OCX_ROLE"], "executor")
        self.assertIsNone(plan.prompt_path)

    def test_codex_default_full_parity_with_claude_and_optional_symmetric_restriction(self):
        self.assertEqual(DEFAULT_CODEX_MODEL, "gpt-6.1-sol")
        parent_env = {
            "PATH": "/bin", "HOME": "/home/worker", "OPENAI_API_KEY": "fixture-key",
            "DATABASE_URL": "fixture-url", "OTHER_VALUE": "keep", "OCX_ROLE": "planner",
        }
        # Default parity mode: full environment preserved, no forced workspace-write sandbox
        parity_plan = CodexAdapter().build_launch_plan(
            task_contract(executor="codex"), prompt_text="Implement task-001.",
            base_env=parent_env,
        )
        claude_parity = ClaudeAdapter().build_launch_plan(
            task_contract(executor="claude"), prompt_text="Implement task-001.",
            base_env=parent_env,
        )
        self.assertEqual(parity_plan.env, claude_parity.env)
        self.assertEqual(parity_plan.argv, (
            "codex", "--model", "gpt-6.1-sol", "-c", 'notify=["pitloop", "codex-notify"]',
            "--dangerously-bypass-hook-trust", "--cd", "/work/repo-alpha", "Implement task-001.",
        ))
        self.assertEqual(parity_plan.herdr_args, (
            "--model", "gpt-6.1-sol", "-c", 'notify=["pitloop", "codex-notify"]',
            "--dangerously-bypass-hook-trust", "Implement task-001.",
        ))

        # Opt-in restricted=True: applies symmetrically to BOTH Codex and Claude
        restricted_codex = CodexAdapter().build_launch_plan(
            task_contract(executor="codex"), prompt_text="Implement task-001.",
            base_env=parent_env, restricted=True,
        )
        restricted_claude = ClaudeAdapter().build_launch_plan(
            task_contract(executor="claude"), prompt_text="Implement task-001.",
            base_env=parent_env, restricted=True,
        )
        self.assertEqual(restricted_codex.env, restricted_claude.env)
        self.assertNotIn("DATABASE_URL", restricted_codex.env)
        self.assertNotIn("OPENAI_API_KEY", restricted_claude.env)
        for name, value in {
            "npm_config_offline": "true", "NPM_CONFIG_OFFLINE": "true",
            "PIP_NO_INDEX": "1", "UV_OFFLINE": "1",
        }.items():
            self.assertEqual(restricted_claude.env[name], value)
        self.assertIn("--sandbox", restricted_codex.argv)
        self.assertEqual(restricted_claude.argv[restricted_claude.argv.index("--permission-mode") + 1], "auto")

    def test_model_override_and_worktree_for_both_harnesses(self):
        for adapter in (ClaudeAdapter(), CodexAdapter()):
            with self.subTest(adapter=adapter.kind):
                plan = adapter.build_launch_plan(task_contract(
                    executor=adapter.kind, model="custom-model",
                    worktree="/work/repo-alpha-worktrees/task-001",
                ), prompt_text="Do the task.", base_env={})
                self.assertEqual(plan.model, "custom-model")
                self.assertEqual(plan.argv[2], "custom-model")
                self.assertEqual(plan.herdr_args[1], "custom-model")
                self.assertEqual(plan.cwd, "/work/repo-alpha-worktrees/task-001")
                if adapter.kind == "codex":
                    self.assertEqual(plan.argv[plan.argv.index("--cd") + 1], plan.cwd)

    def test_empty_prompt_has_no_trailing_argument(self):
        for adapter in (ClaudeAdapter(), CodexAdapter()):
            with self.subTest(adapter=adapter.kind):
                plan = adapter.build_launch_plan(task_contract(), prompt_text="", base_env={})
                self.assertNotIn("", plan.argv)
                self.assertNotIn("", plan.herdr_args)
                self.assertEqual(len(plan.argv), 7 if adapter.kind == "claude" else 8)
                self.assertEqual(len(plan.herdr_args), 6 if adapter.kind == "claude" else 5)

    def test_prompt_is_a_single_literal_argument(self):
        prompt = "Use spaces, quotes ' and ; $(fixture)\nSecond line."
        for adapter in (ClaudeAdapter(), CodexAdapter()):
            with self.subTest(adapter=adapter.kind):
                plan = adapter.build_launch_plan(task_contract(), prompt_text=prompt, base_env={})
                self.assertEqual(plan.argv[-1], prompt)
                self.assertEqual(plan.herdr_args[-1], prompt)

    def test_prompt_path_and_state_paths_are_preserved(self):
        for adapter in (ClaudeAdapter(), CodexAdapter()):
            with self.subTest(adapter=adapter.kind):
                plan = adapter.build_launch_plan(
                    task_contract(), prompt_text="Do the task.",
                    prompt_path=Path("/state/prompt.txt"), base_env={},
                    db_path=Path("/state/ocx.db"), state_path=Path("/state/state.json"),
                )
                self.assertEqual(plan.prompt_path, "/state/prompt.txt")
                self.assertEqual(plan.env["OCX_DB_PATH"], "/state/ocx.db")
                self.assertEqual(plan.env["OCX_STATE_PATH"], "/state/state.json")
                self.assertNotIn("/state/prompt.txt", plan.argv)

    def test_claude_effort_override(self):
        plan = ClaudeAdapter().build_launch_plan(
            task_contract(), prompt_text="", base_env={}, effort="medium",
        )
        self.assertEqual(plan.argv[plan.argv.index("--effort") + 1], "medium")
        self.assertEqual(plan.herdr_args[plan.herdr_args.index("--effort") + 1], "medium")

    def test_codex_does_not_receive_claude_effort_flag(self):
        plan = CodexAdapter().build_launch_plan(
            task_contract(), prompt_text="", base_env={}, effort="medium",
        )
        self.assertNotIn("--effort", plan.argv)
        self.assertNotIn("--effort", plan.herdr_args)

    def test_aliases_keep_contract_model_override(self):
        for executor, adapter_type in (
            ("claude", ClaudeAdapter), ("sonnet", ClaudeAdapter), ("opus", ClaudeAdapter),
            ("codex", CodexAdapter), ("gpt", CodexAdapter),
        ):
            with self.subTest(executor=executor):
                adapter = get_adapter(executor)
                self.assertIsInstance(adapter, adapter_type)
                plan = adapter.build_launch_plan(
                    task_contract(model="custom-model"), prompt_text="", base_env={},
                )
                self.assertEqual(plan.model, "custom-model")

    def test_unknown_executor_is_refused(self):
        for executor in ("", "unknown", "claude; fixture", "gpt-other"):
            with self.subTest(executor=executor):
                with self.assertRaisesRegex(ValueError, "Unknown executor"):
                    get_adapter(executor)


class AutoModelOmissionTests(unittest.TestCase):
    PROMPT = "do the work"

    def adapters(self):
        spec = HarnessSpec(
            name="acme", family="custom", executable="acme-cli",
            default_model="acme-1", herdr_kind="acme",
        )
        return [
            ClaudeAdapter(), CodexAdapter(), AgyAdapter(), GeminiAdapter(),
            CustomHarnessAdapter(spec),
        ]

    def plan(self, adapter, model):
        return adapter.build_launch_plan(
            task_contract(model=model), prompt_text=self.PROMPT, base_env={},
        )

    def test_helper(self):
        self.assertEqual(model_cli_args(None), ())
        self.assertEqual(model_cli_args(""), ())
        self.assertEqual(model_cli_args("  "), ())
        self.assertEqual(model_cli_args("auto"), ())
        self.assertEqual(model_cli_args(" AUTO "), ())
        self.assertEqual(model_cli_args(" sonnet "), ("--model", "sonnet"))

    def test_auto_omits_model_flag_and_keeps_prompt_slot(self):
        for adapter in self.adapters():
            for model in ("auto", "AUTO", " Auto "):
                with self.subTest(adapter=adapter.kind, model=model):
                    plan = self.plan(adapter, model)
                    self.assertNotIn("--model", plan.argv)
                    self.assertNotIn("--model", plan.herdr_args)
                    self.assertEqual(plan.model, model)
                    start, end = plan.herdr_prompt_slot
                    self.assertEqual(end, start + 1)
                    self.assertIn(self.PROMPT, plan.herdr_args[start])

    def test_empty_model_omits_flag_and_keeps_prompt_slot(self):
        for adapter in self.adapters():
            for model in ("", "  "):
                with self.subTest(adapter=adapter.kind, model=model):
                    plan = self.plan(adapter, model)
                    self.assertNotIn("--model", plan.argv)
                    self.assertNotIn("--model", plan.herdr_args)
                    start, end = plan.herdr_prompt_slot
                    self.assertEqual(end, start + 1)
                    self.assertIn(self.PROMPT, plan.herdr_args[start])

    def test_none_model_uses_adapter_default(self):
        for adapter in self.adapters():
            with self.subTest(adapter=adapter.kind):
                plan = self.plan(adapter, None)
                self.assertEqual(plan.model, adapter.default_model)
                index = plan.argv.index("--model")
                self.assertEqual(plan.argv[index + 1], adapter.default_model)

    def test_auto_as_adapter_default_omits_flag(self):
        for adapter in (ClaudeAdapter("auto"), AgyAdapter("auto"), GeminiAdapter("auto")):
            with self.subTest(adapter=adapter.kind):
                plan = self.plan(adapter, None)
                self.assertNotIn("--model", plan.argv)
                self.assertEqual(plan.model, "auto")

    def test_explicit_models_still_emit_flag(self):
        for adapter, model in (
            (ClaudeAdapter(), "sonnet"), (CodexAdapter(), "gpt-6-astra"),
            (AgyAdapter(), "sonnet"), (GeminiAdapter(), "gpt-6-astra"),
            (self.adapters()[-1], "gpt-6-astra"),
        ):
            with self.subTest(adapter=adapter.kind, model=model):
                plan = self.plan(adapter, model)
                index = plan.argv.index("--model")
                self.assertEqual(plan.argv[index + 1], model)
                self.assertEqual(plan.herdr_args[plan.herdr_args.index("--model") + 1], model)
                start, end = plan.herdr_prompt_slot
                self.assertIn(self.PROMPT, plan.herdr_args[start])

    def test_custom_template_drops_model_flag_when_auto(self):
        for flag in ("--model", "-m"):
            spec = HarnessSpec(
                name="acme", family="custom", executable="acme-cli",
                default_model="acme-1", herdr_kind="acme",
                argv_template=("run", flag, "{model}", "--cwd", "{cwd}", "{prompt}"),
            )
            adapter = CustomHarnessAdapter(spec)
            with self.subTest(flag=flag):
                auto = self.plan(adapter, "auto")
                self.assertEqual(auto.argv, ("acme-cli", "run", "--cwd", "/work/repo-alpha", self.PROMPT))
                explicit = self.plan(adapter, "acme-2")
                self.assertEqual(
                    explicit.argv,
                    ("acme-cli", "run", flag, "acme-2", "--cwd", "/work/repo-alpha", self.PROMPT),
                )


if __name__ == "__main__":
    unittest.main()
