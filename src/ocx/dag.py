from __future__ import annotations

from dataclasses import asdict, dataclass, field
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import posixpath
import shlex
import shutil
import string
import subprocess
import tempfile
from typing import Any

from .autofix import run_process_group_bounded
from .autonomy import record_autonomous_decision
from .worktree_provisioner import provision_worktree

_BASE_CHARS = frozenset(string.ascii_letters + string.digits + "/._-@+ ")


class DagValidationError(ValueError):
    pass


class MergeQueueError(RuntimeError):
    pass


@dataclass(frozen=True)
class DagTaskNode:
    task_id: str
    goal: str
    depends_on: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    tier: int = 2
    executor: str = "auto"
    acceptance_cmd: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WavePlan:
    wave_name: str
    repo_root: str
    base_ref: str
    layers: tuple[tuple[str, ...], ...]
    nodes: dict[str, DagTaskNode] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "wave_name": self.wave_name,
            "repo_root": self.repo_root,
            "base_ref": self.base_ref,
            "layers": [list(layer) for layer in self.layers],
            "nodes": {tid: node.to_dict() for tid, node in self.nodes.items()},
        }


def _tokenize_fnmatch(pattern: str) -> tuple[tuple[tuple[str, Any], ...], frozenset[str]]:
    tokens: list[tuple[str, Any]] = []
    extra_chars: set[str] = set()
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == chr(42):
            if not tokens or tokens[-1][0] != "star":
                tokens.append(("star", None))
            i += 1
        elif ch == chr(63):
            tokens.append(("any", None))
            i += 1
        elif ch == "[":
            j = i + 1
            neg = False
            if j < n and pattern[j] == "!":
                neg = True
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                tokens.append(("lit", "["))
                extra_chars.add("[")
                i += 1
            else:
                body = pattern[i + (2 if neg else 1):j]
                ranges: list[tuple[int, int]] = []
                singles: set[str] = set()
                k = 0
                while k < len(body):
                    if k + 2 < len(body) and body[k + 1] == "-":
                        lo, hi = ord(body[k]), ord(body[k + 2])
                        if lo <= hi:
                            ranges.append((lo, hi))
                            extra_chars.add(chr(lo))
                            extra_chars.add(chr(hi))
                        k += 3
                    else:
                        singles.add(body[k])
                        extra_chars.add(body[k])
                        k += 1
                tokens.append(("class", (neg, frozenset(singles), tuple(ranges))))
                i = j + 1
        else:
            tokens.append(("lit", ch))
            extra_chars.add(ch)
            i += 1
    return tuple(tokens), frozenset(extra_chars)


def _class_matches(spec: tuple[bool, frozenset[str], tuple[tuple[int, int], ...]], ch: str) -> bool:
    neg, singles, ranges = spec
    code = ord(ch)
    in_set = (ch in singles) or any(lo <= code <= hi for lo, hi in ranges)
    return (not in_set) if neg else in_set


def _token_matches_char(tok: tuple[str, Any], ch: str) -> bool:
    kind, val = tok
    if kind == "any":
        return True
    if kind == "lit":
        return ch == val
    if kind == "class":
        return _class_matches(val, ch)
    return False


def _fnmatch_patterns_intersect(pat_a: str, pat_b: str) -> bool:
    ta, extra_a = _tokenize_fnmatch(pat_a)
    tb, extra_b = _tokenize_fnmatch(pat_b)
    alphabet = tuple(_BASE_CHARS | extra_a | extra_b | {"\u03c9"})

    @lru_cache(maxsize=None)
    def dp(i: int, j: int) -> bool:
        if i == len(ta) and j == len(tb):
            return True
        if i < len(ta) and ta[i][0] == "star":
            if dp(i + 1, j):
                return True
        if j < len(tb) and tb[j][0] == "star":
            if dp(i, j + 1):
                return True
        if i == len(ta) or j == len(tb):
            return False

        ka = ta[i][0]
        kb = tb[j][0]
        if ka == "star" and kb == "star":
            return dp(i + 1, j + 1)
        if ka == "star":
            has_char = any(_token_matches_char(tb[j], ch) for ch in alphabet)
            return has_char and (dp(i, j + 1) or dp(i + 1, j + 1))
        if kb == "star":
            has_char = any(_token_matches_char(ta[i], ch) for ch in alphabet)
            return has_char and (dp(i + 1, j) or dp(i + 1, j + 1))

        if ka == "lit":
            ok = _token_matches_char(tb[j], ta[i][1])
        elif kb == "lit":
            ok = _token_matches_char(ta[i], tb[j][1])
        else:
            ok = any(_token_matches_char(ta[i], ch) and _token_matches_char(tb[j], ch) for ch in alphabet)
        return ok and dp(i + 1, j + 1)

    return dp(0, 0)


