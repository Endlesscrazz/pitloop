"""Incremental token accounting for native Claude Code and Codex JSONL logs."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import sys
import zlib
from typing import Any
from urllib.parse import quote, unquote, urlparse

from pitloop.config import WORKFLOW_FILENAME, _policy_file, load_workflow_policy, resolve_setting
from pitloop.herdr import extract_worktree_identity
from pitloop.schema import TokenSummary, TokensPolicySpec, ddl_transaction, ensure_telemetry_v2_schema
from pitloop.workspace_profiles import (
    FOREIGN, OWNED, TelemetryScope, WorkspaceProfile, activate_workspace_profile, connection_db_file,
    resolve_telemetry_scope,
)

# A caller that narrows this window sees only recent files, so it can never certify a full check.
DEFAULT_SYNC_WINDOW_DAYS = 30.0
FRESHNESS_STALE_AFTER_SEC = 900
# Callers often pass a clock truncated to whole seconds, which can trail the last check slightly.
_CLOCK_SKEW_TOLERANCE_SEC = 2.0
# Key prefix for a session whose natural key is already taken by a legacy row of another owner.
_SCOPED_PREFIX = "scoped:"

def estimate_weighted_cost_usd(
    model: str | None, *, input_tokens: int = 0, cache_create_tokens: int = 0,
    cache_read_tokens: int = 0, output_tokens: int = 0,
) -> float:
    """Estimate USD using approximate family rates per million tokens.

    Rates are budgeting assumptions, not a live vendor price quote.
    Input counts exclude tokens reported in either cache bucket.
    """
    name = (model or "").lower()
    input_rate, output_rate = 3.0, 15.0
    for families, rates in (
        (("opus", "fable"), (15.0, 75.0)),
        (("sonnet",), (3.0, 15.0)),
        (("haiku",), (1.0, 5.0)),
        (("gpt", "o3", "o4", "codex"), (2.0, 8.0)),
        (("gemini",), (1.25, 5.0)),
    ):
        if any(family in name for family in families):
            input_rate, output_rate = rates
            break
    weighted_input = (max(0, input_tokens) + 1.25 * max(0, cache_create_tokens)
                      + 0.1 * max(0, cache_read_tokens))
    return round((weighted_input * input_rate + max(0, output_tokens) * output_rate) / 1_000_000, 8)


def classify_tool_name(tool_name: str) -> str:
    """Map native and namespaced tool names to stable telemetry classes."""
    name = tool_name.lower().replace("::", ".").split(".")[-1].split("__")[-1]
    for tool_class, names in (
        ("read", ("read", "read_file", "view_file")),
        ("edit", ("edit", "write", "apply_patch", "edit_file")),
        ("search", ("grep", "glob", "find_by_name")),
        ("subagent", ("agent", "invoke_subagent", "spawn_agent")),
        ("wait_poll", ("monitor", "sleep", "schedule", "wait", "write_stdin")),
        ("shell_test", ("bash", "run_command", "shell", "exec_command")),
    ):
        if name in names:
            return tool_class
    return "other"


def _ingest_tool_telemetry(connection, row, harness, file_key, line_offset, observed_at, context):
    """Store native calls and join later tool results by producer call ID."""
    session_id = str(row.get("sessionId") or row.get("session_id")
                     or (context or {}).get("session_id") or file_key)
    cwd = row.get("cwd") or (context or {}).get("cwd")
    project, task_id, _ = attribute_cwd(cwd)
    timestamp = str(row.get("timestamp") or observed_at)
    if harness == "claude":
        message = row.get("message")
        blocks = message.get("content", []) if isinstance(message, dict) else []
    else:
        blocks = [row.get("payload")] if row.get("type") == "response_item" else []
    if not isinstance(blocks, list):
        return
    for index, block in enumerate(blocks):
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind in ("tool_use", "function_call", "custom_tool_call"):
            name = block.get("name")
            if not isinstance(name, str) or not name:
                continue
            call_id = block.get("call_id") or block.get("id") or f"{file_key}:{line_offset}:{index}"
            key = f"{harness}:{session_id}:{call_id}"
            connection.execute(
                """INSERT INTO tool_telemetry
                (tool_key, harness, session_id, ts, project, task_id, tool_name, tool_class)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tool_key) DO UPDATE SET tool_name = excluded.tool_name,
                tool_class = excluded.tool_class""",
                (key, harness, session_id, timestamp, project, task_id, name, classify_tool_name(name)),
            )
        elif kind in ("tool_result", "function_call_output", "custom_tool_call_output"):
            call_id = block.get("tool_use_id") or block.get("call_id")
            output = block.get("content", block.get("output", ""))
            output = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
            duration = max(0, int(block.get("duration_ms") or 0))
            connection.execute(
                "UPDATE tool_telemetry SET output_bytes = ?, duration_ms = ? WHERE tool_key = ?",
                (len(output.encode()), duration, f"{harness}:{session_id}:{call_id}"),
            )


_TOKEN_COLUMNS = (
    "input_tokens", "cache_create_tokens", "cache_read_tokens",
    "output_tokens", "reasoning_tokens", "total_tokens",
)
_INSERT = """
INSERT INTO token_turns (
    turn_key, harness, session_id, ts, cwd, project, task_id, role, model,
    input_tokens, cache_create_tokens, cache_read_tokens, output_tokens,
    reasoning_tokens, total_tokens
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
_CLAUDE_UPSERT = _INSERT + """
ON CONFLICT(turn_key) DO UPDATE SET
    output_tokens = MAX(token_turns.output_tokens, excluded.output_tokens),
    input_tokens = MAX(token_turns.input_tokens, excluded.input_tokens),
    cache_create_tokens = MAX(token_turns.cache_create_tokens, excluded.cache_create_tokens),
    cache_read_tokens = MAX(token_turns.cache_read_tokens, excluded.cache_read_tokens),
    reasoning_tokens = MAX(token_turns.reasoning_tokens, excluded.reasoning_tokens),
    total_tokens = MAX(token_turns.input_tokens, excluded.input_tokens)
        + MAX(token_turns.cache_create_tokens, excluded.cache_create_tokens)
        + MAX(token_turns.cache_read_tokens, excluded.cache_read_tokens)
        + MAX(token_turns.output_tokens, excluded.output_tokens),
    ts = excluded.ts
"""
_AGY_UPSERT = _INSERT + """
ON CONFLICT(turn_key) DO UPDATE SET
    cwd = CASE WHEN excluded.cwd IS NOT NULL AND excluded.cwd != '' THEN excluded.cwd ELSE token_turns.cwd END,
    project = COALESCE(excluded.project, token_turns.project),
    task_id = COALESCE(excluded.task_id, token_turns.task_id),
    role = CASE
        WHEN excluded.task_id IS NOT NULL THEN excluded.role
        WHEN token_turns.task_id IS NOT NULL THEN token_turns.role
        WHEN excluded.cwd IS NOT NULL AND excluded.cwd != '' THEN excluded.role
        ELSE token_turns.role
    END,
    model = CASE
        WHEN excluded.model IS NOT NULL AND excluded.model != '' AND excluded.model NOT IN ('gemini-unknown', 'unknown')
             AND (token_turns.model IN ('gemini-unknown', 'gemini-4-hydrogen', 'unknown', '') OR excluded.model != 'gemini-4-hydrogen')
        THEN excluded.model
        ELSE token_turns.model
    END,
    input_tokens = CASE WHEN excluded.total_tokens >= token_turns.total_tokens THEN excluded.input_tokens ELSE token_turns.input_tokens END,
    cache_create_tokens = CASE WHEN excluded.total_tokens >= token_turns.total_tokens THEN excluded.cache_create_tokens ELSE token_turns.cache_create_tokens END,
    cache_read_tokens = CASE WHEN excluded.total_tokens >= token_turns.total_tokens THEN excluded.cache_read_tokens ELSE token_turns.cache_read_tokens END,
    output_tokens = CASE WHEN excluded.total_tokens >= token_turns.total_tokens THEN excluded.output_tokens ELSE token_turns.output_tokens END,
    reasoning_tokens = CASE WHEN excluded.total_tokens >= token_turns.total_tokens THEN excluded.reasoning_tokens ELSE token_turns.reasoning_tokens END,
    total_tokens = MAX(token_turns.total_tokens, excluded.total_tokens),
    ts = CASE WHEN excluded.total_tokens >= token_turns.total_tokens THEN MAX(token_turns.ts, excluded.ts) ELSE token_turns.ts END
"""
def _ensure_agy_stream_totals(connection: sqlite3.Connection) -> None:
    _ensure_session_totals(connection, "agy_stream_totals")
    with ddl_transaction(connection):
        if "foreign_baselines" not in _columns(connection, "agy_stream_totals"):
            # On one owned row of a session: see _ProfileScan._save_agy_cursors.
            connection.execute("ALTER TABLE agy_stream_totals ADD COLUMN foreign_baselines TEXT")


def _ensure_codex_session_totals(connection: sqlite3.Connection) -> None:
    _ensure_session_totals(connection, "codex_session_totals")


def _ensure_session_totals(connection: sqlite3.Connection, table: str) -> None:
    with ddl_transaction(connection):
        connection.execute(
            f"CREATE TABLE IF NOT EXISTS {table} ("
            "turn_key TEXT PRIMARY KEY, session_id TEXT NOT NULL, ts TEXT NOT NULL, "
            "cwd TEXT, model TEXT NOT NULL, "
            + ", ".join(f"{column} INTEGER NOT NULL" for column in _TOKEN_COLUMNS) + ")"
        )
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        for column in _TOKEN_COLUMNS:
            if f"sup_{column}" not in columns:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN sup_{column} INTEGER NOT NULL DEFAULT 0"
                )
            # The session's raw cumulative reading. NULL marks a row that no scoped sync wrote.
            if f"last_seen_{column}" not in columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN last_seen_{column} INTEGER")


def _ensure_token_file_contexts(connection: sqlite3.Connection) -> None:
    """A private metadata ledger links arbitrary imported filenames to their session IDs.

    It includes files that have not emitted usage yet. Keeping it beside the watermark
    prevents replaying headers after a restart.
    """
    with ddl_transaction(connection):
        connection.execute(
            "CREATE TABLE IF NOT EXISTS token_file_contexts ("
            "file_path TEXT PRIMARY KEY, session_id TEXT NOT NULL, cwd TEXT, "
            "model TEXT NOT NULL)"
        )
        # Set only by a scoped sync, for a file that produced an owned turn. A legacy row has NULL,
        # so its watermark and cwd are never trusted.
        columns = {row[1] for row in connection.execute("PRAGMA table_info(token_file_contexts)")}
        if "owner_profile" not in columns:
            connection.execute("ALTER TABLE token_file_contexts ADD COLUMN owner_profile TEXT")


def _ensure_token_sync_meta(connection: sqlite3.Connection) -> None:
    """One row per ledger: when logs were last checked, separate from when data last arrived."""
    with ddl_transaction(connection):
        connection.execute(
            "CREATE TABLE IF NOT EXISTS token_sync_meta ("
            "singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1), "
            "profile_name TEXT NOT NULL, last_checked_at TEXT, last_data_at TEXT, last_attempt_at TEXT, "
            "last_subset_sync_at TEXT, last_status TEXT, last_error TEXT, "
            "files_scanned INTEGER NOT NULL DEFAULT 0, turns_upserted INTEGER NOT NULL DEFAULT 0, "
            "turns_skipped_foreign INTEGER NOT NULL DEFAULT 0, "
            "turns_skipped_unmapped INTEGER NOT NULL DEFAULT 0, "
            "parse_errors INTEGER NOT NULL DEFAULT 0, "
            # The state to report until the first complete check: never_synced or legacy_unverified.
            "initial_state TEXT NOT NULL DEFAULT 'never_synced', "
            # Random key of this ledger's opaque model keys; set once, with the first cursor that uses it.
            "ledger_salt TEXT)"
        )
        if "ledger_salt" not in _columns(connection, "token_sync_meta"):
            connection.execute("ALTER TABLE token_sync_meta ADD COLUMN ledger_salt TEXT")


def _seed_codex_session_totals(
    connection: sqlite3.Connection, session_id: str, *, key_prefix: str = "",
) -> None:
    """Upgrade a legacy ledger before accepting a newer cumulative snapshot."""
    from .evals import _parse_iso_ts

    _ensure_codex_session_totals(connection)
    key = f"{key_prefix}codex:{session_id}"
    if connection.execute("SELECT 1 FROM codex_session_totals WHERE turn_key = ?", (key,)).fetchone():
        return
    rows = connection.execute(
        "SELECT turn_key, ts, cwd, model, " + ", ".join(_TOKEN_COLUMNS)
        + " FROM token_turns WHERE turn_key IN (?, ?)", (key, key + "#sup"),
    ).fetchall()
    if not rows:
        return
    latest = max(rows, key=lambda row: _parse_iso_ts(row[1]))
    counts = tuple(sum(row[4 + i] for row in rows) for i in range(6))
    # The active row may itself be newly superseded; reconciliation latches it.
    ceiling = next((tuple(row[4:]) for row in rows if row[0] == key + "#sup"), (0,) * 6)
    connection.execute(
        "INSERT INTO codex_session_totals (turn_key, session_id, ts, cwd, model, "
        + ", ".join(_TOKEN_COLUMNS) + ", " + ", ".join(f"sup_{col}" for col in _TOKEN_COLUMNS)
        + ") VALUES (" + ", ".join("?" for _ in range(17)) + ")",
        (key, key_prefix + session_id, *latest[1:4], *counts, *ceiling),
    )


def _upsert_codex_session_total(
    connection: sqlite3.Connection, session_id: str, ts: str, cwd: str | None,
    model: str, counts: Sequence[int], *, key_prefix: str = "",
) -> None:
    from .evals import _parse_iso_ts

    _seed_codex_session_totals(connection, session_id, key_prefix=key_prefix)
    key = f"{key_prefix}codex:{session_id}"
    prior = connection.execute(
        "SELECT ts, total_tokens FROM codex_session_totals WHERE turn_key = ?", (key,),
    ).fetchone()
    if prior and (counts[5] < prior[1] or (counts[5] == prior[1] and _parse_iso_ts(ts) <= _parse_iso_ts(prior[0]))):
        ts = prior[0]
    connection.execute(
        "INSERT INTO codex_session_totals (turn_key, session_id, ts, cwd, model, "
        + ", ".join(_TOKEN_COLUMNS) + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(turn_key) DO UPDATE SET ts = excluded.ts, "
        "cwd = COALESCE(NULLIF(excluded.cwd, ''), codex_session_totals.cwd), "
        "model = CASE WHEN excluded.model NOT IN ('unknown', '') THEN excluded.model "
        "ELSE codex_session_totals.model END, "
        + ", ".join(f"{col} = CASE WHEN excluded.total_tokens >= codex_session_totals.total_tokens "
                    f"THEN excluded.{col} ELSE codex_session_totals.{col} END" for col in _TOKEN_COLUMNS),
        (key, key_prefix + session_id, ts, cwd, model, *counts),
    )


