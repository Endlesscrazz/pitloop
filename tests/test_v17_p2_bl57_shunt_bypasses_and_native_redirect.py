"""BL-57: cumulative read cap, large shell reads, and native cheap-reader redirects."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import shlex
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from pitloop.schema import SQLITE_DDL
from pitloop.shunt import (consume_pending_shunt_redirect, evaluate_pre_tool_use, format_shunt_denial,
                           record_shunt_event)
from pitloop.tokens import get_today_telemetry
from pitloop.universal_hook import handle_universal_hook
from tests.test_guardrails_profile_separation import PARITY_RULES_TOML

SESSION = "sample-session"
HAIKU = {"tool_name": "Agent", "tool_input": {"subagent_type": "Explore", "model": "haiku", "prompt": "Find it"}}
FLASH = {"toolCall": {"name": "invoke_subagent",
                      "args": {"TypeName": "research", "Model": "flash_lite", "Prompt": "Find it"}}}


def setUpModule():
    temporary = tempfile.TemporaryDirectory(prefix="bl57-profiles-")
    unittest.addModuleCleanup(temporary.cleanup)
    root = Path(temporary.name)
    environment = patch.dict(os.environ, {
        "PITLOOP_PROFILES_PATH": str(root / "profiles.toml"), "OCX_CONFIG_PATH": str(root / "config.json"),
    })
    environment.start()
    unittest.addModuleCleanup(environment.stop)
    os.environ.pop("PITLOOP_PROFILE", None)


class Bl57Case(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="bl57-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "state"
        self.state_file = self.state / "shunt" / f"{SESSION}.json"
        self.large = self.make_file("large source.py", 1000)

    def make_file(self, name, lines):
        path = self.root / name
        path.write_text("source line\n" * lines, encoding="utf-8")
        return path

    def evaluate(self, payload, **options):
        settings = {"cwd": self.root, "session_id": SESSION, "state_dir": self.state}
        settings.update(options)
        return evaluate_pre_tool_use(payload, **settings)

    def read(self, path=None, **bounds):
        return {"tool_name": "Read", "tool_input": {"file_path": str(path or self.large), **bounds}}

    def agy_read(self, path=None, tool="read_file", **bounds):
        return {"toolCall": {"name": tool, "args": {"Path": str(path or self.large), **bounds}}}

    def shell(self, command, path=None):
        quoted = shlex.quote(str(path or self.large))
        return {"tool_name": "Bash", "tool_input": {"command": command.replace("FILE", quoted)}}

    def stored_lines(self, path=None):
        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        return state["lines"].get(str(path or self.large))


class CumulativeCapTests(Bl57Case):
    def assert_cumulative(self, decision, total):
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.action, "block_redirect")
        self.assertEqual(decision.line_count, total)
        self.assertIn("cumulative", decision.reason)

    def test_second_chunk_blocks_and_other_files_and_sessions_stay_open(self):
        other = self.make_file("other.py", 1000)
        with patch("pitloop.shunt.count_file_lines") as counter:
            self.assertTrue(self.evaluate(self.read(offset=1, limit=250)).allowed)
            self.assert_cumulative(self.evaluate(self.read(offset=251, limit=250)), 500)
            self.assertTrue(self.evaluate(self.read(other, offset=1, limit=250)).allowed)
            self.assertTrue(self.evaluate(self.read(limit=250), session_id="another").allowed)
            counter.assert_not_called()
        # A refused chunk is not charged, so the exact remainder still passes.
        self.assertEqual(self.stored_lines(), 250)
        self.assertTrue(self.evaluate(self.read(offset=251, limit=150)).allowed)
        self.assert_cumulative(self.evaluate(self.read(offset=401, limit=1)), 401)

    def test_agy_chunks_share_the_cap(self):
        with patch("pitloop.shunt.count_file_lines") as counter:
            self.assertTrue(self.evaluate(self.agy_read(StartLine=1, EndLine=250)).allowed)
            self.assert_cumulative(self.evaluate(self.agy_read(StartLine=251, EndLine=500)), 500)
            self.assert_cumulative(self.evaluate(self.agy_read(tool="view_file", EndLine=151)), 401)
            counter.assert_not_called()

    def test_single_oversized_chunk_blocks(self):
        for payload in (self.read(offset=1, limit=500), self.read(limit="500"),
                        self.agy_read(StartLine=1, EndLine=500), self.agy_read(EndLine=500)):
            with self.subTest(payload=payload):
                self.assert_cumulative(self.evaluate(payload), 500)

    def test_open_ended_reads_charge_the_remaining_lines(self):
        half = len("source line\n") * 500
        for number, (payload, expected) in enumerate((
            (self.read(offset=1), 1000), (self.read(offset=601), 400), (self.read(offset=600), 401),
            (self.agy_read(StartLine=901), 100), (self.agy_read(StartLine=5000), 0),
            (self.agy_read(ByteOffset=half), 500), (self.read(self.root / "missing", offset=1), 0),
        )):
            with self.subTest(payload=payload):
                session = f"open-{number}"
                decision = self.evaluate(payload, session_id=session)
                if expected > 400:
                    self.assert_cumulative(decision, expected)
                else:
                    self.assertTrue(decision.allowed)
                    path = self.state / "shunt" / f"{session}.json"
                    stored = json.loads(path.read_text())["lines"] if path.exists() else {}
                    self.assertEqual(sum(stored.values()), expected)

    def test_untracked_reads_keep_the_legacy_pass_without_counting(self):
        for options in ({"session_id": None}, {"session_id": ""}, {"state_dir": None}):
            for payload, reason in ((self.read(offset=1, limit=900), "targeted read with offset/limit"),
                                    (self.agy_read(StartLine=1), "targeted read with line/byte bounds")):
                with self.subTest(options=options, reason=reason), \
                        patch("pitloop.shunt.count_file_lines") as counter:
                    decision = self.evaluate(payload, **options)
                    self.assertTrue(decision.allowed)
                    self.assertEqual(decision.reason, reason)
                    counter.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_corrupt_state_fails_open_and_heals(self):
        self.state_file.parent.mkdir(parents=True)
        for content in (b"{broken", b"\xff\xfe", b"[]", b'{"lines": 7}',
                        json.dumps({"lines": {str(self.large): "many"}}).encode()):
            with self.subTest(content=content):
                self.state_file.write_bytes(content)
                self.assertTrue(self.evaluate(self.read(limit=250)).allowed)
                self.assertEqual(self.stored_lines(), 250)
        self.state_file.write_bytes(b'{"last_blocked": {"file_path": 3}}')
        self.assertIsNone(consume_pending_shunt_redirect(SESSION, self.state))

    def test_unwritable_state_fails_open_but_keeps_stateless_blocks(self):
        self.state.write_text("a file where the directory should be")
        for _ in range(3):
            self.assertTrue(self.evaluate(self.read(limit=250)).allowed)
        self.assertFalse(self.evaluate(self.read()).allowed)
        self.assertFalse(self.evaluate(self.shell("head -n 500 FILE")).allowed)
        self.assertIsNone(consume_pending_shunt_redirect(SESSION, self.state))

    def test_session_id_cannot_escape_the_state_directory(self):
        self.assertTrue(self.evaluate(self.read(limit=250), session_id="../../escape").allowed)
        self.assertFalse(self.evaluate(self.read(limit=250), session_id="../../escape").allowed)
        self.assertTrue(self.evaluate(self.read(limit=250), session_id="..").allowed)
        self.assertEqual({path.parent for path in self.root.rglob("*escape*")}, {self.state / "shunt"})

    def test_parallel_chunks_never_lose_a_count(self):
        with ThreadPoolExecutor(max_workers=16) as pool:
            decisions = list(pool.map(lambda _: self.evaluate(self.read(limit=20)), range(40)))
        self.assertEqual(sum(decision.allowed for decision in decisions), 20)
        self.assertEqual(self.stored_lines(), 400)

    def test_parallel_consumers_credit_one_blocked_read_once(self):
        self.assertFalse(self.evaluate(self.read()).allowed)
        with ThreadPoolExecutor(max_workers=16) as pool:
            pending = list(pool.map(lambda _: consume_pending_shunt_redirect(SESSION, self.state), range(32)))
        self.assertEqual(sum(item is not None for item in pending), 1)


class ShellReadTests(Bl57Case):
    def setUp(self):
        super().setUp()
        self.large = self.make_file("shell source.py", 600)

    def test_large_reads_block_with_and_without_a_session(self):
        for command in ("head -n 500 FILE", "head -n500 FILE", "head -500 FILE", "head -n -10 FILE",
                        "head -qn 500 FILE", "head --lines=500 FILE", "/usr/bin/head -n 500 -- FILE",
                        "tail -n 500 FILE", "tail -n500 FILE", "tail -500 FILE", "tail -n +10 FILE",
                        "sed -n '1,500p' FILE", "sed -n '1,$p' FILE", "sed -n -e '1,300p' -e '301,600p' FILE",
                        "sed -ne '1,500p' FILE", "sed -n '1,+499p' FILE", "sed -n p FILE", "sed '' FILE"):
            for options in ({}, {"session_id": None, "state_dir": None}):
                with self.subTest(command=command, options=options):
                    decision = self.evaluate(self.shell(command), **options)
                    self.assertEqual(decision.action, "block_redirect")
                    self.assertEqual(decision.line_count, 600)
                    self.assertNotIn("cumulative", decision.reason)

    def test_small_reads_and_in_place_edits_pass(self):
        for number, command in enumerate((
            "head FILE", "head -n 20 FILE", "head -20 FILE", "head -n -590 FILE", "head -c 90 FILE",
            "head -n nonsense FILE", "head -n", "tail FILE", "tail -n 30 FILE", "tail -n +580 FILE",
            "sed -n '1,20p' FILE", "sed -n '590,$p' FILE", "sed -n 5p FILE", "sed", "sed -n",
            "sed -i '' 's/a/b/' FILE", "sed -i.bak 's/a/b/' FILE", "sed -i '' FILE", "sed '' -i FILE",
            "sed -Ei '' FILE", "sed -n -i '1,500p' FILE", "sed --in-place '' FILE",
            "sed --in-place=.bak '' FILE", "head -n 500 FILE | grep x", "tail -n 500 FILE > out",
        )):
            with self.subTest(command=command):
                self.assertTrue(self.evaluate(self.shell(command), session_id=f"small-{number}").allowed)

    def test_requests_beyond_a_small_file_pass(self):
        small = self.make_file("small.py", 300)
        self.assertTrue(self.evaluate(self.shell("head -n 5000 FILE", small)).allowed)
        self.assertEqual(self.stored_lines(small), 300)
        self.assertTrue(self.evaluate(self.shell("sed '' FILE", self.root / "missing")).allowed)

    def test_shell_and_native_reads_share_the_cumulative_cap(self):
        self.assertTrue(self.evaluate(self.shell("head -n 250 FILE")).allowed)
        decision = self.evaluate(self.shell("tail -n 250 FILE"))
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.line_count, 500)
        self.assertIn("cumulative", decision.reason)
        self.assertFalse(self.evaluate(self.read(offset=251, limit=250)).allowed)
        self.assertTrue(self.evaluate(self.shell("sed -n '251,400p' FILE")).allowed)
        self.assertFalse(self.evaluate(self.shell("sed -n '401,402p' FILE")).allowed)


class DenialTextTests(Bl57Case):
    def reasons(self, payload, **options):
        decision = self.evaluate(payload)
        self.assertFalse(decision.allowed)
        return {harness: format_shunt_denial(decision, harness, **options)["reason"]
                for harness in ("claude", "agy", "codex")}

    def test_whole_file_text_per_harness(self):
        self.assertEqual(self.reasons(self.read(), min_lines=400), {
            "claude": "Whole-file read has 1000 lines. Use Agent(subagent_type='Explore', model='haiku') "
                      "(preferred), pitloop_delegate (MCP), or pitloop delegate-run --class bulk-read "
                      "to answer a focused question. For a specific section, pass offset/limit.",
            "agy": "Whole-file read has 1000 lines. Use invoke_subagent(TypeName='research', Model='flash_lite') "
                   "or pitloop_delegate (MCP) to answer a focused question. "
                   "For a specific section, pass StartLine/EndLine.",
            "codex": "Whole-file read has 1000 lines. Use pitloop_delegate (MCP) or "
                     "pitloop delegate-run --class bulk-read to answer a focused question. "
                     "For a specific section, pass offset/limit.",
        })

    def test_cumulative_text_keeps_each_redirect(self):
        hints = {"claude": "Agent(subagent_type='Explore', model='haiku')",
                 "agy": "invoke_subagent(TypeName='research', Model='flash_lite')", "codex": "pitloop_delegate"}
        for options, prefix in (({"min_lines": 400}, "Cumulative reads on this file reached 500 lines (cap 400). Use "),
                                ({}, "Cumulative reads on this file reached 500 lines. Use ")):
            for harness, reason in self.reasons(self.read(limit=500), **options).items():
                with self.subTest(harness=harness, options=options):
                    self.assertTrue(reason.startswith(prefix), reason)
                    self.assertIn(hints[harness], reason)


class HookTests(Bl57Case):
    def setUp(self):
        super().setUp()
        self.large = self.make_file("hook source.py", 800)
        self.database = self.root / "pitloop.db"
        with closing(sqlite3.connect(self.database)) as connection:
            connection.executescript(SQLITE_DDL)

    def hook(self, payload, **options):
        settings = {"cwd": self.root, "env": {}, "db_path": self.database, "state_dir": self.state}
        settings.update(options)
        key = "conversationId" if "toolCall" in payload else "session_id"
        return handle_universal_hook("pre-tool", {key: SESSION, **payload}, **settings)[1]

    def config(self, **sections):
        path = self.root / "config.json"
        path.write_text(json.dumps(sections), encoding="utf-8")
        return path

    def credits(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(
                "SELECT * FROM shunt_events WHERE action = 'native_subagent_redirect'")]

    def test_default_state_directory_enforces_the_cap(self):
        with patch("pitloop.harness_hooks.default_rollover_state_dir", return_value=self.state):
            self.assertEqual(self.hook(self.read(offset=1, limit=250), state_dir=None), {})
            response = self.hook(self.read(offset=251, limit=250), state_dir=None)
        self.assertEqual(response["decision"], "block")
        self.assertIn("reached 500 lines (cap 400)", response["reason"])
        self.assertEqual(self.stored_lines(), 250)

    def test_config_threshold_applies_unless_the_caller_overrides_it(self):
        config = self.config(shunt={"min_lines": 100})
        self.assertIn("(cap 100)", self.hook(self.read(limit=150), config_path=config)["reason"])
        self.assertEqual(self.hook(self.read(limit=150), config_path=config, min_lines=200), {})

    def test_missing_session_never_touches_disk(self):
        with patch("pitloop.harness_hooks.default_rollover_state_dir") as default:
            self.assertEqual(self.hook({**self.read(limit=900), "session_id": ""}, state_dir=None), {})
            default.assert_not_called()

    def test_native_redirect_earns_credit_once(self):
        size = self.large.stat().st_size
        for name, read, spawn, tool, model in (
            ("claude", self.read(), HAIKU, "Agent", "haiku"),
            ("agy", self.agy_read(), FLASH, "invoke_subagent", "flash_lite"),
        ):
            with self.subTest(harness=name):
                before = len(self.credits())
                self.assertIn(self.hook(read)["decision"], ("block", "deny"))
                self.assertEqual(self.hook(spawn), {})
                self.assertEqual(self.hook(spawn), {})
                rows = self.credits()[before:]
                self.assertEqual(len(rows), 1)
                expected = {"tool_name": tool, "worker_model": model, "file_path": str(self.large),
                            "line_count": 800, "raw_est_tokens": size // 4, "summary_tokens": 500,
                            "tokens_saved": size // 4 - 500}
                self.assertEqual({key: rows[0][key] for key in expected}, expected)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(get_today_telemetry(connection).shunt_tokens_saved, 2 * (size // 4 - 500))

    def test_cumulative_and_shell_blocks_also_earn_credit(self):
        for payload in (self.read(limit=500), self.shell("head -n 500 FILE")):
            self.assertEqual(self.hook(payload)["decision"], "block")
            self.assertEqual(self.hook({**HAIKU, "tool_name": "Task"}), {})
        self.assertEqual([row["line_count"] for row in self.credits()], [500, 800])

    def test_other_spawns_leave_the_pending_read(self):
        self.assertEqual(self.hook(self.read())["decision"], "block")
        for tool_input in ({"subagent_type": "Explore", "model": "sonnet"}, {"subagent_type": "Explore"},
                           {"subagent_type": "general-purpose", "model": "haiku"}):
            self.assertEqual(self.hook({"tool_name": "Agent", "tool_input": tool_input}), {})
        for args in ({"TypeName": "research", "Model": "pro"}, {"TypeName": "self", "Model": "flash"}):
            self.assertEqual(self.hook({"toolCall": {"name": "invoke_subagent", "args": args}}), {})
        self.assertEqual(self.hook(HAIKU, env={"OCX_ROLE": "executor"}), {})
        self.assertEqual(self.credits(), [])
        self.assertIsNotNone(consume_pending_shunt_redirect(SESSION, self.state))

    def test_guardrail_denied_spawn_earns_nothing(self):
        (self.root / "guardrail_rules.toml").write_text(PARITY_RULES_TOML, encoding="utf-8")
        config = self.config(guardrails={"subagent_tier_enabled": True})
        self.assertEqual(self.hook(self.read(), config_path=config)["decision"], "block")
        denied = {"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose", "model": "opus"}}
        response = self.hook(denied, config_path=config)
        self.assertEqual(response["hookSpecificOutput"]["permissionDecision"], "deny")
        # A cheap reader that a guardrail refuses must not use up the pending read either.
        refusal = {"decision": "block", "reason": "refused"}
        with patch("pitloop.universal_hook._guardrail_response", return_value=refusal):
            self.assertEqual(self.hook(HAIKU), refusal)
        self.assertEqual(self.credits(), [])
        self.assertEqual(self.hook(HAIKU, config_path=config), {})
        self.assertEqual(len(self.credits()), 1)

    def test_subagent_calls_stay_outside_the_parent_session(self):
        self.assertEqual(self.hook(self.read(limit=250)), {})
        self.assertEqual(self.hook(self.read())["decision"], "block")
        before = self.state_file.read_bytes()
        worker = {"agent_id": "worker-1", "agent_type": "Explore"}
        for offset in (1, 251, 501):
            self.assertEqual(self.hook({**self.read(offset=offset, limit=250), **worker}), {})
        self.assertEqual(self.hook({**self.read(), **worker})["decision"], "block")
        self.assertEqual(self.hook({**HAIKU, **worker}), {})
        self.assertEqual(self.credits(), [])
        self.assertEqual(self.state_file.read_bytes(), before)
        self.assertEqual(self.hook(HAIKU), {})
        self.assertEqual(len(self.credits()), 1)

    def test_missing_database_does_not_break_the_redirect(self):
        missing = self.root / "absent.db"
        self.assertEqual(self.hook(self.read(), db_path=missing)["decision"], "block")
        self.assertEqual(self.hook(HAIKU, db_path=missing), {})
        self.assertFalse(missing.exists())

    def test_record_shunt_event_still_rejects_unknown_actions(self):
        with closing(sqlite3.connect(self.database)) as connection:
            with self.assertRaises(ValueError):
                record_shunt_event(connection, action="other", tool_name="Read")


if __name__ == "__main__":
    unittest.main()
