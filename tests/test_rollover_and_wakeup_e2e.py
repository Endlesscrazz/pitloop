"""Exercise native rollover and planner wakeup through real CLI subprocesses."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ocx.hooks import _spawn_pending_ping_flusher, enqueue_pending_planner_ping
from ocx.rollover import evaluate_rollover_stop


def setUpModule():
    # The outer shell may disable planner notification; these tests exercise the enabled path.
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    for name in ("OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_DISABLE_PLANNER_NOTIFY"):
        os.environ.pop(name, None)


SOURCE = Path(__file__).resolve().parents[1] / "src"
FIXTURE = Path(__file__).parent / "fixtures/harness_payloads/codex_rollout_tokens.jsonl"


class RolloverAndWakeupE2ETests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "rollover"
        self.log = self.root / "herdr.jsonl"
        self.registry = self.root / "profiles.toml"
        self.registry.write_text("\n".join(
            f'[profiles.{name}]\ndb_path = "{self.root / name / "pitloop.db"}"'
            for name in ("work", "personal")
        ))
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("OCX_", "PITLOOP_", "HERDR_", "CLAUDE_", "XDG_"))
        }
        self.env.update({
            "PYTHONPATH": str(SOURCE),
            "XDG_DATA_HOME": str(self.root / "xdg"),
            "XDG_CONFIG_HOME": str(self.root / "cfg"),
            "PITLOOP_PROFILES_PATH": str(self.registry),
            "OCX_DB_PATH": str(self.root / "ocx.db"),
            "OCX_STATE_PATH": str(self.root / "state.json"),
            "OCX_MODELS_PATH": str(self.root / "models.toml"),
            "OCX_DIAGNOSTICS_PATH": str(self.root / "diag.jsonl"),
            "OCX_DISABLE_PLANNER_NOTIFY": "1",
            "SHIM_LOG": str(self.log),
            "SHIM_STATE": str(self.state),
        })
        bindir = self.root / "bin"
        bindir.mkdir()
        shim = bindir / "herdr"
        shim.write_text(f"#!{sys.executable}\n" + '''
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with Path(os.environ["SHIM_LOG"]).open("a") as log:
    log.write(json.dumps(args) + "\\n")
if args[:1] == ["--session"]:
    args = args[2:]
if args[:2] == ["agent", "wait"]:
    if os.environ.get("SHIM_START_SUBAGENT") == "1":
        from ocx.rollover import record_subagent_start
        record_subagent_start("old", "late-worker", state_dir=Path(os.environ["SHIM_STATE"]))
    raise SystemExit(int(os.environ.get("SHIM_WAIT_RC", "0")))
if args[:2] == ["agent", "prompt"]:
    raise SystemExit(int(os.environ.get("SHIM_PROMPT_RC", "0")))
if args[:2] == ["pane", "get"]:
    print(json.dumps({"id": "cli:pane:get", "result": {"pane": {"agent": "claude", "agent_session": {"agent": "claude", "kind": "id", "source": "herdr:claude", "value": "sess-1"}, "agent_status": os.environ.get("SHIM_STATUS", "idle"), "cwd": "/tmp", "label": "planner", "pane_id": args[-1], "tab_id": "w1:t1", "terminal_id": "term_1", "workspace_id": "w1"}, "type": "pane_info"}}))
if args[:2] == ["pane", "run"]:
    raise SystemExit(int(os.environ.get("SHIM_CLEAR_RC", "0")))
''')
        shim.chmod(0o755)
        self.env["PATH"] = str(bindir) + os.pathsep + self.env.get("PATH", "")

    def cli(self, *args, payload=None, env=None, module="pitloop.cli"):
        return subprocess.run(
            [sys.executable, "-m", module, *args], cwd=self.workspace,
            env={**self.env, **(env or {})}, input=json.dumps(payload or {}),
            capture_output=True, text=True, timeout=20,
        )

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def hook(self, event, sid, *, env=None, **payload):
        return self.cli(
            "hook", "--event", event, "--harness", "codex", "--no-clear",
            payload={"session_id": sid, "cwd": str(self.workspace), **payload}, env=env,
        )

    def test_codex_native_tokens_request_handoff_and_ignore_trailing_null(self):
        transcript = self.root / "rollout.jsonl"
        transcript.write_text(FIXTURE.read_text())
        for trailing_null in (False, True):
            with self.subTest(trailing_null=trailing_null):
                if trailing_null:
                    with transcript.open("a") as handle:
                        handle.write('{"type":"event_msg","payload":{"type":"token_count","info":null}}\n')
                sid = f"native-{trailing_null}"
                result = self.hook("stop", sid, transcript_path=str(transcript))
                self.assertEqual(result.returncode, 0, result.stderr)
                response = json.loads(result.stdout)
                self.assertEqual(response["decision"], "block")
                self.assertIn("60%", response["reason"])
                status = json.loads((self.root / "xdg/ocx/rollover/sessions" / f"{sid}.json").read_text())
                self.assertEqual(status["phase"], "HANDOFF_REQUESTED")
                self.assertEqual(status["pct"], 60)

    def test_profile_and_session_handoffs_remain_isolated_in_shared_directory(self):
        shared = {"PITLOOP_ROLLOVER_STATE_DIR": str(self.state), "HERDR_PANE_ID": "w1:p1"}
        work = {**shared, "PITLOOP_PROFILE": "work", "HERDR_SESSION": "work"}
        requested = self.hook("stop", "old", env=work, pct=60)
        self.assertEqual(json.loads(requested.stdout)["decision"], "block")
        staged = self.hook("stop", "old", env=work, pct=60)
        self.assertEqual(staged.returncode, 0, staged.stderr)
        markers = {p: p.read_bytes() for p in (self.state / "pending").glob("*.json")}
        self.assertEqual(len(markers), 2)
        for marker in markers:
            owner = json.loads(markers[marker])
            self.assertEqual(owner["profile"], "work")
            self.assertEqual(owner["herdr_session"], "work")
        for profile, session, cwd, harness in (
            ("personal", "demo-session", self.workspace, "codex"),
            ("personal", "work", self.workspace, "codex"),
            ("work", "demo-session", self.workspace, "codex"),
            ("work", "work", self.root, "codex"),
            ("work", "work", self.workspace, "claude"),
        ):
            with self.subTest(profile=profile, session=session, cwd=cwd, harness=harness):
                result = self.cli(
                    "hook", "--event", "session-start", "--harness", harness,
                    payload={"session_id": f"foreign-{profile}-{session}-{harness}-{cwd.name}", "cwd": str(cwd)},
                    env={**shared, "PITLOOP_PROFILE": profile, "HERDR_SESSION": session},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("handoff loaded", result.stdout)
                for path, content in markers.items():
                    self.assertEqual(path.read_bytes(), content)
        old = self.hook("session-start", "old", env=work)
        self.assertNotIn("handoff loaded", old.stdout)
        fresh = self.hook("session-start", "new", env=work)
        self.assertIn("handoff loaded", fresh.stdout)
        self.assertIn("Next three actions", fresh.stdout)
        self.assertFalse(list((self.state / "pending").glob("*.json")))
        self.assertNotIn("handoff loaded", self.hook("session-start", "newer", env=work).stdout)

    def test_profiles_use_their_configured_rollover_state_directories(self):
        for name in ("work", "personal"):
            with self.subTest(profile=name):
                result = self.hook("stop", "same", env={"PITLOOP_PROFILE": name}, pct=60)
                self.assertEqual(json.loads(result.stdout)["decision"], "block")
                path = self.root / name / "rollover/sessions/same.json"
                self.assertEqual(json.loads(path.read_text())["phase"], "HANDOFF_REQUESTED")
        self.assertFalse((self.root / "xdg/ocx/rollover").exists())

    def test_profile_env_and_activation_resolve_the_same_custom_directory(self):
        script = '''
from ocx.rollover import default_rollover_state_dir
from ocx.workspace_profiles import activate_workspace_profile, resolve_workspace_profile
print(default_rollover_state_dir())
with activate_workspace_profile(resolve_workspace_profile(explicit="work")):
    print(default_rollover_state_dir())
'''
        result = subprocess.run(
            [sys.executable, "-c", script], env={**self.env, "PITLOOP_PROFILE": "work"},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [str(self.root / "work/rollover")] * 2)

    def test_birth_identity_keeps_matched_profile_after_cd_to_worktree_or_tmp(self):
        config = self.root / "work-config.json"
        config.write_text(json.dumps({"shunt": {"enabled": True}}))
        other_config = self.root / "personal-config.json"
        other_config.write_text(json.dumps({"shunt": {"enabled": False}, "rollover": {"enabled": False}}))
        self.registry.write_text(
            f'[profiles.work]\nmatch_paths = ["{self.workspace}"]\n'
            f'db_path = "{self.root / "work/pitloop.db"}"\nconfig_path = "{config}"\n'
            f'[profiles.personal]\nmatch_paths = ["/tmp"]\n'
            f'db_path = "{self.root / "personal/pitloop.db"}"\nconfig_path = "{other_config}"\n'
        )
        large_file = self.workspace / "large.txt"
        large_file.write_text("line\n" * 401)
        worktree = self.workspace / ".claude/worktrees/task-1"
        worktree.mkdir(parents=True)
        canonical = self.root / "xdg/ocx/rollover"
        owned = self.root / "work/rollover"
        for name, moved_cwd in (("worktree", worktree), ("tmp", Path("/tmp"))):
            with self.subTest(cwd=moved_cwd):
                sid = f"birth-{name}"
                payload = {"session_id": sid, "cwd": str(self.workspace)}
                start = self.cli("hook", "--event", "session-start", "--harness", "claude", payload=payload)
                self.assertEqual(start.returncode, 0, start.stderr)
                identity_path = canonical / "identities" / f"{sid}.json"
                original = identity_path.read_bytes()
                identity = json.loads(original)
                self.assertEqual(identity["role"], "planner")
                self.assertEqual(identity["launch_cwd"], str(self.workspace))
                payload["cwd"] = str(moved_cwd)
                pre_tool = self.cli(
                    "hook", "--event", "pre-tool", "--harness", "claude",
                    payload={**payload, "tool_name": "Read", "tool_input": {"file_path": str(large_file)}},
                )
                self.assertEqual(pre_tool.returncode, 0, pre_tool.stderr)
                # Only the birth profile enables planner shunting. A worker role,
                # or re-selection by /tmp, would silently allow this whole-file read.
                self.assertEqual(json.loads(pre_tool.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
                for event in ("subagent-start", "subagent-stop"):
                    agent = self.cli(
                        "hook", "--event", event, "--harness", "claude",
                        payload={**payload, "agent_id": "child"},
                    )
                    self.assertEqual(agent.returncode, 0, agent.stderr)
                    if event == "subagent-start":
                        active = json.loads((owned / "subagents" / sid / "child.json").read_text())
                        self.assertEqual(active["agent_id"], "child")
                stop = self.cli(
                    "hook", "--event", "stop", "--harness", "claude", "--no-clear", payload={**payload, "pct": 60},
                )
                self.assertEqual(stop.returncode, 0, stop.stderr)
                self.assertEqual(json.loads(stop.stdout)["decision"], "block")
                status = json.loads((owned / "sessions" / f"{sid}.json").read_text())
                self.assertEqual(status["phase"], "HANDOFF_REQUESTED")
                staged = self.cli(
                    "hook", "--event", "stop", "--harness", "claude", "--no-clear", payload={**payload, "pct": 60},
                )
                self.assertEqual(staged.returncode, 0, staged.stderr)
                markers = list((owned / "pending").glob("*.json"))
                self.assertTrue(markers)
                for path in markers:
                    owner = json.loads(path.read_text())
                    self.assertEqual(owner["profile"], "work")
                    self.assertEqual(owner["cwd"], str(self.workspace))
                    self.assertEqual(owner["from_session"], sid)
                self.assertEqual(identity_path.read_bytes(), original)
                self.assertFalse((owned / "identities").exists())
                self.assertFalse((self.root / "personal/rollover").exists())
                self.assertFalse((canonical / "pending").exists())
                self.assertFalse(list((canonical / "sessions").glob("*.json")))

    def pane_clear(self, **env):
        evaluate_rollover_stop("old", context_pct=60, state_dir=self.state)
        evaluate_rollover_stop("old", context_pct=60, state_dir=self.state)
        result = self.cli(
            "rollover", "pane-clear", "--harness", "codex", "--pane", "w1:p1",
            "--handoff", str(self.root / "handoff.md"), "--session-id", "old",
            "--state-dir", str(self.state), "--cwd", str(self.workspace),
            "--herdr-session", "demo-session", "--json", env=env,
        )
        return result, json.loads(result.stdout)

    def assert_no_clear(self):
        self.assertFalse(any("run" in call for call in self.calls()), self.calls())

    def test_failed_idle_wait_never_clears(self):
        result, response = self.pane_clear(SHIM_WAIT_RC="7")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(response["ok"])
        self.assertEqual(response["reason"], "wait_idle_failed:7")
        self.assert_no_clear()

    def test_subagent_started_during_wait_blocks_clear_and_rearms_state(self):
        result, response = self.pane_clear(SHIM_START_SUBAGENT="1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(response["ok"])
        self.assertTrue(response["reason"].startswith("clear_blocked:"))
        status = json.loads((self.state / "sessions/old.json").read_text())
        self.assertEqual(status["phase"], "DEFERRED_SUBAGENT")
        self.assert_no_clear()

    def test_failed_resume_prompt_reports_failure(self):
        result, response = self.pane_clear(SHIM_PROMPT_RC="8")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(response["ok"])
        self.assertEqual(response["reason"], "resume_prompt_failed:8")
        self.assertTrue(any("/new" in call for call in self.calls()))

    def test_clear_and_resume_succeed(self):
        result, response = self.pane_clear()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(response["ok"])
        self.assertEqual(response["command"], "/new")
        commands = self.calls()
        self.assertEqual(commands[0][2:4], ["agent", "wait"])
        self.assertEqual(commands[1][2:], ["pane", "run", "w1:p1", "/new"])
        self.assertEqual(commands[-1][2:5], ["agent", "prompt", "w1:p1"])

    def test_spawned_flusher_delivers_exact_review_verdict(self):
        queue = self.root / "pings.json"
        message = "[pitloop] sample/task-1 R1 APPROVE (blockers=0 notes=2) -> ready_to_merge"
        self.assertTrue(enqueue_pending_planner_ping("w1:p1", "demo-session", message, queue_path=queue))
        stderr_log = queue.with_suffix(".flusher.stderr.log")
        stderr_log.write_text("X" * 70_000)
        environment = {**self.env, "OCX_DISABLE_PLANNER_NOTIFY": "0"}
        child = _spawn_pending_ping_flusher("w1:p1", "demo-session", queue, environment)
        self.assertIsNotNone(child)
        try:
            self.assertEqual(child.wait(timeout=10), 0)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
        self.assertEqual(json.loads(queue.read_text()), [])
        self.assertLess(stderr_log.stat().st_size, 64 * 1024)
        self.assertNotIn("X", stderr_log.read_text())
        self.assertEqual(self.calls()[-1], ["--session", "demo-session", "agent", "prompt", "w1:p1", message])

    def test_flusher_reports_failed_delivery_and_keeps_queue(self):
        queue = self.root / "pings.json"
        enqueue_pending_planner_ping("w1:p1", "demo-session", "review failed", queue_path=queue)
        result = self.cli(
            "--flush-pings", "--pane", "w1:p1", "--session", "demo-session", "--queue-path", str(queue),
            "--max-attempts", "1", "--interval-sec", "0", module="ocx.hooks",
            env={"OCX_DISABLE_PLANNER_NOTIFY": "0", "SHIM_PROMPT_RC": "9"},
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("remain", result.stderr)
        self.assertEqual(json.loads(queue.read_text())[0]["message"], "review failed")

    def test_busy_background_flusher_does_not_hold_parent_capture_pipes(self):
        queue = self.root / "pings.json"
        pidfile = self.root / "flusher.pid"
        enqueue_pending_planner_ping("w1:p1", "demo-session", "review pending", queue_path=queue)
        parent_script = '''
import os
from pathlib import Path
import sys
from ocx.hooks import _spawn_pending_ping_flusher
child = _spawn_pending_ping_flusher("w1:p1", "demo-session", Path(sys.argv[1]), os.environ)
assert child is not None
Path(sys.argv[2]).write_text(str(child.pid))
print("parent exited")
'''
        try:
            parent = subprocess.run(
                [sys.executable, "-c", parent_script, str(queue), str(pidfile)],
                env={**self.env, "OCX_DISABLE_PLANNER_NOTIFY": "0", "SHIM_STATUS": "working"},
                capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(parent.returncode, 0, parent.stderr)
            self.assertEqual(parent.stdout.strip(), "parent exited")
            self.assertEqual(len(json.loads(queue.read_text())), 1)
            self.assertTrue(queue.with_suffix(".flusher.stderr.log").is_file())
        finally:
            if pidfile.is_file():
                try:
                    os.kill(int(pidfile.read_text()), signal.SIGTERM)
                except ProcessLookupError:
                    pass


if __name__ == "__main__":
    unittest.main()
