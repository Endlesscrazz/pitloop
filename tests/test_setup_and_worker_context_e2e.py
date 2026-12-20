"""Real CLI processes pin setup, delegation identity, and native policy compatibility."""

import ast
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from ocx.delegate_runner import run_delegation
from ocx.harness_contract import unified_pre_tool_matcher
from ocx.universal_setup import setup_harnesses
from tests.test_guardrails_profile_separation import PARITY_RULES_TOML


class SetupAndWorkerContextE2E(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="worker-context-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("OCX_", "PITLOOP_", "HERDR_", "CLAUDE_"))}
        self.env.update(HOME=str(self.home), PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
                        XDG_CONFIG_HOME=str(self.home / "cfg"), XDG_DATA_HOME=str(self.home / "data"))
        self.config = self.home / ".config" / "ocx" / "config.json"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(json.dumps({"guardrails": {"secrets_enabled": True,
                                                          "subagent_tier_enabled": True}}))
        # The subagent tier reads its rules from the profile file beside config.json.
        (self.config.parent / "guardrail_rules.toml").write_text(PARITY_RULES_TOML, encoding="utf-8")

    def process(self, args, payload=None, *, code=False):
        command = [sys.executable, "-c"] if code else [sys.executable, "-m", "pitloop.cli"]
        result = subprocess.run(command + args, input=json.dumps(payload) if payload is not None else None,
                                env=self.env, cwd=self.home, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def documents(self):
        return {h: json.loads((self.home / p).read_text())["pitloop" if h == "agy" else "hooks"]
                for h, p in (("claude", ".claude/settings.json"), ("agy", ".gemini/config/hooks.json"),
                             ("codex", ".codex/hooks.json"))}

    def test_init_rollover_reinit_is_monotonic_without_duplicate_handlers(self):
        args = ["init", "--apply", "--harnesses", "claude,agy,codex", "--json"]
        self.process(args)
        original = self.documents()
        self.assertIn("SessionEnd", original["claude"])
        self.assertIn("Notification", original["claude"])
        for h, hooks in original.items():
            self.assertEqual(hooks["PreToolUse"][0]["matcher"], unified_pre_tool_matcher(h))
        for _ in range(2):
            self.process(["rollover", "install", "--apply", "--harnesses", "claude,agy,codex",
                          "--exclude-path", "/tmp/excluded space", "--json"])
            for h, hooks in self.documents().items():
                for event in ("Stop", "SessionStart", "PreInvocation"):
                    if event not in hooks:
                        continue
                    entries = hooks[event]
                    commands = entries if h == "agy" else [c for e in entries for c in e["hooks"]]
                    self.assertEqual(len(commands), 1, (h, event, commands))
                    self.assertIn("hook --event", commands[0]["command"])
                    self.assertIn("/tmp/excluded space", commands[0]["command"])
                self.assertEqual(hooks["PreToolUse"], original[h]["PreToolUse"])
            agy = json.loads((self.home / ".gemini/config/hooks.json").read_text())
            self.assertNotIn("pitloop-rollover", agy)
            self.process(args)
            self.assertEqual(self.documents(), original)
        setup_harnesses(home_dir=self.home, harnesses=list(original), unified=False, apply=True,
                        with_mcp=False)
        self.assertEqual(self.documents(), original)

    def test_real_worker_scrubs_parent_and_runs_security_without_planner_lifecycle(self):
        source = self.home / "large.py"
        source.write_text("line\n" * 600)
        secret = self.home / ".env"
        secret.write_text("EXAMPLE_VALUE=fixture\n")
        registry = self.home / "profiles.toml"
        registry.write_text(f'[profiles.personal]\nmatch_paths = [{json.dumps(str(self.home))}]\n'
                            f'config_path = {json.dumps(str(self.config))}\n')
        parent_db = self.home / "parent.db"
        from contextlib import closing
        with closing(sqlite3.connect(parent_db)) as db, db:
            db.execute("CREATE TABLE tasks (id TEXT, status TEXT)")
            db.execute("INSERT INTO tasks VALUES ('parent-task', 'running')")
        markers = self.home / "rollover"
        markers.mkdir()
        marker = markers / "parent.json"
        marker.write_text('{"phase":"HANDOFF_REQUESTED"}')
        before_db, before_marker = parent_db.read_bytes(), marker.read_bytes()
        bindir = self.home / "bin"
        bindir.mkdir()
        shim = bindir / "agy"
        shim.write_text(f"#!{sys.executable}\n" + textwrap.dedent('''\
            import json, os, subprocess, sys
            from pathlib import Path
            root = Path.cwd()
            def hook(event, args=None):
                payload = {"cwd": str(root), "session_id": "worker-session", "context_pct": 99,
                           "toolCall": {"name": "read_file", "args": args or {}}}
                result = subprocess.run([sys.executable, "-m", "pitloop.cli", "hook", "--event", event,
                                         "--harness", "agy", "--no-clear"], input=json.dumps(payload),
                                        capture_output=True, text=True, check=True)
                return json.loads(result.stdout) if result.stdout.strip() else {}
            output = {"env": dict(os.environ), "large": hook("pre-tool", {"Path": str(root / "large.py")}),
                      "secret": hook("pre-tool", {"Path": str(root / ".env")})}
            for event in ("session-start", "stop", "subagent-start", "subagent-stop", "notification",
                          "session-end", "user-prompt-submit"):
                output[event] = hook(event)
            (root / "received.json").write_text(json.dumps(output))
            print("worker completed")
            '''))
        shim.chmod(0o755)
        worker_parent = dict(self.env, PATH=str(bindir) + os.pathsep + self.env.get("PATH", ""),
                             OCX_ROLE="executor", OCX_TASK_ID="parent-task", OCX_DB_PATH=str(parent_db),
                             OCX_CONFIG_PATH=str(self.config), OCX_SESSION_ID="parent-session",
                             HERDR_PANE_ID="test:p1", HERDR_SESSION="parent", CLAUDE_PROJECT_DIR="parent-root",
                             PITLOOP_PROFILE="personal", PITLOOP_PROFILES_PATH=str(registry),
                             PITLOOP_ROLLOVER_STATE_DIR=str(markers))
        with patch.dict(os.environ, worker_parent, clear=True):
            run_delegation("research", "Read source", harness="agy", cwd=self.home,
                           output_dir=self.home / "output")
        output = json.loads((self.home / "received.json").read_text())
        received = output["env"]
        self.assertEqual(received["OCX_ROLE"], "delegate")
        self.assertEqual(received["PITLOOP_WORKER_PURPOSE"], "delegate")
        self.assertEqual(received["PITLOOP_PROFILE"], "personal")
        self.assertEqual(received["PITLOOP_PROFILES_PATH"], str(registry))
        self.assertEqual({k for k in received if k.startswith("OCX_")},
                         {"OCX_CONFIG_PATH", "OCX_DB_PATH", "OCX_ROLE", "OCX_ROLLOVER_STATE_DIR"})
        self.assertEqual({k for k in received if k.startswith("PITLOOP_")},
                         {"PITLOOP_CONFIG_PATH", "PITLOOP_DB_PATH", "PITLOOP_PROFILE", "PITLOOP_PROFILES_PATH",
                          "PITLOOP_ROLE", "PITLOOP_ROLLOVER_STATE_DIR", "PITLOOP_SETTINGS_MIRRORED",
                          "PITLOOP_WORKER_PURPOSE"})
        self.assertEqual(received["PITLOOP_ROLE"], "delegate")
        self.assertEqual(received["OCX_DB_PATH"], str(parent_db))
        self.assertEqual(received["PITLOOP_DB_PATH"], str(parent_db))
        self.assertEqual(received["OCX_CONFIG_PATH"], str(self.config))
        self.assertEqual(received["PITLOOP_CONFIG_PATH"], str(self.config))
        self.assertEqual(received["OCX_ROLLOVER_STATE_DIR"], str(markers))
        self.assertEqual(received["PITLOOP_ROLLOVER_STATE_DIR"], str(markers))
        for prefix in ("OCX_", "PITLOOP_"):
            for suffix in ("TASK_ID", "SESSION_ID", "PROJECT", "TIER", "ATTEMPT_ID",
                           "PLANNER_PANE", "PLANNER_SESSION"):
                self.assertNotIn(prefix + suffix, received)
        for key in ("HERDR_PANE_ID", "HERDR_SESSION", "CLAUDE_PROJECT_DIR"):
            self.assertNotIn(key, received)
        self.assertEqual(output["large"], {"decision": "allow"})
        self.assertEqual(output["secret"]["decision"], "deny")
        self.assertEqual(parent_db.read_bytes(), before_db)
        with closing(sqlite3.connect(parent_db)) as db:
            self.assertEqual(db.execute("SELECT id, status FROM tasks").fetchall(), [("parent-task", "running")])
        self.assertEqual(marker.read_bytes(), before_marker)
        self.assertEqual(list((markers / "sessions").glob("*.json")), [])
        self.assertFalse((markers / "pending").exists())
        identity = json.loads((markers / "identities" / "worker-session.json").read_text())
        self.assertEqual(identity["role"], "delegate")
        # Control: the same read is shunted for a planner, while security still denies secrets.
        payload = {"cwd": str(self.home), "toolCall": {"name": "read_file", "args": {"Path": str(source)}}}
        self.assertEqual(self.process(["hook", "--event", "pre-tool", "--harness", "agy"], payload)["decision"], "deny")

    def test_mcp_and_cli_keep_agy_and_normalize_omitted_models_and_aliases(self):
        code = ('import json,sys; from ocx.mcp_server import PitloopMcpServer; '
                'print(json.dumps(PitloopMcpServer()._tool_delegate(json.loads(sys.argv[1]))))')
        for model in (None, "", "auto", "AUTO", "flash", "flash_lite", "pro"):
            with self.subTest(model=model):
                args = {"task_class": "research", "prompt": "Read source", "parent_harness": "agy",
                        "model": model, "dry_run": True}
                mcp = self.process([code, json.dumps(args)], code=True)
                self.assertEqual(mcp["harness"], "agy")
                self.assertTrue(mcp["model"].startswith("gemini-"))
                cli_args = ["delegate-run", "--class", "research", "--prompt", "Read source",
                            "--harness", "agy", "--dry-run", "--json"]
                if model is not None:
                    cli_args += ["--model", model]
                cli = self.process(cli_args)
                self.assertEqual(cli["plan"]["harness"], "agy")
                self.assertEqual(cli["plan"]["model"], mcp["model"])
                self.assertEqual(cli["command"][0], "agy")
                self.assertIn(mcp["model"], cli["command"])
        args = {"task_class": "research", "prompt": "Read source", "parent_harness": "agy",
                "model": "claude-haiku-4-5", "dry_run": True}
        self.assertEqual(self.process([code, json.dumps(args)], code=True)["harness"], "claude")
        self.config.write_text(json.dumps({"routing": {"allowed_subagent_families": ["google"]}}))
        reject = ('import json,sys; from ocx.mcp_server import PitloopMcpServer; '
                  'a=json.loads(sys.argv[1]);\ntry: PitloopMcpServer()._tool_delegate(a)\n'
                  'except ValueError as e: print(json.dumps({"error": str(e)}))')
        self.assertIn("allowed_subagent_families", self.process([reject, json.dumps(args)], code=True)["error"])

    def test_rendered_native_advice_passes_real_hook_tier_guardrail(self):
        cases = [("research", []), ("research", ["--files", "15"]),
                 ("research", ["--max-loc", "1500"]), ("visual-design", []), ("lens-review", [])]
        for harness in ("agy", "claude"):
            for task, options in cases:
                with self.subTest(harness=harness, task=task, options=options):
                    result = self.process(["delegate-route", "--class", task, "--harness", harness, "--json", *options])
                    # Parse only the invocation; notes after it are user guidance.
                    text = result["command_hint"]
                    invocation = text[:text.index(")") + 1]
                    call = ast.parse(invocation, mode="eval").body
                    args = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords}
                    self.assertNotEqual(args.get("Model"), "inherit")
                    payload = {"cwd": str(self.home), "tool_name": call.func.id, "tool_input": args}
                    response = self.process(["hook", "--event", "pre-tool", "--harness", harness], payload)
                    self.assertEqual(response, {"decision": "allow"} if harness == "agy" else {})


if __name__ == "__main__":
    unittest.main()
