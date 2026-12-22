"""Headless waited runs: reactive quota failover, MCP failover forwarding, status benched tools.

Hermetic: the synthetic tools (tool-a, tool-a-alt, tool-b, tool-c) are custom harnesses that run the
current Python interpreter on a small driver script. The driver reads a behaviour file and then
writes real bytes to real OS pipes, commits real files and exits with a real exit code. The
subprocess backend, the pipes, the reader threads, SQLite, git worktrees, launch claims and the
cooldown store are all real. No agent binary, no herdr, no network, no skip.

Low-level capture mechanics (tail bound, forwarding, interrupt handling) are owned by
tests/test_v161_subprocess_output_capture.py; this file covers the caller side in ocx.cli and
ocx.mcp_server only.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import signal
import stat
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
from typing import Any
import unittest
from unittest import mock

from ocx import backends, cli
from ocx.active_override import ActiveOverride
from ocx.backends import BackendError, SubprocessBackend
from ocx.budgets import BudgetExceededError
from ocx.contracts import build_contract
from ocx.failover_cooldown import derive_failover_chain, load_active_cooldowns
from ocx.governance import confirm_launch_claim
from ocx.loop_engine import _QUOTA_RE
from ocx.state_machine import TaskStateMachine
from datetime import datetime, timezone
from tests import test_v161_cooldown_cli_and_prelaunch_skip as base

ROOT = Path(__file__).resolve().parent.parent
GIT = base.GIT
FORBIDDEN_VENDOR_WORDS = base.FORBIDDEN_VENDOR_WORDS
BASE_SHA = "56e75d7f54d7952a1790a3b9d19685f2ace06f09"
CAPTURE_TIMERS = backends.CAPTURE_TIMERS
REPLACEMENT_CHAR = chr(0xFFFD)
QUOTA = "HTTP 429: rate limit reached for this account"
NOTICE_TEMPLATE = (
    "The previous harness '{orig}' hit a rate or quota limit and exited. "
    "You are '{new}' taking over: resume cleanly from the existing "
    "worktree state and do not redo completed work."
)
# One sentence, stated in both 'pitloop run --help' and the README: when capture is on and when it is off.
CAPTURE_PHRASES = (
    "captures worker stdout and stderr over pipes",
    "does not see a terminal/tty",
    "even when no fallback tool is available",
    "detached --backend subprocess without --wait",
    "does not capture and inherits caller streams directly",
)

# The worker driver. argv: model, prompt. It reads <behav>/<model>.json, takes the next run entry,
# records what it saw (including whether stdout/stderr are terminals), and then behaves as that entry says.
DRIVER = r"""
import os, sys, json, subprocess, signal
model, prompt = sys.argv[1], sys.argv[2]
d = __BEHAV__
cf = os.path.join(d, model + ".count")
n = int(open(cf).read()) if os.path.exists(cf) else 0
open(cf, "w").write(str(n + 1))
open(os.path.join(d, model + ".prompt." + str(n)), "w").write(prompt)
open(os.path.join(d, model + ".cwd." + str(n)), "w").write(os.getcwd())
open(os.path.join(d, model + ".tty." + str(n)), "w").write("%s,%s" % (sys.stdout.isatty(), sys.stderr.isatty()))
runs = json.load(open(os.path.join(d, model + ".json")))["runs"]
run = runs[min(n, len(runs) - 1)]
if run.get("commit"):
    rel, content = run["commit"]
    os.makedirs(os.path.dirname(os.path.join(os.getcwd(), rel)) or ".", exist_ok=True)
    open(rel, "w").write(content)
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "-q", "-m", "work " + model], check=True)
for cmd in run.get("git", []):
    subprocess.run(["git"] + cmd, check=True)
if run.get("transition"):
    # A planner or user state change made through the real state machine while the worker runs.
    from ocx.state_machine import TaskStateMachine
    def _setting(name):
        return os.environ.get("PITLOOP_" + name) or os.environ.get("OCX_" + name)
    spec = run["transition"]
    TaskStateMachine(db_path=_setting("DB_PATH"), state_path=_setting("STATE_PATH")).transition_task(
        _setting("PROJECT"), _setting("TASK_ID"), spec["to"], source=spec["source"], reason="planner change")
if run.get("amend"):
    # A contract amendment made through the real state machine while the worker runs.
    from ocx.state_machine import TaskStateMachine
    def _amend_setting(name):
        return os.environ.get("PITLOOP_" + name) or os.environ.get("OCX_" + name)
    TaskStateMachine(db_path=_amend_setting("DB_PATH"), state_path=_amend_setting("STATE_PATH")).update_task_contract(
        _amend_setting("PROJECT"), _amend_setting("TASK_ID"), allowed_paths=("src/", "docs/"),
        source="test:amend", audit_note="widen the scope")
if run.get("hook"):
    # Real hook events (one, or a list in order), classified and applied by the real hook code against
    # the real database.
    from ocx.hooks import process_hook_stdin
    events = run["hook"] if isinstance(run["hook"], list) else [run["hook"]]
    for event in events:
        process_hook_stdin(json.dumps(event), env=dict(os.environ))
if run.get("background_child"):
    bg = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(__BG_HOLD_SEC__)"])
    open(os.path.join(d, model + ".bgpid." + str(n)), "w").write(str(bg.pid))
if run.get("bulk_kb"):
    line = "x" * 99 + "\n"
    for i in range(run["bulk_kb"] * 10):
        sys.stdout.write(line)
        sys.stderr.write(line)
    sys.stdout.flush()
    sys.stderr.flush()
if run.get("invalid_bytes"):
    sys.stderr.buffer.write(b"\xff\xfe\x80 bad bytes\n")
    sys.stderr.buffer.flush()
sys.stdout.write(run.get("stdout", ""))
sys.stderr.write(run.get("stderr", ""))
sys.stdout.flush()
sys.stderr.flush()
if run.get("sigint"):
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGINT)
    import time
    time.sleep(__SIGINT_HOLD_SEC__)
