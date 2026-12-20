"""M03 (P5c-B): planner notification dual-disable, conflict refusal and live recipient checks.

Offline only: every herdr call goes to `FakeHerdr`, no flusher process is spawned, and every file
lives in a temporary directory. Nothing here talks to a live Herdr or tmux server.
"""

from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from ocx import cli, hooks
from ocx.config import reset_legacy_setting_warnings
from ocx.delegate_jobs import DeliveryRefused, PlannerInbox
from ocx.hooks import (
    HookAction, enqueue_pending_planner_ping, flush_pending_planner_pings, notify_planner_message,
    notify_planner_pane, notify_planner_review_verdict, process_codex_notify, process_hook_stdin,
    push_planner_delivery, run_pending_ping_flusher,
)
from ocx.mcp_server import PitloopMcpServer
from ocx.schema import OcxConfig
from tests._isolation import pane_get_body

PANE, SESSION = "w9:p1", "demo-session"
BOTH = ("PITLOOP_DISABLE_PLANNER_NOTIFY", "OCX_DISABLE_PLANNER_NOTIFY")


def disable_cases() -> list[dict[str, str]]:
    """Every way to switch planner notification off (and the mixed values that must still disable)."""
    cases = [{BOTH[0]: "1"}, {BOTH[1]: "1"}, {BOTH[0]: "0", BOTH[1]: "1"}, {BOTH[0]: "1", BOTH[1]: "0"}]
    for spelling in ("true", "yes", "on", "TRUE", "Yes", "ON"):
        cases += [{name: spelling} for name in BOTH]
    cases += [{BOTH[0]: "off", BOTH[1]: "yes"}, {BOTH[0]: "on", BOTH[1]: "no"}]
    return cases


class FakeHerdr:
    """A fake herdr runner: answers `pane get` from `report` and records every prompt."""

    def __init__(self, **report: object) -> None:
        self.report: dict[str, object] = {"pane_id": PANE, "agent": "claude", "agent_status": "idle", **report}
        self.returncode, self.stdout, self.raises = 0, None, None
        self.calls: list[list[str]] = []
        self.gets: list[list[str]] = []
        self.prompts: list[list[str]] = []

    def __call__(self, command, **kwargs):
        command = [str(part) for part in command]
        self.calls.append(command)
        if self.raises is not None:
            raise self.raises
        if command[-3:-1] == ["pane", "get"]:
            self.gets.append(command)
            body = self.stdout
            if body is None:
                body = json.dumps({"result": {"pane": {k: v for k, v in self.report.items() if v is not None}}})
            return subprocess.CompletedProcess(command, self.returncode, body, "")
        if "prompt" in command:
            self.prompts.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(f"unexpected herdr call: {command}")


class _NoProcess:
    """Stands in for `subprocess` inside ocx.hooks: any process start is a test failure."""

    def run(self, *args, **kwargs):
        raise AssertionError(f"a real process was started: {args!r}")

    Popen = run


def count_rows(db: Path, table: str = "planner_delivery_queue") -> int:
    if not db.exists():
        return 0
    with closing(sqlite3.connect(db)) as connection:
        try:
            return connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        except sqlite3.OperationalError:
            return 0


class PlannerNotifyCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in list(os.environ):
            if name.startswith(("OCX_", "PITLOOP_", "HERDR_", "TMUX")):
                os.environ.pop(name)
        reset_legacy_setting_warnings()
        self.queue = self.root / "queue" / "pending-planner-pings.json"
        self.diagnostics = self.root / "diag" / "diagnostics.jsonl"
        self.env = {
            "PITLOOP_PLANNER_PANE": PANE, "PITLOOP_PLANNER_SESSION": SESSION,
            "PITLOOP_DIAGNOSTICS_PATH": str(self.diagnostics),
        }
        self.spawn = mock.patch.object(hooks, "_spawn_pending_ping_flusher", return_value=None).start()
        mock.patch.object(hooks, "subprocess", _NoProcess()).start()
        self.addCleanup(mock.patch.stopall)
        self.herdr = FakeHerdr()

    # -- helpers ------------------------------------------------------------------------
    def action(self, state: str = "ready_to_merge") -> HookAction:
        return HookAction("proj", "t1", state, "test", "done", None, None)  # type: ignore[arg-type]

    def verdict(self, env, runner=None, **changes) -> bool:
        arguments = dict(
            project="proj", task_id="t1", round_num=1, verdict="approve", blockers=0, notes=0,
            to_state="ready_to_merge", planner_pane=PANE, planner_session=SESSION, current_pane="w9:p9",
            env=env, runner=runner or self.herdr, queue_path=self.queue,
        )
        return notify_planner_review_verdict(**{**arguments, **changes})

    def seed(self, message: str = "queued ping", pane: str = PANE) -> None:
        self.assertTrue(enqueue_pending_planner_ping(pane, SESSION, message, queue_path=self.queue, env={}))

    def entries(self) -> list[dict]:
        return json.loads(self.queue.read_text(encoding="utf-8")) if self.queue.exists() else []

    def queue_files(self) -> list[str]:
        return sorted(os.listdir(self.queue.parent)) if self.queue.parent.exists() else []

    def diagnostic_kinds(self) -> list[str]:
        if not self.diagnostics.exists():
            return []
        return [json.loads(line)["kind"] for line in self.diagnostics.read_text().splitlines() if line.strip()]

    def assert_no_effects(self, herdr: FakeHerdr | None = None, *, files: list[str] | None = None) -> None:
        herdr = herdr or self.herdr
        self.assertEqual(herdr.calls, [], "no herdr call at all")
        self.spawn.assert_not_called()
        self.assertEqual(self.queue_files(), files or [], "no queue or lock file written")
        self.assertFalse(self.diagnostics.exists(), "no diagnostic written")


