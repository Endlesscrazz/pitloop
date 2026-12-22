"""Shared, fail-open Invisible Middleware for CLI and MCP workflows."""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from .schema import record_diagnostic

_AUTO_MW_MARKER = "## Pitloop Context (auto)"
# Every rendered block is fenced so it can be removed exactly (multiline lessons included).
AUTO_CONTEXT_START = "<!-- pitloop:auto-context:start -->"
AUTO_CONTEXT_END = "<!-- pitloop:auto-context:end -->"

_AUTO_MW_OFF_VALUES = frozenset({"0", "false", "no", "off"})
_AUTO_MW_DEFAULT_BUDGET_MS = 50.0
_AUTO_MW_MAX_SKILLS = 2
_AUTO_MW_MAX_LESSONS = 3
_AUTO_MW_MAX_LINES = 15
# Injectable monotonic clock (seconds) so tests can drive the cut budget deterministically.
_auto_mw_clock = time.perf_counter


def _auto_mw_enabled() -> bool:
    """Invisible Middleware is default-on; `PITLOOP_AUTO_MW=0|false|no|off` is the kill switch."""
    raw = os.environ.get("PITLOOP_AUTO_MW", "").strip().lower()
    return raw not in _AUTO_MW_OFF_VALUES


# Unattended loop worker prompts are the contract prompt plus round feedback. They never
# render automatic lessons, so there is nothing for PITLOOP_AUTO_MW to gate there; the loop
# discloses this on every review receipt (see loop_prompt_auto_context_disclosure).
LOOP_PROMPT_INCLUDES_AUTO_LESSONS = False

# Model-side read confirmation is never inferred from worker output.
MODEL_ACK_UNKNOWN = "unknown"
_DELIVERY_SUFFIX = ".lesson-delivery.json"


def loop_prompt_auto_context_disclosure() -> dict[str, Any]:
    """What the unattended loop puts in worker prompts beyond the contract and feedback."""
    return {
        "auto_lessons": LOOP_PROMPT_INCLUDES_AUTO_LESSONS,
        "auto_context_block": False,
        "auto_mw_enabled": _auto_mw_enabled(),
        "detail": "loop worker prompts are the contract prompt plus round feedback; no automatic lessons",
    }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path | None) -> str | None:
    return prompt_sha256(path)


def prompt_sha256(path: Path | None) -> str | None:
    """SHA-256 of the exact prompt file bytes, or None when there is no file."""
    try:
        return _sha256_bytes(Path(path).read_bytes()) if path is not None and Path(path).is_file() else None
    except OSError:
        return None


def strip_auto_context(text: str) -> str:
    """Remove every managed auto-context block, whatever its lines contain.

    Fenced blocks (AUTO_CONTEXT_START ... AUTO_CONTEXT_END) are removed exactly, so a
    multiline lesson cannot survive. A legacy unfenced block (marker heading only) is
    removed from the marker through every continuation line up to the next markdown
    heading or the end of the text. An unterminated fence also runs to the end.
    """
    if _AUTO_MW_MARKER not in text and AUTO_CONTEXT_START not in text:
        return text
    kept: list[str] = []
    mode: str | None = None  # "fence" or "legacy" while inside a block
    for line in text.splitlines():
        stripped = line.strip()
        if mode == "fence":
            if stripped == AUTO_CONTEXT_END:
                mode = None
            continue
        if mode == "legacy":
            if stripped.startswith("#") and stripped != _AUTO_MW_MARKER:
                mode = None
            elif stripped == AUTO_CONTEXT_START:
                mode = "fence"
                continue
            else:
                continue
        if stripped in (AUTO_CONTEXT_START, _AUTO_MW_MARKER):
            mode = "fence" if stripped == AUTO_CONTEXT_START else "legacy"
            while kept and not kept[-1].strip():
                kept.pop()
            continue
        kept.append(line)
    return "\n".join(kept).rstrip() + "\n"


