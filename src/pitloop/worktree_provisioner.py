"""Provision a fresh Git worktree from an optional ``worktree.toml``.

The provisioner links ``.env`` files, bootstraps caches (symlink or copy, using an APFS
copy-on-write clone when available), allocates a collision-free ``PORT_OFFSET`` per active
worktree, and re-runs lockfile regeneration after a merge. It uses the standard library only.

Every relative path in the config is validated before any file is touched. A path that is
absolute, contains ``..``, names ``.git``, or resolves outside its root raises ValueError.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from typing import Any

try:  # fcntl is POSIX only; allocation then runs without the cross-process lock.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

CONFIG_NAME = "worktree.toml"
FALLBACK_CONFIG = Path(".pitloop") / CONFIG_NAME
MAX_PORT = 65535
_OUTPUT_LIMIT = 4000
_PORT_OFFSET_LINE = re.compile(r"^PORT_OFFSET=(\d+)[ \t]*$", re.MULTILINE)
_KEY_ALIASES = {
    "link_local_env": "env_links",
    "port_slot_base": "port_base",
    "port_slot_stride": "port_stride",
}
_KNOWN_KEYS = frozenset({
    "env_links", "cache_links", "cache_copies", "port_base", "port_stride",
    "port_env_file", "lockfiles", "regenerate_cmd", "copy_env_example",
    "clean_requires_merged", "shared_uv_cache", "copy_git_identity",
}) | _KEY_ALIASES.keys()


def validate_relative_path(value: object, field: str = "path") -> str:
    """Return a normalized POSIX relative path or raise ValueError for an unsafe one."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field}: path must be a non-empty string")
    if "\0" in value:
        raise ValueError(f"{field}: path contains a NUL byte: {value!r}")
    if os.path.isabs(value) or PureWindowsPath(value).is_absolute() or PureWindowsPath(value).drive:
        raise ValueError(f"{field}: absolute paths are not allowed: {value!r}")
    parts = [part for part in PurePosixPath(value.replace("\\", "/")).parts if part != "."]
    if not parts:
        raise ValueError(f"{field}: path must name a file or directory below the root: {value!r}")
    if ".." in parts:
        raise ValueError(f"{field}: path must not contain '..': {value!r}")
    # Compare case-insensitively because the default macOS filesystem is case-insensitive.
    if any(part.lower() == ".git" for part in parts):
        raise ValueError(f"{field}: path must not target .git: {value!r}")
    return "/".join(parts)


def _validate_paths(values: object, field: str) -> tuple[str, ...]:
    if isinstance(values, str) or not isinstance(values, (list, tuple)):
        raise ValueError(f"{field}: expected a list of relative paths")
    return tuple(validate_relative_path(item, field) for item in values)


@dataclass(frozen=True)
class WorktreeProvisionConfig:
    env_links: tuple[str, ...] = ()
    cache_links: tuple[str, ...] = ()
    cache_copies: tuple[str, ...] = ()
    port_base: int = 0
    port_stride: int = 10
    port_env_file: str = ".pitloop-ports.env"
    lockfiles: tuple[str, ...] = ()
    regenerate_cmd: str = ""
    copy_env_example: bool = False
    clean_requires_merged: bool = True
    shared_uv_cache: bool = False
    copy_git_identity: bool = False

    def __post_init__(self) -> None:
        for field in ("env_links", "cache_links", "cache_copies", "lockfiles"):
            object.__setattr__(self, field, _validate_paths(getattr(self, field), field))
        for field in ("port_base", "port_stride"):
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{field}: expected an integer")
        if self.port_base < 0:
            raise ValueError("port_base must be >= 0")
        if self.port_stride < 1:
            raise ValueError("port_stride must be >= 1")
        if self.port_base > MAX_PORT:
            raise ValueError(f"port_base must be <= {MAX_PORT}")
        object.__setattr__(
            self, "port_env_file", validate_relative_path(self.port_env_file, "port_env_file"),
        )
        if not isinstance(self.regenerate_cmd, str):
            raise ValueError("regenerate_cmd: expected a string")
        for field in ("copy_env_example", "clean_requires_merged", "shared_uv_cache",
                      "copy_git_identity"):
            if not isinstance(getattr(self, field), bool):
                raise ValueError(f"{field}: expected a boolean")


