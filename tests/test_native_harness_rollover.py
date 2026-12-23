"""Hermetic tests for native multi-harness rollover adapter and hook installer."""

from __future__ import annotations

from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

from ocx import harness_hooks
from ocx.harness_hooks import (
    default_pending_rollover_dir,
    handle_rollover_event,
    install_harness_hooks,
    run_pane_clear,
)
from ocx.rollover import list_active_subagents, load_session_identity, record_session_identity
from ocx.schema import RolloverPolicySpec

# Synthetic profile wording. The core texts are neutral, so tests of the richer handoff
# structure pass it in explicitly, the way a profile's workflow.toml would.
PROFILE_POLICY = RolloverPolicySpec(
    request_handoff_template=(
        "Context reached {pct}% ({threshold_pct}% rollover trigger). Write a concise <=400-word "
        "handoff to `{target_path}` with this exact structure. "
        "Header (one line): <role> (<pane>) · Playbook: <path or none> · Waiting on user: yes (<what>) / no. "
        "Take the role from the role stamp, launcher/pane title, or prior handoff; never guess it from cwd. "
        "(1) ## Intent & locked rulings: goal, state, verbatim user rulings/approvals with IDs, SHAs, and blockers. "
        "(2) ## Active work & monitors: open packets/PRs, unpushed commits, pending doc/status sync, "
        "and the monitor/status commands needed to re-attach. "
        "(3) ## Next three actions: exact next steps; at most two on-demand file pointers, "
        "no startup reading list. "
        "Do not start new work; finish writing the file and stop."
    ),
    resume_nudge_template=(
        "Context rollover complete ({harness}). Handoff saved at {handoff_path}; "
        "If `Waiting on user` is `yes`, report state and wait; otherwise re-attach listed monitors "
        "and start from the \"Next three actions\" section of the handoff. "
        "If anything looks truncated or missing, read {handoff_path} in full first."
    ),
    session_start_prefix_template=(
        "Pitloop auto-rollover handoff loaded from `{handoff_path}`. "
        "If `Waiting on user` is `yes`, report state and wait; otherwise re-attach "
        "listed monitors and start from `## Next three actions` below; "
        "read `{handoff_path}` directly if any section was omitted.\n\n"
    ),
    fallback_warning_template=(
        "WARNING: Pitloop auto-rollover fell back to an auto-generated stub "
        "(no handoff file was found at `{handoff_path}`). Recover locked rulings from "
        "your handoff directory or STATUS.md before acting.\n\n"
    ),
)


class PendingHandoffOwnershipTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.owner = dict(cwd=str(self.root), pane_id="w1:p1", profile="work", herdr_session="work", harness="codex")
        self.pending = self.root / "pending"
        self.paths = harness_hooks._stage_pending_handoff(
            pending_dir=self.pending, handoff_path=self.root / "handoff.md", session_id="old",
            now_epoch=100, **self.owner,
        )

    def consume(self, **changes):
        return harness_hooks._consume_pending_handoff(
            pending_dir=self.pending, session_id="new", now_epoch=101, **{**self.owner, **changes},
        )

    def test_foreign_owners_and_original_conversation_leave_markers_intact(self):
        original = {p: p.read_bytes() for p in self.paths}
        for changes in ({"profile": "personal"}, {"herdr_session": "demo-session"}, {"harness": "claude"},
                        {"cwd": str(self.root / "other")}, {"profile": ""}):
            with self.subTest(changes=changes):
                self.assertIsNone(self.consume(**changes))
                for path, content in original.items():
                    self.assertEqual(path.read_bytes(), content)
        self.assertIsNone(harness_hooks._consume_pending_handoff(
            pending_dir=self.pending, session_id="old", now_epoch=101, **self.owner,
        ))
        self.assertTrue(all(p.exists() for p in self.paths))
        self.assertEqual(self.consume()["from_session"], "old")
        self.assertFalse(any(p.exists() for p in self.paths))

    def test_consuming_own_pane_marker_keeps_foreign_cwd_sibling(self):
        sibling = self.paths[1]
        foreign = {**json.loads(sibling.read_text()), "herdr_session": "demo-session"}
        sibling.write_text(json.dumps(foreign))
        self.assertEqual(self.consume()["herdr_session"], "work")
        self.assertEqual(json.loads(sibling.read_text()), foreign)

    def test_corrupt_markers_are_pruned_without_deleting_foreign_valid_owner(self):
        for pane_body, mtime, pane_survives in (
            ("{bad-json", 100, True),
            ("{bad-json", -2000, False),
            (json.dumps({"profile": "personal", "ts": 100}), -2000, True),
        ):
            with self.subTest(pane_body=pane_body, mtime=mtime):
                pane, cwd = self.paths
                pane.write_text(pane_body)
                os.utime(pane, (mtime, mtime))
                cwd.write_text("[not-an-object")
                foreign_key = harness_hooks._pending_keys(
                    self.owner["cwd"], "", profile="personal", harness="codex",
                )[0]
                foreign_cwd = self.pending / f"{foreign_key}.json"
                foreign_cwd.write_text("{foreign-corrupt")
                self.assertIsNone(self.consume())
                self.assertEqual(pane.exists(), pane_survives)
                self.assertFalse(cwd.exists())
                self.assertEqual(foreign_cwd.read_text(), "{foreign-corrupt")

    def test_realpath_cwd_and_default_optional_owners(self):
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        self.assertIsNotNone(self.consume(cwd=str(alias)))
        harness_hooks._stage_pending_handoff(
            pending_dir=self.pending, cwd=str(alias), pane_id="", handoff_path=self.root / "h.md",
            session_id="old", now_epoch=100,
        )
        self.assertIsNotNone(harness_hooks._consume_pending_handoff(
            pending_dir=self.pending, cwd=str(self.root), pane_id="", now_epoch=101,
        ))

    def test_staging_cannot_replace_marker_during_owner_validation(self):
        validated = threading.Event()
        release = threading.Event()
        staged = threading.Event()
        matches = harness_hooks._pending_owner_matches

        def validate(data, **owner):
            validated.set()
            if not release.wait(5):
                raise TimeoutError("test did not release consumer")
            return matches(data, **owner)

        def stage_foreign():
            try:
                return harness_hooks._stage_pending_handoff(
                    pending_dir=self.pending, handoff_path=self.root / "foreign.md", session_id="foreign",
                    now_epoch=100, **{**self.owner, "profile": "personal"},
                )
            finally:
                staged.set()

        with ThreadPoolExecutor(max_workers=2) as pool, unittest.mock.patch(
            "ocx.harness_hooks._pending_owner_matches", side_effect=validate,
        ):
            consumer = pool.submit(self.consume)
            try:
                self.assertTrue(validated.wait(5))
                writer = pool.submit(stage_foreign)
                self.assertFalse(staged.wait(0.2), "writer replaced a marker while consumer was validating it")
            finally:
                release.set()
            self.assertEqual(consumer.result(timeout=5)["profile"], "work")
            foreign_paths = writer.result(timeout=5)
        for path in foreign_paths:
            self.assertEqual(json.loads(path.read_text())["profile"], "personal")


class PaneClearBoundaryTests(unittest.TestCase):
    def test_retry_uses_scoped_marker_and_rechecks_subagents(self):
        from ocx.rollover import record_subagent_start

        for marker_session, late_subagent, expected_clears in (("demo-session", False, 2), ("other", False, 1), ("demo-session", True, 1)):
            with self.subTest(marker_session=marker_session, late_subagent=late_subagent), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pending = root / "pending"
                harness_hooks._stage_pending_handoff(
                    pending_dir=pending, cwd=str(root), pane_id="w1:p1", harness="codex",
                    herdr_session=marker_session, profile="work", handoff_path=root / "h.md", session_id="old",
                )
                calls = []

                def runner(argv, **kwargs):
                    calls.append(argv)
                    if late_subagent and "run" in argv:
                        record_subagent_start("old", "late", state_dir=root)
                    return subprocess.CompletedProcess(argv, 0)

                result = run_pane_clear(
                    harness="codex", pane_id="w1:p1", handoff_path=str(root / "h.md"),
                    herdr_session="demo-session", session_id="old", state_dir=root, profile="work", cwd=str(root),
                    pending_dir=pending, runner=runner, sleep_fn=lambda _: None,
                )
                self.assertEqual(sum("run" in c for c in calls), expected_clears)
                self.assertEqual(result["ok"], not late_subagent)
                if late_subagent:
                    self.assertTrue(result["reason"].startswith("clear_blocked:"))
                    self.assertFalse(any("prompt" in c for c in calls))

    def test_detached_worker_receives_complete_owner_and_source_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            options = dict(
                env={"PITLOOP_PROFILE": "work", "HERDR_SESSION": "demo-session", "HERDR_PANE_ID": "w1:p1"},
                state_dir=root / "state",
            )
            payload = {"session_id": "old", "cwd": str(root), "pct": 60}
            handle_rollover_event("codex", "stop", payload, **options)
            with unittest.mock.patch("ocx.harness_hooks.subprocess.Popen") as spawn:
                handle_rollover_event("codex", "stop", payload, **options)
            argv = spawn.call_args.args[0]
            for flag, value in (("--profile", "work"), ("--session-id", "old"), ("--cwd", str(root)),
                                ("--herdr-session", "demo-session"), ("--state-dir", str(root / "state"))):
                self.assertEqual(argv[argv.index(flag) + 1], value)
            self.assertLess(argv.index("--profile"), argv.index("rollover"))


class SessionBirthRolloverTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.worktree = self.repo / ".claude" / "worktrees" / "t1"
        self.worktree.mkdir(parents=True)
        self.state = self.root / "state"

    def call(self, event, cwd, *, env=None, session_id="birth", **payload):
        return handle_rollover_event(
            "claude", event, {"session_id": session_id, "cwd": str(cwd), **payload},
            env={} if env is None else env, state_dir=self.state, spawn_clear=False,
            now_epoch=100,
        )

    def assert_rollover_targets_repo(self, env):
        request = self.call("stop", self.worktree, env=env, pct=63)
        self.assertEqual(request.get("decision"), "block")
        state = json.loads((self.state / "sessions" / "birth.json").read_text())
        self.assertEqual(state["phase"], "HANDOFF_REQUESTED")
        target = Path(state["handoff_path"])
        self.assertTrue(target.is_relative_to(self.repo))
        self.assertFalse(target.is_relative_to(self.worktree))
        self.call("stop", self.worktree, env=env, pct=63)
        self.assertTrue(target.is_file())
        self.assertIn(str(self.repo), target.read_text())
        pending = self.state / "pending"
        keys = harness_hooks._pending_keys(str(self.repo), "", harness="claude")
        markers = list(pending.glob("*.json"))
        self.assertEqual({p.stem for p in markers}, set(keys))
        self.assertEqual(json.loads(markers[0].read_text())["cwd"], str(self.repo))

    def test_planner_cd_keeps_handoff_and_pending_marker_at_birth_root(self):
        self.call("session-start", self.repo)
        self.assert_rollover_targets_repo({})
        injected = self.call("session-start", self.repo, session_id="fresh")
        self.assertIn("handoff loaded", injected["hookSpecificOutput"]["additionalContext"])

    def test_existing_session_uses_claude_project_dir_without_birth_record(self):
        self.assert_rollover_targets_repo({"CLAUDE_PROJECT_DIR": str(self.repo)})

    def test_unrelated_ambient_project_dir_does_not_reclassify_executor(self):
        env = {"CLAUDE_PROJECT_DIR": str(self.root / "other")}
        identity = harness_hooks.resolve_session_identity({"cwd": str(self.worktree)}, env, state_dir=self.state)
        self.assertEqual(identity.role, "executor")
        self.assertEqual(identity.launch_cwd, str(self.worktree))
        self.assertEqual(self.call("stop", self.worktree, env=env, pct=63), {})

    def test_executor_birth_remains_executor_after_cd_out_of_worktree(self):
        for role in (None, "executor", "critic", "delegate"):
            with self.subTest(role=role):
                sid = role or "inferred"
                self.call("session-start", self.worktree, session_id=sid,
                          env={"OCX_ROLE": role} if role else {})
                identity = load_session_identity(sid, state_dir=self.state)
                self.assertEqual(identity.role, role or "executor")
                self.assertEqual(self.call("stop", self.repo, session_id=sid, pct=63), {})
                self.assertEqual(load_session_identity(sid, state_dir=self.state), identity)

    def test_repeated_session_start_does_not_change_birth_identity(self):
        for harness in ("claude", "agy", "codex"):
            for cwd in (self.repo, self.worktree):
                handle_rollover_event(harness, "session-start", {"session_id": harness, "cwd": str(cwd)},
                                      env={}, state_dir=self.state, now_epoch=100 if cwd == self.repo else 200)
            identity = load_session_identity(harness, state_dir=self.state)
            self.assertEqual((identity.role, identity.launch_cwd, identity.recorded_at),
                             ("planner", str(self.repo), 100.0))

    def test_workspace_project_dir_wins_over_mutable_cwd(self):
        payload = {"cwd": str(self.worktree), "workspace": {
            "project_dir": str(self.repo), "current_dir": str(self.worktree),
        }}
        identity = harness_hooks.resolve_session_identity(payload, {}, state_dir=self.state)
        self.assertEqual((identity.role, identity.launch_cwd), ("planner", str(self.repo)))

    def test_workspace_project_dir_is_stripped(self):
        identity = harness_hooks.resolve_session_identity(
            {"cwd": str(self.worktree), "workspace": {"project_dir": f"  {self.repo}  "}},
            {}, state_dir=self.state,
        )
        self.assertEqual((identity.role, identity.launch_cwd), ("planner", str(self.repo)))

    def test_unwritable_identity_state_keeps_session_start_banner(self):
        self.state.write_text("a file cannot contain identity directories")
        context = self.repo / "context.md"
        context.write_text("Resume the active task.")
        response = handle_rollover_event(
            "claude", "session-start", {"session_id": "birth", "cwd": str(self.repo)},
            env={}, state_dir=self.state, pending_dir=self.root / "pending",
            extra_context_files=("context.md",), now_epoch=100,
        )
        self.assertIn("Resume the active task.", response["hookSpecificOutput"]["additionalContext"])
        identity = harness_hooks.resolve_session_identity(
            {"session_id": "birth", "cwd": str(self.repo)}, {},
            state_dir=self.state, persist=True, now_epoch=100,
        )
        self.assertEqual((identity.role, identity.launch_cwd, identity.recorded_at),
                         ("planner", str(self.repo), 100.0))

    def test_invalid_identity_key_falls_back_in_memory(self):
        with unittest.mock.patch.object(harness_hooks, "record_session_identity", side_effect=ValueError("invalid key")):
            identity = harness_hooks.resolve_session_identity(
                {"session_id": "birth", "cwd": str(self.repo)}, {},
                state_dir=self.state, persist=True, now_epoch=100,
            )
        self.assertEqual((identity.session_id, identity.role, identity.launch_cwd),
                         ("birth", "planner", str(self.repo)))

    def test_launch_cwd_project_dir_guard_handles_empty_relative_and_symlink_paths(self):
        alias = self.root / "alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        env = {"CLAUDE_PROJECT_DIR": str(alias)}
        for cwd in ("", str(self.repo), str(self.repo / "sub"), str(self.worktree)):
            self.assertEqual(harness_hooks._extract_launch_cwd({}, env, fallback_cwd=cwd), str(alias))
        for project in ("relative", str(self.root / "repo-other"), ""):
            self.assertEqual(harness_hooks._extract_launch_cwd(
                {}, {"CLAUDE_PROJECT_DIR": project}, fallback_cwd=str(self.repo)), str(self.repo))

    def test_explicit_birth_role_wins_without_rewriting_planner_record(self):
        self.call("session-start", self.repo)
        for role in (" Executor ", " CRITIC ", " DELEGATE "):
            env = {"OCX_ROLE": role}
            for persist in (False, True):
                identity = harness_hooks.resolve_session_identity(
                    {"session_id": "birth", "cwd": str(self.repo)}, env,
                    state_dir=self.state, persist=persist,
                )
                self.assertEqual(identity.role, role.strip().lower())
            self.assertEqual(self.call("stop", self.repo, env=env, pct=63), {})
        self.assertEqual(load_session_identity("birth", state_dir=self.state).role, "planner")

    def test_pitloop_role_is_honored_without_the_legacy_variable(self):
        for index, role in enumerate(("executor", "critic", " Delegate ")):
            with self.subTest(role=role):
                expected = role.strip().lower()
                env = {"PITLOOP_ROLE": role}
                resolved = harness_hooks.resolve_session_identity(
                    {"session_id": f"resolved-{index}", "cwd": str(self.repo)}, env,
                    state_dir=self.state, persist=True, now_epoch=100,
                )
                self.assertEqual(resolved.role, expected)
                sid = f"handled-{index}"
                self.call("session-start", self.repo, session_id=sid, env=env)
                self.assertEqual(load_session_identity(sid, state_dir=self.state).role, expected)
                self.assertEqual(self.call("stop", self.repo, session_id=sid, env=env, pct=63), {})

    def test_pitloop_role_takes_precedence_and_blank_falls_back(self):
        for env, expected in (
            ({"PITLOOP_ROLE": "critic", "OCX_ROLE": "executor"}, "critic"),
            ({"PITLOOP_ROLE": "  ", "OCX_ROLE": "executor"}, "executor"),
            ({"PITLOOP_ROLE": "planner", "OCX_ROLE": "executor"}, "planner"),
        ):
            with self.subTest(env=env):
                identity = harness_hooks.resolve_session_identity(
                    {"cwd": str(self.repo)}, env, state_dir=self.state,
                )
                self.assertEqual(identity.role, expected)

    def test_excluded_cwd_writes_no_new_identity(self):
        for index, env in enumerate(({}, {"PITLOOP_ROLE": "executor"}, {"OCX_ROLE": "critic"})):
            with self.subTest(env=env):
                out = handle_rollover_event(
                    "claude", "session-start", {"session_id": f"ex-{index}", "cwd": str(self.worktree)},
                    env=env, state_dir=self.state, exclude_paths=(str(self.repo),),
                )
                self.assertEqual(out, {})
                self.assertIsNone(load_session_identity(f"ex-{index}", state_dir=self.state))
        handle_rollover_event(
            "claude", "session-start", {"session_id": "env-ex", "cwd": str(self.repo)},
            env={"PITLOOP_ROLLOVER_EXCLUDE_PATHS": str(self.repo)}, state_dir=self.state,
        )
        self.assertFalse((self.state / "identities").exists())

    def test_hook_events_keep_the_birth_record_active(self):
        self.call("session-start", self.repo)
        path = self.state / "identities" / "birth.json"
        original = path.read_bytes()
        for event in ("stop", "subagent-start", "subagent-stop"):
            with self.subTest(event=event):
                os.utime(path, (1, 1))
                self.call(event, self.repo, agent_id="child", pct=10)
                self.assertEqual(path.stat().st_mtime, 100)
                self.assertEqual(path.read_bytes(), original)
        self.call("stop", self.repo, session_id="unrecorded", pct=10)
        self.assertFalse((self.state / "identities" / "unrecorded.json").exists())

    def test_subagent_without_cwd_uses_record_or_explicit_role_only(self):
        for role in (None, "planner", "executor", "critic"):
            with self.subTest(role=role):
                sid = role or "unrecorded"
                if role:
                    record_session_identity(sid, role=role, launch_cwd=str(self.repo), state_dir=self.state)
                payload = {"session_id": sid, "agent_id": "child"}
                for event in ("subagent-start", "subagent-stop"):
                    handle_rollover_event("claude", event, payload, env={"PWD": str(self.worktree)},
                                          state_dir=self.state)
                    expected = ["child"] if event == "subagent-start" and role in (None, "planner") else []
                    self.assertEqual([a["agent_id"] for a in list_active_subagents(sid, state_dir=self.state)], expected)

    def test_launch_root_controls_exclusions_and_extra_context(self):
        self.call("session-start", self.repo)
        (self.repo / "note.txt").write_text("launch root context")
        (self.worktree / "note.txt").write_text("shell context")
        response = handle_rollover_event(
            "claude", "session-start", {"session_id": "birth", "cwd": str(self.worktree)},
            env={}, state_dir=self.state, extra_context_files=("note.txt",),
        )
        self.assertIn("launch root context", response["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(handle_rollover_event(
            "claude", "stop", {"session_id": "birth", "cwd": str(self.root / "elsewhere"), "pct": 63},
            env={}, state_dir=self.state, exclude_paths=(str(self.repo),),
        ), {})


