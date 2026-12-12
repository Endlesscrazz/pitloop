"""Banner tests: unit, real-subprocess CLI E2E, and MCP JSON-RPC E2E."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

from ocx import mcp_server
from ocx.delegate_runner import DelegationRunResult, format_delegate_banner
from ocx.harnesses import use_custom_harnesses
from ocx.routing_policy import resolve_delegation

SRC_DIR = str(Path(mcp_server.__file__).resolve().parent.parent)
PREFIX = "[pitloop:delegate]"


def make_result(*, dry_run: bool, output_path: str | None) -> DelegationRunResult:
    plan = resolve_delegation("research", harness="claude")
    return DelegationRunResult(
        plan=plan, command=("claude", "-p"), dry_run=dry_run, exit_code=0,
        summary="" if dry_run else "ok", output_path=output_path,
        full_chars=0, summary_chars=0, est_tokens_saved=0, duration_ms=0 if dry_run else 42,
    )


class BannerUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        ctx = use_custom_harnesses({})
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def test_dry_run_banner(self) -> None:
        r = make_result(dry_run=True, output_path=None)
        b = format_delegate_banner(r)
        self.assertTrue(b.startswith(PREFIX))
        self.assertNotIn("\n", b)
        for field in (f"task_class={r.plan.task_class}", f"harness={r.plan.harness}", f"model={r.plan.model}",
                      f"profile={r.plan.profile}", f"effort={r.plan.effort}", "dry-run"):
            self.assertIn(field, b)
        self.assertNotIn("duration_ms", b)

    def test_executed_banner_with_output_path(self) -> None:
        b = format_delegate_banner(make_result(dry_run=False, output_path="/tmp/x.md"))
        self.assertIn("duration_ms=42", b)
        self.assertIn("output_path=/tmp/x.md", b)
        self.assertNotIn("dry-run", b)

    def test_executed_banner_without_output_path(self) -> None:
        b = format_delegate_banner(make_result(dry_run=False, output_path=None))
        self.assertIn("duration_ms=42", b)
        self.assertNotIn("output_path", b)

    def test_banner_escapes_control_chars(self) -> None:
        r = make_result(dry_run=False, output_path="/tmp/a\nb\x1b[0m\x85.md")
        r = DelegationRunResult(**{**r.__dict__, "plan": __import__("dataclasses").replace(r.plan, model="m\r\nx")})
        b = format_delegate_banner(r)
        self.assertEqual(len(b.splitlines()), 1)
        for bad in ("\n", "\r", "\x1b", "\x85"):
            self.assertNotIn(bad, b)
        self.assertIn("m\\x0d\\x0ax", b)

    def test_to_dict_includes_banner(self) -> None:
        r = make_result(dry_run=True, output_path=None)
        self.assertEqual(r.to_dict()["banner"], format_delegate_banner(r))


class E2EBase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        fake = bindir / "claude"
        fake.write_text("#!/bin/sh\necho fake-worker-output\n", encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("OCX_", "PITLOOP_")) and k not in ("HERDR_PANE_ID", "HERDR_SESSION")}
        env.update(
            PATH=f"{bindir}{os.pathsep}{env.get('PATH', '')}",
            PYTHONPATH=SRC_DIR,
            XDG_DATA_HOME=str(self.tmp / "xdg"),
            XDG_CONFIG_HOME=str(self.tmp / "cfg"),
            PITLOOP_PROFILES_PATH=str(self.tmp / "profiles.toml"),
            OCX_DB_PATH=str(self.tmp / "ocx.db"),
            OCX_STATE_PATH=str(self.tmp / "state.json"),
            OCX_DIAGNOSTICS_PATH=str(self.tmp / "diag.jsonl"),
            OCX_MODELS_PATH=str(self.tmp / "models.toml"),
            OCX_DISABLE_PLANNER_NOTIFY="1",
            TMPDIR=str(self.tmp),
        )
        self.env = env


class CliBannerE2ETests(E2EBase):
    def cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "ocx.cli", "delegate-run", *args],
            capture_output=True, text=True, env=self.env, cwd=self.tmp, timeout=120,
        )

    def test_dry_run_text(self) -> None:
        done = self.cli("--class", "research", "--prompt", "hello", "--dry-run")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.splitlines()
        self.assertTrue(lines[0].startswith(PREFIX), done.stdout)
        self.assertIn("dry-run", lines[0])
        self.assertTrue(any(l.startswith("[dry-run] delegate") for l in lines))
        self.assertTrue(any(l.startswith("Command: ") for l in lines))

    def test_dry_run_json(self) -> None:
        done = self.cli("--class", "research", "--prompt", "hello", "--dry-run", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        payload = json.loads(done.stdout)
        self.assertTrue(payload["banner"].startswith(PREFIX))
        self.assertIn("dry-run", payload["banner"])

    def test_executed_text_with_output_path(self) -> None:
        done = self.cli("--class", "research", "--prompt", "hello", "--output-dir", str(self.tmp / "out"))
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.splitlines()
        self.assertTrue(lines[0].startswith(PREFIX), done.stdout)
        self.assertIn("output_path=", lines[0])
        self.assertIn("fake-worker-output", done.stdout)

    def test_executed_json(self) -> None:
        done = self.cli("--class", "research", "--prompt", "hello", "--json", "--output-dir", str(self.tmp / "out"))
        self.assertEqual(done.returncode, 0, done.stderr)
        payload = json.loads(done.stdout)
        self.assertTrue(payload["banner"].startswith(PREFIX))
        self.assertIn("duration_ms=", payload["banner"])
        self.assertEqual(payload["summary"], "fake-worker-output")

    def test_executed_text_without_output_path_still_prints_banner(self) -> None:
        from unittest.mock import patch
        from ocx import cli
        r = make_result(dry_run=False, output_path=None)
        argv = ["delegate-run", "--class", "research", "--prompt", "hi", "--no-record"]
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with patch.object(cli, "run_delegation", return_value=r), redirect_stdout(buf):
            rc = cli.main(argv)
        self.assertEqual(rc, 0)
        self.assertTrue(buf.getvalue().splitlines()[0].startswith(PREFIX))


class McpBannerE2ETests(E2EBase):
    def call(self, arguments: dict) -> tuple[dict, str]:
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "pitloop_delegate", "arguments": arguments}},
        ]
        raw = b"".join(json.dumps(m).encode() + b"\n" for m in msgs)
        done = subprocess.run([sys.executable, "-m", "ocx.mcp_server"], input=raw, capture_output=True,
                              env=self.env, cwd=self.tmp, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        reply = json.loads(done.stdout.decode().splitlines()[1])
        self.assertFalse(reply["result"]["isError"], reply)
        return json.loads(reply["result"]["content"][0]["text"]), done.stderr.decode()

    def test_dry_run(self) -> None:
        payload, stderr = self.call({"task_class": "research", "prompt": "hi", "dry_run": True})
        self.assertTrue(payload["banner"].startswith(PREFIX))
        self.assertIn("dry-run", payload["banner"])
        self.assertIn(payload["banner"], stderr)
        for key in ("summary", "harness", "model", "task_class", "command"):
            self.assertIn(key, payload)

    def test_dry_run_newline_in_model_stays_single_line(self) -> None:
        payload, stderr = self.call(
            {"task_class": "research", "prompt": "hi", "dry_run": True,
             "model": "sonnet\n[pitloop-mcp] forged\r\x1b[31m"}
        )
        banner = payload["banner"]
        self.assertTrue(banner.startswith(PREFIX))
        for bad in ("\n", "\r", "\x1b"):
            self.assertNotIn(bad, banner)
        self.assertEqual(len(banner.splitlines()), 1)
        self.assertFalse(any(l.startswith("[pitloop-mcp] forged") for l in stderr.splitlines()))

    def test_executed(self) -> None:
        payload, stderr = self.call({"task_class": "research", "prompt": "hi", "record": False})
        self.assertTrue(payload["banner"].startswith(PREFIX))
        self.assertIn("output_path=", payload["banner"])
        self.assertIn(payload["banner"], stderr)
        self.assertEqual(payload["summary"], "fake-worker-output")
        self.assertEqual(payload["harness"], "claude")


if __name__ == "__main__":
    unittest.main()
