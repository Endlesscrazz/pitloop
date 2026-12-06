"""Manage Git worktrees with explicit checks before removal."""

from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import shlex
import subprocess
from typing import Any

from .contracts import validate_task_id


class WorktreeError(RuntimeError):
    """A Git command failed or a lifecycle check refused the operation."""

    def __init__(self, command: Sequence[str], stderr: str) -> None:
        self.command = tuple(command)
        self.stderr = stderr.strip()
        super().__init__(f"{shlex.join(self.command)}: {self.stderr or 'command failed'}")


def _git(
    repo_root: Path, *arguments: str, allowed_codes: tuple[int, ...] = (0,),
) -> subprocess.CompletedProcess[str]:
    command = ["git", "-C", str(repo_root), *arguments]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False,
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
    branch: str | None = None, worktree_path: Path | None = None,
) -> tuple[Path, str, str]:
    validate_task_id(task_id)
    repo_root = resolve_repo_root(repo_root)
    base_sha = resolve_ref_sha(repo_root, base_ref)
    branch = f"ocx/{task_id}" if branch is None else branch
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
    return worktree_path, branch, base_sha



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
    return bool(_git(worktree_path, "status", "--porcelain").stdout.strip())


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


def check_worktree_removable(
    repo_root: Path,
    worktree_path: Path,
    *,
    branch: str | None = None,
    base_ref: str = "main",
    force: bool = False,
    strict_base_ref: bool = False,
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
    merged = True if not branch_exists else is_branch_merged(repo_root, branch, base_ref)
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
        "merge_target": base_ref,
        "remove_arguments": remove_arguments,
        "command": command,
    }


def remove_worktree(
    repo_root: Path, worktree_path: Path, *, branch: str | None = None,
    base_ref: str = "main", force: bool = False, delete_branch: bool = True,
    strict_base_ref: bool = False,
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
    if branch and branch.startswith("ocx/"):
        try:
            sidecar_name = validate_task_id(branch[4:])
        except ValueError:
            pass
    for suffix in (".ocx.json", ".prompt.md", ".receipt.json"):
        sidecar = worktree_path.parent / f"{sidecar_name}{suffix}"
        try:
            sidecar.unlink(missing_ok=True)
        except OSError as error:
            raise WorktreeError(command, f"Cannot remove sidecar {sidecar}: {error}") from error
    deleted_branch = False
    if delete_branch and branch_exists:
        _git(repo_root, "branch", "-D" if force else "-d", branch)
        deleted_branch = True
    _git(repo_root, "worktree", "prune")
    return {"removed_worktree": path_exists, "deleted_branch": deleted_branch, "branch": branch}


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
