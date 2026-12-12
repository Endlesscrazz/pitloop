"""Shared fail-closed admission gate for wave integration candidates.

One contract decides whether a commit may enter a ``wave/*`` integration branch. The
interactive ``pitloop queue``, the MCP gate, and the unattended loop all call
:func:`admit_candidate`, and the merge queue calls it again right before each ``git merge``.

A candidate is admitted only when every rule below holds; any mismatch refuses it:

* the task branch still points at exactly ``candidate_sha`` (no reuse across a rebase);
* the latest live Stage 1 verification for the active attempt ran on that SHA, under the
  same contract fingerprint, passed, and used no relaxed check flags;
* for critic tiers, the latest live completed review of that SHA for the active attempt
  approved it under the same contract, or a live, unexpired human waiver covers the same
  attempt, SHA, and contract and the tier allows waivers.

Evidence is "live" when it is not superseded. Recreating a task or amending its contract
supersedes earlier evidence.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Mapping, Sequence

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
FINGERPRINT_VERSION = 1
_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


class AdmissionError(RuntimeError):
    """Raised by callers that turn a refused admission into a hard stop."""


@dataclass(frozen=True)
class CandidateIdentity:
    """The exact commit, attempt, and contract that a gate run is bound to."""

    project: str
    task_id: str
    attempt_id: int
    candidate_sha: str
    contract_fingerprint: str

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
    base_sha: str | None,
    acceptance_cmd: str | None,
    allowed_paths: Sequence[str],
    scope_mode: str,
    hard_wall_paths: Sequence[str],
    tier: int,
    require_coverage: bool,
    enforce_opposite_vendor: bool,
    hook_set_hash: str,
    isolation: str,
) -> str:
    """SHA-256 over canonical JSON of every term that decides what a gate run proves."""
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
        "base_sha": (base_sha or "").strip(),
        "acceptance_cmd": (acceptance_cmd or "").strip(),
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
    if cfg is not None:
        return cfg
    try:
        from .config import load_config

        return load_config()
    except Exception:
        return None


def contract_fingerprint_for_task(
    task: Any,
    cfg: Any = None,
    *,
    require_coverage: bool = False,
    enforce_opposite_vendor: bool | None = None,
    hook_set_hash: str = "",
    isolation: str = "",
    scope_mode: str | None = None,
    hard_wall_paths: Sequence[str] | None = None,
) -> str:
    """Fingerprint a task row's active contract, filling policy terms from configuration.

    Interactive and MCP gates use the defaults; the unattended loop passes its envelope's
    hook_set_hash and isolation so loop evidence is bound to that envelope.
    """
    config = _load_cfg(cfg)
    entry: Mapping[str, Any] = {}
    if config is not None:
        candidate = getattr(config, "projects", {}).get(task.project)
        if isinstance(candidate, Mapping):
            entry = candidate
    mode = scope_mode if scope_mode is not None else entry.get("scope_mode", "allowlist")
    walls = hard_wall_paths if hard_wall_paths is not None else entry.get("hard_wall_paths", ())
    if mode not in ("allowlist", "denylist") or isinstance(walls, (str, bytes)):
        mode, walls = "allowlist", ()
    if enforce_opposite_vendor is None:
        enforce_opposite_vendor = False
        if config is not None:
            try:
                from .config import resolve_project_review_spec

                enforce_opposite_vendor = bool(
                    resolve_project_review_spec(config, task.project).enforce_opposite_vendor
                )
            except Exception:
                enforce_opposite_vendor = False
    return compute_contract_fingerprint(
        repo_root=task.repo_root,
        project=task.project,
        task_id=task.task_id,
        attempt_id=int(getattr(task, "attempt_id", 1) or 1),
        base_sha=task.base_sha,
        acceptance_cmd=task.acceptance_cmd,
        allowed_paths=tuple(task.allowed_paths or ()),
        scope_mode=str(mode),
        hard_wall_paths=tuple(walls or ()),
        tier=int(task.tier),
        require_coverage=require_coverage,
        enforce_opposite_vendor=bool(enforce_opposite_vendor),
        hook_set_hash=hook_set_hash,
        isolation=isolation,
    )


def allowed_waiver_tiers(cfg: Any, project: str | None) -> tuple[int, ...]:
    """Tiers a human may waive for this project; Tier 3 only when configured explicitly."""
    config = _load_cfg(cfg)
    if config is None:
        return DEFAULT_WAIVER_TIERS
    try:
        from .config import resolve_project_review_spec

        return tuple(resolve_project_review_spec(config, project).allow_human_waiver_tiers)
    except Exception:
        return DEFAULT_WAIVER_TIERS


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
) -> CandidateIdentity:
    attempt = get_task_attempt_id(conn, task.project, task.task_id)
    return CandidateIdentity(
        project=task.project,
        task_id=task.task_id,
        attempt_id=int(attempt if attempt is not None else getattr(task, "attempt_id", 1) or 1),
        candidate_sha=candidate_sha,
        contract_fingerprint=contract_fingerprint,
    )


def _rows(conn: sqlite3.Connection, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
    cursor = conn.execute(sql, tuple(params))
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def latest_verification_for_attempt(
    conn: sqlite3.Connection, project: str, task_id: str, attempt_id: int,
) -> dict[str, Any] | None:
    """The newest live verification of one attempt, whatever its head or result."""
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
) -> dict[str, Any] | None:
    """The newest live, completed (non-error) review of exactly this candidate."""
    rows = _rows(
        conn,
        "SELECT * FROM critic_reviews WHERE project = ? AND task_id = ? AND head_sha = ? "
        "AND COALESCE(superseded, 0) = 0 AND COALESCE(attempt_id, 1) = ? AND verdict != 'error' "
        "ORDER BY review_id DESC LIMIT 1",
        (project, task_id, candidate_sha, int(attempt_id)),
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


def supersede_task_evidence(
    conn: sqlite3.Connection, project: str, task_id: str, *, include_tokens: bool = False,
) -> None:
    """Mark every earlier verification, review, and waiver of a task as superseded.

    Runs in the caller's transaction. Accepted audit events are flagged too, so a
    legacy reader of ``task_events`` cannot count them either.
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


