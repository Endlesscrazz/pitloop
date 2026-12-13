"""Offline release checks. The stream test also runs outside the checkout."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from ocx import mcp_server
from ocx.delegate_runner import run_delegation


class DemoTests(unittest.TestCase):
    def test_readme_quickstart_twice(self):
        root = Path(__file__).resolve().parents[1]
        command = "PYTHONPATH=src python3 -B examples/cross-harness-demo/demo.py"
        self.assertIn(f"\n{command}\n", (root / "README.md").read_text())
        python = Path(sys.executable)
        if python.name != "python3":
            alias = Path(self.enterContext(tempfile.TemporaryDirectory())) / "python3"
            alias.symlink_to(python)
            python = alias
        env = {**os.environ, "PATH": f'{python.parent}{os.pathsep}{os.environ.get("PATH", "")}'}
        reviewed = []
        for _ in range(2):
            result = subprocess.run(["sh", "-c", command], cwd=root, text=True, env=env,
                                    capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            for marker in ("PASS clean baseline value=1", "worker A (gemini): expected 2, got 3",
                           "worker B (claude) received the failure and wrote 2",
                           "Aider + Sonnet and Claude share anthropic",
                           "REFUSED stale review", "PASS wave/demo=2 main=1",
                           "PASS clean: zero worker worktrees"):
                self.assertIn(marker, result.stdout)
            approvals = re.findall(r"harness=claude model_provider=anthropic "
                                   r"critic harness=codex model_provider=openai approved ([a-f0-9]{40})",
                                   result.stdout)
            self.assertEqual(len(set(approvals)), 2)
            reviewed.append(approvals)
        self.assertEqual(*reviewed)


def frame(request_id, prompt=None):
    request = dict(jsonrpc="2.0", id=request_id, method="ping")
    if prompt:
        request.update(method="tools/call", params=dict(
            name="pitloop_delegate", arguments=dict(task_class="bulk-read", prompt=prompt, record=False)))
    return (json.dumps(request) + "\n").encode()


class SynchronousMcpTests(unittest.TestCase):
    def test_ping_and_b_wait_only_on_held_stream(self):
        held, release = Event(), Event()
        started = []

        def delegate(task_class, prompt, **kwargs):
            def worker(command, **options):
                started.append(prompt)
                if prompt == "A":
                    held.set()
                    if not release.wait(15):
                        raise TimeoutError("A was never released")
                return subprocess.CompletedProcess(command, 0, f"finished {prompt}", "")

            return run_delegation(task_class, prompt, runner=worker, output_dir=root, **kwargs)

        def replies(stream):
            messages = [json.loads(line) for line in stream.getvalue().splitlines()]
            for msg in messages:
                if msg["id"] == 2:
                    self.assertEqual(msg["result"], {})
                else:
                    result = msg["result"]
                    self.assertFalse(result.get("isError"), result)
                    expected = "A" if msg["id"] == 1 else "B"
                    self.assertIn(f"finished {expected}", result["content"][0]["text"])
            return [msg["id"] for msg in messages]

        pending = frame(2) + frame(3, "B")
        incoming = BytesIO(frame(1, "A") + pending)
        first, second = BytesIO(), BytesIO()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "HOME": tmp, "PATH": os.environ["PATH"], "PITLOOP_PROFILES_PATH": tmp + "/profiles.toml",
        }, clear=True), patch.object(mcp_server, "run_delegation", delegate), ThreadPoolExecutor(2) as pool:
            root = Path(tmp)
            blocked = pool.submit(mcp_server.PitloopMcpServer().serve, incoming, first)
            try:
                self.assertTrue(held.wait(5), first.getvalue())
                control = pool.submit(mcp_server.PitloopMcpServer().serve, BytesIO(pending), second)
                control.result(timeout=5)
                self.assertEqual(replies(second), [2, 3])
                self.assertEqual(started, ["A", "B"])
                self.assertEqual(first.getvalue(), b"")
                self.assertEqual(incoming.getvalue()[incoming.tell():], pending)
            finally:
                release.set()
            blocked.result(timeout=5)
            self.assertEqual(replies(first), [1, 2, 3])
            self.assertEqual(started, ["A", "B", "B"])


if __name__ == "__main__":
    unittest.main()
