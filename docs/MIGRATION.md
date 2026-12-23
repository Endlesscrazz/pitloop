# Migrating from OCX to Pitloop (v1.6)

Pitloop v1.6 renames the command, the settings and the default branch names.
The old `ocx` and `ocx2` commands keep working in v1.6 as temporary aliases.
They go away in v1.7.0.

This page is the only place in the main docs that explains the v1.6 transition.
The full list of old names and their replacements is in [`docs/migrations/v16-ocx-inventory.md`](migrations/v16-ocx-inventory.md).
A test checks that inventory against the real command parser, so it stays complete.

## What changes

| Area | Before | In v1.6 | In v1.7.0 |
|---|---|---|---|
| Command | `ocx`, `ocx2` | `pitloop` (or `python -m pitloop`). Old names forward and print a warning on stderr. | Old names are removed. |
| Settings | `OCX_*` environment variables | `PITLOOP_*` names. The old names still work. | Old names are removed. |
| New task branches | `ocx/<task_id>` | `pitloop/<task_id>` | Same. |
| Existing task branches | `ocx/*` | Still tracked and still merge normally. | Same. |
| State folder | `~/.local/share/ocx` | A migrated profile uses `~/.local/share/pitloop/profiles/<name>`. | Same. |

A warning never changes stdout. JSON output stays clean.
If a `PITLOOP_*` setting and its old `OCX_*` twin disagree, Pitloop refuses to start before it opens any store.

## Upgrade steps

1. Install the new release and check the version.

   ```bash
   uv tool install git+https://github.com/Endlesscrazz/pitloop.git@v1.6.0
   pitloop --version
   ```

2. Replace `ocx` and `ocx2` in your own scripts, shell aliases and hook files with `pitloop`.
   Rename `OCX_*` settings to the matching `PITLOOP_*` names.

3. Preview the profile migration. This step reads only and writes nothing.

   ```bash
   pitloop profile migrate --preview
   ```

4. Apply it when the plan looks right. Pitloop backs up, stages, checks parity and then switches one profile.

   ```bash
   pitloop profile migrate --apply
   ```

5. If a run stops half way, finish it from the sealed restore manifest.
   To undo a migration, roll back from the verified backup. Rollback is refused when the new profile holds newer work.

   ```bash
   pitloop profile migrate --resume
   pitloop profile migrate --rollback
   ```

After a migration, the old ledger gets a retirement marker. The old path cannot silently accept new work.
Offline tests prove each step on synthetic homes only. No live home was migrated for these tests.

## What v1.7.0 retires

The v1.7.0 cycle ([`PLAN.md`](../PLAN.md)) has already moved the engine package into `src/pitloop/` on `main` (`M08a`, keeping `src/ocx/` as a thin compatibility shim).
Remaining milestones (`M09`–`M12`) complete internal consumer cutover, run one clean working week with no calls to the old names, and then remove the `ocx` and `ocx2` aliases.
Move your own scripts to `pitloop` now, so the removal does not break them.
