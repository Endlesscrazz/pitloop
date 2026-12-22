"""Test hook classification, handling, and persisted lifecycle transitions."""

from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from types import ModuleType
import os
import unittest
from unittest import mock
from unittest.mock import Mock, patch

from ocx.hooks import (
    _TRANSIENT_PROMPT_REASONS,
    HookAction,
    classify_claude_hook,
    process_codex_notify,
    process_hook_stdin,
    render_claude_hook_config,
)


def setUpModule() -> None:
    # The outer shell may disable planner notification; these tests exercise the enabled path.
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    for name in ("OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_DISABLE_PLANNER_NOTIFY"):
        os.environ.pop(name, None)

def verified(inner):
    """Wrap a prompt runner so the live `herdr pane get` identity check answers "claude".

    Everything else goes to `inner`, so call-count assertions still see only the prompt.
    """
    def run(command, *args, **kwargs):
        if list(command)[-3:-1] == ["pane", "get"]:
            body = {"result": {"pane": {"pane_id": command[-1], "agent": "claude", "agent_status": "idle"}}}
            return subprocess.CompletedProcess(command, 0, json.dumps(body), "")
        return inner(command, *args, **kwargs)

    return run


EXECUTOR_ENV = {
    "OCX_ROLE": "executor",
    "OCX_PROJECT": "repo-alpha",
    "OCX_TASK_ID": "task-001",
    "HERDR_PANE_ID": "w1:p5",
}


class ClassifyClaudeHookTests(unittest.TestCase):
    def test_requires_managed_executor_before_inspecting_payload(self):
        environments = [
            {},
            {**EXECUTOR_ENV, "OCX_ROLE": "planner"},
            {**EXECUTOR_ENV, "OCX_ROLE": ""},
            {**EXECUTOR_ENV, "OCX_PROJECT": ""},
            {**EXECUTOR_ENV, "OCX_PROJECT": "  "},
            {**EXECUTOR_ENV, "OCX_TASK_ID": ""},
            {**EXECUTOR_ENV, "OCX_TASK_ID": "  "},
        ]
        for environment in environments:
            with self.subTest(environment=environment):
                payload = Mock()
                self.assertIsNone(classify_claude_hook(payload, environment))
                payload.get.assert_not_called()

    def test_role_is_resolved_trimmed_by_the_shared_settings_resolver(self):
        # ocx.config.resolve_setting trims every setting; a padded role is an executor role.
        action = classify_claude_hook({"hook_event_name": "Stop"}, {**EXECUTOR_ENV, "OCX_ROLE": " executor "})
        self.assertIsNotNone(action)

    def test_accepts_case_insensitive_role_and_captures_identity(self):
        action = classify_claude_hook(
            {"hook_event_name": "Stop"}, {**EXECUTOR_ENV, "OCX_ROLE": "EXECUTOR"}
        )
        self.assertEqual(
            action,
            HookAction(
                "repo-alpha", "task-001", "ready_to_merge", "claude_hook",
                "executor turn finished", "w1:p5", "done",
                origin_pane_id="w1:p5",
            ),
        )

    def test_action_is_frozen(self):
        action = classify_claude_hook({"hook_event_name": "Stop"}, EXECUTOR_ENV)
        with self.assertRaises(FrozenInstanceError):
            action.reason = "changed"

    def test_missing_or_empty_pane_is_optional(self):
        for pane_id in ("", None):
            with self.subTest(pane_id=pane_id):
                environment = dict(EXECUTOR_ENV)
                if pane_id is None:
                    environment.pop("HERDR_PANE_ID")
                else:
                    environment["HERDR_PANE_ID"] = pane_id
                action = classify_claude_hook({"hook_event_name": "Stop"}, environment)
                self.assertIsNone(action.herdr_pane_id)

    def test_ignores_subagent_events_for_every_supported_event(self):
        for event_name in ("Notification", "Stop", "SessionEnd", "SubagentStop"):
            with self.subTest(event_name=event_name):
                self.assertIsNone(classify_claude_hook(
                    {
                        "hook_event_name": event_name,
                        "agent_id": "worker-001",
                        "notification_type": "permission_prompt",
                    },
                    EXECUTOR_ENV,
                ))

    def test_empty_agent_id_is_a_top_level_event(self):
        for agent_id in ("", None, False):
            with self.subTest(agent_id=agent_id):
                self.assertIsNotNone(classify_claude_hook(
                    {"hook_event_name": "Stop", "agent_id": agent_id}, EXECUTOR_ENV
                ))

    def test_notification_types_request_attention(self):
        for notification_type, reason in (
            ("permission_prompt", "waiting for permission"),
            ("elicitation_dialog", "waiting for answer"),
        ):
            with self.subTest(notification_type=notification_type):
                action = classify_claude_hook(
                    {"hook_event_name": "Notification", "notification_type": notification_type},
                    EXECUTOR_ENV,
                )
                self.assertEqual(action.to_state, "needs_you")
                self.assertEqual(action.herdr_state, "blocked")
                self.assertEqual(action.reason, reason)

    def test_idle_prompt_without_attention_message_is_ignored(self):
        for message in (None, "", "Executor is idle"):
            with self.subTest(message=message):
                self.assertIsNone(classify_claude_hook(
                    {"hook_event_name": "Notification", "notification_type": "idle_prompt",
                     "message": message},
                    EXECUTOR_ENV,
                ))

    def test_notification_message_fallback_is_case_insensitive(self):
        for message, reason in (
            ("Approval required", "waiting for permission"),
            ("PERMISSION required", "waiting for permission"),
            ("A QUESTION needs an answer", "waiting for answer"),
            ("Executor is BLOCKED", "executor blocked"),
        ):
            for notification_type in (None, "idle_prompt"):
                with self.subTest(message=message, notification_type=notification_type):
                    action = classify_claude_hook(
                        {"hook_event_name": "Notification", "message": message,
                         "notification_type": notification_type}, EXECUTOR_ENV
                    )
                    self.assertEqual(action.reason, reason)
                    self.assertEqual(action.to_state, "needs_you")

    def test_unrelated_and_malformed_notifications_are_ignored(self):
        for extra_fields in (
            {},
            {"notification_type": "auth_success", "message": "Signed in"},
            {"notification_type": [], "message": {}},
            {"notification_type": {}, "message": None},
        ):
            with self.subTest(extra_fields=extra_fields):
                self.assertIsNone(classify_claude_hook(
                    {"hook_event_name": "Notification", **extra_fields}, EXECUTOR_ENV
                ))

    def test_active_stop_hook_is_ignored(self):
        self.assertIsNone(classify_claude_hook(
            {"hook_event_name": "Stop", "stop_hook_active": True}, EXECUTOR_ENV
        ))

    def test_normal_stop_finishes_turn(self):
        for extra_fields in ({}, {"stop_hook_active": False}):
            with self.subTest(extra_fields=extra_fields):
                action = classify_claude_hook(
                    {"hook_event_name": "Stop", **extra_fields}, EXECUTOR_ENV
                )
                self.assertEqual(action.to_state, "ready_to_merge")
                self.assertEqual(action.herdr_state, "done")
                self.assertEqual(action.reason, "executor turn finished")

    def test_session_end_errors_and_crashes_fail(self):
        for end_reason, reason in (
            ("API ERROR", "executor session error"),
            ("executor crashed", "executor session crashed"),
        ):
            with self.subTest(end_reason=end_reason):
                action = classify_claude_hook(
                    {"hook_event_name": "SessionEnd", "reason": end_reason}, EXECUTOR_ENV
                )
                self.assertEqual(action.to_state, "failed")
                self.assertEqual(action.herdr_state, "idle")
                self.assertEqual(action.herdr_pane_id, EXECUTOR_ENV["HERDR_PANE_ID"])
                self.assertEqual(action.reason, reason)

    def test_normal_session_end_is_ready(self):
        for end_reason in ("prompt_input_exit", "clear", "", None, {}):
            with self.subTest(end_reason=end_reason):
                action = classify_claude_hook(
                    {"hook_event_name": "SessionEnd", "reason": end_reason}, EXECUTOR_ENV
                )
                self.assertEqual(action.to_state, "ready_to_merge")
                self.assertEqual(action.herdr_state, "closed")
                self.assertIsNone(action.herdr_pane_id)
                self.assertEqual(action.reason, "executor session ended")

    def test_unknown_events_and_unscoped_subagent_stop_are_ignored(self):
        for event_name in ("SubagentStop", "PreToolUse", "SessionStart", None, [], {}):
            with self.subTest(event_name=event_name):
                self.assertIsNone(classify_claude_hook(
                    {"hook_event_name": event_name}, EXECUTOR_ENV
                ))

    def test_classification_does_not_mutate_inputs(self):
        payload = {"hook_event_name": "Notification", "notification_type": "idle_prompt"}
        original_payload = dict(payload)
        environment = dict(EXECUTOR_ENV)
        classify_claude_hook(payload, environment)
        self.assertEqual(payload, original_payload)
        self.assertEqual(environment, EXECUTOR_ENV)


