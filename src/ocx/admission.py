"""Shared fail-closed admission gate for wave integration candidates.

One contract decides whether a commit may enter a wave/* integration branch. The
interactive 'pitloop queue', the MCP gate, and the unattended loop all call
admit_candidate(), and the merge queue calls it again right before each git merge.

A candidate is admitted only when every rule below holds; any mismatch refuses it:

* the task branch still points at exactly the candidate SHA (no reuse across a rebase);
* the latest live Stage 1 verification for the active attempt ran on that SHA, under the
  same contract fingerprint, passed, used no relaxed check flags, and is published;
* for critic tiers, the latest completed review of that SHA within the exact
  (attempt, contract) tuple is published and approved the same range Stage 1 verified,
  or a live, published, unexpired human waiver covers the same attempt, SHA, and
  contract and the tier allows waivers.

Evidence is "live" when it is not superseded, and "published" once its receipt and state
were persisted. A pending or failed row is still the latest result, so it blocks admission
until a newer successful run replaces it.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from .schema import ensure_admission_schema

# Flags that weaken Stage 1. A verification that used any of them never satisfies admission.
RELAXED_CHECK_KEYS: tuple[str, ...] = (
    "allow_dirty",
    "allow_test_deletion",
    "fast_acceptance",
    "allow_no_acceptance",
    "allow_zero_tests",
    "base_override",
)
# Recorded for audit; a SHA-pinned scope exception is an approved artefact, not a relaxation.
RECORDED_CHECK_KEYS: tuple[str, ...] = (*RELAXED_CHECK_KEYS, "scope_exception_sha256")
DEFAULT_WAIVER_TIERS: tuple[int, ...] = (1, 2)
FINGERPRINT_VERSION = 2
# Evidence publication states (the "pending" column).
PUBLISHED, PENDING, FAILED = 0, 1, 2
MAX_DELTA_CHAIN = 16
_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
EvidenceRef = tuple[str, int]


class AdmissionError(RuntimeError):
    """Raised by callers that turn a refused admission into a hard stop."""


@dataclass(frozen=True)
class CandidateIdentity:
    """The exact commit, attempt, contract, and waiver policy a gate run is bound to."""

    project: str
    task_id: str
    attempt_id: int
    candidate_sha: str
    contract_fingerprint: str
    waiver_tiers: tuple[int, ...] = DEFAULT_WAIVER_TIERS

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AdmissionDecision:
    admitted: bool
    reason: str
    candidate_sha: str
    attempt_id: int
    contract_fingerprint: str
    verification_id: int | None = None
    review_id: int | None = None
    waiver_event_id: int | None = None
    code: str = ""
    branch_sha: str | None = None
    basis: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ContractPolicy:
    """Every effective term that decides what a gate run proves, resolved in one place."""

    repo_root: str
    project: str
    task_id: str
    attempt_id: int
    base_ref: str
    base_sha: str
    acceptance_cmd: str
    require_acceptance: bool
    allowed_paths: tuple[str, ...]
    scope_mode: str
    hard_wall_paths: tuple[str, ...]
    tier: int
    require_coverage: bool
    enforce_opposite_vendor: bool
    hook_set_hash: str
    isolation: str

    def fingerprint(self) -> str:
        return compute_contract_fingerprint(**asdict(self))

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["allowed_paths"] = list(self.allowed_paths)
        payload["hard_wall_paths"] = list(self.hard_wall_paths)
        return payload



def relaxed_check_flags(
    *,
    allow_dirty: bool = False,
    allow_test_deletion: bool = False,
    fast_acceptance_cmd: str | None = None,
    allow_no_acceptance: bool = False,
    allow_zero_tests: bool = False,
    base_override: str | None = None,
    scope_exception_sha256: str | None = None,
) -> dict[str, Any]:
    """Record the effective Stage 1 strictness of one verification run."""
    override = str(base_override).strip() if base_override is not None else ""
    return {
        "allow_dirty": bool(allow_dirty),
        "allow_test_deletion": bool(allow_test_deletion),
        "fast_acceptance": bool(fast_acceptance_cmd and str(fast_acceptance_cmd).strip()),
        "allow_no_acceptance": bool(allow_no_acceptance),
        "allow_zero_tests": bool(allow_zero_tests),
        "base_override": override or None,
        "scope_exception_sha256": scope_exception_sha256 or None,
    }


def flags_are_strict(flags: Mapping[str, Any] | None) -> bool:
    if flags is None:
        return False
    return not any(flags.get(key) for key in RELAXED_CHECK_KEYS)


def compute_contract_fingerprint(
    *,
    repo_root: str | Path,
    project: str,
    task_id: str,
    attempt_id: int,
    base_ref: str | None,
    base_sha: str | None,
    acceptance_cmd: str | None,
    require_acceptance: bool,
    allowed_paths: Sequence[str],
    scope_mode: str,
    hard_wall_paths: Sequence[str],
    tier: int,
    require_coverage: bool,
    enforce_opposite_vendor: bool,
    hook_set_hash: str,
    isolation: str,
) -> str:
    """SHA-256 over canonical JSON of every effective term of the contract."""
    try:
        root = str(Path(repo_root).expanduser().resolve())
    except (OSError, RuntimeError):
        root = str(repo_root)
    payload = {
        "v": FINGERPRINT_VERSION,
        "repo_root": root,
        "project": str(project),
        "task_id": str(task_id),
        "attempt_id": int(attempt_id),
        "base_ref": (base_ref or "").strip(),
        "base_sha": (base_sha or "").strip(),
        "acceptance_cmd": (acceptance_cmd or "").strip(),
        "require_acceptance": bool(require_acceptance),
        "allowed_paths": sorted(str(path) for path in allowed_paths),
        "scope_mode": str(scope_mode or "allowlist"),
        "hard_wall_paths": sorted(str(path) for path in hard_wall_paths),
        "tier": int(tier),
        "require_coverage": bool(require_coverage),
        "enforce_opposite_vendor": bool(enforce_opposite_vendor),
        "hook_set_hash": str(hook_set_hash or ""),
        "isolation": str(isolation or ""),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _load_cfg(cfg: Any) -> Any:
    """The configuration to resolve policy from; an unreadable file raises (fail closed)."""
    if cfg is not None:
        return cfg
    from .config import load_config

    return load_config()


def resolve_contract_policy(
    task: Any, cfg: Any = None, *, hook_set_hash: str = "", isolation: str = "",
) -> ContractPolicy:
    """Resolve every effective contract term for a task row from one configuration.

    CLI, MCP, and the loop all call this, so the same task and configuration always give
    the same fingerprint. A surface may run a stricter critic (for example the MCP gate
    always enforces an opposite-vendor reviewer), but never a weaker one than this policy.
    """
    from .config import resolve_project_defaults, resolve_project_review_spec

    config = _load_cfg(cfg)
    entry = config.projects.get(task.project) or {}
    if not isinstance(entry, Mapping):
        entry = {}
    mode = entry.get("scope_mode", "allowlist")
    walls = entry.get("hard_wall_paths", ()) or ()
    if mode not in ("allowlist", "denylist") or isinstance(walls, (str, bytes)):
        mode, walls = "allowlist", ()
    defaults = resolve_project_defaults(config, task.project)
    review = resolve_project_review_spec(config, task.project)
    acceptance = (task.acceptance_cmd or "").strip() or str(defaults.get("acceptance_cmd") or "").strip()
    return ContractPolicy(
        repo_root=str(task.repo_root),
        project=str(task.project),
        task_id=str(task.task_id),
        attempt_id=int(getattr(task, "attempt_id", 1) or 1),
        base_ref=str(task.base_ref or ""),
        base_sha=str(task.base_sha or ""),
        acceptance_cmd=acceptance,
        require_acceptance=bool(defaults.get("require_acceptance", config.mcp.require_acceptance)),
        allowed_paths=tuple(task.allowed_paths or ()),
        scope_mode=str(mode),
        hard_wall_paths=tuple(str(w) for w in walls),
        tier=int(task.tier),
        require_coverage=bool(review.require_coverage),
        enforce_opposite_vendor=bool(review.enforce_opposite_vendor),
        hook_set_hash=str(hook_set_hash or ""),
        isolation=str(isolation or ""),
    )


def contract_fingerprint_for_task(
    task: Any, cfg: Any = None, *, hook_set_hash: str = "", isolation: str = "",
) -> str:
    """Fingerprint a task row's effective contract (see resolve_contract_policy)."""
    return resolve_contract_policy(task, cfg, hook_set_hash=hook_set_hash, isolation=isolation).fingerprint()


