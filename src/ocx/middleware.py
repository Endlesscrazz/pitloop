"""Shared, fail-open Invisible Middleware for CLI and MCP workflows."""

from __future__ import annotations

import contextlib
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from .schema import record_diagnostic

_AUTO_MW_MARKER = "## Pitloop Context (auto)"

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
    """Mine blocker proposals or attribute catches after clean approval. Fail-open."""
    try:
        from .lessons import attribute_task_lesson_catches, mine_repeated_blockers

        if report.blockers:
            return len(mine_repeated_blockers(machine.connection))
        if report.verdict == "approve" and target_state == "ready_to_merge":
            attribute_task_lesson_catches(machine.connection, project=task.project, task_id=task.task_id)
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

        prompt_injected = False
        delivered_ids: list[int] = []
        if lines and not verbatim_prompt and prompt_path.is_file():
            cur_text = prompt_path.read_text(encoding="utf-8")
            if _AUTO_MW_MARKER not in cur_text:
                block = f"\n\n{_AUTO_MW_MARKER}\n" + "\n".join(lines[:_AUTO_MW_MAX_LINES]) + "\n"
                prompt_path.write_text(cur_text.rstrip() + block, encoding="utf-8")
                prompt_injected = True
                delivered_ids = [lid for index, lid in lesson_lines if index < _AUTO_MW_MAX_LINES]
        if prompt_injected and delivered_ids:
            try:
                record_task_lessons(
                    machine.connection, project=task.project, task_id=task.task_id,
                    lesson_ids=delivered_ids,
                )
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
