from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import html
import sqlite3
from typing import Any, Literal

from .schema import (
    LEDGER_TABLES_DDL, apply_ledger_pragmas, assert_database_not_retired, ddl_transaction,
    execute_ddl_script, schema_is_current,
)

DecisionTier = Literal["tier_a", "tier_b", "tier_c"]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(ts: str) -> datetime:
    parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass(frozen=True)
class DecisionRecord:
    decision_id: int
    ts: str
    actor: str
    tier: DecisionTier
    category: str
    project: str | None
    task_id: str | None
    summary: str
    rationale: str
    undo_cmd: str | None
    option_a: str | None
    option_b: str | None
    recommended: str | None
    status: str
    resolution: str | None
    resolved_at: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ProjectPulse:
    project: str
    merged_or_archived: int
    ready_to_merge: int
    running: int
    held: int
    needs_you: int
    failed: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CatchupBrief:
    generated_at: str
    since_hours: float
    needs_your_call: tuple[DecisionRecord, ...]
    decided_while_away: tuple[DecisionRecord, ...]
    wave_pulse: tuple[ProjectPulse, ...]
    blocked_tasks: tuple[dict[str, Any], ...] = ()
    drift_summary: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "since_hours": self.since_hours,
            "needs_your_call": [item.to_dict() for item in self.needs_your_call],
            "blocked_tasks": list(self.blocked_tasks),
            "decided_while_away": [item.to_dict() for item in self.decided_while_away],
            "wave_pulse": [item.to_dict() for item in self.wave_pulse],
            "drift_summary": self.drift_summary,
        }


def _ensure_tables(conn: sqlite3.Connection) -> None:
    """Create the ledger tables under the retirement guard; a retired ledger raises.

    Never commits a caller's open transaction (the guard becomes a savepoint there).
    """
    if schema_is_current(conn, LEDGER_TABLES_DDL):
        assert_database_not_retired(conn)
    else:
        with ddl_transaction(conn):
            execute_ddl_script(conn, LEDGER_TABLES_DDL)
    apply_ledger_pragmas(conn)


def _row_to_decision(row: sqlite3.Row | tuple[Any, ...]) -> DecisionRecord:
    if isinstance(row, sqlite3.Row):
        return DecisionRecord(**dict(row))
    cols = (
        "decision_id", "ts", "actor", "tier", "category", "project", "task_id",
        "summary", "rationale", "undo_cmd", "option_a", "option_b", "recommended",
        "status", "resolution", "resolved_at",
    )
    return DecisionRecord(**dict(zip(cols, row)))


def record_autonomous_decision(
    conn: sqlite3.Connection,
    *,
    actor: str,
    tier: Literal["tier_a", "tier_b"] = "tier_b",
    category: str = "engineering",
    project: str | None = None,
    task_id: str | None = None,
    summary: str,
    undo_cmd: str,
    rationale: str = "",
    now_iso: str | None = None,
) -> DecisionRecord:
    if tier not in ("tier_a", "tier_b"):
        raise ValueError("Autonomous decisions must be 'tier_a' or 'tier_b'")
    if not actor or not actor.strip():
        raise ValueError("actor must be non-empty")
    if not summary or not summary.strip():
        raise ValueError("summary must be non-empty")
    if not undo_cmd or not undo_cmd.strip():
        raise ValueError("Autonomous reversible decisions MUST supply a concrete undo_cmd")

    _ensure_tables(conn)
    ts = now_iso or _now_iso()
    with conn:
        cur = conn.execute(
            "INSERT INTO decisions ("
            "ts, actor, tier, category, project, task_id, summary, rationale, undo_cmd, status"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
            (
                ts, actor.strip(), tier, category.strip() or "engineering",
                project, task_id, summary.strip(), rationale.strip(), undo_cmd.strip(),
            ),
        )
        decision_id = int(cur.lastrowid)
    row = conn.execute("SELECT * FROM decisions WHERE decision_id = ?", (decision_id,)).fetchone()
    return _row_to_decision(row)


