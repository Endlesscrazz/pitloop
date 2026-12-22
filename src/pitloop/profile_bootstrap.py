"""Portable profile bootstrap from a git source (`pitloop init --from <git-url>`).

Dry-run by default: the source is shallow-cloned into a throwaway temporary
directory and previewed with the profile manager, so neither `dest_dir` nor the
target home is touched. Apply mode clones (or fast-forwards) into `dest_dir` and
installs the profile through the profile manager, which owns SHA-256 backups,
fenced rule blocks, and the ownership manifest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from pitloop.profile_manager import (
    MANIFEST_REL_PATH,
    ProfileError,
    _load_manifest,
    _resolve_home,
    _resolve_link_target,
    _sha256_symlink_target,
    init_profile,
    profile_status,
    validate_profile_dir,
)

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

GIT_TIMEOUT_SECONDS = 300
_ALLOWED_URL_SCHEMES = ("https", "http", "ssh", "file")
_SCP_LIKE_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:(?!/)[^\s]+$")
_TRANSPORT_HELPER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*::")
# Env vars that would redirect git away from the directory we name explicitly.
_GIT_REDIRECT_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
)
# Defence in depth: never let a remote pick an arbitrary-command transport.
_GIT_SAFETY_ARGS = ("-c", "protocol.ext.allow=never")


class BootstrapError(ProfileError):
    """Raised when a git bootstrap step fails or would be unsafe (a ValueError)."""


@dataclass(frozen=True)
class BootstrapResult:
    source: str
    dest_dir: str
    action: str  # "clone" | "update" | "dry_run"
    dry_run: bool
    applied: bool
    sync_report: dict[str, Any]
    doctor_report: dict[str, Any] | None = None
    backup_dir: str | None = None
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "dest_dir": self.dest_dir,
            "action": self.action,
            "dry_run": self.dry_run,
            "applied": self.applied,
            "sync_report": self.sync_report,
            "doctor_report": self.doctor_report,
            "backup_dir": self.backup_dir,
            "warnings": list(self.warnings),
        }


def _is_local_git_repo(path: Path) -> bool:
    if not path.is_dir():
        return False
    if (path / ".git").exists():
        return True
    # Bare repository layout.
    return (path / "HEAD").is_file() and (path / "objects").is_dir() and (path / "refs").is_dir()


def validate_git_source(source: str) -> str:
    """Return a safe, normalized git source or raise BootstrapError (a ValueError).

    Accepts https/http/ssh/file URLs, scp-like `user@host:path` remotes, and
    existing local git repositories (returned as a resolved absolute path).
    """
    if not isinstance(source, str) or not source:
        raise BootstrapError("Git source must be a non-empty string")
    if "\x00" in source or any(ch.isspace() for ch in source):
        raise BootstrapError("Git source must not contain whitespace, newlines, or NUL bytes")
    if source.startswith("-"):
        raise BootstrapError(f"Git source must not start with '-': {source!r}")
    if _TRANSPORT_HELPER_RE.match(source):
        raise BootstrapError(f"Git transport helpers ('<name>::') are not allowed: {source!r}")

    if "://" in source:
        parsed = urlparse(source)
        scheme = parsed.scheme.lower()
        if scheme not in _ALLOWED_URL_SCHEMES:
            raise BootstrapError(
                f"Unsupported git URL scheme {scheme!r}; allowed: {', '.join(_ALLOWED_URL_SCHEMES)}"
            )
        if scheme == "file":
            if not parsed.path:
                raise BootstrapError(f"file:// source has no path: {source!r}")
        elif not parsed.hostname:
            raise BootstrapError(f"Git URL has no host: {source!r}")
        return source

    if _SCP_LIKE_RE.match(source):
        return source

    local = Path(source).expanduser()
    if _is_local_git_repo(local):
        return str(local.resolve())
    raise BootstrapError(
        f"Git source is not an allowed URL or an existing local git repository: {source!r}"
    )


def _clone_url(source: str) -> str:
    """Local paths become file:// URLs so `--depth 1` is honored."""
    if source.startswith("/"):
        return Path(source).as_uri()
    return source


