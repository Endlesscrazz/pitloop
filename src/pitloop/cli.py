"""Zero-dependency OCX CLI for event-driven task orchestration, telemetry, and Herdr focus."""

from __future__ import annotations

import argparse
import hashlib
from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
from dataclasses import is_dataclass, replace
from datetime import date, datetime, timezone
import errno
import functools
import inspect
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any

try:  # receipt ownership lock (POSIX); other hosts rely on the database writer lock alone
    import fcntl as _receipt_fcntl
except ImportError:  # pragma: no cover
    _receipt_fcntl = None

from . import middleware
from .active_override import (
    PROBLEM_LOAD_STATES,
    OverrideInspection,
    build_override_from_args,
    clear_active_override,
    default_override_path,
    inspect_active_override,
    override_role_model,
    parse_ttl,
    resolve_role_override,
    save_active_override,
    warn_override_problem,
)
from .adapters import (
    CodexAdapter, _attempt_marker, build_headless_argv, build_worker_env, ensure_claude_worktree_trusted,
    ensure_worktree_trusted, get_adapter, model_cli_args, prune_worktree_trust,
)
from .doctor import run_harness_doctor
from .evals import apply_routing_calibration, calibrate_critic, calibrate_routing, evaluate_harness_suite
from .harness_sync import sync_harnesses
from .harnesses import (
    VALID_MODEL_PROFILES,
    HarnessSpec,
    build_registry,
    harness_sends_model,
    is_canonical_harness,
    is_executable_available,
    model_compatible_with_harness,
    resolve_harness_spec,
    resolve_model_for_harness,
    resolve_profile_effort,
    resolve_profile_model,
    use_custom_harnesses,
)
from .routing_policy import VALID_DELEGATION_CLASSES, pair_opposite_critic, resolve_delegation
from .arch_sync import check_architecture_sync
from .autofix import build_repair_prompt, run_autofix_loop, run_guarded_host_repair
from .autonomy import (
    build_catchup_brief,
    mark_decision_undone,
    record_autonomous_decision,
    record_human_escalation,
    render_catchup_html,
    render_catchup_text,
    resolve_decision,
)
from .admission import (
    EVIDENCE_KEYS,
    admit_candidate,
    allowed_waiver_tiers,
    contract_fingerprint_for_task,
    qualifying_delta_base,
    resolve_contract_policy,
    resolve_review_policy,
)
from .dag import (
    DagValidationError, MergeQueueError, _run_guarded_check, build_wave_plan, load_wave_spec,
    run_wave_merge_queue, validate_wave_branch,
)
from .backends import (
    BackendError, ExecutorPoolBackend, HerdrBackend, InPlaceBackend, SubprocessBackend, TmuxBackend,
    resolve_pitloop_command,
    list_tmux_live_pane_ids, select_backend, split_tmux_address,
)
from .budgets import BudgetExceededError, enforce_task_budget, evaluate_task_budget, sync_budget_tokens
from .containers import ContainerBackend, build_unattended_harness_argv, reap_stale_containers, stop_task_containers
from .otel import (
    build_otlp_payload,
    build_task_spans,
    export_otlp_http,
    export_otlp_jsonl,
    render_ascii_waterfall,
)
from .config import (
    SettingConflictError, apply_setting_compat, resolve_setting, restore_setting_compat, setting_disabled,
    worker_setting_env,
    default_config_path, load_config, resolve_project_config, resolve_project_defaults, resolve_project_receipts_dir,
    resolve_project_port_config, resolve_project_review_spec, save_default_config,
)
from .gate_policy import (
    _effective_mcp_allowlist, _project_scope_kwargs, _verify_load_kwargs,
    build_gate_execution_plan, check_stage1_prerequisite, resolve_browser_mcp_server,
)
from .contracts import (
    build_contract,
    load_contract,
    render_prompt,
    save_contract,
    select_launch_prompt,
    write_prompt_file,
)
from .critic import (
    CriticError,
    DEFAULT_MAX_DIFF_CHARS,
    build_critic_command,
    extract_cli_review_envelope,
    resolve_executed_model_id,
    review_identity_payload,
    HARD_MAX_ROUNDS,
    MAX_AUTO_ROUNDS,
    default_max_rounds_for_tier,
    RoundCapError,
    SCOPED_AUTHORITY_FREE_TEXT_REFUSAL,
    CriticFallbackRequested,
    decline_critic_fallback,
    fallback_independence_problem,
    launch_claim_settlement,
    normalize_reviewer_choice,
    resolve_primary_critic_target,
    run_critic_fallback_review,
    list_critic_reviews,
    latest_non_error_review,
    next_effective_round,
    next_governed_round,
    ScopedAuthorityError,
    extract_prior_blockers,
    next_state_from_critic,
    run_critic_review,
    save_critic_review,
    should_run_critic,
)
from .governance import (
    LAUNCH_POLICY_VERSION,
    NON_LAUNCHABLE_TASK_STATES,
    GovernanceError,
    acquire_review_admission_lock,
    approved_base_round_cap,
    claim_authorized_launch,
    confirm_launch_claim,
    decide_scoped_round_limit,
    get_launch_claim,
    goal_stop_problem,
    authorize_direct_launch,
    fence_claimed_launch,
    is_review_admission_lock_held,
    issue_and_claim_launch,
    issue_launch_claim,
    reconcile_pool_handoff,
    refuse_launch_claim_if_goal_fenced,
    record_launch_outcome,
    release_review_admission_lock,
    retire_pending_launch_claim,
    scoped_round_authority_check,
    settle_launch_claim_in_transaction,
    worker_replacement_problem,
)
from .delegate_runner import DelegationRunError, run_delegation
from .failover_cooldown import (
    clear_cooldown,
    cooldown_family_for_harness,
    default_cooldown_path,
    derive_failover_chain,
    earliest_cooldown_expiry,
    load_active_cooldowns,
    record_quota_cooldown,
    select_healthy_failover,
)
from .finding_tracker import attribute_fold_churn, attribute_task_merge, scan_post_merge_regressions
from .goal_verifier import (
    GoalVerificationReport, GoalVerifierRequest, GoalVerifierResponse, _remove_tree, _tree_git,
    run_capability_probe, verify_goal,
)
from .goal_watch import (
    EXIT_ERROR, EXIT_QUIET, WatchConfig, WatchMemo, WatchResult, run_goal_watch,
)
from .insights import build_insights_report, record_measurement, render_insights_text
from .herdr import default_pool_tab, focus_pane, inspect_executor_pool, list_all_live_pane_ids, list_herdr_agents, observe_herdr_sessions, read_agent_output, release_executor_pool_pane, resolve_pool_session, resolve_pool_tab, send_agent_prompt
from .hooks import (
    current_pane_from_env,
    notify_planner_review_verdict,
    planner_owner_from_env,
    process_codex_notify,
    process_hook_stdin,
    render_claude_hook_config,
    resolve_review_planner,
)
from .lessons import (
    LESSON_KINDS,
    LESSON_TIERS,
    approve_lesson,
    auto_maintain_lessons,
    dismiss_lesson,
    match_lessons,
    list_lessons,
    reset_task_lessons,
    mine_repeated_blockers,
    prune_stale_lessons,
)
from .loop_engine import (
    LOOP_RUNTIME,
    EnvelopeValidationError,
    LoopBreakerTripped,
    compute_hook_set_hash,
    attempt_cost_refusal,
    format_planner_rulings,
    check_goal_executor_policy,
    check_goal_reviewer_policy,
    combine_goal_policies,
    goal_policy_lanes,
    load_goal_contract,
    load_task_goal_executor_policy,
    locked_goal_widenings,
    read_goal_file,
    select_policy_permitted,
    stored_deferred_fields,
    _quota_signal_in_stderr_or_tail,
    _stdout_tail,
    goal_hook_paths,
    harness_usage_cost,
    resolve_loop_hook_paths,
    resolve_loop_runtime,
    snapshot_worktree_hook_baseline,
    worktree_hook_drift,
    worktree_hook_rel_paths,
    get_loop_run,
    goal_control_problem,
    list_goal_repairs,
    list_loop_runs,
    load_goal_envelope_toml,
    load_planner_rulings,
    load_wave_base,
    new_loop_run_id,
    record_task_author,
    run_unattended_loop,
    stop_loop_run,
    validate_goal_envelope,
    with_stored_question_fields,
)
from .loop_questions import (
    QUESTION_STATUSES, QuestionRefused, answer_question, list_questions, question_overdue, question_summary,
    submit_goal_repair,
)
from .rollover import (
    can_execute_clear,
    evaluate_rollover_stop,
    get_rollover_status,
    record_subagent_start,
    record_subagent_stop,
    render_rollover_hook_config,
)
from .workspace_profiles import (
    activate_workspace_profile,
    add_workspace_profile,
    get_active_workspace_profile,
    load_workspace_profiles,
    remove_workspace_profile,
    resolve_workspace_profile,
    retired_store_profile,
)
from .profile_models import default_models_path, load_model_overrides, render_default_models_toml
from .profile_manager import (
    ProfileError,
    eject_profile,
    init_profile,
    profile_status,
    sync_profile,
)
from .reconciler import STATE_PRIORITY, read_state, reconcile_state, write_state_atomic
from .router import audit_rules, suggest_route
from .skill_match import format_skill_pointers, match_skills
from .schema import (
    ALLOWED_TRANSITIONS,
    StateSnapshot,
    TaskContract,
    default_db_path,
    default_diagnostics_path,
    default_logs_dir,
    default_state_path,
    record_diagnostic,
)
from .shunt import (
    ShuntError,
    evaluate_pre_tool_use,
    get_shunt_stats,
    record_shunt_event,
    run_bulk_read,
    run_quiet_command,
)
from .tokens import (
    default_claude_projects_dir, default_codex_sessions_dirs, default_gemini_dirs,
    describe_telemetry, estimate_weighted_cost_usd, get_today_telemetry, get_token_report, has_telemetry,
    sync_token_logs,
)
from .process_utils import terminate_process_group
from .state_machine import (
    GoalNotFoundError,
    InvalidTransitionError,
    RuntimeAddressError,
    StaleAttemptError,
    StaleContractError,
    TaskNotFoundError,
    TaskStateMachine,
    VALID_GOAL_STATUSES,
    _ensure_planner_columns,
    is_task_accepted_for_head,
    list_goals_from_connection,
    mark_task_goal_merged,
    set_task_planner_owner,
    snapshot_target_problem,
    task_runtime_address,
)
from .worktree import (
    WorktreeError,
    adopt_worktree,
    check_worktree_removable,
    create_worktree,
    delete_remote_branch,
    default_worktree_path,
    inspect_task_branch,
    is_branch_merged,
    is_worktree_dirty,
    check_non_packet_refs_unchanged,
    load_ref_snapshot,
    missing_branch_blockers,
    ref_snapshot_path,
    remove_clean_worktree,
    remove_worktree,
    resolve_branch_merge_proof,
    resolve_head_branch,
    resolve_ref_sha,
    resolve_repo_root,
    resolve_worktree_git_write_paths,
    save_ref_snapshot,
    snapshot_non_packet_refs,
    authorize_ref_update,
    is_git_repository,
    mark_ref_snapshot_clean,
    record_ref_snapshot_violation,
    ref_snapshot_lock,
)
from .verifier import (
    DEFAULT_REVIEW_EXCLUDES,
    VerificationError,
    format_excluded_manifest,
    get_changed_files,
    get_latest_verification,
    get_review_diff,
    match_excluded_paths,
    get_unified_diff,
    resolve_diff_range,
    resolve_task_diff_range,
    resolve_delta_diff_range,
    run_verification,
    save_verification,
)

VALID_LIFECYCLE_STATES = tuple(sorted(ALLOWED_TRANSITIONS.keys()))


def _profile_suffix() -> str:
    """' profile=<name>' for human output while a workspace profile is active, else ''."""
    active = get_active_workspace_profile()
    return f" profile={active.name}" if active is not None else ""


def _profile_json() -> dict[str, str]:
    active = get_active_workspace_profile()
    return {"profile": active.name} if active is not None else {}


def _open_store(db_path: Path) -> Any:
    # Load the parallel store implementation only when a command needs it.
    from .store import OcxStore

    return OcxStore(db_path)


def _persist_planner_owner(
    machine: TaskStateMachine, project: str, task_id: str, *, backend: str | None = None,
    persist: bool = True, defer_to: list[tuple[str, str]] | None = None,
) -> tuple[str, str]:
    """Store the launching planner's return address; return the (pane, session) now saved.

    An explicit OCX_PLANNER_PANE always wins. A bare HERDR_PANE_ID is only a candidate when
    nothing is saved yet and the process is not an executor (OCX_ROLE=executor, the inplace
    backend, or the task's own executor pane), so an executor pane never replaces the planner.
    With persist=False (a dry-run preview) it resolves the same address but writes nothing.
    With `defer_to` (a claimed nested launch) it writes nothing either and appends the address
    it would write, so the caller persists it only inside its guarded launch transaction.
    Never raises.
    """
    saved, executor_pane = ("", ""), ""
    try:
        row = machine.connection.execute(
            "SELECT planner_pane_id, planner_session, herdr_pane_id FROM tasks "
            "WHERE project = ? AND task_id = ?", (project, task_id),
        ).fetchone()
        if row is not None:
            saved = ((row[0] or "").strip(), (row[1] or "").strip())
            executor_pane = (row[2] or "").strip()
    except Exception:
        pass
    try:
        pane, session = planner_owner_from_env()  # OCX_PLANNER_* first, then HERDR_*
        if not (resolve_setting("PLANNER_PANE") or "").strip():
            in_executor = (
                (resolve_setting("ROLE") or "").strip() == "executor"
                or (backend or "") == "inplace"
                or (pane and pane == executor_pane)
            )
            if saved[0] or in_executor:
                pane = ""
        if pane and not session and pane == saved[0]:
            session = saved[1]  # never erase a known server with an incomplete re-statement
        if pane and defer_to is not None:
            defer_to.append((pane, session))
            return pane, session
        if pane and not persist:
            return pane, session
        if pane and set_task_planner_owner(
            machine.connection, project, task_id, planner_pane_id=pane, planner_session=session,
        ):
            return pane, session
    except Exception:
        pass
    return saved


def _notify_review_verdict(
    task: Any, report: Any, to_state: str, *, db_path: Path | None = None,
) -> None:
    """Wake the owning planner with the review verdict; fail-open.

    `db_path` is the ledger the command opened; the worker-binding check reads it, not the default.
    """
    try:
        pane, session = resolve_review_planner(task)
        notify_planner_review_verdict(
            project=task.project, task_id=task.task_id, round_num=report.round_num,
            verdict=report.verdict, blockers=len(report.blockers), notes=len(report.notes),
            to_state=to_state, planner_pane=pane, planner_session=session,
            current_pane=current_pane_from_env(), db_path=db_path,
        )
    except Exception:
        pass


def _open_machine(db_path: Path, state_path: Path) -> TaskStateMachine:
    return TaskStateMachine(db_path, state_path)


def _add_paths(parser: argparse.ArgumentParser, *, inherited: bool = False) -> None:
    for flag, default in (
        ("--logs-dir", default_logs_dir),
        ("--db", default_db_path),
        ("--state-out", default_state_path),
    ):
        # --db / --state-out default to None and resolve in main() once the workspace profile is active.
        parser.add_argument(
            flag,
            type=lambda value: Path(value).expanduser(),
            default=argparse.SUPPRESS if inherited else (None if flag in ("--db", "--state-out") else default()),
            metavar="PATH",
        )


class _ExitOneParser(argparse.ArgumentParser):
    """Usage errors exit 1, so that every `goal watch` exit code is one of 0, 1 or 3."""

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")

    def parse_known_args(self, args: Any = None, namespace: Any = None) -> tuple[Any, list[str]]:
        parsed, extras = super().parse_known_args(args, namespace)
        if extras:  # otherwise the top-level parser would report them and exit 2
            self.error(f"unrecognized arguments: {' '.join(extras)}")
        return parsed, extras


def _positive_interval(value: str) -> float:
    try:
        interval = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("interval must be a positive number") from error
    if not math.isfinite(interval) or interval <= 0:
        raise argparse.ArgumentTypeError("interval must be greater than zero")
    return interval


def _iteration_count(value: str) -> int:
    try:
        count = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("iterations must be a non-negative integer") from error
    if count < 0:
        raise argparse.ArgumentTypeError("iterations must be zero or greater")
    return count


def _since_date(value: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise argparse.ArgumentTypeError("since must use YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("since must be a valid calendar date") from error
    return value


_PRIMARY_PITLOOP_COMMANDS = frozenset({
    "init", "cut", "run", "verify", "review", "accept", "clean", "status", "loop", "insights",
})
_AUTO_MW_MARKER = middleware._AUTO_MW_MARKER


# Compatibility hooks: callers can still patch the CLI clock and diagnostics.
_auto_mw_clock = time.perf_counter
_auto_mw_enabled = middleware._auto_mw_enabled
_auto_mw_budget_ms = middleware._auto_mw_budget_ms
_run_within_budget = middleware._run_within_budget


def _auto_mw_diagnostic(kind: str, detail: str, **kwargs: Any) -> None:
    middleware._auto_mw_diagnostic(kind, detail, diagnostic=record_diagnostic, **kwargs)


def _apply_auto_mw_on_review(
    machine: Any, task: Any, report: Any, *, target_state: str | None = None,
) -> int | None:
    return middleware._apply_auto_mw_on_review(
        machine, task, report, target_state=target_state, diagnostic=record_diagnostic,
    )


def _apply_auto_mw_on_clean(machine: Any, archived: Any) -> bool:
    return middleware._apply_auto_mw_on_clean(machine, archived, diagnostic=record_diagnostic)


def _apply_auto_mw_on_cut(machine: Any, **kwargs: Any) -> dict[str, Any]:
    return middleware._apply_auto_mw_on_cut(
        machine, clock=_auto_mw_clock, budget_ms=_auto_mw_budget_ms(),
        diagnostic=record_diagnostic, **kwargs,
    )


class _Version(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        from . import __version__, build_identity

        print(f"{parser.prog} {__version__} ({build_identity()})")
        parser.exit()


def _parser(prog: str | None = None) -> argparse.ArgumentParser:
    if prog is not None:
        effective_prog = prog
    else:
        # A legacy console script keeps its name; any other caller is Pitloop.
        effective_prog = "ocx" if _invoked_legacy_alias(None) else "pitloop"
    is_pitloop = effective_prog == "pitloop"
    parser = argparse.ArgumentParser(
        prog=effective_prog,
        description=(
            "Pitloop — zero-dependency control plane for multi-harness coding agents"
            if is_pitloop
            else "OCX v2 task control plane"
        ),
        epilog=(
            "Advanced & plumbing commands (all callable directly):\n"
            "  models, route, skill-match, delegate-run, learn, goal, profile, rollover, hook, mcp,\n"
            "  catchup, doctor, tokens, exec, lock, bulk-read, graph, queue, autofix\n"
            "Run 'pitloop <command> --help' for command details."
            if is_pitloop
            else None
        ),
        formatter_class=(
            argparse.RawDescriptionHelpFormatter
            if is_pitloop
            else argparse.HelpFormatter
        ),
    )
    parser.add_argument("--version", action=_Version, nargs=0, help="Show version and build identity")
    _add_paths(parser)
    parser.add_argument(
        "-P", "--workspace-profile", "--profile", dest="workspace_profile", default=None, metavar="NAME",
        help="Workspace profile to use (default: matched from the working directory; see 'pitloop profile list')",
    )
    subparser_kwargs: dict[str, Any] = {"dest": "command", "required": True}
    if is_pitloop:
        subparser_kwargs["metavar"] = "{init,cut,run,verify,review,clean,status,loop,...}"
    commands = parser.add_subparsers(**subparser_kwargs)

    # Phase 1+ commands (8 primary verbs shown in `pitloop --help`; all legacy/plumbing commands stay callable)
    for name, help_text in (
        ("init", "Initialize Pitloop models.toml, config.json, and check installed harnesses"),
        ("sync", "Sync legacy logs and live Herdr state into SQLite and state.json"),
        ("status", "Show active tasks from state.json"),
        ("use", "Switch the executor/reviewer harness or model for this machine (ephemeral override)"),
        ("stats", "Show historical telemetry from SQLite"),
        ("jump", "Focus the live Herdr pane for a task"),
        ("watch", "Legacy polling loop (retired once tasks run via ocx cut/run)"),
        ("cut", "Create an isolated git worktree, contract, prompt, and queued SQLite task"),
        ("update", "Update --allow, --acceptance, --tier, or --model on an existing task"),
        ("amend", "Amend a task's allowed paths, acceptance, or base with an audited reason (SQLite + .ocx.json)"),
        ("run", "Launch a coding agent in-place or into an executor pool (--pool)"),
        ("pool", "Inspect free and busy slots in the configured executor pool tabs"),
        ("event", "Record an explicit task state transition and publish state.json immediately"),
        ("hook-event", "Read Claude/Codex hook JSON on stdin and transition OCX task state"),
        ("codex-notify", "Handle Codex turn-complete notification payload"),
        ("hook-config", "Print zero-polling Claude Code settings.json hooks configuration"),
        ("verify", "Run Stage 1 deterministic checks (tests, lint, scope, diff-only secret scan)"),
        ("review", "Run Stage 2 opposite-family critic with strict JSON blockers/notes and 2-round cap"),
        ("accept", "Accept a task on named checks with an explicit reason"),
        ("reopen", "Reopen an archived task whose branch is unmerged with an explicit audit event"),
        ("hold", "Park a task in held state (e.g. waiting on merge-order rule) without archiving"),
        ("unhold", "Release a held task back to ready_to_merge or running"),
        ("dismiss", "Clear finished or failed tasks from the OCX attention strip without deleting files"),
        ("clear", "Alias for dismiss (clear tasks from the OCX attention strip)"),
        ("clean", "Remove a merged worktree via git worktree remove and archive the task"),
        ("list", "List managed OCX v2 tasks from SQLite"),
        ("tokens", "Sync and report Claude Code and Codex JSONL token usage"),
        ("insights", "Report time, tokens, review health, and cleanup opportunities"),
        ("bulk-read", "Offload large file reading to a zero-bloat cheap model and record savings"),
        ("exec", "Run a noisy command with full redacted log on disk and concise summary on stdout"),
        ("lock", "Run a command while holding a named kernel verify-slot lock (exit 124 on slot timeout)"),
        ("shunt-guard", "Evaluate Claude PreToolUse payload and redirect untargeted large reads"),
        ("route", "Recommend executor, model profile, effort, and critic from packet complexity and SQLite history"),
        ("delegate-route", "Select canonical subagent harness, model, and effort for a planner task class"),
        ("delegate-run", "Run a read-only subagent delegation on the cheapest allowed model and save verbose output to disk"),
        ("skill-match", "Deterministically match skills from the active repo and the configured global skills directory for a task"),
        ("models", "Inspect active resolved model tiers or initialize a hot-swappable models.toml"),
        ("harnesses", "List built-in and TOML-manifest harnesses with family, executable, model, aliases, and source"),
        ("audit-rules", "Audit verification gates, critic loops, and shunt efficiency"),
        ("config", "Inspect or initialize ~/.config/ocx/config.json"),
        ("tell", "Send a prompt or reply directly to a task's live Herdr pane"),
        ("logs", "Read recent terminal output from a task's live Herdr pane"),
        ("diagnostics", "Inspect recent OCX CLI/hook/reconcile error and friction events"),
        ("container-reap", "Stop and remove stale or finished ocx.managed=true containers"),
        ("cooldown", "Mark, clear, or list provider families that are out of quota. 'pitloop loop start' and headless 'pitloop run --backend subprocess --wait' switch tools automatically, but only when a non-zero exit prints one of 429, rate limit, quota exceeded, too many requests or usage limit (case-insensitive) in its last 5 non-empty lines (at most 500 characters); no tool's live limit output has been verified. Interactive, pane, container and detached launches (--pool, inplace, herdr, tmux, container, detached --backend subprocess) are manual: run 'pitloop cooldown mark <tool>'. Every 'pitloop run' honors active cooldown marks before launch"),
        ("budget-check", "Inspect per-task token and API-equivalent USD budget status"),
        ("trace", "Render ASCII span waterfall or export OTLP v1 JSON trace for a task"),
        ("decision", "Record autonomous Tier A/B rulings with undo commands or Tier C human escalations"),
        ("catchup", "Render the 90-second 3-bucket executive catch-up brief (terminal or HTML)"),
        ("arch-check", "Verify North Star boundaries and project STATUS files against live git repos"),
        ("autofix", "Run bounded 2-round Stage 1 + Stage 2 auto-repair loop before escalating"),
        ("graph", "Validate or plan a multi-task wave dependency graph (DAG)"),
        ("queue", "Merge verified wave branches in topological order with automatic rollback"),
        ("harness-sync", "Compile rules, skills, hooks, and MCP servers from the configured canonical agents directory across harnesses"),
        ("doctor", "Audit cross-harness instruction, guardrail, Herdr, and live MCP parity"),
        ("calibrate", "Compute Stage 2 critic precision, false-block rate, and Cohen's kappa against outcomes"),
        ("eval", "Score candidate harnesses across pass rate, first-pass reviews, and token efficiency"),
        ("goal", "Create, update, link, and inspect goal rollups across tasks"),
        ("profile", "Validate, apply (dry-run by default), sync, inspect, or eject a portable profile"),
        ("loop", "Validate, inspect, or stop bounded unattended wave loop runs"),
        ("quota", "Show CodexBar subscription quota (5h session and 7d weekly) per provider"),
        ("learn", "Mine repeated review blockers, retrieve JIT lessons, approve/dismiss, or prune"),
        ("hook", "Fail-open universal harness hook handler"),
        ("mcp", "Serve Pitloop tools over MCP stdio"),
        ("rollover", "Subagent-aware context rollover leeway tracking and stop evaluation"),
        ("inbox", "Pull, inspect, and reconcile the planner inbox (pull/lease delivery; same service as MCP)"),
        ("outcomes", "Read-only task outcome scorecard and honest evidence report (never writes the ledger)"),
    ):
        add_kwargs: dict[str, Any] = {"description": help_text}
        if not is_pitloop or name in _PRIMARY_PITLOOP_COMMANDS:
            add_kwargs["help"] = help_text
        command = commands.add_parser(name, **add_kwargs)
        _add_paths(command, inherited=True)
        if name == "init":
            command.add_argument("--dry-run", action="store_true", help="Report what would be initialized without writing files")
            command.add_argument("--force", action="store_true", help="Overwrite existing models.toml and config.json")
            command.add_argument("--apply", action="store_true", help="Apply unified harness setup")
            command.add_argument("--uninstall", action="store_true", help="Remove Pitloop harness integration")
            command.add_argument("--harnesses", help="Comma-separated harnesses: claude,agy,codex")
            command.add_argument("--home", dest="home_dir", type=lambda v: Path(v).expanduser(), help="Target home directory")
            command.add_argument("--bin", dest="pitloop_bin", default="pitloop", help="Pitloop executable for integrations")
            command.add_argument("--exclude-path", dest="exclude_paths", action="append", default=[])
            command.add_argument("--min-lines", type=int, default=400)
            command.add_argument("--no-hooks", action="store_true")
            command.add_argument("--no-mcp", action="store_true")
            command.add_argument("--unified", action="store_true", default=True, help="Widen PreToolUse matchers and register SessionEnd/Notification hooks")
            command.add_argument("--models-path", type=lambda value: Path(value).expanduser(), help="Custom models.toml path")
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Custom config.json path")
            command.add_argument("--from", dest="from_source", help="Bootstrap a portable profile from a git URL or local git repo (dry run unless --apply)")
            command.add_argument("--dest", dest="from_dest", type=lambda value: Path(value).expanduser(),
                                 help="Local clone path for --from (default: ~/.config/pitloop/profile-repo)")
            command.add_argument("--no-doctor", action="store_true", help="Skip the doctor check after --from --apply")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "sync":
            command.add_argument("--json", action="store_true", help="Print state.json")
        elif name == "status":
            command.add_argument("--project", help="Filter tasks to one project")
            command.add_argument("--all", action="store_true", help="Show every task, including ready_to_merge rows older than 48h")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "use":
            command.add_argument("target", nargs="?", default=None, help="Harness (claude, codex, agy) or model ID; sets executor and reviewer")
            command.add_argument("--executor", help="Executor harness only")
            command.add_argument("--reviewer", help="Reviewer harness only")
            command.add_argument("--model", help="Model ID for the chosen harness or role(s)")
            command.add_argument("--reset", action="store_true", help="Clear the active override")
            command.add_argument("--status", action="store_true", help="Show the active override without changing it")
            command.add_argument("--ttl", default="12h", help="Auto-expire after Nm, Nh, or Nd (default 12h); 0 or never keeps it until reset")
            command.add_argument("--scope", help="Only apply the override inside this directory")
            command.add_argument("--all", dest="ignore_excludes", action="store_true", help="Also apply inside override.exclude_paths from config")
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config file override")
            command.add_argument("--override-path", type=lambda value: Path(value).expanduser(), help="Override file path (testing)")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "stats":
            command.add_argument("--since", type=_since_date, help="Filter from YYYY-MM-DD")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "jump":
            command.add_argument("task_id", help="Task identifier")
        elif name == "watch":
            command.add_argument("--interval", type=_positive_interval, default=5.0)
            command.add_argument("--iterations", type=_iteration_count, default=None)
        elif name == "cut":
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config file override")
            command.add_argument("task_id", help="Task slug (e.g. fix-auth-timeout)")
            command.add_argument("--repo", type=lambda value: Path(value).expanduser(), default=Path("."))
            command.add_argument("--project", help="Project name (defaults to repository directory name)")
            command.add_argument("--goal", help="Short task objective (optional when --prompt-file is given)")
            command.add_argument("--prompt-file", type=lambda value: Path(value).expanduser(), help="Full markdown/text task prompt or frame file")
            command.add_argument("--worktree", type=lambda value: Path(value).expanduser(), help="Custom worktree directory path")
            command.add_argument("--adopt", action="store_true", help="Attach an existing git worktree instead of creating a new one")
            command.add_argument("--base", default="HEAD", help="Base git ref or commit (default: HEAD)")
            command.add_argument("--branch", help="Branch name (default: ocx/<task_id>)")
            command.add_argument("--executor", default="auto", help="Executor harness or alias (claude, codex, agy, auto, or custom)")
            command.add_argument("--model", help="Optional model override")
            command.add_argument("--ignore-override", action="store_true", default=False, help="Bypass the active 'pitloop use' override for this command (recorded as an audit event)")
            command.add_argument("--profile", choices=VALID_MODEL_PROFILES, help="Portable model tier (cheap, standard, frontier)")
            command.add_argument("--domain", help="Optional task domain hint (e.g. auth-security, migration, visual-ui, docs-config)")
            command.add_argument("--tier", type=int, choices=(1, 2, 3), default=2)
            command.add_argument("--acceptance", help="Deterministic test/check command")
            command.add_argument("--no-acceptance", "--allow-no-acceptance", dest="allow_no_acceptance", action="store_true", help="Explicitly allow a task without an acceptance command")
            command.add_argument("--allow", action="append", default=[], help="Allowed path boundary (repeatable)")
            command.add_argument("--goal-id", help="Optional goal ID to link the new task to immediately")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "update":
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config file override")
            command.add_argument("task_id", help="Existing task identifier")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--allow", action="append", help="Replace allowed path boundaries in full (repeatable; use --add-allow to append)")
            command.add_argument("--add-allow", action="append", help="Append allowed path boundaries to the existing list (repeatable)")
            command.add_argument("--clear-allow", action="store_true", help="Clear allowed path boundaries (cannot combine with --allow/--add-allow)")
            command.add_argument("--acceptance", help="Set deterministic acceptance command")
            command.add_argument("--clear-acceptance", action="store_true", help="Clear acceptance command")
            command.add_argument("--actor", help="Optional planner/session name recorded in task_events")
            command.add_argument("--base", help="Update base ref or commit SHA")
            command.add_argument("--tier", type=int, choices=(1, 2, 3), help="Update risk tier")
            command.add_argument("--model", help="Update default model override")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "amend":
            command.add_argument("task_id", help="Existing task identifier")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--allow", action="append", help="Replace allowed paths in full (repeatable; cannot combine with --add-allow)")
            command.add_argument("--add-allow", action="append", help="Add allowed paths to the existing list (repeatable)")
            command.add_argument("--acceptance", help="Set the acceptance command")
            command.add_argument("--base-sha", help="Set the base commit SHA")
            command.add_argument("--base-ref", help="Set the base ref")
            command.add_argument("--tier", type=int, choices=(1, 2, 3), help="Set the risk tier (supersedes gate evidence)")
            command.add_argument("--reason", required=True, help="Why the contract changes (recorded in task_events)")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "run":
            command.add_argument("task_id", help="Task identifier created with ocx cut")
            command.add_argument("--project", help="Project name when task_id exists in multiple repos")
            command.add_argument("--prompt-file", type=lambda value: Path(value).expanduser(), help="Override prompt file for this run")
            command.add_argument("--executor", help="Executor harness or alias (claude, codex, agy, sonnet, opus, haiku, gpt, gemini, auto, or custom)")
            command.add_argument("--restricted", action="store_true", help="Opt-in symmetric secret scrub + sandbox")
            command.add_argument("--model", help="Optional model override")
            command.add_argument("--ignore-override", action="store_true", default=False, help="Bypass the active 'pitloop use' override for this command (recorded as an audit event)")
            # Internal: the pool parent passes its already-resolved model to the nested run.
            command.add_argument("--model-resolved", action="store_true", help=argparse.SUPPRESS)
            # Internal: the pool parent's single-use launch claim, claimed by the nested in-place run.
            command.add_argument("--launch-id", dest="launch_id", default=None, help=argparse.SUPPRESS)
            # Internal: the pool parent's pre-launch cooldown skip tells its nested child why the executor changed.
            command.add_argument("--failover-reason", dest="failover_reason", default=None, help=argparse.SUPPRESS)
            command.add_argument("--profile", choices=VALID_MODEL_PROFILES, help="Portable model tier (cheap, standard, frontier)")
            command.add_argument("--inline-prompt", action="store_true", help="Send full prompt text inline even when larger than max_inline_prompt_bytes")
            command.add_argument("--effort", default=None, help="Reasoning effort override (low, medium, high; defaults to routed effort or high)")
            command.add_argument("--backend", choices=("auto", "inplace", "pool", "herdr", "tmux", "subprocess", "container"), default="auto", help="Launch backend; see --wait for what '--backend subprocess' captures")
            command.add_argument("--pool", action="store_true", help="Launch into a free pre-split pane in the configured executor pool tab")
            command.add_argument("--pool-tab", default=None, help="Tab label substring for executor pool (default: $PITLOOP_POOL_TAB or executor-sessions)")
            command.add_argument("--pool-session", default=None, help="Herdr session name(s) to scope the executor pool (comma-separated; default: defaults.pool_session or $PITLOOP_POOL_SESSION)")
            command.add_argument("--spawn", action="store_true", help="Spawn a new Herdr tab/split instead of running in this terminal")
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config path override")
            command.add_argument("--herdr-mode", choices=("tab", "split"), default="tab")
            command.add_argument("--direction", choices=("right", "down"), default="right")
            command.add_argument("--workspace", help="Optional Herdr workspace ID")
            command.add_argument("--herdr-session", help="Optional named Herdr session (e.g. work)")
            command.add_argument("--tmux-session", help="Optional running tmux session for --backend tmux (default: the current session)")
            command.add_argument("--tmux-mode", choices=("split", "window"), default="split", help="Open the tmux worker as a split pane or a new window")
            command.add_argument("--wait", action="store_true", help="Wait for subprocess exit. --backend subprocess --wait captures worker stdout and stderr over pipes, so the worker does not see a terminal/TTY, even when no fallback tool is available; a quota failure then switches tools automatically. Detached --backend subprocess without --wait does not capture and inherits caller streams directly")
            command.add_argument("--dry-run", action="store_true", help="Print launch plan without starting")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "pool":
            command.add_argument("--tab", default=None, help="Tab label substring (default: defaults.pool_tab, $PITLOOP_POOL_TAB or executor-sessions)")
            command.add_argument("--pool-session", default=None, help="Herdr session name(s) to scope the pool (comma-separated; default: defaults.pool_session or $PITLOOP_POOL_SESSION)")
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config path override")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "event":
            command.add_argument("task_id", help="Task identifier")
            command.add_argument("to_state", choices=VALID_LIFECYCLE_STATES, help="Target lifecycle state")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--source", default="cli", help="Event source tag")
            command.add_argument("--reason", help="Human-readable reason shown in mod/status")
            command.add_argument("--pane-id", help="Optional Herdr pane ID")
            command.add_argument("--herdr-state", help="Optional Herdr agent state")
            command.add_argument("--review-rounds", type=int, help="Optional review round count")
            command.add_argument("--review-lane", help="Optional review lane")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "hook-event":
            command.add_argument("--json", action="store_true", help="Print JSON action if matched")
        elif name == "codex-notify":
            command.add_argument("payload", nargs="?", default="", help="Codex notify JSON argument")
            command.add_argument("--json", action="store_true", help="Print JSON action if matched")
        elif name == "hook-config":
            command.add_argument("--python", dest="python_bin", default="python3", help="Python binary path")
            command.add_argument("--full", action="store_true", help="Include subagent-aware rollover (SubagentStart/SubagentStop/Stop) and PreToolUse shunt-guard hooks")
            command.add_argument("--with-rollover", action="store_true", help="Include subagent-aware rollover hooks")
            command.add_argument("--with-shunt", action="store_true", help="Include PreToolUse Read shunt-guard hook")
        elif name == "verify":
            command.add_argument("task_id", help="Task identifier to verify")
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config path override")
            command.add_argument("--receipt-out", type=lambda value: Path(value).expanduser(), help="Path for SHA-pinned JSON receipt (defaults beside worktree)")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--base", help="Override base ref or commit SHA for diff checks")
            command.add_argument("--lint", dest="lint_cmd", help="Optional linter/typecheck command")
            command.add_argument("--allow-dirty", action="store_true", help="Allow uncommitted changes")
            command.add_argument("--allow-test-deletion", action="store_true", help="Explicitly override the deleted/skipped-test integrity guard")
            command.add_argument("--allow-no-acceptance", action="store_true", help="Explicitly allow missing acceptance")
            command.add_argument("--allow-zero-tests", action="store_true", help="Explicitly allow a runner reporting zero tests")
            command.add_argument("--fast-acceptance", dest="fast_acceptance_cmd", help="Optional fast-tier acceptance command for inner fix loops")
            command.add_argument("--scope-exception", dest="scope_exception", help="SHA-pinned scope-boundary exception JSON outside the worktree; exempts only its exact named paths (fails closed)")
            command.add_argument("--timeout", type=_positive_interval, default=None, help="Per-check timeout in seconds (default: projects.<name>.verify_timeout_sec, else 120)")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "review":
            command.add_argument("task_id", help="Task identifier to review")
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config path override")
            command.add_argument("--receipt-out", type=lambda value: Path(value).expanduser(), help="Path for SHA-pinned JSON receipt (defaults beside worktree)")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--base", help="Override base ref or commit SHA for candidate diff")
            command.add_argument("--detach", action="store_true", help="Run review in a detached session immune to planner /clear rollover")
            command.add_argument("--reviewer", help="Override critic family (claude, codex, agy)")
            command.add_argument("--model", help="Override critic model")
            command.add_argument("--ignore-override", action="store_true", default=False, help="Bypass the active 'pitloop use' override for this command")
            command.add_argument("--force", action="store_true", help="Force AI critic even on Tier 1 tasks")
            command.add_argument("--round", dest="round_override", type=int, help="Explicit round number when continuing prior external reviews")
            command.add_argument("--max-rounds", type=int, default=None, help="Override round cap, 1..3 (defaults by tier: Tier 2=2, Tier 3=3; a lower configured cap still applies; >3 needs --override)")
            command.add_argument("--exclude", action="append", default=[], help="Glob path excluded from Stage 2 prose diff (repeatable; evidence/** excluded by default)")
            command.add_argument("--full-diff", action="store_true", help="Review the full base-to-head diff on later rounds")
            command.add_argument("--include-evidence", action="store_true", help="Include evidence/** and *.snap files in Stage 2 prose diff")
            command.add_argument("--max-diff-chars", type=int, default=DEFAULT_MAX_DIFF_CHARS, help="Fail-closed diff size ceiling")
            command.add_argument("--override", dest="override_reason", help="Explicit human override reason for round > max")
            command.add_argument("--review-auth-id", dest="review_auth_id", default=None, help="Scoped human review_round_extension authorization id allowing rounds past the cap (validated before any critic runs)")
            command.add_argument("--require-scoped-authority", dest="require_scoped_authority", action="store_true", help="Refuse free-text --override for rounds past the cap; only a valid --review-auth-id may extend it")
            command.add_argument("--require-coverage", action="store_true", help="Fail closed unless critic reviewed_files covers all changed files (the default; kept for compatibility)")
            command.add_argument("--enforce-opposite-vendor", action="store_true", help="Refuse same-vendor or unknown-provider critics (the default; kept for compatibility)")
            command.add_argument("--allow-same-vendor", action="store_true", help="Opt out of the opposite-vendor rule (recorded on the receipt; ignored when the project config demands it)")
            command.add_argument("--no-require-coverage", dest="skip_coverage", action="store_true", help="Opt out of the review coverage rule (recorded on the receipt; ignored when the project config demands it)")
            command.add_argument("--timeout", type=_positive_interval, default=None, help="Critic timeout in seconds (default 300; 600 with --full-diff)")
            command.add_argument("--dry-run", action="store_true", help="Print review plan without invoking critic CLI")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "accept":
            command.add_argument("task_id", help="Task identifier")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--reason", required=True, help="Named checks supporting acceptance (at least 8 characters)")
            command.add_argument("--allow-unverified", action="store_true")
            command.add_argument("--actor", help="Who grants the waiver (default: planner)")
            command.add_argument("--expires-at", help="ISO 8601 time after which the waiver no longer admits the task")
            command.add_argument("--receipt-out", type=lambda value: Path(value).expanduser())
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser())
            command.add_argument("--json", action="store_true")
        elif name == "reopen":
            command.add_argument("task_id", help="Task ID to reopen from archived")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--to", dest="to_state", choices=("running", "ready_to_merge", "needs_you"), default="ready_to_merge", help="Target active state (default: ready_to_merge)")
            command.add_argument("--pane-id", help="Optional live Herdr pane ID to re-attach")
            command.add_argument("--source", default="reopen:cli", help="Audit source tag")
            command.add_argument("--reason", required=True, help="Explicit audit reason recorded in task_events")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "hold":
            command.add_argument("task_id", help="Task ID to mark held")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--reason", required=True, help="Why this task is held (e.g. waiting on upstream merge)")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "unhold":
            command.add_argument("task_id", help="Held task ID to release")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--to", dest="to_state", choices=("ready_to_merge", "running", "needs_you"), default="ready_to_merge")
            command.add_argument("--reason", default="released from hold", help="Audit reason")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name in ("dismiss", "clear"):
            command.add_argument("task_id", nargs="?", help="Task ID to clear (or pass --all / 'all')")
            command.add_argument("--all", action="store_true", dest="dismiss_all", help="Clear all failed/ready/needs_you items")
            command.add_argument("--project", help="Optional project filter")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "clean":
            command.add_argument("task_id", nargs="?", help="Task identifier to remove and archive (omit when using --merged)")
            command.add_argument("--merged", action="store_true", help="Sweep and archive all verified-merged, clean, non-running managed tasks")
            command.add_argument("--project", help="Project name when needed to disambiguate or filter --merged")
            command.add_argument("--into", help="Verify merge ancestry against this git ref instead of the task base_ref (e.g. origin/wave/r1.2)")
            command.add_argument("--force", action="store_true", help="Remove even if dirty or unmerged")
            command.add_argument("--keep-branch", action="store_true", help="Do not delete the task git branch")
            command.add_argument("--keep-pane", action="store_true", help="Do not send /exit to the task's executor pool pane")
            command.add_argument("--dry-run", action="store_true", help="Preview worktree/branch cleanup without removing anything")
            command.add_argument("--delete-remote", action="store_true", help="Also delete the branch on origin after strict merge/tag proof (protected branches are never deleted, even with --force)")
            command.add_argument("--check-missing", action="store_true", help="Read-only: list non-archived tasks whose local branch no longer exists")
            command.add_argument("--prune-missing", action="store_true", help="Archive tasks whose branch is gone locally and on origin (supports --dry-run and --project)")
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config path override (pool tab/session used to release the pane)")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "list":
            command.add_argument("--project", help="Filter by project")
            command.add_argument("--all", dest="include_archived", action="store_true", help="Include archived tasks")
            command.add_argument("--all-profiles", dest="all_profiles", action="store_true", help="Read tasks from every workspace profile (read-only), labelled by profile")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "tokens":
            command.add_argument("--since", type=_since_date, help="Filter from YYYY-MM-DD")
            command.add_argument("--project", help="Filter by project")
            command.add_argument("--no-sync", action="store_true", help="Skip scanning JSONL files before reporting")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "bulk-read":
            command.add_argument("--question", required=True, help="Question to answer across the target files")
            command.add_argument("--paths", nargs="+", required=True, type=lambda value: Path(value).expanduser(), help="Files to read")
            command.add_argument("--harness", choices=("claude", "codex", "gemini", "agy"), help="Worker harness override (default from config)")
            command.add_argument("--model", help="Cheap worker model override")
            command.add_argument("--timeout", type=_positive_interval, default=60.0)
            command.add_argument("--project", help="Optional project attribution")
            command.add_argument("--task-id", help="Optional task attribution")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "exec":
            command.add_argument("--log-out", type=lambda value: Path(value).expanduser(), help="File path for full redacted output")
            command.add_argument("--max-lines", type=int, default=10, help="Max summary lines printed to stdout (default: 10)")
            command.add_argument("--cwd", type=lambda value: Path(value).expanduser(), help="Working directory for the command")
            command.add_argument("--timeout", type=_positive_interval, default=300.0)
            command.add_argument("--json", action="store_true", help="Print JSON summary")
            command.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to execute (prefix with --)")
        elif name == "lock":
            command.add_argument("--slot", required=True, help="Verify slot name shared by contending runs")
            command.add_argument("--timeout", type=_positive_interval, default=None, help="Seconds to wait for the slot (default: wait without limit)")
            command.add_argument("--json", action="store_true", help="Print a JSON result line to stderr after the command ends")
            command.add_argument("--load-threshold", type=_positive_float_arg, default=None,
                                 help="Scale pytest-xdist workers down when the 1-minute load average exceeds this value")
            command.add_argument("--load-workers", type=_positive_int_arg, default=None,
                                 help="Worker cap used when --load-threshold is exceeded (default: 4)")
            command.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to run (prefix with --)")
        elif name == "shunt-guard":
            command.add_argument("--min-lines", type=int, help="Override shunt min_lines threshold")
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config file override")
            command.add_argument("--json", action="store_true", help="Print JSON decision")
        elif name == "route":
            command.add_argument("--project", help="Project name")
            command.add_argument("--tier", type=int, choices=(1, 2, 3), help="Risk tier (1, 2, or 3)")
            command.add_argument("--packet", type=lambda value: Path(value).expanduser(), help="Packet or prompt file for deterministic complexity scoring")
            command.add_argument("--repo", type=lambda value: Path(value).expanduser(), help="Optional repository root for file LOC checks")
            command.add_argument("--domain", help="Optional explicit domain override")
            command.add_argument("--profile", choices=VALID_MODEL_PROFILES, help="Optional portable profile override")
            command.add_argument("--ignore-override", action="store_true", default=False, help="Bypass the active 'pitloop use' override for this command")
            command.add_argument("--include-legacy", action="store_true", help="Include pre-parity legacy dispatch logs")
            command.add_argument("--min-parity-runs", type=int, default=5, help="Per-lane parity exploration floor (default: 5)")
            command.add_argument("--lanes", help="Comma-separated candidate harness lanes (e.g. claude,codex,agy)")
            command.add_argument("--with-skills", action="store_true", help="Also match relevant universal skills for the packet")
            command.add_argument("--global-skills", type=lambda value: Path(value).expanduser(), help="Override global skills dir when --with-skills is set")
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config file override")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "delegate-route":
            command.add_argument("--class", dest="task_class", required=True, choices=VALID_DELEGATION_CLASSES, help="Planner delegation class")
            command.add_argument("--harness", default="claude", help="Active or target harness (claude, codex, agy, gemini, or custom)")
            command.add_argument("--files", type=int, help="Optional number of files in scope")
            command.add_argument("--max-loc", type=int, help="Optional max line count among target files")
            command.add_argument("--project", help="Optional project name for telemetry")
            command.add_argument("--parent-harness", default="claude", help="Parent planner harness recording the delegation")
            command.add_argument("--record", action="store_true", help="Record delegation decision in SQLite delegation_events")
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config file override")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "delegate-run":
            command.add_argument("--model", help="Optional worker model alias or canonical ID")
            command.add_argument("--class", dest="task_class", required=True, choices=VALID_DELEGATION_CLASSES, help="Planner delegation class")
            command.add_argument("--prompt", required=True, help="Read-only prompt for the delegated worker")
            command.add_argument("--harness", default=None, help="Preferred harness override (claude, codex, agy, gemini)")
            command.add_argument("--cwd", type=lambda value: Path(value).expanduser(), help="Working directory for the delegated worker")
            command.add_argument("--files", type=int, help="Optional number of files in scope")
            command.add_argument("--max-loc", type=int, help="Optional max line count among target files")
            command.add_argument("--output-dir", type=lambda value: Path(value).expanduser(), help="Directory for full worker output artifacts")
            command.add_argument("--max-inline-chars", type=int, default=1800, help="Max inline characters returned before compacting to disk")
            command.add_argument("--timeout", type=_positive_interval, default=120.0, help="Worker timeout in seconds")
            command.add_argument("--dry-run", action="store_true", help="Resolve model and command without executing")
            command.add_argument("--record", action="store_true", default=True, help="Record delegation event and token savings in SQLite (enabled by default)")
            command.add_argument("--no-record", dest="record", action="store_false", help="Skip recording delegation event to SQLite")
            command.add_argument("--parent-harness", default="claude", help="Parent planner harness recording the delegation")
            command.add_argument("--project", help="Optional project name for telemetry")
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config file override")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "skill-match":
            command.add_argument("--task", required=True, help="Task description or prompt to match skills against")
            command.add_argument("--cwd", type=lambda value: Path(value).expanduser(), help="Active working directory for repo/tree skill discovery")
            command.add_argument("--global-skills", type=lambda value: Path(value).expanduser(), help="Optional override for global ~/.agents/skills directory")
            command.add_argument("--top-k", type=int, default=2, help="Max skills to return (default: 2)")
            command.add_argument("--min-score", type=float, default=0.20, help="Minimum match score threshold (default: 0.20)")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "models":
            command.add_argument("--discover", action="store_true", help="Inspect installed CLI model settings")
            command.add_argument("--write-cache", action="store_true", help="Cache discovered model settings")
            command.add_argument("--init", action="store_true", help="Write starter hot-swappable models.toml")
            command.add_argument("--overwrite", action="store_true", help="Overwrite existing models.toml when --init is used")
            command.add_argument("--path", dest="models_path", type=lambda value: Path(value).expanduser(), help="models.toml path override")
            command.add_argument("--include-bundled-manifests", action="store_true", help="Also list bundled TOML harness manifests (aider, opencode, goose, ollama)")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "harnesses":
            command.add_argument("--include-bundled", action="store_true", help="Include bundled TOML harness manifests (aider, opencode, goose, ollama)")
            command.add_argument("--manifest-dir", dest="manifest_dir", action="append", type=lambda value: Path(value).expanduser(), help="Extra directory of harness TOML manifests (repeatable)")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "audit-rules":
            command.add_argument("--min-samples", type=int, default=5, help="Minimum samples before pruning check")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "config":
            command.add_argument("--init", action="store_true", help="Write default config file")
            command.add_argument("--overwrite", action="store_true", help="Overwrite existing config when --init is used")
            command.add_argument("--path", dest="config_path", type=lambda value: Path(value).expanduser(), help="Config path override")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "tell":
            command.add_argument("task_id", help="Task identifier")
            command.add_argument("message", help="Prompt or reply to send into the worker pane")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--wait", action="store_true", help="Wait until agent finishes or blocks")
            command.add_argument("--timeout", type=_positive_interval, default=30.0)
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "logs":
            command.add_argument("task_id", help="Task identifier")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--lines", type=int, default=40, help="Number of recent terminal lines")
            command.add_argument("--source", choices=("recent", "visible", "recent-unwrapped", "detection"), default="recent")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "diagnostics":
            command.add_argument("--limit", type=int, default=25, help="Max recent events to show")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "container-reap":
            command.add_argument("--dry-run", action="store_true", help="Inspect stale OCX containers without removing")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "cooldown":
            cooldown_sub = command.add_subparsers(dest="cooldown_action", required=True)

            c_mark = cooldown_sub.add_parser("mark", help="Mark a tool's provider family as out of quota (benches every tool sharing it)")
            _add_paths(c_mark, inherited=True)
            c_mark.add_argument("tool", help="Registered tool (harness) name")
            c_mark.add_argument("--ttl", default=None, help="How long the mark lasts: Nm, Nh, Nd, or positive seconds (default: defaults.failover_cooldown_sec)")
            c_mark.add_argument("--reason", default=None, help="Reason recorded with the mark (default: manual_mark)")
            c_mark.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config file override")
            c_mark.add_argument("--json", action="store_true", help="Print JSON")

            c_clear = cooldown_sub.add_parser("clear", help="Clear the mark for a tool's provider family, or every mark with --all")
            _add_paths(c_clear, inherited=True)
            c_clear.add_argument("tool", nargs="?", default=None, help="Registered tool (harness) name or an active family key")
            c_clear.add_argument("--all", action="store_true", help="Clear every active cooldown")
            c_clear.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config file override")
            c_clear.add_argument("--json", action="store_true", help="Print JSON")

            c_status = cooldown_sub.add_parser("status", help="List active cooldowns and the tools each one benches")
            _add_paths(c_status, inherited=True)
            c_status.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config file override")
            c_status.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "budget-check":
            command.add_argument("task_id", help="Task identifier")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config path override")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "trace":
            command.add_argument("task_id", help="Task identifier")
            command.add_argument("--project", help="Project name when needed to disambiguate")
            command.add_argument("--export-jsonl", type=lambda value: Path(value).expanduser(), help="Append OTLP v1 JSON trace to file")
            command.add_argument("--otlp-endpoint", help="POST OTLP v1 JSON trace to HTTP collector URL")
            command.add_argument("--json", action="store_true", help="Print OTLP v1 JSON payload")
        elif name == "insights":
            command.add_argument("--record", type=json.loads, action="append", default=[],
                                 help="Append a measurement event as JSON (requires --project)")
            command.add_argument("--since", default="7d", help="Lookback as Nd or YYYY-MM-DD (default: 7d)")
            command.add_argument("--project", help="Filter to one project")
            command.add_argument("--prune", action="store_true", help="Maintain lessons and show cleanup audit")
            command.add_argument("--no-sync", action="store_true", help="Skip incremental token log sync")
            command.add_argument("--scan-regressions", type=lambda v: Path(v).expanduser(), help="Repository to scan for post-merge fixes")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "decision":
            command.add_argument("action", choices=("record", "escalate", "resolve", "undo"), help="Decision action")
            command.add_argument("pos_id", nargs="?", type=int, help="Optional positional decision ID for resolve/undo")
            command.add_argument("--id", dest="decision_id", type=int, help="Decision ID for resolve/undo")
            command.add_argument("--actor", default=None, help="Actor recording the decision")
            command.add_argument("--tier", choices=("tier_a", "tier_b"), default="tier_b", help="Tier for autonomous ruling")
            command.add_argument("--category", default="engineering", help="Decision category")
            command.add_argument("--project", help="Optional project name")
            command.add_argument("--task-id", help="Optional task ID")
            command.add_argument("--summary", help="Concise 1-line summary")
            command.add_argument("--undo", dest="undo_cmd", help="Mandatory 1-line undo command for Tier A/B")
            command.add_argument("--option-a", help="Option A for Tier C escalation")
            command.add_argument("--option-b", help="Option B for Tier C escalation")
            command.add_argument("--recommended", default="A", help="Recommended option for Tier C")
            command.add_argument("--choice", help="Chosen option for resolve")
            command.add_argument("--rationale", default="", help="Optional short rationale")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "catchup":
            command.add_argument("--since-hours", type=float, default=12.0, help="Lookback window in hours (default: 12)")
            command.add_argument("--workspace-root", type=lambda v: Path(v).expanduser(), help="Optional workspace root for architecture sync check")
            command.add_argument("--north-star", type=lambda v: Path(v).expanduser(), help="Optional North Star markdown path")
            command.add_argument("--visual", type=lambda v: Path(v).expanduser(), help="Write executive HTML catch-up page to path")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "arch-check":
            command.add_argument("workspace_root", nargs="?", default=".", type=lambda v: Path(v).expanduser(), help="Workspace root directory")
            command.add_argument("--north-star", type=lambda v: Path(v).expanduser(), help="North Star file override")
            command.add_argument("--max-lag-days", type=int, default=3, help="Max git-ahead-of-STATUS days before flagging (default: 3)")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "autofix":
            command.add_argument("task_id", help="Task identifier")
            command.add_argument("--project", help="Optional project disambiguator")
            command.add_argument("--max-rounds", type=int, default=MAX_AUTO_ROUNDS, help="Max repair rounds before escalating (hard cap: 2)")
            command.add_argument("--override", dest="override_reason", help="Audited override reason for >2 repair passes")
            command.add_argument("--restricted", action="store_true", help="Force symmetric secret scrub + offline package env during repair")
            command.add_argument("--timeout", type=_positive_interval, default=300.0, help="Per-repair timeout in seconds")
            command.add_argument("--config-path", type=lambda v: Path(v).expanduser(), help="Config path override")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "graph":
            command.add_argument("action", choices=("validate", "plan"), help="Validate or plan wave DAG")
            command.add_argument("spec_file", type=lambda v: Path(v).expanduser(), help="Path to wave JSON spec")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "queue":
            command.add_argument("wave_branch", help="Target wave integration branch (e.g. wave/s37)")
            command.add_argument("--repo", required=True, type=lambda v: Path(v).expanduser(), help="Repository root")
            command.add_argument("--base", default="main", help="Base ref for wave branch (default: main)")
            command.add_argument("--tasks", required=True, help="Comma-separated ordered task IDs to merge")
            command.add_argument("--reset", action="store_true", help="Reset existing wave branch back to --base before merging")
            command.add_argument("--project", help="Optional project filter")
            command.add_argument("--timeout", type=_positive_interval, default=None, help="Per-check timeout in seconds (default: max(180, projects.<name>.verify_timeout_sec))")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "harness-sync":
            command.add_argument("--harnesses", default="claude,codex,agy,gemini", help="Comma-separated target harnesses")
            command.add_argument("--home-dir", type=lambda v: Path(v).expanduser(), help="Override home directory")
            command.add_argument("--agents-dir", type=lambda v: Path(v).expanduser(), help="Override canonical ~/.agents directory")
            command.add_argument("--dry-run", action="store_true", help="Report planned config updates without writing files")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "doctor":
            command.add_argument("--headless", action="store_true", help="Exit successfully when core headless checks pass, regardless of optional integrations")
            command.add_argument("--harnesses", default=_DOCTOR_DEFAULT_HARNESSES, help="Comma-separated harnesses to audit (workspace audit checks installed harnesses unless this differs from the default)")
            command.add_argument("--home-dir", type=lambda v: Path(v).expanduser(), help="Override home directory")
            command.add_argument("--agents-dir", type=lambda v: Path(v).expanduser(), help="Override canonical ~/.agents directory")
            command.add_argument("--live-mcp", action="store_true", help="Send live JSON-RPC initialize probes to configured MCP servers")
            command.add_argument("--check-workspace", action="store_true", help="Dry-run audit of stale git locks, orphaned worktrees, and drifted hooks")
            command.add_argument("--fix", action="store_true", help="Apply safe workspace repairs (stale locks, orphaned worktrees, drifted hooks)")
            command.add_argument("--repo", action="append", default=None, type=lambda v: Path(v).expanduser(), help="Repository to audit (repeatable; default: current directory)")
            command.add_argument("--stale-lock-sec", type=float, default=300.0, help="Minimum lock age in seconds before it counts as stale (default: 300)")
            command.add_argument("--no-hook-repair", action="store_true", help="Skip drifted-hook audit and repair")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "outcomes":
            command.add_argument("--project", help="Filter outcomes to one project")
            command.add_argument("--evidence-report", action="store_true",
                                 help="Print the honest evidence report; figures the ledger does not record stay 'unknown'")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "calibrate":
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config file override")
            command.add_argument("--project", help="Filter calibration to one project")
            command.add_argument("--routing", action="store_true", help="Calibrate per-repo routing from verified outcomes instead of critic kappa")
            command.add_argument("--tier", type=int, choices=(1, 2, 3), default=None, help="With --routing: restrict to one tier")
            command.add_argument("--min-runs", type=int, default=3, help="With --routing: minimum runs per harness before recommending (default: 3)")
            command.add_argument("--apply", action="store_true", help="With --routing: write confident recommendations to config.json (default: dry-run)")
            command.add_argument("--config", type=lambda value: Path(value).expanduser(), default=None, help="With --routing: config.json to update (default: active profile config)")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "eval":
            command.add_argument("--config-path", type=lambda value: Path(value).expanduser(), help="Config file override")
            command.add_argument("suite_file", nargs="?", type=lambda v: Path(v).expanduser(), help="Optional JSON benchmark suite file")
            command.add_argument("--harnesses", default="claude,codex,agy", help="Comma-separated harnesses to score")
            command.add_argument("--project", help="Optional project filter")
            command.add_argument("--tier", type=int, choices=(1, 2, 3), help="Optional tier filter")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "goal":
            goal_sub = command.add_subparsers(dest="goal_action", required=True)

            g_create = goal_sub.add_parser("create", help="Create a new goal")
            _add_paths(g_create, inherited=True)
            g_create.add_argument("goal_id", help="Goal slug (matching ^[a-zA-Z0-9._-]+$)")
            g_create_source = g_create.add_mutually_exclusive_group(required=True)
            g_create_source.add_argument("--title", help="Human-readable goal title")
            g_create_source.add_argument("--from-file", dest="from_file", type=lambda v: Path(v).expanduser(), help="goal.toml to register as this goal's locked contract")
            g_create.add_argument("--project", help="Optional project name")
            g_create.add_argument("--wave", dest="wave_branch", help="Optional wave integration branch")
            g_create.add_argument("--planned", dest="planned_sessions", type=int, default=0, help="Planned session count")
            g_create.add_argument("--owner", dest="owner_planner", help="Optional owning planner name")
            g_create.add_argument("--json", action="store_true", help="Print JSON")

            g_update = goal_sub.add_parser("update", help="Update goal metadata or status")
            _add_paths(g_update, inherited=True)
            g_update.add_argument("goal_id", help="Existing goal ID")
            g_update.add_argument("--from-file", dest="from_file", type=lambda v: Path(v).expanduser(), help="goal.toml that replaces this goal's locked contract")
            g_update.add_argument("--title", help="Updated title")
            g_update.add_argument("--project", help="Updated project name")
            g_update.add_argument("--wave", dest="wave_branch", help="Updated wave integration branch")
            g_update.add_argument("--planned", dest="planned_sessions", type=int, default=None, help="Updated planned session count")
            g_update.add_argument("--status", choices=VALID_GOAL_STATUSES, help="Updated status (active|done|paused)")
            g_update.add_argument("--owner", dest="owner_planner", help="Updated owning planner name")
            g_update.add_argument("--json", action="store_true", help="Print JSON")

            g_link = goal_sub.add_parser("link", help="Link an existing task to a goal")
            _add_paths(g_link, inherited=True)
            g_link.add_argument("goal_id", help="Target goal ID")
            g_link.add_argument("task_id", help="Existing task ID to link")
            g_link.add_argument("--project", help="Project name when needed to disambiguate")
            g_link.add_argument("--merged", action="store_true", help="Mark task as merged on this goal")
            g_link.add_argument("--json", action="store_true", help="Print JSON")

            g_list = goal_sub.add_parser("list", help="List goals with rollup progress")
            _add_paths(g_list, inherited=True)
            g_list.add_argument("--all", dest="include_done", action="store_true", help="Include done goals")
            g_list.add_argument("--json", action="store_true", help="Print JSON")

            g_status = goal_sub.add_parser("status", help="Show rollup status for one goal or all active goals")
            _add_paths(g_status, inherited=True)
            g_status.add_argument("goal_id", nargs="?", help="Optional goal ID for detailed status")
            g_status.add_argument("--json", action="store_true", help="Print JSON")

            for control_action, control_help in (
                ("stop", "Durably stop new launches for a goal and halt its live loop (other live workers keep running)"),
                ("resume", "Re-enable explicit launches for a stopped goal (launches nothing)"),
            ):
                g_control = goal_sub.add_parser(control_action, help=control_help)
                _add_paths(g_control, inherited=True)
                g_control.add_argument("goal_id", help="Existing goal ID")
                g_control.add_argument("--reason", help="Why the goal execution control changed")
                g_control.add_argument("--actor", help="Who changed it (default: cli)")
                g_control.add_argument("--json", action="store_true", help="Print JSON")

            g_watch = goal_sub.add_parser(
                "watch", help="Watch one goal without model calls; exit 0 quiet, 3 action needed, 1 error",
                description="Watch one goal without model calls. Stops the goal when agents spend reaches its cap. "
                            "Exit codes: 0 quiet until --max-seconds, 3 action needed, 1 configuration or input error.",
            )
            g_watch.__class__ = _ExitOneParser
            _add_paths(g_watch, inherited=True)
            g_watch.add_argument("goal_id", help="Existing goal ID")
            g_watch.add_argument("--interval-sec", type=float, default=30.0, help="Seconds between polls (default: 30)")
            g_watch.add_argument("--max-seconds", type=float, help="Exit 0 after this long without a reason to act")
            g_watch.add_argument("--sync-interval-sec", type=float, default=0.0, help="Minimum seconds between token log syncs (default: every poll)")
            g_watch.add_argument("--agents-cap-usd", type=float, help="Override the goal's agents spend cap")
            g_watch.add_argument("--driver-cap-usd", type=float, help="Override the goal's driver spend cap")
            g_watch.add_argument("--wall-clock-hours", type=float, help="Override the goal's time limit")
            g_watch.add_argument("--agent-session", action="append", default=[], metavar="ID", help="Session ID counted as agents spend (repeatable)")
            g_watch.add_argument("--driver-session", action="append", default=[], metavar="ID", help="Session ID counted as driver spend (repeatable)")
            g_watch.add_argument("--start", help="Count spend and time from this ISO timestamp or epoch")
            g_watch.add_argument("--planner-pane", help="Planner pane ID to observe")
            g_watch.add_argument("--planner-session", help="Herdr session name of the planner pane")
            g_watch.add_argument("--memo-file", type=lambda v: Path(v).expanduser(), help="JSON file that keeps once-only alerts from repeating across runs")
            g_watch.add_argument("--config-path", type=lambda v: Path(v).expanduser(), help="Config file override (custom harnesses)")
            g_watch.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "profile":
            profile_sub = command.add_subparsers(dest="profile_action", required=True)

            p_init = profile_sub.add_parser("init", help="Validate and apply (or dry-run) a portable profile directory")
            p_init.add_argument("profile_dir_pos", nargs="?", metavar="DIR", type=lambda v: Path(v).expanduser(), help="Source profile directory (same as --from)")
            p_init.add_argument("--from", dest="profile_dir", type=lambda v: Path(v).expanduser(), help="Source profile directory")
            p_init.add_argument("--home", dest="home_dir", type=lambda v: Path(v).expanduser(), help="Target home directory override")
            p_init.add_argument("--apply", action="store_true", help="Apply profile changes (default is dry-run)")
            p_init.add_argument("--dry-run", action="store_true", help="Preview source creation and runtime installation without writes")
            p_init.add_argument("--force", action="store_true", help="Replace existing preset source files, including profile.toml")
            p_init.add_argument("--preset", choices=("solo", "team", "fleet"), default=None, help="Bootstrap profile.toml and starter templates on --apply; templates do not configure runtime")
            p_init.add_argument("--runtime", choices=("tmux", "herdr", "headless"), default=None, help="Runtime for the preset topology (requires --preset)")
            p_init.add_argument("--rollover-hooks", dest="rollover_hooks", action="store_true", default=None, help="Write the starter Claude rollover hook template (default with --preset)")
            p_init.add_argument("--no-rollover-hooks", dest="no_rollover_hooks", action="store_true", default=False, help="Skip the starter Claude rollover hook template")
            p_init.add_argument("--json", action="store_true", help="Print JSON")

            p_presets = profile_sub.add_parser("presets", help="List community topology presets (solo, team, fleet)")
            p_presets.add_argument("--json", action="store_true", help="Print JSON")

            p_sync = profile_sub.add_parser("sync", help="Re-sync installed profile from its recorded source (dry-run by default)")
            p_sync.add_argument("--home", dest="home_dir", type=lambda v: Path(v).expanduser(), help="Target home directory override")
            p_sync.add_argument("--apply", action="store_true", help="Apply profile changes (default is dry-run)")
            p_sync.add_argument("--json", action="store_true", help="Print JSON")

            p_eject = profile_sub.add_parser("eject", help="Restore pre-existing files from backups and remove profile-created files")
            p_eject.add_argument("--home", dest="home_dir", type=lambda v: Path(v).expanduser(), help="Target home directory override")
            p_eject.add_argument("--json", action="store_true", help="Print JSON")

            p_status = profile_sub.add_parser("status", help="Inspect installed profile source, managed paths, drift, and backups")
            p_status.add_argument("--home", dest="home_dir", type=lambda v: Path(v).expanduser(), help="Target home directory override")
            p_status.add_argument("--json", action="store_true", help="Print JSON")

            p_add = profile_sub.add_parser("add", help="Register a directory-selected workspace profile with its own config, models, override, and database")
            p_add.add_argument("name", help="Profile name (a-z, 0-9, '_' or '-', up to 32 chars)")
            p_add.add_argument("--match", dest="match_paths", action="append", default=[], metavar="PATH", help="Directory tree that selects this profile (repeatable)")
            p_add.add_argument("--default", dest="make_default", action="store_true", help="Use this profile when no path matches")
            p_add.add_argument("--enforce-opposite-vendor", dest="profile_enforce_opposite_vendor", action="store_true", help="Refuse same-vendor reviewers in this profile")
            p_add.add_argument("--review-caps", dest="review_caps", metavar="1:0,2:1,3:2", help="Review round cap per tier")
            p_add.add_argument("--disable-mcp", action="store_true", help="Reject every MCP tool call in this profile")
            p_add.add_argument("--require-mcp-guards", action="store_true", help="Require allowed_paths and acceptance_cmd on pitloop_dispatch")
            p_add.add_argument("--disable-hooks", action="store_true", help="Turn all universal hooks off in this profile")
            p_add.add_argument("--db-path", dest="profile_db_path", type=lambda v: Path(v).expanduser(), help="Custom database path for this profile")
            p_add.add_argument("--json", action="store_true", help="Print JSON")

            p_list = profile_sub.add_parser("list", help="List registered workspace profiles")
            p_list.add_argument("--json", action="store_true", help="Print JSON")

            p_which = profile_sub.add_parser("which", help="Show which workspace profile applies to a path (default: current directory)")
            p_which.add_argument("path", nargs="?", help="Path to resolve")
            p_which.add_argument("--json", action="store_true", help="Print JSON")

            p_remove = profile_sub.add_parser("remove", help="Unregister a workspace profile (files are kept unless --purge)")
            p_remove.add_argument("name", help="Profile name")
            p_remove.add_argument("--purge", action="store_true", help="Also delete the profile's config, data, and cache files")
            p_remove.add_argument("--json", action="store_true", help="Print JSON")

            p_migrate = profile_sub.add_parser(
                "migrate",
                help="Preview (default, read-only) or apply a single-profile migration of the legacy OCX store into a Pitloop profile",
            )
            p_migrate.add_argument("--profile", dest="migrate_source", default=None, metavar="NAME",
                                   help="Source store: 'ocx' (legacy OCX store, the default) or a registered profile name")
            p_migrate.add_argument("--target-profile", dest="target_profile", default=None, metavar="NAME",
                                   help="Destination Pitloop profile (default: 'default'); must not exist yet")
            migrate_mode = p_migrate.add_mutually_exclusive_group()
            migrate_mode.add_argument("--preview", action="store_true", help="Report the plan without writing anything (default)")
            migrate_mode.add_argument("--apply", action="store_true", help="Back up, stage, verify parity, and switch one profile")
            migrate_mode.add_argument("--resume", action="store_true",
                                      help="Finish an interrupted migration from its sealed restore manifest (a completed one is a no-op)")
            migrate_mode.add_argument("--rollback", action="store_true",
                                      help="Undo a migration from its verified backup; refused when the profile holds newer work")
            p_migrate.add_argument("--manifest", dest="migrate_manifest", type=lambda v: Path(v).expanduser(), default=None,
                                   metavar="PATH", help="With --resume or --rollback: the restore manifest (default: found from the retired store)")
            p_migrate.add_argument("--home", dest="home_dir", type=lambda v: Path(v).expanduser(), help="Home directory to migrate (default: current user)")
            p_migrate.add_argument("--json", action="store_true", help="Print JSON only on stdout")
        elif name == "loop":
            loop_sub = command.add_subparsers(dest="loop_action", required=True)

            l_start = loop_sub.add_parser("start", help="Validate a goal.toml envelope (and preview with --dry-run)")
            _add_paths(l_start, inherited=True)
            l_start.add_argument("--goal", dest="goal_file", required=True, type=lambda v: Path(v).expanduser(), help="Path to goal.toml envelope")
            l_start.add_argument("--spend", dest="spend_cap_usd", type=float, default=None, help="Required spend cap in USD (overrides goal.toml)")
            l_start.add_argument("--hours", dest="wall_clock_hours", type=float, default=None, help="Wall-clock cap in hours (default: 6)")
            l_start.add_argument("--hook", "--hook-paths", dest="hook_paths", action="append", default=[], type=lambda v: Path(v).expanduser(), help="Hook file to pin into hook_set_hash (repeatable; --hook-paths is an alias)")
            l_start.add_argument("--failover", dest="failover", default=None, help="Comma-separated failover executor chain used on quota errors (e.g. tool-b,tool-c)")
            l_start.add_argument("--max-session-pct", dest="max_session_pct", type=float, default=None, help="Stop dispatching to a vendor at this session (5h) quota percent; fails over proactively (0-100]")
            l_start.add_argument("--max-weekly-pct", dest="max_weekly_pct", type=float, default=None, help="Stop dispatching to a vendor at this weekly (7d) quota percent; fails over proactively (0-100]")
            l_start.add_argument("--allow-override", dest="allow_override", action="store_true", help="Let CLI flags loosen a locked goal contract; recorded on the loop run")
            l_start.add_argument("--watchdog-sec", dest="watchdog_sec", type=float, default=None, help="Worker heartbeat watchdog in seconds (0 disables)")
            l_start_mode = l_start.add_mutually_exclusive_group()
            l_start_mode.add_argument("--dry-run", action="store_true", help="Validate envelope and print resolved plan without executing workers")
            l_start_mode.add_argument("--execute", action="store_true", help="Run the unattended loop: execute tasks, verify, review, and merge onto the wave/* branch (never main)")
            l_start.add_argument("--json", action="store_true", help="Print JSON")

            l_status = loop_sub.add_parser("status", help="Show unattended loop runs and breaker states")
            _add_paths(l_status, inherited=True)
            l_status.add_argument("run_id", nargs="?", help="Optional loop run ID")
            l_status.add_argument("--json", action="store_true", help="Print JSON")

            l_stop = loop_sub.add_parser("stop", help="Request clean stop for an active loop run")
            _add_paths(l_stop, inherited=True)
            l_stop.add_argument("run_id", help="Loop run ID to stop")
            l_stop.add_argument("--reason", default="manual_stop", help="Stop reason recorded in ledger")
            l_stop.add_argument("--json", action="store_true", help="Print JSON")

            l_answer = loop_sub.add_parser("answer", help="Answer one pending loop question as its planner")
            _add_paths(l_answer, inherited=True)
            l_answer.add_argument("question_id", help="Question ID (see: pitloop loop questions --pending)")
            l_answer.add_argument("answer_text", help="The ruling, as one quoted argument")
            l_answer.add_argument("--actor", default=None, help="Required: your planner name; must match the question's recipient")
            l_answer.add_argument("--override-actor", dest="override_actor", action="store_true", help="Answer a question addressed to another planner; recorded in the provenance")
            l_answer.add_argument("--json", action="store_true", help="Print JSON")

            l_repair = loop_sub.add_parser("repair", help="Answer one pending goal_repair question with a repair spec")
            _add_paths(l_repair, inherited=True)
            l_repair.add_argument("question_id", help="Question ID (see: pitloop loop questions --pending)")
            l_repair.add_argument("--from-file", dest="from_file", required=True, type=lambda v: Path(v).expanduser(), metavar="SPEC_JSON", help="JSON object: goal, allowed_paths, acceptance_cmd; optional: fast_acceptance_cmd, executor, tier")
            l_repair.add_argument("--actor", default=None, help="Required: your planner name; must match the question's recipient")
            l_repair.add_argument("--override-actor", dest="override_actor", action="store_true", help="Answer a question addressed to another planner; recorded in the provenance")
            l_repair.add_argument("--json", action="store_true", help="Print JSON")

            l_questions = loop_sub.add_parser("questions", help="List loop questions and their answers")
            _add_paths(l_questions, inherited=True)
            l_questions.add_argument("--goal", dest="goal_id", default=None, metavar="GOAL_ID", help="Only this goal")
            l_questions.add_argument("--run", dest="run_id", default=None, metavar="RUN_ID", help="Only this loop run")
            l_questions.add_argument("--task", dest="task_id", default=None, metavar="TASK_ID", help="Only this task")
            l_questions_status = l_questions.add_mutually_exclusive_group()
            l_questions_status.add_argument("--status", choices=QUESTION_STATUSES, default=None, help="Only this status")
            l_questions_status.add_argument("--pending", dest="status", action="store_const", const="pending", help="Same as --status pending")
            l_questions.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "inbox":
            _add_inbox_parsers(command)
        elif name == "quota":
            command.add_argument("--provider", default=None, help="CodexBar provider or executor alias (e.g. claude, codex)")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "learn":
            command.add_argument("--list", action="store_true", help="List stored lessons without changing them")
            command.add_argument("--status", choices=("all", "proposed", "approved", "dismissed", "retired"), default="all", help="Filter --list by lesson status")
            command.add_argument("--path-glob", help="Set path scope on --approve; empty clears it")
            command.add_argument("--mine", action="store_true", help="Mine repeated review blockers (>=2 tasks) into proposals")
            command.add_argument("--min-occurrences", type=int, default=2, help="Minimum distinct tasks before proposing a lesson (default: 2)")
            command.add_argument("--match", action="store_true", help="Retrieve <=3 approved JIT lessons for a repo/paths/domain")
            command.add_argument("--repo", help="Repository/project name for JIT lesson matching")
            command.add_argument("--paths", action="append", default=[], help="Changed file path for JIT lesson matching (repeatable)")
            command.add_argument("--domain", help="Task domain hint for JIT lesson matching")
            command.add_argument("--top-k", type=int, default=3, help="Max JIT lessons returned (capped at 3)")
            command.add_argument("--approve", type=int, help="Approve a proposed lesson ID")
            command.add_argument("--priority", type=int, help="Human ranking priority on --approve")
            command.add_argument("--tier", choices=LESSON_TIERS, default="aging", help="Lesson decay tier on --approve")
            command.add_argument("--kind", choices=LESSON_KINDS, help="Override escalation-ladder kind on --approve")
            command.add_argument("--summary", help="Override summary wording on --approve")
            command.add_argument("--dismiss", type=int, help="Dismiss a lesson ID permanently")
            command.add_argument("--prune", action="store_true", help="List stale zero-catch checks, unused rules, and due prose rules (dry-run unless --apply)")
            command.add_argument("--days", type=int, default=60, help="Idle days before a lesson counts as stale on --prune (default: 60)")
            command.add_argument("--apply", action="store_true", help="Retire stale lessons on --prune (default: dry-run)")
            command.add_argument("--record-trigger", action="store_true", help="Stamp last_triggered_at on lessons returned by --match")
            command.add_argument("--json", action="store_true", help="Print JSON")
        elif name == "hook":
            command.add_argument("--event", required=True, choices=("pre-tool", "stop", "session-start", "pre-invocation", "subagent-start", "subagent-stop", "session-end", "notification", "user-prompt-submit"))
            command.add_argument("--harness", default="auto", choices=("auto", "claude", "agy", "codex"))
            command.add_argument("--exclude-path", dest="exclude_paths", action="append", default=[])
            command.add_argument("--min-lines", type=int, default=400)
            command.add_argument("--threshold", type=int, default=48)
            command.add_argument("--hard-cap", type=int, default=75)
            command.add_argument("--leeway", type=float, default=600.0)
            command.add_argument("--no-clear", action="store_true")
            command.add_argument("--bin", dest="pitloop_bin")
            command.add_argument("--state-dir", type=lambda v: Path(v).expanduser())
        elif name == "rollover":
            ro_sub = command.add_subparsers(dest="rollover_action", required=True)
            for sub_name, sub_help in (
                ("subagent-start", "Record an active subagent (reads stdin JSON or --session-id/--agent-id)"),
                ("subagent-stop", "Mark a subagent finished and check if deferred rollover is ready to drain"),
                ("stop-check", "Evaluate planner Stop with subagent leeway and immediate drain-on-finish"),
                ("can-clear", "Final clear-worker gate: returns exit 0 only when 0 subagents are active"),
                ("status", "Inspect current rollover phase and active subagents for a session"),
                ("hook-config", "Print generic SubagentStart/SubagentStop/Stop hook config JSON"),
                ("handle", "Native multi-harness hook handler (claude, agy, codex); strictly fail-open"),
                ("install", "Install or uninstall native Pitloop rollover hooks across Claude, Antigravity, and Codex"),
                ("pane-clear", "Detached multi-harness pane reset worker (replaces external clear scripts)"),
            ):
                sp = ro_sub.add_parser(sub_name, help=sub_help)
                sp.add_argument("--state-dir", type=lambda v: Path(v).expanduser(), help="Rollover state directory override")
                if sub_name not in ("hook-config", "handle", "install", "pane-clear"):
                    sp.add_argument("--session-id", help="Session ID (defaults to stdin hook payload session_id)")
                if sub_name in ("subagent-start", "subagent-stop"):
                    sp.add_argument("--agent-id", help="Subagent ID (defaults to stdin hook payload agent_id)")
                    sp.add_argument("--agent-type", default="subagent", help="Optional subagent type label")
                if sub_name == "stop-check":
                    sp.add_argument("--pct", type=int, default=None, help="Live context usage percentage")
                    sp.add_argument("--threshold", type=int, default=48, help="Rollover threshold percentage (default: 48)")
                    sp.add_argument("--hard-cap", type=int, default=75, help="Emergency hard cap percentage (default: 75)")
                    sp.add_argument("--leeway", type=float, default=600.0, help="Max subagent leeway in seconds (default: 600)")
                    sp.add_argument("--handoff-path", help="Target handoff markdown path")
                if sub_name == "hook-config":
                    sp.add_argument("--bin", dest="pitloop_bin", default="pitloop", help="CLI binary name for hook commands")
                if sub_name == "handle":
                    sp.add_argument("--harness", required=True, choices=("claude", "agy", "codex"), help="Calling harness dialect")
                    sp.add_argument("--event", required=True, choices=("stop", "session-start", "subagent-start", "subagent-stop"), help="Hook lifecycle event")
                    sp.add_argument("--threshold", type=int, default=48, help="Rollover threshold percentage (default: 48)")
                    sp.add_argument("--hard-cap", type=int, default=75, help="Emergency hard cap percentage (default: 75)")
                    sp.add_argument("--leeway", type=float, default=600.0, help="Max subagent leeway in seconds (default: 600)")
                    sp.add_argument("--no-clear", action="store_true", help="Stage handoff without spawning detached pane clear")
                    sp.add_argument("--bin", dest="pitloop_bin", default=None, help="Explicit pitloop binary path for detached pane-clear")
                    sp.add_argument("--exclude-path", dest="exclude_paths", action="append", default=[], help="Directory root to skip rollover inside (repeatable)")
                if sub_name == "install":
                    sp.add_argument("--harnesses", help="Comma-separated harnesses (default: auto-detect claude,agy,codex)")
                    sp.add_argument("--home", dest="home_dir", type=lambda v: Path(v).expanduser(), help="Override target $HOME (for dry-run/testing)")
                    sp.add_argument("--bin", dest="pitloop_bin", default="pitloop", help="Pitloop binary path to write in hook commands")
                    sp.add_argument("--exclude-path", dest="exclude_paths", action="append", default=[], help="Directory root to embed as --exclude-path in installed hooks (repeatable)")
                    sp.add_argument("--apply", action="store_true", help="Write changes (default is dry-run)")
                    sp.add_argument("--uninstall", action="store_true", help="Remove only Pitloop-managed rollover hooks")
                if sub_name == "pane-clear":
                    sp.add_argument("--session-id", default="", help="Source session to re-check before clearing")
                    sp.add_argument("--cwd", default="", help="Source workspace for pending handoff ownership")
                    sp.add_argument("--harness", required=True, choices=("claude", "agy", "codex"), help="Target harness")
                    sp.add_argument("--pane", required=True, help="Target Herdr pane ID")
                    sp.add_argument("--handoff", required=True, help="Saved handoff markdown path")
                    sp.add_argument("--herdr-session", default="", help="Optional Herdr session name")
                sp.add_argument("--json", action="store_true", help="Print JSON")
    return parser


def _sync(arguments: argparse.Namespace, *, emit: bool = True) -> dict[str, Any]:
    from .state_machine import write_state_snapshot

    telemetry = None
    with _open_store(arguments.db) as store:
        store.sync_logs(arguments.logs_dir)
        records = store.get_task_records()
        connection = getattr(store, "connection", None)
        if isinstance(connection, sqlite3.Connection):
            try:
                sync_token_logs(connection)
                summary = get_today_telemetry(connection)
            except ValueError as error:
                # The task state still syncs; usage with no provable owner is not published.
                print(f"pitloop: warning: token telemetry skipped: {error}", file=sys.stderr)
            else:
                telemetry = summary if has_telemetry(summary) else None
    # Probe Herdr first; every SQLite fact (managed tasks, bindings, goals with their execution
    # controls, claims, review locks, planner waits) is re-read afterwards, inside the shared
    # snapshot lock, so a `goal stop` committed during the probe is never overwritten (CP04).
    agents = list_herdr_agents()
    # Opened before the snapshot lock is taken, so nothing under the lock but plain reads.
    with contextlib.ExitStack() as stack:
        machine = (
            stack.enter_context(_open_machine(arguments.db, None)) if Path(arguments.db).is_file() else None
        )

        def rebuild() -> StateSnapshot:
            goals, planner_waits, managed = _sync_sqlite_view(machine)
            base = reconcile_state(
                records, agents, goals=goals, planner_waits=planner_waits, managed_records=managed,
            )
            return replace(base, telemetry=telemetry) if telemetry is not None else base

        snapshot = write_state_snapshot(
            None, arguments.state_out, rebuild=rebuild,
            writer=lambda built, path: write_state_atomic(built, path),
        )
    payload = snapshot.to_dict()
    if emit:
        if getattr(arguments, "json", False):
            print(json.dumps(payload, ensure_ascii=False))
        else:
            counts = payload["counts"]
            print(
                f"Synced {len(payload['tasks'])} tasks · "
                f"{counts['needs_you']} need you · {counts['failed']} failed · "
                f"{counts['ready_to_merge']} ready · {counts['running']} running"
            )
    return payload


def _sync_sqlite_view(
    machine: Any,
) -> tuple[list[Any] | None, list[dict[str, Any]] | None, list[dict[str, Any]]]:
    """(goals, planner_waits, managed records) read fresh from the managed task database.

    Reads only (it runs under the snapshot lock). The managed records come from SQLite only
    (independent of the telemetry ledgers), with each task's lifecycle state and durable
    runtime binding (CP03).
    """
    from .state_machine import list_planner_waits_from_connection

    if machine is None:
        return None, None, []
    try:
        goals = list_goals_from_connection(machine.connection, include_done=False) or None
    except sqlite3.OperationalError:
        goals = None
    planner_waits = list_planner_waits_from_connection(machine.connection) or None
    return goals, planner_waits, machine.managed_sync_records()


def _state(arguments: argparse.Namespace) -> dict[str, Any]:
    state = read_state(arguments.state_out)
    return state if state is not None else _sync(arguments, emit=False)


def _tasks(state: dict[str, Any]) -> list[dict[str, Any]]:
    tasks = state.get("tasks")
    if not isinstance(tasks, list) or not all(isinstance(item, dict) for item in tasks):
        raise ValueError("state.json tasks must be a list of task objects. Run 'ocx sync'.")
    return tasks



def _close_tmux_task_if_unchanged(
    machine: TaskStateMachine, task: Any, address: str, *, fail_reason: str | None,
) -> bool:
    """Close a tmux worker's pane binding only if the row still says exactly what we probed.

    The (backend, herdr_pane_id, state) comparison and the write share one BEGIN IMMEDIATE
    transaction, so a replacement worker that took the task while we were asking tmux (another
    tmux pane, or a pane-less in-place run) never matches and is left untouched. With
    `fail_reason` a running task becomes failed; otherwise only the binding is cleared.
    """
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    connection = machine.connection
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        current = machine.get_task(task.project, task.task_id)
        if current is None or (current.backend, current.herdr_pane_id, current.state) != (
            "tmux", address, task.state,
        ):
            return False
        changes: dict[str, Any] = {
            "herdr_pane_id": None, "herdr_state": "closed", "updated_at": timestamp,
        }
        if fail_reason is not None:
            changes.update(state="failed", reason=fail_reason, completed_at=timestamp)
        updated = replace(current, **changes)
        machine._store_task(updated)
        # Releasing the pane must also close its runtime binding (and settle the worker claim it
        # owned); otherwise the ended worker still reads as live and blocks any relaunch
        # (`worker_already_live`).
        machine._sync_binding(
            current, updated, herdr_session=None, agent=None, source="reconcile:tmux", timestamp=timestamp,
        )
        machine._record_event(updated, current.state, "reconcile:tmux")
    machine.publish_state(now_iso=timestamp)
    return True


def _reconcile_dead_tmux_panes(db_path: Path, state_path: Path) -> None:
    """Fail running tasks whose tmux pane is gone; never act on a server we cannot identify.

    A worker's address is `%N@<socket>`: pane ids repeat across tmux servers, so a bare `%N`
    (unknown server) is left alone.
    """
    with _open_machine(db_path, state_path) as machine:
        tmux_tasks = [
            t for t in machine.list_tasks(include_archived=False)
            if t.backend == "tmux" and t.herdr_pane_id
        ]
        if not tmux_tasks:
            return
        live_by_socket: dict[str, set[str] | None] = {}
        for task in tmux_tasks:
            address = task.herdr_pane_id
            pane, socket = split_tmux_address(address)
            if not socket:
                continue
            if socket not in live_by_socket:
                live_by_socket[socket] = list_tmux_live_pane_ids(socket=socket)
            live = live_by_socket[socket]
            if live is None or pane in live:
                continue
            reason = f"no live process in tmux pane {pane} (exited or closed)"
            if _close_tmux_task_if_unchanged(
                machine, task, address, fail_reason=reason if task.state == "running" else None,
            ) and task.state == "running":
                record_diagnostic(
                    "dead_pane_reconcile",
                    f"no live process in tmux pane {pane}",
                    command="reconcile",
                    project=task.project,
                    task_id=task.task_id,
                )


def _reconcile_dead_managed_panes(db_path: Path, state_path: Path) -> None:
    """Reap stale containers (even without Herdr) and reconcile vanished Herdr panes."""
    if not db_path.exists():
        return
    with _open_machine(db_path, state_path) as machine:
        open_tasks = machine.list_tasks(include_archived=False)
        if any(t.backend == "container" for t in open_tasks):
            active_keys = {
                (t.project, t.task_id) for t in open_tasks
                if t.state in ("running", "verifying", "reviewing", "held")
            }
            reap_stale_containers(active_tasks=active_keys)

    _reconcile_dead_tmux_panes(db_path, state_path)

    # Every candidate -- session-qualified and legacy bare-ID -- is captured with its fence
    # (attempt, binding version, session, pane) BEFORE Herdr is probed; each result is applied
    # only under BEGIN IMMEDIATE while that fence still holds (CP03).
    with _open_machine(db_path, state_path) as machine:
        probes = machine.list_runtime_probes(include_idle=True)
        legacy = machine.list_legacy_pane_candidates()
    _reconcile_session_bound_panes(db_path, state_path, probes=probes)
    if not legacy:
        return

    live_pane_ids = list_all_live_pane_ids()
    if live_pane_ids is None:
        return
    live_agent_panes = {agent.pane_id for agent in list_herdr_agents()}
    changed = False
    with _open_machine(db_path, state_path) as machine:
        for candidate in legacy:
            pane = str(candidate["pane_id"])
            if candidate["state"] == "running" and pane not in live_agent_panes:
                fail_reason: str | None = f"no live agent in Herdr pane {pane} (exited or closed)"
            elif pane not in live_pane_ids:
                fail_reason = None
            else:
                continue
            result = machine.apply_legacy_pane_observation(
                str(candidate["project"]), str(candidate["task_id"]),
                expected_attempt_id=int(candidate["attempt_id"]),
                expected_state=str(candidate["state"]),
                expected_pane_id=pane,
                expected_binding_version=candidate["binding_version"],
                fail_reason=fail_reason,
                publish=False,
            )
            changed = changed or result.applied
            if result.applied and fail_reason is not None:
                record_diagnostic(
                    "dead_pane_reconcile",
                    f"no live agent in Herdr pane {pane}",
                    command="reconcile",
                    project=str(candidate["project"]),
                    task_id=str(candidate["task_id"]),
                )
        if changed:
            machine.publish_state()


def _runtime_observation_for(probe: dict[str, Any], observation: Any) -> str:
    """`live`, `unknown` or `closed` for one captured (session, pane) binding.

    Closed needs proof: the session answered (`sessions_ok`) and listed no agent at exactly
    (session, pane). A failed or timed-out session, a failed discovery, or a session Herdr did
    not list at all proves nothing: the pane is `unknown`, never closed.
    """
    session, pane = str(probe["herdr_session"]), str(probe["pane_id"])
    if observation.discovery_failed or session not in observation.sessions_ok:
        return "unknown"
    return "live" if (session, pane) in observation.live_pane_keys else "closed"


def _reconcile_session_bound_panes(
    db_path: Path, state_path: Path, *, probes: list[dict[str, Any]] | None = None,
) -> set[tuple[str, str]]:
    """Judge tasks bound session-qualified (CP03) per (session, pane); returns their keys.

    Each task's (attempt_id, binding_version, herdr_session, pane_id) is captured BEFORE Herdr is
    probed (by the caller, or here), and every result is applied only through `observe_runtime`
    with that fence: a task rebound (or recut) while Herdr was being asked is refused as stale
    and left untouched. Only a running task is ever closed (failed); a non-running session-bound
    task gets health updates only and is never judged by a bare pane ID.
    """
    if probes is None:
        with _open_machine(db_path, state_path) as machine:
            probes = machine.list_runtime_probes(include_idle=True)
    if not probes:
        return set()
    observation = observe_herdr_sessions()
    handled: set[tuple[str, str]] = set()
    changed = False
    with _open_machine(db_path, state_path) as machine:
        for probe in probes:
            key = (str(probe["project"]), str(probe["task_id"]))
            handled.add(key)
            health = _runtime_observation_for(probe, observation)
            if health == "closed" and probe.get("state", "running") != "running":
                continue  # an idle session-bound pane is never closed from an agent list
            session, pane = str(probe["herdr_session"]), str(probe["pane_id"])
            result = machine.observe_runtime(
                key[0], key[1],
                expected_attempt_id=int(probe["attempt_id"]),
                expected_binding_version=int(probe["binding_version"]),
                herdr_session=session, pane_id=pane, observed_health=health,
                close_reason=f"no live agent in Herdr pane {pane} of session {session} (exited or closed)",
                publish=False,
            )
            changed = changed or (result.applied and result.changed)
            if result.applied and result.changed and health == "closed":
                record_diagnostic(
                    "dead_pane_reconcile", f"no live agent in Herdr pane {session}/{pane}",
                    command="reconcile", project=key[0], task_id=key[1],
                )
        if changed:
            machine.publish_state()
    return handled


def _format_goal_line(goal: dict[str, Any]) -> str:
    gid = goal.get("goal_id", "")
    merged = int(goal.get("merged", 0))
    planned = int(goal.get("planned", 0))
    running = int(goal.get("running", 0))
    ready = int(goal.get("ready", 0))
    needs_you = int(goal.get("needs_you", 0))
    failed = int(goal.get("failed", 0))
    parts = [
        f"{merged}/{planned} merged",
        f"{running} live",
        f"{ready} ready",
        f"{needs_you} needs_you",
    ]
    if failed:
        parts.append(f"{failed} failed")
    owner = goal.get("owner_planner")
    if owner:
        parts.append(f"owner={owner}")
    execution = goal.get("execution")
    if isinstance(execution, dict) and execution.get("control") == "stopped":
        parts.append(
            f"STOPPED (live {int(execution.get('already_live', 0))}, "
            f"uncertain {int(execution.get('uncertain', 0))}, review {int(execution.get('open_review', 0))})"
        )
    return f"  {gid}: " + " · ".join(parts)


def _inspect_override_for(
    path: Path | str, config_path: Path | None = None, cfg: Any = None,
) -> OverrideInspection:
    """Read the override file for `path` and report its exact state (TTL, scope, excludes).

    A corrupt, unreadable, or expired file is reported in the result, never dropped silently.
    """
    try:
        excludes = (cfg if cfg is not None else load_config(config_path)).override.exclude_paths
    except (ValueError, OSError):
        excludes = ()
    return inspect_active_override(for_path=path, exclude_paths=excludes)


def _override_fields(decision: Any) -> dict[str, Any]:
    """JSON fields for a bad override file (Finding D); empty when the file is healthy or ignored."""
    problem = getattr(decision, "override_problem", None)
    if not problem:
        return {}
    return {"override_status": decision.override_state, "override_problem": problem}


def _inspection_fields(inspection: OverrideInspection) -> dict[str, Any]:
    """JSON fields for a bad override file from a plain inspection (status-style views)."""
    problem = inspection.problem_text()
    if problem is None:
        return {}
    return {"override_status": inspection.status, "override_problem": problem}


def _warn_bad_override(inspection: OverrideInspection, arguments: argparse.Namespace) -> None:
    """Entry-point Finding D report: a bad override file is named on stderr before anything else runs."""
    if inspection.load_state in PROBLEM_LOAD_STATES and not getattr(arguments, "ignore_override", False):
        warn_override_problem(inspection)


def _bad_override_fields(inspection: OverrideInspection, arguments: argparse.Namespace) -> dict[str, Any]:
    """Finding D JSON fields from an entry-point inspection; empty when healthy or --ignore-override."""
    if getattr(arguments, "ignore_override", False):
        return {}
    return _inspection_fields(inspection) if inspection.load_state in PROBLEM_LOAD_STATES else {}


def _emit_override_report(decision: Any, *, as_json: bool = False, problem_reported: bool = False) -> None:
    """Write the override problem or the enforcement notice to stderr.

    `problem_reported` means the entry point already named a bad override file on stderr.
    """
    problem = getattr(decision, "override_problem", None)
    if problem:
        if not problem_reported:
            warn_override_problem(problem)
    elif decision.notice:
        # stderr never mixes with the JSON on stdout, so --json callers still see an ignored flag.
        print(decision.notice, file=sys.stderr)


def _role_decision(role: str, inspection: OverrideInspection, cfg: Any, arguments: argparse.Namespace, **requested: Any) -> Any:
    """The single role-override decision for a CLI entry point (explicit registry snapshot)."""
    return resolve_role_override(
        role,
        override=inspection.override,
        override_state=inspection.load_state,
        override_detail=inspection.detail,
        ignore_override=bool(getattr(arguments, "ignore_override", False)),
        registry=build_registry(cfg.harnesses),
        **requested,
    )


def _ignored_executor_override(inspection: OverrideInspection, arguments: argparse.Namespace) -> bool:
    """True when --ignore-override bypassed a valid active executor override."""
    return bool(
        getattr(arguments, "ignore_override", False)
        and inspection.load_state == "valid"
        and inspection.override is not None
        and inspection.override.executor
    )


def _validate_failover_reason(
    machine: Any, task: Any, arguments: argparse.Namespace, registry: Mapping[str, HarnessSpec],
    *, launch_id: str | None, failover_reason: str,
) -> None:
    """Fail closed on the internal --failover-reason flag before any role decision.

    Only the nested in-place child of a pool launch may carry it: it needs a live pending worker
    launch claim for this very task, attempt and executor.
    """
    if failover_reason != "quota_exceeded":
        raise ValueError("--failover-reason only accepts quota_exceeded")
    if launch_id is None:
        raise ValueError("--failover-reason is only valid together with --launch-id (the nested pool child)")
    if getattr(arguments, "dry_run", False):
        raise ValueError("--failover-reason cannot be combined with --dry-run")
    if getattr(arguments, "pool", False) or arguments.backend != "inplace":
        raise ValueError("--failover-reason is only valid for the nested in-place run (--backend inplace)")
    claim = get_launch_claim(machine.connection, launch_id)
    problem: str | None = None
    if claim is None:
        problem = "no such launch claim"
    elif claim.claim_status != "pending":
        problem = f"launch claim is {claim.claim_status}, not pending"
    elif claim.role != "worker":
        problem = "launch claim is not a worker claim"
    elif claim.project != task.project or claim.task_id != task.task_id:
        problem = "launch claim belongs to a different task"
    elif int(claim.attempt_id) != int(task.attempt_id or 1):
        problem = "launch claim belongs to a different attempt"
    else:
        try:
            requested = resolve_harness_spec(arguments.executor or "", registry=registry)[0].name
        except ValueError:
            requested = None
        if requested is None or requested != claim.executor:
            problem = "launch claim executor does not match --executor"
    if problem is not None:
        raise ValueError(f"--failover-reason refused: {problem}")


def _record_failover_event(connection: sqlite3.Connection, task: Any, info: Mapping[str, Any]) -> None:
    """Append one audit row (task_events) for a pre-launch cooldown skip."""
    reason = (
        f"pre-launch cooldown skip: {info['from_executor']} -> {info['to_executor']} "
        f"(family={info['family']} reason={info['reason']} source={info['source']} "
        f"mode={info['mode']} expires_at={info['expires_at']})"
    )
    with connection:
        connection.execute(
            "INSERT INTO task_events (project, task_id, from_state, to_state, source, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task.project, task.task_id, task.state, task.state, "run:failover", reason,
             datetime.now(timezone.utc).isoformat()),
        )


def _record_reactive_failover_event(connection: sqlite3.Connection, task: Any, info: Mapping[str, Any]) -> None:
    """Append one audit row (task_events) for a post-exit reactive quota switch of a running task."""
    reason = (
        f"reactive post-exit quota switch: {info['from_executor']} -> {info['to_executor']} "
        f"(family={info['family']} reason={info['reason']} source={info['source']} "
        f"mode={info['mode']} expires_at={info['expires_at']})"
    )
    with connection:
        connection.execute(
            "INSERT INTO task_events (project, task_id, from_state, to_state, source, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task.project, task.task_id, "running", "running", "run:failover", reason,
             datetime.now(timezone.utc).isoformat()),
        )


def _record_override_bypass_event(
    connection: sqlite3.Connection, task: Any, source: str, inspection: OverrideInspection,
) -> None:
    """Append an audit row (task_events) that --ignore-override bypassed an executor override."""
    reason = (
        "--ignore-override bypassed the active executor override "
        f"(executor={inspection.override.executor if inspection.override else None})"
    )
    with connection:
        connection.execute(
            "INSERT INTO task_events (project, task_id, from_state, to_state, source, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task.project, task.task_id, task.state, task.state, source, reason,
             datetime.now(timezone.utc).isoformat()),
        )


def _print_override(
    override: Any, *, as_json: bool, path: Path, action: str, inspection: OverrideInspection | None = None,
) -> None:
    problem_fields = _inspection_fields(inspection) if inspection is not None else {}
    if problem_fields:
        warn_override_problem(problem_fields["override_problem"])
    if as_json:
        print(json.dumps({
            "action": action,
            "path": str(path),
            **_profile_json(),
            "active_override": override.to_dict() if override is not None else None,
            **problem_fields,
        }, ensure_ascii=False))
    elif problem_fields:
        print(f"No usable override ({action}): the override file is {inspection.load_state}.{_profile_suffix()}")
    elif override is None:
        print(f"No active override ({action}).{_profile_suffix()}")
    else:
        print(f"Active override ({action}): {override.summary()}{_profile_suffix()}")
        print(f"  expires: {override.expiry_text()}")
        print("  clear with: pitloop use --reset")


def _parse_cooldown_ttl_sec(raw: str | None, default_sec: int) -> int:
    """Seconds for a manual cooldown mark: Nm/Nh/Nd or positive seconds; a mark must always expire."""
    if raw is None:
        return default_sec
    token = str(raw).strip()
    if not token:
        raise ValueError("Cooldown --ttl must not be empty (use Nm, Nh, Nd, or positive seconds).")
    if token.isdigit():
        seconds = int(token)
        if seconds <= 0:
            raise ValueError("Cooldown --ttl must be a positive duration (e.g. 30m, 2h, 1d, or positive seconds).")
        return seconds
    delta = parse_ttl(token)
    if delta is None or int(delta.total_seconds()) <= 0:
        raise ValueError("Cooldown --ttl must expire (use positive seconds or Nm, Nh, Nd; 0/never is not allowed).")
    return int(delta.total_seconds())


def _affected_tools_for_family(
    family: str, registry: Mapping[str, HarnessSpec], custom: Mapping[str, Any] | None = None,
) -> list[str]:
    """Sorted names of every registered tool that shares the cooldown family (one mark benches them all)."""
    return sorted(
        spec.name for spec in registry.values()
        if cooldown_family_for_harness(spec.name, custom=custom, registry=registry) == family
    )


def _cooldown_config_for_read(arguments: argparse.Namespace) -> Any:
    """The custom harness map for a read-only cooldown view; a broken config never blocks the view."""
    try:
        return load_config(getattr(arguments, "config_path", None)).harnesses
    except ValueError:
        return {}


def _cooldown(arguments: argparse.Namespace) -> int:
    action = arguments.cooldown_action
    as_json = bool(getattr(arguments, "json", False))
    if action == "status":
        custom = _cooldown_config_for_read(arguments)
        registry = build_registry(custom)
        active = load_active_cooldowns()
        payload = {"cooldowns": {
            family: {**entry.to_dict(), "family": family,
                     "affected_tools": _affected_tools_for_family(family, registry, custom)}
            for family, entry in sorted(active.items())
        }}
        if as_json:
            print(json.dumps(payload, ensure_ascii=False))
        elif not active:
            print("No active cooldowns.")
        else:
            print("Active cooldowns:")
            for family, info in payload["cooldowns"].items():
                print(f"  family: {family}")
                print(f"    tools: {', '.join(info['affected_tools']) or info['executor']}")
                print(f"    executor: {info['executor']}")
                print(f"    source: {info['source']}")
                print(f"    reason: {info['reason']}")
                print(f"    expires_at: {info['expires_at']}")
            print("  clear with: pitloop cooldown clear <tool> (or --all)")
        return 0
    cfg = load_config(getattr(arguments, "config_path", None))
    registry = build_registry(cfg.harnesses)
    if action == "mark":
        spec = resolve_harness_spec(arguments.tool, registry=registry)[0]
        ttl_sec = _parse_cooldown_ttl_sec(arguments.ttl, cfg.default_failover_cooldown_sec)
        entry = record_quota_cooldown(
            spec.name, reason=(arguments.reason or "").strip() or "manual_mark", ttl_sec=ttl_sec,
            source="manual", custom=cfg.harnesses, registry=registry,
        )
        affected = _affected_tools_for_family(entry.family, registry, cfg.harnesses)
        payload = {
            "family": entry.family, "executor": entry.executor, "affected_tools": affected,
            "source": entry.source, "reason": entry.reason, "recorded_at": entry.recorded_at,
            "expires_at": entry.expires_at,
        }
        if as_json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(f"Marked family {entry.family} as out of quota; every tool sharing it is skipped before launch.")
            print(f"  family: {entry.family}")
            print(f"  tools: {', '.join(affected)}")
            print(f"  source: {entry.source}")
            print(f"  reason: {entry.reason}")
            print(f"  expires_at: {entry.expires_at}")
            print(f"  clear with: pitloop cooldown clear {spec.name}")
        return 0
    if action == "clear":
        tool = (arguments.tool or "").strip() or None
        if (tool is None) == (not arguments.all):
            raise ValueError("Give exactly one of a tool name or --all to 'pitloop cooldown clear'.")
        if arguments.all:
            before = load_active_cooldowns()
            cleared = clear_cooldown(None)
            cleared_families = [
                {"family": family, "affected_tools": _affected_tools_for_family(family, registry, cfg.harnesses)}
                for family in sorted(before)
            ]
            if as_json:
                print(json.dumps({"cleared": cleared, "cleared_families": cleared_families}, ensure_ascii=False))
            elif not cleared_families:
                print("No active cooldowns.")
            else:
                print("Cleared every active cooldown:")
                for item in cleared_families:
                    print(f"  family: {item['family']} (tools: {', '.join(item['affected_tools'])})")
            return 0
        assert tool is not None
        try:
            family = cooldown_family_for_harness(
                resolve_harness_spec(tool, registry=registry)[0].name, custom=cfg.harnesses, registry=registry,
            )
        except ValueError:
            family = tool.lower()
            if family not in load_active_cooldowns():
                raise ValueError(
                    f"Unknown tool or cooldown family {tool!r}: name a registered tool or an active family "
                    "(see 'pitloop cooldown status')."
                ) from None
        affected = _affected_tools_for_family(family, registry, cfg.harnesses)
        cleared = clear_cooldown(family, custom=cfg.harnesses, registry=registry)
        if as_json:
            print(json.dumps({"family": family, "affected_tools": affected, "cleared": cleared}, ensure_ascii=False))
        elif cleared:
            print(f"Cleared cooldown for family {family} (tools: {', '.join(affected)}).")
        else:
            print(f"No active cooldown for family {family} (tools: {', '.join(affected)}).")
        return 0
    raise ValueError(f"Unknown cooldown action: {action}")


def _use(arguments: argparse.Namespace) -> int:
    path = arguments.override_path or default_override_path()
    if arguments.reset:
        if any((arguments.target, arguments.executor, arguments.reviewer, arguments.model)):
            raise ValueError("--reset cannot be combined with a target or --executor/--reviewer/--model.")
        removed = clear_active_override(path)
        _print_override(None, as_json=arguments.json, path=path, action="reset" if removed else "already clear")
        return 0
    nothing_given = not any((arguments.target, arguments.executor, arguments.reviewer, arguments.model))
    if arguments.status or nothing_given:
        status_inspection = inspect_active_override(path)
        _print_override(
            status_inspection.override, as_json=arguments.json, path=path, action="status",
            inspection=status_inspection,
        )
        return 0
    cfg = load_config(getattr(arguments, "config_path", None))
    override = build_override_from_args(
        arguments.target,
        executor=arguments.executor,
        reviewer=arguments.reviewer,
        model=arguments.model,
        custom_harnesses=cfg.harnesses,
        ttl=arguments.ttl,
        scope=arguments.scope,
        ignore_excludes=arguments.ignore_excludes,
    )
    save_active_override(override, path)
    saved = inspect_active_override(path)
    _print_override(
        saved.override or override, as_json=arguments.json, path=path, action="set", inspection=saved,
    )
    # A file that was just written but cannot be read back means the override will not apply.
    return 1 if saved.load_state in PROBLEM_LOAD_STATES else 0


def _planner_pane_line(prompt_path: Path) -> None:
    """Tell the executor which pane owns it, unless the prompt already names it."""
    pane_id = current_pane_from_env()
    if not pane_id or not prompt_path.is_file():
        return
    text = prompt_path.read_text(encoding="utf-8")
    if pane_id in text:
        return
    prompt_path.write_text(text.rstrip() + f"\n\n<!-- pitloop:planner-pane={pane_id} -->\n", encoding="utf-8")


def _fresh_goal_dicts(db_path: Path) -> list[dict[str, Any]] | None:
    """Active goals (with their live execution view) read from SQLite; None when unreadable."""
    if not Path(db_path).is_file():
        return None
    try:
        with contextlib.closing(sqlite3.connect(
            f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=5.0,
        )) as conn:
            conn.row_factory = sqlite3.Row
            return [goal.to_dict() for goal in list_goals_from_connection(conn, include_done=False)]
    except sqlite3.Error:
        return None


def _outcomes(arguments: argparse.Namespace) -> int:
    """Read-only outcome scorecard; the ledger is opened mode=ro and a missing one reads as empty."""
    from .outcomes import evidence_report_from_ledger, summarize_outcomes, collect_outcomes

    if arguments.evidence_report:
        # The ledger holds no organic-live, destination-merge or human-event counters yet, so
        # the report states them as unknown instead of inventing them.
        payload: dict[str, Any] = evidence_report_from_ledger(arguments.db, project=arguments.project)
    else:
        rows: list[dict[str, Any]] = []
        if Path(arguments.db).is_file():
            with contextlib.closing(sqlite3.connect(
                f"{Path(arguments.db).resolve().as_uri()}?mode=ro", uri=True, timeout=5.0,
            )) as conn:
                rows = collect_outcomes(conn)
        if arguments.project is not None:
            rows = [row for row in rows if row.get("project") == arguments.project]
        payload = summarize_outcomes(rows)
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    for key, value in payload.items():
        print(f"{key}: {json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value}")
    return 0


def _status(arguments: argparse.Namespace) -> int:
    _reconcile_dead_managed_panes(arguments.db, arguments.state_out)
    status_inspection = _inspect_override_for(Path.cwd(), getattr(arguments, "config_path", None))
    active_override = status_inspection.override
    status_problem = _inspection_fields(status_inspection)
    if status_problem:
        warn_override_problem(status_problem["override_problem"])
    active_cooldowns = load_active_cooldowns()  # fail-open: a bad file reads as no cooldowns
    state = _state(arguments)
    tasks = [
        task for task in _tasks(state)
        if arguments.project is None or task.get("project") == arguments.project
    ]
    tasks.sort(key=lambda task: STATE_PRIORITY.get(task.get("state"), 4))
    awaiting_review = set()
    if arguments.db.is_file():
        with contextlib.closing(sqlite3.connect(
            f"{arguments.db.resolve().as_uri()}?mode=ro", uri=True,
        )) as conn:
            awaiting_review = set(conn.execute(
                "SELECT project, task_id FROM tasks WHERE state = 'verifying'"
            ))
    tasks = [
        {**task, "display_state": "awaiting_review",
         "lifecycle_state": "verifying",
         "next_step": f"pitloop review {task['task_id']} --project {task['project']}"}
        if task.get("state") == "verifying" or (task.get("project"), task.get("task_id")) in awaiting_review else task
        for task in tasks
    ]
    raw_goals = state.get("goals")
    fresh_goals = _fresh_goal_dicts(arguments.db)
    if fresh_goals is not None:
        # CP04: goal execution controls, claims and review locks are read live from SQLite; a
        # cached state.json goal view is never served when the database is newer.
        raw_goals = fresh_goals
    goals = [
        g for g in (raw_goals if isinstance(raw_goals, list) else [])
        if isinstance(g, dict) and (arguments.project is None or g.get("project") == arguments.project)
    ]
    if arguments.json:
        counts = {name: 0 for name in ("needs_you", "ready_to_merge", "running", "failed")}
        for task in tasks:
            label = task.get("display_state", task.get("state"))
            if label in counts:
                counts[label] += 1
        out = {**state, "tasks": tasks, "counts": counts,
               "awaiting_review_count": sum(task.get("display_state") == "awaiting_review" for task in tasks)}
        if active_override is not None:
            out["active_override"] = active_override.to_dict()
        if active_cooldowns:
            out["failover_cooldowns"] = {family: entry.to_dict() for family, entry in sorted(active_cooldowns.items())}
        out.update(status_problem)
        if goals:
            out["goals"] = goals
        else:
            out.pop("goals", None)
        print(json.dumps(out, ensure_ascii=False))
        return 0
    if active_override is not None:
        print(f"Active override: {active_override.banner()}")
    if goals:
        print("Goals:")
        for g in goals:
            print(_format_goal_line(g))
    if active_cooldowns:
        print("Cooldowns:")
        # Fail-open: a broken config never blocks the status view.
        cooldown_custom = _cooldown_config_for_read(arguments)
        cooldown_registry = build_registry(cooldown_custom)
        for family, entry in sorted(active_cooldowns.items()):
            benched = ", ".join(_affected_tools_for_family(family, cooldown_registry, cooldown_custom)) or entry.executor
            print(
                f"  family={family} tools={benched} executor={entry.executor} source={entry.source} "
                f"reason={entry.reason} expires_at={entry.expires_at}"
            )
    if not tasks:
        print("No active tasks" + (f" for {arguments.project}." if arguments.project else "."))
        return 0
    hidden_stale = 0
    if not getattr(arguments, "all", False):
        visible: list[dict[str, Any]] = []
        reference = _utc_now()
        for task in tasks:
            if _is_stale_ready_to_merge(task, reference):
                hidden_stale += 1
            else:
                visible.append(task)
        tasks = visible
    if tasks:
        rows = [("STATE", "PROJECT", "TASK", "EXECUTOR", "SUMMARY")]
        rows.extend(
            (str(task.get("display_state", task.get("state")) or ""),
             str(task.get("project") or ""), str(task.get("task_id") or ""),
             str(task.get("executor") or ""), str(task.get("next_step", task.get("summary")) or ""))
            for task in tasks
        )
        widths = [max(len(row[index]) for row in rows) for index in range(4)]
        for row in rows:
            print("  ".join(
                value.ljust(widths[index]) if index < 4 else value
                for index, value in enumerate(row)
            ))
    if hidden_stale:
        print(f"(+{hidden_stale} stale ready_to_merge >48h hidden; pass --all to view)")
    return 0


_STALE_READY_HOURS = 48


def _utc_now() -> datetime:
    """Live UTC clock; tests patch this to inject time."""
    return datetime.now(timezone.utc)


def _parse_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


def _is_stale_ready_to_merge(task: dict[str, Any], reference: datetime) -> bool:
    if task.get("state") != "ready_to_merge":
        return False
    stamp = _parse_utc(task.get("last_event_at"))
    if stamp is None:
        return False
    return (reference - stamp).total_seconds() > _STALE_READY_HOURS * 3600


def _executor_split(by_executor: dict[str, int]) -> tuple[int, int]:
    claude_count = 0
    gpt_count = 0
    for executor, count in by_executor.items():
        label = executor.lower()
        if any(name in label for name in ("claude", "sonnet", "opus", "haiku")):
            claude_count += count
        elif any(name in label for name in ("gpt", "codex")):
            gpt_count += count
    return claude_count, gpt_count


def _stats(arguments: argparse.Namespace) -> int:
    with _open_store(arguments.db) as store:
        stats = store.get_stats(since=arguments.since)
    if arguments.json:
        print(json.dumps(stats, ensure_ascii=False))
        return 0
    claude_count, gpt_count = _executor_split(stats.get("by_executor", {}))
    print(
        f"Launches: {stats.get('real_launches', 0)} real, "
        f"{stats.get('dryrun_launches', 0)} dry-run · "
        f"Tasks: {stats.get('unique_tasks', 0)}"
    )
    print(f"Executors: Claude {claude_count} · GPT {gpt_count}")
    print(
        f"Reviews: {stats.get('review_launches', 0)} launches, "
        f"{stats.get('review_attests', 0)} attests, "
        f"{stats.get('review_overrides', 0)} overrides · "
        f"Reviews/task: {stats.get('avg_reviews_per_reviewed_task', 0):.2f}"
    )
    print(
        f"Dispatches: {stats.get('completed_dispatches', 0)} completed, "
        f"{stats.get('failed_dispatches', 0)} failed · "
        f"Parse errors: {stats.get('parse_errors', 0)}"
    )
    return 0


def _jump(arguments: argparse.Namespace) -> int:
    # Jump uses the saved snapshot. It never creates a store just to report
    # a missing task or pane.
    state = read_state(arguments.state_out)
    if state is None:
        print("No task snapshot found. Run 'ocx sync' first.", file=sys.stderr)
        return 1
    matches = [task for task in _tasks(state) if task.get("task_id") == arguments.task_id]
    if not matches:
        print(f"Task '{arguments.task_id}' was not found. Run 'ocx sync'.", file=sys.stderr)
        return 1
    if len(matches) > 1:
        projects = ", ".join(sorted({str(task.get("project", "")) for task in matches}))
        print(
            f"Task '{arguments.task_id}' matches multiple projects: {projects}. "
            "Use a unique task ID.",
            file=sys.stderr,
        )
        return 1
    pane_id = matches[0].get("herdr_pane_id")
    if not pane_id:
        print(
            f"Task '{arguments.task_id}' has no live Herdr pane. Run 'ocx sync'.",
            file=sys.stderr,
        )
        return 1
    # The snapshot carries the bound session with the pane (CP03); a legacy task has none.
    session = str(matches[0].get("herdr_session") or "").strip() or None
    # SQLite ownership is checked before focusing: a stale snapshot never focuses a pane that
    # was transferred to another task (CP03).
    pane_id, session, refusal = _verified_snapshot_target(
        arguments, str(matches[0].get("project") or ""), arguments.task_id, session, str(pane_id),
    )
    if refusal or not pane_id:
        print(refusal or f"Task '{arguments.task_id}' has no live Herdr pane. Run 'ocx sync'.", file=sys.stderr)
        return 1
    success, message = focus_pane(pane_id, **_session_kwargs(session))
    print(message, file=sys.stdout if success else sys.stderr)
    return 0 if success else 1


def _watch(arguments: argparse.Namespace) -> int:
    completed = 0
    try:
        while arguments.iterations is None or completed < arguments.iterations:
            _sync(arguments)
            completed += 1
            if arguments.iterations is None or completed < arguments.iterations:
                time.sleep(arguments.interval)
    except KeyboardInterrupt:
        print("Watch stopped.")
    return 0


def _extract_goal_from_prompt(prompt_text: str) -> str:
    for line in prompt_text.splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if cleaned:
            return cleaned[:140]
    raise ValueError("Prompt file is empty; cannot derive task goal.")


def _write_receipt_atomic(
    receipt_path: Path,
    *,
    project: str,
    task_id: str,
    tier: int,
    section: str,
    section_payload: dict[str, Any],
) -> Path:
    import hashlib
    import tempfile

    existing: dict[str, Any] = {}
    if receipt_path.is_file():
        try:
            loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except ValueError:
            existing = {}

    body: dict[str, Any] = {
        "schema_version": 1,
        "project": project,
        "task_id": task_id,
        "tier": tier,
    }
    receipt_profile = get_active_workspace_profile()
    if receipt_profile is not None:
        body["profile"] = receipt_profile.name
    for key in ("verify", "review", "waiver"):
        if key in existing and isinstance(existing[key], dict):
            body[key] = existing[key]
    body[section] = section_payload

    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=receipt_path.parent,
            prefix=f".{receipt_path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(body, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, receipt_path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    file_sha256 = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
    sha_sidecar = receipt_path.with_name(receipt_path.name + ".sha256")
    try:
        sha_sidecar.write_text(f"{file_sha256}  {receipt_path.name}\n", encoding="utf-8")
    except OSError:
        pass
    return receipt_path


def _default_receipt_path(task: Any, config: Any = None) -> Path:
    if config is not None:
        receipts_dir = resolve_project_receipts_dir(config, task.project, task.repo_root)
        if receipts_dir is not None:
            return receipts_dir / f"{task.task_id}.receipt.json"
    wt = Path(task.worktree) if task.worktree else default_worktree_path(Path(task.repo_root), task.task_id)
    return wt.parent / f"{task.task_id}.receipt.json"


PORT_ENV_FILE = ".pitloop-ports.env"


def _write_port_env_file(worktree_path: Path, exports: dict[str, str]) -> dict[str, Any]:
    """Merge `KEY=value` exports into the worktree's port env file and exclude it from git."""
    from .worktree_provisioner import _update_info_exclude

    target = Path(worktree_path) / PORT_ENV_FILE
    symlink_message = f"Refusing to write port lease env through symlink: {target}"
    if target.is_symlink():  # also true for a dangling link
        raise ValueError(symlink_message)
    lines: list[str] = []
    if target.is_file():
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    for key, value in exports.items():
        prefix = f"{key}="
        lines = [line for line in lines if not line.startswith(prefix)]
        lines.append(f"{key}={value}")
    # O_NOFOLLOW closes the race between the check above and the open.
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(target, flags, 0o644)
    except OSError as error:
        if error.errno == errno.ELOOP or target.is_symlink():
            raise ValueError(symlink_message) from error
        raise
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    report: dict[str, Any] = {"env_file": str(target)}
    try:
        _update_info_exclude(Path(worktree_path), [PORT_ENV_FILE])
    except Exception as error:  # an exclude failure must not undo a good lease
        report["exclude_error"] = f"{type(error).__name__}: {error}"
    return report


def _allocate_project_port_lease(
    connection: sqlite3.Connection, config: Any, project: str, task_id: str,
) -> tuple[Any, bool] | None:
    """Lease a loopback port when the project sets port_range; return (lease, newly_created)."""
    from .port_lease import allocate_port_lease, get_port_lease

    port_cfg = resolve_project_port_config(config, project)
    if port_cfg is None:
        return None
    if connection.in_transaction:
        connection.commit()
    created = get_port_lease(connection, project, task_id) is None
    lease = allocate_port_lease(
        connection, project, task_id,
        port_range=tuple(port_cfg["port_range"]), env_var=port_cfg["env_var"],
    )
    return lease, created


def _port_lease_payload(lease: Any, env_report: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "port": lease.port, "env_var": lease.env_var, "compose_project": lease.compose_project,
        "env_exports": dict(lease.env_exports),
    }
    if env_report:
        payload.update(env_report)
    return payload


def _run_teardown_in_repo(repo_root: str, argv: Sequence[str], **kwargs: Any) -> Any:
    """Run a compose teardown inside the task's repository, wherever `pitloop clean` was started."""
    kwargs.pop("cwd", None)
    return subprocess.run(argv, cwd=str(repo_root), **kwargs)


def _release_task_port_lease(machine: Any, config: Any, task: Any) -> dict[str, Any]:
    """Release a task's lease after its state change is committed; never raise into clean."""
    from .port_lease import release_port_lease

    try:
        if machine.connection.in_transaction:
            machine.connection.commit()
        port_cfg = resolve_project_port_config(config, task.project)
        return release_port_lease(
            machine.connection, task.project, task.task_id,
            teardown_cmd=port_cfg["teardown_cmd"] if port_cfg else None,
            runner=functools.partial(_run_teardown_in_repo, task.repo_root),
        )
    except Exception as error:
        return {"released": False, "compose_project": None, "port": None,
                "error": f"{type(error).__name__}: {error}"}


def _cut(arguments: argparse.Namespace) -> int:
    # Finding D first: the override file is inspected at entry, before any validation or early exit.
    cut_cfg = load_config(getattr(arguments, "config_path", None))
    repo_root = resolve_repo_root(arguments.repo)
    cut_inspection = _inspect_override_for(repo_root, cfg=cut_cfg)
    _warn_bad_override(cut_inspection, arguments)
    custom_prompt_text: str | None = None
    if arguments.prompt_file is not None:
        if not arguments.prompt_file.is_file():
            raise ValueError(f"Prompt file not found: {arguments.prompt_file}")
        custom_prompt_text = arguments.prompt_file.read_text(encoding="utf-8")
        if not custom_prompt_text.strip():
            raise ValueError(f"Prompt file is empty: {arguments.prompt_file}")

    project = arguments.project or repo_root.name

    if custom_prompt_text is None and arguments.adopt:
        target = arguments.worktree or default_worktree_path(repo_root, arguments.task_id)
        prompt_path = Path(target).absolute().parent / f"{arguments.task_id}.prompt.md"
        if prompt_path.is_file():
            existing_prompt = prompt_path.read_text(encoding="utf-8")
            if existing_prompt.strip():
                custom_prompt_text = existing_prompt

    goal = (arguments.goal or "").strip()
    if not goal:
        if custom_prompt_text is not None:
            goal = _extract_goal_from_prompt(custom_prompt_text)
        else:
            raise ValueError("Provide --goal or --prompt-file when cutting a task.")

    plan = build_gate_execution_plan(cut_cfg, project=project, repo_root=repo_root)
    acceptance = (arguments.acceptance or "").strip() or plan.default_acceptance_cmd
    if getattr(arguments, "allow_no_acceptance", False):
        acceptance = (arguments.acceptance or "").strip() or None
    elif plan.require_acceptance and not (acceptance or "").strip():
        raise ValueError("Acceptance command required; pass --acceptance, configure acceptance_cmd, or pass --allow-no-acceptance if intentional.")
    cut_decision = _role_decision(
        "executor", cut_inspection, cut_cfg, arguments,
        requested_harness=arguments.executor, requested_model=arguments.model,
    )
    _emit_override_report(cut_decision, as_json=bool(arguments.json), problem_reported=True)
    chosen_executor = cut_decision.harness or "auto"
    route_rec = None
    if cut_decision.harness is None:
        with _open_machine(arguments.db, arguments.state_out) as machine:
            route_rec = suggest_route(
                machine.connection,
                project=project,
                tier=arguments.tier,
                config=cut_cfg,
                domain=getattr(arguments, "domain", None),
                profile=getattr(arguments, "profile", None),
                packet_text=custom_prompt_text or goal,
                repo_root=repo_root,
            )
            chosen_executor = route_rec.recommended

    cut_model = cut_decision.model
    if (
        not cut_decision.override_applied
        and not (arguments.model or "").strip()
        and getattr(arguments, "profile", None)
    ):
        # No override governs: --profile outranks an executor alias's default model.
        cut_model = resolve_profile_model(chosen_executor, arguments.profile, custom=cut_cfg.harnesses)
    elif cut_model:
        cut_model = resolve_model_for_harness(chosen_executor, cut_model, custom=cut_cfg.harnesses)
    elif getattr(arguments, "profile", None):
        cut_model = resolve_profile_model(chosen_executor, arguments.profile, custom=cut_cfg.harnesses)
    elif route_rec is not None and route_rec.metrics.get("model"):
        cut_model = str(route_rec.metrics["model"])

    goal_id_arg = getattr(arguments, "goal_id", None)
    if goal_id_arg is not None:
        if not str(goal_id_arg).strip():
            raise GoalNotFoundError("Goal ID must be a non-empty string")
        with _open_machine(arguments.db, arguments.state_out) as machine:
            if machine.get_goal(goal_id_arg) is None:
                raise GoalNotFoundError(f"Goal not found: {goal_id_arg}")

    contract = build_contract(
        task_id=arguments.task_id,
        project=project,
        repo_root=str(repo_root),
        goal=goal,
        base_ref=arguments.base,
        branch=arguments.branch,
        worktree=arguments.worktree,
        acceptance_cmd=acceptance,
        allowed_paths=tuple(arguments.allow or ()),
        tier=arguments.tier,
        executor=chosen_executor,
        model=cut_model,
        custom_harnesses=cut_cfg.harnesses,
    )
    if arguments.adopt:
        worktree_path, branch, base_sha = adopt_worktree(
            repo_root, arguments.task_id, base_ref=arguments.base, worktree_path=arguments.worktree,
        )
    else:
        worktree_path, branch, base_sha = create_worktree(
            repo_root, arguments.task_id, base_ref=arguments.base,
            branch=arguments.branch, worktree_path=arguments.worktree,
        )

    port_lease = None
    port_lease_new = False
    port_lease_report: dict[str, Any] = {}
    try:
        contract = replace(contract, base_sha=base_sha, branch=branch, worktree=str(worktree_path))
        contract_path = worktree_path.parent / f"{contract.task_id}.ocx.json"
        prompt_path = worktree_path.parent / f"{contract.task_id}.prompt.md"
        save_contract(contract, contract_path)
        if custom_prompt_text is not None:
            prompt_path.parent.mkdir(parents=True, exist_ok=True)
            prompt_path.write_text(custom_prompt_text, encoding="utf-8")
        else:
            write_prompt_file(contract, prompt_path)
            _planner_pane_line(prompt_path)

        ensure_worktree_trusted(repo_root, worktree_path)
        with _open_machine(arguments.db, arguments.state_out) as machine:
            task_key = (contract.project, contract.task_id)
            prev_task_row = machine.connection.execute(
                "SELECT * FROM tasks WHERE project = ? AND task_id = ?", task_key,
            ).fetchone()
            prev_max_event_id = (machine.connection.execute(
                "SELECT COALESCE(MAX(event_id), 0) FROM task_events "
                "WHERE project = ? AND task_id = ?", task_key,
            ).fetchone() or (0,))[0]
            prev_active_reviews = [r[0] for r in machine.connection.execute(
                "SELECT review_id FROM critic_reviews WHERE project = ? AND task_id = ? "
                "AND COALESCE(superseded, 0) = 0", task_key,
            ).fetchall()]
            prev_active_verifs = [r[0] for r in machine.connection.execute(
                "SELECT verification_id FROM verifications WHERE project = ? AND task_id = ? "
                "AND COALESCE(superseded, 0) = 0", task_key,
            ).fetchall()]
            prev_active_turns = [r[0] for r in machine.connection.execute(
                "SELECT turn_key FROM token_turns WHERE project = ? AND task_id = ? "
                "AND COALESCE(superseded, 0) = 0", task_key,
            ).fetchall()]
            leased = _allocate_project_port_lease(
                machine.connection, cut_cfg, contract.project, contract.task_id)
            if leased is not None:
                port_lease, port_lease_new = leased
                port_lease_report = _write_port_env_file(worktree_path, port_lease.env_exports)
            task = machine.create_task(contract, publish=False, custom_harnesses=cut_cfg.harnesses)
            _persist_planner_owner(machine, task.project, task.task_id)
            if _ignored_executor_override(cut_inspection, arguments):
                _record_override_bypass_event(machine.connection, task, "cut:ignore-override", cut_inspection)
            if route_rec is not None:
                task = machine.update_task_routing(
                    task.project,
                    task.task_id,
                    domain=route_rec.metrics.get("domain"),
                    complexity_score=route_rec.metrics.get("complexity_score"),
                    profile=route_rec.metrics.get("profile"),
                    effort=route_rec.metrics.get("effort"),
                    routing_reason=route_rec.reason,
                )
            goal_link = None
            if goal_id_arg:
                goal_link = machine.link_task_to_goal(
                    goal_id_arg, task.project, task.task_id, publish=False,
                )
            reset_task_lessons(machine.connection, project=task.project, task_id=task.task_id)
            auto_mw_info: dict[str, Any] | None = None
            if _auto_mw_enabled():
                auto_mw_info = _apply_auto_mw_on_cut(
                    machine,
                    task=task,
                    contract=contract,
                    goal=goal,
                    repo_root=repo_root,
                    prompt_path=prompt_path,
                    route_rec=route_rec,
                    domain_arg=getattr(arguments, "domain", None),
                    verbatim_prompt=custom_prompt_text is not None,
                )
            try:
                machine.publish_state()
            except BaseException:
                if goal_link is not None:
                    machine.connection.execute(
                        "DELETE FROM task_goals WHERE project = ? AND task_id = ?", task_key,
                    )
                machine.connection.execute(
                    "DELETE FROM tasks WHERE project = ? AND task_id = ?", task_key,
                )
                machine.connection.execute(
                    "DELETE FROM task_events WHERE project = ? AND task_id = ? AND event_id > ?",
                    (*task_key, prev_max_event_id),
                )
                if prev_task_row is not None:
                    cols = list(prev_task_row.keys())
                    machine.connection.execute(
                        f"INSERT INTO tasks ({', '.join(cols)}) "
                        f"VALUES ({', '.join('?' for _ in cols)})",
                        tuple(prev_task_row[col] for col in cols),
                    )
                    for table, key, active_keys in (
                        ("critic_reviews", "review_id", prev_active_reviews),
                        ("verifications", "verification_id", prev_active_verifs),
                        ("token_turns", "turn_key", prev_active_turns),
                    ):
                        machine.connection.executemany(
                            f"UPDATE {table} SET superseded = 0 "
                            f"WHERE project = ? AND task_id = ? AND {key} = ?",
                            [(*task_key, active_key) for active_key in active_keys],
                        )
                reset_task_lessons(machine.connection, project=task.project, task_id=task.task_id)
                machine.connection.commit()
                raise
    except BaseException:
        if not arguments.adopt:
            try:
                remove_worktree(
                    repo_root, worktree_path, branch=branch, base_ref=arguments.base,
                    force=True, delete_branch=True, task_id=arguments.task_id,
                )
                prune_worktree_trust(worktree_path)
            except WorktreeError:
                pass
        if port_lease is not None and port_lease_new:
            try:
                from .port_lease import release_port_lease
                with _open_machine(arguments.db, arguments.state_out) as lease_machine:
                    release_port_lease(
                        lease_machine.connection, port_lease.project, port_lease.task_id,
                        run_compose_down=False, expected_lease=port_lease)
            except Exception:
                pass
        raise
    payload = {
        "task": task.to_dict(),
        "adopted": bool(arguments.adopt),
        "contract_path": str(contract_path),
        "prompt_path": str(prompt_path),
        **_override_fields(cut_decision),
    }
    if port_lease is not None:
        payload["port_lease"] = _port_lease_payload(port_lease, port_lease_report)
    if goal_link is not None:
        payload["goal_link"] = goal_link
    if auto_mw_info is not None:
        payload["auto_mw"] = auto_mw_info
    # Delivery stages (matched -> rendered -> dispatched), persisted beside the prompt so
    # 'run' can prove the launched prompt is the rendered one. Disabled middleware renders
    # and records nothing.
    delivery = (auto_mw_info or {}).get("delivery")
    if not isinstance(delivery, dict):
        delivery = middleware.build_delivery_stages(
            enabled=_auto_mw_enabled(), matched=[], render=None, recorded=[],
            prompt_path=prompt_path, surface="cli",
        )
    middleware.write_delivery_record(prompt_path, delivery, diagnostic=record_diagnostic)
    payload["lesson_delivery"] = delivery
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        verb = "Adopted" if arguments.adopt else "Cut"
        print(
            f"{verb} {task.project}/{task.task_id} on {task.branch} "
            f"({task.worktree}) · state={task.state}"
        )
        if port_lease is not None:
            print(f"  port lease: {port_lease.env_var}={port_lease.port} ({port_lease.compose_project})")
    return 0



def _update(arguments: argparse.Namespace) -> int:
    if arguments.clear_allow and (arguments.allow or getattr(arguments, "add_allow", None)):
        raise ValueError("Cannot combine --clear-allow with --allow or --add-allow.")
    if arguments.clear_acceptance and arguments.acceptance:
        raise ValueError("Cannot combine --clear-acceptance with --acceptance.")
    if arguments.allow and getattr(arguments, "add_allow", None):
        raise ValueError("Use either --allow (replace in full) or --add-allow (append), not both.")

    actor = (
        getattr(arguments, "actor", None)
        or resolve_setting("ACTOR")
        or os.environ.get("HERDR_PANE_ID")
        or "cli"
    ).strip()
    replaced_warning: dict[str, Any] | None = None
    scope_creep_warning = None

    with _open_machine(arguments.db, arguments.state_out) as machine:
        task = machine.find_task(arguments.task_id, project=arguments.project)
        events = machine.get_events(task.project, task.task_id)
        if task.state in ("running", "verifying", "reviewing") and (
            arguments.allow is not None or getattr(arguments, "add_allow", None) is not None
            or arguments.clear_allow or arguments.acceptance is not None or arguments.clear_acceptance
        ):
            amendment_count = sum(ev.source.startswith("update:") for ev in events) + 1
            scope_creep_warning = {
                "amendment_count": amendment_count, "state": task.state,
                "message": f"Post-cut scope amendment #{amendment_count} while task is {task.state}; prefer freezing scope at cut and routing new asks to backlog or a follow-up packet.",
            }
        prev_allow = list(task.allowed_paths)
        prev_actor = "cut"
        for ev in reversed(events):
            if ev.source.startswith("update:"):
                prev_actor = ev.source.split(":", 1)[1]
                break

        allowed_arg: tuple[str, ...] | None = None
        if arguments.clear_allow:
            allowed_arg = ()
        elif getattr(arguments, "add_allow", None):
            merged_allow = list(dict.fromkeys([*prev_allow, *arguments.add_allow]))
            allowed_arg = tuple(merged_allow)
        elif arguments.allow:
            allowed_arg = tuple(dict.fromkeys(arguments.allow))
            if prev_allow and list(allowed_arg) != prev_allow:
                replaced_warning = {
                    "previous_allow": prev_allow,
                    "previous_actor": prev_actor,
                    "new_allow": list(allowed_arg),
                }

        new_base_ref = None
        new_base_sha = None
        if getattr(arguments, "base", None):
            wt_check = Path(task.worktree) if task.worktree else Path(task.repo_root)
            resolved = subprocess.run(
                ["git", "-C", str(wt_check), "rev-parse", "--verify", f"{arguments.base}^{{commit}}"],
                capture_output=True, text=True,
            )
            if resolved.returncode != 0:
                raise VerificationError(f"Cannot resolve --base {arguments.base!r} in {wt_check}")
            new_base_ref = arguments.base
            new_base_sha = resolved.stdout.strip()
        updated = machine.update_task_contract(
            task.project,
            task.task_id,
            acceptance_cmd=arguments.acceptance,
            clear_acceptance=arguments.clear_acceptance,
            allowed_paths=allowed_arg,
            tier=arguments.tier,
            model=arguments.model,
            base_ref=new_base_ref,
            base_sha=new_base_sha,
            source=f"update:{actor}",
            audit_note=f"allow={list(allowed_arg) if allowed_arg is not None else prev_allow}",
        )
        wt = Path(updated.worktree) if updated.worktree else default_worktree_path(Path(updated.repo_root), updated.task_id)
        contract_path = wt.parent / f"{updated.task_id}.ocx.json"
        if contract_path.parent.is_dir():
            updated_contract = build_contract(
                task_id=updated.task_id,
                project=updated.project,
                repo_root=updated.repo_root,
                goal=updated.goal,
                base_ref=updated.base_ref,
                base_sha=updated.base_sha,
                branch=updated.branch,
                worktree=updated.worktree,
                acceptance_cmd=updated.acceptance_cmd,
                allowed_paths=updated.allowed_paths,
                tier=updated.tier,
                executor=updated.executor if is_canonical_harness(updated.executor, custom=load_config(getattr(arguments, "config_path", None)).harnesses) else "claude",
                model=updated.model or None,
            )
            save_contract(updated_contract, contract_path)

    if scope_creep_warning and not arguments.json:
        print(scope_creep_warning["message"], file=sys.stderr)
    if replaced_warning and not arguments.json:
        print(
            f"Warning: replaced previous --allow list {replaced_warning['previous_allow']} "
            f"(last set by {replaced_warning['previous_actor']}). Pass --add-allow to append instead.",
            file=sys.stderr,
        )
    if arguments.json:
        out_dict = updated.to_dict()
        if scope_creep_warning:
            out_dict["scope_creep_warning"] = scope_creep_warning
        if replaced_warning:
            out_dict["replaced_warning"] = replaced_warning
        print(json.dumps(out_dict, ensure_ascii=False))
    else:
        print(
            f"Updated {updated.project}/{updated.task_id} · "
            f"tier={updated.tier} allow={list(updated.allowed_paths)} "
            f"acceptance={updated.acceptance_cmd!r}"
        )
    return 0

def _amend(arguments: argparse.Namespace) -> int:
    reason = (arguments.reason or "").strip()
    if not reason:
        raise ValueError("--reason must be non-empty")
    if arguments.allow and arguments.add_allow:
        raise ValueError("Use either --allow (replace in full) or --add-allow (append), not both.")
    if not (arguments.allow or arguments.add_allow or arguments.acceptance is not None
            or arguments.base_sha or arguments.base_ref or getattr(arguments, "tier", None) is not None):
        raise ValueError(
            "Nothing to amend: pass --allow, --add-allow, --acceptance, --base-sha, --base-ref, or --tier."
        )
    with _open_machine(arguments.db, arguments.state_out) as machine:
        task = machine.find_task(arguments.task_id, project=arguments.project)
        wt = Path(task.worktree) if task.worktree else default_worktree_path(Path(task.repo_root), task.task_id)
        git_dir = wt if wt.is_dir() else Path(task.repo_root)
        for flag, value in (("--base-sha", arguments.base_sha), ("--base-ref", arguments.base_ref)):
            if value:
                resolved = subprocess.run(
                    ["git", "-C", str(git_dir), "rev-parse", "--verify", f"{value}^{{commit}}"],
                    capture_output=True, text=True,
                )
                if resolved.returncode != 0:
                    raise VerificationError(f"Cannot resolve {flag} {value!r} in {git_dir}")
        updated, diff = machine.amend_task_contract(
            task.project,
            task.task_id,
            reason=reason,
            allowed_paths=tuple(arguments.allow) if arguments.allow else None,
            add_allowed_paths=tuple(arguments.add_allow) if arguments.add_allow else None,
            acceptance_cmd=arguments.acceptance,
            base_sha=arguments.base_sha,
            base_ref=arguments.base_ref,
            tier=getattr(arguments, "tier", None),
            contract_path=wt.parent / f"{task.task_id}.ocx.json",
        )
    if arguments.json:
        print(json.dumps({"task": updated.to_dict(), "amendment": diff}, ensure_ascii=False))
    else:
        print(
            f"Amended {updated.project}/{updated.task_id} · allow={list(updated.allowed_paths)} "
            f"acceptance={updated.acceptance_cmd!r} base={updated.base_ref}@{(updated.base_sha or '-')[:12]} · {reason}"
        )
    return 0


def _positive_float_arg(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"expected a positive number, got {value!r}") from error
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError(f"expected a positive number, got {value!r}")
    return parsed


def _positive_int_arg(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}") from error
    if parsed < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}")
    return parsed


def _codex_mcp_kwargs(adapter: Any, cfg: Any, project: str | None) -> dict[str, Any]:
    """Launch-plan kwargs that drop unlisted MCP servers; only Codex adapters accept them."""
    if not isinstance(adapter, CodexAdapter):
        return {}
    allowlist = _effective_mcp_allowlist(cfg, project)
    return {"mcp_allowlist": allowlist} if allowlist else {}


_BROWSER_EXECUTOR_KINDS = frozenset(("codex", "claude", "agy", "gemini"))


def _executor_browser_kwargs(adapter: Any, cfg: Any, project: str | None) -> dict[str, Any]:
    """Built-in executor browser options; custom manifests retain their own interface."""
    if adapter.kind not in _BROWSER_EXECUTOR_KINDS:
        return {}
    return {"browser_mcp_server": resolve_browser_mcp_server(cfg, project),
            **_codex_mcp_kwargs(adapter, cfg, project)}


def _live_contract_fingerprint(machine: Any, task: Any, cfg: Any) -> str | None:
    """The task's contract fingerprint as stored now (None when the task is gone)."""
    fresh = machine.get_task(task.project, task.task_id)
    return contract_fingerprint_for_task(fresh, cfg) if fresh is not None else None


def _launch_claimed_inplace(
    arguments: argparse.Namespace, backend: Any, plan: Any, *, launch_id: str, project: str, task_id: str,
    running_fields: dict[str, Any], mark_dispatched: Callable[[str], None],
    contract_fingerprint_fn: Callable[[Any], str | None],
    planner_owner: tuple[str, str] | None = None,
) -> tuple[Any, Any]:
    """Run a claimed nested in-place worker; returns (handle, task after the running transition).

    Only once the backend confirms the process started (on_launch) is the claim confirmed, the
    task moved to running (this run is the single writer) and the launch marked dispatched.
    The confirmation, the running transition and the planner return address (`planner_owner`,
    never written before the claim succeeded) are one BEGIN IMMEDIATE write, made only while
    the live task still has the claimed attempt and exact contract and is launchable: a
    planner hold, cancel/archive or same-attempt amendment committed after the claim refuses
    it. If on_launch fails, the backend stops and reaps the worker; a task this launch already
    moved to running is failed, and the claim's outcome is recorded. A launch that never
    started records the claim's outcome and nothing else.
    """
    started: list[Any] = []
    claimed_attempt_id = running_fields.get("expected_attempt_id")

    def on_launch(_pid: Any = None) -> None:
        if started:
            return
        with _open_machine(arguments.db, arguments.state_out) as owner:
            write_planner = bool(planner_owner and planner_owner[0]) and _ensure_planner_columns(owner.connection)

            def confirm_under_lock(current: Any) -> None:
                # Runs inside the running transition's BEGIN IMMEDIATE, on the live row.
                try:
                    live_fp = contract_fingerprint_fn(current)
                except Exception:  # cannot prove the contract: fail closed
                    live_fp = None
                confirm_launch_claim(
                    owner.connection, launch_id, actor="cli:run:inplace", live_task=current,
                    live_contract_fingerprint=live_fp, in_transaction=True,
                )
                if write_planner:
                    owner.connection.execute(
                        "UPDATE tasks SET planner_pane_id = ?, planner_session = ? "
                        "WHERE project = ? AND task_id = ? AND attempt_id = ?",
                        (planner_owner[0], planner_owner[1] or None, project, task_id, int(current.attempt_id or 1)),
                    )

            # Commit first and record the committed running transition before publishing: a
            # snapshot publication error must still trigger the failed recovery below.
            started.append(owner.transition_task(
                project, task_id, "running", publish=False, before_commit=confirm_under_lock, **running_fields,
            ))
            owner.publish_state()
        mark_dispatched("cli:run:inplace")

    # CP04 final authorization: the nested worker's claimed (single-use, already spent) launch
    # passes the shared pre-spawn fence immediately before the process starts. A `goal stop`
    # committed after the claim (even followed by a resume) refuses here: zero processes, the
    # claim's outcome recorded. A stop committed after this fence finds the launch visible as
    # claimed and then confirmed: the started worker is never refused or killed.
    try:
        with _open_machine(arguments.db, arguments.state_out) as owner:

            def live_fingerprint() -> str | None:
                current = owner.get_task(project, task_id)
                return contract_fingerprint_fn(current) if current is not None else None

            fence_claimed_launch(
                owner.connection, launch_id, expected={"role": "worker", "executor": plan.executor},
                actor="cli:run:inplace", contract_fingerprint_fn=live_fingerprint,
            )
    except GovernanceError as refused:
        _record_worker_outcome(arguments, launch_id, "refused", f"{refused.code}: {refused.detail}")
        raise
    try:
        handle = backend.launch(plan, task_id=task_id, wait=True, on_launch=on_launch)
    except BaseException as error:
        if started:
            # This launch moved the task to running, but its worker was stopped: never leave it there.
            try:
                with _open_machine(arguments.db, arguments.state_out) as owner:
                    owner.transition_task(
                        project, task_id, "failed", source="exit:inplace",
                        reason=f"launch confirmation failed: {type(error).__name__}: {error}"[:500],
                        herdr_pane_id="", herdr_state="closed", expected_from_states=("running",),
                        expected_attempt_id=claimed_attempt_id,
                    )
            except StaleAttemptError:
                pass  # a replacement attempt owns the task now; never fail or detach it
            except Exception as recover_error:  # report, never mask the original failure
                print(f"warning: {project}/{task_id} not moved out of running: {recover_error}", file=sys.stderr)
        _record_worker_outcome(arguments, launch_id, "error", f"{type(error).__name__}: {error}")
        raise
    if not started:
        _record_worker_outcome(arguments, launch_id, "not_launched", "the backend never confirmed a process start")
    return handle, (started[0] if started else None)


def _current_herdr_session() -> str | None:
    """The Herdr session this process runs in (HERDR_SESSION, injected by the pool launcher)."""
    return (os.environ.get("HERDR_SESSION") or "").strip() or None


def _raise_if_goal_stopped(machine: Any, task: Any) -> None:
    """CP04 pre-launch refusal: the task's linked goal is stopped (zero processes start)."""
    problem = goal_stop_problem(machine.connection, task.project, task.task_id)
    if problem is not None:
        raise GovernanceError(*problem)


def _goal_stop_fence(machine: Any) -> Callable[[Any], None]:
    """A `before_commit` fence: refuse (roll back) a running transition when the goal is stopped."""

    def fence(current: Any) -> None:
        _raise_if_goal_stopped(machine, current)

    return fence


def _authorize_direct_worker(
    machine: Any, task: Any, cfg: Any, plan: Any, *, actor: str, live_worker_check: bool = True,
    issued_task_state: str | None = None,
) -> Any:
    """CP04 final launch authorization of a direct worker (inplace, subprocess, container, herdr,
    tmux or any generic backend), called immediately before its process can start.

    The shared issue -> claim -> consume boundary (`authorize_direct_launch`): each step runs
    in BEGIN IMMEDIATE against the live goal stop/version fence, the live task row and the
    second-worker conflict, so a `goal stop` committed at any point of the launch preparation
    refuses here with an audited refused claim and zero processes. An admitted launch is
    visible to `goal stop` as `claimed` (uncertain) until it is confirmed (live).
    """
    return authorize_direct_launch(
        machine.connection, project=task.project, task_id=task.task_id,
        attempt_id=int(task.attempt_id or 1), contract_fingerprint=contract_fingerprint_for_task(task, cfg),
        role="worker", executor=plan.executor, claimed_by=actor,
        issued_task_state=issued_task_state if issued_task_state is not None else task.state,
        contract_fingerprint_fn=lambda: _live_contract_fingerprint(machine, task, cfg),
        live_worker_check=live_worker_check,
    )


def _confirm_direct_claim(
    arguments: argparse.Namespace, claim: Any, *, actor: str, running: dict[str, Any] | None = None,
) -> bool:
    """Confirm a consumed direct launch claim once its process started (no goal re-check: a
    process that started before a stop is live and is never refused or killed here).

    With `running` (transition_task keyword arguments of a blocking launch) the confirmation
    and the task's running transition are one BEGIN IMMEDIATE write, made before the backend
    waits for the process to exit, so a confirmed worker never sits `queued`. When that
    transition cannot apply (the task left its launch state or attempt), the claim is still
    confirmed on its own. Returns whether this call moved the task to running. Never raises.
    """
    moved: list[bool] = []
    if running is not None:
        try:
            with _open_machine(arguments.db, arguments.state_out) as owner:

                def confirm_under_lock(_current: Any) -> None:
                    current_claim = get_launch_claim(owner.connection, claim.launch_id)
                    if current_claim is None or current_claim.claim_status != "claimed" or current_claim.outcome:
                        raise GovernanceError("launch_not_claimed", f"{claim.launch_id} is not claimed")
                    confirm_launch_claim(owner.connection, claim.launch_id, actor=actor, in_transaction=True)
                    moved.append(True)

                fields = dict(running)
                project, task_id = fields.pop("project"), fields.pop("task_id")
                try:
                    owner.transition_task(
                        project, task_id, "running", publish=False, before_commit=confirm_under_lock, **fields,
                    )
                except Exception:
                    moved.clear()  # a raise after before_commit rolled the whole write back
                    raise
                if moved:
                    owner.publish_state()
        except Exception as error:  # the process started: fall back to the plain confirmation
            print(f"warning: {claim.launch_id} running transition not recorded at launch: {error}", file=sys.stderr)
    try:
        with _open_machine(arguments.db, arguments.state_out) as owner:
            current = get_launch_claim(owner.connection, claim.launch_id)
            if current is not None and current.claim_status == "claimed" and current.outcome is None:
                confirm_launch_claim(owner.connection, claim.launch_id, actor=actor)
    except (GovernanceError, sqlite3.Error) as error:
        print(f"warning: launch claim {claim.launch_id} not confirmed: {error}", file=sys.stderr)
    return bool(moved)


class _ReplacementOwnsTask(Exception):
    """A failing launch's recovery found another worker owning the attempt (skip the failure)."""


# Claim refusals that mean the task is no longer the one this run launched (another owner, a new
# attempt, an amended contract, a missing or non-launchable task): refused, never parked.
_REPLACEMENT_NOT_OURS_CODES = frozenset({
    "worker_already_live", "attempt_changed", "stale_attempt", "contract_changed", "task_missing",
    "task_not_found", "task_not_launchable",
})


class _ContractChangedInFlight(Exception):
    """The task's contract no longer matches the one a waited run launched under (refused in the write)."""


class _SettleSatisfied(Exception):
    """The task already holds the state a settle would write, set by this launch's own worker hook."""


def _is_worker_hook_source(source: str) -> bool:
    """The hook-source convention of the state machine: a worker's own Stop/SessionEnd/notify hook."""
    return source.startswith("hook") or source.endswith("_hook") or source.endswith("_notify")


def _task_event_watermark(connection: sqlite3.Connection, project: str, task_id: str) -> int:
    """The newest task_events id of the task (0 when none): taken just before a worker launch."""
    row = connection.execute(
        "SELECT COALESCE(MAX(event_id), 0) FROM task_events WHERE project = ? AND task_id = ?", (project, task_id),
    ).fetchone()
    return int(row[0] or 0)


def _worker_hook_owns_state(connection: sqlite3.Connection, current: Any, *, watermark: int) -> bool:
    """True when a ready_to_merge/failed task got there only through this launch's worker hooks.

    Reads the task_events written after `watermark` (the launch). Allowed: this run's own launch
    bookkeeping (`run:*` rows into running, or metadata-only rows that keep the state) and worker-hook
    rows that end in running, needs_you, ready_to_merge or failed. A worker's own Notification hook
    moves a running task to needs_you for a moment (a permission prompt) and its Stop or SessionEnd
    hook then moves it on, so those intermediate needs_you rows are allowed; the state the task holds
    now must still be ready_to_merge or failed. Any other row, such as a planner, user or CLI change,
    means the task is no longer this launch's to settle. The last hook row must be the state the task
    holds now.
    """
    if current.state not in ("ready_to_merge", "failed"):
        return False
    rows = connection.execute(
        "SELECT from_state, to_state, source FROM task_events WHERE project = ? AND task_id = ? "
        "AND event_id > ? ORDER BY event_id",
        (current.project, current.task_id, int(watermark)),
    ).fetchall()
    last_hook_state: str | None = None
    for from_state, to_state, source in rows:
        source = str(source or "")
        if source.startswith("run:") and (to_state == "running" or from_state == to_state):
            continue
        if _is_worker_hook_source(source) and to_state in ("running", "needs_you", "ready_to_merge", "failed"):
            last_hook_state = to_state
            continue
        return False
    return last_hook_state == current.state


def _recover_failed_launch(
    arguments: argparse.Namespace, claim: Any, running: dict[str, Any] | None, outcome: str, failure: str, *,
    actor: str, source: str, launch_task_id: str,
) -> bool:
    """Settle a failed launch's claim and fail the task it moved to running, atomically (CP04).

    With `running` (this launch moved the task to running) ONE `transition_task(..., "failed",
    before_commit=...)` BEGIN IMMEDIATE write re-reads the task, requires the claim's attempt
    (`expected_attempt_id`) and `running` (`expected_from_states`), and -- inside the fence --
    refuses when another unresolved worker claim of the attempt or an active binding of
    another launch exists (a replacement owns the task). Only then are the claim's outcome and
    the `failed` transition committed together. When a replacement owns the task (or the
    task left running/its attempt), the task and the replacement's binding are left untouched
    and ONLY this claim's outcome is recorded. Returns whether the task was failed. Never raises.
    """
    failed = False
    if claim is not None and running is not None:
        try:
            with _open_machine(arguments.db, arguments.state_out) as owner:
                attempt = running.get("expected_attempt_id")

                def fence_and_settle(current: Any) -> None:
                    problem = worker_replacement_problem(
                        owner.connection, project=current.project, task_id=current.task_id,
                        attempt_id=int(current.attempt_id or 1), launch_id=claim.launch_id,
                    )
                    if problem is not None:
                        raise _ReplacementOwnsTask(problem)
                    if settle_launch_claim_in_transaction(
                        owner.connection, claim.launch_id, outcome, failure[:500], actor=actor,
                    ) is None:
                        raise _ReplacementOwnsTask(f"launch claim {claim.launch_id} was already settled")

                owner.transition_task(
                    running["project"], running["task_id"], "failed", source=source,
                    reason=f"launch failed: {failure}"[:500], expected_from_states=("running",),
                    expected_attempt_id=attempt, before_commit=fence_and_settle,
                )
                failed = True
        except (_ReplacementOwnsTask, StaleAttemptError, InvalidTransitionError):
            pass  # the task is no longer this launch's to fail: settle only the claim below
        except Exception as recover_error:
            print(f"warning: {launch_task_id} not moved out of running: {recover_error}", file=sys.stderr)
    elif running is not None:
        try:
            with _open_machine(arguments.db, arguments.state_out) as owner:
                owner.transition_task(
                    running["project"], running["task_id"], "failed", source=source,
                    reason=f"launch failed: {failure}"[:500], expected_from_states=("running",),
                    expected_attempt_id=running.get("expected_attempt_id"),
                )
                failed = True
        except StaleAttemptError:
            pass
        except Exception as recover_error:
            print(f"warning: {launch_task_id} not moved out of running: {recover_error}", file=sys.stderr)
    if not failed:
        _settle_direct_claim(arguments, claim, outcome, failure, actor=actor)
    return failed


def _settle_direct_claim(
    arguments: argparse.Namespace, claim: Any, outcome: str, reason: str, *, actor: str,
) -> None:
    """Record a direct launch claim's outcome once (never confirms; never replays the claim)."""
    if claim is None:
        return
    try:
        with _open_machine(arguments.db, arguments.state_out) as owner:
            _settle_launch_claim(owner, claim, outcome, reason, actor=actor, confirm=False)
    except sqlite3.Error as error:
        print(f"warning: launch claim {claim.launch_id} outcome not recorded: {error}", file=sys.stderr)


def _authorize_governed_reviewer(
    machine: Any, task: Any, cfg: Any, *, claimed_by: str, contract_fp: str | None = None,
    executor: str = "critic",
) -> Any:
    """CP04 final authorization of a critic process that has no other launch claim (the autofix
    critic and the loop critic): issue -> claim -> consume a reviewer claim right before the
    critic starts, against the live goal stop/version fence. Raises GovernanceError."""
    fingerprint = contract_fp if contract_fp is not None else contract_fingerprint_for_task(task, cfg)
    return authorize_direct_launch(
        machine.connection, project=task.project, task_id=task.task_id,
        attempt_id=int(task.attempt_id or 1), contract_fingerprint=fingerprint or "unbound",
        role="reviewer", executor=executor, claimed_by=claimed_by, issued_task_state=task.state,
    )


def _fence_primary_reviewer_claim(machine: Any, claim: Any, *, actor: str) -> None:
    """The primary reviewer's pre-spawn fence, immediately before the critic process starts (CLI
    review and both MCP gate paths). The claimed launch's live goal stop/version fence, task row
    and expiry are re-checked inside BEGIN IMMEDIATE (`fence_claimed_launch`); a refusal is
    audited and raises RoundCapError (zero critic processes)."""
    if claim is None:
        return
    try:
        fence_claimed_launch(
            machine.connection, claim.launch_id, expected={"role": "reviewer", "fallback_from": None},
            actor=actor, required_task_states=("reviewing",),
        )
    except GovernanceError as error:
        refused = RoundCapError(
            f"Reviewer launch refused before any critic started [{error.code}]: {error.detail or error.code}"
        )
        refused.code = error.code  # type: ignore[attr-defined]
        raise refused from error


def _record_worker_outcome(arguments: argparse.Namespace, launch_id: str, outcome: str, reason: str) -> None:
    """Record a nested worker launch's outcome once (separately from the claim itself)."""
    try:
        with _open_machine(arguments.db, arguments.state_out) as owner:
            current = get_launch_claim(owner.connection, launch_id)
            if current is not None and current.outcome is None and current.claim_status in ("claimed", "confirmed"):
                record_launch_outcome(owner.connection, launch_id, outcome, reason, actor="cli:run:inplace")
    except (GovernanceError, sqlite3.Error) as error:
        print(f"warning: launch claim {launch_id} outcome not recorded: {error}", file=sys.stderr)


def _run(arguments: argparse.Namespace) -> int:
    with _open_machine(arguments.db, arguments.state_out) as machine:
        task = machine.find_task(arguments.task_id, project=arguments.project)
        worktree_path = Path(task.worktree) if task.worktree else default_worktree_path(Path(task.repo_root), task.task_id)
        contract_path = worktree_path.parent / f"{task.task_id}.ocx.json"
        prompt_path = worktree_path.parent / f"{task.task_id}.prompt.md"
        run_cfg = load_config(getattr(arguments, "config_path", None))
        # Finding D first: inspected at entry, before the prompt check, dry-run or any early exit.
        run_inspection = _inspect_override_for(task.repo_root, cfg=run_cfg)
        _warn_bad_override(run_inspection, arguments)
        # A nested claimed launch (--launch-id) never writes the planner address before its
        # claim succeeds: it is written with the running transition, bound to the claimed
        # attempt and contract, so a stale handoff can never touch a replacement attempt.
        nested_planner_owner: list[tuple[str, str]] | None = (
            [] if (getattr(arguments, "launch_id", None) or "").strip() else None
        )
        saved_owner = _persist_planner_owner(
            machine, task.project, task.task_id, backend=getattr(arguments, "backend", None),
            persist=not getattr(arguments, "dry_run", False), defer_to=nested_planner_owner)

        if contract_path.exists():
            contract = load_contract(contract_path)
        else:
            contract = build_contract(
                task_id=task.task_id,
                project=task.project,
                repo_root=task.repo_root,
                goal=task.goal,
                base_ref=task.base_ref,
                base_sha=task.base_sha,
                branch=task.branch,
                worktree=str(worktree_path),
                acceptance_cmd=task.acceptance_cmd,
                allowed_paths=task.allowed_paths,
                tier=task.tier,
                executor=task.executor if is_canonical_harness(task.executor, custom=run_cfg.harnesses) else "claude",
                model=task.model or None,
                custom_harnesses=run_cfg.harnesses,
            )

        chosen_prompt_path = arguments.prompt_file if getattr(arguments, "prompt_file", None) is not None else prompt_path
        if getattr(arguments, "prompt_file", None) is not None and not chosen_prompt_path.is_file():
            raise ValueError(f"Prompt file not found: {chosen_prompt_path}")

        run_override = run_inspection.override
        run_registry = build_registry(run_cfg.harnesses)
        # BL-68: a task linked to a stored goal launches only what that goal allows.
        run_policy = load_task_goal_executor_policy(machine.connection, task.project, task.task_id)
        explicit_auto = (arguments.executor or "").strip().lower() == "auto"
        raw_launch_id = (getattr(arguments, "launch_id", None) or "").strip() or None
        raw_failover_reason = (getattr(arguments, "failover_reason", None) or "").strip() or None
        if raw_failover_reason is not None:
            _validate_failover_reason(
                machine, task, arguments, run_registry,
                launch_id=raw_launch_id, failover_reason=raw_failover_reason,
            )
        # The resolver always sees the stored executor and model, so it alone decides what a
        # governing override drops; nothing is withheld from it.
        run_decision = _role_decision(
            "executor", run_inspection, run_cfg, arguments,
            requested_harness=arguments.executor, requested_model=arguments.model,
            stored_executor=contract.executor, stored_model=contract.model,
            failover_reason=raw_failover_reason,
        )
        _emit_override_report(run_decision, as_json=bool(arguments.json), problem_reported=True)
        # "--executor auto" re-routes as in v1.6.0 unless an override governs the executor
        # (then "auto" is unspecified) or --model infers a harness.
        model_infers_harness = bool(
            (arguments.model or "").strip()
            and resolve_role_override(
                "executor", requested_model=arguments.model, override=None, registry=run_registry,
            ).harness is not None
        )
        reroute_auto = explicit_auto and not run_decision.override_applied and not model_infers_harness
        selected_executor = "auto" if reroute_auto else (run_decision.harness or "auto")
        contract_model = None if run_decision.clear_stored_model else contract.model
        run_route_rec = None
        if selected_executor == "auto":
            probe_text = (
                chosen_prompt_path.read_text(encoding="utf-8")
                if chosen_prompt_path.is_file()
                else contract.goal
            )
            run_route_rec = suggest_route(
                machine.connection,
                project=contract.project,
                tier=contract.tier,
                config=run_cfg,
                domain=task.domain,
                profile=getattr(arguments, "profile", None) or task.profile,
                packet_text=probe_text,
                repo_root=Path(contract.repo_root),
                review_rounds=task.review_rounds,
                candidate_lanes=goal_policy_lanes(run_policy, custom_harnesses=run_cfg.harnesses),
            )
            selected_executor = run_route_rec.recommended
        adapter = get_adapter(selected_executor, custom_harnesses=run_cfg.harnesses)
        # A foreign stored model never leaks across an override switch or an explicit-auto reroute.
        if contract_model is not None:
            try:
                stored_canonical = resolve_harness_spec(contract.executor, registry=run_registry)[0].name
            except ValueError:
                stored_canonical = (contract.executor or "").strip().lower()
            if (
                adapter.kind != stored_canonical
                or not model_compatible_with_harness(adapter.kind, contract_model, registry=run_registry)
            ):
                contract_model = None
        # The one decision model (explicit, alias, override, or stored). The stored contract model is
        # already resolved and keeps its v1.6.0 place below profile/routed sources.
        decision_model = (run_decision.model or "").strip() or None
        # Provenance, never string equality: the decision model is the stored one only when no
        # override model, explicit --model, or executor alias model could have produced it.
        override_has_model = bool(
            run_decision.override_applied and run_override is not None
            and override_role_model(run_override, "executor", adapter.kind, registry=run_registry)
        )
        explicit_arg_model = bool(arguments.model and not run_decision.enforced)
        explicit_alias_model = False
        if arguments.executor and not explicit_auto and not run_decision.enforced:
            try:
                explicit_alias_model = bool(resolve_harness_spec(arguments.executor, registry=run_registry)[1])
            except ValueError:
                explicit_alias_model = False
        decision_is_stored = bool(
            decision_model is not None
            and not override_has_model and not explicit_arg_model and not explicit_alias_model
        )
        if decision_model is None or decision_is_stored:
            validated_decision_model = None
        elif arguments.model and getattr(arguments, "model_resolved", False) and decision_model == arguments.model.strip():
            # The pool parent already resolved this model: use it verbatim, never expand it again
            # (daily -> sonnet must not become gpt-6.1-sol inside the pane).
            validated_decision_model = decision_model
        else:
            validated_decision_model = resolve_model_for_harness(
                adapter.kind, decision_model, custom=run_cfg.harnesses,
            )
        profile_model = (
            resolve_profile_model(adapter.kind, arguments.profile, custom=run_cfg.harnesses)
            if getattr(arguments, "profile", None)
            else None
        )
        routed_model = str(run_route_rec.metrics["model"]) if (run_route_rec and run_route_rec.metrics.get("model")) else None
        # Aliases and profile names expand exactly once. Sources already resolved (the decision
        # model, --profile, and the contract model that 'pitloop cut' resolved before storing
        # it) are used as they are: expanding them again would chain user aliases
        # (daily -> sonnet -> gpt-6.1-sol). Only raw sources (the routed model and the harness
        # default) are expanded here, once.
        stored_model_source = contract_model if (decision_is_stored or decision_model is None) else None
        no_override_alias_only = bool(
            not run_decision.override_applied and not explicit_arg_model and explicit_alias_model
        )
        if no_override_alias_only:
            # No override governs: --profile outranks an executor alias's default model.
            model_sources = (
                (profile_model, True), (validated_decision_model, True),
                (routed_model, False), (stored_model_source, True),
                (adapter.default_model, False),
            )
        else:
            model_sources = (
                (validated_decision_model, True), (profile_model, True),
                (routed_model, False), (stored_model_source, True),
                (adapter.default_model, False),
            )
        effective_model, model_resolved = next(
            ((value, resolved) for value, resolved in model_sources if value), (None, True),
        )
        if not model_resolved and isinstance(effective_model, str) and effective_model.strip():
            try:
                effective_model = resolve_model_for_harness(adapter.kind, effective_model, custom=run_cfg.harnesses)
            except ValueError:
                pass
        # Pre-launch cooldown skip (every entry point; a nested claimed child never repeats it). The
        # replacement is resolved for its own harness only: the original model, any override model and
        # the stored contract model never carry over. The active override file is not touched.
        failover_info: dict[str, Any] | None = None
        failover_events: list[dict[str, Any]] = []
        parked_reason: str | None = None
        refused_reason: str | None = None
        def _replacement_model(next_adapter: Any) -> Any:
            """A failover replacement's model: its own profile or default, never the original's."""
            if getattr(arguments, "profile", None):
                return resolve_profile_model(next_adapter.kind, arguments.profile, custom=run_cfg.harnesses)
            next_model = next_adapter.default_model
            if isinstance(next_model, str) and next_model.strip():
                try:
                    next_model = resolve_model_for_harness(next_adapter.kind, next_model, custom=run_cfg.harnesses)
                except ValueError:
                    pass
            return next_model

        def _replacement_problem(name: str) -> str | None:
            """Why the goal policy refuses this failover candidate's (executor, model) pair."""
            # Read again: the goal may have been tightened while the first worker ran.
            policy = load_task_goal_executor_policy(machine.connection, task.project, task.task_id)
            if policy is None:
                return None
            candidate = get_adapter(name, custom_harnesses=run_cfg.harnesses)
            prompt_probe = (
                chosen_prompt_path.read_text(encoding="utf-8")
                if chosen_prompt_path.is_file() else contract.goal
            )
            restricted = bool(
                arguments.restricted or re.search(r"(?im)^\s*CAPABILITIES:\s*restricted\b", prompt_probe)
            )
            sends_for = getattr(candidate, "sends_model_for", None)
            return check_goal_executor_policy(
                policy, candidate.kind, _replacement_model(candidate),
                model_sent=sends_for is None or sends_for(restricted=restricted),
                custom_harnesses=run_cfg.harnesses,
            )

        if raw_launch_id is None:
            active_cooldowns = load_active_cooldowns()
            current_family = cooldown_family_for_harness(
                adapter.kind, custom=run_cfg.harnesses, registry=run_registry,
            )
            cd_entry = active_cooldowns.get(current_family)
            if cd_entry is not None:
                orig_exec = adapter.kind
                policy_refusals: list[str] = []
                next_exec, failover_mode = _select_run_failover_replacement(
                    orig_exec, active_cooldowns, run_cfg, run_inspection, arguments, registry=run_registry,
                    problem=_replacement_problem, refusals=policy_refusals,
                )
                if next_exec is None and policy_refusals:
                    raise GovernanceError(
                        "executor_policy_violation",
                        f"{policy_refusals[0]} ({orig_exec} is cooling down and no allowed replacement remains)",
                    )
                if next_exec is None:
                    # Fail closed before any dry-run output, claim or worker: no cooldown is written
                    # and no existing expiry is extended.
                    soonest = earliest_cooldown_expiry() or cd_entry.expires_at
                    raise ValueError(
                        f"every candidate executor is cooling down: {orig_exec} (family {current_family}) "
                        f"has no healthy replacement; the earliest cooldown ends at {soonest}. "
                        f"Clear it with: pitloop cooldown clear {orig_exec} (or pitloop cooldown clear --all)"
                    )
                run_decision = _role_decision(
                    "executor", run_inspection, run_cfg, arguments,
                    requested_harness=next_exec, requested_model=None,
                    stored_executor=None, stored_model=None, failover_reason="quota_exceeded",
                )
                adapter = get_adapter(next_exec, custom_harnesses=run_cfg.harnesses)
                effective_model = _replacement_model(adapter)
                failover_info = {
                    "from_executor": orig_exec, "to_executor": adapter.kind, "family": current_family,
                    "reason": "cooldown_active", "source": cd_entry.source, "mode": failover_mode,
                    "expires_at": cd_entry.expires_at,
                }
                print(
                    f"pitloop: executor switch {orig_exec} -> {adapter.kind} (reason=cooldown_active "
                    f"source={cd_entry.source} mode={failover_mode} expires_at={cd_entry.expires_at}); "
                    f"clear with: pitloop cooldown clear {orig_exec}",
                    file=sys.stderr,
                )
        run_override_note = (
            run_override.summary()
            if run_override is not None and run_decision.override_applied
            else None
        )
        effective_effort = (
            arguments.effort
            or (str(run_route_rec.metrics["effort"]) if (run_route_rec and run_route_rec.metrics.get("effort")) else None)
            or task.effort
            or "high"
        )
        def _prepare_run_plan(plan_adapter: Any, plan_model: Any, *, takeover_notice: str | None = None) -> Any:
            """Build the contract, delivered prompt, launch plan and author model for one executor.

            The first launch and every reactive replacement go through here, so a replacement
            never drifts from the initial build. A takeover notice is prepended to the delivered
            prompt (inline or pointer) and never written to the on-disk prompt file.
            """
            built_contract = build_contract(
                task_id=contract.task_id,
                project=contract.project,
                repo_root=contract.repo_root,
                goal=contract.goal,
                base_ref=contract.base_ref,
                base_sha=contract.base_sha,
                branch=contract.branch,
                worktree=str(worktree_path),
                acceptance_cmd=contract.acceptance_cmd,
                allowed_paths=contract.allowed_paths,
                tier=contract.tier,
                executor=plan_adapter.kind,
                model=plan_model,
                custom_harnesses=run_cfg.harnesses,
            )
            built_full_prompt = (
                chosen_prompt_path.read_text(encoding="utf-8")
                if chosen_prompt_path.is_file()
                else render_prompt(built_contract)
            )
            built_restricted = bool(
                arguments.restricted
                or re.search(r"(?im)^\s*CAPABILITIES:\s*restricted\b", built_full_prompt)
            )
            built_prompt_text, built_pointer = select_launch_prompt(
                built_contract,
                chosen_prompt_path if chosen_prompt_path.is_file() else None,
                built_full_prompt,
                max_inline_bytes=run_cfg.shunt_max_inline_prompt_bytes,
                inline_prompt=bool(getattr(arguments, "inline_prompt", False)),
            )
            if takeover_notice:
                built_prompt_text = f"{takeover_notice}\n\n{built_prompt_text}"
            built_plan = plan_adapter.build_launch_plan(
                built_contract,
                prompt_text=built_prompt_text,
                prompt_path=chosen_prompt_path if chosen_prompt_path.is_file() else None,
                db_path=arguments.db,
                state_path=arguments.state_out,
                effort=effective_effort,
                restricted=built_restricted,
                attempt_id=_attempt_value(task),
                **_executor_browser_kwargs(plan_adapter, run_cfg, task.project),
            )
            # The saved return address reaches the executor even when this run starts from a plain shell
            # or inside an executor pane (where build_worker_env would fall back to that pane itself).
            # Only an explicit OCX_PLANNER_PANE in the launching environment overrides it.
            explicit_pane = (resolve_setting("PLANNER_PANE") or "").strip()
            if saved_owner[0] and not explicit_pane:
                for prefix in ("OCX_", "PITLOOP_"):  # one value under both names, never two
                    built_plan.env[prefix + "PLANNER_PANE"] = saved_owner[0]
                    if saved_owner[1]:
                        built_plan.env[prefix + "PLANNER_SESSION"] = saved_owner[1]
                    else:
                        built_plan.env.pop(prefix + "PLANNER_SESSION", None)
            elif (
                explicit_pane.startswith("%") and saved_owner[0] == explicit_pane and saved_owner[1]
                and not (resolve_setting("PLANNER_SESSION") or "").strip()
            ):
                # An explicit tmux pane without a server: the planner's own socket completes it.
                for prefix in ("OCX_", "PITLOOP_"):
                    built_plan.env[prefix + "PLANNER_SESSION"] = saved_owner[1]

            # The worker gets every setting under both names with one value (never a conflicting pair);
            # a conflict was already refused at startup, before any claim or launch.
            built_plan.env.update(worker_setting_env(built_plan.env))
            # The model the task records as its author model: a template the launch selects that
            # never sends {model} (e.g. a restricted_argv_template without it) ran an unknown
            # model, so the label is not claimed.
            sends_for = getattr(plan_adapter, "sends_model_for", None)
            built_author_model = built_plan.model if (
                sends_for is None or sends_for(restricted=built_restricted)
            ) else "auto"
            return SimpleNamespace(
                contract=built_contract, full_prompt_text=built_full_prompt, restricted=built_restricted,
                prompt_text=built_prompt_text, used_pointer=built_pointer, plan=built_plan,
                author_model_record=built_author_model,
            )

        prepared = _prepare_run_plan(adapter, effective_model)
        if run_policy is not None:
            # author_model_record is "auto" when the CLI never receives the model (BL-45).
            problem = check_goal_executor_policy(
                run_policy, prepared.plan.executor, prepared.author_model_record,
                custom_harnesses=run_cfg.harnesses,
            )
            if problem is not None:
                raise GovernanceError("executor_policy_violation", problem)
        effective_contract = prepared.contract
        full_prompt_text = prepared.full_prompt_text
        effective_restricted = prepared.restricted
        prompt_text, used_pointer_prompt = prepared.prompt_text, prepared.used_pointer
        plan = prepared.plan
        if run_route_rec is not None:
            machine.update_task_routing(
                task.project,
                task.task_id,
                domain=run_route_rec.metrics.get("domain"),
                complexity_score=run_route_rec.metrics.get("complexity_score"),
                profile=run_route_rec.metrics.get("profile"),
                effort=effective_effort,
                routing_reason=run_route_rec.reason,
            )

        if run_override_note and not arguments.json:
            print(f"override active: {run_override_note}")
        if arguments.dry_run:
            preview = {
                "task_id": task.task_id,
                "project": task.project,
                **({"active_override": run_override_note} if run_override_note else {}),
                **_override_fields(run_decision),
                **_profile_json(),
                "executor": plan.executor,
                "model": plan.model,
                "effort": effective_effort,
                "restricted": effective_restricted,
                "prompt_mode": "pointer" if used_pointer_prompt else "inline",
                "prompt_bytes": len(prompt_text.encode("utf-8")),
                "cwd": plan.cwd,
                "argv": list(plan.argv),
                "herdr_kind": plan.herdr_kind,
                "herdr_args": list(plan.herdr_args),
                "attempt_id": plan.env.get("OCX_ATTEMPT_ID"),
                **({"failover": failover_info} if failover_info is not None else {}),
            }
            if arguments.json:
                print(json.dumps(preview, ensure_ascii=False))
            else:
                print(
                    f"[dry-run] {task.project}/{task.task_id} · "
                    f"executor={plan.executor} model={plan.model} "
                    f"prompt={preview['prompt_mode']}({preview['prompt_bytes']}B) cwd={plan.cwd}"
                    f"{_profile_suffix()}"
                )
            return 0

        cfg = run_cfg
        if not (getattr(arguments, "pool", False) or arguments.backend == "pool") and not (
            (getattr(arguments, "launch_id", None) or "").strip()
        ):
            # CP04: a stopped goal launches nothing. Pool launches refuse through their claim
            # (an audited `refused` claim); a nested claimed run is fenced by its claim.
            _raise_if_goal_stopped(machine, task)
        enforce_task_budget(machine, task.project, task.task_id, spec=cfg.budgets)
        if failover_info is not None:
            _record_failover_event(machine.connection, task, failover_info)
        if _ignored_executor_override(run_inspection, arguments) and not (
            (getattr(arguments, "launch_id", None) or "").strip()
        ):
            # A nested pool child never repeats the audit row its parent already wrote.
            _record_override_bypass_event(machine.connection, task, "run:ignore-override", run_inspection)
        ensure_worktree_trusted(Path(task.repo_root), worktree_path)
        launch_snapshot = _ensure_launch_ref_snapshot(task, worktree_path)
        # Pointer launches fingerprint the on-disk spec; inline launches fingerprint the
        # delivered prompt, including any restricted browser note. The dispatched stage is
        # recorded only after a backend actually accepted the launch (a pane was acquired, a
        # process started), so any failure before that leaves dispatched=false.
        author_model_record = prepared.author_model_record
        launch_prompt = chosen_prompt_path if chosen_prompt_path.is_file() else None
        def _launch_prompt_sha_for(for_plan: Any, pointer: bool) -> Any:
            return (
                hashlib.sha256((for_plan.prompt_text or "").encode("utf-8")).hexdigest()
                if for_plan.executor in _BROWSER_EXECUTOR_KINDS and not pointer
                else middleware.prompt_sha256(launch_prompt)
            )

        launch_prompt_sha_holder = [_launch_prompt_sha_for(plan, used_pointer_prompt)]

        def _mark_dispatched(launcher: str, *, preserve_existing: bool = False) -> None:
            middleware.mark_dispatched(
                prompt_path, dispatched_prompt=launch_prompt, launcher=launcher,
                prompt_sha256=launch_prompt_sha_holder[0], diagnostic=record_diagnostic,
                preserve_existing=preserve_existing,
            )

        def _launch_marked(
            launch_backend: Any, *, wait: bool, launch_task_id: str, claim: Any = None,
            running: dict[str, Any] | None = None,
        ) -> Any:
            """Launch and record dispatched=true at launch confirmation.

            A backend that supports on_launch confirms right after the process/container
            started and before a blocking backend waits on it (so a running or timed-out
            worker still counts as dispatched), and may withhold it when nothing started; any
            other backend is confirmed when launch() returns. A launch that fails before
            starting never records dispatched. With `running` (a blocking generic launch),
            the claim confirmation also moves the task to running before the wait (CP04).
            """
            confirmed: list[bool] = []
            moved_running: list[bool] = []
            claim_actor = f"cli:run:{getattr(launch_backend, 'name', 'backend')}"

            def on_launch(_pid: Any = None) -> None:
                if not confirmed:
                    confirmed.append(True)
                    if claim is not None:
                        # The consumed claim is confirmed only once a process started (CP04).
                        if _confirm_direct_claim(arguments, claim, actor=claim_actor, running=running):
                            moved_running.append(True)
                    _mark_dispatched(claim_actor)

            try:
                launch_params = inspect.signature(launch_backend.launch).parameters
                accepts = "on_launch" in launch_params
                accepts_capture = "capture_output" in launch_params
            except (TypeError, ValueError):
                accepts = False
                accepts_capture = False
            capture_kwargs: dict[str, Any] = {}
            if wait and accepts_capture and getattr(launch_backend, "name", None) == "subprocess":
                # A blocking headless worker's output is captured so its final lines can be read for
                # a quota failure. Deliberate --json difference: a headless child normally inherits
                # stdout, so with --json its output would land on stdout; here it goes to stderr
                # instead, so stdout stays one clean JSON object and no child output is lost.
                capture_kwargs = {
                    "capture_output": True,
                    "forward_stdout": sys.stderr if arguments.json else sys.stdout,
                    "forward_stderr": sys.stderr,
                }
            try:
                if accepts:
                    # The backend owns whether and when the launch is confirmed: one that withholds
                    # on_launch (e.g. docker rejected the startup with 125) is never marked here.
                    launched = launch_backend.launch(
                        plan, task_id=launch_task_id, wait=wait, on_launch=on_launch, **capture_kwargs,
                    )
                else:
                    launched = launch_backend.launch(plan, task_id=launch_task_id, wait=wait)
                    on_launch()  # no launch hook: confirmed when launch() returns
            except BaseException as launch_error:
                failure = f"{type(launch_error).__name__}: {launch_error}"
                # The claim stays unresolved until recovery: its outcome and the conditional
                # running -> failed change commit together, fenced against a replacement worker.
                _recover_failed_launch(
                    arguments, claim, running if moved_running else None, "error", failure,
                    actor=claim_actor, source=f"exit:{getattr(launch_backend, 'name', 'backend')}",
                    launch_task_id=launch_task_id,
                )
                raise
            if claim is not None:
                exit_code = getattr(launched, "exit_code", None)
                if not confirmed:
                    _settle_direct_claim(arguments, claim, "not_launched",
                                         "the backend never confirmed a process start", actor=claim_actor)
                elif wait and exit_code is not None:
                    _settle_direct_claim(
                        arguments, claim, "exited" if exit_code in (0, 130, -2) else "failed",
                        f"worker exit code {exit_code}", actor=claim_actor,
                    )
            return launched

        want_pool = bool(getattr(arguments, "pool", False) or arguments.backend == "pool")
        if want_pool:
            raw_cfg = getattr(arguments, "config_path", None) or (resolve_setting("CONFIG_PATH") or "").strip() or None
            effective_config_path = Path(os.path.abspath(os.path.expanduser(str(raw_cfg)))) if raw_cfg is not None else None
            reserved_panes = {
                t.herdr_pane_id for t in machine.list_tasks(include_archived=False)
                if t.herdr_pane_id and t.state in ("running", "verifying", "reviewing") and t.task_id != task.task_id
            }
            # Refuse before any claim or pane side effect when `pitloop` cannot be resolved.
            pitloop_cmd = resolve_pitloop_command(
                pythonpath=(getattr(plan, "env", None) or {}).get("PYTHONPATH"),
            )
            # One pending, single-use worker launch claim, bound to this attempt and contract.
            pool_claim = issue_launch_claim(
                machine.connection, project=task.project, task_id=task.task_id,
                attempt_id=int(task.attempt_id or 1),
                contract_fingerprint=contract_fingerprint_for_task(task, cfg),
                role="worker", executor=plan.executor, policy_version=LAUNCH_POLICY_VERSION,
                issued_task_state=task.state, actor="cli:run:pool",
            )
            # CP04: a stopped (or re-versioned) goal refuses the still-pending claim, audited,
            # before anything is typed into a pane.
            refuse_launch_claim_if_goal_fenced(machine.connection, pool_claim.launch_id, actor="cli:run:pool")

            def _build_pool_cmd(_pane_id: str) -> list[str]:
                cmd = [
                    *pitloop_cmd,
                    "--db", str(arguments.db),
                    "--state-out", str(arguments.state_out),
                    "run", task.task_id,
                    "--project", task.project,
                    "--backend", "inplace",
                    "--executor", plan.executor,
                    "--model", plan.model, "--model-resolved",
                    "--effort", effective_effort,
                    "--launch-id", pool_claim.launch_id,
                    *(["--failover-reason", "quota_exceeded"] if failover_info is not None else []),
                    *(["--config-path", str(effective_config_path)] if effective_config_path is not None else []),
                ]
                if effective_restricted:
                    cmd.append("--restricted")
                if getattr(arguments, "inline_prompt", False):
                    cmd.append("--inline-prompt")
                if getattr(arguments, "ignore_override", False):
                    cmd.append("--ignore-override")
                if getattr(arguments, "prompt_file", None) is not None:
                    cmd.extend(["--prompt-file", str(arguments.prompt_file)])
                return cmd

            effective_pool_session = resolve_pool_session(
                getattr(arguments, "pool_session", None) or cfg.default_pool_session
            )
            pool_backend = ExecutorPoolBackend(
                tab_substr=resolve_pool_tab(getattr(arguments, "pool_tab", None) or cfg.default_pool_tab),
                session_filter=effective_pool_session,
                reserved_panes=reserved_panes,
                ocx_argv_builder=_build_pool_cmd,
            )
            # Pool handoff is not a launch: the nested in-place run claims this single-use launch
            # atomically and is the single writer of dispatched/running (and the executed model),
            # only once its worker process actually started.
            handoff_warning: str | None = None
            reconciled_status: str | None = None
            try:
                handle = pool_backend.launch(plan, task_id=task.task_id, wait=False)
            except BaseException as launch_error:
                # The nested command may already be typed into the pane (e.g. the backend timed out
                # detecting the agent). Retire the still-pending claim atomically so a delayed
                # command is refused; a claim the nested worker already took is reconciled instead.
                try:
                    reconciled, retired = retire_pending_launch_claim(
                        machine.connection, pool_claim.launch_id,
                        reason=f"pool handoff failed: {type(launch_error).__name__}: {launch_error}",
                        actor="cli:run:pool",
                    )
                except Exception as retire_error:
                    raise launch_error from retire_error
                if retired:
                    raise
                # The shared reconciliation (same as MCP): only a still-pending/claimed or a
                # cleanly confirmed worker is reported; a confirmed worker that failed after its
                # confirmation (or a stale/missing claim) is a launch failure, never retried.
                timed_out = reconcile_pool_handoff(
                    machine.connection, pool_claim.launch_id, project=task.project, task_id=task.task_id,
                    expected_attempt_id=pool_claim.attempt_id,
                )
                if not timed_out.dispatch_ok:
                    raise
                handle = None
                reconciled_status = reconciled.claim_status
                handoff_warning = f"{type(launch_error).__name__}: {launch_error}"
                print(
                    f"warning: pool handoff reported {handoff_warning}, but the nested worker already "
                    f"{reconciled_status} launch {pool_claim.launch_id}; not retrying",
                    file=sys.stderr,
                )
            handoff_status = reconcile_pool_handoff(
                machine.connection, pool_claim.launch_id, project=task.project, task_id=task.task_id,
                expected_attempt_id=pool_claim.attempt_id,
            )
            current = machine.get_task(task.project, task.task_id) or task
            payload = {
                **({"active_override": run_override_note} if run_override_note else {}),
                **_override_fields(run_decision),
                **_profile_json(),
                **({"failover": failover_info} if failover_info is not None else {}),
                "task": current.to_dict(),
                "backend": "pool",
                "handoff": True,
                "launch_id": pool_claim.launch_id,
                "pane_id": handle.pane_id if handle is not None else None,
                "pid": None,
                "exit_code": None,
                **({"reconciled_claim_status": reconciled_status, "handoff_warning": handoff_warning}
                   if reconciled_status is not None else {}),
                "launch_claim_status": handoff_status.claim_status,
                "launched": handoff_status.launched,
                "launch_pending": handoff_status.launch_pending,
                "dispatch_ok": handoff_status.dispatch_ok,
                **({} if handoff_status.dispatch_ok else {
                    "launch_error": f"[{handoff_status.code}] {handoff_status.reason}",
                }),
            }
            if arguments.json:
                print(json.dumps(payload, ensure_ascii=False))
            else:
                print(
                    f"Handed off {current.project}/{current.task_id} to pool "
                    f"(pane {payload['pane_id']}, launch {pool_claim.launch_id}) · executor={plan.executor} "
                    f"state={current.state}"
                    + (f" · launch claim {reconciled_status} by the nested worker" if reconciled_status else "")
                    + _profile_suffix()
                )
            if not handoff_status.dispatch_ok:
                # The nested worker already took and spent this claim but failed (or the claim is
                # stale): a launch failure, never success and never a blind retry.
                print(
                    f"error: pool launch {pool_claim.launch_id} failed [{handoff_status.code}]: "
                    f"{handoff_status.reason}; not retrying",
                    file=sys.stderr,
                )
                return 1
            return 0

        want_spawn = bool(arguments.spawn or arguments.workspace or arguments.herdr_session)
        preferred_backend = "herdr" if (arguments.backend == "auto" and want_spawn) else arguments.backend
        herdr_backend = HerdrBackend(
            workspace_id=arguments.workspace,
            session_name=arguments.herdr_session,
            mode=arguments.herdr_mode,
            direction=arguments.direction,
        )
        tmux_backend = TmuxBackend(
            session_name=getattr(arguments, "tmux_session", None),
            mode=getattr(arguments, "tmux_mode", "split"),
            direction=getattr(arguments, "direction", "right"),
            restricted=effective_restricted,
        )
        try:
            backend = select_backend(
                preferred_backend,
                spawn=want_spawn,
                herdr_backend=herdr_backend,
                subprocess_backend=SubprocessBackend(),
                inplace_backend=InPlaceBackend(),
                container_backend=ContainerBackend(cfg.container),
                tmux_backend=tmux_backend,
            )
        except TypeError:
            backend = select_backend(
                preferred_backend,
                herdr_backend=herdr_backend,
                subprocess_backend=SubprocessBackend(),
                tmux_backend=tmux_backend,
            )

        from .containers import ContainerBackend as _RealContainerBackend
        effective_wait = bool(arguments.wait or isinstance(backend, _RealContainerBackend))
        blocking_foreground_container = isinstance(backend, _RealContainerBackend) and effective_wait

        launch_id = (getattr(arguments, "launch_id", None) or "").strip() or None
        if launch_id is not None and backend.name != "inplace":
            raise ValueError("--launch-id is only valid for the nested in-place run of a pool launch")
        inplace_running_fields: dict[str, Any] = {}
        direct_claim: Any = None
        if backend.name == "inplace" and launch_id is not None:
            # Claim atomically before any worker starts; a refusal launches nothing, marks
            # nothing dispatched and never moves the task to running.
            claim_authorized_launch(
                machine.connection, launch_id=launch_id, role="worker", executor=plan.executor,
                claimed_by="cli:run:inplace", policy_version=LAUNCH_POLICY_VERSION,
                project=task.project, task_id=task.task_id, attempt_id=int(task.attempt_id or 1),
                contract_fingerprint_fn=lambda: _live_contract_fingerprint(machine, task, cfg),
            )
            current_pane = (os.environ.get("HERDR_PANE_ID") or "").strip() or None
            inplace_running_fields = dict(
                source="run:inplace",
                reason=f"launched on {plan.executor} (inplace)",
                herdr_pane_id=current_pane or "",
                herdr_session=_current_herdr_session() if current_pane else None,
                herdr_agent=plan.herdr_kind if current_pane else None,
                herdr_state="working" if current_pane else None,
                backend="inplace",
                executor=plan.executor,
                model=author_model_record,
                expected_attempt_id=int(task.attempt_id or 1),
                rebind=True,  # an owning launch: a new binding version, even on the same pane
            )
            updated = task
            project_name, task_name = task.project, task.task_id
        elif backend.name == "inplace":
            current_pane = (os.environ.get("HERDR_PANE_ID") or "").strip() or None
            # CP04 final authorization, immediately before this process becomes the worker.
            direct_claim = _authorize_direct_worker(machine, task, cfg, plan, actor="cli:run:inplace")
            try:
                updated = machine.transition_task(
                    task.project,
                    task.task_id,
                    "running",
                    source="run:inplace",
                    reason=f"launched on {plan.executor} (inplace)",
                    herdr_pane_id=current_pane or "",
                    herdr_session=_current_herdr_session() if current_pane else None,
                    herdr_agent=plan.herdr_kind if current_pane else None,
                    herdr_state="working" if current_pane else None,
                    backend="inplace",
                    executor=plan.executor,
                    model=author_model_record,
                    rebind=True,
                    before_commit=_goal_stop_fence(machine),
                )
            except BaseException as error:
                _settle_launch_claim(machine, direct_claim, "not_launched", f"{type(error).__name__}: {error}",
                                     actor="cli:run:inplace", confirm=False)
                raise
            project_name, task_name = task.project, task.task_id
        elif blocking_foreground_container:
            # CP04 final authorization, immediately before the container launch sequence.
            direct_claim = _authorize_direct_worker(machine, task, cfg, plan, actor="cli:run:container")
            # Persist running state BEFORE blocking launch so concurrent reconciliation never reaps our live container!
            try:
                updated = machine.transition_task(
                    task.project,
                    task.task_id,
                    "running",
                    source="run:container",
                    reason=f"launched on {plan.executor} (container)",
                    herdr_pane_id="",
                    backend="container",
                    executor=plan.executor,
                    model=author_model_record,
                    rebind=True,
                    # CP04: checked under the running transition's write lock, before any container.
                    before_commit=_goal_stop_fence(machine),
                )
            except BaseException as error:
                _settle_launch_claim(machine, direct_claim, "not_launched", f"{type(error).__name__}: {error}",
                                     actor="cli:run:container", confirm=False)
                raise
            project_name, task_name = task.project, task.task_id
        else:
            # CP04 final authorization of every other direct backend (subprocess, herdr, tmux,
            # generic), immediately before it spawns anything.
            direct_claim = _authorize_direct_worker(machine, task, cfg, plan, actor=f"cli:run:{backend.name}")
            # A blocking launch records running when its process starts, before the wait: a
            # confirmed worker never sits `queued` (invisible to `goal stop` counts).
            early_running = dict(
                project=task.project, task_id=task.task_id, source=f"run:{backend.name}",
                reason=f"launched on {plan.executor} ({backend.name})", backend=backend.name,
                executor=plan.executor, model=author_model_record, expected_from_states=(task.state,),
                expected_attempt_id=int(task.attempt_id or 1), rebind=True,
            ) if effective_wait else None
            # Taken just before the worker can start: a hook of THIS launch may move the task while it runs.
            launch_event_watermark = [_task_event_watermark(machine.connection, task.project, task.task_id)]
            handle = _launch_marked(backend, wait=effective_wait, launch_task_id=task.task_id, claim=direct_claim,
                                    running=early_running)
            headless_reactive = bool(
                effective_wait and handle.exit_code is not None and backend.name == "subprocess"
            )
            if headless_reactive:
                # Adopted below under the ownership fence: a worker hook or a planner may already have
                # moved the task, and neither is overwritten blindly.
                updated = machine.get_task(task.project, task.task_id) or task
            else:
                updated = machine.transition_task(
                    task.project,
                    task.task_id,
                    "running",
                    source=f"run:{handle.backend}",
                    reason=f"launched on {plan.executor} ({handle.backend})",
                    herdr_pane_id=handle.pane_id,
                    herdr_session=getattr(handle, "session", None) if handle.pane_id else None,
                    herdr_agent=plan.herdr_kind if handle.pane_id else None,
                    herdr_state="working" if handle.pane_id else None,
                    backend=handle.backend,
                    executor=plan.executor,
                    model=author_model_record,
                    rebind=True,
                    # A detached worker's pane binding names its launch claim (CP03/CP04): when
                    # `observe_runtime` proves the pane closed, that claim is settled atomically.
                    launch_id=getattr(direct_claim, "launch_id", None) if handle.pane_id else None,
                )
            if effective_wait and handle.exit_code is not None and backend.name != "subprocess":
                final_state = "ready_to_merge" if handle.exit_code == 0 else "failed"
                final_reason = (
                    "worker exited cleanly"
                    if handle.exit_code == 0
                    else f"worker exited with code {handle.exit_code}"
                )
                ref_problem = _finish_turn_ref_check(
                    task, worktree_path, require_snapshot=launch_snapshot is not None,
                )
                if ref_problem and handle.exit_code == 0:
                    final_state, final_reason = "failed", ref_problem[:500]
                updated = machine.transition_task(
                    task.project,
                    task.task_id,
                    final_state,
                    source=f"exit:{handle.backend}",
                    reason=final_reason,
                    expected_from_states=("running",),
                )
            elif effective_wait and handle.exit_code is not None:
                # Headless blocking worker: a non-zero exit whose final output lines carry a quota
                # phrase records an automatic cooldown and hands the same attempt to the next healthy
                # tool. Exit 0 and Ctrl-C (130/-2) never switch. Every re-launch re-checks the goal
                # stop and the task budget, and consumes no review round.
                tried_executors: list[str] = (
                    [failover_info["from_executor"], plan.executor] if failover_info is not None else [plan.executor]
                )
                if failover_info is not None:
                    failover_events.append(failover_info)

                # The identity this run launched under, captured once and never refreshed: a failover
                # only ever continues THIS attempt of THIS contract. A recut or an amendment made while
                # the worker ran is another owner's task, so nothing is prepared or launched for it.
                original_task = task
                expected_attempt = int(original_task.attempt_id or 1)
                expected_contract_fp = contract_fingerprint_for_task(original_task, cfg)
                current_launch_id = getattr(direct_claim, "launch_id", "") or ""

                def _refuse(reason: str) -> Any:
                    """Report a refused state change; the task stays exactly as its live owner left it."""
                    nonlocal refused_reason
                    refused_reason = reason
                    print(f"pitloop: {reason}", file=sys.stderr)
                    return machine.get_task(original_task.project, original_task.task_id) or updated

                def _contract_changed_detail() -> str:
                    """The one refusal wording for an amended contract, whichever step noticed it."""
                    return (
                        f"the contract of {original_task.project}/{original_task.task_id} changed while this "
                        f"run was in flight; worker exited with code {handle.exit_code}; the amended task was "
                        "left untouched; to hand it back, run: "
                        f"pitloop event {original_task.task_id} needs_you --project {original_task.project}"
                    )

                def owned_by_this_launch_now(current: Any) -> bool:
                    """Running, or a ready_to_merge/failed state that only this launch's worker hook wrote."""
                    return current.state == "running" or _worker_hook_owns_state(
                        machine.connection, current, watermark=launch_event_watermark[0],
                    )

                def _settle_task(
                    to_state: str, *, source: str, reason: str, context: str, keep_hook_state: bool = False,
                    **fields: Any,
                ) -> tuple[Any, bool]:
                    """Move the task to `to_state` only while this run's launch still owns it.

                    One BEGIN IMMEDIATE write requires this attempt and refuses when another unresolved
                    worker claim or active binding of the attempt exists (a concurrent run owns the task);
                    that task is never parked, failed or rebound from here. The task is this launch's to
                    settle while it is running, or while it holds a ready_to_merge/failed state that only
                    this launch's own worker hook wrote (the real Stop/SessionEnd hooks run before the
                    launch returns). A planner, user or CLI change is never overwritten. A task already
                    in the target state through its own hook is settled as it is. `keep_hook_state`
                    records the launch fields without leaving a hook-written state.
                    """
                    settle_project, settle_task = original_task.project, original_task.task_id

                    def fence_for(target: str, *, settle_in_place: bool) -> Callable[[Any], None]:
                        def fence(current: Any) -> None:
                            # First, inside the write transaction itself: an amendment that lands after any
                            # earlier read still refuses, even over a state this launch's own hook wrote.
                            if contract_fingerprint_for_task(current, cfg) != expected_contract_fp:
                                raise _ContractChangedInFlight()
                            problem = worker_replacement_problem(
                                machine.connection, project=current.project, task_id=current.task_id,
                                attempt_id=int(current.attempt_id or 1), launch_id=current_launch_id,
                            )
                            if problem is not None:
                                raise _ReplacementOwnsTask(problem)
                            if not owned_by_this_launch_now(current):
                                raise _ReplacementOwnsTask(
                                    f"the task is {current.state}, changed by something other than this run's worker"
                                )
                            if settle_in_place and current.state == target and current.state != "running":
                                raise _SettleSatisfied()
                        return fence

                    try:
                        pre = machine.get_task(settle_project, settle_task)
                        target = to_state
                        if pre is not None and pre.state in ("ready_to_merge", "failed"):
                            if keep_hook_state:
                                target = pre.state
                            elif target != pre.state and target not in ALLOWED_TRANSITIONS[pre.state]:
                                # A hook-written state cannot reach the target in one step: re-open it first.
                                machine.transition_task(
                                    settle_project, settle_task, "running", source=f"run:{backend.name}",
                                    reason="applying this run's outcome to its own worker's hook state",
                                    expected_from_states=(pre.state,), expected_attempt_id=expected_attempt,
                                    before_commit=fence_for("running", settle_in_place=False),
                                )
                        settle_fields = dict(fields)
                        if keep_hook_state and target != "running":
                            reason, source = None, f"run:{backend.name}"
                            settle_fields.pop("rebind", None)
                        return machine.transition_task(
                            settle_project, settle_task, target, source=source, reason=reason,
                            expected_from_states=("running", "ready_to_merge", "failed"),
                            expected_attempt_id=expected_attempt,
                            before_commit=fence_for(target, settle_in_place=not keep_hook_state),
                            **settle_fields,
                        ), True
                    except _SettleSatisfied:
                        return machine.get_task(settle_project, settle_task) or updated, True
                    except _ContractChangedInFlight:
                        return _refuse(
                            f"the task was not moved to {to_state}: {_contract_changed_detail()}"
                        ), False
                    except (_ReplacementOwnsTask, StaleAttemptError, InvalidTransitionError) as owned:
                        return _refuse(
                            f"{context}; the task was not moved to {to_state} because it is no longer this "
                            f"run's to change ({owned})"
                        ), False

                def _park_task(reason: str) -> Any:
                    nonlocal parked_reason
                    result, moved = _settle_task(
                        "needs_you", source="exit:subprocess", reason=reason[:500], context=reason,
                    )
                    if moved:
                        parked_reason = reason
                        print(f"pitloop: {reason}", file=sys.stderr)
                    return result

                # The first worker may already have been moved by its own hook, or by a planner: adopt its
                # launch fields under the same fence instead of overwriting the task.
                updated, adopted = _settle_task(
                    "running", source=f"run:{handle.backend}",
                    reason=f"launched on {plan.executor} ({handle.backend})",
                    context=f"worker exited with code {handle.exit_code}", keep_hook_state=True,
                    backend=handle.backend, executor=plan.executor, model=author_model_record, rebind=True,
                )

                while adopted:
                    exit_code = handle.exit_code
                    ref_problem = _finish_turn_ref_check(
                        task, worktree_path, require_snapshot=launch_snapshot is not None,
                    )
                    if ref_problem:
                        updated, _moved = _settle_task(
                            "failed", source=f"exit:{handle.backend}",
                            reason=ref_problem[:500] if exit_code == 0 else f"worker exited with code {exit_code}",
                            context=f"worker exited with code {exit_code}",
                        )
                        break
                    is_quota_failure = exit_code not in (None, 0, 130, -2) and _quota_signal_in_stderr_or_tail(
                        exit_code, getattr(handle, "stderr", "") or "", getattr(handle, "stdout", "") or "",
                    )
                    if not is_quota_failure:
                        updated, _moved = _settle_task(
                            "ready_to_merge" if exit_code == 0 else "failed",
                            source=f"exit:{handle.backend}",
                            reason="worker exited cleanly" if exit_code == 0 else f"worker exited with code {exit_code}",
                            context=f"worker exited with code {exit_code}",
                        )
                        break
                    orig_exec = plan.executor
                    excerpt = (
                        _stdout_tail(getattr(handle, "stderr", "") or "")
                        or _stdout_tail(getattr(handle, "stdout", "") or "")
                    )[:500]
                    cd_entry = record_quota_cooldown(
                        orig_exec, reason="quota_exceeded", ttl_sec=cfg.default_failover_cooldown_sec,
                        source="automatic", error_excerpt=excerpt, custom=cfg.harnesses, registry=run_registry,
                    )
                    policy_refusals = []
                    next_exec, failover_mode = _select_run_failover_replacement(
                        orig_exec, load_active_cooldowns(), cfg, run_inspection, arguments,
                        registry=run_registry, tried_executors=tried_executors,
                        problem=_replacement_problem, refusals=policy_refusals,
                    )
                    if next_exec is None and policy_refusals:
                        updated = _park_task(
                            f"executor_policy_violation: {policy_refusals[0]} ({orig_exec} hit quota and no "
                            "allowed replacement remains)"
                        )
                        break
                    if next_exec is None:
                        soonest = earliest_cooldown_expiry() or cd_entry.expires_at
                        updated = _park_task(
                            f"quota_exceeded: {orig_exec} (family {cd_entry.family}) hit quota and no healthy "
                            f"replacement is available; earliest cooldown ends at {soonest}. "
                            f"Clear with: pitloop cooldown clear {orig_exec} (or pitloop cooldown clear --all)"
                        )
                        break
                    # The live task must still be the attempt and the contract this run launched under, and
                    # still be this run's to continue, BEFORE anything is prepared or authorized.
                    live_task = machine.get_task(original_task.project, original_task.task_id)
                    if live_task is None or int(live_task.attempt_id or 1) != expected_attempt:
                        updated = _refuse(
                            f"quota_exceeded: {orig_exec} hit quota; no replacement launched because "
                            f"{original_task.project}/{original_task.task_id} is no longer attempt "
                            f"{expected_attempt}; the new attempt was left untouched"
                        )
                        break
                    if contract_fingerprint_for_task(live_task, cfg) != expected_contract_fp:
                        updated = _refuse(
                            f"quota_exceeded: {orig_exec} hit quota; no replacement launched because "
                            f"{_contract_changed_detail()}"
                        )
                        break
                    if not owned_by_this_launch_now(live_task):
                        updated = _refuse(
                            f"quota_exceeded: {orig_exec} hit quota; no replacement launched because the task "
                            f"is {live_task.state}, changed by something other than this run's worker"
                        )
                        break
                    # Budget and goal stop are re-checked before EVERY re-launch.
                    try:
                        _raise_if_goal_stopped(machine, live_task)
                        enforce_task_budget(machine, original_task.project, original_task.task_id, spec=cfg.budgets)
                    except (GovernanceError, BudgetExceededError) as refused:
                        updated = _park_task(
                            f"quota_exceeded: {orig_exec} hit quota; no replacement launched because the "
                            f"re-launch was refused: {refused}"
                        )
                        break
                    next_adapter = get_adapter(next_exec, custom_harnesses=run_cfg.harnesses)
                    next_model = _replacement_model(next_adapter)
                    takeover_notice = (
                        f"The previous harness '{orig_exec}' hit a rate or quota limit and exited. "
                        f"You are '{next_adapter.kind}' taking over: resume cleanly from the existing "
                        "worktree state and do not redo completed work."
                    )
                    prepared = _prepare_run_plan(next_adapter, next_model, takeover_notice=takeover_notice)
                    # The previous worker's claim is already settled; a fresh CP04 claim on the same
                    # attempt authorizes the replacement BEFORE anything is recorded or switched, so a
                    # refusal leaves no phantom switch (a goal stop or a concurrent live worker refuses here).
                    # The claim is bound to the identity captured before the loop, never to a refreshed row,
                    # so a recut or an amendment that lands right here is refused in the claim's own write.
                    try:
                        new_claim = _authorize_direct_worker(
                            machine, original_task, cfg, prepared.plan, actor=f"cli:run:{backend.name}",
                            issued_task_state=live_task.state,
                        )
                    except GovernanceError as refused:
                        refused_code = getattr(refused, "code", None)
                        if refused_code == "worker_already_live":
                            # Another run now owns this task: touch nothing it owns.
                            updated = _refuse(
                                f"quota_exceeded: {orig_exec} hit quota; no replacement launched because another "
                                f"worker is already live on {original_task.project}/{original_task.task_id}: "
                                f"{refused}; the task was left running for that worker"
                            )
                        elif refused_code == "contract_changed":
                            updated = _refuse(
                                f"quota_exceeded: {orig_exec} hit quota; no replacement launched because "
                                f"{_contract_changed_detail()}"
                            )
                        elif refused_code in _REPLACEMENT_NOT_OURS_CODES:
                            # A new attempt, an amended contract or a task that is gone: never park it.
                            updated = _refuse(
                                f"quota_exceeded: {orig_exec} hit quota; no replacement launched because the "
                                f"task is no longer what this run launched: {refused}; it was left untouched"
                            )
                        else:
                            updated = _park_task(
                                f"quota_exceeded: {orig_exec} hit quota; no replacement launched because the "
                                f"re-launch was refused: {refused}"
                            )
                        break
                    direct_claim = new_claim
                    current_launch_id = direct_claim.launch_id
                    tried_executors.append(next_exec)
                    run_decision = _role_decision(
                        "executor", run_inspection, run_cfg, arguments,
                        requested_harness=next_exec, requested_model=None,
                        stored_executor=None, stored_model=None, failover_reason="quota_exceeded",
                    )
                    run_override_note = None  # the override file stays as it is; its model never leaks
                    adapter, effective_model = next_adapter, next_model
                    effective_contract = prepared.contract
                    effective_restricted = prepared.restricted
                    prompt_text, used_pointer_prompt = prepared.prompt_text, prepared.used_pointer
                    plan = prepared.plan
                    author_model_record = prepared.author_model_record
                    launch_prompt_sha_holder[0] = _launch_prompt_sha_for(plan, used_pointer_prompt)
                    failover_info = {
                        "from_executor": orig_exec, "to_executor": adapter.kind, "family": cd_entry.family,
                        "reason": "quota_exceeded", "source": "automatic", "mode": failover_mode,
                        "expires_at": cd_entry.expires_at,
                    }
                    failover_events.append(failover_info)
                    _record_reactive_failover_event(machine.connection, original_task, failover_info)
                    print(
                        f"pitloop: executor switch {orig_exec} -> {adapter.kind} (reason=quota_exceeded "
                        f"source=automatic mode={failover_mode} expires_at={cd_entry.expires_at}); "
                        f"clear with: pitloop cooldown clear {orig_exec}",
                        file=sys.stderr,
                    )
                    early_running = dict(
                        project=task.project, task_id=task.task_id, source=f"run:{backend.name}",
                        reason=f"launched on {plan.executor} ({backend.name})", backend=backend.name,
                        executor=plan.executor, model=author_model_record,
                        # Running, or the ready_to_merge/failed state this launch's own worker hook wrote
                        # (already verified above); a planner-set state was refused before this point.
                        expected_from_states=(live_task.state,),
                        expected_attempt_id=expected_attempt, rebind=True,
                    )
                    launch_event_watermark[0] = _task_event_watermark(
                        machine.connection, original_task.project, original_task.task_id,
                    )
                    try:
                        handle = _launch_marked(
                            backend, wait=True, launch_task_id=task.task_id, claim=direct_claim,
                            running=early_running,
                        )
                    except BaseException as relaunch_error:
                        # _launch_marked already settled this launch's claim; the task is failed only
                        # while no other worker owns the attempt.
                        _settle_task(
                            "failed", source="exit:subprocess",
                            reason=f"replacement launch failed: {relaunch_error}"[:500],
                            context=f"replacement launch failed: {relaunch_error}",
                        )
                        raise
                    # The replacement's own worker hook may already have moved the task (a Stop or
                    # SessionEnd before launch() returned): keep that state, record the launch fields, and
                    # let the loop judge the exit. Anything else that moved the task is refused here.
                    updated, moved = _settle_task(
                        "running", source=f"run:{handle.backend}",
                        reason=f"launched on {plan.executor} ({handle.backend})",
                        context=f"replacement {plan.executor} exited with code {handle.exit_code}",
                        keep_hook_state=True,
                        backend=handle.backend, executor=plan.executor, model=author_model_record, rebind=True,
                    )
                    if not moved:
                        break

    if blocking_foreground_container:
        try:
            handle = _launch_marked(backend, wait=True, launch_task_id=task_name, claim=direct_claim)
        except BaseException as exc:
            with _open_machine(arguments.db, arguments.state_out) as machine:
                try:
                    machine.transition_task(
                        project_name,
                        task_name,
                        "failed",
                        source="exit:container",
                        reason=f"container launch failed: {exc}",
                        expected_from_states=("running",),
                    )
                except TaskNotFoundError:
                    pass
            raise
        with _open_machine(arguments.db, arguments.state_out) as machine:
            final_state = "ready_to_merge" if handle.exit_code == 0 else "failed"
            final_reason = (
                "worker exited cleanly"
                if handle.exit_code == 0
                else f"worker exited with code {handle.exit_code}"
            )
            ref_problem = _finish_turn_ref_check(
                task, worktree_path, require_snapshot=launch_snapshot is not None,
            )
            if ref_problem and handle.exit_code == 0:
                final_state, final_reason = "failed", ref_problem[:500]
            try:
                updated = machine.transition_task(
                    project_name,
                    task_name,
                    final_state,
                    source="exit:container",
                    reason=final_reason,
                    expected_from_states=("running",),
                )
            except TaskNotFoundError:
                pass

    if backend.name == "inplace":
        if not arguments.json:
            mode_tag = " · restricted" if effective_restricted else ""
            print(
                f"▸ pitloop · {project_name}/{task_name} · {plan.executor} ({plan.model}){mode_tag}{_profile_suffix()}\n"
                f"  cwd: {plan.cwd}",
                flush=True,
            )
        worker_started = True
        if launch_id is None:
            handle = _launch_marked(backend, wait=True, launch_task_id=task_name, claim=direct_claim)
        else:
            handle, claimed_running = _launch_claimed_inplace(
                arguments, backend, plan, launch_id=launch_id, project=project_name, task_id=task_name,
                running_fields=inplace_running_fields, mark_dispatched=_mark_dispatched,
                contract_fingerprint_fn=lambda current: contract_fingerprint_for_task(current, cfg),
                planner_owner=(nested_planner_owner or [None])[0],
            )
            worker_started = claimed_running is not None
            if claimed_running is not None:
                updated = claimed_running
        # The in-place worker ran synchronously: judge its refs before anything else moves them.
        inplace_ref_problem = _finish_turn_ref_check(
            task, worktree_path, require_snapshot=launch_snapshot is not None,
        ) if worker_started else None
        # A claimed launch that never started never reached running: there is nothing to finish.
        # A claimed worker's exit only ever touches its own attempt: an old worker exiting after
        # an archive and recut never fails or detaches the replacement running attempt.
        exit_bound: dict[str, Any] = (
            {"expected_attempt_id": inplace_running_fields.get("expected_attempt_id")} if launch_id is not None else {}
        )
        if worker_started:
            with _open_machine(arguments.db, arguments.state_out) as machine:
                try:
                    if inplace_ref_problem:
                        updated = machine.transition_task(
                            project_name,
                            task_name,
                            "failed",
                            source="exit:inplace",
                            reason=inplace_ref_problem[:500],
                            herdr_pane_id="",
                            herdr_state="closed",
                            expected_from_states=("running",),
                            **exit_bound,
                        )
                    elif handle.exit_code not in (None, 0, 130, -2):
                        updated = machine.transition_task(
                            project_name,
                            task_name,
                            "failed",
                            source="exit:inplace",
                            reason=f"worker exited with code {handle.exit_code}",
                            herdr_pane_id="",
                            herdr_state="closed",
                            expected_from_states=("running",),
                            **exit_bound,
                        )
                    else:
                        updated = machine.transition_task(
                            project_name,
                            task_name,
                            "running",
                            source="exit:inplace",
                            herdr_pane_id="",
                            expected_from_states=("running",),
                            **exit_bound,
                        )
                except TaskNotFoundError:
                    pass
                except StaleAttemptError:
                    pass  # superseded attempt: the claim outcome below is still recorded
        if launch_id is not None:
            _record_worker_outcome(
                arguments, launch_id, "exited" if handle.exit_code in (None, 0, 130, -2) else "failed",
                f"worker exit code {handle.exit_code}",
            )

    payload = {
        **({"active_override": run_override_note} if run_override_note else {}),
        **_override_fields(run_decision),
        **_profile_json(),
        **({"failover": failover_info} if failover_info is not None else {}),
        **({"failovers": failover_events} if len(failover_events) > 1 else {}),
        **({"parked_reason": parked_reason} if parked_reason is not None else {}),
        **({"refused_reason": refused_reason} if refused_reason is not None else {}),
        "task": updated.to_dict(),
        "backend": handle.backend,
        "pane_id": handle.pane_id,
        "container_id": handle.container_id,
        "pid": handle.pid,
        "exit_code": handle.exit_code,
    }
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        location = (
            f"pane {handle.pane_id}" if handle.pane_id
            else f"container {handle.container_id[:12]}" if handle.container_id
            else f"pid {handle.pid}"
        )
        print(
            f"Running {updated.project}/{updated.task_id} via {handle.backend} "
            f"({location}) · executor={updated.executor} model={updated.model} state={updated.state}"
            f"{_profile_suffix()}"
        )
    return 1 if (parked_reason is not None or refused_reason is not None) else 0


def _event(arguments: argparse.Namespace) -> int:
    with _open_machine(arguments.db, arguments.state_out) as machine:
        task = machine.find_task(arguments.task_id, project=arguments.project)
        updated = machine.transition_task(
            task.project,
            task.task_id,
            arguments.to_state,
            source=arguments.source,
            reason=arguments.reason,
            herdr_pane_id=arguments.pane_id,
            herdr_state=arguments.herdr_state,
            review_rounds=arguments.review_rounds,
            last_review_lane=arguments.review_lane,
        )
    if arguments.json:
        print(json.dumps(updated.to_dict(), ensure_ascii=False))
    else:
        detail = f" · {updated.reason}" if updated.reason else ""
        print(f"{updated.project}/{updated.task_id} -> {updated.state}{detail}")
    return 0


def _hook_event(arguments: argparse.Namespace) -> int:
    raw_stdin = sys.stdin.read()
    action = process_hook_stdin(
        raw_stdin,
        env=os.environ,
        db_path=arguments.db,
        state_path=arguments.state_out,
    )
    if arguments.json:
        payload = (
            {
                "matched": True,
                "project": action.project,
                "task_id": action.task_id,
                "to_state": action.to_state,
                "source": action.source,
                "reason": action.reason,
            }
            if action is not None
            else {"matched": False}
        )
        print(json.dumps(payload, ensure_ascii=False))
    return 0



def _codex_notify(arguments: argparse.Namespace) -> int:
    raw_payload = arguments.payload or sys.stdin.read()
    action = process_codex_notify(
        raw_payload,
        env=os.environ,
        db_path=arguments.db,
        state_path=arguments.state_out,
    )
    if arguments.json:
        out = (
            {
                "matched": True,
                "project": action.project,
                "task_id": action.task_id,
                "to_state": action.to_state,
                "reason": action.reason,
            }
            if action is not None
            else {"matched": False}
        )
        print(json.dumps(out, ensure_ascii=False))
    return 0

def _hook_config(arguments: argparse.Namespace) -> int:
    full = bool(getattr(arguments, "full", False))
    cfg = render_claude_hook_config(
        arguments.python_bin,
        include_rollover=full or bool(getattr(arguments, "with_rollover", False)),
        include_shunt=full or bool(getattr(arguments, "with_shunt", False)),
    )
    print(json.dumps(cfg, indent=2))
    return 0



def _is_task_unmerged_or_present(task: Any) -> bool:
    wt = Path(task.worktree) if task.worktree else default_worktree_path(Path(task.repo_root), task.task_id)
    if not wt.exists():
        return False
    try:
        return not is_branch_merged(Path(task.repo_root), task.branch, task.base_ref or "main")
    except WorktreeError:
        return True


def _ensure_transition_ready(
    machine: TaskStateMachine, task: Any, target: str, source: str, *,
    expected_attempt_id: int | None = None, contract_guard: Any = None,
) -> Any:
    """Advance queued/failed (or prematurely archived unmerged) tasks through running cleanly.

    With expected_attempt_id / contract_guard every step is conditional on the task still
    being that attempt under that contract (checked inside each transaction).
    """
    bound = {"expected_attempt_id": expected_attempt_id, "contract_guard": contract_guard}
    if task.state == target:
        return task
    if task.state == "archived":
        wt = Path(task.worktree) if task.worktree else default_worktree_path(Path(task.repo_root), task.task_id)
        if wt.is_dir():
            task = machine.reopen_task(
                task.project,
                task.task_id,
                to_state="running",
                source=f"reopen:{source}",
                reason=f"auto-reopened existing worktree for {source}",
            )
    if target not in ALLOWED_TRANSITIONS.get(task.state, frozenset()):
        if "running" in ALLOWED_TRANSITIONS.get(task.state, frozenset()):
            task = machine.transition_task(
                task.project,
                task.task_id,
                "running",
                source=source,
                reason=f"re-entering {target}",
                **bound,
            )
    return machine.transition_task(
        task.project,
        task.task_id,
        target,
        source=source,
        reason=f"started {target}",
        **bound,
    )


class TaskNotLaunchableError(StaleAttemptError):
    """The live task row is no longer launchable (a planner hold, cancel, archive...); nothing moved."""


def _launchability_guard(issued_task_state: str | None, contract_guard: Any = None) -> Callable[[Any], bool]:
    """A transition guard that also refuses a live row a reviewer may no longer launch for.

    Runs inside each transition's BEGIN IMMEDIATE on the live row: a non-launchable state
    (held, cancelled, archived, merged, superseded), or `failed` when the claim was not issued
    from `failed`, raises TaskNotLaunchableError (rolled back, nothing changes); then the
    caller's own contract guard decides.
    """

    def guard(current: Any) -> bool:
        state = str(getattr(current, "state", "") or "")
        if state in NON_LAUNCHABLE_TASK_STATES or (state == "failed" and issued_task_state != "failed"):
            raise TaskNotLaunchableError(
                f"{current.project}/{current.task_id}: task is {state}; the primary reviewer is not launched"
            )
        return contract_guard(current) if contract_guard is not None else True

    return guard


def _enter_primary_reviewing(
    machine: TaskStateMachine, task: Any, *, source: str, attempt_id: int, contract_guard: Any,
    claim: Any, actor: str,
) -> Any:
    """Move a task with a claimed primary reviewer into `reviewing` (CLI and both MCP gate paths).

    Every step runs on the live row under BEGIN IMMEDIATE and is bound to the claimed attempt,
    the captured contract and launchability -- also when the captured row already says
    `reviewing` (never short-circuited on the snapshot): a planner hold committed after the
    claim is preserved. On any refusal the unused claim is settled `refused` (never confirmed)
    and the error is re-raised; no critic runs.
    """
    issued_state = getattr(claim, "issued_task_state", None) if claim is not None else getattr(task, "state", None)
    guard = _launchability_guard(issued_state, contract_guard)
    try:
        if task.state == "reviewing":
            # The snapshot may be stale: re-read and guard the live row (a no-op when it is still reviewing).
            return machine.transition_task(
                task.project, task.task_id, "reviewing", source=source,
                expected_attempt_id=attempt_id, contract_guard=guard,
            )
        return _ensure_transition_ready(
            machine, task, "reviewing", source=source, expected_attempt_id=attempt_id, contract_guard=guard,
        )
    except BaseException as refused:
        _settle_launch_claim(machine, claim, "refused", f"{type(refused).__name__}: {refused}",
                             actor=actor, confirm=False)
        raise


def _is_test_or_doc_path(path: str) -> bool:
    parts = Path(path.lower()).parts
    name = parts[-1] if parts else ""
    return (
        any(part in {"test", "tests", "docs", "doc", "__tests__"} for part in parts)
        or name.startswith("test_") or name.endswith(("_test.py", ".test.ts", ".test.js", ".spec.ts", ".spec.js"))
        or Path(name).suffix in {".md", ".rst", ".txt"}
    )


def _evidence_bloat_warning(excluded_paths: list[str], product_files: list[str], review_spec: Any) -> dict[str, Any] | None:
    if (len(excluded_paths) >= review_spec.evidence_bloat_min_files
            and len(excluded_paths) >= review_spec.evidence_bloat_ratio * max(1, len(product_files))):
        return {
            "excluded_files": len(excluded_paths), "product_files": len(product_files),
            "ratio": len(excluded_paths) / max(1, len(product_files)),
            "message": "Evidence files outweigh product changes; prefer a single post-merge wave snapshot refresh.",
        }
    return None


class EvidencePersistenceError(VerificationError):
    """Gate evidence or its receipt could not be persisted; the run never counts for admission."""


class TaskHeldError(EvidencePersistenceError):
    """The live task is `held` by its planner: nothing was published, moved or admitted.

    Raised by the publication boundary when the hold is seen inside (or right before) the
    publication transaction. The hold and its original reason are untouched, and the gate's
    evidence row stays pending (never admissible) -- a held refusal, never a success.
    """

    def __init__(self, message: str, *, task: Any = None) -> None:
        super().__init__(message)
        self.task = task
        self.hold_reason = getattr(task, "reason", None)


def _held_refusal(error: TaskHeldError, *, candidate_sha: Any, attempt_id: Any, contract_fp: Any) -> dict[str, Any]:
    """The admission refusal every surface reports for a held task (never admitted, never queued)."""
    return {
        "admitted": False, "code": "task_held", "reason": str(error), "hold_reason": error.hold_reason,
        "candidate_sha": candidate_sha, "attempt_id": attempt_id, "contract_fingerprint": contract_fp,
    }


# States a failed publication may park to needs_you from (checked inside the transition's own
# transaction): never from a planner hold, never from a terminal state.
_PARKABLE_STATES = frozenset(ALLOWED_TRANSITIONS) - {"needs_you", "held", "archived"}
# States a refused/failed review may leave for needs_you: anything but a planner hold (or archive).
NON_HELD_RECOVERY_STATES = frozenset(ALLOWED_TRANSITIONS) - {"held", "archived"}


def _attempt_value(task: Any) -> int:
    """The active attempt of a task row for launch plans (1 for legacy or unknown rows)."""
    return int(_attempt_marker(getattr(task, "attempt_id", None)))


def _ref_snapshot_identity(task: Any) -> tuple[str, str, int, str]:
    branch = str(getattr(task, "branch", "") or "").removeprefix("refs/heads/")
    return (task.project, task.task_id, _attempt_value(task), branch)


def _ensure_launch_ref_snapshot(task: Any, worktree_path: Path) -> Path | None:
    """Save the launch baseline of non-packet local Git refs beside the worktree.

    The baseline of an attempt and branch is immutable: a retry or a later turn never
    replaces it, so a ref moved earlier (or between turns by anyone but Pitloop's own loop
    orchestration, see `authorize_ref_update`) still fails closed. A new attempt or branch
    starts a fresh baseline. Fails closed: when the repository is a real Git repository and
    the baseline cannot be read or written, WorktreeError refuses the launch. Returns None
    only when the task has no repository or branch, or the path is not a Git repository.
    """
    identity = _ref_snapshot_identity(task)
    branch, attempt = identity[3], identity[2]
    if not branch or not getattr(task, "repo_root", None) or not getattr(task, "task_id", None):
        return None
    try:
        path = ref_snapshot_path(worktree_path, task.task_id)
    except ValueError:
        return None
    try:
        if not is_git_repository(task.repo_root):
            return None
    except WorktreeError as error:
        raise WorktreeError(
            ["ref-snapshot", str(path)],
            f"Refusing launch: cannot tell whether the repository is Git (fail closed): {error.stderr}",
        ) from error
    try:
        with ref_snapshot_lock(path):
            if path.exists() or path.is_symlink():
                try:
                    existing = load_ref_snapshot(path)
                except WorktreeError as error:
                    raise WorktreeError(
                        ["ref-snapshot", str(path)],
                        f"the existing ref baseline is unreadable: {error.stderr}",
                    ) from error
                if existing["attempt_id"] == attempt and existing["packet_branch"] == branch:
                    return path
            refs = snapshot_non_packet_refs(Path(task.repo_root), branch)
            save_ref_snapshot(
                path, project=task.project, task_id=task.task_id, attempt_id=attempt,
                packet_branch=branch, refs=refs,
            )
    except WorktreeError as error:
        raise WorktreeError(
            ["ref-snapshot", str(path)],
            f"Refusing launch: cannot keep the ref baseline (fail closed): {error.stderr}",
        ) from error
    return path


def _authorize_orchestrated_refs(
    machine: Any, project: str, before: Mapping[str, str], after: Mapping[str, str],
    *, only: str | None = None,
) -> None:
    """Record ref changes Pitloop's loop orchestration just made in every task's baseline.

    Each change is the exact `ref: before -> after` pair; `only` limits it to one ref.
    `authorize_ref_update` skips violated, unreadable, or already-diverged baselines.
    """
    changes = [
        (name, before.get(name), after.get(name))
        for name in sorted(set(before) | set(after))
        if before.get(name) != after.get(name) and (only is None or name == only)
    ]
    if not changes:
        return
    for row in machine.list_tasks(include_archived=False):
        if row.project != project or not row.worktree:
            continue
        try:
            path = ref_snapshot_path(row.worktree, row.task_id)
        except ValueError:
            continue
        for name, old, new in changes:
            try:
                authorize_ref_update(path, name, old, new)
            except WorktreeError as error:
                record_diagnostic(
                    "ref_snapshot_authorize_failed", str(error), command="loop",
                    project=row.project, task_id=row.task_id,
                )


def _snapshot_identity(snapshot: dict[str, Any]) -> tuple[str, str, int, str]:
    return (snapshot["project"], snapshot["task_id"], snapshot["attempt_id"], snapshot["packet_branch"])


def _ref_snapshot_judgement(
    task: Any, worktree_path: Path, *, require_snapshot: bool = False,
) -> tuple[str | None, dict[str, Any] | None, list[str]]:
    """(failure reason, loaded snapshot, fresh violations); reason None means the refs pass.

    With `require_snapshot` (the launch saved one), a missing snapshot fails closed.
    """
    try:
        path = ref_snapshot_path(worktree_path, task.task_id)
    except ValueError:
        return ("ref snapshot path invalid (fail closed)" if require_snapshot else None), None, []
    if not (path.exists() or path.is_symlink()):
        if require_snapshot:
            return f"ref snapshot missing since launch (fail closed): {path}", None, []
        return None, None, []
    try:
        snapshot = load_ref_snapshot(path)
    except WorktreeError as error:
        return f"ref snapshot unreadable (fail closed): {error.stderr}", None, []
    identity, expected = _snapshot_identity(snapshot), _ref_snapshot_identity(task)
    if identity != expected:
        return f"ref snapshot does not match the task (fail closed): {identity} != {expected}", None, []
    if snapshot["violated"]:
        return (
            "non-packet local Git ref(s) modified (recorded): " + "; ".join(snapshot["violations"]),
            snapshot, [],
        )
    try:
        ok, violations = check_non_packet_refs_unchanged(Path(task.repo_root), expected[3], snapshot["refs"])
    except WorktreeError as error:
        return f"ref snapshot check failed (fail closed): {error.stderr}", None, []
    if ok:
        return None, snapshot, []
    return "non-packet local Git ref(s) modified: " + "; ".join(violations), snapshot, violations


def _ref_snapshot_violation(task: Any, worktree_path: Path, *, require_snapshot: bool = False) -> str | None:
    """Why the saved launch baseline fails (None when it passes or no baseline exists); read-only."""
    return _ref_snapshot_judgement(task, worktree_path, require_snapshot=require_snapshot)[0]


def _finish_turn_ref_check(task: Any, worktree_path: Path, *, require_snapshot: bool = False) -> str | None:
    """Judge one synchronous worker turn as soon as it exits, and record the verdict.

    A turn that moved a non-packet ref marks the baseline violated (permanent for this
    attempt, even if the ref is later moved back). A clean turn marks it checked clean. Both
    records re-read the sidecar under its lock. With `require_snapshot` (the launch saved
    one), a snapshot that disappeared fails closed. Returns the failure reason, or None.
    """
    reason, snapshot, violations = _ref_snapshot_judgement(
        task, worktree_path, require_snapshot=require_snapshot,
    )
    if snapshot is None or snapshot["violated"]:
        return reason
    path = ref_snapshot_path(worktree_path, task.task_id)
    try:
        if violations:
            record_ref_snapshot_violation(path, violations)
        elif not mark_ref_snapshot_clean(path):
            # A violation was recorded concurrently: it wins.
            return _ref_snapshot_judgement(task, worktree_path, require_snapshot=True)[0]
    except WorktreeError as error:
        record_diagnostic(
            "ref_snapshot_record_failed", str(error), command="run",
            project=task.project, task_id=task.task_id,
        )
        return reason or f"ref snapshot could not be recorded (fail closed): {error.stderr}"
    return reason


class _ReceiptWriteFailed(Exception):
    """Internal: the receipt could not be written inside the publication transaction."""


class _ReceiptOwnershipFailed(_ReceiptWriteFailed):
    """Internal: exclusive receipt ownership could not be taken (nothing was written)."""


class _HeldInTransaction(Exception):
    """Internal: the live task was `held` inside the publication transaction (rolled back)."""


@contextlib.contextmanager
def _receipt_ownership(receipt_target: Path) -> Iterator[None]:
    """Exclusive ownership of one receipt path across write, commit, and rollback.

    Every publisher takes this lock BEFORE the database writer lock (a fixed order, so no
    deadlock) and releases it only after its transaction committed or its receipt was
    restored, so no other publisher can write between a failed commit and the restore.
    """
    if _receipt_fcntl is None:  # pragma: no cover - non-POSIX hosts fall back to the DB lock only
        yield
        return
    lock_path = receipt_target.with_name(receipt_target.name + ".lock")
    handle = None
    try:
        receipt_target.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
        _receipt_fcntl.flock(handle.fileno(), _receipt_fcntl.LOCK_EX)
    except OSError as error:
        # No exclusive ownership means no publication: fail closed through the same
        # receipt-failure handling as an unwritable receipt.
        if handle is not None:
            handle.close()
        raise _ReceiptOwnershipFailed(error) from error
    with handle:
        try:
            yield
        finally:
            _receipt_fcntl.flock(handle.fileno(), _receipt_fcntl.LOCK_UN)


def _publish_gate_evidence(
    machine: Any, task: Any, *, evidence: tuple[str, str, int] | None, receipt_target: Path,
    section: str, section_payload: dict[str, Any], to_state: str, source: str, reason: str,
    command: str, contract_fp: str, config_path: Any = None,
    fingerprint_extras: dict[str, str] | None = None, on_failure: str = "block",
    refuse_held: bool = True, admission_held: Callable[[], bool] | None = None,
    **transition_kwargs: Any,
) -> Any:
    """The one evidence publication boundary for every gate (CLI, MCP, and loop).

    Planner hold (`refuse_held`, on for every gate; only a planner's own `accept` opts out):
    when the live task is `held` -- checked again inside the publication transaction, so a hold
    committed at any moment before the commit wins -- the whole transaction rolls back and
    TaskHeldError is raised: the task stays `held` with its original reason verbatim, no
    receipt is written, and the evidence row stays pending (never admissible).

    The row was saved pending. Holding the receipt's ownership lock, one IMMEDIATE
    transaction checks the task is still the captured attempt AND its contract (under the
    authoritative config) still fingerprints to `contract_fp`; only then are the receipt
    and its .sha256 sidecar written, the row published, and the state changed.

    - Stale attempt or contract: the evidence is retired; nothing current is touched.
    - Any other failure (receipt write, illegal transition, failed commit): this run's own
      receipt write is undone, and the row stays as a durable, blocking latest result
      ("block") or the waiver is withdrawn ("discard"); the task is parked when possible.
    - state.json is published only after the commit; failing to write it never undoes
      committed evidence (the database stays authoritative and is republished later).
    """
    label = f"{task.project}/{task.task_id}"
    attempt = int(getattr(task, "attempt_id", 1) or 1)
    extras = dict(fingerprint_extras or {})
    sidecar = receipt_target.with_name(receipt_target.name + ".sha256")

    def still_current(current: Any) -> bool:
        # Authoritative policy is re-read here, at the boundary, from the run's own config
        # path: a policy that changed while the run was in flight makes its evidence stale.
        # A revoked admission lock (`admission_held`, e.g. amended A -> B -> A) is stale whatever the text.
        if admission_held is not None and not admission_held():
            return False
        try:
            return contract_fingerprint_for_task(current, load_config(config_path), **extras) == contract_fp
        except Exception:
            return False

    def retire() -> None:
        if evidence is None:
            return
        if on_failure == "discard":
            machine.discard_event(evidence[2])
        else:
            machine.supersede_evidence_row(*evidence)

    def newer_published(current: Any) -> bool:
        """True when a later row of the same kind was already published for this attempt."""
        if evidence is None:
            return False
        table, key, row_id = evidence
        if key not in EVIDENCE_KEYS.get(table, frozenset()):
            return True  # unknown evidence: never demote on its behalf
        row = machine.connection.execute(
            f"SELECT 1 FROM {table} WHERE project = ? AND task_id = ? AND COALESCE(attempt_id, 1) = ? "
            f"AND {key} > ? AND COALESCE(pending, 0) = 0 AND COALESCE(superseded, 0) = 0 LIMIT 1",
            (task.project, task.task_id, int(getattr(current, "attempt_id", 1) or 1), int(row_id)),
        ).fetchone()
        return row is not None

    def may_park(current: Any) -> bool:
        # Evaluated inside BEGIN IMMEDIATE: never demote a newer successful publication.
        return still_current(current) and not newer_published(current)

    def block(detail: str) -> None:
        """Keep the current-contract result as a durable refusal and park the task.

        Runs while this publisher still owns the receipt (or, after an ownership failure,
        guarded by may_park), so a newer successful publication is never demoted.
        """
        if evidence is not None:
            if on_failure == "discard":
                machine.discard_event(evidence[2])
            else:
                machine.mark_evidence_failed(*evidence)
        try:
            current = machine.get_task(task.project, task.task_id)
            if current is not None and current.state not in ("needs_you", "held", "archived"):
                # expected_from_states is re-checked inside the transition's own transaction:
                # a planner hold committed after the read above is never overwritten.
                machine.transition_task(
                    task.project, task.task_id, "needs_you", source="publish:failed",
                    reason=f"Evidence could not be published; it is not admissible: {detail}"[:300],
                    expected_attempt_id=attempt, contract_guard=may_park,
                    expected_from_states=_PARKABLE_STATES,
                )
        except StaleAttemptError:
            pass  # a newer publication, attempt, or contract owns the task now
        except Exception:
            pass  # parking is best effort; the blocking row already refuses admission

    def receipt_failure(failure: _ReceiptWriteFailed) -> EvidencePersistenceError:
        error = failure.args[0] if failure.args else failure
        detail = f"{section} receipt {receipt_target}: {type(error).__name__}: {error}"
        block(detail)
        record_diagnostic(
            "receipt_persistence_failed", detail, command=command, project=task.project,
            task_id=task.task_id, extra={"evidence": list(evidence) if evidence else None},
        )
        kept = "withdrawn" if on_failure == "discard" else "kept as a failed, blocking result"
        return EvidencePersistenceError(
            f"{label}: {section} evidence {kept} (withdrawn from admission); it cannot admit this task: {detail}"
        )

    fresh = machine.get_task(task.project, task.task_id)
    if fresh is None or int(fresh.attempt_id or 1) != attempt:
        retire()
        raise StaleAttemptError(
            f"{label}: attempt {attempt} was superseded while this {section} ran; its result is ignored"
        )
    if not still_current(fresh):
        retire()
        raise StaleContractError(
            f"{label}: the contract changed while this {section} ran; its result is ignored"
        )

    def held_error(live: Any) -> TaskHeldError:
        return TaskHeldError(
            f"{label} is held by its planner; {section} evidence not published (it stays pending and is not "
            f"admissible) and the hold is kept: {getattr(live, 'reason', None) or 'no reason recorded'}",
            task=live,
        )

    def holds(live: Any) -> bool:
        return bool(refuse_held and live is not None and live.state == "held" and to_state != "held")

    if holds(fresh):
        raise held_error(fresh)

    def read_or_none(path: Path) -> bytes | None:
        return path.read_bytes() if path.is_file() else None

    staged: dict[str, Any] = {}

    def write_receipt(_current: Any) -> None:
        try:
            staged["receipt"] = read_or_none(receipt_target)
            staged["sidecar"] = read_or_none(sidecar)
        except OSError as error:
            raise _ReceiptWriteFailed(error) from error
        staged["attempted"] = True
        try:
            _write_receipt_atomic(
                receipt_target, project=task.project, task_id=task.task_id, tier=task.tier,
                section=section, section_payload=section_payload,
            )
        except Exception as error:
            raise _ReceiptWriteFailed(error) from error
        staged["mine"] = (read_or_none(receipt_target), read_or_none(sidecar))

    def put_back(path: Path, previous: bytes | None) -> None:
        if previous is None:
            path.unlink(missing_ok=True)
            return
        temporary = path.with_name(path.name + ".restore")
        temporary.write_bytes(previous)
        os.replace(temporary, path)

    def restore_receipt() -> None:
        """Undo only this publisher's own write (still under the ownership lock)."""
        if not staged.get("attempted"):
            return
        try:
            mine = staged.get("mine")
            if mine is not None and (read_or_none(receipt_target), read_or_none(sidecar)) != mine:
                record_diagnostic(
                    "receipt_restore_skipped", f"{receipt_target} changed after this write; not restored",
                    command=command, project=task.project, task_id=task.task_id,
                )
                return
            put_back(receipt_target, staged.get("receipt"))
            put_back(sidecar, staged.get("sidecar"))
        except OSError as error:
            record_diagnostic(
                "receipt_restore_failed", f"{receipt_target}: {type(error).__name__}: {error}",
                command=command, project=task.project, task_id=task.task_id,
            )

    def publish_under_lock(current: Any) -> None:
        # Inside the publication's BEGIN IMMEDIATE, on the live row: a hold committed after
        # every earlier read still wins; raising here rolls the whole publication back.
        if holds(current):
            raise _HeldInTransaction(current)
        write_receipt(current)

    def live_hold() -> Any:
        try:
            live = machine.get_task(task.project, task.task_id)
        except Exception:
            return None
        return live if holds(live) else None

    try:
        # Taking ownership can itself fail (for example an unopenable lock path): that is a
        # receipt failure too, handled below; nothing was written or published.
        with _receipt_ownership(receipt_target):
            try:
                updated = machine.transition_task(
                    task.project, task.task_id, to_state, source=source, reason=reason,
                    expected_attempt_id=attempt, contract_guard=still_current, before_commit=publish_under_lock,
                    publish_evidence=[evidence] if evidence is not None else (),
                    publish=False, **transition_kwargs,
                )
            except _HeldInTransaction as held:
                # Rolled back: the hold, its reason and the pending evidence row are untouched.
                restore_receipt()
                raise held_error(held.args[0]) from None
            except StaleAttemptError:  # includes StaleContractError: genuinely stale, retire it
                restore_receipt()
                retire()
                raise
            except _ReceiptWriteFailed as failure:
                # Restore and park while still owning the receipt, so no waiting publisher
                # can commit a newer result in between.
                restore_receipt()
                raise receipt_failure(failure) from (failure.args[0] if failure.args else failure)
            except BaseException as error:
                # A current-contract failure (an illegal transition, a failed commit): undo this
                # run's receipt write and keep its row as the newest, blocking result, so an older
                # pass or approval can never be resurrected.
                restore_receipt()
                held_now = live_hold() if not isinstance(error, (KeyboardInterrupt, SystemExit)) else None
                if held_now is not None:
                    # A hold seen by the transition itself (e.g. a skipped publication): the row
                    # stays pending and the task stays held; never parked, never blocked.
                    raise held_error(held_now) from error
                if not isinstance(error, (KeyboardInterrupt, SystemExit)):
                    block(f"{type(error).__name__}: {error}")
                    record_diagnostic(
                        "evidence_publication_failed", f"{type(error).__name__}: {error}", command=command,
                        project=task.project, task_id=task.task_id,
                        extra={"evidence": list(evidence) if evidence else None},
                    )
                raise
    except _ReceiptOwnershipFailed as failure:
        # Ownership was never taken and nothing was written; may_park still refuses to
        # demote any newer publication that committed meanwhile.
        raise receipt_failure(failure) from (failure.args[0] if failure.args else failure)
    try:  # after the commit: the derived state.json snapshot never undoes committed evidence
        machine.publish_state()
    except Exception as error:
        record_diagnostic(
            "state_publish_failed", f"{type(error).__name__}: {error}", command=command,
            project=task.project, task_id=task.task_id,
        )
        print(f"OCX warning: evidence committed but state snapshot not written: {error}", file=sys.stderr)
    return updated


def _gate_head_sha(task: Any) -> str:
    """The commit the task's worktree points at right now ("" when unreadable: fail closed)."""
    location = Path(task.worktree) if task.worktree else Path(task.repo_root)
    result = subprocess.run(
        ["git", "-C", str(location), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True, text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def _prospective_admission(
    machine: Any, task: Any, cfg: Any, candidate_sha: str, contract_fp: str,
    evidence: tuple[str, str, int] | None,
) -> Any:
    """Admission as it will stand once `evidence` is published (decides a gate's final state).

    The task branch must equal the candidate, and so must the worktree HEAD re-read now, so
    a HEAD that moved during the run or a worktree detached from the branch is refused.
    """
    return admit_candidate(
        machine.connection, task, candidate_sha, repo_root=Path(task.repo_root),
        contract_fingerprint=contract_fp,
        allow_human_waiver_tiers=allowed_waiver_tiers(cfg, task.project),
        assume_published=[(evidence[0], evidence[2])] if evidence is not None else (),
        worktree_head_sha=_gate_head_sha(task),
    )


def _admission_snapshot(
    machine: Any, task: Any, cfg: Any, candidate_sha: str | None, *,
    expected_attempt_id: int | None = None, expected_contract_fingerprint: str | None = None,
    config_path: Any = None,
) -> dict[str, Any]:
    """Report whether `candidate_sha` passes the shared admission gate for THIS run.

    Bound by default to the supplied task's attempt and contract (the identity the run
    captured): a recreated task or a changed contract refuses before any evidence is read,
    so a newer live row is never reported as this run's result. Current policy is always
    re-read with load_config(config_path); None resolves the active default config.
    """
    try:
        attempt = int(expected_attempt_id if expected_attempt_id is not None else (task.attempt_id or 1))
        captured_fp = (
            expected_contract_fingerprint if expected_contract_fingerprint is not None
            else contract_fingerprint_for_task(task, cfg)
        )
        current = machine.get_task(task.project, task.task_id)
        if current is None:
            return {"admitted": False, "code": "task_missing", "reason": "task is no longer tracked",
                    "attempt_id": attempt}
        if int(current.attempt_id or 1) != attempt:
            return {
                "admitted": False, "code": "attempt_mismatch", "attempt_id": attempt,
                "reason": f"attempt {attempt} was superseded by attempt {current.attempt_id}",
            }
        # Current policy always comes from authoritative config (None resolves the active
        # default/env/workspace config); the captured cfg only derived the run's fingerprint.
        policy_cfg = load_config(config_path)
        current_fp = contract_fingerprint_for_task(current, policy_cfg)
        if current_fp != captured_fp:
            return {
                "admitted": False, "code": "contract_mismatch", "attempt_id": attempt,
                "contract_fingerprint": captured_fp,
                "reason": "the task contract or its policy changed after this run captured it",
            }
        decision = admit_candidate(
            machine.connection, current, candidate_sha or "",
            repo_root=Path(current.repo_root),
            contract_fingerprint=captured_fp,
            allow_human_waiver_tiers=allowed_waiver_tiers(policy_cfg, current.project),
            worktree_head_sha=_gate_head_sha(current),
        )
        return decision.to_dict()
    except Exception as error:  # a failure here is reported and never counts as admitted
        return {"admitted": False, "code": "admission_error", "reason": f"{type(error).__name__}: {error}"}


def _verify(arguments: argparse.Namespace) -> int:
    cfg = load_config(getattr(arguments, "config_path", None))
    with _open_machine(arguments.db, arguments.state_out) as machine:
        task = machine.find_task(arguments.task_id, project=arguments.project)
        enforce_task_budget(machine, task.project, task.task_id, spec=cfg.budgets)
        task = _ensure_transition_ready(machine, task, "verifying", source="verify")
        # Bind this run to the attempt and contract as they are when it starts.
        policy = resolve_contract_policy(task, cfg)
        contract_fp = policy.fingerprint()
        plan = build_gate_execution_plan(cfg, task, timeout_sec=arguments.timeout)
        report = run_verification(
            task,
            lint_cmd=arguments.lint_cmd,
            allow_dirty=arguments.allow_dirty,
            base_override=getattr(arguments, "base", None),
            allow_test_deletion=bool(getattr(arguments, "allow_test_deletion", False)),
            fast_acceptance_cmd=getattr(arguments, "fast_acceptance_cmd", None),
            allow_no_acceptance=bool(getattr(arguments, "allow_no_acceptance", False)),
            allow_zero_tests=bool(getattr(arguments, "allow_zero_tests", False)),
            scope_exception=getattr(arguments, "scope_exception", None),
            attempt_id=task.attempt_id,
            contract_fingerprint=contract_fp,
            contract_policy=policy,
            **plan.verification_kwargs(),
        )
        review_spec = resolve_project_review_spec(cfg, task.project)
        excluded_paths = match_excluded_paths(report.changed_files, DEFAULT_REVIEW_EXCLUDES)
        product_files = [p for p in report.changed_files if p not in excluded_paths and not _is_test_or_doc_path(p)]
        warnings = {}
        evidence_warning = _evidence_bloat_warning(excluded_paths, product_files, review_spec)
        if evidence_warning:
            warnings["evidence_bloat_warning"] = evidence_warning
        risk_tokens = ("auth", "security", "migration", "schema", "secret", "billing", "deploy", "consent", "privacy")
        if (report.passed and task.tier == 2 and 1 <= len(product_files) <= 2
                and not any(token in p.lower() for p in product_files for token in risk_tokens)):
            diff = get_review_diff(Path(task.worktree or task.repo_root), report.base_sha, report.head_sha)
            # Count only product-file additions and deletions, excluding diff headers.
            current_path = None
            changed_lines = 0
            for line in diff.splitlines():
                if line.startswith("diff --git "):
                    current_path = line.split(" b/", 1)[-1]
                elif current_path in product_files and line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
                    changed_lines += 1
            if changed_lines <= 40:
                warnings["tier_hint"] = {
                    "code": "small_diff_consider_tier1", "product_files": len(product_files), "changed_lines": changed_lines,
                    "message": f"Small non-risk diff ({len(product_files)} file(s), {changed_lines} line(s)) cut as Tier 2; consider Tier 1 next time to skip AI review overhead.",
                }
        verification_id = save_verification(machine.connection, report, pending=True)
        machine.connection.commit()
        evidence = ("verifications", "verification_id", verification_id)

        admission: dict[str, Any] | None = None
        if report.passed:
            run_critic, skip_reason = should_run_critic(task.tier)
            if not run_critic:
                # Tier 1 is a complete gate: only an admissible run may become ready_to_merge.
                decision = _prospective_admission(machine, task, cfg, report.head_sha, contract_fp, evidence)
                admission = decision.to_dict()
                if decision.admitted:
                    target, source, reason = (
                        "ready_to_merge", "verify:tier1", "Stage 1 checks passed (Tier 1 skips AI critic)",
                    )
                else:
                    target, source, reason = (
                        "verifying", "verify:tier1:inadmissible",
                        f"Stage 1 passed but is not admissible [{decision.code}]: {decision.reason}"[:300],
                    )
            else:
                target, source, reason = (
                    "verifying", "verify:pass",
                    f"Stage 1 passed ({len(report.checks)} checks) · ready for review",
                )
        else:
            failed_names = ", ".join(check.name for check in report.checks if not check.passed)
            target, source, reason = "failed", "verify:fail", f"Stage 1 failed: {failed_names}"

        receipt_target = arguments.receipt_out or _default_receipt_path(task, cfg)
        receipt_section = {
            "verification_id": verification_id,
            "base_sha": report.base_sha,
            "head_sha": report.head_sha,
            "patch_id": report.patch_id,
            "passed": report.passed,
            "secret_count": len(report.secret_findings),
            "scope_violation_count": len(report.scope_violations),
            "checks": [item.to_dict() for item in report.checks],
            "created_at": report.created_at,
            "attempt_id": getattr(report, "attempt_id", None),
            "contract_fingerprint": getattr(report, "contract_fingerprint", None),
            "strict_checks": getattr(report, "strict_checks", None),
            "relaxed_flags": getattr(report, "relaxed_flags", None),
        }
        if getattr(report, "scope_exception", None) is not None:
            receipt_section["scope_exception"] = dict(report.scope_exception)
        updated = _publish_gate_evidence(
            machine, task, evidence=evidence, receipt_target=receipt_target, section="verify",
            section_payload=receipt_section, to_state=target, source=source, reason=reason,
            command="verify",
            contract_fp=contract_fp, config_path=getattr(arguments, "config_path", None),
        )
        if admission is not None:
            # Report admission for THIS run's attempt and contract, read after publication.
            admission = _admission_snapshot(
                machine, task, cfg, report.head_sha, expected_attempt_id=task.attempt_id,
                expected_contract_fingerprint=contract_fp, config_path=getattr(arguments, "config_path", None),
            )
    import hashlib as _hashlib
    receipt_sha256 = _hashlib.sha256(receipt_target.read_bytes()).hexdigest()
    payload = {
        "verification_id": verification_id,
        "head_sha": report.head_sha,
        "base_sha": report.base_sha,
        "receipt_path": str(receipt_target),
        "receipt_sha256": receipt_sha256,
        "receipt_file_sha256": receipt_sha256,
        "report": report.to_dict(),
        "task": updated.to_dict(),
    }
    if admission is not None:
        payload["admission"] = admission
    payload.update(warnings)
    if not arguments.json:
        for warning in warnings.values():
            print(warning["message"], file=sys.stderr)
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        status_word = "PASSED" if report.passed else "FAILED"
        state_display = "awaiting_review" if (report.passed and updated.state == "verifying") else updated.state
        print(
            f"Verify {status_word} · {updated.project}/{updated.task_id} · "
            f"head={report.head_sha} ({report.base_sha[:8]}..{report.head_sha[:8]}) · "
            f"{sum(1 for check in report.checks if check.passed)}/{len(report.checks)} checks · "
            f"secrets={len(report.secret_findings)} scope_violations={len(report.scope_violations)} · "
            f"state={state_display}\n"
            f"  [receipt] {receipt_target} (sha256={receipt_sha256})"
        )
        for check in report.checks:
            mark = "ok" if check.passed else "FAIL"
            log_note = f" · log={check.log_path}" if (check.log_path and not check.passed) else ""
            print(f"  [{mark}] {check.name}: {check.summary}{log_note}")
    return 0 if report.passed else 1


def _claim_reviewer_launch(
    machine: Any, task: Any, cfg: Any, *, contract_fp: str, executor: str, claimed_by: str,
    fallback_from: str | None = None, authority_check: Callable[[datetime], Any] | None = None,
    now_utc: Any = None,
) -> Any:
    """Issue and atomically claim one reviewer launch on the owning connection (before any critic).

    `now_utc` (an injected clock; None is the live UTC clock) is sampled after the write lock.

    `executor` is the canonical reviewer that will actually run (never "auto"). The live task's
    attempt, contract fingerprint (under the current config) and state, plus any scoped
    review-round grant (`authority_check`, read live), are checked inside the claim's BEGIN
    IMMEDIATE transaction. A fallback reviewer (`fallback_from`) also requires the live task to
    still be `reviewing` inside that same transaction. Raises GovernanceError on refusal.
    """
    if not executor or executor.strip().lower() == "auto":
        raise GovernanceError("launch_target_unresolved", "a reviewer launch is claimed only for a resolved reviewer")
    return issue_and_claim_launch(
        machine.connection, project=task.project, task_id=task.task_id,
        attempt_id=int(task.attempt_id or 1), contract_fingerprint=contract_fp or "unbound",
        role="reviewer", executor=executor, claimed_by=claimed_by, fallback_from=fallback_from,
        contract_fingerprint_fn=(lambda: _live_contract_fingerprint(machine, task, cfg)) if contract_fp else None,
        issued_task_state=task.state, authority_check=authority_check,
        required_live_states=("reviewing",) if fallback_from is not None else None, now_utc=now_utc,
    )


def _recover_from_reviewing(
    machine: Any, task: Any, *, attempt_id: int, contract_guard: Callable[[Any], bool], reason: str,
) -> None:
    """Move a claimed attempt that never started its critic out of `reviewing` to `needs_you`.

    Guarded by (project, task, attempt, contract) and by the task still being `reviewing`, so
    a replacement attempt, an amended contract or a state another writer set is never touched.
    Reports (never raises) when recovery is not possible.
    """
    try:
        machine.connection.rollback()
    except sqlite3.Error:
        pass
    try:
        machine.transition_task(
            task.project, task.task_id, "needs_you", source="review:pre-launch-refusal", reason=reason,
            expected_from_states=("reviewing",), expected_attempt_id=attempt_id, contract_guard=contract_guard,
        )
    except StaleAttemptError:  # includes StaleContractError: not this attempt's task any more
        pass
    except Exception as error:
        print(f"warning: {task.project}/{task.task_id} not moved out of reviewing: {error}", file=sys.stderr)


def _settle_critic_claim(machine: Any, claim: Any, report: Any, *, actor: str) -> None:
    """Settle a reviewer claim from its report: confirmed only when that critic process started."""
    confirm, outcome = launch_claim_settlement(report)
    _settle_launch_claim(machine, claim, outcome, getattr(report, "summary", None), actor=actor, confirm=confirm)


@contextlib.contextmanager
def _review_admission(
    arguments: argparse.Namespace, project: str, task_id: str,
) -> Iterator[Callable[[], bool]]:
    """Hold the shared review-admission lock (the MCP gate's own row) on a dedicated connection.

    Taken before any round is read, so concurrent CLI reviews (or a CLI review and an MCP
    gate) can never spend the same round; released when the review finishes, error or not.
    Yields a `lock_held()` probe: False once an amendment revoked this holder's row, so a
    revoked holder can never adopt the amended contract (the row is owner-checked, not just present).
    """
    with _open_machine(arguments.db, arguments.state_out) as lock_machine:
        owner = acquire_review_admission_lock(lock_machine.connection, project, task_id)

        def lock_held() -> bool:
            return is_review_admission_lock_held(lock_machine.connection, project, task_id, owner)

        try:
            yield lock_held
        finally:
            try:
                release_review_admission_lock(lock_machine.connection, project, task_id, owner)
            except sqlite3.Error as error:
                print(f"warning: review lock for {project}/{task_id} not released: {error}", file=sys.stderr)


def _settle_launch_claim(
    machine: Any, claim: Any, outcome: str, reason: str | None = None, *, actor: str, confirm: bool = True,
) -> None:
    """Confirm (when a process ran) and record a claim's outcome once; never replays or re-opens it.

    Runs after the caller's own writes are committed. A failure here is reported, never fatal:
    the claim is already consumed, so it can never authorize another launch.
    """
    if claim is None:
        return
    try:
        current = get_launch_claim(machine.connection, claim.launch_id)
        if current is None or current.outcome is not None:
            return
        if confirm and current.claim_status == "claimed":
            confirm_launch_claim(machine.connection, claim.launch_id, actor=actor)
        safe_reason = (reason or "")[:500].encode("utf-8", "replace").decode("utf-8")
        record_launch_outcome(machine.connection, claim.launch_id, outcome, safe_reason, actor=actor)
    except Exception as error:  # fail open: the consumed claim can never authorize another launch
        print(f"warning: launch claim {claim.launch_id} outcome not recorded: {error!r}", file=sys.stderr)


def _owner_critic_fallback(
    machine: Any, task: Any, cfg: Any, request: Any, *, contract_fp: str, claimed_by: str,
    decline_reason: str | None = None, authority_check: Callable[[datetime], Any] | None = None,
    now_utc: Any = None, raise_on_refusal: bool = False,
) -> tuple[Any, Any]:
    """Owner phase of a deferred critic fallback; returns (report, secondary claim or None).

    `now_utc` is the one injected clock (None: the live UTC clock) for the secondary claim and
    its consumption; each samples it only after taking the write lock.

    Runs on the thread that owns the task database. The fallback is declined (zero secondary
    processes, the primary attempt kept on the report) when the caller already knows why, when
    the task's attempt, contract or reviewing state drifted, or when the fresh secondary launch
    claim cannot be durably issued and claimed -- including when the scoped grant
    (`authority_check`) was revoked or expired since the primary attempt, or the task left
    `reviewing`: both are re-read live inside the secondary claim's write transaction (the
    early checks here only decline sooner). Otherwise exactly one fallback process runs.
    `raise_on_refusal=True` re-raises a refused secondary claim (GovernanceError) or a refused
    pre-launch consumption (ScopedAuthorityError) instead of declining, after auditing it.
    """
    if decline_reason is None:
        fresh = machine.get_task(task.project, task.task_id)
        if fresh is None or int(fresh.attempt_id or 1) != int(task.attempt_id or 1):
            decline_reason = "task attempt changed during the review"
        elif contract_fp and contract_fingerprint_for_task(fresh, cfg) != contract_fp:
            decline_reason = "task contract changed during the review"
        elif fresh.state != "reviewing":
            decline_reason = f"task left reviewing (now {fresh.state})"
        else:
            decline_reason = fallback_independence_problem(request)  # proven before any claim or launch
    if decline_reason is not None:
        return decline_critic_fallback(request, decline_reason), None
    try:
        secondary = _claim_reviewer_launch(
            machine, task, cfg, contract_fp=contract_fp, executor=request.chosen_reviewer,
            claimed_by=claimed_by, fallback_from=request.requested_model, authority_check=authority_check,
            now_utc=now_utc,
        )
    except GovernanceError as error:
        if raise_on_refusal:
            raise
        return decline_critic_fallback(
            request, f"fallback launch claim refused [{error.code}]: {error.detail or error.code}",
        ), None
    try:
        # The public fallback boundary re-validates the live grant and this fresh claim on the
        # owning connection before the secondary process starts.
        report = run_critic_fallback_review(
            request, authority_connection=machine.connection, authority_now_utc=now_utc, secondary_claim=secondary,
            live_contract_fingerprint_fn=(
                (lambda: _live_contract_fingerprint(machine, task, cfg)) if contract_fp else None
            ),
        )
    except ScopedAuthorityError as error:
        _settle_launch_claim(machine, secondary, "refused", str(error), actor=claimed_by, confirm=False)
        if raise_on_refusal:
            raise GovernanceError(error.code, str(error)) from error
        return decline_critic_fallback(request, f"fallback refused before launch [{error.code}]: {error}"), None
    return report, secondary


def _run_cli_critic(
    machine: Any, task: Any, cfg: Any, *, contract_fp: str, claims: list[Any],
    authority_check: Callable[[datetime], Any] | None = None, **critic_kwargs: Any,
) -> Any:
    """Run the primary critic with the fallback deferred to this (owning) thread.

    The primary reviewer claim is consumed immediately before the critic process starts
    (CP04): a goal stop committed after the claim refuses with zero critic processes.
    """
    _fence_primary_reviewer_claim(machine, claims[0] if claims else None, actor="cli:review")
    try:
        return run_critic_review(task, defer_fallback=True, **critic_kwargs)
    except CriticFallbackRequested as deferred:
        # The primary process ran and its model was rejected: its claim is confirmed and consumed.
        _settle_launch_claim(machine, claims[0], "model_rejected", str(deferred), actor="cli:review")
        report, secondary = _owner_critic_fallback(
            machine, task, cfg, deferred.request, contract_fp=contract_fp, claimed_by="cli:review:fallback",
            authority_check=authority_check,
        )
        if secondary is not None:
            claims.append(secondary)
        return report


def _diff_rename_fields(diff_meta: Mapping[str, Any]) -> dict[str, Any]:
    """The rename disclosure (full pair list) shared by the critic call, previews and receipts."""
    return {
        "diff_rename_mode": diff_meta.get("diff_rename_mode", "no_renames"),
        "diff_renames": list(diff_meta.get("diff_renames", ())),
    }


def _review_override_scope(arguments: argparse.Namespace) -> Path:
    """The repo a review's override scope is checked against: the task's, else the working directory."""
    try:
        with _open_machine(arguments.db, arguments.state_out) as machine:
            return Path(machine.find_task(arguments.task_id, project=arguments.project).repo_root)
    except Exception:
        return Path.cwd()


def _review(arguments: argparse.Namespace) -> int:
    # "--reviewer auto" (or blank) means automatic routing, exactly like no --reviewer.
    arguments.reviewer = normalize_reviewer_choice(arguments.reviewer)
    cfg = load_config(getattr(arguments, "config_path", None))
    # Finding D first: inspected at entry, before --detach, --dry-run, validation or any refusal.
    review_inspection = _inspect_override_for(_review_override_scope(arguments), cfg=cfg)
    _warn_bad_override(review_inspection, arguments)
    override_applied = False
    review_override_note: str | None = None
    review_override_fields: dict[str, Any] = {}
    if arguments.override_reason is not None:
        arguments.override_reason = arguments.override_reason.strip()
        if len("".join(arguments.override_reason.split())) < 12:
            raise ValueError("--override reason must be at least 12 characters explaining why an extra review round is justified (or use 'pitloop accept --reason ...' / 'git reset')")
        if not arguments.json:
            print('Consider pitloop accept --reason "<named checks>" or git reset and redesign to avoid extra review loops.', file=sys.stderr)
    has_override = bool(arguments.override_reason)
    if getattr(arguments, "detach", False) and not arguments.dry_run:
        with _open_machine(arguments.db, arguments.state_out) as machine:
            task = machine.find_task(arguments.task_id, project=arguments.project)
            wt = Path(task.worktree) if task.worktree else default_worktree_path(Path(task.repo_root), task.task_id)
            receipt_target = arguments.receipt_out or _default_receipt_path(task, cfg)
        log_path = wt.parent / f"{task.task_id}.review.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        child_argv = [sys.executable, "-m", "pitloop.cli"]
        raw = list(sys.argv[1:])
        filtered = [arg for arg in raw if arg != "--detach"]
        child_argv.extend(filtered)
        with log_path.open("a", encoding="utf-8") as log_handle:
            proc = subprocess.Popen(
                child_argv,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=dict(os.environ),
            )
        payload = {
            "detached": True,
            "pid": proc.pid,
            "task_id": task.task_id,
            "project": task.project,
            "log_path": str(log_path),
            "receipt_path": str(receipt_target),
            **_bad_override_fields(review_inspection, arguments),
        }
        if arguments.json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(
                f"Detached review started (pid={proc.pid}, rollover-safe) · "
                f"{task.project}/{task.task_id}\n"
                f"  [log]     {log_path}\n"
                f"  [receipt] {receipt_target}"
            )
        return 0

    with _open_machine(arguments.db, arguments.state_out) as machine, contextlib.ExitStack() as admission:
        task = machine.find_task(arguments.task_id, project=arguments.project)
        review_lock_held: Callable[[], bool] | None = None
        if not arguments.dry_run:
            # Serialize review admission with every other CLI review and MCP gate for this task
            # before any round is read: a second concurrent invocation fails closed here.
            review_lock_held = admission.enter_context(_review_admission(arguments, task.project, task.task_id))
            task = machine.find_task(arguments.task_id, project=arguments.project)
            # An amendment between lock acquisition and this capture deletes our row: fail closed
            # before adopting the amended contract, claiming a reviewer or spawning a critic.
            if not review_lock_held():
                raise StaleContractError(
                    f"{task.project}/{task.task_id}: the contract changed before this review was admitted; "
                    "its admission lock was revoked, rerun the review"
                )
        # Bind this review to the attempt and contract as they are when it starts.
        contract_fp = contract_fingerprint_for_task(task, cfg)
        worktree_path = (
            Path(task.worktree)
            if task.worktree
            else default_worktree_path(Path(task.repo_root), task.task_id)
        )
        review_override = review_inspection.override
        review_decision = _role_decision(
            "reviewer", review_inspection, cfg, arguments,
            requested_harness=normalize_reviewer_choice(arguments.reviewer), requested_model=arguments.model,
        )
        _emit_override_report(review_decision, as_json=bool(arguments.json), problem_reported=True)
        review_override_fields = _override_fields(review_decision)
        override_applied = review_decision.override_applied
        review_requested_model = arguments.model
        arguments.reviewer = review_decision.harness
        arguments.model = review_decision.model
        if arguments.model and arguments.model != review_requested_model and arguments.reviewer:
            arguments.model = resolve_model_for_harness(
                arguments.reviewer, arguments.model, custom=cfg.harnesses,
            )
        if review_override is not None and override_applied:
            review_override_note = review_override.summary()
            if not arguments.json:
                print(f"override active: {review_override_note}")
        review_spec = resolve_project_review_spec(cfg, task.project)
        # Strict by default, exactly like MCP pitloop_gate and the loop; an explicit opt-out is
        # recorded on the receipt so the CLI never silently runs a weaker policy.
        if getattr(arguments, "allow_same_vendor", False) and getattr(arguments, "enforce_opposite_vendor", False):
            raise ValueError("--allow-same-vendor conflicts with --enforce-opposite-vendor")
        if getattr(arguments, "skip_coverage", False) and getattr(arguments, "require_coverage", False):
            raise ValueError("--no-require-coverage conflicts with --require-coverage")
        # An active 'pitloop use' override that pins a same-family reviewer is an explicit,
        # recorded opt-out of the opposite-vendor rule, unless config or
        # --enforce-opposite-vendor demands that rule (then the review still fails closed).
        override_same_family = bool(
            review_override is not None and override_applied
            and getattr(review_override, "allow_same_family", False)
        )
        (effective_coverage, effective_enforce), review_opt_outs = resolve_review_policy(
            review_spec,
            allow_same_vendor=bool(getattr(arguments, "allow_same_vendor", False)) or override_same_family,
            skip_coverage=bool(getattr(arguments, "skip_coverage", False)),
            demand_opposite_vendor=bool(getattr(arguments, "enforce_opposite_vendor", False)),
            demand_coverage=bool(getattr(arguments, "require_coverage", False)),
        )
        skipped_identity = review_identity_payload(
            None, author_executor=task.executor, author_model=task.model or None,
            custom_harnesses=cfg.harnesses, enforce_opposite_vendor=effective_enforce,
            require_coverage=effective_coverage, policy_opt_outs=review_opt_outs,
        )
        tier_cap = review_spec.max_rounds_by_tier.get(task.tier, default_max_rounds_for_tier(task.tier))
        # Scoped enforcement (CP02) applies whenever --review-auth-id was supplied (even blank,
        # which then fails closed) or --require-scoped-authority was given; free text and
        # --force never extend a scoped limit.
        raw_review_auth_id = getattr(arguments, "review_auth_id", None)
        review_auth_id = (raw_review_auth_id or "").strip() or None
        scoped_mode = raw_review_auth_id is not None or bool(getattr(arguments, "require_scoped_authority", False))
        run_critic, tier_note = should_run_critic(task.tier, force=arguments.force)
        if tier_cap == 0 and not arguments.force and not has_override and raw_review_auth_id is None:
            run_critic, tier_note = False, "Configured zero-round cap skips AI critic after deterministic checks pass"
        elif tier_cap == 0 and not scoped_mode:
            # Legacy only: --force/--override run a zero-cap task under the tier default.
            tier_cap = default_max_rounds_for_tier(task.tier)
        if not run_critic:
            _, current_head = resolve_task_diff_range(worktree_path, base_ref=task.base_ref, base_sha=task.base_sha)
            prerequisite = check_stage1_prerequisite(
                machine.connection, project=task.project, task_id=task.task_id, head_sha=current_head,
                attempt_id=task.attempt_id, contract_fingerprint=contract_fp,
            )
            if not prerequisite.ok:
                raise VerificationError(prerequisite.reason)
            latest_v = prerequisite.latest_verification
            skip_admission = _prospective_admission(machine, task, cfg, current_head, contract_fp, None)
            skip_state, skip_reason = (
                ("ready_to_merge", tier_note) if skip_admission.admitted else
                ("needs_you", f"No critic ran and admission refused [{skip_admission.code}]: {skip_admission.reason}"[:300])
            )
            receipt_target = arguments.receipt_out or _default_receipt_path(task, cfg)
            updated = _publish_gate_evidence(
                machine, task, evidence=None, receipt_target=receipt_target, section="review",
                to_state=skip_state, source="review:tier1-skip", reason=skip_reason, command="review",
                admission_held=review_lock_held,
                contract_fp=contract_fp, config_path=getattr(arguments, "config_path", None),
                section_payload={
                    **skipped_identity,
                    "skipped": True,
                    "verdict": "approve",
                    "blocker_count": 0,
                    "summary": tier_note,
                    "reason": tier_note,
                    "head_sha": latest_v.get("head_sha"),
                    "truncated": False,
                },
            )
            payload = {
                "skipped": True, "receipt_path": str(receipt_target), "reason": tier_note,
                "task": updated.to_dict(), "admission": skip_admission.to_dict(),
                "passed": bool(skip_admission.admitted),
                **review_override_fields,
            }
            if arguments.json:
                print(json.dumps(payload, ensure_ascii=False))
            else:
                print(f"Review skipped ({tier_note}) · {updated.project}/{updated.task_id} -> {updated.state}")
            return 0 if skip_admission.admitted else 1

        base_sha, head_sha = resolve_task_diff_range(
            worktree_path,
            base_ref=task.base_ref,
            base_sha=task.base_sha,
            override_base=getattr(arguments, "base", None),
        )
        effective_excludes: list[str] = []
        if not getattr(arguments, "include_evidence", False):
            effective_excludes.extend(DEFAULT_REVIEW_EXCLUDES)
        for pat in (getattr(arguments, "exclude", None) or []):
            if pat and pat.strip() and pat.strip() not in effective_excludes:
                effective_excludes.append(pat.strip())

        prior_reviews = list_critic_reviews(machine.connection, task.project, task.task_id)
        # Shared with MCP pitloop_gate: the persisted round count is a floor (an amendment's
        # superseded rows plus a later error row never reset it), and an error spends no round.
        min_next_round = next_governed_round(prior_reviews, completed_rounds=task.review_rounds)
        has_override = bool(arguments.override_reason and arguments.override_reason.strip())
        if getattr(arguments, "round_override", None) is not None:
            requested_round = int(arguments.round_override)
            if requested_round < 1:
                raise ValueError("--round must be a positive integer")
            if requested_round < min_next_round and scoped_mode:
                # Never rewind under scoped enforcement, even with --override: an exhausted
                # extension cannot be reused by replaying an earlier round number.
                raise RoundCapError(
                    f"--round {requested_round} cannot rewind below persisted round history "
                    f"(next round is {min_next_round}); " + SCOPED_AUTHORITY_FREE_TEXT_REFUSAL
                )
            if requested_round < min_next_round and not has_override:
                raise RoundCapError(
                    f"--round {requested_round} cannot rewind below persisted round history "
                    f"(next round is {min_next_round}); pass --override '<reason>' to authorize reuse, "
                    'use pitloop accept --reason "<named checks>", or git reset and redesign.'
                )
            next_round = requested_round
        else:
            next_round = min_next_round

        default_cap = default_max_rounds_for_tier(task.tier)
        cap_source = "config" if tier_cap != default_cap else "default"
        explicit_round_cap = False
        scoped_decision = None
        approved_base_cap = None
        requested_cap = None
        configured_tier_cap = review_spec.max_rounds_by_tier.get(task.tier)
        if scoped_mode:
            # CP02 pre-flag limit: the approved base cap is fixed before --max-rounds is read,
            # and --max-rounds may only tighten it. Raising the cap or the round above it needs a
            # valid grant for this exact (project, task, attempt); nothing is clamped silently.
            requested_cap = None
            if arguments.max_rounds is not None:
                requested_cap = int(arguments.max_rounds)
                if requested_cap < 1:
                    raise ValueError("--max-rounds must be a positive integer")
            approved_base_cap = approved_base_round_cap(default_cap, configured_tier_cap)
            try:
                scoped_decision = decide_scoped_round_limit(
                    conn=machine.connection, project=task.project, task_id=task.task_id,
                    attempt_id=int(task.attempt_id or 1), requested_round=next_round,
                    approved_base_cap=approved_base_cap, requested_max_rounds=requested_cap,
                    auth_id=review_auth_id,
                )
            except GovernanceError as error:
                message = (
                    f"Review round {next_round} (requested cap {requested_cap}) exceeds automated cap "
                    f"({approved_base_cap} for tier {task.tier}); "
                    f"scoped authorization refused [{error.code}]: {error.detail or error.code}"
                )
                if error.code == "missing_round_authorization":
                    message += "; " + SCOPED_AUTHORITY_FREE_TEXT_REFUSAL
                raise RoundCapError(message) from error
            effective_max_rounds = scoped_decision.round_limit
        elif arguments.max_rounds is not None:
            requested_cap = int(arguments.max_rounds)
            if requested_cap < 1:
                raise ValueError("--max-rounds must be a positive integer")
            if requested_cap > HARD_MAX_ROUNDS and not has_override:
                raise ValueError(
                    f"--max-rounds {requested_cap} exceeds the hard cap ({HARD_MAX_ROUNDS}); "
                    "pass --override '<reason>' to authorize more"
                )
            effective_max_rounds = requested_cap
            explicit_round_cap = True
        else:
            effective_max_rounds = tier_cap
        review_timeout = arguments.timeout
        if review_timeout is None:
            review_timeout = 600.0 if getattr(arguments, "full_diff", False) else 300.0

        # The effective strictness this review runs with (resolved above; opt-outs are recorded).
        review_strictness = (effective_coverage, effective_enforce)
        # A delta review may build only on a prior review that admission itself would accept as
        # part of the chain: published, same attempt and contract, and at least this strict.
        # Otherwise the review runs in full before any critic round is spent.
        prior_review = qualifying_delta_base(
            machine.connection, project=task.project, task_id=task.task_id,
            attempt_id=int(task.attempt_id or 1), contract_fingerprint=contract_fp,
            base_sha=base_sha, required=review_strictness,
        )
        diff_start_sha, review_mode, prior_head_sha, prior_blockers = base_sha, "full", None, ()
        if next_round >= 2 and not getattr(arguments, "full_diff", False) and prior_review is not None:
            diff_start_sha, head_sha, review_mode = resolve_delta_diff_range(
                worktree_path, base_sha=base_sha, prior_head_sha=prior_review.get("head_sha"), head_sha=head_sha,
            )
            if review_mode == "delta":
                prior_head_sha = prior_review.get("head_sha")
                prior_blockers = extract_prior_blockers(prior_review)
        all_changed = get_changed_files(worktree_path, diff_start_sha, head_sha)
        excluded_paths = match_excluded_paths(all_changed, effective_excludes)
        diff_meta: dict[str, Any] = {}
        diff_text = get_review_diff(
            worktree_path, diff_start_sha, head_sha, context_lines=3, exclude_globs=effective_excludes,
            max_diff_chars=arguments.max_diff_chars, metadata_out=diff_meta,
        )
        diff_rename_fields = _diff_rename_fields(diff_meta)
        reviewable_files = [p for p in all_changed if p not in excluded_paths]
        product_files = [p for p in reviewable_files if not _is_test_or_doc_path(p)]
        evidence_bloat_warning = _evidence_bloat_warning(excluded_paths, product_files, review_spec)
        if evidence_bloat_warning and not arguments.json:
            print(evidence_bloat_warning["message"], file=sys.stderr)
        if excluded_paths:
            manifest = format_excluded_manifest(worktree_path, excluded_paths)
            if diff_text.strip():
                diff_text = manifest + "\n" + diff_text
            else:
                diff_text = manifest

        prompt_sidecar = worktree_path.parent / f"{task.task_id}.prompt.md"
        frame_text = prompt_sidecar.read_text(encoding="utf-8", errors="replace") if prompt_sidecar.is_file() else ""
        if arguments.dry_run:
            from .critic import resolve_critic_target

            # The same selection the real review makes: provider-aware and as strict as the policy.
            preview_refusal = None
            try:
                chosen_reviewer, chosen_model = resolve_critic_target(
                    task.executor,
                    reviewer=arguments.reviewer,
                    model=arguments.model,
                    custom_harnesses=cfg.harnesses,
                    author_model=task.model or None,
                    strict=effective_enforce,
                )
            except ValueError as error:
                if not effective_enforce or arguments.reviewer:
                    raise
                chosen_reviewer, chosen_model, preview_refusal = None, None, str(error)
            preview = {
                **({"critic_refusal": preview_refusal} if preview_refusal else {}),
                **review_override_fields,
                "author_provider": skipped_identity["author_provider"],
                "task_id": task.task_id,
                "project": task.project,
                **({"active_override": review_override_note} if review_override_note else {}),
                "review_mode": review_mode,
                "prior_head_sha": prior_head_sha,
                "round_num": next_round,
                "max_rounds": effective_max_rounds,
                "reviewer": chosen_reviewer,
                "model": chosen_model,
                "base_sha": base_sha,
                "head_sha": head_sha,
                "require_coverage": effective_coverage,
                "enforce_opposite_vendor": effective_enforce,
                "policy_opt_outs": list(review_opt_outs),
                "diff_chars": len(diff_text),
                **diff_rename_fields,
                "excluded_paths": excluded_paths,
            }
            if arguments.json:
                print(json.dumps(preview, ensure_ascii=False))
            else:
                print(
                    f"[dry-run] review R{next_round}/{effective_max_rounds} · "
                    f"{task.project}/{task.task_id} · head={head_sha[:12]} · "
                    f"reviewer={chosen_reviewer} ({chosen_model}) · "
                    f"diff={len(diff_text)} chars (excluded={len(excluded_paths)} files)"
                )
            return 0

        enforce_task_budget(machine, task.project, task.task_id, spec=cfg.budgets)
        if scoped_mode:
            pass  # decided above, before any dry-run or critic (scoped_decision)
        elif next_round > effective_max_rounds and not (
            arguments.override_reason and arguments.override_reason.strip()
        ):
            if effective_max_rounds < HARD_MAX_ROUNDS:
                raise_hint = f"pass --max-rounds {min(effective_max_rounds + 1, HARD_MAX_ROUNDS)} or --override"
            else:
                raise_hint = "pass --override"
            raise RoundCapError(
                f"Review round {next_round} exceeds automated cap ({effective_max_rounds} for tier {task.tier}) "
                f"from {'--max-rounds' if explicit_round_cap else cap_source}; {raise_hint}. "
                'Use pitloop accept <task_id> --reason "<named checks>", git reset and redesign, or --override "<reason>".'
            )

        plan = build_gate_execution_plan(cfg, task)
        prerequisite = check_stage1_prerequisite(
            machine.connection, project=task.project, task_id=task.task_id, head_sha=head_sha,
            attempt_id=task.attempt_id, contract_fingerprint=contract_fp,
        )
        if not prerequisite.ok:
            raise VerificationError(prerequisite.reason)
        verified_base = (prerequisite.latest_verification or {}).get("base_sha")
        if base_sha != verified_base:
            # A review must cover the whole range Stage 1 verified; --base may not narrow it.
            raise VerificationError(
                f"Review range {base_sha[:12]}..{head_sha[:12]} does not match the verified range "
                f"{str(verified_base)[:12]}..{head_sha[:12]}; drop --base (or re-verify with the same base)."
            )
        custom_excludes = [p.strip() for p in (getattr(arguments, "exclude", None) or []) if p and p.strip()]
        if custom_excludes:
            raise VerificationError(
                f"--exclude {custom_excludes} would hide changed files from the required review; "
                "only the default evidence exclusions are allowed for an admissible review."
            )
        # Resolve the canonical primary reviewer once, under the effective opposite-vendor policy;
        # the claim is bound to it and the critic executes exactly it (no second selection).
        critic_target, critic_target_error = resolve_primary_critic_target(
            task, reviewer=arguments.reviewer, model=arguments.model, custom_harnesses=cfg.harnesses,
            enforce_opposite_vendor=effective_enforce,
        )
        authority_check = scoped_round_authority_check(
            machine.connection, project=task.project, task_id=task.task_id, attempt_id=int(task.attempt_id or 1),
            requested_round=next_round, approved_base_cap=approved_base_cap, requested_max_rounds=requested_cap,
            auth_id=review_auth_id,
        ) if scoped_mode else None
        # Durably issue and claim the primary reviewer launch before "reviewing" and before any
        # critic process: a refusal or storage failure leaves the task state untouched. The live
        # grant row is re-checked inside the claim. No reviewer resolved: nothing can launch.
        primary_claim = _claim_reviewer_launch(
            machine, task, cfg, contract_fp=contract_fp, executor=critic_target[0],
            claimed_by="cli:review", authority_check=authority_check,
        ) if critic_target is not None else None
        # Bound to the attempt and contract the claim was issued for (as MCP does): an amended
        # or recreated task is never moved to reviewing and the unused claim is settled.
        claimed_attempt_id = int(task.attempt_id or 1)

        def _review_contract_guard(current: Any) -> bool:
            # A revoked admission lock (amended A -> B -> A included) never passes, whatever the text says.
            if review_lock_held is not None and not review_lock_held():
                return False
            try:
                return contract_fingerprint_for_task(current, cfg) == contract_fp
            except Exception:  # cannot prove the contract: fail closed
                return False

        # Launchability, attempt and contract are re-checked on the live row inside the transition
        # (a planner hold committed after the claim is kept); a refusal settles the claim refused.
        task = _enter_primary_reviewing(
            machine, task, source="review", attempt_id=claimed_attempt_id, contract_guard=_review_contract_guard,
            claim=primary_claim, actor="cli:review",
        )
        latest_v = prerequisite.latest_verification
        v_summary = ""
        if latest_v is not None:
            v_summary = (
                f"Stage 1 verification passed={bool(latest_v['passed'])} "
                f"secrets={latest_v['secret_count']} scope_violations={latest_v['scope_violation_count']}"
            )
        if excluded_paths:
            v_summary = (v_summary + "\n" if v_summary else "") + (
                f"Excluded {len(excluded_paths)} evidence/snapshot path(s) from prose diff: {excluded_paths[:15]}"
            )

        critic_launch_claims = [primary_claim]
        if scoped_mode:
            scoped_critic_kwargs: dict[str, Any] = {
                "max_rounds": scoped_decision.requested_max_rounds,
                "configured_tier_cap": configured_tier_cap,
                # The exact base cap decided above (a configured 0 stays 0).
                "approved_base_cap": approved_base_cap,
                "review_auth_id": review_auth_id,
                "require_scoped_authority": True,
                "authority_connection": machine.connection,
            }
        else:
            scoped_critic_kwargs = {"max_rounds": effective_max_rounds}
        try:
            report = _run_cli_critic(
                machine, task, cfg, contract_fp=contract_fp, claims=critic_launch_claims,
                authority_check=authority_check,
                critic_target=critic_target, critic_target_error=critic_target_error,
                base_sha=base_sha,
                head_sha=head_sha,
                diff_text=diff_text,
                round_num=next_round,
                reviewer=arguments.reviewer,
            model=arguments.model,
            verification_summary=v_summary,
            override_reason=arguments.override_reason,
            max_diff_chars=arguments.max_diff_chars,
            **diff_rename_fields,
            frame_text=frame_text,
            timeout_sec=review_timeout,
            custom_harnesses=cfg.harnesses,
            prior_blockers=prior_blockers, review_mode=review_mode, prior_head_sha=prior_head_sha,
            excluded_paths=excluded_paths, exclude_globs=effective_excludes,
            changed_files=reviewable_files,
            require_coverage=effective_coverage,
            enforce_opposite_vendor=effective_enforce,
            allow_explicit_up_to_hard_cap=explicit_round_cap,
            mcp_allowlist=plan.mcp_allowlist,
            attempt_id=task.attempt_id,
            contract_fingerprint=contract_fp,
            **scoped_critic_kwargs,
            )
        except BaseException as critic_error:
            pre_launch_refusal = isinstance(critic_error, RoundCapError)  # incl. ScopedAuthorityError
            for claim in critic_launch_claims:
                # Unknown whether a process started: never confirmed, so the claim becomes "failed".
                _settle_launch_claim(machine, claim, "refused" if pre_launch_refusal else "error",
                                     f"{type(critic_error).__name__}: {critic_error}",
                                     actor="cli:review", confirm=False)
            if pre_launch_refusal:
                # Refused before any critic process (e.g. the grant was revoked or expired after
                # the claim): never leave the task stuck in "reviewing" with no critic running.
                _recover_from_reviewing(
                    machine, task, attempt_id=claimed_attempt_id, contract_guard=_review_contract_guard,
                    reason=f"Review refused before any critic started: {critic_error}"[:500],
                )
            raise
        # Persist exactly the range and identity this gate sent to the critic.
        if is_dataclass(report):
            report = replace(
                report, base_sha=base_sha, head_sha=head_sha, review_mode=review_mode,
                prior_head_sha=prior_head_sha, attempt_id=task.attempt_id, contract_fingerprint=contract_fp,
            )
        review_id = save_critic_review(
            machine.connection, report, diff_chars=len(diff_text),
            product_files=len(product_files), excluded_files=len(excluded_paths),
            excluded_paths=excluded_paths,
            attempt_id=task.attempt_id, contract_fingerprint=contract_fp, pending=True,
            strictness=review_strictness,
        )
        machine.connection.commit()
        _settle_critic_claim(machine, critic_launch_claims[-1], report, actor="cli:review")
        evidence = ("critic_reviews", "review_id", review_id)
        if report.round_num >= 2 and prior_head_sha and prior_head_sha != head_sha:
            _passive_telemetry(machine.connection, "review", lambda: attribute_fold_churn(
                machine.connection, worktree_path, task.project, task.task_id,
                prev_head_sha=prior_head_sha, curr_head_sha=head_sha, round_num=report.round_num,
            ), task=task)
        same_family_override = False
        if override_applied and not effective_enforce:
            try:
                same_family_override = (
                    resolve_harness_spec(task.executor, custom=cfg.harnesses)[0].family
                    == resolve_harness_spec(report.reviewer, custom=cfg.harnesses)[0].family
                ) or (
                    getattr(report, "author_provider", None) is not None
                    and getattr(report, "author_provider", None) == getattr(report, "reviewer_provider", None)
                )
            except ValueError:
                same_family_override = False

        target_state, target_reason = next_state_from_critic(
            report, max_rounds=effective_max_rounds, tier=task.tier,
            allow_explicit_up_to_hard_cap=explicit_round_cap,
            # A scoped limit (possibly extended by a grant) is already governed: never re-clamped.
            scoped_round_limit=effective_max_rounds if scoped_mode else None,
        )
        prospective = None
        if target_state == "ready_to_merge":
            _, current_head = resolve_task_diff_range(
                worktree_path, base_ref=task.base_ref, base_sha=task.base_sha,
            )
            fresh = machine.get_task(task.project, task.task_id)
            fresh_fp = contract_fingerprint_for_task(fresh, cfg) if fresh is not None else None
            if current_head != head_sha:
                target_state = "needs_you"
                target_reason = "HEAD moved during review; re-run verify and review"
            elif fresh is None or fresh.attempt_id != task.attempt_id or fresh_fp != contract_fp:
                target_state = "needs_you"
                target_reason = "Task contract or attempt changed during review; re-run verify and review"
            else:
                # The critic approved; the shared admission gate decides readiness.
                prospective = _prospective_admission(machine, task, cfg, head_sha, contract_fp, evidence)
                if not prospective.admitted:
                    target_state = "needs_you"
                    target_reason = f"Critic approved but admission refused [{prospective.code}]: {prospective.reason}"[:300]

        receipt_target = arguments.receipt_out or _default_receipt_path(task, cfg)
        review_identity = review_identity_payload(
            report, author_executor=task.executor, author_model=task.model or None,
            custom_harnesses=cfg.harnesses, enforce_opposite_vendor=effective_enforce,
            require_coverage=effective_coverage, policy_opt_outs=review_opt_outs,
        )
        try:
            updated = _publish_gate_evidence(
                machine, task, evidence=evidence, receipt_target=receipt_target, section="review",
                section_payload={
                    "review_mode": report.review_mode,
                    "prior_head_sha": report.prior_head_sha,
                    "downgraded_count": report.downgraded_count,
                    **({"evidence_bloat_warning": evidence_bloat_warning} if evidence_bloat_warning else {}),
                    "review_id": review_id,
                    "round_num": report.round_num,
                    "reviewer": report.reviewer,
                    "model": report.model,
                    "base_sha": report.base_sha,
                    "head_sha": report.head_sha,
                    "verdict": report.verdict,
                    "summary": report.summary,
                    "blocker_count": len(report.blockers),
                    "note_count": len(report.notes),
                    "diff_chars_total": len(diff_text),
                    "diff_chars_sent": len(diff_text) if len(diff_text) <= arguments.max_diff_chars else 0,
                    "diff_lines_total": len(diff_text.splitlines()),
                    "diff_lines_sent": len(diff_text.splitlines()) if len(diff_text) <= arguments.max_diff_chars else 0,
                    "excluded_file_count": len(excluded_paths),
                    "excluded_paths": excluded_paths[:50],
                    "truncated": len(diff_text) > arguments.max_diff_chars,
                    **diff_rename_fields,
                    "override_reason": report.override_reason,
                    **({"review_auth_id": report.review_auth_id} if getattr(report, "review_auth_id", None) else {}),
                    "created_at": report.created_at,
                    "attempt_id": report.attempt_id,
                    "contract_fingerprint": report.contract_fingerprint,
                    **review_identity,
                    **({"same_family_override": True} if same_family_override else {}),
                    **({"active_override": review_override_note} if review_override_note else {}),
                },
                to_state=target_state, source=f"review:{report.reviewer}", reason=target_reason,
                command="review", admission_held=review_lock_held,
                contract_fp=contract_fp, config_path=getattr(arguments, "config_path", None),
                review_rounds=task.review_rounds if report.verdict == "error" else max(task.review_rounds, report.round_num),
                last_review_lane=report.reviewer,
            )
        except TaskHeldError as held:
            # A planner hold committed during the review wins inside the publication transaction:
            # nothing published or admitted, the hold and its reason kept; report the raw verdict.
            current = machine.get_task(task.project, task.task_id)
            held_payload = {
                "verdict": report.verdict, "passed": False, "held": True,
                "admission": _held_refusal(held, candidate_sha=report.head_sha, attempt_id=task.attempt_id,
                                           contract_fp=contract_fp),
                "review_id": review_id, "head_sha": report.head_sha, "review_mode": report.review_mode,
                "report": report.to_dict(), "review_identity": review_identity,
                "task": current.to_dict() if current is not None else None,
            }
            if arguments.json:
                print(json.dumps(held_payload, ensure_ascii=False))
            print(f"OCX review not published: {held}", file=sys.stderr)
            return 1
        except StaleContractError as stale:
            # The contract (or its policy) changed during this review: the evidence is retired
            # and the receipt on disk is untouched; report the raw verdict and the refusal.
            current = machine.get_task(task.project, task.task_id)
            refusal = {
                "admitted": False, "code": "contract_changed", "reason": str(stale),
                "candidate_sha": report.head_sha, "attempt_id": task.attempt_id,
                "contract_fingerprint": contract_fp,
            }
            stale_payload = {
                "verdict": report.verdict, "admission": refusal, "passed": False, "stale": True,
                "review_id": review_id, "head_sha": report.head_sha, "review_mode": report.review_mode,
                "report": report.to_dict(), "review_identity": review_identity,
                "task": current.to_dict() if current is not None else None,
            }
            if arguments.json:
                print(json.dumps(stale_payload, ensure_ascii=False))
            print(f"OCX review not published: {stale}", file=sys.stderr)
            return 1
        auto_mined_count: int | None = None
        if _auto_mw_enabled():
            auto_mined_count = _apply_auto_mw_on_review(machine, task, report, target_state=updated.state)
        # The raw critic verdict and the admission decision are reported separately; a HEAD
        # that moved during the review fails admission (worktree_drift).
        admission = _admission_snapshot(
            machine, task, cfg, report.head_sha, expected_attempt_id=task.attempt_id,
            expected_contract_fingerprint=contract_fp, config_path=getattr(arguments, "config_path", None),
        )
    gate_passed = report.verdict == "approve" and bool(admission.get("admitted"))
    import hashlib as _hashlib
    receipt_sha256 = _hashlib.sha256(receipt_target.read_bytes()).hexdigest()
    payload = {
        **({"active_override": review_override_note} if review_override_note else {}),
        **review_override_fields,
        "verdict": report.verdict,
        "admission": admission,
        "passed": gate_passed,
        "review_mode": report.review_mode,
        "prior_head_sha": report.prior_head_sha,
        "downgraded_count": report.downgraded_count,
        **({"evidence_bloat_warning": evidence_bloat_warning} if evidence_bloat_warning else {}),
        "review_id": review_id,
        "head_sha": report.head_sha,
        "receipt_path": str(receipt_target),
        "receipt_sha256": receipt_sha256,
        "receipt_file_sha256": receipt_sha256,
        "report": report.to_dict(),
        "review_identity": review_identity,
        "task": updated.to_dict(),
    }
    if auto_mined_count is not None:
        payload["auto_mw"] = {"enabled": True, "mined_proposals": auto_mined_count}
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(
            f"Review R{report.round_num} {report.verdict.upper()} · {updated.project}/{updated.task_id} · "
            f"head={report.head_sha} · reviewer={report.reviewer} ({report.model}) · "
            f"blockers={len(report.blockers)} notes={len(report.notes)} · state={updated.state}\n"
            f"  [receipt] {receipt_target} (sha256={receipt_sha256})"
        )
        if report.verdict == "error":
            print(f"  [error] {report.summary}", file=sys.stderr)
        if report.downgraded_count:
            print(f"  {report.downgraded_count} excluded-path blocker(s) auto-downgraded to notes.")
        for item in report.blockers:
            loc = f"{item.file_path}:{item.line_number}" if item.file_path and item.line_number else (item.file_path or "-")
            print(f"  [BLOCKER] {loc} · {item.title}: {item.detail}")
        for item in report.notes:
            loc = f"{item.file_path}:{item.line_number}" if item.file_path and item.line_number else (item.file_path or "-")
            print(f"  [note]    {loc} · {item.title}")
    if report.verdict == "approve" and not gate_passed and not arguments.json:
        print(f"  [admission] refused: {admission.get('reason')}", file=sys.stderr)
    _notify_review_verdict(updated, report, updated.state, db_path=arguments.db)
    return 0 if gate_passed else 1

def _parse_expires_at(raw: str | None) -> str | None:
    """Normalize --expires-at to a UTC ISO timestamp in the future; None means no expiry."""
    if raw is None or not str(raw).strip():
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"--expires-at must be an ISO 8601 timestamp (got {raw!r})") from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    if parsed <= datetime.now(timezone.utc):
        raise ValueError(f"--expires-at {raw!r} is already in the past")
    return parsed.isoformat(timespec="seconds").replace("+00:00", "Z")


def _accept(arguments: argparse.Namespace) -> int:
    """Record a human waiver for the exact current head; never rewrite the critic's review."""
    reason = arguments.reason.strip()
    if len(reason) < 8:
        raise ValueError("--reason must be at least 8 characters naming the checks supporting acceptance")
    actor = (getattr(arguments, "actor", None) or "").strip() or "planner"
    expires_at = _parse_expires_at(getattr(arguments, "expires_at", None))
    cfg = load_config(getattr(arguments, "config_path", None))
    with _open_machine(arguments.db, arguments.state_out) as machine:
        task = machine.find_task(arguments.task_id, project=arguments.project)
        waiver_tiers = allowed_waiver_tiers(cfg, task.project)
        if task.tier not in waiver_tiers:
            raise VerificationError(
                f"Tier {task.tier} cannot be accepted on a human waiver (allowed tiers: {list(waiver_tiers)}); "
                "an opposite-vendor critic 'approve' is required, or configure review.allow_human_waiver_tiers."
            )
        contract_fp = contract_fingerprint_for_task(task, cfg)
        worktree_path = Path(task.worktree) if task.worktree else default_worktree_path(Path(task.repo_root), task.task_id)
        _, head_sha = resolve_task_diff_range(worktree_path, base_ref=task.base_ref, base_sha=task.base_sha)
        if not arguments.allow_unverified:
            prerequisite = check_stage1_prerequisite(
                machine.connection, project=task.project, task_id=task.task_id, head_sha=head_sha,
                attempt_id=task.attempt_id, contract_fingerprint=contract_fp,
            )
            if not prerequisite.ok:
                raise VerificationError(
                    "No passing Stage 1 verification for current HEAD (strict, current contract); "
                    "run 'pitloop verify' first or pass --allow-unverified."
                )
        latest = latest_non_error_review(list_critic_reviews(machine.connection, task.project, task.task_id))
        downgraded_blockers = int(latest.get("blocker_count", 0)) if latest and latest.get("verdict") == "changes_requested" else 0
        receipt_target = arguments.receipt_out or _default_receipt_path(task, cfg)
        _passive_telemetry(machine.connection, "accept", lambda: attribute_task_merge(
            machine.connection, worktree_path, task.project, task.task_id,
            merged_sha=head_sha, accepted_on_named_checks=True,
        ), task=task)
        if task.state == "failed":
            task = machine.transition_task(task.project, task.task_id, "running", source="accept:planner", reason="Preparing named-check acceptance")
        accepted_at = datetime.now(timezone.utc).isoformat()
        accepted_event_id = machine.record_accepted_event(
            task.project, task.task_id, reason=reason, head_sha=head_sha,
            downgraded_blockers=downgraded_blockers, attempt_id=task.attempt_id,
            contract_fingerprint=contract_fp, actor=actor, expires_at=expires_at, pending=True,
        )
        # The critic's review section stays exactly as the critic wrote it.
        waiver_section = {
            "accepted_on_named_checks": True,
            "actor": actor,
            "reason": reason,
            "head_sha": head_sha,
            "attempt_id": task.attempt_id,
            "contract_fingerprint": contract_fp,
            "tier": task.tier,
            "downgraded_blockers": downgraded_blockers,
            "accepted_at": accepted_at,
            "expires_at": expires_at,
            "waiver_event_id": accepted_event_id,
            "unverified": bool(arguments.allow_unverified),
            "critic_verdict": latest.get("verdict") if latest else None,
            "critic_head_sha": latest.get("head_sha") if latest else None,
        }
        try:
            updated = _publish_gate_evidence(
                machine, task, evidence=("waivers", "event_id", accepted_event_id),
                receipt_target=receipt_target, section="waiver", section_payload=waiver_section,
                to_state="ready_to_merge", source="accept:planner",
                reason=f"Accepted on named checks (downgraded {downgraded_blockers} blocker(s)): {reason}",
                command="accept",
                contract_fp=contract_fp, config_path=getattr(arguments, "config_path", None), on_failure="discard",
                refuse_held=False,  # the planner's own named-checks decision (unchanged behaviour)
            )
        except EvidencePersistenceError:
            raise
        except Exception:
            machine.discard_event(accepted_event_id)
            raise
        admission = _admission_snapshot(
            machine, task, cfg, head_sha, expected_attempt_id=task.attempt_id,
            expected_contract_fingerprint=contract_fp, config_path=getattr(arguments, "config_path", None),
        )
    payload = {
        "task": updated.to_dict(), "receipt_path": str(receipt_target), "waiver": waiver_section,
        "accepted_on_named_checks": True, "accept_reason": reason, "accepted_at": accepted_at,
        "downgraded_blockers": downgraded_blockers, "head_sha": head_sha, "admission": admission,
    }
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"Accepted {updated.project}/{updated.task_id} on named checks: {reason} · downgraded {downgraded_blockers} blocker(s) · state={updated.state}")
    return 0


def _reopen(arguments: argparse.Namespace) -> int:
    with _open_machine(arguments.db, arguments.state_out) as machine:
        task = machine.find_task(arguments.task_id, project=arguments.project)
        reopened = machine.reopen_task(
            task.project,
            task.task_id,
            to_state=arguments.to_state,
            source=arguments.source,
            reason=arguments.reason,
            herdr_pane_id=arguments.pane_id,
        )
        events = machine.get_events(reopened.project, reopened.task_id)
        latest_event = events[-1] if events else None
    payload = {
        "task": reopened.to_dict(),
        "event": (
            {
                "event_id": latest_event.event_id,
                "from_state": latest_event.from_state,
                "to_state": latest_event.to_state,
                "source": latest_event.source,
                "reason": latest_event.reason,
                "created_at": latest_event.created_at,
            }
            if latest_event is not None else None
        ),
    }
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        ev_id = latest_event.event_id if latest_event else "?"
        print(f"Reopened {reopened.project}/{reopened.task_id} -> {reopened.state} (event #{ev_id}: {reopened.reason})")
    return 0


def _dismiss_one(machine: TaskStateMachine, item: Any) -> dict[str, Any]:
    # Never archive a task whose worktree is still present with an unmerged branch!
    if _is_task_unmerged_or_present(item):
        next_state = "running" if item.state in ("needs_you", "failed") else item.state
        acked = machine.transition_task(
            item.project,
            item.task_id,
            next_state,
            source="dismiss:ack",
            reason="alert acknowledged (branch unmerged; kept active)",
        )
        return acked.to_dict()
    archived = machine.transition_task(
        item.project,
        item.task_id,
        "archived",
        source="dismiss",
        reason="dismissed merged/removed task from attention strip",
        herdr_pane_id="",
    )
    return archived.to_dict()


def _dismiss(arguments: argparse.Namespace) -> int:
    dismiss_all = bool(arguments.dismiss_all or arguments.task_id in (None, "all"))
    cleared: list[dict[str, Any]] = []
    with _open_machine(arguments.db, arguments.state_out) as machine:
        if dismiss_all:
            for item in machine.list_tasks(project=arguments.project, include_archived=False):
                if item.state in ("failed", "ready_to_merge", "needs_you"):
                    cleared.append(_dismiss_one(machine, item))
        else:
            target = machine.find_task(arguments.task_id, project=arguments.project)
            cleared.append(_dismiss_one(machine, target))
    if arguments.json:
        print(json.dumps({"cleared": cleared, "count": len(cleared)}, ensure_ascii=False))
    elif not cleared:
        print("Nothing to clear.")
    elif len(cleared) == 1:
        print(f"Cleared {cleared[0]['project']}/{cleared[0]['task_id']}.")
    else:
        print(f"Cleared {len(cleared)} tasks.")
    return 0


def _clean_merged(arguments: argparse.Namespace) -> int:
    """Sweep all non-archived managed tasks that are clean, non-running, and merged into base_ref."""
    dry_run = bool(getattr(arguments, "dry_run", False))
    keep_branch = bool(getattr(arguments, "keep_branch", False))
    delete_remote = bool(getattr(arguments, "delete_remote", False))
    protected_branches, protected_patterns = _remote_protection(arguments) if delete_remote else ((), ())
    cleaned: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    active_states = {"running", "verifying", "reviewing"}
    try:
        live_agents = list_herdr_agents()
        busy_panes = {
            a.pane_id for a in live_agents
            if a.pane_id and a.status in ("working", "blocked")
        }
    except Exception:
        busy_panes = set()

    with _open_machine(arguments.db, arguments.state_out) as machine:
        tasks = machine.list_tasks(project=arguments.project, include_archived=False)
        for task in tasks:
            if task.state in active_states:
                skipped.append({"project": task.project, "task_id": task.task_id, "reason": f"active_state:{task.state}"})
                continue
            if task.herdr_pane_id and task.herdr_pane_id in busy_panes:
                skipped.append({"project": task.project, "task_id": task.task_id, "reason": "busy_pane"})
                continue
            repo_root = Path(task.repo_root)
            if not repo_root.is_dir():
                skipped.append({"project": task.project, "task_id": task.task_id, "reason": "missing_repo"})
                continue
            worktree_path = Path(task.worktree) if task.worktree else default_worktree_path(repo_root, task.task_id)
            if worktree_path.exists():
                try:
                    if is_worktree_dirty(worktree_path):
                        skipped.append({"project": task.project, "task_id": task.task_id, "reason": "dirty_worktree"})
                        continue
                except WorktreeError:
                    skipped.append({"project": task.project, "task_id": task.task_id, "reason": "git_status_failed"})
                    continue
            into_ref = getattr(arguments, "into", None)
            merge_target = into_ref or task.base_ref
            try:
                if into_ref:
                    resolve_ref_sha(repo_root, into_ref)
                merge_proof = resolve_branch_merge_proof(
                    repo_root, task.branch, merge_target,
                    task_base_sha=task.base_sha, strict_base_ref=bool(into_ref),
                )
            except WorktreeError:
                merge_proof = None
            if merge_proof is None:
                skipped.append({"project": task.project, "task_id": task.task_id, "reason": "unmerged"})
                continue

            if dry_run:
                preview_item = {
                    "project": task.project,
                    "task_id": task.task_id,
                    "branch": task.branch,
                    "merge_target": merge_target,
                    "worktree": str(worktree_path),
                    "worktree_exists": worktree_path.exists(),
                    "dry_run": True,
                }
                if delete_remote:
                    preview_item["remote"] = _remote_delete_report(
                        repo_root, task.branch, merge_target, protected_branches, protected_patterns,
                        dry_run=True, strict=False)
                cleaned.append(preview_item)
                continue

            _clean_telemetry(machine.connection, task, worktree_path)
            _stamp_clean_merge(machine, task, merge_proof)
            removal = remove_worktree(
                repo_root,
                worktree_path,
                branch=task.branch,
                base_ref=merge_target,
                force=False,
                delete_branch=not keep_branch,
                strict_base_ref=bool(into_ref),
                task_id=task.task_id,
            )
            prune_worktree_trust(worktree_path)
            stopped = stop_task_containers(task.project, task.task_id)
            remote_report = (
                _remote_delete_report(
                    repo_root, task.branch, merge_target, protected_branches, protected_patterns,
                    dry_run=False, strict=False)
                if delete_remote else None
            )
            machine.transition_task(
                task.project,
                task.task_id,
                "archived",
                source="clean:merged",
                reason="merged worktree removed and archived",
            )
            cleaned_item = {
                "project": task.project,
                "task_id": task.task_id,
                "branch": task.branch,
                "removal": removal,
                "stopped_containers": stopped,
                "port_lease": _release_task_port_lease(
                    machine, load_config(getattr(arguments, "config_path", None)), task),
            }
            if remote_report is not None:
                cleaned_item["remote"] = remote_report
            cleaned.append(cleaned_item)

    payload = {"dry_run": dry_run, "cleaned": cleaned, "skipped": skipped}
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        prefix = "[dry-run] " if dry_run else ""
        print(f"{prefix}Cleaned {len(cleaned)} merged task(s) · skipped {len(skipped)}")
        for item in cleaned:
            print(f"  [clean] {item['project']}/{item['task_id']} ({item['branch']})")
            if "remote" in item:
                print(f"          {_remote_summary(item['remote'])}")
        for item in skipped:
            print(f"  [skip]  {item['project']}/{item['task_id']} ({item['reason']})")
    return 0


def _remote_protection(arguments: argparse.Namespace) -> tuple[tuple[str, ...], tuple[str, ...]]:
    guardrails = load_config(getattr(arguments, "config_path", None)).guardrails
    return tuple(guardrails.protected_branches), tuple(guardrails.protected_remote_patterns)


def _remote_delete_report(
    repo_root: Path, branch: str, merge_target: str, protected_branches: tuple[str, ...],
    protected_patterns: tuple[str, ...], *, dry_run: bool, strict: bool,
) -> dict[str, Any]:
    """Delete (or preview deleting) one origin branch; sweeps pass strict=False and record the reason."""
    try:
        return delete_remote_branch(
            repo_root, branch, merge_target=merge_target, protected_branches=protected_branches,
            protected_patterns=protected_patterns, dry_run=dry_run, strict=strict,
        )
    except WorktreeError:
        if strict:
            raise
        return {"remote_branch_deleted": False, "remote_skipped_reason": "push_failed", "remote_dry_run": dry_run}


def _remote_summary(report: dict[str, Any]) -> str:
    if report.get("remote_branch_deleted"):
        return f"[remote] deleted origin branch (proof={report.get('remote_proof')})"
    if report.get("would_delete_remote"):
        return f"[remote] would delete origin branch (proof={report.get('remote_proof')})"
    return f"[remote] kept origin branch ({report.get('remote_skipped_reason')})"


def _is_wave_ref(ref: str) -> bool:
    """True for a local or fetched `wave/*` branch, which is never a final destination."""
    name = ref.strip()
    for prefix in ("refs/", "heads/", "remotes/", "origin/"):
        name = name.removeprefix(prefix)
    return name.startswith("wave/")


def _stamp_clean_merge(machine: TaskStateMachine, task: Any, merge_proof: dict[str, Any] | None) -> None:
    """Record a proved merge: stamp the task and, for a final destination, add insights receipts.

    Call it before removal: deleting the branch destroys the proof, so a failure here must leave
    the branch in place for a rerun. The stamp and its receipts commit together.
    """
    if merge_proof is None or not merge_proof["has_own_commits"]:
        return
    connection = machine.connection
    timestamp = _utc_now().isoformat(timespec="seconds").replace("+00:00", "Z")
    destination_ref, destination_sha = merge_proof["destination_ref"], merge_proof["destination_sha"]
    branch_sha = merge_proof["branch_sha"]
    # HEAD is only as final as the branch it names.
    head_branch = resolve_head_branch(Path(task.repo_root)) if destination_ref == "HEAD" else None
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if _is_wave_ref(head_branch or destination_ref):
            machine.stamp_task_merged(task.project, task.task_id, merged_at=timestamp, resolution="wave_merged")
            return
        machine.stamp_task_merged(task.project, task.task_id, merged_at=timestamp, resolution="merged")
        batch_id = f"clean:{destination_sha[:12]}"
        # One batch is one destination commit. Insights drops a batch's earlier credit when its ref
        # name changes, so a later task reuses the recorded name (origin/main, main and HEAD can
        # all name this commit).
        recorded = connection.execute(
            "SELECT payload FROM measurement_events WHERE project = ? AND batch_id = ? "
            "AND kind = 'integration' ORDER BY sequence DESC LIMIT 1", (task.project, batch_id),
        ).fetchone()
        if recorded is not None:
            destination_ref = json.loads(recorded[0])["destination_ref"]
        suffix = f"{task.task_id}:{destination_sha[:12]}:{branch_sha[:12]}"
        receipt = {
            "batch_id": batch_id, "destination_ref": destination_ref,
            "destination_sha": destination_sha, "changes": {task.task_id: branch_sha},
        }
        for event in (
            {**receipt, "event_id": f"clean-int:{suffix}", "kind": "integration",
             "approval": "clean:git_ancestry", "action_id": f"clean-act:{task.task_id}:{destination_sha[:12]}"},
            {**receipt, "event_id": f"clean-ver:{suffix}", "kind": "verification",
             "check": f"clean:{merge_proof['match_kind']}", "independent": True, "passed": True},
        ):
            if connection.execute(
                "SELECT 1 FROM measurement_events WHERE project = ? AND event_id = ?",
                (task.project, event["event_id"]),
            ).fetchone() is None:
                record_measurement(connection, task.project, event)


def _clean_missing(arguments: argparse.Namespace) -> int:
    """Report (and optionally archive) tasks whose local branch is gone."""
    prune = bool(getattr(arguments, "prune_missing", False))
    dry_run = bool(getattr(arguments, "dry_run", False))
    rows: list[dict[str, Any]] = []
    mutating = prune and not dry_run
    # Inspection and dry-run must never create or migrate the database: read it with mode=ro.
    machine_context = _open_machine(arguments.db, arguments.state_out) if mutating else contextlib.nullcontext()
    with machine_context as machine:
        tasks = (
            machine.list_tasks(project=arguments.project, include_archived=False) if mutating
            else _tasks_readonly(arguments.db, project=arguments.project, include_archived=False)
        )
        for task in tasks:
            repo_root = Path(task.repo_root)
            worktree_path = Path(task.worktree) if task.worktree else default_worktree_path(repo_root, task.task_id)
            info = inspect_task_branch(repo_root, task.branch, worktree_path)
            if info["local_branch_exists"]:
                continue
            blockers = missing_branch_blockers(task.state, task.branch, info)
            row = {
                "project": task.project, "task_id": task.task_id, "state": task.state,
                "branch": task.branch, "remote_branch_exists": info["remote_branch_exists"],
                "worktree_exists": info["worktree_exists"], "worktree_dirty": info["worktree_dirty"],
                "eligible_to_prune": not blockers, "blockers": blockers, "pruned": False,
            }
            if mutating and not blockers:
                try:
                    row["worktree_removed"] = remove_clean_worktree(repo_root, worktree_path) if info["worktree_exists"] else False
                except WorktreeError as error:
                    row["eligible_to_prune"] = False
                    row["blockers"] = ["worktree_remove_failed"]
                    row["error"] = str(error)
                    rows.append(row)
                    continue
                machine.transition_task(
                    task.project, task.task_id, "archived", source="clean:missing",
                    reason="branch missing locally and on remote; archived",
                )
                row["pruned"] = True
            rows.append(row)
    pruned = sum(1 for row in rows if row["pruned"])
    eligible = sum(1 for row in rows if row["eligible_to_prune"])
    payload = {"mode": "prune-missing" if prune else "check-missing", "dry_run": dry_run,
               "missing": rows, "eligible": eligible, "pruned": pruned}
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    prefix = "[dry-run] " if dry_run else ""
    print(f"{prefix}Missing-branch rows: {len(rows)} · eligible: {eligible}" + (f" · pruned: {pruned}" if prune else ""))
    for row in rows:
        status = "pruned" if row["pruned"] else ("eligible" if row["eligible_to_prune"] else "kept: " + ",".join(row["blockers"]))
        print(f"  [{status}] {row['project']}/{row['task_id']} state={row['state']} branch={row['branch']} "
              f"remote={row['remote_branch_exists']} worktree={row['worktree_exists']} dirty={row['worktree_dirty']}")
    return 0


def _clean(arguments: argparse.Namespace) -> int:
    check_missing = bool(getattr(arguments, "check_missing", False))
    prune_missing = bool(getattr(arguments, "prune_missing", False))
    delete_remote = bool(getattr(arguments, "delete_remote", False))
    if check_missing or prune_missing:
        if arguments.task_id or getattr(arguments, "merged", False):
            raise ValueError("--check-missing/--prune-missing cannot be combined with a task_id or --merged.")
        if check_missing and prune_missing:
            raise ValueError("Pass only one of --check-missing and --prune-missing.")
        if delete_remote:
            raise ValueError("--delete-remote cannot be combined with --check-missing/--prune-missing.")
        return _clean_missing(arguments)
    if getattr(arguments, "merged", False):
        if arguments.task_id:
            raise ValueError("Do not pass task_id together with --merged.")
        return _clean_merged(arguments)
    if not arguments.task_id:
        raise ValueError("Provide a task_id or pass --merged to clean merged tasks.")
    into_ref = getattr(arguments, "into", None)
    protected_branches, protected_patterns = _remote_protection(arguments) if delete_remote else ((), ())
    with _open_machine(arguments.db, arguments.state_out) as machine:
        task = machine.find_task(arguments.task_id, project=arguments.project)
        worktree_path = Path(task.worktree) if task.worktree else default_worktree_path(Path(task.repo_root), task.task_id)
        merge_target = into_ref or task.base_ref
        if getattr(arguments, "dry_run", False):
            checked = check_worktree_removable(
                Path(task.repo_root),
                worktree_path,
                branch=task.branch,
                base_ref=merge_target,
                force=arguments.force,
                strict_base_ref=bool(into_ref),
                task_base_sha=task.base_sha,
            )
            exists = bool(checked["path_exists"])
            preview = {
                "dry_run": True,
                "project": task.project,
                "task_id": task.task_id,
                "worktree": str(worktree_path),
                "worktree_exists": exists,
                "branch": task.branch,
                "merge_target": merge_target,
                "dirty": bool(checked["dirty"]),
                "merged": bool(checked["merged"]),
                "merged_via_tree_match": bool(checked.get("merged_via_tree_match")),
                "keep_branch": bool(arguments.keep_branch),
                "force": bool(arguments.force),
            }
            if delete_remote:
                preview["remote"] = _remote_delete_report(
                    Path(task.repo_root), task.branch, merge_target, protected_branches,
                    protected_patterns, dry_run=True, strict=True)
            if arguments.json:
                print(json.dumps(preview, ensure_ascii=False))
            else:
                print(
                    f"[dry-run] clean {task.project}/{task.task_id} · "
                    f"worktree={worktree_path} (exists={exists}) · branch={task.branch} "
                    f"into={merge_target} (delete_branch={not arguments.keep_branch})"
                )
                if delete_remote:
                    print(f"  {_remote_summary(preview['remote'])}")
            return 0
        checked = check_worktree_removable(
            Path(task.repo_root), worktree_path, branch=task.branch,
            base_ref=merge_target, force=arguments.force, strict_base_ref=bool(into_ref),
            task_base_sha=task.base_sha,
        )
        # Delete the remote branch first: a refusal or an unreachable origin (strict) then leaves
        # the worktree, local branch and task state untouched, and a rerun stays safe.
        remote_report = (
            _remote_delete_report(
                Path(task.repo_root), task.branch, merge_target, protected_branches,
                protected_patterns, dry_run=False, strict=True)
            if delete_remote else None
        )
        _clean_telemetry(machine.connection, task, worktree_path)
        _stamp_clean_merge(machine, task, checked["merge_proof"])
        removal = remove_worktree(
            Path(task.repo_root),
            worktree_path,
            branch=task.branch,
            base_ref=merge_target,
            force=arguments.force,
            delete_branch=not arguments.keep_branch,
            strict_base_ref=bool(into_ref),
            task_id=task.task_id,
        )
        prune_worktree_trust(worktree_path)
        stopped_containers = stop_task_containers(task.project, task.task_id)
        # Decide pane ownership BEFORE archiving: transition_task clears other tasks' claims on this
        # pane, which would hide a still-active worker from a later check. Fail closed on any error.
        pane_shared: bool | None = False
        pane_session: str | None = None
        if task.herdr_pane_id and not getattr(arguments, "keep_pane", False):
            try:
                # The pane's Herdr session is read before archiving, from one joined read (CP03):
                # the release must target exactly that session, never another session's pane.
                own_session = pane_session = _task_runtime_session(machine, task)
                # A task bound in another known Herdr session only shares the pane ID (CP03).
                pane_shared = any(
                    other.herdr_pane_id == task.herdr_pane_id
                    and not (own_session and (other_session := _task_runtime_session(machine, other))
                             and other_session != own_session)
                    for other in machine.list_tasks(include_archived=False)
                    if other.task_id != task.task_id or other.project != task.project
                )
            except Exception:
                pane_shared = None  # fail closed: an unreadable binding releases no pane
        archived = machine.transition_task(
            task.project,
            task.task_id,
            "archived",
            source="clean",
            reason="worktree removed and archived",
        )
        from .hooks import purge_pending_planner_pings

        purge_pending_planner_pings(task.project, task.task_id)
        pane_report: dict[str, Any] | None = None
        if task.herdr_pane_id:
            if getattr(arguments, "keep_pane", False):
                pane_report = {"released": False, "reason": "keep_pane"}
            elif pane_shared is not False:
                pane_report = {"released": False, "reason": "pane_in_use" if pane_shared else "pane_check_failed"}
            else:
                try:
                    clean_cfg = load_config(getattr(arguments, "config_path", None))
                    pane_report = release_executor_pool_pane(
                        task.herdr_pane_id,
                        **_session_kwargs(pane_session),
                        tab_substr=(clean_cfg.default_pool_tab or None),
                        session_filter=(clean_cfg.default_pool_session or None),
                    )
                except Exception as pane_err:
                    pane_report = {"released": False, "reason": f"{type(pane_err).__name__}: {pane_err}"}
        if _auto_mw_enabled():
            _apply_auto_mw_on_clean(machine, archived)
        lease_report = _release_task_port_lease(
            machine, load_config(getattr(arguments, "config_path", None)), archived)
    payload = {"task": archived.to_dict(), "removal": removal, "stopped_containers": stopped_containers,
               "port_lease": lease_report}
    if remote_report is not None:
        payload["remote"] = remote_report
    if pane_report is not None:
        payload["pane_released"] = bool(pane_report.get("released"))
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        pane_note = f" pane_released={bool(pane_report.get('released'))}" if pane_report is not None else ""
        print(
            f"Cleaned {archived.project}/{archived.task_id} · "
            f"worktree_removed={removal['removed_worktree']} branch_deleted={removal['deleted_branch']}{pane_note}"
        )
        if remote_report is not None:
            print(f"  {_remote_summary(remote_report)}")
    return 0


def _tasks_readonly(db_path: Path, *, project: str | None, include_archived: bool) -> list[Any]:
    """Read one database without creating or migrating it; missing or unreadable means no tasks."""
    from .state_machine import _managed_task

    if not Path(db_path).is_file():
        return []
    try:
        connection = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        return []
    try:
        connection.row_factory = sqlite3.Row
        clauses, parameters = [], []
        if project is not None:
            clauses.append("project = ?")
            parameters.append(project)
        if not include_archived:
            clauses.append("state != 'archived'")
        query = "SELECT * FROM tasks" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        query += " ORDER BY updated_at DESC, project, task_id"
        return [_managed_task(row) for row in connection.execute(query, parameters)]
    except sqlite3.Error:
        return []
    finally:
        connection.close()


def _list_all_profiles(arguments: argparse.Namespace, profiles: dict[str, Any]) -> int:
    rows: list[tuple[str, Any]] = []
    for name in sorted(profiles):
        for task in _tasks_readonly(
            profiles[name].db_path, project=arguments.project, include_archived=arguments.include_archived,
        ):
            rows.append((name, task))
    if arguments.json:
        print(json.dumps([{**task.to_dict(), "profile": name} for name, task in rows], ensure_ascii=False))
        return 0
    print(f"profiles={','.join(sorted(profiles))}")
    if not rows:
        print("No managed tasks" + (f" for {arguments.project}." if arguments.project else "."))
        return 0
    table = [("PROFILE", "STATE", "PROJECT", "TASK", "EXECUTOR", "PANE", "BRANCH")]
    table.extend(
        (f"[{name}]", task.state, task.project, task.task_id, task.executor, task.herdr_pane_id or "-", task.branch)
        for name, task in rows
    )
    widths = [max(len(row[index]) for row in table) for index in range(6)]
    for row in table:
        print("  ".join(value.ljust(widths[index]) if index < 6 else value for index, value in enumerate(row)))
    return 0


def _list(arguments: argparse.Namespace) -> int:
    # Finding D first: inspected at entry, before the --all-profiles branch. The JSON shape is a
    # bare list of tasks, so a bad override file is reported on stderr only.
    list_inspection = _inspect_override_for(Path.cwd(), getattr(arguments, "config_path", None))
    warn_override_problem(list_inspection)
    if getattr(arguments, "all_profiles", False):
        _, all_profiles = load_workspace_profiles()
        if all_profiles:
            return _list_all_profiles(arguments, all_profiles)
    _reconcile_dead_managed_panes(arguments.db, arguments.state_out)
    with _open_machine(arguments.db, arguments.state_out) as machine:
        tasks = machine.list_tasks(
            project=arguments.project,
            include_archived=arguments.include_archived,
        )
    if arguments.json:
        print(json.dumps([task.to_dict() for task in tasks], ensure_ascii=False))
        return 0
    list_override = list_inspection.override
    if list_override is not None:
        print(f"override active: {list_override.banner()}")
    list_profile = get_active_workspace_profile()
    if list_profile is not None:
        print(f"profile={list_profile.name}")
    if not tasks:
        print("No managed tasks" + (f" for {arguments.project}." if arguments.project else "."))
        return 0
    rows = [("STATE", "PROJECT", "TASK", "EXECUTOR", "PANE", "BRANCH")]
    rows.extend(
        (
            task.state,
            task.project,
            task.task_id,
            task.executor,
            task.herdr_pane_id or "-",
            task.branch,
        )
        for task in tasks
    )
    widths = [max(len(row[index]) for row in rows) for index in range(5)]
    for row in rows:
        print("  ".join(
            value.ljust(widths[index]) if index < 5 else value
            for index, value in enumerate(row)
        ))
    return 0



def _format_tok(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.2f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def _passive_telemetry(connection: sqlite3.Connection, command: str, operation: Any, *, task: Any = None) -> None:
    """Keep optional telemetry failures outside lifecycle state changes."""
    try:
        operation()
        connection.commit()
    except Exception as error:
        connection.rollback()
        record_diagnostic(
            "telemetry_v2_error", f"{type(error).__name__}: {error}", command=command,
            project=task.project if task else None, task_id=task.task_id if task else None,
        )


def _auto_sync_tokens(connection: sqlite3.Connection) -> None:
    if setting_disabled("DISABLE_AUTO_SYNC"):
        return
    roots = [default_claude_projects_dir(), *default_codex_sessions_dirs(), *default_gemini_dirs()]
    if any(root.is_dir() for root in roots):
        sync_token_logs(connection)


def _clean_telemetry(connection: sqlite3.Connection, task: Any, worktree_path: Path) -> None:
    def attribute() -> None:
        repo = worktree_path if worktree_path.is_dir() else Path(task.repo_root)
        merged_sha = resolve_ref_sha(repo, "HEAD" if worktree_path.is_dir() else task.branch)
        attribute_task_merge(connection, repo, task.project, task.task_id,
                             merged_sha=merged_sha, accepted_on_named_checks=False)

    _passive_telemetry(connection, "clean", attribute, task=task)
    _passive_telemetry(connection, "clean", lambda: _auto_sync_tokens(connection), task=task)
    _passive_telemetry(connection, "clean", lambda: auto_maintain_lessons(connection), task=task)


def _insights(arguments: argparse.Namespace) -> int:
    raw = arguments.since
    if re.fullmatch(r"[0-9]+d", raw):
        since_days = int(raw[:-1])
        if since_days < 1:
            raise ValueError("--since must be a positive Nd or YYYY-MM-DD")
    else:
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
                raise ValueError(raw)
            since_days = max(1, (datetime.now(timezone.utc).date() - date.fromisoformat(raw)).days)
        except ValueError:
            raise ValueError("--since must be a positive Nd or YYYY-MM-DD") from None
    with _open_machine(arguments.db, arguments.state_out) as machine:
        with machine.connection:
            for event in arguments.record:
                record_measurement(machine.connection, arguments.project, event)
        if not arguments.no_sync:
            _passive_telemetry(machine.connection, "insights", lambda: _auto_sync_tokens(machine.connection))
        if arguments.scan_regressions:
            scan_post_merge_regressions(
                machine.connection, Path(arguments.scan_regressions),
                project=arguments.project or Path(arguments.scan_regressions).resolve().name,
                lookback_days=since_days,
            )
            machine.connection.commit()
        maintenance = auto_maintain_lessons(machine.connection) if arguments.prune else None
        machine.connection.commit()
        report = build_insights_report(machine.connection, since_days=since_days, project=arguments.project)
    payload = {"report": report, **_profile_json()}
    if maintenance is not None:
        payload["maintenance"] = maintenance
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        active = get_active_workspace_profile()
        if active is not None:
            print(f"profile={active.name}")
        print(render_insights_text(report, include_prune=arguments.prune))
    return 0


def _tokens(arguments: argparse.Namespace) -> int:
    with _open_machine(arguments.db, arguments.state_out) as machine:
        sync_info = (
            {"files_scanned": 0, "turns_upserted": 0, "parse_errors": 0}
            if arguments.no_sync
            else sync_token_logs(machine.connection)
        )
        report = get_token_report(
            machine.connection,
            since=arguments.since,
            project=arguments.project,
        )
        shunt_stats = get_shunt_stats(machine.connection, since=arguments.since)
        machine.publish_state()
    payload = {"sync": sync_info, "report": report, "shunt": shunt_stats, **_profile_json()}
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    totals = report["totals"]
    cache_pct = round(float(totals.get("cache_hit_ratio", 0.0)) * 100.0, 1)
    print(
        f"Tokens: {_format_tok(totals['total_tokens'])} total "
        f"(in={_format_tok(totals['input_tokens'])} "
        f"cache_create={_format_tok(totals['cache_create_tokens'])} "
        f"cache_read={_format_tok(totals['cache_read_tokens'])} "
        f"out={_format_tok(totals['output_tokens'])}) · cache hit {cache_pct}%"
    )
    print(describe_telemetry(
        report["freshness"], report["excluded_foreign_rows"], report["task_attribution"]))
    if sync_info["parse_errors"]:
        print(f"Warning: {sync_info['parse_errors']} log entries could not be parsed in this sync")
    if totals.get("shunt_tokens_saved", 0) > 0:
        print(f"Shunt saved: {_format_tok(totals['shunt_tokens_saved'])} est. context tokens")
    if report.get("by_harness"):
        parts = [
            f"{row.get('harness') or 'unknown'} {_format_tok(int(row['total_tokens']))}"
            for row in report["by_harness"]
        ]
        print("By harness: " + " · ".join(parts))
    if report.get("by_role"):
        parts = [
            f"{row.get('role') or 'unknown'} {_format_tok(int(row['total_tokens']))}"
            for row in report["by_role"]
        ]
        print("By role:    " + " · ".join(parts))
    if report.get("by_project"):
        top_proj = [row for row in report["by_project"] if row.get("project")][:5]
        if top_proj:
            parts = [f"{row['project']} {_format_tok(int(row['total_tokens']))}" for row in top_proj]
            print("Top repos:  " + " · ".join(parts))
    return 0


def _bulk_read(arguments: argparse.Namespace) -> int:
    cfg = load_config()
    worker_harness = getattr(arguments, "harness", None) or cfg.shunt_worker_harness
    if arguments.model:
        worker_model = arguments.model
    elif worker_harness != "claude":
        worker_model = resolve_profile_model(worker_harness, "cheap", custom=cfg.harnesses)
    else:
        worker_model = cfg.shunt_worker_model
    result = run_bulk_read(
        arguments.question,
        arguments.paths,
        worker_model=worker_model,
        worker_harness=worker_harness,
        timeout_sec=arguments.timeout,
    )
    with _open_machine(arguments.db, arguments.state_out) as machine:
        record_shunt_event(
            machine.connection,
            action="bulk_read",
            tool_name="bulk-read",
            file_path=",".join(result["files"]),
            line_count=result["line_count"],
            worker_model=result["worker_model"],
            raw_est_tokens=result["raw_est_tokens"],
            summary_tokens=result["summary_tokens"],
            tokens_saved=result["tokens_saved"],
            duration_ms=result["duration_ms"],
            project=arguments.project or resolve_setting("PROJECT"),
            task_id=arguments.task_id or resolve_setting("TASK_ID"),
        )
        machine.connection.commit()
        machine.publish_state()
    if arguments.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result["answer"])
        print(
            f"[ocx bulk-read: harness={result.get('worker_harness', worker_harness)} model={result['worker_model']} "
            f"lines={result['line_count']} saved~{result['tokens_saved']} tok "
            f"in {result['duration_ms']}ms]",
            file=sys.stderr,
        )
    return 0


def _exec(arguments: argparse.Namespace) -> int:
    cmd = list(arguments.cmd or ())
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise ValueError("Provide a command to run after '--' (e.g. pitloop exec -- pytest -q).")
    result = run_quiet_command(
        cmd,
        cwd=arguments.cwd,
        log_path=arguments.log_out,
        max_lines=arguments.max_lines,
        timeout_sec=arguments.timeout,
    )
    if arguments.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        status = "PASS" if result["passed"] else "FAIL"
        print(
            f"[ocx exec: {status} exit={result['exit_code']} lines={result['total_lines']} "
            f"saved~{result['tokens_saved']}tok in {result['duration_ms']}ms · log={result['log_path']}]"
        )
        for line in result["summary_lines"]:
            print(line)
    return int(result["exit_code"])


def _lock(arguments: argparse.Namespace) -> int:
    from .verify_slot import run_with_verify_slot

    cmd = list(arguments.cmd or ())
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("error: provide a command to run after '--' (e.g. pitloop lock --slot db -- pytest -q).", file=sys.stderr)
        return 2
    slot = (arguments.slot or "").strip()
    if not slot:
        print("error: --slot must be a non-empty name.", file=sys.stderr)
        return 2
    load_threshold = getattr(arguments, "load_threshold", None)
    load_workers = getattr(arguments, "load_workers", None)
    if load_workers is not None and load_threshold is None:
        print("error: --load-workers requires --load-threshold.", file=sys.stderr)
        return 2
    code = run_with_verify_slot(
        slot, cmd, timeout_sec=arguments.timeout,
        load_threshold=load_threshold, scaled_workers=load_workers,
    )
    if arguments.json:
        print(json.dumps({"slot": slot, "exit_code": code, "timed_out": code == 124 and arguments.timeout is not None},
                         ensure_ascii=False), file=sys.stderr)
    return int(code)


def _shunt_guard(arguments: argparse.Namespace) -> int:
    cfg = load_config(arguments.config_path)
    min_lines = arguments.min_lines if arguments.min_lines is not None else int(
        resolve_setting("SHUNT_MIN_LINES") or cfg.shunt_min_lines
    )
    raw = sys.stdin.read()
    try:
        hook_payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        hook_payload = {}
    cwd_val = hook_payload.get("cwd") if isinstance(hook_payload, dict) else None
    decision = evaluate_pre_tool_use(
        hook_payload if isinstance(hook_payload, dict) else {},
        min_lines=min_lines,
        enabled=cfg.shunt_enabled,
        cwd=Path(cwd_val) if isinstance(cwd_val, str) and cwd_val else None,
    )
    with _open_machine(arguments.db, arguments.state_out) as machine:
        record_shunt_event(
            machine.connection,
            action=decision.action,
            tool_name=decision.tool_name,
            file_path=decision.file_path,
            line_count=decision.line_count,
            project=resolve_setting("PROJECT"),
            task_id=resolve_setting("TASK_ID"),
        )
        machine.connection.commit()
    if arguments.json:
        print(json.dumps(decision.to_dict(), ensure_ascii=False))
    if not decision.allowed:
        msg = f"{decision.reason}"
        if decision.redirect_command:
            msg += f"\nUse instead: {decision.redirect_command}"
        print(msg, file=sys.stderr)
        return 2
    return 0


def _apply_route_override(
    rec: Any, exec_decision: Any, rev_decision: Any, *, tier: int, cfg: Any,
) -> Any:
    """Apply the executor/reviewer override decisions to a route recommendation.

    An overridden executor gets its own model and a freshly paired opposite-provider critic, so
    route never reports a critic that shares a vendor with the executor it recommends. An
    overridden reviewer is reported as the critic as it is.
    """
    exec_applied = bool(exec_decision.override_applied and exec_decision.harness)
    rev_applied = bool(rev_decision.override_applied and rev_decision.harness)
    if not (exec_applied or rev_applied):
        return rec
    metrics = dict(rec.metrics)
    recommended = rec.recommended
    reason = rec.reason
    profile = str(metrics.get("profile") or "standard")
    if exec_applied:
        recommended = exec_decision.harness
        if exec_decision.model:
            author_model = resolve_model_for_harness(recommended, exec_decision.model, custom=cfg.harnesses)
        else:
            author_model = resolve_profile_model(recommended, profile, custom=cfg.harnesses)
        metrics["model"] = author_model
        if recommended != rec.recommended:
            metrics["effort"] = resolve_profile_effort(recommended, profile, custom=cfg.harnesses)
        reason = f"{reason} Active override forces executor {recommended}."
    else:
        author_model = metrics.get("model")
    critic_profile = "frontier" if tier == 3 else "standard"
    if rev_applied:
        critic_harness = rev_decision.harness
        critic_model = (
            resolve_model_for_harness(critic_harness, rev_decision.model, custom=cfg.harnesses)
            if rev_decision.model
            else resolve_profile_model(critic_harness, critic_profile, custom=cfg.harnesses)
        )
        critic_effort = metrics.get("critic_effort") or "high"
        reason = f"{reason} Active override forces reviewer {critic_harness}."
    else:
        try:
            critic_harness, critic_model, critic_effort = pair_opposite_critic(
                recommended, tier=tier, custom_harnesses=cfg.harnesses, author_model=author_model,
            )
        except ValueError:
            critic_harness, critic_model, critic_effort = None, None, None
    metrics.update({
        "critic_harness": critic_harness, "critic_model": critic_model, "critic_effort": critic_effort,
        "override_applied": True,
    })
    return replace(rec, recommended=recommended, reason=reason, metrics=metrics)


def _route(arguments: argparse.Namespace) -> int:
    cfg = load_config(arguments.config_path)
    # Finding D first: inspected at entry, before the packet check or any routing.
    route_repo = getattr(arguments, "repo", None)
    route_inspection = _inspect_override_for(route_repo if route_repo is not None else Path.cwd(), cfg=cfg)
    _warn_bad_override(route_inspection, arguments)
    defaults = resolve_project_defaults(cfg, arguments.project)
    tier = arguments.tier if arguments.tier is not None else int(defaults["tier"])
    cand_lanes = (
        [x.strip() for x in arguments.lanes.split(",") if x.strip()]
        if getattr(arguments, "lanes", None)
        else None
    )
    packet_text = None
    packet_path = getattr(arguments, "packet", None)
    if packet_path is not None:
        if not packet_path.is_file():
            raise ValueError(f"Packet file not found: {packet_path}")
        packet_text = packet_path.read_text(encoding="utf-8", errors="replace")
    with _open_machine(arguments.db, arguments.state_out) as machine:
        rec = suggest_route(
            machine.connection,
            project=arguments.project,
            tier=tier,
            config=cfg,
            include_legacy=arguments.include_legacy,
            min_parity_runs=arguments.min_parity_runs,
            candidate_lanes=cand_lanes,
            domain=getattr(arguments, "domain", None),
            profile=getattr(arguments, "profile", None),
            packet_text=packet_text,
            repo_root=getattr(arguments, "repo", None),
        )
    route_exec_decision = _role_decision("executor", route_inspection, cfg, arguments)
    route_rev_decision = _role_decision("reviewer", route_inspection, cfg, arguments)
    _emit_override_report(route_exec_decision, as_json=bool(arguments.json), problem_reported=True)
    rec = _apply_route_override(rec, route_exec_decision, route_rev_decision, tier=tier, cfg=cfg)
    route_override_fields = _override_fields(route_exec_decision)
    matched_skills = []
    if getattr(arguments, "with_skills", False) and packet_text:
        matched_skills = match_skills(
            packet_text,
            cwd=getattr(arguments, "repo", None),
            global_skills_dir=getattr(arguments, "global_skills", None),
        )
    if arguments.json:
        out_payload = {**rec.to_dict(), **route_override_fields}
        if getattr(arguments, "with_skills", False):
            out_payload["matched_skills"] = [m.to_dict() for m in matched_skills]
            out_payload["skill_pointers"] = format_skill_pointers(matched_skills)
        print(json.dumps(out_payload, ensure_ascii=False))
    else:
        scope = arguments.project or "all projects"
        print(
            f"Recommended executor for {scope} (tier {tier}): {rec.recommended} "
            f"[model={rec.metrics.get('model')} profile={rec.metrics.get('profile')} "
            f"effort={rec.metrics.get('effort')} confidence={rec.confidence}]"
        )
        if rec.metrics.get("complexity_score") is not None:
            c_reasons = ", ".join(rec.metrics.get("complexity_reasons") or [])
            print(
                f"Complexity: {rec.metrics['complexity_score']}/10 "
                f"(domain={rec.metrics.get('domain')}) · {c_reasons}"
            )
        if rec.metrics.get("critic_harness"):
            print(
                f"Opposite critic: {rec.metrics['critic_harness']} "
                f"(model={rec.metrics.get('critic_model')} effort={rec.metrics.get('critic_effort')})"
            )
        if matched_skills:
            print("Skills:")
            for line in format_skill_pointers(matched_skills).splitlines():
                print(f"  {line}")
        lanes = rec.metrics.get("lanes") or ["claude", "codex"]
        score_parts = [
            f"{l}={rec.metrics[l]['score']:.3f} (n={rec.metrics[l]['n_runs']})"
            for l in lanes if isinstance(rec.metrics.get(l), dict)
        ]
        print("Scores: " + " · ".join(score_parts))
        print(f"Reason: {rec.reason}")
    return 0


def _delegate_route(arguments: argparse.Namespace) -> int:
    cfg = load_config(arguments.config_path)
    plan = resolve_delegation(
        arguments.task_class,
        harness=arguments.harness,
        files=arguments.files,
        max_loc=arguments.max_loc,
        allowed_families=cfg.allowed_subagent_families,
        custom_harnesses=cfg.harnesses,
    )
    payload = plan.to_dict()
    if getattr(arguments, "record", False):
        with _open_machine(arguments.db, arguments.state_out) as machine:
            did = machine.record_delegation_event(
                parent_harness=arguments.parent_harness,
                task_class=plan.task_class,
                worker_harness=plan.harness,
                worker_model=plan.model,
                profile=plan.profile,
                effort=plan.effort,
                project=arguments.project,
            )
            payload["delegation_id"] = did
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(
            f"Delegate [{plan.task_class}] -> harness={plan.harness} model={plan.model} "
            f"(profile={plan.profile} effort={plan.effort})"
        )
        print(f"Command: {plan.command_hint}")
        print(f"Reason:  {plan.reason}")
    return 0


def _delegate_run(arguments: argparse.Namespace) -> int:
    cfg = load_config(arguments.config_path)
    result = run_delegation(
        arguments.task_class,
        arguments.prompt,
        harness=arguments.harness,
        model=arguments.model,
        cwd=arguments.cwd,
        files=arguments.files,
        max_loc=arguments.max_loc,
        allowed_families=cfg.allowed_subagent_families,
        custom_harnesses=cfg.harnesses,
        output_dir=arguments.output_dir,
        max_inline_chars=arguments.max_inline_chars,
        timeout_sec=arguments.timeout,
        dry_run=bool(arguments.dry_run),
    )
    payload = result.to_dict()
    if getattr(arguments, "record", True) and not result.dry_run:
        try:
            with _open_machine(arguments.db, arguments.state_out) as machine:
                did = machine.record_delegation_event(
                    parent_harness=arguments.parent_harness,
                    task_class=result.plan.task_class,
                    worker_harness=result.plan.harness,
                    worker_model=result.plan.model,
                    profile=result.plan.profile,
                    effort=result.plan.effort,
                    project=arguments.project,
                    raw_est_tokens=result.full_chars // 4,
                    summary_tokens=result.summary_chars // 4,
                    outcome="completed" if result.exit_code == 0 else f"exit:{result.exit_code}",
                )
                payload["delegation_id"] = did
        except Exception as rec_err:
            record_diagnostic(
                "delegate_record_error",
                f"{type(rec_err).__name__}: {rec_err}",
                command="delegate-run",
                project=arguments.project,
            )
    banner = payload["banner"]
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    elif result.dry_run:
        print(banner)
        print(
            f"[dry-run] delegate [{result.plan.task_class}] -> harness={result.plan.harness} "
            f"model={result.plan.model} (profile={result.plan.profile} effort={result.plan.effort})"
        )
        print("Command: " + " ".join(result.command))
    else:
        print(banner)
        print(result.summary)
        if result.output_path:
            print(
                f"Delegated [{result.plan.task_class}] via {result.plan.harness}/{result.plan.model} "
                f"in {result.duration_ms}ms · est_tokens_saved={result.est_tokens_saved} · artifact={result.output_path}"
            )
    return 0


def _skill_match(arguments: argparse.Namespace) -> int:
    global_skills = arguments.global_skills
    if global_skills is None:
        from .config import load_workflow_policy

        configured = load_workflow_policy().skills.global_dir.strip()
        global_skills = Path(os.path.expandvars(configured)).expanduser() if configured else None
    matches = match_skills(
        arguments.task,
        cwd=arguments.cwd,
        global_skills_dir=global_skills,
        top_k=arguments.top_k,
        min_score=arguments.min_score,
    )
    pointers = format_skill_pointers(matches)
    if arguments.json:
        print(json.dumps({
            "task": arguments.task,
            "matches": [m.to_dict() for m in matches],
            "pointers": pointers,
        }, ensure_ascii=False))
    elif not matches:
        print("No matching skills found.")
    else:
        print(pointers)
    return 0


def _models(arguments: argparse.Namespace) -> int:
    from .harnesses import BUILTIN_HARNESS_SPECS, build_registry

    if getattr(arguments, "discover", False):
        from .profile_models import discover_installed_models
        discovered = discover_installed_models(write_cache=getattr(arguments, "write_cache", False))
        if arguments.json:
            print(json.dumps(discovered))
        else:
            for harness, settings in discovered.items():
                print(f"{harness}: {settings['model']} (available={settings['available']})")
        return 0
    target = arguments.models_path or default_models_path()
    assert target is not None
    if arguments.init:
        if target.exists() and not arguments.overwrite:
            status = "kept_existing"
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(render_default_models_toml(BUILTIN_HARNESS_SPECS), encoding="utf-8")
            status = "initialized"
        if arguments.json:
            print(json.dumps({"path": str(target), "status": status}, ensure_ascii=False))
        else:
            print(f"{status}: {target}")
        return 0
    if arguments.models_path is not None:
        overrides = load_model_overrides(arguments.models_path)
        from .profile_models import apply_model_overrides

        if getattr(arguments, "include_bundled_manifests", False):
            from .harnesses import use_model_overrides

            with use_model_overrides(overrides):
                specs = build_registry(include_bundled_manifests=True)
        else:
            specs = apply_model_overrides(BUILTIN_HARNESS_SPECS, overrides)
    else:
        specs = build_registry(include_bundled_manifests=bool(getattr(arguments, "include_bundled_manifests", False)))
    payload = {
        "models_path": str(target),
        "models_file_active": target.is_file(),
        "harnesses": {
            name: {
                "family": spec.family,
                "default_model": spec.default_model,
                "profile_models": dict(spec.profile_models),
                "profile_effort": dict(spec.profile_effort),
                "preferred_critics": list(spec.preferred_critics),
            }
            for name, spec in sorted(specs.items())
        },
    }
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        source_lbl = f"{target} (active)" if target.is_file() else f"{target} (not created; using built-in defaults)"
        print(f"Models table · {source_lbl}")
        for name, info in payload["harnesses"].items():
            pm = info["profile_models"]
            print(
                f"  {name:<8} [{info['family']:<9}] default={info['default_model']} · "
                f"cheap={pm.get('cheap')} · std={pm.get('standard')} · frontier={pm.get('frontier')}"
            )
    return 0


def _harnesses(arguments: argparse.Namespace) -> int:
    from .harness_manifests import default_manifest_dirs, discover_manifest_specs
    from .harnesses import BUILTIN_HARNESS_SPECS, _ambient_custom_harnesses, build_registry

    include_bundled = bool(arguments.include_bundled)
    manifest_dirs = default_manifest_dirs(extra_dirs=list(arguments.manifest_dir or []))
    registry = build_registry(
        manifest_dirs=manifest_dirs,
        include_bundled_manifests=include_bundled,
    )
    manifests = discover_manifest_specs(dirs=manifest_dirs, include_bundled=include_bundled, strict=False)
    custom_names = set(_ambient_custom_harnesses() or {})
    rows: list[dict[str, Any]] = []
    for name, spec in sorted(registry.items()):
        if name in BUILTIN_HARNESS_SPECS:
            source = "builtin"
        elif name in custom_names:
            source = "custom"
        elif name in manifests:
            source = "manifest"
        else:
            source = "custom"
        rows.append({
            "name": name,
            "family": spec.family,
            "executable": spec.executable,
            "default_model": spec.default_model,
            "aliases": sorted(spec.aliases),
            "source": source,
        })
    if arguments.json:
        print(json.dumps({"harnesses": rows}, ensure_ascii=False))
    else:
        print(f"{'NAME':<12} {'FAMILY':<11} {'EXECUTABLE':<12} {'SOURCE':<9} {'MODEL':<28} ALIASES")
        for row in rows:
            print(
                f"{row['name']:<12} {row['family']:<11} {row['executable']:<12} {row['source']:<9} "
                f"{row['default_model']:<28} {', '.join(row['aliases']) or '-'}"
            )
    return 0


def _audit_rules(arguments: argparse.Namespace) -> int:
    with _open_machine(arguments.db, arguments.state_out) as machine:
        items = audit_rules(machine.connection, min_samples=arguments.min_samples)
    if arguments.json:
        print(json.dumps([item.to_dict() for item in items], ensure_ascii=False))
        return 0
    rows = [("STATUS", "RULE", "HITS/SAMPLES", "RECOMMENDATION")]
    for item in items:
        rows.append((
            item.status,
            item.rule_id,
            f"{item.hits}/{item.samples} ({item.hit_rate * 100:.0f}%)",
            item.recommendation,
        ))
    widths = [max(len(row[idx]) for row in rows) for idx in range(3)]
    for row in rows:
        print("  ".join(
            val.ljust(widths[idx]) if idx < 3 else val
            for idx, val in enumerate(row)
        ))
    return 0


def _config(arguments: argparse.Namespace) -> int:
    target = arguments.config_path or default_config_path()
    if arguments.init:
        written = save_default_config(target, overwrite=arguments.overwrite)
        cfg = load_config(written)
        payload = {"path": str(written), "initialized": True, "config": cfg.to_dict()}
        if arguments.json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(f"Initialized OCX config at {written}")
        return 0
    cfg = load_config(target)
    payload = {"path": str(target), "exists": target.exists(), "config": cfg.to_dict()}
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def _task_runtime_session(machine: Any, task: Any) -> str | None:
    """The known Herdr session that owns the task's current pane (its active binding); None for
    a legacy (sessionless) or unbound task, which keeps the bare pane-ID path.

    Pane and binding come from one joined read (`task_runtime_address`). A storage error, a
    binding that disagrees with the task row, or a pane that moved since `task` was read
    raises (fail closed): it never degrades to a bare pane ID.
    """
    if not getattr(task, "herdr_pane_id", None):
        return None
    address = task_runtime_address(machine.connection, task.project, task.task_id)
    if address is None or address.pane_id != task.herdr_pane_id:
        raise RuntimeAddressError(
            f"{task.project}/{task.task_id}: pane {task.herdr_pane_id} is no longer the task's pane "
            f"(now {address.pane_id if address else 'missing'})"
        )
    return address.herdr_session


def _session_kwargs(session: str | None) -> dict[str, str]:
    """`session=` for a Herdr call only when the bound session is known; a legacy (sessionless)
    binding keeps the exact bare pane-ID call."""
    return {"session": session} if session else {}


def _resolve_task_runtime_address(
    arguments: argparse.Namespace,
) -> tuple[str | None, str | None, str | None]:
    """(pane_id, herdr_session, error) for task_id from managed SQLite tasks, then state.json.

    The session is resolved together with the pane (CP03): pane IDs repeat across Herdr
    sessions, so a task-directed command must target exactly the bound session. It is None only
    for a legacy (sessionless) binding, which keeps the bare pane-ID fallback.

    SQLite ownership decides: an active pane from the one joined read is returned directly; a
    managed task that LOST its pane (no pane, closed/superseded binding) gets no pane -- never
    the stale `state.json` one. Only a genuinely unbound (or unmanaged) task falls back to the
    snapshot, and only after one SQLite check that no other task owns that (session, pane).
    """
    managed: tuple[str, str] | None = None
    if arguments.db.exists():
        with _open_machine(arguments.db, arguments.state_out) as machine:
            try:
                task = machine.find_task(arguments.task_id, project=arguments.project)
                # Pane, session and version from ONE joined read: never a torn (old pane, None).
                address = task_runtime_address(machine.connection, task.project, task.task_id)
                if address is not None:
                    if address.pane_id:
                        return address.pane_id, address.herdr_session, None
                    if address.ownership_lost:
                        return None, None, (
                            f"Task '{arguments.task_id}' lost its Herdr pane (binding "
                            f"{address.binding_status}); refusing the stale snapshot pane."
                        )
                    managed = (address.project, address.task_id)
            except TaskNotFoundError:
                pass
            except ValueError as error:
                return None, None, str(error)
            except (RuntimeAddressError, sqlite3.Error) as error:
                # Fail closed: an unreadable or mismatched binding never becomes bare-ID targeting.
                return None, None, f"Task '{arguments.task_id}' runtime binding unreadable: {error}"
    state = read_state(arguments.state_out)
    if state is not None:
        matches = [
            item for item in _tasks(state)
            if item.get("task_id") == arguments.task_id
            and (arguments.project is None or item.get("project") == arguments.project)
            and (managed is None or item.get("project") == managed[0])
        ]
        if len(matches) > 1:
            return None, None, f"Task '{arguments.task_id}' matches multiple projects; pass --project."
        if len(matches) == 1 and matches[0].get("herdr_pane_id"):
            pane = str(matches[0]["herdr_pane_id"])
            session = str(matches[0].get("herdr_session") or "").strip() or None
            problem = _snapshot_target_refusal(
                arguments, str(matches[0].get("project") or ""), arguments.task_id, session, pane,
            )
            if problem:
                return None, None, f"Task '{arguments.task_id}' snapshot pane refused: {problem}"
            return pane, session, None
    return None, None, f"Task '{arguments.task_id}' has no live Herdr pane."


def _snapshot_target_refusal(
    arguments: argparse.Namespace, project: str, task_id: str, session: str | None, pane: str,
) -> str | None:
    """Why a `state.json` pane must not be targeted (SQLite ownership, one statement); None if it may.

    No database: nothing to contradict the snapshot. A storage error refuses (fail closed).
    """
    if not arguments.db.exists():
        return None
    try:
        with _open_machine(arguments.db, arguments.state_out) as machine:
            return snapshot_target_problem(machine.connection, project, task_id, session, pane)
    except sqlite3.Error as error:
        return f"runtime ownership unreadable: {error}"


def _verified_snapshot_target(
    arguments: argparse.Namespace, project: str, task_id: str, session: str | None, pane: str,
) -> tuple[str | None, str | None, str | None]:
    """(pane, session, error) for a snapshot-sourced target (`jump`), checked against SQLite (CP03).

    SQLite's active ownership wins over the snapshot; a task that lost its pane, or a pane that
    another task now owns, is refused. Without a database the snapshot target stands.
    """
    if not arguments.db.exists():
        return pane, session, None
    try:
        with _open_machine(arguments.db, arguments.state_out) as machine:
            address = task_runtime_address(machine.connection, project, task_id)
            if address is not None and address.pane_id:
                return address.pane_id, address.herdr_session, None
            if address is not None and address.ownership_lost:
                return None, None, (
                    f"Task '{task_id}' lost its Herdr pane (binding {address.binding_status}); "
                    "refusing the stale snapshot pane."
                )
            problem = snapshot_target_problem(machine.connection, project, task_id, session, pane)
    except (RuntimeAddressError, sqlite3.Error) as error:
        return None, None, f"Task '{task_id}' runtime binding unreadable: {error}"
    if problem:
        return None, None, f"Task '{task_id}' snapshot pane refused: {problem}"
    return pane, session, None


def _resolve_task_pane(arguments: argparse.Namespace) -> tuple[str | None, str | None]:
    """Find live Herdr pane_id for task_id across managed SQLite tasks and state.json."""
    pane_id, _session, error = _resolve_task_runtime_address(arguments)
    return pane_id, error


def _tell(arguments: argparse.Namespace) -> int:
    pane_id, session, err = _resolve_task_runtime_address(arguments)
    if not pane_id:
        print(err, file=sys.stderr)
        return 1
    ok, message = send_agent_prompt(
        pane_id,
        arguments.message,
        wait=arguments.wait,
        timeout_sec=arguments.timeout,
        **_session_kwargs(session),
    )
    task_state: str | None = None
    if ok:
        task_state = _tell_mark_running(arguments)
    if arguments.json:
        payload: dict[str, Any] = {"ok": ok, "pane_id": pane_id, "message": message}
        if task_state is not None:
            payload["task_state"] = task_state
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def _tell_mark_running(arguments: argparse.Namespace) -> str | None:
    """After a delivered message, show the task as live work so the Stop hook reports the turn."""
    if not arguments.db.exists():
        return None
    try:
        with _open_machine(arguments.db, arguments.state_out) as machine:
            task = machine.find_task(arguments.task_id, project=arguments.project)
            if task.state not in ("needs_you", "ready_to_merge", "failed"):
                return task.state
            moved = machine.transition_task(
                task.project, task.task_id, "running", source="tell",
                reason="Message delivered via pitloop tell",
            )
            return moved.state
    except (TaskNotFoundError, InvalidTransitionError, ValueError, sqlite3.Error):
        return None


def _logs(arguments: argparse.Namespace) -> int:
    pane_id, session, err = _resolve_task_runtime_address(arguments)
    if not pane_id:
        print(err, file=sys.stderr)
        return 1
    ok, output = read_agent_output(
        pane_id,
        lines=arguments.lines,
        source=arguments.source,
        **_session_kwargs(session),
    )
    if arguments.json:
        print(json.dumps({"ok": ok, "pane_id": pane_id, "output": output}, ensure_ascii=False))
    elif ok:
        print(output, end="" if output.endswith("\n") else "\n")
    else:
        print(output, file=sys.stderr)
    return 0 if ok else 1

def _diagnostics(arguments: argparse.Namespace) -> int:
    path = default_diagnostics_path()
    rows: list[dict[str, Any]] = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    rows.append(parsed)
            except ValueError:
                continue
    recent = rows[-max(1, int(arguments.limit)):]
    if arguments.json:
        print(json.dumps({"count": len(rows), "events": recent, "path": str(path)}, ensure_ascii=False))
        return 0
    if not recent:
        print(f"No diagnostic friction/error events recorded ({path}).")
        return 0
    print(f"Diagnostics ({len(recent)} of {len(rows)} total · {path}):")
    for item in recent:
        target = f"{item.get('project') or '-'}/{item.get('task_id') or '-'}"
        print(f"  {item.get('ts', '-')}  [{item.get('kind', '-')}] cmd={item.get('command') or '-'} {target} · {item.get('detail', '')}")
    return 0


def _hold(arguments: argparse.Namespace) -> int:
    with _open_machine(arguments.db, arguments.state_out) as machine:
        task = machine.find_task(arguments.task_id, project=arguments.project)
        held = machine.transition_task(
            task.project,
            task.task_id,
            "held",
            source="hold:cli",
            reason=arguments.reason.strip(),
        )
    if arguments.json:
        print(json.dumps(held.to_dict(), ensure_ascii=False))
    else:
        print(f"Held {held.project}/{held.task_id} · HELD: {held.reason}")
    return 0


def _unhold(arguments: argparse.Namespace) -> int:
    with _open_machine(arguments.db, arguments.state_out) as machine:
        task = machine.find_task(arguments.task_id, project=arguments.project)
        released = machine.transition_task(
            task.project,
            task.task_id,
            arguments.to_state,
            source="unhold:cli",
            reason=arguments.reason.strip(),
            # CP04: releasing straight to running is a launch; a stopped goal refuses it
            # atomically under the transition's own write lock.
            before_commit=_goal_stop_fence(machine) if arguments.to_state == "running" else None,
        )
    if arguments.json:
        print(json.dumps(released.to_dict(), ensure_ascii=False))
    else:
        print(f"Released {released.project}/{released.task_id} -> {released.state} · {released.reason}")
    return 0


def _pool(arguments: argparse.Namespace) -> int:
    reserved: set[str] = set()
    by_pane: dict[str, Any] = {}
    active_states = ("running", "verifying", "reviewing")
    if arguments.db.exists():
        with _open_machine(arguments.db, arguments.state_out) as machine:
            # list_tasks returns newest updated_at first; prefer active states,
            # then keep the newest non-closed row per pane instead of overwriting with older rows.
            tasks = machine.list_tasks(include_archived=False)
            for t in tasks:
                if not t.herdr_pane_id:
                    continue
                if t.state in active_states:
                    reserved.add(t.herdr_pane_id)
                    by_pane.setdefault(t.herdr_pane_id, t)
            for t in tasks:
                if t.herdr_pane_id and t.herdr_state != "closed" and t.herdr_pane_id not in by_pane:
                    by_pane[t.herdr_pane_id] = t
    pool_cfg = load_config(getattr(arguments, "config_path", None))
    tab_substr = resolve_pool_tab(arguments.tab or pool_cfg.default_pool_tab)
    pool_session = resolve_pool_session(getattr(arguments, "pool_session", None) or pool_cfg.default_pool_session)
    slots = inspect_executor_pool(tab_substr=tab_substr, session_filter=pool_session, reserved_panes=reserved)
    for s in slots:
        if s.get("free"):
            continue
        matched = by_pane.get(s["pane_id"])
        if matched is not None:
            s["ocx_task_id"] = matched.task_id
            s["ocx_state"] = matched.state
            s["ocx_reason"] = matched.reason
    free_count = sum(1 for s in slots if s.get("free"))
    if arguments.json:
        print(json.dumps({"total": len(slots), "free": free_count, "slots": slots}, ensure_ascii=False))
        return 0
    if not slots:
        print(f"No executor pool panes found matching tab {tab_substr!r}.")
        return 1
    print(f"Executor Pool · {free_count}/{len(slots)} free slots:")
    for s in slots:
        state_lbl = "FREE" if s["free"] else f"BUSY ({s.get('agent') or 'shell'}:{s.get('agent_status')})"
        if not s["free"] and s.get("ocx_task_id"):
            detail = f" · {s['ocx_task_id']} [{s['ocx_state']}: {s.get('ocx_reason') or 'active'}]"
        elif not s["free"] and s.get("title"):
            detail = f" · {s['title']}"
        else:
            detail = ""
        print(f"  {s['tab_label']:<20} {s['pane_id']:<8} {state_lbl}{detail}")
    return 0



def _container_reap(arguments: argparse.Namespace) -> int:
    active_set: set[tuple[str, str]] | None = None
    if arguments.db.exists():
        with _open_machine(arguments.db, arguments.state_out) as machine:
            active_set = {(t.project, t.task_id) for t in machine.list_tasks(include_archived=False)}
    result = reap_stale_containers(active_tasks=active_set, dry_run=arguments.dry_run)
    if arguments.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        prefix = "[dry-run] " if arguments.dry_run else ""
        print(
            f"{prefix}Inspected {result['inspected']} OCX container(s) · "
            f"reaped={len(result['reaped'])} kept={len(result['kept'])}"
        )
        for cid in result["reaped"]:
            print(f"  reaped {cid[:12]} ({result['reasons'].get(cid, 'stale')})")
    return 0


def _budget_check(arguments: argparse.Namespace) -> int:
    cfg = load_config(arguments.config_path)
    with _open_machine(arguments.db, arguments.state_out) as machine:
        try:
            task = machine.find_task(arguments.task_id, project=arguments.project)
            project = task.project
        except TaskNotFoundError:
            if not arguments.project:
                raise
            project = arguments.project
        if cfg.budgets.enabled:
            sync_budget_tokens(machine.connection)
        status = evaluate_task_budget(
            machine.connection, project, arguments.task_id, spec=cfg.budgets
        )
    if arguments.json:
        print(json.dumps(status.to_dict(), ensure_ascii=False))
    else:
        mode_tag = "ENFORCED" if status.enabled else "ADVISORY (off)"
        verdict = "OK" if status.within_budget else "EXCEEDED"
        if status.total_tokens == 0 and status.telemetry_status != "matched_fresh":
            usage = f"no verified usage (telemetry {status.telemetry_status})"
        else:
            usage = (f"{status.total_tokens}/{status.max_total_tokens} tok · "
                     f"${status.estimated_cost_usd:.4f}/${status.max_cost_usd:.2f} est.")
        print(f"Budget [{mode_tag}] {verdict} · {status.project}/{status.task_id} · {usage}")
        print(f"  {status.reason}")
    return 0 if status.within_budget else 1


def _trace(arguments: argparse.Namespace) -> int:
    with _open_machine(arguments.db, arguments.state_out) as machine:
        try:
            task = machine.find_task(arguments.task_id, project=arguments.project)
            project = task.project
        except TaskNotFoundError:
            if not arguments.project:
                raise
            project = arguments.project
        spans = build_task_spans(machine.connection, project, arguments.task_id)

    if not spans:
        raise TaskNotFoundError(f"No trace spans found for task '{arguments.task_id}'.")

    otlp = build_otlp_payload(spans)
    exported_path: str | None = None
    http_result: tuple[bool, str] | None = None

    if arguments.export_jsonl is not None:
        written = export_otlp_jsonl(otlp, arguments.export_jsonl)
        exported_path = str(written)
    if arguments.otlp_endpoint:
        http_result = export_otlp_http(otlp, arguments.otlp_endpoint)
        if not http_result[0]:
            print(f"OTLP HTTP export failed: {http_result[1]}", file=sys.stderr)
            return 1

    if arguments.json:
        print(json.dumps(otlp, ensure_ascii=False))
    else:
        print(render_ascii_waterfall(spans))
        if exported_path:
            print(f"Exported OTLP JSONL -> {exported_path}")
        if http_result:
            print(http_result[1])
    return 0

def _decision(arguments: argparse.Namespace) -> int:
    from .config import load_workflow_policy

    arguments.actor = arguments.actor or load_workflow_policy().topology.default_actor
    with _open_machine(arguments.db, arguments.state_out) as machine:
        conn = machine.connection
        if arguments.action == "record":
            rec = record_autonomous_decision(
                conn,
                actor=arguments.actor,
                tier=arguments.tier,
                category=arguments.category,
                project=arguments.project,
                task_id=arguments.task_id,
                summary=arguments.summary or "",
                undo_cmd=arguments.undo_cmd or "",
                rationale=arguments.rationale,
            )
        elif arguments.action == "escalate":
            rec = record_human_escalation(
                conn,
                actor=arguments.actor,
                category=arguments.category,
                project=arguments.project,
                task_id=arguments.task_id,
                summary=arguments.summary or "",
                option_a=arguments.option_a or "",
                option_b=arguments.option_b or "",
                recommended=arguments.recommended,
                rationale=arguments.rationale,
            )
        elif arguments.action == "resolve":
            did = arguments.decision_id if arguments.decision_id is not None else getattr(arguments, "pos_id", None)
            if did is None:
                raise ValueError("--id is required for 'decision resolve'")
            rec = resolve_decision(conn, did, choice=arguments.choice or "")
        else:
            did = arguments.decision_id if arguments.decision_id is not None else getattr(arguments, "pos_id", None)
            if did is None:
                raise ValueError("--id is required for 'decision undo'")
            rec = mark_decision_undone(conn, did)
    if arguments.json:
        print(json.dumps(rec.to_dict(), ensure_ascii=False))
    elif arguments.action == "undo":
        print(f"Marked #{rec.decision_id} undone. Run undo command:\n  {rec.undo_cmd}")
    else:
        print(f"Decision #{rec.decision_id} ({rec.tier}/{rec.status}): {rec.summary}")
    return 0


def _catchup(arguments: argparse.Namespace) -> int:
    drift_dict = None
    if arguments.workspace_root is not None:
        from .config import load_workflow_policy

        drift = check_architecture_sync(
            arguments.workspace_root,
            north_star_path=arguments.north_star,
            arch_sync=load_workflow_policy().arch_sync,
        )
        drift_dict = drift.to_dict()
    with _open_machine(arguments.db, arguments.state_out) as machine:
        brief = build_catchup_brief(
            machine.connection,
            since_hours=arguments.since_hours,
            drift_summary=drift_dict,
        )
        awaiting = [
            {"project": row[0], "task_id": row[1], "display_state": "awaiting_review",
             "next_step": f"pitloop review {row[1]} --project {row[0]}"}
            for row in machine.connection.execute(
                "SELECT project, task_id FROM tasks WHERE state = 'verifying' ORDER BY project, task_id"
            )
        ]
        proposed_count = machine.connection.execute(
            "SELECT COUNT(*) FROM lessons WHERE status = 'proposed'"
        ).fetchone()[0]
    awaiting_by_project: dict[str, int] = {}
    for task in awaiting:
        awaiting_by_project[task["project"]] = awaiting_by_project.get(task["project"], 0) + 1
    brief = replace(brief, wave_pulse=tuple(
        replace(pulse, running=pulse.running - awaiting_by_project.get(pulse.project, 0))
        for pulse in brief.wave_pulse
    ))
    review_lines = [f"awaiting_review ({len(awaiting)})"] + [
        f"  {task['project']}/{task['task_id']} -> {task['next_step']}" for task in awaiting
    ]
    if proposed_count:
        review_lines.append(
            f"{proposed_count} proposed lesson(s) awaiting review -> pitloop learn --list --status proposed"
        )

    if arguments.visual is not None:
        import html

        arguments.visual.parent.mkdir(parents=True, exist_ok=True)
        review_html = "<section><pre>" + html.escape("\n".join(review_lines)) + "</pre></section>"
        arguments.visual.write_text(
            render_catchup_html(brief).replace("</body>", review_html + "</body>"), encoding="utf-8",
        )
    if arguments.json:
        out = brief.to_dict()
        out["awaiting_review"] = awaiting
        out["proposed_lessons"] = proposed_count
        for pulse in out["wave_pulse"]:
            pulse["awaiting_review"] = awaiting_by_project.get(pulse["project"], 0)
        if arguments.visual is not None:
            out["visual_path"] = str(arguments.visual)
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(render_catchup_text(brief))
        print("\n".join(review_lines))
        if arguments.visual is not None:
            print(f"\nVisual executive catch-up written to: {arguments.visual}")
    return 0


def _arch_check(arguments: argparse.Namespace) -> int:
    from .config import load_workflow_policy

    report = check_architecture_sync(
        arguments.workspace_root,
        north_star_path=arguments.north_star,
        max_git_lag_days=arguments.max_lag_days,
        arch_sync=load_workflow_policy().arch_sync,
    )
    if arguments.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False))
    else:
        print(
            f"Architecture Sync · {report.repo_count} repo(s) scanned · "
            f"drift_findings={report.drift_count}"
        )
        for item in report.findings:
            print(f"  [{item.kind}] {item.project}: {item.detail}")
    return 0 if report.drift_count == 0 else 1


def _autofix(arguments: argparse.Namespace) -> int:
    from dataclasses import replace as _dc_replace

    cfg = load_config(getattr(arguments, "config_path", None))
    with _open_machine(arguments.db, arguments.state_out) as machine:
        task = machine.find_task(arguments.task_id, project=arguments.project)

        def _check_budget(current: Any) -> None:
            enforce_task_budget(machine, current.project, current.task_id, spec=cfg.budgets)

        def _dispatch_repair(current: Any, prompt_text: str, round_idx: int) -> int:
            wt = Path(current.worktree) if current.worktree else default_worktree_path(Path(current.repo_root), current.task_id)
            launch_snapshot = _ensure_launch_ref_snapshot(current, wt)
            exit_code = _launch_repair(current, prompt_text, wt)
            # The repair ran synchronously: judge its refs now, before anything else moves them.
            ref_problem = _finish_turn_ref_check(current, wt, require_snapshot=launch_snapshot is not None)
            if ref_problem:
                record_diagnostic(
                    "ref_snapshot_violation", ref_problem[:500], command="autofix",
                    project=current.project, task_id=current.task_id,
                )
                return exit_code if exit_code not in (0, None) else 1
            return exit_code

        def _launch_repair(current: Any, prompt_text: str, wt: Path) -> int:
            _raise_if_goal_stopped(machine, current)  # CP04: a stopped goal launches no repair
            # CP04 shared worker launch fence, immediately before the repair process. Autofix
            # moved its own attempt to running for this repair, so the second-worker test is
            # skipped; the goal stop/version fence, live task row and contract still refuse.
            # A claim needs the real task database; the goal pre-check above runs regardless.
            repair_claim = authorize_direct_launch(
                machine.connection, project=current.project, task_id=current.task_id,
                attempt_id=_attempt_value(current) or 1,
                contract_fingerprint=contract_fingerprint_for_task(current, cfg),
                role="worker", executor=current.executor or "claude", claimed_by="cli:autofix:repair",
                issued_task_state=current.state, live_worker_check=False,
            ) if isinstance(machine.connection, sqlite3.Connection) else None
            try:
                exit_code = _spawn_repair(current, prompt_text, wt)
            except BaseException as error:
                _settle_launch_claim(machine, repair_claim, "error", f"{type(error).__name__}: {error}",
                                     actor="cli:autofix:repair", confirm=False)
                raise
            _settle_launch_claim(machine, repair_claim, "exited" if exit_code == 0 else "failed",
                                 f"repair exit code {exit_code}", actor="cli:autofix:repair")
            return exit_code

        def _governed_critic(current: Any, **critic_kwargs: Any) -> Any:
            """The autofix critic behind the same governed reviewer claim + consume boundary as
            CLI review and the MCP gate (CP04): a stopped goal starts zero critic processes.

            The primary reviewer target is resolved before its claim, and the critic runs with
            its fallback deferred: a rejected primary model never starts an inline second
            process. The fallback runs only behind a fresh secondary reviewer claim (the shared
            claim + consume fence against the live goal stop/version); a refusal starts zero
            secondary processes and raises RoundCapError (the primary claim stays settled).
            """
            critic_target: Any = None
            critic_target_error: str | None = None
            try:
                critic_target, critic_target_error = resolve_primary_critic_target(
                    current, reviewer=critic_kwargs.get("reviewer"), model=critic_kwargs.get("model"),
                    custom_harnesses=critic_kwargs.get("custom_harnesses"),
                    enforce_opposite_vendor=bool(critic_kwargs.get("enforce_opposite_vendor", False)),
                    available_fn=critic_kwargs.get("available_fn"), runner=critic_kwargs.get("runner"),
                )
            except Exception:
                critic_target = None  # the critic reports the same resolution error itself
            if critic_target is not None:
                critic_kwargs["critic_target"] = critic_target
            if critic_target_error is not None:
                critic_kwargs["critic_target_error"] = critic_target_error
            actor = "cli:autofix:critic"
            try:
                claim = _authorize_governed_reviewer(
                    machine, current, cfg, claimed_by=actor,
                    executor=critic_target[0] if critic_target is not None else "critic",
                )
            except GovernanceError as error:
                refused = RoundCapError(
                    f"critic launch refused before any process started [{error.code}]: {error.detail or error.code}"
                )
                refused.code = error.code  # type: ignore[attr-defined]
                raise refused from error
            try:
                report = run_critic_review(current, defer_fallback=True, **critic_kwargs)
            except CriticFallbackRequested as deferred:
                # The primary process ran and its model was rejected: settle its claim first.
                _settle_launch_claim(machine, claim, "model_rejected", str(deferred), actor=actor)
                try:
                    report, secondary = _owner_critic_fallback(
                        machine, current, cfg, deferred.request,
                        contract_fp=contract_fingerprint_for_task(current, cfg),
                        claimed_by=f"{actor}:fallback", raise_on_refusal=True,
                    )
                except GovernanceError as error:
                    refused = RoundCapError(
                        f"critic fallback refused before any secondary process started [{error.code}]: "
                        f"{error.detail or error.code}"
                    )
                    refused.code = error.code  # type: ignore[attr-defined]
                    raise refused from error
                if secondary is not None:
                    _settle_critic_claim(machine, secondary, report, actor=f"{actor}:fallback")
                return report
            except BaseException as error:
                _settle_launch_claim(machine, claim, "refused" if isinstance(error, RoundCapError) else "error",
                                     f"{type(error).__name__}: {error}", actor=actor, confirm=False)
                raise
            _settle_critic_claim(machine, claim, report, actor=actor)
            return report

        def _spawn_repair(current: Any, prompt_text: str, wt: Path) -> int:
            prompt_sidecar = wt.parent / f"{current.task_id}.prompt.md"
            orig_prompt = prompt_sidecar.read_text(encoding="utf-8", errors="replace") if prompt_sidecar.is_file() else ""
            auto_restricted = bool(re.search(r"(?im)^\s*CAPABILITIES:\s*restricted\b", orig_prompt))
            effective_restricted = bool(getattr(arguments, "restricted", False) or auto_restricted)

            adapter = get_adapter(current.executor)
            contract = build_contract(
                task_id=current.task_id,
                project=current.project,
                repo_root=current.repo_root,
                goal=current.goal,
                base_ref=current.base_ref,
                base_sha=current.base_sha,
                branch=current.branch,
                worktree=str(wt),
                acceptance_cmd=current.acceptance_cmd,
                allowed_paths=current.allowed_paths,
                tier=current.tier,
                executor=adapter.kind,
                model=current.model or adapter.default_model,
            )
            base_plan = adapter.build_launch_plan(
                contract,
                prompt_text=prompt_text,
                db_path=arguments.db,
                state_path=arguments.state_out,
                restricted=effective_restricted,
                attempt_id=_attempt_value(current),
                **_executor_browser_kwargs(adapter, cfg, current.project),
            )
            prompt_text = base_plan.prompt_text or ""
            sends_for = getattr(adapter, "sends_model_for", None)
            problem = check_goal_executor_policy(
                load_task_goal_executor_policy(machine.connection, current.project, current.task_id),
                adapter.kind, base_plan.model,
                model_sent=sends_for is None or sends_for(restricted=effective_restricted),
                custom_harnesses=cfg.harnesses,
            )
            if problem is not None:
                # RuntimeError: the autofix loop escalates the task instead of retrying.
                raise RuntimeError(f"executor_policy_violation: {problem}")

            if current.backend == "container":
                c_backend = ContainerBackend(cfg.container, custom_harnesses=cfg.harnesses)
                handle = c_backend.launch(
                    base_plan,
                    task_id=current.task_id,
                    wait=True,
                    run_timeout_sec=arguments.timeout,
                )
                return int(handle.exit_code or 0)

            if adapter.kind == "codex":
                # Keep the adapter's MCP policy and sandbox flags when supplying stdin.
                base_tokens = [*(base_plan.argv[:-1] if base_plan.prompt_text else base_plan.argv), "-"]
                cmd = build_unattended_harness_argv(
                    "codex", base_tokens, workdir=str(wt), restricted=effective_restricted
                )
                return run_guarded_host_repair(
                    cmd, cwd=wt, env=base_plan.env, stdin_text=prompt_text, timeout_sec=arguments.timeout
                )
            # Restricted repairs get the same derived worktree Git paths as the first launch.
            # (Codex gets them inside build_unattended_harness_argv for any workspace-write run.)
            git_dirs = resolve_worktree_git_write_paths(wt, existing_dirs_only=True) if effective_restricted else ()
            if adapter.kind == "gemini":
                cmd = build_unattended_harness_argv(
                    "gemini", ["gemini", *model_cli_args(base_plan.model),
                               *(tok for path in git_dirs for tok in ("--include-directories", path)),
                               f"--prompt={prompt_text}"],
                    workdir=str(wt), restricted=effective_restricted,
                )
                return run_guarded_host_repair(
                    cmd, cwd=wt, env=base_plan.env, timeout_sec=arguments.timeout
                )
            if adapter.kind == "agy":
                cmd = build_unattended_harness_argv(
                    "agy",
                    ["agy", *model_cli_args(base_plan.model),
                     *(tok for path in git_dirs for tok in ("--add-dir", path)),
                     "--effort", "high", f"--prompt={prompt_text}"],
                    workdir=str(wt),
                    restricted=effective_restricted,
                )
                return run_guarded_host_repair(
                    cmd, cwd=wt, env=base_plan.env, timeout_sec=arguments.timeout
                )
            if adapter.kind != "claude":
                return run_guarded_host_repair(
                    list(base_plan.argv), cwd=wt, env=base_plan.env, timeout_sec=arguments.timeout
                )
            cmd = build_unattended_harness_argv(
                "claude",
                ["claude", *model_cli_args(base_plan.model), *(("--add-dir", *git_dirs) if git_dirs else ()),
                 "--effort", "high", prompt_text],
                workdir=str(wt),
                restricted=effective_restricted,
            )
            return run_guarded_host_repair(
                cmd, cwd=wt, env=base_plan.env, stdin_text=None, timeout_sec=arguments.timeout
            )

        result = run_autofix_loop(
            machine,
            task,
            repair_dispatcher=_dispatch_repair,
            max_rounds=arguments.max_rounds,
            override_reason=getattr(arguments, "override_reason", None),
            budget_enforcer=_check_budget,
            critic_fn=_governed_critic,
        )
    if arguments.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False))
    else:
        word = "PASSED" if result.passed else "ESCALATED"
        print(
            f"Auto-fix {word} · {result.project}/{result.task_id} · "
            f"rounds={result.rounds_used} state={result.final_state} · {result.summary}"
        )
    return 0 if result.passed else 1


def _graph(arguments: argparse.Namespace) -> int:
    wave_name, repo_root, base_ref, nodes = load_wave_spec(arguments.spec_file)
    plan = build_wave_plan(wave_name, repo_root, base_ref, nodes)
    if arguments.json:
        print(json.dumps(plan.to_dict(), ensure_ascii=False))
    else:
        print(f"Wave '{plan.wave_name}' valid · {len(plan.nodes)} tasks across {len(plan.layers)} parallel layer(s):")
        for idx, layer in enumerate(plan.layers, 1):
            print(f"  Layer {idx} (parallel): {', '.join(layer)}")
    return 0


def _admission_refused(command: str, task: Any, decision: Any) -> None:
    """Log an admission refusal (branch drift included) where operators look for it."""
    record_diagnostic(
        "admission_refused", decision.reason, command=command, project=task.project, task_id=task.task_id,
        extra={"code": getattr(decision, "code", ""), "candidate_sha": getattr(decision, "candidate_sha", ""),
               "branch_sha": getattr(decision, "branch_sha", None),
               "attempt_id": getattr(decision, "attempt_id", None)},
    )


def _resolve_queue_check_timeout_sec(cfg: Any, tasks: Sequence[Any], *, timeout_override: float | None = None) -> float:
    """Per-check timeout for integration checks: the override, else max(180, each task's verify_timeout_sec)."""
    if timeout_override is not None:
        return float(timeout_override)
    return max([180.0, *(float(build_gate_execution_plan(cfg, task).verify_timeout_sec) for task in tasks)])


def _queue(arguments: argparse.Namespace) -> int:
    # The target is checked before any lookup, git, or filesystem change.
    validate_wave_branch(arguments.wave_branch)
    resolved_repo = resolve_repo_root(arguments.repo)
    task_ids = [t.strip() for t in arguments.tasks.split(",") if t.strip()]
    if not task_ids:
        raise ValueError("Provide at least one task ID in --tasks")
    cfg = load_config(getattr(arguments, "config_path", None))
    with _open_machine(arguments.db, arguments.state_out) as machine:
        entries: list[tuple[str, str, str | None]] = []
        queued_projects: list[tuple[str, str]] = []
        queued_task_rows: list[Any] = []
        admitted_identity: dict[str, tuple[int, str]] = {}
        proj_name = arguments.project
        for tid in task_ids:
            t = machine.find_task(tid, project=arguments.project)
            if Path(t.repo_root).resolve() != resolved_repo:
                raise MergeQueueError(
                    f"Task {t.project}/{t.task_id} belongs to {t.repo_root}, not {resolved_repo}"
                )
            if t.state != "ready_to_merge":
                raise MergeQueueError(
                    f"Task {t.project}/{t.task_id} is in state {t.state!r} (must be 'ready_to_merge' to enter merge queue)"
                )
            try:
                cand_sha = resolve_ref_sha(resolved_repo, t.branch)
            except WorktreeError as exc:
                raise MergeQueueError(f"Cannot resolve branch {t.branch!r} for {t.task_id}: {exc}") from exc
            contract_fp = contract_fingerprint_for_task(t, cfg)
            decision = admit_candidate(
                machine.connection, t, cand_sha, repo_root=resolved_repo,
                contract_fingerprint=contract_fp,
                allow_human_waiver_tiers=allowed_waiver_tiers(cfg, t.project),
                require_ready_state=True,
            )
            if not decision.admitted:
                _admission_refused("queue", t, decision)
                raise MergeQueueError(f"Admission refused [{decision.code}]: {decision.reason}")
            admitted_identity[t.task_id] = (
                t.attempt_id, contract_fp, tuple(sorted(allowed_waiver_tiers(cfg, t.project))),
            )
            proj_name = t.project
            queued_projects.append((t.task_id, t.project))
            queued_task_rows.append(t)
            entries.append((t.task_id, cand_sha, t.acceptance_cmd))

        project_by_task = dict(queued_projects)

        def _stamp(task_ids: list[str]) -> None:
            with machine.connection:
                for stamped_id in task_ids:
                    if stamped_id in project_by_task:
                        mark_task_goal_merged(machine.connection, project_by_task[stamped_id], stamped_id)
            machine.publish_state()

        def _recheck(task_id: str, cand_sha: str) -> Any:
            """Re-run admission right before this candidate's git merge, on fresh policy."""
            fresh = machine.find_task(task_id, project=project_by_task.get(task_id))
            try:
                # The authoritative policy may have changed since the initial admission.
                cfg_now = load_config(getattr(arguments, "config_path", None))
                fresh_fp = contract_fingerprint_for_task(fresh, cfg_now)
                tiers_now = tuple(sorted(allowed_waiver_tiers(cfg_now, fresh.project)))
            except Exception as error:
                return False, f"{fresh.project}/{task_id}: policy unreadable at integration: {error}"
            captured = admitted_identity.get(task_id)
            if captured is None or captured[:2] != (fresh.attempt_id, fresh_fp):
                return False, f"{fresh.project}/{task_id}: contract or attempt changed after admission"
            if captured[2] != tiers_now:
                return False, (
                    f"{fresh.project}/{task_id}: waiver policy changed after admission "
                    f"(allowed tiers {list(captured[2])} -> {list(tiers_now)})"
                )
            decision = admit_candidate(
                machine.connection, fresh, cand_sha, repo_root=resolved_repo,
                contract_fingerprint=fresh_fp,
                allow_human_waiver_tiers=tiers_now,
                require_ready_state=True,
            )
            if not decision.admitted:
                _admission_refused("queue:recheck", fresh, decision)
            return decision

        queue_check_limit = _resolve_queue_check_timeout_sec(
            cfg, queued_task_rows, timeout_override=getattr(arguments, "timeout", None),
        )
        try:
            report = run_wave_merge_queue(
                resolved_repo,
                wave_branch=arguments.wave_branch,
                base_ref=arguments.base,
                task_candidates=entries,
                reset=bool(getattr(arguments, "reset", False)),
                conn=machine.connection,
                project=proj_name,
                admission_fn=_recheck,
                check_runner=lambda cmd, wt: _run_guarded_check(cmd, wt, timeout_sec=queue_check_limit),
            )
        except MergeQueueError:
            # Earlier candidates stay merged on the wave branch when a later one rolls back.
            landed: list[str] = []
            for queued_id, queued_sha, _acceptance in entries:
                try:
                    if is_branch_merged(resolved_repo, queued_sha, arguments.wave_branch):
                        landed.append(queued_id)
                except WorktreeError:
                    continue
            if landed:
                _stamp(landed)
            raise
        _stamp([*report.merged_tasks, *report.skipped_already_merged])
    if arguments.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False))
    else:
        print(
            f"Wave queue merged {len(report.merged_tasks)} task(s) into {report.wave_branch} "
            f"({report.final_sha[:12]}) · worktree={report.worktree_path}"
        )
    return 0




def _harness_sync(arguments: argparse.Namespace) -> int:
    from .config import load_workflow_policy

    targets = [h.strip() for h in arguments.harnesses.split(",") if h.strip()]
    agents_dir = arguments.agents_dir
    if agents_dir is None:
        configured = load_workflow_policy().skills.canonical_dir.strip()
        agents_dir = Path(os.path.expandvars(configured)).expanduser() if configured else None
    result = sync_harnesses(
        home_dir=arguments.home_dir,
        agents_dir=agents_dir,
        harnesses=targets,
        dry_run=arguments.dry_run,
    )
    if arguments.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        mode = "DRY-RUN" if arguments.dry_run else "SYNCED"
        print(f"[{mode}] {result['changed_count']} file(s) updated across {targets}")
        for item in result["changes"]:
            flag = "updated" if item["changed"] else "ok"
            print(f"  [{flag:7s}] {item['harness']:6s} · {item['kind']:12s} · {item['path']}")
    return 0


_DOCTOR_DEFAULT_HARNESSES = "claude,codex,agy,gemini"


def _doctor_workspace(arguments: argparse.Namespace) -> int:
    from .doctor import audit_and_repair_workspace

    repos = list(arguments.repo) if arguments.repo else [Path.cwd()]
    harnesses = (
        [h.strip() for h in arguments.harnesses.split(",") if h.strip()]
        if arguments.harnesses != _DOCTOR_DEFAULT_HARNESSES else None
    )
    report = audit_and_repair_workspace(
        repos,
        home_dir=arguments.home_dir,
        apply=bool(arguments.fix),
        stale_lock_sec=arguments.stale_lock_sec,
        repair_hooks=not arguments.no_hook_repair,
        harnesses=harnesses,
    )
    if arguments.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        status = "HEALTHY" if report["healthy"] else "ISSUES_FOUND"
        mode = "DRY-RUN" if report["dry_run"] else "APPLIED"
        print(f"OCX Workspace Doctor [{status}] [{mode}] · {report['summary']}")
        for item in report["actions"]:
            target = item.get("path") or item.get("repo") or item.get("harness") or ""
            print(f"  [{item['status']:20s}] {item['kind']:16s} · {target}")
    return 0 if report["healthy"] else 1


def _doctor(arguments: argparse.Namespace) -> int:
    if arguments.check_workspace or arguments.fix:
        return _doctor_workspace(arguments)
    from .config import load_workflow_policy

    targets = [h.strip() for h in arguments.harnesses.split(",") if h.strip()]
    agents_dir = arguments.agents_dir
    if agents_dir is None:
        configured = load_workflow_policy().skills.canonical_dir.strip()
        agents_dir = Path(os.path.expandvars(configured)).expanduser() if configured else None
    report = run_harness_doctor(
        home_dir=arguments.home_dir,
        agents_dir=agents_dir,
        harnesses=targets,
        live_mcp=arguments.live_mcp,
    )
    core_checks = []
    try:
        git_probe = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=5)
        core_checks.append({"check": "git", "passed": git_probe.returncode == 0,
                            "detail": git_probe.stdout.strip() or git_probe.stderr.strip()})
    except (OSError, subprocess.TimeoutExpired) as exc:
        core_checks.append({"check": "git", "passed": False, "detail": str(exc)})
    core_checks.append({"check": "python", "passed": sys.version_info >= (3, 11),
                        "detail": sys.version.split()[0]})

    def writable_parent(path: Path) -> bool:
        parent = path.expanduser().resolve().parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        return parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)

    try:
        load_config(getattr(arguments, "config_path", None))
        config_path = getattr(arguments, "config_path", None) or default_config_path()
        config_ok = config_path.exists() or writable_parent(config_path)
        core_checks.append({"check": "local_config", "passed": config_ok,
                            "detail": "Config loads; defaults apply when absent" if config_ok else "Config parent is not writable"})
    except (OSError, ValueError) as exc:
        core_checks.append({"check": "local_config", "passed": False, "detail": str(exc)})
    try:
        db_uri = f"{arguments.db.resolve().as_uri()}?mode=ro" if arguments.db.exists() else ":memory:"
        with contextlib.closing(sqlite3.connect(db_uri, uri=arguments.db.exists())) as conn:
            db_ok = conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        db_ok = db_ok and writable_parent(arguments.db)
        core_checks.append({"check": "local_db", "passed": db_ok,
                            "detail": str(arguments.db) if arguments.db.exists() else "SQLite ready; local DB created on first command"})
    except (OSError, sqlite3.Error) as exc:
        core_checks.append({"check": "local_db", "passed": False, "detail": str(exc)})
    report["core_checks"] = core_checks
    report["headless_ready"] = all(check["passed"] for check in core_checks)
    report["optional_integrations_healthy"] = report["healthy"]
    report["healthy"] = report["healthy"] and report["headless_ready"]
    if arguments.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        status = "HEALTHY" if report["healthy"] else "DRIFT_DETECTED"
        print(f"PITLOOP Doctor [{status}] · {report['summary']}")
        ready = "READY" if report["headless_ready"] else "NOT READY"
        print(f"Core headless workflow [{ready}]")
        for chk in core_checks:
            mark = "ok" if chk["passed"] else "FAIL"
            print(f"  [{mark:4s}] {chk['check']} · {chk['detail']}")
        print("Optional multi-harness / Herdr UI integrations (separate from core headless readiness)")
        for chk in report["checks"]:
            mark = "ok" if chk["passed"] else "FAIL"
            print(f"  [{mark:4s}] {chk['harness']:9s} · {chk['check']:15s} · {chk['detail']}")
    if arguments.headless:
        return 0 if report["headless_ready"] else 1
    return 0 if report["healthy"] else 1


def _calibrate_routing(arguments: argparse.Namespace) -> int:
    with _open_machine(arguments.db, arguments.state_out) as machine:
        report = calibrate_routing(
            machine.connection,
            project=arguments.project,
            tier=arguments.tier,
            min_runs=arguments.min_runs,
        )
    cfg_path = arguments.config or getattr(arguments, "config_path", None) or default_config_path()
    apply_result = apply_routing_calibration(
        cfg_path, report, project=arguments.project, dry_run=not bool(arguments.apply),
    )
    if arguments.json:
        print(json.dumps({"calibration": report, "apply": apply_result}, ensure_ascii=False))
        return 0
    mode = "applied" if apply_result["applied"] else ("dry-run" if apply_result["dry_run"] else "unchanged")
    if not report["recommendations"]:
        print("No verified task outcomes to calibrate routing from.")
    for name, rec in report["recommendations"].items():
        if arguments.project is not None and name != arguments.project:
            continue
        print(
            f"{name} · {rec['status']} · recommended={rec['recommended_executor'] or 'n/a'} · "
            f"n={rec['total_runs']} · {mode}"
        )
        for row in rec["scores"]:
            sc = f"{row['composite_score']:.3f}" if row["composite_score"] is not None else "n/a"
            pr = f"{row['pass_rate'] * 100:.0f}%" if row["pass_rate"] is not None else "n/a"
            rounds = f"{row['mean_review_rounds']:.2f}" if row["mean_review_rounds"] is not None else "n/a"
            print(
                f"  {row['harness']:8s} · score={sc} · pass={pr} · "
                f"rounds={rounds} · runs={row['n_runs']} · "
                f"pending={row['pending_count']} · unknown={row['unknown_count']}"
                + ("" if row["eligible"] else " · below min-runs")
            )
    for change in apply_result["changes"]:
        if change["changed"]:
            print(f"  config: {change['project']} executor {change['previous']} -> {change['recommended']} ({mode})")
    if apply_result.get("backup_path"):
        print(f"  backup: {apply_result['backup_path']} (sha256 {apply_result.get('backup_sha256')})")
    return 0


def _calibrate(arguments: argparse.Namespace) -> int:
    if arguments.routing:
        return _calibrate_routing(arguments)
    with _open_machine(arguments.db, arguments.state_out) as machine:
        report = calibrate_critic(machine.connection, project=arguments.project)
    if arguments.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        ov = report["overall"]
        kappa = f"{ov['cohens_kappa']:.3f}" if ov["cohens_kappa"] is not None else "n/a"
        agree = f"{ov['agreement_rate'] * 100:.1f}%" if ov["agreement_rate"] is not None else "n/a"
        fblock = f"{ov['false_block_rate'] * 100:.1f}%" if ov["false_block_rate"] is not None else "n/a"
        print(
            f"Critic Calibration · n={ov['n_tasks']} · agreement={agree} · "
            f"false_block={fblock} · kappa={kappa}"
        )
        for rev, stats in report["by_reviewer"].items():
            rk = f"{stats['cohens_kappa']:.3f}" if stats["cohens_kappa"] is not None else "n/a"
            ra = f"{stats['agreement_rate'] * 100:.1f}%" if stats["agreement_rate"] is not None else "n/a"
            print(f"  reviewer={rev:6s} · n={stats['n_tasks']} · agreement={ra} · kappa={rk}")
    return 0


def _eval(arguments: argparse.Namespace) -> int:
    suite_spec = None
    if arguments.suite_file is not None:
        suite_spec = json.loads(arguments.suite_file.read_text(encoding="utf-8"))
    harnesses = [h.strip() for h in arguments.harnesses.split(",") if h.strip()]
    with _open_machine(arguments.db, arguments.state_out) as machine:
        report = evaluate_harness_suite(
            machine.connection,
            suite_spec,
            harnesses=harnesses,
            project=arguments.project,
            tier=arguments.tier,
        )
    if arguments.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(f"Harness Eval Scorecard · winner={report['winner'] or 'none'}")
        for row in report["scorecard"]:
            sc = f"{row['composite_score']:.3f}" if row["composite_score"] is not None else "n/a"
            pr = f"{row['pass_rate'] * 100:.1f}%" if row["pass_rate"] is not None else "n/a"
            mt = f"{row['mean_tokens']:.0f}" if row["mean_tokens"] is not None else "n/a"
            print(f"  {row['harness']:8s} · score={sc} · pass={pr} · mean_tok={mt} · n={row['n_runs']}")
    return 0




def _load_watch_memo(path: Path | None) -> WatchMemo:
    """The memo an earlier watch saved; a missing or empty file starts a new one."""
    if path is None:
        return WatchMemo()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return WatchMemo()
    if not text.strip():
        return WatchMemo()
    try:
        raw = json.loads(text)
    except ValueError as error:
        raise ValueError(f"memo file {path} is not JSON: {error}") from error

    def _fits(value: Any, blank: Any) -> bool:
        if isinstance(blank, list):
            return isinstance(value, list) and all(isinstance(item, str) for item in value)
        return isinstance(value, (int, float) if isinstance(blank, float) else type(blank))

    # `goal_id` must be there: saving over some other JSON file would destroy it.
    if not isinstance(raw, dict) or "goal_id" not in raw or not all(
        _fits(raw[name], blank) for name, blank in WatchMemo().to_dict().items() if name in raw
    ):
        raise ValueError(f"memo file {path} is not a watch memo")
    return WatchMemo.from_dict(raw)


def _save_watch_memo(path: Path, memo: WatchMemo) -> None:
    """Replace the memo file in one step, so a killed watch never leaves half a memo."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(memo.to_dict(), stream)
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def _goal_watch(arguments: argparse.Namespace) -> int:
    # Never opens the ledger for writing itself: a wrong --db must not create a database.
    try:
        memo = _load_watch_memo(arguments.memo_file)
        config = WatchConfig(
            interval_sec=arguments.interval_sec,
            max_seconds=arguments.max_seconds,
            sync_interval_sec=arguments.sync_interval_sec,
            agents_cap_usd=arguments.agents_cap_usd,
            driver_cap_usd=arguments.driver_cap_usd,
            wall_clock_hours=arguments.wall_clock_hours,
            agent_session_ids=tuple(arguments.agent_session),
            driver_session_ids=tuple(arguments.driver_session),
            start=arguments.start,
            planner_pane=arguments.planner_pane,
            planner_session=arguments.planner_session,
            profile=get_active_workspace_profile(),
            custom_harnesses=load_config(arguments.config_path).harnesses,
        )
    except (OSError, ValueError) as error:
        result = WatchResult(arguments.goal_id, EXIT_ERROR, error=str(error))
    else:
        result = run_goal_watch(
            arguments.goal_id, db_path=arguments.db, state_path=arguments.state_out, config=config, memo=memo,
        )
        if arguments.memo_file is not None and result.exit_code != EXIT_ERROR:
            try:
                _save_watch_memo(arguments.memo_file, result.memo)
            except OSError as error:
                # An alert keeps its exit code; a quiet run that lost its memo is an error.
                result = replace(
                    result, error=f"cannot save the memo file: {error}",
                    exit_code=EXIT_ERROR if result.exit_code == EXIT_QUIET else result.exit_code,
                )

    if arguments.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False))
        return result.exit_code
    if result.error:
        print(f"ERROR goal {result.goal_id}: {result.error}", file=sys.stderr)
    if result.exit_code != EXIT_ERROR:
        stopped = " · goal stopped" if result.goal_stopped else ""
        print(
            f"{'ACTION' if result.action else 'QUIET'} goal {result.goal_id} · agents ${result.agents_usd:.2f} · "
            f"driver ${result.driver_usd:.2f} · unattributed ${result.unattributed_workspace_usd:.2f} · "
            f"{result.hours:.1f} h · {result.polls} poll(s){stopped}"
        )
        for reason in result.reasons:
            print(f"  - {reason}")
    return result.exit_code


def _goal(arguments: argparse.Namespace) -> int:
    action = arguments.goal_action
    if action == "watch":
        return _goal_watch(arguments)
    contract = None
    if action in ("create", "update") and arguments.from_file is not None:
        # Validated before the database is opened: a bad file changes nothing.
        flags = [
            flag for flag, value in (
                ("--title", arguments.title), ("--project", arguments.project),
                ("--wave", arguments.wave_branch),
                # `create` defaults --planned to 0, `update` to None.
                ("--planned", None if action == "create" and not arguments.planned_sessions else arguments.planned_sessions),
                ("--owner", arguments.owner_planner),
            ) if value is not None
        ]
        if flags:
            raise ValueError(f"--from-file takes its metadata from the file; remove {', '.join(flags)}")
        contract = load_goal_contract(arguments.from_file)
        if contract.goal_id != arguments.goal_id:
            raise ValueError(
                f"{arguments.from_file} declares goal_id {contract.goal_id!r}, not {arguments.goal_id!r}"
            )
    with _open_machine(arguments.db, arguments.state_out) as machine:
        if action == "create":
            goal = machine.create_goal(
                arguments.goal_id,
                contract.title if contract else arguments.title,
                project=contract.project if contract else arguments.project,
                wave_branch=contract.wave_branch if contract else arguments.wave_branch,
                planned_sessions=contract.planned_sessions if contract else arguments.planned_sessions,
                owner_planner=contract.owner_planner if contract else arguments.owner_planner,
                contract=contract.columns if contract else None,
            )
            if arguments.json:
                print(json.dumps(goal, ensure_ascii=False))
            else:
                meta = [f"planned={goal['planned_sessions']}"]
                if goal.get("owner_planner"):
                    meta.append(f"owner={goal['owner_planner']}")
                if goal.get("project"):
                    meta.append(f"project={goal['project']}")
                if goal.get("wave_branch"):
                    meta.append(f"wave={goal['wave_branch']}")
                print(f"Created goal {goal['goal_id']}: {goal['title']} ({' · '.join(meta)})")
            return 0

        if action == "update":
            goal = machine.update_goal(
                arguments.goal_id,
                title=contract.title if contract else arguments.title,
                # "" clears a value the new file no longer declares; None would keep the old one.
                project=(contract.project or "") if contract else arguments.project,
                wave_branch=contract.wave_branch if contract else arguments.wave_branch,
                planned_sessions=contract.planned_sessions if contract else arguments.planned_sessions,
                status=arguments.status,
                owner_planner=(contract.owner_planner or "") if contract else arguments.owner_planner,
                contract=contract.columns if contract else None,
            )
            if arguments.json:
                print(json.dumps(goal, ensure_ascii=False))
            else:
                owner_suffix = f" · owner={goal['owner_planner']}" if goal.get("owner_planner") else ""
                print(
                    f"Updated goal {goal['goal_id']}: {goal['title']} · "
                    f"status={goal['status']} · planned={goal['planned_sessions']}{owner_suffix}"
                )
            return 0

        if action == "link":
            task = machine.find_task(arguments.task_id, project=arguments.project)
            link = machine.link_task_to_goal(
                arguments.goal_id,
                task.project,
                task.task_id,
                merged=bool(arguments.merged),
            )
            if arguments.json:
                print(json.dumps(link, ensure_ascii=False))
            else:
                suffix = " (merged)" if link.get("merged_at") else ""
                print(f"Linked {task.project}/{task.task_id} -> goal {link['goal_id']}{suffix}")
            return 0

        if action in ("stop", "resume"):
            change = machine.stop_goal if action == "stop" else machine.resume_goal
            result = change(
                arguments.goal_id,
                actor=(arguments.actor or "").strip() or "cli",
                reason=arguments.reason,
            )
            if arguments.json:
                print(json.dumps(result, ensure_ascii=False))
            elif not result["changed"]:
                print(f"Goal {result['goal_id']} is already {result['state']} "
                      f"(control version {result['control_version']}); nothing changed")
            elif action == "stop":
                print(f"Stopped goal {result['goal_id']} (control version {result['control_version']}); "
                      "no new launches until 'pitloop goal resume'. A live loop on this goal halts its worker; "
                      "other live workers keep running.")
            else:
                print(f"Resumed goal {result['goal_id']} (control version {result['control_version']}); "
                      "no task was launched.")
            return 0

        if action == "list":
            summaries = machine.list_goals(include_done=bool(arguments.include_done))
            if arguments.json:
                print(json.dumps([g.to_dict() for g in summaries], ensure_ascii=False))
                return 0
            if not summaries:
                print("No goals.")
                return 0
            print("Goals:")
            for g in summaries:
                print(_format_goal_line(g.to_dict()))
            return 0

        if action == "status":
            if arguments.goal_id:
                goal_row = machine.get_goal(arguments.goal_id)
                if goal_row is None:
                    raise GoalNotFoundError(f"Goal not found: {arguments.goal_id}")
                all_summaries = machine.list_goals(include_done=True)
                summary = next(g for g in all_summaries if g.goal_id == arguments.goal_id)
                linked_tasks = machine.list_goal_tasks(arguments.goal_id)
                payload = {
                    **summary.to_dict(),
                    "status": goal_row["status"],
                    "tasks": linked_tasks,
                }
                if arguments.json:
                    print(json.dumps(payload, ensure_ascii=False))
                else:
                    print(f"Goal {summary.goal_id} ({goal_row['status']}): {summary.title}")
                    print(_format_goal_line(summary.to_dict()))
                    for item in linked_tasks:
                        state_label = "merged" if (item.get("merged_at") or item.get("state") == "archived") else (item.get("state") or "unknown")
                        print(f"    - {item['project']}/{item['task_id']} [{state_label}]")
                return 0

            summaries = machine.list_goals(include_done=False)
            if arguments.json:
                print(json.dumps({"goals": [g.to_dict() for g in summaries]}, ensure_ascii=False))
                return 0
            if not summaries:
                print("No active goals.")
                return 0
            print("Goals:")
            for g in summaries:
                print(_format_goal_line(g.to_dict()))
            return 0

    raise ValueError(f"Unknown goal action: {action}")


def _parse_review_caps(text: str) -> dict[str, int]:
    caps: dict[str, int] = {}
    for part in text.split(","):
        tier, sep, rounds = part.strip().partition(":")
        if not sep or not rounds.strip().isdigit():
            raise ValueError(f"--review-caps must look like 1:0,2:1,3:2 (got {text!r})")
        caps[tier.strip()] = int(rounds)
    return caps


def _workspace_profile_action(arguments: argparse.Namespace) -> int:
    action = arguments.profile_action
    if action == "add":
        overrides: dict[str, Any] = {}
        review: dict[str, Any] = {}
        if arguments.profile_enforce_opposite_vendor:
            review["enforce_opposite_vendor"] = True
        if arguments.review_caps:
            review["max_rounds_by_tier"] = _parse_review_caps(arguments.review_caps)
        if review:
            overrides["review"] = review
        if arguments.disable_hooks:
            overrides["hooks"] = {"enabled": False}
        mcp: dict[str, Any] = {}
        if arguments.disable_mcp:
            mcp["enabled"] = False
        if arguments.require_mcp_guards:
            mcp.update({"require_allowed_paths": True, "require_acceptance": True})
        if mcp:
            overrides["mcp"] = mcp
        result = add_workspace_profile(
            arguments.name,
            match_paths=[str(Path(item).expanduser().resolve()) for item in arguments.match_paths],
            is_default=bool(arguments.make_default),
            config_overrides=overrides,
            custom_paths={"db_path": arguments.profile_db_path} if arguments.profile_db_path else None,
        )
        if arguments.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            profile = result["profile"]
            print(f"Added workspace profile '{profile['name']}' · match={', '.join(profile['match_paths']) or '-'}")
            print(f"  [registry] {result['profiles_path']}")
            for created in result["created_files"]:
                print(f"  [created ] {created}")
            print(f"  [db      ] {profile['db_path']}")
            print(f"undo: {result['undo_command']}")
        return 0
    if action == "list":
        default_name, profiles = load_workspace_profiles()
        if arguments.json:
            print(json.dumps({
                "default_profile": default_name,
                "profiles": [profiles[name].to_dict() for name in sorted(profiles)],
            }, ensure_ascii=False))
        elif not profiles:
            print("No workspace profiles registered (legacy single-profile paths in use).")
        else:
            for name in sorted(profiles):
                marker = " (default)" if name == default_name else ""
                print(f"{name}{marker} · match={', '.join(profiles[name].match_paths) or '-'} · db={profiles[name].db_path}")
        return 0
    if action == "which":
        target = Path(arguments.path).expanduser() if arguments.path else Path.cwd()
        profile = resolve_workspace_profile(explicit=arguments.workspace_profile, target_path=target)
        if arguments.json:
            print(json.dumps({
                "path": str(target),
                "profile": profile.to_dict() if profile is not None else None,
            }, ensure_ascii=False))
        elif profile is None:
            print(f"No workspace profile applies to {target} (legacy single-profile paths in use).")
        else:
            print(f"{profile.name} · db={profile.db_path} · config={profile.config_path}")
        return 0
    if action == "remove":
        result = remove_workspace_profile(arguments.name, purge=bool(arguments.purge))
        if arguments.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            kept = "purged " + str(len(result["purged"])) + " path(s)" if arguments.purge else "files kept (use --purge to delete them)"
            print(f"Removed workspace profile '{result['removed']}' · {kept}")
            print(f"undo: {result['undo_command']}")
        return 0
    raise ProfileError(f"Unknown profile action: {action}")


def _profile_install_summary(result: dict[str, Any]) -> None:
    for item in result["source_actions"]:
        print(f"  [source {item['action']}] {item['kind']} · {item['path']}")
    mode = "installed targets" if result["applied"] else "planned targets"
    print(f"Runtime-installed files: {len(result['runtime_files'])} ({mode})")
    for rel in result["template_only"]:
        print(f"  [template_only] {rel} · source template; not compiled into runtime config")


def _profile_migrate(arguments: argparse.Namespace) -> int:
    from .profile_migration import (
        preview_profile_migration,
        render_preview_text,
        render_recovery_text,
        resume_profile_migration,
        rollback_profile_migration,
        upgrade_profile,
    )

    source = arguments.migrate_source or getattr(arguments, "workspace_profile", None)
    if arguments.resume or arguments.rollback:
        recover = resume_profile_migration if arguments.resume else rollback_profile_migration
        result = recover(
            target_profile=arguments.target_profile, manifest_path=arguments.migrate_manifest,
            home_dir=arguments.home_dir,
        )
        print(json.dumps(result, ensure_ascii=False) if arguments.json else render_recovery_text(result))
        return 0 if result["status"] in ("completed", "rolled_back") else 1
    if arguments.migrate_manifest is not None:
        raise SystemExit("--manifest needs --resume or --rollback")
    if arguments.apply:
        result = upgrade_profile(
            target_profile=arguments.target_profile or "default", source=source, home_dir=arguments.home_dir,
        )
        if arguments.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(f"Profile migrate [apply] · status={result['status']} · target={result['target_profile']}")
            for item in result.get("blockers", []):
                print(f"  [blocker ] {item['kind']}: {item['detail']}")
            for name in result.get("mismatches", []):
                print(f"  [mismatch] {name}")
            if result["status"] == "completed":
                print(f"  [db      ] {result['profile']['db_path']}")
                print(f"  [manifest] {result['manifest_path']}")
                print(f"  [fenced  ] legacy store rejects writes · sentinel {result['sentinel']}")
            for item in result.get("unmanaged_items", []):
                print(f"  [left    ] {item['kind']}: {item['path']} (your decision)")
        return 0 if result["status"] == "completed" else 1
    report = preview_profile_migration(
        home_dir=arguments.home_dir, source=source, target_profile=arguments.target_profile,
    )
    print(json.dumps(report, ensure_ascii=False) if arguments.json else render_preview_text(report))
    return 0


def _profile(arguments: argparse.Namespace) -> int:
    action = arguments.profile_action
    if action == "migrate":
        return _profile_migrate(arguments)
    if action in ("add", "list", "which", "remove"):
        return _workspace_profile_action(arguments)
    if action == "presets":
        from .topology_presets import list_topology_presets

        presets = list_topology_presets()
        if arguments.json:
            print(json.dumps(presets, ensure_ascii=False))
        else:
            print(f"{'PRESET':<8} {'RUNTIME':<9} {'PLANNERS':<9} {'EXECUTORS':<10} {'REVIEW':<10} SUMMARY")
            for item in presets:
                print(
                    f"{item['name']:<8} {item['default_runtime']:<9} {item['planners']!s:<9} "
                    f"{item['max_executors']!s:<10} {item['review_mode']!s:<10} {item['summary']}"
                )
            print(f"runtimes: {', '.join(presets[0]['supported_runtimes'])}" if presets else "")
        return 0
    if action == "init":
        if arguments.rollover_hooks and arguments.no_rollover_hooks:
            raise ProfileError("--rollover-hooks and --no-rollover-hooks are mutually exclusive")
        source_dir = arguments.profile_dir or arguments.profile_dir_pos
        if source_dir is None:
            raise ProfileError("profile init needs a source directory (positional DIR or --from)")
        if arguments.profile_dir and arguments.profile_dir_pos and arguments.profile_dir != arguments.profile_dir_pos:
            raise ProfileError("profile init got two different source directories (DIR and --from)")
        include_hooks: bool | None = None
        if arguments.no_rollover_hooks:
            include_hooks = False
        elif arguments.rollover_hooks:
            include_hooks = True
        result = init_profile(
            source_dir,
            home_dir=arguments.home_dir,
            apply=bool(arguments.apply) and not bool(arguments.dry_run),
            preset=arguments.preset,
            runtime=arguments.runtime,
            include_rollover_hooks=include_hooks,
            force=bool(arguments.force),
        )
        if arguments.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            mode = "APPLIED" if result["applied"] else "DRY-RUN"
            print(
                f"Profile init [{mode}] · source={result['profile_source']} · "
                f"planned={len(result['planned_actions'])} skipped={len(result['skipped_actions'])}"
            )
            _profile_install_summary(result)
            for item in result["planned_actions"]:
                reason = f" ({item['reason']})" if item.get("reason") else ""
                print(f"  [{item['action']:9s}] {item['kind']:14s} · {item['path']}{reason}")
        return 0
    if action == "sync":
        result = sync_profile(
            home_dir=arguments.home_dir,
            apply=bool(arguments.apply),
        )
        if arguments.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            mode = "APPLIED" if result["applied"] else "DRY-RUN"
            print(
                f"Profile sync [{mode}] · source={result['profile_source']} · "
                f"planned={len(result['planned_actions'])} skipped={len(result['skipped_actions'])}"
            )
            _profile_install_summary(result)
            for item in result["planned_actions"]:
                reason = f" ({item['reason']})" if item.get("reason") else ""
                print(f"  [{item['action']:9s}] {item['kind']:14s} · {item['path']}{reason}")
        return 0
    if action == "eject":
        result = eject_profile(arguments.home_dir)
        if arguments.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(
                f"Profile ejected · restored={len(result['restored'])} · "
                f"removed={len(result['removed'])} · verified={len(result['verified_hashes'])}"
            )
            for item in result["restored"]:
                print(f"  [restored ] {item['path']} ({item['sha256'][:12]})")
            for item in result["removed"]:
                print(f"  [removed  ] {item['path']} ({item['entry_type']})")
        return 0
    if action == "status":
        result = profile_status(home_dir=arguments.home_dir)
        if arguments.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            if not result["installed"]:
                print(f"Profile status [NOT_INSTALLED] · home={result['home_dir']}")
                return 0
            drift_label = "DRIFT_DETECTED" if result["drift_detected"] else "CLEAN"
            print(
                f"Profile status [{drift_label}] · source={result['profile_source']} · "
                f"managed={len(result['managed_paths'])} · backups_present={result['backups_present']}"
            )
            for item in result["managed_paths"]:
                print(f"  [{item['status']:7s}] {item['kind']:14s} · {item['path']}")
        return 0
    raise ProfileError(f"Unknown profile action: {action}")


def _quota(arguments: argparse.Namespace) -> int:
    from .quota import executor_provider, fetch_codexbar_quotas

    requested = getattr(arguments, "provider", None)
    provider = None
    if requested:
        provider = executor_provider(requested) or str(requested).strip().lower()
    quotas, error = fetch_codexbar_quotas(providers=[provider] if provider else None)
    rows = [quotas[name].to_dict() for name in sorted(quotas)]
    if arguments.json:
        print(json.dumps({"providers": rows, "error": error}, ensure_ascii=False))
    elif error:
        print(f"Quota unavailable: {error}", file=sys.stderr)
    else:
        def _pct(value: Any) -> str:
            return "n/a" if value is None else f"{value:.1f}%"

        print(f"{'provider':<14} | {'5h %':>7} | {'7d %':>7} | resets_at")
        for row in rows:
            resets = row["session_resets_at"] or row["weekly_resets_at"] or "n/a"
            print(
                f"{row['provider']:<14} | {_pct(row['session_pct']):>7} | "
                f"{_pct(row['weekly_pct']):>7} | {resets}"
            )
    return 1 if error else 0


class _LoopContractMismatch(ValueError):
    """A stored task row no longer matches the goal envelope task it would serve."""


class _LoopForeignGoalTask(_LoopContractMismatch):
    """The task is already linked to another goal; this loop never takes it over."""


def _ensure_loop_goal(machine: Any, envelope: Any, project: str) -> None:
    """Create the goals row a loop's tasks link to (and `goal stop` acts on) when it is missing."""
    if machine.get_goal(envelope.goal_id) is not None:
        return
    try:
        machine.create_goal(
            envelope.goal_id, getattr(envelope, "title", "") or envelope.goal_id, project=project,
            wave_branch=envelope.wave_branch, publish=False,
        )
    except ValueError:
        if machine.get_goal(envelope.goal_id) is None:  # not just another process creating it first
            raise


def _stored_wave_base(db_path: Path, repo_root: Path, wave_branch: str) -> str | None:
    """The wave's stored base, read without creating or migrating the database."""
    if not Path(db_path).is_file():
        return None
    with contextlib.closing(sqlite3.connect(
        f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=5.0,
    )) as conn:
        return load_wave_base(conn, repo_root, wave_branch)


def _stored_goal(db_path: Path, goal_id: str) -> dict[str, Any] | None:
    """The stored goals row, read without creating or migrating the database."""
    if not Path(db_path).is_file():
        return None
    with contextlib.closing(sqlite3.connect(
        f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=5.0,
    )) as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'goals'").fetchone():
            return None
        row = conn.execute("SELECT * FROM goals WHERE goal_id = ?", (goal_id,)).fetchone()
    return dict(row) if row is not None else None


_LOOP_POLL_SEC = 0.25
_LOOP_HEARTBEAT_SAMPLE_SEC = 2.0
_GOAL_VERIFIER_TIMEOUT_SEC = 600.0


def _headless_loop_argv(plan: Any, workdir: Path, *, restricted: bool = False) -> tuple[str, ...]:
    """Return a non-interactive argv for any harness so unattended workers never open a TUI."""
    argv = tuple(plan.argv)
    if not argv:
        return argv
    exe = os.path.basename(argv[0])
    if exe in ("gemini", "agy"):
        converted = build_unattended_harness_argv(
            exe, list(argv), workdir=str(workdir), restricted=restricted or "--sandbox" in argv,
        )
        converted_argv = tuple(
            "--prompt=" + tok.split("=", 1)[1] if tok.startswith("--prompt-interactive=") else tok
            for tok in converted if tok not in ("-i", "--prompt-interactive")
        )
        if "--output-format" not in converted_argv:
            # Structured output carries the token stats the spend cap needs.
            converted_argv = (converted_argv[0], "--output-format", "json", *converted_argv[1:])
        return converted_argv
    headless = tuple(build_headless_argv(replace(plan, argv=argv)))
    if exe == "claude" and "--output-format" not in headless:
        # JSON output carries total_cost_usd, which the spend cap needs.
        headless = (headless[0], "--output-format", "json", *headless[1:])
    if exe == "codex" and "--json" not in headless and len(headless) > 1 and headless[1] == "exec":
        # JSONL events include turn.completed usage.
        headless = (headless[0], "exec", "--json", *headless[2:])
    return headless


def _estimate_worker_cost_usd(stdout: str, *, model: str | None, prompt_text: str = "") -> Any:
    """The cost_usd figure of _worker_cost_report (None when the cost is unknown)."""
    return _worker_cost_report(stdout, model=model, prompt_text=prompt_text)[0]


def _worker_cost_report(stdout: str, *, model: str | None, prompt_text: str = "") -> tuple[Any, str]:
    """Return (cost_usd, cost_status) from a worker's structured output (loop_engine.harness_usage_cost).

    A declared cost_status is kept; a missing or null cost without positive token usage is
    (None, "unknown"). Nothing is estimated from prompt or output size.
    """
    return harness_usage_cost(stdout, model=model)


def _git_ok(cwd: Path, *args: str) -> bool:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=30.0,
    ).returncode == 0


def _worktree_fingerprint(worktree: Path) -> str:
    """HEAD plus porcelain status: changes whenever the worker edits or commits."""
    parts = []
    for args in (("rev-parse", "HEAD"), ("status", "--porcelain")):
        try:
            res = subprocess.run(
                ["git", "--no-optional-locks", "-C", str(worktree), *args], capture_output=True, text=True, timeout=5.0,
            )
            parts.append(res.stdout)
        except (OSError, subprocess.SubprocessError):
            parts.append("")
    return "\n".join(parts)


def _loop_reviewer_harness(current: str, cfg: Any, inspection: OverrideInspection, arguments: argparse.Namespace) -> str | None:
    """The reviewer the derived failover chain places last: an active reviewer override, else the resolved critic."""
    if (
        not getattr(arguments, "ignore_override", False)
        and inspection.load_state == "valid"
        and inspection.override is not None
        and inspection.override.reviewer
    ):
        return inspection.override.reviewer
    if not (current or "").strip():
        return None
    try:
        from .critic import resolve_critic_target
        return resolve_critic_target(current, custom_harnesses=cfg.harnesses)[0]
    except ValueError:
        return None


def _derived_failover_preview(envelope: Any, cfg: Any, arguments: argparse.Namespace) -> dict[str, list[str]]:
    """Read-only preview of the derived failover chain each task would get (no state is written)."""
    registry = build_registry(cfg.harnesses)
    inspection = _inspect_override_for(Path(envelope.repo_root), getattr(arguments, "config_path", None), cfg)
    governing = (
        inspection.override
        if inspection.load_state == "valid" and not getattr(arguments, "ignore_override", False)
        else None
    )
    preview: dict[str, list[str]] = {}
    for spec in envelope.tasks:
        start = (governing.executor if governing is not None and governing.executor else "") or ""
        if not start:
            explicit = str(spec.executor or "").strip()
            start = "" if explicit.lower() in ("", "auto") else explicit
        preview[spec.task_id] = list(derive_failover_chain(
            start, reviewer_harness=_loop_reviewer_harness(start, cfg, inspection, arguments), registry=registry,
        ))
    return preview


def _resolve_failover_chain(
    current_executor: str, cfg: Any, override_inspection: Any, arguments: argparse.Namespace, *,
    registry: Mapping[str, Any], mode: str | None = None,
) -> tuple[str, tuple[str, ...]]:
    """The ONE failover chain rule: (mode, chain) for `current_executor`.

    A configured chain keeps its order and drops uninstalled names ("config"); an unset chain is
    derived with the resolved reviewer placed last ("derived"). `mode` pins the rule when the
    caller already decided it (the loop does); otherwise the configuration decides.
    """
    chosen = mode or ("config" if cfg.default_failover_executors else "derived")
    if chosen == "config":
        return "config", tuple(derive_failover_chain(
            current_executor, configured_chain=cfg.default_failover_executors, registry=registry,
        ))
    return "derived", tuple(derive_failover_chain(
        current_executor,
        reviewer_harness=_loop_reviewer_harness(current_executor, cfg, override_inspection, arguments),
        registry=registry,
    ))


def _select_run_failover_replacement(
    current_executor: str, active_cooldowns: Mapping[str, Any], cfg: Any, override_inspection: Any,
    arguments: argparse.Namespace, *, registry: Mapping[str, Any], tried_executors: Sequence[str] = (),
    problem: Callable[[str], str | None] = lambda _name: None, refusals: list[str] | None = None,
) -> tuple[str | None, str]:
    """(next healthy executor or None, chain mode) for a pre-launch skip or a post-exit switch.

    Candidates `problem` refuses are skipped; when that leaves none, the reason lands in `refusals`.
    """
    mode, chain = _resolve_failover_chain(
        current_executor, cfg, override_inspection, arguments, registry=registry,
    )
    next_exec, policy_blocked = select_policy_permitted(
        chain,
        lambda remaining: select_healthy_failover(
            current_executor, remaining, tried_executors=tried_executors,
            cooling_down=tuple(active_cooldowns), custom=cfg.harnesses, registry=registry,
        ),
        problem,
        custom_harnesses=cfg.harnesses,
    )
    if policy_blocked is not None and refusals is not None:
        refusals.append(policy_blocked)
    return next_exec, mode


def _build_loop_callbacks(
    machine: Any, envelope: Any, arguments: argparse.Namespace, *, failover_mode: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Build the worker, verify, critic, and merge callbacks for run_unattended_loop.

    `run_id` is the run these callbacks serve: its own stop halts the live worker, never the
    state of another run of the same goal. Without it the goal's newest run is used.

    Each callback works on the task's own worktree and branch. The merge callback
    only ever targets the envelope's wave/* branch, never main or master.

    The goal gate callbacks (pre-launch probe, final verification) only run for a goal that declares
    [[checks]] or a result.

    Also returns the failover options for run_unattended_loop: the cooldown store path and
    TTL, the harness registry, the failover chain rule, and the per-task executor resolver
    that applies an active executor override (a quota failover lifts it for the replacement).
    """
    cfg = load_config(getattr(arguments, "config_path", None))
    registry = build_registry(cfg.harnesses)
    repo_root = resolve_repo_root(Path(envelope.repo_root))
    configured_chain = tuple(cfg.default_failover_executors or ())
    if failover_mode is not None:
        effective_mode = failover_mode
    elif getattr(arguments, "failover", None) is not None:
        effective_mode = "cli"
    elif getattr(envelope, "failover_executors", ()):
        effective_mode = (
            "config" if configured_chain and tuple(envelope.failover_executors) == configured_chain else "goal"
        )
    else:
        effective_mode = "derived"
    # Finding D: a bad override file is named once on stderr before any worker launches.
    override_inspection = _inspect_override_for(repo_root, getattr(arguments, "config_path", None), cfg)
    _warn_bad_override(override_inspection, arguments)
    project = envelope.project or repo_root.name
    base_prompts: dict[str, str] = {}
    # (harness, model) each loop worker was actually launched with; the review's author
    # identity comes from here so launch and review always agree.
    loop_authors: dict[str, tuple[str, str]] = {}

    def _launch_author(executor: str, model: str | None = None) -> tuple[str, str]:
        """The (harness, model) a loop worker for this executor launches with."""
        author_adapter = get_adapter(executor, custom_harnesses=cfg.harnesses)
        sends = getattr(author_adapter, "sends_model", True)  # duck-typed adapters predate the property
        return author_adapter.kind, ((model or author_adapter.default_model) if sends else "auto")
    resolved_auto: dict[str, str] = {}

    def _goal_policies(envelope_field: str, column: str) -> list[Any]:
        """Every policy in force: the parsed goal.toml's, and the stored goal's (read live)."""
        goal_key = str(getattr(envelope, "goal_id", "") or "")
        stored_goal = (machine.get_goal(goal_key) if goal_key else None) or {}
        return [
            policy for policy in (getattr(envelope, envelope_field, None), stored_goal.get(column))
            if policy is not None
        ]

    def _executor_problem(executor: str, model: str | None, model_sent: bool) -> str | None:
        for policy in _goal_policies("executor_policy", "allowed_executors_json"):
            problem = check_goal_executor_policy(
                policy, executor, model, model_sent=model_sent, custom_harnesses=cfg.harnesses,
            )
            if problem is not None:
                return problem
        return None

    loop_started = time.monotonic()
    worktree_baseline = tuple(getattr(envelope, "worktree_hook_baseline", ()) or ())

    def _set_state(row: Any, target: str, source: str, reason: str) -> Any:
        try:
            return _ensure_transition_ready(machine, row, target, source=source)
        except Exception:
            return machine.get_task(row.project, row.task_id) or row

    def _resolve_executor(spec: Any) -> str:
        if spec.executor not in (None, "", "auto"):
            return str(spec.executor)
        if spec.task_id not in resolved_auto:
            lanes = next(filter(None, (
                goal_policy_lanes(policy, custom_harnesses=cfg.harnesses)
                for policy in _goal_policies("executor_policy", "allowed_executors_json")
            )), None)
            try:
                rec = suggest_route(
                    machine.connection, project=project, tier=spec.tier, config=cfg,
                    packet_text=spec.goal, repo_root=repo_root, candidate_lanes=lanes,
                )
                resolved_auto[spec.task_id] = str(rec.recommended)
            except Exception:
                # A router failure never names an executor the goal does not list.
                resolved_auto[spec.task_id] = lanes[0] if lanes else cfg.default_executor
        return resolved_auto[spec.task_id]

    def _wave_tip() -> str | None:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet",
             f"refs/heads/{envelope.wave_branch}^{{commit}}"],
            capture_output=True, text=True, timeout=30.0,
        )
        return res.stdout.strip() or None if res.returncode == 0 else None

    def _check_contract(row: Any, spec: Any) -> None:
        """Fail closed when a stored row differs from the envelope task it would serve."""
        problems: list[str] = []
        try:
            if Path(row.repo_root).resolve() != repo_root.resolve():
                problems.append(f"repo_root {row.repo_root!r} != {str(repo_root)!r}")
        except OSError:
            problems.append("repo_root unresolvable")
        if (row.goal or "").strip() != (spec.goal or "").strip():
            problems.append("goal differs")
        if tuple(sorted(row.allowed_paths)) != tuple(sorted(spec.allowed_paths)):
            problems.append("allowed_paths differ")
        if (row.acceptance_cmd or "").strip() != (spec.acceptance_cmd or "").strip():
            problems.append("acceptance_cmd differs")
        if row.tier != spec.tier:
            problems.append(f"tier {row.tier} != {spec.tier}")
        stored_base = (row.base_sha or "").strip()
        wave_tip = _wave_tip()
        on_wave_lineage = bool(
            wave_tip and stored_base
            and _git_ok(repo_root, "merge-base", "--is-ancestor", envelope.base_sha, stored_base)
            and _git_ok(repo_root, "merge-base", "--is-ancestor", stored_base, wave_tip)
        )
        if not stored_base:
            problems.append("base_sha missing")
        elif stored_base != envelope.base_sha and stored_base != wave_tip and not on_wave_lineage:
            # Only the envelope base, the wave tip, or an earlier wave commit is trusted: an arbitrary
            # descendant of the envelope base could hide unrelated changes from verification.
            problems.append(
                f"base_sha {stored_base[:12]} is neither the envelope base {envelope.base_sha[:12]} "
                f"nor the current {envelope.wave_branch} tip"
            )
        if problems:
            raise _LoopContractMismatch("; ".join(problems))

    def _sync_with_wave(spec: Any, worktree: Path) -> str | None:
        """Bring an existing dependent worktree up to the wave tip so it sees prerequisite commits.

        Returns the wave tip the worktree now contains, or None when the task has no dependencies.
        """
        tip = _wave_tip() if spec.depends_on else None
        if tip is None:
            return None
        if _git_ok(worktree, "merge-base", "--is-ancestor", tip, "HEAD"):
            return tip
        merged = subprocess.run(
            ["git", "-C", str(worktree), "-c", "user.name=pitloop-loop",
             "-c", "user.email=loop@pitloop.invalid", "merge", "--no-edit", tip],
            capture_output=True, text=True, timeout=60.0,
        )
        if merged.returncode != 0:
            subprocess.run(["git", "-C", str(worktree), "merge", "--abort"], capture_output=True, timeout=30.0)
            raise _LoopContractMismatch(f"cannot merge wave tip {tip[:12]} into {spec.task_id}: {merged.stderr.strip()[-200:]}")
        return tip

    def _local_refs() -> dict[str, str]:
        # Every local non-remote ref ("refs/heads/" is never a real packet ref).
        return snapshot_non_packet_refs(repo_root, "")

    goal_id = str(getattr(envelope, "goal_id", "") or "")

    def _planner_rulings(spec: Any) -> str:
        """The answers this task already has, in exactly this repository, goal and wave."""
        return format_planner_rulings(load_planner_rulings(
            machine.connection, project=project, repo_root=repo_root, goal_id=goal_id,
            wave_branch=envelope.wave_branch, task_id=spec.task_id,
        ))

    def _linked_to_this_goal(spec: Any) -> bool:
        """False when unlinked; raises when another goal owns the task."""
        link = machine.connection.execute(
            "SELECT goal_id FROM task_goals WHERE project = ? AND task_id = ?", (project, spec.task_id),
        ).fetchone()
        if link is not None and link[0] != goal_id:
            raise _LoopForeignGoalTask(
                f"task {spec.task_id} is already linked to goal {link[0]}, not {goal_id}; use a new task ID"
            )
        return link is not None

    def _cut_or_reuse(spec: Any, executor: str) -> Any:
        """The task's row and worktree, linked to this loop's goal on creation and on reuse."""
        if not goal_id:
            return _cut_or_reuse_worktree(spec, executor)
        linked = _linked_to_this_goal(spec)
        row = _cut_or_reuse_worktree(spec, executor)
        if not linked:
            _ensure_loop_goal(machine, envelope, project)
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            # Not machine.link_task_to_goal: that overwrites a link another goal made since the check.
            with machine.connection:
                machine.connection.execute(
                    "INSERT INTO task_goals (project, task_id, goal_id) VALUES (?, ?, ?) "
                    "ON CONFLICT(project, task_id) DO NOTHING", (project, spec.task_id, goal_id),
                )
                machine.connection.execute(
                    "UPDATE goals SET updated_at = ? WHERE goal_id = ?", (now_iso, goal_id),
                )
            _linked_to_this_goal(spec)
        return row

    def _cut_or_reuse_worktree(spec: Any, executor: str) -> Any:
        row = machine.get_task(project, spec.task_id)
        if row is not None:
            _check_contract(row, spec)
            if row.worktree and Path(row.worktree).is_dir():
                refs_before = _local_refs()
                synced_tip = _sync_with_wave(spec, Path(row.worktree))
                # Merging the wave tip moved this task's branch: the loop made that change.
                _authorize_orchestrated_refs(
                    machine, project, refs_before, _local_refs(),
                    only=f"refs/heads/{str(row.branch).removeprefix('refs/heads/')}",
                )
                if synced_tip and row.base_sha != synced_tip:
                    # Verification scopes the diff to base_sha; move it so prerequisite files are not
                    # reported as this task's scope violations.
                    row = machine.update_task_contract(
                        row.project, row.task_id, base_ref=synced_tip, base_sha=synced_tip,
                        source="loop:wave-sync", audit_note=f"base moved to {envelope.wave_branch} tip {synced_tip[:12]}",
                    )
                return row
        adapter = get_adapter(executor, custom_harnesses=cfg.harnesses)
        tip = _wave_tip() if spec.depends_on else None
        cut_base = tip or envelope.base_sha
        refs_before = _local_refs()
        worktree_path, branch, base_sha = create_worktree(repo_root, spec.task_id, base_ref=cut_base)
        # Only the new sibling task branch is the loop's own change.
        _authorize_orchestrated_refs(machine, project, refs_before, _local_refs(), only=f"refs/heads/{branch}")
        contract = build_contract(
            task_id=spec.task_id,
            project=project,
            repo_root=str(repo_root),
            goal=spec.goal,
            base_ref=cut_base,
            base_sha=base_sha,
            branch=branch,
            worktree=str(worktree_path),
            acceptance_cmd=spec.acceptance_cmd,
            allowed_paths=tuple(spec.allowed_paths),
            tier=spec.tier,
            executor=adapter.kind,
            model=adapter.default_model,
            custom_harnesses=cfg.harnesses,
        )
        save_contract(contract, worktree_path.parent / f"{spec.task_id}.ocx.json")
        prompt_path = worktree_path.parent / f"{spec.task_id}.prompt.md"
        write_prompt_file(contract, prompt_path)
        base_prompts[spec.task_id] = middleware.strip_auto_context(prompt_path.read_text(encoding="utf-8"))
        ensure_worktree_trusted(repo_root, worktree_path)
        if row is None:
            row = machine.create_task(contract, publish=False, custom_harnesses=cfg.harnesses)
            _persist_planner_owner(machine, row.project, row.task_id)
        return row

    def _git_tree_hash(worktree: str) -> str | None:
        res = subprocess.run(
            ["git", "-C", worktree, "rev-parse", "HEAD^{tree}"],
            capture_output=True, text=True, timeout=30.0,
        )
        return res.stdout.strip() or None if res.returncode == 0 else None

    def _loop_stop_reason() -> str | None:
        """A stop of this run (`loop stop`) or of its goal (`goal stop`), polled while a worker runs."""
        where, key = ("run_id = ?", run_id) if run_id else (
            "goal_id = ? ORDER BY started_at DESC, run_id DESC LIMIT 1", envelope.goal_id,
        )
        try:
            row = machine.connection.execute(
                f"SELECT status, stop_reason FROM loop_runs WHERE {where}", (key,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is not None and row[0] != "running":
            return f"{row[0]}:{row[1] or 'stopped'}"
        control = goal_control_problem(machine.connection, envelope.goal_id)
        # One failed read never kills a live worker: the engine's own guard refuses the next step.
        return f"{control[0]}: {control[1]}" if control is not None and control[0] == "goal_stopped" else None

    def _supervise(proc: Any, out_stream: Any, err_stream: Any, worktree: Path) -> dict[str, Any]:
        """Poll the worker in short intervals; stop it on loop stop, wall clock, or watchdog."""
        started = time.monotonic()
        last_heartbeat = started
        next_sample = started
        last_sizes: tuple[int, int] = (-1, -1)
        last_fingerprint: str | None = None
        wall_deadline = loop_started + float(envelope.wall_clock_sec)
        watchdog = float(envelope.worker_watchdog_sec or 0.0)
        verdict: dict[str, Any] = {}
        while True:
            code = proc.poll()
            if code is not None:
                verdict["exit_code"] = code
                break
            now = time.monotonic()
            sizes = (os.fstat(out_stream.fileno()).st_size, os.fstat(err_stream.fileno()).st_size)
            if sizes != last_sizes:
                last_sizes, last_heartbeat = sizes, now
            if now >= next_sample:
                fingerprint = _worktree_fingerprint(worktree)
                if fingerprint != last_fingerprint:
                    last_fingerprint, last_heartbeat = fingerprint, now
                next_sample = now + _LOOP_HEARTBEAT_SAMPLE_SEC
            stop_reason = _loop_stop_reason()
            if stop_reason is not None:
                verdict = {"exit_code": 130, "note": f"loop_stop_requested: {stop_reason}"}
            elif now >= wall_deadline:
                verdict = {"exit_code": 124, "note": "wall_clock_cap: loop wall-clock limit reached while worker ran"}
            elif watchdog > 0 and now - last_heartbeat > watchdog:
                verdict = {
                    "exit_code": 124, "stalled": True,
                    "note": f"watchdog_timeout: worker silent for {now - last_heartbeat:.1f}s (limit {watchdog:g}s)",
                }
            if verdict:
                terminate_process_group(proc)
                break
            time.sleep(_LOOP_POLL_SEC)
        verdict["last_heartbeat_epoch"] = time.time() - (time.monotonic() - last_heartbeat)
        return verdict

    def _resolve_worker_target(spec: Any, *, failover_reason: str | None = None) -> tuple[str, str | None, Any]:
        """(executor, pinned model, decision): an active executor override governs, a quota failover lifts it."""
        base_executor = _resolve_executor(spec)
        decision = resolve_role_override(
            "executor",
            requested_harness=base_executor,
            override=override_inspection.override,
            override_state=override_inspection.load_state,
            override_detail=override_inspection.detail,
            ignore_override=bool(getattr(arguments, "ignore_override", False)),
            failover_reason=failover_reason,
            registry=registry,
        )
        if decision.override_applied or decision.quota_failover_allowed:
            return str(decision.harness or base_executor), decision.model, decision
        # Nothing governs: the executor and its default model stay exactly as the task names them.
        return base_executor, None, decision

    # The complete initial decision per task (harness, model, notice). The loop engine rewrites
    # spec.executor to the harness, so the launch must reuse this instead of resolving a bare name again.
    initial_targets: dict[str, tuple[str, str | None, Any]] = {}

    def resolve_executor_fn(spec: Any) -> str:
        target = _resolve_worker_target(spec)
        initial_targets[spec.task_id] = target
        _emit_override_report(target[2], problem_reported=True)  # the enforcement notice, once
        return target[0]

    def policy_check_fn(spec: Any, failover_reason: str | None = None) -> str | None:
        """Why the goal refuses the (executor, model) a worker for this task would launch with."""
        if not _goal_policies("executor_policy", "allowed_executors_json"):
            return None
        initial = initial_targets.get(spec.task_id)
        if failover_reason is None and initial is not None and str(spec.executor) == initial[0]:
            executor, resolved_model = initial[0], initial[1]
        else:
            executor, resolved_model, _decision = _resolve_worker_target(spec, failover_reason=failover_reason)
        adapter = get_adapter(executor, custom_harnesses=cfg.harnesses)
        restricted = bool(getattr(arguments, "restricted", False) or re.search(
            r"(?im)^\s*CAPABILITIES:\s*restricted\b", str(spec.goal or ""),
        ))
        sends_for = getattr(adapter, "sends_model_for", None)
        return _executor_problem(
            adapter.kind, resolved_model or adapter.default_model,
            sends_for(restricted=restricted) if sends_for else getattr(adapter, "sends_model", True),
        )

    def worker_fn(
        spec: Any, round_num: int, feedback: str | None, *, failover_reason: str | None = None,
    ) -> dict[str, Any]:
        initial = initial_targets.get(spec.task_id)
        if failover_reason is None and initial is not None and str(spec.executor) == initial[0]:
            # Initial launch and ordinary fix rounds keep the initial model; its notice was already shown.
            executor, resolved_model, _override_decision = initial
        else:
            # A quota failover (or a task that was never resolved up front) resolves afresh and
            # never carries the original model over to the replacement harness.
            executor, resolved_model, override_decision = _resolve_worker_target(
                spec, failover_reason=failover_reason,
            )
            _emit_override_report(override_decision, problem_reported=True)
        try:
            row = _cut_or_reuse(spec, executor)
        except _LoopContractMismatch as error:
            # Another goal's task keeps its state: this loop does not own it.
            foreign = isinstance(error, _LoopForeignGoalTask)
            existing = None if foreign else machine.get_task(project, spec.task_id)
            if existing is not None:
                try:
                    machine.transition_task(
                        existing.project, existing.task_id, "needs_you",
                        source="loop:contract", reason=f"contract_mismatch: {error}"[:300],
                    )
                except Exception:
                    pass
            return {
                "exit_code": 1, "stdout": "", "stderr": f"contract_mismatch: {error}",
                "tree_hash": None, "executor": executor, "cost_usd": 0.0, "cost_status": "zero_fixture",
            }
        except Exception as error:  # a worker setup failure is a retryable crash, not a loop abort
            return {
                "exit_code": 1, "stdout": "",
                "stderr": f"worker_setup_error: {type(error).__name__}: {error}",
                "tree_hash": None, "executor": executor, "cost_usd": 0.0, "cost_status": "zero_fixture",
            }
        captured: dict[str, Any] = {}
        try:
            worktree = Path(row.worktree or default_worktree_path(repo_root, spec.task_id))
            # The worktree is now cut, provisioned (worktree.toml), and synced with the wave:
            # check its hook files against the pinned baseline BEFORE any worker process exists.
            drift = worktree_hook_drift(worktree, worktree_baseline)
            if drift:
                return {
                    "exit_code": 1, "stdout": "",
                    "stderr": f"hook_set_changed: {spec.task_id} worktree {drift[0]} differs from the base",
                    "tree_hash": None, "executor": executor, "cost_usd": 0.0, "cost_status": "zero_fixture",
                    "hook_set_changed": f"{spec.task_id}:{drift[0]}",
                }
            stopped = goal_stop_problem(machine.connection, row.project, row.task_id)
            if stopped is not None:
                # CP04: a stopped goal launches no loop worker (the loop's own stop is separate).
                return {
                    "exit_code": 1, "stdout": "", "stderr": f"{stopped[0]}: {stopped[1]}",
                    "tree_hash": None, "executor": executor, "cost_usd": 0.0, "cost_status": "zero_fixture",
                    "goal_stopped": True,
                }
            row = _set_state(row, "running", "loop:worker", f"worker round {round_num}")
            prompt_path = worktree.parent / f"{spec.task_id}.prompt.md"
            if spec.task_id not in base_prompts:
                # A reused prompt (e.g. one 'pitloop cut' rendered) may carry a managed
                # auto-context block; loop prompts carry none, whatever PITLOOP_AUTO_MW says.
                base_prompts[spec.task_id] = middleware.strip_auto_context(
                    prompt_path.read_text(encoding="utf-8") if prompt_path.is_file() else spec.goal
                )
            prompt_text = base_prompts[spec.task_id].rstrip() + "\n"
            rulings = _planner_rulings(spec)
            if rulings and rulings not in (feedback or ""):  # the engine's feedback already carries them
                prompt_text += f"\n## Planner rulings\n{rulings}\n"
            if feedback:
                prompt_text += f"\n## Feedback for round {round_num}\n{feedback.strip()}\n"
            prompt_path.write_text(prompt_text, encoding="utf-8")

            adapter = get_adapter(executor, custom_harnesses=cfg.harnesses)
            contract = build_contract(
                task_id=row.task_id,
                project=row.project,
                repo_root=row.repo_root,
                goal=row.goal,
                base_ref=row.base_ref,
                base_sha=row.base_sha,
                branch=row.branch,
                worktree=str(worktree),
                acceptance_cmd=row.acceptance_cmd,
                allowed_paths=row.allowed_paths,
                tier=row.tier,
                executor=adapter.kind,
                model=resolved_model or adapter.default_model,
                custom_harnesses=cfg.harnesses,
            )
            loop_restricted = bool(getattr(arguments, "restricted", False) or re.search(
                r"(?im)^\s*CAPABILITIES:\s*restricted\b", prompt_text,
            ))
            plan = adapter.build_launch_plan(
                contract,
                prompt_text=prompt_text,
                prompt_path=prompt_path,
                db_path=arguments.db,
                state_path=arguments.state_out,
                attempt_id=_attempt_value(row),
                restricted=loop_restricted,
                **_executor_browser_kwargs(adapter, cfg, row.project),
            )
            plan = replace(plan, argv=_headless_loop_argv(plan, worktree, restricted=loop_restricted))
            sends_for = getattr(adapter, "sends_model_for", None)
            problem = _executor_problem(
                plan.executor, plan.model,
                sends_for(restricted=loop_restricted) if sends_for else getattr(adapter, "sends_model", True),
            )
            if problem is not None:
                # The final check on the exact launch plan: no process, a typed refusal, no retry.
                row = _set_state(row, "needs_you", "loop:policy", f"executor_policy_violation: {problem}"[:300])
                return {
                    "exit_code": 1, "stdout": "", "stderr": "", "tree_hash": None, "executor": executor,
                    "cost_usd": 0.0, "cost_status": "zero_fixture", "executor_policy_violation": problem,
                }
            loop_authors[spec.task_id] = (
                plan.executor, plan.model if getattr(adapter, "sends_model", True) else "auto",
            )

            def _capturing_popen(argv: Any, **kwargs: Any) -> Any:
                captured["out"], captured["err"] = tempfile.TemporaryFile(), tempfile.TemporaryFile()
                kwargs.setdefault("stdin", subprocess.DEVNULL)
                kwargs["start_new_session"] = True
                captured["proc"] = subprocess.Popen(
                    argv, stdout=captured["out"], stderr=captured["err"], **kwargs,
                )
                return captured["proc"]

            launch_snapshot = _ensure_launch_ref_snapshot(row, worktree)
            turn_refs_before = _local_refs()
            author_harness, author_model = loop_authors[spec.task_id]
            record_task_author(
                machine.connection, run_id=run_id or "", project=project, repo_root=repo_root, goal_id=goal_id,
                wave_branch=envelope.wave_branch, task_id=spec.task_id, round_num=round_num,
                harness=author_harness, model=author_model, custom=cfg.harnesses,
            )
            # wait=False: the backend returns right after spawn, so supervision below stays bounded.
            handle = SubprocessBackend(popen=_capturing_popen).launch(plan, task_id=spec.task_id, wait=False)
            proc = captured.get("proc")
            note = ""
            extra: dict[str, Any] = {}
            if proc is not None:
                try:
                    verdict = _supervise(proc, captured["out"], captured["err"], worktree)
                except BaseException:
                    # The worker runs in its own session, so Ctrl-C would not reach it; stop it here.
                    terminate_process_group(proc)
                    raise
                exit_code = verdict.pop("exit_code")
                note = verdict.pop("note", "")
                extra = verdict
            else:
                exit_code = handle.exit_code
            # The worker turn has ended: judge its refs before the loop moves wave or sibling branches.
            ref_problem = _finish_turn_ref_check(row, worktree, require_snapshot=launch_snapshot is not None)
            if ref_problem:
                exit_code = exit_code if exit_code not in (0, None) else 1
                note = (note + "\n" if note else "") + f"ref_snapshot_violation: {ref_problem}"[:2000]
            else:
                # A clean turn moved only its own packet branch; sibling baselines accept that move.
                _authorize_orchestrated_refs(
                    machine, project, turn_refs_before, _local_refs(),
                    only=f"refs/heads/{str(row.branch).removeprefix('refs/heads/')}",
                )
            texts = []
            for key in ("out", "err"):
                stream = captured.get(key)
                if stream is None:
                    texts.append("")
                    continue
                stream.seek(0)
                texts.append(stream.read().decode("utf-8", errors="replace"))
            stdout_full = texts[0]
            stderr_text = (texts[1][-20000:] + ("\n" if texts[1] and note else "") + note).strip()
            worker_cost, worker_cost_status = _worker_cost_report(
                stdout_full, model=plan.model, prompt_text=prompt_text,
            )
            return {
                "exit_code": exit_code,
                "stdout": stdout_full[-20000:],
                "stderr": stderr_text,
                "tree_hash": _git_tree_hash(str(worktree)),
                "executor": adapter.kind,
                "cost_usd": worker_cost,
                "cost_status": worker_cost_status,
                "pid": getattr(proc, "pid", None),
                **extra,
            }
        except Exception as error:  # a worker setup failure is a retryable crash, not a loop abort
            # A launched worker may already have spent: only a worker that never started is $0.
            launched = captured.get("proc") is not None
            return {
                "exit_code": 1,
                "stdout": "",
                "stderr": f"worker_setup_error: {type(error).__name__}: {error}",
                "tree_hash": None,
                "executor": executor,
                "cost_usd": None if launched else 0.0,
                "cost_status": "unknown" if launched else "zero_fixture",
            }
        finally:
            for key in ("out", "err"):
                if captured.get(key) is not None:
                    captured[key].close()

    worker_fn.records_task_authors = True  # type: ignore[attr-defined]  # the engine must not log twice

    _loop_extras = {
        "hook_set_hash": str(getattr(envelope, "hook_set_hash", "") or ""),
        "isolation": str(getattr(envelope, "isolation", "") or ""),
    }

    def _loop_policy(row: Any, config: Any = None) -> Any:
        """The loop binds evidence to the stored contract plus its envelope (hooks, isolation)."""
        return resolve_contract_policy(
            row, config if config is not None else cfg,
            hook_set_hash=str(getattr(envelope, "hook_set_hash", "") or ""),
            isolation=str(getattr(envelope, "isolation", "") or ""),
        )

    def _loop_fingerprint(row: Any, config: Any = None) -> str:
        return _loop_policy(row, config).fingerprint()

    def _persist_failure(row: Any, stage: str, error: BaseException) -> str:
        detail = f"{stage} state persistence failed: {type(error).__name__}: {error}"
        record_diagnostic(
            "loop_persistence_failed", detail, command="loop", project=row.project, task_id=row.task_id,
        )
        return detail

    def verify_fn(spec: Any) -> dict[str, Any]:
        stored = machine.get_task(project, spec.task_id)
        if stored is None:
            return {"passed": False, "summary": "task row missing", "checks": []}
        stored = _set_state(stored, "verifying", "loop:verify", "loop verification")
        # Identity comes from the stored contract; the envelope never masks a stored edit.
        policy = _loop_policy(stored)
        contract_fp = policy.fingerprint()
        attempt_id = int(stored.attempt_id or 1)
        try:
            plan = build_gate_execution_plan(cfg, stored)
            report = run_verification(
                stored, attempt_id=attempt_id, contract_fingerprint=contract_fp, contract_policy=policy,
                **plan.verification_kwargs(),
            )
        except Exception as error:
            return {
                "passed": False,
                "summary": f"verification error: {type(error).__name__}",
                "error_text": f"{type(error).__name__}: {error}",
                "checks": [],
                "test_integrity_failed": False,
            }
        verification_id = save_verification(machine.connection, report, pending=True)
        machine.connection.commit()
        evidence = ("verifications", "verification_id", verification_id)
        passed = bool(report.passed)
        summary = f"{sum(1 for c in report.checks if c.passed)}/{len(report.checks)} checks passed"
        error_text = None
        if passed and report.head_sha == report.base_sha:
            passed = False
            summary = "worker produced no commits"
            error_text = "worker produced no commits past base_sha; commit the change on the task branch"
        if passed:
            if not should_run_critic(stored.tier)[0]:
                decision = _prospective_admission(machine, stored, cfg, report.head_sha, contract_fp, evidence)
                target, source, reason = (
                    ("ready_to_merge", "loop:verify:tier1", "Stage 1 checks passed (Tier 1 skips AI critic)")
                    if decision.admitted else
                    ("verifying", "loop:verify:inadmissible",
                     f"Stage 1 passed but is not admissible [{decision.code}]: {decision.reason}"[:300])
                )
            else:
                target, source, reason = "verifying", "loop:verify:pass", "Stage 1 passed - ready for review"
        else:
            failed = ", ".join(c.name for c in report.checks if not c.passed) or summary
            target, source, reason = "failed", "loop:verify:fail", f"Stage 1 failed: {failed}"
            error_text = error_text or "; ".join(
                f"{c.name}: {c.summary}" for c in report.checks if not c.passed
            )
        try:
            _publish_gate_evidence(
                machine, stored, evidence=evidence,
                receipt_target=_default_receipt_path(stored, cfg), section="verify",
                section_payload={
                    "verification_id": verification_id, "base_sha": report.base_sha,
                    "head_sha": report.head_sha, "passed": report.passed,
                    "checks": [c.to_dict() for c in report.checks], "created_at": report.created_at,
                    "attempt_id": attempt_id, "contract_fingerprint": contract_fp,
                    "strict_checks": getattr(report, "strict_checks", None),
                    "relaxed_flags": getattr(report, "relaxed_flags", None), "source": "loop",
                    "runtime": LOOP_RUNTIME,
                },
                to_state=target, source=source, reason=reason, command="loop",
                contract_fp=contract_fp, config_path=getattr(arguments, "config_path", None),
                fingerprint_extras=_loop_extras,
            )
        except Exception as error:
            # Evidence the store or receipt did not accept never lets the loop move on.
            detail = _persist_failure(stored, "verify", error)
            passed = False
            summary = "evidence persistence failed"
            error_text = detail
        return {
            "passed": passed,
            "summary": summary,
            "error_text": error_text,
            "checks": [c.to_dict() for c in report.checks],
            # Typed: a deleted or skipped test parks the task at once instead of retrying.
            "test_integrity_failed": any(c.name == "test_integrity" and not c.passed for c in report.checks),
            "candidate_sha": report.head_sha,
            "attempt_id": attempt_id,
            "contract_fingerprint": contract_fp,
        }

    def critic_fn(spec: Any, round_num: int, candidate: Mapping[str, Any] | None = None) -> dict[str, Any]:
        # Early refusals run no model: their cost is a known $0, never an unknown figure.
        no_spend = {"cost_usd": 0.0, "cost_status": "zero_fixture"}
        stored = machine.get_task(project, spec.task_id)
        if stored is None:
            return {"verdict": "error", "summary": "task row missing", "findings": [], **no_spend}
        row = replace(stored, tier=spec.tier)  # envelope tier drives critic policy only
        needs_critic, note = should_run_critic(row.tier)
        if not needs_critic:
            return {"verdict": "approve", "summary": note, "findings": [], **no_spend}
        contract_fp = _loop_fingerprint(stored)
        attempt_id = int(stored.attempt_id or 1)
        if candidate is not None and (
            candidate.get("attempt_id") not in (None, attempt_id)
            or candidate.get("contract_fingerprint") not in (None, contract_fp)
        ):
            return {
                "verdict": "error", "summary": "contract or attempt changed after verification",
                "findings": [], **no_spend,
            }
        report = None
        review_started = False
        loop_claim: Any = None
        diff_text = frame_text = ""

        def _critic_cost() -> dict[str, Any]:
            """The critic's own metering (provider-reported first); never a text-length guess.

            The loop engine classifies the figure, so a negative or non-finite provider cost
            stops the run instead of being dropped.
            """
            if report is None and not review_started:
                return dict(no_spend)  # failed before any model call
            status = getattr(report, "cost_status", None) if report is not None else None
            if status is None:
                # The review ran but left no metered report: its spend is unknown.
                return {"cost_usd": None, "cost_status": "unknown"}
            return {"cost_usd": getattr(report, "cost_usd", None), "cost_status": status}

        try:
            # A failover may have switched vendor; the critic must be the opposite of the actual worker.
            # The author is exactly what the worker launched (harness and model, "auto" when
            # the harness never sends a model); a resumed run without a launch in this process
            # derives it the same way the worker launch does.
            author_harness, author_model = loop_authors.get(spec.task_id) or _launch_author(_resolve_executor(spec))
            review_task = replace(row, executor=author_harness, model=author_model)
            worktree = Path(row.worktree)
            base_sha, head_sha = resolve_task_diff_range(worktree, base_ref=row.base_ref, base_sha=row.base_sha)
            verified_sha = (candidate or {}).get("candidate_sha")
            if verified_sha and verified_sha != head_sha:
                # Review exactly the verified commit; a moved head must be re-verified first.
                return {
                    "verdict": "error",
                    "summary": f"head drift: verified {str(verified_sha)[:12]} but HEAD is {head_sha[:12]}",
                    "findings": [], **no_spend,
                }
            prior = list_critic_reviews(machine.connection, row.project, row.task_id)
            next_round = next_effective_round(prior, fallback_rounds=row.review_rounds)
            tier_cap = default_max_rounds_for_tier(row.tier)
            diff_meta: dict[str, Any] = {}
            diff_text = get_review_diff(
                worktree, base_sha, head_sha, context_lines=3, exclude_globs=list(DEFAULT_REVIEW_EXCLUDES),
                max_diff_chars=DEFAULT_MAX_DIFF_CHARS, metadata_out=diff_meta,
            )
            diff_rename_fields = _diff_rename_fields(diff_meta)
            changed = get_changed_files(worktree, base_sha, head_sha)
            excluded = match_excluded_paths(changed, list(DEFAULT_REVIEW_EXCLUDES))
            prompt_sidecar = worktree.parent / f"{row.task_id}.prompt.md"
            frame_text = prompt_sidecar.read_text(encoding="utf-8", errors="replace") if prompt_sidecar.is_file() else ""
            rulings = _planner_rulings(spec)
            if rulings:
                # First, because the critic prompt cuts a long specification at its end.
                frame_text = f"{rulings}\n\n{frame_text}"
            latest_v = get_latest_verification(machine.connection, row.project, row.task_id)
            v_summary = (
                f"Stage 1 verification passed={bool(latest_v['passed'])} "
                f"secrets={latest_v['secret_count']} scope_violations={latest_v['scope_violation_count']}"
                if latest_v is not None else ""
            )
            # The loop runs the same strict policy as CLI review and MCP pitloop_gate (no opt-outs).
            loop_strictness, _loop_opt_outs = resolve_review_policy(resolve_project_review_spec(cfg, row.project))
            # BL-68: resolve the reviewer first, check it, then run exactly that target.
            critic_options: dict[str, Any] = {}
            reviewer_policies = _goal_policies("reviewer_policy", "allowed_reviewers_json")
            if reviewer_policies:
                target, refusal = resolve_primary_critic_target(
                    review_task, reviewer=None, model=None, custom_harnesses=cfg.harnesses,
                    enforce_opposite_vendor=loop_strictness[1],
                )
                problem = f"no reviewer can be resolved: {refusal}" if target is None else next(filter(None, (
                    check_goal_reviewer_policy(
                        policy, target[0], target[1],
                        model_sent=harness_sends_model(target[0], role="critic", custom=cfg.harnesses),
                        custom_harnesses=cfg.harnesses,
                    )
                    for policy in reviewer_policies
                )), None)
                if problem is not None:
                    reason = f"executor_policy_violation: {problem}"
                    _set_state(row, "needs_you", "loop:policy", reason[:300])
                    return {
                        "verdict": "error", "summary": reason, "findings": [], **no_spend,
                        "executor_policy_violation": problem,
                    }
                critic_options["critic_target"] = target
            # CP04: the loop critic passes the same governed reviewer claim + consume boundary as
            # CLI review and the MCP gate, immediately before it can start: a goal stop committed
            # after the worker finished starts zero critic processes.
            try:
                loop_claim = _authorize_governed_reviewer(
                    machine, stored, cfg, claimed_by="loop:critic", contract_fp=contract_fp,
                )
            except GovernanceError as error:
                return {
                    "verdict": "error", "summary": f"critic launch refused [{error.code}]: {error.detail or error.code}",
                    "findings": [], **no_spend, "goal_stopped": error.code == "goal_stopped",
                }
            row = _set_state(row, "reviewing", "loop:review", "loop review")
            review_started = True
            report = run_critic_review(
                review_task,
                base_sha=base_sha,
                head_sha=head_sha,
                diff_text=diff_text,
                **diff_rename_fields,
                round_num=next_round,
                max_rounds=tier_cap,
                verification_summary=v_summary,
                frame_text=frame_text,
                custom_harnesses=cfg.harnesses,
                excluded_paths=excluded,
                exclude_globs=list(DEFAULT_REVIEW_EXCLUDES),
                changed_files=[p for p in changed if p not in excluded],
                require_coverage=loop_strictness[0],
                enforce_opposite_vendor=loop_strictness[1],
                mcp_allowlist=_effective_mcp_allowlist(cfg, row.project),
                attempt_id=attempt_id,
                contract_fingerprint=contract_fp,
                # Unattended: one critic process per review, metered before anything else runs.
                allow_model_fallback=False,
                fallback_cost_guard=lambda cost, status: attempt_cost_refusal(
                    cost, status, spend_cap_usd=float(envelope.spend_cap_usd),
                ),
                **critic_options,
            )
            _settle_critic_claim(machine, loop_claim, report, actor="loop:critic")
            # The review covers exactly the range the loop sent, bound to the identity captured above.
            report = replace(
                report, base_sha=base_sha, head_sha=head_sha, review_mode="full", prior_head_sha=None,
                attempt_id=attempt_id, contract_fingerprint=contract_fp,
            )
            review_id = save_critic_review(
                machine.connection, report, diff_chars=len(diff_text),
                product_files=len([p for p in changed if p not in excluded]),
                excluded_files=len(excluded), excluded_paths=excluded,
                attempt_id=attempt_id, contract_fingerprint=contract_fp, pending=True,
                strictness=loop_strictness,
            )
            machine.connection.commit()
            evidence = ("critic_reviews", "review_id", review_id)
            ask_items = [item for item in (*report.blockers, *report.notes) if item.action == "ask"]
            target_state, target_reason = next_state_from_critic(report, max_rounds=tier_cap, tier=row.tier)
            if ask_items:
                target_state, target_reason = "needs_you", f"critic needs a human answer: {ask_items[0].title}"[:300]
            if target_state == "ready_to_merge":
                decision = _prospective_admission(machine, stored, cfg, head_sha, contract_fp, evidence)
                if not decision.admitted:
                    target_state = "needs_you"
                    target_reason = f"Critic approved but admission refused [{decision.code}]: {decision.reason}"[:300]
            try:
                _publish_gate_evidence(
                    machine, stored, evidence=evidence,
                    receipt_target=_default_receipt_path(stored, cfg), section="review",
                    section_payload={
                        "review_id": review_id, "round_num": report.round_num, "reviewer": report.reviewer,
                        "model": report.model, "base_sha": base_sha, "head_sha": head_sha,
                        "verdict": report.verdict, "summary": report.summary,
                        "blocker_count": len(report.blockers), "note_count": len(report.notes),
                        "attempt_id": attempt_id, "contract_fingerprint": contract_fp, "source": "loop",
                        "runtime": LOOP_RUNTIME,
                        **diff_rename_fields,
                        **review_identity_payload(
                            report, author_executor=review_task.executor, author_model=review_task.model or None,
                            custom_harnesses=cfg.harnesses, enforce_opposite_vendor=loop_strictness[1],
                            require_coverage=loop_strictness[0],
                        ),
                        # Disclosure: loop worker prompts never carry automatic lessons.
                        "prompt_auto_context": middleware.loop_prompt_auto_context_disclosure(),
                    },
                    to_state=target_state, source=f"loop:review:{report.reviewer}", reason=target_reason,
                    command="loop",
                    contract_fp=contract_fp, config_path=getattr(arguments, "config_path", None),
                    fingerprint_extras=_loop_extras,
                    # An ask is counted from its review row alone, so an answer can give the round back.
                    review_rounds=(
                        row.review_rounds if report.verdict == "error" or ask_items
                        else max(row.review_rounds, report.round_num)
                    ),
                    last_review_lane=report.reviewer,
                )
            except Exception as error:
                # The verdict is kept, but an unpersisted state never counts as approval.
                detail = _persist_failure(row, "review", error)
                return {
                    "verdict": "error", "critic_verdict": report.verdict, "summary": detail,
                    "findings": [], **_critic_cost(),
                }
        except Exception as error:
            if loop_claim is not None and report is None:
                _settle_launch_claim(machine, loop_claim, "error", f"{type(error).__name__}: {error}",
                                     actor="loop:critic", confirm=False)
            # The review may have run (and spent) before failing: report its cost, or unknown.
            return {"verdict": "error", "summary": f"{type(error).__name__}: {error}", "findings": [], **_critic_cost()}
        findings = [item.to_dict() for item in (*report.blockers, *report.notes)]
        return {
            "verdict": report.verdict,
            "summary": report.summary,
            "findings": findings,
            "blockers": [item.to_dict() for item in report.blockers],
            "ask_findings": [item.to_dict() for item in ask_items],
            "review_id": review_id,
            **_critic_cost(),
            "candidate_sha": head_sha,
            "attempt_id": attempt_id,
            "contract_fingerprint": contract_fp,
        }

    def _loop_admission(spec: Any, cand_sha: str, captured: dict[str, Any]) -> Any:
        """Admission on the freshly stored contract and freshly loaded policy.

        Refuses when the stored contract no longer matches the envelope, or when the
        attempt, contract fingerprint, or waiver policy differ from the captured identity.
        """
        fresh = machine.get_task(project, spec.task_id)
        if fresh is None:
            return False, "task row missing"
        try:
            _check_contract(fresh, spec)
        except _LoopContractMismatch as error:
            return False, f"[contract_mismatch] stored contract no longer matches the envelope: {error}"
        try:
            cfg_now = load_config(getattr(arguments, "config_path", None))
            fp_now = _loop_fingerprint(fresh, cfg_now)
            tiers_now = tuple(sorted(allowed_waiver_tiers(cfg_now, fresh.project)))
        except Exception as error:
            return False, f"[policy_unreadable] policy unreadable at integration: {error}"
        if int(fresh.attempt_id or 1) != captured["attempt_id"] or fp_now != captured["contract_fingerprint"]:
            return False, "[contract_changed] contract or attempt changed after verification"
        if tiers_now != captured["waiver_tiers"]:
            return False, (
                f"[policy_changed] waiver policy changed after admission "
                f"(allowed tiers {list(captured['waiver_tiers'])} -> {list(tiers_now)})"
            )
        return admit_candidate(
            machine.connection, fresh, cand_sha, repo_root=repo_root,
            contract_fingerprint=fp_now, allow_human_waiver_tiers=tiers_now,
        )

    def merge_fn(
        spec: Any, wave_branch: str, candidate: Mapping[str, Any] | None = None, *, with_receipt: bool = False,
    ) -> tuple[bool, str] | tuple[bool, str, dict[str, Any]]:
        """Merge one task; with_receipt adds the commit facts the engine stores for a restart."""
        try:
            validate_wave_branch(wave_branch)
        except MergeQueueError as error:
            return False, f"refused non-wave target {wave_branch!r}: {error}"
        row = machine.get_task(project, spec.task_id)
        if row is None:
            return False, "task row missing"
        try:
            cand_sha = str((candidate or {}).get("candidate_sha") or "") or resolve_ref_sha(repo_root, row.branch)
            # The identity Stage 1 verified travels to the final pre-merge check unchanged.
            captured = {
                "attempt_id": int((candidate or {}).get("attempt_id") or row.attempt_id or 1),
                "contract_fingerprint": str((candidate or {}).get("contract_fingerprint") or _loop_fingerprint(row)),
                "waiver_tiers": tuple(sorted(allowed_waiver_tiers(cfg, row.project))),
            }
            decision = _loop_admission(spec, cand_sha, captured)
            if isinstance(decision, tuple):
                return False, f"admission refused {decision[1]}"
            if not decision.admitted:
                _admission_refused("loop:merge", row, decision)
                return False, f"admission refused [{decision.code}]: {decision.reason}"

            def _recheck(task_id: str, sha: str) -> Any:
                late = _loop_admission(spec, sha, captured)
                if not getattr(late, "admitted", False) and hasattr(late, "code"):
                    _admission_refused("loop:recheck", row, late)
                return late

            refs_before = _local_refs()
            wave_ref = f"refs/heads/{wave_branch}"

            def _non_wave_moves() -> list[str]:
                refs_now = _local_refs()
                return [
                    f"{name}: {refs_before.get(name) or '(none)'} -> {refs_now.get(name) or '(none)'}"
                    for name in sorted(set(refs_before) | set(refs_now))
                    if name != wave_ref and refs_before.get(name) != refs_now.get(name)
                ]

            merge_check_limit = _resolve_queue_check_timeout_sec(cfg, [row])

            def _ref_guarded_check_runner(cmd: str, wt: Path) -> subprocess.CompletedProcess[str]:
                """Run one integration check, then fail it if it moved HEAD or any non-wave local ref.

                A check that left HEAD off the wave branch (a new branch, a detached HEAD) gets
                HEAD re-attached to the wave branch first, so the merge queue's rollback rewinds
                the wave branch and never another branch. A failing result makes the queue roll
                the wave back, keep its accumulated checks, and record no wave_merge decision.
                """
                problems: list[str] = []
                try:
                    check = _run_guarded_check(cmd, wt, timeout_sec=merge_check_limit)
                finally:
                    # Also on a timeout or any other exception: the queue's rollback must rewind
                    # the wave branch, so HEAD goes back to it before the exception propagates.
                    try:
                        head = subprocess.run(
                            ["git", "-C", str(wt), "symbolic-ref", "-q", "HEAD"],
                            capture_output=True, text=True, timeout=30.0,
                        )
                        head_ref = head.stdout.strip() if head.returncode == 0 else ""
                        if head_ref != wave_ref:
                            reattach = subprocess.run(
                                ["git", "-C", str(wt), "symbolic-ref", "HEAD", wave_ref],
                                capture_output=True, text=True, timeout=30.0,
                            )
                            problems.append(
                                f"integration check moved HEAD off {wave_ref} (to {head_ref or 'a detached HEAD'})"
                                + ("" if reattach.returncode == 0 else f"; re-attaching failed: {reattach.stderr.strip()}")
                            )
                    except Exception as error:  # never mask the check's own exception
                        problems.append(f"cannot verify or re-attach HEAD to {wave_ref}: {error}")
                        record_diagnostic(
                            "ref_snapshot_violation", problems[-1][:500], command="loop:merge",
                            project=row.project, task_id=row.task_id,
                        )
                moved = _non_wave_moves()
                if moved:
                    problems.append("non-wave local ref(s) moved during integration: " + "; ".join(moved))
                if problems:
                    detail = "ref violation: " + "; ".join(problems)
                    record_diagnostic(
                        "ref_snapshot_violation", detail[:500], command="loop:merge",
                        project=row.project, task_id=row.task_id,
                    )
                    return subprocess.CompletedProcess(
                        args=cmd, returncode=1, stdout=check.stdout or "", stderr=detail,
                    )
                return check

            merge_succeeded = False
            moved: list[str] = []
            try:
                merge_report = run_wave_merge_queue(
                    repo_root,
                    wave_branch=wave_branch,
                    base_ref=envelope.base_sha,
                    task_candidates=[(row.task_id, cand_sha, row.acceptance_cmd)],
                    conn=machine.connection,
                    project=row.project,
                    admission_fn=_recheck,
                    check_runner=_ref_guarded_check_runner,
                )
                # Belt and suspenders: something outside the guarded checks (with no acceptance
                # command the queue runs none) may still have moved a non-wave ref.
                moved = _non_wave_moves()
                merge_succeeded = not moved
            finally:
                # Only the wave branch is the loop's own change, and only a clean merge or a
                # completed rollback is recorded: a rejected merge commit is never authorized.
                refs_now = _local_refs()
                rolled_back = refs_now.get(wave_ref) == (
                    refs_before.get(wave_ref) if wave_ref in refs_before else envelope.base_sha
                )
                if merge_succeeded or rolled_back:
                    _authorize_orchestrated_refs(machine, project, refs_before, refs_now, only=wave_ref)
            if moved:
                record_diagnostic(
                    "ref_snapshot_violation", "; ".join(moved)[:500], command="loop:merge",
                    project=row.project, task_id=row.task_id,
                )
                return False, "ref violation: non-wave local ref(s) moved during integration: " + "; ".join(moved)
        except Exception as error:
            return False, f"{type(error).__name__}: {error}"
        message = f"merged into {wave_branch} at {merge_report.final_sha[:12]}"
        if not with_receipt:
            return True, message
        return True, message, {
            "candidate_sha": cand_sha, "merge_commit_sha": merge_report.final_sha, "base_sha": merge_report.base_sha,
        }

    watched_hooks = tuple(getattr(envelope, "hook_paths", ()) or ())

    def _task_worktrees() -> list[tuple[str, Path]]:
        """The worktrees of the goal's tasks and of every goal repair that this wave ever accepted."""
        found: list[tuple[str, Path]] = []
        repairs = list_goal_repairs(
            machine.connection, project=project, repo_root=repo_root, goal_id=goal_id, wave_branch=envelope.wave_branch,
        )
        for task_id in (*(spec.task_id for spec in envelope.tasks), *(repair["repair_task_id"] for repair in repairs)):
            row = machine.get_task(project, task_id)
            path = Path(row.worktree) if row is not None and row.worktree else default_worktree_path(repo_root, task_id)
            if path.is_dir():
                found.append((task_id, path))
        return found

    def hook_hash_fn() -> str:
        """Re-hash the pinned hook set, and hold every task worktree's hook files to the base.

        Edits, deletions, creations, and unreadable files all change the result, in the
        repo-level set or inside any task worktree, so the loop stops before the next
        launch, retry, review, or merge.
        """
        for task_id, worktree in _task_worktrees():
            drift = worktree_hook_drift(worktree, worktree_baseline)
            if drift:
                return f"<worktree_hook_changed:{task_id}:{drift[0]}>"
        return compute_hook_set_hash(watched_hooks)

    # ONE chain rule: cli and goal chains run verbatim from the envelope (no chain function);
    # a config chain keeps its order but drops uninstalled names; an unset chain is derived.
    failover_chain_fn: Callable[[str], Sequence[str]] | None
    if effective_mode in ("cli", "goal"):
        failover_chain_fn = None
    else:
        def failover_chain_fn(current: str) -> Sequence[str]:
            return _resolve_failover_chain(
                current, cfg, override_inspection, arguments, registry=registry,
                mode="config" if effective_mode == "config" else "derived",
            )[1]

    def _possible_authors() -> list[tuple[str, str]]:
        """Every (harness, model) that may write code: the tasks', the failover chain's, the allowed ones."""
        authors: list[tuple[str, str]] = []
        for spec in envelope.tasks:
            executor, model, _decision = _resolve_worker_target(spec)
            authors.append(_launch_author(executor, model))
        fallbacks = [
            name for harness, _model in tuple(authors)
            for name in (failover_chain_fn(harness) if effective_mode == "config" else envelope.failover_executors)
        ]
        allowed = combine_goal_policies(_goal_policies("executor_policy", "allowed_executors_json"), "executors")
        if isinstance(allowed, Mapping):
            fallbacks += allowed.get("executors") or ()
        for name in fallbacks:
            try:
                harness, model = _launch_author(name)
            except ValueError:
                continue  # no such harness: it can never launch
            if _executor_problem(harness, model, model != "auto") is None:  # a refused one never launches
                authors.append((harness, model))
        return list(dict.fromkeys(authors))

    def _reviewer_policy() -> Any:
        return combine_goal_policies(_goal_policies("reviewer_policy", "allowed_reviewers_json"), "reviewers")

    def capability_probe_fn() -> Any:
        return run_capability_probe(
            machine.connection, project=project, repo_root=repo_root, goal_id=envelope.goal_id,
            wave_branch=envelope.wave_branch, checks=envelope.checks, author_identities=_possible_authors(),
            reviewer_policy=_reviewer_policy(), custom_harnesses=cfg.harnesses,
            available_fn=is_executable_available,
        )

    def _run_goal_verifier(request: GoalVerifierRequest) -> GoalVerifierResponse:
        """Run one read-only verifier CLI in a throwaway worktree of exactly the verified wave commit."""
        def not_started(reason: str) -> GoalVerifierResponse:
            return GoalVerifierResponse(exit_code=None, output=f"verifier not started: {reason}", cost_usd=0.0)

        # The checks may have run for long: a stop or the wall clock wins over a new paid process.
        stopped = _loop_stop_reason()
        if stopped is not None:
            return not_started(stopped)
        timeout = min(_GOAL_VERIFIER_TIMEOUT_SEC, loop_started + float(envelope.wall_clock_sec) - time.monotonic())
        if timeout <= 0:
            return not_started("wall_clock_cap: the loop wall-clock limit is reached")
        harness, model = request.target.harness, request.target.model
        spec = registry[harness]
        # Scrubbed: the diff is untrusted text. Only the harness's own sign-in and settings location pass.
        environment = build_worker_env(TaskContract(
            project=project, task_id="goal-verify", repo_root=str(repo_root), goal=request.goal_id, tier=3,
        ), scrub=True)
        environment["OCX_ROLE"] = "critic"
        for key in (*spec.auth_env_vars, *spec.optional_auth_env_vars,
                    f"{harness.upper()}_HOME", f"{harness.upper()}_CONFIG_DIR"):
            if os.environ.get(key):
                environment[key] = os.environ[key]
        holder = Path(tempfile.mkdtemp(prefix="pitloop-goal-verifier-")).resolve()
        tree = holder / "wave"
        try:
            try:
                _tree_git(repo_root, "worktree", "add", "--quiet", "--detach", str(tree), request.wave_sha)
                command = build_critic_command(
                    harness, model, tree, request.prompt, use_stdin=True, custom_harnesses=cfg.harnesses,
                    mcp_allowlist=_effective_mcp_allowlist(cfg, project),
                )
            except (WorktreeError, CriticError, ValueError) as error:
                return not_started(f"{type(error).__name__}: {error}")
            # A template that takes the prompt as an argument gets nothing on stdin.
            in_argv = any("{prompt}" in token for token in spec.critic_argv_template)
            try:
                result = subprocess.run(
                    command, cwd=tree, capture_output=True, text=True, timeout=timeout, env=environment,
                    start_new_session=True, **({"stdin": subprocess.DEVNULL} if in_argv else {"input": request.prompt}),
                )
            except subprocess.TimeoutExpired:  # it ran, so what it spent is unknown
                return GoalVerifierResponse(exit_code=124, output=f"the verifier timed out after {timeout:g}s")
            except OSError as error:
                return not_started(f"{type(error).__name__}: {error}")
        finally:
            leftover = _remove_tree(repo_root, holder, tree)
            if leftover:
                record_diagnostic("goal_verifier_worktree_left", leftover, command="loop", project=project)
        stdout, stderr = result.stdout or "", result.stderr or ""
        output, observed = extract_cli_review_envelope(harness, stdout)
        # stderr first: a CLI's own model header is there, and the answer in stdout must not pose as one.
        executed = resolve_executed_model_id(
            harness, model, cli_output=f"{stderr}\n{stdout}", observed_model=observed)
        sent = harness_sends_model(harness, role="critic", custom=cfg.harnesses)
        cost, cost_status = harness_usage_cost(stdout, model=executed if sent or executed != model else "auto")
        exit_code = result.returncode
        if exit_code != 0:
            output = (stderr or stdout or "no diagnostic output").strip()
        reported = executed if executed not in (model, "auto") else None
        if reported is not None:
            # The goal's rules hold for the model that ran, not only for the one that was asked for.
            problem = check_goal_reviewer_policy(
                _reviewer_policy(), harness, reported, model_sent=True, custom_harnesses=cfg.harnesses)
            if problem is not None:
                exit_code, output = 1, f"reviewer_policy_violation: the executed model is not allowed: {problem}"
        return GoalVerifierResponse(
            exit_code=exit_code, output=output, cost_usd=None if cost_status == "unknown" else cost, model=reported)

    def goal_verify_fn(verified_run_id: str) -> GoalVerificationReport:
        return verify_goal(
            machine.connection, run_id=verified_run_id, project=project, repo_root=repo_root,
            goal_id=envelope.goal_id, wave_branch=envelope.wave_branch, base_sha=envelope.base_sha,
            verifier_fn=_run_goal_verifier, checks=envelope.checks, result_text=envelope.result_summary,
            reviewer_policy=_reviewer_policy(), custom_harnesses=cfg.harnesses,
            available_fn=is_executable_available,
        )

    return {
        "worker_fn": worker_fn, "verify_fn": verify_fn, "critic_fn": critic_fn, "merge_fn": merge_fn,
        "capability_probe_fn": capability_probe_fn, "goal_verify_fn": goal_verify_fn,
        "hook_hash_fn": hook_hash_fn,
        "cooldown_path": default_cooldown_path(),
        "cooldown_ttl_sec": cfg.default_failover_cooldown_sec,
        "custom_harnesses": cfg.harnesses,
        "failover_registry": registry,
        "failover_chain_fn": failover_chain_fn,
        "failover_mode": effective_mode,
        "resolve_executor_fn": resolve_executor_fn,
        "policy_check_fn": policy_check_fn,
    }


def _loop_run_view(run: dict[str, Any]) -> dict[str, Any]:
    """A stored loop run with its cost certainty decoded (older rows: cost_status None)."""
    view = dict(run)
    raw_ops = view.pop("unknown_cost_operations_json", None)
    try:
        ops = json.loads(raw_ops) if raw_ops else []
    except ValueError:
        ops = ["<unreadable unknown_cost_operations_json>"]
    view["unknown_cost_operations"] = ops if isinstance(ops, list) else []
    view.setdefault("cost_status", None)
    return view


def _loop_spend_text(run: dict[str, Any]) -> str:
    """Spend with its certainty: an unknown cost is never shown as a bare $0.00."""
    return (
        f"wave={run['wave_branch']} · spent=${run['spent_usd']:.2f}/${run['spend_cap_usd']:.2f} "
        f"(cost_status={run.get('cost_status') or 'not_recorded'})"
    )


_SPEND_CAP_SEMANTICS = (
    "inter-operation stop threshold on reported/estimated usage: checked before each next "
    "operation, cannot cap one in-flight provider turn; with a positive USD cap, an unknown "
    "cost stops the run; use provider billing limits for a hard ceiling"
)


def _loop(arguments: argparse.Namespace) -> int:
    action = arguments.loop_action
    if action == "start":
        goal_path = Path(arguments.goal_file)
        if not goal_path.is_file():
            raise EnvelopeValidationError(f"Goal file not found: {goal_path}")
        # Resolve base_sha from the goal repo root HEAD (matching load_goal_envelope_toml precedence)
        # One read: the rules applied below and the hash compared with the stored goal are the same bytes.
        goal_file = read_goal_file(goal_path)
        raw_toml = goal_file.raw
        goal_sec = raw_toml.get("goal") if isinstance(raw_toml.get("goal"), dict) else {}
        limits_sec = raw_toml.get("limits") if isinstance(raw_toml.get("limits"), dict) else {}
        raw_repo = (
            goal_sec.get("repo_root")
            or goal_sec.get("repo")
            or limits_sec.get("repo_root")
            or limits_sec.get("repo")
            or raw_toml.get("repo_root")
            or raw_toml.get("repo")
            or "."
        )
        repo_root = Path(str(raw_repo)).expanduser()
        res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", "HEAD^{commit}"],
            capture_output=True, text=True, timeout=10.0,
        )
        if res.returncode != 0 or not res.stdout.strip():
            detail = (res.stderr or res.stdout or "unborn or non-git repository").strip()
            raise EnvelopeValidationError(
                f"Cannot resolve base_sha from repo_root {repo_root}: {detail}"
            )
        base_sha = res.stdout.strip()
        # One top-level root for everything below: launching from a subdirectory still
        # watches <root>/.claude/settings.json and baselines the root's hook files.
        try:
            repo_root = resolve_repo_root(repo_root)
        except Exception as error:
            raise EnvelopeValidationError(
                f"Cannot resolve base_sha from repo_root {repo_root}: {error}"
            ) from error
        # ONE watched hook set: --hook files, goal hook_paths, and the project's harness hook
        # files. Its hash is pinned now and re-checked before every task, retry, critic, merge.
        hook_paths = resolve_loop_hook_paths(
            repo_root,
            explicit=getattr(arguments, "hook_paths", None) or (),
            configured=goal_hook_paths(raw_toml),
        )
        hook_hash = compute_hook_set_hash(hook_paths)
        envelope = load_goal_envelope_toml(
            goal_path,
            goal_file=goal_file,
            spend_cap_usd=arguments.spend_cap_usd,
            wall_clock_hours=arguments.wall_clock_hours,
            base_sha=base_sha,
            hook_set_hash=hook_hash,
            max_session_pct=getattr(arguments, "max_session_pct", None),
            max_weekly_pct=getattr(arguments, "max_weekly_pct", None),
        )
        # A restart keeps the base its wave branch was cut from, even when HEAD has moved since.
        base_sha = _stored_wave_base(arguments.db, repo_root, envelope.wave_branch) or base_sha
        # Task worktrees are cut from base_sha: their hook files must stay as they are there.
        worktree_baseline = snapshot_worktree_hook_baseline(
            repo_root, base_sha, worktree_hook_rel_paths(goal_hook_paths(raw_toml)),
        )
        overrides: dict[str, Any] = {
            "base_sha": base_sha, "repo_root": str(repo_root), "hook_paths": hook_paths,
            "worktree_hook_baseline": worktree_baseline,
        }
        loop_cfg = load_config(getattr(arguments, "config_path", None))
        if getattr(arguments, "failover", None) is not None:
            failover_mode = "cli"
            overrides["failover_executors"] = tuple(
                item.strip() for item in arguments.failover.split(",")
            )
        elif envelope.failover_executors:
            failover_mode = "goal"
        elif loop_cfg.default_failover_executors:
            failover_mode = "config"
            overrides["failover_executors"] = tuple(loop_cfg.default_failover_executors)
        else:
            failover_mode = "derived"
        if getattr(arguments, "watchdog_sec", None) is not None:
            overrides["worker_watchdog_sec"] = float(arguments.watchdog_sec)
        stored_goal = _stored_goal(arguments.db, envelope.goal_id)
        envelope = with_stored_question_fields(replace(envelope, **overrides), stored_goal or {}, raw_toml)
        validate_goal_envelope(envelope)
        locked_sha = (stored_goal or {}).get("spec_sha256")
        if locked_sha is not None and locked_sha != envelope.spec_sha256:
            raise EnvelopeValidationError(
                f"goal_spec_drift: {goal_path} is not the file goal {envelope.goal_id!r} was registered from "
                f"(sha256 {envelope.spec_sha256[:12]}, stored {str(locked_sha)[:12]}); refusing with 0 workers "
                f"launched. Re-register it with: pitloop goal update {envelope.goal_id} --from-file {goal_path}"
            )
        widened: list[str] = []
        if locked_sha is not None:
            explicit_failover = getattr(arguments, "failover", None)
            approved_hooks = resolve_loop_hook_paths(repo_root, configured=goal_hook_paths(raw_toml))
            widened = locked_goal_widenings(
                load_goal_envelope_toml(goal_path, goal_file=goal_file, base_sha=base_sha, hook_set_hash=hook_hash),
                spend_cap_usd=arguments.spend_cap_usd,
                wall_clock_hours=arguments.wall_clock_hours,
                max_session_pct=getattr(arguments, "max_session_pct", None),
                max_weekly_pct=getattr(arguments, "max_weekly_pct", None),
                failover=None if explicit_failover is None else explicit_failover.split(","),
                default_failover=tuple(loop_cfg.default_failover_executors or ()),
                watchdog_sec=getattr(arguments, "watchdog_sec", None),
                added_hooks=sorted(set(hook_paths) - set(approved_hooks)),
            )
            if widened and not getattr(arguments, "allow_override", False):
                raise EnvelopeValidationError(
                    f"locked_goal_override: goal {envelope.goal_id!r} is locked and these flags loosen it: "
                    f"{'; '.join(widened)}. Drop them, or pass --allow-override to record the override."
                )
        if getattr(arguments, "allow_override", False):
            envelope = replace(envelope, override_record={"allow_override": True, "widened": widened})
        deferred = tuple(dict.fromkeys(
            (*envelope.deferred_fields, *stored_deferred_fields(stored_goal or {}))
        ))
        if getattr(arguments, "execute", False) and deferred:
            raise EnvelopeValidationError(
                f"goal_fields_not_enforced_yet: {', '.join(deferred)}. This version cannot read or enforce them, so "
                "--execute is refused with 0 workers launched. --dry-run still validates the file."
            )
        runtime = resolve_loop_runtime(envelope.isolation)
        derived_failover_chains = (
            _derived_failover_preview(envelope, loop_cfg, arguments) if failover_mode == "derived" else {}
        )
        payload = {
            "validated": True,
            "dry_run": bool(arguments.dry_run),
            "goal_id": envelope.goal_id,
            "title": envelope.title,
            "project": envelope.project,
            "wave_branch": envelope.wave_branch,
            "base_sha": envelope.base_sha,
            "spend_cap_usd": envelope.spend_cap_usd,
            "max_session_pct": envelope.max_session_pct,
            "max_weekly_pct": envelope.max_weekly_pct,
            "wall_clock_sec": envelope.wall_clock_sec,
            "max_fix_rounds": envelope.max_fix_rounds,
            "max_consecutive_failures": envelope.max_consecutive_failures,
            "hook_set_hash": envelope.hook_set_hash,
            "repo_root": envelope.repo_root,
            "hook_paths": list(envelope.hook_paths),
            "worktree_hook_paths": [rel for rel, _ in envelope.worktree_hook_baseline],
            "isolation": envelope.isolation,
            "runtime": runtime,
            "spend_cap_semantics": _SPEND_CAP_SEMANTICS,
            "failover_executors": list(envelope.failover_executors),
            "failover_mode": failover_mode,
            "derived_failover_chains": derived_failover_chains,
            "worker_watchdog_sec": envelope.worker_watchdog_sec,
            "owner_planner": envelope.owner_planner,
            "question_timeout_sec": envelope.question_timeout_sec,
            "task_count": len(envelope.tasks),
            "tasks": [t.task_id for t in envelope.tasks],
            "spec_sha256": envelope.spec_sha256,
            "locked_goal": locked_sha is not None,
            "overrides_widened": widened,
            "not_enforced_yet": list(deferred),
        }
        if getattr(arguments, "execute", False):
            if arguments.dry_run:
                raise ValueError("--dry-run and --execute are mutually exclusive")
            with _open_machine(arguments.db, arguments.state_out) as machine:
                stopped_goal = goal_control_problem(machine.connection, envelope.goal_id)
                if stopped_goal is not None:
                    raise GovernanceError(*stopped_goal)
                # Announced before any worker launches (stderr keeps --json stdout parseable).
                print(
                    f"Loop [START] · goal={envelope.goal_id} · runtime={runtime} · isolation={envelope.isolation} · "
                    f"hooks_watched={len(envelope.hook_paths)} · spend_cap=${envelope.spend_cap_usd:g} "
                    f"({_SPEND_CAP_SEMANTICS})",
                    file=sys.stderr if arguments.json else sys.stdout,
                    flush=True,
                )
                # The goal exists before the first launch, so `goal stop` works from the start.
                _ensure_loop_goal(machine, envelope, envelope.project or repo_root.name)
                run_id = new_loop_run_id(envelope.goal_id)
                callbacks = _build_loop_callbacks(
                    machine, envelope, arguments, failover_mode=failover_mode, run_id=run_id,
                )
                loop_report = run_unattended_loop(machine.connection, envelope, run_id=run_id, **callbacks)
            summary = {
                key: loop_report.get(key)
                for key in (
                    "run_id", "status", "merged_tasks", "parked_tasks", "skipped_tasks",
                    "verified_merged_count", "parked_count", "skipped_count",
                    "failovers", "stop_reason", "spent_usd", "cost_status", "unknown_cost_operations",
                    "runtime", "capability_probe", "goal_verification", "goal_repairs",
                )
            }
            if arguments.json:
                print(json.dumps({**payload, "dry_run": False, "executed": True, **summary}, ensure_ascii=False, default=str))
            else:
                print(
                    f"Loop [EXECUTE] · run={summary['run_id']} · status={summary['status']} · "
                    f"verified_merged={summary['verified_merged_count']} · parked={summary['parked_count']} · "
                    f"skipped={summary['skipped_count']} · failovers={len(summary['failovers'] or [])} · "
                    f"spent=${float(summary['spent_usd'] or 0):.2f} ({summary['cost_status']}) · "
                    f"runtime={summary['runtime']} · "
                    f"stop_reason={summary['stop_reason'] or '-'} · wave={envelope.wave_branch}"
                )
                for tid, why in (summary["parked_tasks"] or {}).items():
                    print(f"  [parked] {tid}: {why}")
                for tid, why in (summary["skipped_tasks"] or {}).items():
                    print(f"  [skipped] {tid}: {why}")
                probe, verification = summary["capability_probe"], summary["goal_verification"]
                if probe:
                    print(f"  [goal probe] {probe.get('status')}")
                if verification:
                    # A summary may carry the verifier's whole answer; its first line names every check.
                    first_line = (str(verification.get("summary") or "").splitlines() or ["-"])[0]
                    print(f"  [goal verification] {verification['outcome']}: {first_line}")
                for repair in summary["goal_repairs"] or ():
                    print(f"  [goal repair] {repair['repair_task_id']}: {repair['status']}")
            # Only a run where every task was verified and wave-integrated is a success;
            # a parked-only or partly parked run never exits 0.
            return 0 if summary["status"] == "completed" else 1
        if not arguments.dry_run:
            with _open_machine(arguments.db, arguments.state_out) as machine:
                from .loop_engine import create_loop_run
                run_id = create_loop_run(machine.connection, envelope)
                payload["run_id"] = run_id
                payload["status"] = "queued_envelope"
        if arguments.json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            mode = "DRY-RUN" if arguments.dry_run else f"ENVELOPE_LOCKED ({payload.get('run_id')})"
            failover_text = (
                f" · failover={'>'.join(envelope.failover_executors)}" if envelope.failover_executors else ""
            )
            quota_text = ""
            if envelope.max_session_pct is not None:
                quota_text += f" · max_session_pct={envelope.max_session_pct:g}"
            if envelope.max_weekly_pct is not None:
                quota_text += f" · max_weekly_pct={envelope.max_weekly_pct:g}"
            print(
                f"Loop [{mode}] · goal={envelope.goal_id} · wave={envelope.wave_branch} · "
                f"tasks={len(envelope.tasks)} · spend_cap=${envelope.spend_cap_usd:g}{quota_text} · "
                f"wall={envelope.wall_clock_sec / 3600.0:g}h{failover_text} · runtime={runtime} · "
                f"hooks_watched={len(envelope.hook_paths)}"
            )
            print(f"  spend_cap: {_SPEND_CAP_SEMANTICS}")
        return 0
    if action == "status":
        with _open_machine(arguments.db, arguments.state_out) as machine:
            if arguments.run_id:
                run = get_loop_run(machine.connection, arguments.run_id)
                if run is None:
                    raise LookupError(f"Loop run not found: {arguments.run_id}")
                from .loop_engine import CircuitBreakerTracker
                run = _loop_run_view(run)
                payload = {**run, "breakers": CircuitBreakerTracker(machine.connection).list_breakers(arguments.run_id)}
                if arguments.json:
                    print(json.dumps(payload, ensure_ascii=False))
                else:
                    print(f"Loop {run['run_id']} [{run['status']}] · goal={run['goal_id']} · {_loop_spend_text(run)}")
                    if run["unknown_cost_operations"]:
                        print(f"  unknown cost: {', '.join(run['unknown_cost_operations'])}")
                return 0
            runs = [_loop_run_view(run) for run in list_loop_runs(machine.connection)]
            if arguments.json:
                print(json.dumps({"runs": runs}, ensure_ascii=False))
            else:
                if not runs:
                    print("No loop runs.")
                    return 0
                for run in runs:
                    print(f"  {run['run_id']} [{run['status']}] · goal={run['goal_id']} · {_loop_spend_text(run)}")
            return 0
    if action == "stop":
        with _open_machine(arguments.db, arguments.state_out) as machine:
            stopped = stop_loop_run(machine.connection, arguments.run_id, reason=arguments.reason)
        if arguments.json:
            print(json.dumps(stopped, ensure_ascii=False))
        else:
            print(f"Stopped loop {stopped['run_id']} ({stopped['stop_reason']})")
        return 0
    if action in ("answer", "repair"):
        try:
            if action == "repair":
                try:
                    submit, text = submit_goal_repair, arguments.from_file.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as error:
                    raise QuestionRefused("repair_spec_unreadable", f"{arguments.from_file}: {error}") from error
            else:
                submit, text = answer_question, arguments.answer_text
            with _open_machine(arguments.db, arguments.state_out) as machine:
                answered = submit(
                    machine.connection, arguments.question_id, text,
                    actor=arguments.actor, override_actor=arguments.override_actor,
                )
        except QuestionRefused as refused:
            if arguments.json:
                print(json.dumps({"ok": False, "refused": True, "reason": refused.reason, "message": str(refused)},
                                 ensure_ascii=False))
            else:
                print(f"loop {action} refused: {refused}", file=sys.stderr)
            return 1
        if arguments.json:
            print(json.dumps({"ok": True, "question": answered}, ensure_ascii=False))
        else:
            print(f"Answered question {answered['question_id']} for task {answered['task_id']} as {answered['answered_by']}")
        return 0
    if action == "questions":
        with _open_machine(arguments.db, arguments.state_out) as machine:
            questions = [{**row, "overdue": question_overdue(row)} for row in list_questions(
                machine.connection, goal_id=arguments.goal_id, run_id=arguments.run_id,
                task_id=arguments.task_id, status=arguments.status, limit=None,
            )]
        if arguments.json:
            print(json.dumps({"questions": questions, "count": len(questions)}, ensure_ascii=False))
            return 0
        if not questions:
            print("No loop questions.")
        for row in questions:
            state = "pending, overdue" if row["overdue"] else row["status"]
            print(f"  {row['question_id']} [{state}] · goal={row['goal_id']} · task={row['task_id']} "
                  f"· to={row['recipient_planner']} · expires={row['expires_at']}")
            print(f"    {question_summary(row)}")
        return 0
    raise ValueError(f"Unknown loop action: {action}")


def _learn(arguments: argparse.Namespace) -> int:
    if arguments.list:
        rows = []
        if arguments.db.is_file():
            with contextlib.closing(sqlite3.connect(
                f"{arguments.db.resolve().as_uri()}?mode=ro", uri=True,
            )) as conn:
                rows = list_lessons(conn, status=arguments.status, repo=arguments.repo)
        if arguments.json:
            print(json.dumps({"lessons": rows, "count": len(rows)}, ensure_ascii=False))
        else:
            if not rows:
                print("No lessons found. Next: pitloop learn --mine proposes repeated review blockers for approval.")
            for row in rows:
                scope = " · ".join(str(row[k]) for k in ("repo", "path_glob", "domain") if row.get(k))
                print(
                    f"[#{row['lesson_id']} {row['status']} {row['kind']}/{row['tier']} "
                    f"catches={row['catch_count']}] ({scope}) {row['summary']} "
                    f"(non-recurrence={row['non_recurrence_count']})"
                )
        return 0
    with _open_machine(arguments.db, arguments.state_out) as machine:
        if arguments.approve is not None:
            row = approve_lesson(
                machine.connection,
                arguments.approve,
                priority=arguments.priority,
                tier=arguments.tier,
                kind=arguments.kind,
                summary=arguments.summary,
                **{key: getattr(arguments, key) for key in ("repo", "domain", "path_glob")
                   if getattr(arguments, key) is not None},
            )
            if arguments.json:
                print(json.dumps(row, ensure_ascii=False))
            else:
                print(f"Approved lesson #{row['lesson_id']} [{row['kind']}/{row['tier']}]: {row['summary']}")
            return 0
        if arguments.dismiss is not None:
            row = dismiss_lesson(machine.connection, arguments.dismiss)
            if arguments.json:
                print(json.dumps(row, ensure_ascii=False))
            else:
                print(f"Dismissed lesson #{row['lesson_id']}: {row['summary']}")
            return 0
        if arguments.match:
            matches = match_lessons(
                machine.connection,
                repo=arguments.repo,
                changed_paths=arguments.paths,
                domain=arguments.domain,
                top_k=arguments.top_k,
                record_trigger=bool(arguments.record_trigger),
            )
            if arguments.json:
                print(json.dumps({"matches": matches}, ensure_ascii=False))
            else:
                if not matches:
                    print("No matching approved lessons. Next: pitloop learn --list --status proposed, then --approve ID for future cuts.")
                for item in matches:
                    print(f"  [#{item['lesson_id']} {item['kind']}/{item['tier']}] {item['summary']}")
            return 0
        if arguments.prune:
            applying = bool(arguments.apply)
            candidates = prune_stale_lessons(
                machine.connection,
                check_idle_days=arguments.days,
                decay_days=arguments.days,
                apply=applying,
            )
            if arguments.json:
                print(json.dumps(
                    {"dry_run": not applying, "days": arguments.days, "prune_candidates": candidates},
                    ensure_ascii=False,
                ))
            else:
                if not candidates:
                    print("No stale lessons to prune or review. Next: pitloop learn --list --status approved to inspect approved rules.")
                for item in candidates:
                    if not applying:
                        tag = "dry-run"
                    else:
                        tag = "retired" if item.get("retired") is True else "kept"
                    print(f"  [{tag}] [#{item['lesson_id']} {item['prune_reason']}] {item['summary']}")
            return 0
        proposals = mine_repeated_blockers(
            machine.connection, min_occurrences=arguments.min_occurrences,
        )
        if arguments.json:
            print(json.dumps({"proposals": proposals}, ensure_ascii=False))
        else:
            if not proposals:
                print("No repeated review blockers (>=2 tasks) to propose. Next: review more tasks, then pitloop learn --mine and --approve ID.")
            for item in proposals:
                print(
                    f"  [#{item['lesson_id']} {item['kind']} · seen {item['evidence_count']}x] "
                    f"{item['summary']}"
                )
        return 0


def _read_rollover_stdin() -> dict[str, Any]:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _rollover(arguments: argparse.Namespace) -> int:
    action = arguments.rollover_action
    if action == "hook-config":
        cfg = render_rollover_hook_config(arguments.pitloop_bin)
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return 0

    if action == "handle":
        from .harness_hooks import handle_rollover_event

        try:
            stdin_data = _read_rollover_stdin()
            result = handle_rollover_event(
                arguments.harness,
                arguments.event,
                stdin_data,
                state_dir=getattr(arguments, "state_dir", None),
                threshold_pct=arguments.threshold,
                hard_cap_pct=arguments.hard_cap,
                max_leeway_sec=arguments.leeway,
                spawn_clear=not bool(getattr(arguments, "no_clear", False)),
                pitloop_bin=getattr(arguments, "pitloop_bin", None),
                exclude_paths=tuple(getattr(arguments, "exclude_paths", None) or ()),
            )
            if result:
                print(json.dumps(result, ensure_ascii=False))
            elif arguments.harness == "agy":
                print("{}")
        except Exception as err:
            record_diagnostic(
                "rollover_handle_error",
                f"{type(err).__name__}: {err}",
                command="rollover handle",
            )
            if getattr(arguments, "harness", "") == "agy":
                print("{}")
        return 0

    if action == "install":
        from .harness_hooks import install_harness_hooks

        raw_h = getattr(arguments, "harnesses", None)
        harnesses = [h.strip() for h in raw_h.split(",") if h.strip()] if raw_h else None
        res = install_harness_hooks(
            home_dir=getattr(arguments, "home_dir", None),
            pitloop_bin=arguments.pitloop_bin,
            harnesses=harnesses,
            apply=bool(arguments.apply),
            uninstall=bool(arguments.uninstall),
            exclude_paths=tuple(getattr(arguments, "exclude_paths", None) or ()),
        )
        if arguments.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            prefix = "[dry-run] " if res["dry_run"] else ""
            verb = "uninstall" if res["uninstall"] else "install"
            for item in res["actions"]:
                state = "applied" if item["applied"] else ("would_change" if item["changed"] else "unchanged")
                print(f"{prefix}rollover {verb} [{item['harness']}] -> {state} ({item['path']})")
        return 0

    if action == "pane-clear":
        from .harness_hooks import default_pending_rollover_dir, run_pane_clear

        res = run_pane_clear(
            harness=arguments.harness,
            pane_id=arguments.pane,
            handoff_path=arguments.handoff,
            herdr_session=getattr(arguments, "herdr_session", "") or "",
            pending_dir=default_pending_rollover_dir(getattr(arguments, "state_dir", None)),
            session_id=arguments.session_id,
            state_dir=arguments.state_dir,
            cwd=arguments.cwd,
            profile=(get_active_workspace_profile().name if get_active_workspace_profile() is not None else ""),
        )
        if arguments.json:
            print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    stdin_data: dict[str, Any] = {}
    if (
        getattr(arguments, "session_id", None) is None
        or (action in ("subagent-start", "subagent-stop") and getattr(arguments, "agent_id", None) is None)
        or (action == "stop-check" and getattr(arguments, "pct", None) is None)
    ):
        stdin_data = _read_rollover_stdin()

    session_id = str(getattr(arguments, "session_id", None) or stdin_data.get("session_id") or "").strip()
    if not session_id:
        raise ValueError("Missing session_id (pass --session-id or provide session_id in stdin JSON)")
    state_dir = getattr(arguments, "state_dir", None)

    if action == "subagent-start":
        agent_id = str(
            getattr(arguments, "agent_id", None)
            or stdin_data.get("agent_id")
            or stdin_data.get("subagent_id")
            or f"sub-{os.getpid()}"
        ).strip()
        agent_type = str(
            stdin_data.get("agent_type") or getattr(arguments, "agent_type", None) or "subagent"
        )
        res = record_subagent_start(session_id, agent_id, agent_type=agent_type, state_dir=state_dir)
        if arguments.json:
            print(json.dumps(res, ensure_ascii=False))
        return 0

    if action == "subagent-stop":
        agent_id = str(
            getattr(arguments, "agent_id", None)
            or stdin_data.get("agent_id")
            or stdin_data.get("subagent_id")
            or ""
        ).strip()
        if not agent_id:
            raise ValueError("Missing agent_id for subagent-stop")
        res = record_subagent_stop(session_id, agent_id, state_dir=state_dir)
        if arguments.json:
            print(json.dumps(res, ensure_ascii=False))
        return 0

    if action == "stop-check":
        pct = arguments.pct if arguments.pct is not None else int(stdin_data.get("pct") or 0)
        decision = evaluate_rollover_stop(
            session_id,
            context_pct=pct,
            threshold_pct=arguments.threshold,
            hard_cap_pct=arguments.hard_cap,
            max_leeway_sec=arguments.leeway,
            handoff_path=arguments.handoff_path,
            state_dir=state_dir,
        )
        if arguments.json:
            print(json.dumps(decision.to_dict(), ensure_ascii=False))
        else:
            print(f"[{decision.action}] phase={decision.phase} · {decision.reason}")
        return 0

    if action == "can-clear":
        ok, msg = can_execute_clear(session_id, state_dir=state_dir)
        if arguments.json:
            print(json.dumps({"can_clear": ok, "reason": msg}, ensure_ascii=False))
        else:
            print(msg)
        return 0 if ok else 2

    if action == "status":
        st = get_rollover_status(session_id, state_dir=state_dir)
        if arguments.json:
            print(json.dumps(st, ensure_ascii=False))
        else:
            print(
                f"Rollover {st['session_id']} · phase={st['phase']} · pct={st['pct']}% · "
                f"active_subagents={len(st['active_subagents'])} · drain_ready={st['drain_ready']}"
            )
        return 0

    raise ValueError(f"Unknown rollover action: {action}")


def _hook(arguments: argparse.Namespace) -> int:
    resolved = arguments.harness
    try:
        from .universal_hook import detect_harness_from_payload, handle_universal_hook

        payload = _read_rollover_stdin()
        resolved = detect_harness_from_payload(payload, resolved)
        resolved, result = handle_universal_hook(
            arguments.event, payload, harness=resolved, db_path=arguments.db,
            exclude_paths=arguments.exclude_paths, min_lines=arguments.min_lines,
            threshold_pct=arguments.threshold, hard_cap_pct=arguments.hard_cap,
            max_leeway_sec=arguments.leeway, spawn_clear=not arguments.no_clear,
            pitloop_bin=arguments.pitloop_bin, state_dir=arguments.state_dir,
        )
        if resolved == "agy" and arguments.event == "pre-tool" and not result:
            # Antigravity's PreToolUse schema requires an explicit decision; "{}" denies the call.
            print(json.dumps({"decision": "allow"}))
        elif result or resolved == "agy":
            print(json.dumps(result, ensure_ascii=False))
    except Exception:
        if resolved == "agy":
            try:
                print(json.dumps({"decision": "allow"}) if arguments.event == "pre-tool" else "{}")
            except Exception:
                pass
    return 0


def _add_inbox_parsers(command: argparse.ArgumentParser) -> None:
    """`pitloop inbox`: CLI recovery for the planner pull inbox, through the shared PlannerInbox."""
    from .delegate_jobs import PRIORITIES

    inbox_sub = command.add_subparsers(dest="inbox_action", required=True)

    def recipient(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--project", required=True, help="Project of the request")
        sub.add_argument("--endpoint", dest="recipient_endpoint", required=True, help="Exact recipient server endpoint")
        sub.add_argument("--session", dest="recipient_session", required=True, help="Exact recipient session")
        sub.add_argument("--pane", dest="recipient_pane", required=True, help="Exact recipient pane")
        sub.add_argument("--generation", dest="recipient_generation", type=int, required=True,
                         help="Exact recipient generation")

    def identity(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--task-id", default="", help="Task id of the request")
        sub.add_argument("--attempt-id", type=int, default=1, help="Task attempt of the request (default: 1)")
        sub.add_argument("--contract-fingerprint", default="", help="Contract fingerprint of the request")

    def fence(sub: argparse.ArgumentParser) -> None:
        recipient(sub)
        identity(sub)
        sub.add_argument("--delivery-id", type=int, required=True, help="Inbox item id")
        sub.add_argument("--claim-token", required=True, help="Lease token from 'inbox pull'")
        sub.add_argument("--request-id", required=True, help="Request id of the item")

    def finish(sub: argparse.ArgumentParser) -> None:
        _add_paths(sub, inherited=True)
        sub.add_argument("--json", action="store_true", help="Print JSON")

    enqueue = inbox_sub.add_parser("enqueue", help="Queue one request for one exact recipient (refused while background delegation is disabled)")
    recipient(enqueue)
    identity(enqueue)
    enqueue.add_argument("--event-id", required=True, help="Unique event id per recipient")
    enqueue.add_argument("--request-id", required=True, help="Request id")
    enqueue.add_argument("--message", required=True, help="Message for the recipient")
    enqueue.add_argument("--logical-request-key", default=None, help="Key shared by re-sends of one request")
    enqueue.add_argument("--priority", choices=PRIORITIES, default="routine", help="Delivery priority")
    enqueue.add_argument("--ttl-sec", type=float, default=3600.0, help="Seconds until the request deadline")
    enqueue.add_argument("--max-attempts", type=int, default=3, help="Claim attempts allowed")
    finish(enqueue)

    pull = inbox_sub.add_parser("pull", help="Claim (lease) the next item for this exact recipient; awards no credit")
    recipient(pull)
    pull.add_argument("--lease-ttl", type=float, default=300.0, help="Lease length in seconds (default: 300)")
    pull.add_argument("--confirm-receipt", action="store_true", help="Also confirm receipt under the new lease")
    pull.add_argument("--mark-read", action="store_true",
                      help="Confirm receipt and mark the item read ('acted') in one step "
                           "(accepted risk: commits before printing stdout)")
    finish(pull)

    for action_name, action_help in (
        ("confirm-receipt", "Confirm that the claimant holds the item (fenced by the live lease)"),
        ("ack", "Record an acknowledgement after a confirmed receipt; awards no credit"),
        ("action", "Record the proposed action once per logical request; awards no credit"),
    ):
        sub = inbox_sub.add_parser(action_name, help=action_help)
        fence(sub)
        if action_name == "action":
            sub.add_argument("--payload", required=True, help="Proposed action as a JSON object")
        finish(sub)

    status_help = ("Show items with age and reason (never shows claim tokens). For named mail, 'acted' means "
                   "the recipient read it, not that the task is done")
    status = inbox_sub.add_parser("status", help=status_help, description=status_help)
    status.add_argument("--project", default=None, help="Filter to one project")
    status.add_argument("--delivery-id", type=int, default=None, help="Show one item")
    finish(status)

    reconcile = inbox_sub.add_parser("reconcile", help="Settle lapsed leases and passed deadlines; never replays")
    reconcile.add_argument("--project", default=None, help="Filter to one project")
    finish(reconcile)

    send_help = ("Send named mail to a logical recipient (7-day TTL; never typed into a live pane). In 'inbox "
                 "status', 'acted' for named mail means the recipient read it, not that the task is done")
    send = inbox_sub.add_parser("send", help=send_help, description=send_help)
    send.add_argument("--to", dest="recipient_name", required=True, help="Logical recipient name")
    send.add_argument("--message", required=True, help="Message for the recipient")
    send.add_argument("--priority", choices=PRIORITIES, default="routine", help="Delivery priority (default: routine)")
    finish(send)

    wait_help = ("Read-only wait until named mail is pending, then print count and pull command; "
                 "exits clean with 'no mail' on timeout")
    wait = inbox_sub.add_parser("wait", help=wait_help, description=wait_help)
    wait.add_argument("--as", dest="recipient_name", required=True, help="Logical recipient name to wait for")
    wait.add_argument("--timeout", type=float, default=600.0,
                      help="Seconds to wait before exiting cleanly with 'no mail' (default: 600)")
    finish(wait)


def _inbox_wait(arguments: argparse.Namespace, as_json: bool) -> int:
    """`pitloop inbox wait`: read-only; never opens a write transaction or creates the database."""
    import shlex

    from .delegate_jobs import (
        NAMED_INBOX_ENDPOINT, NAMED_INBOX_GENERATION, NAMED_INBOX_PROJECT, NAMED_INBOX_SESSION, wait_named_inbox,
    )

    name = arguments.recipient_name
    try:
        pending = wait_named_inbox(arguments.db, recipient_name=name, timeout=arguments.timeout, poll_interval=1.0)
    except KeyboardInterrupt:
        print("inbox wait: interrupted", file=sys.stderr)
        return 130
    if pending == 0:
        if as_json:
            print(json.dumps({"ok": True, "operation": "wait", "timed_out": True, "pending": 0, "recipient": name,
                              "message": "no mail"}, sort_keys=True))
        else:
            print("no mail")
        return 0
    command = ["pitloop"]
    if getattr(arguments, "workspace_profile", None):
        command.extend(["-P", arguments.workspace_profile])
    command.extend(["inbox", "pull", "--project", NAMED_INBOX_PROJECT, "--endpoint", NAMED_INBOX_ENDPOINT,
                    "--session", NAMED_INBOX_SESSION, "--pane", name, "--generation", str(NAMED_INBOX_GENERATION),
                    "--mark-read"])
    if getattr(arguments, "_db_explicit", False):
        command.extend(["--db", str(arguments.db)])
    pull_command = shlex.join(command)
    if as_json:
        print(json.dumps({"ok": True, "operation": "wait", "timed_out": False, "pending": pending, "recipient": name,
                          "pull_command": pull_command,
                          "instruction": 'Repeat pull_command until it prints "inbox: nothing to pull".'},
                         sort_keys=True))
    else:
        print(f"{pending} pending message(s) for {name}")
        print('Repeat this command until it prints "inbox: nothing to pull":')
        print(pull_command)
    return 0


def _inbox(arguments: argparse.Namespace) -> int:
    """Run one `pitloop inbox` operation through the shared PlannerInbox service."""
    import uuid

    from .delegate_jobs import NAMED_INBOX_TTL_SEC, DeliveryRefused, PlannerInbox, named_inbox_recipient

    action = arguments.inbox_action
    as_json = bool(getattr(arguments, "json", False))
    recipient = {name: getattr(arguments, name) for name in (
        "project", "recipient_endpoint", "recipient_session", "recipient_pane", "recipient_generation",
    ) if hasattr(arguments, name)}
    identity = {name: getattr(arguments, name) for name in ("task_id", "attempt_id", "contract_fingerprint")
                if hasattr(arguments, name)}
    try:
        if action == "wait":
            return _inbox_wait(arguments, as_json)
        if action == "send":
            # Checked before PlannerInbox, so a refusal never creates or opens the database.
            named = named_inbox_recipient(arguments.recipient_name)
            if setting_disabled("DISABLE_PLANNER_NOTIFY"):
                raise DeliveryRefused("planner_notify_disabled")
        inbox = PlannerInbox(arguments.db)
        if action == "send":
            # The only caller of allow_named_inbox: named mail is pull-only, so it is exempt from intake.
            result: Any = inbox.enqueue(
                **named, event_id=f"ev-{uuid.uuid4().hex}", request_id=f"req-{uuid.uuid4().hex}",
                message=arguments.message, priority=arguments.priority, ttl_sec=NAMED_INBOX_TTL_SEC,
                allow_named_inbox=True,
            )
        elif action == "enqueue":
            # External intake: never allow_drain_internal, so a disabled config refuses new requests.
            result = inbox.enqueue(
                **recipient, **identity, event_id=arguments.event_id, request_id=arguments.request_id,
                message=arguments.message, logical_request_key=arguments.logical_request_key,
                priority=arguments.priority, ttl_sec=arguments.ttl_sec, max_attempts=arguments.max_attempts,
            )
        elif action == "pull":
            result = {"item": inbox.claim(**recipient, lease_ttl=arguments.lease_ttl)}
            item = result["item"]
            if item is not None and (arguments.confirm_receipt or arguments.mark_read):
                fence = {"claim_token": item["claim_token"], "request_id": item["request_id"], "task_id": item["task_id"],
                         "attempt_id": item["attempt_id"], "contract_fingerprint": item["contract_fingerprint"]}
                result["receipt"] = inbox.confirm_receipt(item["delivery_id"], **recipient, **fence)
                if arguments.mark_read:
                    # Accepted risk: this commits before stdout is printed; a kill in between loses the text.
                    result["action"] = inbox.submit_action(
                        item["delivery_id"], action_payload={"read": True}, **recipient, **fence)
        elif action in ("confirm-receipt", "ack", "action"):
            fence = {**recipient, **identity, "claim_token": arguments.claim_token, "request_id": arguments.request_id}
            if action == "confirm-receipt":
                result = inbox.confirm_receipt(arguments.delivery_id, **fence)
            elif action == "ack":
                result = inbox.ack(arguments.delivery_id, **fence)
            else:
                try:
                    payload = json.loads(arguments.payload)
                except json.JSONDecodeError as error:
                    raise ValueError(f"--payload must be a JSON object: {error}") from error
                result = inbox.submit_action(arguments.delivery_id, action_payload=payload, **fence)
        elif action == "status":
            result = inbox.status(project=arguments.project, delivery_id=arguments.delivery_id)
        else:
            result = inbox.reconcile(project=arguments.project)
    except (DeliveryRefused, ValueError) as refused:
        reason = refused.reason if isinstance(refused, DeliveryRefused) else str(refused)
        if as_json:
            print(json.dumps({"ok": False, "operation": action, "refused": True, "reason": reason}, sort_keys=True))
        else:
            print(f"inbox {action} refused: {reason}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps({"ok": True, "operation": action, **(result if isinstance(result, dict) else {})},
                         sort_keys=True, default=str))
        return 0
    if action == "pull":
        item = result["item"]
        if item is None:
            print("inbox: nothing to pull")
        else:
            print(f"delivery {item['delivery_id']} ({item['priority']}) request {item['request_id']}; "
                  f"lease until {item['lease_expires_at']}; claim token {item['claim_token']}")
            print(item["message"])
    elif action == "send":
        print(f"delivery {result['delivery_id']} ({result['priority']}) to {arguments.recipient_name} "
              f"request {result['request_id']}")
    elif action == "status":
        print(f"inbox: {result['outstanding']} outstanding of {len(result['items'])}")
        for item in result["items"]:
            print(f"  {item['delivery_id']} {item['status']} ({item['reason']}) age {item['age_sec']:.0f}s "
                  f"request {item['request_id']}{' needs reconciliation' if item['needs_reconciliation'] else ''}")
    elif action == "reconcile":
        print("inbox reconcile: " + ", ".join(f"{name}={count}" for name, count in result["counts"].items()))
        for change in result["changes"]:
            print(f"  {change['delivery_id']}: {change['from']} -> {change['to']} ({change['reason']})")
    else:
        print(f"inbox {action}: ok")
    return 0


def serve_stdio(
    *, db_path: Path | None = None, state_out: Path | None = None, workspace_profile: str | None = None,
) -> int:
    """Bind the MCP server to isolated protocol streams and explicit state paths."""
    from .mcp_server import PitloopMcpServer, isolate_stdio

    if workspace_profile:  # fail closed before any protocol stream is touched
        resolve_workspace_profile(explicit=workspace_profile)

    proto_in, proto_out = isolate_stdio()
    try:
        with proto_in, proto_out:
            server_kwargs: dict[str, Any] = {"db_path": db_path, "state_path": state_out}
            if workspace_profile:  # only when -P was given, so the default call shape is unchanged
                server_kwargs["workspace_profile"] = workspace_profile
            PitloopMcpServer(**server_kwargs).serve(proto_in, proto_out)
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    return 0


def _init_from_git(arguments: argparse.Namespace) -> int:
    from .profile_bootstrap import bootstrap_profile_from_git

    dest = getattr(arguments, "from_dest", None) or (Path.home() / ".config" / "pitloop" / "profile-repo")
    try:
        result = bootstrap_profile_from_git(
            arguments.from_source, dest_dir=dest, target_home=arguments.home_dir,
            apply=bool(arguments.apply) and not bool(arguments.dry_run), run_doctor=not bool(getattr(arguments, "no_doctor", False)),
        )
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    payload = result.to_dict()
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 0
    sync = payload.get("sync_report") or {}
    mode = "applied" if result.applied else "dry-run"
    planned_n = len(sync.get("planned_actions") or [])
    written_n = len(sync.get("applied_actions") or [])
    print(f"Pitloop init --from · mode={mode} · action={result.action} · dest={result.dest_dir}")
    print(f"  sync: planned={planned_n} written={written_n}")
    if result.backup_dir:
        print(f"  backup: {result.backup_dir}")
    doctor = payload.get("doctor_report")
    if isinstance(doctor, dict):
        doctor_warnings = doctor.get("warnings") or []
        print(f"  doctor: {'ok' if doctor.get('ok') else f'{len(doctor_warnings)} warning(s)'}")
        for warning in doctor_warnings:
            print(f"    - {warning}")
    elif result.applied:
        print("  doctor: skipped")
    for warning in result.warnings:
        print(f"  warning: {warning}")
    if not result.applied:
        print("  Dry run only. Rerun with --apply to clone and sync.")
    return 0


def _init(arguments: argparse.Namespace) -> int:
    import shutil
    from .harnesses import BUILTIN_HARNESS_SPECS

    if getattr(arguments, "from_source", None):
        return _init_from_git(arguments)

    models_target = getattr(arguments, "models_path", None) or default_models_path()
    config_target = getattr(arguments, "config_path", None) or default_config_path()
    assert models_target is not None
    setup_requested = any((arguments.apply, arguments.uninstall, arguments.harnesses is not None,
                           arguments.home_dir is not None))
    dry_run = bool(arguments.dry_run or (setup_requested and not arguments.apply))
    setup_result = None
    if setup_requested:
        from .universal_setup import setup_harnesses

        setup_result = setup_harnesses(
            home_dir=arguments.home_dir, pitloop_bin=arguments.pitloop_bin,
            harnesses=arguments.harnesses.split(",") if arguments.harnesses is not None else None,
            apply=arguments.apply and not arguments.dry_run, uninstall=arguments.uninstall,
            with_hooks=not arguments.no_hooks, with_mcp=not arguments.no_mcp,
            exclude_paths=arguments.exclude_paths, min_lines=arguments.min_lines,
            unified=bool(getattr(arguments, "unified", True)),
        )
    force = bool(getattr(arguments, "force", False))

    if models_target.exists() and not force:
        models_status = "kept_existing"
    elif dry_run or arguments.uninstall:
        models_status = "would_initialize"
    else:
        models_target.parent.mkdir(parents=True, exist_ok=True)
        models_target.write_text(render_default_models_toml(BUILTIN_HARNESS_SPECS), encoding="utf-8")
        models_status = "initialized"

    if config_target.exists() and not force:
        config_status = "kept_existing"
    elif dry_run or arguments.uninstall:
        config_status = "would_initialize"
    else:
        save_default_config(config_target, overwrite=force)
        config_status = "initialized"

    harnesses_found = {
        name: bool(shutil.which(name))
        for name in ("claude", "codex", "agy", "gemini")
    }
    tools_found = {
        "git": bool(shutil.which("git")),
        "python3": bool(shutil.which("python3")),
    }
    payload = {
        "dry_run": dry_run,
        "models_path": str(models_target),
        "models_status": models_status,
        "config_path": str(config_target),
        "config_status": config_status,
        "tools": tools_found,
        "harnesses": harnesses_found,
    }
    if setup_result is not None:
        payload["setup"] = setup_result
    if arguments.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        prefix = "[dry-run] " if dry_run else ""
        avail = ", ".join(k for k, v in harnesses_found.items() if v) or "none detected"
        print(
            f"{prefix}Pitloop init · models.toml={models_status} ({models_target}) · "
            f"config.json={config_status} ({config_target})\n"
            f"  tools: git={tools_found['git']} python3={tools_found['python3']} · harnesses: {avail}"
        )
        if setup_result is not None:
            for action in setup_result["actions"]:
                state = "changed" if action["changed"] else "unchanged"
                print(f"  {prefix}{action['harness']} {action['kind']}: {state} ({action['path']})")
    return 0


def _dispatch_command(arguments: argparse.Namespace) -> int:
    if arguments.command == "hook":
        return _hook(arguments)
    if arguments.command == "mcp":
        # None paths = follow the per-call profile; -P pins one profile for the whole server.
        return serve_stdio(
            db_path=arguments.db, state_out=arguments.state_out,
            workspace_profile=getattr(arguments, "workspace_profile", None),
        )
    if arguments.command == "init":
        return _init(arguments)
    if arguments.command == "sync":
        _sync(arguments)
        return 0
    if arguments.command == "status":
        return _status(arguments)
    if arguments.command == "outcomes":
        return _outcomes(arguments)
    if arguments.command == "use":
        return _use(arguments)
    if arguments.command == "cooldown":
        return _cooldown(arguments)
    if arguments.command == "stats":
        return _stats(arguments)
    if arguments.command == "jump":
        return _jump(arguments)
    if arguments.command == "watch":
        return _watch(arguments)
    if arguments.command == "cut":
        return _cut(arguments)
    if arguments.command == "update":
        return _update(arguments)
    if arguments.command == "amend":
        return _amend(arguments)
    if arguments.command == "run":
        return _run(arguments)
    if arguments.command == "pool":
        return _pool(arguments)
    if arguments.command == "event":
        return _event(arguments)
    if arguments.command == "hook-event":
        return _hook_event(arguments)
    if arguments.command == "codex-notify":
        return _codex_notify(arguments)
    if arguments.command == "hook-config":
        return _hook_config(arguments)
    if arguments.command == "verify":
        return _verify(arguments)
    if arguments.command == "review":
        return _review(arguments)
    if arguments.command == "accept":
        return _accept(arguments)
    if arguments.command == "reopen":
        return _reopen(arguments)
    if arguments.command == "hold":
        return _hold(arguments)
    if arguments.command == "unhold":
        return _unhold(arguments)
    if arguments.command in ("dismiss", "clear"):
        return _dismiss(arguments)
    if arguments.command == "clean":
        return _clean(arguments)
    if arguments.command == "tokens":
        return _tokens(arguments)
    if arguments.command == "insights":
        return _insights(arguments)
    if arguments.command == "bulk-read":
        return _bulk_read(arguments)
    if arguments.command == "exec":
        return _exec(arguments)
    if arguments.command == "lock":
        return _lock(arguments)
    if arguments.command == "shunt-guard":
        return _shunt_guard(arguments)
    if arguments.command == "route":
        return _route(arguments)
    if arguments.command == "delegate-route":
        return _delegate_route(arguments)
    if arguments.command == "delegate-run":
        return _delegate_run(arguments)
    if arguments.command == "skill-match":
        return _skill_match(arguments)
    if arguments.command == "models":
        return _models(arguments)
    if arguments.command == "harnesses":
        return _harnesses(arguments)
    if arguments.command == "audit-rules":
        return _audit_rules(arguments)
    if arguments.command == "config":
        return _config(arguments)
    if arguments.command == "tell":
        return _tell(arguments)
    if arguments.command == "logs":
        return _logs(arguments)
    if arguments.command == "diagnostics":
        return _diagnostics(arguments)
    if arguments.command == "container-reap":
        return _container_reap(arguments)
    if arguments.command == "budget-check":
        return _budget_check(arguments)
    if arguments.command == "trace":
        return _trace(arguments)
    if arguments.command == "decision":
        return _decision(arguments)
    if arguments.command == "catchup":
        return _catchup(arguments)
    if arguments.command == "arch-check":
        return _arch_check(arguments)
    if arguments.command == "autofix":
        return _autofix(arguments)
    if arguments.command == "graph":
        return _graph(arguments)
    if arguments.command == "queue":
        return _queue(arguments)
    if arguments.command == "harness-sync":
        return _harness_sync(arguments)
    if arguments.command == "doctor":
        return _doctor(arguments)
    if arguments.command == "calibrate":
        return _calibrate(arguments)
    if arguments.command == "eval":
        return _eval(arguments)
    if arguments.command == "goal":
        return _goal(arguments)
    if arguments.command == "profile":
        return _profile(arguments)
    if arguments.command == "loop":
        return _loop(arguments)
    if arguments.command == "quota":
        return _quota(arguments)
    if arguments.command == "learn":
        return _learn(arguments)
    if arguments.command == "rollover":
        return _rollover(arguments)
    if arguments.command == "inbox":
        return _inbox(arguments)
    return _list(arguments)


LEGACY_ALIASES = ("ocx", "ocx2")
# Commands that still run when the selected ledger is retired: they inspect or repair the setup.
_RETIRED_STORE_EXEMPT = frozenset({"profile", "config", "models", "harnesses", "doctor", "init"})
ALIAS_USAGE_FILENAME = "alias-usage.json"


def _invoked_legacy_alias(prog: str | None) -> str | None:
    """Return 'ocx' or 'ocx2' when this process was started under a legacy name, else None."""
    if prog == "pitloop":
        return None
    name = Path(sys.argv[0] or "").name
    if name.endswith(".exe"):
        name = name[:-4]
    return name if name in LEGACY_ALIASES else None


def _warn_legacy_alias(alias: str, route: str) -> None:
    print(
        f"warning: '{alias}' is deprecated and will be removed in v1.7; use 'pitloop {route}' instead.",
        file=sys.stderr,
    )


def _record_legacy_alias_use(alias: str, command: str | None, data_dir: Path) -> None:
    """Warn on stderr and bump a local counter keyed by alias and subcommand only.

    The counter stores no prompts, arguments, paths or other values. It never raises.
    """
    route = command or "(none)"
    _warn_legacy_alias(alias, route)
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        target = data_dir / ALIAS_USAGE_FILENAME
        lock = data_dir / (ALIAS_USAGE_FILENAME + ".lock")
        with open(lock, "a+") as lock_handle:
            try:
                import fcntl

                fcntl.flock(lock_handle, fcntl.LOCK_EX)
            except (ImportError, OSError):
                pass
            try:
                loaded = json.loads(target.read_text(encoding="utf-8"))
                counts = dict(loaded.get("counts", {})) if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                counts = {}
            key = f"{alias}:{route}"
            counts[key] = int(counts.get(key, 0)) + 1
            tmp = target.with_name(target.name + ".tmp")
            tmp.write_text(json.dumps({"schema": 1, "counts": counts}, sort_keys=True), encoding="utf-8")
            os.replace(tmp, target)
    except (OSError, ValueError, TypeError):
        pass


def _record_legacy_alias_parser_exit(alias: str, parser: argparse.ArgumentParser, argv: list[str]) -> None:
    """Record a parser-handled alias run (--help/--version) under a fixed, safe route name.

    The route is `version`, a subcommand name owned by the parser, or `help`. Argument values
    are never stored; `--db` is read only to choose where the counter file lives.
    """
    commands: set[str] = set()
    for action in getattr(parser, "_actions", []):
        choices = getattr(action, "choices", None)
        if isinstance(action, argparse._SubParsersAction) and choices:
            commands.update(str(name) for name in choices)
    route = "help"
    if "--version" in argv:
        route = "version"
    else:
        for token in argv:
            if token in commands:
                route = token
                break
    data_dir: Path | None = None
    for index, token in enumerate(argv):
        if token == "--db" and index + 1 < len(argv):
            data_dir = Path(argv[index + 1]).expanduser().parent
        elif token.startswith("--db="):
            data_dir = Path(token[len("--db="):]).expanduser().parent
    if data_dir is None:
        try:
            data_dir = default_db_path().parent
        except (OSError, ValueError):
            data_dir = Path(os.devnull).parent
    _record_legacy_alias_use(alias, route, data_dir)


_HOOK_COMMANDS = frozenset({"hook", "hook-event", "codex-notify"})
_GLOBAL_VALUE_OPTIONS = frozenset({"--logs-dir", "--db", "--state-out", "-P", "--workspace-profile", "--profile"})


def _invoked_hook_command(argv: list[str]) -> bool:
    """True when the first subcommand in argv is an installed hook command.

    Global options may come first; the ones that take a value consume the next token, so a value
    that happens to be spelled like a hook command is not mistaken for the subcommand.
    """
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            return index + 1 < len(argv) and argv[index + 1] in _HOOK_COMMANDS
        if token.startswith("-"):
            index += 2 if token in _GLOBAL_VALUE_OPTIONS else 1
            continue
        return token in _HOOK_COMMANDS
    return False


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    """Run one OCX/Pitloop command and return its process exit code."""
    legacy_alias = _invoked_legacy_alias(prog)
    try:
        # Refuse a conflicting PITLOOP_*/OCX_* pair before the parser reads a default path or
        # anything opens a store; PITLOOP_*-only settings are mirrored for legacy-only readers.
        undo = apply_setting_compat()
    except SettingConflictError as conflict:
        print(f"pitloop: {conflict}", file=sys.stderr)
        # Stderr only, no file written. A hook must never block the agent: it refuses to act and
        # exits cleanly; every other command exits 2.
        return 0 if _invoked_hook_command(list(sys.argv[1:] if argv is None else argv)) else 2
    try:
        return _main_after_compat(argv, prog, legacy_alias)
    finally:
        restore_setting_compat(undo)  # the mirror lives for this command only


def _main_after_compat(argv: list[str] | None, prog: str | None, legacy_alias: Any) -> int:
    parser = _parser(prog=prog)
    try:
        arguments = parser.parse_args(argv)
    except SystemExit as parser_exit:
        # argparse exits itself on --help/--version/subcommand --help; count those successful
        # legacy-alias runs too. Errors (non-zero exit) are not usage and stay unrecorded.
        if legacy_alias and parser_exit.code in (0, None):
            _record_legacy_alias_parser_exit(legacy_alias, parser, list(sys.argv[1:] if argv is None else argv))
        raise
    # Hooks must remain fail-open even if unrelated local configuration is broken.
    if arguments.command == "hook":
        if legacy_alias:
            _record_legacy_alias_use(legacy_alias, "hook", default_db_path().parent)
        return _hook(arguments)
    active_wp = None
    # A migration run writes only what it reports, so it leaves no usage counter or diagnostic row.
    migrates = arguments.command == "profile" and getattr(arguments, "profile_action", None) == "migrate"
    try:
        manages_registry = arguments.command == "profile" and getattr(arguments, "profile_action", None) in (
            "add", "list", "which", "remove", "presets", "migrate",
        )
        if arguments.command != "mcp" and not manages_registry:
            if arguments.command == "cut" and getattr(arguments, "repo", None):
                target_path: Path = Path(arguments.repo).expanduser()
            else:
                target_path = Path.cwd()
            active_wp = resolve_workspace_profile(
                explicit=getattr(arguments, "workspace_profile", None), target_path=target_path,
            )
        with activate_workspace_profile(active_wp):
            if arguments.command != "mcp":
                # Explicit --db/--state-out win; otherwise follow the active profile (or legacy paths).
                arguments._db_explicit = getattr(arguments, "db", None) is not None
                if getattr(arguments, "db", None) is None:
                    arguments.db = default_db_path()
                if getattr(arguments, "state_out", None) is None:
                    arguments.state_out = default_state_path()
            if legacy_alias and migrates:
                _warn_legacy_alias(legacy_alias, "profile migrate")
            elif legacy_alias:
                _record_legacy_alias_use(
                    legacy_alias, arguments.command,
                    Path(arguments.db).parent if getattr(arguments, "db", None) is not None else default_db_path().parent,
                )
            if arguments.command not in _RETIRED_STORE_EXEMPT and getattr(arguments, "db", None) is not None:
                replacement = retired_store_profile(arguments.db)
                if replacement is not None:
                    raise ProfileError(
                        f"{arguments.db} is retired: its work moved to profile {replacement!r}. "
                        f"Use 'pitloop -P {replacement} {arguments.command}' instead."
                    )
            active_custom = None
            cfg_override = getattr(arguments, "config_path", None)
            if cfg_override is None and active_wp is not None:
                cfg_override = default_config_path()
            skip_preload = (
                arguments.command == "config"
                and getattr(arguments, "init", False)
                and getattr(arguments, "overwrite", False)
            )
            if not skip_preload and cfg_override is not None:
                try:
                    if Path(cfg_override).is_file():
                        active_custom = load_config(cfg_override).harnesses
                except (ValueError, OSError):
                    # `cooldown status` is a read-only view: a broken config never hides the marks.
                    if not (
                        arguments.command == "cooldown"
                        and getattr(arguments, "cooldown_action", None) == "status"
                    ):
                        raise
                    active_custom = None
            with use_custom_harnesses(active_custom):
                return _dispatch_command(arguments)
    except (
        OSError,
        subprocess.SubprocessError,
        sqlite3.Error,
        ValueError,
        ImportError,
        WorktreeError,
        BackendError,
        TaskNotFoundError,
        InvalidTransitionError,
        VerificationError,
        CriticError,
        RoundCapError,
        ShuntError,
        DelegationRunError,
        BudgetExceededError,
        LookupError,
        DagValidationError,
        MergeQueueError,
        ProfileError,
        EnvelopeValidationError,
        LoopBreakerTripped,
    ) as error:
        if argv is None and not migrates:
            # The with-block above has exited; re-enter it so the diagnostic lands in the profile's own log.
            with activate_workspace_profile(active_wp):
                record_diagnostic(
                    "cli_error",
                    f"{type(error).__name__}: {error}",
                    command=getattr(arguments, "command", None),
                    project=getattr(arguments, "project", None),
                    task_id=getattr(arguments, "task_id", None),
                )
        print(f"OCX failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
