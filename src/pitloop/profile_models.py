"""External TOML-backed model tier, effort, alias, critic, and routing overrides."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import tomllib
from typing import Any

from pitloop.harnesses import (
    HARNESS_NAME_RE,
    VALID_EFFORT_LEVELS,
    VALID_MODEL_PROFILES,
    HarnessSpec,
)

VALID_TIER_KEYS: tuple[str, ...] = (*VALID_MODEL_PROFILES, "default")

_BUILTIN_MODEL_PREFIXES: dict[str, tuple[str, ...]] = {
    "claude": ("claude-",),
    "codex": ("gpt-", "o1", "o3", "o4", "codex-"),
    "agy": ("gemini-",),
    "gemini": ("gemini-",),
}

_MALFORMED_CLAUDE_SHORTHAND_RE = re.compile(
    r"^(?:claude-.*\..*|(?:sonnet|opus|haiku)(?:[-_.]?\d+(?:\.\d+)+|[-_]\d+[-_]\d+).*)$"
)
_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def default_models_path() -> Path | None:
    """Return the models.toml path from OCX_MODELS_PATH or standard config locations.

    Search order when OCX_MODELS_PATH is unset:
    1. ~/.config/ocx/models.toml (if present)
    2. ~/.config/pitloop/models.toml (if present)
    3. ~/.config/ocx/models.toml (default target path)
    """
    configured = os.environ.get("OCX_MODELS_PATH")
    if configured is not None and configured.strip():
        return Path(configured.strip()).expanduser()
    from .workspace_profiles import get_active_workspace_profile

    active_profile = get_active_workspace_profile()
    if active_profile is not None:
        return active_profile.models_path
    primary = Path.home() / ".config" / "ocx" / "models.toml"
    fallback = Path.home() / ".config" / "pitloop" / "models.toml"
    if primary.is_file():
        return primary
    if fallback.is_file():
        return fallback
    return primary


@dataclass(frozen=True)
class ModelOverrides:
    """Validated overrides loaded from models.toml."""

    tiers: dict[str, dict[str, str]] = field(default_factory=dict)
    effort: dict[str, dict[str, str]] = field(default_factory=dict)
    aliases: dict[str, dict[str, str]] = field(default_factory=dict)
    preferred_critics: dict[str, tuple[str, ...]] = field(default_factory=dict)
    adversarial_critics: dict[str, tuple[str, str]] = field(default_factory=dict)
    allowed_subagent_families: tuple[str, ...] | None = None
    escalate_below_pass_rate: float | None = None
    min_bucket_samples: int | None = None
    roles: dict[str, str] = field(default_factory=dict)


def _require_table(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a TOML table")
    return value


def _validate_harness_name(name: Any, label: str, *, normalize: bool = False) -> str:
    if not isinstance(name, str):
        raise ValueError(f"{label} must be a valid harness name, got {name!r}")
    candidate = name.strip().lower() if normalize else name
    if not HARNESS_NAME_RE.match(candidate):
        raise ValueError(f"{label} has invalid harness name {name!r}")
    return candidate


def _validate_model_id(harness: str, raw_model: Any, label: str) -> str:
    if not isinstance(raw_model, str) or not raw_model.strip():
        raise ValueError(f"{label} must be a non-empty model ID string")
    token = raw_model.strip()
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise ValueError(f"{label} contains whitespace or control characters in model ID {raw_model!r}")
    low = token.lower()
    if low == "auto":
        return "auto"
    if harness == "claude" and low in {"haiku", "sonnet", "opus"}:
        return low
    if _MALFORMED_CLAUDE_SHORTHAND_RE.match(low):
        raise ValueError(
            f"{label} has malformed Claude model ID {raw_model!r}; "
            "use hyphenated canonical IDs such as 'claude-sonnet-5-5', 'claude-opus-5-5', or 'claude-haiku-4-5'"
        )
    prefixes = _BUILTIN_MODEL_PREFIXES.get(harness)
    if prefixes is not None:
        if not any(low.startswith(prefix) for prefix in prefixes):
            expected = ", ".join(repr(prefix) for prefix in prefixes)
            raise ValueError(
                f"{label} has invalid model ID {raw_model!r} for built-in harness {harness!r} "
                f"(expected prefix {expected})"
            )
        if harness == "claude" and "." in low:
            raise ValueError(
                f"{label} has dotted Claude model ID {raw_model!r}; "
                "use hyphens instead of dots (for example 'claude-sonnet-5-5')"
            )
    return token


def _parse_tiers(raw: Any) -> dict[str, dict[str, str]]:
    table = _require_table(raw, "tiers")
    parsed: dict[str, dict[str, str]] = {}
    for harness_key, section in table.items():
        harness = _validate_harness_name(harness_key, f"tiers.{harness_key}")
        entries = _require_table(section, f"tiers.{harness}")
        harness_tiers: dict[str, str] = {}
        for tier_key, model_val in entries.items():
            if not isinstance(tier_key, str) or tier_key not in VALID_TIER_KEYS:
                raise ValueError(
                    f"tiers.{harness} has invalid tier key {tier_key!r} "
                    f"(expected one of {VALID_TIER_KEYS})"
                )
            harness_tiers[tier_key] = _validate_model_id(
                harness, model_val, f"tiers.{harness}.{tier_key}"
            )
        parsed[harness] = harness_tiers
    return parsed


def _parse_effort(raw: Any) -> dict[str, dict[str, str]]:
    table = _require_table(raw, "effort")
    parsed: dict[str, dict[str, str]] = {}
    for harness_key, section in table.items():
        harness = _validate_harness_name(harness_key, f"effort.{harness_key}")
        entries = _require_table(section, f"effort.{harness}")
        harness_effort: dict[str, str] = {}
        for profile_key, level_val in entries.items():
            if not isinstance(profile_key, str) or profile_key not in VALID_MODEL_PROFILES:
                raise ValueError(
                    f"effort.{harness} has invalid profile key {profile_key!r} "
                    f"(expected one of {VALID_MODEL_PROFILES})"
                )
            if not isinstance(level_val, str) or level_val.strip().lower() not in VALID_EFFORT_LEVELS:
                raise ValueError(
                    f"effort.{harness}.{profile_key} must be one of {VALID_EFFORT_LEVELS}, got {level_val!r}"
                )
            harness_effort[profile_key] = level_val.strip().lower()
        parsed[harness] = harness_effort
    return parsed


def _parse_aliases(raw: Any) -> dict[str, dict[str, str]]:
    table = _require_table(raw, "aliases")
    parsed: dict[str, dict[str, str]] = {}
    for harness_key, section in table.items():
        harness = _validate_harness_name(harness_key, f"aliases.{harness_key}")
        entries = _require_table(section, f"aliases.{harness}")
        harness_aliases: dict[str, str] = {}
        for alias_key, model_val in entries.items():
            alias = _validate_harness_name(alias_key, f"aliases.{harness}.{alias_key}", normalize=True)
            if alias in harness_aliases:
                raise ValueError(f"aliases.{harness} has duplicate alias {alias!r}")
            harness_aliases[alias] = _validate_model_id(
                harness, model_val, f"aliases.{harness}.{alias}"
            )
        parsed[harness] = harness_aliases
    return parsed


def _parse_critics(raw: Any) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, str]]]:
    table = _require_table(raw, "critics")
    allowed = {"preferred", "adversarial"}
    unknown = set(table.keys()) - allowed
    if unknown:
        raise ValueError(f"Unknown critics section: {sorted(unknown)[0]!r}")

    preferred: dict[str, tuple[str, ...]] = {}
    if "preferred" in table:
        pref_table = _require_table(table["preferred"], "critics.preferred")
        for harness_key, raw_list in pref_table.items():
            harness = _validate_harness_name(harness_key, f"critics.preferred.{harness_key}")
            if not isinstance(raw_list, (list, tuple)):
                raise ValueError(f"critics.preferred.{harness} must be a list of harness names")
            critics = tuple(
                _validate_harness_name(
                    item, f"critics.preferred.{harness}[{idx}]", normalize=True
                )
                for idx, item in enumerate(raw_list)
            )
            preferred[harness] = critics

    adversarial: dict[str, tuple[str, str]] = {}
    if "adversarial" in table:
        adv_table = _require_table(table["adversarial"], "critics.adversarial")
        for harness_key, entry in adv_table.items():
            harness = _validate_harness_name(harness_key, f"critics.adversarial.{harness_key}")
            if isinstance(entry, (list, tuple)):
                if len(entry) != 2:
                    raise ValueError(
                        f"critics.adversarial.{harness} must be a 2-item [critic_harness, model_id] list "
                        "or a {harness, model} table"
                    )
                critic_raw, model_raw = entry
            elif isinstance(entry, Mapping):
                unknown_adv = set(entry.keys()) - {"harness", "model"}
                if unknown_adv:
                    raise ValueError(
                        f"Unknown critics.adversarial.{harness} setting: {sorted(unknown_adv)[0]!r}"
                    )
                if "harness" not in entry or "model" not in entry:
                    raise ValueError(
                        f"critics.adversarial.{harness} must define both 'harness' and 'model'"
                    )
                critic_raw = entry["harness"]
                model_raw = entry["model"]
            else:
                raise ValueError(
                    f"critics.adversarial.{harness} must be a [critic_harness, model_id] list "
                    "or a {harness, model} table"
                )
            critic_harness = _validate_harness_name(
                critic_raw, f"critics.adversarial.{harness}.harness", normalize=True
            )
            model_id = _validate_model_id(
                critic_harness, model_raw, f"critics.adversarial.{harness}.model"
            )
            adversarial[harness] = (critic_harness, model_id)

    return preferred, adversarial


def _parse_routing(raw: Any) -> tuple[tuple[str, ...] | None, float | None, int | None]:
    table = _require_table(raw, "routing")
    allowed = {"allowed_subagent_families", "escalate_below_pass_rate", "min_bucket_samples"}
    unknown = set(table.keys()) - allowed
    if unknown:
        raise ValueError(f"Unknown routing setting: {sorted(unknown)[0]!r}")

    allowed_families: tuple[str, ...] | None = None
    if "allowed_subagent_families" in table:
        raw_families = table["allowed_subagent_families"]
        if not isinstance(raw_families, (list, tuple)) or any(
            not isinstance(item, str) or not item.strip() for item in raw_families
        ):
            raise ValueError("routing.allowed_subagent_families must be a list of non-empty strings")
        allowed_families = tuple(item.strip().lower() for item in raw_families)

    escalate_rate: float | None = None
    if "escalate_below_pass_rate" in table:
        raw_rate = table["escalate_below_pass_rate"]
        if type(raw_rate) not in (int, float):
            raise ValueError("routing.escalate_below_pass_rate must be a number between 0.0 and 1.0")
        rate = float(raw_rate)
        if not math.isfinite(rate) or not (0.0 <= rate <= 1.0):
            raise ValueError("routing.escalate_below_pass_rate must be between 0.0 and 1.0")
        escalate_rate = rate

    min_samples: int | None = None
    if "min_bucket_samples" in table:
        raw_samples = table["min_bucket_samples"]
        if type(raw_samples) is not int or raw_samples < 1:
            raise ValueError("routing.min_bucket_samples must be an integer >= 1")
        min_samples = raw_samples

    return allowed_families, escalate_rate, min_samples


def _parse_payload(payload: Any) -> ModelOverrides:
    root = _require_table(payload, "models configuration")
    allowed_sections = {"tiers", "effort", "aliases", "critics", "routing", "roles"}
    unknown = set(root.keys()) - allowed_sections
    if unknown:
        raise ValueError(f"Unknown models.toml section: {sorted(unknown)[0]!r}")

    tiers = _parse_tiers(root["tiers"]) if "tiers" in root else {}
    effort = _parse_effort(root["effort"]) if "effort" in root else {}
    aliases = _parse_aliases(root["aliases"]) if "aliases" in root else {}
    preferred_critics: dict[str, tuple[str, ...]] = {}
    adversarial_critics: dict[str, tuple[str, str]] = {}
    if "critics" in root:
        preferred_critics, adversarial_critics = _parse_critics(root["critics"])
    allowed_families: tuple[str, ...] | None = None
    escalate_rate: float | None = None
    min_samples: int | None = None
    if "routing" in root:
        allowed_families, escalate_rate, min_samples = _parse_routing(root["routing"])

    roles = dict(_require_table(root.get("roles", {}), "roles"))
    for role, profile in roles.items():
        if not isinstance(profile, str) or profile not in VALID_MODEL_PROFILES:
            raise ValueError(f"roles.{role} must be a valid profile tier")

    return ModelOverrides(
        roles=roles,
        tiers=tiers,
        effort=effort,
        aliases=aliases,
        preferred_critics=preferred_critics,
        adversarial_critics=adversarial_critics,
        allowed_subagent_families=allowed_families,
        escalate_below_pass_rate=escalate_rate,
        min_bucket_samples=min_samples,
    )


def _validate_overrides(overrides: ModelOverrides) -> ModelOverrides:
    payload: dict[str, Any] = {}
    if overrides.roles:
        payload["roles"] = overrides.roles
    if overrides.tiers:
        payload["tiers"] = overrides.tiers
    if overrides.effort:
        payload["effort"] = overrides.effort
    if overrides.aliases:
        payload["aliases"] = overrides.aliases
    critics: dict[str, Any] = {}
    if overrides.preferred_critics:
        critics["preferred"] = overrides.preferred_critics
    if overrides.adversarial_critics:
        critics["adversarial"] = overrides.adversarial_critics
    if critics:
        payload["critics"] = critics
    routing: dict[str, Any] = {}
    if overrides.allowed_subagent_families is not None:
        routing["allowed_subagent_families"] = overrides.allowed_subagent_families
    if overrides.escalate_below_pass_rate is not None:
        routing["escalate_below_pass_rate"] = overrides.escalate_below_pass_rate
    if overrides.min_bucket_samples is not None:
        routing["min_bucket_samples"] = overrides.min_bucket_samples
    if routing:
        payload["routing"] = routing
    return _parse_payload(payload)


def load_model_overrides(path: Path | None = None) -> ModelOverrides:
    """Load and validate model overrides from a TOML file.

    When path is None, resolves via default_models_path() and returns an empty
    ModelOverrides() if the file does not exist. When an explicit path is given,
    a missing file raises ValueError.
    """
    explicit = path is not None
    source = Path(path).expanduser() if explicit else default_models_path()
    if source is None or not source.exists():
        if explicit:
            raise ValueError(f"Model overrides file not found: {source}")
        return ModelOverrides()
    if not source.is_file():
        raise ValueError(f"Model overrides path is not a file: {source}")
    try:
        raw_text = source.read_text(encoding="utf-8")
        payload = tomllib.loads(raw_text)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"Cannot read model overrides {source}: {error}") from error
    return _parse_payload(payload)


def apply_model_overrides(
    specs: Mapping[str, HarnessSpec],
    overrides: ModelOverrides,
) -> dict[str, HarnessSpec]:
    """Return a fresh dict of HarnessSpec objects with validated overrides applied.

    Never mutates the input mapping, its HarnessSpec instances, or their nested dicts.
    """
    validated = _validate_overrides(overrides)
    updated: dict[str, HarnessSpec] = {}
    for name, spec in specs.items():
        tier_ov = validated.tiers.get(name, {})
        effort_ov = validated.effort.get(name, {})
        alias_ov = validated.aliases.get(name, {})

        new_default_model = tier_ov.get("default", spec.default_model)
        new_profile_models = dict(spec.profile_models)
        for profile in VALID_MODEL_PROFILES:
            if profile in tier_ov:
                new_profile_models[profile] = tier_ov[profile]

        new_profile_effort = dict(spec.profile_effort)
        for profile in VALID_MODEL_PROFILES:
            if profile in effort_ov:
                new_profile_effort[profile] = effort_ov[profile]

        new_alias_models = dict(spec.alias_models)
        new_alias_models.update(alias_ov)

        new_preferred_critics = (
            validated.preferred_critics[name]
            if name in validated.preferred_critics
            else spec.preferred_critics
        )

        updated[name] = replace(
            spec,
            default_model=new_default_model,
            profile_models=new_profile_models,
            profile_effort=new_profile_effort,
            alias_models=new_alias_models,
            preferred_critics=new_preferred_critics,
        )
    return updated


def _toml_key(key: str) -> str:
    if _BARE_TOML_KEY_RE.match(key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_default_models_toml(specs: Mapping[str, HarnessSpec]) -> str:
    """Render a clean, commented starter models.toml derived from HarnessSpec definitions."""
    lines: list[str] = [
        "# OCX model tier, reasoning effort, alias, critic, and routing overrides.",
        "# Default location: ~/.config/ocx/models.toml (override with OCX_MODELS_PATH).",
        "# Edit canonical model IDs here without modifying source code.",
        "",
        "# Model tiers per harness (supported keys: default, cheap, standard, frontier).",
    ]

    for name, spec in specs.items():
        lines.append(f"[tiers.{_toml_key(name)}]")
        lines.append(f"default = {_toml_str(spec.default_model)}")
        for profile in VALID_MODEL_PROFILES:
            model_id = spec.profile_models.get(profile)
            if model_id:
                lines.append(f"{profile} = {_toml_str(model_id)}")
        lines.append("")

    effort_specs = [(name, spec) for name, spec in specs.items() if spec.profile_effort]
    if effort_specs:
        lines.append("# Default reasoning effort per profile (low, medium, high).")
        for name, spec in effort_specs:
            lines.append(f"[effort.{_toml_key(name)}]")
            for profile in VALID_MODEL_PROFILES:
                level = spec.profile_effort.get(profile)
                if level:
                    lines.append(f"{profile} = {_toml_str(level)}")
            lines.append("")

    alias_specs = [(name, spec) for name, spec in specs.items() if spec.alias_models]
    if alias_specs:
        lines.append("# Model shorthand aliases per harness.")
        for name, spec in alias_specs:
            lines.append(f"[aliases.{_toml_key(name)}]")
            for alias, model_id in spec.alias_models.items():
                lines.append(f"{_toml_key(alias)} = {_toml_str(model_id)}")
            lines.append("")

    critic_specs = [(name, spec) for name, spec in specs.items() if spec.preferred_critics]
    if critic_specs:
        lines.append("# Preferred cross-family critic order per author harness.")
        lines.append("[critics.preferred]")
        for name, spec in critic_specs:
            rendered = ", ".join(_toml_str(c) for c in spec.preferred_critics)
            lines.append(f"{_toml_key(name)} = [{rendered}]")
        lines.append("")

    adversarial_pairs: list[tuple[str, str, str]] = []
    for name, spec in specs.items():
        candidates = list(spec.preferred_critics) + [
            other for other in specs if other not in spec.preferred_critics
        ]
        for cand in candidates:
            cand_spec = specs.get(cand)
            if cand_spec is not None and cand_spec.family != spec.family:
                frontier = cand_spec.profile_models.get("frontier") or cand_spec.default_model
                adversarial_pairs.append((name, cand, frontier))
                break

    if adversarial_pairs:
        lines.append("# Optional adversarial critic pinning (author -> [critic_harness, model_id]).")
        lines.append("[critics.adversarial]")
        for author, critic, model_id in adversarial_pairs:
            lines.append(
                f"{_toml_key(author)} = [{_toml_str(critic)}, {_toml_str(model_id)}]"
            )
        lines.append("")

    lines.extend(
        [
            "# Optional routing policy overrides (uncomment to activate).",
            "# [routing]",
            "# allowed_subagent_families = []",
            "# escalate_below_pass_rate = 0.60",
            "# min_bucket_samples = 5",
            "",
        ]
    )

    return "\n".join(lines)


def resolve_role_profile(role: str, overrides: ModelOverrides | None = None) -> str:
    """Return the configured role tier or a portable default."""
    configured = load_model_overrides() if overrides is None else overrides
    defaults = {"reader": "cheap", "executor": "standard", "lens": "standard",
                "master_planner": "frontier", "project_planner": "frontier", "designer": "frontier"}
    return configured.roles.get(role, defaults.get(role, "standard"))


def discover_installed_models(home_dir: Path | None = None, *, write_cache: bool = False) -> dict[str, dict[str, Any]]:
    """Inspect CLI settings without invoking a model or changing its configuration."""
    home = Path.home() if home_dir is None else Path(home_dir)
    locations = {"claude": (".claude/settings.json", "claude"),
                 "codex": (".codex/config.toml", "codex"),
                 "agy": (".gemini/antigravity-cli/settings.json", "agy")}
    discovered = {}
    for harness, (relative, executable) in locations.items():
        model = "auto"
        try:
            path = home / relative
            raw = path.read_text(encoding="utf-8")
            data = tomllib.loads(raw) if path.suffix == ".toml" else json.loads(raw)
            candidate = data.get("model") if isinstance(data, dict) else None
            if isinstance(candidate, str) and candidate.strip():
                model = candidate.strip()
        except (OSError, ValueError, UnicodeError):
            pass
        discovered[harness] = {"model": model, "available": shutil.which(executable) is not None}
    if write_cache:
        target = home / ".cache/ocx/discovered-models.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(discovered, handle, indent=2)
                handle.write("\n")
            os.replace(temporary, target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return discovered