def allowed_waiver_tiers(cfg: Any, project: str | None) -> tuple[int, ...]:
    """Tiers a human may waive for this project; Tier 3 only when configured explicitly."""
    from .config import resolve_project_review_spec

    return tuple(resolve_project_review_spec(_load_cfg(cfg), project).allow_human_waiver_tiers)


def get_task_attempt_id(conn: sqlite3.Connection, project: str, task_id: str) -> int | None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
    if "attempt_id" not in columns:
        row = conn.execute(
            "SELECT 1 FROM tasks WHERE project = ? AND task_id = ?", (project, task_id),
        ).fetchone()
        return 1 if row is not None else None
    row = conn.execute(
        "SELECT attempt_id FROM tasks WHERE project = ? AND task_id = ?", (project, task_id),
    ).fetchone()
    if row is None:
        return None
    return int(row[0] or 1)


def capture_candidate_identity(
    conn: sqlite3.Connection, task: Any, candidate_sha: str, contract_fingerprint: str,
    waiver_tiers: Sequence[int] = DEFAULT_WAIVER_TIERS,
) -> CandidateIdentity:
    attempt = get_task_attempt_id(conn, task.project, task.task_id)
    return CandidateIdentity(
        project=task.project,
        task_id=task.task_id,
        attempt_id=int(attempt if attempt is not None else getattr(task, "attempt_id", 1) or 1),
        candidate_sha=candidate_sha,
        contract_fingerprint=contract_fingerprint,
        waiver_tiers=tuple(sorted(int(t) for t in waiver_tiers)),
    )


