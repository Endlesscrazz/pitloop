# v1.6 OCX / OCX2 public inventory

This inventory lists every public `ocx` and `ocx2` surface in this repository and maps each one to its
Pitloop replacement or its v1.7 retirement plan. It is the M01 deliverable of the v1.6 control-plane
migration. `tests/test_v16_m01_inventory.py` checks it against `pyproject.toml`, the CLI parser, the
source tree, and the launcher files, and it fails closed when a surface is missing.

## Rules for this file

- The file is safe for a public MIT repository. It holds no machine-specific paths, user names, or secrets.
  Paths are written with `~` or as repository-relative paths. Test fixtures check for leaks.
- `ocx (v1)` and `ocx2 (v2)` are the two console scripts in `pyproject.toml`. Both point at `ocx.cli:main`
  in v1.6. They are listed in separate columns because they retire separately in the plan below.
  A shell function or wrapper that a user defines outside this repository is out of scope.
- A `Verification` cell starts with `verified:` (a named test or source scan proves the row) or
  `planned:` (the mapping is a plan and has no proof yet).
- Owners are roles, listed in the owner map. Every row has exactly one owner.
- Both aliases stay as temporary v1.6 forwarding commands. They print a deprecation warning to stderr
  and count each use by alias and subcommand in a local `alias-usage.json` file. The file stores no
  prompts, arguments, or other values. Running `pitloop` never warns and never counts.
- `pitloop` never dispatches work through `ocx` or `ocx2`. When `pitloop` is missing, a launch stops with
  an error before it has any side effect. `PITLOOP_ALLOW_MODULE_FALLBACK=1` allows `python -m pitloop`.

## Owner map

| Path prefix | Owner |
| --- | --- |
| `pyproject.toml` | pitloop-release |
| `src/ocx/` | pitloop-core |
| `src/pitloop/` | pitloop-core |
| `scripts/` | pitloop-release |
| `packaging/` | pitloop-release |
| `Dockerfile` | pitloop-release |
| `examples/` | pitloop-docs |
| `mod/` | pitloop-plugin |
| `docs/` | pitloop-docs |
| `README.md` | pitloop-docs |

Owners: `pitloop-core` (state machine, CLI, routing), `pitloop-release` (packaging, images, scripts),
`pitloop-plugin` (the `mod/ocx-mod` plugin), `pitloop-docs` (docs and examples), and `pitloop-harness`
(harness adapters and hooks, which live under `src/ocx/`).

## Launch paths and launchers

| Item | ocx (v1) | ocx2 (v2) | Pitloop replacement / v1.7 plan | Owner | Verification |
| --- | --- | --- | --- | --- | --- |
| `pyproject.toml:pitloop` | not present | not present | Primary launcher: `pitloop = pitloop.cli:main`. Stays. | pitloop-release | verified: tests/test_v16_m01_inventory.py |
| `pyproject.toml:ocx` | console script `ocx` to `ocx.cli:main` | not present | Temporary v1.6 forwarding alias. Warns on stderr and counts the route. v1.7: remove the script. | pitloop-release | verified: tests/test_v16_m02_pitloop_launches.py |
| `pyproject.toml:ocx2` | not present | console script `ocx2` to `ocx.cli:main` | Temporary v1.6 forwarding alias. Warns on stderr and counts the route. v1.7: remove the script. | pitloop-release | verified: tests/test_v16_m02_pitloop_launches.py |
| `python -m pitloop` | not present | not present | `src/pitloop/__main__.py` forwards to `pitloop.cli.main`. Stays. | pitloop-core | verified: tests/test_v16_m01_inventory.py |
| `python -m ocx.cli` | child argv in `src/ocx/cli.py` | child argv in `src/ocx/cli.py` | Internal child launch for loop workers. Runs as neither alias, so it never warns. v1.7: move to `python -m pitloop`. | pitloop-core | planned: move internal child launch to `python -m pitloop` in v1.7 |
| `pool launch (`run --pool`)` | typed an absolute `ocx2` path into the pane | typed an absolute `ocx2` path into the pane | Now resolves the `pitloop` executable (`resolve_pitloop_command`) and types it into the pane. Refuses before any claim when missing. | pitloop-core | verified: tests/test_v16_m02_pitloop_launches.py |
| `herdr pool backend launch` | typed an absolute `ocx2` path into the pane | typed an absolute `ocx2` path into the pane | Now resolves `pitloop`. Refuses before any pane work when missing. | pitloop-core | verified: tests/test_v16_m02_pitloop_launches.py |
| `codex notify hook argument` | `notify=["ocx2", "codex-notify"]` | `notify=["ocx2", "codex-notify"]` | Now `notify=["pitloop", "codex-notify"]`. | pitloop-harness | verified: tests/test_v16_m02_pitloop_launches.py |
| `harness-sync hook commands` | default executable `ocx2` | default executable `ocx2` | Default is now `pitloop`. The `--ocx` flag name stays for v1.6 compatibility. v1.7: add `--pitloop` and retire `--ocx`. | pitloop-harness | verified: tests/test_v16_m02_pitloop_launches.py |
| `generated prompts and hints` | named `ocx2 bulk-read` and `ocx2 exec` | named `ocx2 bulk-read` and `ocx2 exec` | Now name `pitloop bulk-read` and `pitloop exec`. Covers contracts, routing policy, shunt, and the CLI banner. | pitloop-core | verified: tests/test_v16_m02_pitloop_launches.py |
| `run backends (`--backend`)` | `auto`, `inplace`, `pool`, `herdr`, `tmux`, `subprocess`, `container` | same values | Same values under `pitloop run`. No retirement. | pitloop-core | verified: tests/test_v16_m01_inventory.py |
| ``Dockerfile.worker`` | image for container backend | image for container backend | Image holds no `ocx` or `ocx2` launcher. Stays. | pitloop-release | verified: tests/test_v16_m01_inventory.py |

File launchers (every file under `scripts/`, `packaging/`, `examples/`, and each root `Dockerfile*`):

