"""Hermetic cross-harness read policy and rollover routing checks."""

from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from ocx.active_override import build_override_from_args, save_active_override
from ocx.schema import SQLITE_DDL
from ocx.rollover import list_active_subagents, load_session_identity
from ocx.shunt import evaluate_pre_tool_use
from ocx.universal_hook import detect_harness_from_payload, handle_universal_hook
from tests.test_guardrails_profile_separation import PARITY_RULES_TOML


def setUpModule():
    temporary = tempfile.TemporaryDirectory(prefix="universal-hook-profiles-")
    unittest.addModuleCleanup(temporary.cleanup)
    environment = patch.dict(os.environ, {"PITLOOP_PROFILES_PATH": str(Path(temporary.name) / "profiles.toml")})
    environment.start()
    unittest.addModuleCleanup(environment.stop)
    os.environ.pop("PITLOOP_PROFILE", None)


class MissingConfigHookTests(unittest.TestCase):
    def test_missing_config_preserves_rollover_default_for_stop_and_session_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = root / "missing-config.json"
            environment = {"OCX_CONFIG_PATH": str(missing), "OCX_MODELS_PATH": str(root / "models.toml")}
            with patch.dict(os.environ, environment):
                for event in ("stop", "session-start"):
                    with self.subTest(event=event), patch(
                        "ocx.harness_hooks.handle_rollover_event", return_value={"native": True},
                    ) as rollover:
                        response = handle_universal_hook(event, {"session_id": "missing-config"},
                            harness="claude", cwd=root, env={}, state_dir=root / "state", spawn_clear=False)
                        self.assertEqual(response, ("claude", {"native": True}))
                        rollover.assert_called_once()
                        self.assertEqual(rollover.call_args.kwargs["threshold_pct"], 50)
            self.assertFalse(missing.exists())


class SubagentTierHookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="subagent-tier-hook-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.config = self.root / "config.json"
        # The subagent tier reads its rules from the profile file beside config.json.
        self.rules = self.root / "guardrail_rules.toml"
        self.rules.write_text(PARITY_RULES_TOML, encoding="utf-8")
        self.configure(True)

    def configure(self, enabled):
        self.config.write_text(json.dumps({"guardrails": {"subagent_tier_enabled": enabled}}))

    def check_spawn(self, payload, denied):
        for role in ("planner", "executor"):
            with self.subTest(role=role):
                harness, response = handle_universal_hook(
                    "PreToolUse", payload, env={"OCX_ROLE": role}, cwd=self.root, config_path=self.config,
                    db_path=self.root / "absent.db", state_dir=self.root / "state",
                )
                if not denied:
                    self.assertEqual(response, {})
                elif harness == "agy":
                    self.assertEqual(response["decision"], "deny")
                    self.assertIn("[pitloop:subagent_tier]", response["reason"])
                else:
                    output = response["hookSpecificOutput"]
                    self.assertEqual(output["permissionDecision"], "deny")
                    self.assertIn("[pitloop:subagent_tier]", output["permissionDecisionReason"])
        self.assertFalse((self.root / "absent.db").exists())

    def test_agy_tiers_when_only_subagent_guardrail_is_enabled(self):
        cases = (
            ({"TypeName": "research"}, True),
            ({"TypeName": "research", "Model": "inherit"}, True),
            ({"TypeName": "research", "Model": "flash_lite"}, False),
            ({"TypeName": "research", "Model": "flash"}, False),
            ({"TypeName": "research", "Model": "pro"}, True),
            ({"TypeName": "research", "Model": "pro", "Prompt": "PRO-REASON: detailed synthesis"}, False),
            ({"TypeName": "research", "Model": "pro", "Prompt": "PRO-REASON: \t"}, True),
            ({"TypeName": "self", "Model": "flash"}, True),
            ({"TypeName": "self", "Model": "flash", "Prompt": "FRONTIER-REASON: shared context"}, False),
            ({"TypeName": "self", "Model": "inherit", "Prompt": "FRONTIER-REASON: justified"}, False),
            ({"TypeName": "self", "Model": "inherit", "Prompt": "FRONTIER-REASON:\njustified"}, True),
            ({"TypeName": "image-generator"}, False),
            ({"TypeName": "image-generator", "Model": "inherit"}, False),
        )
        for args, denied in cases:
            with self.subTest(args=args):
                self.check_spawn({"toolCall": {"name": "invoke_subagent", "args": args}}, denied)

    def test_claude_agent_and_task_tiers_through_hook(self):
        cases = (
            ({"subagent_type": "general-purpose"}, True),
            ({"subagent_type": "general-purpose", "model": "opus"}, True),
            ({"subagent_type": "general-purpose", "model": "opus", "prompt": "OPUS-REASON: judgment"}, False),
            ({"subagent_type": "reader-haiku"}, False),
            ({"subagent_type": "designer-opus", "model": "opus"}, False),
            ({"model": "claude-sonnet-5.5"}, True),
            ({"subagent_type": "Explore", "model": "sonnet"}, True),
            ({"subagent_type": "Explore", "model": "haiku"}, False),
        )
        for name in ("Agent", "Task"):
            for args, denied in cases:
                with self.subTest(name=name, args=args):
                    self.check_spawn({"tool_name": name, "tool_input": args}, denied)

    def test_missing_rules_file_denies_subagents_only_through_hook(self):
        self.rules.unlink()
        for payload in ({"toolCall": {"name": "invoke_subagent", "args": {"TypeName": "image-generator"}}},
                        {"tool_name": "Agent", "tool_input": {"subagent_type": "reader-x"}},
                        {"tool_name": "Task", "tool_input": {"subagent_type": "Explore", "model": "haiku"}}):
            with self.subTest(payload=payload):
                self.check_spawn(payload, True)
        harness, response = handle_universal_hook(
            "PreToolUse", {"tool_name": "Write", "tool_input": {"file_path": str(self.rules), "content": "x"}},
            env={"OCX_ROLE": "planner"}, cwd=self.root, config_path=self.config,
            db_path=self.root / "absent.db", state_dir=self.root / "state")
        self.assertEqual(response, {})

    def test_disabled_subagent_guardrail_preserves_opt_in(self):
        self.configure(False)
        for payload in (
            {"toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self"}}},
            {"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose"}},
            {"tool_name": "Task", "tool_input": {"model": "opus"}},
        ):
            with self.subTest(payload=payload):
                self.check_spawn(payload, False)


class UniversalHookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="universal-hook-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.large = self.root / "large source.txt"
        self.large.write_text("line\n" * 401)
        self.small = self.root / "small.txt"
        self.small.write_text("line\n" * 400)
        self.database = self.root / "ocx.db"
        with closing(sqlite3.connect(self.database)) as connection:
            connection.executescript(SQLITE_DDL)

    def call(self, payload, event="pre-tool", **options):
        defaults = {"cwd": self.root, "env": {}, "db_path": self.database}
        defaults.update(options)
        return handle_universal_hook(event, payload, **defaults)

    def read(self, tool="Read", **bounds):
        if tool in ("read_file", "view_file"):
            key = "Path" if tool == "read_file" else "AbsolutePath"
            return {"toolCall": {"name": tool, "args": {key: self.large.name, **bounds}}}
        return {"tool_name": tool, "tool_input": {"file_path": self.large.name, **bounds}}

    def test_detection_markers_and_explicit_override(self):
        for marker in ("toolCall", "conversationId", "workspacePaths", "fullyIdle", "terminationReason"):
            with self.subTest(marker=marker):
                self.assertEqual(detect_harness_from_payload({marker: None}), "agy")
        for payload in ({"turn-id": "turn"}, {"client": "codex"}, {"tool_name": "shell"}):
            self.assertEqual(detect_harness_from_payload(payload), "codex")
        self.assertEqual(detect_harness_from_payload(self.read()), "claude")
        for explicit in (None, "", "auto", " AUTO "):
            self.assertEqual(detect_harness_from_payload({"toolCall": {}}, explicit), "agy")
        for explicit in ("claude", "agy", "codex"):
            self.assertEqual(detect_harness_from_payload({"toolCall": {}}, explicit.upper()), explicit)

    def test_native_read_denials(self):
        for tool, harness in (("Read", "claude"), ("read_file", "agy"), ("view_file", "agy")):
            with self.subTest(tool=tool):
                resolved, response = self.call(self.read(tool))
                self.assertEqual(resolved, harness)
                self.assertEqual(response["decision"], "deny" if harness == "agy" else "block")
                self.assertIn("pitloop_delegate", response["reason"])
                if harness == "agy":
                    self.assertIn("invoke_subagent", response["reason"])
                    self.assertIn("flash_lite", response["reason"])
                    self.assertIn("StartLine/EndLine", response["reason"])
                else:
                    self.assertIn("pitloop delegate-run --class bulk-read", response["reason"])
                if harness != "agy":
                    self.assertEqual(response["hookSpecificOutput"], {
                        "hookEventName": "PreToolUse", "permissionDecision": "deny",
                        "permissionDecisionReason": response["reason"],
                    })
        _, response = self.call(self.read(), harness="codex")
        self.assertEqual(response["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_shell_denials_and_list_commands(self):
        quoted = shlex.quote(self.large.name)
        for command in (f"cat {quoted}", ["cat", self.large.name],
                        ["bash", "-lc", f"cat {quoted}"], ["/bin/sh", "-c", f"cat {quoted}"]):
            for tool in ("shell", "Bash", "Read"):
                with self.subTest(command=command, tool=tool):
                    _, response = self.call({"tool_name": tool, "tool_input": {"command": command}})
                    self.assertEqual(response["decision"], "block")
        _, response = self.call({"toolCall": {"name": "run_command", "args": {"CommandLine": f"cat {quoted}"}}})
        self.assertEqual(response["decision"], "deny")

    def test_targeted_reads_never_count_files(self):
        with patch("ocx.shunt.count_file_lines") as counter:
            for tool, bounds in (("Read", {"offset": 0}), ("Read", {"limit": 0}),
                                 ("read_file", {"StartLine": 0}), ("read_file", {"EndLine": 2}),
                                 ("read_file", {"ByteOffset": 0}), ("view_file", {"StartLine": 1, "EndLine": 4})):
                with self.subTest(tool=tool, bounds=bounds):
                    self.assertEqual(self.call(self.read(tool, **bounds))[1], {})
            counter.assert_not_called()

    def test_small_disabled_missing_and_non_read_tools_pass(self):
        for payload in (
            {"tool_name": "Read", "tool_input": {"file_path": self.small.name}},
            {"toolCall": {"name": "read_file", "args": {"Path": self.small.name}}},
            {"tool_name": "Read", "tool_input": {"file_path": "absent"}},
            *(self.read(tool) for tool in ("Edit", "Write", "write_file", "edit_file")),
            *({"toolCall": {"name": tool, "args": {"Path": self.large.name}}} for tool in ("write_file", "edit_file")),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.call(payload)[1], {})
        self.assertEqual(self.call(self.read(), enabled=False)[1], {})

    def test_compound_and_non_cat_shell_commands_pass(self):
        quoted = shlex.quote(self.large.name)
        for command in (f"cat {quoted} | head", f"cat {quoted} > out", f"cat {quoted} && true",
                        f"cat {quoted}; true", f"cat {quoted} &", f"head {quoted}",
                        ["bash", "-lc", f"cat {quoted} | head"], ["cat", None], [], "cat 'bad"):
            with self.subTest(command=command):
                self.assertEqual(self.call({"tool_name": "shell", "tool_input": {"command": command}})[1], {})

    def test_exempt_roles_paths_and_branches(self):
        with patch("ocx.universal_hook.evaluate_pre_tool_use") as evaluate:
            for role in ("executor", "critic"):
                self.assertEqual(self.call(self.read(), env={"OCX_ROLE": role})[1], {})
            self.assertEqual(self.call(self.read(), exclude_paths=[str(self.root)])[1], {})
            self.assertEqual(self.call(self.read(), env={"PITLOOP_ROLLOVER_EXCLUDE_PATHS": str(self.root)})[1], {})
            for directory in (self.root / ".claude/worktrees/task", self.root / "repo-worktrees/task"):
                self.assertEqual(self.call(self.read(), cwd=directory)[1], {})
            for branch in ("session/task", "ocx/task"):
                with patch("ocx.harness_hooks.subprocess.run", return_value=subprocess.CompletedProcess([], 0, branch, "")):
                    self.assertEqual(self.call(self.read())[1], {})
            evaluate.assert_not_called()

    def test_payload_workspace_sets_read_root(self):
        payload = self.read("read_file")
        payload["workspacePaths"] = [str(self.root)]
        self.assertEqual(self.call(payload, cwd=None)[1]["decision"], "deny")
        payload = self.read()
        payload["cwd"] = str(self.root)
        self.assertEqual(self.call(payload, cwd=None)[1]["decision"], "block")

    def test_telemetry_row_is_persisted(self):
        self.call(self.read())
        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute("SELECT action, tool_name, file_path, line_count FROM shunt_events").fetchone()
        self.assertEqual(row, ("block_redirect", "Read", str(self.large), 401))

    def test_missing_locked_and_invalid_database_still_deny(self):
        missing = self.root / "missing.db"
        self.assertEqual(self.call(self.read(), db_path=missing)[1]["decision"], "block")
        self.assertFalse(missing.exists())
        empty = self.root / "empty.db"
        empty.touch()
        self.assertEqual(self.call(self.read(), db_path=empty)[1]["decision"], "block")
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("BEGIN EXCLUSIVE")
            self.assertEqual(self.call(self.read())[1]["decision"], "block")
            connection.rollback()

    def test_default_database_path_is_used(self):
        with patch.dict(os.environ, {"OCX_DB_PATH": str(self.database)}):
            self.assertEqual(self.call(self.read(), db_path=None)[1]["decision"], "block")
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM shunt_events").fetchone()[0], 1)

    def test_rollover_forwarding_all_harnesses_and_events(self):
        options = dict(env={}, exclude_paths=[str(self.root)], state_dir=self.root / "state",
                       threshold_pct=51, hard_cap_pct=80, max_leeway_sec=12,
                       spawn_clear=False, pitloop_bin="pitloop-test", now_epoch=100.0)
        for harness in ("claude", "agy", "codex"):
            for event in ("stop", "session-start", "pre-invocation", "subagent-start", "subagent-stop"):
                with self.subTest(harness=harness, event=event), patch(
                    "ocx.harness_hooks.handle_rollover_event", return_value={"native": True},
                ) as rollover:
                    payload = {"session_id": "sample-session"}
                    result = handle_universal_hook(event, payload, harness=harness, **options)
                    self.assertEqual(result, (harness, {"native": True}))
                    rollover.assert_called_once_with(
                        harness, "session-start" if event == "pre-invocation" else event, payload, **options,
                    )

    def test_event_aliases(self):
        for event in ("pre_tool_use", "PreToolUse", "pre-tool"):
            self.assertEqual(self.call(self.read(), event=event)[1]["decision"], "block")
        for event, expected in (("SessionStart", "session-start"), ("PreInvocation", "session-start"),
                                ("SubagentStart", "subagent-start"), ("subagent_stop", "subagent-stop")):
            with patch("ocx.harness_hooks.handle_rollover_event", return_value={}) as rollover:
                self.call({}, event=event)
                self.assertEqual(rollover.call_args.args[1], expected)

    def test_real_rollover_subagent_lifecycle(self):
        for harness in ("claude", "agy", "codex"):
            with self.subTest(harness=harness):
                state = self.root / harness
                payload = {"session_id": "sample", "agent_id": "worker", "cwd": str(self.root)}
                options = {"harness": harness, "state_dir": state, "now_epoch": 100.0, "spawn_clear": False}
                self.assertEqual(self.call(payload, event="subagent-start", **options)[1], {})
                active = list_active_subagents("sample", state_dir=state, now_epoch=100.0)
                self.assertEqual([agent["agent_id"] for agent in active], ["worker"])
                self.assertEqual(self.call(payload, event="subagent-stop", **options)[1], {})
                self.assertEqual(list_active_subagents("sample", state_dir=state, now_epoch=100.0), [])

    def test_malformed_payloads_and_unexpected_exceptions_fail_open(self):
        for payload in (None, [], "bad", {}, {"toolCall": None}, {"toolCall": {"args": []}},
                        {"tool_name": []}, {"tool_name": "Read", "tool_input": "bad"}):
            self.assertEqual(self.call(payload)[1], {})
        self.assertEqual(self.call(self.read(), event="unknown")[1], {})
        self.assertEqual(self.call(self.read(), event=None)[1], {})
        with patch("ocx.universal_hook.evaluate_pre_tool_use", side_effect=RuntimeError("unexpected")):
            self.assertEqual(self.call(self.read(), harness="codex"), ("codex", {}))
        with patch("ocx.harness_hooks.handle_rollover_event", side_effect=RuntimeError("unexpected")):
            self.assertEqual(self.call({}, event="stop", harness="agy"), ("agy", {}))

    def test_direct_shunt_keeps_legacy_redirect(self):
        decision = evaluate_pre_tool_use(self.read(), cwd=self.root, harness="claude")
        self.assertEqual(shlex.split(decision.redirect_command)[0:2], ["pitloop", "bulk-read"])

    def test_argv_preserves_literal_shell_metacharacters(self):
        unusual = self.root / "literal $(name) | file.txt"
        unusual.write_text("line\n" * 401)
        _, response = self.call({"tool_name": "shell", "tool_input": {"command": ["cat", str(unusual)]}})
        self.assertEqual(response["decision"], "block")


class SessionBirthUniversalHookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.now = time.time()
        self.repo = self.root / "repo"
        self.worktree = self.repo / ".claude" / "worktrees" / "t1"
        self.worktree.mkdir(parents=True)
        self.state = self.root / "rollover"
        self.database = self.root / "ocx.db"
        self.config = self.root / "config.json"
        self.override = self.root / "override.json"
        self.snapshot = self.root / "state.json"
        self.snapshot.write_text('{"projects": []}')
        self.env = {"HERDR_PANE_ID": "w1:p2", "HERDR_PANE_LABEL": "planner",
                    "HERDR_SESSION": "demo-session", "OCX_STATE_PATH": str(self.snapshot)}
        with closing(sqlite3.connect(self.database)) as connection:
            connection.executescript(SQLITE_DDL)

    def call(self, event, cwd=None, *, env=None, **payload):
        target = cwd or self.repo
        return handle_universal_hook(
            event, {"session_id": "birth", "cwd": str(target), **payload},
            harness="claude", env=self.env if env is None else env, cwd=target,
            state_dir=self.state, db_path=self.database, config_path=self.config,
            override_path=self.override, spawn_clear=False, now_epoch=self.now,
        )[1]

    def test_planner_shunt_and_relative_read_use_current_shell_directory(self):
        self.call("session-start")
        (self.repo / "source.txt").write_text("small\n")
        target = self.worktree / "source.txt"
        target.write_text("large\n" * 401)
        response = self.call("pre-tool", self.worktree, tool_name="Read",
                             tool_input={"file_path": "source.txt"})
        self.assertEqual(response.get("decision"), "block")
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT file_path, line_count FROM shunt_events").fetchone(),
                             (str(target), 401))

    def test_guardrails_keep_mutable_cwd_after_planner_cd(self):
        from types import SimpleNamespace
        self.call("session-start")
        self.config.write_text(json.dumps({"guardrails": {"secrets_enabled": True}}))
        with patch("ocx.guardrails.evaluate_guardrails", return_value=SimpleNamespace(action="allow")) as guard:
            self.call("pre-tool", self.worktree, tool_name="Edit", tool_input={"file_path": "source.txt"})
        guard.assert_called_once()
        self.assertEqual(guard.call_args.kwargs["cwd"], str(self.worktree))

    def test_planner_stop_records_wait_and_flushes_verdicts_after_cd(self):
        self.call("session-start")
        with patch("ocx.hooks.flush_pending_planner_pings") as flush:
            self.call("stop", self.worktree, last_assistant_message="Which option should I use?")
        flush.assert_called_once()
        self.assertEqual(flush.call_args.args, ("w1:p2",))
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT pane_id, reason FROM planner_waits").fetchone(),
                             ("w1:p2", "waiting for your reply"))
        self.assertEqual(json.loads(self.snapshot.read_text())["planner_waits"][0]["pane_id"], "w1:p2")
        self.call("pre-tool", self.worktree, tool_name="Read", tool_input={"file_path": "missing.txt"})
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM planner_waits").fetchone()[0], 0)
        self.assertNotIn("planner_waits", json.loads(self.snapshot.read_text()))

    def test_repeated_preinvocation_uses_birth_root_for_profile_and_override(self):
        self.call("PreInvocation")
        save_active_override(build_override_from_args("codex", scope=str(self.repo)), self.override)
        with patch("ocx.universal_hook._resolve_hook_profile", return_value=None) as profile:
            response = self.call("PreInvocation", self.worktree)
        profile.assert_called_once_with(str(self.repo), self.env)
        self.assertIn("Pitloop override active", response["hookSpecificOutput"]["additionalContext"])
        identity = load_session_identity("birth", state_dir=self.state)
        self.assertEqual((identity.role, identity.launch_cwd), ("planner", str(self.repo)))
        # A shell can also move outside the launch workspace entirely.
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        with patch("ocx.universal_hook._resolve_hook_profile", return_value=None) as profile:
            self.call("notification", elsewhere, notification_type="permission_prompt")
        profile.assert_called_once_with(str(self.repo), self.env)

    def test_executor_cd_out_never_shunts_or_records_planner_wait(self):
        self.call("session-start", self.worktree)
        (self.repo / "source.txt").write_text("large\n" * 401)
        self.assertEqual(self.call("pre-tool", tool_name="Read", tool_input={"file_path": "source.txt"}), {})
        with patch("ocx.hooks.flush_pending_planner_pings") as flush:
            self.assertEqual(self.call("stop", last_assistant_message="Please confirm?", pct=63), {})
        flush.assert_not_called()
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM planner_waits").fetchone()[0], 0)
        save_active_override(build_override_from_args("codex"), self.override)
        self.assertEqual(self.call("session-start"), {})

    def test_default_identity_directory_respects_rollover_environment(self):
        with patch.dict(os.environ, {"PITLOOP_ROLLOVER_STATE_DIR": str(self.state)}):
            handle_universal_hook(
                "session-start", {"session_id": "default-birth", "cwd": str(self.repo)},
                env={}, config_path=self.config, override_path=self.override,
            )
        self.assertEqual(load_session_identity("default-birth", state_dir=self.state).launch_cwd, str(self.repo))


class SessionStartOverrideReminderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="universal-hook-override-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.override_path = self.root / "active-override.json"
        self.config_path = self.root / "config.json"
        self.state = self.root / "state"

    def save(self, *args, **kwargs):
        save_active_override(build_override_from_args(*args, **kwargs), self.override_path)

    def start(self, harness="claude", cwd=None, **options):
        target = cwd or self.project
        defaults = dict(
            harness=harness, env={}, cwd=target, state_dir=self.state,
            override_path=self.override_path, config_path=self.config_path,
        )
        defaults.update(options)
        return handle_universal_hook("session-start", {"cwd": str(target)}, **defaults)[1]

    def test_no_override_leaves_session_start_untouched(self):
        self.assertEqual(self.start(), {})

    def test_reminder_is_injected_for_claude_and_codex(self):
        self.save("codex")
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                output = self.start(harness)["hookSpecificOutput"]
                self.assertEqual(output["hookEventName"], "SessionStart")
                text = output["additionalContext"]
                self.assertIn("Pitloop override active: executor=codex reviewer=codex", text)
                self.assertIn("expires ", text)
                self.assertIn("clear with pitloop use --reset", text)
                self.assertEqual(len(text.splitlines()), 1)

    def test_reminder_uses_agy_system_message_shape(self):
        self.save("agy", ttl="never")
        steps = self.start("agy")["injectSteps"]
        self.assertEqual(len(steps), 1)
        self.assertIn("expires never", steps[0]["systemMessage"]["systemMessage"])

    def test_reminder_merges_with_rollover_handoff_banner(self):
        self.save("codex")
        handoff = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "HANDOFF BODY"}}
        with patch("ocx.universal_hook.harness_hooks.handle_rollover_event", return_value=handoff):
            text = self.start()["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(text.startswith("Pitloop override active:"))
        self.assertTrue(text.endswith("HANDOFF BODY"))
        agy_handoff = {"injectSteps": [{"systemMessage": {"systemMessage": "HANDOFF BODY"}}]}
        with patch("ocx.universal_hook.harness_hooks.handle_rollover_event", return_value=agy_handoff):
            steps = self.start("agy")["injectSteps"]
        self.assertEqual(len(steps), 2)
        self.assertIn("override active", steps[0]["systemMessage"]["systemMessage"])
        self.assertEqual(steps[1]["systemMessage"]["systemMessage"], "HANDOFF BODY")

    def stage_handoff(self, text, harness, directory=None):
        from ocx import harness_hooks

        handoff = (directory or self.root) / "handoff.md"
        handoff.parent.mkdir(parents=True, exist_ok=True)
        handoff.write_text(text, encoding="utf-8")
        harness_hooks._stage_pending_handoff(
            pending_dir=harness_hooks.default_pending_rollover_dir(self.state), harness=harness,
            cwd=str(self.project), pane_id="", handoff_path=handoff, session_id="old",
        )
        return handoff

    @staticmethod
    def total_text(harness, response):
        if harness == "agy":
            return "\n\n".join(s["systemMessage"]["systemMessage"] for s in response["injectSteps"])
        return response["hookSpecificOutput"]["additionalContext"]

    @staticmethod
    def emitted_length(harness, response):
        # The real character total the harness receives. The two agy steps are
        # separate objects with nothing between them, so no separator is counted.
        if harness == "agy":
            return sum(len(s["systemMessage"]["systemMessage"]) for s in response["injectSteps"])
        return len(response["hookSpecificOutput"]["additionalContext"])

    OVERSIZED = (
        "## Locked rulings\nRULING-ALPHA keep the schema stable.\n\n" + "filler line of detail\n" * 700
        + "## Next three actions\n1. FIRST-ACTION run the suite\n2. SECOND-ACTION commit"
    )

    def test_oversized_handoff_plus_override_stays_under_cap_for_all_harnesses(self):
        from ocx import harness_hooks

        cap = harness_hooks._SESSION_START_MAX_CHARS
        self.save("codex")
        for harness in ("claude", "codex", "agy"):
            with self.subTest(harness=harness):
                self.stage_handoff(self.OVERSIZED, harness)
                response = self.start(harness)
                text = self.total_text(harness, response)
                self.assertLessEqual(self.emitted_length(harness, response), cap)
                self.assertIn("Pitloop override active", text)
                self.assertIn("RULING-ALPHA", text)
                self.assertIn("## Next three actions\n1. FIRST-ACTION run the suite\n2. SECOND-ACTION commit", text)
                self.assertIn("middle of handoff omitted", text)
                if harness == "agy":
                    self.assertEqual(len(response["injectSteps"]), 2)
                    self.assertIn("override active", response["injectSteps"][0]["systemMessage"]["systemMessage"])
                else:
                    self.assertTrue(text.startswith("Pitloop override active"))

    def test_very_long_override_reminder_is_bounded_and_handoff_tail_survives(self):
        from types import SimpleNamespace
        from ocx import harness_hooks

        cap = harness_hooks._SESSION_START_MAX_CHARS
        long_override = SimpleNamespace(summary=lambda: "x" * 20000, expiry_text=lambda: "never")
        for harness in ("claude", "agy"):
            with self.subTest(harness=harness):
                self.stage_handoff(self.OVERSIZED, harness)
                with patch("ocx.universal_hook.load_active_override", return_value=long_override):
                    response = self.start(harness)
                text = self.total_text(harness, response)
                self.assertLessEqual(self.emitted_length(harness, response), cap)
                self.assertIn("Pitloop override active", text)
                self.assertIn("RULING-ALPHA", text)
                self.assertIn("2. SECOND-ACTION commit", text)

    def test_agy_total_hits_cap_exactly_for_some_handoff_path_length_and_stays_within_it(self):
        from ocx import harness_hooks

        cap = harness_hooks._SESSION_START_MAX_CHARS
        self.save("codex")
        hit_cap = []
        # Pad the handoff directory name so the path length sweeps a full range.
        # The exact-cap case occurs for some of these lengths whatever the
        # temporary directory length is.
        for padding in range(0, 64):
            directory = self.root / ("d" * (padding + 1))
            with self.subTest(padding=padding):
                self.stage_handoff(self.OVERSIZED, "agy", directory=directory)
                response = self.start("agy")
                text = self.total_text("agy", response)
                emitted = self.emitted_length("agy", response)
                self.assertLessEqual(emitted, cap)
                self.assertIn("override active", response["injectSteps"][0]["systemMessage"]["systemMessage"])
                self.assertIn("RULING-ALPHA", text)
                self.assertIn("2. SECOND-ACTION commit", text)
                if emitted == cap:
                    hit_cap.append(padding)
        self.assertTrue(hit_cap, "no handoff path length produced an exactly full agy message")

    def test_override_with_empty_rollover_and_small_handoff_is_unchanged(self):
        self.save("codex")
        text = self.start()["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(len(text.splitlines()), 1)
        self.stage_handoff("# small handoff\n## Next three actions\n1. ONLY", "claude")
        text = self.start()["hookSpecificOutput"]["additionalContext"]
        self.assertIn("1. ONLY", text)
        self.assertNotIn("middle of handoff omitted", text)

    def test_excluded_path_gets_no_reminder_and_no_budget_reduction(self):
        self.save("codex")
        self.stage_handoff(self.OVERSIZED, "claude")
        self.assertEqual(self.start(exclude_paths=[str(self.project)]), {})

    def test_expired_override_is_not_announced(self):
        self.save("codex", ttl="1h")
        self.assertNotEqual(self.start(now_epoch=1.0), {})
        far_future = 4_000_000_000.0
        self.assertEqual(self.start(now_epoch=far_future), {})

    def test_hook_exclude_paths_and_scope_suppress_reminder(self):
        self.save("codex")
        self.assertEqual(self.start(exclude_paths=[str(self.project)]), {})
        self.save("codex", scope=str(self.root / "elsewhere"))
        self.assertEqual(self.start(), {})
        self.save("codex", scope=str(self.project))
        self.assertNotEqual(self.start(), {})

    def test_config_exclude_paths_suppress_reminder_unless_all(self):
        self.config_path.write_text(json.dumps({"override": {"exclude_paths": [str(self.project)]}}), encoding="utf-8")
        self.save("codex")
        self.assertEqual(self.start(), {})
        self.save("codex", ignore_excludes=True)
        self.assertIn("all-paths", self.start()["hookSpecificOutput"]["additionalContext"])
        self.save("codex", scope=str(self.project / "inner"))
        (self.project / "inner").mkdir()
        self.assertNotEqual(self.start(cwd=self.project / "inner"), {})

    def test_other_events_never_get_a_reminder(self):
        self.save("codex")
        _, response = handle_universal_hook(
            "stop", {"session_id": "s1", "cwd": str(self.project)}, harness="claude", env={},
            cwd=self.project, state_dir=self.state, override_path=self.override_path,
            config_path=self.config_path, spawn_clear=False,
        )
        self.assertNotIn("hookSpecificOutput", response)

    def test_reminder_failure_never_breaks_the_hook(self):
        self.save("codex")
        with patch("ocx.universal_hook.load_active_override", side_effect=RuntimeError("boom")):
            self.assertEqual(self.start(), {})


class HookPolicyConfigTests(UniversalHookTests):
    """The config's hooks/shunt switches gate the hook before any other work."""

    def write_config(self, payload):
        path = self.root / "policy.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_hooks_disabled_returns_nothing_for_every_event(self):
        config = self.write_config({"hooks": {"enabled": False}})
        self.assertTrue(self.call(self.read())[1], "control: the default config still denies")
        self.assertEqual(self.call(self.read(), config_path=config)[1], {})
        for event in ("session-start", "stop", "subagent-start", "subagent-stop"):
            with self.subTest(event=event):
                self.assertEqual(self.call({"cwd": str(self.root)}, event, config_path=config)[1], {})

    def test_disabled_hooks_create_no_identity_files_or_state(self):
        config = self.write_config({"hooks": {"enabled": False}})
        state = self.root / "disabled-state"
        before = set(self.root.rglob("*"))
        for event in ("session-start", "SessionStart", "PreInvocation", "stop", "subagent-start"):
            with self.subTest(event=event):
                response = self.call(
                    {"cwd": str(self.root), "session_id": "disabled"}, event,
                    config_path=config, state_dir=state,
                )[1]
                self.assertEqual(response, {})
                self.assertFalse(state.exists())
        self.assertEqual(set(self.root.rglob("*")), before)
        config.write_text(json.dumps({"hooks": {"enabled": True, "rollover_enabled": False}}))
        self.call({"cwd": str(self.root), "session_id": "enabled"}, "session-start",
                  config_path=config, state_dir=state)
        self.assertIsNotNone(load_session_identity("enabled", state_dir=state))

    def test_shunt_disabled_in_config_allows_the_read(self):
        config = self.write_config({"shunt": {"enabled": False}})
        self.assertEqual(self.call(self.read(), config_path=config)[1], {})

    def test_rollover_disabled_skips_rollover_but_keeps_the_shunt(self):
        config = self.write_config({"hooks": {"rollover_enabled": False}})
        self.assertTrue(self.call(self.read(), config_path=config)[1])
        for event in ("stop", "subagent-start", "subagent-stop", "session-start"):
            with self.subTest(event=event), patch("ocx.universal_hook.harness_hooks.handle_rollover_event") as rollover:
                self.assertEqual(self.call({"cwd": str(self.root)}, event, config_path=config)[1], {})
                rollover.assert_not_called()

    def test_unreadable_config_fails_open_to_defaults(self):
        broken = self.root / "broken.json"
        broken.write_text("{nope", encoding="utf-8")
        self.assertTrue(self.call(self.read(), config_path=broken)[1])


class ExecutorAgyStopSemanticsTests(UniversalHookTests):
    """Native Antigravity Stop payloads through the real executor classifier."""

    ENV = {"OCX_ROLE": "executor", "OCX_PROJECT": "demo", "OCX_TASK_ID": "task-1"}

    def run_stop(self, **fields):
        from ocx import hooks
        real = hooks.process_hook_stdin
        actions = []

        def spy(raw, **kwargs):
            actions.append(real(raw, apply_action=lambda action: None, **{
                k: v for k, v in kwargs.items() if k != "apply_action"}))
            return actions[-1]

        payload = {"conversationId": "c1", "workspacePaths": [str(self.root)], **fields}
        with patch("ocx.hooks.process_hook_stdin", side_effect=spy) as process:
            result = self.call(payload, event="stop", env=dict(self.ENV))
        self.assertEqual(result, ("agy", {}))
        return process, actions

    def test_not_fully_idle_is_skipped(self):
        process, _ = self.run_stop(fullyIdle=False, terminationReason="NO_TOOL_CALL")
        process.assert_not_called()

    def test_error_terminations_become_failed(self):
        for reason in ("ERROR", "failed", "Crash", "TIMEOUT"):
            with self.subTest(reason=reason):
                process, actions = self.run_stop(fullyIdle=True, terminationReason=reason)
                sent = json.loads(process.call_args.args[0])
                self.assertEqual((sent["hook_event_name"], sent["reason"]), ("SessionEnd", "error"))
                self.assertEqual(actions[0].to_state, "failed")

    def test_cancellations_are_skipped(self):
        for reason in ("USER_CANCELED", "CANCELED", "cancelled", "INTERRUPTED"):
            with self.subTest(reason=reason):
                process, _ = self.run_stop(fullyIdle=True, terminationReason=reason)
                process.assert_not_called()

    def test_normal_completion_is_ready_to_merge(self):
        for fields in ({"fullyIdle": True, "terminationReason": "NO_TOOL_CALL"}, {"fullyIdle": True}):
            with self.subTest(fields=fields):
                process, actions = self.run_stop(**fields)
                self.assertEqual(json.loads(process.call_args.args[0])["hook_event_name"], "Stop")
                self.assertEqual(actions[0].to_state, "ready_to_merge")

    def test_claude_stop_is_not_affected_by_agy_fields(self):
        with patch("ocx.hooks.process_hook_stdin") as process:
            self.call({"session_id": "s", "terminationReason": "ERROR"}, event="stop",
                      harness="claude", env=dict(self.ENV))
        self.assertEqual(json.loads(process.call_args.args[0])["hook_event_name"], "Stop")


class HookCliDispatchTests(unittest.TestCase):
    """cli.main must accept and dispatch the new lifecycle events end to end."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="hook-cli-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def invoke(self, event, payload):
        from ocx import cli
        env = {"OCX_ROLE": "executor", "OCX_PROJECT": "demo", "OCX_TASK_ID": "task-1"}
        with patch.dict(os.environ, env), patch("ocx.cli._read_rollover_stdin", return_value=payload), \
                patch("ocx.hooks.process_hook_stdin") as process, \
                patch("ocx.harness_hooks.handle_rollover_event") as rollover:
            code = cli.main(["hook", "--event", event, "--db", str(self.root / "db.sqlite")])
        return code, process, rollover

    def test_session_end_and_notification_dispatch_to_executor_lifecycle(self):
        for event, name in (("session-end", "SessionEnd"), ("notification", "Notification")):
            with self.subTest(event=event):
                code, process, rollover = self.invoke(event, {"session_id": "s", "cwd": str(self.root)})
                self.assertEqual(code, 0)
                rollover.assert_not_called()
                process.assert_called_once()
                self.assertEqual(json.loads(process.call_args.args[0])["hook_event_name"], name)

if __name__ == "__main__":
    unittest.main()


class UnifiedLifecycleAndGuardrailTests(UniversalHookTests):
    """Executor lifecycle routing, guardrail ordering/fail-closed, and profile rollover settings."""

    def guard_cfg(self, **flags):
        from types import SimpleNamespace as NS
        spec = NS(secrets_enabled=False, git_enabled=False,
                  role_boundaries=NS(enabled=False), escalation_gate=NS(enabled=False))
        for key, value in flags.items():
            setattr(spec, key, value)
        return self.make_cfg(guardrails=spec)

    def make_cfg(self, **extra):
        from types import SimpleNamespace as NS
        from ocx.config import load_config
        base = load_config(None)
        return NS(hooks=base.hooks, shunt_enabled=base.shunt_enabled, override=base.override, **extra)

    def test_executor_lifecycle_routes_to_process_hook_stdin(self):
        for event, name in (("stop", "Stop"), ("session-end", "SessionEnd"), ("SessionEnd", "SessionEnd"),
                            ("notification", "Notification")):
            with self.subTest(event=event), patch("ocx.hooks.process_hook_stdin") as process, patch(
                "ocx.harness_hooks.handle_rollover_event",
            ) as rollover:
                env = {"OCX_ROLE": "executor", "OCX_PLANNER_PANE": "w1:p2"}
                result = self.call({"session_id": "s1"}, event=event, env=env)
                self.assertEqual(result, ("claude", {}))
                rollover.assert_not_called()
                raw = process.call_args.args[0]
                self.assertEqual(json.loads(raw)["hook_event_name"], name)
                self.assertEqual(process.call_args.kwargs["env"], env)
                self.assertEqual(process.call_args.kwargs["db_path"], self.database)

    def test_executor_lifecycle_keeps_explicit_event_name_and_fails_open(self):
        env = {"OCX_ROLE": "executor"}
        with patch("ocx.hooks.process_hook_stdin") as process:
            self.call({"hook_event_name": "Stop", "x": 1}, event="notification", env=env)
            self.assertEqual(json.loads(process.call_args.args[0])["hook_event_name"], "Stop")
        with patch("ocx.hooks.process_hook_stdin", side_effect=RuntimeError("boom")):
            self.assertEqual(self.call({}, event="stop", env=env), ("claude", {}))

    def test_non_executor_session_end_and_notification_do_nothing(self):
        with patch("ocx.hooks.process_hook_stdin") as process, patch(
            "ocx.harness_hooks.handle_rollover_event",
        ) as rollover:
            for event in ("session-end", "notification"):
                self.assertEqual(self.call({"session_id": "s"}, event=event)[1], {})
            process.assert_not_called()
            rollover.assert_not_called()

    def test_guardrail_denial_runs_first_for_executors_and_before_shunt(self):
        import sys
        import types
        from types import SimpleNamespace as NS
        module = types.ModuleType("pitloop.guardrails")
        calls = []

        def evaluate(payload, *, harness, cwd, spec):
            calls.append((harness, cwd, spec))
            return NS(action="deny")

        module.evaluate_guardrails = evaluate
        module.format_guardrail_response = lambda decision, harness: {"decision": "block", "reason": "guard"}
        cfg = self.guard_cfg(secrets_enabled=True)
        with patch.dict(sys.modules, {"pitloop.guardrails": module}), patch(
            "ocx.universal_hook._load_hook_config_checked", return_value=(cfg, None),
        ), patch("ocx.universal_hook.evaluate_pre_tool_use") as shunt:
            result = self.call(self.read(), env={"OCX_ROLE": "executor"})
            self.assertEqual(result, ("claude", {"decision": "block", "reason": "guard"}))
            shunt.assert_not_called()
            self.assertEqual(calls[0][0], "claude")
            self.assertIs(calls[0][2], cfg.guardrails)
            module.evaluate_guardrails = lambda *a, **k: NS(action="allow")
            self.assertEqual(self.call(self.read(), env={"OCX_ROLE": "executor"})[1], {})

    def test_guardrail_exception_fails_closed_only_for_security_checks(self):
        import sys
        import types
        module = types.ModuleType("pitloop.guardrails")

        def explode(*args, **kwargs):
            raise RuntimeError("bad rule")

        module.evaluate_guardrails = explode
        module.format_guardrail_response = lambda decision, harness: {}
        for harness, flag in (("claude", "secrets_enabled"), ("agy", "git_enabled")):
            cfg = self.guard_cfg(**{flag: True})
            with self.subTest(flag=flag), patch.dict(sys.modules, {"pitloop.guardrails": module}), patch(
                "ocx.universal_hook._load_hook_config_checked", return_value=(cfg, None),
            ):
                _, response = self.call(self.read(), harness=harness)
                self.assertIn("fail closed", response["reason"])
                self.assertEqual(response["decision"], "block" if harness == "claude" else "deny")
        from types import SimpleNamespace as NS
        cfg = self.guard_cfg(role_boundaries=NS(enabled=True))
        with patch.dict(sys.modules, {"pitloop.guardrails": module}), patch(
            "ocx.universal_hook._load_hook_config_checked", return_value=(cfg, None),
        ):
            self.assertEqual(self.call(self.small_read())[1], {})

    def small_read(self):
        return {"tool_name": "Read", "tool_input": {"file_path": self.small.name}}

    def test_protect_pool_panes_alone_denies_pool_pane_close_and_allows_exit(self):
        from ocx.schema import GuardrailsSpec
        cfg = self.make_cfg(guardrails=GuardrailsSpec(protect_pool_panes=True),
                            default_pool_tab="pool", default_pool_session="demo-session")

        def bash(command):
            return {"tool_name": "Bash", "tool_input": {"command": command}}

        with patch("ocx.universal_hook._load_hook_config_checked", return_value=(cfg, None)), patch(
            "ocx.guardrails._default_pool_panes", return_value={"w1:p32"},
        ) as inspect:
            harness, result = self.call(bash("herdr --session demo-session pane close w1:p32"))
            self.assertEqual(harness, "claude")
            output = result["hookSpecificOutput"]
            self.assertEqual(output["permissionDecision"], "deny")
            self.assertIn("pool_pane_protect", output["permissionDecisionReason"])
            inspect.assert_called_once_with("demo-session", "pool")
            inspect.reset_mock()
            self.assertEqual(self.call(bash("herdr --session demo-session pane run w1:p32 /exit"))[1], {})
            self.assertEqual(self.call(bash("git status"))[1], {})
            inspect.assert_not_called()

    def test_pool_pane_protect_fails_closed_on_guardrail_exception(self):
        cfg = self.guard_cfg(protect_pool_panes=True)
        payload = {"tool_name": "Bash", "tool_input": {"command": "herdr --session demo-session pane close w1:p32"}}
        with patch("ocx.universal_hook._load_hook_config_checked", return_value=(cfg, None)), patch(
            "ocx.guardrails.evaluate_guardrails", side_effect=RuntimeError("boom"),
        ):
            _, result = self.call(payload)
            self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn("pool-pane", result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_guardrails_absent_or_all_disabled_keep_standalone_behaviour(self):
        self.assertEqual(self.call(self.read())[1]["decision"], "block")
        cfg = self.guard_cfg()
        with patch("ocx.universal_hook._load_hook_config_checked", return_value=(cfg, None)):
            self.assertEqual(self.call(self.read())[1]["decision"], "block")
        cfg = self.guard_cfg(secrets_enabled=True)
        with patch("ocx.universal_hook._load_hook_config_checked", return_value=(cfg, None)):
            self.assertEqual(self.call(self.small_read())[1], {})  # module missing -> skipped

    def test_rollover_profile_settings_are_applied(self):
        from types import SimpleNamespace as NS
        cfg = self.make_cfg(rollover=NS(threshold_pct=33, extra_context_files=("notes.md",)))
        with patch("ocx.universal_hook._load_hook_config_checked", return_value=(cfg, None)), patch(
            "ocx.harness_hooks.handle_rollover_event", return_value={},
        ) as rollover:
            self.call({"session_id": "s"}, event="stop")
            self.assertEqual(rollover.call_args.kwargs["threshold_pct"], 33)
            self.assertEqual(rollover.call_args.kwargs["extra_context_files"], ("notes.md",))
            self.call({"session_id": "s"}, event="stop", threshold_pct=51)
            self.assertEqual(rollover.call_args.kwargs["threshold_pct"], 51)

    def test_rollover_profile_forwards_telemetry_and_handoff_settings(self):
        from types import SimpleNamespace as NS
        spec = NS(threshold_pct=40, extra_context_files=(), ctx_file_prefixes=("custom-ctx-",),
                  handoff_dirs=("docs/handoffs",), context_window_tokens=620000)
        with patch("ocx.universal_hook._load_hook_config_checked", return_value=(self.make_cfg(rollover=spec), None)), patch(
            "ocx.harness_hooks.handle_rollover_event", return_value={},
        ) as rollover:
            self.call({"session_id": "s"}, event="stop")
            kwargs = rollover.call_args.kwargs
            self.assertEqual(kwargs["ctx_file_prefixes"], ("custom-ctx-",))
            self.assertEqual(kwargs["handoff_dirs"], ("docs/handoffs",))
            self.assertEqual(kwargs["context_window_tokens"], 620000)
        bare = NS(threshold_pct=40, extra_context_files=(), ctx_file_prefixes=(),
                  handoff_dirs=(), context_window_tokens=0)
        with patch("ocx.universal_hook._load_hook_config_checked", return_value=(self.make_cfg(rollover=bare), None)), patch(
            "ocx.harness_hooks.handle_rollover_event", return_value={},
        ) as rollover:
            self.call({"session_id": "s"}, event="stop")
            for key in ("ctx_file_prefixes", "handoff_dirs", "context_window_tokens"):
                self.assertNotIn(key, rollover.call_args.kwargs)


class DelegateLifecycleIsolationTests(unittest.TestCase):
    def test_delegate_never_enters_parent_lifecycle_even_with_stale_task_markers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {"OCX_ROLE": "delegate", "OCX_TASK_ID": "parent", "HERDR_PANE_ID": "test:p1"}
            config = root / "config.json"
            config.write_text("{}")
            for event in ("session-start", "stop", "subagent-start", "subagent-stop", "notification",
                          "session-end", "user-prompt-submit", "pre-invocation"):
                with self.subTest(event=event), patch("ocx.universal_hook._run_executor_lifecycle") as executor, \
                        patch("ocx.universal_hook._record_planner_wait") as record, \
                        patch("ocx.universal_hook._clear_planner_wait_for_pane") as clear, \
                        patch("ocx.hooks.flush_pending_planner_pings") as flush, \
                        patch("ocx.harness_hooks.handle_rollover_event") as rollover:
                    _, response = handle_universal_hook(event, {"cwd": str(root), "session_id": "delegate"},
                        env=env, state_dir=root / "rollover", config_path=config)
                    self.assertEqual(response, {})
                    for call in (executor, record, clear, flush, rollover):
                        call.assert_not_called()
