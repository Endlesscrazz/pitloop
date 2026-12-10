"""Behavioral tests for the CodexBar quota adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

from ocx.quota import (
    ProviderQuota,
    QuotaEvaluator,
    executor_provider,
    fetch_codexbar_quotas,
    parse_codexbar_payload,
)

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
SECRET_EMAIL = "someone@example.invalid"

CLAUDE_ITEM = {
    "provider": "claude",
    "source": "oauth",
    "accountEmail": SECRET_EMAIL,
    "identity": {"accountEmail": SECRET_EMAIL, "loginMethod": "max"},
    "usage": {
        "primary": {"windowMinutes": 300, "usedPercent": 85, "resetsAt": "2026-12-10T10:00:00Z"},
        "secondary": {"windowMinutes": 10080, "usedPercent": 29.56, "resetsAt": "2026-12-15T06:30:48Z"},
        "tertiary": None,
        "accountEmail": SECRET_EMAIL,
    },
}
CODEX_ITEM = {
    "provider": "codex",
    "source": "cli",
    "usage": {
        # Weekly window reported first, session second: classification is by minutes.
        "primary": {"windowMinutes": 10080, "usedPercent": 40, "resetsAt": "2026-12-14T00:00:00Z"},
        "secondary": {"windowMinutes": 300, "usedPercent": 10, "resetsAt": "2026-12-10T09:00:00Z"},
        "tertiary": None,
    },
}


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _fake_runner(stdout: str = "", returncode: int = 0, calls: list | None = None):
    def run(command, **kwargs):
        if calls is not None:
            calls.append((list(command), kwargs))
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=SECRET_EMAIL)

    return run


class ParseTests(unittest.TestCase):
    def test_list_payload_classifies_windows_by_minutes(self) -> None:
        quotas = parse_codexbar_payload(json.dumps([CLAUDE_ITEM, CODEX_ITEM]))
        self.assertEqual(set(quotas), {"claude", "codex"})
        claude = quotas["claude"]
        self.assertEqual((claude.session_pct, claude.weekly_pct), (85.0, 29.56))
        self.assertEqual(claude.session_resets_at, "2026-12-10T10:00:00Z")
        self.assertEqual(claude.weekly_resets_at, "2026-12-15T06:30:48Z")
        codex = quotas["codex"]
        self.assertEqual((codex.session_pct, codex.weekly_pct), (10.0, 40.0))
        self.assertEqual(codex.source, "cli")

    def test_single_object_payload(self) -> None:
        quotas = parse_codexbar_payload(json.dumps(CODEX_ITEM))
        self.assertEqual(list(quotas), ["codex"])

    def test_highest_usage_wins_when_several_windows_match(self) -> None:
        item = {
            "provider": "claude",
            "usage": {
                "primary": {"windowMinutes": 300, "usedPercent": 20, "resetsAt": "a"},
                "secondary": {"windowMinutes": 60, "usedPercent": 70, "resetsAt": "b"},
                "tertiary": {"windowMinutes": 43200, "usedPercent": 5, "resetsAt": "c"},
            },
        }
        quota = parse_codexbar_payload(json.dumps(item))["claude"]
        self.assertEqual((quota.session_pct, quota.session_resets_at), (70.0, "b"))
        self.assertEqual((quota.weekly_pct, quota.weekly_resets_at), (5.0, "c"))

    def test_mid_size_window_and_null_usage_give_no_reading(self) -> None:
        item = {"provider": "gemini", "usage": {"primary": {"windowMinutes": 1000, "usedPercent": 99}}}
        quotas = parse_codexbar_payload(json.dumps([item, {"provider": "codex", "usage": None}]))
        for name in ("gemini", "codex"):
            self.assertIsNone(quotas[name].session_pct)
            self.assertIsNone(quotas[name].weekly_pct)

    def test_identity_fields_never_leave_the_parser(self) -> None:
        quotas = parse_codexbar_payload(json.dumps([CLAUDE_ITEM]))
        blob = json.dumps(quotas["claude"].to_dict()) + repr(quotas["claude"])
        self.assertNotIn(SECRET_EMAIL, blob)
        self.assertNotIn("identity", blob.lower())
        self.assertNotIn("email", blob.lower())

    def test_invalid_json_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            parse_codexbar_payload("not json")

    def test_executor_provider_mapping(self) -> None:
        for name in ("claude", "Sonnet", "OPUS", "haiku"):
            self.assertEqual(executor_provider(name), "claude")
        for name in ("codex", "gpt", "openai"):
            self.assertEqual(executor_provider(name), "codex")
        self.assertEqual(executor_provider("agy"), "antigravity")
        self.assertEqual(executor_provider("antigravity"), "antigravity")
        self.assertEqual(executor_provider("gemini"), "gemini")
        self.assertIsNone(executor_provider("auto"))


class FetchTests(unittest.TestCase):
    def test_missing_binary_returns_not_installed(self) -> None:
        env_path = os.environ.get("PATH", "")
        os.environ["PATH"] = ""
        try:
            self.assertEqual(fetch_codexbar_quotas(), ({}, "codexbar_not_installed"))
        finally:
            os.environ["PATH"] = env_path

    def test_success_builds_command_and_filters(self) -> None:
        calls: list = []
        runner = _fake_runner(json.dumps([CLAUDE_ITEM, CODEX_ITEM]), calls=calls)
        quotas, error = fetch_codexbar_quotas(runner=runner, codexbar_bin="/x/codexbar")
        self.assertIsNone(error)
        self.assertEqual(set(quotas), {"claude", "codex"})
        self.assertEqual(calls[0][0], ["/x/codexbar", "usage", "--json-only"])

        calls.clear()
        fetch_codexbar_quotas(providers=["codex"], runner=runner, codexbar_bin="/x/codexbar")
        self.assertEqual(calls[0][0], ["/x/codexbar", "usage", "--json-only", "--provider", "codex"])

    def test_errors_never_echo_codexbar_output(self) -> None:
        cases = {
            "codexbar_exit_3": _fake_runner(SECRET_EMAIL, returncode=3),
            "codexbar_invalid_json": _fake_runner(SECRET_EMAIL),
        }
        for expected, runner in cases.items():
            quotas, error = fetch_codexbar_quotas(runner=runner, codexbar_bin="/x/codexbar")
            self.assertEqual((quotas, error), ({}, expected))

    def test_timeout_and_oserror(self) -> None:
        def timeout(command, **kwargs):
            raise subprocess.TimeoutExpired(command, 1.0)

        def broken(command, **kwargs):
            raise OSError("boom")

        self.assertEqual(fetch_codexbar_quotas(runner=timeout, codexbar_bin="/x")[1], "codexbar_timeout")
        self.assertEqual(fetch_codexbar_quotas(runner=broken, codexbar_bin="/x")[1], "codexbar_not_runnable")


def _evaluator(readings, clock=None, ttl=60.0):
    calls: list[int] = []

    def fetch():
        calls.append(1)
        return readings

    return QuotaEvaluator(fetch_fn=fetch, clock=clock or FakeClock(), cache_ttl_sec=ttl), calls


class EvaluatorTests(unittest.TestCase):
    READINGS = (
        {
            "claude": ProviderQuota("claude", "oauth", 85.0, "reset-s", 50.0, "reset-w"),
            "codex": ProviderQuota("codex", "cli", 10.0, "reset-s2", 40.0, "reset-w2"),
            "gemini": ProviderQuota("gemini", "web", None, None, None, None),
        },
        None,
    )

    def test_disabled_caps_never_run_codexbar(self) -> None:
        evaluator, calls = _evaluator(self.READINGS)
        self.assertEqual(
            evaluator.check_executor("claude", max_session_pct=None, max_weekly_pct=None),
            (True, "quota_caps_disabled", None),
        )
        self.assertEqual(calls, [])

    def test_session_cap_denies_with_reset(self) -> None:
        evaluator, _ = _evaluator(self.READINGS)
        self.assertEqual(
            evaluator.check_executor("sonnet", max_session_pct=80, max_weekly_pct=None),
            (False, "session_quota_cap:claude:85.0%>=80%", "reset-s"),
        )

    def test_weekly_cap_denies_with_reset(self) -> None:
        evaluator, _ = _evaluator(self.READINGS)
        self.assertEqual(
            evaluator.check_executor("codex", max_session_pct=None, max_weekly_pct=40),
            (False, "weekly_quota_cap:codex:40.0%>=40%", "reset-w2"),
        )

    def test_under_caps_allowed(self) -> None:
        evaluator, _ = _evaluator(self.READINGS)
        self.assertEqual(
            evaluator.check_executor("codex", max_session_pct=80, max_weekly_pct=75),
            (True, "ok", None),
        )

    def test_missing_reading_fails_closed(self) -> None:
        evaluator, _ = _evaluator(self.READINGS)
        for executor, provider in (("gemini", "gemini"), ("agy", "antigravity")):
            allowed, reason, _ = evaluator.check_executor(
                executor, max_session_pct=80, max_weekly_pct=None
            )
            self.assertFalse(allowed)
            self.assertEqual(reason, f"quota_unreadable:{provider}")

    def test_unmapped_executor_fails_closed(self) -> None:
        evaluator, _ = _evaluator(self.READINGS)
        allowed, reason, _ = evaluator.check_executor("auto", max_session_pct=80, max_weekly_pct=None)
        self.assertEqual((allowed, reason), (False, "quota_unreadable:auto"))

    def test_codexbar_failure_fails_closed_and_is_not_cached(self) -> None:
        results = [({}, "codexbar_not_installed"), self.READINGS]
        calls: list[int] = []

        def fetch():
            calls.append(1)
            return results.pop(0)

        evaluator = QuotaEvaluator(fetch_fn=fetch, clock=FakeClock())
        first = evaluator.check_executor("codex", max_session_pct=80, max_weekly_pct=None)
        self.assertEqual(first, (False, "quota_unreadable:codex", None))
        second = evaluator.check_executor("codex", max_session_pct=80, max_weekly_pct=None)
        self.assertEqual(second, (True, "ok", None))
        self.assertEqual(len(calls), 2)

    def test_ttl_cache_uses_injected_clock(self) -> None:
        clock = FakeClock()
        evaluator, calls = _evaluator(self.READINGS, clock=clock, ttl=60.0)
        for _ in range(3):
            evaluator.check_executor("codex", max_session_pct=80, max_weekly_pct=None)
        self.assertEqual(len(calls), 1)
        clock.now += 59.0
        evaluator.check_executor("claude", max_session_pct=80, max_weekly_pct=None)
        self.assertEqual(len(calls), 1)
        clock.now += 2.0
        evaluator.check_executor("claude", max_session_pct=80, max_weekly_pct=None)
        self.assertEqual(len(calls), 2)

    def test_default_fetch_uses_injected_runner(self) -> None:
        calls: list = []
        runner = _fake_runner(json.dumps([CLAUDE_ITEM]), calls=calls)
        evaluator = QuotaEvaluator(runner=runner, codexbar_bin="/x/codexbar", clock=FakeClock())
        allowed, reason, reset = evaluator.check_executor("claude", max_session_pct=80, max_weekly_pct=75)
        self.assertEqual((allowed, reset), (False, "2026-12-10T10:00:00Z"))
        self.assertTrue(reason.startswith("session_quota_cap:claude:85.0%"))


class QuotaCliTests(unittest.TestCase):
    def _env(self, tmp: Path, bin_dir: Path) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONPATH"] = SRC_DIR + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        env["XDG_DATA_HOME"] = str(tmp / "xdg-data")
        env["XDG_CONFIG_HOME"] = str(tmp / "xdg-config")
        env["OCX_DB_PATH"] = str(tmp / "ocx.db")
        env["OCX_STATE_PATH"] = str(tmp / "state.json")
        env["OCX_DIAGNOSTICS_PATH"] = str(tmp / "diag.jsonl")
        env["OCX_MODELS_PATH"] = str(tmp / "models.toml")
        return env

    def _run(self, *args: str, payload: str | None):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            if payload is not None:
                payload_file = tmp / "payload.json"
                payload_file.write_text(payload, encoding="utf-8")
                script = bin_dir / "codexbar"
                script.write_text(f'#!/bin/sh\ncat "{payload_file}"\n', encoding="utf-8")
                script.chmod(script.stat().st_mode | stat.S_IEXEC)
            env = self._env(tmp, bin_dir)
            return subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "quota", *args],
                capture_output=True, text=True, env=env, timeout=30,
            )

    def test_quota_json_has_no_pii(self) -> None:
        result = self._run("--json", payload=json.dumps([CLAUDE_ITEM, CODEX_ITEM]))
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertNotIn(SECRET_EMAIL, result.stdout + result.stderr)
        data = json.loads(result.stdout)
        self.assertIsNone(data["error"])
        by_provider = {row["provider"]: row for row in data["providers"]}
        self.assertEqual(by_provider["claude"]["session_pct"], 85.0)
        self.assertEqual(by_provider["codex"]["weekly_pct"], 40.0)

    def test_quota_table_output(self) -> None:
        result = self._run(payload=json.dumps([CLAUDE_ITEM]))
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("claude", result.stdout)
        self.assertIn("85.0%", result.stdout)
        self.assertIn("29.6%", result.stdout)
        self.assertNotIn(SECRET_EMAIL, result.stdout)

    def test_quota_provider_alias_is_mapped(self) -> None:
        result = self._run("--provider", "sonnet", "--json", payload=json.dumps([CLAUDE_ITEM, CODEX_ITEM]))
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertEqual([r["provider"] for r in json.loads(result.stdout)["providers"]], ["claude"])


if __name__ == "__main__":
    unittest.main()
