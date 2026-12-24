"""Shared dataclasses, SQLite DDL, and state.json v1 contract for OCX."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterator, Literal
import functools
import os
import sqlite3

from .workspace_profiles import get_active_workspace_profile

TaskState = Literal["needs_you", "ready_to_merge", "running", "failed"]
LifecycleState = Literal[
    "queued",
    "running",
    "verifying",
    "reviewing",
    "ready_to_merge",
    "held",
    "needs_you",
    "failed",
    "archived",
]
ExecutorKind = str

STATE_VERSION = 1

LIFECYCLE_TO_UI_STATE: dict[str, TaskState | None] = {
    "queued": "running",
    "running": "running",
    "verifying": "running",
    "reviewing": "running",
    "needs_you": "needs_you",
    "ready_to_merge": "ready_to_merge",
    "held": "running",
    "failed": "failed",
    "archived": None,
}

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "held", "needs_you", "failed", "archived"}),
    "running": frozenset({"verifying", "reviewing", "ready_to_merge", "held", "needs_you", "failed", "archived"}),
    "verifying": frozenset({"reviewing", "ready_to_merge", "held", "running", "needs_you", "failed", "archived"}),
    "reviewing": frozenset({"ready_to_merge", "held", "running", "needs_you", "failed", "archived"}),
    "needs_you": frozenset({"running", "verifying", "reviewing", "ready_to_merge", "held", "failed", "archived"}),
    "failed": frozenset({"running", "held", "needs_you", "archived"}),
    "ready_to_merge": frozenset({"running", "verifying", "reviewing", "held", "needs_you", "archived"}),
    "held": frozenset({"running", "verifying", "reviewing", "ready_to_merge", "needs_you", "failed", "archived"}),
    "archived": frozenset(),
}

DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / "ocx"
DEFAULT_LOGS_DIR = Path.home() / ".claude" / "logs"


def _setting(suffix: str) -> str | None:
    """Unified PITLOOP_<suffix> / OCX_<suffix> lookup (refuses a conflicting pair)."""
    from pitloop.config import resolve_setting

    return resolve_setting(suffix)


def default_db_path() -> Path:
    env_val = _setting("DB_PATH")
    if env_val:
        return Path(env_val).expanduser()
    profile = get_active_workspace_profile()
    return profile.db_path if profile is not None else DEFAULT_DATA_DIR / "ocx.db"


def default_state_path() -> Path:
    env_val = _setting("STATE_PATH")
    if env_val:
        return Path(env_val).expanduser()
    profile = get_active_workspace_profile()
    return profile.state_path if profile is not None else DEFAULT_DATA_DIR / "state.json"


def default_logs_dir() -> Path:
    env_val = _setting("LOGS_DIR")
    return Path(env_val).expanduser() if env_val else DEFAULT_LOGS_DIR


@dataclass(frozen=True)
class LaunchEvent:
    line_hash: str
    ts: str
    project: str
    task_id: str
    executor: str
    model: str
    base_main: str | None = None
    runtime: str | None = None
    dryrun: bool = False


@dataclass(frozen=True)
class DispatchEvent:
    line_hash: str
    ts: str
    event: Literal["start", "exit"]
    run_id: str
    role: str | None = None
    project: str | None = None
    task_id: str | None = None
    lane: str | None = None
    worktree: str | None = None
    tier: int | None = None
    risk: str | None = None
    exit_code: int | None = None
    epoch_sec: float | None = None


@dataclass(frozen=True)
class ReviewEvent:
    line_hash: str
    ts: str
    event: Literal["launch", "attest", "override"]
    project: str
    task_id: str
    reviewer: str | None = None
    account: str | None = None
    model: str | None = None
    effort: str | None = None
    base_sha: str | None = None
    candidate_sha: str | None = None
    worktree: str | None = None
    exit_code: int | None = None
    served_run: str | None = None
    approval: str | None = None
    round_num: int | None = None


@dataclass(frozen=True)
class CutEvent:
    line_hash: str
    ts: str
    project: str
    task_id: str
    run_id: str
    repo_root: str | None = None
    worktree: str | None = None
    ref: str | None = None
    base_sha: str | None = None


@dataclass(frozen=True)
class HerdrAgent:
    pane_id: str
    agent: str
    agent_status: str
    cwd: str
    workspace_id: str = ""
    tab_id: str = ""
    focused: bool = False
    title: str = ""
    # The Herdr session that reported this agent ("" when unknown: a legacy, sessionless read).
    session: str = ""


@dataclass(frozen=True)
class TaskContract:
    task_id: str
    project: str
    repo_root: str
    goal: str
    base_ref: str = "main"
    base_sha: str | None = None
    branch: str | None = None
    worktree: str | None = None
    acceptance_cmd: str | None = None
    allowed_paths: tuple[str, ...] = ()
    tier: int = 2
    executor: ExecutorKind = "claude"
    model: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["allowed_paths"] = list(self.allowed_paths)
        return payload


@dataclass(frozen=True)
class ManagedTask:
    project: str
    task_id: str
    repo_root: str
    branch: str
    base_ref: str
    base_sha: str | None
    worktree: str | None
    goal: str
    acceptance_cmd: str | None
    allowed_paths: tuple[str, ...]
    tier: int
    executor: str
    model: str
    state: LifecycleState
    herdr_pane_id: str | None
    herdr_agent: str | None
    herdr_state: str | None
    backend: str | None
    review_rounds: int
    last_review_lane: str | None
    reason: str | None
    created_at: str
    updated_at: str
    started_at: str | None
    completed_at: str | None
    domain: str | None = None
    complexity_score: int | None = None
    profile: str | None = None
    effort: str | None = None
    routing_reason: str | None = None
    planner_pane_id: str | None = None
    planner_session: str | None = None
    attempt_id: int = 1
    merged_at: str | None = None
    resolution: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["allowed_paths"] = list(self.allowed_paths)
        return payload


@dataclass(frozen=True)
class TaskEventRecord:
    event_id: int
    project: str
    task_id: str
    from_state: str | None
    to_state: str
    source: str
    reason: str | None
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LaunchPlan:
    executor: ExecutorKind
    model: str
    argv: tuple[str, ...]
    env: dict[str, str]
    cwd: str
    prompt_path: str | None = None
    herdr_kind: str = "claude"
    herdr_args: tuple[str, ...] = ()
    prompt_text: str | None = None
    herdr_prompt_slot: tuple[int, int] | None = None


@dataclass(frozen=True)
class BackendHandle:
    backend: str
    pane_id: str | None = None
    pid: int | None = None
    container_id: str | None = None
    exit_code: int | None = None
    message: str = ""
    # The Herdr session that owns pane_id, when the backend knows it (never guessed).
    session: str | None = None
    # Decoded tail of the worker's output; filled only by an opt-in captured subprocess launch.
    stdout: str = ""
    stderr: str = ""



@dataclass(frozen=True)
class SecretFinding:
    path: str
    line_number: int
    rule: str
    redacted_snippet: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    command: str | None
    exit_code: int
    duration_sec: float
    summary: str
    output_excerpt: str = ""
    log_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if payload.get("log_path") is None:
            payload.pop("log_path", None)
        return payload


@dataclass(frozen=True)
class VerificationReport:
    project: str
    task_id: str
    base_sha: str
    head_sha: str
    passed: bool
    checks: tuple[CheckResult, ...]
    secret_findings: tuple[SecretFinding, ...]
    scope_violations: tuple[str, ...]
    changed_files: tuple[str, ...]
    duration_sec: float
    created_at: str
    patch_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "project": self.project,
            "task_id": self.task_id,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "passed": self.passed,
            "checks": [item.to_dict() for item in self.checks],
            "secret_findings": [item.to_dict() for item in self.secret_findings],
            "scope_violations": list(self.scope_violations),
            "changed_files": list(self.changed_files),
            "duration_sec": self.duration_sec,
            "created_at": self.created_at,
        }
        if self.patch_id is not None:
            payload["patch_id"] = self.patch_id
        return payload


@dataclass(frozen=True)
class CriticFinding:
    severity: Literal["blocker", "note"]
    category: str
    file_path: str | None
    line_number: int | None
    title: str
    detail: str
    suggested_fix: str | None = None
    action: Literal["fix", "ask", "no_action"] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if payload.get("action") is None:
            payload.pop("action", None)
        return payload


@dataclass(frozen=True)
class CriticReport:
    project: str
    task_id: str
    round_num: int
    reviewer: ExecutorKind
    model: str
    base_sha: str
    head_sha: str
    verdict: Literal["approve", "changes_requested", "error"]
    blockers: tuple[CriticFinding, ...]
    notes: tuple[CriticFinding, ...]
    summary: str
    duration_sec: float
    created_at: str
    override_reason: str | None = None
    reviewed_files: tuple[str, ...] = ()
    review_mode: Literal["full", "delta"] = "full"
    prior_head_sha: str | None = None
    downgraded_count: int = 0
    # Captured when the review started, so a review that outlives a contract change cannot count.
    attempt_id: int | None = None
    contract_fingerprint: str | None = None
    # CP02: the scoped human authorization that let this round run past the cap.
    review_auth_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "project": self.project,
            "task_id": self.task_id,
            "round_num": self.round_num,
            "reviewer": self.reviewer,
            "model": self.model,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "verdict": self.verdict,
            "blockers": [item.to_dict() for item in self.blockers],
            "notes": [item.to_dict() for item in self.notes],
            "summary": self.summary,
            "duration_sec": self.duration_sec,
            "created_at": self.created_at,
            "override_reason": self.override_reason,
        }
        if self.reviewed_files:
            payload["reviewed_files"] = list(self.reviewed_files)
        if self.review_mode != "full":
            payload["review_mode"] = self.review_mode
        if self.prior_head_sha is not None:
            payload["prior_head_sha"] = self.prior_head_sha
        if self.downgraded_count > 0:
            payload["downgraded_count"] = self.downgraded_count
        if self.attempt_id is not None:
            payload["attempt_id"] = self.attempt_id
        if self.contract_fingerprint is not None:
            payload["contract_fingerprint"] = self.contract_fingerprint
        if self.review_auth_id is not None:
            payload["review_auth_id"] = self.review_auth_id
        return payload


@dataclass(frozen=True)
class TaskSnapshot:
    task_id: str
    project: str
    state: TaskState
    executor: str
    model: str
    worktree: str | None
    herdr_pane_id: str | None
    herdr_agent: str | None
    herdr_state: str | None
    review_rounds: int
    last_review_lane: str | None
    last_event_at: str
    elapsed_sec: int | None
    summary: str
    # CP03 runtime binding (session-qualified bindings only); omitted from to_dict when unset so
    # snapshots of unbound and legacy sessionless tasks stay byte-identical.
    herdr_session: str | None = None
    binding_version: int | None = None
    runtime_health: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        for name in ("herdr_session", "binding_version", "runtime_health"):
            if payload.get(name) is None:
                payload.pop(name, None)
        return payload



@dataclass(frozen=True)
class TokenSummary:
    today_total_tokens: int = 0
    today_input_tokens: int = 0
    today_cache_read_tokens: int = 0
    today_output_tokens: int = 0
    cache_hit_ratio: float = 0.0
    shunt_tokens_saved: int = 0
    # None means the producer did not report freshness; it never means "fresh".
    freshness_status: str | None = None
    last_synced_at: str | None = None
    excluded_foreign_rows: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ShuntDecision:
    allowed: bool
    action: Literal["pass", "block_redirect"]
    tool_name: str
    file_path: str | None
    line_count: int
    reason: str
    redirect_command: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RouteRecommendation:
    recommended: ExecutorKind
    confidence: Literal["low", "medium", "high"]
    reason: str
    claude_score: float
    codex_score: float
    claude_runs: int
    codex_runs: int
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "recommended": self.recommended,
            "confidence": self.confidence,
            "reason": self.reason,
            "claude_score": self.claude_score,
            "codex_score": self.codex_score,
            "claude_runs": self.claude_runs,
            "codex_runs": self.codex_runs,
            "metrics": dict(self.metrics),
        }


@dataclass(frozen=True)
class RuleAuditItem:
    rule_id: str
    category: str
    samples: int
    hits: int
    hit_rate: float
    status: Literal["security_invariant", "keep", "tune", "prune_candidate"]
    recommendation: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ContainerSpec:
    image: str = "python:3.12-slim"
    memory: str = "2g"
    cpus: str = "2"
    pids_limit: int = 256
    network: str = "none"
    lease_seconds: int = 3600

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BudgetSpec:
    enabled: bool = False
    max_total_tokens: int = 5_000_000
    max_cost_usd: float = 10.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BudgetStatus:
    project: str
    task_id: str
    enabled: bool
    within_budget: bool
    total_tokens: int
    max_total_tokens: int
    estimated_cost_usd: float
    max_cost_usd: float
    reason: str
    telemetry_status: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TraceSpan:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    kind: str
    start_time_unix_nano: int
    end_time_unix_nano: int
    status_code: Literal["OK", "ERROR", "UNSET"]
    attributes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "name": self.name,
            "kind": self.kind,
            "start_time_unix_nano": self.start_time_unix_nano,
            "end_time_unix_nano": self.end_time_unix_nano,
            "status_code": self.status_code,
            "attributes": dict(self.attributes),
        }


@dataclass(frozen=True)
class ReviewSpec:
    """Review policy: per-tier round caps and evidence-bloat thresholds."""

    max_rounds_by_tier: dict[int, int] = field(default_factory=lambda: {1: 1, 2: 2, 3: 3})
    evidence_bloat_ratio: float = 5.0
    evidence_bloat_min_files: int = 25
    enforce_opposite_vendor: bool = False
    # Tiers a human `pitloop accept` waiver may admit; Tier 3 only when configured explicitly.
    allow_human_waiver_tiers: tuple[int, ...] = (1, 2)
    # Contract-level minimum: every critic run must report coverage of all changed files.
    require_coverage: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "max_rounds_by_tier": {str(k): int(v) for k, v in sorted(self.max_rounds_by_tier.items())},
            "evidence_bloat_ratio": float(self.evidence_bloat_ratio),
            "evidence_bloat_min_files": int(self.evidence_bloat_min_files),
        }
        if self.enforce_opposite_vendor:  # emitted only when set, so default configs round-trip unchanged
            payload["enforce_opposite_vendor"] = True
        if tuple(self.allow_human_waiver_tiers) != (1, 2):  # same round-trip rule as above
            payload["allow_human_waiver_tiers"] = [int(t) for t in self.allow_human_waiver_tiers]
        if self.require_coverage:
            payload["require_coverage"] = True
        return payload


@dataclass(frozen=True)
class OverrideSpec:
    """Paths where a `pitloop use` override never applies (unless it was created with --all)."""

    exclude_paths: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"exclude_paths": list(self.exclude_paths)}


@dataclass(frozen=True)
class HooksSpec:
    """Per-profile switches for the universal harness hooks."""

    enabled: bool = True
    rollover_enabled: bool = True
    git_prompt_footer: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload = {"enabled": self.enabled, "rollover_enabled": self.rollover_enabled}
        if self.git_prompt_footer:  # emitted only when set, so default configs round-trip unchanged
            payload["git_prompt_footer"] = True
        return payload


@dataclass(frozen=True)
class McpSpec:
    """Per-profile policy for the MCP tool surface."""

    enabled: bool = True
    require_allowed_paths: bool = False
    require_acceptance: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "require_allowed_paths": self.require_allowed_paths,
            "require_acceptance": self.require_acceptance,
        }


@dataclass(frozen=True)
class RolloverSpec:
    threshold_pct: int = 50
    extra_context_files: tuple[str, ...] = ()
    ctx_file_prefixes: tuple[str, ...] = ()
    handoff_dirs: tuple[str, ...] = ()
    context_window_tokens: int = 0
    max_context_tokens: int = 0  # absolute ceiling beside threshold_pct; 0 = disabled

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "threshold_pct": int(self.threshold_pct),
            "extra_context_files": list(self.extra_context_files),
            "ctx_file_prefixes": list(self.ctx_file_prefixes),
            "handoff_dirs": list(self.handoff_dirs),
            "context_window_tokens": int(self.context_window_tokens),
        }
        if self.max_context_tokens > 0:
            payload["max_context_tokens"] = int(self.max_context_tokens)
        return payload


@dataclass(frozen=True)
class RoleBoundariesSpec:
    enabled: bool = False
    workspace_root: str = ""
    master_dirs: tuple[str, ...] = ()
    projects_dir: str = ""
    master_only_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "master_dirs": list(self.master_dirs),
                "master_only_files": list(self.master_only_files)}


@dataclass(frozen=True)
class EscalationGateSpec:
    enabled: bool = False
    target_pattern: str = ""
    required_tags: tuple[str, ...] = ()
    max_words: int = 180
    block_patterns: tuple[str, ...] = ()
    exempt_tags: tuple[str, ...] = ()
    master_blocked_target_pattern: str = ""
    shell_target_pattern: str = ""
    inbox_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "required_tags": list(self.required_tags),
                "block_patterns": list(self.block_patterns), "exempt_tags": list(self.exempt_tags)}


DEFAULT_POOL_PANE_REASON = ("Do not close executor pool panes. "
                            "Release the slot with 'pitloop clean <task_id>' instead.")


@dataclass(frozen=True)
class PoolPanesRulesSpec:
    """Profile text for the pool-pane guard; config.json still switches the guard on or off."""

    deny_reason: str = DEFAULT_POOL_PANE_REASON


@dataclass(frozen=True)
class SubagentTierPatternsSpec:
    """Regex sources; flags go inline, for example (?i)."""

    frontier_reason: str
    standard_reason: str
    routine_description: str
    judgment_description: str
    malformed_model: str
    frontier_model: str
    cheap_model: str


@dataclass(frozen=True)
class SubagentTierRulesSpec:
    invoke_subagent_exempt_types: tuple[str, ...]
    invoke_subagent_require_explicit_model: bool
    invoke_subagent_block_self_type: str
    invoke_subagent_restricted_research_type: str
    invoke_subagent_restricted_research_models: tuple[str, ...]
    claude_frontier_exempt_prefixes: tuple[str, ...]
    claude_fork_type: str
    claude_inheriting_types: tuple[str, ...]
    claude_explore_type: str
    claude_general_types: tuple[str, ...]
    claude_lens_prefix: str


@dataclass(frozen=True)
class SubagentTierMessagesSpec:
    invoke_explicit_model: str
    invoke_block_self: str
    invoke_restricted_research: str
    malformed_model: str
    frontier_reason_required: str
    routine_fork: str
    explicit_model_required: str
    routine_explore: str
    routine_lens: str


@dataclass(frozen=True)
class SubagentTierSpec:
    patterns: SubagentTierPatternsSpec
    rules: SubagentTierRulesSpec
    messages: SubagentTierMessagesSpec


@dataclass(frozen=True)
class GuardrailRulesSpec:
    """Parsed guardrail_rules.toml; has no on/off switches (config.json owns those).

    subagent_tier is None when the tier rules are unusable; error then says why, and an
    enabled subagent tier guard denies subagent calls only.
    """

    pool_panes: PoolPanesRulesSpec = field(default_factory=PoolPanesRulesSpec)
    subagent_tier: SubagentTierSpec | None = None
    source: str = ""
    error: str = ""
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True)
class RolloverPolicySpec:
    """Workflow text for rollover; config.json rollover.handoff_dirs stays the only handoff authority."""

    generic_role_tokens: tuple[str, ...] = ()
    request_handoff_template: str = ""
    resume_nudge_template: str = ""
    session_start_prefix_template: str = ""
    fallback_warning_template: str = ""
    fallback_next_actions: tuple[str, ...] = ()


@dataclass(frozen=True)
class TokensPolicySpec:
    codex_sessions_dirs: tuple[str, ...] = ()
    projects_subroots: tuple[str, ...] = ()


@dataclass(frozen=True)
class TopologyPolicySpec:
    default_actor: str = "planner"
    recommendation_label: str = "Planner recommends"


@dataclass(frozen=True)
class SkillsPolicySpec:
    global_dir: str = ""
    canonical_dir: str = ""


@dataclass(frozen=True)
class ArchSyncPolicySpec:
    status_filename: str = ""
    north_star_path: str = ""
    project_dirs: tuple[str, ...] = ()
    extra_project_subdirs: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkflowPolicySpec:
    """Parsed workflow.toml; every field has a neutral default so hook paths never fail."""

    rollover: RolloverPolicySpec = field(default_factory=RolloverPolicySpec)
    tokens: TokensPolicySpec = field(default_factory=TokensPolicySpec)
    topology: TopologyPolicySpec = field(default_factory=TopologyPolicySpec)
    skills: SkillsPolicySpec = field(default_factory=SkillsPolicySpec)
    arch_sync: ArchSyncPolicySpec = field(default_factory=ArchSyncPolicySpec)
    source: str = ""
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True)
class GuardrailsSpec:
    secrets_enabled: bool = False
    git_enabled: bool = False
    protected_branches: tuple[str, ...] = ("main", "master")
    protected_remote_patterns: tuple[str, ...] = ("wave/*", "release/*", "stage/*", "integ/*")
    allow_push_main_repos: tuple[str, ...] = ()
    role_boundaries: RoleBoundariesSpec = field(default_factory=RoleBoundariesSpec)
    escalation_gate: EscalationGateSpec = field(default_factory=EscalationGateSpec)
    required_commit_email_domain: str = ""
    deny_all_force_push: bool = False
    fire_log_path: str = ""
    rule_id_map: dict[str, str] = field(default_factory=dict)
    protect_pool_panes: bool = False
    subagent_tier_enabled: bool = False
    # Loaded from guardrail_rules.toml beside config.json; never part of config.json itself.
    rules: GuardrailRulesSpec | None = field(default=None, compare=False, repr=False)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload.pop("rules", None)
        return {**payload, "protected_branches": list(self.protected_branches),
                "protected_remote_patterns": list(self.protected_remote_patterns),
                "allow_push_main_repos": list(self.allow_push_main_repos),
                "rule_id_map": dict(self.rule_id_map),
                "role_boundaries": self.role_boundaries.to_dict(),
                "escalation_gate": self.escalation_gate.to_dict()}


@dataclass(frozen=True)
class ProjectConfig:
    """Resolved opt-in runtime knobs for one project; the defaults keep legacy behavior."""

    executor_mcp_allowlist: tuple[str, ...] = ()
    verify_load_threshold: float | None = None
    verify_load_workers: int | None = None
    browser_mcp_server: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = {"executor_mcp_allowlist": list(self.executor_mcp_allowlist),
                   "verify_load_threshold": self.verify_load_threshold,
                   "verify_load_workers": self.verify_load_workers}
        if self.browser_mcp_server:
            payload["browser_mcp_server"] = self.browser_mcp_server
        return payload


@dataclass(frozen=True)
class OcxConfig:
    master_always_on: bool = True
    fresh_hours: int = 24
    ready_window_hours: int = 6
    max_card_rows: int = 5
    shunt_enabled: bool = True
    shunt_min_lines: int = 400
    shunt_worker_model: str = "claude-haiku-4-5"
    shunt_worker_harness: str = "claude"
    shunt_max_inline_prompt_bytes: int = 4096
    default_executor: ExecutorKind = "claude"
    default_tier: int = 2
    default_pool_session: str = ""
    default_pool_tab: str = ""
    default_executor_mcp_allowlist: tuple[str, ...] = ()
    default_require_acceptance: bool | None = None
    default_acceptance_cmd: str | None = None
    # Optional reactive quota failover settings (read by later packets; they switch nothing alone).
    default_failover_executors: tuple[str, ...] = ()
    default_failover_cooldown_sec: int = 1800
    projects: dict[str, dict[str, Any]] = field(default_factory=dict)
    container: ContainerSpec = field(default_factory=ContainerSpec)
    budgets: BudgetSpec = field(default_factory=BudgetSpec)
    harnesses: dict[str, dict[str, Any]] = field(default_factory=dict)
    allowed_subagent_families: tuple[str, ...] = ()
    routing_escalate_below: float = 0.60
    routing_min_bucket_samples: int = 5
    review: ReviewSpec = field(default_factory=ReviewSpec)
    override: OverrideSpec = field(default_factory=OverrideSpec)
    hooks: HooksSpec = field(default_factory=HooksSpec)
    mcp: McpSpec = field(default_factory=McpSpec)
    rollover: RolloverSpec = field(default_factory=RolloverSpec)
    guardrails: GuardrailsSpec = field(default_factory=GuardrailsSpec)
    default_browser_mcp_server: str = ""
    # CP05-CP07 (16-C) durable background delegation; off by default.
    background_delegation_enabled: bool = False
    profile_recommendation_mode: str = "off"
    background_global_slots: int = 2
    background_owner_slots: int = 1
    background_budget_cap: float | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ui": {
                "master_always_on": self.master_always_on,
                "fresh_hours": self.fresh_hours,
                "ready_window_hours": self.ready_window_hours,
                "max_card_rows": self.max_card_rows,
            },
            "shunt": {
                "enabled": self.shunt_enabled,
                "min_lines": self.shunt_min_lines,
                "worker_model": self.shunt_worker_model,
                "worker_harness": self.shunt_worker_harness,
                "max_inline_prompt_bytes": self.shunt_max_inline_prompt_bytes,
            },
            "defaults": {
                "executor": self.default_executor,
                "tier": self.default_tier,
                "background_delegation_enabled": self.background_delegation_enabled,
                "profile_recommendation_mode": self.profile_recommendation_mode,
                "background_global_slots": self.background_global_slots,
                "background_owner_slots": self.background_owner_slots,
                "background_budget_cap": self.background_budget_cap,
            },
            "container": self.container.to_dict(),
            "budgets": self.budgets.to_dict(),
            "review": self.review.to_dict(),
            "projects": dict(self.projects),
        }
        if self.default_pool_session:
            payload["defaults"]["pool_session"] = self.default_pool_session
        if self.default_pool_tab:
            payload["defaults"]["pool_tab"] = self.default_pool_tab
        if self.default_executor_mcp_allowlist:
            payload["defaults"]["executor_mcp_allowlist"] = list(self.default_executor_mcp_allowlist)
        if self.default_browser_mcp_server:
            payload["defaults"]["browser_mcp_server"] = self.default_browser_mcp_server
        if self.default_require_acceptance is not None:
            payload["defaults"]["require_acceptance"] = self.default_require_acceptance
        if self.default_acceptance_cmd is not None:
            payload["defaults"]["acceptance_cmd"] = self.default_acceptance_cmd
        if self.default_failover_executors:
            payload["defaults"]["failover_executors"] = list(self.default_failover_executors)
        if self.default_failover_cooldown_sec != 1800:
            payload["defaults"]["failover_cooldown_sec"] = self.default_failover_cooldown_sec
        if self.override.exclude_paths:
            payload["override"] = self.override.to_dict()
        if self.hooks != HooksSpec():
            payload["hooks"] = self.hooks.to_dict()
        if self.mcp != McpSpec():
            payload["mcp"] = self.mcp.to_dict()
        if self.rollover != RolloverSpec():
            payload["rollover"] = self.rollover.to_dict()
        if self.guardrails != GuardrailsSpec():
            payload["guardrails"] = self.guardrails.to_dict()
        if self.harnesses:
            payload["harnesses"] = dict(self.harnesses)
        if (
            self.allowed_subagent_families
            or self.routing_escalate_below != 0.60
            or self.routing_min_bucket_samples != 5
        ):
            payload["routing"] = {
                "allowed_subagent_families": list(self.allowed_subagent_families),
                "escalate_below_pass_rate": self.routing_escalate_below,
                "min_bucket_samples": self.routing_min_bucket_samples,
            }
        return payload


# Nullable goal contract columns (`goal create/update --from-file`); all NULL for a legacy goal.
GOAL_CONTRACT_COLUMNS = (
    "spec_path", "spec_sha256", "result_summary", "checks_json", "limits_json",
    "allowed_reviewers_json", "allowed_executors_json",
)


@dataclass(frozen=True)
class GoalSummary:
    goal_id: str
    title: str
    project: str | None = None
    wave_branch: str | None = None
    planned: int = 0
    running: int = 0
    ready: int = 0
    merged: int = 0
    needs_you: int = 0
    failed: int = 0
    owner_planner: str | None = None
    # CP04 durable execution control view; None (omitted) for a goal that is not stopped.
    execution: dict[str, Any] | None = None
    spec_path: str | None = None
    spec_sha256: str | None = None
    result_summary: str | None = None
    checks_json: str | None = None
    limits_json: str | None = None
    allowed_reviewers_json: str | None = None
    allowed_executors_json: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        for key in ("owner_planner", "execution", *GOAL_CONTRACT_COLUMNS):
            if payload.get(key) is None:
                payload.pop(key, None)
        return payload


@dataclass(frozen=True)
class StateSnapshot:
    version: int
    updated_at: str
    counts: dict[str, int]
    tasks: list[TaskSnapshot] = field(default_factory=list)
    telemetry: TokenSummary | None = None
    goals: list[GoalSummary] | None = None
    planner_waits: list[dict[str, Any]] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": self.version,
            "updated_at": self.updated_at,
            "counts": dict(self.counts),
            "tasks": [task.to_dict() for task in self.tasks],
        }
        if self.telemetry is not None:
            payload["telemetry"] = self.telemetry.to_dict()
        if self.goals:
            payload["goals"] = [goal.to_dict() for goal in self.goals]
        if self.planner_waits:
            payload["planner_waits"] = [dict(wait) for wait in self.planner_waits]
        return payload


LEDGER_PRAGMAS = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
"""
SQLITE_DDL = LEDGER_PRAGMAS + """
CREATE TABLE IF NOT EXISTS watermarks (
    log_name TEXT PRIMARY KEY,
    inode INTEGER NOT NULL,
    byte_offset INTEGER NOT NULL,
    parse_errors INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS launches (
    line_hash TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    executor TEXT NOT NULL,
    model TEXT NOT NULL,
    base_main TEXT,
    runtime TEXT,
    dryrun INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_launches_proj_task ON launches(project, task_id, ts);

CREATE TABLE IF NOT EXISTS dispatches (
    line_hash TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    event TEXT NOT NULL,
    run_id TEXT NOT NULL,
    role TEXT,
    project TEXT,
    task_id TEXT,
    lane TEXT,
    worktree TEXT,
    tier INTEGER,
    risk TEXT,
    exit_code INTEGER,
    epoch_sec REAL
);
CREATE INDEX IF NOT EXISTS idx_dispatches_run ON dispatches(run_id, event);
CREATE INDEX IF NOT EXISTS idx_dispatches_proj_task ON dispatches(project, task_id, ts);

CREATE TABLE IF NOT EXISTS reviews (
    line_hash TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    event TEXT NOT NULL,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    reviewer TEXT,
    account TEXT,
    model TEXT,
    effort TEXT,
    base_sha TEXT,
    candidate_sha TEXT,
    worktree TEXT,
    exit_code INTEGER,
    served_run TEXT,
    approval TEXT,
    round_num INTEGER
);
CREATE INDEX IF NOT EXISTS idx_reviews_proj_task ON reviews(project, task_id, ts);

CREATE TABLE IF NOT EXISTS cuts (
    line_hash TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    repo_root TEXT,
    worktree TEXT,
    ref TEXT,
    base_sha TEXT
);
CREATE INDEX IF NOT EXISTS idx_cuts_proj_task ON cuts(project, task_id, ts);

CREATE TABLE IF NOT EXISTS tasks (
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    branch TEXT NOT NULL,
    base_ref TEXT NOT NULL,
    base_sha TEXT,
    worktree TEXT,
    goal TEXT NOT NULL,
    acceptance_cmd TEXT,
    allowed_paths_json TEXT NOT NULL DEFAULT '[]',
    tier INTEGER NOT NULL DEFAULT 2,
    executor TEXT NOT NULL DEFAULT 'claude',
    model TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'queued',
    herdr_pane_id TEXT,
    herdr_agent TEXT,
    herdr_state TEXT,
    backend TEXT,
    review_rounds INTEGER NOT NULL DEFAULT 0,
    last_review_lane TEXT,
    reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    planner_pane_id TEXT,
    planner_session TEXT,
    attempt_id INTEGER NOT NULL DEFAULT 1,
    merged_at TEXT,
    resolution TEXT,
    PRIMARY KEY (project, task_id)
);
CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state, updated_at);

CREATE TABLE IF NOT EXISTS task_routing (
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    domain TEXT,
    complexity_score INTEGER,
    profile TEXT,
    effort TEXT,
    routing_reason TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project, task_id)
);

CREATE TABLE IF NOT EXISTS task_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    source TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_events_task ON task_events(project, task_id, event_id);

CREATE TABLE IF NOT EXISTS verifications (
    verification_id INTEGER PRIMARY KEY AUTOINCREMENT,
    superseded INTEGER NOT NULL DEFAULT 0,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    passed INTEGER NOT NULL,
    checks_json TEXT NOT NULL,
    secret_count INTEGER NOT NULL DEFAULT 0,
    scope_violation_count INTEGER NOT NULL DEFAULT 0,
    changed_files_json TEXT NOT NULL DEFAULT '[]',
    duration_sec REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    attempt_id INTEGER,
    contract_fingerprint TEXT,
    strict_checks INTEGER,
    relaxed_flags_json TEXT,
    pending INTEGER NOT NULL DEFAULT 0,
    policy_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_verifications_task ON verifications(project, task_id, verification_id);

CREATE TABLE IF NOT EXISTS critic_reviews (
    review_id INTEGER PRIMARY KEY AUTOINCREMENT,
    superseded INTEGER NOT NULL DEFAULT 0,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    round_num INTEGER NOT NULL,
    reviewer TEXT NOT NULL,
    model TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    verdict TEXT NOT NULL,
    blocker_count INTEGER NOT NULL DEFAULT 0,
    note_count INTEGER NOT NULL DEFAULT 0,
    findings_json TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL,
    duration_sec REAL NOT NULL DEFAULT 0.0,
    override_reason TEXT,
    created_at TEXT NOT NULL,
    diff_chars INTEGER DEFAULT 0,
    product_files INTEGER DEFAULT 0,
    excluded_files INTEGER DEFAULT 0,
    review_mode TEXT DEFAULT 'full',
    downgraded_count INTEGER DEFAULT 0,
    attempt_id INTEGER,
    contract_fingerprint TEXT,
    prior_head_sha TEXT,
    pending INTEGER NOT NULL DEFAULT 0,
    require_coverage INTEGER,
    enforce_opposite_vendor INTEGER
);
CREATE INDEX IF NOT EXISTS idx_critic_reviews_task ON critic_reviews(project, task_id, review_id);

CREATE TABLE IF NOT EXISTS waivers (
    waiver_id INTEGER PRIMARY KEY AUTOINCREMENT,
    superseded INTEGER NOT NULL DEFAULT 0,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_id INTEGER NOT NULL DEFAULT 1,
    head_sha TEXT NOT NULL,
    contract_fingerprint TEXT,
    tier INTEGER,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    downgraded_blockers INTEGER NOT NULL DEFAULT 0,
    accepted_at TEXT NOT NULL,
    expires_at TEXT,
    event_id INTEGER,
    pending INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_waivers_task ON waivers(project, task_id, waiver_id);

CREATE TABLE IF NOT EXISTS token_watermarks (
    file_path TEXT PRIMARY KEY,
    inode INTEGER NOT NULL,
    byte_offset INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS token_turns (
    turn_key TEXT PRIMARY KEY,
    superseded INTEGER NOT NULL DEFAULT 0,
    harness TEXT NOT NULL,
    session_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    cwd TEXT,
    project TEXT,
    task_id TEXT,
    role TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_create_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_token_turns_ts ON token_turns(ts);
CREATE INDEX IF NOT EXISTS idx_token_turns_proj_task ON token_turns(project, task_id);

CREATE TABLE IF NOT EXISTS shunt_events (
    shunt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    action TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    file_path TEXT,
    line_count INTEGER NOT NULL DEFAULT 0,
    worker_model TEXT,
    raw_est_tokens INTEGER NOT NULL DEFAULT 0,
    summary_tokens INTEGER NOT NULL DEFAULT 0,
    tokens_saved INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    project TEXT,
    task_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_shunt_events_ts ON shunt_events(ts);

CREATE TABLE IF NOT EXISTS decisions (
    decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    tier TEXT NOT NULL,
    category TEXT NOT NULL,
    project TEXT,
    task_id TEXT,
    summary TEXT NOT NULL,
    rationale TEXT NOT NULL DEFAULT '',
    undo_cmd TEXT,
    option_a TEXT,
    option_b TEXT,
    recommended TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    resolution TEXT,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_decisions_status_ts ON decisions(status, ts);

CREATE TABLE IF NOT EXISTS delegation_events (
    delegation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    project TEXT,
    parent_harness TEXT NOT NULL,
    task_class TEXT NOT NULL,
    worker_harness TEXT NOT NULL,
    worker_model TEXT NOT NULL,
    profile TEXT NOT NULL,
    effort TEXT NOT NULL,
    raw_est_tokens INTEGER NOT NULL DEFAULT 0,
    summary_tokens INTEGER NOT NULL DEFAULT 0,
    override_reason TEXT,
    outcome TEXT
);
CREATE INDEX IF NOT EXISTS idx_delegation_events_ts ON delegation_events(ts);

CREATE TABLE IF NOT EXISTS goals (
    goal_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    project TEXT,
    wave_branch TEXT,
    planned_sessions INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    owner_planner TEXT,
    spec_path TEXT,
    spec_sha256 TEXT,
    result_summary TEXT,
    checks_json TEXT,
    limits_json TEXT,
    allowed_reviewers_json TEXT,
    allowed_executors_json TEXT
);

CREATE TABLE IF NOT EXISTS task_goals (
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    merged_at TEXT,
    PRIMARY KEY (project, task_id)
);
CREATE INDEX IF NOT EXISTS idx_task_goals_goal ON task_goals(goal_id);

CREATE TABLE IF NOT EXISTS loop_runs (
    run_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL,
    wave_branch TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    spend_cap_usd REAL NOT NULL,
    wall_clock_sec REAL NOT NULL,
    max_fix_rounds INTEGER NOT NULL DEFAULT 2,
    max_consecutive_failures INTEGER NOT NULL DEFAULT 3,
    hook_set_hash TEXT NOT NULL,
    envelope_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    spent_usd REAL NOT NULL DEFAULT 0.0,
    elapsed_active_sec REAL NOT NULL DEFAULT 0.0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    stop_reason TEXT,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    ended_at TEXT,
    override_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_loop_runs_status ON loop_runs(status, updated_at);

CREATE TABLE IF NOT EXISTS loop_breakers (
    run_id TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    breaker_kind TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    last_signature TEXT,
    tripped INTEGER NOT NULL DEFAULT 0,
    tripped_reason TEXT,
    cooldown_until TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, scope_key, breaker_kind)
);

CREATE TABLE IF NOT EXISTS measurement_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(project, event_id)
);

CREATE TABLE IF NOT EXISTS lessons (
    lesson_id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT,
    domain TEXT,
    path_glob TEXT,
    category TEXT NOT NULL,
    fingerprint TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'code_invariant',
    summary TEXT NOT NULL,
    evidence_count INTEGER NOT NULL DEFAULT 2,
    status TEXT NOT NULL DEFAULT 'proposed',
    tier TEXT NOT NULL DEFAULT 'aging',
    catch_count INTEGER NOT NULL DEFAULT 0,
    non_recurrence_count INTEGER NOT NULL DEFAULT 0,
    parent_lesson_id INTEGER,
    revision INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 0,
    review_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_triggered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_lessons_status ON lessons(status, repo, domain);

"""
TASK_LESSONS_DDL = """
CREATE TABLE IF NOT EXISTS task_lessons (
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_id INTEGER NOT NULL DEFAULT 1,
    lesson_revision INTEGER NOT NULL DEFAULT 1,
    superseded INTEGER NOT NULL DEFAULT 0,
    lesson_id INTEGER NOT NULL,
    injected_at TEXT NOT NULL,
    attributed_at TEXT,
    outcome TEXT,
    PRIMARY KEY (project, task_id, attempt_id, lesson_id, lesson_revision)
);
CREATE INDEX IF NOT EXISTS idx_task_lessons_lesson ON task_lessons(lesson_id, attributed_at);
"""


