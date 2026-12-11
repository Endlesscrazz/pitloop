# Pitloop Benchmark Methodology & Reproducible Ledger Record (`S0 → v1.4.0`)

Every number in the README and [`v14-results-2026-12-11.json`](v14-results-2026-12-11.json) comes directly from Pitloop's own read-only SQLite WAL ledgers and CLI reports — never hand-estimated. All repository, workspace, and author identifiers are anonymized.

## Data Sources

1. **S0 Baseline (`2026-12-06`):** [`s0-baseline.json`](s0-baseline.json) (`63` tasks, `427,907` token turns, 5-day Turn-1 median `56,472` tokens, `R3+` heavy review share `33.33%`, `0` shunt events).
2. **S4 Delta (`2026-12-10`):** [`s4-delta-2026-12-09.json`](s4-delta-2026-12-09.json) (`118` tasks, `R3+` reduced to `26.27%`, post-S0 cohort `18.18%`).
3. **Live `v1.4.0` Snapshot (`2026-12-11`):** [`v14-results-2026-12-11.json`](v14-results-2026-12-11.json), generated from two active multi-agent workspace ledgers (Workspace A: `121` total tasks / `58` post-S0; Workspace B Pitloop-native: `53` tasks; `316` 7-day opposite-vendor reviews; `9.67B` 7-day tokens).

## Summary Scorecard (`S0 → v1.4.0`)

| Metric | S0 Baseline (Dec 6) | Live `v1.4.0` (Dec 11) | Delta |
|---|---:|---:|---:|
| **Heavy review loops (`R3+` share)** | `33.33%` (`n=63`) | `13.79%` post-S0 (`n=58`) · `18.87%` native (`n=53`) | **`-19.54 pp`** / **`-14.46 pp`** |
| **Claude Turn-1 startup context (median)** | `56,472` tokens | `39,576` tokens (`n=161` sessions) | **`-29.9%` (`-16,896` tok)** |
| **Human touches / task (North Star)** | `2.60` (Workspace A) | `1.23` (Workspace B Pitloop-native) | **`-52.7%`** |
| **Median human wait / task** | `54.6 min` | `3.8 min` | **`-93.0%`** |
| **Median wall time / task** | `150.1 min` | `27.9 min` | **`5.4x faster`** |
| **7-day prompt cache-hit ratio** | — | `96.51%` across `9.67B` tokens | `$8,084.74` API-equiv (`$0` marginal on subs) |
| **Opposite-vendor critic missed defects** | — | `0` across `316` reviews | `83` real product bugs caught & fixed |
| **Stage 1 deterministic verifications** | — | `320` runs (`263` pass, `57` pre-review blocks) | Caught before review/human |
| **Large-read Shunt Guard** | `0` events | `10` blocked reads (`18,358` raw lines) | Kept out of LLM context |
| **Automated test suite** | `822` Py + `330` Mod | `2,264` Py (80 modules) + `359` Mod | **`2,623` total (`+128%`)** |

## Reproduce on Your Own Ledger

Run these read-only commands on any Pitloop workspace profile:

```bash
# 1. 7-day tokens, API-equivalent cost, cache-hit ratio, human touches, and critic health
pitloop insights --json

# 2. Per-repository empirical routing scores (pass rate, review rounds, first-pass rate, mean tokens)
pitloop calibrate --routing --json

# 3. Blocker patterns mined from repeated Stage 2 critic reviews (dry-run proposals)
pitloop learn --mine --json

# 4. Critic precision and Cohen's kappa
pitloop calibrate --json
```

## Notes & Caveats

- **API-equivalent cost vs. actual spend:** `pitloop insights` prices every recorded turn using weighted public API rates (including prompt-cache discounts). On fixed developer subscriptions (Claude Max, ChatGPT Plus/Pro, etc.), actual marginal API spend is `$0`; the API-equivalent dollar figure measures relative model/harness burn and quota pressure.
- **Cross-workspace velocity comparison:** Workspace A (`2.60` human touches/task) includes mixed legacy and long-running manual approvals, whereas Workspace B (`1.23` human touches/task, `27.9 min` median wall time) ran end-to-end through Pitloop's `cut → run → verify → review → clean` pool lifecycle.
- **Self-learning graduation:** Invisible Middleware (`PITLOOP_AUTO_MW`) became default-on in `v1.4.0`. Subsequent benchmark snapshots will track approved-lesson catch rates (`lessons.catch_count`) and routing lift over time.