class NativeHarnessRolloverTests(unittest.TestCase):
    def test_agy_native_defer_on_not_fully_idle_then_continue_then_session_start_inject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "planner-ws"
            ws.mkdir()
            state_dir = root / "rollover-state"
            ctx_dir = root / "ctx"
            ctx_dir.mkdir()
            cid = "agy-conv-001"
            (ctx_dir / f"pitloop-ctx-{cid}.json").write_text(
                json.dumps({"session_id": cid, "pct": 52, "pane_id": "w2:p4", "ts": time.time()}),
                encoding="utf-8",
            )
            env = {"HERDR_PANE_ID": "w2:p4", "HERDR_SESSION": "work"}

            # 1. Stop while fullyIdle=False (subagent/background task running) -> defer cleanly!
            out1 = handle_rollover_event(
                "agy", "stop",
                {"conversationId": cid, "cwd": str(ws), "fullyIdle": False, "terminationReason": "NO_TOOL_CALL"},
                env=env, state_dir=state_dir, ctx_dirs=(ctx_dir,), spawn_clear=False,
            )
            self.assertEqual(out1, {})

            # 2. Stop with ERROR / USER_CANCELED -> never roll over
            out_err = handle_rollover_event(
                "agy", "stop",
                {"conversationId": cid, "cwd": str(ws), "fullyIdle": True, "terminationReason": "USER_CANCELED"},
                env=env, state_dir=state_dir, ctx_dirs=(ctx_dir,), spawn_clear=False,
            )
            self.assertEqual(out_err, {})

            # 3. Stop when fullyIdle=True -> native Antigravity {"decision": "continue", "reason": ...}!
            out2 = handle_rollover_event(
                "agy", "stop",
                {"conversationId": cid, "cwd": str(ws), "fullyIdle": True, "terminationReason": "NO_TOOL_CALL"},
                env=env, state_dir=state_dir, ctx_dirs=(ctx_dir,), spawn_clear=False,
            )
            self.assertEqual(out2.get("decision"), "continue")
            self.assertIn("handoff", out2.get("reason", "").lower())

            # 4. Phase 2 Stop -> creates fallback handoff if unwritten, stages pending marker, spawns clear
            spawned: list[dict] = []
            out3 = handle_rollover_event(
                "agy", "stop",
                {"conversationId": cid, "cwd": str(ws), "fullyIdle": True, "continuationActive": True},
                env=env, state_dir=state_dir, ctx_dirs=(ctx_dir,),
                clear_spawner=lambda **kw: spawned.append(kw),
            )
            self.assertEqual(out3, {})
            self.assertEqual(len(spawned), 1)
            self.assertEqual(spawned[0]["harness"], "agy")
            self.assertEqual(spawned[0]["pane_id"], "w2:p4")
            self.assertTrue(Path(spawned[0]["handoff_path"]).is_file())

            # 5a. PreInvocation/SessionStart on the SAME pre-clear conversation MUST NOT consume or inject!
            same_conv = handle_rollover_event(
                "agy", "session-start",
                {"conversationId": cid, "cwd": str(ws)},
                env=env, state_dir=state_dir,
            )
            self.assertEqual(same_conv, {})

            # 5b. SessionStart on fresh conversation -> injects via Antigravity injectSteps once!
            out4 = handle_rollover_event(
                "agy", "session-start",
                {"conversationId": "agy-conv-002", "cwd": str(ws)},
                env=env, state_dir=state_dir,
            )
            self.assertIn("injectSteps", out4)
            msg = out4["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Pitloop auto-rollover handoff loaded", msg)

            # Second SessionStart does not double-inject
            out5 = handle_rollover_event(
                "agy", "session-start",
                {"conversationId": "agy-conv-003", "cwd": str(ws)},
                env=env, state_dir=state_dir,
            )
            self.assertEqual(out5, {})

    def test_agy_planner_response_transcript_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "planner-ws"
            ws.mkdir()
            state_dir = root / "rollover-state"
            transcript = root / "transcript.jsonl"
            transcript.write_text(
                json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": 350000, "cache_read_tokens": 200000}) + "\n",
                encoding="utf-8",
            )
            out = handle_rollover_event(
                "agy", "stop",
                {"conversationId": "agy-tr-1", "cwd": str(ws), "transcriptPath": str(transcript), "fullyIdle": True},
                env={}, state_dir=state_dir, spawn_clear=False,
            )
            self.assertEqual(out.get("decision"), "continue")
            self.assertIn("55%", out.get("reason", ""))

    def test_claude_native_subagent_defer_drain_and_executor_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "planner-ws"
            ws.mkdir()
            state_dir = root / "rollover-state"
            sid = "claude-sess-001"
            env = {"HERDR_PANE_ID": "w2:p1"}

            # Executor AND critic sessions MUST be skipped completely on Stop and SessionStart across harnesses
            for role_val in ("executor", "critic"):
                for harness_name in ("claude", "agy", "codex"):
                    role_out = handle_rollover_event(
                        harness_name, "stop",
                        {"session_id": sid, "conversationId": sid, "cwd": str(ws), "pct": 65, "fullyIdle": True},
                        env={**env, "OCX_ROLE": role_val}, state_dir=state_dir, spawn_clear=False,
                    )
                    self.assertEqual(role_out, {}, (harness_name, role_val))

            # Excluded workspace roots (and their nested subdirectories) MUST be skipped cleanly
            excluded_root = root / "managed-tree"
            excluded_sub = excluded_root / "projects" / "app"
            excluded_sub.mkdir(parents=True)
            for harness_name in ("claude", "agy", "codex"):
                ex_out = handle_rollover_event(
                    harness_name, "stop",
                    {"session_id": "ex-1", "conversationId": "ex-1", "cwd": str(excluded_sub), "pct": 65, "fullyIdle": True},
                    env=env, state_dir=state_dir, spawn_clear=False,
                    exclude_paths=(str(excluded_root),),
                )
                self.assertEqual(ex_out, {}, harness_name)
            # Non-excluded sibling path still triggers normally
            non_ex = handle_rollover_event(
                "agy", "stop",
                {"conversationId": "non-ex-1", "cwd": str(ws), "pct": 65, "fullyIdle": True},
                env=env, state_dir=state_dir, spawn_clear=False,
                exclude_paths=(str(excluded_root),),
            )
            self.assertEqual(non_ex.get("decision"), "continue")

            # SubagentStart -> Stop at 55% defers
            handle_rollover_event(
                "claude", "subagent-start",
                {"session_id": sid, "agent_id": "sub-a"},
                env=env, state_dir=state_dir,
            )
            deferred = handle_rollover_event(
                "claude", "stop",
                {"session_id": sid, "cwd": str(ws), "pct": 55},
                env=env, state_dir=state_dir, spawn_clear=False,
            )
            self.assertEqual(deferred, {})

            # SubagentStop -> next Stop returns Claude {"decision": "block", ...}
            handle_rollover_event(
                "claude", "subagent-stop",
                {"session_id": sid, "agent_id": "sub-a"},
                env=env, state_dir=state_dir,
            )
            req = handle_rollover_event(
                "claude", "stop",
                {"session_id": sid, "cwd": str(ws), "pct": 55},
                env=env, state_dir=state_dir, spawn_clear=False,
            )
            self.assertEqual(req.get("decision"), "block")

            # Phase 2 Stop + SessionStart injection (Claude hookSpecificOutput)
            handle_rollover_event(
                "claude", "stop",
                {"session_id": sid, "cwd": str(ws), "pct": 55},
                env=env, state_dir=state_dir, spawn_clear=False,
            )
            inj = handle_rollover_event(
                "claude", "session-start",
                {"session_id": "claude-sess-002", "cwd": str(ws)},
                env=env, state_dir=state_dir,
            )
            self.assertEqual(inj["hookSpecificOutput"]["hookEventName"], "SessionStart")
            self.assertIn("Pitloop auto-rollover handoff loaded", inj["hookSpecificOutput"]["additionalContext"])

    def test_pane_clear_uses_harness_specific_reset_command(self) -> None:
        for harness, expected_cmd in (("claude", "/clear"), ("agy", "/clear"), ("codex", "/new")):
            calls: list[list[str]] = []
            def fake_runner(argv, **kw):
                calls.append(list(argv))
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            with tempfile.TemporaryDirectory() as tmp:
                res = run_pane_clear(
                    harness=harness,
                    pane_id="w2:p4",
                    handoff_path=str(Path(tmp) / "h.md"),
                    herdr_session="work",
                    pending_dir=Path(tmp),
                    runner=fake_runner,
                    sleep_fn=lambda _: None,
                )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["command"], expected_cmd)
            self.assertTrue(any("pane" in c and "run" in c and expected_cmd in c for c in calls))

    def test_install_dry_run_apply_idempotent_and_uninstall_preserves_existing_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # Pre-seed existing Claude, Codex, and Antigravity user hooks
            (home / ".claude").mkdir()
            (home / ".claude" / "settings.json").write_text(json.dumps({
                "model": "sonnet",
                "hooks": {
                    "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "/custom/existing-stop.sh"}]}],
                },
            }), encoding="utf-8")
            (home / ".codex").mkdir()
            (home / ".codex" / "hooks.json").write_text(json.dumps({
                "hooks": {
                    "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "/custom/codex-stop.sh"}]}],
                },
            }), encoding="utf-8")
            (home / ".gemini" / "config").mkdir(parents=True)
            (home / ".gemini" / "config" / "hooks.json").write_text(json.dumps({
                "custom-lint": {"PostToolUse": []},
            }), encoding="utf-8")

            # 1. Dry-run changes nothing
            dry = install_harness_hooks(home_dir=home, harnesses=("claude", "agy", "codex"), apply=False)
            self.assertTrue(dry["dry_run"])
            self.assertTrue(all(a["changed"] and not a["applied"] for a in dry["actions"]))
            self.assertNotIn("pitloop-rollover", (home / ".gemini" / "config" / "hooks.json").read_text())

            # 2. Apply installs all 3 cleanly with backups & preserves existing hooks
            applied = install_harness_hooks(home_dir=home, harnesses=("claude", "agy", "codex"), apply=True)
            self.assertTrue(all(a["applied"] and a["backup_path"] for a in applied["actions"]))

            claude_doc = json.loads((home / ".claude" / "settings.json").read_text())
            self.assertEqual(claude_doc["model"], "sonnet")
            self.assertEqual(len(claude_doc["hooks"]["Stop"]), 2)
            self.assertIn("SubagentStart", claude_doc["hooks"])
            self.assertIn("SubagentStop", claude_doc["hooks"])

            agy_doc = json.loads((home / ".gemini" / "config" / "hooks.json").read_text())
            self.assertIn("custom-lint", agy_doc)
            self.assertIn("pitloop-rollover", agy_doc)
            self.assertIn("Stop", agy_doc["pitloop-rollover"])
            self.assertIn("SessionStart", agy_doc["pitloop-rollover"])
            self.assertIn("PreInvocation", agy_doc["pitloop-rollover"])

            codex_doc = json.loads((home / ".codex" / "hooks.json").read_text())
            self.assertEqual(len(codex_doc["hooks"]["Stop"]), 2)
            self.assertIn("SessionStart", codex_doc["hooks"])

            # 3. Idempotent re-apply -> changed=False
            again = install_harness_hooks(home_dir=home, harnesses=("claude", "agy", "codex"), apply=True)
            self.assertTrue(all(not a["changed"] for a in again["actions"]))

            # 4. Uninstall removes ONLY Pitloop hooks and keeps every existing hook intact
            removed = install_harness_hooks(home_dir=home, harnesses=("claude", "agy", "codex"), apply=True, uninstall=True)
            self.assertTrue(all(a["applied"] for a in removed["actions"]))
            claude_after = json.loads((home / ".claude" / "settings.json").read_text())
            self.assertEqual(len(claude_after["hooks"]["Stop"]), 1)
            self.assertEqual(claude_after["hooks"]["Stop"][0]["hooks"][0]["command"], "/custom/existing-stop.sh")
            agy_after = json.loads((home / ".gemini" / "config" / "hooks.json").read_text())
            self.assertIn("custom-lint", agy_after)
            self.assertNotIn("pitloop-rollover", agy_after)

    def test_cli_rollover_handle_fails_open_on_malformed_stdin(self) -> None:
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(os.environ, PYTHONPATH=src_dir, PYTHONDONTWRITEBYTECODE="1")
        for harness in ("claude", "agy", "codex"):
            res = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "rollover", "handle", "--harness", harness, "--event", "stop"],
                input="NOT_VALID_JSON{{{",
                text=True,
                capture_output=True,
                env=env,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            if harness == "agy":
                self.assertEqual(res.stdout.strip(), "{}")


    def test_install_embed_exclude_path_and_cli_executor_critic_noop(self) -> None:
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            excluded = root / "estate-tree"
            (excluded / "projects" / "app").mkdir(parents=True)
            (home / ".gemini" / "config").mkdir(parents=True)
            (home / ".gemini" / "config" / "hooks.json").write_text(
                json.dumps({"existing-rollover": {"Stop": []}}), encoding="utf-8",
            )
            res = install_harness_hooks(
                home_dir=home, harnesses=("agy",), apply=True, exclude_paths=(str(excluded),),
            )
            self.assertTrue(res["actions"][0]["applied"])
            agy_doc = json.loads((home / ".gemini" / "config" / "hooks.json").read_text())
            self.assertIn("existing-rollover", agy_doc)
            stop_cmd = agy_doc["pitloop-rollover"]["Stop"][0]["command"]
            self.assertIn("--exclude-path", stop_cmd)
            self.assertIn(str(excluded), stop_cmd)

            # CLI subprocess proof: excluded path -> "{}" on agy; OCX_ROLE=executor|critic -> "" on codex
            base_env = dict(os.environ, PYTHONPATH=src_dir, PYTHONDONTWRITEBYTECODE="1")
            r_ex = subprocess.run(
                [sys.executable, "-m", "pitloop.cli", "rollover", "handle", "--harness", "agy",
                 "--event", "stop", "--exclude-path", str(excluded), "--state-dir", str(root / "st")],
                input=json.dumps({"conversationId": "c-ex", "cwd": str(excluded / "projects" / "app"), "pct": 70, "fullyIdle": True}),
                text=True, capture_output=True, env=base_env,
            )
            self.assertEqual(r_ex.returncode, 0, r_ex.stderr)
            self.assertEqual(r_ex.stdout.strip(), "{}")

            for role_val in ("executor", "critic"):
                r_role = subprocess.run(
                    [sys.executable, "-m", "pitloop.cli", "rollover", "handle", "--harness", "codex",
                     "--event", "stop", "--state-dir", str(root / "st")],
                    input=json.dumps({"session_id": f"cx-{role_val}", "cwd": str(root), "pct": 70}),
                    text=True, capture_output=True, env={**base_env, "OCX_ROLE": role_val},
                )
                self.assertEqual(r_role.returncode, 0, r_role.stderr)
                self.assertEqual(r_role.stdout.strip(), "")