class ProcessHookStdinTests(unittest.TestCase):
    def test_malformed_or_non_object_json_never_calls_action(self):
        callback = Mock()
        for raw_json in ("", "{", "null", "[]", '"Stop"', "true", "42", "[" * 2000):
            with self.subTest(raw_json=raw_json[:40]):
                self.assertIsNone(process_hook_stdin(
                    raw_json, env=EXECUTOR_ENV, apply_action=callback
                ))
        callback.assert_not_called()

    def test_ignored_event_never_calls_action(self):
        callback = Mock()
        for payload, environment in (
            ({"hook_event_name": "Stop"}, {**EXECUTOR_ENV, "OCX_ROLE": "planner"}),
            ({"hook_event_name": "Stop", "agent_id": "worker"}, EXECUTOR_ENV),
            ({"hook_event_name": "Stop", "stop_hook_active": True}, EXECUTOR_ENV),
            ({"hook_event_name": "SubagentStop"}, EXECUTOR_ENV),
        ):
            self.assertIsNone(process_hook_stdin(
                json.dumps(payload), env=environment, apply_action=callback
            ))
        callback.assert_not_called()

    def test_action_callback_runs_once_without_state_machine(self):
        callback = Mock()
        with patch.dict(sys.modules, {"pitloop.state_machine": None}):
            action = process_hook_stdin(
                '{"hook_event_name":"Stop"}', env=EXECUTOR_ENV, apply_action=callback
            )
        callback.assert_called_once_with(action)

    def test_transition_callback_receives_identity_reason_and_pane(self):
        callback = Mock()
        with patch.dict(sys.modules, {"pitloop.state_machine": None}):
            action = process_hook_stdin(
                '{"hook_event_name":"Notification","notification_type":"permission_prompt"}',
                env=EXECUTOR_ENV,
                transition_fn=callback,
            )
        callback.assert_called_once_with(
            "repo-alpha", "task-001", "needs_you", source="claude_hook",
            reason="waiting for permission", herdr_pane_id="w1:p5", herdr_state="blocked",
        )
        self.assertEqual(action.to_state, "needs_you")

    def test_action_callback_takes_precedence(self):
        callback = Mock()
        transition = Mock()
        process_hook_stdin(
            '{"hook_event_name":"Stop"}',
            env=EXECUTOR_ENV,
            apply_action=callback,
            transition_fn=transition,
        )
        callback.assert_called_once()
        transition.assert_not_called()

    def test_callback_failures_never_escape(self):
        for error in (sqlite3.OperationalError("locked"), RuntimeError("unavailable")):
            for keyword in ("apply_action", "transition_fn"):
                with self.subTest(error=error, callback=keyword):
                    action = process_hook_stdin(
                        '{"hook_event_name":"Stop"}', env=EXECUTOR_ENV,
                        **{keyword: Mock(side_effect=error)},
                    )
                    self.assertEqual(action.to_state, "ready_to_merge")

    def test_default_handler_lazily_uses_machine_and_paths(self):
        module = ModuleType("pitloop.state_machine")
        factory = Mock()
        module.TaskStateMachine = factory
        database = Path("runtime/ocx.db")
        snapshot = Path("runtime/state.json")
        with patch.dict(sys.modules, {"pitloop.state_machine": module}):
            action = process_hook_stdin(
                '{"hook_event_name":"Stop"}', env=EXECUTOR_ENV,
                db_path=database, state_path=snapshot,
            )
        factory.assert_called_once_with(db_path=database, state_path=snapshot)
        factory.return_value.close.assert_called_once_with()
        factory.return_value.transition_task.assert_called_once_with(
            "repo-alpha", "task-001", "ready_to_merge", source=action.source,
            reason=action.reason, herdr_pane_id="w1:p5", herdr_state="done",
            origin_pane_id="w1:p5", preserve_held=True, expected_attempt_id=None,
        )

    def test_default_handler_tolerates_missing_machine(self):
        with patch.dict(sys.modules, {"pitloop.state_machine": None}):
            action = process_hook_stdin('{"hook_event_name":"Stop"}', env=EXECUTOR_ENV)
        self.assertEqual(action.to_state, "ready_to_merge")

    def test_default_handler_contains_task_and_transition_errors(self):
        class TaskNotFoundError(Exception):
            pass

        class InvalidTransitionError(Exception):
            pass

        for error in (TaskNotFoundError("missing"), InvalidTransitionError("archived")):
            with self.subTest(error=error):
                module = ModuleType("pitloop.state_machine")
                factory = Mock()
                factory.return_value.transition_task.side_effect = error
                module.TaskStateMachine = factory
                with patch.dict(sys.modules, {"pitloop.state_machine": module}):
                    action = process_hook_stdin(
                        '{"hook_event_name":"Stop"}', env=EXECUTOR_ENV
                    )
                self.assertEqual(action.to_state, "ready_to_merge")

    def test_machine_open_failure_never_escapes(self):
        module = ModuleType("pitloop.state_machine")
        module.TaskStateMachine = Mock(side_effect=sqlite3.OperationalError("locked"))
        with patch.dict(sys.modules, {"pitloop.state_machine": module}):
            action = process_hook_stdin('{"hook_event_name":"Stop"}', env=EXECUTOR_ENV)
        self.assertEqual(action.to_state, "ready_to_merge")


    def test_default_handler_resolves_environment_paths_and_closes_on_failure(self):
        module = ModuleType("pitloop.state_machine")
        factory = Mock()
        factory.return_value.transition_task.side_effect = sqlite3.OperationalError("locked")
        module.TaskStateMachine = factory
        environment = {
            **EXECUTOR_ENV, "OCX_DB_PATH": "runtime/tasks.db",
            "OCX_STATE_PATH": "runtime/tasks.json",
        }
        with patch.dict(sys.modules, {"pitloop.state_machine": module}):
            process_hook_stdin('{"hook_event_name":"Stop"}', env=environment)
        factory.assert_called_once_with(
            db_path=Path("runtime/tasks.db"), state_path=Path("runtime/tasks.json")
        )
        factory.return_value.close.assert_called_once_with()

    def test_default_paths_are_resolved_before_opening_the_machine(self):
        module = ModuleType("pitloop.state_machine")
        factory = Mock()
        module.TaskStateMachine = factory
        with (
            patch.dict(sys.modules, {"pitloop.state_machine": module}),
            patch("ocx.hooks.default_db_path", return_value=Path("runtime/default.db")),
            patch("ocx.hooks.default_state_path", return_value=Path("runtime/default.json")),
        ):
            process_hook_stdin('{"hook_event_name":"Stop"}', env=EXECUTOR_ENV)
        factory.assert_called_once_with(
            db_path=Path("runtime/default.db"), state_path=Path("runtime/default.json")
        )


class SessionEndLifecycleTests(unittest.TestCase):
    def setUp(self):
        from ocx.contracts import build_contract
        from ocx.state_machine import TaskStateMachine

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "ocx.db"
        self.state_path = Path(directory.name) / "state.json"
        self.machine = TaskStateMachine(self.db_path, self.state_path)
        self.addCleanup(self.machine.close)
        self.machine.create_task(build_contract(
            task_id="task-001", project="repo-alpha", repo_root="repo-alpha",
            goal="Keep lifecycle state after session closure",
        ))
        self.transition("running", herdr_pane_id="w1:p5", herdr_state="working")

    def transition(self, state, *, source="test", **kwargs):
        return self.machine.transition_task("repo-alpha", "task-001", state, source=source, **kwargs)

    def end_session(self):
        action = process_hook_stdin(
            '{"hook_event_name":"SessionEnd","reason":"prompt_input_exit"}',
            env=EXECUTOR_ENV, db_path=self.db_path, state_path=self.state_path,
        )
        self.assertEqual(action.to_state, "ready_to_merge")
        current = self.machine.get_task("repo-alpha", "task-001")
        self.assertIsNone(current.herdr_pane_id)
        self.assertEqual(current.herdr_state, "closed")
        snapshot = json.loads(self.state_path.read_text())
        self.assertEqual(snapshot["tasks"][0]["state"], current.state)
        self.assertEqual(snapshot["tasks"][0]["summary"], current.reason or current.state.replace("_", " "))
        self.assertIsNone(snapshot["tasks"][0]["herdr_pane_id"])
        self.assertEqual(snapshot["tasks"][0]["herdr_state"], "closed")
        return current

    def test_session_end_preserves_pipeline_escalations_and_review_cap(self):
        for reason, rounds in (
            ("Round 3 cap hit", 0), ("budget cap hit", 0), ("Tier C approval required", 0),
            ("waiting for permission", 3), ("", 3), (None, 3),
        ):
            with self.subTest(reason=reason, rounds=rounds):
                self.transition("running")
                self.transition("needs_you", reason=reason, review_rounds=rounds,
                                herdr_pane_id="w1:p5", herdr_state="blocked")
                current = self.end_session()
                self.assertEqual(current.state, "needs_you")
                self.assertEqual(current.reason, reason)

    def test_session_end_preserves_failed_state_and_reason(self):
        reason = "Stage 1 failed: acceptance"
        self.transition("failed", reason=reason)
        current = self.end_session()
        self.assertEqual(current.state, "failed")
        self.assertEqual(current.reason, reason)

    def test_session_end_preserves_reviewed_ready_summary(self):
        for reason, rounds, expected in (
            ("R1 approve", 0, "R1 approve"),
            ("R1 approve", 1, "R1 approve"),
            ("executor turn finished", 1, "executor turn finished"),
            ("executor turn finished", 0, "executor session ended"),
            ("ready to merge", 0, "executor session ended"),
            ("ready_to_merge", 0, "executor session ended"),
        ):
            with self.subTest(reason=reason, rounds=rounds):
                self.transition("running")
                self.transition("ready_to_merge", reason=reason, review_rounds=rounds,
                                herdr_pane_id="w1:p5", herdr_state="done")
                current = self.end_session()
                self.assertEqual((current.state, current.reason, current.review_rounds),
                                 ("ready_to_merge", expected, rounds))

    def test_session_end_clears_only_transient_prompts(self):
        for reason in (
            "waiting for permission", "waiting for answer", "waiting for your answer",
            "executor idle", "executor blocked", "blocked in herdr",
            "executor session ended", "session closed", "", None, "  WAITING FOR PERMISSION  ",
        ):
            with self.subTest(reason=reason):
                self.transition("needs_you", reason=reason, review_rounds=0,
                                herdr_pane_id="w1:p5", herdr_state="blocked")
                current = self.end_session()
                self.assertEqual(current.state, "ready_to_merge")
                self.assertEqual(current.reason, "executor session ended")

    def test_session_end_preserves_needs_you_after_any_review_round(self):
        for reason in ("waiting for permission", "executor idle", "R1 changes requested (3 blockers)"):
            with self.subTest(reason=reason):
                self.transition("needs_you", reason=reason, review_rounds=1,
                                herdr_pane_id="w1:p5", herdr_state="blocked")
                current = self.end_session()
                self.assertEqual((current.state, current.reason), ("needs_you", reason))

    def test_restarted_task_publishes_running_and_review_approval(self):
        self.end_session()
        current = self.transition("running", reason="launched on claude (subprocess)")
        self.assertEqual(current.herdr_state, "working")
        self.assertEqual(json.loads(self.state_path.read_text())["counts"]["running"], 1)
        self.transition("verifying")
        self.transition("reviewing")
        current = self.transition("ready_to_merge", source="review", reason="R1 approve")
        self.assertNotEqual(current.herdr_state, "closed")
        published = json.loads(self.state_path.read_text())
        self.assertEqual(published["counts"]["ready_to_merge"], 1)
        self.assertEqual(published["tasks"][0]["summary"], "R1 approve")

    def test_active_transitions_reset_closed_metadata_without_restart(self):
        for state, expected in (("verifying", None), ("reviewing", None), ("ready_to_merge", "done")):
            with self.subTest(state=state):
                self.transition("needs_you", reason="budget cap hit", herdr_state="closed")
                current = self.transition(state, source="review", reason="R1 approve")
                self.assertEqual(current.herdr_state, expected)
                self.assertEqual(json.loads(self.state_path.read_text())["tasks"][0]["herdr_state"], expected)

    def test_closed_metadata_resets_on_queued_noop(self):
        from ocx.contracts import build_contract

        self.machine.create_task(build_contract(
            task_id="task-002", project="repo-alpha", repo_root="repo-alpha", goal="Queue task",
        ))
        self.machine.transition_task("repo-alpha", "task-002", "queued", source="test", herdr_state="closed")
        current = self.machine.transition_task("repo-alpha", "task-002", "queued", source="test")
        self.assertIsNone(current.herdr_state)

    def test_explicit_closure_resets_for_manual_attention_only(self):
        for state in ("failed", "needs_you", "archived"):
            with self.subTest(state=state):
                self.transition("running", herdr_state="closed")
                self.assertEqual(self.machine.get_task("repo-alpha", "task-001").herdr_state, "closed")
                self.assertEqual(self.transition(state).herdr_state, None if state == "needs_you" else "closed")


class RenderClaudeHookConfigTests(unittest.TestCase):
    def test_settings_are_json_serializable_command_only_hooks(self):
        configuration = render_claude_hook_config()
        self.assertEqual(json.loads(json.dumps(configuration)), configuration)
        self.assertEqual(set(configuration["hooks"]), {"Notification", "Stop", "SessionEnd"})
        for entries in configuration["hooks"].values():
            self.assertEqual(entries, [{
                "hooks": [{
                    "type": "command",
                    "command": "python3 -m pitloop.cli hook-event",
                    "timeout": 5,
                }],
            }])

    def test_custom_python_executable_is_one_shell_argument(self):
        for executable in ("/opt/python tools/python3", "/opt/python's/python3"):
            with self.subTest(executable=executable):
                command = render_claude_hook_config(executable)["hooks"]["Stop"][0]["hooks"][0]["command"]
                self.assertEqual(shlex.split(command), [executable, "-m", "pitloop.cli", "hook-event"])



    def test_held_task_preserves_hold_across_stop_and_notification_hooks(self):
        import tempfile
        from pathlib import Path
        from ocx.contracts import build_contract
        from ocx.state_machine import TaskStateMachine

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db, st = root / "ocx.db", root / "state.json"
            with TaskStateMachine(db, st) as machine:
                c = build_contract(
                    task_id="task-001", project="repo-alpha", repo_root="/work/repo-alpha",
                    goal="hold test", base_ref="main", base_sha="a" * 40, branch="ocx/task-001",
                    worktree="/work/repo-alpha/.claude/worktrees/task-001", tier=2, executor="claude",
                )
                machine.create_task(c)
                machine.transition_task("repo-alpha", "task-001", "held", source="hold:cli", reason="waiting on pa-base")

            for payload in (
                {"hook_event_name": "Stop"},
                {"hook_event_name": "SessionEnd"},
                {"hook_event_name": "Notification", "notification_type": "idle_prompt"},
            ):
                process_hook_stdin(json.dumps(payload), env=EXECUTOR_ENV, db_path=db, state_path=st)
                with TaskStateMachine(db, st) as machine:
                    t = machine.get_task("repo-alpha", "task-001")
                    self.assertEqual(t.state, "held")
                    self.assertEqual(t.reason, "waiting on pa-base")


