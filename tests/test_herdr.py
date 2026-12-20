"""Herdr bridge tests with synthetic CLI responses."""

import json
import os
import subprocess
import unittest
from unittest.mock import Mock, patch

from ocx.herdr import (
    find_free_executor_pool_pane,
    inspect_executor_pool,
    resolve_pool_session,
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


def _fake_herdr(sessions, sent=None):
    """Return a Herdr runner serving {session: (tab_label, pane_id)} with one free shell pane each."""
    def runner(cmd, **_kw):
        cmd = list(cmd)
        if sent is not None:
            sent.append(cmd)
        if cmd[:3] == ["herdr", "session", "list"]:
            out = "name status\n" + "".join(f"{name} running\n" for name in sessions)
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        name = cmd[2]
        label, pane = sessions[name]
        verb = cmd[3:5]
        if verb == ["tab", "list"]:
            body = {"result": {"tabs": [{"tab_id": f"{name}:t1", "label": label}]}}
        elif verb == ["pane", "list"]:
            body = {"result": {"panes": [{"pane_id": pane, "tab_id": f"{name}:t1"}]}}
        elif verb == ["pane", "read"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="user@host %\n", stderr="")
        else:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(body), stderr="")
    return runner


class PoolSessionScopeTests(unittest.TestCase):
    SESSIONS = {
        "alpha": ("1-alpha-executor-sessions", "a:p1"),
        "beta": ("5-executor-sessions", "b:p1"),
        "gamma": ("9-executor-sessions", "g:p1"),
    }

    def _sessions(self, **kwargs):
        with patch.dict(os.environ, {"PITLOOP_POOL_SESSION": ""}):
            slots = inspect_executor_pool(runner=_fake_herdr(self.SESSIONS), **kwargs)
        return {s["session"] for s in slots}

    def test_unfiltered_scans_every_session(self):
        self.assertEqual(self._sessions(), {"alpha", "beta", "gamma"})

    def test_filter_returns_only_requested_session(self):
        self.assertEqual(self._sessions(session_filter="beta"), {"beta"})

    def test_filter_is_case_insensitive_exact_match(self):
        self.assertEqual(self._sessions(session_filter="BETA"), {"beta"})
        self.assertEqual(self._sessions(session_filter="bet"), set())

    def test_comma_separated_filter(self):
        self.assertEqual(self._sessions(session_filter="beta, gamma"), {"beta", "gamma"})

    def test_filtered_out_sessions_are_never_queried(self):
        sent = []
        with patch.dict(os.environ, {"PITLOOP_POOL_SESSION": ""}):
            inspect_executor_pool(session_filter="beta", runner=_fake_herdr(self.SESSIONS, sent))
        self.assertFalse(any(c[:3] == ["herdr", "--session", "alpha"] for c in sent))

    def test_env_fallback_and_explicit_filter_wins(self):
        with patch.dict(os.environ, {"PITLOOP_POOL_SESSION": "beta,gamma"}):
            slots = inspect_executor_pool(runner=_fake_herdr(self.SESSIONS))
            self.assertEqual({s["session"] for s in slots}, {"beta", "gamma"})
            slots = inspect_executor_pool(session_filter="gamma", runner=_fake_herdr(self.SESSIONS))
            self.assertEqual({s["session"] for s in slots}, {"gamma"})

    def test_find_free_pane_skips_alphabetically_earlier_session(self):
        with patch.dict(os.environ, {"PITLOOP_POOL_SESSION": ""}):
            slot, total = find_free_executor_pool_pane(session_filter="beta", runner=_fake_herdr(self.SESSIONS))
        self.assertEqual((slot["session"], slot["pane_id"], total), ("beta", "b:p1", 1))

    def test_resolve_pool_session(self):
        with patch.dict(os.environ, {"PITLOOP_POOL_SESSION": " demo-session "}):
            self.assertEqual(resolve_pool_session(None), "demo-session")
            self.assertEqual(resolve_pool_session("  "), "demo-session")
            self.assertEqual(resolve_pool_session(" work "), "work")
        with patch.dict(os.environ, {"PITLOOP_POOL_SESSION": ""}):
            self.assertEqual(resolve_pool_session(None), "")

    def test_release_respects_session_filter(self):
        sent = []
        with patch.dict(os.environ, {"PITLOOP_POOL_SESSION": ""}):
            result = release_executor_pool_pane("a:p1", session_filter="beta", runner=_fake_herdr(self.SESSIONS, sent))
        self.assertEqual(result, {"released": False, "reason": "not_a_pool_pane"})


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


def _slot(pane, *, free=False, agent="claude", tab_id="w1:t1", label="6-executor-sessions", session="demo-session"):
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
        self.assertEqual(calls, [["herdr", "--session", "demo-session", "pane", "run", "w1:p2", "/exit"]])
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
            "herdr", "--session", "demo-session", "pane", "split", "w1:p3",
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


# ----------------------------------------------------------------------------- CP03 (16-B)


def _session_runner(sessions, *, list_rc=0, list_error=None):
    """A fake `herdr` runner: `sessions` maps name -> agent items, an int rc, or an exception."""
    calls = []

    def runner(cmd, **_kwargs):
        calls.append(list(cmd))
        if cmd[1:3] == ["session", "list"]:
            if list_error is not None:
                raise list_error
            lines = ["name status"] + [f"{name} running" for name in sessions]
            return subprocess.CompletedProcess(cmd, list_rc, stdout="\n".join(lines), stderr="boom" if list_rc else "")
        session = cmd[2]
        outcome = sessions[session]
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, int):
            return subprocess.CompletedProcess(cmd, outcome, stdout="", stderr=f"{session} down")
        return subprocess.CompletedProcess(cmd, 0, stdout=response(outcome), stderr="")

    runner.calls = calls
    return runner