class ExtraContextFilesTests(unittest.TestCase):
    def start(self, root: Path, files, *, harness="claude", sid="s1", state=None):
        return handle_rollover_event(
            harness, "session-start", {"session_id": sid, "cwd": str(root)}, env={},
            state_dir=state or root / "state", spawn_clear=False, extra_context_files=files,
        )

    def banner(self, out):
        return out["hookSpecificOutput"]["additionalContext"]

    def test_relative_absolute_and_home_paths_are_injected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            root.mkdir()
            (root / "rules.md").write_text("relative rules", encoding="utf-8")
            absolute = Path(tmp) / "abs.md"
            absolute.write_text("absolute rules", encoding="utf-8")
            home = Path(tmp) / "home"
            home.mkdir()
            (home / "h.md").write_text("home rules", encoding="utf-8")
            with unittest.mock.patch.dict(os.environ, {"HOME": str(home)}):
                text = self.banner(self.start(root, ["rules.md", str(absolute), "~/h.md"]))
            self.assertIn("## Extra Context: rules.md\n\nrelative rules", text)
            self.assertIn("## Extra Context: abs.md\n\nabsolute rules", text)
            self.assertIn("## Extra Context: h.md\n\nhome rules", text)

    def test_missing_unreadable_and_empty_files_fail_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "empty.md").write_text("  \n", encoding="utf-8")
            (root / "dir.md").mkdir()
            self.assertEqual(self.start(root, ["nope.md", "empty.md", "dir.md", ""]), {})
            (root / "ok.md").write_text("ok", encoding="utf-8")
            self.assertIn("ok", self.banner(self.start(root, ["nope.md", "ok.md"])))

    def test_size_cap_and_handoff_ordering(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "big.md").write_text("Z" * 20000, encoding="utf-8")
            text = self.banner(self.start(root, ["big.md"]))
            self.assertLessEqual(len(text), harness_hooks._SESSION_START_MAX_CHARS)
            self.assertGreater(text.count("Z"), 7000)
            self.assertIn("truncated; read", text)
            state = root / "state"
            pending = default_pending_rollover_dir(state)
            handoff = root / "handoff.md"
            handoff.write_text("HANDOFF BODY", encoding="utf-8")
            harness_hooks._stage_pending_handoff(
                pending_dir=pending, harness="claude", cwd=str(root), pane_id="",
                handoff_path=handoff, session_id="old",
            )
            text = self.banner(self.start(root, ["big.md"], sid="new", state=state))
            self.assertLess(text.index("HANDOFF BODY"), text.index("## Extra Context: big.md"))

    def test_agy_injects_extras_once_per_conversation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "c.md").write_text("ctx", encoding="utf-8")
            first = self.start(root, ["c.md"], harness="agy", sid="conv")
            self.assertIn("ctx", first["injectSteps"][0]["systemMessage"]["systemMessage"])
            self.assertEqual(self.start(root, ["c.md"], harness="agy", sid="conv"), {})

    def test_no_extra_files_keeps_empty_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.start(Path(tmp), []), {})