class DualDisableTests(PlannerNotifyCase):
    def delivery(self) -> dict:
        return {"status": "pending", "recipient_endpoint": "herdr:/tmp/herdr-a.sock",
                "recipient_session": SESSION, "recipient_pane": PANE, "recipient_generation": 1}

    def push(self, env, runner=None) -> dict:
        return push_planner_delivery(
            self.delivery(), "hello", recipient_endpoint="herdr:/tmp/herdr-a.sock", recipient_session=SESSION,
            recipient_pane=PANE, recipient_generation=1, input_state={"draft": ""},
            runner=runner or self.herdr, env=env)

    def test_every_hook_boundary_is_suppressed_for_each_disable_spelling(self) -> None:
        self.seed()
        before = self.queue.read_text()
        files = self.queue_files()
        other_queue = self.root / "other-queue" / "pings.json"
        for case in disable_cases():
            env = {**self.env, **case}
            with self.subTest(case=case), redirect_stderr(io.StringIO()):
                self.assertFalse(notify_planner_message("hi", env, runner=self.herdr))
                self.assertFalse(notify_planner_pane(self.action(), env, runner=self.herdr))
                self.assertFalse(self.verdict(env))
                self.assertFalse(self.verdict(env, current_pane=PANE, queue_path=other_queue, spawn_flusher=True))
                self.assertFalse(enqueue_pending_planner_ping(
                    PANE, SESSION, "x", queue_path=other_queue, env=env))
                self.assertEqual(flush_pending_planner_pings(
                    PANE, session=SESSION, queue_path=self.queue, env=env, runner=self.herdr, assume_idle=True), 0)
                self.assertEqual(run_pending_ping_flusher(
                    PANE, session=SESSION, queue_path=self.queue, env=env, runner=self.herdr,
                    max_attempts=2, interval_sec=0), 0)
                self.assertEqual(self.push(env), {
                    "push": False, "mode": "pull_only", "reason": "planner_notify_disabled", "sent": False})
                self.assertFalse(other_queue.parent.exists(), "no queue directory or lock was created")
        self.assertEqual(self.herdr.calls, [])
        self.spawn.assert_not_called()
        self.assertEqual(self.queue.read_text(), before, "the queued ping is untouched")
        self.assertEqual(self.queue_files(), files)
        self.assertFalse(self.diagnostics.exists())

    def test_disable_holds_with_an_injected_runner_and_without_one(self) -> None:
        env = {**self.env, BOTH[1]: "1"}
        self.assertFalse(notify_planner_message("hi", env, runner=self.herdr))
        self.assertFalse(notify_planner_message("hi", env))  # real subprocess is the test double: would raise
        self.assert_no_effects()

    def test_disable_does_not_read_the_process_environment_when_env_is_given(self) -> None:
        os.environ[BOTH[1]] = "1"
        self.assertTrue(notify_planner_message("hi", self.env, runner=self.herdr))
        self.assertEqual(len(self.herdr.prompts), 1)

    def test_default_env_is_the_process_environment(self) -> None:
        for case in disable_cases():
            with self.subTest(case=case), mock.patch.dict(os.environ, case), redirect_stderr(io.StringIO()):
                self.assertFalse(enqueue_pending_planner_ping(PANE, SESSION, "x", queue_path=self.queue))
                self.assertFalse(self.queue.parent.exists())
                self.assertEqual(flush_pending_planner_pings(
                    PANE, queue_path=self.queue, runner=self.herdr, assume_idle=True), 0)
                self.assertEqual(self.push(None)["reason"], "planner_notify_disabled")
        self.assertEqual(self.herdr.calls, [])

    def test_hook_entry_points_still_run_the_transition_but_never_notify(self) -> None:
        env = {"OCX_ROLE": "executor", "OCX_PROJECT": "proj", "OCX_TASK_ID": "t1", "HERDR_PANE_ID": "w1:p5",
               **self.env, BOTH[0]: "1"}
        applied = mock.Mock()
        action = process_hook_stdin(
            '{"hook_event_name":"Stop"}', env=env, apply_action=applied, notify_runner=self.herdr)
        self.assertIsNotNone(action)
        applied.assert_called_once()
        self.assertEqual(self.herdr.calls, [])

    def test_enabled_delivers_exactly_one_prompt_at_each_boundary(self) -> None:
        expected = ["herdr", "--session", SESSION, "agent", "prompt", PANE]
        self.assertTrue(notify_planner_message("hello", self.env, runner=self.herdr))
        self.assertEqual(self.herdr.prompts, [expected + ["hello"]])
        self.assertEqual(len(self.herdr.gets), 1)
        for call in (
            lambda herdr: notify_planner_pane(self.action(), self.env, runner=herdr),
            lambda herdr: self.verdict(self.env, herdr),
        ):
            herdr = FakeHerdr()
            self.assertTrue(call(herdr))
            self.assertEqual(len(herdr.prompts), 1)
            self.assertEqual(herdr.prompts[0][:6], expected)
        herdr = FakeHerdr()
        self.seed()
        self.assertEqual(flush_pending_planner_pings(
            PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=herdr, assume_idle=True), 1)
        self.assertEqual(herdr.prompts, [expected + ["queued ping"]])
        self.assertEqual(self.entries(), [])
        herdr = FakeHerdr()
        decision = self.push({}, herdr)
        self.assertEqual((decision["push"], decision["sent"]), (True, True))
        self.assertEqual(herdr.prompts, [["herdr", "agent", "prompt", PANE, "hello"]])
        self.assertFalse(self.diagnostics.exists())


class InboxSetup(PlannerNotifyCase):
    def setUp(self) -> None:
        super().setUp()
        self.db = self.root / "inbox.db"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"defaults": {"background_delegation_enabled": True}}), encoding="utf-8")
        self.fields = {
            "project": "demo", "recipient_endpoint": "/tmp/herdr-a.sock", "recipient_session": SESSION,
            "recipient_pane": PANE, "recipient_generation": 1, "event_id": "e1", "request_id": "r1",
            "message": "hello",
        }

    def assert_no_rows(self) -> None:
        self.assertEqual(count_rows(self.db), 0)
        self.assertEqual(count_rows(self.db, "planner_delivery_events"), 0)