def _reconcile_codex_session(
    connection: sqlite3.Connection, session_id: str, *, key_prefix: str = "",
    project_override: tuple[str, str, str, str] | None = None,
) -> int:
    """Split a cumulative Codex session into archived usage and post-cut usage."""
    _seed_codex_session_totals(connection, session_id, key_prefix=key_prefix)
    key = f"{key_prefix}codex:{session_id}"
    raw = connection.execute(
        "SELECT ts, cwd, model, " + ", ".join(_TOKEN_COLUMNS)
        + ", " + ", ".join(f"sup_{col}" for col in _TOKEN_COLUMNS)
        + " FROM codex_session_totals WHERE turn_key = ?", (key,),
    ).fetchone()
    if raw is None:
        return 0
    scope = (key, key + "#sup")
    previous = connection.execute(
        "SELECT * FROM token_turns WHERE turn_key IN (?, ?) ORDER BY turn_key", scope,
    ).fetchall()
    has_superseded = "superseded" in {
        row[1] for row in connection.execute("PRAGMA table_info(token_turns)")
    }
    prior = connection.execute(
        "SELECT turn_key, ts, cwd, project, task_id, role, model, " + ", ".join(_TOKEN_COLUMNS)
        + (", COALESCE(superseded, 0)" if has_superseded else ", 0")
        + " FROM token_turns WHERE turn_key IN (?, ?) ORDER BY turn_key", scope,
    ).fetchall()
    active = next((row for row in prior if row[0] == key), None)
    historical = next((row for row in prior if row[0] == key + "#sup"), None)
    cumulative, ceiling = tuple(raw[3:9]), tuple(raw[9:15])
    if active is not None and active[-1]:
        ceiling = tuple(min(total, old + cut) for total, old, cut in zip(cumulative, ceiling, active[7:13]))
        connection.execute(
            "UPDATE codex_session_totals SET " + ", ".join(f"sup_{col} = ?" for col in _TOKEN_COLUMNS)
            + " WHERE turn_key = ?", (*ceiling, key),
        )
        historical = historical or active
    model = raw[2]
    remaining = _agy_stream_residuals({model: cumulative}, {model: ceiling})[model]
    connection.execute("DELETE FROM token_turns WHERE turn_key = ?", (key,))
    if ceiling[5] > 0:
        counts = _normalize_agy_residual(ceiling)
        if historical is not None and historical[0] == key + "#sup":
            # Keep the original project, task, timestamp, and worktree attribution.
            connection.execute(
                "UPDATE token_turns SET " + ", ".join(f"{col} = ?" for col in _TOKEN_COLUMNS)
                + " WHERE turn_key = ?", (*counts, key + "#sup"),
            )
        else:
            values = _record_values("codex", session_id, key + "#sup", raw[0], raw[1], model, counts)
            if historical is not None:
                values = (*values[:3], historical[1], *historical[2:7], *counts)
            elif project_override is not None:
                project, task_id, role, host_cwd = project_override
                values = (*values[:4], host_cwd, project, task_id, role, *values[8:])
            connection.execute(_INSERT, values)
        if has_superseded:
            connection.execute("UPDATE token_turns SET superseded = 1 WHERE turn_key = ?", (key + "#sup",))
    if remaining[5] > 0:
        values = _record_values("codex", session_id, key, raw[0], raw[1], model, remaining)
        if project_override is not None:
            project, task_id, role, host_cwd = project_override
            values = (*values[:4], host_cwd, project, task_id, role, *values[8:])
        elif key_prefix and prior:
            values = (*values[:5], *prior[0][3:6], *values[8:])
        connection.execute(_INSERT, values)
        if has_superseded:
            connection.execute("UPDATE token_turns SET superseded = 0 WHERE turn_key = ?", (key,))
    current = connection.execute(
        "SELECT * FROM token_turns WHERE turn_key IN (?, ?) ORDER BY turn_key", scope,
    ).fetchall()
    return int(previous != current)


def _agy_stream_by_model(rows: Sequence[Sequence[Any]], flat_key: str) -> dict[str, tuple[int, ...]]:
    """Combine cumulative summaries without counting flat and per-model usage twice."""
    flat_rows = [row for row in rows if row[0] == flat_key]
    model_rows = [row for row in rows if row[0] != flat_key]
    if model_rows and flat_rows:
        flat = max(flat_rows, key=lambda row: int(row[9]))
        total = int(flat[9]) - sum(int(row[9]) for row in model_rows)
        rows = list(model_rows)
        if total > 0:
            counts = [max(0, int(flat[4 + i]) - sum(int(row[4 + i]) for row in model_rows))
                      for i in range(6)]
            counts[5] = total
            rows.append((*flat[:4], *_normalize_agy_residual(counts)))
    result: dict[str, tuple[int, ...]] = {}
    for _, _, _, model, *counts in rows:
        result[model] = tuple(a + b for a, b in zip(result.get(model, (0,) * 6), counts))
    return result


def _normalize_agy_residual(counts: Sequence[int]) -> tuple[int, ...]:
    total = max(0, int(counts[5]))
    out_tok = min(max(0, int(counts[3])), total)
    prompt_budget = total - out_tok
    in_tok, cc_tok, cr_tok = (max(0, int(value)) for value in counts[:3])
    prompt_sum = in_tok + cc_tok + cr_tok
    if prompt_sum > prompt_budget:
        in_tok -= min(in_tok, prompt_sum - prompt_budget)
        cached_sum = cc_tok + cr_tok
        if cached_sum > prompt_budget:
            cc_tok, cr_tok = (value * prompt_budget // cached_sum for value in (cc_tok, cr_tok))
            cr_tok += prompt_budget - cc_tok - cr_tok
    elif prompt_sum < prompt_budget:
        out_tok += prompt_budget - prompt_sum
    rsn_tok = min(max(0, int(counts[4])), out_tok)
    return in_tok, cc_tok, cr_tok, out_tok, rsn_tok, total


def _agy_stream_residuals(
    stream_by_model: Mapping[str, Sequence[int]], transcript_by_model: Mapping[str, Sequence[int]],
    *, normalize: bool = True,
) -> dict[str, tuple[int, ...]]:
    zero = (0,) * 6
    unmatched = [sum(vals[i] for mod, vals in transcript_by_model.items() if mod not in stream_by_model)
                 for i in range(6)]
    remaining: dict[str, list[int]] = {}
    for model, stream in stream_by_model.items():
        transcript = transcript_by_model.get(model, zero)
        rem = [max(0, s - t) for s, t in zip(stream, transcript)]
        stream_unexplained = max(0, stream[5] - sum(stream[:4]))
        # Cache metadata may reclassify prompt usage already counted as input.
        for category, targets in ((1, (0, 2, 1)), (2, (0, 2, 1)), (0, (2, 1))):
            overflow = max(0, transcript[category] - stream[category])
            take = min(overflow, stream_unexplained)
            stream_unexplained -= take
            overflow -= take
            for target in targets:
                take = min(overflow, rem[target])
                rem[target] -= take
                overflow -= take
            unmatched[category] += overflow
        overflow_out = max(0, transcript[3] - stream[3])
        take_out = min(overflow_out, stream_unexplained)
        stream_unexplained -= take_out
        unmatched[3] += overflow_out - take_out
        unmatched[4] += max(0, transcript[4] - stream[4] - take_out)
        unmatched[5] += max(0, transcript[5] - stream[5])
        remaining[model] = rem
    # Spend unmatched usage and exact-match overflow across every remaining stream.
    for model in sorted(remaining, key=lambda m: m not in ("gemini-4-hydrogen", "gemini-unknown", "unknown", "")):
        if unmatched[5] <= 0:
            break
        residual = remaining[model]
        take_total = min(unmatched[5], residual[5])
        if take_total <= 0:
            continue
        for i in (3, 4, 0, 1, 2):
            take = min(unmatched[i], residual[i])
            residual[i] -= take
            unmatched[i] -= take
        # Unmatched prompt categories share a pool, never the output budget.
        for target in (0, 2, 1):
            for category in (0, 1, 2):
                take = min(unmatched[category], residual[target])
                residual[target] -= take
                unmatched[category] -= take
        residual[5] -= take_total
        unmatched[5] -= take_total
    return {model: _normalize_agy_residual(counts) if normalize else tuple(counts)
            for model, counts in remaining.items()}


def _reconcile_agy_session(
    connection: sqlite3.Connection, session_id: str, *, key_prefix: str = "",
    project_override: tuple[str, str, str, str] | None = None,
) -> int:
    """Reconcile transcript coverage separately for superseded and active usage."""
    from .evals import _parse_iso_ts

    _ensure_agy_stream_totals(connection)
    raw_rows = connection.execute(
        "SELECT turn_key, ts, cwd, model, " + ", ".join(_TOKEN_COLUMNS)
        + ", " + ", ".join(f"sup_{column}" for column in _TOKEN_COLUMNS)
        + " FROM agy_stream_totals WHERE session_id = ? ORDER BY turn_key",
        (key_prefix + session_id,),
    ).fetchall()
    if not raw_rows:
        return 0
    has_superseded = "superseded" in {
        row[1] for row in connection.execute("PRAGMA table_info(token_turns)")
    }
    stream_scope = (session_id, len(key_prefix + "agy-stream:"), key_prefix + "agy-stream:")
    previous = connection.execute(
        "SELECT * FROM token_turns WHERE harness = 'agy' AND session_id = ? "
        "AND substr(turn_key, 1, ?) = ? ORDER BY turn_key", stream_scope,
    ).fetchall()
    # Use explicit columns so reconciliation also works with plain sqlite connections.
    prior_rows = connection.execute(
        "SELECT turn_key, ts, cwd, model, " + ", ".join(_TOKEN_COLUMNS)
        + (", COALESCE(superseded, 0)" if has_superseded else ", 0")
        + " FROM token_turns WHERE harness = 'agy' AND session_id = ? "
        "AND substr(turn_key, 1, ?) = ?", stream_scope,
    ).fetchall()
    # A cumulative summary can later resolve an unknown model on the same key.
    raw_models = {row[0]: row[3] for row in raw_rows}
    prior_rows = [(*row[:3], raw_models.get(row[0].removesuffix("#sup"), row[3]), *row[4:])
                  for row in prior_rows]
    flat_key = f"{key_prefix}agy-stream:{session_id}"
    stream_by_model = _agy_stream_by_model([row[:10] for row in raw_rows], flat_key)
    zero = (0,) * 6
    sup_ceiling: dict[str, tuple[int, ...]] = {}
    for row in raw_rows:
        # Ceilings are stored once per model; flat summaries do not overlap them.
        model = row[3]
        sup_ceiling[model] = tuple(a + b for a, b in zip(sup_ceiling.get(model, zero), row[10:]))
    latest: dict[str, tuple[str, str | None]] = {}
    historical: dict[str, tuple[str, str | None]] = {}
    for _, ts, cwd, model, *_ in raw_rows:
        if model not in latest or _parse_iso_ts(ts) > _parse_iso_ts(latest[model][0]):
            latest[model] = (ts, cwd)
    for key, ts, cwd, model, *counts in prior_rows:
        if counts[-1] and (model not in historical or "#sup" in key):
            historical[model] = (ts, cwd)
    transcript_rows = connection.execute(
        "SELECT model, MAX(NULLIF(cwd, '')), "
        + ("COALESCE(superseded, 0)" if has_superseded else "0") + ", "
        + ", ".join(f"COALESCE(SUM({column}), 0)" for column in _TOKEN_COLUMNS)
        + " FROM token_turns WHERE harness = 'agy' AND session_id = ? "
        "AND substr(turn_key, 1, ?) = ? GROUP BY model, 3",
        (session_id, len(key_prefix + "agy:"), key_prefix + "agy:"),
    ).fetchall()
    sup_transcript = {model: tuple(counts) for model, _, sup, *counts in transcript_rows if sup}
    active_transcript = {model: tuple(counts) for model, _, sup, *counts in transcript_rows if not sup}
    sup_budget = {model: tuple(max(a, b) for a, b in zip(sup_ceiling.get(model, zero),
                                                         sup_transcript.get(model, zero)))
                  for model in sup_ceiling.keys() | sup_transcript.keys()}
    newly_superseded: dict[str, tuple[int, ...]] = {}
    historical_residual: dict[str, tuple[int, ...]] = {}
    for key, _, _, model, *counts in prior_rows:
        if counts[-1]:
            bucket = historical_residual if "#sup" in key else newly_superseded
            bucket[model] = tuple(a + b for a, b in zip(bucket.get(model, zero), counts[:6]))
    if newly_superseded:
        for model, counts in newly_superseded.items():
            # Include transcript turns superseded by this cut as well as its residual.
            # A late transcript can replace historical residual, so cap at observed usage.
            ceiling = sup_ceiling.get(model, zero)
            transcript = sup_transcript.get(model, zero)
            prior_residual = historical_residual.get(model, zero)
            stream = stream_by_model.get(model)
            latched = tuple(max(ceiling[i] + counts[i], prior_residual[i] + transcript[i] + counts[i])
                            for i in range(6))
            if stream is not None:
                latched = tuple(min(value, stream[i]) for i, value in enumerate(latched))
            sup_budget[model] = tuple(max(a, b) for a, b in zip(latched, transcript))
        # Store each model ceiling once, even when flat and per-model summaries overlap.
        for row in raw_rows:
            connection.execute(
                "UPDATE agy_stream_totals SET " + ", ".join(f"sup_{col} = 0" for col in _TOKEN_COLUMNS)
                + " WHERE turn_key = ?", (row[0],),
            )
        for model, counts in sup_budget.items():
            candidates = [row for row in raw_rows if row[3] == model]
            if candidates:
                target = max(candidates, key=lambda row: row[0] != flat_key)
                connection.execute(
                    "UPDATE agy_stream_totals SET " + ", ".join(f"sup_{col} = ?" for col in _TOKEN_COLUMNS)
                    + " WHERE turn_key = ?", (*counts, target[0]),
                )
    sup_remaining = _agy_stream_residuals(sup_budget, sup_transcript)
    # Preserve unreported categories until the active transcript has reclassified them.
    active_stream = _agy_stream_residuals(stream_by_model, sup_budget, normalize=False)
    active_remaining = _agy_stream_residuals(active_stream, active_transcript)
    fallback_cwd = next((row[2] for row in reversed(raw_rows) if row[2]), None) or next(
        (row[1] for row in transcript_rows if row[1]), None,
    )
    connection.execute(
        "DELETE FROM token_turns WHERE harness = 'agy' AND session_id = ? AND substr(turn_key, 1, ?) = ?",
        stream_scope,
    )
    models = stream_by_model.keys() | {model for model, counts in sup_budget.items() if counts[5] > 0}
    for superseded, remaining in ((1, sup_remaining), (0, active_remaining)):
        for model, counts in remaining.items():
            if counts[5] <= 0:
                continue
            ts, cwd = latest.get(model, (raw_rows[0][1], fallback_cwd))
            if superseded:
                ts, cwd = historical.get(model, (ts, cwd))
            key = flat_key if len(models) == 1 else f"{flat_key}:{model}"
            if superseded:
                key += "#sup"
            values = _record_values("agy", session_id, key, ts, cwd or fallback_cwd, model, counts)
            if project_override is not None:
                project, task_id, role, host_cwd = project_override
                values = (*values[:4], host_cwd, project, task_id, role, *values[8:])
            connection.execute(_INSERT, values)
            if has_superseded:
                connection.execute("UPDATE token_turns SET superseded = ? WHERE turn_key = ?", (superseded, key))
    current = connection.execute(
        "SELECT * FROM token_turns WHERE harness = 'agy' AND session_id = ? "
        "AND substr(turn_key, 1, ?) = ? ORDER BY turn_key", stream_scope,
    ).fetchall()
    return int(previous != current)


def default_claude_projects_dir() -> Path:
    """Return the configured Claude projects directory."""
    configured = resolve_setting("CLAUDE_PROJECTS_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude" / "projects"


def _workflow_tokens_policy() -> TokensPolicySpec:
    """The active profile's [tokens] table; any problem gives the neutral core defaults."""
    try:
        tokens = load_workflow_policy().tokens
    except Exception:
        return TokensPolicySpec()
    return tokens if isinstance(tokens, TokensPolicySpec) else TokensPolicySpec()


def default_codex_sessions_dirs() -> list[Path]:
    """Return configured session roots, or the existing standard root plus profile extras.

    The environment setting wins when set. Otherwise the scan covers ~/.codex/sessions and
    every [tokens].codex_sessions_dirs entry of the active profile, once each, in order.
    """
    configured = resolve_setting("CODEX_SESSIONS_DIRS")  # "" is an explicit empty list, None is unset
    if configured is not None:
        return [Path(part).expanduser() for part in configured.split(":") if part]
    candidates: list[Path] = [Path.home() / ".codex" / "sessions"]
    for raw in _workflow_tokens_policy().codex_sessions_dirs:
        text = os.path.expandvars(str(raw).strip()) if isinstance(raw, str) else ""
        if text:
            candidates.append(Path(text).expanduser())
    unique: list[Path] = []
    for candidate in candidates:
        if candidate not in unique:
            unique.append(candidate)
    return [candidate for candidate in unique if candidate.is_dir()]


def default_gemini_dirs() -> list[Path]:
    """Return configured Antigravity / Gemini session directories."""
    configured = resolve_setting("GEMINI_DIRS")  # "" is an explicit empty list, None is unset
    if configured is not None:
        return [Path(part).expanduser() for part in configured.split(":") if part]
    return [
        candidate for candidate in (
            Path.home() / ".gemini" / "antigravity-cli" / "conversations",
            Path.home() / ".gemini" / "tmp",
        ) if candidate.is_dir()
    ]


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while pos < n:
        byte = buf[pos]
        pos += 1
        val |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ValueError("Varint overflow")
    raise ValueError("Truncated varint")


def _iter_proto_fields(buf: bytes) -> list[tuple[int, int, int | bytes]]:
    fields: list[tuple[int, int, int | bytes]] = []
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        fnum, wtype = tag >> 3, tag & 7
        if fnum <= 0:
            break
        if wtype == 0:
            val, pos = _read_varint(buf, pos)
            fields.append((fnum, wtype, val))
        elif wtype == 1:
            if pos + 8 > n:
                break
            pos += 8
        elif wtype == 2:
            ln, pos = _read_varint(buf, pos)
            if ln < 0 or pos + ln > n:
                break
            fields.append((fnum, wtype, buf[pos:pos + ln]))
            pos += ln
        elif wtype == 5:
            if pos + 4 > n:
                break
            pos += 4
        else:
            break
    return fields


def _uri_to_cwd(raw_uri: str | None) -> str | None:
    if not raw_uri:
        return None
    s = raw_uri.strip()
    if s.startswith("file://"):
        parsed = urlparse(s)
        return unquote(parsed.path) or None
    return s if s.startswith("/") else None


def _extract_agy_cwd_and_session(conn: sqlite3.Connection, fallback_session_id: str) -> tuple[str, str | None]:
    session_id = fallback_session_id
    cwd: str | None = None
    has_tmeta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trajectory_metadata_blob'"
    ).fetchone()
    if has_tmeta is None:
        return session_id, cwd
    row = conn.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
    if not row or not isinstance(row[0], (bytes, memoryview)):
        return session_id, cwd
    blob = bytes(row[0])
    try:
        for fnum, wtype, val in _iter_proto_fields(blob):
            if fnum == 6 and wtype == 2 and isinstance(val, bytes):
                cand_sid = val.decode("utf-8", errors="ignore").strip()
                if cand_sid:
                    session_id = cand_sid
            elif fnum == 7 and wtype == 2 and isinstance(val, bytes) and cwd is None:
                cwd = _uri_to_cwd(val.decode("utf-8", errors="ignore"))
            elif fnum == 1 and wtype == 2 and isinstance(val, bytes) and cwd is None:
                for sub_f, sub_w, sub_v in _iter_proto_fields(val):
                    if sub_f in (1, 2) and sub_w == 2 and isinstance(sub_v, bytes):
                        cwd = _uri_to_cwd(sub_v.decode("utf-8", errors="ignore"))
                        if cwd:
                            break
    except ValueError:
        pass
    return session_id, cwd


def _extract_agy_model_map(conn: sqlite3.Connection) -> tuple[dict[str, str], str]:
    models_by_group: dict[str, str] = {}
    latest_model = "gemini-4-hydrogen"
    has_gm = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gen_metadata'"
    ).fetchone()
    if has_gm is None:
        return models_by_group, latest_model
    for (raw_data,) in conn.execute("SELECT data FROM gen_metadata ORDER BY idx ASC"):
        if not isinstance(raw_data, (bytes, memoryview)):
            continue
        group_id: str | None = None
        model_name: str | None = None
        try:
            for fnum, wtype, val in _iter_proto_fields(bytes(raw_data)):
                if fnum == 4 and wtype == 2 and isinstance(val, bytes):
                    group_id = val.decode("utf-8", errors="ignore").strip() or None
                elif fnum == 3 and wtype == 2 and isinstance(val, bytes):
                    for sf, sw, sv in _iter_proto_fields(val):
                        if sf == 28 and sw == 2 and isinstance(sv, bytes):
                            cand = sv.decode("utf-8", errors="ignore").strip()
                            if cand:
                                model_name = cand
        except ValueError:
            continue
        if model_name:
            latest_model = model_name
            if group_id:
                models_by_group[group_id] = model_name
    return models_by_group, latest_model