class PlannerNotifyOnlyWhenAppliedTests(unittest.TestCase):
    """A rejected or held transition must never ping the planner."""

    ENV = {**EXECUTOR_ENV, "OCX_PLANNER_PANE": "w9:p1", "OCX_PLANNER_SESSION": "demo-session"}

    def setUp(self):
        import tempfile
        from ocx.contracts import build_contract
        from ocx.state_machine import TaskStateMachine

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.db, self.state = root / "ocx.db", root / "state.json"
        with TaskStateMachine(self.db, self.state) as machine:
            machine.create_task(build_contract(
                task_id="task-001", project="repo-alpha", repo_root="/work/repo-alpha",
                goal="notify test", base_ref="main", base_sha="a" * 40, branch="ocx/task-001",
                worktree="/work/repo-alpha/.claude/worktrees/task-001", tier=2, executor="claude",
            ))

    def machine_call(self, name, *args, **kwargs):
        from ocx.state_machine import TaskStateMachine

        with TaskStateMachine(self.db, self.state) as machine:
            return getattr(machine, name)(*args, **kwargs)

    def task(self):
        return self.machine_call("get_task", "repo-alpha", "task-001")

    def run_hook(self, env=None, raw='{"hook_event_name":"Stop"}'):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        process_hook_stdin(
            raw, env=env or self.ENV, db_path=self.db, state_path=self.state, notify_runner=verified(runner))
        return runner

    def test_applied_transition_notifies_once(self):
        self.machine_call("transition_task", "repo-alpha", "task-001", "running",
                          source="run", herdr_pane_id="w1:p5", herdr_state="working")
        runner = self.run_hook()
        self.assertEqual(self.task().state, "ready_to_merge")
        runner.assert_called_once()
        self.assertEqual(runner.call_args[0][0][5], "w9:p1")
        self.assertIn("-> ready_to_merge", runner.call_args[0][0][6])

    def test_held_task_never_notifies(self):
        self.machine_call("transition_task", "repo-alpha", "task-001", "held",
                          source="hold:cli", reason="waiting on base")
        for raw in ('{"hook_event_name":"Stop"}', '{"hook_event_name":"SessionEnd"}'):
            runner = self.run_hook(raw=raw)
            runner.assert_not_called()
        self.assertEqual(self.task().state, "held")

    def test_transition_rejected_for_wrong_pane_never_notifies(self):
        self.machine_call("transition_task", "repo-alpha", "task-001", "running",
                          source="run", herdr_pane_id="w1:p9", herdr_state="working")
        runner = self.run_hook()
        runner.assert_not_called()
        self.assertEqual(self.task().state, "running")
        self.assertEqual(self.task().herdr_pane_id, "w1:p9")

    def test_codex_notify_rejected_never_notifies_and_applied_does(self):
        self.machine_call("transition_task", "repo-alpha", "task-001", "running",
                          source="run", herdr_pane_id="w1:p9", herdr_state="working")
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        process_codex_notify('{"type":"agent-turn-complete"}', env=self.ENV, db_path=self.db,
                             state_path=self.state, notify_runner=runner)
        runner.assert_not_called()
        self.machine_call("transition_task", "repo-alpha", "task-001", "running",
                          source="run", herdr_pane_id="w1:p5", herdr_state="working")
        process_codex_notify('{"type":"agent-turn-complete"}', env=self.ENV, db_path=self.db,
                             state_path=self.state, notify_runner=runner)
        runner.assert_called_once()
        self.assertEqual(self.task().state, "ready_to_merge")

    def test_custom_transition_fn_that_reports_other_state_does_not_notify(self):
        runner = Mock()
        redirected = Mock(return_value=Mock(state="held", updated_at="2026-12-01T00:00:00+00:00"))
        process_hook_stdin('{"hook_event_name":"Stop"}', env=self.ENV, transition_fn=redirected, notify_runner=runner)
        runner.assert_not_called()
        applied = Mock(return_value=Mock(state="ready_to_merge", updated_at="2026-12-01T00:00:00+00:00"))
        sent = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        process_hook_stdin('{"hook_event_name":"Stop"}', env=self.ENV, transition_fn=applied, notify_runner=sent)
        sent.assert_called_once()