sys.exit(run.get("exit", 0))
"""

def render_driver(behav: Any) -> str:
    """The worker driver with its behaviour directory and its hold times filled in from the capture timers."""
    longest = max(CAPTURE_TIMERS.values())
    return (
        DRIVER.replace("__BEHAV__", repr(str(behav)))
        .replace("__BG_HOLD_SEC__", repr(longest * 30.0))
        .replace("__SIGINT_HOLD_SEC__", repr(longest * 15.0))
    )


def setUpModule() -> None:
    base.setUpModule()


def _driver_tool(spec: dict[str, Any], driver: str) -> dict[str, Any]:
    tool = dict(spec)
    tool["argv_template"] = ["-B", "-c", driver, "{model}", "{prompt}"]
    return tool


class HeadlessCase(base.CooldownCase):
    defaults = {"failover_executors": ["tool-b", "tool-c"], "failover_cooldown_sec": 900}
    extra_config: dict[str, Any] = {}
    tools: tuple[str, ...] | None = None  # None registers every synthetic tool

    def new_server(self):
        self.behav = self.tmp / "behav"
        self.behav.mkdir(exist_ok=True)
        driver = render_driver(self.behav)
        self.config_payload = {
            "harnesses": {name: _driver_tool(spec, driver) for name, spec in base.HARNESSES.items()
                          if self.tools is None or name in self.tools},
            "defaults": dict(self.defaults),
            **self.extra_config,
        }
        return super().new_server()

    # ---- helpers
    def behave(self, tool: str, *runs: dict[str, Any]) -> None:
        (self.behav / f"{base.MODELS[tool]}.json").write_text(json.dumps({"runs": list(runs)}), encoding="utf-8")

    def count(self, tool: str) -> int:
        path = self.behav / f"{base.MODELS[tool]}.count"
        return int(path.read_text()) if path.exists() else 0

    def prompt_seen(self, tool: str, index: int = 0) -> str:
        return (self.behav / f"{base.MODELS[tool]}.prompt.{index}").read_text(encoding="utf-8")

    def cwd_seen(self, tool: str, index: int = 0) -> str:
        return (self.behav / f"{base.MODELS[tool]}.cwd.{index}").read_text(encoding="utf-8")

    def run_wait(self, task_id: str, *extra: str, as_json: bool = True) -> tuple[int, str, str]:
        argv = ["run", task_id, "--backend", "subprocess", "--wait", *(["--json"] if as_json else []), *extra]
        return self.cli(*argv)

    def claim_rows(self, task_id: str) -> list[tuple]:
        return self.rows(
            "SELECT executor, claim_status, outcome, attempt_id FROM launch_claims "
            "WHERE task_id = ? ORDER BY created_at, rowid", (task_id,),
        )

    def families(self) -> dict[str, Any]:
        return load_active_cooldowns(path=self.cooldown_path)

    def stray_ref_run(self) -> dict[str, Any]:
        return {"git": [["update-ref", "refs/heads/stray-ref", "HEAD"]], "exit": 1, "stderr": QUOTA + "\n"}

    def two_worker_task(self, task_id: str, first: dict[str, Any] | None = None,
                        second: dict[str, Any] | None = None) -> None:
        self.cut(task_id, "tool-a")
        self.behave("tool-a", first or {"commit": ["src/app.py", "VALUE = 1\n"], "stderr": QUOTA + "\n", "exit": 1})
        self.behave("tool-b", second or {"commit": ["src/second.py", "VALUE = 2\n"], "stdout": "done\n"})


    def tty_seen(self, tool: str, index: int = 0) -> str:
        return (self.behav / f"{base.MODELS[tool]}.tty.{index}").read_text(encoding="utf-8")



class ReactiveSwitchTests(HeadlessCase):
    def no_vendor_words(self, text: str, where: str) -> None:
        for word in FORBIDDEN_VENDOR_WORDS:
            self.assertIsNone(re.search(rf"\b{re.escape(word)}\b", text.lower()), (where, word))

    def test_the_reactive_switch_writes_no_vendor_names_in_any_text_it_emits(self) -> None:
        self.two_worker_task("novendor")
        code, out, err = self.run_wait("novendor")
        self.assertEqual(code, 0, err)
        switch_lines = [line for line in err.splitlines() if "executor switch" in line]
        self.assertEqual(len(switch_lines), 1, err)
        audit = [reason for (reason,) in self.rows(
            "SELECT reason FROM task_events WHERE task_id = ? AND source = 'run:failover'", ("novendor",))]
        self.assertEqual(len(audit), 1, audit)
        self.assertIn("reactive post-exit quota switch: tool-a -> tool-b", audit[0])
        failover = json.loads(out)["failover"]
        emitted = "\n".join([*switch_lines, *audit, json.dumps(failover)])
        self.no_vendor_words(emitted, "reactive switch output")
        # The audit-row writer itself, fed a synthetic switch, names only what it is given.
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            task = types.SimpleNamespace(project="repo", task_id="novendor")
            cli._record_reactive_failover_event(conn, task, {
                "from_executor": "tool-a", "to_executor": "tool-b", "family": "fam-a",
                "reason": "quota_exceeded", "source": "automatic", "mode": "config", "expires_at": "2099-01-01",
            })
            reason = conn.execute(
                "SELECT reason FROM task_events WHERE task_id = 'novendor' ORDER BY event_id DESC LIMIT 1",
            ).fetchone()[0]
        self.assertEqual(
            reason, "reactive post-exit quota switch: tool-a -> tool-b "
                    "(family=fam-a reason=quota_exceeded source=automatic mode=config expires_at=2099-01-01)")
        self.no_vendor_words(reason, "audit row")

    def test_quota_tail_on_stderr_switches_to_the_next_tool_in_the_same_worktree(self) -> None:
        self.two_worker_task("sw-err")
        code, out, err = self.run_wait("sw-err")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "ready_to_merge")
        self.assertEqual((data["task"]["executor"], data["task"]["model"]), ("tool-b", "tool-b-model"))
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 1))
        entry = self.families()["fam-a"]
        self.assertEqual(entry.source, "automatic")
        self.assertIn("429", entry.error_excerpt)
        self.assertEqual(data["failover"], {
            "from_executor": "tool-a", "to_executor": "tool-b", "family": "fam-a", "reason": "quota_exceeded",
            "source": "automatic", "mode": "config", "expires_at": entry.expires_at,
        })
        self.assertNotIn("failovers", data)  # one switch: only the single block
        self.assertEqual(self.author("sw-err"), ("tool-b", "tool-b-model"))
        # Same worktree, prior work intact, the replacement's commit on top.
        worktree = self.worktree("sw-err")
        self.assertEqual(Path(self.cwd_seen("tool-a")).resolve(), worktree.resolve())
        self.assertEqual(Path(self.cwd_seen("tool-b")).resolve(), worktree.resolve())
        self.assertTrue((worktree / "src" / "app.py").is_file())
        self.assertTrue((worktree / "src" / "second.py").is_file())
        self.assertEqual(len(base._git(worktree, "log", "--format=%H", "main..HEAD").splitlines()), 2)
        # The switch line and the audit event.
        lines = [line for line in err.splitlines() if "executor switch" in line]
        self.assertEqual(len(lines), 1, err)
        for part in ("tool-a -> tool-b", "reason=quota_exceeded", "source=automatic", "mode=config",
                     "pitloop cooldown clear tool-a"):
            self.assertIn(part, lines[0])
        self.assertEqual(self.events("sw-err").count("run:failover"), 1)

    def test_quota_tail_on_stdout_of_a_failed_run_switches_too(self) -> None:
        self.two_worker_task("sw-out", first={"stdout": "ERROR: too many requests, slow down\n", "exit": 3})
        code, out, err = self.run_wait("sw-out")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["task"]["executor"], "tool-b")
        self.assertEqual(self.families()["fam-a"].source, "automatic")
        self.assertEqual(self.count("tool-b"), 1)

    def test_condition_1_exit_zero_with_a_limit_warning_never_switches(self) -> None:
        self.cut("zero", "tool-a")
        self.behave("tool-a", {"commit": ["src/app.py", "VALUE = 1\n"], "stderr": "HTTP 429 rate limit exceeded\n",
                               "exit": 0})
        code, out, err = self.run_wait("zero")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "ready_to_merge")
        self.assertEqual(data["task"]["executor"], "tool-a")
        self.assertNotIn("failover", data)
        self.assertEqual(self.families(), {})
        self.assertFalse(self.cooldown_path.exists())
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 0))
        self.assertEqual(self.claim_rows("zero"), [("tool-a", "confirmed", "exited", 1)])
        self.assertNotIn("run:failover", self.events("zero"))

    def test_takeover_notice_inline_and_pointer_prompt_and_the_disk_prompt_is_untouched(self) -> None:
        notice = NOTICE_TEMPLATE.format(orig="tool-a", new="tool-b")
        for label, extra_args, shunt in (("inline", ("--inline-prompt",), None), ("pointer", (), 40)):
            with self.subTest(mode=label):
                task_id = f"notice-{label}"
                if shunt is not None:
                    cfg = json.loads(self.config.read_text(encoding="utf-8"))
                    cfg["shunt"] = {"max_inline_prompt_bytes": shunt}
                    self.config.write_text(json.dumps(cfg), encoding="utf-8")
                self.two_worker_task(task_id)
                prompt_file = self.worktree(task_id).parent / f"{task_id}.prompt.md"
                before = prompt_file.read_bytes()
                code, out, err = self.run_wait(task_id, *extra_args)
                self.assertEqual(code, 0, err)
                self.assertTrue(self.prompt_seen("tool-b").startswith(notice + "\n\n"), self.prompt_seen("tool-b"))
                self.assertNotIn("taking over", self.prompt_seen("tool-a"))
                self.assertEqual(prompt_file.read_bytes(), before)
                self.assertNotIn(b"taking over", prompt_file.read_bytes())
                if label == "pointer":
                    self.assertIn(str(prompt_file), self.prompt_seen("tool-b"))
                for tool in ("tool-a", "tool-b"):
                    (self.behav / f"{base.MODELS[tool]}.count").unlink(missing_ok=True)
                self.cooldown_path.unlink(missing_ok=True)

    def test_same_attempt_zero_review_rounds_claims_and_independent_reviewers(self) -> None:
        self.two_worker_task("claims")
        before = self.task_row("claims")
        code, out, err = self.run_wait("claims")
        self.assertEqual(code, 0, err)
        after = self.task_row("claims")
        self.assertEqual((after["review_rounds"], after["attempt_id"]), (0, 1))
        self.assertEqual((after["review_rounds"], after["attempt_id"]), (before["review_rounds"], before["attempt_id"]))
        rows = self.claim_rows("claims")
        self.assertEqual([(r[0], r[1], r[2], r[3]) for r in rows], [
            ("tool-a", "confirmed", "failed", 1), ("tool-b", "confirmed", "exited", 1),
        ])
        self.assertEqual((after["executor"], after["model"]), ("tool-b", "tool-b-model"))
        self.assert_opposite_reviewers("claims", "tool-b")

    def test_an_active_executor_override_opens_cleanly_and_the_file_is_unchanged(self) -> None:
        self.two_worker_task("override")
        # The override model is what tool-a really runs with, so its behaviour file carries the same run.
        (self.behav / "tool-a-override-model.json").write_text(json.dumps({"runs": [
            {"commit": ["src/app.py", "VALUE = 1\n"], "stderr": QUOTA + "\n", "exit": 1}]}), encoding="utf-8")
        self.set_override(ActiveOverride(
            executor="tool-a", executor_model="tool-a-override-model", updated_at=datetime.now(timezone.utc).isoformat(),
        ))
        raw = self.override_path.read_bytes()
        code, out, err = self.run_wait("override")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["task"]["executor"], data["task"]["model"]), ("tool-b", "tool-b-model"))
        self.assertNotIn("override-model", out)
        self.assertNotIn("active_override", data)
        self.assertNotIn("override-model", self.prompt_seen("tool-b"))
        self.assertEqual(self.override_path.read_bytes(), raw)
        self.assertEqual(self.author("override"), ("tool-b", "tool-b-model"))



class ParkTests(HeadlessCase):
    def assert_parked(self, task_id: str, code: int, out: str, err: str) -> dict[str, Any]:
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "needs_you")
        self.assertIn("parked_reason", data)
        self.assertIn("pitloop cooldown clear", err)
        self.assertIn("earliest cooldown ends at", err)
        row = self.task_row(task_id)
        self.assertEqual((row["state"], row["attempt_id"], row["review_rounds"]), ("needs_you", 1, 0))
        return data

    def test_two_consecutive_quota_failures_park_cleanly_in_needs_you(self) -> None:
        self.defaults = {"failover_executors": ["tool-b"], "failover_cooldown_sec": 900}
        self.server = self.new_server()
        self.cut("park2", "tool-a")
        self.behave("tool-a", {"stderr": QUOTA + "\n", "exit": 1})
        self.behave("tool-b", {"stderr": "usage limit reached\n", "exit": 1})
        code, out, err = self.run_wait("park2")
        data = self.assert_parked("park2", code, out, err)
        self.assertEqual(set(self.families()), {"fam-a", "fam-b"})
        self.assertTrue(all(e.source == "automatic" for e in self.families().values()))
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 1))
        self.assertIn("earliest cooldown ends at", data["parked_reason"])
        self.assertEqual(data["failover"]["to_executor"], "tool-b")
        self.assertNotIn("failovers", data)  # one switch happened
        self.assertEqual(len(self.claim_rows("park2")), 2)

    def test_single_tool_exhaustion_parks_cleanly(self) -> None:
        self.defaults = {"failover_executors": ["tool-a"], "failover_cooldown_sec": 900}
        self.server = self.new_server()
        self.cut("park1", "tool-a")
        self.behave("tool-a", {"stderr": QUOTA + "\n", "exit": 1})
        code, out, err = self.run_wait("park1")
        data = self.assert_parked("park1", code, out, err)
        self.assertNotIn("failover", data)
        self.assertEqual(self.count("tool-a"), 1)
        self.assertEqual(set(self.families()), {"fam-a"})

    def test_text_mode_parks_with_the_summary_and_exit_one(self) -> None:
        self.defaults = {"failover_executors": ["tool-a"], "failover_cooldown_sec": 900}
        self.server = self.new_server()
        self.cut("park-text", "tool-a")
        self.behave("tool-a", {"stderr": QUOTA + "\n", "exit": 1})
        code, out, err = self.run_wait("park-text", as_json=False)
        self.assertEqual(code, 1, err)
        self.assertIn("state=needs_you", out)
        self.assertIn("pitloop cooldown clear tool-a", err)



class RelaunchGuardTests(HeadlessCase):
    def test_condition_5_budget_refusal_between_workers_parks_and_launches_no_second_worker(self) -> None:
        self.two_worker_task("budget")
        real = cli.enforce_task_budget
        calls: list[int] = []

        def refuse_second(machine, project, task_id, *, spec):
            calls.append(1)
            if len(calls) >= 2:
                raise BudgetExceededError("task token budget exhausted", status=mock.Mock())
            return real(machine, project, task_id, spec=spec)

        with mock.patch.object(cli, "enforce_task_budget", side_effect=refuse_second):
            code, out, err = self.run_wait("budget")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "needs_you")
        self.assertIn("token budget exhausted", data["parked_reason"])
        self.assertIn("no replacement launched", data["parked_reason"])
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 0))
        self.assertEqual(len(self.claim_rows("budget")), 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.task_row("budget")["review_rounds"], 0)

    def test_condition_5_goal_stop_between_workers_parks_and_launches_no_second_worker(self) -> None:
        self.two_worker_task("goalstop")
        real = cli.goal_stop_problem
        calls: list[int] = []

        def stop_after_first(connection, project, task_id):
            calls.append(1)
            if len(calls) >= 2:
                return ("goal_stopped", "the linked goal was stopped")
            return real(connection, project, task_id)

        with mock.patch.object(cli, "goal_stop_problem", side_effect=stop_after_first):
            code, out, err = self.run_wait("goalstop")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "needs_you")
        self.assertIn("goal_stopped", data["parked_reason"])
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 0))
        self.assertEqual(len(self.claim_rows("goalstop")), 1)

    def test_a_refusal_at_the_claim_boundary_parks_and_launches_no_second_worker(self) -> None:
        self.two_worker_task("claimstop")
        real = cli._authorize_direct_worker
        calls: list[int] = []

        def refuse_second(machine, task, cfg, plan, *, actor, live_worker_check=True, issued_task_state=None):
            calls.append(1)
            if len(calls) >= 2:
                raise cli.GovernanceError("goal_stopped", "the goal was stopped before the replacement")
            return real(machine, task, cfg, plan, actor=actor, live_worker_check=live_worker_check,
                        issued_task_state=issued_task_state)

        with mock.patch.object(cli, "_authorize_direct_worker", side_effect=refuse_second):
            code, out, err = self.run_wait("claimstop")
        self.assertEqual(code, 1, err)
        self.assertEqual(json.loads(out)["task"]["state"], "needs_you")
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 0))


class OutputTests(HeadlessCase):
    def test_text_mode_keeps_exact_output_parity(self) -> None:
        self.cut("parity", "tool-a")
        self.behave("tool-a", {"commit": ["src/app.py", "VALUE = 1\n"], "stdout": "child says hello\n",
                               "stderr": "child warns once\n", "exit": 0})
        code, out, err = self.run_wait("parity", as_json=False)
        self.assertEqual(code, 0, err)
        self.assertIn("child says hello\n", out)
        self.assertNotIn("child says hello", err)
        self.assertIn("child warns once\n", err)
        self.assertNotIn("child warns once", out)
        self.assertRegex(out, r"Running demo-repo/parity via subprocess \(pid \d+\) .* executor=tool-a .* state=ready_to_merge")

    def test_condition_3_json_stdout_stays_pure_and_stderr_gets_both_child_streams(self) -> None:
        self.cut("jsonrun", "tool-a")
        self.behave("tool-a", {"commit": ["src/app.py", "VALUE = 1\n"], "stdout": "child stdout line\n",
                               "stderr": "child stderr line\n", "exit": 0})
        code, out, err = self.run_wait("jsonrun")
        self.assertEqual(code, 0, err)
        data = json.loads(out)  # one clean JSON object, nothing else on stdout
        self.assertEqual(out.strip().count("\n"), 0)
        self.assertEqual(set(data), {"task", "backend", "pane_id", "container_id", "pid", "exit_code"})
        for leaked in ("stdout", "stderr", "failover", "failovers", "parked_reason"):
            self.assertNotIn(leaked, data)
        self.assertIn("child stdout line", err)
        self.assertIn("child stderr line", err)
        self.assertNotIn("child stdout line", out)

    def test_large_interleaved_output_does_not_deadlock_and_the_final_quota_tail_is_found(self) -> None:
        self.two_worker_task("bulk", first={"bulk_kb": 300, "stderr": QUOTA + "\n", "exit": 1})
        started = time.monotonic()
        code, out, err = self.run_wait("bulk")
        self.assertLess(time.monotonic() - started, 120)
        self.assertEqual(code, 0, err[-500:])
        self.assertEqual(json.loads(out)["task"]["executor"], "tool-b")
        self.assertGreater(len(err), 300 * 1024)  # nothing was dropped while forwarding
        self.assertIn("fam-a", self.families())

    def test_invalid_utf8_is_replaced_never_raised_and_the_switch_still_happens(self) -> None:
        self.two_worker_task("badutf", first={"invalid_bytes": True, "stderr": QUOTA + "\n", "exit": 1})
        code, out, err = self.run_wait("badutf")
        self.assertEqual(code, 0, err)
        self.assertIn(REPLACEMENT_CHAR, err)
        self.assertEqual(json.loads(out)["task"]["executor"], "tool-b")


class InterruptTests(HeadlessCase):
    def assert_exit_is_handled_as_before(self, task_id: str, exit_code: int, run: dict[str, Any]) -> None:
        self.cut(task_id, "tool-a")
        self.behave("tool-a", run)
        self.behave("tool-b", {"commit": ["src/second.py", "VALUE = 2\n"]})
        code, out, err = self.run_wait(task_id)
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["exit_code"], exit_code)
        self.assertEqual(data["task"]["state"], "failed")  # today's handling of a Ctrl-C exit
        self.assertEqual(self.families(), {})
        self.assertFalse(self.cooldown_path.exists())
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 0))
        self.assertEqual(self.claim_rows(task_id), [("tool-a", "confirmed", "exited", 1)])
        self.assertNotIn("failover", data)

    def test_condition_6_exit_130_even_with_a_quota_tail_never_switches(self) -> None:
        self.assert_exit_is_handled_as_before("int130", 130, {"stderr": QUOTA + "\n", "exit": 130})

    def test_condition_6_exit_minus_2_even_with_a_quota_tail_never_switches(self) -> None:
        self.assert_exit_is_handled_as_before("intm2", -2, {"stderr": QUOTA + "\n", "sigint": True})


class NegativeCaseTests(HeadlessCase):
    def assert_plain_failure(self, task_id: str, run: dict[str, Any]) -> None:
        self.cut(task_id, "tool-a")
        self.behave("tool-a", run)
        self.behave("tool-b", {"commit": ["src/second.py", "VALUE = 2\n"]})
        code, out, err = self.run_wait(task_id)
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "failed")
        self.assertIn("worker exited with code 1", data["task"]["reason"])
        self.assertNotIn("failover", data)
        self.assertEqual(self.families(), {})
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 0))
        self.assertEqual(len(self.claim_rows(task_id)), 1)

    def test_an_ordinary_crash_without_a_quota_phrase_fails_without_a_switch(self) -> None:
        self.assert_plain_failure("crash", {"stderr": "Traceback: KeyError 'x'\n", "exit": 1})

    def test_an_early_warning_followed_by_six_ordinary_lines_does_not_switch(self) -> None:
        lines = "HTTP 429 rate limit warning\n" + "".join(f"ordinary line {i}\n" for i in range(6))
        self.assert_plain_failure("early", {"stderr": lines, "exit": 1})

    def test_a_detached_subprocess_launch_captures_nothing_and_never_switches(self) -> None:
        self.cut("detached", "tool-a")
        self.behave("tool-a", {"stderr": QUOTA + "\n", "exit": 1})
        code, out, err = self.cli("run", "detached", "--backend", "subprocess", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertIsNone(data["exit_code"])
        self.assertEqual(data["task"]["state"], "running")
        deadline = time.monotonic() + 20
        while self.count("tool-a") == 0 and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.5)
        self.assertEqual(self.families(), {})
        self.assertEqual(self.count("tool-b"), 0)

    def test_a_ref_snapshot_violation_on_the_first_worker_fails_without_a_switch(self) -> None:
        self.two_worker_task("refs", first=self.stray_ref_run())
        code, out, err = self.run_wait("refs")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "failed")
        self.assertEqual(self.families(), {})
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 0))
        self.assertNotIn("run:failover", self.events("refs"))


class CaptureOnOffTests(HeadlessCase):
    """Capture is on for every waited subprocess run, even with no fallback tool; off for detached runs."""

    tools = ("tool-a",)  # a single registered tool: there is no fallback candidate at all
    defaults = {"failover_cooldown_sec": 900}

    def spy_worker_popen(self) -> list[dict[str, Any]]:
        """Record the keyword arguments of the worker's Popen call (every other process passes through)."""
        calls: list[dict[str, Any]] = []
        real_popen = subprocess.Popen

        def popen(argv, *args, **kwargs):
            if str(self.behav) in " ".join(str(part) for part in argv):
                calls.append(dict(kwargs))
            return real_popen(argv, *args, **kwargs)

        class SpiedBackend(SubprocessBackend):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, popen=popen, **kwargs)

        patcher = mock.patch.object(cli, "SubprocessBackend", SpiedBackend)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def spy_launch_kwargs(self) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []
        real_launch = SubprocessBackend.launch

        def launch(self_backend, plan, *, task_id, wait=False, on_launch=None, capture_output=False,
                   forward_stdout=None, forward_stderr=None, max_capture_bytes=65536):
            # The signature is spelled out: the caller inspects it to decide which options it may pass.
            calls.append({"wait": wait, "capture_output": capture_output, "forward_stdout": forward_stdout})
            return real_launch(
                self_backend, plan, task_id=task_id, wait=wait, on_launch=on_launch, capture_output=capture_output,
                forward_stdout=forward_stdout, forward_stderr=forward_stderr, max_capture_bytes=max_capture_bytes,
            )

        patcher = mock.patch.object(SubprocessBackend, "launch", launch)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_a_waited_run_with_no_fallback_sees_pipes_detects_quota_and_parks(self) -> None:
        launches = self.spy_launch_kwargs()
        popens = self.spy_worker_popen()
        self.cut("single", "tool-a")
        self.behave("tool-a", {"commit": ["src/app.py", "VALUE = 1\n"], "stderr": QUOTA + "\n", "exit": 1})
        code, out, err = self.run_wait("single")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "needs_you")
        self.assertIn("parked_reason", data)
        self.assertNotIn("failover", data)  # nothing to switch to
        # The worker really ran on pipes, not a terminal.
        self.assertEqual(self.tty_seen("tool-a"), "False,False")
        self.assertEqual(len(popens), 1)
        self.assertEqual(popens[0]["stdout"], subprocess.PIPE)
        self.assertEqual(popens[0]["stderr"], subprocess.PIPE)
        self.assertTrue(launches[0]["capture_output"])
        self.assertIs(launches[0].get("wait"), True)
        # Quota was detected, the automatic cooldown recorded and the task parked cleanly.
        entry = self.families()["fam-a"]
        self.assertEqual(entry.source, "automatic")
        self.assertIn("429", entry.error_excerpt)
        self.assertEqual(self.task_row("single")["state"], "needs_you")
        self.assertEqual(self.count("tool-a"), 1)
        self.assertIn("pitloop cooldown clear tool-a", err)

    def test_a_detached_subprocess_run_is_a_plain_popen_without_capture_and_never_switches(self) -> None:
        launches = self.spy_launch_kwargs()
        popens = self.spy_worker_popen()
        self.cut("detached-plain", "tool-a")
        self.behave("tool-a", {"stderr": QUOTA + "\n", "exit": 1})
        code, out, err = self.cli("run", "detached-plain", "--backend", "subprocess", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertIsNone(data["exit_code"])
        self.assertEqual(data["task"]["state"], "running")
        self.assertIs(launches[0]["wait"], False)
        self.assertFalse(launches[0]["capture_output"])
        self.assertIsNone(launches[0]["forward_stdout"])
        self.assertEqual(len(popens), 1)
        self.assertNotIn("stdout", popens[0])  # inherits the caller's streams directly
        self.assertNotIn("stderr", popens[0])
        poll = CAPTURE_TIMERS["poll_interval_sec"]
        deadline = time.monotonic() + max(CAPTURE_TIMERS.values()) * 10
        while self.count("tool-a") == 0 and time.monotonic() < deadline:
            time.sleep(poll)
        time.sleep(max(CAPTURE_TIMERS.values()))
        self.assertEqual(self.families(), {})  # no quota detection, so no cooldown and no switch
        self.assertEqual(self.task_row("detached-plain")["state"], "running")

    def test_only_a_waited_subprocess_run_requests_capture(self) -> None:
        seen: list[tuple[str, bool, bool]] = []

        def recorder(name: str, pane: str | None = None) -> type:
            parent = base._fake_backend(name, pane=pane)

            class Recorder(parent):
                def launch(self, plan, *, task_id, wait=True, on_launch=None, capture_output=False,
                           forward_stdout=None, forward_stderr=None):
                    seen.append((name, bool(wait), bool(capture_output)))
                    return super().launch(plan, task_id=task_id, wait=wait, on_launch=on_launch)

            return Recorder

        cases = (
            ("inplace", ()), ("herdr", ()), ("tmux", ()), ("container", ()),
            ("subprocess", ()), ("subprocess", ("--wait",)),
        )
        for index, (backend, extra) in enumerate(cases):
            task_id = f"gate-{index}"
            self.cut(task_id, "tool-a")
            with mock.patch.object(cli, "InPlaceBackend", recorder("inplace")), \
                    mock.patch.object(cli, "SubprocessBackend", recorder("subprocess")), \
                    mock.patch.object(cli, "HerdrBackend", recorder("herdr", "p-1")), \
                    mock.patch.object(cli, "TmuxBackend", recorder("tmux", "%1")), \
                    mock.patch.object(cli, "ContainerBackend", recorder("container")), \
                    mock.patch.object(cli, "resolve_pool_session", return_value=""), \
                    mock.patch.object(cli, "resolve_pool_tab", return_value=""):
                code, out, err = self.cli("run", task_id, "--backend", backend, *extra, "--json")
            self.assertEqual(code, 0, (backend, extra, err))
        self.assertEqual([entry[0] for entry in seen], ["inplace", "herdr", "tmux", "container", "subprocess", "subprocess"])
        self.assertEqual([entry[1] for entry in seen][4:], [False, True])  # detached, then waited
        # Capture is requested for exactly one combination: waited headless subprocess.
        self.assertEqual([entry[2] for entry in seen], [False, False, False, False, False, True])


class ScreenOutputTests(HeadlessCase):
    """The worker's final line reaches the caller's stream: text and --json, on a switch and on a park."""

    def final_a(self) -> str:
        return QUOTA + " [final-line-a]"

    def switch_case(self, task_id: str, as_json: bool) -> tuple[int, str, str]:
        self.cut(task_id, "tool-a")
        self.behave("tool-a", {"stdout": "first stdout [out-line-a]\n", "stderr": self.final_a() + "\n", "exit": 1})
        self.behave("tool-b", {"commit": ["src/second.py", "VALUE = 2\n"], "stdout": "replacement done [out-line-b]\n",
                               "stderr": "replacement note [err-line-b]\n"})
        return self.run_wait(task_id, as_json=as_json)

    def park_case(self, task_id: str, as_json: bool) -> tuple[int, str, str]:
        self.defaults = {"failover_executors": ["tool-b"], "failover_cooldown_sec": 900}
        self.server = self.new_server()
        self.cut(task_id, "tool-a")
        self.behave("tool-a", {"stdout": "first stdout [out-line-a]\n", "stderr": self.final_a() + "\n", "exit": 1})
        self.behave("tool-b", {"stdout": "second stdout [out-line-b]\n",
                               "stderr": "usage limit reached [final-line-b]\n", "exit": 1})
        return self.run_wait(task_id, as_json=as_json)

    def assert_text_streams(self, out: str, err: str) -> None:
        self.assertIn("[out-line-b]\n", out)  # the worker's stdout stays on the caller's stdout
        self.assertNotIn("[out-line-b]", err)
        self.assertIn("[final-line-a]\n", err)

    def assert_json_streams(self, out: str, err: str) -> dict[str, Any]:
        data = json.loads(out)  # stdout is exactly one JSON object
        self.assertEqual(out.strip().count("\n"), 0)
        for marker in ("[out-line-a]", "[out-line-b]"):
            self.assertNotIn(marker, out)
            self.assertIn(marker, err)  # the worker's stdout was forwarded to stderr instead
        self.assertIn("[final-line-a]\n", err)
        return data

    def test_text_mode_switch_shows_both_workers_final_lines(self) -> None:
        code, out, err = self.switch_case("text-switch", as_json=False)
        self.assertEqual(code, 0, err)
        self.assert_text_streams(out, err)
        self.assertIn("[err-line-b]\n", err)
        self.assertLess(err.index("[final-line-a]"), err.index("executor switch"))
        self.assertLess(err.index("executor switch"), err.index("[err-line-b]"))
        self.assertIn("state=ready_to_merge", out)

    def test_json_mode_switch_shows_both_workers_final_lines_on_stderr(self) -> None:
        code, out, err = self.switch_case("json-switch", as_json=True)
        self.assertEqual(code, 0, err)
        data = self.assert_json_streams(out, err)
        self.assertIn("[err-line-b]\n", err)
        self.assertEqual(data["failover"]["to_executor"], "tool-b")
        self.assertLess(err.index("[final-line-a]"), err.index("executor switch"))

    def test_text_mode_park_shows_the_last_workers_final_lines(self) -> None:
        code, out, err = self.park_case("text-park", as_json=False)
        self.assertEqual(code, 1, err)
        self.assertIn("[out-line-b]\n", out)
        self.assertNotIn("[out-line-b]", err)
        self.assertIn("[final-line-b]\n", err)
        self.assertIn("state=needs_you", out)
        self.assertLess(err.index("[final-line-b]"), err.index("earliest cooldown ends at"))

    def test_json_mode_park_shows_the_last_workers_final_lines_on_stderr(self) -> None:
        code, out, err = self.park_case("json-park", as_json=True)
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(out.strip().count("\n"), 0)
        self.assertEqual(data["task"]["state"], "needs_you")
        self.assertNotIn("[out-line-b]", out)
        self.assertIn("[out-line-b]\n", err)
        self.assertIn("[final-line-b]\n", err)
        self.assertLess(err.index("[final-line-b]"), err.index("earliest cooldown ends at"))


class RealChildProcessTests(HeadlessCase):
    """Drive the real command line as a child process, over real pipes, with executable stubs on PATH."""

    def new_server(self):
        bin_dir = self.tmp / "stub-bin"
        bin_dir.mkdir(exist_ok=True)
        self.bin_dir = bin_dir
        driver_file = bin_dir / "driver.py"
        driver_file.write_text(
            render_driver(self.tmp / "behav"),
            encoding="utf-8",
        )
        for name in base.HARNESSES:
            stub = bin_dir / f"stub-{name}"
            stub.write_text(f"#!/bin/sh\nexec '{sys.executable}' -B '{driver_file}' \"$@\"\n", encoding="utf-8")
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        server = super().new_server()
        payload = json.loads(self.config.read_text(encoding="utf-8"))
        for name, tool in payload["harnesses"].items():
            tool["executable"] = f"stub-{name}"
            tool["argv_template"] = ["{model}", "{prompt}"]
        self.config.write_text(json.dumps(payload), encoding="utf-8")
        return server

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"PATH": os.pathsep.join([str(self.bin_dir), os.environ["PATH"]])})
        patcher.start()
        self.addCleanup(patcher.stop)

    def child(self, *argv: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, "-B", "-m", "pitloop", *self.base, *argv],
            capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, cwd=str(self.tmp), timeout=180,
            check=False,
        )

    def test_a_real_child_run_switches_tools_over_real_pipes_and_persists_the_replacement(self) -> None:
        self.two_worker_task("e2e")
        done = self.child("run", "e2e", "--backend", "subprocess", "--wait", "--json")
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        data = json.loads(done.stdout)  # stdout is one pure JSON object
        self.assertEqual(done.stdout.strip().count("\n"), 0)
        self.assertEqual(data["exit_code"], 0)
        self.assertEqual(data["failover"]["from_executor"], "tool-a")
        self.assertEqual(data["failover"]["to_executor"], "tool-b")
        self.assertEqual(data["failover"]["reason"], "quota_exceeded")
        self.assertEqual(data["failover"]["source"], "automatic")
        self.assertEqual((data["task"]["executor"], data["task"]["model"]), ("tool-b", "tool-b-model"))
        self.assertIn("executor switch tool-a -> tool-b", done.stderr)
        self.assertIn("429", done.stderr)  # the first worker's final line reached the caller
        # Both workers ran in the same worktree and saw pipes, never a terminal.
        worktree = self.worktree("e2e")
        for tool in ("tool-a", "tool-b"):
            self.assertEqual(Path(self.cwd_seen(tool)).resolve(), worktree.resolve())
            self.assertEqual(self.tty_seen(tool), "False,False")
        self.assertTrue((worktree / "src" / "second.py").is_file())
        # The persisted task row carries the replacement.
        row = self.task_row("e2e")
        self.assertEqual((row["executor"], row["model"], row["state"]), ("tool-b", "tool-b-model", "ready_to_merge"))
        self.assertEqual(self.families()["fam-a"].source, "automatic")


