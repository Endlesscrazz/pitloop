"""Run deterministic checks against a task's committed Git diff."""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
from datetime import datetime, timezone
import dataclasses
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import sqlite3
import subprocess
import time
from typing import Any, Literal

from .config import resolve_setting
from .evals import _load_task_cuts, _parse_iso_ts
from .process_utils import terminate_process_group
from .schema import CheckResult, ManagedTask, SecretFinding, VerificationReport
from .verify_slot import (
    DEFAULT_SCALED_WORKERS, INTERRUPTED_BY_SLEEP, VerifySlotTimeoutError, _find_worker_flag,
    acquire_verify_slot, compute_load_aware_workers, evaluate_sleep_drift, resolve_sleep_drift_threshold,
    verify_slot_disabled,
)
from .test_guard import (
    TestSlotTimeoutError,
    acquire_test_slot,
    compute_port_offset,
    is_port_offset_enabled,
)


class VerificationError(RuntimeError):
    """Verification could not read the repository or resolve its commits."""


class ScopeExceptionError(VerificationError):
    """A scope-boundary exception file is missing, invalid, or does not match the task."""


@dataclasses.dataclass(frozen=True)
class ScopeException:
    """A validated, SHA-pinned exemption for exact changed paths."""

    path: str
    sha256: str
    paths: tuple[str, ...]
    reason: str
    approved_by: str | None = None
    reference: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path, "sha256": self.sha256, "paths": list(self.paths),
            "reason": self.reason, "approved_by": self.approved_by, "reference": self.reference,
        }


_SCOPE_EXCEPTION_KEYS = frozenset(
    {"project", "task_id", "head_sha", "paths", "reason", "approved_by", "reference"}
)
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def _validate_exception_path(entry: object) -> str:
    if not isinstance(entry, str) or not entry:
        raise ScopeExceptionError("scope exception paths must be non-empty strings")
    if any(char in entry for char in "*?[") or "\\" in entry or "\x00" in entry:
        raise ScopeExceptionError(f"scope exception path must be exact, not a pattern: {entry!r}")
    if entry.startswith("/"):
        raise ScopeExceptionError(f"scope exception path must be relative: {entry!r}")
    if ".." in entry.split("/"):
        raise ScopeExceptionError(f"scope exception path must not traverse upward: {entry!r}")
    if entry == "." or posixpath.normpath(entry) != entry:
        raise ScopeExceptionError(f"scope exception path must be a normalized file path: {entry!r}")
    return entry


def load_scope_exception(
    exception_path: str | Path, *, project: str, task_id: str, head_sha: str, worktree: str | Path,
) -> ScopeException:
    """Load and validate a scope exception; raise ScopeExceptionError on any defect (fail closed).

    The file must live outside the task worktree so an executor cannot author its own exception,
    and it must pin the exact project, task id, and full 40-hex head SHA being verified.
    """
    try:
        resolved = Path(exception_path).expanduser().resolve()
        resolved_worktree = Path(worktree).resolve()
    except (OSError, RuntimeError, ValueError) as error:
        raise ScopeExceptionError(f"scope exception path cannot be resolved: {error}") from error
    inside_message = f"scope exception file must live outside the task worktree: {resolved}"
    if resolved == resolved_worktree or resolved.is_relative_to(resolved_worktree):
        raise ScopeExceptionError(inside_message)
    if not resolved.is_file():
        raise ScopeExceptionError(f"scope exception file not found: {resolved}")
    # Textual containment is bypassable on case-insensitive filesystems (alternate capitalization),
    # so also compare filesystem identity of the file and every ancestor against the worktree.
    for candidate in (resolved, *resolved.parents):
        try:
            same = os.path.samefile(candidate, resolved_worktree)
        except OSError as error:
            raise ScopeExceptionError(
                f"cannot confirm scope exception file is outside the task worktree: {error}"
            ) from error
        if same:
            raise ScopeExceptionError(inside_message)
    try:
        raw = resolved.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise ScopeExceptionError(f"scope exception file is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise ScopeExceptionError("scope exception must be a JSON object")
    unknown = sorted(set(data) - _SCOPE_EXCEPTION_KEYS)
    if unknown:
        raise ScopeExceptionError(f"scope exception has unknown field(s): {', '.join(unknown)}")
    if data.get("project") != project:
        raise ScopeExceptionError(
            f"scope exception project {data.get('project')!r} does not match {project!r}"
        )
    if data.get("task_id") != task_id:
        raise ScopeExceptionError(
            f"scope exception task_id {data.get('task_id')!r} does not match {task_id!r}"
        )
    pinned = data.get("head_sha")
    if not isinstance(pinned, str) or not _FULL_SHA.fullmatch(pinned):
        raise ScopeExceptionError("scope exception head_sha must be a full 40-hex commit SHA")
    if pinned != head_sha:
        raise ScopeExceptionError(
            f"scope exception head_sha {pinned} does not match verified HEAD {head_sha}"
        )
    entries = data.get("paths")
    if not isinstance(entries, list) or not entries:
        raise ScopeExceptionError("scope exception paths must be a non-empty list")
    paths = tuple(dict.fromkeys(_validate_exception_path(entry) for entry in entries))
    reason = data.get("reason")
    if not isinstance(reason, str) or len("".join(reason.split())) < 8:
        raise ScopeExceptionError("scope exception reason must have at least 8 non-space characters")
    optional: dict[str, str | None] = {}
    for key in ("approved_by", "reference"):
        value = data.get(key)
        if value is not None and not isinstance(value, str):
            raise ScopeExceptionError(f"scope exception {key} must be a string when present")
        optional[key] = value
    return ScopeException(
        path=str(resolved), sha256=hashlib.sha256(raw).hexdigest(), paths=paths, reason=reason,
        approved_by=optional["approved_by"], reference=optional["reference"],
    )


@dataclasses.dataclass(frozen=True)
class ScopedVerificationReport(VerificationReport):
    """VerificationReport that also records the scope exception in play, if any."""

    scope_exception: dict[str, Any] | None = None
    # Bound when the run started: which attempt and contract it proves, and how strict it was.
    attempt_id: int | None = None
    contract_fingerprint: str | None = None
    strict_checks: bool | None = None
    relaxed_flags: dict[str, Any] | None = None
    contract_policy: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        if self.scope_exception is not None:
            payload["scope_exception"] = dict(self.scope_exception)
        if self.attempt_id is not None:
            payload["attempt_id"] = self.attempt_id
        if self.contract_fingerprint is not None:
            payload["contract_fingerprint"] = self.contract_fingerprint
        if self.strict_checks is not None:
            payload["strict_checks"] = self.strict_checks
        if self.relaxed_flags is not None:
            payload["relaxed_flags"] = dict(self.relaxed_flags)
        return payload


SECRET_RULES: dict[str, re.Pattern[str]] = {
    "anthropic_key": re.compile(r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]{20,}"),
    "openai_key": re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}"),
    "aws_access_key_id": re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
    "github_pat": re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{20,}"),
    "private_key_header": re.compile(
        r"-----BEGIN (RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"
    ),
    "database_url": re.compile(
        r"(?:postgres|postgresql|mysql|mongodb|redis)(?:\+\w+)?://"
        r"[^:\s/]+:(?P<secret>[^@\s]{8,})@"
    ),
    "generic_assignment": re.compile(
        r"(?:api_key|secret_key|access_token|private_key)\s*[:=]\s*"
        r"[\"'](?P<secret>[A-Za-z0-9/_+=.-]{20,})[\"']", re.IGNORECASE
    ),
}
_EXEMPTION = re.compile(r"(?:#|//)\s*ocx-allow-secret\b", re.IGNORECASE)
_PLACEHOLDER = re.compile(
    r"example|change[_-]?me|placeholder|your[_-]?api[_-]?key|x{4,}|redacted",
    re.IGNORECASE,
)
_HUNK_HEADER = re.compile(
    r"^@@ -\d+(?:,(?P<old_count>\d+))? "
    r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@"
)
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_PY_TEST_DEF_RE = re.compile(r"^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\(")
_JS_TEST_DEF_RE = re.compile(
    r"""^\s*(?:it|test)\s*\(\s*(?:(['"`])(?P<name>[^'"`]+)\1)?"""
)
_TEST_SKIP_RE = re.compile(
    r"(?:^\s*@(?:unittest\.skip(?:If|Unless)?\b|pytest\.mark\.(?:skip(?:if)?|xfail)\b)"
    r"|^\s*(?:(?:self|cls)\.)?skipTest\s*\("
    r"|^\s*pytest\.skip\s*\("
    r"|^\s*(?:it|test|describe)\.skip\s*\("
    r"|^\s*x(?:it|test)\s*\()"
)
_ASSERTION_RE = re.compile(
    r"(?:^\s*assert\b"
    r"|\bself\.assert(?:Equal|NotEqual|True|False|Raises|RaisesRegex|In|NotIn|Is|IsNone|IsNotNone|Greater|GreaterEqual|Less|LessEqual|AlmostEqual|Regex|CountEqual)\s*\("
    r"|\bassert(?:Equal|True|False|Raises|In)\s*\("
    r"|\bexpect\s*\()"
)
_EXCERPT_LIMIT = 1500
CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


