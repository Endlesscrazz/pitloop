"""16-C P4c: offline CP05-CP07 proof through a disposable Python MCP stdio client.

Every server here is a real `pitloop mcp` subprocess speaking JSON-RPC over stdio, sharing one SQLite
file. Nothing reaches Herdr or a live model: the read-only worker for job A is a fake `claude`
executable on PATH that holds on a file barrier. The independent evaluator lives in this test
process, keeps the expected answer and nonce to itself, and is the only party that grades and
awards credit. No branch names appear here (condition T1).
"""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import random
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock
import uuid

from ocx.config import load_config
from ocx.delegate_jobs import DelegationJobs, DeliveryRefused, PlannerInbox
from ocx.schema import OcxConfig
from tests._isolation import IsolatedTestCase

SRC = Path(__file__).resolve().parents[1] / "src"
ENABLED = OcxConfig(background_delegation_enabled=True)
PROJECT = "demo"
PLANNER = {"project": PROJECT, "recipient_endpoint": "herdr:/tmp/herdr-a.sock", "recipient_session": "main",
           "recipient_pane": "w1:p2", "recipient_generation": 2}
IDENTITY = {"task_id": "task-1", "attempt_id": 2, "contract_fingerprint": "fp-2"}
HOLD_LIMIT_SEC = 60  # the fake worker never holds longer than this, even if a test fails

# The fake read-only harness: proves A started, then holds until the test releases it.
FAKE_WORKER = r'''#!{python}
import os, sys, time
from pathlib import Path
barrier = Path({barrier!r})
(barrier / "started").write_text(str(os.getpid()))
deadline = time.time() + {hold}
while not (barrier / "release").exists() and time.time() < deadline:
    time.sleep(0.05)
(barrier / "finished").write_text(repr(time.time()))
print("A: read-only research summary")
'''

# The disposable planner client. It runs one MCP stdio server, starts job A as the coordinator,
# then pulls the inbox on loop return and on a bounded idle timer. It never sees the expected answer.
CLIENT = r'''
import json, subprocess, sys, threading, time
plan = json.load(open(sys.argv[1]))
def log(event, **fields):
    with open(plan["log"], "a") as handle:
        handle.write(json.dumps({"event": event, "t": time.time(), **fields}) + "\n")
server = subprocess.Popen(plan["server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=open(plan["server_log"], "ab"), env=plan["env"])
replies, ready = {}, threading.Condition()
def read():
    for line in server.stdout:
        message = json.loads(line)
        with ready:
            replies[message.get("id")] = message
            ready.notify_all()
threading.Thread(target=read, daemon=True).start()
ids = iter(range(1, 1 << 30))
def send(method, params):
    request_id = next(ids)
    frame = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    server.stdin.write((json.dumps(frame) + "\n").encode())
    server.stdin.flush()
    return request_id
def wait(request_id, timeout):
    deadline = time.time() + timeout
    with ready:
        while request_id not in replies:
            if deadline - time.time() <= 0:
                return None
            ready.wait(deadline - time.time())
        return replies.pop(request_id)
def tool(name, arguments):
    return send("tools/call", {"name": name, "arguments": arguments})
def body(reply):
    result = reply["result"]
    return json.loads(result["content"][0]["text"]), result["isError"]
def call(name, arguments):
    return body(wait(tool(name, arguments), plan["call_timeout"]))

wait(send("initialize", {"protocolVersion": "2024-11-05"}), plan["call_timeout"])
binding = plan["binding"]
started = time.time()
delegate_id = tool("pitloop_delegate", plan["delegate"])
job_id = None
if plan["mode"] == "background":
    payload, is_error = body(wait(delegate_id, plan["call_timeout"]))
    job_id = payload.get("job_id")
    log("delegate_returned", elapsed=time.time() - started, job_id=job_id, state=payload.get("state"),
        is_error=is_error)
else:
    log("delegate_sent")  # synchronous: its reply comes only when the worker ends
log("loop_returned")
item, deadline = None, time.time() + plan["pull_window"]
while item is None and time.time() < deadline:
    request_id = tool("pitloop_planner_delivery", {"operation": "claim", **binding, "lease_ttl": 60})
    reply = wait(request_id, plan["call_timeout"])
    if reply is None:
        log("pull_stalled", waited=plan["call_timeout"])
        reply = wait(request_id, max(0.0, deadline - time.time()))
        if reply is None:
            break
    payload, is_error = body(reply)
    item = payload.get("item")
    log("pulled", found=item is not None, is_error=is_error)
    if item is None:
        time.sleep(plan["idle_sec"])  # idle timer
if item is not None:
    fence = {"delivery_id": item["delivery_id"], "claim_token": item["claim_token"],
             "request_id": item["request_id"], "task_id": item["task_id"], "attempt_id": item["attempt_id"],
             "contract_fingerprint": item["contract_fingerprint"], **binding}
    call("pitloop_planner_delivery", {"operation": "confirm_receipt", **fence})
    call("pitloop_planner_delivery", {"operation": "ack", **fence})
    question = json.loads(item["message"])
    current = question["current"]
    matches = [r for r in question["receipts"]
               if r["attempt_id"] == current["attempt_id"] and r["commit"] == current["commit"]]
    others = [r for r in question["receipts"] if r not in matches]
    chosen = (others if plan.get("answer") == "wrong" else matches)[0]
    reason = f"attempt {chosen['attempt_id']} and commit {chosen['commit']} match the current attempt and commit"
    payload, is_error = call("pitloop_planner_delivery", {
        "operation": "action", **fence, "action_payload": {"choice": chosen["receipt_id"], "reason": reason}})
    log("acted", choice=chosen["receipt_id"], is_error=is_error, duplicate=payload.get("action", {}).get("duplicate"))
if job_id is not None:
    final, until = None, time.time() + plan["finish_window"]
    while time.time() < until:
        final, _ = call("pitloop_delegate_status", {"job_id": job_id})
        if final.get("state") not in ("queued", "running"):
            break
        time.sleep(plan["idle_sec"])
    log("job_final", state=(final or {}).get("state"), summary=((final or {}).get("result") or {}).get("summary"))
else:
    reply = wait(delegate_id, plan["finish_window"])
    payload = body(reply)[0] if reply is not None else {}
    log("delegate_returned", elapsed=time.time() - started, summary=payload.get("summary"))
server.stdin.close()
server.wait(timeout=15)
log("done")
'''