class InboxEnqueueDisableTests(InboxSetup):
    def test_store_refuses_before_any_write_for_each_disable_spelling(self) -> None:
        for case in disable_cases():
            with self.subTest(case=case):
                inbox = PlannerInbox(self.db, config=OcxConfig(background_delegation_enabled=True))
                with self.assertRaises(DeliveryRefused) as refused:
                    inbox.enqueue(**self.fields, env={**case})
                self.assertEqual(refused.exception.reason, "planner_notify_disabled")
                self.assert_no_rows()
                with mock.patch.dict(os.environ, case), self.assertRaises(DeliveryRefused) as refused:
                    inbox.enqueue(**self.fields)  # env=None reads os.environ
                self.assertEqual(refused.exception.reason, "planner_notify_disabled")
                self.assert_no_rows()

    def test_store_refuses_even_for_internal_drain(self) -> None:
        inbox = PlannerInbox(self.db, config=OcxConfig(background_delegation_enabled=True))
        with self.assertRaises(DeliveryRefused):
            inbox.enqueue(**self.fields, env={BOTH[0]: "1"}, allow_drain_internal=True)
        self.assert_no_rows()

    def test_store_enqueues_when_neither_name_disables(self) -> None:
        inbox = PlannerInbox(self.db, config=OcxConfig(background_delegation_enabled=True))
        for env in ({}, {BOTH[0]: "0", BOTH[1]: "0"}, {BOTH[0]: "off"}):
            with self.subTest(env=env):
                item = inbox.enqueue(**{**self.fields, "event_id": f"e-{len(env)}-{id(env)}",
                                        "request_id": f"r-{len(env)}-{id(env)}"}, env=env)
                self.assertTrue(item["created"])
        self.assertEqual(count_rows(self.db), 3)

    def run_cli(self, *extra: str, env: dict[str, str]) -> tuple[int, str]:
        out = io.StringIO()
        arguments = ["--db", str(self.db), "inbox", "enqueue", "--project", "demo", "--endpoint",
                     "/tmp/herdr-a.sock", "--session", SESSION, "--pane", PANE, "--generation", "1",
                     "--event-id", "e1", "--request-id", "r1", "--message", "hello", "--json", *extra]
        with mock.patch.dict(os.environ, {"OCX_CONFIG_PATH": str(self.config), **env}), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli.main(arguments)
        return code, out.getvalue()

    def test_cli_enqueue_reports_a_refusal_and_writes_nothing(self) -> None:
        for case in disable_cases():
            with self.subTest(case=case):
                code, output = self.run_cli(env=case)
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(output), {
                    "ok": False, "operation": "enqueue", "refused": True, "reason": "planner_notify_disabled"})
                self.assert_no_rows()

    def test_cli_enqueue_succeeds_when_enabled(self) -> None:
        code, output = self.run_cli(env={})
        self.assertEqual(code, 0, output)
        self.assertTrue(json.loads(output)["ok"])
        self.assertEqual(count_rows(self.db), 1)

    def mcp(self, env: dict[str, str]) -> tuple[dict, bool]:
        server = PitloopMcpServer(
            db_path=self.db, state_path=self.root / "state.json", config_path=self.config,
            skills_dir=self.root / "no-skills")
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "pitloop_planner_delivery", "arguments": {"operation": "enqueue", **{
                name: self.fields[name] for name in self.fields}}}}
        with mock.patch.dict(os.environ, env), redirect_stderr(io.StringIO()):
            reply = server.handle_message(message)
        result = reply["result"]
        return json.loads(result["content"][0]["text"]), result["isError"]

    def test_mcp_enqueue_fails_explicitly_and_writes_nothing(self) -> None:
        for case in disable_cases():
            with self.subTest(case=case):
                body, is_error = self.mcp(case)
                self.assertTrue(is_error)
                self.assertIn("planner_notify_disabled", json.dumps(body))
                self.assertNotIn("item", body)
                self.assert_no_rows()

    def test_mcp_enqueue_succeeds_when_enabled(self) -> None:
        body, is_error = self.mcp({})
        self.assertFalse(is_error, body)
        self.assertEqual(body["item"]["created"], True)
        self.assertEqual(count_rows(self.db), 1)


CONFLICTS = {
    "ROLE": ("executor", "planner"), "PROJECT": ("proj-a", "proj-b"), "TASK_ID": ("task-a", "task-b"),
    "ATTEMPT_ID": ("1", "2"), "PLANNER_PANE": ("w1:pAAA", "w1:pBBB"), "PLANNER_SESSION": ("sess-aaa", "sess-bbb"),
    "DB_PATH": ("/tmp/m03-db-aaa", "/tmp/m03-db-bbb"), "STATE_PATH": ("/tmp/m03-state-aaa", "/tmp/m03-state-bbb"),
    "LOGS_DIR": ("/tmp/m03-logs-aaa", "/tmp/m03-logs-bbb"),
}