def redact_secret(text: str) -> str:
    """Remove every matched secret, including exempt and placeholder values."""
    for pattern in SECRET_RULES.values():
        text = pattern.sub("<REDACTED>", text)
    return text


def _secret_matches(line: str) -> Iterator[tuple[str, re.Match[str]]]:
    occupied_spans: list[tuple[int, int]] = []
    for rule, pattern in SECRET_RULES.items():
        for match in pattern.finditer(line):
            if rule in ("database_url", "generic_assignment"):
                value = match.group("secret")
                if _PLACEHOLDER.search(value) or re.fullmatch(
                    r"(?:<[^<>]*>|\$?\{[^{}]*\})", value,
                ):
                    continue
                start, end = match.span("secret")
            else:
                start, end = match.span()
            if any(start < previous_end and end > previous_start
                   for previous_start, previous_end in occupied_spans):
                continue
            occupied_spans.append((start, end))
            yield rule, match


def _diff_header_path(header: str, prefix: str) -> str | None:
    raw_path = header[4:].split("\t", 1)[0]
    if raw_path.startswith('"'):
        try:
            # Git quotes UTF-8 bytes with C escapes, including octal escapes.
            raw_path = ast.literal_eval("b" + raw_path).decode("utf-8", errors="replace")
        except (SyntaxError, ValueError, UnicodeError) as error:
            raise VerificationError("Invalid quoted path in Git diff") from error
    if raw_path == "/dev/null":
        return None
    return raw_path.removeprefix(prefix)


def _diff_path(header: str) -> str | None:
    return _diff_header_path(header, "b/")


def _is_test_file(path: str) -> bool:
    norm = posixpath.normpath(path.replace("\\", "/").lstrip("/"))
    if norm in ("", ".") or norm.startswith("../"):
        return False
    base = posixpath.basename(norm)
    return (
        norm.startswith("tests/")
        or "/tests/" in norm
        or fnmatch.fnmatchcase(base, "test_*.py")
        or fnmatch.fnmatchcase(base, "*_test.py")
        or fnmatch.fnmatchcase(base, "*.test.*")
        or fnmatch.fnmatchcase(base, "*.spec.*")
    )


def check_test_integrity(
    unified_diff: str, *, allowed_renames: Mapping[str, str] | None = None,
) -> list[str]:
    """Detect deleted tests, added skip/xfail markers, or stripped assertions in test files.

    Within one file, a removed test name pairs with an added test name as a rename, so a
    rename that keeps the test count passes. Removed names beyond the added names still fail.
    ``allowed_renames`` maps an old test name to its new name and is paired first.
    """
    renames = dict(allowed_renames or {})
    if not unified_diff:
        return []
    violations: list[str] = []
    old_path: str | None = None
    new_path: str | None = None
    saw_file_body = False
    old_remaining = 0
    new_remaining = 0

    removed_py_tests: list[str] = []
    added_py_tests: list[str] = []
    removed_js_named: list[str] = []
    added_js_named: list[str] = []
    removed_js_unnamed = 0
    added_js_unnamed = 0
    skip_violations: list[str] = []
    removed_assertions = 0
    added_assertions = 0

    def _unpaired_removed(removed: list[str], added: list[str]) -> list[str]:
        """Removed names left after same-name, explicit-rename, and same-file rename pairing."""
        pool = list(added)
        remaining: list[str] = []
        for name in removed:  # a multiset: same names in different classes each count
            if name in pool:
                pool.remove(name)  # still present (moved or edited)
            else:
                remaining.append(name)
        unmatched: list[str] = []
        for name in remaining:
            target = renames.get(name)
            if target is not None and target in pool:
                pool.remove(target)
            else:
                unmatched.append(name)
        # Pair what is left one-to-one with newly added names in the same file.
        return unmatched[len(pool):]

    def _flush() -> None:
        nonlocal old_path, new_path, saw_file_body
        nonlocal removed_py_tests, added_py_tests, removed_js_named, added_js_named
        nonlocal removed_js_unnamed, added_js_unnamed, skip_violations
        nonlocal removed_assertions, added_assertions

        file_path = new_path or old_path
        if file_path and _is_test_file(file_path):
            for name in _unpaired_removed(removed_py_tests, added_py_tests):
                violations.append(f"{file_path}: deleted test function '{name}'")
            for name in _unpaired_removed(removed_js_named, added_js_named):
                violations.append(f"{file_path}: deleted test '{name}'")
            if removed_js_unnamed > added_js_unnamed:
                diff_count = removed_js_unnamed - added_js_unnamed
                violations.append(f"{file_path}: deleted {diff_count} test case(s)")
            violations.extend(skip_violations)
            if removed_assertions > 0 and added_assertions == 0:
                violations.append(
                    f"{file_path}: removed {removed_assertions} assertion(s) without replacement"
                )

        old_path = None
        new_path = None
        saw_file_body = False
        removed_py_tests = []
        added_py_tests = []
        removed_js_named = []
        added_js_named = []
        removed_js_unnamed = 0
        added_js_unnamed = 0
        skip_violations = []
        removed_assertions = 0
        added_assertions = 0

    for line in unified_diff.split("\n"):
        if line.startswith("diff --git "):
            _flush()
            old_remaining = new_remaining = 0
            continue
        header = _HUNK_HEADER.match(line)
        if header:
            saw_file_body = True
            old_remaining = int(header.group("old_count") or "1")
            new_remaining = int(header.group("new_count") or "1")
            continue
        if old_remaining == 0 and new_remaining == 0:
            if line.startswith("--- "):
                if saw_file_body or new_path is not None:
                    _flush()
                old_path = _diff_header_path(line, "a/")
            elif line.startswith("+++ "):
                new_path = _diff_header_path(line, "b/")
            continue

        file_path = new_path or old_path
        in_test = bool(file_path and _is_test_file(file_path))

        if line.startswith("+"):
            content = line[1:]
            if in_test:
                stripped = content.lstrip()
                is_comment = stripped.startswith(("#", "//"))
                py_match = _PY_TEST_DEF_RE.match(content)
                if py_match:
                    added_py_tests.append(py_match.group(1))
                else:
                    js_match = _JS_TEST_DEF_RE.match(content)
                    if js_match:
                        js_name = js_match.group("name")
                        if js_name is not None:
                            added_js_named.append(js_name)
                        else:
                            added_js_unnamed += 1
                if not is_comment:
                    if _TEST_SKIP_RE.search(content):
                        skip_violations.append(
                            f"{file_path}: added test skip/xfail marker: {stripped[:100]}"
                        )
                    if _ASSERTION_RE.search(content):
                        added_assertions += 1
            new_remaining -= 1
        elif line.startswith("-"):
            content = line[1:]
            if in_test:
                stripped = content.lstrip()
                is_comment = stripped.startswith(("#", "//"))
                py_match = _PY_TEST_DEF_RE.match(content)
                if py_match:
                    removed_py_tests.append(py_match.group(1))
                else:
                    js_match = _JS_TEST_DEF_RE.match(content)
                    if js_match:
                        js_name = js_match.group("name")
                        if js_name is not None:
                            removed_js_named.append(js_name)
                        else:
                            removed_js_unnamed += 1
                if not is_comment and _ASSERTION_RE.search(content):
                    removed_assertions += 1
            old_remaining -= 1
        elif line.startswith(" "):
            old_remaining -= 1
            new_remaining -= 1

    _flush()
    return violations


