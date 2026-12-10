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

from .router import _lane

W_PASS, W_ROUNDS, W_TOKENS = 0.55, 0.30, 0.15


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _collect(connection, project, tier, custom):
    """Return verified (project, tier, harness, passed, rounds, tokens) records."""
    from . import evals  # lazy: evals re-exports this module

    if not _table_exists(connection, "tasks"):
        return []
    rows = connection.execute(
        "SELECT project, task_id, tier, executor, model, state, review_rounds, "
        "repo_root, branch, base_ref, base_sha FROM tasks "
        "WHERE state IN ('ready_to_merge', 'archived', 'failed')"
    ).fetchall()
    try:
        archive_events = evals._load_archive_events(connection)
    except sqlite3.Error:
        archive_events = {}

    tok: dict[tuple[str, str, str], int] = defaultdict(int)
    if _table_exists(connection, "token_turns"):
        cols = {r[1] for r in connection.execute("PRAGMA table_info(token_turns)")}
        active = " AND COALESCE(superseded, 0) = 0" if "superseded" in cols else ""
        try:
            cutoffs = {k: c[0] for k, c in evals._load_task_cuts(connection).items() if c[2] >= 2}
        except sqlite3.Error:
            cutoffs = {}
        for proj, tid, harness, model, ts, total in connection.execute(
            "SELECT project, task_id, harness, model, ts, total_tokens FROM token_turns "
            "WHERE role = 'executor' AND project IS NOT NULL AND task_id IS NOT NULL" + active
        ):
            key = (str(proj), str(tid))
            lane = _lane(harness, custom=custom) or _lane(model, custom=custom)
            if lane is not None and evals._parse_iso_ts(ts) >= cutoffs.get(key, float("-inf")):
                tok[(*key, lane)] += int(total or 0)

    records = []
    for (r_proj, r_tid, r_tier, r_exec, _m, r_state, r_rounds,
         r_repo, r_branch, r_base_ref, r_base_sha) in rows:
        proj, tid = str(r_proj), str(r_tid)
        tier_i = int(r_tier or 2)
        if project is not None and proj != project:
            continue
        if tier is not None and tier_i != tier:
            continue
        lane = _lane(r_exec, custom=custom) or str(r_exec)
        state = str(r_state)
        if r_state == "archived":
            ev = archive_events.get((proj, tid))
            src = ev[1] if ev else ""
            if evals.is_archived_task_merged(r_repo, r_branch, r_base_ref, r_base_sha, src,
                                             connection=connection, project=proj, task_id=tid):
                state = "ready_to_merge"
            elif ev is not None:
                if ev[0] == "failed":
                    state = "failed"
                elif ev[0] not in ("ready_to_merge", None):
                    continue
        records.append((proj, tier_i, lane, state != "failed", int(r_rounds or 0),
                        tok.get((proj, tid, lane))))
    return records


def _bucket(recs, min_runs):
    n = len(recs)
    passed = sum(1 for r in recs if r[0])
    toks = [r[2] for r in recs if r[2] is not None]  # key present = observed, even if 0
    return {
        "n_runs": n,
        "passed_runs": passed,
        "pass_rate": round(passed / n, 4),
        "mean_review_rounds": round(sum(r[1] for r in recs) / n, 4),
        "first_pass_rate": round(sum(1 for r in recs if r[0] and r[1] <= 1) / n, 4),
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
        elif best == 0.0:
            tok_c = 1.0 / (1.0 + mean)
        else:
            tok_c = min(1.0, max(0.0, best / mean))
        rounds_c = max(0.0, 1.0 - b["mean_review_rounds"] / 4.0)
        composite = round(W_PASS * b["pass_rate"] + W_ROUNDS * rounds_c + W_TOKENS * tok_c, 4)
        out.append({"harness": harness, **b, "composite_score": composite})
    out.sort(key=lambda r: (-r["composite_score"], -r["pass_rate"], r["mean_review_rounds"],
                            -r["n_runs"], r["harness"]))
    return out


def _group(recs, min_runs):
    by_h: dict[str, list] = defaultdict(list)
    for r in recs:
        by_h[r[2]].append((r[3], r[4], r[5]))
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
        by_project[r[0]].append(r)
    recommendations: dict[str, Any] = {}
    for name in sorted(by_project):
        recs = by_project[name]
        scores = _group(recs, min_runs)
        by_tier: dict[int, list] = {}
        rec_tier: dict[int, str | None] = {1: None, 2: None, 3: None}
        for t in (1, 2, 3):
            sub = [r for r in recs if r[1] == t]
            if sub:
                by_tier[t] = _group(sub, min_runs)
                rec_tier[t] = _top(by_tier[t])
        executor = _top(scores)
        ready = executor is not None or any(rec_tier.values())
        recommendations[name] = {
            "recommended_executor": executor,
            "recommended_by_tier": rec_tier,
            "status": "ready" if ready else "insufficient_data",
            "total_runs": len(recs),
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
