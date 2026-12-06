# Pitloop v2 Moonshot Brief — The Invisible Control Plane

**Date:** 2026-12-06  
**Scope Mode:** 10x Expansion (radically simpler model/UX) constrained by **zero disruption to active work**.  
**Target Repo:** `pitloop` (public MIT repo)

---

## 1. Deep Immersion Facts (Measured Live `2026-12-06`)

Codebase audit of `pitloop` `v1.0.0`:
- **Size:** `39` Python modules, **`26,392` LOC** (`cli.py` alone is **`4,259` LOC**), **`55` flat CLI subcommands**, `25` SQLite tables.
- **Measured live usage in local SQLite ledger:**
  - **Used daily (wired into core loop/hooks):** `tasks` (`72`), `verifications` (`131`), `critic_reviews` (`138`), `task_events` (`1,452`), `dispatches` (`1,137`), `launches` (`1,582`), `token_turns` (`427,907`).
  - **Zero live rows (`0` each — 9 entire subsystems unused):** `loop_runs`, `loop_breakers`, `lessons`, `goals`, `task_goals`, `delegation_events`, `shunt_events`, `task_routing`, `decisions`, `agy_stream_totals`.
- **Onboarding & naming debt:** `pitloop --help` still prints `usage: ocx ... OCX v2 task control plane`, dumps 55 unsorted commands, and splits initialization across 3 flags (`profile init`, `models --init`, `config --init`).

**Diagnosis:** Features that require remembering extra CLI commands or flags stay at **0 live usage**, even for the author. Only behavior executed **automatically** inside the 5 verbs already used (`cut`, `run`, `verify`, `review`, `clean`) gets real adoption.

---

## 2. Locked Grill Rulings (Verbatim)

1. **Demand reality:** *"My own daily power-tool first; open-source users are a bonus if it stays lean."*
2. **10x Wedge:** *"Automatic behind-the-scenes defaults (0 extra commands — fold routing/lessons/shunt/rollover into cut->run->verify->review->clean)."*
3. **Scope mode:** *"10x Expansion — Redesign from scratch around a radically simpler model/UX."*
4. **Hard constraint:** *"Take Pitloop to the next level while improving my workflow and not disturbing my work."*

---

## 3. 10% Incremental Path vs. 10x Moonshot Reframe

| Dimension | 10% Incremental Path (`v1.1` as written) | 10x Moonshot ("Invisible Control Plane") |
|---|---|---|
| **Core mental model** | Imperative toolkit (`55` → `65+` opt-in commands) | **5 automatic lifecycle verbs** (`cut`, `run`, `verify`, `review`, `clean`) + `status`, `init`, `loop` |
| **How smart features fire** | User/planner must remember to run `route`, `skill-match`, `learn`, `delegate-run`, `shunt-guard` | **Zero-token middleware** fires automatically inside `cut` / `run` / `review` / `clean` |
| **Routing & learning loop** | `task_routing = 0`, `lessons = 0` (open loop) | `cut` auto-routes & injects `<=3` JIT lessons + skills; `review` auto-mines blockers; `clean` auto-records outcomes (closed loop) |
| **CLI surface & `--help`** | 55 flat commands (`usage: ocx`) | **8 top-level verbs** (`usage: pitloop`); 45 plumbing commands grouped under `pitloop plumbing` with 100% backward-compatible hidden aliases |
| **Maintenance & risk** | Grows past `32k LOC` with more unused code | Shrinks/prunes dead surface; opt-in canary flag (`PITLOOP_AUTO_MW=1`) guarantees **zero disruption** to active work |

---

## 4. Monkey vs. Pedestal Audit

### #1 Monkey (Existential Risk)
**Does auto-wiring `route` + `skill-match` + `learn --match` + automatic `task_routing`/blocker capture into `cut -> run -> verify -> review -> clean` actually improve real task outcomes without adding latency, prompt noise, or workflow regressions?**

If automatic middleware injects noisy skills/lessons that executors ignore, or causes even 1 workflow break, then expanding Pitloop further has negative ROI — the right move would be **pruning** unused subsystems instead of expanding.

