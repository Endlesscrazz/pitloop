"""Declarative TOML harness manifests: load, validate, and render argv templates.

A manifest is one `harnesses/<name>.toml` file with a `[harness]` table plus optional
`[profiles]`, `[effort]`, and `[alias_models]` tables. Loading only parses data; it never
runs code or shell commands.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import re
import tomllib
from typing import Any
import warnings

from .harnesses import (
    HARNESS_NAME_RE,
    VALID_EFFORT_LEVELS,
    VALID_MODEL_PROFILES,
    HarnessSpec,
    validate_model_provider,
    validate_provider_host,
)

MANIFEST_DIR_ENV = "PITLOOP_HARNESS_DIR"
PROFILE_ENV = "PITLOOP_PROFILE"

ALLOWED_PLACEHOLDERS = frozenset({"executable", "model", "prompt", "prompt_file", "worktree", "effort"})
_TOP_LEVEL_KEYS = frozenset({"harness", "profiles", "effort", "alias_models"})
_REQUIRED_KEYS = ("name", "family", "executable", "default_model")
_OPTIONAL_KEYS = (
    "herdr_kind", "aliases", "auth_env_vars", "optional_auth_env_vars", "preferred_critics",
    "argv_template", "restricted_argv_template", "critic_argv_template",
    # Optional identity metadata: the model vendor and the inference host (see harnesses.py).
    "model_provider", "provider_host",
)
_HARNESS_KEYS = frozenset(_REQUIRED_KEYS + _OPTIONAL_KEYS)
_TEMPLATE_KEYS = ("argv_template", "restricted_argv_template", "critic_argv_template")

_FAMILY_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")
_EXECUTABLE_RE = re.compile(r"^[A-Za-z0-9_./~+-]+$")
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Only identifier-shaped tokens are placeholders; other braces (e.g. JSON) stay literal.
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_CRITIC_PLACEHOLDERS = ALLOWED_PLACEHOLDERS - {"prompt_file"}


class HarnessManifestError(ValueError):
    """Raised when a harness manifest is malformed or unsafe."""


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def _err(label: str, message: str) -> HarnessManifestError:
    return HarnessManifestError(f"{label}: {message}")


def _require_table(value: Any, label: str, what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _err(label, f"{what} must be a table")
    return value


def _require_str(value: Any, label: str, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _err(label, f"{key} must be a non-empty string")
    return value.strip()


def _str_list(value: Any, label: str, key: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
        raise _err(label, f"{key} must be a list of non-empty strings")
    return [x.strip() for x in value]


def _validate_template(value: Any, label: str, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
        raise _err(label, f"{key} must be a list of strings")
    # Adapters prepend the executable themselves, so templates are argument-only.
    if value and value[0] == "{executable}":
        value = value[1:]
    allowed = _CRITIC_PLACEHOLDERS if key == "critic_argv_template" else ALLOWED_PLACEHOLDERS
    for item in value:
        for match in _PLACEHOLDER_RE.finditer(item):
            name = match.group(1)
            if name == "prompt_file" and name not in allowed:
                raise _err(label, f"{key} cannot use {{prompt_file}}: critics are not given a prompt file")
            if name not in allowed:
                raise _err(label, f"{key} has unknown placeholder {{{name}}}")
    return tuple(value)


def _validate_manifest(raw: Any, label: str) -> HarnessSpec:
    root = _require_table(raw, label, "manifest")
    unknown_top = sorted(set(root) - _TOP_LEVEL_KEYS)
    if unknown_top:
        raise _err(label, f"unknown top-level section {unknown_top[0]!r}")
    if "harness" not in root:
        raise _err(label, "missing [harness] table")
    cfg = _require_table(root["harness"], label, "[harness]")
    unknown = sorted(set(cfg) - _HARNESS_KEYS)
    if unknown:
        raise _err(label, f"unknown [harness] key {unknown[0]!r}")
    for key in _REQUIRED_KEYS:
        if key not in cfg:
            raise _err(label, f"missing required [harness] key {key!r}")

    name = cfg["name"]
    if not isinstance(name, str) or not HARNESS_NAME_RE.match(name):
        raise _err(label, f"invalid harness name {name!r}")
    family = _require_str(cfg["family"], label, "family")
    if not _FAMILY_RE.match(family):
        raise _err(label, f"family {family!r} must be lowercase (letters, digits, '_', '-', '.')")
    executable = _require_str(cfg["executable"], label, "executable")
    if not _EXECUTABLE_RE.match(executable):
        raise _err(label, f"executable {executable!r} must not contain whitespace or shell metacharacters")
    default_model = _require_str(cfg["default_model"], label, "default_model")
    herdr_kind = _require_str(cfg["herdr_kind"], label, "herdr_kind") if "herdr_kind" in cfg else name

    aliases = _str_list(cfg.get("aliases", []), label, "aliases")
    seen_aliases: set[str] = set()
    for alias in aliases:
        if alias != alias.lower() or any(c.isspace() for c in alias):
            raise _err(label, f"alias {alias!r} must be lowercase without whitespace")
        if alias == name or alias in seen_aliases:
            raise _err(label, f"alias {alias!r} is duplicated or equals the harness name")
        seen_aliases.add(alias)

    env_lists: dict[str, tuple[str, ...]] = {}
    for key in ("auth_env_vars", "optional_auth_env_vars"):
        items = _str_list(cfg.get(key, []), label, key)
        for item in items:
            if not _ENV_VAR_RE.match(item):
                raise _err(label, f"{key} has invalid env var name {item!r}")
        env_lists[key] = tuple(items)

    critics = _str_list(cfg.get("preferred_critics", []), label, "preferred_critics")
    for critic in critics:
        if not HARNESS_NAME_RE.match(critic):
            raise _err(label, f"preferred_critics has invalid harness name {critic!r}")

    templates = {key: _validate_template(cfg.get(key, []), label, key) for key in _TEMPLATE_KEYS}

    try:
        model_provider = validate_model_provider(cfg.get("model_provider", ""), "model_provider")
        provider_host = validate_provider_host(cfg.get("provider_host", ""), "provider_host")
    except ValueError as exc:
        raise _err(label, str(exc)) from exc
    for key in ("model_provider", "provider_host"):
        if key in cfg and (not isinstance(cfg[key], str) or not cfg[key].strip()):
            raise _err(label, f"{key} must be a non-empty string")

    profile_models: dict[str, str] = {}
    if "profiles" in root:
        table = _require_table(root["profiles"], label, "[profiles]")
        for pkey, pval in table.items():
            if pkey not in VALID_MODEL_PROFILES:
                raise _err(label, f"[profiles] has invalid profile {pkey!r}")
            profile_models[pkey] = _require_str(pval, label, f"profiles.{pkey}")

    profile_effort: dict[str, str] = {}
    if "effort" in root:
        table = _require_table(root["effort"], label, "[effort]")
        for pkey, pval in table.items():
            if pkey not in VALID_MODEL_PROFILES:
                raise _err(label, f"[effort] has invalid profile {pkey!r}")
            if not isinstance(pval, str) or pval not in VALID_EFFORT_LEVELS:
                raise _err(label, f"effort.{pkey} must be one of {VALID_EFFORT_LEVELS}")
            profile_effort[pkey] = pval

    alias_models: dict[str, str] = {}
    if "alias_models" in root:
        table = _require_table(root["alias_models"], label, "[alias_models]")
        for akey, aval in table.items():
            if not isinstance(akey, str) or not akey.strip() or akey != akey.lower():
                raise _err(label, f"[alias_models] key {akey!r} must be a non-empty lowercase string")
            alias_models[akey] = _require_str(aval, label, f"alias_models.{akey}")

    return HarnessSpec(
        name=name,
        family=family,
        executable=executable,
        default_model=default_model,
        herdr_kind=herdr_kind,
        aliases=tuple(aliases),
        alias_models=alias_models,
        profile_models=profile_models,
        profile_effort=profile_effort,
        auth_env_vars=env_lists["auth_env_vars"],
        optional_auth_env_vars=env_lists["optional_auth_env_vars"],
        preferred_critics=tuple(critics),
        argv_template=templates["argv_template"],
        restricted_argv_template=templates["restricted_argv_template"],
        critic_argv_template=templates["critic_argv_template"],
        model_provider=model_provider,
        provider_host=provider_host,
    )


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def load_harness_manifest(path: Path) -> HarnessSpec:
    """Parse and validate one manifest file. Raises HarnessManifestError on any problem."""
    path = Path(path)
    label = path.name
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise _err(label, f"invalid TOML ({exc})") from exc
    except OSError as exc:
        raise _err(label, f"cannot read manifest ({exc})") from exc
    return _validate_manifest(raw, label)


def load_harness_manifests(directory: Path, *, strict: bool = True) -> dict[str, HarnessSpec]:
    """Load every `*.toml` in a directory, sorted by filename.

    strict=True raises on the first invalid file or duplicate harness name.
    strict=False skips invalid files with a warning; on duplicates the later file wins.
    """
    directory = Path(directory)
    specs: dict[str, HarnessSpec] = {}
    origin: dict[str, str] = {}
    if not directory.is_dir():
        if strict:
            raise HarnessManifestError(f"{directory}: manifest directory not found")
        return specs
    for path in sorted(directory.glob("*.toml"), key=lambda p: p.name):
        if not path.is_file():
            continue
        try:
            spec = load_harness_manifest(path)
        except HarnessManifestError as exc:
            if strict:
                raise
            warnings.warn(f"Skipping invalid harness manifest: {exc}", stacklevel=2)
            continue
        if spec.name in specs and strict:
            raise HarnessManifestError(
                f"{path.name}: duplicate harness name {spec.name!r} (already defined in {origin[spec.name]})"
            )
        specs[spec.name] = spec
        origin[spec.name] = path.name
    return specs


def bundled_manifests_dir() -> Path:
    """Locate the bundled starter manifests (`pitloop/harnesses_data`, packaged in the wheel).

    Falls back to a repo-root `harnesses/` directory when the packaged one is missing.
    """
    here = Path(__file__).resolve()
    packaged = here.parent / "harnesses_data"
    if packaged.is_dir():
        return packaged
    repo_root = here.parents[2] / "harnesses"
    return repo_root if repo_root.is_dir() else packaged


def _active_profile_harness_dir() -> Path | None:
    """Harness dir of the active WorkspaceProfile (ContextVar), if one is activated."""
    from .workspace_profiles import get_active_workspace_profile

    profile = get_active_workspace_profile()
    if profile is None:
        return None
    return Path(profile.config_path).parent / "harnesses"


def default_manifest_dirs(
    *,
    extra_dirs: Sequence[Path] = (),
    include_bundled: bool = False,
) -> list[Path]:
    """Return manifest directories ordered lowest to highest precedence (later wins).

    Order: bundled (optional), `~/.config/pitloop/harnesses`, the active profile's
    `harnesses/` (the activated WorkspaceProfile first, else `$PITLOOP_PROFILE`),
    `$PITLOOP_HARNESS_DIR`, then `extra_dirs`.
    """
    dirs: list[Path] = []
    if include_bundled:
        dirs.append(bundled_manifests_dir())
    config_root = Path.home() / ".config" / "pitloop"
    dirs.append(config_root / "harnesses")
    active_dir = _active_profile_harness_dir()
    if active_dir is not None:
        dirs.append(active_dir)
    else:
        profile = os.environ.get(PROFILE_ENV, "").strip()
        if profile and HARNESS_NAME_RE.match(profile):
            dirs.append(config_root / "profiles" / profile / "harnesses")
    env_dir = os.environ.get(MANIFEST_DIR_ENV, "").strip()
    if env_dir:
        dirs.append(Path(env_dir).expanduser())
    dirs.extend(Path(d) for d in extra_dirs)
    return dirs


def discover_manifest_specs(
    *,
    dirs: Sequence[Path] | None = None,
    include_bundled: bool = False,
    strict: bool = False,
) -> dict[str, HarnessSpec]:
    """Load manifests from several directories; later directories override earlier ones.

    `dirs=None` uses `default_manifest_dirs()`. With explicit `dirs`, only those are read
    (plus the bundled directory, at lowest precedence, when `include_bundled`).
    Missing directories are skipped. strict applies to each directory's files.
    """
    if dirs is None:
        ordered = default_manifest_dirs(include_bundled=include_bundled)
    else:
        ordered = ([bundled_manifests_dir()] if include_bundled else []) + [Path(d) for d in dirs]
    merged: dict[str, HarnessSpec] = {}
    for directory in ordered:
        if not directory.is_dir():
            continue
        merged.update(load_harness_manifests(directory, strict=strict))
    return merged


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def render_argv_template(
    template: Sequence[str],
    *,
    executable: str,
    model: str,
    prompt: str,
    worktree: str = "",
    prompt_file: str = "",
    effort: str = "",
    strict_placeholders: bool = True,
) -> list[str]:
    """Substitute placeholders in one pass. Substituted values are never re-expanded.

    Only identifier-shaped tokens such as `{model}` count as placeholders; other braces
    (for example JSON like `{"ok":true}`) are always left untouched. An identifier-shaped
    token that is not a known placeholder raises when `strict_placeholders` is true and is
    left literal when it is false.
    """
    values = {
        "executable": executable,
        "model": model,
        "prompt": prompt,
        "worktree": worktree,
        "prompt_file": prompt_file,
        "effort": effort,
    }

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in values:
            return values[key]
        if strict_placeholders:
            raise HarnessManifestError(f"unknown placeholder {{{key}}} in argv template")
        return match.group(0)

    return [_PLACEHOLDER_RE.sub(_sub, item) for item in template]