class SessionStartInlineBudgetTests(unittest.TestCase):
    CAP = harness_hooks._SESSION_START_MAX_CHARS
    TOP = "## Locked rulings\nRULING-ALPHA keep the schema stable.\n\n"
    NEXT = "## Next three actions\n1. FIRST-ACTION run the suite\n2. SECOND-ACTION fix lint\n3. THIRD-ACTION commit"

    def stage(self, root: Path, text: str, *, harness="claude", fallback=False) -> Path:
        handoff = root / "handoff.md"
        handoff.write_text(text, encoding="utf-8")
        pending = default_pending_rollover_dir(root / "state")
        harness_hooks._stage_pending_handoff(
            pending_dir=pending, harness=harness, cwd=str(root), pane_id="",
            handoff_path=handoff, session_id="old", is_fallback=fallback,
        )
        return handoff

    def start(self, root: Path, files=(), *, harness="claude", sid="new", **kw) -> str:
        out = handle_rollover_event(
            harness, "session-start", {"session_id": sid, "cwd": str(root)}, env={},
            state_dir=root / "state", spawn_clear=False, extra_context_files=list(files), **kw,
        )
        if harness == "agy":
            return out["injectSteps"][0]["systemMessage"]["systemMessage"]
        return out["hookSpecificOutput"]["additionalContext"]

    def test_rollover_with_large_extras_keeps_whole_handoff_under_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            text = self.TOP + "body line\n" * 100 + self.NEXT
            self.stage(root, text)
            (root / "a.md").write_text("A" * 8000, encoding="utf-8")
            (root / "b.md").write_text("B" * 3000, encoding="utf-8")
            banner = self.start(root, ["a.md", "b.md"])
            self.assertLessEqual(len(banner), self.CAP)
            self.assertIn(text, banner)
            self.assertIn("## Next three actions", banner)
            self.assertLess(banner.index("## Next three actions"), banner.index("## Extra Context: a.md"))
            self.assertIn("start from `## Next three actions` below", banner)

    def test_oversized_handoff_keeps_head_and_tail_with_elision_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            text = self.TOP + ("filler line of detail\n" * 700) + self.NEXT
            self.assertGreater(len(text), 12000)
            handoff = self.stage(root, text)
            (root / "a.md").write_text("A" * 5000, encoding="utf-8")
            banner = self.start(root, ["a.md"])
            self.assertLessEqual(len(banner), self.CAP)
            self.assertIn("RULING-ALPHA", banner)
            self.assertIn(self.NEXT, banner)
            self.assertIn("middle of handoff omitted", banner)
            self.assertIn(f"read the full file at `{handoff}`", banner)
            self.assertLess(banner.index("RULING-ALPHA"), banner.index("middle of handoff omitted"))
            self.assertLess(banner.index("middle of handoff omitted"), banner.index("FIRST-ACTION"))
            self.assertNotIn("## Extra Context: a.md", banner)

    def test_fallback_banner_starts_with_warning_and_stays_under_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.stage(root, "# HANDOFF (auto-fallback)\n" + "stub line\n" * 2000 + self.NEXT, fallback=True)
            (root / "a.md").write_text("A" * 9000, encoding="utf-8")
            banner = self.start(root, ["a.md"])
            self.assertTrue(banner.startswith("WARNING: Pitloop auto-rollover fell back"))
            self.assertLessEqual(len(banner), self.CAP)
            self.assertIn("## Next three actions", banner)

    def test_fresh_start_with_many_large_extras_stays_under_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            names = []
            for i, ch in enumerate("XYZ"):
                (root / f"f{i}.md").write_text(ch * 9000, encoding="utf-8")
                names.append(f"f{i}.md")
            banner = self.start(root, names)
            self.assertLessEqual(len(banner), self.CAP)
            self.assertIn("## Extra Context: f0.md", banner)
            self.assertIn("f1.md", banner)
            self.assertIn("f2.md", banner)

    def test_tiny_remaining_space_uses_pointer_or_omits_without_overflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.stage(root, self.TOP + "x" * 100 + self.NEXT)
            (root / "a.md").write_text("A" * 500, encoding="utf-8")
            base = self.start(root, [], max_session_start_chars=self.CAP)
            for cap in range(len(base), len(base) + 400, 37):
                self.stage(root, self.TOP + "x" * 100 + self.NEXT)
                banner = self.start(root, ["a.md"], max_session_start_chars=cap)
                self.assertLessEqual(len(banner), cap)
                self.assertIn(self.NEXT, banner)

    def test_very_small_cap_never_overflows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for cap in (1, 10, 80, 300):
                self.stage(root, self.TOP + "x" * 5000 + self.NEXT, fallback=True)
                (root / "a.md").write_text("A" * 500, encoding="utf-8")
                banner = self.start(root, ["a.md"], max_session_start_chars=cap)
                self.assertLessEqual(len(banner), cap)

    def test_agy_and_codex_enforce_cap_and_include_resume_directive(self):
        for harness in ("agy", "codex"):
            with self.subTest(harness=harness), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                text = self.TOP + ("filler\n" * 3000) + self.NEXT
                self.stage(root, text, harness=harness)
                (root / "a.md").write_text("A" * 9000, encoding="utf-8")
                banner = self.start(root, ["a.md"], harness=harness, rollover_policy=PROFILE_POLICY)
                self.assertLessEqual(len(banner), self.CAP)
                self.assertIn("report state and wait; otherwise re-attach listed monitors", banner)
                self.assertIn(self.NEXT, banner)
                self.stage(root, text, harness=harness)
                core = self.start(root, ["a.md"], harness=harness, sid="newer")
                self.assertLessEqual(len(core), self.CAP)
                self.assertIn("start from `## Next three actions` below", core)
                self.assertNotIn("Waiting on user", core)
                self.assertIn(self.NEXT, core)

    def test_pane_clear_nudge_directs_resume_and_names_handoff(self):
        prompts: list[str] = []

        def fake_runner(argv, **kw):
            if "prompt" in argv:
                prompts.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            handoff = str(Path(tmp) / "h.md")
            res = run_pane_clear(
                harness="codex", pane_id="w1:p1", handoff_path=handoff, pending_dir=Path(tmp),
                runner=fake_runner, sleep_fn=lambda _: None, rollover_policy=PROFILE_POLICY,
            )
            core = run_pane_clear(
                harness="codex", pane_id="w1:p1", handoff_path=handoff, pending_dir=Path(tmp),
                runner=fake_runner, sleep_fn=lambda _: None,
            )
        self.assertTrue(res["ok"], res)
        self.assertTrue(core["ok"], core)
        self.assertEqual(len(prompts), 2)
        self.assertIn("codex", prompts[0])
        self.assertIn(handoff, prompts[0])
        self.assertIn("If `Waiting on user` is `yes`, report state and wait", prompts[0])
        self.assertIn("re-attach listed monitors", prompts[0])
        self.assertIn("Next three actions", prompts[0])
        self.assertIn("codex", prompts[1])
        self.assertIn(handoff, prompts[1])
        self.assertIn("Next three actions", prompts[1])
        self.assertNotIn("Waiting on user", prompts[1])


def _write_transcript(path: Path, *, model: str, tokens: int, users: tuple[str, ...] = ()) -> None:
    rows = []
    for text in users:
        rows.append({"type": "user", "message": {"role": "user", "content": text}})
    rows.append({"type": "assistant", "message": {
        "role": "assistant", "model": model, "usage": {"input_tokens": tokens},
    }})
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


class ContextWindowAndTelemetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = unittest.mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("PITLOOP_CONTEXT_WINDOW", "PITLOOP_CTX_FILE_PREFIX"):
            os.environ.pop(key, None)
        self.transcript = self.root / "t.jsonl"
        self.settings = self.root / "settings.json"

    def pct(self, **kwargs):
        return harness_hooks._read_context_pct(
            "sid", {}, str(self.transcript), claude_settings_path=self.settings, **kwargs,
        )[0]

    def test_custom_prefix_telemetry_file_is_used(self):
        ctx = self.root / "ctx"
        ctx.mkdir()
        (ctx / "custom-ctx-sid.json").write_text(
            json.dumps({"pct": 61, "ts": time.time(), "session_name": "lead-planner"}), encoding="utf-8")
        self.assertEqual(self.pct(ctx_dirs=(ctx,)), 0)
        self.assertEqual(self.pct(ctx_dirs=(ctx,), ctx_file_prefixes=("custom-ctx-",)), 61)
        # duplicates and the built-in prefixes still work
        (ctx / "pitloop-ctx-sid.json").write_text(json.dumps({"pct": 33, "ts": time.time()}), encoding="utf-8")
        self.assertEqual(self.pct(ctx_dirs=(ctx,), ctx_file_prefixes=("pitloop-ctx-", "pitloop-ctx-")), 33)

    def test_codex_uses_current_window_and_cached_tokens_are_a_subset(self):
        def event(info):
            return {"type": "event_msg", "payload": {"type": "token_count", "info": info}}

        previous = event({"last_token_usage": {"input_tokens": 90}, "model_context_window": 100})
        for usage, expected in (
            ({"last_token_usage": {"input_tokens": 30, "cached_input_tokens": 20, "total_tokens": 40}}, 30),
            ({"last_token_usage": {"total_tokens": 40}}, 40),
            ({"total_token_usage": {"input_tokens": 35, "cached_input_tokens": 30}}, 35),
            ({"last_token_usage": {"input_tokens": 0}}, 0),
            ({"last_token_usage": None}, 90),  # present but unusable: no cumulative fallback
        ):
            with self.subTest(usage=usage):
                info = {"model_context_window": 100, "total_token_usage": {"input_tokens": 5000}, **usage}
                rows = [previous, event(None), event(info), event(None)]
                self.transcript.write_text("\n".join(json.dumps(row) for row in rows))
                self.assertEqual(self.pct(context_window_tokens=9999), expected)

    def test_codex_missing_window_uses_configured_fallback(self):
        for window in (None, 0, -1):
            with self.subTest(window=window):
                row = {"type": "event_msg", "payload": {"type": "token_count", "info": {
                    "last_token_usage": {"input_tokens": 60}, "model_context_window": window,
                }}}
                self.transcript.write_text(json.dumps(row))
                self.assertEqual(self.pct(context_window_tokens=100), 60)

    def test_stop_with_custom_prefix_requests_handoff(self):
        ctx = self.root / "ctx"
        ctx.mkdir()
        ws = self.root / "ws"
        ws.mkdir()
        (ctx / "custom-ctx-s9.json").write_text(json.dumps({"pct": 60, "ts": time.time()}), encoding="utf-8")
        out = handle_rollover_event(
            "claude", "stop", {"session_id": "s9", "cwd": str(ws)}, env={},
            state_dir=self.root / "st", ctx_dirs=(ctx,), spawn_clear=False,
            ctx_file_prefixes=("custom-ctx-",),
        )
        self.assertEqual(out.get("decision"), "block")

    def test_window_resolution_order(self):
        _write_transcript(self.transcript, model="model-x", tokens=360_000)
        self.assertEqual(self.pct(), 36)  # default 1_000_000
        self.settings.write_text(json.dumps({"modelSettings": {"model-x": {"autoCompactWindow": 620_000}}}))
        self.assertEqual(self.pct(), 58)  # model settings
        os.environ["PITLOOP_CONTEXT_WINDOW"] = "720000"
        self.assertEqual(self.pct(), 50)  # env beats settings
        self.assertEqual(self.pct(context_window_tokens=900_000), 40)  # explicit beats env
        os.environ["PITLOOP_CONTEXT_WINDOW"] = "not-a-number"
        self.assertEqual(self.pct(), 58)  # bad env falls through
        os.environ["PITLOOP_CONTEXT_WINDOW"] = "0"
        self.assertEqual(self.pct(), 58)

    def test_model_only_assistant_record_updates_window_model(self):
        rows = [
            {"type": "assistant", "message": {"model": "model-a", "usage": {"input_tokens": 360_000}}},
            {"type": "assistant", "message": {"model": "model-b", "content": "plain response"}},
        ]
        self.transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        self.settings.write_text(json.dumps({"modelSettings": {
            "model-a": {"autoCompactWindow": 900_000}, "model-b": {"autoCompactWindow": 620_000}}}))
        self.assertEqual(self.pct(), 58)  # window of the latest model (b), tokens of the last usage record
        rows[1]["message"]["model"] = "model-a"
        self.transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        self.assertEqual(self.pct(), 40)

    def test_bad_settings_fail_open_to_default(self):
        _write_transcript(self.transcript, model="model-x", tokens=360_000)
        for body in ("{not json", json.dumps([]), json.dumps({"modelSettings": []}),
                     json.dumps({"modelSettings": {"model-x": {"autoCompactWindow": True}}}),
                     json.dumps({"modelSettings": {"model-x": {"autoCompactWindow": -5}}}),
                     json.dumps({"modelSettings": {"model-x": {"autoCompactWindow": "620000"}}}),
                     json.dumps({"modelSettings": {"other": {"autoCompactWindow": 620_000}}})):
            with self.subTest(body=body):
                self.settings.write_text(body)
                self.assertEqual(self.pct(), 36)
        self.settings.unlink()
        self.assertEqual(self.pct(), 36)

    def test_stop_uses_model_window_to_trigger_at_48_percent(self):
        _write_transcript(self.transcript, model="model-x", tokens=360_000)
        ws = self.root / "ws"
        ws.mkdir()
        self.settings.write_text(json.dumps({"modelSettings": {"model-x": {"autoCompactWindow": 620_000}}}))
        payload = {"session_id": "s1", "cwd": str(ws), "transcript_path": str(self.transcript)}
        common = dict(env={}, threshold_pct=48, spawn_clear=False)
        with_settings = handle_rollover_event(
            "claude", "stop", payload, state_dir=self.root / "a", claude_settings_path=self.settings, **common)
        self.assertEqual(with_settings.get("decision"), "block")
        without = handle_rollover_event(
            "claude", "stop", payload, state_dir=self.root / "b",
            claude_settings_path=self.root / "missing.json", **common)
        self.assertEqual(without, {})
        configured = handle_rollover_event(
            "claude", "stop", payload, state_dir=self.root / "c", context_window_tokens=620_000,
            claude_settings_path=self.root / "missing.json", **common)
        self.assertEqual(configured.get("decision"), "block")


