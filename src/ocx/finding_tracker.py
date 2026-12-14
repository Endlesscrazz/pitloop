"""Passive finding attribution from review records and local Git history."""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import hashlib
import json
import posixpath
from pathlib import Path
import re
import sqlite3
import subprocess

from .schema import CriticReport, ensure_telemetry_v2_schema

CANONICAL_CATEGORIES = (
    "runtime_defect", "broken_contract", "security", "missing_test", "data_integrity", "verification",
)


def canonicalize_category(category: str | None, title: str = "", detail: str = "") -> str:
    category = (category or "").lower().replace("-", "_").replace(" ", "_")
    if category in CANONICAL_CATEGORIES:
        return category
    patterns = (
        ("security", r"security|secret|injection|auth|vulnerab"),
        ("data_integrity", r"data|corrupt|migration|sqlite|transaction|persist"),
        ("missing_test", r"test|coverage"),
        ("broken_contract", r"contract|schema|compatib|interface|api"),
        ("verification", r"verif|evidence|process|validation|scope|documentation"),
    )
    for text in (category, f"{title} {detail}".lower()):
        for canonical, pattern in patterns:
            if re.search(pattern, text):
                return canonical
    return "runtime_defect"


def _path(path: str | None) -> str:
    return posixpath.normpath((path or "").replace("\\", "/"))


def finding_fingerprint(canonical_category: str, file_path: str | None, title: str) -> str:
    value = "|".join((canonical_category, _path(file_path), " ".join(re.findall(r"\w+", title.lower()))))
    return hashlib.sha256(value.encode()).hexdigest()[:20]


def is_non_product_path(file_path: str | None) -> bool:
    path = _path(file_path).lower()
    name = posixpath.basename(path)
    return (
        path.startswith(("evidence/", "docs/"))
        or path.endswith((".snap", ".junit.xml", ".md", ".rst", ".txt"))
        or name.startswith("changelog")
        or bool(re.search(r"(test[-_]selection|selected[-_]tests|tests[-_]selected)", name))
    )