class EmptyTurnGuardTests(unittest.TestCase):
    """A turn that ends with 0 commits and a clean tree must not become ready_to_merge."""

    ENV = {**EXECUTOR_ENV, "OCX_PLANNER_PANE": "w9:p1", "OCX_PLANNER_SESSION": "demo-session",
           "PITLOOP_EXECUTOR_STOP_GRACE_SEC": "0"}

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True,
        ).stdout.strip()

    def setUp(self):
        from ocx.contracts import build_contract
        from ocx.state_machine import TaskStateMachine

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo = root / "worktree"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.git("config", "commit.gpgsign", "false")
        (self.repo / "seed.txt").write_text("seed\n")
        self.git("add", "seed.txt")
        self.git("commit", "-q", "-m", "seed")
        self.base_sha = self.git("rev-parse", "HEAD")
        self.db, self.state = root / "ocx.db", root / "state.json"
        with TaskStateMachine(self.db, self.state) as machine:
            machine.create_task(build_contract(
                task_id="task-001", project="repo-alpha", repo_root=str(self.repo),
                goal="empty turn guard", base_ref="main", base_sha=self.base_sha,
                branch="ocx/task-001", worktree=str(self.repo), tier=2, executor="claude",
            ))
            machine.transition_task(
                "repo-alpha", "task-001", "running",
                source="run", herdr_pane_id="w1:p5", herdr_state="working",
            )

    def task(self):
        from ocx.state_machine import TaskStateMachine

        with TaskStateMachine(self.db, self.state) as machine:
            return machine.get_task("repo-alpha", "task-001")

    def finish(self, how):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        if how == "stop":
            process_hook_stdin(
                '{"hook_event_name":"Stop"}', env=self.ENV,
                db_path=self.db, state_path=self.state, notify_runner=verified(runner),
            )
        else:
            process_codex_notify(
                '{"type":"agent-turn-complete"}', env=self.ENV,
                db_path=self.db, state_path=self.state, notify_runner=verified(runner),
            )
        return runner

    def test_zero_commits_clean_tree_needs_you(self):
        for how in ("stop", "codex"):
            with self.subTest(how=how):
                self.setUp()
                runner = self.finish(how)
                current = self.task()
                self.assertEqual(current.state, "needs_you")
                self.assertIn("0 commits", current.reason)
                runner.assert_called_once()
                self.assertIn("-> needs_you", runner.call_args[0][0][6])

    def test_startup_stop_is_noop_without_event_or_notification(self):
        from ocx.state_machine import TaskStateMachine

        runner = Mock()
        with TaskStateMachine(self.db, self.state) as machine:
            count = machine.connection.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]
        result = process_hook_stdin(
            '{"hook_event_name":"Stop"}',
            env={**self.ENV, "PITLOOP_EXECUTOR_STOP_GRACE_SEC": "15"},
            db_path=self.db, state_path=self.state, notify_runner=runner,
        )
        self.assertIsNone(result)
        self.assertEqual(self.task().state, "running")
        runner.assert_not_called()
        with TaskStateMachine(self.db, self.state) as machine:
            self.assertEqual(machine.connection.execute(
                "SELECT COUNT(*) FROM task_events").fetchone()[0], count)

    def test_startup_guard_boundaries_and_live_status(self):
        from dataclasses import replace
        from ocx.hooks import _executor_stop_is_premature

        action = classify_claude_hook({"hook_event_name": "Stop"}, self.ENV)
        task = replace(self.task(), started_at="1970-01-01T00:01:40Z")
        idle = lambda *_: False
        working = Mock(return_value=True)
        for age, expected in ((0, True), (14.99, True), (15, False), (60, False)):
            with self.subTest(age=age):
                self.assertEqual(_executor_stop_is_premature(
                    task, action, {}, now_epoch=100 + age, is_pane_working_fn=idle,
                ), expected)
        self.assertTrue(_executor_stop_is_premature(
            task, action, {}, now_epoch=160, is_pane_working_fn=working))
        working.assert_called_once_with("w1:p5", "")
        for started in (None, "invalid"):
            self.assertFalse(_executor_stop_is_premature(
                replace(task, started_at=started), action, {}, now_epoch=101,
                is_pane_working_fn=working))
        for state in ("needs_you", "failed"):
            self.assertFalse(_executor_stop_is_premature(
                replace(task, state=state), action, {}, now_epoch=101))
        self.assertFalse(_executor_stop_is_premature(
            task, replace(action, reason="executor session ended"), {}, now_epoch=101))
        self.assertFalse(_executor_stop_is_premature(
            task, action, {}, now_epoch=101, grace_sec=0, is_pane_working_fn=working))
        self.assertTrue(_executor_stop_is_premature(
            task, action, {"PITLOOP_EXECUTOR_STOP_GRACE_SEC": "invalid"}, now_epoch=101))

    def test_session_end_still_reports_empty_turn_during_grace(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0))
        process_hook_stdin(
            '{"hook_event_name":"SessionEnd"}',
            env={**self.ENV, "PITLOOP_EXECUTOR_STOP_GRACE_SEC": "15"},
            db_path=self.db, state_path=self.state, notify_runner=verified(runner),
        )
        self.assertEqual(self.task().state, "needs_you")
        runner.assert_called_once()

    def test_one_commit_ahead_is_ready_to_merge(self):
        for how in ("stop", "codex"):
            with self.subTest(how=how):
                self.setUp()
                (self.repo / "work.txt").write_text("work\n")
                self.git("add", "work.txt")
                self.git("commit", "-q", "-m", "work")
                runner = self.finish(how)
                self.assertEqual(self.task().state, "ready_to_merge")
                self.assertIn("-> ready_to_merge", runner.call_args[0][0][6])

    def test_dirty_tree_at_base_is_ready_to_merge(self):
        (self.repo / "seed.txt").write_text("edited\n")
        self.finish("stop")
        self.assertEqual(self.task().state, "ready_to_merge")

    def test_untracked_file_at_base_is_ready_to_merge(self):
        (self.repo / "new.txt").write_text("new\n")
        self.finish("stop")
        self.assertEqual(self.task().state, "ready_to_merge")

    def test_base_ref_used_when_base_sha_is_empty(self):
        from ocx.hooks import _worktree_has_no_changes

        self.git("branch", "-M", "main")
        task = Mock(worktree=str(self.repo), base_sha="", base_ref="main")
        self.assertTrue(_worktree_has_no_changes(task))
        (self.repo / "new.txt").write_text("new\n")
        self.assertFalse(_worktree_has_no_changes(task))

    def test_helper_fails_open(self):
        from ocx.hooks import _worktree_has_no_changes

        self.assertFalse(_worktree_has_no_changes(None))
        self.assertFalse(_worktree_has_no_changes(Mock(worktree="", base_sha="a")))
        self.assertFalse(_worktree_has_no_changes(Mock(worktree="/nonexistent/path", base_sha="a")))
        with tempfile.TemporaryDirectory() as plain:
            self.assertFalse(_worktree_has_no_changes(Mock(worktree=plain, base_sha="a")))
        self.assertFalse(_worktree_has_no_changes(Mock(worktree=str(self.repo), base_sha="", base_ref="")))
        with patch("ocx.hooks.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 3.0)):
            self.assertFalse(_worktree_has_no_changes(Mock(worktree=str(self.repo), base_sha=self.base_sha)))


class FixUpStopTests(unittest.TestCase):
    """A Stop never promotes a failed or review-blocked task; only Stage 1 and the critic do."""

    ENV = EmptyTurnGuardTests.ENV
    git = EmptyTurnGuardTests.git
    setUp = EmptyTurnGuardTests.setUp
    task = EmptyTurnGuardTests.task
    finish = EmptyTurnGuardTests.finish

    def put_in_state(self, state):
        from ocx.state_machine import TaskStateMachine

        with TaskStateMachine(self.db, self.state) as machine:
            if state == "archived":
                machine.transition_task("repo-alpha", "task-001", "archived", source="clean")
            else:
                machine.transition_task(
                    "repo-alpha", "task-001", state, source="verify:fail", reason="Stage 1 failed: acceptance",
                )

    def commit_fix(self):
        (self.repo / "fix.txt").write_text("fix\n")
        self.git("add", "fix.txt")
        self.git("commit", "-q", "-m", "fix")

    def test_failed_stays_failed_on_stop_and_pings_planner_once_unchanged(self):
        for change in ("none", "commit", "dirty"):
            with self.subTest(change=change):
                self.setUp()
                self.put_in_state("failed")
                if change == "commit":
                    self.commit_fix()
                elif change == "dirty":
                    (self.repo / "seed.txt").write_text("edited\n")
                runner = self.finish("stop")
                current = self.task()
                self.assertEqual(current.state, "failed")
                self.assertEqual(current.reason, "Stage 1 failed: acceptance")
                # N1: the state is kept, and the planner hears about the finished fix attempt once.
                runner.assert_called_once()
                self.assertIn("repo-alpha/task-001 -> failed", runner.call_args[0][0][6])
                self.assertIn("state unchanged: Stage 1 failed: acceptance", runner.call_args[0][0][6])

    def test_non_transient_needs_you_stays_on_stop_even_with_new_commit(self):
        self.put_in_state("needs_you")
        self.commit_fix()
        runner = self.finish("stop")
        current = self.task()
        self.assertEqual(current.state, "needs_you")
        self.assertEqual(current.reason, "Stage 1 failed: acceptance")
        runner.assert_called_once()
        self.assertIn("repo-alpha/task-001 -> needs_you", runner.call_args[0][0][6])
        self.assertIn("state unchanged: Stage 1 failed: acceptance", runner.call_args[0][0][6])

    def test_held_and_archived_are_not_transitioned(self):
        for state in ("held", "archived"):
            with self.subTest(state=state):
                self.setUp()
                self.put_in_state(state)
                self.commit_fix()
                runner = self.finish("stop")
                self.assertEqual(self.task().state, state)
                runner.assert_not_called()


class StopAndSessionEndPreserveReviewBlockedTests(unittest.TestCase):
    """Stop and SessionEnd must not promote needs_you/failed to ready_to_merge (v16 hook fix)."""

    STOP = '{"hook_event_name":"Stop"}'
    SESSION_END = '{"hook_event_name":"SessionEnd","reason":"prompt_input_exit"}'

    def setUp(self):
        from ocx.contracts import build_contract
        from ocx.state_machine import TaskStateMachine

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "ocx.db"
        self.state_path = Path(directory.name) / "state.json"
        self.machine = TaskStateMachine(self.db_path, self.state_path)
        self.addCleanup(self.machine.close)
        self.machine.create_task(build_contract(
            task_id="task-001", project="repo-alpha", repo_root="repo-alpha",
            goal="Hooks must not promote review-blocked tasks",
        ))
        self.runner = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))

    def put(self, state, *, reason, rounds=0):
        self.machine.transition_task("repo-alpha", "task-001", "running", source="test",
                                     herdr_pane_id="w1:p5", herdr_state="working")
        return self.machine.transition_task(
            "repo-alpha", "task-001", state, source="test", reason=reason, review_rounds=rounds,
            herdr_pane_id="w1:p5", herdr_state="blocked" if state == "needs_you" else "done",
        )

    def fire(self, payload):
        process_hook_stdin(
            payload, env=EXECUTOR_ENV, db_path=self.db_path, state_path=self.state_path,
            notify_runner=self.runner,
        )
        return self.machine.get_task("repo-alpha", "task-001")

    def both(self):
        return (("Stop", self.STOP), ("SessionEnd", self.SESSION_END))

    def test_review_blocked_needs_you_is_preserved(self):
        for state_reason, rounds in (
            ("R2 hit round cap (7 blockers)", 2),
            ("R1 changes requested (3 blockers)", 1),
            ("ambiguity: needs owner ruling", 0),
        ):
            for name, payload in self.both():
                with self.subTest(reason=state_reason, hook=name):
                    self.put("needs_you", reason=state_reason, rounds=rounds)
                    current = self.fire(payload)
                    self.assertEqual(current.state, "needs_you")
                    self.assertEqual(current.reason, state_reason)
                    self.assertEqual(current.review_rounds, rounds)
                    self.runner.assert_not_called()

    def test_failed_is_preserved(self):
        for name, payload in self.both():
            with self.subTest(hook=name):
                self.put("failed", reason="Stage 1 failed: acceptance")
                current = self.fire(payload)
                self.assertEqual(current.state, "failed")
                self.assertEqual(current.reason, "Stage 1 failed: acceptance")
                self.runner.assert_not_called()

    def test_transient_prompt_still_recovers_on_stop(self):
        for reason in sorted(_TRANSIENT_PROMPT_REASONS - {""}):
            with self.subTest(reason=reason):
                self.put("needs_you", reason=reason, rounds=0)
                current = self.fire(self.STOP)
                self.assertEqual(current.state, "ready_to_merge")
                self.assertEqual(current.reason, "executor turn finished")

    def test_review_approved_ready_to_merge_reason_is_preserved(self):
        for name, payload in self.both():
            with self.subTest(hook=name):
                self.put("ready_to_merge", reason="R4 approved by critic", rounds=4)
                current = self.fire(payload)
                self.assertEqual(current.state, "ready_to_merge")
                self.assertEqual(current.reason, "R4 approved by critic")
                self.runner.assert_not_called()

    # --- N1: Stop on an unchanged failed/needs_you task pings the planner once -------------------
    PLANNER_ENV = {**EXECUTOR_ENV, "OCX_PLANNER_PANE": "w9:p1", "OCX_PLANNER_SESSION": "demo-session"}
    NEEDS_YOU_CASES = (
        ("R2 hit round cap (7 blockers)", 2),
        ("R1 changes requested (3 blockers)", 1),
        ("ambiguity: needs owner ruling", 0),
    )

    def planner_runner(self, status="idle", agent="claude", pane_get_returncode=0):
        """Producer-shaped planner: answers `pane get`, records every other (send) call."""
        from tests._isolation import pane_get_body

        sends = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))

        def run(command, *args, **kwargs):
            argv = [os.fsdecode(part) for part in command]
            if argv[-3:-1] == ["pane", "get"]:
                if pane_get_returncode:
                    return subprocess.CompletedProcess(argv, pane_get_returncode, "", "boom")
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps(pane_get_body(argv[-1], status, agent)), "")
            return sends(command, *args, **kwargs)

        run.sends = sends
        return run

    def fire_planner(self, payload, runner, env=None):
        process_hook_stdin(
            payload, env=env or self.PLANNER_ENV, db_path=self.db_path, state_path=self.state_path,
            notify_runner=runner,
        )
        return self.machine.get_task("repo-alpha", "task-001")

    def queue_entries(self):
        queue = self.state_path.parent / "pending-planner-pings.json"
        return json.loads(queue.read_text()) if queue.exists() else []

    def assert_one_unchanged_ping(self, runner, state, reason):
        runner.sends.assert_called_once()
        argv = runner.sends.call_args[0][0]
        self.assertEqual(argv[5], "w9:p1")
        self.assertIn(f"repo-alpha/task-001 -> {state}", argv[6])
        self.assertIn("executor turn finished", argv[6])
        self.assertIn("state unchanged", argv[6])
        self.assertIn(reason, argv[6])

    def test_stop_on_review_blocked_needs_you_pings_planner_once_with_unchanged_state(self):
        for reason, rounds in self.NEEDS_YOU_CASES:
            with self.subTest(reason=reason):
                self.put("needs_you", reason=reason, rounds=rounds)
                runner = self.planner_runner()
                current = self.fire_planner(self.STOP, runner)
                self.assertEqual(current.state, "needs_you")
                self.assertEqual(current.reason, reason)
                self.assertEqual(current.review_rounds, rounds)
                self.assert_one_unchanged_ping(runner, "needs_you", reason)

    def test_stop_on_failed_pings_planner_once_with_unchanged_state(self):
        self.put("failed", reason="Stage 1 failed: acceptance")
        runner = self.planner_runner()
        current = self.fire_planner(self.STOP, runner)
        self.assertEqual(current.state, "failed")
        self.assertEqual(current.reason, "Stage 1 failed: acceptance")
        self.assert_one_unchanged_ping(runner, "failed", "Stage 1 failed: acceptance")

    def test_codex_notify_on_unchanged_failed_pings_once(self):
        self.put("failed", reason="Stage 1 failed: acceptance")
        runner = self.planner_runner()
        process_codex_notify(
            '{"type":"agent-turn-complete"}', env=self.PLANNER_ENV, db_path=self.db_path,
            state_path=self.state_path, notify_runner=runner,
        )
        self.assertEqual(self.machine.get_task("repo-alpha", "task-001").state, "failed")
        self.assert_one_unchanged_ping(runner, "failed", "Stage 1 failed: acceptance")

    def test_unchanged_state_pings_dedupe_in_pending_queue(self):
        env = {**self.PLANNER_ENV, "OCX_STATE_PATH": str(self.state_path)}
        for state, reason, rounds in (
            ("needs_you", "R2 hit round cap (7 blockers)", 2), ("failed", "Stage 1 failed: acceptance", 0),
        ):
            with self.subTest(state=state):
                queue = self.state_path.parent / "pending-planner-pings.json"
                queue.unlink(missing_ok=True)
                self.put(state, reason=reason, rounds=rounds)
                # An unreadable `pane get` leaves the recipient unverified, so the ping is queued.
                runner = self.planner_runner(pane_get_returncode=1)
                self.fire_planner(self.STOP, runner, env)
                self.fire_planner(self.STOP, runner, env)
                runner.sends.assert_not_called()
                entries = self.queue_entries()
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0]["expected_state"], state)
                self.assertEqual(entries[0]["task_id"], "task-001")
                self.assertIn(f"-> {state}", entries[0]["message"])

    def test_busy_verified_planner_defers_and_dedupes_unchanged_state_pings(self):
        for state, reason, rounds in (
            ("needs_you", "R2 hit round cap (7 blockers)", 2), ("failed", "Stage 1 failed: acceptance", 0),
        ):
            with self.subTest(state=state):
                (self.state_path.parent / "pending-planner-pings.json").unlink(missing_ok=True)
                self.put(state, reason=reason, rounds=rounds)
                # Verified recipient (producer-shaped report) whose agent is still working.
                runner = self.planner_runner(status="working")
                with patch("ocx.hooks._spawn_pending_ping_flusher") as spawn:
                    self.fire_planner(self.STOP, runner)
                    self.fire_planner(self.STOP, runner)
                runner.sends.assert_not_called()
                spawn.assert_not_called()  # an injected runner never spawns a real flusher
                entries = self.queue_entries()
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0]["expected_state"], state)
                self.assertEqual(entries[0]["task_id"], "task-001")
                self.assertEqual(entries[0]["pane_id"], "w9:p1")
                self.assertIn(f"-> {state}", entries[0]["message"])
                self.assertIn("state unchanged", entries[0]["message"])

    def test_idle_or_done_verified_planner_still_gets_a_direct_ping(self):
        for status in ("idle", "done"):
            with self.subTest(status=status):
                self.put("failed", reason="Stage 1 failed: acceptance")
                runner = self.planner_runner(status=status)
                self.fire_planner(self.STOP, runner)
                runner.sends.assert_called_once()
                self.assertEqual(self.queue_entries(), [])

    def test_each_stop_pings_at_most_once(self):
        self.put("failed", reason="Stage 1 failed: acceptance")
        runner = self.planner_runner()
        self.fire_planner(self.STOP, runner)
        self.assertEqual(runner.sends.call_count, 1)
        self.fire_planner(self.STOP, runner)
        self.assertEqual(runner.sends.call_count, 2)

    def test_disable_switch_sends_queues_and_spawns_nothing(self):
        for name in ("PITLOOP_DISABLE_PLANNER_NOTIFY", "OCX_DISABLE_PLANNER_NOTIFY"):
            for state, reason, rounds in (
                ("needs_you", "R2 hit round cap (7 blockers)", 2), ("failed", "Stage 1 failed: acceptance", 0),
            ):
                with self.subTest(switch=name, state=state):
                    self.put(state, reason=reason, rounds=rounds)
                    env = {**self.PLANNER_ENV, "OCX_STATE_PATH": str(self.state_path), name: "1"}
                    for pane_get_returncode in (0, 1):  # verified and unverified both stay silent
                        runner = self.planner_runner(pane_get_returncode=pane_get_returncode)
                        with patch("ocx.hooks._spawn_pending_ping_flusher") as spawn:
                            current = self.fire_planner(self.STOP, runner, env)
                        self.assertEqual(current.state, state)
                        self.assertEqual(current.reason, reason)
                        runner.sends.assert_not_called()
                        spawn.assert_not_called()
                        self.assertEqual(self.queue_entries(), [])

    def test_unverified_or_wrong_recipient_refuses_delivery(self):
        for label, runner_kwargs in (
            ("wrong agent", {"agent": "zsh"}),
            ("unreadable report", {"pane_get_returncode": 1}),
        ):
            for state, reason, rounds in (
                ("needs_you", "R2 hit round cap (7 blockers)", 2), ("failed", "Stage 1 failed: acceptance", 0),
            ):
                with self.subTest(case=label, state=state):
                    self.put(state, reason=reason, rounds=rounds)
                    runner = self.planner_runner(**runner_kwargs)
                    current = self.fire_planner(self.STOP, runner)
                    self.assertEqual(current.state, state)
                    runner.sends.assert_not_called()

    def test_executor_pane_as_planner_never_receives_the_ping(self):
        self.put("failed", reason="Stage 1 failed: acceptance")
        env = {**EXECUTOR_ENV, "OCX_PLANNER_PANE": "w1:p5", "OCX_PLANNER_SESSION": "demo-session"}
        runner = self.planner_runner()
        self.fire_planner(self.STOP, runner, env)
        runner.sends.assert_not_called()

    def test_foreign_pane_session_closed_and_held_never_ping(self):
        planner_runner = self.planner_runner
        for state, reason, rounds in (
            ("needs_you", "R2 hit round cap (7 blockers)", 2), ("failed", "Stage 1 failed: acceptance", 0),
        ):
            with self.subTest(case="foreign pane", state=state):
                self.put(state, reason=reason, rounds=rounds)
                runner = planner_runner()
                current = self.fire_planner(
                    self.STOP, runner, {**self.PLANNER_ENV, "HERDR_PANE_ID": "w1:p9"})
                self.assertEqual((current.state, current.reason), (state, reason))
                self.assertEqual(current.herdr_pane_id, "w1:p5")
                runner.sends.assert_not_called()

            with self.subTest(case="foreign session", state=state):
                self.put(state, reason=reason, rounds=rounds)
                self.machine.transition_task(
                    "repo-alpha", "task-001", state, source="test", herdr_pane_id="w1:p5",
                    herdr_session="sess-a")
                runner = planner_runner()
                current = self.fire_planner(
                    self.STOP, runner, {**self.PLANNER_ENV, "HERDR_SESSION": "sess-b"})
                self.assertEqual((current.state, current.reason), (state, reason))
                runner.sends.assert_not_called()

            with self.subTest(case="closed pane", state=state):
                self.put(state, reason=reason, rounds=rounds)
                self.machine.transition_task(
                    "repo-alpha", "task-001", state, source="test", herdr_state="closed")
                runner = planner_runner()
                current = self.fire_planner(self.STOP, runner)
                self.assertEqual(current.state, state)
                runner.sends.assert_not_called()

        with self.subTest(case="HELD: reason"):
            self.put("needs_you", reason="HELD: waiting on pa-base", rounds=0)
            runner = planner_runner()
            current = self.fire_planner(self.STOP, runner)
            self.assertEqual((current.state, current.reason), ("needs_you", "HELD: waiting on pa-base"))
            runner.sends.assert_not_called()

        with self.subTest(case="held task"):
            self.put("failed", reason="Stage 1 failed: acceptance")
            self.machine.transition_task("repo-alpha", "task-001", "held", source="hold:cli",
                                         reason="waiting on base")
            for payload in (self.STOP, self.SESSION_END):
                runner = planner_runner()
                current = self.fire_planner(payload, runner)
                self.assertEqual(current.state, "held")
                runner.sends.assert_not_called()

    def test_session_end_stays_silent_with_a_planner_configured(self):
        for state, reason, rounds in (
            ("needs_you", "R2 hit round cap (7 blockers)", 2),
            ("needs_you", "ambiguity: needs owner ruling", 0),
            ("failed", "Stage 1 failed: acceptance", 0),
        ):
            with self.subTest(state=state, reason=reason):
                self.put(state, reason=reason, rounds=rounds)
                runner = self.planner_runner()
                current = self.fire_planner(self.SESSION_END, runner)
                self.assertEqual((current.state, current.reason), (state, reason))
                runner.sends.assert_not_called()

    def test_already_ready_to_merge_stays_silent_with_a_planner_configured(self):
        for name, payload in self.both():
            with self.subTest(hook=name):
                self.put("ready_to_merge", reason="R4 approved by critic", rounds=4)
                runner = self.planner_runner()
                current = self.fire_planner(payload, runner)
                self.assertEqual((current.state, current.reason), ("ready_to_merge", "R4 approved by critic"))
                runner.sends.assert_not_called()

    def test_transient_needs_you_still_recovers_and_pings_ready_to_merge(self):
        for reason in sorted(_TRANSIENT_PROMPT_REASONS - {""}):
            with self.subTest(reason=reason):
                self.put("needs_you", reason=reason, rounds=0)
                runner = self.planner_runner()
                current = self.fire_planner(self.STOP, runner)
                self.assertEqual((current.state, current.reason), ("ready_to_merge", "executor turn finished"))
                runner.sends.assert_called_once()
                self.assertIn("-> ready_to_merge", runner.sends.call_args[0][0][6])
                self.assertNotIn("state unchanged", runner.sends.call_args[0][0][6])


class PendingPingFlusherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.queue = Path(temporary.name) / "pings.json"

    def queue_task(self, task_id="task-1", state="ready_to_merge"):
        from ocx.hooks import enqueue_pending_planner_ping

        self.assertTrue(enqueue_pending_planner_ping(
            "planner", "demo-session", f"verdict for {task_id}", queue_path=self.queue,
            project="demo", task_id=task_id, expected_state=state))

    def test_purge_matches_both_identifiers_and_preserves_legacy(self):
        from ocx.hooks import enqueue_pending_planner_ping, purge_pending_planner_pings

        self.queue_task()
        self.queue_task("other")
        enqueue_pending_planner_ping("planner", "demo-session", "legacy", queue_path=self.queue)
        enqueue_pending_planner_ping("planner", "demo-session", "other project", queue_path=self.queue,
                                     project="elsewhere", task_id="task-1")
        self.assertEqual(purge_pending_planner_pings("demo", "task-1", queue_path=self.queue), 1)
        entries = json.loads(self.queue.read_text())
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0]["expected_state"], "ready_to_merge")
        self.assertEqual(purge_pending_planner_pings("demo", "task-1", queue_path=self.queue), 0)

    def test_stale_final_and_deleted_tasks_drop_before_idle_check(self):
        from ocx.contracts import build_contract
        from ocx.hooks import flush_pending_planner_pings
        from ocx.state_machine import TaskStateMachine

        for state in ("merged", "archived", "deleted"):
            with self.subTest(state=state):
                db = self.queue.parent / f"{state}.db"
                state_path = self.queue.parent / f"{state}.json"
                with TaskStateMachine(db, state_path) as machine:
                    machine.create_task(build_contract(
                        project="demo", task_id=state, repo_root=str(self.queue.parent),
                        goal="queue test", base_ref="main", base_sha="a" * 40,
                        branch=f"ocx/{state}", worktree=str(self.queue.parent / state),
                        tier=2, executor="codex"))
                    if state == "deleted":
                        machine.connection.execute("DELETE FROM tasks WHERE task_id=?", (state,))
                    else:
                        machine.connection.execute("UPDATE tasks SET state=? WHERE task_id=?", (state, state))
                    machine.connection.commit()
                self.queue_task(state)
                idle, runner = Mock(), Mock()
                self.assertEqual(flush_pending_planner_pings(
                    queue_path=self.queue, env={"OCX_DB_PATH": str(db)},
                    is_pane_idle_fn=idle, runner=runner), 0)
                idle.assert_not_called()
                runner.assert_not_called()
                self.assertEqual(json.loads(self.queue.read_text()), [])

    def test_missing_or_unreadable_db_fails_open_without_creating_db(self):
        from ocx.hooks import flush_pending_planner_pings

        db = self.queue.parent / "missing.db"
        for corrupt in (False, True):
            if corrupt:
                db.write_text("not a database")
            self.queue_task()
            runner = Mock(return_value=subprocess.CompletedProcess([], 0))
            self.assertEqual(flush_pending_planner_pings(
                queue_path=self.queue, env={"OCX_DB_PATH": str(db)},
                assume_idle=True, runner=verified(runner)), 1)
            runner.assert_called_once()
            self.assertEqual(db.exists(), corrupt)

    def test_failed_delivery_keeps_task_metadata_and_timestamp(self):
        from ocx.hooks import flush_pending_planner_pings

        self.queue_task()
        original = json.loads(self.queue.read_text())
        self.assertEqual(flush_pending_planner_pings(
            queue_path=self.queue, env={"OCX_DB_PATH": str(self.queue.parent / "missing.db")},
            assume_idle=True, runner=Mock(return_value=subprocess.CompletedProcess([], 1))), 0)
        self.assertEqual(json.loads(self.queue.read_text()), original)

    def test_busy_then_idle_delivers_only_target_session(self):
        from ocx.hooks import enqueue_pending_planner_ping, run_pending_ping_flusher

        for session in ("demo-session", "other"):
            enqueue_pending_planner_ping("w1:p1", session, f"verdict for {session}", queue_path=self.queue)
        statuses = iter([False, True])
        prompts = Mock(return_value=subprocess.CompletedProcess([], 0))
        result = run_pending_ping_flusher(
            "w1:p1", session="demo-session", queue_path=self.queue, max_attempts=2, interval_sec=0,
            runner=verified(prompts), is_pane_idle_fn=lambda *_: next(statuses), env={},
        )
        self.assertEqual(result, 0)
        prompts.assert_called_once()
        self.assertEqual(prompts.call_args.args[0][-1], "verdict for demo-session")
        remaining = json.loads(self.queue.read_text())
        self.assertEqual([entry["session"] for entry in remaining], ["other"])

    def test_empty_queue_exits_successfully_without_prompting(self):
        from ocx.hooks import run_pending_ping_flusher

        runner = Mock()
        self.assertEqual(run_pending_ping_flusher("w1:p1", queue_path=self.queue, runner=runner, env={}), 0)
        runner.assert_not_called()

    def test_bad_queue_reports_error(self):
        from ocx.hooks import run_pending_ping_flusher

        self.queue.write_text("{bad-json")
        with patch("sys.stderr") as stderr:
            self.assertEqual(run_pending_ping_flusher("w1:p1", queue_path=self.queue, env={}), 1)
        stderr.write.assert_called()



