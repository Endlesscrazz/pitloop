# Pitloop capabilities: `v1.6` – `v1.7-dev` offline proof

This matrix covers the `v1.6.0` release and `v1.7-dev` `main` checkout (`2026-12-23`). **tested** means an offline test exercised the named operation.
**unsupported** means the current path lacks the feature. **unknown** means we lack evidence for that combination.
A fixture can prove routing or receipt handling without proving that an installed vendor CLI works.
No row certifies a live model, account, billing plan or CLI version.

The first four columns are built in. Enable each [bundled manifest](../src/pitloop/harnesses_data/) before using it.
Follow the operation links for evidence. Discovery checks registry entries. Explicit dispatch includes dry runs.
Local run requires a launch fixture. Building an argument list alone leaves execution unknown.

| Operation | Claude Code | Codex | Antigravity (agy) | Gemini CLI | Aider | OpenCode | Goose | Ollama |
|---|---|---|---|---|---|---|---|---|
| [discovery](../tests/test_v13_harness_manifests.py) | tested | tested | tested | tested | tested | tested | tested | tested |
| [explicit_dispatch](../tests/test_provider_identity.py) | tested | [tested](../tests/test_executor_trust_and_auto_mode_e2e.py) | unknown | tested | tested | unknown | unknown | unknown |
| [local_run](../tests/test_executor_trust_and_auto_mode_e2e.py) | [tested](../examples/cross-harness-demo/demo.py) | tested | unknown | [tested](../examples/cross-harness-demo/demo.py) | unknown | unknown | unknown | unknown |
| [loop_execute](../tests/test_loop_quota_failover.py) | tested | tested | unknown | unknown | unknown | unknown | unknown | unknown |
| [provider_identity](../tests/test_provider_identity.py) | tested | tested | tested | tested | tested | unknown | tested | tested |
| [critic_review](../tests/test_critic.py) | tested | [tested](../examples/cross-harness-demo/demo.py) | unknown | unknown | unknown | unsupported | unsupported | unsupported |
| [hooks](../tests/test_harness_contract_e2e.py) | tested | tested | tested | unknown | unknown | unknown | unknown | unknown |
| [lesson_delivery CLI](#lesson-delivery) | fixture-tested on named CLI/MCP paths | unknown | unknown | unknown | unknown | unknown | unknown | unknown |
| [lesson_delivery MCP](#lesson-delivery) | fixture-tested on named CLI/MCP paths | unknown | unknown | unknown | unknown | unknown | unknown | unknown |
| [lesson_delivery unattended loop](../src/pitloop/middleware.py) | unsupported | unsupported | unsupported | unsupported | unsupported | unsupported | unsupported | unsupported |
| [lesson_delivery two-home transfer](#lesson-delivery) | unsupported | unsupported | unsupported | unsupported | unsupported | unsupported | unsupported | unsupported |
| [lesson_delivery model reading](#lesson-delivery) | unknown | unknown | unknown | unknown | unknown | unknown | unknown | unknown |
| [delegation_mode](#synchronous-delegation) | tested | unknown | unknown | unknown | unsupported | unsupported | unsupported | unsupported |
| [mid_turn_peer_delivery](#synchronous-delegation) | unsupported | unsupported | unsupported | unsupported | unsupported | unsupported | unsupported | unsupported |
| [usage](../tests/test_tokens.py) | tested | tested | unknown | [tested](../tests/test_phase7_universal_harness.py) | unknown | unknown | unknown | unknown |
| [recovery](../tests/test_loop_quota_failover.py) | tested | tested | unknown | unknown | unknown | unknown | unknown | unknown |
| [worktree_sandbox_git_writes](#worktree-sandbox-git-writes) | tested | tested | unknown | unknown | unknown | unknown | unknown | unknown |
| [sandbox_browser_mcp](#sandboxed-browser-mcp-route) | tested | tested | unknown | unknown | unknown | unknown | unknown | unknown |

## v1.6 offline proof

Each row names the offline tests that exercised it. None of these rows certifies a live model, account, billing plan or live planner trial.

| Capability | Status | Evidence |
|---|---|---|
| `pitloop` command, `PITLOOP_*` settings, dual-disable of planner notification, live recipient verification | tested | [inventory](../tests/test_v16_m01_inventory.py), [launches](../tests/test_v16_m02_pitloop_launches.py), [branch defaults](../tests/test_v16_m02_branch_defaults.py), [settings](../tests/test_v16_m03_pitloop_settings.py), [planner notify](../tests/test_v16_m03_planner_notify.py) |
| Pull/lease `PlannerInbox` and durable background delegation, through an offline MCP stdio client | tested | [inbox store](../tests/test_v16_cp16c_inbox_store.py), [inbox reconcile](../tests/test_v16_cp16c_inbox_reconcile.py), [planner inbox](../tests/test_v16_cp05_cp07_planner_inbox.py) |
| Synthetic profile migration preview, WAL-aware upgrade and recovery | tested | [preview](../tests/test_v16_m04_migration_preview.py), [upgrade](../tests/test_v16_m05_profile_upgrade.py), [recovery](../tests/test_v16_m06_migration_recovery.py) |
| Honest offline evidence scoring (request trace, producer-receipt independence, diagnosis replay, reconciliation report) | tested | [16-D evidence](../tests/test_v16_cp16d_evidence.py) |
| Installed wheel outside the checkout: clean Pitloop-only workflow, `ocx` and `ocx2` aliases, synthetically upgraded home | tested | [M07 gate](../tests/test_v16_m07_installed_wheel_gate.py) |
| Live planner trials (`CP11`) | unknown | No live trial has run. |
| `mid_turn_peer_delivery` | unsupported | See the matrix above. |
| Harness combinations with no test | unknown | See the matrix above. |

## `v1.7-dev` (`main`) offline proof

Each row names the offline tests added on `main` since `v1.6.0`. None of these rows certifies a live model, account, billing plan or live planner trial.

| Capability | Status | Evidence |
|---|---|---|
| Engine package transfer (`src/ocx/` → `src/pitloop/`) with compatibility shim | tested | [M08 engine transfer](../tests/test_v17_m08_engine_transfer.py) |
| Profile-isolated token telemetry, freshness (`token_sync_meta`), and attribution status (`BL-46`, `BL-47`) | tested | [B1 profile telemetry](../tests/test_v17_b1_telemetry_isolation_and_freshness.py) |
| Universal `pitloop hook --event` predicate detection in `harness-sync` (`BL-43`) | tested | [B2a hook predicates](../tests/test_v17_b2a_harness_sync_predicates.py) |
| Named durable inbox (`send`, read-only `wait`, `pull --mark-read`, `status`) | tested | [named inbox](../tests/test_v17_inbox_send_wait.py) |
| Bounded rename-aware diff fallback for oversized review diffs | tested | [rename diff fallback](../tests/test_v17_prereq_review_rename_diff.py) |
| Inherited `PYTHONPATH` isolation in Stage 1 `verify` (`BL-14`) | tested | [verifier isolation](../tests/test_verifier.py) |
| Optional `rollover.max_context_tokens` ceiling (`BL-55`) | tested | [BL-55 ceiling](../tests/test_v17_p2_bl55_max_context_tokens.py) |
| Clean merge stamping & insights receipts, guarding `wave/*` `HEAD` | tested | [clean merge stamping](../tests/test_v17_p2_clean_merge_stamping.py) |
| Command-position secret matching (commands, redirects, runners, heredocs) | tested | [secrets command position](../tests/test_v17_p2_secrets_command_position.py) |
| Opt-in read-only git unpushed prompt footer (`BL-56`) | tested | [BL-56 git footer](../tests/test_v17_p2_bl56_git_prompt_footer.py) |
| Shunt read-bypass closure (`head`/`tail`/`sed`, cumulative cap) & native cheap reader credit (`BL-57`) | tested | [BL-57 shunt bypasses](../tests/test_v17_p2_bl57_shunt_bypasses_and_native_redirect.py) |
| Goal-to-Result autonomous loop (Changes `2`, `4`, `1`, `3`, `5`) | planned | Approved in [`PLAN.md`](../PLAN.md); implementation queued next. |

### v1.6 Behavior & Known Limits

- `build_delegate_env()` inherits the parent's global settings (`DB_PATH`, `CONFIG_PATH`, `ROLLOVER_STATE_DIR` and the toggles) under both `PITLOOP_*` and `OCX_*` names. It scrubs the parent's task and session identity.
- A real `herdr pane get` report omits `role` and `session`. Live recipient checks therefore rely on the pane ID, the agent name and an active `task_runtime_bindings` row.
  A worker with no active binding row, or an unreadable ledger, cannot be told apart from a planner by `pane get` alone. No `src/` caller passes `expected_recipient` yet.
- `pitloop outcomes --evidence-report --json` is the read-only CLI for the report. It opens the ledger `mode=ro`. An overlap pool excludes any request with a violated or unverifiable dependency.
- The 16-D scores are offline replays of persisted or synthetic records. The evidence report states every figure the ledger does not record (organic live count, destination merges, human events, migration counts) as `unknown`.
- A mode=ro read of a WAL ledger can create empty `-wal` and `-shm` files. It never changes the ledger.
- With no profile and no `PITLOOP_*` path setting, the engine still keeps state under `~/.local/share/ocx`. The M07 gate runs its Pitloop-only workflow with explicit `PITLOOP_*` paths.
- `ocx2 --version` prints the name `ocx`. Both aliases are removed in v1.7.

Loop and recovery evidence covers simulated quota failover from Claude to Codex.
[External worker loop tests](../tests/test_loop_cli_e2e.py) use a custom Python fixture.
Usage covers log parsing. It gives no guarantee of complete cost data.

## Sandboxed browser MCP route

Install and register the external browser MCP server in your harness's user configuration.
Set `defaults.browser_mcp_server` or `projects.<name>.browser_mcp_server` to its server name (for example, `playwright`).
Names must contain only letters, digits, `_`, or `-`. An empty project value inherits the default.
For Codex executors, a non-empty `executor_mcp_allowlist` also preserves that browser server.
An empty allowlist leaves all configured servers unchanged. Critics retain their explicit allowlist and gain no automatic browser access.

Restricted launches append an idempotent browser note to the actual prompt.
It directs workers to browser MCP tools for navigation, console errors, and screenshots.
It also limits local GUI startup failures to one attempt: never retry another engine or channel.
Use browser MCP or report the sandbox limit to the planner after a Mach/window-server failure.
The reusable detector classifies `Permission denied (1100)`, `_RegisterApplication` aborts, and browser closure during launch.
This is prompt guidance, not a runtime interceptor for arbitrary worker shell commands.
The route adds no OS sandbox exceptions or broader sandbox flags.

[`test_sandbox_browser_route.py`](../tests/test_sandbox_browser_route.py) covers configuration, both sides of allowlist preservation,
critic isolation, all four built-in prompt notes, exact prompt delivery hashes, repairs, crash classification, and a synthetic one-attempt worker.
Run the opt-in installed-CLI probe with `PYTHONPATH=src python3 -B tests/test_sandbox_browser_route.py --live-probe`.
It uses cached `@playwright/mcp`, a localhost HTML page, $0 localhost OpenAI/Anthropic model stubs, and temporary harness configurations.
It checks console error capture, a non-empty PNG, revert controls, synthetic stop behavior, and new macOS diagnostic reports.
Missing prerequisites or failed checks return failure; they never become skipped tests.
Use `--case route` to check advertised MCP tools without launching a browser, or `--case control --case stop` for narrower diagnostics.

Codex non-read-only browser MCP tools need explicit user configuration when `approval_policy="never"`.
In `~/.codex/config.toml`, set `default_tools_approval_mode="approve"` under `[mcp_servers.playwright]`
to approve all tools from that server, or approve individual tools:

```toml
[mcp_servers.playwright.tools.browser_navigate]
approval_mode = "approve"

[mcp_servers.playwright.tools.browser_close]
approval_mode = "approve"
```

The Codex browser probe adds only these per-tool approvals to its temporary config.
Pitloop still launches with `--sandbox workspace-write` and `approval_policy="never"`.

- Claude Code: **tested**. The planner's 2026-12-13 macOS host run of the local-stub probe passed all three cases
  with `sandbox.enabled=true`: revert control, one-attempt stop, and browser navigation through MCP.
  It captured `PITLOOP_BROWSER_PROBE_ERR`, saved a 6,493-byte PNG, closed the browser, and produced zero new diagnostic reports.
- Codex: **tested**. The planner's 2026-12-13 macOS host run of the local-stub probe on `f188d2b8076c` passed all three cases
  with `--sandbox workspace-write`, `approval_policy="never"`, and the per-tool approvals above in the temporary config.
  The revert control advertised zero browser tools. The stop probe detected `mach_permission_denied_1100` after one attempt and reported to the planner.
  The browser probe advertised 25 `mcp__playwright` tools, navigated to localhost, captured `PITLOOP_BROWSER_PROBE_ERR`,
  saved a 6,493-byte PNG, and closed the browser. The full host probe exited 0 with `passed=true`, $0 cost, and zero new diagnostic reports.
- An enclosing macOS sandbox can refuse nested shell execution with `sandbox-exec: sandbox_apply: Operation not permitted`.
  Such an executor run cannot prove live acceptance; use the planner's host probe results and retain all worker sandbox flags.
- Antigravity (agy) and Gemini CLI: **unknown**. Their restricted prompt notes are unit-tested; live sandbox MCP execution is unverified.
- Bundled manifests (Aider, OpenCode, Goose, Ollama): **unknown**.

## Worktree sandbox Git writes

A linked worktree keeps its index and HEAD in `<common-dir>/worktrees/<name>`. It keeps shared objects and refs in `<common-dir>`.
A sandbox that may write only the worktree cannot stage, commit or push there.
Restricted launches now add the paths that [`resolve_worktree_git_write_paths`](../src/pitloop/worktree.py) derives from Git at launch.
These are the worktree's Git dir and the shared `objects`, `refs` and `logs`. Codex also gets the `packed-refs` files.
The common dir, its `config` and `hooks`, and sibling worktree Git dirs stay read-only.
Write access to `refs` lets a worker move other local branches.
So every launch saves a ref baseline beside (outside) the worktree. A launch that cannot save or read it is refused.
The baseline of an attempt never changes, so a ref moved between turns still fails.
The one exception is the unattended loop's own work: a sibling task's branch, its clean worker commits, and the wave branch.
The loop records each exact `ref: old -> new` change it made in the other tasks' baselines.
Synchronous turns (`run --wait`, in-place runs, autofix repairs, loop workers) are judged as soon as the worker exits.
A turn that added, deleted or moved a non-packet local ref marks the baseline violated, and that attempt then fails for good.
Stage 1 verification loads the baseline before acceptance and lint and checks refs after them.
It fails closed on a recorded violation, a changed ref, or a baseline that is unreadable, removed or changed.
A launch also refuses to start when it cannot tell whether the repository is Git, and every baseline update holds a file lock.
A loop merge fails when integration moves any local ref other than the wave branch.
`build_worker_env` also sets two non-secret switches, `AZURE_LOGGING_ENABLE_LOG_FILE=false` and `AZURE_CORE_COLLECT_TELEMETRY=false`.
They stop CLI-backed Git credential helpers from writing command logs under `$HOME`, so pushes work while `$HOME` stays read-only and no credential or token cache becomes writable.
When a repo configures an Azure CLI credential helper, Codex launches also derive the single `<azure config dir>/az.sess` file, and the config dir, `commands/` and credential or profile files stay read-only.

- Claude Code: **tested**. [Offline argv tests](../tests/test_worktree_sandbox_git_writes.py) cover this.
  The live local-stub probe passed with `sandbox.enabled=true` (Claude Code 2.1.346 (Claude Code), macOS Seatbelt, 2026-12-13).
  The live probe without the derived paths also passed `git add`. Claude Code already lets the worktree write its own index.
  So a Claude hand-revert proves nothing; the required negative control is on Codex.
- Codex: **tested**. Offline argv tests cover this. The live local-stub probe passed with the production argv (codex-cli 0.177.3, macOS Seatbelt, 2026-12-13).
  Restricted and default unattended plans both run with an explicit `--sandbox workspace-write` and `approval_policy="never"`.
  codex-cli refuses `--sandbox` together with `--approve-for-me` (exit 2), so Pitloop never sends `--approve-for-me`.
  The probe deleted a `refs/preflight/<id>` ref, which takes `packed-refs.lock`.
  Without the derived `--add-dir` paths, both modes fail: `index.lock: Operation not permitted`, exit 128.
- Antigravity (agy): **unknown**. Only the `--add-dir` argv is unit-tested. Live sandbox execution needs credentials and is unverified.
- Gemini CLI: **unknown**. Only the `--include-directories` argv is unit-tested. Live sandbox execution is unverified.
- Bundled manifests (Aider, OpenCode, Goose, Ollama): **unknown**.

The probe uses $0 localhost model stubs and a throwaway repo under the home directory (outside `/tmp` and `$TMPDIR`).
Run it with `PYTHONPATH=src python3 -B tests/test_worktree_sandbox_git_writes.py --live-probe`.
It prints pass or fail JSON per harness and marks agy and gemini `unverified_live`.
Its local bare remote is one extra writable dir and stands in for a network push target.
A second phase pushes over authenticated localhost HTTP through a CLI-like credential helper, with no extra writable dir.
Only that phase allows localhost network. Without the log-file switch the push fails with `Operation not permitted` (exit 128).

## Reviewer independence

The [provider tests](../tests/test_provider_identity.py) check how Pitloop resolves or refuses an identity.
Aider running Sonnet and Claude both use Anthropic. Strict review refuses that pairing.
The [demo](../examples/cross-harness-demo/) prints separate harness and model_provider fields.
Goose omits the requested model from its command. Ollama identifies a host.
Either can leave the model provider unknown. Strict review rejects unknown providers.
Only Aider among the bundled manifests supplies a critic command. Its
[command fixture](../tests/test_v13_harness_manifests.py) alone cannot establish a completed review.

## Lesson delivery

The [delivery tests](../tests/test_provider_identity.py) cover two paths with a Claude executor and a fake pool.

- CLI `cut` then `run` checks the prompt hash and dispatch record in `test_enabled_cut_then_pool_run_dispatches_the_rendered_prompt`.
- MCP `pitloop_dispatch` with launch checks the same evidence in `test_enabled_rendered_fingerprint_matches_the_dispatched_prompt`.

Tools using the same local ledger can reuse matching lessons. [Profile management](../src/pitloop/profile_manager.py)
does not transfer learned rows between two homes. A dispatch receipt cannot prove a model read the prompt.
Wave A3's [`loop_prompt_auto_context_disclosure()`](../src/pitloop/middleware.py) reports that unattended loop prompts omit automatic lessons.

## Synchronous delegation

The [delegate runner](../src/pitloop/delegate_runner.py) names four built-in harnesses.
The [MCP server](../src/pitloop/mcp_server.py) handles one request at a time per stream.
The [offline regression test](../tests/test_cross_harness_demo.py) holds delegation A at a barrier.
A ping and independent `pitloop_delegate` B both wait on that stream.
A second server answers ping and finishes B before A resumes.
This gives no mid-turn peer delivery on the original stream.
v1.6 adds offline-tested background delegation jobs and a pull/lease planner inbox (see [v1.6 offline proof](#v16-offline-proof)).
That path was not run against a live planner, so live delivery stays unverified.
