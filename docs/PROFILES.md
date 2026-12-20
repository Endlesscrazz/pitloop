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
| `guardrails.toml` | Shared safety fences, plus pinned plugins and protected files that `init`, `sync` and `eject` never change. A template file today. |
| `topology.toml` | How you run workers: `headless`, `tmux` or `herdr`. A template file today. |
| `worktree.toml` | Per-worktree setup: linked `.env` files, cache bootstrap and a port offset. A template file today. |

`guardrails.toml`, `topology.toml`, `worktree.toml` and the rollover hook JSON are `template_only`.
Pitloop does not compile them into runtime config yet. The runtime reports models, rules and skills separately when your source profile has them.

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
