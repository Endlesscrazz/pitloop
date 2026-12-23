"""Manage Git worktrees with explicit checks before removal."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
import contextlib
import fnmatch
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
from typing import Any

try:  # snapshot sidecar lock (POSIX); other hosts rely on the atomic replace alone
    import fcntl as _fcntl
except ImportError:  # pragma: no cover
    _fcntl = None

from .contracts import validate_task_id
from .worktree_provisioner import (
    load_worktree_config, provision_worktree, regenerate_lockfiles_if_needed,
)

__all__ = ["provision_worktree", "regenerate_lockfiles_if_needed"]


class WorktreeError(RuntimeError):
    """A Git command failed or a lifecycle check refused the operation."""

    def __init__(self, command: Sequence[str], stderr: str) -> None:
        self.command = tuple(command)
        self.stderr = stderr.strip()
        super().__init__(f"{shlex.join(self.command)}: {self.stderr or 'command failed'}")


def _git(
    repo_root: Path, *arguments: str, allowed_codes: tuple[int, ...] = (0,),
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    command = ["git", "-C", str(repo_root), *arguments]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, env=None if env is None else dict(env),
        )
    except OSError as error:
        raise WorktreeError(command, str(error)) from error
    if result.returncode not in allowed_codes:
        raise WorktreeError(command, result.stderr or result.stdout)
    return result


def resolve_repo_root(path: Path) -> Path:
    return Path(_git(path, "rev-parse", "--show-toplevel").stdout.strip())


def resolve_ref_sha(repo_root: Path, ref: str = "HEAD") -> str:
    return _git(
        repo_root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"
    ).stdout.strip()


def default_worktree_path(repo_root: Path, task_id: str) -> Path:
    validate_task_id(task_id)
    return Path(repo_root) / ".claude" / "worktrees" / task_id


def _validate_branch(repo_root: Path, branch: str) -> None:
    if not isinstance(branch, str) or not branch or branch.startswith("-"):
        raise WorktreeError(["git", "check-ref-format", str(branch)], "Invalid branch name")
    _git(repo_root, "check-ref-format", f"refs/heads/{branch}")


def _branch_exists(repo_root: Path, branch: str) -> bool:
    return _git(
        repo_root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}",
        allowed_codes=(0, 1),
    ).returncode == 0


def create_worktree(
    repo_root: Path, task_id: str, *, base_ref: str = "HEAD",
    branch: str | None = None, worktree_path: Path | None = None, provision: bool = True,
) -> tuple[Path, str, str]:
    validate_task_id(task_id)
    repo_root = resolve_repo_root(repo_root)
    # Load (and validate) worktree.toml first so a bad config fails before any worktree exists.
    provision_config = load_worktree_config(repo_root) if provision else None
    base_sha = resolve_ref_sha(repo_root, base_ref)
    branch = f"pitloop/{task_id}" if branch is None else branch
    _validate_branch(repo_root, branch)
    worktree_path = (
        default_worktree_path(repo_root, task_id)
        if worktree_path is None else Path(os.path.abspath(worktree_path))
    )
    command = ["git", "-C", str(repo_root), "worktree", "add", "-b", branch,
               str(worktree_path), base_sha]
    if worktree_path.exists() or worktree_path.is_symlink():
        raise WorktreeError(command, f"Worktree path already exists: {worktree_path}")
    if _branch_exists(repo_root, branch):
        raise WorktreeError(command, f"Branch already exists: {branch}")
    try:
        worktree_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise WorktreeError(command, str(error)) from error
    _git(repo_root, "worktree", "add", "-b", branch, str(worktree_path), base_sha)
    if provision_config is not None:
        try:
            provision_worktree(repo_root, worktree_path, task_id, config=provision_config)
        except BaseException as error:
            _rollback_created_worktree(repo_root, worktree_path, branch, error)
            raise
    return worktree_path, branch, base_sha


def _rollback_created_worktree(
    repo_root: Path, worktree_path: Path, branch: str, cause: BaseException,
) -> None:
    """Undo a worktree and branch this call just created; never raises.

    The caller checked that neither existed before, so both are ours to remove. Cleanup
    failures are attached to the original error as notes.
    """
    try:
        _git(repo_root, "worktree", "remove", "--force", str(worktree_path))
    except WorktreeError as error:
        cause.add_note(f"rollback: {error}")
        try:  # rmtree unlinks symlinks without following them
            shutil.rmtree(worktree_path)
        except OSError as remove_error:
            cause.add_note(f"rollback: cannot delete {worktree_path}: {remove_error}")
    try:
        _git(repo_root, "worktree", "prune")
        _git(repo_root, "branch", "-D", branch)
    except WorktreeError as error:
        cause.add_note(f"rollback: {error}")


def provision_existing_worktree(
    repo_root: Path, worktree_path: Path, task_id: str,
) -> dict[str, Any]:
    """Provision an existing worktree from worktree.toml and return the receipt."""
    validate_task_id(task_id)
    return provision_worktree(
        resolve_repo_root(repo_root), Path(os.path.abspath(worktree_path)), task_id,
    )



def adopt_worktree(
    repo_root: Path,
    task_id: str,
    *,
    base_ref: str = "HEAD",
    worktree_path: Path | None = None,
) -> tuple[Path, str, str]:
    """Attach an existing git worktree without recreating or colliding on disk."""
    validate_task_id(task_id)
    repo_root = resolve_repo_root(repo_root)
    target = (
        default_worktree_path(repo_root, task_id)
        if worktree_path is None
        else Path(os.path.abspath(worktree_path))
    )
    command = ["git", "-C", str(target), "rev-parse", "--is-inside-work-tree"]
    if not target.is_dir():
        raise WorktreeError(command, f"Worktree path does not exist for --adopt: {target}")
    inside = _git(target, "rev-parse", "--is-inside-work-tree")
    if inside.stdout.strip() != "true":
        raise WorktreeError(command, f"Not a git worktree: {target}")

    sym = _git(target, "symbolic-ref", "--quiet", "--short", "HEAD", allowed_codes=(0, 1))
    if sym.returncode == 0 and sym.stdout.strip():
        branch = sym.stdout.strip()
    else:
        head_sha = resolve_ref_sha(target, "HEAD")
        branch = f"detached-{head_sha[:8]}"

    mb = _git(target, "merge-base", base_ref, "HEAD", allowed_codes=(0, 1, 128))
    if mb.returncode == 0 and mb.stdout.strip():
        base_sha = mb.stdout.strip()
    else:
        base_sha = resolve_ref_sha(repo_root, base_ref)
    return target, branch, base_sha

def is_worktree_dirty(worktree_path: Path) -> bool:
    return bool(_git(worktree_path, "--no-optional-locks", "status", "--porcelain").stdout.strip())


def is_branch_merged(repo_root: Path, branch: str, base_ref: str = "main") -> bool:
    branch_sha = resolve_ref_sha(repo_root, branch)
    try:
        base_sha = resolve_ref_sha(repo_root, base_ref)
    except WorktreeError:
        base_sha = resolve_ref_sha(repo_root, "HEAD")
    return _git(
        repo_root, "merge-base", "--is-ancestor", branch_sha, base_sha,
        allowed_codes=(0, 1),
    ).returncode == 0


def is_branch_tree_merged(repo_root: Path, branch: str, base_ref: str = "main") -> bool:
    """True when ``branch``'s tree equals a commit already on ``base_ref`` since their merge base.

    Covers a superseded packet branch whose tree-equal re-cut merged cleanly. Fails closed (False) on
    unrelated histories, a tree that matches no commit in ``<merge_base>..<base>``, or any git error.
    """
    try:
        branch_sha = resolve_ref_sha(repo_root, branch)
        try:
            base_sha = resolve_ref_sha(repo_root, base_ref)
        except WorktreeError:
            base_sha = resolve_ref_sha(repo_root, "HEAD")
        base_result = _git(repo_root, "merge-base", branch_sha, base_sha, allowed_codes=(0, 1))
        merge_base = base_result.stdout.strip()
        if base_result.returncode != 0 or not merge_base:
            return False
        if merge_base == branch_sha:
            return True  # plain ancestor: already merged
        branch_tree = _git(repo_root, "rev-parse", "--verify", f"{branch_sha}^{{tree}}").stdout.strip()
        if not branch_tree:
            return False
        listing = _git(repo_root, "rev-list", "--format=%T", f"{merge_base}..{base_sha}").stdout
        # `rev-list --format=%T` prints "commit <sha>" then the tree line for each commit.
        trees = {line.strip() for line in listing.splitlines() if line.strip() and not line.startswith("commit ")}
        return branch_tree in trees
    except WorktreeError:
        return False


def _commit_ref_exists(repo_root: Path, ref: str) -> bool:
    """Check a fully qualified ref so a local branch named like a remote ref cannot shadow it."""
    return _git(
        repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", allowed_codes=(0, 1, 128),
    ).returncode == 0


def resolve_remote_default_refs(repo_root: Path, base_ref: str | None = None) -> list[str]:
    """List fetched ``origin/*`` refs that stand for the default branch. No network calls."""
    repo_root = resolve_repo_root(repo_root)
    candidates: list[str] = []
    name = (base_ref or "").strip().removeprefix("refs/heads/")
    if name and name.upper() != "HEAD" and not name.startswith("origin/") and not re.fullmatch(r"[0-9a-fA-F]{7,64}", name):
        candidates.append(f"origin/{name}")
    head = _git(repo_root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", allowed_codes=(0, 1, 128))
    if head.returncode == 0 and head.stdout.strip():
        candidates.append(head.stdout.strip().removeprefix("refs/remotes/"))
    candidates.extend(("origin/main", "origin/master"))
    resolved: list[str] = []
    for ref in candidates:
        if ref not in resolved and _commit_ref_exists(repo_root, f"refs/remotes/{ref}"):
            resolved.append(ref)
    return resolved


def resolve_head_branch(repo_root: Path) -> str | None:
    """Full ref name of the checked-out branch, or None when HEAD is detached."""
    head = _git(repo_root, "symbolic-ref", "--quiet", "HEAD", allowed_codes=(0, 1))
    return head.stdout.strip() or None


def _fetched_default_containing(repo_root: Path, branch: str, base_ref: str) -> str | None:
    """First fetched origin default ref (``origin/*``) that has ``branch`` as an ancestor."""
    branch_sha = resolve_ref_sha(repo_root, branch)
    for ref in resolve_remote_default_refs(repo_root, base_ref):
        if _git(
            repo_root, "merge-base", "--is-ancestor", branch_sha, f"refs/remotes/{ref}",
            allowed_codes=(0, 1, 128),
        ).returncode == 0:
            return ref
    return None


def _merged_into_fetched_default(repo_root: Path, branch: str, base_ref: str) -> bool:
    """True when ``branch`` is an ancestor of a fetched origin default ref."""
    return _fetched_default_containing(repo_root, branch, base_ref) is not None


def resolve_branch_merge_proof(
    repo_root: Path, branch: str, base_ref: str, *,
    task_base_sha: str | None = None, strict_base_ref: bool = False,
) -> dict[str, Any] | None:
    """Prove that local ``branch`` is merged and name the exact destination; None when unproved.

    Checks ancestry in ``base_ref`` (or ``HEAD`` when it does not resolve), then the fetched origin
    default refs, then tree equality. ``strict_base_ref`` allows neither fallback ref.
    ``has_own_commits`` fails closed: without a recorded task base, a branch that never moved is
    indistinguishable from a merged one. A fast-forward merge still has its own commits.
    """
    if not _branch_exists(repo_root, branch):
        return None
    branch_sha = resolve_ref_sha(repo_root, branch)
    destination_ref = base_ref
    try:
        destination_sha = resolve_ref_sha(repo_root, base_ref)
    except WorktreeError:
        if strict_base_ref:
            return None
        destination_ref, destination_sha = "HEAD", resolve_ref_sha(repo_root, "HEAD")
    if is_branch_merged(repo_root, branch_sha, destination_sha):
        match_kind = "ancestor"
    elif not strict_base_ref and (remote_ref := _fetched_default_containing(repo_root, branch_sha, base_ref)):
        match_kind = "remote_default_ancestor"
        destination_ref = remote_ref
        destination_sha = resolve_ref_sha(repo_root, f"refs/remotes/{remote_ref}")
    elif is_branch_tree_merged(repo_root, branch_sha, destination_sha):
        match_kind = "tree_equal"
    else:
        return None
    try:
        # An amended contract can hold a short SHA or a ref name, so compare resolved commits.
        own_base_sha = resolve_ref_sha(repo_root, task_base_sha) if task_base_sha else None
    except WorktreeError:
        own_base_sha = None
    return {
        "destination_ref": destination_ref,
        "destination_sha": destination_sha,
        "branch_sha": branch_sha,
        "match_kind": match_kind,
        "has_own_commits": own_base_sha is not None and branch_sha != own_base_sha,
    }


def check_worktree_removable(
    repo_root: Path,
    worktree_path: Path,
    *,
    branch: str | None = None,
    base_ref: str = "main",
    force: bool = False,
    strict_base_ref: bool = False,
    task_base_sha: str | None = None,
) -> dict[str, Any]:
    repo_root = resolve_repo_root(repo_root)
    worktree_path = Path(os.path.abspath(worktree_path))
    if branch is not None:
        _validate_branch(repo_root, branch)
    branch_exists = branch is not None and _branch_exists(repo_root, branch)
    path_exists = worktree_path.exists() or worktree_path.is_symlink()
    remove_arguments = ["worktree", "remove"]
    if force:
        remove_arguments.append("--force")
    remove_arguments.append(str(worktree_path))
    command = ["git", "-C", str(repo_root), *remove_arguments]
    if strict_base_ref:
        resolve_ref_sha(repo_root, base_ref)
    dirty = path_exists and is_worktree_dirty(worktree_path)
    merge_proof = resolve_branch_merge_proof(
        repo_root, branch, base_ref, task_base_sha=task_base_sha, strict_base_ref=strict_base_ref,
    ) if branch_exists else None
    match_kind = merge_proof["match_kind"] if merge_proof else None
    merged = not branch_exists or merge_proof is not None
    if not force:
        if dirty:
            raise WorktreeError(command, "Worktree has uncommitted changes; use force to remove it")
        if branch_exists and not merged:
            raise WorktreeError(command, f"Branch {branch} is not merged into {base_ref}")
    return {
        "repo_root": repo_root,
        "worktree_path": worktree_path,
        "branch_exists": branch_exists,
        "path_exists": path_exists,
        "dirty": dirty,
        "merged": merged,
        "merged_via_remote": match_kind == "remote_default_ancestor",
        "merged_via_tree_match": match_kind == "tree_equal",
        "merge_proof": merge_proof,
        "merge_target": base_ref,
        "remove_arguments": remove_arguments,
        "command": command,
    }


def _branch_delete_flag(
    repo_root: Path, branch: str, base_ref: str, *, force: bool, strict_base_ref: bool,
    merged_via_remote: bool = False, merged_via_tree_match: bool = False,
) -> str:
    """Pick `git branch` delete mode: `-d` checks ancestry against HEAD, which is wrong for `--into <ref>`.

    When the caller targets a ref other than HEAD, re-prove ancestry against that ref and only then
    use `-D`. A branch that is not an ancestor of the target is never force-deleted here.
    """
    if force:
        return "-D"
    if merged_via_remote and not strict_base_ref and _merged_into_fetched_default(repo_root, branch, base_ref):
        return "-D"  # ancestry re-proved against the fetched origin default ref
    if merged_via_tree_match and is_branch_tree_merged(repo_root, branch, base_ref):
        return "-D"  # tree equality re-proved against base_ref (superseded re-cut)
    try:
        base_sha = resolve_ref_sha(repo_root, base_ref)
    except WorktreeError:
        return "-d"
    head_sha = resolve_ref_sha(repo_root, "HEAD")
    if not strict_base_ref and base_sha == head_sha:
        return "-d"
    if _git(
        repo_root, "merge-base", "--is-ancestor", resolve_ref_sha(repo_root, branch), base_sha,
        allowed_codes=(0, 1),
    ).returncode != 0:
        raise WorktreeError(
            ["git", "-C", str(repo_root), "branch", "-d", branch],
            f"Branch {branch} is not merged into {base_ref}",
        )
    return "-D"


def remove_worktree(
    repo_root: Path, worktree_path: Path, *, branch: str | None = None,
    base_ref: str = "main", force: bool = False, delete_branch: bool = True,
    strict_base_ref: bool = False, task_id: str | None = None,
) -> dict[str, Any]:
    checked = check_worktree_removable(
        repo_root,
        worktree_path,
        branch=branch,
        base_ref=base_ref,
        force=force,
        strict_base_ref=strict_base_ref,
    )
    repo_root = checked["repo_root"]
    worktree_path = checked["worktree_path"]
    branch_exists = checked["branch_exists"]
    path_exists = checked["path_exists"]
    remove_arguments = checked["remove_arguments"]
    command = checked["command"]
    if path_exists:
        _git(repo_root, *remove_arguments)
    sidecar_name = worktree_path.name
    if task_id is not None:
        sidecar_name = validate_task_id(task_id)
    elif branch:
        # New branches are pitloop/<task_id>; legacy live branches stay ocx/<task_id>.
        for prefix in ("pitloop/", "ocx/"):
            if branch.startswith(prefix):
                try:
                    sidecar_name = validate_task_id(branch[len(prefix):])
                except ValueError:
                    pass
                break
    for suffix in (".ocx.json", ".prompt.md", ".receipt.json", REF_SNAPSHOT_SUFFIX, REF_SNAPSHOT_SUFFIX + ".lock"):
        sidecar = worktree_path.parent / f"{sidecar_name}{suffix}"
        try:
            sidecar.unlink(missing_ok=True)
        except OSError as error:
            raise WorktreeError(command, f"Cannot remove sidecar {sidecar}: {error}") from error
    deleted_branch = False
    if delete_branch and branch_exists:
        flag = _branch_delete_flag(
            repo_root, branch, base_ref, force=force, strict_base_ref=strict_base_ref,
            merged_via_remote=bool(checked.get("merged_via_remote")),
            merged_via_tree_match=bool(checked.get("merged_via_tree_match")),
        )
        _git(repo_root, "branch", flag, branch)
        deleted_branch = True
    _git(repo_root, "worktree", "prune")
    return {"removed_worktree": path_exists, "deleted_branch": deleted_branch, "branch": branch}


DEFAULT_PROTECTED_REMOTE_PATTERNS = ("wave/*", "release/*", "stage/*", "integ/*")
ALWAYS_PROTECTED_BRANCHES = ("main", "master")
ACTIVE_TASK_STATES = frozenset({"running", "verifying", "reviewing"})


def _normalize_branch(branch: str) -> str:
    return branch.removeprefix("refs/heads/")


def remote_branch_protection(
    branch: str,
    protected_branches: Sequence[str] = (),
    protected_patterns: Sequence[str] = DEFAULT_PROTECTED_REMOTE_PATTERNS,
) -> str | None:
    """Return a refusal reason when a branch must never be deleted on the remote."""
    name = _normalize_branch(branch)
    protected = {*ALWAYS_PROTECTED_BRANCHES, *(_normalize_branch(item) for item in protected_branches)}
    if name in protected:
        return "protected_branch"
    if any(fnmatch.fnmatchcase(name, pattern) for pattern in protected_patterns):
        return "protected_pattern"
    return None


def resolve_remote_branch_sha(
    repo_root: Path, branch: str, remote: str = "origin",
) -> tuple[str | None, str]:
    """Resolve a remote branch tip; returns (sha or None, source).

    Source is "ls-remote" when the remote answered, "tracking-ref" when only the local
    remote-tracking ref was available, and "unavailable" when neither could answer.
    """
    ref = f"refs/heads/{_normalize_branch(branch)}"
    listing = _git(repo_root, "ls-remote", "--heads", remote, ref, allowed_codes=(0, 1, 2, 128))
    if listing.returncode == 0:
        for line in listing.stdout.splitlines():
            sha, _, name = line.partition("\t")
            if name.strip() == ref and sha.strip():
                return sha.strip(), "ls-remote"
        return None, "ls-remote"
    tracking = _git(
        repo_root, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{_normalize_branch(branch)}",
        allowed_codes=(0, 1),
    )
    if tracking.returncode == 0 and tracking.stdout.strip():
        return tracking.stdout.strip(), "tracking-ref"
    return None, "unavailable"


def check_remote_branch_deletable(
    repo_root: Path,
    branch: str,
    *,
    merge_target: str,
    protected_branches: Sequence[str] = (),
    protected_patterns: Sequence[str] = DEFAULT_PROTECTED_REMOTE_PATTERNS,
    remote: str = "origin",
) -> dict[str, Any]:
    """Decide whether a remote branch may be deleted. Never raises for a refusal.

    The result always carries ``deletable``, ``reason`` (None when deletable), ``remote_sha``
    and ``proof`` ("merged" or "tagged" when proven). Force never changes this verdict.
    """
    repo_root = resolve_repo_root(repo_root)
    result: dict[str, Any] = {
        "remote": remote, "branch": branch, "deletable": False, "reason": None,
        "remote_sha": None, "proof": None, "merge_target": merge_target,
    }
    protection = remote_branch_protection(branch, protected_branches, protected_patterns)
    if protection is not None:
        result["reason"] = protection
        return result
    _validate_branch(repo_root, branch)
    remote_sha, source = resolve_remote_branch_sha(repo_root, branch, remote)
    if remote_sha is None:
        result["reason"] = "remote_not_found" if source == "ls-remote" else "remote_unreachable"
        return result
    result["remote_sha"] = remote_sha
    present = _git(
        repo_root, "cat-file", "-e", f"{remote_sha}^{{commit}}", allowed_codes=(0, 1, 128),
    ).returncode == 0
    if not present:
        result["reason"] = "remote_sha_unverified"
        return result
    try:
        target_sha = resolve_ref_sha(repo_root, merge_target)
    except WorktreeError:
        target_sha = None
    if target_sha is not None and _git(
        repo_root, "merge-base", "--is-ancestor", remote_sha, target_sha, allowed_codes=(0, 1),
    ).returncode == 0:
        result.update(deletable=True, proof="merged")
        return result
    if _git(repo_root, "tag", "--points-at", remote_sha).stdout.strip():
        result.update(deletable=True, proof="tagged")
        return result
    result["reason"] = "no_merge_or_tag_proof"
    return result


def delete_remote_branch(
    repo_root: Path,
    branch: str,
    *,
    merge_target: str,
    protected_branches: Sequence[str] = (),
    protected_patterns: Sequence[str] = DEFAULT_PROTECTED_REMOTE_PATTERNS,
    remote: str = "origin",
    dry_run: bool = False,
    strict: bool = True,
) -> dict[str, Any]:
    """Delete one remote branch after strict proof.

    With ``strict`` any refusal other than a confirmed-absent branch (``remote_not_found``)
    raises WorktreeError, so an unreachable origin is an error; otherwise the refusal is
    reported as ``remote_skipped_reason``. The push is pinned to the
    verified SHA, so a branch that moved since the check is not deleted.
    """
    verdict = check_remote_branch_deletable(
        repo_root, branch, merge_target=merge_target, protected_branches=protected_branches,
        protected_patterns=protected_patterns, remote=remote,
    )
    report: dict[str, Any] = {
        "remote_branch_deleted": False, "remote_skipped_reason": None,
        "remote_sha": verdict["remote_sha"], "remote_proof": verdict["proof"],
        "remote_dry_run": dry_run,
    }
    if not verdict["deletable"]:
        report["remote_skipped_reason"] = verdict["reason"]
        if strict and verdict["reason"] != "remote_not_found":
            raise WorktreeError(
                ["git", "push", remote, "--delete", branch],
                f"Refusing to delete remote branch {branch}: {verdict['reason']}",
            )
        return report
    if dry_run:
        report["would_delete_remote"] = True
        return report
    name = _normalize_branch(branch)
    _git(
        repo_root, "push", f"--force-with-lease=refs/heads/{name}:{verdict['remote_sha']}",
        remote, "--delete", name,
    )
    report["remote_branch_deleted"] = True
    return report


def _ref_exists(repo_root: Path, ref: str) -> bool:
    return _git(
        repo_root, "show-ref", "--verify", "--quiet", ref, allowed_codes=(0, 1),
    ).returncode == 0


def inspect_task_branch(
    repo_root: Path, branch: str, worktree_path: Path, *, remote: str = "origin",
) -> dict[str, Any]:
    """Read-only facts about a task's branch and worktree for missing-branch detection."""
    name = _normalize_branch(branch)
    info: dict[str, Any] = {
        "local_branch_exists": False, "remote_branch_exists": False,
        "worktree_exists": Path(worktree_path).exists(), "worktree_dirty": False,
        "worktree_head_reachable": True, "inspect_error": None,
    }
    repo_root = Path(repo_root)
    if not repo_root.is_dir():
        info["inspect_error"] = "missing_repo"
        return info
    try:
        info["local_branch_exists"] = _ref_exists(repo_root, f"refs/heads/{name}")
        info["remote_branch_exists"] = _ref_exists(repo_root, f"refs/remotes/{remote}/{name}")
        if info["worktree_exists"]:
            info["worktree_dirty"] = is_worktree_dirty(Path(worktree_path))
            head = _git(Path(worktree_path), "rev-parse", "--verify", "HEAD").stdout.strip()
            info["worktree_head_reachable"] = bool(_git(
                repo_root, "for-each-ref", "--count=1", "--contains", head,
                "refs/heads", "refs/remotes", "refs/tags",
            ).stdout.strip())
    except WorktreeError:
        info["inspect_error"] = "git_inspect_failed"
    return info


def missing_branch_blockers(task_state: str, branch: str, info: dict[str, Any]) -> list[str]:
    """Reasons a row whose local branch is gone must NOT be pruned (empty means eligible)."""
    blockers: list[str] = []
    if info.get("inspect_error"):
        blockers.append(str(info["inspect_error"]))
    if info["remote_branch_exists"]:
        blockers.append("remote_branch_exists")
    if task_state in ACTIVE_TASK_STATES:
        blockers.append(f"active_state:{task_state}")
    if info["worktree_dirty"]:
        blockers.append("dirty_worktree")
    if branch.startswith("detached-"):
        blockers.append("detached_branch")
    if info["worktree_exists"] and not info["worktree_head_reachable"]:
        blockers.append("unreachable_worktree_head")
    return blockers


def remove_clean_worktree(repo_root: Path, worktree_path: Path) -> bool:
    """Remove a registered, clean worktree without force; returns whether one was removed."""
    worktree_path = Path(os.path.abspath(worktree_path))
    if not (worktree_path.exists() or worktree_path.is_symlink()):
        _git(repo_root, "worktree", "prune")
        return False
    _git(repo_root, "worktree", "remove", str(worktree_path))
    _git(repo_root, "worktree", "prune")
    return True


def list_worktrees(repo_root: Path) -> list[dict[str, str]]:
    """Read NUL-delimited porcelain so paths can contain spaces or newlines."""
    output = _git(repo_root, "worktree", "list", "--porcelain", "-z").stdout
    worktrees = []
    record: dict[str, str] = {}
    for field in output.split("\0"):
        if not field:
            if record:
                worktrees.append(record)
                record = {}
            continue
        key, _, value = field.partition(" ")
        record[key] = value
    if record:
        worktrees.append(record)
    return worktrees


# --- Sandboxed worktree Git writes -------------------------------------------------------

REF_SNAPSHOT_SUFFIX = ".refs-snapshot.json"
_REF_SNAPSHOT_VERSION = 1


GIT_LOCATION_OVERRIDES = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
})


def _git_location_free_env() -> dict[str, str]:
    """The current environment without Git location overrides, so Git reads the real repository."""
    return {name: value for name, value in os.environ.items() if name not in GIT_LOCATION_OVERRIDES}


_AZURE_CLI_HELPER = re.compile(r"\baz\b|azure-cli|az-credential", re.IGNORECASE)


def resolve_credential_helper_write_paths(
    worktree_path: Path | str, *, existing_dirs_only: bool = False,
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Return the single file a CLI-backed Git credential helper must rewrite inside a sandbox.

    Only an Azure CLI helper qualifies: on startup the Azure CLI rewrites `<config dir>/az.sess`
    when it is older than an hour, and fails without it. So when a configured
    `credential[.<url>].helper` invokes the Azure CLI and the config dir exists, this returns
    `(<config dir>/az.sess,)` and nothing else: never the config dir itself, `commands/`,
    `azureProfile.json`, or token caches. `existing_dirs_only` returns () because a single
    file is never opened as a directory. The config dir comes from AZURE_CONFIG_DIR in `env`
    (default: the process environment), else `~/.azure`.
    """
    if existing_dirs_only:
        return ()
    try:
        root = Path(worktree_path)
        if not root.is_dir():
            return ()
        result = subprocess.run(
            ["git", "-C", str(root), "config", "--get-regexp", r"^credential(\..+)?\.helper$"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=_git_location_free_env(), timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    if result.returncode != 0:
        return ()
    helpers = [line.partition(" ")[2] for line in result.stdout.splitlines()]
    if not any(_AZURE_CLI_HELPER.search(helper) for helper in helpers):
        return ()
    source = os.environ if env is None else env
    configured = (source.get("AZURE_CONFIG_DIR") or "").strip()
    try:
        home = Path(source["HOME"]) if source.get("HOME") else Path.home()
        azure_dir = Path(configured).expanduser() if configured else home / ".azure"
        if not azure_dir.is_dir():
            return ()
        return (str(azure_dir.resolve() / "az.sess"),)
    except (OSError, RuntimeError):
        return ()


def _rev_parse_path(worktree_path: Path, flag: str) -> Path | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(worktree_path), "rev-parse", flag],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=_git_location_free_env(), timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    if result.returncode != 0 or not value:
        return None
    path = Path(value)
    # Older Git prints --git-common-dir relative to the directory it ran in.
    return (path if path.is_absolute() else worktree_path / path).resolve()


def resolve_worktree_git_write_paths(
    worktree_path: Path | str, *, include_packed_refs_locks: bool = True,
    existing_dirs_only: bool = False,
) -> tuple[str, ...]:
    """Return the narrow Git paths a sandboxed worker needs to commit and push in a linked worktree.

    The paths come from Git at call time (`rev-parse --absolute-git-dir` and
    `--git-common-dir`); nothing is hard-coded. The list holds the worktree's own Git
    directory and the shared `objects`, `refs` and `logs` (plus the `packed-refs` files
    unless `existing_dirs_only`), plus the single `az.sess` file when an Azure CLI credential
    helper is configured (see `resolve_credential_helper_write_paths`). It never holds the common directory itself, its
    `config`, its `hooks`, or any sibling worktree's Git directory. A primary checkout
    (Git dir equals common dir), a missing path, or a non-Git path returns ().
    """
    try:
        root = Path(worktree_path)
        if not root.is_dir():
            return ()
        root = root.resolve()
    except OSError:
        return ()
    git_dir = _rev_parse_path(root, "--absolute-git-dir")
    common_dir = _rev_parse_path(root, "--git-common-dir")
    if git_dir is None or common_dir is None or git_dir == common_dir:
        return ()
    candidates = [git_dir, common_dir / "objects", common_dir / "refs", common_dir / "logs"]
    if include_packed_refs_locks and not existing_dirs_only:
        candidates.extend(
            common_dir / name for name in ("packed-refs", "packed-refs.lock", "packed-refs.new")
        )
        # A configured Azure CLI credential helper also needs its single session file.
        candidates.extend(Path(path) for path in resolve_credential_helper_write_paths(root))
    if existing_dirs_only:
        candidates = [path for path in candidates if path.is_dir()]
    forbidden = {common_dir, common_dir / "config", common_dir / "hooks", common_dir / "worktrees"}
    paths: list[str] = []
    for path in candidates:
        resolved = path.resolve()
        if resolved in forbidden or str(resolved) in paths:
            continue
        paths.append(str(resolved))
    return tuple(paths)


def is_git_repository(path: Path | str) -> bool:
    """True when `path` is inside a Git repository (Git location overrides ignored).

    False only when the path does not exist, or `git rev-parse --git-dir` exits 128 saying
    "not a git repository". Anything else (timeout, OSError, permission error, another exit)
    raises WorktreeError, so callers fail closed instead of treating the path as non-Git.
    """
    command = ["git", "-C", str(path), "rev-parse", "--git-dir"]
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as error:  # EIO, EACCES, ...: never read as "not a repository"
        raise WorktreeError(command, f"Cannot inspect the repository path: {error}") from error
    try:
        env = {**_git_location_free_env(), "LC_ALL": "C", "LANGUAGE": "C"}
        result = subprocess.run(command, capture_output=True, text=True, env=env, timeout=30, check=False)
    except subprocess.TimeoutExpired as error:
        raise WorktreeError(command, f"Timed out checking for a Git repository: {error}") from error
    except (OSError, subprocess.SubprocessError) as error:
        raise WorktreeError(command, f"Cannot check for a Git repository: {error}") from error
    if result.returncode == 0:
        return True
    if result.returncode == 128 and "not a git repository" in (result.stderr or "").lower():
        return False
    raise WorktreeError(command, result.stderr or result.stdout or f"exit {result.returncode}")


def _packet_ref(packet_branch: str) -> str:
    return f"refs/heads/{_normalize_branch(str(packet_branch))}"


def snapshot_non_packet_refs(repo_root: Path | str, packet_branch: str) -> dict[str, str]:
    """Every local ref and its object, except remote-tracking refs and the packet branch."""
    output = _git(
        Path(repo_root), "for-each-ref", "--format=%(refname)%09%(objectname)",
        env=_git_location_free_env(),
    ).stdout
    packet = _packet_ref(packet_branch)
    refs: dict[str, str] = {}
    for line in output.splitlines():
        name, _, sha = line.partition("\t")
        name, sha = name.strip(), sha.strip()
        if not name or name == packet or name.startswith("refs/remotes/"):
            continue
        refs[name] = sha
    return refs


SIBLING_PACKET_REF_PREFIXES = ("refs/heads/ocx/", "refs/heads/pitloop/", "refs/heads/session/")
WAVE_REF_PREFIX = "refs/heads/wave/"


def _is_ancestor_sha(repo_root: Path | str, ancestor: str, descendant: str) -> bool:
    """True only when git proves ``ancestor`` is an ancestor of ``descendant``; any error is False."""
    try:
        return _git(
            Path(repo_root), "merge-base", "--is-ancestor", ancestor, descendant,
            allowed_codes=(0, 1), env=_git_location_free_env(),
        ).returncode == 0
    except WorktreeError:
        return False


def _ref_change_tolerated(
    repo_root: Path | str, name: str, before: str | None, after: str | None,
) -> bool:
    """Fail-closed classification of one changed non-packet ref.

    Tolerated: sibling packet refs (``ocx/*``, ``pitloop/*``, ``session/*``) added or moved, never deleted;
    ``wave/*`` refs added or advanced along their own history, never deleted or rewritten.
    Everything else (main, master, tags, other branches, other namespaces) is a violation.
    """
    if name.startswith(SIBLING_PACKET_REF_PREFIXES):
        return after is not None
    if name.startswith(WAVE_REF_PREFIX):
        if after is None:
            return False
        if before is None:
            return True
        return _is_ancestor_sha(repo_root, before, after)
    return False


def check_non_packet_refs_unchanged(
    repo_root: Path | str, packet_branch: str, baseline_refs: Mapping[str, str],
) -> tuple[bool, list[str]]:
    """Compare current non-packet local refs with a baseline; list every disallowed ref change.

    Concurrent sibling packet refs and ancestor-preserving wave advances are tolerated
    (see ``_ref_change_tolerated``); all other additions, deletions and moves are violations.
    """
    current = snapshot_non_packet_refs(repo_root, packet_branch)
    baseline = dict(baseline_refs)
    if current == baseline:
        return True, []
    violations: list[str] = []
    for name in sorted(set(baseline) | set(current)):
        before, after = baseline.get(name), current.get(name)
        if before == after:
            continue
        if _ref_change_tolerated(repo_root, name, before, after):
            continue
        if before is None:
            violations.append(f"added {name}: (none) -> {after}")
        elif after is None:
            violations.append(f"deleted {name}: {before} -> (none)")
        else:
            violations.append(f"moved {name}: {before} -> {after}")
    return not violations, violations


def ref_snapshot_path(worktree_path: Path | str, task_id: str) -> Path:
    """The launch ref baseline lives beside (outside) the worktree so the worker cannot edit it."""
    validate_task_id(task_id)
    return Path(os.path.abspath(worktree_path)).parent / f"{task_id}{REF_SNAPSHOT_SUFFIX}"


_SNAPSHOT_LOCKS = threading.local()


@contextlib.contextmanager
def ref_snapshot_lock(snapshot_path: Path | str) -> Iterator[None]:
    """Exclusive lock on `<snapshot_path>.lock` for every snapshot read-modify-write.

    Re-entrant within one thread (an outer holder may call helpers that lock again). Where
    fcntl is unavailable (non-POSIX), it degrades to the atomic replace alone.
    """
    key = str(Path(os.path.abspath(snapshot_path)))
    held = getattr(_SNAPSHOT_LOCKS, "held", None)
    if held is None:
        held = _SNAPSHOT_LOCKS.held = {}
    if held.get(key):
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    lock_path = Path(key + ".lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+", encoding="utf-8")
    except OSError as error:
        raise WorktreeError(["ref-snapshot-lock", str(lock_path)], str(error)) from error
    try:
        if _fcntl is not None:
            _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX)
        held[key] = 1
        try:
            yield
        finally:
            held.pop(key, None)
            if _fcntl is not None:
                _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
    finally:
        handle.close()


def save_ref_snapshot(
    snapshot_path: Path, *, project: str, task_id: str, attempt_id: int,
    packet_branch: str, refs: Mapping[str, str], violated: bool = False,
    violations: Sequence[str] = (), checked_clean: bool = False,
) -> None:
    """Write the baseline atomically (temp file in the same directory, then os.replace).

    `violated` and `violations` record a synchronous turn that moved a non-packet ref; such a
    record is permanent for its attempt. `checked_clean` records a turn that ended with no
    violation. Holds the sidecar lock (see `ref_snapshot_lock`).
    """
    if violated and checked_clean:
        raise WorktreeError(["save_ref_snapshot", str(snapshot_path)], "A violated snapshot cannot be clean")
    with ref_snapshot_lock(snapshot_path):
        _write_ref_snapshot(
            Path(snapshot_path), project=project, task_id=task_id, attempt_id=attempt_id,
            packet_branch=packet_branch, refs=refs, violated=violated, violations=violations,
            checked_clean=checked_clean,
        )


def _write_ref_snapshot(
    snapshot_path: Path, *, project: str, task_id: str, attempt_id: int, packet_branch: str,
    refs: Mapping[str, str], violated: bool, violations: Sequence[str], checked_clean: bool,
) -> None:
    body = {
        "version": _REF_SNAPSHOT_VERSION,
        "project": str(project),
        "task_id": str(task_id),
        "attempt_id": int(attempt_id),
        "packet_branch": _normalize_branch(str(packet_branch)),
        "refs": {str(name): str(sha) for name, sha in sorted(refs.items())},
        "violated": bool(violated),
        "violations": [str(line) for line in violations],
        "checked_clean": bool(checked_clean),
    }
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=snapshot_path.parent,
            prefix=f".{snapshot_path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(body, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, snapshot_path)
        tmp_path = None
    except OSError as error:
        raise WorktreeError(["save_ref_snapshot", str(snapshot_path)], str(error)) from error
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def load_ref_snapshot(snapshot_path: Path) -> dict[str, Any]:
    """Read and validate a baseline; any unreadable or malformed file raises WorktreeError."""
    command = ["load_ref_snapshot", str(snapshot_path)]
    try:
        data = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise WorktreeError(command, f"Unreadable ref snapshot: {error}") from error
    if not isinstance(data, dict):
        raise WorktreeError(command, "Ref snapshot is not a JSON object")
    for key in ("project", "task_id", "packet_branch"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise WorktreeError(command, f"Ref snapshot field {key!r} is missing or invalid")
    attempt = data.get("attempt_id")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise WorktreeError(command, "Ref snapshot field 'attempt_id' is missing or invalid")
    refs = data.get("refs")
    if not isinstance(refs, dict) or not all(
        isinstance(name, str) and name.startswith("refs/") and isinstance(sha, str)
        and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha)
        for name, sha in refs.items()
    ):
        raise WorktreeError(command, "Ref snapshot field 'refs' is missing or invalid")
    violated = data.get("violated", False)
    checked_clean = data.get("checked_clean", False)
    violations = data.get("violations", [])
    if not isinstance(violated, bool) or not isinstance(checked_clean, bool):
        raise WorktreeError(command, "Ref snapshot fields 'violated' and 'checked_clean' must be booleans")
    if violated and checked_clean:
        raise WorktreeError(command, "Ref snapshot cannot be both violated and checked clean")
    if not isinstance(violations, list) or not all(isinstance(line, str) for line in violations):
        raise WorktreeError(command, "Ref snapshot field 'violations' is invalid")
    if violated and not violations:
        raise WorktreeError(command, "Violated ref snapshot lists no violations")
    return {
        **data, "refs": dict(refs), "violated": violated, "checked_clean": checked_clean,
        "violations": list(violations),
    }


def authorize_ref_update(
    snapshot_path: Path, ref_name: str, old_sha: str | None, new_sha: str | None,
) -> bool:
    """Record one orchestrator-made ref change (`old_sha -> new_sha`) in a launch baseline.

    Only Pitloop's own loop orchestration calls this, for the exact refs it moves. The
    baseline is changed only when it is readable, carries no recorded violation, does not
    belong to that ref's own packet branch, and still holds `old_sha` for the ref (None means
    absent); otherwise it stays as it is, so the change fails closed. `new_sha` None deletes.
    Returns whether the baseline was updated.
    """
    snapshot_path = Path(snapshot_path)
    if not (snapshot_path.exists() or snapshot_path.is_symlink()):
        return False
    with ref_snapshot_lock(snapshot_path):
        # Re-read inside the lock: a violation recorded meanwhile is never overwritten.
        try:
            snapshot = load_ref_snapshot(snapshot_path)
        except WorktreeError:
            return False
        if snapshot["violated"] or ref_name == _packet_ref(snapshot["packet_branch"]):
            return False
        refs = dict(snapshot["refs"])
        if refs.get(ref_name) != old_sha:
            return False
        if new_sha is None:
            refs.pop(ref_name, None)
        else:
            refs[ref_name] = new_sha
        _rewrite_ref_snapshot(snapshot_path, snapshot, refs=refs)
    return True


def _rewrite_ref_snapshot(snapshot_path: Path, snapshot: Mapping[str, Any], **changes: Any) -> None:
    fields = {
        "project": snapshot["project"], "task_id": snapshot["task_id"],
        "attempt_id": snapshot["attempt_id"], "packet_branch": snapshot["packet_branch"],
        "refs": snapshot["refs"], "violated": snapshot["violated"],
        "violations": snapshot["violations"], "checked_clean": snapshot["checked_clean"],
    }
    fields.update(changes)
    _write_ref_snapshot(snapshot_path, **fields)


def record_ref_snapshot_violation(snapshot_path: Path, violations: Sequence[str]) -> None:
    """Mark a baseline violated (permanent for its attempt); re-read under the lock."""
    if not violations:
        raise WorktreeError(["record_ref_snapshot_violation", str(snapshot_path)], "No violations given")
    with ref_snapshot_lock(snapshot_path):
        snapshot = load_ref_snapshot(snapshot_path)
        merged = list(snapshot["violations"]) + [line for line in violations if line not in snapshot["violations"]]
        _rewrite_ref_snapshot(Path(snapshot_path), snapshot, violated=True, violations=merged, checked_clean=False)


def mark_ref_snapshot_clean(snapshot_path: Path) -> bool:
    """Mark the last synchronous turn clean unless a violation is recorded; re-read under the lock."""
    with ref_snapshot_lock(snapshot_path):
        snapshot = load_ref_snapshot(snapshot_path)
        if snapshot["violated"]:
            return False
        _rewrite_ref_snapshot(Path(snapshot_path), snapshot, checked_clean=True)
    return True
