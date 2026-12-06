# Contributing to Pitloop

Thank you for contributing to Pitloop.

## Design Invariants
1. **Zero external Python runtime dependencies:** Core code in `src/` uses Python 3.11+ standard library and SQLite only.
2. **Hermetic tests:** Tests must never touch a developer's real `~/.local/share/ocx`, `~/.config/ocx`, `~/.claude`, or `~/.agents`.
3. **Code-first review policy:** Read [REVIEW.md](REVIEW.md) before opening a PR. Prefer fixing invariants once at the boundary rather than scattering defensive `if` checks across callers, and add tests to the owning domain test file.

## Local Checks Before Opening a PR
```bash
# Python test suite (hermetic)
TMPD=$(mktemp -d)
PYTHONPATH=src XDG_DATA_HOME="$TMPD/xdg" XDG_CONFIG_HOME="$TMPD/cfg" \
  OCX_DB_PATH="$TMPD/ocx.db" OCX_STATE_PATH="$TMPD/state.json" \
  OCX_DIAGNOSTICS_PATH="$TMPD/diag.jsonl" OCX_MODELS_PATH="$TMPD/models.toml" \
  python3 -m unittest discover -s tests -p 'test_*.py'
rm -rf "$TMPD"

# Mod format tests
node --test mod/ocx-mod/hooks/format.test.mjs
```
