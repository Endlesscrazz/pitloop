"""Hermetic tests for the stdio MCP server (src/ocx/mcp_server.py)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from ocx import mcp_server
from ocx.critic import CriticFinding, CriticError, default_max_rounds_for_tier, save_critic_review
from ocx.delegate_runner import DelegationRunResult
from ocx.mcp_server import PitloopMcpServer
from ocx.routing_policy import resolve_delegation
from ocx.schema import CriticReport, default_db_path
from ocx.state_machine import TaskStateMachine, set_task_planner_owner
from ocx.worktree import default_worktree_path, remove_worktree
from tests._isolation import IsolatedTestCase

SRC_DIR = Path(mcp_server.__file__).resolve().parent.parent
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def setUpModule() -> None:
    """Isolated temp-DB inbox tests must not be blocked by an outer planner-notify disable.

    Both disable names are removed for this module only and restored when it ends.
    """
    patcher = mock.patch.dict(os.environ)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    for name in ("OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_DISABLE_PLANNER_NOTIFY"):
        os.environ.pop(name, None)


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
    )
    return done.stdout.strip()


def rpc(method: str, params: dict | None = None, request_id: int | None = 1) -> dict:
    message: dict = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    return message


def tool_call(name: str, arguments: dict, request_id: int = 1) -> dict:
    return rpc("tools/call", {"name": name, "arguments": arguments}, request_id)


class McpTestCase(IsolatedTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        home = self.tmp / "harness-home"
        home.mkdir()
        env = mock.patch.dict(os.environ, {
            **GIT_ENV, "PITLOOP_PROFILES_PATH": str(self.tmp / "no-profiles.toml"),
            "HOME": str(home), "CODEX_HOME": str(home / ".codex"),
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PITLOOP_PROFILE", None)
        self.db = self.tmp / "ocx.db"
        self.state = self.tmp / "state.json"
        self.server = self.new_server()

    def new_server(self) -> PitloopMcpServer:
        return PitloopMcpServer(
            db_path=self.db,
            state_path=self.state,
            config_path=self.tmp / "missing-config.json",
            skills_dir=self.tmp / "no-global-skills",
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="name status\n", stderr=""),
        )

    def call(self, name: str, arguments: dict, server: PitloopMcpServer | None = None) -> tuple[dict, bool]:
        reply = (server or self.server).handle_message(tool_call(name, arguments))
        self.assertIsNotNone(reply)
        self.assertNotIn("error", reply, reply)
        result = reply["result"]
        self.assertEqual(result["content"][0]["type"], "text")
        return json.loads(result["content"][0]["text"]), result["isError"]

    def make_repo(self, name: str = "demo-repo") -> Path:
        repo = self.tmp / "repos" / name
        repo.mkdir(parents=True)
        git(repo, "init", "-q", "-b", "main")
        (repo / "README.md").write_text("demo\n", encoding="utf-8")
        (repo / "src").mkdir()
        (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        return repo

    def commit_change(self, worktree: Path, rel: str, content: str = "VALUE = 1\n") -> None:
        target = worktree / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        git(worktree, "add", "-A")
        git(worktree, "commit", "-q", "-m", "work")

    def critic_report(self, task, kwargs: dict, verdict: str = "approve", reviewer: str = "codex") -> CriticReport:
        return CriticReport(
            project=task.project, task_id=task.task_id, round_num=kwargs["round_num"],
            reviewer=reviewer, model="test-model",
            base_sha=kwargs["base_sha"], head_sha=kwargs["head_sha"],
            verdict=verdict, blockers=(), notes=(), summary="looks fine",
            duration_sec=0.1, created_at="2026-01-01T00:00:00Z",
        )

    def rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return conn.execute(sql, params).fetchall()

    def dispatch_task(self, repo: Path, task_id: str = "task-one", **extra: object) -> dict:
        args = {
            "task_id": task_id,
            "repo": str(repo),
            "goal": "Add a helper module",
            "allowed_paths": ["src/"],
            "acceptance_cmd": f"{sys.executable} -c \"import sys; sys.exit(0)\"",
            "tier": 2,
            "executor": "claude",
            **extra,
        }
        payload, is_error = self.call("pitloop_dispatch", args)
        self.assertFalse(is_error, payload)
        return payload


class ProtocolTests(McpTestCase):
    def test_initialize_echoes_supported_version(self) -> None:
        for version in mcp_server.SUPPORTED_PROTOCOL_VERSIONS:
            reply = self.server.handle_message(rpc("initialize", {"protocolVersion": version}))
            result = reply["result"]
            self.assertEqual(result["protocolVersion"], version)
            self.assertEqual(result["capabilities"], {"tools": {}})
            self.assertEqual(result["serverInfo"]["name"], "pitloop")
            self.assertTrue(result["serverInfo"]["version"])

    def test_initialize_unknown_version_falls_back(self) -> None:
        reply = self.server.handle_message(rpc("initialize", {"protocolVersion": "1999-01-01"}))
        self.assertEqual(reply["result"]["protocolVersion"], "2024-11-05")

    def test_initialized_notification_has_no_response(self) -> None:
        self.assertIsNone(
            self.server.handle_message(rpc("notifications/initialized", request_id=None))
        )

    def test_ping(self) -> None:
        self.assertEqual(self.server.handle_message(rpc("ping"))["result"], {})

    def test_tools_list_has_four_tools_with_schemas(self) -> None:
        tools = self.server.handle_message(rpc("tools/list"))["result"]["tools"]
        # The four core tools keep their order; 16-C P4c appends the background job and inbox tools.
        self.assertEqual(
            [t["name"] for t in tools][:4],
            ["pitloop_delegate", "pitloop_dispatch", "pitloop_gate", "pitloop_status"],
        )
        self.assertEqual(
            [t["name"] for t in tools][4:],
            ["pitloop_delegate_status", "pitloop_delegate_cancel", "pitloop_delegate_reconcile",
             "pitloop_planner_delivery"],
        )
        for tool in tools:
            self.assertTrue(tool["description"])
            self.assertEqual(tool["inputSchema"]["type"], "object")
        by_name = {t["name"]: t["inputSchema"] for t in tools}
        self.assertEqual(by_name["pitloop_delegate"]["required"], ["task_class", "prompt"])
        self.assertEqual(by_name["pitloop_dispatch"]["required"], ["task_id", "repo", "goal"])
        self.assertEqual(by_name["pitloop_gate"]["required"], ["task_id"])
        self.assertNotIn("required", by_name["pitloop_status"])
        self.assertEqual(
            by_name["pitloop_delegate"]["properties"]["task_class"]["enum"],
            ["bulk-read", "research", "lens-review"],
        )

    def test_unknown_method(self) -> None:
        reply = self.server.handle_message(rpc("no/such/method"))
        self.assertEqual(reply["error"]["code"], -32601)

    def test_unknown_notification_is_silent(self) -> None:
        self.assertIsNone(self.server.handle_message(rpc("no/such/method", request_id=None)))

    def test_unknown_tool_is_invalid_params(self) -> None:
        reply = self.server.handle_message(tool_call("pitloop_nope", {}))
        self.assertEqual(reply["error"]["code"], -32602)

    def test_missing_required_args_is_tool_error(self) -> None:
        for name in ("pitloop_delegate", "pitloop_dispatch", "pitloop_gate"):
            payload, is_error = self.call(name, {})
            self.assertTrue(is_error, name)
            self.assertIn("missing required argument", payload["error"])

    def test_bad_argument_types_and_enums_are_tool_errors(self) -> None:
        payload, is_error = self.call(
            "pitloop_delegate", {"task_class": "write-code", "prompt": "x"}
        )
        self.assertTrue(is_error)
        self.assertIn("task_class", payload["error"])
        payload, is_error = self.call(
            "pitloop_dispatch",
            {"task_id": "t", "repo": str(self.tmp), "goal": "g", "tier": 9},
        )
        self.assertTrue(is_error)
        self.assertIn("tier", payload["error"])
        payload, is_error = self.call("pitloop_status", {"include_pool": "yes"})
        self.assertTrue(is_error)


class FramingTests(McpTestCase):
    def run_stream(self, raw: bytes) -> bytes:
        out = io.BytesIO()
        self.server.serve(io.BytesIO(raw), out)
        return out.getvalue()

    def test_newline_delimited_round_trip(self) -> None:
        raw = b"\n".join(
            json.dumps(m).encode()
            for m in (
                rpc("initialize", {"protocolVersion": "2025-06-18"}, 1),
                rpc("notifications/initialized", request_id=None),
                rpc("ping", request_id=2),
                rpc("tools/list", request_id=3),
            )
        ) + b"\n"
        lines = self.run_stream(raw).decode().splitlines()
        self.assertEqual(len(lines), 3)
        replies = [json.loads(line) for line in lines]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        self.assertEqual(len(replies[2]["result"]["tools"]), 8)  # 4 core + 4 background/inbox tools (16-C P4c)

    def test_content_length_round_trip_echoes_framing(self) -> None:
        def frame(message: dict) -> bytes:
            body = json.dumps(message).encode()
            return b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body

        raw = frame(rpc("initialize", {"protocolVersion": "2024-11-05"}, 1)) + frame(
            rpc("tools/list", request_id=2)
        )
        out = self.run_stream(raw)
        stream = io.BytesIO(out)
        replies = []
        while True:
            body, framing = mcp_server.read_message(stream)
            if body is None:
                break
            self.assertEqual(framing, "lsp")
            replies.append(json.loads(body))
        self.assertEqual([r["id"] for r in replies], [1, 2])
        self.assertTrue(out.startswith(b"Content-Length: "))

    def test_mixed_framing_replies_match_each_request(self) -> None:
        body = json.dumps(rpc("ping", request_id=2)).encode()
        raw = (
            json.dumps(rpc("ping", request_id=1)).encode() + b"\n"
            + b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )
        out = self.run_stream(raw)
        first, _, rest = out.partition(b"\n")
        self.assertEqual(json.loads(first)["id"], 1)
        self.assertTrue(rest.startswith(b"Content-Length: "))

    def test_malformed_json_returns_parse_error_and_loop_continues(self) -> None:
        raw = b"{not json\n" + json.dumps(rpc("ping", request_id=7)).encode() + b"\n"
        lines = self.run_stream(raw).decode().splitlines()
        self.assertEqual(json.loads(lines[0])["error"]["code"], -32700)
        self.assertIsNone(json.loads(lines[0])["id"])
        self.assertEqual(json.loads(lines[1])["id"], 7)

    def test_malformed_content_length_frame(self) -> None:
        raw = b"Content-Length: abc\r\n\r\n" + json.dumps(rpc("ping", request_id=2)).encode() + b"\n"
        out = self.run_stream(raw)
        body, framing = mcp_server.read_message(io.BytesIO(out))
        self.assertEqual(framing, "lsp")
        self.assertEqual(json.loads(body)["error"]["code"], -32600)

    def test_invalid_request_shapes_do_not_crash(self) -> None:
        raw = b"[1,2]\n42\n{\"jsonrpc\":\"2.0\",\"id\":5}\n" + json.dumps(rpc("ping", request_id=9)).encode() + b"\n"
        replies = [json.loads(line) for line in self.run_stream(raw).decode().splitlines()]
        self.assertEqual(replies[-1]["id"], 9)
        self.assertTrue(all("error" in r for r in replies[:-1] if isinstance(r, dict)))

    def test_subprocess_stdout_carries_only_json_rpc(self) -> None:
        env = dict(os.environ)
        env.update(
            PYTHONPATH=str(SRC_DIR),
            OCX_DB_PATH=str(self.db),
            OCX_STATE_PATH=str(self.state),
        )
        raw = b"".join(
            json.dumps(m).encode() + b"\n"
            for m in (rpc("initialize", {"protocolVersion": "2025-03-26"}, 1), rpc("tools/list", request_id=2))
        )
        done = subprocess.run(
            [sys.executable, "-m", "ocx.mcp_server"], input=raw, capture_output=True, env=env, timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        lines = done.stdout.decode().splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertEqual(json.loads(line)["jsonrpc"], "2.0")


class DelegateToolTests(McpTestCase):
    def fake_result(self, *, exit_code: int = 0, dry_run: bool = False) -> DelegationRunResult:
        plan = resolve_delegation("research", harness="claude")
        return DelegationRunResult(
            plan=plan,
            command=("echo", "x"),
            dry_run=dry_run,
            exit_code=exit_code,
            summary="" if dry_run else "short summary",
            output_path=None if dry_run else str(self.tmp / "out.md"),
            full_chars=0 if dry_run else 4000,
            summary_chars=0 if dry_run else 200,
            est_tokens_saved=0 if dry_run else 950,
            duration_ms=12,
        )

    def test_delegate_records_event_and_returns_summary(self) -> None:
        with mock.patch.object(mcp_server, "run_delegation", return_value=self.fake_result()) as run:
            payload, is_error = self.call(
                "pitloop_delegate",
                {
                    "task_class": "research",
                    "prompt": "Find the retry logic",
                    "paths": ["src/a.py", "src/b.py"],
                    "project": "demo",
                    "parent_harness": "claude",
                },
            )
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["summary"], "short summary")
        self.assertEqual(payload["est_tokens_saved"], 950)
        self.assertIsInstance(payload["delegation_id"], int)
        args, kwargs = run.call_args
        self.assertEqual(args[0], "research")
        self.assertIn("src/a.py", args[1])
        self.assertEqual(kwargs["files"], 2)
        rows = self.rows(
            "SELECT project, parent_harness, task_class, worker_harness, raw_est_tokens, "
            "summary_tokens, outcome FROM delegation_events"
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0:3], ("demo", "claude", "research"))
        self.assertEqual(rows[0][4:], (1000, 50, "completed"))

    def test_delegate_dry_run_and_record_false_write_nothing(self) -> None:
        with mock.patch.object(mcp_server, "run_delegation", return_value=self.fake_result(dry_run=True)):
            payload, is_error = self.call(
                "pitloop_delegate", {"task_class": "research", "prompt": "x", "dry_run": True}
            )
        self.assertFalse(is_error)
        self.assertTrue(payload["dry_run"])
        self.assertNotIn("delegation_id", payload)
        with mock.patch.object(mcp_server, "run_delegation", return_value=self.fake_result()):
            payload, _ = self.call(
                "pitloop_delegate", {"task_class": "research", "prompt": "x", "record": False}
            )
        self.assertNotIn("delegation_id", payload)
        self.assertFalse(self.db.exists() and self.rows("SELECT * FROM delegation_events"))

    def test_delegate_without_model_uses_supported_parent_harness(self) -> None:
        for parent, expected in (("agy", "agy"), (" AGY ", "agy"), ("codex", "codex"),
                                 ("gemini", "gemini"), ("claude", "claude"), ("", "claude"),
                                 ("unknown", "claude"), (None, "claude")):
            for model in (None, "", "auto", "AUTO"):
                with self.subTest(parent=parent, model=model):
                    args = {"task_class": "bulk-read", "prompt": "Find entry points", "dry_run": True}
                    if parent is not None:
                        args["parent_harness"] = parent
                    if model is not None:
                        args["model"] = model
                    payload, is_error = self.call("pitloop_delegate", args)
                    self.assertFalse(is_error, payload)
                    self.assertEqual(payload["harness"], expected)
                    self.assertEqual(payload["command"][0], expected)
        self.assertFalse(self.db.exists())

    def test_delegate_explicit_model_overrides_parent_harness(self) -> None:
        for model, expected in (("gpt-5.3-codex", "codex"), ("claude-haiku-4-5", "claude")):
            with self.subTest(model=model):
                payload, is_error = self.call("pitloop_delegate", {
                    "task_class": "research", "prompt": "Find entry points", "dry_run": True,
                    "parent_harness": "agy", "model": model,
                })
                self.assertFalse(is_error, payload)
                self.assertEqual(payload["harness"], expected)
                self.assertEqual(payload["model"], model)
                self.assertEqual(payload["command"][0], expected)

    def test_delegate_worker_failure_is_tool_error(self) -> None:
        from ocx.delegate_runner import DelegationRunError

        with mock.patch.object(mcp_server, "run_delegation", side_effect=DelegationRunError("boom")):
            payload, is_error = self.call(
                "pitloop_delegate", {"task_class": "bulk-read", "prompt": "x"}
            )
        self.assertTrue(is_error)
        self.assertIn("boom", payload["error"])

    def test_delegate_bad_cwd_is_tool_error(self) -> None:
        payload, is_error = self.call(
            "pitloop_delegate",
            {"task_class": "research", "prompt": "x", "cwd": str(self.tmp / "nope")},
        )
        self.assertTrue(is_error)
        self.assertIn("cwd", payload["error"])


class DispatchToolTests(McpTestCase):
    def test_dispatch_cuts_worktree_and_records_routing(self) -> None:
        repo = self.make_repo()
        payload = self.dispatch_task(repo, executor="auto")
        task = payload["task"]
        worktree = Path(task["worktree"])
        self.assertTrue(worktree.is_dir())
        self.assertEqual(task["branch"], "pitloop/task-one")
        self.assertEqual(task["state"], "queued")
        self.assertEqual(task["tier"], 2)
        self.assertEqual(task["allowed_paths"], ["src/"])
        self.assertFalse(payload["launched"])
        self.assertEqual(git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), "pitloop/task-one")
        prompt = Path(payload["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("## Pitloop Context (auto)", prompt)
        self.assertIn("Add a helper module", prompt)
        routing = self.rows(
            "SELECT project, task_id, routing_reason FROM task_routing WHERE task_id = ?", ("task-one",)
        )
        self.assertEqual(len(routing), 1)
        self.assertEqual(routing[0][0], "demo-repo")
        self.assertTrue(routing[0][2])
        self.assertIn(payload["route"]["executor"], ("claude", "codex", "agy"))
        self.assertEqual(len(self.rows("SELECT * FROM tasks")), 1)

    def test_dispatch_explicit_executor_uses_requested(self) -> None:
        repo = self.make_repo()
        payload = self.dispatch_task(repo, executor="codex")
        self.assertEqual(payload["route"]["executor"], "codex")
        self.assertEqual(payload["task"]["executor"], "codex")

    def test_dispatch_dry_run_creates_nothing(self) -> None:
        repo = self.make_repo()
        with mock.patch.object(mcp_server, "match_skills", return_value=[]):
            payload, is_error = self.call(
                "pitloop_dispatch",
                {"task_id": "dry-one", "repo": str(repo), "goal": "g", "dry_run": True, "executor": "claude"},
            )
        self.assertFalse(is_error, payload)
        self.assertTrue(payload["dry_run"])
        self.assertFalse(Path(payload["worktree"]).exists())
        self.assertNotIn("pitloop/dry-one", git(repo, "branch", "--list", "pitloop/*"))

    def test_dispatch_duplicate_task_is_error_and_leaves_first_intact(self) -> None:
        repo = self.make_repo()
        first = self.dispatch_task(repo)
        with mock.patch.object(mcp_server, "match_skills", return_value=[]):
            payload, is_error = self.call(
                "pitloop_dispatch",
                {"task_id": "task-one", "repo": str(repo), "goal": "again", "executor": "claude"},
            )
        self.assertTrue(is_error)
        self.assertTrue(Path(first["task"]["worktree"]).is_dir())
        self.assertEqual(len(self.rows("SELECT * FROM tasks")), 1)

    def test_dispatch_rolls_back_worktree_when_state_write_fails(self) -> None:
        repo = self.make_repo()
        with mock.patch.object(mcp_server, "match_skills", return_value=[]), mock.patch.object(
            mcp_server.TaskStateMachine, "publish_state", side_effect=RuntimeError("publish failed")
        ):
            payload, is_error = self.call(
                "pitloop_dispatch",
                {"task_id": "rb-one", "repo": str(repo), "goal": "g", "executor": "claude"},
            )
        self.assertTrue(is_error)
        self.assertIn("publish failed", payload["error"])
        self.assertEqual(self.rows("SELECT * FROM tasks WHERE task_id = 'rb-one'"), [])
        self.assertEqual(git(repo, "branch", "--list", "pitloop/rb-one"), "")

    def test_dispatch_not_a_repo_is_tool_error(self) -> None:
        plain = self.tmp / "plain"
        plain.mkdir()
        payload, is_error = self.call(
            "pitloop_dispatch", {"task_id": "x-1", "repo": str(plain), "goal": "g"}
        )
        self.assertTrue(is_error)

    def test_dispatch_launch_uses_pool_run_command(self) -> None:
        repo = self.make_repo()
        fake = mock.Mock(
            return_value=subprocess.CompletedProcess(
                [], 0, stdout='{"pane_id": "p-7", "backend": "pool"}\n', stderr=""
            )
        )
        self.server.runner = fake
        payload = self.dispatch_task(repo, launch=True)
        self.assertTrue(payload["launched"])
        self.assertEqual(payload["launch"]["pane_id"], "p-7")
        argv = fake.call_args.args[0]
        self.assertIs(fake.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertIn("--pool", argv)
        self.assertEqual(argv[argv.index("run") + 1], "task-one")
        self.assertEqual(argv[argv.index("--executor") + 1], "claude")
        self.assertEqual(argv[argv.index("--db") + 1], str(self.db))

    def test_dispatch_launch_failure_reports_error_but_keeps_task(self) -> None:
        repo = self.make_repo()
        self.server.runner = mock.Mock(
            return_value=subprocess.CompletedProcess([], 3, stdout="", stderr="no free pane")
        )
        with mock.patch.object(mcp_server, "match_skills", return_value=[]):
            payload, is_error = self.call(
                "pitloop_dispatch",
                {"task_id": "lf-one", "repo": str(repo), "goal": "g", "executor": "claude", "launch": True},
            )
        self.assertTrue(is_error)
        self.assertIn("no free pane", payload["error"])
        self.assertFalse(payload["launched"])
        self.assertEqual(len(self.rows("SELECT * FROM tasks WHERE task_id = 'lf-one'")), 1)


class GateToolTests(McpTestCase):
    def test_gate_stage1_pass_persists_verification(self) -> None:
        repo = self.make_repo()
        task = self.dispatch_task(repo)["task"]
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one"})
        self.assertFalse(is_error, payload)
        self.assertTrue(payload["stage1"]["passed"], payload)
        self.assertIsNone(payload["stage2"])
        self.assertTrue(payload["passed"])
        names = {c["name"] for c in payload["stage1"]["checks"]}
        self.assertTrue(names)
        rows = self.rows("SELECT task_id, passed FROM verifications")
        self.assertEqual(rows, [("task-one", 1)])
        self.assertEqual(payload["state"], "verifying")
        self.assertTrue(Path(payload["receipt_path"]).is_file())

    def test_gate_stage1_scope_violation_fails(self) -> None:
        repo = self.make_repo()
        task = self.dispatch_task(repo)["task"]
        self.commit_change(Path(task["worktree"]), "docs/outside.md", "x\n")
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        self.assertFalse(payload["stage1"]["passed"])
        self.assertEqual(payload["stage2"], {"skipped": True, "reason": "Stage 1 failed"})
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["state"], "failed")
        self.assertEqual(self.rows("SELECT * FROM critic_reviews"), [])
        self.assertEqual(self.rows("SELECT passed FROM verifications"), [(0,)])

    def test_gate_dirty_worktree_fails_unless_allowed(self) -> None:
        repo = self.make_repo()
        task = self.dispatch_task(repo)["task"]
        worktree = Path(task["worktree"])
        self.commit_change(worktree, "src/helper.py")
        (worktree / "src" / "scratch.py").write_text("x = 1\n", encoding="utf-8")
        payload, _ = self.call("pitloop_gate", {"task_id": "task-one"})
        self.assertFalse(payload["stage1"]["passed"])

    def test_gate_review_runs_mocked_critic_and_persists(self) -> None:
        repo = self.make_repo()
        task = self.dispatch_task(repo)["task"]
        self.commit_change(Path(task["worktree"]), "src/helper.py")

        def fake_critic(t, **kwargs):
            self.assertIn("src/helper.py", kwargs["diff_text"])
            self.assertEqual(kwargs["round_num"], 1)
            return CriticReport(
                project=t.project, task_id=t.task_id, round_num=kwargs["round_num"],
                reviewer="codex", model="test-model",
                base_sha=kwargs["base_sha"], head_sha=kwargs["head_sha"],
                verdict="approve", blockers=(), notes=(), summary="looks fine",
                duration_sec=0.1, created_at="2026-01-01T00:00:00Z",
            )

        with mock.patch.object(mcp_server, "run_critic_review", side_effect=fake_critic) as critic:
            payload, is_error = self.call(
                "pitloop_gate", {"task_id": "task-one", "run_review": True, "reviewer": "codex"}
            )
        self.assertFalse(is_error, payload)
        self.assertEqual(critic.call_count, 1)
        self.assertEqual(critic.call_args.kwargs["reviewer"], "codex")
        self.assertIs(critic.call_args.kwargs["enforce_opposite_vendor"], True)
        self.assertIs(critic.call_args.kwargs["require_coverage"], True)
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["state"], "ready_to_merge")
        rows = self.rows("SELECT task_id, round_num, reviewer, verdict FROM critic_reviews")
        self.assertEqual(rows, [("task-one", 1, "codex", "approve")])

    def test_gate_review_checks_worker_binding_in_server_ledger_never_the_default(self) -> None:
        """An active worker binding in the ledger the server opened refuses the verdict ping.

        The default ledger (a sentinel here) must never be opened while the server has its own.
        """
        pane, session = "w1:p2H", "side"
        repo = self.make_repo()
        task = self.dispatch_task(repo)["task"]
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        with TaskStateMachine(self.db, self.state) as machine:
            set_task_planner_owner(machine.connection, task["project"], "task-one",
                                   planner_pane_id=pane, planner_session=session)
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            connection.execute(
                "INSERT INTO task_runtime_bindings (project, task_id, attempt_id, binding_version, "
                "herdr_session, pane_id, agent, status, bound_at) "
                "VALUES (?, 'other-worker', 1, 1, ?, ?, 'claude', 'active', '2026-12-18T00:00:00Z')",
                (task["project"], session, pane))
            connection.commit()
        sentinel = default_db_path()
        self.assertFalse(sentinel.is_relative_to(self.tmp))
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(sentinel)) as connection:
            connection.execute("CREATE TABLE sentinel (x)")
        self.isolation.expect_recipient(pane)  # a live, idle planner: only the binding can refuse it
        real_connect, outside = sqlite3.connect, []

        def spy(database, *args, **kwargs):
            text = str(database)
            if text.startswith("file:"):
                text = text[len("file:"):].split("?", 1)[0]
                text = text[2:] if text.startswith("//") else text
            if text != ":memory:" and not os.path.realpath(text).startswith(str(self.tmp)):
                outside.append(str(database))
                raise sqlite3.OperationalError("test refused to open a ledger outside the server tmp dir")
            return real_connect(database, *args, **kwargs)

        def fake_critic(t, **kwargs):
            return self.critic_report(t, kwargs)

        with mock.patch.object(mcp_server, "run_critic_review", side_effect=fake_critic), \
                mock.patch.object(sqlite3, "connect", spy):
            payload, is_error = self.call(
                "pitloop_gate", {"task_id": "task-one", "run_review": True, "reviewer": "codex"})
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertEqual(self.isolation.transport.deliveries, [], "a worker-bound pane must get no prompt")
        self.assertEqual(outside, [], "the default ledger must not be opened when the server has its own")

    def test_notify_verdict_passes_the_given_ledger_and_stays_callable_without_it(self) -> None:
        task = mock.Mock(project="p", task_id="t", state="ready_to_merge")
        critic = mock.Mock(round_num=1, verdict="approve", blockers=(), notes=())
        with mock.patch.object(mcp_server, "resolve_review_planner", return_value=("w1:p2H", "side")), \
                mock.patch.object(mcp_server, "notify_planner_review_verdict") as notify:
            PitloopMcpServer._notify_verdict(task, critic)
            self.assertIsNone(notify.call_args.kwargs.get("db_path"))
            self.server._notify_verdict(task, critic, db_path=self.db)
            self.assertEqual(notify.call_args.kwargs["db_path"], self.db)

    def test_gate_unknown_task_is_tool_error(self) -> None:
        payload, is_error = self.call("pitloop_gate", {"task_id": "ghost"})
        self.assertTrue(is_error)
        self.assertIn("ghost", payload["error"])


class StatusToolTests(McpTestCase):
    def test_status_empty_without_db_and_without_herdr(self) -> None:
        with mock.patch.object(mcp_server, "inspect_executor_pool", side_effect=FileNotFoundError("herdr")):
            payload, is_error = self.call("pitloop_status", {})
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["tasks"], [])
        self.assertEqual(payload["goals"], [])
        self.assertFalse(payload["pool"]["available"])
        self.assertIn("herdr", payload["pool"]["error"])
        self.assertFalse(self.db.exists())

    def test_status_lists_tasks_goals_and_pool(self) -> None:
        repo = self.make_repo()
        self.dispatch_task(repo)
        with self.server._machine() as machine:
            machine.create_goal(goal_id="goal-1", title="Ship it", project="demo-repo")
            machine.link_task_to_goal("goal-1", "demo-repo", "task-one")
        slots = [
            {"pane_id": "p1", "tab_label": "executor-sessions", "free": True},
            {"pane_id": "p2", "tab_label": "executor-sessions", "free": False},
        ]
        with mock.patch.object(mcp_server, "inspect_executor_pool", return_value=slots):
            payload, is_error = self.call("pitloop_status", {"project": "demo-repo"})
        self.assertFalse(is_error, payload)
        self.assertEqual([t["task_id"] for t in payload["tasks"]], ["task-one"])
        self.assertEqual(payload["counts"], {"queued": 1})
        self.assertEqual([g["goal_id"] for g in payload["goals"]], ["goal-1"])
        self.assertEqual(payload["pool"], {
            "available": True, "total": 2, "free": 1,
            "slots": [
                {"pane_id": "p1", "tab": "executor-sessions", "free": True, "reclaimable": False},
                {"pane_id": "p2", "tab": "executor-sessions", "free": False, "reclaimable": False},
            ],
        })

    def test_status_flags_skip_pool_and_goals(self) -> None:
        repo = self.make_repo()
        self.dispatch_task(repo)
        with mock.patch.object(mcp_server, "inspect_executor_pool") as pool:
            payload, _ = self.call(
                "pitloop_status", {"include_pool": False, "include_goals": False}
            )
        pool.assert_not_called()
        self.assertNotIn("pool", payload)
        self.assertNotIn("goals", payload)
        self.assertEqual(len(payload["tasks"]), 1)

    def test_status_project_filter(self) -> None:
        repo = self.make_repo()
        self.dispatch_task(repo)
        with mock.patch.object(mcp_server, "inspect_executor_pool", return_value=[]):
            payload, _ = self.call("pitloop_status", {"project": "other"})
        self.assertEqual(payload["tasks"], [])


class LoopSurvivalTests(McpTestCase):
    def test_handler_crash_never_kills_the_loop(self) -> None:
        with mock.patch.object(PitloopMcpServer, "_tool_status", side_effect=RuntimeError("kaput")):
            self.server._handlers["pitloop_status"] = self.server._tool_status
            raw = (
                json.dumps(tool_call("pitloop_status", {}, 1)).encode() + b"\n"
                + json.dumps(rpc("ping", request_id=2)).encode() + b"\n"
            )
            out = io.BytesIO()
            self.server.serve(io.BytesIO(raw), out)
        first, second = [json.loads(l) for l in out.getvalue().decode().splitlines()]
        self.assertTrue(first["result"]["isError"])
        self.assertIn("kaput", first["result"]["content"][0]["text"])
        self.assertEqual(second["result"], {})

    def test_tool_stdout_prints_are_kept_off_the_protocol_stream(self) -> None:
        def noisy(_args):
            print("stray text that must not reach stdout")
            return {"ok": True}

        self.server._handlers["pitloop_status"] = noisy
        real_stdout = io.StringIO()
        with mock.patch.object(sys, "stdout", real_stdout), mock.patch.object(sys, "stderr", io.StringIO()):
            reply = self.server.handle_message(tool_call("pitloop_status", {}))
        self.assertEqual(real_stdout.getvalue(), "")
        self.assertFalse(reply["result"]["isError"])


# --------------------------------------------------------------------------- round 1 blockers

def critic_json(files: list[str], verdict: str = "approve") -> str:
    return json.dumps({
        "verdict": verdict, "summary": "reviewed", "blockers": [], "notes": [],
        "reviewed_files": files,
    })


def lsp_frame(raw: bytes) -> bytes:
    return b"Content-Length: " + str(len(raw)).encode() + b"\r\n\r\n" + raw


class EnvelopeAndArgumentTests(McpTestCase):
    def test_bad_envelopes_are_rejected_without_running_handlers(self) -> None:
        handler = mock.Mock(return_value={"ok": True})
        self.server._handlers["pitloop_status"] = handler
        call = {"name": "pitloop_status", "arguments": {}}
        cases = [
            ({"jsonrpc": "1.0", "id": 1, "method": "tools/call", "params": call}, 1),
            ({"id": 2, "method": "tools/call", "params": call}, 2),
            ({"jsonrpc": "2.0", "id": True, "method": "tools/call", "params": call}, None),
            ({"jsonrpc": "2.0", "id": {"a": 1}, "method": "tools/call", "params": call}, None),
            ({"jsonrpc": "2.0", "id": [1], "method": "tools/call", "params": call}, None),
            ({"jsonrpc": "2.0", "id": 1.5, "method": "tools/call", "params": call}, None),
        ]
        for message, expected_id in cases:
            reply = self.server.handle_message(message)
            self.assertEqual(reply["error"]["code"], -32600, message)
            self.assertEqual(reply["id"], expected_id, message)
        handler.assert_not_called()

    def test_valid_id_types_are_accepted(self) -> None:
        for request_id in (1, 0, "abc", None):
            reply = self.server.handle_message({"jsonrpc": "2.0", "id": request_id, "method": "ping"})
            self.assertEqual(reply["result"], {})
            self.assertEqual(reply["id"], request_id)

    def test_bad_envelope_over_the_wire_keeps_serving(self) -> None:
        raw = (
            b'{"jsonrpc":"2.0","id":true,"method":"ping"}\n'
            + json.dumps(rpc("ping", request_id=4)).encode() + b"\n"
        )
        out = io.BytesIO()
        self.server.serve(io.BytesIO(raw), out)
        first, second = [json.loads(line) for line in out.getvalue().decode().splitlines()]
        self.assertEqual(first["error"]["code"], -32600)
        self.assertIsNone(first["id"])
        self.assertEqual(second["id"], 4)

    def test_explicit_null_is_rejected_before_any_handler_runs(self) -> None:
        with mock.patch.object(mcp_server, "run_delegation") as run:
            payload, is_error = self.call(
                "pitloop_delegate", {"task_class": "research", "prompt": "x", "record": None}
            )
        self.assertTrue(is_error)
        self.assertIn("record must not be null", payload["error"])
        run.assert_not_called()
        status = mock.Mock(return_value={})
        self.server._handlers["pitloop_status"] = status
        payload, is_error = self.call("pitloop_status", {"include_goals": None, "project": None})
        self.assertTrue(is_error)
        self.assertIn("include_goals must not be null", payload["error"])
        self.assertIn("project must not be null", payload["error"])
        status.assert_not_called()
        payload, is_error = self.call("pitloop_gate", {"task_id": None})
        self.assertTrue(is_error)

    def test_omitted_optionals_still_use_defaults(self) -> None:
        payload, is_error = self.call("pitloop_status", {"include_pool": False})
        self.assertFalse(is_error, payload)


class StrictFramingTests(McpTestCase):
    def run_stream(self, raw: bytes, max_frame: int | None = None) -> list[tuple[dict, str]]:
        out = io.BytesIO()
        limit = mock.patch.object(mcp_server, "MAX_FRAME_BYTES", max_frame) if max_frame else contextlib.nullcontext()
        with limit:
            self.server.serve(io.BytesIO(raw), out)
        stream = io.BytesIO(out.getvalue())
        frames = []
        while True:
            body, framing = mcp_server.read_message(stream)
            if body is None:
                return frames
            frames.append((json.loads(body), framing))

    def test_oversized_content_length_is_rejected_safely(self) -> None:
        header = b"Content-Length: " + str(mcp_server.MAX_FRAME_BYTES + 1).encode() + b"\r\n\r\n"
        frames = self.run_stream(header + b"x" * 100)
        self.assertEqual(frames[0][0]["error"]["code"], -32600)
        self.assertEqual(frames[0][1], "lsp")

    def test_negative_and_non_numeric_content_length(self) -> None:
        for value in (b"-5", b"+7", b"1e3", b"", b"12 34"):
            raw = b"Content-Length: " + value + b"\r\n\r\n" + json.dumps(rpc("ping", request_id=3)).encode() + b"\n"
            frames = self.run_stream(raw)
            self.assertEqual(frames[0][0]["error"]["code"], -32600, value)
            self.assertEqual(frames[-1][0].get("id"), 3, value)  # the loop kept serving

    def test_truncated_body_is_rejected_even_if_prefix_is_valid_json(self) -> None:
        body = json.dumps(rpc("ping", request_id=1)).encode()
        raw = b"Content-Length: " + str(len(body) + 50).encode() + b"\r\n\r\n" + body
        frames = self.run_stream(raw)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][0]["error"]["code"], -32700)
        self.assertNotIn("result", frames[0][0])

    def test_exact_length_frames_are_accepted_back_to_back(self) -> None:
        body = json.dumps(rpc("ping", request_id=1)).encode()
        frames = self.run_stream(lsp_frame(body) + lsp_frame(json.dumps(rpc("ping", request_id=2)).encode()))
        self.assertEqual([f[0]["id"] for f in frames], [1, 2])

    def test_oversized_ndjson_line_is_rejected(self) -> None:
        raw = b"x" * 500 + b"\n" + json.dumps(rpc("ping", request_id=8)).encode() + b"\n"
        frames = self.run_stream(raw, max_frame=120)
        self.assertEqual(frames[0][0]["error"]["code"], -32600)
        self.assertEqual(frames[-1][0]["id"], 8)

    def test_non_standard_json_constants_are_parse_errors(self) -> None:
        for constant in (b"NaN", b"Infinity", b"-Infinity"):
            raw = (
                b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":' + constant + b"}}\n"
                + json.dumps(rpc("ping", request_id=2)).encode() + b"\n"
            )
            frames = self.run_stream(raw)
            self.assertEqual(frames[0][0]["error"]["code"], -32700, constant)
            self.assertEqual(frames[1][0]["id"], 2, constant)

    def test_deeply_nested_json_is_a_parse_error_and_loop_survives(self) -> None:
        deep = b"[" * 200000 + b"]" * 200000
        ping = json.dumps(rpc("ping", request_id=5)).encode()
        for framing in ("ndjson", "lsp"):
            raw = (deep + b"\n" + ping + b"\n") if framing == "ndjson" else lsp_frame(deep) + lsp_frame(ping)
            frames = self.run_stream(raw)
            self.assertEqual(frames[0][0]["error"]["code"], -32700, framing)
            self.assertEqual(frames[1][0]["id"], 5, framing)

    def test_invalid_utf8_is_a_parse_error(self) -> None:
        frames = self.run_stream(b'{"jsonrpc":"2.0","id":1,"method":"\xff\xfe"}\n')
        self.assertEqual(frames[0][0]["error"]["code"], -32700)

    def test_unpaired_surrogates_never_break_response_encoding(self) -> None:
        lone = chr(0xD800)
        plan = resolve_delegation("research", harness="claude")
        result = DelegationRunResult(
            plan=plan, command=("echo",), dry_run=False, exit_code=0,
            summary=f"bad {lone} summary", output_path=None, full_chars=10, summary_chars=10,
            est_tokens_saved=0, duration_ms=1,
        )
        escape = b"\\" + b"ud800"  # JSON text escape for an unpaired surrogate
        call = (
            b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"pitloop_delegate",'
            b'"arguments":{"task_class":"research","prompt":"bad ' + escape + b' text","record":false}}}'
        )
        unknown = b'{"jsonrpc":"2.0","id":2,"method":"no/such' + escape + b'"}'
        ping = json.dumps(rpc("ping", request_id=3)).encode()
        for framing in ("ndjson", "lsp"):
            wrap = (lambda b: b + b"\n") if framing == "ndjson" else lsp_frame
            with mock.patch.object(mcp_server, "run_delegation", return_value=result):
                frames = self.run_stream(wrap(call) + wrap(unknown) + wrap(ping))
            self.assertEqual([f[0]["id"] for f in frames], [1, 2, 3], framing)
            self.assertTrue(all(f[1] == framing for f in frames))
            text = frames[0][0]["result"]["content"][0]["text"]
            self.assertEqual(json.loads(text)["summary"], f"bad {lone} summary")
            self.assertEqual(frames[2][0]["result"], {})

    def test_child_cannot_steal_stdin_or_write_to_protocol_stdout(self) -> None:
        repo = self.make_repo()
        child = self.tmp / "child.py"
        child.write_text(
            "import os, sys\nsys.stdin.read()\nos.write(1, b'junk-from-child\\n')\n", encoding="utf-8"
        )
        task = self.dispatch_task(repo, acceptance_cmd=f"{sys.executable} {child}")["task"]
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        env = dict(os.environ)
        env.update(
            PYTHONPATH=str(SRC_DIR), OCX_DB_PATH=str(self.db), OCX_STATE_PATH=str(self.state),
            OCX_CONFIG_PATH=str(self.tmp / "missing-config.json"), HOME=str(self.tmp),
        )
        proc = subprocess.Popen(
            [sys.executable, "-m", "ocx.mcp_server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env,
        )
        lines: queue.Queue = queue.Queue()
        threading.Thread(
            target=lambda: [lines.put(l) for l in iter(proc.stdout.readline, b"")], daemon=True
        ).start()
        try:
            proc.stdin.write(json.dumps(tool_call("pitloop_gate", {"task_id": "task-one"}, 1)).encode() + b"\n")
            proc.stdin.flush()
            time.sleep(1.5)  # the acceptance child is now blocked reading stdin (if it could)
            proc.stdin.write(json.dumps(rpc("ping", request_id=2)).encode() + b"\n")
            proc.stdin.flush()
            replies: dict[int, dict] = {}
            deadline = time.time() + 45
            while len(replies) < 2 and time.time() < deadline:
                try:
                    raw = lines.get(timeout=1)
                except queue.Empty:
                    continue
                message = json.loads(raw)  # every stdout line must be JSON-RPC
                self.assertEqual(message["jsonrpc"], "2.0")
                replies[message["id"]] = message
            self.assertEqual(sorted(replies), [1, 2], "gate and the follow-up ping must both be answered")
            gate = json.loads(replies[1]["result"]["content"][0]["text"])
            self.assertFalse(replies[1]["result"]["isError"], gate)
            self.assertTrue(gate["stage1"]["passed"], gate)
            self.assertEqual(replies[2]["result"], {})
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            proc.stderr.close()
        self.assertTrue(all(json.loads(l)["jsonrpc"] == "2.0" for l in list(lines.queue)))


class DelegateRecordFailureTests(McpTestCase):
    def test_record_failure_is_an_error_but_keeps_the_worker_output(self) -> None:
        plan = resolve_delegation("research", harness="claude")
        result = DelegationRunResult(
            plan=plan, command=("echo",), dry_run=False, exit_code=0, summary="kept summary",
            output_path=str(self.tmp / "artifact.md"), full_chars=4000, summary_chars=200,
            est_tokens_saved=950, duration_ms=3,
        )
        with mock.patch.object(mcp_server, "run_delegation", return_value=result), mock.patch.object(
            mcp_server.TaskStateMachine, "record_delegation_event",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            payload, is_error = self.call("pitloop_delegate", {"task_class": "research", "prompt": "x"})
        self.assertTrue(is_error)
        self.assertEqual(payload["failed_step"], "record_delegation_event")
        self.assertIn("database is locked", payload["error"])
        self.assertIn("recording the delegation_events row failed", payload["error"])
        self.assertEqual(payload["summary"], "kept summary")
        self.assertEqual(payload["output_path"], str(self.tmp / "artifact.md"))
        self.assertNotIn("delegation_id", payload)


class DispatchBlockerTests(McpTestCase):
    def db_state(self) -> dict:
        return {
            "tasks": self.rows("SELECT * FROM tasks ORDER BY project, task_id"),
            "events": self.rows("SELECT * FROM task_events ORDER BY event_id"),
            "routing": self.rows("SELECT * FROM task_routing ORDER BY project, task_id"),
            "goals": self.rows("SELECT * FROM task_goals ORDER BY project, task_id"),
            "verifications": self.rows(
                "SELECT verification_id, task_id, superseded FROM verifications ORDER BY verification_id"),
        }

    def archive_with_history(self, repo: Path, executor: str = "claude") -> None:
        task = self.dispatch_task(repo, executor=executor)["task"]
        worktree = Path(task["worktree"])
        self.commit_change(worktree, "src/helper.py")
        payload, _ = self.call("pitloop_gate", {"task_id": "task-one"})
        self.assertTrue(payload["stage1"]["passed"], payload)
        with self.server._machine() as machine:
            machine.create_goal(goal_id="goal-1", title="Ship it", project="demo-repo")
            machine.link_task_to_goal("goal-1", "demo-repo", "task-one")
            machine.transition_task("demo-repo", "task-one", "archived", source="test", reason="done")
        remove_worktree(repo, worktree, branch="pitloop/task-one", base_ref="HEAD",
                        force=True, delete_branch=True)

    def test_dry_run_with_auto_executor_never_creates_the_db(self) -> None:
        repo = self.make_repo()
        payload, is_error = self.call(
            "pitloop_dispatch", {"task_id": "dry-auto", "repo": str(repo), "goal": "Add a helper", "dry_run": True}
        )
        self.assertFalse(is_error, payload)
        self.assertTrue(payload["dry_run"])
        self.assertIn(payload["route"]["executor"], ("claude", "codex", "agy"))
        self.assertFalse(self.db.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(Path(payload["worktree"]).exists())

    def test_dry_run_with_auto_executor_leaves_an_existing_db_untouched(self) -> None:
        repo = self.make_repo()
        self.dispatch_task(repo)
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        state_before = self.state.read_bytes()
        payload, is_error = self.call(
            "pitloop_dispatch", {"task_id": "dry-auto", "repo": str(repo), "goal": "Add a helper", "dry_run": True}
        )
        self.assertFalse(is_error, payload)
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)
        self.assertEqual(self.state.read_bytes(), state_before)

    def test_explicit_executor_records_a_routing_row_and_reuse_replaces_it(self) -> None:
        repo = self.make_repo()
        first = self.dispatch_task(repo, executor="claude")
        routing = self.rows("SELECT task_id, routing_reason FROM task_routing")
        self.assertEqual(len(routing), 1)
        self.assertIn("explicit executor claude", routing[0][1])
        self.assertIn("explicit executor claude", first["task"]["routing_reason"])
        # Archive the task, free the id, then reuse it with a different explicit executor.
        with self.server._machine() as machine:
            machine.transition_task("demo-repo", "task-one", "archived", source="test", reason="done")
        remove_worktree(repo, Path(first["task"]["worktree"]), branch="pitloop/task-one",
                        base_ref="HEAD", force=True, delete_branch=True)
        second = self.dispatch_task(repo, executor="codex")
        routing = self.rows("SELECT task_id, domain, routing_reason FROM task_routing")
        self.assertEqual(len(routing), 1)
        self.assertIn("explicit executor codex", routing[0][2])
        self.assertNotIn("claude", routing[0][2])
        self.assertIn("explicit executor codex", second["task"]["routing_reason"])

    def test_failed_reuse_restores_archived_task_and_all_its_history(self) -> None:
        repo = self.make_repo()
        self.archive_with_history(repo)
        before = self.db_state()
        self.assertEqual(len(before["tasks"]), 1)
        self.assertEqual(len(before["routing"]), 1)
        self.assertEqual(len(before["goals"]), 1)
        self.assertEqual([row[2] for row in before["verifications"]], [0])
        with mock.patch.object(
            mcp_server.TaskStateMachine, "publish_state", side_effect=RuntimeError("publish failed")
        ):
            payload, is_error = self.call(
                "pitloop_dispatch",
                {"task_id": "task-one", "repo": str(repo), "goal": "reuse", "executor": "codex"},
            )
        self.assertTrue(is_error)
        self.assertIn("publish failed", payload["error"])
        self.assertEqual(self.db_state(), before)
        self.assertEqual(git(repo, "branch", "--list", "pitloop/task-one"), "")

    def test_successful_reuse_supersedes_old_evidence(self) -> None:
        repo = self.make_repo()
        self.archive_with_history(repo)
        self.dispatch_task(repo, executor="codex")
        self.assertEqual([row[2] for row in self.db_state()["verifications"]], [1])

    def test_launch_returns_the_running_task_with_its_pane(self) -> None:
        repo = self.make_repo()

        def fake_run(argv, **kwargs):
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
            with self.server._machine() as machine:
                updated = machine.transition_task(
                    "demo-repo", "task-one", "running", source="run:pool",
                    reason="launched on claude (pool)", herdr_pane_id="p-7", herdr_agent="claude",
                    herdr_state="working", backend="pool",
                )
            body = {"task": updated.to_dict(), "backend": "pool", "pane_id": "p-7", "pid": None, "exit_code": None}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(body) + "\n", stderr="")

        self.server.runner = fake_run
        payload = self.dispatch_task(repo, launch=True)
        self.assertTrue(payload["launched"])
        self.assertEqual(payload["task"]["state"], "running")
        self.assertEqual(payload["task"]["herdr_pane_id"], "p-7")
        self.assertEqual(payload["launch"]["pane_id"], "p-7")

    def test_skill_and_lesson_reach_the_metadata_and_the_prompt_file(self) -> None:
        repo = self.make_repo()
        skill_dir = repo / ".agents" / "skills" / "lint-fixer"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: lint-fixer\ndescription: Fix lint failures in small modules.\n---\nBody.\n",
            encoding="utf-8",
        )
        with self.server._machine() as machine:
            machine.connection.execute(
                "INSERT INTO lessons (repo, category, fingerprint, kind, summary, status, tier, created_at, updated_at) "
                "VALUES ('demo-repo', 'style', 'fp-1', 'repo_rule', 'Keep helpers pure and side-effect free', "
                "'approved', 'pinned', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
            )
            machine.connection.commit()
            lesson_id = machine.connection.execute("SELECT lesson_id FROM lessons").fetchone()[0]
        payload = self.dispatch_task(repo, goal="Use lint-fixer to clean the helper module")
        self.assertEqual(payload["skills"], ["lint-fixer"])
        self.assertEqual(payload["lessons"], [str(lesson_id)])
        prompt = Path(payload["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("Skill: \x60lint-fixer\x60", prompt)
        self.assertIn("Lesson [repo_rule]: Keep helpers pure and side-effect free", prompt)
        self.assertEqual(prompt.count("## Pitloop Context (auto)"), 1)


class SelfLearningMcpTests(McpTestCase):
    def seed_lesson(self) -> int:
        with self.server._machine() as machine:
            cur = machine.connection.execute(
                "INSERT INTO lessons (repo, category, fingerprint, kind, summary, status, tier, created_at, updated_at) "
                "VALUES ('demo-repo', 'auth', 'closed-loop', 'check', 'Validate credentials', "
                "'approved', 'pinned', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
            )
            machine.connection.commit()
            return cur.lastrowid

    def gate_approval(self, *, parallel=False):
        self.server.critic_runner = mock.Mock(return_value=subprocess.CompletedProcess(
            [], 0, stdout=critic_json(["src/helper.py"]), stderr=""))
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True, "parallel_review": parallel})
        self.assertFalse(is_error, payload)
        self.assertIn("verdict", payload["stage2"], payload)
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        return payload

    def test_dispatch_and_gate_record_non_recurrence(self):
        repo = self.make_repo()
        lid = self.seed_lesson()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}):
            task = self.dispatch_task(repo)
            self.assertEqual(task["lessons"], [str(lid)])
            self.assertEqual(self.rows("SELECT lesson_id, attributed_at FROM task_lessons"), [(lid, None)])
            self.assertIsNotNone(self.rows("SELECT last_triggered_at FROM lessons")[0][0])
            self.commit_change(Path(task["task"]["worktree"]), "src/helper.py")
            self.assertTrue(self.gate_approval()["passed"])
        self.assertEqual(self.rows("SELECT non_recurrence_count, catch_count FROM lessons"), [(1, 0)])
        self.assertEqual(self.rows("SELECT outcome FROM task_lessons"), [("non_recurrence",)])

    def archive_dispatch(self, repo, task):
        with self.server._machine() as machine:
            machine.transition_task("demo-repo", "task-one", "archived", source="test", reason="done")
        remove_worktree(repo, Path(task["task"]["worktree"]), branch="pitloop/task-one",
                        base_ref="HEAD", force=True, delete_branch=True)

    def test_reused_dispatch_records_non_recurrence_once_per_attempt(self):
        repo = self.make_repo()
        lid = self.seed_lesson()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}):
            for expected in (1, 2):
                task = self.dispatch_task(repo)
                self.commit_change(Path(task["task"]["worktree"]), "src/helper.py")
                self.assertTrue(self.gate_approval()["passed"])
                self.assertEqual(self.rows("SELECT non_recurrence_count FROM lessons WHERE lesson_id = ?", (lid,)), [(expected,)])
                self.archive_dispatch(repo, task)

    def test_reused_dispatch_without_lesson_has_no_stale_credit(self):
        repo = self.make_repo()
        self.seed_lesson()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}):
            task = self.dispatch_task(repo)
            self.assertTrue(task["lessons"])
            self.archive_dispatch(repo, task)
            with mock.patch.object(mcp_server, "match_lessons", return_value=[]):
                task = self.dispatch_task(repo)
            self.commit_change(Path(task["task"]["worktree"]), "src/helper.py")
            self.assertTrue(self.gate_approval()["passed"])
        self.assertEqual(self.rows("SELECT * FROM task_lessons WHERE superseded=0"), [])
        self.assertEqual(self.rows("SELECT superseded FROM task_lessons"), [(1,)])
        self.assertEqual(self.rows("SELECT catch_count FROM lessons"), [(0,)])

    def test_failed_dispatch_publish_clears_injections(self):
        repo = self.make_repo()
        self.seed_lesson()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}), \
                mock.patch.object(mcp_server, "record_task_lessons", wraps=mcp_server.record_task_lessons) as record, \
                mock.patch.object(mcp_server.TaskStateMachine, "publish_state", side_effect=RuntimeError("publish failed")):
            payload, is_error = self.call("pitloop_dispatch", {
                "task_id": "task-one", "repo": str(repo), "goal": "retry task", "executor": "claude",
            })
        self.assertTrue(is_error, payload)
        record.assert_called_once()
        self.assertEqual(self.rows("SELECT * FROM task_lessons WHERE superseded=0"), [])
        self.assertEqual(self.rows("SELECT superseded FROM task_lessons"), [(1,)])
        self.assertEqual(self.rows("SELECT * FROM tasks"), [])

    def test_stage1_failure_after_critic_approval_never_credits_catches(self):
        repo = self.make_repo()
        self.seed_lesson()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}):
            task = self.dispatch_task(repo, acceptance_cmd=f'{sys.executable} -c "raise SystemExit(1)"')
            self.commit_change(Path(task["task"]["worktree"]), "src/helper.py")
            payload = self.gate_approval(parallel=True)
        self.assertTrue(payload["parallel_review"])
        self.assertEqual(payload["state"], "failed")
        self.assertFalse(payload["passed"])
        self.assertEqual(self.rows("SELECT catch_count FROM lessons"), [(0,)])
        self.assertEqual(self.rows("SELECT attributed_at FROM task_lessons"), [(None,)])

    def test_head_drift_after_critic_approval_never_credits_catches(self):
        repo = self.make_repo()
        self.seed_lesson()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}):
            task = self.dispatch_task(repo)
            worktree = Path(task["task"]["worktree"])
            self.commit_change(worktree, "src/helper.py")

            def critic_then_advance(task, **kwargs):
                self.commit_change(worktree, "src/late.py", "LATE = 1\n")
                return self.critic_report(task, kwargs)

            with mock.patch.object(mcp_server, "run_critic_review", side_effect=critic_then_advance):
                payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertEqual(payload["state"], "needs_you")
        self.assertFalse(payload["passed"])
        self.assertEqual(self.rows("SELECT catch_count FROM lessons"), [(0,)])
        self.assertEqual(self.rows("SELECT attributed_at FROM task_lessons"), [(None,)])

    def test_gate_mines_blockers_and_later_approval_keeps_recurrence(self):
        repo = self.make_repo()
        lid = self.seed_lesson()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}):
            task = self.dispatch_task(repo)
            worktree = Path(task["task"]["worktree"])
            self.commit_change(worktree, "src/helper.py")
            blocker = {
                "category": "secrets", "file_path": "src/helper.py", "line_number": 1,
                "title": "Validate credentials before authorizing the request",
                "detail": "Reject invalid credentials", "suggested_fix": "Validate first",
            }
            prior = CriticReport(
                "demo-repo", "prior", 1, "codex", "test-model", "a" * 40, "b" * 40,
                "changes_requested", (CriticFinding(severity="blocker", **blocker),), (),
                "checked", 0.1, "2026-12-01T00:00:00Z",
            )
            with self.server._machine() as machine:
                save_critic_review(machine.connection, prior)
                machine.connection.commit()
            response = json.loads(critic_json(["src/helper.py"], verdict="changes_requested"))
            response["blockers"] = [blocker]
            self.server.critic_runner = mock.Mock(return_value=subprocess.CompletedProcess(
                [], 0, stdout=json.dumps(response), stderr=""))
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
            self.assertFalse(is_error, payload)
            self.assertEqual(payload["stage2"]["verdict"], "changes_requested")
            self.assertTrue(self.rows("SELECT lesson_id FROM lessons WHERE status = 'proposed'"))
            self.assertEqual(self.rows("SELECT attributed_at FROM task_lessons"), [(None,)])
            self.assertTrue(self.gate_approval()["passed"])
        self.assertEqual(self.rows("SELECT catch_count FROM lessons WHERE lesson_id = ?", (lid,)), [(0,)])
        self.assertEqual(self.rows("SELECT outcome FROM task_lessons"), [("recurred",)])

    def test_disabled_middleware_neither_records_nor_attributes(self):
        repo = self.make_repo()
        self.seed_lesson()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "0"}):
            task = self.dispatch_task(repo)
            self.assertEqual(self.rows("SELECT * FROM task_lessons"), [])
        from ocx.lessons import record_task_lessons
        with self.server._machine() as machine:
            record_task_lessons(machine.connection, project="demo-repo", task_id="task-one", lesson_ids=[1])
        self.commit_change(Path(task["task"]["worktree"]), "src/helper.py")
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "0"}):
            self.assertTrue(self.gate_approval()["passed"])
        self.assertEqual(self.rows("SELECT catch_count FROM lessons"), [(0,)])
        self.assertEqual(self.rows("SELECT attributed_at FROM task_lessons"), [(None,)])

    def test_record_and_attribution_errors_fail_open(self):
        repo = self.make_repo()
        self.seed_lesson()
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}), \
                mock.patch.object(mcp_server, "record_task_lessons", side_effect=sqlite3.OperationalError("readonly")):
            task = self.dispatch_task(repo)
        self.assertTrue(task["lessons"])
        self.assertTrue(any("lesson-record failed" in warning for warning in task["warnings"]))
        self.commit_change(Path(task["task"]["worktree"]), "src/helper.py")
        with mock.patch.dict(os.environ, {"PITLOOP_AUTO_MW": "1"}), \
                mock.patch("ocx.lessons.attribute_task_lesson_catches", side_effect=sqlite3.OperationalError("locked")):
            self.assertTrue(self.gate_approval()["passed"])


class GateBlockerTests(McpTestCase):
    def prepared(self, **extra: object) -> tuple[Path, dict]:
        repo = self.make_repo()
        task = self.dispatch_task(repo, **extra)["task"]
        self.commit_change(Path(task["worktree"]), "src/helper.py")
        return repo, task

    # ---- blocker 1: HEAD drift

    def test_head_advancing_between_stage1_and_stage2_blocks_review(self) -> None:
        _repo, task = self.prepared()
        worktree = Path(task["worktree"])
        real = mcp_server.run_verification

        def verify_then_advance(t, **kwargs):
            report = real(t, **kwargs)
            self.commit_change(worktree, "src/late.py", "LATE = 1\n")
            return report

        self.server.critic_runner = mock.Mock()
        with mock.patch.object(mcp_server, "run_verification", side_effect=verify_then_advance):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertTrue(is_error)
        self.assertIn("HEAD moved", payload["error"])
        self.assertEqual(payload["head_drift"]["verified_head"], payload["stage1"]["head_sha"])
        self.assertNotEqual(payload["head_drift"]["current_head"], payload["head_drift"]["verified_head"])
        self.server.critic_runner.assert_not_called()
        self.assertNotEqual(payload["state"], "ready_to_merge")
        self.assertEqual(self.rows("SELECT * FROM critic_reviews"), [])

    def test_head_advancing_during_review_never_reaches_ready_to_merge(self) -> None:
        _repo, task = self.prepared()
        worktree = Path(task["worktree"])

        def critic_then_advance(t, **kwargs):
            self.assertEqual(kwargs["head_sha"], git(worktree, "rev-parse", "HEAD"))
            self.commit_change(worktree, "src/late.py", "LATE = 1\n")
            return self.critic_report(t, kwargs)

        with mock.patch.object(mcp_server, "run_critic_review", side_effect=critic_then_advance):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["state"], "needs_you")
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertIn("head_drift", payload["stage2"])
        self.assertEqual(len(self.rows("SELECT * FROM critic_reviews")), 1)

    def test_tier1_head_advancing_after_stage1_is_not_marked_ready(self) -> None:
        _repo, task = self.prepared(tier=1)
        worktree = Path(task["worktree"])
        real = mcp_server.run_verification

        def verify_then_advance(t, **kwargs):
            report = real(t, **kwargs)
            self.commit_change(worktree, "src/late.py", "LATE = 1\n")
            return report

        with mock.patch.object(mcp_server, "run_verification", side_effect=verify_then_advance):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one"})
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["state"], "needs_you")
        self.assertFalse(payload["passed"])
        self.assertIn("head_drift", payload)

    def test_review_uses_the_verified_commit_range(self) -> None:
        self.prepared()
        seen = {}

        def capture(t, **kwargs):
            seen.update(kwargs)
            return self.critic_report(t, kwargs)

        with mock.patch.object(mcp_server, "run_critic_review", side_effect=capture):
            payload, _ = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertEqual(seen["head_sha"], payload["stage1"]["head_sha"])
        self.assertEqual(seen["base_sha"], payload["stage1"]["base_sha"])

    # ---- blocker 2: critic policy runs for real

    def test_same_family_reviewer_is_refused_by_the_real_policy(self) -> None:
        self.prepared(executor="claude")
        runner = mock.Mock()
        self.server.critic_runner = runner
        payload, is_error = self.call(
            "pitloop_gate", {"task_id": "task-one", "run_review": True, "reviewer": "claude"}
        )
        self.assertFalse(is_error, payload)
        runner.assert_not_called()
        self.assertEqual(payload["stage2"]["verdict"], "error")
        self.assertIn("same-vendor critic refused", payload["stage2"]["summary"])
        self.assertEqual(payload["state"], "needs_you")
        self.assertFalse(payload["passed"])
        self.assertEqual(self.rows("SELECT verdict FROM critic_reviews"), [("error",)])

    def test_incomplete_file_coverage_is_an_error_verdict(self) -> None:
        self.prepared(executor="claude")
        self.server.critic_runner = mock.Mock(
            return_value=subprocess.CompletedProcess([], 0, stdout=critic_json(["README.md"]), stderr=""))
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        self.assertEqual(payload["stage2"]["verdict"], "error")
        self.assertIn("Incomplete review coverage", payload["stage2"]["summary"])
        self.assertIn("src/helper.py", payload["stage2"]["summary"])
        self.assertEqual(payload["state"], "needs_you")
        self.assertFalse(payload["passed"])

    def test_opposite_family_with_full_coverage_is_approved(self) -> None:
        self.prepared(executor="claude")
        runner = mock.Mock(
            return_value=subprocess.CompletedProcess([], 0, stdout=critic_json(["src/helper.py"]), stderr=""))
        self.server.critic_runner = runner
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        runner.assert_called_once()
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertNotEqual(payload["stage2"]["reviewer"], "claude")
        self.assertEqual(payload["state"], "ready_to_merge")
        self.assertTrue(payload["passed"])

    # ---- blocker 5: concurrent rounds

    def test_concurrent_reviews_cannot_run_or_persist_the_same_round(self) -> None:
        self.prepared()
        entered, release = threading.Event(), threading.Event()
        calls = []

        def slow_critic(t, **kwargs):
            calls.append(kwargs["round_num"])
            entered.set()
            self.assertTrue(release.wait(30))
            return self.critic_report(t, kwargs)

        first: dict = {}
        with mock.patch.object(mcp_server, "run_critic_review", side_effect=slow_critic):
            worker = threading.Thread(target=lambda: first.update(
                reply=self.server.handle_message(tool_call("pitloop_gate", {"task_id": "task-one", "run_review": True}))))
            worker.start()
            try:
                self.assertTrue(entered.wait(30))
                payload, is_error = self.call(
                    "pitloop_gate", {"task_id": "task-one", "run_review": True}, server=self.new_server())
                self.assertTrue(is_error)
                self.assertIn("already in progress", payload["error"])
            finally:
                release.set()
                worker.join(30)
        self.assertEqual(calls, [1])
        self.assertFalse(first["reply"]["result"]["isError"])
        self.assertEqual(self.rows("SELECT round_num FROM critic_reviews"), [(1,)])
        self.assertEqual(self.rows("SELECT * FROM mcp_review_locks"), [])

    def test_stale_review_lock_expires_and_fresh_one_blocks(self) -> None:
        self.prepared()
        with self.server._machine() as machine:
            machine.connection.execute(mcp_server._REVIEW_LOCK_DDL)
            machine.connection.execute(
                "INSERT INTO mcp_review_locks VALUES ('demo-repo', 'task-one', 'ghost', ?)", (time.time(),))
            machine.connection.commit()
        runner = mock.Mock()
        self.server.critic_runner = runner
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertTrue(is_error)
        self.assertIn("already in progress", payload["error"])
        runner.assert_not_called()
        with self.server._machine() as machine:
            machine.connection.execute("UPDATE mcp_review_locks SET claimed_at = 1.0")
            machine.connection.commit()
        with mock.patch.object(mcp_server, "run_critic_review", side_effect=lambda t, **k: self.critic_report(t, k)):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        self.assertEqual(self.rows("SELECT * FROM mcp_review_locks"), [])

    # ---- blocker 6: no stuck "reviewing"

    def test_over_cap_retry_is_rejected_before_entering_reviewing(self) -> None:
        self.prepared()
        cap = default_max_rounds_for_tier(2)
        with self.server._machine() as machine:
            task = machine.find_task("task-one")
            for n in range(1, cap + 1):
                save_critic_review(machine.connection, CriticReport(
                    project=task.project, task_id=task.task_id, round_num=n, reviewer="codex",
                    model="m", base_sha="a" * 40, head_sha="b" * 40, verdict="changes_requested",
                    blockers=(), notes=(), summary="again", duration_sec=0.1,
                    created_at="2026-01-01T00:00:00Z"))
            machine.connection.commit()
        runner = mock.Mock()
        self.server.critic_runner = runner
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertTrue(is_error)
        self.assertIn("cap", payload["error"])
        runner.assert_not_called()
        self.assertEqual(payload["state"], "verifying")
        self.assertEqual(self.rows("SELECT state FROM tasks"), [("verifying",)])

    def test_invalid_reviewer_is_rejected_before_entering_reviewing(self) -> None:
        self.prepared()
        runner = mock.Mock()
        self.server.critic_runner = runner
        payload, is_error = self.call(
            "pitloop_gate", {"task_id": "task-one", "run_review": True, "reviewer": "no-such-harness"})
        self.assertTrue(is_error)
        self.assertIn("no-such-harness", payload["error"])
        runner.assert_not_called()
        self.assertEqual(self.rows("SELECT state FROM tasks"), [("verifying",)])

    def test_critic_startup_failure_leaves_an_actionable_state(self) -> None:
        self.prepared()
        with mock.patch.object(mcp_server, "run_critic_review", side_effect=CriticError("critic binary missing")):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertTrue(is_error)
        self.assertIn("critic binary missing", payload["error"])
        self.assertEqual(payload["state"], "needs_you")
        self.assertEqual(self.rows("SELECT state FROM tasks"), [("needs_you",)])
        self.assertEqual(self.rows("SELECT * FROM mcp_review_locks"), [])

    # ---- blocker 19: allow_dirty

    def test_dirty_worktree_fails_clean_check_without_allow_dirty(self) -> None:
        _repo, task = self.prepared()
        (Path(task["worktree"]) / "src" / "scratch.py").write_text("x = 1\n", encoding="utf-8")
        payload, _ = self.call("pitloop_gate", {"task_id": "task-one"})
        checks = {c["name"]: c["passed"] for c in payload["stage1"]["checks"]}
        self.assertFalse(checks["clean_worktree"])
        self.assertFalse(payload["stage1"]["passed"])

    def test_allow_dirty_passes_the_clean_worktree_check_and_persists(self) -> None:
        _repo, task = self.prepared()
        (Path(task["worktree"]) / "src" / "scratch.py").write_text("x = 1\n", encoding="utf-8")
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "allow_dirty": True})
        self.assertFalse(is_error, payload)
        checks = {c["name"]: c["passed"] for c in payload["stage1"]["checks"]}
        self.assertTrue(checks["clean_worktree"], payload)
        self.assertTrue(payload["stage1"]["passed"], payload)
        self.assertEqual(self.rows("SELECT task_id, passed FROM verifications"), [("task-one", 1)])

    # ---- blocker 20: Tier 1

    def test_tier1_default_gate_advances_without_the_critic(self) -> None:
        self.prepared(tier=1)
        runner = mock.Mock()
        self.server.critic_runner = runner
        with mock.patch.object(mcp_server, "run_critic_review") as critic:
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one"})
        self.assertFalse(is_error, payload)
        critic.assert_not_called()
        runner.assert_not_called()
        self.assertEqual(payload["state"], "ready_to_merge")
        self.assertTrue(payload["passed"])
        self.assertIsNone(payload["stage2"])
        self.assertEqual(self.rows("SELECT * FROM critic_reviews"), [])
        self.assertEqual(self.rows("SELECT passed FROM verifications"), [(1,)])

    def test_tier1_explicit_review_runs_and_persists_the_critic(self) -> None:
        self.prepared(tier=1, executor="claude")
        runner = mock.Mock(
            return_value=subprocess.CompletedProcess([], 0, stdout=critic_json(["src/helper.py"]), stderr=""))
        self.server.critic_runner = runner
        payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)
        runner.assert_called_once()
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertEqual(payload["state"], "ready_to_merge")
        self.assertEqual(self.rows("SELECT task_id, round_num, verdict FROM critic_reviews"),
                         [("task-one", 1, "approve")])


class StatusBlockerTests(McpTestCase):
    def test_pool_reservations_come_from_every_project(self) -> None:
        repo_a = self.make_repo("demo-repo")
        repo_b = self.make_repo("other-repo")
        self.dispatch_task(repo_a, task_id="task-a")
        self.dispatch_task(repo_b, task_id="task-b")
        with self.server._machine() as machine:
            machine.transition_task("other-repo", "task-b", "running", source="test",
                                    reason="busy", herdr_pane_id="p2")
        with mock.patch.object(mcp_server, "inspect_executor_pool", return_value=[]) as pool:
            payload, is_error = self.call("pitloop_status", {"project": "demo-repo"})
        self.assertFalse(is_error, payload)
        self.assertEqual([t["task_id"] for t in payload["tasks"]], ["task-a"])
        self.assertEqual(pool.call_args.kwargs["reserved_panes"], {"p2"})

    def test_missing_herdr_binary_is_unavailable(self) -> None:
        def no_herdr(argv, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", "herdr")

        self.server.pool_runner = no_herdr
        payload, is_error = self.call("pitloop_status", {})
        self.assertFalse(is_error, payload)
        self.assertFalse(payload["pool"]["available"])
        self.assertIn("herdr", payload["pool"]["error"])

    def test_healthy_empty_pool_is_available_with_zero_slots(self) -> None:
        seen = []

        def healthy(argv, **kwargs):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="name status\n", stderr="")

        self.server.pool_runner = healthy
        payload, is_error = self.call("pitloop_status", {})
        self.assertFalse(is_error, payload)
        self.assertEqual(seen[0][:3], ["herdr", "session", "list"])
        self.assertEqual(payload["pool"], {"available": True, "total": 0, "free": 0, "slots": []})

    def test_herdr_with_a_free_pane_reports_it(self) -> None:
        def herdr(argv, **kwargs):
            if argv[:3] == ["herdr", "session", "list"]:
                out = "name status\nmain running\n"
            elif argv[-2:] == ["tab", "list"]:
                out = json.dumps({"result": {"tabs": [{"tab_id": "t1", "label": "executor-sessions"}]}})
            elif argv[-2:] == ["pane", "list"]:
                out = json.dumps({"result": {"panes": [{"tab_id": "t1", "pane_id": "p1"}]}})
            else:
                out = "user@host %\n"
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

        self.server.pool_runner = herdr
        with mock.patch.dict(os.environ, {"PITLOOP_POOL_TAB": "executor-sessions"}):
            payload, _ = self.call("pitloop_status", {})
        self.assertTrue(payload["pool"]["available"])
        self.assertEqual((payload["pool"]["total"], payload["pool"]["free"]), (1, 1))


# --------------------------------------------------------------------------- round 2 blockers

class Round2GateLockTests(McpTestCase):
    prepared = GateBlockerTests.prepared

    def test_verify_only_gate_cannot_mutate_a_task_during_an_active_review(self) -> None:
        self.prepared()
        entered, release = threading.Event(), threading.Event()

        def slow_critic(t, **kwargs):
            entered.set()
            self.assertTrue(release.wait(30))
            return self.critic_report(t, kwargs)

        first: dict = {}
        with mock.patch.object(mcp_server, "run_critic_review", side_effect=slow_critic):
            worker = threading.Thread(target=lambda: first.update(
                reply=self.server.handle_message(tool_call("pitloop_gate", {"task_id": "task-one", "run_review": True}))))
            worker.start()
            try:
                self.assertTrue(entered.wait(30))
                before = self.rows("SELECT state, updated_at FROM tasks")
                payload, is_error = self.call("pitloop_gate", {"task_id": "task-one"}, server=self.new_server())
                self.assertTrue(is_error)
                self.assertIn("already in progress", payload["error"])
                self.assertEqual(self.rows("SELECT state, updated_at FROM tasks"), before)
                self.assertEqual(before[0][0], "reviewing")
                self.assertEqual(self.rows("SELECT * FROM verifications WHERE passed = 1").__len__(), 1)
            finally:
                release.set()
                worker.join(30)
        self.assertFalse(first["reply"]["result"]["isError"])
        self.assertEqual(self.rows("SELECT * FROM mcp_review_locks"), [])

    def test_review_is_blocked_while_a_verify_only_gate_holds_the_lock(self) -> None:
        self.prepared()
        entered, release = threading.Event(), threading.Event()
        real = mcp_server.run_verification

        def slow_verify(t, **kwargs):
            entered.set()
            self.assertTrue(release.wait(30))
            return real(t, **kwargs)

        first: dict = {}
        with mock.patch.object(mcp_server, "run_verification", side_effect=slow_verify):
            worker = threading.Thread(target=lambda: first.update(
                reply=self.server.handle_message(tool_call("pitloop_gate", {"task_id": "task-one"}))))
            worker.start()
            try:
                self.assertTrue(entered.wait(30))
                runner = mock.Mock()
                other = self.new_server()
                other.critic_runner = runner
                payload, is_error = self.call(
                    "pitloop_gate", {"task_id": "task-one", "run_review": True}, server=other)
                self.assertTrue(is_error)
                self.assertIn("already in progress", payload["error"])
                runner.assert_not_called()
            finally:
                release.set()
                worker.join(30)
        self.assertFalse(first["reply"]["result"]["isError"])

    # ---- blocker 3: failed review insert

    def test_failed_review_insert_rolls_back_and_reaches_needs_you(self) -> None:
        self.prepared()

        def broken_save(conn, report, **_kwargs):
            conn.execute("BEGIN IMMEDIATE")  # leaves a transaction open, as a failed write can
            raise sqlite3.OperationalError("disk I/O error")

        with mock.patch.object(mcp_server, "run_critic_review", side_effect=lambda t, **k: self.critic_report(t, k)), \
                mock.patch.object(mcp_server, "save_critic_review", side_effect=broken_save):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertTrue(is_error)
        self.assertIn("disk I/O error", payload["error"])
        self.assertEqual(payload["state"], "needs_you")
        self.assertEqual(self.rows("SELECT state FROM tasks"), [("needs_you",)])
        self.assertEqual(self.rows("SELECT * FROM critic_reviews"), [])
        self.assertEqual(self.rows("SELECT * FROM mcp_review_locks"), [])

    def test_real_sqlite_insert_failure_reaches_needs_you_and_releases_the_lock(self) -> None:
        self.prepared()

        def poisoned(t, **kwargs):
            report = self.critic_report(t, kwargs)
            return CriticReport(**{**report.__dict__, "summary": "bad " + chr(0xD800)})

        with mock.patch.object(mcp_server, "run_critic_review", side_effect=poisoned):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertTrue(is_error)
        self.assertEqual(payload["state"], "needs_you")
        self.assertEqual(self.rows("SELECT state FROM tasks"), [("needs_you",)])
        self.assertEqual(self.rows("SELECT * FROM mcp_review_locks"), [])
        # the task is actionable again: a later gate is not wedged by a stuck "reviewing"
        with mock.patch.object(mcp_server, "run_critic_review", side_effect=lambda t, **k: self.critic_report(t, k)):
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", "run_review": True})
        self.assertFalse(is_error, payload)


class Round2DispatchTests(McpTestCase):
    def sabotage(self, action) -> mock._patch:
        calls = {"n": 0}

        def fail_publish(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                action()
            raise RuntimeError("publish failed")

        return mock.patch.object(mcp_server.TaskStateMachine, "publish_state", side_effect=fail_publish)

    def test_rollback_keeps_unrelated_concurrent_events(self) -> None:
        repo = self.make_repo()
        extra = {}

        def concurrent_event() -> None:
            with self.server._machine() as other:
                other.connection.execute(
                    "INSERT INTO task_events (project, task_id, from_state, to_state, source, reason, created_at) "
                    "VALUES ('demo-repo', 'task-one', NULL, 'queued', 'unrelated', 'kept', '2099-01-01T00:00:00+00:00')")
                other.connection.commit()
                extra["id"] = other.connection.execute("SELECT MAX(event_id) FROM task_events").fetchone()[0]

        with self.sabotage(concurrent_event):
            payload, is_error = self.call(
                "pitloop_dispatch", {"task_id": "task-one", "repo": str(repo), "goal": "g", "executor": "claude"})
        self.assertTrue(is_error)
        self.assertIn("publish failed", payload["error"])
        self.assertEqual(self.rows("SELECT * FROM tasks"), [])
        self.assertEqual(self.rows("SELECT event_id, source FROM task_events"), [(extra["id"], "unrelated")])
        self.assertFalse(default_worktree_path(repo, "task-one").exists())

    def test_same_second_contract_update_prevents_dispatch_rollback(self) -> None:
        repo = self.make_repo()

        def same_second_contract_update() -> None:
            with self.server._machine() as other:
                other.update_task_contract(
                    "demo-repo", "task-one", acceptance_cmd="echo UPDATED_SAME_SECOND",
                )

        with self.sabotage(same_second_contract_update):
            payload, is_error = self.call(
                "pitloop_dispatch", {"task_id": "task-one", "repo": str(repo), "goal": "g", "executor": "claude"})
        self.assertTrue(is_error)
        self.assertIn("modified concurrently", payload["error"])
        rows = self.rows("SELECT acceptance_cmd, state, worktree FROM tasks WHERE project = 'demo-repo' AND task_id = 'task-one'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "echo UPDATED_SAME_SECOND")
        self.assertEqual(rows[0][1], "queued")
        self.assertTrue(Path(rows[0][2]).is_dir())

    def test_rollback_never_clobbers_a_task_another_writer_changed(self) -> None:
        repo = self.make_repo()

        def concurrent_transition() -> None:
            with self.server._machine() as other:
                other.transition_task("demo-repo", "task-one", "running", source="cli",
                                      reason="started elsewhere", publish=False)

        with self.sabotage(concurrent_transition):
            payload, is_error = self.call(
                "pitloop_dispatch", {"task_id": "task-one", "repo": str(repo), "goal": "g", "executor": "claude"})
        self.assertTrue(is_error)
        self.assertIn("modified concurrently", payload["error"])
        self.assertEqual(self.rows("SELECT state FROM tasks"), [("running",)])
        self.assertEqual(len(self.rows("SELECT * FROM task_events")), 2)
        self.assertTrue(default_worktree_path(repo, "task-one").is_dir())

    def test_concurrent_dispatch_of_the_same_task_is_blocked_by_the_task_lock(self) -> None:
        repo = self.make_repo()
        entered, release = threading.Event(), threading.Event()
        original = PitloopMcpServer._append_context

        def blocker(self_, *args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(30))
            return original(self_, *args, **kwargs)

        first: dict = {}
        args = {"task_id": "task-one", "repo": str(repo), "goal": "g", "executor": "claude"}
        with mock.patch.object(PitloopMcpServer, "_append_context", autospec=True, side_effect=blocker):
            worker = threading.Thread(target=lambda: first.update(
                reply=self.server.handle_message(tool_call("pitloop_dispatch", args))))
            worker.start()
            try:
                self.assertTrue(entered.wait(30))
                payload, is_error = self.call("pitloop_dispatch", args, server=self.new_server())
                self.assertTrue(is_error)
                self.assertIn("already in progress", payload["error"])
                # the half-dispatched task is not visible as launchable to another gate either
                payload, is_error = self.call("pitloop_gate", {"task_id": "task-one"}, server=self.new_server())
                self.assertTrue(is_error)
                self.assertIn("already in progress", payload["error"])
            finally:
                release.set()
                worker.join(30)
        self.assertFalse(first["reply"]["result"]["isError"])
        self.assertEqual(len(self.rows("SELECT * FROM tasks")), 1)
        self.assertEqual(self.rows("SELECT * FROM mcp_review_locks"), [])

    def test_dry_run_with_a_corrupt_existing_db_is_an_error_and_never_replaced(self) -> None:
        repo = self.make_repo()
        self.db.write_bytes(b"this is not a sqlite database" * 50)
        before = self.db.read_bytes()
        payload, is_error = self.call(
            "pitloop_dispatch", {"task_id": "dry-corrupt", "repo": str(repo), "goal": "g", "dry_run": True})
        self.assertTrue(is_error, payload)
        self.assertIn("database", payload["error"].lower())
        self.assertEqual(self.db.read_bytes(), before)


class Round2FramingTests(McpTestCase):
    def serve(self, raw: bytes, max_frame: int | None = None) -> list[tuple[dict, str]]:
        out = io.BytesIO()
        limit = mock.patch.object(mcp_server, "MAX_FRAME_BYTES", max_frame) if max_frame else contextlib.nullcontext()
        with limit:
            self.server.serve(io.BytesIO(raw), out)
        stream = io.BytesIO(out.getvalue())
        frames = []
        while True:
            body, framing = mcp_server.read_message(stream)
            if body is None:
                return frames
            frames.append((json.loads(body), framing))

    def test_huge_digit_content_length_is_an_error_not_a_crash(self) -> None:
        ping = json.dumps(rpc("ping", request_id=2)).encode()
        for digits in (b"9" * 13, b"9" * 5000):
            raw = b"Content-Length: " + digits + b"\r\n\r\n" + ping + b"\n"
            frames = self.serve(raw)
            self.assertEqual(len(frames), 1, len(digits))
            self.assertEqual(frames[0][0]["error"]["code"], -32600)
            self.assertEqual(frames[0][1], "lsp")

    def test_oversized_content_length_on_an_open_pipe_replies_and_stops_without_waiting(self) -> None:
        read_fd, write_fd = os.pipe()
        reader = os.fdopen(read_fd, "rb")
        out = io.BytesIO()
        thread = threading.Thread(target=self.server.serve, args=(reader, out), daemon=True)
        try:
            os.write(write_fd, b"Content-Length: " + str(mcp_server.MAX_FRAME_BYTES + 1).encode() + b"\r\n\r\n")
            thread.start()
            thread.join(10)  # the write end stays open: a draining server would hang here
            self.assertFalse(thread.is_alive(), "server waited for an oversized body on an open pipe")
        finally:
            os.close(write_fd)
            thread.join(10)
            reader.close()
        body, framing = mcp_server.read_message(io.BytesIO(out.getvalue()))
        self.assertEqual(framing, "lsp")
        self.assertEqual(json.loads(body)["error"]["code"], -32600)

    def test_missing_blank_header_separator_terminates_framing(self) -> None:
        ping = json.dumps(rpc("ping", request_id=2)).encode()
        headers = b"".join(b"X-Pad-%d: 1\r\n" % i for i in range(mcp_server.MAX_HEADER_LINES + 5))
        raw = b"Content-Length: " + str(len(ping)).encode() + b"\r\n" + headers + ping
        frames = self.serve(raw)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][0]["error"]["code"], -32600)
        self.assertNotIn("result", frames[0][0])

    def test_headers_ending_at_eof_without_a_blank_line_are_rejected(self) -> None:
        frames = self.serve(b"Content-Length: 10\r\nX-One: 1\r\n")
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][0]["error"]["code"], -32700)

    def test_ndjson_exact_limit_passes_and_limit_plus_one_is_rejected(self) -> None:
        limit = 200

        def ping_of_size(size: int, request_id: int) -> bytes:
            base = {"jsonrpc": "2.0", "id": request_id, "method": "ping", "params": {"p": ""}}
            pad = size - len(json.dumps(base, separators=(",", ":")))
            base["params"]["p"] = "x" * pad
            raw = json.dumps(base, separators=(",", ":")).encode()
            self.assertEqual(len(raw), size)
            return raw

        follow_up = json.dumps(rpc("ping", request_id=99), separators=(",", ":")).encode()
        for eol in (b"\n", b"\r\n"):
            ok = self.serve(ping_of_size(limit, 1) + eol + follow_up + eol, max_frame=limit)
            self.assertEqual([f[0].get("id") for f in ok], [1, 99], eol)
            self.assertTrue(all("result" in f[0] for f in ok), eol)
            over = self.serve(ping_of_size(limit + 1, 1) + eol + follow_up + eol, max_frame=limit)
            self.assertEqual(over[0][0]["error"]["code"], -32600, eol)
            self.assertEqual(over[1][0]["id"], 99, eol)

    def test_ndjson_far_over_the_limit_is_discarded_and_the_next_frame_is_served(self) -> None:
        follow_up = json.dumps(rpc("ping", request_id=7)).encode()
        frames = self.serve(b"y" * 1000 + b"\n" + follow_up + b"\n", max_frame=100)
        self.assertEqual(frames[0][0]["error"]["code"], -32600)
        self.assertEqual(frames[1][0]["id"], 7)

    def test_explicit_null_or_non_object_arguments_never_reach_a_handler(self) -> None:
        handler = mock.Mock(return_value={"ok": True})
        self.server._handlers["pitloop_status"] = handler
        for bad in (None, [], "x", 5):
            reply = self.server.handle_message(rpc("tools/call", {"name": "pitloop_status", "arguments": bad}))
            self.assertTrue(reply["result"]["isError"], bad)
            self.assertIn("arguments must be an object", json.loads(reply["result"]["content"][0]["text"])["error"])
        handler.assert_not_called()
        # an omitted key is still fine
        reply = self.server.handle_message(rpc("tools/call", {"name": "pitloop_status"}))
        self.assertFalse(reply["result"]["isError"])
        handler.assert_called_once()

    def test_inherited_stdout_of_a_plain_child_is_kept_off_the_protocol_stream(self) -> None:
        script = self.tmp / "isolated.py"
        script.write_text(
            "import subprocess, sys\n"
            "from ocx import mcp_server\n"
            "proto_in, proto_out = mcp_server.isolate_stdio()\n"
            "subprocess.run([sys.executable, '-c', \"print('NOISE')\"])\n"
            "child = subprocess.run([sys.executable, '-c', 'import sys; print(repr(sys.stdin.read()))'],\n"
            "                       capture_output=True, text=True)\n"
            "mcp_server.write_message(proto_out, {'jsonrpc': '2.0', 'id': 1, 'result': {'stdin': child.stdout.strip()}}, 'ndjson')\n",
            encoding="utf-8",
        )
        env = dict(os.environ, PYTHONPATH=str(SRC_DIR))
        done = subprocess.run(
            [sys.executable, str(script)], input=b"client-bytes-the-child-must-not-see\n",
            capture_output=True, env=env, timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        self.assertIn(b"NOISE", done.stderr)
        self.assertNotIn(b"NOISE", done.stdout)
        frames = [json.loads(line) for line in done.stdout.decode().splitlines()]
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]["jsonrpc"], "2.0")
        self.assertEqual(frames[0]["result"]["stdin"], "''")  # the child saw /dev/null, not client bytes


class ProfileSelectionTests(McpTestCase):
    """-P pins one workspace profile for the whole MCP server; otherwise each call follows its directory."""

    def setUp(self) -> None:
        super().setUp()
        from ocx.workspace_profiles import add_workspace_profile

        home = self.tmp / "home"
        home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(home), "PITLOOP_PROFILES_PATH": str(self.tmp / "profiles.toml")})
        env.start()
        self.addCleanup(env.stop)
        self.tree_a = self.tmp / "tree-a"
        self.tree_b = self.tmp / "tree-b"
        self.tree_a.mkdir()
        self.tree_b.mkdir()
        add_workspace_profile("alpha", match_paths=[str(self.tree_a)])
        add_workspace_profile("beta", match_paths=[str(self.tree_b)])

    def unpinned_server(self, **kwargs) -> PitloopMcpServer:
        return PitloopMcpServer(
            skills_dir=self.tmp / "no-global-skills",
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""), **kwargs,
        )

    def status_from(self, server: PitloopMcpServer, cwd: Path) -> dict:
        with mock.patch("os.getcwd", return_value=str(cwd)), mock.patch("pathlib.Path.cwd", return_value=cwd):
            payload, is_error = self.call("pitloop_status", {"include_pool": False}, server=server)
        self.assertFalse(is_error, payload)
        return payload

    def test_default_server_follows_each_calls_directory(self) -> None:
        server = self.unpinned_server()
        self.assertIsNone(server.workspace_profile)
        self.assertEqual(self.status_from(server, self.tree_a)["profile"], "alpha")
        self.assertEqual(self.status_from(server, self.tree_b)["profile"], "beta")
        self.assertNotIn("profile", self.status_from(server, self.tmp))

    def test_explicit_profile_beats_the_working_directory(self) -> None:
        server = self.unpinned_server(workspace_profile="beta")
        for cwd in (self.tree_a, self.tree_b, self.tmp):
            self.assertEqual(self.status_from(server, cwd)["profile"], "beta")

    def test_unknown_explicit_profile_is_rejected_per_call(self) -> None:
        server = self.unpinned_server(workspace_profile="ghost")
        with mock.patch("os.getcwd", return_value=str(self.tree_a)):
            payload, is_error = self.call("pitloop_status", {}, server=server)
        self.assertTrue(is_error)
        self.assertIn("Unknown workspace profile: 'ghost'", payload["error"])

    def test_cli_passes_p_to_the_server_and_fails_closed_on_unknown_names(self) -> None:
        from ocx import cli

        with mock.patch("ocx.mcp_server.isolate_stdio", return_value=(io.BytesIO(), io.BytesIO())), mock.patch(
            "ocx.mcp_server.PitloopMcpServer"
        ) as server_class:
            self.assertEqual(cli.main(["-P", "beta", "mcp"]), 0)
        self.assertEqual(server_class.call_args.kwargs["workspace_profile"], "beta")
        self.assertIsNone(server_class.call_args.kwargs["db_path"])
        with mock.patch("ocx.mcp_server.isolate_stdio") as isolate, mock.patch(
            "ocx.mcp_server.PitloopMcpServer"
        ) as server_class:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(cli.main(["-P", "ghost", "mcp"]), 1)
        self.assertIn("Unknown workspace profile: 'ghost'", stderr.getvalue())
        isolate.assert_not_called()
        server_class.assert_not_called()
        with mock.patch("ocx.mcp_server.isolate_stdio", return_value=(io.BytesIO(), io.BytesIO())), mock.patch(
            "ocx.mcp_server.PitloopMcpServer"
        ) as server_class:
            self.assertEqual(cli.main(["mcp"]), 0)
        self.assertNotIn("workspace_profile", server_class.call_args.kwargs)


class ProfilePolicyTests(McpTestCase):
    """mcp.* policy from the config applies to every tool call, with explicit paths still pinned."""

    def server_with(self, payload: dict) -> PitloopMcpServer:
        config = self.tmp / "policy.json"
        config.write_text(json.dumps(payload), encoding="utf-8")
        return PitloopMcpServer(
            db_path=self.db, state_path=self.state, config_path=config,
            skills_dir=self.tmp / "no-global-skills",
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
        )

    def test_disabled_mcp_rejects_every_tool(self) -> None:
        server = self.server_with({"mcp": {"enabled": False}})
        repo = self.make_repo()
        for name, arguments in (
            ("pitloop_status", {}), ("pitloop_gate", {"task_id": "x"}),
            ("pitloop_delegate", {"task_class": "research", "prompt": "p"}),
            ("pitloop_dispatch", {"task_id": "t", "repo": str(repo), "goal": "g"}),
        ):
            with self.subTest(tool=name):
                payload, is_error = self.call(name, arguments, server=server)
                self.assertTrue(is_error)
                self.assertIn("MCP tools are disabled", payload["error"])
        self.assertFalse(self.db.exists())

    def test_guard_requirements_reject_unguarded_dispatch(self) -> None:
        server = self.server_with({"mcp": {"require_allowed_paths": True, "require_acceptance": True}})
        repo = self.make_repo()
        base = {"task_id": "guarded", "repo": str(repo), "goal": "Add a helper", "executor": "claude"}
        payload, is_error = self.call("pitloop_dispatch", base, server=server)
        self.assertTrue(is_error)
        self.assertIn("allowed_paths", payload["error"])
        payload, is_error = self.call("pitloop_dispatch", {**base, "allowed_paths": ["src/"]}, server=server)
        self.assertTrue(is_error)
        self.assertIn("acceptance_cmd", payload["error"])
        payload, is_error = self.call("pitloop_dispatch", {**base, "allowed_paths": ["src/"], "acceptance_cmd": " "}, server=server)
        self.assertTrue(is_error)
        self.assertFalse(self.db.exists(), "a rejected dispatch must not cut anything")
        payload, is_error = self.call(
            "pitloop_dispatch", {**base, "allowed_paths": ["src/"], "acceptance_cmd": "true"}, server=server)
        self.assertFalse(is_error, payload)

    def test_default_config_keeps_dispatch_unguarded(self) -> None:
        payload, is_error = self.call("pitloop_dispatch", {
            "task_id": "free", "repo": str(self.make_repo()), "goal": "No guards needed", "executor": "claude"})
        self.assertFalse(is_error, payload)

    def test_gate_round_cap_follows_the_config(self) -> None:
        repo = self.make_repo()
        task = self.dispatch_task(repo, "capped")["task"]
        self.commit_change(Path(task["worktree"]), "src/app.py")
        server = self.server_with({"review": {"max_rounds_by_tier": {"2": 0}}})
        payload, is_error = self.call("pitloop_gate", {"task_id": "capped", "run_review": True}, server=server)
        self.assertTrue(is_error)
        self.assertIn("exceeds the automated cap (0 for tier 2)", payload["error"])




class BackgroundServerCase(McpTestCase):
    """A server with an enabled config file and a recording job launcher."""

    INBOX = {"project": "demo", "recipient_endpoint": "herdr:server-a", "recipient_session": "main",
             "recipient_pane": "w1:p2", "recipient_generation": 1}

    def setUp(self) -> None:
        super().setUp()
        self.config_file = self.tmp / "background-config.json"
        self.set_intake(True)
        self.launched: list[tuple[str, str]] = []
        self.server = PitloopMcpServer(
            db_path=self.db, state_path=self.state, config_path=self.config_file,
            skills_dir=self.tmp / "no-global-skills", job_launcher=lambda job_id, profile: self.launched.append(
                (job_id, profile)) or 4242,
        )

    def set_intake(self, enabled: bool) -> None:
        self.config_file.write_text(json.dumps({"defaults": {"background_delegation_enabled": enabled}}),
                                    encoding="utf-8")

    def inbox(self, operation: str, **arguments: object) -> tuple[dict, bool]:
        return self.call("pitloop_planner_delivery", {"operation": operation, **arguments})


class BackgroundDelegateAndInboxToolTests(BackgroundServerCase):
    """16-C P4c: background jobs through DelegationJobs and the inbox through PlannerInbox."""

    def test_schemas_for_background_and_inbox_tools(self) -> None:
        tools = {t["name"]: t["inputSchema"] for t in self.server.handle_message(rpc("tools/list"))["result"]["tools"]}
        delegate = tools["pitloop_delegate"]["properties"]
        self.assertEqual(delegate["background"], {**delegate["background"], "type": "boolean", "default": False})
        for name in ("request_key", "owner_session", "contract_fingerprint", "input_revision", "task_id"):
            self.assertEqual(delegate[name]["type"], "string", name)
        self.assertEqual(delegate["owner_generation"]["type"], "integer")
        self.assertEqual(tools["pitloop_delegate_status"]["required"], ["job_id"])
        self.assertEqual(tools["pitloop_delegate_cancel"]["required"], ["job_id"])
        self.assertEqual(tools["pitloop_delegate_reconcile"]["properties"]["profile"]["type"], "string")
        inbox = tools["pitloop_planner_delivery"]
        self.assertEqual(inbox["required"], ["operation"])
        self.assertEqual(inbox["properties"]["operation"]["enum"],
                         ["enqueue", "claim", "confirm_receipt", "ack", "action", "record", "status", "reconcile"])
        self.assertEqual(inbox["properties"]["action_payload"]["type"], "object")
        self.assertEqual(inbox["properties"]["lease_ttl"]["type"], "number")
        self.assertFalse(inbox["additionalProperties"])

    def test_number_and_object_arguments_are_type_checked(self) -> None:
        payload, is_error = self.inbox("claim", **self.INBOX, lease_ttl="soon")
        self.assertTrue(is_error)
        self.assertIn("lease_ttl must be a number", payload["error"])
        payload, is_error = self.inbox("record", delivery_id=1, kind="acknowledgement", evidence=["x"])
        self.assertTrue(is_error)
        self.assertIn("evidence must be an object", payload["error"])
        payload, is_error = self.inbox("claim", **self.INBOX, lease_ttl=True)
        self.assertTrue(is_error)

    def test_background_delegate_returns_a_job_at_once_and_the_worker_publishes_the_result(self) -> None:
        from ocx.delegate_jobs import DelegationJobs
        from ocx.delegate_runner import run_background_jobs
        from ocx.schema import OcxConfig

        with mock.patch.object(mcp_server, "run_delegation", wraps=mcp_server.run_delegation) as planned:
            payload, is_error = self.call("pitloop_delegate", {
                "task_class": "research", "prompt": "Read the notes", "background": True, "project": "demo",
                "request_key": "req-1", "owner_session": "planner-1", "paths": ["notes.md"],
            })
        self.assertFalse(is_error, payload)
        self.assertEqual([call.kwargs["dry_run"] for call in planned.call_args_list], [True])  # nothing ran
        self.assertEqual((payload["background"], payload["state"], payload["created"]), (True, "queued", True))
        self.assertTrue(payload["worker_launched"])
        self.assertEqual(self.launched, [(payload["job_id"], "")])
        self.assertNotIn("claim_token", json.dumps(payload))
        again, _ = self.call("pitloop_delegate", {
            "task_class": "research", "prompt": "Read the notes", "background": True, "project": "demo",
            "request_key": "req-1", "owner_session": "planner-1", "paths": ["notes.md"],
        })
        self.assertEqual((again["job_id"], again["created"]), (payload["job_id"], False))
        # Still queued and unclaimed, so the retry starts a worker again; claim_job keeps execution single.
        self.assertEqual(self.launched, [(payload["job_id"], "")] * 2)

        prompts: list[str] = []

        def fake_worker(argv, **kwargs):
            prompts.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, stdout="background summary\n", stderr="")

        jobs = DelegationJobs(self.db, profile="", config=OcxConfig(background_delegation_enabled=True))
        outcomes = run_background_jobs(jobs, job_id=payload["job_id"], worker_pid=os.getpid(), runner=fake_worker,
                                       config=OcxConfig(), output_dir=self.tmp / "delegations")
        self.assertEqual([(o["state"], o["accepted"]) for o in outcomes], [("succeeded", True)])
        self.assertIn("- notes.md", prompts[0])
        status, is_error = self.call("pitloop_delegate_status", {"job_id": payload["job_id"]})
        self.assertFalse(is_error, status)
        self.assertEqual((status["state"], status["result"]["summary"]), ("succeeded", "background summary"))
        self.assertFalse(status["slot_held"])
        finished, _ = self.call("pitloop_delegate", {
            "task_class": "research", "prompt": "Read the notes", "background": True, "project": "demo",
            "request_key": "req-1", "owner_session": "planner-1", "paths": ["notes.md"],
        })
        self.assertEqual((finished["state"], finished["worker_launched"], len(self.launched)), ("succeeded", False, 2))

    def test_disabled_intake_refuses_background_work_but_keeps_status_cancel_and_reconcile(self) -> None:
        payload, _ = self.call("pitloop_delegate", {"task_class": "research", "prompt": "x", "background": True,
                                                    "project": "demo", "request_key": "keep"})
        self.set_intake(False)
        refused, is_error = self.call("pitloop_delegate", {"task_class": "research", "prompt": "y",
                                                           "background": True, "project": "demo"})
        self.assertTrue(is_error)
        self.assertEqual((refused["refused"], refused["reason"]), (True, "background_delegation_disabled"))
        self.assertEqual(len(self.launched), 1)
        status, is_error = self.call("pitloop_delegate_status", {"job_id": payload["job_id"]})
        self.assertEqual((is_error, status["state"]), (False, "queued"))
        report, is_error = self.call("pitloop_delegate_reconcile", {})
        self.assertFalse(is_error, report)
        cancelled, is_error = self.call("pitloop_delegate_cancel", {"job_id": payload["job_id"], "reason": "stop"})
        self.assertEqual((is_error, cancelled["state"], cancelled["reason"]), (False, "cancelled", "stop"))

    def test_background_only_arguments_need_background_and_never_combine_with_dry_run(self) -> None:
        payload, is_error = self.call("pitloop_delegate", {"task_class": "research", "prompt": "x",
                                                           "request_key": "k", "dry_run": True})
        self.assertTrue(is_error)
        self.assertIn("request_key requires background=true", payload["error"])
        payload, is_error = self.call("pitloop_delegate", {"task_class": "research", "prompt": "x",
                                                           "background": True, "dry_run": True})
        self.assertTrue(is_error)
        self.assertIn("background and dry_run cannot be combined", payload["error"])
        self.assertEqual(self.launched, [])

    def test_inbox_dispatch_goes_through_planner_inbox_with_per_operation_arguments(self) -> None:
        queued, is_error = self.inbox("enqueue", **self.INBOX, event_id="e1", request_id="r1", message="hello")
        self.assertFalse(is_error, queued)
        self.assertTrue(queued["item"]["created"])
        missing, is_error = self.inbox("claim", project="demo")
        self.assertTrue(is_error)
        self.assertIn("missing required argument for claim: recipient_endpoint", missing["error"])
        unused, is_error = self.inbox("status", claim_token="t")
        self.assertTrue(is_error)
        self.assertIn("argument not used by status: claim_token", unused["error"])
        claimed, is_error = self.inbox("claim", **self.INBOX, lease_ttl=30)
        self.assertFalse(is_error, claimed)
        token = claimed["item"]["claim_token"]
        fence = {**self.INBOX, "delivery_id": claimed["item"]["delivery_id"], "claim_token": token,
                 "request_id": "r1"}
        refused, is_error = self.inbox("ack", **fence)
        self.assertTrue(is_error)
        self.assertEqual((refused["refused"], refused["reason"]), (True, "receipt_not_confirmed"))
        self.assertFalse(self.inbox("confirm_receipt", **fence)[1])
        self.assertFalse(self.inbox("ack", **fence)[1])
        acted, is_error = self.inbox("action", **fence, action_payload={"answer": 42})
        self.assertFalse(is_error, acted)
        self.assertEqual((acted["action"]["credit_awarded"], acted["action"]["credit_source"]), (0, "ungraded"))
        reply = self.server.handle_message(tool_call("pitloop_planner_delivery", {"operation": "status"}))
        text = reply["result"]["content"][0]["text"]
        self.assertNotIn(token, text)
        self.assertEqual(json.loads(text)["items"][0]["status"], "acted")
        record, is_error = self.inbox("record", delivery_id=fence["delivery_id"], kind="useful_action")
        self.assertEqual((is_error, record["credit_awarded"]), (False, 0))
        self.assertFalse(self.inbox("reconcile", project="demo")[1])

    def test_inbox_enqueue_is_refused_while_intake_is_disabled(self) -> None:
        self.set_intake(False)
        refused, is_error = self.inbox("enqueue", **self.INBOX, event_id="e1", request_id="r1", message="hello")
        self.assertTrue(is_error)
        self.assertEqual(refused["reason"], "background_delegation_disabled")
        status, is_error = self.inbox("status")
        self.assertEqual((is_error, status["items"]), (False, []))



class BackgroundLaunchRecoveryTests(BackgroundServerCase):
    """R1 blocker 2: a queued, unclaimed job is relaunched on retry and on reconcile."""

    def test_failed_launch_is_retried_by_an_idempotent_resubmit(self) -> None:
        attempts: list[str] = []

        def flaky(job_id: str, profile: str) -> int:
            attempts.append(job_id)
            if len(attempts) == 1:
                raise OSError("spawn failed")
            return 4242
        self.server.job_launcher = flaky
        request = {"task_class": "research", "prompt": "x", "background": True, "project": "demo",
                   "request_key": "retry-me"}
        first, is_error = self.call("pitloop_delegate", request)
        self.assertFalse(is_error, first)
        self.assertEqual((first["state"], first["created"], first["worker_launched"]), ("queued", True, False))
        self.assertIn("spawn failed", first["worker_launch_error"])
        again, is_error = self.call("pitloop_delegate", request)
        self.assertFalse(is_error, again)
        self.assertEqual((again["job_id"], again["created"], again["worker_launched"]),
                         (first["job_id"], False, True))
        self.assertEqual(attempts, [first["job_id"], first["job_id"]])

    def test_reconcile_launches_a_job_left_queued_by_a_crash_before_launch(self) -> None:
        from ocx.delegate_jobs import DelegationJobs
        from ocx.schema import OcxConfig

        jobs = DelegationJobs(self.db, profile="", config=OcxConfig(background_delegation_enabled=True))
        # A crash between the durable submit and the launch: the job exists, no worker was started.
        orphan = jobs.submit_job(project="demo", request_key="orphan", payload={"task_class": "research"},
                                 owner_session="planner-1")
        running = jobs.submit_job(project="demo", request_key="running", payload={"task_class": "research"},
                                  owner_session="planner-2")
        jobs.claim_job(job_id=running["job_id"], worker_pid=os.getpid())
        report, is_error = self.call("pitloop_delegate_reconcile", {})
        self.assertFalse(is_error, report)
        self.assertEqual(self.launched, [(orphan["job_id"], "")])
        self.assertEqual(report["launched"], [orphan["job_id"]])
        self.assertEqual(jobs.get_status(orphan["job_id"])["state"], "queued")  # only a worker's claim starts it
        self.set_intake(False)
        report, _ = self.call("pitloop_delegate_reconcile", {})
        self.assertEqual((report["launched"], len(self.launched)), ([], 1))  # disabled intake starts nothing new


class CrossProfileJobTests(McpTestCase):
    """R1 blocker 1: job follow-ups select the profile that owns the job handle."""

    def setUp(self) -> None:
        super().setUp()
        self.tree_a = self.tmp / "trees" / "alpha"
        self.tree_b = self.tmp / "trees" / "beta"
        for tree in (self.tree_a, self.tree_b):
            tree.mkdir(parents=True)
        registry = self.tmp / "profiles.toml"
        registry.write_text(f'[profiles.alpha]\nmatch_paths = ["{self.tree_a}"]\n'
                            f'[profiles.beta]\nmatch_paths = ["{self.tree_b}"]\n', encoding="utf-8")
        os.environ["PITLOOP_PROFILES_PATH"] = str(registry)
        Path(os.environ["OCX_CONFIG_PATH"]).write_text(
            json.dumps({"defaults": {"background_delegation_enabled": True}}), encoding="utf-8")
        self.launched: list[tuple[str, str]] = []

    def unpinned(self, **options) -> PitloopMcpServer:
        return PitloopMcpServer(skills_dir=self.tmp / "no-global-skills",
                                job_launcher=lambda job_id, profile: self.launched.append((job_id, profile)) or 1,
                                **options)

    def submit(self, server: PitloopMcpServer, tree: Path, key: str) -> dict:
        payload, is_error = self.call("pitloop_delegate", {"task_class": "research", "prompt": "x",
                                                           "background": True, "cwd": str(tree),
                                                           "request_key": key}, server)
        self.assertFalse(is_error, payload)
        return payload

    def test_status_cancel_and_reconcile_follow_the_job_profile(self) -> None:
        server = self.unpinned()
        job = self.submit(server, self.tree_b, "beta-job")
        self.assertTrue(job["job_id"].startswith("job:beta:"))
        self.assertEqual(self.launched, [(job["job_id"], "beta")])
        beta_db = Path(os.environ["HOME"]) / ".local" / "share" / "pitloop" / "profiles" / "beta" / "pitloop.db"
        self.assertTrue(beta_db.is_file())
        status, is_error = self.call("pitloop_delegate_status", {"job_id": job["job_id"]}, server)
        self.assertFalse(is_error, status)  # the server cwd matches no profile; the handle names beta
        self.assertEqual((status["profile"], status["state"]), ("beta", "queued"))
        report, is_error = self.call("pitloop_delegate_reconcile", {"profile": "beta"}, server)
        self.assertFalse(is_error, report)
        self.assertEqual(report["launched"], [job["job_id"]])
        cancelled, is_error = self.call("pitloop_delegate_cancel", {"job_id": job["job_id"]}, server)
        self.assertFalse(is_error, cancelled)
        self.assertEqual((cancelled["profile"], cancelled["state"]), ("beta", "cancelled"))

    def test_a_pinned_server_never_crosses_into_another_profile(self) -> None:
        beta_job = self.submit(self.unpinned(), self.tree_b, "beta-job")
        loose_job = self.submit(self.unpinned(), self.tmp, "no-profile-job")
        self.assertTrue(loose_job["job_id"].startswith("job:-:"))
        pinned = self.unpinned(workspace_profile="alpha")
        for name, arguments in (("pitloop_delegate_status", {"job_id": beta_job["job_id"]}),
                                ("pitloop_delegate_cancel", {"job_id": beta_job["job_id"]}),
                                ("pitloop_delegate_status", {"job_id": loose_job["job_id"]}),
                                ("pitloop_delegate_reconcile", {"profile": "beta"})):
            payload, is_error = self.call(name, arguments, pinned)
            self.assertTrue(is_error, (name, payload))
            self.assertIn("pinned to profile 'alpha'", payload["error"])
        status, _ = self.call("pitloop_delegate_status", {"job_id": beta_job["job_id"]}, self.unpinned())
        self.assertEqual(status["state"], "queued")  # the refused cancel changed nothing
        alpha_job = self.submit(pinned, self.tree_b, "alpha-job")  # pinned: the cwd cannot pick beta
        self.assertTrue(alpha_job["job_id"].startswith("job:alpha:"))
        status, is_error = self.call("pitloop_delegate_status", {"job_id": alpha_job["job_id"]}, pinned)
        self.assertEqual((is_error, status["profile"]), (False, "alpha"))

    def test_an_invalid_job_handle_is_a_tool_error(self) -> None:
        payload, is_error = self.call("pitloop_delegate_status", {"job_id": "job:bad handle"}, self.unpinned())
        self.assertTrue(is_error)
        self.assertIn("invalid_job_handle", payload["error"])


if __name__ == "__main__":
    unittest.main()
