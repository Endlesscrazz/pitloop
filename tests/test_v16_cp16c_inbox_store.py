"""16-C (CP05-CP07) config flags, schema migration, DelegationJobs and PlannerInbox store primitives.

Offline only: real SQLite files in a temporary directory, an injected clock, no process or network.
"""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import os
import unittest
from unittest import mock

from ocx import schema
from ocx.config import load_config, save_config
from ocx.delegate_jobs import DelegationJobs, DeliveryRefused, PlannerInbox, job_handle_profile
from ocx.schema import OcxConfig, ensure_delegation_jobs_schema, ensure_planner_delivery_schema

T0 = 1_000_000.0
ENABLED = OcxConfig(background_delegation_enabled=True)
DISABLED = OcxConfig()
DEFAULTS = {
    "background_delegation_enabled": False, "profile_recommendation_mode": "off",
    "background_global_slots": 2, "background_owner_slots": 1, "background_budget_cap": None,
}
RECIPIENT = {"project": "demo", "recipient_endpoint": "/tmp/herdr-a.sock", "recipient_session": "main",
             "recipient_pane": "w1:p1", "recipient_generation": 1}
IDENTITY = {"task_id": "task-1", "attempt_id": 2, "contract_fingerprint": "fp-1"}

# The queue exactly as the unmerged v1.6 R2 push-delivery build created it.
LEGACY_DDL = """
CREATE TABLE planner_delivery_queue (
    delivery_id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL, project TEXT NOT NULL,
    event_id TEXT NOT NULL, request_id TEXT NOT NULL,
    recipient_pane TEXT NOT NULL, recipient_generation INTEGER NOT NULL,
    recipient_session TEXT NOT NULL, message TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('decision', 'completion', 'routine')),
    created_at REAL NOT NULL, expires_at REAL NOT NULL,
    age_counter INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', claim_token TEXT,
    claimed_at REAL, delivered_at REAL,
    UNIQUE (profile, event_id, recipient_pane, recipient_generation)
);
CREATE TABLE planner_delivery_events (
    lifecycle_id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER NOT NULL REFERENCES planner_delivery_queue(delivery_id),
    profile TEXT NOT NULL, project TEXT NOT NULL,
    event_id TEXT NOT NULL, request_id TEXT NOT NULL,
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


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "ocx.db"
        self.now = T0

    def clock(self):
        return self.now

    def query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(sql, parameters)]

    def assertRefused(self, reason, call, *args, **kwargs):
        with self.assertRaises(DeliveryRefused) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.reason, reason)


class ConfigTests(StoreTestCase):
    def parse(self, defaults):
        path = self.root / "config.json"
        path.write_text(json.dumps({"defaults": defaults}))
        return load_config(path)

    def test_defaults_are_off_and_serialized(self):
        config = self.parse({})
        self.assertEqual(config, OcxConfig())
        self.assertEqual({key: config.to_dict()["defaults"][key] for key in DEFAULTS}, DEFAULTS)

    def test_valid_values_survive_a_save_and_load(self):
        for values in (
            {"background_delegation_enabled": True, "profile_recommendation_mode": "observe",
             "background_global_slots": 32, "background_owner_slots": 4, "background_budget_cap": 2.5},
            {**DEFAULTS, "background_global_slots": 1, "background_budget_cap": 0},
        ):
            with self.subTest(values=values):
                config = self.parse(values)
                self.assertEqual({key: getattr(config, key) for key in values}, values)
                self.assertEqual(load_config(save_config(config, self.root / "saved.json")), config)

    def test_invalid_values_name_the_key(self):
        for key, values in {
            "background_delegation_enabled": [1, "true", None],
            "profile_recommendation_mode": ["on", "", None, True, []],
            "background_global_slots": [0, 33, True, 2.0, "2", None],
            "background_owner_slots": [0, 33, False, 1.5, "1", None],
            "background_budget_cap": [-0.01, True, "1", float("inf"), float("nan"), 10 ** 400],
        }.items():
            for value in values:
                with self.subTest(key=key, value=str(value)[:20]), self.assertRaisesRegex(ValueError, f"defaults.{key}"):
                    self.parse({key: value})


class SchemaTests(StoreTestCase):
    def legacy(self, connection):
        connection.executescript(LEGACY_DDL)
        rows = [  # delivery_id, session, status, delivered_at, lifecycle events
            (3, "main", "pending", None, ("queued",)),
            (5, "", "sending", None, ("queued",)),
            (8, "main", "delivered", T0, ("queued", "delivery")),
            (9, "main", "delivered", T0, ("queued", "delivery", "acknowledgement")),
            (12, "main", "delivered", T0, ("queued", "delivery", "acknowledgement", "useful_action")),
            (13, "main", "unanswered", None, ("queued", "unanswered")),
        ]
        for delivery_id, session, status, delivered_at, events in rows:
            connection.execute(
                "INSERT INTO planner_delivery_queue (delivery_id, profile, project, event_id, request_id, "
                "recipient_pane, recipient_generation, recipient_session, message, priority, created_at, expires_at, "
                "max_attempts, status, claim_token, delivered_at) VALUES (?,'','demo',?,?,'w1:p1',1,?,'msg','routine',"
                "?,?,3,?,'old-token',?)",
                (delivery_id, f"e{delivery_id}", f"r{delivery_id}", session, T0, T0 + 900, status, delivered_at))
            for kind in events:
                connection.execute(
                    "INSERT INTO planner_delivery_events (delivery_id, profile, project, event_id, request_id, "
                    "recipient_pane, recipient_generation, kind, created_at) VALUES (?,'','demo',?,?,'w1:p1',1,?,?)",
                    (delivery_id, f"e{delivery_id}", f"r{delivery_id}", kind, T0))
        connection.execute("UPDATE sqlite_sequence SET seq=40 WHERE name='planner_delivery_queue'")
        connection.commit()

    def test_fresh_schema_is_idempotent_and_never_commits_the_caller(self):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("BEGIN")
            for _ in range(2):
                ensure_delegation_jobs_schema(connection)
                ensure_planner_delivery_schema(connection)
            self.assertTrue(connection.in_transaction)
            connection.rollback()
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0], 0)

    def test_old_jobs_table_gains_late_columns(self):
        with closing(sqlite3.connect(self.db)) as connection:
            late = ("lease_path", "backend_pgid", "execution_deadline")
            lines = schema.DELEGATION_JOBS_DDL.splitlines()
            connection.executescript("\n".join(
                line for line in lines if not line.strip().startswith(late)))
            ensure_delegation_jobs_schema(connection)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(delegation_jobs)")}
            self.assertLessEqual(set(late), columns)

    def test_legacy_migration_preserves_ids_events_and_foreign_keys(self):
        for foreign_keys in ("OFF", "ON"):
            with self.subTest(foreign_keys=foreign_keys), closing(sqlite3.connect(":memory:")) as connection:
                connection.execute(f"PRAGMA foreign_keys={foreign_keys}")
                self.legacy(connection)
                events = connection.execute("SELECT * FROM planner_delivery_events ORDER BY 1").fetchall()
                # Every store runs SQLITE_DDL first, which adds new child tables beside the old queue.
                connection.executescript(schema.SQLITE_DDL)
                ensure_planner_delivery_schema(connection)
                connection.commit()
                before = connection.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
                ensure_planner_delivery_schema(connection)
                self.assertEqual(connection.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall(), before)

                self.assertEqual(
                    connection.execute("SELECT * FROM planner_delivery_events ORDER BY 1").fetchall(), events)
                self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(connection.execute(
                    "SELECT name FROM sqlite_master WHERE sql LIKE '%\\_\\_legacy%' ESCAPE '\\'").fetchall(), [])
                self.assertEqual(connection.execute(
                    "SELECT delivery_id, status, binding_unresolved, recipient_endpoint, logical_request_key, "
                    "claim_token FROM planner_delivery_queue ORDER BY delivery_id").fetchall(), [
                        (3, "pending", 1, "", "r3", None), (5, "ambiguous", 1, "", "r5", None),
                        (8, "ambiguous", 1, "", "r8", None), (9, "acked", 1, "", "r9", None),
                        (12, "acted", 1, "", "r12", None), (13, "expired", 1, "", "r13", None)])

    def test_migrated_rows_are_visible_but_never_claimed_and_ids_are_not_reused(self):
        with closing(sqlite3.connect(self.db)) as connection:
            self.legacy(connection)
        inbox = PlannerInbox(self.db, profile="", config=ENABLED, now_fn=self.clock)
        self.assertIsNone(inbox.claim(**RECIPIENT))
        item = inbox.status(delivery_id=3)["items"][0]
        self.assertEqual((item["status"], item["reason"]), ("pending", "binding_unresolved"))
        new = inbox.enqueue(**RECIPIENT, event_id="e3", request_id="r3b", message="new")
        self.assertEqual(new["delivery_id"], 41)
        self.assertEqual(inbox.claim(**RECIPIENT)["delivery_id"], 41)

    def test_a_complete_address_in_an_unleased_schema_stays_claimable(self):
        with closing(sqlite3.connect(self.db)) as connection:
            self.legacy(connection)
            connection.execute("ALTER TABLE planner_delivery_queue ADD COLUMN recipient_endpoint TEXT")
            connection.execute("UPDATE planner_delivery_queue SET recipient_endpoint=? WHERE delivery_id IN (3, 5)",
                               (RECIPIENT["recipient_endpoint"],))
            connection.commit()
        inbox = PlannerInbox(self.db, profile="", config=DISABLED, now_fn=self.clock)
        self.assertEqual(
            self.query("SELECT delivery_id FROM planner_delivery_queue WHERE binding_unresolved=0"), [{"delivery_id": 3}])
        self.assertEqual(inbox.claim(**RECIPIENT)["delivery_id"], 3)

    def test_failed_migration_leaves_the_legacy_database_unchanged(self):
        with closing(sqlite3.connect(self.db)) as connection:
            self.legacy(connection)
            connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute("UPDATE planner_delivery_queue SET priority='bogus' WHERE delivery_id=13")
            connection.commit()
            connection.execute("PRAGMA ignore_check_constraints=OFF")
            before = list(connection.iterdump())
            with self.assertRaises(sqlite3.IntegrityError):
                ensure_planner_delivery_schema(connection)
            self.assertFalse(connection.in_transaction)
            self.assertEqual(list(connection.iterdump()), before)


class InboxTestCase(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.inbox = self.open()

    def open(self, config=ENABLED, **options):
        return PlannerInbox(self.db, profile="", config=config, now_fn=self.clock, **options)

    def put(self, event="e1", *, inbox=None, **changes):
        arguments = {**RECIPIENT, **IDENTITY, "event_id": event, "request_id": f"req-{event}", "message": "m", **changes}
        return (inbox or self.inbox).enqueue(**arguments)["delivery_id"]

    @staticmethod
    def fence(item, **changes):
        names = ("claim_token", "request_id", *RECIPIENT, *IDENTITY)
        return {**{name: item[name] for name in names}, **changes}

    def claimed(self, **options):
        item = self.inbox.claim(**RECIPIENT, **options)
        return item["delivery_id"], self.fence(item)


class EnqueueTests(InboxTestCase):
    def test_disabled_intake_rejects_new_work_but_drains_accepted_work(self):
        accepted = self.put("old")
        disabled = self.open(DISABLED)
        with self.assertRaisesRegex(ValueError, "background_delegation_disabled"):
            self.put("new", inbox=disabled)
        self.assertEqual(self.put("old", inbox=disabled), accepted)
        drained = self.put("job-done", inbox=disabled, allow_drain_internal=True)
        for expected in (accepted, drained):
            item = disabled.claim(**RECIPIENT)
            self.assertEqual(item["delivery_id"], expected)
            disabled.confirm_receipt(expected, **self.fence(item))
            disabled.submit_action(expected, action_payload={"done": True}, **self.fence(item))
        self.assertEqual(disabled.status()["outstanding"], 0)

    def test_same_pane_on_two_servers_is_two_deliveries(self):
        other_server = {"recipient_endpoint": "/tmp/herdr-b.sock"}
        other_session = {"recipient_session": "side"}
        ids = {self.put(), self.put(**other_server), self.put(**other_session), self.put(project="other"),
               self.put(recipient_generation=2)}
        self.assertEqual(len(ids), 5)
        self.assertEqual(self.put(), min(ids))
        item = self.inbox.claim(**{**RECIPIENT, **other_server})
        self.assertEqual(item["recipient_endpoint"], "/tmp/herdr-b.sock")
        self.assertIsNone(self.inbox.claim(**{**RECIPIENT, **other_server}))

    def test_incomplete_binding_changed_payload_and_bad_values_are_refused(self):
        for name, value in (("recipient_endpoint", ""), ("recipient_session", "  "), ("recipient_pane", None),
                            ("recipient_generation", 0), ("recipient_generation", True)):
            with self.subTest(name=name, value=value), self.assertRaisesRegex(ValueError, "ambiguous_recipient_binding"):
                self.put(**{name: value})
        self.put()
        with self.assertRaisesRegex(ValueError, "delivery_event_payload_mismatch"):
            self.put(message="different")
        for change in ({"priority": "urgent"}, {"ttl_sec": 0}, {"ttl_sec": float("nan")}, {"max_attempts": 0}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.put("bad", **change)
        self.assertEqual(len(self.query("SELECT * FROM planner_delivery_queue")), 1)


class ClaimTests(InboxTestCase):
    def test_priority_order_then_deadline(self):
        self.put("routine", priority="routine")
        self.put("completion", priority="completion")
        self.put("late", priority="decision", ttl_sec=500)
        self.put("soon", priority="decision", ttl_sec=400)
        order = [self.inbox.claim(**RECIPIENT)["event_id"] for _ in range(4)]
        self.assertEqual(order, ["soon", "late", "completion", "routine"])
        self.assertIsNone(self.inbox.claim(**RECIPIENT))

    def test_aging_lifts_an_old_routine_item_above_new_decisions(self):
        inbox = self.open(aging_sec=60)
        self.put("routine", priority="routine")
        self.now += 119
        self.put("decision-1", priority="decision", ttl_sec=60)
        self.assertEqual(inbox.claim(**RECIPIENT)["event_id"], "decision-1")
        self.now += 1
        self.put("decision-2", priority="decision", ttl_sec=60)
        item = inbox.claim(**RECIPIENT)
        self.assertEqual((item["event_id"], item["age_counter"]), ("routine", 2))

    def test_lease_is_bounded_by_the_deadline_and_expired_items_are_skipped(self):
        self.put("short", ttl_sec=100)
        self.put("dead", ttl_sec=10)
        self.now += 10
        item = self.inbox.claim(**RECIPIENT, lease_ttl=900)
        self.assertEqual((item["event_id"], item["lease_expires_at"]), ("short", T0 + 100))
        self.assertIsNone(self.inbox.claim(**RECIPIENT))
        self.assertEqual(self.query("SELECT status FROM planner_delivery_queue WHERE event_id='dead'"),
                         [{"status": "expired"}])
        self.now = T0 + 100
        self.assertIsNone(self.inbox.claim(**RECIPIENT))
        self.assertEqual({i["status"] for i in self.inbox.status()["items"]}, {"expired"})

    def test_only_the_exact_recipient_can_claim(self):
        self.put()
        for name, value in (("project", "x"), ("recipient_endpoint", "x"), ("recipient_session", "x"),
                            ("recipient_pane", "x"), ("recipient_generation", 2)):
            with self.subTest(name=name):
                self.assertIsNone(self.inbox.claim(**{**RECIPIENT, name: value}))
        foreign = PlannerInbox(self.db, profile="other", config=ENABLED, now_fn=self.clock)
        self.assertIsNone(foreign.claim(**RECIPIENT))
        self.assertEqual(self.query("SELECT * FROM planner_delivery_claim_attempts"), [])

    def test_unresolved_binding_is_never_claimed_even_with_a_matching_address(self):
        delivery_id = self.put()
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE planner_delivery_queue SET binding_unresolved=1")
        self.assertIsNone(self.inbox.claim(**RECIPIENT))
        self.assertEqual(self.inbox.status(delivery_id=delivery_id)["items"][0]["reason"], "binding_unresolved")

    def test_concurrent_claims_never_share_an_item(self):
        for number in range(5):
            self.put(f"e{number}")
        barrier, claims, errors = threading.Barrier(8), [], []

        def worker():
            try:
                inbox = self.open()
                barrier.wait(10)
                claims.append(inbox.claim(**RECIPIENT))
            except Exception as error:  # surfaced below
                errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])
        won = [item["delivery_id"] for item in claims if item is not None]
        self.assertEqual((len(claims), len(won), len(set(won))), (8, 5, 5))

    def test_retries_append_attempts_and_stop_at_the_limit(self):
        delivery_id = self.put(max_attempts=2)
        first = self.inbox.claim(**RECIPIENT, lease_ttl=10)
        self.assertIsNone(self.inbox.claim(**RECIPIENT))
        self.now += 10
        self.assertEqual(self.inbox.status()["items"][0]["reason"], "lease_expired")
        second = self.inbox.claim(**RECIPIENT, lease_ttl=10)
        self.assertEqual(second["delivery_id"], delivery_id)
        self.assertNotEqual(first["claim_token"], second["claim_token"])
        self.now += 10
        self.assertIsNone(self.inbox.claim(**RECIPIENT))
        attempts = self.query("SELECT * FROM planner_delivery_claim_attempts ORDER BY attempt_seq")
        self.assertEqual([(a["outcome"], a["reconciled_at"]) for a in attempts],
                         [("lease_expired", T0 + 10), ("lease_expired", T0 + 20)])
        self.assertEqual([e["kind"] for e in self.query("SELECT kind FROM planner_delivery_events ORDER BY lifecycle_id")],
                         ["queued", "failed"])
        self.assertEqual(self.inbox.status()["items"][0]["reason"], "attempts_exhausted")

    def test_claim_alone_is_not_receipt_or_action_evidence(self):
        self.put()
        self.claimed()
        self.assertEqual(self.query("SELECT * FROM planner_delivery_actions"), [])
        self.assertEqual(self.query("SELECT delivered_at FROM planner_delivery_queue"), [{"delivered_at": None}])


class FencedWriteTests(InboxTestCase):
    def operations(self):
        return (("confirm", self.inbox.confirm_receipt, {}), ("ack", self.inbox.ack, {}),
                ("action", self.inbox.submit_action, {"action_payload": {"go": 1}}))

    def test_wrong_recipient_identity_or_token_is_refused_at_every_step(self):
        self.put()
        delivery_id, fence = self.claimed()
        changes = [("binding_mismatch", name, value) for name, value in (
            ("project", "x"), ("recipient_endpoint", "x"), ("recipient_session", "x"), ("recipient_pane", "x"),
            ("recipient_generation", 2))]
        changes += [("identity_mismatch", name, value) for name, value in (
            ("request_id", "x"), ("task_id", "x"), ("attempt_id", 3), ("contract_fingerprint", "x"))]
        changes += [("stale_claim", "claim_token", "x"), ("stale_claim", "claim_token", None)]
        for receipt in (False, True):
            if receipt:
                self.inbox.confirm_receipt(delivery_id, **fence)
            for label, call, extra in self.operations():
                for reason, name, value in changes:
                    with self.subTest(receipt=receipt, call=label, field=name):
                        self.assertRefused(reason, call, delivery_id, **extra, **{**fence, name: value})
        self.assertEqual(self.query("SELECT * FROM planner_delivery_actions"), [])
        self.assertRefused("unknown_delivery", self.inbox.ack, 999, **fence)

    def test_expired_and_superseded_leases_are_refused(self):
        # CP07 / Pitloop-control-plane-v1.6-v1.7.md L108/L132: only a lease that lapsed before receipt is retried.
        self.put()
        delivery_id, old = self.claimed(lease_ttl=10)
        self.now += 10
        for label, call, extra in self.operations():
            with self.subTest(call=label, stage="expired"):
                self.assertRefused("lease_expired", call, delivery_id, **extra, **old)
        _, new = self.claimed(lease_ttl=10)
        for label, call, extra in self.operations():
            with self.subTest(call=label, stage="superseded"):
                self.assertRefused("stale_claim", call, delivery_id, **extra, **old)
        self.assertEqual(self.inbox.confirm_receipt(delivery_id, **new)["status"], "receipt_confirmed")
        self.now += 10
        for label, call, extra in self.operations():
            with self.subTest(call=label, stage="expired_after_receipt"):
                self.assertRefused("lease_expired", call, delivery_id, **extra, **new)
        self.assertIsNone(self.inbox.claim(**RECIPIENT))
        self.assertEqual(self.query("SELECT status, claim_token FROM planner_delivery_queue"),
                         [{"status": "ambiguous", "claim_token": None}])
        for label, call, extra in self.operations():
            with self.subTest(call=label, stage="settled_after_receipt"):
                self.assertRefused("stale_claim", call, delivery_id, **extra, **new)

    def test_fence_reads_the_clock_after_it_holds_the_write_lock(self):
        self.put()
        delivery_id, fence = self.claimed(lease_ttl=10)

        def clock():
            with closing(sqlite3.connect(self.db, timeout=0)) as other:
                with self.assertRaises(sqlite3.OperationalError):
                    other.execute("BEGIN IMMEDIATE")
            return T0 + 10

        inbox = PlannerInbox(self.db, profile="", config=ENABLED, now_fn=clock)
        self.assertRefused("lease_expired", inbox.confirm_receipt, delivery_id, **fence)

    def test_ack_and_action_need_a_confirmed_receipt_and_award_no_credit(self):
        self.put()
        delivery_id, fence = self.claimed()
        self.assertRefused("receipt_not_confirmed", self.inbox.ack, delivery_id, **fence)
        self.assertRefused("receipt_not_confirmed", self.inbox.submit_action, delivery_id,
                           action_payload={"go": 1}, **fence)
        for _ in range(2):
            self.inbox.confirm_receipt(delivery_id, **fence)
        self.assertEqual(self.query("SELECT receipt_confirmed_at, outcome FROM planner_delivery_claim_attempts"),
                         [{"receipt_confirmed_at": T0, "outcome": "receipt_confirmed"}])
        self.now += 1
        acked = self.inbox.ack(delivery_id, **fence)
        self.assertEqual((acked["ack_at"], acked["action_at"], acked["credit_awarded"], acked["credit_source"]),
                         (T0 + 1, None, 0, "none"))
        self.now += 1
        acted = self.inbox.submit_action(delivery_id, action_payload={"go": 1, "credit_awarded": 1}, **fence)
        self.assertEqual((acted["ack_at"], acted["action_at"], acted["credit_awarded"], acted["credit_source"]),
                         (T0 + 1, T0 + 2, 0, "ungraded"))
        self.assertEqual(self.inbox.status()["items"][0]["status"], "acted")

    def test_logical_key_deduplicates_actions_across_retries_and_resends(self):
        # CP07 / Pitloop-control-plane-v1.6-v1.7.md L108/L132: retry only before receipt; dedup across re-sends.
        self.put("e1", logical_request_key="approve-merge")
        delivery_id, fence = self.claimed(lease_ttl=10)
        self.now += 10
        retry_id, retry = self.claimed(lease_ttl=10)
        self.assertEqual(retry_id, delivery_id)
        self.assertRefused("stale_claim", self.inbox.confirm_receipt, delivery_id, **fence)
        self.inbox.confirm_receipt(delivery_id, **retry)
        self.inbox.ack(delivery_id, **retry)
        first = self.inbox.submit_action(delivery_id, action_payload={"merge": True}, **retry)
        self.assertFalse(first["duplicate"])
        self.put("e2", logical_request_key="approve-merge")
        resent_id, resent = self.claimed()
        self.inbox.confirm_receipt(resent_id, **resent)
        second = self.inbox.submit_action(resent_id, action_payload={"merge": False}, **resent)
        self.assertEqual((second["duplicate"], second["payload_matches"], second["delivery_id"]),
                         (True, False, delivery_id))
        self.assertEqual(self.query("SELECT action_payload_json, claim_token FROM planner_delivery_actions"),
                         [{"action_payload_json": '{"merge":true}', "claim_token": retry["claim_token"]}])
        self.assertIsNone(self.inbox.claim(**RECIPIENT))
        acked_id = self.put("e3", logical_request_key="approve-deploy")
        _, acked = self.claimed(lease_ttl=10)
        self.inbox.confirm_receipt(acked_id, **acked)
        self.inbox.ack(acked_id, **acked)
        self.now += 10
        self.assertIsNone(self.inbox.claim(**RECIPIENT))
        self.assertEqual(self.query("SELECT status FROM planner_delivery_queue WHERE delivery_id=?", (acked_id,)),
                         [{"status": "ambiguous"}])
        self.assertEqual(self.query("SELECT COUNT(*) AS n FROM planner_delivery_actions WHERE action_at IS NOT NULL"),
                         [{"n": 1}])

    def test_outcome_after_the_deadline_matches_the_evidence(self):
        # Owner ruling, Shreyas 2026-12-17T19:37Z: "receipt evidence wins" (replaces review #212 blocker 4
        # and the deadline clause of review #215 blocker 1). Without an action, a passed deadline is
        # `expired` only without a receipt; a receipted or acknowledged item is `ambiguous`. Evidence stays.
        for event, steps in (("a", 0), ("b", 1), ("c", 2)):
            self.put(event, ttl_sec=50)
            delivery_id, fence = self.claimed()
            for step in (self.inbox.confirm_receipt, self.inbox.ack)[:steps]:
                step(delivery_id, **fence)
        self.now += 50
        items = self.inbox.status()["items"]
        derived = [item["status"] for item in items]
        self.assertEqual(derived, ["expired", "ambiguous", "ambiguous"])
        self.assertEqual([(item["reason"], item["needs_reconciliation"]) for item in items],
                         [("deadline_expired", False), ("died_after_receipt", True), ("died_after_receipt", True)])
        self.assertIsNone(self.inbox.claim(**RECIPIENT))
        stored = self.query("SELECT status FROM planner_delivery_queue ORDER BY delivery_id")
        self.assertEqual([row["status"] for row in stored], derived)
        self.assertEqual(self.inbox.status()["outstanding"], 0)
        attempts = self.query("SELECT outcome, receipt_confirmed_at FROM planner_delivery_claim_attempts "
                              "ORDER BY delivery_id")
        self.assertEqual([(a["outcome"], a["receipt_confirmed_at"]) for a in attempts],
                         [("expired", None), ("ambiguous", T0), ("ambiguous", T0)])
        self.assertEqual(self.query("SELECT ack_at, action_at, credit_awarded FROM planner_delivery_actions"),
                         [{"ack_at": T0, "action_at": None, "credit_awarded": 0}])


class CreditTests(InboxTestCase):
    KEY = {"project": "demo", "logical_request_key": "req-e1"}

    def act(self):
        self.put(ttl_sec=100)
        delivery_id, fence = self.claimed()
        self.inbox.confirm_receipt(delivery_id, **fence)
        self.inbox.submit_action(delivery_id, action_payload={"go": 1}, **fence)
        return delivery_id, fence

    def test_only_a_correct_grade_before_the_deadline_awards_credit(self):
        for correct, delay, credit in ((True, 99, 1), (False, 1, 0), (True, 100, 0)):
            with self.subTest(correct=correct, delay=delay):
                self.db = self.root / f"{correct}-{delay}.db"
                self.now, self.inbox = T0, self.open()
                delivery_id, fence = self.act()
                self.now += delay
                graded = self.inbox.record_evaluator_grade(**self.KEY, evaluator="eval-1", correct=correct)
                self.assertEqual((graded["credit_awarded"], graded["credit_source"]), (credit, "external_evaluator"))
                if delay < 100:  # A repeated self-report cannot reset or raise the grade.
                    again = self.inbox.submit_action(delivery_id, action_payload={"go": 2}, **fence)
                    self.assertEqual((again["duplicate"], again["credit_awarded"], again["credit_source"]),
                                     (True, credit, "external_evaluator"))

    def test_grade_needs_persisted_evidence_and_an_external_evaluator(self):
        grade = self.inbox.record_evaluator_grade
        self.assertRefused("no_recorded_action", grade, **self.KEY, evaluator="eval-1", correct=True)
        self.act()
        self.assertRefused("self_grade_refused", grade, **self.KEY, evaluator="w1:p1", correct=True)
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE planner_delivery_claim_attempts SET receipt_confirmed_at=NULL")
        self.assertRefused("missing_evidence", grade, **self.KEY, evaluator="eval-1", correct=True)
        self.assertEqual(self.query("SELECT credit_awarded, credit_source FROM planner_delivery_actions"),
                         [{"credit_awarded": 0, "credit_source": "ungraded"}])

    def test_grade_is_final(self):
        self.act()
        arguments = {**self.KEY, "evaluator": "eval-1", "verdict": {"score": 1}}
        first = self.inbox.record_evaluator_grade(**arguments, correct=False)
        self.now += 1
        self.assertEqual(self.inbox.record_evaluator_grade(**arguments, correct=False), first)
        self.assertRefused("already_graded", self.inbox.record_evaluator_grade, **arguments, correct=True)

    def test_legacy_record_keeps_the_observation_without_credit(self):
        delivery_id = self.put()
        for kind in ("acknowledgement", "useful_action"):
            recorded = self.inbox.record(delivery_id, kind, evidence={"credit_awarded": 1})
            self.assertEqual((recorded["credit_awarded"], recorded["credit_source"]), (0, "legacy_record"))
        self.assertEqual(self.query("SELECT action_at, credit_awarded, credit_source FROM planner_delivery_actions"),
                         [{"action_at": None, "credit_awarded": 0, "credit_source": "legacy_record"}])
        self.assertEqual([e["kind"] for e in self.query("SELECT kind FROM planner_delivery_events ORDER BY lifecycle_id")],
                         ["queued", "legacy_record:acknowledgement", "legacy_record:useful_action"])
        self.assertRefused("no_recorded_action", self.inbox.record_evaluator_grade, **self.KEY,
                           evaluator="eval-1", correct=True)
        # The observation does not block or replace the real fenced action.
        _, fence = self.claimed()
        self.inbox.confirm_receipt(delivery_id, **fence)
        acted = self.inbox.submit_action(delivery_id, action_payload={"go": 1}, **fence)
        self.assertEqual((acted["duplicate"], acted["credit_source"]), (False, "ungraded"))
        with self.assertRaises(ValueError):
            self.inbox.record(delivery_id, "credit")


class StatusTests(InboxTestCase):
    def test_ages_reasons_and_filters(self):
        first = self.put("e1")
        self.now += 30
        self.put("e2", project="other")
        self.now += 5
        status = self.inbox.status()
        self.assertEqual([(i["age_sec"], i["status"], i["reason"]) for i in status["items"]],
                         [(35.0, "pending", "awaiting_claim"), (5.0, "pending", "awaiting_claim")])
        self.assertEqual((status["outstanding"], status["oldest_outstanding_age_sec"]), (2, 35.0))
        self.assertEqual(self.inbox.status(project="other")["oldest_outstanding_age_sec"], 5.0)
        delivery_id, fence = self.claimed()
        self.assertEqual(delivery_id, first)
        self.assertEqual(self.inbox.status(delivery_id=first)["items"][0]["reason"], "leased")
        self.inbox.confirm_receipt(delivery_id, **fence)
        self.inbox.submit_action(delivery_id, action_payload={"go": 1}, **fence)
        self.assertEqual(self.inbox.status()["oldest_outstanding_age_sec"], 5.0)
        self.assertEqual(self.inbox.status(delivery_id=999),
                         {"items": [], "outstanding": 0, "oldest_outstanding_age_sec": None})

    def test_only_claim_returns_the_token(self):
        self.put()
        delivery_id, fence = self.claimed()
        token = fence["claim_token"]
        outputs = [self.inbox.status(), self.inbox.confirm_receipt(delivery_id, **fence),
                   self.inbox.ack(delivery_id, **fence),
                   self.inbox.submit_action(delivery_id, action_payload={"go": 1}, **fence), self.inbox.status(),
                   self.inbox.enqueue(**RECIPIENT, **IDENTITY, event_id="e1", request_id="req-e1", message="m")]
        for number, output in enumerate(outputs):
            with self.subTest(output=number):
                self.assertNotIn("claim_token", json.dumps(output))
                self.assertNotIn(token, json.dumps(output))


class DelegationJobsTests(StoreTestCase):
    OWNER = {"owner_session": "main", "owner_generation": 1, "attempt_id": 1, "contract_fingerprint": "fp"}

    def open(self, **config):
        return DelegationJobs(self.db, profile="personal", now_fn=self.clock,
                              config=OcxConfig(**{"background_delegation_enabled": True, **config}))

    def submit(self, jobs, key, **changes):
        return jobs.submit_job(**{**self.OWNER, "project": "demo", "task_id": "t1", "request_key": key,
                                  "payload": {"prompt": "read"}, **changes})

    def finish(self, jobs, claim, **changes):
        return jobs.record_result(claim["job_id"], **{**self.OWNER, "claim_token": claim["claim_token"],
                                                      "state": "succeeded", "result": {"ok": True}, **changes})

    def test_job_handles(self):
        self.assertEqual(job_handle_profile(self.submit(self.open(), "k")["job_id"]), "personal")
        self.assertEqual(job_handle_profile("job:-:" + "a" * 32), "")
        self.assertIsNone(job_handle_profile("a" * 32))
        for bad in ("", "job:", "job::" + "a" * 32, "job:p:short", "job:p:q:" + "a" * 32, None):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "invalid_job_handle"):
                job_handle_profile(bad)

    def test_submit_is_idempotent_and_gated(self):
        jobs = self.open()
        first = self.submit(jobs, "k")
        self.assertEqual((first["created"], first["state"], first["reason"]), (True, "queued", None))
        disabled = self.open(background_delegation_enabled=False)
        for store in (jobs, disabled):
            again = self.submit(store, "k")
            self.assertEqual((again["created"], again["job_id"]), (False, first["job_id"]))
        with self.assertRaisesRegex(ValueError, "request_key_payload_mismatch"):
            self.submit(jobs, "k", payload={"prompt": "other"})
        with self.assertRaisesRegex(ValueError, "background_delegation_disabled"):
            self.submit(disabled, "k2")
        self.assertIsNone(disabled.claim_job())
        self.assertEqual(disabled.get_status(first["job_id"])["reason"], "background_delegation_disabled")
        with self.assertRaisesRegex(ValueError, "unknown_job"):
            DelegationJobs(self.db, profile="other", config=ENABLED).get_status(first["job_id"])

    def test_global_and_owner_slots(self):
        jobs = self.open()
        self.submit(jobs, "a1")
        running = jobs.claim_job()
        self.assertEqual(self.submit(jobs, "a2")["reason"], "owner_capacity")
        self.assertIsNone(jobs.claim_job())
        self.submit(jobs, "b1", task_id="t2", owner_session="side")
        self.assertEqual(jobs.claim_job()["owner_session"], "side")
        third = self.submit(jobs, "c1", task_id="t3", owner_session="third")
        self.assertEqual(third["reason"], "global_capacity")
        self.assertIsNone(jobs.claim_job(job_id=third["job_id"]))
        self.assertTrue(self.finish(jobs, running)["accepted"])
        self.assertEqual(jobs.claim_job(job_id=third["job_id"])["state"], "running")

    def test_concurrent_claims_respect_the_owner_slot(self):
        for number in range(4):
            self.submit(self.open(), f"k{number}")
        barrier, claims = threading.Barrier(4), []

        def worker():
            jobs = self.open()
            barrier.wait(10)
            claims.append(jobs.claim_job())

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual((len(claims), sum(claim is not None for claim in claims)), (4, 1))

    def test_dependencies_gate_and_block(self):
        jobs = self.open()
        parent = self.submit(jobs, "parent")["job_id"]
        child = self.submit(jobs, "child", depends_on=[parent])
        self.assertEqual(child["reason"], "waiting_dependencies")
        claim = jobs.claim_job()
        self.assertEqual(claim["job_id"], parent)
        self.finish(jobs, claim)
        self.assertEqual(jobs.claim_job()["job_id"], child["job_id"])
        grandchild = self.submit(jobs, "grandchild", depends_on=[child["job_id"]])["job_id"]
        jobs.cancel_job(child["job_id"])
        self.assertIsNone(jobs.claim_job())
        self.assertEqual((jobs.get_status(grandchild)["state"], jobs.get_status(grandchild)["error"]),
                         ("blocked", "dependency_not_succeeded"))
        self.assertEqual(self.submit(jobs, "late", depends_on=[grandchild])["state"], "blocked")
        for error, changes in (("unknown_dependency", {"depends_on": ["missing"]}),
                               ("dependency_binding_mismatch", {"depends_on": [parent], "task_id": "t2"}),
                               ("distinct", {"depends_on": [parent, parent]})):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.submit(jobs, error, **changes)

    def test_budget_is_reserved_then_settled(self):
        jobs = self.open(background_budget_cap=10.0)
        self.assertEqual(self.submit(jobs, "unknown")["error"], "unbounded_cost")
        self.assertEqual(self.submit(jobs, "own-cap", reserved_cost=3, budget_cap=2)["error"], "budget_exhausted")
        self.submit(jobs, "a", reserved_cost=6)
        refused = self.submit(jobs, "b", reserved_cost=5)
        self.assertEqual((refused["state"], refused["error"], refused["reserved_cost"]),
                         ("refused", "budget_exhausted", 0))
        self.finish(jobs, jobs.claim_job(), spent_cost=1.5)
        self.assertEqual(self.submit(jobs, "c", reserved_cost=8.5)["state"], "queued")
        done = self.finish(jobs, jobs.claim_job())
        status = jobs.get_status(done["job_id"])
        self.assertEqual((status["spent_cost"], status["reserved_cost"]), (8.5, 0))

    def test_result_is_fenced_and_accepted_once(self):
        jobs = self.open()
        self.submit(jobs, "k")
        claim = jobs.claim_job()
        for name, value in (("owner_session", "x"), ("owner_generation", 2), ("attempt_id", 2),
                            ("contract_fingerprint", "x")):
            with self.subTest(name=name):
                self.assertEqual(self.finish(jobs, claim, **{name: value})["reason"], "identity_mismatch")
        self.assertEqual(self.finish(jobs, claim, claim_token="stale")["reason"], "stale_claim")
        self.assertEqual(jobs.get_status(claim["job_id"])["state"], "running")
        self.assertTrue(self.finish(jobs, claim)["accepted"])
        repeat = self.finish(jobs, claim)
        self.assertEqual((repeat["accepted"], repeat["reason"]), (True, "duplicate"))
        changed = self.finish(jobs, claim, result={"ok": False})
        self.assertEqual((changed["accepted"], changed["reason"]), (False, "result_already_recorded"))
        self.assertEqual(len(self.query("SELECT * FROM delegation_job_results WHERE accepted=1")), 1)
        status = jobs.get_status(claim["job_id"])
        self.assertEqual((status["state"], status["result"], status["slot_held"]), ("succeeded", {"ok": True}, False))
        self.assertNotIn(claim["claim_token"], json.dumps(status))

    def test_owner_rebinding_supersedes_old_work(self):
        jobs = self.open()
        bind = {"project": "demo", "task_id": "t1"}
        jobs.bind_owner(**bind, **self.OWNER)
        self.submit(jobs, "running")
        self.submit(jobs, "queued")
        claim = jobs.claim_job()
        with self.assertRaisesRegex(ValueError, "replacement_owner_requires_new_generation"):
            jobs.bind_owner(**bind, **{**self.OWNER, "owner_session": "new"})
        new = {**self.OWNER, "owner_session": "new", "owner_generation": 2}
        jobs.bind_owner(**bind, **new)
        with self.assertRaisesRegex(ValueError, "superseded_owner_binding"):
            jobs.bind_owner(**bind, **self.OWNER)
        with self.assertRaisesRegex(ValueError, "stale_binding"):
            self.submit(jobs, "late")
        result = self.finish(jobs, claim)
        self.assertEqual((result["accepted"], result["reason"], result["state"]), (False, "stale_binding", "failed"))
        self.assertIsNone(jobs.claim_job())
        self.assertEqual({row["state"] for row in self.query("SELECT state FROM delegation_jobs")}, {"failed"})
        self.assertEqual(self.submit(jobs, "fresh", **new)["reason"], None)

    def test_cancel_is_idempotent_and_keeps_a_live_workers_slot(self):
        jobs = self.open(background_budget_cap=10.0)
        queued = self.submit(jobs, "q", reserved_cost=4)["job_id"]
        first = jobs.cancel_job(queued)
        self.now += 5
        self.assertEqual(jobs.cancel_job(queued, reason="again"), first)
        self.assertEqual((first["state"], first["reserved_cost"], first["spent_cost"]), ("cancelled", 0, 0))

        self.submit(jobs, "r", reserved_cost=4)
        claim = jobs.claim_job()
        self.assertTrue(jobs.cancel_job(claim["job_id"])["slot_held"])
        waiting = self.submit(jobs, "next", reserved_cost=1)
        self.assertEqual(waiting["reason"], "owner_capacity")
        late = self.finish(jobs, claim, spent_cost=2)
        self.assertEqual((late["accepted"], late["reason"], late["state"]), (False, "job_not_running", "cancelled"))
        status = jobs.get_status(claim["job_id"])
        self.assertEqual((status["state"], status["result"], status["slot_held"], status["spent_cost"]),
                         ("cancelled", None, False, 2))
        self.assertEqual(jobs.claim_job()["job_id"], waiting["job_id"])

    def test_deadlines_release_slots_of_lost_workers(self):
        # CP06: a passed deadline ends the job; its slot is released only once the worker is proven dead.
        jobs = self.open()
        self.submit(jobs, "lost")
        lost = jobs.claim_job(execution_ttl=10, worker_pid=4101)
        self.submit(jobs, "cancelled", task_id="t2", owner_session="side")
        cancelled = jobs.claim_job(execution_ttl=10, worker_pid=4102)
        jobs.cancel_job(cancelled["job_id"])
        stale = self.submit(jobs, "expires", expires_at=T0 + 5)
        waiting = self.submit(jobs, "next")
        self.now += 10
        self.assertEqual(jobs.get_status(lost["job_id"])["reason"], "execution_deadline_expired")
        self.assertIsNone(jobs.claim_job())  # both workers may still run
        self.assertEqual(self.query("SELECT COUNT(*) AS n FROM delegation_jobs WHERE slot_held=1"), [{"n": 2}])
        self.assertEqual(jobs.get_status(waiting["job_id"])["reason"], "global_capacity")
        self.assertEqual(jobs.reconcile_jobs(pid_alive=lambda pid: True)["alive"],
                         [lost["job_id"], cancelled["job_id"]])
        self.assertIsNone(jobs.claim_job())
        released = jobs.reconcile_jobs(pid_alive=lambda pid: False)["released"]
        self.assertEqual({item["job_id"]: item["reason"] for item in released},
                         {lost["job_id"]: "worker_dead", cancelled["job_id"]: "worker_dead"})
        self.assertEqual(jobs.claim_job()["job_id"], waiting["job_id"])
        self.assertEqual((jobs.get_status(lost["job_id"])["state"], jobs.get_status(lost["job_id"])["terminal_state"]),
                         ("failed", "timed_out"))
        self.assertEqual(jobs.get_status(stale["job_id"])["error"], "deadline_expired")
        self.assertEqual(jobs.get_status(cancelled["job_id"])["state"], "cancelled")
        self.assertFalse(self.finish(jobs, lost)["accepted"])
        self.assertEqual(self.query("SELECT COUNT(*) AS n FROM delegation_jobs WHERE slot_held=1"), [{"n": 1}])

    def test_both_stores_can_share_one_open_connection(self):
        with closing(sqlite3.connect(self.db)) as connection:
            jobs = DelegationJobs(connection, profile="", config=ENABLED, now_fn=self.clock)
            inbox = PlannerInbox(connection, profile="", config=ENABLED, now_fn=self.clock)
            self.submit(jobs, "k")
            inbox.enqueue(**RECIPIENT, event_id="e", request_id="r", message="m")
            with self.assertRaises(DeliveryRefused):
                inbox.record(99, "unanswered")
            self.assertFalse(connection.in_transaction)
        self.assertEqual(len(self.query("SELECT * FROM delegation_jobs")), 1)
        self.assertEqual(len(self.query("SELECT * FROM planner_delivery_queue")), 1)


if __name__ == "__main__":
    unittest.main()
