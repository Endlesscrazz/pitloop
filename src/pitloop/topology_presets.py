"""Community topology presets and starter Claude rollover hook templates.

Pure stdlib. Every generated artifact is portable: no host-specific home paths.
"""

from __future__ import annotations

import json
from typing import Any

VALID_TOPOLOGY_PRESETS = ("solo", "team", "fleet")
VALID_TOPOLOGY_RUNTIMES = ("tmux", "herdr", "headless")

_DEFAULT_RUNTIME = {"solo": "tmux", "team": "tmux", "fleet": "herdr"}
_BACKEND = {"tmux": "tmux", "herdr": "pool", "headless": "subprocess"}

_PRESET_META: dict[str, dict[str, Any]] = {
    "solo": {
        "summary": "One planner and a small executor pool for a single developer.",
        "planners": 1,
        "max_executors": 2,
        "review_mode": "single",
        "features": ["verify_slot", "lean_budgets"],
    },
    "team": {
        "summary": "Two planners and a mid-size pool with opposite-vendor parallel review.",
        "planners": 2,
        "max_executors": 4,
        "review_mode": "parallel",
        "features": ["verify_slot", "opposite_vendor_review", "protect_pool_panes", "parallel_review"],
    },
    "fleet": {
        "summary": "Coordinator (master planner), four planners, and a large self-healing executor pool.",
        "planners": 4,
        "max_executors": 8,
        "review_mode": "parallel",
        "features": [
            "verify_slot",
            "opposite_vendor_review",
            "protect_pool_panes",
            "parallel_review",
            "master_planner_mod",
            "auto_reclaim_pool",
            "watchdog",
            "quota_failover",
        ],
    },
}

ROLLOVER_HOOK_EVENTS = ("SessionStart", "SubagentStart", "SubagentStop", "PreCompact", "Stop")

# Claude Code event -> `pitloop hook --event` value.
# PreCompact reuses the "stop" rollover evaluation so a handoff is prepared before compaction.
_HOOK_EVENT_MAP = {
    "SessionStart": "session-start",
    "SubagentStart": "subagent-start",
    "SubagentStop": "subagent-stop",
    "PreCompact": "stop",
    "Stop": "stop",
}


def _check_preset(preset: str) -> str:
    if preset not in VALID_TOPOLOGY_PRESETS:
        raise ValueError(
            f"Invalid topology preset {preset!r}; expected one of {', '.join(VALID_TOPOLOGY_PRESETS)}"
        )
    return preset


def resolve_runtime(preset: str, runtime: str | None = None) -> str:
    """Validate preset/runtime and return the effective runtime."""
    _check_preset(preset)
    if runtime is None:
        return _DEFAULT_RUNTIME[preset]
    if runtime not in VALID_TOPOLOGY_RUNTIMES:
        raise ValueError(
            f"Invalid topology runtime {runtime!r}; expected one of {', '.join(VALID_TOPOLOGY_RUNTIMES)}"
        )
    return runtime


def list_topology_presets() -> list[dict[str, Any]]:
    """Return structured metadata for every preset."""
    out: list[dict[str, Any]] = []
    for name in VALID_TOPOLOGY_PRESETS:
        meta = _PRESET_META[name]
        out.append(
            {
                "name": name,
                "summary": meta["summary"],
                "planners": meta["planners"],
                "max_executors": meta["max_executors"],
                "default_runtime": _DEFAULT_RUNTIME[name],
                "supported_runtimes": list(VALID_TOPOLOGY_RUNTIMES),
                "review_mode": meta["review_mode"],
                "features": list(meta["features"]),
            }
        )
    return out


def _b(value: bool) -> str:
    return "true" if value else "false"


