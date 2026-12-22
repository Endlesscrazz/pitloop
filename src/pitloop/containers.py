from __future__ import annotations

from collections.abc import Callable, Mapping
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unicodedata
import uuid

from .adapters import codex_unattended_policy_args
from .backends import BackendError, RuntimeBackend
from .harnesses import build_registry
from .workspace_profiles import OWNED, UNMAPPED, resolve_telemetry_scope_for_file
from .schema import (
    BackendHandle, ContainerSpec, LaunchPlan, LEDGER_TABLES_DDL, apply_ledger_pragmas, ddl_transaction,
    default_db_path, execute_ddl_script,
)

HARNESS_EXECUTABLES = frozenset({"claude", "codex", "agy", "gemini"})
DEFAULT_BARE_IMAGE = "python:3.12-slim"
HARNESS_AUTH_VARS: dict[str, tuple[str, ...]] = {
    "claude": ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
    "codex": ("CODEX_API_KEY", "OPENAI_API_KEY"),
    "agy": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
}
HARNESS_OPTIONAL_AUTH_VARS: dict[str, tuple[str, ...]] = {
    "claude": ("ANTHROPIC_BASE_URL",),
    "codex": ("OPENAI_BASE_URL",),
    "agy": ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION"),
    "gemini": ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION"),
}
RESTRICTED_PACKAGE_ENV_KEYS = frozenset({
    "npm_config_offline",
    "NPM_CONFIG_OFFLINE",
    "PIP_NO_INDEX",
    "UV_OFFLINE",
})
CONTAINER_RUNTIME_HOME_REL = ".ocx-runtime-home"
SHALLOW_HOST_MARKER = b"# ocx-shallow-host\n"
SAFE_GIT_ENV_OVERRIDES = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_TERMINAL_PROMPT": "0",
}
SAFE_GIT_FLAGS = (
    "--no-replace-objects",
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.sshCommand=false",
    "-c", "submodule.recurse=false",
    "-c", "protocol.file.allow=always",
)
RESTRICTED_CLAUDE_ALLOWED_TOOLS = (
    "Read,Edit,Write,Glob,Grep,"
    "Bash(git status:*),Bash(git diff:*),Bash(git add:*),Bash(git commit:*),"
    "Bash(pytest:*),Bash(python3:*),Bash(python:*),Bash(npm test:*),Bash(node:*)"
)
_AGY_VALUE_OPTS = frozenset({
    "--model", "--mode", "--effort", "--output-format", "--project", "--add-dir",
    "--agent", "--conversation", "-r", "--resume", "--settings", "--log-file",
    "--json-schema", "--input-format", "--print-timeout",
})
_AGY_BOOL_OPTS = frozenset({
    "-p", "--print", "--sandbox", "--dangerously-skip-permissions", "-c",
    "--continue", "--disable-slash-commands", "--new-project", "--remote-agent",
    "--remote-control",
})
_AGY_VALUE_EQ_PREFIXES = tuple(f"{opt}=" for opt in _AGY_VALUE_OPTS if opt.startswith("--"))


def _safe_host_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(SAFE_GIT_ENV_OVERRIDES)
    return env


def _git_cmd_for_repo(repo_dir: Path, *, pin_git_dir: bool = False) -> list[str]:
    if pin_git_dir:
        return [
            "git", *SAFE_GIT_FLAGS,
            f"--git-dir={repo_dir / '.git'}",
            f"--work-tree={repo_dir}",
        ]
    return ["git", *SAFE_GIT_FLAGS, "-C", str(repo_dir)]


def _is_plan_restricted(plan: LaunchPlan) -> bool:
    return bool(
        plan.env.get("npm_config_offline") == "true"
        or "--sandbox" in plan.argv
    )


def _drop_host_dir_pairs(
    tokens: list[str], flag: str, workdir: str, *, variadic: bool = False,
) -> list[str]:
    """Drop `<flag> <path>` values naming host paths outside the container workdir.

    With `variadic` (Claude Code's `--add-dir <dirs...>`) every following non-option
    token belongs to the flag; the flag itself goes when none of its values remain.
    """
    def inside(value: str) -> bool:
        return not os.path.isabs(value) or value == workdir or value.startswith(workdir.rstrip("/") + "/")

    kept: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == flag and idx + 1 < len(tokens):
            end = idx + 2
            if variadic:
                while end < len(tokens) and not tokens[end].startswith("-"):
                    end += 1
            values = [value for value in tokens[idx + 1:end] if inside(value)]
            if values:
                kept.extend((tok, *values))
            idx = end
            continue
        kept.append(tok)
        idx += 1
    return kept


def build_unattended_harness_argv(
    exe: str,
    raw_argv: list[str],
    *,
    workdir: str,
    restricted: bool,
    in_container: bool = False,
) -> list[str]:
    if exe == "claude":
        rest = [tok for tok in raw_argv[1:] if tok not in ("-p", "--print")]
        if (
            rest and rest[-1].startswith("-") and "--" not in rest
            and (len(rest) < 2 or rest[-2] not in {
                "--model", "--effort", "--permission-mode", "--permission-prompts", "--allowedTools",
                "--add-dir",
            })
        ):
            rest.insert(len(rest) - 1, "--")
        has_perm = "--permission-mode" in rest
        has_prompts = "--permission-prompts" in rest
        has_tools = "--allowedTools" in rest
        if in_container:
            rest = _drop_host_dir_pairs(rest, "--add-dir", workdir, variadic=True)
        prefix = [raw_argv[0], "-p"]
        if not has_perm:
            prefix.extend(["--permission-mode", "acceptEdits" if restricted else "auto"])
        if not has_prompts:
            prefix.extend(["--permission-prompts", "none"])
        if not has_tools:
            prefix.extend([
                "--allowedTools",
                RESTRICTED_CLAUDE_ALLOWED_TOOLS if restricted else "Bash,Read,Edit,Write,Glob,Grep",
            ])
        return [*prefix, *rest]

    if exe == "codex":
        filtered: list[str] = []
        start_idx = 2 if (len(raw_argv) >= 2 and raw_argv[1] == "exec") else 1
        idx = start_idx
        has_cd = False
        while idx < len(raw_argv):
            tok = raw_argv[idx]
            if tok == "-c" and idx + 1 < len(raw_argv) and raw_argv[idx + 1].startswith("notify="):
                idx += 2
                continue
            if tok in ("--cd", "-C") or tok.startswith("--cd=") or tok.startswith("-C="):
                has_cd = True
            filtered.append(tok)
            idx += 1
        if (
            filtered and filtered[-1] != "-" and filtered[-1].startswith("-")
            and "--" not in filtered
            and (len(filtered) < 2 or filtered[-2] not in {
                "-m", "--model", "-s", "--sandbox", "-C", "--cd", "-c", "--config", "-p", "--profile",
                "--add-dir",
            })
        ):
            filtered.insert(len(filtered) - 1, "--")
        if in_container:
            # Host Git paths mean nothing inside the container's standalone clone.
            filtered = _drop_host_dir_pairs(filtered, "--add-dir", workdir)
        prefix = [raw_argv[0], "exec"]
        if not has_cd:
            prefix.extend(["--cd", workdir])
        # Never --sandbox together with --approve-for-me (codex-cli exits 2 on that pair).
        filtered, added = codex_unattended_policy_args(filtered, workdir, add_git_dirs=not in_container)
        return [*prefix, *added, *filtered]

    if exe == "gemini":
        rest: list[str] = []
        value_opts = {"--model", "-m", "--output-format", "--settings", "--resume", "-r", "--include-directories"}
        idx = 1
        while idx < len(raw_argv):
            tok = raw_argv[idx]
            if tok == "--":
                rest.extend(f"--prompt={value}" for value in raw_argv[idx + 1:])
                break
            if tok.startswith(("--prompt-interactive=", "--prompt=", "--print=")):
                rest.append(f"--prompt={tok.split('=', 1)[1]}")
            elif tok in ("-i", "--prompt-interactive", "-p", "--prompt"):
                if idx + 1 < len(raw_argv):
                    idx += 1
                    rest.append(f"--prompt={raw_argv[idx]}")
            elif tok in ("--mode", "--effort", "--approval-mode"):
                idx += 1
            elif tok in ("--sandbox", "-s", "--dangerously-skip-permissions", "--print", "--yolo", "-y") or tok.startswith((
                "--mode=", "--effort=", "--approval-mode=", "--sandbox=",
            )):
                pass
            elif tok in value_opts and idx + 1 < len(raw_argv):
                rest.extend([tok, raw_argv[idx + 1]])
                idx += 1
            elif any(tok.startswith(f"{opt}=") for opt in value_opts):
                rest.append(tok)
            else:
                rest.append(f"--prompt={tok}")
            idx += 1
        if in_container:
            rest = _drop_host_dir_pairs(rest, "--include-directories", workdir)
        sandbox = ["--sandbox"] if restricted and not in_container else []
        return [raw_argv[0], *sandbox, "--approval-mode", "auto_edit" if restricted else "yolo", *rest]

    if exe == "agy":
        rest: list[str] = []
        idx = 1
        has_mode = False
        has_skip_perm = False
        has_inline_prompt = False
        while idx < len(raw_argv):
            tok = raw_argv[idx]
            if tok.startswith(("--prompt-interactive=", "--prompt=", "--print=")):
                rest.append(f"--prompt={tok.split('=', 1)[1]}")
                has_inline_prompt = True
                idx += 1
                continue
            if tok in ("-i", "--prompt-interactive"):
                if (
                    idx + 1 < len(raw_argv)
                    and raw_argv[idx + 1] not in _AGY_VALUE_OPTS
                    and raw_argv[idx + 1] not in _AGY_BOOL_OPTS
                ):
                    rest.append(f"--prompt={raw_argv[idx + 1]}")
                    has_inline_prompt = True
                    idx += 2
                    continue
                idx += 1
                continue
            if tok in _AGY_VALUE_OPTS:
                if tok == "--mode":
                    has_mode = True
                    if restricted and idx + 1 < len(raw_argv):
                        rest.extend(["--mode", "accept-edits"])
                        idx += 2
                        continue
                if idx + 1 < len(raw_argv):
                    rest.extend([tok, raw_argv[idx + 1]])
                    idx += 2
                    continue
            if tok.startswith("--mode="):
                has_mode = True
                rest.append("--mode=accept-edits" if restricted else tok)
                idx += 1
                continue
            if tok in ("-p", "--print", "--sandbox"):
                idx += 1
                continue
            if tok == "--dangerously-skip-permissions":
                if restricted:
                    idx += 1
                    continue
                has_skip_perm = True
                rest.append(tok)
                idx += 1
                continue
            if tok.startswith("-") and tok not in _AGY_BOOL_OPTS and not tok.startswith(_AGY_VALUE_EQ_PREFIXES):
                rest.append(f"--prompt={tok}")
                has_inline_prompt = True
                idx += 1
                continue
            rest.append(tok)
            idx += 1
        if in_container:
            rest = _drop_host_dir_pairs(rest, "--add-dir", workdir)
        prefix = [raw_argv[0]] + ([] if has_inline_prompt else ["-p"])
        if not has_mode:
            prefix.extend(["--mode", "accept-edits" if restricted else "auto"])
        if restricted and not in_container:
            prefix.append("--sandbox")
        if not restricted and not has_skip_perm:
            prefix.append("--dangerously-skip-permissions")
        return [*prefix, *rest]

    return raw_argv


def build_container_name(
    project: str, task_id: str, *, suffix: str | None = None,
) -> str:
    safe_project = re.sub(r"[^a-z0-9_.-]", "-", project.lower()) or "default"
    safe_task = re.sub(r"[^a-z0-9_.-]", "-", task_id.lower()) or "task"
    unique_suffix = uuid.uuid4().hex[:8] if suffix is None else suffix
    safe_suffix = re.sub(r"[^a-z0-9_.-]", "-", unique_suffix.lower())[:32] or "run"
    prefix = f"ocx-{safe_project}-{safe_task}"
    return f"{prefix[:62 - len(safe_suffix)]}-{safe_suffix}"