def _sqlite_db_change_signature(db_path: Path, db_stat: os.stat_result) -> tuple[int, int, float]:
    """Return (real_inode, wal_aware_change_signature, effective_mtime) for a mutable SQLite DB."""
    wal_path = Path(str(db_path) + "-wal")
    wal_size = 0
    wal_mtime_ns = 0
    effective_mtime = db_stat.st_mtime
    try:
        wstat = wal_path.stat()
        wal_size = wstat.st_size
        wal_mtime_ns = wstat.st_mtime_ns
        if wstat.st_mtime > effective_mtime:
            effective_mtime = wstat.st_mtime
    except OSError:
        pass
    # Combine sizes and nanosecond timestamps into a positive 62-bit integer signature.
    raw_sig = hash((db_stat.st_size, db_stat.st_mtime_ns, wal_size, wal_mtime_ns)) & 0x3FFF_FFFF_FFFF_FFFF
    return db_stat.st_ino, raw_sig, effective_mtime


def _ingest_agy_sqlite_db(
    connection: sqlite3.Connection,
    db_path: Path,
    observed_at: str,
    scan: _ProfileScan | None = None,
) -> tuple[int, int]:
    """Read-only idempotent ingestion of all completed generation steps in an Antigravity .db file.

    With a profile scan, nothing is written unless the active profile owns the conversation's cwd.
    """
    accepted = 0
    errors = 0
    if db_path.is_symlink() or not db_path.is_file():
        return 0, 0
    resolved = db_path.resolve()
    if not resolved.is_file():
        return 0, 0
    safe_uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    try:
        ext_conn = sqlite3.connect(safe_uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        try:
            ext_conn = sqlite3.connect(safe_uri + "&immutable=1", uri=True, timeout=2.0)
        except sqlite3.Error:
            return 0, 1
    try:
        has_steps = ext_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='steps'"
        ).fetchone()
        if has_steps is None:
            return 0, 0
        session_id, cwd = _extract_agy_cwd_and_session(ext_conn, db_path.stem)
        models_by_group, fallback_model = _extract_agy_model_map(ext_conn)

        rows = ext_conn.execute(
            "SELECT idx, metadata FROM steps WHERE step_type = 15 AND metadata IS NOT NULL ORDER BY idx ASC"
        ).fetchall()
        if scan is not None and not scan.admit(cwd, len(rows)):
            return 0, 0

        for step_idx, raw_meta in rows:
            if not isinstance(raw_meta, (bytes, memoryview)):
                continue
            try:
                ts_iso = observed_at
                group_id: str | None = None
                usage_vars: dict[int, int] = {}
                for fnum, wtype, val in _iter_proto_fields(bytes(raw_meta)):
                    if fnum == 1 and wtype == 2 and isinstance(val, bytes):
                        sec = 0
                        for tf, tw, tv in _iter_proto_fields(val):
                            if tf == 1 and tw == 0 and isinstance(tv, int):
                                sec = tv
                        if sec > 0:
                            ts_iso = datetime.fromtimestamp(sec, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                    elif fnum == 12 and wtype == 2 and isinstance(val, bytes):
                        group_id = val.decode("utf-8", errors="ignore").strip() or None
                    elif fnum == 9 and wtype == 2 and isinstance(val, bytes):
                        for uf, uw, uv in _iter_proto_fields(val):
                            if uw == 0 and isinstance(uv, int):
                                usage_vars[uf] = uv
                if not usage_vars:
                    continue
                in_tok = max(0, int(usage_vars.get(2, 0)))
                out_tok = max(0, int(usage_vars.get(3, 0)))
                cache_read = max(0, int(usage_vars.get(5, 0)))
                reasoning = max(0, int(usage_vars.get(10, 0)))
                total_tok = max(in_tok + cache_read + out_tok, int(usage_vars.get(1, 0)) if usage_vars.get(1, 0) > in_tok + cache_read + out_tok else 0)
                if total_tok <= 0:
                    continue
                model_name = (models_by_group.get(group_id) if group_id else None) or fallback_model
                cursor = connection.execute(
                    _AGY_UPSERT,
                    _record_values(
                        "agy",
                        session_id,
                        f"agy:{session_id}:{step_idx}",
                        ts_iso,
                        cwd,
                        model_name,
                        (in_tok, 0, cache_read, out_tok, reasoning, total_tok),
                    ),
                )
                accepted += cursor.rowcount
            except (ValueError, TypeError, OverflowError):
                errors += 1
        if scan is None or _agy_totals_owned(connection, scan.scope, session_id):
            _reconcile_agy_session(connection, session_id)
    except sqlite3.Error:
        errors += 1
    finally:
        ext_conn.close()
    return accepted, errors


def _build_gemini_project_hash_map(
    connection: sqlite3.Connection, gemini_roots: Sequence[Path], scope: TelemetryScope | None = None,
) -> dict[str, str]:
    """Match Gemini project hashes to known repository and worktree paths the scope owns."""
    owns = scope.owns if scope is not None else (lambda _path: True)
    candidates: dict[str, None] = {}
    repo_roots: list[str] = []
    project_hash_map: dict[str, str] = {}
    for query in (
        "SELECT repo_root, worktree FROM tasks",
        "SELECT repo_root, worktree FROM cuts",
        "SELECT worktree FROM dispatches",
        "SELECT DISTINCT cwd FROM token_turns WHERE cwd IS NOT NULL AND cwd != ''",
    ):
        try:
            for row in connection.execute(query):
                for raw_p in row:
                    if isinstance(raw_p, str) and raw_p and owns(raw_p):
                        candidates.setdefault(raw_p, None)
                if query.endswith("FROM tasks") and row[0] and owns(row[0]):
                    repo_roots.append(row[0])
        except sqlite3.OperationalError:
            continue
    for gem_root in gemini_roots:
        for p_file in gem_root.rglob(".project_root"):
            try:
                raw_p = p_file.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                continue
            if raw_p and owns(raw_p):
                project_hash_map[p_file.parent.name] = raw_p
                candidates.setdefault(raw_p, None)
                repo_roots.append(raw_p)
    for raw_p in repo_roots:
        repo_root = Path(raw_p).expanduser()
        if not repo_root.is_dir():
            continue
        for worktrees_root in (
            repo_root / ".claude" / "worktrees",
            repo_root.parent / f"{repo_root.name}-worktrees",
        ):
            for child in worktrees_root.glob("*"):
                if child.is_dir() and owns(str(child)):
                    candidates.setdefault(str(child), None)
    for raw_p in candidates:
        variants = [raw_p, os.path.normpath(raw_p), str(Path(raw_p).expanduser())]
        try:
            variants.append(str(Path(raw_p).resolve()))
        except OSError:
            pass
        for value in variants:
            project_hash_map.setdefault(hashlib.sha256(value.encode("utf-8")).hexdigest(), raw_p)
    return project_hash_map


def _resolve_gemini_path_cwd(
    file_obj: Path, project_hash_map: dict[str, str] | None,
) -> str | None:
    """Resolve a Gemini log's cwd from nearby markers or project hashes."""
    parents = (file_obj.parent, file_obj.parent.parent)
    for parent in parents:
        p_file = parent / ".project_root"
        try:
            if p_file.is_file():
                cwd = p_file.read_text(encoding="utf-8").strip()
                if cwd:
                    return cwd
        except (OSError, UnicodeError):
            continue
    if project_hash_map:
        for parent in parents:
            if parent.name in project_hash_map:
                return project_hash_map[parent.name]
    return None


def _split_gemini_prompt_and_cached(
    tok: Mapping[str, Any], out_tok: int, thoughts: int, raw_total: int,
) -> tuple[int, int]:
    """Separate uncached input from cache reads across Gemini usage formats."""
    cached = max(0, int(
        tok.get("cached_tokens") or tok.get("cache_read_tokens")
        or tok.get("cachedContentTokenCount") or tok.get("cached") or 0
    ))
    for key in ("promptTokenCount", "prompt_tokens", "prompt"):
        if tok.get(key) is not None:
            p_tot = max(0, int(tok.get(key) or 0))
            if tok.get("input") is not None:
                in_u = max(0, int(tok.get("input") or 0))
                if in_u + cached == p_tot:
                    return in_u, cached
            return (max(0, p_tot - cached) if cached <= p_tot else p_tot), cached
    if "input_tokens" in tok and "input" in tok:
        in_tot = max(0, int(tok.get("input_tokens") or 0))
        in_u = max(0, int(tok.get("input") or 0))
        if in_u + cached == in_tot:
            return in_u, cached
        return (max(0, in_tot - cached) if cached <= in_tot else in_tot), cached
    if "input" in tok:
        val = max(0, int(tok.get("input") or 0))
        if cached > 0 and raw_total > 0:
            if val + cached + out_tok + thoughts == raw_total or val + cached + out_tok == raw_total:
                return val, cached
            if val >= cached and (val + out_tok + thoughts == raw_total or val + out_tok == raw_total):
                return val - cached, cached
        return (max(0, val - cached) if cached <= val else val), cached
    if "input_tokens" in tok:
        val = max(0, int(tok.get("input_tokens") or 0))
        if cached > 0 and raw_total > 0 and val >= cached and (
            val + out_tok + thoughts == raw_total or val + out_tok == raw_total
        ):
            return val - cached, cached
        return val, cached
    return 0, cached


def _ingest_gemini_session_json(
    connection: sqlite3.Connection,
    json_path: Path,
    observed_at: str,
    project_hash_map: dict[str, str] | None = None,
    scan: _ProfileScan | None = None,
) -> tuple[int, int]:
    try:
        payload = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, 1
    if not isinstance(payload, dict):
        return 0, 1
    session_id = str(payload.get("sessionId") or payload.get("conversationId") or json_path.stem)
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) and payload.get("cwd") else None
    if cwd is None and project_hash_map:
        project_hash = payload.get("projectHash")
        if isinstance(project_hash, str):
            cwd = project_hash_map.get(project_hash)
    if cwd is None:
        cwd = _resolve_gemini_path_cwd(json_path, project_hash_map)
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return 0, 0
    if scan is not None:
        turns = sum(isinstance(msg.get("tokens") or msg.get("usage"), dict)
                    for msg in messages if isinstance(msg, dict))
        if not scan.admit(cwd, turns):
            return 0, 0
    accepted = 0
    errors = 0
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        tok = msg.get("tokens") or msg.get("usage")
        if not isinstance(tok, dict):
            continue
        try:
            out_tok = max(0, int(
                tok.get("output") or tok.get("output_tokens") or tok.get("completion_tokens")
                or tok.get("candidatesTokenCount") or tok.get("candidates") or 0
            ))
            thoughts = max(0, int(
                tok.get("thoughts") or tok.get("thinking_tokens") or tok.get("reasoning_tokens")
                or tok.get("thoughtsTokenCount") or 0
            ))
            raw_total = max(0, int(tok.get("total") or tok.get("total_tokens") or tok.get("totalTokenCount") or 0))
            uncached, cached = _split_gemini_prompt_and_cached(tok, out_tok, thoughts, raw_total)
            billed_out = out_tok
            if thoughts > 0 and (raw_total == 0 or raw_total >= uncached + cached + out_tok + thoughts or out_tok < thoughts):
                billed_out += thoughts
            total = max(uncached + cached + billed_out, raw_total)
            billed_out += max(0, total - (uncached + cached + billed_out))
            if total <= 0:
                continue
            msg_id = str(msg.get("id") or idx)
            model = str(msg.get("model") or payload.get("model") or "gemini-unknown")
            ts = str(msg.get("timestamp") or payload.get("lastUpdated") or observed_at)
            cursor = connection.execute(
                _AGY_UPSERT,
                _record_values(
                    "agy", session_id, f"agy:{session_id}:{msg_id}",
                    ts, cwd, model, (uncached, 0, cached, billed_out, thoughts, total),
                ),
            )
            accepted += cursor.rowcount
        except (ValueError, TypeError, AttributeError, OverflowError):
            errors += 1
            continue
    if scan is None or _agy_totals_owned(connection, scan.scope, session_id):
        _reconcile_agy_session(connection, session_id)
    return accepted, errors