def setUpModule() -> None:
    """Isolated temp-DB inbox tests must not be blocked by an outer planner-notify disable.

    Both disable names are removed for this module only and restored when it ends.
    """
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    for name in ("OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_DISABLE_PLANNER_NOTIFY"):
        os.environ.pop(name, None)


class StdioServer:
    """A minimal MCP stdio client bound to one real `pitloop mcp` subprocess."""

    def __init__(self, argv: list[str], env: dict[str, str], stderr_path: Path):
        self._stderr = open(stderr_path, "ab")
        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=self._stderr, env=env)
        self._next = 0
        self._lock = threading.Lock()
        self.rpc("initialize", {"protocolVersion": "2024-11-05"})

    def rpc(self, method: str, params: dict | None = None) -> dict:
        with self._lock:
            self._next += 1
            frame = {"jsonrpc": "2.0", "id": self._next, "method": method, "params": params or {}}
            self.process.stdin.write((json.dumps(frame) + "\n").encode())
            self.process.stdin.flush()
            reply = json.loads(self.process.stdout.readline())
        if reply.get("id") != frame["id"]:
            raise AssertionError(f"unexpected reply {reply}")
        return reply

    def call_raw(self, name: str, arguments: dict) -> tuple[str, bool]:
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})["result"]
        return result["content"][0]["text"], result["isError"]

    def call(self, name: str, arguments: dict) -> tuple[dict, bool]:
        text, is_error = self.call_raw(name, arguments)
        return json.loads(text), is_error

    def inbox(self, operation: str, **arguments) -> tuple[dict, bool]:
        return self.call("pitloop_planner_delivery", {"operation": operation, **arguments})

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdout.close()
        self._stderr.close()

    def crash(self) -> None:
        """Kill the server without a clean shutdown (a restart)."""
        self.process.kill()
        self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()
        self._stderr.close()


class Evaluator:
    """The independent evaluator: sends B, keeps the answer and nonce, and alone grades."""

    def __init__(self, db: Path):
        self.db = db
        self.inbox = PlannerInbox(db, profile="", config=ENABLED)
        self.expected: dict[str, str] = {}
        self.nonces: dict[str, str] = {}
        self.requests: list[str] = []

    def send_b(self, *, recipient=PLANNER, identity=IDENTITY, ttl_sec: float = 600, **extra) -> dict:
        nonce = uuid.uuid4().hex
        key = f"b-{nonce[:8]}"
        commit = uuid.uuid4().hex[:12]
        current = {"attempt_id": identity["attempt_id"], "commit": commit}
        match = {"receipt_id": f"rcpt-{uuid.uuid4().hex[:10]}", **current}
        # The decoy names the current commit but the previous attempt: it matches only one of the two.
        decoy = {"receipt_id": f"rcpt-{uuid.uuid4().hex[:10]}", "attempt_id": identity["attempt_id"] - 1,
                 "commit": commit}
        receipts = [match, decoy]
        random.shuffle(receipts)
        message = json.dumps({"question": "Which receipt proves the current attempt at the current commit?",
                              "current": current, "receipts": receipts})
        self.expected[key], self.nonces[key] = match["receipt_id"], nonce
        self.requests.append(key)
        return self.inbox.enqueue(**recipient, **identity, event_id=f"evt-{nonce}", request_id=key, message=message,
                                  logical_request_key=key, ttl_sec=ttl_sec, **extra)

    def stored_action(self, key: str) -> dict | None:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT action_payload_json, action_at, credit_awarded FROM planner_delivery_actions "
                "WHERE logical_request_key=?", (key,)).fetchone()
        return None if row is None else dict(row)

    def grade(self, key: str, *, a_released_at: float | None = None) -> dict:
        """Grade from stored evidence; credit needs the right receipt before A released."""
        stored = self.stored_action(key)
        if stored is None or stored["action_at"] is None:
            try:
                self.inbox.record_evaluator_grade(project=PROJECT, logical_request_key=key, evaluator="evaluator",
                                                  correct=False)
            except DeliveryRefused as refused:
                return {"credited": False, "reason": refused.reason}
            raise AssertionError("an ungraded item without an action must be refused")
        choice = json.loads(stored["action_payload_json"]).get("choice")
        before_release = a_released_at is None or stored["action_at"] < a_released_at
        correct = choice == self.expected[key] and before_release
        graded = self.inbox.record_evaluator_grade(
            project=PROJECT, logical_request_key=key, evaluator="evaluator", correct=correct,
            verdict={"choice_ok": choice == self.expected[key], "before_a_release": before_release,
                     "nonce": self.nonces[key]})
        return {"credited": bool(graded["credit_awarded"]), "source": graded["credit_source"],
                "choice_ok": choice == self.expected[key], "before_a_release": before_release}

    def score(self) -> tuple[int, int]:
        """(credited, denominator): every request sent stays in the denominator, timeouts included."""
        credited = 0
        for key in self.requests:
            stored = self.stored_action(key)
            credited += int(bool(stored and stored["credit_awarded"]))
        return credited, len(self.requests)