class ObserveHerdrSessionsTests(unittest.TestCase):
    def test_cp03_1_same_pane_id_in_two_sessions_is_two_agents(self):
        from ocx.herdr import observe_herdr_sessions

        runner = _session_runner({
            "beta": [agent_item(pane_id="w1:p3", cwd="/work/b")],
            "alpha": [agent_item(pane_id="w1:p3", cwd="/work/a")],
        })
        observation = observe_herdr_sessions(runner=runner)
        self.assertFalse(observation.discovery_failed)
        self.assertEqual(observation.sessions_ok, {"alpha", "beta"})
        self.assertEqual(observation.sessions_failed, {})
        self.assertEqual(
            [(agent.session, agent.pane_id) for agent in observation.agents],
            [("alpha", "w1:p3"), ("beta", "w1:p3")],
        )
        self.assertEqual(observation.live_pane_keys, {("alpha", "w1:p3"), ("beta", "w1:p3")})
        # Every session is asked exactly by name; nothing is merged or guessed.
        self.assertIn(["herdr", "--session", "alpha", "agent", "list"], runner.calls)
        self.assertIn(["herdr", "--session", "beta", "agent", "list"], runner.calls)

    def test_order_is_priority_then_session_then_pane(self):
        from ocx.herdr import observe_herdr_sessions

        runner = _session_runner({
            "gamma": [agent_item(pane_id="w1:p1", agent_status="idle")],
            "alpha": [agent_item(pane_id="w2:p9", agent_status="working"),
                      agent_item(pane_id="w1:p2", agent_status="working")],
            "beta": [agent_item(pane_id="w1:p1", agent_status="blocked")],
        })
        observation = observe_herdr_sessions(runner=runner)
        self.assertEqual(
            [(a.agent_status, a.session, a.pane_id) for a in observation.agents],
            [("blocked", "beta", "w1:p1"), ("working", "alpha", "w1:p2"),
             ("working", "alpha", "w2:p9"), ("idle", "gamma", "w1:p1")],
        )

    def test_partial_outage_marks_only_the_failed_session(self):
        from ocx.herdr import observe_herdr_sessions

        for failure in (1, subprocess.TimeoutExpired("herdr", 1.5), OSError("socket gone")):
            with self.subTest(failure=type(failure).__name__):
                observation = observe_herdr_sessions(runner=_session_runner({
                    "alpha": failure,
                    "beta": [agent_item(pane_id="w1:p1")],
                    "gamma": [],
                }))
                self.assertFalse(observation.discovery_failed)
                self.assertEqual(observation.sessions_ok, {"beta", "gamma"})
                self.assertEqual(set(observation.sessions_failed), {"alpha"})
                self.assertEqual(observation.session_health("alpha"), "failed")
                self.assertEqual(observation.session_health("gamma"), "ok")
                self.assertEqual(observation.live_pane_keys, {("beta", "w1:p1")})
        timed_out = observe_herdr_sessions(runner=_session_runner({
            "alpha": subprocess.TimeoutExpired("herdr", 1.5), "beta": [],
        }))
        self.assertEqual(timed_out.sessions_failed, {"alpha": "timeout"})

    def test_invalid_agent_list_is_a_failed_session_not_an_empty_one(self):
        from ocx.herdr import observe_herdr_sessions

        def runner(cmd, **_kwargs):
            if cmd[1:3] == ["session", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="name status\nalpha running", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="not json", stderr="")

        observation = observe_herdr_sessions(runner=runner)
        self.assertEqual(observation.sessions_ok, frozenset())
        self.assertIn("alpha", observation.sessions_failed)

    def test_session_list_failure_is_discovery_failure(self):
        from ocx.herdr import observe_herdr_sessions

        for kwargs in ({"list_rc": 1}, {"list_error": subprocess.TimeoutExpired("herdr", 1.5)},
                       {"list_error": FileNotFoundError("herdr")}):
            with self.subTest(**{k: str(v) for k, v in kwargs.items()}):
                runner = _session_runner({"alpha": [agent_item()]}, **kwargs)
                observation = observe_herdr_sessions(runner=runner)
                self.assertTrue(observation.discovery_failed)
                self.assertTrue(observation.discovery_error)
                self.assertEqual((observation.sessions_ok, observation.agents), (frozenset(), ()))
                self.assertEqual(observation.session_health("alpha"), "unknown")
                self.assertEqual(len(runner.calls), 1)  # no per-session probe after a failed discovery
        empty = observe_herdr_sessions(runner=_session_runner({}))
        self.assertTrue(empty.discovery_failed)

    def test_parse_stamps_session_and_legacy_list_keeps_signature(self):
        agents = parse_herdr_agents(response([agent_item()]), session="alpha")
        self.assertEqual(agents[0].session, "alpha")
        self.assertEqual(parse_herdr_agents(response([agent_item()]))[0].session, "")

    def test_known_session_targets_exactly_that_session(self):
        ok = subprocess.CompletedProcess([], 0, stdout="hello", stderr="")
        for call, expected in (
            (lambda r: focus_pane("w1:p3", runner=r, session="beta"),
             ["herdr", "--session", "beta", "agent", "focus", "w1:p3"]),
            (lambda r: send_agent_prompt("w1:p3", "hi", runner=r, session="beta"),
             ["herdr", "--session", "beta", "agent", "prompt", "w1:p3", "hi"]),
            (lambda r: read_agent_output("w1:p3", runner=r, session="beta"),
             ["herdr", "--session", "beta", "agent", "read", "w1:p3", "--source", "recent", "--lines", "40"]),
        ):
            runner = Mock(return_value=ok)
            self.assertTrue(call(runner)[0])
            self.assertEqual(runner.call_args_list[0].args[0], expected)