def default_diagnostics_path() -> Path:
    env_val = _setting("DIAGNOSTICS_PATH")
    if env_val:
        return Path(env_val).expanduser()
    profile = get_active_workspace_profile()
    return profile.diagnostics_path if profile is not None else DEFAULT_DATA_DIR / "diagnostics.jsonl"


def record_diagnostic(
    kind: str,
    detail: str,
    *,
    command: str | None = None,
    project: str | None = None,
    task_id: str | None = None,
    extra: dict[str, Any] | None = None,
    diagnostics_path: Path | None = None,
) -> None:
    """Append a structured non-blocking diagnostic row for pilot debugging and workflow tuning."""
    from datetime import datetime, timezone
    import json

    import sys
    try:
        if diagnostics_path is None and not _setting("DIAGNOSTICS_PATH") and "unittest" in sys.modules:
            return
        target = diagnostics_path if diagnostics_path is not None else default_diagnostics_path()
    except ValueError:
        return  # conflicting PITLOOP_/OCX_ diagnostics paths: write nowhere
    row: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "kind": kind,
        "command": command,
        "project": project,
        "task_id": task_id,
        "detail": detail,
    }
    if extra:
        row["extra"] = extra
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


TELEMETRY_V2_DDL = """
CREATE TABLE IF NOT EXISTS critic_findings (
    finding_id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id INTEGER,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    round_num INTEGER NOT NULL,
    reviewer TEXT,
    model TEXT,
    severity TEXT NOT NULL,
    category TEXT,
    canonical_category TEXT,
    file_path TEXT,
    line_number INTEGER,
    title TEXT,
    fingerprint TEXT,
    disposition TEXT NOT NULL DEFAULT 'pending',
    disposition_source TEXT,
    resolution_sha TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_critic_findings_task ON critic_findings (project, task_id, round_num);
CREATE INDEX IF NOT EXISTS idx_critic_findings_disp ON critic_findings (disposition, canonical_category);
CREATE TABLE IF NOT EXISTS fold_evidence (
    finding_id INTEGER NOT NULL,
    baseline_sha TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    edit_proximity INTEGER,
    report_novelty TEXT NOT NULL DEFAULT 'unknown',
    observed_introduction TEXT NOT NULL,
    verification_outcome TEXT NOT NULL DEFAULT 'unknown',
    learning_eligible INTEGER NOT NULL,
    PRIMARY KEY (finding_id, baseline_sha, head_sha)
);
CREATE TABLE IF NOT EXISTS tool_telemetry (
    tool_key TEXT PRIMARY KEY,
    harness TEXT NOT NULL,
    session_id TEXT,
    ts TEXT NOT NULL,
    project TEXT,
    task_id TEXT,
    tool_name TEXT NOT NULL,
    tool_class TEXT NOT NULL,
    call_count INTEGER NOT NULL DEFAULT 1,
    output_bytes INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tool_telemetry_ts ON tool_telemetry (ts, tool_class);
CREATE TABLE IF NOT EXISTS rollover_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    harness TEXT NOT NULL,
    session_id TEXT,
    project TEXT,
    task_id TEXT,
    context_pct REAL,
    action TEXT NOT NULL,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS planner_waits (
    pane_id TEXT PRIMARY KEY,
    session TEXT,
    planner_name TEXT NOT NULL,
    project TEXT,
    harness TEXT,
    reason TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rule_metrics (
    rule_key TEXT PRIMARY KEY,
    rule_kind TEXT NOT NULL,
    repo TEXT,
    invocations INTEGER NOT NULL DEFAULT 0,
    saves INTEGER NOT NULL DEFAULT 0,
    friction INTEGER NOT NULL DEFAULT 0,
    total_ms REAL NOT NULL DEFAULT 0.0,
    last_hit_at TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    updated_at TEXT NOT NULL
);
"""
# v1.6 control plane, package 16-A (Rev 4): CP02 scoped review-round authority and
# single-use launch claims. Strictly additive sidecar tables: `tasks`, `goals` and
# `task_goals` are never altered, and nothing here drops or rewrites an existing table
# (older databases may still hold CP01 `control_decisions` / `governance_attestations`;
# they are left exactly as they are).
GOVERNANCE_DDL = """
CREATE TABLE IF NOT EXISTS review_round_authorizations (
    auth_id TEXT PRIMARY KEY,
    decision_id TEXT,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_id INTEGER NOT NULL,
    scope_kind TEXT NOT NULL,
    extra_rounds INTEGER NOT NULL,
    base_cap INTEGER NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_review_round_authorizations_task ON review_round_authorizations(project, task_id, attempt_id);
CREATE TABLE IF NOT EXISTS launch_claims (
    launch_id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_id INTEGER NOT NULL,
    contract_fingerprint TEXT NOT NULL,
    role TEXT NOT NULL,
    executor TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    fallback_from TEXT,
    expires_at TEXT NOT NULL,
    claim_status TEXT NOT NULL,
    claimed_at TEXT,
    claimed_by TEXT,
    confirmed_at TEXT,
    outcome TEXT,
    outcome_reason TEXT,
    outcome_at TEXT,
    goal_control_version INTEGER,
    created_at TEXT NOT NULL,
    issued_task_state TEXT
);
CREATE INDEX IF NOT EXISTS idx_launch_claims_task ON launch_claims(project, task_id, attempt_id);
CREATE TABLE IF NOT EXISTS launch_claim_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    launch_id TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    actor TEXT,
    reason TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_launch_claim_events_launch ON launch_claim_events(launch_id, event_id);
"""
# CP03 (16-B) runtime bindings: one audit row per (task attempt, binding version). Additive sidecar;
# the tasks table is unchanged. binding_version strictly increases per (project, task_id, attempt_id)
# and is never reused, even when the same (herdr_session, pane_id) is bound again. An empty
# herdr_session is a legacy (sessionless) binding and acts as a wildcard. launch_id (nullable) names
# the worker launch claim whose process owns the pane, so a proven closure settles that claim.
RUNTIME_BINDINGS_DDL = """
CREATE TABLE IF NOT EXISTS task_runtime_bindings (
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_id INTEGER NOT NULL,
    binding_version INTEGER NOT NULL,
    herdr_session TEXT NOT NULL DEFAULT '',
    pane_id TEXT NOT NULL,
    agent TEXT,
    status TEXT NOT NULL,
    runtime_health TEXT NOT NULL DEFAULT 'live',
    bound_at TEXT NOT NULL,
    last_observed_at TEXT,
    source TEXT,
    launch_id TEXT,
    PRIMARY KEY (project, task_id, attempt_id, binding_version)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_trb_active_task ON task_runtime_bindings(project, task_id, attempt_id) WHERE status = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS idx_trb_active_pane ON task_runtime_bindings(herdr_session, pane_id) WHERE status = 'active' AND herdr_session <> '';
"""