def record_human_escalation(
    conn: sqlite3.Connection,
    *,
    actor: str | None = None,
    category: str = "architecture",
    project: str | None = None,
    task_id: str | None = None,
    summary: str,
    option_a: str,
    option_b: str,
    recommended: str,
    rationale: str = "",
    now_iso: str | None = None,
) -> DecisionRecord:
    if not summary or not summary.strip():
        raise ValueError("summary must be non-empty")
    if not option_a.strip() or not option_b.strip():
        raise ValueError("Tier C escalations must supply both option_a and option_b")
    if not recommended.strip():
        raise ValueError("Tier C escalations must name a recommended option")
    if actor is None:
        from .config import load_workflow_policy

        actor = load_workflow_policy().topology.default_actor

    _ensure_tables(conn)
    ts = now_iso or _now_iso()
    with conn:
        cur = conn.execute(
            "INSERT INTO decisions ("
            "ts, actor, tier, category, project, task_id, summary, rationale, option_a, option_b, recommended, status"
            ") VALUES (?, ?, 'tier_c', ?, ?, ?, ?, ?, ?, ?, ?, 'open')",
            (
                ts, actor.strip(), category.strip(), project, task_id,
                summary.strip(), rationale.strip(), option_a.strip(),
                option_b.strip(), recommended.strip(),
            ),
        )
        decision_id = int(cur.lastrowid)
    row = conn.execute("SELECT * FROM decisions WHERE decision_id = ?", (decision_id,)).fetchone()
    return _row_to_decision(row)


def resolve_decision(
    conn: sqlite3.Connection,
    decision_id: int,
    *,
    choice: str,
    now_iso: str | None = None,
) -> DecisionRecord:
    if not choice or not choice.strip():
        raise ValueError("choice must be non-empty")
    _ensure_tables(conn)
    ts = now_iso or _now_iso()
    with conn:
        cur = conn.execute(
            "UPDATE decisions SET status = 'resolved', resolution = ?, resolved_at = ? WHERE decision_id = ?",
            (choice.strip(), ts, int(decision_id)),
        )
        if cur.rowcount == 0:
            raise LookupError(f"Decision #{decision_id} not found")
    row = conn.execute("SELECT * FROM decisions WHERE decision_id = ?", (int(decision_id),)).fetchone()
    return _row_to_decision(row)


def mark_decision_undone(
    conn: sqlite3.Connection,
    decision_id: int,
    *,
    now_iso: str | None = None,
) -> DecisionRecord:
    _ensure_tables(conn)
    ts = now_iso or _now_iso()
    row = conn.execute("SELECT * FROM decisions WHERE decision_id = ?", (int(decision_id),)).fetchone()
    if row is None:
        raise LookupError(f"Decision #{decision_id} not found")
    with conn:
        conn.execute(
            "UPDATE decisions SET status = 'undone', resolved_at = ? WHERE decision_id = ?",
            (ts, int(decision_id)),
        )
    updated = conn.execute("SELECT * FROM decisions WHERE decision_id = ?", (int(decision_id),)).fetchone()
    return _row_to_decision(updated)


