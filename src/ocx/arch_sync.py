from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from .schema import ArchSyncPolicySpec

# Neutral core layout used when workflow.toml leaves a field empty.
_CORE_STATUS_FILENAME = "STATUS.md"
_CORE_PROJECT_DIRS: tuple[str, ...] = ("projects",)


@dataclass(frozen=True)
class DriftFinding:
    kind: str
    project: str
    detail: str
    path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RepoStatusSummary:
    project: str
    location: str
    state_or_milestone: str
    health: str
    status_updated: str | None
    last_git_commit: str | None
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ArchDriftReport:
    workspace_root: str
    north_star_path: str | None
    repo_count: int
    drift_count: int
    repos: tuple[RepoStatusSummary, ...]
    findings: tuple[DriftFinding, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_root": self.workspace_root,
            "north_star_path": self.north_star_path,
            "repo_count": self.repo_count,
            "drift_count": self.drift_count,
            "repos": [r.to_dict() for r in self.repos],
            "findings": [f.to_dict() for f in self.findings],
        }


_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[ T].*)?$")


def parse_front_matter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---" and not lines[idx].startswith(" "):
            end_idx = idx
            break
    if end_idx is None:
        return {}

    result: dict[str, str] = {}
    idx = 1
    while idx < end_idx:
        raw = lines[idx]
        if not raw.strip() or raw.lstrip().startswith("#") or raw.startswith(" "):
            idx += 1
            continue
        if ":" not in raw:
            idx += 1
            continue
        key, rest = raw.split(":", 1)
        key = key.strip()
        val = rest.strip()
        if val in (">", ">-", "|", "|-"):
            folded: list[str] = []
            idx += 1
            while idx < end_idx and (lines[idx].startswith("  ") or not lines[idx].strip()):
                if lines[idx].strip():
                    folded.append(lines[idx].strip())
                idx += 1
            result[key] = " ".join(folded)
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", "\""):
            val = val[1:-1]
        result[key] = val
        idx += 1
    return result


def _last_commit_date(repo_dir: Path) -> str | None:
    if not (repo_dir / ".git").exists():
        return None
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "log", "-1", "--format=%cs"],
            capture_output=True, text=True, timeout=3.0,
        )
        if res.returncode == 0 and res.stdout.strip():
            m = _DATE_RE.match(res.stdout.strip())
            return m.group(1) if m else None
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw:
        return None
    m = _DATE_RE.match(raw.strip())
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _clean_rel(value: str) -> str:
    return value.strip().strip("/")


def _discover_project_dirs(
    workspace_root: Path,
    *,
    project_dirs: tuple[str, ...] = _CORE_PROJECT_DIRS,
    extra_project_subdirs: tuple[str, ...] = (),
    status_filename: str = _CORE_STATUS_FILENAME,
) -> list[tuple[str, Path]]:
    """Find repos under the configured project dirs, then under each extra subdir.

    A direct child that is an extra subdir, or a parent of one, is not a repo itself.
    """
    extras = tuple(rel for rel in (_clean_rel(e) for e in extra_project_subdirs) if rel)
    discovered: list[tuple[str, Path]] = []
    seen: set[str] = set()

    def is_repo(child: Path) -> bool:
        return (child / status_filename).is_file() or (child / ".git").exists()

    for rel_dir in (rel for rel in (_clean_rel(p) for p in project_dirs) if rel):
        base = workspace_root / rel_dir
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if not child.is_dir() or child.name == ".claude" or child.name.endswith("-worktrees"):
                continue
            child_rel = f"{rel_dir}/{child.name}"
            if any(extra == child_rel or extra.startswith(child_rel + "/") for extra in extras):
                continue
            if child.name in seen:
                continue
            if is_repo(child):
                discovered.append((rel_dir, child))
                seen.add(child.name)
    for rel_dir in extras:
        base = workspace_root / rel_dir
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if not child.is_dir() or child.name.startswith(".") or child.name in seen:
                continue
            if is_repo(child):
                discovered.append((rel_dir, child))
                seen.add(child.name)
    return discovered