def _rows(conn: sqlite3.Connection, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
    cursor = conn.execute(sql, tuple(params))
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _published(row: Mapping[str, Any], table: str, key: str, assume: Collection[EvidenceRef]) -> bool:
    state = int(row.get("pending") or 0)
    if state == PUBLISHED:
        return True
    return state == PENDING and (table, int(row.get(key) or 0)) in assume


def _unpublished_text(row: Mapping[str, Any]) -> str:
    return "failed to persist its receipt" if int(row.get("pending") or 0) == FAILED else "is not published yet"


def latest_verification_for_attempt(
    conn: sqlite3.Connection, project: str, task_id: str, attempt_id: int,
) -> dict[str, Any] | None:
    """The newest live verification of one attempt, whatever its head, result, or publication."""
    rows = _rows(
        conn,
        "SELECT * FROM verifications WHERE project = ? AND task_id = ? "
        "AND COALESCE(superseded, 0) = 0 AND COALESCE(attempt_id, 1) = ? "
        "ORDER BY verification_id DESC LIMIT 1",
        (project, task_id, int(attempt_id)),
    )
    return rows[0] if rows else None


def latest_review_for_candidate(
    conn: sqlite3.Connection, project: str, task_id: str, attempt_id: int, candidate_sha: str,
    contract_fingerprint: str,
) -> dict[str, Any] | None:
    """The newest live, completed review within the exact (attempt, SHA, contract) tuple.

    A late review started under another contract never shadows a valid approval, while a
    later rejection inside the tuple still wins.
    """
    rows = _rows(
        conn,
        "SELECT * FROM critic_reviews WHERE project = ? AND task_id = ? AND head_sha = ? "
        "AND COALESCE(superseded, 0) = 0 AND COALESCE(attempt_id, 1) = ? "
        "AND contract_fingerprint = ? AND verdict != 'error' "
        "ORDER BY review_id DESC LIMIT 1",
        (project, task_id, candidate_sha, int(attempt_id), contract_fingerprint),
    )
    return rows[0] if rows else None


def latest_waiver_for_candidate(
    conn: sqlite3.Connection, project: str, task_id: str, attempt_id: int, candidate_sha: str,
) -> dict[str, Any] | None:
    rows = _rows(
        conn,
        "SELECT * FROM waivers WHERE project = ? AND task_id = ? AND head_sha = ? "
        "AND COALESCE(superseded, 0) = 0 AND attempt_id = ? "
        "ORDER BY waiver_id DESC LIMIT 1",
        (project, task_id, candidate_sha, int(attempt_id)),
    )
    return rows[0] if rows else None


def _relaxed_flags_of(row: Mapping[str, Any]) -> dict[str, Any] | None:
    raw = row.get("relaxed_flags_json")
    if not raw:
        return None
    try:
        flags = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return flags if isinstance(flags, dict) else None


def stage1_evidence_problem(
    conn: sqlite3.Connection, *, project: str, task_id: str, attempt_id: int, head_sha: str,
    contract_fingerprint: str, assume_published: Collection[EvidenceRef] = (),
) -> tuple[tuple[str, str] | None, dict[str, Any] | None]:
    """The one Stage 1 rule shared by admission and review prerequisites.

    Returns ((code, reason) or None, latest row). The latest live verification of the
    attempt must be published, on head_sha, under the contract, passing, and strict.
    It never searches back past a later result.
    """
    label = f"{project}/{task_id}"
    if not contract_fingerprint or attempt_id is None:
        return ("missing_contract", f"{label}: Stage 1 identity (attempt and contract) is required"), None
    row = latest_verification_for_attempt(conn, project, task_id, attempt_id)
    if row is None:
        return ("no_verification",
                f"{label} has no passing Stage 1 verification on branch head {head_sha[:12]} "
                f"(no live verification for attempt {attempt_id})"), None
    if not _published(row, "verifications", "verification_id", assume_published):
        return ("evidence_pending",
                f"{label}: latest Stage 1 verification {row.get('verification_id')} {_unpublished_text(row)}; "
                "re-run verify"), row
    if row.get("head_sha") != head_sha:
        return ("verification_head_mismatch",
                f"{label} has no passing Stage 1 verification on branch head {head_sha[:12]} "
                f"(branch moved since Stage 1 verified {str(row.get('head_sha'))[:12]}; "
                "re-run verify and review on the new head)"), row
    if (row.get("contract_fingerprint") or "") != contract_fingerprint:
        return ("verification_contract_mismatch",
                f"{label}: latest Stage 1 verification was run under a different contract or attempt; "
                "re-run verify"), row
    if not row.get("passed"):
        return ("verification_failed",
                f"{label} has no passing Stage 1 verification on branch head {head_sha[:12]} "
                "(latest run failed)"), row
    flags = _relaxed_flags_of(row)
    if int(row.get("strict_checks") or 0) != 1 or not flags_are_strict(flags):
        relaxed = sorted(key for key in RELAXED_CHECK_KEYS if (flags or {}).get(key)) or ["unrecorded"]
        return ("relaxed_checks",
                f"{label}: latest Stage 1 verification used relaxed checks ({', '.join(relaxed)}); "
                "run a strict 'pitloop verify'"), row
    return None, row


REVIEW_POLICY_OPT_OUTS = ("enforce_opposite_vendor", "require_coverage")


def resolve_review_policy(
    review_spec: Any = None, *, allow_same_vendor: bool = False, skip_coverage: bool = False,
    demand_opposite_vendor: bool = False, demand_coverage: bool = False,
) -> tuple[tuple[bool, bool], tuple[str, ...]]:
    """The one review policy CLI review, MCP pitloop_gate, and the unattended loop share.

    Returns ((require_coverage, enforce_opposite_vendor), opt_outs). Every surface defaults
    to strict. An explicit opt-out (a CLI flag, or an active 'pitloop use' override that
    allows the same family) relaxes a rule only when neither the project's config nor an
    explicit demand flag requires it; the relaxed rule is named in opt_outs so the receipt
    records it.
    """
    config_coverage = bool(getattr(review_spec, "require_coverage", False)) or bool(demand_coverage)
    config_vendor = bool(getattr(review_spec, "enforce_opposite_vendor", False)) or bool(demand_opposite_vendor)
    coverage = config_coverage or not skip_coverage
    vendor = config_vendor or not allow_same_vendor
    opt_outs = tuple(
        name for name, kept in (("enforce_opposite_vendor", vendor), ("require_coverage", coverage)) if not kept
    )
    return (coverage, vendor), opt_outs


def required_review_strictness(verification: Mapping[str, Any] | None) -> tuple[bool, bool]:
    """(require_coverage, enforce_opposite_vendor) the contract demands of every review.

    Read from the policy Stage 1 recorded under the same fingerprint; the record is trusted
    only when it re-hashes to that fingerprint. Anything else demands full strictness.
    """
    raw = (verification or {}).get("policy_json")
    try:
        recorded = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        recorded = None
    if isinstance(recorded, dict):
        try:
            if compute_contract_fingerprint(**recorded) == (verification or {}).get("contract_fingerprint"):
                return bool(recorded.get("require_coverage")), bool(recorded.get("enforce_opposite_vendor"))
        except TypeError:
            pass
    return True, True


def review_strictness_problem(review: Mapping[str, Any], required: tuple[bool, bool]) -> str | None:
    """A review must have run at least as strictly as the contract requires."""
    need_coverage, need_vendor = required
    weaker = []
    if need_coverage and not int(review.get("require_coverage") or 0):
        weaker.append("require_coverage")
    if need_vendor and not int(review.get("enforce_opposite_vendor") or 0):
        weaker.append("enforce_opposite_vendor")
    if weaker:
        return f"review {review.get('review_id')} ran without {', '.join(weaker)} required by the contract"
    return None


def _review_range_problem(
    conn: sqlite3.Connection, review: Mapping[str, Any], verification: Mapping[str, Any],
    *, attempt_id: int, contract_fingerprint: str, required: tuple[bool, bool] = (True, True),
) -> str | None:
    """Check an approval covers the whole range Stage 1 verified (full, or a valid delta chain).

    Every review in the chain must be at least as strict as the contract requires.
    """
    verified_base = verification.get("base_sha")
    current: Mapping[str, Any] = review
    for _ in range(MAX_DELTA_CHAIN):
        strictness = review_strictness_problem(current, required)
        if strictness is not None:
            return strictness
        if current.get("base_sha") != verified_base:
            return (f"review {current.get('review_id')} covered base {str(current.get('base_sha'))[:12]}, "
                    f"not the verified base {str(verified_base)[:12]}")
        if (current.get("review_mode") or "full") != "delta":
            return None
        prior_head = current.get("prior_head_sha")
        if not prior_head:
            return f"delta review {current.get('review_id')} has no recorded prior head"
        prior = _rows(
            conn,
            "SELECT * FROM critic_reviews WHERE project = ? AND task_id = ? AND head_sha = ? "
            "AND COALESCE(superseded, 0) = 0 AND COALESCE(attempt_id, 1) = ? AND contract_fingerprint = ? "
            "AND verdict != 'error' AND COALESCE(pending, 0) = 0 AND review_id < ? "
            "ORDER BY review_id DESC LIMIT 1",
            (review.get("project"), review.get("task_id"), prior_head, int(attempt_id),
             contract_fingerprint, int(current.get("review_id") or 0)),
        )
        if not prior:
            return (f"delta review {current.get('review_id')} builds on {str(prior_head)[:12]}, which no "
                    "published review of this attempt and contract covers")
        current = prior[0]
    return "delta review chain is too long to validate"


def qualifying_delta_base(
    conn: sqlite3.Connection, *, project: str, task_id: str, attempt_id: int, contract_fingerprint: str,
    base_sha: str, required: tuple[bool, bool],
) -> dict[str, Any] | None:
    """The prior review a delta review may build on, using admission's own criteria.

    Only the newest published, completed review of the same attempt and contract counts,
    and only if it (and its own chain) covers base_sha with the required strictness.
    None means the next review must be a full one.
    """
    rows = _rows(
        conn,
        "SELECT * FROM critic_reviews WHERE project = ? AND task_id = ? "
        "AND COALESCE(superseded, 0) = 0 AND COALESCE(attempt_id, 1) = ? AND contract_fingerprint = ? "
        "AND verdict != 'error' AND COALESCE(pending, 0) = 0 ORDER BY review_id DESC LIMIT 1",
        (project, task_id, int(attempt_id), contract_fingerprint),
    )
    if not rows:
        return None
    prior = rows[0]
    problem = _review_range_problem(
        conn, prior, {"base_sha": base_sha}, attempt_id=attempt_id,
        contract_fingerprint=contract_fingerprint, required=required,
    )
    return None if problem is not None else prior


def waiver_is_expired(waiver: Mapping[str, Any], now: datetime | None = None) -> bool:
    raw = waiver.get("expires_at")
    if raw in (None, ""):
        return False
    try:
        expires = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError:
        return True  # an unreadable expiry never extends a waiver
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    current = now if now is not None else datetime.now(timezone.utc)
    return current >= expires


def admit_candidate(
    conn: sqlite3.Connection,
    task: Any,
    candidate_sha: str,
    *,
    repo_root: str | Path,
    contract_fingerprint: str,
    allow_human_waiver_tiers: Sequence[int] = DEFAULT_WAIVER_TIERS,
    require_ready_state: bool = False,
    now: datetime | None = None,
    assume_published: Collection[EvidenceRef] = (),
    worktree_head_sha: str | None = None,
) -> AdmissionDecision:
    """Decide, fail-closed, whether candidate_sha may enter a wave branch.

    assume_published names pending rows the caller publishes in the same step, so a gate
    can decide its final state before it exposes the evidence. The task branch is always
    resolved and must equal the candidate; a gate also passes worktree_head_sha (the
    worktree HEAD it just re-read), which must match as well.
    """
    from .critic import should_run_critic
    from .worktree import resolve_ref_sha

    attempt = int(getattr(task, "attempt_id", 1) or 1)
    sha = (candidate_sha or "").strip()
    fingerprint = (contract_fingerprint or "").strip()
    found: dict[str, Any] = {}
    assume = {(str(t), int(i)) for t, i in assume_published}

    def decide(admitted: bool, code: str, reason: str, basis: str | None = None) -> AdmissionDecision:
        return AdmissionDecision(
            admitted=admitted, reason=reason, candidate_sha=sha, attempt_id=attempt,
            contract_fingerprint=fingerprint, code=code, basis=basis,
            verification_id=found.get("verification_id"), review_id=found.get("review_id"),
            waiver_event_id=found.get("waiver_event_id"), branch_sha=found.get("branch_sha"),
        )

    label = f"{task.project}/{task.task_id}"
    if not _SHA_RE.fullmatch(sha):
        return decide(False, "invalid_candidate", f"{label}: candidate {candidate_sha!r} is not a full commit SHA")
    if not fingerprint:
        return decide(False, "missing_contract", f"{label}: no contract fingerprint supplied")
    try:
        try:
            ensure_admission_schema(conn)
        except sqlite3.OperationalError:
            pass  # a read-only store still answers when its columns already exist
        stored_attempt = get_task_attempt_id(conn, task.project, task.task_id)
        if stored_attempt is None:
            return decide(False, "task_missing", f"{label}: task row is missing")
        if stored_attempt != attempt:
            return decide(
                False, "attempt_mismatch",
                f"{label}: attempt {attempt} is superseded by attempt {stored_attempt}",
            )
        if require_ready_state and getattr(task, "state", None) != "ready_to_merge":
            return decide(
                False, "not_ready",
                f"{label} is in state {getattr(task, 'state', None)!r} (must be 'ready_to_merge')",
            )
        try:
            branch_sha = resolve_ref_sha(Path(repo_root), task.branch)
        except Exception as error:
            return decide(False, "branch_unresolvable", f"{label}: cannot resolve branch {task.branch!r}: {error}")
        found["branch_sha"] = branch_sha
        if branch_sha != sha:
            return decide(
                False, "branch_drift",
                f"{label}: branch {task.branch!r} drifted; candidate {sha[:12]} but branch head is "
                f"{branch_sha[:12]} (re-run verify and review on the new head)",
            )
        if worktree_head_sha is not None and worktree_head_sha.strip() != sha:
            return decide(
                False, "worktree_drift",
                f"{label}: worktree HEAD {worktree_head_sha.strip()[:12] or 'unknown'} is not the candidate "
                f"{sha[:12]} (HEAD moved or the worktree is detached from {task.branch!r})",
            )
        problem, verification = stage1_evidence_problem(
            conn, project=task.project, task_id=task.task_id, attempt_id=attempt, head_sha=sha,
            contract_fingerprint=fingerprint, assume_published=assume,
        )
        if verification is not None:
            found["verification_id"] = verification.get("verification_id")
        if problem is not None:
            return decide(False, problem[0], problem[1])
        assert verification is not None
        if not should_run_critic(int(task.tier))[0]:
            return decide(True, "admitted", f"{label}: Tier {task.tier} strict Stage 1 passed on {sha[:12]}", "tier1_verified")

        review = latest_review_for_candidate(conn, task.project, task.task_id, attempt, sha, fingerprint)
        review_problem: tuple[str, str]
        if review is None:
            hint = ""
            other = _rows(
                conn,
                "SELECT verdict, review_id FROM critic_reviews WHERE project = ? AND task_id = ? AND head_sha = ? "
                "AND COALESCE(superseded, 0) = 0 AND COALESCE(attempt_id, 1) = ? AND verdict != 'error' "
                "ORDER BY review_id DESC LIMIT 1",
                (task.project, task.task_id, sha, attempt),
            )
            if other:
                # Diagnostic only: a review outside the (attempt, contract) tuple never counts.
                hint = (f"; the latest review of this head (review {other[0]['review_id']}, verdict "
                        f"{other[0]['verdict']!r}) was bound to a different or unrecorded contract")
            review_problem = ("review_missing", f"no completed critic review of {sha[:12]} under the current contract{hint}")
        else:
            found["review_id"] = review.get("review_id")
            if not _published(review, "critic_reviews", "review_id", assume):
                review_problem = ("evidence_pending", f"latest critic review {review.get('review_id')} {_unpublished_text(review)}")
            elif review.get("verdict") != "approve":
                review_problem = (
                    "review_not_approved",
                    f"latest critic verdict on {sha[:12]} is {review.get('verdict')!r}",
                )
            else:
                range_problem = _review_range_problem(
                    conn, review, verification, attempt_id=attempt, contract_fingerprint=fingerprint,
                    required=required_review_strictness(verification),
                )
                if range_problem is not None:
                    review_problem = ("review_range_mismatch", range_problem)
                else:
                    return decide(
                        True, "admitted",
                        f"{label}: strict Stage 1 and critic approval on {sha[:12]}", "review_approved",
                    )

        waiver = latest_waiver_for_candidate(conn, task.project, task.task_id, attempt, sha)
        if waiver is not None and _published(waiver, "waivers", "event_id", assume):
            found["waiver_event_id"] = waiver.get("event_id") or waiver.get("waiver_id")
            if int(task.tier) not in tuple(int(t) for t in allow_human_waiver_tiers):
                return decide(
                    False, "waiver_tier_forbidden",
                    f"{label}: {review_problem[1]}; Tier {task.tier} cannot be waived by a human "
                    f"(allowed tiers: {sorted(set(int(t) for t in allow_human_waiver_tiers))})",
                )
            if (waiver.get("contract_fingerprint") or "") != fingerprint:
                return decide(
                    False, "waiver_contract_mismatch",
                    f"{label}: {review_problem[1]}; the human waiver covers a different contract",
                )
            if waiver_is_expired(waiver, now):
                return decide(
                    False, "waiver_expired",
                    f"{label}: {review_problem[1]}; the human waiver expired at {waiver.get('expires_at')}",
                )
            return decide(
                True, "admitted",
                f"{label}: strict Stage 1 and human waiver by {waiver.get('actor')} on {sha[:12]}",
                "human_waiver",
            )
        return decide(
            False, review_problem[0],
            f"{label} (Tier {task.tier}): {review_problem[1]} (must be 'approve' under the current "
            "contract, or waived via 'pitloop accept' on this exact head)",
        )
    except sqlite3.Error as error:
        return decide(False, "evidence_unreadable", f"{label}: admission evidence unreadable: {error}")


def supersede_task_evidence(
    conn: sqlite3.Connection, project: str, task_id: str, *, include_tokens: bool = False,
) -> None:
    """Mark every earlier verification, review, waiver, and accepted event as superseded.

    Runs in the caller's transaction.
    """
    ensure_admission_schema(conn)
    tables = ["critic_reviews", "verifications", "waivers"]
    if include_tokens:
        tables.append("token_turns")
    for table in tables:
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "superseded" not in columns:
            continue
        conn.execute(
            f"UPDATE {table} SET superseded = 1 WHERE project = ? AND task_id = ?",
            (project, task_id),
        )
    conn.execute(
        "UPDATE task_events SET superseded = 1 WHERE project = ? AND task_id = ? AND source = 'accepted'",
        (project, task_id),
    )


# Evidence tables and the key columns by which a row may be published or marked failed.
EVIDENCE_KEYS: dict[str, frozenset[str]] = {
    "verifications": frozenset({"verification_id"}),
    "critic_reviews": frozenset({"review_id"}),
    "waivers": frozenset({"waiver_id", "event_id"}),
}


def set_evidence_state(conn: sqlite3.Connection, table: str, key: str, row_id: int, state: int) -> None:
    """Set one evidence row's publication state in the caller's transaction."""
    if key not in EVIDENCE_KEYS.get(table, frozenset()) or state not in (PUBLISHED, PENDING, FAILED):
        raise ValueError(f"not an evidence row: {table}.{key} state={state}")
    conn.execute(f"UPDATE {table} SET pending = ? WHERE {key} = ?", (int(state), int(row_id)))
