"""Ephemeral executor/reviewer override set by `pitloop use`.

The override lives in one small JSON file under the user cache directory. It never
edits models.toml or any playbook, and `load_active_override` still fails open (a
missing or corrupt file means "no override"), while `inspect_active_override` reports the
exact load state so callers can warn instead of silently ignoring a bad file.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

from .harnesses import (
    BUILTIN_HARNESS_SPECS,
    HarnessSpec,
    build_registry,
    infer_harness_from_model,
    model_compatible_with_harness,
    resolve_harness_spec,
)

OVERRIDE_PATH_ENV = "OCX_ACTIVE_OVERRIDE_PATH"
DEFAULT_TTL = "12h"
_TTL_RE = re.compile(r"^(\d+)([mhd])$")
_TTL_UNITS = {"m": "minutes", "h": "hours", "d": "days"}

OVERRIDE_LOAD_STATES = ("none", "valid", "corrupt", "unreadable", "expired")
PROBLEM_LOAD_STATES = frozenset({"corrupt", "unreadable", "expired"})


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


@dataclass(frozen=True)
class OverrideInspection:
    """Result of reading the override file: its load state plus the override when it applies.

    `load_state` is one of OVERRIDE_LOAD_STATES. `status` adds two healthy-but-inapplicable
    details, "out_of_scope" and "excluded", which both carry load_state "none".
    """

    load_state: str
    status: str
    override: ActiveOverride | None = None
    path: Path | None = None
    detail: str = ""

    def problem_text(self) -> str | None:
        """One actionable line for a corrupt, unreadable, or expired file; None otherwise."""
        if self.load_state not in PROBLEM_LOAD_STATES:
            return None
        return _problem_message(self.load_state, self.detail, self.path)

    def status_fields(self) -> dict[str, Any]:
        """Structured fields for CLI and MCP JSON surfaces."""
        fields: dict[str, Any] = {
            "override_status": self.status,
            "override_load_state": self.load_state,
        }
        problem = self.problem_text()
        if problem is not None:
            fields["override_problem"] = problem
        return fields


def _problem_message(load_state: str, detail: str = "", path: Path | str | None = None) -> str:
    """The single-line message for a bad override file (one wording for every surface)."""
    text = f"pitloop: active override file is {load_state}"
    if path is not None:
        text += f" ({path})"
    cleaned = " ".join(str(detail).split())
    if cleaned:
        text += f": {cleaned}"
    return text + "; run `pitloop use --reset` to clear it, or pass --ignore-override to bypass"


def warn_override_problem(
    inspection_or_problem: OverrideInspection | str | None,
    *,
    stream: Any = None,
) -> str | None:
    """Write a problem line to `stream` (default stderr) and return it; None when there is none."""
    if isinstance(inspection_or_problem, OverrideInspection):
        text = inspection_or_problem.problem_text()
    elif isinstance(inspection_or_problem, str):
        text = inspection_or_problem
    else:
        text = None
    if not text or not text.strip():
        return None
    out = stream if stream is not None else sys.stderr
    out.write(text.rstrip("\n") + "\n")
    return text


def inspect_active_override(
    path: Path | None = None,
    *,
    now: datetime | None = None,
    for_path: Path | str | None = None,
    exclude_paths: Sequence[str] = (),
) -> OverrideInspection:
    """Read the override file and report exactly what state it is in.

    "none": no file. "unreadable": the file exists but cannot be read. "corrupt": bad
    UTF-8, bad JSON, a non-object, no executor and no reviewer, or an expires_at that is
    neither absent, null, nor a parseable timestamp string. A healthy file that does not apply to `for_path` is load_state "none" with
    status "out_of_scope" or "excluded". Scope is judged before expiry, so an expired
    override scoped to another repository never nags this one; with no `for_path`
    (status views) an expired file is always reported. Otherwise "expired" or "valid".
    """
    target = default_override_path() if path is None else Path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return OverrideInspection("none", "none", None, target)
    except OSError as error:
        return OverrideInspection("unreadable", "unreadable", None, target, f"{type(error).__name__}: {error}")
    except (ValueError, UnicodeError) as error:
        return OverrideInspection("corrupt", "corrupt", None, target, f"{type(error).__name__}: {error}")
    if not isinstance(data, dict):
        return OverrideInspection("corrupt", "corrupt", None, target, "override file is not a JSON object")
    raw_expires = data.get("expires_at")
    if raw_expires is not None and (not isinstance(raw_expires, str) or not raw_expires.strip()):
        return OverrideInspection(
            "corrupt", "corrupt", None, target, f"invalid expires_at value: {raw_expires!r}",
        )
    expires_raw = _optional_text(raw_expires)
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
        return OverrideInspection("corrupt", "corrupt", None, target, "override names neither an executor nor a reviewer")
    expiry: datetime | None = None
    if expires_raw is not None:
        expiry = _parse_timestamp(expires_raw)
        if expiry is None:
            return OverrideInspection(
                "corrupt", "corrupt", None, target, f"unparseable expires_at {expires_raw!r}",
            )
    if for_path is not None:
        scope_status = _scope_status(override, for_path, exclude_paths)
        if scope_status != "applies":
            return OverrideInspection("none", scope_status, None, target)
    if expiry is not None:
        current = now if now is not None else datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        if expiry <= current:
            return OverrideInspection("expired", "expired", None, target, f"expired at {expires_raw}")
    return OverrideInspection("valid", "valid", override, target)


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
    scope explicitly targets a location inside an excluded root. Fails open; use
    inspect_active_override to learn why no override was returned.
    """
    return inspect_active_override(
        path, now=now, for_path=for_path, exclude_paths=exclude_paths,
    ).override


