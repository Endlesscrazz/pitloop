"""Build and export task traces using only the Python standard library."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .schema import TraceSpan
from .tokens import get_task_attribution_status, get_telemetry_freshness
from .workspace_profiles import resolve_telemetry_scope

_NANOSECONDS = 1_000_000_000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_TABLES = (
    "tasks", "task_events", "dispatches", "verifications", "critic_reviews",
    "shunt_events", "token_turns", "launches", "reviews", "cuts",
)
_RECORD_IDS = {
    "task_events": "event_id", "verifications": "verification_id",
    "critic_reviews": "review_id", "shunt_events": "shunt_id",
}


def make_trace_id(project: str, task_id: str) -> str:
    """Return a stable, nonzero W3C trace ID."""
    identifier = hashlib.sha256(f"ocx:trace:{project}/{task_id}".encode()).hexdigest()[:32]
    return identifier if int(identifier, 16) else "0" * 31 + "1"


def make_span_id(seed: str) -> str:
    """Return a stable, nonzero W3C span ID."""
    identifier = hashlib.sha256(f"ocx:span:{seed}".encode()).hexdigest()[:16]
    return identifier if int(identifier, 16) else "0" * 15 + "1"


def iso_to_unix_nano(ts: str | None, *, fallback_nano: int = 0) -> int:
    """Parse ISO time without float rounding. Treat a missing zone as UTC."""
    fallback = max(0, fallback_nano)
    if not ts:
        return fallback
    try:
        timestamp = ts.strip()
        fraction = re.search(r"[.,]([0-9]+)(?=Z$|[+-][0-9]{2}:?[0-9]{2}$|$)", timestamp)
        fractional_nano = 0
        if fraction:
            fractional_nano = int((fraction.group(1) + "000000000")[:9])
            timestamp = timestamp[:fraction.start()] + timestamp[fraction.end():]
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        elapsed = parsed.astimezone(timezone.utc) - _EPOCH
        return max(0, (elapsed.days * 86400 + elapsed.seconds) * _NANOSECONDS + fractional_nano)
    except (ValueError, OverflowError, AttributeError):
        return fallback


def _read_rows(connection: sqlite3.Connection, table: str, project: str,
               task_id: str) -> list[dict[str, Any]]:
    # Table names come only from _TABLES. Task selectors are always bound values.
    cursor = connection.cursor()
    try:
        cursor.row_factory = sqlite3.Row
        columns = {column[1] for column in cursor.execute(f'PRAGMA table_info("{table}")')}
        if not {"project", "task_id"}.issubset(columns):
            return []
        return [dict(row) for row in cursor.execute(
            f'SELECT * FROM "{table}" WHERE project = ? AND task_id = ?', (project, task_id),
        )]
    finally:
        cursor.close()


def _row_time(row: Mapping[str, Any], fallback: int = 0) -> int:
    return iso_to_unix_nano(row.get("created_at") or row.get("ts"), fallback_nano=fallback)


def _duration_nano(value: Any, scale: int) -> int:
    try:
        duration = float(value or 0) * scale
        return max(0, int(duration)) if math.isfinite(duration) else 0
    except (ValueError, TypeError, OverflowError):
        return 0


def _sort_rows(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: (
        _row_time(row), row.get("event_id", 0), json.dumps(row, sort_keys=True),
    ))


def build_task_spans(connection: sqlite3.Connection, project: str,
                     task_id: str, *, now: datetime | str | None = None) -> list[TraceSpan]:
    """Read managed or legacy history without changing the database.

    Only the ledger owner's active token rows count; the root span says how far to trust them.
    """
    scope = resolve_telemetry_scope(connection)
    records = {table: _read_rows(connection, table, project, task_id) for table in _TABLES}
    records["token_turns"] = [
        row for row in records["token_turns"] if not row.get("superseded") and scope.owns(row.get("cwd"))
    ]
    if not any(records.values()):
        return []

    tasks = records["tasks"]
    task = tasks[0] if tasks else {}
    events = _sort_rows(records["task_events"])
    dispatches = _sort_rows(records["dispatches"])
    launches = _sort_rows(records["launches"])
    latest_dispatch = dispatches[-1] if dispatches else {}
    latest_launch = launches[-1] if launches else {}
    state = task.get("state")
    if not state and events:
        state = events[-1].get("to_state")
    if not state:
        if latest_dispatch.get("event") == "exit":
            exit_code = latest_dispatch.get("exit_code")
            state = "failed" if exit_code not in (None, 0) else "ready_to_merge"
        else:
            state = "running" if dispatches or launches else "unknown"

    known_times = []
    for rows in records.values():
        for row in rows:
            for field in ("created_at", "updated_at", "started_at", "completed_at", "ts"):
                timestamp = iso_to_unix_nano(row.get(field), fallback_nano=-1)
                if row.get(field):
                    # A second parse distinguishes a real epoch from an invalid timestamp.
                    marker = iso_to_unix_nano(row.get(field), fallback_nano=1)
                    if timestamp or marker == 0:
                        known_times.append(timestamp)
    earliest = min(known_times, default=0)
    latest = max(known_times, default=earliest)
    start = iso_to_unix_nano(task.get("created_at"), fallback_nano=earliest)
    end = iso_to_unix_nano(task.get("completed_at") or task.get("updated_at"), fallback_nano=latest)
    trace_id = make_trace_id(project, task_id)
    root_id = make_span_id(f"{project}/{task_id}:task")
    attributes = {
        "ocx.project": project, "ocx.task_id": task_id,
        "ocx.executor": task.get("executor") or latest_launch.get("executor")
                        or latest_dispatch.get("executor") or "",
        "ocx.tier": task.get("tier", latest_dispatch.get("tier")) or 0,
        "ocx.state": state,
    }
    for attribute, column in (
        ("ocx.tokens.total", "total_tokens"), ("ocx.tokens.cache_read", "cache_read_tokens"),
        ("ocx.tokens.output", "output_tokens"),
    ):
        attributes[attribute] = sum(int(row.get(column) or 0) for row in records["token_turns"])
    freshness = get_telemetry_freshness(connection, now=now)
    attributes["pitloop.telemetry.freshness"] = freshness["status"]
    attributes["pitloop.telemetry.attribution"] = get_task_attribution_status(
        connection, project, task_id, freshness=freshness)
    root = TraceSpan(trace_id, root_id, None, "ocx.task", "INTERNAL", start,
                     max(start, end), "ERROR" if state == "failed" else "OK", attributes)
    children = []
    for table in ("task_events", "verifications", "critic_reviews", "shunt_events"):
        for ordinal, row in enumerate(_sort_rows(records[table])):
            ended = _row_time(row, start)
            duration = 0
            status = "OK"
            if table == "task_events":
                name = f"ocx.event.{row.get('to_state', 'unknown')}"
                fields = ("from_state", "to_state", "source", "reason")
                status = "ERROR" if row.get("to_state") == "failed" else "OK"
            elif table == "verifications":
                name = "ocx.verify"
                fields = ("base_sha", "head_sha", "passed", "secret_count",
                          "scope_violation_count", "duration_sec")
                status = "OK" if row.get("passed") else "ERROR"
                duration = _duration_nano(row.get("duration_sec"), _NANOSECONDS)
            elif table == "critic_reviews":
                name = f"ocx.review.r{row.get('round_num', 0)}"
                fields = ("round_num", "reviewer", "model", "verdict", "blocker_count",
                          "note_count", "duration_sec")
                status = "OK" if row.get("verdict") == "approve" else "ERROR"
                duration = _duration_nano(row.get("duration_sec"), _NANOSECONDS)
            else:
                name = f"ocx.shunt.{row.get('action', 'unknown')}"
                fields = ("tool_name", "line_count", "tokens_saved", "duration_ms")
                duration = _duration_nano(row.get("duration_ms"), 1_000_000)
            child_attributes = {field: row[field] for field in fields if row.get(field) is not None}
            if table == "verifications":
                child_attributes["passed"] = bool(row.get("passed"))
            record_id = row.get(_RECORD_IDS[table])
            identity = record_id if record_id is not None else f"{json.dumps(row, sort_keys=True)}:{ordinal}"
            if table == "critic_reviews":
                span_start = ended
                span_end = ended + duration
            else:
                span_start = max(0, ended - duration)
                span_end = ended
            children.append(TraceSpan(
                trace_id, make_span_id(f"{project}/{task_id}:{table}:{identity}"), root_id,
                name, "INTERNAL", span_start, span_end, status, child_attributes,
            ))
    children.sort(key=lambda span: (span.start_time_unix_nano, span.end_time_unix_nano, span.span_id))
    root = replace(root,
                   start_time_unix_nano=min([root.start_time_unix_nano] + [child.start_time_unix_nano for child in children]),
                   end_time_unix_nano=max([root.end_time_unix_nano] + [child.end_time_unix_nano for child in children]))
    return [root, *children]


def _typed_value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)}


def _attributes(values: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [{"key": key, "value": _typed_value(value)} for key, value in values.items()
            if value is not None]


def build_otlp_payload(spans: Sequence[TraceSpan], *, service_name: str = "ocx",
                       service_version: str = "0.2.0") -> dict[str, Any]:
    """Encode OTLP JSON v1, including decimal strings for 64-bit integers."""
    kinds = {"UNSPECIFIED": 0, "INTERNAL": 1, "SERVER": 2, "CLIENT": 3, "PRODUCER": 4, "CONSUMER": 5}
    statuses = {"UNSET": 0, "OK": 1, "ERROR": 2}
    encoded_spans = []
    for span in spans:
        encoded = {
            "traceId": span.trace_id, "spanId": span.span_id, "name": span.name,
            "kind": kinds.get(span.kind, 0),
            "startTimeUnixNano": str(span.start_time_unix_nano),
            "endTimeUnixNano": str(span.end_time_unix_nano),
            "attributes": _attributes(span.attributes),
            "status": {"code": statuses.get(span.status_code, 0)},
        }
        if span.parent_span_id is not None:
            encoded["parentSpanId"] = span.parent_span_id
        encoded_spans.append(encoded)
    return {"resourceSpans": [{
        "resource": {"attributes": _attributes({
            "service.name": service_name, "service.version": service_version,
        })},
        "scopeSpans": [{"scope": {"name": service_name, "version": service_version},
                        "spans": encoded_spans}],
    }]}


def export_otlp_jsonl(payload: dict[str, Any], out_path: Path) -> Path:
    """Append one complete, compact JSON line."""
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("a", encoding="utf-8") as output:
        output.write(line)
    return out_path


def export_otlp_http(payload: dict[str, Any], endpoint_url: str, *,
                     headers: Mapping[str, str] | None = None, timeout_sec: float = 5.0,
                     opener=None) -> tuple[bool, str]:
    """POST OTLP JSON. Inject an opener to avoid real network calls in tests."""
    if not endpoint_url.startswith(("http://", "https://")):
        return False, "OTLP endpoint must use http:// or https://"
    try:
        if not urllib.parse.urlsplit(endpoint_url).hostname:
            return False, "OTLP export failed: endpoint has no host"
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        request = urllib.request.Request(
            endpoint_url, data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json", **(headers or {})},
            method="POST",
        )
        response = (opener or urllib.request.urlopen)(request, timeout=timeout_sec)
        try:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if 200 <= status < 300:
                return True, f"Exported OTLP trace (HTTP {status})"
            return False, f"OTLP export failed (HTTP {status})"
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
    except urllib.error.HTTPError as error:
        error.close()
        return False, f"OTLP export failed (HTTP {error.code}): {error.reason}"
    except (urllib.error.URLError, OSError, ValueError) as error:
        return False, f"OTLP export failed: {error}"


def _format_duration(duration_nano: int) -> str:
    if duration_nano < _NANOSECONDS:
        return f"{duration_nano / 1_000_000:.0f}ms"
    return f"{duration_nano / _NANOSECONDS:.1f}s"


def render_ascii_waterfall(spans: Sequence[TraceSpan], *, width: int = 76) -> str:
    """Render aligned span rows on a shared timeline. Width controls row columns."""
    if not spans:
        return "No spans."
    root = next((span for span in spans if span.parent_span_id is None), spans[0])
    beginning = min(span.start_time_unix_nano for span in spans)
    ending = max(max(span.start_time_unix_nano, span.end_time_unix_nano) for span in spans)
    total = ending - beginning
    project = root.attributes.get("ocx.project", "?")
    task_id = root.attributes.get("ocx.task_id", "?")
    lines = [f"Trace {root.trace_id[:16]}... · {project}/{task_id} · total {_format_duration(total)} · {len(spans)} spans"]
    labels = [span.name if span.parent_span_id is None else f"├─ {span.name}" for span in spans]
    durations = [_format_duration(max(0, span.end_time_unix_nano - span.start_time_unix_nano)) for span in spans]
    duration_width = max(map(len, durations))
    name_width = max(1, min(max(map(len, labels)), width - duration_width - 18))
    bar_width = max(1, width - name_width - duration_width - 10)
    for span, label, duration in zip(spans, labels, durations):
        if len(label) > name_width:
            label = label[:max(0, name_width - 1)] + "…"
        status = {"OK": "[OK ]", "ERROR": "[ERR]"}.get(span.status_code, "[---]")
        offset = span.start_time_unix_nano - beginning
        extent = max(offset, span.end_time_unix_nano - beginning)
        left = min(bar_width - 1, offset * bar_width // total) if total else 0
        right = min(bar_width, (extent * bar_width + total - 1) // total) if total else 1
        right = max(left + 1, right)
        bar = "·" * left + "█" * (right - left) + "·" * (bar_width - right)
        lines.append(f"{label:<{name_width}} {status} {duration:>{duration_width}} [{bar}]")
    return "\n".join(lines)
