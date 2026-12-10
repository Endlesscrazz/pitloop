"""Critic-vs-outcome calibration (Cohen's kappa) and multi-harness benchmark scorecards."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import subprocess
from typing import Any

from .router import _lane
from .worktree import WorktreeError, is_branch_merged, resolve_ref_sha


def _parse_iso_ts(raw: str | None) -> float:
    if not raw or not str(raw).strip():
        return float("-inf")
    normalized = str(raw).strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return float("-inf")


def _safe_git_merged(repo_p: Path, ref_or_sha: str, base_ref: str) -> bool | None:
    try:
        return is_branch_merged(repo_p, ref_or_sha, base_ref)
    except WorktreeError:
        return None


def is_archived_task_merged(
    repo_root: str | None, branch: str | None, base_ref: str | None,
    base_sha: str | None, arch_source: str, *, connection: sqlite3.Connection | None = None,
    project: str | None = None, task_id: str | None = None,
) -> bool:
    """Confirm an archive records a merge or a merged branch with new work."""
    if arch_source in ("queue", "merge"):
        return True
    if repo_root and (Path(repo_root) / ".git").exists():
        repo_p = Path(repo_root)
        bref = base_ref or "main"
        chk = _safe_git_merged(repo_p, branch, bref) if branch else None
        if chk is True:
            if not base_sha:
                return True
            try:
                tip = resolve_ref_sha(repo_p, branch)
                return tip != base_sha and _safe_git_merged(repo_p, base_sha, tip) is True
            except WorktreeError:
                return False
        cut = _load_task_cuts(connection).get((project, task_id)) if connection is not None and project and task_id else None
        cutoff = cut[0] if cut and cut[2] >= 2 else float("-inf")
        if connection is not None and project and task_id and (chk is None or base_sha):
            for table in ("critic_reviews", "verifications"):
                columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                if not columns:
                    continue
                active = " AND COALESCE(superseded, 0) = 0" if "superseded" in columns else ""
                for sha, ts in connection.execute(
                    f"SELECT head_sha, created_at FROM {table} WHERE project = ? AND task_id = ?" + active,
                    (project, task_id),
                ):
                    if (sha and len(sha) >= 7 and sha != (base_sha or "") and _parse_iso_ts(ts) >= cutoff
                            and _safe_git_merged(repo_p, sha, bref) is True):
                        return True
        if chk is None and branch:
            for path, _ in _git_reflog_paths(repo_p, bref):
                try:
                    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                for line in lines:
                    fields, _, message = line.partition("\t")
                    shas = fields.split()
                    if cutoff != float("-inf"):
                        try:
                            if int(shas[-2]) + 1 < cutoff:
                                continue
                        except (ValueError, IndexError):
                            continue
                    if (message.startswith((f"merge {branch}:", f"merge refs/heads/{branch}:"))
                            and len(shas) >= 2 and shas[1] != (base_sha or "")
                            and (not base_sha or _safe_git_merged(repo_p, base_sha, shas[1]) is True)
                            and _safe_git_merged(repo_p, shas[1], bref) is True):
                        return True
    return False


def _resolve_git_dirs(repo_p: Path) -> tuple[Path, Path] | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_p), "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
            capture_output=True, text=True, timeout=5,
        )
        lines = result.stdout.splitlines()
        if result.returncode == 0 and len(lines) == 2:
            return Path(lines[0]), Path(lines[1])
    except (OSError, subprocess.TimeoutExpired):
        pass
    return (repo_p / ".git", repo_p / ".git") if (repo_p / ".git").is_dir() else None


def _git_reflog_paths(repo_p: Path, base_ref_s: str) -> list[tuple[Path, bool]]:
    dirs = _resolve_git_dirs(repo_p)
    if dirs is None:
        return []
    git_dir, common_dir = dirs
    logs_dir = common_dir / "logs"
    if base_ref_s == "HEAD":
        try:
            result = subprocess.run(["git", "-C", str(repo_p), "symbolic-ref", "--quiet", "HEAD"],
                                    capture_output=True, text=True, timeout=10)
            sym = result.stdout.strip() if result.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            sym = ""
        return ([(logs_dir / sym, False)] if sym else []) + [(git_dir / "logs/HEAD", True)] + (
            [(logs_dir / "HEAD", True)] if git_dir != common_dir else [])
    return [(logs_dir / (base_ref_s if base_ref_s.startswith("refs/") else f"refs/heads/{base_ref_s}"), False)]


def _resolve_git_merged_tip(
    repo_p: Path, branch_s: str, base_ref_s: str, base_sha_s: str,
    merged_candidates: list[tuple[float, str]], *, other_task_bases: set[str] | None = None,
) -> str | None:
    """Resolve the merged revision, including fixes that received no review."""
    def git(*args: str) -> str | None:
        try:
            result = subprocess.run(
                ["git", "-C", str(repo_p), *args], capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.stdout.strip() if result.returncode == 0 else None

    if branch_s:
        tip = git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch_s}^{{commit}}")
        if (tip and _safe_git_merged(repo_p, tip, base_ref_s) is True
                and (not merged_candidates or _safe_git_merged(repo_p, merged_candidates[-1][1], tip) is True)):
            return tip
    if not merged_candidates:
        return None
    candidate = merged_candidates[-1][1]
    base_exists = base_sha_s and git("rev-parse", "--verify", "--quiet", f"{base_sha_s}^{{commit}}")
    merge_range = [f"{base_sha_s}..{base_ref_s}"] if base_exists else [base_ref_s, "-n", "50"]
    for parents in (git("log", "--merges", "--reverse", "--format=%P", *merge_range) or "").splitlines():
        parts = parents.split()
        if len(parts) < 2:
            continue
        for parent in parts[1:]:
            if (_safe_git_merged(repo_p, candidate, parent) is True
                    and _safe_git_merged(repo_p, candidate, parts[0]) is False):
                return parent
    for reflog_path, skip_checkouts in _git_reflog_paths(repo_p, base_ref_s):
        if not reflog_path.is_file():
            continue
        try:
            lines = reflog_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for line in lines:
            if skip_checkouts and line.partition("\t")[2].startswith("checkout:"):
                continue
            fields = line.split(maxsplit=2)
            if len(fields) < 2:
                continue
            old_sha, new_sha = fields[:2]
            if (len(old_sha) != 40 or len(new_sha) != 40
                    or any(c not in "0123456789abcdefABCDEF" for c in old_sha + new_sha)):
                continue
            if (_safe_git_merged(repo_p, candidate, new_sha) is True
                    and (set(old_sha) == {"0"}
                         or _safe_git_merged(repo_p, candidate, old_sha) is False)):
                parents = (git("rev-list", "--parents", "-n", "1", new_sha) or "").split()
                for parent in parents[2:]:
                    if _safe_git_merged(repo_p, candidate, parent) is True:
                        return parent
                return new_sha
    return candidate


def _load_task_cuts(
    connection: sqlite3.Connection,
) -> dict[tuple[str, str], tuple[float, int, int]]:
    """Return the latest creation timestamp, event ID, and creation count per task."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(task_events)")}
    if not columns:
        return {}
    timestamp = "created_at" if "created_at" in columns else "NULL"
    rows = connection.execute(
        f"SELECT event_id, project, task_id, {timestamp} FROM task_events WHERE from_state IS NULL"
    ).fetchall()
    cuts = {}
    for event_id, proj, tid, created_at in sorted(
        rows, key=lambda row: (_parse_iso_ts(row[3]), int(row[0]))
    ):
        key = (str(proj), str(tid))
        count = cuts[key][2] + 1 if key in cuts else 1
        cuts[key] = (_parse_iso_ts(created_at), int(event_id), count)
    return cuts