def scan_diff_for_secrets(unified_diff: str) -> list[SecretFinding]:
    """Scan added hunk lines and retain their destination paths and numbers."""
    findings: list[SecretFinding] = []
    current_path: str | None = None
    new_line_number = 0
    old_remaining = 0
    new_remaining = 0
    for line in unified_diff.split("\n"):
        if line.startswith("diff --git "):
            current_path = None
            old_remaining = new_remaining = 0
            continue
        header = _HUNK_HEADER.match(line)
        if header:
            new_line_number = int(header.group("new_start"))
            old_remaining = int(header.group("old_count") or "1")
            new_remaining = int(header.group("new_count") or "1")
            continue
        if old_remaining == 0 and new_remaining == 0:
            if line.startswith("+++ "):
                current_path = _diff_path(line)
            continue
        if line.startswith("+"):
            content = line[1:]
            if current_path is not None and not _EXEMPTION.search(content):
                for rule, _match in _secret_matches(content):
                    findings.append(SecretFinding(
                        path=current_path, line_number=new_line_number,
                        rule=rule, redacted_snippet=redact_secret(content),
                    ))
            new_line_number += 1
            new_remaining -= 1
        elif line.startswith(" "):
            new_line_number += 1
            new_remaining -= 1
            old_remaining -= 1
        elif line.startswith("-"):
            old_remaining -= 1
    return findings


def _git(worktree: Path, *arguments: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(worktree), *arguments], capture_output=True,
            text=True, encoding="utf-8", errors="replace", check=False, timeout=120.0,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise VerificationError(redact_secret(f"Git could not run: {error}")) from error
    if result.returncode != 0:
        detail = redact_secret(result.stderr or result.stdout).strip()
        name, index = None, 0
        while index < len(arguments):
            token = arguments[index]
            if token in ("-c", "-C"):
                index += 2
            elif token.startswith("-"):
                index += 1
            else:
                name = token
                break
        if name is None:
            name = arguments[0] if arguments else "command"
        raise VerificationError(f"Git {name} failed: {detail or 'command failed'}")
    return result.stdout


def resolve_diff_range(worktree: Path, base_ref: str) -> tuple[str, str]:
    """Resolve a common ancestor, with a ref fallback for unrelated histories."""
    head_sha = _git(worktree, "rev-parse", "--verify", "HEAD^{commit}").strip()
    resolved_base = _git(
        worktree, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}"
    ).strip()
    try:
        base_sha = _git(worktree, "merge-base", resolved_base, head_sha).strip()
    except VerificationError:
        base_sha = resolved_base
    return base_sha, head_sha


def resolve_delta_diff_range(
    worktree: Path, *, base_sha: str, prior_head_sha: str | None, head_sha: str,
) -> tuple[str, str, Literal["delta", "full"]]:
    """Use the previous reviewed head only when it is an ancestor of this head."""
    prior = (prior_head_sha or "").strip()
    if prior and prior != head_sha and re.fullmatch(r"[0-9a-fA-F]{4,64}", prior):
        try:
            _git(worktree, "merge-base", "--is-ancestor", prior, head_sha)
        except VerificationError:
            pass
        else:
            return prior, head_sha, "delta"
    return base_sha, head_sha, "full"


def resolve_task_diff_range(
    worktree: Path,
    *,
    base_ref: str | None,
    base_sha: str | None,
    override_base: str | None = None,
) -> tuple[str, str]:
    """Follow moved base_ref when merged into HEAD, or honor explicit --base override."""
    if override_base and override_base.strip():
        return resolve_diff_range(worktree, override_base.strip())
    pinned_sha, head_sha = resolve_diff_range(worktree, (base_sha or base_ref or "HEAD").strip())
    target = (base_ref or "").strip()
    if target and target.upper() != "HEAD" and target != (base_sha or "").strip():
        best = pinned_sha
        # Local target first, then the fetched remote copy (the local one can be stale).
        for candidate in (target, f"origin/{target}"):
            try:
                ref_mb, _ = resolve_diff_range(worktree, candidate)
                if ref_mb in (best, head_sha):
                    continue
                res = subprocess.run(
                    ["git", "-C", str(worktree), "merge-base", "--is-ancestor", best, ref_mb],
                    capture_output=True, timeout=10.0,
                )
                if res.returncode == 0:
                    best = ref_mb
            except (VerificationError, OSError, subprocess.SubprocessError):
                continue
        return best, head_sha
    return pinned_sha, head_sha


def get_changed_files(worktree: Path, base_sha: str, head_sha: str) -> list[str]:
    """Return committed paths, including both sides of renames, without quoting."""
    output = _git(
        worktree, "diff", "--name-only", "-z", "--no-renames", "--no-relative",
        "--ignore-submodules=none", f"{base_sha}..{head_sha}", "--",
    )
    return [path for path in output.split("\0") if path]


def get_unified_diff(worktree: Path, base_sha: str, head_sha: str) -> str:
    """Read added text without external diff tools, text conversions, or renames."""
    return _git(
        worktree, "diff", "--no-color", "--unified=0", "--no-ext-diff",
        "--no-textconv", "--no-renames", "--no-relative", "--text",
        "--src-prefix=a/", "--dst-prefix=b/", "--ignore-submodules=none",
        f"{base_sha}..{head_sha}", "--",
    )


