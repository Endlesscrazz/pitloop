"""Hermetic proofs that the unattended loop follows the cooldown store, the registry and overrides.

Nothing here needs an agent binary, \`herdr\`, the network or the real home directory. Unit tests
drive \`run_unattended_loop\` with fake callbacks and injected clocks; CLI tests run the real
\`pitloop loop start\` path with custom harnesses that launch a tiny Python fixture script.
Every test runs under a scrubbed environment (no PITLOOP_/OCX_ settings, no live pane address).
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import inspect
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

from ocx import cli, loop_engine
from ocx.cli import main
from ocx.failover_cooldown import (
    DEFAULT_FAILOVER_COOLDOWN_SEC,
    load_active_cooldowns,
    record_quota_cooldown,
)
from ocx.harnesses import HarnessSpec, build_registry
from ocx.loop_engine import (
    GoalEnvelope,
    LoopTaskSpec,
    _quota_signal_in_stderr_or_tail,
    _stdout_tail,
    executor_vendor_family,
    list_failover_checkpoints,
    run_unattended_loop,
    select_failover_executor,
)
from ocx.schema import SQLITE_DDL

GIT = shutil.which("git") or "git"
ROOT = Path(__file__).resolve().parent.parent
# The only place in the repository that lists vendor names: the hygiene test below.
FORBIDDEN_VENDOR_WORDS = (
    "claude", "anthropic", "sonnet", "opus", "haiku", "codex", "openai", "gpt", "gemini", "google",
    "antigravity", "agy", "kimi", "mistral", "ollama",
)
T0 = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
QUOTA_STDERR = "HTTP 429: rate limit reached for this account"
ZERO = json.dumps({"total_cost_usd": 0.0, "cost_status": "zero_fixture"})


def _scrubbed_environment(extra: dict[str, str]) -> dict[str, str]:
    """The current environment minus every setting, planner-address and terminal-multiplexer name."""
    kept = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("PITLOOP_", "OCX_", "HERDR", "TMUX", "CODEX_", "CLAUDE"))
    }
    kept.update(extra)
    return kept


def _spec(name: str, provider: str, *, executable: str | None = None, aliases: tuple[str, ...] = ()) -> HarnessSpec:
    return HarnessSpec(
        name=name, family=f"fam-{name}", executable=executable or sys.executable, default_model=f"{name}-model",
        herdr_kind=name, aliases=aliases, model_provider=provider,
    )


# A registry that files two well-known names under ONE synthetic provider.
SYNTHETIC = {
    "claude": _spec("claude", "provider-z"),
    "codex": _spec("codex", "provider-z", aliases=("gpt",)),
    "gemini": _spec("gemini", "provider-q"),
    "tool-a": _spec("tool-a", "provider-a"),
    "tool-b": _spec("tool-b", "provider-b"),
    "tool-c": _spec("tool-c", "provider-c"),
}
# Custom harnesses pin no model provider, so each cooldown key is its own family name.
CUSTOM = {
    "custom-b": {"family": "fam-cb", "executable": sys.executable, "default_model": "m"},
    "tool-a": {"family": "fam-a", "executable": sys.executable, "default_model": "m"},
    "tool-b": {"family": "fam-b", "executable": sys.executable, "default_model": "m"},
    "tool-c": {"family": "fam-c", "executable": sys.executable, "default_model": "m"},
}


def _make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(SQLITE_DDL)
    return conn


def _envelope(
    tasks: tuple[tuple[str, str], ...] = (("t1", "tool-a"),),
    *,
    failover: tuple[str, ...] = (),
    max_fix_rounds: int = 2,
    tier: int = 2,
) -> GoalEnvelope:
    specs = tuple(
        LoopTaskSpec(
            task_id=task_id, goal=f"Implement {task_id}", allowed_paths=(f"src/{task_id}.py",),
            acceptance_cmd="true", executor=executor, tier=tier,
        )
        for task_id, executor in tasks
    )
    return GoalEnvelope(
        goal_id="g", title="g", project="demo", repo_root="/tmp/demo-repo", wave_branch="wave/g", base_sha="abc1234",
        spend_cap_usd=10.0, wall_clock_sec=6 * 3600.0, max_fix_rounds=max_fix_rounds, max_consecutive_failures=9,
        hook_set_hash="h", tasks=specs, failover_executors=failover,
    )


QUOTA = {"exit_code": 1, "stderr": QUOTA_STDERR}


class Rig:
    """Fake worker/verify/critic/merge that record every call; steps are consumed per executor."""

    def __init__(self, script: dict[str, list[dict[str, Any]]] | None = None, *, verdicts: list[str] | None = None):
        self.script = script or {}
        self.counts: dict[str, int] = {}
        self.calls: list[tuple[str, str, int]] = []  # (task_id, executor, round)
        self.reasons: list[str | None] = []
        self.feedbacks: list[str | None] = []
        self.verdicts = list(verdicts or [])
        self.critic_executors: list[str] = []
        self.merged: list[str] = []
        self.n = 0

    def _step(self, task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict[str, Any]:
        self.calls.append((task.task_id, task.executor, round_num))
        self.feedbacks.append(feedback)
        steps = self.script.get(task.executor, [{}])
        index = self.counts.get(task.executor, 0)
        self.counts[task.executor] = index + 1
        self.n += 1
        result = {"exit_code": 0, "stdout": "done", "tree_hash": f"tree-{self.n}", "cost_usd": 0.0}
        result.update(steps[min(index, len(steps) - 1)])
        return result

    def worker3(self, task: LoopTaskSpec, round_num: int, feedback: str | None) -> dict[str, Any]:
        return self._step(task, round_num, feedback)

    def worker4(
        self, task: LoopTaskSpec, round_num: int, feedback: str | None, *, failover_reason: str | None = None,
    ) -> dict[str, Any]:
        self.reasons.append(failover_reason)
        return self._step(task, round_num, feedback)

    def verify(self, task: LoopTaskSpec) -> dict[str, Any]:
        return {"passed": True}

    def critic(self, task: LoopTaskSpec, round_num: int) -> dict[str, Any]:
        self.critic_executors.append(task.executor)
        verdict = self.verdicts.pop(0) if self.verdicts else "approve"
        blockers = [{"title": "fix it"}] if verdict == "changes_requested" else []
        return {"verdict": verdict, "blockers": blockers, "cost_usd": 0.0}

    def merge(self, task: LoopTaskSpec, branch: str) -> tuple[bool, str]:
        self.merged.append(task.task_id)
        return True, "merged"

    def run(self, envelope: GoalEnvelope, *, legacy_worker: bool = True, **kwargs: Any) -> dict[str, Any]:
        conn = _make_db()
        self.conn = conn
        return run_unattended_loop(
            conn, envelope, worker_fn=self.worker3 if legacy_worker else self.worker4, verify_fn=self.verify,
            critic_fn=self.critic, merge_fn=self.merge, **kwargs,
        )


def _iso(moment: datetime) -> str:
    return moment.isoformat()


class _IsolatedUnitCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.cooldowns = self.tmp / "cooldowns.json"
        self.ambient_cooldowns = self.tmp / "ambient" / "failover-cooldowns.json"
        env = patch.dict(os.environ, _scrubbed_environment({
            "HOME": str(self.tmp / "home"), "TMPDIR": str(self.tmp),
            "PITLOOP_FAILOVER_COOLDOWN_PATH": str(self.ambient_cooldowns),
            "OCX_ACTIVE_OVERRIDE_PATH": str(self.tmp / "no-override.json"),
        }), clear=True)
        env.start()
        self.addCleanup(env.stop)

    def run_loop(self, rig: Rig, envelope: GoalEnvelope, **kwargs: Any) -> tuple[dict[str, Any], str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            report = rig.run(envelope, **kwargs)
        return report, err.getvalue()

    def cooldown_kwargs(self, **extra: Any) -> dict[str, Any]:
        return {
            "cooldown_path": self.cooldowns, "custom_harnesses": CUSTOM, "failover_registry": build_registry(CUSTOM),
            **extra,
        }


class NoHardcodedVendorTests(_IsolatedUnitCase):
    def test_vendor_table_is_gone_from_the_loop_engine(self) -> None:
        self.assertFalse(hasattr(loop_engine, "_VENDOR_FAMILIES"))
        self.assertNotIn("_VENDOR_FAMILIES", (ROOT / "src/pitloop/loop_engine.py").read_text(encoding="utf-8"))

    def test_helpers_cli_help_and_readme_section_hold_no_vendor_names(self) -> None:
        pattern = re.compile(r"\b(?:" + "|".join(FORBIDDEN_VENDOR_WORDS) + r")\b", re.IGNORECASE)
        sources = {
            name: inspect.getsource(getattr(loop_engine, name))
            for name in (
                "executor_vendor_family", "select_failover_executor", "_stdout_tail",
                "_quota_signal_in_stderr_or_tail", "_accepts_kwarg",
            )
        }
        cli_text = (ROOT / "src/pitloop/cli.py").read_text(encoding="utf-8")
        help_line = next(line for line in cli_text.splitlines() if 'l_start.add_argument("--failover"' in line)
        sources["--failover help"] = help_line
        for name in ("_loop_reviewer_harness", "_derived_failover_preview"):
            sources[name] = inspect.getsource(getattr(cli, name))
        readme = (ROOT / "docs" / "QUOTA-FAILOVER.md").read_text(encoding="utf-8")
        section = readme.split("### Quota failover settings", 1)[1].split("\n---\n", 1)[0]
        sources["README section"] = section
        for name, text in sources.items():
            self.assertIsNone(pattern.search(text), f"{name} names a vendor: {pattern.search(text)}")

    def test_synthetic_registry_decides_family_selection_and_loop_behavior(self) -> None:
        # Two well-known names registered under one synthetic provider share one family.
        self.assertEqual(executor_vendor_family("claude", registry=SYNTHETIC), "provider-z")
        self.assertEqual(executor_vendor_family("codex", registry=SYNTHETIC), "provider-z")
        self.assertEqual(executor_vendor_family("  Custom-X "), "custom-x")  # unregistered: its own key
        self.assertEqual(
            select_failover_executor("claude", ("codex", "gemini"), ["claude"], registry=SYNTHETIC), "gemini",
        )
        rig = Rig({"claude": [QUOTA]})
        report, _ = self.run_loop(
            rig, _envelope((("t1", "claude"),), failover=("codex", "gemini")), failover_registry=SYNTHETIC,
        )
        self.assertEqual(report["status"], "completed")
        self.assertEqual([call[1] for call in rig.calls], ["claude", "gemini"])  # codex shared the family: skipped
        # With the built-in registry the same names are two families, so codex is chosen.
        rig2 = Rig({"claude": [QUOTA]})
        self.run_loop(rig2, _envelope((("t1", "claude"),), failover=("codex", "gemini")))
        self.assertEqual([call[1] for call in rig2.calls], ["claude", "codex"])


class CanonicalNameTests(_IsolatedUnitCase):
    def test_select_returns_canonical_lower_case_names(self) -> None:
        self.assertEqual(select_failover_executor("tool-a", ("gpt",), ["tool-a"], registry=SYNTHETIC), "codex")
        registry = build_registry(CUSTOM)
        self.assertEqual(select_failover_executor("tool-a", ("Custom-B",), ["tool-a"], registry=registry), "custom-b")

    def test_canonical_names_reach_worker_and_checkpoint(self) -> None:
        for chain, expected, kwargs in (
            (("gpt",), "codex", {"failover_registry": SYNTHETIC}),
            (("Custom-B",), "custom-b", {"custom_harnesses": CUSTOM}),
        ):
            with self.subTest(entry=chain[0]):
                rig = Rig({"tool-a": [QUOTA]})
                report, _ = self.run_loop(rig, _envelope(failover=chain), **kwargs)
                self.assertEqual([call[1] for call in rig.calls], ["tool-a", expected])
                self.assertEqual(list_failover_checkpoints(rig.conn, report["run_id"])[0]["to_executor"], expected)

    def test_explicit_chain_never_drops_a_name_for_a_missing_binary(self) -> None:
        registry = {**SYNTHETIC, "tool-missing": _spec("tool-missing", "provider-m", executable="absent-binary-xyz")}
        self.assertEqual(
            select_failover_executor("tool-a", ("tool-missing", "tool-b"), ["tool-a"], registry=registry),
            "tool-missing",
        )


class TailGuardTests(_IsolatedUnitCase):
    def test_stdout_tail_keeps_last_non_empty_lines_and_caps_characters(self) -> None:
        text = "\n".join(f"line {i}\n" for i in range(10))
        self.assertEqual(_stdout_tail(text), "line 5\nline 6\nline 7\nline 8\nline 9")
        self.assertEqual(_stdout_tail("a" * 900), "a" * 500)
        self.assertEqual(_stdout_tail("", max_lines=3), "")

    def test_quota_signal_rules(self) -> None:
        early = "429 rate limit mentioned in a log\n" + "\n".join(f"ok {i}" for i in range(8))
        self.assertTrue(_quota_signal_in_stderr_or_tail(1, QUOTA_STDERR, ""))
        self.assertTrue(_quota_signal_in_stderr_or_tail(0, QUOTA_STDERR, ""))
        self.assertTrue(_quota_signal_in_stderr_or_tail(1, "", "x\nError: HTTP 429 too many requests"))
        self.assertFalse(_quota_signal_in_stderr_or_tail(0, "", "x\nError: HTTP 429 too many requests"))
        self.assertFalse(_quota_signal_in_stderr_or_tail(1, "AssertionError: bad value", early))

    def test_quota_text_earlier_in_stdout_then_an_ordinary_crash_parks_without_cooldown_or_switch(self) -> None:
        early = "retrying after 429 rate limit (info)\n" + "\n".join(f"step {i} ok" for i in range(8))
        crash = {"exit_code": 1, "stdout": early + "\nAssertionError: bad value", "stderr": "AssertionError: bad value"}
        rig = Rig({"tool-a": [crash]})
        report, err = self.run_loop(rig, _envelope(failover=("tool-b",)), **self.cooldown_kwargs())
        self.assertEqual(report["parked_tasks"]["t1"], "quota_exceeded: non-retryable worker failure")
        self.assertEqual([call[1] for call in rig.calls], ["tool-a"])
        self.assertFalse(self.cooldowns.exists())
        self.assertEqual(report["failovers"], [])
        self.assertNotIn("loop failover", err)

    def test_quota_in_the_output_tail_or_stderr_writes_cooldown_and_switches(self) -> None:
        for step in (
            {"exit_code": 1, "stdout": "one\ntwo\nError: 429 too many requests"},
            {"exit_code": 1, "stderr": QUOTA_STDERR},
        ):
            with self.subTest(step=sorted(step)):
                self.cooldowns.unlink(missing_ok=True)
                rig = Rig({"tool-a": [step]})
                report, _ = self.run_loop(rig, _envelope(failover=("tool-b",)), **self.cooldown_kwargs())
                self.assertEqual(report["status"], "completed")
                self.assertEqual([call[1] for call in rig.calls], ["tool-a", "tool-b"])
                entry = load_active_cooldowns(path=self.cooldowns)["fam-a"]
                self.assertEqual(entry.source, "automatic")


class CooldownLifecycleTests(_IsolatedUnitCase):
    def two_tasks(self, **kwargs: Any) -> GoalEnvelope:
        return _envelope((("t1", "tool-a"), ("t2", "tool-a")), **kwargs)

    def test_reactive_quota_records_automatic_cooldown_even_when_the_chain_is_spent_then_task_two_skips(self) -> None:
        rig = Rig({"tool-a": [QUOTA], "tool-b": [QUOTA]})
        report, _ = self.run_loop(
            rig, self.two_tasks(), **self.cooldown_kwargs(
                cooldown_ttl_sec=777, failover_chain_fn=lambda current: ("tool-b",),
            ),
        )
        entries = load_active_cooldowns(path=self.cooldowns)
        self.assertEqual(set(entries), {"fam-a", "fam-b"})
        for entry in entries.values():
            self.assertEqual(entry.source, "automatic")
            self.assertEqual(entry.reason, "quota_exceeded")
            recorded = datetime.fromisoformat(entry.recorded_at)
            self.assertEqual(datetime.fromisoformat(entry.expires_at) - recorded, timedelta(seconds=777))
        self.assertIn("failover chain exhausted", report["parked_tasks"]["t1"])
        # Task 2 launched zero workers: both families were already cooling down.
        self.assertEqual([call for call in rig.calls if call[0] == "t2"], [])
        self.assertTrue(report["parked_tasks"]["t2"].startswith("quota_cooldown_active:"))
        self.assertIn("earliest_expiry=", report["parked_tasks"]["t2"])

    def test_task_two_skips_to_a_healthy_family_without_a_wasted_worker_call(self) -> None:
        rig = Rig({"tool-a": [QUOTA]})
        report, err = self.run_loop(
            rig, self.two_tasks(), **self.cooldown_kwargs(
                failover_chain_fn=lambda current: ("tool-b", "tool-c"), failover_mode="derived",
            ),
        )
        self.assertEqual(report["status"], "completed")
        self.assertEqual([(c[0], c[1]) for c in rig.calls], [("t1", "tool-a"), ("t1", "tool-b"), ("t2", "tool-b")])
        reasons = [row["reason"] for row in report["failovers"]]
        self.assertTrue(reasons[0].startswith("quota_exceeded:"))
        self.assertTrue(reasons[1].startswith("quota_cooldown_active: fam-a (quota_exceeded, source=automatic"))
        self.assertEqual(
            [line for line in err.splitlines() if "loop failover" in line],
            [
                "pitloop: loop failover (mode=derived): tool-a -> tool-b (quota_exceeded)",
                "pitloop: loop failover (mode=derived): tool-a -> tool-b (cooldown_active)",
            ],
        )

    def test_manual_cooldown_skips_the_family_before_launch(self) -> None:
        record_quota_cooldown(
            "tool-a", ttl_sec=3600, source="manual", custom=CUSTOM, path=self.cooldowns, now=T0,
        )
        rig = Rig()
        report, _ = self.run_loop(
            rig, _envelope(failover=("tool-b",)), now_iso_fn=lambda: _iso(T0), **self.cooldown_kwargs(),
        )
        self.assertEqual([call[1] for call in rig.calls], ["tool-b"])
        self.assertIn("source=manual", report["failovers"][0]["reason"])

    def test_parking_on_an_active_cooldown_writes_nothing_and_never_extends_it(self) -> None:
        for name in ("tool-a", "tool-b"):
            record_quota_cooldown(name, ttl_sec=3600, source="manual", custom=CUSTOM, path=self.cooldowns, now=T0)
        before = self.cooldowns.read_bytes()
        later = T0 + timedelta(minutes=10)
        rig = Rig()
        report, _ = self.run_loop(
            rig, _envelope(failover=("tool-b",)), now_iso_fn=lambda: _iso(later), **self.cooldown_kwargs(),
        )
        self.assertEqual(rig.calls, [])
        reason = report["parked_tasks"]["t1"]
        self.assertTrue(reason.startswith("quota_cooldown_active: no healthy failover executor for tool-a"))
        self.assertIn(f"earliest_expiry={_iso(T0 + timedelta(hours=1))}", reason)
        self.assertEqual(self.cooldowns.read_bytes(), before)

    def test_expiry_through_the_injected_clock_restores_eligibility(self) -> None:
        record_quota_cooldown("tool-a", ttl_sec=600, custom=CUSTOM, path=self.cooldowns, now=T0)
        rig = Rig()
        self.run_loop(
            rig, _envelope(failover=("tool-b",)), now_iso_fn=lambda: _iso(T0 + timedelta(seconds=601)),
            **self.cooldown_kwargs(),
        )
        self.assertEqual([call[1] for call in rig.calls], ["tool-a"])

    def test_no_injected_clock_uses_the_real_utc_clock(self) -> None:
        record_quota_cooldown("tool-a", ttl_sec=3600, custom=CUSTOM, path=self.cooldowns)  # real now
        rig = Rig()
        self.run_loop(rig, _envelope(failover=("tool-b",)), **self.cooldown_kwargs())
        self.assertEqual([call[1] for call in rig.calls], ["tool-b"])
        self.cooldowns.unlink()
        past = datetime.now(timezone.utc) - timedelta(hours=2)
        record_quota_cooldown("tool-a", ttl_sec=60, custom=CUSTOM, path=self.cooldowns, now=past)
        rig2 = Rig()
        self.run_loop(rig2, _envelope(failover=("tool-b",)), **self.cooldown_kwargs())
        self.assertEqual([call[1] for call in rig2.calls], ["tool-a"])

    def test_direct_calls_without_a_cooldown_path_write_no_file(self) -> None:
        rig = Rig({"tool-a": [QUOTA]})
        report, _ = self.run_loop(rig, _envelope(failover=("tool-b",)))
        self.assertEqual(report["status"], "completed")
        self.assertFalse(self.ambient_cooldowns.exists())
        self.assertFalse(self.ambient_cooldowns.parent.exists())
        self.assertEqual(list(self.tmp.rglob("*cooldown*")), [])

    def test_legacy_three_argument_worker_survives_failover_and_cooldowns(self) -> None:
        self.assertNotIn("failover_reason", inspect.signature(Rig().worker3).parameters)
        rig = Rig({"tool-a": [QUOTA]})
        report, _ = self.run_loop(rig, _envelope(failover=("tool-b",)), legacy_worker=True, **self.cooldown_kwargs())
        self.assertEqual(report["status"], "completed")
        self.assertEqual(rig.reasons, [])

    def test_four_argument_worker_gets_failover_reason_and_keeps_it_for_round_two(self) -> None:
        rig = Rig({"tool-a": [QUOTA]}, verdicts=["changes_requested", "approve"])
        report, _ = self.run_loop(
            rig, _envelope(failover=("tool-b",)), legacy_worker=False, **self.cooldown_kwargs(),
        )
        self.assertEqual(report["status"], "completed")
        self.assertEqual([(c[1], c[2]) for c in rig.calls], [("tool-a", 1), ("tool-b", 1), ("tool-b", 2)])
        self.assertEqual(rig.reasons, [None, "quota_exceeded", "quota_exceeded"])
        self.assertEqual(rig.critic_executors, ["tool-b", "tool-b"])

    def test_proactive_gate_avoids_cooling_down_families(self) -> None:
        record_quota_cooldown("tool-b", ttl_sec=3600, source="manual", custom=CUSTOM, path=self.cooldowns, now=T0)
        blocked = {"tool-a"}
        rig = Rig()
        report, err = self.run_loop(
            rig, _envelope(failover=("tool-b", "tool-c")), now_iso_fn=lambda: _iso(T0), failover_mode="cli",
            quota_check_fn=lambda executor: (executor not in blocked, "cap reached", None), **self.cooldown_kwargs(),
        )
        self.assertEqual([call[1] for call in rig.calls], ["tool-c"])
        self.assertIn("pitloop: loop failover (mode=cli): tool-a -> tool-c (quota_gate)", err)

    def test_resolve_executor_fn_sets_the_starting_executor_without_mutating_the_envelope(self) -> None:
        envelope = _envelope(failover=("tool-c",))
        rig = Rig()
        self.run_loop(rig, envelope, resolve_executor_fn=lambda spec: "tool-b")
        self.assertEqual([call[1] for call in rig.calls], ["tool-b"])
        self.assertEqual(envelope.tasks[0].executor, "tool-a")

    def test_failover_chain_fn_wins_over_the_envelope_chain(self) -> None:
        rig = Rig({"tool-a": [QUOTA]})
        self.run_loop(rig, _envelope(failover=("tool-b",)), failover_chain_fn=lambda current: ("tool-c",))
        self.assertEqual([call[1] for call in rig.calls], ["tool-a", "tool-c"])


# ---------------------------------------------------------------------------------------------
# Real CLI proofs: custom harnesses launch a tiny fixture script as the worker (or the critic).
# ---------------------------------------------------------------------------------------------

WORKER_SCRIPT = r'''
import json, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
GIT = %(git)r
worktree = Path(sys.argv[1])
task_id = Path(sys.argv[2]).name[: -len(".prompt.md")]
options = dict(zip(sys.argv[3::2], sys.argv[4::2]))
name, model = options["--name"], options.get("--model")
calls = HERE / "calls.jsonl"
rows = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
prior = sum(1 for row in rows if row["task_id"] == task_id and row["name"] == name)
with calls.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"task_id": task_id, "name": name, "model": model, "index": prior}) + "\n")
scenario_path = HERE / "scenario.json"
scenario = json.loads(scenario_path.read_text()) if scenario_path.exists() else {}
steps = scenario.get(name, [{}])
step = steps[min(prior, len(steps) - 1)]
if not step.get("nowrite"):
    rel = "src/%%s.py" %% task_id
    target = worktree / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("VALUE = %%d\n" %% len(rows), encoding="utf-8")
    for args in (("add", "-A", "--", rel), ("commit", "-q", "-m", "fixture " + task_id)):
        subprocess.run(
            [GIT, "-C", str(worktree), "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", *args], check=True, capture_output=True,
        )
sys.stderr.write(step.get("stderr", ""))
sys.stdout.write(step.get("stdout", "") + %(zero)r + "\n")
sys.exit(step.get("exit", 0))
'''

CRITIC_SCRIPT = r'''
import json, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.stdin.read()
options = dict(zip(sys.argv[1::2], sys.argv[2::2]))
log = HERE / "critic_calls.jsonl"
rows = log.read_text().splitlines() if log.exists() else []
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"name": options.get("--name")}) + "\n")
plan_path = HERE / "critic.json"
plan = json.loads(plan_path.read_text()) if plan_path.exists() else []
extra = plan[min(len(rows), len(plan) - 1)] if plan else {}
payload = {"verdict": "approve", "summary": "Reviewed the whole diff.", "blockers": [], "notes": [],
           "reviewed_files": ["src/t1.py", "src/t2.py"], "total_cost_usd": 0.0}
payload.update(extra)
sys.stdout.write(json.dumps(payload))
'''
FIX_BLOCKER = {
    "category": "bug", "file_path": "src/t1.py", "line_number": 1, "title": "Please fix", "detail": "detail",
    "suggested_fix": "do it", "action": "fix",
}


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


class LoopFailoverCliBase(unittest.TestCase):
    """A git repo, a config with custom harnesses tool-a/b/c, and a scrubbed environment."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for args in (("init", "-q"), ("config", "user.email", "t@example.invalid"), ("config", "user.name", "T"),
                     ("config", "commit.gpgsign", "false")):
            self.git(*args)
        (self.repo / "README.md").write_text("fixture\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "initial")
        self.fixture = self.root / "fixture"
        self.fixture.mkdir()
        (self.fixture / "worker.py").write_text(WORKER_SCRIPT % {"git": GIT, "zero": ZERO}, encoding="utf-8")
        (self.fixture / "critic.py").write_text(CRITIC_SCRIPT, encoding="utf-8")
        self.config = self.root / "config.json"
        self.goal = self.root / "goal.toml"
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        self.override_path = self.root / "override.json"
        self.cooldown_path = self.root / "cooldowns.json"
        # No agent binary on PATH: only git (symlinked) plus the system directories.
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "git").symlink_to(GIT)
        env = patch.dict(os.environ, _scrubbed_environment({
            "OCX_CONFIG_PATH": str(self.config), "HOME": str(self.root / "home"), "TMPDIR": str(self.root),
            "OCX_ACTIVE_OVERRIDE_PATH": str(self.override_path),
            "PITLOOP_FAILOVER_COOLDOWN_PATH": str(self.cooldown_path),
            "PATH": f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin", "OCX_DISABLE_PLANNER_NOTIFY": "1",
        }), clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.write_config()

    def git(self, *args: str) -> str:
        return subprocess.run([GIT, "-C", str(self.repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    def harness(
        self, name: str, *, critic: str | None = None, missing: bool = False, critic_only: bool = False,
        provider: str | None = None, send_model: bool = True,
    ) -> dict[str, Any]:
        spec: dict[str, Any] = {
            "family": f"fam-{name}", "executable": "pitloop-absent-binary-xyz" if missing else sys.executable,
            "default_model": f"{name}-model",
        }
        if provider:  # a strict review needs known, opposite model providers
            spec["model_provider"] = provider
        if critic_only:
            spec["critic_argv_template"] = ["-B", str(self.fixture / "critic.py"), "--name", name]
            return spec
        spec["argv_template"] = [
            "-B", str(self.fixture / "worker.py"), "{worktree}", "{prompt_file}", "--name", name,
            *(("--model", "{model}") if send_model else ()),
        ]
        if critic:
            spec["preferred_critics"] = [critic]
        return spec

    def write_config(
        self, harnesses: dict[str, dict[str, Any]] | None = None, defaults: dict[str, Any] | None = None,
    ) -> None:
        if harnesses is None:
            harnesses = {name: self.harness(name) for name in ("tool-a", "tool-b", "tool-c")}
            harnesses["tool-missing"] = self.harness("tool-missing", missing=True)
        self.config.write_text(json.dumps({"harnesses": harnesses, "defaults": defaults or {}}), encoding="utf-8")

    def scenario(self, steps: dict[str, list[dict[str, Any]]]) -> None:
        (self.fixture / "scenario.json").write_text(json.dumps(steps), encoding="utf-8")

    def calls(self, task_id: str | None = None) -> list[dict[str, Any]]:
        path = self.fixture / "calls.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row for row in rows if task_id is None or row["task_id"] == task_id]

    def names(self, task_id: str | None = None) -> list[str]:
        return [row["name"] for row in self.calls(task_id)]

    def write_goal(self, tasks: list[tuple[str, str]] = (("t1", "tool-a"),), *, tier: int = 1, extra: str = "") -> None:
        blocks = "\n".join(
            f'[[tasks]]\ntask_id = "{task_id}"\ngoal = "Fixture {task_id}"\ntier = {tier}\nexecutor = "{executor}"\n'
            f'allowed_paths = ["src/{task_id}.py"]\nacceptance_cmd = "true"\n'
            for task_id, executor in tasks
        )
        self.goal.write_text(
            f'goal_id = "e2e"\nwave_branch = "wave/e2e"\nrepo_root = "{self.repo}"\n{extra}\n{blocks}', encoding="utf-8",
        )

    def start(self, *extra: str, execute: bool = True) -> tuple[int, dict[str, Any] | None, str]:
        argv = ["loop", "start", "--goal", str(self.goal), "--spend", "5", *extra,
                "--db", str(self.db), "--state-out", str(self.state), "--json"]
        argv.append("--execute" if execute else "--dry-run")
        code, out, err = run_cli(argv)
        payload = json.loads(out) if out.strip().startswith("{") else None
        return code, payload, err

    def use_executor(self, executor: str, *extra: str) -> None:
        code, out, err = run_cli(["use", "--executor", executor, *extra])
        self.assertEqual(code, 0, out + err)

    @staticmethod
    def switch_lines(err: str) -> list[str]:
        return [line for line in err.splitlines() if line.startswith("pitloop: loop failover")]


class ChainModeCliTests(LoopFailoverCliBase):
    def test_config_mode_drops_uninstalled_names_and_never_wanders_past_the_configured_chain(self) -> None:
        self.write_config(defaults={"failover_executors": ["tool-missing", "tool-b"]})
        self.write_goal()
        dry_code, dry, _ = self.start(execute=False)
        self.assertEqual(dry_code, 0)
        self.assertEqual(dry["failover_mode"], "config")
        self.assertEqual(dry["failover_executors"], ["tool-missing", "tool-b"])
        self.assertEqual(dry["derived_failover_chains"], {})
        self.scenario({"tool-a": [{"nowrite": True, "exit": 1, "stderr": QUOTA_STDERR}],
                       "tool-b": [{"nowrite": True, "exit": 1, "stderr": QUOTA_STDERR}]})
        code, payload, err = self.start()
        self.assertEqual(code, 1, err)
        # tool-missing spent no hop and tool-c (not configured) was never tried.
        self.assertEqual(self.names(), ["tool-a", "tool-b"])
        # tool-b's own configured chain is empty once its family is excluded, so the task parks as before.
        self.assertEqual(payload["parked_tasks"]["t1"], "quota_exceeded: non-retryable worker failure")
        self.assertEqual(set(load_active_cooldowns(path=self.cooldown_path)), {"fam-tool-a", "fam-tool-b"})
        self.assertEqual(self.switch_lines(err), ["pitloop: loop failover (mode=config): tool-a -> tool-b (quota_exceeded)"])

    def test_cli_failover_keeps_exact_user_order_and_the_reported_mode(self) -> None:
        self.write_goal(extra='failover_executors = ["tool-b"]')
        code, dry, _ = self.start("--failover", "tool-missing,tool-c,tool-b", execute=False)
        self.assertEqual(code, 0)
        self.assertEqual((dry["failover_mode"], dry["derived_failover_chains"]), ("cli", {}))
        self.assertEqual(dry["failover_executors"], ["tool-missing", "tool-c", "tool-b"])
        self.scenario({"tool-a": [{"nowrite": True, "exit": 1, "stderr": QUOTA_STDERR}]})
        code, payload, err = self.start("--failover", "tool-c,tool-b")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.names(), ["tool-a", "tool-c"])  # user order, no reviewer-last reordering
        self.assertEqual(self.switch_lines(err), ["pitloop: loop failover (mode=cli): tool-a -> tool-c (quota_exceeded)"])

    def test_goal_toml_chain_keeps_exact_order_and_beats_the_config_chain(self) -> None:
        self.write_config(defaults={"failover_executors": ["tool-b"]})
        self.write_goal(extra='failover_executors = ["tool-missing", "tool-c"]')
        code, dry, _ = self.start(execute=False)
        self.assertEqual(code, 0)
        self.assertEqual((dry["failover_mode"], dry["failover_executors"]), ("goal", ["tool-missing", "tool-c"]))
        self.assertEqual(dry["derived_failover_chains"], {})

    def test_unset_chain_is_derived_and_visible_in_the_dry_run(self) -> None:
        harnesses = {name: self.harness(name) for name in ("tool-a", "tool-b", "tool-c")}
        harnesses["tool-missing"] = self.harness("tool-missing", missing=True)
        harnesses["tool-a"]["preferred_critics"] = ["tool-b"]
        harnesses["tool-b"]["critic_argv_template"] = ["-B", str(self.fixture / "critic.py"), "--name", "tool-b"]
        self.write_config(harnesses)
        self.write_goal([("t1", "tool-a"), ("t2", "auto")])
        code, dry, err = self.start(execute=False)
        self.assertEqual(code, 0, err)
        self.assertEqual(dry["failover_executors"], [])
        self.assertEqual(dry["failover_mode"], "derived")
        # Installed registered tools only; the resolved reviewer (tool-b) goes last; tool-missing is dropped.
        self.assertEqual(dry["derived_failover_chains"]["t1"], ["tool-c", "tool-b"])
        # An "auto" task has no named start, so every installed registered tool is previewed.
        self.assertEqual(set(dry["derived_failover_chains"]["t2"]), {"tool-a", "tool-b", "tool-c"})

    def test_derived_mode_switches_where_the_loop_used_to_park_and_says_so_on_stderr(self) -> None:
        self.write_goal()
        self.scenario({"tool-a": [{"nowrite": True, "exit": 1, "stderr": QUOTA_STDERR}]})
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(self.names(), ["tool-a", "tool-b"])
        self.assertEqual(self.switch_lines(err), ["pitloop: loop failover (mode=derived): tool-a -> tool-b (quota_exceeded)"])
        self.assertEqual(payload["failovers"][0]["to_executor"], "tool-b")

    def test_derived_mode_puts_the_reviewer_last(self) -> None:
        harnesses = {name: self.harness(name) for name in ("tool-a", "tool-b", "tool-c")}
        harnesses["tool-a"]["preferred_critics"] = ["tool-b"]
        harnesses["tool-b"]["critic_argv_template"] = ["-B", str(self.fixture / "critic.py"), "--name", "tool-b"]
        self.write_config(harnesses)
        self.write_goal()
        self.scenario({"tool-a": [{"nowrite": True, "exit": 1, "stderr": QUOTA_STDERR}]})
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.names(), ["tool-a", "tool-c"])
        self.assertIn("mode=derived): tool-a -> tool-c", err)


class FalsePositiveCliTests(LoopFailoverCliBase):
    def test_quota_words_early_in_stdout_before_an_ordinary_crash_do_not_switch_tools(self) -> None:
        self.write_goal()
        early = "retry notice: 429 rate limit seen in a log line\n" + "\n".join(f"step {i} fine" for i in range(8))
        self.scenario({"tool-a": [{"nowrite": True, "exit": 1, "stdout": early + "\nAssertionError: bad value\n",
                                   "stderr": "AssertionError: bad value"}]})
        code, payload, err = self.start()
        self.assertEqual(code, 1, err)
        self.assertEqual(self.names(), ["tool-a"])
        self.assertEqual(payload["parked_tasks"]["t1"], "quota_exceeded: non-retryable worker failure")
        self.assertEqual(payload["failovers"], [])
        self.assertEqual(self.switch_lines(err), [])
        self.assertFalse(self.cooldown_path.exists())

    def test_quota_in_the_output_tail_with_a_failing_exit_switches_and_records_a_cooldown(self) -> None:
        self.write_goal()
        self.scenario({"tool-a": [{"nowrite": True, "exit": 1, "stdout": "working\nrequest failed: HTTP 429 too many requests\n"}]})
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.names(), ["tool-a", "tool-b"])
        self.assertEqual(set(load_active_cooldowns(path=self.cooldown_path)), {"fam-tool-a"})


class CooldownCliTests(LoopFailoverCliBase):
    def test_second_task_skips_the_cooling_family_and_the_ttl_comes_from_config(self) -> None:
        self.write_config(defaults={"failover_cooldown_sec": 777})
        self.write_goal([("t1", "tool-a"), ("t2", "tool-a")])
        self.scenario({"tool-a": [{"nowrite": True, "exit": 1, "stderr": QUOTA_STDERR}]})
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.names("t1"), ["tool-a", "tool-b"])
        self.assertEqual(self.names("t2"), ["tool-b"])  # tool-a never launched for task 2
        entry = load_active_cooldowns(path=self.cooldown_path)["fam-tool-a"]
        self.assertEqual((entry.source, entry.reason), ("automatic", "quota_exceeded"))
        span = datetime.fromisoformat(entry.expires_at) - datetime.fromisoformat(entry.recorded_at)
        self.assertEqual(span, timedelta(seconds=777))
        self.assertTrue(payload["failovers"][1]["reason"].startswith("quota_cooldown_active: fam-tool-a"))

    def test_manual_cooldown_in_the_store_skips_the_family_before_launch(self) -> None:
        self.write_goal()
        record_quota_cooldown("tool-a", ttl_sec=3600, source="manual", custom=self.read_custom(), path=self.cooldown_path)
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.names(), ["tool-b"])
        self.assertIn("source=manual", payload["failovers"][0]["reason"])

    def read_custom(self) -> dict[str, Any]:
        return json.loads(self.config.read_text())["harnesses"]