class SettingConflictTests(PlannerNotifyCase):
    def conflicting(self, suffix: str) -> dict[str, str]:
        first, second = CONFLICTS[suffix]
        env = {k: v for k, v in self.env.items() if not k.endswith(f"_{suffix}")}
        return {**env, f"PITLOOP_{suffix}": first, f"OCX_{suffix}": second,
                "OCX_ROLE" if suffix != "ROLE" else "X": "executor",
                "OCX_PROJECT" if suffix != "PROJECT" else "Y": "proj",
                "OCX_TASK_ID" if suffix != "TASK_ID" else "Z": "t1"}

    def assert_values_hidden(self, text: str, suffix: str) -> None:
        for value in CONFLICTS[suffix]:
            self.assertNotIn(value, text)
        self.assertIn(f"PITLOOP_{suffix}", text)
        self.assertIn(f"OCX_{suffix}", text)

    def test_every_boundary_refuses_on_stderr_with_zero_writes(self) -> None:
        self.seed()
        before, files = self.queue.read_text(), self.queue_files()
        for suffix in CONFLICTS:
            env = self.conflicting(suffix)
            with self.subTest(setting=suffix):
                errors = io.StringIO()
                with redirect_stderr(errors), redirect_stdout(io.StringIO()) as stdout:
                    self.assertFalse(notify_planner_message("hi", env, runner=self.herdr))
                    self.assertFalse(notify_planner_pane(self.action(), env, runner=self.herdr))
                    self.assertFalse(self.verdict(env, spawn_flusher=True))
                    self.assertEqual(flush_pending_planner_pings(
                        PANE, session=SESSION, queue_path=self.queue, env=env, runner=self.herdr,
                        assume_idle=True), 0)
                    decision = push_planner_delivery(
                        {"status": "pending"}, "hi", recipient_endpoint="herdr:/tmp/h.sock",
                        recipient_session=SESSION, recipient_pane=PANE, recipient_generation=1,
                        input_state={"draft": ""}, runner=self.herdr, env=env)
                    self.assertEqual(run_pending_ping_flusher(
                        PANE, session=SESSION, queue_path=self.queue, env=env, runner=self.herdr,
                        max_attempts=2, interval_sec=0), 1)
                self.assertEqual(decision, {
                    "push": False, "mode": "pull_only", "reason": "setting_conflict", "sent": False})
                self.assertEqual(stdout.getvalue(), "", "the conflict goes to stderr only")
                self.assert_values_hidden(errors.getvalue(), suffix)
                self.assertEqual(self.herdr.calls, [])
                self.spawn.assert_not_called()
                self.assertEqual(self.queue.read_text(), before)
                self.assertEqual(self.queue_files(), files)
                self.assertFalse(self.diagnostics.exists())

    def test_hooks_exit_cleanly_without_a_db_write_or_notification(self) -> None:
        for suffix in CONFLICTS:
            env = self.conflicting(suffix)
            db, state = self.root / f"{suffix}.db", self.root / f"{suffix}.json"
            applied = mock.Mock()
            with self.subTest(setting=suffix):
                errors = io.StringIO()
                with redirect_stderr(errors):
                    self.assertIsNone(process_hook_stdin(
                        '{"hook_event_name":"Stop"}', env=env, db_path=db, state_path=state,
                        notify_runner=self.herdr))
                    self.assertIsNone(process_hook_stdin(
                        '{"hook_event_name":"Stop"}', env=env, apply_action=applied, notify_runner=self.herdr))
                    self.assertIsNone(process_codex_notify(
                        '{"type":"agent-turn-complete"}', env=env, db_path=db, state_path=state,
                        notify_runner=self.herdr))
                    self.assertIsNone(process_codex_notify(
                        '{"type":"agent-turn-complete"}', env=env, apply_action=applied, notify_runner=self.herdr))
                self.assert_values_hidden(errors.getvalue(), suffix)
                applied.assert_not_called()
                self.assertFalse(db.exists() or state.exists())
                self.assert_no_effects()

    def test_agreeing_names_and_legacy_only_names_still_deliver(self) -> None:
        agreeing = {**self.env, "OCX_PLANNER_PANE": PANE, "OCX_PLANNER_SESSION": SESSION}
        self.assertTrue(notify_planner_message("hi", agreeing, runner=self.herdr))
        legacy = {"OCX_PLANNER_PANE": PANE, "OCX_PLANNER_SESSION": SESSION,
                  "OCX_DIAGNOSTICS_PATH": str(self.diagnostics)}
        reset_legacy_setting_warnings()  # the deprecation warning is once per process per name
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertTrue(notify_planner_message("hi", legacy, runner=self.herdr))
        self.assertIn("OCX_PLANNER_PANE is deprecated", errors.getvalue())
        self.assertNotIn(PANE, errors.getvalue())
        self.assertEqual(len(self.herdr.prompts), 2)


