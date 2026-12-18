"""Deterministic read guard, worker invocation, and SQLite telemetry tests."""

from pathlib import Path
import shlex
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from ocx.schema import SQLITE_DDL
from ocx.shunt import (ShuntError, build_bulk_read_command, count_file_lines,
                       evaluate_pre_tool_use, get_shunt_stats, get_shunt_summary,
                       format_shunt_denial, record_shunt_event, run_bulk_read)


class ShuntTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ocx-shunt-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.large = self.root / "large source.py"
        self.large.write_text("source line\n" * 401, encoding="utf-8")
        self.small = self.root / "small.py"
        self.small.write_text("small\n", encoding="utf-8")
        self.runner = Mock(return_value=subprocess.CompletedProcess([], 0, "answer\n", ""))

    def decision(self, tool_name="Read", **tool_input):
        return evaluate_pre_tool_use({"tool_name": tool_name, "tool_input": tool_input}, cwd=self.root)

    def test_agy_denial_prefers_native_async_worker(self):
        decision = evaluate_pre_tool_use({"toolCall": {"name": "read_file", "args": {"Path": str(self.large)}}})
        response = format_shunt_denial(decision, "agy")
        self.assertEqual(response, {
            "decision": "deny",
            "reason": "Whole-file read has 401 lines. Use invoke_subagent(TypeName='research', Model='flash_lite') "
                      "or pitloop_delegate (MCP) to answer a focused question. "
                      "For a specific section, pass StartLine/EndLine.",
        })
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                response = format_shunt_denial(decision, harness)
                self.assertIn("pitloop delegate-run --class bulk-read", response["reason"])
                self.assertNotIn("invoke_subagent", response["reason"])

    def test_count_empty_newline_and_final_unterminated_line(self):
        for content, expected in ((b"", 0), (b"one", 1), (b"one\n", 1), (b"one\ntwo", 2), (b"one\r\ntwo\r\n", 2)):
            with self.subTest(content=content):
                self.small.write_bytes(content)
                self.assertEqual(count_file_lines(self.small), expected)

    def test_count_missing_directory_binary_and_oversize_are_unknown(self):
        self.assertIsNone(count_file_lines(self.root / "missing"))
        self.assertIsNone(count_file_lines(self.root))
        self.assertIsNone(count_file_lines(self.large, max_bytes=2))
        self.small.write_bytes(b"hello\0world")
        self.assertIsNone(count_file_lines(self.small))
        with patch.object(Path, "open", side_effect=PermissionError("unreadable")):
            self.assertIsNone(count_file_lines(self.large))

    def test_count_exact_byte_limit(self):
        self.small.write_bytes(b"one\ntwo")
        self.assertEqual(count_file_lines(self.small, max_bytes=7), 2)
        self.assertIsNone(count_file_lines(self.small, max_bytes=6))

    def test_large_read_redirect_quotes_path_and_explains_edit_escape(self):
        decision = self.decision(file_path=self.large.name)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.action, "block_redirect")
        self.assertEqual(decision.line_count, 401)
        self.assertEqual(decision.file_path, str(self.large))
        self.assertIn("offset/limit", decision.reason)
        self.assertIn("understanding", decision.reason)
        self.assertEqual(shlex.split(decision.redirect_command), [
            "pitloop", "bulk-read", "--question", "<your question>", "--paths", str(self.large)])

    def test_targeted_reads_always_pass_including_offset_zero(self):
        for targeting in ({"offset": 0}, {"offset": 100}, {"limit": 10}, {"limit": 0}, {"offset": 1, "limit": 20}):
            with self.subTest(targeting=targeting), patch("ocx.shunt.count_file_lines") as counter:
                decision = self.decision(file_path=str(self.large), **targeting)
                self.assertTrue(decision.allowed)
                self.assertEqual(decision.reason, "targeted read with offset/limit")
                counter.assert_not_called()
        self.assertFalse(self.decision(file_path=str(self.large), offset=None, limit=None).allowed)

    def test_equal_threshold_small_missing_and_binary_reads_pass(self):
        self.large.write_text("line\n" * 400)
        self.assertTrue(self.decision(file_path=str(self.large)).allowed)
        self.assertTrue(self.decision(file_path=str(self.small)).allowed)
        self.assertTrue(self.decision(file_path="missing").allowed)
        self.small.write_bytes(b"\0" + b"line\n" * 500)
        self.assertTrue(self.decision(file_path=str(self.small)).allowed)

    def test_disabled_and_malformed_payloads_pass(self):
        with patch("ocx.shunt.count_file_lines") as counter:
            self.assertTrue(evaluate_pre_tool_use({"tool_name": "Read", "tool_input": {"file_path": str(self.large)}}, enabled=False).allowed)
            counter.assert_not_called()
        for payload in (None, [], {}, {"tool_name": []}, {"tool_name": "Read", "tool_input": []},
                        {"tool_name": "Read", "tool_input": "invalid"}, {"tool_name": "Read", "tool_input": {"file_path": 2}}):
            with self.subTest(payload=payload):
                self.assertTrue(evaluate_pre_tool_use(payload).allowed)

    def test_edits_writes_search_and_other_tools_always_pass(self):
        for tool_name in ("Edit", "Write", "MultiEdit", "Grep", "Glob", "Other"):
            with self.subTest(tool_name=tool_name):
                self.assertTrue(self.decision(tool_name, file_path=str(self.large)).allowed)

    def test_plain_cat_and_cat_options_redirect_large_file(self):
        for command in (f"cat {shlex.quote(str(self.large))}", f"cat -n -- {shlex.quote(self.large.name)}", f"/bin/cat {shlex.quote(str(self.large))}"):
            with self.subTest(command=command):
                self.assertFalse(self.decision("Bash", command=command).allowed)
        self.assertTrue(self.decision("Bash", command=f"cat {self.small}").allowed)

    def test_targeted_and_compound_shell_commands_always_pass(self):
        quoted = shlex.quote(str(self.large))
        for command in (f"cat {quoted} | grep foo", f"cat {quoted} > output", f"cat {quoted} && true",
                        f"cat {quoted}; true", f"cat {quoted} || true", f"rg foo {quoted}",
                        f"sed -n '1,20p' {quoted}", f"head {quoted}", f"tail {quoted}",
                        f"cat {quoted}\ntrue", "cat 'unterminated", "cat -", ""):
            with self.subTest(command=command):
                self.assertTrue(self.decision("Bash", command=command).allowed)

    def test_relative_read_and_default_cwd(self):
        with patch("ocx.shunt.Path.cwd", return_value=self.root):
            decision = evaluate_pre_tool_use({"tool_name": "Read", "tool_input": {"file_path": self.large.name}})
        self.assertFalse(decision.allowed)

    def test_redirect_handles_apostrophes_and_shell_metacharacters_literally(self):
        unusual = self.root / "source's $(literal).py"
        unusual.write_text("line\n" * 401)
        decision = self.decision(file_path=str(unusual))
        self.assertFalse(decision.allowed)
        self.assertEqual(shlex.split(decision.redirect_command)[-1], str(unusual))

    def test_worker_command_disables_settings_tools_and_mcp(self):
        self.assertEqual(build_bulk_read_command("question", worker_model="worker-model"), [
            "claude", "-p", "--model", "worker-model", "--setting-sources", "", "--tools", "", "--strict-mcp-config", "question"])

    def test_bulk_read_wraps_files_and_reports_savings_and_duration(self):
        with patch("ocx.shunt.time.perf_counter", side_effect=[1.0, 1.125]):
            result = run_bulk_read("Find the symbol", [self.large, self.small], runner=self.runner)
        total_chars = len(self.large.read_text()) + len(self.small.read_text())
        self.assertEqual(result, {"answer": "answer", "worker_model": "claude-haiku-4-5",
            "files": [str(self.large), str(self.small)], "line_count": 402,
            "raw_est_tokens": total_chars // 4, "summary_tokens": 1,
            "tokens_saved": total_chars // 4 - 1, "duration_ms": 125})
        command = self.runner.call_args.args[0]
        self.assertIn(f'<file path="{self.large}">\nsource line', command[-1])
        self.assertIn("</file>", command[-1])
        self.assertIn("exact symbol/section names", command[-1])
        self.assertIn("Find the symbol", command[-1])
        self.assertEqual(self.runner.call_args.kwargs, {"capture_output": True, "text": True, "check": False, "timeout": 60.0})

    def test_bulk_read_truncates_and_replaces_invalid_utf8(self):
        self.small.write_bytes(b"abc\xffdefgh")
        result = run_bulk_read("question", [self.small], max_chars_per_file=5, worker_model="worker-model", runner=self.runner)
        prompt = self.runner.call_args.args[0][-1]
        self.assertIn("abc�d", prompt)
        self.assertNotIn("efgh", prompt)
        self.assertEqual(result["raw_est_tokens"], 1)
        self.assertEqual(result["worker_model"], "worker-model")

    def test_bulk_read_resolves_default_runner_at_call_time(self):
        with patch("ocx.shunt.subprocess.run", self.runner):
            self.assertEqual(run_bulk_read("question", [self.small])["answer"], "answer")
        self.runner.assert_called_once()

    def test_bulk_read_rejects_empty_inputs_and_invalid_budgets(self):
        for question, paths, options in (("", [self.small], {}), (" ", [self.small], {}),
                                        ("question", [], {}), ("question", str(self.small), {}),
                                        ("question", [self.small], {"max_chars_per_file": 0}),
                                        ("question", [self.small], {"timeout_sec": 0}),
                                        ("question", [self.small], {"timeout_sec": float("nan")})):
            with self.subTest(question=question, paths=paths, options=options):
                with self.assertRaises(ValueError):
                    run_bulk_read(question, paths, runner=self.runner, **options)
        self.runner.assert_not_called()

    def test_bulk_read_file_and_subprocess_failures_raise_shunt_error(self):
        with self.assertRaises(ShuntError):
            run_bulk_read("question", [self.root / "missing"], runner=self.runner)
        self.runner.assert_not_called()
        for error in (OSError("missing CLI"), subprocess.TimeoutExpired("worker", 1), subprocess.CalledProcessError(2, "worker")):
            with self.subTest(error=error):
                runner = Mock(side_effect=error)
                with self.assertRaises(ShuntError):
                    run_bulk_read("question", [self.small], runner=runner)
        runner = Mock(return_value=subprocess.CompletedProcess([], 3, "", "worker failed"))
        with self.assertRaisesRegex(ShuntError, "3: worker failed"):
            run_bulk_read("question", [self.small], runner=runner)

    def test_summary_larger_than_input_never_has_negative_savings(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "answer" * 100, ""))
        self.assertEqual(run_bulk_read("question", [self.small], runner=runner)["tokens_saved"], 0)


class ShuntTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)
        self.connection.executescript(SQLITE_DDL)

    def test_empty_stats(self):
        self.assertEqual(get_shunt_stats(self.connection), {"pass": 0, "block_redirect": 0, "bulk_read": 0, "tokens_saved": 0, "avg_duration_ms": 0.0})

    def test_persistence_counts_sums_bulk_mean_and_since_filter(self):
        for action, saved, duration in (("pass", 0, 9000), ("block_redirect", 0, 8000),
                                         ("bulk_read", 1000, 100), ("bulk_read", 2000, 300)):
            event_id = record_shunt_event(self.connection, action=action, tool_name="Read",
                file_path="source.py", line_count=401, worker_model="worker-model", raw_est_tokens=3000,
                summary_tokens=100, tokens_saved=saved, duration_ms=duration,
                project="repo-alpha", task_id="task-001", now_iso="2026-12-01T12:00:00Z")
            self.assertGreater(event_id, 0)
        summary = get_shunt_stats(self.connection)
        self.assertEqual(summary, {"pass": 1, "block_redirect": 1, "bulk_read": 2, "tokens_saved": 3000, "avg_duration_ms": 200.0})
        self.assertEqual(get_shunt_summary(self.connection), summary)
        self.assertEqual(get_shunt_stats(self.connection, since="2026-12-02")["bulk_read"], 0)
        self.assertEqual(get_shunt_stats(self.connection, since="2026-12-01")["bulk_read"], 2)
        row = self.connection.execute("SELECT project, task_id, line_count FROM shunt_events WHERE shunt_id = ?", (event_id,)).fetchone()
        self.assertEqual(row, ("repo-alpha", "task-001", 401))

    def test_default_timestamp_and_invalid_action(self):
        record_shunt_event(self.connection, action="pass", tool_name="Read")
        timestamp = self.connection.execute("SELECT ts FROM shunt_events").fetchone()[0]
        self.assertTrue(timestamp.endswith("Z"))
        with self.assertRaises(ValueError):
            record_shunt_event(self.connection, action="invalid", tool_name="Read")


if __name__ == "__main__":
    unittest.main()