class OverrideCliTests(LoopFailoverCliBase):
    def test_active_executor_override_governs_the_launch_and_its_model(self) -> None:
        self.write_goal([("t1", "tool-c")])
        self.use_executor("tool-a", "--model", "override-model")
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual([(r["name"], r["model"]) for r in self.calls()], [("tool-a", "override-model")])

    def test_override_governs_tasks_that_say_auto(self) -> None:
        self.write_goal([("t1", "auto")])
        self.use_executor("tool-b")
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.names(), ["tool-b"])

    def test_quota_failover_lifts_the_override_with_the_replacements_own_model(self) -> None:
        self.write_goal([("t1", "tool-c")])
        self.use_executor("tool-a", "--model", "override-model")
        self.scenario({"tool-a": [{"nowrite": True, "exit": 1, "stderr": QUOTA_STDERR}]})
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(
            [(r["name"], r["model"]) for r in self.calls()], [("tool-a", "override-model"), ("tool-b", "tool-b-model")],
        )
        self.assertNotIn("override-model", [r["model"] for r in self.calls() if r["name"] != "tool-a"])
        self.assertIn("pitloop: quota failover: executor override tool-a replaced by tool-b", err)
        self.assertEqual(len(self.switch_lines(err)), 1)

    def test_override_already_cooling_down_opens_cleanly_before_launch(self) -> None:
        self.write_goal([("t1", "tool-c")])
        self.use_executor("tool-a")
        record_quota_cooldown("tool-a", ttl_sec=3600, custom=self.read_custom(), path=self.cooldown_path)
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual([(r["name"], r["model"]) for r in self.calls()], [("tool-b", "tool-b-model")])
        self.assertIn("quota failover: executor override tool-a replaced by tool-b", err)

    def read_custom(self) -> dict[str, Any]:
        return json.loads(self.config.read_text())["harnesses"]

    def test_corrupt_override_file_warns_once_and_the_task_keeps_its_own_executor(self) -> None:
        self.write_goal()
        self.override_path.write_text("{not json", encoding="utf-8")
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(err.count("active override file is corrupt"), 1, err)
        self.assertEqual(self.names(), ["tool-a"])

    def test_expired_override_file_warns_once_and_is_not_enforced(self) -> None:
        self.write_goal()
        stale = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self.override_path.write_text(json.dumps({"executor": "tool-b", "expires_at": stale}), encoding="utf-8")
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(err.count("active override file is expired"), 1, err)
        self.assertEqual(self.names(), ["tool-a"])

    def test_reviewer_override_is_never_lifted_and_only_executor_decisions_are_made(self) -> None:
        self.write_goal([("t1", "tool-a")])
        self.use_executor("tool-a")
        code, out, err = run_cli(["use", "--reviewer", "tool-c"])
        self.assertEqual(code, 0, out + err)
        self.scenario({"tool-a": [{"nowrite": True, "exit": 1, "stderr": QUOTA_STDERR}]})
        roles: list[str] = []
        real = cli.resolve_role_override

        def spy(role: str, **kwargs: Any) -> Any:
            roles.append(role)
            return real(role, **kwargs)

        with patch.object(cli, "resolve_role_override", spy):
            code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(set(roles), {"executor"})
        # The derived chain puts the overridden reviewer last, so the failover goes to the other tool.
        self.assertEqual(self.names(), ["tool-a", "tool-b"])
        saved = json.loads(self.override_path.read_text())
        self.assertEqual(saved["reviewer"], "tool-c")