SOCK_A = "/run/tmux/server-a.sock"
SOCK_B = "/run/tmux/server-b.sock"


class FakeTmux:
    """Fake tmux for hook tests: panes map id -> (dead flag, foreground command[, @pitloop_planner])."""

    def __init__(self, panes=None, fail=None, fail_enter=False):
        self.panes = dict(panes or {})
        self.fail = fail or {}
        self.fail_enter = fail_enter
        self.calls = []

    @staticmethod
    def split(command):
        args = list(command[1:])
        if args[:1] == ["-S"]:
            return args[1], args[2:]
        return None, args

    def subs(self):
        return [self.split(call)[1][0] for call in self.calls]

    def sends(self):
        return [call for call in self.calls if self.split(call)[1][0] == "send-keys"]

    def __call__(self, command, **_kwargs):
        self.calls.append(list(command))
        if command[0] == "herdr" and command[-3:-1] == ["pane", "get"]:
            body = {"result": {"pane": {"pane_id": command[-1], "agent": "claude", "agent_status": "idle"}}}
            return subprocess.CompletedProcess([], 0, stdout=json.dumps(body), stderr="")
        socket, args = self.split(command)
        sub = args[0]
        if sub in self.fail:
            return subprocess.CompletedProcess([], 1, stdout="", stderr="no")
        if sub == "send-keys" and self.fail_enter and args[-1] == "Enter":
            return subprocess.CompletedProcess([], 1, stdout="", stderr="no")
        if sub == "display-message":
            pane = args[args.index("-t") + 1]
            if pane not in self.panes:
                return subprocess.CompletedProcess([], 1, stdout="", stderr="can't find pane")
            entry = self.panes[pane]
            dead, name = entry[0], entry[1]
            option = entry[2] if len(entry) > 2 else ""
            out = (args[-1].replace("#{pane_id}", pane).replace("#{pane_dead}", str(dead))
                   .replace("#{@pitloop_planner}", option).replace("#{pane_current_command}", name))
            return subprocess.CompletedProcess([], 0, stdout=out + "\n")
        return subprocess.CompletedProcess([], 0, stdout="")


def live(*panes, command="claude", option=""):
    return {pane: (0, command, option) for pane in panes}


def replace_action(origin):
    return HookAction(
        project="demo", task_id="t1", to_state="ready_to_merge", source="claude_hook", reason="r",
        herdr_pane_id=None, herdr_state=None, origin_pane_id=origin)


def _ok(*_args, **_kwargs):
    return subprocess.CompletedProcess([], 0, stdout="", stderr="")


PLANNER = {"OCX_PLANNER_PANE": "%1", "OCX_PLANNER_SESSION": SOCK_A}


class TmuxPlannerWakeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.queue = Path(temporary.name) / "pings.json"
        self.missing_db = str(Path(temporary.name) / "none.db")

    @staticmethod
    def action(to_state="ready_to_merge", reason="done"):
        return HookAction(
            project="demo", task_id="t1", to_state=to_state, source="hook:stop", reason=reason,
            herdr_pane_id=None, herdr_state=None)

    # ---- addresses -----------------------------------------------------------------
    def test_planner_owner_discovery_order_and_socket(self):
        from ocx.hooks import planner_owner_from_env

        self.assertEqual(
            planner_owner_from_env({"TMUX_PANE": "%4", "TMUX": f"{SOCK_A},9,0"}), ("%4", SOCK_A))
        self.assertEqual(planner_owner_from_env({"TMUX_PANE": " %4 "}), ("%4", ""))
        self.assertEqual(
            planner_owner_from_env({"TMUX_PANE": "%4", "HERDR_PANE_ID": "w1:p2", "HERDR_SESSION": "s"}),
            ("w1:p2", "s"))
        self.assertEqual(
            planner_owner_from_env({"TMUX_PANE": "%4", "TMUX": f"{SOCK_A},9,0", "HERDR_PANE_ID": "w1:p2",
                                    "OCX_PLANNER_PANE": "%9", "OCX_PLANNER_SESSION": SOCK_B}),
            ("%9", SOCK_B))
        self.assertEqual(planner_owner_from_env({"TMUX": f"{SOCK_A},9,0"}), ("", ""))
        self.assertEqual(planner_owner_from_env({}), ("", ""))

    def test_explicit_tmux_planner_pane_without_session_takes_the_ambient_server(self):
        from ocx.hooks import planner_owner_from_env

        for socket in (SOCK_A, SOCK_B):  # the same %1 resolves to whichever server runs the planner
            with self.subTest(socket=socket):
                self.assertEqual(
                    planner_owner_from_env({"OCX_PLANNER_PANE": "%1", "TMUX": f"{socket},9,0"}),
                    ("%1", socket))
        self.assertEqual(planner_owner_from_env({"OCX_PLANNER_PANE": "%1"}), ("%1", ""))
        self.assertEqual(
            planner_owner_from_env({"OCX_PLANNER_PANE": "%1", "OCX_PLANNER_SESSION": SOCK_B,
                                    "TMUX": f"{SOCK_A},9,0"}), ("%1", SOCK_B))
        self.assertEqual(  # a Herdr pane never takes a tmux socket
            planner_owner_from_env({"OCX_PLANNER_PANE": "w1:p2", "TMUX": f"{SOCK_A},9,0"}),
            ("w1:p2", ""))

    def test_an_executor_never_infers_its_own_server_for_an_explicit_planner_pane(self):
        from ocx.hooks import planner_owner_from_env

        for role in ("executor", "Executor", " EXECUTOR "):
            for socket in (SOCK_A, SOCK_B):
                with self.subTest(role=role, socket=socket):
                    self.assertEqual(
                        planner_owner_from_env({"OCX_PLANNER_PANE": "%1", "OCX_ROLE": role,
                                                "TMUX": f"{socket},9,0", "TMUX_PANE": "%7"}),
                        ("%1", ""))
        # An executor that was told the planner's server keeps it; planners and role-less callers infer.
        self.assertEqual(
            planner_owner_from_env({"OCX_PLANNER_PANE": "%1", "OCX_PLANNER_SESSION": SOCK_B,
                                    "OCX_ROLE": "executor", "TMUX": f"{SOCK_A},9,0"}), ("%1", SOCK_B))
        self.assertEqual(
            planner_owner_from_env({"OCX_PLANNER_PANE": "%1", "OCX_ROLE": "planner",
                                    "TMUX": f"{SOCK_A},9,0"}), ("%1", SOCK_A))

    def test_review_verdict_fallback_in_an_executor_never_targets_its_own_server(self):
        from types import SimpleNamespace
        from ocx.hooks import notify_planner_review_verdict, resolve_review_planner

        task = SimpleNamespace(planner_pane_id="", planner_session="")
        for socket in (SOCK_A, SOCK_B):  # two servers, both with a %1: neither may be guessed
            env = {"OCX_PLANNER_PANE": "%1", "OCX_ROLE": "executor", "TMUX_PANE": "%5",
                   "TMUX": f"{socket},9,0"}
            with self.subTest(socket=socket):
                pane, session = resolve_review_planner(task, env)
                self.assertEqual((pane, session), ("%1", ""))
                tmux = FakeTmux(live("%1"))
                self.assertFalse(notify_planner_review_verdict(
                    project="demo", task_id="t1", round_num=1, verdict="pass", blockers=0,
                    notes=0, to_state="ready_to_merge", planner_pane=pane, planner_session=session,
                    current_pane="%5", env=env, runner=tmux, queue_path=self.queue,
                    spawn_flusher=False))
                self.assertEqual(tmux.sends(), [])
        planner_env = {"OCX_PLANNER_PANE": "%1", "OCX_ROLE": "planner", "TMUX": f"{SOCK_B},9,0"}
        self.assertEqual(resolve_review_planner(task, planner_env), ("%1", SOCK_B))

    def test_resolve_review_planner_prefers_persisted_then_tmux_env(self):
        from types import SimpleNamespace
        from ocx.hooks import resolve_review_planner

        env = {"TMUX_PANE": "%4", "TMUX": f"{SOCK_A},9,0"}
        task = SimpleNamespace(planner_pane_id="%1", planner_session=SOCK_B)
        self.assertEqual(resolve_review_planner(task, env), ("%1", SOCK_B))
        task = SimpleNamespace(planner_pane_id="", planner_session="")
        self.assertEqual(resolve_review_planner(task, env), ("%4", SOCK_A))

    def test_current_pane_prefers_herdr_then_tmux(self):
        from ocx.hooks import current_pane_from_env

        self.assertEqual(current_pane_from_env({"HERDR_PANE_ID": "w1:p2", "TMUX_PANE": "%3"}), "w1:p2")
        self.assertEqual(current_pane_from_env({"TMUX_PANE": "%3"}), "%3")
        self.assertEqual(current_pane_from_env({}), "")

    # ---- origin of worker hooks ----------------------------------------------------
    def test_classify_populates_tmux_origin_address(self):
        env = {"OCX_ROLE": "executor", "OCX_PROJECT": "p", "OCX_TASK_ID": "t",
               "TMUX_PANE": "%10", "TMUX": f"{SOCK_A},9,0"}
        for payload in (
            {"hook_event_name": "Stop"},
            {"hook_event_name": "SessionEnd", "reason": "other"},
            {"hook_event_name": "Notification", "notification_type": "permission_prompt"},
        ):
            with self.subTest(event=payload["hook_event_name"]):
                action = classify_claude_hook(payload, env)
                self.assertEqual(action.origin_pane_id, f"%10@{SOCK_A}")
                self.assertIsNone(action.herdr_pane_id)
        herdr_first = classify_claude_hook(
            {"hook_event_name": "Stop"}, {**env, "HERDR_PANE_ID": "w1:p5"})
        self.assertEqual((herdr_first.origin_pane_id, herdr_first.herdr_pane_id), ("w1:p5", "w1:p5"))
        self.assertIsNone(classify_claude_hook(
            {"hook_event_name": "Stop"}, {k: v for k, v in env.items() if k != "TMUX_PANE"}
        ).origin_pane_id)

    def test_hooks_with_an_ambiguous_bare_tmux_origin_are_ignored(self):
        env = {"OCX_ROLE": "executor", "OCX_PROJECT": "p", "OCX_TASK_ID": "t", "TMUX_PANE": "%10"}
        for tmux_value in (None, "", "relative,1,0"):
            with self.subTest(tmux=tmux_value):
                scoped = dict(env) if tmux_value is None else {**env, "TMUX": tmux_value}
                for payload in ({"hook_event_name": "Stop"},
                                {"hook_event_name": "SessionEnd", "reason": "other"}):
                    self.assertIsNone(classify_claude_hook(payload, scoped))

    # ---- sending -------------------------------------------------------------------
    def test_notify_checks_the_pane_then_types_literally_then_presses_enter(self):
        from ocx.hooks import notify_planner_message

        tmux = FakeTmux(live("%1"))
        message = "[pitloop] demo/t1 -> needs_you (it's $(x) \"q\")"
        self.assertTrue(notify_planner_message(message, {**PLANNER, "TMUX_PANE": "%2"}, runner=tmux))
        self.assertEqual(tmux.calls[0][:6], ["tmux", "-S", SOCK_A, "display-message", "-p", "-t"])
        self.assertEqual(tmux.calls[1], ["tmux", "-S", SOCK_A, "send-keys", "-t", "%1", "-l", message])
        self.assertEqual(tmux.calls[2], ["tmux", "-S", SOCK_A, "send-keys", "-t", "%1", "Enter"])

    def test_delivery_without_an_explicit_server_socket_is_refused(self):
        from ocx.hooks import notify_planner_message, notify_planner_pane

        for env in (
            {"OCX_PLANNER_PANE": "%1"},
            {"OCX_PLANNER_PANE": "%1", "OCX_PLANNER_SESSION": "demo-session"},  # a name, not a socket path
            {"OCX_PLANNER_PANE": "%1", "TMUX": f"{SOCK_A},1,0"},  # the executor's server is not the planner's
        ):
            with self.subTest(env=env):
                tmux = FakeTmux(live("%1"))
                self.assertFalse(notify_planner_message("hi", env, runner=tmux))
                self.assertFalse(notify_planner_pane(self.action(), env, runner=tmux))
                self.assertEqual(tmux.calls, [])

    def test_persisted_owner_supplies_the_server_for_an_env_pane_without_one(self):
        from ocx.hooks import notify_planner_message

        tmux = FakeTmux(live("%1"))
        self.assertTrue(notify_planner_message(
            "hi", {"OCX_PLANNER_PANE": "%1"}, runner=tmux, fallback_owner=("%1", SOCK_B)))
        self.assertTrue(all(call[:3] == ["tmux", "-S", SOCK_B] for call in tmux.calls))
        other = FakeTmux(live("%1"))
        self.assertFalse(notify_planner_message(  # a different persisted pane says nothing about this one
            "hi", {"OCX_PLANNER_PANE": "%1"}, runner=other, fallback_owner=("%2", SOCK_B)))
        self.assertEqual(other.calls, [])

    def test_two_servers_with_the_same_pane_id_only_the_named_server_is_touched(self):
        from ocx.hooks import notify_planner_message, planner_owner_from_env

        # Planner side: the same explicit %1 resolves against the planner's own server.
        pane, session = planner_owner_from_env({"OCX_PLANNER_PANE": "%1", "TMUX": f"{SOCK_B},1,0"})
        tmux = FakeTmux(live("%1"))
        self.assertTrue(notify_planner_message(
            "hi", {"OCX_PLANNER_PANE": pane, "OCX_PLANNER_SESSION": session,
                   "TMUX_PANE": "%1", "TMUX": f"{SOCK_A},1,0"}, runner=tmux))
        self.assertTrue(all(call[:3] == ["tmux", "-S", SOCK_B] for call in tmux.calls))

    def test_notify_keeps_herdr_path_for_herdr_panes(self):
        from ocx.hooks import notify_planner_message

        runner = Mock(side_effect=_ok)
        self.assertTrue(notify_planner_message(
            "hi", {"OCX_PLANNER_PANE": "w1:p2", "OCX_PLANNER_SESSION": "demo-session"}, runner=verified(runner)))
        runner.assert_called_once()
        self.assertEqual(runner.call_args.args[0], ["herdr", "--session", "demo-session", "agent", "prompt", "w1:p2", "hi"])

    def test_only_recognised_coding_agents_receive_text(self):
        from ocx.hooks import notify_planner_message, notify_planner_pane

        refused = (
            "pwsh", "pwsh-preview", "nu", "ssh", "vim", "nvim", "emacs", "less", "top", "htop", "python3",
            "node", "2.1.5", "herdr", "sh", "bash", "zsh", "fish", "dash", "ksh", "csh", "tcsh",
            "login", "-zsh", "/bin/zsh", "ZSH", "claude-evil", "myclaude", "",
        )
        for command in refused:
            with self.subTest(command=command):
                tmux = FakeTmux({"%1": (0, command)})
                self.assertFalse(notify_planner_message("hi", PLANNER, runner=tmux))
                self.assertFalse(notify_planner_pane(self.action(), PLANNER, runner=tmux))
                self.assertEqual(tmux.sends(), [])
        for command in ("claude", "codex", "agy", "gemini", "Claude", "/usr/local/bin/claude"):
            with self.subTest(command=command):
                tmux = FakeTmux({"%1": (0, command)})
                self.assertTrue(notify_planner_message("hi", PLANNER, runner=tmux))
                self.assertEqual(len(tmux.sends()), 2)

    def test_pane_marker_does_not_bypass_the_foreground_command_check(self):
        from ocx.hooks import notify_planner_message, notify_planner_pane

        # A pane once marked as a planner that has dropped back to a shell, ssh or pwsh is refused.
        for command in ("zsh", "bash", "ssh", "pwsh", "nu", "vim", "node", "2.1.5", ""):
            with self.subTest(command=command):
                tmux = FakeTmux(live("%1", command=command, option="1"))
                self.assertFalse(notify_planner_message("hi", PLANNER, runner=tmux))
                self.assertFalse(notify_planner_pane(self.action(), PLANNER, runner=tmux))
                self.assertEqual(tmux.sends(), [])
        tmux = FakeTmux({"%1": (1, "claude", "1")})  # a dead pane is never a recipient
        self.assertFalse(notify_planner_message("hi", PLANNER, runner=tmux))
        self.assertEqual(tmux.sends(), [])
        tmux = FakeTmux(live("%1", command="claude", option="1"))  # the allowlist alone decides
        self.assertTrue(notify_planner_message("hi", PLANNER, runner=tmux))

    def test_a_marked_pane_that_returns_to_a_shell_is_refused_on_the_next_delivery(self):
        from ocx.hooks import notify_planner_message

        tmux = FakeTmux(live("%1", command="claude", option="1"))
        self.assertTrue(notify_planner_message("first", PLANNER, runner=tmux))
        for command in ("zsh", "ssh", "pwsh"):
            with self.subTest(command=command):
                tmux.panes["%1"] = (0, command, "1")
                tmux.calls.clear()
                self.assertFalse(notify_planner_message("second", PLANNER, runner=tmux))
                self.assertEqual(tmux.sends(), [])

    def test_missing_pane_is_never_typed_into(self):
        from ocx.hooks import notify_planner_message

        tmux = FakeTmux({})
        self.assertFalse(notify_planner_message("hi", PLANNER, runner=tmux))
        self.assertEqual(tmux.sends(), [])

    def test_probe_asks_for_liveness_and_the_command_in_one_query(self):
        from ocx.hooks import notify_planner_message

        tmux = FakeTmux(live("%1"))
        notify_planner_message("hi", PLANNER, runner=tmux)
        self.assertEqual(
            tmux.calls[0][-1], "#{pane_id}\t#{pane_dead}\t#{pane_current_command}")

    def test_enter_is_not_sent_when_typing_fails(self):
        from ocx.hooks import notify_planner_message

        tmux = FakeTmux(live("%1"), fail={"send-keys": True})
        self.assertFalse(notify_planner_message("hi", PLANNER, runner=tmux))
        self.assertEqual(len(tmux.sends()), 1)

    def test_failed_enter_after_successful_typing_reports_failure(self):
        from ocx.hooks import notify_planner_message, notify_planner_pane

        tmux = FakeTmux(live("%1"), fail_enter=True)
        self.assertFalse(notify_planner_message("hi", PLANNER, runner=tmux))
        self.assertEqual([call[-1] for call in tmux.sends()], ["hi", "Enter"])
        tmux = FakeTmux(live("%1"), fail_enter=True)
        self.assertFalse(notify_planner_pane(self.action(), PLANNER, runner=tmux))
        self.assertEqual(len(tmux.sends()), 2)

    def test_self_ping_prevention_is_socket_aware(self):
        from ocx.hooks import notify_planner_message, notify_planner_pane

        suppressed = (
            {**PLANNER, "TMUX_PANE": "%1", "TMUX": f"{SOCK_A},1,0"},
            {**PLANNER, "TMUX_PANE": "%1"},  # own server unknown
            {"OCX_PLANNER_PANE": "w1:p2", "HERDR_PANE_ID": "w1:p2"},
        )
        for env in suppressed:
            with self.subTest(env=env):
                tmux = FakeTmux(live("%1"))
                self.assertFalse(notify_planner_message("hi", env, runner=tmux))
                self.assertFalse(notify_planner_pane(self.action(), env, runner=tmux))
                self.assertEqual(tmux.calls, [])

    def test_fallback_owner_matching_own_pane_and_socket_makes_no_calls(self):
        from ocx.hooks import notify_planner_message, notify_planner_pane

        env = {"TMUX_PANE": "%1", "TMUX": f"{SOCK_A},1,0"}
        for name, send in (
            ("pane", lambda tmux: notify_planner_pane(
                self.action(), env, runner=tmux, fallback_owner=("%1", SOCK_A))),
            ("message", lambda tmux: notify_planner_message(
                "hi", env, runner=tmux, fallback_owner=("%1", SOCK_A))),
        ):
            with self.subTest(name=name):
                tmux = FakeTmux(live("%1"))
                self.assertFalse(send(tmux))
                self.assertEqual(tmux.calls, [])
        tmux = FakeTmux(live("%1"))  # same pane id, other server: delivered
        self.assertTrue(notify_planner_pane(
            self.action(), env, runner=tmux, fallback_owner=("%1", SOCK_B)))
        self.assertTrue(all(call[:3] == ["tmux", "-S", SOCK_B] for call in tmux.calls))

    def test_same_pane_id_on_another_server_is_not_a_self_ping(self):
        from ocx.hooks import notify_planner_message

        tmux = FakeTmux(live("%1"))
        env = {"OCX_PLANNER_PANE": "%1", "OCX_PLANNER_SESSION": SOCK_B,
               "TMUX_PANE": "%1", "TMUX": f"{SOCK_A},1,0"}
        self.assertTrue(notify_planner_message("hi", env, runner=tmux))
        self.assertTrue(all(call[:3] == ["tmux", "-S", SOCK_B] for call in tmux.calls))

    def test_notify_planner_pane_uses_fallback_owner_and_state_filter(self):
        from ocx.hooks import notify_planner_pane

        tmux = FakeTmux(live("%1"))
        self.assertTrue(notify_planner_pane(
            self.action(), {"TMUX_PANE": "%2"}, runner=tmux, fallback_owner=("%1", SOCK_A)))
        typed = tmux.sends()[0]
        self.assertEqual(typed[:6], ["tmux", "-S", SOCK_A, "send-keys", "-t", "%1"])
        self.assertEqual(typed[-1], "[pitloop] demo/t1 -> ready_to_merge (done)")
        quiet = FakeTmux(live("%1"))
        self.assertFalse(notify_planner_pane(self.action("running"), PLANNER, runner=quiet))
        self.assertEqual(quiet.calls, [])

    def test_disable_flag_applies_even_with_an_injected_runner(self):
        from ocx.hooks import notify_planner_message

        env = {**PLANNER, "OCX_DISABLE_PLANNER_NOTIFY": "1"}
        with patch("ocx.hooks.subprocess.run") as real:
            self.assertFalse(notify_planner_message("hi", env))
            real.assert_not_called()
        injected = FakeTmux(live("%1"))
        self.assertFalse(notify_planner_message("hi", env, runner=injected))
        self.assertEqual(injected.calls, [])  # the disable holds with an injected runner too (#237)

    def test_runner_exception_is_swallowed(self):
        from ocx.hooks import notify_planner_message

        self.assertFalse(notify_planner_message(
            "hi", PLANNER, runner=Mock(side_effect=OSError("no tmux"))))

    # ---- queue / flush -------------------------------------------------------------
    def queue_ping(self, pane="%1", session=SOCK_A, message="verdict"):
        from ocx.hooks import enqueue_pending_planner_ping

        self.assertTrue(enqueue_pending_planner_ping(pane, session, message, queue_path=self.queue))

    def flush(self, tmux, env=None, **kwargs):
        from ocx.hooks import flush_pending_planner_pings

        return flush_pending_planner_pings(
            queue_path=self.queue, env={"OCX_DB_PATH": self.missing_db, **(env or {})},
            runner=tmux, **kwargs)

    def test_flush_delivers_when_the_pane_runs_an_agent(self):
        self.queue_ping()
        tmux = FakeTmux(live("%1"))
        self.assertEqual(self.flush(tmux), 1)
        self.assertEqual(tmux.subs(), ["display-message", "display-message", "send-keys", "send-keys"])
        self.assertEqual(tmux.sends()[0], ["tmux", "-S", SOCK_A, "send-keys", "-t", "%1", "-l", "verdict"])
        self.assertEqual(json.loads(self.queue.read_text()), [])

    def test_flush_keeps_entries_for_unrecognised_dead_or_missing_panes(self):
        for label, panes in (
            ("shell", {"%1": (0, "zsh")}), ("pwsh", {"%1": (0, "pwsh")}), ("ssh", {"%1": (0, "ssh")}),
            ("dead", {"%1": (1, "claude")}), ("missing", {}),
        ):
            with self.subTest(label=label):
                self.queue.unlink(missing_ok=True)
                self.queue_ping()
                tmux = FakeTmux(panes)
                self.assertEqual(self.flush(tmux), 0)
                self.assertEqual(tmux.sends(), [])
                self.assertEqual(len(json.loads(self.queue.read_text())), 1)

    def test_flush_never_types_into_a_server_less_entry(self):
        self.queue_ping(session="")
        tmux = FakeTmux(live("%1"))
        self.assertEqual(self.flush(tmux, assume_idle=True), 0)
        self.assertEqual(tmux.calls, [])
        self.assertEqual(len(json.loads(self.queue.read_text())), 1)

    def test_flush_refuses_a_pane_that_turns_into_a_shell_after_the_idle_check(self):
        self.queue_ping()
        tmux = FakeTmux({"%1": (0, "zsh")})
        self.assertEqual(self.flush(tmux, assume_idle=True), 0)
        self.assertEqual(tmux.sends(), [])
        self.assertEqual(len(json.loads(self.queue.read_text())), 1)  # re-queued, not typed

    def test_flush_drops_entry_when_an_executor_would_ping_its_own_pane(self):
        self.queue_ping("%1", message="mine")
        self.queue_ping("%2", message="theirs")
        tmux = FakeTmux(live("%1", "%2"))
        env = {"OCX_ROLE": "executor", "TMUX_PANE": "%1", "TMUX": f"{SOCK_A},1,0"}
        self.assertEqual(self.flush(tmux, env, assume_idle=True), 1)
        self.assertEqual([call[call.index("-t") + 1] for call in tmux.sends()], ["%2", "%2"])
        self.assertEqual(json.loads(self.queue.read_text()), [])

    def test_executor_flush_keeps_same_pane_id_on_another_server(self):
        self.queue_ping("%1", SOCK_B, "other server")
        tmux = FakeTmux(live("%1"))
        env = {"OCX_ROLE": "executor", "TMUX_PANE": "%1", "TMUX": f"{SOCK_A},1,0"}
        self.assertEqual(self.flush(tmux, env, assume_idle=True), 1)
        self.assertTrue(all(call[:3] == ["tmux", "-S", SOCK_B] for call in tmux.calls))

    def test_planner_flushing_its_own_pane_still_delivers(self):
        self.queue_ping("%1")
        tmux = FakeTmux(live("%1"))
        env = {"OCX_ROLE": "planner", "TMUX_PANE": "%1", "TMUX": f"{SOCK_A},1,0"}
        self.assertEqual(self.flush(tmux, env, assume_idle=True), 1)

    def test_flush_mixed_herdr_and_tmux_entries_use_their_own_transport(self):
        self.queue_ping("%1", message="tmux one")
        self.queue_ping("w1:p2", "demo-session", "herdr one")
        tmux = FakeTmux(live("%1"))
        self.assertEqual(self.flush(tmux, assume_idle=True), 2)
        self.assertIn(["tmux", "-S", SOCK_A, "send-keys", "-t", "%1", "-l", "tmux one"], tmux.calls)
        self.assertIn(["herdr", "--session", "demo-session", "agent", "prompt", "w1:p2", "herdr one"], tmux.calls)

    # ---- review verdict ------------------------------------------------------------
    def verdict(self, **overrides):
        from ocx.hooks import notify_planner_review_verdict

        args = dict(
            project="demo", task_id="t1", round_num=1, verdict="pass", blockers=0, notes=2,
            to_state="ready_to_merge", planner_pane="%1", planner_session=SOCK_A, current_pane="%5",
            env={}, queue_path=self.queue, spawn_flusher=False)
        args.update(overrides)
        return notify_planner_review_verdict(**args)

    def test_review_verdict_to_tmux_planner_sends_keys_with_the_planner_socket(self):
        tmux = FakeTmux(live("%1"))
        self.assertTrue(self.verdict(runner=tmux))
        self.assertEqual(tmux.subs(), ["display-message", "send-keys", "send-keys"])
        self.assertIn("R1 PASS", tmux.sends()[0][-1])
        self.assertEqual(tmux.sends()[1][-3:], ["-t", "%1", "Enter"])
        self.assertTrue(all(call[:3] == ["tmux", "-S", SOCK_A] for call in tmux.calls))

    def test_review_verdict_to_an_unrecognised_pane_or_unknown_server_is_not_typed(self):
        for command in ("bash", "pwsh", "ssh", "vim"):
            with self.subTest(command=command):
                tmux = FakeTmux({"%1": (0, command)})
                self.assertFalse(self.verdict(runner=tmux))
                self.assertEqual(tmux.sends(), [])
        tmux = FakeTmux(live("%1"))
        self.assertFalse(self.verdict(runner=tmux, planner_session=""))
        self.assertEqual(tmux.calls, [])

    def test_review_verdict_in_planner_own_tmux_pane_checks_liveness_then_sends(self):
        tmux = FakeTmux(live("%1"))
        env = {"TMUX_PANE": "%1", "TMUX": f"{SOCK_A},1,0"}
        with patch("ocx.hooks.subprocess.run", side_effect=tmux):
            self.assertTrue(self.verdict(current_pane="%1", env=env))
        self.assertEqual(tmux.subs(), ["display-message", "display-message", "send-keys", "send-keys"])

    def test_review_verdict_queues_when_own_tmux_pane_is_not_ready(self):
        env = {"TMUX_PANE": "%1", "TMUX": f"{SOCK_A},1,0"}
        for label, panes in (("dead", {"%1": (1, "claude")}), ("shell", {"%1": (0, "zsh")}),
                             ("pwsh", {"%1": (0, "pwsh")}), ("gone", {})):
            with self.subTest(label=label):
                self.queue.unlink(missing_ok=True)
                tmux = FakeTmux(panes)
                with patch("ocx.hooks.subprocess.run", side_effect=tmux):
                    self.assertFalse(self.verdict(current_pane="%1", env=env))
                self.assertEqual(tmux.sends(), [])
                self.assertEqual(len(json.loads(self.queue.read_text())), 1)

    def test_review_verdict_never_types_into_an_executors_own_pane(self):
        tmux = FakeTmux(live("%1"))
        self.assertFalse(self.verdict(
            current_pane="%1",
            env={"OCX_ROLE": "executor", "TMUX_PANE": "%1", "TMUX": f"{SOCK_A},1,0"}, runner=tmux))
        self.assertEqual(tmux.calls, [])
        self.assertFalse(self.queue.exists())

    def test_review_verdict_same_pane_id_on_another_server_is_sent_not_queued(self):
        tmux = FakeTmux(live("%1"))
        env = {"TMUX_PANE": "%1", "TMUX": f"{SOCK_A},1,0"}
        self.assertTrue(self.verdict(current_pane="%1", planner_session=SOCK_B, env=env, runner=tmux))
        self.assertTrue(all(call[:3] == ["tmux", "-S", SOCK_B] for call in tmux.calls))
        self.assertFalse(self.queue.exists())