| Item | ocx (v1) | ocx2 (v2) | Pitloop replacement / v1.7 plan | Owner | Verification | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| `scripts/capture_baseline.py` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays; it carries no legacy launcher. Import and env var rows below cover its legacy names. | pitloop-release | verified: tests/test_v16_m01_inventory.py | Baseline capture script. |
| `scripts/commit_msg_hygiene.py` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays; it carries no legacy launcher. Import and env var rows below cover its legacy names. | pitloop-release | verified: tests/test_v16_m01_inventory.py | Local-config commit-message and file hygiene script. |
| `scripts/render_homebrew_formula.py` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays; it carries no legacy launcher. Import and env var rows below cover its legacy names. | pitloop-release | verified: tests/test_v16_m01_inventory.py | Renders the Homebrew formula. |
| `scripts/test_parallel.py` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays; it carries no legacy launcher. Import and env var rows below cover its legacy names. | pitloop-release | verified: tests/test_v16_m01_inventory.py | Parallel test runner; sets `OCX_DB_PATH` and `OCX_STATE_PATH` for isolation. |
| `packaging/homebrew/pitloop.rb` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays; it carries no legacy launcher. Import and env var rows below cover its legacy names. | pitloop-release | verified: tests/test_v16_m01_inventory.py | Installs `pitloop` only. |
| `examples/cross-harness-demo/demo.py` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays; it carries no legacy launcher. Import and env var rows below cover its legacy names. | pitloop-docs | verified: tests/test_v16_m01_inventory.py | Demo imports `ocx.cli` and `ocx.critic`. |
| `examples/cross-harness-demo/README.md` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays; it carries no legacy launcher. Import and env var rows below cover its legacy names. | pitloop-docs | verified: tests/test_v16_m01_inventory.py | Demo readme. |
| `examples/profiles/fleet/guardrail_rules.toml` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays as a sample profile file for users to copy; it carries no legacy launcher. | pitloop-docs | verified: tests/test_v16_m01_inventory.py | Fleet example: subagent guardrail rules. |
| `examples/profiles/fleet/models.toml` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays as a sample profile file for users to copy; it carries no legacy launcher. | pitloop-docs | verified: tests/test_v16_m01_inventory.py | Fleet example: model tiers per role. |
| `examples/profiles/fleet/profile.toml` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays as a sample profile file for users to copy; it carries no legacy launcher. | pitloop-docs | verified: tests/test_v16_m01_inventory.py | Fleet example: profile settings. |
| `examples/profiles/fleet/topology.toml` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays as a sample profile file for users to copy; it carries no legacy launcher. | pitloop-docs | verified: tests/test_v16_m01_inventory.py | Fleet example: pane and session layout. |
| `examples/profiles/fleet/workflow.toml` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays as a sample profile file for users to copy; it carries no legacy launcher. | pitloop-docs | verified: tests/test_v16_m01_inventory.py | Fleet example: workflow policy. |
| `examples/profiles/solo/guardrail_rules.toml` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays as a sample profile file for users to copy; it carries no legacy launcher. | pitloop-docs | verified: tests/test_v16_m01_inventory.py | Solo example: subagent guardrail rules. |
| `examples/profiles/solo/models.toml` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays as a sample profile file for users to copy; it carries no legacy launcher. | pitloop-docs | verified: tests/test_v16_m01_inventory.py | Solo example: model tiers per role. |
| `examples/profiles/solo/profile.toml` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays as a sample profile file for users to copy; it carries no legacy launcher. | pitloop-docs | verified: tests/test_v16_m01_inventory.py | Solo example: profile settings. |
| `examples/profiles/solo/workflow.toml` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays as a sample profile file for users to copy; it carries no legacy launcher. | pitloop-docs | verified: tests/test_v16_m01_inventory.py | Solo example: workflow policy. |
| `Dockerfile.worker` | n/a (no `ocx` launcher) | n/a (no `ocx2` launcher) | Stays; it carries no legacy launcher. Import and env var rows below cover its legacy names. | pitloop-release | verified: tests/test_v16_m01_inventory.py | Worker image. |

## Commands

Every command is available as `pitloop <command>`. Both aliases forward every command in v1.6.