def _load_archive_events(
    connection: sqlite3.Connection,
) -> dict[tuple[str, str], tuple[str | None, str, str | None]]:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(task_events)")}
    if not columns:
        return {}
    timestamp = "created_at" if "created_at" in columns else "NULL"
    rows = connection.execute(
        "SELECT event_id, project, task_id, from_state, source, reason, "
        f"{timestamp} FROM task_events WHERE to_state = 'archived'"
    ).fetchall()
    latest_cuts = _load_task_cuts(connection)
    archive_events = {}
    for event_id, proj, tid, from_state, source, reason, _ in sorted(
        rows, key=lambda row: (_parse_iso_ts(row[6]), int(row[0]))
    ):
        key = (str(proj), str(tid))
        cut = latest_cuts.get(key)
        if cut is not None and int(event_id) < cut[1]:
            continue
        archive_events[key] = (
            str(from_state) if from_state is not None else None,
            str(source or ""),
            str(reason) if reason is not None else None,
        )
    return archive_events


def _cohens_kappa(tp: int, tn: int, fp: int, fn: int) -> float | None:
    total = tp + tn + fp + fn
    if total == 0:
        return None
    po = (tp + tn) / total
    p_critic_pos = (tp + fp) / total
    p_critic_neg = (tn + fn) / total
    p_actual_pos = (tp + fn) / total
    p_actual_neg = (tn + fp) / total
    pe = p_critic_pos * p_actual_pos + p_critic_neg * p_actual_neg
    if abs(1.0 - pe) < 1e-12:
        return None
    return round((po - pe) / (1.0 - pe), 4)