class HandoffDiscoveryTests(unittest.TestCase):
    ROLE = "lead-planner"
    BODY = "# Handoff\n" + "Locked ruling and next actions. " * 6

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.ws = self.root / "ws"
        self.hdir = self.ws / "docs" / "handoffs"
        self.hdir.mkdir(parents=True)
        self.state = self.root / "state"
        self.transcript = self.root / "t.jsonl"
        self.env = {"PITLOOP_SESSION_ROLE": self.ROLE}

    def stop(self, sid="s1", pct=55, **kwargs):
        payload = {"session_id": sid, "cwd": str(self.ws), "pct": pct, "transcript_path": str(self.transcript)}
        return handle_rollover_event(
            "claude", "stop", payload, env=self.env, state_dir=self.state, spawn_clear=False,
            handoff_dirs=("docs/handoffs", "missing/dir"), **kwargs,
        )

    def start(self, sid="s2", **kwargs):
        return handle_rollover_event(
            "claude", "session-start", {"session_id": sid, "cwd": str(self.ws)},
            env=self.env, state_dir=self.state, handoff_dirs=("docs/handoffs",), **kwargs,
        )

    def write(self, name, body=None, *, age=0.0, directory=None):
        path = (directory or self.hdir) / name
        path.write_text(body if body is not None else self.BODY, encoding="utf-8")
        if age:
            stamp = time.time() - age
            os.utime(path, (stamp, stamp))
        return path

    def pending(self):
        files = sorted(default_pending_rollover_dir(self.state).glob("cwd-*.json"))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text(encoding="utf-8"))

    def test_existing_configured_dir_and_role_slug_win_over_default(self):
        out = self.stop()
        self.assertEqual(out["decision"], "block")
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.assertIn(f"{self.hdir}/{today}-lead-planner-handoff.md", out["reason"])
        self.assertFalse((self.ws / ".pitloop").exists())

    def test_default_dir_and_harness_slug_without_config_or_role(self):
        path = harness_hooks._next_handoff_path(str(self.ws), "codex", handoff_dirs=("nope",), role_hint="")
        self.assertEqual(path.parent, Path(os.path.realpath(self.ws)) / ".pitloop" / "handoffs")
        self.assertTrue(path.name.endswith("-codex-handoff.md"))
        sanitized = harness_hooks._next_handoff_path(
            str(self.ws), "codex", handoff_dirs=("docs/handoffs",), role_hint="Lead Planner/../x")
        self.assertEqual(sanitized.parent, Path(os.path.realpath(self.ws)) / "docs" / "handoffs")
        self.assertNotIn("/", sanitized.name.replace(str(sanitized.parent), ""))
        self.assertIn("lead_planner", sanitized.name)
        self.write(sanitized.name)
        again = harness_hooks._next_handoff_path(
            str(self.ws), "codex", handoff_dirs=("docs/handoffs",), role_hint="Lead Planner/../x")
        self.assertTrue(again.name.endswith("-2-handoff.md") or again.name.endswith("-handoff-2.md"))

    def test_role_hint_falls_back_to_telemetry_session_name(self):
        ctx = self.root / "ctx"
        ctx.mkdir()
        (ctx / "pitloop-ctx-s1.json").write_text(
            json.dumps({"pct": 70, "ts": time.time(), "session_name": "Night Planner"}), encoding="utf-8")
        self.env = {}
        out = self.stop(pct=0, ctx_dirs=(ctx,))
        self.assertIn("night_planner-handoff", out["reason"])

    def test_trigger_clear_stages_real_role_matching_handoff_written_after_request(self):
        stale = self.write("stale-lead-planner-handoff.md", age=3600)
        old_fallback = self.write("lead-planner-old.md", "# HANDOFF (auto-fallback) - claude - x\n" + "x" * 100)
        self.assertEqual(self.stop()["decision"], "block")
        short = self.write("tiny.md", "too short")
        unrelated = self.write("notes.md")
        wanted = self.write("lead-planner-session-final.md")
        self.assertEqual(self.stop(), {})
        data = self.pending()
        self.assertEqual(data["handoff_path"], str(wanted))
        self.assertFalse(data["is_fallback"])
        for other in (stale, old_fallback, short, unrelated):
            self.assertNotEqual(data["handoff_path"], str(other))
        banner = self.start()["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(banner.startswith("Pitloop auto-rollover handoff loaded"))
        self.assertNotIn("WARNING", banner)
        self.assertIn("Locked ruling", banner)

    def test_prefers_handoff_word_then_newest_when_no_role_match(self):
        self.env = {}
        self.assertEqual(self.stop()["decision"], "block")
        self.write("alpha.md", age=2)
        newer_plain = self.write("beta.md")
        with_word = self.write("gamma-handoff.md", age=1)
        self.stop()
        self.assertEqual(self.pending()["handoff_path"], str(with_word))
        self.assertTrue(newer_plain.exists())

    def test_requested_target_path_is_used_when_written(self):
        out = self.stop()
        target = Path(out["reason"].split("`")[1])
        self.write(target.name, directory=target.parent)
        self.write("lead-planner-other.md")
        self.stop()
        self.assertEqual(self.pending()["handoff_path"], str(target))

    def test_find_recent_handoff_requires_since_window_and_ignores_missing(self):
        target = self.hdir / "missing.md"
        self.assertIsNone(harness_hooks._find_recent_handoff(
            cwd=str(self.ws), target_path=target, handoff_dirs=("docs/handoffs", "absent")))
        self.write("old.md", age=600)
        self.assertIsNone(harness_hooks._find_recent_handoff(
            cwd=str(self.ws), target_path=target, handoff_dirs=("docs/handoffs",), since_epoch=time.time()))
        self.assertIsNotNone(harness_hooks._find_recent_handoff(
            cwd=str(self.ws), target_path=target, handoff_dirs=("docs/handoffs",), since_epoch=time.time() - 598))

    def test_fallback_extracts_transcript_context_and_warns_on_session_start(self):
        rows = [
            {"type": "user", "message": {"content": "<system-reminder>skip me</system-reminder>"}},
            {"type": "user", "message": {"content": "<command-name>/x</command-name>"}},
            {"type": "user", "message": {"content": "<local-command-stdout>x</local-command-stdout>"}},
            {"type": "user", "message": {"content": "<task-notification>done</task-notification>"}},
        ] + [
            {"type": "user", "message": {"content": f"real request number {i}"}} for i in range(8)
        ] + [
            {"type": "user", "message": {"content": [{"type": "text", "text": "block text " + "z" * 300}]}},
            {"type": "assistant", "message": {"content": "reply"}},
        ]
        self.transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
        self.assertEqual(self.stop()["decision"], "block")
        self.assertEqual(self.stop(), {})
        data = self.pending()
        self.assertTrue(data["is_fallback"])
        text = Path(data["handoff_path"]).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# HANDOFF (auto-fallback)"))
        self.assertIn("## Recent user context (extracted from transcript)", text)
        self.assertEqual(text.count("- real request number") + text.count("- block text"), 6)
        self.assertNotIn("real request number 0", text)
        self.assertIn("real request number 7", text)
        for skipped in ("skip me", "<command-", "<local-command-", "<task-notification"):
            self.assertNotIn(skipped, text)
        self.assertLessEqual(max(len(l) for l in text.splitlines() if l.startswith("- block")), 202)
        banner = self.start(rollover_policy=PROFILE_POLICY)["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(banner.startswith(
            "WARNING: Pitloop auto-rollover fell back to an auto-generated stub (no handoff file was found at `"))
        self.assertIn("Recover locked rulings from your handoff directory or STATUS.md before acting.", banner)
        self.assertIn("real request number 7", banner)

    def test_codex_transcript_user_text_reaches_fallback_and_restored_context(self):
        def item(role, content):
            return {"type": "response_item", "payload": {"type": "message", "role": role, "content": content}}

        rows = [
            {"type": "session_meta", "payload": {"id": "x"}},
            item("user", [{"type": "input_text", "text": "<system-reminder>skip</system-reminder>"}]),
            item("user", [{"type": "input_text", "text": "codex request alpha"}]),
            item("assistant", [{"type": "output_text", "text": "assistant reply must not appear"}]),
            item("user", [{"type": "text", "text": "codex request beta " + "q" * 300}]),
            item("user", "codex string request gamma"),
            {"type": "response_item", "payload": {"type": "function_call", "role": "user", "content": 5}},
        ]
        self.transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        self.assertEqual(self.stop()["decision"], "block")
        self.assertEqual(self.stop(), {})
        data = self.pending()
        self.assertTrue(data["is_fallback"])
        text = Path(data["handoff_path"]).read_text(encoding="utf-8")
        for expected in ("codex request alpha", "codex request beta", "codex string request gamma"):
            self.assertIn(expected, text)
        for unwanted in ("skip", "assistant reply must not appear"):
            self.assertNotIn(unwanted, text)
        beta = next(l for l in text.splitlines() if "codex request beta" in l)
        self.assertLessEqual(len(beta), 202)
        banner = self.start()["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(banner.startswith("WARNING: Pitloop auto-rollover fell back"))
        self.assertIn("codex request alpha", banner)
        self.assertIn("codex string request gamma", banner)

    def test_fallback_without_transcript_still_warns(self):
        self.stop()
        self.stop()
        self.assertTrue(self.pending()["is_fallback"])
        text = Path(self.pending()["handoff_path"]).read_text(encoding="utf-8")
        self.assertNotIn("Recent user context", text)
        self.assertIn("WARNING: Pitloop auto-rollover fell back", self.start()["hookSpecificOutput"]["additionalContext"])

    def test_legacy_pending_with_fallback_header_also_warns(self):
        stub = self.write("legacy.md", "# HANDOFF (auto-fallback) - claude - now\n" + "body " * 30)
        harness_hooks._stage_pending_handoff(
            pending_dir=default_pending_rollover_dir(self.state), harness="claude", cwd=str(self.ws),
            pane_id="", handoff_path=stub, session_id="old",
        )
        self.assertIn("WARNING", self.start()["hookSpecificOutput"]["additionalContext"])


class RequestedAtStateTests(unittest.TestCase):
    def test_requested_at_is_recorded_and_preserved_through_trigger_clear(self):
        from ocx.rollover import (
            evaluate_rollover_stop, record_subagent_start, record_subagent_stop, get_rollover_status,
        )
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            first = evaluate_rollover_stop("a", context_pct=60, state_dir=state, now_epoch=1000.0)
            self.assertEqual((first.action, first.requested_at), ("request_handoff", 1000.0))
            self.assertEqual(json.loads((state / "sessions" / "a.json").read_text())["requested_at"], 1000.0)
            second = evaluate_rollover_stop("a", context_pct=60, state_dir=state, now_epoch=1030.0)
            self.assertEqual((second.action, second.requested_at), ("trigger_clear", 1000.0))
            self.assertEqual(json.loads((state / "sessions" / "a.json").read_text())["requested_at"], 1000.0)
            noop = evaluate_rollover_stop("b", context_pct=5, state_dir=state, now_epoch=1.0)
            self.assertIsNone(noop.requested_at)
            self.assertIn("requested_at", noop.to_dict())

            # Deferred path: requested_at is the moment the handoff is finally requested.
            record_subagent_start("c", "sub", state_dir=state, now_epoch=2000.0)
            deferred = evaluate_rollover_stop("c", context_pct=60, state_dir=state, now_epoch=2001.0)
            self.assertEqual(deferred.action, "defer_for_subagents")
            record_subagent_stop("c", "sub", state_dir=state, now_epoch=2100.0)
            req = evaluate_rollover_stop("c", context_pct=60, state_dir=state, now_epoch=2101.0)
            self.assertEqual((req.action, req.requested_at), ("request_handoff", 2101.0))
            clear = evaluate_rollover_stop("c", context_pct=60, state_dir=state, now_epoch=2102.0)
            self.assertEqual((clear.action, clear.requested_at), ("trigger_clear", 2101.0))
            self.assertEqual(get_rollover_status("c", state_dir=state)["phase"], "ROLLING_OVER")

    def test_legacy_state_without_requested_at_falls_back_to_ts(self):
        from ocx.rollover import evaluate_rollover_stop
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "sessions").mkdir()
            (state / "sessions" / "old.json").write_text(
                json.dumps({"phase": "HANDOFF_REQUESTED", "ts": 500.0}), encoding="utf-8")
            decision = evaluate_rollover_stop("old", context_pct=60, state_dir=state, now_epoch=520.0)
            self.assertEqual((decision.action, decision.requested_at), ("trigger_clear", 500.0))


