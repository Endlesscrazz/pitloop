# 02 · Adoption, Portable Profile and Topology

> **Status:** Redline v5, 2026-12-06 · **Goal:** adopt any existing setup without breaking it, then make that setup travel.

---

## 1. Two ways in

```bash
# A. You already have a setup on this machine: adopt it
pitloop init                 # detect, report, change nothing
pitloop init --apply         # write only what you approved

# B. New machine: bring your profile
pitloop init --from git@github.com:<user>/my-agent-profile.git
pitloop doctor --fix
```

Path A comes first in the product and in the docs. Most users arrive with a working setup.

### Hard invariants

1. **Adoption is read-only until you approve.** The first `init` writes one report and nothing else.
2. **No role is assumed.** The tool works with one agent and no hierarchy.
3. **No hardcoded home or repo paths** in any committed file. Paths use tokens: `${HOME}`, `${WORKSPACE_ROOT}`, `${PROJECT_ROOT}`, `${CACHE_DIR}`.
4. **Idempotent.** A second run produces the same state and never overwrites secrets or active worktrees.
5. **Secrets stay out of Git.** `init` checks that each harness is signed in and reports what is missing.
6. **Graceful degradation.** A missing harness falls back through your tier map with a one-line notice.
7. **Reversible.** Every write has a backup. `pitloop eject` removes only what the ownership record lists.
8. **A clean tree stays clean.** `sync` never changes a tracked file without approval.

---

## 2. What adoption detects

| Found on your machine | What `pitloop` does |
|---|---|
| `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `.cursor/rules` | Leaves them in place as the source. Adds one fenced block for managed text. Copies nothing into the profile unless you ask, because a copy leaves two versions that drift. Asks which file is canonical when they differ. |
| A canonical rules folder such as `~/.agents/` | Uses it as the source. This is one supported layout, not a requirement. Claude Code does not read such a folder itself, so it always needs the compile step. |
| Hooks and guards in harness settings | Lists them. Leaves them in place. Merges its own entries into the shared file and keeps every key it does not know. Never creates a settings file only to hold an empty entry. |
| Skills and commands | Indexes them for deterministic `<15ms` zero-LLM `skill-match` with strict active-tree isolation (`repo > tree > global`), trigger and exclusion scoring, and pointer injection via `route --with-skills`. Offers to mirror skills to other harnesses. |
| Existing worktrees and branches | Offers `--adopt` so tasks in flight keep running. |
| Another orchestrator (a board, a worktree manager) | Stays out of its way. The gate and ledger still work per branch. |
| Installed harness CLIs and sign-in state | Builds the tier map from what is present. |

Existing behaviour that helps: `harness-sync` already has a dry-run, timestamped backups, and it refuses to overwrite malformed JSON or TOML.

### Adoption rules

These come from a source reading of other tools; see `research/2026-12-04-source-study.md`.

- **An ownership record.** Pitloop records each path it writes, with a hash, in the ledger. `eject` and any delete sweep touch only those paths.
- **Parse, never execute.** Imported config, state files and hooks are read as data. Nothing found in a repository runs during adoption.
- **Hooks are scoped.** A hook Pitloop installs does nothing outside a Pitloop run.
- **Fenced by default.** In any rule file Pitloop did not create, its text goes between markers and the rest is left alone.
- **The exclude path comes from git.** It is resolved per worktree, so linked worktrees work.

---

## 3. Profile repo layout

```text
my-agent-profile/
├── profile.toml          # workspace roots, runners, hygiene defaults, failover order
├── models.toml           # hot-swappable tiers, effort, aliases, critics, routing families
├── topology.toml         # optional; absent means flat
├── guardrails.toml       # shared safety fences and pinned-plugin protection
├── worktree.toml         # env file templates, dependency bootstrap, port slots, cleanup
├── contexts/
│   ├── personal.toml     # scoped personal roots and rules (hard tree isolation)
│   └── work.toml         # scoped work roots and rules (hard tree isolation)
├── harnesses/            # optional TOML manifests for extra CLIs
├── rules/
│   ├── global.md         # compiled to every harness
│   ├── learned.md        # rules you approved through learn
│   └── projects/<name>.md
├── checks/               # deterministic checks promoted by learn
└── skills/               # shared workflow instructions
```

Hard multi-context tree isolation keeps `contexts/personal.toml` and `contexts/work.toml` strictly separate: Pitloop loads only the context matching the active workspace tree and never leaks rules, skills or paths across trees. `guardrails.toml` also declares pinned plugins and protected files that `init`, `sync` and `eject` never alter. See `pitloop-profile-architecture.html` for the full layered view.

---

## 4. `profile.toml` and hot-swappable `models.toml`

`profile.toml` holds workspace, runner, hygiene and failover settings. Model selection lives in its own hot-swappable `models.toml` so you can swap tiers, effort levels, aliases or critics without editing engine code.

```toml
# profile.toml
[workspace]
root = "${HOME}/projects"
worktree_dir = "${CACHE_DIR}/worktrees"