def translate_container_argv(plan: LaunchPlan, container_workdir: str = "/workspace") -> tuple[str, ...]:
    if not plan.argv:
        return ()
    candidates = {plan.cwd, os.path.abspath(plan.cwd)}
    try:
        candidates.add(str(Path(plan.cwd).resolve()))
    except OSError:
        pass

    raw = list(plan.argv)
    exe = os.path.basename(raw[0])
    if exe in HARNESS_EXECUTABLES:
        raw = build_unattended_harness_argv(
            exe, raw, workdir=container_workdir, restricted=_is_plan_restricted(plan), in_container=True
        )

    out: list[str] = []
    idx = 0
    while idx < len(raw):
        tok = raw[idx]
        if idx > 0 and tok in candidates:
            out.append(container_workdir)
            idx += 1
            continue
        if idx > 0 and "=" in tok and tok.startswith("-"):
            opt_name, opt_val = tok.split("=", 1)
            if opt_val in candidates and opt_name not in (
                "--prompt", "--prompt-interactive", "--print", "--message", "-i",
            ):
                out.append(f"{opt_name}={container_workdir}")
                idx += 1
                continue
        out.append(tok)
        idx += 1
    return tuple(out)


def _ensure_dir_writable_no_follow(directory: Path) -> None:
    try:
        st = os.lstat(directory)
    except OSError:
        return
    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode) and (st.st_mode & 0o700) != 0o700:
        try:
            os.chmod(directory, (st.st_mode & 0o777) | 0o700)
        except OSError:
            pass


def _raise_untrusted_walk_error(error: OSError) -> None:
    raise BackendError(f"Untrusted container workspace blocked directory traversal: {error}") from error


def _remove_path_no_follow(target: Path) -> None:
    if not os.path.lexists(target):
        return
    _ensure_dir_writable_no_follow(target.parent)
    st = os.lstat(target)
    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
        _ensure_dir_writable_no_follow(target)
        for walk_root, dirnames, _ in os.walk(
            target, topdown=True, followlinks=False, onerror=_raise_untrusted_walk_error
        ):
            root_path = Path(walk_root)
            _ensure_dir_writable_no_follow(root_path)
            for dname in dirnames:
                _ensure_dir_writable_no_follow(root_path / dname)
        shutil.rmtree(target)
    else:
        target.unlink()


def _write_bytes_no_symlink(target: Path, content: bytes) -> None:
    _ensure_dir_writable_no_follow(target.parent)
    if os.path.lexists(target):
        _remove_path_no_follow(target)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(content)


def _write_runtime_home_exclude(dot_git: Path) -> None:
    info_dir = dot_git / "info"
    if os.path.lexists(info_dir) and (info_dir.is_symlink() or not info_dir.is_dir()):
        _remove_path_no_follow(info_dir)
    info_dir.mkdir(parents=True, exist_ok=True)
    _ensure_dir_writable_no_follow(info_dir)
    excl = info_dir / "exclude"
    existing = excl.read_text(encoding="utf-8", errors="replace") if (excl.is_file() and not excl.is_symlink()) else ""
    rule = f"/{CONTAINER_RUNTIME_HOME_REL}/"
    updated = existing
    if rule not in existing.splitlines():
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        updated = f"{existing}{prefix}{rule}\n{CONTAINER_RUNTIME_HOME_REL}\n"
    _write_bytes_no_symlink(excl, updated.encode("utf-8"))


def _is_reserved_runtime_path_bytes(raw_path: bytes) -> bool:
    if not raw_path:
        return False
    first_seg = raw_path.split(b"/", 1)[0]
    reserved_b = CONTAINER_RUNTIME_HOME_REL.encode("utf-8")
    if first_seg.lower() == reserved_b.lower():
        return True
    decoded = first_seg.decode("utf-8", errors="surrogateescape")
    try:
        folded = unicodedata.normalize("NFKC", decoded).casefold()
    except ValueError:
        folded = decoded.lower()
    return folded == CONTAINER_RUNTIME_HOME_REL.casefold()


def _remove_case_insensitive_children(directory: Path, names_lower: set[str], *, keep_exact: str | None = None) -> None:
    if not directory.is_dir() or directory.is_symlink():
        return
    _ensure_dir_writable_no_follow(directory)
    for entry in list(os.scandir(directory)):
        if entry.name.lower() in names_lower and entry.name != keep_exact:
            _remove_path_no_follow(Path(entry.path))


def _exclude_runtime_home_in_git(repo_dir: Path) -> None:
    dot_git = repo_dir / ".git"
    if dot_git.is_symlink() or not dot_git.is_dir():
        return
    tracked = subprocess.run(
        [*_git_cmd_for_repo(repo_dir, pin_git_dir=True), "ls-files", "-z"],
        capture_output=True, env=_safe_host_git_env(), timeout=10.0,
    )
    if tracked.returncode != 0 or any(
        _is_reserved_runtime_path_bytes(p) for p in tracked.stdout.split(b"\x00") if p
    ):
        raise BackendError(
            f"Refusing container launch: reserved path {CONTAINER_RUNTIME_HOME_REL!r} is tracked or unreadable in git."
        )
    _write_runtime_home_exclude(dot_git)


def _is_git_like_entry_name(name: str) -> bool:
    if name.lower() == ".git":
        return True
    try:
        folded = unicodedata.normalize("NFKC", name).casefold()
    except ValueError:
        folded = name.lower()
    return folded == ".git"


_DEFAULT_SAFE_GIT_CONFIG = (
    b"[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n"
)
_SHA256_OBJECT_FORMAT_RE = re.compile(rb"(?im)^\s*objectformat\s*=\s*sha256\s*$")
_SHA256_GITDIR_PREFIX = "# ocx-sha256-gitdir: "
_ORIGIN_REF_PREFIX = "# ocx-origin-ref: "


def _build_safe_git_config(*, sha256_format: bool = False, worktree_rel: str | None = None) -> bytes:
    fmt_ver = 1 if sha256_format else 0
    lines = [
        "[core]",
        f"\trepositoryformatversion = {fmt_ver}",
        "\tfilemode = true",
        "\tbare = false",
    ]
    if worktree_rel and re.fullmatch(r"[A-Za-z0-9._/-]+", worktree_rel):
        lines.append(f"\tworktree = {worktree_rel}")
    if sha256_format:
        lines.extend(["[extensions]", "\tobjectformat = sha256"])
    return ("\n".join(lines) + "\n").encode("utf-8")


def _detect_sha256_git_meta_dir(meta_dir: Path) -> bool:
    if not meta_dir.is_dir() or meta_dir.is_symlink():
        return False
    cfg_file = meta_dir / "config"
    if cfg_file.is_file() and not cfg_file.is_symlink():
        try:
            if _SHA256_OBJECT_FORMAT_RE.search(cfg_file.read_bytes()):
                return True
        except OSError:
            pass
    objs = meta_dir / "objects"
    if objs.is_dir() and not objs.is_symlink():
        try:
            with os.scandir(objs) as outer_it:
                for sub in outer_it:
                    if len(sub.name) == 2 and sub.is_dir(follow_symlinks=False):
                        with os.scandir(sub.path) as inner_it:
                            for loose in inner_it:
                                if loose.is_file(follow_symlinks=False):
                                    if len(loose.name) == 62:
                                        return True
                                    if len(loose.name) == 38:
                                        return False
            pack_dir = objs / "pack"
            if pack_dir.is_dir() and not pack_dir.is_symlink():
                with os.scandir(pack_dir) as pack_it:
                    for pk in pack_it:
                        if pk.name.startswith("pack-") and pk.name.endswith(".pack") and pk.is_file(follow_symlinks=False):
                            if len(pk.name) == 74:
                                return True
                            if len(pk.name) == 50:
                                return False
        except OSError:
            pass
    return False


def _is_git_metadata_root(directory: Path) -> bool:
    if not directory.is_dir() or directory.is_symlink():
        return False
    head = directory / "HEAD"
    objs = directory / "objects"
    refs = directory / "refs"
    return (
        head.is_file() and not head.is_symlink()
        and objs.is_dir() and not objs.is_symlink()
        and refs.is_dir() and not refs.is_symlink()
    )


_SHALLOW_DIGEST_PREFIX = "# ocx-shallow-sha256: "


def _collect_origin_refs_for_gitdir(git_dir: Path) -> list[tuple[str, str]]:
    res = subprocess.run(
        [
            "git", *SAFE_GIT_FLAGS, f"--git-dir={git_dir}",
            "for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes/origin",
        ],
        capture_output=True, text=True, env=_safe_host_git_env(), timeout=5.0,
    )
    if res.returncode != 0:
        return []
    pairs: list[tuple[str, str]] = []
    for ln in res.stdout.splitlines():
        parts = ln.strip().split()
        if len(parts) == 2:
            pairs.append((parts[0], parts[1]))
    return pairs


def _collect_trusted_stage_metadata(dot_git: Path) -> bytes:
    if not dot_git.is_dir() or dot_git.is_symlink():
        return b""
    entries: list[str] = []
    top_shallow = dot_git / "shallow"
    if top_shallow.is_file() and not top_shallow.is_symlink():
        digest = hashlib.sha256(top_shallow.read_bytes()).hexdigest()
        entries.append(f"{_SHALLOW_DIGEST_PREFIX}.={digest}\n")
    if _detect_sha256_git_meta_dir(dot_git):
        entries.append(f"{_SHA256_GITDIR_PREFIX}.\n")
    for refname, oid in _collect_origin_refs_for_gitdir(dot_git):
        entries.append(f"{_ORIGIN_REF_PREFIX}.\t{refname}={oid}\n")
    modules_dir = dot_git / "modules"
    if modules_dir.is_dir() and not modules_dir.is_symlink():
        for m_root, m_dirnames, _ in os.walk(modules_dir, topdown=True, followlinks=False):
            mp = Path(m_root)
            if mp != modules_dir and _is_git_metadata_root(mp):
                rel_key = mp.relative_to(dot_git).as_posix()
                sp = mp / "shallow"
                if sp.is_file() and not sp.is_symlink():
                    digest = hashlib.sha256(sp.read_bytes()).hexdigest()
                    entries.append(f"{_SHALLOW_DIGEST_PREFIX}{rel_key}={digest}\n")
                if _detect_sha256_git_meta_dir(mp):
                    entries.append(f"{_SHA256_GITDIR_PREFIX}{rel_key}\n")
                for refname, oid in _collect_origin_refs_for_gitdir(mp):
                    entries.append(f"{_ORIGIN_REF_PREFIX}{rel_key}\t{refname}={oid}\n")
                m_dirnames[:] = [d for d in m_dirnames if d == "modules"]
    return "".join(entries).encode("utf-8")


def _parse_trusted_stage_metadata(
    trusted_config_bytes: bytes | None,
) -> tuple[dict[str, str], set[str], dict[tuple[str, str], str], bool]:
    digests: dict[str, str] = {}
    sha256_gitdirs: set[str] = set()
    origin_refs: dict[tuple[str, str], str] = {}
    legacy_root_allow = False
    if not trusted_config_bytes:
        return digests, sha256_gitdirs, origin_refs, False
    if SHALLOW_HOST_MARKER in trusted_config_bytes:
        legacy_root_allow = True
    text = trusted_config_bytes.decode("utf-8", errors="replace")
    for line in text.splitlines():
        if line.startswith(_SHALLOW_DIGEST_PREFIX):
            rest = line[len(_SHALLOW_DIGEST_PREFIX):].strip()
            if "=" in rest:
                k, v = rest.rsplit("=", 1)
                digests[k] = v
        elif line.startswith(_SHA256_GITDIR_PREFIX):
            rel = line[len(_SHA256_GITDIR_PREFIX):].strip()
            if rel:
                sha256_gitdirs.add(rel)
        elif line.startswith(_ORIGIN_REF_PREFIX):
            rest = line[len(_ORIGIN_REF_PREFIX):]
            if "\t" in rest and "=" in rest:
                gkey, ref_eq = rest.split("\t", 1)
                rname, roid = ref_eq.rsplit("=", 1)
                origin_refs[(gkey.strip(), rname.strip())] = roid.strip()
    return digests, sha256_gitdirs, origin_refs, legacy_root_allow


def _is_shallow_file_trusted(
    shallow_path: Path,
    meta_rel_key: str | None,
    trusted_digests: dict[str, str],
    legacy_root_allow: bool,
) -> bool:
    if shallow_path.is_symlink() or not shallow_path.is_file():
        return False
    if meta_rel_key is not None and meta_rel_key in trusted_digests:
        actual = hashlib.sha256(shallow_path.read_bytes()).hexdigest()
        return actual == trusted_digests[meta_rel_key]
    if meta_rel_key == "." and legacy_root_allow and not trusted_digests:
        return True
    return False