def _confusion_metrics(tp: int, tn: int, fp: int, fn: int) -> dict[str, Any]:
    total = tp + tn + fp + fn
    agreement = round((tp + tn) / total, 4) if total else None
    precision = round(tp / (tp + fp), 4) if (tp + fp) else None
    false_block_rate = round(fn / (tp + fn), 4) if (tp + fn) else None
    false_approve_rate = round(fp / (tn + fp), 4) if (tn + fp) else None
    return {
        "n_tasks": total,
        "tp_approved_merged": tp,
        "tn_blocked_failed": tn,
        "fp_approved_failed": fp,
        "fn_blocked_merged": fn,
        "agreement_rate": agreement,
        "precision": precision,
        "false_block_rate": false_block_rate,
        "false_approve_rate": false_approve_rate,
        "cohens_kappa": _cohens_kappa(tp, tn, fp, fn),
    }


_FALSE_BLOCK_DISPOSITIONS = (
    "trivial_accepted", "noise_excluded", "fold_induced_churn", "process_churn",
)
_FINDING_COLUMNS = {"reviewer", "model", "severity", "disposition", "project"}


def active_findings_source(connection: sqlite3.Connection) -> tuple[str, str]:
    """Return (FROM clause aliased f, extra WHERE) that drops findings of superseded reviews.

    Legacy-safe: without critic_reviews.superseded or critic_findings.review_id nothing is joined.
    """
    findings_cols = {row[1] for row in connection.execute("PRAGMA table_info(critic_findings)")}
    review_cols = {row[1] for row in connection.execute("PRAGMA table_info(critic_reviews)")}
    if "review_id" in findings_cols and {"review_id", "superseded"} <= review_cols:
        return (
            "critic_findings f LEFT JOIN critic_reviews r ON r.review_id = f.review_id",
            " AND COALESCE(r.superseded, 0) = 0",
        )
    return "critic_findings f", ""


def _finding_metrics(rows: Sequence[tuple[str, str, str]]) -> dict[str, Any]:
    """Finding-level counts from (severity, disposition) pairs that are already resolved."""
    blockers = [d for sev, d in ((r[0], r[1]) for r in rows) if sev == "blocker"]
    resolved = len(blockers)
    fixed = blockers.count("fixed_product_bug")
    false_blocks = sum(blockers.count(d) for d in _FALSE_BLOCK_DISPOSITIONS)
    return {
        "resolved_blockers": resolved,
        "fixed_product_bug": fixed,
        "resolution_rate": round(fixed / resolved, 4) if resolved else None,
        "false_block_count": false_blocks,
        "false_block_rate": round(false_blocks / resolved, 4) if resolved else None,
        "fold_induced_churn": blockers.count("fold_induced_churn"),
        "missed_real_defect": sum(1 for r in rows if r[1] == "missed_real_defect"),
    }