def _rule_to_verifier_patterns(raw_rule: str) -> tuple[str, ...]:
    star = chr(42)
    qmark = chr(63)
    cleaned = raw_rule.strip()
    if not cleaned:
        return (star,)
    norm = posixpath.normpath(cleaned)
    if norm in (".", "/", star, star + star):
        return (star,)
    if norm.startswith("../") or norm == "..":
        return (star,)
    stripped = norm.rstrip("/")
    return (norm, f"{stripped}/{qmark}{star}")


def _task_walls_overlap(paths_a: tuple[str, ...], paths_b: tuple[str, ...]) -> tuple[bool, str]:
    rules_a = [r for r in paths_a if r and r.strip()]
    rules_b = [r for r in paths_b if r and r.strip()]
    if not rules_a:
        return True, f"<unrestricted> vs {rules_b!r}"
    if not rules_b:
        return True, f"{rules_a!r} vs <unrestricted>"

    for ra in rules_a:
        pats_a = _rule_to_verifier_patterns(ra)
        for rb in rules_b:
            pats_b = _rule_to_verifier_patterns(rb)
            for ga in pats_a:
                for gb in pats_b:
                    if _fnmatch_patterns_intersect(ga, gb):
                        return True, f"{ra!r} vs {rb!r}"
    return False, ""


def load_wave_spec(spec_path: Path) -> tuple[str, str, str, list[DagTaskNode]]:
    raw = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise DagValidationError("Wave spec must be a JSON object")
    wave_name = str(raw.get("wave") or raw.get("name") or spec_path.stem).strip()
    repo_root = str(raw.get("repo") or raw.get("repo_root") or ".").strip()
    base_ref = str(raw.get("base") or "main").strip()
    raw_tasks = raw.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise DagValidationError("Wave spec must define a non-empty 'tasks' list")

    nodes: list[DagTaskNode] = []
    for item in raw_tasks:
        if not isinstance(item, dict) or not item.get("id"):
            raise DagValidationError("Each task in wave spec requires an 'id'")
        nodes.append(DagTaskNode(
            task_id=str(item["id"]).strip(),
            goal=str(item.get("goal") or item["id"]).strip(),
            depends_on=tuple(str(d).strip() for d in (item.get("depends_on") or ()) if str(d).strip()),
            allowed_paths=tuple(str(p).strip() for p in (item.get("allow") or item.get("allowed_paths") or ()) if str(p).strip()),
            tier=int(item.get("tier", 2)),
            executor=str(item.get("executor") or "auto"),
            acceptance_cmd=item.get("acceptance"),
        ))
    return wave_name, repo_root, base_ref, nodes