### Secondary Risks
- **Non-disruption during live work:** Any CLI contract break would disrupt active planners. Mitigated by 100% backward-compatible hidden aliases and opt-in `PITLOOP_AUTO_MW=1` during the spike.
- **Solo maintenance weight:** `cli.py` at `4,259` LOC makes changes slow and fragile; must split/simplify surface before adding features.
- **Data quality of mined lessons:** Historical `critic_reviews` (`138` rows) may contain repo-specific noise rather than reusable blockers; must test on real history before wiring live.

### Pedestal Ban List (FORBIDDEN Until #1 Monkey Graduates)
- No `v1.1` `worktree.toml` APFS/port provisioner.
- No `v1.1` native Windows parity or `windows-latest` CI.
- No `v1.1` quota failover or `doctor --fix`.
- No `v1.3` declarative TOML harness manifests (Aider/OpenCode/Goose).
- No PyPI / Homebrew distribution push.
- No big-bang `src/ocx` → `src/pitloop` internal rename yet.
- **No new standalone top-level CLI commands.**

---

## 5. Rapid Eval Probe & Written Kill / Graduate Criteria

**Hypothesis:** Wiring zero-token middleware (`route`, `skill-match`, `learn --match`, automatic outcome/blocker recording) into the existing 5-verb pipeline behind opt-in `PITLOOP_AUTO_MW=1` produces genuinely helpful routing/lessons (`>= 70%` useful) at `< 50ms` overhead and `0` regressions across 10 real tasks.

**Two-Step Falsification Probe (1 day build + 10 real tasks):**
1. **5-minute zero-code historical test:** Run `pitloop learn --mine` against a read-only copy of the real `ocx.db` (`138` historical `critic_reviews`) and inspect the actual mined candidates with the human.
2. **Disposable canary spike (`spike/invisible-middleware`):** Wire automatic middleware inside `cut` / `review` / `clean` behind `PITLOOP_AUTO_MW=1` + clean 8-verb `--help` (keeping all legacy subcommands working silently). Run across 10 real personal/sandbox tasks.

### Kill Criteria (Clean Pivot / Delete — Treated as a Win!)
1. **Lesson signal failure:** Mining the `138` historical reviews yields `< 2` genuinely useful lessons, OR auto-injected lessons/skills are rated noise on `>= 40%` of the 10 spike tasks → **Kill JIT lessons / auto-skill injection and archive unused subsystems.**
2. **Latency or stability failure:** Middleware adds `> 100ms` p95 to `cut`, OR causes **even 1** unexpected failure in existing `cut -> run -> verify -> review -> clean` scripts → **Kill auto-wiring; keep 5-verb core lean.**
3. **Routing rejection:** User overrides auto-routed executor/tier on `> 70%` of the 10 tasks → **Kill empirical auto-routing; keep static `models.toml` tiers only.**

### Graduate Criteria (Unlock Full v2 Simplification)
1. `>= 3` real lessons mined from historical reviews are approved as genuinely useful.
2. `< 50ms` p95 added latency on `cut` (measured live).
3. `822/822` Python tests pass + `10/10` canary tasks complete with `0` regressions or caller breakage.
4. `>= 70%` of auto-routed / auto-injected hints rated helpful (not noise).

---

## 6. Phased Rollout (Zero Disruption to Live Work)

- **Phase 0 (Now, 5 min, zero code):** Run read-only `pitloop learn --mine` on a copy of `ocx.db` to validate real blocker signal before writing a line of code.
- **Phase 1 (Hold-safe, throwaway branch in `pitloop`):** Execute `06-v2-spike-packet.md` behind `PITLOOP_AUTO_MW=1` + 8-verb `--help` cleanup (`usage: pitloop`, `pitloop init`).
- **Phase 2 (After `Master-planner` GO):** Flip `~/.local/bin/{pitloop,ocx2}` to `projects/pitloop/src`, wire rollover hooks, retire `projects/ocx`, and dogfood `PITLOOP_AUTO_MW=1` across 10 real tasks.
- **Phase 3 (Only if Graduate Criteria pass):** Make invisible middleware default-on, split `cli.py` into clean subpackages, prune/archive any subsystem still at `0` rows after 30 days, THEN revisit `v1.1` (`worktree.toml`, `doctor --fix`).