_SUBROOTS_CACHE: dict[tuple[str, int | None, int | None], tuple[str, ...]] = {}


def _configured_projects_subroots() -> tuple[str, ...]:
    """The active profile's [tokens].projects_subroots, cached while workflow.toml is unchanged.

    Ingestion attributes every turn, so the file is parsed again only when it changes.
    """
    try:
        path = _policy_file(None, WORKFLOW_FILENAME)
        try:
            info = path.stat()
            key = (str(path), info.st_mtime_ns, info.st_size)
        except OSError:
            key = (str(path), None, None)
        cached = _SUBROOTS_CACHE.get(key)
        if cached is None:
            cached = tuple(load_workflow_policy(path).tokens.projects_subroots)
            _SUBROOTS_CACHE.clear()
            _SUBROOTS_CACHE[key] = cached
        return cached
    except Exception:
        return ()


def attribute_cwd(
    cwd: str | None, *, is_sidechain: bool = False, projects_subroots: Sequence[str] | None = None,
) -> tuple[str | None, str | None, str]:
    """Attribute a working directory to a project, task, and agent role.

    A path under projects/<subroot>/<repo> counts as <repo> only when <subroot> is listed in
    projects_subroots; None reads the list from the active profile (empty by default).
    """
    identity = extract_worktree_identity(cwd or "")
    if identity is not None:
        project, task_id = identity
        return project, task_id, "subagent" if is_sidechain else "executor"
    project = None
    if cwd:
        if projects_subroots is None:
            projects_subroots = _configured_projects_subroots()
        subroots = {entry.strip() for entry in projects_subroots if isinstance(entry, str) and entry.strip()}
        parts = Path(os.path.normpath(cwd)).parts
        for index, part in enumerate(parts):
            if part == "projects" and index + 1 < len(parts):
                project_index = index + 1
                if parts[project_index] in subroots:
                    project_index += 1
                if project_index < len(parts):
                    project = parts[project_index]
                break
    return project, None, "subagent" if is_sidechain else "planner"


def _record_values(
    harness: str, session_id: str, turn_key: str, timestamp: str,
    cwd: str | None, model: str, counts: tuple[int, ...], *,
    is_sidechain: bool = False,
) -> tuple[Any, ...]:
    project, task_id, role = attribute_cwd(cwd, is_sidechain=is_sidechain)
    return (
        turn_key, harness, session_id, timestamp, cwd, project, task_id, role,
        model, *counts,
    )


def _ingest_claude(
    connection: sqlite3.Connection, row: dict[str, Any],
    file_key: str, line_offset: int, observed_at: str,
) -> int:
    if row.get("type") != "assistant":
        return 0
    message = row.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
        return 0
    usage = message["usage"]
    session_id = str(row.get("sessionId") or row.get("session_id") or file_key)
    message_id = str(
        message.get("id") or row.get("requestId") or row.get("uuid") or line_offset
    )
    input_tokens = int(usage.get("input_tokens") or 0)
    cache_create = int(usage.get("cache_creation_input_tokens") or 0)
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    output_tokens = int(usage.get("output_tokens") or 0)
    reasoning = int((usage.get("output_tokens_details") or {}).get("thinking_tokens") or 0)
    counts = (
        input_tokens, cache_create, cache_read, output_tokens, reasoning,
        input_tokens + cache_create + cache_read + output_tokens,
    )
    cursor = connection.execute(_CLAUDE_UPSERT, _record_values(
        "claude", session_id, f"claude:{session_id}:{message_id}",
        str(row.get("timestamp") or observed_at), row.get("cwd"),
        str(message.get("model") or "unknown"), counts,
        is_sidechain=bool(row.get("isSidechain") or row.get("is_sidechain")),
    ))
    return cursor.rowcount


def _stored_codex_context(
    connection: sqlite3.Connection, file_key: str,
) -> dict[str, Any] | None:
    key = f"codex:{file_key}"
    stored = None
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'codex_session_totals'"
    ).fetchone():
        stored = connection.execute(
            "SELECT session_id, cwd, model FROM codex_session_totals WHERE turn_key = ?", (key,),
        ).fetchone()
    if stored is None:
        stored = connection.execute(
            "SELECT session_id, cwd, model FROM token_turns WHERE turn_key IN (?, ?) ORDER BY turn_key",
            (key, key + "#sup"),
        ).fetchone()
    if stored is None:
        return None
    return dict(zip(("session_id", "cwd", "model"), stored))


def _codex_context(
    connection: sqlite3.Connection, file_path: str, file_key: str, offset: int,
) -> dict[str, Any]:
    context = {"session_id": file_key, "cwd": None, "model": "unknown"}
    if not offset:
        return context
    stored = connection.execute(
        "SELECT session_id, cwd, model FROM token_file_contexts WHERE file_path = ?",
        (file_path,),
    ).fetchone()
    if stored is not None:
        context.update(zip(("session_id", "cwd", "model"), stored))
    # The public session row remains authoritative once usage exists.
    return _stored_codex_context(connection, context["session_id"]) or context


def _codex_usage_counts(usage: Mapping[str, Any]) -> tuple[int, ...]:
    raw_input = int(usage.get("input_tokens") or 0)
    cached_input = int(usage.get("cached_input_tokens") or 0)
    cache_write = int(usage.get("cache_write_input_tokens") or 0)
    uncached_input = max(0, raw_input - cached_input)
    output_tokens = int(usage.get("output_tokens") or 0)
    reasoning = int(usage.get("reasoning_output_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (
        uncached_input + cache_write + cached_input + output_tokens
    ))
    return uncached_input, cache_write, cached_input, output_tokens, reasoning, total_tokens


def _ingest_codex(
    connection: sqlite3.Connection, row: dict[str, Any],
    context: dict[str, Any], observed_at: str,
) -> int:
    payload = row.get("payload")
    if not isinstance(payload, dict):
        return 0
    event_type = row.get("type")
    if event_type in ("session_meta", "turn_context"):
        if event_type == "session_meta":
            context["session_id"] = str(
                payload.get("id") or payload.get("session_id") or context["session_id"]
            )
        context["cwd"] = payload.get("cwd") or context["cwd"]
        context["model"] = str(payload.get("model") or context["model"])
        # Latch any cut before moving live metadata to a different worktree.
        _reconcile_codex_session(connection, context["session_id"])
        connection.execute(
            "UPDATE codex_session_totals SET cwd = ?, model = ? WHERE turn_key = ?",
            (context["cwd"], context["model"], f"codex:{context['session_id']}"),
        )
        # Preserve metadata changes even if no token snapshot follows this row.
        project, task_id, role = attribute_cwd(context["cwd"])
        connection.execute(
            "UPDATE token_turns SET cwd = ?, project = ?, task_id = ?, role = ?, "
            "model = ? WHERE turn_key = ?",
            (
                context["cwd"], project, task_id, role, context["model"],
                f"codex:{context['session_id']}",
            ),
        )
        return 0
    if event_type != "event_msg" or payload.get("type") != "token_count":
        return 0
    info = payload.get("info")
    if not isinstance(info, dict) or not isinstance(info.get("total_token_usage"), dict):
        return 0
    counts = _codex_usage_counts(info["total_token_usage"])
    session_id = context["session_id"]
    _upsert_codex_session_total(
        connection, session_id,
        str(row.get("timestamp") or observed_at), context["cwd"], context["model"],
        counts,
    )
    return _reconcile_codex_session(connection, session_id)


def _ingest_agy_stream_jsonl(
    connection: sqlite3.Connection,
    row: dict[str, Any],
    file_key: str,
    line_offset: int,
    observed_at: str,
    *,
    context: dict[str, Any] | None = None,
    project_hash_map: dict[str, str] | None = None,
    sink: list[_AgyUsage] | None = None,
) -> int:
    """Ingest an Antigravity / Gemini CLI stream-json NDJSON usage event.

    With a sink, parsed usage goes to the sink and nothing is written.
    """
    explicit_msg_id = row.get("message_id") or row.get("id") or row.get("turn_id")
    usage = (
        row.get("usage")
        or row.get("usageMetadata")
        or row.get("stats")
        or row.get("tokens")
    )
    if not isinstance(usage, dict) and isinstance(row.get("result"), dict):
        res_obj = row["result"]
        usage = res_obj.get("usage") or res_obj.get("usageMetadata") or res_obj.get("stats") or res_obj.get("tokens")
    sid = row.get("conversation_id") or row.get("conversationId") or row.get("session_id") or row.get("sessionId")
    mod = row.get("model") or (usage.get("model") if isinstance(usage, dict) else None)
    row_cwd = row.get("cwd") if isinstance(row.get("cwd"), str) and row.get("cwd") else None
    project_hash = row.get("projectHash")
    if row_cwd is None and project_hash_map and isinstance(project_hash, str):
        row_cwd = project_hash_map.get(project_hash)
    context = {} if context is None else context
    if isinstance(project_hash, str) and project_hash:
        if sink is not None and row_cwd is None and project_hash != context.get("project_hash"):
            # The session moved to a project this profile cannot resolve; the old cwd is not its cwd.
            context["cwd"] = None
        context["project_hash"] = project_hash
    for key, value in (("session_id", sid), ("model", mod), ("cwd", row_cwd)):
        if value:
            context[key] = value
    if not isinstance(usage, dict):
        return 0
    stats = row.get("stats")
    if not isinstance(stats, dict) and isinstance(row.get("result"), dict):
        stats = row["result"].get("stats")
    models = stats.get("models") if isinstance(stats, dict) else None
    token_fields = (
        "input_tokens", "prompt_tokens", "promptTokenCount", "input", "prompt",
        "cached_tokens", "cache_read_tokens", "cachedContentTokenCount", "cached",
        "output_tokens", "completion_tokens", "candidatesTokenCount", "output", "candidates",
        "thinking_tokens", "reasoning_tokens", "thoughtsTokenCount", "thoughts",
        "total_tokens", "totalTokenCount", "total",
    )
    if not isinstance(models, dict) and not any(isinstance(usage.get(key), int) for key in token_fields):
        models = usage.get("models")
    if isinstance(models, dict) and models:
        accepted = 0
        for model_name, model_stats in models.items():
            if not isinstance(model_stats, dict):
                continue
            model_usage = model_stats.get("tokens", model_stats)
            if not isinstance(model_usage, dict):
                continue
            model_row = {key: value for key, value in row.items() if key not in ("stats", "result")}
            model_row.update(usage=model_usage, model=model_name)
            if row.get("_stream_summary_key") or explicit_msg_id is None:
                model_row["_stream_summary_key"] = f"agy-stream:{sid or context.get('session_id') or file_key}:{model_name}"
            else:
                model_row["message_id"] = f"{explicit_msg_id}:{model_name}"
            accepted += _ingest_agy_stream_jsonl(
                connection, model_row, file_key, line_offset, observed_at,
                # With a sink, a model in the map is not the session's current model.
                context=context if sink is None else dict(context),
                project_hash_map=project_hash_map, sink=sink,
            )
        return accepted
    out_tok = max(0, int(
        usage.get("output_tokens")
        or usage.get("completion_tokens")
        or usage.get("candidatesTokenCount")
        or usage.get("output")
        or usage.get("candidates")
        or 0
    ))
    thoughts = max(0, int(
        usage.get("thinking_tokens")
        or usage.get("reasoning_tokens")
        or usage.get("thoughtsTokenCount")
        or usage.get("thoughts")
        or 0
    ))
    raw_total = max(0, int(usage.get("total_tokens") or usage.get("totalTokenCount") or usage.get("total") or 0))
    uncached, cached = _split_gemini_prompt_and_cached(usage, out_tok, thoughts, raw_total)
    billed_out = out_tok
    if thoughts > 0 and (raw_total == 0 or raw_total >= uncached + cached + out_tok + thoughts or out_tok < thoughts):
        billed_out += thoughts
    total = max(uncached + cached + billed_out, raw_total)
    if total <= 0:
        return 0
    session_id = str(sid or context.get("session_id") or file_key)
    cwd = row_cwd or context.get("cwd")
    model = str(mod or context.get("model") or "gemini-4-hydrogen")
    ts = str(row.get("timestamp") or row.get("created_at") or observed_at)
    if sink is not None:
        cumulative = bool(row.get("_stream_summary_key")) or explicit_msg_id is None
        if not cumulative:
            billed_out += max(0, total - (uncached + cached + billed_out))
        sink.append(_AgyUsage(
            session_id, None if cumulative else f"agy:{session_id}:{explicit_msg_id}", ts, cwd, model,
            (uncached, 0, cached, billed_out, thoughts, total), per_model=bool(row.get("_stream_summary_key")),
        ))
        return 0
    if row.get("_stream_summary_key") or explicit_msg_id is None:
        _ensure_agy_stream_totals(connection)
        turn_key = str(row.get("_stream_summary_key") or f"agy-stream:{session_id}")
        from .evals import _parse_iso_ts

        prior = connection.execute(
            "SELECT ts, total_tokens FROM agy_stream_totals WHERE turn_key = ?", (turn_key,),
        ).fetchone()
        if prior and (total < prior[1] or (total == prior[1] and _parse_iso_ts(ts) <= _parse_iso_ts(prior[0]))):
            ts = prior[0]
        connection.execute(
            "INSERT INTO agy_stream_totals (turn_key, session_id, ts, cwd, model, "
            + ", ".join(_TOKEN_COLUMNS) + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(turn_key) DO UPDATE SET "
            "cwd = COALESCE(NULLIF(excluded.cwd, ''), agy_stream_totals.cwd), "
            "model = CASE WHEN excluded.model NOT IN ('unknown', 'gemini-unknown', '', 'gemini-4-hydrogen') "
            "OR agy_stream_totals.model IN ('unknown', 'gemini-unknown', '') "
            "THEN excluded.model ELSE agy_stream_totals.model END, "
            "ts = excluded.ts, "
            + ", ".join(
                f"{column} = CASE WHEN excluded.total_tokens >= agy_stream_totals.total_tokens "
                f"THEN excluded.{column} ELSE agy_stream_totals.{column} END"
                for column in _TOKEN_COLUMNS
            ),
            (turn_key, session_id, ts, cwd, model, uncached, 0, cached, billed_out, thoughts, total),
        )
        return _reconcile_agy_session(connection, session_id)
    turn_key = f"agy:{session_id}:{explicit_msg_id}"
    billed_out += max(0, total - (uncached + cached + billed_out))
    cursor = connection.execute(
        _AGY_UPSERT,
        _record_values(
            "agy", session_id, turn_key,
            ts, cwd, model, (uncached, 0, cached, billed_out, thoughts, total),
        ),
    )
    _reconcile_agy_session(connection, session_id)
    return cursor.rowcount


def _note_unreadable(error: OSError, unreadable: list[str]) -> None:
    """Record a log location that exists but could not be read; a vanished file is not a problem."""
    if not isinstance(error, (FileNotFoundError, NotADirectoryError)):
        unreadable.append(type(error).__name__)


def _log_files(root: Path, pattern: str, unreadable: list[str]) -> list[Path]:
    """Files below root that match pattern, in a stable order. An absent root has no files."""
    try:
        if not stat.S_ISDIR(os.stat(root).st_mode):
            return []
    except OSError as error:
        _note_unreadable(error, unreadable)
        return []
    found: list[Path] = []
    for directory, subdirectories, names in os.walk(
        root, onerror=lambda error: _note_unreadable(error, unreadable),
    ):
        subdirectories.sort()
        found.extend(Path(directory) / name for name in sorted(names) if fnmatchcase(name, pattern))
    return found


_ZERO_COUNTS = (0,) * len(_TOKEN_COLUMNS)
_LAST_SEEN_COLUMNS = tuple(f"last_seen_{column}" for column in _TOKEN_COLUMNS)


