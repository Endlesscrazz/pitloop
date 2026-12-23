"""Validated user preferences and atomic JSON persistence."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from copy import deepcopy
from dataclasses import fields as dataclass_fields
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

from pitloop.harnesses import is_canonical_harness, parse_custom_harnesses
from pitloop.schema import (
    ArchSyncPolicySpec, BudgetSpec, ContainerSpec, EscalationGateSpec, GuardrailRulesSpec, GuardrailsSpec,
    HooksSpec, McpSpec, OcxConfig, OverrideSpec, PoolPanesRulesSpec, ProjectConfig, ReviewSpec,
    RoleBoundariesSpec, RolloverPolicySpec, RolloverSpec, SkillsPolicySpec, SubagentTierMessagesSpec,
    SubagentTierPatternsSpec, SubagentTierRulesSpec, SubagentTierSpec, TokensPolicySpec, TopologyPolicySpec,
    WorkflowPolicySpec,
)
from pitloop.workspace_profiles import get_active_workspace_profile

_REVIEW_KEYS = frozenset({
    "max_rounds_by_tier", "evidence_bloat_ratio", "evidence_bloat_min_files", "enforce_opposite_vendor",
    "allow_human_waiver_tiers", "require_coverage",
})
_REVIEW_TIERS = (1, 2, 3)
_MAX_REVIEW_ROUNDS = 5


def default_config_path() -> Path:
    configured = resolve_setting("CONFIG_PATH")
    if configured:
        return Path(configured).expanduser()
    profile = get_active_workspace_profile()
    return profile.config_path if profile is not None else Path.home() / ".config" / "ocx" / "config.json"


# ---- Unified PITLOOP_* / OCX_* settings (v1.6 compatibility layer) ----------------------------
# Each setting has a Pitloop name (PITLOOP_<X>) and a legacy name (OCX_<X>). Rules:
#   new only   -> use it, no warning.      old only -> use it, one stderr deprecation warning.
#   equal      -> use it, warn about the legacy name.   unset -> default.
#   conflicting identity / planner target / policy / path / toggle -> refuse (SettingConflictError)
#     before any side effect; the message names both variables and never shows a value.
#   DISABLE_PLANNER_NOTIFY alone is different: safety wins. Either name truthy disables, and one
#     name can never undo a disable set by the other.
# Legacy names covered: OCX_CONFIG_PATH OCX_MODELS_PATH OCX_DB_PATH OCX_STATE_PATH OCX_LOGS_DIR OCX_DIAGNOSTICS_PATH
# OCX_ACTIVE_OVERRIDE_PATH OCX_LOG_DIR OCX_PLANNER_PANE OCX_PLANNER_SESSION OCX_ACTOR OCX_PROJECT OCX_TASK_ID
# OCX_ROLE OCX_TIER OCX_ATTEMPT_ID OCX_DISABLE_PLANNER_NOTIFY OCX_DISABLE_AUTO_SYNC OCX_DISABLE_HERDR_LABEL_LOOKUP
# OCX_DISABLE_VERIFY_SLOT OCX_SHUNT_MIN_LINES OCX_CLAUDE_PROJECTS_DIR OCX_CODEX_SESSIONS_DIR OCX_CODEX_SESSIONS_DIRS
# OCX_GEMINI_DIRS OCX_POOL_TAB OCX_ROLLOVER_STATE_DIR OCX_PORT_OFFSET OCX_FAILOVER_COOLDOWN_PATH (the migration inventory tracks these names; keep the list).
# Every OCX_* environment setting read anywhere in src/ is registered here. Other OCX-looking tokens in src/ are
# not environment settings: the "OCX_PLANNER_*" prefix glob in docstrings, profile_migration._OCX_OWNED (a dict),
# profile_migration._PITLOOP_COMMAND (a regex) and cli._PRIMARY_PITLOOP_COMMANDS (a frozenset).
# "path_list" is a colon-separated list; an explicitly set empty value means the empty list, never "unset".
_NEW_PREFIX = "PITLOOP_"
_LEGACY_PREFIX = "OCX_"
_MIRROR_MARKER = "PITLOOP_SETTINGS_MIRRORED"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_CASE_INSENSITIVE = frozenset({"ROLE", "TIER"})
_NOTIFY_DISABLE = "DISABLE_PLANNER_NOTIFY"
SETTINGS: dict[str, str] = {
    **{name: "path" for name in (
        "CONFIG_PATH", "MODELS_PATH", "DB_PATH", "STATE_PATH", "LOGS_DIR", "DIAGNOSTICS_PATH",
        "ACTIVE_OVERRIDE_PATH", "LOG_DIR", "CLAUDE_PROJECTS_DIR", "CODEX_SESSIONS_DIR", "ROLLOVER_STATE_DIR",
        "FAILOVER_COOLDOWN_PATH",
    )},
    **{name: "path_list" for name in ("CODEX_SESSIONS_DIRS", "GEMINI_DIRS")},
    **{name: "identity" for name in (
        "PLANNER_PANE", "PLANNER_SESSION", "ACTOR", "PROJECT", "TASK_ID", "ROLE", "TIER", "ATTEMPT_ID",
    )},
    _NOTIFY_DISABLE: "notify_disable",
    **{name: "toggle" for name in (
        "DISABLE_AUTO_SYNC", "DISABLE_HERDR_LABEL_LOOKUP", "DISABLE_VERIFY_SLOT",
    )},
    **{name: "policy" for name in ("SHUNT_MIN_LINES", "POOL_TAB", "PORT_OFFSET")},
}
_warned_legacy: set[str] = set()


class SettingConflictError(ValueError):
    """PITLOOP_<X> and OCX_<X> are both set to different values; the message never shows a value."""

    def __init__(self, suffix: str) -> None:
        self.suffix = suffix
        self.names = (_NEW_PREFIX + suffix, _LEGACY_PREFIX + suffix)
        super().__init__(
            f"refusing to continue: {self.names[0]} and {self.names[1]} are both set and differ; "
            f"unset one of them (values are not shown)"
        )


def reset_legacy_setting_warnings() -> None:
    """Forget which legacy names already warned (the warning is once per process per name)."""
    _warned_legacy.clear()


def _clean(source: Any, name: str) -> str:
    return str(source.get(name) or "").strip()


def _present(source: Any, suffix: str, name: str) -> bool:
    """True when `name` is set. A path_list counts as set even when empty (the empty list)."""
    if SETTINGS[suffix] == "path_list":
        return source.get(name) is not None
    return bool(_clean(source, name))


def _comparable(suffix: str, value: str) -> str:
    kind = SETTINGS[suffix]
    if kind == "path":
        return os.path.normpath(os.path.expanduser(value))
    if kind == "path_list":  # per-path normalisation; empty parts are not paths
        return ":".join(os.path.normpath(os.path.expanduser(part)) for part in value.split(":") if part.strip())
    if kind == "toggle":
        lowered = value.lower()
        return "1" if lowered in _TRUTHY else "0" if lowered in _FALSY else lowered
    return value.lower() if suffix in _CASE_INSENSITIVE else value


def canonical_setting_value(suffix: str, value: str) -> str:
    """Return "1" or "0" for a recognised toggle spelling (1/true/yes/on, 0/false/no/off), else `value`.

    Legacy readers compare a toggle to the exact string "1", so a legacy or mirrored name must
    carry the canonical form. Non-toggle settings and unrecognised toggle values pass through.
    """
    if SETTINGS.get(suffix) != "toggle":
        return value
    lowered = str(value).strip().lower()
    return "1" if lowered in _TRUTHY else "0" if lowered in _FALSY else value


def _is_canonical_toggle(suffix: str, value: str) -> bool:
    return SETTINGS.get(suffix) == "toggle" and str(value).strip().lower() in (_TRUTHY | _FALSY)


def _mirrored_suffixes(source: Any) -> frozenset[str]:
    return frozenset(part for part in _clean(source, _MIRROR_MARKER).split(",") if part)


def _warn_legacy(suffix: str) -> None:
    name = _LEGACY_PREFIX + suffix
    if name in _warned_legacy:
        return
    _warned_legacy.add(name)
    print(f"pitloop: warning: {name} is deprecated; use {_NEW_PREFIX + suffix}", file=sys.stderr)


def _warn_if_caller_supplied(suffix: str, source: Any) -> None:
    """Warn once when OCX_<suffix> was supplied by the caller (not filled in by Pitloop itself)."""
    if _present(source, suffix, _LEGACY_PREFIX + suffix) and not (
        _present(source, suffix, _NEW_PREFIX + suffix) and suffix in _mirrored_suffixes(source)
    ):
        _warn_legacy(suffix)


def setting_disabled(suffix: str, env: Mapping[str, str] | None = None, *, warn: bool = True) -> bool:
    """True when a disable toggle is on (1/true/yes/on).

    DISABLE_PLANNER_NOTIFY is on when EITHER name is truthy and never raises. Every other toggle
    raises SettingConflictError when its two names disagree. A legacy name warns once on stderr.
    """
    source = os.environ if env is None else env
    if SETTINGS[suffix] == "notify_disable":
        disabled = any(
            _clean(source, prefix + suffix).lower() in _TRUTHY for prefix in (_NEW_PREFIX, _LEGACY_PREFIX)
        )
    else:
        disabled = (resolve_setting(suffix, source, warn=False) or "").lower() in _TRUTHY
    if warn:
        _warn_if_caller_supplied(suffix, source)
    return disabled


def resolve_setting(suffix: str, env: Mapping[str, str] | None = None, *, warn: bool = True) -> str | None:
    """Return the value of PITLOOP_<suffix> / OCX_<suffix>, or None when both are unset.

    Raises SettingConflictError when both are set to different values (DISABLE_PLANNER_NOTIFY
    excepted: any truthy name wins). A legacy name in use warns once on stderr, without its value.
    """
    if suffix not in SETTINGS:
        raise ValueError(f"unknown setting {suffix!r}")
    source = os.environ if env is None else env
    new = _clean(source, _NEW_PREFIX + suffix)
    old = _clean(source, _LEGACY_PREFIX + suffix)
    new_set = _present(source, suffix, _NEW_PREFIX + suffix)
    old_set = _present(source, suffix, _LEGACY_PREFIX + suffix)
    if SETTINGS[suffix] == "notify_disable":
        result = "1" if setting_disabled(suffix, source, warn=False) else (new or old or None)
    elif new_set and old_set and _comparable(suffix, new) != _comparable(suffix, old):
        raise SettingConflictError(suffix)  # the mirror marker silences warnings only, never a conflict
    elif SETTINGS[suffix] == "path_list":
        result = new if new_set else old if old_set else None  # "" is the empty list, not unset
    else:
        result = new or old or None
    if warn:
        _warn_if_caller_supplied(suffix, source)
    return result


def resolve_path_setting(suffix: str, env: Mapping[str, str] | None = None) -> Path | None:
    value = resolve_setting(suffix, env)
    return Path(value).expanduser() if value else None


def check_settings(env: Mapping[str, str] | None = None) -> None:
    """Raise SettingConflictError for the first conflicting pair.

    Pure: it reads only `env` (default os.environ) and touches no file, database or process, so
    every entry point may call it first without causing a side effect itself.
    """
    source = os.environ if env is None else env
    for suffix in SETTINGS:
        resolve_setting(suffix, source, warn=False)


def apply_setting_compat(env: MutableMapping[str, str] | None = None) -> dict[str, str | None]:
    """Refuse conflicts, warn about caller-supplied legacy names, then mirror for legacy readers.

    Modules that still read only OCX_* then see a PITLOOP_*-only setting, and the legacy name
    of DISABLE_PLANNER_NOTIFY is forced to "1" when either name disables. PITLOOP_* names are
    never written, so a process that strips the legacy names starts clean.

    Returns what it changed (name -> previous value or None) so the caller can hand the process
    environment back with restore_setting_compat once the command is done.
    """
    target = os.environ if env is None else env
    check_settings(target)
    for suffix in SETTINGS:  # before mirroring hides which names the caller supplied
        _warn_if_caller_supplied(suffix, target)
    undo: dict[str, str | None] = {}

    def put(name: str, value: str) -> None:
        undo.setdefault(name, target.get(name))
        target[name] = value

    mirrored = set(_mirrored_suffixes(target))
    for suffix, kind in SETTINGS.items():
        names = (_NEW_PREFIX + suffix, _LEGACY_PREFIX + suffix)
        if kind == "notify_disable":
            if setting_disabled(suffix, target, warn=False) and _clean(target, names[1]) != "1":
                put(names[1], "1")
                mirrored.add(suffix)
        elif kind == "toggle":
            # Legacy readers test == "1": write the canonical form on the legacy name, also over a
            # caller-supplied "true"/"off". An unrecognised value is mirrored as it is, never invented.
            value = resolve_setting(suffix, target, warn=False)  # a conflict was refused above
            if value is None:
                continue
            canonical, legacy_now = canonical_setting_value(suffix, value), _clean(target, names[1])
            if not legacy_now or (_is_canonical_toggle(suffix, value) and legacy_now != canonical):
                put(names[1], canonical)
                if not legacy_now:
                    mirrored.add(suffix)
        elif _present(target, suffix, names[0]) and not _present(target, suffix, names[1]):
            put(names[1], _clean(target, names[0]))  # a path_list "" is mirrored as ""
            mirrored.add(suffix)
    if mirrored:
        put(_MIRROR_MARKER, ",".join(sorted(mirrored)))
    return undo


def restore_setting_compat(undo: Mapping[str, str | None], env: MutableMapping[str, str] | None = None) -> None:
    """Undo apply_setting_compat, so a later call in the same process never meets a stale mirror."""
    target = os.environ if env is None else env
    for name, previous in undo.items():
        if previous is None:
            target.pop(name, None)
        else:
            target[name] = previous


def worker_setting_env(env: Mapping[str, str]) -> dict[str, str]:
    """Copy `env` so a worker gets every set setting under BOTH names with one resolved value.

    Raises SettingConflictError before anything is launched when a pair conflicts. Names Pitloop
    filled in are listed in the mirror marker so the worker does not warn about them.
    """
    result = {str(name): str(value) for name, value in env.items()}
    mirrored = set(_mirrored_suffixes(result))
    for suffix in SETTINGS:
        value = resolve_setting(suffix, result, warn=False)
        if value is None:
            continue
        value = canonical_setting_value(suffix, value)  # a toggle travels as "1"/"0" for legacy readers
        for prefix in (_NEW_PREFIX, _LEGACY_PREFIX):
            current = _clean(result, prefix + suffix)
            rewrite = (suffix == _NOTIFY_DISABLE and current != value) or (
                prefix == _LEGACY_PREFIX and _is_canonical_toggle(suffix, current) and current != value
            )
            if (not _present(result, suffix, prefix + suffix)) or rewrite:
                result[prefix + suffix] = value
                if prefix == _LEGACY_PREFIX:
                    mirrored.add(suffix)
        if _present(result, suffix, _LEGACY_PREFIX + suffix):
            mirrored.add(suffix)
    if mirrored:
        result[_MIRROR_MARKER] = ",".join(sorted(mirrored))
    return result


_PROJECT_PORT_KEYS = ("port_range", "port_env_var", "compose_teardown_cmd")
_DEFAULT_PORT_ENV_VAR = "TEST_DB_PORT"
_ENV_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_RESERVED_PORT_ENV_VARS = frozenset({"COMPOSE_PROJECT_NAME"})


def _validate_project_port_settings(project: str, overrides: dict[str, Any]) -> None:
    """Validate the optional per-project loopback port lease keys (null means unset)."""
    port_range = overrides.get("port_range")
    if port_range is not None:
        message = f"projects.{project}.port_range must be [start, end] with 1024 <= start <= end <= 65535"
        if not isinstance(port_range, list) or len(port_range) != 2:
            raise ValueError(message)
        if any(type(port) is not int for port in port_range):
            raise ValueError(message)
        start, end = port_range
        if not 1024 <= start <= end <= 65535:
            raise ValueError(message)
    env_var = overrides.get("port_env_var")
    if env_var is not None:
        message = f"projects.{project}.port_env_var must be a valid environment variable name"
        if not isinstance(env_var, str) or _ENV_VAR_NAME.fullmatch(env_var) is None:
            raise ValueError(message)
        if env_var in _RESERVED_PORT_ENV_VARS:
            raise ValueError(f"projects.{project}.port_env_var cannot be {env_var}")
    teardown = overrides.get("compose_teardown_cmd")
    if teardown is not None and (
        not isinstance(teardown, list) or not teardown
        or any(not isinstance(part, str) or not part.strip() for part in teardown)
    ):
        raise ValueError(f"projects.{project}.compose_teardown_cmd must be a non-empty list of non-empty strings or null")


_PROJECT_RUNTIME_KEYS = ("executor_mcp_allowlist", "browser_mcp_server", "verify_load_threshold", "verify_load_workers")
_MCP_SERVER_NAME = re.compile(r"[A-Za-z0-9_-]+")


def _browser_mcp_server(value: Any, label: str) -> str:
    if not isinstance(value, str) or (value and _MCP_SERVER_NAME.fullmatch(value) is None):
        raise ValueError(f"{label} must be empty or an MCP server name matching [A-Za-z0-9_-]+")
    return value


def _mcp_allowlist(value: Any, label: str) -> tuple[str, ...]:
    """Validate a list of MCP server names; return stripped names without duplicates."""
    if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
        raise ValueError(f"{label} must be a list of non-empty strings")
    return tuple(dict.fromkeys(x.strip() for x in value))


def _validate_project_runtime_settings(project: str, overrides: dict[str, Any]) -> None:
    """Validate the optional MCP allowlist and load-aware verify keys (null means unset)."""
    if "executor_mcp_allowlist" in overrides:
        _mcp_allowlist(overrides["executor_mcp_allowlist"], f"projects.{project}.executor_mcp_allowlist")
    if "browser_mcp_server" in overrides:
        _browser_mcp_server(overrides["browser_mcp_server"], f"projects.{project}.browser_mcp_server")
    threshold = overrides.get("verify_load_threshold")
    if threshold is not None:
        message = f"projects.{project}.verify_load_threshold must be a positive finite number or null"
        if type(threshold) not in (int, float):
            raise ValueError(message)
        try:
            finite = math.isfinite(float(threshold))
        except OverflowError:
            finite = False
        if not finite or threshold <= 0:
            raise ValueError(message)
    workers = overrides.get("verify_load_workers")
    if workers is not None:
        _integer(workers, f"projects.{project}.verify_load_workers", 1)


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def _integer(value: Any, label: str, minimum: int, maximum: int | None = None) -> None:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        bounds = f"{minimum} to {maximum}" if maximum is not None else f"at least {minimum}"
        raise ValueError(f"{label} must be an integer {bounds}")


def _background_budget_cap(value: Any) -> float | None:
    if value is None:
        return None
    message = "defaults.background_budget_cap must be a finite non-negative number or null"
    if type(value) not in (int, float):
        raise ValueError(message)
    try:
        cap = float(value)
    except OverflowError as error:
        raise ValueError(message) from error
    if not math.isfinite(cap) or cap < 0:
        raise ValueError(message)
    return cap


def _executor(value: Any, label: str, custom_harnesses: dict[str, Any] | None = None) -> None:
    if not is_canonical_harness(value, custom=custom_harnesses):
        raise ValueError(
            f"{label} must be a registered harness ('claude', 'codex', 'agy', 'gemini', a custom harness, "
            "or a bundled manifest opted in with harnesses.<name> = {\"bundled\": true})"
        )


def _failover_executors(value: Any, custom_harnesses: dict[str, Any] | None = None) -> tuple[str, ...]:
    """Validate defaults.failover_executors: a list of registered harness names; drop repeats, keep order."""
    label = "defaults.failover_executors"
    if not isinstance(value, list):
        raise ValueError(f"{label} must be a list of registered harness names")
    cleaned_items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{label} must be a list of non-empty strings")
        cleaned = item.strip()
        if not is_canonical_harness(cleaned, custom=custom_harnesses):
            raise ValueError(f"{label} entry {item!r} is not a registered harness")
        cleaned_items.append(cleaned)
    return tuple(dict.fromkeys(cleaned_items))


def _review_overrides(value: Any, label: str) -> dict[str, Any]:
    """Validate a (possibly partial) review object; return normalized overrides."""
    values = _object(value, label)
    unknown = values.keys() - _REVIEW_KEYS
    if unknown:
        raise ValueError(f"Unknown {label} setting: {sorted(map(str, unknown))[0]}")
    result: dict[str, Any] = {}
    if "max_rounds_by_tier" in values:
        rounds = _object(values["max_rounds_by_tier"], f"{label}.max_rounds_by_tier")
        parsed: dict[int, int] = {}
        for key, cap in rounds.items():
            tier = int(key) if type(key) is int or (isinstance(key, str) and key in {"1", "2", "3"}) else None
            if tier not in _REVIEW_TIERS:
                raise ValueError(f"{label}.max_rounds_by_tier has unknown tier key: {key!r} (use 1, 2, or 3)")
            _integer(cap, f"{label}.max_rounds_by_tier.{tier}", 0, _MAX_REVIEW_ROUNDS)
            parsed[tier] = cap
        result["max_rounds_by_tier"] = parsed
    if "evidence_bloat_ratio" in values:
        ratio = values["evidence_bloat_ratio"]
        message = f"{label}.evidence_bloat_ratio must be a finite number of at least 1.0"
        if type(ratio) not in (int, float):
            raise ValueError(message)
        try:
            ratio = float(ratio)
        except OverflowError as error:
            raise ValueError(message) from error
        if not math.isfinite(ratio) or ratio < 1.0:
            raise ValueError(message)
        result["evidence_bloat_ratio"] = ratio
    if "evidence_bloat_min_files" in values:
        _integer(values["evidence_bloat_min_files"], f"{label}.evidence_bloat_min_files", 1)
        result["evidence_bloat_min_files"] = values["evidence_bloat_min_files"]
    if "enforce_opposite_vendor" in values:
        if type(values["enforce_opposite_vendor"]) is not bool:
            raise ValueError(f"{label}.enforce_opposite_vendor must be a boolean")
        result["enforce_opposite_vendor"] = values["enforce_opposite_vendor"]
    if "require_coverage" in values:
        if type(values["require_coverage"]) is not bool:
            raise ValueError(f"{label}.require_coverage must be a boolean")
        result["require_coverage"] = values["require_coverage"]
    if "allow_human_waiver_tiers" in values:
        result["allow_human_waiver_tiers"] = _waiver_tiers(
            values["allow_human_waiver_tiers"], f"{label}.allow_human_waiver_tiers",
        )
    return result


def _waiver_tiers(value: Any, label: str) -> tuple[int, ...]:
    """Parse a waiver-tier list into a sorted tuple of distinct tiers from {1, 2, 3}."""
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} must be a list of tiers (1, 2, or 3)")
    tiers: set[int] = set()
    for item in value:
        if type(item) is not int or item not in _REVIEW_TIERS:
            raise ValueError(f"{label} has an unknown tier: {item!r} (use 1, 2, or 3)")
        tiers.add(item)
    return tuple(sorted(tiers))


def _apply_review(base: ReviewSpec, overrides: dict[str, Any]) -> ReviewSpec:
    rounds = {**base.max_rounds_by_tier, **overrides.get("max_rounds_by_tier", {})}
    return ReviewSpec(
        max_rounds_by_tier=rounds,
        evidence_bloat_ratio=overrides.get("evidence_bloat_ratio", base.evidence_bloat_ratio),
        evidence_bloat_min_files=overrides.get("evidence_bloat_min_files", base.evidence_bloat_min_files),
        enforce_opposite_vendor=overrides.get("enforce_opposite_vendor", base.enforce_opposite_vendor),
        allow_human_waiver_tiers=tuple(overrides.get("allow_human_waiver_tiers", base.allow_human_waiver_tiers)),
        require_coverage=overrides.get("require_coverage", base.require_coverage),
    )


def _parse_policy(value: Any, default: Any, label: str) -> Any:
    """Validate policy objects recursively, preserving immutable tuple fields."""
    values = _object(value, label)
    fields = {key: item for key, item in vars(default).items()
              if not (key == "rules" and isinstance(default, GuardrailsSpec))}  # rules come from TOML
    unknown = values.keys() - fields.keys()
    if unknown:
        raise ValueError(f"Unknown {label} setting: {sorted(unknown)[0]}")
    parsed = dict(fields)
    for key, item in values.items():
        name = f"{label}.{key}"
        base = fields[key]
        if isinstance(base, (RoleBoundariesSpec, EscalationGateSpec)):
            item = _parse_policy(item, base, name)
        elif type(base) is bool:
            if type(item) is not bool:
                raise ValueError(f"{name} must be a boolean")
        elif type(base) is int:
            _integer(item, name, 0 if key in ("context_window_tokens", "max_context_tokens") else 10,
                     95 if key == "threshold_pct" else None)
        elif isinstance(base, dict):
            if (not isinstance(item, dict)
                    or any(not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
                           for k, v in item.items())):
                raise ValueError(f"{name} must be an object of non-empty strings")
            item = dict(item)
        elif isinstance(base, tuple):
            if not isinstance(item, list) or any(not isinstance(x, str) or not x.strip() for x in item):
                raise ValueError(f"{name} must be a list of non-empty strings")
            item = tuple(item)
        elif not isinstance(item, str):
            raise ValueError(f"{name} must be a string")
        if key in ("target_pattern", "block_patterns", "master_blocked_target_pattern", "shell_target_pattern"):
            for pattern in ((item,) if isinstance(item, str) else item):
                try:
                    re.compile(pattern)
                except re.error as error:
                    raise ValueError(f"{name} contains an invalid regex") from error
        parsed[key] = item
    return type(default)(**parsed)


def _parse_config(payload: Any) -> OcxConfig:
    payload = _object(payload, "configuration")
    merged = OcxConfig().to_dict()
    merged.setdefault("harnesses", {})
    merged["defaults"].setdefault("pool_session", "")
    merged["defaults"].setdefault("pool_tab", "")
    merged["defaults"].setdefault("executor_mcp_allowlist", [])
    merged["defaults"].setdefault("browser_mcp_server", "")
    merged["defaults"].setdefault("require_acceptance", None)
    merged["defaults"].setdefault("acceptance_cmd", None)
    merged["defaults"].setdefault("failover_executors", [])
    merged["defaults"].setdefault("failover_cooldown_sec", 1800)
    merged.setdefault("override", {"exclude_paths": []})
    # to_dict() omits the off-by-default footer flag; name it so the key is accepted and type-checked.
    merged.setdefault("hooks", {**HooksSpec().to_dict(), "git_prompt_footer": False})
    merged.setdefault("mcp", McpSpec().to_dict())
    merged.setdefault("routing", {
        "allowed_subagent_families": [],
        "escalate_below_pass_rate": 0.60,
        "min_bucket_samples": 5,
    })
    review = ReviewSpec()
    rollover = _parse_policy(payload.get("rollover", {}), RolloverSpec(), "rollover")
    guardrails = _parse_policy(payload.get("guardrails", {}), GuardrailsSpec(), "guardrails")
    for section, values in payload.items():
        if section in ("rollover", "guardrails"):
            continue
        if section not in merged:
            raise ValueError(f"Unknown configuration section: {section}")
        values = _object(values, section)
        if section == "review":
            review = _apply_review(review, _review_overrides(values, "review"))
            continue
        if section not in ("projects", "harnesses"):
            unknown = values.keys() - merged[section].keys()
            if unknown:
                raise ValueError(f"Unknown {section} setting: {sorted(unknown)[0]}")
        merged[section].update(deepcopy(values))

    parse_custom_harnesses(merged["harnesses"])

    ui = merged["ui"]
    shunt = merged["shunt"]
    defaults = merged["defaults"]
    for label, settings in [("defaults", payload.get("defaults", {})), *(
        (f"projects.{name}", value) for name, value in merged["projects"].items()
        if isinstance(value, dict)
    )]:
        if "require_acceptance" in settings and type(settings["require_acceptance"]) is not bool:
            raise ValueError(f"{label}.require_acceptance must be a boolean")
        acceptance = settings.get("acceptance_cmd")
        if acceptance is not None and not isinstance(acceptance, str):
            raise ValueError(f"{label}.acceptance_cmd must be a string or null")
    container = merged["container"]
    budgets = merged["budgets"]
    for label, value in (("ui.master_always_on", ui["master_always_on"]),
                         ("shunt.enabled", shunt["enabled"]),
                         ("budgets.enabled", budgets["enabled"])):
        if type(value) is not bool:
            raise ValueError(f"{label} must be a boolean")
    _integer(ui["fresh_hours"], "ui.fresh_hours", 1)
    _integer(ui["ready_window_hours"], "ui.ready_window_hours", 1)
    _integer(ui["max_card_rows"], "ui.max_card_rows", 1, 20)
    _integer(shunt["min_lines"], "shunt.min_lines", 50)
    if not isinstance(shunt["worker_model"], str) or not shunt["worker_model"].strip():
        raise ValueError("shunt.worker_model must be a non-empty string")
    if not isinstance(shunt["worker_harness"], str) or shunt["worker_harness"].strip().lower() not in ("claude", "codex", "gemini", "agy"):
        raise ValueError("shunt.worker_harness must be one of 'claude', 'codex', 'gemini', 'agy'")
    shunt["worker_harness"] = shunt["worker_harness"].strip().lower()
    _integer(shunt["max_inline_prompt_bytes"], "shunt.max_inline_prompt_bytes", 0)
    _executor(defaults["executor"], "defaults.executor", merged["harnesses"])
    _integer(defaults["tier"], "defaults.tier", 1, 3)
    if type(defaults["background_delegation_enabled"]) is not bool:
        raise ValueError("defaults.background_delegation_enabled must be a boolean")
    if defaults["profile_recommendation_mode"] not in ("off", "observe"):
        raise ValueError("defaults.profile_recommendation_mode must be 'off' or 'observe'")
    for slots_key in ("background_global_slots", "background_owner_slots"):
        _integer(defaults[slots_key], f"defaults.{slots_key}", 1, 32)
    background_cap = _background_budget_cap(defaults["background_budget_cap"])
    for pool_key in ("pool_session", "pool_tab"):
        if not isinstance(defaults[pool_key], str):
            raise ValueError(f"defaults.{pool_key} must be a string")
        defaults[pool_key] = defaults[pool_key].strip()
    failover_executors = _failover_executors(defaults["failover_executors"], merged["harnesses"])
    _integer(defaults["failover_cooldown_sec"], "defaults.failover_cooldown_sec", 1)
    default_mcp_allowlist = _mcp_allowlist(defaults["executor_mcp_allowlist"], "defaults.executor_mcp_allowlist")
    default_browser = _browser_mcp_server(defaults["browser_mcp_server"], "defaults.browser_mcp_server")
    for setting in ("image", "memory", "cpus", "network"):
        value = container[setting]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"container.{setting} must be a non-empty string")
    mem_match = re.fullmatch(r"(\d+)([bkmgBKMG]?)", container["memory"])
    if mem_match is None:
        raise ValueError("container.memory must be digits with an optional b, k, m, or g suffix")
    unit_mult = {"": 1, "b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[mem_match.group(2).lower()]
    mem_bytes = int(mem_match.group(1)) * unit_mult
    if mem_bytes < 6 * 1024 * 1024:
        raise ValueError("container.memory must be at least 6m (6291456 bytes); 0 or tiny values disable/break Docker hard limits")
    try:
        cpu_count = float(container["cpus"])
    except ValueError as error:
        raise ValueError("container.cpus must be a positive finite number in a string") from error
    if not math.isfinite(cpu_count) or cpu_count <= 0:
        raise ValueError("container.cpus must be a positive finite number in a string")
    _integer(container["pids_limit"], "container.pids_limit", 16)
    _integer(container["lease_seconds"], "container.lease_seconds", 60)
    _integer(budgets["max_total_tokens"], "budgets.max_total_tokens", 1000)
    maximum_cost = budgets["max_cost_usd"]
    if type(maximum_cost) not in (int, float):
        raise ValueError("budgets.max_cost_usd must be a positive finite number")
    try:
        maximum_cost = float(maximum_cost)
    except OverflowError as error:
        raise ValueError("budgets.max_cost_usd must be a positive finite number") from error
    if not math.isfinite(maximum_cost) or maximum_cost <= 0:
        raise ValueError("budgets.max_cost_usd must be a positive finite number")
    budgets["max_cost_usd"] = maximum_cost
    for project, overrides in merged["projects"].items():
        if not isinstance(project, str) or not project.strip():
            raise ValueError("projects keys must be non-empty strings")
        overrides = _object(overrides, f"projects.{project}")
        unknown = overrides.keys() - {"executor", "tier", "acceptance_cmd", "require_acceptance", "model", "review", "verify_timeout_sec", "receipts_dir", "scope_mode", "hard_wall_paths", *_PROJECT_PORT_KEYS, *_PROJECT_RUNTIME_KEYS}
        if unknown:
            raise ValueError(f"Unknown projects.{project} setting: {sorted(unknown)[0]}")
        if "executor" in overrides:
            _executor(overrides["executor"], f"projects.{project}.executor", merged["harnesses"])
        if "tier" in overrides:
            _integer(overrides["tier"], f"projects.{project}.tier", 1, 3)
        if "review" in overrides:
            _review_overrides(overrides["review"], f"projects.{project}.review")
        timeout = overrides.get("verify_timeout_sec")
        if timeout is not None:
            timeout_message = f"projects.{project}.verify_timeout_sec must be a positive finite number or null"
            if type(timeout) not in (int, float):
                raise ValueError(timeout_message)
            try:
                finite = math.isfinite(float(timeout))
            except OverflowError:
                finite = False
            if not finite or timeout <= 0:
                raise ValueError(timeout_message)
        receipts_dir = overrides.get("receipts_dir")
        if receipts_dir is not None and (not isinstance(receipts_dir, str) or not receipts_dir.strip()):
            raise ValueError(f"projects.{project}.receipts_dir must be a non-empty string or null")
        scope_mode = overrides.get("scope_mode", "allowlist")
        if scope_mode not in ("allowlist", "denylist"):
            raise ValueError(f"projects.{project}.scope_mode must be 'allowlist' or 'denylist'")
        hard_wall = overrides.get("hard_wall_paths", [])
        if not isinstance(hard_wall, list) or any(not isinstance(x, str) or not x.strip() for x in hard_wall):
            raise ValueError(f"projects.{project}.hard_wall_paths must be a list of non-empty path strings")
        for setting in ("acceptance_cmd", "model"):
            if setting in overrides and overrides[setting] is not None and not isinstance(overrides[setting], str):
                raise ValueError(f"projects.{project}.{setting} must be a string or null")
        _validate_project_port_settings(project, overrides)
        _validate_project_runtime_settings(project, overrides)
    for label, section_values in (("hooks", merged["hooks"]), ("mcp", merged["mcp"])):
        for key, value in section_values.items():
            if type(value) is not bool:
                raise ValueError(f"{label}.{key} must be a boolean")
    raw_excludes = merged["override"]["exclude_paths"]
    if not isinstance(raw_excludes, list) or any(not isinstance(x, str) or not x.strip() for x in raw_excludes):
        raise ValueError("override.exclude_paths must be a list of non-empty path strings")
    routing = merged["routing"]
    raw_fams = routing["allowed_subagent_families"]
    if not isinstance(raw_fams, list) or any(not isinstance(x, str) or not x.strip() for x in raw_fams):
        raise ValueError("routing.allowed_subagent_families must be a list of non-empty strings")
    allowed_families = tuple(x.strip().lower() for x in raw_fams)
    esc_rate = routing["escalate_below_pass_rate"]
    if type(esc_rate) not in (int, float) or not math.isfinite(float(esc_rate)) or not (0.0 <= float(esc_rate) <= 1.0):
        raise ValueError("routing.escalate_below_pass_rate must be a number between 0.0 and 1.0")
    _integer(routing["min_bucket_samples"], "routing.min_bucket_samples", 1)

    return OcxConfig(
        master_always_on=ui["master_always_on"], fresh_hours=ui["fresh_hours"],
        ready_window_hours=ui["ready_window_hours"], max_card_rows=ui["max_card_rows"],
        shunt_enabled=shunt["enabled"], shunt_min_lines=shunt["min_lines"],
        shunt_worker_model=shunt["worker_model"],
        shunt_worker_harness=shunt["worker_harness"],
        shunt_max_inline_prompt_bytes=shunt["max_inline_prompt_bytes"],
        default_executor=defaults["executor"],
        default_tier=defaults["tier"],
        default_pool_session=defaults["pool_session"], default_pool_tab=defaults["pool_tab"],
        default_executor_mcp_allowlist=default_mcp_allowlist,
        default_browser_mcp_server=default_browser,
        default_require_acceptance=defaults.get("require_acceptance"),
        default_acceptance_cmd=defaults.get("acceptance_cmd"),
        default_failover_executors=failover_executors,
        default_failover_cooldown_sec=defaults["failover_cooldown_sec"],
        projects=merged["projects"],
        container=ContainerSpec(**container), budgets=BudgetSpec(**budgets), harnesses=merged["harnesses"],
        allowed_subagent_families=allowed_families,
        routing_escalate_below=float(esc_rate),
        routing_min_bucket_samples=int(routing["min_bucket_samples"]),
        review=review,
        override=OverrideSpec(exclude_paths=tuple(x.strip() for x in raw_excludes)),
        hooks=HooksSpec(**merged["hooks"]),
        mcp=McpSpec(**merged["mcp"]),
        rollover=rollover, guardrails=guardrails,
        background_delegation_enabled=defaults["background_delegation_enabled"],
        profile_recommendation_mode=defaults["profile_recommendation_mode"],
        background_global_slots=defaults["background_global_slots"],
        background_owner_slots=defaults["background_owner_slots"],
        background_budget_cap=background_cap,
    )


def load_config(path: Path | None = None) -> OcxConfig:
    source = default_config_path() if path is None else Path(path)
    try:
        with source.open(encoding="utf-8") as stream:
            payload = json.load(stream)
    except FileNotFoundError:
        cfg = OcxConfig()
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Cannot read configuration {source}: {error}") from error
    else:
        cfg = _parse_config(payload)
    from dataclasses import replace as _replace

    cfg = _replace(cfg, guardrails=_replace(cfg.guardrails, rules=load_guardrail_rules(source.parent)))
    env_models = resolve_setting("MODELS_PATH") or ""
    models_path: Path | None = None
    if env_models:
        models_path = Path(env_models).expanduser()
    elif path is None:
        from pitloop.profile_models import default_models_path

        models_path = default_models_path()
    else:
        sibling = Path(path).parent / "models.toml"
        if sibling.is_file():
            models_path = sibling
    if models_path is not None and models_path.is_file():
        from pitloop.profile_models import load_model_overrides

        overrides = load_model_overrides(models_path)
        allowed = cfg.allowed_subagent_families or (overrides.allowed_subagent_families or ())
        esc = (
            overrides.escalate_below_pass_rate
            if overrides.escalate_below_pass_rate is not None and cfg.routing_escalate_below == 0.60
            else cfg.routing_escalate_below
        )
        min_samples = (
            overrides.min_bucket_samples
            if overrides.min_bucket_samples is not None and cfg.routing_min_bucket_samples == 5
            else cfg.routing_min_bucket_samples
        )
        if (
            allowed != cfg.allowed_subagent_families
            or esc != cfg.routing_escalate_below
            or min_samples != cfg.routing_min_bucket_samples
        ):
            from dataclasses import replace

            cfg = replace(
                cfg,
                allowed_subagent_families=allowed,
                routing_escalate_below=esc,
                routing_min_bucket_samples=min_samples,
            )
    return cfg


# ---- Profile policy files beside config.json (guardrail_rules.toml, workflow.toml) -------------
# Neither file holds on/off switches: config.json stays the only authority for enabling guards.
# Unknown tables or keys produce diagnostics, never errors, so a newer profile never locks anyone out.
GUARDRAIL_RULES_FILENAME = "guardrail_rules.toml"
WORKFLOW_FILENAME = "workflow.toml"
_TIER_FIX = "Fix the file, or set guardrails.subagent_tier_enabled to false in config.json."


def _policy_file(path_or_dir: str | Path | None, filename: str) -> Path:
    """Resolve a policy file: None means beside the active config.json; a directory or config.json means its sibling."""
    if path_or_dir is None:
        return default_config_path().parent / filename
    path = Path(path_or_dir).expanduser()
    if path.suffix == ".toml":
        return path
    if path.suffix == ".json" or path.is_file():
        return path.parent / filename
    return path / filename


def _read_toml(path: Path) -> tuple[dict[str, Any] | None, str]:
    """Return (document, problem); a missing file is (None, "")."""
    import tomllib

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, ""
    except (OSError, UnicodeError) as error:
        return None, f"cannot read the file ({type(error).__name__}: {error})"
    try:
        return tomllib.loads(text), ""
    except tomllib.TOMLDecodeError as error:
        return None, f"invalid TOML ({error})"


def _unknown_keys(table: Mapping[str, Any], known: Any, label: str, path: Path, kind: str = "key") -> list[str]:
    """Diagnostics for names a newer Pitloop may understand; the names are ignored, never fatal."""
    notes = []
    for key in sorted(set(table) - set(known)):
        name = f"{label}.{key}" if label else key
        where = f"table [{name}]" if kind == "table" else f"key {name}"
        reason = ("config.json is the only on/off authority" if key == "enabled"
                  else "config.json rollover.handoff_dirs is the only handoff authority" if key == "handoff_dirs"
                  else "written for a newer Pitloop?")
        notes.append(f"{path}: ignoring unknown {where} ({reason})")
    return notes


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _tier_section(doc: Mapping[str, Any], name: str, spec_type: Any, path: Path,
                  notes: list[str]) -> tuple[dict[str, Any] | None, str]:
    """Validate one [subagent_tier.<name>] table; every declared key is required."""
    label = f"subagent_tier.{name}"
    table = doc.get(name)
    if not isinstance(table, dict):
        return None, f"missing table [{label}]"
    notes.extend(_unknown_keys(table, {f.name for f in dataclass_fields(spec_type)}, label, path))
    values: dict[str, Any] = {}
    for item in dataclass_fields(spec_type):
        key, kind = f"{label}.{item.name}", item.type
        if item.name not in table:
            return None, f"missing required key {key}"
        value = table[item.name]
        if kind == "bool":
            if type(value) is not bool:
                return None, f"{key} must be a boolean"
        elif kind == "tuple[str, ...]":
            if not _string_list(value):
                return None, f"{key} must be a list of strings"
            value = tuple(value)
        elif not isinstance(value, str) or not value:
            return None, f"{key} must be a non-empty string"
        if name == "patterns":
            try:
                re.compile(value)
            except re.error as error:
                return None, f"{key} is an invalid regex ({error})"
        values[item.name] = value
    return values, ""


def parse_guardrail_rules(doc: Mapping[str, Any], path: str | Path = GUARDRAIL_RULES_FILENAME) -> GuardrailRulesSpec:
    """Validate a parsed guardrail_rules.toml document; never raises."""
    path = Path(path)
    notes = _unknown_keys(doc, {"pool_panes", "subagent_tier"}, "", path, "table")
    pool = PoolPanesRulesSpec()
    table = doc.get("pool_panes", {})
    if not isinstance(table, dict):
        notes.append(f"{path}: [pool_panes] must be a table; using the core pool-pane message")
    else:
        notes.extend(_unknown_keys(table, {"deny_reason"}, "pool_panes", path))
        reason = table.get("deny_reason")
        if isinstance(reason, str) and reason.strip():
            pool = PoolPanesRulesSpec(deny_reason=reason)
        elif reason is not None:
            notes.append(f"{path}: pool_panes.deny_reason must be a non-empty string; using the core message")
    tier = doc.get("subagent_tier")
    if not isinstance(tier, dict):
        error = "missing table [subagent_tier]"
        return GuardrailRulesSpec(pool, None, str(path), f"{path}: {error}. {_TIER_FIX}", tuple(notes))
    notes.extend(_unknown_keys(tier, {"patterns", "rules", "messages"}, "subagent_tier", path, "table"))
    parts = {}
    for name, spec_type in (("patterns", SubagentTierPatternsSpec), ("rules", SubagentTierRulesSpec),
                            ("messages", SubagentTierMessagesSpec)):
        values, error = _tier_section(tier, name, spec_type, path, notes)
        if values is None:
            return GuardrailRulesSpec(pool, None, str(path), f"{path}: {error}. {_TIER_FIX}", tuple(notes))
        parts[name] = spec_type(**values)
    return GuardrailRulesSpec(pool, SubagentTierSpec(**parts), str(path), "", tuple(notes))


def load_guardrail_rules(path_or_dir: str | Path | None = None) -> GuardrailRulesSpec:
    """Load guardrail_rules.toml beside the active (or given) config.json; never raises."""
    path = _policy_file(path_or_dir, GUARDRAIL_RULES_FILENAME)
    doc, problem = _read_toml(path)
    if doc is None:
        fix = _TIER_FIX if problem else _TIER_FIX.replace("Fix the file", "Create the file")
        problem = problem or "file not found"
        return GuardrailRulesSpec(source=str(path), error=f"{path}: {problem}. {fix}",
                                  diagnostics=(f"{path}: {problem}",))
    return parse_guardrail_rules(doc, path)


def parse_workflow_policy(doc: Mapping[str, Any], path: str | Path = WORKFLOW_FILENAME) -> WorkflowPolicySpec:
    """Validate a parsed workflow.toml document; bad values fall back to defaults with a diagnostic."""
    path = Path(path)
    sections = {"rollover": RolloverPolicySpec, "tokens": TokensPolicySpec, "topology": TopologyPolicySpec,
                "skills": SkillsPolicySpec, "arch_sync": ArchSyncPolicySpec}
    notes = _unknown_keys(doc, sections, "", path, "table")
    parsed: dict[str, Any] = {}
    for name, spec_type in sections.items():
        table = doc.get(name, {})
        if not isinstance(table, dict):
            notes.append(f"{path}: [{name}] must be a table; using defaults")
            table = {}
        known = {f.name: f for f in dataclass_fields(spec_type)}
        notes.extend(_unknown_keys(table, known, name, path))
        values: dict[str, Any] = {}
        for key, value in table.items():
            if key not in known:
                continue
            if known[key].type == "tuple[str, ...]":
                if _string_list(value):
                    values[key] = tuple(value)
                    continue
                notes.append(f"{path}: {name}.{key} must be a list of strings; using the default")
            elif isinstance(value, str):
                values[key] = value
            else:
                notes.append(f"{path}: {name}.{key} must be a string; using the default")
        parsed[name] = spec_type(**values)
    return WorkflowPolicySpec(**parsed, source=str(path), diagnostics=tuple(notes))


def load_workflow_policy(path_or_dir: str | Path | None = None) -> WorkflowPolicySpec:
    """Load workflow.toml beside the active (or given) config.json; never raises.

    A missing or malformed file returns the neutral core defaults plus diagnostics.
    """
    try:
        path = _policy_file(path_or_dir, WORKFLOW_FILENAME)
    except Exception as error:  # A broken settings environment must not break hook paths.
        return WorkflowPolicySpec(diagnostics=(f"cannot locate {WORKFLOW_FILENAME} ({error}); using defaults",))
    doc, problem = _read_toml(path)
    if doc is None:
        return WorkflowPolicySpec(source=str(path),
                                  diagnostics=(f"{path}: {problem or 'file not found'}; using defaults",))
    return parse_workflow_policy(doc, path)


def save_config(config: OcxConfig, path: Path | None = None) -> Path:
    validated = _parse_config(config.to_dict())
    destination = default_config_path() if path is None else Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent,
            prefix=f".{destination.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            json.dump(validated.to_dict(), stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, destination)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return destination


def save_default_config(path: Path | None = None, *, overwrite: bool = False) -> Path:
    """Initialize preferences without replacing an existing file by default."""
    destination = default_config_path() if path is None else Path(path)
    if destination.exists() and not overwrite:
        return destination
    return save_config(OcxConfig(), destination)


def resolve_project_review_spec(config: OcxConfig, project: str | None) -> ReviewSpec:
    """Merge config.review with any validated projects.<name>.review override."""
    # Validate the base from raw fields (to_dict() would coerce bools/floats and hide bad values).
    base = config.review
    validated = _review_overrides({
        "max_rounds_by_tier": dict(base.max_rounds_by_tier),
        "evidence_bloat_ratio": base.evidence_bloat_ratio,
        "evidence_bloat_min_files": base.evidence_bloat_min_files,
        "enforce_opposite_vendor": base.enforce_opposite_vendor,
        "allow_human_waiver_tiers": list(base.allow_human_waiver_tiers),
        "require_coverage": base.require_coverage,
    }, "review")
    # Rebuild from the validated copy so the returned spec is always normalized.
    base = _apply_review(ReviewSpec(), validated)
    override = config.projects.get(project, {}).get("review") if project is not None else None
    if override is None:
        return base
    return _apply_review(base, _review_overrides(override, f"projects.{project}.review"))


def resolve_project_defaults(config: OcxConfig, project: str | None) -> dict[str, Any]:
    resolved = {"executor": config.default_executor, "tier": config.default_tier,
                "acceptance_cmd": config.default_acceptance_cmd, "model": None,
                "require_acceptance": (config.default_require_acceptance
                    if config.default_require_acceptance is not None else config.mcp.require_acceptance),
                "verify_timeout_sec": None, "receipts_dir": None}
    if project is not None:
        resolved.update(deepcopy(config.projects.get(project, {})))
    return resolved


def resolve_project_port_config(config: OcxConfig, project: str | None) -> dict[str, Any] | None:
    """Return the validated port lease settings for a project, or None when it has no port_range.

    Keys: `port_range` (tuple), `env_var` (default TEST_DB_PORT), `teardown_cmd` (list or None).
    """
    settings = config.projects.get(project, {}) if project is not None else {}
    port_range = settings.get("port_range")
    if port_range is None:
        return None
    _validate_project_port_settings(str(project), settings)
    teardown = settings.get("compose_teardown_cmd")
    return {
        "port_range": (int(port_range[0]), int(port_range[1])),
        "env_var": settings.get("port_env_var") or _DEFAULT_PORT_ENV_VAR,
        "teardown_cmd": list(teardown) if teardown else None,
    }


def resolve_project_receipts_dir(config: OcxConfig, project: str | None, repo_root: str | Path) -> Path | None:
    """Return the configured per-project receipts directory as an absolute path, or None.

    ``~`` is expanded; a relative path is resolved against the task's repository root.
    """
    raw = resolve_project_defaults(config, project).get("receipts_dir")
    if raw is None:
        return None
    path = Path(str(raw).strip()).expanduser()
    if not path.is_absolute():
        path = Path(repo_root) / path
    return Path(os.path.abspath(path))


def resolve_project_config(config: OcxConfig, project: str | None) -> ProjectConfig:
    """Return the opt-in runtime knobs for a project.

    A non-empty `projects.<name>.executor_mcp_allowlist` overrides
    `defaults.executor_mcp_allowlist`; an empty or missing one inherits the default.
    """
    settings = config.projects.get(project, {}) if project is not None else {}
    _validate_project_runtime_settings(str(project), settings)
    raw_allowlist = settings.get("executor_mcp_allowlist") or []
    allowlist = _mcp_allowlist(raw_allowlist, f"projects.{project}.executor_mcp_allowlist")
    threshold = settings.get("verify_load_threshold")
    workers = settings.get("verify_load_workers")
    return ProjectConfig(
        executor_mcp_allowlist=allowlist or tuple(config.default_executor_mcp_allowlist),
        browser_mcp_server=settings.get("browser_mcp_server") or config.default_browser_mcp_server,
        verify_load_threshold=None if threshold is None else float(threshold),
        verify_load_workers=None if workers is None else int(workers),
    )
