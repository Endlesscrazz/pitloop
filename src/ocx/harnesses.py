"""Pluggable harness registry, model-family isolation, and custom CLI agent specs."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any

HARNESS_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
VALID_MODEL_PROFILES = ("cheap", "standard", "frontier")
VALID_EFFORT_LEVELS = ("low", "medium", "high")


@dataclass(frozen=True)
class HarnessSpec:
    name: str
    family: str
    executable: str
    default_model: str
    herdr_kind: str
    aliases: tuple[str, ...] = ()
    alias_models: Mapping[str, str] = field(default_factory=dict)
    profile_models: Mapping[str, str] = field(default_factory=dict)
    profile_effort: Mapping[str, str] = field(default_factory=dict)
    auth_env_vars: tuple[str, ...] = ()
    optional_auth_env_vars: tuple[str, ...] = ()
    preferred_critics: tuple[str, ...] = ()
    argv_template: tuple[str, ...] = ()
    restricted_argv_template: tuple[str, ...] = ()
    critic_argv_template: tuple[str, ...] = ()


BUILTIN_HARNESS_SPECS: dict[str, HarnessSpec] = {
    "claude": HarnessSpec(
        name="claude",
        family="anthropic",
        executable="claude",
        default_model="claude-sonnet-5-5",
        herdr_kind="claude",
        aliases=("sonnet", "opus", "haiku", "claude-code"),
        alias_models={
            "sonnet": "claude-sonnet-5-5",
            "opus": "claude-opus-5-5",
            "haiku": "claude-haiku-4-5",
        },
        profile_models={
            "cheap": "claude-haiku-5-5",
            "standard": "claude-sonnet-5-5",
            "frontier": "claude-opus-5-5",
        },
        profile_effort={
            "cheap": "low",
            "standard": "medium",
            "frontier": "high",
        },
        auth_env_vars=("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
        optional_auth_env_vars=("ANTHROPIC_BASE_URL",),
        preferred_critics=("codex", "agy", "gemini"),
    ),
    "codex": HarnessSpec(
        name="codex",
        family="openai",
        executable="codex",
        default_model="gpt-6.1-sol",
        herdr_kind="codex",
        aliases=("gpt",),
        alias_models={
            "mini": "gpt-6.1-mini",
            "sol": "gpt-6.1-sol",
            "astra": "gpt-6.2-astra",
            "codex": "gpt-6.1-sol",
        },
        profile_models={
            "cheap": "gpt-6.1-mini",
            "standard": "gpt-6.1-sol",
            "frontier": "gpt-6.2-astra",
        },
        profile_effort={
            "cheap": "low",
            "standard": "medium",
            "frontier": "high",
        },
        auth_env_vars=("CODEX_API_KEY", "OPENAI_API_KEY"),
        optional_auth_env_vars=("OPENAI_BASE_URL",),
        preferred_critics=("claude", "agy", "gemini"),
    ),
    "agy": HarnessSpec(
        name="agy",
        family="google",
        executable="agy",
        default_model="gemini-4-hydrogen-high",
        herdr_kind="agy",
        aliases=("antigravity", "hydrogen"),
        alias_models={
            "flash": "gemini-4-flash",
            "flash_lite": "gemini-4-flash",
            "pro": "gemini-4-hydrogen-high",
            "hydrogen": "gemini-4-hydrogen-high",
        },
        profile_models={
            "cheap": "gemini-4-flash",
            "standard": "gemini-4-hydrogen-high",
            "frontier": "gemini-4-hydrogen-high",
        },
        profile_effort={
            "cheap": "low",
            "standard": "medium",
            "frontier": "high",
        },
        auth_env_vars=("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        optional_auth_env_vars=("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION"),
        preferred_critics=("codex", "claude"),
    ),
    "gemini": HarnessSpec(
        name="gemini",
        family="google",
        executable="gemini",
        default_model="gemini-2.5-pro",
        herdr_kind="gemini",
        aliases=("gemini-cli",),
        alias_models={
            "flash": "gemini-2.5-flash",
            "pro": "gemini-2.5-pro",
        },
        profile_models={
            "cheap": "gemini-2.5-flash",
            "standard": "gemini-2.5-pro",
            "frontier": "gemini-2.5-pro",
        },
        profile_effort={
            "cheap": "low",
            "standard": "medium",
            "frontier": "high",
        },
        auth_env_vars=("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        optional_auth_env_vars=("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION"),
        preferred_critics=("codex", "claude"),
    ),
}


_ACTIVE_CUSTOM_HARNESSES: ContextVar[Mapping[str, Any] | None] = ContextVar(
    "_ACTIVE_CUSTOM_HARNESSES", default=None
)
_ACTIVE_MODEL_OVERRIDES: ContextVar[Any | None] = ContextVar(
    "_ACTIVE_MODEL_OVERRIDES", default=None
)


@contextmanager
def use_custom_harnesses(custom: Mapping[str, Any] | None) -> Iterator[None]:
    token = _ACTIVE_CUSTOM_HARNESSES.set(custom)
    try:
        yield
    finally:
        _ACTIVE_CUSTOM_HARNESSES.reset(token)


@contextmanager
def use_model_overrides(overrides: Any | None) -> Iterator[None]:
    token = _ACTIVE_MODEL_OVERRIDES.set(overrides)
    try:
        yield
    finally:
        _ACTIVE_MODEL_OVERRIDES.reset(token)


def _ambient_custom_harnesses() -> Mapping[str, Any] | None:
    ctx_val = _ACTIVE_CUSTOM_HARNESSES.get()
    if ctx_val is not None:
        return ctx_val
    cfg_env = os.environ.get("OCX_CONFIG_PATH")
    cfg_path = Path(cfg_env).expanduser() if cfg_env else (Path.home() / ".config" / "ocx" / "config.json")
    if not cfg_path.is_file():
        return None
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("harnesses"), dict):
            return raw["harnesses"]
    except Exception:
        return None
    return None


def parse_custom_harnesses(raw: Mapping[str, Any] | None) -> dict[str, HarnessSpec]:
    if not raw:
        return {}
    reserved_builtin = {k.lower() for k in BUILTIN_HARNESS_SPECS} | {
        a.lower() for s in BUILTIN_HARNESS_SPECS.values() for a in s.aliases
    }
    seen_custom: set[str] = set()
    specs: dict[str, HarnessSpec] = {}
    for name, cfg in raw.items():
        if not isinstance(name, str) or not HARNESS_NAME_RE.match(name):
            raise ValueError(f"Invalid harness name: {name!r}")
        if name in reserved_builtin:
            raise ValueError(f"Custom harness {name!r} collides with built-in harness or alias")
        if name in seen_custom:
            raise ValueError(f"Duplicate custom harness name {name!r}")
        seen_custom.add(name)
        if not isinstance(cfg, Mapping):
            raise ValueError(f"harnesses.{name} must be an object")
        allowed_keys = {
            "family", "executable", "default_model", "herdr_kind", "aliases",
            "profile_models", "profile_effort",
            "auth_env_vars", "optional_auth_env_vars", "preferred_critics",
            "argv_template", "restricted_argv_template", "critic_argv_template",
        }
        unknown = set(cfg.keys()) - allowed_keys
        if unknown:
            raise ValueError(f"Unknown harnesses.{name} setting: {sorted(unknown)[0]}")
        family = cfg.get("family")
        executable = cfg.get("executable")
        default_model = cfg.get("default_model")
        for label, val in (("family", family), ("executable", executable), ("default_model", default_model)):
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"harnesses.{name}.{label} must be a non-empty string")
        herdr_kind = str(cfg.get("herdr_kind") or name).strip()
        if not herdr_kind:
            raise ValueError(f"harnesses.{name}.herdr_kind must be a non-empty string")

        def _str_tuple(field_name: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
            raw_list = cfg.get(field_name, list(default))
            if not isinstance(raw_list, (list, tuple)) or any(not isinstance(x, str) or not x.strip() for x in raw_list):
                raise ValueError(f"harnesses.{name}.{field_name} must be a list of non-empty strings")
            return tuple(x.strip() for x in raw_list)

        aliases = tuple(a.strip().lower() for a in _str_tuple("aliases"))
        for al in aliases:
            if al == name:
                continue
            if al in reserved_builtin:
                raise ValueError(f"Custom harness {name!r} alias {al!r} collides with built-in harness or alias")
            if al in seen_custom:
                raise ValueError(f"Duplicate custom harness alias {al!r}")
            seen_custom.add(al)

        raw_profiles = cfg.get("profile_models")
        parsed_profiles: dict[str, str] = {}
        if raw_profiles is not None:
            if not isinstance(raw_profiles, Mapping):
                raise ValueError(f"harnesses.{name}.profile_models must be an object")
            for pkey, pval in raw_profiles.items():
                if pkey not in VALID_MODEL_PROFILES:
                    raise ValueError(f"harnesses.{name}.profile_models has invalid profile {pkey!r}")
                if not isinstance(pval, str) or not pval.strip():
                    raise ValueError(f"harnesses.{name}.profile_models.{pkey} must be a non-empty string")
                parsed_profiles[pkey] = pval.strip()

        raw_efforts = cfg.get("profile_effort")
        parsed_efforts: dict[str, str] = {}
        if raw_efforts is not None:
            if not isinstance(raw_efforts, Mapping):
                raise ValueError(f"harnesses.{name}.profile_effort must be an object")
            for pkey, eval_str in raw_efforts.items():
                if pkey not in VALID_MODEL_PROFILES:
                    raise ValueError(f"harnesses.{name}.profile_effort has invalid profile {pkey!r}")
                if not isinstance(eval_str, str) or eval_str.strip().lower() not in VALID_EFFORT_LEVELS:
                    raise ValueError(f"harnesses.{name}.profile_effort.{pkey} must be one of {VALID_EFFORT_LEVELS}")
                parsed_efforts[pkey] = eval_str.strip().lower()

        specs[name] = HarnessSpec(
            name=name,
            family=family.strip().lower(),
            executable=executable.strip(),
            default_model=default_model.strip(),
            herdr_kind=herdr_kind,
            aliases=tuple(al for al in aliases if al != name),
            profile_models=parsed_profiles,
            profile_effort=parsed_efforts,
            auth_env_vars=_str_tuple("auth_env_vars"),
            optional_auth_env_vars=_str_tuple("optional_auth_env_vars"),
            preferred_critics=_str_tuple("preferred_critics", ("codex", "claude", "agy", "gemini")),
            argv_template=_str_tuple("argv_template"),
            restricted_argv_template=_str_tuple("restricted_argv_template"),
            critic_argv_template=_str_tuple("critic_argv_template"),
        )
    return specs


def _merge_manifest_specs(
    registry: dict[str, HarnessSpec],
    manifests: Mapping[str, HarnessSpec],
    custom_specs: Mapping[str, HarnessSpec],
) -> None:
    """Add TOML-declared specs to the registry.

    Built-in names and aliases stay reserved. Explicit custom entries outrank manifests: a
    manifest overridden by name is dropped, and a manifest alias that a custom entry also
    claims is removed so the manifest cannot shadow the custom harness.
    """
    reserved = {k.lower() for k in BUILTIN_HARNESS_SPECS} | {
        a.lower() for s in BUILTIN_HARNESS_SPECS.values() for a in s.aliases
    }
    custom_tokens = set(custom_specs) | {a for s in custom_specs.values() for a in s.aliases}
    live = {name: spec for name, spec in manifests.items() if name not in custom_specs}
    claimed: dict[str, str] = {}
    for name, spec in live.items():
        if name in reserved:
            raise ValueError(f"Manifest harness {name!r} collides with built-in harness or alias")
        kept: list[str] = []
        for alias in spec.aliases:
            if alias in reserved or (alias in manifests and alias != name):
                raise ValueError(f"Manifest harness {name!r} alias {alias!r} collides with another harness")
            if claimed.setdefault(alias, name) != name:
                raise ValueError(f"Manifest alias {alias!r} is claimed by both {claimed[alias]!r} and {name!r}")
            if alias not in custom_tokens:
                kept.append(alias)
        registry[name] = spec if len(kept) == len(spec.aliases) else replace(spec, aliases=tuple(kept))


def _validate_registry_aliases(registry: Mapping[str, HarnessSpec]) -> None:
    """Reject any alias that is a harness name or is claimed by two harnesses."""
    owners: dict[str, str] = {}
    for name, spec in registry.items():
        for alias in spec.aliases:
            if alias == name:
                continue
            if alias in registry:
                raise ValueError(f"Harness {name!r} alias {alias!r} collides with harness {alias!r}")
            if owners.setdefault(alias, name) != name:
                raise ValueError(f"Alias {alias!r} is claimed by both {owners[alias]!r} and {name!r}")


def build_registry(
    custom: Mapping[str, Any] | None = None,
    *,
    manifest_dirs: Sequence[Path] | None = None,
    include_bundled_manifests: bool = False,
) -> dict[str, HarnessSpec]:
    registry = dict(BUILTIN_HARNESS_SPECS)
    effective_custom = _ambient_custom_harnesses() if custom is None else custom
    custom_specs: dict[str, HarnessSpec] = {}
    if effective_custom:
        custom_specs.update(parse_custom_harnesses({
            k: v for k, v in effective_custom.items() if not isinstance(v, HarnessSpec)
        }))
        for k, v in effective_custom.items():
            if isinstance(v, HarnessSpec):
                custom_specs[k] = v
    with_manifests = manifest_dirs is not None or include_bundled_manifests
    if with_manifests:
        from .harness_manifests import discover_manifest_specs

        _merge_manifest_specs(registry, discover_manifest_specs(
            dirs=None if manifest_dirs is None else list(manifest_dirs),
            include_bundled=include_bundled_manifests,
            strict=False,
        ), custom_specs)
    registry.update(custom_specs)
    if with_manifests:
        _validate_registry_aliases(registry)
    overrides = _ACTIVE_MODEL_OVERRIDES.get()
    if overrides is None:
        from .profile_models import apply_model_overrides, default_models_path, load_model_overrides

        models_path = default_models_path()
        if models_path is not None and models_path.is_file():
            overrides = load_model_overrides(models_path)
            registry = apply_model_overrides(registry, overrides)
    else:
        from .profile_models import apply_model_overrides

        registry = apply_model_overrides(registry, overrides)
    return registry


def resolve_harness_spec(
    identifier: str,
    *,
    custom: Mapping[str, Any] | None = None,
) -> tuple[HarnessSpec, str | None]:
    if not isinstance(identifier, str) or not identifier.strip():
        raise ValueError(f"Unknown executor: {identifier!r}")
    token = identifier.strip().lower()
    registry = build_registry(custom)
    if token in registry:
        return registry[token], None
    for spec in registry.values():
        if token in spec.aliases:
            return spec, spec.alias_models.get(token)
    raise ValueError(f"Unknown executor: {identifier!r}")


def is_canonical_harness(name: Any, *, custom: Mapping[str, Any] | None = None) -> bool:
    if not isinstance(name, str):
        return False
    return name in build_registry(custom)


def select_opposite_family_critic(
    author_executor: str,
    *,
    custom: Mapping[str, Any] | None = None,
    available_fn: Callable[[str], bool] | None = None,
) -> str:
    author_spec, _ = resolve_harness_spec(author_executor, custom=custom)
    registry = build_registry(custom)
    candidates = list(author_spec.preferred_critics) + [
        name for name in registry if name not in author_spec.preferred_critics
    ]
    opposite = [
        name for name in candidates
        if name in registry
        and registry[name].family != author_spec.family
        and (name in BUILTIN_HARNESS_SPECS or bool(registry[name].critic_argv_template))
    ]
    if not opposite:
        raise ValueError(f"No opposite-family critic registered for {author_executor!r} (family={author_spec.family!r})")
    if available_fn is not None:
        for cand in opposite:
            if available_fn(registry[cand].executable):
                return cand
    return opposite[0]


def resolve_profile_model(
    harness: str,
    profile: str,
    *,
    custom: Mapping[str, Any] | None = None,
) -> str:
    """Resolve a portable model profile ('cheap', 'standard', 'frontier') for a harness."""
    normalized = (profile or "").strip().lower()
    if normalized not in VALID_MODEL_PROFILES:
        raise ValueError(f"Unknown model profile: {profile!r} (expected one of {VALID_MODEL_PROFILES})")
    spec, _ = resolve_harness_spec(harness, custom=custom)
    return spec.profile_models.get(normalized) or spec.default_model


def resolve_profile_effort(
    harness: str,
    profile: str,
    *,
    custom: Mapping[str, Any] | None = None,
) -> str:
    """Resolve default reasoning effort ('low', 'medium', 'high') for a profile."""
    normalized = (profile or "").strip().lower()
    if normalized not in VALID_MODEL_PROFILES:
        raise ValueError(f"Unknown model profile: {profile!r} (expected one of {VALID_MODEL_PROFILES})")
    spec, _ = resolve_harness_spec(harness, custom=custom)
    fallback = {"cheap": "low", "standard": "medium", "frontier": "high"}[normalized]
    return spec.profile_effort.get(normalized) or fallback


_BUILTIN_MODEL_PREFIXES: dict[str, tuple[str, ...]] = {
    "claude": ("claude-",),
    "codex": ("gpt-", "o1", "o3", "o4", "codex-"),
    "agy": ("gemini-",),
    "gemini": ("gemini-",),
}


def infer_harness_from_model(model: str | None) -> str | None:
    """Infer a harness from a model family, leaving unknown IDs unrestricted."""
    token = (model or "").strip().lower()
    if token.startswith("claude-") or token in {"haiku", "sonnet", "opus"}:
        return "claude"
    if token.startswith(("gpt-", "codex", "o1-", "o3-", "o4-")) or token in {"o1", "o3", "o4"}:
        return "codex"
    if token.startswith("gemini-") or token in {"flash", "flash_lite", "pro", "hydrogen"}:
        return "agy"
    return None


def resolve_model_for_harness(
    harness: str,
    raw_model: str,
    *,
    custom: Mapping[str, Any] | None = None,
) -> str:
    """Resolve profiles and aliases while preserving new explicit model IDs.

    Accepts canonical model IDs, profile names ('cheap'|'standard'|'frontier'), or
    registered harness aliases ('sonnet', 'opus', 'haiku', 'sol', 'astra', 'mini', etc.).
    """
    if not isinstance(raw_model, str) or not raw_model.strip():
        raise ValueError("Model must be a non-empty string")
    token = raw_model.strip()
    low = token.lower()
    spec, _ = resolve_harness_spec(harness, custom=custom)

    if low in VALID_MODEL_PROFILES:
        return spec.profile_models.get(low) or spec.default_model
    if low in spec.alias_models:
        return spec.alias_models[low]

    known_exact = {
        spec.default_model.lower(): spec.default_model,
        **{v.lower(): v for v in spec.profile_models.values()},
        **{v.lower(): v for v in spec.alias_models.values()},
    }
    if low in known_exact:
        return known_exact[low]

    if spec.name in BUILTIN_HARNESS_SPECS and (
        (low.startswith("claude-") and "." in low)
        or re.match(r"^(sonnet|opus|haiku)[-_.]\d", low)
    ):
        raise ValueError(
            f"Invalid model {raw_model!r} for harness {spec.name!r}. "
            "Use versionless Claude aliases or hyphenated IDs such as claude-sonnet-5-5."
        )
    return "auto" if low == "auto" else token


def is_executable_available(executable: str) -> bool:
    return shutil.which(executable) is not None
