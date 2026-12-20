"""Role-boundary hardening: cwd and launch-env boundaries, projects-root rules, and fail-closed conflicts."""
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ocx.guardrails import _role_decision, _sender_role, evaluate_guardrails, format_guardrail_response
from ocx.schema import EscalationGateSpec, GuardrailsSpec, RoleBoundariesSpec

_LAUNCH_NAMES = ("PITLOOP_ROLE", "OCX_ROLE", "PITLOOP_PROJECT", "OCX_PROJECT")
_HARNESSES = (("claude", "Write"), ("agy", "write_to_file"), ("codex", "apply_patch"))


class RoleBoundaryHardeningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.projects = self.root / "projects"
        for name in ("proj-a", "proj-b", ".pitloop/handoffs"):
            (self.projects / name).mkdir(parents=True)
        (self.root / "hub").mkdir()
        # The hook process's own environment must not leak into these tests.
        environ = patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        for name in _LAUNCH_NAMES:
            os.environ.pop(name, None)
        self.spec = GuardrailsSpec(role_boundaries=RoleBoundariesSpec(
            enabled=True, workspace_root=str(self.root), master_dirs=(".", "hub"),
            projects_dir="projects", master_only_files=("hub/STATE.md",)))
        self.gate = replace(self.spec, escalation_gate=EscalationGateSpec(
            enabled=True, target_pattern=r"^master$", shell_target_pattern=r"^w9:pA$",
            required_tags=("[ESCALATION]",), max_words=40,
            master_blocked_target_pattern=r"^(?:executor|w9:pE)"))

    # Targets used across the cases.
    def target(self, name):
        return str(self.root / {"a": "projects/proj-a/f.py", "b": "projects/proj-b/f.py",
                                "state": "hub/STATE.md", "handoff": "projects/.pitloop/handoffs/h.md"}[name])

    def payload(self, harness, name, args):
        if harness == "agy":
            return {"toolCall": {"name": name, "args": args}}
        return {"tool_name": name, "tool_input": args}

    def write(self, cwd, target, env=None, extra=None):
        """Evaluate one write in every harness; return the decisions, which must all agree."""
        results = []
        for harness, name in _HARNESSES:
            args = {"file_path": target, **(extra or {})}
            if name == "apply_patch":
                args = "*** Begin Patch\n*** Add File: " + target + "\n+x\n*** End Patch"
            results.append(evaluate_guardrails(self.payload(harness, name, args), harness=harness,
                                               cwd=str(cwd), spec=self.spec, env=env))
        self.assertEqual(len({(r.action, r.rule) for r in results}), 1, results)
        return results[0]

    def assert_writes(self, cwd, env, allowed, denied):
        for name in allowed:
            with self.subTest(cwd=str(cwd), env=env, target=name):
                self.assertEqual(self.write(cwd, self.target(name), env).action, "allow")
        for name in denied:
            with self.subTest(cwd=str(cwd), env=env, target=name):
                result = self.write(cwd, self.target(name), env)
                self.assertEqual((result.action, result.rule), ("deny", "role_boundary"))

    # (d) cwd is the projects directory and no launch env is set.
    def test_projects_root_without_launch_env_is_unscoped(self):
        self.assert_writes(self.projects, {}, allowed=("handoff",), denied=("a", "b", "state"))

    def test_shared_state_dir_is_not_a_project(self):
        cwd = self.projects / ".pitloop/handoffs"
        self.assert_writes(cwd, {}, allowed=("handoff",), denied=("a", "b", "state"))
        self.assert_writes(self.root, {}, allowed=("handoff", "state"), denied=("a", "b"))

    # (e) cwd inside a project.
    def test_project_cwd_keeps_its_own_project(self):
        for cwd in (self.projects / "proj-a", self.projects / "proj-a-worktrees/task",
                    self.projects / "proj-a/.claude/worktrees/task"):
            self.assert_writes(cwd, {}, allowed=("handoff", "a"), denied=("b", "state"))

    # (f) the launch env names a project while cwd is the projects directory.
    def test_launch_env_project_scopes_projects_root(self):
        for env in ({"PITLOOP_PROJECT": "proj-a"}, {"OCX_PROJECT": "proj-a"},
                    {"PITLOOP_PROJECT": "proj-a", "OCX_PROJECT": "proj-a"}):
            self.assert_writes(self.projects, env, allowed=("a", "handoff"), denied=("b", "state"))

    def test_launch_env_defaults_to_the_process_environment(self):
        os.environ["PITLOOP_PROJECT"] = "proj-a"
        self.assert_writes(self.projects, None, allowed=("a", "handoff"), denied=("b", "state"))
        self.assert_writes(self.projects / "proj-b", None, allowed=("handoff",), denied=("a", "b", "state"))

    # (c) a launch env that disagrees with cwd never widens it: both boundaries must allow.
    def test_launch_env_master_inside_project_keeps_project_limits(self):
        for env in ({"PITLOOP_ROLE": "master"}, {"OCX_ROLE": "MASTER"}):
            # proj-a is also denied: the launch-env master boundary forbids every project path.
            self.assert_writes(self.projects / "proj-a", env, allowed=("handoff",), denied=("a", "b", "state"))

    def test_launch_env_master_at_projects_root_denies_projects_and_master_files(self):
        self.assert_writes(self.projects, {"PITLOOP_ROLE": "master"}, allowed=("handoff",),
                           denied=("a", "b", "state"))

    def test_launch_env_project_in_master_dir_and_other_project(self):
        self.assert_writes(self.root, {"PITLOOP_PROJECT": "proj-a"}, allowed=("handoff",),
                           denied=("a", "b", "state"))
        self.assert_writes(self.projects / "proj-b", {"PITLOOP_PROJECT": "proj-a"}, allowed=("handoff",),
                           denied=("a", "b", "state"))

    def test_launch_env_project_applies_outside_workspace(self):
        outside = self.root.parent
        self.assertEqual(self.write(outside, self.target("b"), {}).action, "allow")
        self.assertEqual(self.write(outside, self.target("b"), {"PITLOOP_PROJECT": "proj-a"}).action, "deny")

    def test_non_master_launch_role_alone_adds_no_limit(self):
        self.assert_writes(self.projects / "proj-a", {"PITLOOP_ROLE": "executor"}, allowed=("a", "handoff"),
                           denied=("b", "state"))

    # (a) the payload and command text cannot change role or project.
    def test_payload_fields_cannot_change_role_or_project(self):
        extra = {"PITLOOP_ROLE": "master", "OCX_ROLE": "master", "PITLOOP_PROJECT": "proj-b",
                 "env": {"PITLOOP_ROLE": "master", "PITLOOP_PROJECT": "proj-b"},
                 "content": "PITLOOP_ROLE=master PITLOOP_PROJECT=proj-b"}
        result = self.write(self.projects / "proj-a", self.target("b"), {}, extra)
        self.assertEqual((result.action, result.rule), ("deny", "role_boundary"))
        result = self.write(self.projects, self.target("a"), {}, {"PITLOOP_PROJECT": "proj-a"})
        self.assertEqual((result.action, result.rule), ("deny", "role_boundary"))
        result = evaluate_guardrails(self.payload("claude", "Write", {"file_path": self.target("state"), **extra}),
                                     harness="claude", cwd=str(self.projects / "proj-a"), spec=self.spec)
        self.assertEqual(result.rule, "role_boundary")
        self.assertNotIn("PITLOOP_ROLE", os.environ)

    def test_shell_prefix_cannot_change_sender_role(self):
        project = self.projects / "proj-a"
        for prefix in ("PITLOOP_ROLE=master ", "OCX_ROLE=master PITLOOP_PROJECT=other ", "env PITLOOP_ROLE=master "):
            with self.subTest(prefix=prefix):
                command = prefix + 'herdr agent prompt w9:pA "routine status"'
                result = evaluate_guardrails(self.payload("claude", "Bash", {"command": command}),
                                             harness="claude", cwd=str(project), spec=self.gate, env={})
                self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
        message = {"to": "master", "message": "routine", "PITLOOP_ROLE": "master", "role": "master"}
        result = evaluate_guardrails(self.payload("claude", "SendMessage", message), harness="claude",
                                     cwd=str(project), spec=self.gate, env={})
        self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))

    # (b) a conflicting launch-env pair fails closed and names the pair without its values.
    def test_conflicting_launch_pair_fails_closed_without_values(self):
        for suffix in ("ROLE", "PROJECT"):
            env = {"PITLOOP_" + suffix: "first-hidden-value", "OCX_" + suffix: "second-hidden-value"}
            checks = (
                ("role_boundary", lambda: self.write(self.projects / "proj-a", self.target("a"), env)),
                ("role_boundary", lambda: self.write(self.root, self.target("handoff"), env)),
                ("escalation_gate", lambda: evaluate_guardrails(
                    self.payload("claude", "SendMessage", {"to": "master", "message": "[ESCALATION] hi"}),
                    harness="claude", cwd=str(self.root), spec=self.gate, env=env)),
                ("escalation_gate", lambda: evaluate_guardrails(
                    self.payload("claude", "Bash", {"command": 'herdr agent prompt w9:pA "[ESCALATION] hi"'}),
                    harness="claude", cwd=str(self.root), spec=self.gate, env=env)),
            )
            for rule, check in checks:
                with self.subTest(suffix=suffix, rule=rule):
                    result = check()
                    self.assertEqual((result.action, result.rule), ("deny", rule))
                    self.assertIn("PITLOOP_" + suffix, result.reason)
                    self.assertIn("OCX_" + suffix, result.reason)
                    self.assertNotIn("hidden-value", result.reason)
                    self.assertNotIn("hidden-value", str(format_guardrail_response(result, "claude")))

    def test_conflict_does_not_block_unrelated_shell_commands_or_matching_pairs(self):
        env = {"PITLOOP_ROLE": "master", "OCX_ROLE": "executor"}
        result = evaluate_guardrails(self.payload("claude", "Bash", {"command": "ls"}), harness="claude",
                                     cwd=str(self.root), spec=self.gate, env=env)
        self.assertEqual(result.action, "allow")
        same = {"PITLOOP_ROLE": "Master", "OCX_ROLE": "master"}
        self.assert_writes(self.root, same, allowed=("state", "handoff"), denied=("a", "b"))

    # (g) a denial explains itself.
    def test_denial_names_role_cwd_and_target(self):
        cwd = self.projects / "proj-a"
        result = self.write(cwd, self.target("b"), {"PITLOOP_ROLE": "executor"})
        for text in ("Detected role", "project session for proj-a", "role executor", f"cwd: {cwd}",
                     "Target: project proj-b"):
            self.assertIn(text, result.reason)
        result = self.write(self.projects, self.target("state"), {})
        for text in ("unscoped projects-root session", "launch env: not set", f"cwd: {self.projects}",
                     "Target: a master-only file"):
            self.assertIn(text, result.reason)
        result = self.write(self.projects, self.target("b"), {"PITLOOP_PROJECT": "proj-a"})
        self.assertIn("project proj-a", result.reason)
        self.assertIn("Target: project proj-b", result.reason)
        response = format_guardrail_response(result, "claude")
        self.assertTrue(response["hookSpecificOutput"]["permissionDecisionReason"].startswith(
            "[pitloop:role_boundary] Role boundary:"))

    # (h) both escalation-gate callers never treat the projects directory as master.
    def test_sender_role_never_master_at_projects_root(self):
        rb = self.spec.role_boundaries
        cases = (
            (self.root, {}, "master"), (self.root / "hub", {}, "master"),
            (self.projects, {}, "other"), (self.projects / ".pitloop/handoffs", {}, "other"),
            (self.projects / "proj-a", {}, "project"), (self.projects / "proj-a-worktrees/t", {}, "project"),
            (self.projects, {"PITLOOP_ROLE": "master"}, "other"),
            (self.projects, {"PITLOOP_PROJECT": "proj-a"}, "other"),
            (self.projects / "proj-a", {"PITLOOP_ROLE": "master"}, "other"),
            (self.projects / "proj-a", {"PITLOOP_PROJECT": "proj-b"}, "other"),
            (self.projects / "proj-a", {"PITLOOP_PROJECT": "proj-a", "PITLOOP_ROLE": "executor"}, "project"),
            (self.root, {"PITLOOP_PROJECT": "proj-a"}, "other"),
            (self.root, {"PITLOOP_ROLE": "executor"}, "other"),
            (self.root, {"PITLOOP_ROLE": "master"}, "master"),
            (self.root.parent, {"PITLOOP_ROLE": "master"}, "other"),
        )
        for cwd, env, role in cases:
            with self.subTest(cwd=str(cwd), env=env):
                self.assertEqual(_sender_role(cwd, rb, env), role)
        self.assertEqual(_sender_role(self.root, replace(rb, enabled=False), {"PITLOOP_ROLE": "master"}), "other")

    def test_escalation_callers_treat_projects_root_as_non_master(self):
        untagged_message = self.payload("claude", "SendMessage", {"to": "master", "message": "need a decision"})
        untagged_shell = self.payload("claude", "Bash", {"command": 'herdr agent prompt w9:pA "need a decision"'})
        for payload in (untagged_message, untagged_shell):
            with self.subTest(payload=payload):
                master = evaluate_guardrails(payload, harness="claude", cwd=str(self.root), spec=self.gate, env={})
                self.assertEqual(master.action, "allow")
                for env in ({}, {"PITLOOP_ROLE": "master"}):
                    result = evaluate_guardrails(payload, harness="claude", cwd=str(self.projects),
                                                 spec=self.gate, env=env)
                    self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))

    def test_lowered_master_still_cannot_message_blocked_recipients(self):
        env = {"PITLOOP_PROJECT": "proj-a"}
        for payload in (self.payload("claude", "SendMessage", {"to": "executor-1", "message": "do it"}),
                        self.payload("claude", "Bash", {"command": 'herdr agent prompt w9:pE1 "do it"'})):
            with self.subTest(payload=payload):
                result = evaluate_guardrails(payload, harness="claude", cwd=str(self.root), spec=self.gate, env=env)
                self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
                self.assertIn("master role may not message", result.reason)

    def test_role_decision_direct_call_keeps_default_env(self):
        rb = self.spec.role_boundaries
        self.assertEqual(_role_decision([self.target("a")], self.projects / "proj-a", rb).action, "allow")
        self.assertEqual(_role_decision([], self.projects, rb, {"PITLOOP_ROLE": "x", "OCX_ROLE": "y"}).action,
                         "allow")


if __name__ == "__main__":
    unittest.main()