def _scope_status(override: ActiveOverride, for_path: Path | str, exclude_paths: Sequence[str]) -> str:
    """"applies", "out_of_scope", or "excluded" for an override against `for_path`."""
    try:
        candidate = _resolved(for_path)
        scope = _resolved(override.scope) if override.scope else None
        if scope is not None and not path_within(candidate, scope):
            return "out_of_scope"
        if override.ignore_excludes:
            return "applies"
        for entry in exclude_paths:
            if not str(entry).strip():
                continue
            root = _resolved(entry)
            if not path_within(candidate, root):
                continue
            if scope is not None and path_within(scope, root):
                continue  # the scope explicitly targets a place inside this excluded root
            return "excluded"
    except (OSError, RuntimeError, ValueError):
        return "applies"
    return "applies"


def _applies_to_path(override: ActiveOverride, for_path: Path | str, exclude_paths: Sequence[str]) -> bool:
    return _scope_status(override, for_path, exclude_paths) == "applies"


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
    registry: Mapping[str, HarnessSpec] | None = None,
) -> str | None:
    """Return the override's model for `role` when `harness` is that role's harness.

    With `registry` (an in-memory snapshot) no discovery or filesystem access happens.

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
        _spec, alias_model = resolve_harness_spec(harness, custom=custom, registry=registry)
    except ValueError:
        alias_model = None
    if alias_model:
        return None  # a model-carrying alias such as "sonnet" is an explicit model choice

    def canonical(name: str) -> str:
        try:
            return resolve_harness_spec(name, custom=custom, registry=registry)[0].name
        except ValueError:
            return name.strip().lower()

    return role_model if canonical(harness) == canonical(role_harness) else None


@dataclass(frozen=True)
class RoleOverrideDecision:
    """What one role (executor or reviewer) runs after the override rules are applied."""

    harness: str | None
    model: str | None
    override_applied: bool = False
    enforced: bool = False
    quota_failover_allowed: bool = False
    failover_reason: str | None = None
    override_state: str = "none"
    override_problem: str | None = None
    clear_stored_model: bool = False
    notice: str | None = None


def _canonical_and_alias(name: str, registry: Mapping[str, HarnessSpec]) -> tuple[str, str | None, bool]:
    """Return (canonical harness, alias model, known). An unknown name keeps its lowercase token."""
    try:
        spec, alias_model = resolve_harness_spec(name, registry=registry)
    except ValueError:
        return name.strip().lower(), None, False
    return spec.name, alias_model, True


def _clean_token(value: str | None, *, drop_auto: bool) -> str | None:
    token = (value or "").strip()
    if not token or (drop_auto and token.lower() == "auto"):
        return None
    return token


def resolve_role_override(
    role: str,
    *,
    requested_harness: str | None = None,
    requested_model: str | None = None,
    stored_executor: str | None = None,
    stored_model: str | None = None,
    override: ActiveOverride | None = None,
    override_state: str | None = None,
    override_detail: str = "",
    ignore_override: bool = False,
    failover_reason: str | None = None,
    registry: Mapping[str, HarnessSpec] | None = None,
) -> RoleOverrideDecision:
    """The one pure decision for a role's harness and model. No filesystem access.

    `registry` is the one in-memory harness snapshot every lookup uses; it defaults to the
    built-in harnesses. Callers that need custom, manifest, or bundled harnesses build the
    snapshot once outside this function (build_registry) and pass it in. Nothing here ever
    discovers harnesses or reads a file.

    Frozen invariants (callers must not re-derive any of this):

    1. Inputs. `role` is "executor" or "reviewer" (else ValueError). `override_state`
       defaults to "valid" with an override and "none" without; it must be in
       OVERRIDE_LOAD_STATES (else ValueError). A blank or "auto" harness is unspecified. A
       blank model is unspecified; the model "auto" is kept and counts as compatible with
       every harness and as an unmapped model. `stored_executor` / `stored_model` are used
       for the executor role only (blank or "auto" stored executor, blank stored model, mean unset).
    2. Bad file (corrupt, unreadable, expired). Never a silent fallback: unless
       `ignore_override`, `override_problem` and `notice` carry one actionable message that
       names the state, the detail, and `pitloop use --reset`. With `ignore_override` both are
       None. The role then resolves exactly as in rule 3, with override_applied and enforced False.
    3. No override governing this role (ignored, state not "valid", no override, or the
       override sets only the other role). Resolution matches v1.6.0: an explicit harness is
       canonicalised (an unknown token is kept so launch fails loudly), its alias model is
       used when no model is given; a model alone infers its harness, and an unmapped model
       keeps the stored executor; nothing given keeps the stored executor and model.
       `clear_stored_model` is True when the executor moves off the stored executor that has
       a stored model; when the harness stays the same the stored model fills an empty model.
    4. An override governs the role. The harness is always the override's harness.
       - Executor, failover_reason "quota_exceeded", and an explicit different harness: the
         failover door opens (quota_failover_allowed True, override_applied False,
         enforced False) and the replacement harness runs. No other reason, and never the
         reviewer, opens it.
       - Other explicit conflict (a different harness, or a model that
         model_compatible_with_harness rejects on the override harness): enforced True, the
         override model runs, and the notice says the explicit choice was ignored (and that
         a non-quota failover_reason does not lift the override).
       - Compatible explicit request (same harness, a compatible model, or a model-carrying
         alias): override_applied True, enforced False, notice None; the requested model
         wins, then the alias model, then the override model, then a compatible stored model.
       - Nothing requested: a stored executor or stored model that conflicts with the
         override is overridden (enforced True, with a notice); otherwise the override model
         (else the stored model) runs.
       `clear_stored_model` is True whenever a stored model is dropped because it does not fit
       the harness that runs.
    """
    if role not in ("executor", "reviewer"):
        raise ValueError(f"role must be 'executor' or 'reviewer', got {role!r}")
    eff_state = override_state if override_state is not None else ("valid" if override is not None else "none")
    if eff_state not in OVERRIDE_LOAD_STATES:
        raise ValueError(f"Unknown override_state {eff_state!r}; expected one of {OVERRIDE_LOAD_STATES}")

    effective_registry: Mapping[str, HarnessSpec] = BUILTIN_HARNESS_SPECS if registry is None else registry

    req_harness = _clean_token(requested_harness, drop_auto=True)
    req_model = _clean_token(requested_model, drop_auto=False)
    is_executor = role == "executor"
    stored_exec = _clean_token(stored_executor, drop_auto=True) if is_executor else None
    stored_mod = _clean_token(stored_model, drop_auto=False) if is_executor else None
    stored_canon = _canonical_and_alias(stored_exec, effective_registry)[0] if stored_exec is not None else None

    role_target = None
    if override is not None:
        role_target = override.executor if is_executor else override.reviewer
    problem_report: str | None = None
    if eff_state in PROBLEM_LOAD_STATES and not ignore_override:
        problem_report = _problem_message(eff_state, override_detail)

    governed = (
        not ignore_override and eff_state == "valid" and override is not None and bool(role_target)
    )

    if not governed:
        harness: str | None
        model: str | None
        clear_stored_model = False
        if req_harness is not None:
            canon, alias_model, known = _canonical_and_alias(req_harness, effective_registry)
            harness = canon if known else req_harness
            model = req_model if req_model is not None else alias_model
            if stored_exec is not None:
                same_harness = harness == stored_canon
                if model is None and same_harness:
                    model = stored_mod
                else:
                    clear_stored_model = (not same_harness) and stored_mod is not None
        elif req_model is not None:
            inferred = infer_harness_from_model(req_model)
            model = req_model
            if inferred is not None:
                harness = inferred
                if stored_exec is not None:
                    clear_stored_model = stored_canon != harness and stored_mod is not None
            else:
                harness = stored_exec
        elif stored_exec is not None:
            harness, model = stored_exec, stored_mod
        else:
            harness, model = None, None
        return RoleOverrideDecision(
            harness=harness, model=model, override_applied=False, enforced=False,
            quota_failover_allowed=False, failover_reason=None, override_state=eff_state,
            override_problem=problem_report, clear_stored_model=clear_stored_model,
            notice=problem_report,
        )

    assert override is not None and role_target is not None
    target_canon = _canonical_and_alias(role_target, effective_registry)[0]
    override_model = override_role_model(override, role, target_canon, registry=effective_registry)
    req_canon = _canonical_and_alias(req_harness, effective_registry)[0] if req_harness is not None else None
    explicit_harness_conflict = req_harness is not None and req_canon != target_canon
    explicit_model_conflict = req_model is not None and not model_compatible_with_harness(
        target_canon, req_model, registry=effective_registry,
    )

    def stored_model_dropped() -> bool:
        return bool(
            is_executor and stored_mod is not None
            and (stored_canon != target_canon
                 or not model_compatible_with_harness(target_canon, stored_mod, registry=effective_registry))
        )

    if is_executor and failover_reason == "quota_exceeded" and explicit_harness_conflict:
        assert req_harness is not None
        rep_canon, rep_alias, rep_known = _canonical_and_alias(req_harness, effective_registry)
        rep_harness = rep_canon if rep_known else req_harness
        rep_model = (
            req_model
            if req_model is not None and model_compatible_with_harness(rep_harness, req_model, registry=effective_registry)
            else rep_alias
        )
        return RoleOverrideDecision(
            harness=rep_harness, model=rep_model, override_applied=False, enforced=False,
            quota_failover_allowed=True, failover_reason="quota_exceeded", override_state="valid",
            override_problem=None,
            clear_stored_model=bool(stored_exec and stored_mod and stored_canon != rep_harness),
            notice=(
                f"pitloop: quota failover: executor override {target_canon} replaced by "
                f"{rep_harness} (failover_reason=quota_exceeded)"
            ),
        )

    if explicit_harness_conflict or explicit_model_conflict:
        shown = f"--{role} {req_harness}" if explicit_harness_conflict else f"--model {req_model}"
        notice = (
            f"pitloop: active override forces {role}={target_canon} "
            f"(ignoring explicit {shown}; pass --ignore-override to bypass)"
        )
        if failover_reason:
            notice += (
                f"; failover_reason={failover_reason} does not lift the override "
                "(only quota_exceeded does)"
            )
        return RoleOverrideDecision(
            harness=target_canon, model=override_model, override_applied=True, enforced=True,
            quota_failover_allowed=False, failover_reason=None, override_state="valid",
            override_problem=None, clear_stored_model=stored_model_dropped(), notice=notice,
        )

    if req_harness is not None or req_model is not None:
        req_alias = _canonical_and_alias(req_harness, effective_registry)[1] if req_harness is not None else None
        eff_model = req_model if req_model is not None else (req_alias if req_alias is not None else override_model)
        if (
            eff_model is None and is_executor and stored_mod is not None
            and stored_canon == target_canon
            and model_compatible_with_harness(target_canon, stored_mod, registry=effective_registry)
        ):
            eff_model = stored_mod
        return RoleOverrideDecision(
            harness=target_canon, model=eff_model, override_applied=True, enforced=False,
            quota_failover_allowed=False, failover_reason=None, override_state="valid",
            override_problem=None, clear_stored_model=stored_model_dropped(), notice=None,
        )

    stored_harness_conflict = bool(stored_exec and stored_canon != target_canon)
    stored_model_conflict = bool(
        stored_mod and not model_compatible_with_harness(target_canon, stored_mod, registry=effective_registry)
    )
    clear_stored = bool(stored_mod and (stored_harness_conflict or stored_model_conflict))
    if stored_harness_conflict or stored_model_conflict:
        eff_model = override_model
        enforced = True
        reason_part = f"stored executor {stored_exec}" if stored_harness_conflict else f"stored model {stored_mod}"
        notice = (
            f"pitloop: active override forces {role}={target_canon} "
            f"(overriding {reason_part}; pass --ignore-override to bypass)"
        )
    else:
        eff_model = override_model if override_model is not None else (stored_mod if is_executor else None)
        enforced = False
        notice = None
    return RoleOverrideDecision(
        harness=target_canon, model=eff_model, override_applied=True, enforced=enforced,
        quota_failover_allowed=False, failover_reason=None, override_state="valid",
        override_problem=None, clear_stored_model=clear_stored, notice=notice,
    )


def _normalize_harness(name: str, registry: Mapping[str, HarnessSpec]) -> tuple[str, str | None]:
    """Return (canonical harness, alias model) for a harness name or alias."""
    try:
        spec, alias_model = resolve_harness_spec(name, registry=registry)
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
    is inferred. `--executor` and `--reviewer` split the roles. This boundary function builds
    the harness registry from `custom_harnesses` once and uses that snapshot for every lookup.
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

    # One registry build for the whole call; a model-only request never needs one.
    registry: Mapping[str, HarnessSpec] = (
        build_registry(custom_harnesses)
        if (target is not None or executor is not None or reviewer is not None)
        else {}
    )

    eff_exec: str | None = None
    eff_rev: str | None = None
    exec_model: str | None = None
    rev_model: str | None = None

    if target is not None:
        if target in registry:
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
            eff_exec, alias_model = _normalize_harness(executor, registry)
            exec_model = base_model if (
                base_model is not None
                and model_compatible_with_harness(eff_exec, base_model, registry=registry)
            ) else alias_model
        if reviewer is not None:
            eff_rev, alias_model = _normalize_harness(reviewer, registry)
            rev_model = base_model if (
                base_model is not None
                and model_compatible_with_harness(eff_rev, base_model, registry=registry)
            ) else alias_model
        return ActiveOverride(
            executor=eff_exec, executor_model=exec_model,
            reviewer=eff_rev, reviewer_model=rev_model,
            allow_same_family=bool(eff_exec and eff_rev and eff_exec == eff_rev),
            **meta,
        )

    if executor is not None:
        eff_exec, exec_alias = _normalize_harness(executor, registry)
        exec_model = exec_alias
    if reviewer is not None:
        eff_rev, rev_alias = _normalize_harness(reviewer, registry)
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
            if eff_exec is not None and model_compatible_with_harness(eff_exec, model, registry=registry):
                exec_model = model
            if eff_rev is not None and model_compatible_with_harness(eff_rev, model, registry=registry):
                rev_model = model
    return ActiveOverride(
        executor=eff_exec, executor_model=exec_model,
        reviewer=eff_rev, reviewer_model=rev_model,
        allow_same_family=bool(eff_exec and eff_rev and eff_exec == eff_rev),
        **meta,
    )