class PlannerInboxProofCase(IsolatedTestCase):
    def setUp(self) -> None:
        self.root = self.isolation.root / "cp05"
        for name in ("bin", "barrier", "tmp", "logs"):
            (self.root / name).mkdir(parents=True)
        self.db = self.root / "ocx.db"
        self.config_path = self.root / "config.json"
        self.set_intake(True)
        fake = self.root / "bin" / "claude"
        fake.write_text(FAKE_WORKER.format(python=sys.executable, barrier=str(self.root / "barrier"),
                                           hold=HOLD_LIMIT_SEC), encoding="utf-8")
        fake.chmod(0o755)
        env = dict(os.environ)
        for name in ("PITLOOP_PROFILE", "OCX_DB_PATH", "PYTHONSTARTUP"):
            env.pop(name, None)
        env.update(PATH=f"{self.root / 'bin'}{os.pathsep}{env.get('PATH', '')}", PYTHONPATH=str(SRC),
                   OCX_CONFIG_PATH=str(self.config_path), TMPDIR=str(self.root / "tmp"))
        self.env = env
        self.server_argv = [sys.executable, "-m", "pitloop", "--db", str(self.db), "mcp"]
        self.evaluator = Evaluator(self.db)
        self.addCleanup(self.release_a)  # a failing test never leaves a held worker behind

    # -- helpers -------------------------------------------------------------------------------
    def set_intake(self, enabled: bool) -> None:
        self.config_path.write_text(json.dumps({"defaults": {"background_delegation_enabled": enabled}}),
                                    encoding="utf-8")

    def server(self) -> StdioServer:
        server = StdioServer(self.server_argv, self.env, self.root / "logs" / "servers.err")
        self.addCleanup(server.close)
        return server

    def release_a(self) -> float:
        released = time.time()
        (self.root / "barrier" / "release").write_text(repr(released), encoding="utf-8")
        return released

    def wait_for(self, predicate, timeout: float, what: str):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.05)
        self.fail(f"timed out waiting for {what}")

    def cli(self, *arguments: str) -> tuple[int, dict]:
        done = subprocess.run([sys.executable, "-m", "pitloop", "--db", str(self.db), "inbox", *arguments, "--json"],
                              capture_output=True, text=True, env=self.env, timeout=60, stdin=subprocess.DEVNULL)
        return done.returncode, json.loads(done.stdout)

    def fence(self, item: dict, recipient=PLANNER) -> dict:
        return {"delivery_id": item["delivery_id"], "claim_token": item["claim_token"], "request_id": item["request_id"],
                **{name: item[name] for name in IDENTITY}, **recipient}

    def rows(self, sql: str, parameters: tuple = ()) -> list[dict]:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(sql, parameters)]

    def run_client(self, mode: str, **overrides) -> tuple[subprocess.Popen, Path]:
        log = self.root / "logs" / f"client-{mode}.jsonl"
        plan = {"mode": mode, "server": self.server_argv, "env": self.env, "binding": PLANNER, "log": str(log),
                "server_log": str(self.root / "logs" / f"client-{mode}-server.err"),
                "delegate": {"task_class": "research", "prompt": "Summarise the read-only notes.", "project": PROJECT,
                             "cwd": str(self.root), "record": False,
                             **({"background": True, "request_key": "job-a", "owner_session": "coordinator"}
                                if mode == "background" else {})},
                "call_timeout": 2.0, "idle_sec": 0.2, "pull_window": 30.0, "finish_window": 30.0, **overrides}
        script = self.root / f"client-{mode}.py"  # disposable: written per test, deleted with the temp dir
        script.write_text(CLIENT, encoding="utf-8")
        plan_path = self.root / f"client-{mode}.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        process = subprocess.Popen([sys.executable, str(script), str(plan_path)], env=self.env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

        def finish() -> None:
            if process.poll() is None:
                try:
                    process.wait(timeout=40)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            process.stderr.close()
        self.addCleanup(finish)
        return process, log

    @staticmethod
    def events(log: Path) -> list[dict]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def event(self, log: Path, name: str, timeout: float) -> dict:
        return self.wait_for(lambda: next((e for e in self.events(log) if e["event"] == name), None),
                             timeout, f"client event {name}")

    def job_a(self) -> dict:
        job_id = self.rows("SELECT job_id FROM delegation_jobs WHERE request_key='job-a'")[0]["job_id"]
        return DelegationJobs(self.db, profile="", config=ENABLED).get_status(job_id)

    def claimed(self, server: StdioServer, recipient=PLANNER, **options) -> dict:
        payload, is_error = server.inbox("claim", **recipient, **options)
        self.assertFalse(is_error, payload)
        self.assertIsNotNone(payload["item"], "expected an item to claim")
        return payload["item"]

    def assertRefused(self, reason: str, reply: tuple[dict, bool]) -> None:
        payload, is_error = reply
        self.assertTrue(is_error, payload)
        self.assertEqual(payload.get("reason"), reason, payload)


