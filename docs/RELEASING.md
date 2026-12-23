# Releasing Pitloop

Releases run from a `v*` tag through `.github/workflows/release.yml`.
The workflow uses no long-lived PyPI token.

## One-time setup

### PyPI Trusted Publisher
1. Sign in to pypi.org and open the `pitloop` project (or "Publishing" for a new project).
2. Add a GitHub trusted publisher with these values:
   - Owner: `Endlesscrazz`
   - Repository: `pitloop`
   - Workflow: `release.yml`
   - Environment: `pypi`
3. In GitHub, create the `pypi` environment (Settings > Environments). Add required reviewers if you want a manual gate.

### Homebrew tap (optional)
1. Create the public repository `Endlesscrazz/homebrew-tap`.
2. Create a fine-grained token with Contents read/write on that repository only.
3. Save it as the Actions secret `HOMEBREW_TAP_TOKEN` in `Endlesscrazz/pitloop`.

Without the secret, the workflow skips the tap update.

## Release steps
1. After the freeze, set `project.version` once in `pyproject.toml`. Update the stable links
   in README and the shipped section in PLAN. Merge to `main`. Both Python packages
   read installed metadata and fall back to the checkout’s project file.
   During a release freeze, preview builds and the stable tag share the target `<version>`.
   Use `pitloop --version` on preview builds. A development checkout reports HEAD.
   The CI wheel reports its embedded revision. Git installs with direct URL metadata report the requested ref and commit.
   Other builds report a SHA-256 digest of the installation RECORD.
   That digest identifies local files and cannot prove tag provenance. Check the tag and published artifact checksum
   before treating a build as a release.
2. Tag and push: `git tag v<version> && git push origin v<version>`.
3. The workflow then:
   - checks the tag equals `v<version>` from `pyproject.toml`;
   - runs the Python and Node test suites;
   - builds the wheel and sdist with `uv build`;
   - publishes to PyPI by OIDC;
   - creates the GitHub Release with `dist/*`;
   - updates `Formula/pitloop.rb` in the tap, if the token exists.

## Render the formula by hand
```bash
python3 scripts/render_homebrew_formula.py --version 1.6.0 \
  --sha256 <sha256-of-tag-tarball> --output /tmp/pitloop.rb
```
