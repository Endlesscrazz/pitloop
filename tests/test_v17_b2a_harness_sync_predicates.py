"""Harness sync recognizes live universal hooks, fails closed on lookalikes, and never touches disabled sections."""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
from pathlib import Path
import re
import shlex
import tempfile
import unittest
from unittest.mock import patch

from pitloop import cli, harness_sync
from pitloop.harness_sync import REQUIRED_SHELL_TOOLS, REQUIRED_WRITE_TOOLS, sync_harnesses
from pitloop.universal_setup import setup_harnesses

HARNESSES = ("claude", "codex", "agy")
HOOK_FILES = {"claude": ".claude/settings.json", "codex": ".codex/hooks.json", "agy": ".gemini/config/hooks.json"}
EVENTS = {"PreToolUse": "pre-tool", "Stop": "stop", "Notification": "notification", "SessionEnd": "session-end"}
LIFECYCLE = {"claude": ("Stop", "Notification", "SessionEnd"), "codex": ("Stop",), "agy": ("Stop",)}
DEFAULT_SECTION = "ocx-universal-guardrails"
VALID = "pitloop hook --event pre-tool --harness claude"


def full_matcher(harness: str) -> str:
    return "|".join(REQUIRED_SHELL_TOOLS[harness] + REQUIRED_WRITE_TOOLS[harness])


class HarnessSyncPredicateTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="harness-sync-predicates-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.agents = self.home / ".agents"
        (self.agents / "hooks").mkdir(parents=True)
        (self.agents / "AGENTS.md").write_text("# Shared contract\n")
        self.guard = self.agents / "hooks/guardrail_dispatch.py"
        self.bridge = self.agents / "hooks/ocx_hook_bridge.py"
        for script in (self.guard, self.bridge):
            script.write_text("print('{}')\n")
        environ = patch.dict(os.environ, {"HOME": str(self.home)})
        environ.start()
        self.addCleanup(environ.stop)
        self.bin = self.executable("bin dir/pitloop")
        for name in ("pitloop", "python3"):
            self.executable(f"home/bin/{name}")

    def executable(self, name: str, mode: int = 0o755) -> str:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(mode)
        return str(path)

    def recognized(self, cmd: str, event: str = "pre-tool", harness: str = "claude") -> bool:
        return harness_sync._is_universal_pitloop_hook(cmd, expected_event=event, expected_harness=harness)

    def sync(self, *harnesses: str, dry_run: bool = True) -> dict:
        return sync_harnesses(home_dir=self.home, agents_dir=self.agents, harnesses=harnesses, dry_run=dry_run)

    def hooks_changed(self, harness: str) -> bool:
        path = str(self.home / HOOK_FILES[harness])
        return next(c["changed"] for c in self.sync(harness)["changes"] if c["path"] == path)

    def write_doc(self, harness: str, doc: object) -> Path:
        path = self.home / HOOK_FILES[harness]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc))
        return path

    def legacy_command(self, harness: str, event: str = "PreToolUse") -> dict:
        command = f"/usr/bin/python3 {self.guard} --harness {harness}" if event == "PreToolUse" else "pitloop hook-event"
        return {"type": "command", "command": command}

    def universal_doc(self, harness: str, *, command_harness: str | None = None, matcher: str | None = None) -> dict:
        """A minimal fully covered config: grouped entries, except agy's flat Stop."""
        def command(event: str) -> dict:
            return {"type": "command",
                    "command": f"pitloop hook --event {EVENTS[event]} --harness {command_harness or harness} || true"}
        hooks: dict = {"PreToolUse": [{"matcher": full_matcher(harness) if matcher is None else matcher,
                                       "hooks": [command("PreToolUse")]}]}
        for event in LIFECYCLE[harness]:
            hooks[event] = [command(event)] if harness == "agy" else [{"matcher": "", "hooks": [command(event)]}]
        return {"pitloop": {"enabled": True, **hooks}} if harness == "agy" else {"hooks": hooks}

    def events(self, harness: str, doc: dict) -> dict:
        return doc["pitloop" if harness == "agy" else "hooks"]

    # 1. Universal zero-drift happy path.
    def test_real_setup_output_has_zero_hook_drift(self) -> None:
        setup_harnesses(home_dir=self.home, harnesses=HARNESSES, pitloop_bin=self.bin, apply=True,
                        exclude_paths=["/tmp/excluded space"], with_mcp=False)
        paths = [self.home / HOOK_FILES[h] for h in HARNESSES]
        before = {p: p.read_bytes() for p in paths}
        changes = {c["path"]: c["changed"] for c in self.sync(*HARNESSES)["changes"]}
        self.assertEqual({str(p): changes[str(p)] for p in paths}, {str(p): False for p in paths})
        self.sync(*HARNESSES, dry_run=False)
        self.assertEqual({p: p.read_bytes() for p in paths}, before)
        self.assertNotIn(DEFAULT_SECTION, json.loads(paths[2].read_text()))

    def test_minimal_universal_docs_are_covered(self) -> None:
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.write_doc(harness, self.universal_doc(harness))
                self.assertFalse(self.hooks_changed(harness))

    # 2. Executable, prefix and flag matrix.
    def test_accepted_commands_also_parse_with_the_real_cli(self) -> None:
        python = self.executable("bin/python3.12")
        tail = "hook --event pre-tool --harness claude"
        commands = [f"{prefix} {tail}" for prefix in (
            "pitloop", "ocx2", shlex.quote(self.bin), "~/bin/pitloop", "~/bin/\"pitloop\"",
            "~/bin/python3 -m pitloop", "python -m pitloop", "python3 -m pitloop",
            "python3.12 -m pitloop.cli", "python3 -m ocx.cli", f"{shlex.quote(python)} -m pitloop")]
        commands += [f"{VALID} {flags}" for flags in (
            "|| true", "  ||  true  ", "--min-lines 400", "--min-lines=400 || true", "--exclude-path /a --exclude-path '/b c'",
            "--exclude-path '/a (1)/*'", "--no-clear", "--threshold 48", "--hard-cap 75", "--leeway 600.0", "--leeway=30",
            "--db /tmp/a.db", "--logs-dir /tmp/logs", "--state-out=/tmp/state.json", "--bin /x/pitloop",
            "--state-dir /tmp/state", "--min-lines -1")]
        commands.append("pitloop hook --harness=claude --event=pre-tool")
        for command in commands:
            with self.subTest(command=command):
                self.assertTrue(self.recognized(command))
                tokens = shlex.split(re.sub(r"\s+\|\|\s+true\s*$", "", command))
                parsed = cli._parser().parse_args(tokens[tokens.index("hook"):])
                self.assertEqual((parsed.event, parsed.harness), ("pre-tool", "claude"))
        for harness in HARNESSES:
            for event in EVENTS.values():
                command = f"pitloop hook --event {event} --harness {harness}"
                self.assertTrue(self.recognized(command, event, harness), command)
                cli._parser().parse_args(shlex.split(command)[1:])

    def test_rejected_commands_never_count_and_get_a_guard(self) -> None:
        tail = "hook --event pre-tool --harness claude"
        plain = self.executable("plain/pitloop", 0o644)
        plain_python = self.executable("plain/python3", 0o644)
        directory = self.root / "directory/pitloop"
        directory.mkdir(parents=True)
        rejected = [f"{prefix} {tail}" for prefix in (
            plain, str(directory), "/missing/bin/pitloop", "relative/pitloop", "~nosuchuser0/pitloop", "'~/bin/pitloop'",
            "~\"\"/bin/pitloop", "~''/bin/pitloop", "~\"/bin/pitloop\"", "~\\/bin/pitloop", "~\"\"/bin/python3 -m pitloop",
            f"{shlex.quote(self.bin)}/", "ocx", "pitloop-evil", "python3 -m ocx", "python3 -m pitloop.evil", "python3 pitloop",
            "python3 -I -m pitloop", "python-evil -m pitloop.cli", "pythonista -m pitloop", "python3-fake -m pitloop",
            "python3. -m pitloop", f"{plain_python} -m pitloop", "/missing/python3 -m pitloop", "echo pitloop",
            "env pitloop", "X=1 pitloop", "true && pitloop", "pitloop -P personal")]
        rejected += [f"{VALID} {suffix}" for suffix in (
            "-P personal", "--profile personal", "--bogus 1", "--min 4", "extra", "--", "--min-lines", "--min-lines nope",
            "--min-lines 1.5", "--threshold x", "--hard-cap ''", "--leeway nope", "--leeway nan", "--leeway inf",
            "--leeway=-inf", "--no-clear=1", "--no-clear=", "--no-clear 1", "--db ''", "--db=", "--logs-dir ''",
            "--state-out ''", "--exclude-path ''", "--bin ''", "--state-dir ''", "--db --no-clear", "--db -x",
            "--event stop", "--harness codex", "--min-lines 400 --min-lines 100", "--db /a --db /b", "--db /a --db=/b",
            "--bin a --bin b", "'||' 'true'", "'|| true'", "\\|| true", "|| false", "|| true || true", "|| true; echo x",
            "|| truex", "||true", "; echo x", "| cat", "& echo x", "&", "> /tmp/x", "< /tmp/x", "`id`", "$(id)",
            "--db \"$(id)\"", "--db 'a;b'", "--exclude-path /a/*", "--db $UNSET", "--db #x", "--db (x)", "--db 'open",
            "--db 'open || true", "\n|| true", "\n--min-lines 400", "\r--min-lines 400", "|| true\n", "|| true\necho x",
            "\xa0|| true")]
        rejected += ["", "   ", "pitloop", "pitloop hook", "python3 -m", "pitloop hook --event pre-tool",
                     "pitloop hook --harness claude", "pitloop --event pre-tool --harness claude hook",
                     "pitloop hook --event '' --harness claude", "pitloop hook --event --harness claude",
                     "pitloop hook --event pre-tool --harness auto", "pitloop hook --event stop --harness claude",
                     "pitloop hook-event"]
        for command in rejected:
            with self.subTest(command=command):
                self.assertFalse(self.recognized(command))
                doc = self.universal_doc("claude")
                doc["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = command
                path = self.write_doc("claude", doc)
                self.assertTrue(self.hooks_changed("claude"))
        self.sync("claude", dry_run=False)
        self.assertIn(str(self.guard), json.dumps(json.loads(path.read_text())["hooks"]["PreToolUse"]))

    # 3. Gemini has no universal hook support.
    def test_gemini_universal_command_does_not_suppress_the_bridge(self) -> None:
        path = self.home / ".gemini/settings.json"
        path.parent.mkdir(parents=True)
        native = {"BeforeTool": "pre-tool", "AfterAgent": "stop", "Notification": "notification", "SessionEnd": "session-end"}
        path.write_text(json.dumps({"hooks": {event: [{"matcher": "*", "hooks": [
            {"type": "command", "command": f"pitloop hook --event {name} --harness gemini"}]}] for event, name in native.items()}}))
        script = self.home / ".gemini/hooks/ocx_gemini_hook.py"
        changes = {c["path"]: c["changed"] for c in self.sync("gemini")["changes"]}
        self.assertTrue(changes[str(path)])
        self.assertTrue(changes[str(script)])
        self.sync("gemini", dry_run=False)
        installed = json.loads(path.read_text())["hooks"]
        for event, name in native.items():
            self.assertIn(str(script), json.dumps(installed[event]))
            command = f"pitloop hook --event {name} --harness gemini"
            self.assertFalse(self.recognized(command, name, "gemini"))
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli._parser().parse_args(shlex.split(command)[1:])

    # 4. Cross-harness, cross-event, partial matcher and missing lifecycle.
    def test_wrong_harness_or_event_or_missing_event_is_drift(self) -> None:
        for harness in HARNESSES:
            for wrong in ("auto", "gemini", *(h for h in HARNESSES if h != harness)):
                with self.subTest(harness=harness, wrong_harness=wrong):
                    self.write_doc(harness, self.universal_doc(harness, command_harness=wrong))
                    self.assertTrue(self.hooks_changed(harness))
            for event in ("PreToolUse", *LIFECYCLE[harness]):
                with self.subTest(harness=harness, missing=event):
                    doc = self.universal_doc(harness)
                    del self.events(harness, doc)[event]
                    path = self.write_doc(harness, doc)
                    self.assertTrue(self.hooks_changed(harness))
                    self.sync(harness, dry_run=False)
                    self.assertTrue(self.events(harness, json.loads(path.read_text()))[event])
                    self.assertFalse(self.hooks_changed(harness))
                with self.subTest(harness=harness, wrong_event=event):
                    doc = self.universal_doc(harness)
                    wrong = "stop" if event == "PreToolUse" else "pre-tool"
                    text = json.dumps(self.events(harness, doc)[event]).replace(f"--event {EVENTS[event]}", f"--event {wrong}")
                    self.events(harness, doc)[event] = json.loads(text)
                    self.write_doc(harness, doc)
                    self.assertTrue(self.hooks_changed(harness))

    def test_each_required_tool_must_be_covered(self) -> None:
        for harness in HARNESSES:
            tools = full_matcher(harness).split("|")
            for missing in tools:
                with self.subTest(harness=harness, missing=missing):
                    self.write_doc(harness, self.universal_doc(harness, matcher="|".join(t for t in tools if t != missing)))
                    self.assertTrue(self.hooks_changed(harness))
                    self.sync(harness, dry_run=False)
                    self.assertFalse(self.hooks_changed(harness))

    def test_codex_expands_only_grouped_entries_with_a_matcher(self) -> None:
        guard = {"type": "command", "command": f"/usr/bin/python3 {self.guard} --harness codex"}
        flat = {**guard, "matcher": "Bash"}
        doc = self.universal_doc("codex")
        doc["hooks"]["PreToolUse"] = [flat]
        path = self.write_doc("codex", doc)
        self.sync("codex", dry_run=False)
        entries = json.loads(path.read_text())["hooks"]["PreToolUse"]
        self.assertEqual(entries[0], flat)
        self.assertEqual(entries[1]["matcher"], "|".join(REQUIRED_SHELL_TOOLS["codex"]))
        doc["hooks"]["PreToolUse"] = [flat, {"matcher": "Bash", "hooks": [guard]}]
        self.write_doc("codex", doc)
        self.sync("codex", dry_run=False)
        entries = json.loads(path.read_text())["hooks"]["PreToolUse"]
        self.assertEqual(entries[0], flat)
        self.assertEqual(entries[1]["matcher"], "|".join(REQUIRED_SHELL_TOOLS["codex"]))
        self.assertFalse(self.hooks_changed("codex"))

    def test_flat_entries_count_only_for_agy_lifecycle_events(self) -> None:
        for harness in HARNESSES:
            for event in ("PreToolUse", *LIFECYCLE[harness]):
                universal = {"type": "command", "command": f"pitloop hook --event {EVENTS[event]} --harness {harness}"}
                for kind, command in (("universal", universal), ("legacy", self.legacy_command(harness, event))):
                    for extra in ({}, {"matcher": full_matcher(harness)}):
                        with self.subTest(harness=harness, event=event, kind=kind, extra=extra):
                            flat = {**command, **extra}
                            doc = self.universal_doc(harness)
                            self.events(harness, doc)[event] = [flat]
                            path = self.write_doc(harness, doc)
                            runs_flat = harness == "agy" and event != "PreToolUse"
                            self.assertEqual(self.hooks_changed(harness), not runs_flat)
                            self.sync(harness, dry_run=False)
                            entries = self.events(harness, json.loads(path.read_text()))[event]
                            self.assertEqual(entries[0], flat)
                            self.assertEqual(len(entries) > 1, not runs_flat)
                            self.assertFalse(self.hooks_changed(harness))

    def test_mixed_universal_and_legacy_coverage(self) -> None:
        for harness in HARNESSES:
            shell, write = "|".join(REQUIRED_SHELL_TOOLS[harness]), "|".join(REQUIRED_WRITE_TOOLS[harness])
            for universal_tools, legacy_tools in ((shell, write), (write, shell)):
                with self.subTest(harness=harness, universal=universal_tools):
                    doc = self.universal_doc(harness, matcher=universal_tools)
                    self.events(harness, doc)["PreToolUse"].append(
                        {"matcher": legacy_tools, "hooks": [self.legacy_command(harness)]})
                    self.write_doc(harness, doc)
                    self.assertFalse(self.hooks_changed(harness))
        doc = self.universal_doc("codex", matcher="Bash")
        partial = copy.deepcopy(doc["hooks"]["PreToolUse"][0])
        path = self.write_doc("codex", doc)
        self.assertTrue(self.hooks_changed("codex"))
        self.sync("codex", dry_run=False)
        entries = json.loads(path.read_text())["hooks"]["PreToolUse"]
        self.assertEqual(entries[0], partial)
        self.assertEqual([e["matcher"] for e in entries[1:]],
                         ["|".join(REQUIRED_SHELL_TOOLS["codex"]), "|".join(REQUIRED_WRITE_TOOLS["codex"])])
        self.assertFalse(self.hooks_changed("codex"))

    def test_non_string_matchers_give_no_coverage(self) -> None:
        for harness in HARNESSES:
            for matcher in (None, 123):
                for kind in ("universal", "legacy"):
                    with self.subTest(harness=harness, matcher=matcher, kind=kind):
                        doc = self.universal_doc(harness)
                        entry = self.events(harness, doc)["PreToolUse"][0]
                        entry["matcher"] = matcher
                        if kind == "legacy":
                            entry["hooks"] = [self.legacy_command(harness)]
                        path = self.write_doc(harness, doc)
                        self.assertTrue(self.hooks_changed(harness))
                        self.sync(harness, dry_run=False)
                        self.assertEqual(self.events(harness, json.loads(path.read_text()))["PreToolUse"][0], entry)
                        self.assertFalse(self.hooks_changed(harness))

    # 5. Disabled agy sections.
    def disabled_section(self) -> dict:
        return {"enabled": False,
                "PreToolUse": [{"matcher": full_matcher("agy"), "hooks": [
                    {"type": "command", "command": f"/usr/bin/python3 {self.guard} --harness agy"},
                    {"type": "command", "command": "python3 /old/guardrail_dispatch.py --harness agy"}]}],
                "Stop": [{"type": "command", "command": "pitloop hook --event stop --harness agy || true"}]}

    def test_disabled_agy_sections_are_untouched_and_never_count(self) -> None:
        active = f"{DEFAULT_SECTION}-active"
        off = self.disabled_section()
        cases = {
            "legacy section disabled": ({"legacy": off}, DEFAULT_SECTION),
            "default section disabled": ({DEFAULT_SECTION: off}, active),
            "active key disabled": ({DEFAULT_SECTION: off, active: off}, f"{active}-2"),
            "active key not an object": ({DEFAULT_SECTION: off, active: 7, f"{active}-2": off}, f"{active}-3"),
            "active key enabled": ({DEFAULT_SECTION: off, active: {"note": "mine"}}, active),
            "enabled universal section": ({"legacy": off, DEFAULT_SECTION: off, "mine": {"Stop": off["Stop"]}}, "mine"),
            "universal section disabled": ({"pitloop": {**self.universal_doc("agy")["pitloop"], "enabled": False}},
                                           DEFAULT_SECTION),
        }
        for name, (doc, target) in cases.items():
            with self.subTest(name):
                original = copy.deepcopy(doc)
                path = self.write_doc("agy", doc)
                self.assertTrue(self.hooks_changed("agy"))
                self.sync("agy", dry_run=False)
                synced = json.loads(path.read_text())
                self.assertEqual({k: synced[k] for k in original if k != target},
                                 {k: v for k, v in original.items() if k != target})
                self.assertEqual(set(synced), {*original, target})
                self.assertIsNot(synced[target].get("enabled", True), False)
                self.assertIn(str(self.guard), json.dumps(synced[target]["PreToolUse"]))
                self.assertTrue(synced[target]["Stop"])
                self.assertFalse(self.hooks_changed("agy"))

    def test_agy_default_section_must_be_an_object_when_repair_is_needed(self) -> None:
        path = self.write_doc("agy", {DEFAULT_SECTION: ["not", "an", "object"]})
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "Expected section object"):
            self.sync("agy", dry_run=False)
        self.assertEqual(path.read_bytes(), before)

    # 6. Legacy coexistence and formatting preservation.
    def test_legacy_hooks_still_satisfy_every_harness(self) -> None:
        self.sync(*HARNESSES, dry_run=False)
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.assertNotIn("pitloop hook --event", (self.home / HOOK_FILES[harness]).read_text())
                self.assertFalse(self.hooks_changed(harness))
        for command in (f"/usr/bin/python3 {self.bridge} --harness agy --event Stop", "pitloop hook-event"):
            with self.subTest(flat_agy_stop=command):
                doc = self.universal_doc("agy")
                doc["pitloop"]["Stop"] = [{"type": "command", "command": command}]
                self.write_doc("agy", doc)
                self.assertFalse(self.hooks_changed("agy"))

    def test_covered_files_keep_their_exact_bytes(self) -> None:
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                doc = {"zeta": {"enabled": False}, **self.universal_doc(harness), "alpha": {"b": 1, "a": "\xe9"}}
                path = self.write_doc(harness, doc)
                path.write_bytes(json.dumps(doc, indent=7).replace("\n", "\r\n").encode() + b"\r\n\r\n")
                before = path.read_bytes()
                self.assertFalse(self.hooks_changed(harness))
                self.sync(harness, dry_run=False)
                self.assertEqual(path.read_bytes(), before)

    def test_repair_adds_no_empty_event_lists(self) -> None:
        self.guard.unlink()
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                doc = self.universal_doc(harness)
                del self.events(harness, doc)["PreToolUse"]
                self.write_doc(harness, doc)
                self.assertFalse(self.hooks_changed(harness))


if __name__ == "__main__":
    unittest.main()