def _add_counts(left: Sequence[int], right: Sequence[int]) -> tuple[int, ...]:
    return tuple(int(a) + int(b) for a, b in zip(left, right))


def _sum_counts(readings: Iterable[Sequence[int]]) -> tuple[int, ...]:
    total = _ZERO_COUNTS
    for counts in readings:
        total = _add_counts(total, counts)
    return total


def _counts_delta(current: Sequence[int], seen: Sequence[int]) -> tuple[int, ...]:
    """Usage in a cumulative reading that an earlier reading of the same session did not cover."""
    return _agy_stream_residuals({"": current}, {"": seen})[""]


def _agy_totals_owned(connection: sqlite3.Connection, scope: TelemetryScope, session_key: str) -> bool:
    """False when a legacy stream total of this session is not owned; it must stay untouched."""
    return all(scope.owns(row[0]) for row in connection.execute(
        "SELECT DISTINCT cwd FROM agy_stream_totals WHERE session_id = ?", (session_key,),
    ))


@dataclass(frozen=True)
class _AgyUsage:
    """One parsed stream event; turn_key is None for a session-cumulative summary."""
    session_id: str
    turn_key: str | None
    ts: str
    cwd: str | None
    model: str
    counts: tuple[int, ...]
    # A summary covers either this one model or, when False, the whole session under its latest model.
    per_model: bool = False


@dataclass(frozen=True)
class _TrackedFile:
    inode: int
    offset: int
    session_id: str
    cwd: str | None
    model: str


@dataclass
class _LogContext:
    """Running metadata of one JSONL file."""
    values: dict[str, Any]
    # False until any cwd was seen: usage before that belongs to nobody yet.
    cwd_known: bool = False
    foreign: bool = False
    owned_model: str = ""
    held: list[_AgyUsage] = field(default_factory=list)


@dataclass
class _CodexCursor:
    """Last cumulative reading of one Codex session; written only once the session is owned."""
    key: str
    seen: tuple[int, ...] = _ZERO_COUNTS
    credited: tuple[int, ...] = _ZERO_COUNTS
    owned: bool = False
    has_baseline: bool = False
    ts: str = ""
    cwd: str | None = None
    model: str = "unknown"


@dataclass
class _AgyCursor:
    """Last cumulative stream readings of one Antigravity session.

    Every key is the opaque key of a model name. models holds one baseline for each model, so no
    usage can move between models. unsplit holds the usage that only a total of the whole session
    has covered so far, under the model that this total named. stored has the models with a row.
    """
    prefix: str = ""
    models: dict[str, tuple[int, ...]] = field(default_factory=dict)
    unsplit: dict[str, tuple[int, ...]] = field(default_factory=dict)
    stored: set[str] = field(default_factory=set)
    owned: bool = False

    def advance(self, readings: Mapping[str, tuple[str, tuple[int, ...]]], per_model: bool) -> dict[str, tuple[int, ...]]:
        """Move the baselines to new readings, given as model -> (key, counts); return the new usage by model."""
        deltas: dict[str, tuple[int, ...]] = {}
        if not per_model:
            covered = _sum_counts([*self.models.values(), *self.unsplit.values()])
            for model, (key, counts) in readings.items():
                deltas[model] = _counts_delta(counts, covered)
                self.unsplit[key] = _add_counts(self.unsplit.get(key, _ZERO_COUNTS), deltas[model])
        else:
            for model, (key, counts) in readings.items():
                seen = self.models.get(key, _ZERO_COUNTS)
                if counts[5] > seen[5]:
                    self.models[key] = counts
                delta, unsplit = _counts_delta(counts, seen), self.unsplit.pop(key, _ZERO_COUNTS)
                deltas[model] = _counts_delta(delta, unsplit)
                self.unsplit[key] = _counts_delta(unsplit, delta)
            # A total can also cover models that it did not name. Spend what is left one model at a time.
            # Models without a row come first, so it hides another profile's model before it hides usage
            # of a model that this profile is known to run. Then the larger count comes first: neither
            # a model name nor its random key may decide the order.
            def rank(key: str, counts: tuple[int, ...]) -> tuple[Any, ...]:
                return key in self.stored, -counts[5], counts

            order = sorted(deltas, key=lambda model: rank(readings[model][0], deltas[model]))
            for named in sorted(self.unsplit, key=lambda key: rank(key, self.unsplit[key])):
                for model in order:
                    delta, left = deltas[model], self.unsplit[named]
                    deltas[model] = _counts_delta(delta, left)
                    self.unsplit[named] = _counts_delta(left, delta)
        self.unsplit = {key: counts for key, counts in self.unsplit.items() if counts[5] > 0}
        return {model: delta for model, delta in deltas.items() if delta[5] > 0}


class _ProfileScan:
    """Scan shared log roots for one profile.

    Only usage whose cwd the profile owns is written. A file or session with no owned turn leaves no
    row at all, so it is read again from the start on the next sync. Cumulative readings (Codex, and
    Antigravity stream summaries) are credited as deltas, so usage from another profile's part of a
    session moves the cursor and is never credited.
    """

    def __init__(
        self, connection: sqlite3.Connection, scope: TelemetryScope, observed_at: str,
        cutoff: float | None, summary: dict[str, int], unreadable: list[str],
    ) -> None:
        self.connection = connection
        self.scope = scope
        self.observed_at = observed_at
        self.cutoff = cutoff
        self.summary = summary
        self.unreadable = unreadable
        self.hash_map: dict[str, str] = {}
        self._visited: set[str] = set()
        self._codex: dict[str, _CodexCursor] = {}
        self._agy: dict[str, _AgyCursor] = {}
        self._salt = ""
        # The salt that stored cursors depend on; the caller saves it in the same transaction.
        self.used_salt: str | None = None
        self._tracked = {
            row[0]: _TrackedFile(row[1], row[2], row[3], row[4] if scope.owns(row[4]) else None, row[5])
            for row in connection.execute(
                "SELECT w.file_path, w.inode, w.byte_offset, c.session_id, c.cwd, c.model "
                "FROM token_watermarks w JOIN token_file_contexts c ON c.file_path = w.file_path "
                "WHERE c.owner_profile = ?", (scope.name,),
            )
        }

    # ---------------------------------------------------------------- shared steps

    def run(self, claude_root: Path, codex_roots: Sequence[Path], gemini_roots: Sequence[Path]) -> None:
        for path in _log_files(claude_root, "*.jsonl", self.unreadable):
            self._scan_jsonl("claude", path)
        # Rollout names start with their timestamp: name order replays a resumed session in order.
        codex_files = [path for root in codex_roots for path in _log_files(root, "*.jsonl", self.unreadable)]
        for path in sorted(codex_files, key=lambda path: (path.name, str(path))):
            self._scan_jsonl("codex", path)
        self._save_codex_cursors()
        if gemini_roots:
            self.hash_map = _build_gemini_project_hash_map(self.connection, gemini_roots, self.scope)
        for root in gemini_roots:
            for path in _log_files(root, "*.db", self.unreadable):
                if (not path.is_symlink() and path.name != "conversation_summaries.db"
                        and path.resolve().is_relative_to(root.resolve())):
                    self._scan_agy_db(path)
            for path in _log_files(root, "session-*.json", self.unreadable):
                self._scan_gemini_json(path)
            for path in _log_files(root, "*.jsonl", self.unreadable):
                self._scan_jsonl("agy", path)
        self._save_agy_cursors()

    def admit(self, cwd: str | None, turns: int = 1) -> bool:
        """True when the profile owns cwd; otherwise count the usage as skipped."""
        status = self.scope.classify(cwd)
        if status == OWNED:
            return True
        self.summary["turns_skipped_foreign" if status == FOREIGN else "turns_skipped_unmapped"] += turns
        return False

    def _first_visit(self, path: Path) -> str | None:
        file_path = str(path.absolute())
        if file_path in self._visited:
            return None
        self._visited.add(file_path)
        return file_path

    def _is_too_old(self, file_path: str, mtime: float) -> bool:
        return file_path not in self._tracked and self.cutoff is not None and mtime < self.cutoff

    def _track(
        self, file_path: str, inode: int, offset: int, *,
        session_id: str, cwd: str | None = None, model: str = "",
    ) -> None:
        """Save the watermark of a file with an owned turn; a cwd the profile does not own is dropped."""
        self.connection.execute(
            "INSERT INTO token_file_contexts (file_path, session_id, cwd, model, owner_profile) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(file_path) DO UPDATE SET "
            "session_id = excluded.session_id, cwd = excluded.cwd, model = excluded.model, "
            "owner_profile = excluded.owner_profile",
            (file_path, session_id, cwd if self.scope.owns(cwd) else None, model, self.scope.name),
        )
        self.connection.execute(
            "INSERT INTO token_watermarks (file_path, inode, byte_offset, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(file_path) DO UPDATE SET inode = excluded.inode, "
            "byte_offset = excluded.byte_offset, updated_at = excluded.updated_at",
            (file_path, inode, offset, self.observed_at),
        )

    # ---------------------------------------------------------------- JSONL files

    def _scan_jsonl(self, harness: str, path: Path) -> None:
        file_path = self._first_visit(path)
        if file_path is None:
            return
        try:
            info = path.stat()
            tracked = self._tracked.get(file_path)
            if self._is_too_old(file_path, info.st_mtime):
                return
            if tracked is not None and (tracked.inode, tracked.offset) == (info.st_ino, info.st_size):
                return
            stream = path.open("rb")
        except OSError as error:
            _note_unreadable(error, self.unreadable)
            return
        ingest = {"claude": self._claude_row, "codex": self._codex_row, "agy": self._agy_row}[harness]
        with stream:
            info = os.fstat(stream.fileno())
            if tracked is not None and (tracked.inode != info.st_ino or tracked.offset > info.st_size):
                tracked = None  # rotated or truncated: this is a different file under the same name
            context = self._start_context(harness, path, tracked)
            offset = tracked.offset if tracked is not None else 0
            has_owned = tracked is not None
            errors = 0
            self.summary["files_scanned"] += 1
            stream.seek(offset)
            while True:
                line_offset = stream.tell()
                raw_line = stream.readline()
                if not raw_line.endswith(b"\n"):
                    break
                offset = stream.tell()
                if not raw_line.strip():
                    continue
                try:
                    row = json.loads(raw_line)
                    if not isinstance(row, dict):
                        raise ValueError("JSONL row must be an object")
                    has_owned = ingest(row, path.stem, line_offset, context) or has_owned
                except (ValueError, TypeError, AttributeError, OverflowError):
                    errors += 1
        self.summary["turns_skipped_unmapped"] += len(context.held)
        if has_owned or not context.foreign:
            # A damaged line in a log that only another profile uses is not this profile's gap.
            self.summary["parse_errors"] += errors
        if has_owned:
            self._track(
                file_path, info.st_ino, offset, session_id=str(context.values["session_id"] or path.stem),
                cwd=context.values["cwd"], model=context.owned_model,
            )

    def _start_context(self, harness: str, path: Path, tracked: _TrackedFile | None) -> _LogContext:
        if tracked is not None:
            # A NULL cwd means the session was last seen outside this profile: never guess it again.
            return _LogContext(
                {"session_id": tracked.session_id, "cwd": tracked.cwd, "model": tracked.model or None},
                cwd_known=True, owned_model=tracked.model,
            )
        cwd = _resolve_gemini_path_cwd(path, self.hash_map) if harness == "agy" else None
        return _LogContext(
            {"session_id": path.stem if harness == "codex" else None, "cwd": cwd, "model": None},
            cwd_known=cwd is not None,
        )

    def _tools(self, row: dict[str, Any], harness: str, file_key: str, line_offset: int,
               context: _LogContext) -> None:
        try:
            _ingest_tool_telemetry(
                self.connection, row, harness, file_key, line_offset, self.observed_at,
                context.values if harness == "codex" else None,
            )
        except (ValueError, TypeError, AttributeError, OverflowError):
            self.summary["parse_errors"] += 1

    def _claude_row(self, row: dict[str, Any], file_key: str, line_offset: int, context: _LogContext) -> bool:
        cwd = row.get("cwd")
        context.foreign = context.foreign or self.scope.classify(cwd) == FOREIGN
        if not self.scope.owns(cwd):
            message = row.get("message")
            if row.get("type") == "assistant" and isinstance(message, dict) and isinstance(message.get("usage"), dict):
                self.admit(cwd)
            return False
        accepted = _ingest_claude(self.connection, row, file_key, line_offset, self.observed_at)
        self.summary["turns_upserted"] += accepted
        self._tools(row, "claude", file_key, line_offset, context)
        return accepted > 0

    # ---------------------------------------------------------------- Codex

    def _codex_row(self, row: dict[str, Any], file_key: str, line_offset: int, context: _LogContext) -> bool:
        values = context.values
        payload = row.get("payload")
        if not isinstance(payload, dict):
            return False
        kind = row.get("type")
        if kind in ("session_meta", "turn_context"):
            if kind == "session_meta":
                values["session_id"] = str(payload.get("id") or payload.get("session_id") or values["session_id"])
            values["cwd"] = payload.get("cwd") or values["cwd"]
            values["model"] = str(payload.get("model") or values["model"] or "unknown")
        status = self.scope.classify(values["cwd"])
        context.foreign = context.foreign or status == FOREIGN
        if status == OWNED:
            context.owned_model = str(values["model"] or "unknown")
        elif values["cwd"] is not None or context.cwd_known:
            # The same rule as in _agy_row: never lend another profile's model to an owned turn.
            values["model"] = context.owned_model or "unknown"
        if self.scope.owns(row.get("cwd") or values["cwd"]):
            self._tools(row, "codex", file_key, line_offset, context)
        if kind != "event_msg" or payload.get("type") != "token_count":
            return False
        info = payload.get("info")
        if not isinstance(info, dict) or not isinstance(info.get("total_token_usage"), dict):
            return False
        return self._credit_codex(row, info, values, status == OWNED)

    def _credit_codex(
        self, row: dict[str, Any], info: dict[str, Any], values: dict[str, Any], owned: bool,
    ) -> bool:
        counts = _codex_usage_counts(info["total_token_usage"])
        session_id = str(values["session_id"])
        cursor = self._codex_cursor(session_id)
        if counts[5] <= cursor.seen[5]:
            return owned and cursor.owned
        if not cursor.has_baseline:
            # A log can open in the middle of a session (its earlier file is gone). The part of the
            # first reading that precedes its own turn has no known owner, so nobody is credited.
            last = info.get("last_token_usage")
            last_counts = _codex_usage_counts(last) if isinstance(last, dict) else _ZERO_COUNTS
            if 0 < last_counts[5] < counts[5]:
                cursor.seen = _counts_delta(counts, last_counts)
            cursor.has_baseline = True
        delta = _counts_delta(counts, cursor.seen)
        cursor.seen = counts
        if not owned:
            self.admit(values["cwd"])
            return False
        ts = str(row.get("timestamp") or self.observed_at)
        model = str(values["model"] or "unknown")
        self.summary["turns_upserted"] += self.connection.execute(
            _INSERT + "ON CONFLICT(turn_key) DO NOTHING",
            _record_values("codex", session_id, f"{cursor.key}:{counts[5]}", ts, values["cwd"], model, delta),
        ).rowcount
        cursor.credited = _add_counts(cursor.credited, delta)
        cursor.owned = True
        cursor.ts, cursor.cwd, cursor.model = ts, values["cwd"], model
        return True

    def _lock_ledger(self) -> None:
        """Take the write lock before reading a cursor, so two syncs cannot credit one delta twice."""
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN IMMEDIATE")

    def _codex_cursor(self, session_id: str) -> _CodexCursor:
        if session_id not in self._codex:
            self._lock_ledger()
            self._codex[session_id] = self._load_codex_cursor(session_id)
        return self._codex[session_id]

    def _load_codex_cursor(self, session_id: str) -> _CodexCursor:
        key = f"codex:{session_id}"
        legacy: tuple[str | None, tuple[int, ...]] | None = None
        for candidate in (key, _SCOPED_PREFIX + key):
            row = self.connection.execute(
                f"SELECT ts, cwd, model, {', '.join(_TOKEN_COLUMNS)}, {', '.join(_LAST_SEEN_COLUMNS)} "
                "FROM codex_session_totals WHERE turn_key = ?", (candidate,),
            ).fetchone()
            if row is not None and row[-1] is not None:
                return _CodexCursor(
                    candidate, seen=tuple(row[9:15]), credited=tuple(row[3:9]), owned=True,
                    has_baseline=True, ts=row[0], cwd=row[1], model=row[2],
                )
            if row is not None:
                legacy = (row[1], tuple(row[3:9]))
        if legacy is None:
            rows = self.connection.execute(
                f"SELECT cwd, {', '.join(_TOKEN_COLUMNS)} FROM token_turns WHERE turn_key IN (?, ?) "
                "ORDER BY turn_key", (key, key + "#sup"),
            ).fetchall()
            if not rows:
                return _CodexCursor(key)
            legacy = (rows[0][0], tuple(sum(row[1 + index] for row in rows) for index in range(6)))
        # A legacy row holds the whole session under one cwd. An owned one already counts its total;
        # any other one is left as it is, and the owned parts are read again beside it.
        cwd, counts = legacy
        if not self.scope.owns(cwd):
            return _CodexCursor(_SCOPED_PREFIX + key)
        return _CodexCursor(
            _SCOPED_PREFIX + key, seen=counts, owned=True, has_baseline=True, ts=self.observed_at, cwd=cwd,
        )

    def _save_codex_cursors(self) -> None:
        columns = ("turn_key", "session_id", "ts", "cwd", "model", *_TOKEN_COLUMNS, *_LAST_SEEN_COLUMNS)
        for session_id, cursor in self._codex.items():
            if cursor.owned:
                self.connection.execute(
                    f"INSERT INTO codex_session_totals ({', '.join(columns)}) "
                    f"VALUES ({', '.join('?' for _ in columns)}) ON CONFLICT(turn_key) DO UPDATE SET "
                    + ", ".join(f"{column} = excluded.{column}" for column in columns[1:]),
                    (cursor.key, session_id, cursor.ts, cursor.cwd, cursor.model, *cursor.credited, *cursor.seen),
                )

    # ---------------------------------------------------------------- Antigravity / Gemini

    def _scan_agy_db(self, path: Path) -> None:
        file_path = self._first_visit(path)
        if file_path is None:
            return
        try:
            inode, signature, mtime = _sqlite_db_change_signature(path, path.stat())
        except OSError as error:
            _note_unreadable(error, self.unreadable)
            return
        tracked = self._tracked.get(file_path)
        if self._is_too_old(file_path, mtime) or (
            tracked is not None and (tracked.inode, tracked.offset) == (inode, signature)
        ):
            return
        self.summary["files_scanned"] += 1
        accepted, errors = _ingest_agy_sqlite_db(self.connection, path, self.observed_at, self)
        self.summary["turns_upserted"] += accepted
        self.summary["parse_errors"] += errors
        if accepted and not errors:
            self._track(file_path, inode, signature, session_id=path.stem)

    def _scan_gemini_json(self, path: Path) -> None:
        file_path = self._first_visit(path)
        if file_path is None:
            return
        try:
            info = path.stat()
            if self._is_too_old(file_path, info.st_mtime):
                return
            raw = path.read_bytes()
        except OSError as error:
            _note_unreadable(error, self.unreadable)
            return
        signature = _content_signature(info.st_size, raw)
        tracked = self._tracked.get(file_path)
        if tracked is not None and (tracked.inode, tracked.offset) == (info.st_ino, signature):
            return
        self.summary["files_scanned"] += 1
        accepted, errors = _ingest_gemini_session_json(
            self.connection, path, self.observed_at, self.hash_map, self,
        )
        self.summary["turns_upserted"] += accepted
        if self.scope.classify(_resolve_gemini_path_cwd(path, self.hash_map)) != FOREIGN:
            self.summary["parse_errors"] += errors
        if accepted and not errors:
            self._track(file_path, info.st_ino, signature, session_id=path.stem)

    def _agy_row(self, row: dict[str, Any], file_key: str, line_offset: int, context: _LogContext) -> bool:
        values = context.values
        usage: list[_AgyUsage] = []
        _ingest_agy_stream_jsonl(
            self.connection, row, file_key, line_offset, self.observed_at,
            context=values, project_hash_map=self.hash_map, sink=usage,
        )
        cwd = values["cwd"]
        status = self.scope.classify(cwd)
        context.foreign = context.foreign or status == FOREIGN
        # A project hash that this profile cannot resolve is a place too, and not one of its own.
        located = cwd is not None or bool(values.get("project_hash"))
        if status == OWNED:
            context.owned_model = str(values["model"] or "")
        elif located or context.cwd_known:
            # A model that another profile used must not label a later owned row that names none.
            values["model"] = context.owned_model or None
        has_owned = False
        if located and not context.cwd_known:
            # The first place of the session also names the owner of the turns that came before it.
            context.cwd_known = True
            held, context.held = context.held, []
            for event in held:
                has_owned = self._agy_turn(event, cwd) or has_owned
        summaries = [event for event in usage if event.turn_key is None]
        for event in usage:
            if event.turn_key is None:
                continue
            if context.cwd_known:
                has_owned = self._agy_turn(event, event.cwd) or has_owned
            else:
                context.held.append(event)
        return (self._credit_agy_summary(summaries) if summaries else False) or has_owned

    def _agy_turn(self, event: _AgyUsage, cwd: str | None) -> bool:
        if not self.admit(cwd):
            return False
        self.summary["turns_upserted"] += self.connection.execute(_AGY_UPSERT, _record_values(
            "agy", event.session_id, str(event.turn_key), event.ts, cwd, event.model, event.counts,
        )).rowcount
        if _agy_totals_owned(self.connection, self.scope, event.session_id):
            _reconcile_agy_session(self.connection, event.session_id)
        return True

    def _credit_agy_summary(self, events: Sequence[_AgyUsage]) -> bool:
        """Credit the part of one cumulative summary (one entry per model) that is new and owned."""
        session_id, cwd, ts = events[0].session_id, events[0].cwd, events[0].ts
        cursor = self._agy_cursor(session_id)
        deltas = cursor.advance(
            {event.model: (self._model_key(event.model), event.counts) for event in events}, events[0].per_model,
        )
        if not deltas:
            return self.scope.owns(cwd) and cursor.owned
        if not self.admit(cwd):
            return False
        flat_key = f"{cursor.prefix}agy-stream:{session_id}"
        stored = dict(self.connection.execute(
            "SELECT turn_key, model FROM agy_stream_totals WHERE session_id = ?", (cursor.prefix + session_id,),
        ).fetchall())
        for model, delta in deltas.items():
            # A legacy flat total already spans every model, so new usage must grow that same row.
            key = flat_key if flat_key in stored else next(
                (key for key, known in stored.items() if known == model), f"{flat_key}:{model}")
            self.connection.execute(
                "INSERT INTO agy_stream_totals (turn_key, session_id, ts, cwd, model, "
                + ", ".join(_TOKEN_COLUMNS) + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(turn_key) DO UPDATE SET ts = excluded.ts, cwd = excluded.cwd, "
                + ", ".join(f"{column} = agy_stream_totals.{column} + excluded.{column}"
                            for column in _TOKEN_COLUMNS),
                (key, cursor.prefix + session_id, ts, cwd, model, *delta),
            )
            cursor.stored.add(self._model_key(model))
        cursor.owned = True
        self.summary["turns_upserted"] += _reconcile_agy_session(
            self.connection, session_id, key_prefix=cursor.prefix,
        )
        return True

    def _agy_cursor(self, session_id: str) -> _AgyCursor:
        if session_id not in self._agy:
            self._lock_ledger()
            self._agy[session_id] = self._load_agy_cursor(session_id)
        return self._agy[session_id]

    def _model_key(self, model: str) -> str:
        """An opaque key for a model name: a ledger must not name a model that only others used."""
        if not self._salt:
            row = None
            if "ledger_salt" in _columns(self.connection, "token_sync_meta"):
                row = self.connection.execute("SELECT ledger_salt FROM token_sync_meta").fetchone()
            self._salt = (row[0] if row else None) or secrets.token_hex(32)
        return hmac.new(self._salt.encode(), model.encode(errors="surrogatepass"), hashlib.sha256).hexdigest()

    def _load_agy_cursor(self, session_id: str) -> _AgyCursor:
        for prefix in ("", _SCOPED_PREFIX):
            rows = self.connection.execute(
                f"SELECT turn_key, cwd, model, foreign_baselines, {', '.join(_TOKEN_COLUMNS)}, "
                f"{', '.join(_LAST_SEEN_COLUMNS)} FROM agy_stream_totals WHERE session_id = ? ORDER BY turn_key",
                (prefix + session_id,),
            ).fetchall()
            if not rows:
                return _AgyCursor(prefix)
            cursor = _AgyCursor(prefix, owned=True)
            scoped = any(row[-1] is not None for row in rows)
            if not scoped and not all(self.scope.owns(row[1]) for row in rows):
                continue
            legacy_total: tuple[str, tuple[int, ...]] | None = None
            for turn_key, _, model, baselines, *counts in rows:
                key = self._model_key(model)
                cursor.stored.add(key)
                if not scoped and turn_key == f"{prefix}agy-stream:{session_id}":
                    legacy_total = (key, tuple(counts[:6]))  # it spans every model
                    continue
                reading = [value or 0 for value in counts[6:]] if scoped else counts[:6]
                cursor.models[key] = _add_counts(cursor.models.get(key, _ZERO_COUNTS), reading)
                if baselines:
                    stored = json.loads(baselines)
                    cursor.unsplit = {key: tuple(value) for key, value in stored["unsplit"].items()}
                    cursor.models.update({key: tuple(value) for key, value in stored["models"].items()})
            if legacy_total is not None:
                key, total = legacy_total
                cursor.unsplit[key] = _counts_delta(total, _sum_counts(cursor.models.values()))
            return cursor
        return _AgyCursor(_SCOPED_PREFIX)

    def _save_agy_cursors(self) -> None:
        """Keep each owned model's baseline on its own row, and every other one under its opaque key."""
        for session_id, cursor in self._agy.items():
            if not cursor.owned:
                continue
            rows = self.connection.execute(
                "SELECT turn_key, model FROM agy_stream_totals WHERE session_id = ? ORDER BY turn_key",
                (cursor.prefix + session_id,),
            ).fetchall()
            foreign = dict(cursor.models)
            readings = [foreign.pop(self._model_key(model), _ZERO_COUNTS) for _, model in rows]
            baselines: str | None = json.dumps({"unsplit": cursor.unsplit, "models": foreign}, sort_keys=True)
            for (key, _), reading in zip(rows, readings):
                self.connection.execute(
                    "UPDATE agy_stream_totals SET foreign_baselines = ?, "
                    + ", ".join(f"{column} = ?" for column in _LAST_SEEN_COLUMNS)
                    + " WHERE turn_key = ?", (baselines, *reading, key),
                )
                baselines = None  # the first row holds them for the whole session
            self.used_salt = self._salt


