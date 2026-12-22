"""Cache-aware API-equivalent cost estimates and opt-in task budget caps."""

from __future__ import annotations

from datetime import datetime
from math import fsum
from pathlib import Path
import sqlite3
from typing import Any

from pitloop.config import resolve_setting
from pitloop.schema import BudgetSpec, BudgetStatus
from pitloop.state_machine import TaskStateMachine


class BudgetExceededError(RuntimeError):
    """An enabled budget cap stopped a task."""

    def __init__(self, message: str, *, status: BudgetStatus) -> None:
        super().__init__(message)
        self.status: BudgetStatus = status


MODEL_PRICING_PER_MILLION: dict[str, tuple[float, float, float, float]] = {
    "claude-opus": (15.0, 18.75, 1.50, 75.0),
    "claude-sonnet": (3.0, 3.75, 0.30, 15.0),
    "claude-haiku": (0.80, 1.00, 0.08, 4.0),
    "gpt-6-astra": (5.0, 5.0, 0.50, 20.0),
    "gpt-6": (2.50, 2.50, 0.25, 10.0),
    "codex": (2.00, 2.00, 0.20, 8.0),
    "default": (3.0, 3.75, 0.30, 15.0),
}

EXTENDED_MODEL_PRICING_PER_MILLION: dict[str, tuple[float, float, float, float]] = {
    "gemini-hydrogen": (2.00, 2.00, 0.20, 10.0),
    "gemini": (1.25, 1.25, 0.125, 5.0),
}


def resolve_model_rates(model: str) -> tuple[float, float, float, float]:
    """Resolve model families, with specific names before broad matches."""
    normalized = model.casefold()
    for marker, family in (
        ("opus", "claude-opus"), ("sonnet", "claude-sonnet"),
        ("haiku", "claude-haiku"), ("astra", "gpt-6-astra"),
        ("gpt-6", "gpt-6"), ("codex", "codex"), ("gpt", "codex"),
        ("hydrogen", "gemini-hydrogen"), ("gemini", "gemini"), ("agy", "gemini-hydrogen"),
    ):
        if marker in normalized:
            return MODEL_PRICING_PER_MILLION.get(family) or EXTENDED_MODEL_PRICING_PER_MILLION[family]
    return MODEL_PRICING_PER_MILLION["default"]


def estimate_turn_cost_usd(
    model: str, *, input_tokens: int = 0, cache_create_tokens: int = 0,
    cache_read_tokens: int = 0, output_tokens: int = 0,
) -> float:
    """Price each token category once, rounded to six decimal places."""
    counts = (input_tokens, cache_create_tokens, cache_read_tokens, output_tokens)
    rates = resolve_model_rates(model)
    return round(fsum(max(0, count) * rate for count, rate in zip(counts, rates)) / 1_000_000, 6)


def _telemetry_caveat(status: str, turns: int) -> str:
    """Why the observed usage is not proven spend; "" when it is."""
    if status == "matched_fresh":
        return ""
    if turns:
        return f"telemetry {status}: observed usage is an unverified lower bound"
    return f"telemetry {status}: observed 0 tokens is unverified"


