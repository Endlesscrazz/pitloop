"""Empirical per-repo routing calibration from verified task outcomes."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from .outcomes import RESOLVED, collect_outcomes, summarize_outcomes
from .router import _lane

W_PASS, W_ROUNDS, W_TOKENS = 0.55, 0.30, 0.15


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _collect(connection, project, tier, custom):
    """Return current outcomes with harness and executor token observations."""
    from . import evals  # lazy: evals re-exports this module
    from .tokens import TelemetryReadFilter

    rows = collect_outcomes(connection)

    tok: dict[tuple[str, str, str], int] = defaultdict(int)
    if _table_exists(connection, "token_turns"):
        cols = {r[1] for r in connection.execute("PRAGMA table_info(token_turns)")}
        clauses = ["role = 'executor'", "project IS NOT NULL", "task_id IS NOT NULL"]
        if "superseded" in cols:
            clauses.append("COALESCE(superseded, 0) = 0")
        where, parameters = TelemetryReadFilter(connection).where(clauses)
        try:
            cutoffs = {k: c[0] for k, c in evals._load_task_cuts(connection).items() if c[2] >= 2}
        except sqlite3.Error:
            cutoffs = {}
        for proj, tid, harness, model, ts, total in connection.execute(
            f"SELECT project, task_id, harness, model, ts, total_tokens FROM token_turns{where}", parameters,
        ):
            key = (str(proj), str(tid))
            lane = _lane(harness, custom=custom) or _lane(model, custom=custom)
            if lane is not None and evals._parse_iso_ts(ts) >= cutoffs.get(key, float("-inf")):
                tok[(*key, lane)] += int(total or 0)

    records = []
    for row in rows:
        proj, tid = row["project"], row["task_id"]
        tier_i = row.get("tier", 2)
        if project is not None and proj != project:
            continue
        if tier is not None and tier_i != tier:
            continue
        lane = _lane(row.get("executor"), custom=custom) or str(row.get("executor"))
        records.append({**row, "lane": lane, "tokens": tok.get((proj, tid, lane))})
    return records


def _bucket(recs, min_runs):
    counts = summarize_outcomes(recs)
    resolved = [r for r in recs if r["disposition"] in RESOLVED]
    n = len(resolved)
    toks = [r["tokens"] for r in resolved if r["tokens"] is not None]
    return {
        **counts,
        "n_runs": n,
        "passed_runs": counts["verified_passes"],
        "pass_rate": round(counts["verified_passes"] / n, 4) if n else None,
        "mean_review_rounds": round(sum(r.get("review_rounds", 0) for r in resolved) / n, 4) if n else None,
        "mean_tokens": round(sum(toks) / len(toks), 1) if toks else None,
        "eligible": n >= min_runs,
    }


def _score(buckets: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    known = [b["mean_tokens"] for b in buckets.values() if b["mean_tokens"] is not None]
    best = min(known) if known else None
    out = []
    for harness, b in buckets.items():
        mean = b["mean_tokens"]
        if mean is None:
            tok_c = 0.5
        elif mean == 0.0:
            tok_c = 1.0
        else:
            tok_c = min(1.0, max(0.0, best / mean))
        rounds_c = max(0.0, 1.0 - (b["mean_review_rounds"] or 0) / 4.0)
        composite = round(W_PASS * b["pass_rate"] + W_ROUNDS * rounds_c + W_TOKENS * tok_c, 4) if b["n_runs"] else None
        out.append({"harness": harness, **b, "composite_score": composite})
    out.sort(key=lambda r: (-(r["composite_score"] if r["composite_score"] is not None else -1), -(r["pass_rate"] or 0), r["mean_review_rounds"] or 0,
                            -r["n_runs"], r["harness"]))
    return out


def _group(recs, min_runs):
    by_h: dict[str, list] = defaultdict(list)
    for r in recs:
        by_h[r["lane"]].append(r)
    return _score({h: _bucket(v, min_runs) for h, v in by_h.items()})


def _top(scores):
    for row in scores:
        if row["eligible"]:
            return row["harness"]
    return None


def calibrate_routing(
    connection: sqlite3.Connection,
    *,
    project: str | None = None,
    tier: int | None = None,
    min_runs: int = 3,
    custom_harnesses: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Rank harnesses per project and tier from verified outcomes; fail closed on thin data."""
    if type(min_runs) is not int or min_runs < 1:
        raise ValueError("min_runs must be an integer >= 1")
    if tier not in (None, 1, 2, 3):
        raise ValueError("tier must be one of None, 1, 2, 3")
    records = _collect(connection, project, tier, custom_harnesses)
    by_project: dict[str, list] = defaultdict(list)
    for r in records:
        by_project[r["project"]].append(r)
    recommendations: dict[str, Any] = {}
    for name in sorted(by_project):
        recs = by_project[name]
        scores = _group(recs, min_runs)
        by_tier: dict[int, list] = {}
        rec_tier: dict[int, str | None] = {1: None, 2: None, 3: None}
        for t in (1, 2, 3):
            sub = [r for r in recs if r["tier"] == t]
            if sub:
                by_tier[t] = _group(sub, min_runs)
                rec_tier[t] = _top(by_tier[t])
        executor = _top(scores)
        ready = executor is not None or any(rec_tier.values())
        recommendations[name] = {
            "recommended_executor": executor,
            "recommended_by_tier": rec_tier,
            "status": "ready" if ready else "insufficient_data",
            "total_runs": sum(r["disposition"] in RESOLVED for r in recs),
            "scores": scores,
            "by_tier": by_tier,
        }
    return {
        "min_runs": min_runs,
        "project_filter": project,
        "tier_filter": tier,
        "projects_analyzed": len(recommendations),
        "recommendations": recommendations,
    }