def _content_signature(size: int, raw: bytes) -> int:
    return ((size & 0xFFFF_FFFF) << 30) ^ (zlib.crc32(raw) & 0x3FFF_FFFF)


def _supersede_recut_turns(connection: sqlite3.Connection, scope: TelemetryScope) -> None:
    """Retire owned turns that are older than their task's latest cut."""
    from .evals import _load_task_cuts, _parse_iso_ts

    if "superseded" not in _columns(connection, "token_turns"):
        return
    for (proj, tid), (cutoff, _, count) in _load_task_cuts(connection).items():
        if count < 2:
            continue
        rows = connection.execute(
            "SELECT turn_key, ts, harness, session_id, cwd FROM token_turns WHERE project = ? AND task_id = ? "
            "AND COALESCE(superseded, 0) = 0", (proj, tid)).fetchall()
        newly_superseded = [row for row in rows if _parse_iso_ts(row[1]) < cutoff and scope.owns(row[4])]
        connection.executemany("UPDATE token_turns SET superseded = 1 WHERE turn_key = ?",
                               [(row[0],) for row in newly_superseded])
        for sid in {row[3] for row in newly_superseded if row[2] == "agy"}:
            for prefix in ("", _SCOPED_PREFIX) if scope.is_scoped else ("",):
                if _agy_totals_owned(connection, scope, prefix + sid):
                    _reconcile_agy_session(connection, sid, key_prefix=prefix)
    # Re-cuts can supersede rows between syncs, even when no file grew.
    codex_cuts = connection.execute(
        "SELECT turn_key, session_id, cwd FROM token_turns WHERE harness = 'codex' "
        "AND COALESCE(superseded, 0) = 1"
    ).fetchall()
    for key, sid, cwd in codex_cuts:
        suffix = f"codex:{sid}"
        if key.endswith(suffix) and scope.owns(cwd):
            _reconcile_codex_session(connection, sid, key_prefix=key[:-len(suffix)])