| Item | ocx (v1) | ocx2 (v2) | Pitloop replacement / v1.7 plan | Owner | Verification |
| --- | --- | --- | --- | --- | --- |
| `accept` | `ocx accept` forwards | `ocx2 accept` forwards | Use `pitloop accept`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `amend` | `ocx amend` forwards | `ocx2 amend` forwards | Use `pitloop amend`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `arch-check` | `ocx arch-check` forwards | `ocx2 arch-check` forwards | Use `pitloop arch-check`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `audit-rules` | `ocx audit-rules` forwards | `ocx2 audit-rules` forwards | Use `pitloop audit-rules`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `autofix` | `ocx autofix` forwards | `ocx2 autofix` forwards | Use `pitloop autofix`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `budget-check` | `ocx budget-check` forwards | `ocx2 budget-check` forwards | Use `pitloop budget-check`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `bulk-read` | `ocx bulk-read` forwards | `ocx2 bulk-read` forwards | Use `pitloop bulk-read`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `calibrate` | `ocx calibrate` forwards | `ocx2 calibrate` forwards | Use `pitloop calibrate`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `catchup` | `ocx catchup` forwards | `ocx2 catchup` forwards | Use `pitloop catchup`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `clean` | `ocx clean` forwards | `ocx2 clean` forwards | Use `pitloop clean`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `clear` | `ocx clear` forwards | `ocx2 clear` forwards | Use `pitloop clear`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `codex-notify` | `ocx codex-notify` forwards | `ocx2 codex-notify` forwards | Use `pitloop codex-notify`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `config` | `ocx config` forwards | `ocx2 config` forwards | Use `pitloop config`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `container-reap` | `ocx container-reap` forwards | `ocx2 container-reap` forwards | Use `pitloop container-reap`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `cooldown` | `ocx cooldown` forwards | `ocx2 cooldown` forwards | Use `pitloop cooldown`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `cut` | `ocx cut` forwards | `ocx2 cut` forwards | Use `pitloop cut`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `decision` | `ocx decision` forwards | `ocx2 decision` forwards | Use `pitloop decision`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `delegate-route` | `ocx delegate-route` forwards | `ocx2 delegate-route` forwards | Use `pitloop delegate-route`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `delegate-run` | `ocx delegate-run` forwards | `ocx2 delegate-run` forwards | Use `pitloop delegate-run`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `diagnostics` | `ocx diagnostics` forwards | `ocx2 diagnostics` forwards | Use `pitloop diagnostics`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `dismiss` | `ocx dismiss` forwards | `ocx2 dismiss` forwards | Use `pitloop dismiss`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `doctor` | `ocx doctor` forwards | `ocx2 doctor` forwards | Use `pitloop doctor`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `eval` | `ocx eval` forwards | `ocx2 eval` forwards | Use `pitloop eval`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `event` | `ocx event` forwards | `ocx2 event` forwards | Use `pitloop event`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `exec` | `ocx exec` forwards | `ocx2 exec` forwards | Use `pitloop exec`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `goal` | `ocx goal` forwards | `ocx2 goal` forwards | Use `pitloop goal`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `graph` | `ocx graph` forwards | `ocx2 graph` forwards | Use `pitloop graph`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `harness-sync` | `ocx harness-sync` forwards | `ocx2 harness-sync` forwards | Use `pitloop harness-sync`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `harnesses` | `ocx harnesses` forwards | `ocx2 harnesses` forwards | Use `pitloop harnesses`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `hold` | `ocx hold` forwards | `ocx2 hold` forwards | Use `pitloop hold`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `hook` | `ocx hook` forwards | `ocx2 hook` forwards | Use `pitloop hook`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `hook-config` | `ocx hook-config` forwards | `ocx2 hook-config` forwards | Use `pitloop hook-config`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `hook-event` | `ocx hook-event` forwards | `ocx2 hook-event` forwards | Use `pitloop hook-event`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `inbox` | `ocx inbox` forwards | `ocx2 inbox` forwards | Use `pitloop inbox`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `init` | `ocx init` forwards | `ocx2 init` forwards | Use `pitloop init`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `insights` | `ocx insights` forwards | `ocx2 insights` forwards | Use `pitloop insights`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `jump` | `ocx jump` forwards | `ocx2 jump` forwards | Use `pitloop jump`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `learn` | `ocx learn` forwards | `ocx2 learn` forwards | Use `pitloop learn`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `list` | `ocx list` forwards | `ocx2 list` forwards | Use `pitloop list`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `lock` | `ocx lock` forwards | `ocx2 lock` forwards | Use `pitloop lock`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `logs` | `ocx logs` forwards | `ocx2 logs` forwards | Use `pitloop logs`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `loop` | `ocx loop` forwards | `ocx2 loop` forwards | Use `pitloop loop`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `mcp` | `ocx mcp` forwards | `ocx2 mcp` forwards | Use `pitloop mcp`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `models` | `ocx models` forwards | `ocx2 models` forwards | Use `pitloop models`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `outcomes` | `ocx outcomes` forwards | `ocx2 outcomes` forwards | Use `pitloop outcomes`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `pool` | `ocx pool` forwards | `ocx2 pool` forwards | Use `pitloop pool`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `profile` | `ocx profile` forwards | `ocx2 profile` forwards | Use `pitloop profile`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `queue` | `ocx queue` forwards | `ocx2 queue` forwards | Use `pitloop queue`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `quota` | `ocx quota` forwards | `ocx2 quota` forwards | Use `pitloop quota`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `reopen` | `ocx reopen` forwards | `ocx2 reopen` forwards | Use `pitloop reopen`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `review` | `ocx review` forwards | `ocx2 review` forwards | Use `pitloop review`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `rollover` | `ocx rollover` forwards | `ocx2 rollover` forwards | Use `pitloop rollover`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `route` | `ocx route` forwards | `ocx2 route` forwards | Use `pitloop route`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `run` | `ocx run` forwards | `ocx2 run` forwards | Use `pitloop run`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `shunt-guard` | `ocx shunt-guard` forwards | `ocx2 shunt-guard` forwards | Use `pitloop shunt-guard`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `skill-match` | `ocx skill-match` forwards | `ocx2 skill-match` forwards | Use `pitloop skill-match`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `stats` | `ocx stats` forwards | `ocx2 stats` forwards | Use `pitloop stats`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `status` | `ocx status` forwards | `ocx2 status` forwards | Use `pitloop status`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `sync` | `ocx sync` forwards | `ocx2 sync` forwards | Use `pitloop sync`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `tell` | `ocx tell` forwards | `ocx2 tell` forwards | Use `pitloop tell`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `tokens` | `ocx tokens` forwards | `ocx2 tokens` forwards | Use `pitloop tokens`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `trace` | `ocx trace` forwards | `ocx2 trace` forwards | Use `pitloop trace`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `unhold` | `ocx unhold` forwards | `ocx2 unhold` forwards | Use `pitloop unhold`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `update` | `ocx update` forwards | `ocx2 update` forwards | Use `pitloop update`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `use` | `ocx use` forwards | `ocx2 use` forwards | Use `pitloop use`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `verify` | `ocx verify` forwards | `ocx2 verify` forwards | Use `pitloop verify`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `watch` | `ocx watch` forwards | `ocx2 watch` forwards | Use `pitloop watch`. v1.6: the alias forwards with a warning. v1.7: the alias is removed. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |

## Flags

Each command row lists every `--flag` in its parser, including its nested subcommands. Flags are unchanged under `pitloop`.
`(global)` holds the flags that come before the command name.

