"""16-C P4b: lease reconciliation, crash recovery, disabled-intake drain, fencing and the push gate.

Offline only: real SQLite files in a temporary directory, an injected clock, injected PID and
process runners. No branch names appear here (condition T1).
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
import os
import unittest
from unittest import mock

from ocx.delegate_jobs import DelegationJobs, DeliveryRefused, PlannerInbox
from ocx.hooks import can_push_planner_delivery, push_planner_delivery
from ocx.reconciler import reconcile_background_state
from ocx.schema import OcxConfig

T0 = 2_000_000.0
ENABLED = OcxConfig(background_delegation_enabled=True)
DISABLED = OcxConfig()
SERVER_A = {"project": "demo", "recipient_endpoint": "herdr:server-a", "recipient_session": "main",
            "recipient_pane": "w1:p2H", "recipient_generation": 1}
SERVER_B = {**SERVER_A, "recipient_endpoint": "herdr:server-b"}
# Two Herdr servers addressed by socket path, sharing one session name and one pane ID.
SOCKET_A = {**SERVER_A, "recipient_endpoint": "herdr:/tmp/herdr-a.sock"}
SOCKET_B = {**SERVER_A, "recipient_endpoint": "herdr:/tmp/herdr-b.sock"}
IDENTITY = {"task_id": "task-1", "attempt_id": 1, "contract_fingerprint": "fp-1"}

# A minimal pre-16-C push queue: no endpoint, no lease column, one row without a session.
LEGACY_DDL = """
CREATE TABLE planner_delivery_queue (
    delivery_id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL, project TEXT NOT NULL, event_id TEXT NOT NULL, request_id TEXT NOT NULL,
    recipient_pane TEXT NOT NULL, recipient_generation INTEGER NOT NULL, recipient_session TEXT NOT NULL,
    message TEXT NOT NULL, priority TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
    age_counter INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', claim_token TEXT, claimed_at REAL, delivered_at REAL,
    UNIQUE (profile, event_id, recipient_pane, recipient_generation)
);
CREATE TABLE planner_delivery_events (
    lifecycle_id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER NOT NULL REFERENCES planner_delivery_queue(delivery_id),
    profile TEXT NOT NULL, project TEXT NOT NULL, event_id TEXT NOT NULL, request_id TEXT NOT NULL,
    recipient_pane TEXT NOT NULL, recipient_generation INTEGER NOT NULL,
    kind TEXT NOT NULL, created_at REAL NOT NULL, evidence_json TEXT,
    UNIQUE (delivery_id, kind)
);
"""


def setUpModule() -> None:
    """Isolated temp-DB inbox tests must not be blocked by an outer planner-notify disable.

    Both disable names are removed for this module only and restored when it ends.
    """
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    for name in ("OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_DISABLE_PLANNER_NOTIFY"):
        os.environ.pop(name, None)


class ReconcileTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "ocx.db"
        self.now = T0
        self.inbox = self.open()

    def clock(self):
        return self.now

    def open(self, config=ENABLED):
        return PlannerInbox(self.db, profile="", config=config, now_fn=self.clock)

    def query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(sql, parameters)]

    def put(self, event="e1", *, recipient=SERVER_A, inbox=None, **changes):
        arguments = {**recipient, **IDENTITY, "event_id": event, "request_id": f"req-{event}", "message": "m",
                     **changes}
        return (inbox or self.inbox).enqueue(**arguments)["delivery_id"]

    @staticmethod
    def fence(item, recipient=SERVER_A, **changes):
        names = ("claim_token", "request_id", *recipient, *IDENTITY)
        return {**{name: item[name] for name in names}, **changes}

    def claimed(self, recipient=SERVER_A, *, inbox=None, **options):
        item = (inbox or self.inbox).claim(**recipient, **options)
        self.assertIsNotNone(item)
        return item["delivery_id"], self.fence(item, recipient)

    def attempts(self, delivery_id):
        return self.query("SELECT * FROM planner_delivery_claim_attempts WHERE delivery_id=? ORDER BY attempt_seq",
                          (delivery_id,))

    def stored_status(self, delivery_id):
        return self.query("SELECT status FROM planner_delivery_queue WHERE delivery_id=?", (delivery_id,))[0]["status"]

    def assertRefused(self, reason, call, *args, **kwargs):
        with self.assertRaises(DeliveryRefused) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.reason, reason)


class CrashRecoveryTests(ReconcileTestCase):
    def test_restart_before_receipt_releases_the_lease_and_keeps_both_attempts(self):
        delivery_id = self.put(ttl_sec=600)
        _, first = self.claimed(lease_ttl=30)
        self.inbox = self.open()  # restart: a new store over the same file
        self.assertEqual(self.inbox.reconcile()["changes"], [])  # a live lease is never touched
        self.now += 30
        report = self.inbox.reconcile()
        self.assertEqual(report["counts"]["released"], 1)
        self.assertEqual(report["changes"], [{"delivery_id": delivery_id, "from": "claimed", "to": "pending",
                                              "reason": "died_before_receipt"}])
        self.assertEqual(self.stored_status(delivery_id), "pending")
        self.assertRefused("stale_claim", self.inbox.confirm_receipt, delivery_id, **first)

        _, second = self.claimed(lease_ttl=30)
        self.assertNotEqual(first["claim_token"], second["claim_token"])
        self.inbox.confirm_receipt(delivery_id, **second)
        attempts = self.attempts(delivery_id)
        self.assertEqual([(a["claim_token"], a["outcome"], a["reconciled_at"], a["reason"]) for a in attempts], [
            (first["claim_token"], "lease_expired", T0 + 30, "died_before_receipt"),
            (second["claim_token"], "receipt_confirmed", None, None)])

    def test_restart_after_receipt_is_ambiguous_and_never_replayed(self):
        delivery_id = self.put(ttl_sec=600)
        _, fence = self.claimed(lease_ttl=30)
        self.inbox.confirm_receipt(delivery_id, **fence)
        self.now += 30
        report = self.open().reconcile()
        self.assertEqual((report["counts"]["ambiguous"], report["changes"][0]["reason"]),
                         (1, "died_after_receipt"))
        self.assertIsNone(self.inbox.claim(**SERVER_A))
        item = self.inbox.status()["items"][0]
        self.assertEqual((item["status"], item["reason"], item["needs_reconciliation"]),
                         ("ambiguous", "outcome_unverified", True))
        self.assertEqual([(a["outcome"], a["reason"]) for a in self.attempts(delivery_id)],
                         [("ambiguous", "died_after_receipt")])
        self.assertEqual(self.query("SELECT action_at FROM planner_delivery_actions"), [])

    def test_restart_between_action_and_ack_keeps_one_action(self):
        delivery_id = self.put(ttl_sec=600)
        _, fence = self.claimed(lease_ttl=30)
        self.inbox.confirm_receipt(delivery_id, **fence)
        self.inbox.submit_action(delivery_id, action_payload={"merge": True}, **fence)
        self.now += 30
        self.assertRefused("lease_expired", self.inbox.ack, delivery_id, **fence)
        report = self.open().reconcile()
        self.assertEqual((report["counts"]["closed"], report["changes"][0]["to"]), (1, "acted"))
        self.assertEqual(self.attempts(delivery_id)[0]["reconciled_at"], T0 + 30)
        self.assertEqual(self.open().reconcile()["changes"], [])  # idempotent
        self.assertRefused("stale_claim", self.inbox.ack, delivery_id, **fence)
        self.assertRefused("stale_claim", self.inbox.submit_action, delivery_id,
                           action_payload={"merge": False}, **fence)
        self.assertIsNone(self.inbox.claim(**SERVER_A))
        self.assertEqual(self.query("SELECT delivery_id, action_payload_json FROM planner_delivery_actions"),
                         [{"delivery_id": delivery_id, "action_payload_json": '{"merge":true}'}])

    def test_resent_request_after_a_recorded_action_is_reconciled_as_acted(self):
        first = self.put("e1", logical_request_key="approve", ttl_sec=600)
        _, fence = self.claimed(lease_ttl=30)
        self.inbox.confirm_receipt(first, **fence)
        self.inbox.submit_action(first, action_payload={"go": 1}, **fence)
        resent = self.put("e2", logical_request_key="approve", ttl_sec=600)
        _, again = self.claimed(lease_ttl=30)
        self.inbox.confirm_receipt(resent, **again)
        self.now += 30
        report = self.inbox.reconcile()
        change = next(change for change in report["changes"] if change["delivery_id"] == resent)
        self.assertEqual((change["from"], change["to"], change["reason"]),
                         ("receipt_confirmed", "acted", "logical_action_recorded"))
        self.assertEqual(len(self.query("SELECT * FROM planner_delivery_actions")), 1)
        self.assertEqual(self.inbox.status()["outstanding"], 0)

    def test_deadline_expiry_and_exhausted_attempts(self):
        expired = self.put("a", ttl_sec=20)
        _, _fence = self.claimed(lease_ttl=60)  # the lease is bounded by the deadline
        exhausted = self.put("b", ttl_sec=600, max_attempts=1)
        self.claimed(lease_ttl=10)
        never = self.put("c", ttl_sec=20)
        self.now += 20
        report = self.inbox.reconcile()
        self.assertEqual({change["delivery_id"]: (change["to"], change["reason"]) for change in report["changes"]}, {
            expired: ("expired", "deadline_expired"), exhausted: ("failed", "attempts_exhausted"),
            never: ("expired", "deadline_expired")})
        self.assertEqual([(a["outcome"], a["reconciled_at"]) for a in self.attempts(expired)], [("expired", T0 + 20)])
        self.assertEqual(self.attempts(exhausted)[0]["outcome"], "lease_expired")  # P4a contract
        self.assertEqual(self.inbox.status()["outstanding"], 0)

    def test_events_stay_unique_over_repeated_releases(self):
        delivery_id = self.put(ttl_sec=600, max_attempts=5)
        for _ in range(3):
            self.claimed(lease_ttl=10)
            self.now += 10
            self.assertEqual(self.inbox.reconcile()["counts"]["released"], 1)
        kinds = [row["kind"] for row in self.query(
            "SELECT kind FROM planner_delivery_events WHERE delivery_id=? ORDER BY lifecycle_id", (delivery_id,))]
        self.assertEqual(kinds, ["queued"])  # each release is recorded in its own attempt row
        self.assertEqual([a["reason"] for a in self.attempts(delivery_id)], ["died_before_receipt"] * 3)

    def test_interrupted_legacy_migration_keeps_ids_events_and_unresolved_rows(self):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("DROP TABLE planner_delivery_claim_attempts")
            connection.execute("DROP TABLE planner_delivery_actions")
            connection.execute("DROP TABLE planner_delivery_events")
            connection.execute("DROP TABLE planner_delivery_queue")
            connection.executescript(LEGACY_DDL)
            for delivery_id, session, status in ((7, "", "sending"), (9, "main", "pending")):
                connection.execute(
                    "INSERT INTO planner_delivery_queue (delivery_id, profile, project, event_id, request_id, "
                    "recipient_pane, recipient_generation, recipient_session, message, priority, created_at, "
                    "expires_at, max_attempts, status, claim_token) VALUES (?,'','demo',?,?,'w1:p2H',1,?,'m',"
                    "'routine',?,?,3,?,'old')",
                    (delivery_id, f"e{delivery_id}", f"r{delivery_id}", session, T0, T0 + 900, status))
                connection.execute(
                    "INSERT INTO planner_delivery_events (delivery_id, profile, project, event_id, request_id, "
                    "recipient_pane, recipient_generation, kind, created_at) VALUES (?,'','demo',?,?,'w1:p2H',1,"
                    "'queued',?)", (delivery_id, f"e{delivery_id}", f"r{delivery_id}", T0))
            connection.commit()
        events = self.query("SELECT * FROM planner_delivery_events ORDER BY lifecycle_id")
        inbox = self.open()  # the restart runs the migration
        report = inbox.reconcile()
        self.assertEqual((report["unresolved"], report["changes"]), ([7, 9], []))
        self.assertEqual(self.query("SELECT delivery_id, status, binding_unresolved FROM planner_delivery_queue "
                                    "ORDER BY delivery_id"),
                         [{"delivery_id": 7, "status": "ambiguous", "binding_unresolved": 1},
                          {"delivery_id": 9, "status": "pending", "binding_unresolved": 1}])
        self.assertEqual(self.query("SELECT * FROM planner_delivery_events ORDER BY lifecycle_id"), events)
        self.assertTrue(all(item["needs_reconciliation"] for item in inbox.status()["items"]))
        self.assertIsNone(inbox.claim(**SERVER_A))
        self.assertRefused("binding_unresolved", inbox.confirm_receipt, 9, claim_token="old", request_id="r9",
                           **SERVER_A)

    def test_pull_after_receipt_and_lease_expiry_never_replays(self):
        # Blocker 1 (CP07): claim() runs the same recovery as reconcile(); no reconcile() first.
        received = self.put("received", ttl_sec=600)
        _, fence = self.claimed(lease_ttl=30)
        self.inbox.confirm_receipt(received, **fence)
        acked = self.put("acked", ttl_sec=600)
        _, acked_fence = self.claimed(lease_ttl=30)
        self.inbox.confirm_receipt(acked, **acked_fence)
        self.inbox.ack(acked, **acked_fence)
        self.now += 30
        self.assertIsNone(self.inbox.claim(**SERVER_A))
        for delivery_id in (received, acked):
            self.assertEqual(self.stored_status(delivery_id), "ambiguous")
            self.assertEqual([(a["outcome"], a["reason"], a["reconciled_at"]) for a in self.attempts(delivery_id)],
                             [("ambiguous", "died_after_receipt", T0 + 30)])
        self.assertIsNone(self.open().claim(**SERVER_A))
        self.assertRefused("stale_claim", self.inbox.submit_action, received, action_payload={"x": 1}, **fence)
        self.assertEqual(self.query("SELECT action_at FROM planner_delivery_actions WHERE action_at IS NOT NULL"), [])
        self.assertEqual(self.inbox.reconcile()["changes"], [])

    def test_pull_settles_a_lapsed_resend_as_acted_when_the_action_exists(self):
        first = self.put("e1", logical_request_key="approve", ttl_sec=600)
        _, fence = self.claimed(lease_ttl=30)
        self.inbox.confirm_receipt(first, **fence)
        self.inbox.submit_action(first, action_payload={"go": 1}, **fence)
        resent = self.put("e2", logical_request_key="approve", ttl_sec=600)
        _, again = self.claimed(lease_ttl=30)
        self.inbox.confirm_receipt(resent, **again)
        self.now += 30
        self.assertIsNone(self.inbox.claim(**SERVER_A))
        self.assertEqual(self.stored_status(resent), "acted")
        self.assertEqual(self.attempts(resent)[0]["outcome"], "acted")
        self.assertEqual(len(self.query("SELECT * FROM planner_delivery_actions")), 1)

    def test_deadline_after_receipt_or_ack_expires_and_keeps_the_evidence(self):
        # Owner ruling, Shreyas 2026-12-17T19:37Z: "receipt evidence wins". It replaces review #212
        # blocker 4: at the deadline a receipted or acknowledged claim without an action settles
        # `ambiguous`; only an unreceipted claim expires; a recorded action stays `acted`.
        unreceipted = self.put("unreceipted", ttl_sec=50)
        self.claimed()
        received = self.put("received", ttl_sec=50)
        _, fence = self.claimed()
        self.now += 1
        self.inbox.confirm_receipt(received, **fence)
        acked = self.put("acked", ttl_sec=49)
        _, acked_fence = self.claimed()
        self.inbox.confirm_receipt(acked, **acked_fence)
        self.now += 1
        self.inbox.ack(acked, **acked_fence)
        acted = self.put("acted", ttl_sec=48)
        _, acted_fence = self.claimed()
        self.inbox.confirm_receipt(acted, **acted_fence)
        self.inbox.submit_action(acted, action_payload={"go": 1}, **acted_fence)
        self.now = T0 + 50
        report = self.inbox.reconcile()
        self.assertEqual({change["delivery_id"]: (change["to"], change["reason"]) for change in report["changes"]}, {
            unreceipted: ("expired", "deadline_expired"), received: ("ambiguous", "died_after_receipt"),
            acked: ("ambiguous", "died_after_receipt"), acted: ("acted", "action_recorded")})
        self.assertEqual((report["counts"]["expired"], report["counts"]["ambiguous"], report["counts"]["closed"]),
                         (1, 2, 1))
        self.assertEqual(self.stored_status(unreceipted), "expired")
        self.assertEqual([(a["outcome"], a["receipt_confirmed_at"]) for a in self.attempts(unreceipted)],
                         [("expired", None)])
        for delivery_id, confirmed_at in ((received, T0 + 1), (acked, T0 + 1)):
            self.assertEqual(self.stored_status(delivery_id), "ambiguous")
            self.assertEqual([(a["outcome"], a["reason"], a["receipt_confirmed_at"])
                              for a in self.attempts(delivery_id)],
                             [("ambiguous", "died_after_receipt", confirmed_at)])
        self.assertEqual(self.query("SELECT ack_at FROM planner_delivery_actions WHERE delivery_id=?", (acked,)),
                         [{"ack_at": T0 + 2}])
        self.assertEqual(self.stored_status(acted), "acted")
        items = {item["delivery_id"]: item for item in self.inbox.status()["items"]}
        self.assertEqual({key: (item["status"], item["outstanding"], item["needs_reconciliation"])
                          for key, item in items.items()},
                         {unreceipted: ("expired", False, False), received: ("ambiguous", False, True),
                          acked: ("ambiguous", False, True), acted: ("acted", False, False)})
        self.assertEqual(self.query("SELECT credit_awarded FROM planner_delivery_actions WHERE delivery_id IN (?,?)",
                                    (received, acked)), [{"credit_awarded": 0}])

    def test_a_second_sweep_reports_no_transitions(self):
        # Note 1: a settled row without an active claim is never counted again.
        for event, steps in (("released", 0), ("received", 1), ("acked", 2), ("acted", 3)):
            delivery_id = self.put(event, ttl_sec=600)
            _, fence = self.claimed(lease_ttl=10)
            calls = (self.inbox.confirm_receipt, self.inbox.ack,
                     lambda d, **f: self.inbox.submit_action(d, action_payload={"go": 1}, **f))
            for step in calls[:steps]:
                step(delivery_id, **fence)
        self.put("waiting", ttl_sec=20)
        self.now += 20
        first = self.inbox.reconcile()
        self.assertEqual(sum(first["counts"].values()), 5)
        second = self.inbox.reconcile()
        self.assertEqual((second["changes"], sum(second["counts"].values())), ([], 0))



class InheritedReceiptHistoryTests(ReconcileTestCase):
    """R2 blocker: a pre-upgrade re-claim after an earlier confirmed receipt is never replayed."""

    # Each source alone must count as receipt evidence; `None` is the control without evidence.
    SOURCES = ("attempt", "delivered_at", "event:receipt_confirmed", "event:acknowledgement")

    def inherit(self, event, *, max_attempts, source="attempt", status="claimed"):
        """Build the state an older version left: attempt 1 confirmed receipt, then lapsed, and
        attempt 2 re-claimed the item (or it went back to `pending`) without a receipt."""
        delivery_id = self.put(event, ttl_sec=600, max_attempts=max_attempts)
        _, first = self.claimed(lease_ttl=30)
        self.inbox.confirm_receipt(delivery_id, **first)
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute(
                "UPDATE planner_delivery_claim_attempts SET outcome='lease_expired', reconciled_at=?, "
                "reason='died_before_receipt' WHERE delivery_id=?", (T0 + 30, delivery_id))
            claimed = status == "claimed"
            connection.execute(
                "UPDATE planner_delivery_queue SET status=?, attempts=2, claim_token=?, claimed_at=?, "
                "lease_expires_at=? WHERE delivery_id=?",
                (status, f"t2-{event}" if claimed else None, T0 + 31, T0 + 61 if claimed else None, delivery_id))
            if claimed:
                connection.execute(
                    "INSERT INTO planner_delivery_claim_attempts (delivery_id, claim_token, recipient_endpoint, "
                    "recipient_session, recipient_pane, recipient_generation, claimed_at, lease_expires_at, "
                    "outcome) VALUES (?,?,?,?,?,?,?,?,'claimed')",
                    (delivery_id, f"t2-{event}", SERVER_A["recipient_endpoint"], SERVER_A["recipient_session"],
                     SERVER_A["recipient_pane"], SERVER_A["recipient_generation"], T0 + 31, T0 + 61))
            # Keep only the one evidence source under test.
            if source != "attempt":
                connection.execute("UPDATE planner_delivery_claim_attempts SET receipt_confirmed_at=NULL "
                                   "WHERE delivery_id=?", (delivery_id,))
            if source != "delivered_at":
                connection.execute("UPDATE planner_delivery_queue SET delivered_at=NULL WHERE delivery_id=?",
                                   (delivery_id,))
            kind = source.split(":", 1)[1] if source and source.startswith("event:") else None
            if kind is None:
                connection.execute("DELETE FROM planner_delivery_events WHERE delivery_id=? "
                                   "AND kind='receipt_confirmed'", (delivery_id,))
            else:
                connection.execute("UPDATE planner_delivery_events SET kind=? WHERE delivery_id=? "
                                   "AND kind='receipt_confirmed'", (kind, delivery_id))
            connection.commit()
        return delivery_id

    def item(self, delivery_id):
        item = self.inbox.status(delivery_id=delivery_id)["items"][0]
        return item["status"], item["reason"], item["needs_reconciliation"]

    def assertAmbiguous(self, delivery_id, *, attempts=2):
        self.assertEqual(self.stored_status(delivery_id), "ambiguous")
        self.assertEqual(self.item(delivery_id), ("ambiguous", "outcome_unverified", True))
        rows = self.attempts(delivery_id)
        self.assertEqual(len(rows), attempts)  # never re-claimed
        self.assertEqual(self.query("SELECT attempts FROM planner_delivery_queue WHERE delivery_id=?",
                                    (delivery_id,)), [{"attempts": 2}])
        if attempts == 2:
            self.assertEqual((rows[1]["outcome"], rows[1]["reason"]), ("ambiguous", "died_after_receipt"))

    def test_case_a_exhausted_reclaim_is_ambiguous_on_reconcile(self):
        ids = {source: self.inherit(f"a-{source}", max_attempts=2, source=source) for source in self.SOURCES}
        self.now = T0 + 61
        report = self.inbox.reconcile()
        self.assertEqual((report["counts"]["ambiguous"], report["counts"]["failed"]), (len(ids), 0))
        for source, delivery_id in ids.items():
            with self.subTest(source=source):
                self.assertAmbiguous(delivery_id)
        self.assertIsNone(self.inbox.claim(**SERVER_A))
        self.assertEqual(self.inbox.reconcile()["changes"], [])

    def test_case_a_exhausted_reclaim_is_ambiguous_on_status_and_claim(self):
        ids = {source: self.inherit(f"a-{source}", max_attempts=2, source=source) for source in self.SOURCES}
        self.now = T0 + 61
        for source, delivery_id in ids.items():
            with self.subTest(source=source, step="status before any write"):
                self.assertEqual(self.item(delivery_id), ("ambiguous", "died_after_receipt", True))
        self.assertIsNone(self.inbox.claim(**SERVER_A))
        for source, delivery_id in ids.items():
            with self.subTest(source=source):
                self.assertAmbiguous(delivery_id)

    def test_case_b_reclaim_with_attempts_left_is_never_released(self):
        for path in ("reconcile", "claim"):
            with self.subTest(path=path):
                ids = {source: self.inherit(f"b-{path}-{source}", max_attempts=3, source=source)
                       for source in self.SOURCES}
                self.now = T0 + 61
                if path == "reconcile":
                    report = self.inbox.reconcile()
                    self.assertEqual((report["counts"]["ambiguous"], report["counts"]["released"]), (len(ids), 0))
                self.assertIsNone(self.inbox.claim(**SERVER_A))
                self.assertIsNone(self.open().claim(**SERVER_A))
                for source, delivery_id in ids.items():
                    with self.subTest(path=path, source=source):
                        self.assertAmbiguous(delivery_id)
                self.now = T0

    def test_case_b_pending_after_an_earlier_receipt_is_never_reclaimed(self):
        ids = {source: self.inherit(f"p-{source}", max_attempts=3, source=source, status="pending")
               for source in self.SOURCES}
        self.assertIsNone(self.inbox.claim(**SERVER_A))
        for source, delivery_id in ids.items():
            with self.subTest(source=source):
                self.assertAmbiguous(delivery_id, attempts=1)
        self.assertEqual(self.inbox.reconcile()["changes"], [])

    def test_without_receipt_evidence_the_lapsed_reclaim_still_releases_or_fails(self):
        released = self.inherit("none-3", max_attempts=3, source=None)
        failed = self.inherit("none-2", max_attempts=2, source=None)
        self.now = T0 + 61
        report = self.inbox.reconcile()
        self.assertEqual({change["delivery_id"]: change["to"] for change in report["changes"]},
                         {released: "pending", failed: "failed"})

    def test_case_c_deadline_and_recorded_action_still_win(self):
        # Owner ruling, Shreyas 2026-12-17T19:37Z: "receipt evidence wins". It replaces the deadline
        # clause of review #215 blocker 1: an inherited receipted row at its deadline is `ambiguous`;
        # only a row without receipt evidence expires; a recorded action still wins.
        receipted = self.inherit("c-receipted", max_attempts=2)
        expired = self.inherit("c-expired", max_attempts=2, source=None)
        acted = self.inherit("c-acted", max_attempts=3)
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("UPDATE planner_delivery_queue SET expires_at=? WHERE delivery_id IN (?,?)",
                               (T0 + 61, receipted, expired))
            connection.execute(
                "INSERT INTO planner_delivery_actions (delivery_id, profile, project, logical_request_key, action_at, "
                "action_payload_json, credit_source) VALUES (?, '', 'demo', 'req-c-acted', ?, '{}', 'ungraded')",
                (acted, T0 + 40))
            connection.commit()
        self.now = T0 + 61
        report = self.inbox.reconcile()
        self.assertEqual({change["delivery_id"]: (change["to"], change["reason"]) for change in report["changes"]}, {
            receipted: ("ambiguous", "died_after_receipt"), expired: ("expired", "deadline_expired"),
            acted: ("acted", "logical_action_recorded")})
        self.assertEqual((self.stored_status(receipted), self.stored_status(expired), self.stored_status(acted)),
                         ("ambiguous", "expired", "acted"))
        self.assertAmbiguous(receipted)
        self.assertEqual(self.attempts(receipted)[0]["receipt_confirmed_at"], T0)  # evidence is kept
        self.assertEqual(self.item(expired), ("expired", "deadline_expired", False))
        self.assertIsNone(self.inbox.claim(**SERVER_A))

    # F2 owner ruling, Shreyas 2026-12-17T19:37Z: "receipt evidence wins". It deliberately replaces
    # Codex review #212 blocker 4 and the deadline clause of review #215 blocker 1: a receipted
    # lapsed claim without a recorded action settles `ambiguous` the same way before and after
    # `expires_at`; only an unreceipted item settles `expired` at the deadline.
    RECEIPTED = ("received", "acked", "inherited")

    def receipt_history(self):
        """Lapsed claims at T0 + 61, deadline T0 + 600: receipt only, receipt + ack, an inherited
        earlier-attempt receipt, a control without receipt, and a recorded action."""
        ids = {"inherited": self.inherit("f2-inherited", max_attempts=3)}
        calls = (self.inbox.confirm_receipt, self.inbox.ack,
                 lambda d, **f: self.inbox.submit_action(d, action_payload={"go": 1}, **f))
        for event, steps in (("received", 1), ("acked", 2), ("unreceipted", 0), ("acted", 3)):
            ids[event] = self.put(f"f2-{event}", ttl_sec=600)
            _, fence = self.claimed(lease_ttl=30)
            for step in calls[:steps]:
                step(ids[event], **fence)
        return ids

    @staticmethod
    def credit(item):
        return 0 if item["action"] is None else item["action"]["credit_awarded"]

    def assertReceiptEvidenceWins(self, ids, *, deadline_passed):
        view = lambda: {item["delivery_id"]: item for item in self.inbox.status()["items"]}
        before = view()  # status() derives without any write
        changes = {c["delivery_id"]: (c["to"], c["reason"]) for c in self.inbox.reconcile()["changes"]}
        after = view()
        for name in self.RECEIPTED:
            delivery_id = ids[name]
            with self.subTest(name=name, deadline_passed=deadline_passed):
                item = before[delivery_id]
                self.assertEqual((item["status"], item["reason"], item["needs_reconciliation"], item["outstanding"],
                                  self.credit(item)), ("ambiguous", "died_after_receipt", True, False, 0))
                self.assertEqual(changes[delivery_id], ("ambiguous", "died_after_receipt"))
                item = after[delivery_id]
                self.assertEqual((item["status"], item["needs_reconciliation"], item["outstanding"],
                                  self.credit(item)), ("ambiguous", True, False, 0))
                self.assertEqual(self.stored_status(delivery_id), "ambiguous")
                self.assertTrue(any(a["receipt_confirmed_at"] is not None for a in self.attempts(delivery_id)))
        self.assertEqual(self.query("SELECT ack_at FROM planner_delivery_actions WHERE delivery_id=?",
                                    (ids["acked"],)), [{"ack_at": T0}])
        unreceipted = ids["unreceipted"]
        if deadline_passed:
            expected = (("expired", "deadline_expired", False, False, 0), ("expired", "deadline_expired"))
        else:
            expected = (("pending", "lease_expired", False, True, 0), ("pending", "died_before_receipt"))
        item = before[unreceipted]
        self.assertEqual(((item["status"], item["reason"], item["needs_reconciliation"], item["outstanding"],
                           self.credit(item)), changes[unreceipted]), expected)
        self.assertEqual(after[unreceipted]["status"], expected[1][0])
        self.assertEqual((self.stored_status(ids["acted"]), after[ids["acted"]]["status"],
                          self.credit(after[ids["acted"]])), ("acted", "acted", 0))
        self.assertIsNone(self.inbox.claim(**SERVER_A) if deadline_passed else None)

    def test_f2_receipted_lapsed_claim_before_the_deadline_is_ambiguous(self):
        ids = self.receipt_history()
        self.now = T0 + 100  # first poll after the lease lapsed, before `expires_at`
        self.assertReceiptEvidenceWins(ids, deadline_passed=False)

    def test_f2_receipted_lapsed_claim_after_the_deadline_is_still_ambiguous(self):
        ids = self.receipt_history()
        self.now = T0 + 600  # first poll at `expires_at`
        self.assertReceiptEvidenceWins(ids, deadline_passed=True)


class DrainTests(ReconcileTestCase):
    def test_disabled_intake_drains_accepted_work(self):
        in_flight = self.put("a", ttl_sec=600)
        _, lapsed = self.claimed(lease_ttl=10)
        waiting = self.put("b", ttl_sec=600)
        disabled = self.open(DISABLED)
        with self.assertRaisesRegex(ValueError, "background_delegation_disabled"):
            self.put("new", inbox=disabled)
        self.now += 10
        self.assertEqual(disabled.reconcile()["counts"]["released"], 1)
        self.assertRefused("stale_claim", disabled.confirm_receipt, in_flight, **lapsed)
        for expected in (in_flight, waiting):
            delivery_id, fence = self.claimed(inbox=disabled)
            self.assertEqual(delivery_id, expected)
            disabled.confirm_receipt(delivery_id, **fence)
            disabled.ack(delivery_id, **fence)
            disabled.submit_action(delivery_id, action_payload={"done": True}, **fence)
        status = disabled.status()
        self.assertEqual((status["outstanding"], len(status["items"])), (0, 2))
        self.assertEqual(len(self.query("SELECT * FROM planner_delivery_actions WHERE action_at IS NOT NULL")), 2)

    def test_disabled_intake_still_recovers_and_finishes_jobs(self):
        jobs = DelegationJobs(self.db, profile="", config=ENABLED, now_fn=self.clock)
        owner = {"owner_session": "main", "owner_generation": 1, "attempt_id": 1, "contract_fingerprint": "fp"}
        for key in ("live", "dead"):
            jobs.submit_job(**owner, project="demo", task_id=key, request_key=key, payload={})
        config = OcxConfig(background_delegation_enabled=True, background_owner_slots=2)
        jobs = DelegationJobs(self.db, profile="", config=config, now_fn=self.clock)
        live = jobs.claim_job(worker_pid=101)
        dead = jobs.claim_job(worker_pid=202)
        disabled = DelegationJobs(self.db, profile="", config=DISABLED, now_fn=self.clock)
        with self.assertRaisesRegex(ValueError, "background_delegation_disabled"):
            disabled.submit_job(**owner, project="demo", task_id="new", request_key="new", payload={})
        report = disabled.reconcile_jobs(pid_alive=lambda pid: pid == 101)
        self.assertEqual(report["recovered"], [{"job_id": dead["job_id"], "reason": "worker_dead"}])
        finished = disabled.record_result(live["job_id"], **owner, claim_token=live["claim_token"],
                                          state="succeeded", result={"ok": 1})
        self.assertTrue(finished["accepted"])
        self.assertEqual(disabled.get_status(live["job_id"])["result"], {"ok": 1})


class FencingTests(ReconcileTestCase):
    def test_same_pane_on_two_servers_never_collides(self):
        on_a = self.put("e1", ttl_sec=600)
        on_b = self.put("e1", recipient=SERVER_B, ttl_sec=600)
        self.assertNotEqual(on_a, on_b)
        a_id, a_fence = self.claimed(SERVER_A, lease_ttl=10)
        b_id, b_fence = self.claimed(SERVER_B, lease_ttl=100)
        self.assertEqual((a_id, b_id), (on_a, on_b))
        self.assertIsNone(self.inbox.claim(**SERVER_A))
        self.assertRefused("binding_mismatch", self.inbox.confirm_receipt, on_b, **{**b_fence, **SERVER_A})
        self.assertRefused("stale_claim", self.inbox.confirm_receipt, on_a, **{**a_fence, "claim_token":
                                                                                b_fence["claim_token"]})
        self.now += 10
        report = self.inbox.reconcile()
        self.assertEqual([change["delivery_id"] for change in report["changes"]], [on_a])
        self.assertEqual(self.inbox.confirm_receipt(on_b, **b_fence)["status"], "receipt_confirmed")
        self.assertEqual(self.claimed(SERVER_A)[0], on_a)

    def test_concurrent_pulls_from_two_servers_and_a_reconciler(self):
        for number in range(4):
            self.put(f"e{number}")
            self.put(f"e{number}", recipient=SERVER_B)
        barrier, results, errors = threading.Barrier(11), [], []

        def worker(recipient):
            try:
                inbox = self.open()
                barrier.wait(10)
                item = inbox.claim(**recipient)
                results.append((recipient["recipient_endpoint"], item))
            except Exception as error:  # surfaced below
                errors.append(error)

        def reconciler():
            try:
                inbox = self.open()
                barrier.wait(10)
                inbox.reconcile()
            except Exception as error:  # surfaced below
                errors.append(error)

        threads = [threading.Thread(target=worker, args=(recipient,)) for recipient in [SERVER_A, SERVER_B] * 5]
        threads.append(threading.Thread(target=reconciler))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])
        won = [(endpoint, item["delivery_id"], item["recipient_endpoint"]) for endpoint, item in results if item]
        self.assertEqual(len(won), 8)
        self.assertEqual(len({delivery_id for _, delivery_id, _ in won}), 8)
        self.assertTrue(all(endpoint == owner for endpoint, _, owner in won))

    def test_stale_generation_cannot_claim_or_write(self):
        newer = {**SERVER_A, "recipient_generation": 2}
        delivery_id = self.put(recipient=newer)
        self.assertIsNone(self.inbox.claim(**SERVER_A))
        _, fence = self.claimed(newer)
        stale = {**fence, "recipient_generation": 1}
        self.assertRefused("binding_mismatch", self.inbox.confirm_receipt, delivery_id, **stale)
        self.inbox.confirm_receipt(delivery_id, **fence)
        self.assertRefused("binding_mismatch", self.inbox.ack, delivery_id, **stale)
        self.assertRefused("binding_mismatch", self.inbox.submit_action, delivery_id, action_payload={"x": 1},
                           **stale)
        for name, value in (("recipient_session", "side"), ("recipient_pane", "w1:p3H")):
            with self.subTest(field=name):
                self.assertRefused("binding_mismatch", self.inbox.ack, delivery_id, **{**fence, name: value})
        self.assertEqual(self.query("SELECT * FROM planner_delivery_actions"), [])

    def test_late_action_after_lease_expiry_is_refused(self):
        delivery_id = self.put(ttl_sec=600)
        _, fence = self.claimed(lease_ttl=10)
        self.inbox.confirm_receipt(delivery_id, **fence)
        self.now += 10
        self.assertRefused("lease_expired", self.inbox.submit_action, delivery_id, action_payload={"x": 1}, **fence)
        self.inbox.reconcile()
        self.assertRefused("stale_claim", self.inbox.submit_action, delivery_id, action_payload={"x": 1}, **fence)
        self.assertEqual(self.stored_status(delivery_id), "ambiguous")
        self.assertEqual(self.query("SELECT * FROM planner_delivery_actions"), [])

    def test_unbound_rows_are_never_claimed_or_changed(self):
        delivery_id = self.put(ttl_sec=10)
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("UPDATE planner_delivery_queue SET binding_unresolved=1")
            connection.commit()
        self.assertIsNone(self.inbox.claim(**SERVER_A))
        self.now += 10
        report = self.inbox.reconcile()
        self.assertEqual((report["unresolved"], report["changes"]), ([delivery_id], []))
        self.assertEqual(self.stored_status(delivery_id), "pending")


class PushGateTests(ReconcileTestCase):
    LIVE = {key: SERVER_A[key] for key in SERVER_A if key != "project"}

    def delivery(self, **changes):
        return {**self.inbox.status(delivery_id=self.put())["items"][0], **changes}

    def test_push_needs_exact_recipient_and_an_empty_input(self):
        delivery = self.delivery()
        allowed = can_push_planner_delivery(delivery, **self.LIVE, input_state={"draft": "", "agent_status": "idle"})
        self.assertEqual(allowed, {"push": True, "mode": "push", "reason": "safe_to_push"})
        cases = [
            ("draft_in_progress", {}, {"draft": "half a sentence"}),
            ("draft_in_progress", {}, {"draft": "  "}),
            ("input_state_unknown", {}, None),
            ("input_state_unknown", {}, {}),
            ("input_state_unknown", {}, {"draft": None}),
            ("recipient_busy", {}, {"draft": "", "agent_status": "working"}),
            ("recipient_mismatch", {"recipient_endpoint": "herdr:server-b"}, {"draft": ""}),
            ("recipient_mismatch", {"recipient_session": "side"}, {"draft": ""}),
            ("stale_generation", {"recipient_generation": 2}, {"draft": ""}),
            ("recipient_identity_unknown", {"recipient_endpoint": ""}, {"draft": ""}),
        ]
        for reason, live, input_state in cases:
            with self.subTest(reason=reason, live=live, input_state=input_state):
                decision = can_push_planner_delivery(delivery, **{**self.LIVE, **live}, input_state=input_state)
                self.assertEqual(decision, {"push": False, "mode": "pull_only", "reason": reason})
        for reason, changes in (("binding_unresolved", {"binding_unresolved": 1}),
                                ("delivery_not_pending", {"status": "claimed"})):
            with self.subTest(reason=reason):
                decision = can_push_planner_delivery({**delivery, **changes}, **self.LIVE, input_state={"draft": ""})
                self.assertEqual(decision["reason"], reason)
        self.assertEqual(can_push_planner_delivery(None, **self.LIVE, input_state={"draft": ""})["reason"],
                         "delivery_unknown")

    def recorder(self, stdout=""):
        calls = []

        class Done:
            returncode = 0

        def runner(command, **options):
            calls.append((command, (options.get("env") or {}).get("HERDR_SOCKET_PATH"),
                          "HERDR_SESSION" in (options.get("env") or {})))
            done = Done()
            done.stdout = stdout
            return done

        return calls, runner

    def push(self, recipient, runner, input_state=None, **changes):
        delivery = {**self.inbox.status(delivery_id=self.put(recipient=recipient))["items"][0], **changes}
        live = {key: recipient[key] for key in recipient if key != "project"}
        return push_planner_delivery(delivery, "hello", **live, runner=runner,
                                     input_state={"draft": ""} if input_state is None else input_state)

    def test_refused_push_never_runs_a_command(self):
        calls, runner = self.recorder()
        refused = self.push(SOCKET_A, runner, input_state={"draft": "typing"})
        self.assertEqual((refused["sent"], refused["mode"], calls), (False, "pull_only", []))
        sent = self.push(SOCKET_A, runner)
        self.assertEqual((sent["sent"], sent["mode"]), (True, "push"))
        self.assertEqual(calls, [(["herdr", "agent", "prompt", "w1:p2H", "hello"], "/tmp/herdr-a.sock", False)])

        class Failed:
            returncode = 1

        failed = self.push(SOCKET_A, lambda *_, **__: Failed())
        self.assertEqual((failed["sent"], failed["reason"]), (False, "push_send_failed"))

    def test_push_routes_each_endpoint_to_its_own_server(self):
        # Blocker 3: two servers share session "main" and pane "w1:p2H"; each send names its socket.
        calls, runner = self.recorder()
        with mock.patch.dict("os.environ", {"HERDR_SOCKET_PATH": "/tmp/ambient.sock", "HERDR_SESSION": "main"}):
            for recipient in (SOCKET_A, SOCKET_B):
                self.assertEqual(self.push(recipient, runner)["sent"], True)
        self.assertEqual([(socket, ambient_session) for _, socket, ambient_session in calls],
                         [("/tmp/herdr-a.sock", False), ("/tmp/herdr-b.sock", False)])
        self.assertTrue(all("--session" not in command for command, _, _ in calls))

    def test_push_refuses_an_endpoint_it_cannot_address(self):
        # Blocker 3: no explicit server address means pull-only, never the ambient server.
        calls, runner = self.recorder()
        cases = [SERVER_A, SERVER_B,
                 {**SERVER_A, "recipient_endpoint": "herdr:relative.sock"},
                 {**SERVER_A, "recipient_endpoint": "tmux:/tmp/tmux-a"},  # a Herdr pane on a tmux endpoint
                 {**SERVER_A, "recipient_endpoint": "/tmp/herdr-a.sock"},  # no transport named
                 {**SERVER_A, "recipient_endpoint": "herdr:/tmp/herdr-a.sock", "recipient_pane": "%3"}]
        for number, recipient in enumerate(cases):
            with self.subTest(endpoint=recipient["recipient_endpoint"], pane=recipient["recipient_pane"]):
                delivery = self.inbox.status(delivery_id=self.put(f"e{number}", recipient=recipient))["items"][0]
                live = {key: recipient[key] for key in recipient if key != "project"}
                decision = push_planner_delivery(delivery, "hello", **live, input_state={"draft": ""}, runner=runner)
                self.assertEqual(decision, {"push": False, "mode": "pull_only",
                                            "reason": "endpoint_routing_unsupported", "sent": False})
        self.assertEqual(calls, [])

    def test_push_to_a_tmux_pane_targets_the_endpoint_socket(self):
        recipient = {**SERVER_A, "recipient_endpoint": "tmux:/tmp/tmux-a", "recipient_pane": "%3"}
        calls, runner = self.recorder(stdout="%3\t0\tclaude\n")
        self.assertEqual(self.push(recipient, runner)["sent"], True)
        self.assertEqual([command[:3] for command, _, _ in calls], [["tmux", "-S", "/tmp/tmux-a"]] * 3)


class JobRecoveryTests(ReconcileTestCase):
    OWNER = {"owner_session": "main", "owner_generation": 1, "attempt_id": 1, "contract_fingerprint": "fp"}

    def jobs(self, **config):
        return DelegationJobs(self.db, profile="", now_fn=self.clock, config=OcxConfig(
            **{"background_delegation_enabled": True, "background_global_slots": 4, "background_owner_slots": 4,
               **config}))

    def start(self, jobs, key, **claim):
        jobs.submit_job(**self.OWNER, project="demo", task_id=key, request_key=key, payload={"k": key})
        return jobs.claim_job(**claim)

    def held(self):
        return {row["job_id"] for row in self.query("SELECT job_id FROM delegation_jobs WHERE slot_held=1")}

    def test_only_proven_dead_workers_release_their_slots(self):
        jobs = self.jobs()
        dead = self.start(jobs, "dead", worker_pid=11, boot_identity="boot-1")
        alive = self.start(jobs, "alive", worker_pid=22, boot_identity="boot-1")
        rebooted = self.start(jobs, "rebooted", worker_pid=22, boot_identity="boot-0")
        unknown = self.start(jobs, "unknown")
        report = jobs.reconcile_jobs(boot_identity="boot-1", pid_alive=lambda pid: pid == 22)
        self.assertEqual(report["counts"], {"recovered": 2, "released": 0, "alive": 1, "unverified": 1})
        self.assertEqual({item["job_id"]: item["reason"] for item in report["recovered"]},
                         {dead["job_id"]: "worker_dead", rebooted["job_id"]: "boot_identity_changed"})
        self.assertEqual(self.held(), {alive["job_id"], unknown["job_id"]})
        for job, reason in ((dead, "worker_dead"), (rebooted, "boot_identity_changed")):
            status = jobs.get_status(job["job_id"])
            self.assertEqual((status["state"], status["terminal_state"], status["error"]), ("failed", "crashed", reason))
        self.assertEqual(self.query("SELECT recovery_reason FROM delegation_jobs WHERE job_id=?",
                                    (dead["job_id"],)), [{"recovery_reason": "worker_dead"}])

    def test_crashed_jobs_are_never_replayed_and_results_are_kept(self):
        jobs = self.jobs()
        done = self.start(jobs, "done", worker_pid=11)
        jobs.record_result(done["job_id"], **self.OWNER, claim_token=done["claim_token"], state="succeeded",
                           result={"answer": 42})
        crashed = self.start(jobs, "crashed", worker_pid=12)
        cancelled = self.start(jobs, "cancelled", worker_pid=13)
        jobs.cancel_job(cancelled["job_id"])
        report = jobs.reconcile_jobs(pid_alive=lambda pid: False)
        self.assertEqual(report["released"], [{"job_id": cancelled["job_id"], "reason": "worker_dead"}])
        self.assertEqual(self.held(), set())
        self.assertEqual(jobs.get_status(done["job_id"])["result"], {"answer": 42})
        self.assertEqual(jobs.get_status(done["job_id"])["state"], "succeeded")
        self.assertEqual(jobs.get_status(cancelled["job_id"])["state"], "cancelled")
        self.assertIsNone(jobs.claim_job())
        late = jobs.record_result(crashed["job_id"], **self.OWNER, claim_token=crashed["claim_token"],
                                  state="succeeded", result={"late": True})
        self.assertEqual((late["accepted"], late["reason"]), (False, "job_not_running"))
        self.assertIsNone(jobs.get_status(crashed["job_id"])["result"])
        self.assertEqual(jobs.reconcile_jobs(pid_alive=lambda pid: False)["counts"],
                         {"recovered": 0, "released": 0, "alive": 0, "unverified": 0})

    def test_execution_deadline_ends_an_unverifiable_worker_but_keeps_its_slot(self):
        # CP06: a deadline ends the job; only proof that the worker stopped frees the slot.
        jobs = self.jobs()
        job = self.start(jobs, "slow", execution_ttl=60)
        self.assertEqual(jobs.reconcile_jobs()["unverified"], [job["job_id"]])
        self.now += 60
        report = jobs.reconcile_jobs()
        self.assertEqual(report["recovered"], [{"job_id": job["job_id"], "reason": "execution_deadline_expired"}])
        self.assertEqual(report["unverified"], [job["job_id"]])
        self.assertEqual(jobs.get_status(job["job_id"])["terminal_state"], "timed_out")
        self.assertEqual(self.held(), {job["job_id"]})
        self.assertEqual(jobs.reconcile_jobs()["counts"], {"recovered": 0, "released": 0, "alive": 0, "unverified": 1})
        late = jobs.record_result(job["job_id"], **self.OWNER, claim_token=job["claim_token"], state="succeeded")
        self.assertEqual((late["accepted"], late["reason"]), (False, "job_not_running"))
        self.assertEqual(self.held(), set())  # the late exit proves that the worker stopped

    def test_deadline_keeps_the_slot_of_a_live_worker_until_it_dies(self):
        # Blocker 2 (CP06): a passed execution deadline never releases the slot of a live worker.
        jobs = self.jobs(background_global_slots=1, background_owner_slots=1)
        jobs.submit_job(**self.OWNER, project="demo", task_id="busy", request_key="busy", payload={},
                        reserved_cost=3.0)
        job = jobs.claim_job(worker_pid=77, execution_ttl=10)
        waiting = jobs.submit_job(**self.OWNER, project="demo", task_id="next", request_key="next", payload={})
        self.now += 10
        probed = []

        def alive(pid):
            probed.append(pid)
            return True

        report = jobs.reconcile_jobs(pid_alive=alive)
        self.assertEqual(probed, [77])
        self.assertEqual((report["recovered"], report["alive"]),
                         ([{"job_id": job["job_id"], "reason": "execution_deadline_expired"}], [job["job_id"]]))
        self.assertEqual(self.query("SELECT slot_held, reserved_cost FROM delegation_jobs WHERE job_id=?",
                                    (job["job_id"],)), [{"slot_held": 1, "reserved_cost": 3.0}])
        self.assertEqual(jobs.get_status(job["job_id"])["state"], "failed")
        self.assertIsNone(jobs.claim_job())
        self.assertEqual(jobs.get_status(waiting["job_id"])["reason"], "global_capacity")
        report = jobs.reconcile_jobs(pid_alive=lambda pid: False)
        self.assertEqual(report["released"], [{"job_id": job["job_id"], "reason": "worker_dead"}])
        self.assertEqual(self.held(), set())
        self.assertEqual(jobs.get_status(job["job_id"])["spent_cost"], 3.0)
        self.assertEqual(jobs.claim_job()["job_id"], waiting["job_id"])


class ReconcilerIntegrationTests(ReconcileTestCase):
    def test_background_reconcile_reports_counts_and_keeps_in_flight_work(self):
        jobs = DelegationJobs(self.db, profile="", now_fn=self.clock,
                              config=OcxConfig(background_delegation_enabled=True, background_owner_slots=2))
        owner = {"owner_session": "main", "owner_generation": 1, "attempt_id": 1, "contract_fingerprint": "fp"}
        for key in ("live", "dead"):
            jobs.submit_job(**owner, project="demo", task_id=key, request_key=key, payload={})
        live_job = jobs.claim_job(worker_pid=1)
        jobs.claim_job(worker_pid=2)
        lapsed = self.put("lapsed", ttl_sec=600)
        self.claimed(lease_ttl=10)
        leased = self.put("leased", ttl_sec=600)
        _, fence = self.claimed(lease_ttl=100)
        waiting = self.put("waiting", ttl_sec=600)
        self.now += 10

        report = reconcile_background_state(self.db, profile="", config=DISABLED, now_fn=self.clock,
                                            pid_alive=lambda pid: pid == 1)
        self.assertEqual(report["jobs"], {"recovered": 1, "released": 0, "alive": 1, "unverified": 0})
        self.assertEqual((report["inbox"]["released"], report["inbox"]["outstanding"],
                          report["inbox"]["needs_reconciliation"], report["inbox"]["unresolved"]), (1, 3, 0, 0))
        self.assertEqual([change["delivery_id"] for change in report["inbox_changes"]], [lapsed])
        self.assertEqual(jobs.get_status(live_job["job_id"])["state"], "running")
        self.assertEqual(self.inbox.confirm_receipt(leased, **fence)["status"], "receipt_confirmed")
        self.assertEqual(self.stored_status(waiting), "pending")


if __name__ == "__main__":
    unittest.main()
