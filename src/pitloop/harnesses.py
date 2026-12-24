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
    # The vendor whose models this harness runs when no model name says otherwise ("" = not pinned).
    # 'family' names the CLI program lineage; 'model_provider' names the model vendor.
    model_provider: str = ""
    # Where inference runs when it is not the vendor's own API (e.g. "local" for Ollama).
    provider_host: str = ""


# Model vendors a provider check can name. "local" is a host, never a model origin.
MODEL_PROVIDERS = ("anthropic", "openai", "google", "deepseek", "mistral", "qwen", "local", "unknown")
PROVIDER_HOSTS = ("local",)
# Bundled manifests join the enabled registry only through an explicit opt-in:
# "harnesses": {"aider": {"bundled": true}} in config.json.
_BUNDLED_OPT_IN_KEY = "bundled"
_BUNDLED_OVERRIDE_KEYS = frozenset({"default_model", "model_provider", "provider_host", "preferred_critics"})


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
        model_provider="anthropic",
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
        model_provider="openai",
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
        model_provider="google",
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
        model_provider="google",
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
        if _BUNDLED_OPT_IN_KEY in cfg:
            specs[name] = _bundled_opt_in_spec(name, cfg)
            for al in specs[name].aliases:
                if al in reserved_builtin or al in seen_custom:
                    raise ValueError(f"Custom harness {name!r} alias {al!r} collides with another harness")
                seen_custom.add(al)
            continue
        allowed_keys = {
            "family", "executable", "default_model", "herdr_kind", "aliases",
            "profile_models", "profile_effort",
            "auth_env_vars", "optional_auth_env_vars", "preferred_critics",
            "argv_template", "restricted_argv_template", "critic_argv_template",
            "model_provider", "provider_host",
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
            model_provider=validate_model_provider(cfg.get("model_provider", ""), f"harnesses.{name}.model_provider"),
            provider_host=validate_provider_host(cfg.get("provider_host", ""), f"harnesses.{name}.provider_host"),
        )
    return specs


def validate_model_provider(value: Any, label: str) -> str:
    """Return a normalized model_provider ("" when unset); reject anything outside MODEL_PROVIDERS."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or value.strip().lower() not in MODEL_PROVIDERS:
        raise ValueError(f"{label} must be one of {MODEL_PROVIDERS}")
    return value.strip().lower()


def validate_provider_host(value: Any, label: str) -> str:
    """Return a normalized provider_host ("" when unset); only known hosts are accepted."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or value.strip().lower() not in PROVIDER_HOSTS:
        raise ValueError(f"{label} must be one of {PROVIDER_HOSTS}")
    return value.strip().lower()


def _bundled_opt_in_spec(name: str, cfg: Mapping[str, Any]) -> HarnessSpec:
    """Resolve harnesses.<name> = {"bundled": true, ...} to the bundled manifest spec.

    Only a few safe keys may override the manifest; anything else is rejected so the
    opt-in cannot silently redefine the harness.
    """
    if cfg.get(_BUNDLED_OPT_IN_KEY) is not True:
        raise ValueError(f"harnesses.{name}.{_BUNDLED_OPT_IN_KEY} must be true")
    unknown = set(cfg.keys()) - {_BUNDLED_OPT_IN_KEY} - _BUNDLED_OVERRIDE_KEYS
    if unknown:
        raise ValueError(f"Unknown harnesses.{name} setting for a bundled opt-in: {sorted(unknown)[0]}")
    from .harness_manifests import bundled_manifests_dir, load_harness_manifests

    bundled = load_harness_manifests(bundled_manifests_dir(), strict=False)
    if name not in bundled:
        raise ValueError(
            f"harnesses.{name} opts into a bundled manifest, but none is named {name!r} "
            f"(bundled: {sorted(bundled)})"
        )
    spec = bundled[name]
    changes: dict[str, Any] = {}
    if "default_model" in cfg:
        value = cfg["default_model"]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"harnesses.{name}.default_model must be a non-empty string")
        changes["default_model"] = value.strip()
    if "model_provider" in cfg:
        changes["model_provider"] = validate_model_provider(cfg["model_provider"], f"harnesses.{name}.model_provider")
    if "provider_host" in cfg:
        changes["provider_host"] = validate_provider_host(cfg["provider_host"], f"harnesses.{name}.provider_host")
    if "preferred_critics" in cfg:
        raw = cfg["preferred_critics"]
        if not isinstance(raw, (list, tuple)) or any(not isinstance(x, str) or not x.strip() for x in raw):
            raise ValueError(f"harnesses.{name}.preferred_critics must be a list of non-empty strings")
        changes["preferred_critics"] = tuple(x.strip() for x in raw)
    return replace(spec, **changes) if changes else spec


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
    # One registry everywhere: manifests in the default directories (user, active profile,
    # $PITLOOP_HARNESS_DIR) are always part of it, so discovery, MCP validation, routing,
    # and launch resolve the same names. Bundled manifests join only when asked for here
    # or opted in through config (harnesses.<name> = {"bundled": true}).
    from .harness_manifests import discover_manifest_specs

    _merge_manifest_specs(registry, discover_manifest_specs(
        dirs=None if manifest_dirs is None else list(manifest_dirs),
        include_bundled=include_bundled_manifests,
        strict=False,
    ), custom_specs)
    registry.update(custom_specs)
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
    registry: Mapping[str, HarnessSpec] | None = None,
) -> tuple[HarnessSpec, str | None]:
    """Resolve a harness name or alias to (spec, alias model).

    With `registry` the lookup uses that in-memory mapping only (no discovery, no
    filesystem access); without it the registry is built from `custom` as before.
    """
    if not isinstance(identifier, str) or not identifier.strip():
        raise ValueError(f"Unknown executor: {identifier!r}")
    token = identifier.strip().lower()
    if registry is None:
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


