"""Incremental SQLite log ingestion and task telemetry."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
from types import TracebackType
from typing import Any

from pitloop.parsers import (
    parse_cut_line,
    parse_dispatch_line,
    parse_kv_tokens,
    parse_launch_line,
    parse_review_line,
)
from pitloop.schema import (
    LEDGER_TABLES_DDL, apply_ledger_pragmas, assert_database_not_retired, ddl_transaction,
    execute_ddl_script, schema_is_current,
)

_LOGS = (
    ("ocx.log", "launches", parse_launch_line),
    ("ocx-dispatch.log", "dispatches", parse_dispatch_line),
    ("ocx-review.log", "reviews", parse_review_line),
    ("ocx-base.log", "cuts", parse_cut_line),
)

# The frozen public tables stay unchanged. This private ledger provides dated,
# idempotent error counts; a watermark's cumulative count cannot answer "since".
_ERROR_DDL = """
CREATE TABLE IF NOT EXISTS ingest_errors (
    line_hash TEXT PRIMARY KEY,
    log_name TEXT NOT NULL,
    ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ingest_errors_ts ON ingest_errors(ts);
"""

_EVENT_FIELDS = (
    "ts", "project", "task_id", "executor", "model", "worktree", "tier",
    "risk", "run_id", "event", "exit_code", "epoch_sec", "reviewer", "dryrun",
)
_TABLE_FIELDS = {
    "launches": {"ts", "project", "task_id", "executor", "model", "dryrun"},
    "dispatches": {
        "ts", "project", "task_id", "lane", "worktree", "tier", "risk",
        "run_id", "event", "exit_code", "epoch_sec",
    },
    "reviews": {
        "ts", "project", "task_id", "model", "worktree", "event",
        "exit_code", "reviewer",
    },
    "cuts": {"ts", "project", "task_id", "worktree", "run_id"},
}


def _event_order(event: dict[str, Any]) -> tuple[float, int, int]:
    timestamp = datetime.fromisoformat(event["ts"])
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    epoch = event["epoch_sec"]
    return (
        epoch if epoch is not None else timestamp.timestamp(),
        int(event["event"] == "exit"),
        event["sequence"],
    )


def _error_timestamp(line: str, fallback: str) -> str:
    parts = line.split(maxsplit=1)
    candidate = parse_kv_tokens(line).get("t", parts[0] if parts else "")
    try:
        timestamp = datetime.fromisoformat(candidate)
        return timestamp.isoformat().replace("+00:00", "Z")
    except ValueError:
        # A line with no usable event time is dated when it was observed.
        return fallback


def _counts(values: list[str], limit: int | None = None) -> dict[str, int]:
    ordered = sorted(Counter(values).items(), key=lambda item: (-item[1], item[0]))
    return dict(ordered if limit is None else ordered[:limit])


class OcxStore:
    def __init__(self, db_path: Path):
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(db_path)
        self.connection.row_factory = sqlite3.Row
        try:
            if schema_is_current(self.connection, LEDGER_TABLES_DDL + _ERROR_DDL):
                assert_database_not_retired(self.connection)
            else:
                with ddl_transaction(self.connection):
                    execute_ddl_script(self.connection, LEDGER_TABLES_DDL)
                    execute_ddl_script(self.connection, _ERROR_DDL)
            apply_ledger_pragmas(self.connection)
        except BaseException:
            self.connection.close()
            raise

    def __enter__(self) -> OcxStore:
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()

    def sync_logs(self, logs_dir: Path) -> dict[str, int]:
        """Commit complete lines and their byte watermarks in one transaction."""
        summary = {table: 0 for log_name, table, parser in _LOGS}
        summary["parse_errors"] = 0
        observed_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.connection:
            for log_name, table, parser in _LOGS:
                try:
                    stream = (Path(logs_dir) / log_name).open("rb")
                except FileNotFoundError:
                    continue
                with stream:
                    file_stat = os.fstat(stream.fileno())
                    watermark = self.connection.execute(
                        "SELECT * FROM watermarks WHERE log_name = ?", (log_name,)
                    ).fetchone()
                    offset = 0
                    previous_errors = 0
                    if watermark is not None:
                        previous_errors = watermark["parse_errors"]
                        if (
                            watermark["inode"] == file_stat.st_ino
                            and file_stat.st_size >= watermark["byte_offset"]
                        ):
                            offset = watermark["byte_offset"]
                    stream.seek(offset)
                    new_errors = 0
                    while True:
                        raw_line = stream.readline()
                        if not raw_line or not raw_line.endswith(b"\n"):
                            break
                        offset = stream.tell()
                        content = raw_line[:-1].removesuffix(b"\r")
                        if not content.strip():
                            continue
                        try:
                            line = content.decode("utf-8")
                        except UnicodeDecodeError:
                            line = content.decode("utf-8", errors="replace")
                            parsed = None
                        else:
                            parsed = parser(line)
                        if parsed is None:
                            fingerprint = hashlib.sha256(
                                log_name.encode("utf-8") + b"\n" + content
                            ).hexdigest()
                            cursor = self.connection.execute(
                                "INSERT OR IGNORE INTO ingest_errors "
                                "(line_hash, log_name, ts) VALUES (?, ?, ?)",
                                (fingerprint, log_name, _error_timestamp(line, observed_at)),
                            )
                            new_errors += cursor.rowcount
                            continue
                        fields = asdict(parsed)
                        columns = ", ".join(fields)
                        placeholders = ", ".join("?" for field_name in fields)
                        cursor = self.connection.execute(
                            f"INSERT OR IGNORE INTO {table} ({columns}) "
                            f"VALUES ({placeholders})",
                            tuple(fields.values()),
                        )
                        summary[table] += cursor.rowcount
                    summary["parse_errors"] += new_errors
                    self.connection.execute(
                        "INSERT INTO watermarks "
                        "(log_name, inode, byte_offset, parse_errors, updated_at) "
                        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(log_name) DO UPDATE SET "
                        "inode=excluded.inode, byte_offset=excluded.byte_offset, "
                        "parse_errors=excluded.parse_errors, updated_at=excluded.updated_at",
                        (
                            log_name, file_stat.st_ino, offset,
                            previous_errors + new_errors, observed_at,
                        ),
                    )
        return summary

    def _read_events(self) -> list[dict[str, Any]]:
        """Fetch all four ledgers once, then associate exits with their starts."""
        queries = []
        for table, available in _TABLE_FIELDS.items():
            expressions = []
            for field in _EVENT_FIELDS:
                source = "lane" if table == "dispatches" and field == "executor" else field
                expressions.append(
                    f"{source} AS {field}" if source in available else f"NULL AS {field}"
                )
            queries.append(
                f"SELECT '{table}' AS source, rowid AS sequence, "
                + ", ".join(expressions) + f" FROM {table}"
            )
        events = [
            dict(row) for row in self.connection.execute(" UNION ALL ".join(queries))
        ]
        starts: dict[str, dict[str, Any]] = {}
        for event in events:
            if event["source"] != "dispatches" or event["event"] != "start":
                continue
            previous = starts.get(event["run_id"])
            if previous is None or _event_order(event) > _event_order(previous):
                starts[event["run_id"]] = event
        for event in events:
            if event["source"] == "dispatches" and event["event"] == "exit":
                origin = starts.get(event["run_id"])
                if origin is not None:
                    for field in ("project", "task_id"):
                        event[field] = event[field] or origin[field]
        return events

    def get_task_records(self) -> list[dict[str, Any]]:
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for event in self._read_events():
            if not event["project"] or not event["task_id"] or event["dryrun"]:
                continue
            grouped.setdefault((event["project"], event["task_id"]), []).append(event)
        records = []
        for (project, task_id), events in sorted(grouped.items()):
            events.sort(key=_event_order)
            record: dict[str, Any] = dict.fromkeys(
                (
                    "executor", "model", "worktree", "tier", "risk", "latest_run_id",
                    "latest_dispatch_event", "latest_dispatch_exit_code",
                    "latest_dispatch_ts", "latest_dispatch_epoch", "last_review_lane",
                    "last_review_ts", "last_attest_exit_code", "last_attest_ts",
                )
            )
            record.update(
                project=project, task_id=task_id, review_rounds=0, override_count=0,
                last_event_at=events[-1]["ts"],
            )
            dispatch_runs: dict[str, list[dict[str, Any]]] = {}
            for event in events:
                source = event["source"]
                if source in ("launches", "dispatches"):
                    if event["executor"]:
                        record["executor"] = event["executor"]
                    if source == "launches" and event["model"]:
                        record["model"] = event["model"]
                for field in ("worktree", "tier", "risk"):
                    if event[field] is not None:
                        record[field] = event[field]
                if source == "dispatches":
                    dispatch_runs.setdefault(event["run_id"], []).append(event)
                elif source == "reviews":
                    if event["event"] == "launch":
                        record["review_rounds"] += 1
                        record["last_review_lane"] = event["reviewer"]
                        record["last_review_ts"] = event["ts"]
                    elif event["event"] == "attest":
                        record["last_attest_exit_code"] = event["exit_code"]
                        record["last_attest_ts"] = event["ts"]
                        if record["last_review_lane"] is None:
                            record["last_review_lane"] = event["reviewer"]
                    elif event["event"] == "override":
                        record["override_count"] += 1
            if dispatch_runs:
                # A late exit from an older run must not hide a newer active run.
                latest_run = max(
                    dispatch_runs.values(),
                    key=lambda run: max(
                        (_event_order(event) for event in run if event["event"] == "start"),
                        default=max(_event_order(event) for event in run),
                    ),
                )
                latest = max(latest_run, key=_event_order)
                record.update(
                    latest_run_id=latest["run_id"],
                    latest_dispatch_event=latest["event"],
                    latest_dispatch_exit_code=latest["exit_code"],
                    latest_dispatch_ts=latest["ts"],
                    latest_dispatch_epoch=latest["epoch_sec"],
                )
            records.append(record)
        return records

    def get_stats(self, since: str | None = None) -> dict[str, Any]:
        """Count launch telemetry; completed dispatches are successful exits."""
        events = [
            event for event in self._read_events()
            if since is None or event["ts"] >= since
        ]
        launches = [event for event in events if event["source"] == "launches"]
        real = [event for event in launches if not event["dryrun"]]
        reviews = [event for event in events if event["source"] == "reviews"]
        review_launches = [event for event in reviews if event["event"] == "launch"]
        reviewed_tasks = {
            (event["project"], event["task_id"]) for event in review_launches
        }
        exits = [
            event for event in events
            if event["source"] == "dispatches" and event["event"] == "exit"
        ]
        error_query = "SELECT COUNT(*) FROM ingest_errors"
        error_parameters: tuple[str, ...] = ()
        if since is not None:
            error_query += " WHERE ts >= ?"
            error_parameters = (since,)
        errors = self.connection.execute(error_query, error_parameters).fetchone()[0]
        return {
            "real_launches": len(real),
            "dryrun_launches": len(launches) - len(real),
            "unique_tasks": len({
                (event["project"], event["task_id"]) for event in events
                if event["project"] and event["task_id"] and not event["dryrun"]
            }),
            "by_executor": _counts([event["executor"] for event in real]),
            "by_project": _counts([event["project"] for event in real], limit=10),
            "review_launches": len(review_launches),
            "review_attests": sum(event["event"] == "attest" for event in reviews),
            "review_overrides": sum(event["event"] == "override" for event in reviews),
            "by_reviewer": _counts([
                event["reviewer"] for event in review_launches if event["reviewer"]
            ]),
            "avg_reviews_per_reviewed_task": (
                len(review_launches) / len(reviewed_tasks) if reviewed_tasks else 0.0
            ),
            "completed_dispatches": sum(event["exit_code"] == 0 for event in exits),
            "failed_dispatches": sum(
                event["exit_code"] is not None and event["exit_code"] != 0
                for event in exits
            ),
            "parse_errors": errors,
        }