class ChainHelperTests(HeadlessCase):
    def inspection(self):
        return cli._inspect_override_for(str(self.repo), cfg=self.cfg)

    def args(self) -> Any:
        return cli.argparse.Namespace(ignore_override=False, config_path=self.config)

    def test_config_chain_is_the_configured_order_minus_the_current_family(self) -> None:
        mode, chain = cli._resolve_failover_chain(
            "tool-a", self.cfg, self.inspection(), self.args(), registry=self.registry,
        )
        self.assertEqual(mode, "config")
        self.assertEqual(chain, tuple(derive_failover_chain(
            "tool-a", configured_chain=self.cfg.default_failover_executors, registry=self.registry)))
        self.assertEqual(chain, ("tool-b", "tool-c"))

    def test_derived_chain_places_the_resolved_reviewer_last(self) -> None:
        self.defaults = {"failover_cooldown_sec": 900}
        self.server = self.new_server()
        cfg = cli.load_config(self.config)
        registry = cli.build_registry(cfg.harnesses)
        inspection = cli._inspect_override_for(str(self.repo), cfg=cfg)
        mode, chain = cli._resolve_failover_chain("tool-a", cfg, inspection, self.args(), registry=registry)
        reviewer = cli._loop_reviewer_harness("tool-a", cfg, inspection, self.args())
        self.assertEqual(mode, "derived")
        self.assertEqual(chain, tuple(derive_failover_chain("tool-a", reviewer_harness=reviewer, registry=registry)))
        if reviewer in chain:
            self.assertEqual(chain[-1], reviewer)

    def test_the_pinned_mode_matches_what_the_loop_callbacks_use(self) -> None:
        for pinned in ("config", "derived"):
            mode, _ = cli._resolve_failover_chain(
                "tool-a", self.cfg, self.inspection(), self.args(), registry=self.registry, mode=pinned,
            )
            self.assertEqual(mode, pinned)

    def test_the_loop_callbacks_resolve_their_chain_through_the_one_rule_with_the_pinned_mode(self) -> None:
        envelope = types.SimpleNamespace(
            repo_root=str(self.repo), project="repo", wave_branch="wave/loop", base_sha="0" * 40,
            hook_set_hash="hooks-v1", isolation="auto", goal_id="g1", wall_clock_sec=600.0,
            worker_watchdog_sec=0.0, failover_executors=(),
        )
        arguments = cli.argparse.Namespace(config_path=self.config, db=self.db, state_out=self.state)
        for pinned in ("config", "derived"):
            with self.subTest(pinned=pinned), TaskStateMachine(self.db, self.state) as machine:
                callbacks = cli._build_loop_callbacks(machine, envelope, arguments, failover_mode=pinned)
                self.assertEqual(callbacks["failover_mode"], pinned)
                with mock.patch.object(cli, "_resolve_failover_chain", wraps=cli._resolve_failover_chain) as rule:
                    chain = callbacks["failover_chain_fn"]("tool-a")
                self.assertEqual(rule.call_count, 1)
                self.assertEqual(rule.call_args.args[0], "tool-a")
                self.assertEqual(rule.call_args.kwargs["mode"], pinned)
                expected_mode, expected_chain = cli._resolve_failover_chain(
                    "tool-a", self.cfg, self.inspection(), self.args(), registry=self.registry, mode=pinned,
                )
                self.assertEqual(expected_mode, pinned)
                self.assertEqual(tuple(chain), expected_chain)

    def test_replacement_excludes_tried_and_cooling_families(self) -> None:
        cooling = {"fam-a": mock.Mock()}
        chosen, mode = cli._select_run_failover_replacement(
            "tool-a", cooling, self.cfg, self.inspection(), self.args(), registry=self.registry,
        )
        self.assertEqual((chosen, mode), ("tool-b", "config"))
        chosen, _ = cli._select_run_failover_replacement(
            "tool-a", cooling, self.cfg, self.inspection(), self.args(), registry=self.registry,
            tried_executors=("tool-b",),
        )
        self.assertEqual(chosen, "tool-c")
        chosen, _ = cli._select_run_failover_replacement(
            "tool-a", {"fam-a": mock.Mock(), "fam-b": mock.Mock(), "fam-c": mock.Mock()}, self.cfg,
            self.inspection(), self.args(), registry=self.registry,
        )
        self.assertIsNone(chosen)

    def spied_run(self, task_id: str) -> tuple[Any, Any, Any, dict[str, Any]]:
        """Run the task headless; return the replacement helper, chain rule and picker spies plus the JSON."""
        with mock.patch.object(cli, "_select_run_failover_replacement",
                               wraps=cli._select_run_failover_replacement) as helper, \
                mock.patch.object(cli, "_resolve_failover_chain", wraps=cli._resolve_failover_chain) as rule, \
                mock.patch.object(cli, "select_healthy_failover", wraps=cli.select_healthy_failover) as picker:
            code, out, err = self.run_wait(task_id)
        self.assertEqual(code, 0, err)
        return helper, rule, picker, json.loads(out)

    def test_the_pre_launch_skip_goes_through_the_one_helper(self) -> None:
        self.mark("tool-a")
        self.cut("share-pre", "tool-a")
        self.behave("tool-b", {"commit": ["src/second.py", "VALUE = 2\n"], "stdout": "done\n"})
        helper, rule, picker, data = self.spied_run("share-pre")
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (0, 1))
        self.assertEqual(data["failover"]["source"], "manual")
        self.assertEqual(data["failover"]["to_executor"], "tool-b")
        # Every chain build and every healthy pick happened inside the one helper: one call each.
        self.assertEqual((helper.call_count, rule.call_count, picker.call_count), (1, 1, 1))
        self.assertEqual(helper.call_args.args[0], "tool-a")

    def test_the_reactive_switch_goes_through_the_one_helper(self) -> None:
        self.two_worker_task("share-react")
        helper, rule, picker, data = self.spied_run("share-react")
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 1))
        self.assertEqual(data["failover"]["source"], "automatic")
        self.assertEqual(data["failover"]["to_executor"], "tool-b")
        self.assertEqual((helper.call_count, rule.call_count, picker.call_count), (1, 1, 1))
        self.assertEqual(helper.call_args.args[0], "tool-a")