def resolve_enabled_registry(cfg: Any = None, *, custom: Mapping[str, Any] | None = None) -> dict[str, HarnessSpec]:
    """The one registry discovery, MCP validation, routing, and launch all share.

    Built-ins, manifests in the default directories (user, active profile,
    $PITLOOP_HARNESS_DIR), and the config's custom harnesses and bundled-manifest opt-ins
    (harnesses.<name> = {"bundled": true}). build_registry() assembles exactly this set
    for the same config, so every surface resolves the same names.
    """
    if cfg is not None:
        custom = getattr(cfg, "harnesses", None) or {}
    return build_registry(custom)


def enabled_harness_names(cfg: Any = None, *, custom: Mapping[str, Any] | None = None) -> tuple[str, ...]:
    """Canonical names of every enabled harness, sorted."""
    return tuple(sorted(resolve_enabled_registry(cfg, custom=custom)))


# Model-name prefixes that name the vendor no matter which CLI runs them. Only the model
# segment (after the last "/") counts: "openai/...", "vertex_ai/...", "openrouter/...",
# "bedrock/..." or "ollama/..." name a transport or host, never the model's origin.
_ANTHROPIC_MODEL_RE = re.compile(r"^(claude|sonnet|opus|haiku)(\b|[-_.:0-9]|$)")
_OPENAI_MODEL_RE = re.compile(r"^(gpt|chatgpt|codex|o1|o3|o4)(\b|[-_.:0-9]|$)")
_GOOGLE_MODEL_RE = re.compile(r"^gemini(\b|[-_.:0-9]|$)")
_DEEPSEEK_MODEL_RE = re.compile(r"^deepseek(\b|[-_.:0-9]|$)")
_MISTRAL_MODEL_RE = re.compile(r"^(mistral|ministral|magistral|codestral|devstral|pixtral|voxtral)(\b|[-_.:0-9]|$)")
_QWEN_MODEL_RE = re.compile(r"^(qwen|qwq)(\b|[-_.:0-9]|$)")
def model_provider_from_name(model: str | None) -> str | None:
    """The vendor a model name proves, or None when the name proves nothing.

    Route prefixes are ignored: "openai/my-custom-endpoint" or "vertex_ai/mystery-coder"
    prove nothing about the model's origin and resolve to None (unknown).
    """
    token = (model or "").strip().lower()
    if not token or token == "auto":
        return None
    leaf = token.rsplit("/", 1)[-1]
    if not leaf:
        return None
    for pattern, provider in (
        (_ANTHROPIC_MODEL_RE, "anthropic"),
        (_OPENAI_MODEL_RE, "openai"),
        (_GOOGLE_MODEL_RE, "google"),
        (_DEEPSEEK_MODEL_RE, "deepseek"),
        (_MISTRAL_MODEL_RE, "mistral"),
        (_QWEN_MODEL_RE, "qwen"),
    ):
        if pattern.match(leaf):
            return provider
    return None


