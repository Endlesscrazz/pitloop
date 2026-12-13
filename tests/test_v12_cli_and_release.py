"""v1.2 CLI wiring: learn --prune/--record-trigger, calibrate --routing, release version."""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ocx import cli
from ocx.schema import SQLITE_DDL
from tests.test_outcomes import seed_verified

ROOT = Path(__file__).resolve().parents[1]


def _iso(days_ago: int) -> str:
    stamp = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return stamp.isoformat(timespec="seconds").replace("+00:00", "Z")


class CliBase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "ocx.db"
        self.config = self.root / "config.json"
        env = patch.dict(os.environ, {
            "OCX_DB_PATH": str(self.db),
            "OCX_STATE_PATH": str(self.root / "state.json"),
            "OCX_LOGS_DIR": str(self.root / "logs"),
            "OCX_CONFIG_PATH": str(self.config),
            "OCX_DISABLE_AUTO_SYNC": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        conn = sqlite3.connect(self.db)
        conn.executescript(SQLITE_DDL)
        conn.commit()
        conn.close()

    def sql(self, query: str, params: tuple = ()) -> list[tuple]:
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute(query, params).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def run_cli(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(list(argv))
        return code, out.getvalue()


class LearnCliTests(CliBase):
    def add_lesson(self, fp: str, *, tier="aging", created=100, triggered=None, repo="repo-a") -> int:
        created_at = _iso(created)
        triggered_at = _iso(triggered) if triggered is not None else None
        self.sql(
            "INSERT INTO lessons (repo, category, fingerprint, kind, summary, status, tier, catch_count, "
            "created_at, updated_at, last_triggered_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (repo, "general", fp, "code_invariant", f"summary {fp}", "approved", tier, 0,
             created_at, created_at, triggered_at),
        )
        return int(self.sql("SELECT lesson_id FROM lessons WHERE fingerprint = ?", (fp,))[0][0])

    def status(self, lid: int) -> str:
        return self.sql("SELECT status FROM lessons WHERE lesson_id = ?", (lid,))[0][0]

    def test_prune_dry_run_then_apply(self) -> None:
        stale = self.add_lesson("stale")
        pinned = self.add_lesson("pinned", tier="pinned")
        recent = self.add_lesson("recent", triggered=5)

        code, out = self.run_cli("learn", "--prune", "--days", "60", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["days"], 60)
        ids = {c["lesson_id"] for c in payload["prune_candidates"]}
        self.assertIn(stale, ids)
        self.assertNotIn(pinned, ids)
        self.assertNotIn(recent, ids)
        self.assertEqual(self.status(stale), "approved")

        code, out = self.run_cli("learn", "--prune", "--days", "60", "--apply", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertFalse(payload["dry_run"])
        self.assertEqual(self.status(stale), "retired")
        self.assertEqual(self.status(pinned), "approved")
        self.assertEqual(self.status(recent), "approved")

    def test_prune_text_tags(self) -> None:
        self.add_lesson("stale")
        _, out = self.run_cli("learn", "--prune")
        self.assertIn("[dry-run]", out)
        _, out = self.run_cli("learn", "--prune", "--apply")
        self.assertIn("[retired]", out)
        _, out = self.run_cli("learn", "--prune")
        self.assertIn("No stale lessons to prune or review.", out)

    def test_prune_apply_labels_kept_vs_retired(self) -> None:
        retired_id = self.add_lesson("stale")
        due = _iso(1)
        self.sql(
            "INSERT INTO lessons (repo, category, fingerprint, kind, summary, status, tier, catch_count, "
            "created_at, updated_at, review_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("repo-a", "general", "rule", "repo_rule", "prose rule", "approved", "aging", 0,
             _iso(5), _iso(5), due),
        )
        rule_id = int(self.sql("SELECT lesson_id FROM lessons WHERE fingerprint = 'rule'")[0][0])
        _, out = self.run_cli("learn", "--prune", "--days", "60")
        self.assertEqual(out.count("[dry-run]"), 2)
        self.assertNotIn("[retired]", out)
        self.assertNotIn("[kept]", out)
        _, out = self.run_cli("learn", "--prune", "--days", "60", "--apply")
        lines = {line.split("[#")[1].split(" ")[0]: line for line in out.splitlines() if "[#" in line}
        self.assertTrue(lines[str(retired_id)].lstrip().startswith("[retired]"), out)
        self.assertTrue(lines[str(rule_id)].lstrip().startswith("[kept]"), out)
        self.assertEqual(self.status(retired_id), "retired")
        self.assertEqual(self.status(rule_id), "approved")

    def test_match_record_trigger_stamps(self) -> None:
        lid = self.add_lesson("matched", repo="repo-a")
        self.run_cli("learn", "--match", "--repo", "repo-a", "--json")
        self.assertIsNone(self.sql("SELECT last_triggered_at FROM lessons WHERE lesson_id = ?", (lid,))[0][0])
        code, out = self.run_cli("learn", "--match", "--repo", "repo-a", "--record-trigger", "--json")
        self.assertEqual(code, 0)
        self.assertIn(lid, [m["lesson_id"] for m in json.loads(out)["matches"]])
        self.assertIsNotNone(self.sql("SELECT last_triggered_at FROM lessons WHERE lesson_id = ?", (lid,))[0][0])


class CalibrateCliTests(CliBase):
    def seed_runs(self, *, verified: bool = True) -> None:
        for i in range(3):
            self.sql(
                "INSERT INTO tasks (project, task_id, repo_root, branch, base_ref, goal, tier, executor, state, "
                "review_rounds, created_at, updated_at) VALUES ('proj', ?, '/nonexistent', 'b', 'main', 'g', 2, "
                "'claude', 'ready_to_merge', ?, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
                (f"t{i}", 1 if verified else 0),
            )
        if verified:
            conn = sqlite3.connect(self.db)
            try:
                for i in range(3):
                    seed_verified(conn, "proj", f"t{i}", fingerprint="contract")
            finally:
                conn.close()

    def test_routing_dry_run_leaves_config_untouched(self) -> None:
        self.seed_runs()
        original = '{"projects": {"proj": {"executor": "codex"}}}\n'
        self.config.write_text(original, encoding="utf-8")
        code, out = self.run_cli("calibrate", "--routing", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        rec = payload["calibration"]["recommendations"]["proj"]
        self.assertEqual(rec["recommended_executor"], "claude")
        self.assertEqual(rec["scores"][0]["verified_passes"], 3)
        self.assertTrue(payload["apply"]["dry_run"])
        self.assertFalse(payload["apply"]["applied"])
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)
        self.assertEqual([p.name for p in self.root.glob("*.bak")], [])

    def test_routing_apply_updates_config_and_backs_up(self) -> None:
        self.seed_runs()
        original = '{"projects": {"proj": {"executor": "codex"}}}\n'
        self.config.write_text(original, encoding="utf-8")
        code, out = self.run_cli("calibrate", "--routing", "--apply", "--json")
        self.assertEqual(code, 0)
        apply_result = json.loads(out)["apply"]
        self.assertTrue(apply_result["applied"])
        self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))["projects"]["proj"]["executor"], "claude")
        backups = list(self.root.glob("config.json.pre-calibrate-*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(apply_result["backup_sha256"], hashlib.sha256(original.encode()).hexdigest())
        self.assertEqual(backups[0].read_text(encoding="utf-8"), original)

    def test_routing_text_summary_and_explicit_config(self) -> None:
        self.seed_runs()
        other = self.root / "other.json"
        code, out = self.run_cli("calibrate", "--routing", "--config", str(other))
        self.assertEqual(code, 0)
        self.assertIn("proj · ready · recommended=claude · n=3 · dry-run", out)
        self.assertIn("pass=100% · rounds=1.00 · runs=3 · pending=0 · unknown=0", out)
        self.assertFalse(other.exists())

    def test_routing_text_pending_only_renders_unavailable_metrics(self) -> None:
        self.seed_runs(verified=False)
        code, out = self.run_cli("calibrate", "--routing")
        self.assertEqual(code, 0)
        self.assertIn("proj · insufficient_data · recommended=n/a · n=0 · dry-run", out)
        self.assertIn("score=n/a · pass=n/a · rounds=n/a · runs=0 · pending=3 · unknown=0", out)
        self.assertIn("below min-runs", out)
        self.assertFalse(self.config.exists())

    def test_without_routing_runs_critic_calibration(self) -> None:
        code, out = self.run_cli("calibrate", "--json")
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertIn("overall", report)
        self.assertNotIn("calibration", report)


class VersionTests(unittest.TestCase):
    def test_versions_stay_in_sync_at_or_above_1_2_0(self) -> None:
        import ocx
        import pitloop

        version = ocx.__version__
        self.assertEqual(pitloop.__version__, version)
        parts = tuple(int(piece) for piece in version.split(".")[:3])
        self.assertGreaterEqual(parts, (1, 2, 0))
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertRegex(pyproject, re.compile(rf'^version = "{re.escape(version)}"$', re.M))
        self.assertIn(f"**Current Release:** `v{version}`", (ROOT / "PLAN.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