def _sanitize_git_meta_dir(
    meta_dir: Path,
    *,
    cfg_bytes: bytes | None,
    worktree_rel: str | None = None,
    root_dot_git: Path | None,
    trusted_shallow_digests: dict[str, str],
    trusted_sha256_gitdirs: set[str],
    legacy_root_shallow: bool,
    write_exclude: bool,
) -> None:
    _ensure_dir_writable_no_follow(meta_dir)
    detected_sha256 = _detect_sha256_git_meta_dir(meta_dir)
    _remove_case_insensitive_children(
        meta_dir, {"commondir", "gitdir", "config.worktree", "hooks", "config"}
    )

    meta_rel_key: str | None = None
    if root_dot_git is not None:
        real_root = os.path.realpath(root_dot_git)
        real_meta = os.path.realpath(meta_dir)
        if real_meta == real_root:
            meta_rel_key = "."
        elif real_meta.startswith(real_root.rstrip(os.sep) + os.sep):
            meta_rel_key = Path(real_meta).relative_to(Path(real_root)).as_posix()

    for dg_entry in list(os.scandir(meta_dir)):
        lname = dg_entry.name.lower()
        sp = Path(dg_entry.path)
        if lname == "shallow":
            if dg_entry.name != "shallow" or not _is_shallow_file_trusted(
                sp, meta_rel_key, trusted_shallow_digests, legacy_root_shallow
            ):
                raise BackendError(f"Untrusted container workspace introduced or modified .git/shallow at {meta_dir}")
        elif lname == "modules":
            if dg_entry.name != "modules" or sp.is_symlink() or not sp.is_dir():
                raise BackendError(
                    f"Untrusted container workspace planted invalid .git/modules metadata at {sp}"
                )

    for dg_entry in list(os.scandir(meta_dir)):
        lname = dg_entry.name.lower()
        ep = Path(dg_entry.path)
        if lname == "info":
            if ep.is_symlink() or not ep.is_dir():
                _remove_path_no_follow(ep)
            else:
                drop_info = {"attributes", "grafts", "exclude"} if write_exclude else {"attributes", "grafts"}
                _remove_case_insensitive_children(ep, drop_info)
        elif lname == "objects":
            if ep.is_symlink():
                raise BackendError(f"Untrusted container workspace replaced .git/objects with a symlink at {meta_dir}")
            if ep.is_dir():
                _ensure_dir_writable_no_follow(ep)
                for obj_entry in list(os.scandir(ep)):
                    if obj_entry.name.lower() == "info":
                        oip = Path(obj_entry.path)
                        if oip.is_symlink() or not oip.is_dir():
                            _remove_path_no_follow(oip)
                        else:
                            _remove_case_insensitive_children(oip, {"alternates", "http-alternates"})
        elif lname == "refs":
            if ep.is_symlink():
                raise BackendError(f"Untrusted container workspace replaced .git/refs with a symlink at {meta_dir}")
            if ep.is_dir():
                _remove_case_insensitive_children(ep, {"replace"})

    is_sha256 = detected_sha256 or (meta_rel_key is not None and meta_rel_key in trusted_sha256_gitdirs)
    effective_cfg = (
        cfg_bytes
        if cfg_bytes is not None
        else _build_safe_git_config(sha256_format=is_sha256, worktree_rel=worktree_rel)
    )
    _write_bytes_no_symlink(meta_dir / "config", effective_cfg)
    if write_exclude:
        _write_runtime_home_exclude(meta_dir)

    modules_dir = meta_dir / "modules"
    if os.path.lexists(modules_dir):
        _ensure_dir_writable_no_follow(modules_dir)
        mod_dirs_to_sanitize: list[Path] = []
        for m_root, m_dirnames, m_filenames in os.walk(
            modules_dir, topdown=True, followlinks=False, onerror=_raise_untrusted_walk_error
        ):
            mp = Path(m_root)
            for entry_name in (*m_dirnames, *m_filenames):
                cand = mp / entry_name
                if os.path.islink(cand):
                    raise BackendError(
                        f"Untrusted container workspace planted symlink inside .git/modules: {cand}"
                    )
            if mp != modules_dir and _is_git_metadata_root(mp):
                mod_dirs_to_sanitize.append(mp)
                m_dirnames[:] = [d for d in m_dirnames if d == "modules"]
            else:
                for fname in list(m_filenames):
                    if fname.lower() in {"config", "commondir", "gitdir", "config.worktree", "shallow"}:
                        _remove_path_no_follow(mp / fname)
            for dname in m_dirnames:
                _ensure_dir_writable_no_follow(mp / dname)
        for mod_meta in mod_dirs_to_sanitize:
            if mod_meta.is_dir() and not mod_meta.is_symlink():
                _sanitize_git_meta_dir(
                    mod_meta,
                    cfg_bytes=None,
                    root_dot_git=root_dot_git,
                    trusted_shallow_digests=trusted_shallow_digests,
                    trusted_sha256_gitdirs=trusted_sha256_gitdirs,
                    legacy_root_shallow=False,
                    write_exclude=False,
                )

    for walk_root, dirnames, filenames in os.walk(
        meta_dir, topdown=True, followlinks=False, onerror=_raise_untrusted_walk_error
    ):
        root_path = Path(walk_root)
        for entry_name in (*dirnames, *filenames):
            candidate = root_path / entry_name
            if os.path.islink(candidate):
                raise BackendError(
                    f"Untrusted container workspace planted symlink inside .git metadata: {candidate}"
                )
        for dname in dirnames:
            _ensure_dir_writable_no_follow(root_path / dname)


def _validate_and_sanitize_submodule_gitfile(
    git_file: Path,
    repo_dir: Path,
    trusted_shallow_digests: dict[str, str],
    trusted_sha256_gitdirs: set[str],
) -> None:
    if git_file.name != ".git" or os.path.islink(git_file):
        raise BackendError(
            f"Untrusted container workspace planted nested non-directory .git metadata at {git_file}"
        )
    st = os.lstat(git_file)
    if not stat.S_ISREG(st.st_mode) or st.st_size > 4096:
        raise BackendError(
            f"Untrusted container workspace planted nested non-directory .git metadata at {git_file}"
        )
    try:
        raw_text = git_file.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise BackendError(
            f"Untrusted container workspace planted unreadable nested .git metadata at {git_file}"
        ) from exc
    lines = raw_text.splitlines()
    if len(lines) != 1 or not lines[0].startswith("gitdir:"):
        raise BackendError(
            f"Untrusted container workspace planted nested non-directory .git metadata at {git_file}"
        )
    raw_target = lines[0][len("gitdir:"):].strip()
    if not raw_target:
        raise BackendError(
            f"Untrusted container workspace planted empty nested .git pointer at {git_file}"
        )
    modules_root = repo_dir / ".git" / "modules"
    if not modules_root.is_dir() or modules_root.is_symlink():
        raise BackendError(
            f"Untrusted container workspace planted nested non-directory .git metadata at {git_file}"
        )
    sub_dir = git_file.parent
    candidate_target = (sub_dir / raw_target) if not os.path.isabs(raw_target) else Path(raw_target)
    real_modules_root = os.path.realpath(modules_root)
    real_target = os.path.realpath(candidate_target)
    mod_prefix = real_modules_root.rstrip(os.sep) + os.sep
    if (
        not real_target.startswith(mod_prefix)
        or not _is_git_metadata_root(Path(real_target))
    ):
        raise BackendError(
            f"Untrusted container workspace planted nested non-directory .git metadata at {git_file}"
        )
    real_sub_dir = os.path.realpath(sub_dir)
    rel_wt = os.path.relpath(real_sub_dir, real_target).replace(os.sep, "/")
    _sanitize_git_meta_dir(
        Path(real_target),
        cfg_bytes=None,
        worktree_rel=rel_wt,
        root_dot_git=repo_dir / ".git",
        trusted_shallow_digests=trusted_shallow_digests,
        trusted_sha256_gitdirs=trusted_sha256_gitdirs,
        legacy_root_shallow=False,
        write_exclude=False,
    )


def _sanitize_untrusted_git_dir(
    repo_dir: Path,
    trusted_config_bytes: bytes | None = None,
    *,
    require_git_dir: bool = False,
    _scan_nested_worktree: bool = True,
) -> None:
    """Neutralize worker-writable .git redirections, case-aliases, submodules, config, hooks, alternates, and symlinks."""
    if repo_dir.is_dir() and not repo_dir.is_symlink():
        for top_entry in list(os.scandir(repo_dir)):
            if _is_git_like_entry_name(top_entry.name) and top_entry.name != ".git":
                raise BackendError(
                    f"Untrusted container workspace planted case-aliased .git metadata at {top_entry.path}"
                )

    trusted_shallow_digests, trusted_sha256_gitdirs, _, legacy_root_shallow = _parse_trusted_stage_metadata(
        trusted_config_bytes
    )
    dot_git = repo_dir / ".git"
    if dot_git.is_symlink():
        raise BackendError(f"Untrusted container workspace replaced .git with a symlink at {repo_dir}")
    if not os.path.lexists(dot_git):
        if require_git_dir:
            raise BackendError(f"Untrusted container workspace removed .git directory at {repo_dir}")
    elif not dot_git.is_dir():
        raise BackendError(
            f"Untrusted container workspace replaced .git directory with non-directory metadata at {repo_dir}"
        )
    else:
        _sanitize_git_meta_dir(
            dot_git,
            cfg_bytes=trusted_config_bytes,
            root_dot_git=dot_git if _scan_nested_worktree else None,
            trusted_shallow_digests=trusted_shallow_digests,
            trusted_sha256_gitdirs=trusted_sha256_gitdirs,
            legacy_root_shallow=legacy_root_shallow,
            write_exclude=True,
        )

    if _scan_nested_worktree and repo_dir.is_dir() and not repo_dir.is_symlink():
        _ensure_dir_writable_no_follow(repo_dir)
        for walk_root, dirnames, filenames in os.walk(
            repo_dir, topdown=True, followlinks=False, onerror=_raise_untrusted_walk_error
        ):
            root_path = Path(walk_root)
            if root_path == repo_dir:
                next_top_dirs: list[str] = []
                for d in dirnames:
                    if d == ".git" or os.path.islink(root_path / d):
                        continue
                    _ensure_dir_writable_no_follow(root_path / d)
                    next_top_dirs.append(d)
                dirnames[:] = next_top_dirs
                continue

            sanitized_exact_nested = False
            for fname in filenames:
                if _is_git_like_entry_name(fname):
                    _validate_and_sanitize_submodule_gitfile(
                        root_path / fname, repo_dir, trusted_shallow_digests, trusted_sha256_gitdirs
                    )
                    sanitized_exact_nested = True

            git_dirs = [d for d in dirnames if _is_git_like_entry_name(d)]
            for gd in git_dirs:
                nested_git_dir = root_path / gd
                if os.path.islink(nested_git_dir) or gd != ".git":
                    raise BackendError(
                        f"Untrusted container workspace planted nested case-aliased or symlinked .git metadata at {nested_git_dir}"
                    )
                _sanitize_untrusted_git_dir(
                    root_path,
                    trusted_config_bytes=None,
                    require_git_dir=True,
                    _scan_nested_worktree=False,
                )
                sanitized_exact_nested = True
                dirnames.remove(gd)

            if not sanitized_exact_nested and os.path.lexists(root_path / ".git"):
                raise BackendError(
                    f"Untrusted container workspace planted filesystem-aliased .git metadata under {root_path}"
                )

            next_nested_dirs: list[str] = []
            for d in dirnames:
                if os.path.islink(root_path / d):
                    continue
                _ensure_dir_writable_no_follow(root_path / d)
                next_nested_dirs.append(d)
            dirnames[:] = next_nested_dirs