class RecipientMismatchTests(PlannerNotifyCase):
    """A report that PROVES another recipient: refused, nothing sent, queued, spawned or recorded."""

    REPORTS = {
        "different session": {"session": "other-session"},
        "different herdr_session": {"herdr_session": "other-session"},
        "different pane_id": {"pane_id": "w1:p9"},
        "another agent": {"agent": "vim"},
        "plain shell": {"agent": "zsh"},
        "worker role": {"role": "executor"},
    }
    EXPECTED = {
        "agent": ("codex", {"agent": "claude"}), "session": ("elsewhere", {"session": SESSION}),
        "terminal_id": ("t-2", {"terminal_id": "t-1"}), "generation": (3, {"generation": 2}),
        "pane_id": ("w1:p9", {"pane_id": PANE}),
    }

    def check_refused(self, herdr: FakeHerdr, errors: io.StringIO) -> None:
        self.assertEqual(herdr.prompts, [])
        self.assertIn("refused", errors.getvalue())
        self.assertEqual(len(herdr.gets), 1, "the live check ran")
        self.spawn.assert_not_called()
        self.assertEqual(self.queue_files(), [])
        self.assertFalse(self.diagnostics.exists(), "a proven mismatch records no diagnostic")

    def test_public_calls_without_expected_recipient_check_pane_and_session(self) -> None:
        for name, report in self.REPORTS.items():
            for label, call in (
                ("message", lambda herdr: notify_planner_message(
                    "hi", self.env, runner=herdr, queue_path=self.queue)),
                ("pane", lambda herdr: notify_planner_pane(
                    self.action(), self.env, runner=herdr, queue_path=self.queue)),
                ("verdict", lambda herdr: self.verdict(self.env, herdr)),
            ):
                with self.subTest(report=name, boundary=label):
                    herdr, errors = FakeHerdr(**report), io.StringIO()
                    with redirect_stderr(errors):
                        self.assertFalse(call(herdr))
                    self.check_refused(herdr, errors)

    def test_expected_recipient_fields_are_enforced(self) -> None:
        for field, (wanted, report) in self.EXPECTED.items():
            with self.subTest(field=field):
                herdr, errors = FakeHerdr(**report), io.StringIO()
                with redirect_stderr(errors):
                    self.assertFalse(notify_planner_message(
                        "hi", self.env, runner=herdr, expected_recipient={field: wanted}, queue_path=self.queue))
                self.check_refused(herdr, errors)

    def test_matching_expected_recipient_delivers_once(self) -> None:
        herdr = FakeHerdr(terminal_id="t-1", generation=2, session=SESSION)
        expected = {"agent": "CLAUDE", "session": SESSION, "terminal_id": "t-1", "generation": "2", "pane_id": PANE}
        self.assertTrue(notify_planner_message("hi", self.env, runner=herdr, expected_recipient=expected))
        self.assertEqual(len(herdr.prompts), 1)

    def test_recognised_planner_without_session_or_bound_identity_still_receives(self) -> None:
        for report in ({"session": None}, {"agent": "codex"}, {"agent": "/usr/bin/gemini"}):
            with self.subTest(report=report):
                herdr = FakeHerdr(**report)
                self.assertTrue(notify_planner_message("hi", self.env, runner=herdr))
                self.assertEqual(len(herdr.prompts), 1)
        self.assertFalse(self.diagnostics.exists())

    def test_active_worker_binding_is_refused_read_only(self) -> None:
        db = self.root / "tasks.db"
        with closing(sqlite3.connect(db)) as connection:
            connection.execute(
                "CREATE TABLE task_runtime_bindings (project TEXT, task_id TEXT, attempt_id INTEGER, "
                "binding_version INTEGER, herdr_session TEXT, pane_id TEXT, status TEXT)")
            connection.execute("INSERT INTO task_runtime_bindings VALUES ('p','t',1,1,?,?, 'active')",
                               (SESSION, PANE))
            connection.commit()
        before = db.read_bytes()
        env = {**self.env, "PITLOOP_DB_PATH": str(db)}
        herdr, errors = FakeHerdr(), io.StringIO()
        with redirect_stderr(errors):
            self.assertFalse(notify_planner_message("hi", env, runner=herdr, queue_path=self.queue))
        self.check_refused(herdr, errors)
        self.assertEqual(db.read_bytes(), before, "the database was only read")
        with closing(sqlite3.connect(db)) as connection:  # a closed binding no longer blocks
            connection.execute("UPDATE task_runtime_bindings SET status = 'closed'")
            connection.commit()
        self.assertTrue(notify_planner_message("hi", env, runner=FakeHerdr()))

    def test_injected_runner_never_opens_the_real_profile_database(self) -> None:
        with mock.patch.object(hooks, "default_db_path", side_effect=AssertionError("real profile DB")):
            self.assertTrue(notify_planner_message("hi", self.env, runner=self.herdr))

    def test_flush_drops_a_stale_ping_without_requeue_or_record(self) -> None:
        for name, report in self.REPORTS.items():
            with self.subTest(report=name):
                self.seed(f"stale {name}")
                herdr, errors = FakeHerdr(**report), io.StringIO()
                with redirect_stderr(errors):
                    self.assertEqual(flush_pending_planner_pings(
                        PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=herdr,
                        assume_idle=True), 0)
                self.assertEqual(herdr.prompts, [])
                self.assertEqual(self.entries(), [], "dropped, not re-queued")
                self.assertFalse(self.diagnostics.exists())
                self.assertEqual(self.queue_files(), ["pending-planner-pings.json", "pending-planner-pings.lock"])
                self.spawn.assert_not_called()

    def test_tmux_panes_keep_the_foreground_command_check(self) -> None:
        socket = "/tmp/m03-tmux.sock"

        def tmux(command, **kwargs):
            self.assertEqual(command[0], "tmux")
            out = f"%1\t0\t{self.command}\n" if "display-message" in command else ""
            return subprocess.CompletedProcess(command, 0, out, "")

        env = {"PITLOOP_PLANNER_PANE": "%1", "PITLOOP_PLANNER_SESSION": socket}
        self.command = "zsh"
        self.assertFalse(notify_planner_message("hi", env, runner=tmux))
        self.command = "claude"
        self.assertTrue(notify_planner_message("hi", env, runner=tmux))