| Item | ocx (v1) | ocx2 (v2) | Pitloop replacement / v1.7 plan | Owner | Verification | Flags | Subcommands |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `(global)` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--logs-dir` `--profile` `--state-out` `--version` `--workspace-profile` |  |
| `accept` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--actor` `--allow-unverified` `--config-path` `--db` `--expires-at` `--json` `--logs-dir` `--project` `--reason` `--receipt-out` `--state-out` | none |
| `amend` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--acceptance` `--add-allow` `--allow` `--base-ref` `--base-sha` `--db` `--json` `--logs-dir` `--project` `--reason` `--state-out` `--tier` | none |
| `arch-check` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--max-lag-days` `--north-star` `--state-out` | none |
| `audit-rules` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--min-samples` `--state-out` | none |
| `autofix` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--config-path` `--db` `--json` `--logs-dir` `--max-rounds` `--override` `--project` `--restricted` `--state-out` `--timeout` | none |
| `budget-check` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--config-path` `--db` `--json` `--logs-dir` `--project` `--state-out` | none |
| `bulk-read` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--harness` `--json` `--logs-dir` `--model` `--paths` `--project` `--question` `--state-out` `--task-id` `--timeout` | none |
| `calibrate` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--apply` `--config` `--config-path` `--db` `--json` `--logs-dir` `--min-runs` `--project` `--routing` `--state-out` `--tier` | none |
| `catchup` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--north-star` `--since-hours` `--state-out` `--visual` `--workspace-root` | none |
| `clean` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--check-missing` `--config-path` `--db` `--delete-remote` `--dry-run` `--force` `--into` `--json` `--keep-branch` `--keep-pane` `--logs-dir` `--merged` `--project` `--prune-missing` `--state-out` | none |
| `clear` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--all` `--db` `--json` `--logs-dir` `--project` `--state-out` | none |
| `codex-notify` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--state-out` | none |
| `config` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--init` `--json` `--logs-dir` `--overwrite` `--path` `--state-out` | none |
| `container-reap` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--dry-run` `--json` `--logs-dir` `--state-out` | none |
| `cooldown` | accepted | accepted | Same flags under `pitloop`. New in v1.6.1. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--all` `--config-path` `--db` `--json` `--logs-dir` `--reason` `--state-out` `--ttl` | `clear` `mark` `status` |
| `cut` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--acceptance` `--adopt` `--allow` `--allow-no-acceptance` `--base` `--branch` `--config-path` `--db` `--domain` `--executor` `--goal` `--goal-id` `--ignore-override` `--json` `--logs-dir` `--model` `--no-acceptance` `--profile` `--project` `--prompt-file` `--repo` `--state-out` `--tier` `--worktree` | none |
| `decision` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--actor` `--category` `--choice` `--db` `--id` `--json` `--logs-dir` `--option-a` `--option-b` `--project` `--rationale` `--recommended` `--state-out` `--summary` `--task-id` `--tier` `--undo` | none |
| `delegate-route` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--class` `--config-path` `--db` `--files` `--harness` `--json` `--logs-dir` `--max-loc` `--parent-harness` `--project` `--record` `--state-out` | none |
| `delegate-run` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--class` `--config-path` `--cwd` `--db` `--dry-run` `--files` `--harness` `--json` `--logs-dir` `--max-inline-chars` `--max-loc` `--model` `--no-record` `--output-dir` `--parent-harness` `--project` `--prompt` `--record` `--state-out` `--timeout` | none |
| `diagnostics` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--limit` `--logs-dir` `--state-out` | none |
| `dismiss` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--all` `--db` `--json` `--logs-dir` `--project` `--state-out` | none |
| `doctor` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--agents-dir` `--check-workspace` `--db` `--fix` `--harnesses` `--headless` `--home-dir` `--json` `--live-mcp` `--logs-dir` `--no-hook-repair` `--repo` `--stale-lock-sec` `--state-out` | none |
| `eval` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--config-path` `--db` `--harnesses` `--json` `--logs-dir` `--project` `--state-out` `--tier` | none |
| `event` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--herdr-state` `--json` `--logs-dir` `--pane-id` `--project` `--reason` `--review-lane` `--review-rounds` `--source` `--state-out` | none |
| `exec` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--cwd` `--db` `--json` `--log-out` `--logs-dir` `--max-lines` `--state-out` `--timeout` | none |
| `goal` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--actor` `--all` `--db` `--json` `--logs-dir` `--merged` `--owner` `--planned` `--project` `--reason` `--state-out` `--status` `--title` `--wave` | `create` `link` `list` `resume` `status` `stop` `update` |
| `graph` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--state-out` | none |
| `harness-sync` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--agents-dir` `--db` `--dry-run` `--harnesses` `--home-dir` `--json` `--logs-dir` `--state-out` | none |
| `harnesses` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--include-bundled` `--json` `--logs-dir` `--manifest-dir` `--state-out` | none |
| `hold` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--project` `--reason` `--state-out` | none |
| `hook` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--bin` `--db` `--event` `--exclude-path` `--hard-cap` `--harness` `--leeway` `--logs-dir` `--min-lines` `--no-clear` `--state-dir` `--state-out` `--threshold` | none |
| `hook-config` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--full` `--logs-dir` `--python` `--state-out` `--with-rollover` `--with-shunt` | none |
| `hook-event` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--state-out` | none |
| `inbox` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--as` `--attempt-id` `--claim-token` `--confirm-receipt` `--contract-fingerprint` `--db` `--delivery-id` `--endpoint` `--event-id` `--generation` `--json` `--lease-ttl` `--logical-request-key` `--logs-dir` `--mark-read` `--max-attempts` `--message` `--pane` `--payload` `--priority` `--project` `--request-id` `--session` `--state-out` `--task-id` `--timeout` `--to` `--ttl-sec` | `ack` `action` `confirm-receipt` `enqueue` `pull` `reconcile` `send` `status` `wait` |
| `init` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--apply` `--bin` `--config-path` `--db` `--dest` `--dry-run` `--exclude-path` `--force` `--from` `--harnesses` `--home` `--json` `--logs-dir` `--min-lines` `--models-path` `--no-doctor` `--no-hooks` `--no-mcp` `--state-out` `--unified` `--uninstall` | none |
| `insights` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--no-sync` `--project` `--prune` `--record` `--scan-regressions` `--since` `--state-out` | none |
| `jump` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--logs-dir` `--state-out` | none |
| `learn` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--apply` `--approve` `--days` `--db` `--dismiss` `--domain` `--json` `--kind` `--list` `--logs-dir` `--match` `--min-occurrences` `--mine` `--path-glob` `--paths` `--priority` `--prune` `--record-trigger` `--repo` `--state-out` `--status` `--summary` `--tier` `--top-k` | none |
| `list` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--all` `--all-profiles` `--db` `--json` `--logs-dir` `--project` `--state-out` | none |
| `lock` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--load-threshold` `--load-workers` `--logs-dir` `--slot` `--state-out` `--timeout` | none |
| `logs` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--lines` `--logs-dir` `--project` `--source` `--state-out` | none |
| `loop` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--dry-run` `--execute` `--failover` `--goal` `--hook` `--hook-paths` `--hours` `--json` `--logs-dir` `--max-session-pct` `--max-weekly-pct` `--reason` `--spend` `--state-out` `--watchdog-sec` | `start` `status` `stop` |
| `mcp` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--logs-dir` `--state-out` | none |
| `models` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--discover` `--include-bundled-manifests` `--init` `--json` `--logs-dir` `--overwrite` `--path` `--state-out` `--write-cache` | none |
| `outcomes` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--evidence-report` `--json` `--logs-dir` `--project` `--state-out` | none |
| `pool` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--config-path` `--db` `--json` `--logs-dir` `--pool-session` `--state-out` `--tab` | none |
| `profile` | accepted | accepted | Same flags under `pitloop`. v1.6 adds `profile migrate` (read-only preview by default; `--apply` upgrades one profile; `--resume` finishes an interrupted run and `--rollback` undoes one, both from the sealed restore manifest named by `--manifest` or found from the retired store; alias runs of it warn but are not counted). | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--apply` `--db` `--db-path` `--default` `--disable-hooks` `--disable-mcp` `--dry-run` `--enforce-opposite-vendor` `--force` `--from` `--home` `--json` `--logs-dir` `--manifest` `--match` `--no-rollover-hooks` `--preset` `--preview` `--profile` `--purge` `--require-mcp-guards` `--resume` `--review-caps` `--rollback` `--rollover-hooks` `--runtime` `--state-out` `--target-profile` | `add` `eject` `init` `list` `migrate` `presets` `remove` `status` `sync` `which` |
| `queue` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--base` `--db` `--json` `--logs-dir` `--project` `--repo` `--reset` `--state-out` `--tasks` `--timeout` | none |
| `quota` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--provider` `--state-out` | none |
| `reopen` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--pane-id` `--project` `--reason` `--source` `--state-out` `--to` | none |
| `review` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--allow-same-vendor` `--base` `--config-path` `--db` `--detach` `--dry-run` `--enforce-opposite-vendor` `--exclude` `--force` `--full-diff` `--ignore-override` `--include-evidence` `--json` `--logs-dir` `--max-diff-chars` `--max-rounds` `--model` `--no-require-coverage` `--override` `--project` `--receipt-out` `--require-coverage` `--require-scoped-authority` `--review-auth-id` `--reviewer` `--round` `--state-out` `--timeout` | none |
| `rollover` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--agent-id` `--agent-type` `--apply` `--bin` `--cwd` `--db` `--event` `--exclude-path` `--handoff` `--handoff-path` `--hard-cap` `--harness` `--harnesses` `--herdr-session` `--home` `--json` `--leeway` `--logs-dir` `--no-clear` `--pane` `--pct` `--session-id` `--state-dir` `--state-out` `--threshold` `--uninstall` | `can-clear` `handle` `hook-config` `install` `pane-clear` `status` `stop-check` `subagent-start` `subagent-stop` |
| `route` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--config-path` `--db` `--domain` `--global-skills` `--ignore-override` `--include-legacy` `--json` `--lanes` `--logs-dir` `--min-parity-runs` `--packet` `--profile` `--project` `--repo` `--state-out` `--tier` `--with-skills` | none |
| `run` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--backend` `--config-path` `--db` `--direction` `--dry-run` `--effort` `--executor` `--failover-reason` `--herdr-mode` `--herdr-session` `--ignore-override` `--inline-prompt` `--json` `--launch-id` `--logs-dir` `--model` `--model-resolved` `--pool` `--pool-session` `--pool-tab` `--profile` `--project` `--prompt-file` `--restricted` `--spawn` `--state-out` `--tmux-mode` `--tmux-session` `--wait` `--workspace` | none |
| `shunt-guard` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--config-path` `--db` `--json` `--logs-dir` `--min-lines` `--state-out` | none |
| `skill-match` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--cwd` `--db` `--global-skills` `--json` `--logs-dir` `--min-score` `--state-out` `--task` `--top-k` | none |
| `stats` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--since` `--state-out` | none |
| `status` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--all` `--db` `--json` `--logs-dir` `--project` `--state-out` | none |
| `sync` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--state-out` | none |
| `tell` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--project` `--state-out` `--timeout` `--wait` | none |
| `tokens` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--no-sync` `--project` `--since` `--state-out` | none |
| `trace` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--export-jsonl` `--json` `--logs-dir` `--otlp-endpoint` `--project` `--state-out` | none |
| `unhold` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--json` `--logs-dir` `--project` `--reason` `--state-out` `--to` | none |
| `update` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--acceptance` `--actor` `--add-allow` `--allow` `--base` `--clear-acceptance` `--clear-allow` `--config-path` `--db` `--json` `--logs-dir` `--model` `--project` `--state-out` `--tier` | none |
| `use` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--all` `--config-path` `--db` `--executor` `--json` `--logs-dir` `--model` `--override-path` `--reset` `--reviewer` `--scope` `--state-out` `--status` `--ttl` | none |
| `verify` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--allow-dirty` `--allow-no-acceptance` `--allow-test-deletion` `--allow-zero-tests` `--base` `--config-path` `--db` `--fast-acceptance` `--json` `--lint` `--logs-dir` `--project` `--receipt-out` `--scope-exception` `--state-out` `--timeout` | none |
| `watch` | accepted | accepted | Same flags under `pitloop`. No change. | pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) | `--db` `--interval` `--iterations` `--logs-dir` `--state-out` | none |

## Environment variables

Both aliases read the same `OCX_*` variables. `PITLOOP_*` names are already Pitloop-native and are not listed.

| Item | ocx (v1) | ocx2 (v2) | Pitloop replacement / v1.7 plan | Owner | Verification | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| `OCX_ACTIVE_OVERRIDE_PATH` | read | read | Keep reading `OCX_ACTIVE_OVERRIDE_PATH` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Path of the active model override file. |
| `OCX_ACTOR` | read | read | Keep reading `OCX_ACTOR` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Actor name written to audit rows. |
| `OCX_ATTEMPT_ID` | read | read | Keep reading `OCX_ATTEMPT_ID` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-harness | planned: decide a `PITLOOP_` name before v1.7 | Set for workers; names the task attempt. |
| `OCX_CLAUDE_PROJECTS_DIR` | read | read | Keep reading `OCX_CLAUDE_PROJECTS_DIR` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-harness | planned: decide a `PITLOOP_` name before v1.7 | Overrides the Claude transcript directory. |
| `OCX_CODEX_SESSIONS_DIR` | read | read | Keep reading `OCX_CODEX_SESSIONS_DIR` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-harness | planned: decide a `PITLOOP_` name before v1.7 | Overrides one Codex sessions directory. |
| `OCX_CODEX_SESSIONS_DIRS` | read | read | Keep reading `OCX_CODEX_SESSIONS_DIRS` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-harness | planned: decide a `PITLOOP_` name before v1.7 | Overrides several Codex sessions directories. |
| `OCX_CONFIG_PATH` | read | read | Keep reading `OCX_CONFIG_PATH` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Path of `config.json`. |
| `OCX_CONTAINER_SANDBOX` | read | read | Keep reading `OCX_CONTAINER_SANDBOX` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-release | planned: decide a `PITLOOP_` name before v1.7 | Set to 1 inside the worker image; read by the `agy` wrapper in `Dockerfile.worker`. |
| `OCX_DB_PATH` | read | read | Keep reading `OCX_DB_PATH` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Path of the SQLite database. |
| `OCX_DIAGNOSTICS_PATH` | read | read | Keep reading `OCX_DIAGNOSTICS_PATH` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Path of the diagnostics log. |
| `OCX_DISABLE_AUTO_SYNC` | read | read | Keep reading `OCX_DISABLE_AUTO_SYNC` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-harness | planned: decide a `PITLOOP_` name before v1.7 | Turns off automatic harness sync. |
| `OCX_DISABLE_HERDR_LABEL_LOOKUP` | read | read | Keep reading `OCX_DISABLE_HERDR_LABEL_LOOKUP` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Turns off Herdr label lookup. |
| `OCX_DISABLE_PLANNER_NOTIFY` | read | read | Keep reading `OCX_DISABLE_PLANNER_NOTIFY` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Turns off planner wake-up notices; tests set it. |
| `OCX_DISABLE_VERIFY_SLOT` | read | read | Keep reading `OCX_DISABLE_VERIFY_SLOT` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Turns off the verify slot. |
| `OCX_FAILOVER_COOLDOWN_PATH` | read | read | Read `PITLOOP_FAILOVER_COOLDOWN_PATH` and the legacy `OCX_FAILOVER_COOLDOWN_PATH` through v1.6. v1.7: drop the `OCX_` name. | pitloop-core | verified: tests/test_v161_failover_store_and_config.py | Path of the failover cooldown file. Optional; the default sits beside the active override file. Setting name `PITLOOP_FAILOVER_COOLDOWN_PATH` (registered in `config.SETTINGS`). |
| `OCX_GEMINI_DIRS` | read | read | Keep reading `OCX_GEMINI_DIRS` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-harness | planned: decide a `PITLOOP_` name before v1.7 | Overrides Gemini transcript directories. |
| `OCX_LOGS_DIR` | read | read | Keep reading `OCX_LOGS_DIR` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Directory for session logs. |
| `OCX_LOG_DIR` | read | read | Keep reading `OCX_LOG_DIR` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Directory for `exec` logs. |
| `OCX_MODELS_PATH` | read | read | Keep reading `OCX_MODELS_PATH` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Path of `models.toml`. |
| `OCX_MOD_PROJECT_STRIP` | read | read | Keep reading `OCX_MOD_PROJECT_STRIP` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-plugin | planned: decide a `PITLOOP_` name before v1.7 | Plugin opt-in for project-level stripping. |
| `OCX_PLANNER_PANE` | read | read | Keep reading `OCX_PLANNER_PANE` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Planner pane address for wake-ups. |
| `OCX_PLANNER_SESSION` | read | read | Keep reading `OCX_PLANNER_SESSION` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Planner session for wake-ups. |
| `OCX_POOL_TAB` | read | read | `PITLOOP_POOL_TAB` already wins. Keep reading `OCX_POOL_TAB` through v1.6. v1.7: drop the `OCX_` name. | pitloop-core | verified: `PITLOOP_POOL_TAB` is read first (src/ocx/herdr.py) | Executor pool tab label. |
| `OCX_PORT_OFFSET` | read | read | Keep reading `OCX_PORT_OFFSET` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Port offset for parallel test runs. |
| `OCX_PROJECT` | read | read | Keep reading `OCX_PROJECT` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-harness | planned: decide a `PITLOOP_` name before v1.7 | Set for workers; names the project. |
| `OCX_ROLE` | read | read | Keep reading `OCX_ROLE` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-harness | planned: decide a `PITLOOP_` name before v1.7 | Role of the process (`executor` or `planner`). |
| `OCX_ROLLOVER_STATE_DIR` | read | read | `PITLOOP_ROLLOVER_STATE_DIR` already wins. Keep reading `OCX_ROLLOVER_STATE_DIR` through v1.6. v1.7: drop the `OCX_` name. | pitloop-core | verified: `PITLOOP_ROLLOVER_STATE_DIR` is read first (src/ocx/rollover.py) | Rollover state directory. |
| `OCX_SHUNT_MIN_LINES` | read | read | Keep reading `OCX_SHUNT_MIN_LINES` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Line threshold for the read shunt. |
| `OCX_STATE_PATH` | read | read | Keep reading `OCX_STATE_PATH` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-core | planned: decide a `PITLOOP_` name before v1.7 | Path of `state.json`. |
| `OCX_TASK_ID` | read | read | Keep reading `OCX_TASK_ID` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-harness | planned: decide a `PITLOOP_` name before v1.7 | Set for workers; names the task. |
| `OCX_TIER` | read | read | Keep reading `OCX_TIER` through v1.6. v1.7: add a `PITLOOP_` name and read both, then drop `OCX_`. | pitloop-harness | planned: decide a `PITLOOP_` name before v1.7 | Set for workers; the risk tier. |

## Python imports

`ocx.*` modules and the `pitloop` package. In v1.6 every module stays importable under its current name.

| Item | ocx (v1) | ocx2 (v2) | Pitloop replacement / v1.7 plan | Owner | Verification |
| --- | --- | --- | --- | --- | --- |
| `ocx` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.active_override` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.adapters` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-harness | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.admission` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.arch_sync` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.autofix` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.autonomy` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.backends` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.budgets` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.cli` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.config` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.containers` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.contracts` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.critic` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.dag` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.delegate_jobs` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.delegate_runner` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.doctor` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.evals` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.failover_cooldown` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.finding_tracker` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.gate_policy` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.governance` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.guardrails` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.harness_contract` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-harness | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.harness_hooks` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-harness | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.harness_manifests` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-harness | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.harness_sync` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-harness | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.harnesses` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-harness | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.herdr` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.hooks` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-harness | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.insights` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.lessons` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.loop_engine` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.mcp_server` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.middleware` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.otel` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.outcomes` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.parsers` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.port_lease` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.process_utils` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.profile_bootstrap` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.profile_manager` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.profile_migration` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.profile_models` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.quota` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.reconciler` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.rollover` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.router` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.routing_calibration` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.routing_policy` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.sandbox_browser` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.schema` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.shunt` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.skill_match` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.state_machine` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.store` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.test_guard` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.tokens` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.topology_presets` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.universal_hook` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-harness | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.universal_setup` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-harness | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.verifier` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.verify_slot` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.workspace_profiles` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.worktree` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `ocx.worktree_provisioner` | importable | importable | Stays importable in v1.6. v1.7: re-home under `pitloop.*` or retire the import (decision owner: the Item owner). | pitloop-core | planned: v1.7 import plan; module exists per tests/test_v16_m01_inventory.py |
| `pitloop` | not present | not present | Pitloop package. Stays. | pitloop-core | verified: tests/test_v16_m01_inventory.py |
| `pitloop.__main__` | not present | not present | Pitloop package. Stays. | pitloop-core | verified: tests/test_v16_m01_inventory.py |
| `pitloop.cli` | not present | not present | Pitloop package. Stays. | pitloop-core | verified: tests/test_v16_m01_inventory.py |

