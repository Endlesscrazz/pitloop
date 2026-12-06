# OCX v2 Architecture

OCX sits between the human architect and replaceable coding harnesses.

## Four Strict Boundaries
1. **Claude Code Mod (`mod/ocx-mod/`)**: Zero-token TypeScript UI rendered in Claude Code's `AbovePrompt` band. Reads `~/.local/share/ocx/state.json`. Never runs agents, never writes SQLite, never injects prompt text.
2. **OCX Control Plane (`src/ocx/`)**: Python 3.11+ package (standard library + `sqlite3`). Owns log/run ingestion, task state machine, git worktree contracts, layered verification, and routing telemetry.
3. **Terminal Runtime (`Ghostty + Herdr`)**: Owns panes, tabs, agent detection (`working`, `blocked`, `done`, `idle`), and pane focus (`herdr agent focus` / `herdr pane focus`). Optional: OCX degrades cleanly when Herdr is absent.
4. **Coding Harnesses (`Claude Code`, `Codex`)**: Execute tasks inside isolated git worktrees and perform read-only opposite-family diff reviews.
