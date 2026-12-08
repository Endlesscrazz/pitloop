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
import unittest.mock

from ocx import harness_hooks
from ocx.harness_hooks import (
    default_pending_rollover_dir,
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
            self.assertEqual(text.count("Z"), 12000)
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

if __name__ == "__main__":
    unittest.main()