class McpForwardingTests(HeadlessCase):
    FAILOVER = {
        "from_executor": "tool-a", "to_executor": "tool-b", "family": "fam-a", "reason": "cooldown_active",
        "source": "manual", "mode": "config", "expires_at": "2099-01-01T00:00:00+00:00",
    }

    def dispatch(self, task_id: str, stdout: str) -> dict[str, Any]:
        self.server.runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, stdout=stdout, stderr=""))
        payload, is_error = self.call("pitloop_dispatch", {
            "task_id": task_id, "repo": str(self.repo), "goal": "Add a helper module", "allowed_paths": ["src/"],
            "acceptance_cmd": f"{sys.executable} -c \"import sys; sys.exit(0)\"", "tier": 2,
            "executor": "tool-a", "launch": True,
        })
        self.assertFalse(is_error, payload)
        return payload

    def test_a_failover_block_from_run_pool_json_is_forwarded_twice(self) -> None:
        payload = self.dispatch("mcp-fo", json.dumps({"pane_id": "p-7", "backend": "pool", "failover": self.FAILOVER}) + "\n")
        self.assertEqual(payload["launch"]["failover"], self.FAILOVER)
        self.assertEqual(payload["failover"], self.FAILOVER)

    def test_a_dispatch_without_a_failover_omits_the_key_everywhere(self) -> None:
        payload = self.dispatch("mcp-plain", '{"pane_id": "p-7", "backend": "pool"}\n')
        self.assertNotIn("failover", payload)
        self.assertNotIn("failover", payload["launch"])

    def test_a_non_dict_failover_is_ignored(self) -> None:
        payload = self.dispatch("mcp-bad", '{"pane_id": "p-7", "backend": "pool", "failover": "nope"}\n')
        self.assertNotIn("failover", payload)
        self.assertNotIn("failover", payload["launch"])

    def test_real_run_pool_json_replayed_through_the_dispatch_runner_is_forwarded(self) -> None:
        self.mark("tool-a")

        def real_cli_runner(argv, **_kwargs):
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch.object(cli, "ExecutorPoolBackend", base.FakePool), \
                    mock.patch.object(cli, "resolve_pool_session", return_value=""), \
                    mock.patch.object(cli, "resolve_pool_tab", return_value=""), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(list(argv[argv.index("pitloop.cli") + 1:]))
            return subprocess.CompletedProcess(argv, code, stdout=stdout.getvalue(), stderr=stderr.getvalue())

        self.server.runner = real_cli_runner
        payload, is_error = self.call("pitloop_dispatch", {
            "task_id": "mcp-replay", "repo": str(self.repo), "goal": "Add a helper module",
            "allowed_paths": ["src/"], "acceptance_cmd": f"{sys.executable} -c \"import sys; sys.exit(0)\"",
            "tier": 2, "executor": "tool-a", "launch": True,
        })
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["failover"]["to_executor"], "tool-b")
        self.assertEqual(payload["failover"]["source"], "manual")
        self.assertEqual(payload["launch"]["failover"], payload["failover"])
        self.assertEqual(self.author("mcp-replay")[0], "tool-a")  # dispatch stays untouched; the pool child switches


class StatusToolsTests(HeadlessCase):
    def test_status_text_lists_every_benched_tool_next_to_the_family(self) -> None:
        self.mark("tool-a", "--reason", "cap reached")
        code, out, err = self.cli("status")
        self.assertEqual(code, 0, err)
        line = [row for row in out.splitlines() if "family=fam-a" in row]
        self.assertEqual(len(line), 1, out)
        entry = self.families()["fam-a"]
        for part in ("tools=tool-a, tool-a-alt", "executor=tool-a", "source=manual", "reason=cap reached",
                     f"expires_at={entry.expires_at}"):
            self.assertIn(part, line[0])

    def test_status_text_fails_open_on_a_broken_config(self) -> None:
        self.mark("tool-a")
        self.config.write_text("{not json", encoding="utf-8")  # the pinned config path now holds garbage
        code, out, err = self.cli("status")
        self.assertEqual(code, 0, err)
        line = [row for row in out.splitlines() if "family=fam-a" in row]
        self.assertEqual(len(line), 1, out)
        self.assertIn("tools=tool-a ", line[0] + " ")  # falls back to the entry's own executor
        self.assertIn("executor=tool-a", line[0])


