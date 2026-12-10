"""Herdr bridge tests with synthetic CLI responses."""

import json
import subprocess
import unittest
from unittest.mock import Mock

from ocx.herdr import (
    release_executor_pool_pane,
    split_executor_pool_pane,
    read_agent_output,
    send_agent_prompt,
    extract_worktree_identity,
    focus_pane,
    list_herdr_agents,
    parse_herdr_agents,
)


def agent_item(**changes):
    item = {
        "pane_id": "w1:p39",
        "agent": "claude",
        "agent_status": "working",
        "cwd": "/work/repo-alpha",
        "foreground_cwd": "/work/repo-alpha/.claude/worktrees/task-001",
        "workspace_id": "w1",
        "tab_id": "w1:t1",
        "focused": False,
        "terminal_title_stripped": "repo-alpha task-001",
    }
    return {**item, **changes}


def response(items):
    return json.dumps({"id": "cli:agent:list", "result": {"agents": items}})


class ParseHerdrTests(unittest.TestCase):
    def test_real_v093_shape_and_foreground_cwd(self):
        agents = parse_herdr_agents(response([agent_item()]))
        self.assertEqual(len(agents), 1)
        agent = agents[0]
        self.assertEqual(agent.pane_id, "w1:p39")
        self.assertEqual(agent.cwd, "/work/repo-alpha/.claude/worktrees/task-001")
        self.assertEqual((agent.agent, agent.agent_status), ("claude", "working"))
        self.assertEqual((agent.workspace_id, agent.tab_id), ("w1", "w1:t1"))
        self.assertFalse(agent.focused)
        self.assertEqual(agent.title, "repo-alpha task-001")

    def test_missing_or_bad_foreground_uses_cwd(self):
        for foreground in (None, "", " ", 12, []):
            with self.subTest(foreground=foreground):
                agents = parse_herdr_agents(response([agent_item(foreground_cwd=foreground)]))
                self.assertEqual(agents[0].cwd, "/work/repo-alpha")

    def test_missing_foreground_key_uses_cwd(self):
        item = agent_item()
        del item["foreground_cwd"]
        self.assertEqual(parse_herdr_agents(response([item]))[0].cwd, "/work/repo-alpha")

    def test_invalid_json_and_envelopes_are_empty(self):
        for raw_json in (
            "", "{", "null", "[]", "123", "{}", '{"result": null}',
            '{"result": []}', '{"result": {"agents": {}}}',
        ):
            with self.subTest(raw_json=raw_json):
                self.assertEqual(parse_herdr_agents(raw_json), [])

    def test_bad_items_do_not_hide_valid_agents(self):
        invalid_items = [
            None, 42, [], {},
            agent_item(pane_id=""), agent_item(pane_id=None),
            agent_item(agent=23), agent_item(agent_status=[]),
            agent_item(cwd=None, foreground_cwd=None),
        ]
        agents = parse_herdr_agents(response(invalid_items + [agent_item()]))
        self.assertEqual([agent.pane_id for agent in agents], ["w1:p39"])

    def test_optional_fields_have_safe_defaults(self):
        item = agent_item(
            workspace_id=None, tab_id=9, focused="false", terminal_title_stripped=[]
        )
        agent = parse_herdr_agents(response([item]))[0]
        self.assertEqual((agent.workspace_id, agent.tab_id, agent.title), ("", "", ""))
        self.assertFalse(agent.focused)

    def test_focused_true_is_preserved(self):
        self.assertTrue(parse_herdr_agents(response([agent_item(focused=True)]))[0].focused)