def compute_patch_id(worktree: Path, base_sha: str, head_sha: str) -> str | None:
    """Compute the stable 40-char git patch-id for base_sha..head_sha, or None if empty."""
    diff_text = _git(
        worktree, "diff", "--no-color", "--no-ext-diff", "--no-textconv",
        "--no-renames", f"{base_sha}..{head_sha}", "--",
    )
    if not diff_text.strip():
        return None
    try:
        result = subprocess.run(
            ["git", "patch-id", "--stable"],
            input=diff_text, capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False, timeout=60.0,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise VerificationError(redact_secret(f"Git patch-id could not run: {error}")) from error
    if result.returncode != 0:
        detail = redact_secret(result.stderr or result.stdout).strip()
        raise VerificationError(f"Git patch-id failed: {detail or 'command failed'}")
    tokens = result.stdout.strip().split()
    if not tokens:
        return None
    patch_id = tokens[0]
    if not _SHA40_RE.fullmatch(patch_id):
        raise VerificationError(f"Unexpected git patch-id output: {patch_id!r}")
    return patch_id


def verify_receipt_for_merge(
    worktree: Path,
    *,
    receipt_head_sha: str,
    receipt_patch_id: str | None,
    receipt_base_sha: str,
    current_base_sha: str,
    current_head_sha: str,
) -> tuple[bool, str]:
    """Validate whether a verification/review receipt still covers current_head_sha."""
    if receipt_head_sha == current_head_sha:
        if receipt_base_sha == current_base_sha:
            return True, "exact_head_match"
        upstream_files = set(get_changed_files(worktree, receipt_base_sha, current_base_sha))
        branch_files = set(get_changed_files(worktree, receipt_base_sha, current_head_sha))
        if upstream_files & branch_files:
            return False, "upstream_file_overlap"
        return True, "exact_head_match"
    current_patch_id = compute_patch_id(worktree, current_base_sha, current_head_sha)
    if not receipt_patch_id or current_patch_id != receipt_patch_id:
        return False, "patch_id_changed"
    if current_base_sha != receipt_base_sha:
        upstream_files = set(get_changed_files(worktree, receipt_base_sha, current_base_sha))
        branch_files = set(get_changed_files(worktree, current_base_sha, current_head_sha))
        if upstream_files & branch_files:
            return False, "upstream_file_overlap"
    return True, "clean_rebase_patch_id_match"



DEFAULT_REVIEW_EXCLUDES: tuple[str, ...] = (
    "evidence/**",
    "**/evidence/**",
    "**/*.snap",
    "*.junit.xml",
    "**/*.junit.xml",
)


def format_excluded_manifest(worktree: Path, excluded_paths: Sequence[str], *, max_entries: int = 40) -> str:
    """Summarize excluded files without inviting inspection of their contents."""
    if not excluded_paths:
        return ""
    return (
        f"# Excluded generated/evidence/snapshot files: {len(excluded_paths)} "
        "omitted from diff body; out of scope for blockers.\n"
    )


def match_excluded_paths(
    changed_files: Sequence[str], exclude_globs: Sequence[str]
) -> list[str]:
    """Return changed paths matching any exclude glob."""
    if not exclude_globs:
        return []
    matched: list[str] = []
    for path in changed_files:
        norm = path.lstrip("/")
        for pat in exclude_globs:
            clean = pat.strip().lstrip("/")
            if not clean:
                continue
            prefix = clean[:-3].rstrip("/") if clean.endswith("/**") else None
            if (
                fnmatch.fnmatchcase(norm, clean)
                or (prefix and (norm == prefix or norm.startswith(prefix + "/")))
            ):
                matched.append(path)
                break
    return matched


# Pinned so repository or user config (diff.renames, diff.renameLimit) cannot change the result.
# `-l0` lifts the rename limit. Copy detection stays off: a copy would hide added content.
_REVIEW_RENAME_FLAGS = ("--find-renames=50%", "--break-rewrites", "-l0")


def _parse_rename_pairs(name_status: str) -> list[dict[str, Any]]:
    """Return every rename in `git diff --name-status -z` output, sorted by old then new path."""
    tokens = name_status.split("\0")
    if tokens and not tokens[-1]:
        tokens.pop()
    renames: list[dict[str, Any]] = []
    index = 0
    while index < len(tokens):
        status = tokens[index]
        width = 3 if status[:1] in ("R", "C") else 2
        fields = tokens[index + 1:index + width]
        if not status or len(fields) != width - 1:
            raise VerificationError("Unexpected git diff --name-status output")
        if status[0] == "R":
            if not status[1:].isdecimal():
                raise VerificationError(f"Unexpected git rename status: {status!r}")
            renames.append({"old_path": fields[0], "new_path": fields[1], "similarity": int(status[1:])})
        index += width
    return sorted(renames, key=lambda item: (item["old_path"], item["new_path"]))


def get_review_diff(
    worktree: Path,
    base_sha: str,
    head_sha: str,
    *,
    context_lines: int = 3,
    exclude_globs: Sequence[str] = (),
    max_diff_chars: int | None = None,
    metadata_out: dict[str, Any] | None = None,
) -> str:
    """Read contextual candidate diff with optional pathspec exclusions.

    The `--no-renames` diff is always read first and returned as-is when it fits
    `max_diff_chars` (or no cap is given). Only an over-cap diff is re-read with pinned
    rename detection; that diff is returned only when git reports at least one rename, and it
    may still exceed the cap (the critic then refuses it). `metadata_out` receives
    `diff_rename_mode`, every rename pair in `diff_renames`, and the measured sizes.
    """
    if max_diff_chars is not None and (type(max_diff_chars) is not int or max_diff_chars < 0):
        raise ValueError("max_diff_chars must be a non-negative integer")
    pathspecs = [f":(exclude,glob){pat.strip()}" for pat in exclude_globs if pat and pat.strip()]
    unified = f"--unified={max(0, int(context_lines))}"
    raw_diff = _git(
        worktree, "diff", "--no-color", unified,
        "--no-ext-diff", "--no-textconv", "--no-renames", "--no-relative",
        "--src-prefix=a/", "--dst-prefix=b/", "--ignore-submodules=none",
        f"{base_sha}..{head_sha}", "--", *pathspecs,
    )
    metadata: dict[str, Any] = {
        "diff_rename_mode": "no_renames", "diff_renames": [], "no_renames_chars": len(raw_diff),
    }
    review_diff = raw_diff
    if max_diff_chars is not None and len(raw_diff) > max_diff_chars:
        renames = _parse_rename_pairs(_git(
            worktree, "diff", "--no-color", "--no-ext-diff", "--no-textconv", *_REVIEW_RENAME_FLAGS,
            "--name-status", "-z", "--no-relative", "--ignore-submodules=none",
            f"{base_sha}..{head_sha}", "--", *pathspecs,
        ))
        if renames:
            review_diff = _git(
                worktree, "diff", "--no-color", unified,
                "--no-ext-diff", "--no-textconv", *_REVIEW_RENAME_FLAGS, "--no-relative",
                "--src-prefix=a/", "--dst-prefix=b/", "--ignore-submodules=none",
                f"{base_sha}..{head_sha}", "--", *pathspecs,
            )
            metadata.update(
                diff_rename_mode="rename_fallback", diff_renames=renames,
                rename_fallback_chars=len(review_diff),
            )
    if metadata_out is not None:
        metadata_out.update(metadata)
    return review_diff


def _path_matches_rules(path: str, rules: Sequence[str]) -> bool:
    normalized_path = posixpath.normpath(path)
    return any(
        normalized_path == rule
        or normalized_path.startswith(rule.rstrip("/") + "/")
        or fnmatch.fnmatch(normalized_path, rule)
        or (rule == "." and not normalized_path.startswith(("../", "/")))
        for rule in rules
    )


def check_allowed_paths(
    changed_files: Sequence[str], allowed_paths: Sequence[str],
) -> list[str]:
    """Return paths outside all declared exact paths, directories, and globs."""
    if not allowed_paths:
        return []
    rules = [posixpath.normpath(rule) for rule in allowed_paths if rule]
    return sorted(path for path in changed_files if not _path_matches_rules(path, rules))


def check_scope_boundary(
    changed_files: Sequence[str], allowed_paths: Sequence[str] = (), *,
    scope_mode: str = "allowlist", hard_wall_paths: Sequence[str] = (),
    excepted_paths: Sequence[str] = (),
) -> list[str]:
    """Return scope violations.

    Allowlist mode (default): files outside ``allowed_paths`` plus any hard-wall match.
    Denylist mode: only files that match ``hard_wall_paths``.
    ``excepted_paths`` exempts only those exact changed paths; everything else stays blocked.
    """
    if scope_mode not in ("allowlist", "denylist"):
        raise VerificationError(f"Unknown scope_mode: {scope_mode!r}")
    wall_rules = [posixpath.normpath(rule) for rule in hard_wall_paths if rule]
    walled = {path for path in changed_files if wall_rules and _path_matches_rules(path, wall_rules)}
    excepted = set(excepted_paths)
    if scope_mode == "denylist":
        return sorted(walled - excepted)
    return sorted((set(check_allowed_paths(changed_files, allowed_paths)) | walled) - excepted)


def _as_text(output: str | bytes | None) -> str:
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return output or ""


def _excerpt(text: str) -> str:
    # Redact before truncation so a token crossing the boundary cannot leak.
    return redact_secret(text)[-_EXCERPT_LIMIT:]


_SHELL_OPERATOR_CHARS = frozenset("&|;()<>\n")


def _shell_command_segments(command: str) -> list[list[tuple[int, int, str, bool]]]:
    """Split a shell string into simple-command segments of words.

    Each word is ``(start, end, text, plain)``; ``plain`` is False when the word holds a
    quote, escape, or ``$``, so callers never rewrite text the shell would expand or unquote.
    Operators (``&&``, ``||``, ``;``, ``|``, redirects, newlines) end a segment.
    An unbalanced quote returns no segments, so nothing is rewritten.
    """
    segments: list[list[tuple[int, int, str, bool]]] = [[]]
    index, length = 0, len(command)
    while index < length:
        char = command[index]
        if char in " \t":
            index += 1
            continue
        if char in _SHELL_OPERATOR_CHARS:
            if segments[-1]:
                segments.append([])
            index += 1
            continue
        start, plain = index, True
        while index < length:
            char = command[index]
            if char in " \t" or char in _SHELL_OPERATOR_CHARS:
                break
            if char == "\\":
                plain = False
                index += 2
                continue
            if char in "'\"":
                plain = False
                close = command.find(char, index + 1)
                while char == '"' and close != -1 and command[close - 1] == "\\":
                    close = command.find(char, close + 1)
                if close == -1:
                    return []  # unbalanced quote: never rewrite a string the shell will reject
                index = close + 1
                continue
            if char in "$`":
                plain = False
            index += 1
        end = min(index, length)
        segments[-1].append((start, end, command[start:end], plain))
    return [segment for segment in segments if segment]


def _read_load_1m(loadavg_fn: Callable[[], tuple[float, float, float]] | None) -> float | None:
    """Return the 1-minute load average, or None when it cannot be read (fail open)."""
    reader = loadavg_fn if loadavg_fn is not None else getattr(os, "getloadavg", None)
    if reader is None:
        return None
    try:
        return float(reader()[0])
    except (OSError, IndexError, TypeError, ValueError):
        return None


def _load_scaled_command(
    command: str, *, load_threshold: float, scaled_workers: int | None,
    loadavg_fn: Callable[[], tuple[float, float, float]] | None = None,
) -> str:
    """Return ``command`` with a pytest-xdist worker count lowered under high host load.

    Only the digits of an unquoted ``-n N``, ``-n=N``, ``-nN``, ``--numprocesses N``, or
    ``--numprocesses=N`` word after a pytest token are replaced in place. Everything else in the
    string, including ``&&``, ``||``, ``;``, ``|``, quotes, and ``"$VAR"``, is left byte-for-byte.
    """
    cap = DEFAULT_SCALED_WORKERS if scaled_workers is None else scaled_workers
    observed: list[float | None] = []
    replacements: list[tuple[int, int, str]] = []
    for segment in _shell_command_segments(command):
        located = _find_worker_flag([word[2] for word in segment])
        if located is None:
            continue
        start_index, count, _style, requested = located
        words = segment[start_index:start_index + count]
        if not all(word[3] for word in words):
            continue
        if not observed:
            observed.append(_read_load_1m(loadavg_fn))
        if observed[0] is None:
            return command
        effective, _, throttled = compute_load_aware_workers(
            requested, load_1m=observed[0], load_threshold=load_threshold, scaled_workers=cap,
        )
        if not throttled:
            continue
        value_start, value_end, value_text, _ = words[-1]
        digits = re.search(r"\d+$", value_text)
        if digits is None:
            continue
        replacements.append((value_start + digits.start(), value_end, str(effective)))
    for start, end, text in sorted(replacements, reverse=True):
        command = command[:start] + text + command[end:]
    return command


def detect_test_runner_count(output: str) -> int | None:
    """Sum suite counts, returning zero only without positive test evidence.

    Cargo announces each target before its result; count that target only once.
    Go reports passing packages without test counts, so those return None rather
    than a fabricated count. Inspect full output, not the receipt excerpt.
    """
    output = re.sub(r"\x1b\[[0-9;]*m", "", output)
    zero_patterns = (
        r"\bno tests (?:ran|found)\b", r"\bcollected\s+0\s+items?\b",
        r"\b0\s+tests?\s+(?:ran|run)\b", r"\[no test files\]",
        r"\bTests:\s+0\s+total\b",
    )
    zero_seen = any(re.search(pattern, output, re.IGNORECASE) for pattern in zero_patterns)
    total = 0
    pending_cargo: int | None = None
    go_passed = False
    for line in output.splitlines():
        if re.match(r"^ok\s+\S+", line):
            go_passed = True
        # File/suite summaries repeat the test summary in Vitest and Jest.
        if re.match(r"\s*(?:Test Files|Test Suites):?\s", line, re.IGNORECASE):
            continue
        cargo_result = re.search(r"\btest result:.*?\b(\d+)\s+passed\b", line, re.IGNORECASE)
        if cargo_result:
            count = int(cargo_result[1])
            pending_cargo = None
        else:
            cargo_start = re.search(r"\brunning\s+(\d+)\s+tests?\b", line, re.IGNORECASE)
            if cargo_start:
                total += pending_cargo or 0
                pending_cargo = int(cargo_start[1])
                zero_seen |= pending_cargo == 0
                continue
            count_match = (
                re.search(r"\bRan\s+(\d+)\s+tests?\b", line, re.IGNORECASE)
                or re.search(r"\bTests:\s+.*?\b(\d+)\s+total\b", line, re.IGNORECASE)
                or re.search(r"\b(\d+)\s+passed\b", line, re.IGNORECASE)
            )
            if count_match is None:
                continue
            count = int(count_match[1])
        total += count
        zero_seen |= count == 0
    total += pending_cargo or 0
    if total:
        return total
    return 0 if zero_seen and not go_passed else None


def run_shell_check(
    name: str, command: str, cwd: Path, *, timeout_sec: float = 120.0,
    runner: CommandRunner = subprocess.run, log_path: Path | None = None,
    repo_key: str | None = None, port_offset: int | None = None,
    max_parallel_tests: int | None = None, lock_dir: Path | None = None,
    verify_slot: str | None = None, verify_slot_timeout_sec: float | None = None,
    wall_clock: Callable[[], float] = time.time,
    mono_clock: Callable[[], float] = time.monotonic,
    sleep_drift_threshold_sec: float | None = None,
    sleep_guard: bool = False,
    load_threshold: float | None = None,
    scaled_workers: int | None = None,
    loadavg_fn: Callable[[], tuple[float, float, float]] | None = None,
    allow_zero_tests: bool = False,
    metadata_out: dict[str, Any] | None = None,
) -> CheckResult:
    """Run one declared command, persist redacted full output to disk if requested, and return a concise check.

    With ``verify_slot`` the command runs under a kernel flock slot of that name. With
    ``sleep_guard`` a wall-vs-monotonic drift above the threshold fails the check with
    INTERRUPTED_BY_SLEEP even when the command exited 0. With ``load_threshold`` the host load
    is read after the slot is taken and a pytest-xdist worker flag above ``scaled_workers``
    is lowered when the load exceeds it (``None`` keeps the command unchanged).

    Only the ``acceptance`` check turns a zero-test run into a failure. Any other caller can pass
    ``metadata_out`` to receive ``test_count`` (see ``detect_test_runner_count``, read from the full
    output) and ``interrupted_by_sleep``, and apply its own rule.
    """
    started = time.perf_counter()
    argv = ["/bin/sh", "-lc", command]
    slot_stack = contextlib.ExitStack()
    clocks: dict[str, float] = {}
    guard_threshold = resolve_sleep_drift_threshold(sleep_drift_threshold_sec)

    def _mark(edge: str) -> None:
        if sleep_guard:
            clocks[f"wall_{edge}"] = wall_clock()
            clocks[f"mono_{edge}"] = mono_clock()

    try:
        if verify_slot and not verify_slot_disabled():
            slot_stack.enter_context(
                acquire_verify_slot(verify_slot, timeout_sec=verify_slot_timeout_sec)
            )
        if load_threshold is not None:
            command = _load_scaled_command(
                command, load_threshold=load_threshold, scaled_workers=scaled_workers,
                loadavg_fn=loadavg_fn,
            )
            argv = ["/bin/sh", "-lc", command]
        if runner is subprocess.run:
            slot_cm = (
                acquire_test_slot(
                    repo_key or str(cwd),
                    max_slots=max_parallel_tests,
                    lock_dir=lock_dir,
                    wait_timeout_sec=timeout_sec,
                )
                if (repo_key or max_parallel_tests is not None)
                else contextlib.nullcontext(None)
            )
            sub_env = dict(os.environ)
            # Drop the caller's PYTHONPATH so a declared acceptance or lint command never silently
            # imports stale code from the caller's environment (a launcher shim, for example). A
            # command that needs an import path must declare it itself or use the worktree's own
            # environment. Scope: the command runs under `/bin/sh -lc`, so a login profile script
            # that re-exports PYTHONPATH is outside what stripping the inherited environment covers.
            sub_env.pop("PYTHONPATH", None)
            if port_offset is not None:
                # Resolve once, so both names always carry ONE value and a nested CLI never meets a
                # PITLOOP_/OCX_ pair that differs. A caller-leased offset under either name wins; a
                # caller pair that already conflicts raises SettingConflictError (no value shown).
                resolved = resolve_setting("PORT_OFFSET", sub_env, warn=False)
                effective = resolved if resolved is not None else str(int(port_offset))
                caller_supplied_legacy = bool(str(sub_env.get("OCX_PORT_OFFSET") or "").strip())
                sub_env["PITLOOP_PORT_OFFSET"] = sub_env["OCX_PORT_OFFSET"] = effective
                if not caller_supplied_legacy:
                    # We filled in the legacy name: tell the nested CLI so it does not warn about it.
                    # A legacy name the caller supplied keeps its deprecation warning.
                    marked = {part for part in str(sub_env.get("PITLOOP_SETTINGS_MIRRORED") or "").split(",") if part}
                    sub_env["PITLOOP_SETTINGS_MIRRORED"] = ",".join(sorted(marked | {"PORT_OFFSET"}))
            with slot_cm:
                _mark("start")
                proc = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    env=sub_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    start_new_session=True,
                )
                try:
                    out_s, err_s = proc.communicate(timeout=timeout_sec)
                    exit_code = int(proc.returncode or 0)
                    output = "\n".join(filter(None, (_as_text(out_s), _as_text(err_s))))
                    summary = "Command passed." if exit_code == 0 else f"Command failed (exit {exit_code})."
                except subprocess.TimeoutExpired as error:
                    terminate_process_group(proc)
                    try:
                        rem_out, rem_err = proc.communicate(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        rem_out, rem_err = "", ""
                    exit_code = 124
                    summary = f"Command timed out after {timeout_sec:g} seconds."
                    output = "\n".join(filter(None, (
                        _as_text(error.stdout), _as_text(error.stderr),
                        _as_text(rem_out), _as_text(rem_err), summary,
                    )))
                _mark("end")
        else:
            _mark("start")
            result = runner(
                argv, cwd=cwd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout_sec, check=False,
            )
            _mark("end")
            exit_code = result.returncode
            output = "\n".join(filter(None, (_as_text(result.stdout), _as_text(result.stderr))))
            summary = "Command passed." if exit_code == 0 else f"Command failed (exit {exit_code})."
    except (TestSlotTimeoutError, VerifySlotTimeoutError) as error:
        exit_code = 124
        summary = str(error)
        output = summary
    except subprocess.TimeoutExpired as error:
        exit_code = 124
        summary = f"Command timed out after {timeout_sec:g} seconds."
        output = "\n".join(filter(None, (
            _as_text(error.stdout), _as_text(error.stderr), summary,
        )))
    except OSError as error:
        exit_code = 127
        summary = "Command could not start."
        output = str(error)
    finally:
        slot_stack.close()
    guard_note = ""
    if sleep_guard and {"wall_start", "wall_end", "mono_start", "mono_end"} <= clocks.keys():
        guard = evaluate_sleep_drift(
            clocks["wall_start"], clocks["wall_end"], clocks["mono_start"], clocks["mono_end"],
            threshold_sec=guard_threshold,
        )
        if guard.interrupted_by_sleep:
            guard_note = (
                f"{INTERRUPTED_BY_SLEEP}: wall {guard.wall_elapsed_sec:.1f}s vs monotonic "
                f"{guard.monotonic_elapsed_sec:.1f}s (drift {guard.drift_sec:.1f}s > "
                f"{guard.threshold_sec:g}s). Re-run verification; this run cannot certify acceptance."
            )
            summary = f"{INTERRUPTED_BY_SLEEP}: {summary}"
            output = "\n".join(filter(None, (
                output, guard_note, "sleep_guard=" + json.dumps(guard.to_dict(), sort_keys=True),
            )))
            if exit_code == 0:
                exit_code = 125
    if metadata_out is not None:
        metadata_out.update(
            test_count=detect_test_runner_count(output), interrupted_by_sleep=bool(guard_note),
        )
    if name == "acceptance" and exit_code == 0:
        count = detect_test_runner_count(output)
        if count == 0 and not allow_zero_tests:
            exit_code = 1
            summary = (
                "Zero tests executed (runner reported 0 tests); pass explicit discovery "
                "(e.g. python3 -m unittest discover -s tests) or --allow-zero-tests if intentional."
            )
        elif count is not None:
            summary = f"Command passed ({count} tests)."
    saved_log: str | None = None
    if log_path is not None and output:
        try:
            target = Path(log_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(redact_secret(output) + ("\n" if not output.endswith("\n") else ""), encoding="utf-8")
            saved_log = str(target)
        except OSError:
            saved_log = None
    return CheckResult(
        name=name, passed=exit_code == 0, command=redact_secret(command), exit_code=exit_code,
        duration_sec=time.perf_counter() - started, summary=summary,
        output_excerpt=_excerpt(output), log_path=saved_log,
    )


def _check_log_path(log_dir: Path | None, worktree: Path, task_id: str, kind: str) -> Path | None:
    if log_dir is not None:
        return Path(log_dir) / f"{task_id}.{kind}.log"
    return worktree.parent / f"{task_id}.{kind}.log" if worktree.parent.is_dir() else None


def _resolve_project_scope(
    project: str, scope_mode: str | None, hard_wall_paths: Sequence[str] | None,
) -> tuple[str, Sequence[str]]:
    """Fill omitted scope settings from the project config; fall back to allowlist / ()."""
    if scope_mode is not None and hard_wall_paths is not None:
        return scope_mode, hard_wall_paths
    settings: Mapping[str, Any] = {}
    try:
        from .config import load_config

        entry = load_config().projects.get(project)
        if isinstance(entry, Mapping):
            settings = entry
    except Exception:
        settings = {}
    mode = scope_mode if scope_mode is not None else settings.get("scope_mode", "allowlist")
    walls = hard_wall_paths if hard_wall_paths is not None else settings.get("hard_wall_paths", ())
    if mode not in ("allowlist", "denylist") or isinstance(walls, (str, bytes)):
        mode, walls = "allowlist", ()
    return mode, tuple(walls)


def _ref_snapshot_prepare(
    task: ManagedTask, worktree: Path, attempt_id: int, baseline_refs: Mapping[str, str] | None,
) -> dict[str, Any] | None:
    """Load and validate the ref baseline BEFORE acceptance and lint run.

    Returns None when there is no sidecar and no explicit baseline (legacy tasks), else the
    state `_ref_snapshot_finish` needs. A sidecar is always validated, even when an explicit
    baseline (unit tests) is given; an unreadable, mismatched, or violated one fails closed.
    """
    from .worktree import WorktreeError, load_ref_snapshot, ref_snapshot_path

    state: dict[str, Any] = {
        "started": time.perf_counter(), "branch": str(task.branch or "").removeprefix("refs/heads/"),
        "repo_root": Path(task.repo_root) if task.repo_root else worktree,
        "expected": None, "path": None, "sidecar": None, "baseline": None, "failure": None,
    }
    expected = (task.project, task.task_id, int(attempt_id), state["branch"])
    state["expected"] = expected
    try:
        path: Path | None = ref_snapshot_path(worktree, task.task_id)
    except ValueError:
        path = None
    if path is not None and (path.exists() or path.is_symlink()):
        state["path"] = path
        try:
            snapshot = load_ref_snapshot(path)
        except WorktreeError as error:
            state["failure"] = ("Ref snapshot is unreadable or invalid (fail closed).", str(error))
            return state
        failure = _ref_snapshot_problem(snapshot, expected)
        if failure is not None:
            state["failure"] = failure
            return state
        state["sidecar"] = snapshot
        state["baseline"] = dict(snapshot["refs"]) if baseline_refs is None else dict(baseline_refs)
        return state
    if baseline_refs is None:
        return None
    state["baseline"] = dict(baseline_refs)
    return state


def _ref_snapshot_problem(snapshot: Mapping[str, Any], expected: tuple) -> tuple[str, str] | None:
    identity = (snapshot["project"], snapshot["task_id"], snapshot["attempt_id"], snapshot["packet_branch"])
    if identity != expected:
        return ("Ref snapshot belongs to another task, attempt, or branch (fail closed).",
                f"snapshot={identity} task={expected}")
    if snapshot["violated"]:
        # Permanent for this attempt, even if the ref was later moved back.
        return ("A worker turn moved non-packet local Git ref(s) (recorded; fail closed).",
                "\n".join(snapshot["violations"]))
    return None


def _ref_snapshot_finish(state: dict[str, Any]) -> CheckResult:
    """AFTER acceptance and lint: the sidecar must still be there and unchanged, and refs must match."""
    from .worktree import WorktreeError, check_non_packet_refs_unchanged, load_ref_snapshot

    def result(passed: bool, summary: str, detail: str = "") -> CheckResult:
        return CheckResult(
            name="ref_snapshot", passed=passed, command="git for-each-ref",
            exit_code=0 if passed else 1, duration_sec=time.perf_counter() - state["started"],
            summary=summary, output_excerpt=_excerpt(detail),
        )

    if state["failure"] is not None:
        return result(False, *state["failure"])
    path = state["path"]
    if path is not None:
        if not (path.exists() or path.is_symlink()):
            return result(False, "Ref snapshot disappeared during verification (fail closed).", str(path))
        try:
            again = load_ref_snapshot(path)
        except WorktreeError as error:
            return result(False, "Ref snapshot became unreadable during verification (fail closed).", str(error))
        failure = _ref_snapshot_problem(again, state["expected"])
        if failure is not None:
            return result(False, *failure)
        if dict(again["refs"]) != dict(state["sidecar"]["refs"]):
            return result(False, "Ref snapshot changed during verification (fail closed).", str(path))
    try:
        ok, violations = check_non_packet_refs_unchanged(state["repo_root"], state["branch"], state["baseline"])
    except WorktreeError as error:
        return result(False, "Cannot read local Git refs (fail closed).", str(error))
    if ok:
        return result(True, "Only the packet branch moved; other local refs are unchanged.")
    return result(
        False, f"{len(violations)} non-packet local Git ref(s) modified.", "\n".join(violations),
    )


def run_verification(
    task: ManagedTask, *, lint_cmd: str | None = None, allow_dirty: bool = False,
    base_override: str | None = None,
    timeout_sec: float = 120.0, runner: CommandRunner = subprocess.run,
    now_iso: str | None = None,
    allow_test_deletion: bool = False,
    fast_acceptance_cmd: str | None = None,
    include_patch_id: bool = True,
    log_dir: Path | None = None,
    wall_clock: Callable[[], float] = time.time,
    mono_clock: Callable[[], float] = time.monotonic,
    sleep_drift_threshold_sec: float | None = None,
    use_verify_slot: bool = True,
    verify_slot_timeout_sec: float | None = None,
    load_threshold: float | None = None,
    scaled_workers: int | None = None,
    scope_mode: str | None = None,
    hard_wall_paths: Sequence[str] | None = None,
    require_acceptance: bool = False,
    allow_no_acceptance: bool = False,
    allow_zero_tests: bool = False,
    default_acceptance_cmd: str | None = None,
    scope_exception: str | Path | None = None,
    attempt_id: int | None = None,
    contract_fingerprint: str | None = None,
    contract_policy: Any = None,
    baseline_refs: Mapping[str, str] | None = None,
) -> VerificationReport:
    """Check the committed task diff and fail if any required check fails.

    Check logs go to ``log_dir`` when given (created on demand); otherwise beside the worktree.
    ``attempt_id`` and ``contract_fingerprint`` bind the report to the contract captured
    before the run; relaxed flags are recorded so admission can refuse a weaker run.
    ``baseline_refs`` (or the launch ref snapshot beside the worktree) adds a ``ref_snapshot``
    check that fails when any non-packet local Git ref was added, deleted, or moved.
    """
    started = time.perf_counter()
    bound_attempt = int(attempt_id if attempt_id is not None else (getattr(task, "attempt_id", 1) or 1))
    scope_mode, hard_wall_paths = _resolve_project_scope(task.project, scope_mode, hard_wall_paths)
    if not task.worktree:
        raise VerificationError("Task has no worktree")
    worktree = Path(task.worktree)
    if not worktree.is_dir():
        raise VerificationError("Task worktree does not exist or is not a directory")
    base_sha, head_sha = resolve_task_diff_range(
        worktree, base_ref=task.base_ref, base_sha=task.base_sha, override_base=base_override
    )
    checks: list[CheckResult] = []

    check_started = time.perf_counter()
    status = _git(worktree, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all",
                  "--ignore-submodules=none")
    clean = allow_dirty or not status.strip()
    checks.append(CheckResult(
        name="clean_worktree", passed=clean, command="git status --porcelain",
        exit_code=0 if clean else 1, duration_sec=time.perf_counter() - check_started,
        summary=("Uncommitted changes are allowed." if allow_dirty else
                 "Worktree is clean." if clean else "Worktree has uncommitted changes."),
        output_excerpt=_excerpt(status),
    ))

    check_started = time.perf_counter()
    unified_diff = get_unified_diff(worktree, base_sha, head_sha)
    findings = scan_diff_for_secrets(unified_diff)
    checks.append(CheckResult(
        name="secret_scan", passed=not findings, command=None,
        exit_code=1 if findings else 0, duration_sec=time.perf_counter() - check_started,
        summary=f"{len(findings)} secret finding(s) in added lines.",
        output_excerpt=_excerpt("\n".join(
            f"{finding.path}:{finding.line_number}: {finding.rule}: {finding.redacted_snippet}"
            for finding in findings
        )),
    ))

    check_started = time.perf_counter()
    changed_files = get_changed_files(worktree, base_sha, head_sha)
    violations = check_scope_boundary(
        changed_files, task.allowed_paths, scope_mode=scope_mode, hard_wall_paths=hard_wall_paths,
    )
    exception_error: str | None = None
    exception_meta: dict[str, Any] | None = None
    loaded_exception: ScopeException | None = None
    if scope_exception is not None:
        try:
            loaded_exception = load_scope_exception(
                scope_exception, project=task.project, task_id=task.task_id,
                head_sha=head_sha, worktree=worktree,
            )
        except ScopeExceptionError as error:
            exception_error = str(error)
            exception_meta = {"path": str(scope_exception), "valid": False, "error": exception_error}
    if loaded_exception is not None:
        remaining = check_scope_boundary(
            changed_files, task.allowed_paths, scope_mode=scope_mode,
            hard_wall_paths=hard_wall_paths, excepted_paths=loaded_exception.paths,
        )
        applied = sorted(set(violations) - set(remaining))
        exception_meta = {**loaded_exception.to_dict(), "valid": True, "applied_paths": applied}
        violations = remaining
    base_summary = (f"{len(violations)} file(s) touch a hard wall." if scope_mode == "denylist"
                    else f"{len(violations)} file(s) outside allowed paths.")
    if exception_error is not None:
        summary = f"Scope exception rejected (fail closed): {exception_error}"
        excerpt_lines = [summary, *violations]
    elif exception_meta is not None:
        summary = (f"{base_summary} {len(exception_meta['applied_paths'])} path(s) excepted by "
                   f"SHA-pinned scope exception (file={exception_meta['path']}, "
                   f"sha256={exception_meta['sha256']}, paths={exception_meta['paths']}, "
                   f"reason={exception_meta['reason']!r}, approved_by={exception_meta['approved_by']}, "
                   f"reference={exception_meta['reference']}).")
        excerpt_lines = [*violations]
    else:
        summary, excerpt_lines = base_summary, [*violations]
    scope_ok = not violations and exception_error is None
    checks.append(CheckResult(
        name="scope_boundary", passed=scope_ok, command=None,
        exit_code=0 if scope_ok else 1, duration_sec=time.perf_counter() - check_started,
        summary=summary, output_excerpt=_excerpt("\n".join(excerpt_lines)),
    ))

    check_started = time.perf_counter()
    test_integrity_violations = check_test_integrity(unified_diff)
    if test_integrity_violations and not allow_test_deletion:
        checks.append(CheckResult(
            name="test_integrity", passed=False, command=None,
            exit_code=1, duration_sec=time.perf_counter() - check_started,
            summary=f"{len(test_integrity_violations)} test integrity violation(s).",
            output_excerpt=_excerpt("\n".join(test_integrity_violations)),
        ))
    elif allow_test_deletion:
        checks.append(CheckResult(
            name="test_integrity", passed=True, command=None,
            exit_code=0, duration_sec=time.perf_counter() - check_started,
            summary="Test deletion explicitly overridden.",
            output_excerpt=_excerpt("\n".join(test_integrity_violations)),
        ))

    ref_state = _ref_snapshot_prepare(task, worktree, bound_attempt, baseline_refs)

    effective_acceptance = (
        fast_acceptance_cmd
        if (fast_acceptance_cmd and fast_acceptance_cmd.strip())
        else (task.acceptance_cmd or "").strip() or (
            None if allow_no_acceptance else default_acceptance_cmd
        )
    )
    task_repo_key = task.repo_root or task.project
    task_port_offset = (
        compute_port_offset(task.project, task.task_id)
        if is_port_offset_enabled()
        else None
    )
    if effective_acceptance and effective_acceptance.strip():
        acc_log = _check_log_path(log_dir, worktree, task.task_id, "verify-acceptance")
        checks.append(run_shell_check(
            "acceptance", effective_acceptance, worktree,
            timeout_sec=timeout_sec, runner=runner, log_path=acc_log,
            repo_key=task_repo_key, port_offset=task_port_offset,
            verify_slot=(task_repo_key if use_verify_slot and task_repo_key else None),
            verify_slot_timeout_sec=verify_slot_timeout_sec,
            wall_clock=wall_clock, mono_clock=mono_clock,
            sleep_drift_threshold_sec=sleep_drift_threshold_sec, sleep_guard=True,
            load_threshold=load_threshold, scaled_workers=scaled_workers,
            allow_zero_tests=allow_zero_tests,
        ))
    elif require_acceptance and not allow_no_acceptance:
        checks.append(CheckResult(
            name="acceptance", passed=False, command=None, exit_code=1, duration_sec=0.0,
            summary="Acceptance command required; set --acceptance on the task, configure "
                    "a project acceptance_cmd, or pass --allow-no-acceptance if intentional.",
            output_excerpt="",
        ))
    if lint_cmd:
        lint_log = _check_log_path(log_dir, worktree, task.task_id, "verify-lint")
        checks.append(run_shell_check(
            "lint", lint_cmd, worktree, timeout_sec=timeout_sec, runner=runner, log_path=lint_log,
            repo_key=task_repo_key, port_offset=task_port_offset,
        ))
    # Checked after acceptance and lint (loaded before them), so refs those commands move, or a
    # snapshot they remove or corrupt, are caught too.
    if ref_state is not None:
        checks.append(_ref_snapshot_finish(ref_state))
    patch_id = compute_patch_id(worktree, base_sha, head_sha) if include_patch_id else None
    from .admission import flags_are_strict, relaxed_check_flags

    flags = relaxed_check_flags(
        allow_dirty=allow_dirty, allow_test_deletion=allow_test_deletion,
        fast_acceptance_cmd=fast_acceptance_cmd, allow_no_acceptance=allow_no_acceptance,
        allow_zero_tests=allow_zero_tests, base_override=base_override,
        scope_exception_sha256=(loaded_exception.sha256 if loaded_exception is not None else None),
    )
    return ScopedVerificationReport(
        project=task.project, task_id=task.task_id, base_sha=base_sha, head_sha=head_sha,
        passed=all(check.passed for check in checks), checks=tuple(checks),
        secret_findings=tuple(findings), scope_violations=tuple(violations),
        changed_files=tuple(changed_files), duration_sec=time.perf_counter() - started,
        created_at=(now_iso if now_iso is not None else
                    datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")),
        patch_id=patch_id, scope_exception=exception_meta,
        attempt_id=bound_attempt,
        contract_fingerprint=(
            contract_policy.fingerprint() if contract_policy is not None and contract_fingerprint is None
            else contract_fingerprint
        ),
        strict_checks=flags_are_strict(flags), relaxed_flags=flags,
        contract_policy=contract_policy.to_dict() if contract_policy is not None else None,
    )


def save_verification(
    connection: sqlite3.Connection, report: VerificationReport, *,
    attempt_id: int | None = None, contract_fingerprint: str | None = None,
    pending: bool = False,
) -> int:
    """Insert and commit a report using the shared verifications table.

    Identity defaults to what the report captured at its start. A report that carries no
    strictness record is stored as non-strict, so it can never satisfy admission. A gate
    saves with `pending=True` and publishes the row only after its receipt is written.
    """
    from .schema import ensure_admission_schema

    attempt = attempt_id if attempt_id is not None else getattr(report, "attempt_id", None)
    fingerprint = contract_fingerprint if contract_fingerprint is not None else getattr(
        report, "contract_fingerprint", None)
    strict = getattr(report, "strict_checks", None)
    flags = getattr(report, "relaxed_flags", None)
    with connection:
        ensure_admission_schema(connection)
        cursor = connection.execute(
            "INSERT INTO verifications "
            "(project, task_id, base_sha, head_sha, passed, checks_json, secret_count, "
            "scope_violation_count, changed_files_json, duration_sec, created_at, "
            "attempt_id, contract_fingerprint, strict_checks, relaxed_flags_json, pending, policy_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (report.project, report.task_id, report.base_sha, report.head_sha,
             int(report.passed), json.dumps([check.to_dict() for check in report.checks]),
             len(report.secret_findings), len(report.scope_violations),
             json.dumps(list(report.changed_files)), report.duration_sec, report.created_at,
             int(attempt) if attempt is not None else None, fingerprint,
             1 if strict is True else 0,
             json.dumps(flags, sort_keys=True) if flags is not None else None,
             1 if pending else 0,
             json.dumps(getattr(report, "contract_policy", None), sort_keys=True)
             if getattr(report, "contract_policy", None) is not None else None),
        )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def get_latest_verification(
    connection: sqlite3.Connection, project: str, task_id: str,
) -> dict[str, Any] | None:
    """Return the most recently inserted row for one task, if present."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(verifications)")}
    active = " AND COALESCE(superseded, 0) = 0" if "superseded" in columns else ""
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    rows = cursor.execute(
        "SELECT * FROM verifications WHERE project = ? AND task_id = ?"
        + active + " ORDER BY verification_id DESC", (project, task_id),
    ).fetchall()
    cut = _load_task_cuts(connection).get((project, task_id))
    cutoff = cut[0] if cut and cut[2] >= 2 else float("-inf")
    return next((dict(row) for row in rows if _parse_iso_ts(row["created_at"]) >= cutoff), None)
