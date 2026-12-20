"""Native payloads and real filesystem/git fixtures for guardrail decisions."""
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ocx.guardrails import GuardrailDecision, _herdr_pane_closes, evaluate_guardrails, format_guardrail_response
from ocx.schema import DEFAULT_POOL_PANE_REASON, EscalationGateSpec, GuardrailsSpec, RoleBoundariesSpec
from tests.test_guardrails_profile_separation import parity_rules


class GuardrailTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        # Role and project come from the launch environment; keep the caller's out of these tests.
        environ = patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        for name in ("PITLOOP_ROLE", "OCX_ROLE", "PITLOOP_PROJECT", "OCX_PROJECT"):
            os.environ.pop(name, None)

    def payload(self, harness, name, args):
        if harness == "agy":
            return {"toolCall": {"name": name, "args": args}}
        return {"tool_name": name, "tool_input": args}

    def test_wrapped_git_option_prefixes_preserve_shell_policy(self):
        spec = GuardrailsSpec(git_enabled=True)
        for command in ("git checkout --track origin/feature", "git push --force-with-lease origin feature",
                        "git push --force-with-lease=feature:old origin feature"):
            with self.subTest(command=command):
                direct = evaluate_guardrails(self.payload("codex", "exec_command", {"cmd": command}),
                                             harness="codex", cwd=str(self.root), spec=spec)
                wrapped = evaluate_guardrails(self.payload("codex", "exec",
                    'await tools.exec_command({cmd: ' + json.dumps(command) + '})'),
                    harness="codex", cwd=str(self.root), spec=spec)
                self.assertEqual(wrapped, direct)
                self.assertNotEqual(wrapped.rule, "git_destructive")

    def check_all(self, args, spec, rule="", action=None, kind="shell", cwd=None):
        names = {"shell": ("Bash", "run_command", "exec_command"),
                 "write": ("Write", "write_to_file", "apply_patch"),
                 "message": ("SendMessage", "send_message", "send_message")}
        for harness, name in zip(("claude", "agy", "codex"), names[kind]):
            native = args
            if name == "apply_patch":
                native = "*** Begin Patch\n*** Add File: " + args["file_path"] + "\n+x\n*** End Patch"
            elif kind == "message":
                recipient_key, body_key = {"claude": ("to", "message"), "agy": ("Recipient", "Message"),
                                           "codex": ("target", "message")}[harness]
                native = {recipient_key: args["recipient"], body_key: args["content"]}
            with self.subTest(harness=harness, args=args):
                result = evaluate_guardrails(self.payload(harness, name, native), harness=harness,
                                             cwd=str(cwd or self.root), spec=spec)
                self.assertEqual(result.rule, rule)
                self.assertEqual(result.action, action or ("deny" if rule else "allow"))
        return result

    def test_defaults_allow_and_do_not_probe_git(self):
        with patch("ocx.guardrails.subprocess.run") as run:
            self.check_all({"command": "git push origin main"}, GuardrailsSpec())
            run.assert_not_called()

    def check_subagent(self, harness, name, args, action, enabled=True):
        result = evaluate_guardrails(self.payload(harness, name, args), harness=harness,
                                     cwd=str(self.root),
                                     spec=GuardrailsSpec(subagent_tier_enabled=enabled, rules=parity_rules()))
        self.assertEqual(result.action, action)
        self.assertEqual(result.rule, "subagent_tier" if action == "deny" else "")
        return result

    def test_agy_subagent_tiers(self):
        cases = (
            ({}, "deny"),
            ({"TypeName": "research"}, "deny"),
            ({"TypeName": "research", "Model": "inherit"}, "deny"),
            ({"TypeName": "research", "Model": "flash_lite"}, "allow"),
            ({"TypeName": "research", "Model": "flash"}, "allow"),
            ({"TypeName": "research", "Model": "pro"}, "deny"),
            ({"TypeName": "research", "Model": "pro", "Prompt": "Need PRO-REASON: complex evidence"}, "allow"),
            ({"TypeName": "research", "Model": "pro", "Prompt": "SONNET-REASON:\tcomplex evidence"}, "allow"),
            ({"TypeName": "research", "Model": "pro", "Prompt": "FRONTIER-REASON: difficult"}, "allow"),
            ({"TypeName": "self", "Model": "flash"}, "deny"),
            ({"TypeName": "self", "Model": "flash", "Prompt": "FRONTIER-REASON: fork context"}, "allow"),
            ({"TypeName": "self", "Model": "inherit", "Prompt": "FRONTIER-REASON: justified"}, "allow"),
            ({"TypeName": "self", "Prompt": "OPUS-REASON: justified"}, "allow"),
            ({"TypeName": "self", "Model": "flash", "Prompt": "PRO-REASON: standard"}, "deny"),
            ({"TypeName": "research", "Prompt": "PRO-REASON: standard"}, "deny"),
            ({"TypeName": "image-generator"}, "allow"),
            ({"TypeName": "image-generator", "Model": "inherit"}, "allow"),
            ({"TypeName": "image-generator", "Model": "pro"}, "allow"),
            ({"TypeName": " Research ", "Model": " FLASH_LITE ", "Role": " reader "}, "allow"),
        )
        for args, action in cases:
            with self.subTest(args=args):
                self.check_subagent("agy", "invoke_subagent", args, action)
                self.check_subagent("agy", "invoke_subagent", args, "allow", enabled=False)

    def test_subagent_escape_requires_reason_on_same_line(self):
        for tag in ("OPUS", "FRONTIER", "SONNET", "PRO"):
            for suffix in ("", " ", "\t", "\nreason", " \t\nreason"):
                prompt = f"Context {tag}-REASON:{suffix}"
                with self.subTest(prompt=prompt):
                    args = {"TypeName": "self", "Model": "inherit", "Prompt": prompt}
                    self.check_subagent("agy", "invoke_subagent", args, "deny")
                    args = {"TypeName": "research", "Model": "pro", "Prompt": prompt}
                    self.check_subagent("agy", "invoke_subagent", args, "deny")
                    args = {"subagent_type": "Explore", "model": "sonnet", "prompt": prompt}
                    self.check_subagent("claude", "Agent", args, "deny")

    def test_claude_subagent_tiers_for_agent_and_task(self):
        cases = (
            ({}, "deny"),
            ({"subagent_type": "general-purpose"}, "deny"),
            ({"subagent_type": "claude"}, "deny"),
            ({"subagent_type": "Explore"}, "deny"),
            ({"subagent_type": "Plan"}, "deny"),
            ({"subagent_type": "general-purpose", "model": "opus"}, "deny"),
            ({"subagent_type": "general-purpose", "model": "claude-fable-5-1"}, "deny"),
            ({"subagent_type": "general-purpose", "model": "opus", "prompt": "OPUS-REASON: judgment"}, "allow"),
            ({"subagent_type": "general-purpose", "model": "opus", "prompt": "FRONTIER-REASON: judgment"}, "allow"),
            ({"subagent_type": "reader-haiku"}, "allow"),
            ({"subagent_type": "lens-sonnet", "description": "Read source"}, "allow"),
            ({"subagent_type": "designer-opus"}, "allow"),
            ({"subagent_type": "ruling-opus"}, "allow"),
            ({"subagent_type": "designer-opus", "model": "opus"}, "allow"),
            ({"subagent_type": "designer-opus", "model": "claude-opus-5-1[1m]"}, "allow"),
            ({"model": "claude-sonnet-5.5"}, "deny"),
            ({"model": "SONNET-5.5[1m]"}, "deny"),
            ({"subagent_type": "designer", "model": "opus-5.5", "prompt": "OPUS-REASON: needed"}, "deny"),
            ({"model": "claude-sonnet-5-5", "description": "Design architecture"}, "allow"),
            ({"subagent_type": "fork", "description": "Read files", "model": "haiku"}, "deny"),
            ({"subagent_type": "fork", "description": "Read files", "prompt": "FRONTIER-REASON: context"}, "allow"),
            ({"subagent_type": "fork", "description": "Design architecture"}, "allow"),
            ({"subagent_type": "Explore", "model": "sonnet"}, "deny"),
            ({"subagent_type": "Explore", "model": "claude-haiku-4-5[1m]"}, "allow"),
            ({"subagent_type": "Explore", "model": "sonnet", "prompt": "SONNET-REASON: complex"}, "allow"),
            ({"model": "sonnet", "description": "Inventory files"}, "deny"),
            ({"model": "haiku", "description": "Inventory files"}, "allow"),
            ({"model": "sonnet", "description": "Inventory files", "prompt": "PRO-REASON: complex"}, "allow"),
            ({"subagent_type": "lens-sonnet", "model": "sonnet", "description": "Search sources"}, "deny"),
            ({"subagent_type": "lens-sonnet", "model": "haiku", "description": "Search sources"}, "allow"),
            ({"subagent_type": "lens-sonnet", "model": "sonnet", "description": "Search and review diff"}, "allow"),
            ({"subagent_type": "lens-sonnet", "model": "sonnet", "description": "Read sources",
              "prompt": "SONNET-REASON: complex"}, "allow"),
        )
        for name in ("Agent", "Task"):
            for args, action in cases:
                with self.subTest(name=name, args=args):
                    self.check_subagent("claude", name, args, action)
                    self.check_subagent("claude", name, args, "allow", enabled=False)

    def test_subagent_keywords_and_model_segments(self):
        for word in ("grep", "read", "search", "inventory", "extract", "count", "research", "list",
                     "scan", "find", "locate", "trace"):
            with self.subTest(routine=word):
                self.check_subagent("claude", "Agent", {"model": "sonnet", "description": word.upper()}, "deny")
        for word in ("review", "diff", "draft", "fold", "checklist", "simplify", "write", "rewrite", "build",
                     "fix", "adapt", "merge", "design", "root-cause", "root cause", "judge", "frame", "packet",
                     "runbook", "script", "harness", "test", "tests", "cross-review", "cut", "bisect", "replay",
                     "amend", "guard", "audit", "assertion", "triage", "mock", "visual", "verify"):
            with self.subTest(judgment=word):
                self.check_subagent("claude", "Agent", {"subagent_type": "lens", "model": "sonnet",
                                                      "description": "read and " + word}, "allow")
        self.check_subagent("claude", "Agent", {"model": "notopus", "description": "Design"}, "allow")
        self.check_subagent("claude", "Agent", {"model": "nothaiku", "description": "Read"}, "deny")

    def test_subagent_config_round_trip_and_type_validation(self):
        from ocx.config import load_config
        config = self.root / "config.json"
        self.assertFalse(GuardrailsSpec().subagent_tier_enabled)
        config.write_text(json.dumps({"guardrails": {"subagent_tier_enabled": True}}))
        loaded = load_config(config)
        self.assertTrue(loaded.guardrails.subagent_tier_enabled)
        config.write_text(json.dumps(loaded.to_dict()))
        self.assertEqual(load_config(config).guardrails, loaded.guardrails)
        for value in ("true", 1, None):
            with self.subTest(value=value):
                config.write_text(json.dumps({"guardrails": {"subagent_tier_enabled": value}}))
                with self.assertRaises(ValueError):
                    load_config(config)

    def test_secret_commands_across_harnesses(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("cat .env", "head -n 2 config/.env", "tail .env.local", "less .env",
                        "grep TOKEN .env", "print .env", "az keyvault secret show --name sample",
                        "op read op://vault/item/field", "op item get sample", "gcloud secrets versions access latest",
                        "printenv API_KEY", "env", "echo $ACCESS_TOKEN", "printf '%s' ${APP_SECRET}",
                        "cat .env.example && cat .env"):
            self.check_all({"command": command}, spec, "secrets")
        for command in ("cat .env.example", "cat .env.template", "cat .env.local.example", "echo hello",
                        "printenv PATH", "az keyvault secret show --query name", "az keyvault secret show --query=name",
                        "./scripts/sync_secret.sh", "env FLAG=1 python script.py"):
            self.check_all({"command": command}, spec)

    def test_secret_read_and_safe_write(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for harness in ("claude", "agy", "codex"):
            for path, action in ((".env", "deny"), (".env.example", "allow")):
                result = evaluate_guardrails(self.payload(harness, "Read", {"file_path": path}),
                                             harness=harness, cwd=str(self.root), spec=spec)
                self.assertEqual(result.action, action)
        self.check_all({"file_path": ".env", "content": "PLACEHOLDER=value"}, spec, kind="write")

    def test_secret_variable_boundaries_and_command_arguments(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("echo $MONKEY", "echo $KEYBOARD", "echo $TOKENIZER", "printenv MONKEY",
                        "env python get_token.py", "env FLAG=1 python get_token.py",
                        "env -u APP_SECRET python get_token.py", "printenv get_token.py"):
            self.check_all({"command": command}, spec)
        for command in ("echo $KEY", "echo $APP_TOKEN", "echo $SECRET_VALUE", "printenv APP_PASSWORD",
                        "printenv PATH API_KEY", "env APP_TOKEN=placeholder", "env -u APP_TOKEN"):
            self.check_all({"command": command}, spec, "secrets")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True, check=True)

    def test_secrets_redirect_requires_gitignored_destination(self):
        self.git("init", "-b", "main")
        (self.root / ".gitignore").write_text(".env\n")
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("op read op://vault/item/field", "op item get sample",
                        "gcloud secrets versions access latest", "az keyvault secret show --name sample"):
            self.check_all({"command": command + " > .env"}, spec)
            self.check_all({"command": command + " > public.txt"}, spec, "secrets")
            self.check_all({"command": command + " > .env > public.txt"}, spec, "secrets")
            self.check_all({"command": command + " | cat"}, spec, "secrets")
            self.check_all({"command": command + " > .env; cat .env"}, spec, "secrets")

    def test_secrets_fd_redirect_to_ignored_file_still_denied(self):
        self.git("init", "-b", "main")
        (self.root / ".gitignore").write_text(".env\n")
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("op read op://vault/item/field 2>.env", "op read op://vault/item/field 1>.env",
                        "op read op://vault/item/field 2>&1"):
            self.check_all({"command": command}, spec, "secrets")

    def test_force_push_and_explicit_protected_targets_without_probe(self):
        spec = GuardrailsSpec(git_enabled=True)
        with patch("ocx.guardrails.subprocess.run") as run:
            for command in ("git push --force origin main", "git push origin master -f",
                            "git push --force-with-lease origin main", "git push --force",
                            "git push origin +topic:main", "git push origin --force-with-lease=main",
                            "git push -f origin HEAD:refs/heads/main", "git push -f origin HEAD",
                            "git push origin +HEAD"):
                self.check_all({"command": command}, spec, "git_force_push")
            for command in ("git push origin main", "git push origin HEAD:master", "git push --all origin",
                            "git --no-pager push --repo=origin topic:main"):
                self.check_all({"command": command}, spec, "git_push_protected")
            for command in ("git push origin topic", "git status"):
                self.check_all({"command": command}, spec)
            self.check_all({"command": "git push -f origin topic"}, spec, "git_force_push", "ask")
            run.assert_not_called()

    def test_newline_separated_shell_commands(self):
        self.check_all({"command": "git status\ngit push origin main"},
                       GuardrailsSpec(git_enabled=True), "git_push_protected")
        self.check_all({"command": "echo hello\nprintenv API_KEY"},
                       GuardrailsSpec(secrets_enabled=True), "secrets")

    def test_shell_wrappers_and_command_argv(self):
        self.check_all({"command": "bash -lc 'git push origin main'"},
                       GuardrailsSpec(git_enabled=True), "git_push_protected")
        self.check_all({"command": ["/bin/sh", "-c", "cat .env"]},
                       GuardrailsSpec(secrets_enabled=True), "secrets")
        self.check_all({"command": ["git", "push", "origin", "main"]},
                       GuardrailsSpec(git_enabled=True), "git_push_protected")

    def test_git_probe_failure_and_timeout_are_bounded(self):
        for failure in (OSError("unavailable"), subprocess.TimeoutExpired("git", 1)):
            with patch("ocx.guardrails.subprocess.run", side_effect=failure) as run:
                self.check_all({"command": "git push"}, GuardrailsSpec(git_enabled=True))
                self.assertTrue(all(call.kwargs["timeout"] == 1 for call in run.call_args_list))

    def test_supported_tool_aliases(self):
        for name in ("Bash", "shell", "exec_command", "run_command"):
            result = evaluate_guardrails({"tool_name": name, "tool_input": {"cmd": "cat .env"}},
                                         harness="codex", cwd=str(self.root), spec=GuardrailsSpec(secrets_enabled=True))
            self.assertEqual(result.rule, "secrets")
        for name in ("Write", "Edit", "MultiEdit", "write_file", "edit_file", "write_to_file",
                     "replace_file_content", "multi_replace_file_content"):
            result = evaluate_guardrails({"tool_name": name, "tool_input": {"path": "projects/alpha/file"}},
                                         harness="codex", cwd=str(self.root), spec=self.role_spec())
            self.assertEqual(result.rule, "role_boundary")

    def test_destructive_commands_ask(self):
        spec = GuardrailsSpec(git_enabled=True)
        for command in ("git reset --hard", "git clean -fd", "git clean -fdx", "git clean -f -d",
                        "git checkout -- .", "git branch -D topic"):
            self.check_all({"command": command}, spec, "git_destructive", "ask")
        self.check_all({"command": "git clean -n; git reset --soft HEAD"}, spec)

    def test_bare_push_uses_real_branch_and_repo_exception(self):
        self.git("init", "-b", "main")
        spec = GuardrailsSpec(git_enabled=True)
        self.check_all({"command": "git push"}, spec, "git_push_protected")
        self.check_all({"command": "git push origin"}, spec, "git_push_protected")
        allowed = replace(spec, allow_push_main_repos=(self.root.name,))
        self.check_all({"command": "git push"}, allowed)
        self.check_all({"command": "git push origin main"}, allowed)
        self.check_all({"command": "git push -f origin main"}, allowed, "git_force_push")
        self.git("symbolic-ref", "HEAD", "refs/heads/topic")
        self.check_all({"command": "git push"}, spec)

    def test_git_c_changes_repo_for_exception_and_branch_probe(self):
        repo = self.root / "allowed-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(repo)], capture_output=True, check=True)
        spec = GuardrailsSpec(git_enabled=True, allow_push_main_repos=(repo.name,))
        self.check_all({"command": f'git -C "{repo}" push origin main'}, spec)
        self.check_all({"command": f'git -C "{repo}" push'}, spec)
        self.check_all({"command": "git push origin main"}, spec, "git_push_protected")

    def test_head_and_empty_push_destinations_check_current_branch(self):
        self.git("init", "-b", "main")
        spec = GuardrailsSpec(git_enabled=True)
        commands = ("git push origin HEAD", "git push -u origin HEAD", "git push origin topic:HEAD",
                    "git push origin topic:", "git push origin topic HEAD")
        for command in commands:
            self.check_all({"command": command}, spec, "git_push_protected")
        self.git("symbolic-ref", "HEAD", "refs/heads/topic")
        for command in commands:
            self.check_all({"command": command}, spec)

    def test_repo_allowlist_from_subdirectory_and_fallback(self):
        self.git("init", "-b", "main")
        subdir = self.root / "src/nested"
        subdir.mkdir(parents=True)
        spec = GuardrailsSpec(git_enabled=True, allow_push_main_repos=(self.root.name,))
        for command in ("git push origin main", "git push origin HEAD", "git push"):
            self.check_all({"command": command}, spec, cwd=subdir)
        self.check_all({"command": f'git -C "{subdir}" push origin main'}, spec)
        denied = replace(spec, allow_push_main_repos=(subdir.name,))
        self.check_all({"command": "git push origin main"}, denied, "git_push_protected", cwd=subdir)
        with patch("ocx.guardrails._git_output", return_value=""):
            self.check_all({"command": "git push origin main"}, spec)
            self.check_all({"command": "git push origin main"}, denied, cwd=subdir)

    def role_spec(self):
        return GuardrailsSpec(role_boundaries=RoleBoundariesSpec(
            enabled=True, workspace_root=str(self.root), master_dirs=(".", "hub"),
            projects_dir="projects", master_only_files=("hub/STATE.md",)))

    def test_role_boundaries_across_harnesses_and_worktree_layouts(self):
        spec = self.role_spec()
        self.check_all({"file_path": "projects/alpha/new.txt"}, spec, "role_boundary", kind="write")
        for project in ("projects/alpha", "projects/alpha/.claude/worktrees/task", "projects/alpha-worktrees/task"):
            cwd = self.root / project
            for target in ("projects/beta/new.txt", "hub/STATE.md"):
                self.check_all({"file_path": str(self.root / target)}, spec, "role_boundary", kind="write", cwd=cwd)
            self.check_all({"file_path": str(self.root / "projects/alpha/new.txt")}, spec, kind="write", cwd=cwd)
        self.check_all({"file_path": "projects/alpha/new.txt"}, spec, kind="write", cwd=self.root.parent)
        # The projects directory is an unscoped projects root, never a master session.
        for cwd in (self.root / "projects", self.root / "projects/.pitloop"):
            for target in ("projects/alpha/new.txt", "hub/STATE.md"):
                self.check_all({"file_path": str(self.root / target)}, spec, "role_boundary", kind="write", cwd=cwd)
        # Shared Pitloop state is not a project, so every session may write it.
        for cwd in (self.root, self.root / "projects", self.root / "projects/alpha"):
            self.check_all({"file_path": str(self.root / "projects/.pitloop/handoffs/h.md")}, spec,
                           kind="write", cwd=cwd)

    def test_symlinks_traversal_and_multiple_targets(self):
        (self.root / "projects/alpha").mkdir(parents=True)
        (self.root / "projects/beta").mkdir()
        (self.root / "projects/alpha/link").symlink_to(self.root / "projects/beta", target_is_directory=True)
        spec = self.role_spec()
        cwd = self.root / "projects/alpha"
        for path in ("link/missing.txt", "../beta/missing.txt"):
            self.check_all({"file_path": path}, spec, "role_boundary", kind="write", cwd=cwd)
        for harness, name, args in (
                ("claude", "MultiEdit", {"edits": [{"file_path": "local.txt"}, {"file_path": "../beta/x"}]}),
                ("agy", "multi_replace_file_content", {"TargetFile": "../beta/x"}),
                ("codex", "apply_patch", "*** Update File: local.txt\n*** Delete File: ../beta/x"),
                ("codex", "apply_patch", {"input": "*** Update File: local.txt\n*** Move to: ../beta/x"})):
            result = evaluate_guardrails(self.payload(harness, name, args), harness=harness, cwd=str(cwd), spec=spec)
            self.assertEqual(result.rule, "role_boundary")

    def test_escalation_tags_word_limits_block_patterns_and_exemptions(self):
        spec = GuardrailsSpec(escalation_gate=EscalationGateSpec(
            enabled=True, target_pattern=r"^planner$", required_tags=("[DECISION]", "[BLOCKER]"),
            max_words=10, block_patterns=(r"(?i)forbidden",), exempt_tags=("[STATUS]",)))
        for body, recipient, rule in (
                ("Need input", "planner", "escalation_gate"), ("[decision] Need input", "planner", ""),
                ("[BLOCKER] " + "word " * 10, "planner", "escalation_gate"),
                ("[BLOCKER] " + "word " * 9, "planner", ""),
                ("Need input", "peer", ""), ("forbidden", "peer", "escalation_gate"),
                ("[status] forbidden " + "word " * 20, "planner", "")):
            self.check_all({"recipient": recipient, "content": body}, spec, rule, kind="message")

    def test_json_encoded_args_and_unknown_payloads(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for harness in ("claude", "agy", "codex"):
            payload = self.payload(harness, "shell", json.dumps({"command": "cat .env"}))
            self.assertEqual(evaluate_guardrails(payload, harness=harness, cwd=str(self.root), spec=spec).rule, "secrets")
            self.assertEqual(evaluate_guardrails({}, harness=harness, cwd=str(self.root), spec=spec).action, "allow")

    def test_message_aliases_and_native_key_priority(self):
        spec = GuardrailsSpec(escalation_gate=EscalationGateSpec(
            enabled=True, target_pattern="^planner$", required_tags=("[BLOCKER]",)))
        for recipient_key in ("to", "recipient", "Recipient", "target", "recipient_name"):
            for body_key in ("message", "Message", "content", "body"):
                args = {recipient_key: "planner", body_key: "Need input"}
                result = evaluate_guardrails(self.payload("claude", "SendMessage", args), harness="claude",
                                             cwd=str(self.root), spec=spec)
                self.assertEqual(result.rule, "escalation_gate")
                args[body_key] = "[BLOCKER] Need input"
                self.assertEqual(evaluate_guardrails(self.payload("claude", "SendMessage", args), harness="claude",
                                                    cwd=str(self.root), spec=spec).action, "allow")
        args = {"to": "planner", "recipient": "peer", "message": "Need input", "content": "[BLOCKER]"}
        self.assertEqual(evaluate_guardrails(self.payload("claude", "SendMessage", args), harness="claude",
                                            cwd=str(self.root), spec=spec).rule, "escalation_gate")

    def test_rule_priority(self):
        self.check_all({"command": "cat .env; git push -f origin main"},
                       GuardrailsSpec(secrets_enabled=True, git_enabled=True), "secrets")

    def test_response_contracts(self):
        for action in ("deny", "ask"):
            decision = GuardrailDecision(action, "rule", "Reason.")
            reason = "[pitloop:rule] Reason."
            self.assertEqual(format_guardrail_response(decision, "claude"), {"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": action, "permissionDecisionReason": reason}})
            self.assertEqual(format_guardrail_response(decision, "agy"), {"decision": action, "reason": reason})
            self.assertEqual(format_guardrail_response(decision, "codex"), {"decision": "block", "reason": reason})
        for harness in ("claude", "agy", "codex"):
            self.assertEqual(format_guardrail_response(GuardrailDecision("allow", "", ""), harness), {})

    def test_agy_native_commandline_and_path_keys(self):
        spec = GuardrailsSpec(secrets_enabled=True, git_enabled=True)
        cmd_payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "git push --force origin main"}}}
        self.assertEqual(evaluate_guardrails(cmd_payload, harness="agy", cwd=str(self.root), spec=spec).rule, "git_force_push")
        read_payload = {"toolCall": {"name": "read_file", "args": {"Path": str(self.root / ".env")}}}
        self.assertEqual(evaluate_guardrails(read_payload, harness="agy", cwd=str(self.root), spec=spec).rule, "secrets")

    def commit_repo(self, email=None):
        self.git("init", "-b", "main")
        if email:
            self.git("config", "user.email", email)
        self.git("config", "user.name", "Test User")
        (self.root / "a.txt").write_text("a")
        self.git("add", "a.txt")
        self.git("-c", "user.email=seed@example.com", "commit", "-m", "seed")

    def test_commit_identity_domain(self):
        spec = GuardrailsSpec(git_enabled=True, required_commit_email_domain="@example.com")
        self.commit_repo("dev@other.org")
        result = self.check_all({"command": "git commit -m x"}, spec, "git_commit_identity", "ask")
        self.assertIn("dev@other.org", result.reason)
        self.assertIn("@example.com", result.reason)
        self.check_all({"command": "git -c user.email=a@example.com commit -m x"}, spec)
        self.check_all({"command": "git -c user.email=a@Example.COM commit -m x"}, spec)
        self.check_all({"command": "git -c user.email=a@other.org commit -m x"}, spec, "git_commit_identity", "ask")
        self.git("config", "user.email", "dev@example.com")
        self.check_all({"command": "git commit -m x"}, spec)
        self.check_all({"command": "git status"}, spec)
        self.check_all({"command": "git commit -m x"}, GuardrailsSpec(git_enabled=True))

    def test_commit_identity_shell_variable_in_repo_path(self):
        spec = GuardrailsSpec(git_enabled=True, required_commit_email_domain="@example.com")
        self.check_all({"command": "git -C $REPO commit -m x"}, spec, "git_commit_identity", "deny")
        self.check_all({"command": 'git -C "$REPO/sub" commit -m x'}, spec, "git_commit_identity", "deny")
        self.check_all({"command": "git -C $REPO -c user.email=a@example.com commit -m x"}, spec)
        with patch("ocx.guardrails._git_output", return_value=""):
            result = self.check_all({"command": "git commit -m x"}, spec, "git_commit_identity", "ask")
        self.assertIn("unset", result.reason)

    def test_deny_all_force_push_covers_feature_branches(self):
        strict = GuardrailsSpec(git_enabled=True, deny_all_force_push=True)
        for command in ("git push --force origin feature-x", "git push -f origin feature-x",
                        "git push --force-with-lease origin feature-x", "git push origin +feature-x"):
            self.check_all({"command": command}, strict, "git_force_push", "deny")
        self.check_all({"command": "git push origin feature-x"}, strict)
        relaxed = GuardrailsSpec(git_enabled=True)
        self.check_all({"command": "git push --force origin feature-x"}, relaxed, "git_force_push", "ask")
        self.check_all({"command": "git push --force origin main"}, relaxed, "git_force_push", "deny")

    def test_git_clean_flags_ask_with_push_and_dirty_context(self):
        self.commit_repo("dev@example.com")
        (self.root / "scratch.txt").write_text("dirty")
        spec = GuardrailsSpec(git_enabled=True)
        for command in ("git clean -f", "git clean -d", "git clean -x", "git clean -fd", "git clean -fdx",
                        "git clean --force", "git reset --hard", "git branch -D topic"):
            result = self.check_all({"command": command}, spec, "git_destructive", "ask")
            self.assertIn("unpushed=1", result.reason)
            self.assertIn("dirty=yes", result.reason)
        self.git("add", "-A")
        self.git("commit", "-m", "clean")
        result = self.check_all({"command": "git clean -f"}, spec, "git_destructive", "ask")
        self.assertIn("dirty=no", result.reason)
        self.check_all({"command": "git clean -n"}, spec)
        self.check_all({"command": "git clean --dry-run"}, spec)

    def test_destructive_context_fails_open(self):
        for failure in (OSError("unavailable"), subprocess.TimeoutExpired("git", 1)):
            with patch("ocx.guardrails.subprocess.run", side_effect=failure):
                result = self.check_all({"command": "git clean -f"}, GuardrailsSpec(git_enabled=True),
                                        "git_destructive", "ask")
            self.assertNotIn("unpushed", result.reason)
            self.assertNotIn("dirty", result.reason)

    def test_secret_op_signin_and_typographic_dashes(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("op signin", "op signin --account example", "sudo op signin",
                        "az keyvault secret show —name sample", "gcloud secrets versions access latest –secret x",
                        "op run —env-file=x -- ls", "op item list —vault x"):
            self.check_all({"command": command}, spec, "secrets")
        self.check_all({"command": "op run --env-file=x -- ls"}, spec)
        self.check_all({"command": "echo —hello"}, spec)

    def test_secret_az_keyvault_set_requires_silent_output(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("az keyvault secret set --vault-name v --name n --value x",
                        "az keyvault secret set --vault-name v --name n --value x -o json",
                        "az keyvault secret import --vault-name v --name n --file f",
                        "az keyvault secret set --name n --value $(op read op://v/i/f) -o none",
                        'az keyvault secret set --name n --value "$(op read op://v/i/f)" --output none'):
            self.check_all({"command": command}, spec, "secrets")
        for command in ("az keyvault secret set --name n --value x -o none",
                        "az keyvault secret set --name n --value x --output none",
                        "az keyvault secret set --name n --value x --output=none"):
            self.check_all({"command": command}, spec)

    def test_secret_safe_capture_versus_bare_stdout(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("VAR=$(op read op://v/i/f)", 'VAR="$(op read op://v/i/f)"',
                        "export VAR=$(op item get sample --fields password)",
                        "VAR=$(gcloud secrets versions access latest --secret s)",
                        "VAR=$(az keyvault secret show --name n --query value -o tsv)",
                        "VAR=$(az keyvault secret show --name n --query value --output tsv)",
                        "VAR=$(az keyvault secret show --name n --query value --output=tsv)",
                        "op run --env-file=x -- ls"):
            self.check_all({"command": command}, spec)
        for command in ("op read op://v/i/f", "op item get sample", "echo $(op read op://v/i/f)",
                        'echo "$(op read op://v/i/f)"', "VAR=\x60op read op://v/i/f\x60",
                        "az keyvault secret show --name n --query value -o tsv",
                        "az keyvault secret show --name n",
                        "VAR=$(az keyvault secret show --name n -o tsv)",
                        "VAR=$(az keyvault secret show --name n --query value -o json)",
                        "az keyvault secret list --vault-name v",
                        "gcloud secrets versions access latest --secret s",
                        "VAR=$(op signin)"):
            self.check_all({"command": command}, spec, "secrets")

    def test_secret_env_file_print_class_reads(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("source .env", ". .env.production", "sed -n 1p .env.staging", "awk 1 .env",
                        "rg KEY .env", "tail -f .env.local"):
            self.check_all({"command": command}, spec, "secrets")
        for command in ("cat .env.sample", "cat .env.example", "docker run --env-file=.env img",
                        "bash env_keys.sh", "git add . .env.example"):
            self.check_all({"command": command}, spec)

    def test_secret_postgres_clients_reject_credentials_in_argv(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("psql postgres://user:pw@host/db", "pg_dump postgresql://host/db", "pgcli password=x host=h",
                        "pg_restore $DSN", 'psql "$DATABASE_URL"', "pg_dumpall $\x7bCONN}"):
            self.check_all({"command": command}, spec, "secrets")
        self.check_all({"command": "psql -h localhost -d app"}, spec)
        self.check_all({"command": "echo postgres://host/db"}, spec)

    def test_secret_variable_suffixes_and_env_wrappers(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("echo $APIKEY", "echo $GHTOKEN", "echo $ACCESSKEY", "echo $\x7bPRIVATEKEY:-x}",
                        "echo $AUTHTOKEN", "env printenv API_KEY", 'env -S "printenv API_KEY"',
                        "env FLAG=1 printenv APP_TOKEN", "env sh -c 'echo $APP_TOKEN'"):
            self.check_all({"command": command}, spec, "secrets")
        for command in ("echo $MONKEY", "echo $KEYBOARD_LAYOUT", "echo $TOKENIZER", "env printenv HOME",
                        'env -S "printenv HOME"'):
            self.check_all({"command": command}, spec)

    def test_embedded_substitution_and_semicolons_after_parentheses(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        self.check_all({"command": "VAR=$(op read op://v/i/f); cat .env"}, spec, "secrets")
        self.check_all({"command": "VAR=$(op read op://v/i/f);echo done"}, spec)
        self.check_all({"command": "(op read op://v/i/f)"}, spec, "secrets")

    def gate_spec(self):
        return replace(self.role_spec(), escalation_gate=EscalationGateSpec(
            enabled=True, target_pattern=r"^master$", required_tags=("[ESCALATION]",), max_words=40,
            block_patterns=(r"(?i)\b(?:approved|go ahead)\b",), exempt_tags=("[ESCALATION-RULING]",),
            master_blocked_target_pattern=r"^executor"))

    def test_role_aware_escalation_gate_matrix(self):
        spec = self.gate_spec()
        project, master = self.root / "projects/alpha", self.root
        cases = (
            (project, "master", "need a decision", "escalation_gate"),
            (project, "master", "[ESCALATION] need a decision", ""),
            (project, "executor-1", "approved, go ahead", ""),
            (master, "executor-1", "do the task", "escalation_gate"),
            (master, "planner-alpha", "approved, go ahead", "escalation_gate"),
            (master, "planner-alpha", "[ESCALATION-RULING] approved, go ahead", ""),
            (master, "executor-1", "[ESCALATION-RULING] approved", "escalation_gate"),
            (master, "master", "need a decision", ""),
            (project, "master", "[ESCALATION] " + "word " * 40, "escalation_gate"),
            (self.root.parent, "master", "need a decision", "escalation_gate"),
        )
        for cwd, recipient, body, rule in cases:
            with self.subTest(cwd=cwd, recipient=recipient, body=body[:30]):
                self.check_all({"recipient": recipient, "content": body}, spec, rule, kind="message", cwd=cwd)

    def shell_gate(self, **extra):
        inbox = self.root / "inbox" / "INBOX.md"
        gate = EscalationGateSpec(
            enabled=True, target_pattern=r"^chief-planner$", shell_target_pattern=r"^w9:pA$",
            required_tags=("[ESCALATION",), max_words=10, exempt_tags=("[REPLY]",),
            master_blocked_target_pattern=r"^w9:pE", inbox_path=str(inbox), **extra)
        return replace(self.role_spec(), escalation_gate=gate), inbox

    def inbox_lines(self, inbox):
        return inbox.read_text().splitlines() if inbox.exists() else []

    def test_shell_herdr_untagged_denied_and_appended_to_inbox(self):
        spec, inbox = self.shell_gate()
        cwd = self.root / "projects/alpha"
        commands = ('herdr --session work agent prompt w9:pA "routine status"',
                    'herdr --session work pane send-text w9:pA "routine status"',
                    'git status && herdr --session work agent prompt w9:pA "routine"',
                    'FOO=1 env herdr -s work --json agent prompt --timeout 5 --pane=x w9:pA "routine"',
                    "sh -c 'herdr agent prompt w9:pA routine'")
        expected = 0
        for command in commands:
            for harness, name, key in (("claude", "Bash", "command"), ("agy", "run_command", "CommandLine"),
                                       ("codex", "shell", "command")):
                with self.subTest(command=command, harness=harness):
                    result = evaluate_guardrails(self.payload(harness, name, {key: command}), harness=harness,
                                                 cwd=str(cwd), spec=spec)
                    expected += 1
                    self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
                    self.assertIn("Untagged notice appended", result.reason)
                    self.assertEqual(len(self.inbox_lines(inbox)), expected)
        line = self.inbox_lines(inbox)[0]
        self.assertRegex(line, r"^- \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \| alpha \| routine status$")

    def test_inbox_notice_hints_only_for_ask_like_redirected_prompts(self):
        spec, inbox = self.shell_gate()
        cwd = self.root / "projects/alpha"
        asks = ("please relay this?", "can we get your yes?", "Need you to confirm", "waiting on a ruling",
                "what is the answer")
        for body in asks + ("Move 13 landed at abc1234.", "routine status"):
            with self.subTest(body=body):
                before = len(self.inbox_lines(inbox))
                command = f'herdr --session work agent prompt w9:pA "{body}"'
                result = evaluate_guardrails(self.payload("claude", "Bash", {"command": command}), harness="claude",
                                             cwd=str(cwd), spec=spec)
                self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
                self.assertIn("Untagged notice appended", result.reason)
                self.assertEqual(len(self.inbox_lines(inbox)), before + 1)  # the append is never dropped
                if body in asks:
                    self.assertIn("Hint: this looks like an ask or relay", result.reason)
                    self.assertIn("[ESCALATION: ...]", result.reason)
                    self.assertIn("redirected prompts only", result.reason)
                else:
                    self.assertNotIn("Hint", result.reason)
        with patch("ocx.guardrails._ASK_LIKE") as pattern:
            pattern.search.side_effect = RuntimeError("boom")
            result = evaluate_guardrails(self.payload("claude", "Bash", {
                "command": 'herdr agent prompt w9:pA "please?"'}), harness="claude", cwd=str(cwd), spec=spec)
            self.assertIn("Untagged notice appended", result.reason)
            self.assertNotIn("Hint", result.reason)

    def test_shell_herdr_list_form_and_newlines_collapse(self):
        spec, inbox = self.shell_gate()
        cwd = self.root / "projects/alpha"
        payload = self.payload("codex", "shell", {"command": ["herdr", "agent", "prompt", "w9:pA", "a\n\n  b", "c" * 500]})
        self.assertEqual(evaluate_guardrails(payload, harness="codex", cwd=str(cwd), spec=spec).action, "deny")
        lines = self.inbox_lines(inbox)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].split(" | ", 2)[2].startswith("a b c"))
        self.assertLessEqual(len(lines[0].split(" | ", 2)[2]), 400)

    def test_shell_herdr_redirections_do_not_hide_the_target(self):
        spec, inbox = self.shell_gate()
        cwd = self.root / "projects/alpha"
        untagged = ('herdr --session work agent prompt 2>&1 w9:pA "routine status"',
                    'herdr --session work 2>&1 agent prompt w9:pA "routine status"',
                    'herdr --session work agent prompt >/dev/null w9:pA "routine status"',
                    'herdr --session work agent prompt 1>&2 w9:pA "routine status"',
                    'herdr --session work agent prompt &> /tmp/out w9:pA "routine status"',
                    'herdr --session work agent prompt < /dev/null w9:pA "routine status"',
                    'herdr --session work pane send-text 2>/dev/null w9:pA "routine status"',
                    'herdr --session work agent prompt w9:pA "routine status" 2>&1',
                    'herdr --session work agent prompt w9:pA "routine status" >> out.log 2>&1')
        for expected, command in enumerate(untagged, 1):
            with self.subTest(command=command):
                self.check_all({"command": command}, spec, "escalation_gate", cwd=cwd)
                self.assertEqual(len(self.inbox_lines(inbox)), expected * 3)
        self.assertTrue(all(line.endswith("| routine status") for line in self.inbox_lines(inbox)))
        for command in ('herdr agent prompt 2>&1 w9:pA "[ESCALATION: x] need ruling"',
                        'herdr 2>&1 agent prompt w9:pOther "hello"'):
            self.check_all({"command": command}, spec, cwd=cwd)
        for command in ('herdr agent prompt 2>&1 w9:pEx "[ESCALATION] go"', 'herdr 2>&1 agent prompt >/dev/null w9:pEx "go"'):
            self.check_all({"command": command}, spec, "escalation_gate", cwd=self.root)
        self.assertEqual(len(self.inbox_lines(inbox)), len(untagged) * 3)

    def test_shell_herdr_spaced_number_before_redirect_is_not_an_fd(self):
        spec, inbox = self.shell_gate()
        cwd = self.root / "projects/alpha"
        commands = ('herdr --session work agent prompt --timeout 30 >/dev/null w9:pA "routine status"',
                    'herdr --session work agent prompt --timeout 30 2>&1 w9:pA "routine status"',
                    "sh -c 'herdr agent prompt --timeout 30 > /dev/null 2>&1 w9:pA \"routine status\"'")
        for number, command in enumerate(commands, 1):
            with self.subTest(command=command):
                self.check_all({"command": command}, spec, "escalation_gate", cwd=cwd)
                self.assertEqual(len(self.inbox_lines(inbox)), number * 3)
        self.assertTrue(all(line.endswith("| routine status") for line in self.inbox_lines(inbox)))
        self.check_all({"command": 'herdr agent prompt w9:pA "routine 5" 5 > out.log'}, spec, "escalation_gate", cwd=cwd)
        self.assertTrue(self.inbox_lines(inbox)[-1].endswith("| routine 5 5"))

    def test_shell_herdr_fd_prefix_inside_substitutions_and_nested_shells(self):
        spec, inbox = self.shell_gate()
        cwd = self.root / "projects/alpha"
        commands = ('echo "$(herdr agent prompt 2>/dev/null w9:pA routine)"',
                    "sh -c 'sh -c \"herdr agent prompt 2>/dev/null w9:pA routine\"'",
                    'env -S "herdr agent prompt 2>&1 w9:pA routine"',
                    'VAR=$(herdr agent prompt 2>/dev/null w9:pA routine)')
        for number, command in enumerate(commands, 1):
            with self.subTest(command=command):
                self.check_all({"command": command}, spec, "escalation_gate", cwd=cwd)
                self.assertEqual(len(self.inbox_lines(inbox)), number * 3)
        self.assertTrue(all(line.endswith("| routine") for line in self.inbox_lines(inbox)))

    def test_shell_herdr_comment_quotes_do_not_open_quote_mode(self):
        spec, inbox = self.shell_gate()
        cwd = self.root / "projects/alpha"
        command = "# Don't print\nherdr agent prompt 2>/dev/null w9:pA \"routine status\""
        self.check_all({"command": command}, spec, "escalation_gate", cwd=cwd)
        lines = self.inbox_lines(inbox)
        self.assertEqual(len(lines), 3)
        self.assertTrue(all(line.endswith("| routine status") for line in lines))

    def test_shell_herdr_quoted_angle_brackets_stay_in_the_body(self):
        spec, inbox = self.shell_gate()
        cwd = self.root / "projects/alpha"
        self.check_all({"command": 'herdr agent prompt w9:pA "[ESCALATION] a > b < c 2>&1"'}, spec, cwd=cwd)
        self.assertEqual(self.inbox_lines(inbox), [])
        self.check_all({"command": 'herdr agent prompt w9:pA "x > y" 2>&1'}, spec, "escalation_gate", cwd=cwd)
        self.assertTrue(all(line.endswith("| x > y") for line in self.inbox_lines(inbox)))
        self.assertEqual(len(self.inbox_lines(inbox)), 3)

    def test_shell_herdr_allowed_cases_never_write_inbox(self):
        spec, inbox = self.shell_gate()
        cwd = self.root / "projects/alpha"
        for command in ('herdr --session work agent prompt w9:pA "[ESCALATION: architecture] Need seam ruling."',
                        'herdr --session work agent prompt w9:pA "[REPLY] Here is the diff you asked for."',
                        'herdr --session work agent prompt w9:pOther "hello"',
                        'herdr --session work pane list', "echo herdr agent prompt w9:pA hi"):
            self.check_all({"command": command}, spec, cwd=cwd)
        self.check_all({"command": 'herdr agent prompt w9:pA "[ESCALATION] ' + "word " * 10 + '"'}, spec,
                       "escalation_gate", cwd=cwd)
        self.assertEqual(self.inbox_lines(inbox), [])

    def test_shell_herdr_without_inbox_and_master_block_and_secrets_order(self):
        spec, inbox = self.shell_gate()
        plain = replace(spec, escalation_gate=replace(spec.escalation_gate, inbox_path=""))
        cwd = self.root / "projects/alpha"
        result = evaluate_guardrails(self.payload("claude", "Bash", {"command": 'herdr agent prompt w9:pA "hi"'}),
                                     harness="claude", cwd=str(cwd), spec=plain)
        self.assertEqual(result.reason, "The message needs a required escalation tag.")
        self.check_all({"command": 'herdr agent prompt w9:pEx "[ESCALATION] go"'}, spec, "escalation_gate", cwd=self.root)
        self.check_all({"command": 'herdr agent prompt w9:pA "routine"'}, spec, cwd=self.root)
        secret = replace(spec, secrets_enabled=True)
        self.check_all({"command": 'echo $OPENAI_API_KEY && herdr agent prompt w9:pA "routine"'}, secret,
                       "secrets", cwd=cwd)
        self.assertEqual(self.inbox_lines(inbox), [])

    def test_shell_herdr_inbox_failure_still_denies_and_message_inbox(self):
        spec, inbox = self.shell_gate()
        cwd = self.root / "projects/alpha"
        inbox.parent.write_text("file blocks directory")
        result = evaluate_guardrails(self.payload("claude", "Bash", {"command": 'herdr agent prompt w9:pA "hi"'}),
                                     harness="claude", cwd=str(cwd), spec=spec)
        self.assertEqual((result.action, result.rule), ("deny", "escalation_gate"))
        self.assertIn("inbox write failed", result.reason)
        inbox.parent.unlink()
        relative = replace(spec, escalation_gate=replace(spec.escalation_gate, inbox_path="rel/INBOX.md",
                                                         target_pattern=r"^master$"))
        self.check_all({"recipient": "master", "content": "need a decision"}, relative, "escalation_gate",
                       kind="message", cwd=cwd)
        self.assertEqual(len(self.inbox_lines(self.root / "rel/INBOX.md")), 3)

    def test_fire_log_appends_on_deny_and_ask_only(self):
        log = self.root / "logs" / "fired.log"
        log.parent.mkdir()
        spec = GuardrailsSpec(git_enabled=True, secrets_enabled=True, fire_log_path=str(log),
                              rule_id_map={"git_push_protected": "RULE-0004"})
        today = datetime.now(timezone.utc).date().isoformat()
        self.check_all({"command": "git status"}, spec)
        self.assertFalse(log.exists())
        self.check_all({"command": "git push origin main"}, spec, "git_push_protected")
        self.assertEqual(log.read_text().splitlines(), [f"{today} RULE-0004 pitloop-guardrails"] * 3)
        self.check_all({"command": "git push -f origin topic"}, spec, "git_force_push", "ask")
        self.check_all({"command": "cat .env"}, spec, "secrets")
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 9)
        self.assertEqual(lines[3], f"{today} git_force_push pitloop-guardrails")
        self.assertEqual(lines[6], f"{today} secrets pitloop-guardrails")

    def test_fire_log_fails_open(self):
        spec = GuardrailsSpec(secrets_enabled=True, fire_log_path=str(self.root / "missing" / "dir" / "x.log"))
        self.check_all({"command": "cat .env"}, spec, "secrets")
        with patch("ocx.guardrails.Path.open", side_effect=PermissionError("denied")):
            self.check_all({"command": "cat .env"}, replace(spec, fire_log_path=str(self.root / "x.log")), "secrets")

    def test_capture_rejects_redirections_pipelines_and_unsafe_enclosing_context(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("VALUE=$(op read op://vault/item/password >&2)",
                        "VALUE=$(op read op://vault/item/password 1>&2)",
                        "VALUE=$(op read op://vault/item/password > out.txt)",
                        "VALUE=$(op read op://vault/item/password &> out.txt)",
                        "VALUE=$(op read op://vault/item/password | tee /dev/stderr)",
                        "VALUE=$(gcloud secrets versions access latest --secret s >&2)",
                        "VALUE=$(az keyvault secret show --name n --query value -o tsv >&2)",
                        "VALUE=$(az keyvault secret show --name n --query value -o tsv | cat)",
                        'echo "$(VAR=$(op read op://vault/item/password); echo $VAR)"',
                        'echo "$(op read op://vault/item/password)"',
                        "echo $(VAR=$(op read op://vault/item/password); echo done)"):
            self.check_all({"command": command}, spec, "secrets")
        for command in ("VALUE=$(op read op://vault/item/password)",
                        'VALUE="$(VAR=$(op read op://vault/item/password); echo done)"',
                        "VALUE=$(op read op://vault/item/password 2>/dev/null)",
                        "VALUE=$(op read op://vault/item/password 2>&1)"):
            self.check_all({"command": command}, spec)

    def test_env_wrappers_are_unwrapped_before_classification(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("env sh -c 'printenv API_KEY'", "env bash -c 'cat .env'", "env zsh -c 'op read op://v/i/f'",
                        'env echo "$(op read op://vault/item/password)"', "env FLAG=1 sh -lc 'echo $APP_TOKEN'",
                        "env -S 'sh -c \"printenv API_KEY\"'", "env -u HOME env printenv API_KEY",
                        "sudo env bash -c 'printenv APP_SECRET'"):
            self.check_all({"command": command}, spec, "secrets")
        for command in ("env sh -c 'echo hello'", "env FLAG=1 bash -c 'ls'", "VALUE=$(env op read op://v/i/f)",
                        'VALUE="$(env op read op://v/i/f)"', "env python script.py"):
            self.check_all({"command": command}, spec)
        for harness_command in ("env git push origin main",):
            self.check_all({"command": harness_command}, GuardrailsSpec(git_enabled=True), "git_push_protected")

    def test_git_ask_does_not_hide_a_later_deny(self):
        spec = GuardrailsSpec(git_enabled=True)
        for command, rule in (
                ("git push -f origin feature-x; git push -f origin main", "git_force_push"),
                ("git clean -f && git push origin main", "git_push_protected"),
                ("git reset --hard; git push -f origin main", "git_force_push"),
                ("git push -f origin feature-x\ngit push --force", "git_force_push"),
                ("git branch -D topic; git push origin master", "git_push_protected")):
            self.check_all({"command": command}, spec, rule, "deny")
        self.check_all({"command": "git push -f origin a; git push -f origin b"}, spec, "git_force_push", "ask")
        self.check_all({"command": "git push -f origin a; git clean -f"}, spec, "git_force_push", "ask")
        self.check_all({"command": "git clean -f; git status"}, spec, "git_destructive", "ask")

    def test_commit_identity_ask_does_not_hide_a_later_deny(self):
        self.commit_repo("dev@other.org")
        spec = GuardrailsSpec(git_enabled=True, required_commit_email_domain="@example.com")
        self.check_all({"command": "git commit -m x; git push -f origin main"}, spec, "git_force_push", "deny")
        self.check_all({"command": "git commit -m x && git push origin main"}, spec, "git_push_protected", "deny")
        self.check_all({"command": "git commit -m x; git -C $REPO commit -m y"}, spec, "git_commit_identity", "deny")
        self.check_all({"command": "git commit -m x; git status"}, spec, "git_commit_identity", "ask")
        self.check_all({"command": "git push -f origin a; git commit -m x"}, spec, "git_force_push", "ask")

    def two_repos(self):
        repos = {}
        for name, email in (("a", "dev@example.com"), ("b", "dev@other.org")):
            path = self.root / name
            path.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(path), "config", "user.email", email], check=True, capture_output=True)
            repos[name] = path
        return repos

    def test_git_dir_selector_chooses_the_probed_repo(self):
        repos = self.two_repos()
        spec = GuardrailsSpec(git_enabled=True, required_commit_email_domain="@example.com")
        a, b = repos["a"], repos["b"]
        for selector in (f"--git-dir={b}/.git --work-tree={b}", f"--git-dir {b}/.git --work-tree {b}",
                         f"--git-dir={b}/.git", f"--git-dir {b}/.git", f"--work-tree={b} --git-dir={b}/.git"):
            with self.subTest(selector=selector):
                result = self.check_all({"command": f"git {selector} commit -m x"}, spec,
                                        "git_commit_identity", "ask", cwd=a)
                self.assertIn("dev@other.org", result.reason)
        for selector in (f"--git-dir={a}/.git --work-tree={a}", f"--git-dir {a}/.git --work-tree {a}",
                         f"--git-dir={a}/.git"):
            with self.subTest(selector=selector):
                self.check_all({"command": f"git {selector} commit -m x"}, spec, cwd=b)
        self.check_all({"command": "git commit -m x"}, spec, "git_commit_identity", "ask", cwd=b)
        self.check_all({"command": "git commit -m x"}, spec, cwd=a)
        self.check_all({"command": f"git -C {a} commit -m x"}, spec, cwd=b)

    def test_work_tree_alone_does_not_select_another_repository(self):
        repos = self.two_repos()
        spec = GuardrailsSpec(git_enabled=True, required_commit_email_domain="@example.com")
        a, b = repos["a"], repos["b"]
        # Git still discovers the repository from cwd; --work-tree only moves the checkout.
        self.check_all({"command": f"git --work-tree={b} commit -m x"}, spec, cwd=a)
        self.check_all({"command": f"git --work-tree {a} commit -m x"}, spec, "git_commit_identity", "ask", cwd=b)
        self.check_all({"command": f"git --work-tree={self.root / 'elsewhere'} push"}, GuardrailsSpec(git_enabled=True),
                       "git_push_protected", cwd=a)

    def test_relative_git_dir_before_c_is_resolved_by_git(self):
        repos = self.two_repos()
        a, b = repos["a"], repos["b"]
        subprocess.run(["git", "-C", str(b), "symbolic-ref", "HEAD", "refs/heads/topic"], check=True)
        spec = GuardrailsSpec(git_enabled=True)
        self.check_all({"command": "git --git-dir=.git -C a push"}, spec, "git_push_protected", cwd=self.root)
        self.check_all({"command": "git --git-dir .git -C a push"}, spec, "git_push_protected", cwd=self.root)
        self.check_all({"command": "git --git-dir=.git -C b push"}, spec, cwd=self.root)
        self.check_all({"command": "git -C b --git-dir=.git push"}, spec, cwd=self.root)
        email = GuardrailsSpec(git_enabled=True, required_commit_email_domain="@example.com")
        self.check_all({"command": "git --git-dir=.git -C b commit -m x"}, email, "git_commit_identity", "ask",
                       cwd=self.root)
        self.check_all({"command": "git --git-dir=.git -C a commit -m x"}, email, cwd=self.root)

    def test_dynamic_selectors_cannot_be_verified(self):
        repos = self.two_repos()
        spec = GuardrailsSpec(git_enabled=True)
        for selector in ("-C $REPO", "--git-dir=$REPO/.git", "--work-tree \x60pwd\x60", "-C \"$(pwd)\""):
            with self.subTest(selector=selector):
                self.check_all({"command": f"git {selector} push"}, spec, "git_push_protected", cwd=repos["b"])
                self.check_all({"command": f"git {selector} push origin topic"}, spec, cwd=repos["b"])
                result = self.check_all({"command": f"git {selector} clean -f"}, spec, "git_destructive", "ask",
                                        cwd=repos["b"])
                self.assertNotIn("dirty", result.reason)
        email = GuardrailsSpec(git_enabled=True, required_commit_email_domain="@example.com")
        self.check_all({"command": "git --work-tree \x60pwd\x60 commit -m x"}, email, "git_commit_identity", "deny",
                       cwd=repos["a"])

    def test_git_dir_and_work_tree_selectors_with_shell_variables_are_denied(self):
        repos = self.two_repos()
        spec = GuardrailsSpec(git_enabled=True, required_commit_email_domain="@example.com")
        for selector in ("--git-dir=$REPO/.git", "--work-tree=$REPO", "--git-dir $REPO/.git", "--work-tree $REPO"):
            self.check_all({"command": f"git {selector} commit -m x"}, spec, "git_commit_identity", "deny",
                           cwd=repos["a"])
        self.check_all({"command": "git --git-dir=$REPO/.git -c user.email=a@example.com commit -m x"}, spec,
                       cwd=repos["b"])

    def test_git_dir_selector_chooses_branch_for_bare_push(self):
        repos = self.two_repos()
        subprocess.run(["git", "-C", str(repos["b"]), "symbolic-ref", "HEAD", "refs/heads/topic"], check=True)
        spec = GuardrailsSpec(git_enabled=True)
        self.check_all({"command": f"git --git-dir={repos['b']}/.git push"}, spec, cwd=repos["a"])
        self.check_all({"command": f"git --git-dir={repos['a']}/.git push"}, spec, "git_push_protected", cwd=repos["b"])

    def test_shell_wrapper_keeps_redirection_and_pipeline_context(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ('VALUE=$(sh -c "op read op://vault/item/password" >&2)',
                        "VALUE=$(sh -c 'op read op://vault/item/password' | tee /dev/stderr)",
                        "VALUE=$(bash -c 'op read op://vault/item/password' 1>&2)",
                        "VALUE=$(zsh -c 'op read op://vault/item/password' > out.txt)",
                        "VALUE=$(env sh -c 'op read op://vault/item/password' >&2)",
                        "VALUE=$(sh -c 'op read op://vault/item/password' | cat)",
                        "sh -c 'op read op://vault/item/password'",
                        'VALUE=$(sh -c "az keyvault secret show --name n --query value -o tsv" >&2)'):
            self.check_all({"command": command}, spec, "secrets")
        for command in ("VALUE=$(sh -c 'op read op://vault/item/password')",
                        "VALUE=$(bash -c 'op read op://vault/item/password' 2>/dev/null)",
                        "VALUE=$(env sh -c 'op read op://vault/item/password' 2>&1)"):
            self.check_all({"command": command}, spec)

    def test_env_wrapped_printers_and_assignments_keep_substitution_context(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        for command in ("env echo $(op read op://vault/item/password)",
                        "env printf %s $(op read op://vault/item/password)",
                        'env echo "$(op read op://vault/item/password)"',
                        'env FLAG=1 printf %s "$(op read op://vault/item/password)"',
                        "env -i env echo $(op read op://vault/item/password)",
                        "env -S 'echo $(op read op://vault/item/password)'",
                        'env VALUE="$(printenv API_KEY >&2)" true',
                        'env VALUE="$(op read op://vault/item/password >&2)" true',
                        "env VALUE=$(op read op://vault/item/password >&2) true",
                        'FLAG=1 env VALUE="$(printenv API_KEY)" true',
                        'env -C "$(op read op://vault/item/password)" true'):
            self.check_all({"command": command}, spec, "secrets")
        for command in ('env VALUE="$(op read op://vault/item/password)" true',
                        "env VALUE=$(op read op://vault/item/password) python script.py",
                        'env -u HOME FLAG="$(echo ok)" echo done'):
            self.check_all({"command": command}, spec)

    def test_wrapped_shell_body_cannot_grant_nested_captures_when_output_is_exposed(self):
        spec = GuardrailsSpec(secrets_enabled=True)
        body = "'VALUE=$(op read op://vault/item/password); echo \"$VALUE\"'"
        for command in (f"VALUE=$(sh -c {body} >&2)", f"VALUE=$(sh -c {body} | tee /dev/stderr)",
                        f"VALUE=$(bash -c {body} 1>&2)", f"VALUE=$(zsh -c {body} > out.txt)",
                        f"VALUE=$(env sh -c {body} >&2)", f"sh -c {body} >&2", f"sh -c {body} | cat",
                        "VALUE=$(env -S \"sh -c 'VAR=$(op read op://vault/item/password)'\" >&2)"):
            self.check_all({"command": command}, spec, "secrets")
        for command in (f"VALUE=$(sh -c {body})", f"VALUE=$(sh -c {body} 2>/dev/null)",
                        "sh -c 'VAR=$(op read op://vault/item/password); use \"$VAR\"'"):
            self.check_all({"command": command}, spec)

    def test_pool_pane_close_is_denied_and_lookup_is_scoped(self):
        spec = GuardrailsSpec(protect_pool_panes=True)
        seen = []

        def pool(session, tab):
            seen.append((session, tab))
            return {"w1:p32", "w1:p33"}

        def run(command, **kw):
            return evaluate_guardrails(self.payload("claude", "Bash", {"command": command}), harness="claude",
                                       cwd=str(self.root), spec=spec, pool_panes_fn=pool, **kw)

        for command in ("herdr --session demo-session pane close w1:p32", "herdr pane close --pane w1:p32",
                        "herdr --session=demo-session pane close w1:p32 2>&1", "echo ok && herdr pane close w1:p32",
                        'sh -c "herdr pane close w1:p32"', "herdr -s demo-session pane close w1:p32",
                        "herdr -s=demo-session pane close w1:p32", "herdr pane close --pane=w1:p33",
                        "herdr pane close --session demo-session w1:p32", "herdr --json pane close w1:p32 | cat"):
            with self.subTest(command=command):
                result = run(command)
                self.assertEqual((result.action, result.rule), ("deny", "pool_pane_protect"))
                self.assertIn("pitloop clean", result.reason)
                self.assertEqual(result.reason, DEFAULT_POOL_PANE_REASON)
        seen.clear()
        run("herdr --session demo-session pane close w1:p32", pool_tab="pool", pool_session="cfg")
        run("herdr pane close w1:p32", pool_tab="pool", pool_session="cfg")
        self.assertEqual(seen, [("demo-session", "pool"), ("cfg", "pool")])

    def test_pool_pane_close_fails_closed_on_dynamic_targets_and_lookup_failure(self):
        spec = GuardrailsSpec(protect_pool_panes=True)

        def run(command, fn):
            return evaluate_guardrails(self.payload("claude", "Bash", {"command": command}), harness="claude",
                                       cwd=str(self.root), spec=spec, pool_panes_fn=fn)

        def boom(session, tab):
            raise RuntimeError("herdr down")

        for command in ("herdr pane close $PANE", "herdr pane close --current", "herdr pane close",
                        "herdr pane close `cat pane.txt`", 'herdr pane close "$(pick)"'):
            with self.subTest(command=command):
                calls = []
                result = run(command, lambda s, t: calls.append(1) or set())
                self.assertEqual((result.action, result.rule), ("deny", "pool_pane_protect"))
                self.assertEqual(calls, [])
        for fn in (lambda s, t: None, boom):
            self.assertEqual(run("herdr pane close w9:p99", fn).rule, "pool_pane_protect")

    def test_pool_pane_close_allows_non_pool_targets_and_other_commands_without_lookup(self):
        spec = GuardrailsSpec(protect_pool_panes=True)
        calls = []

        def pool(session, tab):
            calls.append((session, tab))
            return {"w1:p32"}

        def run(command, spec=spec):
            return evaluate_guardrails(self.payload("claude", "Bash", {"command": command}), harness="claude",
                                       cwd=str(self.root), spec=spec, pool_panes_fn=pool)

        self.assertEqual(run("herdr pane close w9:p99").action, "allow")
        self.assertEqual(calls, [(None, None)])
        calls.clear()
        for command in ("herdr --session demo-session pane run w1:p32 /exit", "git status", "herdr pane list",
                        "echo herdr pane close w1:p32", "herdr tab close w1:p32",
                        "echo `date` && herdr pane list"):
            with self.subTest(command=command):
                self.assertEqual(run(command).action, "allow")
        self.assertEqual(calls, [])
        calls.clear()
        self.assertEqual(run("herdr pane close w1:p32", GuardrailsSpec()).action, "allow")
        self.assertFalse(GuardrailsSpec().protect_pool_panes)
        self.assertEqual(calls, [])

    def test_pool_pane_session_argument_with_shell_expansion_is_denied(self):
        spec = GuardrailsSpec(protect_pool_panes=True)
        for command in ('herdr --session "$SESSION" pane close w1:p32', "herdr -s `cat s` pane close w9:p99",
                        'herdr pane close --session "$(pick)" w9:p99', 'herdr --session=$S pane close w9:p99',
                        "herdr --session `cat s` pane close w9:p99", "herdr --session $(pick a) pane close w9:p99",
                        "herdr --session `printf '%s' demo-session | cat` pane close w1:p32",
                        "herdr --session `echo a; echo demo-session` pane close w9:p99",
                        "herdr pane close `printf '%s' w9:p99 | cat`", 'herdr --session "`a | b`" pane close w9:p99'):
            with self.subTest(command=command):
                calls = []
                result = evaluate_guardrails(self.payload("claude", "Bash", {"command": command}), harness="claude",
                                             cwd=str(self.root), spec=spec,
                                             pool_panes_fn=lambda s, t: calls.append(1) or set())
                self.assertEqual((result.action, result.rule), ("deny", "pool_pane_protect"))
                self.assertEqual(calls, [])

    def test_pool_pane_backtick_masking_keeps_unrelated_commands_allowed(self):
        spec = GuardrailsSpec(protect_pool_panes=True)
        calls = []

        def pool(session, tab):
            calls.append((session, tab))
            return {"w1:p32"}

        def run(command):
            return evaluate_guardrails(self.payload("claude", "Bash", {"command": command}), harness="claude",
                                       cwd=str(self.root), spec=spec, pool_panes_fn=pool)

        for command in ("echo 'docs: herdr pane close w1:p32 | tee x; `herdr pane close w1:p32`'",
                        "echo `date` && herdr pane close w9:p99", "echo `date | cat`; herdr pane close w9:p99",
                        "echo 'a' `date` 'herdr pane close w1:p32'"):
            with self.subTest(command=command):
                self.assertEqual(run(command).action, "allow")
        self.assertEqual(calls, [(None, None)] * 2)  # only the two real non-pool closes were looked up
        self.assertEqual(run("echo `date` && herdr pane close w1:p32").rule, "pool_pane_protect")
        self.assertEqual(run("herdr --session `printf demo-session | cat` pane close w1:p32").rule, "pool_pane_protect")

    def test_pool_pane_close_inside_backtick_bodies_is_inspected(self):
        spec = GuardrailsSpec(protect_pool_panes=True)

        def run(command):
            return evaluate_guardrails(self.payload("claude", "Bash", {"command": command}), harness="claude",
                                       cwd=str(self.root), spec=spec, pool_panes_fn=lambda s, t: {"w1:p32"})

        for command in ("echo `herdr pane close w1:p32`", "result=`herdr pane close w1:p32`",
                        'echo "`herdr --session demo-session pane close w1:p32`"',
                        "echo `herdr pane close w1:p32 | cat`", "echo `herdr pane close $PANE`"):
            with self.subTest(command=command):
                result = run(command)
                self.assertEqual((result.action, result.rule), ("deny", "pool_pane_protect"))
        for command in ("echo 'docs `herdr pane close w1:p32`'", "echo `date` && herdr pane close w9:p99",
                        "echo `herdr pane close w9:p99`"):
            with self.subTest(command=command):
                self.assertEqual(run(command).action, "allow")
        calls = []
        spec_calls = GuardrailsSpec(protect_pool_panes=True)
        for command in ("printf ok # Avoid `herdr pane close w1:p32`", "# `herdr pane close w1:p32`",
                        "echo ok;# `herdr pane close w1:p32`\nls", "(printf ok) # `herdr pane close w1:p32`"):
            with self.subTest(command=command):
                result = evaluate_guardrails(self.payload("claude", "Bash", {"command": command}), harness="claude",
                                             cwd=str(self.root), spec=spec_calls,
                                             pool_panes_fn=lambda s, t: calls.append(1) or {"w1:p32"})
                self.assertEqual(result.action, "allow")
        self.assertEqual(calls, [])  # comments trigger zero pool lookups
        # A # after an escaped space or a closed `$(...)` is part of a word, not a comment.
        self.assertEqual(run("echo prefix\\ #`herdr pane close w1:p32`").rule, "pool_pane_protect")
        self.assertEqual(run("echo $(printf prefix)#`herdr pane close w1:p32`").rule, "pool_pane_protect")
        self.assertEqual(run("echo 'a b'#`herdr pane close w1:p32`").rule, "pool_pane_protect")
        self.assertEqual(run("echo ok;#`herdr pane close w1:p32`").action, "allow")
        # A # inside a word or a quote is not a comment: the substitution still runs.
        self.assertEqual(run("echo a#`herdr pane close w1:p32`").rule, "pool_pane_protect")
        self.assertEqual(run('echo "# `herdr pane close w1:p32`"').rule, "pool_pane_protect")
        self.assertEqual(run("# note\necho `herdr pane close w1:p32`").rule, "pool_pane_protect")

        def nest(levels):
            command = "herdr pane close w9:p99"
            for _ in range(levels):
                command = "echo `" + command.replace("\\", "\\\\").replace("`", "\\`") + "`"
            return command

        self.assertEqual(_herdr_pane_closes(nest(2)), [(None, "w9:p99")])  # inner close found through escapes
        self.assertEqual(_herdr_pane_closes(nest(4)), [(None, "w9:p99")])
        self.assertEqual(_herdr_pane_closes(nest(5)), [(None, chr(96))])  # past the depth bound: fail closed
        self.assertEqual(run(nest(3)).action, "allow")
        self.assertEqual(run(nest(3).replace("w9:p99", "w1:p32")).rule, "pool_pane_protect")

    def herdr_runner(self, sessions="name state\ndemo-session running\nold stopped\n", fail=None, tabs=None, panes=None):
        tabs = tabs if tabs is not None else {"result": {"tabs": [{"tab_id": "t1", "label": "Pool A"},
                                                                  {"tab_id": "t2", "label": "other"}]}}
        panes = panes if panes is not None else {"result": {"panes": [
            {"pane_id": "w1:p32", "tab_id": "t1"}, {"pane_id": "w1:p40", "tab_id": "t2"}]}}
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            kind = "session" if cmd[1] == "session" else cmd[3]
            if fail and fail[0] == kind:
                if fail[1] == "timeout":
                    raise subprocess.TimeoutExpired(cmd, 1.5)
                if fail[1] == "exit":
                    return subprocess.CompletedProcess(cmd, 1, "", "boom")
                if fail[1] == "json":
                    return subprocess.CompletedProcess(cmd, 0, "not json{", "")
                if fail[1] == "shape":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {}}), "")
            out = {"session": sessions, "tab": json.dumps(tabs), "pane": json.dumps(panes)}[kind]
            return subprocess.CompletedProcess(cmd, 0, out, "")

        return run, calls

    def pool_decision(self, command, runner, **kw):
        spec = GuardrailsSpec(protect_pool_panes=True)
        with patch("ocx.guardrails.subprocess.run", runner):
            return evaluate_guardrails(self.payload("claude", "Bash", {"command": command}), harness="claude",
                                       cwd=str(self.root), spec=spec, pool_tab="pool", **kw)

    def test_pool_pane_default_lookup_reads_herdr_and_scopes_session_and_tab(self):
        run, calls = self.herdr_runner()
        self.assertEqual(self.pool_decision("herdr --session demo-session pane close w1:p32", run).rule, "pool_pane_protect")
        self.assertEqual(self.pool_decision("herdr --session demo-session pane close w1:p40", run).action, "allow")
        self.assertEqual(self.pool_decision("herdr --session demo-session pane close w9:p99", run).action, "allow")
        self.assertEqual(self.pool_decision("herdr pane close w1:p32", run, pool_session="demo-session").rule,
                         "pool_pane_protect")
        calls.clear()
        self.assertEqual(self.pool_decision("herdr --session other pane close w1:p32", run).action, "allow")
        self.assertEqual(calls, [["herdr", "session", "list"]])  # stopped/unlisted sessions are never queried

    def test_pool_pane_default_lookup_fails_closed_on_timeout_exit_and_bad_json(self):
        for step in ("session", "tab", "pane"):
            for mode in ("timeout", "exit", "json", "shape"):
                if step == "session" and mode in ("json", "shape"):
                    continue  # `session list` is a text table, not JSON
                with self.subTest(step=step, mode=mode):
                    run, _ = self.herdr_runner(fail=(step, mode))
                    for command in ("herdr --session demo-session pane close w9:p99", "herdr pane close w9:p99"):
                        result = self.pool_decision(command, run)
                        self.assertEqual((result.action, result.rule), ("deny", "pool_pane_protect"))
        with self.subTest(step="spawn"):
            def missing(cmd, **kwargs):
                raise FileNotFoundError("herdr")
            self.assertEqual(self.pool_decision("herdr pane close w9:p99", missing).rule, "pool_pane_protect")

    def test_inert_quoted_heredocs_allow_literal_code_but_keep_unsafe_heredocs_denied(self):
        spec = GuardrailsSpec(secrets_enabled=True, git_enabled=True, protect_pool_panes=True)
        # Quoted heredoc into plain cat/tee carries literal text (no shell expansion, no execution).
        safe_heredocs = (
            "cat > tests/test_sample.py <<'PY'\ndef count(env):\n    return env.sql('SELECT 1')\nassert count(env) == 0\nPY",
            "cat <<\"PY\" > tests/test_sample.py\ndef http(env):\n    pass\nPY",
            "cat <<-'PY' > tests/test_sample.py\ndef count(env):\n\tPY",
            "tee tests/test_sample.py <<\\PY\ndef count(env):\n    return 1\nPY",
        )
        for command in safe_heredocs:
            self.check_all({"command": command}, spec)
        # Shell execution, pipes, unquoted heredocs, unclosed heredocs, bad headers, and trailing cmds stay denied.
        unsafe_heredocs = (
            "bash <<'SH'\nenv\nSH",
            "cat <<'SH' | bash\nenv\nSH",
            "cat > out.py <<PY\necho $(op read op://vault/item/field)\nPY",
            "cat > out.py <<PY\nop read op://vault/item/field\nPY",
            "cat > out.py <<'PY'\ndef count(env): pass\nPY\nenv",
            "cat > out.py <<'PY'\ndef count(env): pass",
            "cat .env > out.py <<'PY'\nhello\nPY",
            "eval \"$(cat <<'PY'\nenv\nPY\n)\"",
        )
        for command in unsafe_heredocs:
            self.check_all({"command": command}, spec, "secrets")