class ZeroBloatHandoffTests(unittest.TestCase):
    CLAUSE = "If `Waiting on user` is `yes`, report state and wait; otherwise re-attach listed monitors"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.state = self.root / "state"
        self.transcript = self.root / "t.jsonl"

    def write_rows(self, texts):
        rows = [{"type": "user", "message": {"content": t}} for t in texts]
        self.transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.ws), *args], check=True, capture_output=True)

    def test_request_handoff_prompt_has_lean_structure_and_no_personal_names(self):
        core = handle_rollover_event(
            "claude", "stop", {"session_id": "s1", "cwd": str(self.ws), "pct": 55},
            env={}, state_dir=self.root / "core-state", spawn_clear=False,
        )
        self.assertEqual(core["decision"], "block")
        for expected in ("55%", "48% rollover trigger", "## Next three actions",
                         "Do not start new work; finish writing the file and stop."):
            self.assertIn(expected, core["reason"])
        for profile_only in ("Waiting on user", "Playbook", "locked rulings"):
            self.assertNotIn(profile_only, core["reason"])
        out = handle_rollover_event(
            "claude", "stop", {"session_id": "s1", "cwd": str(self.ws), "pct": 55},
            env={}, state_dir=self.state, spawn_clear=False, rollover_policy=PROFILE_POLICY,
        )
        self.assertEqual(out["decision"], "block")
        reason = out["reason"]
        for expected in (
            "<=400-word", "55%", "Waiting on user: yes (<what>) / no", "<role> (<pane>)",
            "Playbook: <path or none>", "never guess it from cwd",
            "## Intent & locked rulings", "## Active work & monitors",
            "pending doc/status sync", "unpushed commits", "monitor/status commands",
            "## Next three actions", "at most two on-demand file pointers",
            "Do not start new work; finish writing the file and stop.",
        ):
            self.assertIn(expected, reason)
        self.assertIn(".md", reason)  # target path present
        import importlib.util as _ilu
        spec = _ilu.spec_from_file_location(
            "commit_msg_hygiene", Path(__file__).resolve().parents[1] / "scripts" / "commit_msg_hygiene.py")
        hygiene = _ilu.module_from_spec(spec)
        spec.loader.exec_module(hygiene)
        env = {"HOME": str(self.root)}
        self.assertIsNone(hygiene.load_hygiene_config(self.root / "absent.json", env))
        self.assertEqual(hygiene.scan_text(reason, None), [])
        self.assertEqual(hygiene.scan_text(core["reason"], None), [])
        config_file = self.root / "synthetic.json"
        config_file.write_text(json.dumps({"blocked_words": ["acme-corp", "internal-tag-99"]}), encoding="utf-8")
        config = hygiene.load_hygiene_config(config_file, env)
        self.assertEqual(hygiene.scan_text(reason, config), [])
        self.assertGreaterEqual(len(hygiene.scan_text(reason + "\nacme-corp\n", config)), 1)

    def test_nudge_and_banner_carry_wait_or_reattach_clause_with_zero_extras(self):
        prompts: list[str] = []

        def fake_runner(argv, **kw):
            if "prompt" in argv:
                prompts.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        handoff = self.root / "h.md"
        handoff.write_text("# H\n## Next three actions\n1. go\n" * 5, encoding="utf-8")
        res = run_pane_clear(
            harness="claude", pane_id="w1:p1", handoff_path=str(handoff), pending_dir=self.state,
            runner=fake_runner, sleep_fn=lambda _: None, rollover_policy=PROFILE_POLICY,
        )
        self.assertTrue(res["ok"], res)
        self.assertIn(self.CLAUSE, prompts[0])
        self.assertIn('start from the "Next three actions" section', prompts[0])
        self.assertTrue(prompts[0].startswith("Context rollover complete (claude). Handoff saved at"))

        harness_hooks._stage_pending_handoff(
            pending_dir=default_pending_rollover_dir(self.state), harness="claude", cwd=str(self.ws),
            pane_id="", handoff_path=handoff, session_id="old",
        )
        extra = self.root / "extra.md"
        extra.write_text("EXTRA-SENTINEL", encoding="utf-8")
        out = handle_rollover_event(
            "claude", "session-start", {"session_id": "new", "cwd": str(self.ws)}, env={},
            state_dir=self.state, spawn_clear=False, extra_context_files=(), rollover_policy=PROFILE_POLICY,
        )
        banner = out["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(banner.startswith("Pitloop auto-rollover handoff loaded"))
        self.assertIn(self.CLAUSE, banner)
        self.assertIn("start from `## Next three actions` below", banner)
        self.assertNotIn("EXTRA-SENTINEL", banner)
        self.assertNotIn("## Extra Context", banner)

    def test_recent_user_messages_filters_noise_in_standalone_and_multiline_records(self):
        self.write_rows([
            "Stop hook feedback: hook said no",
            "<agent-message from=x>ping</agent-message>",
            "[Image: screenshot.png]",
            "clean message one",
            "[Image: a.png]\nreal text after image\nStop hook feedback: noise\n<agent-message id=1>x",
            "Stop hook feedback: only noise\n[Image: b.png]",
            "  \n  Real   spaced\n\ntext  ",
            "x" * 150 + "\n" + "y" * 150,
        ])
        msgs = harness_hooks._recent_user_messages(str(self.transcript), limit=10)
        self.assertEqual(msgs[0], "clean message one")
        self.assertEqual(msgs[1], "real text after image")
        self.assertEqual(msgs[2], "Real spaced text")
        self.assertEqual(len(msgs), 4)
        self.assertEqual(len(msgs[3]), 200)
        for m in msgs:
            for noise in ("Stop hook feedback:", "<agent-message", "[Image:"):
                self.assertNotIn(noise, m)

    def test_leading_agent_message_noise_keeps_following_user_text(self):
        self.write_rows([
            "<agent-message from=worker>done</agent-message>\nPlease wait for my approval before continuing.",
            "<agent-message from=worker id=2>\nline one of report\nline two of report\n</agent-message>\nSecond real ask.",
            [
                {"type": "text", "text": "<agent-message from=w>done</agent-message>"},
                {"type": "text", "text": "Array real user text"},
            ],
            "<agent-message from=w>only noise</agent-message>",
            "<AGENT-MESSAGE x=1>\nonly multi\nline noise\n</AGENT-MESSAGE>",
            "<agent-message unclosed line\nreal after unclosed",
        ])
        msgs = harness_hooks._recent_user_messages(str(self.transcript), limit=10)
        self.assertEqual(msgs, [
            "Please wait for my approval before continuing.",
            "Second real ask.",
            "Array real user text",
            "real after unclosed",
        ])

    def test_fallback_stamps_role_pane_and_live_git_branch(self):
        self.git("init", "-q")
        self.git("checkout", "-q", "-b", "feature/zero-bloat")
        target = self.root / "fb.md"
        harness_hooks._write_fallback_handoff(
            target, "claude", str(self.ws), role_hint="lead-planner", pane_id="w1:p2",
        )
        text = target.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# HANDOFF (auto-fallback) - lead-planner - "))
        self.assertIn(harness_hooks._FALLBACK_MARKER, text.splitlines()[0])
        self.assertIn("- Pane: `w1:p2`", text)
        self.assertIn("- Git branch: `feature/zero-bloat`", text)
        self.assertIn("## Next three actions", text)

    def test_fallback_fails_open_outside_git_and_keeps_old_call_shape(self):
        plain = self.root / "plain"
        plain.mkdir()
        target = self.root / "fb2.md"
        harness_hooks._write_fallback_handoff(target, "codex", str(plain))
        text = target.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# HANDOFF (auto-fallback) - codex - "))
        self.assertNotIn("Git branch", text)
        self.assertNotIn("Pane:", text)
        self.assertEqual(harness_hooks._detect_git_branch(str(plain / "missing")), "")
        self.assertEqual(harness_hooks._detect_git_branch(""), "")
        explicit = self.root / "fb3.md"
        harness_hooks._write_fallback_handoff(explicit, "codex", str(plain), git_branch="pinned")
        self.assertIn("- Git branch: `pinned`", explicit.read_text(encoding="utf-8"))

    def test_trigger_clear_fallback_stamps_role_pane_and_branch(self):
        self.git("init", "-q")
        self.git("checkout", "-q", "-b", "wave/test-branch")
        self.write_rows(["Stop hook feedback: skip", "keep this request"])
        env = {"PITLOOP_SESSION_ROLE": "lead-planner", "HERDR_PANE_ID": "w9:p9"}
        payload = {"session_id": "s1", "cwd": str(self.ws), "pct": 55, "transcript_path": str(self.transcript)}
        for _ in range(2):
            out = handle_rollover_event(
                "claude", "stop", payload, env=env, state_dir=self.state, spawn_clear=False,
            )
        self.assertEqual(out, {})
        files = sorted(default_pending_rollover_dir(self.state).glob("*.json"))
        self.assertTrue(files)
        data = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertTrue(data["is_fallback"])
        text = Path(data["handoff_path"]).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# HANDOFF (auto-fallback) - lead-planner - "))
        self.assertIn("- Pane: `w9:p9`", text)
        self.assertIn("- Git branch: `wave/test-branch`", text)
        self.assertIn("keep this request", text)
        self.assertNotIn("Stop hook feedback", text)


if __name__ == "__main__":
    unittest.main()
