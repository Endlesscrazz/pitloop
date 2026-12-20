"""Profile separation for rollover texts, role tokens, Codex session roots and project attribution.

The core ships neutral defaults. A profile's workflow.toml can restore any wording, and a
synthetic profile must reproduce the outputs recorded from the code before the split.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ocx import harness_hooks
from ocx.config import load_workflow_policy
from ocx.harness_hooks import default_pending_rollover_dir, handle_rollover_event, run_pane_clear
from ocx.schema import RolloverPolicySpec
from ocx.tokens import attribute_cwd, default_codex_sessions_dirs

ROOT = Path(__file__).resolve().parents[1]
ORACLE = ROOT / "tests" / "fixtures" / "rollover_and_tokens_parity_oracle.json"
EXAMPLES = ROOT / "examples" / "profiles"
BT = chr(96)

# Synthetic profile that restores the wording the core used before the split.
PARITY_WORKFLOW_TOML = r'''
[rollover]
generic_role_tokens = ["Work", " side ", ""]
request_handoff_template = "Context reached {pct}% ({threshold_pct}% rollover trigger). Write a concise <=400-word handoff to `{target_path}` with this exact structure. Header (one line): <role> (<pane>) · Playbook: <path or none> · Waiting on user: yes (<what>) / no. Take the role from the role stamp, launcher/pane title, or prior handoff; never guess it from cwd. (1) ## Intent & locked rulings: goal, state, verbatim user rulings/approvals with IDs, SHAs, and blockers. (2) ## Active work & monitors: open packets/PRs, unpushed commits, pending doc/status sync, and the monitor/status commands needed to re-attach. (3) ## Next three actions: exact next steps; at most two on-demand file pointers, no startup reading list. Do not start new work; finish writing the file and stop."
resume_nudge_template = "Context rollover complete ({harness}). Handoff saved at {handoff_path}; If `Waiting on user` is `yes`, report state and wait; otherwise re-attach listed monitors and start from the \"Next three actions\" section of the handoff. If anything looks truncated or missing, read {handoff_path} in full first."
session_start_prefix_template = "Pitloop auto-rollover handoff loaded from `{handoff_path}`. If `Waiting on user` is `yes`, report state and wait; otherwise re-attach listed monitors and start from `## Next three actions` below; read `{handoff_path}` directly if any section was omitted."
fallback_warning_template = "WARNING: Pitloop auto-rollover fell back to an auto-generated stub (no handoff file was found at `{handoff_path}`). Recover locked rulings from your handoff directory or STATUS.md before acting.\n\n"
fallback_next_actions = ["Check `git status` and active tasks via `pitloop status`.", "Re-attach any active background monitors or pending reviews.", "Continue from the most recent locked decisions."]

[tokens]
codex_sessions_dirs = ["~/.codex-uni/sessions", "~/.codex/sessions", "~/.codex-uni/sessions"]
projects_subroots = ["Clones"]
'''

CORE_ROLE_TOKENS = frozenset({"claude", "codex", "agy", "session"})


class ProfileEnv:
    """A hermetic home plus an active profile directory, chosen through PITLOOP_CONFIG_PATH."""

    def __init__(self, test: unittest.TestCase, workflow: str | None = None):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.home = self.root / "home"
        self.home.mkdir()
        self.profile = self.root / "profile"
        self.profile.mkdir()
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.diagnostics = self.root / "diagnostics.jsonl"
        if workflow is not None:
            self.write(workflow)
        env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PITLOOP_CONFIG_PATH": str(self.profile / "config.json"),
            "PITLOOP_DIAGNOSTICS_PATH": str(self.diagnostics),
        }
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        test.addCleanup(patcher.stop)

    def write(self, workflow: str) -> Path:
        path = self.profile / "workflow.toml"
        path.write_text(workflow, encoding="utf-8")
        return path

    def rows(self) -> list[dict]:
        if not self.diagnostics.is_file():
            return []
        return [json.loads(line) for line in self.diagnostics.read_text(encoding="utf-8").splitlines() if line]


def request_handoff(ws: Path, state: Path, harness: str, **kwargs) -> tuple[dict, str]:
    """Run one Stop above the trigger; return the output and the target path it named."""
    out = handle_rollover_event(harness, "stop", {"session_id": "s1", "cwd": str(ws), "pct": 55},
                                env={}, state_dir=state, spawn_clear=False, **kwargs)
    reason = out.get("reason", "")
    marker = "handoff to " + BT
    start = reason.find(marker)
    target = ""
    if start >= 0:
        start += len(marker)
        target = reason[start:reason.index(BT, start)]
    return out, target


def nudge(harness: str, handoff_path: str, pending: Path, **kwargs) -> str:
    prompts: list[str] = []

    def runner(argv, **kw):
        if "prompt" in argv:
            prompts.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    result = run_pane_clear(harness=harness, pane_id="demo-pane", handoff_path=handoff_path, pending_dir=pending,
                            runner=runner, sleep_fn=lambda _: None, **kwargs)
    assert result["ok"], result
    return prompts[0]


def session_start_banner(ws: Path, state: Path, body: str, *, fallback: bool, **kwargs) -> tuple[str, Path]:
    hpath = state.parent / f"{state.name}-handoff.md"
    hpath.write_text(body, encoding="utf-8")
    harness_hooks._stage_pending_handoff(pending_dir=default_pending_rollover_dir(state), harness="claude",
                                         cwd=str(ws), pane_id="", handoff_path=hpath, session_id="old",
                                         is_fallback=fallback)
    out = handle_rollover_event("claude", "session-start", {"session_id": "new", "cwd": str(ws)}, env={},
                                state_dir=state, spawn_clear=False, **kwargs)
    return out["hookSpecificOutput"]["additionalContext"], hpath


class ParityOracleTests(unittest.TestCase):
    """A synthetic profile reproduces every recorded base output byte for byte."""

    @classmethod
    def setUpClass(cls):
        cls.oracle = json.loads(ORACLE.read_text(encoding="utf-8"))
        cls.synthetic = cls.oracle["placeholders"]["target_path"]

    def setUp(self):
        self.env = ProfileEnv(self, PARITY_WORKFLOW_TOML)
        self.policy = load_workflow_policy(self.env.profile / "workflow.toml")
        self.assertEqual(self.policy.diagnostics, ())
        # Each output is checked twice: policy passed in, and policy read from the active profile.
        self.modes = {"explicit": {"rollover_policy": self.policy.rollover}, "active_profile": {}}

    def test_request_handoff_matches_for_every_harness(self):
        expected = self.oracle["rollover"]["request_handoff"]
        self.assertEqual(expected["threshold_pct"], harness_hooks.DEFAULT_THRESHOLD_PCT)
        for mode, kwargs in self.modes.items():
            for harness, case in expected["by_harness"].items():
                with self.subTest(mode=mode, harness=harness):
                    out, target = request_handoff(self.env.ws, self.env.root / f"st-{mode}-{harness}", harness,
                                                  **kwargs)
                    self.assertTrue(target.startswith(str(self.env.ws)), target)
                    self.assertEqual(out["decision"], case["decision"])
                    self.assertEqual(out["reason"].replace(target, self.synthetic), case["reason"])

    def test_resume_nudge_matches_for_every_harness(self):
        for mode, kwargs in self.modes.items():
            for harness, text in self.oracle["rollover"]["resume_nudge"].items():
                with self.subTest(mode=mode, harness=harness):
                    got = nudge(harness, self.synthetic, self.env.root / "pending-nudge", **kwargs)
                    self.assertEqual(got, text)

    def test_session_start_prefix_and_fallback_warning_match(self):
        recorded = self.oracle["rollover"]["session_start"]
        body = recorded["handoff_body"]
        for mode, kwargs in self.modes.items():
            for name, fallback in (("prefix_normal", False), ("prefix_fallback", True)):
                with self.subTest(mode=mode, case=name):
                    banner, hpath = session_start_banner(
                        self.env.ws, self.env.root / f"start-{mode}-{name}", body, fallback=fallback, **kwargs)
                    self.assertTrue(banner.endswith(body))
                    prefix = banner[: -len(body)].replace(str(hpath), self.synthetic)
                    self.assertEqual(prefix, recorded[name])

    def test_fallback_next_actions_match(self):
        for mode, kwargs in self.modes.items():
            with self.subTest(mode=mode):
                target = self.env.root / f"fallback-{mode}.md"
                with patch.object(harness_hooks, "_utc_now_iso", return_value="2000-01-01T00:00:00Z"):
                    harness_hooks._write_fallback_handoff(
                        target, "claude", self.oracle["placeholders"]["workspace"], role_hint="demo-planner",
                        pane_id="demo-pane", git_branch="demo-branch", **kwargs)
                self.assertEqual(target.read_text(encoding="utf-8"), self.oracle["rollover"]["fallback_handoff"])

    def test_role_tokens_match(self):
        active = harness_hooks._resolve_rollover_policy()
        self.assertEqual(active, self.policy.rollover)
        for hint, tokens in self.oracle["rollover"]["role_tokens"].items():
            with self.subTest(hint=hint):
                self.assertEqual(sorted(harness_hooks._role_tokens(hint, active)), tokens)

    def test_codex_session_roots_match(self):
        home = self.env.home
        recorded = self.oracle["tokens"]["codex_sessions_dirs"]

        def scan() -> list[str]:
            return ["~" + str(path)[len(str(home)):] for path in default_codex_sessions_dirs()]

        self.assertEqual(scan(), recorded["none"])
        (home / ".codex" / "sessions").mkdir(parents=True)
        self.assertEqual(scan(), recorded["primary"])
        (home / ".codex-uni" / "sessions").mkdir(parents=True)
        self.assertEqual(scan(), recorded["both"])

    def test_attribute_cwd_matches(self):
        subroots = self.policy.tokens.projects_subroots
        for case in self.oracle["tokens"]["attribute_cwd"]:
            with self.subTest(cwd=case["cwd"], sidechain=case["is_sidechain"]):
                expected = tuple(case["result"])
                self.assertEqual(attribute_cwd(case["cwd"], is_sidechain=case["is_sidechain"]), expected)
                self.assertEqual(attribute_cwd(case["cwd"], is_sidechain=case["is_sidechain"],
                                               projects_subroots=subroots), expected)


class ZeroConfigTests(unittest.TestCase):
    """With no workflow.toml the core is neutral and records no diagnostic."""

    def setUp(self):
        self.env = ProfileEnv(self)

    def test_role_tokens_are_the_neutral_core_set(self):
        policy = harness_hooks._resolve_rollover_policy()
        self.assertEqual(policy, RolloverPolicySpec())
        self.assertEqual(harness_hooks._generic_role_tokens(policy), CORE_ROLE_TOKENS)
        self.assertEqual(harness_hooks._role_tokens("work-side-demo-planner", policy),
                         {"work", "side", "demo", "planner"})
        self.assertEqual(harness_hooks._role_tokens("claude-codex-agy-session-alpha"), {"alpha"})

    def test_only_the_primary_codex_root_is_scanned(self):
        (self.env.home / ".codex-uni" / "sessions").mkdir(parents=True)
        self.assertEqual(default_codex_sessions_dirs(), [])
        primary = self.env.home / ".codex" / "sessions"
        primary.mkdir(parents=True)
        self.assertEqual(default_codex_sessions_dirs(), [primary])

    def test_environment_setting_still_wins(self):
        (self.env.home / ".codex" / "sessions").mkdir(parents=True)
        self.env.write('[tokens]\ncodex_sessions_dirs = ["~/.codex/sessions"]\n')
        with patch.dict(os.environ, {"PITLOOP_CODEX_SESSIONS_DIRS": ""}):
            self.assertEqual(default_codex_sessions_dirs(), [])
        with patch.dict(os.environ, {"PITLOOP_CODEX_SESSIONS_DIRS": "/synthetic/a:/synthetic/b"}):
            self.assertEqual(default_codex_sessions_dirs(), [Path("/synthetic/a"), Path("/synthetic/b")])

    def test_projects_subroot_is_kept_as_the_project(self):
        for subroot in ("clones", "Clones"):
            with self.subTest(subroot=subroot):
                self.assertEqual(attribute_cwd(f"/synthetic/projects/{subroot}/demo-repo"),
                                 (subroot, None, "planner"))
        self.assertEqual(attribute_cwd("/synthetic/projects/demo-repo/src"), ("demo-repo", None, "planner"))

    def test_core_texts_are_neutral(self):
        out, target = request_handoff(self.env.ws, self.env.root / "state", "claude")
        self.assertEqual(out["decision"], "block")
        self.assertIn(target, out["reason"])
        self.assertIn("## Next three actions", out["reason"])
        text = nudge("codex", "/synthetic/h.md", self.env.root / "pending")
        self.assertTrue(text.startswith("Context rollover complete (codex). Handoff saved at /synthetic/h.md"))
        banner, _ = session_start_banner(self.env.ws, self.env.root / "start", "# H\nbody", fallback=True)
        self.assertTrue(banner.startswith("WARNING: Pitloop auto-rollover fell back"))
        for output in (out["reason"], text, banner):
            for profile_only in ("Waiting on user", "locked rulings", "Playbook", "STATUS.md"):
                self.assertNotIn(profile_only, output)

    def test_missing_workflow_records_a_diagnostic_only_on_rollover_paths(self):
        state = self.env.root / "missing-state"
        payload = {"session_id": "s1", "cwd": str(self.env.ws)}
        below = handle_rollover_event("claude", "stop", {**payload, "pct": 10}, env={}, state_dir=state,
                                      spawn_clear=False)
        self.assertEqual(below, {})
        self.assertEqual(self.env.rows(), [])  # an ordinary turn below the trigger never loads the policy
        out, target = request_handoff(self.env.ws, state, "claude")
        self.assertEqual(out["decision"], "block")
        self.assertIn("## Next three actions", out["reason"])
        self.assertNotIn("Waiting on user", out["reason"])
        rows = self.env.rows()
        self.assertEqual({row["kind"] for row in rows}, {"rollover_policy"})
        self.assertIn("file not found", "\n".join(row["detail"] for row in rows))
        self.assertEqual(handle_rollover_event("claude", "stop", {**payload, "pct": 60}, env={}, state_dir=state,
                                               spawn_clear=False), {})
        self.assertTrue(Path(target).is_file())
        start = handle_rollover_event("claude", "session-start", {"session_id": "s2", "cwd": str(self.env.ws)},
                                      env={}, state_dir=state, spawn_clear=False)
        banner = start["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(banner.startswith("WARNING: Pitloop auto-rollover fell back"))
        self.assertNotIn("Waiting on user", banner)
        self.assertEqual({row["kind"] for row in self.env.rows()}, {"rollover_policy"})


class GracefulDegradeTests(unittest.TestCase):
    """A broken profile never raises and never stops Stop or SessionStart; it falls back with a diagnostic."""

    def setUp(self):
        self.core = ProfileEnv(self)  # an empty profile gives the neutral reference outputs
        self.env = ProfileEnv(self)  # created last, so its settings are the active ones

    def full_cycle(self, env: ProfileEnv, **kwargs) -> dict[str, str]:
        state = env.root / "cycle-state"
        first, target = request_handoff(env.ws, state, "claude", **kwargs)
        second = handle_rollover_event("claude", "stop", {"session_id": "s1", "cwd": str(env.ws), "pct": 60},
                                       env={}, state_dir=state, spawn_clear=False, **kwargs)
        self.assertEqual(second, {})
        start = handle_rollover_event("claude", "session-start", {"session_id": "s2", "cwd": str(env.ws)},
                                      env={}, state_dir=state, spawn_clear=False, **kwargs)
        banner = start["hookSpecificOutput"]["additionalContext"]
        fallback = Path(target).read_text(encoding="utf-8")
        return {
            "decision": first["decision"],
            "reason": first["reason"].replace(target, "<target>"),
            "banner_head": banner.split("# HANDOFF")[0].replace(target, "<target>"),
            "actions": fallback.split("## Next three actions\n")[1],
            "nudge": nudge("claude", "<target>", env.root / "pending", **kwargs),
        }

    def neutral(self) -> dict[str, str]:
        with patch.dict(os.environ, {"PITLOOP_CONFIG_PATH": str(self.core.profile / "config.json"),
                                     "PITLOOP_DIAGNOSTICS_PATH": str(self.core.diagnostics)}):
            return self.full_cycle(self.core)

    def test_malformed_workflow_toml_uses_core_texts_with_a_diagnostic(self):
        expected = self.neutral()
        for content in ("[rollover\n", "\xff\xfe", "rollover = 3\n"):
            with self.subTest(content=content):
                (self.env.profile / "workflow.toml").write_text(content, encoding="utf-8",
                                                                errors="surrogateescape")
                if self.env.diagnostics.exists():
                    self.env.diagnostics.unlink()
                shutil.rmtree(self.env.root / "cycle-state", ignore_errors=True)
                self.assertEqual(self.full_cycle(self.env), expected)
                kinds = {row["kind"] for row in self.env.rows()}
                self.assertEqual(kinds, {"rollover_policy"})

    def test_bad_placeholders_and_blank_output_use_core_texts_with_a_diagnostic(self):
        expected = self.neutral()
        bad = ["{missing}", "{0}", "{pct", "   ", "{pct.real.nope}"]
        for template in bad:
            policy = RolloverPolicySpec(
                request_handoff_template=template, resume_nudge_template=template,
                session_start_prefix_template=template, fallback_warning_template=template,
                fallback_next_actions=("", "  "),
            )
            with self.subTest(template=template):
                if self.env.diagnostics.exists():
                    self.env.diagnostics.unlink()
                shutil.rmtree(self.env.root / "cycle-state", ignore_errors=True)
                self.assertEqual(self.full_cycle(self.env, rollover_policy=policy), expected)
                details = "\n".join(row["detail"] for row in self.env.rows())
                for key in ("request_handoff_template", "resume_nudge_template", "session_start_prefix_template",
                            "fallback_warning_template", "fallback_next_actions"):
                    self.assertIn(f"rollover.{key}", details)

    def test_diagnostic_and_loader_failures_never_raise(self):
        expected = self.neutral()
        policy = RolloverPolicySpec(request_handoff_template="{missing}", resume_nudge_template="{0}")
        with patch("ocx.schema.record_diagnostic", side_effect=RuntimeError("diagnostics down")):
            self.assertEqual(self.full_cycle(self.env, rollover_policy=policy), expected)
        shutil.rmtree(self.env.root / "cycle-state", ignore_errors=True)
        with patch("ocx.config.load_workflow_policy", side_effect=RuntimeError("loader down")):
            self.assertEqual(self.full_cycle(self.env), expected)
        self.assertIn("loader down", "\n".join(row["detail"] for row in self.env.rows()))
        with patch("ocx.tokens.load_workflow_policy", side_effect=RuntimeError("loader down")):
            self.assertEqual(default_codex_sessions_dirs(), [])
            self.assertEqual(attribute_cwd("/synthetic/projects/fresh/demo-repo"), ("fresh", None, "planner"))

    def test_blocks_keep_one_blank_line_before_the_next_text(self):
        body = "# H\nbody"
        cases = {
            "Prefix {handoff_path}": "Prefix {path}\n\n",
            "Prefix {handoff_path}\n": "Prefix {path}\n\n",
            "Prefix {handoff_path}\n\n": "Prefix {path}\n\n",
            "Prefix {handoff_path}\n\n\n": "Prefix {path}\n\n\n",
        }
        for index, (template, expected) in enumerate(cases.items()):
            with self.subTest(template=template):
                policy = RolloverPolicySpec(session_start_prefix_template=template,
                                            fallback_warning_template="Warn " + template)
                banner, hpath = session_start_banner(self.env.ws, self.env.root / f"blank-{index}", body,
                                                     fallback=True, rollover_policy=policy)
                want = "Warn " + expected.format(path=hpath) + expected.format(path=hpath) + body
                self.assertEqual(banner, want)


class ExampleProfileTests(unittest.TestCase):
    """The shipped examples list one subroot; with the list unset the subroot stays the project."""

    CWD = "/synthetic/projects/clones/demo-repo"

    def test_examples_load_cleanly_and_list_the_clones_subroot(self):
        for name in ("fleet", "solo"):
            with self.subTest(profile=name):
                policy = load_workflow_policy(EXAMPLES / name / "workflow.toml")
                self.assertEqual(policy.diagnostics, ())
                self.assertEqual(policy.tokens.projects_subroots, ("clones",))
                self.assertEqual(attribute_cwd(self.CWD, projects_subroots=policy.tokens.projects_subroots),
                                 ("demo-repo", None, "planner"))
                self.assertEqual(attribute_cwd(self.CWD, projects_subroots=()), ("clones", None, "planner"))

    def test_active_example_profile_unwraps_and_unset_profile_does_not(self):
        for name in ("fleet", "solo"):
            with self.subTest(profile=name):
                env = ProfileEnv(self)
                shutil.copy(EXAMPLES / name / "workflow.toml", env.profile / "workflow.toml")
                self.assertEqual(attribute_cwd(self.CWD), ("demo-repo", None, "planner"))
                self.assertEqual(attribute_cwd("/synthetic/projects/Clones/demo-repo"),
                                 ("Clones", None, "planner"))
                (env.profile / "workflow.toml").unlink()
                self.assertEqual(attribute_cwd(self.CWD), ("clones", None, "planner"))
                self.assertEqual(env.rows(), [])


if __name__ == "__main__":
    unittest.main()