MODEL_ROLES = ("worker", "critic")


def template_sends_model(spec: HarnessSpec, *, role: str = "worker", restricted: bool = False) -> bool:
    """Whether the template a launch actually selects binds {model} (see harness_sends_model)."""
    if role not in MODEL_ROLES:
        raise ValueError(f"Unknown model role: {role!r} (expected one of {MODEL_ROLES})")
    if spec.name in BUILTIN_HARNESS_SPECS:
        return True
    if role == "critic":
        template = spec.critic_argv_template
    elif restricted:
        template = spec.restricted_argv_template
    else:
        if not spec.argv_template:
            return True  # without a template the adapter appends --model itself
        template = spec.argv_template
    return any("{model}" in tok for tok in template)


def recorded_worker_model_sent(
    harness: str, model: str | None, *, custom: Mapping[str, Any] | None = None,
) -> bool:
    """Whether a worker model recorded on a task can have been sent to the CLI.

    The run records "auto" whenever the template it selected did not bind {model}, so an
    explicit recorded model was sent by whichever worker template ran: it counts when
    either argv_template or restricted_argv_template binds {model}. An empty model means
    the default of a plain launch, so only the unrestricted template is checked.
    """
    spec, _ = _lookup_spec(harness, custom)
    if spec is None:
        return False
    token = (model or "").strip()
    if token and token.lower() != "auto":
        return template_sends_model(spec, restricted=False) or template_sends_model(spec, restricted=True)
    return template_sends_model(spec, restricted=False)


def harness_sends_model(
    harness: str, *, role: str = "worker", custom: Mapping[str, Any] | None = None, restricted: bool = False,
) -> bool:
    """Whether launching this harness in this role actually passes a model to the CLI.

    Built-in adapters always pass --model. A declarative harness passes one only when the
    template the launch selects (restricted_argv_template for --restricted, argv_template
    otherwise, critic_argv_template for critics) binds {model}; otherwise the CLI runs
    whatever model it is configured with, so a requested model name proves nothing.
    """
    if role not in MODEL_ROLES:
        raise ValueError(f"Unknown model role: {role!r} (expected one of {MODEL_ROLES})")
    spec, _ = _lookup_spec(harness, custom)
    if spec is None:
        return False
    return template_sends_model(spec, role=role, restricted=restricted)


def _lookup_spec(
    harness: str,
    custom: Mapping[str, Any] | None,
    registry: Mapping[str, HarnessSpec] | None = None,
) -> tuple[HarnessSpec | None, str | None]:
    try:
        return resolve_harness_spec(harness, custom=custom, registry=registry)
    except ValueError:
        return None, None


def _canonical_model_name(spec: HarnessSpec | None, alias_model: str | None, model: str) -> str:
    low = model.strip().lower()
    if spec is not None:
        if low in spec.alias_models:
            return spec.alias_models[low]
        if low in VALID_MODEL_PROFILES:
            return spec.profile_models.get(low) or spec.default_model
    return model.strip()