def _verify_no_reserved_paths_in_range(
    repo_dir: Path,
    old_sha: str,
    new_sha: str,
    *,
    pin_git_dir: bool,
    staging_dir: Path,
) -> None:
    rev_range = f"{old_sha}..{new_sha}" if old_sha else new_sha
    git_prefix = _git_cmd_for_repo(repo_dir, pin_git_dir=pin_git_dir)
    revs = subprocess.run(
        [*git_prefix, "rev-list", rev_range, "--"],
        capture_output=True, text=True, env=_safe_host_git_env(), timeout=15.0,
    )
    if revs.returncode != 0:
        raise BackendError(
            f"Failed inspecting container commit history; preserved recovery stage at {staging_dir}: "
            f"{revs.stderr.strip()}"
        )
    commits = [c.strip() for c in revs.stdout.splitlines() if c.strip()]
    for commit_sha in commits:
        tree_res = subprocess.run(
            [*git_prefix, "ls-tree", "-z", commit_sha],
            capture_output=True, env=_safe_host_git_env(), timeout=10.0,
        )
        if tree_res.returncode != 0:
            raise BackendError(
                f"Failed inspecting container commit tree {commit_sha[:8]}; preserved recovery stage at {staging_dir}: "
                f"{tree_res.stderr.decode('utf-8', errors='replace').strip()}"
            )
        for entry in tree_res.stdout.split(b"\x00"):
            if not entry or b"\t" not in entry:
                continue
            _, entry_name = entry.split(b"\t", 1)
            if _is_reserved_runtime_path_bytes(entry_name):
                decoded_name = entry_name.decode("utf-8", errors="surrogateescape")
                raise BackendError(
                    f"Refusing to import container history containing runtime artifacts "
                    f"([{decoded_name!r}]); stage preserved at {staging_dir}"
                )

    history_paths = subprocess.run(
        [*git_prefix, "log", "-m", "--root", "--format=", "--name-only", "-z", rev_range, "--"],
        capture_output=True, env=_safe_host_git_env(), timeout=15.0,
    )
    if history_paths.returncode != 0:
        raise BackendError(
            f"Failed inspecting container commit history; preserved recovery stage at {staging_dir}: "
            f"{history_paths.stderr.decode('utf-8', errors='replace').strip()}"
        )
    leaked = [
        raw.decode("utf-8", errors="surrogateescape")
        for raw in history_paths.stdout.split(b"\x00")
        if raw and _is_reserved_runtime_path_bytes(raw)
    ]
    if leaked:
        raise BackendError(
            f"Refusing to import container history containing runtime artifacts ({leaked[:3]}); stage preserved at {staging_dir}"
        )


def prepare_container_workspace(host_cwd: Path) -> tuple[Path, Path | None, str | None, bytes | None]:
    """Stage a disposable standalone git clone for BOTH linked worktrees and ordinary git repos."""
    cwd = Path(os.path.abspath(host_cwd))
    dot_git = cwd / ".git"
    if not dot_git.exists() and not dot_git.is_symlink():
        return cwd, None, None, None

    top = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "-C", str(cwd), "rev-parse", "--git-common-dir"],
        capture_output=True, text=True, env=_safe_host_git_env(), timeout=10.0,
    )
    if top.returncode != 0:
        raise BackendError(f"Cannot resolve git common dir for workspace {cwd}: {top.stderr.strip()}")
    common_git = Path(os.path.abspath(cwd / top.stdout.strip()))
    repo_root = common_git.parent if common_git.name == ".git" else common_git

    sym = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "-C", str(cwd), "symbolic-ref", "--quiet", "--short", "HEAD"],
        capture_output=True, text=True, env=_safe_host_git_env(), timeout=5.0,
    )
    branch = sym.stdout.strip() if (sym.returncode == 0 and sym.stdout.strip()) else None
    head_sha = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "-C", str(cwd), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True, text=True, env=_safe_host_git_env(), timeout=5.0,
    )
    if head_sha.returncode != 0:
        raise BackendError(f"Cannot resolve HEAD for workspace {cwd}")

    dirty_preflight = subprocess.run(
        [
            "git", *SAFE_GIT_FLAGS, "-C", str(cwd),
            "--no-optional-locks", "status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none",
        ],
        capture_output=True, env=_safe_host_git_env(), timeout=10.0,
    )
    if dirty_preflight.returncode != 0:
        raise BackendError(
            f"Cannot inspect git worktree status for {cwd}: "
            f"{dirty_preflight.stderr.decode('utf-8', errors='replace').strip()}"
        )
    if dirty_preflight.stdout.strip(b"\x00"):
        raise BackendError(
            f"Refusing container launch on dirty git workspace {cwd}: "
            "commit, stash, or clean local modifications and untracked files first."
        )

    staging_dir = cwd.parent / f".ocx-cstage-{cwd.name}-{uuid.uuid4().hex[:8]}"
    clone_res = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "clone", "--no-hardlinks", "--dissociate", "--quiet", str(repo_root), str(staging_dir)],
        capture_output=True, text=True, env=_safe_host_git_env(), timeout=60.0,
    )
    if clone_res.returncode != 0:
        raise BackendError(f"Failed staging standalone container git repo: {clone_res.stderr.strip()}")

    target_sha = head_sha.stdout.strip()
    subprocess.run(
        [*_git_cmd_for_repo(staging_dir, pin_git_dir=True), "fetch", "--quiet", str(cwd), "HEAD"],
        capture_output=True, env=_safe_host_git_env(), timeout=30.0,
    )
    checkout_args = (
        [*_git_cmd_for_repo(staging_dir, pin_git_dir=True), "checkout", "-B", branch, "FETCH_HEAD"]
        if branch
        else [*_git_cmd_for_repo(staging_dir, pin_git_dir=True), "checkout", "--detach", "FETCH_HEAD"]
    )
    co = subprocess.run(checkout_args, capture_output=True, text=True, env=_safe_host_git_env(), timeout=15.0)
    if co.returncode != 0:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise BackendError(f"Failed checking out {target_sha[:8]} in container stage: {co.stderr.strip()}")

    subprocess.run([*_git_cmd_for_repo(staging_dir, pin_git_dir=True), "config", "user.name", "OCX Worker"], capture_output=True, env=_safe_host_git_env())
    subprocess.run([*_git_cmd_for_repo(staging_dir, pin_git_dir=True), "config", "user.email", "ocx-worker@local"], capture_output=True, env=_safe_host_git_env())
    _remove_path_no_follow(staging_dir / ".git" / "hooks")
    _exclude_runtime_home_in_git(staging_dir)
    try:
        _stage_initialized_submodules_recursive(cwd, staging_dir, staging_dir / ".git")
    except BaseException:
        _remove_path_no_follow(staging_dir)
        raise
    stage_meta = _collect_trusted_stage_metadata(staging_dir / ".git")
    trusted_cfg = (staging_dir / ".git" / "config").read_bytes() + stage_meta
    return staging_dir, cwd, branch, trusted_cfg


def _stage_initialized_submodules_recursive(
    src_worktree: Path,
    dst_worktree: Path,
    dst_git_dir: Path,
) -> None:
    ls_res = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "-C", str(src_worktree), "ls-files", "-s", "-z"],
        capture_output=True, env=_safe_host_git_env(), timeout=10.0,
    )
    if ls_res.returncode != 0:
        raise BackendError(
            f"Cannot inspect submodule index entries in {src_worktree}: "
            f"{ls_res.stderr.decode('utf-8', errors='replace').strip()}"
        )
    for raw_entry in ls_res.stdout.split(b"\x00"):
        if not raw_entry or b"\t" not in raw_entry:
            continue
        meta_b, path_b = raw_entry.split(b"\t", 1)
        meta_parts = meta_b.decode("ascii", errors="replace").split()
        if not meta_parts or meta_parts[0] != "160000":
            continue
        sub_rel = path_b.decode("utf-8", errors="surrogateescape")
        rel_parts = Path(sub_rel).parts
        if not rel_parts or os.path.isabs(sub_rel) or ".." in rel_parts:
            raise BackendError(f"Unsafe submodule path {sub_rel!r} in {src_worktree}")
        host_sub = src_worktree / sub_rel
        if not os.path.lexists(host_sub / ".git"):
            continue
        sub_dirty = subprocess.run(
            [
                "git", *SAFE_GIT_FLAGS, "-C", str(host_sub),
                "--no-optional-locks", "status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none",
            ],
            capture_output=True, env=_safe_host_git_env(), timeout=10.0,
        )
        if sub_dirty.returncode != 0 or sub_dirty.stdout.strip(b"\x00"):
            raise BackendError(
                f"Refusing container launch on dirty git submodule {host_sub}: "
                "commit, stash, or clean local modifications and untracked files first."
            )
        sub_sym = subprocess.run(
            ["git", *SAFE_GIT_FLAGS, "-C", str(host_sub), "symbolic-ref", "--quiet", "--short", "HEAD"],
            capture_output=True, text=True, env=_safe_host_git_env(), timeout=5.0,
        )
        sub_branch = sub_sym.stdout.strip() if (sub_sym.returncode == 0 and sub_sym.stdout.strip()) else None
        sub_head = subprocess.run(
            ["git", *SAFE_GIT_FLAGS, "-C", str(host_sub), "rev-parse", "--verify", "HEAD^{commit}"],
            capture_output=True, text=True, env=_safe_host_git_env(), timeout=5.0,
        )
        if sub_head.returncode != 0:
            raise BackendError(f"Cannot resolve submodule HEAD at {host_sub}")

        stage_sub = dst_worktree / sub_rel
        _remove_path_no_follow(stage_sub)
        stage_sub.parent.mkdir(parents=True, exist_ok=True)
        mod_git = dst_git_dir / "modules" / sub_rel
        _remove_path_no_follow(mod_git)
        mod_git.parent.mkdir(parents=True, exist_ok=True)

        sub_clone = subprocess.run(
            [
                "git", *SAFE_GIT_FLAGS, "clone", "--no-hardlinks", "--dissociate", "--quiet",
                f"--separate-git-dir={mod_git}", str(host_sub), str(stage_sub),
            ],
            capture_output=True, text=True, env=_safe_host_git_env(), timeout=60.0,
        )
        if sub_clone.returncode != 0:
            raise BackendError(
                f"Failed staging initialized submodule {sub_rel!r}: {sub_clone.stderr.strip()}"
            )
        subprocess.run(
            ["git", *SAFE_GIT_FLAGS, f"--git-dir={mod_git}", f"--work-tree={stage_sub}", "fetch", "--quiet", str(host_sub), "HEAD"],
            capture_output=True, env=_safe_host_git_env(), timeout=30.0,
        )
        sub_co_args = (
            ["git", *SAFE_GIT_FLAGS, f"--git-dir={mod_git}", f"--work-tree={stage_sub}", "checkout", "--quiet", "-B", sub_branch, "FETCH_HEAD"]
            if sub_branch
            else ["git", *SAFE_GIT_FLAGS, f"--git-dir={mod_git}", f"--work-tree={stage_sub}", "checkout", "--quiet", "--detach", "FETCH_HEAD"]
        )
        sub_co = subprocess.run(sub_co_args, capture_output=True, text=True, env=_safe_host_git_env(), timeout=15.0)
        if sub_co.returncode != 0:
            raise BackendError(
                f"Failed checking out submodule {sub_rel!r} HEAD in stage: {sub_co.stderr.strip()}"
            )
        rel_gitdir = os.path.relpath(os.path.realpath(mod_git), os.path.realpath(stage_sub)).replace(os.sep, "/")
        _write_bytes_no_symlink(stage_sub / ".git", f"gitdir: {rel_gitdir}\n".encode("utf-8"))
        sub_is_sha256 = _detect_sha256_git_meta_dir(mod_git)
        rel_wt = os.path.relpath(os.path.realpath(stage_sub), os.path.realpath(mod_git)).replace(os.sep, "/")
        mod_cfg = _build_safe_git_config(sha256_format=sub_is_sha256, worktree_rel=rel_wt)
        _remove_path_no_follow(mod_git / "hooks")
        _write_bytes_no_symlink(mod_git / "config", mod_cfg)
        _stage_initialized_submodules_recursive(host_sub, stage_sub, mod_git)