def build_catchup_brief(
    conn: sqlite3.Connection,
    *,
    since_hours: float = 12.0,
    drift_summary: dict[str, Any] | None = None,
    now_iso: str | None = None,
) -> CatchupBrief:
    _ensure_tables(conn)
    now_str = now_iso or _now_iso()
    cutoff = _parse_iso(now_str) - timedelta(hours=max(0.1, float(since_hours)))

    open_rows = conn.execute(
        "SELECT * FROM decisions WHERE tier = 'tier_c' AND status = 'open' ORDER BY decision_id DESC"
    ).fetchall()
    needs_call = tuple(_row_to_decision(r) for r in open_rows)
    covered_tasks = {(d.project, d.task_id) for d in needs_call if d.project and d.task_id}

    auto_rows = conn.execute(
        "SELECT * FROM decisions WHERE tier IN ('tier_a', 'tier_b') AND status = 'active' ORDER BY decision_id DESC"
    ).fetchall()
    decided = tuple(
        rec for rec in (_row_to_decision(r) for r in auto_rows)
        if _parse_iso(rec.ts) >= cutoff
    )

    pulse_map: dict[str, dict[str, int]] = {}
    blocked_tasks: list[dict[str, Any]] = []
    for row in conn.execute(
        "SELECT project, task_id, state, reason, herdr_pane_id, updated_at FROM tasks ORDER BY updated_at DESC"
    ).fetchall():
        proj, tid, state, reason, pane_id, upd = row[0], row[1], row[2], row[3], row[4], row[5]
        entry = pulse_map.setdefault(
            proj,
            {
                "merged_or_archived": 0,
                "ready_to_merge": 0,
                "running": 0,
                "held": 0,
                "needs_you": 0,
                "failed": 0,
            },
        )
        if state == "archived":
            try:
                if _parse_iso(upd) >= cutoff:
                    entry["merged_or_archived"] += 1
            except ValueError:
                pass
        elif state == "ready_to_merge":
            entry["ready_to_merge"] += 1
        elif state == "held":
            entry["held"] += 1
        elif state == "needs_you":
            entry["needs_you"] += 1
            if (proj, tid) not in covered_tasks:
                blocked_tasks.append({
                    "project": proj,
                    "task_id": tid,
                    "state": state,
                    "reason": reason or "waiting for human input",
                    "herdr_pane_id": pane_id,
                    "updated_at": upd,
                })
        elif state in ("queued", "running", "verifying", "reviewing"):
            entry["running"] += 1
        elif state == "failed":
            entry["failed"] += 1
            if (proj, tid) not in covered_tasks:
                blocked_tasks.append({
                    "project": proj,
                    "task_id": tid,
                    "state": state,
                    "reason": reason or "task failed",
                    "herdr_pane_id": pane_id,
                    "updated_at": upd,
                })

    pulses = tuple(
        ProjectPulse(project=proj, **counts)
        for proj, counts in sorted(pulse_map.items())
        if any(counts.values())
    )
    return CatchupBrief(
        generated_at=now_str,
        since_hours=since_hours,
        needs_your_call=needs_call,
        blocked_tasks=tuple(blocked_tasks),
        decided_while_away=decided,
        wave_pulse=pulses,
        drift_summary=drift_summary,
    )


def render_catchup_text(brief: CatchupBrief) -> str:
    total_attention = len(brief.needs_your_call) + len(brief.blocked_tasks)
    lines = [f"=== PITLOOP CATCH-UP (last {brief.since_hours:g}h) ==="]

    lines.append(f"1. NEEDS YOUR CALL ({total_attention})")
    if total_attention == 0:
        lines.append("   none - no architectural, product-copy, or blocked tasks waiting.")
    else:
        for item in brief.needs_your_call[:5]:
            scope = f"{item.project}/{item.task_id}" if item.project and item.task_id else (item.project or "global")
            lines.append(
                f"   [#{item.decision_id} {item.category}] {scope}: {item.summary}\n"
                f"      A) {item.option_a}  |  B) {item.option_b}  (rec: {item.recommended} · resolve: pitloop decision resolve --id {item.decision_id} --choice A)"
            )
        for btask in brief.blocked_tasks[:5]:
            pane_sfx = f" (pane {btask['herdr_pane_id']})" if btask.get("herdr_pane_id") else ""
            lines.append(
                f"   [{btask['state']}] {btask['project']}/{btask['task_id']}{pane_sfx}: {btask['reason']}"
            )

    lines.append(f"2. DECIDED WHILE AWAY ({len(brief.decided_while_away)} · silence keeps, 'pitloop decision undo --id <id>' reverts)")
    if not brief.decided_while_away:
        lines.append("   none recorded in this window.")
    else:
        for item in brief.decided_while_away[:8]:
            scope = f"{item.project}/{item.task_id}" if item.project and item.task_id else (item.project or item.actor)
            lines.append(f"   [#{item.decision_id} {item.actor}] {scope}: {item.summary}  -> Undo: {item.undo_cmd}")

    lines.append("3. WAVE & ARCHITECTURE PULSE")
    if not brief.wave_pulse:
        lines.append("   no active or recently archived packets.")
    else:
        for p in brief.wave_pulse:
            lines.append(
                f"   {p.project}: {p.running} running · {p.held} held · {p.ready_to_merge} ready · "
                f"{p.needs_you} needs_you · {p.merged_or_archived} done · {p.failed} failed"
            )
    if brief.drift_summary is not None:
        dcount = brief.drift_summary.get("drift_count", 0)
        rcount = brief.drift_summary.get("repo_count", 0)
        lines.append(
            f"   architecture sync: {rcount} repos checked · "
            + ("0 drift (North Star & STATUS in sync)" if dcount == 0 else f"{dcount} drift item(s) - run 'pitloop arch-check'")
        )
    return "\n".join(lines)


