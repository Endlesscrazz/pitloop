from __future__ import annotations

from dataclasses import asdict, dataclass
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import time
from typing import Any, Callable

from .autonomy import record_autonomous_decision, record_human_escalation
from .backends import BackendError
from .budgets import BudgetExceededError
from .process_utils import (
    popen_group_kwargs,
    process_group_alive as _pgid_alive,
    terminate_process_group,
)
from .critic import (
    DEFAULT_MAX_DIFF_CHARS,
    CriticReport,
    RoundCapError,
    default_max_rounds_for_tier,
    list_critic_reviews,
    run_critic_review,
    save_critic_review,
    should_run_critic,
)
from .schema import ALLOWED_TRANSITIONS, ManagedTask, VerificationReport
from .state_machine import InvalidTransitionError, TaskStateMachine
from .verifier import (
    DEFAULT_REVIEW_EXCLUDES,
    get_review_diff,
    resolve_task_diff_range,
    run_verification,
    save_verification,
)

_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_AUTO_REPAIR_ROUNDS = 2


@dataclass(frozen=True)
class AutoFixResult:
    project: str
    task_id: str
    passed: bool
    rounds_used: int
    final_state: str
    escalation_id: int | None
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _advance_legal(machine: TaskStateMachine, task: ManagedTask, target: str, source: str) -> ManagedTask:
    if task.state == target:
        return task
    if target not in ALLOWED_TRANSITIONS.get(task.state, frozenset()):
        if "running" in ALLOWED_TRANSITIONS.get(task.state, frozenset()):
            task = machine.transition_task(
                task.project, task.task_id, "running",
                source=source, reason=f"entering {target}",
            )
    return machine.transition_task(
        task.project, task.task_id, target,
        source=source, reason=f"started {target}",
    )


