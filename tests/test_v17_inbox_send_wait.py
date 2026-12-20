"""Rev 5 named planner inbox: `inbox send`, read-only `inbox wait`, and `inbox pull --mark-read`.

Real `pitloop` subprocesses share one SQLite file in a per-test directory. HOME, config and data
paths are isolated (default config: background delegation disabled). Trap `herdr`/`tmux` executables
on PATH prove that no prompt is ever typed. Clock-dependent checks use an injected clock.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest import mock

from ocx.delegate_jobs import (
    NAMED_INBOX_ENDPOINT, NAMED_INBOX_GENERATION, NAMED_INBOX_PROJECT, NAMED_INBOX_SESSION, NAMED_INBOX_TTL_SEC,
    DelegationJobs, PlannerInbox, count_pending_named_read_only, named_inbox_recipient, wait_named_inbox,
)
from ocx.hooks import push_planner_delivery
from ocx.schema import OcxConfig
from tests._isolation import IsolatedTestCase

SRC = Path(__file__).resolve().parents[1] / "src"
NOTHING = "inbox: nothing to pull"
TABLES = ("planner_delivery_queue", "planner_delivery_events", "planner_delivery_claim_attempts",
          "planner_delivery_actions")
ACTED_MEANS_READ = "means the recipient read it, not that the task is done"


def setUpModule() -> None:
    """An outer planner-notify disable must not block these isolated inbox tests (restored at the end)."""
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    for name in ("OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_DISABLE_PLANNER_NOTIFY"):
        os.environ.pop(name, None)


class NamedInboxCase(IsolatedTestCase):
    def setUp(self) -> None:
        self.root = self.isolation.root / "v17"
        (self.root / "bin").mkdir(parents=True)
        self.db = self.root / "ocx.db"
        self.trap = self.root / "typed-prompts.log"
        for name in ("herdr", "tmux"):
            trap = self.root / "bin" / name
            trap.write_text(f"#!/bin/sh\necho \"{name} $*\" >> {shlex.quote(str(self.trap))}\nexit 97\n",
                            encoding="utf-8")
            trap.chmod(0o755)
        env = dict(os.environ)
        for name in ("PYTHONSTARTUP", "PITLOOP_PROFILE", "PITLOOP_DB_PATH", "OCX_DB_PATH"):
            env.pop(name, None)
        env.update(PATH=f"{self.root / 'bin'}{os.pathsep}{env.get('PATH', '')}", PYTHONPATH=str(SRC))
        self.env = env

    # -- helpers -------------------------------------------------------------------------------
    def argv(self, *arguments: str, db: bool = True) -> list[str]:
        return [sys.executable, "-m", "pitloop", "inbox", *arguments, *(["--db", str(self.db)] if db else [])]

    def pitloop(self, *arguments: str, db: bool = True, env: dict | None = None,
                timeout: float = 60) -> subprocess.CompletedProcess:
        return subprocess.run(self.argv(*arguments, db=db), capture_output=True, text=True, cwd=self.root,
                              env=self.env if env is None else env, timeout=timeout, stdin=subprocess.DEVNULL)

    def send(self, to: str, message: str, priority: str = "routine", **keywords) -> dict:
        done = self.pitloop("send", "--to", to, "--message", message, "--priority", priority, "--json", **keywords)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def follow(self, command_line: str, env: dict | None = None) -> subprocess.CompletedProcess:
        """Run the exact command that `wait` printed (its `pitloop` entry point runs as `-m pitloop`)."""
        argv = shlex.split(command_line)
        self.assertEqual(argv[0], "pitloop")
        return subprocess.run([sys.executable, "-m", "pitloop", *argv[1:]], capture_output=True, text=True,
                              cwd=self.root, env=self.env if env is None else env, timeout=60,
                              stdin=subprocess.DEVNULL)

    def expected_pull(self, name: str, *, db: Path | None = None) -> str:
        command = ["pitloop", "inbox", "pull", "--project", NAMED_INBOX_PROJECT, "--endpoint", NAMED_INBOX_ENDPOINT,
                   "--session", NAMED_INBOX_SESSION, "--pane", name, "--generation", str(NAMED_INBOX_GENERATION),
                   "--mark-read"]
        return shlex.join(command + (["--db", str(db)] if db is not None else []))

    def rows(self, sql: str, parameters: tuple = ()) -> list[dict]:
        with closing(sqlite3.connect(f"{self.db.resolve().as_uri()}?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(sql, parameters)]

    def counts(self) -> dict[str, int]:
        return {table: self.rows(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"] for table in TABLES}

    def snapshot(self) -> dict:
        stat = self.db.stat()
        return {"sha256": hashlib.sha256(self.db.read_bytes()).hexdigest(), "mtime_ns": stat.st_mtime_ns,
                "size": stat.st_size, "wal": Path(f"{self.db}-wal").exists(), "shm": Path(f"{self.db}-shm").exists()}

    def assert_unclaimed(self) -> None:
        for row in self.rows("SELECT * FROM planner_delivery_queue"):
            self.assertEqual((row["status"], row["attempts"], row["claim_token"]), ("pending", 0, None))
        self.assertEqual(self.counts()["planner_delivery_claim_attempts"], 0)

    def assert_no_prompt_typed(self) -> None:
        self.assertFalse(self.trap.exists(), self.trap.read_text() if self.trap.exists() else "")

    def inbox(self, now: float | None = None) -> PlannerInbox:
        return PlannerInbox(self.db, profile="", now_fn=time.time if now is None else (lambda: now))


class SendThenWaitTest(NamedInboxCase):
    """Acceptance 1: `send` and `wait` in different processes; `wait` claims nothing."""

    def test_send_first_then_wait_reports_count_and_exact_pull_command(self) -> None:
        sent = self.send("planner-a", "please review the plan")
        self.assertTrue(sent["created"])
        started = time.monotonic()
        done = self.pitloop("wait", "--as", "planner-a", "--timeout", "30", timeout=20)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines(), [
            "1 pending message(s) for planner-a",
            f'Repeat this command until it prints "{NOTHING}":',
            self.expected_pull("planner-a", db=self.db),
        ])
        self.assert_unclaimed()

    def test_wait_json_reports_the_same_command(self) -> None:
        self.send("planner-a", "hello")
        done = self.pitloop("wait", "--as", "planner-a", "--timeout", "30", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {
            "ok": True, "operation": "wait", "timed_out": False, "pending": 1, "recipient": "planner-a",
            "pull_command": self.expected_pull("planner-a", db=self.db),
            "instruction": f'Repeat pull_command until it prints "{NOTHING}".',
        })
        self.assert_unclaimed()

    def test_wait_started_first_wakes_on_a_later_send(self) -> None:
        waiter = subprocess.Popen(self.argv("wait", "--as", "planner-a", "--timeout", "60"), cwd=self.root,
                                  env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: waiter.poll() is None and (waiter.kill(), waiter.wait()))
        time.sleep(1.5)
        self.assertIsNone(waiter.poll(), "wait must keep waiting while there is no mail")
        self.send("planner-a", "late mail")
        sent_at = time.monotonic()
        stdout, stderr = waiter.communicate(timeout=20)
        self.assertLess(time.monotonic() - sent_at, 10)
        self.assertEqual(waiter.returncode, 0, stderr)
        self.assertEqual(stdout.splitlines()[0], "1 pending message(s) for planner-a")
        self.assertEqual(stdout.splitlines()[-1], self.expected_pull("planner-a", db=self.db))
        self.assert_unclaimed()

    def test_default_database_command_has_no_db_flag_and_works(self) -> None:
        sent = self.pitloop("send", "--to", "planner-a", "--message", "default db", db=False)
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertFalse(self.db.exists())
        done = self.pitloop("wait", "--as", "planner-a", "--timeout", "30", db=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        command = done.stdout.splitlines()[-1]
        self.assertEqual(command, self.expected_pull("planner-a"))
        pulled = self.follow(command)
        self.assertEqual(pulled.returncode, 0, pulled.stderr)
        self.assertIn("default db", pulled.stdout)
        self.assertEqual(self.follow(command).stdout.strip(), NOTHING)


class WaitTimeoutTest(NamedInboxCase):
    """Acceptance 2: a timed-out `wait` exits 0 with `no mail` and writes nothing."""

    def assert_no_mail(self, *extra: str) -> None:
        started = time.monotonic()
        done = self.pitloop("wait", "--as", "planner-a", "--timeout", "1.2", *extra)
        self.assertGreaterEqual(time.monotonic() - started, 1.2)
        self.assertEqual(done.returncode, 0, done.stderr)
        if extra:
            self.assertEqual(json.loads(done.stdout), {"ok": True, "operation": "wait", "timed_out": True,
                                                       "pending": 0, "recipient": "planner-a",
                                                       "message": "no mail"})
        else:
            self.assertEqual(done.stdout.strip(), "no mail")

    def test_missing_database_is_never_created(self) -> None:
        self.assert_no_mail()
        self.assert_no_mail("--json")
        for suffix in ("", "-wal", "-shm", "-journal"):
            self.assertFalse(Path(f"{self.db}{suffix}").exists(), suffix)
        self.assertEqual(list(self.root.glob("ocx.db*")), [])

    def test_existing_database_is_left_byte_for_byte_unchanged(self) -> None:
        self.inbox()  # an empty queue
        before, counts = self.snapshot(), self.counts()
        self.assert_no_mail()
        self.assertEqual((self.snapshot(), self.counts()), (before, counts))

        self.send("planner-b", "for someone else")
        PlannerInbox(self.db, profile="", now_fn=lambda: time.time() - 3600).enqueue(
            **named_inbox_recipient("planner-a"), event_id="ev-old", request_id="req-old", message="stale",
            ttl_sec=60, allow_named_inbox=True)
        before, counts = self.snapshot(), self.counts()
        self.assertEqual(counts["planner_delivery_queue"], 2)
        self.assertFalse(before["wal"] or before["shm"])
        time.sleep(0.05)  # a write during the wait would show as a new mtime
        self.assert_no_mail()
        self.assert_no_mail("--json")
        self.assertEqual((self.snapshot(), self.counts()), (before, counts))
        statuses = {row["recipient_pane"]: row["status"] for row in self.rows("SELECT * FROM planner_delivery_queue")}
        self.assertEqual(statuses, {"planner-a": "pending", "planner-b": "pending"})  # expiry is never persisted

    def test_read_only_counter_never_writes_a_wal_mode_ledger(self) -> None:
        self.send("planner-a", "in a WAL ledger")
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.assertEqual(count_pending_named_read_only(self.db, recipient_name="planner-a", profile=""), 1)
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)
        wal = Path(f"{self.db}-wal")
        self.assertTrue(not wal.exists() or wal.stat().st_size == 0)

    def test_counter_handles_a_database_without_inbox_tables(self) -> None:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("CREATE TABLE unrelated (id INTEGER)")
            connection.commit()
        before = self.db.read_bytes()
        self.assertEqual(count_pending_named_read_only(self.db, recipient_name="planner-a", profile=""), 0)
        self.assertEqual(self.db.read_bytes(), before)

    def test_waiter_polls_until_deadline_with_bounded_sleeps(self) -> None:
        clock = [100.0]
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        pending = wait_named_inbox(self.db, recipient_name="planner-a", timeout=2.5, poll_interval=1.0, profile="",
                                   monotonic_fn=lambda: clock[0], sleep_fn=sleep)
        self.assertEqual(pending, 0)
        self.assertEqual(sleeps, [1.0, 1.0, 0.5])
        self.assertFalse(self.db.exists())

    def test_waiter_returns_at_once_when_mail_is_pending(self) -> None:
        self.send("planner-a", "ready")
        sleeps: list[float] = []
        self.assertEqual(wait_named_inbox(self.db, recipient_name="planner-a", timeout=5, profile="",
                                          sleep_fn=sleeps.append), 1)
        self.assertEqual(sleeps, [])


class BusyRecipientTest(NamedInboxCase):
    """Acceptance 3: three sends type nothing; following `wait`'s text pulls each once, by priority."""

    def test_three_sends_type_no_prompt_and_pull_in_priority_order(self) -> None:
        for priority in ("routine", "completion", "decision"):
            self.send("planner-a", f"{priority} message", priority)
        self.assert_no_prompt_typed()

        item = self.inbox().status()["items"][0]
        runner = mock.Mock(side_effect=AssertionError("no transport may run for a named row"))
        pushed = push_planner_delivery(
            item, item["message"], recipient_endpoint=NAMED_INBOX_ENDPOINT, recipient_session=NAMED_INBOX_SESSION,
            recipient_pane="planner-a", recipient_generation=NAMED_INBOX_GENERATION, input_state={"draft": ""},
            runner=runner, env={})
        self.assertEqual((pushed["reason"], pushed["sent"]), ("endpoint_routing_unsupported", False))
        runner.assert_not_called()

        done = self.pitloop("wait", "--as", "planner-a", "--timeout", "30")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.splitlines()
        self.assertEqual(lines[0], "3 pending message(s) for planner-a")
        self.assertIn(f'until it prints "{NOTHING}"', lines[1])
        command = lines[2]
        self.assert_unclaimed()

        outputs = []
        for _ in range(6):
            pulled = self.follow(command)
            self.assertEqual(pulled.returncode, 0, pulled.stderr)
            outputs.append(pulled.stdout)
            if NOTHING in pulled.stdout:
                break
        self.assertEqual(len(outputs), 4)
        self.assertEqual(outputs[-1].strip(), NOTHING)
        pulled_priorities = [re.match(r"delivery \d+ \((\w+)\)", text).group(1) for text in outputs[:3]]
        self.assertEqual(pulled_priorities, ["decision", "completion", "routine"])
        self.assertEqual([text.splitlines()[1] for text in outputs[:3]],
                         ["decision message", "completion message", "routine message"])
        self.assert_no_prompt_typed()
        self.assertEqual({row["status"] for row in self.rows("SELECT status FROM planner_delivery_queue")}, {"acted"})
        self.assertEqual(self.counts()["planner_delivery_claim_attempts"], 3)