def resolve_model_provider(
    harness: str,
    model: str | None = None,
    *,
    custom: Mapping[str, Any] | None = None,
    role: str | None = None,
    expand_aliases: bool = True,
) -> tuple[str, str]:
    """Return (model_provider, evidence_source) for a harness running a model.

    Order: an explicit model name first (aliases and profiles resolve through the harness),
    then the harness's default model, then the harness's pinned provider metadata. A model
    name that proves no vendor resolves to "unknown": the CLI name never stands in for the
    model vendor, so a multi-provider CLI (aider, goose, opencode) or a local host (ollama)
    never claims independence it cannot show. "auto" means the CLI picked its own model, so
    only pinned metadata can answer. With a role, a model the harness template never sends
    is treated as "auto": an unsent override cannot establish independence.

    An empty model means the harness default, which is sent like an explicit model, so it
    follows the same rule: an unmapped default resolves to "unknown" (never to pinned
    metadata). expand_aliases=False classifies a raw executed model ID as reported after
    the run: request-time aliases and profile names (e.g. "standard", or a user alias that
    remaps "sonnet") are never re-expanded into a different model.
    """
    spec, alias_model = _lookup_spec(harness, custom)
    requested = (model or "").strip()
    if role is not None and spec is not None and not (
        recorded_worker_model_sent(harness, requested, custom=custom) if role == "worker"
        else harness_sends_model(harness, role=role, custom=custom)
    ):
        pinned = (spec.model_provider or "").strip().lower()
        if pinned and pinned not in ("unknown", "local"):
            return pinned, f"harness_metadata:{spec.name}(model_not_sent)"
        return "unknown", f"model_not_sent:{spec.name}"
    if requested and requested.lower() != "auto":
        canonical = _canonical_model_name(spec, alias_model, requested) if expand_aliases else requested
        provider = model_provider_from_name(canonical)
        if provider is not None:
            return provider, f"model_name:{canonical}"
        return "unknown", f"unmapped_model:{canonical}"
    if spec is None:
        return "unknown", f"unregistered_harness:{harness}"
    if not requested:
        default = (alias_model or spec.default_model or "").strip()
        if default and default.lower() != "auto":
            provider = model_provider_from_name(default)
            if provider is not None:
                return provider, f"default_model:{default}"
            if spec.provider_host == "local":
                return "unknown", f"local_host_unmapped_model:{spec.name}"
            return "unknown", f"unmapped_default_model:{default}"
    pinned = (spec.model_provider or "").strip().lower()
    if pinned and pinned not in ("unknown", "local"):
        return pinned, f"harness_metadata:{spec.name}"
    if spec.provider_host == "local" or pinned == "local":
        return "unknown", f"local_host_unmapped_model:{spec.name}"
    return "unknown", f"unpinned_harness:{spec.name}"


def resolve_provider_host(harness: str, *, custom: Mapping[str, Any] | None = None) -> str:
    """Where a harness runs inference: "local" for local hosts, else "vendor" (or "unknown")."""
    spec, _ = _lookup_spec(harness, custom)
    if spec is None:
        return "unknown"
    return spec.provider_host or "vendor"


def provider_independence_problem(
    author_provider: str, reviewer_provider: str, *, author_family: str = "", reviewer_family: str = "",
) -> str | None:
    """Why a reviewer is not provably independent of the author, or None when it is.

    Strict opposite-vendor policy: both providers must be known and different, and the
    two CLI families must differ as well.
    """
    if author_provider == "unknown" or not author_provider:
        return "author model provider is unknown"
    if reviewer_provider == "unknown" or not reviewer_provider:
        return "reviewer model provider is unknown"
    if author_provider == reviewer_provider:
        return f"reviewer model provider {reviewer_provider!r} equals the author's"
    if author_family and reviewer_family and author_family == reviewer_family:
        return f"reviewer harness family {reviewer_family!r} equals the author's"
    return None


def _independent_enough(
    author_spec: HarnessSpec, author_provider: str, cand_spec: HarnessSpec, cand_provider: str, *, strict: bool,
) -> bool:
    if strict:
        return provider_independence_problem(
            author_provider, cand_provider, author_family=author_spec.family, reviewer_family=cand_spec.family,
        ) is None
    if cand_spec.family == author_spec.family:
        return False
    if "unknown" not in (author_provider, cand_provider):
        return author_provider != cand_provider
    # Without provider evidence the non-strict policy keeps the family rule.
    return True