def config_from_mapping(data: dict[str, Any]) -> WorktreeProvisionConfig:
    unknown = sorted(set(data) - _KNOWN_KEYS)
    if unknown:
        raise ValueError(f"unknown worktree.toml keys: {', '.join(unknown)}")
    normalized = dict(data)
    for alias, canonical in _KEY_ALIASES.items():
        if alias in normalized:
            if canonical in normalized:
                raise ValueError(f"worktree.toml: {alias} and {canonical} cannot both be set")
            normalized[canonical] = normalized.pop(alias)
    return WorktreeProvisionConfig(**normalized)


def load_worktree_config(repo_root: Path) -> WorktreeProvisionConfig | None:
    """Load ``<root>/worktree.toml``, else ``<root>/.pitloop/worktree.toml``; None when absent."""
    repo_root = Path(repo_root)
    for candidate in (repo_root / CONFIG_NAME, repo_root / FALLBACK_CONFIG):
        if candidate.is_file():
            try:
                with candidate.open("rb") as handle:
                    data = tomllib.load(handle)
            except tomllib.TOMLDecodeError as error:
                raise ValueError(f"{candidate}: invalid TOML: {error}") from error
            return config_from_mapping(data)
    return None


def _resolve_inside(root: Path, relative: str, field: str, *, follow_final: bool = True) -> Path:
    """Resolve root/relative and require the result strictly inside root.

    Symlinks are followed at every component. The logical path and the resolved path (relative
    to root) must both avoid ``.git``, so a symlinked parent that points into ``.git`` is
    rejected. Sources and new targets use the default and resolve in full. With
    ``follow_final=False`` a symlink in the last component is kept as is: callers use it for
    targets, which are skipped or replaced but never written through, so a link left by an
    earlier provisioning run (pointing at the repo root) stays valid. Returns the resolved path.
    """
    relative = validate_relative_path(relative, field)
    resolved_root = root.resolve()
    try:
        joined = resolved_root / relative
        resolved = joined.resolve() if follow_final else joined.parent.resolve() / joined.name
    except (OSError, RuntimeError) as error:  # symlink loops and unreadable components
        raise ValueError(f"{field}: cannot resolve {relative!r}: {error}") from None
    try:
        inner = resolved.relative_to(resolved_root)
    except ValueError:
        raise ValueError(
            f"{field}: {relative!r} resolves outside {resolved_root} (to {resolved})"
        ) from None
    if not inner.parts:
        raise ValueError(f"{field}: {relative!r} resolves to the root itself")
    if any(part.lower() == ".git" for part in inner.parts):
        raise ValueError(f"{field}: {relative!r} resolves into .git ({inner})")
    return resolved


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _read_port_offset(env_file: Path) -> int | None:
    try:
        if env_file.is_symlink() or not env_file.is_file():
            return None
        with env_file.open("r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(65536)
    except FileNotFoundError:
        return None
    except OSError as error:  # an unreadable peer could hide a used slot: fail closed
        raise RuntimeError(f"cannot read port file {env_file}: {error}") from error
    match = _PORT_OFFSET_LINE.search(text)
    return int(match.group(1)) if match else None


def _discover_worktrees(repo_root: Path) -> list[Path]:
    """List active worktrees; raises RuntimeError rather than guess when git fails."""
    command = ["git", "-C", str(repo_root), "worktree", "list", "--porcelain", "-z"]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False,
        )
    except OSError as error:
        raise RuntimeError(f"cannot list worktrees for port allocation: {error}") from error
    if result.returncode != 0:
        raise RuntimeError(
            "cannot list worktrees for port allocation: "
            f"{(result.stderr or result.stdout).strip() or 'git failed'}"
        )
    return [Path(field[len("worktree "):]) for field in result.stdout.split("\0")
            if field.startswith("worktree ")]


