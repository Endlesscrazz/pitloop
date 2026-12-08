"""Ephemeral executor/reviewer override set by `pitloop use`.

The override lives in one small JSON file under the user cache directory. It never
edits models.toml or any playbook, and every reader fails open: a missing or corrupt
file means "no override".
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from .harnesses import infer_harness_from_model, is_canonical_harness, resolve_harness_spec

OVERRIDE_PATH_ENV = "OCX_ACTIVE_OVERRIDE_PATH"


def default_override_path() -> Path:
    """Return the override file path, honoring OCX_ACTIVE_OVERRIDE_PATH."""
    configured = os.environ.get(OVERRIDE_PATH_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".cache" / "ocx" / "active-override.json"


@dataclass(frozen=True)
class ActiveOverride:
    executor: str | None = None
    executor_model: str | None = None
    reviewer: str | None = None
    reviewer_model: str | None = None
    allow_same_family: bool = False
    updated_at: str = ""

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
        return text


def _optional_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def load_active_override(path: Path | None = None) -> ActiveOverride | None:
    """Return the stored override, or None when missing, empty, or unreadable."""
    target = default_override_path() if path is None else Path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    override = ActiveOverride(
        executor=_optional_text(data.get("executor")),
        executor_model=_optional_text(data.get("executor_model")),
        reviewer=_optional_text(data.get("reviewer")),
        reviewer_model=_optional_text(data.get("reviewer_model")),
        allow_same_family=data.get("allow_same_family") is True,
        updated_at=data.get("updated_at") if isinstance(data.get("updated_at"), str) else "",
    )
    if override.executor is None and override.reviewer is None:
        return None
    return override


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
) -> ActiveOverride:
    """Build an override from `pitloop use` arguments.

    `target` is either a harness name (both roles use it) or a model ID whose harness
    is inferred. `--executor` and `--reviewer` split the roles.
    """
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
            updated_at=datetime.now(timezone.utc).isoformat(),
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
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