class HerdrCommandTests(unittest.TestCase):
    def test_list_command_and_timeout(self):
        runner = Mock(return_value=subprocess.CompletedProcess(
            [], 0, stdout=response([agent_item()]), stderr=""
        ))
        self.assertEqual(len(list_herdr_agents(2.5, runner=runner)), 1)
        runner.assert_called_once_with(
            ["herdr", "agent", "list"], capture_output=True, text=True, timeout=2.5
        )

    def test_list_failures_are_empty(self):
        for error in (
            FileNotFoundError("missing"),
            subprocess.TimeoutExpired("herdr", 1.5),
            OSError("unavailable"),
            subprocess.SubprocessError("failed"),
        ):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(list_herdr_agents(runner=Mock(side_effect=error)), [])

    def test_list_nonzero_or_bad_json_is_empty(self):
        for returncode, stdout in ((1, response([agent_item()])), (0, "invalid")):
            with self.subTest(returncode=returncode):
                runner = Mock(return_value=subprocess.CompletedProcess(
                    [], returncode, stdout=stdout, stderr="error"
                ))
                self.assertEqual(list_herdr_agents(runner=runner), [])

    def test_focus_primary_success(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""))
        success, message = focus_pane("w1:p39", 3.0, runner=runner)
        self.assertTrue(success)
        self.assertIn("w1:p39", message)
        runner.assert_called_once_with(
            ["herdr", "agent", "focus", "w1:p39"],
            capture_output=True, text=True, timeout=3.0,
        )

    def test_focus_falls_back_only_after_nonzero(self):
        runner = Mock(side_effect=[
            subprocess.CompletedProcess([], 2, stdout="", stderr="unknown command"),
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        ])
        self.assertTrue(focus_pane("w1:p39", runner=runner)[0])
        self.assertEqual(runner.call_count, 2)
        self.assertEqual(runner.call_args_list[1].args[0], ["herdr", "pane", "focus", "w1:p39"])

    def test_focus_reports_both_failures(self):
        runner = Mock(side_effect=[
            subprocess.CompletedProcess([], 2, stdout="", stderr="unknown agent"),
            subprocess.CompletedProcess([], 3, stdout="pane missing", stderr=""),
        ])
        success, message = focus_pane("w1:p39", runner=runner)
        self.assertFalse(success)
        self.assertIn("unknown agent", message)
        self.assertIn("pane missing", message)

    def test_focus_has_reason_for_empty_error_output(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 8, stdout="", stderr=""))
        success, message = focus_pane("w1:p39", runner=runner)
        self.assertFalse(success)
        self.assertIn("exit code 8", message)

    def test_focus_exceptions_never_escape(self):
        for error, expected in (
            (FileNotFoundError(), "not installed"),
            (subprocess.TimeoutExpired("herdr", 1.5), "timed out"),
            (OSError("unavailable"), "unavailable"),
            (subprocess.SubprocessError("failed"), "failed"),
        ):
            with self.subTest(error=type(error).__name__):
                success, message = focus_pane("w1:p39", runner=Mock(side_effect=error))
                self.assertFalse(success)
                self.assertIn(expected, message)

    def test_focus_fallback_exception_is_reported(self):
        runner = Mock(side_effect=[
            subprocess.CompletedProcess([], 1, stdout="", stderr="unsupported"),
            subprocess.TimeoutExpired("herdr", 1.5),
        ])
        self.assertEqual(focus_pane("w1:p39", runner=runner), (False, "Herdr focus timed out."))

    def test_blank_focus_id_does_not_run_a_command(self):
        runner = Mock()
        self.assertFalse(focus_pane("", runner=runner)[0])
        runner.assert_not_called()


class WorktreeIdentityTests(unittest.TestCase):
    def test_both_worktree_conventions(self):
        for cwd in (
            "/work/repo-alpha/.claude/worktrees/task-001",
            "/work/repo-alpha-worktrees/task-001",
        ):
            with self.subTest(cwd=cwd):
                self.assertEqual(extract_worktree_identity(cwd), ("repo-alpha", "task-001"))

    def test_trailing_separator_and_nested_directory(self):
        for cwd in (
            "/work/repo-alpha/.claude/worktrees/task-001/",
            "/work/repo-alpha/.claude/worktrees/task-001/src/ocx",
            "/work/repo-alpha-worktrees/task-001/src",
        ):
            with self.subTest(cwd=cwd):
                self.assertEqual(extract_worktree_identity(cwd), ("repo-alpha", "task-001"))

    def test_non_worktree_paths_are_not_discovered(self):
        for cwd in (
            "", "/work/repo-alpha", "/work/repo-alpha/.claude/worktrees",
            "/work/repo-alpha-worktrees", "/work/-worktrees/task-001",
            "/.claude/worktrees/task-001", "/work/repo-alpha/worktrees/task-001",
        ):
            with self.subTest(cwd=cwd):
                self.assertIsNone(extract_worktree_identity(cwd))


if __name__ == "__main__":
    unittest.main()


