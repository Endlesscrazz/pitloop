"""Hermetic tests for the stdio MCP server (src/ocx/mcp_server.py)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ocx import mcp_server
from ocx.delegate_runner import DelegationRunResult
from ocx.mcp_server import PitloopMcpServer
from ocx.routing_policy import resolve_delegation
from ocx.schema import CriticReport

SRC_DIR = Path(mcp_server.__file__).resolve().parent.parent
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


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


class McpTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        env = mock.patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        self.db = self.tmp / "ocx.db"
        self.state = self.tmp / "state.json"
        self.server = PitloopMcpServer(
            db_path=self.db,
            state_path=self.state,
            config_path=self.tmp / "missing-config.json",
        )

    def call(self, name: str, arguments: dict) -> tuple[dict, bool]:
        reply = self.server.handle_message(tool_call(name, arguments))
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
        with mock.patch.object(mcp_server, "match_skills", return_value=[]):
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
        self.assertEqual(
            [t["name"] for t in tools],
            ["pitloop_delegate", "pitloop_dispatch", "pitloop_gate", "pitloop_status"],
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
        self.assertEqual(len(replies[2]["result"]["tools"]), 4)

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
        self.assertEqual(json.loads(body)["error"]["code"], -32700)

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
        self.assertEqual(task["branch"], "ocx/task-one")
        self.assertEqual(task["state"], "queued")
        self.assertEqual(task["tier"], 2)
        self.assertEqual(task["allowed_paths"], ["src/"])
        self.assertFalse(payload["launched"])
        self.assertEqual(git(worktree, "rev-parse", "--abbrev-ref", "HEAD"), "ocx/task-one")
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
        self.assertNotIn("ocx/dry-one", git(repo, "branch", "--list", "ocx/*"))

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
        self.assertEqual(git(repo, "branch", "--list", "ocx/rb-one"), "")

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
    def commit_change(self, worktree: Path, rel: str, content: str = "VALUE = 1\n") -> None:
        target = worktree / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        git(worktree, "add", "-A")
        git(worktree, "commit", "-q", "-m", "work")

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
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["state"], "ready_to_merge")
        rows = self.rows("SELECT task_id, round_num, reviewer, verdict FROM critic_reviews")
        self.assertEqual(rows, [("task-one", 1, "codex", "approve")])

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
                {"pane_id": "p1", "tab": "executor-sessions", "free": True},
                {"pane_id": "p2", "tab": "executor-sessions", "free": False},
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


if __name__ == "__main__":
    unittest.main()