def render_auto_context(
    prompt_path: Path,
    lines: list[str],
    lesson_lines: list[tuple[int, int]],
    *,
    verbatim_prompt: bool = False,
    max_lines: int | None = None,
) -> dict[str, Any]:
    """Append the auto-context block to a prompt file once; report exactly what was rendered.

    lesson_lines pairs a line index with its lesson ID. Only lessons whose line was written
    count as rendered: an existing marker, a verbatim prompt file, a missing file, or a line
    cut by the line cap renders nothing for that lesson. prompt_sha256 fingerprints the
    exact prompt file bytes after rendering, so a launcher can prove it sent the same text.
    """
    cap = _AUTO_MW_MAX_LINES if max_lines is None else max_lines
    result: dict[str, Any] = {
        "prompt_injected": False, "rendered_lessons": [], "skip_reason": None,
        "block_sha256": None, "prompt_sha256": None, "truncated_lines": max(len(lines) - cap, 0),
    }
    if verbatim_prompt:
        result["skip_reason"] = "verbatim_prompt_file"
    elif not prompt_path.is_file():
        result["skip_reason"] = "prompt_missing"
    elif not lines:
        result["skip_reason"] = "nothing_to_render"
    else:
        cur_text = prompt_path.read_text(encoding="utf-8")
        if _AUTO_MW_MARKER in cur_text:
            result["skip_reason"] = "existing_marker"
        else:
            block = (
                f"\n\n{AUTO_CONTEXT_START}\n{_AUTO_MW_MARKER}\n" + "\n".join(lines[:cap])
                + f"\n{AUTO_CONTEXT_END}\n"
            )
            prompt_path.write_text(cur_text.rstrip() + block, encoding="utf-8")
            result["prompt_injected"] = True
            result["block_sha256"] = _sha256_bytes(block.encode("utf-8"))
            result["rendered_lessons"] = [lid for index, lid in lesson_lines if index < cap]
    result["prompt_sha256"] = prompt_sha256(prompt_path)
    return result


def delivery_record_path(prompt_path: Path) -> Path:
    """Sidecar beside the prompt: <task_id>.lesson-delivery.json."""
    name = prompt_path.name
    stem = name[: -len(".prompt.md")] if name.endswith(".prompt.md") else prompt_path.stem
    return prompt_path.with_name(stem + _DELIVERY_SUFFIX)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_delivery_stages(
    *, enabled: bool, matched: list[Any], render: dict[str, Any] | None, recorded: list[Any],
    prompt_path: Path, surface: str,
) -> dict[str, Any]:
    """matched -> rendered -> dispatched, with the model-side ACK honestly unknown."""
    render = render or {}
    return {
        "surface": surface,
        "enabled": bool(enabled),
        "matched": [str(x) for x in matched],
        "rendered": {
            "lessons": [str(x) for x in render.get("rendered_lessons", [])],
            "prompt_injected": bool(render.get("prompt_injected")),
            "skip_reason": render.get("skip_reason") if enabled else "auto_mw_disabled",
            "block_sha256": render.get("block_sha256"),
            "prompt_sha256": render.get("prompt_sha256") if render else prompt_sha256(prompt_path),
            "truncated_lines": int(render.get("truncated_lines") or 0),
        },
        "recorded": [str(x) for x in recorded],
        "dispatched": {"dispatched": False, "at": None, "prompt_sha256": None, "matches_rendered": None},
        "model_ack": MODEL_ACK_UNKNOWN,
        "prompt_path": str(prompt_path),
    }


@contextlib.contextmanager
def delivery_record_lock(prompt_path: Path):
    """Hold an exclusive lock on <delivery record>.lock for a read-check-write section.

    Every writer of the delivery record (the cut, MCP, the pool parent, the nested in-place
    worker) takes it, across processes and threads. Where fcntl or the lock file is not
    available it degrades to no lock (fail-open, like the record itself).
    """
    handle = None
    try:
        import fcntl

        lock_path = delivery_record_path(prompt_path)
        lock_path = lock_path.with_name(lock_path.name + ".lock")
        handle = open(lock_path, "a+b")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except (ImportError, OSError):
        if handle is not None:
            handle.close()
        handle = None
    try:
        yield
    finally:
        if handle is not None:
            try:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()