def _is_git_tree_dirty(repo_dir: Path, trusted_config_bytes: bytes | None = None) -> bool:
    _sanitize_untrusted_git_dir(repo_dir, trusted_config_bytes, require_git_dir=True)
    st = subprocess.run(
        [
            *_git_cmd_for_repo(repo_dir, pin_git_dir=True),
            "--no-optional-locks", "status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none",
        ],
        capture_output=True, env=_safe_host_git_env(), timeout=10.0,
    )
    if st.returncode != 0 or bool(st.stdout.strip(b"\x00")):
        return True
    for walk_root, dirnames, filenames in os.walk(
        repo_dir, topdown=True, followlinks=False, onerror=_raise_untrusted_walk_error
    ):
        rp = Path(walk_root)
        if rp == repo_dir:
            dirnames[:] = [d for d in dirnames if d != ".git" and not os.path.islink(rp / d)]
            continue
        if ".git" in dirnames or ".git" in filenames:
            sub_st = subprocess.run(
                [
                    "git", *SAFE_GIT_FLAGS, "-C", str(rp),
                    "--no-optional-locks", "status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none",
                ],
                capture_output=True, env=_safe_host_git_env(), timeout=10.0,
            )
            if sub_st.returncode != 0 or bool(sub_st.stdout.strip(b"\x00")):
                return True
            if ".git" in dirnames:
                dirnames.remove(".git")
        dirnames[:] = [d for d in dirnames if not os.path.islink(rp / d)]
    return False


def _collect_ref_map(repo_path: Path) -> dict[str, str] | None:
    res = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "-C", str(repo_path), "for-each-ref", "--format=%(refname) %(objectname)"],
        capture_output=True, text=True, env=_safe_host_git_env(), timeout=10.0,
    )
    if res.returncode != 0:
        return None
    out: dict[str, str] = {}
    for line in res.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) == 2:
            out[parts[0]] = parts[1]
    return out


def _submodule_has_unimported_objects(
    stage_sub: Path,
    host_sub: Path,
    *,
    gitdir_rel_key: str | None = None,
    baseline_origin_refs: dict[tuple[str, str], str] | None = None,
) -> bool:
    st_head = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "-C", str(stage_sub), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True, text=True, env=_safe_host_git_env(), timeout=5.0,
    )
    ho_head = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "-C", str(host_sub), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True, text=True, env=_safe_host_git_env(), timeout=5.0,
    )
    if st_head.returncode != 0 or ho_head.returncode != 0:
        return True
    if st_head.stdout.strip() != ho_head.stdout.strip():
        return True

    stage_refs = _collect_ref_map(stage_sub)
    host_refs = _collect_ref_map(host_sub)
    if stage_refs is None or host_refs is None:
        return True
    for refname, oid in stage_refs.items():
        if (
            refname.startswith("refs/remotes/origin/")
            and gitdir_rel_key is not None
            and baseline_origin_refs is not None
            and baseline_origin_refs.get((gitdir_rel_key, refname)) == oid
        ):
            continue
        if host_refs.get(refname) != oid:
            return True

    revs = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "-C", str(stage_sub), "rev-list", "--all", "--reflog"],
        capture_output=True, text=True, env=_safe_host_git_env(), timeout=10.0,
    )
    if revs.returncode != 0:
        return True
    rev_oids = sorted({oid.strip() for oid in revs.stdout.splitlines() if oid.strip()})
    all_oids = sorted(set(rev_oids) | set(stage_refs.values()))
    if not all_oids:
        return False

    check_res = subprocess.run(
        ["git", *SAFE_GIT_FLAGS, "-C", str(host_sub), "cat-file", "--batch-check"],
        input="".join(f"{oid}\n" for oid in all_oids).encode("ascii", errors="replace"),
        capture_output=True, env=_safe_host_git_env(), timeout=10.0,
    )
    if check_res.returncode != 0 or any(line.endswith(b" missing") for line in check_res.stdout.splitlines()):
        return True

    if rev_oids:
        unreach = subprocess.run(
            ["git", *SAFE_GIT_FLAGS, "-C", str(host_sub), "rev-list", "--stdin", "--not", "--all", "HEAD"],
            input="".join(f"{oid}\n" for oid in rev_oids),
            capture_output=True, text=True, env=_safe_host_git_env(), timeout=10.0,
        )
        if unreach.returncode != 0 or bool(unreach.stdout.strip()):
            return True
    return False


def _stage_has_unimported_nested_repos(
    staging_dir: Path,
    linked_worktree: Path,
    trusted_config_bytes: bytes | None = None,
) -> bool:
    _, _, baseline_origin_refs, _ = _parse_trusted_stage_metadata(trusted_config_bytes)
    if _submodule_has_unimported_objects(
        staging_dir,
        linked_worktree,
        gitdir_rel_key=".",
        baseline_origin_refs=baseline_origin_refs,
    ):
        return True
    real_root_dot_git = os.path.realpath(staging_dir / ".git")
    matched_mod_roots: set[str] = set()
    for walk_root, dirnames, filenames in os.walk(
        staging_dir, topdown=True, followlinks=False, onerror=_raise_untrusted_walk_error
    ):
        rp = Path(walk_root)
        if rp == staging_dir:
            dirnames[:] = [d for d in dirnames if d != ".git" and not os.path.islink(rp / d)]
            continue
        if ".git" in dirnames:
            return True
        if ".git" in filenames:
            git_ptr = rp / ".git"
            try:
                ptr_line = git_ptr.read_text(encoding="utf-8").strip()
            except OSError:
                return True
            if not ptr_line.startswith("gitdir:"):
                return True
            raw_t = ptr_line[len("gitdir:"):].strip()
            mod_target = os.path.realpath((rp / raw_t) if not os.path.isabs(raw_t) else Path(raw_t))
            matched_mod_roots.add(mod_target)
            mod_rel_key: str | None = None
            if mod_target.startswith(real_root_dot_git.rstrip(os.sep) + os.sep):
                mod_rel_key = Path(mod_target).relative_to(Path(real_root_dot_git)).as_posix()
            rel_sub = rp.relative_to(staging_dir)
            host_sub = linked_worktree / rel_sub
            if not os.path.lexists(host_sub / ".git"):
                return True
            if _submodule_has_unimported_objects(
                rp,
                host_sub,
                gitdir_rel_key=mod_rel_key,
                baseline_origin_refs=baseline_origin_refs,
            ):
                return True
        dirnames[:] = [d for d in dirnames if not os.path.islink(rp / d)]

    modules_root = staging_dir / ".git" / "modules"
    if modules_root.is_dir() and not modules_root.is_symlink():
        for m_root, m_dirnames, _ in os.walk(
            modules_root, topdown=True, followlinks=False, onerror=_raise_untrusted_walk_error
        ):
            mp = Path(m_root)
            if mp != modules_root and _is_git_metadata_root(mp):
                if os.path.realpath(mp) not in matched_mod_roots:
                    return True
                m_dirnames[:] = [d for d in m_dirnames if d == "modules"]
    return False


def sync_container_workspace(
    staging_dir: Path,
    linked_worktree: Path,
    branch: str | None = None,
    *,
    allow_cleanup: bool = True,
    trusted_config_bytes: bytes | None = None,
) -> tuple[str | None, bool]:
    if not staging_dir.is_dir() or staging_dir.is_symlink() or not linked_worktree.is_dir():
        return None, False

    _sanitize_untrusted_git_dir(staging_dir, trusted_config_bytes, require_git_dir=True)

    stage_head = subprocess.run(
        [*_git_cmd_for_repo(staging_dir, pin_git_dir=True), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True, text=True, env=_safe_host_git_env(), timeout=5.0,
    )
    if stage_head.returncode != 0:
        raise BackendError(f"Corrupted container stage git HEAD; preserved stage at {staging_dir}")
    new_sha = stage_head.stdout.strip()

    wt_head = subprocess.run(
        [*_git_cmd_for_repo(linked_worktree, pin_git_dir=False), "rev-parse", "--verify", "HEAD^{commit}"],
        capture_output=True, text=True, env=_safe_host_git_env(), timeout=5.0,
    )
    old_sha = wt_head.stdout.strip() if wt_head.returncode == 0 else ""

    if new_sha != old_sha:
        _verify_no_reserved_paths_in_range(
            staging_dir, old_sha, new_sha, pin_git_dir=True, staging_dir=staging_dir
        )

        fetch = subprocess.run(
            [
                *_git_cmd_for_repo(linked_worktree, pin_git_dir=False),
                "fetch", "--no-tags", "--no-recurse-submodules", "--quiet",
                str(staging_dir / ".git"), new_sha,
            ],
            capture_output=True, text=True, env=_safe_host_git_env(), timeout=30.0,
        )
        if fetch.returncode != 0:
            raise BackendError(
                f"Failed fetching container commits; preserved recovery stage at {staging_dir}: {fetch.stderr.strip()}"
            )

        _verify_no_reserved_paths_in_range(
            linked_worktree, old_sha, "FETCH_HEAD", pin_git_dir=False, staging_dir=staging_dir
        )

        ff = subprocess.run(
            [*_git_cmd_for_repo(linked_worktree, pin_git_dir=False), "merge", "--ff-only", "FETCH_HEAD"],
            capture_output=True, text=True, env=_safe_host_git_env(), timeout=15.0,
        )
        if ff.returncode != 0:
            raise BackendError(
                f"Container commits diverged from host worktree; preserved recovery stage at {staging_dir}: {ff.stderr.strip()}"
            )

    dirty = _is_git_tree_dirty(staging_dir, trusted_config_bytes)
    if dirty or _stage_has_unimported_nested_repos(staging_dir, linked_worktree, trusted_config_bytes) or not allow_cleanup:
        return new_sha, False

    _remove_path_no_follow(staging_dir)
    return new_sha, True


_CONTAINER_CLAUDE_UPSERT = """
INSERT INTO token_turns (
    turn_key, ts, harness, session_id, cwd, project, task_id, role, model,
    input_tokens, cache_create_tokens, cache_read_tokens,
    output_tokens, reasoning_tokens, total_tokens
) VALUES (?, ?, ?, ?, ?, ?, ?, 'executor', ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(turn_key) DO UPDATE SET
    input_tokens = MAX(token_turns.input_tokens, excluded.input_tokens),
    cache_create_tokens = MAX(token_turns.cache_create_tokens, excluded.cache_create_tokens),
    cache_read_tokens = MAX(token_turns.cache_read_tokens, excluded.cache_read_tokens),
    output_tokens = MAX(token_turns.output_tokens, excluded.output_tokens),
    reasoning_tokens = MAX(token_turns.reasoning_tokens, excluded.reasoning_tokens),
    total_tokens = MAX(
        token_turns.total_tokens,
        excluded.total_tokens,
        MAX(token_turns.input_tokens, excluded.input_tokens)
        + MAX(token_turns.cache_create_tokens, excluded.cache_create_tokens)
        + MAX(token_turns.cache_read_tokens, excluded.cache_read_tokens)
        + MAX(token_turns.output_tokens, excluded.output_tokens)
    ),
    model = CASE WHEN excluded.model != 'unknown' THEN excluded.model ELSE token_turns.model END,
    ts = MAX(token_turns.ts, excluded.ts)
WHERE token_turns.project IS excluded.project
  AND token_turns.task_id IS excluded.task_id
  AND token_turns.role = 'executor'
"""

_CONTAINER_CODEX_UPSERT = """
INSERT INTO token_turns (
    turn_key, ts, harness, session_id, cwd, project, task_id, role, model,
    input_tokens, cache_create_tokens, cache_read_tokens,
    output_tokens, reasoning_tokens, total_tokens
) VALUES (?, ?, ?, ?, ?, ?, ?, 'executor', ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(turn_key) DO UPDATE SET
    session_id = excluded.session_id,
    ts = MAX(token_turns.ts, excluded.ts),
    model = CASE WHEN excluded.model != 'unknown' THEN excluded.model ELSE token_turns.model END,
    input_tokens = excluded.input_tokens,
    cache_create_tokens = excluded.cache_create_tokens,
    cache_read_tokens = excluded.cache_read_tokens,
    output_tokens = excluded.output_tokens,
    reasoning_tokens = excluded.reasoning_tokens,
    total_tokens = MAX(token_turns.total_tokens, excluded.total_tokens)
WHERE excluded.total_tokens >= token_turns.total_tokens
  AND token_turns.project IS excluded.project
  AND token_turns.task_id IS excluded.task_id
  AND token_turns.role = 'executor'
"""


def _scrub_untrusted_runtime_home(runtime_home: Path) -> bool:
    """Ensure runtime_home is a real directory and remove all nested symlinks or non-regular files before parsing."""
    if not os.path.lexists(runtime_home):
        return False
    st = os.lstat(runtime_home)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        _remove_path_no_follow(runtime_home)
        return False

    _ensure_dir_writable_no_follow(runtime_home)
    real_root = os.path.realpath(runtime_home)
    root_prefix = real_root.rstrip(os.sep) + os.sep

    for walk_root, dirnames, filenames in os.walk(
        runtime_home, topdown=True, followlinks=False, onerror=_raise_untrusted_walk_error
    ):
        root_path = Path(walk_root)
        _ensure_dir_writable_no_follow(root_path)
        kept_dirs: list[str] = []
        for dname in dirnames:
            dpath = root_path / dname
            try:
                dst = os.lstat(dpath)
            except OSError:
                continue
            if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
                _remove_path_no_follow(dpath)
                continue
            if not (os.path.realpath(dpath) + os.sep).startswith(root_prefix):
                _remove_path_no_follow(dpath)
                continue
            _ensure_dir_writable_no_follow(dpath)
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in filenames:
            fpath = root_path / fname
            try:
                fst = os.lstat(fpath)
            except OSError:
                continue
            if stat.S_ISLNK(fst.st_mode) or not stat.S_ISREG(fst.st_mode):
                _remove_path_no_follow(fpath)
                continue
            if not os.path.realpath(fpath).startswith(root_prefix):
                _remove_path_no_follow(fpath)
    return True


def _remove_all_runtime_home_variants(mount_dir: Path) -> None:
    _remove_path_no_follow(mount_dir / CONTAINER_RUNTIME_HOME_REL)
    if mount_dir.is_dir() and not mount_dir.is_symlink():
        _ensure_dir_writable_no_follow(mount_dir)
        for entry in list(os.scandir(mount_dir)):
            if _is_reserved_runtime_path_bytes(entry.name.encode("utf-8", errors="surrogateescape")):
                _remove_path_no_follow(Path(entry.path))


def _validate_usage_target(resolved_db: Path, project: str, task_id: str, host_worktree: str) -> None:
    """Refuse (ValueError) container usage that the ledger's profile cannot prove is its own.

    Runs before the ledger is created or changed. A legacy ledger with no profile is not checked.
    """
    scope = resolve_telemetry_scope_for_file(resolved_db)
    if not scope.is_scoped:
        return
    refusal = f"container usage for {project}/{task_id} refused by profile {scope.name!r}"
    status = scope.classify(host_worktree)
    if status != OWNED:
        raise ValueError(f"{refusal}: the host worktree is {status}")
    task = None
    if resolved_db.is_file():
        connection = sqlite3.connect(resolved_db)
        try:
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
            ).fetchone():
                task = connection.execute(
                    "SELECT worktree, repo_root FROM tasks WHERE project = ? AND task_id = ?", (project, task_id),
                ).fetchone()
        finally:
            connection.close()
    if task is None:
        raise ValueError(f"{refusal}: the ledger has no such task")
    worktree, repo_root = task
    if scope.classify(worktree or repo_root) != OWNED or scope.classify(repo_root) not in (OWNED, UNMAPPED):
        raise ValueError(f"{refusal}: the recorded task does not belong to this profile")
    expected, actual = Path(os.path.realpath(worktree or repo_root)), Path(os.path.realpath(host_worktree))
    if actual != expected and expected not in actual.parents:
        raise ValueError(f"{refusal}: the host worktree is not the recorded task worktree")