# CP04 (16-B) durable goal stop/resume controls. Additive sidecars; the goals table is unchanged.
# No row in goal_execution_controls means the goal was never stopped (control_version 0).
# control_version is globally unique: it is the goal_control_events.event_id of the change.
GOAL_CONTROL_DDL = """
CREATE TABLE IF NOT EXISTS goal_execution_controls (
    goal_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    control_version INTEGER NOT NULL DEFAULT 0,
    stopped_at TEXT,
    stopped_by TEXT,
    stopped_reason TEXT,
    resumed_at TEXT,
    resumed_by TEXT,
    resumed_reason TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS goal_control_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor TEXT,
    reason TEXT,
    prev_version INTEGER NOT NULL,
    new_version INTEGER NOT NULL,
    snapshot_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_goal_control_events_goal ON goal_control_events(goal_id, event_id);
"""

# CP05-CP07 (16-C) durable background delegation jobs. Times are epoch seconds (REAL).
DELEGATION_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS delegation_jobs (
    job_id TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    project TEXT NOT NULL,
    owner_session TEXT NOT NULL,
    owner_generation INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    attempt_id INTEGER NOT NULL,
    contract_fingerprint TEXT NOT NULL,
    input_revision TEXT NOT NULL,
    request_key TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    policy_json TEXT NOT NULL,
    budget_cap REAL,
    reserved_cost REAL NOT NULL DEFAULT 0,
    spent_cost REAL NOT NULL DEFAULT 0,
    expires_at REAL,
    state TEXT NOT NULL CHECK (state IN
        ('queued', 'running', 'succeeded', 'failed', 'cancelled', 'blocked', 'refused')),
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    result_json TEXT,
    error TEXT,
    worker_pid INTEGER,
    slot_held INTEGER NOT NULL DEFAULT 0,
    claim_token TEXT,
    lease_path TEXT,
    backend_pgid INTEGER,
    backend_identity TEXT,
    boot_identity TEXT,
    terminal_state TEXT,
    recovery_reason TEXT,
    receipt_path TEXT,
    execution_deadline REAL,
    UNIQUE(profile, project, request_key)
);
CREATE INDEX IF NOT EXISTS idx_delegation_jobs_state ON delegation_jobs(state, created_at);
CREATE TABLE IF NOT EXISTS delegation_job_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES delegation_jobs(job_id),
    profile TEXT NOT NULL,
    project TEXT NOT NULL,
    kind TEXT NOT NULL,
    created_at REAL NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS delegation_job_owners (
    profile TEXT NOT NULL,
    project TEXT NOT NULL,
    task_id TEXT NOT NULL,
    owner_session TEXT NOT NULL,
    owner_generation INTEGER NOT NULL,
    attempt_id INTEGER NOT NULL,
    contract_fingerprint TEXT NOT NULL,
    input_revision TEXT NOT NULL,
    PRIMARY KEY (profile, project, task_id)
);
CREATE TABLE IF NOT EXISTS delegation_job_results (
    job_id TEXT NOT NULL,
    claim_token TEXT NOT NULL,
    state TEXT NOT NULL,
    result_json TEXT,
    error TEXT,
    accepted INTEGER NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (job_id, claim_token)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_delegation_job_accepted_result
    ON delegation_job_results(job_id) WHERE accepted=1;
"""
# CP06 (16-C) pull/lease planner inbox. SQLITE_DDL also runs on databases that still hold the
# legacy queue, before ensure_planner_delivery_schema migrates it: never add an index here on a
# planner_delivery_queue column that the legacy table lacks.
PLANNER_DELIVERY_DDL = """
CREATE TABLE IF NOT EXISTS planner_delivery_queue (
    delivery_id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL,
    project TEXT NOT NULL,
    event_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    logical_request_key TEXT NOT NULL,
    recipient_endpoint TEXT NOT NULL,
    recipient_session TEXT NOT NULL,
    recipient_pane TEXT NOT NULL,
    recipient_generation INTEGER NOT NULL,
    task_id TEXT NOT NULL DEFAULT '',
    attempt_id INTEGER NOT NULL DEFAULT 1,
    contract_fingerprint TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'planner',
    message TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('decision', 'completion', 'routine')),
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    age_counter INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
        ('pending', 'claimed', 'receipt_confirmed', 'acked', 'acted',
         'ambiguous', 'expired', 'failed', 'unresolved')),
    claim_token TEXT,
    claimed_at REAL,
    lease_expires_at REAL,
    delivered_at REAL,
    binding_unresolved INTEGER NOT NULL DEFAULT 0,
    UNIQUE (profile, project, event_id, recipient_endpoint, recipient_session, recipient_pane, recipient_generation)
);
CREATE TABLE IF NOT EXISTS planner_delivery_events (
    lifecycle_id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER NOT NULL REFERENCES planner_delivery_queue(delivery_id),
    profile TEXT NOT NULL,
    project TEXT NOT NULL,
    event_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    recipient_pane TEXT NOT NULL,
    recipient_generation INTEGER NOT NULL,
    kind TEXT NOT NULL,
    created_at REAL NOT NULL,
    evidence_json TEXT,
    UNIQUE (delivery_id, kind)
);
CREATE TABLE IF NOT EXISTS planner_delivery_claim_attempts (
    attempt_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER NOT NULL REFERENCES planner_delivery_queue(delivery_id),
    claim_token TEXT NOT NULL,
    recipient_endpoint TEXT NOT NULL,
    recipient_session TEXT NOT NULL,
    recipient_pane TEXT NOT NULL,
    recipient_generation INTEGER NOT NULL,
    claimed_at REAL NOT NULL,
    lease_expires_at REAL NOT NULL,
    receipt_confirmed_at REAL,
    outcome TEXT,
    reconciled_at REAL,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_planner_delivery_claim_attempts_delivery
    ON planner_delivery_claim_attempts(delivery_id, attempt_seq);
CREATE TABLE IF NOT EXISTS planner_delivery_actions (
    action_id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER NOT NULL REFERENCES planner_delivery_queue(delivery_id),
    profile TEXT NOT NULL,
    project TEXT NOT NULL,
    logical_request_key TEXT NOT NULL,
    ack_at REAL,
    action_at REAL,
    action_payload_json TEXT,
    claim_token TEXT,
    credit_awarded INTEGER NOT NULL DEFAULT 0,
    credit_source TEXT NOT NULL DEFAULT 'none',
    evaluator_verdict_json TEXT,
    UNIQUE (profile, project, logical_request_key)
);
"""

# Unattended loop restart state. Additive sidecars; loop_engine._ensure_tables also creates them,
# because run_unattended_loop can be called on a connection TaskStateMachine never opened.
# is_repair is 0/1 and loop_task_authors is append-only: both rules are enforced in Python.
LOOP_RESTART_DDL = """
CREATE TABLE IF NOT EXISTS loop_wave_leases (
    repo_root TEXT NOT NULL,
    wave_branch TEXT NOT NULL,
    run_id TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    pid INTEGER NOT NULL,
    pid_started_at TEXT,
    started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    PRIMARY KEY (repo_root, wave_branch)
);
CREATE TABLE IF NOT EXISTS loop_wave_bases (
    repo_root TEXT NOT NULL,
    wave_branch TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (repo_root, wave_branch)
);
CREATE TABLE IF NOT EXISTS loop_task_merges (
    project TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    wave_branch TEXT NOT NULL,
    task_id TEXT NOT NULL,
    candidate_sha TEXT,
    merge_commit_sha TEXT NOT NULL,
    base_sha TEXT,
    task_spec_sha256 TEXT NOT NULL,
    is_repair INTEGER NOT NULL DEFAULT 0,
    run_id TEXT NOT NULL,
    merged_at TEXT NOT NULL,
    PRIMARY KEY (project, repo_root, goal_id, wave_branch, task_id)
);
CREATE TABLE IF NOT EXISTS loop_task_authors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    project TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    wave_branch TEXT NOT NULL,
    task_id TEXT NOT NULL,
    round_num INTEGER NOT NULL,
    harness TEXT NOT NULL,
    resolved_model TEXT NOT NULL,
    provider TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loop_task_authors_scope
    ON loop_task_authors(project, repo_root, goal_id, wave_branch, task_id);
"""

# Durable planner questions of the unattended loop. kind and status are enums that
# loop_questions.py validates in Python. Timestamps are UTC, "YYYY-MM-DDTHH:MM:SSZ".
LOOP_QUESTIONS_DDL = """
CREATE TABLE IF NOT EXISTS loop_questions (
    question_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    project TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    wave_branch TEXT NOT NULL,
    task_id TEXT NOT NULL,
    round_num INTEGER NOT NULL,
    kind TEXT NOT NULL,
    recipient_planner TEXT NOT NULL,
    question_json TEXT NOT NULL,
    status TEXT NOT NULL,
    answer_text TEXT,
    answered_by TEXT,
    answer_provenance_json TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    answered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_loop_questions_scope
    ON loop_questions(project, repo_root, goal_id, wave_branch, task_id, status);
CREATE INDEX IF NOT EXISTS idx_loop_questions_run
    ON loop_questions(run_id, status);
"""

# Durable final verdicts on a whole goal. outcome is an enum that goal_verifier.py validates in
# Python. wave_sha is NULL only when the wave branch could not be resolved to a commit.
GOAL_VERIFICATIONS_DDL = """
CREATE TABLE IF NOT EXISTS goal_verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    wave_branch TEXT NOT NULL,
    run_id TEXT NOT NULL,
    wave_sha TEXT,
    outcome TEXT NOT NULL,
    summary TEXT NOT NULL,
    checks_json TEXT NOT NULL,
    missing_capabilities_json TEXT NOT NULL,
    verifier_harness TEXT,
    verifier_model TEXT,
    verifier_provider TEXT,
    nonce TEXT,
    cost_usd REAL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_goal_verifications_scope
    ON goal_verifications(project, repo_root, goal_id, wave_branch, id);
CREATE INDEX IF NOT EXISTS idx_goal_verifications_run
    ON goal_verifications(run_id);
"""

# The bounded repairs of a goal whose final check failed. Each row is written before its worker
# starts, so the rows are the repair counter. status is an enum that loop_engine.py validates in
# Python. spec_sha256 is the task contract hash that the merge receipt of the repair must match.
LOOP_GOAL_REPAIRS_DDL = """
CREATE TABLE IF NOT EXISTS loop_goal_repairs (
    project TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    wave_branch TEXT NOT NULL,
    repair_index INTEGER NOT NULL,
    repair_task_id TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    spec_sha256 TEXT NOT NULL,
    question_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project, repo_root, goal_id, wave_branch, repair_index)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_loop_goal_repairs_task
    ON loop_goal_repairs(project, repo_root, goal_id, wave_branch, repair_task_id);
"""
SQLITE_DDL += (
    TASK_LESSONS_DDL + TELEMETRY_V2_DDL + GOVERNANCE_DDL + RUNTIME_BINDINGS_DDL + GOAL_CONTROL_DDL
    + DELEGATION_JOBS_DDL + PLANNER_DELIVERY_DDL + LOOP_RESTART_DDL + LOOP_QUESTIONS_DDL
    + GOAL_VERIFICATIONS_DDL + LOOP_GOAL_REPAIRS_DDL
)
# The same script without the PRAGMAs, which SQLite refuses inside a transaction.
LEDGER_TABLES_DDL = SQLITE_DDL.removeprefix(LEDGER_PRAGMAS)


# Review admission lock shared by CLI `review` and MCP `pitloop_gate` (and MCP dispatch): one
# row per (project, task). The table predates 16-A (MCP); 16-A only shares it with the CLI.
REVIEW_ADMISSION_LOCK_DDL = (
    "CREATE TABLE IF NOT EXISTS mcp_review_locks ("
    "project TEXT NOT NULL, task_id TEXT NOT NULL, owner TEXT NOT NULL, "
    "claimed_at REAL NOT NULL, PRIMARY KEY (project, task_id))"
)


# Ledger retirement (v1.6 M05). A profile migration writes this one-row marker into the legacy
# ledger in its cutover transaction. Every schema initializer reads it under the write lock: a
# connection opened before the cutover keeps a writable descriptor, so chmod cannot stop it.
LEDGER_RETIRED_TABLE = "pitloop_ledger_retired"
LEDGER_RETIRED_DDL = """
CREATE TABLE IF NOT EXISTS pitloop_ledger_retired (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    migration_id TEXT NOT NULL,
    target_profile TEXT NOT NULL,
    retired_at TEXT NOT NULL
)
"""


def _plain_rows(connection: sqlite3.Connection, sql: str, parameters: tuple[Any, ...] = ()) -> list[tuple]:
    """All rows as tuples, whatever the caller's row_factory; leaves no open read statement."""
    cursor = connection.cursor()
    cursor.row_factory = None
    return cursor.execute(sql, parameters).fetchall()


def _ledger_retired_table_exists(connection: sqlite3.Connection) -> bool:
    return bool(_plain_rows(
        connection, "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (LEDGER_RETIRED_TABLE,),
    ))


def write_ledger_retired_marker(
    connection: sqlite3.Connection, *, migration_id: str, target_profile: str, retired_at: str,
) -> None:
    """Mark this ledger as retired, inside the caller's open write transaction; never commits.

    Repeating the same migration and target keeps the first marker. A marker from any other
    migration or target raises `sqlite3.IntegrityError`.
    """
    connection.execute(LEDGER_RETIRED_DDL)
    existing = _plain_rows(
        connection, f"SELECT migration_id, target_profile FROM {LEDGER_RETIRED_TABLE} WHERE id = 1")
    if existing:
        if existing[0] != (migration_id, target_profile):
            raise sqlite3.IntegrityError(
                f"pitloop: ledger is already retired by migration {existing[0][0]!r} "
                f"to target profile {existing[0][1]!r}")
        return
    connection.execute(
        f"INSERT INTO {LEDGER_RETIRED_TABLE} (id, migration_id, target_profile, retired_at) VALUES (1, ?, ?, ?)",
        (migration_id, target_profile, retired_at),
    )


def clear_ledger_retired_marker(connection: sqlite3.Connection, *, migration_id: str) -> bool:
    """Remove this migration's own marker, inside the caller's open write transaction; never commits.

    Returns False, and changes nothing, when there is no marker or another migration wrote it.
    """
    if not _ledger_retired_table_exists(connection):
        return False
    if _plain_rows(connection, f"SELECT migration_id FROM {LEDGER_RETIRED_TABLE} WHERE id = 1") != [(migration_id,)]:
        return False
    connection.execute(f"DELETE FROM {LEDGER_RETIRED_TABLE} WHERE id = 1")
    connection.execute(f"DROP TABLE {LEDGER_RETIRED_TABLE}")
    return True


def read_ledger_retired_marker(connection: sqlite3.Connection) -> dict[str, str] | None:
    """The retirement marker, or None for a ledger in normal use.

    Migration fence triggers without a marker row also count as retired (fail closed).
    """
    if _ledger_retired_table_exists(connection):
        rows = _plain_rows(
            connection,
            f"SELECT migration_id, target_profile, retired_at FROM {LEDGER_RETIRED_TABLE} WHERE id = 1")
        if rows:
            return dict(zip(("migration_id", "target_profile", "retired_at"), rows[0]))
    if _plain_rows(
        connection,
        "SELECT 1 FROM sqlite_master WHERE type = 'trigger' "
        "AND name LIKE 'pitloop\\_migration\\_fence\\_%' ESCAPE '\\' LIMIT 1",
    ):
        return {"migration_id": "", "target_profile": "migrated", "retired_at": ""}
    return None


def assert_database_not_retired(connection: sqlite3.Connection) -> None:
    """Raise `sqlite3.OperationalError` naming the target profile when the ledger is retired."""
    marker = read_ledger_retired_marker(connection)
    if marker is not None:
        raise _retirement_error(marker)


def _retirement_error(marker: dict[str, str]) -> sqlite3.OperationalError:
    return sqlite3.OperationalError(
        f"pitloop: legacy ledger is retired by migration {marker['migration_id'] or '(unknown)'}; "
        f"use target profile '{marker['target_profile']}'")


@contextmanager
def ddl_transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run ledger DDL in one write transaction that refuses a retired ledger.

    An idle connection takes the write lock first (BEGIN IMMEDIATE), so no retirement can commit
    between the check and the DDL. Inside a caller's transaction this is a savepoint, and the
    caller is never committed. There a retirement that commits after the caller's read snapshot
    makes SQLite itself refuse the DDL (SQLITE_BUSY), so a stale check cannot create anything.
    """
    nested = connection.in_transaction
    try:
        connection.execute("SAVEPOINT pitloop_ddl_guard" if nested else "BEGIN IMMEDIATE")
    except sqlite3.OperationalError as error:
        # No write lock: a read-only file (chmod after migration), mode=ro, query_only, or
        # busy. A retired ledger still names its target profile; anything else keeps the
        # original SQLite error.
        try:
            marker = read_ledger_retired_marker(connection)
        except sqlite3.Error:
            marker = None
        if marker is not None:
            raise _retirement_error(marker) from error
        raise
    try:
        assert_database_not_retired(connection)
        yield connection
        connection.execute("RELEASE SAVEPOINT pitloop_ddl_guard" if nested else "COMMIT")
    except BaseException:
        if connection.in_transaction:  # SQLite may already have rolled everything back
            if nested:
                connection.execute("ROLLBACK TO SAVEPOINT pitloop_ddl_guard")
                connection.execute("RELEASE SAVEPOINT pitloop_ddl_guard")
            else:
                connection.execute("ROLLBACK")
        raise


def execute_ddl_script(connection: sqlite3.Connection, script: str) -> None:
    """Run a multi-statement script inside the caller's open transaction.

    `Connection.executescript` commits first and would run outside the guard, so never use it here.
    """
    statement = ""
    for part in script.split(";"):
        statement += part + ";"
        # Incomplete: the ";" is inside a trigger body, a string or a comment.
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""
    # The last part has no ";" of its own: run an unterminated final statement, if there is one.
    remainder = statement.removesuffix(";")
    if remainder.strip():
        connection.execute(remainder)


@functools.lru_cache(maxsize=None)
def _expected_schema(script: str) -> tuple[tuple[tuple[str, frozenset[str]], ...], frozenset[str]]:
    """(table columns, other object names) that `script` creates, built on a private memory database."""
    with closing(sqlite3.connect(":memory:")) as scratch:
        execute_ddl_script(scratch, script)
        tables, others = _live_schema(scratch)
    return tuple(tables.items()), frozenset(others)


def _live_schema(connection: sqlite3.Connection) -> tuple[dict[str, frozenset[str]], set[str]]:
    """({table: columns}, other schema object names) of a database, read in one statement."""
    tables: dict[str, set[str]] = {}
    others: set[str] = set()
    for kind, name, column in _plain_rows(
        connection,
        "SELECT m.type, m.name, p.name FROM sqlite_master AS m "
        "LEFT JOIN pragma_table_info(m.name) AS p ON m.type = 'table' "
        "WHERE m.type IN ('table', 'index', 'trigger', 'view') AND m.name NOT LIKE 'sqlite\\_%' ESCAPE '\\'",
    ):
        if kind == "table":
            tables.setdefault(name, set()).add(column)
        else:
            others.add(name)
    return {name: frozenset(columns) for name, columns in tables.items()}, others


def schema_is_current(connection: sqlite3.Connection, script: str) -> bool:
    """True when every table, column, index and trigger that `script` creates already exists.

    A lock-free read. An initializer with nothing to create checks retirement without taking
    the write lock, so opening a current ledger never waits for another writer.
    """
    expected_tables, expected_others = _expected_schema(script)
    tables, others = _live_schema(connection)
    return expected_others <= others and all(columns <= tables.get(name, frozenset())
                                             for name, columns in expected_tables)


def apply_ledger_pragmas(connection: sqlite3.Connection) -> None:
    """Apply the PRAGMAs of `SQLITE_DDL`, after its guarded tables have committed.

    Last on purpose: `journal_mode` rewrites the file header, so a retired ledger must be
    refused before it. Does nothing inside a transaction, where SQLite refuses them.
    """
    if connection.in_transaction:
        return
    for statement in LEDGER_PRAGMAS.split(";"):
        if statement.strip():
            connection.execute(statement).fetchall()


def ensure_governance_schema(connection: sqlite3.Connection) -> None:
    """Create the control-plane governance tables on a fresh or existing database; idempotent.

    Only CREATE ... IF NOT EXISTS statements run, so this never drops, rewrites or alters any
    existing table or row (legacy ledgers stay exactly as they were). A retired ledger raises.
    """
    if schema_is_current(connection, GOVERNANCE_DDL):
        assert_database_not_retired(connection)
        return
    with ddl_transaction(connection):
        execute_ddl_script(connection, GOVERNANCE_DDL)


def ensure_runtime_bindings_schema(connection: sqlite3.Connection) -> None:
    """Add the nullable `launch_id` column to a `task_runtime_bindings` table created before it.

    Idempotent and additive (one ALTER TABLE ... ADD COLUMN on an existing sidecar only); a
    database without the table is left alone (the DDL creates it with the column).
    """
    with ddl_transaction(connection):
        columns = {row[1] for row in connection.execute("PRAGMA table_info(task_runtime_bindings)")}
        if columns and "launch_id" not in columns:
            connection.execute("ALTER TABLE task_runtime_bindings ADD COLUMN launch_id TEXT")


def ensure_delegation_jobs_schema(connection: sqlite3.Connection) -> None:
    """Create the background job tables and add late columns; never commits the caller transaction."""
    with ddl_transaction(connection):
        execute_ddl_script(connection, DELEGATION_JOBS_DDL)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(delegation_jobs)")}
        for name, definition in (
            ("lease_path", "TEXT"), ("backend_pgid", "INTEGER"), ("backend_identity", "TEXT"),
            ("boot_identity", "TEXT"), ("terminal_state", "TEXT"), ("recovery_reason", "TEXT"),
            ("receipt_path", "TEXT"), ("execution_deadline", "REAL"),
        ):
            if name not in columns:
                connection.execute(f"ALTER TABLE delegation_jobs ADD COLUMN {name} {definition}")


_DELIVERY_UNIQUE_KEY = (
    "profile", "project", "event_id", "recipient_endpoint", "recipient_session",
    "recipient_pane", "recipient_generation",
)
_LEGACY_DELIVERY_UNIQUE_KEY = ("profile", "event_id", "recipient_pane", "recipient_generation")
_DELIVERY_STATUSES = frozenset({
    "pending", "claimed", "receipt_confirmed", "acked", "acted", "ambiguous", "expired", "failed", "unresolved",
})
# Legacy push-queue outcomes. A transport send never proved receipt, so it becomes ambiguous.
_LEGACY_DELIVERY_STATUS = {"unanswered": "expired", "fenced": "unresolved"}
_DELIVERY_CHILD_TABLES = (
    "planner_delivery_events", "planner_delivery_claim_attempts", "planner_delivery_actions",
)


def ensure_planner_delivery_schema(connection: sqlite3.Connection) -> None:
    """Create the planner inbox tables, migrating a legacy queue in place; idempotent.

    Everything runs in one `ddl_transaction`: a failure leaves the database exactly as it was, and an
    open caller transaction is never committed. A migration keeps every `delivery_id` and
    lifecycle event. A legacy row without an endpoint or a session gets `binding_unresolved = 1`.
    """
    with ddl_transaction(connection):
        if _legacy_delivery_queue(connection):
            _migrate_delivery_queue(connection)
        execute_ddl_script(connection, PLANNER_DELIVERY_DDL)


def _delivery_table_ddl(table: str) -> str:
    prefix = f"CREATE TABLE IF NOT EXISTS {table} ("
    return next(s for s in PLANNER_DELIVERY_DDL.split(";") if s.strip().startswith(prefix))


def _table_columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]


def _legacy_delivery_queue(connection: sqlite3.Connection) -> bool:
    columns = set(_table_columns(connection, "planner_delivery_queue"))
    if not columns:
        return False
    if not {"recipient_endpoint", "logical_request_key", "lease_expires_at", "task_id", "attempt_id",
            "contract_fingerprint", "role", "binding_unresolved"} <= columns:
        return True
    unique_keys = [
        tuple(info[2] for info in connection.execute(f"PRAGMA index_info({index[1]})").fetchall())
        for index in connection.execute("PRAGMA index_list(planner_delivery_queue)").fetchall() if index[2]
    ]
    return _DELIVERY_UNIQUE_KEY not in unique_keys or _LEGACY_DELIVERY_UNIQUE_KEY in unique_keys


def _rebuild_delivery_table(connection: sqlite3.Connection, table: str) -> tuple[str, list[str], list[tuple]]:
    """Move `table` aside, create its current form, and return (old name, old columns, old rows)."""
    old = f"{table}__legacy"
    connection.execute(f"ALTER TABLE {table} RENAME TO {old}")
    connection.execute(_delivery_table_ddl(table))
    columns = _table_columns(connection, old)
    cursor = connection.cursor()
    cursor.row_factory = None
    rows = cursor.execute(f"SELECT {', '.join(columns)} FROM {old} ORDER BY rowid").fetchall()
    return old, columns, rows


def _retire_delivery_table(connection: sqlite3.Connection, table: str, old: str) -> None:
    """Drop the old copy but keep its AUTOINCREMENT high-water mark, so no ID is ever reused."""
    mark = connection.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (old,)).fetchone()
    if mark is not None:
        connection.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))
        connection.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, mark[0]))
    connection.execute(f"DROP TABLE {old}")


def _insert_delivery_row(connection: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    connection.execute(
        f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()),
    )


def _migrate_delivery_queue(connection: sqlite3.Connection) -> None:
    queue = "planner_delivery_queue"
    old_queue, columns, rows = _rebuild_delivery_table(connection, queue)
    current = _table_columns(connection, queue)
    for values in rows:
        row = dict(zip(columns, values))
        for name in ("recipient_endpoint", "recipient_session", "recipient_pane", "task_id", "contract_fingerprint"):
            row[name] = row.get(name) or ""
        row["logical_request_key"] = row.get("logical_request_key") or row["request_id"]
        row["attempt_id"] = row.get("attempt_id") or 1
        row["role"] = row.get("role") or "planner"
        # Never guess a server: an incomplete historical address stays visible but unclaimable.
        row["binding_unresolved"] = int(bool(row.get("binding_unresolved")) or not all(
            row[name].strip() for name in ("recipient_endpoint", "recipient_session", "recipient_pane")))
        if row.get("lease_expires_at") is None:
            row["claim_token"] = None
        if row["status"] not in _DELIVERY_STATUSES:
            row["status"] = _LEGACY_DELIVERY_STATUS.get(row["status"], "ambiguous")
        _insert_delivery_row(connection, queue, {name: row[name] for name in current if name in row})
    # RENAME re-pointed every child foreign key at the old table, so rebuild the children too.
    for child in _DELIVERY_CHILD_TABLES:
        if not _table_columns(connection, child):
            continue
        old_child, child_columns, child_rows = _rebuild_delivery_table(connection, child)
        kept = set(_table_columns(connection, child))
        for values in child_rows:
            _insert_delivery_row(
                connection, child, {k: v for k, v in zip(child_columns, values) if k in kept})
        _retire_delivery_table(connection, child, old_child)
    _retire_delivery_table(connection, queue, old_queue)
    # The old push queue kept status 'delivered' after a later acknowledgement or action event.
    for kind, status in (("acknowledgement", "acked"), ("useful_action", "acted")):
        if _table_columns(connection, "planner_delivery_events"):
            connection.execute(
                f"UPDATE {queue} SET status = ? WHERE status IN ('ambiguous', 'acked') AND delivery_id IN "
                "(SELECT delivery_id FROM planner_delivery_events WHERE kind = ?)", (status, kind),
            )


def ensure_telemetry_v2_schema(connection: sqlite3.Connection) -> None:
    """Add telemetry objects without committing the caller transaction."""
    review_ddl = SQLITE_DDL.split("CREATE TABLE IF NOT EXISTS critic_reviews", 1)[1].split(";", 1)[0]
    additions = {
        "diff_chars": "INTEGER DEFAULT 0",
        "product_files": "INTEGER DEFAULT 0",
        "excluded_files": "INTEGER DEFAULT 0",
        "review_mode": "TEXT DEFAULT 'full'",
        "downgraded_count": "INTEGER DEFAULT 0",
    }
    with ddl_transaction(connection):
        connection.execute("CREATE TABLE IF NOT EXISTS critic_reviews" + review_ddl)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(critic_reviews)")}
        for name, definition in additions.items():
            if name not in columns:
                connection.execute(f"ALTER TABLE critic_reviews ADD COLUMN {name} {definition}")
        execute_ddl_script(connection, TELEMETRY_V2_DDL)
        fold_columns = {row[1] for row in connection.execute("PRAGMA table_info(fold_evidence)")}
        if "report_novelty" not in fold_columns:
            connection.execute("ALTER TABLE fold_evidence ADD COLUMN report_novelty TEXT NOT NULL DEFAULT 'unknown'")
        ensure_admission_schema(connection)


# Additive columns that bind evidence to one task attempt and one strict contract.
_ADMISSION_COLUMNS: dict[str, dict[str, str]] = {
    "tasks": {"attempt_id": "INTEGER NOT NULL DEFAULT 1"},
    "verifications": {
        "superseded": "INTEGER NOT NULL DEFAULT 0",
        "attempt_id": "INTEGER",
        "contract_fingerprint": "TEXT",
        "strict_checks": "INTEGER",
        "relaxed_flags_json": "TEXT",
        # 0 published, 1 pending (receipt not yet written), 2 receipt persistence failed.
        "pending": "INTEGER NOT NULL DEFAULT 0",
        "policy_json": "TEXT",
    },
    "critic_reviews": {
        "superseded": "INTEGER NOT NULL DEFAULT 0",
        "attempt_id": "INTEGER",
        "contract_fingerprint": "TEXT",
        "prior_head_sha": "TEXT",
        "pending": "INTEGER NOT NULL DEFAULT 0",
        # The effective strictness this review actually ran with (NULL: unknown, treated as off).
        "require_coverage": "INTEGER",
        "enforce_opposite_vendor": "INTEGER",
    },
    "waivers": {"pending": "INTEGER NOT NULL DEFAULT 0"},
    "task_events": {"superseded": "INTEGER NOT NULL DEFAULT 0"},
}
_WAIVERS_DDL = SQLITE_DDL.split("CREATE TABLE IF NOT EXISTS waivers", 1)[1].split(";", 1)[0]
_ADMISSION_WAIVERS_DDL = (
    "CREATE TABLE IF NOT EXISTS waivers" + _WAIVERS_DDL + ";\n"
    "CREATE INDEX IF NOT EXISTS idx_waivers_task ON waivers(project, task_id, waiver_id);"
)


def admission_schema_is_current(connection: sqlite3.Connection) -> bool:
    """True when `ensure_admission_schema` has nothing to add (a lock-free read)."""
    tables, _ = _live_schema(connection)
    return schema_is_current(connection, _ADMISSION_WAIVERS_DDL) and all(
        set(wanted) <= tables[table] for table, wanted in _ADMISSION_COLUMNS.items() if table in tables)


def ensure_admission_schema(connection: sqlite3.Connection) -> None:
    """Add admission columns and the waivers table to an existing database; idempotent.

    Runs inside the caller's transaction, when one is open, and never commits it. A table that
    does not exist yet is skipped (its CREATE TABLE already carries the columns). A retired
    ledger raises.
    """
    if admission_schema_is_current(connection):
        assert_database_not_retired(connection)
        return
    with ddl_transaction(connection):
        execute_ddl_script(connection, _ADMISSION_WAIVERS_DDL)
        for table, wanted in _ADMISSION_COLUMNS.items():
            present = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if not present:
                continue
            for name, definition in wanted.items():
                if name in present:
                    continue
                try:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                except sqlite3.OperationalError:
                    # Another writer may have added it first.
                    if name not in {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}:
                        raise