def _apply_finding_calibration(
    connection: sqlite3.Connection, report: dict[str, Any], project: str | None,
) -> None:
    """Overlay real resolution/false-block rates from critic_findings when resolved rows exist."""
    has_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='critic_findings'"
    ).fetchone()
    if has_table is None:
        return
    columns = {row[1] for row in connection.execute("PRAGMA table_info(critic_findings)")}
    if not _FINDING_COLUMNS <= columns:
        return
    source, active = active_findings_source(connection)
    query = (
        f"SELECT f.reviewer, f.model, f.severity, f.disposition FROM {source} "
        f"WHERE COALESCE(f.disposition, 'pending') != 'pending'{active}"
    )
    params: tuple[Any, ...] = ()
    if project is not None:
        query += " AND f.project = ?"
        params = (project,)
    rows = [(str(r or "unknown"), str(m or "unknown"), str(s or "").lower(), str(d))
            for r, m, s, d in connection.execute(query, params)]
    if not any(sev == "blocker" for _, _, sev, _ in rows):
        return

    def overlay(target: dict[str, Any], key: str, sel: Sequence[tuple[str, str, str]]) -> None:
        entry = target.get(key)
        if entry is None:
            entry = _confusion_metrics(0, 0, 0, 0)
            target[key] = entry
        metrics = _finding_metrics(sel)
        if "false_block_rate" in entry:
            entry["legacy_false_block_rate"] = entry["false_block_rate"]
        entry.update(metrics)

    all_rows = [(s, d, "") for _, _, s, d in rows]
    overlay(report, "overall", all_rows)
    for idx, bucket in ((0, "by_reviewer"), (1, "by_model")):
        groups: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for row in rows:
            groups[row[idx]].append((row[2], row[3], ""))
        for name, sel in groups.items():
            overlay(report[bucket], name, sel)
        report[bucket] = dict(sorted(report[bucket].items()))
    report["finding_level"] = True


def calibrate_critic(
    connection: sqlite3.Connection,
    *,
    project: str | None = None,
) -> dict[str, Any]:
    """Calibrate critics against terminal outcomes, plus finding-level rates when available.

    When `critic_findings` has resolved blocker rows, overall/by_reviewer/by_model also
    carry resolved_blockers, fixed_product_bug, resolution_rate, false_block_count,
    false_block_rate (finding-based; the legacy verdict-based value moves to
    `legacy_false_block_rate`), fold_induced_churn and missed_real_defect.
    `missed_real_defect` counts rows of any severity; the other counts use blockers only.
    """
    report = _calibrate_from_verdicts(connection, project=project)
    _apply_finding_calibration(connection, report, project)
    return report