class InitialOverrideDecisionCliTests(LoopFailoverCliBase):
    """The initial override decision (harness, model, notice) survives into the launch and fix rounds.

    Built-in harness names carry model aliases, so these tests launch through the real adapters but
    swap the spawned process for the fixture worker script (the argv the adapter built is not run).
    """

    CRASH = {"nowrite": True, "exit": 1, "stderr": "boom: ordinary crash"}
    ALIAS_MODEL = "claude-opus-5-5"  # what the built-in alias "opus" carries
    OVERRIDE_MODEL = "claude-haiku-4-5"

    def setUp(self) -> None:
        super().setUp()
        worker = self.fixture / "worker.py"

        class FixtureBackend(cli.SubprocessBackend):
            def launch(self, plan: Any, *, task_id: str, wait: bool = False, on_launch: Any = None) -> Any:
                real_popen = self._popen

                def redirect(argv: Any, **kwargs: Any) -> Any:
                    cwd = Path(kwargs["cwd"])
                    return real_popen(
                        [sys.executable, "-B", str(worker), str(cwd), str(cwd.parent / f"{task_id}.prompt.md"),
                         "--name", plan.executor, "--model", plan.model], **kwargs,
                    )

                self._popen = redirect
                return super().launch(plan, task_id=task_id, wait=wait, on_launch=on_launch)

        patcher = patch.object(cli, "SubprocessBackend", FixtureBackend)
        patcher.start()
        self.addCleanup(patcher.stop)

    def models(self) -> list[tuple[str, str]]:
        return [(row["name"], row["model"]) for row in self.calls()]

    def test_compatible_alias_model_survives_the_launch_and_an_ordinary_fix_round(self) -> None:
        self.write_goal([("t1", "opus")])
        self.use_executor("claude", "--model", self.OVERRIDE_MODEL)
        self.scenario({"claude": [self.CRASH, {}]})
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.models(), [("claude", self.ALIAS_MODEL), ("claude", self.ALIAS_MODEL)])
        self.assertNotIn("override forces", err)  # a compatible request is not an enforcement

    def test_conflicting_task_executor_reports_the_enforcement_notice_once(self) -> None:
        self.write_goal([("t1", "codex")])
        self.use_executor("claude", "--model", self.OVERRIDE_MODEL)
        self.scenario({"claude": [self.CRASH, {}]})
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.models(), [("claude", self.OVERRIDE_MODEL), ("claude", self.OVERRIDE_MODEL)])
        self.assertEqual(err.count("active override forces executor=claude (ignoring explicit --executor codex"), 1, err)

    def test_quota_failover_after_an_alias_decision_drops_the_original_model(self) -> None:
        self.write_goal([("t1", "opus")])
        self.use_executor("claude", "--model", self.OVERRIDE_MODEL)
        self.scenario({"claude": [{"nowrite": True, "exit": 1, "stderr": QUOTA_STDERR}]})
        code, payload, err = self.start("--failover", "codex")
        self.assertEqual(code, 0, err)
        replacement_model = build_registry(None)["codex"].default_model
        self.assertEqual(self.models(), [("claude", self.ALIAS_MODEL), ("codex", replacement_model)])
        self.assertIn("quota failover: executor override claude replaced by codex", err)

    def test_worker_without_a_prior_executor_resolution_still_resolves_cleanly(self) -> None:
        self.write_goal([("t1", "codex")])
        self.use_executor("claude", "--model", self.OVERRIDE_MODEL)
        self.scenario({"claude": [self.CRASH, {}]})
        real = cli.run_unattended_loop

        def without_resolver(conn: Any, envelope: Any, **kwargs: Any) -> Any:
            kwargs.pop("resolve_executor_fn")
            return real(conn, envelope, **kwargs)

        with patch.object(cli, "run_unattended_loop", without_resolver):
            code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.models(), [("claude", self.OVERRIDE_MODEL), ("claude", self.OVERRIDE_MODEL)])
        self.assertIn("active override forces executor=claude (ignoring explicit --executor codex", err)


