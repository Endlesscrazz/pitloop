# Landscape probe · 2026-12-04

**Method.** Star counts, licenses and last-push dates come from the public GitHub REST API (`/repos/<owner>/<name>`), read on 2026-12-04. Feature notes come from each project's README on the same day. No tool was installed or run. Treat feature notes as the project's own description.

| Project | Stars | License | Last push | README says |
|---|---:|---|---|---|
| openai/codex-plugin-cc | 35,701 | Apache-2.0 | 2026-07-08 | Codex review and adversarial review from inside Claude Code; advisory |
| BloopAI/vibe-kanban | 28,911 | Apache-2.0 | 2026-12-01 | Board for coding agents; human reviews diffs, opens PRs |
| OrchestratorInc/agent-orchestrator | 15,461 | Apache-2.0 | 2026-12-04 | Fleet from task to merged PR; CI failures and review comments return to the worker |
| mindfold-ai/Trellis | 15,210 | AGPL-3.0 | 2026-09-29 | Specs, tasks and memory in the repo; a check sub-agent runs lint, types and tests |
| max-sixty/worktrunk | 12,938 | Apache-2.0 | 2026-12-04 | Git worktree CLI for parallel agents |
| BeehiveInnovations/pal-mcp-server | 11,879 | custom | 2026-11-23 | Multi-model consults and reviews through MCP |
| snarktank/ralph | 22,403 | MIT | 2026-02-02 | A short shell loop: a fresh agent run per iteration until a story file is done |
| frankbria/ralph-claude-code | 9,744 | MIT | 2026-12-05 | An autonomous loop for Claude Code with a circuit breaker and rate limiting |
| kunchenguid/no-mistakes | 9,338 | not read | 2026-12-04 | Local git proxy: review, test, docs, lint, then push and PR; safe fixes applied, the rest escalated |
| kunchenguid/firstmate | 9,306 | MIT | 2026-12-05 | An "agent distro": talk to one lead agent that spawns a crew in worktrees, supervises with a zero-token watcher, and returns PRs or reports |
| smtg-ai/claude-squad | 8,924 | AGPL-3.0 | 2026-11-13 | Terminal manager for several agents |
| dagger/container-use | 4,113 | Apache-2.0 | 2026-12-03 | Container environments for agents |
| RunMaestro/Maestro | 3,661 | AGPL-3.0 | 2026-12-04 | Desktop command center for agents |
| raine/workmux | 3,117 | MIT | 2026-12-01 | Worktrees plus tmux |
| intellectronica/ruler | 3,008 | MIT | 2026-11-22 | One rule source compiled to many agents |
| kenn-io/roborev | 1,834 | MIT | 2026-12-04 | Background review of every commit; a refine loop fixes until reviews pass |
| dyoshikawa/rulesync | 1,687 | MIT | 2026-12-04 | Import and generate rule files across tools |
| fulcrumresearch/quibbler | 446 | MIT | 2025-11-24 | Background critic through hooks or MCP |
| neiii/bridle | 443 | MIT | 2026-11-07 | Profile switcher for harness configs |
| knowsuchagency/fulcrum | 88 | not stated | 2026-08-26 | Command center with isolated worktrees |
| txtx/axel | 21 | not stated | 2026-02-05 | macOS app and CLI over tmux and worktrees |

**Corrected after the source study.** The first version of this note said no review loop stated a round cap or a receipt. A source reading found caps that default to unlimited, advisory or high, and one attestation record; see `2026-12-04-source-study.md`. No project studied scores the reviewer or forces a different vendor.

**Not verified.** Whether each harness reads AGENTS.md natively; secondary sources disagree for some.
