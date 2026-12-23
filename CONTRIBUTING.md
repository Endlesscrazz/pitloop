# Contributing to Pitloop

Thank you for contributing to Pitloop.

## Design Invariants
1. **Zero external Python runtime dependencies:** Core code in `src/` uses Python 3.11+ standard library and SQLite only.
2. **Hermetic tests:** Tests must never touch a developer's real `~/.local/share/pitloop`, `~/.local/share/ocx`, `~/.config/pitloop`, `~/.config/ocx`, or harness home directories.
3. **Vendor-neutral core:** Keep `src/`, `docs/`, and tracked plans free of hardcoded vendor/model preferences, personal paths, or private organization names.
4. **Code-first review policy:** Read [REVIEW.md](REVIEW.md) before opening a PR. Fix invariants once at the boundary rather than scattering defensive checks across callers, and add tests to the owning domain test file.

## Local Checks Before Opening a PR
```bash
# Python test suite (hermetic, clean environment)
TMPD=$(mktemp -d /tmp/pitloop-test.XXXXXX)
mkdir -p "$TMPD/home" "$TMPD/tmp"
env -i PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin \
  HOME="$TMPD/home" TMPDIR="$TMPD/tmp" PYTHONPATH=src PYTHONNOUSERSITE=1 \
  python3 -B -m unittest discover -s tests -p 'test_*.py'
rm -rf "$TMPD"

# Mod format tests
node --test mod/ocx-mod/hooks/format.test.mjs

# Build wheel and sdist
uv build
```