def evaluate_task_budget(
    connection: sqlite3.Connection, project: str, task_id: str, *,
    spec: BudgetSpec | None = None, now: datetime | str | None = None,
) -> BudgetStatus:
    """Report the current attempt's usage for one task. Disabled budgets are always advisory.

    Observed usage above a cap is always a breach, however old the telemetry is. Usage below a cap
    is only called verified when telemetry_status is matched_fresh.
    """
    spec = BudgetSpec() if spec is None else spec
    from .evals import _parse_iso_ts
    from .tokens import TelemetryReadFilter, current_attempt_cutoff, get_task_attribution_status
    try:
        reader = TelemetryReadFilter(connection)
    except ValueError as error:
        if spec.enabled:
            raise
        return BudgetStatus(
            project=project, task_id=task_id, enabled=False, within_budget=True, total_tokens=0,
            max_total_tokens=spec.max_total_tokens, estimated_cost_usd=0.0, max_cost_usd=spec.max_cost_usd,
            reason=f"advisory only (budgets disabled): {_telemetry_caveat('unknown', 0)} ({error})",
        )
    telemetry_status = get_task_attribution_status(connection, project, task_id, now=now)
    cutoff = current_attempt_cutoff(connection, project, task_id)
    total_tokens = 0
    turn_costs = []
    reasoning = "reasoning_tokens"
    clauses = ["project = ?", "task_id = ?"]
    active = ["COALESCE(superseded, 0) = 0"]
    try:
        while True:
            where, parameters = reader.where([*clauses, *active], [project, task_id])
            try:
                cursor = connection.execute(
                    "SELECT ts, model, input_tokens, cache_create_tokens, cache_read_tokens, "
                    f"output_tokens, {reasoning}, total_tokens FROM token_turns{where}",
                    parameters,
                )
                break
            except sqlite3.OperationalError as error:
                if str(error) == "no such column: reasoning_tokens":
                    reasoning = "0 AS reasoning_tokens"
                elif str(error) == "no such column: superseded":
                    active = []
                else:
                    raise
    except sqlite3.OperationalError as error:
        if str(error) != "no such table: token_turns":
            raise
    else:
        # Set the cursor factory only, so the caller's connection stays unchanged.
        cursor.row_factory = sqlite3.Row
        for row in cursor:
            if _parse_iso_ts(row["ts"]) < cutoff:
                continue
            in_t = int(row["input_tokens"] or 0)
            cc_t = int(row["cache_create_tokens"] or 0)
            cr_t = int(row["cache_read_tokens"] or 0)
            out_t = int(row["output_tokens"] or 0)
            reas_t = int(row["reasoning_tokens"] or 0)
            tot_t = int(row["total_tokens"] or 0)
            unmerged_reas = reas_t if (
                reas_t > 0 and (tot_t >= in_t + cc_t + cr_t + out_t + reas_t or out_t < reas_t)
            ) else 0
            priced_out = out_t + unmerged_reas
            unexplained = max(0, tot_t - (in_t + cc_t + cr_t + priced_out))
            priced_out += unexplained
            eff_total = max(tot_t, in_t + cc_t + cr_t + priced_out)
            total_tokens += eff_total
            turn_costs.append(estimate_turn_cost_usd(
                row["model"], input_tokens=in_t,
                cache_create_tokens=cc_t,
                cache_read_tokens=cr_t, output_tokens=priced_out,
            ))
    estimated_cost_usd = round(fsum(turn_costs), 4)
    token_breach = total_tokens > spec.max_total_tokens
    cost_breach = estimated_cost_usd > spec.max_cost_usd
    usage = (
        f"{total_tokens}/{spec.max_total_tokens} tok, "
        f"${estimated_cost_usd:.4f}/${spec.max_cost_usd:.4f} est."
    )
    caveat = _telemetry_caveat(telemetry_status, len(turn_costs))
    observed = usage
    if not turn_costs and caveat:
        # An unproven zero is never printed as spend.
        observed = f"{caveat} (caps {spec.max_total_tokens} tok, ${spec.max_cost_usd:.4f} est.)"
    elif caveat:
        observed = f"{caveat}; {usage}"
    within_budget = True
    if not spec.enabled:
        reason = f"advisory only (budgets disabled): {observed}"
    elif token_breach or cost_breach:
        within_budget = False
        breaches = []
        if token_breach:
            breaches.append("token limit (max_total_tokens)")
        if cost_breach:
            breaches.append("cost limit (max_cost_usd)")
        reason = f"budget cap hit: {' and '.join(breaches)} exceeded: {usage}"
    elif not turn_costs and caveat:
        reason = f"no cap hit: {observed}"
    else:
        reason = f"within budget: {observed}"
    return BudgetStatus(
        project=project, task_id=task_id, enabled=spec.enabled,
        within_budget=within_budget, total_tokens=total_tokens,
        max_total_tokens=spec.max_total_tokens, estimated_cost_usd=estimated_cost_usd,
        max_cost_usd=spec.max_cost_usd, reason=reason, telemetry_status=telemetry_status,
    )


def sync_budget_tokens(
    connection: sqlite3.Connection,
    *,
    claude_projects_dir: Any | None = None,
    codex_sessions_dir: Any | None = None,
    gemini_dirs: Any | None = None,
    max_age_days: int = 2,
) -> None:
    """Ingest recent usage before a budget check. This bounded scan never certifies freshness."""
    import sys
    from .tokens import sync_token_logs

    # One resolver (PITLOOP_* preferred, OCX_* accepted, a conflicting pair refused). Resolve all
    # three before any sync starts. GEMINI_DIRS "" is an explicit empty list and stays one.
    env_claude = resolve_setting("CLAUDE_PROJECTS_DIR")
    env_codex = resolve_setting("CODEX_SESSIONS_DIR")
    env_gemini = resolve_setting("GEMINI_DIRS")
    c_dir = claude_projects_dir if claude_projects_dir is not None else (Path(env_claude) if env_claude else None)
    x_dir = codex_sessions_dir if codex_sessions_dir is not None else (Path(env_codex) if env_codex else None)
    g_dir = gemini_dirs if gemini_dirs is not None else (
        [Path(part).expanduser() for part in env_gemini.split(":") if part]
        if env_gemini is not None else None
    )

    if c_dir is None and x_dir is None and g_dir is None and "unittest" in sys.modules:
        return

    kwargs: dict[str, Any] = {"max_age_days": max_age_days, "is_subset_sync": True}
    if c_dir is not None:
        kwargs["claude_projects_dir"] = c_dir
    if x_dir is not None:
        kwargs["codex_sessions_dirs"] = [x_dir] if not isinstance(x_dir, (list, tuple)) else list(x_dir)
    if g_dir is not None:
        kwargs["gemini_dirs"] = [g_dir] if isinstance(g_dir, (str, Path)) else list(g_dir)
    elif "unittest" not in sys.modules:
        kwargs["gemini_dirs"] = None
    try:
        sync_token_logs(connection, **kwargs)
    except OSError:
        pass


def enforce_task_budget(
    machine: TaskStateMachine,
    project: str,
    task_id: str,
    *,
    spec: BudgetSpec | None = None,
    claude_projects_dir: Any | None = None,
    codex_sessions_dir: Any | None = None,
    gemini_dirs: Any | None = None,
) -> BudgetStatus:
    effective_spec = BudgetSpec() if spec is None else spec
    if effective_spec.enabled:
        sync_budget_tokens(
            machine.connection,
            claude_projects_dir=claude_projects_dir,
            codex_sessions_dir=codex_sessions_dir,
            gemini_dirs=gemini_dirs,
        )
    status = evaluate_task_budget(machine.connection, project, task_id, spec=effective_spec)
    if not status.enabled or status.within_budget:
        return status
    task = machine.get_task(project, task_id)
    if task is not None and task.state != "archived" and not (
        task.state == "needs_you" and task.reason == status.reason
    ):
        machine.transition_task(
            project, task_id, "needs_you", source="budget", reason=status.reason, publish=True,
        )
    raise BudgetExceededError(status.reason, status=status)