def build_wave_plan(
    wave_name: str,
    repo_root: str,
    base_ref: str,
    nodes: list[DagTaskNode],
) -> WavePlan:
    by_id: dict[str, DagTaskNode] = {}
    for node in nodes:
        if node.task_id in by_id:
            raise DagValidationError(f"Duplicate task ID in wave: {node.task_id}")
        by_id[node.task_id] = node

    in_degree: dict[str, int] = {tid: 0 for tid in by_id}
    dependents: dict[str, list[str]] = {tid: [] for tid in by_id}

    for tid, node in by_id.items():
        for dep in node.depends_on:
            if dep not in by_id:
                raise DagValidationError(f"Task {tid!r} depends on unknown task {dep!r}")
            if dep == tid:
                raise DagValidationError(f"Task {tid!r} cannot depend on itself")
            in_degree[tid] += 1
            dependents[dep].append(tid)

    layers: list[tuple[str, ...]] = []
    remaining = dict(in_degree)

    while remaining:
        ready = sorted(tid for tid, deg in remaining.items() if deg == 0)
        if not ready:
            cycle_ids = ", ".join(sorted(remaining))
            raise DagValidationError(f"Dependency cycle detected among tasks: {cycle_ids}")

        if len(ready) > 1:
            for idx, left_id in enumerate(ready):
                for right_id in ready[idx + 1:]:
                    overlaps, detail = _task_walls_overlap(
                        by_id[left_id].allowed_paths,
                        by_id[right_id].allowed_paths,
                    )
                    if overlaps:
                        raise DagValidationError(
                            f"Parallel tasks {left_id!r} and {right_id!r} have overlapping or unrestricted allowed_paths "
                            f"({detail}); add a depends_on edge or disjoint file walls."
                        )

        layers.append(tuple(ready))
        for tid in ready:
            del remaining[tid]
            for child in dependents[tid]:
                if child in remaining:
                    remaining[child] -= 1

    return WavePlan(
        wave_name=wave_name,
        repo_root=repo_root,
        base_ref=base_ref,
        layers=tuple(layers),
        nodes=by_id,
    )


@dataclass(frozen=True)
class WaveMergeReport:
    wave_branch: str
    base_sha: str
    final_sha: str
    merged_tasks: tuple[str, ...]
    skipped_already_merged: tuple[str, ...]
    worktree_path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=60.0)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "git command failed").strip()
        raise MergeQueueError(f"git {' '.join(args)} failed: {detail}")
    return res.stdout.strip()


def _write_checks_atomic(sidecar: Path, checks: list[tuple[str, str]]) -> None:
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=sidecar.parent,
            prefix=f".{sidecar.name}.", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump([[tid, cmd] for tid, cmd in checks], handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, sidecar)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _read_checks_strict(sidecar: Path, wave_branch: str) -> list[tuple[str, str]]:
    if not sidecar.is_file():
        raise MergeQueueError(
            f"Missing cumulative gate metadata {sidecar} for existing wave {wave_branch!r}; pass --reset to rebuild cleanly."
        )
    try:
        loaded = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MergeQueueError(
            f"Corrupted cumulative gate metadata {sidecar} for wave {wave_branch!r}: {exc}"
        ) from exc
    if not isinstance(loaded, list):
        raise MergeQueueError(f"Invalid cumulative gate metadata in {sidecar}: expected list")
    out: list[tuple[str, str]] = []
    for entry in loaded:
        if (
            not isinstance(entry, list)
            or len(entry) != 2
            or not isinstance(entry[0], str)
            or not isinstance(entry[1], str)
        ):
            raise MergeQueueError(f"Invalid gate entry in {sidecar}: {entry!r}")
        out.append((entry[0], entry[1]))
    return out


def _safe_contained_untracked_path(root: Path, rel_path: str) -> Path | None:
    if not rel_path or os.path.isabs(rel_path) or "\x00" in rel_path:
        return None
    norm = posixpath.normpath(rel_path)
    if norm in ("", ".") or norm == ".." or norm.startswith("../"):
        return None
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    # Ensure no intermediate parent directory is a symlink escaping root
    cur = root
    for parent_part in parts[:-1]:
        cur = cur / parent_part
        if cur.is_symlink():
            return None
    return cur / parts[-1]