def record_review_findings(connection: sqlite3.Connection, review_id: int, report: CriticReport, *, excluded_paths=()) -> list[int]:
    ensure_telemetry_v2_schema(connection)
    excluded = {_path(p) for p in excluded_paths}
    ids = []
    for severity, findings in (("blocker", report.blockers), ("note", report.notes)):
        for finding in findings:
            # Older callers can supply positional findings with untyped fields.
            title, detail = str(finding.title or ""), str(finding.detail or "")
            line_number = finding.line_number if isinstance(finding.line_number, int) else None
            canonical = canonicalize_category(finding.category, title, detail)
            fingerprint = finding_fingerprint(canonical, finding.file_path, title)
            existing = connection.execute(
                "SELECT finding_id FROM critic_findings WHERE review_id = ? AND fingerprint = ? AND line_number IS ?",
                (review_id, fingerprint, line_number),
            ).fetchone()
            if existing:
                ids.append(existing[0])
                continue
            disposition, source = "pending", None
            if detail.startswith("[auto-downgraded: excluded path]") or _path(finding.file_path) in excluded:
                disposition, source = "noise_excluded", "auto_downgrade"
            elif severity == "blocker" and is_non_product_path(finding.file_path):
                disposition, source = "process_churn", "path_classifier"
            cursor = connection.execute(
                """INSERT INTO critic_findings (
                    review_id, project, task_id, round_num, reviewer, model, severity,
                    category, canonical_category, file_path, line_number, title, fingerprint,
                    disposition, disposition_source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (review_id, report.project, report.task_id, report.round_num, report.reviewer,
                 report.model, severity, finding.category, canonical, finding.file_path,
                 line_number, title, fingerprint, disposition, source, report.created_at),
            )
            ids.append(cursor.lastrowid)
    return ids


def _git(worktree: Path, *args: str) -> str | None:
    try:
        return subprocess.run(["git", "-c", "core.quotepath=false", "-C", str(worktree), *args], check=True, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _diff(worktree: Path, base: str, head: str, *, added_only: bool = False):
    raw = _git(worktree, "diff", "--no-ext-diff", "--no-color", "--no-renames", "--unified=0", f"{base}..{head}", "--")
    if raw is None:
        return None
    names = _git(worktree, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", f"{base}..{head}", "--")
    if names is None:
        return None
    changes = {_path(name): [] for name in names.split("\0") if name}
    path = None
    for line in raw.splitlines():
        if line.startswith("diff --git "):
            path = None
        elif line.startswith(("+++ ", "--- ")):
            name = line[4:].split("\t", 1)[0]
            if name.startswith('"'):
                name = json.loads(name)
            if name.startswith(("a/", "b/")):
                path = _path(name[2:])
                changes.setdefault(path, [])
        elif line.startswith("@@") and path:
            match = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if match:
                start, count = (int(match[3]), int(match[4] or 1)) if added_only else (int(match[1]), int(match[2] or 1))
                if count or not added_only:
                    changes[path].append((start, start + max(count, 1) - 1))
    return changes


def _near(ranges, line: int | None, margin: int) -> bool:
    return line is None or any(start - margin <= line <= end + margin for start, end in ranges)


def _resolve(connection, finding_id, disposition, source, sha):
    connection.execute(
        "UPDATE critic_findings SET disposition = ?, disposition_source = ?, resolution_sha = ?, resolved_at = ? WHERE finding_id = ?",
        (disposition, source, sha, datetime.now(timezone.utc).isoformat(), finding_id),
    )


def attribute_fold_churn(
    connection, worktree: Path, project: str, task_id: str, *,
    prev_head_sha: str, curr_head_sha: str, round_num: int,
    behavioral_comparisons: Mapping[int, tuple[bool, bool]] | None = None,
) -> int:
    """Compare reports and optional identical probes keyed by finding ID.

    Each probe supplies (baseline_passed, candidate_passed) for this pair of commits.
    """
    ensure_telemetry_v2_schema(connection)
    changes = _diff(worktree, prev_head_sha, curr_head_sha, added_only=True)
    # An exact-head verification describes the candidate, never causation or defect resolution.
    verification = "unknown"
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verifications'").fetchone():
        checked = connection.execute(
            """SELECT passed FROM verifications WHERE project=? AND task_id=? AND head_sha=?
               AND superseded=0 AND pending=0 ORDER BY verification_id DESC LIMIT 1""",
            (project, task_id, curr_head_sha),
        ).fetchone()
        if checked:
            verification = "passed" if checked[0] else "failed"
    baseline = connection.execute(
        """SELECT review_id, blocker_count FROM critic_reviews WHERE project=? AND task_id=? AND head_sha=?
           AND round_num=? AND superseded=0 ORDER BY review_id DESC LIMIT 1""",
        (project, task_id, prev_head_sha, round_num - 1),
    ).fetchone()
    prior = []
    if baseline:
        prior = [row[0] for row in connection.execute(
            "SELECT fingerprint FROM critic_findings WHERE review_id=? AND severity='blocker'", (baseline[0],)
        )]
    count = 0
    for finding_id, path, line, fingerprint in connection.execute(
        """SELECT f.finding_id, f.file_path, f.line_number, f.fingerprint
        FROM critic_findings f LEFT JOIN critic_reviews r ON r.review_id = f.review_id
        WHERE f.project = ? AND f.task_id = ? AND f.round_num = ?
        AND f.severity = 'blocker' AND f.disposition IN ('pending', 'fold_induced_churn')
        AND COALESCE(r.superseded, 0) = 0""",
        (project, task_id, round_num),
    ).fetchall():
        near = None if changes is None or line is None else _near(changes.get(_path(path), []), line, 5)
        novelty = "unknown"
        if baseline and fingerprint:
            if fingerprint in prior:
                novelty = "repeat_fingerprint"
            elif len(prior) == baseline[1] and all(prior):
                novelty = "newly_reported"

        introduction = "unknown"
        before, after = (behavioral_comparisons or {}).get(finding_id, (None, None))
        # Fingerprints set report_novelty only; introduction needs comparable behavioral evidence.
        if before is False and after is False:
            introduction = "persistent"
        elif before is True and after is False:
            introduction = "introduced"
        inserted = connection.execute(
            """INSERT OR IGNORE INTO fold_evidence
               (finding_id, baseline_sha, head_sha, edit_proximity, report_novelty,
                observed_introduction, verification_outcome, learning_eligible)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (finding_id, prev_head_sha, curr_head_sha, near, novelty, introduction,
             verification, not is_non_product_path(path)),
        )
        if near:
            count += inserted.rowcount
    return count