def _calibrate_from_verdicts(
    connection: sqlite3.Connection,
    *,
    project: str | None = None,
) -> dict[str, Any]:
    """Compare Stage 2 critic verdicts against ground-truth terminal outcomes (archived vs failed) by head SHA."""
    has_reviews = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='critic_reviews'"
    ).fetchone()
    has_tasks = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'"
    ).fetchone()
    if has_reviews is None or has_tasks is None:
        return {"overall": _confusion_metrics(0, 0, 0, 0), "by_reviewer": {}, "by_model": {}}

    legacy_cutoffs = {
        key: cut[0] for key, cut in _load_task_cuts(connection).items()
        if cut[2] >= 2 and cut[0] != float("-inf")
    }
    latest_verified: dict[tuple[str, str], tuple[str, float]] = {}
    has_verif = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='verifications'"
    ).fetchone()
    if has_verif is not None:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(verifications)")}
        verif_has_superseded = "superseded" in columns
        active = " AND COALESCE(superseded, 0) = 0" if verif_has_superseded else ""
        verifications = connection.execute(
            "SELECT verification_id, project, task_id, head_sha, created_at "
            "FROM verifications WHERE passed = 1" + active
        ).fetchall()
        for _, v_proj, v_tid, v_head, v_ts in sorted(
            verifications, key=lambda row: (_parse_iso_ts(row[4]), int(row[0]))
        ):
            key = (str(v_proj), str(v_tid))
            if _parse_iso_ts(v_ts) < legacy_cutoffs.get(key, float("-inf")):
                continue
            if v_head:
                latest_verified[key] = (str(v_head), _parse_iso_ts(v_ts))

    archive_events = _load_archive_events(connection)

    columns = {row[1] for row in connection.execute("PRAGMA table_info(critic_reviews)")}
    reviews_have_superseded = "superseded" in columns
    query = (
        "SELECT r.review_id, r.project, r.task_id, r.round_num, r.reviewer, r.model, "
        "r.verdict, r.head_sha, t.state, r.created_at, t.repo_root, t.branch, t.base_ref, t.base_sha "
        "FROM critic_reviews r "
        "JOIN tasks t ON r.project = t.project AND r.task_id = t.task_id "
        "WHERE t.state IN ('archived', 'failed') "
        "AND r.verdict IN ('approve', 'changes_requested')"
    )
    if reviews_have_superseded:
        query += " AND COALESCE(r.superseded, 0) = 0"
    params: tuple[Any, ...] = ()
    if project is not None:
        query += " AND r.project = ?"
        params = (project,)

    rows = connection.execute(query, params).fetchall()
    by_task: dict[tuple[str, str], list[tuple[Any, ...]]] = defaultdict(list)
    for row in rows:
        key = (str(row[1]), str(row[2]))
        if _parse_iso_ts(row[9]) < legacy_cutoffs.get(key, float("-inf")):
            continue
        by_task[key].append(tuple(row))

    counts_all = [0, 0, 0, 0]  # tp, tn, fp, fn
    by_rev: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    by_mod: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])

    for task_key, task_reviews in by_task.items():
        task_reviews.sort(key=lambda rev: (_parse_iso_ts(rev[9]), int(rev[3] or 0), int(rev[0])))
        raw_state = str(task_reviews[-1][8])
        last_rev_sha = str(task_reviews[-1][7] or "")
        last_rev_ts_epoch = _parse_iso_ts(task_reviews[-1][9])
        repo_root_s = str(task_reviews[-1][10] or "")
        branch_s = str(task_reviews[-1][11] or "")
        base_ref_s = str(task_reviews[-1][12] or "main")
        base_sha_s = str(task_reviews[-1][13] or "")
        v_info = latest_verified.get(task_key)
        newer_verification = (
            v_info is not None and last_rev_ts_epoch != float("-inf")
            and v_info[1] > last_rev_ts_epoch
        )
        candidate_shas = [(_parse_iso_ts(r[9]), str(r[7] or "")) for r in task_reviews]
        if newer_verification:
            candidate_shas.append((v_info[1], v_info[0]))
        repo_p = Path(repo_root_s)
        merged_candidates = []
        if repo_root_s and (repo_p / ".git").exists():
            merged_candidates = [
                (ts, sha) for ts, sha in candidate_shas
                if sha and len(sha) >= 7 and (not base_sha_s or sha != base_sha_s)
                and _safe_git_merged(repo_p, sha, base_ref_s) is True
            ]

        # Determine true terminal outcome (merged vs failed vs abandoned-unmerged):
        outcome: str = raw_state  # "merged" or "failed" or "skip"
        if raw_state == "archived":
            arch_ev = archive_events.get(task_key)
            from_st = arch_ev[0] if arch_ev else None
            arch_src = arch_ev[1] if arch_ev else ""
            if repo_root_s and (repo_p / ".git").exists():
                chk_ref = _safe_git_merged(repo_p, branch_s, base_ref_s) if branch_s else None
                git_merged = (chk_ref is True) or bool(
                    merged_candidates and (chk_ref is None or bool(base_sha_s))
                )
            else:
                git_merged = False
            explicit_merge_src = arch_src in ("queue", "merge")
            if git_merged or explicit_merge_src:
                outcome = "merged"
            elif from_st == "failed":
                outcome = "failed"
            else:
                outcome = "skip"
        if outcome == "skip":
            continue

        # Prefer the merged Git tip; otherwise use only a strictly newer passed verification.
        final_accepted_sha = last_rev_sha
        if outcome == "merged" and repo_root_s and (repo_p / ".git").exists():
            other_task_bases = {
                str(row[0]) for row in connection.execute(
                    "SELECT base_sha FROM tasks WHERE base_sha IS NOT NULL "
                    "AND NOT (project = ? AND task_id = ?)", task_key,
                )
            }
            final_accepted_sha = _resolve_git_merged_tip(
                repo_p, branch_s, base_ref_s, base_sha_s, merged_candidates,
                other_task_bases=other_task_bases,
            )
        elif newer_verification:
            final_accepted_sha = v_info[0]

        for rev in task_reviews:
            reviewer = str(rev[4] or "unknown")
            model = str(rev[5] or "unknown")
            verdict = str(rev[6])
            rev_sha = str(rev[7] or "")

            candidate_was_clean = (outcome == "merged") and bool(rev_sha) and (rev_sha == final_accepted_sha)

            if verdict == "approve" and candidate_was_clean:
                bucket = 0  # tp
            elif verdict == "changes_requested" and not candidate_was_clean:
                bucket = 1  # tn
            elif verdict == "approve" and not candidate_was_clean:
                bucket = 2  # fp
            else:
                bucket = 3  # fn

            counts_all[bucket] += 1
            by_rev[reviewer][bucket] += 1
            by_mod[model][bucket] += 1

    return {
        "project": project,
        "overall": _confusion_metrics(*counts_all),
        "by_reviewer": {k: _confusion_metrics(*v) for k, v in sorted(by_rev.items())},
        "by_model": {k: _confusion_metrics(*v) for k, v in sorted(by_mod.items())},
    }