@contextmanager
def _port_lock(repo_root: Path) -> Iterator[None]:
    """Serialize allocation across processes; raises RuntimeError when the lock is unavailable.

    Allocation fails closed: without the lock two creations could pick the same slot.
    """
    if fcntl is None:
        raise RuntimeError("port allocation needs fcntl file locking, which is unavailable here")
    handle = None
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--path-format=absolute",
             "--git-common-dir"],
            capture_output=True, text=True, check=False,
        )
        common = result.stdout.strip()
        if result.returncode != 0 or not common or not Path(common).is_dir():
            raise RuntimeError(
                "cannot locate the git common dir for the port lock: "
                f"{result.stderr.strip() or common or 'git failed'}"
            )
        handle = open(Path(common) / "pitloop-ports.lock", "a+")
        fcntl.flock(handle, fcntl.LOCK_EX)
    except OSError as error:
        if handle is not None:
            handle.close()
        raise RuntimeError(f"cannot take the port allocation lock: {error}") from error
    try:
        yield
    finally:
        handle.close()  # closing the descriptor releases the lock


def _atomic_write(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(temporary, 0o644)
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def allocate_port_offset(
    repo_root: Path,
    worktree_path: Path,
    config: WorktreeProvisionConfig,
    *,
    active_worktrees: Sequence[Path] | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Assign the lowest unused slot, write ``port_env_file`` atomically, and describe it."""
    if config.port_base <= 0:
        raise ValueError("port_base must be > 0 to allocate ports")
    repo_root = Path(repo_root)
    worktree_path = Path(worktree_path)
    target = _resolve_inside(worktree_path, config.port_env_file, "port_env_file", follow_final=False)
    own = Path(os.path.realpath(worktree_path))
    with _port_lock(repo_root):
        peers = _discover_worktrees(repo_root) if active_worktrees is None else list(active_worktrees)
        used: set[int] = set()
        for peer in peers:
            if Path(os.path.realpath(peer)) == own:
                continue
            offset = _read_port_offset(Path(peer) / config.port_env_file)
            if offset is not None:
                used.add(offset)
        stride = config.port_stride
        existing = _read_port_offset(target)
        if existing is not None and existing % stride == 0 and existing not in used:
            slot = existing // stride  # re-provisioning keeps the same slot
        else:
            slot = 0
            while slot * stride in used:
                slot += 1
        offset = slot * stride
        app_port = config.port_base + offset
        if app_port > MAX_PORT:
            raise ValueError(
                f"no free port slot: port_base {config.port_base} + offset {offset} "
                f"exceeds {MAX_PORT}"
            )
        extra = "".join(f"{key}={shlex.quote(value)}\n" for key, value in (extra_env or {}).items())
        _atomic_write(
            target,
            f"PORT_OFFSET={offset}\nPORT_BASE={config.port_base}\nAPP_PORT={app_port}\n" + extra,
        )
    return {
        "slot": slot, "port_offset": offset, "port_base": config.port_base,
        "app_port": app_port, "env_file": str(target),
    }


def _cow_copy(source: Path, target: Path) -> bool:
    """Try an APFS copy-on-write clone (``cp -cR``); False when unsupported or failed."""
    if sys.platform != "darwin":
        return False
    try:
        result = subprocess.run(
            ["cp", "-cR", str(source), str(target)],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        return False
    return result.returncode == 0


def _discard_partial(target: Path) -> None:
    """Remove what a failed copy left behind; the target did not exist before the copy."""
    if target.is_symlink() or target.is_file():
        target.unlink(missing_ok=True)
    elif target.is_dir():
        shutil.rmtree(target, ignore_errors=True)


def _copy_path(source: Path, target: Path) -> str:
    """Copy source to target (which must not exist); returns "cow" or "copy"."""
    if _cow_copy(source, target) and _exists(target):
        return "cow"
    _discard_partial(target)
    if source.is_dir():
        shutil.copytree(source, target, symlinks=True)
    else:
        shutil.copy2(source, target)
    return "copy"


_EXCLUDE_BEGIN = "# managed-by:pitloop-provisioner"
_EXCLUDE_END = "# end managed-by:pitloop-provisioner"


def _exclude_pattern(relative: str) -> str:
    """Anchored, slash-free pattern: a trailing slash would not match a symlink."""
    escaped = re.sub(r"([\\*?\[])", r"\\\1", relative.rstrip("/"))
    if escaped.endswith(" "):
        escaped = escaped[:-1] + "\\ "
    return "/" + escaped


@contextmanager
def _exclude_lock(exclude_path: Path) -> Iterator[None]:
    """Best-effort cross-process lock: info/exclude is shared by every worktree of a repo."""
    if fcntl is None:  # pragma: no cover
        yield
        return
    handle = open(exclude_path.parent / "pitloop-exclude.lock", "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        handle.close()


def _git_output(worktree_path: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run git beside the worktree; Popen keeps these hygiene calls apart from the copy runner."""
    proc = subprocess.Popen(
        ["git", "-C", str(worktree_path), *arguments],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace",
    )
    out, err = proc.communicate()
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def _update_info_exclude(worktree_path: Path, relatives: Sequence[str]) -> dict[str, Any]:
    """Merge ``relatives`` into the fenced block of the repo's info/exclude; keep other lines."""
    result = _git_output(worktree_path, "rev-parse", "--git-path", "info/exclude")
    raw = result.stdout.strip()
    if result.returncode != 0 or not raw:
        raise RuntimeError(f"cannot locate info/exclude: {(result.stderr or 'git failed').strip()}")
    exclude = Path(raw)
    if not exclude.is_absolute():
        exclude = Path(worktree_path) / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    wanted = [_exclude_pattern(item) for item in relatives]
    with _exclude_lock(exclude):
        try:
            lines = exclude.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = []
        outside: list[str] = []
        managed: list[str] = []
        inside = False
        for line in lines:
            if line == _EXCLUDE_BEGIN:
                inside = True
            elif line == _EXCLUDE_END and inside:
                inside = False
            elif inside:
                managed.append(line)
            else:
                outside.append(line)
        if inside:  # unterminated block: treat what followed the marker as managed, as written
            pass
        merged = list(dict.fromkeys([*(m for m in managed if m.strip()), *wanted]))
        while outside and not outside[-1].strip():
            outside.pop()
        new_lines = [*outside, *([""] if outside else []), _EXCLUDE_BEGIN, *merged, _EXCLUDE_END]
        text = "\n".join(new_lines) + "\n"
        try:
            unchanged = exclude.read_text(encoding="utf-8") == text
        except FileNotFoundError:
            unchanged = False
        if not unchanged:
            _atomic_write(exclude, text)
    return {"path": str(exclude), "patterns": merged}


def _shared_uv_cache_dir() -> str:
    configured = os.environ.get("UV_CACHE_DIR", "").strip()
    path = Path(configured).expanduser() if configured else Path.home() / ".cache" / "pitloop" / "uv-cache"
    return str(path)


def _copy_git_identity(worktree_path: Path) -> dict[str, Any]:
    """Copy the effective user.name/user.email into the repo's local git config.

    A value that is already set in that scope is kept. The extensions.worktreeConfig switch is
    never changed: git warns it breaks repos that set core.worktree or core.bare. When the user
    already enabled it, the values go to the worktree-scoped config instead.
    """
    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        return _git_output(worktree_path, *arguments)

    values = {}
    for key in ("user.name", "user.email"):
        found = run("config", "--get", key)
        if found.returncode == 0 and found.stdout.strip():
            values[key] = found.stdout.strip()
    if not values:
        return {"copied": [], "reason": "no_identity"}
    worktree_scoped = run("config", "--get", "extensions.worktreeConfig").stdout.strip().lower() == "true"
    scope = "--worktree" if worktree_scoped else "--local"
    copied: list[str] = []
    kept: list[str] = []
    for key, value in values.items():
        if run("config", scope, "--get", key).stdout.strip():
            kept.append(key)
            continue
        written = run("config", scope, key, value)
        if written.returncode != 0:
            return {"copied": copied, "kept": kept, "scope": scope[2:],
                    "error": (written.stderr or "git config failed").strip()}
        copied.append(key)
    return {"copied": copied, "kept": kept, "scope": scope[2:]}


def _skip(kind: str, path: str, reason: str) -> dict[str, str]:
    return {"kind": kind, "path": path, "reason": reason}


def provision_worktree(
    repo_root: Path,
    worktree_path: Path,
    task_id: str,
    *,
    config: WorktreeProvisionConfig | None = None,
    active_worktrees: Sequence[Path] | None = None,
    allocate_ports: bool = True,
) -> dict[str, Any]:
    """Apply ``worktree.toml``; merge queues can disable port allocation and its env file."""
    repo_root = Path(repo_root)
    worktree_path = Path(worktree_path)
    if config is None:
        config = load_worktree_config(repo_root)
    if config is None:
        return {"configured": False, "linked_env": [], "linked_caches": [],
                "copied_caches": [], "skipped": [], "ports": None}

    # Pass 1: resolve every path. A ValueError here happens before any side effect.
    plan: list[tuple[str, str, Path, Path]] = []
    groups = (("env_link", config.env_links), ("cache_link", config.cache_links),
              ("cache_copy", config.cache_copies))
    for kind, paths in groups:
        for relative in paths:
            source = _resolve_inside(repo_root, relative, kind)
            target = _resolve_inside(worktree_path, relative, kind, follow_final=False)
            plan.append((kind, relative, source, target))
    if config.copy_env_example:
        source = _resolve_inside(repo_root, ".env.example", "env_example")
        target = _resolve_inside(worktree_path, ".env", "env_example", follow_final=False)
        plan.append(("env_example", ".env", source, target))
    if config.port_base > 0:
        _resolve_inside(worktree_path, config.port_env_file, "port_env_file", follow_final=False)

    receipt: dict[str, Any] = {
        "configured": True, "task_id": task_id, "linked_env": [], "linked_caches": [],
        "copied_caches": [], "skipped": [], "ports": None, "lockfiles": list(config.lockfiles),
        "copied_env_example": False,
    }
    skipped: list[dict[str, str]] = receipt["skipped"]
    worktree_real = worktree_path.resolve()

    # Pass 2: act. Existing targets are never overwritten.
    for kind, relative, source, target in plan:
        if not _exists(source):
            skipped.append(_skip(kind, relative, "source_missing"))
            continue
        if _exists(target):
            skipped.append(_skip(kind, relative, "target_exists"))
            continue
        try:
            if kind == "env_example":
                if not source.is_file():
                    skipped.append(_skip(kind, relative, "source_not_file"))
                    continue
                shutil.copy2(source, target)
                receipt["copied_env_example"] = True
            elif kind == "cache_copy":
                if source.is_dir() and (worktree_real == source.resolve()
                                        or source.resolve() in worktree_real.parents):
                    skipped.append(_skip(kind, relative, "worktree_inside_source"))
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                method = _copy_path(source, target)
                receipt["copied_caches"].append({"path": relative, "method": method})
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(source, target, target_is_directory=source.is_dir())
                key = "linked_env" if kind == "env_link" else "linked_caches"
                receipt[key].append(relative)
        except OSError as error:
            skipped.append(_skip(kind, relative, f"os_error: {error.strerror or error}"))

    extra_env: dict[str, str] = {}
    if config.shared_uv_cache:
        extra_env["UV_CACHE_DIR"] = _shared_uv_cache_dir()
        receipt["uv_cache_dir"] = extra_env["UV_CACHE_DIR"]
    port_file_written = False
    if allocate_ports and config.port_base > 0:
        receipt["ports"] = allocate_port_offset(
            repo_root, worktree_path, config, active_worktrees=active_worktrees,
            extra_env=extra_env or None,
        )
        port_file_written = True
    elif allocate_ports and extra_env:
        target = _resolve_inside(worktree_path, config.port_env_file, "port_env_file",
                                 follow_final=False)
        if not _exists(target):
            _atomic_write(target, "".join(
                f"{key}={shlex.quote(value)}\n" for key, value in extra_env.items()))
            port_file_written = True
    if extra_env:
        try:
            Path(extra_env["UV_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    provisioned = [*receipt["linked_env"], *receipt["linked_caches"],
                   *(item["path"] for item in receipt["copied_caches"])]
    if port_file_written:
        provisioned.append(config.port_env_file)
    receipt["excluded"] = []
    if provisioned:
        try:
            info = _update_info_exclude(worktree_path, list(dict.fromkeys(provisioned)))
            receipt["excluded"] = info["patterns"]
        except (OSError, RuntimeError) as error:  # exclusion is hygiene; never fail provisioning
            receipt["exclude_error"] = str(error)
    if config.copy_git_identity:
        receipt["git_identity"] = _copy_git_identity(worktree_path)
    return receipt


def _normalize_changed(path: str) -> str | None:
    text = str(path).replace("\\", "/")
    if not text or text.startswith("/"):
        return None
    normalized = posixpath.normpath(text)
    if normalized in (".", "") or normalized == ".." or normalized.startswith("../"):
        return None
    return normalized


def _tail(value: object) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    text = value if isinstance(value, str) else ""
    return text[-_OUTPUT_LIMIT:]


def regenerate_lockfiles_if_needed(
    worktree_path: Path,
    *,
    repo_root: Path | None = None,
    changed_paths: Sequence[str] = (),
    config: WorktreeProvisionConfig | None = None,
    runner: Callable[..., Any] = subprocess.run,
    timeout_sec: int = 120,
) -> dict[str, Any]:
    """Run ``regenerate_cmd`` when a changed or conflicted path is a configured lockfile.

    The command runs as an argv list inside the worktree and never through a shell.
    """
    skipped = {"ran": False, "reason": "no_lockfile_change", "matched": []}
    if config is None:
        config = load_worktree_config(Path(repo_root) if repo_root is not None else Path(worktree_path))
    if config is None or not config.lockfiles or not config.regenerate_cmd.strip():
        return skipped
    configured = set(config.lockfiles)
    matched: list[str] = []
    for item in changed_paths:
        normalized = _normalize_changed(item)
        if normalized in configured and normalized not in matched:
            matched.append(normalized)
    if not matched:
        return skipped
    try:
        argv = shlex.split(config.regenerate_cmd)
    except ValueError as error:
        return {"ran": False, "reason": f"invalid_regenerate_cmd: {error}", "matched": matched}
    try:
        proc = runner(argv, cwd=str(worktree_path), capture_output=True, text=True,
                      timeout=timeout_sec, check=False)
    except subprocess.TimeoutExpired as error:
        return {"ran": True, "ok": False, "returncode": None, "timed_out": True,
                "matched": matched, "stdout": _tail(error.stdout), "stderr": _tail(error.stderr)}
    except OSError as error:
        return {"ran": True, "ok": False, "returncode": None, "matched": matched,
                "stdout": "", "stderr": str(error)}
    return {"ran": True, "ok": proc.returncode == 0, "returncode": proc.returncode,
            "matched": matched, "stdout": _tail(proc.stdout), "stderr": _tail(proc.stderr)}