if __name__ == "__main__":
    unittest.main()


class SessionQualifiedHookTests(unittest.TestCase):
    """CP03-3: a hook carries its Herdr session; another session's identical pane ID is ignored."""

    def setUp(self):
        from ocx.contracts import build_contract
        from ocx.state_machine import TaskStateMachine

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "ocx.db"
        self.state_path = Path(directory.name) / "state.json"
        self.machine = TaskStateMachine(self.db_path, self.state_path)
        self.addCleanup(self.machine.close)
        for task_id in ("task-001", "task-002"):
            self.machine.create_task(build_contract(
                task_id=task_id, project="repo-alpha", repo_root="repo-alpha", goal="g",
            ))
        self.machine.transition_task("repo-alpha", "task-001", "running", source="run:herdr",
                                     herdr_pane_id="w1:p3", herdr_session="alpha", herdr_state="working")
        self.machine.transition_task("repo-alpha", "task-002", "running", source="run:herdr",
                                     herdr_pane_id="w1:p3", herdr_session="beta", herdr_state="working")

    def hook(self, task_id, session, event='{"hook_event_name":"Stop"}'):
        env = {**EXECUTOR_ENV, "OCX_TASK_ID": task_id, "HERDR_PANE_ID": "w1:p3"}
        if session is not None:
            env["HERDR_SESSION"] = session
        return process_hook_stdin(event, env=env, db_path=self.db_path, state_path=self.state_path,
                                  is_pane_working_fn=lambda *_a: False, grace_sec=0)

    def task(self, task_id):
        return self.machine.get_task("repo-alpha", task_id)

    def test_classify_records_origin_session_only_for_herdr_panes(self):
        action = classify_claude_hook({"hook_event_name": "Stop"}, {**EXECUTOR_ENV, "HERDR_SESSION": "beta"})
        self.assertEqual(action.origin_session, "beta")
        tmux_env = {k: v for k, v in EXECUTOR_ENV.items() if k != "HERDR_PANE_ID"}
        self.assertIsNone(classify_claude_hook(
            {"hook_event_name": "Stop"}, {**tmux_env, "HERDR_SESSION": "beta"}).origin_session)
        self.assertIsNone(classify_claude_hook({"hook_event_name": "Stop"}, EXECUTOR_ENV).origin_session)

    def test_cp03_3_hook_from_another_session_is_skipped(self):
        events = len(self.machine.get_events("repo-alpha", "task-001"))
        self.hook("task-001", "beta", '{"hook_event_name":"SessionEnd","reason":"crash"}')
        task = self.task("task-001")
        self.assertEqual((task.state, task.herdr_pane_id), ("running", "w1:p3"))
        self.assertEqual(len(self.machine.get_events("repo-alpha", "task-001")), events)
        # The beta task keeps its own pane too.
        self.assertEqual(self.task("task-002").herdr_pane_id, "w1:p3")

    def test_hook_from_the_bound_session_applies(self):
        self.hook("task-001", "alpha", '{"hook_event_name":"SessionEnd","reason":"crash"}')
        self.assertEqual(self.task("task-001").state, "failed")
        self.assertEqual(self.task("task-002").state, "running")

    def test_sessionless_hook_keeps_legacy_behavior(self):
        self.hook("task-001", None, '{"hook_event_name":"SessionEnd","reason":"crash"}')
        self.assertEqual(self.task("task-001").state, "failed")