def validate_eval_suite(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(spec, Mapping):
        raise ValueError("Benchmark suite must be a JSON object")
    tasks = spec.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("Benchmark suite must define a non-empty 'tasks' list")
    normalized: list[dict[str, Any]] = []
    seen_keys: set[tuple[str | None, str]] = set()
    for item in tasks:
        if not isinstance(item, Mapping):
            raise ValueError("Each benchmark task must be an object")
        tid = str(item.get("id") or "").strip()
        goal = str(item.get("goal") or "").strip()
        if not tid or not goal:
            raise ValueError("Each benchmark task requires non-empty 'id' and 'goal'")
        proj_raw = item.get("project")
        proj = str(proj_raw).strip() if (isinstance(proj_raw, str) and proj_raw.strip()) else None
        key = (proj, tid)
        if key in seen_keys:
            raise ValueError(f"Duplicate benchmark task: {key!r}")
        seen_keys.add(key)
        has_tier = "tier" in item and item["tier"] is not None
        tier = int(item["tier"]) if has_tier else None
        if tier is not None and (type(item["tier"]) is bool or tier not in (1, 2, 3)):
            raise ValueError(f"Invalid tier {item['tier']!r} on benchmark task {tid!r}")
        normalized.append({
            "id": tid,
            "goal": goal,
            "tier": tier,
            "project": proj,
            "acceptance_cmd": item.get("acceptance_cmd"),
        })
    return normalized


def _matches_suite_tasks(
    r_proj: str,
    r_tid: str,
    r_tier: int,
    validated_tasks: list[dict[str, Any]],
) -> bool:
    for spec in validated_tasks:
        if spec["id"] != r_tid:
            continue
        if spec["project"] is not None and spec["project"] != r_proj:
            continue
        if spec["tier"] is not None and spec["tier"] != r_tier:
            continue
        return True
    return False


def evaluate_harness_suite(
    connection: sqlite3.Connection,
    suite_spec: Mapping[str, Any] | None = None,
    *,
    harnesses: Sequence[str] = ("claude", "codex", "agy"),
    project: str | None = None,
    tier: int | None = None,
    custom_harnesses: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Score candidate harnesses across pass rate, first-pass review rate, and token efficiency."""
    validated_tasks = validate_eval_suite(suite_spec) if suite_spec is not None else []
    normalized_harnesses: list[str] = []
    for h in harnesses:
        resolved = _lane(h, custom=custom_harnesses)
        if resolved is None:
            raise ValueError(f"Unknown eval harness: {h!r}")
        normalized_harnesses.append(resolved)
    normalized_harnesses = list(dict.fromkeys(normalized_harnesses))

    has_tasks = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'"
    ).fetchone()
    task_rows = (
        connection.execute(
            "SELECT project, task_id, tier, executor, model, state, review_rounds, "
            "repo_root, branch, base_ref, base_sha FROM tasks "
            "WHERE state IN ('ready_to_merge', 'archived', 'failed')"
        ).fetchall()
        if has_tasks is not None else []
    )
    archive_events = _load_archive_events(connection)

    has_tokens = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='token_turns'"
    ).fetchone()
    tok_by_task: dict[tuple[str, str, str], int] = defaultdict(int)
    if has_tokens is not None:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(token_turns)")}
        active = " AND COALESCE(superseded, 0) = 0" if "superseded" in columns else ""
        cutoffs = {key: cut[0] for key, cut in _load_task_cuts(connection).items() if cut[2] >= 2}
        for proj_val, tid_val, harness, model, ts, tot_val in connection.execute(
            "SELECT project, task_id, harness, model, ts, total_tokens "
            "FROM token_turns WHERE role = 'executor' AND project IS NOT NULL AND task_id IS NOT NULL" + active
        ):
            key = (str(proj_val), str(tid_val))
            tok_lane = _lane(harness, custom=custom_harnesses) or _lane(model, custom=custom_harnesses)
            if tok_lane is not None and _parse_iso_ts(ts) >= cutoffs.get(key, float("-inf")):
                tok_by_task[(*key, tok_lane)] += int(tot_val or 0)

    raw_stats: dict[str, dict[str, Any]] = {}
    for h in normalized_harnesses:
        matched = []
        for r in task_rows:
            (r_proj, r_tid, r_tier, r_exec, _r_mod, r_state, r_rounds,
             r_repo, r_branch, r_base_ref, r_base_sha) = r
            r_proj_s = str(r_proj)
            r_tid_s = str(r_tid)
            r_tier_i = int(r_tier or 2)
            lane = _lane(r_exec, custom=custom_harnesses) or str(r_exec)
            if lane != h:
                continue
            if project is not None and r_proj_s != project:
                continue
            if tier is not None and r_tier_i != tier:
                continue
            if validated_tasks and not _matches_suite_tasks(r_proj_s, r_tid_s, r_tier_i, validated_tasks):
                continue
            effective_state = str(r_state)
            if r_state == "archived":
                arch_ev = archive_events.get((r_proj_s, r_tid_s))
                arch_src = arch_ev[1] if arch_ev else ""
                if is_archived_task_merged(r_repo, r_branch, r_base_ref, r_base_sha, arch_src,
                                           connection=connection, project=r_proj_s, task_id=r_tid_s):
                    effective_state = "ready_to_merge"
                elif arch_ev is not None:
                    if arch_ev[0] == "failed":
                        effective_state = "failed"
                    elif arch_ev[0] not in ("ready_to_merge", None):
                        continue
            matched.append((r_proj_s, r_tid_s, effective_state, int(r_rounds or 0)))

        n = len(matched)
        passed = sum(1 for m in matched if m[2] != "failed")
        first_pass = sum(1 for m in matched if m[2] != "failed" and m[3] <= 1)
        toks = [tok_by_task[(m[0], m[1], h)] for m in matched if tok_by_task[(m[0], m[1], h)] > 0]
        raw_stats[h] = {
            "n_runs": n,
            "pass_rate": round(passed / n, 4) if n else None,
            "first_pass_rate": round(first_pass / n, 4) if n else None,
            "mean_tokens": round(sum(toks) / len(toks), 1) if toks else None,
        }

    known_means = [v["mean_tokens"] for v in raw_stats.values() if v["mean_tokens"]]
    best_tok = min(known_means) if known_means else None

    scorecard: list[dict[str, Any]] = []
    for h in normalized_harnesses:
        st = raw_stats[h]
        if st["n_runs"] == 0:
            composite = None
        else:
            tok_eff = (best_tok / st["mean_tokens"]) if (best_tok and st["mean_tokens"]) else 0.5
            composite = round(
                0.55 * float(st["pass_rate"] or 0.0)
                + 0.30 * float(st["first_pass_rate"] or 0.0)
                + 0.15 * tok_eff,
                4,
            )
        scorecard.append({
            "harness": h,
            **st,
            "composite_score": composite,
        })

    ranked = sorted(
        scorecard,
        key=lambda row: (-1.0 if row["composite_score"] is None else row["composite_score"], row["n_runs"]),
        reverse=True,
    )
    winner = ranked[0]["harness"] if ranked and ranked[0]["composite_score"] is not None else None
    return {
        "suite_task_count": len(validated_tasks),
        "project": project,
        "tier": tier,
        "winner": winner,
        "scorecard": ranked,
    }


from .routing_calibration import apply_routing_calibration, calibrate_routing  # noqa: E402,F401
