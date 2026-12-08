"""Ephemeral executor/reviewer override set by `pitloop use`.

The override lives in one small JSON file under the user cache directory. It never
edits models.toml or any playbook, and every reader fails open: a missing or corrupt
file means "no override".
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from .harnesses import infer_harness_from_model, is_canonical_harness, resolve_harness_spec

OVERRIDE_PATH_ENV = "OCX_ACTIVE_OVERRIDE_PATH"
DEFAULT_TTL = "12h"
_TTL_RE = re.compile(r"^(\d+)([mhd])$")
_TTL_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def parse_ttl(text: str | None) -> timedelta | None:
    """Parse a TTL such as 30m, 12h, or 2d. "0" and "never" mean no expiry."""
    token = (DEFAULT_TTL if text is None else str(text)).strip().lower()
    if token in ("0", "never", "none", "off"):
        return None
    match = _TTL_RE.match(token)
    if match is None:
        raise ValueError(f"Invalid --ttl {text!r}: use Nm, Nh, Nd, or 0/never for no expiry.")
    amount = int(match.group(1))
    if amount == 0:
        return None
    return timedelta(**{_TTL_UNITS[match.group(2)]: amount})


def _parse_timestamp(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _resolved(path: str | os.PathLike[str]) -> Path:
    return Path(os.path.expanduser(str(path))).resolve()


def path_within(path: Path, root: Path) -> bool:
    """True when path equals root or sits below it (after resolving both)."""
    return path == root or root in path.parents


def default_override_path() -> Path:
    """Return the override file path, honoring OCX_ACTIVE_OVERRIDE_PATH."""
    configured = os.environ.get(OVERRIDE_PATH_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    from .workspace_profiles import get_active_workspace_profile

    profile = get_active_workspace_profile()
    if profile is not None:
        return profile.override_path
    return Path.home() / ".cache" / "ocx" / "active-override.json"


@dataclass(frozen=True)
class ActiveOverride:
    executor: str | None = None
    executor_model: str | None = None
    reviewer: str | None = None
    reviewer_model: str | None = None
    allow_same_family: bool = False
    updated_at: str = ""
    expires_at: str | None = None
    scope: str | None = None
    ignore_excludes: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def summary(self) -> str:
        """One-line human description used by status banners."""
        def part(harness: str | None, model: str | None) -> str:
            if not harness:
                return "default"
            return f"{harness} ({model})" if model else harness

        text = f"executor={part(self.executor, self.executor_model)} reviewer={part(self.reviewer, self.reviewer_model)}"
        if self.allow_same_family:
            text += " same-family-ok"
        if self.scope:
            text += f" scope={self.scope}"
        if self.ignore_excludes:
            text += " all-paths"
        return text

    def expiry_text(self) -> str:
        """Expiry timestamp, or "never"."""
        return self.expires_at or "never"

    def banner(self) -> str:
        return f"{self.summary()} (expires {self.expiry_text()})"


def _optional_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def load_active_override(
    path: Path | None = None,
    *,
    now: datetime | None = None,
    for_path: Path | str | None = None,
    exclude_paths: Sequence[str] = (),
) -> ActiveOverride | None:
    """Return the stored override, or None when missing, expired, unreadable, or not applicable.

    When `for_path` is given, the override only applies inside its scope (if one is set)
    and never inside `exclude_paths` unless it was created with ignore_excludes or its
    scope explicitly targets a location inside an excluded root.
    """
    target = default_override_path() if path is None else Path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    expires_raw = _optional_text(data.get("expires_at"))
    override = ActiveOverride(
        executor=_optional_text(data.get("executor")),
        executor_model=_optional_text(data.get("executor_model")),
        reviewer=_optional_text(data.get("reviewer")),
        reviewer_model=_optional_text(data.get("reviewer_model")),
        allow_same_family=data.get("allow_same_family") is True,
        updated_at=data.get("updated_at") if isinstance(data.get("updated_at"), str) else "",
        expires_at=expires_raw,
        scope=_optional_text(data.get("scope")),
        ignore_excludes=data.get("ignore_excludes") is True,
    )
    if override.executor is None and override.reviewer is None:
        return None
    if expires_raw is not None:
        expiry = _parse_timestamp(expires_raw)
        if expiry is None:
            return None  # unreadable expiry: do not apply a surprise override
        current = now if now is not None else datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        if expiry <= current:
            return None
    if for_path is not None and not _applies_to_path(override, for_path, exclude_paths):
        return None
    return override


def _applies_to_path(override: ActiveOverride, for_path: Path | str, exclude_paths: Sequence[str]) -> bool:
    try:
        candidate = _resolved(for_path)
        scope = _resolved(override.scope) if override.scope else None
        if scope is not None and not path_within(candidate, scope):
            return False
        if override.ignore_excludes:
            return True
        for entry in exclude_paths:
            if not str(entry).strip():
                continue
            root = _resolved(entry)
            if not path_within(candidate, root):
                continue
            if scope is not None and path_within(scope, root):
                continue  # the scope explicitly targets a place inside this excluded root
            return False
    except (OSError, RuntimeError, ValueError):
        return True
    return True


def save_active_override(override: ActiveOverride, path: Path | None = None) -> Path:
    """Write the override atomically (temp file, fsync, replace)."""
    target = default_override_path() if path is None else Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = override.to_dict()
    if not payload.get("updated_at"):
        payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent, prefix=".active-override.", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def clear_active_override(path: Path | None = None) -> bool:
    """Remove the override file; return True only when a file was removed."""
    target = default_override_path() if path is None else Path(path)
    try:
        target.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        return False
    return True


def override_role_model(
    override: ActiveOverride | None,
    role: str,
    harness: str | None,
    *,
    custom: Mapping[str, Any] | None = None,
) -> str | None:
    """Return the override's model for `role` when `harness` is that role's harness.

    This ties model choice to the chosen harness, not to how the harness was picked,
    so an explicit harness that equals the override harness still gets the override model.
    """
    if override is None or role not in ("executor", "reviewer") or not harness:
        return None
    role_harness = override.executor if role == "executor" else override.reviewer
    role_model = override.executor_model if role == "executor" else override.reviewer_model
    if not role_harness or not role_model:
        return None
    try:
        _spec, alias_model = resolve_harness_spec(harness, custom=custom)
    except ValueError:
        alias_model = None
    if alias_model:
        return None  # a model-carrying alias such as "sonnet" is an explicit model choice

    def canonical(name: str) -> str:
        try:
            return resolve_harness_spec(name, custom=custom)[0].name
        except ValueError:
            return name.strip().lower()

    return role_model if canonical(harness) == canonical(role_harness) else None


def _normalize_harness(name: str, custom: Mapping[str, Any] | None) -> tuple[str, str | None]:
    """Return (canonical harness, alias model) for a harness name or alias."""
    try:
        spec, alias_model = resolve_harness_spec(name, custom=custom)
    except ValueError as error:
        raise ValueError(f"Unknown harness: {name!r}") from error
    return spec.name, alias_model


def build_override_from_args(
    target: str | None = None,
    *,
    executor: str | None = None,
    reviewer: str | None = None,
    model: str | None = None,
    custom_harnesses: Mapping[str, Any] | None = None,
    ttl: str | None = DEFAULT_TTL,
    scope: str | os.PathLike[str] | None = None,
    ignore_excludes: bool = False,
    now: datetime | None = None,
) -> ActiveOverride:
    """Build an override from `pitloop use` arguments.

    `target` is either a harness name (both roles use it) or a model ID whose harness
    is inferred. `--executor` and `--reviewer` split the roles.
    """
    created = now if now is not None else datetime.now(timezone.utc)
    lifetime = parse_ttl(ttl)
    meta: dict[str, Any] = {
        "updated_at": created.isoformat(),
        "expires_at": (created + lifetime).isoformat() if lifetime is not None else None,
        "scope": str(_resolved(scope)) if scope is not None and str(scope).strip() else None,
        "ignore_excludes": bool(ignore_excludes),
    }
    target = _optional_text(target)
    executor = _optional_text(executor)
    reviewer = _optional_text(reviewer)
    model = _optional_text(model)
    if target is None and executor is None and reviewer is None and model is None:
        raise ValueError("Nothing to set: give a harness or model, or --executor / --reviewer / --model.")

    eff_exec: str | None = None
    eff_rev: str | None = None
    exec_model: str | None = None
    rev_model: str | None = None

    if target is not None:
        if is_canonical_harness(target, custom=custom_harnesses):
            base_harness: str | None = target
            base_model = model
        else:
            base_harness = infer_harness_from_model(target)
            base_model = target
            if base_harness is None and executor is None and reviewer is None:
                raise ValueError(
                    f"Cannot infer a harness from {target!r}; pass --executor and/or --reviewer."
                )
        if base_harness is not None:
            eff_exec = eff_rev = base_harness
            exec_model = rev_model = base_model
        if executor is not None:
            eff_exec, alias_model = _normalize_harness(executor, custom_harnesses)
            exec_model = base_model if (base_harness in (None, eff_exec)) else alias_model
        if reviewer is not None:
            eff_rev, alias_model = _normalize_harness(reviewer, custom_harnesses)
            rev_model = base_model if (base_harness in (None, eff_rev)) else alias_model
        return ActiveOverride(
            executor=eff_exec, executor_model=exec_model,
            reviewer=eff_rev, reviewer_model=rev_model,
            allow_same_family=bool(eff_exec and eff_rev and eff_exec == eff_rev),
            **meta,
        )

    if executor is not None:
        eff_exec, exec_alias = _normalize_harness(executor, custom_harnesses)
        exec_model = exec_alias
    if reviewer is not None:
        eff_rev, rev_alias = _normalize_harness(reviewer, custom_harnesses)
        rev_model = rev_alias
    if model is not None:
        inferred = infer_harness_from_model(model)
        if eff_exec is None and eff_rev is None:
            if inferred is None:
                raise ValueError(
                    f"Cannot infer a harness from model {model!r}; pass --executor and/or --reviewer."
                )
            eff_exec = eff_rev = inferred
            exec_model = rev_model = model
        else:
            if eff_exec is not None and inferred in (None, eff_exec):
                exec_model = model
            if eff_rev is not None and inferred in (None, eff_rev):
                rev_model = model
    return ActiveOverride(
        executor=eff_exec, executor_model=exec_model,
        reviewer=eff_rev, reviewer_model=rev_model,
        allow_same_family=bool(eff_exec and eff_rev and eff_exec == eff_rev),
        **meta,
    )