class ExpectedRecipientRetryTests(PlannerNotifyCase):
    """A queued ping keeps its `expected_recipient` and the retry checks it against the live pane."""

    CASES = {
        "terminal_id": ("intended-terminal", {"terminal_id": "different-terminal"}, {"terminal_id": "intended-terminal"}, {}),
        "agent": ("claude", {"agent": "codex"}, {"agent": "claude"}, {"agent": None}),
        "generation": (4, {"generation": 9}, {"generation": 4}, {}),
    }

    def queue_unverified(self, field: str) -> dict:
        wanted, _, _, initial = self.CASES[field]
        herdr = FakeHerdr(**initial)
        with redirect_stderr(io.StringIO()):
            self.assertFalse(notify_planner_message(
                "hi", self.env, runner=herdr, expected_recipient={field: wanted}, queue_path=self.queue))
        self.assertEqual(herdr.prompts, [])
        self.assertEqual(self.diagnostic_kinds(), ["planner_recipient_unverified"])
        (entry,) = self.entries()
        self.diagnostics.unlink()  # the next stage must add nothing
        return entry

    def test_unverifiable_recipient_is_queued_with_its_expected_fields(self) -> None:
        for field, (wanted, _, _, _) in self.CASES.items():
            with self.subTest(field=field):
                self.queue.unlink(missing_ok=True)
                entry = self.queue_unverified(field)
                self.assertEqual(entry["expected_recipient"], {field: str(wanted)})

    def test_later_flush_to_a_mismatching_recipient_refuses_and_drops(self) -> None:
        for field, (_, mismatch, _, _) in self.CASES.items():
            with self.subTest(field=field):
                self.queue.unlink(missing_ok=True)
                self.queue_unverified(field)
                herdr, errors = FakeHerdr(**mismatch), io.StringIO()
                with redirect_stderr(errors):
                    self.assertEqual(flush_pending_planner_pings(
                        PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=herdr), 0)
                self.assertEqual(herdr.prompts, [])
                self.assertEqual(self.entries(), [], "dropped, not re-queued")
                self.assertIn(f"recipient_{field}_mismatch", errors.getvalue())
                self.assertFalse(self.diagnostics.exists())
                self.spawn.assert_not_called()

    def test_later_flush_to_the_matching_recipient_delivers(self) -> None:
        for field, (_, _, match, _) in self.CASES.items():
            with self.subTest(field=field):
                self.queue.unlink(missing_ok=True)
                self.queue_unverified(field)
                herdr = FakeHerdr(**match)
                self.assertEqual(flush_pending_planner_pings(
                    PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=herdr), 1)
                self.assertEqual(len(herdr.prompts), 1)
                self.assertEqual(self.entries(), [])
                self.assertFalse(self.diagnostics.exists())

    def test_one_report_is_judged_per_entry(self) -> None:
        for terminal in ("t-1", "t-2"):
            self.assertTrue(enqueue_pending_planner_ping(
                PANE, SESSION, f"for {terminal}", queue_path=self.queue, env={},
                expected_recipient={"terminal_id": terminal, "junk": "x", "agent": "  "}))
        self.assertEqual([e["expected_recipient"] for e in self.entries()],
                         [{"terminal_id": "t-1"}, {"terminal_id": "t-2"}])
        herdr = FakeHerdr(terminal_id="t-1")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(flush_pending_planner_pings(
                PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=herdr), 1)
        self.assertEqual([p[-1] for p in herdr.prompts], ["for t-1"])
        self.assertEqual(len(herdr.gets), 1, "one pane get per (pane, session) per flush")
        self.assertEqual(self.entries(), [], "the other entry named another terminal: dropped")

    def test_a_send_failure_requeues_with_the_expected_fields(self) -> None:
        self.assertTrue(enqueue_pending_planner_ping(
            PANE, SESSION, "retry", queue_path=self.queue, env={}, expected_recipient={"agent": "claude"}))
        herdr = FakeHerdr()
        failing = lambda command, **kw: (  # noqa: E731
            subprocess.CompletedProcess(command, 1, "", "") if "prompt" in command else herdr(command, **kw))
        self.assertEqual(flush_pending_planner_pings(
            PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=failing), 0)
        self.assertEqual([e["expected_recipient"] for e in self.entries()], [{"agent": "claude"}])

    def test_legacy_entries_without_expected_recipient_still_work(self) -> None:
        self.queue.parent.mkdir()
        self.queue.write_text(json.dumps([
            {"pane_id": PANE, "session": SESSION, "message": "legacy", "created_at": __import__("time").time()}]))
        herdr = FakeHerdr()
        self.assertEqual(flush_pending_planner_pings(
            PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=herdr), 1)
        self.assertEqual([p[-1] for p in herdr.prompts], ["legacy"])


class BusyPaneOrderingTests(PlannerNotifyCase):
    """Verification comes BEFORE busy deferral; the same `pane get` report answers both (default idle path)."""

    BUSY_MISMATCHES = {
        "other session": {"session": "other-session"},
        "other pane": {"pane_id": "w1:p9"},
        "shell": {"agent": "zsh"},
        "worker role": {"role": "executor"},
    }

    def busy(self, **report) -> FakeHerdr:
        return FakeHerdr(agent_status="working", **report)

    def test_busy_mismatched_pane_on_a_verdict_is_refused_without_queue_or_flusher(self) -> None:
        for name, report in self.BUSY_MISMATCHES.items():
            with self.subTest(report=name):
                herdr, errors = self.busy(**report), io.StringIO()
                with redirect_stderr(errors):
                    self.assertFalse(self.verdict(self.env, herdr, current_pane=PANE, spawn_flusher=True))
                self.assertIn("refused", errors.getvalue())
                self.assertEqual((herdr.prompts, len(herdr.gets)), ([], 1))
                self.spawn.assert_not_called()
                self.assertEqual(self.queue_files(), [])
                self.assertFalse(self.diagnostics.exists())

    def test_busy_pane_with_an_active_worker_binding_is_refused(self) -> None:
        db = self.root / "tasks.db"
        with closing(sqlite3.connect(db)) as connection:
            connection.execute(
                "CREATE TABLE task_runtime_bindings (project TEXT, task_id TEXT, attempt_id INTEGER, "
                "binding_version INTEGER, herdr_session TEXT, pane_id TEXT, status TEXT)")
            connection.execute("INSERT INTO task_runtime_bindings VALUES ('p','t',1,1,?,?, 'active')",
                               (SESSION, PANE))
            connection.commit()
        env = {**self.env, "PITLOOP_DB_PATH": str(db)}
        herdr = self.busy()
        with redirect_stderr(io.StringIO()):
            self.assertFalse(self.verdict(env, herdr, current_pane=PANE, spawn_flusher=True))
        self.spawn.assert_not_called()
        self.assertEqual((herdr.prompts, self.queue_files()), ([], []))
        self.assertFalse(self.diagnostics.exists())

    def test_busy_mismatched_pane_is_dropped_by_a_default_flush(self) -> None:
        for name, report in self.BUSY_MISMATCHES.items():
            with self.subTest(report=name):
                self.queue.unlink(missing_ok=True)
                self.seed("stale")
                herdr = self.busy(**report)
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(flush_pending_planner_pings(
                        PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=herdr), 0)
                self.assertEqual((herdr.prompts, len(herdr.gets)), ([], 1))
                self.assertEqual(self.entries(), [], "dropped, not kept for a retry")
                self.assertFalse(self.diagnostics.exists())
                self.spawn.assert_not_called()

    def test_failed_probe_during_a_default_flush_records_and_keeps_the_ping(self) -> None:
        self.seed("retry later")
        herdr, errors = FakeFailing(), io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(flush_pending_planner_pings(
                PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=herdr), 0)
        self.assertIn("unverified", errors.getvalue())
        self.assertEqual(self.diagnostic_kinds(), ["planner_recipient_unverified"])
        self.assertEqual([e["message"] for e in self.entries()], ["retry later"])
        self.assertEqual((herdr.prompts, len(herdr.gets)), ([], 1))
        later = FakeHerdr()
        self.assertEqual(flush_pending_planner_pings(
            PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=later), 1)

    def test_failed_probe_on_a_verdict_records_and_keeps_bounded_retry(self) -> None:
        herdr, errors = FakeFailing(), io.StringIO()
        with redirect_stderr(errors):
            self.assertFalse(self.verdict(
                self.env, herdr, current_pane=PANE, spawn_flusher=True,
                expected_recipient={"agent": "claude"}))
        self.assertEqual(self.diagnostic_kinds(), ["planner_recipient_unverified"])
        self.assertEqual([e["expected_recipient"] for e in self.entries()], [{"agent": "claude"}])
        self.assertEqual((herdr.prompts, len(herdr.gets)), ([], 1))
        self.spawn.assert_called_once_with(PANE, SESSION, self.queue, self.env)

    def test_busy_verified_pane_defers_with_one_pane_get(self) -> None:
        expected = {"agent": "claude", "pane_id": PANE}
        herdr = self.busy()
        self.assertFalse(self.verdict(
            self.env, herdr, current_pane=PANE, spawn_flusher=True, expected_recipient=expected))
        self.assertEqual((herdr.prompts, len(herdr.gets), len(herdr.calls)), ([], 1, 1))
        self.assertEqual([e["expected_recipient"] for e in self.entries()], [expected])
        self.spawn.assert_called_once_with(PANE, SESSION, self.queue, self.env)
        self.assertFalse(self.diagnostics.exists())
        idle = FakeHerdr()  # the retry delivers once the pane is idle
        no_ledger = {**self.env, "PITLOOP_DB_PATH": str(self.root / "absent.db")}  # never the real profile DB
        self.assertEqual(flush_pending_planner_pings(
            PANE, session=SESSION, queue_path=self.queue, env=no_ledger, runner=idle), 1)
        self.assertEqual(self.entries(), [])

    def test_busy_verified_pane_stays_queued_through_a_default_flush(self) -> None:
        self.seed("wait")
        herdr = self.busy()
        self.assertEqual(flush_pending_planner_pings(
            PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=herdr), 0)
        self.assertEqual((herdr.prompts, len(herdr.gets)), ([], 1))
        self.assertEqual([e["message"] for e in self.entries()], ["wait"])

    def test_idle_verified_same_pane_verdict_sends_after_one_pane_get(self) -> None:
        herdr = FakeHerdr()
        self.assertTrue(self.verdict(self.env, herdr, current_pane=PANE))
        self.assertEqual((len(herdr.prompts), len(herdr.gets)), (1, 1))