def _record_container_usage(mount_dir: Path, **target: Any) -> None:
    """Ingest usage after a run. A refused import is reported; it never blocks saving the work."""
    try:
        ingest_container_runtime_usage(mount_dir, **target)
    except ValueError as error:
        print(f"pitloop: warning: token usage not recorded: {error}", file=sys.stderr)


def ingest_container_runtime_usage(
    mount_dir: Path,
    *,
    project: str,
    task_id: str,
    host_worktree: str,
    db_path: Path | None = None,
) -> int:
    """Parse isolated runtime logs, then import task-scoped usage and reconciled stream balances.

    Raises ValueError, with nothing written, when the target ledger's profile does not own the task.
    """
    runtime_home = mount_dir / CONTAINER_RUNTIME_HOME_REL
    upserted = 0
    try:
        if not _scrub_untrusted_runtime_home(runtime_home):
            return 0
        claude_dir = runtime_home / ".claude" / "projects"
        codex_dir = runtime_home / ".codex" / "sessions"
        gemini_dir = runtime_home / ".gemini"
        if claude_dir.exists() or codex_dir.exists() or gemini_dir.exists():
            from .tokens import (
                _ensure_agy_stream_totals, _reconcile_agy_session, _reconcile_codex_session,
                _upsert_codex_session_total, sync_token_logs,
            )

            mem_conn = sqlite3.connect(":memory:")
            try:
                execute_ddl_script(mem_conn, LEDGER_TABLES_DDL)
                sync_token_logs(
                    mem_conn,
                    claude_projects_dir=claude_dir,
                    codex_sessions_dirs=[codex_dir],
                    gemini_dirs=[gemini_dir],
                    # The logs carry container paths; the host worktree is validated below instead.
                    _allow_unscoped_scratch=True,
                )
                rows = mem_conn.execute(
                    "SELECT turn_key, ts, harness, session_id, model, "
                    "input_tokens, cache_create_tokens, cache_read_tokens, "
                    "output_tokens, reasoning_tokens, total_tokens FROM token_turns "
                    "WHERE turn_key NOT LIKE 'agy-stream:%' AND harness != 'codex'"
                ).fetchall()
                raw_codex_rows = mem_conn.execute(
                    "SELECT session_id, ts, model, input_tokens, cache_create_tokens, cache_read_tokens, "
                    "output_tokens, reasoning_tokens, total_tokens FROM codex_session_totals"
                ).fetchall()
                raw_stream_rows = []
                if mem_conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agy_stream_totals'"
                ).fetchone():
                    raw_stream_rows = mem_conn.execute(
                        "SELECT turn_key, session_id, ts, model, input_tokens, cache_create_tokens, "
                        "cache_read_tokens, output_tokens, reasoning_tokens, total_tokens FROM agy_stream_totals"
                    ).fetchall()
            finally:
                mem_conn.close()

            if rows or raw_stream_rows or raw_codex_rows:
                resolved_db = db_path if db_path is not None else default_db_path()
                _validate_usage_target(resolved_db, project, task_id, host_worktree)
                resolved_db.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(resolved_db)
                try:
                    with ddl_transaction(conn):
                        execute_ddl_script(conn, LEDGER_TABLES_DDL)
                    apply_ledger_pragmas(conn)
                    with conn:
                        prefix = f"container:{len(project)}:{project}:{len(task_id)}:{task_id}:"
                        _ensure_agy_stream_totals(conn)
                        agy_sids = {
                            r[3] for r in rows if r[2] == "agy" and str(r[0]).startswith("agy:")
                        }
                        for r in rows:
                            raw_key, ts_val, harness_val, sid_val, model_val = r[0], r[1], r[2], r[3], r[4]
                            in_tok = max(0, int(r[5] or 0))
                            cc_tok = max(0, int(r[6] or 0))
                            cr_tok = max(0, int(r[7] or 0))
                            out_tok = max(0, int(r[8] or 0))
                            rsn_tok = max(0, int(r[9] or 0))
                            tot_tok = max(in_tok + cc_tok + cr_tok + out_tok, int(r[10] or 0))
                            scoped_key = prefix + str(raw_key)
                            sql = _CONTAINER_CLAUDE_UPSERT if harness_val == "claude" else _CONTAINER_CODEX_UPSERT
                            conn.execute(
                                sql,
                                (
                                    scoped_key, ts_val, harness_val, sid_val, host_worktree,
                                    project, task_id, model_val,
                                    in_tok, cc_tok, cr_tok, out_tok, rsn_tok, tot_tok,
                                ),
                            )
                            upserted += 1
                        for sid, ts, model, *counts in raw_codex_rows:
                            _upsert_codex_session_total(
                                conn, sid, ts, host_worktree, model, counts, key_prefix=prefix,
                            )
                            upserted += _reconcile_codex_session(
                                conn, sid, key_prefix=prefix,
                                project_override=(project, task_id, "executor", host_worktree),
                            )
                        for raw_key, sid, ts, model, *counts in raw_stream_rows:
                            conn.execute(
                                "INSERT INTO agy_stream_totals (turn_key, session_id, ts, cwd, model, "
                                "input_tokens, cache_create_tokens, cache_read_tokens, output_tokens, "
                                "reasoning_tokens, total_tokens) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                                "ON CONFLICT(turn_key) DO UPDATE SET ts = MAX(agy_stream_totals.ts, excluded.ts), "
                                "model = excluded.model, input_tokens = excluded.input_tokens, "
                                "cache_create_tokens = excluded.cache_create_tokens, cache_read_tokens = excluded.cache_read_tokens, "
                                "output_tokens = excluded.output_tokens, reasoning_tokens = excluded.reasoning_tokens, "
                                "total_tokens = excluded.total_tokens "
                                "WHERE excluded.total_tokens >= agy_stream_totals.total_tokens",
                                (prefix + raw_key, prefix + sid, ts, host_worktree, model, *counts),
                            )
                            agy_sids.add(sid)
                        for sid in sorted(agy_sids):
                            upserted += _reconcile_agy_session(
                                conn, sid, key_prefix=prefix,
                                project_override=(project, task_id, "executor", host_worktree),
                            )
                finally:
                    conn.close()
    finally:
        _remove_all_runtime_home_variants(mount_dir)
    return upserted