def apply_routing_calibration(
    config_path: Path,
    report: Mapping[str, Any],
    *,
    project: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Propose or write per-project executor defaults. Dry-run by default; validates first."""
    from .config import _parse_config

    config_path = Path(config_path)
    config: dict[str, Any] = {}
    if config_path.exists():
        raw = config_path.read_bytes()
        config = json.loads(raw.decode("utf-8"))
        if not isinstance(config, dict):
            raise ValueError("configuration must be a JSON object")
    else:
        raw = None
    projects = config.get("projects", {})
    if not isinstance(projects, dict):
        raise ValueError("projects must be a JSON object")
    candidate = json.loads(json.dumps(config))
    changes: list[dict[str, Any]] = []
    for name, rec in sorted(report.get("recommendations", {}).items()):
        if project is not None and name != project:
            continue
        new = rec.get("recommended_executor")
        if rec.get("status") != "ready" or not isinstance(new, str) or not new.strip():
            continue
        existing = projects.get(name, {})
        old = existing.get("executor") if isinstance(existing, dict) else None
        changes.append({
            "project": name, "previous": old, "recommended": new, "changed": old != new,
            "reason": f"best composite score over {rec.get('total_runs', 0)} verified runs",
        })
        if old != new:
            slot = candidate.setdefault("projects", {}).setdefault(name, {})
            slot["executor"] = new
    changed = [c for c in changes if c["changed"]]
    if changed:
        _parse_config(candidate)  # raises before anything reaches disk
    result: dict[str, Any] = {
        "dry_run": dry_run, "applied": False, "config_path": str(config_path),
        "backup_path": None, "changes": changes,
    }
    if dry_run or not changed:
        if dry_run:
            return result
        result["backup_sha256"] = None
        return result
    backup_path = None
    sha = None
    if raw is not None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup_path = config_path.with_name(f"{config_path.name}.pre-calibrate-{stamp}.bak")
        backup_path.write_bytes(raw)
        sha = hashlib.sha256(raw).hexdigest()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = config_path.with_name(f".{config_path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(candidate, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, config_path)
    finally:
        if tmp.exists():
            tmp.unlink()
    result.update(applied=True, backup_path=str(backup_path) if backup_path else None, backup_sha256=sha)
    return result