class ProducerShapedReportTests(PlannerNotifyCase):
    """The exact `herdr pane get` answer the real producer returns (verified live).

    The report names the agent (`claude`) and has NO `role` field and NO `session` field, so the
    report alone cannot tell a planner from a worker that runs the same agent. The only proof of a
    worker is an ACTIVE row for that pane in `task_runtime_bindings` of the ledger:

    * active row for the pane: delivery is refused (nothing sent, queued, spawned or recorded);
    * no active row (no row at all, a closed row, or a row for another pane): an untracked worker
      and a planner look the same, so delivery proceeds. This is the boundary of what the live
      check can prove; it is deliberate and covered by `test_without_an_active_row_delivery_proceeds`.
    """

    def real_report(self, pane: str = PANE) -> FakeHerdr:
        herdr = FakeHerdr()
        herdr.stdout = json.dumps(pane_get_body(pane))
        pane_report = json.loads(herdr.stdout)["result"]["pane"]
        self.assertEqual(pane_report["agent"], "claude")
        self.assertNotIn("role", pane_report)
        self.assertNotIn("session", pane_report)
        return herdr

    def ledger(self, *rows: tuple[str, str]) -> Path:
        db = self.root / "ledger.db"
        with closing(sqlite3.connect(db)) as connection:
            connection.execute(
                "CREATE TABLE task_runtime_bindings (project TEXT, task_id TEXT, attempt_id INTEGER, "
                "binding_version INTEGER, herdr_session TEXT, pane_id TEXT, status TEXT)")
            for index, (pane, status) in enumerate(rows, 1):
                connection.execute(
                    "INSERT INTO task_runtime_bindings VALUES ('demo', ?, 1, 1, ?, ?, ?)",
                    (f"task-{index}", SESSION, pane, status))
            connection.commit()
        return db

    def test_active_binding_for_the_pane_refuses_delivery(self) -> None:
        db = self.ledger((PANE, "active"))
        before = db.read_bytes()
        env = {**self.env, "PITLOOP_DB_PATH": str(db)}
        for label, call in (
            ("message", lambda herdr: notify_planner_message("hi", env, runner=herdr, queue_path=self.queue)),
            ("pane", lambda herdr: notify_planner_pane(self.action(), env, runner=herdr, queue_path=self.queue)),
            ("verdict", lambda herdr: self.verdict(env, herdr)),
        ):
            with self.subTest(boundary=label):
                herdr, errors = self.real_report(), io.StringIO()
                with redirect_stderr(errors):
                    self.assertFalse(call(herdr))
                self.assertEqual(herdr.prompts, [])
                self.assertEqual(len(herdr.gets), 1)
                self.assertIn("recipient_active_worker_binding", errors.getvalue())
                self.spawn.assert_not_called()
                self.assertEqual(self.queue_files(), [])
                self.assertFalse(self.diagnostics.exists())
        self.assertEqual(db.read_bytes(), before, "the ledger was only read")

    def test_queued_ping_for_a_tracked_worker_pane_is_dropped(self) -> None:
        env = {**self.env, "PITLOOP_DB_PATH": str(self.ledger((PANE, "active")))}
        self.seed("stale")
        herdr = self.real_report()
        with redirect_stderr(io.StringIO()):
            self.assertEqual(flush_pending_planner_pings(
                PANE, session=SESSION, queue_path=self.queue, env=env, runner=herdr, assume_idle=True), 0)
        self.assertEqual((herdr.prompts, self.entries()), ([], []))
        self.assertFalse(self.diagnostics.exists())

    def test_without_an_active_row_delivery_proceeds(self) -> None:
        for label, rows in (
            ("empty ledger", ()), ("closed row", ((PANE, "closed"),)),
            ("active row for another pane", (("w1:p9", "active"),)),
        ):
            with self.subTest(ledger=label):
                env = {**self.env, "PITLOOP_DB_PATH": str(self.ledger(*rows))}
                herdr = self.real_report()
                self.assertTrue(notify_planner_message("hi", env, runner=herdr))
                self.assertEqual(len(herdr.prompts), 1)
                (self.root / "ledger.db").unlink()
        herdr = self.real_report()  # no ledger file at all
        self.assertTrue(notify_planner_message("hi", {**self.env, "PITLOOP_DB_PATH": str(self.root / "none.db")},
                                               runner=herdr))
        self.assertEqual(len(herdr.prompts), 1)
        self.assertFalse(self.diagnostics.exists())