def render_catchup_html(brief: CatchupBrief, *, recommendation_label: str | None = None) -> str:
    """Render the catch-up brief as HTML; the label comes from workflow.toml when not given."""
    esc = html.escape
    if recommendation_label is None:
        from .config import load_workflow_policy

        recommendation_label = load_workflow_policy().topology.recommendation_label
    label = esc(recommendation_label)
    cards: list[str] = []
    for item in brief.needs_your_call:
        cards.append(
            f"<div class=\"card warn\">"
            f"<div class=\"meta\">#{item.decision_id} · {esc(item.category.upper())} · {esc(item.project or 'portfolio')}{('/' + esc(item.task_id)) if item.task_id else ''}</div>"
            f"<div class=\"title\">{esc(item.summary)}</div>"
            f"<div class=\"opts\"><span><strong>A:</strong> {esc(item.option_a or '')}</span><span><strong>B:</strong> {esc(item.option_b or '')}</span></div>"
            f"<div class=\"rec\">{label}: <code>{esc(item.recommended or '')}</code> · Resolve: <code>pitloop decision resolve --id {item.decision_id} --choice A</code></div>"
            f"</div>"
        )
    for btask in brief.blocked_tasks:
        cards.append(
            f"<div class=\"card warn\">"
            f"<div class=\"meta\">{esc(str(btask['state']).upper())} · {esc(btask['project'])}/{esc(btask['task_id'])}</div>"
            f"<div class=\"title\">{esc(btask['reason'])}</div>"
            f"<div class=\"rec\">Inspect: <code>pitloop status --project {esc(btask['project'])}</code></div>"
            f"</div>"
        )
    call_cards = "".join(cards) or "<div class=\"empty\">Zero items waiting on you. All active lanes are moving inside approved boundaries.</div>"

    away_rows = "".join(
        f"<tr><td><code>#{item.decision_id}</code></td><td><span class=\"pill\">{esc(item.actor)}</span></td>"
        f"<td>{esc(item.project or '-')}{('/' + esc(item.task_id)) if item.task_id else ''}</td>"
        f"<td>{esc(item.summary)}</td><td><code>{esc(item.undo_cmd or '')}</code></td></tr>"
        for item in brief.decided_while_away
    ) or "<tr><td colspan=\"5\" class=\"empty-cell\">No autonomous rulings recorded in this window.</td></tr>"

    pulse_rows = "".join(
        f"<tr><td><strong>{esc(p.project)}</strong></td><td>{p.running}</td><td>{p.held}</td>"
        f"<td>{p.ready_to_merge}</td><td>{p.needs_you}</td><td>{p.merged_or_archived}</td><td>{p.failed}</td></tr>"
        for p in brief.wave_pulse
    ) or "<tr><td colspan=\"7\" class=\"empty-cell\">No active wave tasks in this window.</td></tr>"

    drift_html = ""
    if brief.drift_summary:
        findings = brief.drift_summary.get("findings") or []
        drift_items = "".join(
            f"<li><strong>[{esc(f.get('kind', ''))}]</strong> <code>{esc(f.get('project', ''))}</code> - {esc(f.get('detail', ''))}</li>"
            for f in findings
        ) or "<li>Zero drift - North Star and project STATUS files match git reality.</li>"
        drift_html = (
            f"<section><h2>4. Architecture & Context Freshness ({len(findings)} drift findings across "
            f"{brief.drift_summary.get('repo_count', 0)} repos)</h2><ul class=\"drift\">{drift_items}</ul></section>"
        )

    total_call = len(brief.needs_your_call) + len(brief.blocked_tasks)
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>PITLOOP Executive Catch-Up</title>"
        "<style>:root{color-scheme:dark;--bg:#0f1115;--panel:#171a21;--border:#2a2f3a;--ink:#e6e9ef;--muted:#9aa2b1;--teal:#6ad1c9;--amber:#ebb667}"
        "body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:var(--bg);color:var(--ink);max-width:980px;margin:32px auto;padding:0 20px;line-height:1.5}"
        "header{display:flex;justify-content:space-between;align-items:baseline;border-bottom:1px solid var(--border);padding-bottom:12px;margin-bottom:24px}"
        "h1{font-size:20px;margin:0}h2{font-size:14px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:26px 0 10px}"
        ".sub{color:var(--muted);font-size:13px}.card{background:var(--panel);border:1px solid var(--border);border-left:3px solid var(--amber);border-radius:8px;padding:14px 16px;margin-bottom:10px}"
        ".meta{font-size:12px;color:var(--amber);margin-bottom:4px}.title{font-weight:600;margin-bottom:8px}"
        ".opts{display:flex;gap:20px;font-size:13px;margin-bottom:8px;flex-wrap:wrap}.rec{font-size:12px;color:var(--muted)}"
        ".empty{background:var(--panel);border:1px solid var(--border);border-radius:8px;padding:14px 16px;color:var(--teal);font-size:14px}"
        "table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--border);border-radius:8px;overflow:hidden;font-size:13px}"
        "th,td{text-align:left;padding:10px 12px;border-bottom:1px solid var(--border);vertical-align:top}th{color:var(--muted);font-weight:500;font-size:12px}"
        "code{background:#101319;padding:2px 6px;border-radius:4px;font-size:12px;color:var(--teal)}.pill{background:#1e2633;padding:2px 8px;border-radius:99px;font-size:11px}"
        ".empty-cell{color:var(--muted);font-style:italic}ul.drift{background:var(--panel);border:1px solid var(--border);border-radius:8px;padding:14px 18px 14px 34px;font-size:13px}</style>"
        f"</head><body><header><h1>PITLOOP 90-Second Catch-Up</h1><div class=\"sub\">Window: last {brief.since_hours:g}h · Generated {esc(brief.generated_at)} · Undo: pitloop decision undo --id &lt;ID&gt;</div></header>"
        f"<section><h2>1. Needs Your Call ({total_call})</h2>{call_cards}</section>"
        f"<section><h2>2. Decided While Away ({len(brief.decided_while_away)})</h2><table><thead><tr><th>ID</th><th>Decider</th><th>Scope</th><th>Decision</th><th>One-Line Undo</th></tr></thead><tbody>{away_rows}</tbody></table></section>"
        f"<section><h2>3. Wave Pulse</h2><table><thead><tr><th>Project</th><th>Running</th><th>Held</th><th>Ready</th><th>Needs You</th><th>Done</th><th>Failed</th></tr></thead><tbody>{pulse_rows}</tbody></table></section>"
        f"{drift_html}</body></html>\n"
    )