class DescendantPipeTests(HeadlessCase):
    """A background descendant that inherits the worker's pipes must never stall the run."""

    def kill_pid_file(self, path: Path) -> None:
        try:
            os.kill(int(path.read_text()), signal.SIGKILL)
        except (FileNotFoundError, ValueError, ProcessLookupError):
            pass

    def kill_driver_descendants(self) -> None:
        for path in self.behav.glob("*.bgpid.*"):
            self.kill_pid_file(path)

    def alive(self, pid_file: Path) -> bool:
        try:
            os.kill(int(pid_file.read_text()), 0)
            return True
        except (FileNotFoundError, ValueError, ProcessLookupError):
            return False

    def test_a_reactive_switch_completes_while_a_descendant_holds_the_pipes(self) -> None:
        self.addCleanup(self.kill_driver_descendants)
        self.two_worker_task("bg-switch", first={"background_child": True, "stderr": QUOTA + "\n", "exit": 1})
        started = time.monotonic()
        code, out, err = self.run_wait("bg-switch")
        self.assertLess(time.monotonic() - started, max(CAPTURE_TIMERS.values()) * 10)
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["executor"], "tool-b")
        self.assertEqual(data["task"]["state"], "ready_to_merge")
        self.assertEqual(self.families()["fam-a"].source, "automatic")
        self.assertTrue(self.alive(self.behav / "tool-a-model.bgpid.0"))


class ConcurrentOwnerTests(HeadlessCase):
    """Another run may legitimately claim the task while this run prepares a replacement."""

    def admit_concurrent_worker(self, task_id: str, executor: str = "tool-c") -> str:
        project = self.task_row(task_id)["project"]
        with cli._open_machine(self.db, self.state) as machine:
            task = machine.get_task(project, task_id)
            claim = cli._authorize_direct_worker(
                machine, task, self.cfg, types.SimpleNamespace(executor=executor), actor="cli:run:concurrent",
            )
            confirm_launch_claim(machine.connection, claim.launch_id, actor="cli:run:concurrent")
        return claim.launch_id

    def assert_owner_untouched(self, task_id: str, launch_id: str) -> None:
        self.assertEqual(self.task_row(task_id)["state"], "running")
        rows = self.rows("SELECT claim_status, outcome FROM launch_claims WHERE launch_id = ?", (launch_id,))
        self.assertEqual(rows, [("confirmed", None)])
        self.assertNotIn("needs_you", [r[0] for r in self.rows(
            "SELECT to_state FROM task_events WHERE task_id = ?", (task_id,))])

    def test_a_concurrent_live_worker_refuses_the_replacement_and_the_task_stays_running(self) -> None:
        self.two_worker_task("owned")
        real = cli.enforce_task_budget
        owner: list[str] = []

        def admit_then_check(machine, project, task_id, *, spec):
            if not owner and self.count("tool-a") == 1:
                owner.append(self.admit_concurrent_worker("owned"))
            return real(machine, project, task_id, spec=spec)

        with mock.patch.object(cli, "enforce_task_budget", side_effect=admit_then_check):
            code, out, err = self.run_wait("owned")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "running")
        self.assertIn("another worker is already live", data["refused_reason"])
        self.assertNotIn("parked_reason", data)
        self.assertNotIn("failover", data)
        self.assertIn("another worker is already live", err)
        self.assertNotIn("executor switch", err)
        self.assertEqual(self.count("tool-b"), 0)
        self.assertNotIn("run:failover", self.events("owned"))
        self.assert_owner_untouched("owned", owner[0])
        self.assertEqual(self.task_row("owned")["review_rounds"], 0)

    def test_a_park_for_no_replacement_never_parks_a_concurrent_live_worker(self) -> None:
        self.defaults = {"failover_executors": ["tool-a"], "failover_cooldown_sec": 900}
        self.server = self.new_server()
        self.cut("owned-exhaust", "tool-a")
        self.behave("tool-a", {"stderr": QUOTA + "\n", "exit": 1})
        real = cli._select_run_failover_replacement
        owner: list[str] = []

        def admit_then_select(*args, **kwargs):
            owner.append(self.admit_concurrent_worker("owned-exhaust"))
            return real(*args, **kwargs)

        with mock.patch.object(cli, "_select_run_failover_replacement", side_effect=admit_then_select):
            code, out, err = self.run_wait("owned-exhaust")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "running")
        self.assertIn("refused_reason", data)
        self.assertNotIn("parked_reason", data)
        self.assertIn("no longer this run's to change", err)
        self.assert_owner_untouched("owned-exhaust", owner[0])

    def test_a_budget_refusal_park_never_parks_a_concurrent_live_worker(self) -> None:
        self.two_worker_task("owned-budget")
        owner: list[str] = []

        def admit_then_refuse(machine, project, task_id, *, spec):
            if self.count("tool-a") == 1:
                owner.append(self.admit_concurrent_worker("owned-budget"))
                raise BudgetExceededError("task token budget exhausted", status=mock.Mock())

        with mock.patch.object(cli, "enforce_task_budget", side_effect=admit_then_refuse):
            code, out, err = self.run_wait("owned-budget")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "running")
        self.assertNotIn("parked_reason", data)
        self.assertIn("budget exhausted", data["refused_reason"])
        self.assertEqual(self.count("tool-b"), 0)
        self.assert_owner_untouched("owned-budget", owner[0])

    def test_a_replacement_launch_failure_never_fails_a_concurrent_live_worker(self) -> None:
        self.two_worker_task("owned-launch")
        real_launch = SubprocessBackend.launch
        calls: list[int] = []
        owner: list[str] = []

        def launch(self_backend, plan, *, task_id, wait=False, on_launch=None, capture_output=False,
                   forward_stdout=None, forward_stderr=None, max_capture_bytes=65536):
            calls.append(1)
            if len(calls) == 1:
                return real_launch(
                    self_backend, plan, task_id=task_id, wait=wait, on_launch=on_launch,
                    capture_output=capture_output, forward_stdout=forward_stdout,
                    forward_stderr=forward_stderr, max_capture_bytes=max_capture_bytes,
                )
            # A second owner slips in while the replacement is starting, then the launch fails.
            with cli._open_machine(self.db, self.state) as machine:
                current = machine.get_task(self.task_row(task_id)["project"], task_id)
                claim = cli._authorize_direct_worker(
                    machine, current, self.cfg, types.SimpleNamespace(executor="tool-c"),
                    actor="cli:run:concurrent", live_worker_check=False,
                )
                confirm_launch_claim(machine.connection, claim.launch_id, actor="cli:run:concurrent")
            owner.append(claim.launch_id)
            raise BackendError("Subprocess launch failed: simulated")

        with mock.patch.object(SubprocessBackend, "launch", launch):
            code, out, err = self.cli("run", "owned-launch", "--backend", "subprocess", "--wait", "--json")
        self.assertNotEqual(code, 0)
        self.assertIn("Subprocess launch failed: simulated", out + err)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.task_row("owned-launch")["state"], "running")
        rows = self.rows("SELECT claim_status, outcome FROM launch_claims WHERE launch_id = ?", (owner[0],))
        self.assertEqual(rows, [("confirmed", None)])

    def test_a_stale_exit_never_fails_a_concurrent_live_worker(self) -> None:
        self.cut("owned-exit", "tool-a")
        self.behave("tool-a", {"stderr": "Traceback: KeyError\n", "exit": 1})
        real = cli._finish_turn_ref_check
        owner: list[str] = []

        def admit_then_check(*args, **kwargs):
            if not owner:
                owner.append(self.admit_concurrent_worker("owned-exit"))
            return real(*args, **kwargs)

        with mock.patch.object(cli, "_finish_turn_ref_check", side_effect=admit_then_check):
            code, out, err = self.run_wait("owned-exit")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "running")
        self.assertIn("refused_reason", data)
        self.assertNotIn("parked_reason", data)
        self.assert_owner_untouched("owned-exit", owner[0])

    def test_goal_stop_refusal_at_the_claim_still_parks_when_nothing_else_owns_the_task(self) -> None:
        # The fence must not turn the ordinary refusal into a no-op.
        self.two_worker_task("not-owned")
        real = cli._authorize_direct_worker
        calls: list[int] = []

        def refuse_second(machine, task, cfg, plan, *, actor, live_worker_check=True, issued_task_state=None):
            calls.append(1)
            if len(calls) >= 2:
                raise cli.GovernanceError("goal_stopped", "the goal was stopped before the replacement")
            return real(machine, task, cfg, plan, actor=actor, live_worker_check=live_worker_check,
                        issued_task_state=issued_task_state)

        with mock.patch.object(cli, "_authorize_direct_worker", side_effect=refuse_second):
            code, out, err = self.run_wait("not-owned")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "needs_you")
        self.assertIn("goal_stopped", data["parked_reason"])
        self.assertNotIn("refused_reason", data)
        self.assertNotIn("run:failover", self.events("not-owned"))  # no phantom switch event
        self.assertNotIn("executor switch", err)


class PostExitDrainTests(HeadlessCase):
    """A delayed consumer on the caller's screen stream never costs the final lines or the switch."""

    BIG = 20000  # larger than one 8192-byte read

    class SlowSink(io.StringIO):
        """A forwarding sink that stalls on its first large write (a delayed consumer)."""

        def __init__(self, delay: float) -> None:
            super().__init__()
            self.delay, self.stalled = delay, False

        def write(self, text: str) -> int:
            if not self.stalled and len(text) >= 1000:
                self.stalled = True
                time.sleep(self.delay)
            return super().write(text)

    def stall(self) -> float:
        # Longer than the post-exit drain, comfortably under the forward flush bound.
        return CAPTURE_TIMERS["post_exit_drain_sec"] * 2.0

    def run_with_delayed_stderr(self, task_id: str) -> tuple[int, str, "PostExitDrainTests.SlowSink"]:
        sink = self.SlowSink(self.stall())
        self.assertGreater(sink.delay, CAPTURE_TIMERS["post_exit_drain_sec"])
        self.assertLess(sink.delay, CAPTURE_TIMERS["forward_flush_timeout_sec"])
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(sink):
            code = cli.main([*self.base, "run", task_id, "--backend", "subprocess", "--wait", "--json"])
        return code, stdout.getvalue(), sink

    def test_must_fire_a_delayed_consumer_still_triggers_the_reactive_switch(self) -> None:
        self.two_worker_task("slow-fire", first={"stderr": "a" * self.BIG + "\n" + QUOTA + "\n", "exit": 1})
        code, out, sink = self.run_with_delayed_stderr("slow-fire")
        self.assertEqual(code, 0, sink.getvalue()[-500:])
        self.assertTrue(sink.stalled)
        self.assertIn("a" * self.BIG + "\n" + QUOTA + "\n", sink.getvalue())  # nothing lost
        data = json.loads(out)
        self.assertEqual(data["task"]["executor"], "tool-b")
        self.assertEqual(self.families()["fam-a"].source, "automatic")
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 1))

    def test_permitted_twin_a_delayed_consumer_on_exit_zero_never_switches(self) -> None:
        self.cut("slow-zero", "tool-a")
        self.behave("tool-a", {"commit": ["src/app.py", "VALUE = 1\n"],
                               "stderr": "a" * self.BIG + "\n" + QUOTA + "\n", "exit": 0})
        code, out, sink = self.run_with_delayed_stderr("slow-zero")
        self.assertEqual(code, 0, sink.getvalue()[-500:])
        self.assertTrue(sink.stalled)
        self.assertIn("a" * self.BIG + "\n" + QUOTA + "\n", sink.getvalue())
        data = json.loads(out)
        self.assertEqual((data["task"]["state"], data["task"]["executor"]), ("ready_to_merge", "tool-a"))
        self.assertNotIn("failover", data)
        self.assertEqual(self.families(), {})
        self.assertEqual(self.count("tool-b"), 0)