## Data paths

Both aliases share these paths. Pitloop uses the same paths in v1.6. Moving to `pitloop` directories is a v1.7 task.

| Item | ocx (v1) | ocx2 (v2) | Pitloop replacement / v1.7 plan | Owner | Verification | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| `~/.cache/ocx/active-override.json` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Active model override file. |
| `~/.cache/pitloop/uv-cache` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Shared uv cache for provisioned worktrees. |
| `~/.claude.json` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Claude MCP config. |
| `~/.claude/logs` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Default session logs directory. |
| `~/.claude/projects` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Claude transcripts read by token accounting. |
| `~/.claude/settings.json` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Claude hook settings written by harness sync. |
| `~/.codex` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Codex home. |
| `~/.codex-uni/sessions` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Codex transcripts (alternate home). |
| `~/.codex/sessions` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Codex transcripts. |
| `~/.config/ocx/config.json` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Default config file. |
| `~/.config/ocx/models.toml` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Primary models file. |
| `~/.config/pitloop` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Harness manifests and profile repository. |
| `~/.config/pitloop/models.toml` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Fallback models file. |
| `~/.config/pitloop/profile-repo` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Home-relative path used by the CLI. |
| `~/.config/pitloop/profiles.toml` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Workspace profile registry. |
| `~/.gemini/antigravity-cli/conversations` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Gemini transcripts. |
| `~/.gemini/tmp` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Gemini transcripts. |
| `~/.local/share` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Base for the rollover state directory. |
| `~/.local/share/ocx` | read and written | read and written | Unchanged in v1.6. v1.7: move OCX-named paths to `pitloop` directories with a one-time migration. | pitloop-core | planned: path migration; path found by tests/test_v16_m01_inventory.py | Default data directory. Holds `ocx.db` and `state.json`. |
| `.ocx.json` | read and written | read and written | Unchanged in v1.6. | pitloop-core | verified: tests/test_v16_m01_inventory.py | Per-task contract file stored beside each worktree as `<task>.ocx.json`. |
| `.pitloop-ports.env` | read and written | read and written | Unchanged in v1.6. | pitloop-core | verified: tests/test_v16_m01_inventory.py | Port environment file written by topology presets. |
| `.pitloop/handoffs` | read and written | read and written | Unchanged in v1.6. | pitloop-core | verified: tests/test_v16_m01_inventory.py | Handoff records inside a repository. |
| `alias-usage.json` | read and written | read and written | New in v1.6. Written only by the two aliases. | pitloop-core | verified: tests/test_v16_m01_inventory.py | Alias route counter in the data directory (new in v1.6). Keys are alias and subcommand only. |

