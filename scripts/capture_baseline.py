#!/usr/bin/env python3
"""Capture an anonymized aggregate baseline snapshot from OCX telemetry.

Reads an OCX SQLite database strictly in read-only URI mode (``?mode=ro``)
and an optional health-history JSONL log, emitting aggregate totals only.
Any path, project, task identifier, or username field is refused or stripped
so the output JSON is safe to commit in an open-source repository.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any
import urllib.parse

SAFE_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
PATH_LIKE_RE = re.compile(
    r"(?:^|[\s'\"(])(?:/(?:Users|home|Volumes|private|var|tmp|opt|etc)/|~/|[A-Za-z]:\\|file://)",
    re.IGNORECASE,
)

ALLOWED_TOP_KEYS = frozenset(
    {"captured_at_utc", "method", "ledger_totals", "health_5d_totals"}
)
REQUIRED_TOP_KEYS = frozenset({"captured_at_utc", "method", "ledger_totals"})

ALLOWED_LEDGER_KEYS = frozenset(
    {
        "total_tasks",
        "by_state",
        "by_executor",
        "review_rounds_distribution",
        "tasks_r3_plus",
        "r3_plus_pct",
        "token_turns_rows",
        "shunt_events_rows",
        "delegation_events_rows",
    }
)

ALLOWED_HEALTH_KEYS = frozenset(
    {
        "turn1_median_toks",
        "turn1_p90_toks",
        "compactions_total",
        "sessions_over_500k",
        "big_cw_bursts",
        "big_cw_m",
        "haiku_subagent_pct",
        "subagent_mix",
    }
)

FORBIDDEN_KEYS = frozenset(
    {
        "project",
        "projects",
        "task_id",
        "task_ids",
        "path",
        "paths",
        "cwd",
        "repo_root",
        "worktree",
        "branch",
        "username",
        "user",
        "home",
        "file_path",
        "session_id",
        "estate",
        "max_contract_path",
        "max_memory_md_proj",
        "oversized_contracts",
        "goal",
        "summary",
    }
)

STANDARD_TOKENS = frozenset(
    {
        "queued",
        "running",
        "verifying",
        "reviewing",
        "ready_to_merge",
        "needs_you",
        "failed",
        "archived",
        "claude",
        "codex",
        "opus",
        "sonnet",
        "haiku",
        "fable",
        "unknown",
        "other",
        "sqlite-ro",
        "sqlite-ro+health-jsonl",
    }
)


def _runtime_usernames() -> set[str]:
    """Collect active OS username tokens at runtime for leak-prevention checks."""
    candidates: set[str] = set()
    for getter in (
        lambda: getpass.getuser(),
        lambda: os.environ.get("USER", ""),
        lambda: os.environ.get("LOGNAME", ""),
        lambda: Path.home().name,
    ):
        try:
            val = (getter() or "").strip().lower()
        except Exception:
            val = ""
        if len(val) >= 3 and val not in STANDARD_TOKENS:
            candidates.add(val)
    return candidates


def _sanitize_bucket_key(raw: Any, forbidden_names: set[str] | None = None) -> str:
    """Normalize a categorical bucket key, stripping paths or unsafe tokens."""
    if raw is None:
        return "unknown"
    text = str(raw).strip().lower()
    if not text:
        return "unknown"
    if any(ch in text for ch in ("/", "\\", "~", ":", "@", " ", "\t", "\n")):
        return "other"
    if not SAFE_TOKEN_RE.match(text):
        return "other"
    names = _runtime_usernames() if forbidden_names is None else forbidden_names
    for name in names:
        if name and text not in STANDARD_TOKENS and name in text:
            return "other"
    return text


def open_readonly_db(db_path: Path) -> sqlite3.Connection:
    """Open an OCX SQLite database strictly in read-only URI mode."""
    resolved = db_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"SQLite database not found: {db_path}")
    uri = f"file:{urllib.parse.quote(str(resolved), safe='/')}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.execute("PRAGMA query_only = ON")
    return con


def _table_exists(cur: sqlite3.Cursor, table_name: str) -> bool:
    row = cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _count_table_rows(cur: sqlite3.Cursor, table_name: str) -> int:
    if not _table_exists(cur, table_name):
        return 0
    # table_name is always one of the fixed internal constants below.
    row = cur.execute(f'SELECT COUNT(*) FROM "{table_name}"').fetchone()
    return int(row[0]) if row else 0


def read_ledger_totals(db_path: Path) -> dict[str, Any]:
    """Read anonymized aggregate ledger totals from an OCX SQLite database."""
    con = open_readonly_db(db_path)
    try:
        cur = con.cursor()
        if not _table_exists(cur, "tasks"):
            raise ValueError("SQLite database is missing required 'tasks' table")

        forbidden_names = _runtime_usernames()

        total_tasks = int(cur.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])

        by_state_raw: dict[str, int] = {}
        for state_val, count in cur.execute(
            "SELECT state, COUNT(*) FROM tasks GROUP BY state"
        ).fetchall():
            key = _sanitize_bucket_key(state_val, forbidden_names)
            by_state_raw[key] = by_state_raw.get(key, 0) + int(count)
        by_state = {k: by_state_raw[k] for k in sorted(by_state_raw)}

        by_executor_raw: dict[str, int] = {}
        for exec_val, count in cur.execute(
            "SELECT executor, COUNT(*) FROM tasks GROUP BY executor"
        ).fetchall():
            key = _sanitize_bucket_key(exec_val, forbidden_names)
            by_executor_raw[key] = by_executor_raw.get(key, 0) + int(count)
        by_executor = {k: by_executor_raw[k] for k in sorted(by_executor_raw)}

        rounds_rows = cur.execute(
            "SELECT COALESCE(review_rounds, 0), COUNT(*) FROM tasks "
            "GROUP BY COALESCE(review_rounds, 0) "
            "ORDER BY COALESCE(review_rounds, 0)"
        ).fetchall()
        review_rounds_distribution = {
            str(int(rounds)): int(count) for rounds, count in rounds_rows
        }

        tasks_r3_plus = int(
            cur.execute(
                "SELECT COUNT(*) FROM tasks WHERE COALESCE(review_rounds, 0) >= 3"
            ).fetchone()[0]
        )
        r3_plus_pct = (
            round((tasks_r3_plus / total_tasks) * 100.0, 2) if total_tasks > 0 else 0.0
        )

        token_turns_rows = _count_table_rows(cur, "token_turns")
        shunt_events_rows = _count_table_rows(cur, "shunt_events")
        delegation_events_rows = _count_table_rows(cur, "delegation_events")

        return {
            "total_tasks": total_tasks,
            "by_state": by_state,
            "by_executor": by_executor,
            "review_rounds_distribution": review_rounds_distribution,
            "tasks_r3_plus": tasks_r3_plus,
            "r3_plus_pct": r3_plus_pct,
            "token_turns_rows": token_turns_rows,
            "shunt_events_rows": shunt_events_rows,
            "delegation_events_rows": delegation_events_rows,
        }
    finally:
        con.close()


def read_health_5d_totals(jsonl_path: Path) -> dict[str, Any]:
    """Read allowlisted 5-day transcript metrics from a health-history JSONL file."""
    resolved = jsonl_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Health JSONL file not found: {jsonl_path}")

    latest_5d: dict[str, Any] | None = None
    latest_any: dict[str, Any] | None = None

    with resolved.open("r", encoding="utf-8") as handle:
        for raw_entry in handle:
            text = raw_entry.strip()
            if not text:
                continue
            record = json.loads(text)
            if not isinstance(record, dict):
                continue
            source = (
                record["transcripts"]
                if isinstance(record.get("transcripts"), dict)
                else record
            )
            if not any(key in source for key in ALLOWED_HEALTH_KEYS):
                continue
            latest_any = source
            if source.get("days") == 5:
                latest_5d = source

    chosen = latest_5d if latest_5d is not None else latest_any
    if chosen is None:
        raise ValueError("No valid health transcript metrics found in JSONL file")

    forbidden_names = _runtime_usernames()
    raw_mix = chosen.get("subagent_mix")
    mix_counts: dict[str, int] = {}
    if isinstance(raw_mix, dict):
        for model_key, count in raw_mix.items():
            safe_key = _sanitize_bucket_key(model_key, forbidden_names)
            mix_counts[safe_key] = mix_counts.get(safe_key, 0) + int(count)
    subagent_mix = {k: mix_counts[k] for k in sorted(mix_counts)}

    return {
        "turn1_median_toks": int(chosen.get("turn1_median_toks", 0)),
        "turn1_p90_toks": int(chosen.get("turn1_p90_toks", 0)),
        "compactions_total": int(chosen.get("compactions_total", 0)),
        "sessions_over_500k": int(chosen.get("sessions_over_500k", 0)),
        "big_cw_bursts": int(chosen.get("big_cw_bursts", 0)),
        "big_cw_m": round(float(chosen.get("big_cw_m", 0.0)), 2),
        "haiku_subagent_pct": round(float(chosen.get("haiku_subagent_pct", 0.0)), 2),
        "subagent_mix": subagent_mix,
    }


def validate_anonymized_payload(
    payload: dict[str, Any], forbidden_names: set[str] | None = None
) -> None:
    """Validate that a baseline payload contains only safe anonymized aggregates."""
    if not isinstance(payload, dict):
        raise ValueError("Baseline payload must be a JSON object")

    top_keys = set(payload.keys())
    unknown_top = top_keys - ALLOWED_TOP_KEYS
    if unknown_top:
        raise ValueError(f"Refusing unexpected top-level keys: {sorted(unknown_top)}")
    missing_top = REQUIRED_TOP_KEYS - top_keys
    if missing_top:
        raise ValueError(f"Missing required top-level keys: {sorted(missing_top)}")

    ledger = payload["ledger_totals"]
    if not isinstance(ledger, dict) or set(ledger.keys()) != ALLOWED_LEDGER_KEYS:
        raise ValueError("ledger_totals keys do not match anonymized allowlist")

    if "health_5d_totals" in payload:
        health = payload["health_5d_totals"]
        if not isinstance(health, dict) or set(health.keys()) != ALLOWED_HEALTH_KEYS:
            raise ValueError("health_5d_totals keys do not match anonymized allowlist")

    names = _runtime_usernames() if forbidden_names is None else forbidden_names

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                key_str = str(k)
                if key_str.lower() in FORBIDDEN_KEYS:
                    raise ValueError(f"Refusing forbidden field key: {key_str}")
                _check_string(key_str)
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, str):
            _check_string(node)

    def _check_string(text: str) -> None:
        if PATH_LIKE_RE.search(text):
            raise ValueError("Refusing path-like value in anonymized baseline output")
        lowered = text.lower()
        if lowered not in STANDARD_TOKENS:
            for name in names:
                if name and name in lowered:
                    raise ValueError("Refusing username token in anonymized output")

    _walk(payload)


def capture_baseline(
    db_path: Path,
    health_jsonl: Path | None = None,
    captured_at_utc: str | None = None,
) -> dict[str, Any]:
    """Capture and validate a full anonymized baseline snapshot."""
    timestamp = (
        captured_at_utc
        if captured_at_utc is not None
        else datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    payload: dict[str, Any] = {
        "captured_at_utc": timestamp,
        "method": "sqlite-ro+health-jsonl" if health_jsonl is not None else "sqlite-ro",
        "ledger_totals": read_ledger_totals(db_path),
    }
    if health_jsonl is not None:
        payload["health_5d_totals"] = read_health_5d_totals(health_jsonl)

    validate_anonymized_payload(payload)
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Capture anonymized OCX baseline totals (read-only)."
    )
    parser.add_argument(
        "--db",
        required=True,
        type=Path,
        help="Path to OCX SQLite database (opened strictly in ?mode=ro URI mode).",
    )
    parser.add_argument(
        "--health-jsonl",
        default=None,
        type=Path,
        help="Optional path to health-history JSONL file for 5-day totals.",
    )
    parser.add_argument(
        "--out",
        default=None,
        type=Path,
        help="Optional output JSON path (writes to stdout if omitted).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    payload = capture_baseline(db_path=args.db, health_jsonl=args.health_jsonl)
    serialized = json.dumps(payload, indent=2) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(serialized, encoding="utf-8")
    else:
        sys.stdout.write(serialized)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