def select_opposite_family_critic(
    author_executor: str,
    *,
    custom: Mapping[str, Any] | None = None,
    available_fn: Callable[[str], bool] | None = None,
    author_model: str | None = None,
    strict: bool = False,
    candidate_model: Callable[[str], str | None] | None = None,
) -> str:
    """Pick a critic whose model provider differs from the author's.

    candidate_model(name) gives the model a candidate critic will actually run (for example
    its resolved standard/frontier profile model); the provider check uses that model, so a
    critic whose default is GPT but whose chosen profile is Sonnet is judged as Anthropic.

    Candidates are compared on resolved model_provider, not only on CLI family: aider
    running sonnet is an Anthropic author, so Claude is refused. Known-opposite providers
    come first. strict=True (opposite-vendor policy) admits only candidates whose provider
    is known and differs, and fails closed when the author's provider is unknown.
    """
    author_spec, _ = resolve_harness_spec(author_executor, custom=custom)
    # The author model is already recorded (what the worker was sent): classify it raw, never
    # re-expanding request aliases or profile names into a different model.
    author_provider, _src = resolve_model_provider(
        author_executor, author_model, custom=custom, role="worker", expand_aliases=False,
    )
    if strict and author_provider == "unknown":
        raise ValueError(
            f"No opposite-provider critic for {author_executor!r}: author model provider is unknown "
            f"(model={author_model or author_spec.default_model!r})"
        )
    registry = build_registry(custom)
    candidates = list(author_spec.preferred_critics) + [
        name for name in registry if name not in author_spec.preferred_critics
    ]
    known: list[str] = []
    unknown: list[str] = []
    for name in dict.fromkeys(candidates):
        if name not in registry or name == author_spec.name:
            continue
        spec = registry[name]
        if not (name in BUILTIN_HARNESS_SPECS or bool(spec.critic_argv_template)):
            continue
        cand_provider, _ = resolve_model_provider(
            name, candidate_model(name) if candidate_model is not None else None, custom=custom, role="critic",
        )
        if not _independent_enough(author_spec, author_provider, spec, cand_provider, strict=strict):
            continue
        (unknown if "unknown" in (author_provider, cand_provider) else known).append(name)
    opposite = known + unknown
    if not opposite:
        raise ValueError(
            f"No opposite-family critic registered for {author_executor!r} "
            f"(family={author_spec.family!r}, provider={author_provider!r})"
        )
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


def _pinned_model_provider(spec: HarnessSpec | None) -> str:
    """The concrete vendor a spec is pinned to, or "" for unpinned, unknown, and local specs."""
    if spec is None or spec.provider_host == "local":
        return ""
    pinned = (spec.model_provider or "").strip().lower()
    return "" if pinned in ("", "unknown", "local") else pinned


def model_compatible_with_harness(
    target: str,
    requested_model: str | None,
    *,
    custom: Mapping[str, Any] | None = None,
    registry: Mapping[str, HarnessSpec] | None = None,
) -> bool:
    """True when `requested_model` may run on harness `target`; False only on proven mismatch.

    With `registry` every lookup uses that in-memory mapping only: no discovery and no
    filesystem access. Without it the registry is built from `custom` at most once.

    Decided from registered spec metadata only (alias_models, profile_models, default_model,
    model_provider, provider_host), VALID_MODEL_PROFILES, and model_provider_from_name().
    No vendor name appears in the comparison. Contract:

    1. A blank model or "auto" is compatible.
    2. An unregistered `target` is compatible: incompatibility cannot be proven, and later
       harness validation rejects the unknown name.
    3. A profile name, an alias key, the default model, or any alias/profile model value of
       `target` is compatible.
    4. A multi-provider, local, or unpinned harness (no model_provider, "unknown", "local",
       or provider_host == "local") accepts any model.
    5. A pinned harness accepts a model only when the model's vendor equals its own. The
       vendor comes from the model name, else from a registered spec that owns the name
       (infer_harness_from_model, or a unique alias key of another pinned spec). A name that
       proves no vendor stays unrestricted, matching resolve_model_for_harness.
    """
    low = (requested_model or "").strip().lower()
    if not low or low == "auto":
        return True
    active_registry = registry
    if active_registry is None:
        try:
            active_registry = build_registry(custom)
        except ValueError:
            return True  # an unusable registry proves nothing; later harness validation reports it
    spec, _alias = _lookup_spec(target, custom, active_registry)
    if spec is None:
        return True
    if (
        low in VALID_MODEL_PROFILES
        or low in spec.alias_models
        or low == spec.default_model.strip().lower()
        or low in {v.strip().lower() for v in spec.alias_models.values()}
        or low in {v.strip().lower() for v in spec.profile_models.values()}
    ):
        return True
    pinned = _pinned_model_provider(spec)
    if not pinned:
        return True
    model_provider = model_provider_from_name(low)
    if model_provider is None:
        inferred = infer_harness_from_model(low)
        if inferred is not None:
            model_provider = _pinned_model_provider(_lookup_spec(inferred, custom, active_registry)[0]) or None
    if model_provider is None:
        owners = {
            _pinned_model_provider(other)
            for other in active_registry.values()
            if other.name != spec.name and low in other.alias_models
        }
        owners.discard("")
        if len(owners) == 1:
            model_provider = next(iter(owners))
    if model_provider is None:
        return True
    return model_provider == pinned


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