class HerdrMessagingTests(unittest.TestCase):
    def test_send_agent_prompt_success_and_wait_flags(self):
        calls = []
        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        ok, msg = send_agent_prompt("w1:p5", "Run tests next", wait=True, timeout_sec=12.0, runner=fake_run)
        self.assertTrue(ok)
        self.assertIn("w1:p5", msg)
        self.assertEqual(calls[0], ["herdr", "agent", "prompt", "w1:p5", "Run tests next", "--wait", "--timeout", "12000"])

    def test_send_agent_prompt_validates_inputs_and_handles_refusal(self):
        self.assertEqual(send_agent_prompt("", "hi")[0], False)
        self.assertEqual(send_agent_prompt("w1:p5", "   ")[0], False)
        def refused(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="agent_blocked")
        ok, msg = send_agent_prompt("w1:p5", "hi", runner=refused)
        self.assertFalse(ok)
        self.assertIn("agent_blocked", msg)

    def test_read_agent_output_primary_and_pane_fallback(self):
        calls = []
        def fallback_runner(cmd, **kwargs):
            calls.append(cmd)
            if cmd[1] == "agent":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not an agent")
            return subprocess.CompletedProcess(cmd, 0, stdout="line 1\nline 2\n", stderr="")

        ok, output = read_agent_output("w1:p9", lines=25, runner=fallback_runner)
        self.assertTrue(ok)
        self.assertEqual(output, "line 1\nline 2\n")
        self.assertEqual(len(calls), 2)


def _slot(pane, *, free=False, agent="claude", tab_id="w1:t1", label="6-executor-sessions", session="side"):
    return {
        "session": session, "tab_id": tab_id, "tab_label": label, "pane_id": pane,
        "free": free, "agent": agent, "agent_status": "idle", "reserved": False, "title": "",
    }


class PoolPaneReleaseTests(unittest.TestCase):
    def _run(self, pane_id, slots, **kwargs):
        calls = []

        def runner(cmd, **_kw):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        from unittest.mock import patch
        with patch("ocx.herdr.inspect_executor_pool", return_value=slots):
            result = release_executor_pool_pane(pane_id, runner=runner, **kwargs)
        return result, calls

    def test_occupied_pool_pane_gets_exit_never_close(self):
        result, calls = self._run("w1:p2", [_slot("w1:p1"), _slot("w1:p2")])
        self.assertTrue(result["released"])
        self.assertFalse(result["already_free"])
        self.assertEqual(calls, [["herdr", "--session", "side", "pane", "run", "w1:p2", "/exit"]])
        self.assertFalse(any("close" in c for c in calls[0]))

    def test_already_free_pane_sends_nothing(self):
        result, calls = self._run("w1:p1", [_slot("w1:p1", free=True, agent=None)])
        self.assertEqual(result["released"], True)
        self.assertEqual(result["already_free"], True)
        self.assertEqual(calls, [])

    def test_non_pool_pane_is_refused_without_sending(self):
        result, calls = self._run("w9:p9", [_slot("w1:p1")])
        self.assertEqual(result, {"released": False, "reason": "not_a_pool_pane"})
        self.assertEqual(calls, [])

    def test_empty_pane_id_and_herdr_errors_fail_open(self):
        self.assertEqual(release_executor_pool_pane(""), {"released": False, "reason": "empty_pane_id"})

        def broken(cmd, **_kw):
            raise FileNotFoundError("herdr")

        result = release_executor_pool_pane("w1:p1", runner=broken)
        self.assertFalse(result["released"])


class PoolPaneSplitTests(unittest.TestCase):
    def _runner(self, calls, stdout):
        def runner(cmd, **_kw):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        return runner

    def test_splits_tab_with_fewer_than_max_panes(self):
        slots = [_slot(f"w1:p{i}") for i in (1, 2, 3)]
        calls = []
        out = json.dumps({"result": {"pane": {"pane_id": "w1:p4"}}})
        new = split_executor_pool_pane(slots, cwd="/tmp/x", runner=self._runner(calls, out))
        self.assertEqual(new["pane_id"], "w1:p4")
        self.assertTrue(new["free"])
        self.assertTrue(new["auto_split"])
        self.assertEqual(calls, [[
            "herdr", "--session", "side", "pane", "split", "w1:p3",
            "--direction", "down", "--no-focus", "--cwd", "/tmp/x",
        ]])

    def test_returns_none_when_every_tab_is_full(self):
        slots = [_slot(f"w1:p{i}") for i in (1, 2, 3, 4)]
        calls = []
        self.assertIsNone(split_executor_pool_pane(slots, runner=self._runner(calls, "")))
        self.assertEqual(calls, [])

    def test_returns_none_on_error_or_unparseable_output(self):
        slots = [_slot("w1:p1")]
        self.assertIsNone(split_executor_pool_pane(slots, runner=self._runner([], "no pane here")))
        bad = lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
        self.assertIsNone(split_executor_pool_pane(slots, runner=bad))
