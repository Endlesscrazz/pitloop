"""Explain executor recommendations and audit verification controls."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from ocx.harnesses import resolve_harness_spec, resolve_profile_effort, resolve_profile_model
from ocx.routing_policy import (
    bump_profile,
    extract_packet_features,
    pair_opposite_critic,
    score_complexity,
)
from ocx.schema import OcxConfig, RouteRecommendation, RuleAuditItem


_LANES = {
    "claude": "claude", "sonnet": "claude", "opus": "claude", "haiku": "claude",
    "codex": "codex", "gpt": "codex",
    "agy": "agy", "antigravity": "agy", "hydrogen": "agy",
    "gemini": "gemini", "gemini-cli": "gemini",
}


def _rows(connection: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    # Table names are internal constants, never user input. Optional Phase 4 tables
    # can be absent while a legacy ledger is being upgraded.
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is None:
        return []
    cursor = connection.execute(f"SELECT * FROM {table}")
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor]


def _lane(value: Any, *, custom: dict[str, Any] | None = None) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.lower().strip()
    if not normalized:
        return None
    if normalized in _LANES:
        return _LANES[normalized]
    try:
        spec, _ = resolve_harness_spec(normalized, custom=custom)
        return spec.name
    except ValueError:
        pass
    for prefix in ("claude-", "sonnet-", "opus-", "haiku-", "codex-", "gpt-", "gemini-", "agy-"):
        if normalized.startswith(prefix):
            if prefix in ("codex-", "gpt-"):
                return "codex"
            if prefix in ("gemini-", "agy-"):
                return "agy"
            return "claude"
    return None


def _parse_iso_ts(raw: Any) -> float:
    try:
        dt = datetime.fromisoformat(str(raw or "").strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return float("-inf")


def _history(
    connection: sqlite3.Connection,
    tier: int,
    *,
    include_legacy: bool = False,
    custom: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    from .evals import is_archived_task_merged

    tasks = _rows(connection, "tasks")
    routing_by_key = {
        (row["project"], row["task_id"]): row
        for row in _rows(connection, "task_routing")
    }
    managed_keys = {(task["project"], task["task_id"]) for task in tasks}
    archive_events = {}

    def archive_order(event: dict[str, Any]) -> tuple[float, int]:
        return _parse_iso_ts(event.get("created_at")), int(event["event_id"])

    events = sorted(_rows(connection, "task_events"), key=archive_order)
    latest_cuts = {}
    for event in events:
        if event.get("from_state") is None:
            latest_cuts[(event["project"], event["task_id"])] = int(event["event_id"])
    for event in events:
        key = (event["project"], event["task_id"])
        if event.get("to_state") == "archived" and int(event["event_id"]) >= latest_cuts.get(key, 0):
            archive_events[key] = event
    runs = []
    for task in tasks:
        lane = _lane(task.get("executor"), custom=custom)
        if task.get("tier", 2) != tier or lane is None or task["state"] not in ("ready_to_merge", "archived", "failed"):
            continue
        effective_state = task["state"]
        if effective_state == "archived":
            arch_ev = archive_events.get((task["project"], task["task_id"]))
            arch_src = arch_ev.get("source", "") if arch_ev else ""
            if is_archived_task_merged(
                task.get("repo_root"), task.get("branch"), task.get("base_ref"),
                task.get("base_sha"), arch_src,
                connection=connection, project=task["project"], task_id=task["task_id"],
            ):
                effective_state = "ready_to_merge"
            elif arch_ev is not None:
                if arch_ev.get("from_state") == "failed":
                    effective_state = "failed"
                elif arch_ev.get("from_state") not in ("ready_to_merge", None):
                    continue
        r_meta = routing_by_key.get((task["project"], task["task_id"])) or {}
        runs.append({
            "project": task["project"],
            "task_id": task["task_id"],
            "lane": lane,
            "success": effective_state != "failed",
            "reviews": max(0, task.get("review_rounds") or 0),
            "domain": r_meta.get("domain") or task.get("domain"),
            "profile": r_meta.get("profile") or task.get("profile"),
            "source": "tasks",
        })
    if not include_legacy:
        return runs

    launches = {}
    for launch in sorted(_rows(connection, "launches"), key=lambda row: row.get("ts", "")):
        if not launch.get("dryrun"):
            launches[(launch["project"], launch["task_id"])] = launch
    review_groups = defaultdict(list)
    for review in _rows(connection, "reviews"):
        review_groups[(review["project"], review["task_id"])].append(review)
    dispatch_groups = defaultdict(list)
    for dispatch in _rows(connection, "dispatches"):
        dispatch_groups[dispatch["run_id"]].append(dispatch)
    for dispatches in dispatch_groups.values():
        combined = {}
        for dispatch in sorted(dispatches, key=lambda row: (row.get("ts", ""), row.get("event") == "exit")):
            combined.update({key: value for key, value in dispatch.items() if value is not None})
        exits = [dispatch for dispatch in dispatches if dispatch["event"] == "exit" and dispatch.get("exit_code") is not None]
        if not exits or combined.get("role") not in (None, "executor") or combined.get("tier", 2) != tier:
            continue
        identity = (combined.get("project"), combined.get("task_id"))
        if identity in managed_keys or not all(identity):
            continue
        launch = launches.get(identity, {})
        lane = _lane(combined.get("lane"), custom=custom) or _lane(launch.get("executor"), custom=custom) or _lane(launch.get("model"), custom=custom)
        if lane is None:
            continue
        reviews = review_groups.get(identity, [])
        round_numbers = [review["round_num"] for review in reviews if review.get("round_num") is not None]
        review_count = max(round_numbers, default=sum(review.get("event") == "launch" for review in reviews))
        exit_row = max(exits, key=lambda row: row.get("ts", ""))
        runs.append({
            "project": identity[0],
            "task_id": identity[1],
            "lane": lane,
            "success": exit_row["exit_code"] == 0,
            "reviews": max(0, review_count),
            "source": "dispatches",
        })
    return runs


def suggest_route(
    connection: sqlite3.Connection,
    *,
    project: str | None = None,
    tier: int = 2,
    config: OcxConfig | None = None,
    include_legacy: bool = False,
    min_parity_runs: int = 5,
    candidate_lanes: list[str] | tuple[str, ...] | None = None,
    domain: str | None = None,
    profile: str | None = None,
    packet_text: str | None = None,
    repo_root: Path | None = None,
    review_rounds: int = 0,
) -> RouteRecommendation:
    """Recommend an executor without historical Claude-volume or handicap bias."""
    import math

    if type(tier) is not int or tier not in (1, 2, 3):
        raise ValueError("tier must be 1, 2, or 3")
    if type(min_parity_runs) is not int or min_parity_runs < 0:
        raise ValueError("min_parity_runs must be a non-negative integer")

    custom_map = config.harnesses if config else None
    complexity = None
    if packet_text is not None:
        features = extract_packet_features(
            packet_text, repo_root=repo_root, tier=tier, domain=domain, review_rounds=review_rounds,
        )
        complexity = score_complexity(features)
        effective_domain = domain or complexity.domain
        effective_profile = profile or complexity.profile
        effective_effort = complexity.effort
    else:
        effective_domain = (domain or "").strip().lower() or None
        effective_profile = (profile or "").strip().lower() or None
        effective_effort = None

    history = _history(connection, tier, include_legacy=include_legacy, custom=custom_map)
    project_runs = [run for run in history if project is None or run["project"] == project]

    # Smooth hierarchical partition fallback:
    # (project, tier, domain, profile) -> (project, tier, domain) -> (project, tier) -> (tier, domain) -> (tier,)
    selected = history
    partition_label = "all-project history"
    use_prior = False
    if effective_domain or effective_profile:
        candidates_seq: list[tuple[str, list[dict[str, Any]]]] = []
        if project is not None and effective_domain and effective_profile:
            candidates_seq.append((
                f"project+domain+profile ({effective_domain}/{effective_profile})",
                [r for r in project_runs if r.get("domain") == effective_domain and r.get("profile") == effective_profile],
            ))
        if project is not None and effective_domain:
            candidates_seq.append((
                f"project+domain ({effective_domain})",
                [r for r in project_runs if r.get("domain") == effective_domain],
            ))
        if project is not None:
            candidates_seq.append(("project history", project_runs))
        if effective_domain:
            candidates_seq.append((
                f"all-project+domain ({effective_domain})",
                [r for r in history if r.get("domain") == effective_domain],
            ))
        candidates_seq.append(("all-project prior", history))
        chosen_bucket = next(((lbl, rows) for lbl, rows in candidates_seq if len(rows) >= 3), None)
        if chosen_bucket is not None:
            partition_label, selected = chosen_bucket
            use_prior = "prior" in partition_label
        else:
            use_prior = project is not None and len(project_runs) < 3
            selected = history if use_prior else project_runs
            partition_label = "all-project prior" if use_prior else ("project history" if project else "all-project history")
    else:
        use_prior = project is not None and len(project_runs) < 3
        selected = history if use_prior else project_runs
        partition_label = "all-project prior" if use_prior else ("project history" if project else "all-project history")

    identities = {(run["project"], run["task_id"], run["lane"]) for run in selected}

    cuts: dict[tuple[str, str], list[float]] = defaultdict(list)
    for event in _rows(connection, "task_events"):
        if event.get("from_state") is None:
            cuts[(event["project"], event["task_id"])].append(_parse_iso_ts(event.get("created_at")))
    cutoffs = {key: max(times) for key, times in cuts.items() if len(times) >= 2}
    token_totals = defaultdict(int)
    for turn in _rows(connection, "token_turns"):
        if turn.get("role") != "executor" or turn.get("superseded"):
            continue
        key = (turn.get("project"), turn.get("task_id"))
        if _parse_iso_ts(turn.get("ts")) < cutoffs.get(key, float("-inf")):
            continue
        lane = _lane(turn.get("harness"), custom=custom_map) or _lane(turn.get("model"), custom=custom_map)
        identity = (turn.get("project"), turn.get("task_id"), lane)
        if identity in identities:
            token_totals[identity] += max(0, turn.get("total_tokens") or 0)

    observed_extra = sorted({run["lane"] for run in selected if run["lane"] not in ("claude", "codex")})
    if candidate_lanes is not None:
        normalized_cands: list[str] = []
        for raw_lane in candidate_lanes:
            resolved_lane = _lane(raw_lane, custom=custom_map)
            if resolved_lane is None:
                raise ValueError(f"Unknown candidate harness lane: {raw_lane!r}")
            normalized_cands.append(resolved_lane)
        lanes = list(dict.fromkeys(normalized_cands))
        if not lanes:
            raise ValueError("candidate_lanes must contain at least one harness lane")
    else:
        lanes = ["claude", "codex", *observed_extra]
        if config and config.default_executor not in lanes:
            lanes.append(config.default_executor)
    for required_legacy_key in ("claude", "codex"):
        if required_legacy_key not in lanes:
            lanes_to_compute = [*lanes, required_legacy_key]
        else:
            lanes_to_compute = list(lanes)
    lanes_to_compute = list(dict.fromkeys([*lanes, "claude", "codex"]))

    metrics: dict[str, Any] = {}
    for lane in lanes_to_compute:
        lane_runs = [run for run in selected if run["lane"] == lane]
        samples = len(lane_runs)
        tokens = [total for identity, total in token_totals.items() if identity[2] == lane and total > 0]
        metrics[lane] = {
            "n_runs": samples,
            "success_rate": sum(run["success"] for run in lane_runs) / samples if samples else 0.5,
            "avg_reviews": sum(run["reviews"] for run in lane_runs) / samples if samples else 1.0,
            "avg_tokens": sum(tokens) / len(tokens) if tokens else None,
            "token_tasks": len(tokens),
            "managed_runs": sum(run["source"] == "tasks" for run in lane_runs),
            "legacy_runs": sum(run["source"] == "dispatches" for run in lane_runs),
        }

    known_tokens = [metrics[lane]["avg_tokens"] for lane in lanes if metrics[lane]["avg_tokens"] is not None]
    all_lanes_have_tokens = len(known_tokens) == len(lanes) and len(lanes) >= 2
    total_runs = sum(metrics[lane]["n_runs"] for lane in lanes)
    for lane in lanes_to_compute:
        evidence = metrics[lane]
        efficiency = (
            min(known_tokens) / evidence["avg_tokens"]
            if (all_lanes_have_tokens and evidence["avg_tokens"])
            else 0.5
        )
        evidence["token_efficiency"] = efficiency
        evidence["review_efficiency"] = 1.0 / (1.0 + max(0.0, evidence["avg_reviews"] - 1.0))
        empirical = 0.55 * evidence["success_rate"] + 0.30 * evidence["review_efficiency"] + 0.15 * efficiency
        ucb_bonus = (
            0.08 * math.sqrt(math.log(max(2, total_runs)) / evidence["n_runs"])
            if evidence["n_runs"] > 0 and total_runs >= 2
            else 0.0
        )
        evidence["empirical_score"] = empirical
        evidence["ucb_bonus"] = ucb_bonus
        evidence["score"] = empirical

    claude_n = metrics["claude"]["n_runs"]
    codex_n = metrics["codex"]["n_runs"]
    confidence = "low" if total_runs < 5 else "medium" if total_runs < 20 else "high"
    preferred = config.default_executor if (config and config.default_executor in lanes) else lanes[0]
    if complexity is not None and complexity.preferred_harness_hint and complexity.preferred_harness_hint in lanes:
        preferred = complexity.preferred_harness_hint
    scope = partition_label
    exploration = False

    if total_runs == 0:
        if preferred not in ("claude", "codex") or lanes != ["claude", "codex"]:
            recommended = preferred if (config is not None or tier != 1) else ("codex" if "codex" in lanes else lanes[0])
        else:
            recommended = "claude" if tier == 3 else ("codex" if tier == 1 and config is None else preferred)
        reason = (
            f"Cold-start fallback: 0 parity runs in {scope} "
            f"(legacy excluded by default); Tier {tier} policy selects {recommended}."
        )
    elif min_parity_runs > 0 and tier in (1, 2) and any(metrics[l]["n_runs"] < min_parity_runs for l in lanes):
        exploration = True
        min_n = min(metrics[l]["n_runs"] for l in lanes)
        confidence = "low" if min_n < 3 else "medium"
        tied_lowest = [l for l in lanes if metrics[l]["n_runs"] == min_n]
        recommended = preferred if preferred in tied_lowest else tied_lowest[0]
        counts_str = ", ".join(f"{l}={metrics[l]['n_runs']}" for l in lanes)
        reason = (
            f"Exploration balance: collecting unbiased parity samples in {scope} "
            f"({counts_str}, target={min_parity_runs}/lane) -> selects {recommended}."
        )
    else:
        ucb_map = {
            l: metrics[l]["empirical_score"] + (metrics[l]["ucb_bonus"] if min_parity_runs > 0 else 0.0)
            for l in lanes
        }
        best_ucb = max(ucb_map.values())
        winners = [l for l in lanes if abs(ucb_map[l] - best_ucb) < 1e-12]
        recommended = preferred if preferred in winners else winners[0]
        scores_str = ", ".join(f"{l}={metrics[l]['score']:.3f} (n={metrics[l]['n_runs']})" for l in lanes)
        reason = (
            f"{scope}: {total_runs} parity runs; {scores_str}. "
            f"Score = 0.55 * success rate + 0.30 * inverse review cost + 0.15 * token efficiency; selects {recommended}."
        )

    # Auto-escalation: if chosen profile bucket has n >= min_bucket_samples and pass rate < threshold, bump 1 rung.
    escalated = False
    escalation_note = None
    final_profile = effective_profile or ({1: "cheap", 2: "standard", 3: "frontier"}[tier])
    esc_threshold = config.routing_escalate_below if config else 0.60
    min_bucket = config.routing_min_bucket_samples if config else 5
    bucket_runs = [
        r for r in project_runs
        if r.get("profile") == final_profile
        and (effective_domain is None or r.get("domain") == effective_domain)
    ]
    if len(bucket_runs) >= min_bucket:
        bucket_pass = sum(r["success"] for r in bucket_runs) / len(bucket_runs)
        if bucket_pass < esc_threshold and final_profile != "frontier":
            prev_profile = final_profile
            final_profile = bump_profile(final_profile)
            escalated = True
            escalation_note = (
                f"Auto-escalated profile {prev_profile} -> {final_profile} "
                f"(pass rate {bucket_pass * 100:.0f}% < {esc_threshold * 100:.0f}% over n={len(bucket_runs)})."
            )
            reason = f"{reason} {escalation_note}"

    final_effort = effective_effort or resolve_profile_effort(recommended, final_profile, custom=custom_map)
    if escalated and final_profile == "frontier":
        final_effort = "high"
    resolved_model = resolve_profile_model(recommended, final_profile, custom=custom_map)
    try:
        critic_harness, critic_model, critic_effort = pair_opposite_critic(
            recommended, tier=tier, custom_harnesses=custom_map,
        )
    except ValueError:
        critic_harness, critic_model, critic_effort = None, None, None

    metrics.update({
        "scope": scope,
        "project_runs": len(project_runs),
        "total_runs": total_runs,
        "tier": tier,
        "include_legacy": include_legacy,
        "exploration": exploration,
        "min_parity_runs": min_parity_runs,
        "lanes": list(lanes),
        "lane_scores": {l: round(metrics[l]["score"], 6) for l in lanes},
        "domain": effective_domain or "general",
        "complexity_score": complexity.score if complexity is not None else None,
        "complexity_reasons": list(complexity.reasons) if complexity is not None else [],
        "profile": final_profile,
        "effort": final_effort,
        "model": resolved_model,
        "escalated": escalated,
        "escalation_note": escalation_note,
        "critic_harness": critic_harness,
        "critic_model": critic_model,
        "critic_effort": critic_effort,
    })
    return RouteRecommendation(
        recommended,
        confidence,
        reason,
        metrics["claude"]["score"],
        metrics["codex"]["score"],
        claude_n,
        codex_n,
        metrics,
    )


def _audit_item(rule_id: str, category: str, samples: int, hits: int,
                status: str, recommendation: str) -> RuleAuditItem:
    return RuleAuditItem(rule_id, category, samples, hits, hits / samples if samples else 0.0,
                         status, recommendation)


def audit_rules(connection: sqlite3.Connection, *, min_samples: int = 5) -> list[RuleAuditItem]:
    if type(min_samples) is not int or min_samples < 1:
        raise ValueError("min_samples must be a positive integer")
    verifications = _rows(connection, "verifications")
    check_samples = defaultdict(list)
    secret_hits = 0
    for verification in verifications:
        try:
            checks = json.loads(verification.get("checks_json") or "[]")
        except (TypeError, ValueError):
            checks = []
        if not isinstance(checks, list):
            checks = []
        observed = {}
        for check in checks:
            if isinstance(check, dict) and isinstance(check.get("name"), str) and type(check.get("passed")) is bool:
                name = check["name"].removeprefix("stage1.")
                observed[name] = observed.get(name, False) or not check["passed"]
        if (verification.get("scope_violation_count") or 0) > 0:
            observed["scope_boundary"] = True
        secret_hits += bool((verification.get("secret_count") or 0) > 0 or observed.get("secret_scan", False))
        for name, failed in observed.items():
            check_samples[name].append(failed)
    items = [_audit_item("stage1.secret_scan", "stage1", len(verifications), secret_hits,
                         "security_invariant", "Keep secret scanning. Never prune security boundaries, even with zero findings.")]
    for name in ("clean_worktree", "scope_boundary", "acceptance", "lint"):
        if name == "lint" and name not in check_samples:
            continue
        observations = check_samples[name]
        samples = len(observations)
        hits = sum(observations)
        status = "keep"
        if samples < min_samples:
            recommendation = f"Insufficient sample size: {samples}/{min_samples}. Keep collecting outcomes."
        elif hits == 0 and name in ("scope_boundary", "lint"):
            status = "prune_candidate"
            recommendation = "Zero failures. Review whether this optional check is still needed before removal."
        elif hits / samples > 0.50:
            status = "tune"
            recommendation = "High friction. Inspect false positives or task scoping."
        elif name == "acceptance":
            recommendation = "Keep acceptance as a core regression check."
        else:
            recommendation = "Keep this check and track its failure rate."
        items.append(_audit_item(f"stage1.{name}", "stage1", samples, hits, status, recommendation))

    tasks = {(task["project"], task["task_id"]): task for task in _rows(connection, "tasks")}
    review_groups = defaultdict(list)
    for review in _rows(connection, "critic_reviews"):
        review_groups[(review["project"], review["task_id"])].append(review)
    blocker_hits = 0
    cap_hits = 0
    tier_two_samples = 0
    tier_two_hits = 0
    notes = 0
    for identity, reviews in review_groups.items():
        caught_blocker = any((review.get("blocker_count") or 0) > 0 for review in reviews)
        blocker_hits += caught_blocker
        latest = max(reviews, key=lambda review: (review["round_num"], review.get("review_id", 0)))
        cap_hits += latest["round_num"] >= 2 and latest["verdict"] == "changes_requested"
        notes += sum(review.get("note_count") or 0 for review in reviews)
        if tasks.get(identity, {}).get("tier") == 2:
            tier_two_samples += 1
            tier_two_hits += caught_blocker
    samples = len(review_groups)
    cap_rate = cap_hits / samples if samples else 0.0
    status = "keep"
    if samples < min_samples:
        recommendation = f"Insufficient sample size: {samples}/{min_samples}. Keep the critic."
    elif cap_rate > 0.35:
        status = "tune"
        recommendation = f"Round-cap rate {cap_rate:.0%}. Inspect repeated blockers and task scoping."
    elif tier_two_samples >= min_samples and tier_two_hits == 0:
        status = "tune"
        recommendation = "Zero blocker catch rate on Tier 2; consider downgrading routine slices to Tier 1."
    else:
        recommendation = "Keep the critic and track blockers and round-cap hits."
    recommendation += f" {blocker_hits}/{samples} tasks caught blockers; {cap_hits}/{samples} hit the cap; {notes} notes."
    items.append(_audit_item("stage2.critic", "stage2", samples, blocker_hits, status, recommendation))

    bulk_reads = [event for event in _rows(connection, "shunt_events") if event["action"] == "bulk_read"]
    samples = len(bulk_reads)
    avg_saved = sum(event["tokens_saved"] for event in bulk_reads) / samples if samples else 0.0
    avg_duration = sum(event["duration_ms"] for event in bulk_reads) / samples if samples else 0.0
    status = "keep"
    if samples < min_samples:
        recommendation = f"Insufficient sample size: {samples}/{min_samples}. Keep collecting bulk-read outcomes."
    elif avg_saved < 500 or avg_duration > 25_000:
        status = "tune"
        recommendation = "Low savings or high latency; raise shunt.min_lines threshold."
    else:
        recommendation = "Keep the read shunt."
    recommendation += f" Mean savings {avg_saved:.0f} tokens; mean duration {avg_duration:.0f} ms."
    hits = sum(event["tokens_saved"] > 0 for event in bulk_reads)
    items.append(_audit_item("phase4.read_shunt", "phase4", samples, hits, status, recommendation))
    return items
