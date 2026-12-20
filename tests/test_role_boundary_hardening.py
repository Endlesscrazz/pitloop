"""Role-boundary hardening: cwd and launch-env boundaries, projects-root rules, and fail-closed conflicts."""
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ocx import config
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

    # cwd is the projects directory and no launch env is set.
    def test_projects_root_without_launch_env_is_unscoped(self):
        self.assert_writes(self.projects, {}, allowed=("handoff",), denied=("a", "b", "state"))

    def test_shared_state_dir_is_not_a_project(self):
        cwd = self.projects / ".pitloop/handoffs"
        self.assert_writes(cwd, {}, allowed=("handoff",), denied=("a", "b", "state"))
        self.assert_writes(self.root, {}, allowed=("handoff", "state"), denied=("a", "b"))

    # cwd is inside a project.
    def test_project_cwd_keeps_its_own_project(self):
        for cwd in (self.projects / "proj-a", self.projects / "proj-a-worktrees/task",
                    self.projects / "proj-a/.claude/worktrees/task"):
            self.assert_writes(cwd, {}, allowed=("handoff", "a"), denied=("b", "state"))

    # The launch env names a project while cwd is the projects directory.
    def test_launch_env_project_scopes_projects_root(self):
        for env in ({"PITLOOP_PROJECT": "proj-a"}, {"OCX_PROJECT": "proj-a"},
                    {"PITLOOP_PROJECT": "proj-a", "OCX_PROJECT": "proj-a"}):
            self.assert_writes(self.projects, env, allowed=("a", "handoff"), denied=("b", "state"))

    def test_launch_env_defaults_to_the_process_environment(self):
        os.environ["PITLOOP_PROJECT"] = "proj-a"
        self.assert_writes(self.projects, None, allowed=("a", "handoff"), denied=("b", "state"))
        # cwd names proj-b, so cwd alone decides and the launch-env project is not used.
        self.assert_writes(self.projects / "proj-b", None, allowed=("b", "handoff"), denied=("a", "state"))

    # A cwd that names a project decides alone: a launch env neither widens nor narrows it.
    def test_launch_env_master_inside_project_keeps_project_limits(self):
        for env in ({"PITLOOP_ROLE": "master"}, {"OCX_ROLE": "MASTER"}):
            self.assert_writes(self.projects / "proj-a", env, allowed=("a", "handoff"), denied=("b", "state"))

    def test_launch_env_master_at_projects_root_denies_projects_and_master_files(self):
        self.assert_writes(self.projects, {"PITLOOP_ROLE": "master"}, allowed=("handoff",),
                           denied=("a", "b", "state"))

    def test_launch_env_project_in_master_dir_and_other_project(self):
        self.assert_writes(self.root, {"PITLOOP_PROJECT": "proj-a"}, allowed=("handoff",),
                           denied=("a", "b", "state"))
        self.assert_writes(self.projects / "proj-b", {"PITLOOP_PROJECT": "proj-a"}, allowed=("b", "handoff"),
                           denied=("a", "state"))

    def test_launch_env_project_applies_outside_workspace(self):
        outside = self.root.parent
        self.assertEqual(self.write(outside, self.target("b"), {}).action, "allow")
        self.assertEqual(self.write(outside, self.target("b"), {"PITLOOP_PROJECT": "proj-a"}).action, "deny")

    def test_non_master_launch_role_alone_adds_no_limit(self):
        self.assert_writes(self.projects / "proj-a", {"PITLOOP_ROLE": "executor"}, allowed=("a", "handoff"),
                           denied=("b", "state"))

    # The payload and command text cannot change role or project.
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

    # A conflicting launch-env pair fails closed and names the pair without its values.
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

    # A denial explains itself.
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

    # Both escalation-gate callers never treat the projects directory as master.
    def test_sender_role_never_master_at_projects_root(self):
        rb = self.spec.role_boundaries
        cases = (
            (self.root, {}, "master"), (self.root / "hub", {}, "master"),
            (self.projects, {}, "other"), (self.projects / ".pitloop/handoffs", {}, "other"),
            (self.projects / "proj-a", {}, "project"), (self.projects / "proj-a-worktrees/t", {}, "project"),
            (self.projects, {"PITLOOP_ROLE": "master"}, "other"),
            (self.projects, {"PITLOOP_PROJECT": "proj-a"}, "other"),
            (self.projects / "proj-a", {"PITLOOP_ROLE": "master"}, "project"),
            (self.projects / "proj-a", {"PITLOOP_PROJECT": "proj-b"}, "project"),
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

    # An executor's launch env never changes what its own project cwd may write.
    def assert_targets(self, cwd, env, allowed, denied):
        for target in allowed:
            with self.subTest(cwd=str(cwd), env=env, target=target):
                self.assertEqual(self.write(cwd, str(self.root / target), env).action, "allow")
        for target in denied:
            with self.subTest(cwd=str(cwd), env=env, target=target):
                result = self.write(cwd, str(self.root / target), env)
                self.assertEqual((result.action, result.rule), ("deny", "role_boundary"))

    def test_executor_nested_repo_with_differently_named_env_project(self):
        cwd = self.projects / "Clones/repo-x"
        cwd.mkdir(parents=True)
        env = {"OCX_ROLE": "executor", "OCX_PROJECT": "repo-x"}
        self.assert_targets(cwd, env, allowed=("projects/Clones/repo-x/f.py",),
                            denied=("projects/other-proj/f.py", "hub/STATE.md"))

    def test_executor_project_with_differently_named_env_project(self):
        env = {"OCX_ROLE": "executor", "OCX_PROJECT": "alpha"}
        self.assert_targets(self.projects / "proj-a", env, allowed=("projects/proj-a/f.py",),
                            denied=("projects/proj-b/f.py", "hub/STATE.md"))

    def test_executor_project_with_case_different_env_project(self):
        env = {"OCX_ROLE": "executor", "OCX_PROJECT": "proj-b"}
        cwd = self.projects / "Proj-B"
        self.assert_targets(cwd, env, allowed=("projects/Proj-B/f.py",),
                            denied=("projects/proj-a/f.py", "hub/STATE.md"))
        # cwd alone decides: the result is the same as with no launch env at all.
        for target in ("projects/Proj-B/f.py", "projects/proj-a/f.py", "hub/STATE.md"):
            with self.subTest(target=target):
                self.assertEqual(self.write(cwd, str(self.root / target), env).action,
                                 self.write(cwd, str(self.root / target), {}).action)

    def test_executor_project_with_equal_env_project(self):
        env = {"OCX_ROLE": "executor", "OCX_PROJECT": "proj-a"}
        self.assert_targets(self.projects / "proj-a", env, allowed=("projects/proj-a/f.py",),
                            denied=("projects/proj-b/f.py", "hub/STATE.md"))

    # A launch-env project is the only thing that widens a projects-root session, and only to that project.
    def test_projects_root_launch_env_project_widening_two_sided(self):
        # Without a launch-env project, the projects-root session may write only shared state.
        self.assert_targets(self.projects, {}, allowed=("projects/.pitloop/h.md",),
                            denied=("projects/proj-a/f.py",))
        for env in ({"PITLOOP_PROJECT": "proj-a"}, {"OCX_PROJECT": "proj-a"}):
            # With a launch-env project, the session may also write that project, and nothing more.
            self.assert_targets(self.projects, env, allowed=("projects/proj-a/f.py", "projects/.pitloop/h.md"),
                                denied=("projects/proj-b/f.py", "hub/STATE.md"))
            # The same launch env is not used when cwd names a project.
            self.assert_targets(self.projects / "proj-b", env, allowed=("projects/proj-b/f.py",),
                                denied=("projects/proj-a/f.py", "hub/STATE.md"))

    def test_conflicting_pair_fails_closed_inside_a_project(self):
        cwd = self.projects / "proj-a"
        for suffix in ("ROLE", "PROJECT"):
            env = {"OCX_ROLE": "executor", "OCX_PROJECT": "proj-a",
                   "PITLOOP_" + suffix: "first-hidden-value", "OCX_" + suffix: "second-hidden-value"}
            with self.subTest(suffix=suffix):
                result = self.write(cwd, self.target("a"), env)
                self.assertEqual((result.action, result.rule), ("deny", "role_boundary"))
                for text in ("PITLOOP_" + suffix, "OCX_" + suffix, "Detected role: project session for proj-a",
                             f"cwd: {cwd}", "Target: project proj-a"):
                    self.assertIn(text, result.reason)
                self.assertNotIn("hidden-value", result.reason)
                self.assertNotIn("hidden-value", str(format_guardrail_response(result, "claude")))
                result = evaluate_guardrails(
                    self.payload("claude", "SendMessage", {"to": "master", "message": "[ESCALATION] hi"}),
                    harness="claude", cwd=str(cwd), spec=self.gate, env=env)
                self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
                for text in ("PITLOOP_" + suffix, "Detected role: project session", f"cwd: {cwd}",
                             "Target: recipient master"):
                    self.assertIn(text, result.reason)
                self.assertNotIn("hidden-value", result.reason)
                with self.assertRaises(config.SettingConflictError):
                    _sender_role(cwd, self.spec.role_boundaries, env)

    def test_sender_role_is_project_whenever_cwd_names_a_project(self):
        rb = self.spec.role_boundaries
        envs = ({}, {"OCX_ROLE": "executor", "OCX_PROJECT": "alpha"}, {"PITLOOP_ROLE": "master"},
                {"PITLOOP_PROJECT": "proj-b"}, {"OCX_ROLE": "planner", "OCX_PROJECT": "repo-x"})
        for cwd in (self.projects / "proj-a", self.projects / "Clones/repo-x", self.projects / "Proj-B",
                    self.projects / "proj-a-worktrees/task"):
            for env in envs:
                with self.subTest(cwd=str(cwd), env=env):
                    self.assertEqual(_sender_role(cwd, rb, env), "project")

    # The projects directory loses master rights even when master_dirs holds the workspace root.
    def test_projects_root_loses_master_rights_when_root_is_a_master_dir(self):
        rb = replace(self.spec.role_boundaries, master_dirs=(".",),
                     master_only_files=("hub/STATE.md", "hub/needs-you.md"))
        self.spec = replace(self.spec, role_boundaries=rb)
        self.gate = replace(self.gate, role_boundaries=rb)
        # Write side: the workspace root keeps master rights; the projects directory does not.
        self.assert_targets(self.root, {}, allowed=("hub/needs-you.md", "hub/STATE.md"),
                            denied=("projects/proj-a/f.py",))
        self.assert_targets(self.projects, {}, allowed=("projects/.pitloop/h.md",),
                            denied=("hub/needs-you.md", "hub/STATE.md", "projects/proj-a/f.py",
                                    "projects/proj-b/f.py", "projects/any-new/f.py"))
        # Sender side: the projects directory is other, the workspace root is master.
        self.assertEqual(_sender_role(self.root, rb, {}), "master")
        self.assertEqual(_sender_role(self.projects, rb, {}), "other")

        def gate(cwd, payload):
            return evaluate_guardrails(payload, harness="claude", cwd=str(cwd), spec=self.gate, env={})

        untagged = (self.payload("claude", "SendMessage", {"to": "master", "message": "need a decision"}),
                    self.payload("claude", "Bash", {"command": 'herdr agent prompt w9:pA "need a decision"'}))
        tagged = (self.payload("claude", "SendMessage", {"to": "master", "message": "[ESCALATION] decide"}),
                  self.payload("claude", "Bash", {"command": 'herdr agent prompt w9:pA "[ESCALATION] decide"'}))
        to_executor = (self.payload("claude", "SendMessage", {"to": "executor-1", "message": "do it"}),
                       self.payload("claude", "Bash", {"command": 'herdr agent prompt w9:pE1 "do it"'}))
        for payload in untagged:
            with self.subTest(payload=payload):
                # target_pattern and required_tags apply to the projects directory, not to master.
                self.assertEqual(gate(self.root, payload).action, "allow")
                result = gate(self.projects, payload)
                self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
                self.assertIn("required escalation tag", result.reason)
        for payload in tagged:
            with self.subTest(payload=payload):
                self.assertEqual(gate(self.projects, payload).action, "allow")
        for payload in to_executor:
            with self.subTest(payload=payload):
                # master_blocked_target_pattern applies to master only, not to the projects directory.
                result = gate(self.root, payload)
                self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
                self.assertIn("master role may not message", result.reason)
                self.assertEqual(gate(self.projects, payload).action, "allow")

    # A launch-env project lowers a master-dir session: it loses master rights but keeps master limits.
    def test_master_dir_lowered_by_launch_env_project_two_sided(self):
        rb = replace(self.spec.role_boundaries, master_dirs=(".",),
                     master_only_files=("hub/STATE.md", "hub/needs-you.md"))
        self.spec = replace(self.spec, role_boundaries=rb)
        self.gate = replace(self.gate, role_boundaries=rb)
        project_envs = ({"PITLOOP_PROJECT": "proj-a"}, {"OCX_PROJECT": "proj-a"})

        # Write side, without a launch-env project: master files are writable, project files are not.
        self.assert_targets(self.root, {}, allowed=("hub/STATE.md", "hub/needs-you.md"),
                            denied=("projects/proj-a/f.py",))
        # Write side, with a launch-env project: master files are lost, project files stay denied.
        for env in project_envs:
            self.assert_targets(self.root, env, allowed=("projects/.pitloop/h.md",),
                                denied=("hub/STATE.md", "hub/needs-you.md",
                                        "projects/proj-a/f.py", "projects/proj-b/f.py"))

        def gate(env, payload):
            return evaluate_guardrails(payload, harness="claude", cwd=str(self.root), spec=self.gate, env=env)

        untagged = (self.payload("claude", "SendMessage", {"to": "master", "message": "need a decision"}),
                    self.payload("claude", "Bash", {"command": 'herdr agent prompt w9:pA "need a decision"'}))
        tagged = (self.payload("claude", "SendMessage", {"to": "master", "message": "[ESCALATION] decide"}),
                  self.payload("claude", "Bash", {"command": 'herdr agent prompt w9:pA "[ESCALATION] decide"'}))
        to_executor = (self.payload("claude", "SendMessage", {"to": "executor-1", "message": "do it"}),
                       self.payload("claude", "Bash", {"command": 'herdr agent prompt w9:pE1 "do it"'}))

        # Sender side, without a launch-env project: the session is master.
        self.assertEqual(_sender_role(self.root, rb, {}), "master")
        for payload in untagged:
            with self.subTest(env={}, payload=payload):
                self.assertEqual(gate({}, payload).action, "allow")
        for payload in to_executor:
            with self.subTest(env={}, payload=payload):
                result = gate({}, payload)
                self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
                self.assertIn("master role may not message", result.reason)

        # Sender side, with a launch-env project: the session is not master, but master limits still apply.
        for env in project_envs:
            self.assertEqual(_sender_role(self.root, rb, env), "other")
            for payload in untagged:
                with self.subTest(env=env, payload=payload):
                    result = gate(env, payload)
                    self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
                    self.assertIn("required escalation tag", result.reason)
            for payload in tagged:
                with self.subTest(env=env, payload=payload):
                    self.assertEqual(gate(env, payload).action, "allow")
            for payload in to_executor:
                with self.subTest(env=env, payload=payload):
                    result = gate(env, payload)
                    self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
                    self.assertIn("master role may not message", result.reason)

    # Shared Pitloop state under projects/.pitloop is writable by every session.
    def test_shared_state_is_writable_by_every_session(self):
        handoff = "projects/.pitloop/handoffs/h.md"
        sessions = (
            ("master", self.root, {}),
            ("master hub", self.root / "hub", {}),
            ("unscoped projects root", self.projects, {}),
            ("projects-root with env project", self.projects, {"PITLOOP_PROJECT": "proj-a"}),
            ("shared state cwd", self.projects / ".pitloop/handoffs", {}),
            ("project planner", self.projects / "proj-a", {}),
            ("project planner with role", self.projects / "proj-a", {"PITLOOP_ROLE": "planner"}),
            ("project executor", self.projects / "proj-a-worktrees/task",
             {"OCX_ROLE": "executor", "OCX_PROJECT": "proj-a"}),
            ("project executor, other env name", self.projects / "proj-a/.claude/worktrees/task",
             {"OCX_ROLE": "executor", "OCX_PROJECT": "alpha"}),
        )
        for label, cwd, env in sessions:
            with self.subTest(session=label):
                self.assertEqual(self.write(cwd, str(self.root / handoff), env).action, "allow")

    # A launch-env master role stacked on a launch-env project still may not write inside that project.
    def test_stacked_launch_role_and_project_at_projects_root_and_shared_state_dir(self):
        project_envs = ({"PITLOOP_PROJECT": "proj-a"}, {"OCX_PROJECT": "proj-a"})
        role_envs = ({"PITLOOP_ROLE": "master"}, {"OCX_ROLE": "master"})
        for cwd in (self.projects, self.projects / ".pitloop/handoffs"):
            for project_env in project_envs:
                # The launch-env project alone opens that project.
                self.assert_targets(cwd, project_env, allowed=("projects/proj-a/f.py", "projects/.pitloop/h.md"),
                                    denied=())
                for role_env in role_envs:
                    # Adding the launch-env master role closes the project but keeps shared state open.
                    self.assert_targets(cwd, {**project_env, **role_env}, allowed=("projects/.pitloop/h.md",),
                                        denied=("projects/proj-a/f.py",))

    # A launch-env master role limits a cwd that is neither a master directory nor under projects.
    def test_launch_master_role_alone_outside_master_dirs_and_projects(self):
        rb = replace(self.spec.role_boundaries, master_dirs=("hub",))
        self.spec = replace(self.spec, role_boundaries=rb)
        # The workspace root is not a master directory here, and its parent is outside the workspace.
        for cwd in (self.root, self.root.parent):
            for env in ({"PITLOOP_ROLE": "master"}, {"OCX_ROLE": "master"}):
                self.assert_targets(cwd, env, allowed=(), denied=("projects/proj-a/f.py",))
            for env in ({}, {"PITLOOP_ROLE": "executor"}, {"OCX_ROLE": "executor"}):
                self.assert_targets(cwd, env, allowed=("projects/proj-a/f.py",), denied=())

    def gate_payloads(self, tagged):
        text = "[ESCALATION] decide" if tagged else "need a decision"
        return {"SendMessage": self.payload("claude", "SendMessage", {"to": "master", "message": text}),
                "herdr": self.payload("claude", "Bash", {"command": f'herdr agent prompt w9:pA "{text}"'})}

    def assert_conflict_denial(self, result, suffix):
        self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
        self.assertIn("Launch environment conflict", result.reason)
        self.assertIn("PITLOOP_" + suffix, result.reason)
        self.assertIn("OCX_" + suffix, result.reason)
        self.assertNotIn("hidden-value", result.reason)
        self.assertNotIn("hidden-value", str(format_guardrail_response(result, "claude")))

    # A disagreeing launch pair matters to the escalation gate only when role boundaries are on.
    def test_disagreeing_launch_pair_with_role_boundaries_off_and_on(self):
        off = replace(self.gate, role_boundaries=replace(self.spec.role_boundaries, enabled=False))
        for suffix in ("ROLE", "PROJECT"):
            env = {"PITLOOP_" + suffix: "first-hidden-value", "OCX_" + suffix: "second-hidden-value"}
            # Role boundaries off: the pair is not read, so no outcome changes.
            for cwd in (self.root, self.projects / "proj-a"):
                with self.subTest(suffix=suffix, boundaries="off", cwd=str(cwd)):
                    self.assertEqual(_sender_role(cwd, off.role_boundaries, env), "other")
            for kind, payload in self.gate_payloads(tagged=True).items():
                with self.subTest(suffix=suffix, boundaries="off", kind=kind, tagged=True):
                    plain = evaluate_guardrails(payload, harness="claude", cwd=str(self.root), spec=off, env={})
                    result = evaluate_guardrails(payload, harness="claude", cwd=str(self.root), spec=off, env=env)
                    self.assertEqual(plain.action, "allow")
                    self.assertEqual(result.action, "allow")
            for kind, payload in self.gate_payloads(tagged=False).items():
                with self.subTest(suffix=suffix, boundaries="off", kind=kind, tagged=False):
                    plain = evaluate_guardrails(payload, harness="claude", cwd=str(self.root), spec=off, env={})
                    result = evaluate_guardrails(payload, harness="claude", cwd=str(self.root), spec=off, env=env)
                    self.assertEqual((result.action, result.rule, result.reason),
                                     (plain.action, plain.rule, plain.reason))
                    self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
                    self.assertIn("required escalation tag", result.reason)
                    self.assertNotIn("Launch environment conflict", result.reason)
            # Role boundaries on: the same pair fails closed on both message paths.
            for kind, payload in self.gate_payloads(tagged=True).items():
                with self.subTest(suffix=suffix, boundaries="on", kind=kind):
                    result = evaluate_guardrails(payload, harness="claude", cwd=str(self.root),
                                                 spec=self.gate, env=env)
                    self.assert_conflict_denial(result, suffix)

    # With role boundaries on, a disagreeing launch pair fails closed only where the gate checks the sender.
    def test_escalation_gate_scope_on_disagreeing_launch_pair(self):
        gate = self.gate.escalation_gate
        disabled = replace(self.gate, escalation_gate=replace(gate, enabled=False))
        message_only = replace(self.gate, escalation_gate=replace(
            gate, shell_target_pattern="", master_blocked_target_pattern=""))
        shell_only = replace(self.gate, escalation_gate=replace(gate, master_blocked_target_pattern=""))
        blocked_only = replace(self.gate, escalation_gate=replace(gate, shell_target_pattern=""))
        payloads = self.gate_payloads(tagged=True)
        for suffix in ("ROLE", "PROJECT"):
            env = {"PITLOOP_" + suffix: "first-hidden-value", "OCX_" + suffix: "second-hidden-value"}

            def check(spec, kind):
                return evaluate_guardrails(payloads[kind], harness="claude", cwd=str(self.root), spec=spec, env=env)

            # Whatever the gate setting, a file write fails closed on the role-boundary check.
            for label, spec in (("disabled", disabled), ("message only", message_only),
                                ("shell target pattern", shell_only), ("master blocked pattern", blocked_only)):
                with self.subTest(suffix=suffix, gate=label, kind="write"):
                    result = evaluate_guardrails(self.payload("claude", "Write", {"file_path": self.target("handoff")}),
                                                 harness="claude", cwd=str(self.root), spec=spec, env=env)
                    self.assertEqual((result.action, result.rule), ("deny", "role_boundary"))
                    self.assertIn("PITLOOP_" + suffix, result.reason)
                    self.assertNotIn("hidden-value", result.reason)

            # Gate disabled: the sender is never checked, so neither path is denied.
            for kind in ("SendMessage", "herdr"):
                with self.subTest(suffix=suffix, gate="disabled", kind=kind):
                    self.assertEqual(check(disabled, kind).action, "allow")
            # Gate enabled with no shell patterns: messages fail closed, herdr is not checked.
            with self.subTest(suffix=suffix, gate="message only", kind="SendMessage"):
                self.assert_conflict_denial(check(message_only, "SendMessage"), suffix)
            with self.subTest(suffix=suffix, gate="message only", kind="herdr"):
                self.assertEqual(check(message_only, "herdr").action, "allow")
            # Gate enabled with either shell pattern: both paths fail closed.
            for label, spec in (("shell target pattern", shell_only), ("master blocked pattern", blocked_only)):
                for kind in ("SendMessage", "herdr"):
                    with self.subTest(suffix=suffix, gate=label, kind=kind):
                        self.assert_conflict_denial(check(spec, kind), suffix)


if __name__ == "__main__":
    unittest.main()