def _default_lease_watchdog(container_target: str, lease_seconds: int) -> None:
    wait_s = str(max(1, int(lease_seconds)))
    script = (
        "import json, subprocess, sys, time\n"
        "time.sleep(int(sys.argv[2]))\n"
        "r = subprocess.run(['docker', 'inspect', sys.argv[1]], capture_output=True, text=True)\n"
        "if r.returncode == 0:\n"
        "    data = json.loads(r.stdout)\n"
        "    labels = ((data[0].get('Config') or {}).get('Labels') or {}) if data else {}\n"
        "    if labels.get('ocx.managed') == 'true':\n"
        "        subprocess.run(['docker', 'rm', '-f', sys.argv[1]], capture_output=True)\n"
    )
    try:
        subprocess.Popen(
            [sys.executable, "-c", script, container_target, wait_s],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


# 'docker run' exit codes that mean the container never started: 125 (daemon/run error),
# 126 (command cannot be invoked), 127 (command not found).
DOCKER_STARTUP_REJECT_CODES = frozenset({125, 126, 127})
# 'docker inspect' states that prove the container process was actually started.
CONTAINER_STARTED_STATUSES = frozenset({"running", "exited", "dead"})


class ContainerBackend(RuntimeBackend):
    name = "container"
    build_container_name = staticmethod(build_container_name)

    def __init__(
        self,
        spec: ContainerSpec | None = None,
        *,
        runner: Callable[..., Any] | None = None,
        which: Callable[[str], str | None] = shutil.which,
        now_fn: Callable[[], float] = time.time,
        watchdog_fn: Callable[[str, int], None] | None = None,
        auth_env: Mapping[str, str] | None = None,
        uid_gid: str | None = None,
        timeout_sec: float = 15.0,
        custom_harnesses: Mapping[str, Any] | None = None,
        popen_fn: Callable[..., Any] = subprocess.Popen,
        inspect_fn: Callable[[str], str | None] | None = None,
        inspect_interval_sec: float = 0.1,
    ) -> None:
        self.spec = ContainerSpec() if spec is None else spec
        self._runner = runner
        self._popen_fn = popen_fn
        self._inspect_fn = inspect_fn  # None: run 'docker inspect' with the remaining budget
        self._inspect_interval_sec = inspect_interval_sec
        self.which = which
        self.now_fn = now_fn
        self._watchdog_fn = watchdog_fn
        self._auth_env = auth_env
        self._uid_gid = uid_gid
        self.timeout_sec = timeout_sec
        self._custom_harnesses = custom_harnesses

    @property
    def exec_runner(self) -> Callable[..., Any]:
        return subprocess.run if self._runner is None else self._runner

    def _inspect_state(self, container_name: str, remaining: float | None = None) -> str | None:
        """'started', 'unstarted' (docker says created / never started), or None (unknown)."""
        try:
            if self._inspect_fn is not None:
                raw = self._inspect_fn(container_name)
            else:
                if remaining is not None and remaining <= 0:
                    return None
                raw = self._default_inspect(container_name, timeout=5.0 if remaining is None else min(5.0, remaining))
        except Exception:
            return None
        parts = str(raw or "").strip().split()
        if len(parts) < 2:
            return None
        status, started_at = parts[0].lower(), parts[1]
        if status == "created" or started_at.startswith("0001-01-01"):
            return "unstarted"
        if status in CONTAINER_STARTED_STATUSES and started_at:
            return "started"
        return None

    def _container_started(self, container_name: str) -> bool:
        """Whether docker reports the container as really started (not just created)."""
        return self._inspect_state(container_name) == "started"

    def _default_inspect(self, container_name: str, *, timeout: float = 5.0) -> str | None:
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}} {{.State.StartedAt}}", container_name],
            capture_output=True, text=True, timeout=timeout,
        )
        return result.stdout if result.returncode == 0 else None

    def _run_foreground(
        self, command: list[str], *, container_name: str, timeout: float,
        on_launch: Callable[[int | None], None] | None,
    ) -> subprocess.CompletedProcess:
        """Run 'docker run' in the foreground, confirming the launch only once it really started.

        With the real runner the process is spawned with Popen, so a missing docker binary
        (OSError) raises before on_launch. While it runs, 'docker inspect' is polled: once it
        reports the container started (status running/exited/dead with a real StartedAt),
        on_launch(pid) runs and the wait continues, so a later timeout still counts as
        dispatched. A docker client that exits before inspect confirms counts as started only
        if its exit code is >= 0 and not 125/126/127, and one post-exit inspect does not still
        report the container unstarted (created, or StartedAt 0001-01-01); a container that is
        gone (removed by --rm) or started confirms. A signal-killed client never confirms.

        A waiter thread blocks in process.wait() (waitpid, no polling backoff) and stamps the
        exact exit time; the loop waits on that event between inspects, so it wakes as soon as
        the client exits, and an exit stamped before the deadline is never a timeout, even if
        it is observed later (for example during a slow inspect). The timeout is strict: inspect calls and waits are clamped to the remaining
        budget, and a run that is not finished before the deadline raises
        subprocess.TimeoutExpired (after on_launch, when it did start). An injected runner
        starts and waits in one call: on_launch runs after it returns, unless docker rejected
        the startup.
        """
        if self._runner is not None:
            result = self._runner(command, capture_output=True, text=True, timeout=timeout)
            if on_launch is not None and getattr(result, "returncode", 0) not in DOCKER_STARTUP_REJECT_CODES:
                on_launch(None)
            return result
        deadline = time.monotonic() + timeout
        process = self._popen_fn(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        # Drain both pipes in the background so a chatty container can never block on a full
        # pipe while we poll for its start.
        captured: dict[str, str] = {}

        def _drain(name: str, stream: Any) -> None:
            try:
                captured[name] = stream.read() if stream is not None else ""
            except (OSError, ValueError):
                captured[name] = ""

        # A waiter blocks in process.wait() with no timeout (a plain waitpid on POSIX, with no
        # polling backoff) and stamps the exact exit time, even while an inspect is running.
        exited = threading.Event()
        exit_time: list[float] = []

        def _wait_for_exit() -> None:
            try:
                process.wait()
            except Exception:
                pass
            finally:
                exit_time.append(time.monotonic())
                exited.set()

        readers = [
            threading.Thread(target=_drain, args=(name, stream), daemon=True)
            for name, stream in (("stdout", process.stdout), ("stderr", process.stderr))
        ]
        waiter = threading.Thread(target=_wait_for_exit, daemon=True)
        for thread in (*readers, waiter):
            thread.start()

        def _stop() -> None:
            if not exited.is_set():
                try:
                    process.kill()
                except OSError:
                    pass
            waiter.join()

        def _finish() -> subprocess.CompletedProcess:
            waiter.join()
            for reader in readers:
                reader.join()
            return subprocess.CompletedProcess(
                command, process.returncode, captured.get("stdout", ""), captured.get("stderr", ""),
            )

        def _timed_out() -> subprocess.TimeoutExpired:
            _stop()
            _finish()
            return subprocess.TimeoutExpired(command, timeout)

        def _confirm() -> None:
            if on_launch is not None:
                on_launch(getattr(process, "pid", None))

        def _exited_in_time() -> bool:
            return bool(exit_time) and exit_time[0] < deadline

        try:
            confirmed = False
            while not exited.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                state = self._inspect_state(container_name, remaining)
                if state == "started":
                    confirmed = True
                    break
                # Wake the instant the process exits (or after the interval / the budget).
                exited.wait(timeout=min(self._inspect_interval_sec, max(0.0, deadline - time.monotonic())))
            if confirmed:
                _confirm()
                if not exited.wait(timeout=max(0.0, deadline - time.monotonic())) or not _exited_in_time():
                    raise _timed_out()
                return _finish()
            if not exited.is_set():
                raise _timed_out()  # never confirmed and still running at the deadline
            # The docker client exited before inspect confirmed a start. A signal-killed client
            # (negative code) or a startup rejection (125/126/127) never confirms. Otherwise one
            # post-exit inspect decides: only a container still reported unstarted (created /
            # 0001-01-01) is refused; started, or gone (removed by --rm after it ran), confirms.
            waiter.join()
            code = process.returncode
            if code is not None and code >= 0 and code not in DOCKER_STARTUP_REJECT_CODES:
                post_exit = self._inspect_state(container_name, deadline - time.monotonic())
                if post_exit != "unstarted":
                    _confirm()
            if not _exited_in_time():
                raise _timed_out()  # it finished only after the budget ran out: never a success
            return _finish()
        except BaseException:
            _stop()
            raise

    def is_available(self) -> bool:
        try:
            if not self.which("docker"):
                return False
            result = self.exec_runner(
                ["docker", "info"], capture_output=True, text=True, timeout=2.0,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def _resolve_container_harness_auth(self, plan: LaunchPlan) -> tuple[str, tuple[str, ...], tuple[str, ...]] | None:
        if not plan.argv:
            return None
        exe = os.path.basename(plan.argv[0])
        if exe in HARNESS_EXECUTABLES:
            return exe, HARNESS_AUTH_VARS[exe], HARNESS_OPTIONAL_AUTH_VARS.get(exe, ())
        registry = build_registry(self._custom_harnesses)
        spec = registry.get(plan.executor)
        if spec is not None and os.path.basename(spec.executable) == exe and spec.auth_env_vars:
            return exe, spec.auth_env_vars, spec.optional_auth_env_vars
        return None

    def _prepare_harness_runtime_env_file(self, plan: LaunchPlan) -> Path | None:
        resolved = self._resolve_container_harness_auth(plan)
        if resolved is None:
            return None
        exe, required, optional_vars = resolved
        source = os.environ if self._auth_env is None else self._auth_env
        present: dict[str, str] = {}
        for k in required:
            if source.get(k, "").strip():
                present[k] = source[k].strip()
        if not present:
            names = " or ".join(required)
            raise BackendError(
                f"Missing host authentication for containerized {exe!r}: set {names} in environment."
            )
        if exe == "codex" and "CODEX_API_KEY" not in present and "OPENAI_API_KEY" in present:
            present["CODEX_API_KEY"] = present["OPENAI_API_KEY"]

        for opt_key in optional_vars:
            if source.get(opt_key, "").strip():
                present[opt_key] = source[opt_key].strip()
        if exe in ("agy", "gemini") and "GEMINI_API_KEY" not in present and "GOOGLE_API_KEY" in present:
            present.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")

        present["HOME"] = f"/workspace/{CONTAINER_RUNTIME_HOME_REL}"
        present["CODEX_HOME"] = f"/workspace/{CONTAINER_RUNTIME_HOME_REL}/.codex"

        fd, raw_path = tempfile.mkstemp(prefix=".ocx-cauth-", suffix=".env")
        env_path = Path(raw_path)
        try:
            os.chmod(env_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                for key, val in sorted(present.items()):
                    clean_val = str(val).replace("\n", "").replace("\r", "")
                    handle.write(f"{key}={clean_val}\n")
        except BaseException:
            env_path.unlink(missing_ok=True)
            raise
        return env_path

    def validate_image_for_plan(self, plan: LaunchPlan) -> None:
        if not plan.argv:
            raise BackendError("Container launch plan has empty argv")
        exe = os.path.basename(plan.argv[0])
        registry = build_registry(self._custom_harnesses)
        known_exes = set(HARNESS_EXECUTABLES) | {os.path.basename(s.executable) for s in registry.values()}
        if exe not in known_exes:
            return
        if self.spec.image.strip() == DEFAULT_BARE_IMAGE:
            raise BackendError(
                f"Container image {DEFAULT_BARE_IMAGE!r} does not contain {exe!r}. "
                "Build Dockerfile.worker (e.g. 'docker build -f Dockerfile.worker -t ocx-worker:local .') "
                "and set container.image in ~/.config/ocx/config.json."
            )
        probe = self.exec_runner(
            [
                "docker", "run", "--rm", "--network", "none",
                "--entrypoint", "sh", self.spec.image,
                "-c", f"command -v {shlex.quote(exe)}",
            ],
            capture_output=True, text=True, timeout=10.0,
        )
        if probe.returncode != 0:
            detail = (probe.stderr or probe.stdout or f"exit code {probe.returncode}").strip()
            raise BackendError(
                f"Container image {self.spec.image!r} failed prerequisite check for {exe!r}: {detail}"
            )

    def build_docker_run_command(
        self,
        plan: LaunchPlan,
        *,
        project: str,
        task_id: str,
        wait: bool = False,
        container_name: str | None = None,
        expires_at: int | None = None,
        mount_source: str | None = None,
        env_file: Path | None = None,
        uid_gid: str | None = None,
    ) -> list[str]:
        name = container_name if container_name is not None else self.build_container_name(
            project, task_id,
        )
        expiration = int(self.now_fn()) + self.spec.lease_seconds if expires_at is None else expires_at
        host_mount = os.path.abspath(plan.cwd if mount_source is None else mount_source)
        translated_argv = translate_container_argv(plan, "/workspace")
        command = ["docker", "run", "--rm", "--init"]
        if not wait:
            command.append("-d")
        if uid_gid:
            command.extend(["--user", uid_gid])
        if env_file is not None:
            command.extend(["--env-file", str(env_file)])
        command.extend([
            "--name", name,
            "--memory", self.spec.memory, "--memory-swap", self.spec.memory,
            "--cpus", self.spec.cpus, "--pids-limit", str(self.spec.pids_limit),
            "--network", self.spec.network,
            "-v", f"{host_mount}:/workspace:rw", "-w", "/workspace",
            "--label", "ocx.managed=true",
            "--label", f"ocx.project={project}",
            "--label", f"ocx.task_id={task_id}",
            "--label", f"ocx.expires_at={expiration}",
        ])
        for key, value in plan.env.items():
            if key.startswith("OCX_") or key in RESTRICTED_PACKAGE_ENV_KEYS:
                command.extend(["-e", f"{key}={value}"])
        command.extend([self.spec.image, *translated_argv])
        return command

    def launch(
        self,
        plan: LaunchPlan,
        *,
        task_id: str,
        wait: bool = False,
        run_timeout_sec: float | None = None,
        on_launch: Callable[[int | None], None] | None = None,
    ) -> BackendHandle:
        """Run the worker in a container.

        on_launch runs only for a foreground run, once docker has actually started the
        container (see _run_foreground): never before a pre-launch failure, a missing docker
        binary, or a docker startup rejection. A timeout after that still counts as dispatched.
        """
        self.validate_image_for_plan(plan)
        project = plan.env.get("OCX_PROJECT", "default")
        db_override = Path(plan.env["OCX_DB_PATH"]) if plan.env.get("OCX_DB_PATH") else None
        container_name = self.build_container_name(project, task_id)

        host_cwd = Path(plan.cwd)
        has_git_workspace = (host_cwd / ".git").exists() or (host_cwd / ".git").is_symlink()
        if has_git_workspace and not wait:
            raise BackendError(
                "Git workspaces require foreground container execution (--wait) so isolated commits and usage sync back safely."
            )

        exe = os.path.basename(plan.argv[0]) if plan.argv else ""
        if exe in HARNESS_EXECUTABLES and not wait:
            raise BackendError(
                f"Containerized {exe!r} runs require foreground execution (--wait) so token usage and results sync before --rm."
            )

        effective_lease = (
            max(1, int(min(float(self.spec.lease_seconds), float(run_timeout_sec))))
            if run_timeout_sec is not None
            else int(self.spec.lease_seconds)
        )
        wait_timeout = (
            min(float(self.spec.lease_seconds), float(run_timeout_sec))
            if run_timeout_sec is not None
            else float(self.spec.lease_seconds)
        )

        env_file: Path | None = None
        staged_dir: Path | None = None
        linked_wt: Path | None = None
        linked_branch: str | None = None
        trusted_cfg_bytes: bytes | None = None

        try:
            env_file = self._prepare_harness_runtime_env_file(plan)
            if has_git_workspace:
                staged_dir, linked_wt, linked_branch, trusted_cfg_bytes = prepare_container_workspace(host_cwd)

            mount_dir = staged_dir if staged_dir is not None else host_cwd
            if env_file is not None and mount_dir.is_dir():
                if exe in ("agy", "gemini") and _is_plan_restricted(plan):
                    _scrub_untrusted_runtime_home(mount_dir / CONTAINER_RUNTIME_HOME_REL)
                (mount_dir / CONTAINER_RUNTIME_HOME_REL / ".codex").mkdir(parents=True, exist_ok=True)
                (mount_dir / CONTAINER_RUNTIME_HOME_REL / ".claude").mkdir(parents=True, exist_ok=True)
                if exe in ("agy", "gemini") and _is_plan_restricted(plan):
                    policies = mount_dir / CONTAINER_RUNTIME_HOME_REL / ".gemini" / "policies"
                    policies.mkdir(parents=True, exist_ok=True)
                    policy = policies / "ocx-restricted.toml"
                    policy.unlink(missing_ok=True)
                    policy.write_text(
                        '[[rule]]\ntoolName = "run_shell_command"\n'
                        'commandPrefix = ["git status", "git diff", "git add", "git commit", '
                        '"pytest", "python3", "python", "npm test", "node"]\n'
                        'decision = "allow"\npriority = 100\n', encoding="utf-8",
                    )

            effective_uid_gid = self._uid_gid
            if effective_uid_gid is None and (env_file is not None or staged_dir is not None) and hasattr(os, "getuid"):
                effective_uid_gid = f"{os.getuid()}:{os.getgid()}"

            expires_at = int(self.now_fn()) + effective_lease if run_timeout_sec is not None else None
            command = self.build_docker_run_command(
                plan,
                project=project,
                task_id=task_id,
                wait=wait,
                container_name=container_name,
                expires_at=expires_at,
                mount_source=str(staged_dir) if staged_dir is not None else None,
                env_file=env_file,
                uid_gid=effective_uid_gid,
            )

            watchdog = self._watchdog_fn or (_default_lease_watchdog if self._runner is None else None)
            if wait and watchdog is not None:
                # Independent lease supervisor survives even if this Python process dies mid-run!
                watchdog(container_name, effective_lease + 2)

            try:
                if wait:
                    result = self._run_foreground(
                        command, container_name=container_name, timeout=wait_timeout, on_launch=on_launch,
                    )
                else:
                    result = self.exec_runner(command, capture_output=True, text=True, timeout=self.timeout_sec)
            except subprocess.TimeoutExpired as error:
                stopped_on_timeout = _confirm_container_stopped(
                    container_name, runner=self.exec_runner, timeout_sec=5.0
                )
                recovery_note = ""
                if stopped_on_timeout:
                    if mount_dir.is_dir():
                        _record_container_usage(
                            mount_dir, project=project, task_id=task_id, host_worktree=str(host_cwd), db_path=db_override
                        )
                    if staged_dir is not None and staged_dir.is_dir():
                        _sanitize_untrusted_git_dir(
                            staged_dir, trusted_cfg_bytes, require_git_dir=True
                        )
                    if staged_dir is not None and linked_wt is not None:
                        sync_container_workspace(
                            staged_dir, linked_wt, linked_branch, allow_cleanup=False, trusted_config_bytes=trusted_cfg_bytes
                        )
                        recovery_note = f"; preserved recovery stage at {staged_dir}"
                elif staged_dir is not None and staged_dir.is_dir():
                    recovery_note = f"; container stop unconfirmed, left stage untouched at {staged_dir}"
                raise BackendError(
                    f"Docker container launch timed out and was removed ({container_name}{recovery_note}): {error}"
                ) from error
            except (OSError, subprocess.SubprocessError) as error:
                has_host_workspace = staged_dir is not None or mount_dir.is_dir()
                if has_host_workspace:
                    stopped_on_err = (
                        True
                        if isinstance(error, FileNotFoundError)
                        else _confirm_container_stopped(
                            container_name, runner=self.exec_runner, timeout_sec=5.0
                        )
                    )
                    if stopped_on_err:
                        if mount_dir.is_dir():
                            _remove_all_runtime_home_variants(mount_dir)
                        if staged_dir is not None and staged_dir.is_dir():
                            try:
                                dirty = _is_git_tree_dirty(staged_dir, trusted_cfg_bytes)
                                has_unimported = (
                                    linked_wt is None
                                    or _stage_has_unimported_nested_repos(staged_dir, linked_wt, trusted_cfg_bytes)
                                )
                            except BackendError:
                                dirty = True
                                has_unimported = True
                            if not dirty and not has_unimported:
                                _remove_path_no_follow(staged_dir)
                preserved_note = (
                    f" (preserved recovery stage at {staged_dir})"
                    if staged_dir is not None and staged_dir.is_dir()
                    else ""
                )
                raise BackendError(f"Docker container launch failed{preserved_note}: {error}") from error
        finally:
            if env_file is not None:
                env_file.unlink(missing_ok=True)

        if wait:
            mount_dir = staged_dir if staged_dir is not None else host_cwd
            has_host_workspace = staged_dir is not None or mount_dir.is_dir()
            if has_host_workspace and result.returncode != 0:
                if not _confirm_container_stopped(
                    container_name, runner=self.exec_runner, timeout_sec=5.0
                ):
                    preserved_note = (
                        f"; container stop unconfirmed, left stage untouched at {staged_dir}"
                        if staged_dir is not None and staged_dir.is_dir()
                        else ""
                    )
                    detail = (result.stderr or result.stdout or "").strip()
                    suffix = f": {detail}" if detail else ""
                    raise BackendError(
                        f"Docker container exited with code {result.returncode} and termination could not be confirmed "
                        f"({container_name}{preserved_note}){suffix}"
                    )
            if mount_dir.is_dir():
                _record_container_usage(
                    mount_dir, project=project, task_id=task_id, host_worktree=str(host_cwd), db_path=db_override
                )
            if staged_dir is not None and staged_dir.is_dir():
                _sanitize_untrusted_git_dir(
                    staged_dir, trusted_cfg_bytes, require_git_dir=True
                )
            recovery_suffix = ""
            if staged_dir is not None and linked_wt is not None:
                _, cleaned = sync_container_workspace(
                    staged_dir,
                    linked_wt,
                    linked_branch,
                    allow_cleanup=(result.returncode == 0),
                    trusted_config_bytes=trusted_cfg_bytes,
                )
                if not cleaned:
                    recovery_suffix = f" (recovery stage preserved at {staged_dir})"
            return BackendHandle(
                backend=self.name, container_id=container_name, exit_code=result.returncode,
                message=f"Finished task {task_id} in container {container_name} (exit code {result.returncode}){recovery_suffix}.",
            )

        output_lines = (result.stdout or "").splitlines()
        container_id = output_lines[0].strip() if output_lines else ""
        if result.returncode != 0 or not container_id:
            reason = (result.stderr or "").strip() or f"exit code {result.returncode}"
            if result.returncode == 0:
                reason = "no container ID returned"
            raise BackendError(f"Docker container launch failed: {reason}")

        watchdog = self._watchdog_fn or (_default_lease_watchdog if self._runner is None else None)
        if watchdog is not None:
            watchdog(container_id, effective_lease)

        return BackendHandle(
            backend=self.name, container_id=container_id,
            message=f"Started task {task_id} in container {container_id}.",
        )


def parse_docker_labels(raw_labels: Any) -> dict[str, str]:
    if isinstance(raw_labels, dict):
        return {str(key): str(value) for key, value in raw_labels.items()}
    if not isinstance(raw_labels, str):
        return {}
    labels = {}
    for entry in raw_labels.split(","):
        key, separator, value = entry.partition("=")
        if separator and key.strip():
            labels[key.strip()] = value.strip()
    return labels


def list_managed_containers(
    *, runner: Callable[..., Any] | None = None, timeout_sec: float = 5.0,
) -> list[dict[str, Any]]:
    exec_runner = subprocess.run if runner is None else runner
    try:
        result = exec_runner(
            ["docker", "ps", "-a", "--filter", "label=ocx.managed=true", "--format", "{{json .}}"],
            capture_output=True, text=True, timeout=timeout_sec,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    containers = []
    for line in (result.stdout or "").splitlines():
        try:
            row = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(row, dict):
            continue
        labels = parse_docker_labels(row.get("Labels"))
        container_id = row.get("ID") or row.get("Id")
        if labels.get("ocx.managed") != "true" or not isinstance(container_id, str) or not container_id.strip():
            continue
        try:
            expires_at = int(labels["ocx.expires_at"])
        except (KeyError, ValueError, TypeError):
            expires_at = None
        containers.append({
            "container_id": container_id.strip(),
            "name": str(row.get("Names") or row.get("Name") or ""),
            "state": str(row.get("State") or ""),
            "project": labels.get("ocx.project", ""),
            "task_id": labels.get("ocx.task_id", ""),
            "expires_at": expires_at,
            "labels": labels,
        })
    return containers


def _remove_container(
    container_id: str, *, runner: Callable[..., Any], timeout_sec: float,
) -> bool:
    try:
        result = runner(
            ["docker", "rm", "-f", container_id],
            capture_output=True, text=True, timeout=timeout_sec,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _confirm_container_stopped(
    container_id: str, *, runner: Callable[..., Any], timeout_sec: float,
) -> bool:
    if _remove_container(container_id, runner=runner, timeout_sec=timeout_sec):
        return True
    try:
        insp = runner(
            ["docker", "inspect", container_id],
            capture_output=True, text=True, timeout=timeout_sec,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if insp.returncode != 0:
        combined = f"{insp.stderr or ''}\n{insp.stdout or ''}".lower()
        return "no such object" in combined or "no such container" in combined
    try:
        payload = json.loads(insp.stdout or "[]")
    except ValueError:
        return False
    if not isinstance(payload, list) or not payload:
        return False
    return all(
        isinstance(item, dict) and not bool((item.get("State") or {}).get("Running", True))
        for item in payload
    )


def stop_task_containers(
    project: str,
    task_id: str,
    *,
    runner: Callable[..., Any] | None = None,
    timeout_sec: float = 10.0,
) -> list[str]:
    exec_runner = subprocess.run if runner is None else runner
    removed = []
    for container in list_managed_containers(runner=exec_runner, timeout_sec=timeout_sec):
        if (container["project"], container["task_id"]) != (project, task_id):
            continue
        container_id = container["container_id"]
        if _remove_container(container_id, runner=exec_runner, timeout_sec=timeout_sec):
            removed.append(container_id)
    return removed


def reap_stale_containers(
    *,
    active_tasks: set[tuple[str, str]] | None = None,
    now_epoch: float | None = None,
    dry_run: bool = False,
    runner: Callable[..., Any] | None = None,
    timeout_sec: float = 10.0,
) -> dict[str, Any]:
    exec_runner = subprocess.run if runner is None else runner
    current_epoch = time.time() if now_epoch is None else now_epoch
    containers = list_managed_containers(runner=exec_runner, timeout_sec=timeout_sec)
    reaped = []
    kept = []
    reasons = {}
    for container in containers:
        container_id = container["container_id"]
        stale_reasons = []
        state = container["state"].lower()
        if state in ("exited", "dead", "created"):
            stale_reasons.append(f"state={state}")
        expires_at = container["expires_at"]
        if expires_at is not None and current_epoch >= expires_at:
            stale_reasons.append("lease expired")
        if active_tasks is not None and (container["project"], container["task_id"]) not in active_tasks:
            stale_reasons.append("task not active")
        if not stale_reasons:
            kept.append(container_id)
            continue
        reasons[container_id] = "; ".join(stale_reasons)
        if dry_run or _remove_container(container_id, runner=exec_runner, timeout_sec=timeout_sec):
            reaped.append(container_id)
        else:
            kept.append(container_id)
            reasons[container_id] += "; removal failed"
    return {
        "inspected": len(containers), "reaped": reaped, "kept": kept,
        "reasons": reasons, "dry_run": dry_run,
    }
