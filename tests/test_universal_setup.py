"""Hermetic installation, migration, and public CLI integration checks."""

import copy
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from ocx import cli, harness_hooks
from ocx.universal_setup import setup_harnesses


class UniversalSetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="universal-setup-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.harnesses = ("claude", "agy", "codex")
        self.bin = "/opt/pit loop/pitloop"
        self.toml = '# keep comment\nmodel = "demo"\n\n[projects."/tmp/demo"]\ntrust_level = "trusted"\n'
        self.documents = {
            ".claude/settings.json": {"permissions": {"allow": ["Read"]}, "hooks": {
                "Stop": [{"matcher": "", "hooks": [
                    {"type": "command", "command": "guard stop"},
                    {"type": "command", "command": "pitloop rollover handle --harness claude --event stop"}]}],
                "PreToolUse": [{"matcher": "Read", "hooks": [
                    {"type": "command", "command": "guard read"}]}]}},
            ".gemini/config/hooks.json": {"guardrails": {"enabled": True, "Stop": []},
                                           "pitloop-rollover": {"enabled": True}},
            ".codex/hooks.json": {"hooks": {"Stop": [
                {"matcher": "", "hooks": [{"type": "command", "command": "guard stop"}]},
                {"matcher": "", "hooks": [{"type": "command", "command": "pitloop hook --event stop || true"}]}]}},
            ".claude.json": {"theme": "dark", "mcpServers": {"other": {"command": "other"}}},
            ".gemini/config/mcp_config.json": {"mcpServers": {"other": {"command": "other"}}},
        }

    def setup(self, **options):
        return setup_harnesses(home_dir=self.home, harnesses=self.harnesses,
                               pitloop_bin=self.bin, **options)

    def seed(self):
        for name, document in self.documents.items():
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(document))
        (self.home / ".codex/config.toml").write_text(self.toml)

    def read(self, name):
        return json.loads((self.home / name).read_text())

    def test_dry_run_writes_nothing_and_missing_uninstall_is_noop(self):
        result = self.setup()
        self.assertEqual(len(result["actions"]), 6)
        self.assertTrue(all(a["changed"] and not a["applied"] for a in result["actions"]))
        self.assertEqual(list(self.home.iterdir()), [])
        result = self.setup(apply=True, uninstall=True)
        self.assertFalse(any(a["changed"] for a in result["actions"]))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_install_backup_migrate_reapply_and_uninstall(self):
        self.seed()
        originals = {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        result = self.setup(apply=True, exclude_paths=["/tmp/excluded space"], min_lines=450)
        for action in result["actions"]:
            self.assertTrue(action["applied"])
            self.assertEqual(Path(action["backup_path"]).read_bytes(), originals[Path(action["path"])])
        agy = self.read(".gemini/config/hooks.json")
        self.assertNotIn("pitloop-rollover", agy)
        self.assertEqual(agy["guardrails"], self.documents[".gemini/config/hooks.json"]["guardrails"])
        for harness, path, events in (
            ("claude", ".claude/settings.json", {"PreToolUse", "Stop", "SessionStart", "SubagentStart", "SubagentStop", "UserPromptSubmit", "SessionEnd", "Notification"}),
            ("agy", ".gemini/config/hooks.json", {"PreToolUse", "Stop", "SessionStart", "PreInvocation"}),
            ("codex", ".codex/hooks.json", {"PreToolUse", "Stop", "SessionStart"}),
        ):
            hooks = self.read(path)["pitloop" if harness == "agy" else "hooks"]
            self.assertEqual(set(hooks) - {"enabled"}, events)
            for event in events:
                entries = hooks[event]
                is_flat_agy = harness == "agy" and event != "PreToolUse"
                commands = entries if is_flat_agy else [c for e in entries for c in e["hooks"]]
                if harness == "agy" and event == "PreToolUse":
                    self.assertIn("invoke_subagent", entries[0]["matcher"])
                    self.assertIsInstance(entries[0]["hooks"], list)
                owned = [c["command"] for c in commands if " hook --event " in c["command"]]
                self.assertEqual(len(owned), 1)
                tokens = shlex.split(owned[0])
                self.assertEqual(tokens[0], self.bin)
                self.assertEqual(tokens[tokens.index("--harness") + 1], harness)
                self.assertEqual(tokens[-4:], ["--exclude-path", "/tmp/excluded space", "||", "true"])
                if event == "PreToolUse":
                    self.assertIn("450", tokens)
            if harness != "agy":
                self.assertIn("guard stop", json.dumps(hooks))
        for path in (".claude.json", ".gemini/config/mcp_config.json"):
            servers = self.read(path)["mcpServers"]
            self.assertEqual(servers["pitloop"], {"type": "stdio", "command": self.bin, "args": ["mcp"]})
            self.assertEqual(servers["other"], {"command": "other"})
        raw = (self.home / ".codex/config.toml").read_text()
        self.assertTrue(raw.startswith(self.toml))
        table = tomllib.loads(raw)["mcp_servers"]["pitloop"]
        self.assertEqual(table, {"command": self.bin, "args": ["mcp"], "startup_timeout_sec": 20, "tool_timeout_sec": 120})
        installed = {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        again = self.setup(apply=True, exclude_paths=["/tmp/excluded space"], min_lines=450)
        self.assertFalse(any(a["changed"] for a in again["actions"]))
        self.assertEqual(installed, {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()})
        self.setup(apply=True, uninstall=True)
        expected = copy.deepcopy(self.documents)
        expected[".claude/settings.json"]["hooks"]["Stop"][0]["hooks"].pop()
        expected[".codex/hooks.json"]["hooks"]["Stop"].pop()
        expected[".gemini/config/hooks.json"].pop("pitloop-rollover")
        for name, document in expected.items():
            self.assertEqual(self.read(name), document)
        self.assertEqual((self.home / ".codex/config.toml").read_text(), self.toml)
        self.assertFalse(any(a["changed"] for a in self.setup(apply=True, uninstall=True)["actions"]))

    def test_canonical_matcher_repair_preserves_extra_coverage(self):
        from ocx.universal_setup import _UNIFIED_MATCHERS

        self.setup(apply=True)
        path = self.home / ".codex/hooks.json"
        doc = json.loads(path.read_text())
        doc["hooks"]["PreToolUse"][0]["matcher"] = "custom_tool|Bash"
        path.write_text(json.dumps(doc))
        self.setup(apply=True)
        repaired = json.loads(path.read_text())
        self.assertEqual(repaired["hooks"]["PreToolUse"][0]["matcher"],
                         _UNIFIED_MATCHERS["codex"] + "|custom_tool")
        self.assertFalse(any(action["changed"] for action in self.setup()["actions"]))

    def test_exclude_rewrite_preserves_explicit_harness(self):
        self.setup(apply=True, exclude_paths=["/tmp/old"])
        harness_hooks.install_harness_hooks(
            home_dir=self.home, pitloop_bin=self.bin, harnesses=self.harnesses,
            apply=True, exclude_paths=["/tmp/new space"])
        for harness, path in (("claude", ".claude/settings.json"), ("codex", ".codex/hooks.json"),
                              ("agy", ".gemini/config/hooks.json")):
            hooks = self.read(path)["pitloop" if harness == "agy" else "hooks"]
            entries = hooks["Stop"]
            commands = entries if harness == "agy" else [h for e in entries for h in e["hooks"]]
            owned = [h["command"] for h in commands if harness_hooks._managed_command(h.get("command"), self.bin)]
            self.assertEqual(len(owned), 1)
            words = shlex.split(owned[0])
            self.assertEqual(words[words.index("--harness") + 1], harness)
            self.assertEqual(words[words.index("--exclude-path") + 1], "/tmp/new space")
            self.assertNotIn("/tmp/old", words)

    def test_rollover_reconciles_mixed_duplicate_handlers_and_preserves_unified_on_uninstall(self):
        self.setup(apply=True)
        for harness, path in (("claude", ".claude/settings.json"), ("codex", ".codex/hooks.json")):
            document = self.read(path)
            document["hooks"]["Stop"][0:0] = [
                {"matcher": "", "hooks": [{"command": "guard stop"},
                    {"command": "ocx2 rollover handle --event stop"}]},
                {"matcher": "", "hooks": [{"command": "ocx hook --event stop || true"}]}]
            (self.home / path).write_text(json.dumps(document))
        harness_hooks.install_harness_hooks(home_dir=self.home, pitloop_bin=self.bin,
            harnesses=self.harnesses, apply=True, exclude_paths=["/tmp/excluded space"])
        for harness, path in (("claude", ".claude/settings.json"), ("codex", ".codex/hooks.json")):
            hooks = self.read(path)["hooks"]
            commands = [h["command"] for e in hooks["Stop"] for h in e["hooks"]]
            owned = [c for c in commands if harness_hooks._managed_command(c, self.bin)]
            self.assertEqual(len(owned), 1)
            self.assertIn("hook --event stop", owned[0])
            self.assertIn("/tmp/excluded space", owned[0])
            self.assertIn("guard stop", commands)
        harness_hooks.install_harness_hooks(home_dir=self.home, pitloop_bin=self.bin,
            harnesses=self.harnesses, apply=True, uninstall=True)
        for harness, path in (("claude", ".claude/settings.json"), ("codex", ".codex/hooks.json"),
                              ("agy", ".gemini/config/hooks.json")):
            hooks = self.read(path)["pitloop" if harness == "agy" else "hooks"]
            self.assertIn("hook --event stop", json.dumps(hooks["Stop"]))
        for binary in ("pitloop", "ocx2", "ocx", self.bin):
            self.assertTrue(harness_hooks._is_pitloop_hook_entry(
                {"command": shlex.join([binary, "hook", "--event", "stop"])}, self.bin))
            self.assertTrue(harness_hooks._is_pitloop_hook_entry(
                {"command": shlex.join([binary, "hook", "--event", "stop", "--harness", "codex"])}, self.bin))
        self.assertFalse(harness_hooks._is_pitloop_hook_entry({"command": "echo 'pitloop rollover handle'"}))

    def test_component_selection_and_autodetection(self):
        result = setup_harnesses(home_dir=self.home, which_fn=lambda h: "/bin/agy" if h == "agy" else None,
                                 with_hooks=False, apply=True)
        self.assertEqual(result["harnesses"], ["agy"])
        self.assertEqual(len(result["actions"]), 1)
        self.assertFalse((self.home / ".gemini/config/hooks.json").exists())
        self.assertEqual(len(self.setup(with_mcp=False)["actions"]), 3)
        self.assertEqual(self.setup(with_hooks=False, with_mcp=False)["actions"], [])
        with self.assertRaises(ValueError):
            setup_harnesses(home_dir=self.home, harnesses=["unknown"], apply=True)

    def test_invalid_config_does_not_partially_apply(self):
        target = self.home / ".codex/config.toml"
        target.parent.mkdir()
        target.write_text('[mcp_servers.pitloop]\ncommand = "custom"\n')
        with self.assertRaisesRegex(ValueError, "Unmanaged"):
            self.setup(apply=True)
        target.write_text('mcp_servers = {pitloop = {command = "custom"}}\n')
        with self.assertRaisesRegex(ValueError, "Unmanaged"):
            self.setup(apply=True)
        self.assertEqual(list(self.home.rglob("*")), [target.parent, target])
        target.write_text("# managed-by:pitloop-mcp:start\n")
        with self.assertRaisesRegex(ValueError, "fence"):
            self.setup(apply=True)
        target.unlink()
        (self.home / ".claude.json").write_text("[]")
        with self.assertRaisesRegex(ValueError, "JSON object"):
            self.setup(apply=True)
        self.assertFalse((self.home / ".claude/settings.json").exists())

    def test_preserves_non_pitloop_hook_commands(self):
        target = self.home / ".codex/hooks.json"
        target.parent.mkdir()
        hooks = {"hooks": {"Stop": [{"command": "echo 'pitloop hook --event stop'"},
                                     {"command": "other rollover handle"}]}}
        target.write_text(json.dumps(hooks))
        self.setup(apply=True)
        self.setup(apply=True, uninstall=True)
        self.assertEqual(self.read(".codex/hooks.json"), hooks)

    def test_codex_preserves_original_bytes_without_final_newline(self):
        target = self.home / ".codex/config.toml"
        target.parent.mkdir()
        for original in ("", "# comment", self.toml + "\n\n", self.toml.replace("\n", "\r\n")):
            with self.subTest(original=original):
                target.write_bytes(original.encode())
                self.setup(apply=True)
                self.assertFalse(any(a["changed"] for a in self.setup(apply=True)["actions"]))
                self.setup(apply=True, uninstall=True)
                self.assertEqual(target.read_bytes(), original.encode())

    def test_preserves_0600_mode_and_symlinks(self):
        self.seed()
        secret_cfg = self.home / ".claude.json"
        os.chmod(secret_cfg, 0o600)
        managed_src = self.home / "dotfiles-codex-config.toml"
        managed_src.write_text(self.toml, encoding="utf-8")
        os.chmod(managed_src, 0o600)
        codex_cfg = self.home / ".codex/config.toml"
        codex_cfg.unlink()
        codex_cfg.symlink_to(managed_src)

        self.setup(apply=True)
        self.assertEqual(stat.S_IMODE(os.stat(secret_cfg).st_mode), 0o600)
        self.assertTrue(codex_cfg.is_symlink())
        self.assertEqual(os.path.realpath(codex_cfg), str(managed_src.resolve()))
        self.assertEqual(stat.S_IMODE(os.stat(managed_src).st_mode), 0o600)
        self.assertIn("[mcp_servers.pitloop]", managed_src.read_text(encoding="utf-8"))

        self.setup(apply=True, uninstall=True)
        self.assertTrue(codex_cfg.is_symlink())
        self.assertEqual(stat.S_IMODE(os.stat(secret_cfg).st_mode), 0o600)
        self.assertEqual(managed_src.read_text(encoding="utf-8"), self.toml)


class UniversalCliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="unified-cli-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("OCX_", "PITLOOP_", "CLAUDE_"))}
        self.env.update(HOME=str(self.home), PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
                        XDG_CONFIG_HOME=str(self.home / "cfg"), XDG_DATA_HOME=str(self.home / "data"))
        self.prefix = [sys.executable, "-m", "pitloop", "--db", str(self.home / "db.sqlite"),
                       "--state-out", str(self.home / "state.json")]

    def run_cli(self, args, stdin=""):
        result = subprocess.run(self.prefix + args, input=stdin, capture_output=True, text=True,
                                env=self.env, cwd=self.home, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_hook_native_untargeted_targeted_excluded_and_garbage(self):
        large = self.home / "large.txt"
        large.write_text("line\n" * 401)
        payload = {"workspacePaths": [str(self.home)], "toolCall": {"name": "read_file", "args": {"Path": str(large)}}}
        args = ["hook", "--event", "pre-tool"]
        self.assertEqual(json.loads(self.run_cli(args, json.dumps(payload)))["decision"], "deny")
        payload["toolCall"]["args"]["StartLine"] = 1
        allow = {"decision": "allow"}  # Agy PreToolUse requires an explicit decision
        self.assertEqual(json.loads(self.run_cli(args, json.dumps(payload))), allow)
        del payload["toolCall"]["args"]["StartLine"]
        self.assertEqual(json.loads(self.run_cli(args + ["--exclude-path", str(self.home)], json.dumps(payload))), allow)
        for raw in ("garbage", "[]", "null", ""):
            self.assertEqual(self.run_cli(args, raw), "")
            self.assertEqual(json.loads(self.run_cli(args + ["--harness", "agy"], raw)), allow)
        self.assertFalse((self.home / "db.sqlite").exists())

    def test_hook_runtime_error_is_fail_open(self):
        args = cli._parser().parse_args(["hook", "--event", "pre-tool", "--harness", "agy"])
        with patch("ocx.universal_hook.handle_universal_hook", side_effect=RuntimeError("broken")), \
                patch("ocx.cli._read_rollover_stdin", return_value={}), patch("builtins.print") as emit:
            self.assertEqual(cli._hook(args), 0)
            emit.assert_called_once_with('{"decision": "allow"}')

    def test_mcp_initialize_and_tools_list(self):
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
        output = self.run_cli(["mcp"], "".join(json.dumps(r) + "\n" for r in requests))
        responses = [json.loads(line) for line in output.splitlines()]
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "pitloop")
        self.assertEqual({t["name"] for t in responses[1]["result"]["tools"]},
                         {"pitloop_delegate", "pitloop_dispatch", "pitloop_gate", "pitloop_status",
                          # 16-C P4c: background delegation jobs and the planner pull inbox.
                          "pitloop_delegate_status", "pitloop_delegate_cancel", "pitloop_delegate_reconcile",
                          "pitloop_planner_delivery"})

    def test_mcp_forwards_paths(self):
        with patch("ocx.mcp_server.isolate_stdio") as streams, patch("ocx.mcp_server.PitloopMcpServer") as server:
            streams.return_value = (unittest.mock.MagicMock(), unittest.mock.MagicMock())
            cli.main(["mcp", "--db", str(self.home / "custom.db"), "--state-out", str(self.home / "custom.json")])
            server.assert_called_once_with(db_path=self.home / "custom.db", state_path=self.home / "custom.json")

    def test_init_unified_flag_reaches_setup(self):
        args = ["init", "--home", str(self.home), "--harnesses", "claude", "--unified", "--apply", "--no-mcp",
                "--json", "--models-path", str(self.home / "models.toml"),
                "--config-path", str(self.home / "config.json")]
        self.run_cli(args)
        hooks = json.loads((self.home / ".claude/settings.json").read_text())["hooks"]
        self.assertIn("SessionEnd", hooks)
        self.assertIn("Notification", hooks)
        self.assertIn("UserPromptSubmit", hooks)
        self.assertIn("hook --event user-prompt-submit", hooks["UserPromptSubmit"][0]["hooks"][0]["command"])
        self.assertIn("MultiEdit", hooks["PreToolUse"][0]["matcher"])
        plain = self.home / "plain"
        plain.mkdir()
        self.run_cli(["init", "--home", str(plain), "--harnesses", "claude", "--apply", "--no-mcp", "--json",
                      "--models-path", str(plain / "m.toml"), "--config-path", str(plain / "c.json")])
        self.assertIn("SessionEnd", json.loads((plain / ".claude/settings.json").read_text())["hooks"])

    def test_init_dry_run_apply_and_uninstall(self):
        args = ["init", "--home", str(self.home), "--harnesses", "claude,agy,codex", "--json",
                "--models-path", str(self.home / "models.toml"), "--config-path", str(self.home / "config.json")]
        result = json.loads(self.run_cli(args))
        self.assertTrue(result["setup"]["dry_run"])
        self.assertEqual(list(self.home.iterdir()), [])
        result = json.loads(self.run_cli(args + ["--apply", "--dry-run"]))
        self.assertTrue(result["setup"]["dry_run"])
        self.assertEqual(list(self.home.iterdir()), [])
        result = json.loads(self.run_cli(args + ["--apply"]))
        self.assertTrue(all(a["applied"] for a in result["setup"]["actions"]))
        result = json.loads(self.run_cli(args + ["--apply"]))
        self.assertFalse(any(a["changed"] for a in result["setup"]["actions"]))
        self.run_cli(args + ["--uninstall", "--apply"])
        self.assertNotIn("pitloop", self.read_mcp())

    def read_mcp(self):
        return json.loads((self.home / ".claude.json").read_text()).get("mcpServers", {})

    def test_legacy_init_does_not_setup_harnesses_and_help(self):
        with patch("ocx.universal_setup.setup_harnesses") as setup, patch("builtins.print"):
            self.assertEqual(cli.main(["init", "--dry-run", "--models-path", str(self.home / "models"),
                                       "--config-path", str(self.home / "config"), "--json"]), 0)
            setup.assert_not_called()
        help_text = self.run_cli(["--help"])
        self.assertIn("rollover, hook, mcp,", help_text)
        self.assertIn("{init,cut,run,verify,review,clean,status,loop,...}", help_text)


class PendingHandoffRegressionTests(unittest.TestCase):
    def test_same_session_marker_does_not_hide_other_candidate(self):
        with tempfile.TemporaryDirectory() as temporary:
            pending = Path(temporary)
            keys = harness_hooks._pending_keys("/demo", "pane")
            for matching_index in (0, 1):
                for index, key in enumerate(keys):
                    (pending / f"{key}.json").write_text(json.dumps({
                        "from_session": "current" if index == matching_index else "previous", "ts": 10}))
                found = harness_hooks._consume_pending_handoff(
                    pending_dir=pending, cwd="/demo", pane_id="pane", session_id="current", now_epoch=11)
                self.assertEqual(found["from_session"], "previous")
                self.assertEqual(list(pending.iterdir()), [])
            marker = pending / f"{keys[0]}.json"
            marker.write_text(json.dumps({"from_session": "current", "ts": 10}))
            self.assertIsNone(harness_hooks._consume_pending_handoff(
                pending_dir=pending, cwd="/demo", pane_id="pane", session_id="current", now_epoch=11))
            self.assertTrue(marker.exists())

    def test_cwdless_subagent_events_respect_exclude_paths_and_role(self):
        from ocx.rollover import get_rollover_status

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            wt_dir = root / "demo-worktrees" / "pkt-1"
            wt_dir.mkdir(parents=True)
            state_dir = root / "state"
            prev_cwd = os.getcwd()
            try:
                os.chdir(wt_dir)
                # 1. Without OCX_ROLE and not excluded: records & clears subagent despite worktree process cwd
                harness_hooks.handle_rollover_event(
                    "claude", "subagent-start", {"session_id": "s-rec", "agent_id": "a1"},
                    env={}, state_dir=state_dir,
                )
                self.assertEqual(len(get_rollover_status("s-rec", state_dir=state_dir)["active_subagents"]), 1)
                harness_hooks.handle_rollover_event(
                    "claude", "subagent-stop", {"session_id": "s-rec", "agent_id": "a1"},
                    env={}, state_dir=state_dir,
                )
                self.assertEqual(len(get_rollover_status("s-rec", state_dir=state_dir)["active_subagents"]), 0)

                # 2. Explicit OCX_ROLE=executor: skipped cleanly
                harness_hooks.handle_rollover_event(
                    "claude", "subagent-start", {"session_id": "s-exec", "agent_id": "a2"},
                    env={"OCX_ROLE": "executor"}, state_dir=state_dir,
                )
                self.assertEqual(len(get_rollover_status("s-exec", state_dir=state_dir)["active_subagents"]), 0)

                # 3. exclude_paths covering fallback cwd: skipped cleanly
                harness_hooks.handle_rollover_event(
                    "claude", "subagent-start", {"session_id": "s-excl", "agent_id": "a3"},
                    env={}, state_dir=state_dir, exclude_paths=(str(root),),
                )
                self.assertEqual(len(get_rollover_status("s-excl", state_dir=state_dir)["active_subagents"]), 0)
            finally:
                os.chdir(prev_cwd)


class UnifiedSetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="universal-unified-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()

    def install(self, **options):
        setup_harnesses(home_dir=self.home, pitloop_bin="pitloop", harnesses=("claude", "agy", "codex"),
                        with_mcp=False, apply=True, **options)
        return {
            "claude": json.loads((self.home / ".claude/settings.json").read_text())["hooks"],
            "agy": json.loads((self.home / ".gemini/config/hooks.json").read_text())["pitloop"],
            "codex": json.loads((self.home / ".codex/hooks.json").read_text())["hooks"],
        }

    def test_explicit_minimal_install(self):
        docs = self.install(unified=False)
        self.assertEqual(docs["claude"]["PreToolUse"][0]["matcher"], "Read|Bash")
        self.assertNotIn("SessionEnd", docs["claude"])
        self.assertNotIn("Notification", docs["claude"])
        self.assertEqual(docs["codex"]["PreToolUse"][0]["matcher"], "Bash|shell|exec_command|Read")
        self.assertEqual(docs["agy"]["PreToolUse"][0]["matcher"], "read_file|view_file|run_command")

    def test_unified_widens_matchers_and_registers_lifecycle_events(self):
        docs = self.install(unified=True)
        self.assertEqual(docs["claude"]["PreToolUse"][0]["matcher"], "Read|Bash|Write|Edit|MultiEdit|SendMessage|Agent|Task")
        self.assertIn("send_message", docs["agy"]["PreToolUse"][0]["matcher"].split("|"))
        self.assertIn("replace_file_content", docs["agy"]["PreToolUse"][0]["matcher"].split("|"))
        self.assertEqual(docs["codex"]["PreToolUse"][0]["matcher"], "Read|Bash|shell|exec_command|exec|Write|Edit|MultiEdit|apply_patch")
        for event, flag in (("SessionEnd", "session-end"), ("Notification", "notification")):
            command = docs["claude"][event][0]["hooks"][0]["command"]
            self.assertEqual(shlex.split(command)[:4], ["pitloop", "hook", "--event", flag])
        self.assertNotIn("SessionEnd", docs["codex"])

    def test_unified_matchers_follow_guardrail_registry(self):
        from ocx.guardrails import unified_pre_tool_matcher
        from ocx.universal_setup import _UNIFIED_MATCHERS
        expected = {
            "claude": "Read|Bash|Write|Edit|MultiEdit|SendMessage|Agent|Task",
            "agy": "read_file|view_file|run_command|write_file|edit_file|write_to_file|"
                   "replace_file_content|multi_replace_file_content|send_message|invoke_subagent",
            "codex": "Read|Bash|shell|exec_command|exec|Write|Edit|MultiEdit|apply_patch",
        }
        docs = self.install(unified=True)
        for harness, matcher in expected.items():
            with self.subTest(harness=harness):
                self.assertEqual(unified_pre_tool_matcher(harness), matcher)
                self.assertEqual(_UNIFIED_MATCHERS[harness], matcher)
                self.assertEqual(docs[harness]["PreToolUse"][0]["matcher"], matcher)

    def test_unified_install_is_idempotent_and_uninstall_removes_everything(self):
        self.install(unified=True)
        first = (self.home / ".claude/settings.json").read_text()
        self.install(unified=True)
        self.assertEqual((self.home / ".claude/settings.json").read_text(), first)
        setup_harnesses(home_dir=self.home, pitloop_bin="pitloop", harnesses=("claude",),
                        with_mcp=False, apply=True, uninstall=True)
        self.assertNotIn("hooks", json.loads((self.home / ".claude/settings.json").read_text()))

    def test_minimal_setup_preserves_existing_unified_install_bytes(self):
        self.install(unified=True)
        installed = {p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        for apply in (False, True):
            with self.subTest(apply=apply):
                result = setup_harnesses(
                    home_dir=self.home, harnesses=("claude", "agy", "codex"),
                    with_mcp=False, unified=False, apply=apply)
                self.assertEqual(len(result["actions"]), 3)
                for action in result["actions"]:
                    self.assertFalse(action["changed"], action["harness"])
                    self.assertFalse(action["applied"], action["harness"])
                    self.assertIsNone(action["backup_path"])
                self.assertEqual(installed, {
                    p: p.read_bytes() for p in self.home.rglob("*") if p.is_file()})


class HarnessSyncUpgradeTests(unittest.TestCase):
    def test_codex_managed_shell_matcher_upgrades_in_place_and_is_idempotent(self):
        from ocx.harness_contract import HARNESS_CONTRACTS
        from ocx.harness_sync import sync_harnesses

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            agents = home / ".agents"
            scripts = agents / "hooks"
            scripts.mkdir(parents=True)
            (agents / "AGENTS.md").write_text("Fixture instructions\n")
            guard = scripts / "guardrail_dispatch.py"
            guard.write_text("# fixture canonical guard\n")
            command = shlex.join([sys.executable, str(guard), "--harness", "codex"])
            user_entry = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user"}]}
            managed = {"matcher": "Bash|shell", "hooks": [
                {"type": "command", "command": command, "timeout": 10}]}
            hooks_path = home / ".codex" / "hooks.json"
            hooks_path.parent.mkdir()
            hooks_path.write_text(json.dumps({"hooks": {"PreToolUse": [managed, user_entry]}}))
            options = dict(home_dir=home, agents_dir=agents, harnesses=("codex",), python_bin=sys.executable)
            sync_harnesses(**options)
            first = hooks_path.read_bytes()
            entries = json.loads(first)["hooks"]["PreToolUse"]
            self.assertEqual(entries[0]["matcher"], "|".join(HARNESS_CONTRACTS["codex"].required_shell_tools))
            self.assertEqual(entries[0]["hooks"], managed["hooks"])
            self.assertEqual(entries[1], user_entry)
            shell_entries = [entry for entry in entries if any(
                hook.get("command") == command for hook in entry.get("hooks", []))]
            self.assertEqual(len(shell_entries), 1)
            sync_harnesses(**options)
            self.assertEqual(hooks_path.read_bytes(), first)

class HarnessSyncOptInTests(unittest.TestCase):
    """The canonical agents directory is opt-in; sync never guesses a home-directory path."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="harness-sync-opt-in-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.config_dir = self.base / "config"
        self.config_dir.mkdir()
        (self.config_dir / "config.json").write_text("{}", encoding="utf-8")
        env = patch.dict(os.environ, {"HOME": str(self.home),
                                      "PITLOOP_CONFIG_PATH": str(self.config_dir / "config.json")})
        env.start()
        self.addCleanup(env.stop)
        # A runner may set its own config or profile; clear them so only this config applies.
        for key in ("OCX_CONFIG_PATH", "PITLOOP_PROFILE", "OCX_PROFILE", "XDG_CONFIG_HOME"):
            os.environ.pop(key, None)

    def _canonical(self, path):
        path.mkdir(parents=True)
        (path / "AGENTS.md").write_text("Fixture instructions\n", encoding="utf-8")
        return path

    def _cli(self, *argv):
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_unconfigured_sync_raises_a_clear_error_and_writes_nothing(self):
        from ocx.harness_sync import sync_harnesses

        self._canonical(self.home / ".agents")
        before = sorted(str(p) for p in self.home.rglob("*"))
        with self.assertRaises(ValueError) as caught:
            sync_harnesses(home_dir=self.home, harnesses=("codex",), dry_run=True)
        self.assertIn("--agents-dir", str(caught.exception))
        self.assertIn("[skills].canonical_dir", str(caught.exception))
        self.assertEqual(sorted(str(p) for p in self.home.rglob("*")), before)
        code, _, err = self._cli("harness-sync", "--home-dir", str(self.home), "--harnesses", "codex", "--dry-run")
        self.assertNotEqual(code, 0)
        self.assertIn("[skills].canonical_dir", err)

    def test_workflow_canonical_dir_is_used_when_configured(self):
        from ocx.harness_sync import sync_harnesses

        canonical = self._canonical(self.base / "rules")
        (self.config_dir / "workflow.toml").write_text(
            f'[skills]\ncanonical_dir = "{canonical}"\n', encoding="utf-8")
        result = sync_harnesses(home_dir=self.home, harnesses=("codex",), dry_run=True)
        self.assertEqual(result["agents_dir"], str(canonical))
        code, out, err = self._cli("harness-sync", "--home-dir", str(self.home), "--harnesses", "codex",
                                   "--dry-run", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["agents_dir"], str(canonical))

    def test_workflow_canonical_dir_expands_environment_variables(self):
        from ocx.harness_sync import sync_harnesses

        canonical = self._canonical(self.home / "rules")
        (self.config_dir / "workflow.toml").write_text(
            '[skills]\ncanonical_dir = "${HOME}/rules"\n', encoding="utf-8")
        result = sync_harnesses(home_dir=self.home, harnesses=("codex",), dry_run=True)
        self.assertEqual(result["agents_dir"], str(canonical))
        code, out, err = self._cli("harness-sync", "--home-dir", str(self.home), "--harnesses", "codex",
                                   "--dry-run", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["agents_dir"], str(canonical))

    def test_explicit_agents_dir_wins_over_workflow_setting(self):
        from ocx.harness_sync import sync_harnesses

        (self.config_dir / "workflow.toml").write_text(
            f'[skills]\ncanonical_dir = "{self.base / "missing"}"\n', encoding="utf-8")
        explicit = self._canonical(self.base / "explicit")
        result = sync_harnesses(home_dir=self.home, agents_dir=explicit, harnesses=("codex",), dry_run=True)
        self.assertEqual(result["agents_dir"], str(explicit))