class WorkerHookTests(HeadlessCase):
    """A real worker hook may move the task before launch() returns; the run reconciles it, never refuses it."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"PYTHONPATH": str(ROOT / "src")})  # the worker imports the real hooks
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def stop() -> dict[str, Any]:
        return {"hook_event_name": "Stop"}

    @staticmethod
    def session_end(reason: str) -> dict[str, Any]:
        return {"hook_event_name": "SessionEnd", "reason": reason}

    def reset(self, *tools: str) -> None:
        for tool in tools:
            (self.behav / f"{base.MODELS[tool]}.count").unlink(missing_ok=True)
        self.cooldown_path.unlink(missing_ok=True)

    def sources(self, task_id: str) -> list[str]:
        return self.events(task_id)

    def assert_clean_replacement(self, task_id: str, code: int, out: str, err: str) -> dict[str, Any]:
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "ready_to_merge")
        self.assertEqual((data["task"]["executor"], data["task"]["model"]), ("tool-b", "tool-b-model"))
        self.assertEqual(data["exit_code"], 0)
        self.assertNotIn("refused_reason", data)
        self.assertNotIn("parked_reason", data)
        self.assertEqual(data["failover"]["to_executor"], "tool-b")
        self.assertIn("claude_hook", self.sources(task_id))  # the real hook really ran
        self.assertEqual(self.author(task_id), ("tool-b", "tool-b-model"))
        self.assertEqual(self.task_row(task_id)["review_rounds"], 0)
        return data

    def test_a_replacements_real_stop_hook_before_launch_returns_keeps_the_clean_exit(self) -> None:
        self.two_worker_task("hook-stop", second={
            "commit": ["src/second.py", "VALUE = 2\n"], "hook": self.stop(), "stdout": "done\n"})
        code, out, err = self.run_wait("hook-stop")
        self.assert_clean_replacement("hook-stop", code, out, err)

    def test_a_replacements_real_session_end_hook_keeps_the_clean_exit(self) -> None:
        self.two_worker_task("hook-end", second={
            "commit": ["src/second.py", "VALUE = 2\n"], "hook": self.session_end("other"), "stdout": "done\n"})
        code, out, err = self.run_wait("hook-end")
        self.assert_clean_replacement("hook-end", code, out, err)

    def test_a_first_workers_real_stop_hook_keeps_the_clean_exit(self) -> None:
        self.cut("hook-first", "tool-a")
        self.behave("tool-a", {"commit": ["src/app.py", "VALUE = 1\n"], "hook": self.stop()})
        code, out, err = self.run_wait("hook-first")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["task"]["state"], data["task"]["executor"]), ("ready_to_merge", "tool-a"))
        self.assertNotIn("refused_reason", data)
        self.assertIn("claude_hook", self.sources("hook-first"))

    def test_an_error_hook_on_a_quota_exit_still_switches_to_a_third_tool(self) -> None:
        for reason in ("error", "crash"):
            with self.subTest(reason=reason):
                task_id = f"hook-{reason}"
                self.reset("tool-a", "tool-b", "tool-c")
                self.two_worker_task(task_id)
                self.behave("tool-b", {"commit": ["src/second.py", "VALUE = 2\n"], "stderr": QUOTA + "\n", "exit": 1,
                                       "hook": self.session_end(reason)})
                self.behave("tool-c", {"commit": ["src/third.py", "VALUE = 3\n"], "stdout": "third done\n"})
                code, out, err = self.run_wait(task_id)
                self.assertEqual(code, 0, err)
                data = json.loads(out)
                self.assertEqual(data["task"]["state"], "ready_to_merge")
                self.assertEqual((data["task"]["executor"], data["task"]["model"]), ("tool-c", "tool-c-model"))
                self.assertNotIn("refused_reason", data)
                self.assertEqual([f["to_executor"] for f in data["failovers"]], ["tool-b", "tool-c"])
                self.assertEqual({"fam-a", "fam-b"}, set(self.families()))
                self.assertTrue(all(entry.source == "automatic" for entry in self.families().values()))
                self.assertEqual((self.count("tool-a"), self.count("tool-b"), self.count("tool-c")), (1, 1, 1))
                self.assertIn("claude_hook", self.sources(task_id))
                self.assertEqual(self.author(task_id), ("tool-c", "tool-c-model"))

    def test_an_error_hook_on_a_quota_exit_with_no_replacement_left_parks_cleanly(self) -> None:
        self.defaults = {"failover_executors": ["tool-b"], "failover_cooldown_sec": 900}
        self.server = self.new_server()
        self.two_worker_task("hook-park")
        self.behave("tool-b", {"commit": ["src/second.py", "VALUE = 2\n"], "stderr": QUOTA + "\n", "exit": 1,
                               "hook": self.session_end("error")})
        code, out, err = self.run_wait("hook-park")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "needs_you")
        self.assertIn("parked_reason", data)
        self.assertNotIn("refused_reason", data)
        self.assertIn("pitloop cooldown clear", err)
        self.assertEqual({"fam-a", "fam-b"}, set(self.families()))
        self.assertEqual(self.task_row("hook-park")["state"], "needs_you")

    def test_a_planner_or_cli_change_during_the_replacement_is_still_refused(self) -> None:
        for planner_state in ("held", "needs_you", "failed", "ready_to_merge"):
            with self.subTest(state=planner_state):
                task_id = f"planner-{planner_state.replace('_', '-')}"
                self.reset("tool-a", "tool-b", "tool-c")
                self.two_worker_task(task_id, second={
                    "commit": ["src/second.py", "VALUE = 2\n"], "stdout": "done\n",
                    "transition": {"to": planner_state, "source": "cli"}})
                code, out, err = self.run_wait(task_id)
                self.assertEqual(code, 1, err)
                data = json.loads(out)
                self.assertIn("refused_reason", data)
                self.assertNotIn("parked_reason", data)
                self.assertEqual(data["task"]["state"], planner_state)  # the planner's state stays exactly as set
                self.assertEqual(self.task_row(task_id)["state"], planner_state)
                self.assertEqual(self.count("tool-c"), 0)

    def test_a_planner_failure_on_a_quota_exit_is_not_mistaken_for_a_hook(self) -> None:
        self.two_worker_task("planner-quota", second={
            "commit": ["src/second.py", "VALUE = 2\n"], "stderr": QUOTA + "\n", "exit": 1,
            "transition": {"to": "failed", "source": "cli"}})
        self.behave("tool-c", {"commit": ["src/third.py", "VALUE = 3\n"]})
        code, out, err = self.run_wait("planner-quota")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertIn("refused_reason", data)
        self.assertEqual(data["task"]["state"], "failed")
        self.assertEqual(self.count("tool-c"), 0)  # no third worker was started for a planner-owned task

    @staticmethod
    def notification() -> dict[str, Any]:
        return {"hook_event_name": "Notification", "notification_type": "permission_prompt"}

    def run_hooked_replacement(self, task_id: str, hooks: list[dict[str, Any]], **extra: Any) -> tuple[int, dict[str, Any], str]:
        self.reset("tool-a", "tool-b", "tool-c")
        run = {"commit": ["src/second.py", "VALUE = 2\n"], "stdout": "done\n", "hook": hooks, **extra}
        self.two_worker_task(task_id, second=run)
        code, out, err = self.run_wait(task_id)
        return code, json.loads(out), err

    def test_a_notification_then_a_stop_hook_is_adopted(self) -> None:
        self.two_worker_task("note-stop", second={
            "commit": ["src/second.py", "VALUE = 2\n"], "stdout": "done\n", "hook": [self.notification(), self.stop()]})
        code, out, err = self.run_wait("note-stop")
        self.assert_clean_replacement("note-stop", code, out, err)
        hook_rows = [r for r in self.rows(
            "SELECT from_state, to_state FROM task_events WHERE task_id = ? AND source = 'claude_hook' ORDER BY event_id",
            ("note-stop",))]
        self.assertEqual(hook_rows, [("running", "needs_you"), ("needs_you", "ready_to_merge")])  # the real hooks ran

    def test_a_notification_then_an_error_hook_on_a_quota_exit_still_switches(self) -> None:
        self.two_worker_task("note-err")
        self.behave("tool-b", {"commit": ["src/second.py", "VALUE = 2\n"], "stderr": QUOTA + "\n", "exit": 1,
                               "hook": [self.notification(), self.session_end("error")]})
        self.behave("tool-c", {"commit": ["src/third.py", "VALUE = 3\n"], "stdout": "third done\n"})
        code, out, err = self.run_wait("note-err")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["task"]["state"], data["task"]["executor"]), ("ready_to_merge", "tool-c"))
        self.assertNotIn("refused_reason", data)
        self.assertEqual([f["to_executor"] for f in data["failovers"]], ["tool-b", "tool-c"])
        hook_rows = [r for r in self.rows(
            "SELECT from_state, to_state FROM task_events WHERE task_id = ? AND source = 'claude_hook' ORDER BY event_id",
            ("note-err",))]
        self.assertEqual(hook_rows, [("running", "needs_you"), ("needs_you", "failed")])

    def test_a_notification_then_an_error_hook_with_no_replacement_left_parks(self) -> None:
        self.defaults = {"failover_executors": ["tool-b"], "failover_cooldown_sec": 900}
        self.server = self.new_server()
        self.two_worker_task("note-park")
        self.behave("tool-b", {"commit": ["src/second.py", "VALUE = 2\n"], "stderr": QUOTA + "\n", "exit": 1,
                               "hook": [self.notification(), self.session_end("error")]})
        code, out, err = self.run_wait("note-park")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual(data["task"]["state"], "needs_you")
        self.assertIn("parked_reason", data)
        self.assertNotIn("refused_reason", data)

    def assert_refused_and_untouched(self, task_id: str, code: int, out: str, err: str, state: str) -> None:
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertIn("refused_reason", data)
        self.assertNotIn("parked_reason", data)
        self.assertEqual(data["task"]["state"], state)
        self.assertEqual(self.task_row(task_id)["state"], state)
        self.assertEqual(self.count("tool-c"), 0)

    def test_twin_a_a_non_hook_needs_you_change_followed_by_a_stop_hook_is_refused(self) -> None:
        self.two_worker_task("twin-a", second={
            "commit": ["src/second.py", "VALUE = 2\n"], "stdout": "done\n",
            "transition": {"to": "needs_you", "source": "cli"}, "hook": [self.stop()]})
        code, out, err = self.run_wait("twin-a")
        self.assert_refused_and_untouched("twin-a", code, out, err, "needs_you")

    def test_twin_b_a_notification_alone_leaves_needs_you_and_is_refused(self) -> None:
        self.two_worker_task("twin-b", second={
            "commit": ["src/second.py", "VALUE = 2\n"], "stdout": "done\n", "hook": [self.notification()]})
        code, out, err = self.run_wait("twin-b")
        self.assert_refused_and_untouched("twin-b", code, out, err, "needs_you")

    def test_twin_c_a_planner_hold_followed_by_a_worker_hook_stays_held_and_is_refused(self) -> None:
        self.two_worker_task("twin-c", second={
            "commit": ["src/second.py", "VALUE = 2\n"], "stdout": "done\n",
            "transition": {"to": "held", "source": "cli"}, "hook": [self.stop()]})
        code, out, err = self.run_wait("twin-c")
        self.assert_refused_and_untouched("twin-c", code, out, err, "held")

    def test_every_hook_event_type_is_adopted_alone_or_after_a_notification_except_a_notification_alone(self) -> None:
        terminals = {
            "stop": self.stop(), "session end ok": self.session_end("other"),
            "session end error": self.session_end("error"), "session end crash": self.session_end("crash"),
        }
        cases: list[tuple[str, list[dict[str, Any]], bool]] = []
        for label, event in terminals.items():
            cases.append((f"{label} alone", [event], True))
            cases.append((f"notification then {label}", [self.notification(), event], True))
        cases.append(("notification alone", [self.notification()], False))
        for index, (label, hooks, adopted) in enumerate(cases):
            with self.subTest(case=label):
                task_id = f"matrix-{index}"
                code, data, err = self.run_hooked_replacement(task_id, hooks)
                if adopted:
                    self.assertEqual(code, 0, (label, err))
                    self.assertNotIn("refused_reason", data, label)
                    self.assertEqual(data["task"]["executor"], "tool-b", label)
                    self.assertEqual(self.author(task_id), ("tool-b", "tool-b-model"), label)
                else:
                    self.assertEqual(code, 1, (label, err))
                    self.assertIn("refused_reason", data, label)
                    self.assertEqual(self.task_row(task_id)["state"], "needs_you", label)


class ReplacementIdentityTests(HeadlessCase):
    """The replacement belongs to the attempt and contract the first worker ran under; nothing else."""

    def recut(self, task_id: str) -> None:
        project = self.task_row(task_id)["project"]
        with cli._open_machine(self.db, self.state) as machine:
            task = machine.get_task(project, task_id)
            machine.transition_task(project, task_id, "archived", source="test:recut")
            machine.create_task(build_contract(
                task_id=task_id, project=project, repo_root=task.repo_root, goal=task.goal, base_ref=task.base_ref,
                base_sha=task.base_sha, branch=task.branch, worktree=task.worktree,
                acceptance_cmd=task.acceptance_cmd, allowed_paths=task.allowed_paths, tier=task.tier,
                executor="tool-a", model=task.model,
            ))

    def amend(self, task_id: str) -> None:
        project = self.task_row(task_id)["project"]
        with cli._open_machine(self.db, self.state) as machine:
            machine.update_task_contract(
                project, task_id, allowed_paths=("src/", "docs/"), source="test:amend", audit_note="widen the scope",
            )

    def change_once(self, action: Any, target: str) -> Any:
        """Run action(task_id) once, right after the first worker exits and before the replacement is prepared."""
        real = getattr(cli, target)
        done: list[int] = []

        def wrapper(*args, **kwargs):
            if not done:
                done.append(1)
                action()
            return real(*args, **kwargs)

        return mock.patch.object(cli, target, side_effect=wrapper)

    def claim_count(self, task_id: str, attempt: int | None = None) -> int:
        query, params = "SELECT COUNT(*) FROM launch_claims WHERE task_id = ?", [task_id]
        if attempt is not None:
            query, params = query + " AND attempt_id = ?", [task_id, attempt]
        return self.rows(query, tuple(params))[0][0]

    def assert_refused_without_launch(self, task_id: str, code: int, out: str, err: str) -> dict[str, Any]:
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertIn("refused_reason", data)
        self.assertNotIn("parked_reason", data)
        self.assertNotIn("executor switch", err)
        self.assertNotIn("failover", data)
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 0))  # no second worker process
        return data

    def test_a_recut_after_the_first_exit_launches_nothing_for_the_new_attempt(self) -> None:
        self.two_worker_task("recut")
        with self.change_once(lambda: self.recut("recut"), "_select_run_failover_replacement"):
            code, out, err = self.run_wait("recut")
        data = self.assert_refused_without_launch("recut", code, out, err)
        row = self.task_row("recut")
        self.assertEqual((row["attempt_id"], row["state"]), (2, "queued"))  # attempt 2 untouched
        self.assertEqual(self.claim_count("recut", 2), 0)  # no launch claim for the new attempt
        self.assertEqual(self.claim_count("recut", 1), 1)
        self.assertEqual(data["task"]["attempt_id"], 2)
        self.assertEqual(self.events("recut").count("run:failover"), 0)

    def test_an_amended_contract_after_the_first_exit_launches_nothing(self) -> None:
        self.two_worker_task("amend")
        before: dict[str, Any] = {}

        def amend_now() -> None:
            self.amend("amend")
            before.update(self.task_row("amend"))

        with self.change_once(amend_now, "_select_run_failover_replacement"):
            code, out, err = self.run_wait("amend")
        self.assert_refused_without_launch("amend", code, out, err)
        row = self.task_row("amend")
        self.assertEqual(json.loads(row["allowed_paths_json"]), ["src/", "docs/"])  # the amendment stands
        self.assertEqual((row["state"], row["attempt_id"]), (before["state"], before["attempt_id"]))
        self.assertEqual(self.claim_count("amend"), 1)

    def test_a_recut_right_at_the_claim_boundary_starts_no_process(self) -> None:
        self.two_worker_task("recut-claim")
        calls: list[int] = []
        real = cli.authorize_direct_launch

        def recut_at_second_claim(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:  # the replacement's claim; the first worker's was call one
                self.recut("recut-claim")
            return real(*args, **kwargs)

        with mock.patch.object(cli, "authorize_direct_launch", side_effect=recut_at_second_claim):
            code, out, err = self.run_wait("recut-claim")
        self.assert_refused_without_launch("recut-claim", code, out, err)
        row = self.task_row("recut-claim")
        self.assertEqual((row["attempt_id"], row["state"]), (2, "queued"))
        self.assertEqual(self.claim_count("recut-claim", 2), 0)

    def test_an_amendment_right_at_the_claim_boundary_starts_no_process_and_parks_nothing(self) -> None:
        self.two_worker_task("amend-claim")
        calls: list[int] = []
        real = cli.authorize_direct_launch
        seen: dict[str, Any] = {}

        def amend_at_second_claim(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                self.amend("amend-claim")
                seen.update(self.task_row("amend-claim"))
            return real(*args, **kwargs)

        with mock.patch.object(cli, "authorize_direct_launch", side_effect=amend_at_second_claim):
            code, out, err = self.run_wait("amend-claim")
        self.assert_refused_without_launch("amend-claim", code, out, err)
        row = self.task_row("amend-claim")
        self.assertEqual(json.loads(row["allowed_paths_json"]), ["src/", "docs/"])
        self.assertEqual(row["state"], seen["state"])  # not parked, not failed: the amended task is left alone


class ContractFenceTests(HeadlessCase):
    """A contract amended while a waited run is in flight is refused inside the settle write itself."""

    SETTLE_FROM = ("running", "ready_to_merge", "failed")
    PATHS = ("park", "switch", "switch_claim", "clean", "failed", "hook_adopt", "hook_settled", "refs", "worker_amend")

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"PYTHONPATH": str(ROOT / "src")})  # the worker imports the real hooks
        patcher.start()
        self.addCleanup(patcher.stop)

    # ---- the moves
    def amend(self, task_id: str, *, quiet: bool = False) -> None:
        """Widen the scope. Quiet leaves the lifecycle state and the event log alone (the bare contract edit)."""
        project = self.task_row(task_id)["project"]
        if quiet:
            with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute(
                    "UPDATE tasks SET allowed_paths_json = ? WHERE task_id = ?",
                    (json.dumps(["src/", "docs/"]), task_id),
                )
            return
        with cli._open_machine(self.db, self.state) as machine:
            machine.update_task_contract(
                project, task_id, allowed_paths=("src/", "docs/"), source="test:amend", audit_note="widen the scope",
            )

    def snapshot(self, task_id: str) -> dict[str, Any]:
        return {"row": self.task_row(task_id), "events": len(self.events(task_id))}

    def around(self, target: str, action: Any, *, after: bool) -> Any:
        """Run action() once, just before (or just after) the first call of cli.<target>."""
        real = getattr(cli, target)
        done: list[int] = []

        def wrapper(*args, **kwargs):
            if after:
                result = real(*args, **kwargs)
            if not done:
                done.append(1)
                action()
            return result if after else real(*args, **kwargs)

        return mock.patch.object(cli, target, side_effect=wrapper)

    def at_settle(self, action: Any, nth: int = 1) -> Any:
        """Run action() after the settle's pre-read and before its BEGIN IMMEDIATE write (nth settle call)."""
        real = TaskStateMachine.transition_task
        calls: list[int] = []

        def wrapper(machine, *args, **kwargs):
            if tuple(kwargs.get("expected_from_states") or ()) == self.SETTLE_FROM:
                calls.append(1)
                if len(calls) == nth:
                    action()
            return real(machine, *args, **kwargs)

        return mock.patch.object(TaskStateMachine, "transition_task", wrapper)

    def at_second_claim(self, action: Any) -> Any:
        real = cli.authorize_direct_launch
        calls: list[int] = []

        def wrapper(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:  # the replacement's claim; the first worker's was call one
                action()
            return real(*args, **kwargs)

        return mock.patch.object(cli, "authorize_direct_launch", side_effect=wrapper)

    # ---- the six paths: (task id, the patch that makes the move, the first worker's exit code)
    def prepare(self, path: str) -> tuple[str, Any, int]:
        task_id = f"fence-{path.replace('_', '-')}"
        done_run = {"commit": ["src/app.py", "VALUE = 1\n"], "stdout": "done\n"}
        if path == "park":
            self.defaults = {"failover_executors": ["tool-a"], "failover_cooldown_sec": 900}
            self.server = self.new_server()
            self.cut(task_id, "tool-a")
            self.behave("tool-a", {"stderr": QUOTA + "\n", "exit": 1})
            return task_id, lambda act: self.around("_select_run_failover_replacement", act, after=False), 1
        if path in ("switch", "switch_claim"):
            self.two_worker_task(task_id)
            if path == "switch":
                return task_id, lambda act: self.around("_select_run_failover_replacement", act, after=False), 1
            return task_id, self.at_second_claim, 1
        if path == "clean":
            self.cut(task_id, "tool-a")
            self.behave("tool-a", done_run)
            return task_id, lambda act: self.around("_finish_turn_ref_check", act, after=True), 0
        if path == "failed":
            self.cut(task_id, "tool-a")
            self.behave("tool-a", {"stderr": "Traceback: KeyError 'x'\n", "exit": 1})
            return task_id, lambda act: self.around("_finish_turn_ref_check", act, after=True), 1
        if path in ("hook_adopt", "hook_settled"):
            self.cut(task_id, "tool-a")
            self.behave("tool-a", {**done_run, "hook": {"hook_event_name": "Stop"}})
            return task_id, lambda act: self.at_settle(act, nth=1 if path == "hook_adopt" else 2), 0
        if path == "refs":
            self.two_worker_task(task_id, first=self.stray_ref_run())
            return task_id, lambda act: self.around("_finish_turn_ref_check", act, after=True), 1
        self.cut(task_id, "tool-a")  # worker_amend: the worker itself amends the contract, then exits cleanly
        self.behave("tool-a", {**done_run, "amend": True})
        return task_id, lambda act: self.at_settle(act, nth=1), 0

    def amended_run(self, path: str) -> tuple[str, dict[str, Any], int, str, str, int]:
        task_id, make_patch, worker_exit = self.prepare(path)
        snap: dict[str, Any] = {}

        def move() -> None:
            if path != "worker_amend":  # the worker already made its own amendment
                self.amend(task_id, quiet=path.startswith("hook"))  # a hook's own state stays in place
            snap.update(self.snapshot(task_id))

        with make_patch(move):
            code, out, err = self.run_wait(task_id)
        self.assertTrue(snap, "the move never happened")
        return task_id, snap, code, out, err, worker_exit

    def recovery(self, task_id: str, project: str) -> str:
        return f"pitloop event {task_id} needs_you --project {project}"

    def assert_refused(self, path: str) -> tuple[str, str]:
        task_id, snap, code, out, err, worker_exit = self.amended_run(path)
        project = snap["row"]["project"]
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertNotIn("parked_reason", data)
        self.assertIn("refused_reason", data)
        for where, text in (("stderr", err), ("json refused_reason", data["refused_reason"])):
            for needle in (
                f"{project}/{task_id}", "changed while this run was in flight",
                f"worker exited with code {worker_exit}", self.recovery(task_id, project),
            ):
                self.assertIn(needle, text, f"{path}: {where} lacks {needle!r}")
        self.assertEqual(self.task_row(task_id), snap["row"])  # state, reason, contract, attempt, updated_at
        self.assertEqual(len(self.events(task_id)), snap["events"])  # the refused settle recorded nothing
        self.assertEqual(json.loads(self.task_row(task_id)["allowed_paths_json"]), ["src/", "docs/"])
        self.assertEqual(self.count("tool-c"), 0)
        return task_id, project

    def test_park_with_no_replacement_is_refused_and_leaves_the_amended_task_alone(self) -> None:
        self.assert_refused("park")

    def test_a_switch_is_refused_before_the_replacement_is_prepared(self) -> None:
        task_id, _project = self.assert_refused("switch")
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 0))
        self.assertEqual(len(self.claim_rows(task_id)), 1)

    def test_a_switch_is_refused_at_the_claim_boundary_with_the_same_message(self) -> None:
        task_id, _project = self.assert_refused("switch_claim")
        self.assertEqual((self.count("tool-a"), self.count("tool-b")), (1, 0))
        self.assertEqual(self.task_row(task_id)["state"], "running")

    def test_a_clean_exit_is_refused(self) -> None:
        self.assert_refused("clean")

    def test_a_failed_exit_is_refused(self) -> None:
        self.assert_refused("failed")

    def test_adopting_a_worker_hook_state_is_refused(self) -> None:
        task_id, _project = self.assert_refused("hook_adopt")
        self.assertEqual(self.task_row(task_id)["state"], "ready_to_merge")  # the hook's own state, not ours

    def test_a_hook_state_that_would_settle_in_place_is_still_refused(self) -> None:
        task_id, _project = self.assert_refused("hook_settled")
        self.assertEqual(self.task_row(task_id)["state"], "ready_to_merge")

    def test_a_ref_problem_settle_is_refused(self) -> None:
        self.assert_refused("refs")

    def test_an_amendment_made_by_the_worker_itself_is_refused(self) -> None:
        task_id, _project = self.assert_refused("worker_amend")
        self.assertEqual(self.task_row(task_id)["state"], "running")

    def test_the_named_recovery_command_hands_the_task_back_and_keeps_the_amended_contract(self) -> None:
        task_id, project = self.assert_refused("clean")
        self.assertEqual(self.task_row(task_id)["state"], "running")
        code, out, err = self.cli("event", task_id, "needs_you", "--project", project)
        self.assertEqual(code, 0, err)
        row = self.task_row(task_id)
        self.assertEqual(row["state"], "needs_you")
        self.assertEqual(json.loads(row["allowed_paths_json"]), ["src/", "docs/"])

    # ---- the commit boundary: the amendment lands after the pre-read, before the write transaction
    def test_an_amendment_between_the_pre_read_and_the_write_is_refused_on_a_clean_exit(self) -> None:
        task_id = "race-clean"
        self.cut(task_id, "tool-a")
        self.behave("tool-a", {"commit": ["src/app.py", "VALUE = 1\n"], "stdout": "done\n"})
        snap: dict[str, Any] = {}

        def move() -> None:
            self.amend(task_id)
            snap.update(self.snapshot(task_id))

        with self.at_settle(move, nth=2):  # call one adopts the launch, call two settles the clean exit
            code, out, err = self.run_wait(task_id)
        self.assertTrue(snap)
        project = snap["row"]["project"]
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        for text in (err, data["refused_reason"]):
            for needle in (
                f"{project}/{task_id}", "changed while this run was in flight",
                "worker exited with code 0", self.recovery(task_id, project),
            ):
                self.assertIn(needle, text)
        self.assertEqual(self.task_row(task_id), snap["row"])
        self.assertEqual(len(self.events(task_id)), snap["events"])
        self.assertEqual(snap["row"]["state"], "running")

    def test_an_amendment_between_the_pre_read_and_the_write_is_refused_at_adoption(self) -> None:
        task_id = "race-adopt"
        self.cut(task_id, "tool-a")
        self.behave("tool-a", {"commit": ["src/app.py", "VALUE = 1\n"], "stdout": "done\n"})
        snap: dict[str, Any] = {}

        def move() -> None:
            self.amend(task_id)
            snap.update(self.snapshot(task_id))

        with self.at_settle(move, nth=1):
            code, out, err = self.run_wait(task_id)
        project = snap["row"]["project"]
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        for text in (err, data["refused_reason"]):
            for needle in (f"{project}/{task_id}", "changed while this run was in flight", self.recovery(task_id, project)):
                self.assertIn(needle, text)
        self.assertEqual(self.task_row(task_id), snap["row"])
        self.assertEqual(len(self.events(task_id)), snap["events"])

    # ---- the unamended twin of every path settles exactly as before
    def assert_twin(self, path: str) -> None:
        task_id, make_patch, _worker_exit = self.prepare(path)
        with make_patch(lambda: None):
            code, out, err = self.run_wait(task_id)
        data = json.loads(out)
        self.assertNotIn("refused_reason", data)
        self.assertNotIn("changed while this run was in flight", err)
        state = data["task"]["state"]
        if path == "park":
            self.assertEqual((code, state), (1, "needs_you"))
            self.assertIn("parked_reason", data)
        elif path in ("switch", "switch_claim"):
            self.assertEqual((code, state, data["task"]["executor"]), (0, "ready_to_merge", "tool-b"))
        elif path in ("failed", "refs"):
            self.assertEqual((code, state), (0, "failed"))
        else:
            self.assertEqual((code, state), (0, "ready_to_merge"))
        self.assertEqual(self.task_row(task_id)["state"], state)

    def test_twin_park_unamended_settles_as_before(self) -> None:
        self.assert_twin("park")

    def test_twin_switch_unamended_settles_as_before(self) -> None:
        self.assert_twin("switch")

    def test_twin_switch_claim_unamended_settles_as_before(self) -> None:
        self.assert_twin("switch_claim")

    def test_twin_clean_unamended_settles_as_before(self) -> None:
        self.assert_twin("clean")

    def test_twin_failed_unamended_settles_as_before(self) -> None:
        self.assert_twin("failed")

    def test_twin_hook_adopt_unamended_settles_as_before(self) -> None:
        self.assert_twin("hook_adopt")

    def test_twin_hook_settled_unamended_settles_as_before(self) -> None:
        self.assert_twin("hook_settled")

    def test_twin_refs_unamended_settles_as_before(self) -> None:
        self.assert_twin("refs")


