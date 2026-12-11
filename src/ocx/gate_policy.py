"""Shared execution policy for CLI and MCP deterministic gates and reviews."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
from typing import Any, NamedTuple

from .config import resolve_project_config, resolve_project_defaults, resolve_project_receipts_dir
from .verifier import get_latest_verification


def _project_scope_kwargs(cfg: Any, project: str) -> dict[str, Any]:
    entry = cfg.projects.get(project) or {}
    return {
        "scope_mode": entry.get("scope_mode", "allowlist"),
        "hard_wall_paths": tuple(entry.get("hard_wall_paths", ()) or ()),
    }


def _verify_load_kwargs(cfg: Any, project: str | None) -> dict[str, Any]:
    settings = resolve_project_config(cfg, project)
    if settings.verify_load_threshold is None:
        return {}
    return {"load_threshold": settings.verify_load_threshold,
            "scaled_workers": settings.verify_load_workers}


def _effective_mcp_allowlist(cfg: Any, project: str | None) -> tuple[str, ...]:
    return tuple(resolve_project_config(cfg, project).executor_mcp_allowlist)


@dataclass(frozen=True)
class GateExecutionPlan:
    verify_timeout_sec: float
    log_dir: Path | None
    scope_kwargs: dict[str, Any]
    load_kwargs: dict[str, Any]
    mcp_allowlist: tuple[str, ...] | None
    require_acceptance: bool
    default_acceptance_cmd: str | None

    def verification_kwargs(self) -> dict[str, Any]:
        return {
            "timeout_sec": self.verify_timeout_sec, "log_dir": self.log_dir,
            **self.scope_kwargs, **self.load_kwargs,
            "require_acceptance": self.require_acceptance,
            "default_acceptance_cmd": self.default_acceptance_cmd,
        }


def build_gate_execution_plan(
    cfg: Any, task: Any = None, *, project: str | None = None,
    repo_root: str | Path | None = None, timeout_sec: float | None = None,
) -> GateExecutionPlan:
    if task is not None:
        project, repo_root = task.project, task.repo_root
    if project is None or repo_root is None:
        raise ValueError("A gate plan requires a project and repository root")
    defaults = resolve_project_defaults(cfg, project)
    timeout = timeout_sec if timeout_sec is not None else defaults.get("verify_timeout_sec")
    return GateExecutionPlan(
        verify_timeout_sec=float(timeout if timeout is not None else 120.0),
        log_dir=resolve_project_receipts_dir(cfg, project, repo_root),
        scope_kwargs=_project_scope_kwargs(cfg, project),
        load_kwargs=_verify_load_kwargs(cfg, project),
        mcp_allowlist=_effective_mcp_allowlist(cfg, project),
        require_acceptance=bool(defaults.get("require_acceptance", cfg.mcp.require_acceptance)),
        default_acceptance_cmd=defaults.get("acceptance_cmd"),
    )


class Stage1Prerequisite(NamedTuple):
    ok: bool
    reason: str
    latest_verification: dict[str, Any] | None


def check_stage1_prerequisite(
    connection: sqlite3.Connection, *, project: str, task_id: str, head_sha: str,
) -> Stage1Prerequisite:
    latest = get_latest_verification(connection, project, task_id)
    if latest is not None and latest.get("passed") and latest.get("head_sha") == head_sha:
        return Stage1Prerequisite(True, "Stage 1 passed on current HEAD.", latest)
    return Stage1Prerequisite(
        False,
        f"Stage 1 verification must pass on HEAD {head_sha} before review approval; "
        f"run pitloop verify {task_id} first.",
        latest,
    )