class CriticAlignmentCliTests(LoopFailoverCliBase):
    def setUp(self) -> None:
        super().setUp()
        harnesses = {
            "tool-a": self.harness("tool-a", critic="rev-a", provider="anthropic", send_model=False),
            "tool-b": self.harness("tool-b", critic="rev-b", provider="openai", send_model=False),
            "rev-a": self.harness("rev-a", critic_only=True, provider="google"),
            "rev-b": self.harness("rev-b", critic_only=True, provider="google"),
        }
        self.write_config(harnesses, defaults={"failover_executors": ["tool-b"]})

    def reviewers(self) -> list[str]:
        with sqlite3.connect(self.db) as conn:
            return [row[0] for row in conn.execute("SELECT reviewer FROM critic_reviews ORDER BY review_id")]

    def test_critic_reviews_the_failover_worker_and_the_replacement_survives_round_two(self) -> None:
        self.write_goal(tier=2)
        self.use_executor("tool-a")
        self.scenario({"tool-a": [{"nowrite": True, "exit": 1, "stderr": QUOTA_STDERR}]})
        (self.fixture / "critic.json").write_text(json.dumps([
            {"verdict": "changes_requested", "blockers": [FIX_BLOCKER]}, {},
        ]), encoding="utf-8")
        code, payload, err = self.start()
        self.assertEqual(code, 0, err)
        self.assertEqual(payload["status"], "completed")
        # Round 1 on tool-a (quota), round 1 and round 2 on tool-b: it never snaps back to tool-a.
        self.assertEqual(self.names(), ["tool-a", "tool-b", "tool-b"])
        # The critic was picked for the actual author (tool-b), not the overridden tool-a.
        self.assertEqual(self.reviewers(), ["rev-b", "rev-b"])