## Hooks

Hook commands that harnesses call. Generated hook entries use `pitloop`. Legacy entries that name `ocx` or `ocx2` are still recognised so a re-sync can replace them.

| Item | ocx (v1) | ocx2 (v2) | Pitloop replacement / v1.7 plan | Owner | Verification |
| --- | --- | --- | --- | --- | --- |
| `codex-notify` | `ocx codex-notify` forwards | `ocx2 codex-notify` forwards | Use `pitloop codex-notify`. v1.7: aliases removed. | pitloop-harness | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `hook` | `ocx hook` forwards | `ocx2 hook` forwards | Use `pitloop hook`. v1.7: aliases removed. | pitloop-harness | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `hook-config` | `ocx hook-config` forwards | `ocx2 hook-config` forwards | Use `pitloop hook-config`. v1.7: aliases removed. | pitloop-harness | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `hook-event` | `ocx hook-event` forwards | `ocx2 hook-event` forwards | Use `pitloop hook-event`. v1.7: aliases removed. | pitloop-harness | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `shunt-guard` | `ocx shunt-guard` forwards | `ocx2 shunt-guard` forwards | Use `pitloop shunt-guard`. v1.7: aliases removed. | pitloop-harness | verified: tests/test_v16_m01_inventory.py (parser parity) |
| `guardrail_dispatch.py` | generated | generated | Generated guardrail dispatcher. | pitloop-harness | verified: tests/test_v16_m01_inventory.py |
| `ocx_hook_bridge.py` | generated | generated | Generated bridge that calls `pitloop hook-event`. The name keeps `ocx`; v1.7 renames it. | pitloop-harness | verified: tests/test_v16_m02_pitloop_launches.py |
| `mod/ocx-mod/hooks/hooks.json` | plugin hook manifest | plugin hook manifest | Plugin manifest. See the plugin section. | pitloop-plugin | verified: tests/test_v16_m01_inventory.py |
| `event:Stop` | handled | handled | Harness event handled by `hook-event` and the generated bridge. Stays. | pitloop-harness | verified: tests/test_v16_m01_inventory.py |
| `event:Notification` | handled | handled | Harness event handled by `hook-event` and the generated bridge. Stays. | pitloop-harness | verified: tests/test_v16_m01_inventory.py |
| `event:SessionEnd` | handled | handled | Harness event handled by `hook-event` and the generated bridge. Stays. | pitloop-harness | verified: tests/test_v16_m01_inventory.py |

