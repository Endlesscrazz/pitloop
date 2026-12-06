"""Harness adapter tests with synthetic task contracts and environments."""

from dataclasses import replace
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from ocx.adapters import (
    ClaudeAdapter,
    CodexAdapter,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_MODEL,
    HarnessAdapter,
    SAFE_ENV_PASSTHROUGH,
    SECRET_ENV_PATTERNS,
    build_worker_env,
    get_adapter,
)
from ocx.schema import TaskContract


def task_contract(**changes):
    return replace(TaskContract(
        task_id="task-001", project="repo-alpha", repo_root="/work/repo-alpha",
        goal="Implement the requested task.",
    ), **changes)


class WorkerEnvironmentTests(unittest.TestCase):
    def test_task_markers_and_explicit_paths(self):
        environment = build_worker_env(
            task_contract(tier=3), base_env={},
            db_path=Path("/state/ocx.db"), state_path=Path("/state/state.json"),
        )
        self.assertEqual(environment, {
            "OCX_ROLE": "executor", "OCX_PROJECT": "repo-alpha",
            "OCX_TASK_ID": "task-001", "OCX_TIER": "3",
            "OCX_DB_PATH": "/state/ocx.db", "OCX_STATE_PATH": "/state/state.json",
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
            "OCX_TASK_ID": "task-001", "OCX_TIER": "2",
        })
        self.assertEqual(parent, original)
        for name in secrets:
            self.assertNotIn(name, environment)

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
            "claude", "--model", "claude-sonnet-5-5", "--effort", "high", "Implement task-001.",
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
            "codex", "--model", "gpt-6.1-sol", "-c", 'notify=["ocx2", "codex-notify"]', "--cd", "/work/repo-alpha", "Implement task-001.",
        ))
        self.assertEqual(parity_plan.herdr_args, ("--model", "gpt-6.1-sol", "-c", 'notify=["ocx2", "codex-notify"]', "Implement task-001."))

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
        self.assertIn("--sandbox", restricted_codex.argv)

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
                    self.assertEqual(plan.argv[6], plan.cwd)

    def test_empty_prompt_has_no_trailing_argument(self):
        for adapter in (ClaudeAdapter(), CodexAdapter()):
            with self.subTest(adapter=adapter.kind):
                plan = adapter.build_launch_plan(task_contract(), prompt_text="", base_env={})
                self.assertNotIn("", plan.argv)
                self.assertNotIn("", plan.herdr_args)
                self.assertEqual(len(plan.argv), 5 if adapter.kind == "claude" else 7)
                self.assertEqual(len(plan.herdr_args), 4)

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
        self.assertEqual(plan.argv[-2:], ("--effort", "medium"))
        self.assertEqual(plan.herdr_args[-2:], ("--effort", "medium"))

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


if __name__ == "__main__":
    unittest.main()
