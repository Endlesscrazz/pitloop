"""v14-p3: minimal Codex executor/critic MCP set and load-aware verify-slot worker budget."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch
import uuid

from ocx.adapters import ClaudeAdapter, CodexAdapter, GeminiAdapter, codex_mcp_disable_args
from ocx.config import load_config, resolve_project_config, save_config
from ocx.critic import build_critic_command
from ocx.schema import OcxConfig, ProjectConfig, TaskContract
from ocx.verify_slot import (
    VerifySlotTimeoutError, acquire_verify_slot, compute_load_aware_workers, rewrite_worker_flag, run_in_verify_slot,
    run_with_verify_slot,
)

SIX_SERVERS = textwrap.dedent("""
    model = "some-model"

    [mcp_servers.context7]
    command = "npx"

    [mcp_servers.pitloop]
    command = "ocx2"

    [mcp_servers.playwright]
    command = "npx"

    [mcp_servers.docs]
    url = "https://example.invalid/mcp"

    [mcp_servers.alpha-tools]
    command = "alpha"

    [mcp_servers.zeta_store]
    command = "zeta"
""")
DISABLED_FOUR = [
    "-c", "mcp_servers.alpha-tools.enabled=false",
    "-c", "mcp_servers.docs.enabled=false",
    "-c", "mcp_servers.playwright.enabled=false",
    "-c", "mcp_servers.zeta_store.enabled=false",
]


def _contract(root: Path) -> TaskContract:
    return TaskContract(
        task_id="t-1", project="demo", repo_root=str(root), branch="ocx/t-1",
        executor="codex", tier=2, goal="demo goal", acceptance_cmd="true",
        allowed_paths=("src",), worktree=str(root),
    )


class _TempDir(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.codex_config = self.root / "config.toml"
        self.codex_config.write_text(SIX_SERVERS, encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()


class ConfigRoundTripTests(_TempDir):
    def _load(self, payload: dict) -> OcxConfig:
        path = self.root / "ocx.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return load_config(path)

    def test_omitted_keys_keep_legacy_defaults_and_to_dict_shape(self) -> None:
        config = self._load({})
        self.assertEqual(config.default_executor_mcp_allowlist, ())
        self.assertNotIn("executor_mcp_allowlist", config.to_dict()["defaults"])
        self.assertEqual(resolve_project_config(config, "demo"), ProjectConfig())
        self.assertEqual(resolve_project_config(config, None), ProjectConfig())

    def test_default_allowlist_applies_when_project_has_none(self) -> None:
        config = self._load({"defaults": {"executor_mcp_allowlist": [" context7 ", "pitloop", "context7"]},
                             "projects": {"demo": {"tier": 2}}})
        self.assertEqual(config.default_executor_mcp_allowlist, ("context7", "pitloop"))
        self.assertEqual(resolve_project_config(config, "demo").executor_mcp_allowlist, ("context7", "pitloop"))

    def test_project_override_and_load_knobs_round_trip(self) -> None:
        config = self._load({
            "defaults": {"executor_mcp_allowlist": ["context7"]},
            "projects": {
                "demo": {"executor_mcp_allowlist": ["pitloop"], "verify_load_threshold": 7.5,
                         "verify_load_workers": 3},
                "empty": {"executor_mcp_allowlist": []},
            },
        })
        resolved = resolve_project_config(config, "demo")
        self.assertEqual(resolved, ProjectConfig(("pitloop",), 7.5, 3))
        self.assertEqual(resolve_project_config(config, "empty").executor_mcp_allowlist, ("context7",))
        saved = save_config(config, self.root / "saved.json")
        again = load_config(saved)
        self.assertEqual(again, config)
        self.assertEqual(again.to_dict()["defaults"]["executor_mcp_allowlist"], ["context7"])
        self.assertEqual(resolve_project_config(again, "demo").to_dict(), {
            "executor_mcp_allowlist": ["pitloop"], "verify_load_threshold": 7.5, "verify_load_workers": 3,
        })

    def test_invalid_values_are_rejected(self) -> None:
        for payload in (
            {"defaults": {"executor_mcp_allowlist": "context7"}},
            {"defaults": {"executor_mcp_allowlist": [""]}},
            {"projects": {"demo": {"executor_mcp_allowlist": [1]}}},
            {"projects": {"demo": {"verify_load_threshold": 0}}},
            {"projects": {"demo": {"verify_load_threshold": "6"}}},
            {"projects": {"demo": {"verify_load_workers": 0}}},
            {"projects": {"demo": {"verify_load_workers": 2.5}}},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self._load(payload)

    def test_null_load_knobs_mean_unset(self) -> None:
        config = self._load({"projects": {"demo": {"verify_load_threshold": None, "verify_load_workers": None}}})
        self.assertEqual(resolve_project_config(config, "demo"), ProjectConfig())


class CodexMcpDisableArgsTests(_TempDir):
    def test_allowlist_disables_the_other_servers_in_sorted_order(self) -> None:
        args = codex_mcp_disable_args(["context7", " pitloop "], codex_config_path=self.codex_config)
        self.assertEqual(args, DISABLED_FOUR)

    def test_empty_allowlist_returns_nothing(self) -> None:
        self.assertEqual(codex_mcp_disable_args([], codex_config_path=self.codex_config), [])
        self.assertEqual(codex_mcp_disable_args(["  "], codex_config_path=self.codex_config), [])

    def test_missing_or_broken_config_fails_open(self) -> None:
        self.assertEqual(codex_mcp_disable_args(["context7"], codex_config_path=self.root / "absent.toml"), [])
        broken = self.root / "broken.toml"
        broken.write_text("[mcp_servers.context7\ncommand = ", encoding="utf-8")
        self.assertEqual(codex_mcp_disable_args(["context7"], codex_config_path=broken), [])
        not_table = self.root / "flat.toml"
        not_table.write_text('mcp_servers = "x"\n', encoding="utf-8")
        self.assertEqual(codex_mcp_disable_args(["context7"], codex_config_path=not_table), [])
        binary = self.root / "binary.toml"
        binary.write_bytes(b"\xff\xfe\x00")
        self.assertEqual(codex_mcp_disable_args(["context7"], codex_config_path=binary), [])

    def test_invalid_server_names_are_skipped(self) -> None:
        odd = self.root / "odd.toml"
        odd.write_text(textwrap.dedent("""
            [mcp_servers.keep]
            command = "a"
            [mcp_servers."bad.name"]
            command = "b"
            [mcp_servers."spaced name"]
            command = "c"
            [mcp_servers.good-one]
            command = "d"
        """), encoding="utf-8")
        self.assertEqual(codex_mcp_disable_args(["keep"], codex_config_path=odd),
                         ["-c", "mcp_servers.good-one.enabled=false"])

    def test_default_path_uses_codex_home(self) -> None:
        with patch.dict(os.environ, {"CODEX_HOME": str(self.root)}):
            self.assertEqual(codex_mcp_disable_args(["context7", "pitloop"]), DISABLED_FOUR)


class LaunchAndCriticCommandTests(_TempDir):
    def test_codex_launch_plan_carries_disable_flags_before_prompt(self) -> None:
        contract = _contract(self.root)
        plain = CodexAdapter().build_launch_plan(contract, prompt_text="do it")
        plan = CodexAdapter().build_launch_plan(
            contract, prompt_text="do it", mcp_allowlist=["context7", "pitloop"],
            codex_config_path=self.codex_config,
        )
        self.assertFalse(any("mcp_servers." in token for token in plain.argv))
        joined = list(plan.argv)
        start = joined.index(DISABLED_FOUR[1]) - 1
        self.assertEqual(joined[start:start + len(DISABLED_FOUR)], DISABLED_FOUR)
        self.assertLess(start, joined.index("--cd"))
        self.assertEqual(joined[-1], "do it")
        slot_start, _ = plan.herdr_prompt_slot
        self.assertEqual(plan.herdr_args[slot_start], "do it")
        self.assertEqual(len(plan.argv), len(plain.argv) + len(DISABLED_FOUR))

    def test_codex_launch_plan_without_allowlist_is_unchanged(self) -> None:
        contract = _contract(self.root)
        self.assertEqual(
            CodexAdapter().build_launch_plan(contract, prompt_text="x").argv,
            CodexAdapter().build_launch_plan(contract, prompt_text="x", mcp_allowlist=(),
                                             codex_config_path=self.codex_config).argv,
        )

    def test_claude_and_gemini_launch_plans_have_no_codex_flags(self) -> None:
        contract = _contract(self.root)
        for adapter in (ClaudeAdapter(), GeminiAdapter()):
            with self.subTest(adapter=type(adapter).__name__):
                plan = adapter.build_launch_plan(contract, prompt_text="x")
                self.assertFalse(any("mcp_servers." in token for token in plan.argv))

    def test_codex_critic_command_carries_disable_flags(self) -> None:
        for use_stdin, tail in ((False, ["--", "review"]), (True, ["-"])):
            with self.subTest(use_stdin=use_stdin):
                command = build_critic_command(
                    "codex", None, self.root, "review", use_stdin=use_stdin,
                    mcp_allowlist=["context7", "pitloop"], codex_config_path=self.codex_config,
                )
                self.assertEqual(command[-len(tail):], tail)
                self.assertEqual(command[-len(tail) - len(DISABLED_FOUR):-len(tail)], DISABLED_FOUR)
                self.assertEqual(command[:2], ["codex", "exec"])
        self.assertEqual(
            build_critic_command("codex", None, self.root, "review"),
            build_critic_command("codex", None, self.root, "review", mcp_allowlist=(),
                                 codex_config_path=self.codex_config),
        )

    def test_claude_and_gemini_critics_ignore_allowlist(self) -> None:
        for reviewer in ("claude", "gemini"):
            with self.subTest(reviewer=reviewer):
                with_list = build_critic_command(reviewer, None, self.root, "review",
                                                 mcp_allowlist=["context7"], codex_config_path=self.codex_config)
                self.assertEqual(with_list, build_critic_command(reviewer, None, self.root, "review"))
                self.assertFalse(any("mcp_servers." in token for token in with_list))


def _load(value: float):
    return lambda: (value, 0.0, 0.0)


class LoadAwareWorkerTests(unittest.TestCase):
    def test_throttles_above_threshold(self) -> None:
        self.assertEqual(compute_load_aware_workers(10, loadavg_fn=_load(9.0)), (4, 9.0, True))
        self.assertEqual(compute_load_aware_workers(10, load_1m=12.0, load_threshold=8, scaled_workers=2),
                         (2, 12.0, True))

    def test_no_throttle_at_or_below_threshold(self) -> None:
        self.assertEqual(compute_load_aware_workers(10, loadavg_fn=_load(6.0)), (10, 6.0, False))
        self.assertEqual(compute_load_aware_workers(10, loadavg_fn=_load(1.0)), (10, 1.0, False))

    def test_never_raises_workers(self) -> None:
        self.assertEqual(compute_load_aware_workers(3, loadavg_fn=_load(50.0), scaled_workers=8), (3, 50.0, False))
        self.assertEqual(compute_load_aware_workers(5, loadavg_fn=_load(50.0), scaled_workers=0), (1, 50.0, True))

    def test_disabled_and_fail_open_paths(self) -> None:
        self.assertEqual(compute_load_aware_workers(8, loadavg_fn=_load(99.0), load_threshold=0), (8, None, False))
        self.assertEqual(compute_load_aware_workers(1, loadavg_fn=_load(99.0)), (1, None, False))

        def broken() -> tuple[float, float, float]:
            raise OSError("no load average")

        self.assertEqual(compute_load_aware_workers(8, loadavg_fn=broken), (8, None, False))

    def test_rewrites_every_flag_style(self) -> None:
        cases = (
            (["pytest", "-n", "8", "-q"], ["pytest", "-n", "4", "-q"]),
            (["python", "-m", "pytest", "-n=8"], ["python", "-m", "pytest", "-n=4"]),
            (["pytest", "-n8"], ["pytest", "-n4"]),
            (["uv", "run", "pytest", "--numprocesses", "8"], ["uv", "run", "pytest", "--numprocesses", "4"]),
            (["/venv/bin/pytest", "--numprocesses=8", "tests"], ["/venv/bin/pytest", "--numprocesses=4", "tests"]),
        )
        for command, expected in cases:
            with self.subTest(command=command):
                self.assertEqual(rewrite_worker_flag(command, loadavg_fn=_load(9.0)), (expected, 4, 9.0, True))

    def test_no_rewrite_when_not_throttled_or_not_numeric(self) -> None:
        command = ["pytest", "-n", "8"]
        self.assertEqual(rewrite_worker_flag(command, loadavg_fn=_load(2.0)), (command, 8, 2.0, False))
        for untouched in (
            ["pytest", "-n", "auto"],
            ["pytest", "-n=auto"],
            ["pytest", "--numprocesses", "logical"],
            ["pytest", "-n", "8", "-n", "auto"],
            ["pytest", "-n", "0"],
            ["pytest", "-q"],
            ["head", "-n", "8", "file.txt"],
            ["pytest", "--", "-n", "8"],
        ):
            with self.subTest(command=untouched):
                self.assertEqual(rewrite_worker_flag(untouched, loadavg_fn=_load(99.0)),
                                 (untouched, None, None, False))

    def test_input_command_is_not_mutated(self) -> None:
        command = ["pytest", "-n", "8"]
        rewrite_worker_flag(command, loadavg_fn=_load(9.0))
        self.assertEqual(command, ["pytest", "-n", "8"])


_REPORT = "import sys, pathlib; pathlib.Path(sys.argv[1]).write_text(' '.join(sys.argv[2:]))"


class RunInVerifySlotTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name) / "argv.txt"
        self.slot = f"v14-load-{uuid.uuid4().hex}"
        # A fake "pytest" token keeps the command a real process without needing pytest-xdist.
        self.command = [sys.executable, "-c", _REPORT, str(self.out), "pytest", "-n", "8"]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_alias_is_the_same_function(self) -> None:
        self.assertIs(run_in_verify_slot, run_with_verify_slot)

    def test_throttled_command_runs_inside_slot(self) -> None:
        seen_locked: list[bool] = []

        def loadavg() -> tuple[float, float, float]:
            # The slot must already be held when the load is read.
            with self.assertRaises(VerifySlotTimeoutError):
                with acquire_verify_slot(self.slot, timeout_sec=0.05, wait_log_interval_sec=0):
                    pass
            seen_locked.append(True)
            return (11.0, 0.0, 0.0)

        with patch("sys.stderr") as stderr:
            code = run_in_verify_slot(self.slot, self.command, timeout_sec=10, load_threshold=6.0,
                                      scaled_workers=3, loadavg_fn=loadavg)
        self.assertEqual(code, 0)
        self.assertEqual(seen_locked, [True])
        self.assertEqual(self.out.read_text(), "pytest -n 3")
        logged = "".join(call.args[0] for call in stderr.write.call_args_list)
        self.assertIn("[verify-slot] load 11.00 > 6 -> scaling workers 8 -> 3", logged)

    def test_low_load_and_default_keep_command(self) -> None:
        code = run_in_verify_slot(self.slot, self.command, timeout_sec=10, load_threshold=6.0,
                                  loadavg_fn=_load(1.0))
        self.assertEqual((code, self.out.read_text()), (0, "pytest -n 8"))
        self.out.unlink()

        def must_not_run() -> tuple[float, float, float]:
            raise AssertionError("load must not be read without a threshold")

        code = run_in_verify_slot(self.slot, self.command, timeout_sec=10, loadavg_fn=must_not_run)
        self.assertEqual((code, self.out.read_text()), (0, "pytest -n 8"))

    def test_default_scaled_workers_is_four(self) -> None:
        with patch("sys.stderr"):
            code = run_in_verify_slot(self.slot, self.command, timeout_sec=10, load_threshold=2.0,
                                      loadavg_fn=_load(5.0))
        self.assertEqual((code, self.out.read_text()), (0, "pytest -n 4"))


if __name__ == "__main__":
    unittest.main()
