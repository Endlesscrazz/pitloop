# Quota failover

Use this page to see how Pitloop switches coding tools when one tool runs out of quota.
Pitloop treats the limit as a property of a provider family, not of one tool.
The settings and commands below work with any registered tool.
See [`README.md`](../README.md) for the quick start and [`docs/CAPABILITIES.md`](CAPABILITIES.md) for what each test proves.

### Quota failover settings

`pitloop loop start` reads `defaults.failover_executors`, `defaults.failover_cooldown_sec` and `PITLOOP_FAILOVER_COOLDOWN_PATH`. When a worker hits a quota error, it records a cooldown for that provider family and skips cooling-down families before it launches workers. If `--failover`, `goal.toml` and `defaults.failover_executors` are all unset, `pitloop loop start` switches to another installed registered tool where it used to park.

`pitloop loop start` and headless `pitloop run --backend subprocess --wait` switch tools automatically. They switch only when a worker exits with a non-zero exit code and its final lines (the last 5 non-empty lines, at most 500 characters) contain one of these phrases, in any letter case: `429`, `rate limit` (spaces, hyphens or underscores between the words), `quota exceeded`, `too many requests`, `usage limit`. No tool's live limit output has been verified. Detection is tested against synthetic captured output shapes only, so a tool that words its limit message differently is not detected.

Every other launch is manual: `--pool`, `inplace`, `herdr`, `tmux`, `container`, and detached `--backend subprocess` (without `--wait`). For those launches, mark the tool yourself with `pitloop cooldown mark <tool>`. Each later `pitloop run` then skips that tool before it launches.

When headless `pitloop run --backend subprocess --wait` switches tools after a worker exit:

- It records an automatic cooldown for the provider family of the tool that failed.
- It checks the task budget and the goal stop again before it starts the replacement. If either refuses, it starts nothing and parks the task in `needs_you`.
- The replacement works in the same worktree and receives a short takeover notice at the top of its prompt. The prompt file on disk is not changed.
- The switch uses no review round and keeps the same attempt. The task records the replacement tool and model.
- If every candidate fails on quota, the task parks cleanly in `needs_you`, the command prints the earliest expiry and the clear command, and it exits with code `1`.
- It never switches when the worker exits with code `0`, even if the last lines mention a limit, and never after Ctrl-C (exit code `130`).
- With `--json`, the worker's own stdout goes to stderr so that stdout stays one JSON object and no worker output is dropped. The JSON gains a `failover` block (and `failovers` when more than one switch happened).
- If the task contract is amended while the run is in flight, the run writes nothing to the task, exits with code `1`, reports the worker exit code, and names `pitloop event <task> needs_you --project <project>` to recover the row.

Capture is on for every `--backend subprocess --wait` run. `--backend subprocess --wait` captures worker stdout and stderr over pipes, so the worker does not see a terminal/TTY, even when no fallback tool is available. The run still detects quota, records the automatic cooldown and parks the task in `needs_you`. Detached `--backend subprocess` without `--wait` does not capture and inherits caller streams directly. Every interactive backend (`--pool`, `inplace`, `herdr`, `tmux`, `container`) leaves capture off.

```json
{
  "defaults": {
    "failover_executors": ["tool-a", "tool-b", "tool-c"],
    "failover_cooldown_sec": 1800
  }
}
```

- `defaults.failover_executors` (optional): the executors to try, in your order. Each name must be a registered harness. Spaces around a name are trimmed. Repeats are dropped. If you leave it out, the default chain uses your registered, installed harnesses in your configuration order, minus the failing provider family, with the resolved reviewer placed last. Pitloop has no built-in vendor preference.
- `defaults.failover_cooldown_sec` (optional, default `1800`, 30 minutes): how long a provider family stays skipped after a quota error or a manual mark without `--ttl`. It must be a positive integer.
- `PITLOOP_FAILOVER_COOLDOWN_PATH` (optional; `OCX_FAILOVER_COOLDOWN_PATH` still works): the cooldown file. By default it sits in the active workspace profile, next to the active override file.

Cooldown commands:

- `pitloop cooldown mark <tool> [--ttl 45m|2h|1d|seconds] [--reason text]` marks the provider family of `<tool>` as out of quota. Every registered tool that shares that provider is benched with it, and the command lists them all. A mark always expires: `0` and `never` are refused.
- `pitloop cooldown clear <tool>` clears that family. `pitloop cooldown clear --all` clears every mark. Both list the families and tools they cleared.
- `pitloop cooldown status` lists each active mark with its tools, executor, source (`manual` or `automatic`), reason and expiry. `pitloop status` (with a `tools=` list of every benched tool) and the MCP `pitloop_status` tool show the same marks, also when no task is active.
- `pitloop run` honors active marks before it launches, on every backend, with `--pool` and with `--dry-run`. It picks the replacement with the same chain rules as the loop and prints one line on stderr that names the clear command. `--json` output gains a `failover` block. The replacement tool and its model are saved on the task, so `pitloop review` and `pitloop_gate` pick a reviewer from another provider than the tool that really ran. An active `pitloop use` override is not changed on disk, and its model never moves to the replacement. When every candidate is cooling down, `pitloop run` stops before any launch and names the earliest expiry and the clear command.

Detection limit: automatic detection checks only the final tail of the output. That is the last 5 non-empty lines (at most 500 characters) of `stderr`, and of `stdout` when the worker exits with a non-zero exit code. An early rate-limit warning followed by an ordinary crash never switches tools. A real quota error followed by more than five lines of later traceback is also missed: the task parks as before and does not switch. A successful exit never switches.

Boundaries:

- One cooldown per provider family, not per account. Marking one tool benches every tool that shares its provider. Switching between accounts of one provider is a separate follow-up.
- Cooldowns steer executors only. They never pick or block a reviewer.
- `autofix` is out of scope for quota failover.
- A manual or non-waited `pitloop run` launch (see the list above) does not detect a quota error, so a launch that fails on quota stays failed until you mark the tool and run again. For the two automatic launches, detection depends on the tool printing one of the listed phrases in its final lines before a non-zero exit.
- `--failover` and `goal.toml` `failover_executors` keep your exact order. `defaults.failover_executors` keeps your order but drops tools that are not installed. `pitloop loop start --dry-run --json` shows `failover_mode` and, for an unset chain, `derived_failover_chains`.

---

## Related pages

- [`docs/PROFILES.md`](PROFILES.md): where `defaults.*` settings live in a portable profile.
- [`docs/ARCHITECTURE.md`](ARCHITECTURE.md): how the loop, the ledger and the worktrees fit together.