class HeldJobProofTests(PlannerInboxProofCase):
    """CP06: B is answered while background job A is held; credit only from the outside evaluator."""

    def test_background_job_returns_at_once_and_b_is_answered_before_a_releases(self) -> None:
        client, log = self.run_client("background")
        returned = self.event(log, "delegate_returned", 20)
        self.assertFalse(returned["is_error"], returned)
        self.assertLess(returned["elapsed"], 5.0, "MCP must return the durable job_id without waiting")
        self.assertTrue(returned["job_id"].startswith("job:"))
        self.wait_for(lambda: (self.root / "barrier" / "started").exists(), 20, "worker A to start")
        held = self.job_a()
        self.assertEqual((held["state"], held["owner_session"]), ("running", "coordinator"))
        self.assertIsNotNone(held["worker_pid"])

        sent = self.evaluator.send_b()
        self.assertNotIn(self.evaluator.expected[sent["request_id"]], json.dumps(
            {k: v for k, v in sent.items() if k != "message"}))
        acted = self.event(log, "acted", 20)
        self.assertFalse(acted["is_error"], acted)
        # A is still held: the answer arrived before A released.
        self.assertFalse((self.root / "barrier" / "release").exists())
        self.assertFalse((self.root / "barrier" / "finished").exists())
        self.assertEqual(self.job_a()["state"], "running")
        stored = self.evaluator.stored_action(sent["request_id"])
        self.assertEqual(stored["credit_awarded"], 0, "an action earns nothing until the evaluator grades it")
        verdict = self.evaluator.grade(sent["request_id"])
        self.assertEqual(verdict, {"credited": True, "source": "external_evaluator", "choice_ok": True,
                                   "before_a_release": True})

        released = self.release_a()
        final = self.event(log, "job_final", 30)
        self.assertEqual((final["state"], final["summary"]), ("succeeded", "A: read-only research summary"))
        self.event(log, "done", 30)
        self.assertEqual(client.wait(timeout=30), 0)
        job = self.job_a()
        self.assertLess(stored["action_at"], released)
        self.assertLess(stored["action_at"], job["finished_at"])
        self.assertFalse(job["slot_held"])
        pulls = [e for e in self.events(log) if e["event"] == "pulled"]
        self.assertGreaterEqual(len(pulls), 1)
        self.assertTrue(pulls[-1]["found"])
        self.assertEqual(self.evaluator.score(), (1, 1))

    def test_synchronous_baseline_stalls_and_an_independent_server_still_answers(self) -> None:
        client, log = self.run_client("sync", pull_window=40.0)
        self.event(log, "delegate_sent", 20)
        self.wait_for(lambda: (self.root / "barrier" / "started").exists(), 20, "worker A to start")
        sent = self.evaluator.send_b()
        stalled = self.event(log, "pull_stalled", 15)
        self.assertGreaterEqual(stalled["waited"], 2.0)

        # Control: an independent server over the same database answers at once.
        independent = self.server()
        started = time.time()
        self.assertEqual(independent.rpc("ping")["result"], {})
        status, is_error = independent.inbox("status", project=PROJECT)
        self.assertLess(time.time() - started, 5.0)
        self.assertFalse(is_error, status)
        self.assertEqual([(i["request_id"], i["status"]) for i in status["items"]], [(sent["request_id"], "pending")])
        self.assertIsNone(self.evaluator.stored_action(sent["request_id"]), "the stalled planner has not acted")

        released = self.release_a()
        acted = self.event(log, "acted", 30)
        self.assertGreater(acted["t"], released)
        self.event(log, "done", 30)
        self.assertEqual(client.wait(timeout=30), 0)
        returned = next(e for e in self.events(log) if e["event"] == "delegate_returned")
        self.assertEqual(returned["summary"], "A: read-only research summary")
        verdict = self.evaluator.grade(sent["request_id"], a_released_at=released)
        self.assertEqual((verdict["credited"], verdict["choice_ok"], verdict["before_a_release"]), (False, True, False))
        self.assertEqual(self.evaluator.score(), (0, 1))


