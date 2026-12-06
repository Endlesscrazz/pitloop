"""Hermetic unit tests for scripts/capture_baseline.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "capture_baseline.py"


def _load_capture_module():
    spec = importlib.util.spec_from_file_location("capture_baseline", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CAPTURE = _load_capture_module()


def _create_seeded_db(
    db_path: Path,
    *,
    include_optional_tables: bool = True,
    poison_executor: bool = False,
) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(
            """
            CREATE TABLE tasks (
                project TEXT NOT NULL,
                task_id TEXT NOT NULL,
                repo_root TEXT NOT NULL,
                branch TEXT NOT NULL,
                base_ref TEXT NOT NULL,
                worktree TEXT,
                goal TEXT NOT NULL,
                executor TEXT NOT NULL DEFAULT 'claude',
                state TEXT NOT NULL DEFAULT 'queued',
                review_rounds INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (project, task_id)
            );
            """
        )
        rows = [
            (
                "acme-secret-corp",
                "secret-ticket-101",
                "/Users/alice/acme-secret-corp/app",
                "ocx/secret-ticket-101",
                "main",
                "/Users/alice/acme-secret-corp/.wt/secret-ticket-101",
                "Private billing refactor",
                "claude",
                "archived",
                0,
                "2026-12-01T00:00:00Z",
                "2026-12-01T01:00:00Z",
            ),
            (
                "acme-secret-corp",
                "secret-ticket-102",
                "/Users/alice/acme-secret-corp/app",
                "ocx/secret-ticket-102",
                "main",
                "/Users/alice/acme-secret-corp/.wt/secret-ticket-102",
                "Private auth migration",
                "claude",
                "archived",
                1,
                "2026-12-01T00:00:00Z",
                "2026-12-01T01:00:00Z",
            ),
            (
                "beta-private-repo",
                "secret-ticket-103",
                "/Users/alice/beta-private-repo",
                "ocx/secret-ticket-103",
                "main",
                "/Users/alice/beta-private-repo/.wt/secret-ticket-103",
                "Private schema patch",
                "codex",
                "ready_to_merge",
                2,
                "2026-12-02T00:00:00Z",
                "2026-12-02T01:00:00Z",
            ),
            (
                "beta-private-repo",
                "secret-ticket-104",
                "/Users/alice/beta-private-repo",
                "ocx/secret-ticket-104",
                "main",
                "/Users/alice/beta-private-repo/.wt/secret-ticket-104",
                "Private sync worker",
                "claude",
                "ready_to_merge",
                3,
                "2026-12-03T00:00:00Z",
                "2026-12-03T01:00:00Z",
            ),
            (
                "gamma-internal",
                "secret-ticket-105",
                "/Users/alice/gamma-internal",
                "ocx/secret-ticket-105",
                "main",
                "/Users/alice/gamma-internal/.wt/secret-ticket-105",
                "Private search index",
                "/Users/alice/bin/custom-exec" if poison_executor else "codex",
                "archived",
                4,
                "2026-12-04T00:00:00Z",
                "2026-12-04T01:00:00Z",
            ),
            (
                "gamma-internal",
                "secret-ticket-106",
                "/Users/alice/gamma-internal",
                "ocx/secret-ticket-106",
                "main",
                "/Users/alice/gamma-internal/.wt/secret-ticket-106",
                "Private ledger export",
                "claude",
                "archived",
                6,
                "2026-12-05T00:00:00Z",
                "2026-12-05T01:00:00Z",
            ),
        ]
        con.executemany(
            """
            INSERT INTO tasks (
                project, task_id, repo_root, branch, base_ref, worktree,
                goal, executor, state, review_rounds, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

        if include_optional_tables:
            con.executescript(
                """
                CREATE TABLE token_turns (
                    turn_key TEXT PRIMARY KEY,
                    project TEXT,
                    task_id TEXT,
                    cwd TEXT
                );
                CREATE TABLE shunt_events (
                    shunt_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project TEXT,
                    file_path TEXT
                );
                CREATE TABLE delegation_events (
                    delegation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project TEXT,
                    task_class TEXT
                );
                """
            )
            con.executemany(
                "INSERT INTO token_turns (turn_key, project, task_id, cwd) VALUES (?, ?, ?, ?)",
                [
                    ("t1", "acme-secret-corp", "secret-ticket-101", "/Users/alice/acme"),
                    ("t2", "acme-secret-corp", "secret-ticket-102", "/Users/alice/acme"),
                    ("t3", "beta-private-repo", "secret-ticket-103", "/Users/alice/beta"),
                    ("t4", "gamma-internal", "secret-ticket-105", "/Users/alice/gamma"),
                ],
            )
            con.executemany(
                "INSERT INTO shunt_events (project, file_path) VALUES (?, ?)",
                [
                    ("acme-secret-corp", "/Users/alice/acme/big.log"),
                    ("beta-private-repo", "/Users/alice/beta/dump.txt"),
                ],
            )
            con.execute(
                "INSERT INTO delegation_events (project, task_class) VALUES (?, ?)",
                ("gamma-internal", "explore"),
            )
        con.commit()
    finally:
        con.close()


def _create_seeded_health_jsonl(path: Path, *, poison_mix: bool = False) -> None:
    subagent_mix = (
        {"sonnet": 120, "haiku": 15, "opus": 15, "/Users/alice/custom": 2}
        if poison_mix
        else {"sonnet": 120, "haiku": 15, "opus": 15}
    )
    entries = [
        {
            "ts": "2026-11-27T07:00:00Z",
            "transcripts": {
                "days": 14,
                "turn1_median_toks": 99999,
                "turn1_p90_toks": 199999,
                "compactions_total": 300,
                "sessions_over_500k": 90,
                "big_cw_bursts": 900,
                "big_cw_m": 150.5,
                "haiku_subagent_pct": 2.0,
                "subagent_mix": {"sonnet": 500, "haiku": 10, "opus": 50},
            },
            "estate": {
                "max_contract_path": "/Users/alice/acme-secret-corp/AGENTS.md",
                "max_memory_md_proj": "-Users-alice-acme-secret-corp",
            },
        },
        {
            "ts": "2026-12-01T07:00:00Z",
            "transcripts": {
                "days": 5,
                "turn1_median_toks": 60000,
                "turn1_p90_toks": 80000,
                "compactions_total": 50,
                "sessions_over_500k": 10,
                "big_cw_bursts": 100,
                "big_cw_m": 12.34,
                "haiku_subagent_pct": 5.0,
                "subagent_mix": {"sonnet": 90, "haiku": 5, "opus": 5},
            },
            "estate": {
                "max_contract_path": "/Users/alice/beta-private-repo/AGENTS.md",
            },
        },
        {
            "ts": "2026-12-05T22:00:00Z",
            "transcripts": {
                "days": 5,
                "turn1_median_toks": 54321,
                "turn1_p90_toks": 67890,
                "compactions_total": 88,
                "sessions_over_500k": 14,
                "big_cw_bursts": 210,
                "big_cw_m": 29.75,
                "haiku_subagent_pct": 10.0,
                "subagent_mix": subagent_mix,
            },
            "estate": {
                "max_contract_path": "/Users/alice/gamma-internal/AGENTS.md",
                "oversized_contracts": [
                    {"path": "/Users/alice/gamma-internal/AGENTS.md", "bytes": 14000}
                ],
                "max_memory_md_proj": "-Users-alice-gamma-internal",
            },
        },
    ]
    body = "\n".join(json.dumps(item) for item in entries) + "\n"
    path.write_text(body, encoding="utf-8")


class BaselineCaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_accurate_aggregate_math_with_health_jsonl(self) -> None:
        db_path = self.root / "ocx.db"
        jsonl_path = self.root / "health-history.jsonl"
        out_path = self.root / "out" / "baseline.json"
        _create_seeded_db(db_path)
        _create_seeded_health_jsonl(jsonl_path)

        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--db",
                str(db_path),
                "--health-jsonl",
                str(jsonl_path),
                "--out",
                str(out_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(out_path.read_text(encoding="utf-8"))

        self.assertEqual(data["method"], "sqlite-ro+health-jsonl")
        self.assertRegex(data["captured_at_utc"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

        ledger = data["ledger_totals"]
        self.assertEqual(ledger["total_tasks"], 6)
        self.assertEqual(ledger["by_state"], {"archived": 4, "ready_to_merge": 2})
        self.assertEqual(ledger["by_executor"], {"claude": 4, "codex": 2})
        self.assertEqual(
            ledger["review_rounds_distribution"],
            {"0": 1, "1": 1, "2": 1, "3": 1, "4": 1, "6": 1},
        )
        self.assertEqual(ledger["tasks_r3_plus"], 3)
        self.assertEqual(ledger["r3_plus_pct"], 50.0)
        self.assertEqual(ledger["token_turns_rows"], 4)
        self.assertEqual(ledger["shunt_events_rows"], 2)
        self.assertEqual(ledger["delegation_events_rows"], 1)

        health = data["health_5d_totals"]
        self.assertEqual(health["turn1_median_toks"], 54321)
        self.assertEqual(health["turn1_p90_toks"], 67890)
        self.assertEqual(health["compactions_total"], 88)
        self.assertEqual(health["sessions_over_500k"], 14)
        self.assertEqual(health["big_cw_bursts"], 210)
        self.assertEqual(health["big_cw_m"], 29.75)
        self.assertEqual(health["haiku_subagent_pct"], 10.0)
        self.assertEqual(
            health["subagent_mix"], {"haiku": 15, "opus": 15, "sonnet": 120}
        )

    def test_readonly_db_unmodified_and_refuses_writes(self) -> None:
        ro_dir = self.root / "readonly_db_dir"
        ro_dir.mkdir()
        db_path = ro_dir / "ocx.db"
        _create_seeded_db(db_path)

        before_stat = db_path.stat()
        before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()

        os.chmod(db_path, 0o444)
        os.chmod(ro_dir, 0o555)
        self.addCleanup(lambda: os.chmod(ro_dir, 0o755))
        self.addCleanup(lambda: os.chmod(db_path, 0o644))

        con = CAPTURE.open_readonly_db(db_path)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("DELETE FROM tasks")
        finally:
            con.close()

        payload = CAPTURE.capture_baseline(db_path=db_path)
        self.assertEqual(payload["ledger_totals"]["total_tasks"], 6)

        after_stat = db_path.stat()
        after_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
        self.assertEqual(before_stat.st_mtime_ns, after_stat.st_mtime_ns)
        self.assertEqual(before_stat.st_size, after_stat.st_size)
        self.assertEqual(before_sha, after_sha)

    def test_zero_leakage_of_seeded_projects_tasks_and_paths(self) -> None:
        db_path = self.root / "ocx.db"
        jsonl_path = self.root / "health-history.jsonl"
        _create_seeded_db(db_path, poison_executor=True)
        _create_seeded_health_jsonl(jsonl_path, poison_mix=True)

        payload = CAPTURE.capture_baseline(db_path=db_path, health_jsonl=jsonl_path)
        serialized = json.dumps(payload, indent=2)
        lowered = serialized.lower()

        for sensitive in (
            "acme-secret-corp",
            "beta-private-repo",
            "gamma-internal",
            "secret-ticket-",
            "alice",
            "/users/",
            "agents.md",
            "billing",
            "estate",
            "max_contract_path",
            "max_memory_md_proj",
            "custom-exec",
        ):
            with self.subTest(sensitive=sensitive):
                self.assertNotIn(sensitive, lowered)

        # Poisoned path-like bucket values collapse safely to "other".
        self.assertEqual(
            payload["ledger_totals"]["by_executor"],
            {"claude": 4, "codex": 1, "other": 1},
        )
        self.assertEqual(
            payload["health_5d_totals"]["subagent_mix"],
            {"haiku": 15, "opus": 15, "other": 2, "sonnet": 120},
        )

        # Validator explicitly refuses injected forbidden keys, paths, or usernames.
        bad_key_payload = json.loads(serialized)
        bad_key_payload["project"] = "acme"
        with self.assertRaises(ValueError):
            CAPTURE.validate_anonymized_payload(bad_key_payload)

        bad_path_payload = json.loads(serialized)
        bad_path_payload["method"] = "/Users/alice/ocx.db"
        with self.assertRaises(ValueError):
            CAPTURE.validate_anonymized_payload(bad_path_payload)

        bad_user_payload = json.loads(serialized)
        bad_user_payload["ledger_totals"]["by_state"] = {"alice_state": 1}
        with self.assertRaises(ValueError):
            CAPTURE.validate_anonymized_payload(
                bad_user_payload, forbidden_names={"alice"}
            )

    def test_graceful_when_health_jsonl_omitted_and_optional_tables_missing(
        self,
    ) -> None:
        db_path = self.root / "minimal.db"
        _create_seeded_db(db_path, include_optional_tables=False)

        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--db", str(db_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)

        self.assertEqual(data["method"], "sqlite-ro")
        self.assertNotIn("health_5d_totals", data)
        self.assertEqual(data["ledger_totals"]["total_tasks"], 6)
        self.assertEqual(data["ledger_totals"]["token_turns_rows"], 0)
        self.assertEqual(data["ledger_totals"]["shunt_events_rows"], 0)
        self.assertEqual(data["ledger_totals"]["delegation_events_rows"], 0)

    def test_empty_tasks_table_returns_zero_pct(self) -> None:
        db_path = self.root / "empty.db"
        con = sqlite3.connect(str(db_path))
        try:
            con.execute(
                "CREATE TABLE tasks (project TEXT, task_id TEXT, executor TEXT, state TEXT, review_rounds INTEGER)"
            )
            con.commit()
        finally:
            con.close()

        payload = CAPTURE.capture_baseline(db_path=db_path)
        self.assertEqual(payload["ledger_totals"]["total_tasks"], 0)
        self.assertEqual(payload["ledger_totals"]["tasks_r3_plus"], 0)
        self.assertEqual(payload["ledger_totals"]["r3_plus_pct"], 0.0)
        self.assertEqual(payload["ledger_totals"]["by_state"], {})
        self.assertEqual(payload["ledger_totals"]["by_executor"], {})
        self.assertEqual(payload["ledger_totals"]["review_rounds_distribution"], {})


if __name__ == "__main__":
    unittest.main()
