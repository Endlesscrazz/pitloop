# Frozen Phase 1 Contracts

## 1. Runtime File Locations (Outside Git)
- SQLite database: `$OCX_DB_PATH` or `~/.local/share/ocx/ocx.db`
- Atomic UI snapshot: `$OCX_STATE_PATH` or `~/.local/share/ocx/state.json`
- Legacy logs directory: `$OCX_LOGS_DIR` or `~/.claude/logs`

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
      "executor": "sonnet",
      "model": "claude-sonnet-5-5",
      "worktree": "/abs/path/to/worktree",
      "herdr_pane_id": "w1:p5",
      "herdr_agent": "claude",
      "herdr_state": "working",
      "review_rounds": 1,
      "last_review_lane": "gpt",
      "last_event_at": "2026-12-01T21:34:45Z",
      "elapsed_sec": 240,
      "summary": "running (sonnet) · 1 review"
    }
  ]
}
```

## 3. Deterministic State Precedence
1. `failed`: latest dispatch run exited non-zero (`exit_code != 0`) and no newer active start or working Herdr pane exists.
2. `needs_you`: linked live Herdr pane has `agent_status == "blocked"`, OR task has `review_rounds >= 3` without a clean attest (`exit_code == 0`) after the latest review launch, OR an active override/blocker flag exists.
3. `running`: linked live Herdr pane has `agent_status == "working"`, OR latest dispatch has `start` with no matching `exit` (and worktree exists on disk).
4. `ready_to_merge`: latest dispatch exited `0` (or live Herdr pane is `done`/`idle` on a worktree), worktree exists on disk, and either a clean attest (`exit_code == 0`) exists or `tier == 1`.
5. Tasks whose worktree path no longer exists on disk and have no live Herdr pane are considered archived and excluded from active `tasks[]`.

## 4. Herdr CLI JSON Schema (Verified on Herdr v0.9.3)
`herdr agent list` returns:
```json
{
  "id": "cli:agent:list",
  "result": {
    "agents": [
      {
        "agent": "claude",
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

## 5. Phase 2 Event-Driven State Machine & Contracts
- `tasks` and `task_events` tables in `ocx.db` are the primary source of truth for managed OCX v2 tasks.
- Every state mutation (`cut`, `run`, `event`, `clean`) writes SQLite and atomically publishes `state.json` immediately — no background polling daemon is required.
- Legal lifecycle states: `queued`, `running`, `verifying`, `reviewing`, `ready_to_merge`, `needs_you`, `failed`, `archived`.
- `archived` is terminal and excluded from active `state.json` output.
- Worktree path convention: `<repo_root>/.claude/worktrees/<task_id>` on branch `ocx/<task_id>`.
- Contract file stored beside worktree: `<repo_root>/.claude/worktrees/<task_id>.ocx.json` and prompt `<repo_root>/.claude/worktrees/<task_id>.prompt.md`.
