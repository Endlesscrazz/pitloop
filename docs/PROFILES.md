# Core and profiles

Pitloop keeps a hard line between **core** and **profile**.

- **Core** is the Python package. It is general and vendor-neutral. It has no personal paths, no preferred vendor and no private rules.
- **A profile** is a small folder of config files that you own. It holds your tool choices, model tiers, guardrails and layout.

This split lets you carry one setup between machines and teams without changing Pitloop itself.
It also keeps the core free of anyone's private details.

## What goes where

| In core (this repository) | In your profile (your own repository) |
|---|---|
| The task state machine and the SQLite ledger | Which tools you have installed and trust |
| Stage 1 `verify` and Stage 2 `review` | Which model each tool uses at each tier |
| Loop circuit breakers and failover logic | Your failover order and cooldown length |
| Generic hooks and guardrail checks | Your safety fences, pinned plugins and house rules |
| Starter presets (`solo`, `team`, `fleet`) | Your own topology and worktree setup |

## Profile files

| File | Purpose |
|---|---|
| `profile.toml` | Names the profile and controls what Pitloop adopts. |
| `models.toml` | Maps each tool to a model for each tier (`default`, `cheap`, `standard`, `frontier`). |
| `guardrail_rules.toml` | Live rule text for the subagent tier guard and the pool-pane message. Loaded beside `config.json`. |
| `workflow.toml` | Live workflow text and paths: rollover wording, token roots, topology labels, skill folders and architecture sync. Loaded beside `config.json`. |
| `guardrails.toml` | Shared safety fences, plus pinned plugins and protected files that `init`, `sync` and `eject` never change. A template file today. |
| `topology.toml` | How you run workers: `headless`, `tmux` or `herdr`. A template file today. |
| `worktree.toml` | Per-worktree setup: linked `.env` files, cache bootstrap and a port offset. A template file today. |

`guardrails.toml`, `topology.toml`, `worktree.toml` and the rollover hook JSON are `template_only`.
Pitloop does not compile them into runtime config yet. The runtime reports models, rules and skills separately when your source profile has them.

`guardrail_rules.toml` and `workflow.toml` are different. Pitloop reads them live, from the folder that holds the active `config.json`.
Do not confuse `guardrails.toml` (template only) with `guardrail_rules.toml` (live).

Neither live file has an `enabled` switch. `config.json` is the only on/off authority.
For example, `guardrails.subagent_tier_enabled` in `config.json` turns the subagent tier guard on or off. The rules file only supplies its text.
An `enabled` key in either file is ignored and reported as a diagnostic.

## `guardrail_rules.toml`

The file has two tables. Unknown tables and keys are ignored and reported as diagnostics. They never cause an error, so a newer profile never locks you out.

```toml
[pool_panes]
deny_reason = "Text shown when something tries to close an executor pool pane."   # optional

[subagent_tier.patterns]    # regex strings; put flags inline, such as (?i)
frontier_reason = '...'
standard_reason = '...'
routine_description = '...'
judgment_description = '...'
malformed_model = '...'
frontier_model = '...'
cheap_model = '...'

[subagent_tier.rules]       # names of subagent types and model aliases
invoke_subagent_exempt_types = ["..."]
invoke_subagent_require_explicit_model = true
invoke_subagent_block_self_type = "..."
invoke_subagent_restricted_research_type = "..."
invoke_subagent_restricted_research_models = ["..."]
claude_frontier_exempt_prefixes = ["..."]
claude_fork_type = "..."
claude_inheriting_types = ["..."]
claude_explore_type = "..."
claude_general_types = ["..."]
claude_lens_prefix = "..."

[subagent_tier.messages]    # one deny message per branch
invoke_explicit_model = "..."
invoke_block_self = "..."
invoke_restricted_research = "..."
malformed_model = "..."
frontier_reason_required = "..."
routine_fork = "..."
explicit_model_required = "..."
routine_explore = "..."
routine_lens = "..."
```

Rules for the `subagent_tier` tables:

- If you have a `[subagent_tier]` table, all three sub-tables (`patterns`, `rules`, `messages`) are required, and every key in them is required.
- Strings must be non-empty. Lists must hold only strings. `invoke_subagent_require_explicit_model` must be a boolean.
- Every pattern must compile as a regex.
- `[pool_panes]` is optional. A missing or empty `deny_reason` falls back to the core message.

**Bounded fail-closed.** If `guardrail_rules.toml` is missing, is invalid TOML, or breaks any rule above, Pitloop treats the tier rules as unusable.
While `subagent_tier_enabled` is true, it then denies subagent calls only. The deny message names the file, the problem and the fix.
Every other tool keeps working under its normal guards. This includes reading, editing or writing the rules file, so you can always repair it.
To turn the check off instead, set `subagent_tier_enabled` to false in `config.json`. A disabled guard needs no rules file.

## `workflow.toml`

The file has five optional tables. Every key is optional. Values are strings or lists of strings.

| Table | Keys |
|---|---|
| `[rollover]` | `generic_role_tokens`, `request_handoff_template`, `resume_nudge_template`, `session_start_prefix_template`, `fallback_warning_template`, `fallback_next_actions` |
| `[tokens]` | `codex_sessions_dirs`, `projects_subroots` |
| `[topology]` | `default_actor` (default `planner`), `recommendation_label` (default `Planner recommends`) |
| `[skills]` | `global_dir`, `canonical_dir` |
| `[arch_sync]` | `status_filename`, `north_star_path`, `project_dirs`, `extra_project_subdirs` |

Pitloop degrades to neutral defaults, never to an error:

- A missing or unreadable file gives all-default values and one diagnostic.
- A value of the wrong type is replaced by its default, with a diagnostic.
- An unknown table or key is ignored, with a diagnostic. Hooks keep running.
- `rollover.handoff_dirs` is not a `workflow.toml` key. `config.json` `rollover.handoff_dirs` is the only handoff authority.

## Example profiles

Two complete, synthetic profiles live in [`examples/profiles/`](../examples/profiles/):

- `solo`: `profile.toml`, `models.toml`, `guardrail_rules.toml` and `workflow.toml` for one planner.
- `fleet`: the same files plus `topology.toml`, for a multi-planner fleet. Its `guardrail_rules.toml` reproduces every recorded subagent tier decision.

Both load with no errors and no diagnostics. Copy a folder, then replace the made-up names with your own.

## Checking a profile for private details

A test (`tests/test_profile_examples_hygiene.py`) keeps the examples synthetic: no home paths, no real pane IDs and no private terms.
The wider coupling guard works in two parts:

- Public CI runs the synthetic self-test only. It holds no private terms.
- A local pre-landing run sets `PITLOOP_COUPLING_DENYLIST_FILE` to your own private denylist and records the clean scan output.

## A synthetic example

This example uses made-up names. Replace them with your own.

```toml
# models.toml: one table per registered tool, one model per tier
[tiers.tool-a]
default = "model-medium"
cheap = "model-small"
standard = "model-medium"
frontier = "model-large"
```

```json
{
  "defaults": {
    "failover_executors": ["tool-a", "tool-b"],
    "failover_cooldown_sec": 1800
  }
}
```

The second block is the quota failover setting. See [`docs/QUOTA-FAILOVER.md`](QUOTA-FAILOVER.md).

## Create, inspect and remove a profile

```bash
pitloop profile presets                                          # list solo, team and fleet presets
pitloop profile init ./my-profile --preset solo --runtime headless              # preview only
pitloop profile init ./my-profile --preset solo --runtime headless --apply      # write the files
pitloop profile status
pitloop profile eject                                            # restore the exact bytes from before adoption
```

- Without `--apply`, `profile init` and `profile sync` only preview.
- Pitloop writes inside fenced blocks and stores a SHA-256 backup of each file it replaces. `eject` restores them.
- Paths in profile files use tokens such as `${HOME}` and `${WORKSPACE_ROOT}`. They expand against the target home, never the host home.
- Keep secrets out of the profile. It is meant to live in a Git repository.
- To bring a profile to a new machine, run `pitloop init --from <git-url>`. It previews first. Add `--apply` to write.

Coming from an older OCX home? See [`docs/MIGRATION.md`](MIGRATION.md).