## Plugin

The `mod/ocx-mod` plugin. It calls no `ocx` or `ocx2` command. Its name and the `OCX_MOD_PROJECT_STRIP` variable are legacy.

| Item | ocx (v1) | ocx2 (v2) | Pitloop replacement / v1.7 plan | Owner | Verification | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| `mod/ocx-mod/.claude-plugin/plugin.json` | plugin file | plugin file | Stays in v1.6. v1.7: rename the plugin to `pitloop-mod`. | pitloop-plugin | planned: plugin rename in v1.7 | Claude Code plugin manifest. Name is `ocx-mod`. |
| `mod/ocx-mod/hooks/hooks.json` | plugin file | plugin file | Stays in v1.6. v1.7: rename the plugin to `pitloop-mod`. | pitloop-plugin | planned: plugin rename in v1.7 | Plugin manifest. |
| `mod/ocx-mod/hooks/format.ts` | plugin file | plugin file | Stays in v1.6. v1.7: rename the plugin to `pitloop-mod`. | pitloop-plugin | planned: plugin rename in v1.7 | Formatting hook. |
| `mod/ocx-mod/hooks/format.test.mjs` | plugin file | plugin file | Stays in v1.6. v1.7: rename the plugin to `pitloop-mod`. | pitloop-plugin | planned: plugin rename in v1.7 | Formatting tests. |
| `mod/ocx-mod/hooks/register.tsx` | plugin file | plugin file | Stays in v1.6. v1.7: rename the plugin to `pitloop-mod`. | pitloop-plugin | planned: plugin rename in v1.7 | Registers plugin hooks. |
| `mod/ocx-mod/hooks/register.test.ts` | plugin file | plugin file | Stays in v1.6. v1.7: rename the plugin to `pitloop-mod`. | pitloop-plugin | planned: plugin rename in v1.7 | Registration tests. |
| `mod/ocx-mod/tsconfig.json` | plugin file | plugin file | Stays in v1.6. v1.7: rename the plugin to `pitloop-mod`. | pitloop-plugin | planned: plugin rename in v1.7 | TypeScript config. |
| `mod/ocx-mod/types/index.d.ts` | plugin file | plugin file | Stays in v1.6. v1.7: rename the plugin to `pitloop-mod`. | pitloop-plugin | planned: plugin rename in v1.7 | Type declarations. |