def _normalize_remote(url: str) -> str:
    url = url.strip()
    if url.startswith("file://"):
        url = unquote(urlparse(url).path)
    if url.startswith("/"):
        try:
            url = str(Path(url).resolve())
        except OSError:
            pass
    url = url.rstrip("/")
    if url.endswith(".git"):
        url = url[: -len(".git")]
    return url.rstrip("/")


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECT_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(runner: Runner, args: list[str], *, what: str) -> str:
    cmd = ["git", *_GIT_SAFETY_ARGS, *args]
    try:
        proc = runner(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            env=_git_env(),
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BootstrapError(f"git {what} failed to run: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise BootstrapError(f"git {what} failed (exit {proc.returncode}): {detail}")
    return proc.stdout or ""


def _dir_state(dest: Path) -> str:
    """Classify dest_dir as 'absent', 'empty', 'git' (repo root), or 'other'."""
    if not os.path.lexists(dest):
        return "absent"
    if dest.is_symlink() or not dest.is_dir():
        return "other"
    if not any(dest.iterdir()):
        return "empty"
    if (dest / ".git").exists():
        return "git"
    return "other"


def _assert_repo_root(runner: Runner, dest: Path) -> None:
    top = _git(runner, ["-C", str(dest), "rev-parse", "--show-toplevel"], what="rev-parse").strip()
    if not top or Path(top).resolve() != dest.resolve():
        raise BootstrapError(f"{dest} is not the root of its own git repository (toplevel: {top!r})")


def _is_dirty(runner: Runner, dest: Path) -> bool:
    # --no-optional-locks: do not refresh/write .git/index, so dry-run stays read-only.
    args = ["--no-optional-locks", "-C", str(dest), "status", "--porcelain"]
    return bool(_git(runner, args, what="status").strip())


def _origin_warning(runner: Runner, dest: Path, source: str) -> str | None:
    try:
        origin = _git(runner, ["-C", str(dest), "remote", "get-url", "origin"], what="remote get-url").strip()
    except BootstrapError:
        return f"{dest} has no 'origin' remote; cannot confirm it matches {source}"
    if _normalize_remote(origin) != _normalize_remote(source):
        return f"Existing clone origin {origin!r} does not match requested source {source!r}"
    return None


def _head_sha(runner: Runner, repo: Path) -> str | None:
    try:
        return _git(runner, ["-C", str(repo), "rev-parse", "HEAD"], what="rev-parse HEAD").strip() or None
    except BootstrapError:
        return None


def _assert_no_escaping_symlinks(checkout: Path) -> None:
    """Fail closed if any symlink in the checkout resolves outside the checkout root.

    The profile manager reads rule/config files by following links, so a link such
    as rules/global.md -> ../../.ssh/key would copy host secrets into managed files.
    """
    root = checkout.resolve()
    escaping: list[str] = []
    for dirpath, dirnames, filenames in os.walk(checkout):
        current = Path(dirpath)
        if current == checkout:
            dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in sorted(dirnames + filenames):
            entry = current / name
            if not entry.is_symlink():
                continue
            rel = entry.relative_to(checkout)
            try:
                resolved = entry.resolve()
            except (OSError, RuntimeError):
                escaping.append(f"{rel} (unresolvable link)")
                continue
            if not resolved.is_relative_to(root):
                escaping.append(f"{rel} -> {os.readlink(entry)}")
    if escaping:
        raise BootstrapError(
            "Refusing profile checkout with symlinks that escape its root: " + ", ".join(escaping)
        )


def _remap_path_str(value: str, old_root: str, new_root: str) -> str:
    if value == old_root:
        return new_root
    if value.startswith(old_root + os.sep):
        return new_root + value[len(old_root):]
    return value


def _remap_report(value: Any, old_root: str, new_root: str) -> Any:
    if isinstance(value, str):
        return _remap_path_str(value, old_root, new_root)
    if isinstance(value, dict):
        return {k: _remap_report(v, old_root, new_root) for k, v in value.items()}
    if isinstance(value, list):
        return [_remap_report(v, old_root, new_root) for v in value]
    return value


def _replan_skill_symlink(item: dict[str, Any], prior: dict[str, Any] | None) -> dict[str, Any]:
    """Re-derive a skill symlink plan item for its dest_dir target.

    Mirrors the skill-symlink branch of the profile manager's planner so a dry-run
    preview matches what apply=True would plan against dest_dir.
    """
    desired = item["source"]
    desired_path = Path(desired)
    target = Path(item["path"])
    out = dict(item, sha256_after=_sha256_symlink_target(desired))
    if item["action"] == "skip" and item["reason"] == "symlink_to_managed_target":
        return out
    if not os.path.lexists(target):
        return dict(out, action="create", reason=None, existed_before=False, sha256_before=None)
    if target.is_symlink():
        current_hash = _sha256_symlink_target(os.readlink(target))
        if _resolve_link_target(target) == desired_path:
            if prior is None:
                return dict(out, action="skip", reason="exists_unowned", existed_before=True, sha256_before=current_hash)
            return dict(out, action="unchanged", reason=None, existed_before=True, sha256_before=current_hash)
        if prior is not None and prior.get("existed_before") is False:
            return dict(out, action="update", reason=None, existed_before=True, sha256_before=current_hash)
    return dict(out, action="skip", reason="exists_unowned", existed_before=True, sha256_before=None)


def _preview_for_dest(
    report: dict[str, Any], *, preview_root: Path, dest: Path, home: Path | None
) -> dict[str, Any]:
    """Map a temp-clone dry-run report onto dest_dir so it matches an apply=True plan."""
    mapped = _remap_report(report, str(preview_root.resolve()), str(dest.resolve()))
    manifest = _load_manifest(_resolve_home(home) / MANIFEST_REL_PATH)
    prior_by_path: dict[str, dict[str, Any]] = {}
    for entry in (manifest or {}).get("entries", []):
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            prior_by_path[entry["path"]] = entry
    planned = [
        _replan_skill_symlink(item, prior_by_path.get(item["path"]))
        if item.get("kind") == "skill_symlink"
        else item
        for item in mapped.get("planned_actions", [])
    ]
    mapped["planned_actions"] = planned
    mapped["skipped_actions"] = [item for item in planned if item["action"] == "skip"]
    return mapped


def _doctor_summary(
    *, runner: Runner, dest: Path, target_home: Path | None, sync_report: dict[str, Any]
) -> dict[str, Any]:
    """Non-mutating post-apply check. Never raises; findings are advisory."""
    warnings: list[str] = []
    checks: dict[str, Any] = {}
    try:
        validation = validate_profile_dir(dest, home_dir=target_home)
        checks["profile_valid"] = bool(validation["valid"])
        warnings.extend(validation.get("warnings", []))
        warnings.extend(validation.get("errors", []))
    except Exception as exc:  # advisory only
        checks["profile_valid"] = False
        warnings.append(f"profile validation check failed: {exc}")
    try:
        status = profile_status(home_dir=target_home)
        checks["installed"] = bool(status["installed"])
        checks["managed_path_count"] = len(status.get("managed_paths", []))
        checks["drift_detected"] = bool(status.get("drift_detected"))
        checks["missing_backups"] = list(status.get("missing_backups", []))
        if status.get("drift_detected"):
            warnings.append(f"Drift detected after apply: {status.get('drifted_paths')}")
        if status.get("missing_backups"):
            warnings.append(f"Missing backups: {status.get('missing_backups')}")
    except Exception as exc:  # advisory only
        checks["installed"] = False
        warnings.append(f"profile status check failed: {exc}")
    try:
        checks["clean_checkout"] = not _is_dirty(runner, dest)
        if not checks["clean_checkout"]:
            warnings.append(f"Profile checkout {dest} has local changes")
    except BootstrapError as exc:
        checks["clean_checkout"] = False
        warnings.append(str(exc))
    checks["head"] = _head_sha(runner, dest)
    skipped = sync_report.get("skipped_actions") or []
    if skipped:
        warnings.append(f"{len(skipped)} profile action(s) skipped (existing unowned paths)")
    return {"ok": not warnings, "checks": checks, "warnings": warnings}


def bootstrap_profile_from_git(
    source: str,
    *,
    dest_dir: Path,
    target_home: Path | None = None,
    apply: bool = False,
    run_doctor: bool = True,
    runner: Runner = subprocess.run,
) -> BootstrapResult:
    """Preview (default) or install a portable profile from a git source.

    Raises BootstrapError/ProfileError (both ValueError) when the source is unsafe,
    dest_dir is an unknown non-empty directory, an existing clone is dirty, or a
    git step fails. Profile validation errors propagate from the profile manager.
    """
    safe_source = validate_git_source(source)
    dest = Path(dest_dir).expanduser().absolute()
    home = Path(target_home).expanduser() if target_home is not None else None
    state = _dir_state(dest)
    if state == "other":
        raise BootstrapError(
            f"Refusing to use {dest}: it exists and is not empty or not a git clone"
        )
    warnings: list[str] = []

    if not apply:
        if state == "git":
            _assert_repo_root(runner, dest)
            warnings.append(f"{dest} is an existing clone; apply will run 'git pull --ff-only'")
            origin_warning = _origin_warning(runner, dest, safe_source)
            if origin_warning:
                warnings.append(origin_warning)
            if _is_dirty(runner, dest):
                warnings.append(f"{dest} has local changes; apply will refuse until it is clean")
        with tempfile.TemporaryDirectory(prefix="pitloop-profile-preview-") as td:
            preview = Path(td) / "profile"
            _git(
                runner,
                ["clone", "--depth", "1", "--", _clone_url(safe_source), str(preview)],
                what="clone (preview)",
            )
            _assert_no_escaping_symlinks(preview)
            raw_report = init_profile(preview, home_dir=home, apply=False)
            sync_report = _preview_for_dest(raw_report, preview_root=preview, dest=dest, home=home)
        return BootstrapResult(
            source=safe_source,
            dest_dir=str(dest),
            action="dry_run",
            dry_run=True,
            applied=False,
            sync_report=sync_report,
            doctor_report=None,
            backup_dir=sync_report.get("backup_dir"),
            warnings=tuple(warnings),
        )

    if state in ("absent", "empty"):
        dest.parent.mkdir(parents=True, exist_ok=True)
        _git(
            runner,
            ["clone", "--depth", "1", "--", _clone_url(safe_source), str(dest)],
            what="clone",
        )
        action = "clone"
    else:
        _assert_repo_root(runner, dest)
        if _is_dirty(runner, dest):
            raise BootstrapError(f"Refusing to update {dest}: working tree has local changes")
        origin_warning = _origin_warning(runner, dest, safe_source)
        if origin_warning:
            warnings.append(origin_warning)
        _git(runner, ["-C", str(dest), "pull", "--ff-only"], what="pull --ff-only")
        action = "update"

    _assert_no_escaping_symlinks(dest)
    sync_report = init_profile(dest, home_dir=home, apply=True)
    doctor_report = (
        _doctor_summary(runner=runner, dest=dest, target_home=home, sync_report=sync_report)
        if run_doctor
        else None
    )
    return BootstrapResult(
        source=safe_source,
        dest_dir=str(dest),
        action=action,
        dry_run=False,
        applied=True,
        sync_report=sync_report,
        doctor_report=doctor_report,
        backup_dir=sync_report.get("backup_dir"),
        warnings=tuple(warnings),
    )


__all__ = [
    "BootstrapError",
    "BootstrapResult",
    "bootstrap_profile_from_git",
    "validate_git_source",
]
