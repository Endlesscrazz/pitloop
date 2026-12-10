"""Runtime backend tests without live harnesses or terminal panes."""

from dataclasses import replace
import json
import os
import subprocess
import unittest
from unittest.mock import Mock, patch

from ocx.backends import (
    BackendError, ExecutorPoolBackend, HerdrBackend, RuntimeBackend, SubprocessBackend, select_backend,
)
from ocx.adapters import ClaudeAdapter
from ocx.schema import LaunchPlan, TaskContract


def launch_plan(**changes):
    return replace(LaunchPlan(
        executor="codex", model="custom-model",
        argv=("codex", "--model", "custom-model", "--sandbox", "workspace-write",
              "--cd", "/work/repo-alpha", "Implement task-001."),
        env={"PATH": "/bin", "OCX_ROLE": "executor", "OCX_TASK_ID": "task-001"},
        cwd="/work/repo-alpha", herdr_kind="codex",
        herdr_args=("--model", "custom-model", "--sandbox", "workspace-write", "Implement task-001."),
    ), **changes)


def response(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def pane_response(field_name="root_pane", nested=True):
    pane = {"pane_id": "w1:p5"} if nested else "w1:p5"
    return response(stdout=json.dumps({"result": {field_name: pane}}))


class HerdrAvailabilityTests(unittest.TestCase):
    def test_requires_binary_and_active_session_or_socket(self):
        for binary, environment, expected in (
            ("/bin/herdr", {"HERDR_ENV": "1"}, True),
            ("/bin/herdr", {"HERDR_SOCKET_PATH": "/runtime/herdr.sock"}, True),
            ("/bin/herdr", {"HERDR_ENV": "0", "HERDR_SOCKET_PATH": "/runtime/herdr.sock"}, True),
            (None, {"HERDR_ENV": "1"}, False),
            (None, {"HERDR_SOCKET_PATH": "/runtime/herdr.sock"}, False),
            ("/bin/herdr", {}, False),
            ("/bin/herdr", {"HERDR_ENV": "true"}, False),
            ("/bin/herdr", {"HERDR_ENV": "0", "HERDR_SOCKET_PATH": ""}, False),
        ):
            with self.subTest(binary=binary, environment=environment):
                which = Mock(return_value=binary)
                runner = Mock()
                backend = HerdrBackend(runner=runner, which=which, env=environment)
                self.assertIs(backend.is_available(), expected)
                which.assert_called_once_with("herdr")
                runner.assert_not_called()

    def test_default_environment_and_explicit_empty_environment_differ(self):
        with patch.dict(os.environ, {"HERDR_ENV": "1"}, clear=True):
            inherited = HerdrBackend(runner=Mock(), which=Mock(return_value="/bin/herdr"))
            empty = HerdrBackend(runner=Mock(), which=Mock(return_value="/bin/herdr"), env={})
            self.assertTrue(inherited.is_available())
            self.assertFalse(empty.is_available())

    def test_interface_is_abstract(self):
        with self.assertRaises(TypeError):
            RuntimeBackend()

    def test_invalid_mode_or_direction_is_refused(self):
        for changes in ({"mode": "window"}, {"direction": "left"}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    HerdrBackend(runner=Mock(), **changes)


class HerdrParsingTests(unittest.TestCase):
    def test_agent_name_rules_and_edge_cases(self):
        for task_id, expected in (
            ("task-001", "task-001"), ("TASK-001", "task-001"),
            ("123task", "t-123task"), ("Task.001", "task-001"),
            ("_task", "t-_task"), ("-task", "t--task"), ("", "t-"),
            ("task with spaces/!", "task-with-spaces--"),
            ("éTask", "t--task"), ("task_001", "task_001"),
            ("TASK" * 12, "task" * 8), ("1" * 40, "t-" + "1" * 30),
        ):
            with self.subTest(task_id=task_id):
                actual = HerdrBackend._sanitize_agent_name(task_id)
                self.assertEqual(actual, expected)
                self.assertRegex(actual, r"^[a-z][a-z0-9_-]{0,31}$")

    def test_tab_and_split_json_support_strings_and_objects(self):
        for field_name in ("root_pane", "pane"):
            for nested in (False, True):
                with self.subTest(field_name=field_name, nested=nested):
                    raw_json = pane_response(field_name, nested).stdout
                    self.assertEqual(HerdrBackend._parse_pane_id(raw_json), "w1:p5")

    def test_invalid_pane_json_has_no_id(self):
        invalid_payloads = (
            None, [], 7, {}, {"result": None}, {"result": []}, {"result": {}},
            {"result": {"root_pane": None}}, {"result": {"root_pane": 9}},
            {"result": {"root_pane": " "}}, {"result": {"pane": []}},
            {"result": {"root_pane": {}}}, {"result": {"pane": {"pane_id": 3}}},
            {"result": {"pane": {"pane_id": ""}}},
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                self.assertIsNone(HerdrBackend._parse_pane_id(json.dumps(payload)))
        for raw_json in ("", "{", "not-json", None):
            with self.subTest(raw_json=raw_json):
                self.assertIsNone(HerdrBackend._parse_pane_id(raw_json))

    def test_invalid_root_pane_does_not_hide_valid_split_pane(self):
        raw_json = json.dumps({"result": {"root_pane": {}, "pane": "w1:p5"}})
        self.assertEqual(HerdrBackend._parse_pane_id(raw_json), "w1:p5")


class HerdrLaunchTests(unittest.TestCase):
    def test_tab_launch_uses_attribution_only_and_requested_workspace(self):
        plan = launch_plan(env={
            "PATH": "/bin", "HOME": "/home/worker", "OCX_ROLE": "executor",
            "OCX_PROJECT": "repo-alpha", "OCX_TASK_ID": "task-001", "OCX_TIER": "2",
            "OCX_DB_PATH": "/state/ocx.db", "OCX_STATE_PATH": "/state/state.json",
            "ANTHROPIC_API_KEY": "fixture-secret-value",
            "OPENAI_API_KEY": "fixture-other-secret", "DATABASE_URL": "fixture-url",
        })
        runner = Mock(side_effect=[pane_response(), response()])
        backend = HerdrBackend(runner=runner, env={}, workspace_id="w1", timeout_sec=2.5)
        handle = backend.launch(plan, task_id="task-001")
        self.assertEqual(handle.backend, "herdr")
        self.assertEqual(handle.pane_id, "w1:p5")
        self.assertIsNone(handle.pid)
        self.assertIsNone(handle.exit_code)
        self.assertIn("agent start", handle.message)
        create_command = runner.call_args_list[0].args[0]
        self.assertEqual(create_command[:9], [
            "herdr", "tab", "create", "--cwd", plan.cwd,
            "--label", "task-001", "--no-focus", "--env",
        ])
        self.assertEqual(create_command[-2:], ["--workspace", "w1"])
        forwarded_env = [
            create_command[index + 1] for index, argument in enumerate(create_command)
            if argument == "--env"
        ]
        self.assertCountEqual(forwarded_env, [
            f"{name}={value}" for name, value in plan.env.items() if name.startswith("OCX_")
        ])
        runner.assert_called_with(
            ["herdr", "agent", "start", "task-001", "--kind", "codex", "--pane", "w1:p5",
             "--", *plan.herdr_args],
            capture_output=True, text=True, timeout=2.5, env=plan.env,
        )
        for call in runner.call_args_list:
            self.assertEqual(call.kwargs, {
                "capture_output": True, "text": True, "timeout": 2.5, "env": plan.env,
            })
            command_text = " ".join(call.args[0])
            for forbidden in (
                "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "DATABASE_URL",
                "fixture-secret-value", "fixture-other-secret", "fixture-url",
            ):
                self.assertNotIn(forbidden, command_text)
        self.assertEqual(runner.call_count, 2)

    def test_split_launch_passes_direction_and_string_pane_id(self):
        plan = launch_plan()
        runner = Mock(side_effect=[pane_response("pane", nested=False), response()])
        backend = HerdrBackend(runner=runner, env={}, mode="split", direction="down")
        handle = backend.launch(plan, task_id="123.TASK")
        self.assertEqual(handle.pane_id, "w1:p5")
        self.assertEqual(runner.call_args_list[0].args[0], [
            "herdr", "pane", "split", "--cwd", plan.cwd,
            "--direction", "down", "--no-focus",
            "--env", "OCX_ROLE=executor", "--env", "OCX_TASK_ID=task-001",
        ])
        self.assertEqual(runner.call_args_list[1].args[0][3], "t-123-task")

    def test_launch_accepts_all_tab_and_split_pane_shapes(self):
        for mode, field_name in (("tab", "root_pane"), ("split", "pane")):
            for nested in (False, True):
                with self.subTest(mode=mode, nested=nested):
                    runner = Mock(side_effect=[pane_response(field_name, nested), response()])
                    handle = HerdrBackend(runner=runner, env={}, mode=mode).launch(
                        launch_plan(), task_id="task-001",
                    )
                    self.assertEqual(handle.pane_id, "w1:p5")
                    self.assertNotIn("--workspace", runner.call_args_list[0].args[0])

    def test_agent_failure_falls_back_to_literal_pane_command(self):
        plan = launch_plan(argv=("claude", "--model", "custom-model", "A prompt; $(fixture)"))
        runner = Mock(side_effect=[pane_response(), response(2, stderr="unsupported flag"), response()])
        handle = HerdrBackend(runner=runner, env={}).launch(plan, task_id="task-001")
        self.assertEqual(runner.call_count, 3)
        self.assertEqual(runner.call_args_list[2].args[0], ["herdr", "pane", "run", "w1:p5", *plan.argv])
        self.assertEqual(handle.pane_id, "w1:p5")
        self.assertIn("pane run", handle.message)

    def test_both_start_methods_failing_reports_both_reasons(self):
        runner = Mock(side_effect=[
            pane_response(), response(2, stderr="unsupported flag"),
            response(3, stderr="pane unavailable"),
        ])
        with self.assertRaises(BackendError) as caught:
            HerdrBackend(runner=runner, env={}).launch(launch_plan(), task_id="task-001")
        self.assertIn("unsupported flag", str(caught.exception))
        self.assertIn("pane unavailable", str(caught.exception))
        self.assertEqual(runner.call_count, 3)

    def test_pane_creation_failure_stops_before_agent_start(self):
        for result, expected in (
            (response(1, stderr="workspace missing"), "workspace missing"),
            (response(2, stdout="runtime unavailable"), "runtime unavailable"),
            (response(7), "exit code 7"),
        ):
            with self.subTest(expected=expected):
                runner = Mock(return_value=result)
                with self.assertRaisesRegex(BackendError, expected):
                    HerdrBackend(runner=runner, env={}).launch(launch_plan(), task_id="task-001")
                runner.assert_called_once()

    def test_missing_or_malformed_pane_id_stops_before_agent_start(self):
        for stdout in ("not-json", "{}", '{"result":{"root_pane":{}}}'):
            with self.subTest(stdout=stdout):
                runner = Mock(return_value=response(stdout=stdout))
                with self.assertRaisesRegex(BackendError, "no valid pane ID"):
                    HerdrBackend(runner=runner, env={}).launch(launch_plan(), task_id="task-001")
                runner.assert_called_once()

    def test_os_and_timeout_errors_are_backend_errors_at_each_command(self):
        for command_index in range(3):
            for error in (
                FileNotFoundError("missing herdr"), OSError("runtime unavailable"),
                subprocess.TimeoutExpired("herdr", 1), subprocess.SubprocessError("failed"),
            ):
                with self.subTest(command_index=command_index, error=type(error).__name__):
                    prior = [pane_response(), response(2, stderr="unsupported")][:command_index]
                    runner = Mock(side_effect=[*prior, error])
                    with self.assertRaises(BackendError) as caught:
                        HerdrBackend(runner=runner, env={}).launch(launch_plan(), task_id="task-001")
                    self.assertIs(caught.exception.__cause__, error)
                    self.assertEqual(runner.call_count, command_index + 1)

    def test_wait_returns_a_pane_handle_without_inventing_exit_status(self):
        runner = Mock(side_effect=[pane_response(), response()])
        handle = HerdrBackend(runner=runner, env={}).launch(
            launch_plan(), task_id="task-001", wait=True,
        )
        self.assertEqual(handle.pane_id, "w1:p5")
        self.assertIsNone(handle.exit_code)
        self.assertEqual(runner.call_count, 2)


class SubprocessBackendTests(unittest.TestCase):
    def test_subprocess_is_always_available(self):
        popen = Mock()
        self.assertTrue(SubprocessBackend(popen=popen).is_available())
        popen.assert_not_called()

    def test_detached_launch_returns_immediately(self):
        plan = launch_plan(argv=("python3", "-c", "pass"))
        process = Mock(pid=4321, returncode=9)
        popen = Mock(return_value=process)
        handle = SubprocessBackend(popen=popen).launch(plan, task_id="task-001")
        popen.assert_called_once_with(
            plan.argv, cwd=plan.cwd, env=plan.env, start_new_session=True,
            stdin=subprocess.DEVNULL,
        )
        process.wait.assert_not_called()
        self.assertEqual(handle.backend, "subprocess")
        self.assertEqual(handle.pid, 4321)
        self.assertIsNone(handle.exit_code)
        self.assertIsNone(handle.pane_id)
        self.assertIn("task-001", handle.message)

    def test_wait_launch_reports_success_and_failure(self):
        plan = launch_plan(argv=("python3", "-c", "pass"))
        for exit_code in (0, 7):
            with self.subTest(exit_code=exit_code):
                process = Mock(pid=4321, returncode=None)
                def finish_process():
                    process.returncode = exit_code
                    return exit_code
                process.wait.side_effect = finish_process
                popen = Mock(return_value=process)
                handle = SubprocessBackend(popen=popen).launch(plan, task_id="task-001", wait=True)
                popen.assert_called_once_with(
                    plan.argv, cwd=plan.cwd, env=plan.env, start_new_session=False,
                    stdin=subprocess.DEVNULL,
                )
                process.wait.assert_called_once_with()
                self.assertEqual(handle.pid, 4321)
                self.assertEqual(handle.exit_code, exit_code)

    def test_claude_plan_launches_headless_with_devnull_stdin(self):
        plan = ClaudeAdapter().build_launch_plan(
            TaskContract(task_id="task-001", project="repo-alpha", repo_root="/work/repo-alpha", goal="g"),
            prompt_text="Implement task-001.",
        )
        original_argv = plan.argv
        for wait in (True, False):
            with self.subTest(wait=wait):
                process = Mock(pid=4321, returncode=0)
                popen = Mock(return_value=process)
                SubprocessBackend(popen=popen).launch(plan, task_id="task-001", wait=wait)
                args, kwargs = popen.call_args
                self.assertEqual(args[0][:5], ("claude", "-p", "--permission-mode", "bypassPermissions", "--model"))
                self.assertEqual(args[0][-1], "Implement task-001.")
                self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
                self.assertEqual(kwargs["start_new_session"], not wait)
        self.assertEqual(plan.argv, original_argv)
        self.assertNotIn("-p", plan.argv)

    def test_codex_plan_launches_with_exec(self):
        popen = Mock(return_value=Mock(pid=1, returncode=0))
        plan = launch_plan()
        SubprocessBackend(popen=popen).launch(plan, task_id="task-001")
        argv = popen.call_args.args[0]
        self.assertEqual(argv[:2], ("codex", "exec"))
        self.assertNotIn("--full-auto", argv)
        self.assertEqual(argv.count("--approve-for-me"), 1)
        self.assertEqual(argv.count("--sandbox"), 1)
        self.assertEqual(argv[-1], "Implement task-001.")

    def test_launch_os_errors_are_backend_errors(self):
        for error in (FileNotFoundError("missing harness"), PermissionError("denied"), OSError("failed")):
            with self.subTest(error=type(error).__name__):
                popen = Mock(side_effect=error)
                with self.assertRaises(BackendError) as caught:
                    SubprocessBackend(popen=popen).launch(launch_plan(), task_id="task-001")
                self.assertIs(caught.exception.__cause__, error)
                popen.assert_called_once()

    def test_wait_os_errors_are_backend_errors(self):
        error = OSError("wait failed")
        process = Mock(pid=4321)
        process.wait.side_effect = error
        with self.assertRaisesRegex(BackendError, "wait failed"):
            SubprocessBackend(popen=Mock(return_value=process)).launch(
                launch_plan(), task_id="task-001", wait=True,
            )


class BackendSelectionTests(unittest.TestCase):
    def setUp(self):
        self.herdr = Mock(spec=HerdrBackend)
        self.subprocess = Mock(spec=SubprocessBackend)

    def test_auto_prefers_available_herdr(self):
        self.herdr.is_available.return_value = True
        self.assertIs(select_backend(
            herdr_backend=self.herdr, subprocess_backend=self.subprocess,
        ), self.herdr)
        self.herdr.is_available.assert_called_once_with()
        self.subprocess.is_available.assert_not_called()

    def test_auto_falls_back_when_herdr_is_unavailable(self):
        self.herdr.is_available.return_value = False
        self.assertIs(select_backend(
            "auto", herdr_backend=self.herdr, subprocess_backend=self.subprocess,
        ), self.subprocess)
        self.herdr.is_available.assert_called_once_with()

    def test_explicit_herdr_is_selected_when_available(self):
        self.herdr.is_available.return_value = True
        self.assertIs(select_backend("herdr", herdr_backend=self.herdr), self.herdr)

    def test_explicit_unavailable_herdr_raises_without_fallback(self):
        self.herdr.is_available.return_value = False
        with self.assertRaisesRegex(BackendError, "Herdr is unavailable"):
            select_backend("herdr", herdr_backend=self.herdr, subprocess_backend=self.subprocess)
        self.subprocess.is_available.assert_not_called()

    def test_explicit_subprocess_never_probes_herdr(self):
        self.assertIs(select_backend(
            "subprocess", herdr_backend=self.herdr, subprocess_backend=self.subprocess,
        ), self.subprocess)
        self.herdr.is_available.assert_not_called()

    def test_explicit_container_uses_injected_backend_when_available(self):
        container = Mock(spec=RuntimeBackend)
        container.is_available.return_value = True
        self.assertIs(select_backend(
            "container", container_backend=container, herdr_backend=self.herdr,
            subprocess_backend=self.subprocess,
        ), container)
        container.is_available.assert_called_once_with()
        self.herdr.is_available.assert_not_called()
        self.subprocess.is_available.assert_not_called()

    def test_explicit_unavailable_container_raises_without_fallback(self):
        container = Mock(spec=RuntimeBackend)
        container.is_available.return_value = False
        with self.assertRaisesRegex(BackendError, "Docker/OrbStack is unavailable"):
            select_backend("container", container_backend=container, herdr_backend=self.herdr,
                           subprocess_backend=self.subprocess)
        container.is_available.assert_called_once_with()
        self.herdr.is_available.assert_not_called()
        self.subprocess.is_available.assert_not_called()

    def test_other_modes_never_probe_or_construct_containers(self):
        for preferred, herdr_available in (("auto", True), ("auto", False),
                                            ("herdr", True), ("subprocess", False)):
            with self.subTest(preferred=preferred, herdr_available=herdr_available):
                self.herdr.is_available.return_value = herdr_available
                container = Mock(spec=RuntimeBackend)
                with patch("ocx.containers.ContainerBackend") as container_type:
                    selected = select_backend(
                        preferred, container_backend=container, herdr_backend=self.herdr,
                        subprocess_backend=self.subprocess,
                    )
                    self.assertIs(selected, self.herdr if herdr_available else self.subprocess)
                    container_type.assert_not_called()
                    container.is_available.assert_not_called()
                    select_backend(preferred, herdr_backend=self.herdr, subprocess_backend=self.subprocess)
                    container_type.assert_not_called()

    def test_default_container_is_constructed_only_for_explicit_selection(self):
        with patch("ocx.containers.ContainerBackend") as container_type:
            container_type.return_value.is_available.return_value = True
            self.assertIs(select_backend("container"), container_type.return_value)
            container_type.assert_called_once_with()
            container_type.return_value.is_available.assert_called_once_with()
        with patch("ocx.containers.ContainerBackend") as container_type:
            container_type.return_value.is_available.return_value = False
            with self.assertRaisesRegex(BackendError, "Docker/OrbStack"):
                select_backend("container")

    def test_unknown_backend_is_refused(self):
        with self.assertRaisesRegex(ValueError, "Unknown backend"):
            select_backend("unknown", herdr_backend=self.herdr, subprocess_backend=self.subprocess)
        self.herdr.is_available.assert_not_called()
        self.subprocess.is_available.assert_not_called()

    def test_default_backends_are_constructed_without_launching_processes(self):
        with patch("ocx.backends.HerdrBackend") as herdr_type:
            with patch("ocx.backends.SubprocessBackend") as subprocess_type:
                herdr_type.return_value.is_available.return_value = False
                self.assertIs(select_backend(), subprocess_type.return_value)
                herdr_type.assert_called_once_with()
                subprocess_type.assert_called_once_with()
        with patch("ocx.backends.HerdrBackend") as herdr_type:
            with patch("ocx.backends.SubprocessBackend") as subprocess_type:
                self.assertIs(select_backend("subprocess"), subprocess_type.return_value)
                herdr_type.assert_not_called()


if __name__ == "__main__":
    unittest.main()


def _pool_slot(pane, *, free=False):
    return {
        "session": "side", "tab_id": "w1:t1", "tab_label": "6-executor-sessions", "pane_id": pane,
        "free": free, "agent": None if free else "claude", "agent_status": "idle",
        "reserved": False, "title": "",
    }


class ExecutorPoolAutoSplitTests(unittest.TestCase):
    def _backend(self, sent):
        def runner(cmd, **_kw):
            sent.append(list(cmd))
            return response()
        return ExecutorPoolBackend(
            tab_substr="executor-sessions", runner=runner,
            ocx_argv_builder=lambda pane: ["ocx2", "run", "task-001"],
        )

    def test_auto_splits_fourth_pane_when_three_are_busy(self):
        busy = [_pool_slot(f"w1:p{i}") for i in (1, 2, 3)]
        new_slot = {**_pool_slot("w1:p4", free=True), "auto_split": True}
        sent = []
        with patch("ocx.herdr.find_free_executor_pool_pane", return_value=(None, 3)), \
             patch("ocx.herdr.inspect_executor_pool", return_value=busy), \
             patch("ocx.herdr.split_executor_pool_pane", return_value=new_slot) as split:
            handle = self._backend(sent).launch(launch_plan(), task_id="task-001")
        self.assertEqual(handle.pane_id, "w1:p4")
        self.assertEqual(split.call_args.kwargs["max_panes_per_tab"], 4)
        self.assertTrue(any(c[:5] == ["herdr", "--session", "side", "pane", "run"] and c[5] == "w1:p4" for c in sent))

    def test_full_tabs_raise_updated_message(self):
        full = [_pool_slot(f"w1:p{i}") for i in (1, 2, 3, 4)]
        sent = []
        with patch("ocx.herdr.find_free_executor_pool_pane", return_value=(None, 4)), \
             patch("ocx.herdr.inspect_executor_pool", return_value=full):
            with self.assertRaises(BackendError) as ctx:
                self._backend(sent).launch(launch_plan(), task_id="task-001")
        self.assertIn("release a finished worker pane with /exit or pitloop clean", str(ctx.exception))
        self.assertNotIn("close a finished worker pane", str(ctx.exception))
        self.assertEqual(sent, [])  # no split attempted; every tab is already at 4


class CleanReleasesPoolPaneTests(unittest.TestCase):
    def _clean(self, extra, other_task=None, config=None):
        import io
        import tempfile
        from contextlib import redirect_stdout
        from pathlib import Path
        import sqlite3
        from ocx.cli import main
        from ocx.config import save_config
        from ocx.schema import OcxConfig

        def git(repo, *a):
            return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "demo"
            repo.mkdir()
            git(repo, "init", "-b", "main")
            git(repo, "config", "user.email", "t@example.com")
            git(repo, "config", "user.name", "T")
            (repo / "README.md").write_text("x\n", encoding="utf-8")
            git(repo, "add", "README.md")
            git(repo, "commit", "-m", "init")
            base = ["--db", str(root / "ocx.db"), "--state-out", str(root / "state.json")]
            cfg_path = root / "config.json"
            save_config(config or OcxConfig(), cfg_path)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main([*base, "cut", "pkt-1", "--repo", str(repo), "--goal", "g", "--json"]), 0)
            conn = sqlite3.connect(str(root / "ocx.db"))
            conn.execute("UPDATE tasks SET herdr_pane_id = ? WHERE task_id = ?", ("w1:p2", "pkt-1"))
            conn.commit()
            conn.close()
            if other_task is not None:
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(main([*base, "cut", "pkt-2", "--repo", str(repo), "--goal", "g2", "--json"]), 0)
                conn = sqlite3.connect(str(root / "ocx.db"))
                conn.execute(
                    "UPDATE tasks SET state = ?, herdr_pane_id = ? WHERE task_id = ?",
                    (other_task, "w1:p2", "pkt-2"),
                )
                conn.execute("UPDATE tasks SET state = 'ready_to_merge' WHERE task_id = 'pkt-1'")
                conn.commit()
                conn.close()
            out = io.StringIO()
            with patch.dict(os.environ, {"OCX_DISABLE_AUTO_SYNC": "1"}), \
                 patch("ocx.cli.release_executor_pool_pane", return_value={"released": True}) as rel, \
                 redirect_stdout(out):
                code = main([*base, "clean", "pkt-1", "--json", "--config-path", str(cfg_path), *extra])
            self.assertEqual(code, 0)
            return json.loads(out.getvalue()), rel

    def test_clean_releases_pool_pane(self):
        payload, rel = self._clean([])
        rel.assert_called_once_with("w1:p2", tab_substr=None, session_filter=None)
        self.assertIs(payload["pane_released"], True)

    def test_clean_forwards_profile_pool_tab_and_session(self):
        from ocx.schema import OcxConfig
        cfg = OcxConfig(default_pool_session="beta", default_pool_tab="5-executor-sessions")
        payload, rel = self._clean([], config=cfg)
        rel.assert_called_once_with("w1:p2", tab_substr="5-executor-sessions", session_filter="beta")
        self.assertIs(payload["pane_released"], True)

    def test_keep_pane_skips_release(self):
        payload, rel = self._clean(["--keep-pane"])
        rel.assert_not_called()
        self.assertIs(payload["pane_released"], False)

    def test_shared_pane_with_active_task_is_not_released(self):
        # Old ready_to_merge task and a new running task claim the same pane: never /exit the live worker.
        for state in ("running", "verifying", "needs_you"):
            with self.subTest(other_state=state):
                payload, rel = self._clean([], other_task=state)
                rel.assert_not_called()
                self.assertIs(payload["pane_released"], False)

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


class ExecutorPoolSessionScopeTests(unittest.TestCase):
    SESSIONS = {"alpha": ("1-alpha-executor-sessions", "a:p1"), "beta": ("5-executor-sessions", "b:p1")}

    def _backend(self, sent, **kwargs):
        return ExecutorPoolBackend(
            tab_substr="executor-sessions", runner=_fake_herdr(self.SESSIONS, sent),
            ocx_argv_builder=lambda pane: ["ocx2", "run", "task-001"], **kwargs,
        )

    def test_session_filter_picks_beta_and_never_touches_alpha(self):
        sent = []
        with patch.dict(os.environ, {"PITLOOP_POOL_SESSION": ""}):
            handle = self._backend(sent, session_filter="beta").launch(launch_plan(), task_id="task-001")
        self.assertEqual(handle.pane_id, "b:p1")
        self.assertFalse(any(c[:3] == ["herdr", "--session", "alpha"] for c in sent))
        self.assertTrue(any(c[:5] == ["herdr", "--session", "beta", "pane", "run"] for c in sent))

    def test_without_filter_alphabetical_first_session_wins(self):
        sent = []
        with patch.dict(os.environ, {"PITLOOP_POOL_SESSION": ""}):
            handle = self._backend(sent).launch(launch_plan(), task_id="task-001")
        self.assertEqual(handle.pane_id, "a:p1")

    def test_no_match_error_names_the_session(self):
        with patch.dict(os.environ, {"PITLOOP_POOL_SESSION": ""}):
            with self.assertRaises(BackendError) as ctx:
                self._backend([], session_filter="missing").launch(launch_plan(), task_id="task-001")
        self.assertIn("'missing'", str(ctx.exception))


class PoolCliSessionScopeTests(unittest.TestCase):
    """Drive the real CLI entry points with profile config defaults.pool_session / defaults.pool_tab."""
    SESSIONS = {"alpha": ("1-alpha-executor-sessions", "a:p1"), "beta": ("5-executor-sessions", "b:p1")}

    def setUp(self):
        import tempfile
        from pathlib import Path
        from ocx.config import save_config
        tmp = tempfile.TemporaryDirectory(prefix="ocx-pool-cli-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg_path = self.root / "config.json"
        self.db, self.state = self.root / "ocx.db", self.root / "state.json"
        self._save = save_config
        env = patch.dict(os.environ, {"PITLOOP_POOL_SESSION": "", "PITLOOP_POOL_TAB": "", "OCX_POOL_TAB": ""})
        env.start()
        self.addCleanup(env.stop)

    def _config(self, **fields):
        from ocx.schema import OcxConfig
        self._save(OcxConfig(**fields), self.cfg_path)

    def _pool(self, extra=()):
        import io
        from contextlib import redirect_stdout
        from ocx.cli import main
        from ocx.herdr import inspect_executor_pool as real_inspect
        calls = []

        def spy(**kwargs):
            calls.append(kwargs)
            return real_inspect(runner=_fake_herdr(self.SESSIONS), **kwargs)

        out = io.StringIO()
        with patch("ocx.cli.inspect_executor_pool", side_effect=spy), redirect_stdout(out):
            code = main(["--db", str(self.root / "missing.db"), "--state-out", str(self.state),
                         "pool", "--json", "--config-path", str(self.cfg_path), *extra])
        self.assertEqual(code, 0)
        return json.loads(out.getvalue()), calls

    def test_pool_json_uses_config_session_and_tab(self):
        self._config(default_pool_session="beta", default_pool_tab="5-executor")
        payload, calls = self._pool()
        self.assertEqual({s["session"] for s in payload["slots"]}, {"beta"})
        self.assertEqual((calls[0]["session_filter"], calls[0]["tab_substr"]), ("beta", "5-executor"))

    def test_pool_cli_session_overrides_config(self):
        self._config(default_pool_session="beta")
        payload, calls = self._pool(["--pool-session", "alpha"])
        self.assertEqual({s["session"] for s in payload["slots"]}, {"alpha"})
        self.assertEqual(calls[0]["session_filter"], "alpha")

    def test_pool_cli_tab_overrides_config_and_env_is_last_resort(self):
        self._config(default_pool_session="beta", default_pool_tab="nomatch")
        payload, calls = self._pool(["--tab", "5-executor"])
        self.assertEqual(calls[0]["tab_substr"], "5-executor")
        self.assertEqual(len(payload["slots"]), 1)
        self._config(default_pool_session="beta")
        with patch.dict(os.environ, {"PITLOOP_POOL_TAB": "5-executor"}):
            _, calls = self._pool()
        self.assertEqual(calls[0]["tab_substr"], "5-executor")

    def test_pool_without_config_scans_every_session(self):
        self._config()
        payload, calls = self._pool()
        self.assertEqual({s["session"] for s in payload["slots"]}, {"alpha", "beta"})
        self.assertEqual(calls[0]["session_filter"], "")

    def _run_pool(self, extra=()):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from ocx.cli import main
        from ocx.contracts import build_contract
        from ocx.schema import BackendHandle
        from ocx.state_machine import TaskStateMachine

        with TaskStateMachine(self.db, self.state) as sm:
            sm.create_task(build_contract(
                task_id="t-pool", project="demo", repo_root=str(self.root), goal="Pool", executor="claude",
            ))
        seen = []

        def launch(backend, plan, *, task_id, wait=False):
            seen.append((backend.session_filter, backend.tab_substr))
            return BackendHandle(backend="pool", pane_id="b:p1")

        err = io.StringIO()
        with patch.object(ExecutorPoolBackend, "launch", autospec=True, side_effect=launch), \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = main(["--db", str(self.db), "--state-out", str(self.state), "run", "t-pool", "--pool",
                         "--config-path", str(self.cfg_path), *extra])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(len(seen), 1)
        return seen[0]

    def test_run_pool_uses_config_session_and_tab(self):
        self._config(default_pool_session="beta", default_pool_tab="5-executor")
        self.assertEqual(self._run_pool(), ("beta", "5-executor"))

    def test_run_pool_cli_flags_override_config(self):
        self._config(default_pool_session="beta", default_pool_tab="5-executor")
        self.assertEqual(self._run_pool(["--pool-session", "alpha", "--pool-tab", "1-alpha"]), ("alpha", "1-alpha"))

    def test_run_pool_env_fallback_when_config_empty(self):
        self._config()
        with patch.dict(os.environ, {"PITLOOP_POOL_SESSION": "gamma", "PITLOOP_POOL_TAB": "9-exec"}):
            self.assertEqual(self._run_pool(), ("gamma", "9-exec"))