def _parse_time(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def waiver_is_expired(waiver: Mapping[str, Any], now: datetime | None = None) -> bool:
    raw = waiver.get("expires_at")
    if raw in (None, ""):
        return False
    expires = _parse_time(str(raw))
    if expires is None:
        return True  # an unreadable expiry never extends a waiver
    current = now if now is not None else datetime.now(timezone.utc)
    return current >= expires


def _relaxed_flags_of(row: Mapping[str, Any]) -> dict[str, Any] | None:
    raw = row.get("relaxed_flags_json")
    if not raw:
        return None
    try:
        flags = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return flags if isinstance(flags, dict) else None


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
) -> AdmissionDecision:
    """Decide, fail-closed, whether ``candidate_sha`` may enter a wave branch."""
    from .critic import should_run_critic
    from .worktree import resolve_ref_sha

    attempt = int(getattr(task, "attempt_id", 1) or 1)
    sha = (candidate_sha or "").strip()
    fingerprint = (contract_fingerprint or "").strip()
    found: dict[str, Any] = {}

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
        verification = latest_verification_for_attempt(conn, task.project, task.task_id, attempt)
        if verification is None:
            return decide(
                False, "no_verification",
                f"{label} has no passing Stage 1 verification on branch head {sha[:12]} "
                f"(no live verification for attempt {attempt})",
            )
        found["verification_id"] = verification.get("verification_id")
        if verification.get("head_sha") != sha:
            return decide(
                False, "verification_head_mismatch",
                f"{label} has no passing Stage 1 verification on branch head {sha[:12]} "
                f"(branch moved since Stage 1 verified {str(verification.get('head_sha'))[:12]}; "
                "re-run verify and review on the new head)",
            )
        if (verification.get("contract_fingerprint") or "") != fingerprint:
            return decide(
                False, "verification_contract_mismatch",
                f"{label}: latest Stage 1 verification was run under a different contract; re-run verify",
            )
        if not verification.get("passed"):
            return decide(
                False, "verification_failed",
                f"{label} has no passing Stage 1 verification on branch head {sha[:12]} (latest run failed)",
            )
        flags = _relaxed_flags_of(verification)
        if int(verification.get("strict_checks") or 0) != 1 or not flags_are_strict(flags):
            relaxed = sorted(key for key in RELAXED_CHECK_KEYS if (flags or {}).get(key)) or ["unrecorded"]
            return decide(
                False, "relaxed_checks",
                f"{label}: latest Stage 1 verification used relaxed checks ({', '.join(relaxed)}); "
                "run a strict 'pitloop verify'",
            )
        if not should_run_critic(int(task.tier))[0]:
            return decide(True, "admitted", f"{label}: Tier {task.tier} strict Stage 1 passed on {sha[:12]}", "tier1_verified")

        review = latest_review_for_candidate(conn, task.project, task.task_id, attempt, sha)
        review_problem: tuple[str, str]
        if review is None:
            review_problem = ("review_missing", f"no completed critic review of {sha[:12]}")
        else:
            found["review_id"] = review.get("review_id")
            if review.get("verdict") != "approve":
                review_problem = (
                    "review_not_approved",
                    f"latest critic verdict on {sha[:12]} is {review.get('verdict')!r}",
                )
            elif (review.get("contract_fingerprint") or "") != fingerprint:
                review_problem = (
                    "review_contract_mismatch",
                    f"critic review {review.get('review_id')} approved {sha[:12]} under a different "
                    "contract or attempt",
                )
            else:
                return decide(
                    True, "admitted",
                    f"{label}: strict Stage 1 and critic approval on {sha[:12]}", "review_approved",
                )

        waiver = latest_waiver_for_candidate(conn, task.project, task.task_id, attempt, sha)
        if waiver is not None:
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