def _write_delivery_record_unlocked(prompt_path: Path, stages: dict[str, Any], *, diagnostic: Any = None) -> bool:
    try:
        target = delivery_record_path(prompt_path)
        # A per-writer temp name: two writers never share (or clobber) one temp file.
        tmp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(stages, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, target)
        return True
    except Exception as exc:
        _auto_mw_diagnostic("auto_mw_delivery_write_error", f"{type(exc).__name__}: {exc}", diagnostic=diagnostic)
        return False


def write_delivery_record(prompt_path: Path, stages: dict[str, Any], *, diagnostic: Any = None) -> bool:
    """Persist the delivery stages beside the prompt, under the record lock. Fail-open."""
    with delivery_record_lock(prompt_path):
        return _write_delivery_record_unlocked(prompt_path, stages, diagnostic=diagnostic)


def read_delivery_record(prompt_path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(delivery_record_path(prompt_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def mark_dispatched(
    prompt_path: Path, *, dispatched_prompt: Path | None = None, launcher: str = "",
    prompt_sha256: str | None = None, diagnostic: Any = None, preserve_existing: bool = False,
) -> dict[str, Any] | None:
    """Record that a backend accepted a worker launch with a given prompt file. Fail-open.

    Call it only after the launch succeeded. prompt_sha256 is the fingerprint taken when the
    prompt was handed to the launcher (computed now when omitted); it is compared with the
    rendered fingerprint, so a prompt changed between cut and launch shows
    matches_rendered=false. Model-side read confirmation stays "unknown": worker output is
    never scraped for an ACK. preserve_existing=True never changes an existing dispatched
    record (fingerprint, matches_rendered, time, launcher); it only appends to relaunches.
    """
    try:
        with delivery_record_lock(prompt_path):
            return _mark_dispatched_locked(
                prompt_path, dispatched_prompt=dispatched_prompt, launcher=launcher,
                prompt_sha256=prompt_sha256, diagnostic=diagnostic, preserve_existing=preserve_existing,
            )
    except Exception as exc:
        _auto_mw_diagnostic("auto_mw_dispatch_mark_error", f"{type(exc).__name__}: {exc}", diagnostic=diagnostic)
        return None


def _mark_dispatched_locked(
    prompt_path: Path, *, dispatched_prompt: Path | None, launcher: str, prompt_sha256: str | None,
    diagnostic: Any, preserve_existing: bool,
) -> dict[str, Any] | None:
    """The whole read -> preserve check -> write section; the caller holds the record lock."""
    sent = Path(dispatched_prompt) if dispatched_prompt is not None else prompt_path
    stages = read_delivery_record(prompt_path) or {
        "surface": None, "enabled": None, "matched": None, "rendered": None, "recorded": None,
        "model_ack": MODEL_ACK_UNKNOWN, "prompt_path": str(prompt_path),
    }
    sent_sha = prompt_sha256 if prompt_sha256 is not None else _file_sha256(sent)
    rendered_sha = (stages.get("rendered") or {}).get("prompt_sha256")
    previous = stages.get("dispatched") or {}
    if previous.get("dispatched") is True and (preserve_existing or previous.get("prompt_sha256") == sent_sha):
        # Already dispatched. preserve_existing (the pool parent, MCP's fallback) never
        # rewrites the record: the nested in-place worker that actually ran the prompt is
        # the single writer of its fingerprint, even if the prompt changed meanwhile.
        # The same prompt dispatched again is also kept. Only the relaunch is noted.
        relaunches = list(previous.get("relaunches") or [])
        relaunches.append({"at": _utc_now(), "launcher": launcher})
        stages["dispatched"] = {**previous, "relaunches": relaunches}
        stages["model_ack"] = MODEL_ACK_UNKNOWN
        _write_delivery_record_unlocked(prompt_path, stages, diagnostic=diagnostic)
        return stages
    stages["dispatched"] = {
        "dispatched": True,
        "at": _utc_now(),
        "launcher": launcher,
        "prompt_path": str(sent),
        "prompt_sha256": sent_sha,
        "matches_rendered": (sent_sha == rendered_sha) if rendered_sha else None,
    }
    stages["model_ack"] = MODEL_ACK_UNKNOWN
    _write_delivery_record_unlocked(prompt_path, stages, diagnostic=diagnostic)
    return stages


def _auto_mw_budget_ms() -> float:
    raw = os.environ.get("PITLOOP_AUTO_MW_BUDGET_MS", "").strip()
    if not raw:
        return _AUTO_MW_DEFAULT_BUDGET_MS
    try:
        value = float(raw)
    except ValueError:
        return _AUTO_MW_DEFAULT_BUDGET_MS
    if not math.isfinite(value) or value < 0:
        return _AUTO_MW_DEFAULT_BUDGET_MS
    return value


def _run_within_budget(fn: Any, remaining_ms: float) -> tuple[bool, Any]:
    """Run `fn()` on a daemon thread and wait at most `remaining_ms` wall-clock milliseconds.

    Returns `(timed_out, result)`. On timeout the caller gets control back at once and the
    abandoned daemon thread finishes (or dies with the process) on its own. An exception
    raised by `fn` is re-raised in the caller so fail-open handling stays in one place.
    """
    outcome: dict[str, Any] = {}

    def _target() -> None:
        try:
            outcome["result"] = fn()
        except BaseException as exc:  # re-raised in the caller thread
            outcome["error"] = exc

    worker = threading.Thread(target=_target, name="pitloop-auto-mw", daemon=True)
    worker.start()
    worker.join(timeout=max(remaining_ms, 0.0) / 1000.0)
    if worker.is_alive():
        return True, None
    if "error" in outcome:
        raise outcome["error"]
    return False, outcome.get("result")


def _auto_mw_diagnostic(kind: str, detail: str, *, diagnostic: Any = None, **kwargs: Any) -> None:
    """Record an auto-middleware diagnostic; never raises (fail-open)."""
    with contextlib.suppress(Exception):
        (diagnostic or record_diagnostic)(kind, detail, **kwargs)


def _apply_auto_mw_on_review(
    machine: Any, task: Any, report: Any, *, target_state: str | None = None, diagnostic: Any = None,
) -> int | None:
    """Mine blocker proposals or observe recurrence after approval. Fail-open."""
    try:
        from .lessons import attribute_task_lesson_catches, mine_repeated_blockers

        if report.blockers:
            return len(mine_repeated_blockers(machine.connection))
        if report.verdict == "approve" and target_state == "ready_to_merge":
            attribute_task_lesson_catches(machine.connection, project=task.project, task_id=task.task_id,
                                          attempt_id=task.attempt_id)
        return None
    except Exception as mw_err:
        _auto_mw_diagnostic(
            "auto_mw_review_error",
            f"{type(mw_err).__name__}: {mw_err}",
            diagnostic=diagnostic,
            command="review",
            project=task.project,
            task_id=task.task_id,
        )
        return None


def _apply_auto_mw_on_clean(machine: Any, archived: Any, *, diagnostic: Any = None) -> bool:
    """Record the archived outcome on `task_routing` once (idempotent). Fail-open."""
    try:
        existing_r = machine.connection.execute(
            "SELECT domain, complexity_score, profile, effort, routing_reason "
            "FROM task_routing WHERE project = ? AND task_id = ?",
            (archived.project, archived.task_id),
        ).fetchone()
        outcome_note = f"outcome=archived executor={archived.executor} rounds={archived.review_rounds}"
        prev_reason = str(existing_r["routing_reason"] or "").strip() if existing_r else ""
        if outcome_note in prev_reason:
            return True
        combined_reason = f"{prev_reason} | {outcome_note}" if prev_reason else outcome_note
        machine.update_task_routing(
            archived.project,
            archived.task_id,
            domain=(existing_r["domain"] if existing_r else None) or "general",
            complexity_score=(existing_r["complexity_score"] if existing_r else None),
            profile=(existing_r["profile"] if existing_r else None) or "standard",
            effort=(existing_r["effort"] if existing_r else None) or "high",
            routing_reason=combined_reason,
        )
        return True
    except Exception as mw_err:
        _auto_mw_diagnostic(
            "auto_mw_clean_error",
            f"{type(mw_err).__name__}: {mw_err}",
            diagnostic=diagnostic,
            command="clean",
            project=archived.project,
            task_id=archived.task_id,
        )
        return False


def _apply_auto_mw_on_cut(
    machine: Any,
    *,
    task: Any,
    contract: Any,
    goal: str,
    repo_root: Path,
    prompt_path: Path,
    route_rec: Any,
    domain_arg: str | None,
    verbatim_prompt: bool = False,
    clock: Any = None,
    budget_ms: float | None = None,
    diagnostic: Any = None,
) -> dict[str, Any]:
    """Append a bounded `## Pitloop Context (auto)` block to the task prompt.

    A `--prompt-file` prompt is verbatim: matches are still reported in the payload, but the
    prompt file is never mutated.

    Fail-open: any error is logged as a diagnostic and reported in the payload, never raised.
    Budget: once elapsed time exceeds `PITLOOP_AUTO_MW_BUDGET_MS` (default 50), the skill and
    lesson sections are skipped; the core route/delegation lines are always kept.
    """
    clock = clock or _auto_mw_clock
    t0 = clock()
    budget_ms = _auto_mw_budget_ms() if budget_ms is None else budget_ms
    skipped: list[str] = []

    def elapsed_ms() -> float:
        return round((clock() - t0) * 1000.0, 2)

    def over_budget() -> bool:
        return elapsed_ms() > budget_ms or budget_ms <= 0

    def remaining_ms() -> float:
        return max(budget_ms - elapsed_ms(), 0.0)

    try:
        from .lessons import match_lessons, record_task_lessons
        from .skill_match import match_skills
        from .test_guard import (
            compute_port_offset,
            is_port_offset_enabled,
            resolve_max_parallel_tests,
        )

        lines: list[str] = []
        if route_rec is not None:
            lines.append(
                f"- Route: {task.executor} ({task.model or 'default'}, "
                f"profile={route_rec.metrics.get('profile') or 'standard'}, "
                f"effort={route_rec.metrics.get('effort') or 'high'})"
            )
        slot_limit = resolve_max_parallel_tests()
        if is_port_offset_enabled() or slot_limit > 0:
            iso_parts: list[str] = []
            if is_port_offset_enabled():
                port_offset = compute_port_offset(task.project, task.task_id)
                iso_parts.append(f"PITLOOP_PORT_OFFSET={port_offset}")
            if slot_limit > 0:
                iso_parts.append(f"max_parallel_tests={slot_limit}")
            lines.append(f"- Test isolation (opt-in): {', '.join(iso_parts)}")
        lines.append("- Cheap delegation: use `pitloop delegate-run --class bulk-read|research` for large read-only exploration")

        # Each matcher runs under a wall-clock deadline (_run_within_budget), and the budget is
        # checked again after it returns, so late results are dropped instead of appended.
        skill_names: list[str] = []
        if over_budget():
            skipped.append("skills")
        else:
            timed_out, matched_skills = _run_within_budget(
                lambda: match_skills(goal, cwd=repo_root, top_k=_AUTO_MW_MAX_SKILLS),
                remaining_ms(),
            )
            if timed_out or over_budget():
                skipped.append("skills")
            else:
                for sk in matched_skills[:_AUTO_MW_MAX_SKILLS]:
                    sk_name = sk.name if hasattr(sk, "name") else str(sk.get("name", ""))
                    sk_path = sk.path if hasattr(sk, "path") else str(sk.get("path", ""))
                    if sk_name:
                        skill_names.append(sk_name)
                        lines.append(f"- Skill: `{sk_name}` ({sk_path})")

        matched_ids: list[str] = []
        lesson_lines: list[tuple[int, int]] = []
        if over_budget():
            skipped.append("lessons")
        else:
            lesson_kwargs: dict[str, Any] = {
                "repo": task.project,
                "changed_paths": list(contract.allowed_paths),
                "domain": (route_rec.metrics.get("domain") if route_rec is not None else domain_arg),
                "top_k": _AUTO_MW_MAX_LESSONS,
            }
            db_path = getattr(machine, "db_path", None)
            if db_path is not None and str(db_path) != ":memory:" and Path(db_path).is_file():
                lesson_wait_ms = remaining_ms()

                def _lessons_on_own_connection() -> list[dict[str, Any]]:
                    # SQLite connections are bound to their creating thread, so the worker opens
                    # its own read-only connection and always closes it.
                    conn = sqlite3.connect(
                        f"file:{Path(db_path).absolute()}?mode=ro",
                        uri=True,
                        timeout=max(lesson_wait_ms / 1000.0, 0.01),
                    )
                    try:
                        conn.row_factory = sqlite3.Row
                        return match_lessons(conn, **lesson_kwargs)
                    finally:
                        conn.close()

                timed_out, matched_lessons = _run_within_budget(_lessons_on_own_connection, lesson_wait_ms)
            else:
                # No on-disk database to reopen: the shared connection cannot cross threads,
                # so match on the caller thread (the post-return budget check still applies).
                timed_out = False
                matched_lessons = match_lessons(machine.connection, **lesson_kwargs)
            if timed_out or over_budget():
                skipped.append("lessons")
            else:
                matched_lessons = matched_lessons[:_AUTO_MW_MAX_LESSONS]
                for les in matched_lessons:
                    l_kind = str(les.get("kind") or "lesson")
                    l_sum = str(les.get("summary") or "").strip()[:140]
                    matched_ids.append(str(les.get("lesson_id") or ""))
                    if l_sum:
                        lesson_lines.append((len(lines), les["lesson_id"]))
                        lines.append(f"- Lesson [{l_kind}]: {l_sum}")

        render = render_auto_context(prompt_path, lines, lesson_lines, verbatim_prompt=verbatim_prompt)
        prompt_injected = bool(render["prompt_injected"])
        delivered_ids: list[int] = list(render["rendered_lessons"])
        recorded_ids: list[int] = []
        if prompt_injected and delivered_ids:
            try:
                record_task_lessons(
                    machine.connection, project=task.project, task_id=task.task_id,
                    lesson_ids=delivered_ids, attempt_id=task.attempt_id,
                )
                recorded_ids = delivered_ids
            except Exception as exc:
                _auto_mw_diagnostic(
                    "auto_mw_cut_record_error", f"{type(exc).__name__}: {exc}",
                    diagnostic=diagnostic, command="cut", project=task.project, task_id=task.task_id,
                )

        mw_ms = elapsed_ms()
        info: dict[str, Any] = {
            "enabled": True,
            "elapsed_ms": mw_ms,
            "budget_ms": budget_ms,
            "budget_exceeded": bool(skipped) or mw_ms > budget_ms,
            "skills": skill_names,
            "matched_lessons": matched_ids,
            "delivered_lessons": [str(lid) for lid in delivered_ids],
            "lessons": [str(lid) for lid in delivered_ids],
            "prompt_injected": prompt_injected,
            "delivery": build_delivery_stages(
                enabled=True, matched=matched_ids, render=render, recorded=recorded_ids,
                prompt_path=prompt_path, surface="cli",
            ),
        }
        if verbatim_prompt:
            info["prompt_skip_reason"] = "verbatim_prompt_file"
        if skipped:
            info["skipped"] = skipped
        if info["budget_exceeded"]:
            _auto_mw_diagnostic(
                "auto_mw_cut_budget_exceeded",
                f"elapsed_ms={mw_ms} budget_ms={budget_ms} skipped={','.join(skipped) or 'none'}",
                diagnostic=diagnostic,
                command="cut",
                project=task.project,
                task_id=task.task_id,
                extra={"elapsed_ms": mw_ms, "budget_ms": budget_ms, "skipped": skipped},
            )
        return info
    except Exception as mw_err:
        mw_ms = elapsed_ms()
        _auto_mw_diagnostic(
            "auto_mw_cut_error",
            f"{type(mw_err).__name__}: {mw_err}",
            diagnostic=diagnostic,
            command="cut",
            project=task.project,
            task_id=task.task_id,
        )
        return {
            "enabled": True,
            "elapsed_ms": mw_ms,
            "budget_ms": budget_ms,
            "error": f"{type(mw_err).__name__}: {mw_err}",
        }