class UnverifiedRecipientTests(PlannerNotifyCase):
    """The recipient cannot be proven either way: nothing is sent now, the ping is kept for retry."""

    def scenarios(self) -> dict[str, FakeHerdr]:
        failing, timing_out = FakeHerdr(), FakeHerdr()
        failing.returncode = 1
        timing_out.raises = subprocess.TimeoutExpired(["herdr"], 5)
        empty, garbage, bare, no_agent, blank_agent = (FakeHerdr() for _ in range(5))
        empty.stdout, garbage.stdout, bare.stdout = "", "not json", "{}"
        return {
            "pane get fails": failing, "pane get times out": timing_out, "empty output": empty,
            "invalid json": garbage, "no pane in report": bare, "no agent identity": no_agent_report(),
            "blank agent": FakeHerdr(agent="  "),
        }

    def test_ping_is_kept_and_the_diagnostic_is_recorded(self) -> None:
        for name, herdr in self.scenarios().items():
            for label, call in (
                ("message", lambda herdr: notify_planner_message("hi", self.env, runner=herdr, queue_path=self.queue)),
                ("pane", lambda herdr: notify_planner_pane(
                    self.action(), self.env, runner=herdr, queue_path=self.queue)),
                ("verdict", lambda herdr: self.verdict(self.env, herdr)),
            ):
                with self.subTest(scenario=name, boundary=label):
                    self.queue.unlink(missing_ok=True)
                    self.diagnostics.unlink(missing_ok=True)
                    herdr.calls.clear(), herdr.gets.clear(), herdr.prompts.clear()
                    errors = io.StringIO()
                    with redirect_stderr(errors):
                        self.assertFalse(call(herdr))
                    self.assertEqual(herdr.prompts, [], "nothing is typed")
                    self.assertIn("unverified", errors.getvalue())
                    self.assertEqual(self.diagnostic_kinds(), ["planner_recipient_unverified"])
                    kept = self.entries()
                    self.assertEqual([(e["pane_id"], e["session"]) for e in kept], [(PANE, SESSION)])
                    self.spawn.assert_not_called()  # an injected runner never starts a real flusher

    def test_without_an_explicit_queue_an_injected_runner_writes_no_queue(self) -> None:
        herdr = FakeFailing()
        with mock.patch.object(hooks, "enqueue_pending_planner_ping") as enqueue, redirect_stderr(io.StringIO()):
            self.assertFalse(notify_planner_message("hi", self.env, runner=herdr))
        enqueue.assert_not_called()
        self.assertEqual(self.diagnostic_kinds(), ["planner_recipient_unverified"])

    def test_an_explicit_state_path_selects_the_queue(self) -> None:
        env = {**self.env, "PITLOOP_STATE_PATH": str(self.root / "state" / "state.json")}
        with redirect_stderr(io.StringIO()):
            self.assertFalse(notify_planner_message("hi", env, runner=FakeFailing()))
        queue = self.root / "state" / "pending-planner-pings.json"
        self.assertEqual(len(json.loads(queue.read_text())), 1)

    def test_a_real_runner_spawns_the_bounded_flusher_once(self) -> None:
        env = {**self.env, "PITLOOP_STATE_PATH": str(self.root / "state" / "state.json")}
        queue = self.root / "state" / "pending-planner-pings.json"
        with mock.patch.object(hooks.subprocess, "run", FakeFailing()), redirect_stderr(io.StringIO()):
            self.assertFalse(notify_planner_message("hi", env))
        self.spawn.assert_called_once_with(PANE, SESSION, queue, env)

    def test_flush_keeps_entries_and_verifies_each_pane_once(self) -> None:
        self.seed("first")
        self.seed("second")
        herdr = FakeFailing()
        with redirect_stderr(io.StringIO()):
            self.assertEqual(flush_pending_planner_pings(
                PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=herdr, assume_idle=True), 0)
        self.assertEqual(len(herdr.gets), 1, "one verdict per (pane, session) across the flush")
        self.assertEqual(sorted(e["message"] for e in self.entries()), ["first", "second"])
        self.assertEqual(self.diagnostic_kinds(), ["planner_recipient_unverified"])
        self.spawn.assert_not_called()

    def test_a_later_flush_delivers_once_the_recipient_can_be_verified(self) -> None:
        self.seed("retry me")
        with redirect_stderr(io.StringIO()):
            flush_pending_planner_pings(
                PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=FakeFailing(), assume_idle=True)
        good = FakeHerdr()
        self.assertEqual(flush_pending_planner_pings(
            PANE, session=SESSION, queue_path=self.queue, env=self.env, runner=good, assume_idle=True), 1)
        self.assertEqual(len(good.prompts), 1)
        self.assertEqual(self.entries(), [])

    def test_an_expected_field_missing_from_the_report_is_unverified_not_refused(self) -> None:
        herdr = FakeHerdr()
        with redirect_stderr(io.StringIO()):
            self.assertFalse(notify_planner_message(
                "hi", self.env, runner=herdr, expected_recipient={"terminal_id": "t-1"}, queue_path=self.queue))
        self.assertEqual(herdr.prompts, [])
        self.assertEqual(self.diagnostic_kinds(), ["planner_recipient_unverified"])
        self.assertEqual(len(self.entries()), 1)


def no_agent_report() -> FakeHerdr:
    return FakeHerdr(agent=None)


class FakeFailing(FakeHerdr):
    def __init__(self) -> None:
        super().__init__()
        self.returncode = 1


if __name__ == "__main__":
    unittest.main()