def _scan_unscoped(
    connection: sqlite3.Connection, claude_root: Path, codex_roots: Sequence[Path],
    gemini_roots: Sequence[Path], observed_at: str, cutoff: float | None,
    summary: dict[str, int], unreadable: list[str],
) -> None:
    """Scan for the legacy single-profile ledger: every session belongs to it."""
    watermarks = {
        stored[0]: (stored[1], stored[2])
        for stored in connection.execute(
            "SELECT file_path, inode, byte_offset FROM token_watermarks"
        )
    }
    seen: set[str] = set()
    for harness, root in [("claude", claude_root), *(
        ("codex", directory) for directory in codex_roots
    )]:
        # Recursive discovery includes Claude's usual */*.jsonl layout and
        # nested subagent logs, as well as Codex's date directories.
        for path in _log_files(root, "*.jsonl", unreadable):
            file_path = str(path.absolute())
            if file_path in seen:
                continue
            seen.add(file_path)
            try:
                file_stat = path.stat()
            except OSError as error:
                _note_unreadable(error, unreadable)
                continue
            watermark = watermarks.get(file_path)
            if watermark is None and cutoff is not None and file_stat.st_mtime < cutoff:
                continue
            if watermark == (file_stat.st_ino, file_stat.st_size):
                continue
            try:
                stream = path.open("rb")
            except OSError as error:
                _note_unreadable(error, unreadable)
                continue
            with stream:
                file_stat = os.fstat(stream.fileno())
                offset = 0
                if watermark is not None:
                    previous_inode, previous_offset = watermark
                    if previous_inode == file_stat.st_ino and previous_offset <= file_stat.st_size:
                        offset = previous_offset
                summary["files_scanned"] += 1
                context = (
                    _codex_context(connection, file_path, path.stem, offset)
                    if harness == "codex" else None
                )
                stream.seek(offset)
                while True:
                    line_offset = stream.tell()
                    raw_line = stream.readline()
                    if not raw_line or not raw_line.endswith(b"\n"):
                        break
                    offset = stream.tell()
                    if not raw_line.strip():
                        continue
                    try:
                        row = json.loads(raw_line)
                        if not isinstance(row, dict):
                            raise ValueError("JSONL row must be an object")
                        if harness == "claude":
                            accepted = _ingest_claude(
                                connection, row, path.stem, line_offset, observed_at,
                            )
                        else:
                            accepted = _ingest_codex(connection, row, context, observed_at)
                    except (ValueError, TypeError, AttributeError, OverflowError):
                        summary["parse_errors"] += 1
                        continue
                    try:
                        _ingest_tool_telemetry(
                            connection, row, harness, path.stem, line_offset, observed_at, context,
                        )
                    except (ValueError, TypeError, AttributeError, OverflowError):
                        summary["parse_errors"] += 1
                    summary["turns_upserted"] += accepted
                if context is not None:
                    connection.execute(
                        "INSERT INTO token_file_contexts "
                        "(file_path, session_id, cwd, model) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(file_path) DO UPDATE SET "
                        "session_id = excluded.session_id, cwd = excluded.cwd, "
                        "model = excluded.model",
                        (file_path, context["session_id"], context["cwd"], context["model"]),
                    )
                connection.execute(
                    "INSERT INTO token_watermarks "
                    "(file_path, inode, byte_offset, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(file_path) DO UPDATE SET inode = excluded.inode, "
                    "byte_offset = excluded.byte_offset, updated_at = excluded.updated_at",
                    (file_path, file_stat.st_ino, offset, observed_at),
                )
    project_hash_map = _build_gemini_project_hash_map(connection, gemini_roots) if gemini_roots else {}
    unattributed_agy_sessions = {
        str(r[0]) for r in connection.execute(
            "SELECT DISTINCT session_id FROM token_turns WHERE harness = 'agy' "
            "AND (cwd IS NULL OR cwd = '' OR project IS NULL OR task_id IS NULL)"
        )
    }
    for gem_root in gemini_roots:
        if not gem_root.is_dir():
            continue
        for db_file in _log_files(gem_root, "*.db", unreadable):
            if db_file.is_symlink():
                continue
            if not db_file.resolve().is_relative_to(gem_root.resolve()):
                continue
            if db_file.name == "conversation_summaries.db":
                continue
            file_path = str(db_file.absolute())
            if file_path in seen:
                continue
            seen.add(file_path)
            try:
                fstat = db_file.stat()
            except OSError as error:
                _note_unreadable(error, unreadable)
                continue
            real_ino, change_sig, eff_mtime = _sqlite_db_change_signature(db_file, fstat)
            wm = watermarks.get(file_path)
            if wm is None and cutoff is not None and eff_mtime < cutoff:
                continue
            if wm == (real_ino, change_sig):
                continue
            summary["files_scanned"] += 1
            acc, errs = _ingest_agy_sqlite_db(connection, db_file, observed_at)
            summary["turns_upserted"] += acc
            summary["parse_errors"] += errs
            if errs == 0:
                connection.execute(
                    "INSERT INTO token_watermarks (file_path, inode, byte_offset, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(file_path) DO UPDATE SET inode = excluded.inode, "
                    "byte_offset = excluded.byte_offset, updated_at = excluded.updated_at",
                    (file_path, real_ino, change_sig, observed_at),
                )
        for sj_file in _log_files(gem_root, "session-*.json", unreadable):
            file_path = str(sj_file.absolute())
            if file_path in seen:
                continue
            seen.add(file_path)
            try:
                fstat = sj_file.stat()
                raw_sj = sj_file.read_bytes()
            except OSError as error:
                _note_unreadable(error, unreadable)
                continue
            wm = watermarks.get(file_path)
            if wm is None and cutoff is not None and fstat.st_mtime < cutoff:
                continue
            sj_sig = _content_signature(fstat.st_size, raw_sj)
            if wm == (fstat.st_ino, sj_sig):
                if not unattributed_agy_sessions:
                    continue
                try:
                    payload = json.loads(raw_sj)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                sid = str(payload.get("sessionId") or payload.get("conversationId") or sj_file.stem)
                cwd = payload.get("cwd")
                if not isinstance(cwd, str) or not cwd:
                    project_hash = payload.get("projectHash")
                    cwd = project_hash_map.get(project_hash) if isinstance(project_hash, str) else None
                cwd = cwd or _resolve_gemini_path_cwd(sj_file, project_hash_map)
                if sid not in unattributed_agy_sessions or not cwd:
                    continue
            summary["files_scanned"] += 1
            acc, errs = _ingest_gemini_session_json(connection, sj_file, observed_at, project_hash_map)
            summary["turns_upserted"] += acc
            summary["parse_errors"] += errs
            if errs == 0:
                connection.execute(
                    "INSERT INTO token_watermarks (file_path, inode, byte_offset, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(file_path) DO UPDATE SET inode = excluded.inode, "
                    "byte_offset = excluded.byte_offset, updated_at = excluded.updated_at",
                    (file_path, fstat.st_ino, sj_sig, observed_at),
                )
        for gj_file in _log_files(gem_root, "*.jsonl", unreadable):
            file_path = str(gj_file.absolute())
            if file_path in seen:
                continue
            seen.add(file_path)
            try:
                fstat = gj_file.stat()
            except OSError as error:
                _note_unreadable(error, unreadable)
                continue
            wm = watermarks.get(file_path)
            if wm is None and cutoff is not None and fstat.st_mtime < cutoff:
                continue
            if wm == (fstat.st_ino, fstat.st_size):
                if unattributed_agy_sessions:
                    stored = connection.execute(
                        "SELECT session_id, cwd FROM token_file_contexts WHERE file_path = ?",
                        (file_path,),
                    ).fetchone()
                    sid = str(stored[0] or gj_file.stem) if stored else gj_file.stem
                    stored_cwd = stored[1] if stored else None
                    resolved_cwd = (
                        project_hash_map.get(stored_cwd[5:])
                        if stored_cwd and stored_cwd.startswith("hash:") else stored_cwd
                    ) or _resolve_gemini_path_cwd(gj_file, project_hash_map)
                    if sid in unattributed_agy_sessions and resolved_cwd:
                        proj, tid, role = attribute_cwd(resolved_cwd)
                        cursor = connection.execute(
                            "UPDATE token_turns SET cwd = ?, project = ?, task_id = ?, role = ? "
                            "WHERE harness = 'agy' AND session_id = ? "
                            "AND (cwd IS NULL OR cwd = '' OR task_id IS NULL)",
                            (resolved_cwd, proj, tid, role, sid),
                        )
                        summary["turns_upserted"] += cursor.rowcount
                        connection.execute(
                            "UPDATE agy_stream_totals SET cwd = ? WHERE session_id = ?",
                            (resolved_cwd, sid),
                        )
                        connection.execute(
                            "UPDATE token_file_contexts SET cwd = ? WHERE file_path = ?",
                            (resolved_cwd, file_path),
                        )
                continue
            try:
                stream = gj_file.open("rb")
            except OSError as error:
                _note_unreadable(error, unreadable)
                continue
            with stream:
                fstat = os.fstat(stream.fileno())
                offset = 0
                if wm is not None and wm[0] == fstat.st_ino and wm[1] <= fstat.st_size:
                    offset = wm[1]
                summary["files_scanned"] += 1
                context = {"session_id": None, "cwd": None, "model": None}
                if offset > 0:
                    stored = connection.execute(
                        "SELECT session_id, cwd, model FROM token_file_contexts WHERE file_path = ?",
                        (file_path,),
                    ).fetchone()
                    if stored is not None:
                        context.update(zip(("session_id", "cwd", "model"), stored))
                        stored_cwd = context["cwd"]
                        if stored_cwd and stored_cwd.startswith("hash:"):
                            context["project_hash"] = stored_cwd[5:]
                            context["cwd"] = project_hash_map.get(stored_cwd[5:])
                if context["cwd"] is None:
                    context["cwd"] = _resolve_gemini_path_cwd(gj_file, project_hash_map)
                stream.seek(offset)
                while True:
                    line_off = stream.tell()
                    raw_ln = stream.readline()
                    if not raw_ln or not raw_ln.endswith(b"\n"):
                        break
                    offset = stream.tell()
                    if not raw_ln.strip():
                        continue
                    try:
                        row = json.loads(raw_ln)
                        if not isinstance(row, dict):
                            raise ValueError("JSONL row must be an object")
                        summary["turns_upserted"] += _ingest_agy_stream_jsonl(
                            connection, row, gj_file.stem, line_off, observed_at,
                            context=context, project_hash_map=project_hash_map,
                        )
                    except (ValueError, TypeError, AttributeError, OverflowError):
                        summary["parse_errors"] += 1
                        continue
                if any(context.values()):
                    stored_cwd = context["cwd"]
                    if stored_cwd is None and context.get("project_hash"):
                        stored_cwd = f"hash:{context['project_hash']}"
                    connection.execute(
                        "INSERT INTO token_file_contexts "
                        "(file_path, session_id, cwd, model) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(file_path) DO UPDATE SET "
                        "session_id = excluded.session_id, cwd = excluded.cwd, model = excluded.model",
                        (file_path, context["session_id"] or gj_file.stem, stored_cwd, context["model"] or ""),
                    )
                connection.execute(
                    "INSERT INTO token_watermarks (file_path, inode, byte_offset, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(file_path) DO UPDATE SET inode = excluded.inode, "
                    "byte_offset = excluded.byte_offset, updated_at = excluded.updated_at",
                    (file_path, fstat.st_ino, offset, observed_at),
                )


def _is_subset_scan(
    roots: Sequence[Any], max_age_days: float | None,
) -> bool:
    """True when a call looks at less than the default window or leaves a harness out.

    No explicit root at all means the default roots of every harness. Otherwise every harness needs
    a root: an empty list is a harness that this call does not look at.
    """
    if max_age_days is not None and max_age_days < DEFAULT_SYNC_WINDOW_DAYS:
        return True
    supplied = [root is not None and (isinstance(root, (str, Path)) or len(root) > 0) for root in roots]
    return not all(supplied) and any(root is not None for root in roots)


def _is_same_or_inside(path: Path, parent: Path) -> bool:
    """True when path is parent or below it, also when another spelling names the same folder."""
    fold = str.casefold if sys.platform == "darwin" else str
    for candidate in (path, *path.parents):
        if fold(str(candidate)) == fold(str(parent)):
            return True
        with contextlib.suppress(OSError):  # one of them does not exist
            if os.path.samefile(candidate, parent):
                return True
    return False


def _assert_scratch_parse(connection: sqlite3.Connection, roots: Sequence[Any]) -> None:
    """An unscoped parse is only for a private in-memory ledger and explicitly named log roots."""
    if connection_db_file(connection):
        raise ValueError("An unscoped scratch parse needs an in-memory database")
    if any(root is None for root in roots):
        raise ValueError("An unscoped scratch parse needs explicit Claude, Codex and Gemini log roots")
    home = Path.home()
    shared = {Path(os.path.realpath(home / part)) for part in (
        ".claude/projects", ".codex/sessions", ".gemini", ".gemini/tmp", ".gemini/antigravity-cli/conversations",
    )}
    claude_root, codex_roots, gemini_roots = roots
    for root in (claude_root, *codex_roots, *gemini_roots):
        resolved = Path(os.path.realpath(Path(root).expanduser()))
        # The scan is recursive, so a parent of a shared root reads it too.
        if any(_is_same_or_inside(resolved, path) or _is_same_or_inside(path, resolved) for path in shared):
            raise ValueError("An unscoped scratch parse cannot read the shared log roots of the home directory")


def _utc_iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _as_utc(now: datetime | str | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    parsed = datetime.fromisoformat(now.replace("Z", "+00:00")) if isinstance(now, str) else now
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _epoch(value: Any) -> float | None:
    """Seconds for an ISO timestamp (a missing zone is UTC); None when it is not one."""
    try:
        return _as_utc(value).timestamp() if isinstance(value, str) and value.strip() else None
    except (ValueError, OverflowError):
        return None


def _record_sync_meta(
    connection: sqlite3.Connection, scope: TelemetryScope, observed_at: str, *,
    subset: bool, had_watermarks: bool, summary: Mapping[str, int], unreadable: int = 0,
    failure: str | None = None, ledger_salt: str | None = None,
) -> None:
    """Record one sync attempt. Only a complete full scan with no error moves last_checked_at."""
    _ensure_token_sync_meta(connection)
    connection.execute(
        "INSERT INTO token_sync_meta (singleton_id, profile_name, initial_state) VALUES (1, ?, ?) "
        "ON CONFLICT(singleton_id) DO NOTHING",
        (scope.name, "legacy_unverified" if had_watermarks else "never_synced"),
    )
    problems = [failure] if failure else []
    if summary.get("parse_errors"):
        problems.append(f"{summary['parse_errors']} unparsable log entries")
    if unreadable:
        problems.append(f"{unreadable} unreadable log locations")
    updates: dict[str, Any] = {"profile_name": scope.name, "last_attempt_at": observed_at}
    if problems:
        updates.update(last_status="failed" if failure else "partial", last_error="; ".join(problems))
    elif not subset:
        updates.update(last_status="ok", last_error=None, last_checked_at=observed_at)
    if subset:
        updates["last_subset_sync_at"] = observed_at
    elif not failure:
        updates.update({name: summary.get(name, 0) for name in (
            "files_scanned", "turns_upserted", "turns_skipped_foreign", "turns_skipped_unmapped", "parse_errors",
        )})
    if summary.get("turns_upserted") and not failure:
        updates["last_data_at"] = observed_at
    if ledger_salt:
        updates["ledger_salt"] = ledger_salt
    connection.execute(
        "UPDATE token_sync_meta SET " + ", ".join(f"{name} = ?" for name in updates) + " WHERE singleton_id = 1",
        tuple(updates.values()),
    )


def sync_token_logs(
    connection: sqlite3.Connection, *,
    claude_projects_dir: Path | None = None,
    codex_sessions_dirs: Sequence[Path] | None = None,
    gemini_dirs: Sequence[Path] | None = None,
    max_age_days: float | None = DEFAULT_SYNC_WINDOW_DAYS,
    is_subset_sync: bool = False,
    profile: WorkspaceProfile | str | None = None,
    now: datetime | str | None = None,
    _allow_unscoped_scratch: bool = False,
) -> dict[str, int]:
    """Commit complete JSONL lines and byte watermarks together.

    files_scanned counts files with unread bytes or a reset watermark.
    turns_upserted counts accepted usage rows, including streaming updates.
    For a profile ledger only usage in the profile's own directories is stored, and the summary
    also counts turns_skipped_foreign and turns_skipped_unmapped.
    A subset scan never certifies the ledger as fresh; see _is_subset_scan and token_sync_meta.
    """
    explicit_roots = (claude_projects_dir, codex_sessions_dirs, gemini_dirs)
    if _allow_unscoped_scratch:
        _assert_scratch_parse(connection, explicit_roots)
        scope = TelemetryScope()
    else:
        scope = resolve_telemetry_scope(connection, profile=profile)
    subset = is_subset_sync or _is_subset_scan(explicit_roots, max_age_days)
    started = _as_utc(now)
    observed_at = _utc_iso(started)
    cutoff = None if max_age_days is None else started.timestamp() - max_age_days * 86400
    summary = {"files_scanned": 0, "turns_upserted": 0, "parse_errors": 0}
    if scope.is_scoped:
        summary.update(turns_skipped_foreign=0, turns_skipped_unmapped=0)
    unreadable: list[str] = []
    had_watermarks = connection.execute("SELECT 1 FROM token_watermarks LIMIT 1").fetchone() is not None
    # A direct caller can omit the active profile; its log roots and policy still come from the owner.
    with activate_workspace_profile(scope.profile) if scope.is_scoped else contextlib.nullcontext():
        claude_root = (
            default_claude_projects_dir() if claude_projects_dir is None
            else Path(claude_projects_dir).expanduser()
        )
        codex_roots = (
            default_codex_sessions_dirs() if codex_sessions_dirs is None
            else [Path(directory).expanduser() for directory in codex_sessions_dirs]
        )
        gemini_roots = (
            default_gemini_dirs() if gemini_dirs is None
            else [Path(directory).expanduser() for directory in gemini_dirs]
        )
        ledger_salt: str | None = None
        try:
            with connection:
                ensure_telemetry_v2_schema(connection)
                _ensure_agy_stream_totals(connection)
                _ensure_codex_session_totals(connection)
                _ensure_token_file_contexts(connection)
                if scope.is_scoped:
                    scan = _ProfileScan(connection, scope, observed_at, cutoff, summary, unreadable)
                    scan.run(claude_root, codex_roots, gemini_roots)
                    ledger_salt = scan.used_salt
                else:
                    _scan_unscoped(
                        connection, claude_root, codex_roots, gemini_roots, observed_at, cutoff,
                        summary, unreadable,
                    )
                _supersede_recut_turns(connection, scope)
                _record_sync_meta(
                    connection, scope, observed_at, subset=subset, had_watermarks=had_watermarks,
                    summary=summary, unreadable=len(unreadable), ledger_salt=ledger_salt,
                )
        except Exception as error:
            # The scan was rolled back. Leave a note, but never hide the original error.
            with contextlib.suppress(Exception), connection:
                _record_sync_meta(
                    connection, scope, observed_at, subset=subset, had_watermarks=had_watermarks,
                    summary={}, failure=type(error).__name__,
                )
            raise
    return summary


def get_telemetry_freshness(
    connection: sqlite3.Connection, *, now: datetime | str | None = None,
    stale_after_sec: float = FRESHNESS_STALE_AFTER_SEC,
) -> dict[str, Any]:
    """When the logs were last completely checked, as one of six states in "status".

    fresh, partial, failed, stale, legacy_unverified (only old watermarks exist, which prove
    nothing) and never_synced.
    """
    result: dict[str, Any] = {
        "status": "never_synced", "last_checked_at": None, "last_data_at": None, "last_attempt_at": None,
        "last_status": None, "last_error": None, "age_sec": None, "stale_after_sec": stale_after_sec,
        "last_watermark_at": None,
    }
    if not _has_table(connection, "token_sync_meta"):
        rows = []
    else:
        rows = _query_dicts(connection, "SELECT * FROM token_sync_meta WHERE singleton_id = 1", ())
    if not rows:
        if _has_table(connection, "token_watermarks"):
            result["last_watermark_at"] = connection.execute(
                "SELECT MAX(updated_at) FROM token_watermarks").fetchone()[0]
        if result["last_watermark_at"] is not None:
            result["status"] = "legacy_unverified"
        return result
    meta = rows[0]
    result.update({name: meta[name] for name in (
        "last_checked_at", "last_data_at", "last_attempt_at", "last_status", "last_error",
    )})
    checked = _epoch(meta["last_checked_at"])
    if checked is not None:
        result["age_sec"] = round(_as_utc(now).timestamp() - checked, 3)
    if meta["last_status"] in ("partial", "failed"):
        result["status"] = meta["last_status"]
    elif meta["last_checked_at"] is None:
        result["status"] = meta["initial_state"]  # only subset scans so far
    elif checked is not None and -_CLOCK_SKEW_TOLERANCE_SEC <= result["age_sec"] <= stale_after_sec:
        result["status"] = "fresh"
    else:
        result["status"] = "stale"
    return result


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,),
    ).fetchone() is not None