## Installers and templates

| Item | ocx (v1) | ocx2 (v2) | Pitloop replacement / v1.7 plan | Owner | Verification |
| --- | --- | --- | --- | --- | --- |
| `packaging/homebrew/pitloop.rb` | not installed | not installed | Formula installs only the `pitloop` command. Stays. | pitloop-release | verified: tests/test_v16_m01_inventory.py |
| `scripts/render_homebrew_formula.py` | n/a | n/a | Renders the formula above. Stays. | pitloop-release | verified: tests/test_v16_m01_inventory.py |
| `Dockerfile.worker` | n/a | n/a | Worker image. Stays. | pitloop-release | verified: tests/test_v16_m01_inventory.py |
| `src/ocx/harnesses_data/aider.toml` | bundled manifest | bundled manifest | Harness manifest template. Stays. | pitloop-harness | verified: tests/test_v16_m01_inventory.py |
| `src/ocx/harnesses_data/goose.toml` | bundled manifest | bundled manifest | Harness manifest template. Stays. | pitloop-harness | verified: tests/test_v16_m01_inventory.py |
| `src/ocx/harnesses_data/ollama.toml` | bundled manifest | bundled manifest | Harness manifest template. Stays. | pitloop-harness | verified: tests/test_v16_m01_inventory.py |
| `src/ocx/harnesses_data/opencode.toml` | bundled manifest | bundled manifest | Harness manifest template. Stays. | pitloop-harness | verified: tests/test_v16_m01_inventory.py |

## Integrations

| Item | ocx (v1) | ocx2 (v2) | Pitloop replacement / v1.7 plan | Owner | Verification | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| MCP server (`mcp` command) | integration | integration | Stays; see Notes. | pitloop-core | verified: tests/test_v16_m01_inventory.py | Tools: `pitloop_delegate`, `pitloop_dispatch`, `pitloop_gate`, `pitloop_status`. Already Pitloop-named. |
| Herdr panes (`src/ocx/herdr.py`) | integration | integration | Stays; see Notes. | pitloop-core | verified: tests/test_v16_m02_pitloop_launches.py | Pool launch now types `pitloop`. |
| tmux backend (`src/ocx/backends.py`) | integration | integration | Stays; see Notes. | pitloop-core | verified: tests/test_v16_m01_inventory.py | No legacy name. |
| Container backend (`src/ocx/containers.py`) | integration | integration | Stays; see Notes. | pitloop-core | verified: tests/test_v16_m01_inventory.py | Uses `Dockerfile.worker`. Container paths keep `.ocx-` prefixes until v1.7. |
| OpenTelemetry (`src/ocx/otel.py`) | integration | integration | Stays; see Notes. | pitloop-core | verified: tests/test_v16_m01_inventory.py | No legacy launcher. |
| Claude Code, Codex, Gemini (agy) harness adapters | integration | integration | Stays; see Notes. | pitloop-harness | verified: tests/test_v16_m02_pitloop_launches.py | Codex notify now `pitloop`. Hooks written by harness sync use `pitloop`. |

## v1.7 retirement summary

1. Remove the `ocx` and `ocx2` console scripts from `pyproject.toml` (`pitloop-release`).
2. Remove the alias warning and counter code in `src/ocx/cli.py`, after the counter shows no remaining use (`pitloop-core`).
3. Add `PITLOOP_` names for the `OCX_*` variables that have none, read both for one release, then drop `OCX_*` (`pitloop-core`).
4. Re-home or retire the `ocx.*` imports, and rename the `mod/ocx-mod` plugin (`pitloop-core`, `pitloop-plugin`).
5. Move OCX-named data paths to `pitloop` paths with a one-time migration (`pitloop-core`).