def attribute_task_merge(connection, worktree: Path, project: str, task_id: str, *, merged_sha: str, accepted_on_named_checks: bool = False) -> dict[str, int]:
    ensure_telemetry_v2_schema(connection)
    rows = connection.execute(
        """SELECT f.finding_id, f.file_path, f.line_number, COALESCE(NULLIF(r.head_sha, ''), r.base_sha)
        FROM critic_findings f LEFT JOIN critic_reviews r ON r.review_id = f.review_id
        WHERE f.project = ? AND f.task_id = ? AND f.severity = 'blocker' AND f.disposition = 'pending'
        AND COALESCE(r.superseded, 0) = 0""",
        (project, task_id),
    ).fetchall()
    task_base = None
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'").fetchone():
        task = connection.execute("SELECT base_sha FROM tasks WHERE project = ? AND task_id = ?", (project, task_id)).fetchone()
        task_base = task[0] if task else None
    cache, counts = {}, Counter()
    for finding_id, path, line, base in rows:
        base = base or task_base
        if not base:
            continue
        if base not in cache:
            cache[base] = _diff(worktree, base, merged_sha)
        changes = cache[base]
        if changes is None:
            continue
        path = _path(path)
        if path not in changes:
            disposition = "trivial_accepted"
            source = "accept_bypass" if accepted_on_named_checks else "git_merge_diff_untouched"
        elif _near(changes[path], line, 15):
            disposition = "process_churn" if is_non_product_path(path) else "fixed_product_bug"
            source = "git_merge_diff"
        else:
            continue
        _resolve(connection, finding_id, disposition, source, merged_sha)
        counts[disposition] += 1
    return dict(counts)


def _parse_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError, AttributeError):
        return None


def _is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool | None:
    """Return None when Git cannot determine ancestry; leave findings unchanged."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", ancestor, descendant],
            capture_output=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return {0: True, 1: False}.get(result.returncode)


def scan_post_merge_regressions(connection, repo_root: Path, project: str, *, lookback_days: int = 7) -> int:
    ensure_telemetry_v2_schema(connection)
    raw = _git(repo_root, "log", f"--since={lookback_days}.days", "--name-only", "--pretty=format:COMMIT:%H:%cI:%s")
    if raw is None:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).isoformat()
    rows = connection.execute(
        """SELECT finding_id, file_path, resolved_at, resolution_sha FROM critic_findings WHERE project = ?
        AND disposition IN ('trivial_accepted', 'validator_dropped')
        AND julianday(resolved_at) >= julianday(?)""", (project, cutoff),
    ).fetchall()
    count, flagged = 0, set()
    sha, committed_at = None, None
    ancestry = {}
    for line in raw.splitlines():
        if line.startswith("COMMIT:"):
            header = re.fullmatch(
                r"COMMIT:([^:]+):(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})):(.*)", line,
            )
            sha, committed_at = None, None
            if header:
                candidate, timestamp, subject = header.groups()
                committed_at = _parse_timestamp(timestamp)
                if committed_at and re.search(r"\b(revert|fix|bugfix|hotfix)\b", subject, re.I):
                    sha = candidate
        elif sha and line.strip():
            if line.startswith('"'):
                line = json.loads(line)
            for finding_id, path, resolved_at, resolution_sha in rows:
                if finding_id in flagged or _path(path) != _path(line):
                    continue
                resolved = _parse_timestamp(resolved_at)
                if resolved is None or committed_at <= resolved:
                    continue
                if resolution_sha:
                    if sha == resolution_sha:
                        continue
                    key = (sha, resolution_sha)
                    if key not in ancestry:
                        ancestry[key] = _is_ancestor(repo_root, sha, resolution_sha)
                    if ancestry[key] is not False:
                        continue
                _resolve(connection, finding_id, "missed_real_defect", "git_regression_scan", sha)
                flagged.add(finding_id)
                count += 1
    return count
