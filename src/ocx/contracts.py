"""Validate, store, and render portable task contracts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from .harnesses import is_canonical_harness, resolve_harness_spec
from .schema import ExecutorKind, TaskContract

_TASK_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")


def validate_task_id(task_id: str) -> str:
    """Return a safe task slug, or raise ValueError."""
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id) or ".." in task_id:
        raise ValueError("task_id must be a safe slug of 1 to 64 characters without '..'")
    return task_id


def _nonempty(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value


def build_contract(
    task_id: str,
    project: str,
    repo_root: str | Path,
    goal: str,
    *,
    base_ref: str = "main",
    base_sha: str | None = None,
    branch: str | None = None,
    worktree: str | Path | None = None,
    acceptance_cmd: str | None = None,
    allowed_paths: Iterable[str] | None = (),
    tier: int = 2,
    executor: ExecutorKind = "claude",
    model: str | None = None,
    custom_harnesses: Mapping[str, Any] | None = None,
) -> TaskContract:
    """Construct a contract after checking its fields."""
    validate_task_id(task_id)
    _nonempty(project, "project")
    _nonempty(goal, "goal")
    _nonempty(base_ref, "base_ref")
    if isinstance(repo_root, Path):
        repo_root = str(repo_root)
    _nonempty(repo_root, "repo_root")
    if type(tier) is not int or tier not in (1, 2, 3):
        raise ValueError("tier must be 1, 2, or 3")
    if not isinstance(executor, str) or not executor.strip():
        raise ValueError("executor must be a registered harness")
    if not is_canonical_harness(executor, custom=custom_harnesses):
        try:
            spec, alias_model = resolve_harness_spec(executor, custom=custom_harnesses)
            executor = spec.name
            if model is None and alias_model is not None:
                model = alias_model
        except ValueError as exc:
            raise ValueError(
                f"executor must be 'claude', 'codex', 'agy', 'gemini', or a registered harness (got {executor!r})"
            ) from exc
    if branch is None:
        branch = f"pitloop/{task_id}"
    _nonempty(branch, "branch")
    if isinstance(worktree, Path):
        worktree = str(worktree)
    for name, value in (
        ("base_sha", base_sha), ("worktree", worktree),
        ("acceptance_cmd", acceptance_cmd), ("model", model),
    ):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{name} must be a string or null")
    if allowed_paths is None:
        normalized_paths = ()
    else:
        if isinstance(allowed_paths, (str, bytes, dict)):
            raise ValueError("allowed_paths must be a list of paths")
        try:
            normalized_paths = tuple(allowed_paths)
        except TypeError as error:
            raise ValueError("allowed_paths must be a list of paths") from error
        for allowed_path in normalized_paths:
            _nonempty(allowed_path, "allowed_paths entry")
    return TaskContract(
        task_id=task_id, project=project, repo_root=repo_root, goal=goal,
        base_ref=base_ref, base_sha=base_sha, branch=branch, worktree=worktree,
        acceptance_cmd=acceptance_cmd, allowed_paths=normalized_paths,
        tier=tier, executor=executor, model=model,
    )


def _write_text_atomic(path: Path, content: str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return path


def save_contract(contract: TaskContract, path: Path) -> Path:
    """Atomically save a validated contract as readable UTF-8 JSON."""
    validated = build_contract(**contract.to_dict())
    return _write_text_atomic(
        path, json.dumps(validated.to_dict(), ensure_ascii=False, indent=2) + "\n"
    )


def _without_comment(value: str) -> str:
    quote = None
    escaped = False
    position = 0
    while position < len(value):
        character = value[position]
        if quote == "'":
            if character == "'":
                if position + 1 < len(value) and value[position + 1] == "'":
                    position += 2
                    continue
                quote = None
        elif quote == '"':
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                quote = None
        elif character in ("'", '"') and (
            position == 0 or value[position - 1].isspace()
        ):
            quote = character
        elif character == "#" and (position == 0 or value[position - 1].isspace()):
            return value[:position].rstrip()
        position += 1
    return value.rstrip()


def _yaml_scalar(value: str) -> Any:
    value = _without_comment(value).strip()
    if not value or value in ("null", "Null", "NULL", "~"):
        return None
    if value.startswith('"'):
        try:
            parsed = json.loads(value)
        except ValueError as error:
            raise ValueError("Invalid quoted YAML-lite value") from error
        if not isinstance(parsed, str):
            raise ValueError("Expected a quoted string")
        return parsed
    if value.startswith("'"):
        if len(value) < 2 or not value.endswith("'"):
            raise ValueError("Unterminated YAML-lite string")
        return value[1:-1].replace("''", "'")
    if value.startswith("["):
        try:
            return json.loads(value)
        except ValueError as error:
            raise ValueError("Inline YAML-lite lists must use JSON syntax") from error
    if value in ("true", "false"):
        return value == "true"
    if re.fullmatch(r"[-+]?\d+", value):
        return int(value)
    return value


def _load_yaml_lite(content: str) -> dict[str, Any]:
    """Read flat mappings and block lists. Reject nested YAML."""
    payload: dict[str, Any] = {}
    list_key = None
    for line_number, raw_line in enumerate(content.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#") or line in ("---", "..."):
            continue
        if line.startswith("- ") or line == "-":
            if list_key is None:
                raise ValueError(f"Unexpected YAML-lite list at line {line_number}")
            if payload[list_key] is None:
                payload[list_key] = []
            payload[list_key].append(_yaml_scalar(line[1:].strip()))
            continue
        if raw_line[0].isspace() or ":" not in line:
            raise ValueError(f"Expected a flat key: value at line {line_number}")
        key, _, value = line.partition(":")
        key = key.strip()
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", key) or key in payload:
            raise ValueError(f"Invalid or duplicate YAML-lite key at line {line_number}")
        value = _without_comment(value).strip()
        payload[key] = _yaml_scalar(value)
        list_key = key if not value else None
    return payload


def load_contract(path: Path) -> TaskContract:
    """Load a JSON or flat YAML-lite contract and validate its fields."""
    path = Path(path)
    content = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".json" or content.lstrip().startswith(("{", "[")):
        payload = json.loads(content)
    else:
        payload = _load_yaml_lite(content)
    if not isinstance(payload, dict):
        raise ValueError("A contract must contain a mapping of fields")
    try:
        return build_contract(**payload)
    except TypeError as error:
        raise ValueError(f"Invalid contract fields: {error}") from error


def render_prompt(contract: TaskContract) -> str:
    """Render the task scope and hand-back instructions for an executor."""
    contract = build_contract(**contract.to_dict())
    lines = [
        f"# Task {contract.task_id}", "",
        f"Task ID: {contract.task_id}", f"Project: {contract.project}",
        f"Branch: {contract.branch}", f"Executor: {contract.executor}",
        f"Risk Tier: {contract.tier}", f"Base Ref: {contract.base_ref}",
        f"Base SHA: {contract.base_sha or 'resolve before starting'}", "",
        "## Goal", "", contract.goal, "",
    ]
    if contract.allowed_paths:
        lines.extend(["## Allowed Paths", ""])
        lines.extend(f"- `{allowed_path}`" for allowed_path in contract.allowed_paths)
        lines.append("")
    if contract.acceptance_cmd:
        lines.extend(["## Acceptance Command", "", contract.acceptance_cmd, ""])
    lines.extend([
        "## Hand-back", "",
        f"Commit the completed changes on branch `{contract.branch}`.",
        "Run the acceptance checks and report the command, result, and test count.",
        "Report the commit SHA, changed files, and any unresolved blockers.", "",
    ])
    return "\n".join(lines)


DEFAULT_MAX_INLINE_PROMPT_BYTES = 4096


def render_pointer_prompt(
    contract: TaskContract,
    prompt_path: Path,
    *,
    full_bytes: int | None = None,
) -> str:
    """Render a concise Turn-1 pointer manifest referencing the full spec on disk."""
    resolved_path = Path(prompt_path).resolve()
    size_bytes = full_bytes
    if size_bytes is None and resolved_path.is_file():
        size_bytes = resolved_path.stat().st_size
    goal_clean = " ".join(contract.goal.split())
    if len(goal_clean) > 300:
        goal_clean = goal_clean[:297] + "..."
    lines = [
        f"# Task {contract.task_id}",
        "",
        f"Task ID: {contract.task_id}",
        f"Project: {contract.project}",
        f"Branch: {contract.branch}",
        f"Executor: {contract.executor}",
        f"Risk Tier: {contract.tier}",
        f"Base Ref: {contract.base_ref}",
        f"Base SHA: {contract.base_sha or 'resolve before starting'}",
        "",
        "## Goal",
        "",
        goal_clean,
        "",
    ]
    if contract.allowed_paths:
        lines.extend(["## Allowed Paths", ""])
        shown = contract.allowed_paths[:15]
        lines.extend(f"- `{allowed_path}`" for allowed_path in shown)
        if len(contract.allowed_paths) > len(shown):
            lines.append(f"- ... ({len(contract.allowed_paths) - len(shown)} more in contract)")
        lines.append("")
    if contract.acceptance_cmd:
        lines.extend(["## Acceptance Command", "", contract.acceptance_cmd, ""])
    size_label = f" ({size_bytes:,} bytes)" if size_bytes is not None else ""
    lines.extend([
        "## Specification (on disk)",
        "",
        f"Full task instructions: `{resolved_path}`{size_label}",
        "Read only the sections you need using targeted offset/limit reads or `pitloop bulk-read`.",
        "Avoid pasting the entire specification or huge raw logs into chat.",
        "",
        "## Hand-back",
        "",
        f"Commit completed changes on branch `{contract.branch}`.",
        "Run acceptance checks (prefer `pitloop exec -- <cmd>` for noisy suites) and report the command, result, and test count.",
        "Report the commit SHA, changed files, and any unresolved blockers.",
        "",
    ])
    return "\n".join(lines)


def select_launch_prompt(
    contract: TaskContract,
    prompt_path: Path | None,
    full_text: str,
    *,
    max_inline_bytes: int = DEFAULT_MAX_INLINE_PROMPT_BYTES,
    inline_prompt: bool = False,
) -> tuple[str, bool]:
    """Return (prompt_text_to_send, used_pointer). Keeps large specs on disk."""
    full_bytes = len(full_text.encode("utf-8"))
    if (
        inline_prompt
        or prompt_path is None
        or not prompt_path.is_file()
        or max_inline_bytes <= 0
        or full_bytes <= max_inline_bytes
    ):
        return full_text, False
    return render_pointer_prompt(contract, prompt_path, full_bytes=full_bytes), True


def write_prompt_file(contract: TaskContract, path: Path) -> Path:
    """Atomically write the executor prompt as UTF-8 Markdown."""
    return _write_text_atomic(path, render_prompt(contract))