class TelemetryReadFilter:
    """The one ownership predicate for every reader of token_turns and tool_telemetry.

    A profile ledger can still hold rows of other profiles from before isolation. where() keeps only
    the rows the profile owns; a legacy single-profile ledger is not filtered.
    """

    def __init__(
        self, connection: sqlite3.Connection, *, profile: WorkspaceProfile | str | None = None,
    ) -> None:
        self.connection = connection
        self.scope = resolve_telemetry_scope(connection, profile=profile)
        self._owned_cwds: str | None = None
        if self.scope.is_scoped:
            cwds = (connection.execute("SELECT DISTINCT cwd FROM token_turns").fetchall()
                    if "cwd" in _columns(connection, "token_turns") else [])
            self._owned_cwds = json.dumps([row[0] for row in cwds if self.scope.owns(row[0])])

    def where(
        self, clauses: Sequence[str] = (), parameters: Sequence[Any] = (), *, tools: bool = False,
    ) -> tuple[str, list[Any]]:
        """A WHERE clause (or "") with its parameters. tools=True filters tool_telemetry."""
        clauses, parameters = list(clauses), list(parameters)
        if self._owned_cwds is not None:
            owned = "cwd IN (SELECT value FROM json_each(?))"
            # Tool rows have no cwd; they belong to the session and project of an owned turn.
            clauses.append(
                "(harness, session_id, COALESCE(project, '')) IN (SELECT harness, session_id, "
                f"COALESCE(project, '') FROM token_turns WHERE {owned})" if tools else owned
            )
            parameters.append(self._owned_cwds)
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), parameters

    def excluded(self, clauses: Sequence[str] = (), parameters: Sequence[Any] = (), *, tools: bool = False) -> int:
        """How many rows that match the clauses belong to another or no profile."""
        if self._owned_cwds is None:
            return 0
        table = "tool_telemetry" if tools else "token_turns"
        plain = " WHERE " + " AND ".join(clauses) if clauses else ""
        where, owned_parameters = self.where(clauses, parameters, tools=tools)
        total = self.connection.execute(f"SELECT COUNT(*) FROM {table}{plain}", tuple(parameters)).fetchone()[0]
        return total - self.connection.execute(f"SELECT COUNT(*) FROM {table}{where}", owned_parameters).fetchone()[0]


# ---------------------------------------------------------------- task attribution


@dataclass(frozen=True)
class _TaskActivity:
    last_activity: float | None  # None when no time is known, or a recorded time cannot be read
    attempt_cutoff: float        # turns before it belong to an earlier attempt
    started: bool


def _task_activity(
    connection: sqlite3.Connection, project: str | None = None, task_id: str | None = None,
) -> dict[tuple[str, str], _TaskActivity]:
    clauses = [f"{name} = ?" for name, value in (("project", project), ("task_id", task_id)) if value is not None]
    parameters = [value for value in (project, task_id) if value is not None]
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    tasks: dict[tuple[str, str], dict[str, Any]] = {}
    times: dict[tuple[str, str], list[Any]] = {}
    cuts: dict[tuple[str, str], list[float]] = {}
    if {"project", "task_id"} <= _columns(connection, "tasks"):
        for row in _query_dicts(connection, f"SELECT * FROM tasks{where}", parameters):
            key = (str(row["project"]), str(row["task_id"]))
            tasks[key] = row
            times[key] = [row[name] for name in ("updated_at", "completed_at", "started_at") if row.get(name)]
    if {"project", "task_id", "from_state", "created_at"} <= _columns(connection, "task_events"):
        for row in _query_dicts(
            connection, f"SELECT project, task_id, from_state, created_at FROM task_events{where}", parameters,
        ):
            key = (str(row["project"]), str(row["task_id"]))
            times.setdefault(key, []).append(row["created_at"])
            if row["from_state"] is None:
                cuts.setdefault(key, []).append(_epoch(row["created_at"]) or float("-inf"))
    result = {}
    for key, recorded in times.items():
        epochs = [_epoch(value) for value in recorded]
        readable = bool(epochs) and None not in epochs
        task = tasks.get(key, {})
        creations = cuts.get(key, [])
        cutoff = max(creations) if len(creations) >= 2 else float("-inf")
        if cutoff == float("-inf") and (len(creations) >= 2 or int(task.get("attempt_id") or 1) >= 2):
            fallback = _epoch(task.get("started_at")) or _epoch(task.get("created_at"))
            cutoff = fallback if fallback is not None else cutoff
        result[key] = _TaskActivity(
            max(epoch for epoch in epochs if epoch is not None) if readable else None,
            cutoff, bool(task.get("started_at")),
        )
    return result


def current_attempt_cutoff(connection: sqlite3.Connection, project: str, task_id: str) -> float:
    """Epoch seconds of the task's current attempt; -inf when it was cut only once."""
    activity = _task_activity(connection, project, task_id).get((project, task_id))
    return activity.attempt_cutoff if activity is not None else float("-inf")


def _attribution_state(turns: int, activity: float | None, freshness: Mapping[str, Any]) -> str:
    if activity is None:
        return "unknown"
    checked = _epoch(freshness.get("last_checked_at"))
    # Strictly after: a check in the same instant may have read the logs before the task wrote them.
    covered = freshness["status"] == "fresh" and checked is not None and checked > activity
    if turns:
        return "matched_fresh" if covered else "matched_stale"
    if covered:
        return "missing"
    return "partial" if freshness["status"] in ("partial", "failed") else "stale"


def _current_attempt_turns(
    connection: sqlite3.Connection, reader: TelemetryReadFilter,
    activities: Mapping[tuple[str, str], _TaskActivity],
    project: str | None = None, task_id: str | None = None,
) -> Counter[tuple[str, str]]:
    clauses = ["project IS NOT NULL", "task_id IS NOT NULL"]
    parameters: list[Any] = []
    for name, value in (("project", project), ("task_id", task_id)):
        if value is not None:
            clauses.append(f"{name} = ?")
            parameters.append(value)
    if "superseded" in _columns(connection, "token_turns"):
        clauses.append("COALESCE(superseded, 0) = 0")
    where, parameters = reader.where(clauses, parameters)
    counts: Counter[tuple[str, str]] = Counter()
    for proj, tid, ts in connection.execute(f"SELECT project, task_id, ts FROM token_turns{where}", parameters):
        key = (str(proj), str(tid))
        cutoff = activities[key].attempt_cutoff if key in activities else float("-inf")
        moment = _epoch(ts)
        if cutoff == float("-inf") or (moment is not None and moment >= cutoff):
            counts[key] += 1
    return counts


def get_task_attribution_status(
    connection: sqlite3.Connection, project: str, task_id: str, *,
    freshness: Mapping[str, Any] | None = None, now: datetime | str | None = None,
    profile: WorkspaceProfile | str | None = None,
) -> str:
    """Say how far the recorded usage of a task's current attempt can be trusted.

    matched_fresh, matched_stale (a lower bound), missing, stale, partial or unknown.
    """
    reader = TelemetryReadFilter(connection, profile=profile)
    if freshness is None:
        freshness = get_telemetry_freshness(connection, now=now)
    activities = _task_activity(connection, project, task_id)
    activity = activities.get((project, task_id))
    try:
        turns = _current_attempt_turns(connection, reader, activities, project, task_id)[(project, task_id)]
    except sqlite3.Error:
        return "unknown"
    return _attribution_state(turns, activity.last_activity if activity is not None else None, freshness)


def summarize_task_attribution(
    connection: sqlite3.Connection, *, since: str | None = None, project: str | None = None,
    freshness: Mapping[str, Any] | None = None, now: datetime | str | None = None,
    profile: WorkspaceProfile | str | None = None,
) -> dict[str, int]:
    """Count started tasks by attribution state; since keeps tasks active at or after that time."""
    reader = TelemetryReadFilter(connection, profile=profile)
    if freshness is None:
        freshness = get_telemetry_freshness(connection, now=now)
    activities = _task_activity(connection, project)
    floor = _epoch(since)
    try:
        turns: Counter[tuple[str, str]] | None = _current_attempt_turns(connection, reader, activities, project)
    except sqlite3.Error:
        turns = None
    states: Counter[str] = Counter()
    for key, activity in activities.items():
        recent = floor is None or activity.last_activity is None or activity.last_activity >= floor
        if activity.started and recent:
            states["unknown" if turns is None else _attribution_state(
                turns[key], activity.last_activity, freshness)] += 1
    return dict(sorted(states.items()))


def describe_telemetry(
    freshness: Mapping[str, Any], excluded_rows: int = 0, attribution: Mapping[str, int] | None = None,
) -> str:
    """One plain line on how far a printed usage figure can be trusted."""
    status = freshness["status"]
    checked = freshness.get("last_checked_at")
    line = f"telemetry {status}" + (f" (last full check {checked})" if checked else "")
    if status != "fresh":
        line += ": totals are an unverified lower bound"
    if freshness.get("last_error"):
        line += f" · {freshness['last_error']}"
    if excluded_rows:
        line += f" · {excluded_rows} rows outside this profile excluded"
    if attribution:
        line += " · tasks: " + ", ".join(f"{count} {state}" for state, count in sorted(attribution.items()))
    return line


def _cache_hit_ratio(values: dict[str, Any]) -> float:
    denominator = (
        values["input_tokens"] + values["cache_create_tokens"] + values["cache_read_tokens"]
    )
    return round(values["cache_read_tokens"] / denominator, 4) if denominator else 0.0


def _sum_expression() -> str:
    return ", ".join(f"COALESCE(SUM({column}), 0) AS {column}" for column in _TOKEN_COLUMNS)


def _query_dicts(
    connection: sqlite3.Connection, query: str, parameters: Sequence[Any],
) -> list[dict[str, Any]]:
    cursor = connection.execute(query, parameters)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def has_telemetry(summary: TokenSummary) -> bool:
    """True when a summary is worth publishing. Excluded rows count: they explain a zero total."""
    return (summary.today_total_tokens > 0 or summary.shunt_tokens_saved > 0
            or summary.excluded_foreign_rows > 0)


def get_today_telemetry(
    connection: sqlite3.Connection, *, today_prefix: str | None = None,
    now: datetime | str | None = None, profile: WorkspaceProfile | str | None = None,
) -> TokenSummary:
    """Summarize the ledger owner's token usage and shunt savings for a UTC date."""
    if today_prefix is None:
        today_prefix = _as_utc(now).strftime("%Y-%m-%d")
    parameters = (f"{today_prefix}%",)
    reader = TelemetryReadFilter(connection, profile=profile)
    where, turn_parameters = reader.where(["ts LIKE ?"], parameters)
    totals = _query_dicts(
        connection, f"SELECT {_sum_expression()} FROM token_turns{where}", turn_parameters,
    )[0]
    freshness = get_telemetry_freshness(connection, now=now)
    saved = connection.execute(
        "SELECT COALESCE(SUM(tokens_saved), 0) FROM shunt_events WHERE ts LIKE ?",
        parameters,
    ).fetchone()[0]
    return TokenSummary(
        today_total_tokens=totals["total_tokens"],
        today_input_tokens=totals["input_tokens"],
        today_cache_read_tokens=totals["cache_read_tokens"],
        today_output_tokens=totals["output_tokens"],
        cache_hit_ratio=_cache_hit_ratio(totals),
        shunt_tokens_saved=saved,
        freshness_status=freshness["status"],
        last_synced_at=freshness["last_checked_at"],
        excluded_foreign_rows=reader.excluded(["ts LIKE ?"], parameters),
    )


def get_token_report(
    connection: sqlite3.Connection, *,
    since: str | None = None, project: str | None = None,
    now: datetime | str | None = None, profile: WorkspaceProfile | str | None = None,
) -> dict[str, Any]:
    """Return totals and ranked lists of grouped usage with the same filters.

    Rows of other profiles are only counted (excluded_foreign_rows). Read the totals together with
    "freshness": without a fresh check they are a lower bound, not proven spend.
    """
    reader = TelemetryReadFilter(connection, profile=profile)
    clauses = []
    parameters = []
    if since is not None:
        clauses.append("ts >= ?")
        parameters.append(since)
    if project is not None:
        clauses.append("project = ?")
        parameters.append(project)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    turn_where, turn_parameters = reader.where(clauses, parameters)
    totals = _query_dicts(
        connection, f"SELECT {_sum_expression()} FROM token_turns{turn_where}", turn_parameters,
    )[0]
    totals["cache_hit_ratio"] = _cache_hit_ratio(totals)
    totals["shunt_tokens_saved"] = connection.execute(
        f"SELECT COALESCE(SUM(tokens_saved), 0) FROM shunt_events{where}", parameters,
    ).fetchone()[0]
    freshness = get_telemetry_freshness(connection, now=now)
    report: dict[str, Any] = {
        "totals": totals,
        "freshness": freshness,
        "excluded_foreign_rows": reader.excluded(clauses, parameters),
        "task_attribution": summarize_task_attribution(
            connection, since=since, project=project, freshness=freshness, profile=profile,
        ),
    }
    for key, dimensions, limit in (
        ("by_harness", "harness", None),
        ("by_role", "role", None),
        ("by_model", "model", None),
        ("by_project", "project", 15),
        ("top_tasks", "project, task_id", 10),
    ):
        group_where, group_parameters = reader.where(
            [*clauses, "task_id IS NOT NULL"] if key == "top_tasks" else clauses, parameters,
        )
        query = (
            f"SELECT {dimensions}, {_sum_expression()} FROM token_turns{group_where} "
            f"GROUP BY {dimensions} ORDER BY total_tokens DESC, {dimensions}"
        )
        if limit is not None:
            query += f" LIMIT {limit}"
        groups = _query_dicts(connection, query, group_parameters)
        for group in groups:
            group["cache_hit_ratio"] = _cache_hit_ratio(group)
        report[key] = groups
    return report