def _restore_worktree_to_sha(queue_wt: Path, target_sha: str) -> None:
    subprocess.run(["git", "-C", str(queue_wt), "merge", "--abort"], capture_output=True)
    rt = subprocess.run(["git", "-C", str(queue_wt), "read-tree", "--reset", "-u", target_sha], capture_output=True, text=True)
    ur = subprocess.run(["git", "-C", str(queue_wt), "update-ref", "HEAD", target_sha], capture_output=True, text=True)
    if rt.returncode != 0 or ur.returncode != 0:
        raise MergeQueueError(f"Failed restoring integration worktree {queue_wt} to {target_sha[:12]}")

    status = subprocess.run(
        ["git", "-C", str(queue_wt), "status", "--porcelain", "-z", "--untracked-files=all"],
        capture_output=True, text=True,
    )
    if status.returncode == 0 and status.stdout:
        qmarks = chr(63) + chr(63) + " "
        for entry in status.stdout.split("\0"):
            if not entry.startswith(qmarks):
                continue
            rel = entry[3:-1] if entry.endswith("/") and len(entry) > 4 else entry[3:]
            target = _safe_contained_untracked_path(queue_wt, rel)
            if target is None:
                continue
            # Check is_symlink() FIRST via lstat so we unlink the symlink itself, NEVER its target!
            if target.is_symlink():
                target.unlink(missing_ok=True)
            elif target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink(missing_ok=True)

    verify_clean = subprocess.run(
        ["git", "-C", str(queue_wt), "status", "--porcelain", "--untracked-files=all"],
        capture_output=True, text=True,
    )
    if verify_clean.returncode != 0 or verify_clean.stdout.strip():
        raise MergeQueueError(f"Integration worktree {queue_wt} could not be restored cleanly: {verify_clean.stdout.strip()}")


def _run_guarded_check(cmd: str, cwd: Path, timeout_sec: float = 180.0) -> subprocess.CompletedProcess[str]:
    return run_process_group_bounded(cmd, cwd=cwd, shell=True, timeout_sec=timeout_sec)


_DEFAULT_CHECK_RUNNER = _run_guarded_check


_FORBIDDEN_WAVE_SUFFIX_CHARS = frozenset(" ~^:?*[\\")


def validate_wave_branch(wave_branch: Any) -> str:
    """Return `wave_branch` when it is a safe ``wave/<suffix>`` name; raise MergeQueueError otherwise.

    The merge queue only ever integrates into a wave branch, never main, master, or any
    other branch, and checks this before any git or filesystem change.
    """
    if not isinstance(wave_branch, str) or not wave_branch:
        raise MergeQueueError(f"Refused merge target {wave_branch!r}: a wave/* branch is required")
    lowered = wave_branch.lower()
    if lowered in ("main", "master") or not wave_branch.startswith("wave/"):
        raise MergeQueueError(
            f"Refused merge target {wave_branch!r}: the merge queue only integrates into wave/* branches"
        )
    suffix = wave_branch[len("wave/"):]
    problems = []
    if not suffix.strip("/"):
        problems.append("empty suffix")
    if ".." in wave_branch or "//" in wave_branch or "@{" in wave_branch:
        problems.append("unsafe path sequence")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_WAVE_SUFFIX_CHARS for ch in wave_branch):
        problems.append("whitespace, control, or ref-special character")
    if suffix.startswith(("-", ".", "/")) or suffix.endswith(("/", ".", ".lock")):
        problems.append("invalid leading or trailing character")
    for part in suffix.split("/"):
        if part.startswith("."):
            problems.append("hidden path component")
        if part.endswith(".lock") or part.endswith("."):
            problems.append(f"invalid ref component {part!r}")
    if problems:
        raise MergeQueueError(f"Refused merge target {wave_branch!r}: {', '.join(problems)}")
    return wave_branch


def _admission_verdict(result: Any) -> tuple[bool, str]:
    if isinstance(result, tuple):
        return bool(result[0]), str(result[1] if len(result) > 1 else "")
    code = str(getattr(result, "code", "") or "")
    reason = str(getattr(result, "reason", "") or "")
    return bool(getattr(result, "admitted", False)), (f"[{code}] {reason}" if code else reason)


