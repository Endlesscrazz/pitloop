"""Hermetic tests for native multi-harness rollover adapter and hook installer."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from ocx.harness_hooks import (
    handle_rollover_event,
    install_harness_hooks,
    run_pane_clear,
)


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

            # 5. SessionStart on fresh conversation -> injects via Antigravity injectSteps once!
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

    def test_claude_native_subagent_defer_drain_and_executor_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "planner-ws"
            ws.mkdir()
            state_dir = root / "rollover-state"
            sid = "claude-sess-001"
            env = {"HERDR_PANE_ID": "w2:p1"}

            # Executor session MUST be skipped completely
            exec_out = handle_rollover_event(
                "claude", "stop",
                {"session_id": sid, "cwd": str(ws), "pct": 60},
                env={**env, "OCX_ROLE": "executor"}, state_dir=state_dir, spawn_clear=False,
            )
            self.assertEqual(exec_out, {})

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
            (home / ".agents").mkdir()
            (home / ".agents" / "hooks.json").write_text(json.dumps({
                "custom-lint": {"PostToolUse": []},
            }), encoding="utf-8")

            # 1. Dry-run changes nothing
            dry = install_harness_hooks(home_dir=home, harnesses=("claude", "agy", "codex"), apply=False)
            self.assertTrue(dry["dry_run"])
            self.assertTrue(all(a["changed"] and not a["applied"] for a in dry["actions"]))
            self.assertNotIn("pitloop-rollover", (home / ".agents" / "hooks.json").read_text())

            # 2. Apply installs all 3 cleanly with backups & preserves existing hooks
            applied = install_harness_hooks(home_dir=home, harnesses=("claude", "agy", "codex"), apply=True)
            self.assertTrue(all(a["applied"] and a["backup_path"] for a in applied["actions"]))

            claude_doc = json.loads((home / ".claude" / "settings.json").read_text())
            self.assertEqual(claude_doc["model"], "sonnet")
            self.assertEqual(len(claude_doc["hooks"]["Stop"]), 2)
            self.assertIn("SubagentStart", claude_doc["hooks"])
            self.assertIn("SubagentStop", claude_doc["hooks"])

            agy_doc = json.loads((home / ".agents" / "hooks.json").read_text())
            self.assertIn("custom-lint", agy_doc)
            self.assertIn("pitloop-rollover", agy_doc)
            self.assertIn("Stop", agy_doc["pitloop-rollover"])
            self.assertIn("SessionStart", agy_doc["pitloop-rollover"])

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
            agy_after = json.loads((home / ".agents" / "hooks.json").read_text())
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


if __name__ == "__main__":
    unittest.main()
