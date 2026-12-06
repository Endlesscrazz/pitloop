# Verification of the redline v2 review · 2026-12-04

Each claim in `2026-12-04-redline-v2-review.md` that the v3 docs rely on, and what a direct check showed.

| Claim in the review | Check | Result |
|---|---|---|
| `loopdeck` is free on PyPI, npm, crates.io, Homebrew core and cask | Same registry endpoints, read again | Confirmed: all return 404 |
| GitHub user `loopdeck` is taken; top repo by that name has 10 stars | GitHub API | Confirmed |
| No collision for the name | Search for the sound-alike "Loupedeck" | **Missed by the review.** Loupedeck is a console and software brand; Logitech bought the company in 2023. A Homebrew cask and an npm package named `loupedeck` exist, and GitHub lists about 170 repos. Trademark listings show LOUPEDECK as a registered US word mark in Class 9 (registration 5494591, filed 2017, registered 2018), owner named as Logitech Europe S.A. Secondary sources, read 2026-12-04; the official register was not read. No product named "Loopdeck" was found in two web searches. |
| Claude Code reads `AGENTS.md` only when no `CLAUDE.md` exists | Claude Code docs, memory page | Confirmed. Also: needs a recent version, a setting can load both, and nothing under `.agents/` is read. Docs only; no live probe yet. |
| Codex CLI and Gemini CLI read `AGENTS.md` | Not checked | Unverified |
| The store opens SQLite with no WAL and no busy timeout | Read `store.py` and `schema.py` on the Wave 3 branch | **Not as stated.** The store runs the schema script on open, and that script sets WAL. Python's default connection timeout gives a 5-second busy wait. Neither is stated or tested, and there is no write retry. |
| Rule-sync tools dirty the working tree; users complain | One issue search on the rulesync repo | Not confirmed by that search. The design rule is adopted anyway. |
| Diagram labels fall below 14px | Font sizes in the page source | Confirmed: several SVG labels between 9.8px and 12.5px |
| Review loops saturate agent context | Not checked | Unverified; not cited in the docs |