def check_architecture_sync(
    workspace_root: Path,
    *,
    north_star_path: Path | None = None,
    max_git_lag_days: int = 3,
    arch_sync: ArchSyncPolicySpec | None = None,
) -> ArchDriftReport:
    """Check project status files against git; layout comes from workflow.toml [arch_sync].

    Without a configured or passed North Star path, the North Star checks are skipped.
    """
    if arch_sync is None:
        from .config import load_workflow_policy

        arch_sync = load_workflow_policy().arch_sync
    status_filename = arch_sync.status_filename.strip() or _CORE_STATUS_FILENAME
    project_dirs = arch_sync.project_dirs or _CORE_PROJECT_DIRS
    root = Path(workspace_root).resolve()
    findings: list[DriftFinding] = []
    expected_ns: Path | None
    if north_star_path is not None:
        expected_ns = Path(north_star_path)
    elif arch_sync.north_star_path.strip():
        expected_ns = root / Path(os.path.expandvars(arch_sync.north_star_path.strip())).expanduser()
    else:
        expected_ns = None
    ns_path: Path | None = None
    ns_text = ""
    if expected_ns is not None and expected_ns.is_file():
        ns_path = expected_ns
        ns_text = expected_ns.read_text(encoding="utf-8", errors="replace")
    elif expected_ns is not None:
        findings.append(DriftFinding(
            kind="missing_north_star",
            project="workspace",
            detail=f"Required architecture North Star file not found at {expected_ns}.",
            path=str(expected_ns),
        ))

    graph_section = ""
    if "## 3." in ns_text:
        after = ns_text.split("## 3.", 1)[1]
        graph_section = after.split("\n## ", 1)[0]

    repos_out: list[RepoStatusSummary] = []

    discovered = _discover_project_dirs(
        root,
        project_dirs=project_dirs,
        extra_project_subdirs=arch_sync.extra_project_subdirs,
        status_filename=status_filename,
    )
    for location, repo_dir in discovered:
        name = repo_dir.name
        status_file = repo_dir / status_filename
        has_status = status_file.is_file()
        meta: dict[str, str] = {}
        if has_status:
            meta = parse_front_matter(status_file.read_text(encoding="utf-8", errors="replace"))

        state_val = meta.get("state") or meta.get("milestone") or ""
        health_val = meta.get("health") or "unknown"
        updated_val = meta.get("updated")
        summary_val = (meta.get("summary") or "")[:160]
        git_date = _last_commit_date(repo_dir)

        repos_out.append(RepoStatusSummary(
            project=name,
            location=location,
            state_or_milestone=state_val or "unrecorded",
            health=health_val,
            status_updated=updated_val,
            last_git_commit=git_date,
            summary=summary_val,
        ))

        if ns_text and name not in ns_text and not name.endswith("-archive"):
            findings.append(DriftFinding(
                kind="unlisted_in_north_star",
                project=name,
                detail=f"Repo exists under {location}/{name} on disk but is never mentioned in North Star.",
                path=str(ns_path),
            ))

        if not has_status:
            findings.append(DriftFinding(
                kind="missing_status_file",
                project=name,
                detail=f"Repository under {location}/{name} has no {status_filename}.",
                path=str(status_file),
            ))
            continue

        if not state_val:
            findings.append(DriftFinding(
                kind="missing_state_or_milestone",
                project=name,
                detail=f"{status_filename} front-matter has neither 'state:' nor 'milestone:' (causes 'none recorded' in rollups).",
                path=str(status_file),
            ))

        d_status = _parse_iso_date(updated_val)
        if d_status is None:
            findings.append(DriftFinding(
                kind="invalid_or_missing_updated",
                project=name,
                detail=f"{status_filename} has missing or invalid 'updated:' date ({updated_val!r}).",
                path=str(status_file),
            ))
        else:
            d_git = _parse_iso_date(git_date)
            if d_git and (d_git - d_status).days > max_git_lag_days:
                findings.append(DriftFinding(
                    kind="status_behind_git",
                    project=name,
                    detail=f"Latest git commit is {git_date} ({(d_git - d_status).days}d newer than {status_filename} updated={updated_val}).",
                    path=str(status_file),
                ))

        is_retiring = (
            "retiring" in state_val.lower()
            or "paused" in summary_val.lower()
            or (ns_text and re.search(rf"\|\s*`{re.escape(name)}`[^\n]*\bRetiring\b", ns_text, re.I) is not None)
        )
        if is_retiring and graph_section:
            for line in graph_section.splitlines():
                if f"`{name}`" in line and "->" in line:
                    lhs = line.split("->", 1)[0]
                    rhs = line.split("->", 1)[1]
                    if (f"`{name}`" in lhs or ("->" in rhs and f"`{name}`" in rhs.split("->", 1)[0])) and not re.search(r"\b(off|retired|paused)\b", line, re.I):
                        findings.append(DriftFinding(
                            kind="retired_active_edge",
                            project=name,
                            detail=f"Project is retiring/paused, but Interaction Graph still shows active edge: {line.strip()}",
                            path=str(ns_path),
                        ))

    return ArchDriftReport(
        workspace_root=str(root),
        north_star_path=str(ns_path) if ns_path else None,
        repo_count=len(repos_out),
        drift_count=len(findings),
        repos=tuple(repos_out),
        findings=tuple(findings),
    )