class ReadmeHygieneTests(unittest.TestCase):
    def section(self) -> str:
        readme = (ROOT / "docs" / "QUOTA-FAILOVER.md").read_text(encoding="utf-8")
        return readme.split("### Quota failover settings", 1)[1].split("\n---\n", 1)[0]

    def test_section_has_no_packet_labels_or_stale_claims(self) -> None:
        text = self.section()
        for stale in ("Nothing reads them yet", "foundation only", "next packets", "do not trigger automatic"):
            self.assertNotIn(stale, text)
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

    def test_section_states_the_new_behavior_and_the_remaining_gaps(self) -> None:
        text = self.section()
        flat = " ".join(text.replace("`", "").split()).lower()
        for setting in ("defaults.failover_executors", "defaults.failover_cooldown_sec", "PITLOOP_FAILOVER_COOLDOWN_PATH"):
            self.assertIn(setting, text)
        for command in ("pitloop loop start", "pitloop run", "pitloop cooldown"):
            self.assertIn(command, text)
        for boundary in ("not per account", "never pick or block a reviewer", "autofix", "inplace"):
            self.assertIn(boundary, text)
        # Automatic switching belongs to the loop alone; every other launch is manual; the tail bound is stated.
        self.assertIn("pitloop loop start and headless pitloop run --backend subprocess --wait switch tools automatically", flat)
        self.assertIn("no tool's live limit output has been verified", flat)
        self.assertNotIn("not automatic yet", flat)
        self.assertNotIn("never detects a quota error by itself", flat)
        self.assertIn("last 5 non-empty lines", flat)
        for stale in ("not wired yet", "manual cooldown commands are not"):
            self.assertNotIn(stale, flat)
        for word in FORBIDDEN_VENDOR_WORDS:
            self.assertIsNone(re.search(rf"\b{re.escape(word)}\b", flat), word)

    def test_demo_line_is_preserved_verbatim(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("\nPYTHONPATH=src python3 -B examples/cross-harness-demo/demo.py\n", readme)


if __name__ == "__main__":
    unittest.main()