class PublicHygieneTests(unittest.TestCase):
    PHRASES = ("429", "rate limit", "quota exceeded", "too many requests", "usage limit")

    def section(self) -> str:
        readme = (ROOT / "docs" / "QUOTA-FAILOVER.md").read_text(encoding="utf-8")
        return readme.split("### Quota failover settings", 1)[1].split("\n---\n", 1)[0]

    def help_text(self, *argv: str) -> str:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            try:
                cli.main([*argv, "--help"])
            except SystemExit:
                pass
        return " ".join(stdout.getvalue().split())

    def no_vendor_words(self, text: str, where: str) -> None:
        for word in FORBIDDEN_VENDOR_WORDS:
            self.assertIsNone(re.search(rf"\b{re.escape(word)}\b", text.lower()), (where, word))

    @staticmethod
    def load_hygiene_script() -> Any:
        spec = importlib.util.spec_from_file_location("commit_msg_hygiene", ROOT / "scripts" / "commit_msg_hygiene.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_the_documented_phrases_are_exactly_what_the_detector_matches(self) -> None:
        for phrase in self.PHRASES:
            self.assertIsNotNone(_QUOTA_RE.search(f"error: {phrase.upper()} hit"), phrase)
        self.assertIsNotNone(_QUOTA_RE.search("Rate-Limit"))
        self.assertIsNotNone(_QUOTA_RE.search("rate_limit"))
        self.assertIsNone(_QUOTA_RE.search("error 4290 occurred"))

    def test_readme_makes_the_honest_detection_claim(self) -> None:
        text = " ".join(self.section().replace("`", "").split())
        lowered = text.lower()
        for phrase in self.PHRASES:
            self.assertIn(phrase, lowered)
        for required in ("non-zero exit", "last 5 non-empty lines", "500 characters",
                         "no tool's live limit output has been verified", "synthetic captured output shapes only",
                         "pitloop loop start and headless pitloop run --backend subprocess --wait switch tools automatically",
                         "needs_you", "exit code 1", "130", "exits with code 0"):
            self.assertIn(required.lower(), lowered, required)
        for stale in ("not automatic yet", "never detects a quota error by itself", "only pitloop loop start detects"):
            self.assertNotIn(stale, lowered)
        for manual in ("--pool", "inplace", "herdr", "tmux", "container", "detached --backend subprocess"):
            self.assertIn(manual, text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("\nPYTHONPATH=src python3 -B examples/cross-harness-demo/demo.py\n", readme)
        self.no_vendor_words(text, "README section")

    def test_no_sentence_claims_headless_detection_without_the_limit(self) -> None:
        readme_text = " ".join(self.section().replace("`", "").split())
        for where, text in (("README", readme_text), ("help", self.help_text("cooldown"))):
            for sentence in re.split(r"(?<=[.;])\s+", text):
                low = sentence.lower()
                if "detect" in low and ("headless" in low or "--backend subprocess" in low) and "not detect" not in low:
                    self.assertTrue(
                        "non-zero" in low or "listed phrases" in low or "verified" in low,
                        (where, sentence),
                    )

    def test_cooldown_help_lists_phrases_the_limit_and_the_manual_launches(self) -> None:
        text = self.help_text("cooldown")
        lowered = text.lower()
        for phrase in self.PHRASES:
            self.assertIn(phrase, lowered)
        for required in ("non-zero exit", "last 5 non-empty lines", "500 characters",
                         "no tool's live limit output has been verified", "pitloop cooldown mark <tool>",
                         "honors active cooldown marks before launch"):
            self.assertIn(required, lowered)
        self.assertNotIn("not automatic yet", lowered)
        self.no_vendor_words(text, "cooldown --help")

    def test_run_help_and_readme_state_when_capture_is_on_and_off(self) -> None:
        help_lowered = self.help_text("run").lower()
        readme_lowered = " ".join(self.section().replace("`", "").split()).lower()
        for where, text in (("run --help", help_lowered), ("README", readme_lowered)):
            for phrase in CAPTURE_PHRASES:
                self.assertIn(phrase.lower(), text, (where, phrase))

    def added_lines(self) -> str | None:
        reachable = subprocess.run([GIT, "-C", str(ROOT), "cat-file", "-e", f"{BASE_SHA}^{{commit}}"],
                                   capture_output=True, check=False).returncode == 0
        if not reachable:
            return None
        pieces = []
        # The engine moved from src/ocx to src/pitloop after the base, so compare each base blob with its current file.
        for base_rel, rel in (("src/ocx/cli.py", "src/pitloop/cli.py"),
                              ("src/ocx/mcp_server.py", "src/pitloop/mcp_server.py"), ("README.md", "README.md")):
            diff = subprocess.run(
                [GIT, "-C", str(ROOT), "diff", "-U0", f"{BASE_SHA}:{base_rel}", "--", rel],
                capture_output=True, text=True, check=True,
            ).stdout
            pieces.append("\n".join(
                line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")
            ))
        return "\n".join(pieces)

    def test_added_lines_carry_no_vendor_names(self) -> None:
        added = self.added_lines()
        if added is not None:
            self.no_vendor_words(added, "added source")

    def test_added_lines_pass_the_commit_message_hygiene_script_with_an_isolated_config(self) -> None:
        added = self.added_lines()
        if added is None:
            added = self.section()
        hygiene = self.load_hygiene_script()
        with tempfile.TemporaryDirectory() as hygiene_tmp:
            env = {"HOME": hygiene_tmp}
            self.assertIsNone(hygiene.load_hygiene_config(Path(hygiene_tmp) / "absent.json", env))
            config_file = Path(hygiene_tmp) / "synthetic.json"
            config_file.write_text(json.dumps({
                "blocked_words": ["acme-corp"], "blocked_regexes": [r"\bpacket-label-\d+\b"],
            }), encoding="utf-8")
            config = hygiene.load_hygiene_config(config_file, env)
            for subject in (added, self.section()):
                self.assertEqual(hygiene.scan_text(subject, None), [])
                self.assertEqual(hygiene.scan_text(subject, config), [])
                self.assertGreaterEqual(len(hygiene.scan_text(subject + "\nacme-corp\n", config)), 1)
                self.assertGreaterEqual(len(hygiene.scan_text(subject + "\npacket-label-7\n", config)), 1)
        self.assertNotIn("RULE-", added)

    def test_the_pre_launch_gate_stays_one_if_statement(self) -> None:
        source = base.PublicHygieneTests.pre_launch_gate_source()
        self.assertIn("_select_run_failover_replacement(", source)


class NoHardcodedStallTimeTests(unittest.TestCase):
    """Every delay in a delayed-consumer or descendant test is computed from the capture timers."""

    SCOPE = ("PostExitDrainTests", "DescendantPipeTests", "CaptureOnOffTests")

    @staticmethod
    def numeric_literal(node: ast.AST) -> bool:
        return isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool)

    def tree(self) -> ast.Module:
        return ast.parse(Path(__file__).read_text(encoding="utf-8"))

    def test_no_stall_or_sleep_call_in_the_delayed_consumer_and_descendant_tests_uses_a_number_literal(self) -> None:
        tree = self.tree()
        classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name in self.SCOPE]
        self.assertEqual({c.name for c in classes}, set(self.SCOPE))
        checked = 0
        for klass in classes:
            for node in ast.walk(klass):
                if isinstance(node, ast.Call):
                    name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                    if name in ("sleep", "SlowSink"):
                        checked += 1
                        values = list(node.args) + [kw.value for kw in node.keywords]
                        for value in values:
                            self.assertFalse(self.numeric_literal(value), (klass.name, name, node.lineno))
                    for kw in node.keywords:
                        if kw.arg in ("delay", "stall", "timeout") and name != "run":
                            self.assertFalse(self.numeric_literal(kw.value), (klass.name, kw.arg, node.lineno))
                if isinstance(node, ast.FunctionDef):
                    # Parameters that carry a duration (a default stall such as "delay=0.6") are not allowed a literal.
                    positional = node.args.posonlyargs + node.args.args
                    named = list(zip(positional[len(positional) - len(node.args.defaults):], node.args.defaults))
                    named += [(a, d) for a, d in zip(node.args.kwonlyargs, node.args.kw_defaults) if d is not None]
                    for arg, default in named:
                        if re.search(r"delay|stall|sleep|timeout|sec", arg.arg):
                            self.assertFalse(self.numeric_literal(default), (klass.name, arg.arg, node.lineno))
        self.assertGreaterEqual(checked, 3)  # the sink's sleep, its construction, and the poll/hold sleeps


    @staticmethod
    def sleep_literals(code: str) -> list[int]:
        """Line numbers of sleep(<number literal>) calls in a script (itself, or a script it passes to -c)."""
        found: list[int] = []
        tree = ast.parse(code)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name == "sleep" and any(
                isinstance(a, ast.Constant) and isinstance(a.value, (int, float)) for a in node.args
            ):
                found.append(node.lineno)
            if name in ("Popen", "run"):
                for arg in node.args:
                    if isinstance(arg, (ast.List, ast.Tuple)):
                        items = arg.elts
                        for flag, script in zip(items, items[1:]):
                            if (isinstance(flag, ast.Constant) and flag.value == "-c"
                                    and isinstance(script, ast.Constant) and isinstance(script.value, str)):
                                found.extend(NoHardcodedStallTimeTests.sleep_literals(script.value))
        return found

    def test_the_embedded_worker_driver_and_its_descendant_scripts_use_no_number_literal_sleep(self) -> None:
        rendered = render_driver(self.tmp_dir())
        self.assertEqual(self.sleep_literals(DRIVER.replace("__BEHAV__", "''")), [], "DRIVER source")
        self.assertNotIn("__", rendered.replace("__BEHAV__", "").replace("__name__", ""))  # every placeholder was filled
        # The hold times come from the capture timers, never from a number in the script.
        self.assertIn("__BG_HOLD_SEC__", DRIVER)
        self.assertIn("__SIGINT_HOLD_SEC__", DRIVER)
        self.assertNotRegex(DRIVER, r"sleep\(\s*\d")
        longest = max(CAPTURE_TIMERS.values())
        self.assertIn(f"sleep({longest * 30.0!r})", rendered)
        self.assertIn(f"sleep({longest * 15.0!r})", rendered)

    def test_every_script_string_in_this_file_that_sleeps_uses_no_number_literal(self) -> None:
        tree = self.tree()
        checked = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "sleep(" in node.value:
                try:
                    ast.parse(node.value.replace("__BEHAV__", "''"))
                except SyntaxError:
                    continue  # a message or a template, not a script
                checked += 1
                self.assertEqual(self.sleep_literals(node.value.replace("__BEHAV__", "''")), [], node.lineno)
        self.assertGreaterEqual(checked, 1)

    @staticmethod
    def tmp_dir() -> str:
        return "/nonexistent"

    def test_the_delayed_consumer_stall_is_derived_from_the_capture_timers(self) -> None:
        source = Path(__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        drain = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PostExitDrainTests")
        stall = next(n for n in drain.body if isinstance(n, ast.FunctionDef) and n.name == "stall")
        segment = ast.get_source_segment(source, stall) or ""
        self.assertIn('CAPTURE_TIMERS["post_exit_drain_sec"]', segment)
        # Exceeds the post-exit drain and fits under the forwarding flush bound with the real values.
        value = CAPTURE_TIMERS["post_exit_drain_sec"] * 2.0
        self.assertGreater(value, CAPTURE_TIMERS["post_exit_drain_sec"])
        self.assertLess(value, CAPTURE_TIMERS["forward_flush_timeout_sec"])


if __name__ == "__main__":
    unittest.main()
