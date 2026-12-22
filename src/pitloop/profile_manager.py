"""Adopt-first, dry-run-by-default portable profile manager for OCX."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import tempfile
import tomllib
from typing import Any

from pitloop.topology_presets import (
    render_preset_files, render_starter_profile_toml, render_starter_rollover_hooks, resolve_runtime,
)

FENCE_START = "<!-- managed-by:pitloop:start -->"
FENCE_END = "<!-- managed-by:pitloop:end -->"

PLANNER_GUARDRAILS_HEADING = "## Pitloop planner guardrails"
PLANNER_GUARDRAILS = "\n".join(
    [
        PLANNER_GUARDRAILS_HEADING,
        "- Freeze packet scope at `cut`; send post-cut asks to the backlog or a follow-up packet.",
        "- Use Tier 1 for small, non-risk diffs (<= 2 files, <= 40 lines).",
        "- On review folds, fix the root-cause class, not one counterexample at a time.",
        "- Refresh repo-wide snapshots once on the merged wave, not per executor.",
        '- Use `pitloop accept --reason "<named checks>"` instead of routine Round 3+ `--override` loops.',
    ]
)


def with_planner_guardrails(rules_text: str) -> str:
    """Append the planner anti-loop defaults to managed rules text (idempotent)."""
    if PLANNER_GUARDRAILS_HEADING in rules_text:
        return rules_text
    base = rules_text.rstrip("\n")
    return f"{base}\n\n{PLANNER_GUARDRAILS}\n" if base else f"{PLANNER_GUARDRAILS}\n"

MANIFEST_SCHEMA_VERSION = 1
MANIFEST_REL_PATH = Path(".config") / "ocx" / "profile-ownership.json"
BACKUPS_REL_DIR = Path(".config") / "ocx" / "profile-backups"
MODELS_TARGET_REL_PATH = Path(".config") / "ocx" / "models.toml"

REQUIRED_PROFILE_SECTIONS = ("workspace", "runtime", "hygiene", "adoption")
REQUIRED_ADOPTION_FLAGS = ("manage_claude_md", "manage_agents_md", "manage_gemini_md")
OPTIONAL_TOML_FILES = ("models.toml", "topology.toml", "guardrails.toml", "worktree.toml")
ROLLOVER_HOOKS_REL_PATH = "hooks/claude-rollover-hooks.json"
PORTABLE_TOKENS = ("${HOME}", "${CONFIG_DIR}", "${CACHE_DIR}", "${WORKSPACE_ROOT}")

HARDCODED_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])/(?:Users|home)/[A-Za-z0-9._-]+")
TOKEN_RE = re.compile(r"\$\{(HOME|CONFIG_DIR|CACHE_DIR|WORKSPACE_ROOT)\}")

RULE_TARGETS: tuple[tuple[str, Path], ...] = (
    ("manage_agents_md", Path(".agents") / "AGENTS.md"),
    ("manage_claude_md", Path(".claude") / "CLAUDE.md"),
    ("manage_gemini_md", Path(".gemini") / "GEMINI.md"),
)

SKILL_TARGET_DIRS: tuple[Path, ...] = (
    Path(".agents") / "skills",
    Path(".claude") / "skills",
)


class ProfileError(ValueError):
    """Base error for profile validation, safety, or ownership failures."""


class ProfileValidationError(ProfileError):
    """Raised when a profile directory fails fail-closed validation."""

    def __init__(self, message: str, *, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors = list(errors or [message])


class ProfileSafetyError(ProfileError):
    """Raised when an operation attempts to touch a protected path."""


def _resolve_home(home_dir: Path | str | None) -> Path:
    if home_dir is None:
        return Path.home().resolve()
    return Path(home_dir).expanduser().resolve()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_symlink_target(link_target: str) -> str:
    return _sha256_bytes(f"symlink:{link_target}".encode("utf-8"))


def _current_target_hash(path: Path, entry_type: str) -> tuple[bool, str | None]:
    if not os.path.lexists(path):
        return False, None
    if entry_type == "symlink":
        if not path.is_symlink():
            return True, "non_symlink"
        return True, _sha256_symlink_target(os.readlink(path))
    if path.is_file() and not path.is_symlink():
        return True, _sha256_bytes(path.read_bytes())
    if path.is_symlink():
        return True, _sha256_symlink_target(os.readlink(path))
    return True, "non_file"


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    _atomic_write_bytes(path, encoded)


def _is_under_or_equal(candidate: Path, protected: Path) -> bool:
    try:
        candidate.relative_to(protected)
        return True
    except ValueError:
        return False


def _assert_safe_target_path(target: Path, home: Path) -> None:
    """Enforce hard safety boundaries: never touch .claude/plugins/** or .claude/settings.json."""
    home_resolved = home.resolve()
    target_abs = Path(os.path.abspath(target))
    target_parent_resolved = target_abs.parent.resolve()
    target_via_parent = target_parent_resolved / target_abs.name
    target_fully_resolved = target_abs.resolve()

    protected_paths = (
        home_resolved / ".claude" / "settings.json",
        home_resolved / ".claude" / "plugins",
    )

    for candidate in (target_abs, target_via_parent, target_fully_resolved):
        for protected in protected_paths:
            if _is_under_or_equal(candidate, protected):
                raise ProfileSafetyError(
                    f"Refusing to touch protected path: {target} (protected boundary: {protected})"
                )


def expand_path_tokens(
    text: str,
    *,
    home_dir: Path | str,
    config_dir: Path | str | None = None,
    cache_dir: Path | str | None = None,
    workspace_root: Path | str | None = None,
) -> str:
    """Deterministically expand portable path tokens against target home_dir."""
    home = _resolve_home(home_dir)
    cfg = Path(config_dir).resolve() if config_dir is not None else home / ".config"
    cache = Path(cache_dir).resolve() if cache_dir is not None else home / ".cache"

    base_map = {
        "HOME": str(home),
        "CONFIG_DIR": str(cfg),
        "CACHE_DIR": str(cache),
    }

    if workspace_root is None:
        resolved_workspace = str(home / "workspace")
    else:
        raw_ws = str(workspace_root)
        resolved_workspace = TOKEN_RE.sub(
            lambda m: base_map.get(m.group(1), m.group(0)),
            raw_ws,
        )

    mapping = {
        **base_map,
        "WORKSPACE_ROOT": resolved_workspace,
    }
    return TOKEN_RE.sub(lambda match: mapping[match.group(1)], text)


def _symlink_or_escaping_component(profile_path: Path, rel: str) -> str | None:
    """Return a description of the first symlinked/escaping component of profile_path/rel."""
    root = profile_path.resolve()
    current = profile_path
    for part in Path(rel).parts:
        current = current / part
        if current.is_symlink():
            return f"symlinked path component {current}"
    target = profile_path / rel
    if not target.resolve().is_relative_to(root):
        return f"path {target} resolves outside the profile directory"
    return None


def _find_hardcoded_home_paths(profile_path: Path) -> list[str]:
    findings: list[str] = []
    for root, dirs, files in os.walk(profile_path):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        for filename in sorted(files):
            file_path = Path(root) / filename
            try:
                content = file_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            rel = file_path.relative_to(profile_path)
            for lineno, line in enumerate(content.splitlines(), start=1):
                for match in HARDCODED_HOME_PATH_RE.finditer(line):
                    findings.append(
                        f"Hardcoded host path {match.group(0)!r} in {rel}:{lineno} "
                        f"(use portable tokens such as ${{HOME}} or ${{WORKSPACE_ROOT}})"
                    )
    return findings


def _load_toml_file(path: Path, rel_label: str, errors: list[str]) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(f"Cannot read {rel_label}: {exc}")
        return None
    try:
        parsed = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        errors.append(f"Invalid TOML in {rel_label}: {exc}")
        return None
    if not isinstance(parsed, dict):
        errors.append(f"Expected TOML table in {rel_label}")
        return None
    return parsed


def validate_profile_dir(
    profile_dir: Path | str,
    *,
    home_dir: Path | str | None = None,
    _starter_profile: str | None = None,
) -> dict[str, Any]:
    """Validate a portable profile directory fail-closed without writing to disk."""
    profile_path = Path(profile_dir).expanduser().resolve()
    home = _resolve_home(home_dir)
    errors: list[str] = []
    warnings: list[str] = []

    next_step = f"Run: pitloop profile init {shlex.quote(str(profile_path))} --preset solo --apply"
    if (profile_path.exists() and not profile_path.is_dir()) or (
        not profile_path.exists() and _starter_profile is None
    ):
        errors.append(f"Profile directory does not exist: {profile_path}. {next_step}")
        return {
            "valid": False,
            "profile_dir": str(profile_path),
            "errors": errors,
            "warnings": warnings,
            "adoption": {},
            "workspace_root": str(home / "workspace"),
            "optional_configs": [],
            "contexts": [],
            "has_models_toml": False,
            "has_rules_global_md": False,
            "skills": [],
        }

    # 1. Portable path check across all UTF-8 files in profile_dir.
    errors.extend(_find_hardcoded_home_paths(profile_path))

    # 2. Required profile.toml.
    profile_toml_path = profile_path / "profile.toml"
    adoption: dict[str, bool] = {}
    workspace_root_raw: str | None = None
    if _starter_profile is not None:
        profile_data = tomllib.loads(_starter_profile)
    elif not profile_toml_path.is_file():
        errors.append(f"Missing required profile.toml. {next_step}")
        profile_data: dict[str, Any] | None = None
    else:
        profile_data = _load_toml_file(profile_toml_path, "profile.toml", errors)

    if profile_data is not None:
        for section in REQUIRED_PROFILE_SECTIONS:
            value = profile_data.get(section)
            if not isinstance(value, dict):
                errors.append(f"profile.toml missing required table [{section}]")
        workspace_tbl = profile_data.get("workspace")
        if isinstance(workspace_tbl, dict):
            raw_root = workspace_tbl.get("root", workspace_tbl.get("workspace_root"))
            if raw_root is not None:
                if not isinstance(raw_root, str) or not raw_root.strip():
                    errors.append("profile.toml [workspace].root must be a non-empty string")
                else:
                    workspace_root_raw = raw_root.strip()
        adoption_tbl = profile_data.get("adoption")
        if isinstance(adoption_tbl, dict):
            for flag in REQUIRED_ADOPTION_FLAGS:
                val = adoption_tbl.get(flag)
                if type(val) is not bool:
                    errors.append(f"profile.toml [adoption].{flag} must be a boolean")
                else:
                    adoption[flag] = val

    resolved_workspace_root = expand_path_tokens(
        workspace_root_raw or "${HOME}/workspace",
        home_dir=home,
    )

    # 3. Optional top-level TOML files.
    optional_configs: list[str] = []
    for filename in OPTIONAL_TOML_FILES:
        opt_path = profile_path / filename
        if opt_path.exists():
            if not opt_path.is_file():
                errors.append(f"{filename} must be a regular file")
            else:
                parsed = _load_toml_file(opt_path, filename, errors)
                if parsed is not None:
                    optional_configs.append(filename)

    # 3b. Optional hooks/claude-rollover-hooks.json (syntax only; hardcoded paths checked above).
    hooks_path = profile_path / ROLLOVER_HOOKS_REL_PATH
    hooks_escape = _symlink_or_escaping_component(profile_path, ROLLOVER_HOOKS_REL_PATH)
    if hooks_escape is not None:
        errors.append(f"{ROLLOVER_HOOKS_REL_PATH}: {hooks_escape}")
    elif hooks_path.exists():
        if not hooks_path.is_file():
            errors.append(f"{ROLLOVER_HOOKS_REL_PATH} must be a regular file")
        else:
            try:
                hooks_data = json.loads(hooks_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                errors.append(f"Invalid JSON in {ROLLOVER_HOOKS_REL_PATH}: {exc}")
            else:
                if not isinstance(hooks_data, dict) or not isinstance(hooks_data.get("hooks"), dict):
                    errors.append(f"{ROLLOVER_HOOKS_REL_PATH} must be an object with a 'hooks' table")

    # 4. Optional contexts/*.toml overlays.
    validated_contexts: list[dict[str, Any]] = []
    contexts_dir = profile_path / "contexts"
    if contexts_dir.exists():
        if not contexts_dir.is_dir():
            errors.append("contexts must be a directory")
        else:
            for ctx_path in sorted(contexts_dir.glob("*.toml")):
                rel_label = f"contexts/{ctx_path.name}"
                ctx_data = _load_toml_file(ctx_path, rel_label, errors)
                if ctx_data is None:
                    continue
                ctx_obj = ctx_data
                if "tree_root" not in ctx_obj and isinstance(ctx_data.get("context"), dict):
                    ctx_obj = ctx_data["context"]
                tree_root = ctx_obj.get("tree_root")
                scope = ctx_obj.get("scope")
                isolated = ctx_obj.get("isolated")
                ctx_ok = True
                if not isinstance(tree_root, str) or not tree_root.strip():
                    errors.append(f"{rel_label} must declare non-empty string 'tree_root'")
                    ctx_ok = False
                elif not any(tok in tree_root for tok in PORTABLE_TOKENS):
                    errors.append(
                        f"{rel_label} 'tree_root' must use a portable path token "
                        f"({', '.join(PORTABLE_TOKENS)})"
                    )
                    ctx_ok = False
                if not isinstance(scope, str) or not scope.strip():
                    errors.append(f"{rel_label} must declare non-empty string 'scope'")
                    ctx_ok = False
                if isolated is not True:
                    errors.append(f"{rel_label} must declare isolated = true")
                    ctx_ok = False
                if ctx_ok:
                    expanded_root = expand_path_tokens(
                        tree_root,
                        home_dir=home,
                        workspace_root=resolved_workspace_root,
                    )
                    validated_contexts.append(
                        {
                            "name": ctx_path.stem,
                            "file": rel_label,
                            "scope": scope.strip(),
                            "isolated": True,
                            "tree_root_token": tree_root,
                            "tree_root_expanded": expanded_root,
                        }
                    )

    # 5. Optional rules/global.md.
    rules_global_path = profile_path / "rules" / "global.md"
    has_rules_global_md = False
    if rules_global_path.exists():
        if not rules_global_path.is_file():
            errors.append("rules/global.md must be a regular file")
        else:
            try:
                rules_global_path.read_text(encoding="utf-8")
                has_rules_global_md = True
            except (OSError, UnicodeDecodeError) as exc:
                errors.append(f"Cannot read rules/global.md: {exc}")

    # 6. Optional skills/<name>/SKILL.md.
    skills: list[str] = []
    skills_dir = profile_path / "skills"
    resolved_profile_root = profile_path.resolve()
    if skills_dir.exists() or skills_dir.is_symlink():
        if skills_dir.is_symlink() or not skills_dir.is_dir():
            errors.append("skills must be a real directory (not a symlink)")
        else:
            for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
                if entry.name.startswith("."):
                    continue
                if entry.is_symlink():
                    errors.append(f"Skill entry skills/{entry.name} must not be a symlink")
                    continue
                if not entry.is_dir():
                    warnings.append(f"Ignoring non-directory entry in skills/: {entry.name}")
                    continue
                if "/" in entry.name or "\\" in entry.name or entry.name in (".", ".."):
                    errors.append(f"Invalid skill directory name: {entry.name!r}")
                    continue
                if not entry.resolve().is_relative_to(resolved_profile_root):
                    errors.append(f"Skill entry skills/{entry.name} escapes profile root")
                    continue
                skill_md = entry / "SKILL.md"
                if not skill_md.is_file():
                    errors.append(f"skills/{entry.name} is missing required SKILL.md")
                    continue
                try:
                    skill_md.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    errors.append(f"Cannot read skills/{entry.name}/SKILL.md: {exc}")
                    continue
                skills.append(entry.name)

    return {
        "valid": len(errors) == 0,
        "profile_dir": str(profile_path),
        "errors": errors,
        "warnings": warnings,
        "adoption": adoption,
        "workspace_root": resolved_workspace_root,
        "optional_configs": optional_configs,
        "contexts": validated_contexts,
        "has_models_toml": "models.toml" in optional_configs,
        "has_rules_global_md": has_rules_global_md,
        "skills": skills,
    }


def render_fenced_block(content: str) -> str:
    """Wrap managed markdown content inside canonical pitloop fence markers."""
    normalized = content.replace("\r\n", "\n").strip("\n")
    if normalized:
        return f"{FENCE_START}\n{normalized}\n{FENCE_END}"
    return f"{FENCE_START}\n{FENCE_END}"


def apply_fenced_block(existing_text: str | None, managed_content: str, *, target_label: str = "") -> str:
    """Insert or replace ONLY the pitloop fenced block, preserving all outside text verbatim."""
    block = render_fenced_block(managed_content)
    if existing_text is None or existing_text == "":
        return block + "\n"

    start_count = existing_text.count(FENCE_START)
    end_count = existing_text.count(FENCE_END)
    if start_count == 0 and end_count == 0:
        if existing_text.endswith("\n\n"):
            sep = ""
        elif existing_text.endswith("\n"):
            sep = "\n"
        else:
            sep = "\n\n"
        return existing_text + sep + block + "\n"

    if start_count != 1 or end_count != 1:
        raise ProfileError(
            f"Malformed managed fence markers in {target_label or 'target file'} "
            f"(found {start_count} start and {end_count} end markers)"
        )

    start_idx = existing_text.index(FENCE_START)
    end_idx = existing_text.index(FENCE_END)
    if end_idx < start_idx:
        raise ProfileError(
            f"Malformed managed fence markers in {target_label or 'target file'} (end before start)"
        )

    return existing_text[:start_idx] + block + existing_text[end_idx + len(FENCE_END) :]


def _load_manifest(manifest_path: Path) -> dict[str, Any] | None:
    if not manifest_path.is_file():
        return None
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProfileError(f"Cannot read ownership manifest {manifest_path}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
        raise ProfileError(f"Invalid ownership manifest structure at {manifest_path}")
    return payload


def _resolve_link_target(link_path: Path) -> Path | None:
    try:
        raw_target = os.readlink(link_path)
    except OSError:
        return None
    target_path = Path(raw_target)
    if not target_path.is_absolute():
        target_path = link_path.parent / target_path
    return target_path.resolve()


def _plan_profile_operations(
    profile_path: Path,
    home: Path,
    validation: dict[str, Any],
    existing_manifest: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    workspace_root = validation["workspace_root"]
    prior_by_path: dict[str, dict[str, Any]] = {}
    if existing_manifest is not None:
        for item in existing_manifest.get("entries", []):
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                prior_by_path[item["path"]] = item

    operations: list[dict[str, Any]] = []

    # 1. Optional models.toml -> <home>/.config/ocx/models.toml
    if validation["has_models_toml"]:
        src_models = profile_path / "models.toml"
        raw_models = src_models.read_text(encoding="utf-8")
        expanded_models = expand_path_tokens(
            raw_models,
            home_dir=home,
            workspace_root=workspace_root,
        )
        try:
            tomllib.loads(expanded_models)
        except tomllib.TOMLDecodeError as exc:
            raise ProfileValidationError(f"Expanded models.toml is invalid TOML: {exc}") from exc
        desired_bytes = expanded_models.encode("utf-8")
        target_models = home / MODELS_TARGET_REL_PATH
        _assert_safe_target_path(target_models, home)
        existed_now = target_models.is_file()
        existing_bytes = target_models.read_bytes() if existed_now else None
        if existed_now and existing_bytes == desired_bytes:
            action = "unchanged"
        elif existed_now:
            action = "update"
        else:
            action = "create"
        operations.append(
            {
                "kind": "models_config",
                "entry_type": "file",
                "path": str(target_models),
                "source": str(src_models),
                "action": action,
                "reason": None,
                "desired_bytes": desired_bytes,
                "existed_now": existed_now,
                "sha256_now": _sha256_bytes(existing_bytes) if existing_bytes is not None else None,
                "sha256_desired": _sha256_bytes(desired_bytes),
            }
        )

    # 2. Fenced rule files from rules/global.md
    if validation["has_rules_global_md"]:
        src_rules = profile_path / "rules" / "global.md"
        raw_rules = src_rules.read_text(encoding="utf-8")
        expanded_rules = expand_path_tokens(
            raw_rules,
            home_dir=home,
            workspace_root=workspace_root,
        )
        expanded_rules = with_planner_guardrails(expanded_rules)
        seen_canonical_rule_targets: set[Path] = set()
        adoption = validation["adoption"]
        for flag, rel_target in RULE_TARGETS:
            if not adoption.get(flag, False):
                continue
            target_rule = home / rel_target
            _assert_safe_target_path(target_rule, home)
            if target_rule.is_symlink():
                resolved_target = target_rule.resolve()
                if resolved_target in seen_canonical_rule_targets:
                    operations.append(
                        {
                            "kind": "rule_file",
                            "entry_type": "file",
                            "path": str(target_rule),
                            "source": str(src_rules),
                            "action": "skip",
                            "reason": "symlink_to_managed_target",
                            "desired_bytes": None,
                            "existed_now": True,
                            "sha256_now": None,
                            "sha256_desired": None,
                        }
                    )
                    continue
            existed_now = target_rule.is_file()
            existing_bytes = target_rule.read_bytes() if existed_now else None
            existing_text = existing_bytes.decode("utf-8") if existing_bytes is not None else None
            desired_text = apply_fenced_block(
                existing_text,
                expanded_rules,
                target_label=str(target_rule),
            )
            desired_bytes = desired_text.encode("utf-8")
            seen_canonical_rule_targets.add(target_rule.resolve())
            if existed_now and existing_bytes == desired_bytes:
                action = "unchanged"
            elif existed_now:
                action = "update"
            else:
                action = "create"
            operations.append(
                {
                    "kind": "rule_file",
                    "entry_type": "file",
                    "path": str(target_rule),
                    "source": str(src_rules),
                    "action": action,
                    "reason": None,
                    "desired_bytes": desired_bytes,
                    "existed_now": existed_now,
                    "sha256_now": _sha256_bytes(existing_bytes) if existing_bytes is not None else None,
                    "sha256_desired": _sha256_bytes(desired_bytes),
                }
            )

    # 3. Portable skill symlinks
    seen_canonical_skill_links: set[Path] = set()
    resolved_profile_root = profile_path.resolve()
    for skill_name in validation["skills"]:
        raw_skill_dir = profile_path / "skills" / skill_name
        if raw_skill_dir.is_symlink():
            raise ProfileSafetyError(f"Refusing symlinked skill source: {raw_skill_dir}")
        src_skill_dir = raw_skill_dir.resolve()
        if not src_skill_dir.is_relative_to(resolved_profile_root):
            raise ProfileSafetyError(f"Skill source escapes profile root: {src_skill_dir}")
        desired_link_target = str(src_skill_dir)
        desired_hash = _sha256_symlink_target(desired_link_target)
        for skill_root_rel in SKILL_TARGET_DIRS:
            target_link = home / skill_root_rel / skill_name
            _assert_safe_target_path(target_link, home)
            canonical_link_slot = target_link.parent.resolve() / skill_name
            if canonical_link_slot in seen_canonical_skill_links:
                operations.append(
                    {
                        "kind": "skill_symlink",
                        "entry_type": "symlink",
                        "path": str(target_link),
                        "source": desired_link_target,
                        "action": "skip",
                        "reason": "symlink_to_managed_target",
                        "desired_link_target": desired_link_target,
                        "existed_now": os.path.lexists(target_link),
                        "sha256_now": None,
                        "sha256_desired": desired_hash,
                    }
                )
                continue
            seen_canonical_skill_links.add(canonical_link_slot)
            target_str = str(target_link)
            prior_entry = prior_by_path.get(target_str)

            if os.path.lexists(target_link):
                if target_link.is_symlink():
                    current_resolved = _resolve_link_target(target_link)
                    current_raw = os.readlink(target_link)
                    if current_resolved == src_skill_dir:
                        if prior_entry is None:
                            operations.append(
                                {
                                    "kind": "skill_symlink",
                                    "entry_type": "symlink",
                                    "path": target_str,
                                    "source": desired_link_target,
                                    "action": "skip",
                                    "reason": "exists_unowned",
                                    "desired_link_target": desired_link_target,
                                    "existed_now": True,
                                    "sha256_now": _sha256_symlink_target(current_raw),
                                    "sha256_desired": desired_hash,
                                }
                            )
                            continue
                        operations.append(
                            {
                                "kind": "skill_symlink",
                                "entry_type": "symlink",
                                "path": target_str,
                                "source": desired_link_target,
                                "action": "unchanged",
                                "reason": None,
                                "desired_link_target": desired_link_target,
                                "existed_now": True,
                                "sha256_now": _sha256_symlink_target(current_raw),
                                "sha256_desired": desired_hash,
                            }
                        )
                        continue
                    if prior_entry is not None and prior_entry.get("existed_before") is False:
                        operations.append(
                            {
                                "kind": "skill_symlink",
                                "entry_type": "symlink",
                                "path": target_str,
                                "source": desired_link_target,
                                "action": "update",
                                "reason": None,
                                "desired_link_target": desired_link_target,
                                "existed_now": True,
                                "sha256_now": _sha256_symlink_target(current_raw),
                                "sha256_desired": desired_hash,
                            }
                        )
                        continue
                operations.append(
                    {
                        "kind": "skill_symlink",
                        "entry_type": "symlink",
                        "path": target_str,
                        "source": desired_link_target,
                        "action": "skip",
                        "reason": "exists_unowned",
                        "desired_link_target": desired_link_target,
                        "existed_now": True,
                        "sha256_now": None,
                        "sha256_desired": desired_hash,
                    }
                )
            else:
                operations.append(
                    {
                        "kind": "skill_symlink",
                        "entry_type": "symlink",
                        "path": target_str,
                        "source": desired_link_target,
                        "action": "create",
                        "reason": None,
                        "desired_link_target": desired_link_target,
                        "existed_now": False,
                        "sha256_now": None,
                        "sha256_desired": desired_hash,
                    }
                )

    return operations


def _public_plan_item(op: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": op["kind"],
        "entry_type": op["entry_type"],
        "path": op["path"],
        "source": op["source"],
        "action": op["action"],
        "reason": op["reason"],
        "existed_before": op["existed_now"],
        "sha256_before": op["sha256_now"],
        "sha256_after": op["sha256_desired"],
    }


def _preset_summary(
    preset: str | None, runtime: str | None, preset_files: dict[str, str]
) -> dict[str, Any]:
    return {"preset": preset, "runtime": runtime, "preset_files": sorted(preset_files)}


def init_profile(
    profile_dir: Path | str,
    *,
    home_dir: Path | str | None = None,
    apply: bool = False,
    preset: str | None = None,
    runtime: str | None = None,
    include_rollover_hooks: bool | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Validate and dry-run (default) or apply a portable profile into home_dir.

    When `preset` is given, starter topology/worktree files (and rollover hook
    templates, by default) are written into the profile source directory on
    apply. Existing profile.toml is preserved unless force is requested.
    """
    home = _resolve_home(home_dir)
    profile_path = Path(profile_dir).expanduser().resolve()
    preset_files: dict[str, str] = {}
    effective_runtime: str | None = None
    if preset is None:
        if runtime is not None:
            raise ProfileError("runtime requires a preset")
        if include_rollover_hooks:
            preset_files[ROLLOVER_HOOKS_REL_PATH] = (
                json.dumps(render_starter_rollover_hooks(), indent=2) + "\n"
            )
    else:
        # Fail closed before touching the filesystem.
        try:
            effective_runtime = resolve_runtime(preset, runtime)
            preset_files = render_preset_files(
                preset,
                runtime=effective_runtime,
                include_rollover_hooks=True if include_rollover_hooks is None else include_rollover_hooks,
            )
        except ValueError as exc:
            raise ProfileError(str(exc)) from exc
        if force or not (profile_path / "profile.toml").exists():
            preset_files["profile.toml"] = render_starter_profile_toml(preset, runtime=effective_runtime)
    if preset_files and profile_path.is_dir():
        for rel in preset_files:
            escape = _symlink_or_escaping_component(profile_path, rel)
            if escape is not None:
                raise ProfileSafetyError(f"Refusing to write preset file {rel}: {escape}")
        for rel, content in preset_files.items():
            existing = profile_path / rel
            if existing.exists() and (not existing.is_file() or (
                not force and existing.read_text(encoding="utf-8") != content
            )):
                raise ProfileError(
                    f"Refusing to overwrite existing {rel} in {profile_path}; use --force to replace it"
                )
    source_actions = [
        {"path": str(profile_path / rel), "file": rel,
         "action": "create" if not (profile_path / rel).exists() else
                   "unchanged" if (profile_path / rel).read_text(encoding="utf-8") == preset_files[rel] else "update",
         "kind": "profile_manifest" if rel == "profile.toml" else "template_only"}
        for rel in sorted(preset_files)
    ]
    validation = validate_profile_dir(
        profile_path, home_dir=home, _starter_profile=preset_files.get("profile.toml"),
    )
    if validation["valid"] and apply and preset_files:
        for rel, content in preset_files.items():
            target = profile_path / rel
            if force or not target.exists():
                _atomic_write_bytes(target, content.encode("utf-8"))
        validation = validate_profile_dir(profile_path, home_dir=home)
    if not validation["valid"]:
        summary = "; ".join(validation["errors"])
        raise ProfileValidationError(
            f"Profile validation failed for {profile_path}: {summary}",
            errors=validation["errors"],
        )

    manifest_path = home / MANIFEST_REL_PATH
    existing_manifest = _load_manifest(manifest_path)
    operations = _plan_profile_operations(profile_path, home, validation, existing_manifest)

    planned_actions = [_public_plan_item(op) for op in operations]
    skipped_actions = [item for item in planned_actions if item["action"] == "skip"]
    delivery_summary = {
        "source_actions": source_actions,
        "template_only": sorted({
            rel for rel in (*validation["optional_configs"], *preset_files)
            if rel not in ("profile.toml", "models.toml")
        } | ({ROLLOVER_HOOKS_REL_PATH} if (profile_path / ROLLOVER_HOOKS_REL_PATH).is_file() else set())),
        "runtime_files": [item for item in planned_actions if item["action"] != "skip"],
    }

    if not apply:
        dry = {
            "applied": False,
            "dry_run": True,
            "profile_source": str(profile_path),
            "home_dir": str(home),
            "manifest_path": str(manifest_path),
            "backup_dir": existing_manifest.get("backup_dir") if existing_manifest else None,
            "validation": validation,
            "planned_actions": planned_actions,
            "applied_actions": [],
            "skipped_actions": skipped_actions,
            **delivery_summary,
        }
        if preset is not None or preset_files:
            dry.update(_preset_summary(preset, effective_runtime, preset_files))
        return dry

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    stamp = now_dt.strftime("%Y%m%dT%H%M%S%fZ")
    session_backup_dir = home / BACKUPS_REL_DIR / stamp
    created_backup_dir = False

    prior_by_path: dict[str, dict[str, Any]] = {}
    if existing_manifest is not None:
        for entry in existing_manifest.get("entries", []):
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                prior_by_path[entry["path"]] = dict(entry)

    new_entries_by_path: dict[str, dict[str, Any]] = dict(prior_by_path)
    applied_actions: list[dict[str, Any]] = []

    for op in operations:
        if op["action"] == "skip":
            continue

        target = Path(op["path"])
        _assert_safe_target_path(target, home)
        prior = prior_by_path.get(op["path"])

        if op["entry_type"] == "file":
            if prior is not None:
                orig_existed = bool(prior["existed_before"])
                orig_backup = prior.get("backup_path")
                orig_sha_before = prior.get("sha256_before")
            else:
                orig_existed = bool(op["existed_now"])
                orig_backup = None
                orig_sha_before = op["sha256_now"]
                if orig_existed:
                    original_bytes = target.read_bytes()
                    orig_sha_before = _sha256_bytes(original_bytes)
                    rel_from_home = target.relative_to(home)
                    backup_dest = session_backup_dir / rel_from_home
                    _atomic_write_bytes(backup_dest, original_bytes)
                    if _sha256_bytes(backup_dest.read_bytes()) != orig_sha_before:
                        raise ProfileError(f"Backup hash verification failed for {target}")
                    orig_backup = str(backup_dest)
                    created_backup_dir = True

            if op["action"] in ("create", "update"):
                _atomic_write_bytes(target, op["desired_bytes"])

            sha_after = _sha256_bytes(target.read_bytes())
            entry = {
                "path": op["path"],
                "kind": op["kind"],
                "entry_type": "file",
                "action": op["action"],
                "existed_before": orig_existed,
                "backup_path": orig_backup,
                "sha256_before": orig_sha_before,
                "sha256_after": sha_after,
            }
            new_entries_by_path[op["path"]] = entry
            applied_actions.append(entry)

        elif op["entry_type"] == "symlink":
            if prior is not None:
                orig_existed = bool(prior["existed_before"])
                orig_backup = prior.get("backup_path")
                orig_sha_before = prior.get("sha256_before")
            else:
                orig_existed = False
                orig_backup = None
                orig_sha_before = None

            if op["action"] == "create":
                target.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(op["desired_link_target"], target)
            elif op["action"] == "update":
                if not target.is_symlink():
                    raise ProfileSafetyError(f"Refusing to replace non-symlink path {target}")
                target.unlink()
                os.symlink(op["desired_link_target"], target)

            actual_link = os.readlink(target)
            sha_after = _sha256_symlink_target(actual_link)
            entry = {
                "path": op["path"],
                "kind": op["kind"],
                "entry_type": "symlink",
                "symlink_target": actual_link,
                "action": op["action"],
                "existed_before": orig_existed,
                "backup_path": orig_backup,
                "sha256_before": orig_sha_before,
                "sha256_after": sha_after,
            }
            new_entries_by_path[op["path"]] = entry
            applied_actions.append(entry)

    effective_backup_dir: str | None
    if created_backup_dir:
        effective_backup_dir = str(session_backup_dir)
    elif existing_manifest is not None:
        effective_backup_dir = existing_manifest.get("backup_dir")
    else:
        effective_backup_dir = None

    manifest_payload = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "profile_source": str(profile_path),
        "home_dir": str(home),
        "applied_at": existing_manifest.get("applied_at", now_iso) if existing_manifest else now_iso,
        "updated_at": now_iso,
        "backup_dir": effective_backup_dir,
        "entries": [new_entries_by_path[k] for k in sorted(new_entries_by_path)],
        "skipped": [
            {"path": s["path"], "kind": s["kind"], "reason": s["reason"]}
            for s in skipped_actions
        ],
    }
    _atomic_write_json(manifest_path, manifest_payload)

    result = {
        "applied": True,
        "dry_run": False,
        "profile_source": str(profile_path),
        "home_dir": str(home),
        "manifest_path": str(manifest_path),
        "backup_dir": effective_backup_dir,
        "validation": validation,
        "planned_actions": planned_actions,
        "applied_actions": applied_actions,
        "skipped_actions": skipped_actions,
        "manifest": manifest_payload,
        **delivery_summary,
    }
    if preset is not None or preset_files:
        result.update(_preset_summary(preset, effective_runtime, preset_files))
    return result


def sync_profile(
    *,
    home_dir: Path | str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Re-run init_profile against the profile source recorded in the ownership manifest."""
    home = _resolve_home(home_dir)
    manifest_path = home / MANIFEST_REL_PATH
    manifest = _load_manifest(manifest_path)
    if manifest is None or not manifest.get("profile_source"):
        raise ProfileError(
            f"No installed profile manifest found at {manifest_path}; "
            "run 'ocx profile init --from <dir> --apply' first"
        )
    return init_profile(manifest["profile_source"], home_dir=home, apply=apply)


def profile_status(*, home_dir: Path | str | None = None) -> dict[str, Any]:
    """Report installed profile source, managed paths, SHA-256 drift, and backup presence."""
    home = _resolve_home(home_dir)
    manifest_path = home / MANIFEST_REL_PATH
    manifest = _load_manifest(manifest_path)
    if manifest is None:
        return {
            "installed": False,
            "home_dir": str(home),
            "manifest_path": str(manifest_path),
            "profile_source": None,
            "applied_at": None,
            "updated_at": None,
            "backup_dir": None,
            "managed_paths": [],
            "skipped_paths": [],
            "drift_detected": False,
            "drifted_paths": [],
            "backups_present": False,
            "backup_count": 0,
            "missing_backups": [],
        }

    managed_paths: list[dict[str, Any]] = []
    drifted_paths: list[str] = []
    missing_backups: list[str] = []
    backup_count = 0

    for entry in manifest.get("entries", []):
        target = Path(entry["path"])
        entry_type = entry.get("entry_type", "file")
        exists, current_sha = _current_target_hash(target, entry_type)
        expected_sha = entry.get("sha256_after")
        if not exists:
            drift_status = "missing"
            drifted_paths.append(entry["path"])
        elif current_sha != expected_sha:
            drift_status = "drifted"
            drifted_paths.append(entry["path"])
        else:
            drift_status = "clean"

        backup_ok: bool | None = None
        if entry.get("existed_before"):
            bpath_str = entry.get("backup_path")
            if bpath_str and Path(bpath_str).is_file():
                actual_backup_sha = _sha256_bytes(Path(bpath_str).read_bytes())
                backup_ok = actual_backup_sha == entry.get("sha256_before")
                if backup_ok:
                    backup_count += 1
                else:
                    missing_backups.append(bpath_str)
            else:
                backup_ok = False
                missing_backups.append(str(bpath_str or entry["path"]))

        managed_paths.append(
            {
                "path": entry["path"],
                "kind": entry.get("kind"),
                "entry_type": entry_type,
                "existed_before": bool(entry.get("existed_before")),
                "sha256_before": entry.get("sha256_before"),
                "sha256_after": expected_sha,
                "current_sha256": current_sha,
                "status": drift_status,
                "backup_path": entry.get("backup_path"),
                "backup_verified": backup_ok,
            }
        )

    needs_backups = any(bool(e.get("existed_before")) for e in manifest.get("entries", []))
    backups_present = (len(missing_backups) == 0) if needs_backups else True

    return {
        "installed": True,
        "home_dir": str(home),
        "manifest_path": str(manifest_path),
        "profile_source": manifest.get("profile_source"),
        "applied_at": manifest.get("applied_at"),
        "updated_at": manifest.get("updated_at"),
        "backup_dir": manifest.get("backup_dir"),
        "managed_paths": managed_paths,
        "skipped_paths": list(manifest.get("skipped", [])),
        "drift_detected": len(drifted_paths) > 0,
        "drifted_paths": drifted_paths,
        "backups_present": backups_present,
        "backup_count": backup_count,
        "missing_backups": missing_backups,
    }


def eject_profile(home_dir: Path | str | None = None) -> dict[str, Any]:
    """Byte-exact rollback: restore pre-existing files from backups and remove profile-created items."""
    home = _resolve_home(home_dir)
    manifest_path = home / MANIFEST_REL_PATH
    manifest = _load_manifest(manifest_path)
    if manifest is None:
        raise ProfileError(f"No installed profile ownership manifest found at {manifest_path}")

    entries = list(manifest.get("entries", []))

    # Pre-flight: verify every safety boundary and every backup hash BEFORE mutating disk.
    verified_backups: dict[str, bytes] = {}
    for entry in entries:
        target = Path(entry["path"])
        _assert_safe_target_path(target, home)
        if entry.get("existed_before"):
            bpath_str = entry.get("backup_path")
            if not bpath_str:
                raise ProfileError(f"Missing backup_path in manifest for pre-existing file {target}")
            bpath = Path(bpath_str)
            if not bpath.is_file():
                raise ProfileError(f"Backup file missing for {target}: {bpath}")
            backup_bytes = bpath.read_bytes()
            actual_sha = _sha256_bytes(backup_bytes)
            expected_sha = entry.get("sha256_before")
            if actual_sha != expected_sha:
                raise ProfileError(
                    f"Backup checksum mismatch for {target}: expected {expected_sha}, got {actual_sha}"
                )
            verified_backups[entry["path"]] = backup_bytes

    restored: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    verified_hashes: dict[str, dict[str, Any]] = {}

    for entry in entries:
        target = Path(entry["path"])
        entry_type = entry.get("entry_type", "file")
        if entry.get("existed_before"):
            original_bytes = verified_backups[entry["path"]]
            _atomic_write_bytes(target, original_bytes)
            post_sha = _sha256_bytes(target.read_bytes())
            expected_sha = entry["sha256_before"]
            if post_sha != expected_sha:
                raise ProfileError(
                    f"Post-restore checksum mismatch for {target}: expected {expected_sha}, got {post_sha}"
                )
            restored.append(
                {
                    "path": entry["path"],
                    "backup_path": entry["backup_path"],
                    "sha256": post_sha,
                }
            )
            verified_hashes[entry["path"]] = {
                "expected_sha256": expected_sha,
                "actual_sha256": post_sha,
                "verified": True,
            }
        else:
            if not os.path.lexists(target):
                skipped.append({"path": entry["path"], "reason": "already_absent"})
                continue
            if entry_type == "symlink":
                if target.is_symlink():
                    target.unlink()
                    removed.append({"path": entry["path"], "entry_type": "symlink"})
                else:
                    skipped.append({"path": entry["path"], "reason": "replaced_with_non_symlink"})
            else:
                if target.is_file() or target.is_symlink():
                    target.unlink()
                    removed.append({"path": entry["path"], "entry_type": "file"})
                else:
                    skipped.append({"path": entry["path"], "reason": "replaced_with_directory"})

    manifest_path.unlink(missing_ok=True)

    return {
        "ejected": True,
        "home_dir": str(home),
        "profile_source": manifest.get("profile_source"),
        "manifest_removed": not manifest_path.exists(),
        "restored": restored,
        "removed": removed,
        "skipped": skipped,
        "verified_hashes": verified_hashes,
    }


__all__ = [
    "FENCE_START",
    "PLANNER_GUARDRAILS",
    "with_planner_guardrails",
    "FENCE_END",
    "MANIFEST_REL_PATH",
    "BACKUPS_REL_DIR",
    "MODELS_TARGET_REL_PATH",
    "ProfileError",
    "ProfileValidationError",
    "ProfileSafetyError",
    "expand_path_tokens",
    "validate_profile_dir",
    "render_fenced_block",
    "apply_fenced_block",
    "init_profile",
    "sync_profile",
    "profile_status",
    "eject_profile",
]