def _read_head_sha(worktree: Path) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "--verify", "HEAD^{commit}"],
            capture_output=True, text=True, timeout=5.0,
        )
        cand = res.stdout.strip()
        if res.returncode == 0 and _SHA40_RE.fullmatch(cand):
            return cand
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _is_strict_ancestor(worktree: Path, older_sha: str, newer_sha: str) -> bool:
    if older_sha == newer_sha:
        return False
    try:
        res = subprocess.run(
            ["git", "-C", str(worktree), "merge-base", "--is-ancestor", older_sha, newer_sha],
            capture_output=True, timeout=5.0,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def run_process_group_bounded(
    command: list[str] | str,
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
    shell: bool = False,
    timeout_sec: float = 300.0,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.Popen(
        command,
        shell=shell,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **popen_group_kwargs(),
    )
    try:
        out, err = proc.communicate(input=stdin_text, timeout=timeout_sec)
        return subprocess.CompletedProcess(command, int(proc.returncode or 0), out, err)
    except BaseException:
        terminate_process_group(proc)
        raise
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def run_guarded_host_repair(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_text: str | None = None,
    timeout_sec: float = 300.0,
) -> int:
    res = run_process_group_bounded(
        command, cwd=cwd, env=env, stdin_text=stdin_text, shell=False, timeout_sec=timeout_sec
    )
    return res.returncode


def build_repair_prompt(
    task: ManagedTask,
    *,
    round_num: int,
    max_rounds: int,
    verification: VerificationReport | None = None,
    critic: CriticReport | None = None,
) -> str:
    parts = [
        f"# OCX Auto-Repair Pass {round_num}/{max_rounds} - {task.project}/{task.task_id}",
        f"Goal: {task.goal}",
    ]
    if task.allowed_paths:
        parts.append(f"Allowed paths: {', '.join(task.allowed_paths)}")

    if verification is not None and not verification.passed:
        parts.append("\n## Stage 1 Deterministic Failures (fix and commit):")
        for check in verification.checks:
            if not check.passed:
                parts.append(f"- [{check.name}] {check.summary}")
                if check.output_excerpt:
                    parts.append(f"```\n{check.output_excerpt[:1200]}\n```")

    if critic is not None and critic.blockers:
        parts.append("\n## Stage 2 Critic Blockers (fix root cause, add/run targeted test, and commit):")
        for idx, b in enumerate(critic.blockers, 1):
            loc = f"{b.file_path}:{b.line_number}" if b.file_path and b.line_number else (b.file_path or "repo")
            parts.append(f"{idx}. [{loc}] {b.title}: {b.detail}")
            if b.suggested_fix:
                parts.append(f"   Suggested fix: {b.suggested_fix}")

    parts.append(
        "\nCommit your minimal fix cleanly on the current task branch and leave `git status --porcelain` clean."
    )
    return "\n".join(parts) + "\n"


def _escalate_autofix(
    machine: TaskStateMachine,
    current: ManagedTask,
    *,
    rounds_used: int,
    fail_summary: str,
) -> AutoFixResult:
    updated = machine.transition_task(
        current.project,
        current.task_id,
        "needs_you",
        source="autofix:cap",
        reason=f"Stuck after {rounds_used} auto-fix rounds: {fail_summary[:120]}",
    )
    esc = record_human_escalation(
        machine.connection,
        actor="ocx-autofix",
        category="stuck_r3",
        project=current.project,
        task_id=current.task_id,
        summary=f"{current.task_id} did not converge after {rounds_used} repair rounds ({fail_summary[:100]})",
        option_a=f"Inspect {current.task_id} worktree and guide worker",
        option_b=f"Revert/drop {current.task_id} from wave",
        recommended="A",
    )
    return AutoFixResult(
        project=updated.project,
        task_id=updated.task_id,
        passed=False,
        rounds_used=rounds_used,
        final_state=updated.state,
        escalation_id=esc.decision_id,
        summary=fail_summary,
    )


def run_autofix_loop(
    machine: TaskStateMachine,
    task: ManagedTask,
    *,
    repair_dispatcher: Callable[[ManagedTask, str, int], int],
    max_rounds: int = MAX_AUTO_REPAIR_ROUNDS,
    override_reason: str | None = None,
    budget_enforcer: Callable[[ManagedTask], Any] | None = None,
    verify_fn: Callable[[ManagedTask], VerificationReport] = run_verification,
    critic_fn: Callable[..., CriticReport] = run_critic_review,
    custom_harnesses: dict[str, Any] | None = None,
) -> AutoFixResult:
    if type(max_rounds) is not int or max_rounds < 0:
        raise ValueError("max_rounds must be a non-negative integer")
    if max_rounds > MAX_AUTO_REPAIR_ROUNDS and not (override_reason and override_reason.strip()):
        raise RoundCapError(
            f"max_rounds ({max_rounds}) exceeds automated 2-repair hard cap ({MAX_AUTO_REPAIR_ROUNDS}). "
            "Pass --override '<reason>' to authorize extra repair passes."
        )
    if task.state in ("archived", "held"):
        raise InvalidTransitionError(f"Cannot run autofix on task in state {task.state!r}")

    current = task
    rounds_used = 0
    tier_critic_cap = default_max_rounds_for_tier(current.tier)

    for attempt in range(max_rounds + 1):
        if budget_enforcer is not None:
            try:
                budget_enforcer(current)
            except BudgetExceededError as exc:
                refreshed = machine.get_task(current.project, current.task_id) or current
                return AutoFixResult(
                    project=refreshed.project,
                    task_id=refreshed.task_id,
                    passed=False,
                    rounds_used=rounds_used,
                    final_state=refreshed.state,
                    escalation_id=None,
                    summary=str(exc),
                )

        current = _advance_legal(machine, current, "verifying", source="autofix:verify")
        v_report = verify_fn(current)
        save_verification(machine.connection, v_report)
        machine.connection.commit()

        c_report: CriticReport | None = None
        if v_report.passed:
            needs_critic, skip_note = should_run_critic(current.tier)
            if not needs_critic:
                updated = machine.transition_task(
                    current.project, current.task_id, "ready_to_merge",
                    source="autofix:pass", reason=skip_note,
                )
                return AutoFixResult(
                    project=updated.project, task_id=updated.task_id, passed=True,
                    rounds_used=rounds_used, final_state=updated.state,
                    escalation_id=None, summary=skip_note,
                )

            prior_reviews = list_critic_reviews(machine.connection, current.project, current.task_id)
            max_prior = max((int(r.get("round_num", 0)) for r in prior_reviews), default=0)
            next_critic_round = max(current.review_rounds, max_prior) + 1

            if next_critic_round > tier_critic_cap and not (override_reason and override_reason.strip()):
                return _escalate_autofix(
                    machine,
                    current,
                    rounds_used=rounds_used,
                    fail_summary=f"Critic round {next_critic_round} exceeds automated tier {current.tier} cap ({tier_critic_cap})",
                )

            current = _advance_legal(machine, current, "reviewing", source="autofix:review")
            wt = Path(current.worktree) if current.worktree else Path(current.repo_root)
            base_sha, head_sha = resolve_task_diff_range(
                wt, base_ref=current.base_ref, base_sha=current.base_sha
            )
            diff_meta: dict[str, Any] = {}
            diff_text = get_review_diff(
                wt, base_sha, head_sha, context_lines=3, exclude_globs=DEFAULT_REVIEW_EXCLUDES,
                max_diff_chars=DEFAULT_MAX_DIFF_CHARS, metadata_out=diff_meta,
            )
            diff_rename_mode = diff_meta.get("diff_rename_mode", "no_renames")
            if not diff_text.strip():
                diff_text = "# Excluded evidence/snapshot files only\n"

            try:
                cr_kwargs: dict[str, Any] = {
                    "base_sha": base_sha,
                    "head_sha": head_sha,
                    "diff_text": diff_text,
                    "round_num": next_critic_round,
                    "max_rounds": tier_critic_cap,
                    "override_reason": override_reason,
                }
                if critic_fn is run_critic_review and custom_harnesses is not None:
                    cr_kwargs["custom_harnesses"] = custom_harnesses
                # A wrapped critic (the CLI's governed one) must disclose a rename fallback too.
                if critic_fn is run_critic_review or diff_rename_mode == "rename_fallback":
                    cr_kwargs["diff_rename_mode"] = diff_rename_mode
                    cr_kwargs["diff_renames"] = list(diff_meta.get("diff_renames", ()))
                c_report = critic_fn(current, **cr_kwargs)
            except RoundCapError as exc:
                return _escalate_autofix(
                    machine, current, rounds_used=rounds_used, fail_summary=str(exc)
                )

            save_critic_review(machine.connection, c_report)
            machine.connection.commit()

            if c_report.verdict == "approve":
                updated = machine.transition_task(
                    current.project, current.task_id, "ready_to_merge",
                    source="autofix:approve",
                    reason=f"Auto-verified + R{c_report.round_num} approved ({len(c_report.notes)} notes)",
                    review_rounds=max(current.review_rounds, c_report.round_num),
                    last_review_lane=c_report.reviewer,
                )
                return AutoFixResult(
                    project=updated.project, task_id=updated.task_id, passed=True,
                    rounds_used=rounds_used, final_state=updated.state,
                    escalation_id=None, summary=updated.reason or "approved",
                )

            current = machine.transition_task(
                current.project, current.task_id, "reviewing",
                source="autofix:critic-result",
                reason=f"R{c_report.round_num} {c_report.verdict}",
                review_rounds=max(current.review_rounds, c_report.round_num),
                last_review_lane=c_report.reviewer,
            )
            if c_report.round_num >= tier_critic_cap and not (override_reason and override_reason.strip()):
                return _escalate_autofix(
                    machine,
                    current,
                    rounds_used=rounds_used,
                    fail_summary=f"R{c_report.round_num} hit tier {current.tier} critic cap ({len(c_report.blockers)} blockers): {c_report.summary}",
                )

        if attempt >= max_rounds:
            fail_summary = (
                c_report.summary
                if (c_report is not None and c_report.verdict != "approve")
                else "Stage 1 verification still failing after max auto-fix rounds"
            )
            return _escalate_autofix(
                machine, current, rounds_used=rounds_used, fail_summary=fail_summary
            )

        if budget_enforcer is not None:
            try:
                budget_enforcer(current)
            except BudgetExceededError as exc:
                refreshed = machine.get_task(current.project, current.task_id) or current
                return AutoFixResult(
                    project=refreshed.project,
                    task_id=refreshed.task_id,
                    passed=False,
                    rounds_used=rounds_used,
                    final_state=refreshed.state,
                    escalation_id=None,
                    summary=str(exc),
                )

        rounds_used += 1
        repair_prompt = build_repair_prompt(
            current,
            round_num=rounds_used,
            max_rounds=max_rounds,
            verification=None if v_report.passed else v_report,
            critic=c_report,
        )
        current = _advance_legal(machine, current, "running", source="autofix:repair")
        wt = Path(current.worktree) if current.worktree else Path(current.repo_root)
        before_sha = _read_head_sha(wt)

        try:
            exit_code = repair_dispatcher(current, repair_prompt, rounds_used)
        except (subprocess.TimeoutExpired, OSError, BackendError, RuntimeError) as exc:
            return _escalate_autofix(
                machine,
                current,
                rounds_used=rounds_used,
                fail_summary=f"Repair pass {rounds_used} failed to execute ({type(exc).__name__}: {exc})",
            )

        after_sha = _read_head_sha(wt)
        if before_sha and after_sha and after_sha != before_sha and _is_strict_ancestor(wt, before_sha, after_sha):
            quoted_wt = shlex.quote(str(wt))
            record_autonomous_decision(
                machine.connection,
                actor="project-planner",
                tier="tier_a",
                category="auto_repair",
                project=current.project,
                task_id=current.task_id,
                summary=f"Auto-fix round {rounds_used}/{max_rounds} committed {before_sha[:8]}..{after_sha[:8]} (exit {exit_code})",
                undo_cmd=f"git -C {quoted_wt} revert --no-edit {before_sha}..{after_sha}",
            )

    raise RuntimeError("Unreachable autofix state")
