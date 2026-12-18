"""Anti-bloat self-learning engine and deterministic JIT lesson retrieval."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
import contextlib
from datetime import datetime, timedelta, timezone
import fnmatch
import hashlib
import json
import posixpath
import re
import sqlite3
from typing import Any

from .schema import (
    LEDGER_TABLES_DDL, TASK_LESSONS_DDL, apply_ledger_pragmas, assert_database_not_retired,
    ddl_transaction, execute_ddl_script,
)

LESSON_KINDS = ("code_invariant", "check", "review", "repo_rule", "global_rule")
LESSON_TIERS = ("pinned", "aging", "perishable")
LESSON_STATUSES = ("proposed", "approved", "dismissed", "retired")
MAX_JIT_LESSONS = 3
MAX_ACTIVE_LESSONS_PER_REPO = 10
MAX_MANAGED_PROFILE_LINES = 15
LESSON_TTL_DAYS = 30
NET_NEGATIVE_MIN_INVOCATIONS = 5
_UNSET = object()

CANONICAL_BLOCKER_CATEGORIES = (
    "runtime_defect",
    "broken_contract",
    "security",
    "missing_test",
    "data_integrity",
    "verification",
)
_DETERMINISTIC_TARGET_BUCKETS = frozenset({"security", "data_integrity", "missing_test", "verification"})
_CANONICAL_BUCKET_BY_CATEGORY: dict[str, str] = {
    "security": "security", "auth": "security", "secret": "security", "secrets": "security",
    "input_validation": "security", "safety": "security",
    "missing_test": "missing_test", "test_integrity": "missing_test", "test_hygiene": "missing_test",
    "test_coverage": "missing_test", "testing": "missing_test", "tests": "missing_test",
    "data_integrity": "data_integrity", "data_loss": "data_integrity", "migration": "data_integrity",
    "corruption": "data_integrity", "schema": "data_integrity", "persistence": "data_integrity",
    "verification": "verification", "lint": "verification", "static_analysis": "verification",
    "typing": "verification", "formatting": "verification", "import": "verification",
    "imports": "verification", "scope": "verification",
    "broken_contract": "broken_contract", "contract": "broken_contract", "api_contract": "broken_contract",
    "verification_contract": "broken_contract", "type": "broken_contract", "interface": "broken_contract",
    "runtime_defect": "runtime_defect", "runtime": "runtime_defect", "boundary": "runtime_defect",
    "null_safety": "runtime_defect", "concurrency": "runtime_defect", "race_condition": "runtime_defect",
    "error_handling": "runtime_defect", "state": "runtime_defect", "correctness": "runtime_defect",
    "validation": "runtime_defect", "invariant": "runtime_defect",
}
# Paths whose findings are artefact noise (evidence dumps, snapshots, junit reports), never lesson material.
_EXCLUDED_PATH_GLOBS = ("evidence/**", "*/evidence/**", "*.snap", "*.junit.xml")
_NOISE_DISPOSITIONS = frozenset({
    "noise_excluded", "process_churn", "trivial_accepted", "validator_dropped",
})

_CODE_INVARIANT_CATEGORIES = frozenset({
    "validation",
    "null_safety",
    "boundary",
    "concurrency",
    "schema",
    "type",
    "invariant",
    "security",
    "auth",
    "input_validation",
    "race_condition",
    "error_handling",
    "state",
    "runtime_defect",
    "broken_contract",
    "correctness",
})
_CHECK_CATEGORIES = frozenset({
    "test_integrity",
    "missing_test",
    "lint",
    "scope",
    "secret",
    "secrets",
    "formatting",
    "import",
    "imports",
    "static_analysis",
    "typing",
})
_CATEGORY_SYNONYMS: dict[str, str] = {
    "runtime": "runtime_defect",
    "runtime_defect": "runtime_defect",
    "runtime_error": "runtime_defect",
    "broken_contract": "broken_contract",
    "contract": "broken_contract",
    "verification_contract": "broken_contract",
    "api_contract": "broken_contract",
    "missing_test": "missing_test",
    "test_coverage": "missing_test",
    "testing": "missing_test",
    "missing_test_coverage": "missing_test",
    "tests": "missing_test",
    "safety": "security",
    "security": "security",
}
_CLUSTER_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "not",
    "are", "was", "were", "has", "have", "can", "will", "does", "did", "but",
    "all", "any", "only", "use", "used", "using", "make", "makes", "should",
    "must", "may", "also", "still", "without", "instead", "before", "after",
    "while", "where", "which", "there", "their", "them", "they", "been",
    "being", "than", "then", "over", "under", "through", "between", "across",
    "file", "code", "line", "path", "function", "method", "class", "test",
    "tests", "check", "checks", "return", "returns", "value", "values", "data",
    "item", "items", "field", "fields", "call", "calls", "error", "errors",
    "missing", "broken", "invalid", "wrong", "fails", "fail", "failed",
    "failure", "issue", "bug", "fix", "add",
})
_TOKEN_RE = re.compile(r"[a-z][a-z0-9_]{2,}")
_REVIEW_CATEGORIES = frozenset({
    "review",
    "test_hygiene",
    "architecture",
    "edge_case",
    "maintainability",
    "design",
    "bloat",
    "spaghetti",
})
_PROSE_LESSON_KINDS = frozenset({"repo_rule", "global_rule", "review"})

_HEX_RE = re.compile(r"\b(?:0x)?[0-9a-f]{7,64}\b", re.IGNORECASE)
_NUM_RE = re.compile(r"\b\d+\b")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s_]+")
_WS_RE = re.compile(r"\s+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(ts: str) -> datetime:
    parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@contextlib.contextmanager
def _write_tx(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


def _ensure_tables(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        return
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master "
        "WHERE type = 'table' AND name IN ('lessons', 'critic_reviews')"
    ).fetchone()
    if row is None or int(row[0]) < 2:
        try:
            with ddl_transaction(conn):
                execute_ddl_script(conn, LEDGER_TABLES_DDL)
            apply_ledger_pragmas(conn)
        except sqlite3.OperationalError as exc:
            assert_database_not_retired(conn)
            # Read-only legacy DBs must stay usable for read paths.
            if "readonly" not in str(exc).lower().replace(" ", ""):
                raise


def ensure_lessons_decay_schema(conn: sqlite3.Connection) -> bool:
    """Idempotently add `lessons.last_triggered_at`.

    Returns True when the column exists or was added; False when the table is
    missing or the connection cannot write. Never commits a caller's open
    transaction (SQLite DDL is transactional and rolls back with the caller).
    A retired ledger always raises `sqlite3.OperationalError`.
    """
    def _has_column() -> bool | None:
        info = conn.execute("PRAGMA table_info(lessons)").fetchall()
        if not info:
            return None
        return any(str(row[1]) == "last_triggered_at" for row in info)

    assert_database_not_retired(conn)
    present = _has_column()
    if present is None:
        return False
    if present:
        return True
    try:
        with ddl_transaction(conn):
            if _has_column():
                return True
            conn.execute("ALTER TABLE lessons ADD COLUMN last_triggered_at TEXT")
    except sqlite3.OperationalError:
        assert_database_not_retired(conn)
        # Read-only database, or a concurrent writer already added the column.
        return bool(_has_column())
    return True


def ensure_task_lessons_schema(conn: sqlite3.Connection) -> bool:
    """Upgrade deliveries and split legacy non-recurrence from executable catches.

    Returns False when the connection cannot migrate; a retired ledger always raises
    `sqlite3.OperationalError`.
    """
    assert_database_not_retired(conn)
    if ({"attempt_id", "lesson_revision", "superseded"} <= _table_columns(conn, "task_lessons")
            and {"revision", "priority", "non_recurrence_count", "parent_lesson_id"} <= _table_columns(conn, "lessons")):
        return True

    try:
        with ddl_transaction(conn):
            columns = _table_columns(conn, "lessons")
            if columns:
                for name, definition in (
                    ("parent_lesson_id", "INTEGER"), ("revision", "INTEGER NOT NULL DEFAULT 1"),
                    ("priority", "INTEGER NOT NULL DEFAULT 0"),
                    ("non_recurrence_count", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if name not in columns:
                        conn.execute(f"ALTER TABLE lessons ADD COLUMN {name} {definition}")
                        if name == "non_recurrence_count" and "catch_count" in columns:
                            conn.execute("UPDATE lessons SET non_recurrence_count = catch_count, catch_count = 0")
            old = _table_columns(conn, "task_lessons")
            migrate = old and "attempt_id" not in old
            if migrate:
                conn.execute("ALTER TABLE task_lessons RENAME TO old_task_lessons")
            table, index, _ = TASK_LESSONS_DDL.split(";")
            conn.execute(table)
            if migrate:
                fields = "project, task_id, lesson_id, injected_at, attributed_at, outcome"
                conn.execute(f"INSERT INTO task_lessons ({fields}) SELECT {fields} FROM old_task_lessons")
                conn.execute("DROP TABLE old_task_lessons")
            conn.execute(index)
    except sqlite3.OperationalError:
        assert_database_not_retired(conn)
        return False
    return True


def reset_task_lessons(conn: sqlite3.Connection, *, project: str, task_id: str) -> None:
    if _table_columns(conn, "task_lessons") and ensure_task_lessons_schema(conn):
        with _write_tx(conn):
            conn.execute("UPDATE task_lessons SET superseded = 1 WHERE project = ? AND task_id = ?",
                         (project, task_id))


def _active_attempt(conn: sqlite3.Connection, project: str, task_id: str) -> int:
    if "attempt_id" in _table_columns(conn, "tasks"):
        row = conn.execute("SELECT attempt_id FROM tasks WHERE project=? AND task_id=?",
                           (project, task_id)).fetchone()
        if row:
            return int(row[0])
    return conn.execute(
        "SELECT COALESCE(MAX(attempt_id + superseded), 1) FROM task_lessons WHERE project=? AND task_id=?",
        (project, task_id),
    ).fetchone()[0]


def record_task_lessons(
    conn: sqlite3.Connection, *, project: str, task_id: str,
    lesson_ids: Sequence[int], attempt_id: int | None = None, now_iso: str | None = None,
) -> int:
    """Record each delivered revision once per attempt and refresh its trigger."""
    ids = sorted({lid for lid in lesson_ids if isinstance(lid, int) and not isinstance(lid, bool)})
    if not ids or not ensure_lessons_decay_schema(conn) or not ensure_task_lessons_schema(conn):
        return 0
    ts = now_iso or _utc_now_iso()
    inserted = 0
    with _write_tx(conn):
        attempt = attempt_id or _active_attempt(conn, project, task_id)
        for lid in ids:
            cur = conn.execute(
                "INSERT OR IGNORE INTO task_lessons "
                "(project, task_id, attempt_id, lesson_id, lesson_revision, injected_at) "
                "SELECT ?, ?, ?, lesson_id, revision, ? FROM lessons WHERE lesson_id = ?",
                (project, task_id, attempt, ts, lid),
            )
            inserted += cur.rowcount
            conn.execute(
                "UPDATE lessons SET last_triggered_at = ?, updated_at = ? "
                "WHERE lesson_id = ? AND status = 'approved'", (ts, ts, lid),
            )
    return inserted


def attribute_task_lesson_catches(
    conn: sqlite3.Connection, *, project: str, task_id: str,
    attempt_id: int | None = None, blocker_categories: Sequence[str] | None = None, now_iso: str | None = None,
) -> dict[str, Any]:
    """Observe recurrence once per delivery across the active attempt’s review rounds.

    Only IDs in the task_lessons delivery ledger qualify. Matching results
    are not queried for attribution.
    """
    result: dict[str, Any] = {"non_recurrence": [], "recurred": []}
    if not ensure_lessons_decay_schema(conn) or not ensure_task_lessons_schema(conn):
        return result
    ts = now_iso or _utc_now_iso()
    with _write_tx(conn):
        attempt = attempt_id or _active_attempt(conn, project, task_id)
        rows = _fetch_dicts(conn.execute(
            "SELECT tl.lesson_id, tl.lesson_revision, l.category FROM task_lessons tl "
            "JOIN lessons l ON l.lesson_id = tl.lesson_id "
            "WHERE tl.project = ? AND tl.task_id = ? AND tl.attributed_at IS NULL "
            "AND tl.superseded = 0 AND tl.attempt_id = ? ORDER BY tl.lesson_id", (project, task_id, attempt),
        ))
        if not rows:
            return result
        categories = list(blocker_categories or ())
        if blocker_categories is None:
            # Current reviews store all severities in findings_json. Other producers
            # can supply a separate blockers_json column; both contribute to history.
            columns = _table_columns(conn, "critic_reviews")
            active_filter = " AND COALESCE(superseded, 0) = 0" if "superseded" in columns else ""
            params = (project, task_id)
            if "attempt_id" in columns:
                active_filter += " AND COALESCE(attempt_id, 1) = ?"
                params += (attempt,)
            for column in ("blockers_json", "findings_json"):
                if column not in columns:
                    continue
                for (raw,) in conn.execute(
                    f"SELECT {column} FROM critic_reviews WHERE project = ? AND task_id = ?{active_filter}",
                    params,
                ):
                    try:
                        findings = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(findings, list):
                        continue
                    for finding in findings:
                        if not isinstance(finding, dict):
                            continue
                        if column == "findings_json" and finding.get("severity") != "blocker":
                            continue
                        category = finding.get("category")
                        if isinstance(category, str):
                            categories.append(category)
        recurred_buckets = {canonical_blocker_category(c) for c in categories}
        for row in rows:
            lid = row["lesson_id"]
            outcome = "recurred" if canonical_blocker_category(row["category"]) in recurred_buckets else "non_recurrence"
            conn.execute(
                "UPDATE task_lessons SET attributed_at = ?, outcome = ? "
                "WHERE project = ? AND task_id = ? AND lesson_id = ? AND attributed_at IS NULL "
                "AND superseded = 0 AND attempt_id = ? AND lesson_revision = ?",
                (ts, outcome, project, task_id, lid, attempt, row["lesson_revision"]),
            )
            if outcome == "non_recurrence":
                conn.execute(
                    "UPDATE lessons SET non_recurrence_count = non_recurrence_count + 1, updated_at = ? "
                    "WHERE lesson_id = ? AND status = 'approved'", (ts, lid),
                )
            result[outcome].append(lid)
    return result


def list_lessons(
    conn: sqlite3.Connection, *, status: str | None = None, repo: str | None = None,
) -> list[dict[str, Any]]:
    """List lessons without creating tables, migrating schemas, or recording triggers."""
    if status not in (None, "all", *LESSON_STATUSES):
        raise ValueError(f"Invalid lesson status {status!r}; expected one of {LESSON_STATUSES}")
    if not _lessons_table_exists(conn):
        return []
    clauses: list[str] = []
    params: list[Any] = []
    if status not in (None, "all"):
        clauses.append("status = ?")
        params.append(status)
    if repo is not None:
        clauses.append("repo = ? COLLATE NOCASE")
        params.append(repo.strip())
    query = "SELECT * FROM lessons"
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY CASE status WHEN 'approved' THEN 0 WHEN 'proposed' THEN 1 WHEN 'retired' THEN 2 ELSE 3 END, lesson_id"
    return _fetch_dicts(conn.execute(query, params))


def _fetch_dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    columns = [col[0] for col in (cursor.description or ())]
    rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    # Read-only callers may see a ledger from before counters were split.
    if "catch_count" in columns and "non_recurrence_count" not in columns:
        for row in rows:
            row["non_recurrence_count"], row["catch_count"] = row["catch_count"], 0
    return rows


def _normalize_category(category: str) -> str:
    norm = re.sub(r"[\s-]+", "_", (category or "general").strip().lower()) or "general"
    return _CATEGORY_SYNONYMS.get(norm, norm)


def canonical_blocker_category(category: str) -> str:
    """Map any raw critic category onto one of the six fixed blocker buckets."""
    norm = _normalize_category(category)
    if norm in CANONICAL_BLOCKER_CATEGORIES:
        return norm
    return _CANONICAL_BUCKET_BY_CATEGORY.get(norm, "runtime_defect")


def recommended_target_for(category: str) -> str:
    """Return the strongest durable home for a lesson of this category."""
    bucket = canonical_blocker_category(category)
    return "deterministic_check" if bucket in _DETERMINISTIC_TARGET_BUCKETS else "review_md_hard_line"


def is_excluded_lesson_path(path: str) -> bool:
    """True for evidence, snapshot and junit paths that must never feed lesson mining."""
    norm = _normalize_rel_path(path)
    if not norm:
        return False
    return any(fnmatch.fnmatchcase(norm, glob) for glob in _EXCLUDED_PATH_GLOBS) or "/evidence/" in f"/{norm}"


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _load_finding_dispositions(conn: sqlite3.Connection) -> tuple[set[tuple[str, str, str]], set[tuple[str, str, str]]]:
    """Return (noise keys, fixed-product-bug keys) as (project, task_id, normalized title) from critic_findings."""
    columns = _table_columns(conn, "critic_findings")
    needed = {"project", "task_id", "title", "disposition"}
    if not needed <= columns:
        return set(), set()
    noise: set[tuple[str, str, str]] = set()
    fixed: set[tuple[str, str, str]] = set()
    eligible = set()
    has_evidence = "finding_id" in columns and _table_columns(conn, "fold_evidence")
    evidence = ("(SELECT learning_eligible FROM fold_evidence e WHERE e.finding_id=f.finding_id LIMIT 1)"
                if has_evidence else "NULL")
    for project, task_id, title, disposition, learn in conn.execute(
        f"SELECT project, task_id, title, disposition, {evidence} FROM critic_findings f"
    ):
        key = (str(project or ""), str(task_id or ""), _normalize_title(str(title or "")))
        if disposition == "fixed_product_bug":
            fixed.add(key)
        elif disposition in _NOISE_DISPOSITIONS or learn == 0:
            noise.add(key)
        else:
            eligible.add(key)
    return noise - eligible - fixed, fixed


def _group_category(norm_category: str) -> str:
    """Recurrence key: the canonical bucket for known aliases, else the raw category itself."""
    if norm_category in CANONICAL_BLOCKER_CATEGORIES or norm_category in _CANONICAL_BUCKET_BY_CATEGORY:
        return canonical_blocker_category(norm_category)
    return norm_category


def _extract_cluster_tokens(title: str) -> set[str]:
    norm = _normalize_title(title)
    return {
        tok
        for tok in _TOKEN_RE.findall(norm)
        if tok not in _CLUSTER_STOPWORDS and not tok.isdigit()
    }


def _cluster_fingerprint(category: str, tokens: Sequence[str]) -> str:
    norm_cat = _normalize_category(category)
    key = " ".join(sorted(set(tokens))[:8])
    payload = f"{norm_cat}\0cluster:{key}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:24]


def _normalize_title(title: str) -> str:
    text = (title or "").strip().lower()
    text = _HEX_RE.sub("<hex>", text)
    text = _NUM_RE.sub("<n>", text)
    text = _NON_ALNUM_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


def _blocker_fingerprint(category: str, title: str) -> str:
    norm_cat = _normalize_category(category)
    norm_title = _normalize_title(title)
    payload = f"{norm_cat}\0{norm_title}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:24]


def _normalize_rel_path(path: str) -> str:
    cleaned = (path or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _infer_path_glob(file_paths: Sequence[str]) -> str | None:
    cleaned = sorted({_normalize_rel_path(p) for p in file_paths if p and p.strip()})
    if not cleaned:
        return None
    if len(cleaned) == 1:
        return cleaned[0]
    split_parts = [p.split("/") for p in cleaned]
    prefix: list[str] = []
    for segments in zip(*split_parts):
        if len(set(segments)) == 1:
            prefix.append(segments[0])
        else:
            break
    if not prefix:
        return None
    return "/".join(prefix) + "/*"


def _path_matches_glob(path: str, glob: str) -> bool:
    norm_path = _normalize_rel_path(path)
    norm_glob = _normalize_rel_path(glob)
    if not norm_path or not norm_glob:
        return False
    if norm_glob.endswith("/"):
        norm_glob = norm_glob + "*"
    if fnmatch.fnmatchcase(norm_path, norm_glob):
        return True
    # Also support directory-prefix glob without trailing wildcard (e.g. "src/auth")
    if "*" not in norm_glob and "?" not in norm_glob and "[" not in norm_glob:
        prefix = posixpath.normpath(norm_glob).rstrip("/")
        if norm_path == prefix or norm_path.startswith(prefix + "/"):
            return True
    return False


def suggest_lesson_kind(category: str, repo_count: int) -> str:
    """Enforce strongest-fix-first escalation ladder (never jump straight to global prose)."""
    norm_cat = _normalize_category(category)
    if norm_cat in _CODE_INVARIANT_CATEGORIES:
        return "code_invariant"
    if norm_cat in _CHECK_CATEGORIES:
        return "check"
    if norm_cat in _REVIEW_CATEGORIES:
        return "review"
    return "global_rule" if int(repo_count) >= 2 else "repo_rule"


def _load_task_domains(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'task_routing'"
    ).fetchone()
    if row is None:
        return {}
    cur = conn.execute(
        "SELECT project, task_id, domain FROM task_routing WHERE domain IS NOT NULL AND domain != ''"
    )
    return {(str(p), str(t)): str(d) for p, t, d in cur.fetchall()}


def mine_repeated_blockers(
    conn: sqlite3.Connection,
    *,
    min_occurrences: int = 2,
    min_distinct_tasks: int | None = None,
    now_iso: str | None = None,
) -> list[dict[str, Any]]:
    """Mine repeated critic blockers across distinct tasks and upsert ladder proposals.

    Recurrence always counts distinct (project, task_id) pairs. `min_distinct_tasks`
    raises the bar above `min_occurrences` (v2 callers pass 3). When `critic_findings`
    exists, findings dispositioned as noise/churn are skipped and proposals backed by
    `fixed_product_bug` findings are returned first. Each proposal carries a
    `recommended_target` and `canonical_category`.
    """
    _ensure_tables(conn)
    if min_occurrences < 1:
        raise ValueError("min_occurrences must be >= 1")
    if min_distinct_tasks is not None:
        if min_distinct_tasks < 1:
            raise ValueError("min_distinct_tasks must be >= 1")
        min_occurrences = max(min_occurrences, min_distinct_tasks)
    has_findings = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'critic_findings'"
    ).fetchone() is not None
    noise_keys, fixed_keys = _load_finding_dispositions(conn) if has_findings else (set(), set())
    ts = now_iso or _utc_now_iso()

    columns = {row[1] for row in conn.execute("PRAGMA table_info(critic_reviews)")}
    active_filter = "WHERE COALESCE(superseded, 0) = 0" if "superseded" in columns else ""
    cur = conn.execute(
        f"SELECT review_id, project, task_id, findings_json, created_at "
        f"FROM critic_reviews {active_filter} ORDER BY review_id"
    )
    review_rows = _fetch_dicts(cur)
    task_domains = _load_task_domains(conn)

    groups: dict[str, dict[str, Any]] = {}
    for row in review_rows:
        project = str(row.get("project") or "").strip()
        task_id = str(row.get("task_id") or "").strip()
        raw_findings = row.get("findings_json") or "[]"
        try:
            findings = json.loads(raw_findings)
        except (ValueError, TypeError):
            continue
        if not isinstance(findings, list):
            continue
        for item in findings:
            if not isinstance(item, dict):
                continue
            severity = str(item.get("severity") or "blocker").strip().lower()
            if severity != "blocker":
                continue
            raw_cat = str(item.get("category") or "general").strip()
            title = str(item.get("title") or item.get("detail") or "").strip()
            if not title:
                continue
            raw_path = item.get("file_path")
            if isinstance(raw_path, str) and is_excluded_lesson_path(raw_path):
                continue
            finding_key = (project, task_id, _normalize_title(title))
            if finding_key in noise_keys:
                continue
            norm_cat = _normalize_category(raw_cat)
            group_cat = _group_category(norm_cat)
            alias_fp = _blocker_fingerprint(norm_cat, title)
            group_key = f"{group_cat}\0{_normalize_title(title)}"
            entry = groups.get(group_key)
            if entry is None:
                toks = _extract_cluster_tokens(title)
                entry = {
                    "category": norm_cat,
                    "group_cat": group_cat,
                    "fingerprint": alias_fp,
                    "alias_fps": set(),
                    "title": title,
                    "titles": [title],
                    "detail": str(item.get("detail") or "").strip(),
                    "tokens": set(toks),
                    "token_counts": {t: 1 for t in toks},
                    "tasks": set(),
                    "fixed_tasks": set(),
                    "repos": set(),
                    "paths": [],
                    "domains": set(),
                }
                groups[group_key] = entry
            else:
                for t in _extract_cluster_tokens(title):
                    entry["tokens"].add(t)
                    entry["token_counts"][t] = entry["token_counts"].get(t, 0) + 1
            entry["alias_fps"].add(alias_fp)
            entry["tasks"].add((project, task_id))
            if finding_key in fixed_keys:
                entry["fixed_tasks"].add((project, task_id))
            if project:
                entry["repos"].add(project)
            file_path = item.get("file_path")
            if isinstance(file_path, str) and file_path.strip():
                entry["paths"].append(file_path.strip())
            domain = task_domains.get((project, task_id))
            if domain:
                entry["domains"].add(domain)

    # Second-pass deterministic Jaccard clustering for natural-language LLM findings
    # within the same canonical category that share >= 2 technical tokens and >= 0.20 Jaccard.
    exact_entries = list(groups.values())
    merged_clusters: list[dict[str, Any]] = []
    for entry in exact_entries:
        if len(entry["tasks"]) >= min_occurrences:
            merged_clusters.append(entry)
            continue
        best_idx = -1
        best_sim = 0.0
        e_toks = entry["tokens"]
        if len(e_toks) >= 2:
            for idx, cl in enumerate(merged_clusters):
                if cl["group_cat"] != entry["group_cat"]:
                    continue
                c_toks = cl["tokens"]
                inter = len(c_toks & e_toks)
                if inter < 2:
                    continue
                union = len(c_toks | e_toks)
                sim = (inter / union) if union else 0.0
                if sim >= 0.20 and sim > best_sim:
                    best_sim = sim
                    best_idx = idx
        if best_idx >= 0:
            cl = merged_clusters[best_idx]
            cl["tasks"].update(entry["tasks"])
            cl["alias_fps"].update(entry["alias_fps"])
            cl["fixed_tasks"].update(entry["fixed_tasks"])
            cl["repos"].update(entry["repos"])
            cl["paths"].extend(entry["paths"])
            cl["domains"].update(entry["domains"])
            cl["titles"].extend(entry["titles"])
            for t, cnt in entry["token_counts"].items():
                cl["tokens"].add(t)
                cl["token_counts"][t] = cl["token_counts"].get(t, 0) + cnt
            cl["_jaccard_merged"] = True
        else:
            merged_clusters.append(entry)

    final_groups: dict[str, dict[str, Any]] = {}
    for cl in merged_clusters:
        if cl.get("_jaccard_merged"):
            shared = sorted(
                (t for t, c in cl["token_counts"].items() if c >= 2),
                key=lambda t: (-cl["token_counts"][t], t),
            )
            if not shared:
                shared = sorted(cl["token_counts"].keys())[:6]
            fp = _cluster_fingerprint(cl["category"], shared)
            cl["fingerprint"] = fp
            top_label = ", ".join(shared[:4])
            cl["title"] = f"{cl['title']} (cluster: {top_label})"
        else:
            fp = cl["fingerprint"]
        final_groups[fp] = cl

    open_proposals: list[dict[str, Any]] = []
    fixed_counts: dict[str, int] = {}
    with _write_tx(conn):
        # Product-bug-backed clusters first (stable by fingerprint otherwise).
        for fp, entry in sorted(
            final_groups.items(), key=lambda kv: (-len(kv[1]["fixed_tasks"]), kv[0])
        ):
            fixed_counts[fp] = len(entry["fixed_tasks"])
            distinct_task_count = len(entry["tasks"])
            if distinct_task_count < min_occurrences:
                continue
            repos = sorted(entry["repos"])
            repo_count = len(repos)
            repo_scope = repos[0] if repo_count == 1 else None
            domains = sorted(entry["domains"])
            domain_scope = domains[0] if len(domains) == 1 else None
            path_glob = _infer_path_glob(entry["paths"])
            kind = suggest_lesson_kind(entry["category"], repo_count)
            summary = f"[{entry['category']}] {entry['title']}"

            lookup = sorted({fp, *entry.get("alias_fps", ())}, key=lambda v: (v != fp, v))
            marks = ",".join("?" for _ in lookup)
            existing_rows = _fetch_dicts(conn.execute(
                f"SELECT * FROM lessons WHERE fingerprint IN ({marks}) "
                "ORDER BY CASE WHEN fingerprint = ? THEN 0 ELSE 1 END, lesson_id",
                (*lookup, fp),
            ))
            if existing_rows:
                existing = existing_rows[0]
                new_evidence = max(int(existing["evidence_count"]), distinct_task_count)
                if existing["status"] == "proposed":
                    conn.execute(
                        """UPDATE lessons
                           SET repo = ?,
                               domain = ?,
                               path_glob = ?,
                               category = ?,
                               kind = ?,
                               summary = ?,
                               evidence_count = ?,
                               updated_at = ?
                         WHERE lesson_id = ?""",
                        (
                            repo_scope,
                            domain_scope,
                            path_glob,
                            entry["category"],
                            kind,
                            summary,
                            new_evidence,
                            ts,
                            existing["lesson_id"],
                        ),
                    )
                    refreshed = _fetch_dicts(
                        conn.execute(
                            "SELECT * FROM lessons WHERE lesson_id = ?",
                            (existing["lesson_id"],),
                        )
                    )[0]
                    refreshed["_fp"] = fp
                    open_proposals.append(refreshed)
                else:
                    # Preserve approved/dismissed/retired status; never resurface dismissed lessons.
                    if new_evidence != int(existing["evidence_count"]):
                        conn.execute(
                            "UPDATE lessons SET evidence_count = ?, updated_at = ? "
                            "WHERE lesson_id = ?",
                            (new_evidence, ts, existing["lesson_id"]),
                        )
            else:
                cur_ins = conn.execute(
                    """INSERT INTO lessons (
                        repo, domain, path_glob, category, fingerprint, kind,
                        summary, evidence_count, status, tier, catch_count,
                        review_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'proposed', 'aging', 0, NULL, ?, ?)""",
                    (
                        repo_scope,
                        domain_scope,
                        path_glob,
                        entry["category"],
                        fp,
                        kind,
                        summary,
                        distinct_task_count,
                        ts,
                        ts,
                    ),
                )
                assert cur_ins.lastrowid is not None
                created = _fetch_dicts(
                    conn.execute(
                        "SELECT * FROM lessons WHERE lesson_id = ?",
                        (cur_ins.lastrowid,),
                    )
                )[0]
                created["_fp"] = fp
                open_proposals.append(created)

    for proposal in open_proposals:
        proposal["canonical_category"] = canonical_blocker_category(str(proposal.get("category") or ""))
        proposal["recommended_target"] = recommended_target_for(str(proposal.get("category") or ""))
        proposal["fixed_product_bug_tasks"] = fixed_counts.pop(proposal.pop("_fp", ""), 0)
    return open_proposals


def approve_lesson(
    conn: sqlite3.Connection,
    lesson_id: int,
    *,
    tier: str = "aging",
    kind: str | None = None,
    summary: str | None = None,
    review_days: int = 90,
    priority: int | None = None,
    repo: Any = _UNSET,
    domain: Any = _UNSET,
    path_glob: Any = _UNSET,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Approve a lesson with an explicit tier and optional review date."""
    _ensure_tables(conn)
    if not ensure_task_lessons_schema(conn):
        raise sqlite3.OperationalError("Cannot version lessons")
    if tier not in LESSON_TIERS:
        raise ValueError(f"Invalid lesson tier {tier!r}; expected one of {LESSON_TIERS}")
    if kind is not None and kind not in LESSON_KINDS:
        raise ValueError(f"Invalid lesson kind {kind!r}; expected one of {LESSON_KINDS}")
    if review_days < 0:
        raise ValueError("review_days must be >= 0")

    ts = now_iso or _utc_now_iso()
    review_by: str | None
    if tier == "pinned":
        review_by = None
    else:
        review_by = (
            (_parse_iso(ts) + timedelta(days=int(review_days)))
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )

    with _write_tx(conn):
        rows = _fetch_dicts(
            conn.execute("SELECT * FROM lessons WHERE lesson_id = ?", (lesson_id,))
        )
        if not rows:
            raise ValueError(f"Lesson {lesson_id} not found")
        current = rows[0]
        if conn.execute("SELECT 1 FROM lessons WHERE parent_lesson_id=?", (lesson_id,)).fetchone():
            raise ValueError("Edit the latest revision of this lesson")
        scope_values = {}
        for column, value in (("repo", repo), ("domain", domain), ("path_glob", path_glob)):
            if value is _UNSET:
                scope_values[column] = current[column]
            elif value is None or isinstance(value, str):
                normalized = (value or "").strip()
                if column == "path_glob":
                    normalized = _normalize_rel_path(normalized)
                scope_values[column] = normalized or None
            else:
                raise ValueError(f"{column} must be a string or None")
        if current["status"] != "approved" or scope_values["repo"] != current["repo"]:
            peers = _fetch_dicts(conn.execute(
                "SELECT lesson_id FROM lessons WHERE status = 'approved' AND lesson_id != ? "
                "AND COALESCE(repo, '') = COALESCE(?, '')",
                (lesson_id, scope_values["repo"]),
            ))
            if len(peers) >= MAX_ACTIVE_LESSONS_PER_REPO:
                scope = scope_values["repo"] or "global scope"
                raise ValueError(
                    f"Cannot approve lesson {lesson_id}: {scope} already has "
                    f"{len(peers)} active lessons (cap {MAX_ACTIVE_LESSONS_PER_REPO}). "
                    "The cap is 1-in-1-out: retire or graduate an existing lesson first."
                )
        next_kind = kind if kind is not None else current["kind"]
        next_summary = summary.strip() if summary is not None and summary.strip() else current["summary"]
        changed = (next_summary != current["summary"] or next_kind != current["kind"]
                   or any(current[k] != v for k, v in scope_values.items()))
        if current["status"] != "proposed" and changed:
            conn.execute("UPDATE lessons SET status='retired', updated_at=? WHERE lesson_id=?", (ts, lesson_id))
            child = conn.execute(
                """INSERT INTO lessons (parent_lesson_id, revision, fingerprint, category, priority,
                       summary, evidence_count, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                (lesson_id, current["revision"] + 1, f"revision:{lesson_id}:{ts}",
                 current["category"], current["priority"], next_summary, ts, ts),
            )
            lesson_id = child.lastrowid
        conn.execute(
            """UPDATE lessons
               SET status = 'approved',
                   tier = ?,
                   kind = ?,
                   summary = ?,
                   repo = ?,
                   domain = ?,
                   path_glob = ?,
                   priority = COALESCE(?, priority),
                   review_by = ?,
                   updated_at = ?
             WHERE lesson_id = ?""",
            (tier, next_kind, next_summary, scope_values["repo"], scope_values["domain"],
             scope_values["path_glob"], priority, review_by, ts, lesson_id),
        )
        updated = _fetch_dicts(
            conn.execute("SELECT * FROM lessons WHERE lesson_id = ?", (lesson_id,))
        )[0]
    return updated


def dismiss_lesson(
    conn: sqlite3.Connection,
    lesson_id: int,
    *,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Dismiss a proposed lesson so re-mining never resurfaces its fingerprint."""
    _ensure_tables(conn)
    ts = now_iso or _utc_now_iso()
    with _write_tx(conn):
        cur = conn.execute(
            "UPDATE lessons SET status = 'dismissed', updated_at = ? WHERE lesson_id = ?",
            (ts, lesson_id),
        )
        if cur.rowcount == 0:
            raise ValueError(f"Lesson {lesson_id} not found")
        updated = _fetch_dicts(
            conn.execute("SELECT * FROM lessons WHERE lesson_id = ?", (lesson_id,))
        )[0]
    return updated


def record_lesson_catch(
    conn: sqlite3.Connection,
    lesson_id: int,
    *,
    now_iso: str | None = None,
) -> None:
    """Record an executed check that reported a violation."""
    _ensure_tables(conn)
    if not ensure_task_lessons_schema(conn):
        raise sqlite3.OperationalError("Cannot split legacy lesson observations")
    ts = now_iso or _utc_now_iso()
    # A real catch is a trigger: stamp it so decay sees the lesson as recently used.
    stamp = ", last_triggered_at = ?" if ensure_lessons_decay_schema(conn) else ""
    params: tuple[Any, ...] = (ts, ts, lesson_id) if stamp else (ts, lesson_id)
    with _write_tx(conn):
        cur = conn.execute(
            f"UPDATE lessons SET catch_count = catch_count + 1, updated_at = ?{stamp} "
            "WHERE lesson_id = ? AND kind = 'check'",
            params,
        )
        if cur.rowcount == 0:
            raise ValueError(f"Executable check lesson {lesson_id} not found")


def record_lesson_trigger(
    conn: sqlite3.Connection,
    lesson_ids: Sequence[int],
    *,
    triggered_at: str | None = None,
    increment_catch: bool = False,
) -> int:
    """Stamp triggers. Set increment_catch only for an executed check reporting a violation."""
    ids = sorted({
        int(i) for i in lesson_ids
        if isinstance(i, int) and not isinstance(i, bool)
    })
    if not ids:
        return 0
    _ensure_tables(conn)
    if not ensure_lessons_decay_schema(conn):
        return 0
    ts = triggered_at or _utc_now_iso()
    sets = "last_triggered_at = ?, updated_at = ?"
    if increment_catch:
        if not ensure_task_lessons_schema(conn):
            return 0
        sets += ", catch_count = catch_count + (kind = 'check')"
    placeholders = ",".join("?" for _ in ids)
    with _write_tx(conn):
        cur = conn.execute(
            f"UPDATE lessons SET {sets} "
            f"WHERE status = 'approved' AND lesson_id IN ({placeholders})",
            (ts, ts, *ids),
        )
        return max(int(cur.rowcount), 0)


def match_lessons(
    conn: sqlite3.Connection,
    *,
    repo: str | None = None,
    changed_paths: Sequence[str] = (),
    domain: str | None = None,
    top_k: int = 3,
    now_iso: str | None = None,
    record_trigger: bool = False,
) -> list[dict[str, Any]]:
    """Deterministic zero-LLM JIT retrieval capped at <= 3 relevant approved lessons.

    With `record_trigger=True`, matched lessons get `last_triggered_at` stamped.
    """
    if record_trigger:
        _ensure_tables(conn)
    elif not _lessons_table_exists(conn):
        return []
    top_k = min(int(top_k), MAX_JIT_LESSONS)
    limit = max(0, top_k)
    if limit == 0:
        return []

    now_dt = _parse_iso(now_iso or _utc_now_iso())
    norm_repo = repo.strip().lower() if isinstance(repo, str) and repo.strip() else None
    norm_domain = domain.strip().lower() if isinstance(domain, str) and domain.strip() else None
    norm_paths = [_normalize_rel_path(p) for p in changed_paths if p and p.strip()]

    cur = conn.execute("SELECT * FROM lessons WHERE status = 'approved'")
    candidates = _fetch_dicts(cur)

    scored: list[tuple[tuple[int, int, float, int], dict[str, Any]]] = []
    for lesson in candidates:
        # Exclude expired perishable lessons.
        if lesson.get("tier") == "perishable" and lesson.get("review_by"):
            try:
                if _parse_iso(str(lesson["review_by"])) <= now_dt:
                    continue
            except ValueError:
                pass

        lesson_repo = (
            str(lesson["repo"]).strip().lower()
            if lesson.get("repo") and str(lesson["repo"]).strip()
            else None
        )
        lesson_domain = (
            str(lesson["domain"]).strip().lower()
            if lesson.get("domain") and str(lesson["domain"]).strip()
            else None
        )
        lesson_glob = (
            str(lesson["path_glob"]).strip()
            if lesson.get("path_glob") and str(lesson["path_glob"]).strip()
            else None
        )

        # Strict isolation: unmatched repo-scoped, domain-scoped, or path-scoped lessons never bleed.
        if lesson_repo is not None:
            if norm_repo is None or lesson_repo != norm_repo:
                continue
        if lesson_domain is not None and lesson_domain != norm_domain:
            continue

        path_matched = False
        if lesson_glob is not None:
            if not norm_paths:
                continue
            path_matched = any(_path_matches_glob(p, lesson_glob) for p in norm_paths)
            if not path_matched:
                continue

        relevance = 0.0
        if lesson_repo is not None and norm_repo == lesson_repo:
            relevance += 3.0
        if path_matched:
            relevance += 4.0
        if lesson_domain is not None and norm_domain == lesson_domain:
            relevance += 2.5

        if relevance <= 0.0:
            continue

        is_pinned = 1 if lesson.get("tier") == "pinned" else 0
        sort_key = (
            is_pinned,
            int(lesson.get("priority") or 0),
            relevance,
            -int(lesson["lesson_id"]),
        )
        enriched = dict(lesson)
        enriched["relevance_score"] = relevance
        scored.append((sort_key, enriched))

    scored.sort(key=lambda item: item[0], reverse=True)
    matches = [item[1] for item in scored[:limit]]
    if record_trigger and matches:
        ts = now_iso or _utc_now_iso()
        updated = record_lesson_trigger(
            conn, [m["lesson_id"] for m in matches], triggered_at=ts
        )
        if updated:
            for m in matches:
                m["last_triggered_at"] = ts
    return matches


def _lessons_table_exists(conn: sqlite3.Connection) -> bool:
    """Read-only existence check; issues no DDL and no writes."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'lessons'"
    ).fetchone() is not None


def _review_due(lesson: dict[str, Any], now: datetime) -> bool:
    try:
        deadline = lesson.get("review_by")
        if deadline:
            return _parse_iso(deadline) <= now
        return lesson["tier"] != "perishable" and now - _parse_iso(lesson["created_at"]) >= timedelta(days=90)
    except (ValueError, TypeError):
        return False


def prune_stale_lessons(
    conn: sqlite3.Connection,
    *,
    now_iso: str | None = None,
    check_idle_days: int = 60,
    decay_days: int = 60,
    apply: bool = False,
) -> list[dict[str, Any]]:
    """Surface idle checks, review-due prose, expired perishables, and unused rules.

    Dry-run by default: no DDL and no writes. With `apply=True`, selection and
    retirement share one write transaction, so a concurrent trigger stamp is never
    overwritten by a stale selection. `retire`/`archive` candidates are retired;
    `review_due` prose rules and `pinned` lessons never are.
    """
    if int(check_idle_days) < 1:
        raise ValueError("check_idle_days must be >= 1")
    if int(decay_days) < 1:
        raise ValueError("decay_days must be >= 1")
    if apply:
        _ensure_tables(conn)
    elif not _lessons_table_exists(conn):
        return []
    ts = now_iso or _utc_now_iso()
    now_dt = _parse_iso(ts)
    idle_delta = timedelta(days=int(check_idle_days))
    decay_delta = timedelta(days=int(decay_days))

    def _age(ref: Any) -> timedelta | None:
        if not ref:
            return None
        try:
            return now_dt - _parse_iso(str(ref))
        except ValueError:
            return None

    tx = _write_tx(conn) if apply else contextlib.nullcontext()
    with tx:
        approved = _fetch_dicts(conn.execute(
            "SELECT * FROM lessons WHERE status = 'approved' ORDER BY lesson_id"
        ))

        candidates: list[dict[str, Any]] = []
        for lesson in approved:
            kind = str(lesson.get("kind") or "")
            tier = str(lesson.get("tier") or "aging")
            catch_count = int(lesson.get("catch_count") or 0)
            review_by = lesson.get("review_by")
            created_at = str(lesson.get("created_at") or "")
            triggered_at = lesson.get("last_triggered_at")

            if kind == "check" and catch_count == 0 and created_at:
                age = _age(created_at) or timedelta(0)
                trigger_age = _age(triggered_at)
                recently_triggered = trigger_age is not None and trigger_age < idle_delta
                if age >= idle_delta and not recently_triggered:
                    item = dict(lesson)
                    item["prune_reason"] = f"zero_catches_in_{check_idle_days}_days"
                    item["recommended_action"] = "archive"
                    candidates.append(item)
                    continue

            if tier == "perishable" and review_by:
                try:
                    expired = _parse_iso(str(review_by)) <= now_dt
                except ValueError:
                    expired = False
                if expired:
                    item = dict(lesson)
                    item["prune_reason"] = "perishable_expired"
                    item["recommended_action"] = "retire"
                    candidates.append(item)
                    continue

            if tier == "pinned":
                continue
            if kind in _PROSE_LESSON_KINDS:
                if _review_due(lesson, now_dt):
                    candidates.append(dict(lesson, prune_reason="review_due",
                                           recommended_action="review_keep_promote_or_retire"))
                continue
            activity_ref = (
                triggered_at or lesson.get("last_hit_at") or lesson.get("created_at")
            )
            idle = _age(activity_ref)
            if idle is not None and idle >= decay_delta:
                item = dict(lesson)
                item["prune_reason"] = f"unused_for_{int(decay_days)}_days"
                item["recommended_action"] = "retire"
                item["days_since_triggered"] = idle.days
                item["last_activity_at"] = str(activity_ref)
                candidates.append(item)

        for item in candidates:
            item["retired"] = False

        if apply:
            for item in candidates:
                if item["recommended_action"] not in ("retire", "archive"):
                    continue
                if str(item.get("tier") or "aging") == "pinned":
                    continue
                done = conn.execute(
                    "UPDATE lessons SET status = 'retired', updated_at = ? "
                    "WHERE lesson_id = ? AND status = 'approved' AND tier != 'pinned'",
                    (ts, item["lesson_id"]),
                )
                item["retired"] = done.rowcount > 0

    return candidates


def auto_maintain_lessons(
    conn: sqlite3.Connection,
    *,
    now_iso: str | None = None,
    ttl_days: int = LESSON_TTL_DAYS,
) -> dict[str, Any]:
    """Retire expired or idle executable lessons and queue due prose for review."""
    _ensure_tables(conn)
    ts = now_iso or _utc_now_iso()
    now_dt = _parse_iso(ts)
    ttl = timedelta(days=int(ttl_days))
    review_due = []
    retired: list[dict[str, Any]] = []
    paused: list[dict[str, Any]] = []
    with _write_tx(conn):
        rows = _fetch_dicts(conn.execute(
            "SELECT * FROM lessons WHERE status = 'approved' ORDER BY lesson_id"
        ))
        for lesson in rows:
            if lesson.get("tier") == "pinned":
                continue
            expired = lesson["tier"] == "perishable" and _review_due(lesson, now_dt)
            if lesson["kind"] in _PROSE_LESSON_KINDS and not expired:
                if _review_due(lesson, now_dt):
                    review_due.append(lesson)
                continue
            if lesson.get("hit_count") and not expired:
                continue
            ref = (
                lesson.get("last_triggered_at")
                or lesson.get("last_hit_at")
                or lesson.get("created_at")
            )
            if not ref:
                continue
            try:
                age = now_dt - _parse_iso(str(ref))
            except ValueError:
                continue
            if age <= ttl and not expired:
                continue
            conn.execute(
                "UPDATE lessons SET status = 'retired', updated_at = ? WHERE lesson_id = ?",
                (ts, lesson["lesson_id"]),
            )
            retired.append({
                "lesson_id": lesson["lesson_id"],
                "repo": lesson.get("repo"),
                "summary": lesson.get("summary"),
                "age_days": age.days,
                "reason": "perishable_expired" if expired else f"idle_for_{int(ttl_days)}_days",
            })

        has_rules = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'rule_metrics'"
        ).fetchone() is not None
        if has_rules:
            rule_cols = _table_columns(conn, "rule_metrics")
            if {"rule_key", "invocations", "saves", "friction", "status"} <= rule_cols:
                rule_rows = _fetch_dicts(conn.execute(
                    "SELECT * FROM rule_metrics WHERE COALESCE(status, 'active') = 'active' "
                    "AND invocations >= ? AND friction > saves ORDER BY rule_key",
                    (NET_NEGATIVE_MIN_INVOCATIONS,),
                ))
                for rule in rule_rows:
                    sets = "status = 'paused_net_negative'"
                    params: list[Any] = []
                    if "updated_at" in rule_cols:
                        sets += ", updated_at = ?"
                        params.append(ts)
                    where = "rule_key = ?"
                    params.append(rule["rule_key"])
                    if "repo" in rule_cols:
                        where += " AND COALESCE(repo, '') = COALESCE(?, '')"
                        params.append(rule.get("repo"))
                    conn.execute(f"UPDATE rule_metrics SET {sets} WHERE {where}", params)
                    paused.append({
                        "rule_key": rule["rule_key"],
                        "repo": rule.get("repo"),
                        "invocations": rule["invocations"],
                        "saves": rule["saves"],
                        "friction": rule["friction"],
                    })

    active_by_repo = {
        (repo if repo else "(global)"): int(count)
        for repo, count in conn.execute(
            "SELECT repo, COUNT(*) FROM lessons WHERE status = 'approved' GROUP BY repo ORDER BY repo"
        )
    }
    return {"review_due": review_due, "retired_lessons": retired, "paused_rules": paused, "active_by_repo": active_by_repo}