[runtime]
# First available runner wins.
macos   = ["herdr", "tmux", "headless"]
linux   = ["tmux", "container", "headless"]
windows = ["wt-wsl2", "headless"]

[hygiene]
pointer_threshold_bytes = 4096
exec_max_stdout_lines = 10
auto_clean_merged = true

[failover]
order = ["claude", "codex", "gemini"]
opposite_critic = { claude = "codex", codex = "claude", gemini = "claude" }
```

Model names below are examples. Each user edits `models.toml`; the tool ships no fixed model list and validates the file fail-closed before dispatch.

```toml
# models.toml — hot-swappable, fail-closed validated
[tiers.cheap]
claude = "<small>"
codex  = "<small>"
gemini = "<small>"

[tiers.standard]
claude = "<medium>"
codex  = "<medium>"
gemini = "<medium>"

[tiers.frontier]
claude = "<large>"
codex  = "<large>"
gemini = "<large>"

[effort.low]
claude = "low"
codex  = "low"

[effort.high]
claude = "high"
codex  = "high"

[aliases.fast]
harness = "codex"
tier = "cheap"

[aliases.deep]
harness = "claude"
tier = "frontier"

[critics.preferred]
claude = "codex/standard"
codex  = "claude/standard"
gemini = "claude/standard"

[critics.adversarial]
claude = "codex/frontier"
codex  = "claude/frontier"

[routing]
allowed_subagent_families = ["claude", "codex", "gemini"]
```

---

## 5. Topology is data, and optional

With no `topology.toml` the tool is **flat**: you work in one session and cut verified tasks from it.

```toml
# topology.toml — optional
preset = "flat"        # built-ins: "flat" | "pair"; anything else is your own
```

| Preset | Shape | For |
|---|---|---|
| `flat` (default) | One session plus verified tasks | Everyone on day one |
| `pair` | One planner that spawns workers | A developer who wants one level of delegation |
| Custom | Any roles you define | Your own structure |

Roles are rows in a file, not code:

```toml
[[role]]
name = "lead"
tier = "frontier"
can_spawn = ["worker"]
permissions = "orchestrate-only"
status_view = "all"