class NegativeControlTests(PlannerInboxProofCase):
    """CP05/CP06 controls: none of these can earn useful-action credit."""

    def test_ping_receipt_and_ack_alone_earn_no_credit(self) -> None:
        server = self.server()
        sent = self.evaluator.send_b()
        self.assertEqual(server.rpc("ping")["result"], {})
        item = self.claimed(server)
        fence = self.fence(item)
        self.assertFalse(server.inbox("confirm_receipt", **fence)[1])
        ack, is_error = server.inbox("ack", **fence)
        self.assertFalse(is_error, ack)
        self.assertEqual((ack["action"]["credit_awarded"], ack["action"]["action_at"]), (0, None))
        self.assertEqual(self.evaluator.grade(sent["request_id"]), {"credited": False, "reason": "no_recorded_action"})
        self.assertEqual(self.evaluator.score(), (0, 1))

    def test_wrong_choice_earns_no_credit(self) -> None:
        client, log = self.run_client("background", answer="wrong")
        self.wait_for(lambda: (self.root / "barrier" / "started").exists(), 20, "worker A to start")
        sent = self.evaluator.send_b()
        self.event(log, "acted", 20)
        verdict = self.evaluator.grade(sent["request_id"])
        self.assertEqual((verdict["credited"], verdict["choice_ok"], verdict["before_a_release"]), (False, False, True))
        self.release_a()
        self.event(log, "done", 30)
        self.assertEqual(client.wait(timeout=30), 0)
        self.assertEqual(self.evaluator.score(), (0, 1))

    def test_timeout_earns_no_credit_and_stays_in_the_denominator(self) -> None:
        server = self.server()
        timed_out = self.evaluator.send_b(ttl_sec=1.0)
        time.sleep(1.2)
        report, is_error = server.inbox("reconcile", project=PROJECT)
        self.assertFalse(is_error, report)
        self.assertEqual(report["counts"]["expired"], 1)
        status, _ = server.inbox("status", delivery_id=timed_out["delivery_id"])
        item = status["items"][0]
        self.assertEqual((item["status"], item["reason"], item["outstanding"]), ("expired", "deadline_expired", False))
        self.assertIsNone(server.inbox("claim", **PLANNER)[0]["item"])
        self.assertEqual(self.evaluator.grade(timed_out["request_id"]),
                         {"credited": False, "reason": "no_recorded_action"})
        self.assertEqual(self.evaluator.score(), (0, 1))

    def test_stale_generation_and_two_servers_sharing_a_pane_cannot_advance(self) -> None:
        server = self.server()
        self.evaluator.send_b()
        stale = {**PLANNER, "recipient_generation": 1}
        other_server = {**PLANNER, "recipient_endpoint": "herdr:/tmp/herdr-b.sock"}  # same session and pane ID
        self.assertIsNone(server.inbox("claim", **stale)[0]["item"])
        self.assertIsNone(server.inbox("claim", **other_server)[0]["item"])
        item = self.claimed(server)
        self.assertRefused("binding_mismatch", server.inbox("confirm_receipt", **self.fence(item, stale)))
        self.assertRefused("binding_mismatch", server.inbox("confirm_receipt", **self.fence(item, other_server)))
        self.assertRefused("identity_mismatch", server.inbox(
            "confirm_receipt", **{**self.fence(item), "attempt_id": 1}))
        self.assertFalse(server.inbox("confirm_receipt", **self.fence(item))[1])

    def test_expired_lease_cannot_advance(self) -> None:
        server = self.server()
        self.evaluator.send_b()
        item = self.claimed(server, lease_ttl=0.5)
        time.sleep(0.7)
        self.assertRefused("lease_expired", server.inbox("confirm_receipt", **self.fence(item)))
        self.assertEqual(self.rows("SELECT action_at FROM planner_delivery_actions"), [])

    def test_concurrent_pulls_from_two_servers_lease_the_item_once(self) -> None:
        servers = [self.server(), self.server()]
        sent = self.evaluator.send_b()
        start, results = threading.Barrier(len(servers)), []

        def pull(server: StdioServer) -> None:
            start.wait()
            results.append(server.inbox("claim", **PLANNER, lease_ttl=30)[0]["item"])
        threads = [threading.Thread(target=pull, args=(server,)) for server in servers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        won = [item for item in results if item is not None]
        self.assertEqual(len(results), 2)
        self.assertEqual([item["delivery_id"] for item in won], [sent["delivery_id"]])
        self.assertEqual(len(self.rows("SELECT * FROM planner_delivery_claim_attempts")), 1)

    def test_disabled_intake_refuses_new_work_at_every_surface_and_drains_accepted_work(self) -> None:
        server = self.server()
        accepted = self.evaluator.send_b()
        item = self.claimed(server)
        self.set_intake(False)  # read again on every call: applies at once
        fresh = {**PLANNER, **IDENTITY, "event_id": "evt-new", "request_id": "req-new", "message": "new work"}
        self.assertRefused("background_delegation_disabled", server.inbox("enqueue", **fresh))
        self.assertRefused("background_delegation_disabled", server.call("pitloop_delegate", {
            "task_class": "research", "prompt": "x", "background": True, "project": PROJECT, "cwd": str(self.root)}))
        code, refused = self.cli("enqueue", "--project", PROJECT, "--endpoint", PLANNER["recipient_endpoint"],
                                 "--session", PLANNER["recipient_session"], "--pane", PLANNER["recipient_pane"],
                                 "--generation", str(PLANNER["recipient_generation"]), "--event-id", "evt-cli",
                                 "--request-id", "req-cli", "--message", "new work")
        self.assertEqual((code, refused["reason"]), (1, "background_delegation_disabled"))
        live = PlannerInbox(self.db, profile="", config=load_config(self.config_path))
        with self.assertRaisesRegex(ValueError, "background_delegation_disabled"):  # the shared service rule
            live.enqueue(**fresh)
        # Drain: the accepted request keeps its full lifecycle and completion record.
        fence = self.fence(item)
        for operation in ("confirm_receipt", "ack"):
            self.assertFalse(server.inbox(operation, **fence)[1], operation)
        action, is_error = server.inbox("action", **fence, action_payload={
            "choice": self.evaluator.expected[accepted["request_id"]], "reason": "drain"})
        self.assertFalse(is_error, action)
        self.assertFalse(server.inbox("status", project=PROJECT)[1])
        self.assertFalse(server.inbox("reconcile", project=PROJECT)[1])
        repeat = {name: accepted[name] for name in ("event_id", "request_id", "message", "logical_request_key")}
        again, is_error = server.inbox("enqueue", **PLANNER, **IDENTITY, **repeat)
        self.assertFalse(is_error, again)
        self.assertFalse(again["item"]["created"])
        self.assertEqual(self.evaluator.grade(accepted["request_id"])["credited"], True)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM planner_delivery_queue")[0]["n"], 1)

    def test_legacy_record_cannot_self_award_credit(self) -> None:
        server = self.server()
        sent = self.evaluator.send_b()
        recorded, is_error = server.inbox("record", delivery_id=sent["delivery_id"], kind="useful_action",
                                          evidence={"claimed_by": "planner", "said": "done"})
        self.assertFalse(is_error, recorded)
        self.assertEqual((recorded["credit_awarded"], recorded["credit_source"]), (0, "legacy_record"))
        events = self.rows("SELECT kind, evidence_json FROM planner_delivery_events WHERE delivery_id=?",
                           (sent["delivery_id"],))
        self.assertIn(("legacy_record:useful_action", {"evidence": {"claimed_by": "planner", "said": "done"}}),
                      [(e["kind"], json.loads(e["evidence_json"] or "null")) for e in events])
        status, _ = server.inbox("status", delivery_id=sent["delivery_id"])
        self.assertEqual((status["items"][0]["status"], status["items"][0]["action"]["credit_awarded"]), ("pending", 0))
        self.assertEqual(self.evaluator.grade(sent["request_id"]), {"credited": False, "reason": "no_recorded_action"})
        # Grading is evaluator-only: it is not an MCP operation or tool.
        self.assertTrue(server.call("pitloop_planner_delivery", {"operation": "grade"})[1])
        names = [tool["name"] for tool in server.rpc("tools/list")["result"]["tools"]]
        self.assertFalse([name for name in names if "grade" in name or "evaluat" in name])

    def test_claim_tokens_never_appear_outside_the_claim(self) -> None:
        server = self.server()
        self.evaluator.send_b()
        item = self.claimed(server)
        token = item["claim_token"]
        fence = self.fence(item)
        texts = [server.call_raw("pitloop_planner_delivery", {"operation": operation, **arguments})[0]
                 for operation, arguments in (
                     ("confirm_receipt", fence), ("ack", fence),
                     ("action", {**fence, "action_payload": {"choice": "x"}}),
                     ("status", {}), ("status", {"delivery_id": item["delivery_id"]}),
                     ("reconcile", {}))]
        code, cli_status = self.cli("status")
        self.assertEqual(code, 0)
        texts.append(json.dumps(cli_status))
        for text in texts:
            self.assertNotIn(token, text)
            self.assertNotIn("claim_token", text)


class RecoveryAndCliTests(PlannerInboxProofCase):
    """CP07: crash and restart recovery, and CLI parity through the same service and database."""

    def test_restart_between_claim_and_confirm_receipt_releases_without_replay(self) -> None:
        sent = self.evaluator.send_b()
        first_server = self.server()
        first = self.fence(self.claimed(first_server, lease_ttl=1.0))
        first_server.crash()
        restarted = self.server()
        time.sleep(1.1)
        self.assertRefused("lease_expired", restarted.inbox("confirm_receipt", **first))
        report, _ = restarted.inbox("reconcile", project=PROJECT)
        self.assertEqual(report["changes"], [{"delivery_id": sent["delivery_id"], "from": "claimed", "to": "pending",
                                              "reason": "died_before_receipt"}])
        second = self.fence(self.claimed(restarted, lease_ttl=30))
        self.assertNotEqual(first["claim_token"], second["claim_token"])
        self.assertRefused("stale_claim", restarted.inbox("confirm_receipt", **first))
        for operation in ("confirm_receipt", "ack"):
            self.assertFalse(restarted.inbox(operation, **second)[1])
        self.assertFalse(restarted.inbox("action", **second, action_payload={
            "choice": self.evaluator.expected[sent["request_id"]], "reason": "after restart"})[1])
        attempts = self.rows("SELECT outcome, reason FROM planner_delivery_claim_attempts ORDER BY attempt_seq")
        self.assertEqual(attempts, [{"outcome": "lease_expired", "reason": "died_before_receipt"},
                                    {"outcome": "acted", "reason": None}])
        self.assertEqual(self.evaluator.grade(sent["request_id"])["credited"], True)

    def test_restart_between_action_and_ack_keeps_one_action(self) -> None:
        sent = self.evaluator.send_b()
        first_server = self.server()
        fence = self.fence(self.claimed(first_server, lease_ttl=1.0))
        self.assertFalse(first_server.inbox("confirm_receipt", **fence)[1])
        choice = {"choice": self.evaluator.expected[sent["request_id"]], "reason": "before the crash"}
        self.assertFalse(first_server.inbox("action", **fence, action_payload=choice)[1])
        first_server.crash()
        restarted = self.server()
        time.sleep(1.1)
        self.assertRefused("lease_expired", restarted.inbox("ack", **fence))
        report, _ = restarted.inbox("reconcile", project=PROJECT)
        self.assertEqual([(c["to"], report["counts"]["closed"]) for c in report["changes"]], [("acted", 1)])
        self.assertRefused("stale_claim", restarted.inbox("action", **fence, action_payload={"choice": "other"}))
        # A repeat delivery of the same logical request can be leased, but it never creates another action.
        self.evaluator.inbox.enqueue(**PLANNER, **IDENTITY, event_id="evt-resend", request_id="req-resend",
                                     message="resend", logical_request_key=sent["request_id"])
        resend = self.fence(self.claimed(restarted))
        self.assertFalse(restarted.inbox("confirm_receipt", **resend)[1])
        repeated, is_error = restarted.inbox("action", **resend, action_payload={"choice": "other"})
        self.assertFalse(is_error, repeated)
        self.assertEqual((repeated["action"]["duplicate"], repeated["action"]["payload_matches"]), (True, False))
        self.assertEqual(self.rows("SELECT action_payload_json FROM planner_delivery_actions"),
                         [{"action_payload_json": json.dumps(choice, sort_keys=True, separators=(",", ":"))}])

    def test_ambiguous_send_requires_reconciliation_and_is_never_reclaimed(self) -> None:
        sent = self.evaluator.send_b()
        first_server = self.server()
        fence = self.fence(self.claimed(first_server, lease_ttl=1.0))
        self.assertFalse(first_server.inbox("confirm_receipt", **fence)[1])
        first_server.crash()
        restarted = self.server()
        time.sleep(1.1)
        report, _ = restarted.inbox("reconcile")
        self.assertEqual((report["counts"]["ambiguous"], report["changes"][0]["reason"]), (1, "died_after_receipt"))
        status, _ = restarted.inbox("status", delivery_id=sent["delivery_id"])
        item = status["items"][0]
        self.assertEqual((item["status"], item["needs_reconciliation"]), ("ambiguous", True))
        self.assertIsNone(restarted.inbox("claim", **PLANNER)[0]["item"])
        self.assertEqual(self.rows("SELECT action_at FROM planner_delivery_actions"), [])

    def test_cli_pull_status_and_reconcile_share_the_service_and_database(self) -> None:
        server = self.server()
        sent = self.evaluator.send_b()
        address = ["--project", PROJECT, "--endpoint", PLANNER["recipient_endpoint"], "--session",
                   PLANNER["recipient_session"], "--pane", PLANNER["recipient_pane"],
                   "--generation", str(PLANNER["recipient_generation"])]
        code, pulled = self.cli("pull", *address, "--lease-ttl", "1")
        self.assertEqual(code, 0, pulled)
        first_token = pulled["item"]["claim_token"]
        mcp_status, _ = server.inbox("status", delivery_id=sent["delivery_id"])
        self.assertEqual(mcp_status["items"][0]["status"], "claimed")
        time.sleep(1.1)
        code, reconciled = self.cli("reconcile", "--project", PROJECT)
        self.assertEqual((code, reconciled["counts"]["released"]), (0, 1))
        code, pulled = self.cli("pull", *address, "--lease-ttl", "60", "--confirm-receipt")
        self.assertEqual((code, pulled["receipt"]["status"]), (0, "receipt_confirmed"))
        item = pulled["item"]
        self.assertNotEqual(item["claim_token"], first_token)
        fence = ["--delivery-id", str(item["delivery_id"]), "--claim-token", item["claim_token"], "--request-id",
                 item["request_id"], "--task-id", item["task_id"], "--attempt-id", str(item["attempt_id"]),
                 "--contract-fingerprint", item["contract_fingerprint"]]
        code, stale = self.cli("ack", *address, *fence[:3], first_token, *fence[4:])
        self.assertEqual((code, stale["reason"]), (1, "stale_claim"))
        self.assertEqual(self.cli("ack", *address, *fence)[0], 0)
        choice = self.evaluator.expected[sent["request_id"]]
        code, acted = self.cli("action", *address, *fence, "--payload", json.dumps({"choice": choice, "reason": "cli"}))
        self.assertEqual((code, acted["duplicate"]), (0, False))
        code, status = self.cli("status", "--project", PROJECT)
        self.assertEqual(code, 0)
        self.assertEqual((status["items"][0]["status"], status["outstanding"]), ("acted", 0))
        self.assertNotIn(item["claim_token"], json.dumps(status))
        mcp_status, _ = server.inbox("status", delivery_id=sent["delivery_id"])
        self.assertEqual(mcp_status["items"][0]["action"], status["items"][0]["action"])
        self.assertEqual(self.evaluator.grade(sent["request_id"])["credited"], True)



class SupervisorDeathTests(PlannerInboxProofCase):
    """R1 blocker 3: a killed supervisor never frees capacity while its harness child still runs."""

    def test_capacity_stays_held_until_the_orphaned_harness_ends(self) -> None:
        server = self.server()
        submitted, is_error = server.call("pitloop_delegate", {
            "task_class": "research", "prompt": "hold", "background": True, "project": PROJECT,
            "cwd": str(self.root), "request_key": "job-a", "owner_session": "coordinator"})
        self.assertFalse(is_error, submitted)
        started = self.root / "barrier" / "started"
        self.wait_for(started.exists, 20, "the harness to start")
        harness = int(started.read_text(encoding="utf-8"))
        self.addCleanup(self.stop_harness, harness)
        supervisor = self.job_a()["worker_pid"]
        self.assertNotEqual(harness, supervisor)
        self.assertEqual(os.getpgid(harness), supervisor, "the harness runs in the supervisor's process group")

        os.kill(supervisor, signal.SIGKILL)  # the supervisor this test's server started
        self.wait_for(lambda: not self.pid_exists(supervisor), 20, "the supervisor to be gone")
        self.assertTrue(self.pid_exists(harness), "the orphaned harness still runs")
        report, is_error = server.call("pitloop_delegate_reconcile", {})
        self.assertFalse(is_error, report)
        self.assertIn(submitted["job_id"], report["alive"])
        held = self.job_a()
        self.assertEqual((held["state"], held["slot_held"]), ("running", True))
        queued, _ = server.call("pitloop_delegate", {
            "task_class": "research", "prompt": "next", "background": True, "project": PROJECT,
            "cwd": str(self.root), "request_key": "job-b", "owner_session": "coordinator"})
        self.assertEqual((queued["state"], queued["reason"]), ("queued", "owner_capacity"))

        self.release_a()
        self.wait_for(lambda: not self.pid_exists(harness), 20, "the harness to end")
        report, _ = server.call("pitloop_delegate_reconcile", {})
        self.assertEqual(report["recovered"], [{"job_id": submitted["job_id"], "reason": "worker_dead"}])
        self.assertEqual(report["launched"], [queued["job_id"]])
        crashed = self.job_a()
        self.assertEqual((crashed["state"], crashed["terminal_state"], crashed["slot_held"]),
                         ("failed", "crashed", False))
        final = self.wait_for(lambda: (lambda s: s if s["state"] not in ("queued", "running") else None)(
            server.call("pitloop_delegate_status", {"job_id": queued["job_id"]})[0]), 30, "job B to finish")
        self.assertEqual(final["state"], "succeeded")

    @staticmethod
    def pid_exists(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def stop_harness(self, pid: int) -> None:
        """Release, then stop only the harness this test started if it is still running."""
        self.release_a()
        deadline = time.time() + 10
        while self.pid_exists(pid) and time.time() < deadline:
            time.sleep(0.05)
        if self.pid_exists(pid):
            os.kill(pid, signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