def run_wave_merge_queue(
    repo_root: Path,
    *,
    wave_branch: str,
    base_ref: str,
    task_candidates: list[tuple[str, str, str | None]],
    reset: bool = False,
    check_runner: Any = _run_guarded_check,
    conn: Any | None = None,
    project: str | None = None,
    admission_fn: Any | None = None,
    check_timeout_sec: float = 180.0,
) -> WaveMergeReport:
    """Merge candidates one by one into a wave/* branch, rolling back any that fail checks.

    ``admission_fn(task_id, candidate_sha)`` is mandatory for any non-empty queue. It
    re-runs the admission gate right before each ``git merge``; a refusal stops the queue
    before that candidate touches the wave branch. It returns an AdmissionDecision-like
    object or an ``(admitted, reason)`` tuple.
    """
    # Everything below up to the first mkdir is read-only: refuse before any mutation.
    validate_wave_branch(wave_branch)
    if (
        isinstance(check_timeout_sec, bool)
        or not isinstance(check_timeout_sec, (int, float))
        or not math.isfinite(check_timeout_sec)
        or check_timeout_sec <= 0
    ):
        raise MergeQueueError(
            f"Refused check_timeout_sec={check_timeout_sec!r}: must be a finite number greater than zero"
        )
    if task_candidates and admission_fn is None:
        raise MergeQueueError(
            "Refused merge queue without admission authority: every candidate must pass the "
            "shared admission gate right before it is merged"
        )
    repo = Path(repo_root).resolve()
    ref_check = subprocess.run(
        ["git", "-C", str(repo), "check-ref-format", "--branch", wave_branch],
        capture_output=True, text=True,
    )
    if ref_check.returncode != 0 or ref_check.stdout.strip() != wave_branch:
        raise MergeQueueError(f"Refused merge target {wave_branch!r}: git rejects it as a branch name")
    base_sha = _git(repo, "rev-parse", "--verify", f"{base_ref}^{{commit}}")
    safe_slug = wave_branch.replace("/", "-")
    queue_wt = repo / ".claude" / "worktrees" / f"_queue-{safe_slug}"
    checks_sidecar = queue_wt.parent / f"_queue-{safe_slug}.checks.json"
    if queue_wt.exists() or queue_wt.is_symlink():
        owner = subprocess.run(
            ["git", "-C", str(queue_wt), "symbolic-ref", "--quiet", "--short", "HEAD"],
            capture_output=True, text=True,
        )
        top = subprocess.run(
            ["git", "-C", str(queue_wt), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
        )
        is_own_worktree = (
            not queue_wt.is_symlink() and top.returncode == 0
            and Path(top.stdout.strip()).resolve() == queue_wt.resolve()
        )
        if not is_own_worktree or owner.stdout.strip() != wave_branch:
            raise MergeQueueError(
                f"Refused merge target {wave_branch!r}: integration worktree {queue_wt} belongs to "
                f"{owner.stdout.strip() or 'something else'!r} (slug collision); it was left untouched"
            )
    queue_wt.parent.mkdir(parents=True, exist_ok=True)

    branch_exists = subprocess.run(
        ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{wave_branch}"],
        capture_output=True,
    ).returncode == 0

    if reset:
        if queue_wt.exists():
            _git(repo, "worktree", "remove", "--force", str(queue_wt))
        _git(repo, "worktree", "add", "-B", wave_branch, str(queue_wt), base_sha)
        accumulated_checks: list[tuple[str, str]] = []
        _write_checks_atomic(checks_sidecar, accumulated_checks)
    elif queue_wt.exists():
        dirty = _git(queue_wt, "status", "--porcelain", "--untracked-files=all")
        if dirty:
            raise MergeQueueError(
                f"Integration worktree {queue_wt} has uncommitted changes; inspect/clean it or pass --reset."
            )
        cur_branch = subprocess.run(
            ["git", "-C", str(queue_wt), "symbolic-ref", "--quiet", "--short", "HEAD"],
            capture_output=True, text=True,
        ).stdout.strip()
        if cur_branch != wave_branch:
            raise MergeQueueError(
                f"Integration worktree {queue_wt} is on {cur_branch!r}, expected {wave_branch!r}."
            )
        head_now = _git(queue_wt, "rev-parse", "HEAD")
        accumulated_checks = [] if head_now == base_sha and not checks_sidecar.exists() else _read_checks_strict(checks_sidecar, wave_branch)
    elif branch_exists:
        _git(repo, "worktree", "add", str(queue_wt), wave_branch)
        head_now = _git(queue_wt, "rev-parse", "HEAD")
        accumulated_checks = [] if head_now == base_sha and not checks_sidecar.exists() else _read_checks_strict(checks_sidecar, wave_branch)
    else:
        _git(repo, "worktree", "add", "-b", wave_branch, str(queue_wt), base_sha)
        accumulated_checks = []
        _write_checks_atomic(checks_sidecar, accumulated_checks)

    provision_worktree(repo, queue_wt, f"_queue-{safe_slug}", allocate_ports=False)

    merged_ids: list[str] = []
    skipped_ids: list[str] = []

    for task_id, candidate_ref_or_sha, acceptance_cmd in task_candidates:
        cand_sha = _git(repo, "rev-parse", "--verify", f"{candidate_ref_or_sha}^{{commit}}")
        already_in = subprocess.run(
            ["git", "-C", str(queue_wt), "merge-base", "--is-ancestor", cand_sha, "HEAD"],
            capture_output=True,
        ).returncode == 0
        if already_in:
            skipped_ids.append(task_id)
            if acceptance_cmd and acceptance_cmd.strip():
                pair = (task_id, acceptance_cmd.strip())
                if pair not in accumulated_checks:
                    accumulated_checks.append(pair)
                    _write_checks_atomic(checks_sidecar, accumulated_checks)
            continue

        if admission_fn is not None:
            try:
                admitted, admit_reason = _admission_verdict(admission_fn(task_id, cand_sha))
            except Exception as exc:
                admitted, admit_reason = False, f"admission recheck failed: {type(exc).__name__}: {exc}"
            if not admitted:
                raise MergeQueueError(
                    f"Pre-integration admission refused {task_id!r} ({cand_sha[:12]}); it was not "
                    f"merged into {wave_branch}: {admit_reason}"
                )
        prev_sha = _git(queue_wt, "rev-parse", "HEAD")
        candidate_checks = list(accumulated_checks)
        if acceptance_cmd and acceptance_cmd.strip():
            pair = (task_id, acceptance_cmd.strip())
            if pair not in candidate_checks:
                candidate_checks.append(pair)

        try:
            _git(queue_wt, "merge", "--no-ff", "-m", f"Merge {task_id} ({cand_sha[:12]})", cand_sha)
            for owner_id, check_cmd in candidate_checks:
                if check_runner is _DEFAULT_CHECK_RUNNER:
                    # Resolve through the module global so the timeout reaches the guarded runner.
                    check = _run_guarded_check(check_cmd, queue_wt, timeout_sec=float(check_timeout_sec))
                else:
                    check = check_runner(check_cmd, queue_wt)
                if check.returncode != 0:
                    excerpt = ((check.stdout or "") + "\n" + (check.stderr or "")).strip()[-600:]
                    raise MergeQueueError(
                        f"Post-merge check for {owner_id!r} failed after merging {task_id!r} ({cand_sha[:8]}); "
                        f"rolling wave back to {prev_sha[:8]}:\n{excerpt}"
                    )
                dirty_after = _git(queue_wt, "status", "--porcelain", "--untracked-files=all")
                if dirty_after:
                    _restore_worktree_to_sha(queue_wt, _git(queue_wt, "rev-parse", "HEAD"))
        except BaseException as exc:
            _restore_worktree_to_sha(queue_wt, prev_sha)
            if isinstance(exc, MergeQueueError):
                raise
            raise MergeQueueError(
                f"Failed integrating {task_id} ({cand_sha[:8]}) into {wave_branch}; rolled back to {prev_sha[:8]}: {exc}"
            ) from exc

        new_sha = _git(queue_wt, "rev-parse", "HEAD")
        accumulated_checks = candidate_checks
        _write_checks_atomic(checks_sidecar, accumulated_checks)
        merged_ids.append(task_id)
        if conn is not None:
            quoted_wt = shlex.quote(str(queue_wt))
            record_autonomous_decision(
                conn,
                actor="master-planner",
                tier="tier_b",
                category="wave_merge",
                project=project,
                task_id=task_id,
                summary=f"Merged {task_id} ({cand_sha[:8]}) into {wave_branch} at {new_sha[:8]}",
                undo_cmd=f"git -C {quoted_wt} revert -m 1 --no-edit {new_sha}",
            )

    final_sha = _git(queue_wt, "rev-parse", "HEAD")
    return WaveMergeReport(
        wave_branch=wave_branch,
        base_sha=base_sha,
        final_sha=final_sha,
        merged_tasks=tuple(merged_ids),
        skipped_already_merged=tuple(skipped_ids),
        worktree_path=str(queue_wt),
    )
