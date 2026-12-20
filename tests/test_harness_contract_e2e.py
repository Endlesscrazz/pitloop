"""Producer-shaped hook payloads exercised through real CLI subprocesses."""
from dataclasses import FrozenInstanceError
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
import warnings

from ocx import guardrails, harness_sync, shunt, universal_setup
from ocx.harness_contract import (HARNESS_CONTRACTS, harness_capability_matrix, normalize_tool_call,
                                  required_shell_tools_map, required_write_tools_map, unified_pre_tool_matcher)
from ocx.universal_hook import detect_harness_from_payload
from tests.test_guardrails_profile_separation import PARITY_RULES_TOML


FIXTURES = Path(__file__).parent / "fixtures" / "harness_payloads"
SOURCE = Path(__file__).resolve().parents[1] / "src"


class HarnessContractE2E(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.secret = self.repo / ".env"
        self.secret.write_text("FIXTURE_TOKEN=synthetic-value\n")
        self.benign = self.repo / "notes.txt"
        self.benign.write_text("ordinary text\n")
        self.config = self.home / ".config" / "ocx" / "config.json"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(json.dumps({"guardrails": {"secrets_enabled": True, "git_enabled": True,
                                                          "subagent_tier_enabled": True}}))
        # The subagent tier reads its rules from the profile file beside config.json.
        (self.config.parent / "guardrail_rules.toml").write_text(PARITY_RULES_TOML, encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("PITLOOP_", "OCX_", "CLAUDE_", "HERDR_"))}
        self.env.update(HOME=str(self.home), PYTHONPATH=str(SOURCE),
            XDG_CONFIG_HOME=str(self.home / ".config"), XDG_DATA_HOME=str(self.home / ".local/share"),
            OCX_DB_PATH=str(self.root / "ocx.db"), OCX_STATE_PATH=str(self.root / "state.json"),
            OCX_DIAGNOSTICS_PATH=str(self.root / "diag.jsonl"), OCX_MODELS_PATH=str(self.root / "models.toml"))

    def fixture(self, harness):
        return json.loads((FIXTURES / f"{harness}_pre_tool.json").read_text().replace("{root}", str(self.repo)))

    def cli(self, payload, harness="auto"):
        result = subprocess.run([sys.executable, "-m", "pitloop.cli", "hook", "--event", "pre-tool",
                                 "--harness", harness], input=json.dumps(payload), capture_output=True,
                                text=True, cwd=self.repo, env=self.env, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout or "{}")

    def code(self, body, shape="raw"):
        payload = self.fixture("codex")
        payload["input"] = body if shape == "raw" else {shape: body}
        return payload

    def test_agy_secret_read_aliases_and_benign_controls(self):
        for name in ("view_file", "read_file"):
            for key in ("AbsolutePath", "Path"):
                for path, action in ((self.secret, "deny"), (self.benign, "allow")):
                    with self.subTest(name=name, key=key, path=path.name):
                        payload = self.fixture("agy")
                        payload["toolCall"] = {"name": name, "args": {key: str(path)}}
                        self.assertEqual(self.cli(payload)["decision"], action)

    def test_claude_secret_read_and_bounded_read_still_denied(self):
        payload = self.fixture("claude")
        for bounds in ({}, {"offset": 1, "limit": 1}):
            payload["tool_input"].update(bounds)
            self.assertEqual(self.cli(payload)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_codex_wrapped_git_and_secret_commands(self):
        for body in ('await tools.exec_command({cmd: "git reset --hard"})',
                     'await tools.exec_command({cmd: "cat .env"})'):
            for shape in ("raw", "input", "code"):
                with self.subTest(body=body, shape=shape):
                    self.assertEqual(self.cli(self.code(body, shape), "codex")["decision"], "block")
        self.assertEqual(self.cli(self.code('await tools.exec_command({cmd: "ls"})'), "codex"), {})
        self.assertEqual(self.cli(self.code('await tools.exec_command({cmd: "ls"})')), {})

    def test_codex_hook_shaped_execution_payload(self):
        payload = self.fixture("codex_hook")
        self.assertEqual(self.cli(payload)["decision"], "block")
        for command, action in (("cat .env", "block"), ("ls", "allow")):
            payload["tool_input"] = 'await tools.exec_command({cmd: ' + json.dumps(command) + '})'
            self.assertEqual(self.cli(payload).get("decision", "allow"), action)

    def test_malformed_tool_names_are_safe_and_keep_lifecycle_routing(self):
        for key in ("tool_name", "name"):
            for name in (None, 7, ["exec"], {"name": "exec"}):
                payload = {key: name, "input": "ls"}
                with self.subTest(key=key, name=name):
                    self.assertEqual(detect_harness_from_payload(payload), "claude")
                    self.assertEqual(normalize_tool_call(payload).kind, "other")
                    self.assertEqual(self.cli(payload), {})
        self.assertEqual(detect_harness_from_payload({"name": "functions.exec"}), "codex")
        self.assertEqual(normalize_tool_call({"name": "functions.exec"}).harness, "codex")

    def test_js_escapes_do_not_emit_syntax_warnings(self):
        with warnings.catch_warnings(record=True) as recorded:
            warnings.simplefilter("always", SyntaxWarning)
            op = normalize_tool_call(self.code(r"const expression = '\d';"))
        self.assertIn(r"\d", op.nested_commands)
        self.assertEqual([w for w in recorded if issubclass(w.category, SyntaxWarning)], [])

    def test_codex_raw_body_scan_and_patch_targets(self):
        for body in ('git reset --hard', 'git push --force', 'git push -f origin main',
                     'git clean -fd', 'git checkout -- tracked.txt',
                     'console.log(process.env.API_TOKEN)',
                     'console.log(process.env["API_TOKEN"])',
                     'console.log(`${API_TOKEN}`)',
                     'await tools.apply_patch("*** Begin Patch\\n*** Add File: .env\\n+x\\n*** End Patch")'):
            with self.subTest(body=body):
                self.assertEqual(self.cli(self.code(body), "codex")["decision"], "block")

    def test_wrapped_role_boundaries_and_pool_pane_closes(self):
        cfg = json.loads(self.config.read_text())
        cfg["guardrails"].update(protect_pool_panes=True, role_boundaries={
            "enabled": True, "workspace_root": str(self.root), "projects_dir": "."})
        self.config.write_text(json.dumps(cfg))
        for target, action in ((self.root / "other" / "file.py", "block"),
                               (self.repo / "file.py", "allow")):
            patch = "*** Begin Patch\n*** Add File: " + str(target) + "\n+x\n*** End Patch"
            for body in ('await tools.apply_patch(' + json.dumps(patch) + ')',
                         'await tools.apply_patch({"file_path": ' + json.dumps(str(target)) + '})'):
                response = self.cli(self.code(body), "codex")
                self.assertEqual(response.get("decision", "allow"), action)
        response = self.cli(self.code('await tools.exec_command({cmd: "herdr pane close --current"})'), "codex")
        self.assertEqual(response["decision"], "block")
        self.assertEqual(self.cli(self.code('await tools.exec_command({cmd: "ls"})'), "codex"), {})

    def test_wrapped_policies_remain_opt_in(self):
        self.config.write_text("{}")
        for body in ('await tools.exec_command({cmd: "git reset --hard"})',
                     'await tools.exec_command({cmd: "cat .env"})',
                     'await tools.exec_command({cmd: "herdr pane close --current"})'):
            self.assertEqual(self.cli(self.code(body), "codex"), {})

    def test_config_errors_deny_security_operations_but_allow_repair_reads(self):
        for invalid in ('{broken', '{"guardrails": "invalid"}'):
            self.config.write_text(invalid)
            for payload in (self.fixture("claude"),
                            {"tool_name": "Bash", "tool_input": {"command": "git reset --hard"}},
                            {"tool_name": "Write", "tool_input": {"file_path": str(self.benign)}},
                            {"tool_name": "Agent", "tool_input": {"subagent_type": "Explore"}},
                            {"tool_name": "SendMessage", "tool_input": {"message": "hello"}}):
                with self.subTest(invalid=invalid, tool=payload["tool_name"]):
                    response = self.cli(payload)
                    self.assertEqual(response["hookSpecificOutput"]["permissionDecision"], "deny")
                    self.assertIn("[pitloop:config_error]", response["reason"])
            self.assertEqual(self.cli({"tool_name": "Read", "tool_input": {"file_path": str(self.config)}}), {})
        diagnostics = [json.loads(line) for line in (self.root / "diag.jsonl").read_text().splitlines()]
        self.assertTrue(any(row["kind"] == "hook_config_error" for row in diagnostics))

    def test_missing_config_keeps_default_behavior(self):
        self.config.unlink()
        self.assertEqual(self.cli({"tool_name": "Bash", "tool_input": {"command": "git reset --hard"}}), {})

    def test_unreadable_config_denies_execution(self):
        self.config.unlink()
        self.config.mkdir()
        response = self.cli(self.code('await tools.exec_command({cmd: "ls"})'), "codex")
        self.assertEqual(response["decision"], "block")
        self.assertIn("Pitloop config error", response["reason"])

    def test_models_config_error_names_the_failing_source(self):
        models = Path(self.env["OCX_MODELS_PATH"])
        models.write_text("[broken")
        response = self.cli(self.code('await tools.exec_command({cmd: "ls"})'))
        self.assertEqual(response["decision"], "block")
        self.assertIn("Fix the broken Pitloop config file first:", response["reason"])
        self.assertIn(str(models), response["reason"])
        self.assertNotIn("Fix config.json first", response["reason"])

    def test_config_errors_use_each_vendor_denial_schema(self):
        self.config.write_text("{")
        self.assertEqual(self.cli(self.fixture("agy"))["decision"], "deny")
        self.assertEqual(self.cli(self.code('await tools.exec_command({cmd: "ls"})'), "codex")["decision"], "block")
        payload = self.fixture("agy")
        payload["toolCall"]["args"] = {"AbsolutePath": str(self.config)}
        self.assertEqual(self.cli(payload)["decision"], "allow")

    def test_claude_subagent_escape_and_case_parity(self):
        for name in ("Agent", "Task"):
            for atype in ("Explore", "explore", "General-Purpose"):
                for model, prompt, action in (("opus", "OPUS-REASON: deep trace", "allow"),
                                               ("", "", "deny"), ("haiku", "", "allow")):
                    payload = {"tool_name": name, "tool_input": {"subagent_type": atype,
                               "model": model, "prompt": prompt}}
                    with self.subTest(name=name, atype=atype, model=model):
                        response = self.cli(payload)
                        self.assertEqual(response.get("hookSpecificOutput", {}).get("permissionDecision", "allow"), action)

    def test_agy_subagent_self_inherit_escape(self):
        payload = self.fixture("agy")
        payload["toolCall"] = {"name": "invoke_subagent", "args": {"TypeName": "self", "Model": "inherit"}}
        self.assertEqual(self.cli(payload)["decision"], "deny")
        payload["toolCall"]["args"]["Prompt"] = "FRONTIER-REASON: deep trace"
        self.assertEqual(self.cli(payload)["decision"], "allow")

    def doctor(self):
        result = subprocess.run([sys.executable, "-c",
            'import json; from ocx.doctor import run_harness_doctor; '
            'print(json.dumps(run_harness_doctor(harnesses=("codex",))))'],
            capture_output=True, text=True, cwd=self.repo, env=self.env, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_doctor_detects_both_codex_execution_tools_and_reports_capabilities(self):
        hooks = self.home / ".codex" / "hooks.json"
        hooks.parent.mkdir()
        command = shlex.join([sys.executable, "-m", "pitloop.cli", "hook", "--event", "pre-tool", "--harness", "codex"])
        names = HARNESS_CONTRACTS["codex"].unified_pre_tool_tools
        for missing in ("exec", "exec_command", None):
            hooks.write_text(json.dumps({"hooks": {
                "PreToolUse": [{"matcher": "|".join(n for n in names if n != missing),
                                "hooks": [{"type": "command", "command": command}]}],
                "Stop": [{"hooks": [{"type": "command", "command": shlex.join([sys.executable, "-c", "pass"])}]}]}}))
            report = self.doctor()
            self.assertEqual(report["harnesses"]["codex"]["hooks_ok"], missing is None)
            self.assertEqual(report["harnesses"]["codex"]["missing_shell_tools"], [missing] if missing else [])
            matrix = report["capability_matrix"]
            self.assertIn("SubagentStart", matrix["claude"]["supported_events"])
            self.assertIn("SubagentStart", matrix["codex"]["unsupported_events"])
            self.assertIn("BeforeTool", matrix["gemini"]["supported_events"])

    def test_contract_consumer_invariants(self):
        for name, contract in HARNESS_CONTRACTS.items():
            self.assertEqual(harness_sync.REQUIRED_SHELL_TOOLS[name], contract.required_shell_tools)
            self.assertEqual(harness_sync.REQUIRED_WRITE_TOOLS[name], contract.required_write_tools)
            if name in universal_setup._UNIFIED_MATCHERS:
                self.assertEqual(universal_setup._UNIFIED_MATCHERS[name], "|".join(contract.unified_pre_tool_tools))
            self.assertEqual(unified_pre_tool_matcher(name), "|".join(contract.unified_pre_tool_tools))
        self.assertEqual(required_shell_tools_map(), harness_sync.REQUIRED_SHELL_TOOLS)
        self.assertEqual(required_write_tools_map(), harness_sync.REQUIRED_WRITE_TOOLS)
        self.assertIs(guardrails.normalize_tool_call, normalize_tool_call)
        self.assertIs(shunt.normalize_tool_call, normalize_tool_call)
        self.assertIs(guardrails.unified_pre_tool_matcher, unified_pre_tool_matcher)
        self.assertEqual(set(harness_capability_matrix()), set(HARNESS_CONTRACTS))
        with self.assertRaises(FrozenInstanceError):
            HARNESS_CONTRACTS["codex"].name = "changed"

    def test_normalization_extracts_all_paths_and_wrapped_commands(self):
        args = {"AbsolutePath": "a", "Path": "b", "file_path": "c", "path": "d",
                "target_file": "e", "TargetFile": "f", "edits": [{"path": "g"}],
                "files": [{"AbsolutePath": "h"}], "replacements": [{"TargetFile": "i"}]}
        op = normalize_tool_call({"tool_name": "MultiEdit", "tool_input": json.dumps(args)}, harness="claude")
        self.assertEqual(op.paths, tuple("abcdefghi"))
        patch = "*** Begin Patch\n*** Update File: one\n*** Move to: two\n*** Delete File: three\n*** Add File: four\n*** End Patch"
        op = normalize_tool_call(self.code('await tools.exec_command({cmd: "ls"}); await tools.apply_patch(' + json.dumps(patch) + ')'))
        self.assertEqual(op.kind, "code_exec")
        self.assertIn("ls", op.nested_commands)
        self.assertTrue({"one", "two", "three", "four"}.issubset(op.nested_paths))