def render_topology_toml(preset: str, *, runtime: str | None = None) -> str:
    """Render a documented topology.toml for a preset and runtime."""
    effective = resolve_runtime(preset, runtime)
    meta = _PRESET_META[preset]
    is_solo = preset == "solo"
    is_fleet = preset == "fleet"
    backend = _BACKEND[effective]

    lines = [
        f"# Pitloop topology preset: {preset} ({effective})",
        f"# {meta['summary']}",
        "# Generated starter file. Edit freely; re-run profile init to regenerate.",
        "",
        "[topology]",
        f'preset = "{preset}"',
        f"planners = {meta['planners']}",
        f"max_executors = {meta['max_executors']}",
        "default_tier = 2",
        f"master_planner_mod = {_b(is_fleet)}",
        "",
        "[runtime]",
        "# tmux = panes in one tmux server; herdr = shared executor pool;",
        "# headless = plain subprocesses with no terminal multiplexer.",
        f'kind = "{effective}"',
        f'backend = "{backend}"',
        "",
        "[pool]",
        f"max_executors = {meta['max_executors']}",
        f"protect_pool_panes = {_b(not is_solo)}",
        f"auto_reclaim_pool = {_b(is_fleet)}",
        f"watchdog_sec = {90 if is_fleet else 0}  # 0 disables the watchdog",
        f"quota_failover = {_b(is_fleet)}",
        "",
        "[review]",
        f'mode = "{meta["review_mode"]}"',
        f"enforce_opposite_vendor = {_b(not is_solo)}",
        f"parallel_review = {_b(not is_solo)}",
        f"max_review_rounds = {2 if is_solo else 3}",
        "",
        "[loop]",
        "verify_slot = true",
        f"max_iterations = {3 if is_solo else 5 if preset == 'team' else 8}",
        f"token_budget = {200000 if is_solo else 500000 if preset == 'team' else 1000000}",
        "",
    ]
    return "\n".join(lines)


def render_starter_profile_toml(preset: str, *, runtime: str | None = None) -> str:
    """Render a portable adoption manifest without enabling optional integrations."""
    effective = resolve_runtime(preset, runtime)
    return (
        f'[profile]\nname = "{preset}"\n\n'
        '[workspace]\nroot = "${HOME}/workspace"\n\n'
        f'[runtime]\ndefault = "{effective}"\n\n'
        '[hygiene]\nenabled = true\n\n'
        '[adoption]\nmanage_claude_md = false\nmanage_agents_md = false\n'
        'manage_gemini_md = false\n'
    )


def render_worktree_toml(preset: str) -> str:
    """Render a portable starter worktree.toml (flat keys, as the provisioner expects)."""
    _check_preset(preset)
    shared = preset in ("team", "fleet")
    stride = 10 if preset == "solo" else 20 if preset == "team" else 50
    lines = [
        f"# Pitloop worktree provisioning starter ({preset})",
        "# Paths are relative to the repository root.",
        "",
        'env_links = [".env"]',
        'cache_links = [".venv"]',
        "port_base = 4100",
        f"port_stride = {stride}",
        'port_env_file = ".pitloop-ports.env"',
        f"shared_uv_cache = {_b(shared)}",
        "",
    ]
    return "\n".join(lines)


def render_starter_rollover_hooks(
    *, pitloop_bin: str = "pitloop", threshold_pct: int = 50
) -> dict[str, Any]:
    """Return a portable Claude Code `hooks` structure for rollover events."""
    if isinstance(threshold_pct, bool) or not isinstance(threshold_pct, int):
        raise ValueError("threshold_pct must be an integer")
    if not 10 <= threshold_pct <= 95:
        raise ValueError("threshold_pct must satisfy 10 <= threshold_pct <= 95")
    if not isinstance(pitloop_bin, str) or not pitloop_bin.strip():
        raise ValueError("pitloop_bin must be a non-empty string")
    hooks: dict[str, Any] = {}
    for event in ROLLOVER_HOOK_EVENTS:
        command = f"{pitloop_bin} hook --event {_HOOK_EVENT_MAP[event]} --harness claude"
        if event in ("Stop", "SubagentStop", "PreCompact"):
            # hard cap must be >= threshold or the rollover evaluator raises ValueError.
            command += f" --threshold {threshold_pct} --hard-cap {max(75, threshold_pct)}"
        hooks[event] = [{"hooks": [{"type": "command", "command": command, "timeout": 5}]}]
    return {"hooks": hooks}


def render_preset_files(
    preset: str,
    *,
    runtime: str | None = None,
    include_rollover_hooks: bool = True,
) -> dict[str, str]:
    """Return {relative_path: content} ready to write into a profile directory."""
    resolve_runtime(preset, runtime)
    files = {
        "topology.toml": render_topology_toml(preset, runtime=runtime),
        "worktree.toml": render_worktree_toml(preset),
    }
    if include_rollover_hooks:
        files["hooks/claude-rollover-hooks.json"] = (
            json.dumps(render_starter_rollover_hooks(), indent=2) + "\n"
        )
    return files
