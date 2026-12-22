"""Pure parsers for the four append-only OCX logs."""

from __future__ import annotations

from datetime import datetime
import hashlib
import math
import re

from pitloop.schema import CutEvent, DispatchEvent, LaunchEvent, ReviewEvent

_TOKEN_PATTERN = re.compile(r"(?<!\S)([^\s=]+)=(\[[^\]\r\n]*\]|[^\s]*)")
_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}(?:T|$)")
_COMPACT_TIMESTAMP = re.compile(r"^\d{8}T\d{6}Z$")


def compute_line_hash(log_name: str, line: str) -> str:
    """Identify a line within its source log without storing its contents."""
    return hashlib.sha256(f"{log_name}\n{line}".encode("utf-8")).hexdigest()


def decode_hex_field(raw: str) -> str | None:
    """Decode hexadecimal UTF-8, rejecting invalid bytes and broken text."""
    try:
        return bytes.fromhex(raw).decode("utf-8")
    except (ValueError, UnicodeError):
        return None


def parse_kv_tokens(text: str) -> dict[str, str]:
    """Read key=value tokens; preserve brackets and embedded equals signs."""
    return {match[1]: match[2] for match in _TOKEN_PATTERN.finditer(text)}


def _timestamp(raw: str, *, compact: bool = False) -> str | None:
    try:
        if compact and _COMPACT_TIMESTAMP.fullmatch(raw):
            return datetime.strptime(raw, "%Y%m%dT%H%M%SZ").strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        if not _DATE_PREFIX.match(raw):
            return None
        datetime.fromisoformat(raw)
        return raw
    except ValueError:
        return None


def _header(line: str) -> tuple[str, dict[str, str]] | None:
    parts = line.split(maxsplit=1)
    if not parts:
        return None
    timestamp = _timestamp(parts[0])
    if timestamp is None:
        return None
    return timestamp, parse_kv_tokens(parts[1] if len(parts) == 2 else "")


def _integer(raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        number = int(raw)
        # SQLite INTEGER is signed 64-bit, even when Python integers are larger.
        return number if -(2**63) <= number < 2**63 else None
    except ValueError:
        return None


def _epoch(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        number = float(raw)
        return number if math.isfinite(number) else None
    except (ValueError, OverflowError):
        return None


def parse_launch_line(line: str) -> LaunchEvent | None:
    header = _header(line)
    if header is None:
        return None
    timestamp, fields = header
    if not all(fields.get(name) for name in ("project", "id", "executor", "model")):
        return None
    runtime = fields.get("runtime")
    if runtime and (runtime.startswith("[") or runtime.endswith("]")):
        if not (runtime.startswith("[") and runtime.endswith("]")):
            return None
        runtime = runtime[1:-1]
    return LaunchEvent(
        line_hash=compute_line_hash("ocx.log", line),
        ts=timestamp,
        project=fields["project"],
        task_id=fields["id"],
        executor=fields["executor"],
        model=fields["model"],
        base_main=fields.get("base_main"),
        runtime=runtime,
        dryrun=fields.get("dryrun") == "1",
    )


def parse_dispatch_line(line: str) -> DispatchEvent | None:
    header = _header(line)
    if header is None:
        return None
    timestamp, fields = header
    event = fields.get("event")
    if event not in ("start", "exit") or not fields.get("run_id"):
        return None
    exit_code = _integer(fields.get("exit")) if event == "exit" else None
    if event == "exit" and exit_code is None:
        return None
    if event == "start":
        epoch = _epoch(fields.get("t_exec"))
        if epoch is None:
            epoch = _epoch(fields.get("t_invoke"))
        if any(name in fields for name in ("t_exec", "t_invoke")) and epoch is None:
            return None
    else:
        epoch = _epoch(fields.get("t_end"))
        if "t_end" in fields and epoch is None:
            return None
    return DispatchEvent(
        line_hash=compute_line_hash("ocx-dispatch.log", line),
        ts=timestamp,
        event=event,
        run_id=fields["run_id"],
        role=fields.get("role"),
        project=fields.get("project"),
        task_id=fields.get("id"),
        lane=fields.get("lane"),
        worktree=fields.get("wt"),
        tier=_integer(fields.get("tier")),
        risk=fields.get("risk"),
        exit_code=exit_code,
        epoch_sec=epoch,
    )


def parse_review_line(line: str) -> ReviewEvent | None:
    header = _header(line)
    if header is None:
        return None
    timestamp, fields = header
    event = fields.get("event", "launch")
    if event not in ("launch", "attest", "override"):
        return None
    if not fields.get("project") or not fields.get("id"):
        return None
    reviewer = fields.get("lane") if event == "attest" else fields.get("reviewer")
    if event == "launch" and not reviewer:
        return None
    worktree = None
    if "wt_hex" in fields:
        worktree = decode_hex_field(fields["wt_hex"])
        if worktree is None:
            return None
    exit_code = _integer(fields.get("exit"))
    if event == "attest" and exit_code is None:
        return None
    round_num = _integer(fields.get("round"))
    if "round" in fields and round_num is None:
        return None
    return ReviewEvent(
        line_hash=compute_line_hash("ocx-review.log", line),
        ts=timestamp,
        event=event,
        project=fields["project"],
        task_id=fields["id"],
        reviewer=reviewer,
        account=fields.get("account"),
        model=fields.get("model"),
        effort=fields.get("effort"),
        base_sha=fields.get("base"),
        candidate_sha=fields.get("cand"),
        worktree=worktree,
        exit_code=exit_code,
        served_run=fields.get("served_run"),
        approval=fields.get("approval"),
        round_num=round_num,
    )


def parse_cut_line(line: str) -> CutEvent | None:
    fields = parse_kv_tokens(line)
    if fields.get("kind") != "cut" or fields.get("v", "1") != "1":
        return None
    timestamp = _timestamp(fields.get("t", ""), compact=True)
    if timestamp is None or not fields.get("run"):
        return None
    decoded: dict[str, str | None] = {}
    for name in ("project", "id", "root", "wt"):
        if name not in fields:
            decoded[name] = None
            continue
        decoded[name] = decode_hex_field(fields[name])
        if decoded[name] is None:
            return None
    project, task_id = decoded["project"], decoded["id"]
    if not project or not task_id:
        return None
    return CutEvent(
        line_hash=compute_line_hash("ocx-base.log", line),
        ts=timestamp,
        project=project,
        task_id=task_id,
        run_id=fields["run"],
        repo_root=decoded["root"],
        worktree=decoded["wt"],
        ref=fields.get("ref"),
        base_sha=fields.get("base"),
    )
