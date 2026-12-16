"""Portable, stdlib-only task complexity scorer and cross-harness delegation policy.

Designed with zero workspace-specific paths or terminal-runtime coupling so it can
be reused directly by both OCX v2 and downstream portable control planes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
import re
from typing import Any

from .harnesses import (
    BUILTIN_HARNESS_SPECS,
    VALID_MODEL_PROFILES,
    build_registry,
    resolve_harness_spec,
    resolve_profile_effort,
    resolve_profile_model,
    select_opposite_family_critic,
)

VALID_DELEGATION_CLASSES: tuple[str, ...] = (
    "bulk-read",
    "research",
    "lens-review",
    "visual-design",
    "deep-synthesis",
)

PROFILE_LADDER: tuple[str, ...] = ("cheap", "standard", "frontier")

_HIGH_COMPLEXITY_DOMAINS = frozenset({
    "auth-security",
    "migration",
    "concurrency",
    "state-machine",
    "cross-repo",
})
_LOW_COMPLEXITY_DOMAINS = frozenset({
    "docs-config",
    "rename",
    "pin-removal",
    "test-only",
})

_PATH_TOKEN_RE = re.compile(
    r"(?:^|[\s`\"'(])((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]+)"
)
_HARD_WALL_RE = re.compile(
    r"\b(hard\s+wall|auth|oauth|jwt|rbac|consent|erasure|migration|alembic|schema\s+change|"
    r"production\s+deploy|key\s*vault|secrets?|dsn|scram)\b",
    re.IGNORECASE,
)
_VISUAL_UI_RE = re.compile(
    r"\b(html|svg|css|diagram|visual|layout|frontend|react|tsx|tailwind|ui/ux|editorial)\b",
    re.IGNORECASE,
)
_MIGRATION_RE = re.compile(
    r"\b(migration|alembic|alter\s+table|backfill|postgres|sql\s+schema)\b",
    re.IGNORECASE,
)
_CONCURRENCY_RE = re.compile(
    r"\b(concurren\w*|race\s+condition|deadlock|lockfile|multi-?process|async\s+queue|state\s+machine)\b",
    re.IGNORECASE,
)
_DOCS_CONFIG_RE = re.compile(
    r"\b(docs?|readme|markdown|changelog|rename|typo|config\s+only|pin[- ]removal|comment\s+only)\b",
    re.IGNORECASE,
)
_DIFF_LOC_RE = re.compile(r"\b(?:~|approx\.?\s*)?(\d{2,5})\s*(?:loc|lines?)\b", re.IGNORECASE)


@dataclass(frozen=True)
class TaskFeatures:
    tier: int = 2
    file_count: int = 1
    max_file_loc: int = 0
    estimated_diff_loc: int = 0
    domain: str = "general"
    review_rounds: int = 0
    touches_hard_wall: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ComplexityDecision:
    score: int
    profile: str
    effort: str
    domain: str
    reasons: tuple[str, ...]
    preferred_harness_hint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["reasons"] = list(self.reasons)
        return payload


@dataclass(frozen=True)
class DelegationPlan:
    task_class: str
    harness: str
    family: str
    model: str
    profile: str
    effort: str
    claude_agent: str | None
    command_hint: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


DELEGATION_POLICY: dict[str, dict[str, str]] = {
    "bulk-read": {
        "profile": "cheap",
        "effort": "low",
        "claude_agent": "reader",
        "reason": "Whole-file reads (>400 LOC), log extraction, and inventories belong on cheap/low workers.",
    },
    "research": {
        "profile": "cheap",
        "effort": "medium",
        "claude_agent": "reader",
        "reason": "Codebase surveys, symbol traces, and doc lookups run cleanly on cheap/medium workers.",
    },
    "lens-review": {
        "profile": "standard",
        "effort": "medium",
        "claude_agent": "lens",
        "reason": "Diff audits, correctness/scope lenses, and test triage need standard/medium reasoning.",
    },
    "visual-design": {
        "profile": "frontier",
        "effort": "medium",
        "claude_agent": "designer",
        "reason": "Visual architecture, HTML/SVG craft, and UI audits use frontier/medium designer models.",
    },
    "deep-synthesis": {
        "profile": "frontier",
        "effort": "high",
        "claude_agent": "general-purpose",
        "reason": "Cross-repo architecture synthesis and multi-module root-cause folds require frontier/high.",
    },
}


def _count_lines_fast(path: Path, *, max_bytes: int = 2_000_000) -> int:
    try:
        if not path.is_file() or path.stat().st_size > max_bytes:
            return 0
        with path.open("rb") as fh:
            data = fh.read(max_bytes)
        if not data or b"\0" in data:
            return 0
        return data.count(b"\n") + int(not data.endswith(b"\n"))
    except OSError:
        return 0


def infer_domain(text: str, referenced_paths: Sequence[str] = ()) -> str:
    """Classify a task into a coarse domain deterministically without LLM calls."""
    blob = text or ""
    path_str = " ".join(referenced_paths).lower()
    if _HARD_WALL_RE.search(blob):
        if _MIGRATION_RE.search(blob):
            return "migration"
        return "auth-security"
    if _MIGRATION_RE.search(blob) or "migrations/" in path_str:
        return "migration"
    if _CONCURRENCY_RE.search(blob):
        return "concurrency"
    if _VISUAL_UI_RE.search(blob) or any(
        p.endswith((".html", ".svg", ".css", ".tsx", ".jsx")) for p in referenced_paths
    ):
        return "visual-ui"
    if referenced_paths and all(
        p.endswith((".md", ".txt", ".json", ".toml", ".yaml", ".yml"))
        for p in referenced_paths
    ):
        return "docs-config"
    if _DOCS_CONFIG_RE.search(blob) and not re.search(
        r"\b(refactor|endpoint|database|api|parser|router|state|engine)\b", blob, re.IGNORECASE
    ):
        return "docs-config"
    return "general"


def extract_packet_features(
    packet_text: str,
    *,
    repo_root: Path | None = None,
    tier: int = 2,
    domain: str | None = None,
    review_rounds: int = 0,
    explicit_files: Sequence[str] = (),
) -> TaskFeatures:
    """Extract deterministic complexity signals from a packet or goal text (<20ms)."""
    if type(tier) is not int or tier not in (1, 2, 3):
        raise ValueError("tier must be 1, 2, or 3")
    if type(review_rounds) is not int or review_rounds < 0:
        raise ValueError("review_rounds must be a non-negative integer")

    found_paths: list[str] = list(dict.fromkeys(
        p.strip() for p in (*explicit_files, *_PATH_TOKEN_RE.findall(packet_text or ""))
        if p and p.strip()
    ))
    max_loc = 0
    if repo_root is not None:
        root = Path(repo_root)
        for rel in found_paths[:40]:
            cand = Path(rel)
            full = cand if cand.is_absolute() else (root / cand)
            loc = _count_lines_fast(full)
            if loc > max_loc:
                max_loc = loc

    est_diff = 0
    for match in _DIFF_LOC_RE.findall(packet_text or ""):
        try:
            est_diff = max(est_diff, int(match))
        except ValueError:
            pass

    resolved_domain = (domain or "").strip().lower() or infer_domain(packet_text or "", found_paths)
    touches_hard_wall = bool(_HARD_WALL_RE.search(packet_text or "")) or resolved_domain in (
        "auth-security", "migration",
    )
    return TaskFeatures(
        tier=tier,
        file_count=max(1, len(found_paths)),
        max_file_loc=max_loc,
        estimated_diff_loc=est_diff,
        domain=resolved_domain,
        review_rounds=review_rounds,
        touches_hard_wall=touches_hard_wall,
    )


def score_complexity(features: TaskFeatures) -> ComplexityDecision:
    """Map deterministic task features to a 0..10 complexity score and (profile, effort)."""
    score = 0
    reasons: list[str] = []

    tier_pts = {1: 0, 2: 2, 3: 4}.get(features.tier, 2)
    score += tier_pts
    reasons.append(f"tier=T{features.tier}(+{tier_pts})")

    if features.file_count >= 7:
        score += 3
        reasons.append(f"files={features.file_count}(+3)")
    elif features.file_count >= 3:
        score += 2
        reasons.append(f"files={features.file_count}(+2)")
    else:
        reasons.append(f"files={features.file_count}(+0)")

    if features.max_file_loc > 800 or features.estimated_diff_loc > 400:
        score += 2
        reasons.append(
            f"size(max_loc={features.max_file_loc},est_diff={features.estimated_diff_loc})(+2)"
        )

    if features.domain in _HIGH_COMPLEXITY_DOMAINS or features.touches_hard_wall:
        score += 2
        reasons.append(f"domain={features.domain}(+2)")
    elif features.domain in _LOW_COMPLEXITY_DOMAINS:
        score -= 2
        reasons.append(f"domain={features.domain}(-2)")

    if features.review_rounds >= 1:
        score += 2
        reasons.append(f"fold_round={features.review_rounds}(+2)")

    score = max(0, min(10, score))

    if score <= 2:
        profile, effort = "cheap", "low"
    elif score <= 5:
        profile, effort = "standard", "medium"
    elif score <= 7:
        profile, effort = "standard", "high"
    else:
        profile, effort = "frontier", "high"

    # Hard policy floors (never downgraded to cheap on Tier 3 or hard-wall touches).
    if (features.tier == 3 or features.touches_hard_wall) and profile == "cheap":
        profile, effort = "standard", "high"
        reasons.append("floor=standard/high(T3/hard-wall)")

    preferred_hint = "claude" if features.domain == "visual-ui" else None
    return ComplexityDecision(
        score=score,
        profile=profile,
        effort=effort,
        domain=features.domain,
        reasons=tuple(reasons),
        preferred_harness_hint=preferred_hint,
    )


def bump_profile(profile: str) -> str:
    """Escalate a portable profile one rung up the ladder (cheap -> standard -> frontier)."""
    normalized = (profile or "standard").strip().lower()
    if normalized not in PROFILE_LADDER:
        return "standard"
    idx = PROFILE_LADDER.index(normalized)
    return PROFILE_LADDER[min(idx + 1, len(PROFILE_LADDER) - 1)]


def _native_delegation_hint(harness: str, tool: str, arguments: dict[str, str], *, note: str = "") -> str:
    """Render native advice only when the same invocation passes the tier guardrail."""
    from .guardrails import evaluate_guardrails
    from .schema import GuardrailsSpec

    decision = evaluate_guardrails({"tool_name": tool, "tool_input": arguments},
                                  harness=harness, cwd="", spec=GuardrailsSpec(subagent_tier_enabled=True))
    if decision.action != "allow":
        raise ValueError(f"Delegation advice violates {decision.rule}: {decision.reason}")
    args = ", ".join(f"{key}={value!r}" for key, value in arguments.items())
    return f"{tool}({args}){note}"


def resolve_delegation(
    task_class: str,
    *,
    harness: str = "claude",
    files: int | None = None,
    max_loc: int | None = None,
    allowed_families: Sequence[str] = (),
    custom_harnesses: Mapping[str, Any] | None = None,
) -> DelegationPlan:
    """Resolve canonical worker model, effort, and spawn hint for a planner subagent task."""
    cls_key = (task_class or "").strip().lower()
    if cls_key not in DELEGATION_POLICY:
        raise ValueError(
            f"Unknown delegation class: {task_class!r} (expected one of {VALID_DELEGATION_CLASSES})"
        )
    policy = DELEGATION_POLICY[cls_key]
    profile = policy["profile"]
    effort = policy["effort"]
    reason = policy["reason"]

    # Deterministic complexity bump for large multi-file research or huge files.
    if cls_key == "research" and ((files is not None and files >= 15) or (max_loc is not None and max_loc > 1200)):
        profile = "standard"
        reason += f" Escalated to standard due to scope (files={files}, max_loc={max_loc})."

    registry = build_registry(custom_harnesses)
    spec, _ = resolve_harness_spec(harness, custom=custom_harnesses)

    allowed_norm = tuple(f.strip().lower() for f in allowed_families if str(f).strip())
    if allowed_norm and spec.family not in allowed_norm:
        fallback = next(
            (s for s in registry.values() if s.family in allowed_norm),
            None,
        )
        if fallback is None:
            raise ValueError(
                f"Harness {spec.name!r} (family={spec.family!r}) is not in allowed_subagent_families={list(allowed_norm)}"
            )
        reason += f" Re-routed from {spec.name} to {fallback.name} per allowed_subagent_families."
        spec = fallback

    model = resolve_profile_model(spec.name, profile, custom=custom_harnesses)
    resolved_effort = effort or resolve_profile_effort(spec.name, profile, custom=custom_harnesses)
    claude_agent = policy["claude_agent"] if spec.name == "claude" else None

    if cls_key == "bulk-read":
        command_hint = (
            f'pitloop bulk-read --harness {spec.name} --model {model} '
            '--question "<question>" --paths <files...>'
        )
    elif spec.name == "claude":
        extra = ' (include OPUS-REASON: <why>)' if profile == "frontier" and claude_agent != "designer" else ""
        arguments = {"subagent_type": claude_agent, "model": model}
        if extra:
            arguments["prompt"] = "OPUS-REASON: <why>"
        command_hint = _native_delegation_hint("claude", "Agent", arguments, note=extra)
    elif spec.name == "codex":
        command_hint = (
            f'codex exec --model {model} -c model_reasoning_effort="{resolved_effort}" '
            '--sandbox read-only "<prompt>"'
        )
    elif spec.name == "agy":
        agy_model = "flash_lite" if profile == "cheap" and effort == "low" else (
            "pro" if profile == "frontier" else "flash"
        )
        arguments = {"TypeName": "research", "Model": agy_model}
        extra = ""
        if profile == "frontier":
            arguments["Prompt"] = "PRO-REASON: <why>"
            extra = " (include PRO-REASON: <why>)"
        command_hint = _native_delegation_hint("agy", "invoke_subagent", arguments,
                                               note=f"{extra}  # canonical={model}")
    else:
        command_hint = f'{spec.executable} --model {model}  # profile={profile} effort={resolved_effort}'

    return DelegationPlan(
        task_class=cls_key,
        harness=spec.name,
        family=spec.family,
        model=model,
        profile=profile,
        effort=resolved_effort,
        claude_agent=claude_agent,
        command_hint=command_hint,
        reason=reason,
    )


def pair_opposite_critic(
    executor_harness: str,
    *,
    tier: int = 2,
    custom_harnesses: Mapping[str, Any] | None = None,
    author_model: str | None = None,
) -> tuple[str, str, str]:
    """Return (critic_harness, critic_model, critic_effort) from an opposite model provider.

    author_model is the model the author will actually run (the resolved profile model), so
    an Aider author on a GPT model is never paired with Codex.
    """
    critic_profile = "frontier" if tier == 3 else "standard"

    def _profile_model(name: str) -> str | None:
        # The model each candidate critic would actually run, resolved before pairing.
        try:
            return resolve_profile_model(name, critic_profile, custom=custom_harnesses)
        except ValueError:
            return None

    critic_harness = select_opposite_family_critic(
        executor_harness, custom=custom_harnesses, author_model=author_model, candidate_model=_profile_model,
    )
    critic_model = resolve_profile_model(critic_harness, critic_profile, custom=custom_harnesses)
    critic_effort = "high"
    return critic_harness, critic_model, critic_effort


def is_builtin_harness(name: str) -> bool:
    return (name or "").strip().lower() in BUILTIN_HARNESS_SPECS
