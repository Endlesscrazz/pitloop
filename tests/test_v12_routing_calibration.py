"""Empirical routing calibration: scoring, fail-closed thresholds, safe config apply."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from ocx.evals import apply_routing_calibration as reexported_apply, calibrate_routing as reexported_cal
from ocx.routing_calibration import apply_routing_calibration, calibrate_routing
from ocx.schema import SQLITE_DDL
from tests.test_outcomes import seed_verified

_n = 0


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(SQLITE_DDL)
    return conn


def _task(conn, project, executor, state="ready_to_merge", *, tier=2, rounds=0, tokens=None, superseded=0):
    global _n
    _n += 1
    tid = f"t{_n}"
    conn.execute(
        "INSERT INTO tasks (project, task_id, repo_root, branch, base_ref, goal, tier, executor, state, "
        "review_rounds, created_at, updated_at) VALUES (?, ?, '/nonexistent', 'b', 'main', 'g', ?, ?, ?, ?, "
        "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
        (project, tid, tier, executor, state, rounds))
    if state in ("ready_to_merge", "archived"):
        seed_verified(conn, project, tid, rounds=rounds)
    if tokens is not None:
        conn.execute(
            "INSERT INTO token_turns (turn_key, superseded, harness, session_id, ts, project, task_id, role, model, total_tokens) "
            "VALUES (?, ?, ?, 's', '2026-12-02T00:00:00Z', ?, ?, 'executor', 'm', ?)",
            (f"k{_n}", superseded, executor, project, tid, tokens))
    return tid


class CalibrateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = _db()
        self.addCleanup(self.conn.close)

    def test_reexport(self) -> None:
        self.assertIs(reexported_cal, calibrate_routing)
        self.assertIs(reexported_apply, apply_routing_calibration)

    def test_empty_and_missing_tables(self) -> None:
        self.assertEqual(calibrate_routing(self.conn)["projects_analyzed"], 0)
        bare = sqlite3.connect(":memory:")
        self.addCleanup(bare.close)
        report = calibrate_routing(bare)
        self.assertEqual(report["recommendations"], {})
        self.conn.execute("DROP TABLE token_turns")
        _task(self.conn, "p", "claude")
        self.assertEqual(calibrate_routing(self.conn, min_runs=1)["recommendations"]["p"]["recommended_executor"], "claude")

    def test_validation(self) -> None:
        with self.assertRaises(ValueError):
            calibrate_routing(self.conn, min_runs=0)
        with self.assertRaises(ValueError):
            calibrate_routing(self.conn, tier=4)

    def test_insufficient_data_fails_closed(self) -> None:
        _task(self.conn, "p", "claude")
        _task(self.conn, "p", "claude")
        rec = calibrate_routing(self.conn, min_runs=3)["recommendations"]["p"]
        self.assertEqual(rec["status"], "insufficient_data")
        self.assertIsNone(rec["recommended_executor"])
        self.assertEqual(rec["recommended_by_tier"], {1: None, 2: None, 3: None})
        self.assertEqual(rec["total_runs"], 2)

    def test_multi_harness_scoring_and_tiers(self) -> None:
        for _ in range(3):
            _task(self.conn, "p", "claude", rounds=0, tokens=1000)
            _task(self.conn, "p", "codex", rounds=2, tokens=5000)
        for _ in range(3):
            _task(self.conn, "p", "codex", tier=3, rounds=0, tokens=1000)
        _task(self.conn, "p", "claude", "failed", tier=3, rounds=3, tokens=1000)
        report = calibrate_routing(self.conn)
        rec = report["recommendations"]["p"]
        self.assertEqual(rec["recommended_by_tier"][2], "claude")
        # tier 3: claude has 1 run (ineligible), codex has 3
        self.assertEqual(rec["recommended_by_tier"][3], "codex")
        self.assertEqual(rec["recommended_executor"], "codex")  # 6/6 pass vs claude 3/4
        self.assertEqual(rec["status"], "ready")
        top = rec["scores"][0]
        self.assertGreaterEqual(top["composite_score"], rec["scores"][-1]["composite_score"])
        self.assertTrue(0.0 <= top["composite_score"] <= 1.0)

    def test_tier_recommendation_populated_where_eligible(self) -> None:
        for _ in range(3):
            _task(self.conn, "p", "codex", tier=3)
        _task(self.conn, "p", "claude", tier=3)
        rec = calibrate_routing(self.conn)["recommendations"]["p"]
        self.assertEqual(rec["recommended_by_tier"][3], "codex")
        self.assertIsNone(rec["recommended_by_tier"][1])

    def test_better_harness_wins_and_tiebreak_is_alphabetical(self) -> None:
        for _ in range(3):
            _task(self.conn, "p", "claude", rounds=0, tokens=100)
            _task(self.conn, "p", "codex", rounds=0, tokens=100)
        rec = calibrate_routing(self.conn)["recommendations"]["p"]
        self.assertEqual(rec["recommended_executor"], "claude")  # identical scores -> name order
        for _ in range(3):
            _task(self.conn, "q", "claude", "failed", rounds=3, tokens=900)
            _task(self.conn, "q", "codex", rounds=1, tokens=100)
        self.assertEqual(calibrate_routing(self.conn)["recommendations"]["q"]["recommended_executor"], "codex")

    def _scores(self, project="p"):
        rows = calibrate_routing(self.conn)["recommendations"][project]["scores"]
        return rows, {r["harness"]: r for r in rows}

    def test_fewer_review_rounds_wins_strictly(self) -> None:
        for _ in range(3):
            _task(self.conn, "p", "claude", rounds=2, tokens=100)
            _task(self.conn, "p", "codex", rounds=0, tokens=100)
        rows, by = self._scores()
        self.assertEqual(by["claude"]["pass_rate"], by["codex"]["pass_rate"])
        self.assertGreater(by["codex"]["composite_score"], by["claude"]["composite_score"])
        self.assertEqual(rows[0]["harness"], "codex")

    def test_zero_token_runs_are_observed(self) -> None:
        for t in (0, 0, 300):
            _task(self.conn, "p", "codex", rounds=1, tokens=t)
        for _ in range(3):
            _task(self.conn, "p", "claude", rounds=1, tokens=150)
        rows, by = self._scores()
        self.assertEqual(by["codex"]["mean_tokens"], 100.0)
        self.assertEqual(by["claude"]["mean_tokens"], 150.0)
        self.assertGreater(by["codex"]["composite_score"], by["claude"]["composite_score"])
        self.assertEqual(rows[0]["harness"], "codex")

    def test_all_zero_tokens_beat_positive_peer(self) -> None:
        for _ in range(3):
            _task(self.conn, "p", "codex", rounds=1, tokens=0)
            _task(self.conn, "p", "claude", rounds=1, tokens=50)
        rows, by = self._scores()
        self.assertEqual(by["codex"]["mean_tokens"], 0.0)
        self.assertGreater(by["codex"]["composite_score"], by["claude"]["composite_score"])
        self.assertEqual(rows[0]["harness"], "codex")

    def test_token_component_is_exact_ratio_when_best_is_zero(self) -> None:
        # pass 1.0, rounds 1 -> 0.55 + 0.30 * 0.75 = 0.775; token component adds 0.15 * c
        for _ in range(3):
            _task(self.conn, "p", "agy", rounds=1, tokens=0)
            _task(self.conn, "p", "claude", rounds=1, tokens=50)
            _task(self.conn, "p", "codex", rounds=1, tokens=500)
        _, by = self._scores()
        self.assertEqual(by["agy"]["composite_score"], 0.925)     # mean == 0 -> component 1.0
        self.assertEqual(by["claude"]["composite_score"], 0.775)  # best 0 / mean > 0 -> component 0.0
        self.assertEqual(by["codex"]["composite_score"], 0.775)

    def test_superseded_tokens_excluded(self) -> None:
        for _ in range(3):
            _task(self.conn, "p", "claude", tokens=500)
        _task(self.conn, "p", "claude", tokens=999999, superseded=1)
        row = calibrate_routing(self.conn)["recommendations"]["p"]["scores"][0]
        self.assertEqual(row["mean_tokens"], 500.0)

    def test_no_tokens_gives_none(self) -> None:
        for _ in range(3):
            _task(self.conn, "p", "claude")
        self.assertIsNone(calibrate_routing(self.conn)["recommendations"]["p"]["scores"][0]["mean_tokens"])

    def test_filters(self) -> None:
        for _ in range(3):
            _task(self.conn, "a", "claude", tier=1)
            _task(self.conn, "b", "codex", tier=2)
        by_proj = calibrate_routing(self.conn, project="a")
        self.assertEqual(list(by_proj["recommendations"]), ["a"])
        by_tier = calibrate_routing(self.conn, tier=2)
        self.assertEqual(list(by_tier["recommendations"]), ["b"])

    def test_model_alias_normalized_to_lane(self) -> None:
        _task(self.conn, "p", "claude")
        _task(self.conn, "p", "claude-opus-4")
        _task(self.conn, "p", "sonnet-5")
        scores = calibrate_routing(self.conn)["recommendations"]["p"]["scores"]
        self.assertEqual([s["harness"] for s in scores], ["claude"])
        self.assertEqual(scores[0]["n_runs"], 3)

    def test_unmerged_archive_agrees_with_eval(self) -> None:
        from ocx.evals import evaluate_harness_suite
        for _ in range(3):
            _task(self.conn, "p", "claude", "archived")
        row = calibrate_routing(self.conn)["recommendations"]["p"]["scores"][0]
        ev = evaluate_harness_suite(self.conn, harnesses=("claude",))["scorecard"][0]
        self.assertEqual(row["pass_rate"], ev["pass_rate"])
        self.assertEqual(row["n_runs"], ev["n_runs"])


def _report(executor, status="ready", project="p"):
    return {"recommendations": {project: {"recommended_executor": executor, "status": status, "total_runs": 5}}}


class ApplyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.json"
        self.original = json.dumps({"projects": {"p": {"executor": "claude", "tier": 3, "acceptance_cmd": "x"}}})
        self.path.write_text(self.original)

    def test_dry_run_default_touches_nothing(self) -> None:
        out = apply_routing_calibration(self.path, _report("codex"))
        self.assertTrue(out["dry_run"])
        self.assertFalse(out["applied"])
        self.assertIsNone(out["backup_path"])
        self.assertEqual(out["changes"][0]["recommended"], "codex")
        self.assertTrue(out["changes"][0]["changed"])
        self.assertEqual(self.path.read_text(), self.original)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["config.json"])

    def test_dry_run_missing_file_creates_nothing(self) -> None:
        missing = self.path.parent / "new.json"
        apply_routing_calibration(missing, _report("codex"))
        self.assertFalse(missing.exists())

    def test_apply_writes_backup_and_preserves_keys(self) -> None:
        out = apply_routing_calibration(self.path, _report("codex"), dry_run=False)
        self.assertTrue(out["applied"])
        data = json.loads(self.path.read_text())
        self.assertEqual(data["projects"]["p"], {"executor": "codex", "tier": 3, "acceptance_cmd": "x"})
        backup = Path(out["backup_path"])
        self.assertEqual(backup.read_text(), self.original)
        self.assertEqual(out["backup_sha256"], hashlib.sha256(self.original.encode()).hexdigest())
        self.assertEqual([p for p in self.path.parent.iterdir() if p.name.endswith(".tmp")], [])

    def test_apply_creates_missing_config(self) -> None:
        missing = self.path.parent / "new.json"
        out = apply_routing_calibration(missing, _report("codex", project="z"), dry_run=False)
        self.assertIsNone(out["backup_path"])
        self.assertEqual(json.loads(missing.read_text()), {"projects": {"z": {"executor": "codex"}}})

    def test_insufficient_data_never_overwrites(self) -> None:
        out = apply_routing_calibration(self.path, _report(None, "insufficient_data"), dry_run=False)
        self.assertFalse(out["applied"])
        self.assertEqual(out["changes"], [])
        self.assertEqual(self.path.read_text(), self.original)

    def test_noop_when_unchanged_writes_nothing(self) -> None:
        out = apply_routing_calibration(self.path, _report("claude"), dry_run=False)
        self.assertFalse(out["applied"])
        self.assertFalse(out["changes"][0]["changed"])
        self.assertEqual(self.path.read_text(), self.original)

    def test_invalid_candidate_never_reaches_disk(self) -> None:
        with self.assertRaises(ValueError):
            apply_routing_calibration(self.path, _report("not-a-harness"), dry_run=False)
        self.assertEqual(self.path.read_text(), self.original)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["config.json"])

    def test_project_filter(self) -> None:
        rep = {"recommendations": {**_report("codex")["recommendations"], **_report("codex", project="q")["recommendations"]}}
        out = apply_routing_calibration(self.path, rep, project="q")
        self.assertEqual([c["project"] for c in out["changes"]], ["q"])


if __name__ == "__main__":
    unittest.main()
