# Pitloop Storage & State Contracts

## 1. Runtime File Locations (Outside Git)
- SQLite database: `$PITLOOP_DB_PATH` (default `~/.local/share/pitloop/profiles/<name>/pitloop.db` for migrated profiles; `~/.local/share/ocx/ocx.db` when unmigrated; see [MIGRATION.md](MIGRATION.md))
- Atomic UI snapshot: `$PITLOOP_STATE_PATH` (beside the active profile database as `state.json`)
- Legacy `OCX_*` environment aliases remain accepted until `M11` removal in `v1.7.0`; conflicting `PITLOOP_*`/`OCX_*` pairs are refused before opening any store.

## 2. `state.json` v1 Schema
```json
{
  "version": 1,
  "updated_at": "2026-12-01T21:45:00Z",
  "counts": {
    "needs_you": 1,
    "ready_to_merge": 1,
    "running": 2,
    "failed": 0
  },
  "tasks": [
    {
      "task_id": "task-001",
      "project": "repo-alpha",
      "state": "running",
      "executor": "tool-a",
      "model": "model-standard",
      "worktree": "/abs/path/to/worktree",
      "herdr_pane_id": "w1:p5",
      "herdr_agent": "tool-a",
      "herdr_state": "working",
      "review_rounds": 1,
      "last_review_lane": "tool-b",
      "last_event_at": "2026-12-01T21:34:45Z",
      "elapsed_sec": 240,
      "summary": "running (tool-a) · 1 review"
    }
  ]
}
```

## 3. Deterministic State Precedence
1. `failed`: latest dispatch run exited non-zero (`exit_code != 0`) and no newer active start or working terminal pane exists.
2. `needs_you`: linked live pane has `agent_status == "blocked"`, OR task has reached its review round cap without a clean verification after the latest review launch, OR an active override/blocker flag exists.
3. `running`: linked live pane has `agent_status == "working"`, OR latest dispatch has `start` with no matching `exit` (and worktree exists on disk).
4. `ready_to_merge`: latest dispatch exited `0` (or live pane is `done`/`idle` on a worktree), worktree exists on disk, and either a clean verification (`exit_code == 0`) exists or `tier == 1`.
5. Tasks whose worktree path no longer exists on disk and have no live pane are considered archived and excluded from active `tasks[]`.

## 4. Optional Terminal Runtime JSON Schema (Herdr)
`herdr agent list` returns:
```json
{
  "id": "cli:agent:list",
  "result": {
    "agents": [
      {
        "agent": "tool-a",
        "agent_status": "working",
        "cwd": "/abs/path/to/worktree",
        "foreground_cwd": "/abs/path/to/worktree",
        "pane_id": "w1:p39",
        "tab_id": "w1:t1",
        "workspace_id": "w1",
        "focused": false,
        "terminal_title_stripped": "repo task-001"
      }
    ]
  }
}
```

## 5. Event-Driven State Machine & Worktree Contracts
- `tasks` and `task_events` tables in the SQLite ledger are the primary source of truth for managed Pitloop tasks.
- Every state mutation (`cut`, `run`, `event`, `clean`) writes SQLite and atomically publishes `state.json` immediately — no background polling daemon is required.
- Legal lifecycle states: `queued`, `running`, `verifying`, `reviewing`, `ready_to_merge`, `held`, `needs_you`, `failed`, `archived`.
- `archived` is terminal and excluded from active `state.json` output.
- Default branch convention: `pitloop/<task_id>` (existing legacy `ocx/<task_id>` branches remain tracked and merge normally).
- Worktree path convention: `<repo_root>/.claude/worktrees/<task_id>`, with contract metadata `<task_id>.ocx.json` and prompt `<task_id>.prompt.md` stored beside the worktree.