[[role]]
name = "worker"
tier = "standard"
isolation = "worktree"       # or "container"
verify_before_review = true
critic = "opposite-family"
autofix_max_rounds = 2
```

**Example profiles.** The repo ships `profiles/examples/`. One of them is the author's three-level fleet (master planner, project planners, executors). It is an example to copy, not a default.

**Code work this needs.** Role names and layout are personal in three places today:

- The Claude Code mod infers the role from the folder path, with one special case for a personal folder name.
- The executor pool matches a fixed tab label.
- A config key is named for one specific role.

All three move to `topology.toml`. The rule source path, the third personal item in doc 01, moves to `profile.toml`.

---

## 6. Rule compiler (`pitloop sync`)

AGENTS.md is an open standard. The compiler writes one shared source and thin bridges, not four copies.

### 6.1 Two scopes, and a clean working tree

`sync` never makes a clean working tree dirty without your say.

| Scope | Where it compiles | Effect on the repo |
|---|---|---|
| **User-global rules** (`rules/global.md`, `rules/learned.md`) | User-level harness paths in your home folder | None. No repo file changes. |
| **Repo-local personal rules** (`rules/projects/<name>.md`) | Paths listed in `.git/info/exclude` | None. Git does not see them. |
| **Shared team rules** | Tracked files in the repo | Only with `sync --commit`, and only after a diff you approve. |

This matters most with parallel worktrees: a compiled file that shows in `git status` gets committed by accident or triggers editor reloads. The review of 2026-12-04 reports this as a known complaint against rule-sync tools; we did not verify the reports, and the rule holds either way.

### 6.2 What each harness reads

| Harness | Reads `AGENTS.md` | Source |
|---|---|---|
| Claude Code | Only when no `CLAUDE.md` or `CLAUDE.local.md` exists in the working folder or above it. Needs a recent version. A setting can load both files. It does not read anything under a `.agents/` folder. | Claude Code docs, memory page, read 2026-12-04 |
| Codex CLI | Yes, as its main rule file | Review of 2026-12-04; not verified here |
| Gemini CLI, Antigravity | Directly or through config | Review of 2026-12-04; not verified here |

So when a repo already has a `CLAUDE.md`, writing `AGENTS.md` is not enough. `sync` offers a small managed bridge block inside `CLAUDE.md` that imports `AGENTS.md`. It writes the block only with approval.

Docs describe intended behaviour. Before the compiler is coded, session S3 runs a live probe against each installed harness and commits the result.

### 6.3 Outputs

| Source | Output |
|---|---|
| `rules/global.md` + `rules/learned.md` + project rules | `AGENTS.md` as the shared base, in the scope chosen above |
| The same | A bridge for each harness that needs one, per the probe |
| `checks/` | Verifier checks: enforced, zero prompt tokens |
| `harnesses/*.toml` | Entries in the harness registry |
| Hooks and guards | Marked entries in each harness's settings |

### 6.4 Compiler rules

- Managed text sits inside a marked block. Text outside the block is never touched. This is new: today the sync writes whole files with a backup.
- `sync --dry-run` is the default in the first week after adoption.
- A conflict between the profile and a hand edit stops the sync and shows a diff.
- `sync --check` writes nothing and exits 1 when outputs are out of date.

---

## 7. Operating systems and runners

| Platform | Install | Default runner | Fallback | Release |
|---|---|---|---|---|
| macOS | Homebrew tap or `uv tool install` | Herdr panes or `tmux` | Headless | v1.0 (headless first, Herdr optional); `tmux` in v1.2 |
| Linux | `uv tool install` or `pipx` | `tmux` or container | Headless | v1.0 headless; `tmux` in v1.2 |
| Windows | `uv tool install`, `winget` | Windows Terminal with WSL2 | Headless | v1.3 |

**Status surface.** The optional two-tier `pitloop-mod` surfaces live state inside Claude Code without cluttering worker panes:

- **Master planner:** always-on goal progress strip (`merged/planned`).
- **Project planner:** silent when calm; auto-appears on `needs_you` or `failed`; auto-clears once resolved.
- **Executor:** hidden.

Every non-Claude harness and terminal gets full parity through `pitloop status` (and `pitloop status --watch`), reading the same rollback-safe `goals` rollup and `state.json`. Few new users have Herdr, so headless plus this view must be a good first experience on its own.

**Portability work, from the code.** There are no `fcntl` locks to replace. The real items are:

- Process-group signals (`os.killpg` and new sessions) at 5 sites across `autofix.py` and `doctor.py`. Windows needs job objects or a tree kill.
- The Herdr runner is the most used path. Headless and `tmux` must reach parity.
- Hook commands assume a POSIX shell.
- All paths go through `pathlib`; binaries through `shutil.which`.