class MarkReadStatusTest(NamedInboxCase):
    """Acceptance 4: `pull --mark-read` settles the item; it stays settled after the lease lapses."""

    def test_sender_status_shows_receipt_and_stays_settled_after_lease_lapse(self) -> None:
        self.send("planner-a", "read me")
        waited = self.pitloop("wait", "--as", "planner-a", "--timeout", "30")
        self.assertEqual(waited.returncode, 0, waited.stderr)
        pulled = self.follow(waited.stdout.splitlines()[-1])
        self.assertEqual(pulled.returncode, 0, pulled.stderr)
        self.assertIn("read me", pulled.stdout)

        text = self.pitloop("status")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("inbox: 0 outstanding of 1", text.stdout)
        self.assertRegex(text.stdout, r"acted \(action_recorded\) age \d+s")
        self.assertNotIn("needs reconciliation", text.stdout)

        status = self.pitloop("status", "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        report = json.loads(status.stdout)
        self.assertEqual(report["outstanding"], 0)
        item = report["items"][0]
        self.assert_settled(item, min_age=0)
        self.assertNotIn("claim_token", item)

        created = item["created_at"]
        later = self.inbox(now=created + 600)
        report = later.status()
        self.assertEqual(report["outstanding"], 0)
        self.assert_settled(report["items"][0], min_age=600)
        reconciled = later.reconcile()
        self.assertEqual(reconciled["counts"]["ambiguous"], 0)
        self.assertEqual(reconciled["counts"]["closed"], 1)
        settled = later.status()["items"][0]
        self.assert_settled(settled, min_age=600)
        self.assertIsNotNone(settled["claim_attempts"][0]["reconciled_at"])
        self.assertEqual(settled["claim_attempts"][0]["reason"], "lease_closed_after_outcome")
        self.assertEqual(later.reconcile()["changes"], [])

    def assert_settled(self, item: dict, *, min_age: float) -> None:
        self.assertEqual((item["status"], item["reason"]), ("acted", "action_recorded"))
        self.assertFalse(item["outstanding"])
        self.assertFalse(item["needs_reconciliation"])
        self.assertIsNotNone(item["delivered_at"])
        self.assertIsNotNone(item["claim_attempts"][0]["receipt_confirmed_at"])
        self.assertEqual((item["action"]["credit_awarded"], item["action"]["credit_source"]), (0, "ungraded"))
        self.assertGreaterEqual(item["age_sec"], min_age)

    def test_plain_pull_and_confirm_receipt_are_unchanged(self) -> None:
        self.send("planner-a", "one")
        self.send("planner-a", "two")
        pull = ["pull", "--project", "inbox", "--endpoint", "named", "--session", "named", "--pane", "planner-a",
                "--generation", "1", "--json"]
        plain = json.loads(self.pitloop(*pull).stdout)
        self.assertEqual(set(plain), {"ok", "operation", "item"})
        self.assertEqual(plain["item"]["status"], "claimed")
        confirmed = json.loads(self.pitloop(*pull, "--confirm-receipt").stdout)
        self.assertEqual(set(confirmed), {"ok", "operation", "item", "receipt"})
        self.assertEqual(confirmed["receipt"]["status"], "receipt_confirmed")
        self.assertEqual(self.counts()["planner_delivery_actions"], 0)


class NamedMailRulesTest(NamedInboxCase):
    """TTL, the narrow intake exemption, the notify switch, help text and input validation."""

    def test_named_mail_lives_seven_days(self) -> None:
        sent = self.send("planner-a", "keep me")
        self.assertEqual(NAMED_INBOX_TTL_SEC, 604800.0)
        self.assertAlmostEqual(sent["expires_at"] - sent["created_at"], 604800.0, delta=1e-3)
        two_hours = sent["created_at"] + 7200
        self.assertEqual(self.inbox(now=two_hours).status()["items"][0]["status"], "pending")
        self.assertEqual(count_pending_named_read_only(self.db, recipient_name="planner-a", profile="",
                                                       now_fn=lambda: two_hours), 1)
        past = sent["expires_at"] + 1
        self.assertEqual(self.inbox(now=past).status()["items"][0]["status"], "expired")
        self.assertEqual(count_pending_named_read_only(self.db, recipient_name="planner-a", profile="",
                                                       now_fn=lambda: past), 0)

    def test_only_inbox_send_bypasses_disabled_intake(self) -> None:
        self.assertTrue(self.send("planner-a", "allowed")["created"])
        for address in (["--project", "demo", "--endpoint", "herdr:/tmp/x.sock", "--session", "main", "--pane",
                         "w1:p1", "--generation", "1"],
                        ["--project", "inbox", "--endpoint", "named", "--session", "named", "--pane",
                         "planner-a", "--generation", "1"]):
            with self.subTest(address=address):
                done = self.pitloop("enqueue", *address, "--event-id", "ev-1", "--request-id", "req-1",
                                    "--message", "no", "--json")
                self.assertEqual(done.returncode, 1)
                self.assertEqual(json.loads(done.stdout)["reason"], "background_delegation_disabled")

        with self.assertRaisesRegex(ValueError, "background_delegation_disabled"):
            DelegationJobs(self.db, profile="", config=OcxConfig()).submit_job(
                project="demo", request_key="r-1", payload={"x": 1}, owner_session="owner")

        inbox = PlannerInbox(self.db, profile="", config=OcxConfig())
        named = named_inbox_recipient("planner-a")
        for change in ({"project": "demo"}, {"recipient_endpoint": "herdr:/tmp/x.sock"},
                       {"recipient_session": "main"}, {"recipient_generation": 2}):
            with self.subTest(change=change):
                with self.assertRaisesRegex(ValueError, "background_delegation_disabled"):
                    inbox.enqueue(**(named | change), event_id=f"ev-{change}", request_id="req-x", message="no",
                                  allow_named_inbox=True)
        with self.assertRaisesRegex(ValueError, "background_delegation_disabled"):
            inbox.enqueue(**named, event_id="ev-flagless", request_id="req-y", message="no")
        self.assertEqual(len(self.rows("SELECT * FROM planner_delivery_queue")), 1)

    def test_disabled_planner_notify_refuses_send_without_creating_the_database(self) -> None:
        for name in ("PITLOOP_DISABLE_PLANNER_NOTIFY", "OCX_DISABLE_PLANNER_NOTIFY"):
            with self.subTest(name=name):
                done = self.pitloop("send", "--to", "planner-a", "--message", "hi", "--json",
                                    env=self.env | {name: "1"})
                self.assertEqual(done.returncode, 1)
                self.assertEqual(json.loads(done.stdout)["reason"], "planner_notify_disabled")
                self.assertFalse(self.db.exists())

    def test_help_says_acted_means_read_not_done(self) -> None:
        for action in ("send", "status"):
            with self.subTest(action=action):
                done = self.pitloop(action, "--help", db=False)
                self.assertEqual(done.returncode, 0, done.stderr)
                text = " ".join(done.stdout.split())
                self.assertIn("'acted'", text)
                self.assertIn(ACTED_MEANS_READ, text)
                self.assertIn("named mail", text)
        self.assertIn("--mark-read", self.pitloop("pull", "--help", db=False).stdout)
        self.assertIn("no mail", " ".join(self.pitloop("wait", "--help", db=False).stdout.split()))

    def test_invalid_input_is_refused_cleanly(self) -> None:
        cases = [
            ("send", "--to", "", "--message", "hi"), ("send", "--to", " planner-a", "--message", "hi"),
            ("send", "--to", "planner-a ", "--message", "hi"),
            ("wait", "--as", ""), ("wait", "--as", " planner-a"), ("wait", "--as", "planner-a\t"),
            ("wait", "--as", "planner-a", "--timeout", "0"), ("wait", "--as", "planner-a", "--timeout", "-5"),
            ("wait", "--as", "planner-a", "--timeout", "nan"), ("wait", "--as", "planner-a", "--timeout", "inf"),
        ]
        for arguments in cases:
            with self.subTest(arguments=arguments):
                done = self.pitloop(*arguments, "--json")
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertEqual(json.loads(done.stdout)["ok"], False)
                self.assertFalse(self.db.exists())
        for message in ("", "   "):
            with self.subTest(message=message):
                done = self.pitloop("send", "--to", "planner-a", "--message", message, "--json")
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertEqual(json.loads(done.stdout)["ok"], False)
        self.assertEqual(self.counts()["planner_delivery_queue"], 0)

    def test_library_validation(self) -> None:
        for name in ("", " a", "a ", None, 3):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "ambiguous_recipient_binding"):
                    named_inbox_recipient(name)  # type: ignore[arg-type]
                with self.assertRaisesRegex(ValueError, "ambiguous_recipient_binding"):
                    count_pending_named_read_only(self.db, recipient_name=name, profile="")  # type: ignore[arg-type]
        for timeout in (0, -1, float("nan"), float("inf"), "5"):
            with self.subTest(timeout=timeout):
                with self.assertRaisesRegex(ValueError, "timeout"):
                    wait_named_inbox(self.db, recipient_name="a", timeout=timeout, profile="")  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "poll_interval"):
            wait_named_inbox(self.db, recipient_name="a", poll_interval=0, profile="")
        self.assertFalse(self.db.exists())


if __name__ == "__main__":
    unittest.main()
