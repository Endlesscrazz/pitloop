"""Exercise both maintenance entry points on the same clock."""
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ocx import cli
from ocx.lessons import auto_maintain_lessons, approve_lesson
from ocx.schema import SQLITE_DDL


class ProseRetentionTests(unittest.TestCase):
    def test_retention_review_and_expiry(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        kinds = ("repo_rule", "global_rule", "review")
        for mode in ("auto", "cli"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "test.db"
                with closing(sqlite3.connect(path)) as db:
                    db.executescript(SQLITE_DDL)
                    for tier in ("aging", "perishable"):
                        for kind in kinds:
                            lid = db.execute(
                                """INSERT INTO lessons (category, fingerprint, kind, summary, created_at, updated_at)
                                   VALUES ('runtime',?,?, 'test',?,?)""",
                                (tier + kind, kind, start.isoformat(), start.isoformat()),
                            ).lastrowid
                            approve_lesson(db, lid, tier=tier, review_days=45 if tier == "perishable" else 90,
                                           now_iso=start.isoformat())
                    db.commit()
                    for day in (30, 45, 60, 90):
                        now = (start + timedelta(days=day)).isoformat()
                        if mode == "auto":
                            due = auto_maintain_lessons(db, now_iso=now)["review_due"]
                        else:
                            output = io.StringIO()
                            with patch("ocx.lessons._utc_now_iso", return_value=now), redirect_stdout(output):
                                self.assertEqual(cli.main(["--db", str(path), "--state-out", tmp + "/state",
                                                           "learn", "--prune", "--apply", "--json"]), 0)
                            due = [row for row in json.loads(output.getvalue())["prune_candidates"]
                                   if row["prune_reason"] == "review_due"]
                        self.assertEqual([row["kind"] for row in due], list(kinds) if day == 90 else [])
                        for tier, status in db.execute("SELECT tier, status FROM lessons"):
                            expired = tier == "perishable" and day >= 45
                            self.assertEqual(status, "retired" if expired else "approved")
